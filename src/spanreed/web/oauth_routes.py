"""The pages and endpoints of OAuth for agents (see ``spanreed.web.oauth``).

An app finds them by itself. It calls the MCP server without a token, is
told where the metadata of the server is (RFC 9728), reads there which
authorization server to use, and reads that server's metadata (RFC 8414)
for the addresses below.

- ``POST /app/oauth/register``: the app registers itself.
- ``GET /app/oauth/authorize``: the user, in a browser, is asked whether
  the app may connect. ``POST`` is their answer.
- ``POST /app/oauth/token``: the app trades a code, or a refresh token,
  for tokens.
"""

from __future__ import annotations

import base64
import binascii
import html
import logging
import urllib.parse
from typing import Any, Mapping

from quart import Blueprint, Response, jsonify, redirect, request

from spanreed.web import auth, oauth, routes

_logger = logging.getLogger(__name__)

blueprint = Blueprint("oauth", __name__)

# Where the MCP server is, below the address of Spanreed.
MCP_PATH = "/app/mcp"
MAX_BODY = 20_000


def resource() -> str:
    """Return the address of the MCP server, which the tokens are for."""
    return auth.BASE_URL + MCP_PATH


def resource_metadata_url() -> str:
    """Return where an app reads which authorization server to use."""
    return f"{auth.BASE_URL}/.well-known/oauth-protected-resource{MCP_PATH}"


def _public(data: dict[str, Any]) -> Response:
    """Answer with metadata, which any app may read and keep for a while."""
    response = jsonify(data)
    response.headers["Cache-Control"] = "public, max-age=3600"
    response.headers["Access-Control-Allow-Origin"] = "*"
    return response


@blueprint.get("/.well-known/oauth-protected-resource")
@blueprint.get(f"/.well-known/oauth-protected-resource{MCP_PATH}")
async def protected_resource() -> Any:
    """Say which authorization server gives tokens for the MCP server."""
    return _public(
        {
            "resource": resource(),
            "authorization_servers": [auth.BASE_URL],
            "bearer_methods_supported": ["header"],
            "scopes_supported": [oauth.SCOPE],
            "resource_name": "Spanreed",
        }
    )


@blueprint.get("/.well-known/oauth-authorization-server")
async def authorization_server() -> Any:
    """Say where an app registers, sends the user, and gets tokens."""
    base = auth.BASE_URL
    return _public(
        {
            "issuer": base,
            "authorization_endpoint": f"{base}/app/oauth/authorize",
            "token_endpoint": f"{base}/app/oauth/token",
            "registration_endpoint": f"{base}/app/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": list(oauth.AUTH_METHODS),
            "scopes_supported": [oauth.SCOPE],
        }
    )


def _refusal(e: oauth.OAuthError) -> Response:
    response = jsonify({"error": e.error, "error_description": e.description})
    response.status_code = e.status
    response.headers["Cache-Control"] = "no-store"
    if e.status == 401:
        response.headers["WWW-Authenticate"] = 'Basic realm="Spanreed"'
    return response


@blueprint.post("/app/oauth/register")
async def register() -> Any:
    """Register an app. Anyone can: a client is worth nothing by itself."""
    if len(await request.get_data()) > MAX_BODY:
        return _refusal(
            oauth.OAuthError("invalid_client_metadata", "That is too much.", 413)
        )
    try:
        client, secret = await oauth.register(await request.get_json(silent=True))
    except oauth.OAuthError as e:
        return _refusal(e)
    _logger.info(f"An app registered as OAuth client {client.id}: {client.name!r}")
    answer: dict[str, Any] = {
        "client_id": client.id,
        "client_id_issued_at": client.created,
        "client_name": client.name,
        "redirect_uris": client.redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": client.auth_method,
        "scope": oauth.SCOPE,
    }
    if secret is not None:
        answer["client_secret"] = secret
        # 0: the secret does not run out.
        answer["client_secret_expires_at"] = 0
    response = jsonify(answer)
    response.status_code = 201
    response.headers["Cache-Control"] = "no-store"
    return response


# -- the user allows an app -----------------------------------------------------

# What an app sends with the user, and what the answer of the user carries.
_ASKED = (
    "response_type",
    "client_id",
    "redirect_uri",
    "code_challenge",
    "code_challenge_method",
    "state",
    "scope",
    "resource",
)


def _back(uri: str, **params: str | None) -> Any:
    """Send the browser back to the app, with what it is told."""
    parts = urllib.parse.urlsplit(uri)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query += [(key, value) for key, value in params.items() if value is not None]
    target = urllib.parse.urlunsplit(
        parts._replace(query=urllib.parse.urlencode(query))
    )
    response = redirect(target, code=303)
    response.headers["Cache-Control"] = "no-store"
    return response


def _page(title: str, body: str, status: int = 400) -> Response:
    return routes._no_store(routes._message_page(title, body, status))


def _guarded(response: Response) -> Response:
    """Keep a page that asks for a decision out of frames of other sites."""
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    # Not "no-referrer": a browser then sends the form of the page with
    # "Origin: null", and the answer of the user would be refused as one
    # from another site.
    response.headers["Referrer-Policy"] = "same-origin"
    return routes._no_store(response)


async def _checked(
    asked: Mapping[str, str],
) -> tuple[oauth.Client, str, str | None] | Response:
    """Check what an app asks. Return the client, where it goes back to and
    what is wrong (an error code), or the page that says it cannot be.

    Whether the app is known and where it goes back to are checked first:
    until both hold, nothing is sent anywhere.
    """
    client = await oauth.client(asked.get("client_id"))
    if client is None:
        return _page(
            "Unknown app",
            "The app that sent you here is not registered with Spanreed, or "
            "was forgotten. Connect it again from the app.",
        )
    uri = asked.get("redirect_uri") or (
        client.redirect_uris[0] if len(client.redirect_uris) == 1 else ""
    )
    if uri not in client.redirect_uris:
        return _page(
            "Wrong address",
            "The app asks to be sent back to an address it did not register. "
            "Nothing was allowed.",
        )
    if asked.get("response_type") != "code":
        return client, uri, "unsupported_response_type"
    if asked.get("code_challenge_method") != "S256" or not oauth.challenge_is_usable(
        asked.get("code_challenge")
    ):
        return client, uri, "invalid_request"
    return client, uri, None


@blueprint.get("/app/oauth/authorize")
async def authorize() -> Any:
    """Ask the user whether an app may connect as them."""
    asked = {key: request.args[key] for key in _ASKED if key in request.args}
    checked = await _checked(asked)
    if isinstance(checked, Response):
        return checked
    client, uri, error = checked
    if error is not None:
        return _back(uri, error=error, state=asked.get("state"))
    user = await routes._current_user()
    if user is None:
        # They log in, and are brought back here (see _session_response).
        response = await routes._login_page(
            note=f"Log in to connect {client.name} to Spanreed. "
            "You are brought back to it once you are in."
        )
        response.set_cookie(
            routes.RETURN_COOKIE,
            urllib.parse.urlencode(asked),
            max_age=routes.RETURN_TTL_S,
            path="/app",
            secure=True,
            httponly=True,
            samesite="Lax",
        )
        return _guarded(response)
    fields = "".join(
        f'<input type="hidden" name="{html.escape(key)}" value="{html.escape(value)}">'
        for key, value in asked.items()
    )
    page = (
        routes._page("oauth_consent.html")
        .replace("{{app}}", html.escape(client.name))
        .replace("{{user}}", html.escape(user.name))
        .replace("{{host}}", html.escape(urllib.parse.urlsplit(uri).netloc))
        .replace("{{fields}}", fields)
    )
    return _guarded(Response(page, mimetype="text/html"))


@blueprint.post("/app/oauth/authorize")
async def decide() -> Any:
    """Take the answer of the user, and send them back to the app."""
    if not routes._same_origin():
        return jsonify({"error": "cross-site request"}), 403
    form = await request.form
    asked = {key: form[key] for key in _ASKED if key in form}
    checked = await _checked(asked)
    if isinstance(checked, Response):
        return checked
    client, uri, error = checked
    state = asked.get("state")
    if error is not None:
        return _back(uri, error=error, state=state)
    user = await routes._current_user()
    if user is None:
        # The session ended while the page was open: ask again.
        return redirect(
            "/app/oauth/authorize?" + urllib.parse.urlencode(asked), code=303
        )
    if form.get("decision") != "allow":
        return _back(uri, error="access_denied", state=state)
    code = await oauth.create_code(user.id, client, uri, asked["code_challenge"])
    _logger.info(f"User {user.id} allowed OAuth client {client.id}: {client.name!r}")
    return _back(uri, code=code, state=state)


# -- the app gets tokens --------------------------------------------------------


def _basic() -> tuple[str, str] | None:
    """Return the client id and secret of an ``Authorization: Basic`` header."""
    kind, _, value = request.headers.get("Authorization", "").partition(" ")
    if kind.lower() != "basic":
        return None
    try:
        name, _, secret = base64.b64decode(value).decode("utf-8").partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return None
    return urllib.parse.unquote(name), urllib.parse.unquote(secret)


@blueprint.post("/app/oauth/token")
async def token() -> Any:
    """Trade a code or a refresh token for tokens."""
    try:
        if len(await request.get_data()) > MAX_BODY:
            raise oauth.OAuthError("invalid_request", "That is too much.", 413)
        form = await request.form
        client_id, secret = form.get("client_id"), form.get("client_secret")
        basic = _basic()
        if basic is not None:
            client_id, secret = basic
        client = await oauth.client(client_id)
        if client is None or not oauth.secret_is_right(client, secret):
            raise oauth.OAuthError("invalid_client", "There is no such client.", 401)
        grant = form.get("grant_type")
        if grant == "authorization_code":
            answer = await oauth.redeem_code(
                form.get("code"),
                client,
                form.get("redirect_uri"),
                form.get("code_verifier"),
            )
        elif grant == "refresh_token":
            answer = await oauth.refresh(form.get("refresh_token"), client)
        else:
            raise oauth.OAuthError(
                "unsupported_grant_type",
                "grant_type is authorization_code or refresh_token.",
            )
    except oauth.OAuthError as e:
        return _refusal(e)
    response = jsonify(answer)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response
