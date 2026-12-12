"""Tests for OAuth: how an app connects to the MCP server by itself."""

import asyncio
import base64
import hashlib
import json
import urllib.parse
from typing import Any
from unittest.mock import patch

from spanreed.web import auth, oauth, routes, workflow_routes_test
from spanreed.web.mcp_test import _mcp_app
from spanreed.web.routes_test import H, OTHER_USER_ID, USER_ID, _login
from spanreed.workflows import store

BACK = "https://claude.example/api/mcp/auth_callback"
VERIFIER = "v" * 50
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest())
    .decode()
    .rstrip("=")
)
PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


def setup_function() -> None:
    workflow_routes_test.setup_function()


async def _register(client: Any, **more: Any) -> dict[str, Any]:
    response = await client.post(
        "/app/oauth/register",
        json={"client_name": "Claude", "redirect_uris": [BACK], **more},
    )
    assert response.status_code == 201, await response.get_data()
    registered: dict[str, Any] = await response.get_json()
    return registered


def _asked(app: dict[str, Any], **changed: str) -> dict[str, str]:
    return {
        "response_type": "code",
        "client_id": app["client_id"],
        "redirect_uri": BACK,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "st4te",
        "resource": "https://spanreed.ink/app/mcp",
        **changed,
    }


def _query(response: Any) -> dict[str, str]:
    """Return what a redirect back to the app carries."""
    assert response.status_code == 303, response.status_code
    location = response.headers["Location"]
    assert location.startswith(BACK + "?"), location
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(location).query))


async def _allow(client: Any, app: dict[str, Any], **changed: str) -> str:
    """Allow an app as the user who is logged in. Return its code."""
    response = await client.post(
        "/app/oauth/authorize",
        form={**_asked(app, **changed), "decision": "allow"},
    )
    back = _query(response)
    assert back["state"] == "st4te"
    return back["code"]


async def _tokens(client: Any, app: dict[str, Any], code: str, **changed: str) -> Any:
    return await client.post(
        "/app/oauth/token",
        form={
            "grant_type": "authorization_code",
            "client_id": app["client_id"],
            "code": code,
            "redirect_uri": BACK,
            "code_verifier": VERIFIER,
            **changed,
        },
    )


async def _connect(client: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Register an app and allow it. Return the app and its tokens."""
    app = await _register(client)
    response = await _tokens(client, app, await _allow(client, app))
    assert response.status_code == 200, await response.get_data()
    return app, await response.get_json()


async def _status(client: Any, token: str) -> int:
    response = await client.post(
        "/app/mcp", json=PING, headers={"Authorization": f"Bearer {token}"}
    )
    return int(response.status_code)


def test_an_app_finds_how_to_sign_in_from_the_refusal() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            refused = await client.post("/app/mcp", json=PING)
            assert refused.status_code == 401
            header = refused.headers["WWW-Authenticate"]
            where = header.split('resource_metadata="')[1].rstrip('"')
            assert where.startswith(auth.BASE_URL)

            for path in (
                where[len(auth.BASE_URL) :],
                "/.well-known/oauth-protected-resource",
            ):
                about = await (await client.get(path)).get_json()
                assert about["resource"] == "https://spanreed.ink/app/mcp"
                assert about["authorization_servers"] == [auth.BASE_URL]

            server = await (
                await client.get("/.well-known/oauth-authorization-server")
            ).get_json()
            assert server["issuer"] == auth.BASE_URL
            assert server["code_challenge_methods_supported"] == ["S256"]
            for name in ("authorization", "token", "registration"):
                assert server[f"{name}_endpoint"].startswith(
                    auth.BASE_URL + "/app/oauth/"
                )
            assert "refresh_token" in server["grant_types_supported"]

    asyncio.run(run())


def test_an_app_registers_itself() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            app = await _register(client)
            assert app["client_name"] == "Claude"
            assert app["redirect_uris"] == [BACK]
            assert app["token_endpoint_auth_method"] == "none"
            assert "client_secret" not in app

            with_secret = await _register(
                client, token_endpoint_auth_method="client_secret_post"
            )
            assert with_secret["client_secret"]
            # The secret is not kept: its digest is.
            kept: Any = store.redis_api
            assert with_secret["client_secret"] not in repr(kept.strings)

            local = await _register(
                client, redirect_uris=["http://localhost:33418/callback"]
            )
            assert local["client_id"] != app["client_id"]

            bad_ones: list[dict[str, Any]] = [
                {"redirect_uris": []},
                {"redirect_uris": ["http://evil.example/cb"]},
                {"redirect_uris": ["javascript:alert(1)"]},
                {"redirect_uris": [BACK + "#x"]},
                {"redirect_uris": "nope"},
                {"token_endpoint_auth_method": "private_key_jwt"},
                {"grant_types": ["implicit"]},
            ]
            for bad in bad_ones:
                response = await client.post(
                    "/app/oauth/register",
                    json={"client_name": "x", "redirect_uris": [BACK], **bad},
                )
                assert response.status_code == 400, bad
                assert "error" in await response.get_json()
            response = await client.post("/app/oauth/register", data="nope")
            assert response.status_code == 400

    asyncio.run(run())


def test_the_user_is_asked_and_the_app_gets_tokens_that_work() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            app = await _register(client, client_name="<b>Claude</b>")
            await _login(client)

            page = await client.get("/app/oauth/authorize", query_string=_asked(app))
            assert page.status_code == 200
            text = await page.get_data(as_text=True)
            # What the app calls itself is shown as text, and where it goes.
            assert "&lt;b&gt;Claude&lt;/b&gt;" in text and "<b>Claude</b>" not in text
            assert "claude.example" in text
            assert 'name="code_challenge"' in text
            assert page.headers["X-Frame-Options"] == "DENY"
            # With "no-referrer" a browser sends the form with "Origin: null".
            assert page.headers["Referrer-Policy"] == "same-origin"

            code = await _allow(client, app)
            response = await _tokens(client, app, code)
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "no-store"
            tokens = await response.get_json()
            assert tokens["token_type"] == "Bearer"
            assert tokens["expires_in"] == oauth.ACCESS_TTL_S
            assert await oauth.user_id_for(tokens["access_token"]) == USER_ID
            assert await _status(client, tokens["access_token"]) == 200
            # A refresh token is no access token.
            assert await _status(client, tokens["refresh_token"]) == 401
            # Neither is kept as it is.
            kept: Any = store.redis_api
            stored = repr((kept.strings, kept.hashes))
            assert tokens["access_token"] not in stored
            assert tokens["refresh_token"] not in stored
            assert code not in stored

            # A code works once.
            again = await _tokens(client, app, code)
            assert again.status_code == 400
            assert (await again.get_json())["error"] == "invalid_grant"

    asyncio.run(run())


def test_cancel_sends_the_user_back_with_nothing() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            app = await _register(client)
            await _login(client)
            response = await client.post(
                "/app/oauth/authorize", form={**_asked(app), "decision": "deny"}
            )
            back = _query(response)
            assert back == {"error": "access_denied", "state": "st4te"}
            assert await oauth.connections(USER_ID) == []

    asyncio.run(run())


def test_a_code_is_bound_to_the_app_its_address_and_its_verifier() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            app = await _register(client)
            other = await _register(client)
            await _login(client)
            for changed in (
                {"code_verifier": "w" * 50},
                {"client_id": other["client_id"]},
                {"redirect_uri": BACK + "/other"},
                {"code": "nope"},
            ):
                code = await _allow(client, app)
                response = await _tokens(
                    client, app, changed.pop("code", code), **changed
                )
                assert response.status_code == 400, changed
                assert (await response.get_json())["error"] == "invalid_grant"
                if response.status_code == 400 and "code_verifier" in changed:
                    # The code was used up by the try.
                    assert (await _tokens(client, app, code)).status_code == 400
            assert await oauth.connections(USER_ID) == []

            unknown = await _tokens(client, app, "x", client_id="nobody")
            assert unknown.status_code == 401
            assert (await unknown.get_json())["error"] == "invalid_client"
            response = await client.post(
                "/app/oauth/token",
                form={"grant_type": "password", "client_id": app["client_id"]},
            )
            assert (await response.get_json())["error"] == "unsupported_grant_type"

    asyncio.run(run())


def test_what_an_app_asks_is_checked_before_anything_is_sent_anywhere() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            app = await _register(client)
            await _login(client)

            # An unknown app, or an address it did not register: a page, and
            # no redirect, whatever it says.
            for changed in (
                {"client_id": "nobody"},
                {"redirect_uri": "https://evil.example/cb"},
            ):
                for response in (
                    await client.get(
                        "/app/oauth/authorize", query_string=_asked(app, **changed)
                    ),
                    await client.post(
                        "/app/oauth/authorize",
                        form={**_asked(app, **changed), "decision": "allow"},
                    ),
                ):
                    assert response.status_code == 400
                    assert "Location" not in response.headers

            # What else is wrong goes back to the app as an error.
            for changed, error in (
                ({"response_type": "token"}, "unsupported_response_type"),
                ({"code_challenge_method": "plain"}, "invalid_request"),
                ({"code_challenge": "short"}, "invalid_request"),
            ):
                response = await client.get(
                    "/app/oauth/authorize", query_string=_asked(app, **changed)
                )
                assert _query(response) == {"error": error, "state": "st4te"}
                response = await client.post(
                    "/app/oauth/authorize",
                    form={**_asked(app, **changed), "decision": "allow"},
                )
                assert _query(response)["error"] == error

            # A form sent from another site is refused.
            response = await client.post(
                "/app/oauth/authorize",
                form={**_asked(app), "decision": "allow"},
                headers={"Origin": "https://evil.example"},
            )
            assert response.status_code == 403
            assert await oauth.connections(USER_ID) == []

    asyncio.run(run())


def test_one_who_is_not_logged_in_logs_in_and_comes_back() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            app = await _register(client)

            page = await client.get("/app/oauth/authorize", query_string=_asked(app))
            text = await page.get_data(as_text=True)
            assert "Log in to connect Claude" in text
            assert 'name="decision"' not in text
            # Nothing is allowed without a session.
            response = await client.post(
                "/app/oauth/authorize", form={**_asked(app), "decision": "allow"}
            )
            assert response.status_code == 303
            assert response.headers["Location"].startswith("/app/oauth/authorize?")

            token = await auth.create_login_token(USER_ID)
            logged_in = await client.post("/app/login", form={"token": token})
            assert logged_in.status_code == 303
            location = logged_in.headers["Location"]
            assert location.startswith("/app/oauth/authorize?")
            asked = dict(urllib.parse.parse_qsl(location.split("?", 1)[1]))
            assert asked == _asked(app)
            page = await client.get(location)
            assert 'name="decision"' in await page.get_data(as_text=True)

            # The way back is used once: the next login goes to the app.
            token = await auth.create_login_token(USER_ID)
            logged_in = await client.post("/app/login", form={"token": token})
            assert logged_in.headers["Location"] == "/app/"

    asyncio.run(run())


def test_a_cookie_cannot_send_one_who_logs_in_elsewhere() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            client.set_cookie("localhost", routes.RETURN_COOKIE, "x=1 //evil.example")
            token = await auth.create_login_token(USER_ID)
            logged_in = await client.post("/app/login", form={"token": token})
            assert logged_in.headers["Location"] == "/app/"

    asyncio.run(run())


def test_a_refresh_token_gives_new_tokens_once() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            await _login(client)
            app, first = await _connect(client)

            async def refresh(token: str, client_id: str = app["client_id"]) -> Any:
                return await client.post(
                    "/app/oauth/token",
                    form={
                        "grant_type": "refresh_token",
                        "client_id": client_id,
                        "refresh_token": token,
                    },
                )

            # Another app cannot use it.
            other = await _register(client)
            assert (
                await refresh(first["refresh_token"], other["client_id"])
            ).status_code == 400

            response = await refresh(first["refresh_token"])
            assert response.status_code == 200
            second = await response.get_json()
            assert second["access_token"] != first["access_token"]
            assert await _status(client, second["access_token"]) == 200
            # The old ones stopped working.
            assert await _status(client, first["access_token"]) == 401
            assert (await refresh(first["refresh_token"])).status_code == 400
            assert (await refresh(first["access_token"])).status_code == 400
            # It is still one connection.
            assert len(await oauth.connections(USER_ID)) == 1

    asyncio.run(run())


def test_tokens_run_out() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            await _login(client)
            app, tokens = await _connect(client)
            now = oauth._now()

            # A code runs out too.
            code = await _allow(client, app)
            with patch(
                "spanreed.web.oauth._now", return_value=now + oauth.CODE_TTL_S + 1
            ):
                assert (await _tokens(client, app, code)).status_code == 400

            with patch("spanreed.web.oauth._now", return_value=now + 3601):
                assert await _status(client, tokens["access_token"]) == 401
                # The refresh token outlives it.
                assert len(await oauth.connections(USER_ID)) == 1
            with patch(
                "spanreed.web.oauth._now",
                return_value=now + oauth.REFRESH_TTL_S + 1,
            ):
                response = await client.post(
                    "/app/oauth/token",
                    form={
                        "grant_type": "refresh_token",
                        "client_id": app["client_id"],
                        "refresh_token": tokens["refresh_token"],
                    },
                )
                assert response.status_code in (400, 401)
                assert await oauth.connections(USER_ID) == []

    asyncio.run(run())


def test_an_app_with_a_secret_has_to_send_it() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            await _login(client)
            app = await _register(
                client, token_endpoint_auth_method="client_secret_basic"
            )
            secret = app["client_secret"]

            missing = await _tokens(client, app, await _allow(client, app))
            assert missing.status_code == 401
            wrong = await _tokens(
                client, app, await _allow(client, app), client_secret="nope"
            )
            assert wrong.status_code == 401

            basic = base64.b64encode(f"{app['client_id']}:{secret}".encode()).decode()
            response = await client.post(
                "/app/oauth/token",
                form={
                    "grant_type": "authorization_code",
                    "code": await _allow(client, app),
                    "redirect_uri": BACK,
                    "code_verifier": VERIFIER,
                },
                headers={"Authorization": f"Basic {basic}"},
            )
            assert response.status_code == 200
            posted = await _tokens(
                client, app, await _allow(client, app), client_secret=secret
            )
            assert posted.status_code == 200

    asyncio.run(run())


def test_connections_are_listed_in_settings_and_can_be_ended() -> None:
    async def run() -> None:
        async with _mcp_app() as (client, _, _):
            await _login(client)
            app, tokens = await _connect(client)

            listed = await (await client.get("/app/api/agent-tokens")).get_json()
            (connection,) = listed["connections"]
            assert connection["name"] == "Claude"
            assert set(connection) == {"id", "name", "created"}
            assert tokens["access_token"] not in json.dumps(listed)

            # Connecting again replaces the connection.
            response = await _tokens(client, app, await _allow(client, app))
            newer = await response.get_json()
            assert await _status(client, tokens["access_token"]) == 401
            (connection,) = await oauth.connections(USER_ID)

            # Another user cannot end it.
            assert not await oauth.disconnect(OTHER_USER_ID, connection.id)
            ended = await client.delete(
                f"/app/api/agent-connections/{connection.id}", headers=H
            )
            assert ended.status_code == 200
            assert await _status(client, newer["access_token"]) == 401
            response = await client.post(
                "/app/oauth/token",
                form={
                    "grant_type": "refresh_token",
                    "client_id": app["client_id"],
                    "refresh_token": newer["refresh_token"],
                },
            )
            assert response.status_code == 400
            again = await client.delete(
                f"/app/api/agent-connections/{connection.id}", headers=H
            )
            assert again.status_code == 404

    asyncio.run(run())
