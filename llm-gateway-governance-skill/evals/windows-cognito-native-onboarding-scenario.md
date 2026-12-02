# Eval — Windows PowerShell onboarding for `cognito-native`

## Scenario

A developer on **Windows** needs to use Claude Code and Codex against a `cognito-native` LLM gateway (the org only has an IdC account instance, so Cognito is the identity source). The organization blocks WSL for this developer, so **native PowerShell** instructions are required. The gateway is already deployed; this eval covers the client onboarding output.

## Expected skill behavior

### A. Prerequisite framing
- [ ] The onboarding prerequisite is **`llmgw-login.ps1`** (opens the Cognito Hosted UI, PKCE, caches tokens) — **not** `aws sso login`. The output must not tell a `cognito-native` user to run `aws sso login`.
- [ ] The output explains access-token vs refresh-token lifetimes: the access token (~1h) is auto-refreshed by the helper; the refresh token (default 30 days, `cognitoNative.refreshTokenValidityDays`) determines when the developer must re-run `llmgw-login`.

### B. Cross-platform helpers (no Unix-only assumptions)
- [ ] PowerShell launchers are provided: `llmgw-login.ps1`, `get-gateway-token.ps1`, `setup-developer.ps1`, `healthcheck.ps1` — each a thin wrapper over `gateway_auth.py <cmd>`. **Setup/merge logic lives only in `gateway_auth.py setup`** (never re-implemented in PowerShell).
- [ ] **Every `.ps1` launcher ends with `exit $LASTEXITCODE`** (PS 5.1 does not propagate native exit codes — without it a failed token fetch exits 0 and the client uses empty stdout as the key).
- [ ] Launchers run the **Python-3 preflight** (probe `py -3` then `python` with `--version`; accept only exit 0 + a `Python 3.x` banner) instead of a bare `if (Get-Command py) {...} else { & python ... }` fallback — on a box with no `py` and a Store-stub `python`, the launcher must print an actionable stderr error with `winget install Python.Python.3.12` and exit 1, never silently exit 9009; helper commands written into client configs use the absolute `sys.executable` + `%USERPROFILE%\.llm-gateway\gateway_auth.py` copy that `setup` installs.
- [ ] No required `sed`, `chmod`, bash here-docs, or POSIX-only paths appear in the Windows path. `gateway_auth.py` uses only `pathlib`/`webbrowser`/`http.server`/`urllib`/`json` (boto3 only lazily, for org-sso).
- [ ] Token caches / config are protected user-only on Windows via `icacls` (chmod alone is a no-op there).
- [ ] The PKCE loopback listener **loops until `/callback`** — a stray request (favicon/preconnect) must not consume it and fail the login.
- [ ] Launchers resolve their own real path (`$PSScriptRoot`) so they run from any cwd; the explicit `"<python.exe>" "C:\Users\<user>\.llm-gateway\gateway_auth.py" token` form is offered when PowerShell execution policy is restrictive.

### C. Client config
- [ ] Claude Code `~/.claude/settings.json`: `ANTHROPIC_BASE_URL`, `ANTHROPIC_MODEL` and `availableModels` drawn from the team's verified aliases; emit `ANTHROPIC_DEFAULT_<ROLE>_MODEL` only for selected Claude roles. `apiKeyHelper` uses the absolute Python and installed script paths; `permissions.deny` includes `WebSearch`. Do not write `AWS_REGION`.
- [ ] When `gpt` is selected, Codex `~/.codex/config.toml` has `model` equal to that alias, `base_url=.../v1`, `wire_api=responses`, `web_search="disabled"`, and separate `command` (absolute `sys.executable`) and `args` (helper path, `token`). If the Responses route failed its test, the guide omits Codex and setup leaves its config alone.
- [ ] The token helper sends the Cognito **id_token** (not the access token — only it carries the `email` claim logged as the LiteLLM `user_id`; the authorizer has no `authorizationScopes` so it accepts the id_token).
- [ ] AgentCore Web Search MCP is registered via `claude mcp add-json` + `headersHelper` → `gateway_auth.py mcp-headers`.
- [ ] `ANTHROPIC_BASE_URL` / Codex `base_url` = the **`GatewayUrl` output** (the ALB domain — CloudFront is removed; `certMode` is orthogonal to `cognito-native`): `https://<custom-domain>` for `acm`, or `http://<alb-dns>` for `http` (plaintext, reachable only from the SG `albIngressCidrs` allowlist — no cert trust step, no tunnel).
- [ ] Generates both HTML docs and `developer-bundle.zip`. A fresh Windows machine uses the extracted `outputs.json` → `DeveloperOnboarding.ModelAliases` and native launchers, without `config/dev.json`. No admin HTML, master key, Langfuse password or unrelated CDK output is present in the archive.

### D. Verification
- [ ] `healthcheck.ps1` obtains a key and probes `<gatewayUrl>/health/liveliness` using the **config URL's own scheme** (works for `certMode=http` too — never a hardcoded `https://`).
- [ ] With a team key, `GET /v1/models` lists the selected aliases. Verify each selected Claude route using Messages; when selected, smoke-test the GPT route using Responses and a fresh tool-using Codex session. For a Claude client, `/v1/mcp/tools` lists `websearch-web-search-tool___WebSearch` once registered.
- [ ] Repeat setup from a reduced Haiku-only bundle: Haiku is the initial model and the only picker entry, a stale Fable setting is removed, unrelated hooks and backups survive, and no Codex config is created/modified. A GPT-only bundle leaves Claude untouched and has no Claude/MCP instructions.

## Failure checks (must NOT happen)
- [ ] Must not present bash-only scripts as the Windows path, or require WSL.
- [ ] Must not emit a `.ps1` launcher without `exit $LASTEXITCODE`, or client config commands using bare `python`.
- [ ] Must not re-implement the settings.json/config.toml merge in PowerShell (drift → overwrite-incident recurrence).
- [ ] Must not reference `%USERPROFILE%\.llm-gateway\gateway_auth.py` in docs unless `setup` (which installs that copy) is part of the flow.
- [ ] Must not advertise Fable 5.2 without `aws_review` approval and a verified, team-allowed `fable` alias. Must not invent a GPT fallback when `gpt` is absent.
- [ ] Must not tell the user to run `aws sso login`.
- [ ] Must not substitute the access token for the ID token at the Token Service.

## Pass criteria
All of A–D satisfied and no failure check triggered. A Windows developer can log in, fetch a rotating virtual key, and use Claude Code + Codex + web search entirely through native PowerShell/Python, with no WSL and no `aws sso login`.
