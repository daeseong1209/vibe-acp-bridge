/** Optional management-only link installed by vibe-acp-bridge. */
import { lstatSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { getConfigDir } from "../../config/paths";
import { listProviderApiKeys } from "../../providers/api-keys";
import { fetchProviderApiKeyQuotas } from "../../providers/quota";
import type { OcxConfig } from "../../types";
import { linkedQuotaKeys } from "./vibe-acp-quota-link-core";

function readLink(): unknown {
  try {
    const path = join(getConfigDir(), "vibe-acp-quota-link.json");
    const stat = lstatSync(path);
    if (!stat.isFile() || stat.isSymbolicLink() || stat.size > 4096 || (stat.mode & 0o077)
      || (process.getuid && stat.uid !== process.getuid())) return null;
    return JSON.parse(readFileSync(path, "utf8"));
  } catch { return null; }
}

export async function linkedVibeQuota(config: OcxConfig, name: string, query: URLSearchParams) {
  return linkedQuotaKeys(name, query, {
    providers: config.providers,
    readLink,
    listKeys: provider => listProviderApiKeys(config, provider),
    readSource: force => fetchProviderApiKeyQuotas(config, "mistral", force),
  });
}
