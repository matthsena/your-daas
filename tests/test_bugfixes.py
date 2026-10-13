"""Focused regression tests for proxy/file-api hardening (stdlib only).

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

import http.client
import importlib.util
import os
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
os.environ.setdefault("HOME", tempfile.mkdtemp(prefix="yd-home-"))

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


if __name__ == "__main__":
    unittest.main()
