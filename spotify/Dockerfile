# Spotify Soloist, Spotify's own player without a screen, whose sound goes to the airplay-router container instead
# of a sound card. Soloist itself isn't in the image: it is downloaded from Spotify at the first start.
FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl pulseaudio python3 python3-websocket tini \
    && rm -rf /var/lib/apt/lists/*
COPY run.py index.html /app/
ENV HOME=/data PYTHONUNBUFFERED=1 PLAYER_NAME="Maison" PORT=8091
LABEL net.unraid.docker.icon="https://raw.githubusercontent.com/gregbny/airplay-router/dev/unraid/icons/airplay-router-spotify.png"
VOLUME /data
EXPOSE 8091
ENTRYPOINT ["tini", "--", "python3", "/app/run.py"]
