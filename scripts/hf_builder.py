#!/usr/bin/env python3
"""
HFTarBuilder Core Engine
========================
Three-stage pipeline designed for GitHub Actions to mirror and slice 100GB+
HuggingFace models & datasets into GitHub Releases without hitting the 65GB
runner disk wall or the 2GiB per-asset Release limit:

  1. plan     : Inspect HF repo metadata, filter files, slice plan, resume-check, LPT shard across workers
  2. transfer : Multi-connection HTTP Range chunked download (peak disk <= 2GB) -> SHA256 -> Release upload
  3. finalize : Verify all Release assets, emit manifest.json, sha256sums.txt, urls.txt, restore.{sh,ps1,bat}
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from fnmatch import fnmatchcase
import hashlib
import json
import math
import os
import posixpath
import random
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests
from huggingface_hub import HfApi, hf_hub_download, hf_hub_url
from huggingface_hub.utils import GatedRepoError, HfHubHTTPError, RepositoryNotFoundError, RevisionNotFoundError

from cleanup_releases import cleanup_releases
from restore_templates import render_restore_bat, render_restore_ps1, render_restore_sh

# 1900 MiB (~1.855 GiB), safely below GitHub Release's strict 2 GiB (2,147,483,648 bytes) limit
CHUNK_SIZE = 1900 * 1024 * 1024
# Pack config / tokenizer / python files smaller than 50 MiB into uncompressed tar bundle(s)
SMALL_FILE_THRESHOLD = 50 * 1024 * 1024
# Cap raw bytes per small-file tar bundle at 1750 MiB so tar archive stays well below 2 GiB
MAX_BUNDLE_RAW_SIZE = 1750 * 1024 * 1024
# GitHub Release allows up to 1,000 assets per release; leave room for metadata & restore scripts
MAX_RELEASE_ASSETS = 990
# Gentle parallel range connections per worker (fast 200-400MB/s without triggering HF 429 WAF)
RANGE_THREADS = 4
IO_BUFFER_SIZE = 1024 * 1024  # 1 MiB network chunk
HASH_BUFFER_SIZE = 8 * 1024 * 1024  # 8 MiB local hash read chunk

CST = timezone(timedelta(hours=8))


def log(msg: str) -> None:
    now = datetime.now(CST).strftime("%H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def human_bytes(num: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(num) < 1024.0 or unit == "TiB":
            return f"{num:.2f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024.0
    return f"{num:.2f} TiB"


def get_hf_token() -> Optional[str]:
    tok = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    return tok if tok else None


def normalize_repo_input(raw_repo_id: str, repo_type: str) -> Tuple[str, str]:
    """Clean repo_id even if user pasted a full huggingface.co or hf-mirror.com URL."""
    s = raw_repo_id.strip()
    if s.startswith(("http://", "https://")):
        parsed = urlparse(s)
        parts = [p for p in parsed.path.split("/") if p]
        if parts and parts[0] == "datasets":
            repo_type = "dataset"
            parts = parts[1:]
        elif parts and parts[0] == "spaces":
            repo_type = "space"
            parts = parts[1:]
        # Strip /tree/main, /blob/main, /resolve/main if present
        for marker in ("tree", "blob", "resolve"):
            if marker in parts:
                idx = parts.index(marker)
                parts = parts[:idx]
                break
        s = "/".join(parts[:2]) if len(parts) >= 2 else "/".join(parts)
    s = s.strip("/")
    if not s:
        raise ValueError(f"Invalid HuggingFace repo_id: {raw_repo_id!r}")
    return s, repo_type


def parse_patterns(raw: str) -> List[str]:
    if not raw:
        return []
    normalized = raw.replace("，", " ").replace(",", " ").replace(";", " ")
    return [p.strip() for p in normalized.split() if p.strip()]


def matches_any(rfilename: str, patterns: List[str]) -> bool:
    rel_low = rfilename.lower()
    base_low = posixpath.basename(rfilename).lower()
    for pat in patterns:
        p = pat.lower()
        if fnmatchcase(rel_low, p) or fnmatchcase(base_low, p):
            return True
    return False


def sanitize_asset_name(name: str, max_len: int = 120) -> str:
    """Sanitize basename so GitHub Release never alters characters on upload."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".")
    if not cleaned:
        cleaned = "file"
    if len(cleaned) > max_len:
        root, ext = os.path.splitext(cleaned)
        ext = ext[:30]
        cleaned = root[: max(16, max_len - len(ext))] + ext
    return cleaned


def sanitize_tag(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "-", raw.strip()).strip("-.")
    return cleaned[:100] or "hf-release"


def sha256_file(path: str, extra_hasher: Optional["hashlib._Hash"] = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(HASH_BUFFER_SIZE)
            if not buf:
                break
            h.update(buf)
            if extra_hasher is not None:
                extra_hasher.update(buf)
    return h.hexdigest()


def run_gh(
    args: List[str],
    retries: int = 5,
    capture: bool = True,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run GitHub CLI with exponential backoff + jitter to avoid secondary rate limits."""
    cmd = ["gh"] + args
    last_err: Optional[subprocess.CompletedProcess[str]] = None
    for attempt in range(1, retries + 1):
        res = subprocess.run(
            cmd,
            text=True,
            capture_output=capture,
            encoding="utf-8",
            errors="replace",
        )
        if res.returncode == 0:
            return res
        last_err = res
        if not check:
            return res
        stderr_txt = (res.stderr or "").strip()
        if attempt < retries:
            wait_s = min(60.0, (2 ** attempt) + random.uniform(0.3, 2.0))
            log(f"[WARN] gh command failed (attempt {attempt}/{retries}): {stderr_txt[:200]} -> retrying in {wait_s:.1f}s")
            time.sleep(wait_s)
    assert last_err is not None
    raise RuntimeError(f"gh {' '.join(args[:3])} failed after {retries} attempts:\n{last_err.stderr}")


def write_github_output(output_path: Optional[str], key: str, value: str) -> None:
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8", newline="\n") as f:
        if "\n" in value:
            delim = f"EOF_{random.randint(100000, 999999)}"
            f.write(f"{key}<<{delim}\n{value}\n{delim}\n")
        else:
            f.write(f"{key}={value}\n")


def append_step_summary(md: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(md + "\n")


# ==============================================================================
# Stage 1: PLAN
# ==============================================================================

def build_task_plan(
    repo_id: str,
    repo_type: str,
    commit_sha: str,
    files: List[Dict[str, Any]],
    chunk_size: int = CHUNK_SIZE,
    small_threshold: int = SMALL_FILE_THRESHOLD,
    max_bundle_raw: int = MAX_BUNDLE_RAW_SIZE,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Deterministically partition repository files into small tar bundles and sliced large files."""
    sorted_files = sorted(files, key=lambda x: x["rfilename"])
    small_raw: List[Dict[str, Any]] = []
    large_raw: List[Dict[str, Any]] = []

    for item in sorted_files:
        if item["size"] < small_threshold:
            small_raw.append(item)
        else:
            large_raw.append(item)

    # Partition small files into tar bundles <= max_bundle_raw
    bundle_groups: List[List[Dict[str, Any]]] = []
    cur_group: List[Dict[str, Any]] = []
    cur_bytes = 0
    for sf in small_raw:
        if cur_group and (cur_bytes + sf["size"] > max_bundle_raw):
            bundle_groups.append(cur_group)
            cur_group = []
            cur_bytes = 0
        cur_group.append(sf)
        cur_bytes += sf["size"]
    if cur_group:
        bundle_groups.append(cur_group)

    small_bundles: List[Dict[str, Any]] = []
    for b_idx, grp in enumerate(bundle_groups):
        b_name = "000_small_files.tar" if len(bundle_groups) == 1 else f"000_small_files_{b_idx + 1:03d}.tar"
        small_bundles.append(
            {
                "bundle_id": b_idx,
                "name": b_name,
                "raw_size": sum(x["size"] for x in grp),
                "size": None,  # Exact tar byte size filled after creation or resume check
                "sha256": None,
                "already_uploaded": False,
                "files": grp,
            }
        )

    large_files: List[Dict[str, Any]] = []
    for f_idx, lf in enumerate(large_raw, start=1):
        f_size = lf["size"]
        safe_base = sanitize_asset_name(posixpath.basename(lf["rfilename"]))
        num_parts = max(1, math.ceil(f_size / chunk_size))
        parts: List[Dict[str, Any]] = []
        for p_idx in range(num_parts):
            offset = p_idx * chunk_size
            length = min(chunk_size, f_size - offset)
            if num_parts == 1:
                p_name = f"f{f_idx:04d}__{safe_base}"
            else:
                p_name = f"f{f_idx:04d}__{safe_base}.part{p_idx:03d}"
            parts.append(
                {
                    "part_index": p_idx,
                    "name": p_name,
                    "offset": offset,
                    "size": length,
                    "sha256": lf["lfs_sha256"] if (num_parts == 1 and lf.get("lfs_sha256")) else None,
                    "already_uploaded": False,
                }
            )
        large_files.append(
            {
                "file_index": f_idx,
                "rfilename": lf["rfilename"],
                "size": f_size,
                "lfs_sha256": lf.get("lfs_sha256"),
                "parts": parts,
            }
        )

    return small_bundles, large_files


def assign_workers_lpt(
    small_bundles: List[Dict[str, Any]],
    large_files: List[Dict[str, Any]],
    max_workers: int,
) -> List[int]:
    """Assign pending work items across up to max_workers using Longest-Processing-Time-First."""
    work_items: List[Tuple[int, str, int]] = []  # (remaining_bytes, kind, index)
    for i, b in enumerate(small_bundles):
        if not b["already_uploaded"]:
            work_items.append((max(1, b["raw_size"]), "bundle", i))

    for i, lf in enumerate(large_files):
        rem = sum(p["size"] for p in lf["parts"] if not p["already_uploaded"])
        if rem > 0 or (lf["size"] == 0 and not lf["parts"][0]["already_uploaded"]):
            work_items.append((max(1, rem), "large", i))

    if not work_items:
        return []

    k = max(1, min(max_workers, len(work_items)))
    loads = [0] * k
    # Sort descending by remaining bytes
    work_items.sort(key=lambda x: x[0], reverse=True)

    for rem_bytes, kind, idx in work_items:
        # Pick worker with minimum current assigned bytes
        w = min(range(k), key=lambda wid: loads[wid])
        loads[w] += rem_bytes
        if kind == "bundle":
            small_bundles[idx]["worker_id"] = w
        else:
            large_files[idx]["worker_id"] = w

    active_workers = sorted(
        {
            *[b["worker_id"] for b in small_bundles if "worker_id" in b],
            *[lf["worker_id"] for lf in large_files if "worker_id" in lf],
        }
    )
    for w in active_workers:
        log(f"Worker #{w} assigned {human_bytes(loads[w])}")
    return active_workers


def cmd_plan(args: argparse.Namespace) -> None:
    hf_token = get_hf_token()
    repo_id, repo_type = normalize_repo_input(args.repo_id, args.repo_type)
    revision = (args.revision or "main").strip() or "main"
    include_pats = parse_patterns(args.include)
    exclude_pats = parse_patterns(args.exclude)
    max_workers = max(1, int(args.workers))

    log(f"Inspecting HuggingFace {repo_type}: {repo_id} (revision={revision}, auth={'HF_TOKEN set' if hf_token else 'anonymous'})")
    if not hf_token:
        log("[TIP] HF_TOKEN is not set. Adding a free HF_TOKEN in Repository Secrets avoids shared-IP 429 rate limits!")

    api = HfApi(token=hf_token)
    try:
        info = api.repo_info(
            repo_id=repo_id,
            repo_type=repo_type,
            revision=revision,
            files_metadata=True,
        )
    except GatedRepoError as e:
        raise SystemExit(
            f"::error::仓库 {repo_id} 为受限模型（Gated Repo）。请先在 HuggingFace 官网申请/同意协议，并在本仓库 Settings -> Secrets and variables -> Actions 中配置 HF_TOKEN！详情: {e}"
        )
    except RepositoryNotFoundError as e:
        raise SystemExit(
            f"::error::找不到仓库 {repo_id}（类型: {repo_type}）。如果是私有仓库，请配置 HF_TOKEN；如果是数据集，请将 repo_type 选为 dataset。详情: {e}"
        )
    except RevisionNotFoundError as e:
        raise SystemExit(f"::error::找不到分支或版本 {revision!r}。详情: {e}")
    except HfHubHTTPError as e:
        raise SystemExit(f"::error::请求 HuggingFace API 失败: {e}")

    commit_sha = info.sha or revision
    raw_siblings = info.siblings or []

    matched_files: List[Dict[str, Any]] = []
    for sib in raw_siblings:
        rfn = sib.rfilename
        if not rfn or rfn.endswith("/"):
            continue
        if include_pats and not matches_any(rfn, include_pats):
            continue
        if exclude_pats and matches_any(rfn, exclude_pats):
            continue
        size = sib.size
        if size is None:
            size = 0
        lfs_sha = None
        if getattr(sib, "lfs", None) is not None:
            lfs_sha = getattr(sib.lfs, "sha256", None)
            if getattr(sib.lfs, "size", None) is not None:
                size = sib.lfs.size
        matched_files.append(
            {
                "rfilename": rfn,
                "size": int(size),
                "lfs_sha256": lfs_sha,
            }
        )

    if not matched_files:
        raise SystemExit(
            f"::error::过滤后没有任何匹配文件！(repo={repo_id}, include={include_pats}, exclude={exclude_pats})"
        )

    small_bundles, large_files = build_task_plan(repo_id, repo_type, commit_sha, matched_files)
    total_assets = len(small_bundles) + sum(len(lf["parts"]) for lf in large_files)
    total_bytes = sum(f["size"] for f in matched_files)

    if total_assets > MAX_RELEASE_ASSETS:
        raise SystemExit(
            f"::error::切分后总附件数为 {total_assets}，超过 GitHub 单个 Release 1000 个附件的上限！请使用 include / exclude 分批过滤下载。"
        )

    safe_model_name = sanitize_asset_name(repo_id.split("/")[-1], max_len=60)
    if args.release_tag and args.release_tag.strip():
        release_tag = sanitize_tag(args.release_tag)
    else:
        ts = datetime.now(CST).strftime("%Y%m%d-%H%M")
        release_tag = sanitize_tag(f"hf-{safe_model_name}-{ts}")

    raw_ret = (args.retention_days or "4").strip()
    try:
        retention_days = float(raw_ret) if raw_ret != "" else 4.0
    except ValueError:
        raise SystemExit(f"::error::retention_days 必须为数字（当前值: {raw_ret!r}），填 0 代表永久保留。")

    # Sweep expired releases automatically (or delete all historical releases if clean_old_releases=true)
    cleanup_releases(
        github_repo=args.github_repo,
        exclude_tag=release_tag,
        delete_all=(str(args.clean_old_releases).lower() == "true"),
    )

    init_exp_marker = ""
    if retention_days > 0:
        init_exp_epoch = int(time.time() + retention_days * 86400)
        init_exp_str = datetime.fromtimestamp(init_exp_epoch, tz=CST).strftime("%Y-%m-%d %H:%M")
        init_exp_line = f"- **自动清理时间**: ⏰ `{init_exp_str} (北京时间)`（保留 `{retention_days:g}` 天）\n"
        init_exp_marker = f"\n<!-- HFTAR_EXPIRES_AT_EPOCH: {init_exp_epoch} -->\n"
    else:
        init_exp_line = "- **自动清理时间**: ♾️ `永久保留`\n"

    # Check if target release already exists (for resume support!)
    existing_assets: Dict[str, int] = {}
    prev_manifest: Optional[Dict[str, Any]] = None
    view_res = run_gh(
        ["release", "view", release_tag, "--repo", args.github_repo, "--json", "assets,tagName"],
        retries=2,
        check=False,
    )
    if view_res.returncode == 0:
        rel_data = json.loads(view_res.stdout)
        for a in rel_data.get("assets", []):
            existing_assets[a["name"]] = int(a["size"])
        log(f"Found existing Release {release_tag} with {len(existing_assets)} uploaded assets (Resume Mode enabled).")
        if "manifest.json" in existing_assets:
            tmp_dir = os.path.dirname(os.path.abspath(args.out_plan))
            dl_res = run_gh(
                [
                    "release",
                    "download",
                    release_tag,
                    "--repo",
                    args.github_repo,
                    "--pattern",
                    "manifest.json",
                    "--dir",
                    tmp_dir,
                    "--clobber",
                ],
                check=False,
            )
            mf_path = os.path.join(tmp_dir, "manifest.json")
            if dl_res.returncode == 0 and os.path.isfile(mf_path):
                try:
                    with open(mf_path, "r", encoding="utf-8") as f:
                        prev_manifest = json.load(f)
                except Exception:
                    prev_manifest = None
                finally:
                    if os.path.exists(mf_path):
                        os.remove(mf_path)
    else:
        title = f"[{repo_type.upper()}] {repo_id} ({human_bytes(total_bytes)})"
        init_notes = (
            f"⏳ **正在从 HuggingFace 搬运并切片上传中，请等待 Actions 执行完毕...**\n\n"
            f"- **仓库**: `{repo_id}` (`{repo_type}`)\n"
            f"- **Commit**: `{commit_sha}`\n"
            f"- **文件总数**: `{len(matched_files)}` 个文件（共 `{human_bytes(total_bytes)}`，切分为 `{total_assets}` 个数据包）\n"
            f"{init_exp_line}"
            f"{init_exp_marker}"
        )
        log(f"Creating Release {release_tag} on {args.github_repo}...")
        run_gh(
            [
                "release",
                "create",
                release_tag,
                "--repo",
                args.github_repo,
                "--title",
                title,
                "--notes",
                init_notes,
                "--prerelease",
            ]
        )

    # Restore previous hashes if resuming
    prev_bundle_hashes: Dict[str, str] = {}
    prev_part_hashes: Dict[str, str] = {}
    if prev_manifest:
        for pb in prev_manifest.get("small_bundles", []):
            if pb.get("name") and pb.get("sha256"):
                prev_bundle_hashes[pb["name"]] = pb["sha256"]
        for plf in prev_manifest.get("large_files", []):
            for pp in plf.get("parts", []):
                if pp.get("name") and pp.get("sha256"):
                    prev_part_hashes[pp["name"]] = pp["sha256"]

    skipped_bytes = 0
    for b in small_bundles:
        b_name = b["name"]
        if b_name in existing_assets and existing_assets[b_name] >= b["raw_size"] and existing_assets[b_name] > 0:
            b["already_uploaded"] = True
            b["size"] = existing_assets[b_name]
            b["sha256"] = prev_bundle_hashes.get(b_name)
            skipped_bytes += b["raw_size"]

    for lf in large_files:
        for p in lf["parts"]:
            p_name = p["name"]
            if existing_assets.get(p_name) == p["size"]:
                p["already_uploaded"] = True
                if not p.get("sha256"):
                    p["sha256"] = prev_part_hashes.get(p_name)
                skipped_bytes += p["size"]

    active_workers = assign_workers_lpt(small_bundles, large_files, max_workers)
    has_work = len(active_workers) > 0

    plan_doc: Dict[str, Any] = {
        "repo_id": repo_id,
        "repo_type": repo_type,
        "revision": revision,
        "commit_sha": commit_sha,
        "default_out_dir": safe_model_name,
        "github_repo": args.github_repo,
        "release_tag": release_tag,
        "retention_days": retention_days,
        "release_download_base_url": f"https://github.com/{args.github_repo}/releases/download/{release_tag}",
        "include": include_pats,
        "exclude": exclude_pats,
        "total_files": len(matched_files),
        "total_bytes": total_bytes,
        "total_assets": total_assets,
        "chunk_size": CHUNK_SIZE,
        "active_workers": active_workers,
        "small_bundles": small_bundles,
        "large_files": large_files,
    }

    os.makedirs(os.path.dirname(os.path.abspath(args.out_plan)), exist_ok=True)
    with open(args.out_plan, "w", encoding="utf-8", newline="\n") as f:
        json.dump(plan_doc, f, ensure_ascii=False, indent=2)

    write_github_output(args.github_output, "release_tag", release_tag)
    write_github_output(args.github_output, "has_work", "true" if has_work else "false")
    write_github_output(args.github_output, "matrix", json.dumps({"worker": active_workers}))

    summary_md = (
        f"### 📦 HFTarBuilder 搬运计划\n"
        f"- **源仓库**: [`{repo_id}`](https://huggingface.co/{'datasets/' + repo_id if repo_type == 'dataset' else repo_id}) (`{commit_sha[:12]}`)\n"
        f"- **匹配文件数**: `{len(matched_files)}` 个文件，总计 **`{human_bytes(total_bytes)}`**\n"
        f"- **目标 Release**: `{release_tag}`（共 `{total_assets}` 个数据分包，单包上限 `1.90 GiB`）\n"
        f"- **断点续传已跳过**: `{human_bytes(skipped_bytes)}`\n"
        f"- **并发节点数**: `{len(active_workers)}` 台 Runner\n"
    )
    append_step_summary(summary_md)
    log(
        f"Plan ready: {len(matched_files)} files ({human_bytes(total_bytes)}), "
        f"{total_assets} release slices, active_workers={active_workers}"
    )


# ==============================================================================
# Stage 2: TRANSFER
# ==============================================================================

def resolve_hf_download_url(
    repo_id: str,
    repo_type: str,
    revision: str,
    rfilename: str,
    hf_token: Optional[str],
) -> Tuple[str, Dict[str, str], bool]:
    """
    Follow HuggingFace resolve redirects safely (stripping Authorization header
    before S3/CloudFront/Xet CDN hops) and probe HTTP Range (206) support.
    """
    url = hf_hub_url(repo_id=repo_id, filename=rfilename, repo_type=repo_type, revision=revision)
    session = requests.Session()
    try:
        for _ in range(10):
            host = (urlparse(url).hostname or "").lower()
            headers: Dict[str, str] = {
                "User-Agent": "HFTarBuilder/1.0",
                "Accept-Encoding": "identity",
            }
            if hf_token and (host == "huggingface.co" or host.endswith(".huggingface.co")):
                headers["Authorization"] = f"Bearer {hf_token}"

            probe_headers = dict(headers)
            probe_headers["Range"] = "bytes=0-0"

            resp = session.get(
                url,
                headers=probe_headers,
                stream=True,
                allow_redirects=False,
                timeout=(20, 60),
            )
            try:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location")
                    if not loc:
                        raise RuntimeError(f"Redirect {resp.status_code} missing Location header for {rfilename}")
                    url = urljoin(url, loc)
                    continue

                if resp.status_code == 429:
                    retry_after = float(resp.headers.get("Retry-After", "10"))
                    log(f"[WARN] HF 429 rate limit during URL resolve, sleeping {retry_after}s...")
                    time.sleep(min(120.0, max(2.0, retry_after)))
                    continue

                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code} resolving {rfilename}: {resp.text[:200]}")

                supports_range = resp.status_code == 206
                return url, headers, supports_range
            finally:
                resp.close()
        raise RuntimeError(f"Too many redirects resolving {rfilename}")
    finally:
        session.close()


def _write_all_unbuffered(f: Any, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    total = len(view)
    while written < total:
        n = f.write(view[written:])
        if n is None or n <= 0:
            raise IOError("Short/zero write to slice file")
        written += n


def download_part_ranged(
    repo_id: str,
    repo_type: str,
    commit_sha: str,
    rfilename: str,
    hf_token: Optional[str],
    part_path: str,
    part_offset: int,
    part_size: int,
    num_threads: int = RANGE_THREADS,
) -> None:
    """
    Download a single <=1900MiB slice using 4 concurrent byte-range streams
    directly into pre-allocated part_path (peak disk usage = 1.90 GB!).
    """
    if part_size == 0:
        with open(part_path, "wb"):
            pass
        return

    url_lock = threading.Lock()
    state: Dict[str, Any] = {}

    def refresh_url() -> Tuple[str, Dict[str, str]]:
        cdn_url, hdrs, supports_range = resolve_hf_download_url(
            repo_id, repo_type, commit_sha, rfilename, hf_token
        )
        if not supports_range:
            raise RuntimeError(f"CDN endpoint for {rfilename} did not return 206 Partial Content")
        state["url"] = cdn_url
        state["headers"] = hdrs
        state["ts"] = time.monotonic()
        return cdn_url, hdrs

    refresh_url()

    # Pre-allocate exact part file size
    with open(part_path, "wb") as f:
        f.truncate(part_size)

    actual_threads = num_threads if part_size >= 32 * 1024 * 1024 else 1
    seg_len = math.ceil(part_size / actual_threads)
    segments: List[Tuple[int, int]] = []
    for i in range(actual_threads):
        rel_start = i * seg_len
        if rel_start >= part_size:
            break
        rel_end = min(part_size - 1, (i + 1) * seg_len - 1)
        segments.append((rel_start, rel_end))

    def fetch_segment(rel_start: int, rel_end: int) -> None:
        expected = rel_end - rel_start + 1
        abs_start = part_offset + rel_start
        abs_end = part_offset + rel_end

        for attempt in range(1, 8):
            with url_lock:
                # Proactively refresh if URL older than 25 minutes
                if time.monotonic() - state["ts"] > 1500:
                    refresh_url()
                cur_url = state["url"]
                cur_headers = dict(state["headers"])

            cur_headers["Range"] = f"bytes={abs_start}-{abs_end}"
            try:
                with requests.get(cur_url, headers=cur_headers, stream=True, timeout=(20, 90)) as resp:
                    if resp.status_code in (401, 403):
                        with url_lock:
                            refresh_url()
                        raise RuntimeError(f"Signed CDN URL expired (HTTP {resp.status_code}), refreshed")
                    if resp.status_code == 429:
                        wait_ra = float(resp.headers.get("Retry-After", "15"))
                        time.sleep(min(120.0, max(3.0, wait_ra)))
                        raise RuntimeError("HTTP 429 rate limited")
                    if resp.status_code != 206:
                        raise RuntimeError(f"Expected HTTP 206, got {resp.status_code}")

                    received = 0
                    with open(part_path, "r+b", buffering=0) as out_f:
                        out_f.seek(rel_start)
                        for chunk in resp.iter_content(chunk_size=IO_BUFFER_SIZE):
                            if not chunk:
                                continue
                            _write_all_unbuffered(out_f, chunk)
                            received += len(chunk)

                    if received != expected:
                        raise IOError(f"Incomplete segment read: got {received}, expected {expected}")
                    return
            except Exception as exc:
                if attempt == 7:
                    raise RuntimeError(
                        f"Failed downloading range {abs_start}-{abs_end} of {rfilename} after 7 attempts: {exc}"
                    ) from exc
                backoff = min(60.0, (2 ** attempt) + random.uniform(0.2, 1.5))
                log(f"[WARN] Segment retry {attempt}/7 for {rfilename} ({exc}) -> waiting {backoff:.1f}s")
                time.sleep(backoff)

    with ThreadPoolExecutor(max_workers=len(segments)) as pool:
        futures = [pool.submit(fetch_segment, s, e) for s, e in segments]
        for fut in as_completed(futures):
            fut.result()


def stream_and_upload_fallback(
    cdn_url: str,
    headers: Dict[str, str],
    lf: Dict[str, Any],
    work_dir: str,
    github_repo: str,
    release_tag: str,
) -> Dict[str, str]:
    """Sequential fallback if an endpoint ever returns 200 OK instead of 206 Partial Content."""
    part_hashes: Dict[str, str] = {}
    full_hasher = hashlib.sha256()

    with requests.get(cdn_url, headers=headers, stream=True, timeout=(20, 120)) as resp:
        resp.raise_for_status()
        chunk_iter = resp.iter_content(chunk_size=IO_BUFFER_SIZE)
        leftover = b""

        for part in lf["parts"]:
            p_name = part["name"]
            p_size = part["size"]
            part_path = os.path.join(work_dir, p_name)
            p_hasher = hashlib.sha256()
            remaining = p_size

            with open(part_path, "wb") as out_f:
                if leftover:
                    take = leftover[:remaining]
                    leftover = leftover[remaining:]
                    out_f.write(take)
                    p_hasher.update(take)
                    full_hasher.update(take)
                    remaining -= len(take)

                while remaining > 0:
                    try:
                        buf = next(chunk_iter)
                    except StopIteration:
                        raise IOError(f"Stream ended early while reading {p_name} ({remaining} bytes short)")
                    if not buf:
                        continue
                    if len(buf) <= remaining:
                        out_f.write(buf)
                        p_hasher.update(buf)
                        full_hasher.update(buf)
                        remaining -= len(buf)
                    else:
                        take = buf[:remaining]
                        leftover = buf[remaining:]
                        out_f.write(take)
                        p_hasher.update(take)
                        full_hasher.update(take)
                        remaining = 0

            p_sha = p_hasher.hexdigest()
            part_hashes[p_name] = p_sha

            # Verify full LFS SHA256 before uploading the final slice
            if part["part_index"] == len(lf["parts"]) - 1 and lf.get("lfs_sha256"):
                got_full = full_hasher.hexdigest()
                if got_full.lower() != lf["lfs_sha256"].lower():
                    os.remove(part_path)
                    raise RuntimeError(
                        f"Official LFS SHA256 mismatch for {lf['rfilename']}! Expected {lf['lfs_sha256']}, got {got_full}"
                    )

            if not part["already_uploaded"]:
                log(f"Uploading {p_name} ({human_bytes(p_size)})...")
                run_gh(["release", "upload", release_tag, part_path, "--clobber", "--repo", github_repo])
            os.remove(part_path)

    return part_hashes


def process_small_bundle(
    bundle: Dict[str, Any],
    plan: Dict[str, Any],
    work_dir: str,
    hf_token: Optional[str],
) -> Dict[str, Any]:
    b_name = bundle["name"]
    stage_dir = os.path.join(work_dir, f"stage_{bundle['bundle_id']}")
    tar_path = os.path.join(work_dir, b_name)
    os.makedirs(stage_dir, exist_ok=True)

    log(f"Downloading {len(bundle['files'])} small files for {b_name} ({human_bytes(bundle['raw_size'])})...")
    downloaded_paths: Dict[str, str] = {}
    try:
        for f_item in bundle["files"]:
            rfn = f_item["rfilename"]
            for attempt in range(1, 6):
                try:
                    dl_path = hf_hub_download(
                        repo_id=plan["repo_id"],
                        repo_type=plan["repo_type"],
                        revision=plan["commit_sha"],
                        filename=rfn,
                        local_dir=stage_dir,
                        token=hf_token,
                    )
                    if f_item.get("lfs_sha256"):
                        got_sha = sha256_file(dl_path)
                        if got_sha.lower() != f_item["lfs_sha256"].lower():
                            raise RuntimeError(f"SHA256 mismatch on {rfn}: got {got_sha}")
                    downloaded_paths[rfn] = dl_path
                    break
                except Exception as exc:
                    if attempt == 5:
                        raise
                    wait_s = (2 ** attempt) + random.uniform(0.5, 2.0)
                    log(f"[WARN] Retry {attempt}/5 downloading {rfn}: {exc} -> {wait_s:.1f}s")
                    time.sleep(wait_s)

        log(f"Packing {b_name} ...")
        with tarfile.open(tar_path, "w", format=tarfile.PAX_FORMAT) as tf:
            for f_item in sorted(bundle["files"], key=lambda x: x["rfilename"]):
                rfn = f_item["rfilename"]
                tf.add(downloaded_paths[rfn], arcname=rfn, recursive=False)

        tar_size = os.path.getsize(tar_path)
        if tar_size >= 2 * 1024 * 1024 * 1024:
            raise RuntimeError(f"Bundle {b_name} exceeded 2GiB ({tar_size} bytes)")
        tar_sha = sha256_file(tar_path)

        log(f"Uploading {b_name} ({human_bytes(tar_size)}, sha256={tar_sha[:12]}...)...")
        run_gh(["release", "upload", plan["release_tag"], tar_path, "--clobber", "--repo", plan["github_repo"]])

        return {
            "name": b_name,
            "size": tar_size,
            "sha256": tar_sha,
        }
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)
        if os.path.exists(tar_path):
            os.remove(tar_path)


def process_large_file(
    lf: Dict[str, Any],
    plan: Dict[str, Any],
    work_dir: str,
    hf_token: Optional[str],
) -> Dict[str, str]:
    rfn = lf["rfilename"]
    parts = lf["parts"]
    pending = [p for p in parts if not p["already_uploaded"]]
    if not pending:
        log(f"[SKIP] All slices already uploaded for {rfn}")
        return {}

    log(
        f"Processing {rfn} ({human_bytes(lf['size'])}, "
        f"{len(pending)}/{len(parts)} slice(s) to transfer)..."
    )

    cdn_url, hdrs, supports_range = resolve_hf_download_url(
        plan["repo_id"], plan["repo_type"], plan["commit_sha"], rfn, hf_token
    )
    if not supports_range:
        log(f"[INFO] Endpoint for {rfn} returned 200 OK (no Range); using sequential slice streamer.")
        return stream_and_upload_fallback(
            cdn_url, hdrs, lf, work_dir, plan["github_repo"], plan["release_tag"]
        )

    all_in_this_run = len(pending) == len(parts)
    full_hasher = hashlib.sha256() if all_in_this_run else None
    part_hashes: Dict[str, str] = {}

    for part in parts:
        p_name = part["name"]
        if part["already_uploaded"]:
            continue

        part_path = os.path.join(work_dir, p_name)
        t0 = time.monotonic()
        try:
            download_part_ranged(
                repo_id=plan["repo_id"],
                repo_type=plan["repo_type"],
                commit_sha=plan["commit_sha"],
                rfilename=rfn,
                hf_token=hf_token,
                part_path=part_path,
                part_offset=part["offset"],
                part_size=part["size"],
            )
            dl_sec = max(0.001, time.monotonic() - t0)
            speed_mb = (part["size"] / (1024 * 1024)) / dl_sec

            p_sha = sha256_file(part_path, extra_hasher=full_hasher)
            part_hashes[p_name] = p_sha

            if (
                all_in_this_run
                and full_hasher is not None
                and part["part_index"] == len(parts) - 1
                and lf.get("lfs_sha256")
            ):
                got_full = full_hasher.hexdigest()
                if got_full.lower() != lf["lfs_sha256"].lower():
                    raise RuntimeError(
                        f"Official HuggingFace LFS SHA256 mismatch for {rfn}! "
                        f"Expected {lf['lfs_sha256']}, got {got_full}"
                    )
                log(f"[OK] Verified official HuggingFace LFS SHA256 for {rfn}: {got_full[:16]}...")

            log(
                f"Uploading slice {part['part_index'] + 1}/{len(parts)}: {p_name} "
                f"({human_bytes(part['size'])}, pulled at {speed_mb:.1f} MiB/s)..."
            )
            run_gh(["release", "upload", plan["release_tag"], part_path, "--clobber", "--repo", plan["github_repo"]])
        finally:
            if os.path.exists(part_path):
                os.remove(part_path)

    return part_hashes


def cmd_transfer(args: argparse.Namespace) -> None:
    hf_token = get_hf_token()
    worker_id = int(args.worker_id)
    with open(args.plan, "r", encoding="utf-8") as f:
        plan: Dict[str, Any] = json.load(f)

    work_dir = os.path.abspath(args.work_dir)
    os.makedirs(work_dir, exist_ok=True)

    my_bundles = [b for b in plan["small_bundles"] if b.get("worker_id") == worker_id]
    my_files = [lf for lf in plan["large_files"] if lf.get("worker_id") == worker_id]

    log(f"Worker #{worker_id} starting: {len(my_bundles)} small bundle(s), {len(my_files)} large file(s)")

    bundle_results: Dict[str, Dict[str, Any]] = {}
    part_hashes: Dict[str, str] = {}

    for b in my_bundles:
        res = process_small_bundle(b, plan, work_dir, hf_token)
        bundle_results[b["name"]] = res

    for lf in my_files:
        p_map = process_large_file(lf, plan, work_dir, hf_token)
        part_hashes.update(p_map)

    result_doc = {
        "worker_id": worker_id,
        "bundles": bundle_results,
        "part_hashes": part_hashes,
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out_result)), exist_ok=True)
    with open(args.out_result, "w", encoding="utf-8", newline="\n") as f:
        json.dump(result_doc, f, ensure_ascii=False, indent=2)

    log(f"Worker #{worker_id} completed all assigned tasks.")


# ==============================================================================
# Stage 3: FINALIZE
# ==============================================================================

def cmd_finalize(args: argparse.Namespace) -> None:
    with open(args.plan, "r", encoding="utf-8") as f:
        plan: Dict[str, Any] = json.load(f)

    # Merge worker outputs
    bundle_updates: Dict[str, Dict[str, Any]] = {}
    part_hash_updates: Dict[str, str] = {}
    if args.results_dir and os.path.isdir(args.results_dir):
        for root, _, filenames in os.walk(args.results_dir):
            for fn in filenames:
                if fn.startswith("worker_result_") and fn.endswith(".json"):
                    with open(os.path.join(root, fn), "r", encoding="utf-8") as wf:
                        wdoc = json.load(wf)
                    bundle_updates.update(wdoc.get("bundles", {}))
                    part_hash_updates.update(wdoc.get("part_hashes", {}))

    # Query GitHub Release to strictly verify every single expected asset landed intact
    release_tag = plan["release_tag"]
    github_repo = plan["github_repo"]
    view_res = run_gh(["release", "view", release_tag, "--repo", github_repo, "--json", "assets,url"])
    rel_info = json.loads(view_res.stdout)
    release_html_url = rel_info["url"]
    uploaded_map: Dict[str, int] = {a["name"]: int(a["size"]) for a in rel_info.get("assets", [])}

    missing_or_bad: List[str] = []

    for b in plan["small_bundles"]:
        b_name = b["name"]
        if b_name in bundle_updates:
            b["size"] = bundle_updates[b_name]["size"]
            b["sha256"] = bundle_updates[b_name]["sha256"]
        actual_sz = uploaded_map.get(b_name)
        if actual_sz is None:
            missing_or_bad.append(f"{b_name} (missing)")
        elif b["size"] is not None and actual_sz != b["size"]:
            missing_or_bad.append(f"{b_name} (size {actual_sz} != {b['size']})")
        else:
            b["size"] = actual_sz

    for lf in plan["large_files"]:
        for p in lf["parts"]:
            p_name = p["name"]
            if p_name in part_hash_updates:
                p["sha256"] = part_hash_updates[p_name]
            actual_sz = uploaded_map.get(p_name)
            if actual_sz != p["size"]:
                missing_or_bad.append(f"{p_name} (got {actual_sz}, expected {p['size']})")

    if missing_or_bad:
        raise SystemExit(
            f"::error::Release 完整性核验未通过，以下分卷缺失或大小异常: {', '.join(missing_or_bad[:10])}"
        )

    out_dir = os.path.abspath(args.out_dir)
    os.makedirs(out_dir, exist_ok=True)

    base_dl = plan["release_download_base_url"]
    retention_days = float(plan.get("retention_days", 4.0))
    if retention_days > 0:
        expires_epoch = int(time.time() + retention_days * 86400)
        expires_iso = datetime.fromtimestamp(expires_epoch, tz=CST).isoformat()
        expires_human = datetime.fromtimestamp(expires_epoch, tz=CST).strftime("%Y-%m-%d %H:%M")
        retention_badge = f"⏰ **{expires_human} (北京时间)**（保留 `{retention_days:g}` 天后自动销毁）"
        expires_comment = f"\n<!-- HFTAR_EXPIRES_AT_EPOCH: {expires_epoch} -->\n"
    else:
        expires_iso = None
        retention_badge = "♾️ **永久保留**（未开启自动销毁）"
        expires_comment = ""

    manifest: Dict[str, Any] = {
        "generator": "HFTarBuilder",
        "generated_at": datetime.now(CST).isoformat(),
        "retention_days": retention_days,
        "expires_at": expires_iso,
        "repo_id": plan["repo_id"],
        "repo_type": plan["repo_type"],
        "revision": plan["revision"],
        "commit_sha": plan["commit_sha"],
        "default_out_dir": plan["default_out_dir"],
        "github_repo": github_repo,
        "release_tag": release_tag,
        "release_download_base_url": base_dl,
        "total_files": plan["total_files"],
        "total_bytes": plan["total_bytes"],
        "small_bundles": [
            {
                "name": b["name"],
                "size": b["size"],
                "sha256": b.get("sha256"),
                "file_count": len(b["files"]),
                "files": [x["rfilename"] for x in b["files"]],
            }
            for b in plan["small_bundles"]
        ],
        "large_files": [
            {
                "rfilename": lf["rfilename"],
                "size": lf["size"],
                "lfs_sha256": lf.get("lfs_sha256"),
                "parts": [
                    {
                        "name": p["name"],
                        "size": p["size"],
                        "sha256": p.get("sha256"),
                    }
                    for p in lf["parts"]
                ],
            }
            for lf in plan["large_files"]
        ],
    }

    manifest_path = os.path.join(out_dir, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    # sha256sums.txt for standard `sha256sum -c`
    sha_lines: List[str] = []
    for b in manifest["small_bundles"]:
        if b.get("sha256"):
            sha_lines.append(f"{b['sha256']}  {b['name']}")
    for lf in manifest["large_files"]:
        for p in lf["parts"]:
            if p.get("sha256"):
                sha_lines.append(f"{p['sha256']}  {p['name']}")

    sha_path = os.path.join(out_dir, "sha256sums.txt")
    with open(sha_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(sha_lines) + ("\n" if sha_lines else ""))

    # Cross-platform zero-extra-space restore scripts
    restore_sh_path = os.path.join(out_dir, "restore.sh")
    with open(restore_sh_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(render_restore_sh(manifest))
    os.chmod(restore_sh_path, 0o755)

    restore_ps1_path = os.path.join(out_dir, "restore.ps1")
    with open(restore_ps1_path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write(render_restore_ps1(manifest))

    restore_bat_path = os.path.join(out_dir, "restore.bat")
    with open(restore_bat_path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write(render_restore_bat())

    # urls.txt containing every asset URL for aria2c / IDM / Thunder / Motrix batch download
    helper_names = ["manifest.json", "sha256sums.txt", "restore.sh", "restore.ps1", "restore.bat"]
    data_names = [b["name"] for b in manifest["small_bundles"]] + [
        p["name"] for lf in manifest["large_files"] for p in lf["parts"]
    ]
    all_asset_urls = [f"{base_dl}/{name}" for name in (helper_names + data_names)]
    urls_path = os.path.join(out_dir, "urls.txt")
    with open(urls_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(all_asset_urls) + "\n")

    upload_files = [manifest_path, sha_path, restore_sh_path, restore_ps1_path, restore_bat_path, urls_path]
    log("Uploading manifest, checksums, urls.txt, and restore scripts to Release...")
    run_gh(["release", "upload", release_tag, *upload_files, "--clobber", "--repo", github_repo])

    hf_link = (
        f"https://huggingface.co/datasets/{plan['repo_id']}"
        if plan["repo_type"] == "dataset"
        else f"https://huggingface.co/{plan['repo_id']}"
    )
    release_notes = f"""## 📦 HuggingFace 离线包：`{plan['repo_id']}`

| 属性 | 详情 |
| :--- | :--- |
| **源仓库** | [{plan['repo_id']}]({hf_link}) (`{plan['repo_type']}`) |
| **Commit 版本** | `{plan['commit_sha']}` |
| **总大小 / 文件数** | **{human_bytes(plan['total_bytes'])}**（共 `{plan['total_files']}` 个原始文件，切分为 `{len(data_names)}` 个 `<1.9GB` 分片） |
| **数据过期时间** | {retention_badge} |
| **一键批量直链清单** | [📄 点击下载 `urls.txt`]({base_dl}/urls.txt) |

---

### 🚀 还原与下载方法（原地合并，无需双倍硬盘空间！）

> 💡 **省空间黑科技**：`restore.sh` 与 `restore.ps1` 默认采用 **“原地追加合并（边合边删分片）”** 技术——还原 100GB 模型只需要 ~102GB 磁盘空间，**不需要 200GB**！（如需保留原始分片，请加 `--keep-parts` 或 `-KeepParts` 参数）

#### 方式一：下载器满速拉取 + 本地离线一键还原（推荐内网搬运 / 大模型）
1. 下载 [`urls.txt`]({base_dl}/urls.txt)，将其中的链接全部导入 **IDM / Motrix / 迅雷**，或使用 `aria2c` 满速拉取到同一文件夹：
   ```bash
   # 直连多线程下载：
   aria2c -x 16 -s 16 -k 1M -c -i urls.txt

   # 国内若直连慢，可一键批量加上 GitHub Release 加速前缀（以 gh-proxy 为例，可换任意可用加速站）：
   sed 's#^https://github.com/#https://gh-proxy.com/https://github.com/#' urls.txt > urls_cn.txt
   aria2c -x 16 -s 16 -k 1M -c -i urls_cn.txt
   ```
2. 在下载好的文件夹内一键校验并还原完整目录结构：
   - **Windows**：直接双击 **`restore.bat`**（或在 PowerShell 执行 `.\\restore.ps1`）
   - **Linux / macOS**：执行 `bash restore.sh`

---

#### 方式二：服务器一行命令“边下载边合并”（连 `urls.txt` 都不用手动导）
如果目标 Linux / Windows 机器可联网，只需下载 `restore.sh`（或 `restore.ps1`），它会自动**逐片拉取 ➔ SHA256 校验 ➔ 追加合并 ➔ 立即删除分片**：

```bash
# Linux / macOS（直连）
curl -fL -O {base_dl}/restore.sh && bash restore.sh --download

# Linux / macOS（搭配国内 GitHub 加速前缀）
curl -fL -O https://gh-proxy.com/{base_dl}/restore.sh && bash restore.sh --download --proxy https://gh-proxy.com/
```

```powershell
# Windows PowerShell（搭配国内 GitHub 加速前缀示例）
Invoke-WebRequest -Uri "{base_dl}/restore.ps1" -OutFile restore.ps1
powershell -ExecutionPolicy Bypass -File .\\restore.ps1 -Download -Proxy "https://gh-proxy.com/"
```
{expires_comment}"""
    notes_path = os.path.join(out_dir, "RELEASE_NOTES.md")
    with open(notes_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(release_notes)

    log("Publishing Release as ready...")
    edit_res = run_gh(
        [
            "release",
            "edit",
            release_tag,
            "--repo",
            github_repo,
            "--prerelease=false",
            "--latest",
            "--notes-file",
            notes_path,
        ],
        check=False,
    )
    if edit_res.returncode != 0:
        run_gh(
            [
                "release",
                "edit",
                release_tag,
                "--repo",
                github_repo,
                "--prerelease=false",
                "--notes-file",
                notes_path,
            ]
        )

    append_step_summary(
        f"### ✅ 发布完成！\n"
        f"- **Release 页面**: [{release_tag}]({release_html_url})\n"
        f"- **批量下载直链清单**: [`urls.txt`]({base_dl}/urls.txt)\n"
        f"- **总体积**: `{human_bytes(plan['total_bytes'])}`（共 `{len(data_names)}` 个数据分卷 + 还原脚本）\n"
    )
    log(f"All done! Release published at: {release_html_url}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="HFTarBuilder CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Create slice & matrix execution plan")
    p_plan.add_argument("--repo-id", required=True)
    p_plan.add_argument("--repo-type", default="model", choices=["model", "dataset", "space"])
    p_plan.add_argument("--revision", default="main")
    p_plan.add_argument("--include", default="")
    p_plan.add_argument("--exclude", default="")
    p_plan.add_argument("--workers", default="2")
    p_plan.add_argument("--release-tag", default="")
    p_plan.add_argument("--retention-days", default="4")
    p_plan.add_argument("--clean-old-releases", default="false")
    p_plan.add_argument("--github-repo", required=True)
    p_plan.add_argument("--out-plan", required=True)
    p_plan.add_argument("--github-output", default="")
    p_plan.set_defaults(func=cmd_plan)

    p_tx = sub.add_parser("transfer", help="Execute worker slice download & release upload")
    p_tx.add_argument("--plan", required=True)
    p_tx.add_argument("--worker-id", required=True)
    p_tx.add_argument("--work-dir", required=True)
    p_tx.add_argument("--out-result", required=True)
    p_tx.set_defaults(func=cmd_transfer)

    p_fin = sub.add_parser("finalize", help="Verify release assets and generate restore scripts")
    p_fin.add_argument("--plan", required=True)
    p_fin.add_argument("--results-dir", default="")
    p_fin.add_argument("--out-dir", required=True)
    p_fin.set_defaults(func=cmd_finalize)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
