import asyncio
import contextlib
import dataclasses
import json
import time
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch

from quart import Quart

from spanreed.interaction import commands, engine
from spanreed.interaction.api import UserInteractionApi
from spanreed.interaction.commands import PluginCommand
from spanreed.interaction.surface import Content
from spanreed.interaction.web_surface import WebSurface, history_key
from spanreed.test_utils import FakeRedis, mock_user_find_by_id
from spanreed.web import auth, routes

USER_ID = 5
OTHER_USER_ID = 6
H = {routes.CSRF_HEADER: "1"}


class RecordingSurface(WebSurface):
    """Stands in for Telegram: always reachable, records what it got."""

    name = "telegram"

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[str] = []

    async def is_reachable(self, user: Any) -> bool:
        return True

    async def send_message(self, user: Any, content: Content) -> str:
        self.sent.append(content.text)
        return await super().send_message(user, content)

    async def render_prompt(self, user: Any, prompt: Any, spec: Any) -> None:
        self.sent.append(spec.prompt.text)


def setup_function() -> None:
    engine.reset_state_for_tests()
    commands.reset_registry_for_tests()
    UserInteractionApi.reset_surfaces_for_tests()
    routes._web_flows.clear()


def _user(user_id: int) -> Any:
    user = mock_user_find_by_id(user_id)
    user.plugins = ["demo"]
    return user


@contextlib.asynccontextmanager
async def _app() -> AsyncIterator[tuple[Any, FakeRedis, RecordingSurface]]:
    fake = FakeRedis()
    telegram = RecordingSurface()
    UserInteractionApi.register_surface(telegram)
    UserInteractionApi.register_surface(WebSurface())
    app = Quart(__name__)
    app.register_blueprint(routes.blueprint)
    with (
        patch("spanreed.web.auth.redis_api", new=fake),
        patch("spanreed.interaction.web_surface.redis_api", new=fake),
        patch("spanreed.web.google_auth.redis_api", new=fake),
        patch("spanreed.web.push.redis_api", new=fake),
        patch(
            "spanreed.web.routes.User.find_by_id",
            new=AsyncMock(side_effect=_user),
        ),
        patch(
            "spanreed.apis.telegram_bot.TelegramBotApi.get_application",
            new=AsyncMock(),
        ),
    ):
        yield app.test_client(), fake, telegram


async def _login(client: Any, user_id: int = USER_ID) -> None:
    token = await auth.create_login_token(user_id)
    response = await client.post("/app/login", form={"token": token})
    assert response.status_code == 303
    assert auth.SESSION_COOKIE in response.headers["Set-Cookie"]


async def _wait_for(predicate: Any, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def test_api_requires_login_and_login_tokens_are_single_use() -> None:
    async def run() -> None:
        async with _app() as (client, _, _):
            assert (await client.get("/app/api/state")).status_code == 401
            page = await client.get("/app/")
            assert "login link" in (await page.get_data(as_text=True))

            token = await auth.create_login_token(USER_ID)
            # Opening the link (or a chat app fetching it for a preview)
            # only shows the button; it doesn't use the token up.
            for _ in range(3):
                page = await client.get(f"/app/login?token={token}")
                assert page.status_code == 200
                assert token in await page.get_data(as_text=True)
            assert (await client.get("/app/api/state")).status_code == 401

            login = await client.post("/app/login", form={"token": token})
            assert login.status_code == 303
            # The cookie jar now holds a session.
            assert (await client.get("/app/api/state")).status_code == 200
            # The same link can't be used twice.
            assert (await client.get(f"/app/login?token={token}")).status_code == 403
            again = await client.post("/app/login", form={"token": token})
            assert again.status_code == 403
            assert (await client.get("/app/login?token=nope")).status_code == 403

    asyncio.run(run())


def test_writes_require_the_csrf_header() -> None:
    async def run() -> None:
        async with _app() as (client, _, _):
            await _login(client)
            response = await client.post("/app/api/cancel", json={})
            assert response.status_code == 403
            response = await client.post("/app/api/cancel", json={}, headers=H)
            assert response.status_code == 200

    asyncio.run(run())


def test_state_lists_only_the_users_commands() -> None:
    async def run() -> None:
        commands.register_command("demo", PluginCommand("Say hi", AsyncMock()))
        commands.register_command("other", PluginCommand("Hidden", AsyncMock()))
        async with _app() as (client, _, _):
            await _login(client)
            state = await (await client.get("/app/api/state")).get_json()
            assert [c["text"] for c in state["commands"]] == ["Say hi"]
            assert state["user"]["id"] == USER_ID

            response = await client.post(
                "/app/api/commands/other.hidden/run", headers=H
            )
            assert response.status_code == 404

    asyncio.run(run())


def test_state_gives_the_chat_history_that_the_live_feed_lacks() -> None:
    async def run() -> None:
        async with _app() as (client, fake, _):
            await _login(client)
            earlier = {"seq": 7, "ts": time.time() - 3600, "type": "answer"}
            fake.lists[history_key(USER_ID)] = [json.dumps({**earlier, "text": "hi"})]

            state = await (await client.get("/app/api/state")).get_json()
            assert [e["text"] for e in state["history"]] == ["hi"]
            assert state["events"] == []

            surface = routes.get_web_surface()
            surface.record_answer(USER_ID, "i1", "now", None)
            await asyncio.sleep(0.05)
            state = await (await client.get("/app/api/state")).get_json()
            # What the feed shows is not given twice.
            assert [e["text"] for e in state["history"]] == ["hi"]
            assert [e["text"] for e in state["events"]] == ["now"]

    asyncio.run(run())


def test_events_with_wait_0_answer_at_once() -> None:
    async def run() -> None:
        async with _app() as (client, _, _):
            await _login(client)
            state = await (await client.get("/app/api/state")).get_json()
            seq = state["seq"]

            # Nothing new: a long poll would hold for 25 seconds, wait=0 doesn't.
            async with asyncio.timeout(1):
                response = await client.get(f"/app/api/events?after={seq}&wait=0")
            body = await response.get_json()
            assert body == {"seq": seq, "events": [], "reset": False}

            routes.get_web_surface().record_answer(USER_ID, "i1", "hi", None)
            async with asyncio.timeout(1):
                response = await client.get(f"/app/api/events?after={seq}&wait=0")
            body = await response.get_json()
            assert [e["text"] for e in body["events"]] == ["hi"]

            response = await client.get(f"/app/api/events?after={seq}&wait=soon")
            assert response.status_code == 400

    asyncio.run(run())


def test_command_flow_runs_on_the_web_surface_only() -> None:
    answers: list[int | str] = []

    async def callback(user: Any) -> None:
        ui = await UserInteractionApi.for_user(user)
        choice = await ui.request_user_choice("Pick one", ["Red", "Blue"])
        answers.append(choice)
        text = await ui.request_user_input("Why?")
        answers.append(text)
        await ui.send_message(f"You picked {choice}: {text}")

    async def run() -> None:
        commands.register_command("demo", PluginCommand("Pick", callback))
        async with _app() as (client, _, telegram):
            await _login(client)
            state = await (await client.get("/app/api/state")).get_json()
            response = await client.post("/app/api/commands/demo.pick/run", headers=H)
            assert response.status_code == 200
            flow_id = (await response.get_json())["flow_id"]

            surface = routes.get_web_surface()
            await _wait_for(lambda: surface.open_prompt(USER_ID) is not None)
            prompt = surface.open_prompt(USER_ID)
            assert prompt is not None and prompt["kind"] == "choice"
            response = await client.post(
                "/app/api/answer",
                json={"interaction_id": prompt["interaction_id"], "value": 1},
                headers=H,
            )
            assert response.status_code == 200

            await _wait_for(
                lambda: (p := surface.open_prompt(USER_ID)) is not None
                and p["kind"] == "input"
            )
            prompt = surface.open_prompt(USER_ID)
            assert prompt is not None
            await client.post(
                "/app/api/answer",
                json={"interaction_id": prompt["interaction_id"], "value": "fun"},
                headers=H,
            )
            await _wait_for(lambda: routes.active_web_flow_id(USER_ID) is None)

            events = await (
                await client.get(f"/app/api/events?after={state['seq']}")
            ).get_json()
            summary = [
                (e["type"], e.get("html") or e.get("text") or e.get("flow_id"))
                for e in events["events"]
                if e["type"] != "close-prompt"
            ]
            assert summary == [
                ("flow-started", flow_id),
                ("prompt", "Pick one"),
                ("answer", "Blue"),
                ("prompt", "Why?"),
                ("answer", "fun"),
                ("message", "You picked 1: fun"),
                ("flow-finished", flow_id),
            ]
            assert answers == [1, "fun"]
            # Scoped to the web: nothing went to the (flood-limited) bot.
            assert telegram.sent == []

    asyncio.run(run())


def test_cannot_answer_another_users_prompt() -> None:
    async def run() -> None:
        async with _app() as (client, _, _):
            await _login(client, OTHER_USER_ID)
            pending = engine.create_prompt(USER_ID, engine.PromptKind.CHOICE)
            response = await client.post(
                "/app/api/answer",
                json={"interaction_id": pending.interaction_id, "value": 0},
                headers=H,
            )
            assert response.status_code == 409
            assert not pending.future.done()

    asyncio.run(run())


def test_cancel_stops_the_running_flow() -> None:

    async def callback(user: Any) -> None:
        ui = await UserInteractionApi.for_user(user)
        await ui.request_user_input("Waiting")

    async def run() -> None:
        commands.register_command("demo", PluginCommand("Wait", callback))
        async with _app() as (client, _, _):
            await _login(client)
            await client.get("/app/api/state")
            await client.post("/app/api/commands/demo.wait/run", headers=H)
            surface = routes.get_web_surface()
            await _wait_for(lambda: surface.open_prompt(USER_ID) is not None)
            prompt = surface.open_prompt(USER_ID)
            assert prompt is not None
            response = await client.post(
                "/app/api/cancel",
                json={"interaction_id": prompt["interaction_id"]},
                headers=H,
            )
            assert (await response.get_json())["ok"] is True
            await _wait_for(lambda: routes.active_web_flow_id(USER_ID) is None)
            assert surface.open_prompt(USER_ID) is None
            last = surface.recent_events(USER_ID)[-1]
            assert (last["type"], last["error"]) == ("flow-finished", "Cancelled.")

    asyncio.run(run())


def test_logout_ends_the_session() -> None:
    async def run() -> None:
        async with _app() as (client, _, _):
            await _login(client)
            response = await client.post("/app/api/logout", headers=H)
            assert response.status_code == 200
            assert (await client.get("/app/api/state")).status_code == 401

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Sign in with Google
# ---------------------------------------------------------------------------

GOOGLE_CONFIG = '{"web": {"client_id": "cid", "client_secret": "secret"}}'


def _claims(nonce: str, sub: str = "g-123") -> dict[str, Any]:
    return {
        "sub": sub,
        "email": "amir@example.com",
        "email_verified": True,
        "nonce": nonce,
    }


async def _google_round_trip(
    client: Any, fake: FakeRedis, start: Any, sub: str = "g-123"
) -> Any:
    """Follow /start (or /link) to Google and come back with a code."""
    import json
    import urllib.parse

    response = await start
    assert response.status_code == 302
    location = response.headers["Location"]
    assert location.startswith("https://accounts.google.com/")
    query = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
    assert query["redirect_uri"] == ["https://spanreed.ink/app/google/callback"]
    state = query["state"][0]
    nonce = json.loads(fake.strings[f"web-ui:google-state:{state}"])["nonce"]
    with (
        patch(
            "spanreed.web.google_auth.exchange_code",
            new=AsyncMock(return_value={"id_token": "tok"}),
        ),
        patch(
            "spanreed.web.google_auth.verify_id_token",
            new=AsyncMock(return_value=_claims(nonce, sub)),
        ) as verify,
    ):
        callback = await client.get(f"/app/google/callback?code=c&state={state}")
        verify.assert_awaited_once_with("tok", "cid")
    return callback


def test_google_login_needs_a_link_first_then_works() -> None:
    async def run() -> None:
        async with _app() as (client, fake, _):
            await fake.set("gmail_credentials", GOOGLE_CONFIG)
            page = await client.get("/app/")
            assert "Sign in with Google" in await page.get_data(as_text=True)

            # Not linked yet: Google proves who you are, but to no one.
            callback = await _google_round_trip(
                client, fake, client.get("/app/google/start")
            )
            assert callback.status_code == 400
            assert "linked to a Spanreed account yet" in await callback.get_data(
                as_text=True
            )
            assert (await client.get("/app/api/state")).status_code == 401

            # Link from a link-login session.
            await _login(client)
            state = await (await client.get("/app/api/state")).get_json()
            assert state["google"] == {"available": True, "email": None}
            callback = await _google_round_trip(
                client,
                fake,
                client.post("/app/google/link", headers={"Origin": auth.BASE_URL}),
            )
            assert callback.status_code == 303
            state = await (await client.get("/app/api/state")).get_json()
            assert state["google"]["email"] == "amir@example.com"

            # Log out, then sign in with Google alone.
            await client.post("/app/api/logout", headers=H)
            assert (await client.get("/app/api/state")).status_code == 401
            callback = await _google_round_trip(
                client, fake, client.get("/app/google/start")
            )
            assert callback.status_code == 303
            state = await (await client.get("/app/api/state")).get_json()
            assert state["user"]["id"] == USER_ID

            # Unlink: Google sign-in stops working.
            await client.post("/app/api/google/unlink", headers=H)
            await client.post("/app/api/logout", headers=H)
            callback = await _google_round_trip(
                client, fake, client.get("/app/google/start")
            )
            assert callback.status_code == 400

    asyncio.run(run())


def test_google_callback_rejects_a_state_from_another_browser() -> None:
    async def run() -> None:
        from spanreed.web import google_auth

        async with _app() as (client, fake, _):
            await fake.set("gmail_credentials", GOOGLE_CONFIG)
            # An attacker's own flow: valid state in Redis, but this browser
            # never got the matching state cookie.
            _, state = await google_auth.start(google_auth.Mode.LOGIN)
            callback = await client.get(f"/app/google/callback?code=c&state={state}")
            assert callback.status_code == 400
            assert "start in this browser" in await callback.get_data(as_text=True)

    asyncio.run(run())


def test_google_account_cannot_be_linked_to_two_users() -> None:
    async def run() -> None:
        from spanreed.web import google_auth

        async with _app() as (client, fake, _):
            identity = google_auth.GoogleIdentity("g-1", "a@example.com")
            await google_auth.link(OTHER_USER_ID, identity)
            try:
                await google_auth.link(USER_ID, identity)
            except google_auth.GoogleAuthError as e:
                assert "another Spanreed account" in str(e)
            else:
                raise AssertionError("expected GoogleAuthError")
            assert await google_auth.user_id_for_google("g-1") == OTHER_USER_ID

    asyncio.run(run())


def test_google_hidden_when_not_configured() -> None:
    async def run() -> None:
        async with _app() as (client, _, _):
            page = await client.get("/app/")
            assert "Sign in with Google" not in await page.get_data(as_text=True)
            response = await client.get("/app/google/start")
            assert response.status_code == 503

    asyncio.run(run())


# --- Plugin settings ----------------------------------------------------------


@dataclasses.dataclass
class VaultFilesConfig:
    """A config with a value only the setup may set, and a checked one."""

    token: str = dataclasses.field(default="", metadata={"config_form": "hidden"})
    folder: str = "Health/raw"

    def __post_init__(self) -> None:
        from spanreed.plugins.health_connect import normalize_vault_folder

        self.folder = normalize_vault_folder(self.folder)


@contextlib.asynccontextmanager
async def _settings_app() -> AsyncIterator[tuple[Any, FakeRedis, Any]]:
    """Run the app for a user of the Hevy plugin and of a made-up one.

    Yield the client, Redis and the made-up plugin, "Vault Files".
    """
    from spanreed.plugin import Plugin
    from spanreed.plugins.health_connect import HealthConnectPlugin
    from spanreed.plugins.hevy import HevyPlugin
    from spanreed.plugins.hevy import UserConfig as HevyConfig
    from spanreed.plugins.todoist import TodoistPlugin

    class VaultFilesPlugin(Plugin[VaultFilesConfig]):
        @classmethod
        def name(cls) -> str:
            return "Vault Files"

        @classmethod
        def has_user_config(cls) -> bool:
            return True

        @classmethod
        def get_config_class(cls) -> type[VaultFilesConfig]:
            return VaultFilesConfig

    Plugin.reset_registry()
    VaultFilesPlugin()
    HevyPlugin()
    # Its only setting is one the setup alone may set, so it has no form.
    HealthConnectPlugin()
    TodoistPlugin()  # the user does not use this one
    try:
        async with _app() as (client, fake, _):
            with patch("spanreed.plugin.redis_api", new=fake):
                user = _user(USER_ID)
                await fake.sadd(
                    f"user:{USER_ID}:plugins", "vault-files", "hevy", "health-connect"
                )
                await VaultFilesPlugin.set_config(user, VaultFilesConfig(token="tok"))
                await HevyPlugin.set_config(user, HevyConfig(api_key="hevy-secret"))
                await _login(client)
                yield client, fake, VaultFilesPlugin
    finally:
        Plugin.reset_registry()


def test_settings_lists_the_users_plugins_that_have_a_form() -> None:
    async def run() -> None:
        async with _settings_app() as (client, _, _):
            response = await client.get("/app/api/settings")
            assert (await response.get_json())["plugins"] == [
                {"id": "hevy", "name": "Hevy"},
                {"id": "vault-files", "name": "Vault Files"},
            ]
            # A plugin the user does not use has no settings page, and
            # neither has one with nothing that the form may change.
            for plugin in ("todoist", "health-connect"):
                response = await client.get(f"/app/api/settings/{plugin}")
                assert response.status_code == 404

    asyncio.run(run())


def test_settings_require_login() -> None:
    async def run() -> None:
        async with _app() as (client, _, _):
            assert (await client.get("/app/api/settings")).status_code == 401
            response = await client.put(
                "/app/api/settings/hevy", json={"value": {}}, headers=H
            )
            assert response.status_code == 401

    asyncio.run(run())


def test_settings_form_never_shows_secrets() -> None:
    async def run() -> None:
        async with _settings_app() as (client, _, _):
            response = await client.get("/app/api/settings/hevy")
            text = await response.get_data(as_text=True)
            form = await response.get_json()
            assert "hevy-secret" not in text
            assert form["value"] == {"api_key": ""}

            response = await client.get("/app/api/settings/vault-files")
            text = await response.get_data(as_text=True)
            assert "tok" not in text
            value = (await response.get_json())["value"]
            assert value["folder"] == "Health/raw"
            assert "token" not in value

    asyncio.run(run())


def test_saving_settings_updates_the_config_and_keeps_secrets() -> None:
    async def run() -> None:
        from spanreed.plugins.hevy import HevyPlugin

        async with _settings_app() as (client, _, vault_files):
            user = _user(USER_ID)
            response = await client.put(
                "/app/api/settings/vault-files",
                json={"value": {"folder": "/Data/Health/"}},
                headers=H,
            )
            assert response.status_code == 200
            # The response is the form again, with the cleaned-up value.
            value = (await response.get_json())["value"]
            assert value["folder"] == "Data/Health"
            config = await vault_files.get_config(user)
            assert (config.token, config.folder) == ("tok", "Data/Health")

            response = await client.put(
                "/app/api/settings/hevy",
                json={"value": {"api_key": ""}},
                headers=H,
            )
            assert response.status_code == 200
            # A secret that is left empty in the form is kept.
            hevy = await HevyPlugin.get_config(user)
            assert hevy.api_key == "hevy-secret"

    asyncio.run(run())


def test_saving_bad_settings_changes_nothing() -> None:
    async def run() -> None:
        async with _settings_app() as (client, _, vault_files):
            user = _user(USER_ID)
            for value in (
                {"folder": 5},  # wrong type
                {"folder": "../outside"},  # the plugin's own check
                {"folder": "x", "token": "stolen"},  # hidden field
                None,
            ):
                response = await client.put(
                    "/app/api/settings/vault-files",
                    json={"value": value},
                    headers=H,
                )
                assert response.status_code == 400, value
                assert (await response.get_json())["error"]
            # A write without the CSRF header is refused.
            response = await client.put(
                "/app/api/settings/vault-files",
                json={"value": {"folder": "Data"}},
            )
            assert response.status_code == 403
            config = await vault_files.get_config(user)
            assert (config.token, config.folder) == ("tok", "Health/raw")

    asyncio.run(run())


# --- Installable app and push notifications -----------------------------------

PUSH_SUBSCRIPTION = {
    "endpoint": "https://fcm.googleapis.com/fcm/send/abc",
    "keys": {"p256dh": "p", "auth": "a"},
}


def test_app_files_are_served_without_login() -> None:
    async def run() -> None:
        async with _app() as (client, _, _):
            manifest = await client.get("/app/manifest.webmanifest")
            assert manifest.status_code == 200
            assert manifest.mimetype == "application/manifest+json"
            data = json.loads(await manifest.get_data(as_text=True))
            assert data["start_url"] == "/app/" and data["display"] == "standalone"
            for icon in data["icons"]:
                response = await client.get(icon["src"])
                assert response.status_code == 200, icon["src"]
                assert (await response.get_data()).startswith(b"\x89PNG")
            worker = await client.get("/app/sw.js")
            assert worker.status_code == 200
            assert "showNotification" in await worker.get_data(as_text=True)
            badge = await client.get("/app/icons/badge-96.png")
            assert badge.status_code == 200
            assert (await client.get("/app/icons/nope.png")).status_code == 404

    asyncio.run(run())


def test_push_subscribe_test_and_unsubscribe() -> None:
    async def run() -> None:
        from spanreed.web import push

        sent: list[dict] = []

        async def sender(_subscription: dict, data: str, _key: str) -> None:
            sent.append(json.loads(data))

        async with _app() as (client, _, _):
            with patch("spanreed.web.push._sender", new=sender):
                response = await client.post(
                    "/app/api/push/subscribe",
                    json={"subscription": PUSH_SUBSCRIPTION},
                    headers=H,
                )
                assert response.status_code == 401  # not logged in
                await _login(client)
                state = await (await client.get("/app/api/state")).get_json()
                assert len(state["push"]["public_key"]) > 80

                response = await client.post(
                    "/app/api/push/subscribe",
                    json={"subscription": PUSH_SUBSCRIPTION, "test": True},
                    headers=H,
                )
                assert response.status_code == 200
                assert await push.has_subscription(USER_ID)
                assert not await push.has_subscription(OTHER_USER_ID)
                assert [p["kind"] for p in sent] == ["test"]

                # The page repeats this on every load; it stays one device.
                await client.post(
                    "/app/api/push/subscribe",
                    json={"subscription": PUSH_SUBSCRIPTION},
                    headers=H,
                )
                assert len(sent) == 1

                response = await client.post(
                    "/app/api/push/unsubscribe",
                    json={"endpoint": PUSH_SUBSCRIPTION["endpoint"]},
                    headers=H,
                )
                assert (await response.get_json())["removed"] is True
                assert not await push.has_subscription(USER_ID)

    asyncio.run(run())


def test_push_subscribe_rejects_what_is_not_a_push_service() -> None:
    async def run() -> None:
        async with _app() as (client, _, _):
            await _login(client)
            for subscription in (
                None,
                {"endpoint": "https://fcm.googleapis.com/x"},
                {**PUSH_SUBSCRIPTION, "endpoint": "https://evil.example/x"},
                {**PUSH_SUBSCRIPTION, "endpoint": "http://fcm.googleapis.com/x"},
                {
                    **PUSH_SUBSCRIPTION,
                    "endpoint": "https://notfcm.googleapis.com.evil.example/x",
                },
            ):
                response = await client.post(
                    "/app/api/push/subscribe",
                    json={"subscription": subscription},
                    headers=H,
                )
                assert response.status_code == 400, subscription
            # A write without the CSRF header is refused.
            response = await client.post(
                "/app/api/push/subscribe", json={"subscription": PUSH_SUBSCRIPTION}
            )
            assert response.status_code == 403

    asyncio.run(run())
