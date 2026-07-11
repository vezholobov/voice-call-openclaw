# ============================================================
# Asterisk 20 + app_audiosocket (SIP provider voice stack)
# ============================================================
# Базовый слой: Debian 12 bookworm
# Размер итогового образа: ~350MB
# ============================================================

FROM debian:bookworm-slim

ARG ASTERISK_VERSION=20.10.0

ENV DEBIAN_FRONTEND=noninteractive

# --- 1. Системные пакеты для сборки и работы ---
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        curl \
        file \
        git \
        gnupg \
        libasound2 \
        libcurl4-openssl-dev \
        libedit-dev \
        libgsm1-dev \
        libical-dev \
        libjansson-dev \
        libldap2-dev \
        libncurses5-dev \
        libnewt-dev \
        libopus-dev \
        libpopt-dev \
        libsasl2-dev \
        libspandsp-dev \
        libsqlite3-dev \
        libssl-dev \
        libvorbis-dev \
        libxml2-dev \
        procps \
        sngrep \
        sox \
        unixodbc-dev \
        uuid-dev \
        wget \
    && rm -rf /var/lib/apt/lists/*

# --- 2. Источник Asterisk ---
WORKDIR /usr/src

RUN curl -fsSL "https://downloads.asterisk.org/pub/telephony/asterisk/releases/asterisk-${ASTERISK_VERSION}.tar.gz" -o asterisk.tar.gz \
    && tar -xzf asterisk.tar.gz \
    && rm asterisk.tar.gz \
    && cd asterisk-${ASTERISK_VERSION} \
    && ./contrib/scripts/install_prereq install 2>&1 | tail -5 \
    && ./configure --prefix=/usr --sysconfdir=/etc/asterisk --localstatedir=/var \
        --with-pjproject-bundled --with-jansson-bundled \
    && make -j$(nproc) menuselect.makeopts \
    && make -j$(nproc) \
    && make install \
    && make install-headers \
    && make samples \
    && ldconfig \
    && cd .. && rm -rf asterisk-${ASTERISK_VERSION}

# --- 3. app_audiosocket — УЖЕ вкомпилен в asterisk 20+ (apps/app_audiosocket.c) ---
# Просто копируем в /usr/lib/asterisk/modules и проверяем что на месте
RUN ls /usr/lib/asterisk/modules/app_audiosocket.so \
    && ls /etc/asterisk/ | grep -i audiosocket || echo "no config, will use defaults"

# --- 4. Пользователь asterisk и runtime dirs ---
RUN groupadd -r asterisk && useradd -r -g asterisk -d /var/lib/asterisk -s /usr/sbin/nologin asterisk \
    && mkdir -p /var/lib/asterisk/{sounds,phoneprov,documentation/thirdparty,static-http,agi-bin,keys} \
    && mkdir -p /etc/asterisk /var/log/asterisk /var/spool/asterisk /var/run/asterisk \
    && chown -R asterisk:asterisk /var/lib/asterisk /etc/asterisk /var/log/asterisk /var/spool/asterisk /var/run/asterisk \
    && chmod 750 /etc/asterisk /var/lib/asterisk /var/log/asterisk /var/spool/asterisk

# --- 5. entrypoint: запуск asterisk в foreground ---
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

WORKDIR /etc/asterisk

EXPOSE 5060/udp 5061/tcp 5061/udp 8088/tcp 8089/tcp 5038/tcp
EXPOSE 10000-20000/udp

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD asterisk -rx "core show version" || exit 1

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["/usr/sbin/asterisk", "-f", "-vvv"]