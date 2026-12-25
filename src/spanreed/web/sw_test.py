"""Tests of the web app's service worker, run in Node with a stubbed browser."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SW_PATH = Path(__file__).parent / "static" / "sw.js"

# Loads sw.js with stand-ins for the service worker globals, taps the first
# notification and prints what happened as JSON.
HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const [swPath, windowUrls] = [process.argv[1], JSON.parse(process.argv[2])];

const listeners = {};
const closed = [];
const focused = [];
const opened = [];
const notification = (tag) => ({ tag, close: () => closed.push(tag) });
const shown = [notification("a"), notification("b"), notification("c")];
const windows = windowUrls.map((url) => ({
  url,
  focus: async () => { focused.push(url); },
}));

const self = {
  addEventListener: (type, listener) => { listeners[type] = listener; },
  registration: { getNotifications: async () => shown },
  clients: {
    matchAll: async () => windows,
    openWindow: async (url) => { opened.push(url); },
  },
};
vm.runInNewContext(fs.readFileSync(swPath, "utf8"), { self, URL, Promise });

let done;
listeners.notificationclick({
  notification: shown[0],
  waitUntil: (promise) => { done = promise; },
});
done.then(() => {
  console.log(JSON.stringify({ closed: [...new Set(closed)].sort(), focused, opened }));
});
"""


def _tap(window_urls: list[str]) -> dict[str, list[str]]:
    """Tap a notification while the given windows are open."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, "-e", HARNESS, str(SW_PATH), json.dumps(window_urls)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    outcome: dict[str, list[str]] = json.loads(result.stdout)
    return outcome


def test_tap_clears_every_notification_and_opens_the_app() -> None:
    outcome = _tap([])
    assert outcome["closed"] == ["a", "b", "c"]
    assert outcome["opened"] == ["/app/"]
    assert outcome["focused"] == []


def test_tap_focuses_an_open_app_window() -> None:
    outcome = _tap(["https://spanreed.ink/other", "https://spanreed.ink/app/"])
    assert outcome["closed"] == ["a", "b", "c"]
    assert outcome["focused"] == ["https://spanreed.ink/app/"]
    assert outcome["opened"] == []
