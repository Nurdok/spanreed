"""Tests for the MCP server and the access tokens of agents."""

import asyncio
import contextlib
import json
from typing import Any, AsyncIterator
from unittest.mock import patch

from spanreed.web import agent_tokens, mcp, oauth_routes, workflow_routes_test
from spanreed.web.routes_test import H, OTHER_USER_ID, USER_ID, _login
from spanreed.web.workflow_routes_test import _install, _workflows_app
from spanreed.workflows import store
from spanreed.workflows.engine import WorkflowEngine

A_WORKFLOW = {
    "name": "Say hello",
    "trigger": {"block": "core.command", "params": {}},
    "steps": [
        {
            "id": "hello",
            "block": "core.pick-random",
            "inputs": {"items": ["hello"]},
        }
    ],
}


def setup_function() -> None:
    workflow_routes_test.setup_function()


@contextlib.asynccontextmanager
async def _mcp_app(
    running: bool = True,
) -> AsyncIterator[tuple[Any, WorkflowEngine, dict[str, str]]]:
    """Serve the MCP server too, and yield the headers of an agent of the user."""
    async with _workflows_app(running) as (client, engine, _):
        client.app.register_blueprint(mcp.blueprint)
        client.app.register_blueprint(oauth_routes.blueprint)
        with patch("spanreed.web.agent_tokens.redis_api", new=store.redis_api), patch(
            "spanreed.web.oauth.redis_api", new=store.redis_api
        ):
            _, token = await agent_tokens.create(USER_ID, "Test agent")
            yield client, engine, {"Authorization": f"Bearer {token}"}


async def _rpc(client: Any, headers: dict[str, str], method: str, **params: Any) -> Any:
    response = await client.post(
        "/app/mcp",
        json={"jsonrpc": "2.0", "id": 7, "method": method, "params": params},
        headers=headers,
    )
    assert response.status_code == 200
    answer = await response.get_json()
    assert answer["jsonrpc"] == "2.0" and answer["id"] == 7
    return answer


async def _call(
    client: Any, headers: dict[str, str], name: str, **arguments: Any
) -> tuple[Any, bool]:
    """Call a tool. Return what it gave and whether that is an error."""
    answer = await _rpc(client, headers, "tools/call", name=name, arguments=arguments)
    result = answer["result"]
    (content,) = result["content"]
    assert content["type"] == "text"
    if result["isError"]:
        return content["text"], True
    return json.loads(content["text"]), False


async def _ok(client: Any, headers: dict[str, str], name: str, **arguments: Any) -> Any:
    data, is_error = await _call(client, headers, name, **arguments)
    assert not is_error, data
    return data


async def _refused(
    client: Any, headers: dict[str, str], name: str, **arguments: Any
) -> str:
    data, is_error = await _call(client, headers, name, **arguments)
    assert is_error, data
    return str(data)


# -- tokens ------------------------------------------------------------------------


def test_a_token_is_kept_as_a_digest_and_stops_working_once_revoked() -> None:
    async def run() -> None:
        async with _mcp_app() as (_, _, _):
            fake: Any = store.redis_api
            kept, token = await agent_tokens.create(USER_ID, "  Claude Code  ")

            assert token.startswith(agent_tokens.PREFIX)
            assert kept.name == "Claude Code"
            assert await agent_tokens.user_id_for(token) == USER_ID
            assert await agent_tokens.user_id_for(token + "x") is None
            assert await agent_tokens.user_id_for("") is None
            names = [t.name for t in await agent_tokens.listed(USER_ID)]
            assert sorted(names) == ["Claude Code", "Test agent"]
            assert await agent_tokens.listed(OTHER_USER_ID) == []
            # Nothing that is stored holds the token.
            kept_in_store = repr((fake.strings, fake.hashes, fake.sets, fake.lists))
            assert "Claude Code" in kept_in_store
            assert token not in kept_in_store

            # Another user cannot revoke it.
            assert not await agent_tokens.revoke(OTHER_USER_ID, kept.id)
            assert await agent_tokens.user_id_for(token) == USER_ID
            assert await agent_tokens.revoke(USER_ID, kept.id)
            assert await agent_tokens.user_id_for(token) is None
            assert not await agent_tokens.revoke(USER_ID, kept.id)

    asyncio.run(run())


def test_a_user_has_only_so_many_tokens() -> None:
    async def run() -> None:
        async with _mcp_app() as (_, _, _):
            for i in range(agent_tokens.MAX_TOKENS - 1):
                await agent_tokens.create(USER_ID, f"Agent {i}")
            try:
                await agent_tokens.create(USER_ID, "One too many")
            except agent_tokens.TooManyTokens:
                pass
            else:
                raise AssertionError("The token should have been refused.")

    asyncio.run(run())


def test_tokens_are_made_listed_and_revoked_in_settings() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            assert (await client.get("/app/api/agent-tokens")).status_code == 401
            await _login(client)
            # Like every change, making one needs the header a page sends.
            bare = await client.post("/app/api/agent-tokens", json={"name": "x"})
            assert bare.status_code in (400, 403)

            made = await client.post(
                "/app/api/agent-tokens", json={"name": "My agent"}, headers=H
            )
            assert made.status_code == 201
            body = await made.get_json()
            assert body["name"] == "My agent"
            token = body["token"]
            assert await agent_tokens.user_id_for(token) == USER_ID

            listed = await (await client.get("/app/api/agent-tokens")).get_json()
            assert [t["name"] for t in listed["tokens"]] == ["My agent", "Test agent"]
            # The list never has a token.
            assert token not in json.dumps(listed)
            assert all(set(t) == {"id", "name", "created"} for t in listed["tokens"])

            gone = await client.delete(f"/app/api/agent-tokens/{body['id']}", headers=H)
            assert gone.status_code == 200
            assert await agent_tokens.user_id_for(token) is None
            again = await client.delete(
                f"/app/api/agent-tokens/{body['id']}", headers=H
            )
            assert again.status_code == 404

    asyncio.run(run())


# -- the protocol ------------------------------------------------------------------


def test_the_server_wants_a_token() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            for headers in (
                {},
                {"Authorization": "Bearer spanreed_wrong"},
                {"Authorization": "Basic abc"},
            ):
                response = await client.post("/app/mcp", json=message, headers=headers)
                assert response.status_code == 401
                assert response.headers["WWW-Authenticate"].startswith("Bearer")
            # Being signed in to the web UI is not enough: a page on another
            # site could otherwise make the browser call tools.
            await _login(client)
            assert (await client.post("/app/mcp", json=message)).status_code == 401

    asyncio.run(run())


def test_a_revoked_token_no_longer_connects() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, headers):
            (kept,) = await agent_tokens.listed(USER_ID)
            await agent_tokens.revoke(USER_ID, kept.id)
            message = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
            response = await client.post("/app/mcp", json=message, headers=headers)
            assert response.status_code == 401

    asyncio.run(run())


def test_initialize_agrees_on_a_version_and_says_how_to_work() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, headers):
            answer = await _rpc(
                client,
                headers,
                "initialize",
                protocolVersion="2025-03-26",
                capabilities={},
                clientInfo={"name": "test", "version": "0"},
            )
            result = answer["result"]
            assert result["protocolVersion"] == "2025-03-26"
            assert result["serverInfo"]["name"] == "spanreed"
            assert "tools" in result["capabilities"]
            assert "workflow" in result["instructions"]

            # A version this server does not speak: it offers its newest.
            answer = await _rpc(client, headers, "initialize", protocolVersion="1999")
            assert answer["result"]["protocolVersion"] == mcp.VERSIONS[0]

            assert (await _rpc(client, headers, "ping"))["result"] == {}

    asyncio.run(run())


def test_notifications_get_no_answer_and_there_is_no_stream() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, headers):
            response = await client.post(
                "/app/mcp",
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=headers,
            )
            assert response.status_code == 202
            assert await response.get_data() == b""

            assert (await client.get("/app/mcp", headers=headers)).status_code == 405
            assert (await client.delete("/app/mcp", headers=headers)).status_code == 405

    asyncio.run(run())


def test_what_is_no_request_is_refused() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, headers):
            response = await client.post("/app/mcp", data="{not json", headers=headers)
            assert response.status_code == 400
            assert (await response.get_json())["error"]["code"] == mcp.PARSE_ERROR

            answer = await _rpc(client, headers, "resources/list")
            assert answer["error"]["code"] == mcp.METHOD_NOT_FOUND

            answer = await _rpc(client, headers, "tools/call", name="no-such-tool")
            assert answer["error"]["code"] == mcp.INVALID_PARAMS

            response = await client.post(
                "/app/mcp", json={"id": 1, "method": "ping"}, headers=headers
            )
            assert (await response.get_json())["error"]["code"] == mcp.INVALID_REQUEST

    asyncio.run(run())


def test_a_batch_is_answered_as_a_batch() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, headers):
            response = await client.post(
                "/app/mcp",
                json=[
                    {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                ],
                headers=headers,
            )
            answers = await response.get_json()
            assert [a["id"] for a in answers] == [1, 2]

    asyncio.run(run())


def test_the_tools_are_listed_with_what_they_take() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, headers):
            tools = (await _rpc(client, headers, "tools/list"))["result"]["tools"]
            names = {tool["name"] for tool in tools}
            assert {
                "list_workflows",
                "get_workflow",
                "list_blocks",
                "describe_blocks",
                "list_recipes",
                "get_recipe",
                "list_runs",
                "get_run",
                "create_workflow",
                "update_workflow",
                "set_workflow_enabled",
                "delete_workflow",
                "run_workflow",
            } == names
            for tool in tools:
                assert tool["description"]
                assert tool["inputSchema"]["type"] == "object"
            by_name = {tool["name"]: tool for tool in tools}
            assert by_name["list_workflows"]["annotations"]["readOnlyHint"] is True
            assert by_name["delete_workflow"]["annotations"]["readOnlyHint"] is False

    asyncio.run(run())


def test_an_agent_gives_a_workflow_only_the_inputs_that_it_declares() -> None:
    takes = {
        "name": "Mark supplement taken",
        "trigger": {
            "block": "core.command",
            "params": {
                "inputs": [
                    {
                        "name": "supplement",
                        "required": True,
                        "allowed": ["creatine", "vitamin_d"],
                    },
                    {"name": "note"},
                ]
            },
        },
        "steps": [
            {
                "id": "picked",
                "block": "core.pick-random",
                "inputs": {"items": ["{{ trigger.inputs.supplement }}"]},
            }
        ],
    }

    async def run() -> None:
        async with _mcp_app() as (client, engine, headers):
            made = await _ok(client, headers, "create_workflow", workflow=takes)
            plain = await _ok(client, headers, "create_workflow", workflow=A_WORKFLOW)

            # An agent learns what to pass without guessing.
            declared = [
                {
                    "name": "supplement",
                    "type": "text",
                    "required": True,
                    "allowed": ["creatine", "vitamin_d"],
                },
                {"name": "note", "type": "text", "required": False},
            ]
            assert made["inputs"] == declared
            listed = (await _ok(client, headers, "list_workflows"))["workflows"]
            assert {w["id"]: w["inputs"] for w in listed} == {
                made["id"]: declared,
                plain["id"]: [],
            }

            ran = await _ok(
                client,
                headers,
                "run_workflow",
                id=made["id"],
                inputs={"supplement": "vitamin_d"},
            )
            (trace,) = ran["runs"]
            assert trace["status"] == "finished"
            assert trace["trigger"]["outputs"]["inputs"] == {
                "supplement": "vitamin_d",
                "note": "",
            }
            assert trace["steps"][0]["inputs"] == {"items": ["vitamin_d"]}

            # Anything else is refused, and nothing runs.
            for inputs, said in (
                (None, "The input “supplement” is required."),
                ({"supplement": "iron"}, "cannot be 'iron'"),
                ({"supplement": 3}, "is a text, not 3"),
                ({"supplement": "creatine", "key": "x"}, "There is no input “key”"),
                ("creatine", "The inputs are an object"),
            ):
                more = {} if inputs is None else {"inputs": inputs}
                text = await _refused(
                    client, headers, "run_workflow", id=made["id"], **more
                )
                assert text.startswith("The run was not started.") and said in text
            # A workflow that declares none takes none, and runs as before.
            text = await _refused(
                client, headers, "run_workflow", id=plain["id"], inputs={"key": "x"}
            )
            assert "This workflow takes no inputs." in text
            await _ok(client, headers, "run_workflow", id=plain["id"], inputs={})
            # Its trigger asks nothing before a run by hand, so no answers fit.
            assert made["asks"] == []
            text = await _refused(
                client, headers, "run_workflow", id=plain["id"], answers={"days": "x"}
            )
            assert "There is no question “days”" in text
            runs = (await _ok(client, headers, "list_runs", id=made["id"]))["runs"]
            assert len(runs) == 1

            # A declaration that does not hold together is not a workflow.
            takes["trigger"]["params"]["inputs"][0]["default"] = "creatine"  # type: ignore[index]
            text = await _refused(client, headers, "create_workflow", workflow=takes)
            assert "one or the other" in text

    asyncio.run(run())


def test_tools_say_so_while_workflows_are_not_running() -> None:
    async def run() -> None:
        async with _mcp_app(running=False) as (client, _, headers):
            text = await _refused(client, headers, "list_workflows")
            assert "not running" in text

    asyncio.run(run())


# -- the tools ---------------------------------------------------------------------


def test_an_agent_sees_the_workflows_of_its_user_only() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, engine, headers):
            mine = await _install(engine)
            theirs = await _install(engine, OTHER_USER_ID)

            listed = (await _ok(client, headers, "list_workflows"))["workflows"]
            assert [w["id"] for w in listed] == [mine.id]
            assert listed[0]["enabled"] is True
            assert listed[0]["trigger"] == "core.schedule"

            shown = await _ok(client, headers, "get_workflow", id=mine.id)
            assert shown["workflow"]["name"] == mine.name
            assert shown["workflow"]["trigger"]["block"] == "core.schedule"

            # Someone else's workflow is as good as not there, for every tool.
            for name, more in (
                ("get_workflow", {}),
                ("list_runs", {}),
                ("get_run", {"run_id": "x"}),
                ("update_workflow", {"workflow": A_WORKFLOW}),
                ("set_workflow_enabled", {"enabled": False}),
                ("delete_workflow", {}),
                ("run_workflow", {}),
            ):
                text = await _refused(client, headers, name, id=theirs.id, **more)
                assert "no such workflow" in text.lower(), (name, text)
            kept = await engine.store.get(theirs.id)
            assert kept is not None and kept.enabled

    asyncio.run(run())


def test_an_agent_learns_the_blocks_and_the_recipes() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, headers):
            blocks = (await _ok(client, headers, "list_blocks"))["blocks"]
            ids = {block["id"] for block in blocks}
            assert {"core.schedule", "core.command", "core.if"} <= ids
            found = (await _ok(client, headers, "list_blocks", query="schedule"))[
                "blocks"
            ]
            assert "core.schedule" in {b["id"] for b in found}
            assert len(found) < len(blocks)

            described = (
                await _ok(
                    client, headers, "describe_blocks", ids=["core.schedule", "core.if"]
                )
            )["blocks"]
            schedule, branch = described
            assert schedule["kind"] == "trigger"
            assert {"every", "unit"} <= {p["name"] for p in schedule["params"]}
            assert schedule["can_run_by_hand"] is True
            assert branch["inputs"] and "holds" in branch
            text = await _refused(client, headers, "describe_blocks", ids=["nope.x"])
            assert "nope.x" in text

            recipes = (await _ok(client, headers, "list_recipes"))["recipes"]
            assert "todoist-no-overdue" in {recipe["id"] for recipe in recipes}
            recipe = await _ok(client, headers, "get_recipe", id="todoist-no-overdue")
            assert recipe["recipe"]["trigger"]["block"] == "core.schedule"
            await _refused(client, headers, "get_recipe", id="nope")

    asyncio.run(run())


def test_an_agent_adds_a_workflow_which_starts_off() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, engine, headers):
            made = await _ok(client, headers, "create_workflow", workflow=A_WORKFLOW)

            assert made["enabled"] is False
            kept = await engine.store.get(made["id"])
            assert kept is not None
            assert (kept.user_id, kept.name, kept.enabled) == (
                USER_ID,
                "Say hello",
                False,
            )
            assert [step.block for step in kept.steps] == ["core.pick-random"]

            # A second one of the name gets another name.
            again = await _ok(client, headers, "create_workflow", workflow=A_WORKFLOW)
            assert again["workflow"]["name"] != "Say hello"

            # From a recipe, off as well.
            recipe = await _ok(
                client, headers, "create_workflow", recipe="todoist-no-overdue"
            )
            assert recipe["enabled"] is False
            await _refused(client, headers, "create_workflow", recipe="nope")
            await _refused(client, headers, "create_workflow")

    asyncio.run(run())


def test_a_workflow_that_could_not_run_is_refused_with_what_is_wrong() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, engine, headers):
            broken = {
                **A_WORKFLOW,
                "steps": [{"id": "a", "block": "no.such-block", "inputs": {}}],
            }
            text = await _refused(client, headers, "create_workflow", workflow=broken)
            assert "no.such-block" in text
            await _refused(client, headers, "create_workflow", workflow="not one")
            assert await engine.store.list_for_user(USER_ID) == []

    asyncio.run(run())


def test_an_agent_edits_a_workflow_and_it_stays_as_on_as_it_was() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, engine, headers):
            workflow = await _install(engine)
            assert workflow.trigger.block == "core.schedule"

            edited = await _ok(
                client,
                headers,
                "update_workflow",
                id=workflow.id,
                workflow={**A_WORKFLOW, "name": "Renamed"},
            )

            assert edited["id"] == workflow.id
            kept = await engine.store.get(workflow.id)
            assert kept is not None
            assert kept.name == "Renamed"
            assert kept.enabled is True
            # The trigger changed too.
            assert kept.trigger.block == "core.command"
            assert [step.block for step in kept.steps] == ["core.pick-random"]

            # A name that another workflow has is refused.
            other = await _ok(client, headers, "create_workflow", workflow=A_WORKFLOW)
            text = await _refused(
                client,
                headers,
                "update_workflow",
                id=other["id"],
                workflow={**A_WORKFLOW, "name": "Renamed"},
            )
            assert "Renamed" in text
            broken = {**A_WORKFLOW, "trigger": {"block": "no.trigger", "params": {}}}
            await _refused(
                client, headers, "update_workflow", id=workflow.id, workflow=broken
            )
            still = await engine.store.get(workflow.id)
            assert still is not None and still.trigger.block == "core.command"

    asyncio.run(run())


def test_what_an_agent_changes_counts_as_an_edit() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, engine, headers):
            workflow = await _install(engine)
            workflow.edited_at = "2020-01-01T00:00:00+00:00"
            await engine.save(workflow)

            await _ok(
                client,
                headers,
                "update_workflow",
                id=workflow.id,
                workflow={**A_WORKFLOW, "name": "Renamed"},
            )

            kept = await engine.store.get(workflow.id)
            assert kept is not None and kept.edited_at is not None
            assert kept.edited_at > "2020-01-01T00:00:00+00:00"
            (listed,) = (await _ok(client, headers, "list_workflows"))["workflows"]
            assert listed["edited_at"] == kept.edited_at

    asyncio.run(run())


def test_an_agent_turns_a_workflow_on_and_off_and_deletes_it() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, engine, headers):
            made = await _ok(client, headers, "create_workflow", workflow=A_WORKFLOW)
            workflow_id = made["id"]

            on = await _ok(
                client, headers, "set_workflow_enabled", id=workflow_id, enabled=True
            )
            assert on["enabled"] is True
            kept = await engine.store.get(workflow_id)
            assert kept is not None and kept.enabled
            off = await _ok(
                client, headers, "set_workflow_enabled", id=workflow_id, enabled=False
            )
            assert off["enabled"] is False
            await _refused(
                client, headers, "set_workflow_enabled", id=workflow_id, enabled="yes"
            )

            gone = await _ok(client, headers, "delete_workflow", id=workflow_id)
            assert gone["deleted"] == workflow_id
            assert await engine.store.get(workflow_id) is None
            await _refused(client, headers, "get_workflow", id=workflow_id)

    asyncio.run(run())


def test_an_agent_runs_a_workflow_and_reads_how_it_went() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, engine, headers):
            made = await _ok(client, headers, "create_workflow", workflow=A_WORKFLOW)

            ran = await _ok(client, headers, "run_workflow", id=made["id"])

            assert ran["started"] is True and ran["over"] is True
            (trace,) = ran["runs"]
            assert trace["status"] == "finished"
            assert [step["id"] for step in trace["steps"]] == ["hello"]

            (listed,) = (await _ok(client, headers, "list_runs", id=made["id"]))["runs"]
            assert listed["id"] == trace["id"]
            got = await _ok(
                client, headers, "get_run", id=made["id"], run_id=trace["id"]
            )
            assert got["run"]["steps"] == trace["steps"]
            await _refused(client, headers, "get_run", id=made["id"], run_id="nope")
            await _refused(
                client, headers, "run_workflow", id=made["id"], wait_seconds=-1
            )

    asyncio.run(run())


def test_an_agent_reaches_older_runs_by_time_and_pages() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, engine, headers):
            mine = await _install(engine)
            # One run an hour from 00:00 to 23:00 on Dec 10, oldest first.
            for hour in range(24):
                await engine.store.add_run(
                    mine.id,
                    {
                        "id": f"h{hour:02}",
                        "started_at": f"2026-12-10T{hour:02}:00:00+00:00",
                        "status": "finished",
                        "manual": False,
                        "steps": [],
                    },
                )

            listed = await _ok(client, headers, "list_runs", id=mine.id, limit=5)
            assert [r["id"] for r in listed["runs"]] == [
                "h23",
                "h22",
                "h21",
                "h20",
                "h19",
            ]
            assert listed["more"] is True
            assert "before=2026-12-10T19:00:00+00:00" in listed["note"]

            older = await _ok(
                client,
                headers,
                "list_runs",
                id=mine.id,
                before=listed["runs"][-1]["started_at"],
                limit=2,
            )
            assert [r["id"] for r in older["runs"]] == ["h18", "h17"]

            # A time with an offset, and a date alone, which is midnight UTC.
            span = await _ok(
                client,
                headers,
                "list_runs",
                id=mine.id,
                since="2026-12-10T08:00:00+02:00",
                before="2026-12-10T09:00:00",
            )
            assert [r["id"] for r in span["runs"]] == ["h08", "h07", "h06"]
            assert span["more"] is False and "note" not in span
            day = await _ok(
                client, headers, "list_runs", id=mine.id, since="2026-12-11"
            )
            assert day["runs"] == []

            got = await _ok(client, headers, "get_run", id=mine.id, run_id="h00")
            assert got["run"]["id"] == "h00"

            text = await _refused(
                client, headers, "list_runs", id=mine.id, since="Tuesday"
            )
            assert "not a date or a time" in text
            await _refused(client, headers, "list_runs", id=mine.id, limit=0)

    asyncio.run(run())
