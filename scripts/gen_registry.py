#!/usr/bin/env python3
"""Generate rtljet-compatible registry.json (schema_version=1), SHA256SUMS.txt, and RELEASE_NOTES.md."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

_GH_SCHEME = "https"
_GH_HOST = "github.com"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _detect_platform(filename: str) -> str:
    if "-linux-x64-" in filename:
        return "linux-x64"
    if "-linux-arm64-" in filename:
        return "linux-arm64"
    if "-windows-x64-" in filename:
        return "windows-x64"
    if "-darwin-arm64-" in filename:
        return "darwin-arm64"
    if "-darwin-x64-" in filename:
        return "darwin-x64"
    raise ValueError(f"Cannot infer platform key from archive filename: {filename!r}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", required=True, help="Release version tag, e.g. 2026-12-30")
    ap.add_argument("--repo", default="rtljet/rtljet-toolchain", help="GitHub owner/repo")
    ap.add_argument("--dist-dir", required=True, type=Path, help="Directory containing built archives & build-meta JSONs")
    ap.add_argument("--out-dir", required=True, type=Path, help="Directory to write registry.json, SHA256SUMS.txt, RELEASE_NOTES.md")
    args = ap.parse_args(argv)

    archives = sorted(
        p for p in args.dist_dir.iterdir()
        if p.is_file() and (p.name.endswith(".tar.xz") or p.name.endswith(".tgz") or p.name.endswith(".zip"))
    )
    if not archives:
        raise RuntimeError(f"No toolchain archives found in {args.dist_dir}")

    base_url = f"{_GH_SCHEME}://{_GH_HOST}/{args.repo}/releases/download/{args.version}"
    platforms: dict[str, dict[str, Any]] = {}
    sha_lines: list[str] = []
    rows: list[str] = []

    for arc in archives:
        plat = _detect_platform(arc.name)
        digest = _sha256_file(arc)
        size_mb = arc.stat().st_size / (1024 * 1024)
        platforms[plat] = {
            "filename": arc.name,
            "url": f"{base_url}/{arc.name}",
            "sha256": digest,
        }
        sha_lines.append(f"{digest}  {arc.name}")
        rows.append(f"| `{plat}` | `{arc.name}` | {size_mb:.1f} MiB | `{digest}` |")

    registry = {
        "schema_version": 1,
        "default_version": args.version,
        "releases": {
            args.version: dict(sorted(platforms.items())),
        },
    }

    args.out_dir.mkdir(parents=True, exist_ok=True)
    reg_path = args.out_dir / "registry.json"
    sha_path = args.out_dir / "SHA256SUMS.txt"
    notes_path = args.out_dir / "RELEASE_NOTES.md"

    reg_path.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")
    sha_path.write_text("\n".join(sha_lines) + "\n", encoding="utf-8")

    # Collect optional upstream metadata files (*.meta.json)
    upstream_notes: list[str] = []
    for mp in sorted(args.dist_dir.glob("*.meta.json")):
        m = json.loads(mp.read_text(encoding="utf-8"))
        plat = m.get("platform", mp.stem)
        oss = m.get("oss_cad_suite", {})
        llvm = m.get("llvm", {})
        upstream_notes.append(
            f"- **{plat}**: OSS CAD Suite `{oss.get('tag', '?')}` (`{oss.get('filename', '?')}`) + "
            f"LLVM `{llvm.get('tag', '?')}` (`{llvm.get('filename', '?')}`)"
        )

    notes_lines = [
        f"# RTLJet Toolchain `{args.version}`",
        "",
        "Curated, clean-room verified user-space EDA + LLVM toolchains for `rtljet`.",
        "",
        "## Archives & Checksums",
        "",
        "| Platform | Archive | Size | SHA-256 |",
        "| :--- | :--- | ---: | :--- |",
        *rows,
        "",
    ]
    if upstream_notes:
        notes_lines.extend(["## Upstream Sources", "", *upstream_notes, ""])
    notes_lines.extend([
        "## Install",
        "",
        "```bash",
        f"rtljet toolchain install --registry {base_url}/registry.json",
        "```",
        "",
    ])
    notes_path.write_text("\n".join(notes_lines), encoding="utf-8")
    print(f"[registry] Generated {reg_path}, {sha_path}, {notes_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
