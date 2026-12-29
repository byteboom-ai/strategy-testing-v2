FROM python:3.12-slim AS base
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# docker build --target test .   -> the build fails if any test fails
FROM base AS test
RUN STRAT_DATA_DIR=/tmp/synth python scripts/make_synthetic.py && STRAT_DATA_DIR=/tmp/synth python -m pytest -q -p no:cacheprovider

FROM base AS app
RUN useradd --uid 1000 --create-home bot && mkdir -p /app/state_v2 && chown bot /app/state_v2
USER bot
ENV V2_HOST=0.0.0.0 V2_PORT=8766
EXPOSE 8766
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8766/api/state', timeout=8)"]
CMD ["python", "scripts/run_live.py"]
