#!/usr/bin/env python3
"""Webcam bridge: browser camera -> Linux virtual camera. Localhost only.

WS /cam : accepts a MediaRecorder WebM stream from the browser and feeds
          it through ffmpeg into a v4l2loopback device (/dev/video0), so
          Linux apps see a normal webcam. Requires the host to provide
          the loopback device (see docs/WEBCAM.md); without it the socket
          closes with 4404 (4403 when present but not writable) instead
          of pretending to work.
"""
import asyncio
import http
import logging
import os
import sys

import websockets

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from yd_guard import request_allowed  # noqa: E402

PORT = int(os.environ.get("VIDEO_PORT", "7073"))
DEVICE = os.environ.get("YD_VIDEO_DEVICE", "/dev/video0")

log = logging.getLogger("video-ws")


async def handle_cam(ws):
    if not os.path.exists(DEVICE):
        await ws.close(code=4404, reason="no virtual camera device")
        return
    if not os.access(DEVICE, os.W_OK):
        # Device mapped in but not writable by this user (host group/mode).
        await ws.close(code=4403, reason="virtual camera not writable")
        return
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-f", "webm", "-i", "pipe:0",
        "-vf", "scale=1280:720,format=yuyv422",
        "-f", "v4l2", DEVICE,
        stdin=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async for msg in ws:
            if isinstance(msg, bytes) and proc.stdin is not None:
                try:
                    proc.stdin.write(msg)
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    break
    except websockets.ConnectionClosed:
        pass
    finally:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except BrokenPipeError:
            pass
        await stop_process(proc)


async def guard(path, request_headers):
    """Refuse handshakes from foreign pages / rebound hostnames (no auth
    here: see yd_guard)."""
    if not request_allowed(request_headers):
        return http.HTTPStatus.FORBIDDEN, [], b"forbidden origin\n"
    return None


async def stop_process(proc, kill=False):
    # The child may already be gone (ffmpeg/pacat failed or ended):
    # signalling it then raises ProcessLookupError.
    try:
        proc.kill() if kill else proc.terminate()
    except ProcessLookupError:
        pass
    await proc.wait()


async def router(ws):
    if ws.path == "/cam":
        await handle_cam(ws)
    else:
        await ws.close(code=4404, reason="unknown path")


async def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    async with websockets.serve(router, "0.0.0.0", PORT, max_size=1 << 24,
                                process_request=guard):
        log.info("video-ws on :%d (device=%s, present=%s)",
                 PORT, DEVICE, os.path.exists(DEVICE))
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
