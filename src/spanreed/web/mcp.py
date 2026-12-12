"""An MCP server for agents, at ``/app/mcp``.

It speaks the Model Context Protocol over its Streamable HTTP transport:
an agent sends one JSON-RPC message in a ``POST``, and gets the answer as
JSON in the response. The server keeps nothing between two requests, so
there is no session and no stream to listen on (``GET`` is refused).

Who the agent acts for is the user of the access token it sends
(``Authorization: Bearer …``): one the user made and pasted into the agent
(``spanreed.web.agent_tokens``), or one the agent got by itself after the
user allowed it (``spanreed.web.oauth``). What it
can do is the tools of ``spanreed.workflows.agent_tools``.
"""

from __future__ import annotations

import json
import logging
from typing import Any, cast

from quart import Blueprint, Response, jsonify, request

from spanreed.plugin import Plugin
from spanreed.plugins.workflows import WorkflowsPlugin
from spanreed.user import User
from spanreed.web import agent_tokens, oauth, oauth_routes
from spanreed.workflows import agent_tools
from spanreed.workflows.engine import WorkflowEngine

_logger = logging.getLogger(__name__)

blueprint = Blueprint("mcp", __name__, url_prefix="/app/mcp")

# The versions of the protocol this server speaks, newest first. All of
# them have the methods used here.
VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "spanreed", "title": "Spanreed", "version": "1.0.0"}
# A request holds a workflow at most: more than this is refused unread.
MAX_BODY = 1_000_000

# JSON-RPC error codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def _engine() -> WorkflowEngine | None:
    """Return the running workflow engine, or ``None`` if it is not up."""
    try:
        plugin = await Plugin.get_plugin_by_class(WorkflowsPlugin)
        return cast(WorkflowsPlugin, plugin).engine
    except (ValueError, RuntimeError):
        return None


async def _user() -> User | None:
    """Return the user of the token that the request carries."""
    kind, _, token = request.headers.get("Authorization", "").partition(" ")
    if kind.lower() != "bearer":
        return None
    token = token.strip()
    # What an app got by itself (OAuth), or what the user pasted into one.
    user_id = await oauth.user_id_for(token) or await agent_tokens.user_id_for(token)
    if user_id is None:
        return None
    try:
        return await User.find_by_id(user_id)
    except Exception:
        _logger.exception(f"An agent token points at unknown user {user_id}")
        return None


def _result(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _initialize(params: dict[str, Any]) -> dict[str, Any]:
    asked = params.get("protocolVersion")
    return {
        # The version the client asked for if this server speaks it, and
        # the newest it speaks if not: the client then decides.
        "protocolVersion": asked if asked in VERSIONS else VERSIONS[0],
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": SERVER_INFO,
        "instructions": agent_tools.INSTRUCTIONS,
    }


def _tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.schema,
                "annotations": {"readOnlyHint": tool.reads_only},
            }
            for tool in agent_tools.TOOLS
        ]
    }


async def _call(user: User, params: dict[str, Any]) -> dict[str, Any]:
    tool = agent_tools.BY_NAME.get(params.get("name", ""))
    if tool is None:
        raise _RpcError(INVALID_PARAMS, f"There is no tool “{params.get('name')}”.")
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        raise _RpcError(INVALID_PARAMS, "The arguments of a tool are an object.")
    engine = await _engine()
    if engine is None:
        return _said("Workflows are not running yet. Try again in a minute.", True)
    try:
        data = await tool.run(engine, user, args)
    except agent_tools.ToolError as e:
        # The agent reads this and tries again: no error of the protocol.
        return _said(str(e), True)
    except Exception:
        # What went wrong may name a note or a task: it stays in the log.
        _logger.exception(f"The tool {tool.name} failed for user {user.id}.")
        return _said("Spanreed had an error doing this. It is in its log.", True)
    return _said(json.dumps(data, ensure_ascii=False, indent=2, default=str), False)


def _said(text: str, is_error: bool) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


async def _answer(user: User, message: Any) -> dict[str, Any] | None:
    """Return the answer to one message, or ``None`` if it wants none."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, INVALID_REQUEST, "This is no JSON-RPC 2.0 message.")
    method, request_id = message.get("method"), message.get("id")
    if not isinstance(method, str):
        # An answer to something this server asked. It asks nothing.
        return None
    if "id" not in message:
        # A notification, such as notifications/initialized.
        return None
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _error(request_id, INVALID_PARAMS, "The params are an object.")
    try:
        if method == "initialize":
            return _result(request_id, _initialize(params))
        if method == "ping":
            return _result(request_id, {})
        if method == "tools/list":
            return _result(request_id, _tools())
        if method == "tools/call":
            return _result(request_id, await _call(user, params))
    except _RpcError as e:
        return _error(request_id, e.code, e.message)
    return _error(request_id, METHOD_NOT_FOUND, f"There is no method “{method}”.")


@blueprint.post("")
async def handle() -> Any:
    """Take one JSON-RPC message, or a list of them, and answer."""
    user = await _user()
    if user is None:
        response = jsonify({"error": "Send an access token: Authorization: Bearer …"})
        response.status_code = 401
        # Where an app that can sign in by itself reads how (RFC 9728).
        response.headers["WWW-Authenticate"] = (
            'Bearer realm="Spanreed", '
            f'resource_metadata="{oauth_routes.resource_metadata_url()}"'
        )
        return response
    if len(await request.get_data()) > MAX_BODY:
        return jsonify(_error(None, INVALID_REQUEST, "The request is too large.")), 413
    message = await request.get_json(silent=True)
    if message is None:
        return jsonify(_error(None, PARSE_ERROR, "The body is no JSON.")), 400
    if isinstance(message, list):
        answers = [a for a in [await _answer(user, m) for m in message] if a]
        if not answers:
            return Response(status=202)
        return _no_store(jsonify(answers))
    answer = await _answer(user, message)
    if answer is None:
        return Response(status=202)
    return _no_store(jsonify(answer))


@blueprint.route("", methods=["GET", "DELETE"])
async def no_stream() -> Any:
    """Refuse what only a server with sessions and streams has."""
    response = jsonify({"error": "This server answers POST only."})
    response.status_code = 405
    response.headers["Allow"] = "POST"
    return response


def _no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    return response
