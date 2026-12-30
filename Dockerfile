FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1
ENV LANG=en_US.UTF-8
ENV LC_ALL=en_US.UTF-8

# IDSM runtime & container volume paths
ENV IDSM_DOCKER=true
ENV IDSM_CONFIG_DIR=/config
ENV IDSM_SERVER_DIR=/server
ENV IDSM_SAVES_DIR=/saves
ENV IDSM_HOST=0.0.0.0
ENV IDSM_PORT=8080
ENV STEAMCMD_PATH=/opt/steamcmd/steamcmd.sh

# Wine & SteamCMD home configuration for Icarus Dedicated Server (Windows binary)
# Keep WINEPREFIX on fast local container storage (/tmp/wineprefix) to avoid Unraid FUSE/shfs corruption
ENV HOME=/config
ENV WINEARCH=win64
ENV WINEPREFIX=/tmp/wineprefix
ENV WINEDEBUG=-all
ENV WINEDLLOVERRIDES="mscoree,mshtml="
ENV DISPLAY=:99

# Unraid default user/group (nobody:users)
ENV PUID=99
ENV PGID=100

# 1. Install system dependencies, Wine (64+32), 32-bit SteamCMD libs, Python 3, Tini, Gosu, and Tailscale
RUN dpkg --add-architecture i386 && \
    apt-get update && \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        wget \
        gnupg \
        locales \
        gosu \
        tini \
        procps \
        iptables \
        iproute2 \
        xvfb \
        python3 \
        python3-venv \
        python3-pip \
        lib32gcc-s1 \
        lib32stdc++6 \
        wine \
        wine64 \
        wine32 \
        winbind \
    && sed -i '/en_US.UTF-8/s/^# //g' /etc/locale.gen && locale-gen \
    # Install official SteamCMD cleanly without relying on apt non-free repos
    && mkdir -p /opt/steamcmd \
    && curl -fsSL https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz | tar -xz -C /opt/steamcmd \
    && chmod +x /opt/steamcmd/steamcmd.sh \
    # Install Tailscale
    && curl -fsSL https://tailscale.com/install.sh | sh \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Create default Unraid user (99:100), pre-bootstrap SteamCMD, and pre-build a clean 64-bit Wine prefix template
# AS UID 99:100 (so drive_c/users/idsm/AppData/{Local,LocalLow,Roaming} and kernel32.dll exist), verify execution, and clean /tmp
RUN set -e && \
    (getent group 100 >/dev/null || groupadd -g 100 users) && \
    (getent passwd 99 >/dev/null || useradd -u 99 -g 100 -M -d /config -s /bin/bash idsm) && \
    mkdir -p /opt/wineprefix-template /tmp/build-xdg /tmp/steam-build && \
    chmod 700 /tmp/build-xdg && \
    chown -R 99:100 /opt/wineprefix-template /tmp/build-xdg /tmp/steam-build /opt/steamcmd && \
    (HOME=/tmp/steam-build gosu 99:100 /opt/steamcmd/steamcmd.sh +quit || true) && \
    test -f /opt/steamcmd/linux32/steamcmd && \
    DISPLAY= HOME=/tmp XDG_RUNTIME_DIR=/tmp/build-xdg WINEARCH=win64 WINEPREFIX=/opt/wineprefix-template \
    WINEDEBUG=-all WINEDLLOVERRIDES="mscoree,mshtml=" \
    gosu 99:100 sh -c 'wineboot --init && wineserver -w' && \
    test -f /opt/wineprefix-template/drive_c/windows/system32/kernel32.dll && \
    test -d /opt/wineprefix-template/drive_c/users/idsm/AppData/LocalLow && \
    DISPLAY= HOME=/tmp XDG_RUNTIME_DIR=/tmp/build-xdg WINEARCH=win64 WINEPREFIX=/opt/wineprefix-template \
    WINEDEBUG=-all WINEDLLOVERRIDES="mscoree,mshtml=" \
    gosu 99:100 sh -c 'wine cmd /c "echo WINE_UID99_OK" && wineserver -w' > /tmp/wine_check.out && \
    grep -q "WINE_UID99_OK" /tmp/wine_check.out && \
    rm -rf /tmp/build-xdg /tmp/steam-build /tmp/wine_check.out /tmp/wine-* /tmp/.wine-*

# 2. Install Python dependencies into an isolated venv (avoids Debian PEP 668 conflicts)
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN python3 -m venv /opt/venv && \
    /opt/venv/bin/pip install --no-cache-dir --upgrade pip && \
    /opt/venv/bin/pip install --no-cache-dir -r /app/requirements.txt

# 3. Copy unified IDSM application files
COPY manager_engine.py /app/manager_engine.py
COPY app.py /app/app.py
COPY start.sh /app/start.sh

# Strip Windows CRLF line endings from start.sh and mark executable
RUN sed -i 's/\r$//' /app/start.sh && chmod +x /app/start.sh

LABEL org.opencontainers.image.title="Icarus Dedicated Server Manager (IDSM)" \
      net.unraid.docker.webui="http://[IP]:[PORT:8080]"

VOLUME ["/config", "/server", "/saves"]

# 8080/tcp = IDSM NiceGUI Dashboard, 17778-17787/udp & 27016-27025/udp = 10-slot Icarus Game/Query Port Ranges
EXPOSE 8080/tcp 17778-17787/udp 27016-27025/udp

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/app/start.sh"]
