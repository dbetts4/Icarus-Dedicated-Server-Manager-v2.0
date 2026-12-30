# IDSM — Icarus Dedicated Server Manager

An easy-to-use dedicated server manager for Icarus. Run it as a standalone app on Windows, or 24/7 on your Unraid / Docker server with a clean web dashboard. Both versions share the exact same interface and features.

---

## What It Does

- Clean, compact dashboard (Light & Dark themes) showing live player counts, CPU/RAM usage, and server uptime at a glance.
- Save massive disk space: downloads the ~10.5 GB Icarus server files once and shares them across all of your servers, while keeping each world's settings, saves, and logs separate.
- Automatic updates: checks for weekly Icarus updates on startup and in the background, waiting until all players disconnect before updating and restarting your servers.
- Live server console: view each server's live log directly in the app with automatic "Ready" status detection.
- Automatic backups & easy restore: creates backups on launch, stop, and player disconnect. Add notes to any backup, limit how many old backups are kept, and safely test a restore before choosing to keep, save as a new world, or discard it.
- Easy migration: upload and download world saves, server configs, and entire backup folders right from your browser.
- Built-in Tailscale (Docker/Unraid): connect to your dashboard and join your servers remotely without messing with router port forwarding.
- Discord notifications & optional dashboard password lock.
- Built-in cleanup tool for users upgrading from older versions of IDSM.

---

## Quick Jump

- [Windows Desktop Setup](#windows-desktop-setup)
- [Unraid & Docker Setup](#unraid--docker-setup)
- [Updating IDSM](#updating-idsm)
- [Remote Play with Tailscale](#remote-play-with-tailscale-dockerunraid)
- [How to Use IDSM](#how-to-use-idsm)
- [Moving Servers from Desktop to Unraid](#moving-servers-from-desktop-to-unraid)
- [Joining Your Server](#joining-your-server)
- [Common Questions & Troubleshooting](#common-questions--troubleshooting)

---

## Windows Desktop Setup

### What You Need First
1. Download [SteamCMD for Windows](https://developer.valvesoftware.com/wiki/SteamCMD) and unzip it into `C:\SteamCMD\`.
2. Double-click `C:\SteamCMD\steamcmd.exe` once so it finishes its first-time setup, then type `quit` and press Enter.
3. Optional: have an existing `.json` world save ready to upload, or create a brand-new world directly in-game after starting your server.

### Installing & Running
1. Download `IDSM.exe` from the Releases page.
2. Put `IDSM.exe` in a folder where you want your server files stored (for example, `C:\IcarusServerManager\`).
3. Double-click `IDSM.exe`.
   - On first launch, IDSM automatically downloads the Icarus server files (~10.5 GB) via SteamCMD.
   - Windows Firewall permissions are set up automatically when you start a server.
   - Closing the window while a server is running will warn you and offer to safely back up and stop all servers first.

### Upgrading from an Older Version of IDSM?
Place the new `IDSM.exe` in your existing folder, open it, and go to `Settings -> Legacy Upgrade & Storage Cleanup -> Scan for Old Files`. It will safely find and remove old v1/v2 scripts, duplicate ~10 GB installs, and unused folders without touching your world saves or backups.

<details>
<summary>Running from Python source or building your own IDSM.exe</summary>

Requires Python 3.10 or newer:

```powershell
git clone https://github.com/dbetts4/Icarus-Dedicated-Server-Manager-v2.0.git
cd Icarus-Dedicated-Server-Manager-v2.0

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# Run the desktop app
python app.py

# Or run as a local web server
python app.py --web --port 8080

# Optional: compile dist\IDSM.exe
pip install pyinstaller
python compile.py
```

</details>

---

## Unraid & Docker Setup

The Docker container runs everything for you automatically (64-bit Wine, SteamCMD, the web dashboard, and optional Tailscale). All of your settings, worlds, and backups are saved safely in your host folders.

### Quick Linux / Unraid Prerequisite
Large Icarus worlds running under Wine need a higher Linux memory map limit than Unraid's default (`65530`). Run this once in your Unraid / Linux terminal (and optionally add it to your Unraid `/boot/config/go` file or User Scripts so it stays set after reboots):
```bash
sysctl -w vm.max_map_count=262144
```

### Option 1: Docker Compose (Easiest)
*(Requires Docker Compose — on Unraid, install the "Docker Compose Manager" plugin from Community Apps, or use Option 2 below.)*

Clone the repository, optionally edit `docker-compose.yml` if you want to change port `8080` or add a Tailscale key, and run:
```bash
git clone https://github.com/dbetts4/Icarus-Dedicated-Server-Manager-v2.0.git
cd Icarus-Dedicated-Server-Manager-v2.0
docker compose up -d
```
Docker Compose builds the image locally and starts the container automatically. Open `http://<Your-Server-IP>:8080` in your browser. On first boot, IDSM automatically downloads the ~10.5 GB Icarus server files via SteamCMD (watch progress on the `Updates & SteamCMD` tab).

### Option 2: Unraid CLI (Build + Run)
Clone the repo into your Unraid `appdata` folder, build the image, and start the container:
```bash
git clone https://github.com/dbetts4/Icarus-Dedicated-Server-Manager-v2.0.git /mnt/user/appdata/icarus-manager/src
cd /mnt/user/appdata/icarus-manager/src
docker build -t idsm:latest .

docker run -d \
  --name IcarusDS-Manager \
  --restart unless-stopped \
  --cap-add=NET_ADMIN --cap-add=NET_RAW --device /dev/net/tun \
  -l net.unraid.docker.webui="http://[IP]:[PORT:8080]" \
  -p 8080:8080/tcp \
  -p 17778-17787:17778-17787/udp \
  -p 27016-27025:27016-27025/udp \
  -v /mnt/user/appdata/icarus-manager/config:/config \
  -v /mnt/user/appdata/icarus-manager/server:/server \
  -v /mnt/user/appdata/icarus-manager/saves:/saves \
  -e PUID=99 \
  -e PGID=100 \
  -e TZ=UTC \
  idsm:latest
```
If port `8080` is already in use on your Unraid server, change `-p 8080:8080/tcp` to `-p 8090:8080/tcp`.

### Option 3: Unraid Docker Template
1. Build the local `idsm:latest` image once using the first three lines of Option 2 above.
2. Copy `unraid-template.xml` to `/boot/config/plugins/dockerMan/templates-user/my-IcarusDS-Manager.xml` on your Unraid server.
3. Open Unraid and go to `Docker -> Add Container`, then select `IcarusDS-Manager` from the Template dropdown.
4. If port `8080` is already used on Unraid, change the Web UI port to an unused port like `8090`, and optionally paste a Tailscale / Headscale Auth Key.
5. Click `Apply`. Once started, click the container icon and choose `WebUI`.

### Folder & Port Overview

| Folder | What It Stores |
| :--- | :--- |
| `/config` | Server settings, backups, and Tailscale login state. |
| `/server` | One shared copy of the Icarus server files (~10.5 GB) plus lightweight server folders. |
| `/saves` | Your Icarus `.json` world saves (you can also upload and download them in the browser). |

| Port | Protocol | Purpose |
| :--- | :--- | :--- |
| `8080` | TCP | IDSM Web Dashboard (can be mapped to any open host port like `8090`). |
| `17778-17787` | UDP | Game ports for up to 10 servers automatically. |
| `27016-27025` | UDP | Query ports for up to 10 servers automatically. |

<details>
<summary>Advanced: Environment Variables</summary>

| Variable | Default | What It Does |
| :--- | :--- | :--- |
| `PUID` / `PGID` | `99` / `100` | File permissions for Unraid (`nobody` / `users`). |
| `TZ` | `UTC` | Your timezone (for example, `America/New_York`). |
| `IDSM_PORT` | `8080` | Internal port for the web dashboard. |
| `IDSM_DASHBOARD_PASSWORD` | *(empty)* | Optional password/PIN to lock the dashboard (can also be set in Settings). |
| `HOST_IP` | *(auto)* | Optional override for your Unraid LAN IP shown in Direct Connect. |
| `TAILSCALE_LOGIN_SERVER` | *(empty)* | Optional custom Headscale server URL (e.g., `https://headscale.yourdomain.com`). Leave empty for standard Tailscale. |
| `TAILSCALE_AUTH_KEY` | *(empty)* | Optional Tailscale auth key or Headscale pre-auth key to join your mesh automatically. |
| `TAILSCALE_HOSTNAME` | `icarus-manager` | Name of this container on your Tailnet. |
| `TAILSCALE_USE_SSH` | `true` | Allow Tailscale SSH into the container. |
| `TAILSCALE_ACCEPT_ROUTES` | `true` | Accept routes shared by other devices on your Tailnet. |
| `TAILSCALE_ADVERTISE_ROUTES` | *(empty)* | Optional local subnet to share over Tailscale. |
| `TAILSCALE_STATE_DIR` | `/config/tailscale` | Keeps your Tailscale login saved across container restarts. |

</details>

---

## Updating IDSM

Your worlds, server configs, backups, and Tailscale login all live outside the app/container, so updating will never erase your data. Stop any running Icarus servers inside the dashboard first before updating.

### Windows Desktop
1. Close `IDSM.exe`.
2. Download the latest `IDSM.exe` from the [Releases](https://github.com/dbetts4/Icarus-Dedicated-Server-Manager-v2.0/releases) page.
3. Copy it into your existing IDSM folder and replace the old `IDSM.exe`, then double-click it to launch.

### Unraid / Docker — Option 1: Docker Compose
1. Open your Unraid / Linux terminal and go into the folder where your `docker-compose.yml` file lives (for example):
   ```bash
   cd /mnt/user/appdata/Icarus-Dedicated-Server-Manager-v2.0
   ```
2. Pull the latest files:
   - If you installed with `git clone`, run:
     ```bash
     git pull
     ```
   - If you downloaded a ZIP from GitHub instead, download the new ZIP and overwrite the files in that folder (leave your `docker_data` folder untouched).
3. Rebuild the image and restart the container in one command:
   ```bash
   docker compose up -d --build
   ```

### Unraid / Docker — Option 2: Unraid CLI (`docker build` + `docker run`)
Running `docker build` alone only builds the new image — you also have to remove and recreate the container so it switches onto the new image. Your data in `/mnt/user/appdata/icarus-manager/` stays untouched.

1. Open your Unraid terminal and go into your source folder:
   ```bash
   cd /mnt/user/appdata/icarus-manager/src
   ```
2. Download the updated files:
   - If you cloned with git, run `git pull`.
   - Otherwise copy the new `Dockerfile`, `.dockerignore`, `requirements.txt`, `start.sh`, `manager_engine.py`, and `app.py` into that folder.
3. Rebuild the image:
   ```bash
   docker build -t idsm:latest .
   ```
4. Remove the old container and recreate it with the new image:
   ```bash
   docker rm -f IcarusDS-Manager

   docker run -d \
     --name IcarusDS-Manager \
     --restart unless-stopped \
     --cap-add=NET_ADMIN --cap-add=NET_RAW --device /dev/net/tun \
     -l net.unraid.docker.webui="http://[IP]:[PORT:8080]" \
     -p 8080:8080/tcp \
     -p 17778-17787:17778-17787/udp \
     -p 27016-27025:27016-27025/udp \
     -v /mnt/user/appdata/icarus-manager/config:/config \
     -v /mnt/user/appdata/icarus-manager/server:/server \
     -v /mnt/user/appdata/icarus-manager/saves:/saves \
     -e PUID=99 \
     -e PGID=100 \
     -e TZ=UTC \
     idsm:latest
   ```
   - Adjust `-p 8080:8080/tcp` (for example `-p 8090:8080/tcp`) or `TZ` to match whatever you originally used.
   - If you use Headscale, include `-e TAILSCALE_LOGIN_SERVER="https://your-headscale-url"` and `-e TAILSCALE_HOSTNAME="icarus-manager"` (you do not need a new auth key since your login state is saved in `/config/tailscale`).

### Unraid / Docker — Option 3: Unraid Docker Template
1. Open your Unraid terminal, go into your source folder (`cd /mnt/user/appdata/icarus-manager/src`), pull or copy the updated files, and run:
   ```bash
   docker build -t idsm:latest .
   ```
2. In the Unraid WebUI, go to the `Docker` tab, click `IcarusDS-Manager` -> `Edit`, scroll to the bottom, and click `Apply` (Unraid will recreate the container using the freshly built `idsm:latest` image while keeping all your settings).

*(Optional: after updating via Option 2 or 3, you can run `docker image prune -f` to delete the old replaced image and reclaim disk space.)*

---

## Remote Play with Tailscale (Docker/Unraid)

Tailscale lets you and your friends access the dashboard and join your servers from anywhere privately — no router port forwarding required.

1. Create an Auth Key in your [Tailscale Admin Console](https://login.tailscale.com/admin/settings/keys).
2. Paste that key into the `TAILSCALE_AUTH_KEY` setting when creating the container.
3. If your Tailscale account requires device approval, open your container logs (`docker logs IcarusDS-Manager`) and approve the new `icarus-manager` machine in Tailscale.
4. Once approved, Tailscale saves its login inside `/config/tailscale`, so it stays connected after restarts even if you remove the auth key.
5. A green Tailscale status pill will appear at the top of the dashboard showing your Tailscale IP:
   - Dashboard: `http://<Tailscale-IP>:8080`
   - In-game Direct Connect: `<Tailscale-IP>:<GamePort>` (for example, `100.x.x.x:17778`)

---

## How to Use IDSM

### Sidebar Pages
- `Instances`: Your main overview screen. Each card shows the server status, player count, uptime bar, and CPU/RAM usage, plus quick buttons to start/stop or copy the IP. Click any card to open its full menu.
- `Prospect Saves`: Drag and drop `.json` world saves to upload them, download copies to your PC, or delete old saves. On Windows, you can also switch between dedicated saves and your local Steam single-player saves.
- `Updates & SteamCMD`: Check for game updates, run manual updates, and view the live SteamCMD log.
- `Network & Tailscale`: View and copy your Public, Local LAN, and Tailscale IPs, plus see all ports in use.
- `Settings`: Switch Light/Dark mode, set how many backups to keep per world, toggle startup & background auto-updates, set a dashboard password, export/import configs, or run Legacy Cleanup.

### Creating Your First Server
1. Click `+ New Instance` in the top-right corner.
2. Give your server a name.
3. Pick an existing world save from the dropdown, drag and drop a `.json` save file right inside the popup to upload it, or leave it on `(Create New World In-Game)` to start fresh and create your world from inside Icarus.
4. Click `Create Instance`. Ports are assigned automatically.
5. Click the new server card to adjust passwords, player limit, tick rate, respawn settings, or Discord webhooks under `Config`, then click `Start`.

### Inside a Server Card's Menu
Click any server card to slide open its detail panel:
- `Overview`: Live player count, CPU, RAM, uptime, one-click connect links, Auto-Start switch, and the live server console log.
- `Config`: Server name, passwords, ports, max players, foliage/stone respawn, save frequency, tick rate, idle shutdown, custom launch args, and Discord webhook alerts.
- `Backups`: Create a manual backup with an optional note, add or edit notes on existing backups, download any backup, or restore an older save. When you stop a restored session, IDSM asks whether you want to overwrite your original save, save it as a new world, or discard the test session.
- `Manage`: See disk space used, export that server's config, import multiple backups (from a folder, `.zip`, or individual files), or delete the server without touching your saves or backups.

---

## Moving Servers from Desktop to Unraid

You can move all of your existing Windows desktop servers over to Unraid in a couple of minutes:

1. On your Windows app, go to `Settings -> Export All Configs` to save `host_configs.json`.
2. Open your Unraid WebUI and click `+ New Instance -> Import Config`.
3. Drop your `.json` world save files into step 1, then drop `host_configs.json` (or a `ServerSettings.ini` file) into step 2. All of your servers and settings will be created automatically.
4. Optional: To bring your old backups over too, click a server card, open `Manage -> Import Backups`, click `Select Backup Folder`, and pick that world's folder inside your desktop `Backups` directory.

---

## Joining Your Server

- On your home network (LAN): Open Icarus, go to `Join -> Dedicated Servers -> LAN`, or use Direct Connect with `<Your-LAN-IP>:<GamePort>`.
- Over Tailscale: Make sure Tailscale is running on your gaming PC, then use Direct Connect with `<Tailscale-IP>:<GamePort>`.
- Over the public internet: Forward the UDP game and query ports (for example `17778` and `27016`, or `17778-17787` and `27016-27025`) on your router to your server's LAN IP. Share `<Public-IP>:<GamePort>` with friends for Direct Connect. Note that many home routers do not let you connect to your own Public IP from inside your own home network — use LAN or Tailscale when playing at home.

---

## Common Questions & Troubleshooting

- Port 8080 is already used on my Unraid server:
  Leave the container's internal port at `8080` and map an open host port like `8090` (`-p 8090:8080/tcp`). Open the dashboard at `http://<Unraid-IP>:8090` on LAN, or `http://<Tailscale-IP>:8080` over Tailscale.
- The container started, but the web page won't open:
  Check the container logs (`docker logs IcarusDS-Manager`). If you enabled Tailscale and your account requires device approval, approve the machine in your Tailscale Admin Console so startup can finish.
- My server appears twice in the Icarus LAN tab:
  This is normal when both your home network and Tailscale are connected at the same time — Steam simply sees the same server over both connections.
- Can I update the game while a server is running?
  Because all servers share one master copy of the game files, updates wait until servers are empty. IDSM handles this automatically in the background, or you can click `Force Stop & Update All` on the Updates page to back up, stop, update, and restart right away.

<details>
<summary>Project File Overview (for developers)</summary>

| File | Purpose |
| :--- | :--- |
| `app.py` | NiceGUI user interface (runs as a desktop window on Windows and a web server in Docker). |
| `manager_engine.py` | Core server engine (shared storage, SteamCMD updates, Wine/Windows process control, backups, restore, config import/export, legacy cleanup). |
| `compile.py` | Builds the standalone Windows `IDSM.exe`. |
| `requirements.txt` | Python dependencies. |
| `Dockerfile` & `start.sh` | Docker container definition and startup script. |
| `docker-compose.yml` | Ready-to-use Docker Compose file. |
| `unraid-template.xml` | Unraid Docker template. |

</details>
