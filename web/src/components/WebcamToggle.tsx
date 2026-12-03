import { useEffect, useRef, useState } from "react";
import { videoUrl } from "../api";

interface Live {
  ws: WebSocket;
  stream: MediaStream;
  recorder: MediaRecorder;
}

const IDLE_NOTE = "Send this PC's camera to the Linux desktop";

// Close codes sent by the bridge (computer/agent/src/media.rs).
const CLOSE_NOTES: Record<number, string> = {
  4404: "No virtual camera on the desktop (host setup needed)",
  4403: "Virtual camera not accessible on the desktop (host setup needed)",
};

export function WebcamToggle() {
  const [on, setOn] = useState(false);
  const [note, setNote] = useState(IDLE_NOTE);
  const liveRef = useRef<Live | null>(null);

  const stop = () => {
    const live = liveRef.current;
    liveRef.current = null;
    if (live) {
      try { live.recorder.stop(); } catch { /* ignore */ }
      try { live.ws.close(); } catch { /* ignore */ }
      live.stream.getTracks().forEach((t) => t.stop());
    }
    setOn(false);
  };

  // Leaving the console (sign-out, unmount) must release the camera and
  // the socket, not keep streaming in the background.
  useEffect(() => () => stop(), []);

  const start = async () => {
    if (typeof MediaRecorder === "undefined" || !MediaRecorder.isTypeSupported("video/webm")) {
      setNote("This browser cannot record WebM video (try Chrome or Firefox)");
      return;
    }
    setNote("Requesting camera…");
    let stream: MediaStream | null = null;
    let ws: WebSocket | null = null;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        video: { width: { ideal: 1280 }, height: { ideal: 720 } },
        audio: false,
      });
      const sock = new WebSocket(videoUrl("cam"));
      ws = sock;
      let closeNote = "";
      const opened = await new Promise<boolean>((resolve) => {
        sock.onopen = () => resolve(true);
        sock.onerror = () => resolve(false);
        sock.onclose = (e) => {
          closeNote = CLOSE_NOTES[e.code] ?? "";
          resolve(false);
        };
      });
      if (!opened || sock.readyState !== WebSocket.OPEN) {
        throw new Error(closeNote || "Camera channel unreachable");
      }
      const recorder = new MediaRecorder(stream, { mimeType: "video/webm" });
      recorder.ondataavailable = (e) => {
        if (e.data.size && sock.readyState === WebSocket.OPEN) sock.send(e.data);
      };
      sock.onclose = (e) => {
        if (liveRef.current?.ws === sock) {
          stop();
          setNote(CLOSE_NOTES[e.code] ?? "Camera channel closed");
        }
      };
      recorder.start(250);
      liveRef.current = { ws: sock, stream, recorder };
      setOn(true);
      setNote("Camera live in the Linux desktop");
    } catch (e) {
      // Release whatever was acquired before the failure.
      stream?.getTracks().forEach((t) => t.stop());
      try { ws?.close(); } catch { /* ignore */ }
      const msg = e instanceof Error ? e.message : "";
      setNote(
        e instanceof DOMException || !msg
          ? "Camera unavailable — check permission"
          : msg,
      );
    }
  };

  return (
    <button
      type="button"
      onClick={() => (liveRef.current ? stop() : void start())}
      title={note}
      aria-pressed={on}
    >
      {on ? "Webcam on" : "Webcam off"}
    </button>
  );
}
