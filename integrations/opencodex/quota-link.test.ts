import { describe, expect, test } from "bun:test";
import { linkedQuotaKeys, linkedQuotaReport, parseLink, type LinkDependencies } from "./quota-link-core";

function fixture() {
  let link: unknown = { version: 1, targetBaseUrl: "http://127.0.0.1:8766/v1", targetKeyId: "11111111", sourceKeyId: "22222222" };
  let reads = 0;
  let force = false;
  let current = true;
  const quota = { customWindows: [{ label: "Vibe budget", percent: 0.0234 }], updatedAt: 1234 };
  const rosters = {
    "vibe-acp": { activeId: "11111111", keys: [{ id: "11111111", masked: "bridge****", label: "Local bridge" }] },
    mistral: { activeId: "22222222", keys: [{ id: "22222222", masked: "provider****" }] },
  };
  const deps: LinkDependencies = {
    providers: {
      "vibe-acp": { baseUrl: "http://127.0.0.1:8766/v1", adapter: "openai-chat" },
      mistral: { baseUrl: "https://api.mistral.ai/v1", adapter: "openai-chat" },
    },
    readLink: () => link,
    listKeys: name => rosters[name as keyof typeof rosters],
    readSource: async f => { reads++; force = f; return [{ keyId: "22222222", quota, readAt: 1234, isCurrent: () => current }]; },
  };
  return { deps, quota, rosters, setLink: (v: unknown) => { link = v; }, invalidate: () => { current = false; }, reads: () => reads, force: () => force };
}
const query = new URLSearchParams("quota=1&refresh=1");

describe("display-only Vibe quota link", () => {
  test("cheap reads advertise refresh without a provider request", async () => {
    const f = fixture();
    const result = await linkedQuotaKeys("vibe-acp", new URLSearchParams(), f.deps);
    expect(result?.keys[0]?.quotaMode).toBe("probe");
    expect(f.reads()).toBe(0);
  });
  test("overview reports the selected bridge account without changing source data", async () => {
    const f = fixture(); const before = JSON.stringify(f.quota);
    const report = await linkedQuotaReport(true, f.deps);
    expect(report).toMatchObject({ provider: "vibe-acp", quota: f.quota, updatedAt: 1234 });
    expect(report).not.toHaveProperty("routingQuota");
    expect(JSON.stringify(f.quota)).toBe(before);
    expect(f.force()).toBe(true);
  });
  test("overview cannot attribute a linked key's quota to a different active bridge key", async () => {
    const f = fixture(); f.rosters["vibe-acp"].activeId = "33333333";
    expect(await linkedQuotaReport(false, f.deps)).toBeNull();
    expect(f.reads()).toBe(0);
  });
  test("overview drops unavailable readings and selection changes during reads", async () => {
    const f = fixture(); f.invalidate();
    expect(await linkedQuotaReport(false, f.deps)).toBeNull();
    const g = fixture(); const read = g.deps.readSource;
    g.deps.readSource = async force => { g.rosters["vibe-acp"].activeId = "33333333"; return read(force); };
    expect(await linkedQuotaReport(false, g.deps)).toBeNull();
  });
  test("mirrors the exact source quota while preserving bridge key identity", async () => {
    const f = fixture();
    const result = await linkedQuotaKeys("vibe-acp", query, f.deps);
    expect(result?.keys[0]).toMatchObject({ id: "11111111", masked: "bridge****", quota: f.quota, quotaReadAt: 1234 });
    expect(f.reads()).toBe(1); expect(f.force()).toBe(true);
    expect(JSON.stringify(result)).not.toContain("provider****");
  });
  test("unconfigured providers and changed source destinations never probe", async () => {
    const f = fixture();
    expect(await linkedQuotaKeys("mistral", query, f.deps)).toBeNull();
    f.deps.providers.mistral!.baseUrl = "https://example.org/v1";
    expect(await linkedQuotaKeys("vibe-acp", query, f.deps)).toBeNull();
    expect(f.reads()).toBe(0);
  });
  test("missing or reassigned accounts are not replaced with active keys", async () => {
    const f = fixture();
    f.rosters.mistral.keys[0]!.id = "33333333";
    expect(await linkedQuotaKeys("vibe-acp", query, f.deps)).toBeNull();
    expect(f.reads()).toBe(0);
  });
  test("paused source or bridge keys never initiate a quota request", async () => {
    for (const name of ["mistral", "vibe-acp"] as const) {
      const f = fixture();
      Object.assign(f.rosters[name].keys[0]!, { disabled: true });
      expect(await linkedQuotaKeys("vibe-acp", query, f.deps)).toBeNull();
      expect(f.reads()).toBe(0);
    }
  });
  test("unlinked bridge keys cannot inherit another account's balance", async () => {
    const f = fixture();
    f.rosters["vibe-acp"].keys.push({ id: "33333333", masked: "other****", label: "Other bridge" });
    const result = await linkedQuotaKeys("vibe-acp", query, f.deps);
    expect(result?.keys[1]).toMatchObject({ id: "33333333", quotaMode: "unsupported" });
    expect(result?.keys[1]).not.toHaveProperty("quota");
  });
  test("source credentials invalidated during the read are not displayed", async () => {
    const f = fixture(); f.invalidate();
    const result = await linkedQuotaKeys("vibe-acp", query, f.deps);
    expect(result?.keys[0]).toMatchObject({ quota: null, quotaUnavailable: true });
  });
  test("a link changed during a request cannot publish the old reading", async () => {
    const f = fixture(); const read = f.deps.readSource;
    f.deps.readSource = async force => { f.setLink(null); return read(force); };
    expect(await linkedQuotaKeys("vibe-acp", query, f.deps)).toBeNull();
  });
  test("transient failures remain unknown, never zero usage", async () => {
    const f = fixture(); f.deps.readSource = async () => { throw new Error("offline"); };
    const result = await linkedQuotaKeys("vibe-acp", query, f.deps);
    expect(result?.keys[0]).toMatchObject({ quota: null, quotaUnavailable: true });
  });
  test("refuses remote or credential-bearing target URLs and malformed links", () => {
    const f = fixture(); const link = f.deps.readLink() as object;
    for (const targetBaseUrl of ["http://example.org/v1", "http://user@127.0.0.1:8766/v1", "http://127.0.0.1:8766/v1?key=bad"]) {
      expect(parseLink({ ...link, targetBaseUrl })).toBeNull();
    }
    expect(parseLink({ ...link, sourceKeyId: "" })).toBeNull();
  });
});
