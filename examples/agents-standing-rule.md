# Example Standing Delegation Rule (`AGENTS.md`)

Add a section like this to a repository's `AGENTS.md` if you want the main agent to proactively delegate a well-defined class of low-risk tasks without asking every time:

```markdown
## Standing Delegation Policy

- **Read-only code audits via Codex**: Within this repository only, the main agent may proactively delegate read-only diff/architecture reviews using `~/.agents/skills/delegate-agent/SKILL.md` (`--backend codex --mode read-only`, default model and effort only).
- Upgrading to high-consumption tiers (`xhigh` / `max` / `ultra`), relaxing sandboxes, or making write edits via external workers still requires explicit user confirmation.
- The main agent must independently verify all worker findings and never automatically retry failed paid calls.
```
