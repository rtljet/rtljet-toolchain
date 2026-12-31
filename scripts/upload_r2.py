#!/usr/bin/env python3
"""Upload rtljet-toolchain release assets to Cloudflare R2 (S3-compatible) and verify public URLs."""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
_MUTABLE_CACHE = "public, max-age=300"
_SCHEME = "https"

_CONTENT_TYPES = {
    ".xz": "application/x-xz",
    ".tgz": "application/gzip",
    ".gz": "application/gzip",
    ".zip": "application/zip",
    ".tar": "application/x-tar",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}


def _content_type_for(path: Path) -> str:
    low = path.name.lower()
    if low.endswith(".tar.xz"):
        return "application/x-xz"
    if low.endswith((".tar.gz", ".tgz")):
        return "application/gzip"
    ext = path.suffix.lower()
    if ext in _CONTENT_TYPES:
        return _CONTENT_TYPES[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _derive_key_prefix(public_base_url: str) -> str:
    parsed = urllib.parse.urlparse(public_base_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid public_base_url (must be http/https with host): {public_base_url!r}")
    return parsed.path.strip("/")


def _join_key(*parts: str) -> str:
    cleaned = [p.strip("/") for p in parts if p and p.strip("/")]
    return "/".join(cleaned)


def _rewrite_registry_for_base_url(reg_data: dict[str, Any], *, version: str, version_base_url: str) -> dict[str, Any]:
    out = json.loads(json.dumps(reg_data))
    releases = out.get("releases", {})
    if not isinstance(releases, dict) or version not in releases:
        raise ValueError(f"Registry missing version {version!r}")
    plat_map = releases[version]
    if not isinstance(plat_map, dict) or not plat_map:
        raise ValueError(f"Registry has empty platform map for version {version!r}")
    base = version_base_url.rstrip("/")
    for plat, entry in plat_map.items():
        if not isinstance(entry, dict) or not entry.get("filename"):
            raise ValueError(f"Malformed registry entry for {version}/{plat}: {entry!r}")
        entry["url"] = f"{base}/{entry['filename']}"
    return out


def _merge_root_registry(existing: dict[str, Any] | None, current: dict[str, Any], *, version: str) -> dict[str, Any]:
    merged_releases: dict[str, Any] = {}
    if isinstance(existing, dict) and isinstance(existing.get("releases"), dict):
        merged_releases.update(existing["releases"])
    merged_releases[version] = current["releases"][version]
    return {
        "schema_version": 1,
        "default_version": version,
        "releases": dict(sorted(merged_releases.items())),
    }


def _r2_aws_env(*, access_key_id: str, secret_access_key: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update({
        "AWS_ACCESS_KEY_ID": access_key_id,
        "AWS_SECRET_ACCESS_KEY": secret_access_key,
        "AWS_DEFAULT_REGION": "auto",
        "AWS_EC2_METADATA_DISABLED": "true",
        # Critical for AWS CLI v2.23+ compatibility with Cloudflare R2 S3 API
        "AWS_REQUEST_CHECKSUM_CALCULATION": "when_required",
        "AWS_RESPONSE_CHECKSUM_VALIDATION": "when_required",
    })
    return env


def _aws_s3_cp(
    *,
    local_path: Path,
    bucket: str,
    key: str,
    endpoint_url: str,
    cache_control: str,
    env: dict[str, str],
    dry_run: bool,
) -> None:
    s3_uri = f"s3://{bucket}/{key}"
    ctype = _content_type_for(local_path)
    cmd = [
        "aws",
        "s3",
        "cp",
        str(local_path),
        s3_uri,
        "--endpoint-url",
        endpoint_url,
        "--cache-control",
        cache_control,
        "--content-type",
        ctype,
        "--only-show-errors",
    ]
    size_mb = local_path.stat().st_size / (1024 * 1024)
    if dry_run:
        print(f"[r2][dry-run] {local_path.name} ({size_mb:.2f} MiB) -> {s3_uri} ({ctype}, {cache_control})")
        return
    print(f"[r2] Uploading {local_path.name} ({size_mb:.2f} MiB) -> {s3_uri} ...")
    subprocess.run(cmd, env=env, check=True)


def _fetch_existing_root_registry(url: str) -> dict[str, Any] | None:
    req = urllib.request.Request(url, headers={"User-Agent": "rtljet-toolchain-r2-uploader"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        print(f"[r2] Warning: could not fetch existing root registry {url} (HTTP {exc.code}); starting fresh")
        return None
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as exc:
        print(f"[r2] Warning: could not fetch existing root registry {url}: {exc}; starting fresh")
        return None


def _verify_public_url(url: str, *, expected_size: int | None = None, method: str = "HEAD", retries: int = 4) -> None:
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url,
                method=method,
                headers={"User-Agent": "rtljet-toolchain-r2-verifier"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise RuntimeError(f"HTTP {status} for {url}")
                if expected_size is not None:
                    cl = resp.headers.get("Content-Length")
                    if cl is not None and int(cl) != expected_size:
                        raise RuntimeError(f"Content-Length mismatch for {url}: got {cl}, expected {expected_size}")
                return
        except (urllib.error.URLError, OSError, RuntimeError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"Public R2 verification failed for {url}: {last_err}")


def _collect_release_files(dist_dir: Path, *, version: str) -> list[Path]:
    patterns = (
        f"rtljet-toolchain-*-{version}.tar.xz",
        f"rtljet-toolchain-*-{version}.tgz",
        f"rtljet-toolchain-*-{version}.zip",
        f"rtljet-toolchain-*-sources-{version}.tar",
        "SOURCES_MANIFEST.json",
        "SHA256SUMS.txt",
    )
    found: list[Path] = []
    seen: set[Path] = set()
    for pat in patterns:
        for p in sorted(dist_dir.glob(pat)):
            if p.is_file() and p not in seen:
                seen.add(p)
                found.append(p)
    return found


def upload_release_to_r2(
    *,
    dist_dir: Path,
    version: str,
    account_id: str,
    bucket: str,
    public_base_url: str,
    access_key_id: str,
    secret_access_key: str,
    update_root_registry: bool = True,
    verify_public: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    reg_in_path = dist_dir / "registry.json"
    if not reg_in_path.is_file():
        raise FileNotFoundError(f"Expected registry.json in {dist_dir}")

    reg_raw = json.loads(reg_in_path.read_text(encoding="utf-8"))
    base_clean = public_base_url.strip().rstrip("/")
    prefix = _derive_key_prefix(base_clean)
    version_base_url = f"{base_clean}/{version}"
    endpoint_url = f"{_SCHEME}://{account_id.strip()}.r2.cloudflarestorage.com"

    r2_reg = _rewrite_registry_for_base_url(reg_raw, version=version, version_base_url=version_base_url)
    assets = _collect_release_files(dist_dir, version=version)
    if not assets:
        raise RuntimeError(f"No release assets found in {dist_dir} for version {version!r}")

    env = _r2_aws_env(access_key_id=access_key_id, secret_access_key=secret_access_key)
    uploaded: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="rtljet_r2_") as td:
        td_p = Path(td)
        ver_reg_path = td_p / "registry.json"
        ver_reg_path.write_text(json.dumps(r2_reg, indent=2) + "\n", encoding="utf-8")

        # 1. Upload immutable versioned assets first, then versioned registry.json last
        for fpath in [*assets, ver_reg_path]:
            key = _join_key(prefix, version, fpath.name)
            _aws_s3_cp(
                local_path=fpath,
                bucket=bucket,
                key=key,
                endpoint_url=endpoint_url,
                cache_control=_IMMUTABLE_CACHE,
                env=env,
                dry_run=dry_run,
            )
            uploaded.append({
                "file": fpath.name,
                "key": key,
                "url": f"{version_base_url}/{fpath.name}",
                "size_bytes": fpath.stat().st_size,
            })

        # 2. Update mutable root registry.json under `<public_base_url>/registry.json`
        root_reg_url = f"{base_clean}/registry.json"
        if update_root_registry:
            existing_root = None if dry_run else _fetch_existing_root_registry(root_reg_url)
            root_reg = _merge_root_registry(existing_root, r2_reg, version=version)
            root_reg_path = td_p / "root_registry.json"
            root_reg_path.write_text(json.dumps(root_reg, indent=2) + "\n", encoding="utf-8")
            root_key = _join_key(prefix, "registry.json")
            _aws_s3_cp(
                local_path=root_reg_path,
                bucket=bucket,
                key=root_key,
                endpoint_url=endpoint_url,
                cache_control=_MUTABLE_CACHE,
                env=env,
                dry_run=dry_run,
            )
            uploaded.append({
                "file": "registry.json (root)",
                "key": root_key,
                "url": root_reg_url,
                "size_bytes": root_reg_path.stat().st_size,
            })

    # 3. Verify public custom-domain availability
    if verify_public and not dry_run:
        for item in uploaded:
            _verify_public_url(item["url"], expected_size=item["size_bytes"], method="HEAD")
            print(f"[r2] Verified HTTP 200: {item['url']} ({item['size_bytes']} bytes)")

    print(f"[r2] Sync complete: {len(uploaded)} objects published to {version_base_url}")
    return {
        "version": version,
        "endpoint_url": endpoint_url,
        "bucket": bucket,
        "public_version_url": version_base_url,
        "registry_url": f"{version_base_url}/registry.json",
        "uploaded": uploaded,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dist-dir", required=True, type=Path)
    ap.add_argument("--version", required=True)
    ap.add_argument("--account-id", default=os.environ.get("R2_ACCOUNT_ID", ""))
    ap.add_argument("--bucket", default=os.environ.get("R2_BUCKET", ""))
    ap.add_argument("--public-base-url", default=os.environ.get("R2_PUBLIC_BASE_URL", ""))
    ap.add_argument("--access-key-id", default=os.environ.get("R2_ACCESS_KEY_ID", ""))
    ap.add_argument("--secret-access-key", default=os.environ.get("R2_SECRET_ACCESS_KEY", ""))
    ap.add_argument("--no-root-registry", action="store_true")
    ap.add_argument("--no-verify", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    missing = [
        name
        for name, val in (
            ("R2_ACCOUNT_ID", args.account_id),
            ("R2_BUCKET", args.bucket),
            ("R2_PUBLIC_BASE_URL", args.public_base_url),
            ("R2_ACCESS_KEY_ID", args.access_key_id),
            ("R2_SECRET_ACCESS_KEY", args.secret_access_key),
        )
        if not str(val).strip()
    ]
    if missing:
        raise RuntimeError(f"Missing required R2 settings: {', '.join(missing)}")

    upload_release_to_r2(
        dist_dir=args.dist_dir.resolve(),
        version=args.version,
        account_id=args.account_id,
        bucket=args.bucket,
        public_base_url=args.public_base_url,
        access_key_id=args.access_key_id,
        secret_access_key=args.secret_access_key,
        update_root_registry=not args.no_root_registry,
        verify_public=not args.no_verify,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
