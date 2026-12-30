# One image per bot, all from this file; scripts/bot_images.py names the stage each needs, docs/shipping-a-bot.md has the command.

ARG STAGE=plain

FROM python:3.12-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS python

FROM python AS library
COPY slimbots/requirements-build.lock.txt /src/
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes -r /src/requirements-build.lock.txt
COPY slimbots/ /src/
RUN python -m build --wheel --no-isolation --outdir /wheel /src

FROM python AS plain
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin bot && install -d -o bot -g bot /data
COPY docker/base.lock.txt /locks/
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes -r /locks/base.lock.txt

# The bots that share bots/arrkit.
FROM plain AS arr
COPY bots/arrkit/ /app/bots/arrkit/

# Drawing: decodes pictures, finds faces, may ask a model for a sketch.
FROM plain AS pictures
COPY bot-templates-requirements.lock.txt /locks/
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes -r /locks/bot-templates-requirements.lock.txt

# Joining a call.
FROM plain AS call
COPY docker/voice.lock.txt /locks/
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes -r /locks/voice.lock.txt

# Playing something into a call.
FROM call AS film
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

FROM ${STAGE}
RUN --mount=type=bind,from=library,source=/wheel,target=/wheel \
    pip install --no-cache-dir --no-index --no-deps /wheel/*.whl
ARG BOT
WORKDIR /app/bots/${BOT}
COPY bots/${BOT}/ ./
# Importing the bot here means an image that lacks a module is never published.
RUN python -m compileall -q /app/bots && python -B -c "import bot"
ENV PYTHONUNBUFFERED=1 \
    SLIMM_DB_PATH=/data/${BOT}.db \
    SLIMM_CURSOR_DB=/data/cursor.db \
    SLIMM_HEALTH_FILE=/data/health
VOLUME ["/data"]
USER 10001:10001
# What `python -m slimbots.health` answers, without starting a second Python every minute.
HEALTHCHECK --interval=60s --timeout=10s --start-period=90s --retries=2 CMD \
    [ -z "$SLIMM_HEALTH_FILE" ] || find "$SLIMM_HEALTH_FILE" -newermt "90 seconds ago" 2>&1 | grep -qx "$SLIMM_HEALTH_FILE" \
    || { echo "not connected to the server for 90 seconds"; exit 1; }
CMD ["python", "bot.py"]
