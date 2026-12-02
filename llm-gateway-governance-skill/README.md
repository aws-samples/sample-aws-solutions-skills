# LLM Gateway Governance Skill

> Build a **governed LLM gateway** so internal developers can use code agents (Claude Code, Codex)
> against Amazon Bedrock through one control point — identity (SSO **or** Cognito), per-user virtual
> keys, model/cost tiering, Bedrock Guardrails, network isolation, and tracing. Generates AWS CDK +
> Lambda + LiteLLM config + onboarding scripts, customized to the user's requirements.
>
> Reference implementation: `llm-gateway-multi-agent` (LiteLLM + Bedrock + AgentCore, CDK TypeScript).

## Trigger phrases

```
"Build an LLM gateway on AWS"
"Govern Bedrock access for developers / central proxy for Claude Code and Codex"
"Deploy LiteLLM on AWS with SSO virtual keys"
"기존 게이트웨이의 모델과 권한을 유지하면서 LiteLLM을 다음 안정판으로 올려줘"
"Build a developer-facing Bedrock governance gateway"
"Build an internal proxy for Claude Code and Codex"
"Deploy LiteLLM and issue virtual keys via SSO or Cognito"
"Govern Bedrock when we only have an IAM Identity Center account instance (no org SSO)"
```

## Upgrading an existing gateway

Follow [Upgrade LiteLLM](shared/reference/litellm-upgrade.md) to compare versions, rehearse schema and client compatibility, deploy the proxy, and roll back if necessary. From a generated app, run `python3 scripts/check-litellm-release.py` to check the latest stable release, its immutable image digest, and ARM64 support. This read-only check does not require Docker or an AWS account. An older app can use the [same checker](shared/scripts/check-litellm-release.py) with `--dockerfile /path/to/app/services/litellm/Dockerfile`.

## What it builds

A [LiteLLM v1.110.2](https://github.com/BerriAI/litellm/releases/tag/v1.110.2) proxy on ECS Fargate behind an ALB edge (TLS via `certMode`: `acm` / `http` — always internet-facing, SG CIDR-restricted), with:
- **Token Service** issuing per-user LiteLLM virtual keys, in one of two auth modes: `org-sso` (API Gateway IAM auth, IdC **organization** instance, permission sets → `config.sso`) or **`cognito-native`** (API Gateway Cognito authorizer; an Amazon Cognito User Pool is the sole identity source — for IdC **account** instances or accounts with no usable org SSO → `config.cognitoNative`)
- **Claude Opus, Sonnet, and Haiku 5.5** via Bedrock Runtime with Guardrails (content / PII / denied topics). Select inference profiles available to the gateway account and region. Fable 5.2 is optional and requires the account owner's `aws_review` opt-in.
- **Managed web search** — AgentCore **Web Search Tool** (built-in `web-search` connector on an AgentCore Gateway, us-east-1; AWS_IAM SigV4). No third-party API key. (Replaces Tavily MCP.)
- **Model & cost tiering** (model allowlist + shared team budget) by permission set in `org-sso` or Cognito User Pool Group in `cognito-native`. Client defaults must be allowed for the developer's team.
- **GPT-6.2 Sol and Astra** via Bedrock Mantle's Responses API in **us-east-1** over private VPC peering. GPT-6.1 Terra and GPT-6 Luna are optional choices. For every selected GPT alias, verify account access, a multi-turn Codex tool call, and nonzero recorded spend before onboarding developers. See the [model catalog](shared/reference/aws-services.md) and [proxy configuration](shared/patterns/litellm-gateway.md) for the required GPT-6.2 pricing metadata on this pin.
- **Aurora Serverless v2** for LiteLLM + (optional) Langfuse trace storage
- **Network isolation** (isolated DB, VPC endpoints; a public ALB edge in both modes with an `albIngressCidrs` SG allowlist — `acm` HTTPS:443, `http` HTTP:80 [plaintext, PoC-only]; a separate internal ALB for the Token Service)
- **Claude tokenless auth** (ECS Task Role SigV4 — nothing to rotate); Mantle uses a short-term runtime-minted Bearer key (no long-term secret, no scheduler)
- **Selectable region** (`config.awsRegion`); optional **Langfuse** and optional **custom domain** (works domain-less too). The 11 stacks include conditional ones — AgentCoreGateway, MantleNetwork/MantlePeeringRoutes (only with GPT/web search), and Langfuse (only if enabled) — so a minimal PoC deploys fewer.

## Install

### Claude Code
```bash
mkdir -p ~/.claude/skills
ln -sf "$(pwd)/claude-code/skills/llm-gateway-governance" ~/.claude/skills/llm-gateway-governance
ln -sf "$(pwd)/shared" ~/.claude/skills/llm-gateway-governance/shared
```

### Kiro
```bash
mkdir -p ~/.kiro/skills
ln -sf "$(pwd)/kiro/skills/llm-gateway-governance" ~/.kiro/skills/llm-gateway-governance
ln -sf "$(pwd)/shared" ~/.kiro/skills/llm-gateway-governance/shared
```

### Codex
```bash
mkdir -p ~/.agents/skills
ln -sf "$(pwd)/codex/skills/llm-gateway-governance" ~/.agents/skills/llm-gateway-governance
ln -sf "$(pwd)/shared" ~/.agents/skills/llm-gateway-governance/shared
```

(Use `cp -r` instead of `ln -sf` on Windows or where symlinks are unavailable.)

## Outputs

This skill generates a complete CDK app:
- `bin/app.ts`, `cdk.json`, `package.json`, `config/dev.json`
- `lib/*-stack.ts` — Network, Data, Guardrail, AgentCoreGateway(us-east-1), LiteLLM, Langfuse, Auth, Observability, Cdn(us-east-1), MantleNetwork(us-east-1), MantlePeeringRoutes
- `lib/interfaces.ts`, `lib/config/{constants,schema}.ts`, `lib/nag-suppressions.ts`
- `lambda/token-service/handler.py`, `lambda/db-init/handler.py`
- `services/litellm/{config.yaml,Dockerfile,entrypoint.sh}`
- `docs/litellm-upgrade.md`, `scripts/check-litellm-release.py` — the upgrade procedure and release checker for subsequent versions
- `scripts/{get-gateway-token,setup-developer,healthcheck}.sh`, `templates/{claude-settings.json,codex-config.toml}`
- `onboarding/developer-bundle.zip` — after the model smoke test, generate one bundle per team with its tested client aliases, setup guide, and macOS/Linux/Windows launchers.

For a pre-deployment check without an AWS account, [run the AWS Emulator test](evals/aws-emulator.md). It exercises the Token Service's AWS dependencies, the LiteLLM proxy and a Bedrock Guardrail. It reports which model routes the emulator cannot serve.

## MCP requirements

| MCP | Purpose | Required? |
|---|---|---|
| AWS Knowledge MCP | Verify model IDs, regional availability, service docs | **Recommended** (model IDs are volatile) |
| CloudFormation MCP | Stack validation | Optional |

## Knowledge sources

All real knowledge lives in [`shared/`](./shared/):
- `shared/reference/` — **prerequisites** (Docker/CLI/IAM/Bedrock model access/IdC readiness — incl. the CodeBuild image-build path when Docker can't run locally), architecture, decision tree, AWS service/model catalog, constraints, SSO setup, **LiteLLM admin operations** (Admin UI login, team/user creation via SSO mapping, log/trace inspection, budget management)
- `shared/patterns/` — CDK stacks, Lambda handlers, LiteLLM gateway config, developer onboarding
- `shared/examples/` — industry/domain instantiations

## Layout

```
llm-gateway-governance-skill/
├── README.md                                              (this file)
├── claude-code/skills/llm-gateway-governance/SKILL.md     (md5-identical to the other two)
├── kiro/skills/llm-gateway-governance/SKILL.md            (md5-identical)
├── codex/skills/llm-gateway-governance/SKILL.md           (md5-identical)
├── shared/{reference,patterns,examples}/
└── evals/<scenario>.md
```

Editing: change `claude-code/.../SKILL.md`, then `../scripts/sync-skills.sh llm-gateway-governance-skill` and `../scripts/sync-skills.sh verify`.
