# Example — Economy Tiering (permission set → economy team: model allowlist + $50 budget cap)

Hypothetical customer **"Orion Edu"** — a cost-governance scenario where full-time engineers get all approved models, while the
intern/bootcamp-student org is limited to **low-cost models and a shared $50 team budget**. The mechanism itself
is generic and console-driven: **the SSO permission set name *is* the LiteLLM team_alias**, 1:1, with no per-org
branching in code (see `shared/patterns/lambda-handlers.md`'s `_resolve_team_id`). `TIER_CONFIG` below only seeds the
economy team's *first-ever* creation with its starter budget/allowlist — after that, an admin manages it entirely
through the LiteLLM Admin UI, never by editing this Lambda again.

> This example focuses on the tiering mechanism itself. For the full stack combination see `enterprise-sso.md`; for the domain branching see `domainless-poc.md`.

> ⚠️ **This is just one example of the general mechanism.** The core pattern is *"authorization unit (typically the org name) → LiteLLM team of the same name → per-team budget cap + model allowlist, set once via `TIER_CONFIG` or the Admin UI"*, and in practice you typically **create teams by org/team name and apply a budget to each org** (e.g. `org-research`, `team-frontend`). "economy/standard" is not a mandatory classification but just a label illustrating the pattern — replicate the flow below for as many orgs as you have. See `decision-tree.md` §3.
>
> This example uses **`org-sso`**, where the authorization unit is the **permission set name**. The identical mechanism applies to **`cognito-native`** — there the unit is the **Cognito User Pool Group name** (from the `cognito:groups` claim); everything else (same-named team, `TIER_CONFIG` first-creation seed, Admin UI thereafter) is unchanged.

---

## 1. Requirements (Discovery answers)

| Question | Orion Edu answer |
|---|---|
| Tiers? | 2 — standard (all approved models, unlimited budget) + **economy** (low-cost models + $50 shared team cap) |
| Economy target? | Interns/students. Separated by the IdC permission set `LlmGatewayEconomy` |
| Standard target? | Full-time engineers. Permission set `LlmGatewayUser` |
| Model policy? | Economy allows Claude Haiku 5.5 and, if the account offers it and the measured cost fits the budget, GPT-6 Luna. GPT-6.2 Sol/Astra, Opus and Fable are outside its allowlist. |
| MCP? | Both tiers are allowed AgentCore Web Search (`default_tools`) |

---

## 2. Where tiering is implemented — a 3-layer mapping

| Layer | Role | File |
|---|---|---|
| **IAM Identity Center** | Assigns users to a tier via permission sets (`LlmGatewayUser` / `LlmGatewayEconomy`) — the permission set name is exactly the LiteLLM `team_alias` | (external, admin configuration) |
| **Token Lambda** | Parses the permission set from the signed SSO ARN → resolves/creates a **same-named** LiteLLM team; consults `TIER_CONFIG` only if the team doesn't exist yet | `lambda/token-service/handler.py` |
| **LiteLLM** | Enforces the team's `models` allowlist + `max_budget` + `mcp_access_groups` | LiteLLM runtime (`/team/new`, `/key/generate`) |

> **WHY identity-based tiering?** To promote a user from economy → standard, an admin just changes the permission set in IdC.
> No need to reissue keys or touch the LiteLLM UI. The single source of truth for identity = IAM Identity Center.
> **WHY unbranched (permission set = team_alias)?** Onboarding a *new* org later — say `LlmGatewayResearch` — needs zero
> Lambda changes: create the group + permission set named `LlmGatewayResearch` in IdC, then create/edit the
> `LlmGatewayResearch` team's budget/models in the LiteLLM Admin UI. `TIER_CONFIG` in this example only pre-seeds the
> two tiers Orion Edu already knows about at deploy time — it is not required for every future org.

---

## 3. Token Lambda constants (Orion Edu settings)

This example assumes the gateway has qualified `claude-haiku-5-5` and `gpt-6-luna` and recorded nonzero spend for each. Luna must also pass the multi-turn Codex tool test. If only Haiku qualifies, seed only Haiku and omit the team's Codex setup. Set `TIER_CONFIG` in `lambda/token-service/handler.py` before the team's first login; manage existing teams in the Admin UI.

```python
# Scoped MCP access: SSO-issued keys join a team, which carries the
# "default_tools" MCP access group.
MCP_ACCESS_GROUPS = ["default_tools"]

# One-time seed for each team's first auto-creation. Key = permission set name = LiteLLM
# team_alias (they are the same string — see _resolve_team_id, which never branches on
# a specific name). Once a team already exists, this dict is not consulted for it again;
# manage models/max_budget going forward via the LiteLLM Admin UI (Teams -> edit).
TIER_CONFIG = {
    # Orion Edu's economy permission set/team: $50 shared across its keys.
    "LlmGatewayEconomy": {
        "models": ["claude-haiku-5-5", "gpt-6-luna"],
        "max_budget": 50.0,
    },
    # "LlmGatewayUser" (standard) has no entry -> first login creates it with no
    # allowlist/budget restriction. Nothing stops you from seeding it too, e.g. with a
    # generous org-wide cap, if you'd rather not rely on the Admin UI default.
}
```

---

## 4. Permission set → team resolution logic (actual code)

The `permission_set` parsed from the logged-in developer's SSO ARN **is** the `team_alias` — no per-org `if` branch:

```python
def _resolve_team_id(endpoint: str, master_key: str, team_alias: str) -> Optional[str]:
    """Unbranched mapping: team_alias is the permission set name."""
    seed = TIER_CONFIG.get(team_alias, {})
    return _ensure_team(
        endpoint, master_key, team_alias,
        models=seed.get("models"),
        max_budget=seed.get("max_budget"),
    )

team_id = _resolve_team_id(endpoint, master_key, permission_set)
if team_id:
    body["team_id"] = team_id          # ← the key inherits the team's model allowlist/budget/MCP group
response = _litellm("POST", f"{endpoint}/key/generate", master_key, body)
return response["key"]
```

> **WHY return None on failure (graceful degradation)?** Even if team lookup/creation fails, **key issuance itself proceeds**.
> Authentication (virtual key issuance) must not break depending on team-wiring availability. In that case the key is issued
> without team scoping (a teamless key can only use the `allow_all_keys` MCP server). This is the intended behavior noted in the comment.

---

## 5. SSO ARN parsing — where the permission set comes from

The permission set name is extracted from the signed caller ARN via regex:

```python
# arn:aws:sts::123456789012:assumed-role/AWSReservedSSO_<PermSet>_<id>/<username>
_SSO_ARN_RE = re.compile(
    r"^arn:aws:sts::(\d+):assumed-role/AWSReservedSSO_([^_/]+)_[^/]+/(.+)$"
)

def _parse_sso_arn(arn: str) -> Optional[tuple[str, str, str]]:
    """Return (username, permission_set, account) or None for non-SSO ARNs."""
    match = _SSO_ARN_RE.match(arn)
    if not match:
        return None
    account, permission_set, username = match.group(1), match.group(2), match.group(3)
    return username, permission_set, account
```

> **WHY enforce `AWSReservedSSO_`?** An ARN without this prefix (= a direct IAM role) returns `None` and is **rejected with 403**.
> That is, you cannot obtain a key with direct IAM credentials that bypass SSO — before any tiering, identity itself is pinned to SSO.
> `permission_set` (group 2) is now **directly** the tier-routing key — it *is* the `team_alias`, not a lookup key into a
> branch. This is also why permission-set names must not contain `_` (see §6): `([^_/]+)` would truncate the very string
> that becomes the team name.

---

## 6. LiteLLM-side consistency (must be kept in sync)

- Match `TIER_CONFIG["LlmGatewayEconomy"]["models"]` to active LiteLLM `model_list[].model_name` values. For this team's onboarding, use `config.litellm.modelAliases` = `{"haiku":"claude-haiku-5-5","gpt":"gpt-6-luna"}`. Use Haiku as the Claude Code default. If no GPT alias qualifies, omit `gpt`; never hand this team the standard team's Sol/Astra client config.
- `MCP_ACCESS_GROUPS = ["default_tools"]` only matches if the same group name exists in LiteLLM `mcp_servers.<name>.access_groups` (the AgentCore Web Search MCP).
- **Permission-set names must not contain `_`** — since the name is now used verbatim as the `team_alias`, an underscore doesn't just break the old regex match, it silently produces the wrong team name with no error.

> Verify Claude profiles in the gateway region with `aws bedrock list-inference-profiles`. Discover Mantle IDs independently with authenticated `GET /v1/models` in us-east-1. See the [model catalog](../reference/aws-services.md).

---

## 7. Onboarding a *new* org later (no code change)

Say Orion Edu later adds a `research` org that should get all models but a $500/month team-wide cap. With the
unbranched design above, this needs **zero edits to `handler.py`**:

1. IdC console → **Groups** → create `team-research` → add its members.
2. IdC console → **Permission sets** → create `TeamResearch` (no underscore) → attach the
   `execute-api:Invoke`-only inline policy → assign to the account for the `team-research` group.
3. LiteLLM Admin UI → **Teams** → **+ New Team**, `team_alias = TeamResearch` → set `Max Budget = 500`,
   `Budget Duration = 30d` (leave `Models` empty for "all models") right there in the UI.
4. First `aws sso login` + gateway call from that group resolves straight to the `TeamResearch` team.

`TIER_CONFIG` in `handler.py` is untouched — it's not consulted because the team already exists by the time
anyone logs in (step 3 created it ahead of time). Redeploying the Lambda is only needed if you *skip* step 3 and
want that org's first-ever login to auto-create the team with a non-default budget/allowlist baked in.

---

## Verification checkpoints

- Logging in with the `LlmGatewayEconomy` permission set → the issued key belongs to the same-named team, with only the selected economy aliases and `max_budget`=50. A request using the team's configured client default succeeds and increases team spend.
- Calling an active but unallowlisted alias (for example `gpt-6.2-sol` on the standard tier) with the economy key → LiteLLM rejects it.
- When the $50 cumulative cap is exceeded, LiteLLM returns a budget-exceeded error (guide the user on the path to request an increase from an admin).
- The `LlmGatewayUser` permission set → the `LlmGatewayUser` team (unlimited, since `TIER_CONFIG` has no entry for it). Both tiers can use the AgentCore Web Search MCP.
- Onboarding `TeamResearch` per §7 requires no Lambda redeploy — only IdC + Admin UI console actions.
