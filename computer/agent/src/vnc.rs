//! noVNC (port 6080): static files plus the WebSocket ↔ VNC TCP relay
//! (what websockify did, now behind the same Host/Origin guard as the
//! other services).

use std::ffi::OsStr;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use axum::Router;
use axum::body::{Body, Bytes};
use axum::extract::ws::{Message, WebSocket, WebSocketUpgrade};
use axum::extract::{FromRequestParts, Request, State};
use axum::http::{HeaderValue, Method, StatusCode, header};
use axum::middleware;
use axum::response::{IntoResponse, Response};
use bytes::BytesMut;
use percent_encoding::percent_decode_str;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;
use tokio_util::io::ReaderStream;

use crate::media::{finish, is_upgrade};
use crate::util::KeepAlive;
use crate::{Config, guard};

/// websockify ran with --heartbeat=30.
const PING_EVERY: Duration = Duration::from_secs(30);
const READ_CHUNK: usize = 64 * 1024;

pub fn router(cfg: Arc<Config>) -> Router {
    Router::new()
        .fallback(entry)
        .layer(middleware::from_fn_with_state(cfg.clone(), guard::text_403))
        .with_state(cfg)
}

/// Any path upgrades to the relay (noVNC uses /websockify); everything
/// else is a static file under the noVNC root.
async fn entry(State(cfg): State<Arc<Config>>, req: Request) -> Response {
    if !is_upgrade(&req) {
        return static_file(&cfg, req).await;
    }
    let (mut parts, _) = req.into_parts();
    match WebSocketUpgrade::from_request_parts(&mut parts, &()).await {
        Ok(ws) => ws
            .protocols(["binary"]) // older noVNC asks for it; 1.3 asks for none
            .max_message_size(16 << 20)
            .max_frame_size(16 << 20)
            .on_upgrade(move |socket| relay(socket, cfg)),
        Err(rejection) => rejection.into_response(),
    }
}

async fn relay(mut socket: WebSocket, cfg: Arc<Config>) {
    let connect =
        tokio::time::timeout(Duration::from_secs(5), TcpStream::connect(&cfg.vnc_target)).await;
    let tcp = match connect {
        Ok(Ok(tcp)) => tcp,
        _ => return finish(socket, 1011, "vnc server unavailable").await,
    };
    let _ = tcp.set_nodelay(true);
    let (mut from_vnc, mut to_vnc) = tcp.into_split();
    let mut buf = BytesMut::with_capacity(READ_CHUNK);
    let mut alive = KeepAlive::new(PING_EVERY);
    let (code, reason) = loop {
        if buf.capacity() < 8 * 1024 {
            buf.reserve(READ_CHUNK); // read_buf on a full buffer would look like EOF
        }
        tokio::select! {
            read = from_vnc.read_buf(&mut buf) => match read {
                Ok(0) | Err(_) => break (1000, "target closed"),
                Ok(_) => {
                    let chunk = buf.split().freeze();
                    if socket.send(Message::Binary(chunk)).await.is_err() {
                        break (1000, "");
                    }
                }
            },
            msg = socket.recv() => match msg {
                Some(Ok(Message::Binary(data))) => {
                    alive.seen();
                    if to_vnc.write_all(&data).await.is_err() {
                        break (1000, "target closed");
                    }
                }
                Some(Ok(Message::Close(_))) | Some(Err(_)) | None => break (1000, ""),
                Some(Ok(_)) => alive.seen(), // pong, ping; text has no meaning in RFB
            },
            _ = alive.interval.tick() => {
                if alive.dead() {
                    break (1001, "peer timeout");
                }
                if socket.send(Message::Ping(Bytes::new())).await.is_err() {
                    break (1000, "");
                }
            }
        }
    };
    drop(to_vnc);
    finish(socket, code, reason).await;
}

fn mime(path: &std::path::Path) -> &'static str {
    let ext = path
        .extension()
        .and_then(OsStr::to_str)
        .unwrap_or("")
        .to_ascii_lowercase();
    match ext.as_str() {
        "html" | "htm" => "text/html; charset=utf-8",
        // Module scripts are refused unless served with a JavaScript type.
        "js" | "mjs" => "text/javascript; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "json" => "application/json",
        "svg" => "image/svg+xml",
        "png" => "image/png",
        "ico" => "image/x-icon",
        "mp3" => "audio/mpeg",
        "oga" | "ogg" => "audio/ogg",
        "ttf" => "font/ttf",
        "woff" => "font/woff",
        "woff2" => "font/woff2",
        "wasm" => "application/wasm",
        "txt" | "md" => "text/plain; charset=utf-8",
        _ => "application/octet-stream",
    }
}

fn not_found() -> Response {
    (StatusCode::NOT_FOUND, "not found\n").into_response()
}

/// Resolves a request path inside the root, refusing anything that
/// escapes it (`..`, or a symlink pointing out).
fn resolve(root: &std::path::Path, url_path: &str) -> Option<(PathBuf, std::fs::Metadata)> {
    let decoded: Vec<u8> = percent_decode_str(url_path).collect();
    let mut rel = PathBuf::new();
    for seg in decoded.split(|b| *b == b'/') {
        match seg {
            b"" | b"." => continue,
            b".." => return None,
            s if s.contains(&0) => return None,
            s => rel.push(OsStr::from_bytes(s)),
        }
    }
    let root = std::fs::canonicalize(root).ok()?;
    let mut path = std::fs::canonicalize(root.join(&rel)).ok()?;
    let mut meta = std::fs::metadata(&path).ok()?;
    if meta.is_dir() {
        path = std::fs::canonicalize(path.join("index.html")).ok()?;
        meta = std::fs::metadata(&path).ok()?;
    }
    (path.starts_with(&root) && meta.is_file()).then_some((path, meta))
}

async fn static_file(cfg: &Config, req: Request) -> Response {
    let method = req.method().clone();
    if method != Method::GET && method != Method::HEAD {
        return (
            StatusCode::METHOD_NOT_ALLOWED,
            [(header::ALLOW, "GET, HEAD")],
            "",
        )
            .into_response();
    }
    let root = cfg.novnc_root.clone();
    let url_path = req.uri().path().to_string();
    let Ok(Some((path, meta))) =
        tokio::task::spawn_blocking(move || resolve(&root, &url_path)).await
    else {
        return not_found();
    };
    // Revalidate every time (cheap 304s), never serve a stale viewer
    // after an image update.
    let etag = format!(
        "\"{:x}.{:x}-{:x}\"",
        meta.mtime(),
        meta.mtime_nsec(),
        meta.len()
    );
    let fresh = req
        .headers()
        .get(header::IF_NONE_MATCH)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.split(',').any(|t| t.trim() == etag || t.trim() == "*"));
    let etag_value =
        HeaderValue::from_str(&etag).unwrap_or_else(|_| HeaderValue::from_static("\"0\""));
    if fresh {
        return (StatusCode::NOT_MODIFIED, [(header::ETAG, etag_value)]).into_response();
    }
    let body = if method == Method::HEAD {
        Body::empty()
    } else {
        match tokio::fs::File::open(&path).await {
            Ok(f) => Body::from_stream(ReaderStream::new(f)),
            Err(_) => return not_found(),
        }
    };
    Response::builder()
        .header(header::CONTENT_TYPE, mime(&path))
        .header(header::CONTENT_LENGTH, meta.len())
        .header(header::ETAG, etag_value)
        .header(header::CACHE_CONTROL, "no-cache")
        .header(header::X_CONTENT_TYPE_OPTIONS, "nosniff")
        .body(body)
        .unwrap_or_else(|_| not_found())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn static_paths_stay_in_root() {
        let dir = std::env::temp_dir().join(format!("yd-novnc-test-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("root/core")).unwrap();
        std::fs::write(dir.join("root/core/rfb.js"), "x").unwrap();
        std::fs::write(dir.join("root/index.html"), "i").unwrap();
        std::fs::write(dir.join("secret"), "s").unwrap();
        let _ = std::os::unix::fs::symlink(dir.join("secret"), dir.join("root/leak"));
        let root = dir.join("root");

        assert!(resolve(&root, "/core/rfb.js").is_some());
        assert!(resolve(&root, "/core/%72fb.js").is_some());
        assert!(resolve(&root, "/").unwrap().0.ends_with("index.html"));
        assert!(resolve(&root, "/../secret").is_none());
        assert!(resolve(&root, "/core/%2e%2e/%2e%2e/secret").is_none());
        assert!(resolve(&root, "/leak").is_none()); // symlink out of the root
        assert!(resolve(&root, "/missing.js").is_none());
        assert!(resolve(&root, "/a%00b").is_none());
        assert_eq!(
            mime(std::path::Path::new("x/rfb.JS")),
            "text/javascript; charset=utf-8"
        );

        std::fs::remove_dir_all(&dir).unwrap();
    }
}
