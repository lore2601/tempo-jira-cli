"""``tempo mcp``: serve the CLI as an MCP server, over stdio or HTTP."""

from __future__ import annotations

import sys

import click

from tempo_cli import __version__, config, mcp_server, mcp_tools
from tempo_cli.commands._common import pass_app
from tempo_cli.context import AppContext
from tempo_cli.errors import AuthError, ValidationError
from tempo_cli.output import info


@click.command("mcp")
@click.option("--read-only", is_flag=True, help="Expose only the reading tools and block writes.")
@click.option(
    "--timeout",
    type=click.IntRange(min=1),
    default=120,
    show_default=True,
    help="Seconds before a tool call is stopped.",
)
@click.option("--http", "over_http", is_flag=True, help="Serve over HTTP instead of stdio.")
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="With --http: address to listen on. Others than localhost need authentication.",
)
@click.option(
    "--port",
    type=click.IntRange(1, 65535),
    default=8000,
    show_default=True,
    help="With --http: port to listen on.",
)
@click.option("--list-tools", is_flag=True, help="Print the tools as JSON and exit.")
@pass_app
@click.pass_context
def group(
    ctx: click.Context,
    app: AppContext,
    read_only: bool,
    timeout: int,
    over_http: bool,
    host: str,
    port: int,
    list_tools: bool,
) -> None:
    """Run as an MCP server, for Claude, Codex, Antigravity and other MCP clients.

    By default the client starts this command by itself and talks to it over stdio: see
    docs/mcp.md. Needs the `mcp` extra: pipx install "tempo-jira-cli[mcp]".

    With --http it serves on http://HOST:PORT/mcp, for a remote server: see docs/mcp-remote.md.
    Needs the `remote` extra. Authentication is set with TEMPO_MCP_* variables. In this mode the
    credentials stored on the server are never used.
    """
    root = ctx.find_root().command
    if list_tools:
        hidden = mcp_tools.REMOTE.local_only if over_http else ()
        tools = [t for t in mcp_tools.TOOLS if t.command not in hidden]
        catalog = mcp_server.tool_catalog(root, tools, read_only=read_only)
        app.printer.item({"tools": catalog})
        return
    try:
        dispatcher = mcp_server.Dispatcher(
            root,
            mcp_tools.TOOLS,
            read_only=read_only,
            read_only_env=mcp_tools.READ_ONLY_ENV,
            # Remote callers share no session: each brings their own credentials, or none.
            serial_reads=mcp_tools.SERIAL_READS and not over_http,
            timeout=timeout,
            remote=mcp_tools.REMOTE if over_http else None,
            remote_settings={"TEMPO_CONFIG": str(config.config_file(app.env))},
        )
        if over_http:
            from tempo_cli import mcp_http
        else:
            server = mcp_server.build_server(
                dispatcher, version=__version__, instructions=mcp_tools.INSTRUCTIONS
            )
    except ImportError as exc:
        extra = "remote" if over_http else "mcp"
        raise AuthError(
            f"This mode needs the optional '{extra}' dependencies",
            hint=f"Install the extra: pipx install --force 'tempo-jira-cli[{extra}]'",
            reason="missingDependency",
        ) from exc
    if over_http:
        try:
            settings = mcp_http.RemoteSettings.from_env(app.env)
            mcp_http.check_exposure(settings, host, mcp_tools.REMOTE)
        except mcp_http.RemoteConfigError as exc:
            raise ValidationError(
                str(exc), hint="See docs/mcp-remote.md.", reason="unsafeOrInvalidSetup"
            ) from exc
        mcp_http.serve_http(
            dispatcher,
            settings,
            version=__version__,
            instructions=mcp_tools.INSTRUCTIONS,
            host=host,
            port=port,
        )
        return
    if sys.stdin.isatty():
        info("Waiting for an MCP client on stdin (Ctrl-C to stop). See docs/mcp.md.")
    mcp_server.serve(server)
