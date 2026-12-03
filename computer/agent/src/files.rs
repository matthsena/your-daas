//! File API, clipboard and audio-device bridge (port 7071).
//!
//! GET  /api/health -> {"ok": true}
//! GET  /api/files?path=... -> {"path", "entries":[{"name","path","kind":"file"|"dir","size"}]}
//! GET  /api/file?path=... -> {"path", "content"} (text up to 512KB)
//! GET  /api/download?path=... -> raw file bytes, or a folder streamed as .tar.gz
//! GET  /api/manifest?path=... -> {"path", "entries":[{"path","size","mtime","sha256"}], "truncated"}
//! POST /api/mkdir {"path"} -> {"ok": true, "path"}
//! POST /api/upload?path=... (raw bytes, max 1GB, atomic) -> {"ok": true, "path"}
//! GET  /api/audio/devices -> {"sinks":[...], "sources":[...]}
//! POST /api/audio/volume {"kind":"sink"|"source","name","volume":0-100} -> {"ok": true}
//! POST /api/audio/default {"kind","name"} -> {"ok": true} (moves live streams)
//! GET  /api/clipboard -> {"kind":"image","hash"} | {"kind":"text","hash","text"} | {"kind":"none"}
//! GET  /api/clipboard/image -> PNG bytes of the X clipboard image
//! POST /api/clipboard/image (raw PNG, max 5MB) -> {"ok": true}
//! POST /api/clipboard/text {"text"} (max 1MB) -> {"ok": true}
//!
//! Every path is jailed inside HOME (`util::safe_path`).

use std::ffi::OsString;
use std::io::{self, Read, Write};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use axum::Router;
use axum::body::{Body, Bytes};
use axum::extract::{Request, State as Ax};
use axum::http::{HeaderMap, HeaderValue, Method, StatusCode, Uri, header};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use flate2::Compression;
use flate2::write::GzEncoder;
use futures_util::StreamExt;
use percent_encoding::{AsciiSet, NON_ALPHANUMERIC, utf8_percent_encode};
use serde_json::{Map, Value, json};
use sha1::Sha1;
use sha2::{Digest, Sha256};
use tokio::io::AsyncWriteExt;
use tokio::process::Command;
use tokio::sync::mpsc;
use tokio_util::io::ReaderStream;

use crate::Config;
use crate::util::{self, error, json_response, path_str, query, realpath, safe_path};

const MAX_TEXT_BYTES: u64 = 512 * 1024;
const MAX_UPLOAD_BYTES: u64 = 1024 * 1024 * 1024;
const MAX_CLIP_TEXT_BYTES: usize = 1024 * 1024;
const MAX_IMAGE_BYTES: usize = 5 * 1024 * 1024;
const MAX_SMALL_BODY: usize = MAX_IMAGE_BYTES + 1024;
const MAX_MANIFEST_ENTRIES: usize = 10_000;
const PNG_MAGIC: &[u8] = b"\x89PNG\r\n\x1a\n";
const USAGE_TTL: Duration = Duration::from_secs(15);
const CHUNK: usize = 64 * 1024;

/// What Python's `urllib.parse.quote` leaves alone (letters, digits, `_.-~/`).
const QUOTE: &AsciiSet = &NON_ALPHANUMERIC
    .remove(b'_')
    .remove(b'.')
    .remove(b'-')
    .remove(b'~')
    .remove(b'/');

const OK: StatusCode = StatusCode::OK;
const BAD: StatusCode = StatusCode::BAD_REQUEST;
const MISSING: StatusCode = StatusCode::NOT_FOUND;
const TOO_LARGE: StatusCode = StatusCode::PAYLOAD_TOO_LARGE;
const FAIL: StatusCode = StatusCode::INTERNAL_SERVER_ERROR;

#[derive(Clone)]
pub struct State(Arc<Inner>);

struct Inner {
    cfg: Arc<Config>,
    usage: Mutex<Usage>,
}

struct Usage {
    at: Option<Instant>,
    bytes: u64,
}

impl State {
    pub fn new(cfg: Arc<Config>) -> Self {
        State(Arc::new(Inner {
            cfg,
            usage: Mutex::new(Usage { at: None, bytes: 0 }),
        }))
    }

    fn cfg(&self) -> &Config {
        &self.0.cfg
    }

    /// Size of HOME, cached briefly (walks can be slow on big homes).
    fn home_usage(&self) -> u64 {
        if let Ok(u) = self.0.usage.lock()
            && u.at.is_some_and(|at| at.elapsed() < USAGE_TTL)
        {
            return u.bytes;
        }
        let total = tree_size(&realpath(&self.cfg().home));
        if let Ok(mut u) = self.0.usage.lock() {
            u.at = Some(Instant::now());
            u.bytes = total;
        }
        total
    }

    fn add_usage(&self, bytes: u64) {
        if let Ok(mut u) = self.0.usage.lock() {
            u.bytes += bytes; // count it before the next rescan
        }
    }

    async fn quota_exceeded(&self, incoming: u64) -> bool {
        let quota = self.cfg().home_quota;
        if quota == 0 {
            return false;
        }
        let st = self.clone();
        let used = tokio::task::spawn_blocking(move || st.home_usage())
            .await
            .unwrap_or(0);
        used.saturating_add(incoming) > quota
    }
}

pub fn router(state: State) -> Router {
    Router::new()
        .route("/api/health", get(health))
        .route("/api/files", get(list_files))
        .route("/api/file", get(read_text))
        .route("/api/download", get(download))
        .route("/api/manifest", get(manifest))
        .route("/api/upload", post(upload))
        .route("/api/mkdir", post(mkdir))
        .route("/api/audio/devices", get(audio_devices))
        .route("/api/audio/volume", post(audio_volume))
        .route("/api/audio/default", post(audio_default))
        .route("/api/clipboard", get(clip_status))
        .route(
            "/api/clipboard/image",
            get(clip_image_get).post(clip_image_post),
        )
        .route("/api/clipboard/text", post(clip_text))
        .fallback(unknown_route)
        .method_not_allowed_fallback(unknown_route)
        .layer(middleware::from_fn_with_state(state.clone(), guard_cors))
        .with_state(state)
}

/// Host/Origin guard, OPTIONS preflight and CORS headers for every route.
async fn guard_cors(Ax(st): Ax<State>, req: Request, next: Next) -> Response {
    if !st.cfg().guard.allowed(req.headers()) {
        let mut resp = error(StatusCode::FORBIDDEN, "forbidden origin");
        add_cors(&mut resp, None);
        return resp;
    }
    let origin = req.headers().get(header::ORIGIN).cloned();
    let mut resp = if req.method() == Method::OPTIONS {
        json_response(OK, json!({}))
    } else {
        next.run(req).await
    };
    add_cors(&mut resp, origin);
    resp
}

/// The guard already refused foreign origins, so a present Origin is a
/// loopback page: reflect it (never "*").
fn add_cors(resp: &mut Response, origin: Option<HeaderValue>) {
    let h = resp.headers_mut();
    if let Some(origin) = origin.filter(|o| !o.is_empty()) {
        h.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, origin);
        h.insert(header::VARY, HeaderValue::from_static("Origin"));
    }
    h.insert(
        header::ACCESS_CONTROL_ALLOW_METHODS,
        HeaderValue::from_static("GET, POST, OPTIONS"),
    );
    h.insert(
        header::ACCESS_CONTROL_ALLOW_HEADERS,
        HeaderValue::from_static("Content-Type"),
    );
}

async fn unknown_route() -> Response {
    error(MISSING, "unknown route")
}

/// `vnc`: the desktop's VNC server accepts connections, i.e. the screen
/// is ready. The control plane polls this while a desktop cold-starts.
async fn health(Ax(st): Ax<State>) -> Response {
    let target = st.cfg().vnc_target.clone();
    let vnc = tokio::time::timeout(
        std::time::Duration::from_millis(500),
        tokio::net::TcpStream::connect(target),
    )
    .await
    .is_ok_and(|conn| conn.is_ok());
    json_response(OK, json!({ "ok": true, "vnc": vnc }))
}

async fn blocking<F>(f: F) -> Response
where
    F: FnOnce() -> Response + Send + 'static,
{
    tokio::task::spawn_blocking(f)
        .await
        .unwrap_or_else(|_| error(FAIL, "internal error"))
}

fn io_status(e: &io::Error) -> Response {
    match e.kind() {
        io::ErrorKind::NotFound => error(MISSING, "not found"),
        _ => error(FAIL, e.to_string()),
    }
}

fn sort_names(names: &mut [OsString]) {
    names.sort_by(|a, b| a.as_bytes().cmp(b.as_bytes()));
}

// ---------- files ----------

async fn list_files(Ax(st): Ax<State>, uri: Uri) -> Response {
    let home = st.cfg().home.clone();
    let raw = query(&uri, "path").unwrap_or_else(|| path_str(&home));
    blocking(move || {
        let Ok(target) = safe_path(&home, &raw) else {
            return error(BAD, "invalid path");
        };
        let dir = match std::fs::read_dir(&target) {
            Ok(dir) => dir,
            Err(e) if e.kind() == io::ErrorKind::NotADirectory => {
                return error(BAD, "not a directory");
            }
            Err(e) => return io_status(&e),
        };
        let mut names: Vec<OsString> = dir.filter_map(|e| e.ok().map(|e| e.file_name())).collect();
        sort_names(&mut names);
        let mut entries = Vec::new();
        for name in names {
            let full = target.join(&name);
            // Follows symlinks; a broken one is skipped.
            let Ok(meta) = std::fs::metadata(&full) else {
                continue;
            };
            entries.push((
                meta.is_dir(),
                name.to_string_lossy().into_owned(),
                full,
                meta.len(),
            ));
        }
        // Folders first, then case-insensitive (stable: ties keep byte order).
        entries.sort_by_cached_key(|(is_dir, name, ..)| (!*is_dir, name.to_lowercase()));
        let entries: Vec<Value> = entries
            .into_iter()
            .map(|(is_dir, name, full, size)| {
                json!({
                    "name": name,
                    "path": path_str(&full),
                    "kind": if is_dir { "dir" } else { "file" },
                    "size": size,
                })
            })
            .collect();
        json_response(OK, json!({ "path": path_str(&target), "entries": entries }))
    })
    .await
}

async fn read_text(Ax(st): Ax<State>, uri: Uri) -> Response {
    let Some(raw) = query(&uri, "path") else {
        return error(BAD, "path required");
    };
    let home = st.cfg().home.clone();
    blocking(move || {
        let Ok(target) = safe_path(&home, &raw) else {
            return error(BAD, "invalid path");
        };
        match std::fs::metadata(&target) {
            Err(e) => return io_status(&e),
            // Directories, FIFOs (would block forever), devices.
            Ok(m) if !m.is_file() => return error(BAD, "invalid path"),
            Ok(m) if m.len() > MAX_TEXT_BYTES => {
                return error(TOO_LARGE, "file too large (512KB max)");
            }
            Ok(_) => {}
        }
        let mut data = Vec::new();
        let read = std::fs::File::open(&target)
            .and_then(|f| f.take(MAX_TEXT_BYTES).read_to_end(&mut data));
        if let Err(e) = read {
            return io_status(&e);
        }
        // Text mode, like the Python original: invalid UTF-8 replaced,
        // newlines normalized.
        let content = String::from_utf8_lossy(&data)
            .replace("\r\n", "\n")
            .replace('\r', "\n");
        json_response(OK, json!({ "path": path_str(&target), "content": content }))
    })
    .await
}

fn disposition(name: &str) -> HeaderValue {
    let value = format!(
        "attachment; filename*=UTF-8''{}",
        utf8_percent_encode(name, QUOTE)
    );
    HeaderValue::from_str(&value).unwrap_or_else(|_| HeaderValue::from_static("attachment"))
}

struct Download {
    target: PathBuf,
    is_dir: bool,
    size: u64,
    file: Option<std::fs::File>,
}

async fn download(Ax(st): Ax<State>, method: Method, uri: Uri) -> Response {
    let Some(raw) = query(&uri, "path") else {
        return error(BAD, "path required");
    };
    let home = st.cfg().home.clone();
    let head = method == Method::HEAD;
    let prepared = tokio::task::spawn_blocking(move || -> Result<Download, Response> {
        let target = safe_path(&home, &raw).map_err(|_| error(BAD, "invalid path"))?;
        let meta = std::fs::metadata(&target).map_err(|e| io_status(&e))?;
        if !meta.is_dir() && !meta.is_file() {
            return Err(error(BAD, "not a regular file"));
        }
        // Open before answering: an unreadable file is a clean error, not
        // a 200 followed by a cut stream.
        let file = match meta.is_file() && !head {
            true => Some(std::fs::File::open(&target).map_err(|e| error(FAIL, e.to_string()))?),
            false => None,
        };
        let size = match &file {
            Some(f) => f.metadata().map(|m| m.len()).unwrap_or(meta.len()),
            None => meta.len(),
        };
        Ok(Download {
            target,
            is_dir: meta.is_dir(),
            size,
            file,
        })
    })
    .await;
    let dl = match prepared {
        Ok(Ok(dl)) => dl,
        Ok(Err(resp)) => return resp,
        Err(_) => return error(FAIL, "internal error"),
    };

    let arc_root: OsString = dl
        .target
        .file_name()
        .map(OsString::from)
        .unwrap_or_else(|| "home".into());
    let name = arc_root.to_string_lossy().into_owned();
    let mut resp = Response::builder().status(OK);
    let body = if dl.is_dir {
        resp = resp
            .header(header::CONTENT_TYPE, "application/gzip")
            .header(
                header::CONTENT_DISPOSITION,
                disposition(&format!("{name}.tar.gz")),
            );
        if head {
            Body::empty()
        } else {
            tar_gz_body(dl.target, arc_root)
        }
    } else {
        resp = resp
            .header(header::CONTENT_TYPE, "application/octet-stream")
            .header(header::CONTENT_LENGTH, dl.size)
            .header(header::CONTENT_DISPOSITION, disposition(&name));
        match dl.file {
            Some(f) => Body::from_stream(ReaderStream::with_capacity(
                tokio::fs::File::from_std(f),
                CHUNK,
            )),
            None => Body::empty(),
        }
    };
    resp.body(body)
        .unwrap_or_else(|_| error(FAIL, "internal error"))
}

/// Streams `root` as a .tar.gz built on the blocking pool. Once headers
/// are out a failure can only cut the stream: it ends the body with an
/// error (the client sees a broken transfer, not a clean corrupt file).
fn tar_gz_body(root: PathBuf, arc_root: OsString) -> Body {
    let (tx, rx) = mpsc::channel::<io::Result<Bytes>>(4);
    tokio::task::spawn_blocking(move || {
        let out = ChanWriter {
            tx: tx.clone(),
            buf: Vec::with_capacity(CHUNK),
        };
        let result = (|| -> io::Result<()> {
            let mut tar = tar::Builder::new(GzEncoder::new(out, Compression::default()));
            tar.follow_symlinks(false); // symlinks stay links
            tar.mode(tar::HeaderMode::Complete);
            tar_tree(&mut tar, &root, Path::new(&arc_root))?;
            let mut out = tar.into_inner()?.finish()?;
            out.flush()
        })();
        if let Err(e) = result {
            let _ = tx.blocking_send(Err(e));
        }
    });
    Body::from_stream(futures_util::stream::unfold(rx, |mut rx| async move {
        rx.recv().await.map(|item| (item, rx))
    }))
}

struct ChanWriter {
    tx: mpsc::Sender<io::Result<Bytes>>,
    buf: Vec<u8>,
}

impl ChanWriter {
    fn send(&mut self) -> io::Result<()> {
        if self.buf.is_empty() {
            return Ok(());
        }
        let chunk = Bytes::from(std::mem::replace(&mut self.buf, Vec::with_capacity(CHUNK)));
        self.tx
            .blocking_send(Ok(chunk))
            .map_err(|_| io::Error::new(io::ErrorKind::BrokenPipe, "client went away"))
    }
}

impl Write for ChanWriter {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        self.buf.extend_from_slice(data);
        if self.buf.len() >= CHUNK {
            self.send()?;
        }
        Ok(data.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        self.send()
    }
}

fn skippable(e: &io::Error) -> bool {
    matches!(
        e.kind(),
        io::ErrorKind::PermissionDenied | io::ErrorKind::NotFound
    )
}

/// Depth-first, sorted. Skips what this user cannot read (or what
/// vanished) instead of aborting an archive that is already streaming.
fn tar_tree<W: Write>(tar: &mut tar::Builder<W>, root: &Path, arc_root: &Path) -> io::Result<()> {
    let mut stack = vec![(root.to_path_buf(), arc_root.to_path_buf())];
    while let Some((path, arc)) = stack.pop() {
        match tar_entry(tar, &path, &arc) {
            Ok(children) => {
                // Reversed so they pop in order.
                stack.extend(
                    children
                        .into_iter()
                        .rev()
                        .map(|n| (path.join(&n), arc.join(&n))),
                );
            }
            Err(e) if skippable(&e) => continue,
            Err(e) => return Err(e),
        }
    }
    Ok(())
}

/// Appends one entry; a directory returns its (sorted) children.
fn tar_entry<W: Write>(
    tar: &mut tar::Builder<W>,
    path: &Path,
    arc: &Path,
) -> io::Result<Vec<OsString>> {
    let meta = std::fs::symlink_metadata(path)?;
    let kind = meta.file_type();
    if kind.is_symlink() {
        let target = std::fs::read_link(path)?;
        let mut h = tar::Header::new_gnu();
        h.set_metadata_in_mode(&meta, tar::HeaderMode::Complete);
        h.set_entry_type(tar::EntryType::Symlink);
        h.set_size(0);
        tar.append_link(&mut h, arc, target)?;
    } else if kind.is_dir() {
        tar.append_dir(arc, path)?;
        // The folder entry stays even when its listing fails.
        return match std::fs::read_dir(path) {
            Ok(dir) => {
                let mut names: Vec<OsString> =
                    dir.filter_map(|e| e.ok().map(|e| e.file_name())).collect();
                sort_names(&mut names);
                Ok(names)
            }
            Err(e) if skippable(&e) => Ok(Vec::new()),
            Err(e) => Err(e),
        };
    } else if kind.is_file() {
        // Opened before the header is written: an unreadable file leaves
        // no trace in the stream.
        let file = std::fs::File::open(path)?;
        let meta = file.metadata()?;
        let size = meta.len();
        let mut h = tar::Header::new_gnu();
        h.set_metadata_in_mode(&meta, tar::HeaderMode::Complete);
        h.set_size(size);
        tar.append_data(
            &mut h,
            arc,
            Padded {
                inner: file.take(size),
                remaining: size,
            },
        )?;
    }
    // FIFOs, sockets and devices are left out.
    Ok(Vec::new())
}

/// Exactly `remaining` bytes: a file that shrinks mid-archive is padded
/// with zeros so the tar stream stays well-formed.
struct Padded<R> {
    inner: R,
    remaining: u64,
}

impl<R: Read> Read for Padded<R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if self.remaining == 0 {
            return Ok(0);
        }
        let max = buf
            .len()
            .min(self.remaining.min(usize::MAX as u64) as usize);
        let mut n = self.inner.read(&mut buf[..max])?;
        if n == 0 {
            buf[..max].fill(0);
            n = max;
        }
        self.remaining -= n as u64;
        Ok(n)
    }
}

async fn manifest(Ax(st): Ax<State>, uri: Uri) -> Response {
    let home = st.cfg().home.clone();
    let raw = query(&uri, "path").unwrap_or_else(|| path_str(&home));
    blocking(move || {
        let Ok(target) = safe_path(&home, &raw) else {
            return error(BAD, "invalid path");
        };
        let meta = match std::fs::metadata(&target) {
            Ok(m) => m,
            Err(e) => return io_status(&e),
        };
        let mut entries = Vec::new();
        let mut truncated = false;
        if meta.is_file() {
            manifest_add(&target, &mut entries);
        } else {
            truncated = manifest_walk(&target, &mut entries);
        }
        json_response(
            OK,
            json!({ "path": path_str(&target), "entries": entries, "truncated": truncated }),
        )
    })
    .await
}

/// Like `os.walk` (top-down, sorted, symlinked folders listed but not
/// entered). Returns true once the entry cap stops the walk.
fn manifest_walk(dir: &Path, entries: &mut Vec<Value>) -> bool {
    let Ok(listing) = std::fs::read_dir(dir) else {
        return false;
    };
    let mut files = Vec::new();
    let mut dirs = Vec::new();
    for entry in listing.flatten() {
        let name = entry.file_name();
        if std::fs::metadata(dir.join(&name)).is_ok_and(|m| m.is_dir()) {
            dirs.push(name);
        } else {
            files.push(name);
        }
    }
    sort_names(&mut files);
    sort_names(&mut dirs);
    for name in files {
        if entries.len() >= MAX_MANIFEST_ENTRIES {
            return true;
        }
        manifest_add(&dir.join(name), entries);
    }
    for name in dirs {
        let sub = dir.join(name);
        let is_link = std::fs::symlink_metadata(&sub).is_ok_and(|m| m.file_type().is_symlink());
        if !is_link && manifest_walk(&sub, entries) {
            return true;
        }
    }
    false
}

/// Regular files only: a symlink would hash (and leak the size of)
/// whatever it points to, inside the jail or not.
fn manifest_add(path: &Path, entries: &mut Vec<Value>) {
    let Ok(meta) = std::fs::symlink_metadata(path) else {
        return;
    };
    if !meta.file_type().is_file() {
        return;
    }
    let Ok(digest) = sha256_file(path) else {
        return;
    };
    entries.push(json!({
        "path": path_str(path),
        "size": meta.len(),
        "mtime": meta.mtime(),
        "sha256": digest,
    }));
}

fn sha256_file(path: &Path) -> io::Result<String> {
    let mut file = std::fs::File::open(path)?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; CHUNK];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex::encode(hasher.finalize()))
}

/// Size of a tree without following symlinks (a link to a big file
/// elsewhere does not count against the quota).
fn tree_size(root: &Path) -> u64 {
    let mut total = 0u64;
    let mut stack = vec![root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        let Ok(listing) = std::fs::read_dir(&dir) else {
            continue;
        };
        for entry in listing.flatten() {
            let Ok(meta) = entry.metadata() else { continue }; // lstat
            if meta.is_dir() {
                stack.push(entry.path());
            } else {
                total += meta.len();
            }
        }
    }
    total
}

fn part_suffix() -> String {
    let mut bytes = [0u8; 4];
    if std::fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut bytes))
        .is_err()
    {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.subsec_nanos())
            .unwrap_or(0);
        bytes = nanos.to_le_bytes();
    }
    hex::encode(bytes)
}

fn content_length(headers: &HeaderMap) -> Option<u64> {
    headers
        .get(header::CONTENT_LENGTH)?
        .to_str()
        .ok()?
        .trim()
        .parse()
        .ok()
}

/// Streams straight from the socket into a temp file renamed at the end:
/// an interrupted upload never truncates an existing file or leaves half
/// a file behind.
async fn upload(Ax(st): Ax<State>, uri: Uri, headers: HeaderMap, body: Body) -> Response {
    let Some(dest) = query(&uri, "path") else {
        return error(BAD, "path required");
    };
    let length = content_length(&headers).unwrap_or(0);
    if length == 0 {
        return error(BAD, "empty body");
    }
    if length > MAX_UPLOAD_BYTES {
        return error(TOO_LARGE, "file too large (1GB max)");
    }
    if st.quota_exceeded(length).await {
        return error(TOO_LARGE, "disk quota exceeded");
    }
    let home = &st.cfg().home;
    let target = match safe_path(home, &dest) {
        Ok(t) if t != realpath(home) => t,
        _ => return error(BAD, "invalid path"),
    };
    let mut part = target.clone().into_os_string();
    part.push(format!(".yd-part-{}", part_suffix()));
    let part = PathBuf::from(part);

    if let Some(parent) = target.parent()
        && let Err(e) = tokio::fs::create_dir_all(parent).await
    {
        return error(FAIL, e.to_string());
    }
    let mut file = match tokio::fs::File::create(&part).await {
        Ok(f) => f,
        Err(e) => return error(FAIL, e.to_string()),
    };
    let mut written = 0u64;
    let mut failure: Option<io::Error> = None;
    let mut incomplete = false;
    let mut stream = body.into_data_stream();
    while let Some(chunk) = stream.next().await {
        match chunk {
            Ok(bytes) => {
                if let Err(e) = file.write_all(&bytes).await {
                    failure = Some(e);
                    break;
                }
                written += bytes.len() as u64;
            }
            Err(_) => {
                incomplete = true; // client hung up mid-body
                break;
            }
        }
    }
    if failure.is_none() {
        failure = file.flush().await.err();
    }
    drop(file);
    let cleanup = |resp: Response| async {
        let _ = tokio::fs::remove_file(&part).await;
        resp
    };
    if let Some(e) = failure {
        return cleanup(error(FAIL, e.to_string())).await;
    }
    if incomplete || written != length {
        return cleanup(error(BAD, "incomplete upload")).await;
    }
    if let Err(e) = tokio::fs::rename(&part, &target).await {
        return cleanup(error(FAIL, e.to_string())).await;
    }
    st.add_usage(length);
    json_response(OK, json!({ "ok": true, "path": path_str(&target) }))
}

/// Bodies of the small POST routes (JSON, clipboard PNG).
async fn small_body(headers: &HeaderMap, body: Body) -> Result<Bytes, Response> {
    if content_length(headers).is_some_and(|n| n > MAX_SMALL_BODY as u64) {
        return Err(error(TOO_LARGE, "body too large"));
    }
    axum::body::to_bytes(body, MAX_SMALL_BODY)
        .await
        .map_err(|_| error(BAD, "invalid body"))
}

async fn json_body(headers: &HeaderMap, body: Body) -> Result<Map<String, Value>, Response> {
    let bytes = small_body(headers, body).await?;
    if bytes.is_empty() {
        return Ok(Map::new());
    }
    match serde_json::from_slice::<Value>(&bytes) {
        Ok(Value::Object(map)) => Ok(map),
        _ => Err(error(BAD, "invalid json")),
    }
}

/// `str(payload.get(key) or "")` for the values a client actually sends.
fn str_field(payload: &Map<String, Value>, key: &str) -> String {
    match payload.get(key) {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Number(n)) => n.to_string(),
        _ => String::new(),
    }
}

async fn mkdir(Ax(st): Ax<State>, headers: HeaderMap, body: Body) -> Response {
    let payload = match json_body(&headers, body).await {
        Ok(p) => p,
        Err(resp) => return resp,
    };
    let raw = str_field(&payload, "path");
    if raw.is_empty() {
        return error(BAD, "path required");
    }
    let Ok(target) = safe_path(&st.cfg().home, &raw) else {
        return error(BAD, "invalid path");
    };
    match tokio::fs::create_dir_all(&target).await {
        Ok(()) => json_response(OK, json!({ "ok": true, "path": path_str(&target) })),
        Err(e) => error(FAIL, e.to_string()),
    }
}

// ---------- audio devices (pactl) ----------

fn valid_target(kind: &str, name: &str) -> bool {
    matches!(kind, "sink" | "source")
        && !name.is_empty()
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.@-".contains(&b))
}

async fn pactl(args: &[&str]) -> io::Result<std::process::Output> {
    let mut cmd = Command::new("pactl");
    cmd.args(args);
    util::output_with_timeout(cmd, Duration::from_secs(10)).await
}

fn stderr_or(out: &std::process::Output, fallback: &str) -> String {
    let msg = String::from_utf8_lossy(&out.stderr).trim().to_string();
    if msg.is_empty() {
        fallback.to_string()
    } else {
        msg
    }
}

/// Highest channel volume in percent ("65%"), 0 when unreadable.
fn volume_percent(volume: Option<&Value>) -> u64 {
    let Some(Value::Object(channels)) = volume else {
        return 0;
    };
    let mut best = 0;
    for ch in channels.values() {
        let Some(ch) = ch.as_object() else { continue };
        let pct = ch
            .get("value_percent")
            .and_then(Value::as_str)
            .unwrap_or("0%");
        match pct.trim().trim_end_matches('%').trim().parse::<u64>() {
            Ok(v) => best = best.max(v),
            Err(_) => return 0,
        }
    }
    best
}

fn shape_devices(devs: &Value, default: &str) -> Vec<Value> {
    devs.as_array()
        .map(|list| {
            list.iter()
                .filter_map(Value::as_object)
                .map(|d| {
                    let name = d.get("name").and_then(Value::as_str);
                    let label = d
                        .get("description")
                        .and_then(Value::as_str)
                        .filter(|s| !s.is_empty())
                        .or(name)
                        .unwrap_or("");
                    let mute = match d.get("mute") {
                        Some(Value::Bool(b)) => *b,
                        Some(Value::Number(n)) => n.as_f64().is_some_and(|v| v != 0.0),
                        _ => false,
                    };
                    json!({
                        "name": name.unwrap_or(""),
                        "description": label,
                        "volume": volume_percent(d.get("volume")),
                        "mute": mute,
                        "monitor": name.is_some_and(|n| n.contains("monitor")),
                        "default": name.is_some_and(|n| n == default),
                    })
                })
                .collect()
        })
        .unwrap_or_default()
}

async fn device_list(kind: &str) -> Result<Value, String> {
    let out = pactl(&["--format=json", "list", kind])
        .await
        .map_err(|e| e.to_string())?;
    if out.stdout.iter().all(u8::is_ascii_whitespace) {
        return Ok(Value::Array(Vec::new()));
    }
    serde_json::from_slice(&out.stdout).map_err(|e| e.to_string())
}

async fn default_device(cmd: &str) -> Result<String, String> {
    let out = pactl(&[cmd]).await.map_err(|e| e.to_string())?;
    Ok(String::from_utf8_lossy(&out.stdout).trim().to_string())
}

async fn audio_devices() -> Response {
    let result = async {
        let sinks = device_list("sinks").await?;
        let sources = device_list("sources").await?;
        let default_sink = default_device("get-default-sink").await?;
        let default_source = default_device("get-default-source").await?;
        Ok::<_, String>(json!({
            "sinks": shape_devices(&sinks, &default_sink),
            "sources": shape_devices(&sources, &default_source),
        }))
    }
    .await;
    match result {
        Ok(v) => json_response(OK, v),
        Err(e) => error(FAIL, e),
    }
}

fn int_like(v: Option<&Value>) -> Option<i64> {
    match v? {
        Value::Number(n) => n.as_i64().or_else(|| {
            n.as_f64()
                .filter(|f| f.is_finite())
                .map(|f| f.trunc() as i64)
        }),
        Value::String(s) => s.trim().parse().ok(),
        Value::Bool(b) => Some(*b as i64),
        _ => None,
    }
}

async fn audio_volume(headers: HeaderMap, body: Body) -> Response {
    let payload = match json_body(&headers, body).await {
        Ok(p) => p,
        Err(resp) => return resp,
    };
    let (kind, name) = (str_field(&payload, "kind"), str_field(&payload, "name"));
    if !valid_target(&kind, &name) {
        return error(BAD, "invalid target");
    }
    let Some(volume) = int_like(payload.get("volume")) else {
        return error(BAD, "invalid volume");
    };
    if !(0..=100).contains(&volume) {
        return error(BAD, "volume out of range");
    }
    match pactl(&[&format!("set-{kind}-volume"), &name, &format!("{volume}%")]).await {
        Ok(out) if out.status.success() => json_response(OK, json!({ "ok": true })),
        Ok(out) => error(BAD, stderr_or(&out, "pactl failed")),
        Err(e) => error(FAIL, e.to_string()),
    }
}

async fn audio_default(headers: HeaderMap, body: Body) -> Response {
    let payload = match json_body(&headers, body).await {
        Ok(p) => p,
        Err(resp) => return resp,
    };
    let (kind, name) = (str_field(&payload, "kind"), str_field(&payload, "name"));
    if !valid_target(&kind, &name) {
        return error(BAD, "invalid target");
    }
    match pactl(&[&format!("set-default-{kind}"), &name]).await {
        Ok(out) if out.status.success() => {}
        Ok(out) => return error(BAD, stderr_or(&out, "pactl failed")),
        Err(e) => return error(FAIL, e.to_string()),
    }
    // Move live streams so apps follow the new default immediately.
    let (list, mover) = match kind.as_str() {
        "sink" => ("sink-inputs", "move-sink-input"),
        _ => ("source-outputs", "move-source-output"),
    };
    if let Ok(out) = pactl(&["list", "short", list]).await {
        for line in String::from_utf8_lossy(&out.stdout).lines() {
            if let Some(id) = line.split_whitespace().next() {
                let _ = pactl(&[mover, id, &name]).await;
            }
        }
    }
    json_response(OK, json!({ "ok": true }))
}

// ---------- clipboard (xclip) ----------

fn xclip(cfg: &Config, args: &[&str]) -> Command {
    let mut cmd = Command::new("xclip");
    cmd.args(["-selection", "clipboard"])
        .args(args)
        .env("DISPLAY", &cfg.display);
    cmd
}

async fn xclip_out(
    cfg: &Config,
    target: &str,
    timeout: Duration,
) -> io::Result<std::process::Output> {
    util::output_with_timeout(xclip(cfg, &["-t", target, "-o"]), timeout).await
}

/// `xclip -i` forks a daemon that serves the selection and keeps its fds:
/// its outputs go to /dev/null and only the parent is awaited.
async fn xclip_in(cfg: &Config, target: &str, data: &[u8]) -> Result<(), String> {
    let mut cmd = xclip(cfg, &["-t", target, "-i"]);
    cmd.stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .kill_on_drop(true);
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("xclip failed: {}", truncate(&e.to_string(), 120)))?;
    let mut stdin = child.stdin.take();
    let run = async {
        if let Some(mut pipe) = stdin.take() {
            let _ = pipe.write_all(data).await; // exit status tells the story
        }
        child.wait().await
    };
    match tokio::time::timeout(Duration::from_secs(10), run).await {
        Ok(Ok(status)) if status.success() => Ok(()),
        Ok(Ok(_)) => Err("xclip failed".into()),
        Ok(Err(e)) => Err(format!("xclip failed: {}", truncate(&e.to_string(), 120))),
        Err(_) => Err("xclip failed: timed out".into()),
    }
}

fn truncate(s: &str, max: usize) -> &str {
    match s.char_indices().nth(max) {
        Some((i, _)) => &s[..i],
        None => s,
    }
}

fn sha1_hex(data: &[u8]) -> String {
    hex::encode(Sha1::digest(data))
}

/// Single probe. Prefers images; text only when it is valid UTF-8.
async fn clip_status(Ax(st): Ax<State>) -> Response {
    let cfg = st.cfg();
    let none = json_response(OK, json!({ "kind": "none" }));
    let probe = Duration::from_secs(3);
    let Ok(targets) = xclip_out(cfg, "TARGETS", probe).await else {
        return none;
    };
    if !targets.status.success() {
        return none;
    }
    if String::from_utf8_lossy(&targets.stdout)
        .split_whitespace()
        .any(|t| t == "image/png")
    {
        let Ok(img) = xclip_out(cfg, "image/png", probe).await else {
            return none;
        };
        if !img.status.success()
            || !img.stdout.starts_with(PNG_MAGIC)
            || img.stdout.len() > MAX_IMAGE_BYTES
        {
            return none;
        }
        return json_response(
            OK,
            json!({ "kind": "image", "hash": sha1_hex(&img.stdout) }),
        );
    }
    for target in ["UTF8_STRING", "TEXT"] {
        let Ok(out) = xclip_out(cfg, target, probe).await else {
            return none;
        };
        if !out.status.success() {
            continue;
        }
        let Ok(text) = std::str::from_utf8(&out.stdout) else {
            continue;
        };
        if out.stdout.len() > MAX_CLIP_TEXT_BYTES {
            return none;
        }
        return json_response(
            OK,
            json!({ "kind": "text", "hash": sha1_hex(&out.stdout), "text": text }),
        );
    }
    none
}

async fn clip_image_get(Ax(st): Ax<State>) -> Response {
    let img = match xclip_out(st.cfg(), "image/png", Duration::from_secs(10)).await {
        Ok(img) => img,
        Err(e) => return error(FAIL, e.to_string()),
    };
    if !img.status.success() || !img.stdout.starts_with(PNG_MAGIC) {
        return error(MISSING, "no png image in clipboard");
    }
    if img.stdout.len() > MAX_IMAGE_BYTES {
        return error(MISSING, "image too large");
    }
    ([(header::CONTENT_TYPE, "image/png")], img.stdout).into_response()
}

async fn clip_image_post(Ax(st): Ax<State>, headers: HeaderMap, body: Body) -> Response {
    let data = match small_body(&headers, body).await {
        Ok(d) => d,
        Err(resp) => return resp,
    };
    if !data.starts_with(PNG_MAGIC) || data.len() > MAX_IMAGE_BYTES {
        return error(BAD, "body must be a PNG up to 5MB");
    }
    match xclip_in(st.cfg(), "image/png", &data).await {
        Ok(()) => json_response(OK, json!({ "ok": true })),
        Err(e) => error(BAD, e),
    }
}

async fn clip_text(Ax(st): Ax<State>, headers: HeaderMap, body: Body) -> Response {
    let payload = match json_body(&headers, body).await {
        Ok(p) => p,
        Err(resp) => return resp,
    };
    let Some(Value::String(text)) = payload
        .get("text")
        .filter(|t| t.as_str().is_some_and(|s| !s.is_empty()))
    else {
        return error(BAD, "text required");
    };
    if text.len() > MAX_CLIP_TEXT_BYTES {
        return error(BAD, "text too large (1MB max)");
    }
    match xclip_in(st.cfg(), "UTF8_STRING", text.as_bytes()).await {
        Ok(()) => json_response(OK, json!({ "ok": true })),
        Err(e) => error(BAD, e),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn disposition_quotes_like_python() {
        assert_eq!(
            disposition("a b.txt"),
            "attachment; filename*=UTF-8''a%20b.txt"
        );
        assert_eq!(
            disposition("ação~_-.x"),
            "attachment; filename*=UTF-8''a%C3%A7%C3%A3o~_-.x"
        );
    }

    #[test]
    fn volume_parsing() {
        let v = json!({"front-left": {"value_percent": "40%"}, "front-right": {"value_percent": "65%"}});
        assert_eq!(volume_percent(Some(&v)), 65);
        assert_eq!(
            volume_percent(Some(&json!({"x": {"value_percent": "bad"}}))),
            0
        );
        assert_eq!(volume_percent(None), 0);
    }

    #[test]
    fn targets_and_ints() {
        assert!(valid_target("sink", "yd_out"));
        assert!(valid_target("source", "yd_mic_in.monitor"));
        assert!(!valid_target("card", "x"));
        assert!(!valid_target("sink", "a b"));
        assert!(!valid_target("sink", ""));
        assert_eq!(int_like(Some(&json!(50))), Some(50));
        assert_eq!(int_like(Some(&json!(50.9))), Some(50));
        assert_eq!(int_like(Some(&json!("70"))), Some(70));
        assert_eq!(int_like(Some(&json!(null))), None);
    }

    #[test]
    fn padded_reader_keeps_tar_length() {
        let mut r = Padded {
            inner: &b"abc"[..],
            remaining: 5,
        };
        let mut out = Vec::new();
        r.read_to_end(&mut out).unwrap();
        assert_eq!(out, b"abc\0\0");
    }
}
