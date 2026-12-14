# Architecture

One `computer` container is a whole PC. The `web` container is a thin client.

```text
browser ──HTTPS──► web (nginx)
   │                 ├─ /            → static React app
   │                 ├─ /novnc/* ──┐ (legacy single-user computer)
   │                 ├─ /websockify ┤
   │                 ├─ /api/* ─────┤
   │                 ├─ /audio/* ───┤
   │                 ├─ /video/* ───┘
   │                 ├─ /c/* ──────► control:8080 (auth API)
   │                 └─ /u/<user>/* ► control:8080 (authed proxy per user)
   │                                   ├─ novnc/websockify → yourdaas-u-<user>:6080
   │                                   ├─ api/ → :7071
   │                                   ├─ audio/ → :7072
   │                                   └─ video/ → :7073
   │
   └─ iframe allow="clipboard-read; clipboard-write" (clipboard needs it)
```

Without the control plane running, the app falls back to legacy
single-user mode (direct `/novnc`, `/api`, `/audio`, `/video` routes).
The prod overlay never starts that legacy desktop (it has no login).

Inside `computer` (`computer/start.sh` is PID 1's script):

```text
Xvfb :1 (1280x800) ──► xfce4-session (wm + panel + desktop, 1 workspace)
                    ──► plank dock (3 pins: Brave, Thunar, terminal)
                    ──► x11vnc :5900 (bound to 127.0.0.1 inside netns; published on loopback)
                    ──► yourdaas-agent (one Rust process, Host/Origin guard on every port):
                          :6080 noVNC files + VNC→WebSocket relay
                          :7071 file API (jailed to $HOME), clipboard, audio devices
                          :7072 audio bridge, :7073 webcam bridge
                    ──► cupsd (unprivileged, localhost:631) → printer "PDF" → ~/PDF
autocutsel ×2 bridges X CLIPBOARD ↔ CUTBUFFER ↔ PRIMARY
```

## Key files

| Path | Role |
|---|---|
| `computer/Dockerfile` | Debian + XFCE + Brave + VNC stack (1.35GB image), `user` (uid 1000), canonical `.desktop` launchers |
| `computer/start.sh` | boot order, plank pins via dconf, Brave Singleton lock cleanup |
| `computer/viewer.html` | chromeless noVNC page (`yourdaas.html` in the image): keyboard focus, right-click passthrough, clipboard bridge |
| `computer/agent/` | `yourdaas-agent`, the computer's services in one binary (~2MB, built in the image's first stage) |
| `computer/agent/src/vnc.rs` | `:6080` noVNC static files + WebSocket ↔ VNC TCP relay (replaces websockify) |
| `computer/agent/src/files.rs` | `:7071` `GET /api/health, /api/files, /api/file, /api/download, /api/manifest`, `POST /api/mkdir`, `POST /api/upload?path=` (raw bytes, atomic, jailed, 1GB cap), audio-device + clipboard bridges |
| `computer/agent/src/media.rs` | `:7072` duplex audio (`/out` Opus/WebM speaker stream, `/mic` PCM16 mic injection), `:7073` webcam (`/cam` → ffmpeg → v4l2loopback, docs/WEBCAM.md) |
| `computer/agent/src/guard.rs` | Host/Origin check in front of every port (no auth in the agent: anti DNS-rebinding / cross-site) |
| `computer/cups/` | `yourdaas-pdf` CUPS backend + PPD for the rootless PDF printer |
| `computer/desktop-files/` | canonical launchers with `StartupWMClass` (grouping depends on these) |
| `computer/xfce/` | panel / wm / icon-theme defaults (first boot seeds; later the home volume wins) |
| `web/src` | `DesktopViewer` (iframe), `FileManager` (file API), `api.ts` (routes) |
| `control/` | auth (password+TOTP), per-user desktops via Docker socket, suspend/resume + idle sweeper, snapshots, share links, audit; HTTP+WS proxy with session/share auth (Python stdlib only) |

## Control plane model

- One computer container per user (`yourdaas-u-<name>`, volume `...-home`,
  network `...-net`), spawned at registration, no published ports
  (reachable only via control, which joins each user network). Control
  sends the desktop's secret (`X-YD-Agent-Token`) on every proxied request;
  desktops run without capabilities and with `no-new-privileges`.
- Sessions: password → 5-min ticket → TOTP → 24h HttpOnly cookie.
- Idle: web beacons genuine input (60s throttle); the sweeper `pause`s past
  `IDLE_MINUTES` (default 30: instant resume, RAM kept) and `stop`s past
  `STOP_IDLE_MINUTES` (default 240: RAM freed). Paused or stopped desktops
  fail closed (409 with `action`); opening the app (or `session/ensure`)
  resumes or cold-starts the desktop and waits until its VNC server is up.
  A stopped desktop whose definition changed (new image, new limits) is
  recreated at that point: the home is a volume, nothing else is kept.
- Snapshots: pause → tar volume (optionally encrypted) → unpause; manual
  and automatic snapshots are capped separately, and the evicted ones are
  deleted in R2 too. Restore stops the container, verifies the archive,
  then wipes/extracts and starts it again.
- Off-host copies (R2): every snapshot, plus the control database
  (encrypted, every `DB_BACKUP_HOURS` and soon after each snapshot). A home
  volume that is missing while its owner has snapshots is rebuilt from the
  newest one still available (downloaded from R2 if needed) on the next
  visit; `server.py recover-db` brings the database back on a new host.
- Disk: `USER_DISK_QUOTA_MB` creates size-limited home volumes when the
  host supports it (XFS project quotas), otherwise it is measured and
  enforced on uploads and snapshots.
- Accounts: password change (other sessions end) and self-service
  deletion (desktop, home, network and snapshots, here and in R2).
- Settings: the environment gives defaults; the admin Settings screen
  (`/c/api/settings`) saves overrides in the `settings` table and applies
  them to the running control at once (limits reach each desktop at its
  next start, through the spec hash). Secrets are write-only.
- Shares (`#/s/<token>`, view|control, TTL): view mode is **protocol-enforced**
  — the WS relay parses the RFB stream and forwards only display requests
  (no Key/Pointer/CutText); `/mic`, `/video` and the file API are refused.
  Control shares are full interaction.

## Data & persistence

- Named volume `yourdaas-home` → `/home/user`: files, Brave profile, XFCE/plank config. Survives `down`, `up --build`, image rebuilds.
- `down -v` destroys it on purpose (pristine-boot recipe).
- Anything outside `/home/user` is ephemeral.

## Production mapping

Local compose binds loopback ports. The prod overlay drops them and adds
`cloudflared`; Cloudflare (DNS/CDN/Access) + R2 snapshots wrap around the
same two containers. See `deploy/`.
