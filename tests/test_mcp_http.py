"""MCP over HTTP: who may connect, and that the tools are the same as over stdio."""

from __future__ import annotations

import json
from typing import Any

import anyio
import httpx2
import pytest

from tempo_cli import mcp_http, mcp_server, mcp_tools
from tempo_cli.cli import cli, run
from tempo_cli.mcp_http import RemoteConfigError, RemoteSettings

TOKEN = "t" * 40
URL = "https://mcp.example.com"
ANYWHERE = "0.0.0.0"  # noqa: S104
OAUTH = {
    "TEMPO_MCP_OAUTH": "google",
    "TEMPO_MCP_OAUTH_CLIENT_ID": "client",
    "TEMPO_MCP_OAUTH_CLIENT_SECRET": "s" * 32,
    "TEMPO_MCP_ALLOWED_USERS": "Me@example.com, other@example.com",
    "TEMPO_MCP_PUBLIC_URL": URL,
}
HEADERS = {"Accept": "application/json, text/event-stream", "Host": "mcp.example.com"}


def rpc(
    env: dict[str, str],
    requests: list[tuple[str, dict[str, Any]]],
    headers: dict[str, str] | None = None,
    read_only: bool = False,
) -> list[httpx2.Response]:
    """Post JSON-RPC requests to the real HTTP application, in memory."""

    async def main() -> list[httpx2.Response]:
        settings = RemoteSettings.from_env(env)
        dispatcher = mcp_server.Dispatcher(
            cli, mcp_tools.TOOLS, read_only=read_only, read_only_env=mcp_tools.READ_ONLY_ENV
        )
        server = mcp_http.build_http_server(
            dispatcher,
            version="1",
            instructions=mcp_tools.INSTRUCTIONS,
            auth=mcp_http.build_auth(settings),
        )
        app = server.http_app(json_response=True, **mcp_http.app_options(settings))
        transport = httpx2.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(transport=transport, base_url=URL) as client,
        ):
            return [
                await client.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                    headers={**HEADERS, **(headers or {})},
                )
                for method, params in requests
            ]

    return anyio.run(main)


@pytest.fixture(autouse=True)
def oauth_state(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fastmcp.settings.home", tmp_path / "fastmcp")


# ------------------------------------------------------------------------------- settings


def test_no_authentication_only_on_this_computer() -> None:
    nothing = RemoteSettings.from_env({})
    for host in ("127.0.0.1", "::1", "localhost"):
        mcp_http.check_exposure(nothing, host)
    for host in (ANYWHERE, "::", "192.168.1.5", "example.com", ""):
        with pytest.raises(RemoteConfigError, match="without authentication"):
            mcp_http.check_exposure(nothing, host)
    # A public address means a proxy or a tunnel in front of localhost.
    published = RemoteSettings.from_env({"TEMPO_MCP_PUBLIC_URL": URL})
    with pytest.raises(RemoteConfigError, match="without authentication"):
        mcp_http.check_exposure(published, "127.0.0.1")
    mcp_http.check_exposure(RemoteSettings.from_env({"TEMPO_MCP_TOKEN": TOKEN}), ANYWHERE)


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"TEMPO_MCP_TOKEN": "short"}, "too short"),
        ({"TEMPO_MCP_OAUTH": "facebook"}, "must be one of"),
        ({**OAUTH, "TEMPO_MCP_ALLOWED_USERS": ""}, "ALLOWED_USERS"),
        ({**OAUTH, "TEMPO_MCP_ALLOWED_USERS": " , "}, "ALLOWED_USERS"),
        ({**OAUTH, "TEMPO_MCP_PUBLIC_URL": ""}, "PUBLIC_URL"),
        ({"TEMPO_MCP_PUBLIC_URL": "http://mcp.example.com"}, "https"),
        ({"TEMPO_MCP_PUBLIC_URL": f"{URL}/mcp"}, "without a path"),
    ],
)
def test_bad_settings(env: dict[str, str], message: str) -> None:
    with pytest.raises(RemoteConfigError, match=message):
        RemoteSettings.from_env(env)


def test_command_refuses_an_open_server(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TEMPO_MCP_TOKEN", raising=False)
    assert run(["--format", "json", "mcp", "--http", "--host", ANYWHERE]) == 3
    assert json.loads(capsys.readouterr().err)["error"]["reason"] == "unsafeOrInvalidSetup"


def test_command_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    served: list[Any] = []
    monkeypatch.setenv("TEMPO_MCP_TOKEN", TOKEN)
    monkeypatch.setattr(mcp_http, "serve_http", lambda *a, **kw: served.append((a, kw)))
    assert run(["mcp", "--http", "--host", ANYWHERE, "--port", "9000"]) == 0
    (dispatcher, settings), options = served[0]
    assert settings.token == TOKEN
    assert (options["host"], options["port"]) == (ANYWHERE, 9000)
    assert "TEMPO_MCP_TOKEN" not in dispatcher.env


# ------------------------------------------------------------------------- authentication


def test_token_is_required() -> None:
    env = {"TEMPO_MCP_TOKEN": TOKEN}
    request = ("tools/list", {})
    assert rpc(env, [request])[0].status_code == 401
    for value in ("Bearer " + "x" * 40, "Bearer", f"Basic {TOKEN}"):
        assert rpc(env, [request], {"Authorization": value})[0].status_code == 401
    assert rpc(env, [request], {"Authorization": f"Bearer {TOKEN}"})[0].status_code == 200


def test_oauth_and_token_together() -> None:
    env = {**OAUTH, "TEMPO_MCP_TOKEN": TOKEN}
    refused = rpc(env, [("tools/list", {})])[0]
    assert refused.status_code == 401
    assert "resource_metadata" in refused.headers["www-authenticate"]
    allowed = rpc(env, [("tools/list", {})], {"Authorization": f"Bearer {TOKEN}"})[0]
    assert allowed.status_code == 200


@pytest.mark.parametrize(
    ("provider", "claims", "allowed"),
    [
        ("google", {"email": "me@example.com", "email_verified": "true"}, True),
        ("google", {"email": "ME@example.com", "email_verified": True}, True),
        ("google", {"email": "me@example.com", "email_verified": "false"}, False),
        ("google", {"email": "me@example.com"}, False),
        ("google", {"email": "you@example.com", "email_verified": "true"}, False),
        ("google", {}, False),
        ("github", {"login": "Octocat", "sub": "1"}, True),
        ("github", {"login": "renamed", "sub": "583231"}, True),
        ("github", {"login": "someone", "sub": "2", "email": "octocat"}, False),
        ("github", {}, False),
    ],
)
def test_oauth_only_admits_listed_users(
    provider: str, claims: dict[str, Any], allowed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def signed_in(_self: Any, token: str) -> mcp_http.AccessToken:
        return mcp_http.AccessToken(token=token, client_id="c", scopes=[], claims=claims)

    monkeypatch.setattr("fastmcp.server.auth.OAuthProxy.load_access_token", signed_in)
    users = "me@example.com" if provider == "google" else "octocat,583231"
    env = {**OAUTH, "TEMPO_MCP_OAUTH": provider, "TEMPO_MCP_ALLOWED_USERS": users}

    async def main() -> Any:
        auth = mcp_http.build_auth(RemoteSettings.from_env(env))
        assert auth is not None
        return await auth.verify_token("anything")

    assert (anyio.run(main) is not None) == allowed


@pytest.mark.parametrize(
    ("header", "value", "status"),
    [("Host", "evil.example", 421), ("Origin", "https://evil.example", 403), ("Origin", URL, 200)],
)
def test_host_and_origin_are_checked(header: str, value: str, status: int) -> None:
    env = {"TEMPO_MCP_TOKEN": TOKEN, "TEMPO_MCP_PUBLIC_URL": URL}
    headers = {"Authorization": f"Bearer {TOKEN}", header: value}
    assert rpc(env, [("tools/list", {})], headers)[0].status_code == status


# ---------------------------------------------------------------------------------- tools


def test_same_tools_as_stdio() -> None:
    auth = {"Authorization": f"Bearer {TOKEN}"}
    listed, unknown, invalid = rpc(
        {"TEMPO_MCP_TOKEN": TOKEN},
        [
            ("tools/list", {}),
            ("tools/call", {"name": "tempo_mcp", "arguments": {}}),
            ("tools/call", {"name": mcp_tools.TOOLS[0].name, "arguments": {"nope": 1}}),
        ],
        auth,
    )
    catalog = mcp_server.tool_catalog(cli, mcp_tools.TOOLS)
    tools = {t["name"]: t for t in listed.json()["result"]["tools"]}
    assert set(tools) == {t["name"] for t in catalog}
    for expected in catalog:
        assert tools[expected["name"]]["inputSchema"] == expected["inputSchema"]
        assert tools[expected["name"]]["annotations"] == expected["annotations"]
    assert "result" not in unknown.json() or unknown.json()["result"]["isError"]
    result = invalid.json()["result"]
    assert result["isError"]
    assert json.loads(result["content"][0]["text"])["error"]["reason"] == "invalidArgument"


def test_read_only() -> None:
    listed = rpc(
        {"TEMPO_MCP_TOKEN": TOKEN},
        [("tools/list", {})],
        {"Authorization": f"Bearer {TOKEN}"},
        read_only=True,
    )[0]
    tools = listed.json()["result"]["tools"]
    assert tools
    assert all(t["annotations"]["readOnlyHint"] for t in tools)


def test_remote_instructions_fit_the_limit_of_the_clients() -> None:
    assert len(mcp_http.REMOTE_NOTE + mcp_tools.INSTRUCTIONS) <= 2048
