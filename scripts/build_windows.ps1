$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ToolchainVersion = if ($env:TOOLCHAIN_VERSION) { $env:TOOLCHAIN_VERSION } else { (Get-Date).ToUniversalTime().ToString("yyyy-MM-dd") }
$OssCadTag = if ($env:OSS_CAD_TAG) { $env:OSS_CAD_TAG } else { "latest" }
$LlvmVersion = if ($env:LLVM_VERSION) { $env:LLVM_VERSION } else { "21.1.8" }
$IncludeClang = -not ($env:INCLUDE_WINDOWS_CLANG -eq "false" -or $env:INCLUDE_WINDOWS_CLANG -eq "0")
$Msys2Root = if ($env:MSYS2_LOCATION) { $env:MSYS2_LOCATION } else { "" }
$CleanupDownloads = ($env:CLEANUP_DOWNLOADS -eq "true" -or $env:CLEANUP_DOWNLOADS -eq "1")
$WorkDir = if ($env:WORK_DIR) { $env:WORK_DIR } else { Join-Path $RepoRoot "work\windows-x64" }
$DistDir = if ($env:DIST_DIR) { $env:DIST_DIR } else { Join-Path $RepoRoot "dist" }

$DlDir = Join-Path $WorkDir "downloads"
$ExtDir = Join-Path $WorkDir "extracted"
$StageParent = Join-Path $WorkDir "stage"
$PkgName = "rtljet-toolchain-windows-x64-$ToolchainVersion"
$StageDir = Join-Path $StageParent $PkgName
$MetaJson = Join-Path $WorkDir "windows-x64.meta.json"
$OutArchive = Join-Path $DistDir "$PkgName.zip"

New-Item -ItemType Directory -Force -Path $DlDir, $ExtDir, $StageParent, $DistDir | Out-Null

Write-Host "[build-windows] version=$ToolchainVersion oss_cad_tag=$OssCadTag llvm_version=$LlvmVersion include_clang=$IncludeClang msys2_root=$Msys2Root"
python "$RepoRoot\scripts\resolve_upstream.py" `
  --platform windows-x64 `
  --oss-cad-tag $OssCadTag `
  --llvm-version $LlvmVersion `
  --download-dir $DlDir `
  --meta-out $MetaJson
if ($LASTEXITCODE -ne 0) { throw "resolve_upstream.py failed" }

$Meta = Get-Content -Raw -Path $MetaJson | ConvertFrom-Json
$OssArchive = $Meta.oss_cad_suite.local_path
$LlvmArchive = $Meta.llvm.local_path

$OssExt = Join-Path $ExtDir "oss"
$LlvmExt = Join-Path $ExtDir "llvm"
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $OssExt, $LlvmExt
New-Item -ItemType Directory -Force -Path $OssExt, $LlvmExt | Out-Null

function Extract-Upstream([string]$ArchivePath, [string]$DestDir, [string]$Preset) {
  $Lower = $ArchivePath.ToLowerInvariant()
  if ($Lower.EndsWith(".tgz") -or $Lower.EndsWith(".tar.gz") -or $Lower.EndsWith(".tar.xz")) {
    $ExtArgs = @(
      "$RepoRoot\scripts\extract_selective.py",
      "--archive", $ArchivePath,
      "--dest", $DestDir,
      "--preset", $Preset
    )
    if ($IncludeClang) { $ExtArgs += "--include-clang" }
    python @ExtArgs
    if ($LASTEXITCODE -ne 0) { throw "extract_selective.py failed on $ArchivePath" }
  } else {
    $SevenZip = (Get-Command 7z -ErrorAction SilentlyContinue).Source
    if (-not $SevenZip) {
      $Cand7z = "C:\Program Files\7-Zip\7z.exe"
      if (Test-Path $Cand7z) { $SevenZip = $Cand7z }
    }
    if (-not $SevenZip) { throw "7z.exe is required to extract non-tar archive $ArchivePath" }
    & $SevenZip x -y "-o$DestDir" $ArchivePath | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "7z failed extracting $ArchivePath" }
  }
}

Write-Host "[build-windows] Selectively extracting $OssArchive ..."
Extract-Upstream $OssArchive $OssExt "oss-windows"
if ($CleanupDownloads) { Remove-Item -Force -ErrorAction SilentlyContinue $OssArchive }

Write-Host "[build-windows] Selectively extracting $LlvmArchive ..."
Extract-Upstream $LlvmArchive $LlvmExt "llvm-windows"
if ($CleanupDownloads) { Remove-Item -Force -ErrorAction SilentlyContinue $LlvmArchive }

function Find-Root([string]$BaseDir) {
  if (Test-Path (Join-Path $BaseDir "bin")) { return $BaseDir }
  $Sub = Get-ChildItem -Path $BaseDir -Directory | Select-Object -First 1
  if ($Sub -and (Test-Path (Join-Path $Sub.FullName "bin"))) { return $Sub.FullName }
  if ($Sub -and (Test-Path (Join-Path $Sub.FullName "lib"))) { return $Sub.FullName }
  throw "Could not find bin/ or lib/ under $BaseDir"
}

$OssRoot = Find-Root $OssExt
$LlvmRoot = Find-Root $LlvmExt
Write-Host "[build-windows] OSS_ROOT=$OssRoot"
Write-Host "[build-windows] LLVM_ROOT=$LlvmRoot"

$PruneArgs = @(
  "$RepoRoot\scripts\prune_tools.py",
  "--platform", "windows-x64",
  "--oss-root", $OssRoot,
  "--llvm-root", $LlvmRoot,
  "--out-dir", $StageDir,
  "--repo-root", $RepoRoot,
  "--upstream-meta", $MetaJson,
  "--version", $ToolchainVersion
)
if ($IncludeClang) { $PruneArgs += "--include-clang" }
if ($Msys2Root) { $PruneArgs += @("--msys2-root", $Msys2Root) }
python @PruneArgs
if ($LASTEXITCODE -ne 0) { throw "prune_tools.py failed" }
if ($CleanupDownloads) { Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $OssExt, $LlvmExt }

$SmokeArgs = @("$RepoRoot\scripts\smoke_test.py", "--tc-root", $StageDir, "--platform", "windows-x64")
if ($IncludeClang) { $SmokeArgs += "--expect-clang" }
if ($Msys2Root) { $SmokeArgs += "--expect-verilator" }
python @SmokeArgs
if ($LASTEXITCODE -ne 0) { throw "smoke_test.py (stage) failed" }

Write-Host "[build-windows] Packing $OutArchive (POSIX-slash ZIP64) ..."
Remove-Item -Force -ErrorAction SilentlyContinue $OutArchive
python -c @"
import sys, zipfile
from pathlib import Path
stage_parent = Path(sys.argv[1]).resolve()
pkg_dir = stage_parent / sys.argv[2]
out_zip = Path(sys.argv[3]).resolve()
with zipfile.ZipFile(out_zip, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
    for p in sorted(pkg_dir.rglob('*')):
        if p.is_file():
            zf.write(p, arcname=p.relative_to(stage_parent).as_posix())
print(f'[zip] Packed {out_zip.name} ({out_zip.stat().st_size / (1024*1024):.1f} MiB)')
"@ $StageParent $PkgName $OutArchive
if ($LASTEXITCODE -ne 0) { throw "zip packing failed" }

Copy-Item -Force $MetaJson (Join-Path $DistDir "windows-x64.meta.json")

# Clean-room archive roundtrip verification
$VerifyDir = Join-Path $WorkDir ("verify_" + [System.Guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Force -Path $VerifyDir | Out-Null
try {
  python -c "import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" $OutArchive $VerifyDir
  if ($LASTEXITCODE -ne 0) { throw "zip extraction failed" }
  $SmokeArgs2 = @("$RepoRoot\scripts\smoke_test.py", "--tc-root", (Join-Path $VerifyDir $PkgName), "--platform", "windows-x64")
  if ($IncludeClang) { $SmokeArgs2 += "--expect-clang" }
  if ($Msys2Root) { $SmokeArgs2 += "--expect-verilator" }
  python @SmokeArgs2
  if ($LASTEXITCODE -ne 0) { throw "smoke_test.py (unpacked archive) failed" }
} finally {
  Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $VerifyDir
}

Write-Host "[build-windows] Done: $OutArchive"
