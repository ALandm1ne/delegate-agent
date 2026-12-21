# delegate-agent

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](./LICENSE)

[English](./README.md)

一个**单入口、强护栏、低 Token 消耗**的轻量跨客户端 **Agent Skill**，附带可选的**零依赖 Python 执行器**，用于在本机多个编码 Agent CLI 之间进行双向、经用户授权的任务委派：

- **Codex CLI**（`run`、`resume`、`fork`、`review`）
- **Claude Code CLI**（`run`、`resume`、`fork`）
- **Antigravity CLI**（`agy -p` / `agy -p --conversation`）
- **DeepSeek Harness**（`dsh --profile sdk` 双向 stdio JSON-RPC 2.0，支持程序化审批白名单/钩子与实时运行台账/heartbeat）
- **自定义本地后端**：通过 `~/.config/delegate-agent/` 挂载私有或小众 CLI，不污染开源仓库

## 为什么选择 `delegate-agent`？

- **单入口 + 极低 Token 开销**：相比按后端拆成多个独立 Skill（或把大段原始 JSON/JSONL 日志读回主对话），本仓库常驻仅占 1 条 frontmatter，触发后只按需读取 1 份目标后端手册，并由执行器只回传精简 JSON 摘要与日志路径。
- **跨端双向可用**：在 Codex、Claude Code、Antigravity、DeepSeek Harness（`dsh`）之间对称工作，不绑定单一宿主插件，也不局限于“Claude → Codex”单向调用。
- **代码层确定性护栏与 Fail-Closed 解析**：纯提示词规范只能靠模型自觉遵守；`scripts/delegate.py` 把关键约束前移为确定性拦截——强制 `--cwd` 为显式绝对路径（拒绝相对路径、盘符根目录与 `$HOME`）、仅从受信任绝对 `PATH` 解析可执行文件（杜绝 Windows 当前目录劫持）、默认 `read-only`、显式高消耗档位（`xhigh`/`max`/`ultra`）强制 `--confirm-high-tier`、放宽沙箱强制 `--confirm-unsafe`、按次隔离产物目录、结构化输出解析失败时 fail-closed，并捕捉 `stderr` 里的启发式软拒绝告警。
- **原生 CLI 优先，拒绝重型编排与 MCP 桥接**：直接复用各 CLI 既有认证、沙箱和 Git worktree，无需常驻守护进程，也不依赖已弃用的 MCP 封装层。
- **公私分离的本地扩展**：把本机代理、个人模型别名和私有 CLI 放在 `~/.config/delegate-agent/`，无需 fork 公开仓库即可长期自用。

## 核心契约

**主 Agent 负责规划、验收与人话交付；Worker 在显式边界内执行。**

1. **授权、成本护栏、透明汇报与权限上限**：单纯讨论或配置绝不授权模型调用；升级到高消耗推理档位（`xhigh` / `max` / `ultra`）必须获得用户明确确认（`--confirm-high-tier`）；执行权限级别（`read-only`、`workspace-write` 或完全权限 `--unsafe-full-access --confirm-unsafe`）由主 Agent 按任务决定或询问用户，**主 Agent 自行决定时默认不超过主 Agent 自身的当前权限级别**。禁止静默换模型或自动重试付费调用；派发与交付时须向用户明确汇报每个任务使用的后端、具体模型、推理档位及具体做什么。
2. **渐进披露与低 Token 消耗**：未触发时只常驻 `name` + `description`；触发后只读 `SKILL.md` 和目标后端那 1 份参考手册。
3. **确定性护栏与精简摘要（`scripts/delegate.py`）**：零外部依赖（仅 Python 3.10+ 标准库）。通过 stdin 或直接 `argv` 传递 UTF-8 Execution Spec（避免正文进入 shell 插值），拦截相对路径/根目录/`$HOME`，仅从受信任 `PATH` 解析 CLI，超时自动清理整棵进程树，对损坏的结构化输出 fail-closed，提取 `session_id` / `conversation_id` 并按次隔离日志目录，只向主 Agent 输出精简 JSON 摘要。
4. **有状态多轮返工**：主 Agent 独立核验 `git diff` 与测试后，如发现授权范围内的小缺陷，按显式 `session_id` 续接原会话返工，而非推倒重来。

## 目录结构

采用**根目录即 Skill** 布局，直接兼容 `npx skills add`、`git clone` 与符号链接 / 目录联接：

```text
delegate-agent/
├── SKILL.md                       # 核心编排规范（触发时加载）
├── references/
│   ├── codex.md                   # Codex CLI 参考手册（含包装器 + POSIX/PowerShell）
│   ├── claude.md                  # Claude Code CLI 参考手册（含包装器 + POSIX/PowerShell）
│   ├── antigravity.md             # Antigravity CLI 参考手册（含包装器 + 原生 Python/stream-json）
│   ├── dsh.md                     # DeepSeek Harness 参考手册（SDK JSON-RPC 执行器 + headless 回退）
│   └── _template.md               # 自定义本地后端 / 社区贡献模板
├── scripts/
│   ├── delegate.py                # 可选零依赖 Python 3.10+ 执行器
│   ├── stream_monitor.py          # 实时状态、NDJSON 日志与最近运行记录
│   └── dsh_sdk.py                 # 零依赖 DSH stdio JSON-RPC 客户端、审批策略/钩子与台账模块
├── examples/
│   ├── local.example.md           # ~/.config/delegate-agent/local.md 示例模板
│   └── agents-standing-rule.md    # 项目 AGENTS.md 长期授权规则示例
└── tests/
    └── test_delegate.py           # 离线单元测试（mock 与本地子进程，无付费调用）
```

## 安装方式

### 方式 1：Skills CLI（`npx skills`）

```bash
# 默认安装到当前项目；加 -g 可跨项目全局安装
npx skills add ALandm1ne/delegate-agent -g
```

### 方式 2：直接 `git clone` 或软链接

克隆到你的个人技能目录（或单独克隆后链接到各客户端）：

```bash
git clone https://github.com/ALandm1ne/delegate-agent.git ~/.agents/skills/delegate-agent
```

常见客户端技能目录：
- 跨端共享：`~/.agents/skills/delegate-agent`
- Codex：`~/.codex/skills/delegate-agent`
- Claude Code：`~/.claude/skills/delegate-agent`
- Antigravity：`~/.gemini/config/skills/delegate-agent`

## 执行器快速上手（`scripts/delegate.py`）

仅需 Python 3.10+，无需 `pip install` 任何依赖。调用时请始终指向**已安装 Skill 目录**中的 `scripts/delegate.py`（如 `~/.agents/skills/delegate-agent/scripts/delegate.py`），而通过 `--cwd` 指向**目标项目目录**。

### macOS / Linux（POSIX）

```bash
DELEGATE_PY="$HOME/.agents/skills/delegate-agent/scripts/delegate.py"

# 1. 只读环境探测（不调用模型，不读取密钥）
python3 "$DELEGATE_PY" doctor

# 2. 仅校验并预览脱敏后的完整命令（不创建任何目录或文件，不实际执行）
python3 "$DELEGATE_PY" run \
  --backend codex \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --spec-file /tmp/spec.md \
  --dry-run

# 3. 发起受限委派任务（默认 --mode 为 read-only）
python3 "$DELEGATE_PY" run \
  --backend claude \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --spec-file /tmp/spec.md

# 4. 使用摘要中 artifacts.receipt 给出的路径续接会话
python3 "$DELEGATE_PY" resume --receipt /abs/receipt.json --spec-text "验证修复是否生效。"
```

### Windows（PowerShell）

```powershell
$DelegatePy = "$env:USERPROFILE\.agents\skills\delegate-agent\scripts\delegate.py"

python -B $DelegatePy doctor

python -B $DelegatePy run `
  --backend codex `
  --cwd "D:\path\to\repo" `
  --mode read-only `
  --spec-file "$env:TEMP\spec.md" `
  --dry-run
```

> **提示**：PowerShell 使用反引号 `` ` ``（而非 `\`）进行多行续行。通过 `--spec-file` 传入 UTF-8 文件可避免 Windows PowerShell 5.1 与 PowerShell 7 之间的管道编码差异。

### 查看进度与恢复会话

```bash
python3 "$DELEGATE_PY" run --backend codex --cwd /abs/project --spec-text "检查测试覆盖情况。" --stream-progress
python3 "$DELEGATE_PY" status --running-only --cwd /abs/project
python3 "$DELEGATE_PY" status --run-id RUN_ID
python3 "$DELEGATE_PY" fork --receipt /abs/receipt.json --spec-file /tmp/alternative.md
python3 "$DELEGATE_PY" review --cwd /abs/project --uncommitted
```

任务说明可用 `--spec-text`、`--spec-file FILE` 或 `--spec-file -`（标准输入），三选一。多行文本和敏感内容建议使用 UTF-8 文件。每个任务默认超时 1,800 秒，最长可设为 365 天，`--timeout 0` 表示不限时。使用 `--stream-progress` 时，Codex 和 Claude 会在状态变化时写入 stderr，安静期间每 30 秒报告一次。stdout 仅输出 JSON。

- `status` 默认列出最近 10 条记录。可用 `--limit N` 调整条数，或通过 `--run-dir DIR`、`--status-file FILE`、`--run-id ID` 查看单次详情。执行器在 `DELEGATE_AGENT_STATE_DIR` 或系统临时目录下的 `delegate-agent-runs.json` 保留最近 30 条记录。登记失败不影响任务执行。共享机器上建议使用私有目录，妥善保管可能包含命令和输出的日志与快照。
- 超时、取消或上游报错后，先核对 `activity_summary` 和实际工作区。恢复出的最后一条消息可能不完整。`resumable` 表示捕获了非临时会话 ID，能否继续还取决于后端是否保留会话。
- 四个后端均支持 `resume`。Codex 和 Claude 还可通过 `fork` 创建分支会话。`--receipt` 自动补全后端、工作目录和会话 ID，显式传参必须匹配。没有回执时三项均须指定。高消耗档位与继承的完全权限需重新确认。Codex 和 Claude 的 `--ephemeral` 会保留本地运行记录，会话无法续接。
- [Codex](references/codex.md) 默认使用 `-c approval_policy="never"`。仅限新建 `workspace-write` 任务使用 `--codex-approve-for-me`。原生 `review` 显式设置只读沙箱，除非已授权完全访问。请选择一个目标（`--uncommitted`、`--base` 或可带 `--title` 的 `--commit`）或自定义说明。若两者都需要，请用 `run --mode read-only`。`run`、`resume`、`fork` 可重复传 `-i FILE` 附图。
- [Claude](references/claude.md) 使用 JSONL 流式输出，支持 `--output-schema`、`--max-budget-usd`、`--fallback-model` 和 `--claude-restricted`。[DSH](references/dsh.md) 保留 SDK 审批台账。[Antigravity](references/antigravity.md) 在结束时返回 JSON 结果。

### 并行执行独立任务

将 JSON 数组或以下对象保存为 `jobs.json`，并替换示例中的绝对路径。

```json
{
  "max_concurrency": 2,
  "jobs": [
    {"id": "diff", "action": "review", "cwd": "/abs/project", "base": "main"},
    {"id": "tests", "backend": "claude", "cwd": "/abs/project", "spec_text": "找出缺少测试的分支。"}
  ]
}
```

```bash
python3 "$DELEGATE_PY" batch --manifest jobs.json --dry-run
python3 "$DELEGATE_PY" batch --manifest jobs.json --fail-fast --stream-progress
```

- `--manifest -` 从标准输入读取清单。`--max-concurrency N` 覆盖清单设置，默认并发数为 3。字段使用命令行选项对应的 snake_case 名称，重复参数用数组，开关用布尔值，`"worktree": true` 表示不指定名称。默认动作是 `run`，未命名的任务依次使用 `job-1`、`job-2` 等 ID。
- 全部任务通过预检后才启动。未知字段、写入目录相同或互为上下级、同一仓库工作目录内的同名工作树都会拦截整批任务。独立工作树仍可能共用 `--add-dir`。完全权限的审查任务和可写的续接任务都参与冲突检查。确认能安全并发写入后才使用 `--allow-shared-write-cwd`。
- 清单中的确认字段无法授权。完全权限须在命令行加 `batch --confirm-unsafe`，高消耗档位须加 `batch --confirm-high-tier`。继承的权限、备用模型和 DSH 自动发现的模型也要检查。核实 `binary`、`approval_hook` 和 `dsh_patch` 后才可用 `--allow-manifest-overrides` 放行。
- `--fail-fast` 在失败后跳过排队任务，已启动任务继续执行。Ctrl+C 取消运行中的任务并返回 130。全部成功返回 0，任务失败返回 1，预检拦截返回 2。
- `batch-status.json` 记录整体进度，`jobs` 按清单顺序排列。每个子目录使用 `status.json`、`receipt.json` 和 `final.md`。单独运行时使用 `<backend>-status.json`、`<backend>-receipt.json` 和 `<backend>-final.md`。
- 子进程接收 `DELEGATE_AGENT_DEPTH`、`DELEGATE_AGENT_CALLER_RUN_ID` 和 `DELEGATE_AGENT_BACKEND`。默认只允许一层委派。明确授权多跳后才调整 `DELEGATE_AGENT_MAX_DEPTH` 或使用 `--allow-nested`。同批任务属于同一层。

### 精简 JSON 摘要输出

每个任务会将完整原始日志流式写入按次隔离的 scratch 子目录，并仅向 `stdout` 打印一份结构稳定的精简 JSON 摘要：

```json
{
  "ok": true,
  "run_id": "a1b2c3d4e5f6",
  "backend": "antigravity",
  "action": "run",
  "status": "completed_with_warnings",
  "failure_category": null,
  "exit_code": 0,
  "process_tree_terminated": null,
  "session_id": "conv-1234",
  "resumable": true,
  "activity_summary": {"event_count": 1, "command_count": 0, "files_changed": [], "files_changed_count": 0},
  "cwd": "/abs/path/to/repo",
  "resolved_binary": "/usr/local/bin/agy",
  "model": null,
  "effort": null,
  "mode": "workspace-write",
  "requested_mode": "workspace-write",
  "backend_permission_mode": "accept-edits",
  "unsafe_full_access": false,
  "sandbox_enforcement": "best_effort_sandbox",
  "receipt_verified": false,
  "duration_sec": 18.42,
  "soft_denied_warnings": [
    "WARN: Tool shell_exec was soft-denied because approval required in headless mode."
  ],
  "error": null,
  "usage": null,
  "final_message_preview": "...",
  "final_message_truncated": false,
  "artifacts": {
    "scratch_dir": "/tmp/delegate-antigravity-a1b2c3d4e5f6-...",
    "final_message": "/tmp/delegate-antigravity-.../antigravity-final.md",
    "raw_stdout": "/tmp/delegate-antigravity-.../antigravity-stdout.json",
    "raw_stderr": "/tmp/delegate-antigravity-.../antigravity-stderr.log",
    "status_file": "/tmp/delegate-antigravity-.../antigravity-status.json",
    "receipt": "/tmp/delegate-antigravity-.../antigravity-receipt.json"
  }
}
```

### 确定性护栏与已知边界

- **工作区与可执行文件安全**：`--cwd` 与 `--add-dir` 必须为存在的显式绝对路径，拒绝相对路径（`.`、`..`）、文件系统/盘符/UNC 根目录及 `$HOME`。仅从受信任的绝对 `PATH` 目录解析可执行文件（避免 Windows Python 3.10/3.11 隐式搜索当前目录），优先选择原生 `.exe`；Windows 下未开启桌面端 PATH 时，对 `dsh` 自动回退探测官方桌面端安装路径。
- **显式档位与权限门禁**：`run` 默认 `--mode read-only`；显式高消耗档位（`xhigh` / `max` / `ultra` 及对应后缀）强制 `--confirm-high-tier`；`--unsafe-full-access` 强制 `--confirm-unsafe`；`dry-run` 与实际摘要共用同一份权限计划（包含 `requested_mode`、`backend_permission_mode`、`unsafe_full_access`、`sandbox_enforcement`）。
- **DSH 自主放手执行与程序化审批台账**：`--backend dsh` 基于 `dsh --profile sdk` 同时支持受限模式下的程序化审批（`read-only` / `workspace-write` 默认 fail-closed 拒绝，可选 `--dsh-approve-tools` 白名单或 `--approval-hook` 外部钩子）与完全权限放手执行（`--unsafe-full-access --confirm-unsafe` 直通 `danger-full-access`，配合 `--timeout 0` 不限时静默等待与可选 `--dsh-goal` 原生多轮目标自检闭环）；所有运行均在 `scratch_dir` 实时写入 `dsh-events.jsonl` 审计台账与 `dsh-status.json` heartbeat，同时保持 `stdout` 仅输出精简 JSON 摘要。
- **后端能力矩阵与续接校验**：按后端校验 `--effort` 枚举（`ultra` 仅 Codex 支持，`off` 仅 DSH 支持）；拒绝 `-` 开头的 `--session-id`（`codex resume` 强制严格 UUID，防止 `--last` 注入）；拒绝在 `run` 上误传 `--fork-session` 或对 Codex 传入带名称的 `--worktree`。
- **Fail-Closed 解析与产物隔离**：`--dry-run` 与 `cli_not_found` 不创建任何目录或文件；真实运行按 `run_id` 创建独立子目录，防止复读旧产物；JSON 输出损坏或缺失关键字段时 fail-closed 返回 `invalid_backend_output`。
- **已知限制**：
  - 各 CLI 的隔离强度不同：Codex 提供操作系统级沙箱（`os_sandbox`），DeepSeek Harness 结合工作区沙箱与审批门禁（`workspace_sandbox`），Antigravity `--sandbox` 取决于宿主支持（`best_effort_sandbox`），Claude Code 依靠权限模式（`permission_mode_only`）与 `--tools` / `--disallowed-tools` 限制工具面。
  - Codex 续接或创建分支时，`receipt_verified` 只表示本地回执匹配。`-C` 和 `-s` 指定启动目录和受限沙箱。可显式指定 `--mode` 或沿用回执中的受限模式，默认只读。
  - Windows 自动发现 Claude 的 npm 启动脚本时优先使用旁边安装的原生可执行文件。显式指定的 `--binary` 保持原样。批处理脚本仍会拦截参数中的 shell 元字符。Antigravity 必须使用原生可执行文件，任务说明最多 24,000 字符。
  - `soft_denied_warnings` 属于 `stderr` 启发式提取，不能替代主 Agent 的独立 `git diff` 与测试验收。

## 本机私有偏好与自定义后端

把本机代理说明、个人模型别名和私有 CLI 放在 `~/.config/delegate-agent/`，避免写入公开仓库：

- `~/.config/delegate-agent/local.md`：记录本机代理前提、个人模型别名和自定义后端入口（参考 [examples/local.example.md](./examples/local.example.md)）。
- `~/.config/delegate-agent/backends/<name>.md`：为自定义或小众 CLI 编写参考手册（参考 [references/_template.md](./references/_template.md)）。

**信任边界**：自定义后端属于面向主 Agent 的**文档级扩展**，而非执行器插件（`scripts/delegate.py` 直接执行内置的 `codex`、`claude`、`antigravity`、`dsh` 四个后端）。执行器不读取 `local.md`；本地别名不能绕过用户授权确认门禁。

## 兼容性与已验证版本

- **执行器**：Python 3.10+（纯标准库，CI 覆盖 Ubuntu 与 Windows）。
- **Codex CLI**：按 `0.177.4` 的原生 fork 与 review 参数设计，具体支持情况请查看已安装版本的帮助。
- **Claude Code CLI**：`--permission-prompts none` 要求 `v2.1.259+`（已核对 `2.1.332`）。
- **Antigravity CLI**：已核对 `1.5.x`（`agy -p --output-format json --sandbox`）。
- **DeepSeek Harness CLI（`dsh`）**：已核对 `0.2.2-rc.5`（`dsh --profile sdk` 双向 JSON-RPC 2.0 stdio）。

## 运行单元测试

```bash
python3 -B -m unittest discover -s tests -v
```

全部测试离线运行（mock 与本地子进程），不发起网络或模型调用。

## 许可协议

[MITNC-1.0](./LICENSE) (`LicenseRef-MITNC-1.0`)
