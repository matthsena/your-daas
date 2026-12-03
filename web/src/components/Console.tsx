import { useCallback, useEffect, useState } from "react";
import {
  changePassword,
  createInvite,
  createShare,
  createSnapshot,
  deleteAccount,
  ensureDesktop,
  fmtSize,
  fmtTime,
  listAudit,
  listInvites,
  listShares,
  listSnapshots,
  resetDesktop,
  restoreSnapshot,
  resumeDesktop,
  revokeShare,
  suspendDesktop,
  type AuditRow,
  type Invite,
  type Me,
  type Share,
  type Snapshot,
} from "../control";

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

export function Console({ me, onChanged, onResumed, onDeleted }: {
  me: Me;
  onChanged: () => void;
  onResumed: () => void;
  onDeleted: () => void;
}) {
  const [status, setStatus] = useState(me);
  const [snaps, setSnaps] = useState<Snapshot[]>([]);
  const [shares, setShares] = useState<Share[]>([]);
  const [audit, setAudit] = useState<AuditRow[]>([]);
  const [invites, setInvites] = useState<Invite[]>([]);
  const [inviteRequired, setInviteRequired] = useState(false);
  const [note, setNote] = useState("");
  const [shareMode, setShareMode] = useState("view");
  const [shareTtl, setShareTtl] = useState("24");
  const [shareNote, setShareNote] = useState("");
  // Kind is explicit: guessing "error" from the text misfiled server
  // errors such as "too many attempts" as success.
  const [msg, setMsg] = useState<{ text: string; error: boolean } | null>(null);
  const isAdmin = me.user.is_admin;
  const [confirmReset, setConfirmReset] = useState(false);
  const [busy, setBusy] = useState(false);
  const [pwCurrent, setPwCurrent] = useState("");
  const [pwNew, setPwNew] = useState("");
  const [pwRepeat, setPwRepeat] = useState("");
  const [delOpen, setDelOpen] = useState(false);
  const [delPassword, setDelPassword] = useState("");
  const [delCode, setDelCode] = useState("");
  const [delName, setDelName] = useState("");

  const refresh = useCallback(async () => {
    try {
      const [s1, s2, s3] = await Promise.all([listSnapshots(), listShares(), listAudit()]);
      setSnaps(s1);
      setShares(s2);
      setAudit(s3);
      if (isAdmin) {
        const inv = await listInvites().catch(() => null);
        if (inv) {
          setInvites(inv.invites);
          setInviteRequired(inv.required);
        }
      }
    } catch {
      /* control hiccup: keep stale view */
    }
  }, [isAdmin]);

  useEffect(() => {
    setStatus(me);
    void refresh();
  }, [me, refresh]);

  const run = async (fn: () => Promise<unknown>, ok?: string) => {
    setMsg(null);
    setBusy(true);
    try {
      await fn();
      if (ok) setMsg({ text: ok, error: false });
      onChanged();
    } catch (e) {
      setMsg({ text: e instanceof Error ? e.message : "failed", error: true });
    } finally {
      setBusy(false);
      void refresh();
    }
  };

  const suspended = status.container.suspended;
  const stopped = status.container.stopped;
  const quotaBytes = status.disk_quota_mb * 1024 * 1024;
  const overQuota = quotaBytes > 0 && status.disk_used_bytes > quotaBytes;

  return (
    <div className="console">
      {msg && <p className={msg.error ? "error" : "ok"}>{msg.text}</p>}

      <section>
        <h3>Desktop</h3>
        <p>
          State: <strong>{status.container.state || "none"}</strong>
          {suspended && <span className="badge"> suspended — resume to continue</span>}
        </p>
        {(status.idle_minutes > 0 || status.stop_idle_minutes > 0) && (
          <p className="muted">
            {[
              status.idle_minutes > 0 && `Auto-suspends after ${status.idle_minutes} min without input`,
              status.stop_idle_minutes > 0 &&
                `turns off after ${Math.round(status.stop_idle_minutes / 60 * 10) / 10} h (files kept, open apps close)`,
            ].filter(Boolean).join("; ")}
            .
          </p>
        )}
        {status.disk_used_bytes >= 0 && (
          <p className={overQuota ? "error" : "muted"}>
            Disk: {fmtSize(status.disk_used_bytes)}
            {quotaBytes > 0 && ` of ${fmtSize(quotaBytes)}`}
            {overQuota && " — over the quota: delete files to upload or take snapshots again"}
          </p>
        )}
        {isAdmin && status.disk_quota_mode && status.disk_quota_mode !== "off" && (
          <p className="muted">
            Disk quota mode: {status.disk_quota_mode}
            {status.disk_quota_mode === "soft" && " (host has no volume quotas: writes inside desktops are not capped)"}
          </p>
        )}
        {status.net_quota_mb > 0 && (
          <p className="muted">
            Bandwidth: {fmtSize(status.net_used_bytes)} of {status.net_quota_mb} MB
            (desktop pauses at the cap; resume resets the cycle)
          </p>
        )}
        <div className="row">
          {suspended || stopped ? (
            <button
              type="button"
              disabled={busy}
              onClick={() => void run(async () => { await resumeDesktop(); onResumed(); }, "Started — reconnecting desktop")}
            >
              {suspended ? "Resume" : "Start"}
            </button>
          ) : (
            <button type="button" disabled={busy} onClick={() => void run(suspendDesktop, "Suspended")}>
              Suspend
            </button>
          )}
          {confirmReset ? (
            <>
              <button
                type="button"
                disabled={busy}
                onClick={() => void run(resetDesktop, "Reset started — fresh boot incoming").finally(() => setConfirmReset(false))}
              >
                Confirm factory reset
              </button>
              <button type="button" onClick={() => setConfirmReset(false)}>Cancel</button>
            </>
          ) : (
            <button type="button" disabled={busy} onClick={() => setConfirmReset(true)}>
              Factory reset
            </button>
          )}
          <button
            type="button"
            disabled={busy}
            title="Recreate a missing container or volume"
            onClick={() => void run(ensureDesktop, "Desktop ensured")}
          >
            Repair
          </button>
        </div>
      </section>

      <section>
        <h3>Snapshots</h3>
        <div className="row">
          <input value={note} onChange={(e) => setNote(e.target.value)} placeholder="note (optional)" aria-label="Snapshot note" />
          <button
            type="button"
            disabled={busy}
            onClick={() => void run(async () => { await createSnapshot(note); setNote(""); }, "Snapshot saved")}
          >
            Take snapshot
          </button>
        </div>
        <ul className="list">
          {snaps.map((s) => (
            <li key={s.id}>
              <span>
                {s.name} · {fmtSize(s.size)} · {fmtTime(s.created_at)}
                {s.kind === "auto" ? " · auto" : ""}
                {s.r2 ? " · off-site copy" : ""}
                {s.note ? ` · ${s.note}` : ""}
              </span>
              <button
                type="button"
                disabled={busy}
                onClick={() => void run(() => restoreSnapshot(s.id), "Restoring — desktop will reboot into the snapshot")}
              >
                Restore
              </button>
            </li>
          ))}
          {snaps.length === 0 && <li className="muted">No snapshots yet.</li>}
        </ul>
      </section>

      <section>
        <h3>Share links</h3>
        <p className="muted">View links are enforced read-only (input is dropped by the server).</p>
        <div className="row">
          <select value={shareMode} onChange={(e) => setShareMode(e.target.value)} aria-label="Share mode">
            <option value="view">View only</option>
            <option value="control">View + control</option>
          </select>
          <input
            value={shareTtl}
            onChange={(e) => setShareTtl(e.target.value)}
            placeholder="hours"
            aria-label="Link lifetime in hours"
            inputMode="numeric"
            style={{ width: "5em" }}
          />
          <input value={shareNote} onChange={(e) => setShareNote(e.target.value)} placeholder="note" aria-label="Share note" />
          <button
            type="button"
            disabled={busy}
            onClick={() => void run(async () => {
              const out = await createShare(shareMode, Number(shareTtl) || 24, shareNote);
              setShareNote("");
              const url = `${window.location.origin}${window.location.pathname}#/s/${out.token}`;
              const ok = await copyText(url);
              setMsg({ text: ok ? `Link copied: ${url}` : `Link (copy manually): ${url}`, error: false });
            })}
          >
            Create link
          </button>
        </div>
        <ul className="list">
          {shares.map((s) => (
            <li key={s.token}>
              <span>
                {s.mode} · expires {fmtTime(s.expires_at)}{s.revoked ? " · revoked" : ""}{s.note ? ` · ${s.note}` : ""}
              </span>
              {!s.revoked && (
                <button type="button" disabled={busy} onClick={() => void run(() => revokeShare(s.token))}>
                  Revoke
                </button>
              )}
            </li>
          ))}
          {shares.length === 0 && <li className="muted">No links yet.</li>}
        </ul>
      </section>

      {isAdmin && (
        <section>
          <h3>Invites</h3>
          <p className="muted">
            {inviteRequired
              ? "Registration requires a single-use invite code."
              : "Registration is open; turn on \"Require an invite\" in Settings to gate it with these codes."}
          </p>
          <div className="row">
            <button
              type="button"
              disabled={busy}
              onClick={() => void run(async () => {
                const out = await createInvite();
                const ok = await copyText(out.code);
                setMsg({ text: ok ? `Invite copied: ${out.code}` : `Invite (copy manually): ${out.code}`, error: false });
              })}
            >
              New invite
            </button>
          </div>
          <ul className="list">
            {invites.map((i) => (
              <li key={i.code}>
                <span>{i.code} · {i.used_by ? `used by #${i.used_by}` : "available"}</span>
              </li>
            ))}
            {invites.length === 0 && <li className="muted">No invites yet.</li>}
          </ul>
        </section>
      )}

      <section>
        <h3>Account</h3>
        <form
          className="row"
          onSubmit={(e) => {
            e.preventDefault();
            if (pwNew !== pwRepeat) {
              setMsg({ text: "The new passwords do not match", error: true });
              return;
            }
            void run(async () => {
              await changePassword(pwCurrent, pwNew);
              setPwCurrent("");
              setPwNew("");
              setPwRepeat("");
            }, "Password changed — other sessions were signed out");
          }}
        >
          <input type="password" autoComplete="current-password" value={pwCurrent}
            onChange={(e) => setPwCurrent(e.target.value)} placeholder="current password" aria-label="Current password" />
          <input type="password" autoComplete="new-password" value={pwNew}
            onChange={(e) => setPwNew(e.target.value)} placeholder="new password (8+)" aria-label="New password" />
          <input type="password" autoComplete="new-password" value={pwRepeat}
            onChange={(e) => setPwRepeat(e.target.value)} placeholder="repeat new password" aria-label="Repeat new password" />
          <button type="submit" disabled={busy || !pwCurrent || pwNew.length < 8}>
            Change password
          </button>
        </form>
        {delOpen ? (
          <form
            className="row"
            onSubmit={(e) => {
              e.preventDefault();
              void run(async () => {
                await deleteAccount(delPassword, delCode);
                onDeleted();
              });
            }}
          >
            <p className="error">
              Deletes your desktop, every file in it and every snapshot, for good.
              Type your username to confirm.
            </p>
            <input value={delName} onChange={(e) => setDelName(e.target.value)}
              placeholder={status.user.username} aria-label="Username to confirm" />
            <input type="password" autoComplete="current-password" value={delPassword}
              onChange={(e) => setDelPassword(e.target.value)} placeholder="password" aria-label="Password" />
            <input value={delCode} onChange={(e) => setDelCode(e.target.value)} placeholder="6-digit code"
              aria-label="Authenticator code" inputMode="numeric" autoComplete="one-time-code" />
            <button type="submit" className="danger"
              disabled={busy || delName !== status.user.username || !delPassword || delCode.length < 6}>
              Delete my account
            </button>
            <button type="button" onClick={() => setDelOpen(false)}>Cancel</button>
          </form>
        ) : (
          <div className="row">
            <button type="button" className="danger" disabled={busy} onClick={() => setDelOpen(true)}>
              Delete account…
            </button>
          </div>
        )}
      </section>

      <section>
        <h3>Activity</h3>
        <ul className="list audit">
          {audit.map((a) => (
            <li key={a.id}>
              <span>{fmtTime(a.created_at)} · {a.actor_name} · {a.action}{a.target ? ` · ${a.target}` : ""}</span>
            </li>
          ))}
          {audit.length === 0 && <li className="muted">Nothing yet.</li>}
        </ul>
      </section>
    </div>
  );
}
