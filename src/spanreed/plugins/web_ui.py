import logging
import asyncio
import textwrap

from spanreed import BASE_LOGGER
from spanreed.plugin import Plugin
from quart import Quart, websocket, request
from spanreed.storage import redis_api
from spanreed.apis.withings import WithingsApi
from spanreed.apis.gmail import GmailApi
from spanreed.apis.google_calendar import GoogleCalendarPlugin
from spanreed.apis.youtube_music import YouTubeMusicPlugin
from spanreed.apis.health_connect import HealthConnectApi
from spanreed.web.routes import blueprint as app_blueprint
from spanreed.web.mcp import blueprint as mcp_blueprint
from spanreed.web.oauth_routes import blueprint as oauth_blueprint


class WebUiPlugin(Plugin[None]):
    @classmethod
    def name(cls) -> str:
        return "Web UI"

    async def run(self) -> None:
        BASE_LOGGER.addHandler(RedisPubSubHandler())

        # Create a Quart app.
        app = Quart(__name__)
        # The command UI (login, command list, live conversation) at /app.
        app.register_blueprint(app_blueprint)
        # The MCP server for agents, at /app/mcp.
        app.register_blueprint(mcp_blueprint)
        # How an app signs in to it by itself (OAuth), partly at /.well-known.
        app.register_blueprint(oauth_blueprint)

        # Register the `get_logs` route.
        @app.get("/")
        async def get_logs() -> str:
            # Render an HTML page that reads logs from a websocket
            # and displays them.
            return textwrap.dedent(
                """\
                <!DOCTYPE html>
                <html>
                <head>
                  <title>WebSocket Logs</title>
                  <style>
                    #log-container {
                      display: flex;
                      flex-direction: column;
                    }
                  </style>
                </head>
                <body>
                  <div id="log-container"></div>

                  <script>
                    // Create WebSocket connection
                    const socket = new WebSocket(`ws://${window.location.host}/logs-ws`);

                    // Handle incoming messages
                    socket.addEventListener('message', function(event) {
                      const logMessage = event.data;
                      displayLog(logMessage);
                    });

                    // Display log message in the container
                    function displayLog(message) {
                      const logContainer = document.getElementById('log-container');
                      const logElement = document.createElement('code');
                      logElement.textContent = message;
                      logContainer.appendChild(logElement);
                    }
                  </script>
                </body>
                </html>
            """
            )

        @app.websocket("/logs-ws")
        async def logs_ws() -> None:
            # Subscribe to the logs channel.
            pubsub = redis_api.pubsub()
            await pubsub.subscribe("logs")

            # Send the logs to the client.
            while True:
                message = await pubsub.get_message(ignore_subscribe_messages=True)
                if message is not None:
                    await websocket.send(message["data"].decode("utf-8"))

        @app.get("/withings-oauth")
        async def withings_oauth_redirect() -> str:
            # Extract the code from the query string.
            code: str | None = request.args.get("code")
            if code is None:
                return "No code provided."

            state: str | None = request.args.get("state")
            if state is None or (spanreed_user_id := int(state)) is None:
                return "No state provided."

            # Pass the code to the Withings API without blocking the Quart app.
            await asyncio.create_task(WithingsApi.handle_oauth_redirect(code, state))
            return "Authenticated successfully. You can close this tab."

        @app.get("/gmail-oauth")
        async def gmail_oauth_redirect() -> str:
            # Extract the code from the query string.
            code: str | None = request.args.get("code")
            if code is None:
                return "No code provided."

            state: str | None = request.args.get("state")
            if state is None:
                return "No state provided."

            # Pass the code to the Gmail API without blocking the Quart app.
            await asyncio.create_task(GmailApi.handle_oauth_redirect(code, state))
            return "Gmail authenticated successfully. You can close this tab."

        @app.get("/google-calendar-oauth")
        async def google_calendar_oauth_redirect() -> str:
            # Google comes back with an error, and without a code, when
            # the user says no or may not use the app.
            error: str | None = request.args.get("error")
            if error is not None:
                return (
                    f"Google did not log you in ({error}). Set up the Google "
                    "Calendar plugin again to start over."
                )
            code: str | None = request.args.get("code")
            if code is None:
                return "No code provided."
            state: str | None = request.args.get("state")
            if state is None:
                return "No state provided."
            return await GoogleCalendarPlugin.handle_oauth_redirect(code, state)

        @app.get("/youtube-music-oauth")
        async def youtube_music_oauth_redirect() -> str:
            error: str | None = request.args.get("error")
            if error is not None:
                return (
                    f"Google did not log you in ({error}). Set up the YouTube "
                    "Music plugin again to start over."
                )
            code: str | None = request.args.get("code")
            state: str | None = request.args.get("state")
            if code is None or state is None:
                return "This is not a login that Google sent back."
            return await YouTubeMusicPlugin.handle_oauth_redirect(code, state)

        @app.post("/health-connect")
        async def health_connect_webhook() -> tuple[str, int]:
            # Pushed by the Health Connect bridge app on the user's phone.
            # Only authenticates and queues; the plugin drains the queue.
            token: str = HealthConnectApi.token_from_header(
                request.headers.get("Authorization", "")
            )
            raw: str | bytes = await request.get_data()
            body: str = (
                raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
            )
            status: int = await HealthConnectApi.handle_webhook(token, body)
            return {401: "Unauthorized", 400: "Bad Request"}.get(
                status, "Accepted"
            ), status

        await serve_until_cancelled(app, host="127.0.0.1", port=5000)


async def serve_until_cancelled(app: Quart, host: str, port: int) -> None:
    """Serve the app until this task is cancelled, then shut it down.

    The server gets its own trigger for the shutdown. Without one it
    takes SIGINT and SIGTERM for itself, and only the web server stops
    while the rest of Spanreed goes on (see ``spanreed.__main__``).

    When the task is cancelled the server stops taking connections and
    gives the open ones a moment to finish, and then the cancellation
    goes on.
    """
    shutdown = asyncio.Event()

    async def wait_for_shutdown() -> None:
        await shutdown.wait()

    server = asyncio.create_task(
        app.run_task(
            debug=False, host=host, port=port, shutdown_trigger=wait_for_shutdown
        )
    )
    try:
        await asyncio.shield(server)
    except asyncio.CancelledError:
        shutdown.set()
        await server
        raise


class RedisPubSubHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        log_message = self.format(record)

        async def publish() -> None:
            await redis_api.publish("logs", log_message)

        asyncio.create_task(publish())
