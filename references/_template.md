# <Backend Name> Backend (`<cli-command>`)

Use this template to document a custom local backend under `~/.config/delegate-agent/backends/<name>.md` or when contributing a new built-in backend to `references/`.

## 1. Environment & Auth Prerequisite

- How the CLI is discovered (`PATH` or platform fallback path) and where non-secret user config lives.
- Explicit rule: never read/print auth credentials or mutate global config/PATH implicitly.
- How auth/network failures look and when to stop and report to the user.

## 2. Permission & Workspace Controls

- How the working directory is bound (flag or `cwd`).
- **Read-only review mode**: exact flags.
- **Scoped write mode**: exact flags (plus optional `--add-dir` / Git worktree flags).
- **Restricted flags**: dangerous flags that require explicit per-run user authorization.
- **Headless approval behavior**: does the CLI fail closed, hang, or soft-deny tools when approval is needed?

## 3. Model & Reasoning Effort Tiers

- **Default**: which flags to omit so configured defaults are inherited.
- **Explicit override**: flags for `--model` and reasoning effort (if supported).
- **Confirmation gate**: which high-cost tiers require explicit user confirmation.

## 4. Safe Launch & Stateful Continuation

- How to pass multi-line UTF-8 specs without shell interpolation (stdin or direct argv).
- Exact command for initial run (both POSIX and PowerShell, or via a helper script).
- Exact command for stateful multi-turn rework using an explicit session/conversation ID.

## 5. Verification & Failures

- Exact signals to verify before trusting output (exit code, JSON status/error field, `stderr` warnings, `git diff`, tests).
- Known failure categories and quirks.
