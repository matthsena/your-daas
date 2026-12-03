# Security Policy

## Trust model (multi-user MVP)

- **Passwords**: PBKDF2-SHA256 (200k rounds), per-user salt. **2FA**: TOTP
  (SHA-1, 30s, ±1 window) mandatory at registration; secret shown once.
- **Sessions**: 32-byte random tokens, HttpOnly + SameSite=Lax cookies,
  24h expiry. No "remember me".
- **Per-user isolation**: one container + one volume per user, no published
  ports. Browsers reach desktops only through the control proxy, which
  checks owner session (or share token) per request.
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
- **First user is admin** (sees all audit rows). There is no user deletion
  yet — remove containers/volumes/rows manually if needed.
- **Registration gating**: set `REQUIRE_INVITE=1` so only single-use
  invite codes (admin-generated in the Console) can create accounts.
  Without it, registration stays open to anyone who reaches the app.
- **Share tokens live in URLs** (`#/s/...` for the page, `?token=` for the
  proxied stream): they land in browser history and nginx access logs.
  Treat share URLs as secrets; redact/tokenize logs before sharing them.
- **No password change yet**; rotate by re-registering (documented follow-up
  alongside user deletion).
- **Suspend is `docker pause`** (RAM retained, zero CPU) — not encrypted
  hibernation. Snapshots are tarballs, openssl-encrypted when
  `BACKUP_PASSPHRASE` is set (keep that passphrase: restores need it).
  Restore verifies (and decrypts) the archive before wiping the volume.
- **The computer's own services (yourdaas-agent: noVNC relay, file API,
  audio and webcam bridges) have no auth**; they rely on network isolation
  plus a Host/Origin guard on every port (`computer/agent/src/guard.rs`):
  no wildcard CORS, foreign origins and rebound hostnames get 403 — the
  VNC socket included, which websockify used to leave open to any page in
  the user's browser. Production disables the legacy desktop entirely
  (prod overlay); per-user desktops publish no ports.

## Reporting a vulnerability

Open a GitHub Security Advisory on this repo (preferred). Do not open a
public issue for unpatched vulnerabilities.
