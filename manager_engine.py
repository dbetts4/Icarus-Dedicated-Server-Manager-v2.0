import os
import sys
import re
import io
import json
import zipfile
import shlex
import shutil
import signal
import socket
import base64
import hashlib
import secrets
import threading
import time
import subprocess
import urllib.request
from collections import deque
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple

import psutil

IS_WINDOWS = sys.platform == "win32"
IS_DOCKER = os.path.exists("/.dockerenv") or os.environ.get("IDSM_DOCKER", "").lower() in ("1", "true", "yes")

ICARUS_APP_ID = "2089300"
DEFAULT_MAX_HISTORY = 36  # ~36 samples of live health/perf bars


def _is_link_or_junction(path: str) -> bool:
    """Return True if path is a symlink or a Windows NTFS directory junction."""
    if os.path.islink(path):
        return True
    if IS_WINDOWS and os.path.exists(path):
        try:
            st = os.lstat(path)
            # FILE_ATTRIBUTE_REPARSE_POINT = 0x400
            if getattr(st, "st_file_attributes", 0) & 0x400:
                return True
        except OSError:
            pass
    return False


def _remove_link_safe(path: str) -> None:
    """Safely unlink a symlink or Windows junction WITHOUT touching target contents."""
    if not os.path.lexists(path):
        return
    if os.path.islink(path):
        os.unlink(path)
        return
    if IS_WINDOWS and _is_link_or_junction(path):
        # os.rmdir removes a Windows directory junction without recursing into its target
        os.rmdir(path)
        return
    raise OSError(f"Refusing to unlink non-link path: {path}")


def _create_dir_link(target: str, link_path: str) -> None:
    """Create a directory junction on Windows or symlink on Linux/macOS."""
    target_abs = os.path.abspath(target)
    link_abs = os.path.abspath(link_path)
    os.makedirs(os.path.dirname(link_abs), exist_ok=True)

    if os.path.lexists(link_abs):
        if _is_link_or_junction(link_abs):
            _remove_link_safe(link_abs)
        else:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            os.rename(link_abs, f"{link_abs}_Backup_{ts}")

    if IS_WINDOWS:
        try:
            import _winapi
            _winapi.CreateJunction(target_abs, link_abs)
            return
        except Exception:
            # Clean up any partial empty directory left by a failed CreateJunction call
            if os.path.isdir(link_abs) and not os.listdir(link_abs):
                try:
                    os.rmdir(link_abs)
                except OSError:
                    pass
        res = subprocess.run(
            f'mklink /J "{link_abs}" "{target_abs}"',
            shell=True,
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode != 0:
            raise OSError(f"mklink /J failed for {link_abs} -> {target_abs}: {res.stderr.strip() or res.stdout.strip()}")
    else:
        os.symlink(target_abs, link_abs, target_is_directory=True)


def _safe_rmtree_instance(root_dir: str) -> None:
    """
    Safely delete an instance directory that contains directory junctions/symlinks
    pointing into Server_Master, Host_Configs, or Saves WITHOUT deleting anything
    inside those link targets.
    """
    if not os.path.lexists(root_dir):
        return
    if _is_link_or_junction(root_dir):
        _remove_link_safe(root_dir)
        return

    # Walk top-down and prune/remove any link or junction BEFORE recursing
    for current_root, dirs, files in os.walk(root_dir, topdown=True, followlinks=False):
        keep_dirs = []
        for d in dirs:
            full_d = os.path.join(current_root, d)
            if _is_link_or_junction(full_d):
                _remove_link_safe(full_d)
            else:
                keep_dirs.append(d)
        dirs[:] = keep_dirs

        for f in files:
            full_f = os.path.join(current_root, f)
            try:
                os.unlink(full_f)
            except OSError:
                pass

    shutil.rmtree(root_dir, ignore_errors=False)


class ServerManager:
    """
    Unified cross-platform core for Icarus Dedicated Server Manager (IDSM).
    Supports Windows Desktop and Linux/Unraid Docker with shared Server_Master
    binaries (Method B: junctions/symlinks + hardlinked Win64 runtime).
    """

    RUNTIME_KEYS = (
        "status",
        "uptime",
        "last_saved",
        "cpu",
        "cpu_num",
        "ram",
        "ram_mb",
        "players_online",
        "log_ready",
        "start_time",
        "auto_restart",
    )

    def __init__(self):
        if getattr(sys, "frozen", False):
            self.app_dir = os.path.dirname(sys.executable)
        else:
            self.app_dir = os.path.dirname(os.path.abspath(__file__))

        # Unified path resolution: honors Docker env vars when set, falls back cleanly on Desktop
        self.config_dir = os.environ.get("IDSM_CONFIG_DIR") or self.app_dir
        self.server_dir = os.environ.get("IDSM_SERVER_DIR") or self.app_dir

        self.master_dir = os.path.join(self.server_dir, "Server_Master")
        self.instances_dir = os.path.join(self.server_dir, "Server_Instances")

        self.config_file = os.path.join(self.config_dir, "host_configs.json")
        self.app_config_file = os.path.join(self.config_dir, "app_configs.json")
        self.backup_dir = os.path.join(self.config_dir, "Backups")
        self.host_configs_dir = os.path.join(self.config_dir, "Host_Configs")

        env_saves = os.environ.get("IDSM_SAVES_DIR")
        if env_saves:
            self.dedicated_saves_dir = env_saves
        elif IS_WINDOWS:
            self.dedicated_saves_dir = os.path.join(self.app_dir, "Dedicated_Server_Saves")
        else:
            self.dedicated_saves_dir = "/saves"

        self.local_steam_saves_dir = (
            os.path.expandvars(r"%LocalAppData%\Icarus\Saved\PlayerData") if IS_WINDOWS else None
        )

        self.steamcmd_path = self._resolve_steamcmd_path()
        self.wine_prefix = self._resolve_wine_prefix()

        os.makedirs(self.config_dir, exist_ok=True)
        os.makedirs(self.server_dir, exist_ok=True)
        os.makedirs(self.backup_dir, exist_ok=True)
        os.makedirs(self.host_configs_dir, exist_ok=True)
        os.makedirs(self.instances_dir, exist_ok=True)
        os.makedirs(self.dedicated_saves_dir, exist_ok=True)
        os.makedirs(self.master_dir, exist_ok=True)

        self.app_settings = self.load_app_settings()
        self.hosts: Dict[str, dict] = self.load_configs()
        self.active_processes: Dict[str, psutil.Process] = {}
        self.active_popens: Dict[str, subprocess.Popen] = {}
        self.rapid_crash_counts: Dict[str, int] = {}
        self.metrics_history: Dict[str, deque] = {}
        self.host_locks: Dict[str, threading.Lock] = {}

        self.public_ip = "Detecting..."
        self.local_ip = os.environ.get("HOST_IP") or self._get_local_ip()
        self.detected_host_ip = ""
        self._tailscale_cache: dict = {
            "available": False,
            "connected": False,
            "ip": "",
            "dns_name": "",
            "hostname": "",
            "backend_state": "Unavailable",
            "checked_at": 0.0,
        }

        self.update_lock = threading.Lock()
        self.update_log_lines: deque = deque(maxlen=400)
        self.update_status: dict = {
            "local_build": self.get_local_build_id(self.master_dir),
            "remote_build": None,
            "update_available": False,
            "is_checking": False,
            "is_updating": False,
            "waiting_for_empty": False,
            "progress": 0.0,
            "last_checked": None,
            "message": "Idle",
        }

        for name in list(self.hosts.keys()):
            self._ensure_host_defaults(name)
            self.metrics_history[name] = deque(maxlen=DEFAULT_MAX_HISTORY)
            self.host_locks[name] = threading.Lock()

        # Background initialization
        threading.Thread(target=self._fetch_public_ip, daemon=True).start()
        threading.Thread(target=self.refresh_tailscale_status, kwargs={"force": True}, daemon=True).start()

        self.recover_active_processes()
        self._stop_event = threading.Event()
        threading.Thread(target=self.auto_update_loop, daemon=True).start()

    # ------------------------------------------------------------------
    # Environment & Binary Resolution
    # ------------------------------------------------------------------

    def _resolve_steamcmd_path(self) -> str:
        env_path = os.environ.get("STEAMCMD_PATH")
        if env_path and os.path.exists(env_path):
            return env_path

        if IS_WINDOWS:
            candidates = [
                os.path.abspath(os.path.join(self.app_dir, "..", "..", "..", "steamcmd.exe")),
                os.path.join(self.app_dir, "steamcmd.exe"),
                os.path.join(self.app_dir, "steamcmd", "steamcmd.exe"),
                os.path.join("C:\\", "SteamCMD", "steamcmd.exe"),
                shutil.which("steamcmd.exe") or "",
                shutil.which("steamcmd") or "",
            ]
            for c in candidates:
                if c and os.path.exists(c):
                    return c
            return os.path.join("C:\\", "SteamCMD", "steamcmd.exe")
        else:
            candidates = [
                env_path or "",
                "/serverdata/steamcmd/steamcmd.sh",
                "/usr/games/steamcmd",
                "/opt/steamcmd/steamcmd.sh",
                shutil.which("steamcmd") or "",
            ]
            for c in candidates:
                if c and os.path.exists(c):
                    return c
            return "/usr/games/steamcmd"

    def _resolve_wine_prefix(self) -> List[str]:
        if IS_WINDOWS:
            return []
        if shutil.which("wine64"):
            return ["wine64"]
        return ["wine"]

    def _ensure_host_defaults(self, name: str) -> None:
        h = self.hosts[name]
        h.setdefault("save_file", "Unknown Save")
        h.setdefault("steam_id", "Dedicated Server Saves")
        h.setdefault("start_on_app_load", False)
        settings = h.setdefault("settings", {})
        settings.setdefault("session_name", name)
        settings.setdefault("join_password", "")
        settings.setdefault("admin_password", "admin123")
        settings.setdefault("port", 17778)
        settings.setdefault("query_port", 27016)
        settings.setdefault("max_players", 8)
        settings.setdefault("save_freq", 60)
        settings.setdefault("tick_rate", 60)
        settings.setdefault("gc_interval", 60)
        settings.setdefault("shutdown_timer", 300)
        settings.setdefault("respawn_foliage", True)
        settings.setdefault("respawn_rocks", True)
        settings.setdefault("is_public", True)
        settings.setdefault("respawn_freq", 1.0)
        settings.setdefault("allow_non_admins_launch", True)
        settings.setdefault("allow_non_admins_delete", False)
        settings.setdefault("custom_args", "")
        settings.setdefault("discord_webhook", "")

        h.update(
            {
                "status": "Offline",
                "uptime": "00:00:00",
                "last_saved": "Never",
                "cpu": "0%",
                "cpu_num": 0.0,
                "ram": "0 MB",
                "ram_mb": 0,
                "players_online": 0,
                "log_ready": False,
            }
        )

    # ------------------------------------------------------------------
    # Network & Tailscale Helpers
    # ------------------------------------------------------------------

    def _fetch_public_ip(self) -> None:
        for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=5) as response:
                    ip = response.read().decode("utf-8").strip()
                    if ip:
                        self.public_ip = ip
                        return
            except Exception:
                continue
        self.public_ip = self.local_ip

    def _get_local_ip(self) -> str:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        except Exception:
            return "127.0.0.1"
        finally:
            s.close()

    def refresh_tailscale_status(self, force: bool = False) -> dict:
        now = time.time()
        if not force and (now - self._tailscale_cache.get("checked_at", 0.0) < 15.0):
            return self._tailscale_cache

        ts_bin = shutil.which("tailscale")
        if not ts_bin:
            self._tailscale_cache.update(
                {
                    "available": False,
                    "connected": False,
                    "ip": "",
                    "dns_name": "",
                    "hostname": "",
                    "backend_state": "Not Installed",
                    "checked_at": now,
                }
            )
            return self._tailscale_cache

        try:
            res = subprocess.run(
                [ts_bin, "status", "--json"],
                capture_output=True,
                text=True,
                timeout=4,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout)
                state = data.get("BackendState", "Unknown")
                self_node = data.get("Self") or {}
                ips = self_node.get("TailscaleIPs") or []
                ipv4 = next((ip for ip in ips if "." in ip), ips[0] if ips else "")
                dns_name = (self_node.get("DNSName") or "").rstrip(".")
                hostname = self_node.get("HostName") or ""
                self._tailscale_cache.update(
                    {
                        "available": True,
                        "connected": state == "Running" and bool(ipv4),
                        "ip": ipv4,
                        "dns_name": dns_name,
                        "hostname": hostname,
                        "backend_state": state,
                        "checked_at": now,
                    }
                )
            else:
                self._tailscale_cache.update(
                    {
                        "available": True,
                        "connected": False,
                        "ip": "",
                        "dns_name": "",
                        "hostname": "",
                        "backend_state": "Disconnected",
                        "checked_at": now,
                    }
                )
        except Exception:
            self._tailscale_cache.update(
                {
                    "available": True,
                    "connected": False,
                    "ip": "",
                    "dns_name": "",
                    "hostname": "",
                    "backend_state": "Offline",
                    "checked_at": now,
                }
            )
        return self._tailscale_cache

    def get_connect_endpoints(self, name: str) -> dict:
        port = self.hosts.get(name, {}).get("settings", {}).get("port", 17778)
        ts = self.refresh_tailscale_status()
        lan_ip = os.environ.get("HOST_IP") or self.detected_host_ip or self.local_ip
        endpoints = {
            "public": f"{self.public_ip}:{port}",
            "lan": f"{lan_ip}:{port}",
            "tailscale_ip": f"{ts['ip']}:{port}" if ts.get("connected") and ts.get("ip") else "",
            "tailscale_dns": f"{ts['dns_name']}:{port}" if ts.get("connected") and ts.get("dns_name") else "",
        }
        return endpoints

    # ------------------------------------------------------------------
    # App Settings & Optional Dashboard Auth
    # ------------------------------------------------------------------

    def load_app_settings(self) -> dict:
        defaults = {
            "appearance_mode": "Dark",
            "max_backups_per_world": 20,
            "auto_update_on_startup": True,
            "auto_update_enabled": True,
            "auto_update_interval_min": 30,
            "dashboard_password_hash": "",
            "dashboard_password_salt": "",
        }
        if os.path.exists(self.app_config_file):
            try:
                with open(self.app_config_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        defaults.update(loaded)
            except Exception:
                pass
        return defaults

    def save_app_settings(self) -> None:
        with open(self.app_config_file, "w", encoding="utf-8") as f:
            json.dump(self.app_settings, f, indent=4)

    def is_dashboard_auth_enabled(self) -> bool:
        if os.environ.get("IDSM_DASHBOARD_PASSWORD"):
            return True
        return bool(self.app_settings.get("dashboard_password_hash"))

    def set_dashboard_password(self, raw_password: str) -> None:
        if not raw_password:
            self.app_settings["dashboard_password_hash"] = ""
            self.app_settings["dashboard_password_salt"] = ""
        else:
            salt = secrets.token_hex(16)
            digest = hashlib.pbkdf2_hmac("sha256", raw_password.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
            self.app_settings["dashboard_password_salt"] = salt
            self.app_settings["dashboard_password_hash"] = digest
        self.save_app_settings()

    def verify_dashboard_password(self, candidate: str) -> bool:
        env_pw = os.environ.get("IDSM_DASHBOARD_PASSWORD")
        if env_pw:
            return secrets.compare_digest(candidate or "", env_pw)
        stored_hash = self.app_settings.get("dashboard_password_hash", "")
        stored_salt = self.app_settings.get("dashboard_password_salt", "")
        if not stored_hash:
            return True
        digest = hashlib.pbkdf2_hmac(
            "sha256", (candidate or "").encode("utf-8"), stored_salt.encode("utf-8"), 100_000
        ).hex()
        return secrets.compare_digest(digest, stored_hash)

    # ------------------------------------------------------------------
    # Host Config Persistence
    # ------------------------------------------------------------------

    def load_configs(self) -> Dict[str, dict]:
        if os.path.exists(self.config_file):
            try:
                with open(self.config_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        return data
            except Exception:
                pass
        return {}

    def save_configs(self) -> None:
        serializable = {}
        for name, data in self.hosts.items():
            clean = {k: v for k, v in data.items() if k not in self.RUNTIME_KEYS}
            serializable[name] = clean
        with open(self.config_file, "w", encoding="utf-8") as f:
            json.dump(serializable, f, indent=4)

    # ------------------------------------------------------------------
    # Save File Discovery, Upload, Download & Management
    # ------------------------------------------------------------------

    def get_steam_users(self) -> List[str]:
        users = ["Dedicated Server Saves"]
        if IS_WINDOWS and self.local_steam_saves_dir and os.path.exists(self.local_steam_saves_dir):
            try:
                steam_ids = sorted(
                    d
                    for d in os.listdir(self.local_steam_saves_dir)
                    if os.path.isdir(os.path.join(self.local_steam_saves_dir, d)) and d.isdigit()
                )
                users.extend(steam_ids)
            except OSError:
                pass
        return users

    def get_local_prospect_dir(self, steam_id: Optional[str] = None) -> str:
        if not steam_id or steam_id in ("Dedicated Server Saves", "Mapped Unraid Saves") or not IS_WINDOWS:
            return self.dedicated_saves_dir
        if self.local_steam_saves_dir:
            return os.path.join(self.local_steam_saves_dir, steam_id, "Prospects")
        return self.dedicated_saves_dir

    def get_available_saves(self, steam_id: Optional[str] = None) -> List[str]:
        save_path = self.get_local_prospect_dir(steam_id)
        saves = []
        if os.path.exists(save_path):
            for fname in os.listdir(save_path):
                if fname.lower().endswith(".json"):
                    saves.append(fname[:-5])
        return sorted(saves)

    def list_save_details(self, steam_id: Optional[str] = None) -> List[dict]:
        save_path = self.get_local_prospect_dir(steam_id)
        items = []
        if not os.path.exists(save_path):
            return items
        for fname in sorted(os.listdir(save_path)):
            if not fname.lower().endswith(".json"):
                continue
            full = os.path.join(save_path, fname)
            try:
                st = os.stat(full)
                items.append(
                    {
                        "name": fname[:-5],
                        "filename": fname,
                        "size_kb": round(st.st_size / 1024, 1),
                        "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
                        "path": full,
                    }
                )
            except OSError:
                continue
        return items

    def import_save_file(
        self, filename: str, content_bytes: bytes, steam_id: str = "Dedicated Server Saves"
    ) -> Tuple[bool, str]:
        safe_name = os.path.basename(filename).strip()
        if not safe_name.lower().endswith(".json"):
            return False, "Only Icarus prospect .json save files are supported."
        # Validate JSON structure
        try:
            json.loads(content_bytes.decode("utf-8-sig"))
        except Exception as e:
            return False, f"Invalid JSON file: {e}"

        dest_dir = self.get_local_prospect_dir(steam_id)
        os.makedirs(dest_dir, exist_ok=True)
        dest_path = os.path.join(dest_dir, safe_name)
        try:
            with open(dest_path, "wb") as f:
                f.write(content_bytes)
            return True, f"Uploaded '{safe_name}' successfully."
        except Exception as e:
            return False, f"Failed to write save file: {e}"

    def get_save_file_path(self, save_name: str, steam_id: str = "Dedicated Server Saves") -> Optional[str]:
        path = os.path.join(self.get_local_prospect_dir(steam_id), f"{save_name}.json")
        return path if os.path.exists(path) else None

    def delete_save_file(self, save_name: str, steam_id: str = "Dedicated Server Saves") -> Tuple[bool, str]:
        in_use = [n for n, h in self.hosts.items() if h.get("save_file") == save_name and h.get("steam_id") == steam_id]
        if in_use:
            return False, f"Save '{save_name}' is currently assigned to instance(s): {', '.join(in_use)}."
        path = self.get_save_file_path(save_name, steam_id)
        if not path:
            return False, "Save file not found."
        try:
            os.remove(path)
            return True, f"Deleted save '{save_name}.json'."
        except Exception as e:
            return False, str(e)

    # ------------------------------------------------------------------
    # Method B: Zero-Clone Shared Binary Instance Shell
    # ------------------------------------------------------------------

    def is_master_installed(self) -> bool:
        exe = os.path.join(self.master_dir, "Icarus", "Binaries", "Win64", "IcarusServer-Win64-Shipping.exe")
        return os.path.exists(exe)

    def ensure_shared_instance_shell(self, name: str) -> Tuple[bool, str]:
        """
        Method B: Creates a lightweight instance shell sharing Server_Master
        with ~0 MB disk overhead:
          - Engine/          -> junction/symlink -> Server_Master/Engine
          - Icarus/Content/  -> junction/symlink -> Server_Master/Icarus/Content (~9 GB saved)
          - Icarus/Plugins/  -> junction/symlink -> Server_Master/Icarus/Plugins
          - Icarus/Config/   -> junction/symlink -> Server_Master/Icarus/Config
          - Icarus/Binaries/Win64/ -> real directory with hardlinked binaries/DLLs
            so GetModuleFileName/Wine realpath always resolves to this instance's
            own tree while using 0 extra bytes on disk.
          - Icarus/Saved/    -> real isolated directory per instance.
        """
        if not self.is_master_installed():
            return False, f"Master server files not found in:\n{self.master_dir}\n\nPlease run 'Check for Updates' first."

        instance_dir = os.path.join(self.instances_dir, name)
        icarus_dir = os.path.join(instance_dir, "Icarus")
        win64_dir = os.path.join(icarus_dir, "Binaries", "Win64")
        saved_dir = os.path.join(icarus_dir, "Saved")
        logs_dir = os.path.join(saved_dir, "Logs")

        os.makedirs(win64_dir, exist_ok=True)
        os.makedirs(logs_dir, exist_ok=True)

        try:
            # 1. Link shared read-only directories from Server_Master
            shared_dirs = [
                (os.path.join(self.master_dir, "Engine"), os.path.join(instance_dir, "Engine")),
                (os.path.join(self.master_dir, "Icarus", "Content"), os.path.join(icarus_dir, "Content")),
                (os.path.join(self.master_dir, "Icarus", "Plugins"), os.path.join(icarus_dir, "Plugins")),
                (os.path.join(self.master_dir, "Icarus", "Config"), os.path.join(icarus_dir, "Config")),
            ]
            for master_sub, inst_sub in shared_dirs:
                if os.path.exists(master_sub):
                    # If a legacy full clone had a real directory here, convert it safely to a link
                    if os.path.lexists(inst_sub) and not _is_link_or_junction(inst_sub):
                        shutil.rmtree(inst_sub)
                    _create_dir_link(master_sub, inst_sub)

            # 2. Hardlink runtime files in Icarus/Binaries/Win64 (remove leftover legacy .pdb copies too)
            master_win64 = os.path.join(self.master_dir, "Icarus", "Binaries", "Win64")

            # Clean up any leftover 1.1 GB .pdb debug file from older full-clone instances
            for existing in os.listdir(win64_dir):
                if existing.lower().endswith(".pdb"):
                    try:
                        os.unlink(os.path.join(win64_dir, existing))
                    except OSError:
                        pass

            for entry in os.listdir(master_win64):
                src = os.path.join(master_win64, entry)
                if not os.path.isfile(src):
                    continue
                if entry.lower().endswith(".pdb"):
                    continue
                dst = os.path.join(win64_dir, entry)

                # Re-sync if missing OR if it is a separate legacy copy instead of a hardlink to Server_Master
                needs_hardlink = True
                already_same_file = False
                if os.path.exists(dst):
                    try:
                        st_src = os.stat(src)
                        st_dst = os.stat(dst)
                        if st_src.st_ino and st_src.st_ino == st_dst.st_ino and st_src.st_dev == st_dst.st_dev:
                            needs_hardlink = False
                        elif st_src.st_size == st_dst.st_size and int(st_src.st_mtime) == int(st_dst.st_mtime):
                            already_same_file = True
                    except OSError:
                        pass

                if needs_hardlink:
                    # Try converting to a 0-byte hardlink first (safely swap via temp link if dst exists)
                    tmp_link = dst + ".idsm_link_tmp"
                    try:
                        if os.path.lexists(tmp_link):
                            os.unlink(tmp_link)
                        os.link(src, tmp_link)
                        os.replace(tmp_link, dst)
                    except OSError:
                        if os.path.lexists(tmp_link):
                            try:
                                os.unlink(tmp_link)
                            except OSError:
                                pass
                        # Cross-filesystem fallback: only copy if content differs
                        if not already_same_file:
                            shutil.copy2(src, dst)

            return True, "Shared instance shell ready."
        except Exception as e:
            return False, f"Failed to prepare shared instance shell: {e}"

    def get_instance_disk_usage_mb(self, name: str) -> float:
        """Estimate unique (non-linked, non-hardlinked) disk footprint for an instance."""
        instance_dir = os.path.join(self.instances_dir, name)
        if not os.path.exists(instance_dir):
            return 0.0
        total = 0
        for root, dirs, files in os.walk(instance_dir, topdown=True, followlinks=False):
            dirs[:] = [d for d in dirs if not _is_link_or_junction(os.path.join(root, d))]
            for f in files:
                full = os.path.join(root, f)
                try:
                    st = os.lstat(full)
                    # Only count unique files (hardlinks with nlink > 1 share storage with Server_Master)
                    if st.st_nlink <= 1:
                        total += st.st_size
                except OSError:
                    pass
        return round(total / (1024 * 1024), 2)

    # ------------------------------------------------------------------
    # INI Config Generation & Live Links
    # ------------------------------------------------------------------

    def write_host_specific_configs(self, name: str) -> None:
        h = self.hosts[name]
        s = h["settings"]
        conf_dir = os.path.join(self.host_configs_dir, name)
        os.makedirs(conf_dir, exist_ok=True)

        allow_launch = "True" if s.get("allow_non_admins_launch", True) else "False"
        allow_delete = "True" if s.get("allow_non_admins_delete", False) else "False"
        respawn_foliage = "True" if s.get("respawn_foliage", True) else "False"
        respawn_rocks = "True" if s.get("respawn_rocks", True) else "False"
        raw_shutdown = float(s.get("shutdown_timer", 300))
        # Icarus treats 0.0 as immediate shutdown; -1.0 disables idle shutdown
        shutdown_val = -1.0 if raw_shutdown <= 0 else raw_shutdown
        raw_save = (h.get("save_file") or "").strip()
        has_save = bool(raw_save and raw_save not in ("Unknown Save", "(Create New World In-Game)"))
        prospect_val = raw_save if has_save else ""
        resume_val = "True" if has_save else "False"

        server_settings_content = (
            "[/Script/Icarus.DedicatedServerSettings]\n"
            f"SessionName={s.get('session_name', name)}\n"
            f"MaxPlayers={int(s.get('max_players', 8))}\n"
            f"ResumeProspect={resume_val}\n"
            f"LoadProspect={prospect_val}\n"
            f"JoinPassword={s.get('join_password', '')}\n"
            f"AdminPassword={s.get('admin_password', 'admin123')}\n"
            f"ShutdownIfNotJoinedFor={shutdown_val}\n"
            f"ShutdownIfEmptyFor={shutdown_val}\n"
            "CreateProspect=\n"
            f"LastProspectName={prospect_val}\n"
            f"AllowNonAdminsToLaunchProspects={allow_launch}\n"
            f"AllowNonAdminsToDeleteProspects={allow_delete}\n"
            f"FiberFoliageRespawn={respawn_foliage}\n"
            f"LargeStonesRespawn={respawn_rocks}\n"
            f"GameSaveFrequency={float(s.get('save_freq', 60))}\n"
            "SaveGameOnExit=True\n\n"
            "[/Script/Icarus.IcarusServerSettings]\n"
            f"RespawnFrequencyMultiplier={float(s.get('respawn_freq', 1.0))}\n"
            f"bRespawnFoliage={respawn_foliage}\n"
            f"bRespawnRocks={respawn_rocks}\n"
        )
        with open(os.path.join(conf_dir, "ServerSettings.ini"), "w", encoding="utf-8") as f:
            f.write(server_settings_content)

        engine_ini_content = (
            "[/Script/OnlineSubsystemUtils.IpNetDriver]\n"
            f"NetServerMaxTickRate={int(s.get('tick_rate', 60))}\n"
            f"LanServerMaxTickRate={int(s.get('tick_rate', 60))}\n\n"
            "[SystemSettings]\n"
            f"gc.TimeBetweenPurgingPendingKillObjects={float(s.get('gc_interval', 60))}\n"
        )
        with open(os.path.join(conf_dir, "Engine.ini"), "w", encoding="utf-8") as f:
            f.write(engine_ini_content)

    def link_host_config(self, name: str) -> None:
        instance_dir = os.path.join(self.instances_dir, name)
        config_parent = os.path.join(instance_dir, "Icarus", "Saved", "Config")
        os.makedirs(config_parent, exist_ok=True)
        link_path = os.path.join(config_parent, "WindowsServer")
        host_conf = os.path.join(self.host_configs_dir, name)
        os.makedirs(host_conf, exist_ok=True)
        _create_dir_link(host_conf, link_path)

    def verify_live_link(self, name: str) -> None:
        h = self.hosts.get(name)
        if not h:
            return
        steam_id = h.get("steam_id", "Dedicated Server Saves")
        instance_dir = os.path.join(self.instances_dir, name)
        local_prospect_dir = self.get_local_prospect_dir(steam_id)
        server_prospect_dir = os.path.join(
            instance_dir, "Icarus", "Saved", "PlayerData", "DedicatedServer", "Prospects"
        )
        os.makedirs(local_prospect_dir, exist_ok=True)
        _create_dir_link(local_prospect_dir, server_prospect_dir)

    # ------------------------------------------------------------------
    # Launch, Stop, Recovery & Watchdog
    # ------------------------------------------------------------------

    def get_launch_args(self, name: str) -> List[str]:
        h = self.hosts[name]
        s = h["settings"]
        instance_dir = os.path.join(self.instances_dir, name)
        exe = os.path.join(instance_dir, "Icarus", "Binaries", "Win64", "IcarusServer-Win64-Shipping.exe")

        args = [
            exe,
            "-Log",
            f"-SteamServerName={s.get('session_name', name)}",
            f"-Port={int(s.get('port', 17778))}",
            f"-QueryPort={int(s.get('query_port', 27016))}",
            "-USEALLAVAILABLECORES",
            "-preventhibernation",
        ]
        if not IS_WINDOWS:
            args.append("-nullrhi")

        custom = (s.get("custom_args") or "").strip()
        if custom:
            try:
                args.extend(shlex.split(custom))
            except ValueError:
                args.extend(custom.split())
        return args

    def add_firewall_rule(self, name: str, exe_path: str) -> None:
        if not IS_WINDOWS:
            return
        rule_in = f"Icarus Virtual Host (In) - {name}"
        rule_out = f"Icarus Virtual Host (Out) - {name}"
        check_cmd = f'powershell -Command "Get-NetFirewallRule -DisplayName \'{rule_in}\' -ErrorAction SilentlyContinue"'
        try:
            result = subprocess.run(
                check_cmd,
                shell=True,
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if not result.stdout.strip():
                ps_add = (
                    f"New-NetFirewallRule -DisplayName '{rule_in}' -Direction Inbound -Program '{exe_path}' -Action Allow; "
                    f"New-NetFirewallRule -DisplayName '{rule_out}' -Direction Outbound -Program '{exe_path}' -Action Allow"
                )
                b64_cmd = base64.b64encode(ps_add.encode("utf-16le")).decode("utf-8")
                elevate_cmd = (
                    f'powershell -Command "Start-Process powershell '
                    f'-ArgumentList \'-WindowStyle Hidden -EncodedCommand {b64_cmd}\' -Verb RunAs"'
                )
                subprocess.run(elevate_cmd, shell=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            pass

    def _find_real_game_process(self, port: int) -> Optional[psutil.Process]:
        """Locate the actual IcarusServer-Win64-Shipping.exe process for a port (skipping Wine's start.exe wrapper)."""
        port_str = str(port)
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                cmdline = p.info.get("cmdline") or []
                if not cmdline:
                    continue
                first = os.path.basename(cmdline[0].replace("\\", "/")).lower()
                if first == "start.exe":
                    continue
                cmd_joined = " ".join(cmdline)
                if "IcarusServer-Win64-Shipping" not in cmd_joined:
                    continue
                if any(arg in (f"-Port={port_str}", f"-PORT={port_str}") for arg in cmdline):
                    return p
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
        return None

    def recover_active_processes(self) -> None:
        for host_name, h in self.hosts.items():
            port = int(h.get("settings", {}).get("port", 17778))
            p = self._find_real_game_process(port)
            if p:
                try:
                    self.active_processes[host_name] = p
                    h["status"] = "Ready"
                    h["log_ready"] = True
                    h["start_time"] = p.create_time()
                    h["auto_restart"] = True
                    threading.Thread(target=self.watchdog_loop, args=(host_name,), daemon=True).start()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass

    def launch_server(self, name: str) -> Tuple[bool, str]:
        if name not in self.hosts:
            return False, f"Host '{name}' not found."
        if self.update_status.get("is_updating"):
            return False, "Cannot launch server while SteamCMD update is in progress."

        lock = self.host_locks.setdefault(name, threading.Lock())
        with lock:
            if name in self.active_processes and self.active_processes[name].is_running():
                return False, f"Server '{name}' is already running."

            h = self.hosts[name]
            s = h["settings"]
            target_port = int(s.get("port", 17778))
            target_query = int(s.get("query_port", 27016))

            # Port collision check
            for active_name, active_proc in list(self.active_processes.items()):
                if active_name == name:
                    continue
                try:
                    if not active_proc.is_running():
                        continue
                except psutil.Error:
                    continue
                active_s = self.hosts.get(active_name, {}).get("settings", {})
                if target_port == int(active_s.get("port", 17778)):
                    return False, f"Port conflict: '{active_name}' is already running on Game Port {target_port}."
                if target_query == int(active_s.get("query_port", 27016)):
                    return False, f"Port conflict: '{active_name}' is already running on Query Port {target_query}."

            # Ensure lightweight shared instance shell (Method B: ~0 MB!)
            ok, msg = self.ensure_shared_instance_shell(name)
            if not ok:
                return False, msg

            self.verify_live_link(name)
            self.write_host_specific_configs(name)
            self.link_host_config(name)

            # Pre-launch safety backup (skip if restore is staged so we preserve pre_restore)
            if not h.get("restore_info", {}).get("is_restore", False):
                self.create_backup(name)

            self.save_configs()
            args = self.get_launch_args(name)
            exe = args[0]
            if not os.path.exists(exe):
                return False, f"Server executable missing at {exe}."

            if IS_WINDOWS:
                self.add_firewall_rule(name, exe)

            launch_cmd = self.wine_prefix + args
            env = os.environ.copy()
            if not IS_WINDOWS:
                # Hide Wine fixme spam while keeping real err: diagnostics visible on crash
                env["WINEDEBUG"] = "fixme-all"
                xdg_dir = env.setdefault("XDG_RUNTIME_DIR", f"/tmp/xdg-runtime-{os.getuid()}")
                try:
                    os.makedirs(xdg_dir, mode=0o700, exist_ok=True)
                except OSError:
                    pass

            # Capture stdout/stderr into per-instance launcher log so early Wine/OS crashes are always visible
            launcher_log_path = self.get_launcher_log_path(name)
            os.makedirs(os.path.dirname(launcher_log_path), exist_ok=True)
            try:
                log_fh = open(launcher_log_path, "w", encoding="utf-8", errors="replace")
                log_fh.write(f"[IDSM {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Launching: {' '.join(launch_cmd)}\n")
                log_fh.write(f"[IDSM] Working dir: {os.path.dirname(exe)}\n")
                log_fh.flush()
            except OSError:
                log_fh = None

            try:
                proc = subprocess.Popen(
                    launch_cmd,
                    cwd=os.path.dirname(exe),
                    env=env,
                    stdout=log_fh if log_fh is not None else subprocess.DEVNULL,
                    stderr=subprocess.STDOUT if log_fh is not None else subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if IS_WINDOWS else 0,
                )
            except Exception as e:
                if log_fh is not None:
                    log_fh.write(f"[IDSM ERROR] Failed to start process: {e}\n")
                    log_fh.close()
                return False, f"Failed to start process: {e}"
            finally:
                # Child process inherited the file descriptor; parent can close its handle safely
                if log_fh is not None:
                    try:
                        log_fh.close()
                    except OSError:
                        pass

            try:
                proc_obj = psutil.Process(proc.pid)
                if IS_WINDOWS:
                    proc_obj.nice(psutil.HIGH_PRIORITY_CLASS)
                else:
                    proc_obj.nice(-5)
            except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                proc_obj = psutil.Process(proc.pid)

            self.active_processes[name] = proc_obj
            self.active_popens[name] = proc
            h.update(
                {
                    "status": "Starting...",
                    "start_time": time.time(),
                    "auto_restart": True,
                    "log_ready": False,
                    "players_online": 0,
                }
            )

            endpoints = self.get_connect_endpoints(name)
            ts_line = f"\n🔒 **Tailscale:** `{endpoints['tailscale_ip']}`" if endpoints["tailscale_ip"] else ""
            threading.Thread(
                target=self.send_discord_notification,
                args=(name, f"🚀 Server **{name}** is STARTING.\n🔌 **Direct Connect:** `{endpoints['public']}`{ts_line}"),
                daemon=True,
            ).start()
            threading.Thread(target=self.watchdog_loop, args=(name,), daemon=True).start()
            return True, "Launched"

    def stop_server(self, name: str, create_backup_on_stop: bool = True) -> Tuple[bool, Optional[str]]:
        if name not in self.active_processes:
            if name in self.hosts:
                self.hosts[name]["status"] = "Offline"
            return False, "Server not running or already stopped."

        h = self.hosts[name]
        h["auto_restart"] = False
        h["status"] = "Stopping..."
        self.rapid_crash_counts[name] = 0
        proc = self.active_processes.pop(name)
        self.active_popens.pop(name, None)

        try:
            if IS_WINDOWS:
                os.kill(proc.pid, signal.CTRL_BREAK_EVENT)
            else:
                # Wine translates SIGINT into Windows CTRL_C_EVENT for graceful save-on-exit
                proc.send_signal(signal.SIGINT)
        except Exception:
            try:
                proc.terminate()
            except psutil.NoSuchProcess:
                pass

        try:
            proc.wait(timeout=20)
        except psutil.TimeoutExpired:
            try:
                for child in proc.children(recursive=True):
                    child.kill()
                proc.kill()
                proc.wait(timeout=5)
            except (psutil.NoSuchProcess, psutil.TimeoutExpired):
                pass

        # Extra Linux/Wine safety sweep: ensure no detached IcarusServer child on this port lingers
        if not IS_WINDOWS:
            port_str = str(h.get("settings", {}).get("port", 17778))
            for p in psutil.process_iter(["pid", "cmdline"]):
                try:
                    cmd = p.info.get("cmdline") or []
                    if any("IcarusServer-Win64-Shipping" in a for a in cmd) and any(
                        a in (f"-Port={port_str}", f"-PORT={port_str}") for a in cmd
                    ):
                        p.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    pass

        h.update({"status": "Offline", "players_online": 0, "log_ready": False, "cpu": "0%", "cpu_num": 0.0, "ram": "0 MB", "ram_mb": 0})
        threading.Thread(
            target=self.send_discord_notification,
            args=(name, f"🛑 Server **{name}** is OFFLINE."),
            daemon=True,
        ).start()

        if create_backup_on_stop:
            ok, msg = self.create_backup(name)
            if not ok:
                return True, f"Server stopped, but backup failed: {msg}"
            return True, msg
        return True, None

    def stop_all_servers(self, create_backup_on_stop: bool = True) -> List[str]:
        """Gracefully stop all currently active servers and return their names."""
        running = [n for n in list(self.active_processes.keys())]
        threads = []
        for n in running:
            t = threading.Thread(target=self.stop_server, args=(n, create_backup_on_stop), daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join(timeout=30)
        return running

    def save_server(self, name: str) -> bool:
        if self.hosts.get(name, {}).get("status") in ("Starting...", "Ready", "Running"):
            self.hosts[name]["status"] = "Saving..."
            return True
        return False

    def watchdog_loop(self, name: str) -> None:
        last_player_count = 0
        check_counter = 0

        while name in self.active_processes and not self._stop_event.is_set():
            proc = self.active_processes.get(name)
            h = self.hosts.get(name)
            if not proc or not h:
                break
            try:
                popen = self.active_popens.get(name)
                exit_code = popen.poll() if popen is not None else None
                is_dead = (not proc.is_running()) or (proc.status() == psutil.STATUS_ZOMBIE)
                if is_dead:
                    # On Linux/Wine, start.exe may hand off to the real game PID before exiting
                    if not IS_WINDOWS:
                        port_num = int(h.get("settings", {}).get("port", 17778))
                        real_p = self._find_real_game_process(port_num)
                        if real_p and real_p.pid != proc.pid and real_p.is_running():
                            self.active_processes[name] = real_p
                            self.active_popens.pop(name, None)
                            time.sleep(2)
                            continue

                    uptime_sec = time.time() - h.get("start_time", time.time())
                    if exit_code is None and popen is not None:
                        try:
                            exit_code = popen.wait(timeout=1)
                        except Exception:
                            pass

                    h["status"] = "Crashed"
                    h["players_online"] = 0
                    self.active_processes.pop(name, None)
                    self.active_popens.pop(name, None)

                    # Append crash summary to launcher log & container stderr so Docker logs always explain why
                    crash_note = f"[IDSM {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Instance '{name}' exited unexpectedly (exit_code={exit_code}, uptime={uptime_sec:.1f}s)."
                    launcher_log = self.get_launcher_log_path(name)
                    try:
                        with open(launcher_log, "a", encoding="utf-8", errors="replace") as lf:
                            lf.write("\n" + crash_note + "\n")
                    except OSError:
                        pass
                    print(crash_note, file=sys.stderr, flush=True)
                    tail_out = self._read_tail_file(launcher_log, max_lines=15)
                    if tail_out:
                        print(f"[IDSM] Last launcher output for '{name}':\n{tail_out}", file=sys.stderr, flush=True)

                    if uptime_sec < 20.0:
                        self.rapid_crash_counts[name] = self.rapid_crash_counts.get(name, 0) + 1
                    else:
                        self.rapid_crash_counts[name] = 0

                    self.send_discord_notification(name, f"⚠️ Server **{name}** has CRASHED (exit code `{exit_code}`).")
                    if h.get("auto_restart"):
                        if self.rapid_crash_counts.get(name, 0) >= 3:
                            h["auto_restart"] = False
                            stop_msg = (
                                f"[IDSM] Auto-restart paused for '{name}' after 3 consecutive rapid crashes. "
                                "Check the Live Console (idsm_launcher.log) or host vm.max_map_count."
                            )
                            print(stop_msg, file=sys.stderr, flush=True)
                            try:
                                with open(launcher_log, "a", encoding="utf-8", errors="replace") as lf:
                                    lf.write(stop_msg + "\n")
                            except OSError:
                                pass
                            self.send_discord_notification(name, f"🛑 Auto-restart paused for **{name}** after 3 rapid crashes. Check Live Console for details.")
                        else:
                            self.send_discord_notification(name, f"🔄 Server **{name}** is AUTO-RESTARTING in 5s...")
                            time.sleep(5)
                            if h.get("auto_restart") and not self.update_status.get("is_updating"):
                                self.launch_server(name)
                    break

                # Reset rapid crash counter once server stays alive cleanly
                if (time.time() - h.get("start_time", time.time())) >= 30.0:
                    self.rapid_crash_counts[name] = 0

                # Detect transition from Starting... -> Ready via log or A2S query
                query_port = int(h.get("settings", {}).get("query_port", 27016))
                if h.get("status") == "Starting...":
                    if self._check_log_indicates_ready(name, h.get("start_time", 0.0)):
                        h["status"] = "Ready"
                        h["log_ready"] = True
                        self.send_discord_notification(name, f"✅ Server **{name}** is READY to join.")

                check_counter += 1
                if check_counter >= 5:  # Every ~10 seconds
                    current_players = self.get_player_count(query_port)
                    if current_players >= 0:
                        if h.get("status") == "Starting...":
                            h["status"] = "Ready"
                            h["log_ready"] = True
                            self.send_discord_notification(name, f"✅ Server **{name}** is READY to join.")
                        if current_players < last_player_count:
                            self.send_discord_notification(name, "💾 Player disconnected. Creating automated backup...")
                            self.create_backup(name)
                        h["players_online"] = current_players
                        last_player_count = current_players
                    check_counter = 0
            except psutil.NoSuchProcess:
                continue
            time.sleep(2)

    # ------------------------------------------------------------------
    # Live Log Tailing & Readiness Detection
    # ------------------------------------------------------------------

    def get_launcher_log_path(self, name: str) -> str:
        return os.path.join(self.instances_dir, name, "Icarus", "Saved", "Logs", "idsm_launcher.log")

    def _read_tail_file(self, path: str, max_lines: int = 250) -> str:
        if not path or not os.path.exists(path):
            return ""
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 131072))
                raw = f.read().decode("utf-8", errors="replace")
            return "\n".join(raw.splitlines()[-max_lines:])
        except Exception as e:
            return f"Unable to read log file: {e}"

    def get_instance_log_path(self, name: str) -> Optional[str]:
        logs_dir = os.path.join(self.instances_dir, name, "Icarus", "Saved", "Logs")
        primary = os.path.join(logs_dir, "Icarus.log")
        if os.path.exists(primary):
            return primary
        if os.path.exists(logs_dir):
            log_files = [
                os.path.join(logs_dir, f)
                for f in os.listdir(logs_dir)
                if f.lower().endswith(".log") and f.lower() != "idsm_launcher.log"
            ]
            if log_files:
                return max(log_files, key=os.path.getmtime)
        return None

    def read_instance_log(self, name: str, max_lines: int = 250) -> str:
        game_log = self.get_instance_log_path(name)
        launcher_log = self.get_launcher_log_path(name)
        has_game = bool(game_log and os.path.exists(game_log))
        has_launcher = bool(launcher_log and os.path.exists(launcher_log))

        if not has_game and not has_launcher:
            return "No log file found yet. Start the server to begin streaming logs."

        # If the server crashed before Unreal wrote a fresh Icarus.log, surface launcher/Wine stderr prominently
        start_t = self.hosts.get(name, {}).get("start_time", 0.0)
        game_is_fresh = has_game and (os.path.getmtime(game_log) >= start_t - 2)
        if has_launcher and (not has_game or (self.hosts.get(name, {}).get("status") == "Crashed" and not game_is_fresh)):
            launcher_txt = self._read_tail_file(launcher_log, max_lines=max_lines)
            if has_game:
                game_txt = self._read_tail_file(game_log, max_lines=40)
                return f"--- Launcher / Wine Output (idsm_launcher.log) ---\n{launcher_txt}\n\n--- Previous Icarus.log ---\n{game_txt}"
            return f"--- Launcher / Wine Output (idsm_launcher.log) ---\n{launcher_txt}"

        return self._read_tail_file(game_log, max_lines=max_lines)

    def _check_log_indicates_ready(self, name: str, start_time: float) -> bool:
        log_path = self.get_instance_log_path(name)
        if not log_path or not os.path.exists(log_path):
            return False
        try:
            if os.path.getmtime(log_path) < start_time - 2:
                return False
            tail = self.read_instance_log(name, max_lines=80)
            markers = (
                "Server is now empty",
                "Server accepting post-login",
                "GameSession started",
            )
            return any(m in tail for m in markers)
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Real-Time Stats, A2S_INFO & History Sampling
    # ------------------------------------------------------------------

    def get_system_stats(self) -> Tuple[float, float, float, float]:
        cpu = psutil.cpu_percent(interval=None)
        vm = psutil.virtual_memory()
        ram_used_gb = round(vm.used / (1024 ** 3), 1)
        ram_total_gb = round(vm.total / (1024 ** 3), 1)
        return cpu, vm.percent, ram_used_gb, ram_total_gb

    def update_stats(self) -> None:
        cpu_count = max(psutil.cpu_count() or 1, 1)
        now = time.time()
        for name, h in self.hosts.items():
            status = h.get("status", "Offline")
            is_active = status in ("Starting...", "Ready", "Running", "Saving...") and name in self.active_processes
            if is_active:
                try:
                    p = self.active_processes[name]
                    # Under Wine on Linux, Popen tracks start.exe (~12 MB) while wineserver spawns the real
                    # IcarusServer-Win64-Shipping.exe (~9 GB) separately. Promote tracking to the real game PID.
                    if not IS_WINDOWS and p.is_running():
                        try:
                            cmd0 = (p.cmdline() or [""])[0]
                            if os.path.basename(cmd0.replace("\\", "/")).lower() == "start.exe":
                                real_p = self._find_real_game_process(int(h.get("settings", {}).get("port", 17778)))
                                if real_p:
                                    real_p.cpu_percent(interval=None)
                                    self.active_processes[name] = real_p
                                    p = real_p
                        except (psutil.NoSuchProcess, psutil.AccessDenied):
                            pass

                    if p.is_running():
                        # Include child processes (important under Wine where launcher spawns game child)
                        total_cpu = p.cpu_percent(interval=None)
                        total_rss = p.memory_info().rss
                        for child in p.children(recursive=True):
                            try:
                                total_cpu += child.cpu_percent(interval=None)
                                total_rss += child.memory_info().rss
                            except (psutil.NoSuchProcess, psutil.AccessDenied):
                                pass

                        cpu_pct = round(min(100.0, total_cpu / cpu_count), 1)
                        ram_mb = int(total_rss / (1024 * 1024))
                        elapsed = max(0, int(now - h.get("start_time", now)))
                        hrs, rem = divmod(elapsed, 3600)
                        mins, secs = divmod(rem, 60)

                        h["cpu_num"] = cpu_pct
                        h["cpu"] = f"{cpu_pct:.0f}%"
                        h["ram_mb"] = ram_mb
                        h["ram"] = f"{ram_mb:,} MB" if ram_mb < 1024 else f"{ram_mb / 1024:.2f} GB"
                        h["uptime"] = f"{hrs:02d}:{mins:02d}:{secs:02d}"

                        target_json = self.get_save_file_path(h["save_file"], h.get("steam_id", "Dedicated Server Saves"))
                        if target_json and os.path.exists(target_json):
                            h["last_saved"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(target_json)))
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            else:
                h.update({"uptime": "00:00:00", "cpu": "0%", "cpu_num": 0.0, "ram": "0 MB", "ram_mb": 0})
                target_json = self.get_save_file_path(h["save_file"], h.get("steam_id", "Dedicated Server Saves"))
                if target_json and os.path.exists(target_json):
                    h["last_saved"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(target_json)))

            # Record history sample roughly every 5 seconds for crisp UniFi health bar
            hist = self.metrics_history.setdefault(name, deque(maxlen=DEFAULT_MAX_HISTORY))
            if not hist or (now - hist[-1]["ts"] >= 5.0):
                hist.append(
                    {
                        "ts": now,
                        "status": h.get("status", "Offline"),
                        "cpu": h.get("cpu_num", 0.0),
                        "ram_mb": h.get("ram_mb", 0),
                        "players": h.get("players_online", 0),
                    }
                )

    def get_player_count(self, query_port: int) -> int:
        """Query A2S_INFO (including Steam challenge-response handling) on UDP query_port."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(2.0)
            payload = b"\xFF\xFF\xFF\xFFTSource Engine Query\x00"
            sock.sendto(payload, ("127.0.0.1", query_port))
            data, _ = sock.recvfrom(2048)

            # Handle A2S_INFO S2C_CHALLENGE (0x41 'A') used by modern Steamworks servers
            if len(data) >= 9 and data[:5] == b"\xFF\xFF\xFF\xFFA":
                challenge = data[5:9]
                sock.sendto(payload + challenge, ("127.0.0.1", query_port))
                data, _ = sock.recvfrom(2048)

            if data.startswith(b"\xFF\xFF\xFF\xFFI"):
                idx = 6
                for _ in range(4):  # Server Name, Map, Folder, Game
                    nxt = data.find(b"\x00", idx)
                    if nxt == -1:
                        return -1
                    idx = nxt + 1
                idx += 2  # App ID (uint16)
                if idx < len(data):
                    return int(data[idx])
        except Exception:
            pass
        finally:
            sock.close()
        return -1

    # ------------------------------------------------------------------
    # Coordinated Global SteamCMD Auto-Updater (Single Server_Master!)
    # ------------------------------------------------------------------

    def get_local_build_id(self, install_dir: Optional[str] = None) -> Optional[str]:
        target = install_dir or self.master_dir
        acf_path = os.path.join(target, "steamapps", f"appmanifest_{ICARUS_APP_ID}.acf")
        if os.path.exists(acf_path):
            try:
                with open(acf_path, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if '"buildid"' in line:
                            parts = line.split('"')
                            if len(parts) >= 4:
                                return parts[3]
            except OSError:
                pass
        return None

    def _build_steamcmd_cmd(self, extra_args: List[str]) -> List[str]:
        cmd = [self.steamcmd_path] + extra_args
        if not IS_WINDOWS and self.steamcmd_path.endswith(".sh"):
            cmd.insert(0, "bash")
        return cmd

    def check_remote_build_id(self) -> Optional[str]:
        """
        Read-only Steam build check using +app_info_print.
        Never touches or locks Server_Master files, safe to run while instances are online!
        """
        if not os.path.exists(self.steamcmd_path):
            self.steamcmd_path = self._resolve_steamcmd_path()
        if not os.path.exists(self.steamcmd_path):
            return None
        cmd = self._build_steamcmd_cmd(
            ["+login", "anonymous", "+app_info_update", "1", "+app_info_print", ICARUS_APP_ID, "+quit"]
        )
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            out = res.stdout or ""
            # Locate the "public" branch block and extract its "buildid"
            pub_match = re.search(r'"public"\s*\{[^}]*?"buildid"\s*"(\d+)"', out, re.DOTALL)
            if pub_match:
                return pub_match.group(1)
        except Exception:
            pass
        return None

    def check_for_updates_now(self) -> dict:
        self.update_status["is_checking"] = True
        self.update_status["message"] = "Checking Steam for Icarus updates..."
        try:
            local_id = self.get_local_build_id(self.master_dir)
            remote_id = self.check_remote_build_id()
            update_available = bool(remote_id and local_id and remote_id != local_id) or not self.is_master_installed()
            self.update_status.update(
                {
                    "local_build": local_id,
                    "remote_build": remote_id,
                    "update_available": update_available,
                    "last_checked": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "message": (
                        "Server files not installed yet"
                        if not self.is_master_installed()
                        else ("Update available!" if update_available else f"Up to date (Build {local_id or 'Unknown'})")
                    ),
                }
            )
            return self.update_status
        finally:
            self.update_status["is_checking"] = False

    def run_startup_update_and_autostart(self) -> None:
        """
        Called once on app launch:
        1. Checks Steam for a newer Icarus build (if auto_update_on_startup is enabled).
        2. Automatically updates Server_Master if an update is available and no servers are running.
        3. Auto-starts any instances configured with start_on_app_load=True.
        """
        time.sleep(1.5)
        if not os.path.exists(self.steamcmd_path):
            self.steamcmd_path = self._resolve_steamcmd_path()
        if self.app_settings.get("auto_update_on_startup", True) and os.path.exists(self.steamcmd_path):
            if not self.is_master_installed():
                # Fresh install: go straight to downloading Server_Master without an extra check round-trip
                self.update_master_files(force_stop_running=False)
            else:
                status = self.check_for_updates_now()
                if status.get("update_available"):
                    if not self.active_processes:
                        self.update_master_files(force_stop_running=False)
                    else:
                        self.update_status["waiting_for_empty"] = True
                        self.update_status["message"] = "Update available — waiting for active servers to empty"

        if not self.is_master_installed():
            return

        for name, data in list(self.hosts.items()):
            if self._stop_event.is_set():
                break
            if data.get("start_on_app_load") and name not in self.active_processes:
                self.launch_server(name)
                time.sleep(5)

    def get_total_online_players(self) -> int:
        total = 0
        for name in list(self.active_processes.keys()):
            h = self.hosts.get(name, {})
            qport = int(h.get("settings", {}).get("query_port", 27016))
            cnt = self.get_player_count(qport)
            if cnt > 0:
                total += cnt
        return total

    def update_master_files(
        self,
        progress_callback: Optional[Callable[[str], None]] = None,
        force_stop_running: bool = False,
    ) -> Tuple[bool, str]:
        """
        Updates the single shared Server_Master ONCE and re-syncs all lightweight
        instance shells (Method B). If any instance is running:
          - force_stop_running=False: refuses safely so locked files aren't corrupted.
          - force_stop_running=True: gracefully backs up & stops all running servers,
            updates Server_Master, re-syncs hardlinks, and restarts them.
        """
        if not os.path.exists(self.steamcmd_path):
            self.steamcmd_path = self._resolve_steamcmd_path()
        if not os.path.exists(self.steamcmd_path):
            return False, f"SteamCMD not found at: {self.steamcmd_path}"

        def emit(line: str) -> None:
            if not line:
                return
            self.update_log_lines.append(line)
            if "progress:" in line.lower():
                try:
                    pct = float(line.lower().split("progress:")[1].split("(")[0].strip())
                    self.update_status["progress"] = min(1.0, max(0.0, pct / 100.0))
                except Exception:
                    pass
            if progress_callback:
                try:
                    progress_callback(line)
                except Exception:
                    pass

        if self.active_processes and not force_stop_running:
            return False, "Cannot update Server_Master while instances are running. Stop them or use Force Update."

        with self.update_lock:
            self.update_status["is_updating"] = True
            self.update_status["progress"] = 0.0
            self.update_status["message"] = "Preparing update..."
            stopped_hosts: List[str] = []

            if self.active_processes and force_stop_running:
                emit("[IDSM] Gracefully backing up and stopping active instances before update...")
                stopped_hosts = self.stop_all_servers(create_backup_on_stop=True)
                for n in stopped_hosts:
                    if n in self.hosts:
                        self.hosts[n]["status"] = "Updating..."

            script_path = os.path.join(self.config_dir, "update_script.txt")
            try:
                self.update_status["message"] = "Running SteamCMD on Server_Master..."
                with open(script_path, "w", encoding="utf-8") as f:
                    f.write(
                        f'force_install_dir "{self.master_dir}"\n'
                        "login anonymous\n"
                        "@sSteamCmdForcePlatformType windows\n"
                        f"app_update {ICARUS_APP_ID} validate\n"
                        "quit\n"
                    )

                cmd = self._build_steamcmd_cmd(["+@sSteamCmdForcePlatformType", "windows", "+runscript", script_path])
                rc = -1
                for attempt in range(1, 3):
                    if attempt > 1:
                        emit(f"[IDSM] SteamCMD returned exit code {rc} on initial run; retrying once in 3s...")
                        time.sleep(3)
                    emit(f"[IDSM] Running: {' '.join(cmd)}")
                    process = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        bufsize=0,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )

                    current_line = b""
                    while True:
                        char = process.stdout.read(1)
                        if not char:
                            if current_line:
                                emit(current_line.decode("utf-8", errors="replace").strip())
                            break
                        if char in (b"\n", b"\r"):
                            if current_line:
                                emit(current_line.decode("utf-8", errors="replace").strip())
                                current_line = b""
                        else:
                            current_line += char

                    rc = process.wait()
                    if rc == 0 and self.is_master_installed():
                        break

                if not self.is_master_installed():
                    self.update_status["message"] = f"SteamCMD finished (code {rc}), but server files are still missing"
                    return False, f"SteamCMD did not finish installing Server_Master (exit code {rc}). Check SteamCMD output."

                # Re-sync lightweight hardlinked binaries & links for every existing host
                emit("[IDSM] Re-syncing shared instance shells...")
                for h_name in list(self.hosts.keys()):
                    self.ensure_shared_instance_shell(h_name)
                    self.link_host_config(h_name)
                    self.verify_live_link(h_name)
                    if self.hosts[h_name].get("status") == "Updating...":
                        self.hosts[h_name]["status"] = "Offline"

                new_build = self.get_local_build_id(self.master_dir)
                self.update_status.update(
                    {
                        "local_build": new_build,
                        "remote_build": new_build or self.update_status.get("remote_build"),
                        "update_available": False,
                        "waiting_for_empty": False,
                        "progress": 1.0,
                        "last_checked": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "message": f"Up to date (Build {new_build or 'Unknown'})",
                    }
                )
                emit(f"[IDSM] Update complete! Master build: {new_build or 'Verified'}")
                return True, "Verified"
            except Exception as e:
                self.update_status["message"] = f"Error: {e}"
                return False, str(e)
            finally:
                if os.path.exists(script_path):
                    try:
                        os.remove(script_path)
                    except OSError:
                        pass
                self.update_status["is_updating"] = False

                # Restart any hosts that were stopped specifically for the coordinated update
                for h_name in stopped_hosts:
                    if h_name in self.hosts:
                        emit(f"[IDSM] Restarting '{h_name}' after update...")
                        self.launch_server(h_name)

    def auto_update_loop(self) -> None:
        while not self._stop_event.is_set():
            interval_min = max(5, int(self.app_settings.get("auto_update_interval_min", 30)))
            if self._stop_event.wait(interval_min * 60):
                break
            if not self.app_settings.get("auto_update_enabled", True):
                continue
            if self.update_status.get("is_updating") or not self.is_master_installed():
                continue

            status = self.check_for_updates_now()
            if not status.get("update_available"):
                continue

            # Coordinate update across ALL active instances safely
            if self.active_processes:
                self.update_status["waiting_for_empty"] = True
                self.update_status["message"] = "Update pending — waiting for all servers to empty"
                for name in list(self.active_processes.keys()):
                    self.send_discord_notification(
                        name, "🔄 A new Icarus update is available! Server will update automatically once all players disconnect."
                    )

                while self.active_processes and not self._stop_event.is_set():
                    if self.get_total_online_players() == 0:
                        break
                    self._stop_event.wait(60)

                if self._stop_event.is_set():
                    break

                for name in list(self.active_processes.keys()):
                    self.send_discord_notification(name, "⚙️ All servers empty. Applying shared server update now...")

            self.update_master_files(force_stop_running=True)

    # ------------------------------------------------------------------
    # Backups, Retention Policy & Restore Workflow
    # ------------------------------------------------------------------

    def create_backup(self, name: str, pre_restore: bool = False, note: str = "") -> Tuple[bool, str]:
        h = self.hosts.get(name)
        if not h:
            return False, "Host not found."

        try:
            prospect_name = (h.get("save_file") or "").strip()
            if not prospect_name or prospect_name in ("Unknown Save", "(Create New World In-Game)"):
                return False, "No prospect save assigned yet. Create a world in-game first, then select it in Config."
            steam_id = h.get("steam_id", "Dedicated Server Saves")
            source_file = self.get_save_file_path(prospect_name, steam_id)

            if not source_file or not os.path.exists(source_file):
                # Fallback to instance's live-linked Prospects path
                alt = os.path.join(
                    self.instances_dir,
                    name,
                    "Icarus",
                    "Saved",
                    "PlayerData",
                    "DedicatedServer",
                    "Prospects",
                    f"{prospect_name}.json",
                )
                if os.path.exists(alt):
                    source_file = alt
                else:
                    return False, f"Save file '{prospect_name}.json' not found."

            timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            folder_name = "pre_restore_backup" if pre_restore else f"backup_{name}_{timestamp}"
            dest_dir = os.path.join(self.backup_dir, prospect_name, folder_name)
            os.makedirs(dest_dir, exist_ok=True)
            shutil.copy2(source_file, os.path.join(dest_dir, f"{prospect_name}.json"))

            if note and note.strip() and not pre_restore:
                self.set_backup_note(prospect_name, folder_name, note)

            if not pre_restore:
                self._prune_old_backups(prospect_name)

            return True, f"Backup created: {folder_name}"
        except Exception as e:
            return False, f"Backup failed: {e}"

    def get_backup_note(self, save_file: str, timestamp: str) -> str:
        note_path = os.path.join(self.backup_dir, save_file, timestamp, "note.txt")
        if os.path.exists(note_path):
            try:
                with open(note_path, "r", encoding="utf-8") as f:
                    return f.read().strip()
            except OSError:
                pass
        return ""

    def set_backup_note(self, save_file: str, timestamp: str, note: str) -> Tuple[bool, str]:
        folder = os.path.join(self.backup_dir, save_file, timestamp)
        if not os.path.isdir(folder):
            return False, "Backup folder not found."
        note_path = os.path.join(folder, "note.txt")
        clean = (note or "").strip()
        try:
            if clean:
                with open(note_path, "w", encoding="utf-8") as f:
                    f.write(clean)
                return True, "Backup note saved."
            else:
                if os.path.exists(note_path):
                    os.remove(note_path)
                return True, "Backup note cleared."
        except OSError as e:
            return False, str(e)

    def _prune_old_backups(self, save_file: str) -> None:
        max_keep = int(self.app_settings.get("max_backups_per_world", 20))
        if max_keep <= 0:
            return
        timestamps = self.get_backup_timestamps(save_file)
        if len(timestamps) <= max_keep:
            return
        for old_ts in timestamps[max_keep:]:
            old_path = os.path.join(self.backup_dir, save_file, old_ts)
            try:
                shutil.rmtree(old_path)
            except OSError:
                pass

    def get_backed_up_saves(self) -> List[str]:
        if not os.path.exists(self.backup_dir):
            return []
        return sorted(d for d in os.listdir(self.backup_dir) if os.path.isdir(os.path.join(self.backup_dir, d)))

    def get_backup_timestamps(self, save_file: str) -> List[str]:
        save_backup_dir = os.path.join(self.backup_dir, save_file)
        if not os.path.exists(save_backup_dir):
            return []
        return sorted(
            (
                d
                for d in os.listdir(save_backup_dir)
                if os.path.isdir(os.path.join(save_backup_dir, d)) and d != "pre_restore_backup"
            ),
            reverse=True,
        )

    def get_backup_file_path(self, save_file: str, timestamp: str) -> Optional[str]:
        p = os.path.join(self.backup_dir, save_file, timestamp, f"{save_file}.json")
        return p if os.path.exists(p) else None

    def delete_backup(self, save_file: str, timestamp: str) -> Tuple[bool, str]:
        target = os.path.join(self.backup_dir, save_file, timestamp)
        if not os.path.exists(target):
            return False, "Backup not found."
        try:
            shutil.rmtree(target)
            return True, f"Deleted backup '{timestamp}'."
        except Exception as e:
            return False, str(e)

    def import_backups_for_host(
        self,
        name: str,
        files_with_relpaths: List[Tuple[str, bytes]],
    ) -> Tuple[bool, str, dict]:
        """
        Import one or many backups for an instance from:
          - Folder upload (preserving timestamp subfolder names and note.txt files)
          - .zip archive(s) of a Backups/<world>/ folder
          - Individual .json / .json.backup* save files
        """
        h = self.hosts.get(name)
        if not h:
            return False, "Instance not found.", {"imported": 0, "skipped": 0}

        save_file = h["save_file"]
        dest_world_dir = os.path.join(self.backup_dir, save_file)
        os.makedirs(dest_world_dir, exist_ok=True)

        # Expand any .zip archives into (relpath, bytes) entries first
        expanded: List[Tuple[str, bytes]] = []
        for rel, raw in files_with_relpaths:
            norm_rel = (rel or "").replace("\\", "/").strip("/")
            if norm_rel.lower().endswith(".zip"):
                try:
                    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                        for info in zf.infolist():
                            if info.is_dir():
                                continue
                            zrel = info.filename.replace("\\", "/").strip("/")
                            expanded.append((zrel, zf.read(info.filename)))
                except Exception:
                    continue
            else:
                expanded.append((norm_rel, raw))

        # Collect notes indexed by parent folder path so notes attach to their backup folder
        notes_by_parent: Dict[str, str] = {}
        json_candidates: List[Tuple[str, str, bytes]] = []  # (parent_dir_key, filename, bytes)

        for rel, raw in expanded:
            parts = [p for p in rel.split("/") if p and p not in (".", "..")]
            if not parts:
                continue
            fname = parts[-1]
            parent_key = "/".join(parts[:-1])
            parent_folder = parts[-2] if len(parts) >= 2 else ""

            if parent_folder == "pre_restore_backup":
                continue

            if fname.lower() == "note.txt":
                try:
                    notes_by_parent[parent_key] = raw.decode("utf-8", errors="replace").strip()
                except Exception:
                    pass
                continue

            # Accept .json and Icarus .json.backup / .json.backup_1 files
            fname_low = fname.lower()
            if fname_low.endswith(".json") or ".json.backup" in fname_low:
                json_candidates.append((parent_key, fname, raw))

        imported = 0
        skipped = 0
        used_folders = set(os.listdir(dest_world_dir)) if os.path.isdir(dest_world_dir) else set()

        for idx, (parent_key, fname, raw) in enumerate(json_candidates):
            # Validate JSON content
            try:
                json.loads(raw.decode("utf-8-sig"))
            except Exception:
                skipped += 1
                continue

            parent_parts = [p for p in parent_key.split("/") if p]
            parent_folder = parent_parts[-1] if parent_parts else ""

            # Determine clean folder name:
            # 1) Preserve existing timestamped backup subfolder name (e.g. backup_MyWorld_2026-04-20_18-30-00)
            # 2) Otherwise derive from filename (e.g. MyWorld_2026-04-20_18-30-00.json -> imported_2026-04-20_18-30-00)
            if parent_folder and parent_folder.lower() not in ("backups", save_file.lower(), "prospects"):
                folder_name = re.sub(r'[<>:"/\\|?*]', "_", parent_folder).strip()
            else:
                stem = re.sub(r"\.json(\.backup(_\d+)?)?$", "", fname, flags=re.IGNORECASE)
                ts_match = re.search(r"(\d{4}-\d{2}-\d{2}[_-]\d{2}-\d{2}-\d{2})", fname)
                if ts_match:
                    folder_name = f"backup_{name}_{ts_match.group(1)}"
                else:
                    suffix = re.search(r"(\.backup(?:_\d+)?)$", fname, flags=re.IGNORECASE)
                    tag = suffix.group(1).lstrip(".") if suffix else stem
                    now_ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                    folder_name = re.sub(r'[<>:"/\\|?*]', "_", f"imported_{tag}_{now_ts}_{idx + 1}")

            # Deduplicate if an identical folder name already exists
            base_folder = folder_name
            counter = 1
            while folder_name in used_folders:
                folder_name = f"{base_folder}_{counter}"
                counter += 1
            used_folders.add(folder_name)

            target_dir = os.path.join(dest_world_dir, folder_name)
            os.makedirs(target_dir, exist_ok=True)
            with open(os.path.join(target_dir, f"{save_file}.json"), "wb") as f:
                f.write(raw)

            note_txt = notes_by_parent.get(parent_key, "")
            if note_txt:
                self.set_backup_note(save_file, folder_name, note_txt)

            imported += 1

        if imported == 0:
            return False, "No valid backup .json files found to import.", {"imported": 0, "skipped": skipped}

        msg = f"Imported {imported} backup(s) for '{save_file}'."
        if skipped:
            msg += f" ({skipped} invalid file(s) skipped)"
        return True, msg, {"imported": imported, "skipped": skipped}

    def setup_restore(self, name: str, backup_path: str, prospect_name: str) -> Tuple[bool, str]:
        h = self.hosts.get(name)
        if not h:
            return False, "Host not found."
        try:
            if "restore_info" not in h:
                self.create_backup(name, pre_restore=True)

            steam_id = h.get("steam_id", "Dedicated Server Saves")
            local_prospect_dir = self.get_local_prospect_dir(steam_id)
            os.makedirs(local_prospect_dir, exist_ok=True)
            source_json = os.path.join(backup_path, f"{prospect_name}.json")
            if not os.path.exists(source_json):
                return False, f"Backup incomplete: '{prospect_name}.json' missing."

            shutil.copy2(source_json, os.path.join(local_prospect_dir, f"{prospect_name}.json"))
            h["restore_info"] = {
                "is_restore": True,
                "original_save_name": prospect_name,
            }
            self.save_configs()
            return True, "Restore point staged! Start the server to load it; choose Overwrite/Save As/Discard after stopping."
        except Exception as e:
            return False, f"Failed to stage restore: {e}"

    def handle_restore_shutdown(self, name: str, action: str, new_name: Optional[str] = None) -> Tuple[bool, str]:
        h = self.hosts.get(name)
        if not h or "restore_info" not in h:
            return False, "Not a restore session or host not found."

        original_save_name = h["restore_info"]["original_save_name"]
        steam_id = h.get("steam_id", "Dedicated Server Saves")
        local_prospect_dir = self.get_local_prospect_dir(steam_id)

        current_json_path = os.path.join(local_prospect_dir, f"{original_save_name}.json")
        pre_restore_dir = os.path.join(self.backup_dir, original_save_name, "pre_restore_backup")
        pre_restore_backup_path = os.path.join(pre_restore_dir, f"{original_save_name}.json")

        try:
            if action == "overwrite":
                if os.path.exists(pre_restore_backup_path):
                    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                    archived = os.path.join(self.backup_dir, original_save_name, f"{original_save_name}_Original_Pre_Restore_{ts}")
                    os.rename(pre_restore_dir, archived)
                msg = f"Overwrote '{original_save_name}.json' with restore session progress."
            elif action in ("save_as", "discard"):
                if action == "save_as":
                    if not new_name or not new_name.strip():
                        return False, "New save name cannot be empty."
                    clean_new = new_name.strip()
                    dest_json_path = os.path.join(local_prospect_dir, f"{clean_new}.json")
                    if os.path.exists(dest_json_path):
                        return False, "A save with that name already exists."
                    try:
                        with open(current_json_path, "r", encoding="utf-8-sig") as f:
                            save_data = json.load(f)
                        if "ProspectID" in save_data:
                            save_data["ProspectID"] = clean_new
                        with open(dest_json_path, "w", encoding="utf-8") as f:
                            json.dump(save_data, f)
                    except Exception:
                        shutil.copy2(current_json_path, dest_json_path)
                    msg = f"Saved progress as new prospect '{clean_new}.json'."
                else:
                    msg = "Discarded restore session changes and reverted to original save."

                if os.path.exists(pre_restore_backup_path):
                    shutil.copy2(pre_restore_backup_path, current_json_path)
                if os.path.exists(pre_restore_dir):
                    shutil.rmtree(pre_restore_dir)
            else:
                return False, f"Unknown restore action: {action}"

            del h["restore_info"]
            self.save_configs()
            return True, msg
        except Exception as e:
            return False, str(e)

    # ------------------------------------------------------------------
    # Discord Notifications
    # ------------------------------------------------------------------

    def send_discord_notification(self, name: str, message: str) -> None:
        webhook_url = self.hosts.get(name, {}).get("settings", {}).get("discord_webhook", "")
        if not webhook_url:
            return
        data = json.dumps({"content": f"**[IDSM]** {message}"}).encode("utf-8")
        req = urllib.request.Request(
            webhook_url, data=data, headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=5):
                pass
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Host CRUD
    # ------------------------------------------------------------------

    def create_host_slot(self, name: str, save_file_name: str, steam_id: str = "Dedicated Server Saves") -> Tuple[bool, str]:
        clean_name = re.sub(r'[<>:"/\\|?*]', "", name.strip())
        if not clean_name:
            return False, "Instance name cannot be empty."
        if clean_name in self.hosts:
            return False, f"Instance '{clean_name}' already exists."

        try:
            existing_ports = [int(d.get("settings", {}).get("port", 17778)) for d in self.hosts.values()]
            existing_queries = [int(d.get("settings", {}).get("query_port", 27016)) for d in self.hosts.values()]
            next_port = (max(existing_ports) + 1) if existing_ports and max(existing_ports) >= 17778 else 17778
            next_query = (max(existing_queries) + 1) if existing_queries and max(existing_queries) >= 27016 else 27016

            clean_save = (save_file_name or "").strip()
            if clean_save in ("(Create New World In-Game)", "(No .json saves found)"):
                clean_save = ""

            self.hosts[clean_name] = {
                "save_file": clean_save,
                "steam_id": steam_id,
                "start_on_app_load": False,
                "settings": {
                    "session_name": clean_name,
                    "join_password": "",
                    "admin_password": "admin123",
                    "port": next_port,
                    "query_port": next_query,
                    "max_players": 8,
                    "save_freq": 60,
                    "tick_rate": 60,
                    "gc_interval": 60,
                    "shutdown_timer": 300,
                    "respawn_foliage": True,
                    "respawn_rocks": True,
                    "is_public": True,
                    "respawn_freq": 1.0,
                    "allow_non_admins_launch": True,
                    "allow_non_admins_delete": False,
                    "custom_args": "",
                    "discord_webhook": "",
                },
            }
            self._ensure_host_defaults(clean_name)
            self.metrics_history[clean_name] = deque(maxlen=DEFAULT_MAX_HISTORY)
            self.host_locks[clean_name] = threading.Lock()

            self.write_host_specific_configs(clean_name)
            self.save_configs()

            # Build lightweight shared shell immediately (~0 MB, instant!) if Server_Master exists
            if self.is_master_installed():
                ok_shell, msg_shell = self.ensure_shared_instance_shell(clean_name)
                if not ok_shell:
                    return False, msg_shell
                self.link_host_config(clean_name)
                self.verify_live_link(clean_name)

            if not clean_save:
                return True, "Host created (start the server and create your new world in-game)."

            ok_bak, msg_bak = self.create_backup(clean_name)
            if ok_bak:
                return True, "Success"
            return True, f"Host created, note: {msg_bak}"
        except Exception as e:
            return False, str(e)

    def set_host_save_file(self, name: str, save_file_name: str) -> Tuple[bool, str]:
        if name not in self.hosts:
            return False, "Host not found."
        clean_save = (save_file_name or "").strip()
        if clean_save in ("(Create New World In-Game)", "(No .json saves found)"):
            clean_save = ""
        self.hosts[name]["save_file"] = clean_save
        self.write_host_specific_configs(name)
        self.save_configs()
        return True, "Prospect save updated."

    def update_host_settings(self, name: str, new_settings: dict) -> Tuple[bool, str]:
        if name not in self.hosts:
            return False, "Host not found."
        self.hosts[name]["settings"].update(new_settings)
        self.write_host_specific_configs(name)
        self.save_configs()
        return True, "Configuration saved."

    def update_host_name(self, old_name: str, new_settings: dict) -> str:
        """Backwards-compatible wrapper that keeps slot directory stable while updating SessionName."""
        self.update_host_settings(old_name, new_settings)
        return old_name

    def delete_host(self, name: str) -> bool:
        if name not in self.hosts:
            return False
        if name in self.active_processes:
            self.stop_server(name, create_backup_on_stop=False)

        del self.hosts[name]
        self.metrics_history.pop(name, None)
        self.host_locks.pop(name, None)
        self.save_configs()

        host_conf_dir = os.path.join(self.host_configs_dir, name)
        if os.path.exists(host_conf_dir):
            shutil.rmtree(host_conf_dir, ignore_errors=True)

        instance_dir = os.path.join(self.instances_dir, name)
        if os.path.lexists(instance_dir):
            # CRITICAL: Use safe junction-aware deletion so Server_Master and Saves are NEVER touched!
            _safe_rmtree_instance(instance_dir)

        return True

    # ------------------------------------------------------------------
    # Server Config Import & Export (Desktop <-> Unraid Migration)
    # ------------------------------------------------------------------

    def export_host_configs_bytes(self, host_name: Optional[str] = None) -> bytes:
        """Export all host configs (or a single named host) as clean portable JSON bytes."""
        targets = [host_name] if (host_name and host_name in self.hosts) else list(self.hosts.keys())
        payload = {}
        for name in targets:
            clean = {k: v for k, v in self.hosts[name].items() if k not in self.RUNTIME_KEYS and k != "restore_info"}
            payload[name] = clean
        return json.dumps(payload, indent=4).encode("utf-8")

    def _parse_server_settings_ini(self, text: str, fallback_name: str = "Imported Server") -> Tuple[str, dict]:
        """Parse a raw Icarus ServerSettings.ini file into an IDSM host definition."""
        kv: Dict[str, str] = {}
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("[", ";", "#")) or "=" not in line:
                continue
            k, v = line.split("=", 1)
            kv[k.strip().lower()] = v.strip()

        def _as_bool(key: str, default: bool) -> bool:
            val = kv.get(key.lower())
            if val is None:
                return default
            return val.lower() in ("true", "1", "yes")

        def _as_float(key: str, default: float) -> float:
            try:
                return float(kv.get(key.lower(), default))
            except (TypeError, ValueError):
                return default

        def _as_int(key: str, default: int) -> int:
            try:
                return int(float(kv.get(key.lower(), default)))
            except (TypeError, ValueError):
                return default

        session_name = kv.get("sessionname") or fallback_name
        host_name = re.sub(r'[<>:"/\\|?*]', "", session_name).strip() or fallback_name
        save_file = kv.get("loadprospect") or kv.get("lastprospectname") or "Unknown Save"

        existing_ports = [int(d.get("settings", {}).get("port", 17778)) for d in self.hosts.values()]
        existing_queries = [int(d.get("settings", {}).get("query_port", 27016)) for d in self.hosts.values()]
        next_port = (max(existing_ports) + 1) if existing_ports and max(existing_ports) >= 17778 else 17778
        next_query = (max(existing_queries) + 1) if existing_queries and max(existing_queries) >= 27016 else 27016

        host_entry = {
            "save_file": save_file,
            "steam_id": "Dedicated Server Saves",
            "start_on_app_load": False,
            "settings": {
                "session_name": session_name,
                "join_password": kv.get("joinpassword", ""),
                "admin_password": kv.get("adminpassword", "admin123"),
                "port": next_port,
                "query_port": next_query,
                "max_players": max(1, min(8, _as_int("maxplayers", 8))),
                "save_freq": _as_float("gamesavefrequency", 60.0),
                "tick_rate": 60,
                "gc_interval": 60,
                "shutdown_timer": _as_int("shutdownifemptyfor", _as_int("shutdownifnotjoinedfor", 300)),
                "respawn_foliage": _as_bool("fiberfoliagerespawn", _as_bool("brespawnfoliage", True)),
                "respawn_rocks": _as_bool("largestonesrespawn", _as_bool("brespawnrocks", True)),
                "respawn_freq": _as_float("respawnfrequencymultiplier", 1.0),
                "allow_non_admins_launch": _as_bool("allownonadminstolaunchprospects", True),
                "allow_non_admins_delete": _as_bool("allownonadminstodeleteprospects", False),
                "is_public": True,
                "custom_args": "",
                "discord_webhook": "",
            },
        }
        return host_name, host_entry

    def import_server_config_file(
        self,
        filename: str,
        content_bytes: bytes,
        overwrite_existing: bool = False,
        target_steam_id: Optional[str] = None,
    ) -> Tuple[bool, str, dict]:
        """
        Import pre-existing server configuration(s) from either:
          - An IDSM host_configs.json (one or multiple instances)
          - A raw Icarus ServerSettings.ini file
        Automatically adapts Windows Steam IDs to Dedicated Server Saves on Linux/Docker.
        """
        lower_name = (os.path.basename(filename) or "").lower()
        try:
            text = content_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as e:
            return False, f"File must be UTF-8 text (.json or .ini): {e}", {}

        incoming_hosts: Dict[str, dict] = {}
        if lower_name.endswith(".ini") or "[/script/icarus." in text.lower():
            base_fallback = os.path.splitext(os.path.basename(filename))[0] or "Imported Server"
            if base_fallback.lower() == "serversettings":
                base_fallback = "Imported Server"
            h_name, h_entry = self._parse_server_settings_ini(text, fallback_name=base_fallback)
            incoming_hosts[h_name] = h_entry
        elif lower_name.endswith(".json"):
            try:
                parsed = json.loads(text)
            except Exception as e:
                return False, f"Invalid JSON config file: {e}", {}
            if not isinstance(parsed, dict) or not parsed:
                return False, "JSON file does not contain any server instance definitions.", {}
            # Detect accidental Prospect save upload vs host_configs.json
            if "ProspectID" in parsed or "ProspectInfo" in parsed:
                return False, "That looks like a world Prospect save (.json), not a server config. Upload world saves in the 'Prospect Saves' tab instead!", {}
            for raw_name, raw_val in parsed.items():
                if not isinstance(raw_val, dict):
                    continue
                if "settings" not in raw_val and "save_file" not in raw_val:
                    continue
                clean_name = re.sub(r'[<>:"/\\|?*]', "", str(raw_name).strip())
                if clean_name:
                    incoming_hosts[clean_name] = raw_val
            if not incoming_hosts:
                return False, "No valid IDSM server configs found in this JSON file.", {}
        else:
            return False, "Unsupported file type. Upload a host_configs.json or ServerSettings.ini file.", {}

        imported: List[str] = []
        skipped: List[str] = []
        missing_saves: List[str] = []
        available_steam_users = set(self.get_steam_users())

        for name, raw_data in incoming_hosts.items():
            if name in self.hosts:
                if name in self.active_processes:
                    skipped.append(f"{name} (running)")
                    continue
                if not overwrite_existing:
                    skipped.append(f"{name} (already exists)")
                    continue

            # Normalize steam_id cleanly across Windows Desktop <-> Unraid Docker
            raw_sid = target_steam_id or raw_data.get("steam_id") or "Dedicated Server Saves"
            if not IS_WINDOWS or raw_sid not in available_steam_users:
                resolved_sid = "Dedicated Server Saves"
            else:
                resolved_sid = raw_sid

            entry = {
                "save_file": raw_data.get("save_file") or "Unknown Save",
                "steam_id": resolved_sid,
                "start_on_app_load": bool(raw_data.get("start_on_app_load", False)),
                "settings": dict(raw_data.get("settings") or {}),
            }

            self.hosts[name] = entry
            self._ensure_host_defaults(name)
            self.metrics_history.setdefault(name, deque(maxlen=DEFAULT_MAX_HISTORY))
            self.host_locks.setdefault(name, threading.Lock())
            self.write_host_specific_configs(name)

            if self.is_master_installed():
                self.ensure_shared_instance_shell(name)
                self.link_host_config(name)
                self.verify_live_link(name)

            save_name = self.hosts[name]["save_file"]
            if save_name and save_name != "Unknown Save":
                if not self.get_save_file_path(save_name, resolved_sid):
                    missing_saves.append(f"{save_name}.json")
            imported.append(name)

        self.save_configs()

        if not imported:
            return False, f"No configs imported. Skipped: {', '.join(skipped)}.", {"imported": [], "skipped": skipped, "missing_saves": []}

        msg = f"Imported {len(imported)} server config(s): {', '.join(imported)}."
        if skipped:
            msg += f" Skipped: {', '.join(skipped)}."
        if missing_saves:
            unique_missing = sorted(set(missing_saves))
            msg += f"\nUpload missing world save(s) in Prospect Saves: {', '.join(unique_missing)}"

        return True, msg, {"imported": imported, "skipped": skipped, "missing_saves": sorted(set(missing_saves))}

    # ------------------------------------------------------------------
    # Windows Desktop Helpers
    # ------------------------------------------------------------------

    def toggle_windows_startup(self, enable: bool) -> Tuple[bool, str]:
        if not IS_WINDOWS:
            return False, "Windows startup toggle is only supported on Windows."

        startup_dir = os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup")
        bat_path = os.path.join(startup_dir, "IDSM_Startup.bat")
        try:
            if enable:
                if getattr(sys, "frozen", False):
                    exe_path = f'"{sys.executable}"'
                else:
                    entry = os.path.join(self.app_dir, "app.py")
                    exe_path = f'"{sys.executable}" "{entry}"'
                with open(bat_path, "w", encoding="utf-8") as f:
                    f.write(f'@echo off\ncd /d "{self.app_dir}"\nstart "" {exe_path}\n')
                return True, "Windows startup enabled."
            else:
                if os.path.exists(bat_path):
                    os.remove(bat_path)
                return True, "Windows startup disabled."
        except Exception as e:
            return False, f"Failed to modify Windows startup: {e}"

    def is_windows_startup_enabled(self) -> bool:
        if not IS_WINDOWS:
            return False
        startup_dir = os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup")
        return os.path.exists(os.path.join(startup_dir, "IDSM_Startup.bat"))

    def open_folder_native(self, path: str) -> Tuple[bool, str]:
        if not IS_WINDOWS:
            return False, f"Directory path: {path}"
        if not os.path.exists(path):
            os.makedirs(path, exist_ok=True)
        try:
            os.startfile(path)
            return True, "Opened in Explorer."
        except Exception as e:
            return False, str(e)

    # ------------------------------------------------------------------
    # Legacy Upgrade Cleanup & Storage Optimizer
    # ------------------------------------------------------------------

    def _safe_dir_size_bytes(self, root_dir: str) -> int:
        """Compute size of real files under root_dir WITHOUT traversing junctions/symlinks."""
        if not os.path.lexists(root_dir):
            return 0
        if _is_link_or_junction(root_dir):
            return 0
        if os.path.isfile(root_dir):
            try:
                return os.lstat(root_dir).st_size
            except OSError:
                return 0
        total = 0
        for current_root, dirs, files in os.walk(root_dir, topdown=True, followlinks=False):
            dirs[:] = [d for d in dirs if not _is_link_or_junction(os.path.join(current_root, d))]
            for f in files:
                full = os.path.join(current_root, f)
                try:
                    st = os.lstat(full)
                    if st.st_nlink <= 1:
                        total += st.st_size
                except OSError:
                    pass
        return total

    def scan_legacy_cleanup(self) -> dict:
        """
        Scan for leftover files from older IDSM versions (v1/v2 PowerShell scripts,
        duplicate root-level ~10.6 GB server installs, unoptimized cloned instances,
        and orphaned instance/config folders). Never touches user saves or backups.
        """
        current_exe = os.path.abspath(sys.executable) if getattr(sys, "frozen", False) else ""

        # 1. Legacy v1/v2 scripts, temp files & old executables
        legacy_script_items = []
        legacy_script_bytes = 0
        legacy_exact = {
            "Create_New_Server.bat",
            "IcarusDS_Generator.ps1",
            "IDSMv1.exe",
            "IcarusDS_Manager.exe",
            "Icarus_Manager_v3.exe",
            "Icarus Dedicated Server Tool.exe",
            "update_script.txt",
            "silent_master_update.txt",
        }
        if os.path.isdir(self.app_dir):
            for fname in sorted(os.listdir(self.app_dir)):
                full = os.path.join(self.app_dir, fname)
                if not os.path.isfile(full):
                    continue
                if current_exe and os.path.abspath(full).lower() == current_exe.lower():
                    continue
                is_legacy_ps1 = (fname.startswith("Start_") or fname.startswith("STOP_")) and fname.lower().endswith(".ps1")
                is_temp_upd = fname.startswith("silent_update_") and fname.lower().endswith(".txt")
                is_legacy_readme = False
                if fname == "README.md":
                    try:
                        with open(full, "r", encoding="utf-8", errors="ignore") as rf:
                            head = rf.read(200)
                        if "IcarusDS v2.0" in head or "IcarusDS_Generator.ps1" in head:
                            is_legacy_readme = True
                    except OSError:
                        pass

                if fname in legacy_exact or is_legacy_ps1 or is_temp_upd or is_legacy_readme:
                    sz = self._safe_dir_size_bytes(full)
                    legacy_script_bytes += sz
                    legacy_script_items.append({"name": fname, "path": full, "size_mb": round(sz / (1024 * 1024), 2)})

        # 2. Duplicate root-level Icarus install (ONLY if Server_Master is verified installed!)
        root_install_items = []
        root_install_bytes = 0
        if self.is_master_installed():
            root_candidates = [
                "Engine",
                "Icarus",
                "steamapps",
                "IcarusServer.exe",
                "Manifest_DebugFiles_Win64.txt",
                "Manifest_NonUFSFiles_Win64.txt",
            ]
            for entry in root_candidates:
                full = os.path.join(self.server_dir, entry)
                if os.path.lexists(full):
                    # Ensure we never confuse Server_Master itself
                    if os.path.abspath(full) == os.path.abspath(self.master_dir):
                        continue
                    sz = self._safe_dir_size_bytes(full)
                    root_install_bytes += sz
                    root_install_items.append({"name": entry, "path": full, "size_mb": round(sz / (1024 * 1024), 2)})

        # 3. Unoptimized legacy cloned instances (still have full copies or 1.1 GB .pdb)
        opt_items = []
        opt_bytes = 0
        opt_blocked_running = []
        if self.is_master_installed():
            for name in sorted(self.hosts.keys()):
                inst_dir = os.path.join(self.instances_dir, name)
                if not os.path.isdir(inst_dir):
                    continue
                reclaimable = 0
                reasons = []
                for rel in ("Engine", os.path.join("Icarus", "Content"), os.path.join("Icarus", "Plugins"), os.path.join("Icarus", "Config")):
                    sub = os.path.join(inst_dir, rel)
                    if os.path.lexists(sub) and not _is_link_or_junction(sub):
                        reclaimable += self._safe_dir_size_bytes(sub)
                        reasons.append(rel)

                win64_dir = os.path.join(inst_dir, "Icarus", "Binaries", "Win64")
                master_win64 = os.path.join(self.master_dir, "Icarus", "Binaries", "Win64")
                if os.path.isdir(win64_dir):
                    for fn in os.listdir(win64_dir):
                        fp = os.path.join(win64_dir, fn)
                        if not os.path.isfile(fp):
                            continue
                        if fn.lower().endswith(".pdb"):
                            reclaimable += self._safe_dir_size_bytes(fp)
                            reasons.append("debug .pdb")
                        else:
                            mp = os.path.join(master_win64, fn)
                            if os.path.isfile(mp):
                                try:
                                    if os.stat(fp).st_ino != os.stat(mp).st_ino:
                                        reclaimable += self._safe_dir_size_bytes(fp)
                                        if "duplicate binaries" not in reasons:
                                            reasons.append("duplicate binaries")
                                except OSError:
                                    pass

                if reclaimable > 0:
                    if name in self.active_processes:
                        opt_blocked_running.append(name)
                    else:
                        opt_bytes += reclaimable
                        opt_items.append(
                            {
                                "name": name,
                                "path": inst_dir,
                                "size_mb": round(reclaimable / (1024 * 1024), 2),
                                "reasons": reasons,
                            }
                        )

        # 4. Orphaned instance & config folders (not referenced by any host in host_configs.json)
        orphan_items = []
        orphan_bytes = 0
        if os.path.isdir(self.instances_dir):
            for entry in sorted(os.listdir(self.instances_dir)):
                full = os.path.join(self.instances_dir, entry)
                if entry not in self.hosts and os.path.lexists(full):
                    sz = self._safe_dir_size_bytes(full)
                    orphan_bytes += sz
                    orphan_items.append({"name": f"Server_Instances/{entry}", "path": full, "size_mb": round(sz / (1024 * 1024), 2)})
        if os.path.isdir(self.host_configs_dir):
            for entry in sorted(os.listdir(self.host_configs_dir)):
                full = os.path.join(self.host_configs_dir, entry)
                if entry not in self.hosts and os.path.lexists(full):
                    sz = self._safe_dir_size_bytes(full)
                    orphan_bytes += sz
                    orphan_items.append({"name": f"Host_Configs/{entry}", "path": full, "size_mb": round(sz / (1024 * 1024), 2)})

        categories = {
            "legacy_root_install": {
                "title": "Duplicate Root Server Install",
                "description": "Old v2.0 root-level Engine/Icarus files replaced by Server_Master (saves & junctions stay safe).",
                "items": root_install_items,
                "size_mb": round(root_install_bytes / (1024 * 1024), 2),
            },
            "optimize_instances": {
                "title": "Optimize Legacy Cloned Instances",
                "description": "Converts old copied instance files and leftover .pdb debug symbols to shared storage.",
                "items": opt_items,
                "size_mb": round(opt_bytes / (1024 * 1024), 2),
                "blocked_running": opt_blocked_running,
            },
            "orphaned_instances": {
                "title": "Orphaned Instance & Config Folders",
                "description": "Leftover instance or config folders not linked to any active host in IDSM.",
                "items": orphan_items,
                "size_mb": round(orphan_bytes / (1024 * 1024), 2),
            },
            "legacy_scripts": {
                "title": "Old IDSM v1/v2 Scripts & Executables",
                "description": "Retired PowerShell/batch scripts, temp SteamCMD scripts, and old v1/v2 executables.",
                "items": legacy_script_items,
                "size_mb": round(legacy_script_bytes / (1024 * 1024), 2),
            },
        }
        total_mb = round(sum(c["size_mb"] for c in categories.values()), 2)
        total_items = sum(len(c["items"]) for c in categories.values())
        return {
            "categories": categories,
            "total_mb": total_mb,
            "total_items": total_items,
        }

    def run_legacy_cleanup(self, selected_categories: List[str]) -> Tuple[bool, str, dict]:
        """
        Safely execute cleanup for the requested category keys.
        Always preserves real .json saves and uses junction-safe deletion so target
        folders (e.g. AppData Local Icarus Prospects) are NEVER modified or deleted.
        """
        scan = self.scan_legacy_cleanup()
        cats = scan["categories"]
        removed_count = 0
        reclaimed_mb = 0.0
        errors = []

        # 1. Duplicate root-level Icarus install
        if "legacy_root_install" in selected_categories:
            root_icarus_pros = os.path.join(
                self.server_dir, "Icarus", "Saved", "PlayerData", "DedicatedServer", "Prospects"
            )
            # Safety net: if root Prospects is a REAL folder (not a junction/symlink), preserve any unique .json saves first
            if os.path.isdir(root_icarus_pros) and not _is_link_or_junction(root_icarus_pros):
                os.makedirs(self.dedicated_saves_dir, exist_ok=True)
                for fn in os.listdir(root_icarus_pros):
                    if fn.lower().endswith(".json"):
                        src = os.path.join(root_icarus_pros, fn)
                        dst = os.path.join(self.dedicated_saves_dir, fn)
                        if os.path.isfile(src) and not os.path.exists(dst):
                            try:
                                shutil.copy2(src, dst)
                            except OSError:
                                pass

            for item in cats["legacy_root_install"]["items"]:
                try:
                    p = item["path"]
                    if os.path.isdir(p) or _is_link_or_junction(p):
                        _safe_rmtree_instance(p)
                    elif os.path.lexists(p):
                        os.unlink(p)
                    removed_count += 1
                    reclaimed_mb += item["size_mb"]
                except Exception as e:
                    errors.append(f"{item['name']}: {e}")

        # 2. Optimize legacy cloned instances
        if "optimize_instances" in selected_categories:
            for item in cats["optimize_instances"]["items"]:
                name = item["name"]
                if name in self.active_processes:
                    errors.append(f"{name}: skipped (currently running)")
                    continue
                ok, msg = self.ensure_shared_instance_shell(name)
                if ok:
                    removed_count += 1
                    reclaimed_mb += item["size_mb"]
                else:
                    errors.append(f"{name}: {msg}")

        # 3. Orphaned instance & config folders
        if "orphaned_instances" in selected_categories:
            for item in cats["orphaned_instances"]["items"]:
                try:
                    p = item["path"]
                    if os.path.isdir(p) or _is_link_or_junction(p):
                        _safe_rmtree_instance(p)
                    elif os.path.lexists(p):
                        os.unlink(p)
                    removed_count += 1
                    reclaimed_mb += item["size_mb"]
                except Exception as e:
                    errors.append(f"{item['name']}: {e}")

        # 4. Old v1/v2 scripts & executables
        if "legacy_scripts" in selected_categories:
            for item in cats["legacy_scripts"]["items"]:
                try:
                    p = item["path"]
                    if os.path.lexists(p):
                        os.unlink(p)
                    removed_count += 1
                    reclaimed_mb += item["size_mb"]
                except Exception as e:
                    errors.append(f"{item['name']}: {e}")

        reclaimed_mb = round(reclaimed_mb, 2)
        summary = f"Cleaned {removed_count} item(s) and reclaimed {reclaimed_mb / 1024:.2f} GB." if reclaimed_mb >= 1024 else f"Cleaned {removed_count} item(s) and reclaimed {reclaimed_mb:.1f} MB."
        if errors:
            summary += f" ({len(errors)} warning(s))"
        return len(errors) == 0, summary, {"removed": removed_count, "reclaimed_mb": reclaimed_mb, "errors": errors}

    def shutdown(self) -> None:
        self._stop_event.set()
        if self.active_processes:
            self.stop_all_servers(create_backup_on_stop=True)
