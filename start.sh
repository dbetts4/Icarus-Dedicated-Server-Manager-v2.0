#!/bin/bash
set -e

echo "=========================================="
echo "  IDSM — Icarus Dedicated Server Manager  "
echo "=========================================="

PUID="${PUID:-99}"
PGID="${PGID:-100}"
TS_STATE_DIR="${TAILSCALE_STATE_DIR:-/config/tailscale}"
export HOME=/config
export WINEARCH="${WINEARCH:-win64}"
export WINEPREFIX="${WINEPREFIX:-/tmp/wineprefix}"
export WINEDEBUG="${WINEDEBUG:--all}"
export WINEDLLOVERRIDES="${WINEDLLOVERRIDES:-mscoree,mshtml=}"
export DISPLAY="${DISPLAY:-:99}"
export XDG_RUNTIME_DIR="/tmp/xdg-runtime-${PUID}"

# 1. Ensure persistent volume directories and clean Wine runtime directory exist
chmod 1777 /tmp 2>/dev/null || true
rm -rf /tmp/wine-* /tmp/.wine-*
mkdir -p /config /server /saves "$TS_STATE_DIR" /var/run/tailscale "$XDG_RUNTIME_DIR"
chmod 755 /var/run/tailscale
chmod 700 "$XDG_RUNTIME_DIR"

# 2. Start virtual X display for headless Wine stability
if ! pgrep -x Xvfb >/dev/null 2>&1; then
    rm -f /tmp/.X99-lock
    Xvfb :99 -screen 0 1024x768x16 -nolisten tcp >/dev/null 2>&1 &
fi

# 3. Start Tailscale if an auth key is supplied OR persistent state already exists
if [ -n "$TAILSCALE_AUTH_KEY" ] || [ -f "$TS_STATE_DIR/tailscaled.state" ]; then
    echo "[*] Starting Tailscale daemon..."

    TS_ARGS=(--statedir="$TS_STATE_DIR" --socket=/var/run/tailscale/tailscaled.sock)
    # Use kernel TUN device when available (best for UDP game traffic), else userspace fallback
    if [ ! -c /dev/net/tun ]; then
        echo "[*] /dev/net/tun not found; falling back to userspace-networking mode."
        TS_ARGS+=(--tun=userspace-networking --socks5-server=localhost:1055)
    fi

    tailscaled "${TS_ARGS[@]}" >"$TS_STATE_DIR/tailscaled.log" 2>&1 &

    for _ in $(seq 1 20); do
        if [ -S /var/run/tailscale/tailscaled.sock ]; then
            break
        fi
        sleep 0.5
    done

    UP_ARGS=(--reset --hostname="${TAILSCALE_HOSTNAME:-icarus-manager}")
    if [ -n "$TAILSCALE_LOGIN_SERVER" ]; then
        UP_ARGS+=(--login-server="$TAILSCALE_LOGIN_SERVER")
    fi
    if [ -n "$TAILSCALE_AUTH_KEY" ]; then
        UP_ARGS+=(--authkey="$TAILSCALE_AUTH_KEY")
    fi
    if [ "${TAILSCALE_USE_SSH:-true}" = "true" ]; then
        UP_ARGS+=(--ssh)
    fi
    if [ "${TAILSCALE_ACCEPT_ROUTES:-true}" = "true" ]; then
        UP_ARGS+=(--accept-routes)
    fi
    if [ -n "$TAILSCALE_ADVERTISE_ROUTES" ]; then
        UP_ARGS+=(--advertise-routes="$TAILSCALE_ADVERTISE_ROUTES")
    fi

    echo "[*] Bringing up Tailscale interface..."
    if timeout 25 tailscale up --timeout=20s "${UP_ARGS[@]}"; then
        TS_IP=$(tailscale ip -4 2>/dev/null || true)
        echo "[+] Tailscale connected! Tailnet IP: ${TS_IP:-pending}"
    else
        echo "[!] Tailscale up timed out or returned non-zero; continuing IDSM startup."
    fi
fi

# 4. Configure user/group mapping for Unraid / Linux (PUID/PGID) without breaking root-owned Tailscale state
if [ "$PUID" != "0" ]; then
    if ! getent group "$PGID" >/dev/null 2>&1; then
        groupadd -g "$PGID" "idsm_${PGID}" 2>/dev/null || true
    fi
    if ! getent passwd "$PUID" >/dev/null 2>&1; then
        useradd -u "$PUID" -g "$PGID" -M -d /config -s /bin/bash "idsm_${PUID}" 2>/dev/null || true
    fi
    chown "$PUID:$PGID" /config /server /saves 2>/dev/null || true
    chown "$PUID:$PGID" /config/app_configs.json /config/host_configs.json 2>/dev/null || true
    chown -R "$PUID:$PGID" /opt/steamcmd 2>/dev/null || true
    # Only chown data subdirs if top-level owner differs (fast on 10.5 GB Unraid shares!)
    for d in /config/Backups /config/Host_Configs /config/Steam /server/Server_Master /server/Server_Instances /saves; do
        if [ -d "$d" ] && [ "$(stat -c %u "$d" 2>/dev/null)" != "$PUID" ]; then
            chown -R "$PUID:$PGID" "$d" 2>/dev/null || true
        fi
    done
fi

# Warn if host vm.max_map_count is low for Unreal Engine under Wine
if [ -r /proc/sys/vm/max_map_count ]; then
    MAP_COUNT=$(cat /proc/sys/vm/max_map_count 2>/dev/null || echo 0)
    if [ "$MAP_COUNT" -gt 0 ] && [ "$MAP_COUNT" -lt 262144 ]; then
        echo "[!] Warning: host vm.max_map_count is $MAP_COUNT (< 262144). If Icarus crashes under Wine, run on the host: sysctl -w vm.max_map_count=262144"
    fi
fi

# 5. Prepare a clean, verified 64-bit Wine prefix on local container storage (avoids Unraid FUSE/shfs corruption)
if [ ! -f "$WINEPREFIX/drive_c/windows/system32/kernel32.dll" ]; then
    echo "[*] Preparing 64-bit Wine prefix at $WINEPREFIX..."
    rm -rf "$WINEPREFIX"
    if [ -d "/opt/wineprefix-template" ]; then
        cp -a /opt/wineprefix-template "$WINEPREFIX"
    else
        mkdir -p "$WINEPREFIX"
        timeout 60 sh -c 'wineboot --init && wineserver -w' 2>&1 || true
    fi
fi
if [ "$PUID" != "0" ]; then
    chown -R "$PUID:$PGID" "$WINEPREFIX" "$XDG_RUNTIME_DIR" 2>/dev/null || true
    chmod 700 "$XDG_RUNTIME_DIR" 2>/dev/null || true
    RUN_USER=$(id -un "$PUID" 2>/dev/null || echo "idsm")
    if [ ! -d "$WINEPREFIX/drive_c/users/$RUN_USER/AppData/LocalLow" ]; then
        echo "[*] Updating Wine user profile for $RUN_USER (UID $PUID)..."
        DISPLAY= timeout 30 gosu "$PUID:$PGID" sh -c 'wineboot -u && wineserver -w' 2>&1 || true
    fi
    DISPLAY= timeout 15 gosu "$PUID:$PGID" sh -c 'wine cmd /c "echo [+] Wine 64-bit runtime verified (UID '"$PUID"')" && wineserver -w' 2>&1 || echo "[!] Warning: Wine self-test did not complete cleanly"
else
    chmod 700 "$XDG_RUNTIME_DIR" 2>/dev/null || true
    if [ ! -d "$WINEPREFIX/drive_c/users/root/AppData/LocalLow" ]; then
        DISPLAY= timeout 30 sh -c 'wineboot -u && wineserver -w' 2>&1 || true
    fi
    DISPLAY= timeout 15 sh -c 'wine cmd /c "echo [+] Wine 64-bit runtime verified (UID 0)" && wineserver -w' 2>&1 || echo "[!] Warning: Wine self-test did not complete cleanly"
fi

# 6. Launch unified NiceGUI IDSM dashboard (exec preserves SIGTERM for graceful server shutdown)
echo "[*] Starting IDSM Web Dashboard on port ${IDSM_PORT:-8080}..."
if [ "$PUID" != "0" ]; then
    exec gosu "$PUID:$PGID" /opt/venv/bin/python /app/app.py --web
else
    exec /opt/venv/bin/python /app/app.py --web
fi
