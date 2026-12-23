# Plexamp without a screen, whose sound goes to the airplay-router container instead of a sound card.
# Plexamp itself isn't in the image: it is Plex's, and downloaded from them at the first start.
FROM node:20-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends bzip2 ca-certificates libasound2 libasound2-plugins python3 tini \
    && rm -rf /var/lib/apt/lists/*
COPY asound.conf /etc/asound.conf
COPY run.py /app/run.py
ENV HOME=/data PYTHONUNBUFFERED=1 PLEXAMP_PLAYER_NAME="Maison"
VOLUME /data
EXPOSE 32500
ENTRYPOINT ["tini", "--", "python3", "/app/run.py"]
