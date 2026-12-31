# The trade monitor in an image of its own: only this folder and Python. None of the bot's code, none of its packages.
FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TRADE_MONITOR_STATE_DIR=/app/state_v2 TRADE_MONITOR_DATA_DIR=/app/monitor_data
COPY . trade_monitor
RUN useradd --uid 1000 --create-home bot && mkdir -p /app/state_v2 /app/monitor_data && chown bot /app/state_v2 /app/monitor_data
USER bot
HEALTHCHECK --interval=60s --timeout=15s --start-period=60s CMD ["python", "-m", "trade_monitor", "health"]
CMD ["python", "-m", "trade_monitor"]
