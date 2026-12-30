import os
import sys
import io
import json
import urllib.parse
import importlib.util
import socket
import signal
import shutil
import secrets
import argparse
import threading
import subprocess
import webbrowser
import time
from typing import Dict, List, Optional


# PyInstaller --windowed sets sys.stdout and sys.stderr to None on Windows,
# which crashes uvicorn's logging formatter (sys.stdout.isatty()).
class _SafeNullStream(io.TextIOBase):
    def write(self, s):
        return len(s) if s else 0

    def flush(self):
        pass

    def isatty(self):
        return False


if sys.stdout is None:
    sys.stdout = _SafeNullStream()
if sys.stderr is None:
    sys.stderr = _SafeNullStream()

from fastapi import Request
from fastapi.responses import JSONResponse
from nicegui import app, ui

from manager_engine import IS_DOCKER, IS_WINDOWS, ServerManager

# Global shared engine instance
manager = ServerManager()

# Per-session upload tokens for authenticated folder uploads
_upload_tokens: set[str] = set()


@app.post("/api/import-backups/{host_name}")
async def api_import_backups(host_name: str, request: Request):
    token = request.headers.get("X-IDSM-Token", "")
    if token not in _upload_tokens:
        return JSONResponse({"ok": False, "message": "Unauthorized session."}, status_code=403)

    decoded_host = urllib.parse.unquote(host_name)
    form = await request.form()
    files = form.getlist("files")
    paths = form.getlist("paths")

    entries = []
    for idx, f in enumerate(files):
        if not hasattr(f, "read"):
            continue
        rel = str(paths[idx]) if idx < len(paths) and paths[idx] else getattr(f, "filename", "backup.json")
        raw = await f.read()
        entries.append((rel, raw))

    ok, msg, details = manager.import_backups_for_host(decoded_host, entries)
    return JSONResponse({"ok": ok, "message": msg, "details": details})

# Runtime mode & connected desktop client tracking
_runtime_state = {
    "web_mode": False,
    "desktop_url": "",
    "exiting": False,
    "close_prompt_active": False,
    "connected_clients": set(),
}


def _get_active_server_names() -> list[str]:
    busy_states = {"Starting...", "Ready", "Running", "Saving...", "Stopping...", "Updating..."}
    active = set(manager.active_processes.keys())
    for name, data in manager.hosts.items():
        if data.get("status") in busy_states:
            active.add(name)
    return sorted(active)


def _show_windows_active_servers_prompt(active_names: list[str]) -> bool:
    """
    Native Windows topmost confirmation dialog shown if the desktop app window is
    closed while servers are still active.
    Returns True if user chose YES (stop all & exit), False if NO (reopen window).
    """
    import ctypes

    bullet_list = "\n".join(f"  \u2022 {n}" for n in active_names)
    msg = (
        f"The following Icarus server instance(s) are still running:\n\n"
        f"{bullet_list}\n\n"
        f"\u2022 Click YES to gracefully back up, stop all servers, and close IDSM.\n"
        f"\u2022 Click NO to reopen the IDSM window and keep your servers running."
    )
    # MB_YESNO (0x4) | MB_ICONWARNING (0x30) | MB_SYSTEMMODAL (0x1000) | MB_SETFOREGROUND (0x10000) | MB_TOPMOST (0x40000)
    flags = 0x00000004 | 0x00000030 | 0x00001000 | 0x00010000 | 0x00040000
    result = ctypes.windll.user32.MessageBoxW(0, msg, "IDSM — Active Servers Running", flags)
    return result == 6  # IDYES


def _on_client_connect(client) -> None:
    _runtime_state["connected_clients"].add(client.id)


def _on_client_disconnect(client) -> None:
    _runtime_state["connected_clients"].discard(client.id)
    if _runtime_state["web_mode"] or _runtime_state["exiting"] or not IS_WINDOWS:
        return
    if _runtime_state["connected_clients"]:
        return

    def _grace_check():
        # Short grace period so F5 page reloads never trigger shutdown
        time.sleep(2.5)
        if _runtime_state["exiting"] or _runtime_state["connected_clients"]:
            return

        active = _get_active_server_names()
        if not active:
            _runtime_state["exiting"] = True
            manager.shutdown()
            os._exit(0)

        if _runtime_state["close_prompt_active"]:
            return
        _runtime_state["close_prompt_active"] = True
        try:
            stop_and_exit = _show_windows_active_servers_prompt(active)
        finally:
            _runtime_state["close_prompt_active"] = False

        if _runtime_state["connected_clients"]:
            return

        if stop_and_exit:
            _runtime_state["exiting"] = True
            manager.shutdown()
            os._exit(0)
        elif _runtime_state["desktop_url"]:
            _launch_windows_app_window(_runtime_state["desktop_url"], delay=0.1)

    threading.Thread(target=_grace_check, daemon=True).start()

# Persistent storage secret for session auth cookies
def _get_storage_secret() -> str:
    sec = manager.app_settings.get("storage_secret")
    if not sec:
        sec = secrets.token_hex(32)
        manager.app_settings["storage_secret"] = sec
        manager.save_app_settings()
    return sec


STORAGE_SECRET = _get_storage_secret()

# Custom CSS for UniFi Site Manager look & feel (both Light and Dark modes)
UNIFI_CSS = """
<style>
  @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');

  :root {
    --idsm-accent: #006FFF;
    --idsm-accent-hover: #005CE6;
    --idsm-bg: #F5F7FA;
    --idsm-surface: #FFFFFF;
    --idsm-surface-muted: #F8FAFC;
    --idsm-border: #E2E8F0;
    --idsm-text: #0F172A;
    --idsm-text-muted: #64748B;
    --idsm-rail-bg: #FFFFFF;
    --idsm-bar-empty: #E2E8F0;
  }

  body.body--dark {
    --idsm-bg: #0D1017;
    --idsm-surface: #151A24;
    --idsm-surface-muted: #1B2230;
    --idsm-border: #252E3F;
    --idsm-text: #F1F5F9;
    --idsm-text-muted: #94A3B8;
    --idsm-rail-bg: #11151E;
    --idsm-bar-empty: #242D3D;
  }

  body {
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif !important;
    background-color: var(--idsm-bg) !important;
    color: var(--idsm-text) !important;
  }

  .idsm-surface {
    background-color: var(--idsm-surface) !important;
    border: 1px solid var(--idsm-border) !important;
  }

  .idsm-surface-muted {
    background-color: var(--idsm-surface-muted) !important;
    border: 1px solid var(--idsm-border) !important;
  }

  .idsm-rail {
    background-color: var(--idsm-rail-bg) !important;
    border-right: 1px solid var(--idsm-border) !important;
  }

  .idsm-topbar {
    background-color: var(--idsm-surface) !important;
    border-bottom: 1px solid var(--idsm-border) !important;
  }

  .idsm-site-card {
    background-color: var(--idsm-surface) !important;
    border: 1px solid var(--idsm-border) !important;
    border-radius: 12px !important;
    transition: transform 0.16s ease, box-shadow 0.16s ease, border-color 0.16s ease;
    cursor: pointer;
  }

  .idsm-site-card:hover {
    border-color: var(--idsm-accent) !important;
    box-shadow: 0 8px 24px rgba(0, 111, 255, 0.10);
    transform: translateY(-1px);
  }

  .idsm-muted {
    color: var(--idsm-text-muted) !important;
  }

  .idsm-nav-btn {
    width: 42px;
    height: 42px;
    border-radius: 10px;
    transition: background-color 0.15s ease, color 0.15s ease;
  }

  .idsm-nav-active {
    background-color: rgba(0, 111, 255, 0.14) !important;
    color: #006FFF !important;
  }

  .idsm-timeline {
    display: flex;
    gap: 2px;
    height: 10px;
    width: 100%;
    border-radius: 4px;
    overflow: hidden;
  }

  .idsm-seg {
    flex: 1;
    height: 100%;
    border-radius: 1px;
    transition: background-color 0.25s ease;
  }

  .idsm-console {
    background-color: #0B0F17 !important;
    color: #CBD5E1 !important;
    font-family: 'JetBrains Mono', 'Cascadia Code', Consolas, monospace !important;
    font-size: 12px !important;
    line-height: 1.45 !important;
    border: 1px solid #1E293B !important;
    border-radius: 8px !important;
    padding: 12px !important;
    white-space: pre-wrap;
    overflow-y: auto;
  }

  .q-drawer {
    background-color: var(--idsm-surface) !important;
    color: var(--idsm-text) !important;
  }
</style>
"""


def _status_meta(status: str) -> tuple[str, str, str]:
    """Return (dot_hex, badge_classes, label) for a server status."""
    mapping = {
        "Ready": ("#22C55E", "bg-emerald-500/15 text-emerald-500", "Ready"),
        "Running": ("#22C55E", "bg-emerald-500/15 text-emerald-500", "Ready"),
        "Starting...": ("#F59E0B", "bg-amber-500/15 text-amber-500", "Starting..."),
        "Stopping...": ("#F59E0B", "bg-amber-500/15 text-amber-500", "Stopping..."),
        "Saving...": ("#3B82F6", "bg-blue-500/15 text-blue-500", "Saving..."),
        "Updating...": ("#8B5CF6", "bg-violet-500/15 text-violet-500", "Updating..."),
        "Crashed": ("#EF4444", "bg-rose-500/15 text-rose-500", "Crashed"),
    }
    return mapping.get(status, ("#94A3B8", "bg-slate-500/15 text-slate-400", status or "Offline"))


def _build_timeline_html(host_name: str, current_status: str) -> str:
    """Render a sleek UniFi-style 36-segment uptime/health timeline bar."""
    hist = list(manager.metrics_history.get(host_name, []))
    total_segs = 36
    pad = max(0, total_segs - len(hist))

    color_map = {
        "Ready": "#22C55E",
        "Running": "#22C55E",
        "Starting...": "#F59E0B",
        "Stopping...": "#F59E0B",
        "Saving...": "#3B82F6",
        "Updating...": "#8B5CF6",
        "Crashed": "#EF4444",
    }

    segs = []
    for _ in range(pad):
        segs.append('<div class="idsm-seg" style="background: var(--idsm-bar-empty);"></div>')

    if not hist:
        # Show subtle flat indicator for current state
        c = color_map.get(current_status, "var(--idsm-bar-empty)")
        segs[-1] = f'<div class="idsm-seg" style="background: {c};"></div>'
    else:
        for sample in hist[-total_segs:]:
            c = color_map.get(sample.get("status", "Offline"), "var(--idsm-bar-empty)")
            segs.append(f'<div class="idsm-seg" style="background: {c};"></div>')

    return f'<div class="idsm-timeline">{"".join(segs)}</div>'


def _copy_to_clipboard(text: str, label: str = "Copied") -> None:
    if not text:
        ui.notify("Nothing to copy.", type="warning")
        return
    js_text = json.dumps(text)
    ui.run_javascript(f"""
    (function() {{
        const val = {js_text};
        if (navigator.clipboard && window.isSecureContext) {{
            navigator.clipboard.writeText(val).catch(function() {{
                const ta = document.createElement('textarea');
                ta.value = val;
                ta.style.position = 'fixed';
                ta.style.opacity = '0';
                document.body.appendChild(ta);
                ta.focus();
                ta.select();
                try {{ document.execCommand('copy'); }} catch (e) {{}}
                document.body.removeChild(ta);
            }});
        }} else {{
            const ta = document.createElement('textarea');
            ta.value = val;
            ta.style.position = 'fixed';
            ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.focus();
            ta.select();
            try {{ document.execCommand('copy'); }} catch (e) {{}}
            document.body.removeChild(ta);
        }}
    }})();
    """)
    ui.notify(f"{label}: {text}", type="positive", timeout=2200)


# ----------------------------------------------------------------------
# Auto-Start Background Trigger (runs once per server lifetime)
# ----------------------------------------------------------------------
_autostart_triggered = False


def _trigger_autostart_once() -> None:
    global _autostart_triggered
    if _autostart_triggered:
        return
    _autostart_triggered = True
    threading.Thread(target=manager.run_startup_update_and_autostart, daemon=True).start()


# ----------------------------------------------------------------------
# Main NiceGUI Page
# ----------------------------------------------------------------------
@ui.page("/")
def main_page(request: Request):
    # In Docker bridge mode, detect the real host LAN IP from the browser's Host header
    # (instead of Docker's internal 172.17.x.x bridge IP)
    if IS_DOCKER and not os.environ.get("HOST_IP"):
        req_host = (request.url.hostname or "").strip()
        if req_host and req_host not in ("localhost", "127.0.0.1") and not req_host.startswith("100."):
            if not manager.detected_host_ip or req_host.replace(".", "").isdigit():
                manager.detected_host_ip = req_host

    ui.add_head_html(UNIFI_CSS)
    ui.colors(primary="#006FFF", secondary="#1E293B", accent="#006FFF", positive="#22C55E", negative="#EF4444", warning="#F59E0B")

    dark_mode = ui.dark_mode(value=manager.app_settings.get("appearance_mode", "Dark") == "Dark")

    # Optional Dashboard Password / PIN Auth Gate
    if manager.is_dashboard_auth_enabled() and not app.storage.user.get("authenticated", False):
        with ui.column().classes("w-full min-h-screen items-center justify-center p-4"):
            with ui.card().classes("idsm-surface w-full max-w-sm p-6 rounded-2xl shadow-lg"):
                with ui.row().classes("items-center gap-3 mb-4"):
                    with ui.element("div").classes("w-10 h-10 rounded-xl bg-[#006FFF] text-white flex items-center justify-center font-bold text-lg"):
                        ui.label("ID")
                    with ui.column().classes("gap-0"):
                        ui.label("Icarus Server Manager").classes("text-lg font-bold leading-tight")
                        ui.label("Enter dashboard password to continue").classes("text-xs idsm-muted")

                pw_input = ui.input("Password / PIN", password=True, password_toggle_button=True).classes("w-full").props("outlined dense")

                def _attempt_login():
                    if manager.verify_dashboard_password(pw_input.value):
                        app.storage.user["authenticated"] = True
                        ui.navigate.reload()
                    else:
                        ui.notify("Incorrect password.", type="negative")
                        pw_input.value = ""

                pw_input.on("keydown.enter", lambda: _attempt_login())
                ui.button("Unlock Dashboard", on_click=_attempt_login).classes("w-full mt-4 bg-[#006FFF] text-white").props("unelevated no-caps")
        return

    # Per-client session upload token for folder-picker uploads
    client_upload_token = secrets.token_urlsafe(24)
    _upload_tokens.add(client_upload_token)

    # Per-client reactive state
    state = {
        "view": "instances",  # instances | saves | updates | network | settings
        "selected_host": None,
        "selected_tab": "overview",
        "selected_steam_id": manager.get_steam_users()[0],
        "card_refs": {},  # host_name -> dict of UI elements for smooth 1s updates
        "detail_refs": {},  # elements inside open slide-over drawer
        "update_log_box": None,
        "update_progress": None,
        "update_status_lbl": None,
        "js_active_flag": None,
        "exit_dialog_open": False,
        "last_master_installed": manager.is_master_installed(),
        "last_is_updating": bool(manager.update_status.get("is_updating")),
    }

    def open_exit_dialog() -> None:
        if state["exit_dialog_open"]:
            return
        state["exit_dialog_open"] = True
        active = _get_active_server_names()

        with ui.dialog().props("persistent") as qdlg, ui.card().classes("idsm-surface p-5 rounded-xl w-full max-w-md"):
            with ui.row().classes("items-center gap-2"):
                ui.icon("warning_amber" if active else "power_settings_new", size="24px").classes(
                    "text-amber-500" if active else "text-rose-500"
                )
                ui.label("Active Servers Running" if active else "Exit IDSM?").classes("text-base font-bold")

            if active:
                ui.label(
                    "Closing IDSM while servers are running is blocked to prevent orphaned instances. "
                    "Stop all active servers first, or choose 'Stop All & Close' below:"
                ).classes("text-xs idsm-muted mt-1")
                with ui.column().classes("idsm-surface-muted w-full p-2.5 rounded-lg mt-2 gap-1"):
                    for srv_name in active:
                        with ui.row().classes("items-center gap-2"):
                            ui.element("div").classes("w-2 h-2 rounded-full bg-emerald-500")
                            ui.label(srv_name).classes("text-xs font-semibold")
            else:
                ui.label("Close the IDSM desktop app and exit cleanly.").classes("text-xs idsm-muted mt-1")

            status_row = ui.row().classes("items-center gap-2 mt-3 hidden")
            with status_row:
                ui.spinner(size="sm", color="primary")
                ui.label("Gracefully backing up and stopping all active servers...").classes("text-xs text-amber-500 font-medium")

            def _cancel():
                state["exit_dialog_open"] = False
                qdlg.close()

            with ui.row().classes("w-full justify-end gap-2 mt-5"):
                btn_cancel = ui.button("Cancel", on_click=_cancel).props("flat no-caps")

                def _do_quit():
                    btn_cancel.disable()
                    btn_quit.disable()
                    status_row.classes(remove="hidden")
                    _runtime_state["exiting"] = True
                    ui.run_javascript("window.__idsmHasActiveServers = false;")

                    def _shutdown_worker():
                        manager.shutdown()
                        time.sleep(0.3)
                        os._exit(0)

                    threading.Thread(target=_shutdown_worker, daemon=True).start()
                    ui.timer(0.8, lambda: ui.run_javascript("window.close();"), once=True)

                btn_quit = ui.button(
                    "Stop All & Close" if active else "Exit IDSM",
                    color="negative",
                    on_click=_do_quit,
                ).props("unelevated no-caps")

        qdlg.open()

    # Desktop close guard: intercepts top-right X while servers are running
    if IS_WINDOWS and not _runtime_state["web_mode"]:
        ui.add_body_html("""
        <script>
          window.__idsmHasActiveServers = false;
          window.addEventListener('beforeunload', function (e) {
            if (window.__idsmHasActiveServers) {
              emitEvent('idsm_close_attempt');
              e.preventDefault();
              e.returnValue = '';
              return '';
            }
          });
        </script>
        """)
        ui.on("idsm_close_attempt", lambda: open_exit_dialog())

    # --- Helper Actions ---

    def set_view(view_name: str) -> None:
        if state["view"] == "instances" and view_name != "instances":
            state["card_refs"].clear()
        if state["view"] == "updates" and view_name != "updates":
            state["update_log_box"] = None
            state["update_progress"] = None
            state["update_status_lbl"] = None
        state["view"] = view_name
        nav_rail.refresh()
        top_tab_area.refresh()
        main_content.refresh()

    def toggle_theme() -> None:
        new_dark = not dark_mode.value
        dark_mode.value = new_dark
        manager.app_settings["appearance_mode"] = "Dark" if new_dark else "Light"
        manager.save_app_settings()
        nav_rail.refresh()

    def logout() -> None:
        app.storage.user["authenticated"] = False
        ui.navigate.reload()

    def start_instance(name: str) -> None:
        ok, msg = manager.launch_server(name)
        if ok:
            ui.notify(f"Starting '{name}'...", type="positive")
        else:
            ui.notify(msg, type="negative", multi_line=True, timeout=5000)
        if state["selected_host"] == name:
            detail_drawer_content.refresh()

    def stop_instance(name: str) -> None:
        if not manager.save_server(name):
            return
        ui.notify(f"Gracefully stopping '{name}'...", type="warning")

        def _worker():
            is_restore = manager.hosts.get(name, {}).get("restore_info", {}).get("is_restore", False)
            ok, msg = manager.stop_server(name, create_backup_on_stop=not is_restore)
            state.setdefault("pending_notifications", []).append(
                ("positive" if ok else "negative", msg or f"Stopped '{name}'.", name if (ok and is_restore) else None)
            )

        threading.Thread(target=_worker, daemon=True).start()

    def backup_instance_now(name: str, note: str = "") -> None:
        ok, msg = manager.create_backup(name, note=note)
        ui.notify(msg, type="positive" if ok else "negative")
        if state["selected_host"] == name:
            detail_drawer_content.refresh()

    def open_inspector(name: str, tab: str = "overview") -> None:
        if name not in manager.hosts:
            return
        state["selected_host"] = name
        state["selected_tab"] = tab
        detail_drawer_content.refresh()
        detail_drawer.show()

    def close_inspector() -> None:
        state["selected_host"] = None
        state["detail_refs"].clear()
        detail_drawer.hide()

    # --- Dialogs ---

    def open_restore_options_dialog(name: str) -> None:
        with ui.dialog() as dlg, ui.card().classes("idsm-surface w-full max-w-md p-5 rounded-xl"):
            ui.label(f"Restore Session Ended: {name}").classes("text-lg font-bold")
            ui.label("What would you like to do with the world progress from this restore session?").classes("text-sm idsm-muted mt-1")

            def _apply(action: str, new_name: Optional[str] = None):
                ok, msg = manager.handle_restore_shutdown(name, action, new_name)
                ui.notify(msg, type="positive" if ok else "negative")
                dlg.close()
                instances_grid.refresh()
                if state["selected_host"] == name:
                    detail_drawer_content.refresh()

            def _save_as():
                with ui.dialog() as d2, ui.card().classes("idsm-surface w-full max-w-sm p-5 rounded-xl"):
                    ui.label("Save Progress As New Prospect").classes("text-base font-bold")
                    inp = ui.input("New Prospect Name").classes("w-full mt-2").props("outlined dense")
                    with ui.row().classes("w-full justify-end gap-2 mt-4"):
                        ui.button("Cancel", on_click=d2.close).props("flat no-caps")
                        ui.button(
                            "Save As New",
                            on_click=lambda: (d2.close(), _apply("save_as", inp.value)),
                        ).classes("bg-[#006FFF] text-white").props("unelevated no-caps")
                d2.open()

            with ui.row().classes("w-full justify-end gap-2 mt-5 flex-wrap"):
                ui.button("Discard", on_click=lambda: _apply("discard")).props("flat no-caps color=grey")
                ui.button("Save As New...", on_click=_save_as).props("outline no-caps color=primary")
                ui.button("Overwrite Original", on_click=lambda: _apply("overwrite")).props("unelevated no-caps color=negative")
        dlg.open()

    def open_new_instance_dialog(default_tab: str = "create") -> None:
        steam_users = manager.get_steam_users()
        initial_sid = state["selected_steam_id"] if state["selected_steam_id"] in steam_users else steam_users[0]

        with ui.dialog() as dlg, ui.card().classes("idsm-surface w-full max-w-lg p-6 rounded-2xl"):
            with ui.row().classes("items-center justify-between w-full mb-2"):
                ui.label("Add Server Instance").classes("text-lg font-bold")
                ui.button(icon="close", on_click=dlg.close).props("flat round dense")

            with ui.tabs(value=default_tab).classes("w-full mb-3 border-b").style("border-color: var(--idsm-border);").props("dense align=justify active-color=primary indicator-color=primary") as ntabs:
                nt_new = ui.tab("create", label="Create New", icon="add_circle_outline")
                nt_imp = ui.tab("import", label="Import Config", icon="upload_file")

            with ui.tab_panels(ntabs, value=default_tab).classes("w-full bg-transparent p-0"):
                # Tab A: Create New Instance
                with ui.tab_panel(nt_new).classes("p-0"):
                    with ui.column().classes("w-full gap-2.5"):
                        ui.label("Shares core game files with the master server to save disk space, while keeping configs, saves, and logs separate.").classes("text-xs idsm-muted")

                        name_input = ui.input("Instance Name", placeholder="e.g. Olympus-Main").classes("w-full").props("outlined dense")
                        sid_select = ui.select(options=steam_users, value=initial_sid, label="Save Source").classes("w-full").props("outlined dense")

                        NEW_WORLD_OPT = "(Create New World In-Game)"
                        saves = manager.get_available_saves(initial_sid)
                        save_options = saves + [NEW_WORLD_OPT]
                        save_select = ui.select(
                            options=save_options,
                            value=saves[0] if saves else NEW_WORLD_OPT,
                            label="Prospect Save (.json)",
                        ).classes("w-full").props("outlined dense")

                        def _refresh_save_dropdown(select_name: Optional[str] = None):
                            new_saves = manager.get_available_saves(sid_select.value)
                            save_select.options = new_saves + [NEW_WORLD_OPT]
                            if select_name and select_name in new_saves:
                                save_select.value = select_name
                            else:
                                save_select.value = new_saves[0] if new_saves else NEW_WORLD_OPT
                            save_select.update()

                        sid_select.on_value_change(lambda _: _refresh_save_dropdown())

                        async def _upload_new_inst_save(e):
                            try:
                                if hasattr(e, "file"):
                                    fname, raw = e.file.name, await e.file.read()
                                else:
                                    fname, raw = e.name, e.content.read()
                                ok_u, msg_u = manager.import_save_file(fname, raw, sid_select.value)
                                ui.notify(msg_u, type="positive" if ok_u else "negative")
                                if ok_u:
                                    stem = os.path.splitext(os.path.basename(fname))[0]
                                    _refresh_save_dropdown(select_name=stem)
                            except Exception as ex:
                                ui.notify(f"Save upload failed: {ex}", type="negative")

                        ui.upload(
                            label="Have an existing world save? Drop .json file(s) here (optional)",
                            auto_upload=True,
                            multiple=True,
                            on_upload=_upload_new_inst_save,
                        ).props('accept=".json" flat bordered').classes("w-full")

                        def _create():
                            inst_name = (name_input.value or "").strip()
                            chosen_save = "" if save_select.value == NEW_WORLD_OPT else (save_select.value or "")
                            if not inst_name:
                                ui.notify("Please enter an instance name.", type="warning")
                                return
                            ok, msg = manager.create_host_slot(inst_name, chosen_save, sid_select.value)
                            if ok:
                                ui.notify(
                                    f"Instance '{inst_name}' created." if chosen_save else f"Instance '{inst_name}' created — start it and create your new world in-game!",
                                    type="positive",
                                )
                                dlg.close()
                                if state["view"] != "instances":
                                    set_view("instances")
                                else:
                                    instances_grid.refresh()
                            else:
                                ui.notify(msg, type="negative")

                        with ui.row().classes("w-full justify-end gap-2 mt-3"):
                            ui.button("Cancel", on_click=dlg.close).props("flat no-caps")
                            ui.button("Create Instance", icon="add", on_click=_create).classes("bg-[#006FFF] text-white").props("unelevated no-caps")

                # Tab B: Import Pre-Existing Server Config + World Save(s)
                with ui.tab_panel(nt_imp).classes("p-0"):
                    with ui.column().classes("w-full gap-3"):
                        ui.label(
                            "Upload your prospect world save(s) (.json) and your server config (host_configs.json or ServerSettings.ini) "
                            "right here. Windows save paths are automatically adapted for Unraid/Docker."
                        ).classes("text-xs idsm-muted")

                        uploaded_saves_list: List[str] = []
                        uploaded_saves_row = ui.row().classes("w-full gap-1.5 flex-wrap")

                        def _render_uploaded_saves():
                            uploaded_saves_row.clear()
                            if uploaded_saves_list:
                                with uploaded_saves_row:
                                    for sv in uploaded_saves_list:
                                        ui.label(f"✓ {sv}").classes("text-[11px] font-semibold px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-500")

                        # Step 1: Upload Prospect Save File(s)
                        ui.label("1. Prospect World Save(s) (.json — optional)").classes("text-xs font-bold uppercase tracking-wider idsm-muted")

                        async def _handle_import_save_upload(e):
                            try:
                                if hasattr(e, "file"):
                                    fname, raw = e.file.name, await e.file.read()
                                else:
                                    fname, raw = e.name, e.content.read()
                                ok_s, msg_s = manager.import_save_file(fname, raw, "Dedicated Server Saves")
                                ui.notify(msg_s, type="positive" if ok_s else "negative")
                                if ok_s:
                                    if fname not in uploaded_saves_list:
                                        uploaded_saves_list.append(fname)
                                    _render_uploaded_saves()
                            except Exception as ex:
                                ui.notify(f"Save upload failed: {ex}", type="negative")

                        ui.upload(
                            label="Drop world save .json file(s) here (e.g. MyWorld.json)",
                            auto_upload=True,
                            multiple=True,
                            on_upload=_handle_import_save_upload,
                        ).props('accept=".json" flat bordered').classes("w-full")

                        # Step 2: Upload Server Config (.json or .ini)
                        ui.label("2. Server Config (host_configs.json or ServerSettings.ini)").classes("text-xs font-bold uppercase tracking-wider idsm-muted")
                        sw_overwrite = ui.switch("Overwrite existing instances with the same name", value=False).props("color=primary dense")

                        async def _handle_cfg_upload(e):
                            try:
                                if hasattr(e, "file"):
                                    fname = e.file.name
                                    content = await e.file.read()
                                else:
                                    fname = e.name
                                    content = e.content.read()

                                # Smart auto-detect: if a Prospect world save .json is dropped here, import it as a save seamlessly!
                                if fname.lower().endswith(".json"):
                                    try:
                                        parsed_peek = json.loads(content.decode("utf-8-sig"))
                                        if isinstance(parsed_peek, dict) and ("ProspectID" in parsed_peek or "ProspectInfo" in parsed_peek):
                                            ok_s, msg_s = manager.import_save_file(fname, content, "Dedicated Server Saves")
                                            ui.notify(f"Detected world save — {msg_s}", type="positive" if ok_s else "negative")
                                            if ok_s and fname not in uploaded_saves_list:
                                                uploaded_saves_list.append(fname)
                                                _render_uploaded_saves()
                                            return
                                    except Exception:
                                        pass

                                ok, msg, _ = manager.import_server_config_file(
                                    fname,
                                    content,
                                    overwrite_existing=bool(sw_overwrite.value),
                                )
                                ui.notify(msg, type="positive" if ok else "negative", multi_line=True, timeout=7000)
                                if ok:
                                    if state["view"] != "instances":
                                        set_view("instances")
                                    else:
                                        instances_grid.refresh()
                            except Exception as ex:
                                ui.notify(f"Import failed: {ex}", type="negative")

                        ui.upload(
                            label="Drop host_configs.json or ServerSettings.ini here",
                            auto_upload=True,
                            multiple=True,
                            on_upload=_handle_cfg_upload,
                        ).props('accept=".json,.ini" flat bordered').classes("w-full")

                        with ui.row().classes("w-full justify-end mt-1"):
                            ui.button("Done", on_click=dlg.close).classes("bg-[#006FFF] text-white").props("unelevated dense no-caps")
        dlg.open()

    def trigger_master_update(force_stop: bool = False) -> None:
        if manager.update_status.get("is_updating"):
            ui.notify("An update is already running.", type="info")
            return
        if manager.active_processes and not force_stop:
            ui.notify("Stop active servers first, or click 'Force Stop & Update All'.", type="warning")
            return

        manager.update_log_lines.clear()
        ui.notify("Starting SteamCMD update for Server_Master...", type="info")

        def _run():
            ok, msg = manager.update_master_files(force_stop_running=force_stop)
            state.setdefault("pending_notifications", []).append(
                ("positive" if ok else "negative", f"Update complete: {msg}" if ok else f"Update failed: {msg}", None)
            )

        threading.Thread(target=_run, daemon=True).start()

    # ==================================================================
    # TOP HEADER BAR (UniFi Site Manager Inspired)
    # ==================================================================
    with ui.header().classes("idsm-topbar h-14 px-4 flex items-center justify-between shadow-none").style("color: var(--idsm-text);"):
        with ui.row().classes("items-center gap-4"):
            with ui.row().classes("items-center gap-2"):
                with ui.element("div").classes("w-8 h-8 rounded-lg bg-[#006FFF] text-white flex items-center justify-center font-bold text-sm tracking-tight"):
                    ui.label("ID")
                ui.label("IDSM").classes("font-bold text-base tracking-tight hidden sm:block")

            @ui.refreshable
            def top_tab_area():
                meta = {
                    "instances": ("grid_view", "Instances"),
                    "saves": ("folder_open", "Prospect Saves"),
                    "updates": ("system_update_alt", "Updates & SteamCMD"),
                    "network": ("hub", "Network & Tailscale"),
                    "settings": ("settings", "Settings"),
                }
                icon_name, title_text = meta.get(state["view"], ("grid_view", "Instances"))
                with ui.row().classes("items-center gap-2 px-3 py-1.5 rounded-lg bg-[#006FFF]/10 text-[#006FFF]"):
                    ui.icon(icon_name, size="18px")
                    ui.label(title_text).classes("font-semibold text-sm")

            top_tab_area()

        with ui.row().classes("items-center gap-2 sm:gap-3"):
            # Global System Telemetry Chip
            with ui.row().classes("idsm-surface-muted items-center gap-2 px-3 py-1 rounded-full text-xs gt-sm"):
                ui.icon("memory", size="15px").classes("text-[#006FFF]")
                sys_telemetry_lbl = ui.label("CPU 0% · RAM 0/0 GB").classes("font-medium")

            # Tailscale Live Pill
            ts_pill_row = ui.row().classes("idsm-surface-muted items-center gap-1.5 px-3 py-1 rounded-full text-xs cursor-pointer gt-xs")
            with ts_pill_row:
                ts_dot = ui.element("div").classes("w-2 h-2 rounded-full bg-slate-400")
                ts_pill_lbl = ui.label("Tailscale").classes("font-medium")
            ts_pill_row.on("click", lambda: set_view("network"))

            # Update Pending Pill (hidden when up to date)
            upd_pill_btn = ui.button("Update Available", icon="upgrade", on_click=lambda: set_view("updates")).classes(
                "bg-amber-500/15 text-amber-500 text-xs font-semibold rounded-full px-3"
            ).props("flat dense no-caps")
            upd_pill_btn.set_visibility(False)

            ui.button("New Instance", icon="add", on_click=open_new_instance_dialog).classes(
                "bg-[#006FFF] text-white font-semibold rounded-lg px-3"
            ).props("unelevated dense no-caps")

    # ==================================================================
    # SLIM LEFT ICON RAIL (UniFi Site Manager Style)
    # ==================================================================
    with ui.left_drawer(value=True, fixed=True).props("width=64 behavior=desktop bordered=false").classes("idsm-rail p-0"):
        @ui.refreshable
        def nav_rail():
            nav_items = [
                ("instances", "grid_view", "Instances"),
                ("saves", "folder_open", "Prospect Saves"),
                ("updates", "system_update_alt", "Updates & SteamCMD"),
                ("network", "hub", "Network & Tailscale"),
                ("settings", "settings", "App Settings"),
            ]
            with ui.column().classes("w-full h-full items-center justify-between py-3"):
                with ui.column().classes("items-center gap-2 w-full"):
                    for key, ic, tip in nav_items:
                        is_active = state["view"] == key
                        btn_cls = "idsm-nav-btn idsm-nav-active" if is_active else "idsm-nav-btn idsm-muted"
                        with ui.button(icon=ic, on_click=lambda k=key: set_view(k)).classes(btn_cls).props("flat dense"):
                            ui.tooltip(tip).props("anchor='center right' self='center left'")
                            if key == "updates" and manager.update_status.get("update_available"):
                                ui.badge(color="amber").props("floating rounded")

                with ui.column().classes("items-center gap-2 w-full"):
                    theme_ic = "light_mode" if dark_mode.value else "dark_mode"
                    theme_tip = "Switch to Light Mode" if dark_mode.value else "Switch to Dark Mode"
                    with ui.button(icon=theme_ic, on_click=toggle_theme).classes("idsm-nav-btn idsm-muted").props("flat dense"):
                        ui.tooltip(theme_tip).props("anchor='center right' self='center left'")

                    if manager.is_dashboard_auth_enabled():
                        with ui.button(icon="logout", on_click=logout).classes("idsm-nav-btn idsm-muted").props("flat dense"):
                            ui.tooltip("Lock Dashboard").props("anchor='center right' self='center left'")

                    if IS_WINDOWS and not _runtime_state["web_mode"]:
                        with ui.button(icon="power_settings_new", on_click=open_exit_dialog).classes("idsm-nav-btn idsm-muted hover:text-rose-500").props("flat dense"):
                            ui.tooltip("Exit IDSM").props("anchor='center right' self='center left'")

        nav_rail()

    # ==================================================================
    # RIGHT SLIDE-OVER INSTANCE INSPECTOR DRAWER
    # ==================================================================
    detail_drawer = ui.right_drawer(value=False, fixed=True).props("width=600 overlay bordered").classes("p-0")

    with detail_drawer:
        @ui.refreshable
        def detail_drawer_content():
            state["detail_refs"].clear()
            name = state["selected_host"]
            if not name or name not in manager.hosts:
                return
            d = manager.hosts[name]
            s = d.get("settings", {})
            status = d.get("status", "Offline")
            dot_hex, badge_cls, status_text = _status_meta(status)
            is_running = status in ("Starting...", "Ready", "Running", "Saving...")
            is_busy = status in ("Starting...", "Ready", "Running", "Stopping...", "Saving...", "Updating...")

            with ui.column().classes("w-full h-full gap-0 no-wrap"):
                # Inspector Sticky Header
                with ui.row().classes("w-full items-center justify-between px-5 py-4 border-b").style("border-color: var(--idsm-border);"):
                    with ui.column().classes("gap-0.5"):
                        with ui.row().classes("items-center gap-2"):
                            ui.label(name).classes("text-lg font-bold leading-tight")
                            st_badge = ui.label(status_text).classes(f"text-xs font-semibold px-2 py-0.5 rounded-full {badge_cls}")
                        ui.label(f"World: {d.get('save_file') or 'New World (In-Game)'} · Instance Data: {manager.get_instance_disk_usage_mb(name)} MB").classes("text-xs idsm-muted")

                    with ui.row().classes("items-center gap-1.5"):
                        if is_running:
                            ui.button("Stop", icon="stop", on_click=lambda n=name: stop_instance(n)).props("unelevated dense no-caps color=warning")
                        else:
                            ui.button("Start", icon="play_arrow", on_click=lambda n=name: start_instance(n)).props("unelevated dense no-caps color=positive").set_enabled(not is_busy)
                        ui.button(icon="close", on_click=close_inspector).props("flat round dense")

                # Inspector Tabs
                with ui.tabs(value=state["selected_tab"]).classes("w-full px-3 border-b").style("border-color: var(--idsm-border);").props("dense align=justify active-color=primary indicator-color=primary") as tabs:
                    t_ov = ui.tab("overview", label="Overview", icon="monitoring")
                    t_cfg = ui.tab("config", label="Config", icon="tune")
                    t_bak = ui.tab("backups", label="Backups", icon="history")
                    t_dng = ui.tab("danger", label="Manage", icon="build")

                tabs.on_value_change(lambda e: state.update({"selected_tab": e.value}))

                with ui.tab_panels(tabs, value=state["selected_tab"]).classes("w-full flex-1 overflow-y-auto overflow-x-hidden bg-transparent p-4"):
                    # --- TAB 1: OVERVIEW & LIVE CONSOLE ---
                    with ui.tab_panel(t_ov).classes("p-0"):
                        with ui.column().classes("w-full gap-4"):
                            # KPI Cards
                            with ui.grid(columns=4).classes("w-full gap-2.5"):
                                with ui.card().classes("idsm-surface-muted p-3 rounded-xl shadow-none"):
                                    ui.label("Players").classes("text-[11px] uppercase tracking-wider idsm-muted font-semibold")
                                    d_players = ui.label(f"{d.get('players_online', 0)} / {s.get('max_players', 8)}").classes("text-lg font-bold mt-0.5 text-[#006FFF]")
                                with ui.card().classes("idsm-surface-muted p-3 rounded-xl shadow-none"):
                                    ui.label("CPU").classes("text-[11px] uppercase tracking-wider idsm-muted font-semibold")
                                    d_cpu = ui.label(d.get("cpu", "0%")).classes("text-lg font-bold mt-0.5")
                                with ui.card().classes("idsm-surface-muted p-3 rounded-xl shadow-none"):
                                    ui.label("RAM").classes("text-[11px] uppercase tracking-wider idsm-muted font-semibold")
                                    d_ram = ui.label(d.get("ram", "0 MB")).classes("text-lg font-bold mt-0.5")
                                with ui.card().classes("idsm-surface-muted p-3 rounded-xl shadow-none"):
                                    ui.label("Uptime").classes("text-[11px] uppercase tracking-wider idsm-muted font-semibold")
                                    d_uptime = ui.label(d.get("uptime", "00:00:00")).classes("text-sm font-bold mt-1.5")

                            # Quick Controls & Connect Info
                            endpoints = manager.get_connect_endpoints(name)
                            with ui.card().classes("idsm-surface-muted p-4 rounded-xl shadow-none w-full"):
                                with ui.row().classes("w-full items-center justify-between mb-2"):
                                    ui.label("Direct Connect Endpoints").classes("text-xs font-bold uppercase tracking-wider idsm-muted")
                                    ui.label(f"UDP {s.get('port', 17778)} / Query {s.get('query_port', 27016)}").classes("text-xs idsm-muted")

                                def _endpoint_row(label_txt: str, val: str, icon_name: str):
                                    with ui.row().classes("w-full items-center justify-between py-1 no-wrap"):
                                        with ui.row().classes("items-center gap-2 min-w-0 flex-1"):
                                            ui.icon(icon_name, size="16px").classes("idsm-muted shrink-0")
                                            ui.label(label_txt).classes("text-xs idsm-muted w-24 shrink-0")
                                            ui.label(val).classes("text-xs font-mono font-semibold truncate")
                                        ui.button(icon="content_copy", on_click=lambda v=val, l=label_txt: _copy_to_clipboard(v, l)).props("flat round dense size=sm")

                                _endpoint_row("Public IP", endpoints["public"], "public")
                                _endpoint_row("Local LAN", endpoints["lan"], "lan")
                                if endpoints["tailscale_ip"]:
                                    _endpoint_row("Tailscale IP", endpoints["tailscale_ip"], "vpn_lock")
                                if endpoints["tailscale_dns"]:
                                    _endpoint_row("Tailscale DNS", endpoints["tailscale_dns"], "dns")

                            with ui.row().classes("w-full items-center justify-between idsm-surface-muted px-4 py-2.5 rounded-xl"):
                                with ui.column().classes("gap-0"):
                                    ui.label("Auto-Start on App Launch").classes("text-sm font-medium")
                                    d_saved = ui.label(f"Last saved: {d.get('last_saved', 'Never')}").classes("text-xs idsm-muted")

                                def _toggle_auto(e, host=name):
                                    manager.hosts[host]["start_on_app_load"] = bool(e.value)
                                    manager.save_configs()

                                ui.switch(value=d.get("start_on_app_load", False), on_change=_toggle_auto).props("color=primary")

                            # Live Server Console (Icarus.log)
                            with ui.column().classes("w-full gap-1.5"):
                                with ui.row().classes("w-full items-center justify-between"):
                                    ui.label("Live Console (Icarus.log)").classes("text-xs font-bold uppercase tracking-wider idsm-muted")
                                    ui.button("Refresh", icon="refresh", on_click=lambda: _refresh_console(name)).props("flat dense no-caps size=sm")
                                console_pre = ui.label(manager.read_instance_log(name, max_lines=160)).classes("idsm-console w-full h-56 block overflow-x-auto")

                            state["detail_refs"] = {
                                "host": name,
                                "status_badge": st_badge,
                                "players": d_players,
                                "cpu": d_cpu,
                                "ram": d_ram,
                                "uptime": d_uptime,
                                "saved": d_saved,
                                "console": console_pre,
                            }

                    # --- TAB 2: CONFIGURATION ---
                    with ui.tab_panel(t_cfg).classes("p-0"):
                        with ui.column().classes("w-full gap-3"):
                            if is_busy:
                                with ui.row().classes("w-full items-center gap-2 p-3 rounded-lg bg-amber-500/10 text-amber-500 text-xs"):
                                    ui.icon("info", size="16px")
                                    ui.label("Stop the instance before modifying configuration settings.")

                            with ui.expansion("Network & Access", icon="lan", value=True).classes("idsm-surface-muted rounded-xl w-full"):
                                with ui.column().classes("w-full gap-2.5 p-2"):
                                    i_sn = ui.input("Session Name", value=s.get("session_name", name)).classes("w-full").props("outlined dense")
                                    cfg_new_world = "(Create New World In-Game)"
                                    avail_saves = manager.get_available_saves(d.get("steam_id", "Dedicated Server Saves"))
                                    cur_save = (d.get("save_file") or "").strip()
                                    save_opts = list(avail_saves)
                                    if cur_save and cur_save not in save_opts:
                                        save_opts.insert(0, cur_save)
                                    save_opts.append(cfg_new_world)
                                    i_save = ui.select(
                                        options=save_opts,
                                        value=cur_save if cur_save else cfg_new_world,
                                        label="Prospect Save (.json)",
                                    ).classes("w-full").props("outlined dense")
                                    with ui.row().classes("w-full gap-2"):
                                        i_jp = ui.input("Join Password", value=s.get("join_password", ""), password=True, password_toggle_button=True).classes("flex-1").props("outlined dense")
                                        i_ap = ui.input("Admin Password", value=s.get("admin_password", "admin123"), password=True, password_toggle_button=True).classes("flex-1").props("outlined dense")
                                    with ui.row().classes("w-full gap-2"):
                                        i_po = ui.number("Game Port (UDP)", value=s.get("port", 17778), format="%.0f").classes("flex-1").props("outlined dense")
                                        i_upo = ui.number("Query Port (UDP)", value=s.get("query_port", 27016), format="%.0f").classes("flex-1").props("outlined dense")
                                        i_mp = ui.number("Max Players", value=s.get("max_players", 8), min=1, max=8, format="%.0f").classes("w-28").props("outlined dense")
                                    sw_pub = ui.switch("Public Server (Show in Server Browser)", value=s.get("is_public", True)).props("color=primary")

                            with ui.expansion("Gameplay & Permissions", icon="sports_esports").classes("idsm-surface-muted rounded-xl w-full"):
                                with ui.column().classes("w-full gap-2 p-2"):
                                    sw_fo = ui.switch("Foliage Respawn", value=s.get("respawn_foliage", True)).props("color=primary")
                                    sw_ro = ui.switch("Large Stones Respawn", value=s.get("respawn_rocks", True)).props("color=primary")
                                    sw_nl = ui.switch("Allow Non-Admins to Launch Prospects", value=s.get("allow_non_admins_launch", True)).props("color=primary")
                                    sw_nd = ui.switch("Allow Non-Admins to Delete Prospects", value=s.get("allow_non_admins_delete", False)).props("color=primary")
                                    ui.label("Respawn Multiplier (0.1x – 5.0x)").classes("text-xs idsm-muted mt-2")
                                    sl_rf = ui.slider(min=0.1, max=5.0, step=0.1, value=s.get("respawn_freq", 1.0)).props("label-always color=primary")

                            with ui.expansion("Performance & Advanced", icon="speed").classes("idsm-surface-muted rounded-xl w-full"):
                                with ui.column().classes("w-full gap-2 p-2"):
                                    ui.label("Auto-Save Frequency (minutes)").classes("text-xs idsm-muted")
                                    sl_sf = ui.slider(min=1, max=300, value=s.get("save_freq", 60)).props("label-always color=primary")
                                    ui.label("Server Tick Rate (Hz)").classes("text-xs idsm-muted")
                                    sl_tk = ui.slider(min=30, max=120, value=s.get("tick_rate", 60)).props("label-always color=primary")
                                    ui.label("Garbage Collection Interval (sec)").classes("text-xs idsm-muted")
                                    sl_gc = ui.slider(min=30, max=600, value=s.get("gc_interval", 60)).props("label-always color=primary")
                                    ui.label("Idle Shutdown Timer (sec, 0 = disabled)").classes("text-xs idsm-muted")
                                    sl_id = ui.slider(min=0, max=36000, step=60, value=s.get("shutdown_timer", 300)).props("label-always color=primary")
                                    i_cargs = ui.input("Custom Launch Arguments (optional)", value=s.get("custom_args", ""), placeholder="e.g. -NoSteam").classes("w-full mt-2").props("outlined dense")
                                    ui.label("Guide: Balanced = 60Hz / 60s GC · High = 120Hz / 30s GC · Low = 30Hz / 300s GC").classes("text-[11px] idsm-muted")

                            with ui.expansion("Discord Notifications", icon="notifications").classes("idsm-surface-muted rounded-xl w-full"):
                                with ui.column().classes("w-full gap-2 p-2"):
                                    i_disc = ui.input("Discord Webhook URL", value=s.get("discord_webhook", ""), placeholder="https://discord.com/api/webhooks/...").classes("w-full").props("outlined dense")
                                    def _test_discord():
                                        manager.hosts[name]["settings"]["discord_webhook"] = i_disc.value.strip()
                                        if not i_disc.value.strip():
                                            ui.notify("Enter a webhook URL first.", type="warning")
                                            return
                                        threading.Thread(
                                            target=manager.send_discord_notification,
                                            args=(name, f"🔔 Test notification from **IDSM** for instance **{name}**."),
                                            daemon=True,
                                        ).start()
                                        ui.notify("Test message sent to Discord!", type="positive")
                                    ui.button("Send Test Message", icon="send", on_click=_test_discord).props("outline dense no-caps size=sm")

                            def _save_cfg():
                                try:
                                    new_cfg = {
                                        "session_name": i_sn.value.strip() or name,
                                        "join_password": i_jp.value,
                                        "admin_password": i_ap.value,
                                        "port": int(i_po.value),
                                        "query_port": int(i_upo.value),
                                        "max_players": max(1, min(8, int(i_mp.value))),
                                        "is_public": bool(sw_pub.value),
                                        "respawn_foliage": bool(sw_fo.value),
                                        "respawn_rocks": bool(sw_ro.value),
                                        "allow_non_admins_launch": bool(sw_nl.value),
                                        "allow_non_admins_delete": bool(sw_nd.value),
                                        "respawn_freq": round(float(sl_rf.value), 2),
                                        "save_freq": float(sl_sf.value),
                                        "tick_rate": int(float(sl_tk.value)),
                                        "gc_interval": int(float(sl_gc.value)),
                                        "shutdown_timer": int(float(sl_id.value)),
                                        "custom_args": i_cargs.value.strip(),
                                        "discord_webhook": i_disc.value.strip(),
                                    }
                                    chosen_save = "" if i_save.value == cfg_new_world else (i_save.value or "")
                                    manager.set_host_save_file(name, chosen_save)
                                    ok, msg = manager.update_host_settings(name, new_cfg)
                                    ui.notify(msg, type="positive" if ok else "negative")
                                    instances_grid.refresh()
                                    detail_drawer_content.refresh()
                                except ValueError:
                                    ui.notify("Ensure ports and numeric settings contain valid numbers.", type="negative")

                            ui.button("Save Configuration", icon="save", on_click=_save_cfg).classes("w-full bg-[#006FFF] text-white mt-2").props("unelevated no-caps").set_enabled(not is_busy)

                    # --- TAB 3: BACKUPS & RESTORE ---
                    with ui.tab_panel(t_bak).classes("p-0"):
                        with ui.column().classes("w-full gap-3"):
                            save_file = (d.get("save_file") or "").strip()

                            if not save_file:
                                with ui.row().classes("w-full items-center gap-2 p-3 rounded-lg bg-[#006FFF]/10 text-[#006FFF] text-xs"):
                                    ui.icon("info", size="18px")
                                    ui.label("No prospect save is linked yet. Start this server and create your world in-game (or upload a .json save), then select it under Config -> Prospect Save to enable backups.")
                            else:
                                with ui.row().classes("w-full items-center gap-2 no-wrap"):
                                    note_input = ui.input(placeholder="Optional note for new backup...").classes("flex-1 min-w-0").props("outlined dense clearable")
                                    ui.button(
                                        "Backup Now",
                                        icon="backup",
                                        on_click=lambda n=name: backup_instance_now(n, note_input.value or ""),
                                    ).classes("bg-[#006FFF] text-white shrink-0").props("unelevated dense no-caps")
                                    if IS_WINDOWS:
                                        ui.button(
                                            icon="folder_open",
                                            on_click=lambda sf=save_file: manager.open_folder_native(os.path.join(manager.backup_dir, sf)),
                                        ).props("outline dense").tooltip("Open Backups Folder")

                            if d.get("restore_info", {}).get("is_restore"):
                                with ui.row().classes("w-full items-center gap-2 p-3 rounded-lg bg-purple-500/15 text-purple-400 text-xs"):
                                    ui.icon("restore", size="18px")
                                    ui.label("A restore point is currently staged! Start and then stop this instance to confirm Overwrite, Save As, or Discard.")

                            timestamps = manager.get_backup_timestamps(save_file) if save_file else []
                            if save_file and not timestamps:
                                ui.label("No restore points yet. Backups are created automatically on launch, stop, and player disconnect.").classes("text-xs idsm-muted py-4")
                            elif timestamps:
                                ui.label(f"Restore Points ({len(timestamps)})").classes("text-xs font-bold uppercase tracking-wider idsm-muted")

                                def _open_edit_note_dialog(sf: str, ts_key: str, current_note: str):
                                    with ui.dialog() as ndlg, ui.card().classes("idsm-surface w-full max-w-sm p-5 rounded-xl"):
                                        ui.label("Backup Note").classes("text-base font-bold")
                                        ui.label(ts_key).classes("text-xs font-mono idsm-muted mb-2")
                                        n_inp = ui.input("Note", value=current_note, placeholder="e.g. Before boss fight").classes("w-full").props("outlined dense autofocus")

                                        def _save_note():
                                            ok_n, msg_n = manager.set_backup_note(sf, ts_key, n_inp.value or "")
                                            ui.notify(msg_n, type="positive" if ok_n else "negative")
                                            ndlg.close()
                                            detail_drawer_content.refresh()

                                        n_inp.on("keydown.enter", lambda: _save_note())
                                        with ui.row().classes("w-full justify-end gap-2 mt-4"):
                                            ui.button("Cancel", on_click=ndlg.close).props("flat no-caps")
                                            ui.button("Save Note", on_click=_save_note).classes("bg-[#006FFF] text-white").props("unelevated no-caps")
                                    ndlg.open()

                                with ui.column().classes("w-full gap-2 overflow-y-auto overflow-x-hidden pr-1").style("max-height: calc(100vh - 290px);"):
                                    for ts in timestamps:
                                        note_txt = manager.get_backup_note(save_file, ts)
                                        with ui.row().classes("w-full items-center justify-between idsm-surface-muted px-3 py-2.5 rounded-lg no-wrap gap-2"):
                                            with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                                ui.label(ts).classes("text-xs font-mono font-semibold truncate")
                                                if note_txt:
                                                    with ui.row().classes("items-center gap-1 text-xs text-[#006FFF] no-wrap"):
                                                        ui.icon("sticky_note_2", size="14px").classes("shrink-0")
                                                        ui.label(note_txt).classes("text-xs font-medium break-words min-w-0")

                                            with ui.row().classes("items-center gap-1 shrink-0"):
                                                def _dl_bak(sf=save_file, t=ts):
                                                    fp = manager.get_backup_file_path(sf, t)
                                                    if fp:
                                                        ui.download(fp, filename=f"{sf}_{t}.json")

                                                def _stage_bak(n=name, sf=save_file, t=ts):
                                                    if is_busy:
                                                        ui.notify("Stop the server before staging a restore.", type="warning")
                                                        return
                                                    ok, msg = manager.setup_restore(n, os.path.join(manager.backup_dir, sf, t), sf)
                                                    ui.notify(msg, type="positive" if ok else "negative", multi_line=True)
                                                    instances_grid.refresh()
                                                    detail_drawer_content.refresh()

                                                def _del_bak(sf=save_file, t=ts):
                                                    ok, msg = manager.delete_backup(sf, t)
                                                    ui.notify(msg, type="info" if ok else "negative")
                                                    detail_drawer_content.refresh()

                                                ui.button(
                                                    icon="edit_note",
                                                    on_click=lambda sf=save_file, t=ts, cn=note_txt: _open_edit_note_dialog(sf, t, cn),
                                                ).props("flat round dense size=sm").tooltip("Add / Edit Note")
                                                ui.button(icon="download", on_click=_dl_bak).props("flat round dense size=sm").tooltip("Download .json")
                                                ui.button("Restore", on_click=_stage_bak).props("flat dense no-caps size=sm color=purple").set_enabled(not is_busy)
                                                ui.button(icon="delete", on_click=_del_bak).props("flat round dense size=sm color=negative").tooltip("Delete Backup")

                    # --- TAB 4: MANAGE / DANGER ZONE ---
                    with ui.tab_panel(t_dng).classes("p-0"):
                        with ui.column().classes("w-full gap-4"):
                            with ui.card().classes("idsm-surface-muted p-4 rounded-xl shadow-none w-full"):
                                ui.label("Instance Storage & Transfer").classes("text-sm font-bold")
                                ui.label(
                                    f"This instance shares core game files with the master server to save disk space. "
                                    f"Instance-only files (logs & cache): {manager.get_instance_disk_usage_mb(name)} MB."
                                ).classes("text-xs idsm-muted mt-1")
                                with ui.row().classes("items-center gap-2 mt-3 flex-wrap"):
                                    ui.button(
                                        "Export Config (.json)",
                                        icon="download",
                                        on_click=lambda n=name: ui.download(
                                            manager.export_host_configs_bytes(n),
                                            filename=f"{n}_config.json",
                                        ),
                                    ).props("outline dense no-caps")
                                    if IS_WINDOWS:
                                        ui.button(
                                            "Open Instance Folder",
                                            icon="folder_open",
                                            on_click=lambda n=name: manager.open_folder_native(os.path.join(manager.instances_dir, n)),
                                        ).props("outline dense no-caps")

                            # Import Multiple Backups (Folder picker + Multi-file / Zip dropzone)
                            with ui.card().classes("idsm-surface-muted p-4 rounded-xl shadow-none w-full"):
                                ui.label("Import Backups").classes("text-sm font-bold")
                                ui.label(
                                    f"Import restore points for '{d.get('save_file') or 'this instance'}' — select an entire Backups folder "
                                    "(preserves timestamps & notes), drop a .zip archive, or upload multiple .json / .json.backup files."
                                ).classes("text-xs idsm-muted mt-1")

                                async def _pick_backup_folder(target_host: str = name):
                                    encoded_host = urllib.parse.quote(target_host, safe="")
                                    js = f"""
                                    return await new Promise((resolve) => {{
                                        const inp = document.createElement('input');
                                        inp.type = 'file';
                                        inp.webkitdirectory = true;
                                        inp.multiple = true;
                                        inp.onchange = async () => {{
                                            if (!inp.files || inp.files.length === 0) {{
                                                resolve({{cancelled: true}});
                                                return;
                                            }}
                                            const fd = new FormData();
                                            for (const f of inp.files) {{
                                                fd.append('files', f, f.name);
                                                fd.append('paths', f.webkitRelativePath || f.name);
                                            }}
                                            try {{
                                                const resp = await fetch('/api/import-backups/{encoded_host}', {{
                                                    method: 'POST',
                                                    headers: {{ 'X-IDSM-Token': {json.dumps(client_upload_token)} }},
                                                    body: fd
                                                }});
                                                const data = await resp.json();
                                                resolve(data);
                                            }} catch (err) {{
                                                resolve({{ok: false, message: String(err)}});
                                            }}
                                        }};
                                        inp.click();
                                    }});
                                    """
                                    try:
                                        res = await ui.run_javascript(js, timeout=120.0)
                                        if isinstance(res, dict) and not res.get("cancelled"):
                                            ui.notify(res.get("message", "Import finished."), type="positive" if res.get("ok") else "negative", multi_line=True)
                                            if res.get("ok"):
                                                detail_drawer_content.refresh()
                                    except Exception as ex:
                                        ui.notify(f"Folder import error: {ex}", type="negative")

                                async def _handle_multi_backup_upload(e, target_host: str = name):
                                    try:
                                        if hasattr(e, "file"):
                                            fname, raw = e.file.name, await e.file.read()
                                        else:
                                            fname, raw = e.name, e.content.read()
                                        ok_b, msg_b, _ = manager.import_backups_for_host(target_host, [(fname, raw)])
                                        ui.notify(msg_b, type="positive" if ok_b else "negative")
                                        if ok_b:
                                            detail_drawer_content.refresh()
                                    except Exception as ex:
                                        ui.notify(f"Backup import failed: {ex}", type="negative")

                                with ui.row().classes("items-center gap-2 mt-3"):
                                    ui.button(
                                        "Select Backup Folder",
                                        icon="drive_folder_upload",
                                        on_click=_pick_backup_folder,
                                    ).classes("bg-[#006FFF] text-white").props("unelevated dense no-caps").set_enabled(bool((d.get("save_file") or "").strip()))

                                ui.upload(
                                    label="Or drop multiple .json / .json.backup / .zip backup files here",
                                    auto_upload=True,
                                    multiple=True,
                                    on_upload=_handle_multi_backup_upload,
                                ).props("flat bordered").classes("w-full mt-2")

                            with ui.card().classes("border border-rose-500/40 bg-rose-500/5 p-4 rounded-xl shadow-none w-full"):
                                ui.label("Delete Instance").classes("text-sm font-bold text-rose-500")
                                ui.label(
                                    "Removes this instance and its configuration files. "
                                    "Your shared master server files, world saves, and backups will NOT be deleted."
                                ).classes("text-xs idsm-muted mt-1")

                                def _confirm_del(n=name):
                                    with ui.dialog() as d_del, ui.card().classes("idsm-surface p-5 rounded-xl max-w-sm"):
                                        ui.label(f"Delete '{n}'?").classes("text-base font-bold text-rose-500")
                                        ui.label("Are you sure? Server_Master and your world saves will stay safe.").classes("text-xs idsm-muted mt-1")
                                        with ui.row().classes("w-full justify-end gap-2 mt-4"):
                                            ui.button("Cancel", on_click=d_del.close).props("flat no-caps")
                                            def _do_del():
                                                manager.delete_host(n)
                                                d_del.close()
                                                close_inspector()
                                                instances_grid.refresh()
                                                ui.notify(f"Deleted instance '{n}'.", type="positive")
                                            ui.button("Delete", color="negative", on_click=_do_del).props("unelevated no-caps")
                                    d_del.open()

                                ui.button("Delete Instance", icon="delete", color="negative", on_click=_confirm_del).classes("mt-3").props("unelevated dense no-caps").set_enabled(not is_busy)

        detail_drawer_content()

    def _refresh_console(name: str) -> None:
        ref = state["detail_refs"]
        if ref.get("host") == name and ref.get("console"):
            ref["console"].text = manager.read_instance_log(name, max_lines=160)

    # ==================================================================
    # MAIN CONTENT VIEWS
    # ==================================================================
    with ui.column().classes("w-full max-w-[1600px] mx-auto p-4 sm:p-6 gap-4"):
        # Live Startup / Active Update Banner (auto-hides when idle)
        update_banner = ui.card().classes("idsm-surface w-full px-4 py-3 rounded-xl shadow-none border-[#006FFF]/40")
        with update_banner:
            with ui.row().classes("w-full items-center justify-between gap-3 no-wrap"):
                with ui.row().classes("items-center gap-3 min-w-0 flex-1"):
                    ui.spinner(size="sm", color="primary")
                    with ui.column().classes("gap-0 min-w-0 flex-1"):
                        banner_title = ui.label("Checking for Icarus updates...").classes("text-sm font-semibold")
                        banner_sub = ui.label("SteamCMD startup check in progress").classes("text-xs idsm-muted truncate")
                ui.button("View Console", icon="terminal", on_click=lambda: set_view("updates")).props("outline dense no-caps size=sm")
            banner_prog = ui.linear_progress(value=0.0, show_value=False).classes("mt-2").props("rounded color=primary")
        update_banner.set_visibility(False)

        @ui.refreshable
        def instances_grid():
            state["card_refs"].clear()

            if not manager.is_master_installed():
                is_dl = bool(manager.update_status.get("is_updating"))
                has_steamcmd = os.path.exists(manager.steamcmd_path)
                with ui.card().classes("idsm-surface w-full p-5 rounded-xl flex flex-row items-center justify-between flex-wrap gap-3"):
                    with ui.row().classes("items-center gap-3"):
                        ui.icon("cloud_download" if has_steamcmd else "warning_amber", size="28px").classes(
                            "text-[#006FFF]" if has_steamcmd else "text-amber-500"
                        )
                        with ui.column().classes("gap-0"):
                            if is_dl:
                                ui.label("Downloading Server_Master (~10.5 GB)...").classes("font-bold text-sm")
                                ui.label("SteamCMD is installing Icarus Dedicated Server once — all instances will share it.").classes("text-xs idsm-muted")
                            elif IS_WINDOWS and not has_steamcmd:
                                ui.label("SteamCMD Required for First-Time Setup").classes("font-bold text-sm")
                                ui.label(f"Extract SteamCMD for Windows to {os.path.dirname(manager.steamcmd_path)} (so steamcmd.exe exists), then click Download.").classes("text-xs idsm-muted")
                            else:
                                ui.label("Server_Master Files Required").classes("font-bold text-sm")
                                ui.label("Download Icarus Dedicated Server once (~10.5 GB) — all instances will share it.").classes("text-xs idsm-muted")
                    if is_dl:
                        ui.button("View Progress", icon="terminal", on_click=lambda: set_view("updates")).classes("bg-[#006FFF] text-white").props("unelevated no-caps")
                    else:
                        ui.button("Download via SteamCMD", icon="download", on_click=lambda: (set_view("updates"), trigger_master_update(False))).classes("bg-[#006FFF] text-white").props("unelevated no-caps")

            if not manager.hosts:
                with ui.card().classes("idsm-surface w-full py-16 px-6 rounded-2xl items-center text-center shadow-none"):
                    ui.icon("dns", size="44px").classes("idsm-muted mb-2")
                    ui.label("No Server Instances Yet").classes("text-lg font-bold")
                    ui.label("Create your first Icarus server instance — multiple instances share the same 10.5 GB base files.").classes("text-xs idsm-muted max-w-md mt-1")
                    ui.button("New Instance", icon="add", on_click=open_new_instance_dialog).classes("mt-5 bg-[#006FFF] text-white").props("unelevated no-caps")
                return

            with ui.element("div").classes("w-full grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-4"):
                for name, d in manager.hosts.items():
                    s = d.get("settings", {})
                    status = d.get("status", "Offline")
                    dot_hex, _, status_text = _status_meta(status)
                    is_running = status in ("Starting...", "Ready", "Running", "Saving...")
                    is_restored = d.get("restore_info", {}).get("is_restore", False)
                    players = d.get("players_online", 0)
                    max_p = s.get("max_players", 8)

                    card = ui.card().classes("idsm-site-card p-4 shadow-none flex flex-col justify-between gap-3")
                    card.on("click", lambda _, n=name: open_inspector(n, "overview"))

                    with card:
                        # Row 1: Title + Prominent Player Count Pill
                        with ui.row().classes("w-full items-start justify-between no-wrap gap-2"):
                            with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                                with ui.row().classes("items-center gap-1.5 no-wrap"):
                                    ui.label(name).classes("font-bold text-sm truncate")
                                    if is_restored:
                                        ui.label("Restored").classes("text-[10px] font-semibold px-1.5 py-0.2 rounded bg-purple-500/15 text-purple-400")
                                with ui.row().classes("items-center gap-1.5"):
                                    dot = ui.element("div").classes("w-2 h-2 rounded-full shrink-0").style(f"background: {dot_hex};")
                                    st_lbl = ui.label(f"{status_text} · {d.get('save_file') or 'New World (In-Game)'}").classes("text-xs idsm-muted truncate")

                            p_cls = "bg-[#006FFF]/15 text-[#006FFF]" if players > 0 else "idsm-surface-muted idsm-muted"
                            with ui.row().classes(f"items-center gap-1 px-2.5 py-1 rounded-full shrink-0 {p_cls}") as p_pill:
                                ui.icon("group", size="14px")
                                p_lbl = ui.label(f"{players}/{max_p}").classes("text-xs font-bold")

                        # Row 2: UniFi-Style Health/Uptime Timeline Bar
                        with ui.column().classes("w-full gap-1"):
                            timeline_html = ui.html(_build_timeline_html(name, status), sanitize=False).classes("w-full")
                            with ui.row().classes("w-full justify-between text-[10px] idsm-muted"):
                                uptime_lbl = ui.label(f"Uptime {d.get('uptime', '00:00:00')}")
                                ui.label("Now")

                        # Row 3: Prioritized Compact Performance Metrics (CPU & RAM bars)
                        with ui.row().classes("w-full gap-3 items-center"):
                            with ui.column().classes("flex-1 gap-1"):
                                with ui.row().classes("w-full justify-between text-[11px]"):
                                    ui.label("CPU").classes("idsm-muted font-medium")
                                    cpu_lbl = ui.label(d.get("cpu", "0%")).classes("font-semibold")
                                cpu_bar = ui.linear_progress(value=min(1.0, d.get("cpu_num", 0.0) / 100.0), show_value=False).props("rounded size=5px color=primary")

                            with ui.column().classes("flex-1 gap-1"):
                                with ui.row().classes("w-full justify-between text-[11px]"):
                                    ui.label("RAM").classes("idsm-muted font-medium")
                                    ram_lbl = ui.label(d.get("ram", "0 MB")).classes("font-semibold")
                                # Scale bar against 8 GB reference for quick visual gauge
                                ram_bar = ui.linear_progress(value=min(1.0, d.get("ram_mb", 0) / 8192.0), show_value=False).props("rounded size=5px color=teal")

                        # Row 4: UniFi-Style Compact Footer Action Bar (stop click propagation!)
                        with ui.row().classes("w-full items-center justify-between pt-2 border-t").style("border-color: var(--idsm-border);"):
                            with ui.row().classes("items-center gap-1"):
                                btn_power = ui.button(icon="stop" if is_running else "play_arrow").props(
                                    f"flat round dense size=sm color={'warning' if is_running else 'positive'}"
                                )
                                btn_power.on("click.stop", lambda _, n=name: stop_instance(n) if manager.hosts[n].get("status") in ("Starting...", "Ready", "Running", "Saving...") else start_instance(n))
                                btn_power.tooltip("Start / Stop")

                                btn_ip = ui.button(icon="content_copy").props("flat round dense size=sm").classes("idsm-muted")
                                btn_ip.on("click.stop", lambda _, n=name: _copy_to_clipboard(manager.get_connect_endpoints(n)["public"], "Direct Connect"))
                                btn_ip.tooltip("Copy Direct Connect IP")

                                btn_log = ui.button(icon="terminal").props("flat round dense size=sm").classes("idsm-muted")
                                btn_log.on("click.stop", lambda _, n=name: open_inspector(n, "overview"))
                                btn_log.tooltip("Live Console")

                                btn_cfg = ui.button(icon="tune").props("flat round dense size=sm").classes("idsm-muted")
                                btn_cfg.on("click.stop", lambda _, n=name: open_inspector(n, "config"))
                                btn_cfg.tooltip("Configuration")

                            with ui.row().classes("items-center gap-1 idsm-muted text-[11px]"):
                                ui.label(f":{s.get('port', 17778)}")
                                ui.icon("chevron_right", size="16px")

                    state["card_refs"][name] = {
                        "dot": dot,
                        "st_lbl": st_lbl,
                        "p_pill": p_pill,
                        "p_lbl": p_lbl,
                        "timeline": timeline_html,
                        "uptime_lbl": uptime_lbl,
                        "cpu_lbl": cpu_lbl,
                        "cpu_bar": cpu_bar,
                        "ram_lbl": ram_lbl,
                        "ram_bar": ram_bar,
                        "btn_power": btn_power,
                    }

        @ui.refreshable
        def main_content():
            view = state["view"]

            # --- VIEW 1: INSTANCES ---
            if view == "instances":
                instances_grid()

            # --- VIEW 2: PROSPECT SAVES ---
            elif view == "saves":
                steam_users = manager.get_steam_users()
                if state["selected_steam_id"] not in steam_users:
                    state["selected_steam_id"] = steam_users[0]

                with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                    with ui.row().classes("items-center gap-3"):
                        sid_cb = ui.select(
                            options=steam_users,
                            value=state["selected_steam_id"],
                            label="Save Source",
                            on_change=lambda e: (state.update({"selected_steam_id": e.value}), main_content.refresh()),
                        ).classes("w-64").props("outlined dense")
                        if IS_WINDOWS:
                            ui.button(
                                "Open in Explorer",
                                icon="folder_open",
                                on_click=lambda: manager.open_folder_native(manager.get_local_prospect_dir(state["selected_steam_id"])),
                            ).props("outline dense no-caps")

                    ui.label(f"Path: {manager.get_local_prospect_dir(state['selected_steam_id'])}").classes("text-xs font-mono idsm-muted")

                # Drag-and-drop Upload Card (especially awesome for Unraid!)
                with ui.card().classes("idsm-surface w-full p-4 rounded-xl shadow-none"):
                    ui.label("Upload Prospect Save (.json)").classes("text-sm font-bold mb-1")
                    ui.label("Drag and drop a .json save file from your PC to import it directly into the selected save directory.").classes("text-xs idsm-muted mb-3")

                    async def _handle_upload(e):
                        try:
                            if hasattr(e, "file"):  # NiceGUI 3.x
                                fname = e.file.name
                                content = await e.file.read()
                            else:  # NiceGUI 2.x fallback
                                fname = e.name
                                content = e.content.read()
                            ok, msg = manager.import_save_file(fname, content, state["selected_steam_id"])
                            ui.notify(msg, type="positive" if ok else "negative")
                            if ok:
                                main_content.refresh()
                        except Exception as ex:
                            ui.notify(f"Upload failed: {ex}", type="negative")

                    ui.upload(
                        label="Drop Icarus .json prospect file here or click to browse",
                        auto_upload=True,
                        multiple=True,
                        on_upload=_handle_upload,
                    ).props('accept=".json" flat bordered').classes("w-full")

                # Existing Saves Table
                saves = manager.list_save_details(state["selected_steam_id"])
                with ui.card().classes("idsm-surface w-full p-4 rounded-xl shadow-none"):
                    ui.label(f"Available Prospects ({len(saves)})").classes("text-sm font-bold mb-3")
                    if not saves:
                        ui.label("No prospect .json files found in this directory yet.").classes("text-xs idsm-muted py-4")
                    else:
                        for item in saves:
                            with ui.row().classes("w-full items-center justify-between py-2.5 border-b last:border-b-0").style("border-color: var(--idsm-border);"):
                                with ui.column().classes("gap-0"):
                                    ui.label(item["name"]).classes("text-sm font-semibold")
                                    ui.label(f"{item['filename']} · {item['size_kb']} KB · Modified {item['modified']}").classes("text-xs idsm-muted")
                                with ui.row().classes("items-center gap-1"):
                                    ui.button(
                                        "Download",
                                        icon="download",
                                        on_click=lambda p=item["path"], fn=item["filename"]: ui.download(p, filename=fn),
                                    ).props("flat dense no-caps size=sm")
                                    def _del_save(sn=item["name"]):
                                        ok, msg = manager.delete_save_file(sn, state["selected_steam_id"])
                                        ui.notify(msg, type="positive" if ok else "negative")
                                        if ok:
                                            main_content.refresh()
                                    ui.button(icon="delete", on_click=_del_save).props("flat round dense size=sm color=negative")

            # --- VIEW 3: UPDATES & STEAMCMD ---
            elif view == "updates":
                us = manager.update_status
                with ui.card().classes("idsm-surface w-full p-5 rounded-xl shadow-none"):
                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                        with ui.column().classes("gap-0.5"):
                            ui.label("Shared Server_Master Update Manager").classes("text-base font-bold")
                            state["update_status_lbl"] = ui.label(
                                f"Local Build: {us.get('local_build') or 'Not Installed'} · Remote Build: {us.get('remote_build') or 'Unknown'} · {us.get('message')}"
                            ).classes("text-xs idsm-muted")
                        with ui.row().classes("items-center gap-2"):
                            def _check_only():
                                ui.notify("Checking Steam build ID (read-only)...", type="info")
                                def _w():
                                    res = manager.check_for_updates_now()
                                    state.setdefault("pending_notifications", []).append(
                                        ("positive" if not res["update_available"] else "warning", res["message"], None)
                                    )
                                threading.Thread(target=_w, daemon=True).start()

                            ui.button("Check Build ID", icon="search", on_click=_check_only).props("outline dense no-caps")
                            ui.button(
                                "Update Server_Master",
                                icon="download",
                                on_click=lambda: trigger_master_update(force_stop=False),
                            ).classes("bg-[#006FFF] text-white").props("unelevated dense no-caps")
                            if manager.active_processes:
                                ui.button(
                                    "Force Stop & Update All",
                                    icon="restart_alt",
                                    color="warning",
                                    on_click=lambda: trigger_master_update(force_stop=True),
                                ).props("unelevated dense no-caps")

                    state["update_progress"] = ui.linear_progress(value=us.get("progress", 0.0), show_value=False).classes("mt-4").props("rounded color=primary")
                    ui.label("SteamCMD Output").classes("text-xs font-bold uppercase tracking-wider idsm-muted mt-4 mb-1")
                    state["update_log_box"] = ui.label(
                        "\n".join(manager.update_log_lines) or "Ready. Click 'Check Build ID' or 'Update Server_Master' to begin."
                    ).classes("idsm-console w-full h-80 block")

            # --- VIEW 4: NETWORK & TAILSCALE ---
            elif view == "network":
                ts = manager.refresh_tailscale_status(force=True)
                with ui.grid(columns=3).classes("w-full gap-4"):
                    with ui.card().classes("idsm-surface p-4 rounded-xl shadow-none"):
                        ui.label("Public IP").classes("text-xs font-bold uppercase idsm-muted")
                        with ui.row().classes("items-center justify-between mt-1"):
                            ui.label(manager.public_ip).classes("text-lg font-mono font-bold")
                            ui.button(icon="content_copy", on_click=lambda: _copy_to_clipboard(manager.public_ip, "Public IP")).props("flat round dense")

                    with ui.card().classes("idsm-surface p-4 rounded-xl shadow-none"):
                        lan_display = os.environ.get("HOST_IP") or manager.detected_host_ip or manager.local_ip
                        ui.label("Local LAN IP").classes("text-xs font-bold uppercase idsm-muted")
                        with ui.row().classes("items-center justify-between mt-1"):
                            ui.label(lan_display).classes("text-lg font-mono font-bold")
                            ui.button(icon="content_copy", on_click=lambda v=lan_display: _copy_to_clipboard(v, "LAN IP")).props("flat round dense")

                    with ui.card().classes("idsm-surface p-4 rounded-xl shadow-none"):
                        with ui.row().classes("items-center justify-between"):
                            ui.label("Tailscale Mesh").classes("text-xs font-bold uppercase idsm-muted")
                            ts_color = "text-emerald-500" if ts["connected"] else "idsm-muted"
                            ui.label(ts["backend_state"]).classes(f"text-xs font-bold {ts_color}")
                        if ts["connected"]:
                            with ui.row().classes("items-center justify-between mt-1"):
                                ui.label(ts["ip"]).classes("text-lg font-mono font-bold text-[#006FFF]")
                                ui.button(icon="content_copy", on_click=lambda: _copy_to_clipboard(ts["ip"], "Tailscale IP")).props("flat round dense")
                            if ts["dns_name"]:
                                ui.label(ts["dns_name"]).classes("text-xs font-mono idsm-muted")
                        else:
                            ui.label(
                                "Set TAILSCALE_AUTH_KEY in Unraid / Docker env vars to automatically join your Tailnet."
                                if IS_DOCKER or not IS_WINDOWS
                                else "Install Tailscale on Windows to display your Tailnet IP here."
                            ).classes("text-xs idsm-muted mt-1")

                # Port Allocation Table
                with ui.card().classes("idsm-surface w-full p-4 rounded-xl shadow-none"):
                    ui.label("Instance Port Allocation (UDP)").classes("text-sm font-bold mb-3")
                    if not manager.hosts:
                        ui.label("No instances configured yet.").classes("text-xs idsm-muted")
                    else:
                        for n, h in manager.hosts.items():
                            hs = h.get("settings", {})
                            ep = manager.get_connect_endpoints(n)
                            with ui.row().classes("w-full items-center justify-between py-2 border-b last:border-b-0 flex-wrap gap-2").style("border-color: var(--idsm-border);"):
                                with ui.column().classes("gap-0"):
                                    ui.label(n).classes("text-sm font-semibold")
                                    ui.label(f"Game UDP: {hs.get('port', 17778)} · Query UDP: {hs.get('query_port', 27016)}").classes("text-xs idsm-muted")
                                with ui.row().classes("items-center gap-2"):
                                    ui.button(f"Public: {ep['public']}", icon="content_copy", on_click=lambda v=ep["public"]: _copy_to_clipboard(v, "Public")).props("outline dense no-caps size=sm")
                                    if ep["tailscale_ip"]:
                                        ui.button(f"Tailscale: {ep['tailscale_ip']}", icon="vpn_lock", on_click=lambda v=ep["tailscale_ip"]: _copy_to_clipboard(v, "Tailscale")).props("outline dense no-caps size=sm color=primary")

            # --- VIEW 5: APP SETTINGS ---
            elif view == "settings":
                with ui.grid(columns=2).classes("w-full gap-4"):
                    # General & Backups Card
                    with ui.card().classes("idsm-surface p-5 rounded-xl shadow-none flex flex-col gap-3"):
                        ui.label("General & Backups").classes("text-base font-bold")

                        sw_dark = ui.switch(
                            "Dark Mode",
                            value=dark_mode.value,
                            on_change=lambda e: (
                                setattr(dark_mode, "value", bool(e.value)),
                                manager.app_settings.update({"appearance_mode": "Dark" if e.value else "Light"}),
                                manager.save_app_settings(),
                                nav_rail.refresh(),
                            ),
                        ).props("color=primary")

                        n_keep = ui.number(
                            "Max Backups Retained Per World (0 = unlimited)",
                            value=manager.app_settings.get("max_backups_per_world", 20),
                            min=0,
                            max=500,
                            format="%.0f",
                        ).classes("w-full").props("outlined dense")

                        sw_startup_upd = ui.switch(
                            "Check & Apply Updates on App Startup",
                            value=manager.app_settings.get("auto_update_on_startup", True),
                        ).props("color=primary")

                        sw_autoupd = ui.switch(
                            "Coordinated Background Auto-Updates (24/7)",
                            value=manager.app_settings.get("auto_update_enabled", True),
                        ).props("color=primary")

                        n_interval = ui.number(
                            "Auto-Update Check Interval (minutes)",
                            value=manager.app_settings.get("auto_update_interval_min", 30),
                            min=5,
                            max=1440,
                            format="%.0f",
                        ).classes("w-full").props("outlined dense")

                        def _save_gen():
                            manager.app_settings["max_backups_per_world"] = max(0, int(n_keep.value or 0))
                            manager.app_settings["auto_update_on_startup"] = bool(sw_startup_upd.value)
                            manager.app_settings["auto_update_enabled"] = bool(sw_autoupd.value)
                            manager.app_settings["auto_update_interval_min"] = max(5, int(n_interval.value or 30))
                            manager.save_app_settings()
                            ui.notify("Settings saved.", type="positive")

                        ui.button("Save Preferences", icon="save", on_click=_save_gen).classes("bg-[#006FFF] text-white self-start mt-1").props("unelevated dense no-caps")

                        ui.separator().classes("my-1")
                        ui.label("Migrate Server Configs (Desktop ↔ Unraid)").classes("text-sm font-bold")
                        ui.label("Export all server instances as a portable JSON file or import an existing host_configs.json / ServerSettings.ini.").classes("text-xs idsm-muted")
                        with ui.row().classes("items-center gap-2 flex-wrap"):
                            ui.button(
                                "Export All Configs",
                                icon="download",
                                on_click=lambda: (
                                    ui.download(manager.export_host_configs_bytes(), filename="host_configs.json")
                                    if manager.hosts
                                    else ui.notify("No server instances to export.", type="warning")
                                ),
                            ).props("outline dense no-caps")
                            ui.button(
                                "Import Config",
                                icon="upload_file",
                                on_click=lambda: open_new_instance_dialog(default_tab="import"),
                            ).props("outline dense no-caps color=primary")

                    # Security & Platform Card
                    with ui.card().classes("idsm-surface p-5 rounded-xl shadow-none flex flex-col gap-3"):
                        ui.label("Dashboard Access & Platform").classes("text-base font-bold")

                        if os.environ.get("IDSM_DASHBOARD_PASSWORD"):
                            ui.label("Dashboard password is set via IDSM_DASHBOARD_PASSWORD environment variable.").classes("text-xs text-amber-500")
                        else:
                            pw_new = ui.input(
                                "Dashboard Password / PIN (leave blank to disable)",
                                password=True,
                                password_toggle_button=True,
                                placeholder="Enabled" if manager.is_dashboard_auth_enabled() else "Disabled",
                            ).classes("w-full").props("outlined dense")

                            def _save_pw():
                                manager.set_dashboard_password(pw_new.value or "")
                                app.storage.user["authenticated"] = True
                                pw_new.value = ""
                                ui.notify(
                                    "Dashboard password updated." if manager.is_dashboard_auth_enabled() else "Dashboard password disabled.",
                                    type="positive",
                                )
                                nav_rail.refresh()

                            ui.button("Update Password", icon="lock", on_click=_save_pw).props("outline dense no-caps").classes("self-start")

                        ui.separator()
                        ui.label(f"Runtime Mode: {'Docker / Unraid' if IS_DOCKER else ('Windows Desktop' if IS_WINDOWS else 'Linux')}").classes("text-xs idsm-muted")
                        ui.label(f"SteamCMD: {manager.steamcmd_path}").classes("text-xs font-mono idsm-muted")
                        ui.label(f"Config Dir: {manager.config_dir}").classes("text-xs font-mono idsm-muted")
                        ui.label(f"Server Dir: {manager.server_dir}").classes("text-xs font-mono idsm-muted")

                        if IS_WINDOWS:
                            startup_sw = ui.switch(
                                "Launch IDSM Automatically on Windows Startup",
                                value=manager.is_windows_startup_enabled(),
                                on_change=lambda e: ui.notify(
                                    manager.toggle_windows_startup(bool(e.value))[1],
                                    type="info",
                                ),
                            ).props("color=primary")

                # Legacy Upgrade & Storage Cleanup Card (full width)
                with ui.card().classes("idsm-surface w-full p-5 rounded-xl shadow-none flex flex-col gap-3"):
                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                        with ui.column().classes("gap-0.5"):
                            ui.label("Legacy Upgrade & Storage Cleanup").classes("text-base font-bold")
                            ui.label(
                                "Upgrading from an older version of IDSM? Scan for leftover v1/v2 scripts, duplicate ~10 GB root server installs, "
                                "unoptimized cloned instances, and orphaned folders. Your world saves and backups are never deleted."
                            ).classes("text-xs idsm-muted")

                        cleanup_state = {"scan": None, "checks": {}, "busy": False}

                        def _fmt_size(mb: float) -> str:
                            return f"{mb / 1024:.2f} GB" if mb >= 1024 else f"{mb:.1f} MB"

                        def _run_scan():
                            if cleanup_state["busy"]:
                                return
                            cleanup_state["busy"] = True
                            cleanup_results.refresh()

                            def _worker():
                                res = manager.scan_legacy_cleanup()
                                cleanup_state["scan"] = res
                                cleanup_state["checks"] = {
                                    k: bool(v["items"]) for k, v in res["categories"].items()
                                }
                                cleanup_state["busy"] = False
                                state.setdefault("pending_notifications", []).append(
                                    (
                                        "info",
                                        (
                                            f"Found {res['total_items']} legacy item(s) ({_fmt_size(res['total_mb'])} reclaimable)."
                                            if res["total_items"] > 0
                                            else "Everything is already clean — no legacy files found!"
                                        ),
                                        None,
                                    )
                                )
                                state["refresh_settings_cleanup"] = True

                            threading.Thread(target=_worker, daemon=True).start()

                        ui.button("Scan for Old Files", icon="cleaning_services", on_click=_run_scan).classes(
                            "bg-[#006FFF] text-white"
                        ).props("unelevated dense no-caps")

                    @ui.refreshable
                    def cleanup_results():
                        if cleanup_state["busy"]:
                            with ui.row().classes("items-center gap-2 py-3"):
                                ui.spinner(size="sm", color="primary")
                                ui.label("Scanning directories...").classes("text-xs idsm-muted")
                            return

                        scan = cleanup_state["scan"]
                        if scan is None:
                            return

                        if scan["total_items"] == 0:
                            with ui.row().classes("items-center gap-2 p-3 rounded-lg bg-emerald-500/10 text-emerald-500 text-xs font-medium"):
                                ui.icon("check_circle", size="18px")
                                ui.label("No legacy files or duplicate installs detected. Your installation is clean!")
                            return

                        cats = scan["categories"]
                        with ui.column().classes("w-full gap-2"):
                            for key, cat in cats.items():
                                items = cat["items"]
                                blocked = cat.get("blocked_running") or []
                                if not items and not blocked:
                                    continue

                                with ui.card().classes("idsm-surface-muted w-full p-3 rounded-xl shadow-none"):
                                    with ui.row().classes("w-full items-center justify-between no-wrap gap-2"):
                                        with ui.row().classes("items-center gap-2 min-w-0 flex-1"):
                                            if items:
                                                cb = ui.checkbox(
                                                    value=cleanup_state["checks"].get(key, True),
                                                    on_change=lambda e, k=key: cleanup_state["checks"].update({k: bool(e.value)}),
                                                ).props("dense color=primary")
                                            with ui.column().classes("gap-0 min-w-0"):
                                                ui.label(cat["title"]).classes("text-sm font-semibold")
                                                ui.label(cat["description"]).classes("text-xs idsm-muted")
                                        ui.label(_fmt_size(cat["size_mb"])).classes("text-xs font-mono font-bold text-[#006FFF] shrink-0")

                                    if blocked:
                                        ui.label(
                                            f"Stop running instance(s) to optimize them too: {', '.join(blocked)}"
                                        ).classes("text-[11px] text-amber-500 mt-1")

                                    if items:
                                        with ui.expansion(f"View {len(items)} item(s)", icon="list").classes("w-full mt-1 text-xs").props("dense"):
                                            for it in items:
                                                extra = f" ({', '.join(it['reasons'])})" if it.get("reasons") else ""
                                                ui.label(f"• {it['name']}{extra} — {_fmt_size(it['size_mb'])}").classes("text-xs font-mono idsm-muted pl-2")

                        def _confirm_cleanup():
                            selected = [k for k, v in cleanup_state["checks"].items() if v and cats[k]["items"]]
                            if not selected:
                                ui.notify("Select at least one category to clean up.", type="warning")
                                return
                            sel_mb = sum(cats[k]["size_mb"] for k in selected)

                            with ui.dialog() as cdlg, ui.card().classes("idsm-surface p-5 rounded-xl w-full max-w-md"):
                                ui.label("Confirm Legacy Cleanup").classes("text-base font-bold")
                                ui.label(
                                    f"This will remove legacy files and reclaim approximately {_fmt_size(sel_mb)}. "
                                    "Your world saves, backups, Server_Master, and active configs will NOT be touched."
                                ).classes("text-xs idsm-muted mt-1")

                                def _do_cleanup():
                                    cdlg.close()
                                    cleanup_state["busy"] = True
                                    cleanup_results.refresh()

                                    def _clean_worker():
                                        ok_c, msg_c, _ = manager.run_legacy_cleanup(selected)
                                        cleanup_state["scan"] = manager.scan_legacy_cleanup()
                                        cleanup_state["checks"] = {
                                            k: bool(v["items"]) for k, v in cleanup_state["scan"]["categories"].items()
                                        }
                                        cleanup_state["busy"] = False
                                        state.setdefault("pending_notifications", []).append(
                                            ("positive" if ok_c else "warning", msg_c, None)
                                        )
                                        state["refresh_settings_cleanup"] = True

                                    threading.Thread(target=_clean_worker, daemon=True).start()

                                with ui.row().classes("w-full justify-end gap-2 mt-4"):
                                    ui.button("Cancel", on_click=cdlg.close).props("flat no-caps")
                                    ui.button("Clean Up Now", icon="delete_sweep", color="negative", on_click=_do_cleanup).props("unelevated no-caps")
                            cdlg.open()

                        with ui.row().classes("w-full justify-end mt-2"):
                            ui.button(
                                f"Clean Up Selected ({_fmt_size(scan['total_mb'])})",
                                icon="delete_sweep",
                                color="negative",
                                on_click=_confirm_cleanup,
                            ).props("unelevated dense no-caps")

                    cleanup_results()
                    state["cleanup_results_refresh"] = cleanup_results.refresh

        main_content()

    # ==================================================================
    # 1-SECOND LIVE TELEMETRY & UI REFRESH LOOP
    # ==================================================================
    tick_counter = {"n": 0}

    def tick_ui():
        tick_counter["n"] += 1
        manager.update_stats()

        # Sync desktop close guard flag whenever active-server state flips
        if IS_WINDOWS and not _runtime_state["web_mode"] and not _runtime_state["exiting"]:
            has_active = bool(_get_active_server_names())
            if state["js_active_flag"] != has_active:
                state["js_active_flag"] = has_active
                ui.run_javascript(f"window.__idsmHasActiveServers = {'true' if has_active else 'false'};")

        # Drain queued background notifications safely on the UI thread
        pending = state.get("pending_notifications")
        if pending:
            while pending:
                ntype, nmsg, restore_host = pending.pop(0)
                ui.notify(nmsg, type=ntype, multi_line=True)
                if restore_host:
                    open_restore_options_dialog(restore_host)
            instances_grid.refresh()
            if state["selected_host"]:
                detail_drawer_content.refresh()

        if state.pop("refresh_settings_cleanup", False) and state.get("cleanup_results_refresh"):
            try:
                state["cleanup_results_refresh"]()
            except Exception:
                pass

        # System Telemetry Chip
        cpu_p, ram_p, ram_u, ram_t = manager.get_system_stats()
        sys_telemetry_lbl.text = f"CPU {cpu_p:.0f}% · RAM {ram_u}/{ram_t} GB ({ram_p:.0f}%)"

        # Tailscale Pill (cached every 15s)
        ts = manager.refresh_tailscale_status()
        if ts.get("connected"):
            ts_dot.classes(replace="w-2 h-2 rounded-full bg-emerald-500")
            ts_pill_lbl.text = f"Tailscale · {ts['ip']}"
        elif ts.get("available"):
            ts_dot.classes(replace="w-2 h-2 rounded-full bg-amber-500")
            ts_pill_lbl.text = "Tailscale · Offline"
        else:
            ts_dot.classes(replace="w-2 h-2 rounded-full bg-slate-400")
            ts_pill_lbl.text = "Tailscale"

        # Update Available / Startup Check Banner & Header Pill
        is_chk = bool(manager.update_status.get("is_checking"))
        is_upd = bool(manager.update_status.get("is_updating"))
        upd_avail = bool(manager.update_status.get("update_available"))
        upd_pill_btn.set_visibility(is_chk or is_upd or upd_avail)
        if is_chk:
            upd_pill_btn.text = "Checking Updates..."
        elif is_upd:
            upd_pill_btn.text = "Updating..."
        elif manager.update_status.get("waiting_for_empty"):
            upd_pill_btn.text = "Update Pending"
        else:
            upd_pill_btn.text = "Update Available"

        show_banner = (is_chk or is_upd) and state["view"] != "updates"
        update_banner.set_visibility(show_banner)
        if show_banner:
            banner_title.text = "Checking Steam for Icarus Updates..." if is_chk else "Updating Shared Server_Master..."
            last_line = manager.update_log_lines[-1] if (is_upd and manager.update_log_lines) else manager.update_status.get("message", "")
            banner_sub.text = last_line
            if is_chk:
                banner_prog.props("indeterminate rounded color=primary")
            else:
                banner_prog.props(remove="indeterminate")
                banner_prog.value = manager.update_status.get("progress", 0.0)

        # Refresh instances banner automatically when Server_Master install or download state changes
        cur_master = manager.is_master_installed()
        cur_upd = bool(manager.update_status.get("is_updating"))
        if cur_master != state["last_master_installed"] or (not cur_master and cur_upd != state["last_is_updating"]):
            state["last_master_installed"] = cur_master
            state["last_is_updating"] = cur_upd
            if state["view"] == "instances":
                instances_grid.refresh()
            if state["selected_host"]:
                detail_drawer_content.refresh()

        # Live-update compact Instance Cards without full DOM rebuild (only when Instances view is mounted)
        if state["view"] == "instances":
            for name, refs in list(state["card_refs"].items()):
                d = manager.hosts.get(name)
                if not d or refs["uptime_lbl"].is_deleted:
                    state["card_refs"].pop(name, None)
                    continue
                s = d.get("settings", {})
                status = d.get("status", "Offline")
                dot_hex, _, status_text = _status_meta(status)
                is_running = status in ("Starting...", "Ready", "Running", "Saving...")
                players = d.get("players_online", 0)
                max_p = s.get("max_players", 8)

                refs["dot"].style(f"background: {dot_hex};")
                refs["st_lbl"].text = f"{status_text} · {d.get('save_file') or 'New World (In-Game)'}"
                refs["p_lbl"].text = f"{players}/{max_p}"
                p_cls = "items-center gap-1 px-2.5 py-1 rounded-full shrink-0 " + (
                    "bg-[#006FFF]/15 text-[#006FFF]" if players > 0 else "idsm-surface-muted idsm-muted"
                )
                refs["p_pill"].classes(replace=p_cls)
                refs["uptime_lbl"].text = f"Uptime {d.get('uptime', '00:00:00')}"
                refs["cpu_lbl"].text = d.get("cpu", "0%")
                refs["cpu_bar"].value = min(1.0, d.get("cpu_num", 0.0) / 100.0)
                refs["ram_lbl"].text = d.get("ram", "0 MB")
                refs["ram_bar"].value = min(1.0, d.get("ram_mb", 0) / 8192.0)

                refs["btn_power"].props(f"icon={'stop' if is_running else 'play_arrow'} flat round dense size=sm color={'warning' if is_running else 'positive'}")

                # Refresh segmented timeline bar every 5 seconds
                if tick_counter["n"] % 5 == 0:
                    refs["timeline"].content = _build_timeline_html(name, status)

        # Live-update Open Instance Inspector Drawer
        dref = state["detail_refs"]
        if dref and dref.get("host") in manager.hosts and state["selected_host"] == dref.get("host"):
            if dref["uptime"].is_deleted:
                state["detail_refs"].clear()
            else:
                hn = dref["host"]
                hd = manager.hosts[hn]
                hs = hd.get("settings", {})
                _, badge_cls, st_txt = _status_meta(hd.get("status", "Offline"))
                dref["status_badge"].text = st_txt
                dref["status_badge"].classes(replace=f"text-xs font-semibold px-2 py-0.5 rounded-full {badge_cls}")
                dref["players"].text = f"{hd.get('players_online', 0)} / {hs.get('max_players', 8)}"
                dref["cpu"].text = hd.get("cpu", "0%")
                dref["ram"].text = hd.get("ram", "0 MB")
                dref["uptime"].text = hd.get("uptime", "00:00:00")
                dref["saved"].text = f"Last saved: {hd.get('last_saved', 'Never')}"
                if tick_counter["n"] % 3 == 0 and state["selected_tab"] == "overview":
                    _refresh_console(hn)

        # Live-update SteamCMD console view
        if state["view"] == "updates" and state.get("update_log_box") and not state["update_log_box"].is_deleted:
            us = manager.update_status
            state["update_log_box"].text = "\n".join(manager.update_log_lines) or "Ready."
            if state.get("update_progress") and not state["update_progress"].is_deleted:
                state["update_progress"].value = us.get("progress", 0.0)
            if state.get("update_status_lbl") and not state["update_status_lbl"].is_deleted:
                state["update_status_lbl"].text = (
                    f"Local Build: {us.get('local_build') or 'Not Installed'} · "
                    f"Remote Build: {us.get('remote_build') or 'Unknown'} · {us.get('message')}"
                )

    ui.timer(1.0, tick_ui)


# ----------------------------------------------------------------------
# Desktop Window Launcher & Entrypoint
# ----------------------------------------------------------------------
def _find_free_port(preferred: int = 8080) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex(("127.0.0.1", preferred)) != 0:
            return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _launch_windows_app_window(url: str, delay: float = 1.2) -> None:
    """Open URL in a sleek chromeless Edge/Chrome app window on Windows desktop."""
    if delay > 0:
        time.sleep(delay)
    browser_candidates = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("chrome"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for exe in browser_candidates:
        if exe and os.path.exists(exe):
            try:
                subprocess.Popen(
                    [exe, f"--app={url}", "--window-size=1360,820"],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                return
            except Exception:
                continue
    webbrowser.open(url)


def _handle_signal(signum, frame):
    manager.shutdown()
    os._exit(0)


def main():
    parser = argparse.ArgumentParser(description="Icarus Dedicated Server Manager (IDSM)")
    parser.add_argument("--web", action="store_true", help="Run in headless web server mode (default in Docker/Linux)")
    parser.add_argument("--host", default=None, help="Bind host override")
    parser.add_argument("--port", type=int, default=None, help="Bind port override")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open desktop window/browser")
    args = parser.parse_args()

    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    web_mode = args.web or IS_DOCKER or not IS_WINDOWS
    env_port = int(os.environ.get("IDSM_PORT", "8080"))
    _runtime_state["web_mode"] = web_mode

    app.on_startup(_trigger_autostart_once)
    app.on_shutdown(manager.shutdown)
    app.on_connect(_on_client_connect)
    app.on_disconnect(_on_client_disconnect)

    if web_mode:
        bind_host = args.host or os.environ.get("IDSM_HOST", "0.0.0.0")
        bind_port = args.port or env_port
        ui.run(
            host=bind_host,
            port=bind_port,
            title="IDSM — Icarus Dedicated Server Manager",
            dark=manager.app_settings.get("appearance_mode", "Dark") == "Dark",
            show=False,
            show_welcome_message=False,
            reload=False,
            storage_secret=STORAGE_SECRET,
        )
    else:
        bind_host = args.host or "127.0.0.1"
        bind_port = args.port or _find_free_port(env_port)
        _runtime_state["desktop_url"] = f"http://{bind_host}:{bind_port}"

        # Prefer pywebview native mode if installed; otherwise use sleek chromeless Edge/Chrome app window
        use_native = importlib.util.find_spec("webview") is not None

        if use_native and not args.no_browser:
            ui.run(
                host=bind_host,
                port=bind_port,
                title="IDSM — Icarus Dedicated Server Manager",
                dark=manager.app_settings.get("appearance_mode", "Dark") == "Dark",
                native=True,
                window_size=(1360, 820),
                reload=False,
                storage_secret=STORAGE_SECRET,
            )
        else:
            if not args.no_browser:
                threading.Thread(
                    target=_launch_windows_app_window,
                    args=(f"http://{bind_host}:{bind_port}",),
                    daemon=True,
                ).start()
            ui.run(
                host=bind_host,
                port=bind_port,
                title="IDSM — Icarus Dedicated Server Manager",
                dark=manager.app_settings.get("appearance_mode", "Dark") == "Dark",
                show=False,
                show_welcome_message=False,
                reload=False,
                storage_secret=STORAGE_SECRET,
            )


if __name__ in {"__main__", "__mp_main__"}:
    main()
