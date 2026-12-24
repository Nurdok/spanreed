"""Web implementation of the user-interaction surface.

The browser UI under ``/app`` (see ``spanreed.web``) is a third surface next
to Telegram and Obsidian. It exists so the user can run their commands when
the Telegram bot is flood-limited: a flow started from the web UI is scoped
to this surface (``SurfaceScope(origin_surface="web")``), so none of its
traffic touches Telegram.

Delivery is an in-process, per-user event feed that browsers long-poll.
Like the engine's pending prompts, the feed is process-local and does not
survive a restart. Every event of it is also written to the user's chat
history in Redis, kept for ``HISTORY_KEPT_FOR``, so the page can show the
chat of the last days after a restart and beyond what the feed holds.
``notify()`` is also written to a small Redis inbox.

The surface is reachable while a browser for that user polled within
``PRESENCE_TTL_S``, or while one of the user's browsers has push
notifications turned on (see ``spanreed.web.push``). With push on, what a
plugin sends unprompted is kept in the feed and announced by a notification
that opens the app.
"""

from __future__ import annotations

import asyncio
import collections
import datetime
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from spanreed.interaction import engine
from spanreed.interaction.engine import PendingPrompt
from spanreed.interaction.web_markup import plain_text, render_html
from spanreed.interaction.surface import (
    Content,
    PromptSpec,
    SurfaceScope,
    UserInteractionSurface,
)
from spanreed.storage import redis_api
from spanreed.user import User
from spanreed.web import push

SURFACE_NAME = "web"

# A browser polls at least every LONG_POLL_TIMEOUT_S; a little slack on top.
PRESENCE_TTL_S = 60
FEED_MAX_EVENTS = 300
DOCUMENTS_MAX = 20
INBOX_MAX = 50
# Longest text shown in a push notification.
PUSH_BODY_MAX = 240
# The chat history of a user: how long its events are kept, and at most how
# many. An event is a few hundred bytes.
HISTORY_KEPT_FOR = datetime.timedelta(days=7)
HISTORY_KEPT_AT_MOST = 5000

_logger = logging.getLogger(__name__)


def inbox_key(user_id: int) -> str:
    return f"web-surface:{user_id}:inbox"


def history_key(user_id: int) -> str:
    return f"web-surface:{user_id}:history"


def choice_rows(
    choices: list[str] | list[str | list[str]], columns: int
) -> list[list[dict[str, Any]]]:
    """Lay out choices as rows of ``{label, value}`` buttons.

    Mirrors the Telegram keyboard layout: plain strings fill rows of
    ``columns``; a nested list is its own row, and each of its buttons
    answers with the nested list's index.
    """
    rows: list[list[dict[str, Any]]] = [[]]
    for i, choice in enumerate(choices):
        if isinstance(choice, list):
            rows.append([{"label": label, "value": i} for label in choice])
            rows.append([])
        else:
            if len(rows[-1]) >= max(columns, 1):
                rows.append([])
            rows[-1].append({"label": choice, "value": i})
    return [row for row in rows if row]


# ---------------------------------------------------------------------------
# Per-user feed
# ---------------------------------------------------------------------------


@dataclass
class _Feed:
    seq: int = 0
    events: collections.deque[dict[str, Any]] = field(
        default_factory=lambda: collections.deque(maxlen=FEED_MAX_EVENTS)
    )
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    last_seen: float = 0.0
    # The prompt event currently shown (for page loads mid-flow).
    open_prompt: dict[str, Any] | None = None
    documents: collections.OrderedDict[str, tuple[str, bytes]] = field(
        default_factory=collections.OrderedDict
    )


class WebSurface(UserInteractionSurface):
    name = SURFACE_NAME

    def __init__(self) -> None:
        self._feeds: dict[int, _Feed] = {}
        # Pushes in flight; held so the tasks are not garbage collected.
        self._push_tasks: set[asyncio.Task] = set()
        # Writes to the chat history in flight, held the same way. The lock
        # lets them write in the order the events were published.
        self._history_tasks: set[asyncio.Task] = set()
        self._history_lock = asyncio.Lock()

    def _feed(self, user_id: int) -> _Feed:
        feed = self._feeds.get(user_id)
        if feed is None:
            feed = self._feeds[user_id] = _Feed()
        return feed

    # -- browser side -----------------------------------------------------

    def mark_seen(self, user_id: int) -> None:
        self._feed(user_id).last_seen = time.monotonic()

    def current_seq(self, user_id: int) -> int:
        return self._feed(user_id).seq

    def recent_events(self, user_id: int) -> list[dict[str, Any]]:
        return list(self._feed(user_id).events)

    def open_prompt(self, user_id: int) -> dict[str, Any] | None:
        return self._feed(user_id).open_prompt

    def get_document(self, user_id: int, document_id: str) -> tuple[str, bytes] | None:
        return self._feed(user_id).documents.get(document_id)

    async def wait_for_events(
        self, user_id: int, after: int, timeout: float
    ) -> tuple[int, list[dict[str, Any]], bool]:
        """Long-poll: events with ``seq > after``.

        Returns ``(seq, events, reset)``. ``reset`` is True when the
        browser's cursor is ahead of the feed (server restarted) or older
        than the retained window; the browser then reloads full state. A
        ``timeout`` of 0 answers at once, with whatever is new.
        """
        feed = self._feed(user_id)
        feed.last_seen = time.monotonic()
        if after > feed.seq or (feed.events and after < feed.events[0]["seq"] - 1):
            return feed.seq, [], True
        if after == feed.seq and timeout > 0:
            event = feed.changed
            try:
                await asyncio.wait_for(event.wait(), timeout)
            except TimeoutError:
                pass
        feed.last_seen = time.monotonic()
        return feed.seq, [e for e in feed.events if e["seq"] > after], False

    def _publish(self, user_id: int, event: dict[str, Any]) -> dict[str, Any]:
        feed = self._feed(user_id)
        feed.seq += 1
        event = {"seq": feed.seq, "ts": time.time(), **event}
        feed.events.append(event)
        # Wake every waiting poll, then arm a fresh event for the next one.
        feed.changed.set()
        feed.changed = asyncio.Event()
        self._keep_in_history(user_id, event)
        return event

    def _keep_in_history(self, user_id: int, event: dict[str, Any]) -> None:
        """Write an event to the user's chat history, in the background.

        The page waits for nothing: a slow or failing Redis only costs the
        history that event.
        """
        task = asyncio.create_task(self._write_history(user_id, event))
        self._history_tasks.add(task)
        task.add_done_callback(self._history_tasks.discard)

    async def _write_history(self, user_id: int, event: dict[str, Any]) -> None:
        key = history_key(user_id)
        try:
            async with self._history_lock:
                await redis_api.rpush(key, json.dumps(event))
                await redis_api.ltrim(key, -HISTORY_KEPT_AT_MOST, -1)
                # Oldest first: drop from the start what is too old to keep.
                cutoff = time.time() - HISTORY_KEPT_FOR.total_seconds()
                while True:
                    oldest = await redis_api.lindex(key, 0)
                    if oldest is None or _ts(oldest) >= cutoff:
                        break
                    await redis_api.lpop(key)
                await redis_api.expire(
                    key, int(HISTORY_KEPT_FOR.total_seconds()) + 24 * 3600
                )
        except Exception:
            _logger.exception(f"Could not keep a chat event of user {user_id}")

    # -- surface contract -------------------------------------------------

    def _page_is_open(self, user_id: int) -> bool:
        feed = self._feeds.get(user_id)
        return feed is not None and time.monotonic() - feed.last_seen < PRESENCE_TTL_S

    async def is_reachable(self, user: User) -> bool:
        return self._page_is_open(user.id) or await push.has_subscription(user.id)

    async def reaches_unattended(self, user: User) -> bool:
        return await push.has_subscription(user.id)

    def _announce(
        self, user: User, kind: str, content: Content, tag: str | None = None
    ) -> None:
        """Push a notification about something that was just published.

        Skip it inside a flow the user started from the web UI: they are
        looking at the page, and the reply is on it. The push is sent in the
        background, so a slow push service never holds up a plugin.
        """
        scope = engine.get_current_scope(user.id)
        if isinstance(scope, SurfaceScope) and scope.origin_surface == self.name:
            return
        payload = {
            "kind": kind,
            "title": "Spanreed asks" if kind == "prompt" else "Spanreed",
            "body": plain_text(content, PUSH_BODY_MAX),
            "tag": tag,
        }
        task = asyncio.create_task(push.send(user.id, payload))
        self._push_tasks.add(task)
        task.add_done_callback(self._push_tasks.discard)

    async def send_message(self, user: User, content: Content) -> str:
        message_id = uuid.uuid4().hex
        self._publish(
            user.id,
            {"type": "message", "id": message_id, "html": render_html(content)},
        )
        self._announce(user, "message", content)
        return message_id

    async def edit_message(self, user: User, message: Any, content: Content) -> None:
        self._publish(
            user.id,
            {"type": "edit", "id": message, "html": render_html(content)},
        )

    async def delete_message(self, user: User, message: Any) -> bool:
        self._publish(user.id, {"type": "delete", "id": message})
        return True

    async def notify(self, user: User, content: Content) -> None:
        entry = {"ts": time.time(), "html": render_html(content)}
        await redis_api.rpush(inbox_key(user.id), json.dumps(entry))
        await redis_api.ltrim(inbox_key(user.id), -INBOX_MAX, -1)
        self._publish(user.id, {"type": "notification", **entry})
        self._announce(user, "notification", content)

    async def send_multiple_messages(
        self, user: User, contents: list[Content], delay: int
    ) -> None:
        for content in contents[:-1]:
            self._publish(
                user.id,
                {
                    "type": "message",
                    "id": uuid.uuid4().hex,
                    "html": render_html(content),
                },
            )
        # One notification for the batch, about its last message.
        if contents:
            await self.send_message(user, contents[-1])

    async def send_document(self, user: User, file_name: str, data: bytes) -> str:
        feed = self._feed(user.id)
        document_id = uuid.uuid4().hex
        feed.documents[document_id] = (file_name, data)
        while len(feed.documents) > DOCUMENTS_MAX:
            feed.documents.popitem(last=False)
        self._publish(
            user.id,
            {"type": "document", "id": document_id, "name": file_name},
        )
        self._announce(user, "message", Content(f"File: {file_name}", parse_html=False))
        return document_id

    async def render_prompt(
        self, user: User, prompt: PendingPrompt, spec: PromptSpec
    ) -> None:
        event = self._publish(
            user.id,
            {
                "type": "prompt",
                "interaction_id": spec.interaction_id,
                "kind": str(spec.kind),
                "html": render_html(spec.prompt),
                "rows": (
                    choice_rows(spec.choices, spec.columns)
                    if spec.choices is not None
                    else None
                ),
            },
        )
        self._feed(user.id).open_prompt = event
        prompt.surface_state[self.name] = {"rendered": True}
        # The same tag on a re-prompt replaces the earlier notification.
        self._announce(user, "prompt", spec.prompt, tag=f"prompt-{spec.interaction_id}")

    async def _close_prompt(
        self, user: User, prompt: PendingPrompt, reason: str
    ) -> None:
        if not prompt.surface_state.get(self.name):
            return  # never rendered here
        feed = self._feed(user.id)
        if (
            feed.open_prompt is not None
            and feed.open_prompt["interaction_id"] == prompt.interaction_id
        ):
            feed.open_prompt = None
        self._publish(
            user.id,
            {
                "type": "close-prompt",
                "interaction_id": prompt.interaction_id,
                "reason": reason,
            },
        )

    async def dismiss_prompt(self, user: User, prompt: PendingPrompt) -> None:
        await self._close_prompt(user, prompt, "cancelled")

    async def cleanup_prompt(self, user: User, prompt: PendingPrompt) -> None:
        await self._close_prompt(user, prompt, "answered")

    # -- flow status --------------------------------------------------------

    def flow_started(self, user_id: int, flow_id: str, title: str) -> None:
        self._publish(
            user_id, {"type": "flow-started", "flow_id": flow_id, "title": title}
        )

    def record_answer(
        self,
        user_id: int,
        interaction_id: str,
        value: int | str,
        prompt: dict[str, Any] | None,
    ) -> None:
        """Echo the user's answer into the transcript (all open tabs).

        ``prompt`` is the prompt event that was open when the answer came
        in, used to turn a choice index back into its button label.
        """
        text = value if isinstance(value, str) else str(value)
        if (
            isinstance(value, int)
            and prompt is not None
            and prompt["interaction_id"] == interaction_id
        ):
            for row in prompt.get("rows") or []:
                for button in row:
                    if button["value"] == value:
                        text = button["label"]
                        break
        self._publish(user_id, {"type": "answer", "text": text})

    def flow_finished(
        self, user_id: int, flow_id: str, error: str | None = None
    ) -> None:
        """Tell open pages a web-started flow ended (so they unlock)."""
        self._publish(
            user_id, {"type": "flow-finished", "flow_id": flow_id, "error": error}
        )


def _ts(raw: Any) -> float:
    """Return when a kept event was published, or 0 if it cannot be read."""
    try:
        event = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
        return float(event["ts"])
    except (ValueError, TypeError, KeyError):
        return 0.0


async def read_history(
    user_id: int, before: float | None = None
) -> list[dict[str, Any]]:
    """Return the user's chat history of the last days, oldest first.

    With ``before``, only the events published before that time: the page
    has the later ones from the live feed. Each event is marked ``stored``,
    so the page knows that a file it names may be gone.
    """
    cutoff = time.time() - HISTORY_KEPT_FOR.total_seconds()
    events: list[dict[str, Any]] = []
    for raw in await redis_api.lrange(history_key(user_id), 0, -1):
        try:
            event = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
            ts = float(event["ts"])
        except (ValueError, TypeError, KeyError):
            continue
        if ts < cutoff or (before is not None and ts >= before):
            continue
        events.append({**event, "stored": True})
    events.sort(key=lambda event: event["ts"])
    return events


async def read_inbox(user_id: int) -> list[dict[str, Any]]:
    raw_entries = await redis_api.lrange(inbox_key(user_id), 0, -1)
    entries: list[dict[str, Any]] = []
    for raw in raw_entries:
        try:
            entries.append(json.loads(raw.decode() if isinstance(raw, bytes) else raw))
        except ValueError:
            continue
    return entries
