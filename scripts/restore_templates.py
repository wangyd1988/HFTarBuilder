#!/usr/bin/env python3
"""Generators for zero-dependency cross-platform restore scripts (Bash, PowerShell, Batch)."""

from __future__ import annotations

from typing import Any, Dict, List


def _sh_quote(val: str) -> str:
    """Single-quote escape a string for POSIX shell."""
    return "'" + val.replace("'", "'\"'\"'") + "'"


def _ps_quote(val: str) -> str:
    """Single-quote escape a string for PowerShell."""
    return "'" + val.replace("'", "''") + "'"


def render_restore_sh(manifest: Dict[str, Any]) -> str:
    """Render self-contained restore.sh (requires only bash/sh, tar, sha256sum/shasum, curl/aria2c optional)."""
    repo_id = manifest["repo_id"]
    default_dir = manifest["default_out_dir"]
    base_url = manifest["release_download_base_url"]
    bundles: List[Dict[str, Any]] = manifest.get("small_bundles", [])
    large_files: List[Dict[str, Any]] = manifest.get("large_files", [])

    bundle_lines: List[str] = []
    for b in bundles:
        # name | size | sha256
        bundle_lines.append(f"{b['name']}\t{b['size']}\t{b.get('sha256') or '-'}")

    file_lines: List[str] = []
    for lf in large_files:
        # rfilename | size | lfs_sha256 | part1,size1,sha1;part2,size2,sha2...
        parts_spec = ";".join(
            f"{p['name']},{p['size']},{p.get('sha256') or '-'}" for p in lf["parts"]
        )
        file_lines.append(
            f"{lf['rfilename']}\t{lf['size']}\t{lf.get('lfs_sha256') or '-'}\t{parts_spec}"
        )

    bundles_block = "\n".join(bundle_lines)
    files_block = "\n".join(file_lines)

    return f"""#!/usr/bin/env bash
# ==============================================================================
# HFTarBuilder Auto-Generated Restore Script (Linux / macOS)
# Repository : {repo_id}
# Release URL: {base_url}
# Features   :
#   1. Zero extra disk space in-place merge (deletes slices as it appends)
#   2. Built-in SHA256 integrity verification
#   3. Optional online streaming download + GitHub mirror proxy support
# ==============================================================================
set -euo pipefail

REPO_ID={_sh_quote(repo_id)}
DEFAULT_OUT_DIR={_sh_quote(default_dir)}
BASE_URL={_sh_quote(base_url)}

OUT_DIR=""
DOWNLOAD=0
PROXY=""
KEEP_PARTS=0
SKIP_VERIFY=0

usage() {{
  cat <<'EOF'
Usage: bash restore.sh [OPTIONS]

Options:
  -o, --out-dir <dir>    Target output directory (default: ./<ModelName>)
  -d, --download         Auto-download missing slices from GitHub Release on the fly
  -p, --proxy <prefix>   GitHub mirror prefix for --download (e.g. https://gh-proxy.com/)
  -k, --keep-parts       Keep .part* and .tar slice files after merging (uses 2x disk)
      --skip-verify      Skip SHA256 verification for faster merging
  -h, --help             Show this help message
EOF
}}

while [ $# -gt 0 ]; do
  case "$1" in
    -o|--out-dir) OUT_DIR="$2"; shift 2 ;;
    -d|--download) DOWNLOAD=1; shift ;;
    -p|--proxy) PROXY="$2"; shift 2 ;;
    -k|--keep-parts) KEEP_PARTS=1; shift ;;
    --skip-verify) SKIP_VERIFY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[ERROR] Unknown argument: $1" >&2; usage; exit 1 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
cd "$SCRIPT_DIR"

if [ -z "$OUT_DIR" ]; then
  OUT_DIR="$SCRIPT_DIR/$DEFAULT_OUT_DIR"
fi
mkdir -p "$OUT_DIR"

calc_sha256() {{
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{{print $1}}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{{print $1}}'
  elif command -v openssl >/dev/null 2>&1; then
    openssl dgst -sha256 "$1" | awk '{{print $NF}}'
  else
    echo "NONE"
  fi
}}

file_size_bytes() {{
  if stat -c %s "$1" >/dev/null 2>&1; then
    stat -c %s "$1"
  else
    stat -f %z "$1"
  fi
}}

build_url() {{
  local asset="$1"
  local raw="$BASE_URL/$asset"
  if [ -n "$PROXY" ]; then
    local p="${{PROXY%/}}/"
    echo "${{p}}${{raw}}"
  else
    echo "$raw"
  fi
}}

ensure_asset() {{
  local asset="$1"
  local expected_size="$2"
  local expected_sha="$3"

  if [ -f "$asset" ]; then
    local actual_sz
    actual_sz="$(file_size_bytes "$asset")"
    if [ "$actual_sz" != "$expected_size" ]; then
      if [ "$DOWNLOAD" -eq 1 ]; then
        echo "[WARN] Incomplete local slice $asset ($actual_sz / $expected_size bytes), re-downloading..."
      else
        echo "[ERROR] Slice size mismatch for $asset: got $actual_sz, expected $expected_size" >&2
        exit 1
      fi
    fi
  fi

  if [ ! -f "$asset" ] || [ "$(file_size_bytes "$asset")" != "$expected_size" ]; then
    if [ "$DOWNLOAD" -ne 1 ]; then
      echo "[ERROR] Missing slice: $asset (run with --download or download all urls.txt files here first)" >&2
      exit 1
    fi
    local url
    url="$(build_url "$asset")"
    echo "[DOWN] Fetching $asset ..."
    if command -v aria2c >/dev/null 2>&1; then
      aria2c -x 16 -s 16 -k 1M --continue=true --auto-file-renaming=false -d "$SCRIPT_DIR" -o "$asset" "$url"
    elif command -v curl >/dev/null 2>&1; then
      curl -fL --retry 5 --retry-delay 3 -C - -o "$asset" "$url"
    elif command -v wget >/dev/null 2>&1; then
      wget -c -O "$asset" "$url"
    else
      echo "[ERROR] Neither aria2c, curl, nor wget found for --download" >&2
      exit 1
    fi
  fi

  local final_sz
  final_sz="$(file_size_bytes "$asset")"
  if [ "$final_sz" != "$expected_size" ]; then
    echo "[ERROR] Size verification failed for $asset: got $final_sz, expected $expected_size" >&2
    exit 1
  fi

  if [ "$SKIP_VERIFY" -eq 0 ] && [ "$expected_sha" != "-" ]; then
    local got_sha
    got_sha="$(calc_sha256 "$asset")"
    if [ "$got_sha" != "NONE" ] && [ "$got_sha" != "$expected_sha" ]; then
      echo "[ERROR] SHA256 mismatch for $asset! Expected $expected_sha, got $got_sha" >&2
      exit 1
    fi
  fi
}}

echo "============================================================"
echo " Restoring : $REPO_ID"
echo " Output Dir: $OUT_DIR"
echo " Mode      : $([ "$KEEP_PARTS" -eq 1 ] && echo 'Keep slices' || echo 'In-place merge (zero extra space)')"
echo "============================================================"

# 1. Extract small config/tokenizer bundles
while IFS=$'\\t' read -r b_name b_size b_sha <&3; do
  if [ -z "$b_name" ]; then continue; fi
  ensure_asset "$b_name" "$b_size" "$b_sha"
  echo "[TAR ] Extracting $b_name ..."
  tar -xf "$b_name" -C "$OUT_DIR"
  if [ "$KEEP_PARTS" -eq 0 ]; then
    rm -f "$b_name"
  fi
done 3<<'EOF_BUNDLES'
{bundles_block}
EOF_BUNDLES

# 2. Reconstruct large files with zero-extra-space append
while IFS=$'\\t' read -r rfilename f_size lfs_sha parts_spec <&3; do
  if [ -z "$rfilename" ]; then continue; fi
  target="$OUT_DIR/$rfilename"
  if [ -f "$target" ] && [ "$(file_size_bytes "$target")" = "$f_size" ]; then
    echo "[SKIP] Already restored: $rfilename"
    continue
  fi

  mkdir -p "$(dirname "$target")"
  assembling="${{target}}.assembling"
  rm -f "$assembling"

  echo "[FILE] Restoring $rfilename ($f_size bytes) ..."
  need_full_verify=0
  IFS=';' read -r -a part_entries <<< "$parts_spec"
  idx=0
  total_parts="${{#part_entries[@]}}"

  for entry in "${{part_entries[@]}}"; do
    IFS=',' read -r p_name p_size p_sha <<< "$entry"
    if [ "$p_sha" = "-" ]; then need_full_verify=1; fi
    ensure_asset "$p_name" "$p_size" "$p_sha"

    if [ "$idx" -eq 0 ]; then
      if [ "$KEEP_PARTS" -eq 1 ]; then
        cp -f "$p_name" "$assembling"
      else
        mv -f "$p_name" "$assembling"
      fi
    else
      echo "       -> Appending slice $((idx + 1))/$total_parts: $p_name"
      cat "$p_name" >> "$assembling"
      if [ "$KEEP_PARTS" -eq 0 ]; then
        rm -f "$p_name"
      fi
    fi
    idx=$((idx + 1))
  done

  assembled_sz="$(file_size_bytes "$assembling")"
  if [ "$assembled_sz" != "$f_size" ]; then
    echo "[ERROR] Restored size mismatch for $rfilename: got $assembled_sz, expected $f_size" >&2
    exit 1
  fi

  if [ "$SKIP_VERIFY" -eq 0 ] && [ "$need_full_verify" -eq 1 ] && [ "$lfs_sha" != "-" ]; then
    echo "       -> Verifying full file SHA256 ..."
    got_full_sha="$(calc_sha256 "$assembling")"
    if [ "$got_full_sha" != "NONE" ] && [ "$got_full_sha" != "$lfs_sha" ]; then
      echo "[ERROR] Full SHA256 mismatch for $rfilename! Expected $lfs_sha, got $got_full_sha" >&2
      exit 1
    fi
  fi

  mv -f "$assembling" "$target"
  echo "[ OK ] Completed $rfilename"
done 3<<'EOF_FILES'
{files_block}
EOF_FILES

echo "============================================================"
echo " All files successfully restored to: $OUT_DIR"
echo "============================================================"
"""


def render_restore_ps1(manifest: Dict[str, Any]) -> str:
    """Render self-contained restore.ps1 for Windows PowerShell (5.1+ and 7+)."""
    repo_id = manifest["repo_id"]
    default_dir = manifest["default_out_dir"]
    base_url = manifest["release_download_base_url"]
    bundles: List[Dict[str, Any]] = manifest.get("small_bundles", [])
    large_files: List[Dict[str, Any]] = manifest.get("large_files", [])

    ps_bundles_items: List[str] = []
    for b in bundles:
        ps_bundles_items.append(
            f"    @{{ Name = {_ps_quote(b['name'])}; Size = [int64]{int(b['size'])}; Sha256 = {_ps_quote(b.get('sha256') or '-')} }}"
        )
    ps_bundles = "\n".join(ps_bundles_items)

    ps_files_items: List[str] = []
    for lf in large_files:
        parts_ps = ", ".join(
            f"@{{ Name = {_ps_quote(p['name'])}; Size = [int64]{int(p['size'])}; Sha256 = {_ps_quote(p.get('sha256') or '-')} }}"
            for p in lf["parts"]
        )
        ps_files_items.append(
            f"    @{{ RelPath = {_ps_quote(lf['rfilename'])}; Size = [int64]{int(lf['size'])}; LfsSha256 = {_ps_quote(lf.get('lfs_sha256') or '-')}; Parts = @({parts_ps}) }}"
        )
    ps_files = "\n".join(ps_files_items)

    return f"""# ==============================================================================
# HFTarBuilder Auto-Generated Restore Script (Windows PowerShell)
# Repository : {repo_id}
# Release URL: {base_url}
# ==============================================================================
param(
    [string]$OutDir = "",
    [switch]$Download,
    [string]$Proxy = "",
    [switch]$KeepParts,
    [switch]$SkipVerify
)

$ErrorActionPreference = "Stop"

$RepoId = {_ps_quote(repo_id)}
$DefaultOutDir = {_ps_quote(default_dir)}
$BaseUrl = {_ps_quote(base_url)}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
Set-Location -LiteralPath $ScriptDir

if ([string]::IsNullOrWhiteSpace($OutDir)) {{
    $OutDir = Join-Path $ScriptDir $DefaultOutDir
}}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

$SmallBundles = @(
{ps_bundles}
)

$LargeFiles = @(
{ps_files}
)

function Build-DownloadUrl([string]$AssetName) {{
    $Raw = "$BaseUrl/$AssetName"
    if (-not [string]::IsNullOrWhiteSpace($Proxy)) {{
        $Prefix = $Proxy.TrimEnd('/') + "/"
        return "$Prefix$Raw"
    }}
    return $Raw
}}

function Ensure-Asset([string]$AssetName, [long]$ExpectedSize, [string]$ExpectedSha) {{
    $LocalPath = Join-Path $ScriptDir $AssetName
    if (Test-Path -LiteralPath $LocalPath) {{
        $ActualSize = (Get-Item -LiteralPath $LocalPath).Length
        if ($ActualSize -ne $ExpectedSize -and -not $Download) {{
            throw "Slice size mismatch for $AssetName : got $ActualSize, expected $ExpectedSize"
        }}
    }}

    if ((-not (Test-Path -LiteralPath $LocalPath)) -or ((Get-Item -LiteralPath $LocalPath).Length -ne $ExpectedSize)) {{
        if (-not $Download) {{
            throw "Missing slice: $AssetName (download all urls.txt files into this folder, or pass -Download)"
        }}
        $Url = Build-DownloadUrl $AssetName
        Write-Host "[DOWN] Fetching $AssetName ..." -ForegroundColor Cyan
        if (Get-Command aria2c -ErrorAction SilentlyContinue) {{
            & aria2c -x 16 -s 16 -k 1M --continue=true --auto-file-renaming=false -d $ScriptDir -o $AssetName $Url
            if ($LASTEXITCODE -ne 0) {{ throw "aria2c failed for $AssetName" }}
        }} elseif (Get-Command curl.exe -ErrorAction SilentlyContinue) {{
            & curl.exe -fL --retry 5 --retry-delay 3 -C - -o $LocalPath $Url
            if ($LASTEXITCODE -ne 0) {{ throw "curl.exe failed for $AssetName" }}
        }} else {{
            Invoke-WebRequest -Uri $Url -OutFile $LocalPath -UseBasicParsing
        }}
    }}

    $FinalSize = (Get-Item -LiteralPath $LocalPath).Length
    if ($FinalSize -ne $ExpectedSize) {{
        throw "Size verification failed for $AssetName : got $FinalSize, expected $ExpectedSize"
    }}

    if ((-not $SkipVerify) -and ($ExpectedSha -ne "-")) {{
        $GotSha = (Get-FileHash -LiteralPath $LocalPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($GotSha -ne $ExpectedSha.ToLowerInvariant()) {{
            throw "SHA256 mismatch for $AssetName! Expected $ExpectedSha, got $GotSha"
        }}
    }}
}}

function Append-FileStream([string]$DestPath, [string]$SrcPath) {{
    $Buffer = New-Object byte[] (8 * 1024 * 1024)
    $OutStream = [System.IO.File]::Open($DestPath, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    try {{
        $InStream = [System.IO.File]::Open($SrcPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read)
        try {{
            while (($Read = $InStream.Read($Buffer, 0, $Buffer.Length)) -gt 0) {{
                $OutStream.Write($Buffer, 0, $Read)
            }}
        }} finally {{
            $InStream.Dispose()
        }}
    }} finally {{
        $OutStream.Dispose()
    }}
}}

Write-Host "============================================================" -ForegroundColor Green
Write-Host " Restoring : $RepoId"
Write-Host " Output Dir: $OutDir"
Write-Host " Mode      : $(if ($KeepParts) {{ 'Keep slices' }} else {{ 'In-place merge (zero extra space)' }})"
Write-Host "============================================================" -ForegroundColor Green

foreach ($Bundle in $SmallBundles) {{
    Ensure-Asset -AssetName $Bundle.Name -ExpectedSize $Bundle.Size -ExpectedSha $Bundle.Sha256
    $BundlePath = Join-Path $ScriptDir $Bundle.Name
    Write-Host "[TAR ] Extracting $($Bundle.Name) ..." -ForegroundColor Yellow
    & tar.exe -xf $BundlePath -C $OutDir
    if ($LASTEXITCODE -ne 0) {{ throw "tar extraction failed for $($Bundle.Name)" }}
    if (-not $KeepParts) {{
        Remove-Item -LiteralPath $BundlePath -Force
    }}
}}

foreach ($FileItem in $LargeFiles) {{
    $RelNative = $FileItem.RelPath -replace '/', [System.IO.Path]::DirectorySeparatorChar
    $TargetPath = Join-Path $OutDir $RelNative

    if ((Test-Path -LiteralPath $TargetPath) -and ((Get-Item -LiteralPath $TargetPath).Length -eq $FileItem.Size)) {{
        Write-Host "[SKIP] Already restored: $($FileItem.RelPath)" -ForegroundColor DarkGray
        continue
    }}

    $ParentDir = Split-Path -Parent $TargetPath
    if (-not (Test-Path -LiteralPath $ParentDir)) {{
        New-Item -ItemType Directory -Force -Path $ParentDir | Out-Null
    }}

    $Assembling = "$TargetPath.assembling"
    if (Test-Path -LiteralPath $Assembling) {{
        Remove-Item -LiteralPath $Assembling -Force
    }}

    Write-Host "[FILE] Restoring $($FileItem.RelPath) ($($FileItem.Size) bytes) ..." -ForegroundColor Cyan
    $NeedFullVerify = $false
    $TotalParts = $FileItem.Parts.Count

    for ($i = 0; $i -lt $TotalParts; $i++) {{
        $Part = $FileItem.Parts[$i]
        if ($Part.Sha256 -eq "-") {{ $NeedFullVerify = $true }}
        Ensure-Asset -AssetName $Part.Name -ExpectedSize $Part.Size -ExpectedSha $Part.Sha256
        $PartPath = Join-Path $ScriptDir $Part.Name

        if ($i -eq 0) {{
            if ($KeepParts) {{
                Copy-Item -LiteralPath $PartPath -Destination $Assembling -Force
            }} else {{
                Move-Item -LiteralPath $PartPath -Destination $Assembling -Force
            }}
        }} else {{
            Write-Host "       -> Appending slice $($i + 1)/$TotalParts : $($Part.Name)"
            Append-FileStream -DestPath $Assembling -SrcPath $PartPath
            if (-not $KeepParts) {{
                Remove-Item -LiteralPath $PartPath -Force
            }}
        }}
    }}

    $FinalLen = (Get-Item -LiteralPath $Assembling).Length
    if ($FinalLen -ne $FileItem.Size) {{
        throw "Restored size mismatch for $($FileItem.RelPath): got $FinalLen, expected $($FileItem.Size)"
    }}

    if ((-not $SkipVerify) -and $NeedFullVerify -and ($FileItem.LfsSha256 -ne "-")) {{
        Write-Host "       -> Verifying full file SHA256 ..."
        $GotFull = (Get-FileHash -LiteralPath $Assembling -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($GotFull -ne $FileItem.LfsSha256.ToLowerInvariant()) {{
            throw "Full SHA256 mismatch for $($FileItem.RelPath)! Expected $($FileItem.LfsSha256), got $GotFull"
        }}
    }}

    Move-Item -LiteralPath $Assembling -Destination $TargetPath -Force
    Write-Host "[ OK ] Completed $($FileItem.RelPath)" -ForegroundColor Green
}}

Write-Host "============================================================" -ForegroundColor Green
Write-Host " All files successfully restored to: $OutDir" -ForegroundColor Green
Write-Host "============================================================" -ForegroundColor Green
"""


def render_restore_bat() -> str:
    """Render double-clickable Windows batch wrapper around restore.ps1."""
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "powershell -NoProfile -ExecutionPolicy Bypass -File \"%~dp0restore.ps1\" %*\r\n"
        "if errorlevel 1 (\r\n"
        "    echo.\r\n"
        "    echo [ERROR] Restore failed! Please check the error message above.\r\n"
        "    pause\r\n"
        "    exit /b 1\r\n"
        ")\r\n"
        "echo.\r\n"
        "pause\r\n"
    )
