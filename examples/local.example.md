# Local Overrides Example (`~/.config/delegate-agent/local.md`)

Copy this file to `~/.config/delegate-agent/local.md` to declare machine-specific proxies, personal model aliases, or custom local backends without modifying the open-source `delegate-agent` skill.

> **Security**: Never store API keys, tokens, or secrets in this file.

## 1. Local Proxies & Gateways

- **Codex**: If `~/.codex/config.toml` points to a local router/proxy (e.g. `http://127.0.0.1:8080/v1`), verify that the local service is running before diagnosing upstream errors.

## 2. Personal Model Aliases

When the user mentions a shorthand alias in chat, resolve it in the main agent and pass the concrete `--model` and `--effort` flags explicitly:

| Alias | Backend | Concrete Flags | Requires Confirmation |
|:---|:---|:---|:---|
| `codex-deep` | `codex` | `--model <your-model> --effort xhigh --confirm-high-tier` | Yes (`xhigh`) |
| `claude-opus` | `claude` | `--model opus --effort high` | Confirm if switching to higher-cost tier |

## 3. Custom Local Backends

Place additional backend reference files under `~/.config/delegate-agent/backends/<name>.md` (following `references/_template.md`):

| Backend | Reference | Typical Fit |
|:---|:---|:---|
| `my-internal-cli` | `~/.config/delegate-agent/backends/my-internal-cli.md` | Internal company coding agent or custom CLI |
