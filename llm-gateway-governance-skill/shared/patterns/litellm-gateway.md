# Pattern: LiteLLM Governance Gateway (config / image / MCP)

> **Release baseline (2026-11-22):** LiteLLM `v1.110.2` on ARM64. Use the pinned model catalog in the Dockerfile below for GPT-6.2 and Fable 5.2. At Design time, check the [release and model selection procedure](../reference/aws-services.md#select-the-release-and-models) before generating an image.
>
> Claude uses the ECS Task Role (SigV4) on `bedrock-runtime`. GPT uses a short-term Bearer on `bedrock-mantle` in us-east-1. Write that key to `BEDROCK_MANTLE_API_KEY` only: setting `AWS_BEARER_TOKEN_BEDROCK` would switch Claude's SDK clients to Bearer auth too.

This pattern teaches how to configure the **LiteLLM Proxy** as a single governance gateway.
The gateway handles all of the following in one place:

- **Model routing** — Claude (`bedrock/`) + GPT (`bedrock_mantle/`, `BEDROCK_MANTLE_REGION`/`BEDROCK_MANTLE_API_BASE`=us-east-1) behind a single OpenAI/Anthropic-compatible endpoint
- **Authentication** — Claude: SigV4 (Task Role, tokenless). Mantle: runtime-minted short-term Bearer key (Task Role → `aws-bedrock-token-generator` → `BEDROCK_MANTLE_API_KEY`, refreshed by a callback)
- **Guardrails** — layered defense per request (Bedrock content filter is Claude-only)
- **MCP (WebSearch)** — calls the AgentCore Gateway's built-in Web Search Tool via cross-region SigV4 (`bedrock-agentcore`, `InvokeGateway`)
- **Usage metrics** — one CloudWatch EMF record per request (Section 4) → tokens/spend/latency by model & team + per-user Logs Insights, rendered by the ObservabilityStack dashboard

Core design principle: **inject all dynamic values via environment variables** so the same image works
across all environments (dev/prod); config.yaml never hardcodes secrets or environment-specific values. The values
are injected by the ECS Task Definition (Secrets Manager + plaintext env).

Cross-layer mapping:

| Layer | What it provides | Where |
|--------|----------------|--------|
| CDK `LiteLLMStack` | the ECS Fargate Task Def injects env/secret, and grants the Task Role Bedrock (Claude) / bedrock-mantle / `InvokeGateway` / `aws-marketplace:Subscribe` permissions | `lib/litellm-stack.ts` |
| this pattern (image/config) | defines the routing/auth/Guardrail/MCP rules + the Mantle token-refresh callback | `services/litellm/` |
| CDK `AgentCoreGatewayStack` (us-east-1) | hosts the built-in Web Search Tool connector (MCP, AWS_IAM) | `shared/patterns/agentcore-websearch.md` |
| Token Service | issues virtual keys via `/key/generate` + grants `mcp_access_groups` | `lambda/token-service/` |

---

## Section 1: config.yaml — routing · auth · Guardrail · MCP

Generate `services/litellm/config.yaml` from the selected `MODELS` in `lib/config/constants.ts`.
The example shows the three standard Claude roles and two GPT-6.2 routes. Keep only selected entries and their corresponding ECS environment variables. For an approved Fable or a lower-cost GPT tier, copy a same-provider entry and use its selected `*_MODEL`/`*_BACKEND` pair. An unset variable is not a disabled route.

```yaml
# LiteLLM gateway config. All dynamic values come from environment variables
# (injected by the ECS task definition) so the same image works across envs.
#
# Claude: bedrock/<confirmed inference profile> in the gateway region, Task Role SigV4.
# GPT: native Responses on bedrock_mantle/openai.<model> in us-east-1; no Bedrock Guardrail.
# The callback mints BEDROCK_MANTLE_API_KEY from the Task Role; leave api_key unset.
#
# MCP (AgentCore Web Search):
#   - LiteLLM calls the AgentCore Gateway's built-in Web Search Tool connector
#     (us-east-1) directly via cross-region SigV4 (bedrock-agentcore service).

model_list:
  # Claude Code roles; keep the Bedrock content filter on each selected Claude route.
  - model_name: os.environ/CLAUDE_OPUS_MODEL
    litellm_params:
      model: os.environ/CLAUDE_OPUS_BACKEND
      aws_region_name: os.environ/AWS_REGION
      guardrails: ["bedrock-content-filter"]

  - model_name: os.environ/CLAUDE_SONNET_MODEL
    litellm_params:
      model: os.environ/CLAUDE_SONNET_BACKEND
      aws_region_name: os.environ/AWS_REGION
      guardrails: ["bedrock-content-filter"]

  - model_name: os.environ/CLAUDE_HAIKU_MODEL
    litellm_params:
      model: os.environ/CLAUDE_HAIKU_BACKEND
      aws_region_name: os.environ/AWS_REGION
      guardrails: ["bedrock-content-filter"]

  # Codex: the pinned model map selects /openai/v1/responses and supplies prices.
  - model_name: os.environ/GPT62_SOL_MODEL
    litellm_params:
      model: os.environ/GPT62_SOL_BACKEND
      aws_region_name: os.environ/BEDROCK_MANTLE_REGION

  - model_name: os.environ/GPT62_ASTRA_MODEL
    litellm_params:
      model: os.environ/GPT62_ASTRA_BACKEND
      aws_region_name: os.environ/BEDROCK_MANTLE_REGION

general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
  database_url: os.environ/DATABASE_URL
  proxy_base_url: os.environ/PROXY_BASE_URL

litellm_settings:
  drop_params: true
  drop_params_if_unset: true
  modify_params: true
  # ⚠️ each callback value MUST be a litellm CustomLogger SUBCLASS INSTANCE, not a
  #    bare function. All callbacks below are instances (see callbacks/*.py).
  #    - user_trace: injects the SSO/Cognito user identity into traces so the
  #      Langfuse Users view aggregates per human (source: Section 5).
  #    - mantle_token_refresh: mints/refreshes BEDROCK_MANTLE_API_KEY in-process.
  #    - cloudwatch_usage: emits one CloudWatch EMF record per request (tokens/
  #      spend/latency by Model+Team; caller identity as a log property) — feeds
  #      the ObservabilityStack dashboard. ALWAYS keep it (works with or without
  #      Langfuse; no IAM, no network — just a stdout line).
  #    When enableLangfuse=false, OMIT success_callback/failure_callback/
  #    langfuse_default_tags AND user_trace (it exists solely for Langfuse user
  #    attribution) — the user_trace.py FILE stays bundled in the image either
  #    way (Section 5). KEEP mantle_token_refresh whenever any GPT/Mantle model
  #    is offered, and KEEP cloudwatch_usage always.
  callbacks: ["user_trace.user_trace_callback", "mantle_token_refresh.mantle_token_refresh_callback", "cloudwatch_usage.cloudwatch_usage_callback"]
  success_callback: ["langfuse"]
  failure_callback: ["langfuse"]
  langfuse_default_tags: ["user_api_key_user_id", "user_api_key_alias"]

# AgentCore Web Search Tool — built-in connector via AgentCore Gateway (us-east-1).
# LiteLLM signs MCP calls with SigV4 (service bedrock-agentcore, InvokeGateway).
# WEBSEARCH_GATEWAY_URL / WEBSEARCH_GATEWAY_REGION are injected as env vars.
mcp_servers:
  websearch:
    url: os.environ/WEBSEARCH_GATEWAY_URL
    transport: "http"
    auth_type: "aws_sigv4"
    aws_region_name: os.environ/WEBSEARCH_GATEWAY_REGION   # us-east-1
    aws_service_name: "bedrock-agentcore"
    # Scoped access (not public): tag this server into the "default_tools" access
    # group. The Token Service grants each virtual key this group at /key/generate
    # (object_permission.mcp_access_groups), so access is per-key/auditable. To
    # expose a new MCP server to all users, just add it to this access group — no
    # token service change needed.
    access_groups: ["default_tools"]

mcp_settings:
  require_approval: "never"

# Guardrails — layered defense
guardrails:
  # Layer 1: Secret/API key detection (LiteLLM built-in) — applies to ALL models
  # including GPT/Mantle (which has no Bedrock Guardrail coverage).
  - guardrail_name: "secret-detection"
    litellm_params:
      guardrail: "hide-secrets"
      mode: "pre_call"
      default_on: true

  # Layer 2: Bedrock Guardrails (content filter + PII + denied topics).
  # Only compatible with bedrock-runtime models (Claude). Not Mantle (GPT).
  - guardrail_name: "bedrock-content-filter"
    litellm_params:
      guardrail: bedrock
      mode: "during_call"
      default_on: false
      guardrailIdentifier: os.environ/BEDROCK_GUARDRAIL_ID
      guardrailVersion: os.environ/BEDROCK_GUARDRAIL_VERSION
```

### 1.1 `model_list` — two backends, two different auth models

The `os.environ/XXX` syntax makes LiteLLM pull the value from an environment variable at startup.
**WHY**: by externalizing both the alias (`model_name`) and the backend route (`model`) into env, you can do a
model version upgrade by changing the Task Definition env, without rebuilding the image.

Two routes coexist, and they authenticate **differently**:

- **Claude** → `bedrock/` prefix → `bedrock-runtime` (Anthropic Messages/Converse). No `api_key` → LiteLLM signs
  with the **ECS Task Role via SigV4**. Tokenless, nothing to rotate. Each entry sets `guardrails: ["bedrock-content-filter"]`.
- **GPT** → `bedrock_mantle/` → the native OpenAI Responses endpoint in us-east-1. Omit `api_key` from the deployment: the provider reads the live `BEDROCK_MANTLE_API_KEY` on each request, after the token callback refreshes it. Omit the Bedrock content filter on this route.

**Backend IDs:** copy the Claude inference profile from the gateway region and the GPT model ID from the Mantle model list. Do not add a geographic prefix to a Mantle ID. For optional tiers use the same stem in CDK and YAML (e.g. `CLAUDE_FABLE_MODEL` / `CLAUDE_FABLE_BACKEND` after retention approval, or `GPT6_LUNA_MODEL` / `GPT6_LUNA_BACKEND` for a verified economy route).

**Pitfall — do NOT set `AWS_BEARER_TOKEN_BEDROCK`.** `validate_environment()` accepts either `BEDROCK_MANTLE_API_KEY`
or `AWS_BEARER_TOKEN_BEDROCK`, but the latter is a **boto3-reserved** name: setting it flips *every* bedrock-runtime
client in the process (including Claude's SigV4 route) to Bearer auth and 403s all Claude models. Always
`BEDROCK_MANTLE_API_KEY`.

**Pitfall — verify before adding another Mantle family** (grok/gemma/`gpt-oss`): each Mantle model family and route
(responses vs chat/completions) can differ; verify auth + route support against the pinned LiteLLM tag's actual source
before adding, don't assume GPT behavior generalizes.

### 1.2 `general_settings` / `litellm_settings`

- `master_key` / `database_url` / `proxy_base_url` — all env. `master_key` from Secrets Manager; `database_url`
  assembled by the entrypoint (Section 2); **`proxy_base_url` = the gateway URL (the `GatewayUrl` output = the ALB domain)** so the Admin UI SPA builds correct absolute redirects (this is the ONLY redirect mechanism — `--forwarded-allow-ips` does not exist in the pinned image's CLI; see Section 2).
- `drop_params` / `drop_params_if_unset` / `modify_params: true` — **WHY**: Claude and GPT accept different parameter
  specs; dropping incompatible params lets one client call target either model.
- `callbacks: ["user_trace.user_trace_callback", "mantle_token_refresh.mantle_token_refresh_callback", "cloudwatch_usage.cloudwatch_usage_callback"]` — three custom
  `CustomLogger` instances bundled in the image: `user_trace` injects the caller identity into traces (Section 5 —
  Langfuse-only; drop it from this list when `enableLangfuse=false`);
  `mantle_token_refresh` mints/refreshes `BEDROCK_MANTLE_API_KEY` (Section 3); `cloudwatch_usage` emits per-request
  EMF usage records for the CloudWatch dashboard (Section 4). All must be **instances**, not bare functions.
- `success_callback` / `failure_callback: ["langfuse"]` + `langfuse_default_tags` — observe every request via Langfuse;
  the `user_api_key_user_id`/`user_api_key_alias` tags trace each call back to the virtual key → the user (governance/audit).

### 1.3 `mcp_servers.websearch` — scoped MCP access (AgentCore Web Search)

- `auth_type: "aws_sigv4"` + `aws_service_name: "bedrock-agentcore"` — LiteLLM signs MCP calls to the **AgentCore
  Gateway's built-in Web Search Tool connector** (us-east-1) with cross-region SigV4 (`InvokeGateway`). The URL/region
  are env-injected from `AgentCoreGatewayStack`. No third-party API key, no self-hosted MCP runtime — queries never leave AWS.
- `access_groups: ["default_tools"]` — this MCP is not public. It is tagged into the `default_tools` access group, and
  the Token Service grants that group to each virtual key at `/key/generate` (`object_permission.mcp_access_groups`), so
  access is **auditable per key**. To expose a new MCP server to all users, add it to this access group — no token-service change.
- `mcp_settings.require_approval: "never"` — no human approval step on a tool call (autonomous agent execution).
- **Client-side note**: a developer's Claude Code must still register this MCP endpoint (`claude mcp add-json` +
  `headersHelper`); LiteLLM registering it server-side does not auto-enable it in the client. See `developer-onboarding.md`.
- For this gateway, keep client-native web search disabled and expose the registered AgentCore tool. Qualify other search mechanisms separately if enabled.

### 1.4 Guardrails — layered defense and its boundary

1. **Layer 1 — `secret-detection` (`hide-secrets`, `pre_call`, `default_on: true`)**: LiteLLM built-in, for **every
   request** (Claude **and** Mantle). Blocks credentials a developer accidentally pastes from reaching the model. This
   is the **only** content guard Mantle gets.
2. **Layer 2 — `bedrock-content-filter` (`guardrail: bedrock`, `during_call`)**: Bedrock Guardrails (content filter +
   PII + denied topics). `default_on: false` in config, applied **explicitly** via `guardrails: ["bedrock-content-filter"]`
   on each Claude model entry.

| Model | Layer 1 hide-secrets | Layer 2 bedrock-content-filter |
|------|:--:|:--:|
| Claude (bedrock/) | ✅ (pre_call, global) | ✅ (explicit on the model entry) |
| GPT (`bedrock_mantle/`) | ✅ (pre_call, global) | ❌ (bedrock-runtime only, not applied) |

**Pitfall**: adding `guardrails` to a Mantle model entry breaks the call — Bedrock Guardrails are not compatible with
`bedrock_mantle`. For content control over Mantle, use a mechanism other than Bedrock Guardrails.

---

## Section 2: Dockerfile + entrypoint.sh — ARM64 image (installs the Mantle token generator)

> The base image and model catalog are pinned separately. LiteLLM `v1.110.2` predates the packaged entries for GPT-6.2 Sol/Astra and Fable 5.2. Without those entries a GPT request can fall back to chat emulation or lose spend tracking. Setting only `mode: responses` does not supply the upstream path or prices.

### 2.1 Dockerfile

The full `services/litellm/Dockerfile`:

```dockerfile
# Linux/ARM64 is present in this immutable multi-platform release.
FROM ghcr.io/berriai/litellm:v1.110.2@sha256:ef798594ca3db8d81bad2e1439f536f49b71fe095ee9f20416f5e149b4e22035

# Bake upstream's provider-specific routing and pricing data into the build.
# No GitHub access at ECS startup, including when the gateway uses private endpoints.
ADD https://raw.githubusercontent.com/BerriAI/litellm/18fe30f31d0b94683efa3b494e8da920f6b02f47/model_prices_and_context_window.json /tmp/model-catalog.json
RUN echo '6d01a4f5d5135c3a0830dbd543c4b25e4aa438891360c3ecae7608db7d257b97  /tmp/model-catalog.json' | sha256sum -c - \
    && /app/.venv/bin/python -c 'from importlib.util import find_spec; from pathlib import Path; from shutil import copyfile; p = Path(find_spec("litellm").origin).with_name("model_prices_and_context_window_backup.json"); assert p.is_file(), p; copyfile("/tmp/model-catalog.json", p)' \
    && rm /tmp/model-catalog.json
ENV LITELLM_LOCAL_MODEL_COST_MAP=True

COPY --from=ghcr.io/astral-sh/uv:0.11.7@sha256:240fb85ab0f263ef12f492d8476aa3a2e4e1e333f7d67fbdd923d00a506a516a /uv /usr/local/bin/uv
RUN /usr/local/bin/uv pip install --python /app/.venv/bin/python3 \
      aws-bedrock-token-generator==1.1.0

# Bundle config, callbacks, and entrypoint.
COPY callbacks/user_trace.py /app/user_trace.py
COPY callbacks/mantle_token_refresh.py /app/mantle_token_refresh.py
COPY callbacks/cloudwatch_usage.py /app/cloudwatch_usage.py
COPY config.yaml /app/config.yaml
COPY entrypoint.sh /app/entrypoint.sh

EXPOSE 4000

ENTRYPOINT ["/bin/sh", "/app/entrypoint.sh"]
```

**WHY, item by item**:

- **Release and catalog** — the `FROM` tag identifies the release and the digest fixes its contents. The checksum-verified JSON supplies the exact backend's routing flags, context limits and token prices (including cached and long-context rates). In a build with restricted egress, stage the same bytes in the build context and use `COPY` instead of `ADD`, retaining the checksum check. Use the same Dockerfile for local CDK assets and CodeBuild.
- **Token generator** — the base venv has no `pip`. Use the pinned `uv` binary to install the additional dependency into that venv.
- **Bundled files** — `user_trace.py` (Section 5), `mantle_token_refresh.py` (Section 3), `cloudwatch_usage.py` (Section 4), `config.yaml` (Section 1), `entrypoint.sh`.
  **Consistency rule**: every module named in `config.yaml`'s `callbacks` list must have its `.py` COPYed here, and every
  COPY source file must actually be generated — a missing source file fails `docker build` at the COPY step, and a
  `callbacks` entry whose module isn't in the image kills the container at boot with an ImportError (circuit-breaker
  rollback). `user_trace.py` is bundled **even when `enableLangfuse=false`** (only the `callbacks` list changes — the
  image stays identical across environments, per the env-driven design principle).
- **`EXPOSE 4000`** — the LiteLLM Proxy port; must match the ALB target port.

Before publishing a new image, check the selected backends against the catalog the proxy actually loads. Set `GATEWAY_IMAGE` to the locally built tag and pass the backend IDs from your generated `MODELS`:

```sh
docker run --rm -i --network none -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint /app/.venv/bin/python "$GATEWAY_IMAGE" - \
  bedrock/global.anthropic.claude-sonnet-5-5 \
  bedrock_mantle/openai.gpt-6.2-sol bedrock_mantle/openai.gpt-6.2-astra <<'PY'
import sys, litellm
for backend in sys.argv[1:]:
    row = litellm.model_cost[backend.removeprefix("bedrock/")]
    assert all(row.get(k, 0) > 0 for k in ("input_cost_per_token", "output_cost_per_token")), backend
    if backend.startswith("bedrock_mantle/"):
        assert row.get("mode") == "responses" or "/v1/responses" in (row.get("supported_endpoints") or []), backend
        assert row.get("use_openai_responses_path") is True, backend
    print(backend, "OK")
PY
```

This checks the image without AWS credentials. Verify account access, tool calls, and recorded spend separately in the [deployed gateway smoke test](../reference/constraints.md#model-smoke-test-before-onboarding).

### 2.2 entrypoint.sh

The full `services/litellm/entrypoint.sh`:

```sh
#!/bin/sh
# LiteLLM container entrypoint.
#
# Auth model:
#   - Claude (bedrock/*) is SigV4 via the ECS Task Role — no tokens, nothing to
#     rotate.
#   - Bedrock Mantle uses BEDROCK_MANTLE_API_KEY, signed at request time by
#     the mantle_token_refresh callback using the same Task Role.
#
# Edge: CloudFront is removed — the ALB is the edge (HTTPS:443 for acm, HTTP:80 for
# http), forwarding X-Forwarded-Proto/X-Forwarded-Host.
# ⚠️ Do NOT pass `--forwarded-allow-ips` (or FORWARDED_ALLOW_IPS env): the pinned
# image's litellm CLI does not have that option — the container dies instantly with
# `Error: No such option: --forwarded-allow-ips` (exitCode 2).
# UI redirects therefore rely on PROXY_BASE_URL alone:
#   acm  → PROXY_BASE_URL = https://<custom-domain> (set by the stack; redirects correct)
#   http → PROXY_BASE_URL is empty; the /ui -> /ui/ 307 may come back as http://<host>
#          on the request host — cosmetic only (the API is unaffected).
# Before adopting ANY CLI flag from docs, verify it against the pinned image first:
#   docker run --rm --entrypoint litellm <image> --help

# DATABASE_* and LITELLM_MASTER_KEY are injected by the ECS task definition
# (Secrets Manager); AWS_REGION and the model name/backend vars are plain env.

export DATABASE_URL="postgresql://${DATABASE_USER}:${DATABASE_PASSWORD}@${DATABASE_HOST}:5432/litellm"

exec litellm --config /app/config.yaml --port 4000 --num_workers 2
```

**WHY, item by item**:

- **`DATABASE_URL` assembly** — the Aurora connection pieces (`DATABASE_USER`/`DATABASE_PASSWORD`/`DATABASE_HOST`) are
  injected individually from Secrets Manager; the entrypoint combines them into the single postgres DSN LiteLLM expects.
  Port `5432` and DB name `litellm` are fixed.
- **`exec litellm ... --num_workers 2`** — `exec` hands PID 1 to LiteLLM so SIGTERM reaches it directly (graceful
  shutdown). Two workers provide concurrency. **No `--forwarded-allow-ips`** — that flag does not exist in the pinned image's CLI and kills the container at boot (exitCode 2; a real-deploy incident — the circuit breaker retried 5x then rolled back). Verify every flag against the pinned image (`docker run --rm --entrypoint litellm <image> --help`) before putting it in the entrypoint. UI redirect correctness comes from `PROXY_BASE_URL` (acm); in http mode the missing header trust is a cosmetic-only redirect-scheme quirk. The `mantle_token_refresh` callback signs a fresh `BEDROCK_MANTLE_API_KEY` per request in-process (Section 3).

---

## Section 3: callbacks/mantle_token_refresh.py — sign a fresh `BEDROCK_MANTLE_API_KEY` per request

> ⚠️ **Do NOT cache the minted token on a timer.** An earlier version of this pattern minted a token
> with a requested TTL (10h) and cached it, refreshing on that TTL. It **broke in production** at
> ~6h40m with `401 "The security token included in the request is expired"`: the minted token is a
> SigV4-presigned artifact whose real lifetime is `min(requested TTL, remaining lifetime of the Task
> Role session that signed it)` — and Fargate Task Role sessions last ≤~6h. botocore rotates the
> session automatically, but a cached token string signed with the OLD session does not follow that
> rotation, and **no timer interval can be correct** because the callback cannot know when the signing
> session rotates. The fix (below, production-verified): sign a fresh token on every request from a
> once-initialized auto-refreshing credentials handle — signing is pure local HMAC (µs), per AWS's own
> guidance ("It can be used for each API call as it is inexpensive").

The full `services/litellm/callbacks/mantle_token_refresh.py`:

```python
"""
LiteLLM custom callback: keeps BEDROCK_MANTLE_API_KEY fresh for the Bedrock
Mantle Responses API by signing a fresh token on every request. The provider
prefers a Bearer when available. Leaving the per-model api_key unset lets
each request pick up the refreshed BEDROCK_MANTLE_API_KEY.

CRITICAL: this callback intentionally sets BEDROCK_MANTLE_API_KEY, NOT
AWS_BEARER_TOKEN_BEDROCK, even though validate_environment() accepts either.
AWS_BEARER_TOKEN_BEDROCK is a name boto3's SDK itself recognizes globally: the
moment it is present in the process environment, EVERY boto3 bedrock-runtime
client -- including the Claude (bedrock/) route's SigV4 calls -- switches to
Bearer-token auth and starts rejecting the Task Role's SigV4 credentials
(verified by reproduction: it broke all four Claude models).
BEDROCK_MANTLE_API_KEY is not a name boto3 recognizes anywhere.

Design: per-request signing from a once-initialized botocore
RefreshableCredentials handle.
  - The handle is NOT a cached credential VALUE: each get_frozen_credentials()
    re-checks expiry and botocore transparently pulls a new session from the
    ECS container credential endpoint inside its refresh window. The atomic
    snapshot avoids an access_key/secret_key torn read across a rotation.
  - Signing is pure local HMAC (SigV4QueryAuth presign -- verified against
    aws-bedrock-token-generator 1.1.0 source: no network call), so per-request
    cost is microseconds.
  - The token is consumed milliseconds after signing (same request), so a
    "token outlives its signing session" scenario cannot occur.
  - We deliberately do NOT call provide_token() per request: its convenience
    path constructs a new botocore Session per call.

get_secret_str()/os.getenv() are called fresh on every request in this LiteLLM
build (verified: no caching for plain env vars), so updating os.environ here
takes effect immediately for the Mantle call this hook precedes.
"""

import logging
import os
import sys
import threading

from litellm.integrations.custom_logger import CustomLogger

logger = logging.getLogger("mantle_token_refresh")
if not logger.handlers:
    # This LiteLLM build's logging config does not propagate third-party
    # module loggers to stdout -- without an explicit handler, logger.info()/
    # logger.exception() silently vanish (confirmed in production: zero log
    # lines over 7+ hours while tokens were expiring).
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(asctime)s mantle_token_refresh %(levelname)s: %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False

# NOT AWS_BEARER_TOKEN_BEDROCK -- see module docstring above for why.
_ENV_VAR = "BEDROCK_MANTLE_API_KEY"


class MantleTokenRefresh(CustomLogger):
    def __init__(self) -> None:
        self._init_lock = threading.Lock()
        self._credentials = None  # botocore RefreshableCredentials (auto-rotating handle)
        self._generator = None  # BedrockTokenGenerator (stateless signer)
        self._last_access_key: str = ""  # for logging session rotations only

    def _signing_materials(self):
        """Resolve the credential handle + signer exactly once (lazy, locked)."""
        if self._credentials is None:
            with self._init_lock:
                if self._credentials is None:
                    import botocore.session
                    from aws_bedrock_token_generator import BedrockTokenGenerator

                    creds = botocore.session.get_session().get_credentials()
                    if creds is None:
                        raise RuntimeError("no AWS credentials resolved (expected the ECS Task Role)")
                    self._generator = BedrockTokenGenerator()
                    self._credentials = creds
                    logger.info("initialized credential handle (provider=%s)", getattr(creds, "method", "unknown"))
        return self._generator, self._credentials

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        # Per-request: atomic credential snapshot (auto-refreshed by botocore
        # when the Task Role session nears expiry) + local SigV4 presign.
        try:
            generator, credentials = self._signing_materials()
            frozen = credentials.get_frozen_credentials()
            region = os.environ.get("BEDROCK_MANTLE_REGION") or os.environ.get("AWS_REGION") or "us-east-1"
            os.environ[_ENV_VAR] = generator.get_token(frozen, region)
            if frozen.access_key != self._last_access_key:
                # First mint, or the Task Role session just rotated (~6h cadence).
                logger.info(
                    "signing session %s (access key ...%s, region=%s)",
                    "initialized" if not self._last_access_key else "rotated",
                    frozen.access_key[-4:],
                    region,
                )
                self._last_access_key = frozen.access_key
        except Exception:  # noqa: BLE001 - never break a request over token minting
            logger.exception("failed to mint Bedrock API key for this request")
        return data


mantle_token_refresh_callback = MantleTokenRefresh()
```

**WHY, item by item**:

- **Sets `BEDROCK_MANTLE_API_KEY`, never `AWS_BEARER_TOKEN_BEDROCK`** — the single most important line. See the docstring
  and Hard Constraint #6 / #16: the reserved name would hijack Claude's SigV4 and cause a full Claude outage.
- **Per-request signing, no token cache** — the production lesson (header note above): a cached token cannot outlive the
  session that signed it, and no timer can track session rotation. Signing per request closes the gap structurally.
- **One credentials handle, reused** — `RefreshableCredentials` is an auto-rotating *handle*, not a value; botocore follows
  the ~6h ECS Task Role rotation on access. `get_frozen_credentials()` gives an atomic per-request snapshot. This is why
  reusing the handle is NOT "caching the token": the token is new every request, only the resolver is reused.
- **Explicit stdout handler** — this LiteLLM build swallows third-party module logs otherwise; the rotation log line
  (`signing session rotated`) is the observability signal that the fix is working in production.
- **Immediate effect via `os.environ`** — because this LiteLLM build re-reads plain env vars per request, updating
  `os.environ[_ENV_VAR]` is picked up by the Mantle call this hook precedes.

**Cross-layer**: the Task Role (in `lib/litellm-stack.ts`) needs `bedrock-mantle:CreateInference`/`GetInference`/
`GetProject`/`ListProjects` on `project/*` (**not** `foundation-model`) + `bedrock-mantle:CallWithBearerToken` on `*` +
`aws-marketplace:Subscribe` (first-call auto-subscribe). See `mantle-peering.md` and `constraints.md`.

---

## Section 4: callbacks/cloudwatch_usage.py — per-request usage metrics via CloudWatch EMF

Feeds the ObservabilityStack dashboard (cdk-stacks.md §7): token usage, per-user usage,
usage-by-hour, latency, spend, failures. The mechanism is **CloudWatch Embedded Metric
Format** — the callback prints **one single-line JSON record per request to stdout**; the
container's existing awslogs driver ships it to the LiteLLM log group and CloudWatch
extracts the metrics automatically. **No boto3 client, no `cloudwatch:PutMetricData` IAM,
no network call in the hot path, nothing extra to deploy.**

Metric design (keep in sync with `METRICS.NAMESPACE` in `lib/config/constants.ts`):

| Aspect | Value | Why |
|---|---|---|
| Namespace | env `LLMGW_METRICS_NAMESPACE` (= `METRICS.NAMESPACE`, injected by the task definition) | env-scoped; dashboard reads the same constant |
| Dimensions | `[Model]`, `[Team]`, `[Model, Team]` — **bounded sets only** | every distinct dimension combination is a billable custom metric |
| Properties | `User` / `EndUser` / `Status` / `ErrorClass` | **the caller identity is unbounded — NEVER a dimension.** Properties cost nothing and stay queryable via Logs Insights (`filter llmgw = "usage"`), which is how the dashboard renders per-user tables |
| Metrics (success) | `Requests`, `PromptTokens`, `CompletionTokens`, `TotalTokens`, `SpendUSD`, `LatencyMs` | tokens/spend come from LiteLLM's `standard_logging_object` (its own cost calc); latency is request wall time |
| Metrics (failure) | `Failures` | separate name so success graphs never mix in errors |

The full `services/litellm/callbacks/cloudwatch_usage.py`:

```python
"""cloudwatch_usage.py — per-request usage metrics via CloudWatch EMF.

Emits ONE single-line JSON record (CloudWatch Embedded Metric Format) per
completed request to stdout. The container already ships stdout to CloudWatch
Logs (awslogs driver), and CloudWatch extracts EMF metrics automatically:
no boto3 client, no PutMetricData IAM, no network call, no buffering.

Dimension-cardinality rule: Model and Team are small, bounded sets -> EMF
dimensions (real metrics, graphable). The caller identity is UNBOUNDED ->
property only (free, queryable in Logs Insights: `filter llmgw = "usage"`).
Making the user a dimension would mint one billable custom metric per
user x model x team combination.

Registered in config.yaml litellm_settings.callbacks as
`cloudwatch_usage.cloudwatch_usage_callback` (a CustomLogger INSTANCE).
"""
import json
import logging
import os
import sys
import time

from litellm.integrations.custom_logger import CustomLogger

logger = logging.getLogger("cloudwatch_usage")
logger.setLevel(logging.INFO)
if not logger.handlers:  # same explicit-stdout discipline as mantle_token_refresh
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(asctime)s cloudwatch_usage %(levelname)s: %(message)s"))
    logger.addHandler(_handler)
    logger.propagate = False

# Injected by the ECS task definition; MUST equal METRICS.NAMESPACE in constants.ts
# (the ObservabilityStack dashboard reads the same namespace).
_NAMESPACE = os.getenv("LLMGW_METRICS_NAMESPACE", "llm-gateway/usage")
_MARKER_KEY = "llmgw"      # Logs Insights filter key
_MARKER_VALUE = "usage"    # ... filter llmgw = "usage"


def _identity(metadata: dict) -> str:
    """Caller identity for per-user reporting: the virtual-key alias is stable and
    human-readable (`sso-<user>` from the Token Service); fall back to the user id."""
    return metadata.get("user_api_key_alias") or metadata.get("user_api_key_user_id") or "unknown"


def _emit(model: str, team: str, metrics: list, props: dict) -> None:
    """metrics: [(name, value, unit)]. Emits one EMF record on ONE stdout line —
    EMF extraction requires the whole record in a single log event."""
    record = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": _NAMESPACE,
                "Dimensions": [["Model"], ["Team"], ["Model", "Team"]],
                "Metrics": [{"Name": name, "Unit": unit} for name, _value, unit in metrics],
            }],
        },
        _MARKER_KEY: _MARKER_VALUE,
        "Model": model,
        "Team": team,
    }
    for name, value, _unit in metrics:
        record[name] = value
    for key, value in props.items():
        if value:
            record[key] = value
    print(json.dumps(record, default=str), flush=True)


class CloudWatchUsage(CustomLogger):
    """Post-request logger. Observability must NEVER fail a request: every
    handler catches everything and logs a diagnostic instead of raising."""

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        try:
            slo = kwargs.get("standard_logging_object") or {}
            metadata = slo.get("metadata") or {}
            latency_ms = 0.0
            if start_time and end_time:
                latency_ms = max((end_time - start_time).total_seconds() * 1000.0, 0.0)
            _emit(
                model=slo.get("model_group") or slo.get("model") or "unknown",
                team=metadata.get("user_api_key_team_alias") or "no-team",
                metrics=[
                    ("Requests", 1, "Count"),
                    ("PromptTokens", int(slo.get("prompt_tokens") or 0), "Count"),
                    ("CompletionTokens", int(slo.get("completion_tokens") or 0), "Count"),
                    ("TotalTokens", int(slo.get("total_tokens") or 0), "Count"),
                    ("SpendUSD", float(slo.get("response_cost") or 0.0), "None"),
                    ("LatencyMs", latency_ms, "Milliseconds"),
                ],
                props={
                    "User": _identity(metadata),
                    "EndUser": metadata.get("user_api_key_end_user_id"),
                    "Status": "success",
                },
            )
        except Exception as exc:  # noqa: BLE001 — metrics must not break the request path
            logger.warning("skipped success metric: %s", exc)

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        try:
            slo = kwargs.get("standard_logging_object") or {}
            metadata = slo.get("metadata") or {}
            error_info = slo.get("error_information") or {}
            _emit(
                model=slo.get("model_group") or slo.get("model") or "unknown",
                team=metadata.get("user_api_key_team_alias") or "no-team",
                metrics=[("Failures", 1, "Count")],
                props={
                    "User": _identity(metadata),
                    "Status": "failure",
                    "ErrorClass": error_info.get("error_class"),
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("skipped failure metric: %s", exc)


# config.yaml requires an INSTANCE (module.attribute), not the class.
cloudwatch_usage_callback = CloudWatchUsage()
```

**WHY, line by line:**

- **EMF over `PutMetricData`** — the request path makes zero AWS API calls for metrics; a print + the existing awslogs pipeline is the whole delivery mechanism. It also degrades gracefully: if EMF extraction ever hiccups, the raw records are still in the log group and every dashboard Logs Insights widget keeps working.
- **`standard_logging_object`** — LiteLLM's normalized per-request payload: `prompt_tokens`/`completion_tokens`/`total_tokens`, `response_cost` (LiteLLM's own cost calculation — the same number the Admin UI shows), `model_group` (the client-facing alias, e.g. `claude-sonnet-5-5`, preferred over the backend `model`), and `metadata.user_api_key_*` (the virtual-key identity chain injected by the auth layer).
- **`Team` falls back to `"no-team"`, never empty** — an empty dimension value is dropped by EMF extraction, silently losing the record from the by-team graphs (master-key/admin test calls have no team).
- **Single line, `flush=True`** — EMF requires the full JSON in one log event; a pretty-printed record is split across events and extracts nothing. Flush because uvicorn workers buffer stdout.
- **Never raises** — a metrics bug must not turn into a 500 on the inference path; failures degrade to a warning line.
- **Verify after deploy** (same discipline as the other callbacks): make one test call, then check (1) the log group for a `"llmgw": "usage"` line, (2) `aws cloudwatch list-metrics --namespace <METRICS.NAMESPACE>` shows `TotalTokens` etc. within ~2 minutes. If the metric list stays empty but the log line exists, the record is malformed EMF (multi-line, or an empty dimension value).

---

## Section 5: callbacks/user_trace.py — caller identity in traces (Langfuse user attribution)

> **Why this section exists**: an earlier revision of this document *referenced*
> `user_trace.user_trace_callback` in three places (config `callbacks`, Dockerfile `COPY`, bundled-files
> list) but never shipped the source — following the document verbatim then either broke `docker build`
> (`COPY callbacks/user_trace.py` with no file) or crash-looped the container at boot (`callbacks` entry
> with no module → ImportError). A real deployment hit exactly this and had to strip the callback by hand.
> The source below closes that gap. **Generate this file whenever the other callbacks are generated.**

Purpose: LiteLLM's Langfuse integration tags traces with the virtual key's ids
(`langfuse_default_tags: ["user_api_key_user_id", "user_api_key_alias"]` — Section 1), but **tags alone
don't populate Langfuse's trace-level user field**, so the Users view can't aggregate per human. This
callback copies the identity the proxy already resolved from the virtual key (minted by the Token
Service after SSO/Cognito auth) into `metadata.trace_user_id`, which the Langfuse logger reads from
request metadata.

**Conditionality (explicit)**: `user_trace` is only *meaningful* with Langfuse enabled.
When `enableLangfuse=false`, **omit it from `litellm_settings.callbacks`** (alongside
`success_callback`/`failure_callback`/`langfuse_default_tags`) — but **still generate and `COPY` the
file** (Section 2.1 consistency rule): the image is env-driven and identical across environments; the
Langfuse toggle changes only the config, never the image contents.

The full `services/litellm/callbacks/user_trace.py`:

```python
"""user_trace.py — inject the SSO/Cognito caller identity into traces.

The proxy resolves the virtual key BEFORE pre-call hooks run and passes the
resolved identity as `user_api_key_dict` (user_id / user_email / key_alias /
team_alias). The Langfuse logger reads trace attributes from the request's
metadata dict -- so this hook only copies identity fields across:

  metadata.trace_user_id  <- user_id (Token Service sets it to the SSO/Cognito
                             identity) -> Langfuse trace-level user field,
                             which is what the Users view aggregates on.
                             (langfuse_default_tags only adds TAGS -- tags do
                             not populate the user field.)

CONDITIONAL callback: registered in config.yaml litellm_settings.callbacks as
`user_trace.user_trace_callback` ONLY when Langfuse is enabled. The file is
bundled in the image either way (Section 2.1 consistency rule: every callbacks
entry needs its module in the image, or the container ImportErrors at boot).

Never raises: trace decoration must not turn into a 500 on the inference path.
"""

import logging
import sys

from litellm.integrations.custom_logger import CustomLogger

logger = logging.getLogger("user_trace")
if not logger.handlers:
    # Same rationale as the other callbacks: this LiteLLM build does not
    # propagate third-party module loggers to stdout without an explicit handler.
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(asctime)s user_trace %(levelname)s: %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.WARNING)
    logger.propagate = False


class UserTrace(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        try:
            user = (
                getattr(user_api_key_dict, "user_id", None)
                or getattr(user_api_key_dict, "user_email", None)
                or getattr(user_api_key_dict, "key_alias", None)
            )
            if user:
                metadata = data.setdefault("metadata", {})
                # Don't clobber an explicit client-supplied trace_user_id.
                metadata.setdefault("trace_user_id", str(user))
                team = getattr(user_api_key_dict, "team_alias", None)
                if team:
                    metadata.setdefault("trace_metadata", {}).setdefault("team", str(team))
        except Exception:  # noqa: BLE001 - never break a request over trace decoration
            logger.warning("failed to inject caller identity into trace metadata", exc_info=True)
        return data


user_trace_callback = UserTrace()
```

**WHY, item by item**:

- **`async_pre_call_hook`, mutate-and-return `data`** — same hook contract as `mantle_token_refresh`
  (Section 3): the proxy has already authenticated the virtual key, so the resolved identity is available
  here, before the model call and before the Langfuse logger snapshots metadata.
- **`setdefault`, never assign** — a client that explicitly sets `trace_user_id` (or a team that layers
  its own metadata) wins; the callback only fills gaps. This keeps it safe to run on every request.
- **Identity priority `user_id` → `user_email` → `key_alias`** — the Token Service mints keys with
  `user_id` = the **human-readable** caller identity (see `lambda/token-service/`), so that field is the
  meaningful one; the others are fallbacks for keys minted outside the Token Service (e.g. a master-key
  admin test). ⚠️ **`user_id` must be human-readable, not an opaque id** (real incident): in
  `cognito-native` mode the Token Service resolves the identity **email-first** (`email` →
  `cognito:username` → `sub`) precisely because keying it on Cognito's `sub` UUID made every LiteLLM
  spend-log / Admin-UI / Langfuse row read `cognito-native:915b9530-…` — unattributable to a human. The
  immutable `sub` is preserved in the key's `metadata.cognito_sub` for audit/revocation. ⚠️ For `email` to
  actually reach the Lambda, the client must send the **id_token** (a Cognito access token carries no
  `email` claim) — so the authorizer sets **no `authorizationScopes`** (see `cdk-stacks.md` AuthStack and
  `developer-onboarding.md` token helper). Send the access token instead and this falls back to the `sub`
  UUID — the very incident above. In `org-sso` mode
  `user_id` is `<account>:<username>` (readable). ⚠️ The Token Service deliberately mints `user_id` with
  **no auth-source prefix** (bare `email` / `<account>:<username>`, not `cognito-native:…` / `org-sso:…`)
  so logs read as pure human identity; the auth source stays legible in `key_alias`
  (`{source}-{user_id}`) and `metadata.auth_mode` instead, so audit/attribution is unaffected. Keep this
  contract if you change the Token Service: the whole point of the trace hook is a *legible* per-human view.
- **Never raises + WARNING-level logger** — identical discipline to `cloudwatch_usage` (Section 4): a
  trace-decoration bug must degrade to a log line, not a 500. The explicit stdout handler exists for the
  same reason as in Section 3 (this build swallows module logs otherwise).
- **No network, no IAM** — pure dict mutation in-process; nothing extra to deploy or permit.

---

## Summary — what this pattern guarantees

- **Single entry point**: clients call Claude/GPT at the same LiteLLM endpoint.
- **Claude is tokenless SigV4; Mantle is a runtime-minted short-term Bearer key** (`BEDROCK_MANTLE_API_KEY`, refreshed by a callback) — no long-term secret for either, but the two auth models are different and must not be conflated.
- **Governance per request**: hide-secrets (global, incl. Mantle) + Bedrock content filter (Claude only) + Langfuse tracing.
- **Usage observability per request**: the `cloudwatch_usage` EMF callback (Section 4) feeds the CloudWatch dashboard — token/spend/latency by model & team, per-user via Logs Insights — with zero extra IAM or API calls.
- **Environment-agnostic image**: all dynamic values are env; a model upgrade is just a Task Definition env change.
- **Web search is AWS-managed**: the AgentCore Gateway Web Search Tool via SigV4 — no third-party key, no self-hosted MCP.
- **Explicit boundary**: that GPT (Mantle) cannot receive a Bedrock Guardrail is nailed down consistently by the config, the code, and this document.
