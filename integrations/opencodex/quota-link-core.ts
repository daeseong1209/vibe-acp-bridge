/** Display-only account link. No credentials, inference, or routing-cache writes. */
export interface QuotaLink {
  version: 1;
  targetBaseUrl: string;
  targetKeyId: string;
  sourceKeyId: string;
}

interface Provider {
  baseUrl: string;
  adapter: string;
  authMode?: string;
  disabled?: boolean;
}
interface Key {
  id: string;
  disabled?: boolean;
}
interface Roster { activeId: string | null; keys: Key[] }
interface QuotaRow {
  keyId: string;
  quota: unknown;
  unavailable?: true;
  readAt?: number;
  isCurrent: () => boolean;
}
export interface LinkDependencies {
  providers: Record<string, Provider>;
  readLink: () => unknown;
  listKeys: (name: string) => Roster;
  readSource: (force: boolean) => Promise<QuotaRow[]>;
}

export function parseLink(value: unknown): QuotaLink | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const v = value as Record<string, unknown>;
  if (v.version !== 1 || typeof v.targetBaseUrl !== "string"
    || typeof v.targetKeyId !== "string" || typeof v.sourceKeyId !== "string"
    || !/^[a-f0-9]{8,64}$/.test(v.targetKeyId) || !/^[a-f0-9]{8,64}$/.test(v.sourceKeyId)) return null;
  try {
    const url = new URL(v.targetBaseUrl);
    if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || !url.port
      || url.username || url.password || url.search || url.hash || url.pathname !== "/v1") return null;
  } catch { return null; }
  return { version: 1, targetBaseUrl: v.targetBaseUrl, targetKeyId: v.targetKeyId, sourceKeyId: v.sourceKeyId };
}

function snapshot(deps: LinkDependencies) {
  const link = parseLink(deps.readLink());
  const target = deps.providers["vibe-acp"];
  const source = deps.providers["mistral"];
  if (!link || !target || !source || target.disabled || source.disabled
    || target.adapter !== "openai-chat" || target.baseUrl !== link.targetBaseUrl
    || (target.authMode ?? "key") !== "key" || (source.authMode ?? "key") !== "key"
    || !["https://api.mistral.ai", "https://api.mistral.ai/v1"].includes(source.baseUrl.replace(/\/$/, ""))) return null;
  const roster = deps.listKeys("vibe-acp");
  const targetKey = roster.keys.find(key => key.id === link.targetKeyId && !key.disabled);
  const sourceKey = deps.listKeys("mistral").keys.find(key => key.id === link.sourceKeyId && !key.disabled);
  return targetKey && sourceKey ? { link, roster } : null;
}

export async function linkedQuotaKeys(name: string, query: URLSearchParams, deps: LinkDependencies) {
  if (name !== "vibe-acp") return null;
  const initial = snapshot(deps);
  if (!initial) return null;
  let rows: QuotaRow[] = [];
  const read = query.get("quota") === "1";
  if (read) {
    try { rows = await deps.readSource(query.get("refresh") === "1"); }
    catch { /* Explicit unavailable below; never invent a zero balance. */ }
  }
  const current = snapshot(deps);
  if (!current || JSON.stringify(current.link) !== JSON.stringify(initial.link)) return null;
  const row = rows.find(item => item.keyId === current.link.sourceKeyId);
  return {
    activeId: current.roster.activeId,
    keys: current.roster.keys.map(key => {
      if (key.id !== current.link.targetKeyId) {
        return { ...key, quotaMode: "unsupported", quotaUnknownReason: "no_balance_source" };
      }
      const base = { ...key, quotaMode: "probe" };
      if (!read) return base;
      if (!row || !row.isCurrent()) {
        return { ...base, quota: null, quotaUnavailable: true, quotaUnknownReason: "not_read" };
      }
      const reason = row.unavailable ? "read_failed" : row.quota === null ? "not_reported" : undefined;
      return {
        ...base, quota: row.quota, quotaUnavailable: row.unavailable === true,
        ...(row.readAt !== undefined ? { quotaReadAt: row.readAt } : {}),
        ...(reason ? { quotaUnknownReason: reason } : {}),
      };
    }),
  };
}

/** Dashboard overview projection only; never written into provider/routing caches. */
export async function linkedQuotaReport(force: boolean, deps: LinkDependencies) {
  const initial = snapshot(deps);
  if (!initial || initial.roster.activeId !== initial.link.targetKeyId) return null;
  const query = new URLSearchParams({ quota: "1", ...(force ? { refresh: "1" } : {}) });
  const result = await linkedQuotaKeys("vibe-acp", query, deps);
  const current = snapshot(deps);
  if (!current || JSON.stringify(current.link) !== JSON.stringify(initial.link)
    || current.roster.activeId !== current.link.targetKeyId) return null;
  const row = result?.keys.find(key => key.id === current.link.targetKeyId);
  if (!row || !("quota" in row) || !row.quota || ("quotaUnavailable" in row && row.quotaUnavailable)) return null;
  const quota = row.quota as Record<string, unknown>;
  if (typeof quota.updatedAt !== "number" || !Number.isFinite(quota.updatedAt)) return null;
  return {
    provider: "vibe-acp", label: "Vibe ACP", source: "Mistral account (linked)",
    quota, updatedAt: quota.updatedAt,
  };
}
