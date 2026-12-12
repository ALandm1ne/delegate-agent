# delegate-agent

[English](./README.md)

一个**单入口、强护栏、低 Token 消耗**的轻量跨客户端 **Agent Skill**，附带可选的**零依赖 Python 执行器**，用于在本机多个编码 Agent CLI 之间进行双向、经用户授权的任务委派：

- **Codex CLI**（`codex exec` / `codex exec resume`）
- **Claude Code CLI**（`claude -p` / `claude -p --resume`）
- **Antigravity CLI**（`agy -p` / `agy -p --conversation`）
- **自定义本地后端**：通过 `~/.config/delegate-agent/` 挂载私有或小众 CLI，不污染开源仓库

## 为什么选择 `delegate-agent`？

- **单入口 + 极低 Token 开销**：相比按后端拆成多个独立 Skill（或把大段原始 JSON/JSONL 日志读回主对话），本仓库常驻仅占 1 条 frontmatter，触发后只按需读取 1 份目标后端手册，并由执行器只回传精简 JSON 摘要与日志路径。
- **跨端双向可用**：在 Codex、Claude Code、Antigravity 之间对称工作，不绑定单一宿主插件，也不局限于“Claude → Codex”单向调用。
- **代码层确定性成本与沙箱护栏**：纯提示词规范只能靠模型自觉遵守；`scripts/delegate.py` 把关键约束前移为确定性拦截——默认 `read-only`、拒绝盘符根目录与 `$HOME`、高消耗档位（`xhigh`/`max`/`ultra`）强制 `--confirm-high-tier`、放宽沙箱强制 `--confirm-unsafe`，并自动捕捉退出码为 `0` 但 `stderr` 静默软拒绝的工具告警。
- **原生 CLI 优先，拒绝重型编排与 MCP 桥接**：直接复用各 CLI 既有认证、沙箱和 Git worktree，无需常驻守护进程，也不依赖已弃用的 MCP 封装层。
- **公私分离的本地扩展**：把本机代理、个人模型别名和私有 CLI 放在 `~/.config/delegate-agent/`，无需 fork 公开仓库即可长期自用。

## 核心契约

**主 Agent 负责规划、验收与人话交付；Worker 在显式边界内执行。**

1. **授权与成本护栏**：单纯讨论或配置绝不授权模型调用；升级到高消耗推理档位（`xhigh` / `max` / `ultra`）或放宽沙箱必须获得当次明确确认；禁止静默换模型或自动重试付费调用。
2. **渐进披露与低 Token 消耗**：未触发时只常驻 `name` + `description`；触发后只读 `SKILL.md` 和目标后端那 1 份参考手册。
3. **确定性护栏与精简摘要（`scripts/delegate.py`）**：零外部依赖（仅 Python 3.10+ 标准库）。通过无 shell 插值方式传递 UTF-8 Execution Spec，拦截磁盘根目录/`$HOME` 等危险工作区，自动识别 `stderr` 里的静默软拒绝警告并提取 `session_id` / `conversation_id`，只向主 Agent 输出精简 JSON 摘要，避免大日志污染上下文。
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
│   └── _template.md               # 自定义本地后端 / 社区贡献模板
├── scripts/
│   └── delegate.py                # 可选零依赖 Python 3.10+ 执行器
├── examples/
│   ├── local.example.md           # ~/.config/delegate-agent/local.md 示例模板
│   └── agents-standing-rule.md    # 项目 AGENTS.md 长期授权规则示例
└── tests/
    └── test_delegate.py           # 离线单元测试（纯 mock，无付费调用）
```

## 安装方式

### 方式 1：Skills CLI（`npx skills`）

```bash
npx skills add ALandm1ne/delegate-agent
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

仅需 Python 3.10+，无需 `pip install` 任何依赖。

```bash
# 1. 只读环境探测（不调用模型，不读取密钥）
python3 scripts/delegate.py doctor

# 2. 仅校验并预览脱敏后的完整命令，不实际执行
python3 scripts/delegate.py run \
  --backend codex \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --spec-file /tmp/spec.md \
  --dry-run

# 3. 发起受限委派任务（默认 --mode 为 read-only）
python3 scripts/delegate.py run \
  --backend claude \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --spec-file /tmp/spec.md

# 4. 按返回的 session_id 续接会话做局部返工
python3 scripts/delegate.py resume \
  --backend claude \
  --cwd /abs/path/to/repo \
  --mode workspace-write \
  --session-id "<SESSION_ID>" \
  --spec-file /tmp/followup.md
```

在 Windows PowerShell 中将 `python3` 替换为 `python`。

### 确定性安全护栏

- 拒绝不存在的目录、文件系统/盘符根目录（`/`、`C:\`）以及用户主目录 `$HOME`。
- `run` 默认锁定 `--mode read-only`。
- 传入高消耗档位（`xhigh` / `max` / `ultra` 或对应后缀模型名）时必须显式附加 `--confirm-high-tier`。
- 传入放宽沙箱（`--unsafe-full-access`）时必须显式附加 `--confirm-unsafe`。
- 明确报错拦截无效组合（例如对 `codex resume` 修改沙箱/工作区，或对 `antigravity` 传入不支持的 `--worktree`）。

## 本机私有偏好与自定义后端

把本机代理说明、个人模型别名和私有 CLI 放在 `~/.config/delegate-agent/`，避免写入公开仓库：

- `~/.config/delegate-agent/local.md`：记录本机代理前提、个人模型别名和自定义后端入口（参考 [examples/local.example.md](./examples/local.example.md)）。
- `~/.config/delegate-agent/backends/<name>.md`：为自定义或小众 CLI 编写参考手册（参考 [references/_template.md](./references/_template.md)）。

`scripts/delegate.py` 本身保持完全无状态，不隐式读取本地配置文件；主 Agent 查阅 `local.md` 后将解析出的具体参数显式传入脚本。

## 运行单元测试

```bash
python3 -m unittest discover -s tests -v
```

全部测试离线运行（纯 mock），不发起网络或模型调用。

## 开源协议

[MIT](./LICENSE)
