# Remote MCP server: see docs/mcp-remote.md
FROM python:3.13-slim AS build
RUN pip install --no-cache-dir "uv>=0.9,<1"
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON=/usr/local/bin/python UV_LINK_MODE=copy
RUN uv sync --locked --no-dev --no-editable --extra remote --no-cache

FROM python:3.13-slim
RUN useradd --uid 10001 --home-dir /data --no-create-home app \
    && install -d -m 700 -o app -g app /data
COPY --from=build /opt/venv /opt/venv
# Everything that must survive a restart is under /data: configuration, logins, OAuth state.
ENV PATH=/opt/venv/bin:$PATH HOME=/data FASTMCP_HOME=/data/fastmcp PYTHONUNBUFFERED=1
USER app
WORKDIR /data
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD ["python", "-c", \
  "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"]
ENTRYPOINT ["tempo", "mcp", "--http", "--host", "0.0.0.0"]
