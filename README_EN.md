# HFTarBuilder — HuggingFace Large Model & Dataset Release Packer

[中文文档](./README.md) | Sister Project: [DockerTarBuilder](https://github.com/wangyd1988/DockerTarBuilder)

Package and mirror large **HuggingFace** models and datasets (**including 100GB ~ 600GB+ LLMs**) into **GitHub Releases** via GitHub Actions—bypassing both the ~65GB GitHub runner disk limit and the 2GiB per-asset Release cap, complete with batch download URL lists and **zero-extra-disk-space restore scripts** for Windows, Linux, and macOS.

---

## ✨ Highlights

- **100GB+ Ready (< 2GB Peak Runner Disk)**: Streams weights in `1.90 GiB` slices via multi-connection HTTP `Range` requests, verifies official HuggingFace LFS SHA256 checksums, uploads straight to GitHub Releases, and deletes local slices immediately.
- **Matrix Parallelism & Resume Support**: Distribute transfers across `1`, `2`, or `4` parallel GitHub runners using Longest-Processing-Time-First load balancing. Re-running with an existing `release_tag` automatically skips already-uploaded slices.
- **Auto-Expiring Releases (Default 4 Days)**: Built-in `retention_days` marker + scheduled cleaner workflow automatically deletes expired Releases and tags so temporary transfers never pile up.
- **Zero-Extra-Space Local Restore**: Auto-generates dependency-free `restore.sh` (Linux/macOS) and `restore.ps1` / `restore.bat` (Windows) that append slices in-place while deleting merged parts—restoring a 100GB model requires ~102GB local disk instead of 200GB.

---

## 🚀 Quick Start

1. **Fork** this repository as a **Public** repo.
2. *(Recommended)* Add your free HuggingFace Read token in `Settings -> Secrets and variables -> Actions` as **`HF_TOKEN`** (prevents shared-IP HTTP `429` rate limits and unlocks gated models like Llama, Gemma, and FLUX).
3. Open **Actions -> HF Tar Builder -> Run workflow**, enter `repo_id` (e.g., `Qwen/Qwen2.5-72B-Instruct`), optional `include` / `exclude` globs (e.g., `*Q4_K_M*.gguf`), and click **Run workflow**.
4. Once finished, visit **Releases**:
   - Batch download all links in `urls.txt` using `aria2c -x 16 -s 16 -k 1M -c -i urls.txt` (or IDM / Motrix), then double-click `restore.bat` (Windows) or run `bash restore.sh` (Linux/macOS).
   - Or stream-download and merge slice-by-slice in one command:
     ```bash
     curl -fL -O <RELEASE_BASE_URL>/restore.sh && bash restore.sh --download
     ```

## 📄 License
[MIT License](./LICENSE)
