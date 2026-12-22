"""``tempo mcp --http``: the same MCP tools over HTTP, for a remote server. Uses FastMCP.

Two rules are enforced. The server never uses credentials stored on it: each caller acts with
their own (see ``Remote`` in ``mcp_server.py``). And without authentication it only listens on
this computer. Import this module lazily: ``fastmcp`` is an optional extra.
"""

from __future__ import annotations

import hmac
import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, AuthProvider, MultiAuth, TokenVerifier
from fastmcp.server.auth.providers.github import GitHubProvider
from fastmcp.server.auth.providers.google import GoogleProvider
from fastmcp.server.dependencies import get_access_token, get_http_request
from fastmcp.tools.base import Tool as FastMCPTool
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent, ToolAnnotations
from pydantic import PrivateAttr
from starlette.requests import Request
from starlette.responses import JSONResponse

from tempo_cli.mcp_server import ENV_PREFIX, PROG, Dispatcher, Remote

PATH = "/mcp"
MIN_TOKEN_LENGTH = 32
TOKEN_CACHE_SECONDS = 300
TOKEN_RENEWAL_SECONDS = 180  # renew Google tokens this long before they expire
GOOGLE_SCOPES = ["openid", "https://www.googleapis.com/auth/userinfo.email"]
REMOTE_NOTE = """\
This is a remote server without stored logins: it acts only with the credentials of the person who \
is connected. Where these rules mention a terminal, or signing in there, ask the user to check the \
connection to this server in their application instead. Never ask for tokens.

"""


class RemoteConfigError(ValueError):
    """The server would be unsafe, or cannot work, with these settings."""


# ------------------------------------------------------------------------------ settings


@dataclass(frozen=True)
class OAuthSettings:
    provider: str
    client_id: str
    client_secret: str
    users: frozenset[str]


@dataclass(frozen=True)
class RemoteSettings:
    """Read from ``TEMPO_MCP_*`` variables; never from flags, which other users can see."""

    token: str | None = None
    oauth: OAuthSettings | None = None
    public_url: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> RemoteSettings:
        def get(name: str) -> str:
            return env.get(f"{ENV_PREFIX}_MCP_{name}", "").strip()

        token = get("TOKEN")
        if token and len(token) < MIN_TOKEN_LENGTH:
            raise RemoteConfigError(
                f"{ENV_PREFIX}_MCP_TOKEN is too short: use at least {MIN_TOKEN_LENGTH} random "
                "characters, e.g. from `openssl rand -hex 32`"
            )
        public_url = get("PUBLIC_URL").rstrip("/")
        if public_url:
            _check_public_url(public_url)
        provider = get("OAUTH").lower()
        oauth = None
        if provider:
            if provider not in PROVIDERS:
                raise RemoteConfigError(
                    f"{ENV_PREFIX}_MCP_OAUTH must be one of: {', '.join(PROVIDERS)}"
                )
            needed = ("OAUTH_CLIENT_ID", "OAUTH_CLIENT_SECRET", "ALLOWED_USERS", "PUBLIC_URL")
            missing = [f"{ENV_PREFIX}_MCP_{name}" for name in needed if not get(name)]
            names = (name.strip().lower() for name in get("ALLOWED_USERS").split(","))
            users = frozenset(name for name in names if name)
            if missing or not users:
                wanted = ", ".join(missing) or f"{ENV_PREFIX}_MCP_ALLOWED_USERS"
                raise RemoteConfigError(f"OAuth sign-in also needs {wanted}")
            oauth = OAuthSettings(
                provider, get("OAUTH_CLIENT_ID"), get("OAUTH_CLIENT_SECRET"), users
            )
        return cls(token or None, oauth, public_url or None)

    @property
    def authenticated(self) -> bool:
        return bool(self.token or self.oauth)


def _check_public_url(url: str) -> None:
    parts = urlsplit(url)
    secure = parts.scheme == "https" or (parts.scheme == "http" and is_loopback(parts.hostname))
    if not parts.hostname or not secure or parts.path or parts.query or parts.fragment:
        raise RemoteConfigError(
            f"{ENV_PREFIX}_MCP_PUBLIC_URL must look like https://mcp.example.com, without a path"
        )


def is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def check_exposure(settings: RemoteSettings, host: str, remote: Remote) -> None:
    """Refuse to serve without authentication anywhere but on this computer."""
    if remote.google_token_env:
        if settings.token:
            raise RemoteConfigError(
                f"{ENV_PREFIX}_MCP_TOKEN cannot be used here: a shared token does not say who is "
                "calling. Each person must sign in with their own Google account"
            )
        if settings.oauth is None or settings.oauth.provider != "google":
            raise RemoteConfigError(
                f"Set {ENV_PREFIX}_MCP_OAUTH=google and its companions: each person signs in with "
                "their own Google account, and the server acts only with that"
            )
    if settings.authenticated or (is_loopback(host) and not settings.public_url):
        return
    raise RemoteConfigError(
        "Refusing to serve without authentication: anybody could use this server. "
        f"Set {ENV_PREFIX}_MCP_TOKEN, or {ENV_PREFIX}_MCP_OAUTH and its companions"
    )


# ------------------------------------------------------------------------ authentication


class SecretVerifier(TokenVerifier):
    """Accepts one long-lived bearer token, which grants the given scopes."""

    def __init__(self, secret: str, scopes: list[str]) -> None:
        super().__init__()
        self._secret = secret.encode()
        self._scopes = scopes

    async def verify_token(self, token: str) -> AccessToken | None:
        if not hmac.compare_digest(token.encode("utf-8", "replace"), self._secret):
            return None
        return AccessToken(token=token, client_id="static-token", scopes=self._scopes)


def google_user(claims: Mapping[str, Any]) -> set[str]:
    if str(claims.get("email_verified")).lower() != "true" or not claims.get("email"):
        return set()
    return {str(claims["email"]).lower()}


def github_user(claims: Mapping[str, Any]) -> set[str]:
    """The user name and the numeric id, which (unlike the name) never changes hands."""
    return {str(claims[key]).lower() for key in ("login", "sub") if claims.get(key)}


class ListedGoogle(GoogleProvider):
    """Google sign-in, for the listed e-mail addresses only."""

    allowed_users: frozenset[str] = frozenset()

    async def load_access_token(self, token: str) -> Any:
        access = await super().load_access_token(token)
        return access if access and google_user(access.claims or {}) & self.allowed_users else None


class ListedGitHub(GitHubProvider):
    """GitHub sign-in, for the listed user names or numeric ids only."""

    allowed_users: frozenset[str] = frozenset()

    async def load_access_token(self, token: str) -> Any:
        access = await super().load_access_token(token)
        return access if access and github_user(access.claims or {}) & self.allowed_users else None


PROVIDERS = ("google", "github")


def build_auth(
    settings: RemoteSettings, remote: Remote, *, read_only: bool = False
) -> AuthProvider | None:
    if settings.oauth is None:
        return SecretVerifier(settings.token, []) if settings.token else None
    oauth = settings.oauth
    common: dict[str, Any] = {
        "client_id": oauth.client_id,
        "client_secret": oauth.client_secret,
        "base_url": settings.public_url,
        "cache_ttl_seconds": TOKEN_CACHE_SECONDS,
    }
    provider: ListedGoogle | ListedGitHub
    if oauth.provider == "google":
        scopes = remote.google_scopes_read_only if read_only else remote.google_scopes
        provider = ListedGoogle(
            required_scopes=[*GOOGLE_SCOPES, *scopes],
            token_expiry_threshold_seconds=TOKEN_RENEWAL_SECONDS,
            **common,
        )
    else:
        provider = ListedGitHub(required_scopes=["read:user"], **common)
    provider.allowed_users = oauth.users
    if not settings.token:
        return provider
    verifier = SecretVerifier(settings.token, provider.required_scopes)
    return MultiAuth(server=provider, verifiers={"static-token": verifier})


# -------------------------------------------------------------------------------- server


def caller_credentials(remote: Remote) -> dict[str, str]:
    """The credentials that came with the current request, as variables for the command."""
    found: dict[str, str] = {}
    if remote.headers:
        headers = get_http_request().headers
        found = {var: headers[name] for name, var in remote.headers.items() if headers.get(name)}
    if remote.google_token_env:
        access = get_access_token()
        if access and google_user(access.claims):  # only a person who signed in with Google
            found[remote.google_token_env] = access.token
    return found


class CliTool(FastMCPTool):
    """A FastMCP tool that hands its arguments to the dispatcher, which validates them."""

    _dispatcher: Dispatcher = PrivateAttr()

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        remote = self._dispatcher.remote
        if remote is None:
            raise RuntimeError("The HTTP server needs a dispatcher in remote mode")
        outcome = await self._dispatcher.call(self.name, arguments, caller_credentials(remote))
        return ToolResult(
            content=[TextContent(type="text", text=t) for t in outcome.texts],
            is_error=outcome.is_error,
        )


def build_http_server(
    dispatcher: Dispatcher, *, version: str, instructions: str, auth: AuthProvider | None
) -> FastMCP:
    server = FastMCP(PROG, version=version, instructions=REMOTE_NOTE + instructions, auth=auth)
    for entry in dispatcher.catalog:
        tool = CliTool(
            name=entry["name"],
            description=entry["description"],
            parameters=entry["inputSchema"],
            annotations=ToolAnnotations.model_validate(entry["annotations"]),
        )
        tool._dispatcher = dispatcher
        server.add_tool(tool)

    @server.custom_route("/health", methods=["GET"])
    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    return server


def app_options(settings: RemoteSettings) -> dict[str, Any]:
    """Options for ``FastMCP.http_app`` and ``FastMCP.run_http_async``.

    Stateless: no session to lose when the server restarts. The Host check stops web pages from
    reaching a server on localhost (DNS rebinding).
    """
    options: dict[str, Any] = {
        "path": PATH,
        "stateless_http": True,
        "host_origin_protection": "auto",
    }
    if settings.public_url:
        options["allowed_hosts"] = [urlsplit(settings.public_url).hostname]
        # Behind a TLS proxy this server sees http://, so its own https:// origin must be listed.
        options["allowed_origins"] = [settings.public_url]
    return options


def serve_http(
    dispatcher: Dispatcher,
    settings: RemoteSettings,
    *,
    version: str,
    instructions: str,
    host: str,
    port: int,
) -> None:
    import anyio

    if dispatcher.remote is None:
        raise RuntimeError("The HTTP server needs a dispatcher in remote mode")
    auth = build_auth(settings, dispatcher.remote, read_only=dispatcher.read_only)
    server = build_http_server(dispatcher, version=version, instructions=instructions, auth=auth)

    async def main() -> None:
        await server.run_http_async(
            show_banner=False, host=host, port=port, **app_options(settings)
        )

    anyio.run(main)
