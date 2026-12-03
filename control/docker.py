"""Minimal Docker Engine API client over the unix socket (stdlib only)."""

import http.client
import json
import socket
import urllib.parse


def _q(ref) -> str:
    """Path-segment-safe container/volume reference."""
    return urllib.parse.quote(str(ref), safe="")


class _UDS(http.client.HTTPConnection):
    def __init__(self, sock_path: str):
        super().__init__("localhost")
        self._sock_path = sock_path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(30)
        self.sock.connect(self._sock_path)


class Docker:
    def __init__(self, sock_path: str = "/var/run/docker.sock"):
        self.sock_path = sock_path

    def _req(self, method, path, body=None, raw: bytes | None = None):
        c = _UDS(self.sock_path)
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if raw is not None:
            data = raw
        try:
            c.request(method, path, body=data, headers=headers)
            res = c.getresponse()
            payload = res.read()
        finally:
            c.close()
        if res.status >= 400:
            raise RuntimeError(f"docker {method} {path}: {res.status} {payload[:200]!r}")
        ctype = res.getheader("Content-Type", "")
        if payload and "json" in ctype:
            return json.loads(payload)
        return payload

    # ---- containers ----
    def inspect_container(self, name):
        try:
            return self._req("GET", f"/containers/{_q(name)}/json")
        except RuntimeError as e:
            if " 404 " in str(e):
                return None
            raise

    def create_container(self, name, image, binds, network, labels, env=None, host_extra=None, devices=None):
        host_config = {"Binds": binds, "RestartPolicy": {"Name": "unless-stopped"},
                       "NetworkMode": network}
        if devices:
            host_config["Devices"] = devices
        if host_extra:
            host_config.update(host_extra)
        body = {
            "Image": image,
            "Env": env or [],
            "Labels": labels or {},
            "HostConfig": host_config,
            "NetworkingConfig": {"EndpointsConfig": {network: {}}},
        }
        out = self._req("POST", f"/containers/create?name={_q(name)}", body)
        return out["Id"]

    def start(self, ref):
        self._req("POST", f"/containers/{_q(ref)}/start")

    def stop(self, ref, timeout=10):
        self._req("POST", f"/containers/{_q(ref)}/stop?t={int(timeout)}")

    def pause(self, ref):
        self._req("POST", f"/containers/{_q(ref)}/pause")

    def unpause(self, ref):
        self._req("POST", f"/containers/{_q(ref)}/unpause")

    def remove_container(self, ref, force=False):
        q = "?force=1" if force else ""
        self._req("DELETE", f"/containers/{_q(ref)}{q}")

    def list_containers(self, label):
        """All containers (running or not) carrying `label` (key=value)."""
        filters = urllib.parse.quote(json.dumps({"label": [label]}))
        return self._req("GET", f"/containers/json?all=1&filters={filters}") or []

    def wait(self, ref, timeout=300):
        c = _UDS(self.sock_path)
        try:
            c.connect()
            c.sock.settimeout(timeout + 10)
            c.request("POST", f"/containers/{_q(ref)}/wait")
            res = c.getresponse()
            payload = res.read()
        finally:
            c.close()
        return json.loads(payload) if payload else {}

    def logs(self, ref, tail=20):
        """Demuxed stdout+stderr tail (Docker multiplexes non-tty streams)."""
        raw = self._req_bytes("GET", f"/containers/{_q(ref)}/logs?stdout=1&stderr=1&tail={int(tail)}")
        out, i = [], 0
        while i + 8 <= len(raw):
            ln = int.from_bytes(raw[i + 4 : i + 8], "big")
            out.append(raw[i + 8 : i + 8 + ln])
            i += 8 + ln
            if len(out) > 200:
                break
        return b"".join(out).decode(errors="replace")

    def _req_bytes(self, method, path):
        c = _UDS(self.sock_path)
        try:
            c.request(method, path)
            res = c.getresponse()
            payload = res.read()
        finally:
            c.close()
        return payload

    def stats(self, ref):
        """Non-streaming stats for bandwidth metering. one-shot skips the
        ~1s CPU-delta sampling the sweeper does not need (one call per
        running desktop per sweep adds up)."""
        return self._req("GET", f"/containers/{_q(ref)}/stats?stream=false&one-shot=true")

    # ---- images ----
    def inspect_image(self, name):
        try:
            return self._req("GET", f"/images/{_q(name)}/json")
        except RuntimeError as e:
            if " 404 " in str(e):
                return None
            raise

    # ---- volumes ----
    def create_volume(self, name, driver_opts=None):
        body = {"Name": name}
        if driver_opts:
            body["DriverOpts"] = driver_opts
        try:
            return self._req("POST", "/volumes/create", body)
        except RuntimeError as e:
            if " 409 " in str(e) or "already exists" in str(e):
                return {"Name": name}
            raise

    def inspect_volume(self, name):
        try:
            return self._req("GET", f"/volumes/{_q(name)}")
        except RuntimeError as e:
            if " 404 " in str(e):
                return None
            raise

    def remove_volume(self, name):
        self._req("DELETE", f"/volumes/{_q(name)}")

    def volume_sizes(self) -> dict:
        """{volume name: bytes used} from the daemon's disk-usage report
        (-1 when it could not size one). Walks every volume: call rarely."""
        out = self._req("GET", "/system/df?type=volume") or {}
        return {v.get("Name"): int((v.get("UsageData") or {}).get("Size", -1))
                for v in (out.get("Volumes") or [])}

    # ---- networks ----
    def inspect_network(self, name):
        try:
            return self._req("GET", f"/networks/{_q(name)}")
        except RuntimeError as e:
            if " 404 " in str(e):
                return None
            raise

    def create_network(self, name, subnet, labels=None):
        return self._req("POST", "/networks/create", {
            "Name": name,
            "Driver": "bridge",
            "Labels": labels or {},
            "IPAM": {"Config": [{"Subnet": subnet}]},
        })

    def remove_network(self, name):
        self._req("DELETE", f"/networks/{_q(name)}")

    def connect_network(self, network, container):
        self._req("POST", f"/networks/{_q(network)}/connect", {"Container": container})

    def disconnect_network(self, network, container):
        self._req("POST", f"/networks/{_q(network)}/disconnect",
                  {"Container": container, "Force": True})

    # ---- state helper ----
    @staticmethod
    def state_of(info) -> str:
        if not info:
            return "missing"
        st = (info.get("State") or {})
        if st.get("Paused"):
            return "paused"
        if st.get("Running"):
            return "running"
        return st.get("Status", "unknown")
