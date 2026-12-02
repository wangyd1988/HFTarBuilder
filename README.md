# HFTarBuilder — HuggingFace 大模型 / 数据集离线打包搬运器

[English Documentation](./README_EN.md) | 姊妹项目：[DockerTarBuilder](https://github.com/wangyd1988/DockerTarBuilder)

借助 GitHub Actions 北美机房的高速带宽，一键将 **HuggingFace** 上的大模型或数据集（**支持 100GB ~ 600GB+ 超大规模模型**）自动拉取、校验、切分为 `< 1.9GB` 分片并发布到你自己的 **GitHub Release**，附带直链批量下载清单与 **Windows / Linux / macOS 零额外空间一键还原脚本**。

---

## ✨ 核心特性

- **突破 65GB 磁盘墙（通吃 100GB+ 超大模型）**：采用 **HTTP Range 分段流式拉取 + 即切即传即删** 架构，Runner 峰值磁盘占用始终不超过 **2GB**，哪怕几百 GB 的满血大模型也能在免费 GitHub Actions 上稳定搬运。
- **突破 GitHub Release 2GB 单文件限制**：`< 50MB` 的配置/分词器小文件自动归拢为 `000_small_files.tar`（保留完整子目录），大权重文件自动按 `1.9GB` 切分上传 Release（免登录直链下载，完美兼容 `aria2c`/IDM/迅雷与各类国内 GitHub Release 加速站）。
- **多机并发加速 + 防限流保护**：支持 `1 / 2 / 4` 台 Runner 并发矩阵搬运（北美同城机房速度高达 `200~500 MB/s`），内置指数退避重试与官方 **LFS SHA256** 源头完整性核验。
- **分卷级断点续传**：若超大模型因意外中断，重新运行时填入相同的 `release_tag`，已上传成功的分卷会自动秒级跳过，只补传缺失部分。
- **本地“零双倍空间”一键还原**：自动生成 `restore.bat` / `restore.ps1`（Windows）与 `restore.sh`（Linux/macOS），采用**边追加合并边删除分片**算法——**本地还原 100GB 模型只需 ~102GB 空间，无需准备 200GB！**

---

## 🚀 使用步骤（三步搞定）

### 第一步：Fork 本仓库（建议保持 Public 公开仓库）
> GitHub 对 **Public 公开仓库** 的 Actions 运行时长和 Release 流量完全免费无上限。

**强烈建议配置 `HF_TOKEN`（免费，防共享 IP 429 限流 & 支持 Llama/Flux/Gemma 等受限模型）：**
1. 前往 [HuggingFace Access Tokens](https://huggingface.co/settings/tokens) 创建一个免费的 `Read` 权限 Token。
2. 打开你 Fork 后的 GitHub 仓库：`Settings` ➔ `Secrets and variables` ➔ `Actions` ➔ `New repository secret`。
3. Name 填 **`HF_TOKEN`**，Secret 填入你的 `hf_xxx` Token 保存即可（全程加密，绝不外泄）。

---

### 第二步：运行 `HF Tar Builder` 工作流
进入仓库顶部的 **`Actions`** 标签页 ➔ 选择左侧 **`HF Tar Builder`** ➔ 点击右侧 **`Run workflow`**：

| 参数 | 说明 |
| :--- | :--- |
| **`repo_id`** | 必填，HuggingFace 仓库 ID 或完整网页链接，如 `Qwen/Qwen2.5-72B-Instruct` |
| **`repo_type`** | 选 `model`（模型）或 `dataset`（数据集） |
| **`revision`** | 分支或 Commit，默认 `main` |
| **`include`** | （可选）仅下载匹配通配符的文件，多个用逗号或空格分隔。<br>例：在 GGUF 仓库只下特定量化版填 `*Q4_K_M*.gguf, *.json` |
| **`exclude`** | （可选）排除冗余文件，避免多下双份权重。<br>例：`*.bin, *.pth, original/*` |
| **`workers`** | 并发搬运节点数，默认 `2`（兼顾极速与零风控，100GB+ 模型可选 `4`） |
| **`retention_days`** | **Release 数据自动保留天数，默认 `4` 天**（到期由定时工作流自动连包带标签彻底销毁；填 `0` 则永久保留） |
| **`release_tag`** | （可选）自定义 Release 标签；**填入未跑完的已有标签即可触发断点续传** |
| **`clean_old_releases`** | 勾选后会在构建前自动清空历史旧 Release（**强烈建议把本仓库当作临时中转站，拉回本地后清理旧包**） |

---

### 第三步：高速下载到本地并一键还原

构建完成后，打开仓库右侧的 **`Releases`** 页面，提供了两种极简用法（Release 页面里也会自动生成当前模型的专属复制命令）：

#### 方式 A：下载器满速拉取 + 本地离线合并（适合内网搬运 / 百 G 大模型）
1. 下载 Release 中的 **`urls.txt`**，将其中的直链批量导入 **IDM / Motrix / 迅雷**，或用 `aria2c` 拉取到同一目录：
   ```bash
   # 直连多线程下载
   aria2c -x 16 -s 16 -k 1M -c -i urls.txt

   # 国内若直连慢，可一键批量添加 GitHub Release 加速站前缀（可替换为任意可用镜像前缀）
   sed 's#^https://github.com/#https://gh-proxy.com/https://github.com/#' urls.txt > urls_cn.txt
   aria2c -x 16 -s 16 -k 1M -c -i urls_cn.txt
   ```
2. 全部下载到同一文件夹后，一键校验并原地合并还原：
   - **Windows**：直接双击文件夹里的 **`restore.bat`**（或在 PowerShell 运行 `.\restore.ps1`）
   - **Linux / macOS**：执行 `bash restore.sh`
   > 注：默认边合并边删除分片以节省一半磁盘空间；如果你需要保留 `.part*` 原始分片备份，请使用 `bash restore.sh --keep-parts` 或 `.\restore.ps1 -KeepParts`。

#### 方式 B：服务器一行命令“在线边下边合”（连 `urls.txt` 都无需手动导入）
如果目标 Linux / Windows 服务器本身能连 GitHub（或加速站），只需拉取 `restore.sh` 并加上 `--download`，它会自动**拉取一片 ➔ 校验 SHA256 ➔ 追加进目标文件 ➔ 删除该分片**：
```bash
# Linux / macOS（搭配加速站前缀示例，直连去掉 --proxy 参数即可）
curl -fL -O https://gh-proxy.com/<你的Release下载前缀>/restore.sh
bash restore.sh --download --proxy https://gh-proxy.com/
```

---

## 🛡️ 防限流与安全使用建议
1. **务必配置 `HF_TOKEN`**：GitHub Actions 使用微软公共 IP 池，匿名裸拉容易撞上别人的请求频控（`429`），挂上自己的免费 `HF_TOKEN` 后配额独立，稳如泰山。
2. **到期自动销毁（默认 4 天）**：仓库自带 `Cleanup Expired Releases` 定时巡检工作流（每 6 小时及每次新建任务时自动检查），超过 `retention_days` 的 Release 会连同 Git 标签自动清理，防止长期囤积触发 GitHub 风控；也可在 Actions 中手动运行该清理工作流一键清仓。

---

## 📄 License
[MIT License](./LICENSE)
