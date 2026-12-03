import { useCallback, useEffect, useRef, useState } from "react";
import { DesktopViewer } from "./components/DesktopViewer";
import { FileManager } from "./components/FileManager";
import { SoundToggle } from "./components/SoundToggle";
import { WebcamToggle } from "./components/WebcamToggle";
import { Login } from "./components/Login";
import { Console } from "./components/Console";
import { Settings } from "./components/Settings";
import { ShareView } from "./components/ShareView";
import { fetchMe, controlAlive, ensureDesktop, heartbeat, logout, type Me } from "./control";
import { setCtlBase as setApiBase } from "./api";

function shareToken(): string | null {
  const m = window.location.hash.match(/^#\/s\/([A-Za-z0-9_]+)/);
  return m ? m[1] : null;
}

export function App() {
  const [route, setRoute] = useState(window.location.hash);
  const [mode, setMode] = useState<"loading" | "legacy" | "login" | "console">("loading");
  const [me, setMe] = useState<Me | null>(null);
  const [menuOpen, setMenuOpen] = useState(false);
  const [viewOnly, setViewOnly] = useState(false);
  const [nonce, setNonce] = useState(0);
  const [filesOpen, setFilesOpen] = useState(false);
  const [sessionOpen, setSessionOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [booting, setBooting] = useState(false);
  const [bootError, setBootError] = useState<string | null>(null);
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const bootingRef = useRef(false);

  // Suspended (paused) or stopped desktops: start them and wait for the
  // screen. A cold start takes a few seconds; the server waits for the
  // desktop's VNC server, "starting" just means keep waiting.
  const startDesktop = useCallback(async () => {
    if (bootingRef.current) return;
    bootingRef.current = true;
    setBooting(true);
    setBootError(null);
    try {
      let state = "";
      for (let i = 0; i < 4 && state !== "running"; i++) {
        state = (await ensureDesktop()).state;
      }
      const out = await fetchMe();
      setMe(out);
      setNonce((n) => n + 1);
      if (state !== "running") setBootError("The desktop is taking longer than usual to start.");
    } catch (e) {
      setBootError(e instanceof Error ? e.message : "could not start the desktop");
    } finally {
      bootingRef.current = false;
      setBooting(false);
    }
  }, []);

  // autoStart: opening the app (or signing in) starts the desktop; later
  // refreshes (after Suspend, on returning to the tab) only show its state.
  const refreshMe = useCallback(async (autoStart = false) => {
    try {
      const out = await fetchMe();
      setApiBase(out.base);
      setMe(out);
      setMode("console");
      if (autoStart && out.container.state !== "running") void startDesktop();
    } catch {
      setMode("login");
    }
  }, [startDesktop]);

  useEffect(() => {
    const onHash = () => setRoute(window.location.hash);
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  useEffect(() => {
    if (shareToken()) return; // share view needs no session
    let live = true;
    controlAlive().then((ok) => {
      if (!live) return;
      if (!ok) {
        setMode("legacy"); // single-user stack without control plane
        return;
      }
      void refreshMe(true);
    });
    return () => { live = false; };
  }, [refreshMe, route]);

  // Back to the tab after a while: the desktop may have been suspended or
  // stopped for inactivity meanwhile. Show it, rather than a dead viewer.
  useEffect(() => {
    if (mode !== "console") return;
    let last = 0;
    const check = () => {
      if (document.visibilityState !== "visible" || Date.now() - last < 15000) return;
      last = Date.now();
      void refreshMe();
    };
    window.addEventListener("focus", check);
    document.addEventListener("visibilitychange", check);
    return () => {
      window.removeEventListener("focus", check);
      document.removeEventListener("visibilitychange", check);
    };
  }, [mode, refreshMe]);

  // Heartbeat on genuine input (drives idle auto-suspend). Throttled.
  useEffect(() => {
    if (mode !== "console") return;
    let last = 0;
    const beat = () => {
      const now = Date.now();
      if (now - last < 60000) return;
      last = now;
      void heartbeat();
    };
    window.addEventListener("pointerdown", beat);
    window.addEventListener("keydown", beat);
    return () => {
      window.removeEventListener("pointerdown", beat);
      window.removeEventListener("keydown", beat);
    };
  }, [mode]);

  const token = shareToken();
  if (token) return <ShareView token={token} />;

  if (mode === "loading") {
    return (
      <main className="auth-wrap">
        <section className="panel auth-panel"><p className="muted">Loading…</p></section>
      </main>
    );
  }
  if (mode === "login") {
    return <Login onDone={() => void refreshMe(true)} />;
  }

  const fullscreen = () => {
    const el = wrapRef.current;
    if (!el) return;
    if (document.fullscreenElement) {
      void document.exitFullscreen().catch(() => undefined);
    } else {
      void el.requestFullscreen().catch(() => undefined);
    }
  };

  return (
    <div className="layout">
      <aside className={menuOpen ? "side open" : "side"} aria-label="Command menu">
        <button
          type="button"
          className="menu-toggle"
          aria-expanded={menuOpen}
          aria-label={menuOpen ? "Collapse menu" : "Expand menu"}
          onClick={() => setMenuOpen((v) => !v)}
        >
          {menuOpen ? "✕" : "☰"}
        </button>
        <div className="menu">
          <label className="check">
            <input
              type="checkbox"
              checked={viewOnly}
              onChange={(e) => setViewOnly(e.target.checked)}
            />
            View only
          </label>
          <button
            type="button"
            onClick={() => {
              if (me && me.container.state !== "running") void startDesktop();
              else setNonce((n) => n + 1);
            }}
          >
            Reconnect
          </button>
          <button type="button" onClick={fullscreen}>
            Fullscreen
          </button>
          <SoundToggle />
          <WebcamToggle />
          <button type="button" onClick={() => setFilesOpen(true)}>
            Files
          </button>
          {mode === "console" && (
            <>
              <button type="button" onClick={() => { setSettingsOpen(false); setSessionOpen(true); }}>
                Session
              </button>
              {me?.user.is_admin && (
                <button type="button" onClick={() => { setSessionOpen(false); setSettingsOpen(true); }}>
                  Settings
                </button>
              )}
              <button
                type="button"
                onClick={() => void logout().then(() => {
                  setApiBase("");
                  setMe(null);
                  setMode("login");
                })}
              >
                Sign out{me ? ` (${me.user.username})` : ""}
              </button>
            </>
          )}
        </div>
      </aside>

      <main className="stage">
        {me && (booting || me.container.state !== "running") ? (
          <div className="boot" role="status">
            <section className="panel auth-panel">
              {booting ? (
                <p>Starting your desktop…</p>
              ) : (
                <>
                  <p>
                    {me.container.suspended
                      ? "Your desktop is suspended."
                      : "Your desktop is turned off. Your files are kept; it starts in a few seconds."}
                  </p>
                  <button type="button" onClick={() => void startDesktop()}>
                    Start desktop
                  </button>
                </>
              )}
              {bootError && <p className="error">{bootError}</p>}
            </section>
          </div>
        ) : (
          <DesktopViewer viewOnly={viewOnly} nonce={nonce} wrapRef={wrapRef} base={me?.base ?? ""} />
        )}
      </main>

      {filesOpen && (
        <div className="drawer" role="dialog" aria-label="Files">
          <div className="drawer-head">
            <strong>Files</strong>
            <button type="button" onClick={() => setFilesOpen(false)} aria-label="Close files">
              ✕
            </button>
          </div>
          <FileManager />
        </div>
      )}

      {settingsOpen && me?.user.is_admin && (
        <div className="drawer" role="dialog" aria-label="Settings">
          <div className="drawer-head">
            <strong>Settings</strong>
            <button type="button" onClick={() => setSettingsOpen(false)} aria-label="Close settings">
              ✕
            </button>
          </div>
          <Settings onSaved={() => void refreshMe()} />
        </div>
      )}

      {sessionOpen && me && (
        <div className="drawer" role="dialog" aria-label="Session">
          <div className="drawer-head">
            <strong>Session</strong>
            <button type="button" onClick={() => setSessionOpen(false)} aria-label="Close session">
              ✕
            </button>
          </div>
          <Console
            me={me}
            onChanged={() => void refreshMe()}
            onDeleted={() => {
              setSessionOpen(false);
              setApiBase("");
              setMe(null);
              setMode("login");
            }}
            onResumed={() => {
              setSessionOpen(false);
              setTimeout(() => setNonce((n) => n + 1), 1500);
            }}
          />
        </div>
      )}
    </div>
  );
}
