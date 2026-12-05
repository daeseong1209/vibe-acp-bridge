"""Opt-in, hash-guarded OpenCodex 2.100.14 management display integration.

Does not read credentials, change provider configuration, or restart services.
"""

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path

VERSION = "2.100.14"
ORIGINAL_SHA256 = "9e6b5a1af7a22d22167b7eb463b6ffca154aa4de76416a3a4015a96e93381f55"
ROUTE = Path("src/server/management/oauth-account-routes.ts")
BACKUP = Path("src/server/management/.vibe-quota-original.ts.bak")
OVERVIEW_ROUTE = Path("src/server/management/provider-routes.ts")
OVERVIEW_BACKUP = Path("src/server/management/.vibe-quota-overview-original.ts.bak")
OVERVIEW_SHA256 = "206d8e14119536f0da309f3c191ae97b4d63aaa9369564941a9133c7c2ebd422"
MODULES = {
    "quota-link.ts": "vibe-acp-quota-link.ts",
    "quota-link-core.ts": "vibe-acp-quota-link-core.ts",
}
IMPORT = 'import { linkedVibeQuota } from "./vibe-acp-quota-link";\n'
ANCHOR = """    const { listProviderApiKeys } = await import("../../providers/api-keys");
    const projectKeys = () => {"""
HOOK = """    const linked = await linkedVibeQuota(config, name, url.searchParams);
    if (linked) return jsonResponse(linked);
"""
OVERVIEW_ANCHOR = """    const snapshot = await fetchProviderQuotaReports(config, forceRefresh);
    const now = Date.now();"""
OVERVIEW_REPORTS = """      reports: snapshot.reports.map(report => ({
        ...report,
        routingQuota: providerRoutingQuota(config, report.provider, now),
      })),"""
OVERVIEW_REPLACEMENT = """      reports: [
        ...snapshot.reports.filter(report => !linked || report.provider !== "vibe-acp").map(report => ({
          ...report,
          routingQuota: providerRoutingQuota(config, report.provider, now),
        })),
        ...(linked ? [linked] : []),
      ],"""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def patched(original: bytes) -> bytes:
    if digest(original) != ORIGINAL_SHA256:
        raise ValueError("Unrecognized OpenCodex source; no files changed")
    source = original.decode()
    if source.count(ANCHOR) != 1:
        raise ValueError("Management hook is not unique; no files changed")
    return (IMPORT + source.replace(ANCHOR, HOOK + ANCHOR)).encode()


def patched_overview(original: bytes) -> bytes:
    if digest(original) != OVERVIEW_SHA256:
        raise ValueError("Unrecognized provider overview source; no files changed")
    source = original.decode()
    if source.count(OVERVIEW_ANCHOR) != 1 or source.count(OVERVIEW_REPORTS) != 1:
        raise ValueError("Overview hook is not unique; no files changed")
    source = source.replace(
        OVERVIEW_ANCHOR,
        OVERVIEW_ANCHOR + "\n    const linked = await linkedVibeQuotaReport(config, forceRefresh);",
    ).replace(OVERVIEW_REPORTS, OVERVIEW_REPLACEMENT)
    return ('import { linkedVibeQuotaReport } from "./vibe-acp-quota-link";\n' + source).encode()


def atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".vibe-quota-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def install(package: Path, *, remove: bool = False) -> str:
    package = package.resolve(strict=True)
    manifest = json.loads((package / "package.json").read_text())
    if manifest.get("name") != "@bitkyc08/opencodex" or manifest.get("version") != VERSION:
        raise ValueError(f"Only the published OpenCodex {VERSION} package is supported")
    route = package / ROUTE
    supplied = {
        route.parent / target: Path(__file__).with_name(source).read_bytes()
        for source, target in MODULES.items()
    }
    routes = [(ROUTE, BACKUP, patched), (OVERVIEW_ROUTE, OVERVIEW_BACKUP, patched_overview)]
    for path in (*[package / path for pair in routes for path in pair[:2]], *supplied):
        if path.is_symlink():
            raise ValueError("Refusing a symlink in integration files")
    changes = []
    for relative, backup_relative, transform in routes:
        target, backup = package / relative, package / backup_relative
        current = target.read_bytes()
        original = backup.read_bytes() if backup.exists() else current
        desired = transform(original)
        if current not in (original, desired):
            raise ValueError(
                "OpenCodex source changed after installation; refusing to overwrite it"
            )
        changes.append((target, backup, original, desired))
    for path, data in supplied.items():
        if path.exists() and path.read_bytes() != data:
            raise ValueError("Integration module changed; refusing to overwrite it")
    if remove:
        # Restore the entry point first. Extra orphan modules are harmless after a crash.
        for target, _backup, original, _ in changes:
            atomic_write(target, original)
        for path in supplied:
            path.unlink(missing_ok=True)
        for _, backup, _, _ in changes:
            backup.unlink(missing_ok=True)
        return "Removed quota display link; restart OpenCodex to apply"
    for _, backup, original, _ in changes:
        if not backup.exists():
            with backup.open("xb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(original)
                stream.flush()
                os.fsync(stream.fileno())
    # Publish dependencies before the entry point, allowing safe retry after interruption.
    for path, data in supplied.items():
        atomic_write(path, data)
    for target, _, _, desired in changes:
        atomic_write(target, desired)
    return "Installed quota display link; restart OpenCodex to apply"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path, help="Installed @bitkyc08/opencodex directory")
    parser.add_argument("--remove", action="store_true")
    args = parser.parse_args()
    try:
        print(install(args.package, remove=args.remove))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Quota link refused: {exc}\n")


if __name__ == "__main__":
    main()
