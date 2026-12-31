#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
TOOLCHAIN_VERSION="${TOOLCHAIN_VERSION:-$(date -u +%Y-%m-%d)}"
OSS_CAD_TAG="${OSS_CAD_TAG:-latest}"
LLVM_VERSION="${LLVM_VERSION:-21.1.8}"
WORK_DIR="${WORK_DIR:-${REPO_ROOT}/work/linux-x64}"
DIST_DIR="${DIST_DIR:-${REPO_ROOT}/dist}"
MAX_GLIBC="${MAX_GLIBC:-}"
CLEANUP_DOWNLOADS="${CLEANUP_DOWNLOADS:-0}"

DL_DIR="${WORK_DIR}/downloads"
EXT_DIR="${WORK_DIR}/extracted"
STAGE_PARENT="${WORK_DIR}/stage"
PKG_NAME="rtljet-toolchain-linux-x64-${TOOLCHAIN_VERSION}"
STAGE_DIR="${STAGE_PARENT}/${PKG_NAME}"
META_JSON="${WORK_DIR}/linux-x64.meta.json"
COMPLIANCE_JSON="${WORK_DIR}/linux-x64.compliance.json"
OUT_ARCHIVE="${DIST_DIR}/${PKG_NAME}.tar.xz"

mkdir -p "${DL_DIR}" "${EXT_DIR}" "${STAGE_PARENT}" "${DIST_DIR}"

echo "[build-linux] version=${TOOLCHAIN_VERSION} oss_cad_tag=${OSS_CAD_TAG} llvm_version=${LLVM_VERSION}"
python3 "${REPO_ROOT}/scripts/resolve_upstream.py" \
  --platform linux-x64 \
  --oss-cad-tag "${OSS_CAD_TAG}" \
  --llvm-version "${LLVM_VERSION}" \
  --download-dir "${DL_DIR}" \
  --meta-out "${META_JSON}"

OSS_ARCHIVE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["oss_cad_suite"]["local_path"])' "${META_JSON}")"
LLVM_ARCHIVE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["llvm"]["local_path"])' "${META_JSON}")"

OSS_EXT="${EXT_DIR}/oss"
LLVM_EXT="${EXT_DIR}/llvm"
rm -rf "${OSS_EXT}" "${LLVM_EXT}"
mkdir -p "${OSS_EXT}" "${LLVM_EXT}"

echo "[build-linux] Selectively extracting ${OSS_ARCHIVE} ..."
python3 "${REPO_ROOT}/scripts/extract_selective.py" \
  --archive "${OSS_ARCHIVE}" \
  --dest "${OSS_EXT}" \
  --preset oss-linux
if [ "${CLEANUP_DOWNLOADS}" = "1" ] || [ "${CLEANUP_DOWNLOADS}" = "true" ]; then
  rm -f "${OSS_ARCHIVE}"
fi

echo "[build-linux] Selectively extracting ${LLVM_ARCHIVE} ..."
python3 "${REPO_ROOT}/scripts/extract_selective.py" \
  --archive "${LLVM_ARCHIVE}" \
  --dest "${LLVM_EXT}" \
  --preset llvm-linux
if [ "${CLEANUP_DOWNLOADS}" = "1" ] || [ "${CLEANUP_DOWNLOADS}" = "true" ]; then
  rm -f "${LLVM_ARCHIVE}"
fi

_find_root() {
  local base="$1"
  if [ -d "${base}/bin" ]; then
    echo "${base}"
    return 0
  fi
  local first
  first="$(find "${base}" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  if [ -n "${first}" ] && [ -d "${first}/bin" ]; then
    echo "${first}"
    return 0
  fi
  echo "ERROR: could not find bin/ directory under ${base}" >&2
  return 1
}

OSS_ROOT="$(_find_root "${OSS_EXT}")"
LLVM_ROOT="$(_find_root "${LLVM_EXT}")"
echo "[build-linux] OSS_ROOT=${OSS_ROOT}"
echo "[build-linux] LLVM_ROOT=${LLVM_ROOT}"

python3 "${REPO_ROOT}/scripts/prune_tools.py" \
  --platform linux-x64 \
  --oss-root "${OSS_ROOT}" \
  --llvm-root "${LLVM_ROOT}" \
  --out-dir "${STAGE_DIR}" \
  --repo-root "${REPO_ROOT}" \
  --upstream-meta "${META_JSON}" \
  --compliance-meta-out "${COMPLIANCE_JSON}" \
  --version "${TOOLCHAIN_VERSION}"

if [ "${CLEANUP_DOWNLOADS}" = "1" ] || [ "${CLEANUP_DOWNLOADS}" = "true" ]; then
  rm -rf "${OSS_EXT}" "${LLVM_EXT}"
fi

SMOKE_ARGS=(--tc-root "${STAGE_DIR}" --platform linux-x64)
if [ -n "${MAX_GLIBC}" ]; then
  SMOKE_ARGS+=(--max-glibc "${MAX_GLIBC}")
fi
python3 "${REPO_ROOT}/scripts/smoke_test.py" "${SMOKE_ARGS[@]}"

echo "[build-linux] Packing ${OUT_ARCHIVE} ..."
rm -f "${OUT_ARCHIVE}"
XZ_OPT="-T0 -6" tar -C "${STAGE_PARENT}" -cJf "${OUT_ARCHIVE}" "${PKG_NAME}"
cp "${META_JSON}" "${DIST_DIR}/linux-x64.meta.json"
cp "${COMPLIANCE_JSON}" "${DIST_DIR}/linux-x64.compliance.json"

# Clean-room archive roundtrip verification
VERIFY_DIR="$(mktemp -d "${WORK_DIR}/verify.XXXXXX")"
trap 'rm -rf "${VERIFY_DIR}"' EXIT
tar -xf "${OUT_ARCHIVE}" -C "${VERIFY_DIR}"
python3 "${REPO_ROOT}/scripts/smoke_test.py" --tc-root "${VERIFY_DIR}/${PKG_NAME}" --platform linux-x64

ls -lh "${OUT_ARCHIVE}"
echo "[build-linux] Done: ${OUT_ARCHIVE}"
