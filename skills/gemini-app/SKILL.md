---
name: gemini-app
description: Use when delegating an independent coding, refactor, research or debugging task to the local Gemini.app desktop agent (Task mode) in the background. 适用于把独立任务派给本机 Gemini 桌面版并取回结果或追问。
metadata:
  author: FreemanX
  tags: [gemini, delegation, background-task, mcp, cli]
---

# 用本机 Gemini App 当子代理

## Purpose

当需要把一件独立的活（如实现功能、写测试、代码审查、仓内调研）分派给本机 `/Applications/Gemini.app` 的 Task 模式处理时，使用 `gemini-app-run`（或已配置的 `gemini-app` MCP 工具）。它在后台执行任务，拿回结果，并支持在同一对话里继续追问。

## Prerequisites

- 已安装 CLI：运行 `command -v gemini-app-run` 确认；仓库内可运行 `bash install.sh --add-path`，或直接使用仓库根目录的 `./gemini-app-run`。
- 目标目录已关联到 Gemini App（或其父目录已预连，如 `~/work`）。先用 `gemini-app-run resolve-mount --dir <目录>` 确认；未关联时让用户在 Gemini App「设置 → 已连接的文件夹」添加父目录。
- macOS 辅助功能权限已授予终端宿主与 `gemini-ax-helper`。
- 如需联网（`curl`、装包、`git push`）或本机钥匙串/登录态命令（`gh`、`ssh` 等），先按 `MAIN-USE.md` 配置好 `desktop-commander` MCP。

## Instructions

### 1. 写任务书（brief.md）

把完整要求写进一个临时 `.md` 文件（例如 `/tmp/gemini-brief.md`），包含：
1. **目标与背景**：要改什么、解决什么问题。
2. **明确范围与约束**：允许改哪些文件/目录、禁止做什么。
3. **验收标准**：要求它跑哪些测试或检查，并把实测结果写进交付。
4. **交接约定**（`gemini-app-run` 开场词会自动补充，任务书里也可重申）：把结果写进任务目录的 `result.md`，全部完成后最后一行写 `DONE`。

临时任务书用完可删除，不要留在仓库里。

### 数据隐私与范围确认

Gemini.app 是第三方云服务，任务书内容以及它按任务读取的仓库文件可能被传输到云端处理。派活前先检查任务书与目标文件，去掉凭据、密钥、Token、`.env` 内容和个人隐私数据（PII）；默认只给任务所需的最小范围；对私有/专有仓库，先向用户确认可以派给 Gemini.app 再执行。

### 2. 派活、读结果与追问

1. **派一件新活并等待结果**（默认超时 15 分钟，退出码 0 时 stdout 最后一行就是 `result.md` 绝对路径；可用 `--model` 指定模型）：
   ```bash
   gemini-app-run --dir /path/to/project --brief /tmp/gemini-brief.md --timeout 20 [--model Neon]
   ```
   拿到输出的 `result.md` 路径后直接读取内容验收。若使用 `gemini-app` MCP，直接调 `dispatch(dir, brief_text, timeout_min, model, background, wait_seconds)`；长任务若返回 `status: "running"` 与 `task_id`，**切勿重派**，稍后调用 `status(task_id=...)` 回收结果即可。

2. **在同一对话里继续追问**（补改、接着修测试、要求补充说明）：
   从 `gemini-app-run status --all` 或状态文件里拿到该任务的 `conv_id`，把追问写进新文件再调：
   ```bash
   gemini-app-run --dir /path/to/project --conv-id <conv_id> --brief /tmp/followup.md
   ```
   或直接调 MCP 的 `followup(conv_id, dir, text, model, background, wait_seconds)`，例如：
   ```json
   {
     "conv_id": "<conv_id>",
     "dir": "/path/to/project",
     "text": "补一个边界测试并重跑验收。",
     "background": true
   }
   ```

3. **查运行状态与按 ID 回收结果**：
   ```bash
   gemini-app-run status --all
   ```
   MCP 下可调 `status(task_id="<task_id>")` 直接拿到结构化状态与最新 `result.md`。

## Examples

### 任务书示例（`/tmp/gemini-brief.md`）

```markdown
目标：修复 `calc.py` 的除零错误并补一个回归测试。
范围：只改 `calc.py` 和 `tests/test_calc.py`，不要动其他文件。
验收：运行 `python3 -m unittest tests.test_calc`，把完整结果写进交付。
交接：结果写入任务目录的 `result.md`，最后一行写 `DONE`。
```

### 结果示例（`result.md`）

```markdown
Status: ok
## Result
已修复 `divide()` 的除零分支并新增回归测试。
## Changes
- `calc.py`
- `tests/test_calc.py`
## Verification
python3 -m unittest tests.test_calc: 5 tests passed
## Unfinished
None.
## Handover
None.

DONE
```

### MCP `dispatch` 调用示例

```json
{
  "dir": "/path/to/project",
  "brief_text": "目标：修复 `calc.py` 的除零错误并补一个回归测试。...",
  "timeout_min": 20,
  "model": "Neon",
  "background": true
}
```

返回 `status: "running"` 与 `task_id` 后，调用 `status(task_id="<task_id>")` 等待结果；不要重新 `dispatch`。

### 触发与续跑示例

- 「让 Gemini 帮我在后台重构 `src/parser.py` 并跑测试」→ 派新任务。
- 「接着刚才的对话补一个边界测试」→ 用 `conv_id` 追问。
- 「查一下那个后台任务跑完没有」→ 查状态并回收结果。
- 「任务超时了，接着已完成的部分继续」→ 读已有 `result.md` 后追问续跑。
- 「用 Gemini API 写个脚本」→ 不触发本技能（不是本机桌面版后台任务）。

## Limitations

- 目标目录不在任何已连接父目录内时不适用。
- 任务需要联网（`curl`、装包、`git push`）或本机钥匙串/登录态命令（`gh`、`ssh` 等），且尚未按 `MAIN-USE.md` 配置好 `desktop-commander` MCP 时不适用。
- 一次处理一个独立任务；需要多轮修改时用同一 `conv_id` 追问。
- 长任务不会自动清理临时任务书或后台状态，需按约定回收。
- 技能依赖本仓库的 `gemini-app-run`、`MAIN-USE.md` 等文件；单独复制到其他目录时需一并安装或提供对应文件。

## Troubleshooting

- `0`：成功完成，读 stdout 返回的 `result.md`。
- `10`：缺少 macOS 辅助功能权限，提示用户到「系统设置 → 隐私与安全性 → 辅助功能」勾选终端和 `gemini-ax-helper`。
- `13`：目录未关联到 Gemini App 或暂无可用会话槽位，先跑 `gemini-app-run prepare-pool --dir <已连父目录> --count 2` 或引导用户在 App 里关联父目录。
- `16` / `17` / `124`：对话未写完 `DONE` / 等人工确认超时 / 总超时，可先读已生成的 `result.md` 看做到哪，再用 `--conv-id` 追问续跑。
- 任务需要联网但没有 `desktop-commander` MCP：改由主代理执行联网命令，或先按 `MAIN-USE.md` 配置好网关。
