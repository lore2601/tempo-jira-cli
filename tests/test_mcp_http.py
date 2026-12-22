"""MCP over HTTP: who may connect, and that everybody acts only with their own credentials."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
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
SERVE = {"TEMPO_MCP_TOKEN": TOKEN}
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
            cli,
            mcp_tools.TOOLS,
            remote=mcp_tools.REMOTE,
            read_only=read_only,
            read_only_env=mcp_tools.READ_ONLY_ENV,
        )
        server = mcp_http.build_http_server(
            dispatcher,
            version="1",
            instructions=mcp_tools.INSTRUCTIONS,
            auth=mcp_http.build_auth(settings, mcp_tools.REMOTE, read_only=read_only),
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


def check(env: dict[str, str], host: str) -> None:
    mcp_http.check_exposure(RemoteSettings.from_env(env), host, mcp_tools.REMOTE)


def test_no_authentication_only_on_this_computer() -> None:
    for host in ("127.0.0.1", "::1", "localhost"):
        check({}, host)
    for host in (ANYWHERE, "::", "192.168.1.5", "example.com", ""):
        with pytest.raises(RemoteConfigError, match="without authentication"):
            check({}, host)
    # A public address means a proxy or a tunnel in front of localhost.
    with pytest.raises(RemoteConfigError, match="without authentication"):
        check({"TEMPO_MCP_PUBLIC_URL": URL}, "127.0.0.1")
    check({"TEMPO_MCP_TOKEN": TOKEN}, ANYWHERE)
    check(OAUTH, ANYWHERE)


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
    for name, value in SERVE.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(mcp_http, "serve_http", lambda *a, **kw: served.append((a, kw)))
    assert run(["mcp", "--http", "--host", ANYWHERE, "--port", "9000"]) == 0
    (dispatcher, settings), options = served[0]
    assert settings.authenticated
    assert (options["host"], options["port"]) == (ANYWHERE, 9000)
    assert dispatcher.remote is mcp_tools.REMOTE
    assert not [name for name in dispatcher.env if name.startswith("TEMPO_MCP_")]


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
        auth = mcp_http.build_auth(RemoteSettings.from_env(env), mcp_tools.REMOTE)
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


def test_tools() -> None:
    auth = {"Authorization": f"Bearer {TOKEN}"}
    served = [t for t in mcp_tools.TOOLS if t.command not in mcp_tools.REMOTE.local_only]
    listed, unknown, invalid = rpc(
        {"TEMPO_MCP_TOKEN": TOKEN},
        [
            ("tools/list", {}),
            ("tools/call", {"name": "tempo_mcp", "arguments": {}}),
            ("tools/call", {"name": served[0].name, "arguments": {"nope": 1}}),
        ],
        auth,
    )
    catalog = mcp_server.tool_catalog(cli, served)
    tools = {t["name"]: t for t in listed.json()["result"]["tools"]}
    assert set(tools) == {t["name"] for t in catalog}
    for expected in catalog:
        assert tools[expected["name"]]["inputSchema"] == expected["inputSchema"]
        assert tools[expected["name"]]["annotations"] == expected["annotations"]
    assert "result" not in unknown.json() or unknown.json()["result"]["isError"]
    result = invalid.json()["result"]
    assert result["isError"]
    assert json.loads(result["content"][0]["text"])["error"]["reason"] == "invalidArgument"


# ---------------------------------------------------------------------------- credentials


def recorded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """Record the environment of the commands instead of running them."""
    seen: list[dict[str, str]] = []

    async def fake(_argv: Any, _stdin: Any, *, env: Mapping[str, str], **_: Any) -> Any:
        for name in mcp_tools.REMOTE.private_dirs:
            assert list(Path(env[name]).iterdir()) == []
        seen.append(dict(env))
        await anyio.sleep(0.01)
        return mcp_server.Outcome(["{}"], False)

    monkeypatch.setattr(mcp_server, "run_cli", fake)
    return seen


def test_stored_credentials_never_reach_the_commands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = recorded(monkeypatch)
    source = "".join(p.read_text("utf-8") for p in Path(mcp_server.__file__).parent.rglob("*.py"))
    names = set(re.findall(r"\b(?:TEMPO|JIRA)_[A-Z_]+[A-Z]\b", source))
    assert len(names) > 5
    for name in names:
        monkeypatch.setenv(name, "OWNER")
    remote = mcp_tools.REMOTE
    dispatcher = mcp_server.Dispatcher(cli, mcp_tools.TOOLS, remote=remote)
    own = dict.fromkeys(remote.credentials, "CALLER")

    async def main() -> None:
        for name in dispatcher.tools:
            command = mcp_server.find_command(cli, dispatcher.tools[name].command)
            schema = mcp_server.input_schema(dispatcher.tools[name], command)
            arguments = dict.fromkeys(schema.get("required", []), "1")
            await dispatcher.call(name, arguments, own)

    anyio.run(main)
    assert seen
    for env in seen:
        assert {k for k, v in env.items() if v == "OWNER"} <= set(remote.keep)
        assert {k for k, v in env.items() if v == "CALLER"} == remote.credentials
    assert len({env[remote.private_dirs[0]] for env in seen}) == len(seen)
    # What is let through is only settings.
    secret = re.compile("TOKEN$|SECRET|COOKIE|SESSION|PASSWORD|CREDENTIAL|EMAIL|ACCOUNT_ID|_FILE$")
    assert not [name for name in remote.keep if secret.search(name)]


def test_each_caller_uses_their_own_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = recorded(monkeypatch)
    call = ("tools/call", {"name": "tempo_auth_status", "arguments": {}})
    auth = {"Authorization": f"Bearer {TOKEN}"}
    headers = mcp_tools.REMOTE.headers
    for user in ("ann", "bob"):
        mine = {name: f"{user} {name}" for name in headers}
        response = rpc({"TEMPO_MCP_TOKEN": TOKEN}, [call], {**auth, **mine})[0]
        assert not response.json()["result"].get("isError")
        assert {var: seen[-1][var] for var in headers.values()} == {
            var: f"{user} {name}" for name, var in headers.items()
        }
    for missing in mcp_tools.REMOTE.required_headers:
        mine = {name: "x" for name in headers if name != missing}
        result = rpc({"TEMPO_MCP_TOKEN": TOKEN}, [call], {**auth, **mine})[0].json()["result"]
        assert result["isError"]
        assert "credentialsRequired" in result["content"][0]["text"]
    assert len(seen) == 2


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
