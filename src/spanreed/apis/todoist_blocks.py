"""The Todoist blocks for workflows."""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any, Literal

import yaml

from spanreed.apis.todoist import Todoist
from spanreed.config_form import HELP_KEY, described
from spanreed.workflows.blocks import Action, Block, StepContext
from spanreed.workflows.when import when


_DAY = datetime.timedelta(days=1)


@dataclass
class FindTasksInput:
    """Which tasks to find."""

    label: str = field(
        default="",
        metadata={
            HELP_KEY: "Only tasks that have this label, written without the "
            "“@”. Empty: tasks with any label, or none"
        },
    )
    due: Literal["any", "overdue"] = "any"
    start: str = field(
        default="",
        metadata={
            HELP_KEY: "Only tasks that are due from here on: a day "
            "(2026-12-18), or a time on a day (2026-12-18 20:00), in the "
            "timezone of your profile. Empty: whenever a task is due, and "
            "tasks without a due date too"
        },
    )
    end: str = field(
        default="",
        metadata={
            HELP_KEY: "As the start: a time, or the last day. Empty: the end "
            "of the day of the start"
        },
    )
    query: str = field(
        default="",
        metadata={
            HELP_KEY: "Words that the name or the notes of the task hold. "
            "Empty: every task"
        },
    )


@dataclass
class FoundTask:
    """An open task, in values that a step can show and compare."""

    id: str = described("The id that Todoist gives the task")
    content: str = described("The name of the task")
    description: str = described("The notes of the task")
    due: str = described(
        "When it is due, in the timezone of your profile: “2026-12-13 07:30”, "
        "“2026-12-13”, or empty for a task without a due date",
    )
    recurring: bool = described("Whether the task comes up again and again")
    labels: list[str] = described("The labels of the task, without the “@”")
    link: str = described("The address of the task in Todoist")
    label: str = described(
        "The task in a line, to show it by: Sign the form (2026-12-13 07:30)",
    )


@dataclass
class FindTasksOutput:
    """The tasks that were found."""

    tasks: list[Any] = described(
        "The tasks that were found. “Set due date” takes them",
    )
    count: int = described("How many tasks were found")
    found: list[FoundTask] = described(
        "The same tasks, the earliest due first and the ones without a due "
        "date last. Each has its “content”, its “due” and a “label” to show "
        "it by",
        default_factory=list,
    )
    text: str = described(
        "The labels of the tasks, one on a line. Empty if none was found",
        default="",
    )


def _midnight(day: datetime.date, tz: datetime.tzinfo) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(), tzinfo=tz)


def _due_of(task: Any, tz: datetime.tzinfo) -> datetime.datetime | datetime.date | None:
    """Return when a task is due: a moment in the timezone, a day, or ``None``.

    Todoist gives a time without a timezone for a task whose time is the
    same wherever its owner is. It is read in the timezone of the profile.
    """
    at = getattr(getattr(task, "due", None), "date", None)
    if isinstance(at, datetime.datetime):
        return at.replace(tzinfo=tz) if at.tzinfo is None else at.astimezone(tz)
    return at if isinstance(at, datetime.date) else None


def _link_of(task: Any) -> str:
    return str(
        getattr(task, "url", "") or f"https://app.todoist.com/app/task/{task.id}"
    )


def _found(task: Any, tz: datetime.tzinfo) -> FoundTask:
    at = _due_of(task, tz)
    if isinstance(at, datetime.datetime):
        due = f"{at:%Y-%m-%d %H:%M}"
    else:
        due = at.isoformat() if at else ""
    content = str(task.content)
    return FoundTask(
        id=str(task.id),
        content=content,
        description=str(getattr(task, "description", "") or ""),
        due=due,
        recurring=bool(getattr(getattr(task, "due", None), "is_recurring", False)),
        labels=[str(label) for label in getattr(task, "labels", None) or []],
        link=_link_of(task),
        label=f"{content} ({due})" if due else content,
    )


def _stretch(
    start: str, end: str, tz: datetime.tzinfo
) -> tuple[datetime.datetime, datetime.datetime] | None:
    """Return the stretch of time that was written, or ``None`` for any time."""
    if not start.strip():
        if end.strip():
            raise ValueError("An end needs a start: from when the tasks are due.")
        return None
    first = when(start, tz)
    if not isinstance(first, datetime.datetime):
        first = _midnight(first, tz)
    if not end.strip():
        # To the end of the day that the start is on.
        last = _midnight(first.astimezone(tz).date(), tz) + _DAY
    else:
        written = when(end, tz)
        if isinstance(written, datetime.datetime):
            last = written
        else:
            last = _midnight(written, tz) + _DAY
    if last <= first:
        raise ValueError("The stretch of time ends before it starts.")
    return first, last


def _is_due_in(
    at: datetime.datetime | datetime.date | None,
    stretch: tuple[datetime.datetime, datetime.datetime],
    tz: datetime.tzinfo,
) -> bool:
    """Return whether a task is due in a stretch of time.

    A task that is due on a day, without a time, is due all of that day.
    """
    first, last = stretch
    if at is None:
        return False
    if isinstance(at, datetime.datetime):
        return first <= at < last
    return _midnight(at, tz) < last and _midnight(at, tz) + _DAY > first


def _order(
    at: datetime.datetime | datetime.date | None, tz: datetime.tzinfo
) -> tuple[bool, datetime.datetime]:
    if at is None:
        return True, datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)
    if isinstance(at, datetime.datetime):
        return False, at
    return False, _midnight(at, tz)


class FindTasks(Action[FindTasksInput, FindTasksOutput]):
    """Find open tasks: by a label, by when they are due, by words.

    Everything that is given has to hold for a task. With nothing given,
    every open task is found.
    """

    id = "todoist.find-tasks"
    title = "Find tasks"

    async def run(self, ctx: StepContext, inputs: FindTasksInput) -> FindTasksOutput:
        """Return the open tasks that everything that is given holds for."""
        tz = ctx.user.tzinfo
        stretch = _stretch(inputs.start, inputs.end, tz)
        label = inputs.label.strip().removeprefix("@")
        words = inputs.query.casefold().split()
        todoist = await Todoist.for_user(ctx.user)
        if inputs.due == "overdue":
            if label:
                tasks = await todoist.get_overdue_tasks_with_label(label)
            else:
                tasks = await todoist.get_overdue_tasks()
        elif label and stretch is None and not words:
            tasks = await todoist.get_tasks_with_label(label)
        else:
            tasks = await todoist.get_open_tasks(label)

        kept = []
        for task in tasks:
            at = _due_of(task, tz)
            if stretch is not None and not _is_due_in(at, stretch, tz):
                continue
            held = f"{task.content}\n{getattr(task, 'description', '') or ''}"
            if not all(word in held.casefold() for word in words):
                continue
            kept.append((task, at))
        # The earliest first. Tasks that are due together, or never, stay in
        # the order Todoist gave them.
        kept.sort(key=lambda pair: _order(pair[1], tz))
        found = [_found(task, tz) for task, _ in kept]
        return FindTasksOutput(
            tasks=[task for task, _ in kept],
            count=len(kept),
            found=found,
            text="\n".join(task.label for task in found),
        )


@dataclass
class SetDueDateInput:
    """Which tasks to move, and to when."""

    # Tasks as another Todoist block gave them.
    tasks: list[Any]
    due: Literal["today"] = "today"


@dataclass
class SetDueDateOutput:
    """How many tasks were moved."""

    count: int = described("How many tasks were moved")


class SetDueDate(Action[SetDueDateInput, SetDueDateOutput]):
    """Move tasks to a due date. A recurring task keeps its recurrence."""

    id = "todoist.set-due-date"
    title = "Set due date"

    async def run(self, ctx: StepContext, inputs: SetDueDateInput) -> SetDueDateOutput:
        """Set the due date of every task to today."""
        todoist = await Todoist.for_user(ctx.user)
        for task in inputs.tasks:
            await todoist.set_due_date_to_today(task)
        return SetDueDateOutput(count=len(inputs.tasks))


# -- a tally of dates on a task ------------------------------------------------
#
# One task stands for something that comes up again and again and is paid
# for in one go: the sessions with a therapist. The task is found by a label
# that only it has. Its dates are kept as YAML in a comment of the task,
# between two lines of "---", and the name of the task says what is owed.


async def _tally_task(todoist: Todoist, label: str) -> Any | None:
    """Return the one task that has the label, or ``None`` if there is none."""
    tasks = await todoist.get_tasks_with_label(label)
    if len(tasks) > 1:
        raise RuntimeError(
            f"Expected either zero or exactly one task with the label"
            f" {label}, got {len(tasks)}"
        )
    return tasks[0] if tasks else None


def _tally_of(comment_text: str) -> tuple[list[str], dict[str, Any]]:
    """Return the dates in a comment, and everything its YAML holds."""
    parts = comment_text.split("---")
    if len(parts) != 3:
        raise RuntimeError("The comment with the dates is not as it was written.")
    held = yaml.safe_load(parts[1]) or {}
    dates = held.get("dates") if isinstance(held, dict) else None
    return [str(date) for date in dates or []], held if isinstance(held, dict) else {}


@dataclass
class ReadTallyInput:
    """Which task, which date, and what one date costs."""

    label: str = field(metadata={HELP_KEY: "A label that only this task has"})
    # The date that is about to be added: 2026-11-24.
    date: str
    cost: float = field(
        default=0, metadata={HELP_KEY: "What one date costs. 0: only the dates count"}
    )


@dataclass
class ReadTallyOutput:
    """The dates on the task, and what they would be with the date."""

    found: bool = described("Whether there is a task with the label")
    has_date: bool = described("Whether the task has the date already")
    dates: list[str] = described("The dates the task has")
    new_dates: list[str] = described(
        "The dates with the date added, if it was not there",
    )
    dates_text: str = described("The new dates in one line: 2026-11-17, 2026-11-24")
    total_cost: float = described(
        "What all the new dates cost together. A whole number if it comes "
        "out as one",
    )


class ReadTally(Action[ReadTallyInput, ReadTallyOutput]):
    """Read the dates that are kept on a task, and what one more comes to.

    Nothing is written. "Write the dates to a task" does that, with the
    values this gives.
    """

    id = "todoist.read-tally"
    title = "Get the dates on a task"

    async def run(self, ctx: StepContext, inputs: ReadTallyInput) -> ReadTallyOutput:
        """Return the dates of the task with the label, and the totals."""
        todoist = await Todoist.for_user(ctx.user)
        task = await _tally_task(todoist, inputs.label)
        dates: list[str] = []
        if task is not None:
            comment = await todoist.get_first_comment_with_yaml(task, create=True)
            dates, _ = _tally_of(comment.content)
        has_date = inputs.date in dates
        new_dates = dates if has_date else [*dates, inputs.date]
        total = inputs.cost * len(new_dates)
        return ReadTallyOutput(
            found=task is not None,
            has_date=has_date,
            dates=dates,
            new_dates=new_dates,
            dates_text=", ".join(new_dates),
            total_cost=int(total) if float(total).is_integer() else total,
        )


@dataclass
class WriteTallyInput:
    """Which task, and what to write to it."""

    label: str = field(metadata={HELP_KEY: "A label that only this task has"})
    # The dates to keep on the task: ``new_dates`` of "Get the dates on a task".
    dates: list[str]
    # What the task is called from now on.
    name: str
    project: str | None = field(
        default=None,
        metadata={HELP_KEY: "The id of the project of the task. Empty: the inbox"},
    )


@dataclass
class WriteTallyOutput:
    """What was written."""

    created: bool = described("Whether the task was made just now")
    count: int = described("How many dates the task has now")


class WriteTally(Action[WriteTallyInput, WriteTallyOutput]):
    """Write dates to the task with a label, name it, and make it due today.

    A task that is not there is made. The dates go into a comment of the
    task, as YAML between two lines of "---". Text around them in the
    comment stays.
    """

    id = "todoist.write-tally"
    title = "Write the dates to a task"

    async def run(self, ctx: StepContext, inputs: WriteTallyInput) -> WriteTallyOutput:
        """Write the dates and the name, and set the due date."""
        todoist = await Todoist.for_user(ctx.user)
        task = await _tally_task(todoist, inputs.label)
        if task is None:
            task = await todoist.add_task(
                content=inputs.name,
                labels=[inputs.label],
                project_id=inputs.project,
            )
            await todoist.add_comment(
                task=task, content=_comment_text("", {"dates": inputs.dates}, "")
            )
            created = True
        else:
            comment = await todoist.get_first_comment_with_yaml(task)
            before, _, after = comment.content.split("---")
            _, held = _tally_of(comment.content)
            held["dates"] = list(inputs.dates)
            await todoist.update_task(
                task, content=inputs.name, project_id=inputs.project
            )
            await todoist.update_comment(
                comment, content=_comment_text(before, held, after)
            )
            created = False
        await todoist.set_due_date_to_today(task)
        return WriteTallyOutput(created=created, count=len(inputs.dates))


def _comment_text(before: str, held: dict[str, Any], after: str) -> str:
    """Return a comment with the YAML between two lines of "---".

    The text after the YAML starts on the line after the second "---". A
    line break that is there already is not added to, or the comment would
    grow by an empty line each time it is written.
    """
    return "---\n".join([before, yaml.safe_dump(held), after.removeprefix("\n")])


@dataclass
class CreateTaskInput:
    """The task to make."""

    content: str = field(metadata={HELP_KEY: "The name of the task"})
    due: str = field(
        default="",
        metadata={
            HELP_KEY: "A time on a day (2026-12-13 07:30), in the timezone of "
            "your profile, or a day (2026-12-13). With a time, Todoist "
            "reminds you then, on a plan that has automatic reminders. "
            "Empty: no due date"
        },
    )
    description: str = field(default="", metadata={HELP_KEY: "The notes of the task"})
    labels: list[str] = field(
        default_factory=list, metadata={HELP_KEY: "Labels, without the “@”"}
    )
    project: str | None = field(
        default=None,
        metadata={HELP_KEY: "The id of the project of the task. Empty: the inbox"},
    )


@dataclass
class CreateTaskOutput:
    """The task that was made."""

    id: str = described("The id that Todoist gives the task")
    link: str = described("The address of the task in Todoist")
    content: str = described("The name of the task")
    due: str = described(
        "When it is due, in the timezone of your profile: “2026-12-13 07:30”, "
        "“2026-12-13”, or empty",
    )


class CreateTask(Action[CreateTaskInput, CreateTaskOutput]):
    """Add a task to Todoist.

    A task is made each time this runs: a workflow that runs twice makes
    two of them.
    """

    id = "todoist.create-task"
    title = "Create a task"

    async def run(self, ctx: StepContext, inputs: CreateTaskInput) -> CreateTaskOutput:
        """Make the task, and return it."""
        content = inputs.content.strip()
        if not content:
            raise ValueError("A task needs a name.")
        # The due date is given as a day or as a moment, and not as text for
        # Todoist to read: it reads text in the timezone of the Todoist
        # account, which need not be the one of the profile.
        due: dict[str, Any] = {}
        due_text = ""
        if inputs.due.strip():
            at = when(inputs.due, ctx.user.tzinfo)
            if isinstance(at, datetime.datetime):
                at = at.astimezone(ctx.user.tzinfo)
                due, due_text = {"due_datetime": at}, f"{at:%Y-%m-%d %H:%M}"
            else:
                due, due_text = {"due_date": at}, at.isoformat()
        todoist = await Todoist.for_user(ctx.user)
        task = await todoist.add_task(
            content=content,
            description=inputs.description.strip() or None,
            labels=[label.strip().removeprefix("@") for label in inputs.labels] or None,
            project_id=inputs.project or None,
            **due,
        )
        return CreateTaskOutput(
            id=str(task.id),
            link=_link_of(task),
            content=str(task.content),
            due=due_text,
        )


@dataclass
class TaskIdInput:
    """Which task."""

    task_id: str = field(
        metadata={
            HELP_KEY: "The id that Todoist gives the task, as “Find tasks” gives it"
        }
    )


@dataclass
class CompleteTaskOutput:
    """The task, and what was done to it."""

    id: str = described("The id that Todoist gives the task")
    content: str = described("The name of the task")
    recurring: bool = described(
        "Whether the task comes up again and again. Such a task is not done "
        "but moved on to its next date, and cannot be reopened",
    )
    completed: bool = described(
        "Whether it was completed just now. No: it was done already",
    )


def _task_id(text: str) -> str:
    task_id = text.strip()
    if not task_id:
        raise ValueError("Which task? The task id is empty.")
    return task_id


def _is_recurring(task: Any) -> bool:
    return bool(getattr(getattr(task, "due", None), "is_recurring", False))


class CompleteTask(Action[TaskIdInput, CompleteTaskOutput]):
    """Complete a task.

    A recurring task moves on to its next date, as in Todoist. A task that
    is done already is left as it is.
    """

    id = "todoist.complete-task"
    title = "Complete a task"

    async def run(self, ctx: StepContext, inputs: TaskIdInput) -> CompleteTaskOutput:
        """Complete the task, and return what it was."""
        task_id = _task_id(inputs.task_id)
        todoist = await Todoist.for_user(ctx.user)
        task = await todoist.get_task(task_id)
        done_already = getattr(task, "completed_at", None) is not None
        if not done_already:
            await todoist.complete_task(task_id)
        return CompleteTaskOutput(
            id=str(task.id),
            content=str(task.content),
            recurring=_is_recurring(task),
            completed=not done_already,
        )


@dataclass
class ReopenTaskOutput:
    """The task, and what was done to it."""

    id: str = described("The id that Todoist gives the task")
    content: str = described("The name of the task")
    reopened: bool = described(
        "Whether it was reopened just now. No: it was open already",
    )


class ReopenTask(Action[TaskIdInput, ReopenTaskOutput]):
    """Reopen a completed task.

    A recurring task is refused: completing it only moved it to its next
    date, and Todoist cannot move it back.
    """

    id = "todoist.reopen-task"
    title = "Reopen a task"

    async def run(self, ctx: StepContext, inputs: TaskIdInput) -> ReopenTaskOutput:
        """Reopen the task, and return what it was."""
        task_id = _task_id(inputs.task_id)
        todoist = await Todoist.for_user(ctx.user)
        task = await todoist.get_task(task_id)
        if _is_recurring(task):
            raise ValueError(
                f"“{task.content}” is a recurring task. Completing it moved it "
                "to its next date, and Todoist cannot move it back."
            )
        is_done = getattr(task, "completed_at", None) is not None
        if is_done:
            await todoist.uncomplete_task(task_id)
        return ReopenTaskOutput(
            id=str(task.id), content=str(task.content), reopened=is_done
        )


def todoist_blocks() -> list[Block]:
    """Return the blocks that the Todoist plugin publishes."""
    return [
        FindTasks(),
        SetDueDate(),
        ReadTally(),
        WriteTally(),
        CreateTask(),
        CompleteTask(),
        ReopenTask(),
    ]
