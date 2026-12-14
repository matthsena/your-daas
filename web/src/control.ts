// Control-plane client (/c/api/*, same origin via nginx). Throws Error(message)
// with the server's {error} when present.

async function ctlJson<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error((body as { error?: string }).error ?? `HTTP ${res.status}`);
  }
  return res.json() as Promise<T>;
}

async function post(path: string, body?: unknown): Promise<Response> {
  return fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

export interface Me {
  user: { id: number; username: string; is_admin: boolean };
  container: { name: string | null; state: string; suspended: boolean; stopped: boolean };
  base: string;
  idle_minutes: number;
  stop_idle_minutes: number;
  net_used_bytes: number;
  net_quota_mb: number;
  disk_used_bytes: number; // -1: not measured yet
  disk_quota_mb: number;
  disk_quota_mode?: "off" | "hard" | "soft" | "unknown"; // admins only
}

export async function fetchMe(): Promise<Me> {
  return ctlJson(await fetch("/c/api/me"));
}

export async function controlAlive(): Promise<boolean> {
  try {
    const signal =
      typeof AbortSignal.timeout === "function" ? AbortSignal.timeout(5000) : undefined;
    const res = await fetch("/c/api/health", { signal });
    return res.ok;
  } catch {
    return false;
  }
}

export async function register(username: string, password: string, invite = ""): Promise<{
  username: string;
  totp_secret: string;
  otpauth_url: string;
  container_state: string;
}> {
  return ctlJson(await post("/c/api/users/register", { username, password, invite }));
}

export interface Invite {
  code: string;
  used_by: number | null;
  created_at: number;
  used_at: number | null;
}

export async function listInvites(): Promise<{ invites: Invite[]; required: boolean }> {
  return ctlJson(await fetch("/c/api/invites"));
}

export async function createInvite(): Promise<{ code: string }> {
  return ctlJson(await post("/c/api/invites"));
}

export async function loginStep1(username: string, password: string): Promise<{ ticket: string }> {
  const res = await post("/c/api/session", { username, password });
  const out = (await ctlJson(res)) as { need_totp?: boolean; ticket?: string };
  if (!out.ticket) throw new Error("unexpected login response");
  return { ticket: out.ticket };
}

export async function loginStep2(ticket: string, code: string): Promise<void> {
  await ctlJson(await post("/c/api/session/totp", { ticket, code }));
}

export async function logout(): Promise<void> {
  await post("/c/api/session/logout").catch(() => undefined);
}

export async function heartbeat(): Promise<void> {
  await post("/c/api/heartbeat", {}).catch(() => undefined);
}

export async function suspendDesktop(): Promise<{ state: string }> {
  return ctlJson(await post("/c/api/session/suspend"));
}

export async function resumeDesktop(): Promise<{ state: string }> {
  return ctlJson(await post("/c/api/session/resume"));
}

// Starts a suspended or stopped desktop and waits (server side, up to
// BOOT_TIMEOUT_SEC) for its screen; "starting" means still booting.
export async function ensureDesktop(): Promise<{ state: string }> {
  return ctlJson(await post("/c/api/session/ensure"));
}

export async function changePassword(current_password: string, new_password: string): Promise<void> {
  await ctlJson(await post("/c/api/me/password", { current_password, new_password }));
}

// Removes the desktop, its home and every snapshot (here and in R2).
export async function deleteAccount(password: string, code: string): Promise<void> {
  await ctlJson(await post("/c/api/me/delete", { password, code }));
}

export async function resetDesktop(): Promise<void> {
  await ctlJson(await post("/c/api/reset"));
}

export interface Snapshot {
  id: number;
  name: string;
  size: number;
  created_at: number;
  note: string;
  kind: "manual" | "auto";
  r2: number; // 1: also stored off-host (R2)
}

export async function listSnapshots(): Promise<Snapshot[]> {
  const out = (await ctlJson(await fetch("/c/api/snapshots"))) as { snapshots: Snapshot[] };
  return out.snapshots;
}

export async function createSnapshot(note: string): Promise<Snapshot> {
  return ctlJson(await post("/c/api/snapshots", { note }));
}

export async function restoreSnapshot(id: number): Promise<void> {
  await ctlJson(await post(`/c/api/snapshots/${id}/restore`));
}

export interface Share {
  token: string;
  mode: string;
  note: string;
  created_at: number;
  expires_at: number;
  revoked: number;
}

export async function listShares(): Promise<Share[]> {
  const out = (await ctlJson(await fetch("/c/api/shares"))) as { shares: Share[] };
  return out.shares;
}

export async function createShare(mode: string, ttl_hours: number, note: string): Promise<Share & { url: string; expires_at: number }> {
  return ctlJson(await post("/c/api/shares", { mode, ttl_hours, note }));
}

export async function revokeShare(token: string): Promise<void> {
  const res = await fetch(`/c/api/shares/${encodeURIComponent(token)}`, { method: "DELETE" });
  await ctlJson(res);
}

export interface ShareResolve {
  mode: string;
  base: string;
  expires_at: number;
  owner: string;
}

export async function resolveShare(token: string): Promise<ShareResolve> {
  return ctlJson(await fetch(`/c/api/shares/${encodeURIComponent(token)}`));
}

export interface AuditRow {
  id: number;
  actor_name: string;
  action: string;
  target: string;
  ip: string;
  created_at: number;
}

export async function listAudit(all = false): Promise<AuditRow[]> {
  const out = (await ctlJson(
    await fetch(`/c/api/audit?limit=100${all ? "&all=1" : ""}`),
  )) as { audit: AuditRow[] };
  return out.audit;
}

export function fmtSize(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`;
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`;
}

export function fmtTime(ts: number): string {
  return new Date(ts * 1000).toLocaleString();
}

// ---------- admin settings ----------

export type SettingValue = number | string | boolean;

export interface SettingField {
  key: string;
  group: string;
  env: string;
  type: "bool" | "int" | "float" | "str" | "size" | "secret";
  label: string;
  help: string;
  applies: "now" | "next_start" | "new_sessions";
  min: number | null;
  max: number | null;
  min_on: number | null;
  unit: string;
  value: SettingValue | null; // null for secrets: they never leave the server
  default: SettingValue | null;
  is_set?: boolean; // secrets
  default_set?: boolean; // secrets
  saved: boolean; // overridden on this screen (else the server default)
  updated_at: number | null;
  updated_by: string | null;
}

export interface SettingsPayload {
  groups: { key: string; label: string }[];
  fields: SettingField[];
  server: { label: string; env: string; value: string }[];
  status: {
    r2_configured: boolean;
    db_backup_enabled: boolean;
    disk_quota_mode: string;
    last_db_backup: { at: number | null; ok: boolean | null; error: string };
    old_passphrases: number;
  };
}

export class SettingsError extends Error {
  field?: string;
  constructor(message: string, field?: string) {
    super(message);
    this.field = field;
  }
}

export async function getSettings(): Promise<SettingsPayload> {
  return ctlJson(await fetch("/c/api/settings"));
}

export async function saveSettings(
  password: string,
  changes: Record<string, SettingValue>,
  reset: string[],
): Promise<SettingsPayload> {
  const res = await post("/c/api/settings", { password, changes, reset });
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { error?: string; field?: string };
    throw new SettingsError(body.error ?? `HTTP ${res.status}`, body.field);
  }
  return res.json() as Promise<SettingsPayload>;
}

export async function testR2(): Promise<{ ok: boolean; ms: number }> {
  return ctlJson(await post("/c/api/settings/r2-test"));
}

export async function backupNow(): Promise<{ ok: boolean; at: number }> {
  return ctlJson(await post("/c/api/settings/backup-now"));
}
