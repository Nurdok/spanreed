"""Tests for the web address of a workflow: its token, and calling it."""

import asyncio
import logging
from typing import Any
from unittest.mock import patch

import pytest

from spanreed.web import routes, webhooks
from spanreed.web.mcp_test import _mcp_app, _ok
from spanreed.web.routes_test import H, OTHER_USER_ID, USER_ID, _login
from spanreed.web.workflow_routes_test import _install, _workflows_app
from spanreed.web import workflow_routes_test
from spanreed.workflows.engine import WorkflowEngine
from spanreed.workflows.model import Step, TriggerSpec, Workflow


def setup_function() -> None:
    workflow_routes_test.setup_function()
    routes.HOOK_CALLS.reset()
    routes.HOOK_FAILED_CHECKS.reset()


def _deck(user_id: int = USER_ID, **fields: Any) -> Workflow:
    """Return a workflow that a device runs from its address, and that gives back."""
    values: dict[str, Any] = {"id": "wf_deck", "name": "Deck tiles", "enabled": True}
    values.update(fields)
    return Workflow(
        user_id=user_id,
        trigger=TriggerSpec(
            block="core.webhook",
            params={
                "inputs": [
                    {"name": "what", "type": "text", "required": False, "default": ""}
                ]
            },
        ),
        steps=[
            Step(
                id="back",
                block="core.return",
                inputs={"value": {"got": "{{ trigger.inputs.what }}", "todo": 3}},
            )
        ],
        **values,
    )


async def _token(client: Any, workflow: Workflow) -> tuple[str, str]:
    """Make a token for a workflow on its page. Return its hook id and the token."""
    made = await client.post(f"/app/api/workflows/{workflow.id}/webhook", headers=H)
    assert made.status_code == 200
    body = await made.get_json()
    return body["address"].rsplit("/", 1)[1], body["token"]


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _call(client: Any, hook_id: str, token: str | None, **body: Any) -> Any:
    headers = _bearer(token) if token is not None else {}
    return await client.post(f"/app/hooks/{hook_id}", json=body, headers=headers)


async def _runs(engine: WorkflowEngine, workflow: Workflow) -> list[dict[str, Any]]:
    return await engine.store.recent_runs(workflow.id, 100)


def test_the_page_makes_a_token_and_the_address_runs_the_workflow(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    async def run() -> None:
        async with _workflows_app() as (client, engine, telegram):
            workflow = _deck()
            await engine.save(workflow)
            await _login(client)
            before = await (
                await client.get(f"/app/api/workflows/{workflow.id}")
            ).get_json()
            hook_id, token = await _token(client, workflow)
            shown = await (
                await client.get(f"/app/api/workflows/{workflow.id}")
            ).get_json()

            called = await _call(client, hook_id, token, inputs={"what": "chips"})
            answer = await called.get_json()

            assert before["webhook"] == {
                "address": None,
                "has_token": False,
                "token_created": "",
            }
            assert hook_id.startswith("wh_")
            assert token.startswith("spanreed_hook_")
            assert shown["webhook"]["address"] == webhooks.address_of(hook_id)
            assert shown["webhook"]["has_token"] is True
            assert token not in str(shown)
            assert called.status_code == 200
            assert answer["status"] == "finished"
            assert answer["outcome"] == "finished."
            assert answer["result"] == {"got": "chips", "todo": 3}
            (ran,) = await _runs(engine, workflow)
            assert (ran["id"], ran["at_address"]) == (answer["run_id"], True)
            assert ran["result"] == {"got": "chips", "todo": 3}
            # A run from the address says nothing in a conversation.
            assert telegram.sent == []

    asyncio.run(run())
    assert "spanreed_hook_" not in caplog.text
    assert "chips" not in caplog.text


def test_a_call_without_the_right_token_runs_nothing() -> None:
    async def run() -> None:
        async with _workflows_app() as (client, engine, _):
            workflow = _deck()
            await engine.save(workflow)
            await _login(client)
            hook_id, token = await _token(client, workflow)

            responses = [
                await _call(client, hook_id, None),
                await _call(client, hook_id, "spanreed_hook_wrong"),
                await _call(client, hook_id, token[:-1]),
                await _call(client, "wh_nothing", token),
                await _call(client, "anything", token),
                await client.post(
                    f"/app/hooks/{hook_id}", headers={"Authorization": f"Basic {token}"}
                ),
            ]

            assert [r.status_code for r in responses] == [401] * 6
            # Whoever calls cannot tell a wrong address from a wrong token.
            answers = {str(await r.get_json()) for r in responses}
            assert len(answers) == 1
            assert await _runs(engine, workflow) == []

    asyncio.run(run())


def test_only_a_post_runs_the_workflow() -> None:
    async def run() -> None:
        async with _workflows_app() as (client, engine, _):
            workflow = _deck()
            await engine.save(workflow)
            await _login(client)
            hook_id, token = await _token(client, workflow)

            for method in ("GET", "PUT", "DELETE", "PATCH"):
                response = await client.open(
                    f"/app/hooks/{hook_id}", method=method, headers=_bearer(token)
                )
                assert response.status_code == 405, method
                assert response.headers["Allow"] == "POST"
            assert await _runs(engine, workflow) == []

    asyncio.run(run())


def test_inputs_that_the_workflow_does_not_declare_run_nothing() -> None:
    async def run() -> None:
        async with _workflows_app() as (client, engine, _):
            workflow = _deck()
            await engine.save(workflow)
            await _login(client)
            hook_id, token = await _token(client, workflow)

            unknown = await _call(client, hook_id, token, inputs={"nope": 1})
            not_text = await _call(client, hook_id, token, inputs={"what": 3})
            no_object = await client.post(
                f"/app/hooks/{hook_id}", json=[1], headers=_bearer(token)
            )
            no_json = await client.post(
                f"/app/hooks/{hook_id}", data="{", headers=_bearer(token)
            )
            bad_wait = await _call(client, hook_id, token, wait=600)
            empty = await client.post(f"/app/hooks/{hook_id}", headers=_bearer(token))

            assert [
                r.status_code for r in (unknown, not_text, no_object, no_json, bad_wait)
            ] == [400] * 5
            assert "nope" in (await unknown.get_json())["error"]
            # No body at all is a run with no inputs.
            assert empty.status_code == 200
            assert len(await _runs(engine, workflow)) == 1

    asyncio.run(run())


def test_a_workflow_that_is_off_says_so_only_to_its_token() -> None:
    async def run() -> None:
        async with _workflows_app() as (client, engine, _):
            workflow = _deck()
            await engine.save(workflow)
            await _login(client)
            hook_id, token = await _token(client, workflow)
            workflow.enabled = False
            await engine.save(workflow)

            right = await _call(client, hook_id, token)
            wrong = await _call(client, hook_id, "spanreed_hook_wrong")

            assert right.status_code == 409
            assert "off" in (await right.get_json())["error"]
            assert wrong.status_code == 401
            assert await _runs(engine, workflow) == []

    asyncio.run(run())


def test_a_run_that_takes_long_is_answered_with_its_id() -> None:
    async def run() -> None:
        async with _workflows_app() as (client, engine, _):
            workflow = _deck()
            await engine.save(workflow)
            await _login(client)
            hook_id, token = await _token(client, workflow)
            go_on = asyncio.Event()
            real = engine.run_at_address

            async def slow(*args: Any) -> dict[str, Any]:
                await go_on.wait()
                return await real(*args)

            with patch.object(engine, "run_at_address", new=slow):
                called = await _call(client, hook_id, token, wait=0.05)
                answer = await called.get_json()
                assert called.status_code == 202
                assert answer["status"] == "running"
                go_on.set()
                # The run goes on after the answer, and is kept.
                for _ in range(100):
                    if await _runs(engine, workflow):
                        break
                    await asyncio.sleep(0.01)
            (ran,) = await _runs(engine, workflow)
            assert ran["id"] == answer["run_id"]

    asyncio.run(run())


def test_an_address_is_called_at_most_so_often() -> None:
    async def run() -> None:
        async with _workflows_app() as (client, engine, _):
            workflow = _deck()
            await engine.save(workflow)
            await _login(client)
            hook_id, token = await _token(client, workflow)

            with patch.object(routes, "HOOK_CALLS", webhooks.Limit(2)):
                answers = [await _call(client, hook_id, token) for _ in range(3)]

            assert [r.status_code for r in answers] == [200, 200, 429]
            assert int(answers[2].headers["Retry-After"]) > 0
            assert len(await _runs(engine, workflow)) == 2

    asyncio.run(run())


def test_a_client_that_tries_tokens_is_stopped() -> None:
    async def run() -> None:
        async with _workflows_app() as (client, engine, _):
            workflow = _deck()
            await engine.save(workflow)
            await _login(client)
            hook_id, token = await _token(client, workflow)

            with patch.object(routes, "HOOK_FAILED_CHECKS", webhooks.Limit(2)):
                wrong = [
                    await _call(client, hook_id, f"spanreed_hook_{n}") for n in range(2)
                ]
                then = await _call(client, hook_id, token)

            assert [r.status_code for r in wrong] == [401, 401]
            assert then.status_code == 429
            assert await _runs(engine, workflow) == []

    asyncio.run(run())


def test_a_new_token_stops_the_old_one_and_revoking_stops_both() -> None:
    async def run() -> None:
        async with _workflows_app() as (client, engine, _):
            workflow = _deck()
            await engine.save(workflow)
            await _login(client)
            hook_id, old = await _token(client, workflow)
            again, new = await _token(client, workflow)

            with_old = await _call(client, hook_id, old)
            with_new = await _call(client, hook_id, new)
            revoked = await client.delete(
                f"/app/api/workflows/{workflow.id}/webhook", headers=H
            )
            after = await _call(client, hook_id, new)
            shown = await (
                await client.get(f"/app/api/workflows/{workflow.id}")
            ).get_json()
            twice = await client.delete(
                f"/app/api/workflows/{workflow.id}/webhook", headers=H
            )

            assert again == hook_id
            assert (with_old.status_code, with_new.status_code) == (401, 200)
            assert (await revoked.get_json())["revoked"] is True
            assert after.status_code == 401
            assert shown["webhook"]["has_token"] is False
            assert shown["webhook"]["address"] == webhooks.address_of(hook_id)
            assert (await twice.get_json())["revoked"] is False

    asyncio.run(run())


def test_deleting_the_workflow_deletes_its_address() -> None:
    async def run() -> None:
        async with _workflows_app() as (client, engine, _):
            workflow = _deck()
            await engine.save(workflow)
            await _login(client)
            hook_id, token = await _token(client, workflow)
            await client.delete(f"/app/api/workflows/{workflow.id}", headers=H)

            assert (await _call(client, hook_id, token)).status_code == 401
            assert await webhooks.of_workflow(workflow.id) is None

    asyncio.run(run())


def test_only_its_user_makes_a_token_and_only_for_the_address_trigger() -> None:
    async def run() -> None:
        async with _workflows_app() as (client, engine, _):
            theirs = _deck(OTHER_USER_ID, id="wf_theirs")
            await engine.save(theirs)
            other = await _install(engine)
            await _login(client)

            for_theirs = await client.post(
                f"/app/api/workflows/{theirs.id}/webhook", headers=H
            )
            revoke_theirs = await client.delete(
                f"/app/api/workflows/{theirs.id}/webhook", headers=H
            )
            not_address = await client.post(
                f"/app/api/workflows/{other.id}/webhook", headers=H
            )
            no_csrf = await client.post(f"/app/api/workflows/{theirs.id}/webhook")
            shown = await (
                await client.get(f"/app/api/workflows/{other.id}")
            ).get_json()

            assert for_theirs.status_code == 404
            assert revoke_theirs.status_code == 404
            assert not_address.status_code == 400
            assert no_csrf.status_code == 403
            assert shown["webhook"] is None
            assert await webhooks.of_workflow(theirs.id) is None

    asyncio.run(run())


def test_an_agent_sees_the_address_and_what_a_run_gave_back() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, engine, headers):
            workflow = _deck()
            await engine.save(workflow)
            await _login(client)
            hook_id, token = await _token(client, workflow)

            shown = await _ok(client, headers, "get_workflow", id=workflow.id)
            ran = await _ok(
                client,
                headers,
                "run_workflow",
                id=workflow.id,
                inputs={"what": "by an agent"},
            )
            listed = await _ok(client, headers, "list_runs", id=workflow.id)

            assert shown["webhook"]["address"] == webhooks.address_of(hook_id)
            assert shown["webhook"]["has_token"] is True
            assert token not in str(shown)
            assert ran["over"] is True
            assert ran["runs"][0]["result"] == {"got": "by an agent", "todo": 3}
            assert listed["runs"][0]["result"] == {"got": "by an agent", "todo": 3}

    asyncio.run(run())


def test_the_editor_saves_a_step_that_goes_on_when_it_fails() -> None:
    async def run() -> None:
        async with _workflows_app() as (client, engine, _):
            workflow = await _install(engine)
            await _login(client)
            url = f"/app/api/workflows/{workflow.id}"
            form = workflow_routes_test._form_of(
                await (await client.get(url)).get_json()
            )
            form["steps"][0]["if_fails"] = "go on"

            response = await client.put(url, json=form, headers=H)
            wrong = dict(form, steps=[dict(form["steps"][0], if_fails="maybe")])
            refused = await client.put(url, json=wrong, headers=H)

            assert response.status_code == 200, await response.get_json()
            card = (await response.get_json())["steps"][0]
            assert card["if_fails"] == "go on"
            assert [out["name"] for out in card["outputs"]][-2:] == ["failed", "error"]
            stored = await engine.store.get(workflow.id)
            assert stored is not None and stored.steps[0].if_fails == "go on"
            assert refused.status_code == 400

    asyncio.run(run())
