"""Focused regression tests for control/file-api hardening (stdlib only).

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

import http.client
import http.server
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, relpath))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sys.path.insert(0, os.path.join(ROOT, "control"))
# Isolated home for the file API: never walk or write the developer's real
# home directory (quota checks walk the whole tree).
os.environ["HOME"] = tempfile.mkdtemp(prefix="yd-home-")

control = _load("yd_control_server", "control/server.py")
fileapi = _load("yd_file_api", "computer/file-api.py")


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
        cls.srv, cls.port = _serve(fileapi.Handler)
        cls.home = os.path.realpath(os.environ["HOME"])

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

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

    def test_safe_path_jail(self):
        self.assertEqual(fileapi.safe_path("Desktop/a.txt"),
                         os.path.join(self.home, "Desktop", "a.txt"))
        with self.assertRaises(ValueError):
            fileapi.safe_path("/etc/passwd")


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


class _FakeDock:
    def create_volume(self, name):
        return {"Name": name}

    def inspect_container(self, name):
        return {"State": {"Running": True, "Status": "running"}}

    def create_container(self, *a, **k):
        return "fake-id"

    def start(self, ref):
        pass


class InviteFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import db as ctl_db
        cls.db = ctl_db
        fd, cls.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        ctl_db.init(cls.db_path)
        cls._real_dock = control.dock
        control.dock = _FakeDock()
        cls.srv, cls.port = _serve(control.Handler)
        control._rate_hits.clear()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        control.dock = cls._real_dock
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
        cls.srv, cls.port = _serve(fileapi.Handler)
        cls.home = os.path.realpath(os.environ["HOME"])

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        os.environ.pop("YD_HOME_QUOTA_BYTES", None)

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
        fileapi._usage_cache.update(at=0.0, bytes=0)
        os.environ["YD_HOME_QUOTA_BYTES"] = "10"
        try:
            st, out = _req(self.port, "POST", "/api/upload?path=Desktop/quota.txt",
                           body=b"x" * 64)
            self.assertEqual(st, 413, out)
            self.assertIn(b"quota", out)
        finally:
            os.environ.pop("YD_HOME_QUOTA_BYTES", None)
            fileapi._usage_cache.update(at=0.0, bytes=0)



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
        cls.srv, cls.port = _serve(fileapi.Handler)
        cls.home = os.path.realpath(os.environ["HOME"])

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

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


if __name__ == "__main__":
    unittest.main()
