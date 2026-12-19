# Local Overrides Example (`~/.config/delegate-agent/local.md`)

Copy this file to `~/.config/delegate-agent/local.md` to declare machine-specific proxies, personal model aliases, or custom local backends without modifying the open-source `delegate-agent` skill.

> **Security**: Never store API keys, tokens, or secrets in this file.

## 1. Local Proxies & Gateways

- If `~/.codex/config.toml` points to a local router or proxy, verify that it is running before diagnosing upstream errors.

## 2. Personal Model Aliases

When the user mentions a shorthand alias in chat, resolve it in the main agent and pass the concrete `--model` and `--effort` flags explicitly:

| Alias | Backend | Concrete Flags | Requires Confirmation |
|:---|:---|:---|:---|
| `<your-codex-alias>` | `codex` | `--model <your-model> --effort xhigh --confirm-high-tier` | Yes (`xhigh`) |
| `<your-claude-alias>` | `claude` | `--model <your-model> --effort high` | Confirm if switching to a higher-cost tier |

## 3. Custom Local Backends

Place additional backend reference files under `~/.config/delegate-agent/backends/<name>.md` (following `references/_template.md`):

| Backend | Reference | Typical Fit |
|:---|:---|:---|
| `my-internal-cli` | `~/.config/delegate-agent/backends/my-internal-cli.md` | Internal company coding agent or custom CLI |
