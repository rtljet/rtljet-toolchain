#!/usr/bin/env python3
"""Streaming selective tar extractor for large upstream OSS CAD Suite and LLVM archives.

Avoids writing giant multi-GB uncompressed tarballs or unused static libraries (.a)
to disk — essential on disk-constrained GitHub Actions runners (~14 GiB free).
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

_CLANG_VER_RE = re.compile(r"^clang-\d+$")
_CLANG_WIN_VER_RE = re.compile(r"^clang-\d+\.exe$", re.IGNORECASE)
_TOP_DIRS = frozenset({"bin", "lib", "libexec", "share", "include", "etc"})


def _normalize_member_parts(name: str) -> tuple[str, ...] | None:
    cleaned = name.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned or cleaned == ".":
        return None
    parts = tuple(p for p in cleaned.split("/") if p and p != ".")
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"Unsafe archive member path: {name!r}")
    return parts


def _sub_parts(parts: tuple[str, ...]) -> tuple[str, ...]:
    first = parts[0]
    if first in _TOP_DIRS or first.upper().startswith(("LICENSE", "COPYING", "NOTICE")):
        return parts
    return parts[1:]


def _should_keep(parts: tuple[str, ...], *, preset: str) -> bool:
    sub = _sub_parts(parts)
    if not sub:
        return False

    # Always keep top-level license / notice / version files
    if len(sub) == 1 and sub[0].upper().startswith(("LICENSE", "COPYING", "NOTICE", "VERSION")):
        return True

    head = sub[0]
    if preset == "oss-linux":
        if head in ("bin", "libexec") and len(sub) >= 2:
            return sub[1].startswith(("yosys", "verilator", "ld-linux"))
        if head == "share" and len(sub) >= 2:
            if sub[1] in ("yosys", "verilator", "licenses"):
                return True
            return bool(sub[1] == "doc" and sub[-1].upper().startswith(("LICENSE", "COPYING", "NOTICE")))
        if head == "lib" and len(sub) >= 2:
            if sub[1].startswith(("yosys", "verilator")):
                return not sub[-1].endswith(".a")
            if len(sub) == 2 and (".so" in sub[1] or sub[1].startswith("ld-linux")):
                return not sub[1].endswith(".a")
        return False

    if preset == "llvm-linux":
        if head == "bin" and len(sub) == 2:
            name = sub[1]
            return name in ("opt", "llc", "llvm-link", "clang", "llvm-nm") or bool(_CLANG_VER_RE.fullmatch(name))
        if head == "lib" and len(sub) >= 2:
            if sub[1] == "clang" and len(sub) >= 4 and sub[3] == "include":
                return True
            leaf = sub[-1]
            if ".so" in leaf and not leaf.endswith(".a"):
                return True
        return False

    if preset == "oss-windows":
        if head in ("bin", "lib") and len(sub) == 2:
            low = sub[1].lower()
            return low in ("yosys.exe", "yosys-abc.exe") or low.endswith(".dll")
        if head == "share" and len(sub) >= 2:
            low_sub = sub[1].lower()
            if low_sub in ("yosys", "licenses"):
                return True
            return bool(low_sub == "doc" and sub[-1].upper().startswith(("LICENSE", "COPYING", "NOTICE")))
        return False

    if preset == "llvm-windows":
        if head in ("bin", "lib") and len(sub) == 2:
            low = sub[1].lower()
            if (
                low in ("opt.exe", "llc.exe", "llvm-link.exe", "llvm-nm.exe", "clang.exe")
                or _CLANG_WIN_VER_RE.fullmatch(low)
                or low.endswith(".dll")
            ):
                return True
        return bool(
            head == "lib"
            and len(sub) >= 4
            and sub[1].lower() == "clang"
            and sub[3].lower() == "include"
        )

    raise ValueError(f"Unknown preset: {preset!r}")


def _open_tar_stream(archive: Path):
    """Yield `(tarfile.TarFile, subprocess.Popen | None)` using fast streaming decompression."""
    low = archive.name.lower()
    if low.endswith(".tar.xz") and shutil.which("xz"):
        proc = subprocess.Popen(["xz", "-dc", "-T0", str(archive)], stdout=subprocess.PIPE)
        assert proc.stdout is not None
        return tarfile.open(fileobj=proc.stdout, mode="r|"), proc
    if low.endswith((".tgz", ".tar.gz")) and shutil.which("gzip"):
        proc = subprocess.Popen(["gzip", "-dc", str(archive)], stdout=subprocess.PIPE)
        assert proc.stdout is not None
        return tarfile.open(fileobj=proc.stdout, mode="r|"), proc
    if low.endswith(".tar.xz"):
        return tarfile.open(archive, mode="r|xz"), None
    if low.endswith((".tgz", ".tar.gz")):
        return tarfile.open(archive, mode="r|gz"), None
    return tarfile.open(archive, mode="r|"), None


def extract_selective(
    archive: Path,
    dest: Path,
    *,
    preset: str,
) -> tuple[int, int]:
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    kept_files = 0
    kept_bytes = 0
    deferred_hardlinks: list[tuple[Path, Path]] = []

    tf, proc = _open_tar_stream(archive)
    try:
        for member in tf:
            parts = _normalize_member_parts(member.name)
            if parts is None:
                continue
            if not _should_keep(parts, preset=preset):
                continue

            out_path = dest.joinpath(*parts)
            # Containment check
            try:
                out_path.resolve().relative_to(dest)
            except ValueError as exc:
                raise ValueError(f"Archive member escapes dest: {member.name!r}") from exc

            if member.isdir():
                out_path.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                out_path.parent.mkdir(parents=True, exist_ok=True)
                src_f = tf.extractfile(member)
                if src_f is None:
                    continue
                with src_f, out_path.open("wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)
                if os.name == "posix":
                    os.chmod(out_path, (member.mode & 0o777) or 0o644)
                kept_files += 1
                kept_bytes += member.size
            elif member.issym():
                if os.name != "posix":
                    continue
                out_path.parent.mkdir(parents=True, exist_ok=True)
                if out_path.exists() or out_path.is_symlink():
                    out_path.unlink()
                os.symlink(member.linkname, out_path)
                kept_files += 1
            elif member.islnk():
                target_parts = _normalize_member_parts(member.linkname)
                if target_parts is None:
                    continue
                target_path = dest.joinpath(*target_parts)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                if target_path.is_file():
                    shutil.copy2(target_path, out_path)
                    kept_files += 1
                    kept_bytes += target_path.stat().st_size
                else:
                    deferred_hardlinks.append((target_path, out_path))
    finally:
        tf.close()
        if proc is not None:
            if proc.stdout is not None:
                proc.stdout.close()
            rc = proc.wait()
            if rc != 0:
                raise RuntimeError(f"Decompressor exited with code {rc} for {archive}")

    for target_path, out_path in deferred_hardlinks:
        if target_path.is_file() and not out_path.exists():
            shutil.copy2(target_path, out_path)
            kept_files += 1
            kept_bytes += target_path.stat().st_size

    if kept_files == 0:
        raise RuntimeError(f"Selective extraction matched 0 files in {archive} for preset={preset!r}")

    print(
        f"[extract] {archive.name} ({preset}): kept {kept_files} entries "
        f"({kept_bytes / (1024 * 1024):.1f} MiB) -> {dest}"
    )
    return kept_files, kept_bytes


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--archive", required=True, type=Path)
    ap.add_argument("--dest", required=True, type=Path)
    ap.add_argument("--preset", required=True, choices=("oss-linux", "llvm-linux", "oss-windows", "llvm-windows"))
    args = ap.parse_args(argv)

    extract_selective(
        args.archive.resolve(),
        args.dest.resolve(),
        preset=args.preset,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
