import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import {
  backupNow,
  fmtTime,
  getSettings,
  saveSettings,
  SettingsError,
  testR2,
  type SettingField,
  type SettingsPayload,
  type SettingValue,
} from "../control";

// Admin settings: values saved here win over the server's .env and apply
// without a restart. Secrets are write-only: the server only says whether
// one is set.

type Draft = Record<string, string | boolean>;

function initialDraft(data: SettingsPayload): Draft {
  const out: Draft = {};
  for (const f of data.fields) {
    if (f.type === "secret") out[f.key] = "";
    else if (f.type === "bool") out[f.key] = Boolean(f.value);
    else out[f.key] = f.value === null ? "" : String(f.value);
  }
  return out;
}

function shown(v: SettingValue | null): string {
  if (v === true) return "on";
  if (v === false) return "off";
  if (v === null || v === "") return "empty";
  return String(v);
}

const APPLIES: Record<SettingField["applies"], string> = {
  now: "",
  next_start: "Applies when each desktop next starts.",
  new_sessions: "Applies to new sign-ins.",
};

export function Settings({ onSaved }: { onSaved: () => void }) {
  const [data, setData] = useState<SettingsPayload | null>(null);
  const [draft, setDraft] = useState<Draft>({});
  const [reset, setReset] = useState<Set<string>>(new Set());
  const [clear, setClear] = useState<Set<string>>(new Set());
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ text: string; error: boolean } | null>(null);
  const [badField, setBadField] = useState<string | null>(null);

  const apply = useCallback((out: SettingsPayload) => {
    setData(out);
    setDraft(initialDraft(out));
    setReset(new Set());
    setClear(new Set());
  }, []);

  const load = useCallback(async () => {
    try {
      apply(await getSettings());
    } catch (e) {
      setMsg({ text: e instanceof Error ? e.message : "failed to load settings", error: true });
    }
  }, [apply]);

  useEffect(() => {
    void load();
  }, [load]);

  const changes = useMemo(() => {
    const out: Record<string, SettingValue> = {};
    if (!data) return out;
    for (const f of data.fields) {
      if (reset.has(f.key)) continue;
      const d = draft[f.key];
      if (f.type === "secret") {
        if (clear.has(f.key)) out[f.key] = "";
        else if (typeof d === "string" && d !== "") out[f.key] = d;
      } else if (f.type === "bool") {
        if (d !== Boolean(f.value)) out[f.key] = Boolean(d);
      } else if (typeof d === "string" && d.trim() !== String(f.value ?? "")) {
        out[f.key] = d.trim();
      }
    }
    return out;
  }, [data, draft, reset, clear]);

  const dirty = Object.keys(changes).length > 0 || reset.size > 0;

  const action = async (fn: () => Promise<string>) => {
    setMsg(null);
    setBusy(true);
    try {
      setMsg({ text: await fn(), error: false });
    } catch (e) {
      setMsg({ text: e instanceof Error ? e.message : "failed", error: true });
    } finally {
      setBusy(false);
      void getSettings().then((out) => setData(out)).catch(() => undefined);
    }
  };

  const save = async () => {
    if (!data) return;
    setMsg(null);
    setBadField(null);
    setBusy(true);
    try {
      const nextStart = data.fields.some(
        (f) => f.applies === "next_start" && (f.key in changes || reset.has(f.key)),
      );
      apply(await saveSettings(password, changes, [...reset]));
      setPassword("");
      setMsg({
        text: nextStart
          ? "Saved. Desktop limits apply when each desktop next starts."
          : "Saved and applied.",
        error: false,
      });
      onSaved();
    } catch (e) {
      if (e instanceof SettingsError && e.field) setBadField(e.field);
      setMsg({ text: e instanceof Error ? e.message : "failed", error: true });
    } finally {
      setBusy(false);
    }
  };

  if (!data) {
    return <div className="console">{msg ? <p className="error">{msg.text}</p> : <p className="muted">Loading…</p>}</div>;
  }

  const st = data.status;
  const lastBackup = st.last_db_backup;

  const field = (f: SettingField) => {
    const id = `setting-${f.key}`;
    const isReset = reset.has(f.key);
    const set = (v: string | boolean) => setDraft((d) => ({ ...d, [f.key]: v }));
    let input: ReactNode;
    if (f.type === "bool") {
      input = (
        <label className="check">
          <input id={id} type="checkbox" checked={Boolean(draft[f.key])} disabled={isReset}
            onChange={(e) => set(e.target.checked)} />
          {draft[f.key] ? "On" : "Off"}
        </label>
      );
    } else if (f.type === "secret") {
      input = (
        <div className="row">
          <input id={id} type="password" autoComplete="new-password" value={String(draft[f.key] ?? "")}
            disabled={isReset || clear.has(f.key)}
            placeholder={f.is_set ? "set — type to replace" : "not set"}
            onChange={(e) => set(e.target.value)} />
          {f.is_set && (
            <label className="check">
              <input type="checkbox" checked={clear.has(f.key)} disabled={isReset}
                onChange={(e) => setClear((c) => {
                  const n = new Set(c);
                  if (e.target.checked) n.add(f.key);
                  else n.delete(f.key);
                  return n;
                })} />
              Clear
            </label>
          )}
        </div>
      );
    } else {
      input = (
        <input id={id} value={String(draft[f.key] ?? "")} disabled={isReset}
          inputMode={f.type === "int" || f.type === "float" ? "decimal" : undefined}
          onChange={(e) => set(e.target.value)} />
      );
    }
    const def = f.type === "secret" ? (f.default_set ? "set" : "not set") : shown(f.default);
    return (
      <div key={f.key} className={badField === f.key ? "setting invalid" : "setting"}>
        <label htmlFor={id} className="setting-label">
          {f.label}
          {f.unit && <span className="muted"> ({f.unit})</span>}
          {f.saved && !isReset && <span className="badge">set here</span>}
        </label>
        {input}
        <p className="muted tiny">
          {[f.help, APPLIES[f.applies]].filter(Boolean).join(" ")}
          {" "}Server default ({f.env}): {def}.
          {f.saved && (
            <>
              {" "}
              <button type="button" className="link" onClick={() => setReset((r) => {
                const n = new Set(r);
                if (n.has(f.key)) n.delete(f.key);
                else n.add(f.key);
                return n;
              })}>
                {isReset ? "Undo" : "Use server default"}
              </button>
            </>
          )}
        </p>
      </div>
    );
  };

  return (
    <div className="console settings">
      <section>
        <h3>Status</h3>
        <ul className="list">
          <li>
            <span>Off-site copies (R2): {st.r2_configured ? "configured" : "not configured"}</span>
            <button type="button" disabled={busy || !st.r2_configured}
              onClick={() => void action(async () => `R2 works (write, read, delete in ${(await testR2()).ms} ms)`)}>
              Test R2
            </button>
          </li>
          <li>
            <span>
              Database copy: {st.db_backup_enabled ? "on" : "off (needs R2 and the backup passphrase)"}
              {lastBackup.at !== null &&
                ` · last ${lastBackup.ok ? "succeeded" : "failed"} ${fmtTime(lastBackup.at)}`}
              {lastBackup.ok === false && lastBackup.error && ` (${lastBackup.error})`}
            </span>
            <button type="button" disabled={busy || !st.db_backup_enabled}
              onClick={() => void action(async () => { await backupNow(); return "Database copied to R2"; })}>
              Back up now
            </button>
          </li>
          <li>
            <span>
              Disk quota mode: {st.disk_quota_mode}
              {st.disk_quota_mode === "soft" && " (no volume quotas on this host: see deploy/VPS.md)"}
            </span>
          </li>
          {st.old_passphrases > 0 && (
            <li>
              <span>
                {st.old_passphrases} earlier backup passphrase{st.old_passphrases > 1 ? "s" : ""} kept
                for restoring older snapshots
              </span>
            </li>
          )}
        </ul>
      </section>

      {data.groups.map((g) => (
        <section key={g.key}>
          <h3>{g.label}</h3>
          {data.fields.filter((f) => f.group === g.key).map(field)}
        </section>
      ))}

      <section>
        <h3>Server (set in .env)</h3>
        <p className="muted">
          These need a change in .env and a restart of control: changing them under running desktops could
          lock you out or strand them.
        </p>
        <ul className="list">
          {data.server.map((s) => (
            <li key={s.env}>
              <span>{s.label} ({s.env})</span>
              <span className="muted">{s.value}</span>
            </li>
          ))}
        </ul>
      </section>

      <form
        className="save-bar"
        onSubmit={(e) => {
          e.preventDefault();
          void save();
        }}
      >
        {msg && <p className={msg.error ? "error" : "ok"}>{msg.text}</p>}
        <input type="password" autoComplete="current-password" value={password}
          onChange={(e) => setPassword(e.target.value)} placeholder="your password"
          aria-label="Your password, to save" />
        <button type="submit" disabled={busy || !dirty || !password}>Save</button>
        <button type="button" disabled={busy || !dirty} onClick={() => {
          apply(data);
          setBadField(null);
          setMsg(null);
        }}>
          Discard
        </button>
      </form>
    </div>
  );
}
