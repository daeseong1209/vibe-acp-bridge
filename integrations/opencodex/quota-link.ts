/** Optional management-only link installed by vibe-acp-bridge. */
import { lstatSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { getConfigDir } from "../../config/paths";
import { listProviderApiKeys } from "../../providers/api-keys";
import { fetchProviderApiKeyQuotas } from "../../providers/quota";
import type { OcxConfig } from "../../types";
import { linkedQuotaKeys, linkedQuotaReport } from "./vibe-acp-quota-link-core";

function readLink(): unknown {
  try {
    const path = join(getConfigDir(), "vibe-acp-quota-link.json");
    const stat = lstatSync(path);
    if (!stat.isFile() || stat.isSymbolicLink() || stat.size > 4096 || (stat.mode & 0o077)
      || (process.getuid && stat.uid !== process.getuid())) return null;
    return JSON.parse(readFileSync(path, "utf8"));
  } catch { return null; }
}

function dependencies(config: OcxConfig) {
  return {
    providers: config.providers,
    readLink,
    listKeys: (provider: string) => listProviderApiKeys(config, provider),
    readSource: (force: boolean) => fetchProviderApiKeyQuotas(config, "mistral", force),
  };
}

export async function linkedVibeQuota(config: OcxConfig, name: string, query: URLSearchParams) {
  return linkedQuotaKeys(name, query, dependencies(config));
}

export async function linkedVibeQuotaReport(config: OcxConfig, force: boolean) {
  return linkedQuotaReport(force, dependencies(config));
}
