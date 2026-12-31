#!/usr/bin/env python3
"""Resolve and download upstream OSS CAD Suite and LLVM prebuilt release archives."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_GH_API_SCHEME = "https"
_GH_API_HOST = "api.github.com"


def _gh_release_api_url(repo: str, tag: str) -> str:
    base = f"{_GH_API_SCHEME}://{_GH_API_HOST}/repos/{repo}/releases"
    if tag.lower() == "latest":
        return f"{base}/latest"
    return f"{base}/tags/{tag}"


def _api_get_json(url: str, *, retries: int = 3) -> dict[str, Any]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "rtljet-toolchain-builder",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"

    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"Failed to fetch GitHub release metadata from {url}: {last_err}")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _download(url: str, dest: Path, *, expected_sha256: str | None = None, retries: int = 3) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        existing = _sha256_file(dest)
        if expected_sha256 is None or existing.lower() == expected_sha256.lower():
            print(f"[cache] Reusing {dest.name} (sha256={existing[:16]}...)")
            return existing
        dest.unlink()

    headers = {"User-Agent": "rtljet-toolchain-builder"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"

    tmp = dest.with_suffix(dest.suffix + ".part")
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            print(f"[download] ({attempt}/{retries}) {url} -> {dest.name}")
            req = urllib.request.Request(url, headers=headers)
            h = hashlib.sha256()
            nbytes = 0
            with urllib.request.urlopen(req, timeout=300) as resp, tmp.open("wb") as out:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    h.update(chunk)
                    nbytes += len(chunk)
            digest = h.hexdigest()
            if expected_sha256 and digest.lower() != expected_sha256.lower():
                tmp.unlink(missing_ok=True)
                raise RuntimeError(
                    f"SHA-256 mismatch for {dest.name}: expected {expected_sha256}, got {digest}"
                )
            tmp.replace(dest)
            print(f"[download] OK {dest.name} ({nbytes / (1024 * 1024):.1f} MiB, sha256={digest[:16]}...)")
            return digest
        except (urllib.error.URLError, OSError) as exc:
            last_err = exc
            tmp.unlink(missing_ok=True)
            if attempt < retries:
                time.sleep(3 * attempt)
    raise RuntimeError(f"Failed to download {url}: {last_err}")


def _extract_asset_sha256(asset: dict[str, Any]) -> str | None:
    raw = asset.get("digest")
    if isinstance(raw, str) and raw.startswith("sha256:"):
        cand = raw.split(":", 1)[1].strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", cand):
            return cand
    return None


def _pick_asset(assets: list[dict[str, Any]], patterns: list[str], *, label: str) -> dict[str, Any]:
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        matches = [a for a in assets if rx.fullmatch(str(a.get("name", "")))]
        if matches:
            return matches[0]
    avail = [str(a.get("name", "")) for a in assets[:30]]
    raise RuntimeError(
        f"No matching asset found for {label}. Tried patterns={patterns}. Sample assets={avail}"
    )


def resolve_oss_cad(platform_key: str, tag: str) -> tuple[str, dict[str, Any]]:
    rel = _api_get_json(_gh_release_api_url("YosysHQ/oss-cad-suite-build", tag))
    resolved_tag = str(rel["tag_name"])
    assets = list(rel.get("assets", []))
    if platform_key == "linux-x64":
        pats = [r"oss-cad-suite-linux-x64-\d+\.tgz", r"oss-cad-suite-linux-x64-.*\.tar\.gz"]
    elif platform_key == "windows-x64":
        pats = [
            r"oss-cad-suite-windows-x64-\d+\.tgz",
            r"oss-cad-suite-windows-x64-.*\.tar\.gz",
            r"oss-cad-suite-windows-x64-\d+\.exe",
            r"oss-cad-suite-windows-x64-.*\.zip",
        ]
    else:
        raise ValueError(f"Unsupported platform_key: {platform_key!r}")
    asset = _pick_asset(assets, pats, label=f"oss-cad-suite ({platform_key}, {resolved_tag})")
    return resolved_tag, asset


def resolve_llvm(platform_key: str, version: str) -> tuple[str, dict[str, Any]]:
    tag = version if version.startswith("llvmorg-") else f"llvmorg-{version}"
    rel = _api_get_json(_gh_release_api_url("llvm/llvm-project", tag))
    resolved_tag = str(rel["tag_name"])
    assets = list(rel.get("assets", []))
    if platform_key == "linux-x64":
        pats = [
            r"LLVM-[0-9.]+-Linux-X64\.tar\.xz",
            r"clang\+llvm-[0-9.]+-x86_64-linux-gnu-ubuntu-22\.04\.tar\.xz",
            r"clang\+llvm-[0-9.]+-x86_64-linux-gnu-ubuntu-20\.04\.tar\.xz",
            r"clang\+llvm-[0-9.]+-x86_64-linux-gnu-ubuntu-.*\.tar\.xz",
        ]
    elif platform_key == "windows-x64":
        pats = [
            r"clang\+llvm-[0-9.]+-x86_64-pc-windows-msvc\.tar\.xz",
            r"LLVM-[0-9.]+-Windows-X64\.tar\.xz",
            r"clang\+llvm-[0-9.]+-.*windows.*\.tar\.xz",
        ]
    else:
        raise ValueError(f"Unsupported platform_key: {platform_key!r}")
    asset = _pick_asset(assets, pats, label=f"llvm ({platform_key}, {resolved_tag})")
    return resolved_tag, asset


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--platform", required=True, choices=("linux-x64", "windows-x64"))
    ap.add_argument("--oss-cad-tag", default="latest")
    ap.add_argument("--llvm-version", default="21.1.8")
    ap.add_argument("--download-dir", required=True, type=Path)
    ap.add_argument("--meta-out", required=True, type=Path)
    args = ap.parse_args(argv)

    oss_tag, oss_asset = resolve_oss_cad(args.platform, args.oss_cad_tag)
    llvm_tag, llvm_asset = resolve_llvm(args.platform, args.llvm_version)

    oss_name = str(oss_asset["name"])
    oss_url = str(oss_asset["browser_download_url"])
    oss_path = args.download_dir / oss_name
    oss_sha = _download(oss_url, oss_path, expected_sha256=_extract_asset_sha256(oss_asset))

    llvm_name = str(llvm_asset["name"])
    llvm_url = str(llvm_asset["browser_download_url"])
    llvm_path = args.download_dir / llvm_name
    llvm_sha = _download(llvm_url, llvm_path, expected_sha256=_extract_asset_sha256(llvm_asset))

    meta = {
        "platform": args.platform,
        "oss_cad_suite": {
            "tag": oss_tag,
            "filename": oss_name,
            "url": oss_url,
            "sha256": oss_sha,
            "local_path": str(oss_path.resolve()),
        },
        "llvm": {
            "tag": llvm_tag,
            "filename": llvm_name,
            "url": llvm_url,
            "sha256": llvm_sha,
            "local_path": str(llvm_path.resolve()),
        },
    }
    args.meta_out.parent.mkdir(parents=True, exist_ok=True)
    args.meta_out.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(f"[resolve] Wrote upstream metadata -> {args.meta_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
