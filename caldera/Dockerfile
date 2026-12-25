# Caldera Music without a screen, a player for Plex, whose sound goes to the airplay-router container instead of
# a sound card. Caldera itself isn't in the image: it is downloaded from its author at the first start.
FROM debian:bookworm-slim AS port
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev
COPY port.c /
RUN gcc -O2 -Wall -Werror -shared -fPIC -o /port.so /port.c -ldl

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl libasound2 python3 tini \
    && rm -rf /var/lib/apt/lists/*
COPY asound.conf /etc/asound.conf
COPY run.py front.py /app/
COPY --from=port /port.so /app/port.so
ENV HOME=/data PYTHONUNBUFFERED=1 PLAYER_NAME="Maison"
LABEL net.unraid.docker.icon="https://raw.githubusercontent.com/gregbny/airplay-router/dev/unraid/icons/airplay-router-caldera.png"
VOLUME /data
EXPOSE 32500 32501
ENTRYPOINT ["tini", "--", "python3", "/app/run.py"]
