#!/usr/bin/env python3
"""YourDaaS control plane: auth (password+TOTP), per-user desktops, suspend,
snapshots, share links, audit. Proxies HTTP+WS to each user's computer with
session/share auth. stdlib only.

Routes:
  /c/api/health, /c/api/users/register
  /c/api/session, /c/api/session/totp, /c/api/session/logout
  /c/api/me, /c/api/heartbeat, /c/api/me/password, /c/api/me/delete
  /c/api/session/suspend, /c/api/session/resume, /c/api/session/ensure
  /c/api/snapshots...  /c/api/reset
  /c/api/settings, /c/api/settings/r2-test, /c/api/settings/backup-now  (admin)
  /c/api/shares...     /c/api/audit
  /u/<slug>/*  proxied to that user's computer (session owner/admin, or
               ?token= share token; view shares are protocol-enforced)

CLI:  server.py recover-db [--force]   control database back from R2
"""

import hashlib
import hmac
import ipaddress
import json
import http.client
import math
import os
import re
import secrets
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import db
import totp
from docker import Docker

def _env_cpus() -> float:
    try:
        return round(int(os.environ.get("USER_NANO_CPUS") or 0) / 1e9, 3)
    except ValueError:
        return 0.0


# Startup values from the environment. The ones in SETTINGS (below) are
# only defaults: the admin Settings screen can override them at runtime.
CFG = {
    "db": os.environ.get("CONTROL_DB", "/data/control.db"),
    "snap_dir": os.environ.get("SNAP_DIR", "/snapshots"),
    "sock": os.environ.get("DOCKER_SOCK", "/var/run/docker.sock"),
    "port": int(os.environ.get("PORT", "8080")),
    "computer_image": os.environ.get("COMPUTER_IMAGE", "yourdaas/computer:local"),
    "helper_image": os.environ.get("HELPER_IMAGE", "yourdaas/computer:local"),
    "snap_volume": os.environ.get("SNAP_VOLUME", "yourdaas-snapshots"),
    "idle_minutes": int(os.environ.get("IDLE_MINUTES", "30")),
    "session_hours": int(os.environ.get("SESSION_HOURS", "24")),
    "sweep_sec": int(os.environ.get("SWEEP_SEC", "60")),
    # Brute-force guard for login/register/TOTP (per client IP).
    "rate_attempts": int(os.environ.get("RATE_LIMIT_ATTEMPTS", "20")),
    "rate_window_sec": int(os.environ.get("RATE_LIMIT_WINDOW_SEC", "300")),
    # Set COOKIE_SECURE=1 when the app is only reached over HTTPS.
    "cookie_secure": os.environ.get("COOKIE_SECURE", "") in ("1", "true"),
    # Set REQUIRE_INVITE=1 to gate registration behind single-use invites.
    "require_invite": os.environ.get("REQUIRE_INVITE", "") in ("1", "true"),
    # >0: sweeper takes an automatic snapshot per user at this interval.
    "auto_snapshot_hours": float(os.environ.get("AUTO_SNAPSHOT_HOURS", "0")),
    # Snapshots are openssl-encrypted when this is set (also required to
    # decrypt on restore); uploads to R2 run when the R2_* set is complete.
    "backup_passphrase": os.environ.get("BACKUP_PASSPHRASE", ""),
    "r2_endpoint": os.environ.get("R2_ENDPOINT", "").rstrip("/"),
    "r2_bucket": os.environ.get("R2_BUCKET", ""),
    "r2_access_key": os.environ.get("R2_ACCESS_KEY_ID", ""),
    "r2_secret_key": os.environ.get("R2_SECRET_ACCESS_KEY", ""),
    "r2_region": os.environ.get("R2_REGION", "auto"),
    # Encrypted copy of the control database in R2 (needs R2_* and
    # BACKUP_PASSPHRASE) at this interval; 0 = off.
    "db_backup_hours": float(os.environ.get("DB_BACKUP_HOURS", "6")),
    # Monthly-ish bandwidth cap per user (MB of container rx+tx); 0 = off.
    "net_quota_mb": int(os.environ.get("USER_NET_MB", "0")),
    # Optional /dev/videoN passed through for the webcam bridge.
    "webcam_device": os.environ.get("WEBCAM_DEVICE", ""),
    # Every desktop gets its own bridge network, shared only with control:
    # a /28 of this range, picked by user id.
    "user_net_pool": os.environ.get("USER_NET_POOL", "10.213.0.0/16"),
    # A desktop idle this long is stopped (RAM freed; the next visit is a
    # cold start of a few seconds, open apps are closed). 0 = never.
    "stop_idle_minutes": int(os.environ.get("STOP_IDLE_MINUTES", "240")),
    # How long ensure waits for a (re)started desktop's screen.
    "boot_timeout_sec": int(os.environ.get("BOOT_TIMEOUT_SEC", "45")),
    # Process/thread cap per desktop (fork bombs); 0 = Docker's default.
    "pids_limit": int(os.environ.get("USER_PIDS_LIMIT", "4096")),
    # Home size cap. Hard when the host supports volume quotas (XFS with
    # project quotas, see deploy/VPS.md), otherwise measured and enforced
    # on uploads and snapshots only. 0 = off.
    "disk_quota_mb": int(os.environ.get("USER_DISK_QUOTA_MB") or 0),
    "disk_sweep_minutes": int(os.environ.get("DISK_SWEEP_MINUTES", "10")),
    # Per-desktop memory (e.g. 4g) and CPU caps; empty/0 = uncapped.
    "mem_limit": os.environ.get("USER_MEM_LIMIT", "").strip(),
    "cpus": _env_cpus(),
}

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,31}$")
SESSION_COOKIE = "yd_session"

# Upstream ports inside every computer container.
UPSTREAM = {"novnc": 6080, "websockify": 6080, "api": 7071, "audio": 7072, "video": 7073}

# VNC client->server message types dropped for view-only shares.
VNC_INPUT_TYPES = {4, 5, 6}  # KeyEvent, PointerEvent, ClientCutText


# View shares see pixels and hear audio — nothing else. Guests must not
# read files, clipboard, or device lists through the proxy (all reachable
# via GET on the file API), so view mode is an explicit allowlist.
def view_allowed(sub: str, is_ws: bool, command: str) -> bool:
    if is_ws:
        return sub.startswith("/websockify") or re.match(r"^/audio/out", sub) is not None
    if command not in ("GET", "HEAD", "OPTIONS"):
        return False
    return (
        sub == "/novnc" or sub.startswith("/novnc/")
        or sub == "/api/health" or sub.startswith("/api/health?")
    )


def vnc_frame_dropped(mode: str, opcode: int, payload: bytes) -> bool:
    """Cheap frame-level pre-check: a view-mode binary frame that starts
    with an input message. Not sufficient on its own (RFB is a byte
    stream, so input can hide later in a frame or span frames):
    RfbViewFilter is the authoritative view-only gate."""
    return mode == "view" and opcode == 0x2 and bool(payload) and payload[0] in VNC_INPUT_TYPES


def client_frame_dropped(mode: str, opcode: int, payload: bytes) -> bool:
    """Fail-closed relay filter for view shares.

    Legit noVNC sends RFB only as single unfragmented binary frames, so a
    text (0x1) or continuation (0x0) frame in view mode can only be an
    attempt to smuggle VNC input past vnc_frame_dropped (which inspects
    binary frames only). Drop those frame kinds outright in view mode.
    """
    if mode == "view" and opcode in (0x0, 0x1):
        return True
    return vnc_frame_dropped(mode, opcode, payload)


class RfbViewFilter:
    """Client->server RFB stream filter for view-only shares.

    WebSocket frames carry an arbitrary slice of the RFB byte stream: one
    frame can hold several messages, and a message can span frames. So
    the stream is parsed here: only whole display messages are forwarded,
    input (key/pointer/clipboard/resize/xvp power ops) is dropped whole,
    and anything unknown raises ValueError so the relay closes the socket
    (fail closed: its length, hence the next message boundary, is unknown).
    Forwarded bytes are always complete allowed messages, so x11vnc parses
    exactly what this filter decided.
    """

    VERSIONS = {b"RFB 003.003\n", b"RFB 003.007\n", b"RFB 003.008\n"}
    MAX_MESSAGE = 1 << 20  # SetEncodings tops out at 4 + 4*65535 bytes

    def __init__(self):
        self._buf = bytearray()
        self._stage = "version"
        self._skip = 0  # bytes still to discard of a dropped message

    def _handshake_len(self) -> int:
        return {"version": 12, "security": 1, "vncauth": 16, "init": 1}[self._stage]

    def _advance(self, chunk: bytes):
        if self._stage == "version":
            if chunk not in self.VERSIONS:
                raise ValueError("unsupported RFB version")
            # 3.3: the server picks the security type, client sends nothing.
            self._stage = "init" if chunk == b"RFB 003.003\n" else "security"
        elif self._stage == "security":
            if chunk[0] == 1:  # None
                self._stage = "init"
            elif chunk[0] == 2:  # VNC auth: 16-byte challenge response
                self._stage = "vncauth"
            else:
                raise ValueError("unsupported RFB security type")
        elif self._stage == "vncauth":
            self._stage = "init"
        else:  # ClientInit (shared flag)
            self._stage = "msgs"

    @staticmethod
    def _message(buf):
        """(length, allowed) of the message at buf[0], or None if more
        header bytes are needed."""
        t = buf[0]
        if t == 0:  # SetPixelFormat
            return 20, True
        if t == 2:  # SetEncodings
            if len(buf) < 4:
                return None
            return 4 + 4 * int.from_bytes(buf[2:4], "big"), True
        if t == 3:  # FramebufferUpdateRequest
            return 10, True
        if t == 4:  # KeyEvent
            return 8, False
        if t == 5:  # PointerEvent
            return 6, False
        if t == 6:  # ClientCutText (negative length = extended clipboard)
            if len(buf) < 8:
                return None
            n = abs(int.from_bytes(buf[4:8], "big", signed=True))
            if n > 1 << 26:
                raise ValueError("clipboard message too large")
            return 8 + n, False
        if t == 150:  # EnableContinuousUpdates
            return 10, True
        if t == 248:  # ClientFence
            if len(buf) < 9:
                return None
            return 9 + buf[8], True
        if t == 250:  # xvp (shutdown/reboot/reset)
            return 4, False
        if t == 251:  # SetDesktopSize
            if len(buf) < 7:
                return None
            return 8 + 16 * buf[6], False
        raise ValueError(f"RFB message type {t} not allowed in view mode")

    def feed(self, data: bytes) -> bytes:
        """Consume client bytes; return the bytes safe to forward."""
        out = bytearray()
        if self._skip:
            n = min(self._skip, len(data))
            self._skip -= n
            data = data[n:]
        self._buf += data
        while self._buf:
            if self._stage != "msgs":
                need = self._handshake_len()
                if len(self._buf) < need:
                    break
                chunk = bytes(self._buf[:need])
                self._advance(chunk)
                del self._buf[:need]
                out += chunk
                continue
            info = self._message(self._buf)
            if info is None:
                break
            length, allowed = info
            if allowed:
                if length > self.MAX_MESSAGE:
                    raise ValueError("RFB message too large")
                if len(self._buf) < length:
                    break
                out += self._buf[:length]
                del self._buf[:length]
            else:
                take = min(length, len(self._buf))
                del self._buf[:take]
                self._skip = length - take
        return bytes(out)


def log(*args):
    print(*args, flush=True)  # unbuffered: docker logs show it right away


# ---------- small http helpers ----------

def client_ip(handler) -> str:
    fwd = handler.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()[:80]
    return handler.client_address[0]


def read_cookies(handler):
    out = {}
    for part in handler.headers.get("Cookie", "").split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            out[k.strip()] = v.strip()
    return out


def send_json(handler, obj, status=200, headers=None):
    body = json.dumps(obj).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    for k, v in (headers or {}).items():
        handler.send_header(k, v)
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


def read_json(handler, limit=65536):
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        length = 0
    if length <= 0 or length > limit:
        return {}
    try:
        return json.loads(handler.rfile.read(length) or b"{}")
    except (json.JSONDecodeError, ValueError):
        return {}


def audit(actor_id, actor_name, action, target, handler):
    db.run(
        "INSERT INTO audit(actor_id,actor_name,action,target,ip,ua,created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (actor_id, actor_name or "", action, target or "",
         client_ip(handler), (handler.headers.get("User-Agent") or "")[:200], db.now()),
    )


# ---------- auth ----------

def get_session(handler):
    token = read_cookies(handler).get(SESSION_COOKIE, "")
    if not token:
        return None
    s = db.q("SELECT * FROM sessions WHERE token=?", (token,), one=True)
    if not s or s["expires_at"] < db.now():
        return None
    return s


def current_user(handler):
    s = get_session(handler)
    if not s or s["scope"] != "user":
        return None, None
    u = db.q("SELECT * FROM users WHERE id=?", (s["user_id"],), one=True)
    return u, s


def _session_cookie(value, max_age) -> str:
    secure = "; Secure" if CFG["cookie_secure"] else ""
    return f"{SESSION_COOKIE}={value}; HttpOnly; Path=/; SameSite=Lax; Max-Age={max_age}{secure}"


def set_session_cookie(handler, headers, token, max_age):
    headers["Set-Cookie"] = _session_cookie(token, max_age)


# ---------- rate limiting (auth endpoints, per client IP) ----------

_rate_hits: dict = {}
_rate_lock = threading.Lock()


def rate_limited(handler, bucket: str) -> bool:
    """Record one attempt; True when this IP exceeded the auth budget."""
    ip = client_ip(handler)
    key = f"{bucket}:{ip}"
    now = time.time()
    with _rate_lock:
        hits = [t for t in _rate_hits.get(key, []) if now - t < CFG["rate_window_sec"]]
        hits.append(now)
        _rate_hits[key] = hits
        return len(hits) > CFG["rate_attempts"]


def prune_rate_hits(now=None):
    """Drop buckets whose attempts all aged out (else one entry per IP
    ever seen stays in memory forever)."""
    now = time.time() if now is None else now
    with _rate_lock:
        for key in [k for k, hits in _rate_hits.items()
                    if not hits or now - hits[-1] >= CFG["rate_window_sec"]]:
            del _rate_hits[key]


def slug_of(username: str) -> str:
    return username.lower()


def container_name(username: str) -> str:
    return f"yourdaas-u-{slug_of(username)}"


def volume_name(username: str) -> str:
    return f"yourdaas-u-{slug_of(username)}-home"


# ---------- docker helpers ----------

dock = Docker(CFG["sock"])


def sync_container_state(user):
    """Reconcile db.state with docker reality. Returns state string."""
    cname = user["container"]
    if not cname:
        return "none"
    try:
        info = dock.inspect_container(cname)
    except Exception:
        return user["state"] or "error"
    state = Docker.state_of(info)
    if state != user["state"]:
        db.run("UPDATE users SET state=? WHERE id=?", (state, user["id"]))
    return state


def _parse_bytes(s: str) -> int:
    s = s.strip().lower()
    mul = {"k": 1024, "m": 1024**2, "g": 1024**3}
    if s and s[-1] in mul:
        return int(float(s[:-1]) * mul[s[-1]])
    return int(s)


# Docker states in which a desktop exists but does not run.
STOPPED_STATES = {"created", "exited", "dead", "missing"}

AGENT_TOKEN_HEADER = "X-YD-Agent-Token"

# Hash of everything that defines a desktop container (image, env, limits,
# network): a stopped desktop whose definition changed is recreated.
SPEC_LABEL = "yourdaas.spec"

_user_locks: dict = {}
_user_locks_guard = threading.Lock()


def user_lock(uid):
    """Serializes lifecycle changes of one user's desktop (two tabs
    ensuring at once must not create two networks or containers)."""
    with _user_locks_guard:
        return _user_locks.setdefault(uid, threading.RLock())


def network_name(username: str) -> str:
    return f"yourdaas-u-{slug_of(username)}-net"


def user_subnet(uid: int) -> str:
    """User #uid's /28 of USER_NET_POOL. Explicit subnets, because Docker's
    default address pools run out after about 30 networks."""
    pool = ipaddress.ip_network(CFG["user_net_pool"], strict=True)
    if pool.version != 4 or pool.prefixlen > 28:
        raise RuntimeError("USER_NET_POOL must be an IPv4 range of /28 or larger")
    count = 1 << (28 - pool.prefixlen)
    if not 0 < int(uid) < count:
        raise RuntimeError(f"USER_NET_POOL holds {count - 1} desktops: widen it")
    return str(ipaddress.ip_network((int(pool.network_address) + int(uid) * 16, 28)))


_self_id = None


def self_container_id() -> str:
    """This control container's id ('' when control does not run in a
    container, as in the tests). Compose names the container's host after
    its id; CONTROL_CONTAINER overrides when a hostname is set."""
    global _self_id
    if _self_id is None:
        ref = os.environ.get("CONTROL_CONTAINER") or socket.gethostname()
        info = dock.inspect_container(ref)  # errors propagate: retried next call
        _self_id = (info or {}).get("Id", "")
    return _self_id


def ensure_network(user) -> str:
    """The user's private network exists and control is attached to it."""
    name = network_name(user["username"])
    net = dock.inspect_network(name)
    if net is None:
        try:
            dock.create_network(name, user_subnet(user["id"]),
                                {"yourdaas.owner": user["username"], "yourdaas.managed": "1"})
        except RuntimeError as e:
            if " 409 " not in str(e):
                raise
        net = dock.inspect_network(name) or {}
    me = self_container_id()
    if me and me not in (net.get("Containers") or {}):
        try:
            dock.connect_network(name, me)
        except RuntimeError as e:
            if "already exists" not in str(e):
                raise
    return name


def isolate(user, cname, info):
    """The desktop is on its own network and on no other. Desktops used to
    share the compose network, where any user could reach every other
    user's file API and VNC relay."""
    net = ensure_network(user)
    attached = set(((info or {}).get("NetworkSettings") or {}).get("Networks") or {})
    if net not in attached:
        dock.connect_network(net, cname)
    for other in sorted(attached - {net}):
        dock.disconnect_network(other, cname)


def _container_spec(user, vname):
    """(env, host_config, devices) of a user's desktop, minus its secret."""
    env = []
    if os.environ.get("TZ"):
        env.append(f"TZ={os.environ['TZ']}")
    if CFG["disk_quota_mb"] > 0:
        env.append(f"YD_HOME_QUOTA_BYTES={CFG['disk_quota_mb'] * 1024 * 1024}")
    devices = None
    if CFG["webcam_device"]:
        devices = [{"PathOnHost": CFG["webcam_device"],
                    "PathInContainer": "/dev/video0", "CgroupPermissions": "rwm"}]
    host = {
        "Binds": [f"{vname}:/home/user", "/etc/localtime:/etc/localtime:ro"],
        # The desktop runs as uid 1000 and needs no privilege: no
        # capabilities, and setuid binaries cannot gain any.
        "CapDrop": ["ALL"],
        "SecurityOpt": ["no-new-privileges:true"],
    }
    if CFG["pids_limit"] > 0:
        host["PidsLimit"] = CFG["pids_limit"]
    # Optional per-user caps (Settings, or USER_MEM_LIMIT=4g and
    # USER_NANO_CPUS=2000000000 for 2 CPUs). Unset = host default.
    if CFG["mem_limit"]:
        try:
            host["Memory"] = _parse_bytes(CFG["mem_limit"])
        except (ValueError, OverflowError):
            pass
    if CFG["cpus"] > 0:
        host["NanoCpus"] = int(round(CFG["cpus"] * 1e9))
    if devices:
        # The passed-through node keeps the host's root:video 0660 mode;
        # the desktop runs as uid 1000, so it needs the video group to open it.
        host["GroupAdd"] = ["video"]
    return env, host, devices


def spec_hash(user, vname) -> str:
    env, host, devices = _container_spec(user, vname)
    image = dock.inspect_image(CFG["computer_image"]) or {}
    blob = json.dumps({"image": image.get("Id", CFG["computer_image"]), "env": env,
                       "host": host, "devices": devices,
                       "net": network_name(user["username"])}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def container_outdated(info, user, vname) -> bool:
    labels = (info.get("Config") or {}).get("Labels") or {}
    return labels.get(SPEC_LABEL) != spec_hash(user, vname)


def _create_computer_container(user, cname, vname):
    env, host, devices = _container_spec(user, vname)
    binds = host.pop("Binds")
    net = ensure_network(user)
    # Per-desktop secret: the agent refuses requests without it, so nothing
    # but control can use a desktop's services even if it reached them.
    token = secrets.token_hex(24)
    dock.create_container(
        cname, CFG["computer_image"],
        binds=binds,
        network=net,
        labels={"yourdaas.owner": user["username"], "yourdaas.managed": "1",
                SPEC_LABEL: spec_hash(user, vname)},
        env=env + [f"YD_AGENT_TOKEN={token}"],
        host_extra=host,
        devices=devices,
    )
    db.run("UPDATE users SET container=?, volume=?, agent_token=?, state='created' WHERE id=?",
           (cname, vname, token, user["id"]))


_quota_mode = None


def disk_quota_mode() -> str:
    """'off' (USER_DISK_QUOTA_MB unset), 'hard' (home volumes are created
    size-limited: Docker's local driver on XFS with project quotas) or
    'soft' (no volume quotas on this host: usage is measured, and an
    over-quota home is refused uploads and snapshots, but writes inside
    the desktop cannot be stopped)."""
    global _quota_mode
    if CFG["disk_quota_mb"] <= 0:
        return "off"
    if _quota_mode is None:
        probe = f"yourdaas-quota-probe-{secrets.token_hex(4)}"
        try:
            dock.create_volume(probe, {"size": "16M"})
        except RuntimeError as e:
            if "quota" not in str(e).lower():
                raise  # docker trouble, not an answer: probe again later
            _quota_mode = "soft"
            log("disk quota: no volume quota support on this host (XFS with "
                "project quotas needed); enforcing on uploads and snapshots only")
        else:
            _quota_mode = "hard"
            try:
                dock.remove_volume(probe)
            except Exception:
                pass
    return _quota_mode


def _volume_opts():
    if disk_quota_mode() == "hard":
        return {"size": f"{CFG['disk_quota_mb']}M"}
    return None


def disk_over_quota(user) -> bool:
    quota = CFG["disk_quota_mb"] * 1024 * 1024
    return quota > 0 and int(user.get("disk_used_bytes", -1) or 0) > quota


def ensure_home_volume(user, vname, recover=True) -> bool:
    """Create the home volume when missing (size-limited when the host can).
    A user with snapshots but no home lost the volume (a new host after a
    disaster, or removed by hand): it comes back from the newest snapshot
    still available, fetched from R2 when not on this host. True if created."""
    if dock.inspect_volume(vname) is not None:
        return False
    dock.create_volume(vname, _volume_opts())
    if not recover:
        return True
    cname = container_name(user["username"])
    candidates = [s for s in db.q("SELECT * FROM snapshots WHERE owner_id=?"
                                  " ORDER BY created_at DESC, id DESC", (user["id"],))
                  if snap_on_disk(user["id"], s["name"]) or (s["r2"] and _r2_configured())]
    for snap in candidates:
        try:
            fetch_snapshot(user["id"], snap["name"])
            helper_run_volumes(vname, restore_command(user["id"], snap["name"]), env=restore_env())
        except FileNotFoundError as e:
            # The index can be older than the bucket (a database backup
            # taken before this snapshot was rotated out): try the next.
            log(f"recovery of {user['username']}: {e}")
            continue
        except Exception as e:
            # R2 unreachable, corrupt archive...: booting an empty home now
            # would let the user write into it, and a later recovery would
            # wipe that. Retry on the next visit.
            try:
                dock.remove_volume(vname)
            except Exception:
                pass
            raise RuntimeError(f"recovering the home from {snap['name']} failed: {e}") from e
        _system_audit("desktop.recover", f"{cname} <- {snap['name']}")
        log(f"recovered {user['username']}'s home from {snap['name']}")
        return True
    if candidates:
        _system_audit("desktop.recover-unavailable", cname)
        log(f"recovery of {user['username']}: no snapshot left to restore; fresh home")
    return True


def stop_desktop(cname, timeout=10):
    """Stop (RAM freed). A paused container is unpaused first."""
    try:
        dock.unpause(cname)
    except Exception:
        pass
    dock.stop(cname, timeout=timeout)


def unpause_desktop(user, cname):
    dock.unpause(cname)
    db.run("UPDATE users SET state='running', last_beat=? WHERE id=?", (db.now(), user["id"]))
    # Resuming from the bandwidth cap starts a new metering cycle. Any
    # other resume (idle/manual suspend) keeps the count: wiping it on
    # every idle resume meant the cap could never be reached.
    if net_over_quota(user["net_used_bytes"]):
        db.run("UPDATE users SET net_used_bytes=0 WHERE id=?", (user["id"],))


def agent_headers(user, port) -> dict:
    headers = {"Host": f"{container_name(user['username'])}:{port}"}
    if user.get("agent_token"):
        headers[AGENT_TOKEN_HEADER] = user["agent_token"]
    return headers


def desktop_ready(user) -> bool:
    """The agent answers and the desktop's VNC server is up."""
    conn = http.client.HTTPConnection(container_name(user["username"]), UPSTREAM["api"], timeout=2)
    try:
        conn.request("GET", "/api/health", headers=agent_headers(user, UPSTREAM["api"]))
        res = conn.getresponse()
        data = json.loads(res.read() or b"{}")
        return res.status == 200 and bool(data.get("vnc", True))
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def wait_ready(user, timeout) -> bool:
    deadline = time.monotonic() + timeout
    while not desktop_ready(user):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True


def ensure_desktop(user, wait=False):
    """Idempotent: network, home volume and container exist, and the desktop
    runs (unpaused) on its own network. A stopped desktop whose definition
    changed (new image, new limits) is recreated: nothing runs in it and
    its home is a volume. With wait, 'starting' means the screen was not up
    within BOOT_TIMEOUT_SEC. Returns the state."""
    cname = container_name(user["username"])
    vname = volume_name(user["username"])
    with user_lock(user["id"]):
        ensure_home_volume(user, vname)
        info = dock.inspect_container(cname)
        state = Docker.state_of(info)
        if info is not None and state in STOPPED_STATES and container_outdated(info, user, vname):
            dock.remove_container(cname, force=True)
            info = None
            log(f"recreating {cname}: definition changed")
        if info is None:
            _create_computer_container(user, cname, vname)
            info = dock.inspect_container(cname)
            state = Docker.state_of(info)
        if state == "paused":
            unpause_desktop(user, cname)
            state = "running"
        isolate(user, cname, info)
        if state not in ("running", "restarting"):
            dock.start(cname)
            state = "running"
        db.run("UPDATE users SET container=?, volume=?, state=?, last_beat=? WHERE id=?",
               (cname, vname, state, db.now(), user["id"]))
    if wait:
        fresh = db.q("SELECT * FROM users WHERE id=?", (user["id"],), one=True)
        if not wait_ready(fresh, CFG["boot_timeout_sec"]):
            return "starting"
    return state


def helper_run_volumes(data_volume, cmd, env=None):
    """Run cmd in a throwaway root container (no network) with the
    snapshot volume at /backup and, when given, data_volume at /data."""
    name = f"yourdaas-helper-{int(time.time())}-{secrets.token_hex(4)}"
    binds = [f"{CFG['snap_volume']}:/backup"]
    if data_volume:
        binds.insert(0, f"{data_volume}:/data")
    body = {
        "Image": CFG["helper_image"],
        "Cmd": ["sh", "-c", cmd],
        "Env": env or [],
        "Labels": {"yourdaas.helper": "1"},
        "User": "0:0",
        "HostConfig": {
            "Binds": binds,
            "NetworkMode": "none",
        },
    }
    try:
        cid = dock._req("POST", "/containers/create?name=" + name, body)["Id"]
    except Exception:
        # The daemon may have created it and only the answer got lost.
        try:
            dock.remove_container(name, force=True)
        except Exception:
            pass
        raise
    try:
        dock._req("POST", f"/containers/{cid}/start")
        res = dock.wait(cid, timeout=600)
        logs = dock.logs(cid)
    finally:
        try:
            dock.remove_container(cid, force=True)
        except Exception:
            pass
    if res.get("StatusCode", 1) != 0:
        raise RuntimeError(f"helper failed: {logs[-500:]}")
    return logs.strip().splitlines()[-1] if logs.strip() else ""


# ---------- API handlers ----------

def api_register(handler):
    if rate_limited(handler, "register"):
        return send_json(handler, {"error": "too many attempts, try again later"}, 429)
    body = read_json(handler)
    username = str(body.get("username") or "").strip().lower()
    password = str(body.get("password") or "")
    if not USERNAME_RE.match(username):
        return send_json(handler, {"error": "username: 3-32 chars, a-z 0-9 _ -"}, 400)
    if len(password) < 8:
        return send_json(handler, {"error": "password: min 8 chars"}, 400)
    code = str(body.get("invite") or "").strip()
    # Hash before taking the lock: PBKDF2 is deliberately slow.
    phash, salt = db.hash_password(password)
    secret = totp.new_secret()
    # Check-then-insert must be atomic: two concurrent signups could both
    # become admin, or both spend the same single-use invite.
    with db.transaction():
        uid, err = _register_locked(username, phash, salt, secret, code)
    if err:
        return send_json(handler, {"error": err[1]}, err[0])
    user = db.q("SELECT * FROM users WHERE id=?", (uid,), one=True)
    is_admin = user["is_admin"]
    try:
        state = ensure_desktop(user)
    except Exception as e:
        log(f"register {username}: desktop not created: {e}")
        state = "error"
    audit(uid, username, "register", username, handler)
    audit(uid, username, "desktop.ensure", container_name(username), handler)
    return send_json(handler, {
        "id": uid, "username": username, "is_admin": bool(is_admin),
        "totp_secret": secret,
        "otpauth_url": totp.otpauth_url(secret, username),
        "container_state": state,
        "note": "Save the authenticator secret now; login needs password + TOTP code.",
    }, 201)


def _register_locked(username, phash, salt, secret, code):
    """Body of api_register under db.transaction(): (uid, None) or
    (None, (status, error))."""
    if db.q("SELECT id FROM users WHERE username=?", (username,), one=True):
        return None, (409, "username taken")
    is_admin = 1 if not db.q("SELECT id FROM users LIMIT 1", one=True) else 0
    needs_invite = CFG["require_invite"] and not is_admin
    if needs_invite and not (code and db.q(
            "SELECT code FROM invites WHERE code=? AND used_by IS NULL", (code,), one=True)):
        return None, (403, "a valid invite code is required")
    uid = db.run(
        "INSERT INTO users(username,pass_hash,pass_salt,totp_secret,is_admin,created_at,last_beat)"
        " VALUES (?,?,?,?,?,?,?)",
        (username, phash, salt, secret, is_admin, db.now(), db.now()),
    )
    if needs_invite:
        db.run("UPDATE invites SET used_by=?, used_at=? WHERE code=? AND used_by IS NULL",
               (uid, db.now(), code))
    return uid, None


# Unknown usernames still pay one PBKDF2 round: no timing oracle for
# which accounts exist.
_DUMMY_SALT = "00" * 16


def api_login(handler):
    if rate_limited(handler, "login"):
        return send_json(handler, {"error": "too many attempts, try again later"}, 429)
    body = read_json(handler)
    username = str(body.get("username") or "").strip().lower()
    password = str(body.get("password") or "")
    user = db.q("SELECT * FROM users WHERE username=?", (username,), one=True)
    ok = False
    if user:
        ok = password_ok(user, password)
    else:
        db.hash_password(password, _DUMMY_SALT)
    if not ok:
        audit(None, username, "login.failed", username, handler)
        return send_json(handler, {"error": "invalid credentials"}, 401)
    if user["totp_secret"]:
        ticket = secrets.token_hex(24)
        db.run("INSERT INTO sessions(token,user_id,scope,created_at,expires_at)"
               " VALUES (?,?, 'ticket', ?, ?)",
               (ticket, user["id"], db.now(), db.now() + 300))
        return send_json(handler, {"need_totp": True, "ticket": ticket})
    return _new_user_session(handler, user)


def password_ok(user, password: str) -> bool:
    phash, _ = db.hash_password(password, user["pass_salt"])
    return hmac.compare_digest(phash, user["pass_hash"])


def _new_user_session(handler, user):
    token = secrets.token_hex(32)
    exp = db.now() + CFG["session_hours"] * 3600
    db.run("INSERT INTO sessions(token,user_id,scope,created_at,expires_at)"
           " VALUES (?,?, 'user', ?, ?)", (token, user["id"], db.now(), exp))
    db.run("UPDATE users SET last_beat=? WHERE id=?", (db.now(), user["id"]))
    headers = {}
    set_session_cookie(handler, headers, token, CFG["session_hours"] * 3600)
    audit(user["id"], user["username"], "login", user["username"], handler)
    return send_json(handler, {
        "user": {"id": user["id"], "username": user["username"], "is_admin": bool(user["is_admin"])},
    }, 200, headers)


def api_login_totp(handler):
    if rate_limited(handler, "login"):
        return send_json(handler, {"error": "too many attempts, try again later"}, 429)
    body = read_json(handler)
    ticket = str(body.get("ticket") or "")
    code = str(body.get("code") or "")
    s = db.q("SELECT * FROM sessions WHERE token=? AND scope='ticket'", (ticket,), one=True)
    if not s or s["expires_at"] < db.now():
        return send_json(handler, {"error": "ticket expired, login again"}, 401)
    user = db.q("SELECT * FROM users WHERE id=?", (s["user_id"],), one=True)
    db.run("DELETE FROM sessions WHERE token=?", (ticket,))
    if not user or not totp.verify(user["totp_secret"], code):
        audit(user["id"] if user else None, user["username"] if user else "",
              "login.totp.failed", user["username"] if user else "", handler)
        return send_json(handler, {"error": "invalid code"}, 401)
    return _new_user_session(handler, user)


def api_logout(handler):
    token = read_cookies(handler).get(SESSION_COOKIE, "")
    if token:
        db.run("DELETE FROM sessions WHERE token=?", (token,))
    return send_json(handler, {"ok": True}, 200, {"Set-Cookie": _session_cookie("", 0)})


def user_payload(user):
    state = sync_container_state(user)
    out = {
        "user": {"id": user["id"], "username": user["username"], "is_admin": bool(user["is_admin"])},
        "container": {"name": user["container"], "state": state,
                      "suspended": state == "paused",
                      "stopped": state in STOPPED_STATES},
        "base": f"/u/{slug_of(user['username'])}",
        "idle_minutes": CFG["idle_minutes"],
        "stop_idle_minutes": CFG["stop_idle_minutes"],
        "net_used_bytes": int(user["net_used_bytes"] or 0),
        "net_quota_mb": CFG["net_quota_mb"],
        "disk_used_bytes": int(user.get("disk_used_bytes", -1)),
        "disk_quota_mb": CFG["disk_quota_mb"],
    }
    if user["is_admin"]:
        try:
            out["disk_quota_mode"] = disk_quota_mode()
        except Exception:
            out["disk_quota_mode"] = "unknown"
    return out


def require_user(handler):
    user, _sess = current_user(handler)
    if not user:
        send_json(handler, {"error": "login required"}, 401)
        return None
    return user


# ---------- proxy to user computers ----------

HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailers", "transfer-encoding", "upgrade"}

# Never forwarded to a user's computer. The container is user-controlled
# (its owner can replace the services on these ports), so browser
# credentials must not reach it: an admin, or a guest who is also logged
# in here, would hand over their control-plane session. Origin goes too:
# control already authenticated the request, and the computer services
# reject unexpected browser origins. No WS extensions: frames are relayed
# (and parsed, for view shares) as plain uncompressed data.
STRIP_REQUEST_HEADERS = {"cookie", "authorization", "origin", "sec-websocket-extensions"}

# A user's computer must not plant or overwrite cookies on the app origin;
# Server/Date come from send_response() already.
STRIP_RESPONSE_HEADERS = {"set-cookie", "server", "date"}

UPSTREAM_TIMEOUT = 60


def forward_headers(handler, host, ws=False, token=""):
    """Client headers safe to send upstream, with Host/X-Forwarded-For and
    the desktop's agent token set (a client-sent token never passes)."""
    drop = STRIP_REQUEST_HEADERS | {"host", "x-forwarded-for", AGENT_TOKEN_HEADER.lower()}
    # A WS handshake needs Connection/Upgrade; it never carries a body.
    drop |= {"content-length", "transfer-encoding"} if ws else HOP_HEADERS
    fwd = {k: v for k, v in handler.headers.items() if k.lower() not in drop}
    fwd["Host"] = host
    fwd["X-Forwarded-For"] = client_ip(handler)
    if token:
        fwd[AGENT_TOKEN_HEADER] = token
    return fwd


def resolve_proxy_access(handler, slug):
    """Return (username, mode) with mode in {'full','view','control'} or (None,None)."""
    if not re.match(r"^[a-z0-9][a-z0-9_-]{2,31}$", slug or ""):
        return None, None
    # 1) owner/admin session cookie -> full access
    user, _sess = current_user(handler)
    if user and (slug_of(user["username"]) == slug or user["is_admin"]):
        return user["username"], "full"
    # 2) share token in query -> scoped access
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
    token = (qs.get("token") or [""])[0]
    if token:
        sh = db.q("SELECT * FROM shares WHERE token=?", (token,), one=True)
        if sh and not sh["revoked"] and sh["expires_at"] > db.now():
            owner = db.q("SELECT * FROM users WHERE id=?", (sh["owner_id"],), one=True)
            if owner and slug_of(owner["username"]) == slug:
                return owner["username"], sh["mode"]
    return None, None


def proxy_target(sub):
    """Map /u/<slug>/<sub...> to (upstream_port, upstream_path)."""
    parts = sub.lstrip("/").split("/", 1)
    head = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    if head == "novnc":
        # The computer's agent serves the noVNC files at its root: strip the prefix
        # (same as the legacy nginx location).
        return UPSTREAM["novnc"], f"/{rest}" if rest else "/"
    if head == "websockify":
        return UPSTREAM["websockify"], "/websockify"
    if head == "api":
        return UPSTREAM["api"], f"/api/{rest}" if rest else "/api/"
    if head == "audio":
        return UPSTREAM["audio"], f"/{rest}" if rest else "/"
    if head == "video":
        return UPSTREAM["video"], f"/{rest}" if rest else "/"
    return None, None


SPOOL_THRESHOLD = 64 * 1024 * 1024
MAX_BODY = 1024 * 1024 * 1024 + 65536


def _remove_quietly(path):
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


def read_body_spooled(handler, length):
    """Read a request body, spooling large ones to disk so a 1GB upload
    never balloons proxy RAM. Returns (bytes_or_None, tmp_path_or_None).
    Raises ValueError on a short body: forwarding it with the original
    Content-Length would stall upstream and store a truncated file."""
    if length <= 0:
        return None, None
    if length <= SPOOL_THRESHOLD:
        data = handler.rfile.read(length)
        if len(data) != length:
            raise ValueError("short request body")
        return data, None
    tmp = tempfile.NamedTemporaryFile(prefix="yd-up-", delete=False)
    try:
        remaining = length
        while remaining > 0:
            chunk = handler.rfile.read(min(1048576, remaining))
            if not chunk:
                raise ValueError("short request body")
            tmp.write(chunk)
            remaining -= len(chunk)
        tmp.close()
        return None, tmp.name
    except BaseException:
        tmp.close()
        _remove_quietly(tmp.name)
        raise


def proxy_http(handler, username, mode, port, upath, token=""):
    if mode == "view" and handler.command not in ("GET", "HEAD", "OPTIONS"):
        return send_json(handler, {"error": "view-only share"}, 403)
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        return send_json(handler, {"error": "invalid Content-Length"}, 400)
    if length < 0:
        return send_json(handler, {"error": "invalid Content-Length"}, 400)
    if length > MAX_BODY:
        return send_json(handler, {"error": "body too large"}, 413)
    if handler.command == "OPTIONS" and mode == "view":
        return send_json(handler, {"ok": True})
    try:
        body, spooled = read_body_spooled(handler, length)
    except Exception:
        return send_json(handler, {"error": "failed reading request"}, 400)
    cname = container_name(username)
    conn = http.client.HTTPConnection(cname, port, timeout=UPSTREAM_TIMEOUT)
    try:
        fwd = forward_headers(handler, f"{cname}:{port}", token=token)
        if spooled:
            fwd["Content-Length"] = str(length)
            # skip_host: fwd already carries Host (no duplicate header).
            conn.putrequest(handler.command, upath, skip_host=True, skip_accept_encoding=True)
            for k, v in fwd.items():
                conn.putheader(k, v)
            conn.endheaders()
            with open(spooled, "rb") as f:
                while True:
                    chunk = f.read(1048576)
                    if not chunk:
                        break
                    conn.send(chunk)
        else:
            conn.request(handler.command, upath, body=body, headers=fwd)
        res = conn.getresponse()
    except Exception as e:
        conn.close()
        return send_json(handler, {"error": f"upstream unreachable ({type(e).__name__})"}, 502)
    finally:
        _remove_quietly(spooled)
    # Stream the reply: downloads (whole folders as .tar.gz) can be far
    # larger than RAM, and buffering capped them at 1GB, silently cut.
    try:
        handler.send_response(res.status)
        has_length = False
        for k, v in res.getheaders():
            kl = k.lower()
            if kl in HOP_HEADERS or kl in STRIP_RESPONSE_HEADERS:
                continue
            has_length = has_length or kl == "content-length"
            handler.send_header(k, v)
        handler.end_headers()
        if not has_length:
            handler.close_connection = True  # body is delimited by EOF
        if handler.command != "HEAD":
            while True:
                chunk = res.read(65536)
                if not chunk:
                    break
                handler.wfile.write(chunk)
    except (OSError, http.client.HTTPException):
        handler.close_connection = True
    finally:
        conn.close()


def touch_beat(username):
    db.run("UPDATE users SET last_beat=? WHERE username=?", (db.now(), username))


# ----- websocket relay with view-only RFB filtering -----

WS_VIEW_MAX_FRAME = 1 << 20


def _read_exact(f, n):
    data = f.read(n) if n else b""
    return data if len(data) == n else None


def read_ws_header(f):
    """One frame header: (first_byte, opcode, payload_len, mask, raw) or None at EOF."""
    h = _read_exact(f, 2)
    if h is None:
        return None
    ln = h[1] & 0x7F
    ext = b""
    if ln in (126, 127):
        ext = _read_exact(f, 2 if ln == 126 else 8)
        if ext is None:
            return None
        ln = int.from_bytes(ext, "big")
    mask = b""
    if h[1] & 0x80:
        mask = _read_exact(f, 4)
        if mask is None:
            return None
    return h[0], h[0] & 0x0F, ln, mask, h + ext + mask


def copy_exact(src, write, n) -> bool:
    """Stream exactly n bytes from src to write(); False on early EOF."""
    while n > 0:
        chunk = src.read(min(65536, n))
        if not chunk:
            return False
        write(chunk)
        n -= len(chunk)
    return True


def ws_mask(payload: bytes, key: bytes) -> bytes:
    """XOR with the 4-byte key (masking and unmasking are the same op)."""
    n = len(payload)
    if not n or not key:
        return payload
    k = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(k, "big")).to_bytes(n, "big")


def encode_ws_frame(opcode: int, payload: bytes, masked: bool) -> bytes:
    """Single FIN frame. Client->server frames must be masked (RFC 6455)."""
    ln = len(payload)
    bit = 0x80 if masked else 0
    if ln < 126:
        head = bytes([0x80 | opcode, bit | ln])
    elif ln < 65536:
        head = bytes([0x80 | opcode, bit | 126]) + ln.to_bytes(2, "big")
    else:
        head = bytes([0x80 | opcode, bit | 127]) + ln.to_bytes(8, "big")
    if not masked:
        return head + payload
    key = secrets.token_bytes(4)
    return head + key + ws_mask(payload, key)


def proxy_ws(handler, username, mode, port, upath, token=""):
    """Relay a WebSocket to the user's computer. Full/control traffic is
    copied frame by frame without buffering; view shares go through
    RfbViewFilter and only the display messages it allows are re-framed."""
    cname = container_name(username)
    try:
        up = socket.create_connection((cname, port), timeout=10)
    except Exception as e:
        return send_json(handler, {"error": f"upstream unreachable ({type(e).__name__})"}, 502)
    lines = [f"GET {upath} HTTP/1.1"]
    lines += [f"{k}: {v}" for k, v in
              forward_headers(handler, f"{cname}:{port}", ws=True, token=token).items()]
    lines += ["", ""]
    uf = None
    try:
        up.sendall("\r\n".join(lines).encode())
        uf = up.makefile("rb")
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = uf.read(1)
            if not chunk:
                raise RuntimeError("upstream closed handshake")
            head += chunk
            if len(head) > 16384:
                raise RuntimeError("handshake too large")
    except Exception as e:
        if uf:
            uf.close()
        up.close()
        return send_json(handler, {"error": f"upstream handshake failed ({e})"}, 502)
    # The connect timeout must not outlive the handshake: these sockets sit
    # silent for long stretches (static screen; mic/webcam uploads never get
    # a reply), and a lingering 10s timeout killed them mid-session.
    up.settimeout(None)
    try:
        status = head.split(b"\r\n", 1)[0].decode(errors="replace")
        if " 101 " not in status:
            uf.close()
            up.close()
            return send_json(handler, {"error": f"upstream refused WS ({status[:60]})"}, 502)
        handler.send_response(101)
        for line in head.split(b"\r\n")[1:]:
            if not line or b":" not in line:
                continue
            k, v = line.split(b":", 1)
            k = k.decode(errors="replace").strip()
            if k.lower() in ("transfer-encoding", "content-length") or k.lower() in STRIP_RESPONSE_HEADERS:
                continue
            handler.send_header(k, v.decode(errors="replace").strip())
        handler.end_headers()
    except OSError:
        uf.close()
        up.close()
        return None
    dead = threading.Event()
    view = mode == "view"

    def shutdown_up():
        try:
            up.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def client_to_server():
        rfb = RfbViewFilter() if view else None
        closing = False
        try:
            while not dead.is_set():
                hdr = read_ws_header(handler.rfile)
                if hdr is None:
                    break
                first, opcode, ln, mask, raw = hdr
                if not view:
                    up.sendall(raw)
                    if not copy_exact(handler.rfile, up.sendall, ln):
                        break
                    if opcode == 0x8:
                        closing = True
                        break
                    continue
                # View-only: small frames, parsed and re-framed (masked).
                if ln > WS_VIEW_MAX_FRAME or first & 0x70:
                    break  # oversized, or RSV bits with no negotiated extension
                payload = _read_exact(handler.rfile, ln)
                if payload is None:
                    break
                payload = ws_mask(payload, mask)
                if opcode == 0x8:
                    up.sendall(encode_ws_frame(0x8, payload, masked=True))
                    closing = True
                    break
                if opcode in (0x9, 0xA):
                    up.sendall(encode_ws_frame(opcode, payload, masked=True))
                    continue
                if client_frame_dropped(mode, opcode, payload) or opcode != 0x2:
                    continue
                allowed = rfb.feed(payload)
                if allowed:
                    up.sendall(encode_ws_frame(0x2, allowed, masked=True))
        except (OSError, ValueError):
            pass  # ValueError: RfbViewFilter refused the stream (fail closed)
        finally:
            if closing:
                # Closing handshake: let upstream answer (its close frame
                # carries the app's code) and only force teardown if it
                # never does. Shutting down now raced that reply away.
                timer = threading.Timer(5, shutdown_up)
                timer.daemon = True
                timer.start()
            else:
                dead.set()
                shutdown_up()

    t = threading.Thread(target=client_to_server, daemon=True)
    t.start()
    try:
        while not dead.is_set():
            hdr = read_ws_header(uf)
            if hdr is None:
                break
            _first, opcode, ln, _mask, raw = hdr
            handler.wfile.write(raw)
            if not copy_exact(uf, handler.wfile.write, ln):
                break
            if opcode == 0x8:
                break  # close frame forwarded: app close codes (4404) reach the page
    except OSError:
        pass
    finally:
        dead.set()
        for closer in (uf.close, up.close):
            try:
                closer()
            except OSError:
                pass
        # Wake the reader thread (blocked in recv on the client socket) so
        # neither it nor this handler's teardown waits on the browser.
        try:
            handler.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        t.join(timeout=5)
    handler.close_connection = True


# ---------- session/container/snapshot/share/audit handlers ----------

def api_me(handler):
    user = require_user(handler)
    if not user:
        return None
    return send_json(handler, user_payload(user))


def api_heartbeat(handler):
    user = require_user(handler)
    if not user:
        return None
    db.run("UPDATE users SET last_beat=? WHERE id=?", (db.now(), user["id"]))
    return send_json(handler, {"ok": True})


def api_suspend(handler):
    user = require_user(handler)
    if not user:
        return None
    cname = user["container"]
    if not cname:
        return send_json(handler, {"error": "no desktop yet"}, 409)
    state = sync_container_state(user)
    if state == "running":
        try:
            dock.pause(cname)
            state = "paused"
        except Exception as e:
            return send_json(handler, {"error": str(e)[:200]}, 502)
        db.run("UPDATE users SET state='paused' WHERE id=?", (user["id"],))
        audit(user["id"], user["username"], "desktop.suspend", cname, handler)
    return send_json(handler, {"state": state})


def api_resume(handler):
    user = require_user(handler)
    if not user:
        return None
    cname = user["container"]
    if not cname:
        return send_json(handler, {"error": "no desktop yet"}, 409)
    state = sync_container_state(user)
    try:
        if state == "paused":
            with user_lock(user["id"]):
                unpause_desktop(user, cname)
            state = "running"
        elif state in STOPPED_STATES:
            state = ensure_desktop(user, wait=True)  # cold start
        else:
            return send_json(handler, {"state": state})
    except Exception as e:
        return send_json(handler, {"error": str(e)[:200]}, 502)
    audit(user["id"], user["username"], "desktop.resume", cname, handler)
    return send_json(handler, {"state": state})


def api_ensure(handler):
    user = require_user(handler)
    if not user:
        return None
    try:
        state = ensure_desktop(user, wait=True)
    except Exception as e:
        return send_json(handler, {"error": str(e)[:200]}, 502)
    audit(user["id"], user["username"], "desktop.ensure", user["username"], handler)
    return send_json(handler, {"state": state})


def snap_name():
    # Unique per call: two snapshots within the same second must not share
    # a tarball (the second would silently overwrite the first).
    return "snap-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(3)


# Kept per user and per kind: automatic snapshots rotate among themselves
# and never evict the snapshots a user took on purpose.
MAX_SNAPSHOTS_PER_USER = 10
MAX_AUTO_SNAPSHOTS_PER_USER = 7

SNAP_NAME_RE = re.compile(r"^snap-[0-9]{8}-[0-9]{6}(-[0-9a-f]+)?$")


def api_snapshots_list(handler):
    user = require_user(handler)
    if not user:
        return None
    rows = db.q("SELECT id,name,size,created_at,note,kind,r2 FROM snapshots"
                " WHERE owner_id=? ORDER BY id DESC", (user["id"],))
    return send_json(handler, {"snapshots": rows})


def _snap_path(uid, name, encrypted):
    return os.path.join(CFG["snap_dir"], str(uid), name + (".tgz.enc" if encrypted else ".tgz"))


def snap_on_disk(uid, name) -> bool:
    return any(os.path.exists(_snap_path(uid, name, enc)) for enc in (True, False))


def _snap_key(uid, name, encrypted) -> str:
    return f"snapshots/{int(uid)}/{name}" + (".tgz.enc" if encrypted else ".tgz")


def _r2_configured() -> bool:
    return bool(CFG["r2_endpoint"] and CFG["r2_bucket"]
                and CFG["r2_access_key"] and CFG["r2_secret_key"])


def _s3_request(method, key, body_path=None, out_path=None) -> int:
    """Minimal SigV4 request to an S3-compatible endpoint (R2): PUT streams
    body_path up, GET streams the object into out_path, DELETE. Signed with
    UNSIGNED-PAYLOAD so multi-GB tarballs never enter RAM. Returns the HTTP
    status (404 included for GET and DELETE); raises on any other failure.
    A PUT answered 404 (NoSuchBucket) stored nothing: it raises."""
    ep = urllib.parse.urlparse(CFG["r2_endpoint"])
    host = ep.netloc
    path = "/" + CFG["r2_bucket"] + "/" + urllib.parse.quote(key)
    now = time.gmtime()
    amz_date = time.strftime("%Y%m%dT%H%M%SZ", now)
    date_stamp = time.strftime("%Y%m%d", now)
    headers = {
        "host": host,
        "x-amz-content-sha256": "UNSIGNED-PAYLOAD",
        "x-amz-date": amz_date,
    }
    signed = ";".join(sorted(headers))
    canonical = method + "\n" + path + "\n\n" + "".join(
        f"{k}:{headers[k]}\n" for k in sorted(headers)) + "\n" + signed + "\nUNSIGNED-PAYLOAD"
    scope = f"{date_stamp}/{CFG['r2_region']}/s3/aws4_request"
    to_sign = "AWS4-HMAC-SHA256\n" + amz_date + "\n" + scope + "\n" + \
        hashlib.sha256(canonical.encode()).hexdigest()

    def _hmac(key_bytes, msg):
        return hmac.new(key_bytes, msg.encode(), hashlib.sha256).digest()

    k = _hmac(("AWS4" + CFG["r2_secret_key"]).encode(), date_stamp)
    k = _hmac(k, CFG["r2_region"])
    k = _hmac(k, "s3")
    k = _hmac(k, "aws4_request")
    headers["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={CFG['r2_access_key']}/{scope}, "
        f"SignedHeaders={signed}, Signature={hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()}"
    )
    conn_cls = http.client.HTTPSConnection if ep.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(host, timeout=120)
    try:
        if method == "PUT":
            size = os.path.getsize(body_path)
            with open(body_path, "rb") as f:
                conn.request("PUT", path, body=f, headers={**headers, "Content-Length": str(size)})
                res = conn.getresponse()
        else:
            conn.request(method, path, headers=headers)
            res = conn.getresponse()
        if method == "GET" and res.status == 200:
            _download(res, out_path)
        else:
            res.read()
        if res.status >= 300 and not (res.status == 404 and method != "PUT"):
            hint = " (no such bucket?)" if res.status == 404 else ""
            raise RuntimeError(f"R2 {method} {key}: HTTP {res.status}{hint}")
        return res.status
    finally:
        conn.close()


def _download(res, out_path):
    """Stream a response body to out_path, all or nothing."""
    expected = res.getheader("Content-Length")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp = f"{out_path}.part-{secrets.token_hex(4)}"
    try:
        got = 0
        with open(tmp, "wb") as f:
            while True:
                chunk = res.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
        if expected is not None and got != int(expected):
            raise RuntimeError(f"R2 download cut short ({got} of {expected} bytes)")
        os.replace(tmp, out_path)
    except BaseException:
        _remove_quietly(tmp)
        raise


def _s3_put(local_path, key):
    _s3_request("PUT", key, body_path=local_path)


def _s3_get(key, out_path):
    if _s3_request("GET", key, out_path=out_path) == 404:
        raise FileNotFoundError(key)


def _s3_delete(key):
    _s3_request("DELETE", key)


def fetch_snapshot(uid, name):
    """Make a snapshot's tarball available on this host, downloading it from
    R2 when the host does not have it (a new host after a disaster, or a
    local copy that was lost)."""
    if not SNAP_NAME_RE.match(name or ""):
        raise ValueError("invalid snapshot name")
    if snap_on_disk(uid, name) or not _r2_configured():
        return  # without R2, restore_command reports the missing file
    for enc in (True, False):
        try:
            _s3_get(_snap_key(uid, name, enc), _snap_path(uid, name, enc))
            return
        except FileNotFoundError:
            continue
    raise FileNotFoundError(f"snapshot {name} is neither on this host nor in R2")


def _forget_snapshot_files(uid, name):
    """Delete a snapshot's tarball here and in R2 (best effort, logged)."""
    if not SNAP_NAME_RE.match(name or ""):
        return []
    for enc in (False, True):
        _remove_quietly(_snap_path(uid, name, enc))
    failed = []
    if _r2_configured():
        for enc in (False, True):
            try:
                _s3_delete(_snap_key(uid, name, enc))
            except Exception as e:
                failed.append(_snap_key(uid, name, enc))
                log(f"r2 delete {name} failed: {e}")
    return failed


def create_snapshot_for(user, note, kind="manual"):
    """Pause -> tar (optionally openssl-encrypted) -> record -> evict old
    -> best-effort R2 upload. Returns (snapshot_id, name, size)."""
    cname, vname = user["container"], user["volume"]
    if not cname or not vname:
        raise RuntimeError("no desktop yet")
    if disk_over_quota(user):
        # Without volume quotas a home can outgrow its cap, and every copy
        # of it multiplies that on the snapshot disk.
        raise RuntimeError("home is over its disk quota: free some space before taking a snapshot")
    state = sync_container_state(user)
    was_running = state == "running"
    name = snap_name()
    encrypted = bool(CFG["backup_passphrase"])
    ext = ".tgz.enc" if encrypted else ".tgz"
    dest = f"/backup/{user['id']}/{name}{ext}"
    # A failed run must not leave a partial tarball behind: it has no db
    # row, so eviction would never reclaim its disk.
    if encrypted:
        cmd = (
            f"mkdir -p /backup/{user['id']} && "
            f"tar czf /tmp/snap.tgz -C /data . && "
            f"openssl enc -aes-256-cbc -salt -pbkdf2 -pass env:SNAP_PASS "
            f"-in /tmp/snap.tgz -out {dest} && "
            f"rm -f /tmp/snap.tgz && stat -c %s {dest} || {{ rm -f {dest}; exit 1; }}"
        )
        env = [f"SNAP_PASS={CFG['backup_passphrase']}"]
    else:
        cmd = (
            f"mkdir -p /backup/{user['id']} && "
            f"tar czf {dest} -C /data . && stat -c %s {dest} || {{ rm -f {dest}; exit 1; }}"
        )
        env = None
    try:
        if was_running:
            dock.pause(cname)
        out = helper_run_volumes(vname, cmd, env=env)
        size = int(out.strip().splitlines()[-1])
    finally:
        if was_running:
            try:
                dock.unpause(cname)
            except Exception:
                pass
    sid = db.run("INSERT INTO snapshots(owner_id,name,size,created_at,note,kind) VALUES (?,?,?,?,?,?)",
                 (user["id"], name, size, db.now(), note, kind))
    # Cap stored snapshots per user: disk-fill via snapshot spam.
    # Delete tarballs too (rows alone wouldn't free disk), here and in R2.
    keep = MAX_AUTO_SNAPSHOTS_PER_USER if kind == "auto" else MAX_SNAPSHOTS_PER_USER
    old = db.q("SELECT id, name FROM snapshots WHERE owner_id=? AND kind=?"
               " ORDER BY id DESC LIMIT -1 OFFSET ?", (user["id"], kind, keep))
    for row in old:
        _forget_snapshot_files(user["id"], row["name"])
        db.run("DELETE FROM snapshots WHERE id=?", (row["id"],))
    if _r2_configured():
        try:
            _s3_put(_snap_path(user["id"], name, encrypted), _snap_key(user["id"], name, encrypted))
            db.run("UPDATE snapshots SET r2=1 WHERE id=?", (sid,))
            # The database copy in R2 indexes the snapshots: refresh it soon.
            _db_backup_due.set()
        except Exception as e:
            log(f"r2 upload {name} failed: {e}")
    return sid, name, size


def restore_command(uid, name) -> str:
    """Shell run by the restore helper. Everything that can fail (missing
    file, wrong/absent passphrase, corrupt archive, a home larger than the
    disk quota) is checked BEFORE the home is wiped: a failed restore must
    leave the current data intact."""
    if not SNAP_NAME_RE.match(name or ""):
        raise ValueError("invalid snapshot name")
    src = f"/backup/{int(uid)}/{name}"
    # The current passphrase first, then earlier ones (SNAP_PASS_1..): a
    # snapshot keeps the passphrase it was taken with. A wrong passphrase
    # can decrypt to garbage, so a candidate counts only if tar reads it.
    candidates = " ".join(['"${SNAP_PASS:-}"']
                          + [f'"${{SNAP_PASS_{i}:-}}"' for i in range(1, MAX_OLD_PASSPHRASES + 1)])
    return (
        "set -e; "
        f"if [ -f {src}.tgz.enc ]; then "
        "ok=; "
        f"for p in {candidates}; do "
        '[ -n "$p" ] || continue; '
        f'if P="$p" openssl enc -d -aes-256-cbc -salt -pbkdf2 -pass env:P -in {src}.tgz.enc '
        "-out /tmp/snap.tgz 2>/dev/null && tar tzf /tmp/snap.tgz >/dev/null 2>&1; "
        "then ok=1; break; fi; "
        "done; "
        '[ -n "$ok" ] || { echo "snapshot is encrypted: set the backup passphrase it was taken with" >&2; exit 1; }; '
        "arch=/tmp/snap.tgz; "
        f"elif [ -f {src}.tgz ]; then arch={src}.tgz; "
        'else echo "snapshot file missing" >&2; exit 1; fi; '
        'tar tzf "$arch" >/dev/null; '
        'if [ "${YD_QUOTA:-0}" -gt 0 ]; then '
        "need=$(tar tzvf \"$arch\" | awk '{s+=$3} END {printf \"%d\", s}'); "
        '[ "$need" -le "$YD_QUOTA" ] || { echo "snapshot holds $need bytes: over the disk quota" >&2; exit 1; }; '
        "fi; "
        "find /data -mindepth 1 -delete; "
        'tar xzf "$arch" -C /data'
    )


def restore_env():
    env = []
    if CFG["backup_passphrase"]:
        env.append(f"SNAP_PASS={CFG['backup_passphrase']}")
    for i, old in enumerate(old_passphrases()[:MAX_OLD_PASSPHRASES], 1):
        env.append(f"SNAP_PASS_{i}={old}")
    # Only a size-limited volume can run out of room halfway through the
    # extraction (after the wipe). Without volume quotas a home may already
    # be over the cap, and refusing its own snapshot would strand the user.
    if disk_quota_mode() == "hard":
        env.append(f"YD_QUOTA={CFG['disk_quota_mb'] * 1024 * 1024}")
    return env


def auto_snapshot_due(last_created_at, now_ts, hours, last_beat=None, idle_sec=0) -> bool:
    if not hours or hours <= 0:
        return False
    if last_created_at is None:
        return True
    if now_ts - last_created_at < hours * 3600:
        return False
    # Nothing can have changed if the last snapshot was taken after the
    # desktop went idle: skip, rather than rotating identical copies over
    # the distinct history that retention keeps.
    return last_beat is None or last_beat + idle_sec > last_created_at


def net_usage_totals(stats) -> tuple:
    """(rx_bytes, tx_bytes) summed over a container's networks."""
    rx = tx = 0
    for net in ((stats or {}).get("networks") or {}).values():
        rx += int(net.get("rx_bytes", 0) or 0)
        tx += int(net.get("tx_bytes", 0) or 0)
    return rx, tx


def net_delta(last: int, current: int) -> int:
    """Bytes since the previous sample. Docker's counters restart from zero
    when the container is recreated/restarted (reset, restore, repair):
    then everything counted so far is new traffic, not a negative delta."""
    if last < 0:
        return 0  # first sample only sets the baseline
    return current - last if current >= last else current


def net_over_quota(used) -> bool:
    return CFG["net_quota_mb"] > 0 and int(used or 0) > CFG["net_quota_mb"] * 1024 * 1024


def api_snapshot_create(handler):
    user = require_user(handler)
    if not user:
        return None
    body = read_json(handler)
    note = str(body.get("note") or "")[:120]
    if not user["container"] or not user["volume"]:
        return send_json(handler, {"error": "no desktop yet"}, 409)
    try:
        sid, name, size = create_snapshot_for(user, note)
    except Exception as e:
        return send_json(handler, {"error": str(e)[:200]}, 502)
    audit(user["id"], user["username"], "snapshot.create", name, handler)
    return send_json(handler, {"id": sid, "name": name, "size": size}, 201)


def api_snapshot_restore(handler, sid):
    user = require_user(handler)
    if not user:
        return None
    snap = db.q("SELECT * FROM snapshots WHERE id=? AND owner_id=?", (sid, user["id"]), one=True)
    if not snap:
        return send_json(handler, {"error": "snapshot not found"}, 404)
    cname, vname = user["container"], user["volume"]
    if not cname or not vname:
        return send_json(handler, {"error": "no desktop yet"}, 409)
    try:
        cmd = restore_command(user["id"], snap["name"])
        fetch_snapshot(user["id"], snap["name"])
    except ValueError as e:
        return send_json(handler, {"error": str(e)}, 400)
    except Exception as e:
        return send_json(handler, {"error": str(e)[:200]}, 502)
    try:
        with user_lock(user["id"]):
            try:
                stop_desktop(cname)
            except RuntimeError as e:
                if " 404 " not in str(e):
                    raise
            try:
                helper_run_volumes(vname, cmd, env=restore_env())
            finally:
                # Boot the desktop either way: on failure the checks above kept
                # the old home in place, so the user is not left with nothing.
                ensure_desktop(user)
    except Exception as e:
        sync_container_state(user)
        return send_json(handler, {"error": str(e)[:200]}, 502)
    audit(user["id"], user["username"], "snapshot.restore", snap["name"], handler)
    return send_json(handler, {"ok": True})


def api_reset(handler):
    user = require_user(handler)
    if not user:
        return None
    if not user["container"] or not user["volume"]:
        return send_json(handler, {"error": "no desktop yet"}, 409)
    cname = container_name(user["username"])
    vname = volume_name(user["username"])
    try:
        with user_lock(user["id"]):
            # A container (even stopped) holds its volume: remove both, then
            # recreate them; the fresh home must not "recover" a snapshot.
            try:
                dock.remove_container(cname, force=True)
            except RuntimeError as e:
                if " 404 " not in str(e):
                    raise
            try:
                dock.remove_volume(vname)
            except RuntimeError as e:
                if " 404 " not in str(e):
                    raise
            ensure_home_volume(user, vname, recover=False)
            ensure_desktop(user)
    except Exception as e:
        return send_json(handler, {"error": str(e)[:200]}, 502)
    audit(user["id"], user["username"], "desktop.reset", cname, handler)
    return send_json(handler, {"ok": True})


# ---------- account: password change, deletion ----------

def api_password(handler):
    user, sess = current_user(handler)
    if not user:
        return send_json(handler, {"error": "login required"}, 401)
    if rate_limited(handler, "account"):
        return send_json(handler, {"error": "too many attempts, try again later"}, 429)
    body = read_json(handler)
    new = str(body.get("new_password") or "")
    if len(new) < 8:
        return send_json(handler, {"error": "new password: min 8 chars"}, 400)
    if not password_ok(user, str(body.get("current_password") or "")):
        audit(user["id"], user["username"], "password.change.failed", user["username"], handler)
        return send_json(handler, {"error": "current password is wrong"}, 401)
    phash, salt = db.hash_password(new)
    # Every other session (other browsers, pending TOTP tickets) ends: a
    # password change is what a user does when they fear someone else got in.
    db.run_all([
        ("UPDATE users SET pass_hash=?, pass_salt=? WHERE id=?", (phash, salt, user["id"])),
        ("DELETE FROM sessions WHERE user_id=? AND token<>?", (user["id"], sess["token"])),
    ])
    audit(user["id"], user["username"], "password.change", user["username"], handler)
    return send_json(handler, {"ok": True})


def purge_desktop(user):
    """Remove a user's desktop, home, network and snapshots, here and in R2.
    Returns the R2 keys that could not be deleted."""
    cname = container_name(user["username"])
    vname = volume_name(user["username"])
    net = network_name(user["username"])
    for remove in (lambda: dock.remove_container(cname, force=True),
                   lambda: dock.remove_volume(vname)):
        try:
            remove()
        except RuntimeError as e:
            if " 404 " not in str(e):
                raise
    me = self_container_id()
    if me:
        try:
            dock.disconnect_network(net, me)
        except RuntimeError:
            pass
    try:
        dock.remove_network(net)
    except RuntimeError as e:
        if " 404 " not in str(e):
            raise
    failed = []
    for snap in db.q("SELECT name FROM snapshots WHERE owner_id=?", (user["id"],)):
        failed += _forget_snapshot_files(user["id"], snap["name"])
    shutil.rmtree(os.path.join(CFG["snap_dir"], str(int(user["id"]))), ignore_errors=True)
    return failed


def api_account_delete(handler):
    user = require_user(handler)
    if not user:
        return None
    if rate_limited(handler, "account"):
        return send_json(handler, {"error": "too many attempts, try again later"}, 429)
    body = read_json(handler)
    if not (password_ok(user, str(body.get("password") or ""))
            and totp.verify(user["totp_secret"], str(body.get("code") or ""))):
        audit(user["id"], user["username"], "account.delete.failed", user["username"], handler)
        return send_json(handler, {"error": "wrong password or code"}, 401)
    if user["is_admin"] and not db.q(
            "SELECT id FROM users WHERE is_admin=1 AND id<>?", (user["id"],), one=True) \
            and db.q("SELECT id FROM users WHERE id<>? LIMIT 1", (user["id"],), one=True):
        return send_json(handler, {"error": "the only admin cannot delete the account while "
                                            "other users exist"}, 409)
    uid, username = user["id"], user["username"]
    with user_lock(uid):
        try:
            leftover = purge_desktop(user)
        except Exception as e:
            return send_json(handler, {"error": f"could not remove the desktop: {e}"[:200]}, 502)
        # Audit rows stay (access logs must be kept), unlinked from the id:
        # SQLite may hand it to the next account, which must not see them.
        db.run_all([
            ("DELETE FROM sessions WHERE user_id=?", (uid,)),
            ("DELETE FROM shares WHERE owner_id=?", (uid,)),
            ("DELETE FROM snapshots WHERE owner_id=?", (uid,)),
            ("UPDATE invites SET created_by=NULL WHERE created_by=?", (uid,)),
            ("UPDATE audit SET actor_id=NULL WHERE actor_id=?", (uid,)),
            ("DELETE FROM users WHERE id=?", (uid,)),
        ])
    audit(None, username, "account.delete", username, handler)
    if leftover:
        _system_audit("account.delete.r2-leftover", f"{username}: {len(leftover)} object(s)")
        log(f"account {username} deleted; R2 objects left behind: {leftover}")
    return send_json(handler, {"ok": True}, 200, {"Set-Cookie": _session_cookie("", 0)})


def api_shares_list(handler):
    user = require_user(handler)
    if not user:
        return None
    rows = db.q("SELECT token,mode,note,created_at,expires_at,revoked FROM shares"
                " WHERE owner_id=? ORDER BY created_at DESC", (user["id"],))
    return send_json(handler, {"shares": rows})


def api_share_create(handler):
    user = require_user(handler)
    if not user:
        return None
    body = read_json(handler)
    mode = str(body.get("mode") or "view")
    if mode not in ("view", "control"):
        return send_json(handler, {"error": "mode must be view|control"}, 400)
    try:
        ttl = int(body.get("ttl_hours") or 24)
    except (TypeError, ValueError):
        return send_json(handler, {"error": "ttl_hours must be a number"}, 400)
    ttl = max(1, min(24 * 7, ttl))
    note = str(body.get("note") or "")[:120]
    token = "yds_" + secrets.token_hex(16)
    exp = db.now() + ttl * 3600
    db.run("INSERT INTO shares(token,owner_id,mode,note,created_at,expires_at)"
           " VALUES (?,?,?,?,?,?)", (token, user["id"], mode, note, db.now(), exp))
    audit(user["id"], user["username"], "share.create", f"{mode} {token[:12]}…", handler)
    return send_json(handler, {"token": token, "mode": mode,
                               "url": f"#/s/{token}", "expires_at": exp}, 201)


def api_share_revoke(handler, token):
    user = require_user(handler)
    if not user:
        return None
    sh = db.q("SELECT * FROM shares WHERE token=?", (token,), one=True)
    if not sh or (sh["owner_id"] != user["id"] and not user["is_admin"]):
        return send_json(handler, {"error": "share not found"}, 404)
    db.run("UPDATE shares SET revoked=1 WHERE token=?", (token,))
    audit(user["id"], user["username"], "share.revoke", token[:16] + "…", handler)
    return send_json(handler, {"ok": True})


def api_share_resolve(handler, token):
    sh = db.q("SELECT * FROM shares WHERE token=?", (token,), one=True)
    if not sh or sh["revoked"] or sh["expires_at"] < db.now():
        return send_json(handler, {"error": "invalid or expired link"}, 404)
    owner = db.q("SELECT * FROM users WHERE id=?", (sh["owner_id"],), one=True)
    if not owner or not owner["container"]:
        return send_json(handler, {"error": "desktop unavailable"}, 404)
    state = sync_container_state(owner)
    if state == "paused":
        return send_json(handler, {"error": "desktop suspended, ask the owner to resume"}, 409)
    if state in STOPPED_STATES:
        return send_json(handler, {"error": "desktop is off, ask the owner to open it"}, 409)
    if state != "running":
        return send_json(handler, {"error": f"desktop {state}"}, 409)
    return send_json(handler, {
        "mode": sh["mode"], "base": f"/u/{slug_of(owner['username'])}",
        "expires_at": sh["expires_at"], "owner": owner["username"],
    })


def api_invites_list(handler):
    user = require_user(handler)
    if not user:
        return None
    if not user["is_admin"]:
        return send_json(handler, {"error": "admin only"}, 403)
    rows = db.q("SELECT code,used_by,created_at,used_at FROM invites ORDER BY created_at DESC")
    return send_json(handler, {"invites": rows, "required": CFG["require_invite"]})


def api_invite_create(handler):
    user = require_user(handler)
    if not user:
        return None
    if not user["is_admin"]:
        return send_json(handler, {"error": "admin only"}, 403)
    code = "ydi_" + secrets.token_hex(8)
    db.run("INSERT INTO invites(code,created_by,created_at) VALUES (?,?,?)",
           (code, user["id"], db.now()))
    audit(user["id"], user["username"], "invite.create", code[:12] + "…", handler)
    return send_json(handler, {"code": code}, 201)


def api_audit(handler):
    user = require_user(handler)
    if not user:
        return None
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
    try:
        limit = max(1, min(500, int((qs.get("limit") or ["100"])[0])))
    except ValueError:
        limit = 100
    if user["is_admin"] and (qs.get("all") or [""])[0] == "1":
        rows = db.q("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))
    else:
        rows = db.q("SELECT * FROM audit WHERE actor_id=? ORDER BY id DESC LIMIT ?",
                    (user["id"], limit))
    return send_json(handler, {"audit": rows})


# ---------- settings (admin screen) ----------
# What an operator tunes at runtime. The environment (.env and the compose
# files) gives each one's default; a value saved on the admin Settings
# screen is kept in the control database, wins over the environment and
# applies without a restart. Infrastructure that cannot change under
# running desktops (images, network pool, cookie flags) stays env-only.

SETTING_GROUPS = (
    ("access", "Access"),
    ("idle", "Idle desktops"),
    ("limits", "Desktop limits"),
    ("backups", "Backups and R2"),
    ("advanced", "Advanced"),
)


def _setting(group, env, kind, label, help_="", applies="now", lo=None, hi=None,
             pattern=None, unit="", min_on=None):
    """kind: bool | int | float | str | size | secret. applies: now |
    next_start (each desktop's next start) | new_sessions. min_on: smallest
    value other than 0 (0 = off)."""
    return {"group": group, "env": env, "type": kind, "label": label, "help": help_,
            "applies": applies, "min": lo, "max": hi, "pattern": pattern, "unit": unit,
            "min_on": min_on}


_PRINTABLE = r"^[!-~]{0,256}$"

SETTINGS = {
    "require_invite": _setting(
        "access", "REQUIRE_INVITE", "bool", "Require an invite to register",
        "New accounts need a single-use code (Session panel, Invites). The first account never does."),
    "session_hours": _setting(
        "access", "SESSION_HOURS", "int", "Sign-in lasts", applies="new_sessions",
        lo=1, hi=720, unit="hours"),
    "rate_attempts": _setting(
        "access", "RATE_LIMIT_ATTEMPTS", "int", "Attempts allowed per window",
        "Per client IP, for sign-in, registration, 2FA and account changes.", lo=3, hi=10000),
    "rate_window_sec": _setting(
        "access", "RATE_LIMIT_WINDOW_SEC", "int", "Attempt window", lo=10, hi=86400, unit="seconds"),
    "idle_minutes": _setting(
        "idle", "IDLE_MINUTES", "int", "Suspend after",
        "Without input. A suspended desktop uses no CPU and keeps its RAM; it resumes instantly. "
        "0 = never.", lo=0, hi=10080, unit="minutes"),
    "stop_idle_minutes": _setting(
        "idle", "STOP_IDLE_MINUTES", "int", "Turn off after",
        "Without input. Frees the RAM; the next visit starts it again in a few seconds, with files "
        "kept and open apps closed. 0 = never.", lo=0, hi=43200, unit="minutes"),
    "boot_timeout_sec": _setting(
        "idle", "BOOT_TIMEOUT_SEC", "int", "Wait for a starting desktop", lo=5, hi=600,
        unit="seconds"),
    "mem_limit": _setting(
        "limits", "USER_MEM_LIMIT", "size", "Memory per desktop",
        "Like 4g or 1536m. Empty = no cap.", applies="next_start"),
    "cpus": _setting(
        "limits", "USER_NANO_CPUS", "float", "CPUs per desktop",
        "At least 0.01 and at most this host's CPU count. 0 = no cap.",
        applies="next_start", lo=0, hi=512, unit="CPUs", min_on=0.01),
    "pids_limit": _setting(
        "limits", "USER_PIDS_LIMIT", "int", "Processes per desktop",
        "Stops fork bombs; a desktop with a browser open uses a few hundred. 0 = Docker's default.",
        applies="next_start", lo=0, hi=1_000_000, min_on=256),
    "disk_quota_mb": _setting(
        "limits", "USER_DISK_QUOTA_MB", "int", "Disk per user",
        "A hard limit only on XFS with project quotas, and only for homes created after it is set. "
        "Elsewhere a home past it cannot upload or take snapshots. 0 = no quota.",
        lo=0, hi=100_000_000, unit="MB", min_on=512),
    "net_quota_mb": _setting(
        "limits", "USER_NET_MB", "int", "Bandwidth per user",
        "Traffic in and out. The desktop pauses at the cap; resuming starts a new cycle. 0 = no cap.",
        lo=0, hi=100_000_000, unit="MB"),
    "webcam_device": _setting(
        "limits", "WEBCAM_DEVICE", "str", "Webcam device",
        "A v4l2loopback device on the host, like /dev/video10 (docs/WEBCAM.md). Desktops fail to "
        "start if it does not exist. Empty = no webcam.",
        applies="next_start", pattern=r"^(/dev/video[0-9]{1,3})?$"),
    "auto_snapshot_hours": _setting(
        "backups", "AUTO_SNAPSHOT_HOURS", "float", "Automatic snapshot every",
        "Per user, skipped when nothing changed; the last 7 are kept. 0 = off.",
        lo=0, hi=8760, unit="hours"),
    "backup_passphrase": _setting(
        "backups", "BACKUP_PASSPHRASE", "secret", "Backup passphrase",
        "Encrypts snapshots and the database copy. Keep it outside this server too: recovering "
        "on a new host needs it. Snapshots taken with an earlier passphrase still restore."),
    "r2_endpoint": _setting(
        "backups", "R2_ENDPOINT", "str", "R2 endpoint",
        "https://<account id>.r2.cloudflarestorage.com (any S3-compatible endpoint works). "
        "Changing it, or the bucket, leaves what was uploaded where it was: snapshots taken "
        "before count as kept on this host only.",
        pattern=r"^(https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?)?$"),
    "r2_bucket": _setting(
        "backups", "R2_BUCKET", "str", "Bucket",
        "Changing it leaves earlier uploads in the old bucket: empty it yourself once the new "
        "one has fresh snapshots.",
        pattern=r"^([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])?$"),
    "r2_access_key": _setting(
        "backups", "R2_ACCESS_KEY_ID", "str", "Access key ID", pattern=_PRINTABLE),
    "r2_secret_key": _setting(
        "backups", "R2_SECRET_ACCESS_KEY", "secret", "Secret access key",
        "Recovering on a new host needs it too: keep a copy outside this server."),
    "r2_region": _setting(
        "backups", "R2_REGION", "str", "Region", "auto for R2.", pattern=r"^[a-z0-9-]{1,32}$"),
    "db_backup_hours": _setting(
        "backups", "DB_BACKUP_HOURS", "float", "Database copy every",
        "Encrypted copy of accounts, settings and the snapshot index in R2, also made right after "
        "each snapshot. Needs R2 and the passphrase. 0 = off.", lo=0, hi=8760, unit="hours"),
    "disk_sweep_minutes": _setting(
        "advanced", "DISK_SWEEP_MINUTES", "int", "Measure disk use every",
        "0 = never (disk quotas are then not enforced outside XFS).", lo=0, hi=1440, unit="minutes"),
}

# What the environment gave, before any saved value: "Use default" goes
# back to it.
ENV_DEFAULTS = {k: CFG[k] for k in SETTINGS}

# Earlier backup passphrases, newest first: restores try them in turn.
PASSPHRASE_HISTORY_KEY = "_backup_passphrase_history"
MAX_OLD_PASSPHRASES = 10

_settings_lock = threading.Lock()

# Saving any of these refreshes the database copy in R2.
_DB_BACKUP_KEYS = {"backup_passphrase", "r2_endpoint", "r2_bucket", "r2_access_key",
                   "r2_secret_key", "r2_region", "db_backup_hours"}


def parse_setting(key, raw):
    """The validated value for key, from JSON input. Raises ValueError with
    a message meant for the person typing it."""
    spec = SETTINGS[key]
    kind = spec["type"]
    if kind == "bool":
        if not isinstance(raw, bool):
            raise ValueError("must be on or off")
        return raw
    if kind in ("int", "float"):
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            raise ValueError("must be a number")
        try:
            val = float(str(raw).strip()) if kind == "float" else int(str(raw).strip())
        except ValueError:
            raise ValueError("must be a whole number" if kind == "int" else "must be a number") from None
        if not math.isfinite(val):
            raise ValueError("must be a number")
        if spec["min"] is not None and val < spec["min"]:
            raise ValueError(f"must be at least {spec['min']}")
        if spec["max"] is not None and val > spec["max"]:
            raise ValueError(f"must be at most {spec['max']}")
        if spec["min_on"] and 0 < val < spec["min_on"]:
            raise ValueError(f"must be 0 (off) or at least {spec['min_on']}")
        if key == "cpus" and val > (os.cpu_count() or 1):
            # Docker refuses it on every start, after the outdated
            # container is already gone: no desktop would boot.
            raise ValueError(f"must be at most {os.cpu_count() or 1}, the CPUs this host has")
        return val
    if not isinstance(raw, str):
        raise ValueError("must be text")
    if kind == "secret":
        if len(raw) > 1024 or any(ord(c) < 32 or ord(c) == 127 for c in raw):
            raise ValueError("must be at most 1024 characters, without line breaks")
        if key == "backup_passphrase" and raw and len(raw) < 12:
            raise ValueError("must be at least 12 characters")
        return raw
    val = raw.strip()
    if kind == "size":
        if not val:
            return ""
        try:
            size = _parse_bytes(val)
        except (ValueError, OverflowError):
            raise ValueError("use a size like 4g or 1536m") from None
        if size < 256 * 1024 * 1024:
            raise ValueError("must be at least 256m: a desktop does not boot with less")
        return val.lower()
    if key == "r2_endpoint":
        val = val.rstrip("/")
    if spec["pattern"] and not re.match(spec["pattern"], val):
        raise ValueError("has an invalid format")
    return val


def load_settings():
    """Apply the values saved on the Settings screen over the environment's."""
    for row in db.q("SELECT key, value FROM settings"):
        if row["key"] not in SETTINGS:
            continue
        try:
            CFG[row["key"]] = parse_setting(row["key"], json.loads(row["value"]))
        except (ValueError, TypeError) as e:
            log(f"settings: ignoring the saved {row['key']}: {e}")


def old_passphrases() -> list:
    row = db.q("SELECT value FROM settings WHERE key=?", (PASSPHRASE_HISTORY_KEY,), one=True)
    if not row:
        return []
    try:
        return [p for p in json.loads(row["value"]) if isinstance(p, str) and p]
    except (ValueError, TypeError):
        return []


def settings_payload():
    saved = {r["key"]: r for r in db.q("SELECT key, updated_at, updated_by FROM settings")}
    fields = []
    for key, spec in SETTINGS.items():
        field = {"key": key, **{k: v for k, v in spec.items() if k != "pattern"},
                 "saved": key in saved,
                 "updated_at": saved[key]["updated_at"] if key in saved else None,
                 "updated_by": saved[key]["updated_by"] if key in saved else None}
        if spec["type"] == "secret":
            # Secrets never leave the server: only whether one is set.
            field.update(value=None, is_set=bool(CFG[key]), default=None,
                         default_set=bool(ENV_DEFAULTS[key]))
        else:
            field.update(value=CFG[key], default=ENV_DEFAULTS[key])
        fields.append(field)
    try:
        quota_mode = disk_quota_mode()
    except Exception:
        quota_mode = "unknown"
    server = [
        ("Desktop image", "COMPUTER_IMAGE", CFG["computer_image"]),
        ("Helper image", "HELPER_IMAGE", CFG["helper_image"]),
        ("Desktop network pool", "USER_NET_POOL", CFG["user_net_pool"]),
        ("Secure cookies (HTTPS only)", "COOKIE_SECURE", "on" if CFG["cookie_secure"] else "off"),
        ("Snapshot volume", "SNAP_VOLUME", CFG["snap_volume"]),
        ("Sweeper interval", "SWEEP_SEC", f"{CFG['sweep_sec']} s"),
    ]
    return {
        "groups": [{"key": k, "label": label} for k, label in SETTING_GROUPS],
        "fields": fields,
        "server": [{"label": label, "env": env, "value": str(v)} for label, env, v in server],
        "status": {
            "r2_configured": _r2_configured(),
            "db_backup_enabled": _db_backup_enabled(),
            "disk_quota_mode": quota_mode,
            "last_db_backup": dict(_last_db_backup),
            "old_passphrases": len(old_passphrases()),
        },
    }


def _require_admin(handler):
    user = require_user(handler)
    if not user:
        return None
    if not user["is_admin"]:
        send_json(handler, {"error": "admin only"}, 403)
        return None
    return user


def api_settings_get(handler):
    if not _require_admin(handler):
        return None
    return send_json(handler, settings_payload())


def api_settings_save(handler):
    """{"password", "changes": {key: value}, "reset": [key]}. Always asks for
    the admin's password: these settings decide where every backup goes and
    with which key, so a stolen session alone must not change them."""
    user = _require_admin(handler)
    if not user:
        return None
    if rate_limited(handler, "account"):
        return send_json(handler, {"error": "too many attempts, try again later"}, 429)
    body = read_json(handler)
    changes = body.get("changes") or {}
    reset = body.get("reset") or []
    if not isinstance(changes, dict) or not isinstance(reset, list):
        return send_json(handler, {"error": "bad request"}, 400)
    for key in list(changes) + reset:
        if key not in SETTINGS:
            return send_json(handler, {"error": f"unknown setting {str(key)[:40]}"}, 400)
    if set(changes) & set(reset):
        return send_json(handler, {"error": "a setting cannot be changed and reset at once"}, 400)
    if not changes and not reset:
        return send_json(handler, {"error": "nothing to save"}, 400)
    if not password_ok(user, str(body.get("password") or "")):
        audit(user["id"], user["username"], "settings.change.failed", "", handler)
        return send_json(handler, {"error": "password is wrong"}, 401)
    values = {}
    for key, raw in changes.items():
        try:
            values[key] = parse_setting(key, raw)
        except ValueError as e:
            return send_json(handler, {"error": f"{SETTINGS[key]['label']}: {e}", "field": key}, 400)
    for key in reset:
        values[key] = ENV_DEFAULTS[key]
    upsert = ("INSERT OR REPLACE INTO settings(key,value,updated_at,updated_by)"
              " VALUES (?,?,?,?)")
    now = db.now()
    with _settings_lock:
        statements = [(upsert, (k, json.dumps(values[k]), now, user["username"])) for k in changes]
        statements += [("DELETE FROM settings WHERE key=?", (k,)) for k in reset]
        old = CFG["backup_passphrase"]
        new = values.get("backup_passphrase", old)
        if old and new != old:
            # Snapshots keep the passphrase they were taken with.
            history = [old] + [p for p in old_passphrases() if p not in (old, new)]
            statements.append((upsert, (PASSPHRASE_HISTORY_KEY,
                                        json.dumps(history[:MAX_OLD_PASSPHRASES]), now,
                                        user["username"])))
        moved = any(k in values and values[k] != CFG[k] for k in ("r2_endpoint", "r2_bucket"))
        if moved:
            # What was uploaded stays in the old bucket: recovery and
            # deletion would look for it in the new one. Later snapshots go
            # to the new one; earlier ones are now only on this host.
            statements.append(("UPDATE snapshots SET r2=0 WHERE r2=1", ()))
        db.run_all(statements)
        CFG.update(values)
    if set(values) & _DB_BACKUP_KEYS:
        # The copy in R2 must open with the passphrase saved here (the one
        # recovery is told to use) and be in the bucket saved here.
        _db_backup_due.set()
    described = [f"{k}=(secret)" if SETTINGS[k]["type"] == "secret" else f"{k}={values[k]}"
                 for k in changes] + [f"{k}=(default)" for k in reset]
    audit(user["id"], user["username"], "settings.change", ", ".join(described)[:500], handler)
    log(f"settings changed by {user['username']}: {', '.join(sorted(values))}"
        + ("; snapshots already in R2 are now marked as local only" if moved else ""))
    return send_json(handler, settings_payload())


def api_settings_test_r2(handler):
    """Write, read back and delete a small object with the saved R2 settings."""
    user = _require_admin(handler)
    if not user:
        return None
    if rate_limited(handler, "admin-ops"):
        return send_json(handler, {"error": "too many attempts, try again later"}, 429)
    if not _r2_configured():
        return send_json(handler, {"error": "R2 needs the endpoint, bucket and both keys"}, 409)
    tag = secrets.token_hex(6)
    key = f"control/.probe-{tag}"
    work = os.path.join(CFG["snap_dir"], "_control")
    os.makedirs(work, exist_ok=True)
    src = os.path.join(work, f"probe-{tag}")
    back = src + ".back"
    payload = f"yourdaas r2 probe {tag}".encode()
    started = time.monotonic()
    try:
        with open(src, "wb") as fh:
            fh.write(payload)
        _s3_put(src, key)
        _s3_get(key, back)
        with open(back, "rb") as fh:
            if fh.read() != payload:
                raise RuntimeError("the object read back differs from the one written")
        _s3_delete(key)
    except Exception as e:
        audit(user["id"], user["username"], "settings.r2-test.failed", CFG["r2_bucket"], handler)
        return send_json(handler, {"error": f"R2 test failed: {str(e)[:300]}"}, 502)
    finally:
        _remove_quietly(src)
        _remove_quietly(back)
    audit(user["id"], user["username"], "settings.r2-test", CFG["r2_bucket"], handler)
    return send_json(handler, {"ok": True, "ms": int((time.monotonic() - started) * 1000)})


def api_settings_backup_now(handler):
    user = _require_admin(handler)
    if not user:
        return None
    if rate_limited(handler, "admin-ops"):
        return send_json(handler, {"error": "too many attempts, try again later"}, 429)
    if not _db_backup_enabled():
        return send_json(handler, {"error": "database copies need R2, the backup passphrase"
                                            " and an interval above 0"}, 409)
    try:
        backup_control_db()
    except Exception as e:
        return send_json(handler, {"error": f"backup failed: {str(e)[:300]}"}, 502)
    audit(user["id"], user["username"], "settings.backup-now", "control.db", handler)
    return send_json(handler, {"ok": True, "at": _last_db_backup["at"]})


# ---------- request dispatcher ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "yourdaas-control/0.1"

    def log_message(self, *args):
        pass

    def _route_api(self):
        p = urllib.parse.urlparse(self.path)
        path = p.path
        if path == "/c/api/health":
            return send_json(self, {"ok": True})
        if path == "/c/api/users/register" and self.command == "POST":
            return api_register(self)
        if path == "/c/api/session" and self.command == "POST":
            return api_login(self)
        if path == "/c/api/session/totp" and self.command == "POST":
            return api_login_totp(self)
        if path == "/c/api/session/logout" and self.command == "POST":
            return api_logout(self)
        if path == "/c/api/me":
            return api_me(self)
        if path == "/c/api/me/password" and self.command == "POST":
            return api_password(self)
        if path == "/c/api/me/delete" and self.command == "POST":
            return api_account_delete(self)
        if path == "/c/api/heartbeat" and self.command == "POST":
            # drain body if present (beacon may send {})
            try:
                ln = int(self.headers.get("Content-Length") or 0)
                if ln:
                    self.rfile.read(min(ln, 4096))
            except ValueError:
                pass
            return api_heartbeat(self)
        if path == "/c/api/session/suspend" and self.command == "POST":
            return api_suspend(self)
        if path == "/c/api/session/resume" and self.command == "POST":
            return api_resume(self)
        if path == "/c/api/session/ensure" and self.command == "POST":
            return api_ensure(self)
        if path == "/c/api/snapshots" and self.command == "GET":
            return api_snapshots_list(self)
        if path == "/c/api/snapshots" and self.command == "POST":
            return api_snapshot_create(self)
        m = re.match(r"^/c/api/snapshots/(\d+)/restore$", path)
        if m and self.command == "POST":
            return api_snapshot_restore(self, int(m.group(1)))
        if path == "/c/api/reset" and self.command == "POST":
            return api_reset(self)
        if path == "/c/api/shares" and self.command == "GET":
            return api_shares_list(self)
        if path == "/c/api/shares" and self.command == "POST":
            return api_share_create(self)
        m = re.match(r"^/c/api/shares/(yds_[0-9a-f]+)$", path)
        if m and self.command == "DELETE":
            return api_share_revoke(self, m.group(1))
        if m and self.command == "GET":
            return api_share_resolve(self, m.group(1))
        if path == "/c/api/invites" and self.command == "GET":
            return api_invites_list(self)
        if path == "/c/api/invites" and self.command == "POST":
            return api_invite_create(self)
        if path == "/c/api/audit":
            return api_audit(self)
        if path == "/c/api/settings" and self.command == "GET":
            return api_settings_get(self)
        if path == "/c/api/settings" and self.command == "POST":
            return api_settings_save(self)
        if path == "/c/api/settings/r2-test" and self.command == "POST":
            return api_settings_test_r2(self)
        if path == "/c/api/settings/backup-now" and self.command == "POST":
            return api_settings_backup_now(self)
        return send_json(self, {"error": "unknown route"}, 404)

    def _route_proxy(self):
        # /u/<slug>/... -> owner's computer. Auth: owner/admin session or
        # ?token= share. View shares: GET-ish + VNC-filtered WS + audio-out.
        m = re.match(r"^/u/([A-Za-z0-9][A-Za-z0-9_-]*)(/.*)?$", urllib.parse.urlparse(self.path).path)
        if not m:
            return send_json(self, {"error": "unknown route"}, 404)
        slug, sub = m.group(1).lower(), m.group(2) or "/"
        username, mode = resolve_proxy_access(self, slug)
        if not username:
            return send_json(self, {"error": "login or valid share link required"}, 401)
        port, upath = proxy_target(sub)
        if port is None:
            return send_json(self, {"error": "unknown route"}, 404)
        q = urllib.parse.urlparse(self.path).query
        if q:
            upath += ("&" if "?" in upath else "?") + q
        is_ws = self.headers.get("Upgrade", "").lower() == "websocket"
        if mode == "view" and not view_allowed(sub, is_ws, self.command):
            return send_json(self, {"error": "view-only share"}, 403)
        # Suspended or stopped desktops fail closed with an actionable error.
        owner = db.q("SELECT * FROM users WHERE username=?", (username,), one=True)
        state = sync_container_state(owner) if owner else "none"
        if state == "paused":
            return send_json(self, {"error": "desktop suspended", "action": "resume"}, 409)
        if state in STOPPED_STATES:
            return send_json(self, {"error": "desktop is off", "action": "start"}, 409)
        token = (owner or {}).get("agent_token") or ""
        # Only owner/admin traffic counts as activity: a guest holding a view
        # link open must not keep the owner's container awake (and billable).
        if mode == "full":
            touch_beat(username)
        if is_ws:
            # VNC input filtering applies to websockify only; audio PCM
            # frames may start with the same bytes — never filter those.
            return proxy_ws(self, username, mode if sub.startswith("/websockify") else "full",
                            port, upath, token)
        return proxy_http(self, username, mode, port, upath, token)

    def send_response(self, code, message=None):
        self._responded = True
        super().send_response(code, message)

    def _dispatch(self):
        p = urllib.parse.urlparse(self.path).path
        if p == "/c/api/health" or p.startswith("/c/api/"):
            # Public endpoints (health, share resolve) skip auth inside handlers.
            return self._route_api()
        if p.startswith("/u/"):
            return self._route_proxy()
        return send_json(self, {"error": "unknown route"}, 404)

    def do_GET(self):
        # An unexpected error (db constraint, docker hiccup) must still
        # answer: an uncaught exception just drops the connection.
        try:
            return self._dispatch()
        except Exception as e:
            log(f"error: {self.command} {urllib.parse.urlparse(self.path).path}: "
                f"{type(e).__name__}: {e}")
            self.close_connection = True
            if not getattr(self, "_responded", False):
                try:
                    send_json(self, {"error": "internal error"}, 500)
                except OSError:
                    pass
            return None

    def do_POST(self):
        return self.do_GET()

    def do_DELETE(self):
        return self.do_GET()

    def do_PUT(self):
        return self.do_GET()

    def do_HEAD(self):
        return self.do_GET()

    def do_OPTIONS(self):
        return self.do_GET()


# ---------- idle sweeper ----------

def _system_audit(action, target):
    # No request (handler) here: actor is the system itself.
    db.run("INSERT INTO audit(actor_name,action,target,created_at) VALUES (?,?,?,?)",
           ("system", action, target, db.now()))


def sweep_idle():
    if CFG["idle_minutes"] <= 0:
        return
    cutoff = db.now() - CFG["idle_minutes"] * 60
    for u in db.q("SELECT * FROM users WHERE state='running' AND last_beat < ?", (cutoff,)):
        try:
            dock.pause(container_name(u["username"]))
            db.run("UPDATE users SET state='paused' WHERE id=?", (u["id"],))
            _system_audit("desktop.suspend-idle", container_name(u["username"]))
            log(f"sweeper: suspended {u['username']} (idle)")
        except Exception as e:
            # Stale db state (container stopped/removed): resync so the
            # same failure is not retried every sweep.
            sync_container_state(u)
            log(f"sweeper: suspend {u['username']} failed: {e}")


def idle_freeze_sec():
    """Seconds after the last input by which an idle desktop is frozen
    (suspended or stopped), so nothing in its home changes; None if idle
    desktops keep running. A desktop that is not suspended keeps writing:
    downloads, syncs, builds."""
    minutes = [m for m in (CFG["idle_minutes"], CFG["stop_idle_minutes"]) if m > 0]
    return min(minutes) * 60 + CFG["sweep_sec"] if minutes else None


def sweep_auto_snapshots():
    freeze = idle_freeze_sec()
    for u in db.q("SELECT * FROM users WHERE container IS NOT NULL"):
        try:
            last = db.q("SELECT MAX(created_at) AS m FROM snapshots WHERE owner_id=?",
                        (u["id"],), one=True)
            if auto_snapshot_due(last["m"] if last else None, db.now(),
                                 CFG["auto_snapshot_hours"],
                                 u["last_beat"] if freeze is not None else None,
                                 freeze or 0):
                create_snapshot_for(u, "auto", kind="auto")
                _system_audit("snapshot.auto", container_name(u["username"]))
                log(f"sweeper: auto-snapshot {u['username']}")
        except Exception as e:
            log(f"sweeper: auto-snapshot {u['username']} failed: {e}")


def sweep_bandwidth():
    # Accumulate container rx+tx; over quota pauses the desktop (graceful
    # degradation: the owner resumes, which starts a new cycle).
    for u in db.q("SELECT * FROM users WHERE state='running'"):
        try:
            rx, tx = net_usage_totals(dock.stats(container_name(u["username"])))
            used = int(u["net_used_bytes"] or 0)
            used += net_delta(int(u["net_last_rx"]), rx) + net_delta(int(u["net_last_tx"]), tx)
            db.run("UPDATE users SET net_used_bytes=?, net_last_rx=?, net_last_tx=? WHERE id=?",
                   (used, rx, tx, u["id"]))
            if net_over_quota(used):
                dock.pause(container_name(u["username"]))
                db.run("UPDATE users SET state='paused' WHERE id=?", (u["id"],))
                _system_audit("desktop.suspend-bandwidth", container_name(u["username"]))
                log(f"sweeper: bandwidth quota reached for {u['username']}")
        except Exception as e:
            log(f"sweeper: bandwidth {u['username']} failed: {e}")


def sweep_stop_idle():
    """Stop desktops idle past STOP_IDLE_MINUTES: a paused desktop keeps its
    RAM, and RAM is what limits how many users a host carries."""
    if CFG["stop_idle_minutes"] <= 0:
        return
    cutoff = db.now() - CFG["stop_idle_minutes"] * 60
    for u in db.q("SELECT * FROM users WHERE state IN ('running','paused') AND last_beat < ?",
                  (cutoff,)):
        cname = container_name(u["username"])
        try:
            with user_lock(u["id"]):
                stop_desktop(cname)
                db.run("UPDATE users SET state='exited' WHERE id=?", (u["id"],))
            _system_audit("desktop.stop-idle", cname)
            log(f"sweeper: stopped {u['username']} (idle)")
        except Exception as e:
            sync_container_state(u)
            log(f"sweeper: stop {u['username']} failed: {e}")


def sweep_disk():
    """Record each home's size (shown to its owner; over the quota blocks
    uploads and snapshots when the host has no volume quotas)."""
    sizes = dock.volume_sizes()
    quota = CFG["disk_quota_mb"] * 1024 * 1024
    for u in db.q("SELECT * FROM users WHERE volume IS NOT NULL"):
        used = int(sizes.get(u["volume"], -1))
        db.run("UPDATE users SET disk_used_bytes=? WHERE id=?", (used, u["id"]))
        if quota > 0 and used > quota >= int(u["disk_used_bytes"]):
            _system_audit("quota.disk-exceeded", f"{u['username']}: {used // 1048576} MB")
            log(f"sweeper: {u['username']} is over the disk quota ({used} bytes)")


_db_backup_lock = threading.Lock()
# Shown on the Settings screen.
_last_db_backup = {"at": None, "ok": None, "error": ""}


def backup_control_db():
    """Encrypted copy of the control database in R2. The homes are there
    already, but without accounts and the snapshot index a new host could
    not give them back to anyone."""
    with _db_backup_lock:
        try:
            _backup_control_db()
        except Exception as e:
            _last_db_backup.update(at=db.now(), ok=False, error=str(e)[:300])
            raise
        _last_db_backup.update(at=db.now(), ok=True, error="")


def _backup_control_db():
    work = os.path.join(CFG["snap_dir"], "_control")
    os.makedirs(work, exist_ok=True)
    plain = os.path.join(work, "control.db")
    enc = plain + ".enc"
    try:
        db.backup_to(plain)
        helper_run_volumes(
            None,
            "openssl enc -aes-256-cbc -salt -pbkdf2 -pass env:SNAP_PASS "
            "-in /backup/_control/control.db -out /backup/_control/control.db.enc "
            "&& rm -f /backup/_control/control.db",
            env=[f"SNAP_PASS={CFG['backup_passphrase']}"],
        )
        _s3_put(enc, "control/control.db.enc")
        # One copy per weekday as well: a corrupted latest copy is not the end.
        _s3_put(enc, f"control/control-{time.strftime('%a', time.gmtime()).lower()}.db.enc")
    finally:
        _remove_quietly(plain)
        _remove_quietly(enc)


# Set when a snapshot reached R2 or the backup settings changed: the sweeper
# refreshes the database copy on its next pass instead of waiting for
# DB_BACKUP_HOURS.
_db_backup_due = threading.Event()


def _db_backup_enabled() -> bool:
    return CFG["db_backup_hours"] > 0 and _r2_configured() and bool(CFG["backup_passphrase"])


def sweeper():
    last_disk = last_db = 0.0
    while True:
        time.sleep(CFG["sweep_sec"])
        now = time.time()
        jobs = [sweep_idle, sweep_stop_idle]
        if CFG["auto_snapshot_hours"] > 0:
            jobs.append(sweep_auto_snapshots)
        if CFG["net_quota_mb"] > 0:
            jobs.append(sweep_bandwidth)
        if CFG["disk_sweep_minutes"] > 0 and now - last_disk >= CFG["disk_sweep_minutes"] * 60:
            last_disk = now
            jobs.append(sweep_disk)
        if _db_backup_enabled() and (_db_backup_due.is_set()
                                     or now - last_db >= CFG["db_backup_hours"] * 3600):
            last_db = now
            _db_backup_due.clear()
            jobs.append(backup_control_db)
        jobs += [sweep_helpers, housekeeping]
        # One failing job (docker hiccup, R2 down) must not skip the others.
        for job in jobs:
            try:
                job()
            except Exception as e:
                log(f"sweeper: {job.__name__} failed: {e}")


def sweep_helpers():
    """Helpers remove themselves when done, but one whose create answer was
    lost, or whose removal failed, would stay forever and pin its volumes.
    Not running after 10 minutes, or alive after 2 hours (runs are capped
    at 10 minutes): leftovers."""
    now = time.time()
    for c in dock.list_containers("yourdaas.helper=1"):
        age = now - int(c.get("Created") or now)
        if (c.get("State") != "running" and age > 600) or age > 7200:
            try:
                dock.remove_container(c["Id"], force=True)
                log(f"sweeper: removed leftover helper {(c.get('Names') or ['?'])[0]}")
            except Exception as e:
                log(f"sweeper: helper cleanup failed: {e}")


def housekeeping():
    # prune expired tickets/sessions and rate buckets, cap audit table
    db.run("DELETE FROM sessions WHERE expires_at < ?", (db.now(),))
    db.run("DELETE FROM audit WHERE id NOT IN "
           "(SELECT id FROM audit ORDER BY id DESC LIMIT 20000)")
    prune_rate_hits()


def reconcile_isolation():
    """Move every existing desktop onto its own network. Also run because
    control itself is recreated on each deploy, and the new container must
    rejoin every user network to reach the desktops."""
    for u in db.q("SELECT * FROM users WHERE container IS NOT NULL"):
        cname = container_name(u["username"])
        try:
            with user_lock(u["id"]):
                info = dock.inspect_container(cname)
                if info is not None:
                    isolate(u, cname, info)
        except Exception as e:
            log(f"isolation of {cname} failed: {e}")


def cli_recover_db(force=False) -> int:
    """Bring the control database back from R2 onto a new host. Run with
    control stopped: docker compose run --rm control python3 /app/server.py
    recover-db. Homes then come back from their snapshots on each user's
    first visit (ensure_home_volume)."""
    if not (_r2_configured() and CFG["backup_passphrase"]):
        print("recover-db needs R2_* and BACKUP_PASSPHRASE", file=sys.stderr)
        return 2
    if os.path.exists(CFG["db"]) and not force:
        try:
            con = sqlite3.connect(CFG["db"])
            accounts = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            con.close()
        except sqlite3.Error:
            accounts = 0
        if accounts:
            print(f"{CFG['db']} already holds {accounts} account(s); --force overwrites it",
                  file=sys.stderr)
            return 1
    work = os.path.join(CFG["snap_dir"], "_control")
    os.makedirs(work, exist_ok=True)
    enc = os.path.join(work, "recover.db.enc")
    plain = os.path.join(work, "recover.db")
    try:
        try:
            _s3_get("control/control.db.enc", enc)
        except FileNotFoundError:
            print("no control/control.db.enc in R2", file=sys.stderr)
            return 1
        helper_run_volumes(
            None,
            "openssl enc -d -aes-256-cbc -salt -pbkdf2 -pass env:SNAP_PASS "
            "-in /backup/_control/recover.db.enc -out /backup/_control/recover.db",
            env=[f"SNAP_PASS={CFG['backup_passphrase']}"],
        )
        con = sqlite3.connect(plain)
        try:
            check = con.execute("PRAGMA integrity_check").fetchone()[0]
            accounts = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        finally:
            con.close()
        if check != "ok":
            print(f"downloaded database is damaged: {check}", file=sys.stderr)
            return 1
        os.makedirs(os.path.dirname(CFG["db"]) or ".", exist_ok=True)
        staging = CFG["db"] + ".recovering"
        shutil.copyfile(plain, staging)
        os.replace(staging, CFG["db"])
        print(f"recovered {accounts} account(s) into {CFG['db']}")
        return 0
    finally:
        _remove_quietly(enc)
        _remove_quietly(plain)


def main():
    args = sys.argv[1:]
    if args:
        if args[0] == "recover-db" and set(args[1:]) <= {"--force"}:
            sys.exit(cli_recover_db(force="--force" in args))
        print("usage: server.py [recover-db [--force]]", file=sys.stderr)
        sys.exit(2)
    os.makedirs(os.path.dirname(CFG["db"]) or ".", exist_ok=True)
    os.makedirs(CFG["snap_dir"], exist_ok=True)
    db.init(CFG["db"])
    load_settings()
    try:
        dock._req("GET", "/version")
    except Exception as e:
        log(f"WARNING: docker socket unreachable ({e}); lifecycle calls will fail")
    threading.Thread(target=reconcile_isolation, daemon=True).start()
    threading.Thread(target=sweeper, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", CFG["port"]), Handler)
    log(f"control on :{CFG['port']} (idle: pause {CFG['idle_minutes']}m, "
        f"stop {CFG['stop_idle_minutes']}m)")
    srv.serve_forever()


if __name__ == "__main__":
    main()
