"""Focused regression tests for the control plane and the computer agent
(stdlib only).

Run from the repo root:  python3 -m unittest discover -s tests -v
The computer-side tests drive the real yourdaas-agent binary: build it
first (cd computer/agent && cargo build --release). Without it they skip,
unless YD_REQUIRE_AGENT=1 (CI) turns that into a failure.
"""

import http.client
import http.server
import importlib.util
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, relpath))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sys.path.insert(0, os.path.join(ROOT, "control"))
# Isolated home for the agent's file API: never walk or write the
# developer's real home directory (quota checks walk the whole tree).
os.environ["HOME"] = tempfile.mkdtemp(prefix="yd-home-")

control = _load("yd_control_server", "control/server.py")

AGENT_BIN = os.environ.get("YD_AGENT_BIN") or next(
    (p for p in (os.path.join(ROOT, "computer/agent/target", kind, "yourdaas-agent")
                 for kind in ("release", "debug")) if os.path.exists(p)),
    None,
)


class Agent:
    """A yourdaas-agent process on ephemeral loopback ports."""

    SERVICES = ("vnc", "file-api", "audio", "video")

    def __init__(self, **env):
        if not AGENT_BIN:
            if os.environ.get("YD_REQUIRE_AGENT"):
                raise RuntimeError("yourdaas-agent is not built")
            raise unittest.SkipTest("build computer/agent first (cargo build --release)")
        full = dict(os.environ, YD_BIND="127.0.0.1", YD_VNC_PORT="0",
                    YD_FILE_API_PORT="0", YD_AUDIO_PORT="0", YD_VIDEO_PORT="0")
        full.update({k: str(v) for k, v in env.items()})
        self.proc = subprocess.Popen([AGENT_BIN], env=full, stderr=subprocess.PIPE, text=True)
        watchdog = threading.Timer(10, self.proc.kill)
        watchdog.start()
        self.ports = {}
        try:
            while len(self.ports) < len(self.SERVICES):
                line = self.proc.stderr.readline()
                if not line:
                    raise RuntimeError("yourdaas-agent exited during startup")
                m = re.match(r"yourdaas-agent: (\S+) listening on .*:(\d+)$", line.strip())
                if m:
                    self.ports[m.group(1)] = int(m.group(2))
        finally:
            watchdog.cancel()
        # Keep draining stderr so the pipe never fills up.
        self._drain = threading.Thread(target=self._drain_stderr, daemon=True)
        self._drain.start()

    def _drain_stderr(self):
        with self.proc.stderr:
            for _ in self.proc.stderr:
                pass

    def stop(self):
        self.proc.terminate()
        self.proc.wait(5)
        self._drain.join(2)


def _serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def _req(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        res = conn.getresponse()
        return res.status, res.read()
    finally:
        conn.close()


class ViewOnlyWsFilterTests(unittest.TestCase):
    def test_binary_vnc_input_still_dropped(self):
        self.assertTrue(control.vnc_frame_dropped("view", 0x2, bytes([4, 1, 0, 0])))

    def test_text_frame_cannot_smuggle_vnc_input(self):
        dropped = getattr(control, "client_frame_dropped", None)
        if dropped is None:
            self.fail("client_frame_dropped helper missing (view text-frame bypass)")
        self.assertTrue(dropped("view", 0x1, bytes([4, 1, 0, 0])))

    def test_continuation_frame_cannot_smuggle_vnc_input(self):
        dropped = getattr(control, "client_frame_dropped", None)
        if dropped is None:
            self.fail("client_frame_dropped helper missing (fragmentation bypass)")
        self.assertTrue(dropped("view", 0x0, bytes([4, 1, 0, 0])))

    def test_full_mode_and_benign_frames_pass(self):
        dropped = getattr(control, "client_frame_dropped", None)
        if dropped is None:
            self.fail("client_frame_dropped helper missing")
        self.assertFalse(dropped("full", 0x1, bytes([4, 1, 0, 0])))
        self.assertFalse(dropped("view", 0x2, bytes([3, 0, 0, 0])))  # FbUpdateRequest


class ControlMethodTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv, cls.port = _serve(control.Handler)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_head_health_is_not_501_and_has_no_body(self):
        status, body = _req(self.port, "HEAD", "/c/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")

    def test_options_health_is_not_501(self):
        status, _ = _req(self.port, "OPTIONS", "/c/api/health")
        self.assertNotEqual(status, 501)

    def test_malformed_content_length_is_400_not_dropped(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest("GET", "/u/probe1/api/health")
            conn.putheader("Content-Length", "abc")
            conn.endheaders()
            res = conn.getresponse()
            res.read()
            # Auth runs before the proxy length parse, so unauthenticated
            # requests may 401; the regression is an empty/dropped reply.
            self.assertIn(res.status, (400, 401))
        finally:
            conn.close()


class FileApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent = Agent()
        cls.port = cls.agent.ports["file-api"]
        cls.home = os.path.realpath(os.environ["HOME"])

    @classmethod
    def tearDownClass(cls):
        cls.agent.stop()

    def test_head_health_is_not_501_and_has_no_body(self):
        status, body = _req(self.port, "HEAD", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")

    def test_malformed_content_length_is_400_not_dropped(self):
        status, _ = _req(self.port, "POST", "/api/mkdir", body=b"{}",
                         headers={"Content-Length": "abc"})
        self.assertEqual(status, 400)

    def test_upload_relative_path_lands_under_home(self):
        status, _ = _req(self.port, "POST",
                         "/api/upload?path=Desktop/rel-check.txt", body=b"hello")
        self.assertEqual(status, 200)
        with open(os.path.join(self.home, "Desktop", "rel-check.txt"), "rb") as f:
            self.assertEqual(f.read(), b"hello")

    def test_upload_absolute_path_still_works(self):
        dest = os.path.join(self.home, "Desktop", "abs-check.txt")
        status, _ = _req(self.port, "POST",
                         "/api/upload?path=" + dest, body=b"hello")
        self.assertEqual(status, 200)

    def test_upload_traversal_is_rejected_not_redirected(self):
        status, _ = _req(self.port, "POST",
                         "/api/upload?path=/home/user/../../tmp/yd-escape.txt",
                         body=b"x")
        self.assertEqual(status, 400)

    def test_paths_are_jailed_in_home(self):
        status, out = _req(self.port, "POST", "/api/mkdir",
                           body=json.dumps({"path": "Desktop/jail-check"}))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(out)["path"], os.path.join(self.home, "Desktop", "jail-check"))
        for path in ("/etc", "../", "Desktop/../../etc"):
            status, _ = _req(self.port, "GET", f"/api/files?path={path}")
            self.assertEqual(status, 400, path)
        status, _ = _req(self.port, "GET", "/api/file?path=/etc/hostname")
        self.assertEqual(status, 400)

    def test_options_preflight_and_unknown_routes(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("OPTIONS", "/api/upload", headers={"Origin": "http://localhost:5174"})
            res = conn.getresponse()
            res.read()
            self.assertEqual(res.status, 200)
            self.assertEqual(res.getheader("Access-Control-Allow-Origin"), "http://localhost:5174")
        finally:
            conn.close()
        status, out = _req(self.port, "POST", "/api/health", body=b"{}")
        self.assertEqual((status, json.loads(out)["error"]), (404, "unknown route"))
        status, _ = _req(self.port, "GET", "/api/nope")
        self.assertEqual(status, 404)

    def test_listing_and_text_preview(self):
        os.makedirs(os.path.join(self.home, "Desktop", "listing", "Sub"), exist_ok=True)
        with open(os.path.join(self.home, "Desktop", "listing", "b.txt"), "wb") as fh:
            fh.write(b"line1\r\nline2\xff")
        status, out = _req(self.port, "GET", f"/api/files?path={self.home}/Desktop/listing")
        self.assertEqual(status, 200)
        entries = json.loads(out)["entries"]
        self.assertEqual([(e["name"], e["kind"]) for e in entries], [("Sub", "dir"), ("b.txt", "file")])
        status, out = _req(self.port, "GET", "/api/file?path=Desktop/listing/b.txt")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(out)["content"], "line1\nline2\ufffd")
        status, _ = _req(self.port, "GET", "/api/file?path=Desktop/listing/Sub")
        self.assertEqual(status, 400)
        status, _ = _req(self.port, "GET", "/api/file?path=Desktop/listing/missing")
        self.assertEqual(status, 404)


class ControlLogicTests(unittest.TestCase):
    def test_auto_snapshot_due(self):
        self.assertFalse(control.auto_snapshot_due(1000, 2000, 0))
        self.assertTrue(control.auto_snapshot_due(None, 2000, 24))
        self.assertFalse(control.auto_snapshot_due(2000, 2000 + 3600, 24))
        self.assertTrue(control.auto_snapshot_due(2000, 2000 + 24 * 3600, 24))

    def test_net_usage_totals(self):
        stats = {"networks": {"a": {"rx_bytes": 10, "tx_bytes": 5},
                              "b": {"rx_bytes": 1, "tx_bytes": 2}}}
        self.assertEqual(control.net_usage_totals(stats), (11, 7))
        self.assertEqual(control.net_usage_totals({}), (0, 0))

    def test_video_proxy_target(self):
        self.assertEqual(control.proxy_target("/video/cam"), (7073, "/cam"))

    def test_rate_limiter_trips(self):
        import types
        stub = types.SimpleNamespace(headers={}, client_address=("10.0.0.9", 1))
        old = control.CFG["rate_attempts"]
        control.CFG["rate_attempts"] = 3
        control._rate_hits.clear()
        try:
            results = [control.rate_limited(stub, "login") for _ in range(5)]
            self.assertEqual(results, [False, False, False, True, True])
        finally:
            control.CFG["rate_attempts"] = old
            control._rate_hits.clear()

    def test_secure_cookie_flag(self):
        headers = {}
        old = control.CFG["cookie_secure"]
        try:
            control.CFG["cookie_secure"] = True
            control.set_session_cookie(None, headers, "tok", 60)
            self.assertIn("; Secure", headers["Set-Cookie"])
            control.CFG["cookie_secure"] = False
            control.set_session_cookie(None, headers, "tok", 60)
            self.assertNotIn("; Secure", headers["Set-Cookie"])
        finally:
            control.CFG["cookie_secure"] = old


class InviteFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import db as ctl_db
        cls.db = ctl_db
        fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        ctl_db.init(cls.db_path)
        cls._real_dock = control.dock
        control.dock = _FakeDocker()
        cls._saved_self = control._self_id
        control._self_id = "ctl-id"
        cls.srv, cls.port = _serve(control.Handler)
        control._rate_hits.clear()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        control.dock = cls._real_dock
        control._self_id = cls._saved_self
        control.CFG["require_invite"] = False
        os.unlink(cls.db_path)

    def _json_req(self, method, path, body=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        conn.request(method, path,
                     body=json.dumps(body) if body is not None else None,
                     headers=headers)
        res = conn.getresponse()
        data = res.read()
        cookie_out = res.getheader("Set-Cookie", "")
        conn.close()
        return res.status, (json.loads(data) if data else {}), cookie_out

    def test_invite_gates_registration(self):
        import totp as ctl_totp
        st, admin, _ = self._json_req("POST", "/c/api/users/register",
                                      {"username": "admin1", "password": "admin-pass-123"})
        self.assertEqual(st, 201, admin)
        control.CFG["require_invite"] = True
        try:
            st, out, _ = self._json_req("POST", "/c/api/users/register",
                                        {"username": "bob123", "password": "bob-pass-12345"})
            self.assertEqual(st, 403, out)
            # admin logs in and mints an invite
            st, step1, _ = self._json_req("POST", "/c/api/session",
                                          {"username": "admin1", "password": "admin-pass-123"})
            st, _me, sc = self._json_req(
                "POST", "/c/api/session/totp",
                {"ticket": step1["ticket"], "code": ctl_totp.code(admin["totp_secret"])})
            self.assertEqual(st, 200)
            cookie = sc.split(";")[0]
            st, inv, _ = self._json_req("POST", "/c/api/invites", {}, cookie)
            self.assertEqual(st, 201, inv)
            st, out, _ = self._json_req("POST", "/c/api/users/register",
                                        {"username": "bob123", "password": "bob-pass-12345",
                                         "invite": inv["code"]})
            self.assertEqual(st, 201, out)
            st, out, _ = self._json_req("POST", "/c/api/users/register",
                                        {"username": "carol1", "password": "carol-pass-123",
                                         "invite": inv["code"]})
            self.assertEqual(st, 403, out)  # single-use
        finally:
            control.CFG["require_invite"] = False


class FileApiTransferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent = Agent()
        cls.port = cls.agent.ports["file-api"]
        cls.home = os.path.realpath(os.environ["HOME"])

    @classmethod
    def tearDownClass(cls):
        cls.agent.stop()

    def test_download_binary_roundtrip(self):
        payload = bytes(range(256)) * 64
        st, _ = _req(self.port, "POST", "/api/upload?path=Desktop/bin-check.bin", body=payload)
        self.assertEqual(st, 200)
        st, body = _req(self.port, "GET", "/api/download?path=/home/user/Desktop/bin-check.bin"
                        .replace("/home/user", self.home))
        self.assertEqual(st, 200)
        self.assertEqual(body, payload)

    def test_download_folder_as_tarball(self):
        import io, tarfile as tf_mod
        st, _ = _req(self.port, "POST", "/api/upload?path=Desktop/folder-sync/a.txt", body=b"A")
        self.assertEqual(st, 200)
        st, body = _req(self.port, "GET", f"/api/download?path={self.home}/Desktop/folder-sync")
        self.assertEqual(st, 200)
        names = tf_mod.open(fileobj=io.BytesIO(body), mode="r:gz").getnames()
        self.assertTrue(any(n.endswith("a.txt") for n in names), names)

    def test_manifest_hashes(self):
        import hashlib as hl
        st, out = _req(self.port, "GET", f"/api/manifest?path={self.home}/Desktop/folder-sync")
        self.assertEqual(st, 200)
        entry = json.loads(out)["entries"][0]
        self.assertEqual(entry["sha256"], hl.sha256(b"A").hexdigest())

    def test_disk_quota_blocks_upload(self):
        agent = Agent(YD_HOME_QUOTA_BYTES=10)
        try:
            st, out = _req(agent.ports["file-api"], "POST", "/api/upload?path=Desktop/quota.txt",
                           body=b"x" * 64)
            self.assertEqual(st, 413, out)
            self.assertIn(b"quota", out)
        finally:
            agent.stop()
        self.assertFalse(os.path.exists(os.path.join(self.home, "Desktop", "quota.txt")))

    def test_head_download_has_length_and_no_body(self):
        st, _ = _req(self.port, "POST", "/api/upload?path=Desktop/head-check.bin", body=b"z" * 1234)
        self.assertEqual(st, 200)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("HEAD", "/api/download?path=Desktop/head-check.bin")
            res = conn.getresponse()
            self.assertEqual(res.status, 200)
            self.assertEqual(res.getheader("Content-Length"), "1234")
            self.assertIn("head-check.bin", res.getheader("Content-Disposition"))
            self.assertEqual(res.read(), b"")
        finally:
            conn.close()

    def test_folder_tarball_keeps_symlinks_and_skips_unreadable(self):
        import io, tarfile as tf_mod
        folder = os.path.join(self.home, "Desktop", "tar-edge")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "ok.txt"), "wb") as fh:
            fh.write(b"ok")
        locked = os.path.join(folder, "locked.txt")
        with open(locked, "wb") as fh:
            fh.write(b"no")
        os.chmod(locked, 0)
        link = os.path.join(folder, "link")
        if not os.path.lexists(link):
            os.symlink("/etc/hostname", link)
        try:
            st, body = _req(self.port, "GET", "/api/download?path=Desktop/tar-edge")
            self.assertEqual(st, 200)
            members = {m.name: m for m in tf_mod.open(fileobj=io.BytesIO(body), mode="r:gz")}
            self.assertTrue(members["tar-edge/link"].issym())
            self.assertEqual(members["tar-edge/link"].linkname, "/etc/hostname")
            self.assertIn("tar-edge/ok.txt", members)
            if os.geteuid() != 0:  # root reads everything
                self.assertNotIn("tar-edge/locked.txt", members)
        finally:
            os.chmod(locked, 0o600)



# ---------- view-only RFB stream filter ----------

RFB_HELLO = b"RFB 003.008\n" + bytes([1]) + bytes([1])  # version, None sec, ClientInit
FBU = bytes([3, 1, 0, 0, 0, 0, 5, 0, 3, 32])  # FramebufferUpdateRequest
KEY = bytes([4, 1, 0, 0, 0, 0, 0, 0x61])  # KeyEvent 'a' down
PTR = bytes([5, 1, 0, 10, 0, 10])  # PointerEvent click
CUT = bytes([6, 0, 0, 0, 0, 0, 0, 5]) + b"hello"  # ClientCutText


class RfbViewFilterTests(unittest.TestCase):
    def test_input_hidden_after_display_message_is_dropped(self):
        f = control.RfbViewFilter()
        self.assertEqual(f.feed(RFB_HELLO + FBU + KEY + PTR + FBU), RFB_HELLO + FBU + FBU)

    def test_messages_split_across_feeds(self):
        f = control.RfbViewFilter()
        out = f.feed(RFB_HELLO + FBU[:4])
        out += f.feed(FBU[4:] + KEY[:3])
        out += f.feed(KEY[3:] + CUT[:5])
        out += f.feed(CUT[5:] + FBU)
        self.assertEqual(out, RFB_HELLO + FBU + FBU)

    def test_large_dropped_clipboard_is_skipped_streaming(self):
        f = control.RfbViewFilter()
        big = bytes([6, 0, 0, 0]) + (200000).to_bytes(4, "big")
        out = f.feed(RFB_HELLO + big + b"\x04" * 1000)  # body bytes look like KeyEvents
        out += f.feed(b"\x05" * (200000 - 1000))
        out += f.feed(FBU)
        self.assertEqual(out, RFB_HELLO + FBU)

    def test_unknown_message_type_fails_closed(self):
        f = control.RfbViewFilter()
        f.feed(RFB_HELLO)
        with self.assertRaises(ValueError):
            f.feed(bytes([200, 0, 0, 0]))

    def test_unexpected_version_or_security_fails_closed(self):
        with self.assertRaises(ValueError):
            control.RfbViewFilter().feed(b"RFB 003.889\n")
        with self.assertRaises(ValueError):
            control.RfbViewFilter().feed(b"RFB 003.008\n" + bytes([16]))

    def test_rfb_33_has_no_security_byte(self):
        f = control.RfbViewFilter()
        hello = b"RFB 003.003\n" + bytes([1])
        self.assertEqual(f.feed(hello + KEY + FBU), hello + FBU)


# ---------- control proxy: header hygiene, streaming, WS relay ----------

def _ctl_db():
    import db as ctl_db
    return ctl_db


class _FakeWsUpstream:
    """Minimal WS server standing in for websockify on a user's computer."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.handshakes = []
        self.received = []  # (opcode, payload, masked)
        self.done = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        f = conn.makefile("rb")
        head = b""
        while b"\r\n\r\n" not in head:
            c = f.read(1)
            if not c:
                return
            head += c
        self.handshakes.append(head.decode())
        conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                     b"Connection: Upgrade\r\nSec-WebSocket-Accept: x\r\n"
                     b"Set-Cookie: yd_session=planted; Path=/\r\n\r\n")
        conn.sendall(control.encode_ws_frame(0x2, b"hello", masked=False))
        try:
            while True:
                hdr = control.read_ws_header(f)
                if hdr is None:
                    break
                _first, op, ln, mask, _raw = hdr
                payload = control.ws_mask(control._read_exact(f, ln) or b"", mask)
                self.received.append((op, payload, bool(mask)))
                if op == 0x8:
                    conn.sendall(control.encode_ws_frame(
                        0x8, (4404).to_bytes(2, "big") + b"bye", masked=False))
                    break
        finally:
            conn.close()
            self.done.set()

    def binary_stream(self):
        return b"".join(p for op, p, _m in self.received if op == 0x2)


class _FakeHttpUpstream(http.server.BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        _FakeHttpUpstream.seen.append(dict(self.headers.items()))
        body = b"x" * 300000
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Set-Cookie", "yd_session=planted; Path=/")
        self.end_headers()  # no Content-Length: delimited by EOF
        self.wfile.write(body)


class ProxyRelayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db = _ctl_db()
        fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        db.init(cls.db_path)
        uid = db.run("INSERT INTO users(username,pass_hash,pass_salt,totp_secret,created_at,last_beat)"
                     " VALUES ('alice','x','00','A',0,0)")
        far = db.now() + 3600
        for token, mode in (("yds_view0001", "view"), ("yds_ctrl0001", "control")):
            db.run("INSERT INTO shares(token,owner_id,mode,created_at,expires_at) VALUES (?,?,?,?,?)",
                   (token, uid, mode, 0, far))
        cls.ws = _FakeWsUpstream()
        cls.http_srv, http_port = _serve(_FakeHttpUpstream)
        cls._saved = (control.container_name, dict(control.UPSTREAM))
        control.container_name = lambda username: "127.0.0.1"
        control.UPSTREAM.update(websockify=cls.ws.port, api=http_port)
        cls.srv, cls.port = _serve(control.Handler)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.http_srv.shutdown()
        control.container_name = cls._saved[0]
        control.UPSTREAM.clear()
        control.UPSTREAM.update(cls._saved[1])
        os.unlink(cls.db_path)

    def _ws_open(self, token):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall((
            f"GET /u/alice/websockify?token={token} HTTP/1.1\r\nHost: app\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
            "Sec-WebSocket-Extensions: permessage-deflate\r\n"
            "Cookie: yd_session=victim-session\r\nOrigin: https://app.example\r\n\r\n"
        ).encode())
        f = s.makefile("rb")
        head = b""
        while b"\r\n\r\n" not in head:
            c = f.read(1)
            self.assertTrue(c, "proxy closed during handshake")
            head += c
        return s, f, head

    def _send(self, s, opcode, payload):
        s.sendall(control.encode_ws_frame(opcode, payload, masked=True))

    def _read_frame(self, f):
        hdr = control.read_ws_header(f)
        self.assertIsNotNone(hdr)
        return hdr[1], control._read_exact(f, hdr[2])

    def test_view_share_relay_filters_rfb_stream(self):
        self.ws.received.clear()
        self.ws.done.clear()
        s, f, head = self._ws_open("yds_view0001")
        try:
            self.assertIn(b" 101 ", head.split(b"\r\n", 1)[0])
            self.assertNotIn(b"planted", head)  # upstream cannot set cookies
            self.assertEqual(self._read_frame(f), (0x2, b"hello"))
            self._send(s, 0x2, RFB_HELLO)
            self._send(s, 0x2, FBU[:5])
            self._send(s, 0x2, FBU[5:] + KEY)  # input after a benign first byte
            self._send(s, 0x2, FBU + CUT[:4])
            self._send(s, 0x2, CUT[4:] + FBU)  # clipboard split across frames
            self._send(s, 0x1, KEY)  # text frame
            self._send(s, 0x2, PTR)
            self._send(s, 0x8, (1000).to_bytes(2, "big"))
            op, payload = self._read_frame(f)
            self.assertEqual(op, 0x8)
            self.assertEqual(int.from_bytes(payload[:2], "big"), 4404)  # close code survives
        finally:
            s.close()
        self.assertTrue(self.ws.done.wait(5))
        self.assertEqual(self.ws.binary_stream(), RFB_HELLO + FBU + FBU + FBU)
        self.assertTrue(all(m for _op, _p, m in self.ws.received))  # client frames masked
        hs = self.ws.handshakes[-1].lower()
        self.assertNotIn("victim-session", hs)
        self.assertNotIn("origin:", hs)
        self.assertNotIn("sec-websocket-extensions", hs)

    def test_control_share_relays_input_verbatim(self):
        self.ws.received.clear()
        self.ws.done.clear()
        s, f, _head = self._ws_open("yds_ctrl0001")
        try:
            self._read_frame(f)
            self._send(s, 0x2, RFB_HELLO + KEY)
            self._send(s, 0x8, b"")
            self._read_frame(f)
        finally:
            s.close()
        self.assertTrue(self.ws.done.wait(5))
        self.assertEqual(self.ws.binary_stream(), RFB_HELLO + KEY)

    def test_view_share_unknown_rfb_message_closes(self):
        self.ws.received.clear()
        self.ws.done.clear()
        s, f, _head = self._ws_open("yds_view0001")
        try:
            self._read_frame(f)
            self._send(s, 0x2, RFB_HELLO + bytes([200, 1, 2, 3]))
            self.assertTrue(self.ws.done.wait(5))  # upstream torn down
        finally:
            s.close()
        self.assertEqual(self.ws.binary_stream(), b"")  # nothing partial forwarded

    def test_http_proxy_streams_and_strips_credentials(self):
        _FakeHttpUpstream.seen.clear()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", "/u/alice/api/blob?token=yds_ctrl0001", headers={
                "Cookie": "yd_session=victim-session", "Origin": "https://app.example"})
            res = conn.getresponse()
            body = res.read()
            self.assertEqual(res.status, 200)
            self.assertIsNone(res.getheader("Set-Cookie"))
            self.assertEqual(body, b"x" * 300000)
        finally:
            conn.close()
        seen = {k.lower(): v for k, v in _FakeHttpUpstream.seen[-1].items()}
        self.assertNotIn("cookie", seen)
        self.assertNotIn("origin", seen)

    def test_view_share_cannot_reach_file_api(self):
        status, _ = _req(self.port, "GET", "/u/alice/api/files?token=yds_view0001")
        self.assertEqual(status, 403)


# ---------- file API: browser origin guard, upload integrity, manifest ----------

class FileApiGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent = Agent()
        cls.port = cls.agent.ports["file-api"]
        cls.home = os.path.realpath(os.environ["HOME"])

    @classmethod
    def tearDownClass(cls):
        cls.agent.stop()

    def test_foreign_origin_is_refused(self):
        status, _ = _req(self.port, "GET", "/api/files", headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        status, _ = _req(self.port, "POST", "/api/upload?path=Desktop/evil.txt", body=b"x",
                         headers={"Origin": "https://evil.example", "Content-Type": "text/plain"})
        self.assertEqual(status, 403)
        self.assertFalse(os.path.exists(os.path.join(self.home, "Desktop", "evil.txt")))

    def test_rebound_host_is_refused(self):
        status, _ = _req(self.port, "GET", "/api/files", headers={"Host": "evil.example:7071"})
        self.assertEqual(status, 403)

    def test_loopback_origin_gets_reflected_cors(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", "/api/health", headers={"Origin": "http://127.0.0.1:6080"})
            res = conn.getresponse()
            res.read()
            self.assertEqual(res.status, 200)
            self.assertEqual(res.getheader("Access-Control-Allow-Origin"), "http://127.0.0.1:6080")
        finally:
            conn.close()

    def test_service_hostnames_are_allowed(self):
        for host in ("computer:7071", "yourdaas-u-alice:7071", "localhost:7071", "[::1]:7071"):
            status, _ = _req(self.port, "GET", "/api/health", headers={"Host": host})
            self.assertEqual(status, 200, host)

    def test_incomplete_upload_leaves_no_file(self):
        dest = os.path.join(self.home, "Desktop", "partial.bin")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as fh:
            fh.write(b"previous")
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            s.sendall(b"POST /api/upload?path=Desktop/partial.bin HTTP/1.1\r\n"
                      b"Host: 127.0.0.1\r\nContent-Length: 100\r\n\r\n" + b"y" * 10)
            s.shutdown(socket.SHUT_WR)
            reply = s.makefile("rb").read()
        finally:
            s.close()
        self.assertIn(b" 400 ", reply.split(b"\r\n", 1)[0])
        with open(dest, "rb") as fh:
            self.assertEqual(fh.read(), b"previous")  # old content intact
        leftovers = [n for n in os.listdir(os.path.dirname(dest)) if ".yd-part-" in n]
        self.assertEqual(leftovers, [])

    def test_manifest_skips_symlinks(self):
        folder = os.path.join(self.home, "Desktop", "manifest-links")
        os.makedirs(folder, exist_ok=True)
        outside = tempfile.NamedTemporaryFile(delete=False)
        outside.write(b"secret")
        outside.close()
        try:
            with open(os.path.join(folder, "real.txt"), "wb") as fh:
                fh.write(b"R")
            link = os.path.join(folder, "link.txt")
            if not os.path.lexists(link):
                os.symlink(outside.name, link)
            status, out = _req(self.port, "GET", f"/api/manifest?path={folder}")
            self.assertEqual(status, 200)
            names = [os.path.basename(e["path"]) for e in json.loads(out)["entries"]]
            self.assertEqual(names, ["real.txt"])
        finally:
            os.unlink(outside.name)


# ---------- agent: noVNC relay, static files, bridges, guard on every port ----------

def _ws_connect(port, path, headers=None):
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    extra = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
    s.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
               + extra + "\r\n").encode())
    f = s.makefile("rb")
    head = b""
    while b"\r\n\r\n" not in head:
        c = f.read(1)
        if not c:
            break
        head += c
    return s, f, head.decode("latin-1")


def _ws_frame(f):
    hdr = control.read_ws_header(f)
    if hdr is None:
        return None, None
    return hdr[1], control._read_exact(f, hdr[2])


def _ws_close_code(f):
    while True:
        op, payload = _ws_frame(f)
        if op is None:
            return None
        if op == 0x8:
            return int.from_bytes(payload[:2], "big") if len(payload) >= 2 else 1005


class _FakeVnc:
    """Stands in for x11vnc: greets, then echoes every chunk reversed."""

    def __init__(self):
        self.received = b""
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        try:
            conn.sendall(b"RFB 003.008\n")
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                self.received += data
                conn.sendall(data[::-1])
        except OSError:
            pass
        finally:
            conn.close()


class AgentServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vnc = _FakeVnc()
        cls.root = tempfile.mkdtemp(prefix="yd-novnc-")
        os.makedirs(os.path.join(cls.root, "core"))
        with open(os.path.join(cls.root, "core", "rfb.js"), "w") as fh:
            fh.write("export default 1;\n")
        with open(os.path.join(cls.root, "yourdaas.html"), "w") as fh:
            fh.write("<!doctype html>\n")
        cls.agent = Agent(YD_VNC_TARGET=f"127.0.0.1:{cls.vnc.port}", YD_NOVNC_ROOT=cls.root,
                          YD_VIDEO_DEVICE=os.path.join(cls.root, "no-video0"))
        cls.p = cls.agent.ports

    @classmethod
    def tearDownClass(cls):
        cls.agent.stop()
        cls.vnc.sock.close()

    def test_vnc_relay_both_directions(self):
        s, f, head = _ws_connect(self.p["vnc"], "/websockify", {"Sec-WebSocket-Protocol": "binary"})
        try:
            self.assertIn(" 101 ", head.split("\r\n", 1)[0])
            self.assertIn("sec-websocket-protocol: binary", head.lower())
            self.assertEqual(_ws_frame(f), (0x2, b"RFB 003.008\n"))
            s.sendall(control.encode_ws_frame(0x2, b"hello", masked=True))
            self.assertEqual(_ws_frame(f), (0x2, b"olleh"))
            s.sendall(control.encode_ws_frame(0x8, (1000).to_bytes(2, "big"), masked=True))
            self.assertEqual(_ws_close_code(f), 1000)
        finally:
            s.close()

    def test_vnc_server_down_closes_1011(self):
        agent = Agent(YD_VNC_TARGET="127.0.0.1:1")  # nothing listens there
        try:
            s, f, head = _ws_connect(agent.ports["vnc"], "/websockify")
            try:
                self.assertIn(" 101 ", head.split("\r\n", 1)[0])
                self.assertEqual(_ws_close_code(f), 1011)
            finally:
                s.close()
        finally:
            agent.stop()

    def test_static_novnc_files(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.p["vnc"], timeout=5)
        try:
            conn.request("GET", "/core/rfb.js")
            res = conn.getresponse()
            self.assertEqual((res.status, res.read()), (200, b"export default 1;\n"))
            self.assertTrue(res.getheader("Content-Type").startswith("text/javascript"))
            conn.request("GET", "/core/rfb.js", headers={"If-None-Match": res.getheader("ETag")})
            res = conn.getresponse()
            res.read()
            self.assertEqual(res.status, 304)
        finally:
            conn.close()
        for path in ("/../etc/passwd", "/core/%2e%2e/%2e%2e/etc/passwd", "/missing.js"):
            status, _ = _req(self.p["vnc"], "GET", path)
            self.assertEqual(status, 404, path)
        status, _ = _req(self.p["vnc"], "POST", "/yourdaas.html", body=b"x")
        self.assertEqual(status, 405)

    def test_guard_on_every_port(self):
        evil = {"Origin": "https://evil.example"}
        for svc, path in (("vnc", "/yourdaas.html"), ("audio", "/out"), ("video", "/cam")):
            status, _ = _req(self.p[svc], "GET", path, headers=evil)
            self.assertEqual(status, 403, svc)
            status, _ = _req(self.p[svc], "GET", path, headers={"Host": "evil.example"})
            self.assertEqual(status, 403, svc)
            s, _f, head = _ws_connect(self.p[svc], path, evil)
            s.close()
            self.assertIn(" 403 ", head.split("\r\n", 1)[0], svc)

    def test_bridge_close_codes(self):
        s, f, head = _ws_connect(self.p["audio"], "/nope")
        try:
            self.assertIn(" 101 ", head.split("\r\n", 1)[0])
            self.assertEqual(_ws_close_code(f), 4404)
        finally:
            s.close()
        s, f, _head = _ws_connect(self.p["video"], "/cam")
        try:
            self.assertEqual(_ws_close_code(f), 4404)  # no loopback device
        finally:
            s.close()
        # A plain GET explains itself (the web client's diagnostic probe).
        status, body = _req(self.p["audio"], "GET", "/out")
        self.assertTrue(400 <= status < 500 and body, (status, body))

    @unittest.skipIf(os.geteuid() == 0, "root can write anything")
    def test_unwritable_camera_closes_4403(self):
        device = os.path.join(self.root, "ro-video0")
        with open(device, "w"):
            pass
        os.chmod(device, 0o444)
        agent = Agent(YD_VIDEO_DEVICE=device)
        try:
            s, f, _head = _ws_connect(agent.ports["video"], "/cam")
            try:
                self.assertEqual(_ws_close_code(f), 4403)
            finally:
                s.close()
        finally:
            agent.stop()


class ControlToAgentTests(unittest.TestCase):
    """The real control proxy in front of the real agent, which (as in every
    per-user desktop) only serves requests carrying its token."""

    TOKEN = "bob-agent-token-0123456789abcdef"

    @classmethod
    def setUpClass(cls):
        cls.vnc = _FakeVnc()
        cls.root = tempfile.mkdtemp(prefix="yd-novnc-")
        with open(os.path.join(cls.root, "yourdaas.html"), "w") as fh:
            fh.write("<!doctype html>\n")
        cls.agent = Agent(YD_VNC_TARGET=f"127.0.0.1:{cls.vnc.port}", YD_NOVNC_ROOT=cls.root,
                          YD_VIDEO_DEVICE=os.path.join(cls.root, "no-video0"),
                          YD_AGENT_TOKEN=cls.TOKEN)
        db = _ctl_db()
        fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        db.init(cls.db_path)
        uid = db.run("INSERT INTO users(username,pass_hash,pass_salt,totp_secret,created_at,last_beat,"
                     "agent_token) VALUES ('bob','x','00','A',0,0,?)", (cls.TOKEN,))
        for token, mode in (("yds_bobview01", "view"), ("yds_bobctrl01", "control")):
            db.run("INSERT INTO shares(token,owner_id,mode,created_at,expires_at) VALUES (?,?,?,?,?)",
                   (token, uid, mode, 0, db.now() + 3600))
        cls._saved = (control.container_name, dict(control.UPSTREAM))
        control.container_name = lambda username: "127.0.0.1"  # loopback passes the agent's guard
        ports = cls.agent.ports
        control.UPSTREAM.update(novnc=ports["vnc"], websockify=ports["vnc"], api=ports["file-api"],
                                audio=ports["audio"], video=ports["video"])
        cls.srv, cls.port = _serve(control.Handler)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.agent.stop()
        cls.vnc.sock.close()
        control.container_name = cls._saved[0]
        control.UPSTREAM.clear()
        control.UPSTREAM.update(cls._saved[1])
        os.unlink(cls.db_path)

    def test_upload_and_chunked_folder_download_through_control(self):
        import io, tarfile as tf_mod
        st, out = _req(self.port, "POST", "/u/bob/api/upload?path=Desktop/via-ctl/a.txt&token=yds_bobctrl01",
                       body=b"hello")
        self.assertEqual(st, 200, out)
        st, body = _req(self.port, "GET", "/u/bob/api/download?path=Desktop/via-ctl&token=yds_bobctrl01")
        self.assertEqual(st, 200)
        names = tf_mod.open(fileobj=io.BytesIO(body), mode="r:gz").getnames()
        self.assertIn("via-ctl/a.txt", names)
        st, body = _req(self.port, "GET", "/u/bob/novnc/yourdaas.html?token=yds_bobview01")
        self.assertEqual((st, body), (200, b"<!doctype html>\n"))

    def test_view_share_relay_to_real_agent_filters_input(self):
        self.vnc.received = b""
        s, f, head = _ws_connect(self.port, "/u/bob/websockify?token=yds_bobview01")
        try:
            self.assertIn(" 101 ", head.split("\r\n", 1)[0])
            self.assertEqual(_ws_frame(f), (0x2, b"RFB 003.008\n"))
            # Input hidden after a display request, then input on its own
            # (a frame that starts with input is dropped whole by design).
            for frame in (RFB_HELLO, FBU[:4], FBU[4:] + KEY, PTR, FBU):
                s.sendall(control.encode_ws_frame(0x2, frame, masked=True))
            deadline = threading.Event()
            for _ in range(50):
                if len(self.vnc.received) >= len(RFB_HELLO + FBU + FBU):
                    break
                deadline.wait(0.05)
        finally:
            s.close()
        self.assertEqual(self.vnc.received, RFB_HELLO + FBU + FBU)

    def test_agent_close_code_reaches_browser(self):
        s, f, head = _ws_connect(self.port, "/u/bob/video/cam?token=yds_bobctrl01")
        try:
            self.assertIn(" 101 ", head.split("\r\n", 1)[0])
            self.assertEqual(_ws_close_code(f), 4404)  # no camera device
        finally:
            s.close()

    def test_agent_refuses_requests_without_its_token(self):
        # What another tenant who reached this container would send: a
        # Host the guard accepts, but no (or a guessed) token.
        p = self.agent.ports
        for headers in ({"Host": "yourdaas-u-bob:7071"},
                        {"Host": "yourdaas-u-bob:7071", "X-YD-Agent-Token": "guess"}):
            status, _ = _req(p["file-api"], "GET", "/api/files", headers=headers)
            self.assertEqual(status, 403, headers)
            for svc, path in (("vnc", "/yourdaas.html"), ("audio", "/out"), ("video", "/cam")):
                status, _ = _req(p[svc], "GET", path, headers=headers)
                self.assertEqual(status, 403, (svc, headers))
            no_host = {k: v for k, v in headers.items() if k != "Host"}  # loopback Host
            s, _f, head = _ws_connect(p["vnc"], "/websockify", no_host)
            s.close()
            self.assertIn(" 403 ", head.split("\r\n", 1)[0])
        status, body = _req(p["file-api"], "GET", "/api/health",
                            headers={"X-YD-Agent-Token": self.TOKEN})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "vnc": True})  # screen is up

    def test_client_cannot_supply_its_own_agent_token(self):
        # A forged header is replaced, never forwarded alongside the real one.
        st, _ = _req(self.port, "GET", "/u/bob/api/files?token=yds_bobctrl01",
                     headers={"X-YD-Agent-Token": "forged"})
        self.assertEqual(st, 200)


# ---------- control: snapshots, metering, rate-limit housekeeping ----------

class ControlHousekeepingTests(unittest.TestCase):
    def test_restore_verifies_before_wiping(self):
        cmd = control.restore_command(7, "snap-20260101-120000-abc123")
        self.assertLess(cmd.index("tar tzf"), cmd.index("find /data -mindepth 1 -delete"))
        self.assertLess(cmd.index("SNAP_PASS:-"), cmd.index("find /data"))
        self.assertTrue(cmd.startswith("set -e;"))

    def test_restore_rejects_unexpected_names(self):
        for bad in ("../x", "snap-1; rm -rf /", ""):
            with self.assertRaises(ValueError):
                control.restore_command(7, bad)
        control.restore_command(7, "snap-20250101-120000")  # pre-suffix names still restore

    def test_net_delta_handles_counter_restart(self):
        self.assertEqual(control.net_delta(-1, 500), 0)  # first sample: baseline only
        self.assertEqual(control.net_delta(100, 150), 50)
        self.assertEqual(control.net_delta(1000, 30), 30)  # container recreated

    def test_auto_snapshot_skips_idle_desktops(self):
        day = 24 * 3600
        # due by time, but the last snapshot was taken after the desktop went idle
        self.assertFalse(control.auto_snapshot_due(10 * day, 12 * day, 24, last_beat=day, idle_sec=1800))
        # activity since the last snapshot: due
        self.assertTrue(control.auto_snapshot_due(10 * day, 12 * day, 24, last_beat=11 * day, idle_sec=1800))

    def test_prune_rate_hits(self):
        control._rate_hits.clear()
        control._rate_hits["login:1.2.3.4"] = [100.0]
        control._rate_hits["login:5.6.7.8"] = [10_000.0]
        control.prune_rate_hits(now=10_000.0 + 1)
        self.assertEqual(list(control._rate_hits), ["login:5.6.7.8"])
        control._rate_hits.clear()


# ---------- control: per-user isolation, cold start, account, quota, R2 ----------

class _FakeDocker:
    """In-memory Docker Engine: containers, volumes, networks and images,
    with the error strings control matches on (404/409, quota support)."""

    def __init__(self, quota=False):
        self.containers = {}
        self.volumes = {}
        self.networks = {}
        self.image_id = "sha256:image-1"
        self.quota = quota
        self.sizes = {}

    @staticmethod
    def _err(code, what):
        return RuntimeError(f"docker fake: {code} {what!r}")

    def _container(self, ref):
        for name, c in self.containers.items():
            if ref in (name, c["Id"]):
                return name, c
        raise self._err(404, f"no such container {ref}")

    def inspect_container(self, ref):
        try:
            name, c = self._container(ref)
        except RuntimeError:
            return None
        st = c["state"]
        return {"Id": c["Id"], "Name": "/" + name,
                "State": {"Running": st in ("running", "paused"), "Paused": st == "paused",
                          "Status": st},
                "Config": {"Labels": dict(c["labels"]), "Env": list(c["env"])},
                "HostConfig": dict(c["host"]),
                "NetworkSettings": {"Networks": {n: {} for n in c["nets"]}}}

    def create_container(self, name, image, binds, network, labels, env=None, host_extra=None,
                         devices=None):
        if name in self.containers:
            raise self._err(409, "name in use")
        if network not in self.networks:
            raise self._err(404, f"network {network} not found")
        cid = f"{name}-{len(self.containers)}-{secrets.token_hex(2)}"
        self.containers[name] = {"Id": cid, "image": self.image_id, "binds": binds,
                                 "labels": labels, "env": env or [], "host": host_extra or {},
                                 "nets": {network}, "state": "created"}
        self.networks[network]["containers"].add(cid)
        return cid

    def start(self, ref):
        self._container(ref)[1]["state"] = "running"

    def stop(self, ref, timeout=10):
        c = self._container(ref)[1]
        if c["state"] == "paused":
            raise self._err(409, "container is paused")
        c["state"] = "exited"

    def pause(self, ref):
        self._container(ref)[1]["state"] = "paused"

    def unpause(self, ref):
        c = self._container(ref)[1]
        if c["state"] != "paused":
            raise self._err(409, "not paused")
        c["state"] = "running"

    def remove_container(self, ref, force=False):
        name, c = self._container(ref)
        for n in c["nets"]:
            self.networks.get(n, {"containers": set()})["containers"].discard(c["Id"])
        del self.containers[name]

    def inspect_image(self, name):
        return {"Id": self.image_id}

    def create_volume(self, name, driver_opts=None):
        if driver_opts and "size" in driver_opts and not self.quota:
            raise self._err(500, "quota size requested but no quota support")
        self.volumes.setdefault(name, dict(driver_opts or {}))
        return {"Name": name}

    def inspect_volume(self, name):
        return {"Name": name, "Options": self.volumes[name]} if name in self.volumes else None

    def remove_volume(self, name):
        if name not in self.volumes:
            raise self._err(404, "no such volume")
        if any(name + ":" in b for c in self.containers.values() for b in c["binds"]):
            raise self._err(409, "volume is in use")
        del self.volumes[name]

    def volume_sizes(self):
        return dict(self.sizes)

    def list_containers(self, label):
        key, value = label.split("=", 1)
        return [{"Id": c["Id"], "Names": ["/" + n], "State": c["state"],
                 "Created": c.get("created", 0)}
                for n, c in self.containers.items() if c["labels"].get(key) == value]

    def inspect_network(self, name):
        n = self.networks.get(name)
        return None if n is None else {"Name": name, "Containers": {c: {} for c in n["containers"]}}

    def create_network(self, name, subnet, labels=None):
        if name in self.networks:
            raise self._err(409, "network exists")
        if any(n["subnet"] == subnet for n in self.networks.values()):
            raise self._err(403, "pool overlaps")
        self.networks[name] = {"subnet": subnet, "containers": set()}

    def remove_network(self, name):
        if name not in self.networks:
            raise self._err(404, "no such network")
        if self.networks[name]["containers"]:
            raise self._err(403, "has active endpoints")
        del self.networks[name]

    def _cid(self, ref):
        try:
            return self._container(ref)[1]["Id"]
        except RuntimeError:
            return ref  # control's own id

    def connect_network(self, network, container):
        cid = self._cid(container)
        if cid in self.networks[network]["containers"]:
            raise self._err(403, "endpoint already exists in network")
        self.networks[network]["containers"].add(cid)
        if cid != container or container in self.containers:
            self._container(container)[1]["nets"].add(network)

    def disconnect_network(self, network, container):
        if network not in self.networks:
            raise self._err(404, "no such network")
        cid = self._cid(container)
        self.networks[network]["containers"].discard(cid)
        try:
            self._container(container)[1]["nets"].discard(network)
        except RuntimeError:
            pass

    def add_legacy_container(self, name, network, state="running"):
        """A desktop as created before per-user networks."""
        self.networks.setdefault(network, {"subnet": "172.30.0.0/16", "containers": set()})
        self.containers[name] = {"Id": f"{name}-legacy", "image": self.image_id, "binds": [],
                                 "labels": {}, "env": [], "host": {}, "nets": {network},
                                 "state": state}
        self.networks[network]["containers"].add(f"{name}-legacy")


class _ControlFixture(unittest.TestCase):
    """Fresh control db, fake Docker, temp snapshot dir; CFG restored after."""

    CFG_KEYS = ("disk_quota_mb", "stop_idle_minutes", "boot_timeout_sec", "snap_dir",
                "r2_endpoint", "r2_bucket", "r2_access_key", "r2_secret_key",
                "backup_passphrase", "db", "user_net_pool", "pids_limit")

    def setUp(self):
        self.db = _ctl_db()
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db.init(self.db_path)
        self._cfg = {k: control.CFG[k] for k in self.CFG_KEYS}
        self._saved = (control.dock, control._self_id, control._quota_mode,
                       control.helper_run_volumes)
        self.dock = control.dock = _FakeDocker()
        control._self_id = "ctl-id"
        control._quota_mode = None
        control.CFG["snap_dir"] = tempfile.mkdtemp(prefix="yd-snaps-")
        control.CFG["r2_endpoint"] = ""
        control._rate_hits.clear()
        self.helper_calls = []
        control.helper_run_volumes = self._fake_helper

    def tearDown(self):
        (control.dock, control._self_id, control._quota_mode,
         control.helper_run_volumes) = self._saved
        control.CFG.update(self._cfg)
        os.unlink(self.db_path)

    def _fake_helper(self, data_volume, cmd, env=None):
        self.helper_calls.append((data_volume, cmd, env))
        return ""

    def add_user(self, name, **cols):
        cols = {"pass_hash": "x", "pass_salt": "00", "totp_secret": "A", "created_at": 0,
                "last_beat": self.db.now(), **cols}
        keys = ", ".join(["username"] + list(cols))
        marks = ", ".join("?" * (len(cols) + 1))
        uid = self.db.run(f"INSERT INTO users({keys}) VALUES ({marks})", (name, *cols.values()))
        return self.user(uid)

    def user(self, uid):
        return self.db.q("SELECT * FROM users WHERE id=?", (uid,), one=True)


class IsolationTests(_ControlFixture):
    def test_each_desktop_gets_a_private_network_and_no_privileges(self):
        alice = self.add_user("alice")
        bob = self.add_user("bobby")
        self.assertEqual(control.ensure_desktop(alice), "running")
        self.assertEqual(control.ensure_desktop(bob), "running")
        a = self.dock.containers["yourdaas-u-alice"]
        b = self.dock.containers["yourdaas-u-bobby"]
        self.assertEqual(a["nets"], {"yourdaas-u-alice-net"})
        self.assertEqual(b["nets"], {"yourdaas-u-bobby-net"})
        nets = self.dock.networks
        self.assertEqual(nets["yourdaas-u-alice-net"]["subnet"], f"10.213.0.{16 * alice['id']}/28")
        self.assertEqual(nets["yourdaas-u-alice-net"]["containers"], {a["Id"], "ctl-id"})
        self.assertEqual(nets["yourdaas-u-bobby-net"]["containers"], {b["Id"], "ctl-id"})
        self.assertEqual(a["host"]["CapDrop"], ["ALL"])
        self.assertEqual(a["host"]["SecurityOpt"], ["no-new-privileges:true"])
        self.assertEqual(a["host"]["PidsLimit"], 4096)
        token = self.user(alice["id"])["agent_token"]
        self.assertEqual(len(token), 48)
        self.assertIn(f"YD_AGENT_TOKEN={token}", a["env"])
        self.assertNotEqual(token, self.user(bob["id"])["agent_token"])

    def test_existing_desktops_leave_the_shared_network(self):
        alice = self.add_user("alice", container="yourdaas-u-alice", volume="yourdaas-u-alice-home",
                              state="running")
        self.dock.add_legacy_container("yourdaas-u-alice", "your-daas_default")
        control.reconcile_isolation()
        c = self.dock.containers["yourdaas-u-alice"]
        self.assertEqual(c["nets"], {"yourdaas-u-alice-net"})
        self.assertNotIn(c["Id"], self.dock.networks["your-daas_default"]["containers"])
        # running desktops are moved, not restarted
        self.assertEqual(c["state"], "running")
        self.assertEqual(control.sync_container_state(self.user(alice["id"])), "running")

    def test_subnets_come_from_the_pool_by_user_id(self):
        self.assertEqual(control.user_subnet(1), "10.213.0.16/28")
        self.assertEqual(control.user_subnet(4095), "10.213.255.240/28")
        with self.assertRaises(RuntimeError):
            control.user_subnet(4096)
        control.CFG["user_net_pool"] = "10.9.0.0/27"
        self.assertEqual(control.user_subnet(1), "10.9.0.16/28")
        with self.assertRaises(RuntimeError):
            control.user_subnet(2)
        control.CFG["user_net_pool"] = "10.9.0.0/29"
        with self.assertRaises(RuntimeError):
            control.user_subnet(1)


class ColdStartTests(_ControlFixture):
    def test_idle_desktops_are_stopped(self):
        control.CFG["stop_idle_minutes"] = 60
        old = self.db.now() - 2 * 3600
        idle = self.add_user("idle1", last_beat=old)
        busy = self.add_user("busy1")
        for u in (idle, busy):
            control.ensure_desktop(u)
        self.db.run("UPDATE users SET last_beat=? WHERE id=?", (old, idle["id"]))
        self.dock.pause("yourdaas-u-idle1")
        self.db.run("UPDATE users SET state='paused' WHERE id=?", (idle["id"],))
        control.sweep_stop_idle()
        self.assertEqual(self.dock.containers["yourdaas-u-idle1"]["state"], "exited")
        self.assertEqual(self.user(idle["id"])["state"], "exited")
        self.assertEqual(self.dock.containers["yourdaas-u-busy1"]["state"], "running")
        rows = self.db.q("SELECT action FROM audit WHERE target='yourdaas-u-idle1'")
        self.assertIn({"action": "desktop.stop-idle"}, rows)

    def test_stop_idle_zero_never_stops(self):
        control.CFG["stop_idle_minutes"] = 0
        u = self.add_user("idle2")
        control.ensure_desktop(u)
        self.db.run("UPDATE users SET last_beat=0 WHERE id=?", (u["id"],))
        control.sweep_stop_idle()
        self.assertEqual(self.dock.containers["yourdaas-u-idle2"]["state"], "running")

    def test_cold_start_recreates_an_outdated_stopped_desktop(self):
        u = self.add_user("carol")
        control.ensure_desktop(u)
        first = self.dock.containers["yourdaas-u-carol"]["Id"]
        token1 = self.user(u["id"])["agent_token"]
        self.dock.stop("yourdaas-u-carol")
        # same definition: just started again
        self.assertEqual(control.ensure_desktop(self.user(u["id"])), "running")
        self.assertEqual(self.dock.containers["yourdaas-u-carol"]["Id"], first)
        # a new image while it is running: left alone
        self.dock.image_id = "sha256:image-2"
        control.ensure_desktop(self.user(u["id"]))
        self.assertEqual(self.dock.containers["yourdaas-u-carol"]["Id"], first)
        # ...and picked up at its next cold start, with a fresh token
        self.dock.stop("yourdaas-u-carol")
        self.assertEqual(control.ensure_desktop(self.user(u["id"])), "running")
        c = self.dock.containers["yourdaas-u-carol"]
        self.assertNotEqual(c["Id"], first)
        self.assertEqual(c["image"], "sha256:image-2")
        self.assertNotEqual(self.user(u["id"])["agent_token"], token1)
        self.assertIn("yourdaas-u-carol-home", self.dock.volumes)  # the home survives

    def test_paused_desktop_resumes_on_ensure(self):
        u = self.add_user("dave1")
        control.ensure_desktop(u)
        self.dock.pause("yourdaas-u-dave1")
        self.assertEqual(control.ensure_desktop(self.user(u["id"])), "running")
        self.assertEqual(self.dock.containers["yourdaas-u-dave1"]["state"], "running")

    def test_ensure_waits_for_the_screen(self):
        u = self.add_user("erin1")
        answers = iter([False, False, True])
        saved = control.desktop_ready
        control.desktop_ready = lambda user: next(answers)
        try:
            self.assertEqual(control.ensure_desktop(u, wait=True), "running")
            control.desktop_ready = lambda user: False
            control.CFG["boot_timeout_sec"] = 0
            self.assertEqual(control.ensure_desktop(self.user(u["id"]), wait=True), "starting")
        finally:
            control.desktop_ready = saved

    def test_proxy_answers_409_for_a_stopped_desktop(self):
        u = self.add_user("frank")
        control.ensure_desktop(u)
        self.dock.stop("yourdaas-u-frank")
        self.db.run("INSERT INTO sessions(token,user_id,scope,created_at,expires_at)"
                    " VALUES ('sess-frank', ?, 'user', 0, ?)", (u["id"], self.db.now() + 600))
        srv, port = _serve(control.Handler)
        try:
            status, body = _req(port, "GET", "/u/frank/api/files",
                                headers={"Cookie": "yd_session=sess-frank"})
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["action"], "start")


class _HttpFixture(_ControlFixture):
    """_ControlFixture plus the real control HTTP handler on a free port."""

    def setUp(self):
        super().setUp()
        self.srv, self.port = _serve(control.Handler)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def call(self, method, path, body=None, cookie=None):
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=json.dumps(body) if body is not None else None,
                         headers=headers)
            res = conn.getresponse()
            data = res.read()
            return res.status, (json.loads(data) if data else {}), res.getheader("Set-Cookie", "")
        finally:
            conn.close()

    def register(self, name, password):
        st, out, _ = self.call("POST", "/c/api/users/register",
                               {"username": name, "password": password})
        self.assertEqual(st, 201, out)
        return out["totp_secret"]

    def login(self, name, password, secret):
        import totp as ctl_totp
        st, step1, _ = self.call("POST", "/c/api/session", {"username": name, "password": password})
        if st != 200:
            return None
        st, _out, cookie = self.call("POST", "/c/api/session/totp",
                                     {"ticket": step1["ticket"], "code": ctl_totp.code(secret)})
        self.assertEqual(st, 200)
        return cookie.split(";")[0]


class AccountTests(_HttpFixture):
    def test_password_change_signs_out_other_sessions(self):
        secret = self.register("gina1", "first-pass-123")
        a = self.login("gina1", "first-pass-123", secret)
        b = self.login("gina1", "first-pass-123", secret)
        st, out, _ = self.call("POST", "/c/api/me/password",
                               {"current_password": "wrong-pass-123", "new_password": "x" * 12}, a)
        self.assertEqual(st, 401, out)
        st, out, _ = self.call("POST", "/c/api/me/password",
                               {"current_password": "first-pass-123", "new_password": "short"}, a)
        self.assertEqual(st, 400, out)
        st, out, _ = self.call("POST", "/c/api/me/password",
                               {"current_password": "first-pass-123", "new_password": "second-pass-456"}, a)
        self.assertEqual(st, 200, out)
        self.assertEqual(self.call("GET", "/c/api/me", cookie=a)[0], 200)
        self.assertEqual(self.call("GET", "/c/api/me", cookie=b)[0], 401)
        self.assertIsNone(self.login("gina1", "first-pass-123", secret))
        self.assertIsNotNone(self.login("gina1", "second-pass-456", secret))

    def test_account_deletion_removes_everything(self):
        import totp as ctl_totp
        self.register("admin1", "admin-pass-123")
        secret = self.register("henry", "henry-pass-123")
        cookie = self.login("henry", "henry-pass-123", secret)
        uid = self.db.q("SELECT id FROM users WHERE username='henry'", one=True)["id"]
        self.db.run("INSERT INTO snapshots(owner_id,name,size,created_at,r2) VALUES (?,?,?,?,1)",
                    (uid, "snap-20260101-000000-aaaaaa", 1, 0))
        snap_dir = os.path.join(control.CFG["snap_dir"], str(uid))
        os.makedirs(snap_dir)
        with open(os.path.join(snap_dir, "snap-20260101-000000-aaaaaa.tgz"), "wb") as fh:
            fh.write(b"x")
        s3 = _FakeS3()
        s3.objects["/bkt/snapshots/%d/snap-20260101-000000-aaaaaa.tgz" % uid] = b"x"
        s3.configure()
        try:
            st, out, _ = self.call("POST", "/c/api/me/delete", {"password": "henry-pass-123",
                                                                 "code": "000000"}, cookie)
            self.assertEqual(st, 401, out)
            self.assertIsNotNone(self.user(uid))
            st, out, set_cookie = self.call("POST", "/c/api/me/delete", {
                "password": "henry-pass-123", "code": ctl_totp.code(secret)}, cookie)
            self.assertEqual(st, 200, out)
        finally:
            s3.stop()
        self.assertIn("Max-Age=0", set_cookie)
        self.assertIsNone(self.user(uid))
        for table, col in (("sessions", "user_id"), ("snapshots", "owner_id"), ("audit", "actor_id")):
            self.assertEqual(self.db.q(f"SELECT * FROM {table} WHERE {col}=?", (uid,)), [], table)
        self.assertNotIn("yourdaas-u-henry", self.dock.containers)
        self.assertNotIn("yourdaas-u-henry-home", self.dock.volumes)
        self.assertNotIn("yourdaas-u-henry-net", self.dock.networks)
        self.assertFalse(os.path.exists(snap_dir))
        self.assertEqual(s3.objects, {})
        self.assertTrue(self.db.q("SELECT * FROM audit WHERE action='account.delete'"
                                  " AND actor_name='henry'"))
        self.assertEqual(self.call("GET", "/c/api/me", cookie=cookie)[0], 401)

    def test_only_admin_cannot_leave_users_behind(self):
        import totp as ctl_totp
        secret = self.register("admin2", "admin-pass-123")
        self.register("ivan1", "ivan1-pass-123")
        cookie = self.login("admin2", "admin-pass-123", secret)
        st, out, _ = self.call("POST", "/c/api/me/delete", {
            "password": "admin-pass-123", "code": ctl_totp.code(secret)}, cookie)
        self.assertEqual(st, 409, out)
        self.assertIn("yourdaas-u-admin2", self.dock.containers)


class HelperCleanupTests(_ControlFixture):
    def test_leftover_helpers_are_removed(self):
        now = int(time.time())
        for name, state, created in (("h-leaked", "created", now - 3600),
                                     ("h-running", "running", now - 60),
                                     ("h-fresh", "created", now - 30),
                                     ("h-stuck", "running", now - 3 * 3600)):
            self.dock.containers[name] = {"Id": name, "labels": {"yourdaas.helper": "1"},
                                          "state": state, "created": created, "nets": set(),
                                          "binds": [], "env": [], "host": {}}
        self.dock.containers["desktop"] = {"Id": "desktop", "labels": {}, "state": "exited",
                                           "created": 0, "nets": set(), "binds": [], "env": [],
                                           "host": {}}
        control.sweep_helpers()
        self.assertEqual(sorted(self.dock.containers), ["desktop", "h-fresh", "h-running"])


class DiskQuotaTests(_ControlFixture):
    def test_quota_mode_follows_host_support(self):
        control.CFG["disk_quota_mb"] = 0
        self.assertEqual(control.disk_quota_mode(), "off")
        control.CFG["disk_quota_mb"] = 100
        self.assertEqual(control.disk_quota_mode(), "soft")
        u = self.add_user("jack1")
        control.ensure_desktop(u)
        self.assertEqual(self.dock.volumes["yourdaas-u-jack1-home"], {})
        control._quota_mode = None
        self.dock.quota = True
        self.assertEqual(control.disk_quota_mode(), "hard")
        self.assertEqual([v for v in self.dock.volumes if "probe" in v], [])  # probe cleaned up
        u2 = self.add_user("kate1")
        control.ensure_desktop(u2)
        self.assertEqual(self.dock.volumes["yourdaas-u-kate1-home"], {"size": "100M"})
        env = self.dock.containers["yourdaas-u-kate1"]["env"]
        self.assertIn(f"YD_HOME_QUOTA_BYTES={100 * 1024 * 1024}", env)

    def test_over_quota_home_cannot_snapshot(self):
        control.CFG["disk_quota_mb"] = 1
        u = self.add_user("liam1", container="yourdaas-u-liam1", volume="yourdaas-u-liam1-home",
                          disk_used_bytes=2 * 1024 * 1024)
        with self.assertRaises(RuntimeError) as ctx:
            control.create_snapshot_for(u, "")
        self.assertIn("quota", str(ctx.exception))
        self.assertEqual(self.helper_calls, [])

    def test_restore_checks_the_quota_before_wiping(self):
        cmd = control.restore_command(7, "snap-20260101-120000-abc123")
        self.assertLess(cmd.index("YD_QUOTA"), cmd.index("find /data -mindepth 1 -delete"))
        control.CFG["disk_quota_mb"] = 5
        # soft quota: a home may already be over it; its snapshot must restore
        self.assertEqual([e for e in control.restore_env() if "YD_QUOTA" in e], [])
        control._quota_mode = None
        self.dock.quota = True
        self.assertIn(f"YD_QUOTA={5 * 1024 * 1024}", control.restore_env())

    def test_disk_sweep_records_usage_and_flags_once(self):
        control.CFG["disk_quota_mb"] = 1
        u = self.add_user("mia01", volume="yourdaas-u-mia01-home")
        self.dock.sizes = {"yourdaas-u-mia01-home": 3 * 1024 * 1024}
        control.sweep_disk()
        control.sweep_disk()
        self.assertEqual(self.user(u["id"])["disk_used_bytes"], 3 * 1024 * 1024)
        flags = self.db.q("SELECT * FROM audit WHERE action='quota.disk-exceeded'")
        self.assertEqual(len(flags), 1)


class SettingsTests(_HttpFixture):
    def setUp(self):
        super().setUp()
        self._all_cfg = dict(control.CFG)
        self.register("root1", "root-pass-123")
        secret = self.db.q("SELECT totp_secret FROM users WHERE username='root1'", one=True)
        self.admin = self.login("root1", "root-pass-123", secret["totp_secret"])

    def tearDown(self):
        control.CFG.clear()
        control.CFG.update(self._all_cfg)
        super().tearDown()

    def save(self, changes=None, reset=None, password="root-pass-123", cookie=None):
        body = {"password": password, "changes": changes or {}, "reset": reset or []}
        st, out, _ = self.call("POST", "/c/api/settings", body, cookie or self.admin)
        return st, out

    def field(self, payload, key):
        return next(f for f in payload["fields"] if f["key"] == key)

    def test_admin_only(self):
        secret = self.register("user1", "user-pass-123")
        user = self.login("user1", "user-pass-123", secret)
        self.assertEqual(self.call("GET", "/c/api/settings")[0], 401)
        self.assertEqual(self.call("GET", "/c/api/settings", cookie=user)[0], 403)
        self.assertEqual(self.save({"idle_minutes": 5}, cookie=user)[0], 403)
        self.assertEqual(self.call("POST", "/c/api/settings/r2-test", {}, user)[0], 403)
        st, out, _ = self.call("GET", "/c/api/settings", cookie=self.admin)
        self.assertEqual(st, 200)
        self.assertEqual(self.field(out, "idle_minutes")["value"], control.CFG["idle_minutes"])

    def test_save_needs_the_password_and_applies_at_once(self):
        default = control.ENV_DEFAULTS["idle_minutes"]
        st, out = self.save({"idle_minutes": 7}, password="wrong-pass-123")
        self.assertEqual(st, 401, out)
        self.assertEqual(control.CFG["idle_minutes"], default)
        st, out = self.save({"idle_minutes": "7", "require_invite": True})
        self.assertEqual(st, 200, out)
        self.assertEqual(control.CFG["idle_minutes"], 7)
        self.assertTrue(control.CFG["require_invite"])
        self.assertTrue(self.field(out, "idle_minutes")["saved"])
        self.assertEqual(self.call("GET", "/c/api/me", cookie=self.admin)[1]["idle_minutes"], 7)
        # back to the environment's value
        st, out = self.save(reset=["idle_minutes"])
        self.assertEqual(st, 200, out)
        self.assertEqual(control.CFG["idle_minutes"], default)
        self.assertFalse(self.field(out, "idle_minutes")["saved"])
        actions = [r["action"] for r in self.db.q("SELECT action FROM audit")]
        self.assertIn("settings.change.failed", actions)
        self.assertEqual(actions.count("settings.change"), 2)

    def test_invalid_values_are_refused_and_nothing_applies(self):
        before = dict(control.CFG)
        for changes, field in (
                ({"idle_minutes": "abc"}, "idle_minutes"),
                ({"idle_minutes": -1}, "idle_minutes"),
                ({"idle_minutes": True}, "idle_minutes"),
                ({"cpus": "nan"}, "cpus"),
                ({"pids_limit": 10}, "pids_limit"),
                ({"disk_quota_mb": 100}, "disk_quota_mb"),
                ({"mem_limit": "100m"}, "mem_limit"),
                ({"mem_limit": "lots"}, "mem_limit"),
                ({"webcam_device": "/dev/sda"}, "webcam_device"),
                ({"r2_endpoint": "ftp://example.com"}, "r2_endpoint"),
                ({"r2_endpoint": "https://example.com/path"}, "r2_endpoint"),
                ({"r2_bucket": "UPPER"}, "r2_bucket"),
                ({"backup_passphrase": "short"}, "backup_passphrase"),
                ({"backup_passphrase": "line\nbreak-passphrase"}, "backup_passphrase"),
                ({"require_invite": "yes"}, "require_invite"),
                # a valid change next to an invalid one must not apply either
                ({"session_hours": 2, "stop_idle_minutes": "x"}, "stop_idle_minutes")):
            st, out = self.save(changes)
            self.assertEqual((st, out.get("field")), (400, field), (changes, out))
        self.assertEqual(self.save({"nope": 1})[0], 400)
        self.assertEqual(self.save({"idle_minutes": 5}, reset=["idle_minutes"])[0], 400)
        self.assertEqual(self.save()[0], 400)
        self.assertEqual(control.CFG, before)
        self.assertEqual(self.db.q("SELECT * FROM settings"), [])

    def test_secrets_never_leave_the_server(self):
        st, out = self.save({"r2_secret_key": "very-secret-value-1",
                             "backup_passphrase": "passphrase-number-1"})
        self.assertEqual(st, 200, out)
        st, out, _ = self.call("GET", "/c/api/settings", cookie=self.admin)
        text = json.dumps(out)
        self.assertNotIn("very-secret-value-1", text)
        self.assertNotIn("passphrase-number-1", text)
        self.assertTrue(self.field(out, "r2_secret_key")["is_set"])
        self.assertIsNone(self.field(out, "r2_secret_key")["value"])
        targets = " ".join(r["target"] for r in self.db.q("SELECT target FROM audit"))
        self.assertIn("r2_secret_key=(secret)", targets)
        self.assertNotIn("very-secret-value-1", targets)

    def test_saved_values_survive_a_restart(self):
        self.save({"stop_idle_minutes": 90, "mem_limit": "2G", "r2_endpoint": "https://r2.example.com/"})
        self.db.run("INSERT INTO settings(key,value,updated_at) VALUES ('pids_limit','\"bad\"',0)")
        for key in ("stop_idle_minutes", "mem_limit", "r2_endpoint", "pids_limit"):
            control.CFG[key] = control.ENV_DEFAULTS[key]
        control.load_settings()
        self.assertEqual(control.CFG["stop_idle_minutes"], 90)
        self.assertEqual(control.CFG["mem_limit"], "2g")
        self.assertEqual(control.CFG["r2_endpoint"], "https://r2.example.com")
        self.assertEqual(control.CFG["pids_limit"], control.ENV_DEFAULTS["pids_limit"])  # bad row ignored

    def test_limits_reach_new_desktops(self):
        self.assertEqual(self.save({"mem_limit": "2g", "cpus": 1.5, "pids_limit": 512})[0], 200)
        u = self.add_user("nora1")
        control.ensure_desktop(u)
        host = self.dock.containers["yourdaas-u-nora1"]["host"]
        self.assertEqual(host["Memory"], 2 * 1024 ** 3)
        self.assertEqual(host["NanoCpus"], 1_500_000_000)
        self.assertEqual(host["PidsLimit"], 512)

    def test_cpus_must_fit_the_host(self):
        # Docker refuses NanoCpus under 0.01 CPU or above the host's count,
        # after control has already removed the outdated container.
        n = os.cpu_count()
        for bad in (0.005, n + 1):
            st, out = self.save({"cpus": bad})
            self.assertEqual((st, out.get("field")), (400, "cpus"), (bad, out))
        self.assertEqual(self.save({"cpus": n})[0], 200)
        self.assertEqual(self.save({"cpus": 0})[0], 200)  # no cap

    def test_moving_r2_unmarks_the_snapshots_stored_there(self):
        s3 = _FakeS3()
        self.addCleanup(s3.stop)
        s3.configure()
        u = self.add_user("bea1")
        sid = self.db.run("INSERT INTO snapshots(owner_id,name,size,created_at,r2) VALUES (?,?,?,?,1)",
                          (u["id"], "snap-20260101-000000-abcdef", 3, 100))

        def in_r2():
            return self.db.q("SELECT r2 FROM snapshots WHERE id=?", (sid,), one=True)["r2"]
        self.assertEqual(self.save({"r2_bucket": "bkt", "idle_minutes": 5})[0], 200)  # same bucket
        self.assertEqual(in_r2(), 1)
        for changes in ({"r2_bucket": "other-bucket"}, {"r2_endpoint": "https://r2.example.com"}):
            self.db.run("UPDATE snapshots SET r2=1")
            self.assertEqual(self.save(changes)[0], 200, changes)
            self.assertEqual(in_r2(), 0, changes)

    def test_backup_settings_refresh_the_database_copy(self):
        # The copy in R2 must be readable with the passphrase the screen
        # last saved, and exist in the bucket it last saved.
        self.addCleanup(control._db_backup_due.clear)
        control._db_backup_due.clear()
        self.assertEqual(self.save({"idle_minutes": 5})[0], 200)
        self.assertFalse(control._db_backup_due.is_set())
        for changes, reset in (({"backup_passphrase": "fresh-passphrase-1"}, None),
                               ({"r2_bucket": "other-bucket"}, None),
                               ({"db_backup_hours": 2}, None),
                               (None, ["backup_passphrase"])):
            control._db_backup_due.clear()
            self.assertEqual(self.save(changes, reset)[0], 200, (changes, reset))
            self.assertTrue(control._db_backup_due.is_set(), (changes, reset))

    def test_idle_zero_still_snapshots_a_desktop_left_running(self):
        """IDLE_MINUTES=0 never suspends: after the last input the desktop
        keeps changing (downloads, syncs) until STOP_IDLE_MINUTES stops it."""
        control.CFG.update(idle_minutes=0, stop_idle_minutes=240, auto_snapshot_hours=24)
        left = self.db.now() - 2 * 24 * 3600  # last input, two days ago
        users = {}
        for name, snapped_at in (("ida1", left + 600),          # before the stop: due
                                 ("ivo1", left + 5 * 3600)):    # after the stop: nothing changed
            u = self.add_user(name)
            control.ensure_desktop(u)
            self.db.run("UPDATE users SET last_beat=? WHERE id=?", (left, u["id"]))
            self.db.run("INSERT INTO snapshots(owner_id,name,size,created_at,kind)"
                        " VALUES (?,?,?,?,'auto')",
                        (u["id"], f"snap-20260101-000000-{u['id']:06d}", 3, snapped_at))
            users[name] = u["id"]
        control.helper_run_volumes = lambda volume, cmd, env=None: "3"
        control.sweep_auto_snapshots()
        counts = {name: self.db.q("SELECT COUNT(*) AS n FROM snapshots WHERE owner_id=?",
                                  (uid,), one=True)["n"] for name, uid in users.items()}
        self.assertEqual(counts, {"ida1": 2, "ivo1": 1})

    def test_idle_zero_never_suspends(self):
        control.CFG["idle_minutes"] = 0
        u = self.add_user("otto1", container="yourdaas-u-otto1", state="running", last_beat=1)
        control.ensure_desktop(u)
        self.db.run("UPDATE users SET last_beat=1 WHERE id=?", (u["id"],))
        control.sweep_idle()
        self.assertEqual(self.dock.containers["yourdaas-u-otto1"]["state"], "running")

    def test_passphrase_rotation_keeps_old_snapshots_restorable(self):
        self.assertEqual(self.save({"backup_passphrase": "first-passphrase-1"})[0], 200)
        self.assertEqual(self.save({"backup_passphrase": "second-passphrase-2"})[0], 200)
        self.assertEqual(self.save({"backup_passphrase": "third-passphrase-3"})[0], 200)
        self.assertEqual(control.old_passphrases(), ["second-passphrase-2", "first-passphrase-1"])
        env = control.restore_env()
        self.assertIn("SNAP_PASS=third-passphrase-3", env)
        self.assertIn("SNAP_PASS_1=second-passphrase-2", env)
        self.assertIn("SNAP_PASS_2=first-passphrase-1", env)
        # going back to an earlier one takes it off the list
        self.assertEqual(self.save({"backup_passphrase": "first-passphrase-1"})[0], 200)
        self.assertEqual(control.old_passphrases(), ["third-passphrase-3", "second-passphrase-2"])

    @unittest.skipUnless(shutil.which("openssl") and shutil.which("tar"), "needs openssl and tar")
    def test_restore_script_tries_every_passphrase(self):
        """The real restore shell: a snapshot encrypted with an earlier
        passphrase restores; with none of the right ones, home is untouched."""
        root = tempfile.mkdtemp(prefix="yd-restore-")
        self.addCleanup(shutil.rmtree, root, True)
        src_dir, data = os.path.join(root, "src"), os.path.join(root, "data")
        os.makedirs(src_dir)
        os.makedirs(data)
        os.makedirs(os.path.join(root, "backup", "7"))
        with open(os.path.join(src_dir, "file.txt"), "w") as fh:
            fh.write("from the snapshot")
        with open(os.path.join(data, "current.txt"), "w") as fh:
            fh.write("current home")
        name = "snap-20260101-120000-abc123"
        plain = os.path.join(root, "plain.tgz")
        subprocess.run(["tar", "czf", plain, "-C", src_dir, "."], check=True)
        subprocess.run(["openssl", "enc", "-aes-256-cbc", "-salt", "-pbkdf2", "-pass", "pass:old-passphrase-1",
                        "-in", plain, "-out", os.path.join(root, "backup", "7", name + ".tgz.enc")],
                       check=True)
        cmd = (control.restore_command(7, name).replace("/backup/", root + "/backup/")
               .replace("/data", data).replace("/tmp/snap.tgz", os.path.join(root, "snap.tgz")))

        def run(*passes):
            env = {"PATH": os.environ["PATH"]}
            env.update({("SNAP_PASS" if i == 0 else f"SNAP_PASS_{i}"): p for i, p in enumerate(passes)})
            return subprocess.run(["sh", "-c", cmd], env=env, capture_output=True, text=True)

        res = run("wrong-passphrase-0", "another-wrong-1")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("passphrase", res.stderr)
        self.assertEqual(os.listdir(data), ["current.txt"])  # nothing wiped
        res = run("new-passphrase-2", "wrong-passphrase-0", "old-passphrase-1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(sorted(os.listdir(data)), ["file.txt"])

    def test_r2_test_button(self):
        st, out, _ = self.call("POST", "/c/api/settings/r2-test", {}, self.admin)
        self.assertEqual(st, 409, out)
        s3 = _FakeS3()
        self.addCleanup(s3.stop)
        s3.configure()
        st, out, _ = self.call("POST", "/c/api/settings/r2-test", {}, self.admin)
        self.assertEqual(st, 200, out)
        self.assertEqual(s3.objects, {})  # the probe object was deleted
        control.CFG["r2_secret_key"] = ""
        self.assertEqual(self.call("POST", "/c/api/settings/r2-test", {}, self.admin)[0], 409)
        control.CFG["r2_secret_key"] = "x"
        s3.stop()
        st, out, _ = self.call("POST", "/c/api/settings/r2-test", {}, self.admin)
        self.assertEqual(st, 502, out)
        st, out, _ = self.call("POST", "/c/api/settings/backup-now", {}, self.admin)
        self.assertEqual(st, 409, out)  # no passphrase


class _FakeS3:
    """S3-compatible object store over HTTP (PUT/GET/DELETE by path)."""

    def __init__(self):
        store = self.objects = {}
        self.auth = []
        self.bucket = "bkt"  # any other bucket does not exist
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_PUT(self):
                outer.auth.append(self.headers.get("Authorization", ""))
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if not self.path.startswith(f"/{outer.bucket}/"):
                    self.send_response(404)  # NoSuchBucket
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                store[self.path] = body
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                outer.auth.append(self.headers.get("Authorization", ""))
                body = store.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                cut = self.path.endswith(".short")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body) + (10 if cut else 0)))
                self.end_headers()
                self.wfile.write(body)
                if cut:
                    self.close_connection = True

            def do_DELETE(self):
                store.pop(self.path, None)
                self.send_response(204)
                self.end_headers()

        self.srv, self.port = _serve(H)

    def configure(self):
        control.CFG.update(r2_endpoint=f"http://127.0.0.1:{self.port}", r2_bucket="bkt",
                           r2_access_key="AKID", r2_secret_key="secret")

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


class R2Tests(_ControlFixture):
    def setUp(self):
        super().setUp()
        self.s3 = _FakeS3()
        self.s3.configure()

    def tearDown(self):
        self.s3.stop()
        super().tearDown()

    def test_put_get_delete_roundtrip(self):
        src = os.path.join(control.CFG["snap_dir"], "blob")
        with open(src, "wb") as fh:
            fh.write(b"payload" * 1000)
        control._s3_put(src, "a/b c.bin")
        self.assertIn("/bkt/a/b%20c.bin", self.s3.objects)
        self.assertRegex(self.s3.auth[-1], r"^AWS4-HMAC-SHA256 Credential=AKID/\d{8}/auto/s3/aws4_request, "
                                           r"SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature=[0-9a-f]{64}$")
        out = os.path.join(control.CFG["snap_dir"], "x", "copy")
        control._s3_get("a/b c.bin", out)
        with open(out, "rb") as fh:
            self.assertEqual(fh.read(), b"payload" * 1000)
        control._s3_delete("a/b c.bin")
        with self.assertRaises(FileNotFoundError):
            control._s3_get("a/b c.bin", out + "2")

    def test_upload_to_a_missing_bucket_fails(self):
        # R2 answers 404 NoSuchBucket: a backup that never landed must not
        # count as done (snapshot flagged r2=1, "Back up now" succeeding).
        control.CFG["r2_bucket"] = "no-such-bucket"
        src = os.path.join(control.CFG["snap_dir"], "blob")
        with open(src, "wb") as fh:
            fh.write(b"payload")
        with self.assertRaises(RuntimeError):
            control._s3_put(src, "a.bin")
        control.helper_run_volumes = self._openssl_helper
        control.CFG["backup_passphrase"] = "pp"
        with self.assertRaises(RuntimeError):
            control.backup_control_db()
        self.assertIs(control._last_db_backup["ok"], False)
        self.assertEqual(self.s3.objects, {})

    def test_cut_download_leaves_nothing(self):
        self.s3.objects["/bkt/obj.short"] = b"abc"
        out = os.path.join(control.CFG["snap_dir"], "obj")
        with self.assertRaises(Exception):
            control._s3_get("obj.short", out)
        self.assertEqual(os.listdir(control.CFG["snap_dir"]), [])

    def test_home_comes_back_from_r2_when_the_volume_is_gone(self):
        u = self.add_user("nora1")
        name = "snap-20260101-000000-abcdef"
        self.db.run("INSERT INTO snapshots(owner_id,name,size,created_at,r2) VALUES (?,?,?,?,1)",
                    (u["id"], name, 3, 100))
        self.s3.objects[f"/bkt/snapshots/{u['id']}/{name}.tgz.enc"] = b"enc"
        self.assertEqual(control.ensure_desktop(u), "running")
        self.assertTrue(os.path.exists(control._snap_path(u["id"], name, True)))
        (volume, cmd, _env), = self.helper_calls
        self.assertEqual(volume, "yourdaas-u-nora1-home")
        self.assertIn(f"/backup/{u['id']}/{name}", cmd)
        self.assertTrue(self.db.q("SELECT * FROM audit WHERE action='desktop.recover'"))
        # an existing home is never "recovered" over
        control.ensure_desktop(self.user(u["id"]))
        self.assertEqual(len(self.helper_calls), 1)

    def test_recovery_skips_snapshots_no_longer_in_r2(self):
        u = self.add_user("nick1")
        for name, ts in (("snap-20260102-000000-aaaaaa", 200), ("snap-20260101-000000-bbbbbb", 100)):
            self.db.run("INSERT INTO snapshots(owner_id,name,size,created_at,r2) VALUES (?,?,?,?,1)",
                        (u["id"], name, 3, ts))
        # only the older one is still in the bucket (the newest was rotated out)
        self.s3.objects[f"/bkt/snapshots/{u['id']}/snap-20260101-000000-bbbbbb.tgz"] = b"tgz"
        self.assertEqual(control.ensure_desktop(u), "running")
        (_volume, cmd, _env), = self.helper_calls
        self.assertIn("snap-20260101-000000-bbbbbb", cmd)

    def test_failed_recovery_leaves_no_empty_home(self):
        u = self.add_user("omar1")
        name = "snap-20260101-000000-abcdef"
        self.db.run("INSERT INTO snapshots(owner_id,name,size,created_at,r2) VALUES (?,?,?,?,1)",
                    (u["id"], name, 3, 100))
        self.s3.objects[f"/bkt/snapshots/{u['id']}/{name}.tgz"] = b"tgz"

        def broken_helper(*a, **k):
            raise RuntimeError("helper failed: corrupt archive")
        control.helper_run_volumes = broken_helper
        with self.assertRaises(RuntimeError):
            control.ensure_desktop(u)
        self.assertNotIn("yourdaas-u-omar1-home", self.dock.volumes)
        self.assertNotIn("yourdaas-u-omar1", self.dock.containers)

    def _openssl_helper(self, data_volume, cmd, env=None):
        # stands in for openssl: copy -in to -out (paths under /backup)
        self.helper_calls.append((data_volume, cmd, env))
        m = re.search(r"-in /backup/(\S+) -out /backup/(\S+)", cmd)
        base = control.CFG["snap_dir"]
        with open(os.path.join(base, m.group(1)), "rb") as src, \
                open(os.path.join(base, m.group(2)), "wb") as dst:
            dst.write(src.read())
        return ""

    def test_control_db_backup_and_recovery(self):
        control.helper_run_volumes = self._openssl_helper
        control.CFG["backup_passphrase"] = "pp"
        self.add_user("paul1")
        control.backup_control_db()
        keys = sorted(self.s3.objects)
        self.assertIn("/bkt/control/control.db.enc", keys)
        self.assertEqual(len(keys), 2)  # latest + weekday copy
        self.assertTrue(all(env == ["SNAP_PASS=pp"] for _v, _c, env in self.helper_calls))
        self.assertEqual(os.listdir(os.path.join(control.CFG["snap_dir"], "_control")), [])
        target = os.path.join(tempfile.mkdtemp(prefix="yd-new-host-"), "control.db")
        control.CFG["db"] = target
        self.assertEqual(control.cli_recover_db(), 0)
        con = sqlite3.connect(target)
        self.assertEqual(con.execute("SELECT username FROM users").fetchall(), [("paul1",)])
        con.close()
        self.assertEqual(control.cli_recover_db(), 1)  # never overwrites accounts silently


if __name__ == "__main__":
    unittest.main()
