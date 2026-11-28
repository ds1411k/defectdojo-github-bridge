FROM python:3.12-slim

WORKDIR /app

# Install Python dependencies first (better layer caching)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the bridge source
COPY . .

# Non-root user + a persistent /data dir for the last-sync state file
# (the mapping store itself lives in Postgres, not here).
RUN groupadd -r bridge \
    && useradd -r -g bridge bridge \
    && mkdir -p /data \
    && chown -R bridge:bridge /data /app
USER bridge

# The two-way-sync timestamp file lives on the mounted volume so it persists.
ENV LAST_SYNC_STATE_PATH=/data/last_sync_state.json

# One-shot run: do a sync and exit. Scheduling happens outside the container.
CMD ["python", "orchestrator.py"]
