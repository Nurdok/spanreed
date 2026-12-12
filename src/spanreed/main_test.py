"""Tests of how Spanreed runs its plugins, and how a signal stops them."""

import asyncio
import os
import signal
import socket
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest

from spanreed import __main__ as spanreed_main
from spanreed.plugin import Plugin
from spanreed.plugins.web_ui import serve_until_cancelled


@pytest.fixture(autouse=True)
def own_registry() -> Iterator[None]:
    """Give each test its own list of plugins, and put the old one back."""
    before = Plugin._plugins
    Plugin.reset_registry()
    yield
    Plugin._plugins = before


class ForeverPlugin(Plugin[None]):
    """A plugin that runs until it is cancelled, and notes that it cleaned up."""

    def __init__(self) -> None:
        """Create the plugin, not cleaned up yet."""
        super().__init__()
        self.cleaned_up = False

    @classmethod
    def name(cls) -> str:
        """Return the name of the plugin."""
        return "Forever"

    async def run(self) -> None:
        """Wait until cancelled."""
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            self.cleaned_up = True


class OtherForeverPlugin(ForeverPlugin):
    """A second plugin that runs until it is cancelled."""

    @classmethod
    def name(cls) -> str:
        """Return the name of the plugin."""
        return "Other Forever"


class CrashingPlugin(Plugin[None]):
    """A plugin whose run fails at once."""

    @classmethod
    def name(cls) -> str:
        """Return the name of the plugin."""
        return "Crashing"

    async def run(self) -> None:
        """Fail."""
        raise ValueError("boom")


class StubbornPlugin(Plugin[None]):
    """A plugin that does not stop when it is cancelled."""

    @classmethod
    def name(cls) -> str:
        """Return the name of the plugin."""
        return "Stubborn"

    async def run(self) -> None:
        """Wait for something that never comes, through one cancellation."""
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.Event().wait()


async def _run_and_signal(plugins: list[Plugin], stop_signal: signal.Signals) -> None:
    asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), stop_signal)
    await asyncio.wait_for(spanreed_main.run_plugins(plugins), timeout=5)


@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_cancels_every_plugin(stop_signal: signal.Signals) -> None:
    plugins = [ForeverPlugin(), OtherForeverPlugin()]
    notify = AsyncMock()

    with patch.object(spanreed_main, "_notify_plugin_failure", notify):
        asyncio.run(_run_and_signal(list(plugins), stop_signal))

    assert [plugin.cleaned_up for plugin in plugins] == [True, True]
    # A stop that was asked for is not a crash.
    notify.assert_not_awaited()


def test_the_signal_handlers_are_gone_after_the_run() -> None:
    before = signal.getsignal(signal.SIGTERM)

    asyncio.run(_run_and_signal([ForeverPlugin()], signal.SIGTERM))

    assert signal.getsignal(signal.SIGTERM) == before


def test_a_plugin_that_does_not_stop_does_not_hold_the_others() -> None:
    forever = ForeverPlugin()

    with patch.object(spanreed_main, "STOP_TIMEOUT_S", 0.1):
        asyncio.run(_run_and_signal([StubbornPlugin(), forever], signal.SIGTERM))

    assert forever.cleaned_up


def test_a_crash_without_a_signal_is_told_to_the_users() -> None:
    crashing = CrashingPlugin()
    notify = AsyncMock()

    with patch.object(spanreed_main, "_notify_plugin_failure", notify):
        asyncio.run(spanreed_main.run_plugins([crashing]))

    notify.assert_awaited_once()
    assert notify.await_args is not None
    plugin, error = notify.await_args.args
    assert plugin is crashing
    assert isinstance(error, ValueError)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def test_the_web_server_shuts_down_when_its_task_is_cancelled() -> None:
    from quart import Quart

    app = Quart(__name__)
    stopped: list[bool] = []

    @app.after_serving
    async def note_stop() -> None:
        stopped.append(True)

    async def run() -> None:
        port = _free_port()
        task = asyncio.create_task(serve_until_cancelled(app, "127.0.0.1", port))
        for _ in range(100):
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
            except OSError:
                await asyncio.sleep(0.05)
                continue
            writer.close()
            break
        else:
            raise AssertionError("The web server did not start.")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        # The port is free again: the server closed, it was not dropped.
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)

    asyncio.run(run())

    assert stopped == [True]


# A stand-in for ``python -m spanreed``: the real ``main()``, with the web
# server and a plugin that waits forever, and a Redis that prints.
_PROCESS = """
import asyncio
import sys
from unittest.mock import patch

from quart import Quart

from spanreed import __main__ as spanreed_main
from spanreed.plugin import Plugin
from spanreed.plugins.web_ui import serve_until_cancelled


class Web(Plugin[None]):
    @classmethod
    def name(cls):
        return "Web"

    async def run(self):
        await serve_until_cancelled(Quart(__name__), "127.0.0.1", int(sys.argv[1]))


class Forever(Plugin[None]):
    @classmethod
    def name(cls):
        return "Forever"

    async def run(self):
        print("READY", flush=True)
        try:
            await asyncio.Event().wait()
        finally:
            print("CLEANED UP", flush=True)


class Redis:
    async def lpush(self, key, text):
        print("STORED", text, flush=True)


with patch.object(spanreed_main, "load_plugins", lambda: [Web(), Forever()]), patch(
    "spanreed.storage.make_redis", Redis
):
    spanreed_main.main()
"""


@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT])
def test_the_process_exits_cleanly_on_a_signal(stop_signal: signal.Signals) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(_PROCESS), str(_free_port())],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        assert process.stdout is not None
        for line in process.stdout:
            if "READY" in line:
                break
        process.send_signal(stop_signal)
        output, _ = process.communicate(timeout=15)
    finally:
        process.kill()

    assert process.returncode == 0, output
    assert "CLEANED UP" in output
    assert "STORED" not in output
