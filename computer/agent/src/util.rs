//! Small helpers shared by the services.

use std::io;
use std::path::{Component, Path, PathBuf};
use std::process::{Output, Stdio};
use std::time::{Duration, Instant};

use axum::http::{StatusCode, Uri, header};
use axum::response::{IntoResponse, Response};
use serde_json::{Value, json};
use tokio::process::{Child, Command};

pub fn json_response(status: StatusCode, value: Value) -> Response {
    let body = serde_json::to_vec(&value).unwrap_or_else(|_| b"{}".to_vec());
    (status, [(header::CONTENT_TYPE, "application/json")], body).into_response()
}

pub fn error(status: StatusCode, msg: impl AsRef<str>) -> Response {
    json_response(status, json!({ "error": msg.as_ref() }))
}

/// First non-empty value of `key` in the query string (blank values count
/// as absent, like Python's `parse_qs`).
pub fn query(uri: &Uri, key: &str) -> Option<String> {
    form_urlencoded::parse(uri.query()?.as_bytes())
        .find(|(k, v)| k == key && !v.is_empty())
        .map(|(_, v)| v.into_owned())
}

pub fn path_str(p: &Path) -> String {
    p.to_string_lossy().into_owned()
}

/// `os.path.realpath` (non-strict): resolves every symlink that exists and
/// normalizes the rest lexically, so not-yet-existing upload targets work.
pub fn realpath(path: &Path) -> PathBuf {
    let mut out = PathBuf::from("/");
    let mut links = 0;
    resolve_into(&mut out, path, &mut links);
    out
}

fn resolve_into(out: &mut PathBuf, rest: &Path, links: &mut u32) {
    for comp in rest.components() {
        match comp {
            Component::RootDir => *out = PathBuf::from("/"),
            Component::CurDir | Component::Prefix(_) => {}
            Component::ParentDir => {
                out.pop();
            }
            Component::Normal(name) => {
                let next = out.join(name);
                let is_link = std::fs::symlink_metadata(&next)
                    .map(|m| m.file_type().is_symlink())
                    .unwrap_or(false);
                if is_link && *links < 40 {
                    *links += 1;
                    match std::fs::read_link(&next) {
                        // Relative targets resolve against the link's dir (`out`).
                        Ok(target) => resolve_into(out, &target, links),
                        Err(_) => *out = next,
                    }
                } else {
                    *out = next;
                }
            }
        }
    }
}

/// Jail a client-supplied path inside `home`: absolute paths are checked
/// as-is, relative ones resolve under home. Never strips `..`: a path that
/// escapes (lexically or through a symlink) is refused.
pub fn safe_path(home: &Path, raw: &str) -> Result<PathBuf, ()> {
    if raw.contains('\0') {
        return Err(());
    }
    let base = realpath(home);
    let candidate = if raw.starts_with('/') {
        PathBuf::from(raw)
    } else {
        base.join(raw)
    };
    let target = realpath(&candidate);
    // Path::starts_with compares whole components: /home/user2 is not
    // inside /home/user.
    if target.starts_with(&base) {
        Ok(target)
    } else {
        Err(())
    }
}

/// Run a command to completion with captured stdout, killing it on timeout.
pub async fn output_with_timeout(mut cmd: Command, timeout: Duration) -> io::Result<Output> {
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    let child = cmd.spawn()?;
    match tokio::time::timeout(timeout, child.wait_with_output()).await {
        Ok(out) => out,
        Err(_) => Err(io::Error::new(io::ErrorKind::TimedOut, "timed out")),
    }
}

/// SIGTERM, a grace period, then SIGKILL. Safe on a child that already
/// exited (the pid is ours until reaped, so no stray signal).
pub async fn terminate(child: &mut Child, grace: Duration) {
    if let Ok(Some(_)) = child.try_wait() {
        return;
    }
    if let Some(pid) = child.id() {
        // SAFETY: plain kill(2) on our own unreaped child.
        unsafe {
            libc::kill(pid as libc::pid_t, libc::SIGTERM);
        }
    }
    if tokio::time::timeout(grace, child.wait()).await.is_err() {
        let _ = child.start_kill();
        let _ = child.wait().await;
    }
}

pub async fn kill(child: &mut Child) {
    let _ = child.start_kill();
    let _ = child.wait().await;
}

/// WebSocket liveness: ping every `interval`; a peer that sent nothing
/// (not even a pong) for two intervals is gone.
pub struct KeepAlive {
    pub interval: tokio::time::Interval,
    last_seen: Instant,
    limit: Duration,
}

impl KeepAlive {
    pub fn new(every: Duration) -> Self {
        let mut interval = tokio::time::interval_at(tokio::time::Instant::now() + every, every);
        interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        KeepAlive {
            interval,
            last_seen: Instant::now(),
            limit: every * 2,
        }
    }

    pub fn seen(&mut self) {
        self.last_seen = Instant::now();
    }

    pub fn dead(&self) -> bool {
        self.last_seen.elapsed() > self.limit
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn realpath_and_jail() {
        let dir = std::env::temp_dir().join(format!("yd-agent-test-{}", std::process::id()));
        let home = dir.join("home");
        std::fs::create_dir_all(home.join("Desktop")).unwrap();
        std::fs::create_dir_all(dir.join("outside")).unwrap();
        let _ = std::os::unix::fs::symlink(dir.join("outside"), home.join("escape"));
        let base = realpath(&home);

        assert_eq!(
            safe_path(&home, "Desktop/a.txt").unwrap(),
            base.join("Desktop/a.txt")
        );
        assert_eq!(safe_path(&home, "").unwrap(), base);
        let abs = format!("{}/new/dir/../f", base.display());
        assert_eq!(safe_path(&home, &abs).unwrap(), base.join("new/f"));
        assert!(safe_path(&home, "/etc/passwd").is_err());
        assert!(safe_path(&home, "../home-sibling").is_err());
        assert!(safe_path(&home, "Desktop/../../outside").is_err());
        assert!(safe_path(&home, "escape/secret").is_err()); // symlink out of the jail
        assert!(safe_path(&home, "a\0b").is_err());
        let sibling = format!("{}2/x", base.display());
        assert!(safe_path(&home, &sibling).is_err()); // prefix, not a parent

        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn query_first_non_blank() {
        let uri: Uri = "/x?path=&path=a%20b&path=c".parse().unwrap();
        assert_eq!(query(&uri, "path").as_deref(), Some("a b"));
        let uri: Uri = "/x?path=".parse().unwrap();
        assert_eq!(query(&uri, "path"), None);
    }
}
