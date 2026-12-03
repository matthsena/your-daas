//! Host/Origin guard for services that have no auth of their own.
//!
//! Binding to loopback does not stop the user's own browser from being
//! used against them: any web page can send requests to 127.0.0.1. So:
//!
//! - Host must name this machine the way its real clients do: loopback
//!   (the published port, the Vite dev proxy), the compose service
//!   `computer` (nginx legacy routes) or a per-user container name
//!   (control plane). Any other name means DNS rebinding.
//! - Origin, when a browser sends one, must be a loopback page (the local
//!   dev stack). The control plane strips Origin after authenticating the
//!   request, so proxied traffic carries none.
//!
//! Custom setups extend both lists with comma-separated hostnames in
//! `YD_ALLOWED_HOSTS` / `YD_ALLOWED_ORIGINS`.
//!
//! In the multi-user stack the control plane also gives every desktop a
//! secret (`YD_AGENT_TOKEN`) and sends it on each proxied request
//! (`X-YD-Agent-Token`). With it set, a request without the right token
//! is refused whatever its Host: another tenant who somehow reaches this
//! container over the network still cannot use its services.

use std::collections::HashSet;

use axum::extract::{Request, State};
use axum::http::{HeaderMap, StatusCode, header};
use axum::middleware::Next;
use axum::response::{IntoResponse, Response};

const LOOPBACK: [&str; 3] = ["localhost", "127.0.0.1", "::1"];

/// Header carrying the control plane's per-desktop secret.
pub const TOKEN_HEADER: &str = "x-yd-agent-token";

pub struct Guard {
    hosts: HashSet<String>,
    origins: HashSet<String>,
    token: Option<Vec<u8>>,
}

impl Guard {
    pub fn from_env() -> Self {
        Guard {
            hosts: list_env("YD_ALLOWED_HOSTS"),
            origins: list_env("YD_ALLOWED_ORIGINS"),
            token: std::env::var("YD_AGENT_TOKEN")
                .ok()
                .map(|t| t.trim().to_string())
                .filter(|t| !t.is_empty())
                .map(String::into_bytes),
        }
    }

    #[cfg(test)]
    pub fn with_lists(hosts: &[&str], origins: &[&str]) -> Self {
        Guard {
            hosts: hosts.iter().map(|s| s.to_string()).collect(),
            origins: origins.iter().map(|s| s.to_string()).collect(),
            token: None,
        }
    }

    #[cfg(test)]
    pub fn with_token(token: &str) -> Self {
        Guard {
            token: Some(token.as_bytes().to_vec()),
            ..Guard::with_lists(&[], &[])
        }
    }

    /// No token configured (single-user stack): nothing to check.
    pub fn token_allowed(&self, sent: Option<&[u8]>) -> bool {
        match &self.token {
            None => true,
            Some(want) => sent.is_some_and(|got| ct_eq(got, want)),
        }
    }

    pub fn host_allowed(&self, host: Option<&str>) -> bool {
        let Some(host) = host else {
            return true; // HTTP/1.0 tools; browsers always send Host
        };
        let name = host_header_name(host);
        LOOPBACK.contains(&name.as_str()) || is_service_host(&name) || self.hosts.contains(&name)
    }

    pub fn origin_allowed(&self, origin: Option<&str>) -> bool {
        let Some(origin) = origin.filter(|o| !o.is_empty()) else {
            return true; // same-origin GET, curl, or the control-plane proxy
        };
        match origin_host(origin) {
            Some(name) => LOOPBACK.contains(&name.as_str()) || self.origins.contains(&name),
            None => false, // "null", file://, garbage
        }
    }

    pub fn allowed(&self, headers: &HeaderMap) -> bool {
        // A header that is present but not valid text is refused, never
        // treated as absent.
        let get = |name| match headers.get(name) {
            None => Ok(None),
            Some(v) => v.to_str().map(Some),
        };
        let token = headers.get(TOKEN_HEADER).map(|v| v.as_bytes());
        match (get(header::HOST), get(header::ORIGIN)) {
            (Ok(host), Ok(origin)) => {
                self.host_allowed(host) && self.origin_allowed(origin) && self.token_allowed(token)
            }
            _ => false,
        }
    }
}

/// Constant-time comparison: the time taken must not reveal how much of
/// a guessed token was right.
fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    a.len() == b.len() && a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

fn list_env(var: &str) -> HashSet<String> {
    std::env::var(var)
        .unwrap_or_default()
        .split(',')
        .map(|h| h.trim().to_ascii_lowercase())
        .filter(|h| !h.is_empty())
        .collect()
}

/// `[::1]:7071` -> `::1`, `computer:7071` -> `computer`, bare IPv6 kept.
fn host_header_name(host: &str) -> String {
    let host = host.trim().to_ascii_lowercase();
    if let Some(rest) = host.strip_prefix('[') {
        return rest
            .split(']')
            .next()
            .filter(|_| rest.contains(']'))
            .unwrap_or("")
            .to_string();
    }
    if host.matches(':').count() == 1 {
        return host.split(':').next().unwrap_or("").to_string();
    }
    host
}

/// Hostname of an Origin (`scheme://[user@]host[:port]`), lowercased.
fn origin_host(origin: &str) -> Option<String> {
    let (_, rest) = origin.trim().split_once("://")?;
    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    let hostport = authority.rsplit_once('@').map_or(authority, |(_, h)| h);
    let host = match hostport.strip_prefix('[') {
        Some(v6) => v6.split(']').next().unwrap_or(""),
        None => hostport.split(':').next().unwrap_or(""),
    };
    (!host.is_empty()).then(|| host.to_ascii_lowercase())
}

/// `computer` or `yourdaas-u-<slug>` (slug: `[a-z0-9][a-z0-9_-]*`).
fn is_service_host(name: &str) -> bool {
    if name == "computer" {
        return true;
    }
    let Some(slug) = name.strip_prefix("yourdaas-u-") else {
        return false;
    };
    let mut chars = slug.chars();
    matches!(chars.next(), Some(c) if c.is_ascii_lowercase() || c.is_ascii_digit())
        && chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_' || c == '-')
}

/// Middleware for the WebSocket/static ports: plain-text 403.
pub async fn text_403(
    State(guard): State<std::sync::Arc<crate::Config>>,
    req: Request,
    next: Next,
) -> Response {
    if !guard.guard.allowed(req.headers()) {
        return (StatusCode::FORBIDDEN, "forbidden origin\n").into_response();
    }
    next.run(req).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn host_names() {
        let g = Guard::with_lists(&[], &[]);
        for ok in [
            "localhost",
            "LOCALHOST:7071",
            "127.0.0.1:6080",
            "[::1]:7071",
            "::1",
            "computer:7071",
            "yourdaas-u-alice",
            "yourdaas-u-a_b-9:6080",
            "YourDaaS-U-Alice", // Host is case-insensitive
        ] {
            assert!(g.host_allowed(Some(ok)), "{ok}");
        }
        for bad in [
            "evil.example",
            "evil.example:7071",
            "computer.evil",
            "yourdaas-u-",
            "yourdaas-u-_x",
            "[::1",
            "192.168.1.10:8080",
        ] {
            assert!(!g.host_allowed(Some(bad)), "{bad}");
        }
        assert!(g.host_allowed(None));
    }

    #[test]
    fn origins() {
        let g = Guard::with_lists(&["lan.box"], &["192.168.1.10"]);
        for ok in [
            "http://localhost:5174",
            "http://127.0.0.1:6080",
            "http://[::1]:6080",
            "http://user@LocalHost",
            "http://192.168.1.10:8080",
        ] {
            assert!(g.origin_allowed(Some(ok)), "{ok}");
        }
        for bad in [
            "https://evil.example",
            "null",
            "file://",
            "localhost",
            "http://localhost.evil",
        ] {
            assert!(!g.origin_allowed(Some(bad)), "{bad}");
        }
        assert!(g.origin_allowed(None) && g.origin_allowed(Some("")));
        assert!(g.host_allowed(Some("lan.box:7071")));
    }

    #[test]
    fn agent_token() {
        let open = Guard::with_lists(&[], &[]);
        assert!(open.token_allowed(None));
        assert!(open.token_allowed(Some(b"anything")));

        let g = Guard::with_token("s3cret-token");
        assert!(g.token_allowed(Some(b"s3cret-token")));
        for bad in [
            None,
            Some(&b""[..]),
            Some(b"s3cret-toke"),
            Some(b"s3cret-tokeN"),
        ] {
            assert!(!g.token_allowed(bad), "{bad:?}");
        }

        let mut headers = HeaderMap::new();
        headers.insert(header::HOST, "yourdaas-u-bob:7071".parse().unwrap());
        assert!(!g.allowed(&headers), "service Host alone is not enough");
        headers.insert(TOKEN_HEADER, "s3cret-token".parse().unwrap());
        assert!(g.allowed(&headers));
        headers.insert(header::HOST, "evil.example".parse().unwrap());
        assert!(!g.allowed(&headers), "token does not bypass the Host check");
    }
}
