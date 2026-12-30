---
name: colab-gpu
description: Use when offloading heavy Python, GPU/TPU training, fine-tuning, eval, batch ASR/OCR or media work to Google Colab; do NOT use for local CPU scripts, local CUDA setup, or web API deployment.
metadata:
  author: FreemanX
  tags: [colab, gpu, tpu, training, mcp]
---

# 用 Google Colab 当无头 GPU 算力工作节点（`colab-mcp` + `colab` CLI）

## Purpose

当用户需要把重算力 Python 脚本、PyTorch/JAX 实验、数据分析、批量媒体处理或需要 NVIDIA GPU / TPU 的任务卸载到 Google Colab 运行时，优先使用**无头 GPU 模式**（纯后台、不弹浏览器），仅当用户明确要求在网页中可视化编辑 `.ipynb` 时才改用浏览器模式。

## Prerequisites

- 安装 `uv`（`brew install uv`，或使用 uv 官方安装脚本）。
- 运行 `bash setup-colab.sh` 安装隔离的 `google-colab-cli`（提供 `colab` 命令）与浏览器版 `googlecolab/colab-mcp`，并把 MCP 配置接入宿主 Agent；仅需无头模式可加 `--headless-only`。
- 无头模式首次需在终端执行一次 `colab whoami` 完成 OAuth 授权，Refresh Token 存入系统钥匙串后即可无头免登。不要混淆 `colab auth`（那是给云端 VM 注入 GCP 凭据）。
- 确认宿主已加载 `colab-mcp` 工具（如 `colab_headless_status`）；可用 `bash scripts/doctor.sh` 自检。

## Instructions

### 适用范围与合规红线

- **适用**：
  - 需要云端 GPU（`T4` / `L4` / `G4` / `A100` / `H100`）或 TPU（`V5E1` / `V6E1`）的训练、微调、推理评测与 Benchmark；
  - 大体量数据处理、批量 OCR / 语音转写 / 音视频转码；
  - 持久会话交互调试或一次性脚本离线批处理。
- **禁止（违反 Google Colab 服务条款，会导致封号）**：
  - 不要在 Colab 上搭建常驻对外暴露的 LLM API 反代（如用 ngrok / cloudflared 把 Ollama / vLLM 暴露给外部调用）；
  - 不要编写绕过空闲断开的保活脚本（keep-alive / 模拟点击）。

### 数据隐私与上传确认

**重要**：`colab_gpu_run` 的 `script_path`、`colab_session_exec` 的 `file_path`，以及 `colab_file_op(action="upload")` 都会把本地脚本或数据上传到 Google Colab 服务器（第三方云，离开本机）。上传前先向用户说明并取得确认；不要上传凭据、密钥、Token、个人隐私数据（PII）或未脱敏的敏感数据。优先使用行内 `code` 避免不必要的本地上传；如必须上传，只上传任务所需的最小文件。

### 模式一：无头 GPU 模式（默认首选，纯后台零弹窗）

#### 1. 检查登录与算力余额

先调用 `colab_headless_status`（或终端跑 `colab whoami` / `colab sessions` / `colab usage`）：
- 若 `authenticated` 为 `false`，提示用户在终端执行一次 `colab whoami`，打开打印的 Google 授权链接登录并粘贴授权码回终端（存入系统钥匙串后永久无头免登）。

#### 2. 一次性任务（推荐，跑完自动销毁防算力泄漏）

调用 `colab_gpu_run`（底层 `colab run`）：
- 传 `code`（行内 Python）或 `script_path`（本地 `.py` 绝对路径；上传前按上节取得用户确认），按需指定 `gpu`（如 `"T4"` / `"L4"` / `"A100"`；免费账号优先 `"T4"` 或省略走 CPU）。
- 默认 `keep=false`，执行完毕自动释放云端 VM，并返回 stdout / stderr；需要取回文件产物时改用持久会话配合 `colab_file_op(action="download")`。
- 长任务通过 `timeout_sec` 调整（默认 600 秒，最大 3600 秒）；每个执行步骤都必须在 3600 秒内完成，超过时拆成多个步骤，持久会话可跨步骤保留状态与文件。

#### 3. 多步交互 / 保留显存状态（持久会话）

当需要多次迭代、装包或保留加载好的模型权重时：
1. `colab_session_new(session="gpu1", gpu="T4")`（务必指定明确的 `session` 名）。
2. 如需装依赖或传数据：`colab_file_op(session="gpu1", action="install", packages=["transformers"])` 或 `action="upload"` / `"download"` / `"ls"`（`upload` 前先取得用户确认）。
3. `colab_session_exec(session="gpu1", code=...)` 或 `file_path=...`（同一内核的 import 与变量跨调用持久保留，工作目录为 `/content`）。
4. **任务完成后务必调用 `colab_session_stop(session="gpu1")`**（或 `all=true`）释放云端 VM，避免持续消耗算力单元。

### 模式二：浏览器 Notebook 模式（仅需可视化编辑网页 `.ipynb` 时使用）

1. 调用 `colab_status` 检查浏览器连接；未连接时调用 `colab_connect`（打开浏览器授权页，等待最多 60 秒）。
2. 通过 `colab_list_tools` 获取已解锁工具，用 `colab_call_tool(name=..., arguments=...)` 操作 Cell（如 `add_code_cell`、`run_code_cell`、`get_cells`）。

## Examples

### 一次性无头 GPU 任务（`colab_gpu_run`）

```python
colab_gpu_run(
    code=(
        "import torch\n"
        "print('cuda available:', torch.cuda.is_available())\n"
        "print('device:', torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'cpu')\n"
        "print('torch:', torch.__version__)"
    ),
    gpu="T4",
    timeout_sec=300,
)
```

返回 stdout / stderr 后直接读取结果；默认执行完自动释放 VM。

### 持久会话流程（创建、上传、执行、停止）

```python
colab_session_new(session="gpu1", gpu="T4")
colab_file_op(session="gpu1", action="install", packages=["transformers"])
colab_file_op(
    session="gpu1",
    action="upload",
    local_path="/path/to/data/sample.jsonl",
    remote_path="/content/sample.jsonl",
)
colab_session_exec(
    session="gpu1",
    code=(
        "from transformers import pipeline\n"
        "classifier = pipeline('sentiment-analysis', device=0)\n"
        "print(classifier('Colab GPU works'))"
    ),
)
colab_session_stop(session="gpu1")
```

`action="upload"` 会把本地文件传到 Google Colab 服务器，执行前先向用户确认且不要上传凭据、密钥或 PII。

### 模式选择与触发示例

- 「用 Colab T4 跑一下这段 PyTorch 脚本并返回指标」→ 无头 `colab_gpu_run`。
- 「开一个叫 gpu1 的 T4 会话，装好 transformers，上传 sample.jsonl 跑两轮测试，跑完记得停掉」→ 无头持久会话流程。
- 「在网页里帮我改这个 notebook 的 cell 并看图表」→ 浏览器 Notebook 模式（`colab_connect`）。
- 「本地用 pandas 跑一下这个 CSV」→ 不需要 Colab，直接在本地执行。

## Limitations

- 免费账号通常只能用 `T4` 或 CPU；`L4` / `A100` / `H100` 与 `high_mem` 需要 Colab Pro / Pro+ 或按量付费账号。
- 禁止常驻公网 LLM API 反代与绕过空闲断开的保活脚本（违反 Google Colab 服务条款）。
- 无头模式首次登录需在终端人工完成 OAuth；之后才可无头免登。
- 浏览器模式需要本机打开浏览器授权，仅适合可视化编辑 `.ipynb`。
- 单次运行（含持久会话的每次 `colab_session_exec`）受 `timeout_sec` 限制（默认 600 秒，最大 3600 秒）；超时任务需拆成多个 3600 秒以内的步骤，持久会话只保留步骤间的状态与文件，不绕过单次上限。
- 上传的本地脚本与数据会离开本机，受 Google Colab 的隐私与保留策略约束。
- 不适用于本地 CPU 脚本、本地 CUDA 环境搭建或对外 Web API 部署。

## Troubleshooting

- `colab_session_new` 报 `400`：当前 Google 账号未开通该 GPU 档位（如免费账号申请 A100/H100），改用 `gpu="T4"` 或省略 `gpu` 使用 CPU。
- `401` / `403`：运行 `colab whoami` 检查登录态与 Scope（不要混淆 `colab auth`，那是给云端 VM 注入 GCP 凭据）。
- OOM / 显存不足：改用显存更大的 GPU（`L4` / `A100` / `H100`，视账号权限）或加 `high_mem=true`；同时降低 batch size、序列长度或改用梯度累积，并及时释放不需要的张量。
- 会话过期 / 失联：Colab 会因空闲回收运行时；重新 `colab_session_new` 并重跑初始化步骤。任务结束后务必 `colab_session_stop(session=...)` 或 `all=true` 释放资源。
- 配额 / 算力单元不足：用 `colab_headless_status` 或 `colab usage` 查看余额；释放闲置会话（`colab_session_stop(all=true)`），等待配额重置或升级账号。
- 认证失败或切换账号：终端运行 `colab whoami` 重新登录；切换账号先 `colab logout` 再 `colab whoami`。
