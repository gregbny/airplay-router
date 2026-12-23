FROM alpine:3.23 AS build
RUN apk add --no-cache build-base autoconf automake libtool git pkgconf linux-headers xxd \
    avahi-dev dbus-dev ffmpeg-dev glib-dev libconfig-dev libgcrypt-dev libplist-dev libplist-util \
    libsodium-dev openssl-dev popt-dev util-linux-dev
# Pinned to commits: nqptp 1.2.9 and shairport-sync 5.9
RUN git init -q /nqptp && cd /nqptp \
    && git fetch -q --depth 1 https://github.com/mikebrady/nqptp ab8fb67483411640fd7f1e193889482f2421c37c \
    && git checkout -q FETCH_HEAD && autoreconf -i && ./configure && make -j"$(nproc)"
COPY patches/shairport-sync-5.9-probe.patch /patches/
RUN git init -q /shairport-sync && cd /shairport-sync \
    && git fetch -q --depth 1 https://github.com/mikebrady/shairport-sync 43e54632377e80e9486aa09a9cadcc057bf50c3e \
    && git checkout -q FETCH_HEAD && git apply /patches/shairport-sync-*.patch && autoreconf -i \
    && ./configure --sysconfdir=/etc --with-airplay-2 --with-ssl=openssl --with-avahi --with-blockaudio --without-mrp-relay \
    && make -j"$(nproc)"

FROM alpine:3.23 AS owntone
RUN apk add --no-cache autoconf automake avahi-dev bison confuse-dev curl-dev ffmpeg-dev flex \
    g++ gawk gettext-dev git gperf json-c-dev libevent-dev libgcrypt-dev libplist-dev libsodium-dev \
    libtool libunistring-dev libxml2-dev linux-headers make protobuf-c-dev sqlite-dev zlib-dev
COPY patches/owntone-29.4-timed.patch /patches/
# Pinned to a commit: OwnTone 29.4
RUN git init -q /owntone && cd /owntone \
    && git fetch -q --depth 1 https://github.com/owntone/owntone-server 9ff14f74ca06455b277978fcc412fdb1c282a6b4 \
    && git checkout -q FETCH_HEAD && git apply /patches/owntone-29.4-timed.patch \
    && autoreconf -fi -I /usr/share/gettext/m4 \
    && ./configure --prefix=/usr --sysconfdir=/etc --localstatedir=/var --enable-silent-rules \
       --disable-webinterface --disable-spotify --disable-lastfm --disable-mpd --without-libwebsockets \
       --without-alsa --without-pulseaudio --without-pipewire --disable-install_systemd --disable-install_user --disable-install_conf_file \
    && make -j"$(nproc)" && make DESTDIR=/out install && rm -rf /out/etc /out/var /out/usr/share \
    && mkdir -p /out/usr/share/owntone/htdocs  # OwnTone doesn't start without it

FROM alpine:3.23 AS spotify
RUN apk add --no-cache alsa-lib-dev flac-dev git go libogg-dev libvorbis-dev mpg123-dev musl-dev gcc pax-utils
# Pinned to a commit: go-librespot 0.10.8
RUN git init -q /go-librespot && cd /go-librespot \
    && git fetch -q --depth 1 https://github.com/devgianlu/go-librespot e03bec6f0ee6308ddfdcc870da9f743bdea1fe99 \
    && git checkout -q FETCH_HEAD && CGO_ENABLED=1 go build -trimpath -ldflags "-s -w" -o /out/usr/local/bin/go-librespot ./cmd/daemon \
    && scanelf --needed --nobanner --format '%n#p' /out/usr/local/bin/go-librespot | tr ',' '\n' | sort -u | sed 's/^/so:/' > /libraries

FROM alpine:3.23
RUN apk add --no-cache avahi dbus ffmpeg-libavcodec ffmpeg-libavformat ffmpeg-libavutil \
    ffmpeg-libswresample glib libconfig libgcrypt libplist libsodium libcrypto3 libuuid popt \
    ffmpeg py3-numpy python3 tini tzdata \
    confuse ffmpeg-libavfilter ffmpeg-libswscale json-c libcurl libevent libunistring libxml2 \
    protobuf-c sqlite-libs zlib \
    && rm -f /etc/avahi/services/*.service && mkdir -p /run/dbus
COPY --from=build /nqptp/nqptp /shairport-sync/shairport-sync /usr/local/bin/
COPY --from=owntone /out/ /
COPY --from=spotify /out/ /
COPY --from=spotify /libraries /tmp/libraries
RUN apk add --no-cache $(grep -v musl /tmp/libraries) && rm /tmp/libraries
COPY probe /app
ARG VERSION=dev
ENV VERSION=$VERSION PORT=8091 AIRPLAY_PORT=7000 NAME="Maison (test)" DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8091
ENTRYPOINT ["tini", "--", "python3", "/app/app.py"]
