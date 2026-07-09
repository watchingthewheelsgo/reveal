FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

ARG LONGBRIDGE_TERMINAL_VERSION=v0.24.0

WORKDIR /app

ENV HOST=0.0.0.0
ENV PORT=10000
ENV UV_COMPILE_BYTECODE=1
ENV UV_LINK_MODE=copy

RUN set -eux; \
    arch="$(uname -m)"; \
    case "$arch" in \
      x86_64) lb_arch="linux-amd64" ;; \
      aarch64|arm64) lb_arch="linux-arm64" ;; \
      *) echo "Unsupported Longbridge terminal architecture: $arch" >&2; exit 1 ;; \
    esac; \
    url="https://github.com/longbridge/longbridge-terminal/releases/download/${LONGBRIDGE_TERMINAL_VERSION}/longbridge-terminal-${lb_arch}.tar.gz"; \
    LB_URL="$url" python -c "import os, pathlib, shutil, tarfile, tempfile, urllib.request; tmp = tempfile.mkdtemp(); archive = os.path.join(tmp, 'longbridge.tar.gz'); urllib.request.urlretrieve(os.environ['LB_URL'], archive); tarfile.open(archive, 'r:gz').extractall(tmp); candidates = [p for p in pathlib.Path(tmp).rglob('*') if p.is_file() and p.name in {'longbridge', 'longbridge-terminal'}]; assert candidates, 'longbridge binary not found in release archive'; shutil.copy2(candidates[0], '/usr/local/bin/longbridge'); pathlib.Path('/usr/local/bin/longbridge').chmod(0o755); shutil.rmtree(tmp)"; \
    longbridge --version

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --no-dev --no-install-project

COPY server/ server/
COPY config/ config/
RUN uv sync --no-dev --frozen

VOLUME /app/data

EXPOSE 10000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD .venv/bin/python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\", \"10000\")}/health', timeout=3).read()"

CMD ["sh", "-c", "mkdir -p /app/data && exec .venv/bin/start"]
