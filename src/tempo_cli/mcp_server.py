"""MCP bridge: exposes selected ``tempo`` commands as tools of an MCP server.

Tool schemas are derived from the click commands, so they cannot drift from the CLI. Every
call runs the CLI itself in a child process (``python -m tempo_cli --format json ...``): policy,
validation, ``--dry-run``/``--yes`` and exit codes are exactly those of the command line, and
nothing a command prints can corrupt the protocol stream.

Which commands are exposed is an explicit list in ``mcp_tools.py``. The ``mcp`` package is an
optional extra: this module imports it only when a server is built. This module serves over
stdio; ``mcp_http.py`` serves the same tools over HTTP.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

import click

if TYPE_CHECKING:
    from mcp.server.lowlevel import Server

PROG = "tempo"
MODULE = "tempo_cli"
TOOL_PREFIX = "tempo"
ENV_PREFIX = "TEMPO"
MAX_PARALLEL = 8  # child processes at the same time

FIELDS_HELP = "Comma-separated output fields to keep (dotted paths allowed), to save tokens."
CONFIRM_NOTE = (
    "Changes data. First call it with dry_run=true and show the user the exact preview; "
    "call it with yes=true only after they approve."
)
COMMON_HELP = {
    "yes": "Set to true only after the user approved this exact action. Without it, it is refused.",
    "dry_run": "Validate and return the request that would be sent, without sending it.",
}


@dataclass(frozen=True)
class JsonStdin:
    """Replaces a FILE argument with structured data, passed to the command on stdin."""

    argument: str
    name: str
    schema: Mapping[str, Any]


@dataclass(frozen=True)
class Tool:
    """How one CLI command is exposed. ``hide`` and ``help`` use tool parameter names."""

    command: str
    access: Literal["read", "write", "destructive"] = "read"
    description: str | None = None
    hide: tuple[str, ...] = ()
    help: Mapping[str, str] = field(default_factory=dict)
    stdin: JsonStdin | None = None

    @property
    def name(self) -> str:
        return f"{TOOL_PREFIX}_{self.command}".replace(" ", "_").replace("-", "_")


@dataclass(frozen=True)
class Outcome:
    """The result of one CLI run, as text for the model."""

    texts: list[str]
    is_error: bool


class ArgumentError(ValueError):
    """The arguments of a tool call do not fit its schema."""


# ------------------------------------------------------------------------------ schemas


def find_command(root: click.Command, path: str) -> click.Command:
    command = root
    for part in path.split():
        if not isinstance(command, click.Group) or part not in command.commands:
            raise LookupError(f"No such command: {path!r}")
        command = command.commands[part]
    return command


def _long_flag(option: click.Option) -> str:
    return max(option.opts, key=len)


def parameter_name(param: click.Parameter) -> str:
    """The public name: the flag without dashes (``--from`` is ``from``), or the argument."""
    if isinstance(param, click.Option):
        return _long_flag(param).lstrip("-").replace("-", "_")
    return str(param.name)


def exposed_parameters(tool: Tool, command: click.Command) -> dict[str, click.Parameter]:
    hidden = {*tool.hide, "help"}
    if tool.stdin:
        hidden.add(tool.stdin.argument)
    return {parameter_name(p): p for p in command.params if parameter_name(p) not in hidden}


def _type_schema(kind: click.ParamType[Any]) -> dict[str, Any]:
    if isinstance(kind, click.Choice):
        return {"type": "string", "enum": [str(c) for c in kind.choices]}
    if isinstance(kind, click.IntRange | click.FloatRange):
        schema: dict[str, Any] = {
            "type": "integer" if isinstance(kind, click.IntRange) else "number"
        }
        if kind.min is not None:
            schema["exclusiveMinimum" if kind.min_open else "minimum"] = kind.min
        if kind.max is not None:
            schema["exclusiveMaximum" if kind.max_open else "maximum"] = kind.max
        return schema
    simple = {"integer": "integer", "float": "number", "boolean": "boolean"}
    return {"type": simple.get(kind.name, "string")}


def _is_list(param: click.Parameter) -> bool:
    return param.nargs == -1 or (isinstance(param, click.Option) and param.multiple)


def _property(param: click.Parameter, help_text: str | None) -> dict[str, Any]:
    schema = _type_schema(param.type)
    if _is_list(param):
        schema = {"type": "array", "items": schema}
    text = help_text
    if isinstance(param, click.Option):
        text = text or param.help or param.metavar
        if param.secondary_opts:
            schema["default"] = bool(param.default)
        elif not param.is_flag and isinstance(param.default, str | int | float) and param.default:
            schema["default"] = param.default
    if text:
        schema["description"] = text
    return schema


def input_schema(tool: Tool, command: click.Command) -> dict[str, Any]:
    params = exposed_parameters(tool, command)
    help_texts = {**COMMON_HELP, **tool.help}
    properties = {name: _property(p, help_texts.get(name)) for name, p in params.items()}
    required = [name for name, p in params.items() if p.required]
    if tool.stdin:
        properties = {tool.stdin.name: dict(tool.stdin.schema), **properties}
        required.insert(0, tool.stdin.name)
    properties["fields"] = {"type": "string", "description": FIELDS_HELP}
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


def describe(tool: Tool, command: click.Command) -> str:
    text = tool.description or (command.help or "").replace("\b\n", "").strip()
    if tool.access != "read":
        text = f"{text}\n\n{CONFIRM_NOTE}"
    return text


def tool_catalog(
    root: click.Command, tools: Sequence[Tool], *, read_only: bool = False
) -> list[dict[str, Any]]:
    """The tools as plain data: what ``tools/list`` returns."""
    catalog = []
    for tool in tools:
        if read_only and tool.access != "read":
            continue
        command = find_command(root, tool.command)
        catalog.append(
            {
                "name": tool.name,
                "description": describe(tool, command),
                "inputSchema": input_schema(tool, command),
                "annotations": {
                    "readOnlyHint": tool.access == "read",
                    "destructiveHint": tool.access == "destructive",
                    "openWorldHint": True,
                },
            }
        )
    return catalog


# ---------------------------------------------------------------------------- arguments


def _text(name: str, value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        raise ArgumentError(f"{name}: expected a single value, got {type(value).__name__}")
    text = str(value)
    if "\0" in text:
        raise ArgumentError(f"{name}: NUL characters are not allowed")
    return text


def _texts(name: str, value: Any, param: click.Parameter) -> list[str]:
    if _is_list(param) and isinstance(value, list):
        return [_text(name, v) for v in value]
    return [_text(name, value)]


def build_argv(
    tool: Tool, command: click.Command, arguments: Mapping[str, Any]
) -> tuple[list[str], bytes]:
    """Translate tool arguments into CLI arguments and stdin.

    Options are always written ``--flag=value`` and positional arguments follow ``--``, so a
    value that starts with a dash can never be read as another option.
    """
    given = {k: v for k, v in arguments.items() if v is not None}
    params = exposed_parameters(tool, command)
    allowed = {*params, "fields"} | ({tool.stdin.name} if tool.stdin else set())
    unknown = sorted(set(given) - allowed)
    if unknown:
        raise ArgumentError(f"Unknown parameters: {', '.join(unknown)}")
    required = [name for name, p in params.items() if p.required]
    if tool.stdin:
        required.append(tool.stdin.name)
    missing = [name for name in required if name not in given]
    if missing:
        raise ArgumentError(f"Missing required parameters: {', '.join(missing)}")

    argv = ["--format=json"]
    if "fields" in given:
        argv.append(f"--fields={_text('fields', given['fields'])}")
    argv += tool.command.split()
    positional: list[str] = []
    for param in command.params:
        name = parameter_name(param)
        if tool.stdin and name == tool.stdin.argument:
            positional.append("-")
        if name not in params or name not in given:
            continue
        value = given[name]
        if not isinstance(param, click.Option):
            positional += _texts(name, value, param)
        elif param.is_flag:
            if not isinstance(value, bool):
                raise ArgumentError(f"{name}: expected true or false")
            if value:
                argv.append(_long_flag(param))
            elif param.secondary_opts:
                argv.append(max(param.secondary_opts, key=len))
        else:
            argv += [f"{_long_flag(param)}={text}" for text in _texts(name, value, param)]
    if positional:
        argv += ["--", *positional]
    stdin = json.dumps(given[tool.stdin.name]).encode() if tool.stdin else b""
    return argv, stdin


# ---------------------------------------------------------------------------- execution


def _failure(reason: str, message: str, hint: str | None = None) -> Outcome:
    error: dict[str, Any] = {"reason": reason, "message": message}
    if hint:
        error["hint"] = hint
    return Outcome([json.dumps({"error": error}, ensure_ascii=False)], True)


async def run_cli(
    argv: Sequence[str], stdin: bytes, *, env: Mapping[str, str], timeout: float, writes: bool
) -> Outcome:
    import anyio

    # -P keeps the working directory (often somebody else's repository) out of sys.path.
    command = [sys.executable, "-P", "-m", MODULE, *argv]
    try:
        with anyio.fail_after(timeout):
            done = await anyio.run_process(
                command,
                input=stdin,
                check=False,
                env={**env, "PYTHONUTF8": "1"},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except TimeoutError:
        return _failure(
            "timeout",
            f"No answer within {timeout:g} seconds",
            "The change may have been applied anyway: check before trying again."
            if writes
            else f"Try again, or start the server with a higher `{PROG} mcp --timeout`.",
        )
    except (OSError, ValueError) as exc:
        return _failure("internal", f"Could not run {PROG}: {exc}")
    out = done.stdout.decode("utf-8", "replace").strip()
    err = done.stderr.decode("utf-8", "replace").strip()
    texts = [t for t in (out, err) if t]
    return Outcome(texts or ["(no output)"], done.returncode != 0)


# ------------------------------------------------------------------------------- remote


@dataclass(frozen=True)
class Remote:
    """How the HTTP server treats credentials: it never uses any that are stored on the server.

    Each caller brings their own, or the tool is not offered. The commands get none of the
    variables that start with ``prefixes``, except the harmless settings listed in ``keep``, and
    an empty private directory in place of each of ``private_dirs``, where logins are stored.
    """

    prefixes: tuple[str, ...]
    keep: tuple[str, ...]
    private_dirs: tuple[str, ...]
    local_only: tuple[str, ...] = ()  # commands that need something stored on the server
    headers: Mapping[str, str] = field(default_factory=dict)  # HTTP header -> variable
    required_headers: tuple[str, ...] = ()
    # Google sign-in: the caller's own access token goes in this variable, with these scopes.
    google_token_env: str | None = None
    google_scopes: tuple[str, ...] = ()
    google_scopes_read_only: tuple[str, ...] = ()

    @property
    def credentials(self) -> frozenset[str]:
        """Every variable that must come from the caller before a command can run."""
        needed = {self.headers[name] for name in self.required_headers}
        return frozenset(needed | ({self.google_token_env} if self.google_token_env else set()))

    def base_env(self, env: Mapping[str, str], settings: Mapping[str, str]) -> dict[str, str]:
        clean = {
            k: v
            for k, v in env.items()
            if not k.upper().startswith(self.prefixes) or k.upper() in self.keep
        }
        # requests would otherwise add the logins found in ~/.netrc.
        return {**clean, **settings, "NETRC": os.devnull}


# --------------------------------------------------------------------------- dispatcher


class Dispatcher:
    """Runs tool calls. Shared by the stdio server and the HTTP one (``mcp_http.py``)."""

    def __init__(
        self,
        root: click.Command,
        tools: Sequence[Tool],
        *,
        read_only: bool = False,
        read_only_env: str | None = None,
        serial_reads: bool = False,
        timeout: float = 120,
        remote: Remote | None = None,
        remote_settings: Mapping[str, str] | None = None,
    ) -> None:
        import anyio

        if remote:
            tools = [t for t in tools if t.command not in remote.local_only]
        self.root = root
        self.remote = remote
        self.read_only = read_only
        self.tools = {t.name: t for t in tools if not read_only or t.access == "read"}
        self.catalog = tool_catalog(root, tools, read_only=read_only)
        self.serial_reads = serial_reads
        self.timeout = timeout
        # The secrets that protect the HTTP server are of no use to the commands.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(f"{ENV_PREFIX}_MCP_")}
        if remote:
            self.env = remote.base_env(self.env, remote_settings or {})
        if read_only and read_only_env:
            self.env[read_only_env] = "1"
        # Clients may call tools in parallel. Writes go one at a time, so that duplicate and limit
        # checks see the previous write; reads too when they share server-side session state.
        self._lock = anyio.Lock()
        self._slots = anyio.CapacityLimiter(MAX_PARALLEL)

    async def call(
        self,
        name: str,
        arguments: Mapping[str, Any],
        credentials: Mapping[str, str] | None = None,
    ) -> Outcome:
        """Run a tool. ``credentials`` are the caller's own, and only for the remote server."""
        tool = self.tools.get(name)
        if tool is None:
            return _failure("unknownTool", f"Unknown tool: {name}")
        try:
            argv, stdin = build_argv(tool, find_command(self.root, tool.command), arguments)
        except ArgumentError as exc:
            return _failure("invalidArgument", str(exc))
        if self.remote and not self.remote.credentials <= set(credentials or {}):
            return _failure(
                "credentialsRequired",
                "This server stores no credentials, and yours did not arrive with the request",
                _credentials_hint(self.remote),
            )
        writes = tool.access != "read"
        async with self._lock if writes or self.serial_reads else self._slots:
            if self.remote is None:
                return await run_cli(argv, stdin, env=self.env, timeout=self.timeout, writes=writes)
            # A new directory for each call: nothing passes from one caller to another.
            with tempfile.TemporaryDirectory(
                prefix=f"{PROG}-", ignore_cleanup_errors=True
            ) as private:
                env = {**self.env, **dict.fromkeys(self.remote.private_dirs, private)}
                return await run_cli(
                    argv,
                    stdin,
                    env={**env, **(credentials or {})},
                    timeout=self.timeout,
                    writes=writes,
                )


def _credentials_hint(remote: Remote) -> str:
    if remote.google_token_env:
        return "Connect again and sign in with your own Google account."
    names = ", ".join(remote.required_headers)
    return f"Set these HTTP headers, with your own tokens, in the settings of your client: {names}."


# ------------------------------------------------------------------------- stdio server


def build_server(dispatcher: Dispatcher, *, version: str, instructions: str) -> Server[Any]:
    """The MCP server used over stdio."""
    from mcp import types
    from mcp.server.lowlevel import Server

    listing = [types.Tool.model_validate(entry) for entry in dispatcher.catalog]

    async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=listing)

    async def call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        outcome = await dispatcher.call(params.name, params.arguments or {})
        content: list[Any] = [types.TextContent(type="text", text=t) for t in outcome.texts]
        return types.CallToolResult(content=content, is_error=outcome.is_error)

    return Server(
        PROG,
        version=version,
        instructions=instructions,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


def serve(server: Server[Any]) -> None:
    """Serve over stdin/stdout until the client disconnects."""
    import anyio
    from mcp.server.stdio import stdio_server

    async def main() -> None:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    anyio.run(main)
