# Roadmap

Target: DaaS for individuals — your PC, anywhere. Linux-only.

## Done (this repo)

- Container desktop (XFCE + Brave + dock), noVNC web client, file manager.
- Text + image clipboard both ways, host-timezone clock, persistent home volume.
- Duplex audio (Opus/WebM out, PCM mic in), binary upload, drag-and-drop onto the remote Desktop.
- Local/prod compose split, tunnel + backup + VPS docs.
- **Control plane**: signup/login + TOTP 2FA, one container per user,
  idle suspend/resume, volume snapshots + factory reset, view/control share
  links (view-only protocol-enforced), audit log.
- Hardening: login/register rate limiting, optional `Secure` cookies,
  single-use invite codes, no passwordless sudo in the desktop image.
- Automatic snapshots with optional openssl encryption and R2 upload.
- Binary download (files and folders as .tar.gz) plus a hash manifest
  for sync tooling; pasted files land on the remote Desktop.
- Virtual PDF printer (user-mode CUPS, prints to ~/PDF) and a webcam
  bridge (browser camera -> v4l2loopback, host setup in docs/WEBCAM.md).
- Quotas: memory/CPU/process caps (on by default in prod), disk quota
  (hard on XFS project quotas, measured elsewhere) and metered bandwidth
  with pause-at-cap.
- Real per-user isolation: a private network per desktop, a per-desktop
  agent token, no capabilities / no-new-privileges.
- Idle desktops pause, then stop (RAM freed) and cold-start on the next
  visit, picking up a new image.
- Disaster recovery: snapshots and the (encrypted) control database in
  R2; lost homes come back from R2 on the next visit.
- Password change and self-service account deletion (incl. R2 copies).
- Admin Settings screen: idle times, limits, quotas, backups and R2 at
  runtime (password-confirmed, write-only secrets, R2 and backup checks).

## Phase 1 — Accounts & sessions (demo → product)

- [x] Signup/login + 2FA, one container per user from this image.
- [ ] Per-user subdomains (`user.<domain>`) via reverse proxy + tunnel.
- [x] Idle suspend/resume (the margin lever — idle desktops must freeze).
- [x] Idle stop after a longer idle (RAM freed) with cold start on return.
- [x] Remove passwordless sudo (desktop image ships no sudo at all).
- [x] Auth on the agent's services (per-desktop token from control, plus
  network isolation and the Host/Origin guard).
- [ ] 2FA recovery (backup codes) and admin-side account reset.

## Phase 2 — Feels like my PC

- [x] Audio (WS+Opus bridge; WebRTC still the long-term path).
- [x] File upload/download (binary) through the file API (+ drag-and-drop).
- [x] Image clipboard (text already works).

## Phase 3 — Conversion & retention

- Ready-made images per profile: Study, Dev, Light browsing.
- Plans: included hours/month + bigger CPU/RAM tiers.
- [x] Temporary view/control share links (support, pairing, word of mouth).

## Explicitly out of scope

Windows/macOS hosting, corporate SSO/audit, enterprise SLAs.
