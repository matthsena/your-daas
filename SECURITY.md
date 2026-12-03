# Security Policy

## Trust model (multi-user MVP)

- **Passwords**: PBKDF2-SHA256 (200k rounds), per-user salt. **2FA**: TOTP
  (SHA-1, 30s, ±1 window) mandatory at registration; secret shown once.
- **Sessions**: 32-byte random tokens, HttpOnly + SameSite=Lax cookies,
  24h expiry. No "remember me".
- **Per-user isolation**: one container + one volume per user, no published
  ports. Browsers reach desktops only through the control proxy, which
  checks owner session (or share token) per request.
  - **Network**: every desktop sits alone on its own bridge network (a /28
    of `USER_NET_POOL`), shared only with control. A desktop cannot resolve
    or reach another user's desktop, nor the compose network (web, the
    snapshot store, S3 endpoints on it). Control moves desktops created
    before this onto their own network at startup.
  - **Agent token**: control gives each desktop a random secret
    (`YD_AGENT_TOKEN`, kept out of the desktop session's environment) and
    sends it on every proxied request; the agent refuses anything without
    it, whatever the Host. A misconfigured network alone does not expose
    one user's files or screen to another.
  - **No privileges**: desktops run as uid 1000 with every capability
    dropped, `no-new-privileges` (setuid binaries gain nothing) and a
    process cap (`USER_PIDS_LIMIT`, default 4096) against fork bombs.
    Memory/CPU caps (`USER_MEM_LIMIT`, `USER_NANO_CPUS`) are on by default
    in the prod overlay.
- **View-only shares are enforced, not cosmetic**: for view tokens the WS
  relay parses the client→server RFB stream itself (handshake, then every
  message, across WebSocket frame boundaries) and forwards only display
  requests; Key/Pointer/CutText (and other input) messages are dropped,
  and an unknown message or protocol version closes the connection (fail
  closed). `/mic`, `/video` and the file API are refused for view tokens.
- **Proxy hygiene**: the control proxy strips `Cookie`, `Authorization`
  and `Origin` before a request reaches a user's container, and drops any
  `Set-Cookie` a container answers with. A desktop never sees the session
  of the person viewing it.
- **Audit**: every auth, lifecycle, snapshot, share, and reset action is
  logged with actor, IP, and user-agent.

## Known sharp edges (do not hand-wave these)

- **Docker socket**: control mounts `/var/run/docker.sock`. The `:ro` flag
  on that bind does **not** make the API read-only (it only stops the
  socket file from being replaced): anyone with code execution in the
  control container owns the host's Docker. Keep control minimal, dependency-free, and never expose its port
  beyond loopback/tunnel. A rootless socket or scoped proxy (e.g. socket
  proxy with POST-only-allowlist) is the follow-up.
- **Rate limiting**: login/register/TOTP attempts are capped per client
  IP (`RATE_LIMIT_ATTEMPTS` per `RATE_LIMIT_WINDOW_SEC`). Keep a stricter
  limit at the tunnel/edge for distributed attacks. Behind the tunnel
  nginx takes the client IP from `CF-Connecting-IP`, trusted only from
  private ranges: do not publish the web port on a network where untrusted
  private-range clients could forge that header.
- **Cookies `Secure`**: on by default in the prod overlay
  (`COOKIE_SECURE=1`); off in the loopback dev stack.
- **User content is served from the app's origin**: `/u/<user>/...` is
  proxied same-origin, and a user controls their own container (they can
  replace what answers on its ports). A page from someone else's desktop,
  opened through a share link, runs with the app's origin and can call the
  control API with the viewer's cookie. Only open share links from people
  you trust; per-user subdomains (roadmap) are the real fix.
- **First user is admin**: sees all audit rows **and can open any user's
  desktop** (support access, every proxied request is authorized as the
  owner's). Treat the admin account like a root password.
- **Accounts**: password change needs the current password and signs out
  every other session. Account deletion needs password + TOTP and removes
  the desktop, home volume, network and every snapshot (on the host and in
  R2); audit rows stay, unlinked from the account id, because access logs
  must be kept. The only admin cannot delete the account while other users
  exist. Losing the TOTP device still means an admin-side reset (roadmap).
- **Registration gating**: set `REQUIRE_INVITE=1` so only single-use
  invite codes (admin-generated in the Console) can create accounts.
  Without it, registration stays open to anyone who reaches the app.
- **Share tokens live in URLs** (`#/s/...` for the page, `?token=` for the
  proxied stream): they land in browser history and nginx access logs.
  Treat share URLs as secrets; redact/tokenize logs before sharing them.
- **Suspend is `docker pause`** (RAM retained, zero CPU), then `docker
  stop` after `STOP_IDLE_MINUTES` — neither is encrypted hibernation.
  Snapshots are tarballs, openssl-encrypted when `BACKUP_PASSPHRASE` is set
  (keep that passphrase: restores need it, and so does recovering the
  control database, which is only uploaded encrypted). Restore verifies
  (and decrypts) the archive before wiping the volume.
- **The computer's own services (yourdaas-agent: noVNC relay, file API,
  audio and webcam bridges) have no user auth**: per-user desktops require
  control's per-desktop token (above); every port also has a Host/Origin
  guard (`computer/agent/src/guard.rs`): no wildcard CORS, foreign origins
  and rebound hostnames get 403 — the VNC socket included, which websockify
  used to leave open to any page in the user's browser. The legacy
  single-user desktop has no token; production disables it entirely (prod
  overlay); per-user desktops publish no ports.
- **Desktops reach the internet**, like any computer, and through it
  whatever the host exposes: bind host services to 127.0.0.1 (not reachable
  from containers), and on a VPS drop the provider's metadata endpoint:
  `iptables -I DOCKER-USER -s 10.213.0.0/16 -d 169.254.169.254 -j DROP`
  (adjust to `USER_NET_POOL`).
- **Settings screen** (admin only): saving always asks for the admin's
  password, so a stolen session cannot point backups at another bucket or
  change their passphrase. Secrets (backup passphrase, R2 secret key) are
  write-only: the API only says whether one is set, and the audit log
  records that they changed, never their value. Saved values live in the
  control database (on the host, like `.env`) and in its encrypted copy in
  R2. Earlier backup passphrases are kept there so older snapshots still
  restore. The device path for webcams is limited to `/dev/videoN`.
  Images, the desktop network pool and the cookie flags stay `.env`-only.
- **Disk quota is only hard on XFS** with project quotas (see
  deploy/VPS.md). Elsewhere `USER_DISK_QUOTA_MB` is measured every
  `DISK_SWEEP_MINUTES` and blocks uploads and snapshots, but a user can
  still fill the host's disk from inside the desktop. The admin console
  shows which mode is active.

## Reporting a vulnerability

Open a GitHub Security Advisory on this repo (preferred). Do not open a
public issue for unpatched vulnerabilities.
