# MCP mode

`tempo mcp` turns the CLI into a [Model Context Protocol](https://modelcontextprotocol.io/) server, so an AI application can call it as a set of tools, without a shell. It works with Claude Code, Claude Desktop, OpenAI Codex, Google Antigravity, Gemini CLI, Cursor, VS Code and any other client that starts local (stdio) servers.

To reach it from claude.ai, ChatGPT or another computer, run it on a server: see [mcp-remote.md](mcp-remote.md).

- [CLI or MCP?](#cli-or-mcp)
- [Install](#install)
- [Connect a client](#connect-a-client): [Claude Code](#claude-code) · [Claude Desktop](#claude-desktop) · [OpenAI Codex](#openai-codex) · [Google Antigravity](#google-antigravity) · [Gemini CLI](#gemini-cli) · [Cursor, VS Code, others](#cursor-vs-code-and-others)
- [Tools](#tools)
- [How it works](#how-it-works)
- [Safety](#safety)
- [Troubleshooting](#troubleshooting)

## CLI or MCP?

Both run the same code with the same rules. Pick one per agent: with both, the model sees the same thing twice.

| | CLI + [skill](../skills/tempo/SKILL.md) | MCP |
|---|---|---|
| Needs | an agent that can run shell commands | an MCP client; no shell |
| Good for | coding agents, scripts, pipes, files | desktop apps, agents without a shell, per-tool approval |
| Context cost | none until used | the tool list (about 3,500 tokens), unless the client loads tools on demand |
| Coverage | every command | the commands [listed below](#tools) |

## Install

MCP mode needs Python 3.11+ and the `mcp` extra. It is available in versions later than 0.1.1.

```bash
pipx install --force "tempo-jira-cli[mcp]"        # or: uv tool install --force "tempo-jira-cli[mcp]"
# development version:
pipx install --force "tempo-jira-cli[mcp] @ git+https://github.com/lore2601/tempo-jira-cli"
```

Then sign in once in a terminal, if you have not yet: `tempo auth login` (see [setup.md](setup.md)). Prefer this to putting tokens in the configuration of the client.

Check that it works:

```bash
tempo mcp --list-tools      # prints the tools as JSON and exits
```

There is nothing to keep running: the client starts `tempo mcp` when it needs it and stops it afterwards.

**Use the full path if the client does not find the command.** Desktop applications often do not see the `PATH` of your terminal. Run `which tempo` (Windows: `where tempo`) and use the result, for example `/home/you/.local/bin/tempo`, wherever the examples below say `tempo`.

## Connect a client

### Claude Code

```bash
claude mcp add --scope user tempo -- tempo mcp
claude mcp list             # should say: Connected
```

`--scope user` makes it available in all your projects; leave it out for the current project only. To share it with a team, use `--scope project`, which writes `.mcp.json` in the repository:

```json
{
  "mcpServers": {
    "tempo": { "command": "tempo", "args": ["mcp"] }
  }
}
```

To limit the projects it can log on, pass environment variables (`-e` before `--`):

```bash
claude mcp add tempo --scope user -e TEMPO_ALLOW_PROJECTS=PROJ,OPS -- tempo mcp
```

In a session, `/mcp` shows the server and its tools. Permission rules use the name `mcp__tempo__<tool>`. In `.claude/settings.json`:

```json
{
  "permissions": {
    "allow": [
      "mcp__tempo__tempo_summary",
      "mcp__tempo__tempo_worklogs_list",
      "mcp__tempo__tempo_issues_list",
      "mcp__tempo__tempo_attributes_list"
    ],
    "ask": [
      "mcp__tempo__tempo_log",
      "mcp__tempo__tempo_log_batch",
      "mcp__tempo__tempo_worklogs_update",
      "mcp__tempo__tempo_worklogs_delete",
      "mcp__tempo__tempo_approvals_submit"
    ]
  }
}
```

### Claude Desktop

Open *Settings → Developer → Edit Config*, which opens `claude_desktop_config.json`, and add:

```json
{
  "mcpServers": {
    "tempo": { "command": "/full/path/to/tempo", "args": ["mcp"] }
  }
}
```

Then quit and reopen the application.

### OpenAI Codex

```bash
codex mcp add tempo -- tempo mcp
codex mcp list
```

This writes `~/.codex/config.toml`, which the Codex CLI, its IDE extension and the ChatGPT desktop app share. Edit that file for more control:

```toml
[mcp_servers.tempo]
command = "tempo"
args = ["mcp"]
tool_timeout_sec = 150        # Codex gives up after 60 seconds by default
env = { TEMPO_ALLOW_PROJECTS = "PROJ,OPS" }

[mcp_servers.tempo.tools.tempo_log]
approval_mode = "prompt"      # always ask before this one; repeat for the other writing tools
```

`enabled_tools` and `disabled_tools` (lists of tool names) choose what the model sees. A trusted project can have its own `.codex/config.toml`. Reference: [Codex MCP documentation](https://learn.chatgpt.com/docs/extend/mcp).

ChatGPT on the web only connects to remote servers over HTTP: see [mcp-remote.md](mcp-remote.md). In the local mode your Tempo and Jira tokens stay on your computer.

### Google Antigravity

Add the server to `~/.gemini/config/mcp_config.json` (all projects) or to `.agents/mcp_config.json` in a workspace:

```json
{
  "mcpServers": {
    "tempo": { "command": "/full/path/to/tempo", "args": ["mcp"] }
  }
}
```

The location has changed between versions (older ones used `~/.gemini/antigravity/mcp_config.json`). To be sure you edit the right file, open it from the application's MCP servers page (*View raw config*). Then refresh the server list there. `disabledTools` (a list of tool names) hides tools from the agent. Reference: [Antigravity MCP documentation](https://antigravity.google/docs/mcp/).

### Gemini CLI

```bash
gemini mcp add -s user tempo tempo mcp
gemini mcp list
```

This writes `~/.gemini/settings.json`. Gemini CLI does not start MCP servers in folders you have not marked as trusted: the server then shows as *Disabled*. Do not use `--trust`: it skips every confirmation.

### Cursor, VS Code and others

- **Cursor:** `~/.cursor/mcp.json` (or `.cursor/mcp.json` in a project), with the same `mcpServers` block as Claude Desktop.
- **VS Code:** `.vscode/mcp.json`; the top-level key is `servers`:

  ```json
  {
    "servers": {
      "tempo": { "type": "stdio", "command": "tempo", "args": ["mcp"] }
    }
  }
  ```
- **Anything else:** a stdio server, with command `tempo` and argument `mcp`.

## Tools

| Tool | Command | Access | What it does |
|---|---|---|---|
| `tempo_auth_status` | `auth status` | read | Show the configured credentials (never prints secrets). |
| `tempo_summary` | `summary` | read | Show how much you logged, and what is still missing, in a period. |
| `tempo_worklogs_list` | `worklogs list` | read | List worklogs in a period (default: your worklogs this week). |
| `tempo_worklogs_get` | `worklogs get` | read | Show one worklog by its Tempo id. |
| `tempo_log` | `log` | **write** | Log DURATION on ISSUE |
| `tempo_log_batch` | `log-batch` | **write** | Log many worklogs from a JSON or CSV file (or '-' for stdin). |
| `tempo_worklogs_update` | `worklogs update` | **write** (changes or deletes) | Change fields of a worklog; everything not given is kept. |
| `tempo_worklogs_delete` | `worklogs delete` | **write** (changes or deletes) | Delete a worklog. |
| `tempo_issues_list` | `issues list` | read | Find issues: your assigned ones, recently logged ones, or any JQL. |
| `tempo_issues_get` | `issues get` | read | Show an issue (key or id). |
| `tempo_attributes_list` | `attributes list` | read | List work attributes and their allowed values (use them with `tempo log -a KEY=VALUE`). |
| `tempo_accounts_list` | `accounts list` | read | List Tempo accounts (for the account work attribute, if your instance uses one). |
| `tempo_approvals_periods` | `approvals periods` | read | List approval periods overlapping a date range (default: this month). |
| `tempo_approvals_status` | `approvals status` | read | Show your timesheet approval status for the period containing DATE. |
| `tempo_approvals_reviewers` | `approvals reviewers` | read | List who can review your timesheet. |
| `tempo_approvals_submit` | `approvals submit` | **write** | Submit your timesheet for approval. |

Tool parameters are the options of the command without dashes: `--dry-run` is `dry_run`. Every tool also accepts `fields`, a comma-separated list of the output fields to keep. `tempo mcp --list-tools` prints the complete schemas.

Left out on purpose:

| Command | Why |
|---|---|
| `api` | escape hatch: any REST method, and it can read local files |
| `auth login` | interactive, for the user only |
| `auth logout` | for the user only |
| `config init` | writes the local configuration |
| `config show` | local setup |

`tempo_log_batch` takes the worklogs as a list (`entries`) instead of a file.

## How it works

```
client (Claude, Codex, ...)  ──stdio, JSON-RPC──▶  tempo mcp  ──child process──▶  tempo --format json <command>
```

- The tool list is generated from the commands themselves, so names, types, defaults and help always match the CLI. Which commands become tools is an explicit list in [`mcp_tools.py`](../src/tempo_cli/mcp_tools.py).
- Each call runs the real CLI in a child process and returns its JSON. Configuration, policy, validation and stored login are the ones you already use in the terminal.
- A failed call is returned as a tool error with the usual JSON object (`exitCode`, `reason`, `message`, `hint`).
- Calls may arrive in parallel. Writes run one at a time, so duplicate and limit checks see the previous write.
- The server also gives the client short instructions, with the same rules as the skill.

| Option | Meaning |
|---|---|
| `--read-only` | Expose only the reading tools, and block writes |
| `--timeout SECONDS` | Stop a call after this long (default 120) |
| `--list-tools` | Print the tools as JSON and exit |
| `--http`, `--host`, `--port` | Serve over HTTP: see [mcp-remote.md](mcp-remote.md) |

## Safety

- **Writes need two things.** A tool that changes data does nothing until it is called with `yes=true`; `dry_run=true` returns the exact request without sending it. The model sets `yes` itself, so **keep your client asking you before it runs these tools**: that is where you, and not the model, approve.
- **`--read-only`** removes every writing tool and also sets `TEMPO_READ_ONLY=1` for the commands. Use it whenever you only need to ask questions: `tempo mcp --read-only`.
- **The policy still applies:** duplicates, daily and single-worklog limits, future dates, other authors and the project allowlist (see the [README](../README.md#safety-rails)). The model cannot change it: it is read from your config file and environment.
- **No local files.** No tool parameter takes a path, so a model without a shell cannot use this server to read or write your files.
- **Options cannot be smuggled in.** Values are passed as `--flag=value` or after `--`, without a shell.
- **Secrets stay out of the conversation.** Signing in is not a tool, and no tool returns tokens or cookies.
- **What the model reads goes to its provider.** Tool results become part of the conversation, as with any MCP server.

## Troubleshooting

| Problem | What to do |
|---|---|
| The client says the server failed to start, or "command not found" | Use the full path of `tempo` (see [Install](#install)). Run `tempo mcp --list-tools` in a terminal to see the error. |
| `missingDependency` | The `mcp` extra is missing: run the install command above again with `--force`. |
| It works in the terminal, but not in the client | Clients pass only a few environment variables to servers. Set yours (`TEMPO_API_TOKEN`, proxies, `REQUESTS_CA_BUNDLE`) in the `env` block of the server entry, or put them in the config file. |
| `exitCode: 2` | You are not signed in: run `tempo auth login` in a terminal. No restart is needed. |
| Calls time out | Raise `--timeout`, and the client's own limit (`tool_timeout_sec` in Codex). |
| `tempo mcp` in a terminal seems to hang | It is waiting for a client. Press Ctrl-C. |
