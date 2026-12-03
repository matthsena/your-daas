//! Audio (port 7072) and webcam (port 7073) WebSocket bridges.
//!
//! WS /out : default speaker monitor as Opus/WebM chunks (voice-grade,
//!           24kHz mono), played with MediaSource in the browser.
//! WS /mic : raw PCM16 mono 16kHz frames played into the virtual mic sink.
//! WS /cam : a MediaRecorder WebM stream fed through ffmpeg into the
//!           v4l2loopback device. Closes 4404 when the host gave no
//!           device, 4403 when it is not writable, instead of pretending.

use std::ffi::CString;
use std::os::unix::ffi::OsStrExt;
use std::path::Path;
use std::process::Stdio;
use std::sync::Arc;
use std::time::Duration;

use axum::Router;
use axum::body::Bytes;
use axum::extract::ws::{CloseFrame, Message, WebSocket, WebSocketUpgrade};
use axum::extract::{FromRequestParts, Request, State};
use axum::http::{StatusCode, header};
use axum::middleware;
use axum::response::{IntoResponse, Response};
use axum::routing::any;
use futures_util::SinkExt;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::process::Command;

use crate::util::{self, KeepAlive};
use crate::{Config, guard};

const PING_EVERY: Duration = Duration::from_secs(20);

pub fn audio_router(cfg: Arc<Config>) -> Router {
    Router::new()
        .route("/out", any(out_handler))
        .route("/mic", any(mic_handler))
        .fallback(unknown_path)
        .layer(middleware::from_fn_with_state(cfg.clone(), guard::text_403))
        .with_state(cfg)
}

pub fn video_router(cfg: Arc<Config>) -> Router {
    Router::new()
        .route("/cam", any(cam_handler))
        .fallback(unknown_path)
        .layer(middleware::from_fn_with_state(cfg.clone(), guard::text_403))
        .with_state(cfg)
}

pub fn is_upgrade(req: &Request) -> bool {
    req.headers()
        .get(header::UPGRADE)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.eq_ignore_ascii_case("websocket"))
}

/// Unknown path: a WebSocket is accepted then closed with 4404 (what the
/// browser code checks); plain HTTP gets a 404.
async fn unknown_path(req: Request) -> Response {
    if !is_upgrade(&req) {
        return (StatusCode::NOT_FOUND, "unknown path\n").into_response();
    }
    let (mut parts, _) = req.into_parts();
    match WebSocketUpgrade::from_request_parts(&mut parts, &()).await {
        Ok(ws) => ws.on_upgrade(|socket| finish(socket, 4404, "unknown path")),
        Err(rejection) => rejection.into_response(),
    }
}

/// Close with `code`, give the peer a moment to answer, then drop. Also
/// completes the handshake when the peer closed first.
pub async fn finish(mut socket: WebSocket, code: u16, reason: &'static str) {
    let frame = CloseFrame {
        code,
        reason: reason.into(),
    };
    let _ = socket.send(Message::Close(Some(frame))).await;
    let _ = tokio::time::timeout(Duration::from_secs(2), async {
        while let Some(Ok(_)) = socket.recv().await {}
    })
    .await;
    let _ = SinkExt::close(&mut socket).await;
}

async fn out_handler(State(cfg): State<Arc<Config>>, ws: WebSocketUpgrade) -> Response {
    ws.max_message_size(1 << 20)
        .max_frame_size(1 << 20)
        .on_upgrade(move |socket| out_session(socket, cfg))
}

async fn mic_handler(State(cfg): State<Arc<Config>>, ws: WebSocketUpgrade) -> Response {
    ws.max_message_size(1 << 20)
        .max_frame_size(1 << 20)
        .on_upgrade(move |socket| {
            let mut cmd = Command::new("pacat");
            cmd.args(["--playback", "-d", &cfg.mic_sink]).args([
                "--format=s16le",
                "--rate=16000",
                "--channels=1",
                "--latency-msec=30",
            ]);
            pipe_session(socket, cmd, "mic")
        })
}

async fn cam_handler(State(cfg): State<Arc<Config>>, ws: WebSocketUpgrade) -> Response {
    ws.max_message_size(1 << 24)
        .max_frame_size(1 << 24)
        .on_upgrade(move |socket| async move {
            let device = cfg.video_device.as_path();
            if !device.exists() {
                return finish(socket, 4404, "no virtual camera device").await;
            }
            if !writable(device) {
                // Mapped in but not writable by this user (host group/mode).
                return finish(socket, 4403, "virtual camera not writable").await;
            }
            let mut cmd = Command::new("ffmpeg");
            cmd.args([
                "-hide_banner",
                "-loglevel",
                "warning",
                "-f",
                "webm",
                "-i",
                "pipe:0",
            ])
            .args(["-vf", "scale=1280:720,format=yuyv422", "-f", "v4l2"])
            .arg(device);
            pipe_session(socket, cmd, "cam").await
        })
}

fn writable(path: &Path) -> bool {
    let Ok(c) = CString::new(path.as_os_str().as_bytes()) else {
        return false;
    };
    // SAFETY: access(2) on a valid NUL-terminated path.
    unsafe { libc::access(c.as_ptr(), libc::W_OK) == 0 }
}

/// Speaker monitor -> browser. Voice-grade 24kHz mono, tuned for latency
/// over efficiency: 10ms Opus frames, ~20ms WebM clusters.
async fn out_session(mut socket: WebSocket, cfg: Arc<Config>) {
    let mut cmd = Command::new("ffmpeg");
    cmd.args([
        "-hide_banner",
        "-loglevel",
        "warning",
        "-f",
        "pulse",
        "-i",
        &cfg.out_source,
    ])
    .args(["-ac", "1", "-ar", "24000", "-c:a", "libopus", "-b:a", "48k"])
    .args([
        "-application",
        "voip",
        "-frame_duration",
        "10",
        "-f",
        "webm",
    ])
    .args([
        "-cluster_size_limit",
        "512",
        "-cluster_time_limit",
        "20",
        "-flush_packets",
        "1",
    ])
    .arg("pipe:1")
    .stdin(Stdio::null())
    .stdout(Stdio::piped())
    .stderr(Stdio::null())
    .kill_on_drop(true);
    let mut child = match cmd.spawn() {
        Ok(child) => child,
        Err(e) => {
            eprintln!("yourdaas-agent: audio out: ffmpeg: {e}");
            return finish(socket, 1011, "audio capture unavailable").await;
        }
    };
    let Some(mut stdout) = child.stdout.take() else {
        util::kill(&mut child).await;
        return finish(socket, 1011, "audio capture unavailable").await;
    };
    let mut buf = vec![0u8; 4096];
    let mut alive = KeepAlive::new(PING_EVERY);
    loop {
        tokio::select! {
            read = stdout.read(&mut buf) => match read {
                Ok(0) | Err(_) => break,
                Ok(n) => {
                    if socket.send(Message::Binary(Bytes::copy_from_slice(&buf[..n]))).await.is_err() {
                        break;
                    }
                }
            },
            msg = socket.recv() => match msg {
                Some(Ok(Message::Close(_))) | Some(Err(_)) | None => break,
                Some(Ok(_)) => alive.seen(),
            },
            _ = alive.interval.tick() => {
                if alive.dead() || socket.send(Message::Ping(Bytes::new())).await.is_err() {
                    break;
                }
            }
        }
    }
    util::kill(&mut child).await;
    finish(socket, 1000, "").await;
}

/// Browser -> a child's stdin (pacat for the mic, ffmpeg for the camera).
async fn pipe_session(mut socket: WebSocket, mut cmd: Command, label: &'static str) {
    cmd.stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .kill_on_drop(true);
    let mut child = match cmd.spawn() {
        Ok(child) => child,
        Err(e) => {
            eprintln!("yourdaas-agent: {label}: {e}");
            return finish(socket, 1011, "bridge unavailable").await;
        }
    };
    let mut stdin = child.stdin.take();
    let mut alive = KeepAlive::new(PING_EVERY);
    loop {
        tokio::select! {
            msg = socket.recv() => match msg {
                Some(Ok(Message::Binary(data))) => {
                    alive.seen();
                    let Some(pipe) = stdin.as_mut() else { break };
                    if pipe.write_all(&data).await.is_err() {
                        break; // child gone (broken pipe)
                    }
                }
                Some(Ok(Message::Close(_))) | Some(Err(_)) | None => break,
                Some(Ok(_)) => alive.seen(),
            },
            _ = alive.interval.tick() => {
                if alive.dead() || socket.send(Message::Ping(Bytes::new())).await.is_err() {
                    break;
                }
            }
            // The child exited on its own (rejected the stream): stop.
            _ = child.wait() => break,
        }
    }
    drop(stdin); // EOF lets pacat/ffmpeg flush before the signal
    util::terminate(&mut child, Duration::from_secs(5)).await;
    finish(socket, 1000, "").await;
}
