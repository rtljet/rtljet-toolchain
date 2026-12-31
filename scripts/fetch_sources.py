#!/usr/bin/env python3
"""Fetch exact MSYS2 Corresponding Source archives (*.src.tar.zst) and bundle into a release .tar."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_SCHEME = "https"
_MSYS2_MIRRORS = (
    "repo.msys2.org",
    "mirror.msys2.org",
)
_HREF_RE = re.compile(r'href="([^"]+\.src\.tar\.(?:zst|gz|xz))"', re.IGNORECASE)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _http_get_text(url: str, *, timeout: int = 60) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "rtljet-toolchain-source-bundler"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _download_with_retries(url: str, dest: Path, *, retries: int = 3) -> tuple[int, str] | None:
    """Download `url` to `dest`. Returns `(size_bytes, sha256)` on success, or `None` on HTTP 404."""
    tmp = dest.with_suffix(dest.suffix + ".part")
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "rtljet-toolchain-source-bundler"})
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
            tmp.replace(dest)
            return nbytes, h.hexdigest()
        except urllib.error.HTTPError as exc:
            tmp.unlink(missing_ok=True)
            if exc.code == 404:
                return None
            last_err = exc
        except (urllib.error.URLError, OSError) as exc:
            tmp.unlink(missing_ok=True)
            last_err = exc
        if attempt < retries:
            time.sleep(2 * attempt)
    raise RuntimeError(f"Failed to download {url} after {retries} attempts: {last_err}")


def _list_repo_sources_index(repo: str, mirrors: tuple[str, ...]) -> list[str]:
    """Fetch directory listing of `<mirror>/<repo>/sources/` for fallback filename matching."""
    for host in mirrors:
        url = f"{_SCHEME}://{host}/{repo}/sources/"
        try:
            html = _http_get_text(url, timeout=60)
            names = [urllib.parse.unquote(m.group(1)) for m in _HREF_RE.finditer(html)]
            if names:
                print(f"[sources] Indexed {len(names)} source archives from {host}/{repo}/sources/")
                return names
        except (urllib.error.URLError, OSError) as exc:
            print(f"[sources] Warning: index fetch failed for {url}: {exc}")
    return []


def _candidate_filenames(base: str, version: str) -> list[str]:
    cands: list[str] = [
        f"{base}-{version}.src.tar.zst",
        f"{base}-{version}.src.tar.gz",
    ]
    # Handle pacman epoch versions like "1:2.3.4-1" -> also try without epoch prefix
    if ":" in version:
        ver_no_epoch = version.split(":", 1)[1]
        cands.extend([
            f"{base}-{ver_no_epoch}.src.tar.zst",
            f"{base}-{ver_no_epoch}.src.tar.gz",
        ])
    return cands


def _fetch_one_source(
    *,
    repo: str,
    base: str,
    version: str,
    tmp_dir: Path,
    mirrors: tuple[str, ...],
    local_mirror_dir: Path | None,
    index_cache: dict[str, list[str]],
) -> tuple[Path, str, str, int, str]:
    """Download one MSYS2 source archive, returning `(local_path, filename, source_url, size, sha256)`."""
    cands = _candidate_filenames(base, version)

    # 1. Optional local mirror directory (useful for offline builds & unit tests)
    if local_mirror_dir is not None:
        for fname in cands:
            cand_p = local_mirror_dir / repo / "sources" / fname
            if cand_p.is_file():
                dst = tmp_dir / fname
                dst.write_bytes(cand_p.read_bytes())
                return dst, fname, cand_p.as_uri(), dst.stat().st_size, _sha256_file(dst)

    # 2. Direct lookup across MSYS2 mirrors
    for fname in cands:
        quoted = urllib.parse.quote(fname, safe="-._~+")
        for host in mirrors:
            url = f"{_SCHEME}://{host}/{repo}/sources/{quoted}"
            dst = tmp_dir / fname
            res = _download_with_retries(url, dst)
            if res is not None:
                size, sha = res
                return dst, fname, url, size, sha

    # 3. Fallback: scan repo `/sources/` HTML index for exact base+version match (e.g. different compression or encoding)
    if repo not in index_cache:
        index_cache[repo] = _list_repo_sources_index(repo, mirrors)

    ver_no_epoch = version.split(":", 1)[1] if ":" in version else version
    prefixes = (f"{base}-{version}.src.tar.", f"{base}-{ver_no_epoch}.src.tar.")
    matched_name: str | None = None
    for entry in index_cache[repo]:
        if entry.startswith(prefixes):
            matched_name = entry
            break

    if matched_name is not None:
        quoted = urllib.parse.quote(matched_name, safe="-._~+")
        for host in mirrors:
            url = f"{_SCHEME}://{host}/{repo}/sources/{quoted}"
            dst = tmp_dir / matched_name
            res = _download_with_retries(url, dst)
            if res is not None:
                size, sha = res
                return dst, matched_name, url, size, sha

    raise FileNotFoundError(
        f"Corresponding source archive not found on MSYS2 mirrors for {repo}/{base} {version} "
        f"(tried {cands})"
    )


def bundle_msys2_sources(
    *,
    compliance_json: Path,
    version: str,
    repo_slug: str,
    out_tar: Path,
    manifest_out: Path,
    repo_root: Path | None = None,
    copyleft_only: bool = False,
    local_mirror_dir: Path | None = None,
    mirrors: tuple[str, ...] = _MSYS2_MIRRORS,
) -> dict[str, Any]:
    data = json.loads(compliance_json.read_text(encoding="utf-8"))
    raw_pkgs = list(data.get("msys2_packages", []))
    if not raw_pkgs:
        raise RuntimeError(f"No 'msys2_packages' entries found in {compliance_json}")

    # Deduplicate by (repo, base, version)
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for pkg in raw_pkgs:
        if copyleft_only and not pkg.get("is_copyleft", True):
            continue
        key = (str(pkg["repo"]), str(pkg["base"]), str(pkg["version"]))
        entry = grouped.setdefault(
            key,
            {
                "repo": key[0],
                "base": key[1],
                "version": key[2],
                "binary_packages": [],
                "licenses": set(),
                "is_copyleft": False,
                "url": pkg.get("url", ""),
            },
        )
        entry["binary_packages"].append(str(pkg["name"]))
        for lic in pkg.get("licenses", []):
            entry["licenses"].add(str(lic))
        if pkg.get("is_copyleft"):
            entry["is_copyleft"] = True

    out_tar.parent.mkdir(parents=True, exist_ok=True)
    tmp_tar = out_tar.with_suffix(out_tar.suffix + ".part")
    index_cache: dict[str, list[str]] = {}
    manifest_entries: list[dict[str, Any]] = []
    total_source_bytes = 0

    with tempfile.TemporaryDirectory(prefix="rtljet_src_dl_") as td, tarfile.open(tmp_tar, "w") as tf:
        td_p = Path(td)

        # Include repo notice & license inside the source bundle root
        if repo_root is not None:
            for doc_name in ("LICENSE", "THIRD_PARTY_NOTICE.md"):
                doc_p = repo_root / doc_name
                if doc_p.is_file():
                    tf.add(doc_p, arcname=doc_name)

        for idx, ((repo, base, pkg_ver), info) in enumerate(sorted(grouped.items()), start=1):
            print(f"[sources] ({idx}/{len(grouped)}) Fetching {repo}/{base}-{pkg_ver} ...")
            local_p, fname, src_url, size_bytes, sha256 = _fetch_one_source(
                repo=repo,
                base=base,
                version=pkg_ver,
                tmp_dir=td_p,
                mirrors=mirrors,
                local_mirror_dir=local_mirror_dir,
                index_cache=index_cache,
            )
            arcname = f"sources/{repo}/{fname}"
            tf.add(local_p, arcname=arcname)
            # Free disk space immediately once written into the outer tar
            local_p.unlink(missing_ok=True)
            total_source_bytes += size_bytes
            print(
                f"[sources]   OK {fname} ({size_bytes / (1024 * 1024):.1f} MiB, sha256={sha256[:16]}...)"
            )
            manifest_entries.append({
                "repo": repo,
                "base": base,
                "version": pkg_ver,
                "binary_packages": sorted(set(info["binary_packages"])),
                "licenses": sorted(info["licenses"]),
                "is_copyleft": bool(info["is_copyleft"]),
                "upstream_url": info["url"],
                "source_filename": fname,
                "source_url": src_url,
                "tar_path": arcname,
                "size_bytes": size_bytes,
                "sha256": sha256,
            })

        manifest: dict[str, Any] = {
            "schema_version": 1,
            "toolchain_version": version,
            "repository": repo_slug,
            "platform": data.get("platform", "windows-x64"),
            "bundle_filename": out_tar.name,
            "copyleft_only": copyleft_only,
            "package_count": len(manifest_entries),
            "total_source_bytes": total_source_bytes,
            "sources": manifest_entries,
        }
        manifest_bytes = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
        manifest_tmp = td_p / "SOURCES_MANIFEST.json"
        manifest_tmp.write_bytes(manifest_bytes)
        tf.add(manifest_tmp, arcname="SOURCES_MANIFEST.json")

    tmp_tar.replace(out_tar)
    bundle_sha = _sha256_file(out_tar)
    bundle_size = out_tar.stat().st_size
    manifest["bundle_size_bytes"] = bundle_size
    manifest["bundle_sha256"] = bundle_sha

    manifest_out.parent.mkdir(parents=True, exist_ok=True)
    manifest_out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(
        f"[sources] Bundled {len(manifest_entries)} source archives -> {out_tar.name} "
        f"({bundle_size / (1024 * 1024):.1f} MiB, sha256={bundle_sha[:16]}...)"
    )
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--compliance-json", required=True, type=Path)
    ap.add_argument("--version", required=True)
    ap.add_argument("--repo", default="rtljet/rtljet-toolchain")
    ap.add_argument("--out-tar", required=True, type=Path)
    ap.add_argument("--manifest-out", required=True, type=Path)
    ap.add_argument("--repo-root", type=Path, default=None)
    ap.add_argument("--copyleft-only", action="store_true")
    ap.add_argument("--local-mirror-dir", type=Path, default=None)
    args = ap.parse_args(argv)

    bundle_msys2_sources(
        compliance_json=args.compliance_json.resolve(),
        version=args.version,
        repo_slug=args.repo,
        out_tar=args.out_tar.resolve(),
        manifest_out=args.manifest_out.resolve(),
        repo_root=args.repo_root.resolve() if args.repo_root else None,
        copyleft_only=args.copyleft_only,
        local_mirror_dir=args.local_mirror_dir.resolve() if args.local_mirror_dir else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
