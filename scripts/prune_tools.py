#!/usr/bin/env python3
"""Assemble and prune slim rtljet-toolchain staging trees for Linux x64 and Windows x64."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import subprocess
from collections import deque
from collections.abc import Iterable
from pathlib import Path

_ELF_MAGIC = b"\x7fELF"
_DT_NEEDED_RE = re.compile(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]")

_LINUX_OSS_KEEP_PREFIXES = ("yosys", "verilator")
_LINUX_OSS_BASE_LIB_PREFIXES = (
    "ld-linux",
    "libc.so",
    "libm.so",
    "libpthread.so",
    "libdl.so",
    "librt.so",
    "libresolv.so",
    "libnss_",
    "libgcc_s.so",
    "libstdc++.so",
)

_WINDOWS_SYSTEM_DLLS = frozenset({
    "advapi32.dll",
    "bcrypt.dll",
    "cabinet.dll",
    "comctl32.dll",
    "comdlg32.dll",
    "crypt32.dll",
    "dbghelp.dll",
    "gdi32.dll",
    "imm32.dll",
    "iphlpapi.dll",
    "kernel32.dll",
    "kernelbase.dll",
    "msvcrt.dll",
    "netapi32.dll",
    "ntdll.dll",
    "ole32.dll",
    "oleaut32.dll",
    "psapi.dll",
    "rpcrt4.dll",
    "secur32.dll",
    "setupapi.dll",
    "shell32.dll",
    "shlwapi.dll",
    "ucrtbase.dll",
    "user32.dll",
    "userenv.dll",
    "uuid.dll",
    "version.dll",
    "winmm.dll",
    "ws2_32.dll",
    "wsock32.dll",
})


def _is_elf(path: Path) -> bool:
    try:
        if not path.is_file() or path.is_symlink():
            return False
        with path.open("rb") as f:
            return f.read(4) == _ELF_MAGIC
    except OSError:
        return False


def _elf_needed(path: Path) -> list[str]:
    if not _is_elf(path):
        return []
    proc = subprocess.run(
        ["readelf", "-d", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return _DT_NEEDED_RE.findall(proc.stdout)


def _copy_entry_preserve_rel_link(src: Path, dst: Path, *, src_root: Path, dst_root: Path) -> list[Path]:
    """Copy a file or relative symlink from `src` to `dst`, returning newly copied real files."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        return []

    if src.is_symlink():
        raw_target = os.readlink(src)
        if os.path.isabs(raw_target):
            # Materialize absolute symlinks as regular files so archive stays relocatable.
            real_src = src.resolve()
            shutil.copy2(real_src, dst)
            return [dst]
        # Ensure target stays inside src_root
        resolved = src.resolve()
        try:
            rel_target_in_root = resolved.relative_to(src_root.resolve())
        except ValueError:
            shutil.copy2(resolved, dst)
            return [dst]
        os.symlink(raw_target, dst)
        target_dst = dst_root / rel_target_in_root
        return _copy_entry_preserve_rel_link(resolved, target_dst, src_root=src_root, dst_root=dst_root)

    shutil.copy2(src, dst)
    return [dst]


def _copy_elf_closure(
    seed_files: Iterable[Path],
    *,
    src_lib_dir: Path,
    dst_lib_dir: Path,
    src_root: Path,
    dst_root: Path,
    extra_seed_libs: Iterable[Path] = (),
) -> int:
    """Copy transitive DT_NEEDED libraries found inside `src_lib_dir` to `dst_lib_dir`."""
    if not src_lib_dir.is_dir():
        return 0
    dst_lib_dir.mkdir(parents=True, exist_ok=True)

    # Index direct children of src_lib_dir and immediate multiarch triple subdirs (e.g. x86_64-unknown-linux-gnu)
    lib_index: dict[str, Path] = {}
    for item in sorted(src_lib_dir.iterdir()):
        if item.is_dir() and not item.is_symlink():
            if item.name in ("clang", "yosys", "cmake", "pkgconfig"):
                continue
            for sub_item in sorted(item.iterdir()):
                if ".so" in sub_item.name:
                    lib_index.setdefault(sub_item.name, sub_item)
        else:
            lib_index.setdefault(item.name, item)

    queue: deque[Path] = deque()
    scanned: set[Path] = set()
    copied_count = 0

    for sf in seed_files:
        real = sf.resolve()
        if _is_elf(real):
            queue.append(real)

    for lib_p in extra_seed_libs:
        rel = lib_p.relative_to(src_root)
        newly = _copy_entry_preserve_rel_link(lib_p, dst_root / rel, src_root=src_root, dst_root=dst_root)
        copied_count += len(newly)
        for nf in newly:
            real_src = (src_root / nf.relative_to(dst_root)).resolve()
            if _is_elf(real_src):
                queue.append(real_src)

    while queue:
        cur = queue.popleft()
        if cur in scanned:
            continue
        scanned.add(cur)
        for needed in _elf_needed(cur):
            cand = lib_index.get(needed)
            if cand is None:
                continue
            rel = cand.relative_to(src_root)
            dst_cand = dst_root / rel
            if dst_cand.exists() or dst_cand.is_symlink():
                continue
            newly = _copy_entry_preserve_rel_link(cand, dst_cand, src_root=src_root, dst_root=dst_root)
            copied_count += len(newly)
            for nf in newly:
                real_src = (src_root / nf.relative_to(dst_root)).resolve()
                if _is_elf(real_src):
                    queue.append(real_src)
    return copied_count


def _copy_licenses(repo_root: Path, out_dir: Path, upstream_dirs: Iterable[Path]) -> None:
    lic_dir = out_dir / "THIRD_PARTY_LICENSES"
    lic_dir.mkdir(parents=True, exist_ok=True)
    for name in ("LICENSE", "THIRD_PARTY_NOTICE.md"):
        src = repo_root / name
        if src.is_file():
            shutil.copy2(src, lic_dir / name)

    for udir in upstream_dirs:
        if not udir.is_dir():
            continue
        tag = udir.name
        for pat in ("LICENSE*", "COPYING*", "NOTICE*"):
            for p in udir.glob(pat):
                if p.is_file():
                    shutil.copy2(p, lic_dir / f"{tag}_{p.name}")


def _write_posix_wrapper(wrapper_path: Path, rel_target: str) -> None:
    wrapper_path.parent.mkdir(parents=True, exist_ok=True)
    script = f'#!/bin/sh\nDIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"\nexec "$DIR/{rel_target}" "$@"\n'
    wrapper_path.write_text(script, encoding="utf-8")
    os.chmod(wrapper_path, 0o755)


def prune_linux(
    *,
    oss_root: Path,
    llvm_root: Path,
    out_dir: Path,
    repo_root: Path,
    upstream_meta: dict,
    version: str,
) -> None:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    oss_dst = out_dir / "opt" / "oss-cad-suite"
    oss_dst.mkdir(parents=True, exist_ok=True)

    # 1. Stage trimmed OSS CAD Suite under opt/oss-cad-suite/ (isolated private glibc!)
    # Note: OSS CAD Suite Linux places real ELF executables (e.g. yosys, yosys-abc, verilator_bin)
    # under lib/ as well as wrappers/symlinks under bin/ and libexec/.
    kept_oss_seeds: list[Path] = []
    for sub in ("bin", "libexec", "lib"):
        src_sub = oss_root / sub
        if not src_sub.is_dir():
            continue
        for item in sorted(src_sub.iterdir()):
            if not item.name.startswith(_LINUX_OSS_KEEP_PREFIXES):
                continue
            if item.is_dir() and not item.is_symlink():
                shutil.copytree(item, oss_dst / sub / item.name, symlinks=True, dirs_exist_ok=True)
                for p in item.rglob("*"):
                    if _is_elf(p):
                        kept_oss_seeds.append(p)
            else:
                dst_item = oss_dst / sub / item.name
                newly = _copy_entry_preserve_rel_link(item, dst_item, src_root=oss_root, dst_root=oss_dst)
                kept_oss_seeds.append(item)
                for nf in newly:
                    real_src = (oss_root / nf.relative_to(oss_dst)).resolve()
                    if _is_elf(real_src):
                        kept_oss_seeds.append(real_src)

    # Copy OSS CAD Suite data directories for yosys & verilator
    for rel_dir in (
        Path("share") / "yosys",
        Path("share") / "verilator",
    ):
        src_d = oss_root / rel_dir
        if src_d.is_dir():
            shutil.copytree(src_d, oss_dst / rel_dir, symlinks=True, dirs_exist_ok=True)
            for p in src_d.rglob("*"):
                if _is_elf(p):
                    kept_oss_seeds.append(p)

    # Copy OSS CAD Suite dynamic loader & core runtime + transitive DT_NEEDED closure
    oss_lib_src = oss_root / "lib"
    extra_base_libs: list[Path] = []
    if oss_lib_src.is_dir():
        for item in sorted(oss_lib_src.iterdir()):
            if item.name.startswith(_LINUX_OSS_BASE_LIB_PREFIXES):
                extra_base_libs.append(item)

    n_oss_libs = _copy_elf_closure(
        kept_oss_seeds,
        src_lib_dir=oss_lib_src,
        dst_lib_dir=oss_dst / "lib",
        src_root=oss_root,
        dst_root=oss_dst,
        extra_seed_libs=extra_base_libs,
    )
    print(f"[prune-linux] OSS CAD Suite: {len(kept_oss_seeds)} seeds, {n_oss_libs} runtime libs copied")

    # Create thin wrappers in <out>/bin/ for OSS CAD Suite tools
    for tool in ("yosys", "yosys-abc", "yosys-config", "verilator", "verilator_bin"):
        if (oss_dst / "bin" / tool).exists():
            _write_posix_wrapper(out_dir / "bin" / tool, f"../opt/oss-cad-suite/bin/{tool}")

    # 2. Stage LLVM tools natively in <out>/bin/ and <out>/lib/
    llvm_tools = ("opt", "llc", "llvm-link", "clang", "llvm-nm")
    llvm_seeds: list[Path] = []
    for tool in llvm_tools:
        src_tool = llvm_root / "bin" / tool
        if not (src_tool.exists() or src_tool.is_symlink()):
            raise FileNotFoundError(f"Expected LLVM binary not found in {llvm_root / 'bin'}: {tool}")
        real_tool = src_tool.resolve()
        dst_tool = out_dir / "bin" / tool
        dst_tool.parent.mkdir(parents=True, exist_ok=True)
        # Materialize as regular executable so `clang` (often symlinked to `clang-21`) never dangles
        shutil.copy2(real_tool, dst_tool)
        os.chmod(dst_tool, 0o755)
        llvm_seeds.append(real_tool)

    # Copy any shared libraries LLVM binaries need from <llvm_root>/lib
    llvm_lib_src = llvm_root / "lib"
    n_llvm_libs = _copy_elf_closure(
        llvm_seeds,
        src_lib_dir=llvm_lib_src,
        dst_lib_dir=out_dir / "lib",
        src_root=llvm_root,
        dst_root=out_dir,
    )
    print(f"[prune-linux] LLVM: {len(llvm_seeds)} binaries, {n_llvm_libs} shared libs copied")

    # Copy clang resource headers (stddef.h / stdint.h) so freestanding C RefModels compile cleanly
    clang_lib_dir = llvm_root / "lib" / "clang"
    if clang_lib_dir.is_dir():
        for inc_dir in clang_lib_dir.glob("*/include"):
            rel_inc = inc_dir.relative_to(llvm_root)
            shutil.copytree(inc_dir, out_dir / rel_inc, symlinks=False, dirs_exist_ok=True)

    _copy_licenses(repo_root, out_dir, (oss_root, llvm_root))
    meta_out = {
        "toolchain_version": version,
        "platform": "linux-x64",
        "upstream": upstream_meta,
    }
    (out_dir / ".rtljet-toolchain-upstream.json").write_text(
        json.dumps(meta_out, indent=2) + "\n", encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# Pure-Python PE32 / PE32+ Import Table Parser (for Windows DLL closure)
# ---------------------------------------------------------------------------


def _pe_imported_dlls(path: Path) -> list[str]:
    """Return DLL names from the PE import directory table of a Windows .exe/.dll."""
    try:
        data = path.read_bytes()
    except OSError:
        return []
    if len(data) < 0x40 or data[:2] != b"MZ":
        return []
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_off + 24 > len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
        return []
    num_sections = struct.unpack_from("<H", data, pe_off + 6)[0]
    opt_size = struct.unpack_from("<H", data, pe_off + 20)[0]
    opt_off = pe_off + 24
    if opt_off + opt_size > len(data) or opt_size < 112:
        return []
    magic = struct.unpack_from("<H", data, opt_off)[0]
    if magic == 0x20B:  # PE32+
        dd_off = opt_off + 112
    elif magic == 0x10B:  # PE32
        dd_off = opt_off + 96
    else:
        return []
    # DataDirectory[1] is Import Table (each entry is 8 bytes: RVA, Size)
    if dd_off + 16 > len(data):
        return []
    imp_rva, imp_size = struct.unpack_from("<II", data, dd_off + 8)
    if imp_rva == 0 or imp_size == 0:
        return []

    sec_off = opt_off + opt_size
    sections: list[tuple[int, int, int, int]] = []
    for i in range(num_sections):
        so = sec_off + i * 40
        if so + 40 > len(data):
            break
        vsize, vaddr, rsize, rptr = struct.unpack_from("<IIII", data, so + 8)
        sections.append((vaddr, max(vsize, rsize), rptr, rsize))

    def _rva_to_off(rva: int) -> int | None:
        for vaddr, span, rptr, rsize in sections:
            if vaddr <= rva < vaddr + span:
                delta = rva - vaddr
                if delta < rsize:
                    return rptr + delta
        return None

    imp_file_off = _rva_to_off(imp_rva)
    if imp_file_off is None:
        return []

    dlls: list[str] = []
    cur = imp_file_off
    while cur + 20 <= len(data):
        ilt_rva, _ts, _fwd, name_rva, iat_rva = struct.unpack_from("<IIIII", data, cur)
        if ilt_rva == 0 and name_rva == 0 and iat_rva == 0:
            break
        name_off = _rva_to_off(name_rva)
        if name_off is not None:
            end = data.find(b"\x00", name_off, min(len(data), name_off + 512))
            if end != -1:
                try:
                    dlls.append(data[name_off:end].decode("ascii"))
                except UnicodeDecodeError:
                    pass
        cur += 20
    return dlls


def _find_windows_binary(roots: Iterable[Path], name: str) -> Path:
    low = name.lower()
    matches: list[Path] = []
    for root in roots:
        for sub in ("lib", "bin", "."):
            cand_dir = root / sub if sub != "." else root
            if not cand_dir.is_dir():
                continue
            for p in cand_dir.iterdir():
                if p.is_file() and p.name.lower() == low:
                    matches.append(p)
    if not matches:
        raise FileNotFoundError(f"Could not locate Windows binary '{name}' in {[str(r) for r in roots]}")
    # Prefer the largest matching binary (avoids picking thin launcher stubs over real executables)
    matches.sort(key=lambda p: p.stat().st_size, reverse=True)
    return matches[0]


def prune_windows(
    *,
    oss_root: Path,
    llvm_root: Path,
    out_dir: Path,
    repo_root: Path,
    upstream_meta: dict,
    version: str,
    include_clang: bool = False,
) -> None:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    bin_dir = out_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    # 1. Copy OSS CAD Suite Yosys + ABC + share/yosys
    oss_exes = ("yosys.exe", "yosys-abc.exe")
    seed_pe: list[Path] = []
    for exe in oss_exes:
        src = _find_windows_binary((oss_root,), exe)
        dst = bin_dir / exe
        shutil.copy2(src, dst)
        seed_pe.append(dst)

    yosys_share = oss_root / "share" / "yosys"
    if not yosys_share.is_dir():
        raise FileNotFoundError(f"Expected share/yosys directory not found in {oss_root}")
    shutil.copytree(yosys_share, out_dir / "share" / "yosys", symlinks=False, dirs_exist_ok=True)

    # 2. Copy LLVM Windows tools (opt, llc, llvm-link, optional clang)
    llvm_exes = ["opt.exe", "llc.exe", "llvm-link.exe"]
    if include_clang:
        llvm_exes.append("clang.exe")
    for exe in llvm_exes:
        src = _find_windows_binary((llvm_root,), exe)
        dst = bin_dir / exe
        shutil.copy2(src, dst)
        seed_pe.append(dst)

    if include_clang:
        clang_lib_dir = llvm_root / "lib" / "clang"
        if clang_lib_dir.is_dir():
            for inc_dir in clang_lib_dir.glob("*/include"):
                rel_inc = inc_dir.relative_to(llvm_root)
                shutil.copytree(inc_dir, out_dir / rel_inc, symlinks=False, dirs_exist_ok=True)

    # 3. Build case-insensitive DLL search index across OSS CAD Suite and LLVM bin/lib dirs
    dll_index: dict[str, Path] = {}
    for search_dir in (
        oss_root / "lib",
        oss_root / "bin",
        llvm_root / "bin",
        llvm_root / "lib",
    ):
        if not search_dir.is_dir():
            continue
        for item in sorted(search_dir.iterdir()):
            if item.is_file() and item.suffix.lower() == ".dll":
                dll_index.setdefault(item.name.lower(), item)

    # Compute transitive DLL closure directly into <out>/bin/
    queue: deque[Path] = deque(seed_pe)
    scanned: set[Path] = set()
    copied_dlls = 0
    while queue:
        cur = queue.popleft()
        if cur in scanned:
            continue
        scanned.add(cur)
        for dll_name in _pe_imported_dlls(cur):
            low = dll_name.lower()
            if low in _WINDOWS_SYSTEM_DLLS or low.startswith(("api-ms-win-", "ext-ms-win-")):
                continue
            src_dll = dll_index.get(low)
            if src_dll is None:
                continue
            dst_dll = bin_dir / src_dll.name
            if not dst_dll.exists():
                shutil.copy2(src_dll, dst_dll)
                copied_dlls += 1
                queue.append(dst_dll)

    print(f"[prune-windows] {len(seed_pe)} executables, {copied_dlls} runtime DLLs copied into bin/")

    _copy_licenses(repo_root, out_dir, (oss_root, llvm_root))
    meta_out = {
        "toolchain_version": version,
        "platform": "windows-x64",
        "include_clang": include_clang,
        "upstream": upstream_meta,
    }
    (out_dir / ".rtljet-toolchain-upstream.json").write_text(
        json.dumps(meta_out, indent=2) + "\n", encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--platform", required=True, choices=("linux-x64", "windows-x64"))
    ap.add_argument("--oss-root", required=True, type=Path)
    ap.add_argument("--llvm-root", required=True, type=Path)
    ap.add_argument("--out-dir", required=True, type=Path)
    ap.add_argument("--repo-root", required=True, type=Path)
    ap.add_argument("--upstream-meta", required=True, type=Path)
    ap.add_argument("--version", required=True)
    ap.add_argument("--include-clang", action="store_true")
    args = ap.parse_args(argv)

    meta = json.loads(args.upstream_meta.read_text(encoding="utf-8"))
    if args.platform == "linux-x64":
        prune_linux(
            oss_root=args.oss_root.resolve(),
            llvm_root=args.llvm_root.resolve(),
            out_dir=args.out_dir.resolve(),
            repo_root=args.repo_root.resolve(),
            upstream_meta=meta,
            version=args.version,
        )
    else:
        prune_windows(
            oss_root=args.oss_root.resolve(),
            llvm_root=args.llvm_root.resolve(),
            out_dir=args.out_dir.resolve(),
            repo_root=args.repo_root.resolve(),
            upstream_meta=meta,
            version=args.version,
            include_clang=args.include_clang,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
