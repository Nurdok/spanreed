import logging
import typing
import uuid
import json
import asyncio
import datetime
import dataclasses
import base64

from spanreed.interaction import MessageHandle

from spanreed.apis import obsidian_watch
from spanreed.plugin import Plugin
from spanreed.service import serve_users
from spanreed.user import User
from spanreed.storage import redis_api
from spanreed.interaction import UserInteractionApi
from spanreed.workflows.blocks import Block

from typing import Any


class ObsidianApiTimeoutError(TimeoutError):
    pass


class ObsidianPluginTooOld(RuntimeError):
    """The Spanreed plugin for Obsidian cannot do what it was asked yet.

    The plugin is installed in the user's Obsidian, and updated there: it
    can be older than this Spanreed. What the error says is for the user.
    """


@dataclasses.dataclass(frozen=True)
class DailyNote:
    """The daily note of one day, as Obsidian has it."""

    # Where the note is in the vault, or where the Daily notes settings of
    # Obsidian would put it. Empty if the plugin for Obsidian is from
    # before it could say.
    path: str
    exists: bool
    # Whether the request that gave this made the note.
    created: bool = False


def note_path(folder: str, title: str) -> str:
    """Return the path of the note with a title, in a folder of the vault.

    The whole title is the name of the note, whatever dots it has:
    "Mr. Mercedes" is ``Mr. Mercedes.md``. A title that names the note with
    its ``.md`` is not given a second one.
    """
    folder = folder.strip("/")
    name = title[:-3] if title.lower().endswith(".md") else title
    return f"{folder + '/' if folder else ''}{name}.md"


def once_md(path: str) -> str | None:
    """Return a path that ends in ``.md.md`` with one ``.md``, else ``None``.

    Such a path was made by putting ``.md`` after a title that had it.
    """
    if not path.lower().endswith(".md.md"):
        return None
    return path[:-6] + ".md"


class ObsidianPlugin(Plugin):
    @classmethod
    def name(cls) -> str:
        return "Obsidian"

    def blocks(self) -> list[Block]:
        """Return the Obsidian blocks for workflows."""
        # Imported here: the blocks import this module for ``ObsidianApi``.
        from spanreed.apis.obsidian_blocks import obsidian_blocks

        return obsidian_blocks()

    async def run(self) -> None:
        """Read what each user's plugin for Obsidian says about itself."""
        await serve_users(self, self._watch)

    @staticmethod
    async def _watch(user: User) -> None:
        """Start to read for one user. The reading is a task of its own."""
        obsidian_watch.start_reading(user)


class ObsidianApi:
    def __init__(self, user: User) -> None:
        self._logger = logging.getLogger(__name__)
        self._user = user
        self._progress_message: MessageHandle | None = None

    @classmethod
    async def for_user(cls, user: User) -> "ObsidianApi":
        return ObsidianApi(user)

    async def _run_progress_bar(
        self,
        attempt: int,
        max_attempts: int,
        timeout_seconds: float,
    ) -> None:
        """Background task that shows a Telegram progress bar after 5s delay.

        Only runs while a user interaction is active. Background syncs
        (health-connect, audible, ...) must never message the user just because
        Obsidian is slow or offline — that unsolicited around-the-clock
        traffic is what repeatedly tripped Telegram flood control.

        Sets self._progress_message when the first message is sent.
        """
        await asyncio.sleep(5)
        bot: UserInteractionApi = await UserInteractionApi.for_user(self._user)
        if not await bot.has_active_user_interaction():
            return
        start_time = asyncio.get_event_loop().time()
        while True:
            elapsed = (
                asyncio.get_event_loop().time() - start_time + 5
            )  # include initial delay
            fraction = min(elapsed / timeout_seconds, 1.0)
            filled = int(fraction * 10)
            bar = "█" * filled + "░" * (10 - filled)
            text = f"⏳ Waiting for Obsidian [{bar}] (attempt {attempt}/{max_attempts})"
            try:
                if self._progress_message is None:
                    self._progress_message = await bot.send_message(
                        text, parse_html=False
                    )
                else:
                    await bot.edit_message_text(self._progress_message, text)
            except Exception:
                pass  # unchanged text, or a send failed during a ban
            await asyncio.sleep(5)

    @staticmethod
    def _summarize_request(request: dict[str, Any]) -> dict[str, Any]:
        """Copy of a request with large binary payloads elided, for logging."""
        import copy

        safe = copy.deepcopy(request)
        params = safe.get("params")
        if isinstance(params, dict) and isinstance(params.get("content"), str):
            content = params["content"]
            if len(content) > 64:
                params["content"] = f"<{len(content)} base64 chars elided>"
        return safe

    async def _send_request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        attempts: int = 3,
        notify: bool = True,
    ) -> Any:
        """Ask the plugin in Obsidian to do something, and return its answer.

        Each try waits 30 seconds for an answer. ``attempts`` says how many
        tries there are. With ``notify`` off, a failure is only raised, and
        not also told to the user: for a request whose step says itself what
        went wrong, and that may run often.
        """
        if params is not None and "filepath" in params:
            if not str(params["filepath"] or "").strip():
                # Before Obsidian is asked: it would look for a note with no
                # name, find none, and a step that skips a missing note
                # would write nothing without a word.
                raise ValueError(
                    "This step names no note: the path is empty. A path that "
                    "comes from “Create daily note” is empty while the "
                    "Spanreed plugin for Obsidian is too old to say where "
                    "the note is. Update the plugin."
                )
        max_attempts = attempts
        request_queue_name: str = f"obsidian-plugin-tasks:{self._user.id}"
        self._progress_message = None

        for attempt in range(1, max_attempts + 1):
            request_id: int = uuid.uuid4().int
            request: dict[str, Any] = {
                # Needs to be a string because the TS JSON parser can't handle ints that big
                "request_id": str(request_id),
                "method": method,
                "params": params or {},
            }
            self._logger.info(
                f"Sending request: {request=} (attempt {attempt}/{max_attempts})"
            )

            try:
                async with asyncio.timeout(
                    datetime.timedelta(seconds=30).total_seconds()
                ):
                    await redis_api.lpush(request_queue_name, json.dumps(request))
            except Exception:
                self._logger.error(f"Failed to send request: {request=}")
                raise

            progress_task = asyncio.create_task(
                self._run_progress_bar(attempt, max_attempts, 30)
            )

            try:
                async with asyncio.timeout(
                    datetime.timedelta(seconds=30).total_seconds()
                ):
                    response_queue_name: str = (
                        f"obsidian-plugin-tasks:{self._user.id}:{request_id}"
                    )
                    self._logger.info(f"Waiting for response on {response_queue_name=}")
                    response: dict = json.loads(
                        # Take the value from the tuple returned by `blpop`, we already know the key
                        (await redis_api.blpop(response_queue_name))[1]
                    )
                    self._logger.info(
                        f"Got response for {method=} on {response_queue_name=}: {response=}"
                    )
            except TimeoutError:
                progress_task.cancel()
                # Delete the request from the queue
                await redis_api.lrem(request_queue_name, 0, json.dumps(request))
                if attempt < max_attempts:
                    self._logger.warning(
                        f"Obsidian API request timed out ({request_id=}), "
                        f"retrying (attempt {attempt}/{max_attempts})"
                    )
                    continue
                # Final attempt failed
                if self._progress_message is not None:
                    try:
                        bot = await UserInteractionApi.for_user(self._user)
                        await bot.edit_message_text(
                            self._progress_message, "❌ Obsidian didn't respond"
                        )
                    except Exception:
                        pass
                raise ObsidianApiTimeoutError(
                    f"Obsidian API request timed out after {max_attempts} attempts ({request_id=})."
                )
            else:
                progress_task.cancel()
                break

        # Clean up progress message on success
        if self._progress_message is not None:
            try:
                bot = await UserInteractionApi.for_user(self._user)
                await bot.delete_message(self._progress_message)
            except Exception:
                pass

        self._logger.info(f"Got response: {response=}")

        if not response["success"]:
            failure = response.get("result")
            if isinstance(failure, str) and failure.startswith("unknown method"):
                # Not a failure of the vault, so not told as one: the plugin
                # in Obsidian is from before this request was added.
                raise ObsidianPluginTooOld(
                    "The Spanreed plugin for Obsidian is too old: it does not "
                    f"know “{method}”. Update the plugin."
                )
            # Elide any large base64 payload (e.g. a write-file's `content`)
            # before building the debug message. Otherwise the message can
            # exceed Telegram's 4096-char limit, and the resulting "Text is too
            # long" send error masks the real failure reason.
            safe_request = self._summarize_request(request)
            msg: str = (
                f"Obsidian API request failed:\n\t{safe_request!r}\n\t{response!r}"
            )
            if len(msg) > 1500:
                msg = msg[:1500] + " …(truncated)"
            # Durable LOW-lane notify, not send_message: this path fires from
            # background syncs too, and must never raise RetryAfter or add to
            # interactive send pressure during a flood-control ban.
            if notify:
                bot = await UserInteractionApi.for_user(self._user)
                await bot.notify(msg)
            result: Any = response.get("result")
            if result == "file not found":
                raise FileNotFoundError(str(result))
            if isinstance(result, str) and "Destination file already exists" in result:
                raise FileExistsError(str(result))
            raise RuntimeError(f"Obsidian request '{method}' failed: {result}")

        return response.get("result", None)

    async def create_daily_note(self, date: datetime.date) -> DailyNote:
        """Create the daily note of a day from its template, unless it is there.

        Obsidian puts it where its Daily notes settings say, and the path
        of what is returned is where that is.

        A plugin for Obsidian from before it took a day creates today's
        note, by the clock of its machine, and does not say where. The
        path is empty then.
        """
        result = await self._send_request(
            "generate-daily-note", {"date": date.isoformat()}
        )
        if isinstance(result, dict) and isinstance(result.get("path"), str):
            return DailyNote(
                path=result["path"], exists=True, created=result.get("created") is True
            )
        return DailyNote(path="", exists=True)

    async def find_daily_note(self, date: datetime.date) -> DailyNote:
        """Return where the daily note of a day is, or would be made.

        Nothing is created. Raise ``ObsidianPluginTooOld`` if the plugin
        for Obsidian is from before it could say.
        """
        result = await self._send_request("get-daily-note", {"date": date.isoformat()})
        if not isinstance(result, dict) or not isinstance(result.get("path"), str):
            raise RuntimeError(
                f"Obsidian did not say where a daily note is: {result!r}"
            )
        return DailyNote(path=result["path"], exists=result.get("exists") is True)

    async def add_value_to_list_property(
        self, filepath: str, property_name: str, value: str
    ) -> None:
        await self._send_request(
            "modify-property",
            {
                "filepath": filepath,
                "operation": "addToList",
                "property": property_name,
                "value": value,
            },
        )

    async def remove_value_from_list_property(
        self, filepath: str, property_name: str, value: str
    ) -> None:
        await self._send_request(
            "modify-property",
            {
                "filepath": filepath,
                "operation": "removeFromList",
                "property": property_name,
                "value": value,
            },
        )

    async def set_value_of_property(
        self,
        filepath: str,
        property_name: str,
        value: str | int | float | list[str],
    ) -> None:
        await self._send_request(
            "modify-property",
            {
                "filepath": filepath,
                "operation": "setSingleValue",
                "property": property_name,
                "value": value,
            },
        )

    async def delete_property(self, filepath: str, property_name: str) -> None:
        await self._send_request(
            "modify-property",
            {
                "filepath": filepath,
                "operation": "deleteProperty",
                "property": property_name,
            },
        )

    async def get_property(self, filepath: str, property_name: str) -> Any:
        property_value: Any = await self._send_request(
            "modify-property",
            {
                "filepath": filepath,
                "operation": "getProperty",
                "property": property_name,
            },
        )
        self._logger.info(f"Got property value: {property_value=}")
        return property_value

    async def query_dataview(self, query: str) -> list[Any] | Any:
        query_result = await self._send_request("query-dataview", {"query": query})
        self._logger.info(f"Got query result: {query_result=}")
        result_type = query_result.get("type", None)
        if result_type == "list":
            return typing.cast(list[Any], query_result["values"])
        if result_type == "table":
            return [
                dataclasses.make_dataclass(
                    "QueryResultRow",
                    [
                        (header_name.lower(), str)
                        for header_name in query_result["headers"]
                    ],
                )(*values)
                for values in query_result["values"]
            ]
        return query_result

    async def run_script(self, path: str, script_input: Any = None) -> Any:
        """Run a script from the vault's script folder, and return its value.

        The plugin runs only scripts in the folder that its settings name,
        and Spanreed cannot change the files there. Obsidian is asked once,
        and a failure is not told besides: the step that runs the script
        says it, and a device may ask for a script every few minutes.
        """
        if not str(path or "").strip():
            raise ValueError("This step names no script: the path is empty.")
        return await self._send_request(
            "run-script",
            {"path": path, "input": script_input},
            attempts=1,
            notify=False,
        )

    async def list_dir(self, dirpath: str) -> list[str]:
        return typing.cast(
            list[str],
            await self._send_request("list-dir", {"dirpath": dirpath}),
        )

    async def read_file(self, filepath: str) -> str:
        return typing.cast(
            str,
            await self._send_request(
                "read-file", {"filepath": filepath, "format": "text"}
            ),
        )

    async def read_binary_file(self, filepath: str) -> bytes:
        content_base64: str = (
            await self._send_request(
                "read-file", {"filepath": filepath, "format": "binary"}
            )
        )["content"]
        return base64.b64decode(content_base64)

    async def write_binary_file(
        self, filepath: str, data: bytes, *, overwrite: bool = False
    ) -> None:
        """Write a binary file into the vault (symmetric to read_binary_file).

        Sends the content base64-encoded via the ``write-file`` method. The
        companion plugin is expected to create any missing parent folders and,
        when ``overwrite`` is false and the file already exists, fail with a
        "Destination file already exists" message (which surfaces here as
        ``FileExistsError``, matching ``move-file``).
        """
        await self._send_request(
            "write-file",
            {
                "filepath": filepath,
                "format": "binary",
                "content": base64.b64encode(data).decode("ascii"),
                "overwrite": overwrite,
            },
        )

    async def append_to_note(
        self, filepath: str, content: str, heading: str | None = None
    ) -> None:
        """Append content to a note, optionally under a specific heading.

        When ``heading`` is given, the content is inserted at the end of that
        heading's section (the heading is created at the end of the note if it
        doesn't exist). Otherwise the content is appended to the end of the note.
        """
        await self._send_request(
            "append-to-note",
            {"filepath": filepath, "content": content, "heading": heading},
        )

    async def move_file(self, from_path: str, to_path: str) -> None:
        await self._send_request("move-file", {"from": from_path, "to": to_path})

    async def delete_file(self, filepath: str) -> None:
        """Delete a file from the vault, for good: it is not moved to the trash."""
        await self._send_request("delete-file", {"filepath": filepath})
