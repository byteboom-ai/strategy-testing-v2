FROM python:3.12-slim AS base
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# docker build --target test .   -> the build fails if any test fails
FROM base AS test
RUN STRAT_DATA_DIR=/tmp/synth python scripts/make_synthetic.py && STRAT_DATA_DIR=/tmp/synth python -m pytest -q -p no:cacheprovider

# The Claude Code program, only used with [ai] provider = "claude_code" (a Claude subscription token). Its own stage, so a change of the
# bot's code does not download it again. The version is fixed here and it never updates itself inside the container.
FROM python:3.12-slim AS claude-code
ARG CLAUDE_CODE_VERSION=2.1.327
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --create-home bot
USER bot
RUN curl -fsSL https://claude.ai/install.sh | bash -s "${CLAUDE_CODE_VERSION}" && /home/bot/.local/bin/claude --version

FROM base AS app
RUN useradd --uid 1000 --create-home bot && mkdir -p /app/state_v2 && chown bot /app/state_v2
COPY --from=claude-code --chown=bot:bot /home/bot/.local /home/bot/.local
USER bot
ENV V2_HOST=0.0.0.0 V2_PORT=8766 PATH="/home/bot/.local/bin:${PATH}" DISABLE_AUTOUPDATER=1
RUN claude --version
EXPOSE 8766
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8766/healthz', timeout=8)"]
CMD ["python", "scripts/run_live.py"]
