//! yourdaas-agent: the computer's own services in one process.
//!
//! | port | service                                                     |
//! |------|-------------------------------------------------------------|
//! | 6080 | noVNC static files + WebSocket ↔ VNC relay (was websockify) |
//! | 7071 | file API, clipboard and audio-device bridge (was file-api)  |
//! | 7072 | audio bridge: `/out` speaker stream, `/mic` mic injection   |
//! | 7073 | webcam bridge: `/cam` → v4l2loopback                        |
//!
//! None of these has user auth of its own: they listen inside the
//! container's network namespace (published on host loopback in the local
//! stack, never in production), every request must pass the Host/Origin
//! guard and, when the control plane set `YD_AGENT_TOKEN`, carry that
//! desktop's secret (see `guard.rs`).

mod files;
mod guard;
mod media;
mod server;
mod util;
mod vnc;

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use tokio::net::TcpListener;

pub struct Config {
    pub home: PathBuf,
    pub home_quota: u64,
    pub guard: guard::Guard,
    pub vnc_target: String,
    pub novnc_root: PathBuf,
    pub video_device: PathBuf,
    pub out_source: String,
    pub mic_sink: String,
    pub display: String,
}

impl Config {
    fn from_env() -> Self {
        Config {
            home: PathBuf::from(env_or("HOME", "/home/user")),
            home_quota: env_or("YD_HOME_QUOTA_BYTES", "0")
                .trim()
                .parse()
                .unwrap_or(0),
            guard: guard::Guard::from_env(),
            vnc_target: env_or("YD_VNC_TARGET", "127.0.0.1:5900"),
            novnc_root: PathBuf::from(env_or("YD_NOVNC_ROOT", "/usr/share/novnc")),
            video_device: PathBuf::from(env_or("YD_VIDEO_DEVICE", "/dev/video0")),
            out_source: env_or("YD_OUT", "yd_out.monitor"),
            mic_sink: env_or("YD_MIC", "yd_mic"),
            display: env_or("DISPLAY", ":1"),
        }
    }
}

fn env_or(name: &str, default: &str) -> String {
    match std::env::var(name) {
        Ok(v) if !v.is_empty() => v,
        _ => default.to_string(),
    }
}

fn main() {
    // Two workers are plenty for one desktop's traffic; blocking work
    // (hashing, tarballs, directory walks) goes to the blocking pool.
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .max_blocking_threads(32)
        .thread_keep_alive(Duration::from_secs(10))
        .enable_all()
        .build()
        .expect("tokio runtime");
    rt.block_on(run());
}

async fn run() {
    let cfg = Arc::new(Config::from_env());
    let state = files::State::new(cfg.clone());
    let bind = env_or("YD_BIND", "0.0.0.0");

    let services = [
        ("vnc", "YD_VNC_PORT", "6080", vnc::router(cfg.clone())),
        ("file-api", "YD_FILE_API_PORT", "7071", files::router(state)),
        (
            "audio",
            "YD_AUDIO_PORT",
            "7072",
            media::audio_router(cfg.clone()),
        ),
        (
            "video",
            "YD_VIDEO_PORT",
            "7073",
            media::video_router(cfg.clone()),
        ),
    ];
    for (name, var, default_port, app) in services {
        let addr = format!("{bind}:{}", env_or(var, default_port));
        let listener = match TcpListener::bind(&addr).await {
            Ok(l) => l,
            Err(e) => {
                eprintln!("yourdaas-agent: {name}: cannot listen on {addr}: {e}");
                std::process::exit(1);
            }
        };
        let local = listener.local_addr().map(|a| a.to_string()).unwrap_or(addr);
        eprintln!("yourdaas-agent: {name} listening on {local}");
        tokio::spawn(server::serve(listener, app));
    }

    let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        .expect("SIGTERM handler");
    tokio::select! {
        _ = tokio::signal::ctrl_c() => {}
        _ = term.recv() => {}
    }
}
