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
import tempfile
import urllib.parse
from collections import deque
from collections.abc import Iterable
from pathlib import Path
from typing import Any

_MSYS2_SRC_SCHEME = "https"
_MSYS2_SRC_HOST = "repo.msys2.org"
_COPYLEFT_RE = re.compile(r"\b(?:A?L?GPL|MPL|GFDL|CDDL|CPL|EPL|CYGWIN)\b|CUSTOM", re.IGNORECASE)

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


def _copy_licenses(
    repo_root: Path,
    out_dir: Path,
    *,
    oss_root: Path,
    llvm_root: Path,
    include_linux_common_licenses: bool = False,
) -> None:
    lic_dir = out_dir / "THIRD_PARTY_LICENSES"
    lic_dir.mkdir(parents=True, exist_ok=True)
    for name in ("LICENSE", "THIRD_PARTY_NOTICE.md"):
        src = repo_root / name
        if src.is_file():
            shutil.copy2(src, lic_dir / name)

    for label, udir in (("oss-cad-suite", oss_root), ("llvm", llvm_root)):
        if not udir.is_dir():
            continue
        sub_dst = lic_dir / label
        for pat in ("LICENSE*", "COPYING*", "NOTICE*", "VERSION"):
            for p in sorted(udir.glob(pat)):
                if p.is_file():
                    sub_dst.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, sub_dst / p.name)
        share_lic = udir / "share" / "licenses"
        if share_lic.is_dir():
            shutil.copytree(share_lic, sub_dst / "share_licenses", symlinks=False, dirs_exist_ok=True)

    if include_linux_common_licenses:
        common_src = Path("/usr/share/common-licenses")
        if common_src.is_dir():
            common_dst = lic_dir / "common-licenses"
            for name in ("GPL-3", "LGPL-3", "LGPL-2.1", "Artistic", "Apache-2.0"):
                p = common_src / name
                if p.is_file():
                    common_dst.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, common_dst / name)


def _list_bundled_runtime_libs(out_dir: Path) -> list[str]:
    libs: list[str] = []
    for p in sorted(out_dir.rglob("*")):
        if not p.is_file() and not p.is_symlink():
            continue
        rel = p.relative_to(out_dir).as_posix()
        low = p.name.lower()
        if low.endswith(".dll") or ".so" in low:
            libs.append(rel)
    return libs


def _write_compliance_docs(
    *,
    out_dir: Path,
    platform_key: str,
    version: str,
    upstream_meta: dict[str, Any],
    msys2_packages: list[dict[str, Any]] | None = None,
    compliance_meta_out: Path | None = None,
) -> dict[str, Any]:
    lic_dir = out_dir / "THIRD_PARTY_LICENSES"
    lic_dir.mkdir(parents=True, exist_ok=True)

    bundled_libs = _list_bundled_runtime_libs(out_dir)
    (lic_dir / "BUNDLED_RUNTIME_LIBS.txt").write_text(
        "\n".join(bundled_libs) + ("\n" if bundled_libs else ""),
        encoding="utf-8",
    )

    oss = upstream_meta.get("oss_cad_suite", {})
    llvm = upstream_meta.get("llvm", {})
    lines = [
        f"# Corresponding Source & Licensing Provenance ({platform_key} / {version})",
        "",
        "This archive redistributes unmodified, trimmed subsets of open-source toolchain binaries.",
        "Complete license texts for redistributed components are located in this `THIRD_PARTY_LICENSES/` directory.",
        "",
        "## 1. Upstream Binary Provenance",
        "",
        f"- **OSS CAD Suite**: tag `{oss.get('tag', 'unknown')}`, archive `{oss.get('filename', 'unknown')}`",
        f"  - Upstream URL: {oss.get('url', 'unknown')}",
        f"  - SHA-256: `{oss.get('sha256', 'unknown')}`",
        "  - Build recipes & source provenance: https://github.com/YosysHQ/oss-cad-suite-build",
        f"- **LLVM Project**: tag `{llvm.get('tag', 'unknown')}`, archive `{llvm.get('filename', 'unknown')}`",
        f"  - Upstream URL: {llvm.get('url', 'unknown')}",
        f"  - SHA-256: `{llvm.get('sha256', 'unknown')}`",
        "  - License: `Apache-2.0 WITH LLVM-exception`",
        "",
    ]

    if msys2_packages:
        src_bundle = f"rtljet-toolchain-windows-x64-sources-{version}.tar"
        copyleft_cnt = sum(1 for p in msys2_packages if p.get("is_copyleft"))
        lines.extend([
            "## 2. Exact Corresponding Source for Bundled MSYS2 / GNU / Verilator Components (GPLv3 / LGPL)",
            "",
            f"- **Companion source bundle in this release (`{version}`)**: `{src_bundle}`",
            (
                "- **Package inventory & per-package licenses**: `THIRD_PARTY_LICENSES/MSYS2_PACKAGES.json`, "
                "`THIRD_PARTY_LICENSES/MSYS2_PACKAGES.txt`, and `THIRD_PARTY_LICENSES/msys2/`"
            ),
            f"- **Matched MSYS2 binary packages**: {len(msys2_packages)} total ({copyleft_cnt} copyleft/custom)",
            (
                "- The companion source bundle is hosted directly alongside this binary archive in the same "
                "GitHub Release tag (`rtljet/rtljet-toolchain`) and contains the exact upstream MSYS2 "
                "`*.src.tar.zst` archives (sources + patches + PKGBUILD recipes) matching every installed package."
            ),
            "",
        ])

    lines.extend([
        "## 3. Written Offer for Corresponding Source (GPL / LGPL)",
        "",
        "For any component distributed under the GNU GPL or GNU LGPL, you may obtain the complete",
        "machine-readable Corresponding Source directly from the same release tag at `rtljet/rtljet-toolchain`",
        "or by opening an issue on the `rtljet/rtljet-toolchain` repository referencing this release version",
        f"(`{version}`). This offer is valid for at least three (3) years from the date of distribution.",
        "",
    ])
    (lic_dir / "CORRESPONDING_SOURCE.md").write_text("\n".join(lines), encoding="utf-8")

    compliance_record: dict[str, Any] = {
        "schema_version": 1,
        "toolchain_version": version,
        "platform": platform_key,
        "upstream": upstream_meta,
        "bundled_runtime_lib_count": len(bundled_libs),
        "bundled_runtime_libs": bundled_libs,
        "msys2_packages": msys2_packages or [],
    }
    if compliance_meta_out is not None:
        compliance_meta_out.parent.mkdir(parents=True, exist_ok=True)
        compliance_meta_out.write_text(
            json.dumps(compliance_record, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"[compliance] Wrote compliance metadata -> {compliance_meta_out}")
    return compliance_record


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
    compliance_meta_out: Path | None = None,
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

    _copy_licenses(
        repo_root,
        out_dir,
        oss_root=oss_root,
        llvm_root=llvm_root,
        include_linux_common_licenses=True,
    )
    _write_compliance_docs(
        out_dir=out_dir,
        platform_key="linux-x64",
        version=version,
        upstream_meta=upstream_meta,
        compliance_meta_out=compliance_meta_out,
    )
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


def _copy_pe_dll_closure(
    seed_pe: Iterable[Path],
    *,
    search_dirs: Iterable[Path],
    dst_dir: Path,
    copied_sources: list[Path] | None = None,
) -> int:
    """Copy transitive non-system PE DLL dependencies for `seed_pe` into `dst_dir`."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    dll_index: dict[str, Path] = {}
    for search_dir in search_dirs:
        if not search_dir.is_dir():
            continue
        for item in sorted(search_dir.iterdir()):
            if item.is_file() and item.suffix.lower() == ".dll":
                dll_index.setdefault(item.name.lower(), item)

    queue: deque[Path] = deque(seed_pe)
    scanned: set[Path] = set()
    copied = 0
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
            dst_dll = dst_dir / src_dll.name
            if not dst_dll.exists():
                shutil.copy2(src_dll, dst_dll)
                if copied_sources is not None:
                    copied_sources.append(src_dll)
                copied += 1
                queue.append(dst_dll)
    return copied


def _c_escape_str(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _compile_win_shim(
    *,
    gcc_exe: Path,
    ucrt_bin_dir: Path,
    shim_c: Path,
    out_exe: Path,
    target_rel: str,
    prepend_path_rel: str | None = None,
    verilator_root_rel: str | None = None,
    make_rel: str | None = None,
) -> None:
    """Compile a self-contained Win32 native launcher shim into `out_exe`."""
    out_exe.parent.mkdir(parents=True, exist_ok=True)
    cfg_lines = [f'#define SHIM_TARGET_REL "{_c_escape_str(target_rel)}"']
    if prepend_path_rel:
        cfg_lines.append(f'#define SHIM_PREPEND_PATH_REL "{_c_escape_str(prepend_path_rel)}"')
    if verilator_root_rel:
        cfg_lines.append(f'#define SHIM_VERILATOR_ROOT_REL "{_c_escape_str(verilator_root_rel)}"')
    if make_rel:
        cfg_lines.append(f'#define SHIM_MAKE_REL "{_c_escape_str(make_rel)}"')

    env = os.environ.copy()
    env["PATH"] = f"{ucrt_bin_dir}{os.pathsep}{env.get('PATH', '')}"

    with tempfile.TemporaryDirectory(prefix="rtljet_shim_") as td:
        td_p = Path(td)
        (td_p / "shim_cfg.h").write_text("\n".join(cfg_lines) + "\n", encoding="utf-8")
        cmd = [
            str(gcc_exe),
            "-Os",
            "-s",
            "-municode",
            "-static-libgcc",
            f"-I{td_p}",
            str(shim_c),
            "-o",
            str(out_exe),
        ]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to compile Windows shim {out_exe.name} (rc={proc.returncode}):\n"
                f"{proc.stdout}\n{proc.stderr}"
            )


def _patch_windows_verilated_mk(verilated_mk: Path, *, has_libatomic: bool = True) -> None:
    """Patch MSYS2 verilated.mk for portable Windows python, static runtimes, and GCC compatibility."""
    if not verilated_mk.is_file():
        return
    txt = verilated_mk.read_text(encoding="utf-8")
    # Avoid invoking broken Microsoft Store `python3.exe` alias; honor PYTHON3 env var if set
    txt = re.sub(r"^PYTHON3\s*=\s*.*$", "PYTHON3 ?= python", txt, flags=re.MULTILINE)

    if not has_libatomic:
        # Newer MSYS2/GCC toolchains (e.g. GCC 16 UCRT64) may not ship a separate libatomic archive
        txt = re.sub(r"[ \t]+-latomic(?=[ \t\r]|$)", "", txt, flags=re.MULTILINE)
        txt = re.sub(r"(?<==)[ \t]*-latomic(?=[ \t\r]|$)", "", txt, flags=re.MULTILINE)
        print("[prune-windows] libatomic not found in UCRT64; stripped -latomic from verilated.mk")

    # Append directly to CPPFLAGS/LDFLAGS (works across all Verilator 5.x versions):
    # -DVL_TIME_CONTEXT avoids PE/COFF undefined weak symbol errors on legacy sc_time_stamp()
    # -static-libgcc -static-libstdc++ ensures compiled V<top>.exe runs without MinGW DLLs
    static_marker = "# rtljet-toolchain standalone runtime linkage"
    if static_marker not in txt:
        txt = (
            txt.rstrip()
            + f"\n\n{static_marker}\n"
            + "CPPFLAGS += -DVL_TIME_CONTEXT\n"
            + "LDFLAGS += -static-libgcc -static-libstdc++\n"
        )
    verilated_mk.write_text(txt, encoding="utf-8")


_WINDOWS_UCRT_BINS = (
    "verilator_bin.exe",
    "g++.exe",
    "gcc.exe",
    "cpp.exe",
    "ar.exe",
    "nm.exe",
    "ld.exe",
    "ld.bfd.exe",
    "as.exe",
    "ranlib.exe",
    "strip.exe",
    "objdump.exe",
    "mingw32-make.exe",
)

_WINDOWS_POSIX_REQUIRED = (
    "sh.exe",
    "cat.exe",
    "xargs.exe",
    "rm.exe",
    "mkdir.exe",
    "uname.exe",
)

_WINDOWS_POSIX_OPTIONAL = (
    "bash.exe",
    "cp.exe",
    "mv.exe",
    "sed.exe",
    "tr.exe",
    "echo.exe",
    "true.exe",
    "false.exe",
    "dirname.exe",
    "basename.exe",
    "cygpath.exe",
    "which.exe",
    "expr.exe",
    "test.exe",
)

_UCRT_LIB_SKIP_DIRS = frozenset({
    "cmake",
    "pkgconfig",
    "perl5",
    "terminfo",
    "girepository-1.0",
    "gettext",
    "itcl4",
    "sqlite3",
    "tdbc",
})


def _parse_pacman_sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    cur_key: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            cur_key = None
            continue
        if line.startswith("%") and line.endswith("%") and len(line) > 2:
            cur_key = line[1:-1]
            sections.setdefault(cur_key, [])
        elif cur_key is not None:
            sections[cur_key].append(line)
    return sections


def _load_msys2_pacman_db(msys2_root: Path) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Parse MSYS2 local pacman DB (`var/lib/pacman/local/*/desc` and `files`)."""
    local_db = msys2_root / "var" / "lib" / "pacman" / "local"
    if not local_db.is_dir():
        raise FileNotFoundError(f"MSYS2 pacman local database not found at {local_db}")

    packages: dict[str, dict[str, Any]] = {}
    file_to_pkg: dict[str, str] = {}
    for entry in sorted(local_db.iterdir()):
        if not entry.is_dir():
            continue
        desc_p = entry / "desc"
        if not desc_p.is_file():
            continue
        desc_sec = _parse_pacman_sections(desc_p.read_text(encoding="utf-8", errors="replace"))
        names = desc_sec.get("NAME", [])
        versions = desc_sec.get("VERSION", [])
        if not names or not versions:
            continue
        name = names[0]
        version = versions[0]
        base = (desc_sec.get("BASE") or [name])[0]
        licenses = desc_sec.get("LICENSE", [])
        url = (desc_sec.get("URL") or [""])[0]
        desc_txt = (desc_sec.get("DESC") or [""])[0]

        pkg_files: list[str] = []
        files_p = entry / "files"
        if files_p.is_file():
            files_sec = _parse_pacman_sections(files_p.read_text(encoding="utf-8", errors="replace"))
            for rel in files_sec.get("FILES", []):
                norm = rel.replace("\\", "/").lstrip("/")
                if not norm or norm.endswith("/"):
                    continue
                pkg_files.append(norm)
                file_to_pkg[norm.lower()] = name

        packages[name] = {
            "name": name,
            "base": base,
            "version": version,
            "desc": desc_txt,
            "url": url,
            "licenses": licenses,
            "files": pkg_files,
        }
    return packages, file_to_pkg


def _is_copyleft_license(licenses: Iterable[str]) -> bool:
    lics = [s.strip() for s in licenses if s.strip()]
    if not lics:
        return True
    return any(_COPYLEFT_RE.search(lic) is not None for lic in lics)


def _collect_windows_msys2_compliance(
    msys2_root: Path,
    staged_src_paths: Iterable[Path],
    out_dir: Path,
) -> list[dict[str, Any]]:
    """Map every staged MSYS2 file to its pacman package, copy all licenses, and emit SBOM."""
    packages, file_to_pkg = _load_msys2_pacman_db(msys2_root)
    msys2_res = msys2_root.resolve()

    matched_counts: dict[str, int] = {}
    unmatched: list[str] = []
    seen_rels: set[str] = set()
    for src_p in staged_src_paths:
        try:
            rel = src_p.resolve().relative_to(msys2_res).as_posix()
        except ValueError:
            continue
        rel_low = rel.lower()
        if rel_low in seen_rels:
            continue
        seen_rels.add(rel_low)
        owner = file_to_pkg.get(rel_low)
        if owner is not None:
            matched_counts[owner] = matched_counts.get(owner, 0) + 1
        else:
            unmatched.append(rel)

    if not matched_counts:
        raise RuntimeError(
            f"Matched 0 MSYS2 pacman packages out of {len(seen_rels)} staged files under {msys2_root}"
        )

    by_base: dict[str, list[dict[str, Any]]] = {}
    for pkg in packages.values():
        by_base.setdefault(pkg["base"], []).append(pkg)

    lic_base_dir = out_dir / "THIRD_PARTY_LICENSES" / "msys2"
    lic_base_dir.mkdir(parents=True, exist_ok=True)

    sbom: list[dict[str, Any]] = []
    total_lic_files = 0

    for pkg_name in sorted(matched_counts):
        pkg = packages[pkg_name]
        base = str(pkg["base"])
        pkg_ver = str(pkg["version"])
        repo = "mingw" if (pkg_name.startswith("mingw-w64-") or base.startswith("mingw-w64-")) else "msys"
        src_filename = f"{base}-{pkg_ver}.src.tar.zst"
        src_url = (
            f"{_MSYS2_SRC_SCHEME}://{_MSYS2_SRC_HOST}/{repo}/sources/"
            f"{urllib.parse.quote(src_filename, safe='-._~+')}"
        )

        # Collect license files from this package AND sibling installed packages sharing the same pkgbase
        lic_candidates: list[str] = []
        seen_lic_rels: set[str] = set()
        for sib in by_base.get(base, [pkg]):
            for frel in sib["files"]:
                low = frel.lower()
                if ("/share/licenses/" in low or low.startswith("share/licenses/")) and low not in seen_lic_rels:
                    seen_lic_rels.add(low)
                    lic_candidates.append(frel)

        copied_lics: list[str] = []
        pkg_lic_dst = lic_base_dir / pkg_name
        for frel in sorted(lic_candidates):
            src_lic = msys2_root / frel
            if not src_lic.is_file():
                continue
            low = frel.lower()
            idx = low.find("share/licenses/")
            sub_rel = frel[idx + len("share/licenses/") :] if idx >= 0 else src_lic.name
            dst_lic = pkg_lic_dst / sub_rel
            dst_lic.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_lic, dst_lic)
            copied_lics.append(dst_lic.relative_to(out_dir).as_posix())
            total_lic_files += 1

        sbom.append({
            "name": pkg_name,
            "base": base,
            "version": pkg_ver,
            "desc": pkg["desc"],
            "url": pkg["url"],
            "licenses": pkg["licenses"],
            "is_copyleft": _is_copyleft_license(pkg["licenses"]),
            "repo": repo,
            "source_filename": src_filename,
            "source_url": src_url,
            "staged_file_count": matched_counts[pkg_name],
            "license_files": copied_lics,
        })

    lic_dir = out_dir / "THIRD_PARTY_LICENSES"
    (lic_dir / "MSYS2_PACKAGES.json").write_text(
        json.dumps(sbom, indent=2) + "\n",
        encoding="utf-8",
    )

    txt_lines = [
        "# Bundled MSYS2 Packages (Exact Installed Versions & Licenses)",
        "#",
        f"# Matched {len(sbom)} packages from {len(seen_rels)} staged files ({len(unmatched)} unmatched).",
        "#",
        "PACKAGE\tVERSION\tBASE\tREPO\tCOPYLEFT\tLICENSES\tSOURCE_ARCHIVE",
    ]
    for item in sbom:
        lic_str = ", ".join(item["licenses"]) if item["licenses"] else "UNKNOWN"
        txt_lines.append(
            f"{item['name']}\t{item['version']}\t{item['base']}\t{item['repo']}\t"
            f"{'yes' if item['is_copyleft'] else 'no'}\t{lic_str}\t{item['source_filename']}"
        )
    (lic_dir / "MSYS2_PACKAGES.txt").write_text("\n".join(txt_lines) + "\n", encoding="utf-8")

    copyleft_bases = sorted({(p["repo"], p["base"], p["version"]) for p in sbom if p["is_copyleft"]})
    all_bases = sorted({(p["repo"], p["base"], p["version"]) for p in sbom})
    print(
        f"[compliance-msys2] Matched {len(sbom)} packages ({len(all_bases)} unique source bases, "
        f"{len(copyleft_bases)} copyleft), copied {total_lic_files} license files "
        f"({len(unmatched)} unmatched staged files)"
    )
    if unmatched:
        print(f"[compliance-msys2] Sample unmatched staged files: {unmatched[:10]}")
    return sbom


def _stage_windows_msys2(msys2_root: Path, out_dir: Path) -> list[Path]:
    """Stage isolated UCRT64 (Verilator + GCC + Make + zlib/lz4/zstd) and minimal MSYS POSIX tools.

    Returns the list of source file paths under `msys2_root` that were staged into `out_dir`.
    """
    ucrt_src = msys2_root / "ucrt64"
    msys_usr_bin = msys2_root / "usr" / "bin"
    if not (ucrt_src / "bin").is_dir():
        raise FileNotFoundError(f"MSYS2 UCRT64 bin directory not found under {msys2_root}")
    if not msys_usr_bin.is_dir():
        raise FileNotFoundError(f"MSYS2 usr/bin directory not found under {msys2_root}")

    staged_src_files: list[Path] = []

    def _record_tree(src_tree: Path) -> None:
        if src_tree.is_dir():
            staged_src_files.extend(p for p in src_tree.rglob("*") if p.is_file())

    ucrt_dst = out_dir / "opt" / "ucrt64"
    ucrt_bin_dst = ucrt_dst / "bin"
    ucrt_bin_dst.mkdir(parents=True, exist_ok=True)

    # 1. Copy UCRT64 executables
    ucrt_seeds: list[Path] = []
    for name in _WINDOWS_UCRT_BINS:
        src = ucrt_src / "bin" / name
        if not src.is_file():
            if name in ("ld.bfd.exe", "strip.exe", "objdump.exe"):
                continue
            raise FileNotFoundError(f"Expected MSYS2 UCRT64 binary not found: {src}")
        dst = ucrt_bin_dst / name
        shutil.copy2(src, dst)
        staged_src_files.append(src)
        ucrt_seeds.append(dst)

    # Provide `make.exe` as a direct copy of native Win32 `mingw32-make.exe`
    shutil.copy2(ucrt_bin_dst / "mingw32-make.exe", ucrt_bin_dst / "make.exe")

    # 2. Copy UCRT64 headers (skip unrelated python/tcl/tk headers if present)
    inc_src = ucrt_src / "include"
    if inc_src.is_dir():
        inc_dst = ucrt_dst / "include"
        inc_dst.mkdir(parents=True, exist_ok=True)
        for item in sorted(inc_src.iterdir()):
            low = item.name.lower()
            if item.is_dir() and low.startswith(("python", "tcl", "tk", "perl")):
                continue
            if item.is_dir():
                shutil.copytree(item, inc_dst / item.name, symlinks=False, dirs_exist_ok=True)
                _record_tree(item)
            elif item.is_file():
                shutil.copy2(item, inc_dst / item.name)
                staged_src_files.append(item)

    # 3. Copy UCRT64 libraries + GCC internal compiler binaries (cc1, cc1plus, collect2, lto1)
    lib_src = ucrt_src / "lib"
    lib_dst = ucrt_dst / "lib"
    lib_dst.mkdir(parents=True, exist_ok=True)
    static_prefer_stems = {"libz", "liblz4", "libzstd", "libwinpthread", "libpthread", "libatomic"}
    if lib_src.is_dir():
        for item in sorted(lib_src.iterdir()):
            low = item.name.lower()
            if item.is_dir():
                if low in _UCRT_LIB_SKIP_DIRS or low.startswith(("python", "tcl", "tk")):
                    continue
                if low in ("gcc", "bfd-plugins"):
                    shutil.copytree(item, lib_dst / item.name, symlinks=False, dirs_exist_ok=True)
                    _record_tree(item)
            elif item.is_file():
                if low.endswith(".dll.a"):
                    stem = low[: -len(".dll.a")]
                    if stem in static_prefer_stems and (lib_src / f"{stem}.a").is_file():
                        # Force static archive linkage so compiled V<top>.exe runs without MinGW DLLs
                        continue
                if low.endswith((".a", ".o", ".def")):
                    shutil.copy2(item, lib_dst / item.name)
                    staged_src_files.append(item)

    # Copy target triple sysroot dir if present
    triple_src = ucrt_src / "x86_64-w64-mingw32"
    if triple_src.is_dir():
        shutil.copytree(triple_src, ucrt_dst / "x86_64-w64-mingw32", symlinks=False, dirs_exist_ok=True)
        _record_tree(triple_src)
        triple_lib = ucrt_dst / "x86_64-w64-mingw32" / "lib"
        if triple_lib.is_dir():
            for dll_a in list(triple_lib.glob("*.dll.a")):
                stem = dll_a.name.lower()[: -len(".dll.a")]
                if stem in static_prefer_stems and (triple_lib / f"{stem}.a").is_file():
                    dll_a.unlink()

    # Scan GCC internal executables (cc1plus.exe, cc1.exe, collect2.exe, lto1.exe) for DLL closure
    gcc_lib_dst = lib_dst / "gcc"
    if gcc_lib_dst.is_dir():
        # Force static libatomic if both .a and .dll.a exist inside lib/gcc
        for dll_a in list(gcc_lib_dst.rglob("libatomic.dll.a")):
            if (dll_a.parent / "libatomic.a").is_file():
                dll_a.unlink()
        ucrt_seeds.extend(gcc_lib_dst.rglob("*.exe"))

    # Locate libatomic anywhere in ucrt_src if not already staged in lib_dst / lib/gcc
    def _has_staged_libatomic() -> bool:
        if (lib_dst / "libatomic.a").is_file() or (lib_dst / "libatomic.dll.a").is_file():
            return True
        return gcc_lib_dst.is_dir() and any(
            p.name.lower() in ("libatomic.a", "libatomic.dll.a") for p in gcc_lib_dst.rglob("libatomic*")
        )

    if not _has_staged_libatomic():
        for cand in sorted(ucrt_src.rglob("libatomic.a")):
            if cand.is_file():
                shutil.copy2(cand, lib_dst / "libatomic.a")
                staged_src_files.append(cand)
                print(f"[prune-windows] Found libatomic.a at {cand.relative_to(ucrt_src)}")
                break
        else:
            for cand in sorted(ucrt_src.rglob("libatomic.dll.a")):
                if cand.is_file():
                    shutil.copy2(cand, lib_dst / "libatomic.dll.a")
                    staged_src_files.append(cand)
                    print(f"[prune-windows] Found libatomic.dll.a at {cand.relative_to(ucrt_src)}")
                    for dll in sorted((ucrt_src / "bin").glob("libatomic*.dll")):
                        shutil.copy2(dll, ucrt_bin_dst / dll.name)
                        staged_src_files.append(dll)
                    break

    has_libatomic = _has_staged_libatomic()
    key_libs = sorted(
        p.name
        for p in lib_dst.iterdir()
        if p.is_file()
        and any(p.name.lower().startswith(s) for s in ("libz.", "liblz4", "libzstd", "libpthread", "libwinpthread", "libatomic"))
    )
    print(f"[prune-windows] Key UCRT64 libs staged: {key_libs} (has_libatomic={has_libatomic})")

    n_ucrt_dlls = _copy_pe_dll_closure(
        ucrt_seeds,
        search_dirs=(ucrt_src / "bin",),
        dst_dir=ucrt_bin_dst,
        copied_sources=staged_src_files,
    )

    # 4. Copy Verilator share/ data & verilator_includer helper, then patch verilated.mk
    vshare_src = ucrt_src / "share" / "verilator"
    if not vshare_src.is_dir():
        raise FileNotFoundError(f"Expected Verilator share dir not found: {vshare_src}")
    vshare_dst = ucrt_dst / "share" / "verilator"
    shutil.copytree(vshare_src, vshare_dst, symlinks=False, dirs_exist_ok=True)
    _record_tree(vshare_src)

    includer_dst = vshare_dst / "bin" / "verilator_includer"
    if not includer_dst.is_file():
        for cand in (ucrt_src / "bin" / "verilator_includer", vshare_src / "bin" / "verilator_includer"):
            if cand.is_file():
                includer_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cand, includer_dst)
                staged_src_files.append(cand)
                break
    _patch_windows_verilated_mk(vshare_dst / "include" / "verilated.mk", has_libatomic=has_libatomic)

    # 5. Stage minimal MSYS2 POSIX utilities under canonical <root>/usr/bin layout so msys-2.0.dll resolves /tmp cleanly
    posix_dst = out_dir / "opt" / "posix"
    posix_bin = posix_dst / "usr" / "bin"
    posix_bin.mkdir(parents=True, exist_ok=True)
    (posix_dst / "tmp").mkdir(parents=True, exist_ok=True)
    (posix_dst / "tmp" / ".keep").write_text("", encoding="utf-8")
    (posix_dst / "etc").mkdir(parents=True, exist_ok=True)
    (posix_dst / "etc" / "fstab").write_text("# rtljet-toolchain minimal posix fstab\n", encoding="utf-8")

    posix_seeds: list[Path] = []
    for name in _WINDOWS_POSIX_REQUIRED:
        src = msys_usr_bin / name
        if not src.is_file():
            raise FileNotFoundError(f"Expected MSYS2 POSIX utility not found: {src}")
        dst = posix_bin / name
        shutil.copy2(src, dst)
        staged_src_files.append(src)
        posix_seeds.append(dst)
    for name in _WINDOWS_POSIX_OPTIONAL:
        src = msys_usr_bin / name
        if src.is_file():
            dst = posix_bin / name
            shutil.copy2(src, dst)
            staged_src_files.append(src)
            posix_seeds.append(dst)

    n_posix_dlls = _copy_pe_dll_closure(
        posix_seeds,
        search_dirs=(msys_usr_bin,),
        dst_dir=posix_bin,
        copied_sources=staged_src_files,
    )
    print(
        f"[prune-windows] UCRT64: {len(ucrt_seeds)} exes, {n_ucrt_dlls} DLLs; "
        f"POSIX: {len(posix_seeds)} utils, {n_posix_dlls} DLLs"
    )
    return staged_src_files


def prune_windows(
    *,
    oss_root: Path,
    llvm_root: Path,
    out_dir: Path,
    repo_root: Path,
    upstream_meta: dict,
    version: str,
    msys2_root: Path | None = None,
    compliance_meta_out: Path | None = None,
) -> None:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    bin_dir = out_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    full_mode = msys2_root is not None

    # 1. Stage OSS CAD Suite (isolated under opt/oss-cad-suite/ in full mode to avoid MinGW DLL clashes)
    oss_base = (out_dir / "opt" / "oss-cad-suite") if full_mode else out_dir
    oss_bin_dir = oss_base / "bin"
    oss_bin_dir.mkdir(parents=True, exist_ok=True)
    oss_seeds: list[Path] = []
    for exe in ("yosys.exe", "yosys-abc.exe"):
        src = _find_windows_binary((oss_root,), exe)
        dst = oss_bin_dir / exe
        shutil.copy2(src, dst)
        oss_seeds.append(dst)

    yosys_share = oss_root / "share" / "yosys"
    if not yosys_share.is_dir():
        raise FileNotFoundError(f"Expected share/yosys directory not found in {oss_root}")
    shutil.copytree(yosys_share, oss_base / "share" / "yosys", symlinks=False, dirs_exist_ok=True)
    n_oss_dlls = _copy_pe_dll_closure(
        oss_seeds,
        search_dirs=(oss_root / "lib", oss_root / "bin"),
        dst_dir=oss_bin_dir,
    )
    print(f"[prune-windows] OSS CAD Suite: {len(oss_seeds)} exes, {n_oss_dlls} DLLs")

    # 2. Stage LLVM tools (isolated under opt/llvm/ in full mode)
    llvm_base = (out_dir / "opt" / "llvm") if full_mode else out_dir
    llvm_bin_dir = llvm_base / "bin"
    llvm_bin_dir.mkdir(parents=True, exist_ok=True)
    llvm_exes = ("opt.exe", "llc.exe", "llvm-link.exe", "clang.exe", "llvm-nm.exe")
    llvm_seeds: list[Path] = []
    for exe in llvm_exes:
        src = _find_windows_binary((llvm_root,), exe)
        dst = llvm_bin_dir / exe
        shutil.copy2(src, dst)
        llvm_seeds.append(dst)

    clang_lib_dir = llvm_root / "lib" / "clang"
    if clang_lib_dir.is_dir():
        for inc_dir in clang_lib_dir.glob("*/include"):
            rel_inc = inc_dir.relative_to(llvm_root)
            shutil.copytree(inc_dir, llvm_base / rel_inc, symlinks=False, dirs_exist_ok=True)

    n_llvm_dlls = _copy_pe_dll_closure(
        llvm_seeds,
        search_dirs=(llvm_root / "bin", llvm_root / "lib"),
        dst_dir=llvm_bin_dir,
    )
    print(f"[prune-windows] LLVM: {len(llvm_seeds)} exes, {n_llvm_dlls} DLLs")

    # 3. Stage MSYS2 UCRT64 (Verilator + GCC + Make + zlib/lz4/zstd) + minimal POSIX helpers + compile native bin/*.exe shims
    msys2_packages: list[dict[str, Any]] = []
    if full_mode and msys2_root is not None:
        staged_msys2_files = _stage_windows_msys2(msys2_root, out_dir)
        ucrt_bin_live = msys2_root / "ucrt64" / "bin"
        gcc_live = ucrt_bin_live / "gcc.exe"
        shim_c = repo_root / "scripts" / "win_shim.c"

        shim_specs: list[tuple[str, str, str | None, str | None, str | None]] = [
            # (bin_name, target_rel, prepend_path_rel, verilator_root_rel, make_rel)
            ("yosys.exe", r"\opt\oss-cad-suite\bin\yosys.exe", r"\opt\oss-cad-suite\bin", None, None),
            ("yosys-abc.exe", r"\opt\oss-cad-suite\bin\yosys-abc.exe", r"\opt\oss-cad-suite\bin", None, None),
            ("opt.exe", r"\opt\llvm\bin\opt.exe", r"\opt\llvm\bin", None, None),
            ("llc.exe", r"\opt\llvm\bin\llc.exe", r"\opt\llvm\bin", None, None),
            ("llvm-link.exe", r"\opt\llvm\bin\llvm-link.exe", r"\opt\llvm\bin", None, None),
            ("llvm-nm.exe", r"\opt\llvm\bin\llvm-nm.exe", r"\opt\llvm\bin", None, None),
            (
                "verilator.exe",
                r"\opt\ucrt64\bin\verilator_bin.exe",
                r"\opt\ucrt64\bin;\opt\posix\usr\bin",
                r"\opt\ucrt64\share\verilator",
                r"\opt\ucrt64\bin\make.exe",
            ),
            (
                "verilator_bin.exe",
                r"\opt\ucrt64\bin\verilator_bin.exe",
                r"\opt\ucrt64\bin;\opt\posix\usr\bin",
                r"\opt\ucrt64\share\verilator",
                r"\opt\ucrt64\bin\make.exe",
            ),
            ("g++.exe", r"\opt\ucrt64\bin\g++.exe", r"\opt\ucrt64\bin", None, None),
            ("gcc.exe", r"\opt\ucrt64\bin\gcc.exe", r"\opt\ucrt64\bin", None, None),
            ("make.exe", r"\opt\ucrt64\bin\make.exe", r"\opt\ucrt64\bin;\opt\posix\usr\bin", None, None),
            ("ar.exe", r"\opt\ucrt64\bin\ar.exe", r"\opt\ucrt64\bin", None, None),
            ("nm.exe", r"\opt\ucrt64\bin\nm.exe", r"\opt\ucrt64\bin", None, None),
            ("clang.exe", r"\opt\llvm\bin\clang.exe", r"\opt\llvm\bin", None, None),
        ]

        for bin_name, target_rel, prepend_rel, vroot_rel, make_rel in shim_specs:
            _compile_win_shim(
                gcc_exe=gcc_live,
                ucrt_bin_dir=ucrt_bin_live,
                shim_c=shim_c,
                out_exe=bin_dir / bin_name,
                target_rel=target_rel,
                prepend_path_rel=prepend_rel,
                verilator_root_rel=vroot_rel,
                make_rel=make_rel,
            )
        print(f"[prune-windows] Compiled {len(shim_specs)} native Win32 shims into bin/")
        msys2_packages = _collect_windows_msys2_compliance(msys2_root, staged_msys2_files, out_dir)

    _copy_licenses(
        repo_root,
        out_dir,
        oss_root=oss_root,
        llvm_root=llvm_root,
        include_linux_common_licenses=False,
    )
    _write_compliance_docs(
        out_dir=out_dir,
        platform_key="windows-x64",
        version=version,
        upstream_meta=upstream_meta,
        msys2_packages=msys2_packages,
        compliance_meta_out=compliance_meta_out,
    )
    meta_out = {
        "toolchain_version": version,
        "platform": "windows-x64",
        "include_verilator_b2": full_mode,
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
    ap.add_argument("--msys2-root", type=Path, default=None)
    ap.add_argument("--compliance-meta-out", type=Path, default=None)
    args = ap.parse_args(argv)

    meta = json.loads(args.upstream_meta.read_text(encoding="utf-8"))
    comp_out = args.compliance_meta_out.resolve() if args.compliance_meta_out else None
    if args.platform == "linux-x64":
        prune_linux(
            oss_root=args.oss_root.resolve(),
            llvm_root=args.llvm_root.resolve(),
            out_dir=args.out_dir.resolve(),
            repo_root=args.repo_root.resolve(),
            upstream_meta=meta,
            version=args.version,
            compliance_meta_out=comp_out,
        )
    else:
        prune_windows(
            oss_root=args.oss_root.resolve(),
            llvm_root=args.llvm_root.resolve(),
            out_dir=args.out_dir.resolve(),
            repo_root=args.repo_root.resolve(),
            upstream_meta=meta,
            version=args.version,
            msys2_root=args.msys2_root.resolve() if args.msys2_root else None,
            compliance_meta_out=comp_out,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
