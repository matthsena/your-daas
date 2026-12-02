"""Request guard shared by the computer's services that have no auth of
their own (file API, audio and webcam bridges).

Binding to loopback does not stop the user's own browser from being used
against them: any web page can send requests to 127.0.0.1, and with a
permissive CORS header read the answers. So:

- Host must name this machine the way its real clients do: loopback (the
  published port, the Vite dev proxy), the compose service `computer`
  (nginx legacy routes) or a per-user container name (control plane).
  Any other name means DNS rebinding.
- Origin, when a browser sends one, must be a loopback page (the local
  dev stack). The control plane strips Origin after authenticating the
  request, so proxied traffic carries none.

Custom setups can extend both lists with comma-separated hostnames in
YD_ALLOWED_HOSTS / YD_ALLOWED_ORIGINS.
"""

import os
import re
from urllib.parse import urlparse

LOOPBACK = {"localhost", "127.0.0.1", "::1"}
SERVICE_HOST_RE = re.compile(r"^(computer|yourdaas-u-[a-z0-9][a-z0-9_-]*)$")


def _extra(var: str) -> set:
    return {h.strip().lower() for h in os.environ.get(var, "").split(",") if h.strip()}


def _hostname(host_header: str) -> str:
    host = host_header.strip().lower()
    if host.startswith("["):  # [::1]:7071
        return host[1:host.find("]")] if "]" in host else ""
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def host_allowed(host_header) -> bool:
    if not host_header:
        return True  # HTTP/1.0 tools; browsers always send Host
    name = _hostname(host_header)
    return (name in LOOPBACK or bool(SERVICE_HOST_RE.match(name))
            or name in _extra("YD_ALLOWED_HOSTS"))


def origin_allowed(origin) -> bool:
    if not origin:
        return True  # same-origin GET, curl, or the control-plane proxy
    try:
        name = (urlparse(origin.strip()).hostname or "").lower()
    except ValueError:
        return False
    return name in LOOPBACK or (bool(name) and name in _extra("YD_ALLOWED_ORIGINS"))


def request_allowed(headers) -> bool:
    """headers: anything with a case-insensitive .get() (http.server's
    message, websockets' Headers)."""
    return host_allowed(headers.get("Host")) and origin_allowed(headers.get("Origin"))
