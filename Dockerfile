FROM alpine:3.23 AS build
RUN apk add --no-cache build-base autoconf automake libtool git pkgconf linux-headers xxd \
    avahi-dev dbus-dev ffmpeg-dev glib-dev libconfig-dev libgcrypt-dev libplist-dev libplist-util \
    libsodium-dev openssl-dev popt-dev util-linux-dev
# Pinned to commits: nqptp 1.2.9 and shairport-sync 5.9
RUN git init -q /nqptp && cd /nqptp \
    && git fetch -q --depth 1 https://github.com/mikebrady/nqptp ab8fb67483411640fd7f1e193889482f2421c37c \
    && git checkout -q FETCH_HEAD && autoreconf -i && ./configure && make -j"$(nproc)"
COPY patches /patches
RUN git init -q /shairport-sync && cd /shairport-sync \
    && git fetch -q --depth 1 https://github.com/mikebrady/shairport-sync 43e54632377e80e9486aa09a9cadcc057bf50c3e \
    && git checkout -q FETCH_HEAD && git apply /patches/*.patch && autoreconf -i \
    && ./configure --sysconfdir=/etc --with-airplay-2 --with-ssl=openssl --with-avahi --with-blockaudio --without-mrp-relay \
    && make -j"$(nproc)"

FROM alpine:3.23
RUN apk add --no-cache avahi dbus ffmpeg-libavcodec ffmpeg-libavformat ffmpeg-libavutil \
    ffmpeg-libswresample glib libconfig libgcrypt libplist libsodium libcrypto3 libuuid popt \
    python3 tini tzdata \
    && rm -f /etc/avahi/services/*.service && mkdir -p /run/dbus
COPY --from=build /nqptp/nqptp /shairport-sync/shairport-sync /usr/local/bin/
COPY probe /app
ARG VERSION=dev
ENV VERSION=$VERSION PORT=8091 AIRPLAY_PORT=7000 NAME="Maison (test)" DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8091
ENTRYPOINT ["tini", "--", "python3", "/app/app.py"]
