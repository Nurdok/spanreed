"""Tests of a run that gives a value back, of a step that goes on when it
fails, and of a run started from a workflow's web address."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from spanreed.interaction import commands
from spanreed.interaction import engine as turns
from spanreed.test_utils import mock_user_find_by_id, patch_user_interaction
from spanreed.workflows import model, sharing
from spanreed.workflows.asking import AskText, AtAddress, CommandParams
from spanreed.workflows.builtin import ForEach
from spanreed.workflows.calling import CallWorkflow, GiveBack, WhenCalled
from spanreed.workflows.engine import NO_ONE_THERE, WorkflowEngine, may_fail
from spanreed.workflows.model import Step, TriggerSpec, Workflow
from spanreed.workflows.testing import (
    Record,
    TextOutput,
    drain,
    fake_storage,
    registry_of,
    workflow_of,
)
from spanreed.workflows.values import make_again, to_data

USER_ID = 4


def setup_function() -> None:
    commands.reset_registry_for_tests()
    turns.reset_state_for_tests()


def _engine(record: Record) -> WorkflowEngine:
    return WorkflowEngine(
        registry_of(
            record,
            GiveBack(),
            ForEach(),
            WhenCalled(),
            CallWorkflow(),
            AskText(),
            AtAddress(),
        )
    )


def _say(step_id: str, text: str, **fields: Any) -> Step:
    return Step(id=step_id, block="fake.record", inputs={"text": text}, **fields)


def _give(step_id: str, value: Any) -> Step:
    return Step(id=step_id, block="core.return", inputs={"value": value})


def _at_address(*steps: Step, **fields: Any) -> Workflow:
    """Return a workflow that a web address starts, with these steps."""
    values: dict[str, Any] = {
        "id": "wf_hook",
        "user_id": USER_ID,
        "name": "Deck",
        "enabled": True,
    }
    values.update(fields)
    return Workflow(
        trigger=TriggerSpec(
            block="core.webhook",
            params={"inputs": [{"name": "what", "type": "text", "required": False}]},
        ),
        steps=list(steps),
        **values,
    )


def _sleeps() -> Any:
    """Let a run that failed be tried again at once."""
    return patch("spanreed.workflows.engine._sleep", new=AsyncMock())


async def _runs(engine: WorkflowEngine, workflow: Workflow) -> list[dict[str, Any]]:
    return list(reversed(await engine.store.recent_runs(workflow.id, 100)))


# -- Give back a value -------------------------------------------------------


@patch_user_interaction("spanreed.workflows.engine")
def test_a_run_gives_a_value_back_and_ends_as_finished(_: AsyncMock) -> None:
    record = Record()
    workflow = workflow_of(
        _say("before", "before"),
        _give("back", {"todo": "{{ before.length }}", "chips": ["a", "b"]}),
        _say("after", "never"),
        events=["a"],
    )

    async def scenario() -> dict[str, Any]:
        engine = _engine(record)
        await engine.save(workflow)
        await drain(engine, workflow)
        (ran,) = await _runs(engine, workflow)
        await engine.stop()
        return ran

    with fake_storage():
        ran = asyncio.run(scenario())

    assert record.texts == ["before"]
    assert ran["status"] == "finished"
    assert ran["result"] == {"todo": 6, "chips": ["a", "b"]}
    assert ran["steps"][-1]["status"] == "stopped"


@patch_user_interaction("spanreed.workflows.engine")
def test_a_value_given_back_in_a_loop_ends_the_whole_run(_: AsyncMock) -> None:
    record = Record()
    loop = Step(
        id="each",
        block="core.for-each",
        inputs={"items": "{{ [1, 2, 3] }}"},
        steps=[
            _say("say", "item {{ each.item }}"),
            _give("back", "{{ each.item * 10 }}"),
        ],
    )
    workflow = workflow_of(loop, _say("after", "never"), events=["a"])

    async def scenario() -> dict[str, Any]:
        engine = _engine(record)
        await engine.save(workflow)
        await drain(engine, workflow)
        (ran,) = await _runs(engine, workflow)
        await engine.stop()
        return ran

    with fake_storage():
        ran = asyncio.run(scenario())

    assert record.texts == ["item 1"]
    assert (ran["status"], ran["result"]) == ("finished", 10)


@patch_user_interaction("spanreed.workflows.engine")
def test_a_run_that_gives_nothing_back_has_no_result(_: AsyncMock) -> None:
    record = Record()
    workflow = workflow_of(_say("only", "only"), events=["a"])

    async def scenario() -> dict[str, Any]:
        engine = _engine(record)
        await engine.save(workflow)
        await drain(engine, workflow)
        (ran,) = await _runs(engine, workflow)
        await engine.stop()
        return ran

    with fake_storage():
        ran = asyncio.run(scenario())

    assert ran["status"] == "finished"
    assert "result" not in ran


@patch_user_interaction("spanreed.workflows.engine")
def test_a_value_too_large_to_give_back_fails_the_step(_: AsyncMock) -> None:
    record = Record()
    workflow = workflow_of(_give("back", "x" * 200_000), events=["a"])

    async def scenario() -> dict[str, Any]:
        engine = _engine(record)
        await engine.save(workflow)
        await drain(engine, workflow)
        (ran, *_) = await _runs(engine, workflow)
        await engine.stop()
        return ran

    with fake_storage(), _sleeps():
        ran = asyncio.run(scenario())

    assert ran["status"] == "failed"
    assert "result" not in ran


@patch_user_interaction("spanreed.workflows.engine")
def test_running_another_workflow_gives_what_it_gave_back(_: AsyncMock) -> None:
    record = Record()
    part = Workflow(
        id="wf_part",
        user_id=USER_ID,
        name="Counts",
        trigger=TriggerSpec(block="core.called", params={}),
        steps=[_give("back", {"todo": 3})],
    )
    main = workflow_of(
        Step(id="call", block="core.call-workflow", inputs={"workflow": "Counts"}),
        _say("after", "{{ call.status }} {{ call.result.todo }}"),
        events=["a"],
        name="Main",
    )

    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        engine = _engine(record)
        await engine.save(part)
        await engine.save(main)
        await drain(engine, main)
        (ran,) = await _runs(engine, main)
        (called,) = await _runs(engine, part)
        await engine.stop()
        return ran, called

    with fake_storage():
        ran, called = asyncio.run(scenario())

    assert record.texts == ["finished 3"]
    assert ran["steps"][0]["outputs"]["result"] == {"todo": 3}
    assert called["result"] == {"todo": 3}
    # Giving back a value ends only the run that gave it.
    assert ran["status"] == "finished" and "result" not in ran


# -- Go on if it fails -------------------------------------------------------


@patch_user_interaction("spanreed.workflows.engine")
def test_a_step_that_goes_on_when_it_fails_gives_its_error(_: AsyncMock) -> None:
    record = Record()
    record.failures = [RuntimeError("Obsidian is down")]
    workflow = workflow_of(
        _say("chips", "chips", if_fails=model.GO_ON),
        _say("after", "{{ chips.failed }}: {{ chips.error }} ({{ chips.text }})"),
        events=["a"],
    )

    async def scenario() -> dict[str, Any]:
        engine = _engine(record)
        assert engine.problems(workflow) == []
        await engine.save(workflow)
        await drain(engine, workflow)
        (ran,) = await _runs(engine, workflow)
        await engine.stop()
        return ran

    with fake_storage():
        ran = asyncio.run(scenario())

    assert record.texts == ["True: Obsidian is down (None)"]
    assert ran["status"] == "finished"
    failed = ran["steps"][0]
    assert (failed["status"], failed["went_on"]) == ("ok", True)
    assert failed["error"] == "Obsidian is down"
    assert failed["outputs"] == {
        "text": None,
        "length": None,
        "failed": True,
        "error": "Obsidian is down",
    }


@patch_user_interaction("spanreed.workflows.engine")
def test_a_step_that_goes_on_and_works_gives_its_outputs(_: AsyncMock) -> None:
    record = Record()
    workflow = workflow_of(
        _say("chips", "chips", if_fails=model.GO_ON),
        _say("after", "{{ chips.failed }} {{ chips.length }} [{{ chips.error }}]"),
        events=["a"],
    )

    async def scenario() -> dict[str, Any]:
        engine = _engine(record)
        await engine.save(workflow)
        await drain(engine, workflow)
        (ran,) = await _runs(engine, workflow)
        await engine.stop()
        return ran

    with fake_storage():
        ran = asyncio.run(scenario())

    assert record.texts == ["chips", "False 5 []"]
    assert ran["steps"][0]["outputs"] == {
        "text": "chips",
        "length": 5,
        "failed": False,
        "error": "",
    }
    assert "went_on" not in ran["steps"][0]


@patch_user_interaction("spanreed.workflows.engine")
def test_a_step_fails_the_run_as_before_by_default(_: AsyncMock) -> None:
    record = Record()
    record.failures = [RuntimeError("boom")]
    workflow = workflow_of(_say("one", "one"), _say("two", "two"), events=["a"])

    async def scenario() -> dict[str, Any]:
        engine = _engine(record)
        await engine.save(workflow)
        await drain(engine, workflow)
        (ran, *_) = await _runs(engine, workflow)
        await engine.stop()
        return ran

    with fake_storage(), _sleeps():
        ran = asyncio.run(scenario())

    assert ran["status"] == "failed"
    assert ran["steps"][-1]["error"] == "boom"


def test_what_a_step_that_goes_on_gave_is_kept_over_a_restart() -> None:
    shape = may_fail(TextOutput)
    assert may_fail(TextOutput) is shape
    given = shape(failed=True, error="boom")
    again = make_again(shape, to_data(given))
    assert (again.failed, again.error, again.text) == (True, "boom", None)


def test_only_fail_and_go_on_are_what_a_step_does_when_it_fails() -> None:
    engine = _engine(Record())
    wrong = workflow_of(_say("one", "one", if_fails="retry"))
    assert any("if_fails" in found for found in engine.problems(wrong))
    loop = Step(
        id="each",
        block="core.for-each",
        inputs={"items": "{{ [1] }}"},
        steps=[_say("say", "x")],
        if_fails=model.GO_ON,
    )
    found = engine.problems(workflow_of(loop))
    assert any("holds steps" in problem for problem in found)


def test_a_step_that_fails_as_before_is_stored_as_before() -> None:
    workflow = workflow_of(_say("one", "one"), _say("two", "two", if_fails="go on"))
    data = workflow.to_data()
    assert "if_fails" not in data["steps"][0]
    assert data["steps"][1]["if_fails"] == "go on"
    assert Workflow.from_data(data).steps[1].if_fails == "go on"
    exported = sharing.exported(workflow, _engine(Record()).registry)
    assert "if_fails" not in exported["steps"][0]
    assert exported["steps"][1]["if_fails"] == "go on"


# -- From its web address ----------------------------------------------------


@patch_user_interaction("spanreed.workflows.engine")
def test_a_run_from_the_address_gives_back_and_says_nothing(bot: AsyncMock) -> None:
    record = Record()
    workflow = _at_address(
        _say("say", "{{ trigger.inputs.what }}"),
        _give("back", {"got": "{{ trigger.inputs.what }}"}),
    )

    async def scenario() -> dict[str, Any]:
        engine = _engine(record)
        await engine.save(workflow)
        trace = await engine.run_at_address(
            workflow, mock_user_find_by_id(USER_ID), {"what": "creatine"}, "run1"
        )
        await engine.stop()
        return trace

    with fake_storage():
        trace = asyncio.run(scenario())

    assert (trace["id"], trace["status"]) == ("run1", "finished")
    assert trace["result"] == {"got": "creatine"}
    assert trace["at_address"] is True and trace["manual"] is True
    assert record.texts == ["creatine"]
    bot.send_message.assert_not_awaited()


@patch_user_interaction("spanreed.workflows.engine")
def test_a_step_that_asks_fails_in_a_run_from_the_address(bot: AsyncMock) -> None:
    workflow = _at_address(
        Step(id="ask", block="core.ask-text", inputs={"question": "How many?"})
    )

    async def scenario() -> dict[str, Any]:
        engine = _engine(Record())
        await engine.save(workflow)
        trace = await engine.run_at_address(workflow, mock_user_find_by_id(USER_ID), {})
        await engine.stop()
        return trace

    with fake_storage():
        trace = asyncio.run(scenario())

    assert trace["status"] == "failed"
    assert trace["steps"][0]["error"] == NO_ONE_THERE
    bot.request_user_input.assert_not_awaited()
    bot.send_message.assert_not_awaited()


@patch_user_interaction("spanreed.workflows.engine")
def test_a_workflow_it_runs_cannot_ask_either(bot: AsyncMock) -> None:
    part = Workflow(
        id="wf_part",
        user_id=USER_ID,
        name="Asks",
        trigger=TriggerSpec(block="core.called", params={}),
        steps=[Step(id="ask", block="core.ask-text", inputs={"question": "Why?"})],
    )
    workflow = _at_address(
        Step(id="call", block="core.call-workflow", inputs={"workflow": "Asks"})
    )

    async def scenario() -> dict[str, Any]:
        engine = _engine(Record())
        await engine.save(part)
        await engine.save(workflow)
        trace = await engine.run_at_address(workflow, mock_user_find_by_id(USER_ID), {})
        await engine.stop()
        return trace

    with fake_storage():
        trace = asyncio.run(scenario())

    assert trace["status"] == "failed"
    bot.request_user_input.assert_not_awaited()


def test_only_a_workflow_on_with_the_address_trigger_runs_from_it() -> None:
    off = _at_address(_say("say", "x"), enabled=False)
    other = workflow_of(_say("say", "x"), trigger="core.command", enabled=True)
    other.trigger.params = to_data(CommandParams())

    async def scenario() -> None:
        engine = _engine(Record())
        user = mock_user_find_by_id(USER_ID)
        with pytest.raises(ValueError, match="is off"):
            await engine.run_at_address(off, user, {})
        with pytest.raises(ValueError, match="web address"):
            await engine.run_at_address(other, user, {})
        await engine.stop()

    with fake_storage():
        asyncio.run(scenario())


def test_the_address_trigger_is_also_a_command() -> None:
    engine = _engine(Record())
    workflow = _at_address(_say("say", "x"))
    assert engine.at_address(workflow)
    assert engine.can_run_by_hand(workflow)
    assert [entry.name for entry in engine.declared_inputs(workflow)] == ["what"]
