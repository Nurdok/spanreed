import asyncio
import signal
import traceback
import logging
from typing import List

from spanreed import errors
from spanreed.plugin import Plugin

from spanreed.interaction import UserInteractionApi
from spanreed.apis.telegram_bot import TelegramBotPlugin
from spanreed.plugins.todoist import TodoistPlugin
from spanreed.apis.obsidian import ObsidianPlugin

from spanreed.plugins.obsidian_surface import ObsidianSurfacePlugin
from spanreed.plugins.plugin_manager import PluginManagerPlugin
from spanreed.plugins.user_profile import UserProfilePlugin
from spanreed.plugins.workflows import WorkflowsPlugin
from spanreed.plugins.web_ui import WebUiPlugin
from spanreed.plugins.timekiller import TimekillerPlugin
from spanreed.plugins.withings import WithingsPlugin
from spanreed.plugins.gmail_monitor import GmailMonitorPlugin
from spanreed.plugins.hevy import HevyPlugin
from spanreed.plugins.health_connect import HealthConnectPlugin
from spanreed.apis.audible import AudiblePlugin
from spanreed.apis.google_books import GoogleBooksPlugin
from spanreed.apis.google_calendar import GoogleCalendarPlugin
from spanreed.apis.youtube_music import YouTubeMusicPlugin
from spanreed.apis.ims import IsraelWeatherPlugin
from spanreed.apis.claude import ClaudePlugin
from spanreed.apis.whatsapp import WhatsAppPlugin
from spanreed.apis.webtop import WebtopPlugin


def setup_logger() -> None:
    logging.basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        level=logging.INFO,
    )
    logging.getLogger().setLevel(logging.DEBUG)

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telegram.ext").setLevel(logging.WARNING)
    # The audible library logs entire API response bodies at DEBUG
    # (~hundreds of KB per library fetch, which book-progress does hourly).
    logging.getLogger("audible").setLevel(logging.WARNING)


def load_plugins() -> List[Plugin]:
    core_plugins: list[Plugin] = [
        TelegramBotPlugin(),
        PluginManagerPlugin(),
        UserProfilePlugin(),
        WorkflowsPlugin(),
    ]

    # TODO: Load optional plugins dynamically.
    optional_plugins: list[Plugin] = [
        ObsidianSurfacePlugin(),
        ObsidianPlugin(),
        TodoistPlugin(),
        GoogleBooksPlugin(),
        GoogleCalendarPlugin(),
        YouTubeMusicPlugin(),
        IsraelWeatherPlugin(),
        WebUiPlugin(),
        TimekillerPlugin(),
        WithingsPlugin(),
        GmailMonitorPlugin(),
        HevyPlugin(),
        HealthConnectPlugin(),
        AudiblePlugin(),
        ClaudePlugin(),
        WhatsAppPlugin(),
        WebtopPlugin(),
    ]

    return core_plugins + optional_plugins


# The signals that stop Spanreed: what systemd sends, and Ctrl-C.
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)
# The seconds that the plugins get to stop after a signal. systemd waits
# longer than this before it kills the process.
STOP_TIMEOUT_S = 20.0


async def run_all_tasks() -> None:
    """Run every plugin until all of them have ended, or a signal stops them."""
    await run_plugins(load_plugins())


async def run_plugins(plugins: List[Plugin]) -> None:
    """Run the plugins until all of them have ended, or a signal stops them.

    A signal in ``STOP_SIGNALS`` cancels the task of every plugin, so that
    each one can clean up after itself. Stopping this way is not an error:
    nobody is told that a plugin crashed.
    """
    logging.info(
        f"Running {len(plugins)} plugins: "
        f"{[plugin.canonical_name() for plugin in plugins]}"
    )

    loop = asyncio.get_running_loop()
    tasks = [
        asyncio.create_task(plugin.run(), name=plugin.canonical_name())
        for plugin in plugins
    ]
    stopped_by: list[signal.Signals] = []

    def stop(received: signal.Signals) -> None:
        logging.info(f"Received {received.name}. Stopping the plugins.")
        stopped_by.append(received)
        stop_requested.set()
        for task in tasks:
            task.cancel()

    for stop_signal in STOP_SIGNALS:
        loop.add_signal_handler(stop_signal, stop, stop_signal)
    stop_requested = asyncio.Event()
    stop_waiter = asyncio.create_task(stop_requested.wait())
    try:
        # Until every plugin has ended, or a signal has come.
        running: set[asyncio.Task] = set(tasks)
        while running and not stopped_by:
            _, pending = await asyncio.wait(
                [*running, stop_waiter], return_when=asyncio.FIRST_COMPLETED
            )
            running = pending - {stop_waiter}
        if stopped_by:
            # A plugin that is slow to stop must not hold the others, or
            # the exit of the process, for longer than this.
            _, stuck = await asyncio.wait(tasks, timeout=STOP_TIMEOUT_S)
            for task in stuck:
                logging.error(f"Plugin {task.get_name()} did not stop in time.")
    finally:
        stop_waiter.cancel()
        for stop_signal in STOP_SIGNALS:
            loop.remove_signal_handler(stop_signal)

    for plugin, task in zip(plugins, tasks):
        if not task.done():
            continue
        error = task.exception() if not task.cancelled() else None
        if stopped_by:
            if error is not None:
                logging.error(
                    f"Plugin {plugin.canonical_name()} failed while stopping:"
                    f" {error!r}"
                )
            continue
        result = asyncio.CancelledError() if task.cancelled() else error
        if result is not None:
            logging.error(f"Plugin {plugin.canonical_name()} failed: {result}")
            try:
                await _notify_plugin_failure(plugin, result)
            except Exception:
                logging.exception(
                    f"Failed to notify users about {plugin.canonical_name()} failure"
                )

    if stopped_by:
        logging.info(f"Stopped by {stopped_by[0].name}. Exiting.")
    else:
        logging.error("All plugins have stopped. Exiting.")


async def _notify_plugin_failure(plugin: Plugin, error: BaseException) -> None:
    for user in await plugin.get_users():
        try:
            bot: UserInteractionApi = await UserInteractionApi.for_user(user)
            await bot.send_message(f"Plugin '{plugin.name()}' has crashed: {error}")
        except Exception:
            logging.exception(
                f"Failed to notify user {user.id} about "
                f"{plugin.canonical_name()} failure"
            )


def main() -> None:
    setup_logger()
    try:
        asyncio.run(run_all_tasks())
    except BaseException as e:
        logging.info(f"Exception caught, storing in Redis: {e}")
        from spanreed.storage import make_redis

        asyncio.run(
            make_redis().lpush(
                errors.QUEUE,
                "".join(traceback.format_exception(type(e), e, None)),
            )
        )
        raise


if __name__ == "__main__":
    main()
