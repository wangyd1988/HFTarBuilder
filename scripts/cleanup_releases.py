#!/usr/bin/env python3
"""
Zero-dependency GitHub Release expiration cleaner for HFTarBuilder.
Scans repository Releases for `<!-- HFTAR_EXPIRES_AT_EPOCH: <unix_ts> -->` markers
(or deletes all Releases when --delete-all is passed) along with their Git tags.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone, timedelta
import json
import os
import re
import subprocess
import time
from typing import Any, Dict, List

CST = timezone(timedelta(hours=8))
EXPIRES_RE = re.compile(r"<!--\s*HFTAR_EXPIRES_AT_EPOCH:\s*(\d+)\s*-->")


def log(msg: str) -> None:
    now = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def append_summary(md: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(md + "\n")


def cleanup_releases(
    github_repo: str,
    exclude_tag: str = "",
    delete_all: bool = False,
) -> int:
    res = subprocess.run(
        ["gh", "api", f"repos/{github_repo}/releases", "--paginate"],
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        log(f"[WARN] Failed to list releases for {github_repo}: {res.stderr.strip()}")
        return 0

    raw = res.stdout.strip()
    if not raw:
        log("No releases found.")
        return 0

    # `gh api --paginate` may output concatenated JSON arrays `[...][...]` across pages
    releases: List[Dict[str, Any]] = []
    decoder = json.JSONDecoder()
    idx = 0
    length = len(raw)
    while idx < length:
        while idx < length and raw[idx].isspace():
            idx += 1
        if idx >= length:
            break
        obj, next_idx = decoder.raw_decode(raw, idx)
        if isinstance(obj, list):
            releases.extend(obj)
        idx = next_idx

    now_epoch = int(time.time())
    deleted_tags: List[str] = []
    kept_count = 0

    for rel in releases:
        tag = (rel.get("tag_name") or "").strip()
        if not tag or tag == exclude_tag:
            continue

        body = rel.get("body") or ""
        should_delete = False
        reason = ""

        if delete_all:
            should_delete = True
            reason = "delete_all=true"
        else:
            m = EXPIRES_RE.search(body)
            if m:
                exp_epoch = int(m.group(1))
                exp_str = datetime.fromtimestamp(exp_epoch, tz=CST).strftime("%Y-%m-%d %H:%M CST")
                if now_epoch >= exp_epoch:
                    should_delete = True
                    reason = f"expired at {exp_str}"
                else:
                    kept_count += 1
                    log(f"[KEEP] {tag} (expires at {exp_str})")
            else:
                kept_count += 1

        if should_delete:
            log(f"[DEL ] Deleting release & git tag: {tag} ({reason})...")
            del_Args = ["gh", "release", "delete", tag, "--repo", github_repo, "--cleanup-tag", "--yes"]
            del_res = subprocess.run(del_Args, text=True, capture_output=True, encoding="utf-8", errors="replace")
            if del_res.returncode == 0:
                deleted_tags.append(f"`{tag}` ({reason})")
            else:
                log(f"[WARN] Failed deleting {tag}: {del_res.stderr.strip()}")

    summary_lines = [
        "### 🧹 Release 自动清理巡检报告",
        f"- **已清理数量**: `{len(deleted_tags)}`",
        f"- **未到期保留数量**: `{kept_count}`",
    ]
    if deleted_tags:
        summary_lines.append("- **已删除列表**: " + ", ".join(deleted_tags))
    append_summary("\n".join(summary_lines))
    log(f"Cleanup finished: deleted={len(deleted_tags)}, kept={kept_count}")
    return len(deleted_tags)


def main() -> None:
    p = argparse.ArgumentParser(description="Clean expired HFTarBuilder GitHub Releases")
    p.add_argument("--github-repo", required=True, help="owner/repo")
    p.add_argument("--exclude-tag", default="", help="Tag to skip deleting")
    p.add_argument("--delete-all", default="false", help="true/false to delete all releases")
    args = p.parse_args()

    cleanup_releases(
        github_repo=args.github_repo,
        exclude_tag=args.exclude_tag.strip(),
        delete_all=str(args.delete_all).lower() == "true",
    )


if __name__ == "__main__":
    main()
