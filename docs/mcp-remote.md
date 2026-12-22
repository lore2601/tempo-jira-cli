# Remote MCP server

`tempo mcp --http` serves the same tools as [MCP mode](mcp.md) over HTTP, so the CLI can run on a server and be used from clients that cannot start a local program: claude.ai, ChatGPT, a phone, another computer. It is built on [FastMCP](https://gofastmcp.com/).

If your client runs on your own computer, you do not need this: [the local mode](mcp.md) is simpler and safer.

- [Read this first](#read-this-first)
- [Try it on your computer](#try-it-on-your-computer)
- [Put it on a server](#put-it-on-a-server)
- [Whose credentials](#whose-credentials)
- [Authentication](#authentication)
- [Connect a client](#connect-a-client)
- [Reference](#reference)
- [Troubleshooting](#troubleshooting)

## Read this first

**The server never uses stored credentials.** Each person sends their own Tempo and Jira tokens with every request, from the settings of their client. This is enforced in the code, and tested: logins saved on that machine, in files or in variables, are not passed to the commands, and every call starts from an empty directory.

Also:

- Without authentication the server only listens on your computer. It refuses to start on any other address, or with a public URL.
- Start with `--read-only`, as in the examples below. Leave it out only when you want to write from remote clients too: writes still need `yes=true` and follow the same policy, but it is the client that decides whether to ask you.
- Use HTTPS. The server itself speaks plain HTTP and expects a reverse proxy, or your hosting platform, to add TLS.
- The tokens pass through the server, which does not store them. Whoever controls the machine could still intercept them: choose it accordingly.

## Try it on your computer

```bash
pipx install --force "tempo-jira-cli[remote]"
tempo mcp --http
```

This serves `http://127.0.0.1:8000/mcp`, without authentication, to programs on this computer only; callers must still send their own tokens. `http://127.0.0.1:8000/health` answers `{"status":"ok"}`.

## Put it on a server

You need a machine with Docker and a domain name that points to it. The repository has a `Dockerfile`; [Caddy](https://caddyserver.com/) gets the TLS certificate by itself.

**1. Settings.** Create `mcp.env`, readable only by you (`chmod 600 mcp.env`):

```bash
TEMPO_MCP_PUBLIC_URL=https://tempo.example.com
# the output of: openssl rand -hex 32
TEMPO_MCP_TOKEN=...
JIRA_URL=https://acme.atlassian.net
TEMPO_ALLOW_PROJECTS=PROJ,OPS
```

**2. `compose.yaml`**, next to it:

```yaml
services:
  tempo:
    build: https://github.com/lore2601/tempo-jira-cli.git
    command: ["--read-only"]
    env_file: mcp.env
    volumes: ["data:/data"]
    restart: unless-stopped
    read_only: true
    tmpfs: ["/tmp"]
    cap_drop: ["ALL"]
    security_opt: ["no-new-privileges:true"]
  caddy:
    image: caddy:2
    command: caddy reverse-proxy --from tempo.example.com --to tempo:8000
    ports: ["80:80", "443:443"]
    volumes: ["caddy:/data"]
    restart: unless-stopped
volumes:
  data:
  caddy:
```

**3. Start it** and check that strangers are kept out:

```bash
docker compose up -d --build
curl https://tempo.example.com/health                                    # {"status":"ok"}
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://tempo.example.com/mcp   # 401
```

**Without Docker:** install the `remote` extra as above, set the same variables, run `tempo mcp --http` under systemd or similar, and point your reverse proxy at `127.0.0.1:8000`.

**On a hosting platform** (Cloud Run, Fly.io, Render...): deploy the `Dockerfile`, add the arguments `--port N` if the platform expects a port other than 8000, and store the variables as secrets. A persistent disk on `/data` is needed only with OAuth. Use a single instance. Health checks must send your public name, or `localhost`, as `Host`.

**Several of these CLIs on one machine:** give each its own name (`tempo.example.com`, `other.example.com`).

## Whose credentials

Those that each caller sends, and nobody else's. Do not put tokens in `mcp.env` or run `tempo auth login` on the server: they would not be used.

| Header | Value |
|---|---|
| `X-Tempo-Token` | your Tempo API token |
| `X-Jira-Email` | the e-mail address of your Atlassian account |
| `X-Jira-Token` | your Atlassian API token |

All three are required. [setup.md](setup.md) says how to create the tokens. The server only decides the addresses: `JIRA_URL`, and `TEMPO_REGION` if you need it.

## Authentication

This decides who may use the server, not whose data they see: that depends on the tokens they send. Choose one, or set both: then either is accepted, and whoever has the token is not checked against the list.

### A token

`TEMPO_MCP_TOKEN` is a secret of at least 32 characters (`openssl rand -hex 32`) that clients send as `Authorization: Bearer ...`. It is the simplest choice for Claude Code, Codex, Antigravity, Gemini CLI, Cursor and VS Code. To revoke it, change it and run `docker compose up -d`.

### Sign in with Google or GitHub

Use this instead of a shared token when several people use the server. It lets in **only the accounts you list**; anyone else can sign in with Google or GitHub, but every call is refused.

| Variable | Value |
|---|---|
| `TEMPO_MCP_OAUTH` | `google` or `github` |
| `TEMPO_MCP_OAUTH_CLIENT_ID`, `TEMPO_MCP_OAUTH_CLIENT_SECRET` | from the OAuth application you create, see below |
| `TEMPO_MCP_ALLOWED_USERS` | who may use the server, separated by commas. Google: e-mail addresses. GitHub: user names or, better, numeric ids (`https://api.github.com/users/NAME`), which cannot pass to someone else if an account is renamed |
| `TEMPO_MCP_PUBLIC_URL` | the public address, `https://`, without a path |

- **GitHub:** *Settings → Developer settings → OAuth Apps → New OAuth App*. Authorization callback URL: `https://tempo.example.com/auth/callback`.
- **Google:** [Google Cloud console](https://console.cloud.google.com/auth/clients) → *Create client* → *Web application*. Authorized redirect URI: `https://tempo.example.com/auth/callback`.

The first time, the server shows a page that names the application asking for access. Approve it only if you have just started the connection yourself. The state of these logins is stored, encrypted, in `/data/fastmcp`. Changes to the list take effect when the container is created again (`docker compose up -d`).

## Connect a client

The address is always `https://tempo.example.com/mcp`.

### Claude Code

```bash
claude mcp add --scope user --transport http tempo https://tempo.example.com/mcp \
  --header "Authorization: Bearer $TEMPO_MCP_TOKEN" \
  --header "X-Tempo-Token: $TEMPO_API_TOKEN" \
  --header "X-Jira-Email: $JIRA_EMAIL" \
  --header "X-Jira-Token: $JIRA_API_TOKEN"
```

With OAuth, leave out the `Authorization` header, then run `/mcp` in a session and choose to authenticate.

### claude.ai and ChatGPT

Each caller must send their own tokens in HTTP headers. ChatGPT has no place for them, so it cannot use this server. claude.ai can only where its connector form offers request headers. Use one of the other clients, or [the local mode](mcp.md) with Claude Desktop.

### OpenAI Codex

In `~/.codex/config.toml`:

```toml
[mcp_servers.tempo]
url = "https://tempo.example.com/mcp"
bearer_token_env_var = "TEMPO_MCP_TOKEN"
env_http_headers = { "X-Tempo-Token" = "TEMPO_API_TOKEN", "X-Jira-Email" = "JIRA_EMAIL", "X-Jira-Token" = "JIRA_API_TOKEN" }
```

The values are names of variables, which Codex reads each time it starts: set them in your shell profile. With OAuth, leave out `bearer_token_env_var` and run `codex mcp login tempo`.

### Google Antigravity

In `~/.gemini/config/mcp_config.json` (see [mcp.md](mcp.md#google-antigravity) about the location):

```json
{
  "mcpServers": {
    "tempo": {
      "serverUrl": "https://tempo.example.com/mcp",
      "headers": {
        "Authorization": "Bearer SERVER_TOKEN",
        "X-Tempo-Token": "YOUR_TEMPO_API_TOKEN",
        "X-Jira-Email": "YOUR_JIRA_EMAIL",
        "X-Jira-Token": "YOUR_JIRA_API_TOKEN"
      }
    }
  }
}
```

### Gemini CLI, Cursor, VS Code and others

The same headers, with these differences:

- **Gemini CLI** (`~/.gemini/settings.json`): `httpUrl` instead of `serverUrl`.
- **Cursor** (`~/.cursor/mcp.json`): `url`.
- **VS Code** (`.vscode/mcp.json`): `url`, with `"type": "http"`, inside `servers` instead of `mcpServers`.
- **Anything else:** transport "streamable HTTP".

These files then contain secrets: do not commit them.

## Reference

| Option | Meaning |
|---|---|
| `--http` | Serve over HTTP |
| `--host ADDRESS` | Address to listen on (default `127.0.0.1`; `0.0.0.0` in the container) |
| `--port N` | Port (default 8000) |
| `--read-only` | Expose only the reading tools, and block writes |
| `--timeout SECONDS` | Stop a call after this long (default 120) |

Secrets are read only from environment variables, because other users of a machine can see command lines. The commands that the server runs receive neither the `TEMPO_MCP_*` variables nor any credential of the server: only the addresses, the region and the policy limits (`TEMPO_READ_ONLY`, `TEMPO_ALLOW_*`, `TEMPO_MAX_*`) and the policy in `config.toml`.

```
client ──HTTPS──▶ reverse proxy ──HTTP──▶ tempo mcp --http ──child process──▶ tempo --format json <command>
                                          (authentication)
```

- [`mcp_tools.py`](../src/tempo_cli/mcp_tools.py) (`REMOTE`) says what may pass to the commands: anything not listed is dropped.
- [`mcp_http.py`](../src/tempo_cli/mcp_http.py) adds FastMCP's HTTP transport and authentication; the way tools run is that of [the local mode](mcp.md#how-it-works).
- Sessions are stateless: clients do not need to reconnect after a restart.
- With a public URL set, requests for other host names, or from other web origins, are refused.
- At most eight commands run at the same time.

## Troubleshooting

| Problem | What to do |
|---|---|
| `unsafeOrInvalidSetup` at start | The message says which variable is missing or wrong. |
| `missingDependency` | Install the `remote` extra, not only `mcp`. |
| `401` | The token is wrong, or the account that signed in is not in `TEMPO_MCP_ALLOWED_USERS`. |
| `421 Misdirected Request` | The `Host` header is not the one of `TEMPO_MCP_PUBLIC_URL`. Fix the variable, or make the proxy pass the original host. |
| `redirect_uri` error from Google or GitHub | The callback in their settings must be exactly your public URL followed by `/auth/callback`. |
| `credentialsRequired` | A header is missing: see [Whose credentials](#whose-credentials). |
| `exitCode: 2` | Tempo or Jira rejected your token, or `JIRA_URL` is not set on the server. |
| Long calls are cut off | Raise the read timeout of the proxy, and `--timeout`. |
