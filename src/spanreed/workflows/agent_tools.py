"""What an agent can do with a user's workflows: the tools of the MCP server.

Each tool is a function of the engine, the user and the arguments the agent
gave. It returns data that goes back to the agent as JSON, or raises
``ToolError`` with a message the agent can act on. A tool only ever reaches
the workflows of its user.

A workflow goes to and from an agent as the JSON of a recipe (see
``spanreed.workflows.sharing``): what "Export" gives. The same checks apply
as in the editor, so an agent cannot store a workflow that could not run.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import inspect
import json
import logging
import typing
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from spanreed import config_form
from spanreed.plugin import Plugin
from spanreed.user import User
from spanreed.web import webhooks
from spanreed.workflows import sharing
from spanreed.workflows.blocks import Action, Block, Trigger
from spanreed.workflows.engine import WorkflowEngine, outcome
from spanreed.workflows.model import Workflow
from spanreed.workflows.recipes import all_recipes
from spanreed.workflows.values import to_data, type_in_words

_logger = logging.getLogger(__name__)

# How long "run_workflow" waits for a run to end before it answers.
RUN_WAIT_S = 20.0
MOST_RUN_WAIT_S = 60.0
RUNS_LISTED = 30
MOST_RUNS_LISTED = 200
# A trace holds what every step received and gave. This many characters of
# it go to an agent: the rest is cut, and the answer says so.
MOST_TRACE = 20_000

INSTRUCTIONS = """\
Spanreed runs a person's workflows: a trigger, then steps, each made of a \
block. These tools read, run, create and change the workflows of the person \
whose token you hold.

A workflow is JSON: {"name", "trigger": {"block", "params"}, "steps": [{"id", \
"block", "inputs", "steps"?, "otherwise"?}]}. Use list_blocks to find blocks \
and describe_blocks for their inputs and outputs before you write one, and \
get_workflow or get_recipe for examples.

- A step id is lower-case letters, digits and "_", unique in the workflow.
- An input can hold {{ ... }} templates (Jinja). They refer to the trigger \
("{{ trigger.date }}"), the run ("{{ run.manual }}") and earlier steps by id \
("{{ find.count }}"). An input that is exactly one {{ ... }} gets the value \
itself (a number, a list), any other text gets text.
- A loop block (core.for-each, core.repeat) holds "steps"; a branch (core.if) \
holds "steps" and "otherwise".
- create_workflow and update_workflow refuse a workflow that cannot run and \
say what is wrong: fix that and call again.
- A new workflow starts turned off. Turn it on with set_workflow_enabled once \
the person wants it running.
- run_workflow starts a workflow that can be started by hand. What it asks \
goes to the person, not to you.
- core.return ("Give back a value") ends the run as finished and gives a \
value back: run_workflow and list_runs show it as "result", and \
core.call-workflow gives it as its output "result".
- A step with "if_fails": "go on" does not fail the run when it fails: it \
gives "failed" (bool) and "error" (text), and the run goes on.
- A workflow with the trigger core.webhook ("When its web address is \
called") runs when a device calls its web address with its token; the \
person makes the token on the workflow's page. Such a run cannot ask: a step \
that asks fails. It is also a command.
- A workflow with the trigger core.command, core.webhook or core.called can \
declare inputs in the trigger's params: {"inputs": [{"name": "supplement", "type": "text", \
"required": true, "allowed": ["creatine", "vitamin_d"]}]}. The types are \
text, number and bool; an optional input can have a "default". Steps read a \
value as "{{ trigger.inputs.supplement }}". run_workflow takes "inputs", a \
value for each declared name, and refuses anything else: the workflow decides \
what a run can be given.
- Some triggers ask the person something before a run by hand, such as which \
days to sync. get_workflow and list_workflows show it as "asks". run_workflow \
takes "answers", by question name, so that the person is not asked: \
{"days": "One date", "date": "2026-05-09"}.
"""


class ToolError(Exception):
    """A tool could not do what it was asked. The message is for the agent."""


@dataclass(frozen=True)
class Tool:
    """One thing an agent can do."""

    name: str
    description: str
    # The JSON schema of the arguments.
    schema: dict[str, Any]
    run: Callable[[WorkflowEngine, User, dict[str, Any]], Awaitable[Any]]
    # Whether it only reads.
    reads_only: bool = False


def _schema(required: list[str] | None = None, **properties: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


_ID = {"type": "string", "description": "The id of the workflow, as wf_…"}


def _text(args: dict[str, Any], name: str) -> str:
    value = args.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"“{name}” is missing: give a text.")
    return value.strip()


async def _own(engine: WorkflowEngine, user: User, args: dict[str, Any]) -> Workflow:
    workflow = await engine.store.get(_text(args, "id"))
    if workflow is None or workflow.user_id != user.id:
        raise ToolError("There is no such workflow. list_workflows gives the ids.")
    return workflow


def _run_summary(trace: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": trace["id"],
        "started_at": trace["started_at"],
        "status": trace["status"],
        "outcome": outcome(trace),
        "manual": trace["manual"],
        # What the run gave back with core.return: null if it gave nothing.
        "result": trace.get("result"),
    }


async def _shown(engine: WorkflowEngine, workflow: Workflow) -> dict[str, Any]:
    """Return a workflow as an agent gets it: its JSON, and how it stands."""
    runs = await engine.store.recent_runs(workflow.id, 1)
    return {
        "id": workflow.id,
        "enabled": workflow.enabled,
        "problems": engine.problems(workflow),
        "can_run_by_hand": engine.can_run_by_hand(workflow),
        "inputs": [entry.shown() for entry in engine.declared_inputs(workflow)],
        "asks": _asks(engine, workflow),
        "last_run": _run_summary(runs[0]) if runs else None,
        "workflow": sharing.exported(workflow, engine.registry),
        **(
            {"webhook": await _webhook(workflow)} if engine.at_address(workflow) else {}
        ),
    }


def _asks(engine: WorkflowEngine, workflow: Workflow) -> list[dict[str, Any]]:
    """Return what a run by hand of a workflow asks, as run_workflow answers it."""
    return [question.shown() for question in engine.manual_questions(workflow)]


async def _webhook(workflow: Workflow) -> dict[str, Any]:
    """Return the web address of a workflow, and whether it has a token.

    Never the token: only the person sees it, once, on the workflow's page.
    """
    hook = await webhooks.of_workflow(workflow.id)
    return {
        "address": hook.address if hook else None,
        "has_token": bool(hook and hook.has_token),
        "note": "The person makes, rotates and revokes the token on the "
        "workflow's page. A POST to the address with the token runs it.",
    }


# -- reading ---------------------------------------------------------------------


async def _list_workflows(
    engine: WorkflowEngine, user: User, args: dict[str, Any]
) -> Any:
    listed = []
    for workflow in await engine.store.list_for_user(user.id):
        runs = await engine.store.recent_runs(workflow.id, 1)
        problems = engine.problems(workflow)
        listed.append(
            {
                "id": workflow.id,
                "name": workflow.name,
                "enabled": workflow.enabled,
                "trigger": workflow.trigger.block,
                "can_run_by_hand": engine.can_run_by_hand(workflow),
                "inputs": [entry.shown() for entry in engine.declared_inputs(workflow)],
                "asks": _asks(engine, workflow),
                "problem": problems[0] if problems else None,
                "last_run": _run_summary(runs[0]) if runs else None,
                "edited_at": workflow.edited_at,
            }
        )
    return {"workflows": listed}


async def _get_workflow(
    engine: WorkflowEngine, user: User, args: dict[str, Any]
) -> Any:
    return await _shown(engine, await _own(engine, user, args))


def _about(block: Block) -> str:
    """Return what a block does: the first paragraph of its docstring."""
    doc = inspect.getdoc(type(block)) or ""
    return " ".join(doc.split("\n\n")[0].split())


def _kind(block: Block) -> str:
    return "trigger" if isinstance(block, Trigger) else block.kind.value


def _values(cls: type[Any]) -> list[dict[str, Any]]:
    """Return the fields of an input or an output, each with what it is."""
    hints = typing.get_type_hints(cls)
    described = []
    for field in dataclasses.fields(cls):
        value: dict[str, Any] = {
            "name": field.name,
            "type": type_in_words(hints[field.name]),
        }
        text = str(field.metadata.get(config_form.HELP_KEY, ""))
        if text:
            value["help"] = text
        if field.default is not dataclasses.MISSING:
            value["default"] = to_data(field.default)
        elif field.default_factory is not dataclasses.MISSING:
            value["default"] = to_data(field.default_factory())
        else:
            value["required"] = True
        described.append(value)
    return described


def _outputs(cls: type[Any]) -> list[dict[str, Any]]:
    return [
        {key: value[key] for key in ("name", "type", "help") if key in value}
        for value in _values(cls)
    ]


async def _registered(user: User, engine: WorkflowEngine) -> dict[str, bool]:
    """Return, for each plugin that publishes blocks, whether the user has it."""
    found: dict[str, bool] = {}
    for block in engine.registry.all():
        plugin = engine.registry.plugin_of(block.id)
        if plugin.canonical_name() not in found:
            found[plugin.canonical_name()] = await plugin.is_registered(user)
    return found


async def _list_blocks(engine: WorkflowEngine, user: User, args: dict[str, Any]) -> Any:
    query = args.get("query", "")
    if not isinstance(query, str):
        raise ToolError("“query” is a text.")
    words = query.lower().split()
    registered = await _registered(user, engine)
    listed = []
    for block in engine.registry.all():
        plugin = engine.registry.plugin_of(block.id)
        entry: dict[str, Any] = {
            "id": block.id,
            "title": block.title,
            "kind": _kind(block),
            "plugin": plugin.name(),
            "about": _about(block),
        }
        text = " ".join(str(value) for value in entry.values()).lower()
        if not all(word in text for word in words):
            continue
        if not registered[plugin.canonical_name()]:
            entry["not_set_up"] = True
        listed.append(entry)
    return {"blocks": listed}


async def _describe_blocks(
    engine: WorkflowEngine, user: User, args: dict[str, Any]
) -> Any:
    ids = args.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > 30:
        raise ToolError("“ids” is a list of 1 to 30 block ids.")
    described = []
    for block_id in ids:
        block = engine.registry.get(block_id) if isinstance(block_id, str) else None
        if block is None:
            raise ToolError(f"There is no block “{block_id}”. list_blocks gives them.")
        entry: dict[str, Any] = {
            "id": block.id,
            "title": block.title,
            "kind": _kind(block),
            "plugin": engine.registry.plugin_of(block.id).name(),
            "about": " ".join((inspect.getdoc(type(block)) or "").split()),
        }
        if isinstance(block, Trigger):
            entry["params"] = _values(block.Params)
            entry["outputs"] = _outputs(block.Event)
            entry["can_run_by_hand"] = block.Manual is not None
        elif isinstance(block, Action):
            entry["inputs"] = _values(block.Input)
            entry["outputs"] = _outputs(block.Output)
            lanes = [name for name, _ in block.lanes()]
            if lanes:
                entry["holds"] = lanes
        described.append(entry)
    return {"blocks": described}


async def _list_recipes(
    engine: WorkflowEngine, user: User, args: dict[str, Any]
) -> Any:
    have = {workflow.recipe for workflow in await engine.store.list_for_user(user.id)}
    return {
        "recipes": [
            {
                "id": recipe.id,
                "name": recipe.name,
                "description": recipe.description,
                "requires": recipe.requires,
                "installed": recipe.id in have,
            }
            for recipe in all_recipes().values()
        ]
    }


async def _get_recipe(engine: WorkflowEngine, user: User, args: dict[str, Any]) -> Any:
    recipe = all_recipes().get(_text(args, "id"))
    if recipe is None:
        raise ToolError("There is no such recipe. list_recipes gives the ids.")
    return {"recipe": dataclasses.asdict(recipe)}


def _time_arg(args: dict[str, Any], name: str) -> datetime.datetime | None:
    """Return a time given as ISO text: a date alone is its midnight, in UTC."""
    value = args.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ToolError(f"“{name}” must be a date or a time, as ISO text.")
    try:
        when = datetime.datetime.fromisoformat(value.strip())
    except ValueError:
        raise ToolError(
            f"“{name}” is not a date or a time: give ISO text, such as "
            "2026-12-10 or 2026-12-10T08:00:00+02:00."
        ) from None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return when


async def _list_runs(engine: WorkflowEngine, user: User, args: dict[str, Any]) -> Any:
    workflow = await _own(engine, user, args)
    limit = args.get("limit", RUNS_LISTED)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ToolError("“limit” must be a whole number, 1 or more.")
    limit = min(limit, MOST_RUNS_LISTED)
    runs, more = await engine.store.runs(
        workflow.id,
        limit,
        since=_time_arg(args, "since"),
        before=_time_arg(args, "before"),
    )
    shown: dict[str, Any] = {"runs": [_run_summary(run) for run in runs]}
    shown["more"] = more
    if more:
        shown["note"] = (
            "There are more runs. For the next ones, call again with "
            f"before={runs[-1]['started_at']}."
        )
    return shown


def _cut(trace: dict[str, Any]) -> dict[str, Any]:
    """Return a run with its steps, or without them if they are too long."""
    shown = {**_run_summary(trace), "trigger": trace.get("trigger")}
    steps = json.dumps(trace.get("steps", []), ensure_ascii=False, default=str)
    if len(steps) <= MOST_TRACE:
        shown["steps"] = trace.get("steps", [])
    else:
        shown["steps_cut"] = steps[:MOST_TRACE]
        shown["note"] = (
            f"The steps are {len(steps)} characters as JSON. Only the first "
            f"{MOST_TRACE} are here, as text."
        )
    return shown


async def _get_run(engine: WorkflowEngine, user: User, args: dict[str, Any]) -> Any:
    workflow = await _own(engine, user, args)
    trace = await engine.store.find_run(workflow.id, _text(args, "run_id"))
    if trace is None:
        raise ToolError("There is no such run. list_runs gives the ids of the runs.")
    return {"run": _cut(trace)}


# -- changing --------------------------------------------------------------------


def _problems(e: sharing.NotAWorkflow) -> ToolError:
    return ToolError(
        "This workflow cannot be stored:\n" + "\n".join(f"- {p}" for p in e.problems)
    )


async def _create_workflow(
    engine: WorkflowEngine, user: User, args: dict[str, Any]
) -> Any:
    given, recipe_id = args.get("workflow"), args.get("recipe")
    if (given is None) == (recipe_id is None):
        raise ToolError("Give “workflow”, the JSON of one, or “recipe”, an id.")
    if recipe_id is not None:
        recipe = all_recipes().get(recipe_id) if isinstance(recipe_id, str) else None
        if recipe is None:
            raise ToolError("There is no such recipe. list_recipes gives the ids.")
        missing = [
            plugin.name()
            for plugin in await Plugin.get_all_plugins()
            if plugin.canonical_name() in recipe.requires
            and not await plugin.is_registered(user)
        ]
        if missing:
            raise ToolError(
                f"“{recipe.name}” needs {' and '.join(missing)}, which the "
                "person has not set up. They do that with “Manage plugins”."
            )

        def off(workflow: Workflow) -> None:
            workflow.enabled = False

        workflow = await engine.install(user, recipe, off)
    else:
        mine = await engine.store.list_for_user(user.id)
        try:
            workflow = sharing.imported(
                given, user.id, engine.registry, {w.name for w in mine}
            )
        except sharing.NotAWorkflow as e:
            raise _problems(e) from None
        workflow.mark_edited()
        await engine.save(workflow)
    _logger.info(f"An agent of user {user.id} added workflow {workflow.id}")
    return await _shown(engine, workflow)


async def _update_workflow(
    engine: WorkflowEngine, user: User, args: dict[str, Any]
) -> Any:
    workflow = await _own(engine, user, args)
    try:
        # No name is taken: the workflow keeps the name it is given.
        parsed = sharing.imported(args.get("workflow"), user.id, engine.registry, set())
    except sharing.NotAWorkflow as e:
        raise _problems(e) from None
    others = await engine.store.list_for_user(user.id)
    if any(w.name == parsed.name and w.id != workflow.id for w in others):
        raise ToolError(
            f"Another workflow is called “{parsed.name}”. A workflow is run by "
            "its name, so give this one another."
        )
    edited = dataclasses.replace(
        workflow,
        name=parsed.name,
        trigger=parsed.trigger,
        steps=parsed.steps,
        command_name=parsed.command_name,
        command_hidden=parsed.command_hidden,
    )
    edited.mark_edited()
    if edited.trigger.block != workflow.trigger.block:
        # What the old trigger remembers would not fit the new one.
        await engine.change_trigger(edited)
    else:
        await engine.save(edited)
    _logger.info(f"An agent of user {user.id} edited workflow {edited.id}")
    return await _shown(engine, edited)


async def _set_enabled(engine: WorkflowEngine, user: User, args: dict[str, Any]) -> Any:
    workflow = await _own(engine, user, args)
    enabled = args.get("enabled")
    if not isinstance(enabled, bool):
        raise ToolError("“enabled” is true or false.")
    if enabled:
        found = engine.problems(workflow)
        if found:
            raise ToolError(f"This workflow cannot run yet. {found[0]}")
    workflow.enabled = enabled
    workflow.mark_edited()
    await engine.save(workflow)
    _logger.info(
        f"An agent of user {user.id} turned workflow {workflow.id}"
        f" {'on' if enabled else 'off'}"
    )
    return await _shown(engine, workflow)


async def _delete_workflow(
    engine: WorkflowEngine, user: User, args: dict[str, Any]
) -> Any:
    workflow = await _own(engine, user, args)
    await engine.delete(workflow)
    _logger.info(f"An agent of user {user.id} deleted workflow {workflow.id}")
    return {"deleted": workflow.id, "name": workflow.name}


# The runs that were started and are not over, so that they are not
# collected while they run.
_running: set[asyncio.Task[None]] = set()


async def _run_workflow(
    engine: WorkflowEngine, user: User, args: dict[str, Any]
) -> Any:
    workflow = await _own(engine, user, args)
    found = engine.problems(workflow)
    if found:
        raise ToolError(f"This workflow cannot run. {found[0]}")
    if not engine.can_run_by_hand(workflow):
        raise ToolError(
            "This workflow cannot be started by hand: its trigger starts it. "
            "A workflow with the trigger core.command, core.webhook or "
            "core.called can."
        )
    wait = args.get("wait_seconds", RUN_WAIT_S)
    if isinstance(wait, bool) or not isinstance(wait, (int, float)) or wait < 0:
        raise ToolError("“wait_seconds” is a number of seconds, 0 or more.")
    try:
        # Checked before anything runs. The person is not asked for what is
        # missing: the one who starts the run gives its values.
        inputs = engine.checked_inputs(workflow, args.get("inputs"))
        answers = args.get("answers")
        if answers is not None:
            answers = engine.checked_answers(workflow, answers)
    except ValueError as e:
        raise ToolError(f"The run was not started. {e}") from None
    before = {run["id"] for run in await engine.store.recent_runs(workflow.id, 50)}
    task = asyncio.create_task(
        engine.run_by_hand(workflow.id, user, inputs, answers),
        name=f"agent-run-{workflow.id}",
    )
    _running.add(task)
    task.add_done_callback(_running.discard)
    _logger.info(
        f"An agent of user {user.id} started workflow {workflow.id} with the "
        f"inputs {sorted(inputs)}"
    )
    await asyncio.wait({task}, timeout=min(float(wait), MOST_RUN_WAIT_S))
    new = [
        run
        for run in await engine.store.recent_runs(workflow.id, 50)
        if run["id"] not in before
    ]
    if not task.done():
        return {
            "started": True,
            "over": False,
            "note": "The run is still going: it may be waiting for the person "
            "to answer. list_runs shows how it ended once it has.",
            "runs": [_run_summary(run) for run in new],
        }
    if task.exception() is not None:
        raise ToolError(f"The run could not be started: {task.exception()}")
    return {"started": True, "over": True, "runs": [_cut(run) for run in new]}


TOOLS: tuple[Tool, ...] = (
    Tool(
        "list_workflows",
        "List the person's workflows: id, name, whether each is on, its "
        "trigger, the inputs that run_workflow can give it, and how its "
        "last run went.",
        _schema(),
        _list_workflows,
        reads_only=True,
    ),
    Tool(
        "get_workflow",
        "Get one workflow as JSON (its trigger and steps, as update_workflow "
        "takes them), with whether it is on, what keeps it from running, and "
        "the inputs that run_workflow can give it.",
        _schema(["id"], id=_ID),
        _get_workflow,
        reads_only=True,
    ),
    Tool(
        "list_blocks",
        "List the blocks that a workflow can be made of: triggers, actions, "
        "logic and questions. “query” keeps the ones whose id, title, plugin "
        "or description has every word of it.",
        _schema(query={"type": "string", "description": "Words to look for"}),
        _list_blocks,
        reads_only=True,
    ),
    Tool(
        "describe_blocks",
        "Describe blocks in full: what each does, its inputs (or the params "
        "of a trigger) with types, defaults and which are required, and the "
        "outputs that later steps can refer to.",
        _schema(
            ["ids"],
            ids={
                "type": "array",
                "items": {"type": "string"},
                "description": "Block ids, such as core.if",
            },
        ),
        _describe_blocks,
        reads_only=True,
    ),
    Tool(
        "list_recipes",
        "List the workflows that ship with Spanreed, ready to be added.",
        _schema(),
        _list_recipes,
        reads_only=True,
    ),
    Tool(
        "get_recipe",
        "Get a recipe as JSON: a worked example of a workflow.",
        _schema(["id"], id={"type": "string", "description": "The id of the recipe"}),
        _get_recipe,
        reads_only=True,
    ),
    Tool(
        "list_runs",
        "List the runs of a workflow, newest first: when, and how each ended. "
        "The runs of the last 7 days are kept, and always the last 100. "
        "“since” and “before” pick the runs that started in a span of time, "
        "and “more” says whether there are more than “limit”.",
        _schema(
            ["id"],
            id=_ID,
            since={
                "type": "string",
                "description": "Only runs that started at this time or later: "
                "ISO text, such as 2026-12-10 or 2026-12-10T08:00:00+02:00. A "
                "date alone is its midnight in UTC, as is a time with no offset.",
            },
            before={
                "type": "string",
                "description": "Only runs that started before this time, as "
                "“since”. To page, give the started_at of the last run listed.",
            },
            limit={
                "type": "integer",
                "minimum": 1,
                "maximum": MOST_RUNS_LISTED,
                "description": f"How many runs at most: {RUNS_LISTED} if not "
                f"given, {MOST_RUNS_LISTED} at most.",
            },
        ),
        _list_runs,
        reads_only=True,
    ),
    Tool(
        "get_run",
        "Get one run of a workflow with what each step received and gave.",
        _schema(
            ["id", "run_id"],
            id=_ID,
            run_id={"type": "string", "description": "The id of the run"},
        ),
        _get_run,
        reads_only=True,
    ),
    Tool(
        "create_workflow",
        "Add a workflow, from its JSON or from a recipe. It starts turned "
        "off. A workflow that could not run is refused, with what is wrong.",
        _schema(
            workflow={
                "type": "object",
                "description": "A workflow: name, trigger {block, params} and "
                "steps [{id, block, inputs, steps?, otherwise?}]",
            },
            recipe={"type": "string", "description": "The id of a recipe"},
        ),
        _create_workflow,
    ),
    Tool(
        "update_workflow",
        "Replace the name, trigger and steps of a workflow with the JSON "
        "given: send the whole workflow, as get_workflow gives it, with the "
        "changes made. Whether it is on, its history and what it remembers "
        "stay. Another trigger starts fresh.",
        _schema(
            ["id", "workflow"],
            id=_ID,
            workflow={"type": "object", "description": "The whole workflow"},
        ),
        _update_workflow,
    ),
    Tool(
        "set_workflow_enabled",
        "Turn a workflow on or off. One that is on runs when its trigger " "fires.",
        _schema(["id", "enabled"], id=_ID, enabled={"type": "boolean"}),
        _set_enabled,
    ),
    Tool(
        "delete_workflow",
        "Delete a workflow with its history and what it remembers. This "
        "cannot be undone: ask the person first.",
        _schema(["id"], id=_ID),
        _delete_workflow,
    ),
    Tool(
        "run_workflow",
        "Start a workflow that can be started by hand, as its command does, "
        "and wait a little for it to end. What it says and asks goes to the "
        "person on their own surfaces, not here. A workflow takes only the "
        "inputs that it declares, which get_workflow and list_workflows "
        "show as “inputs”: anything else, a required one that is missing, "
        "or a value that is not allowed is refused, and nothing runs. A "
        "trigger that asks something first, shown as “asks”, asks the "
        "person unless “answers” are given.",
        _schema(
            ["id"],
            id=_ID,
            inputs={
                "type": "object",
                "description": "A value for each input that the workflow "
                'declares, by name: {"supplement": "creatine"}. Leave '
                "out for a workflow that declares none",
            },
            answers={
                "type": "object",
                "description": "An answer to each question that the "
                "trigger asks before a run by hand (“asks”), by name: "
                '{"days": "One date", "date": "2026-05-09"}. Leave out to '
                "let the person answer",
            },
            wait_seconds={
                "type": "number",
                "description": f"How long to wait for the run to end, up to "
                f"{MOST_RUN_WAIT_S:.0f}. {RUN_WAIT_S:.0f} unless given",
            },
        ),
        _run_workflow,
    ),
)

BY_NAME = {tool.name: tool for tool in TOOLS}
