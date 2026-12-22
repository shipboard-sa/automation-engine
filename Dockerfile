# Purpose: Container image of the rules engine with the example configuration.
# Version: v1 (2026-12-12)
# Scope: STANDALONE UTILITY - a starting point; mount your own /app/data.
# Architecture: rules engine. Starts in standby and attaches no hardware.
# Invocation: docker build -t rules-engine .   then   docker run --rm rules-engine
FROM python:3.14-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN useradd --system --no-create-home --home-dir /app engine
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY engine ./engine
COPY examples/runnable ./data
RUN mkdir -p /app/var && chown engine /app/var
USER engine
HEALTHCHECK --interval=30s --timeout=10s --start-period=150s --retries=3 CMD ["python", "-m", "engine.healthcheck"]
ENTRYPOINT ["python", "-m", "engine"]
CMD ["run", "--api", "127.0.0.1:8200"]
