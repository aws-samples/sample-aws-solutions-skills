# AWS Services & Model Catalog

> ⚠️ **Check release and account availability at Design time.** The catalog below is a dated starting point for new gateways; existing client aliases and team permissions are explicit migration choices.

## Core services used

| Service | Role in this solution | Notes |
|---|---|---|
| **Amazon Bedrock** | Claude model invocation (bedrock-runtime) | SigV4 via ECS Task Role; Guardrail-compatible. Resolve the profile in the source region, respecting the deployment's data residency policy. |
| **Amazon Bedrock (Mantle)** | GPT via the native Responses route (`bedrock_mantle/`) | Runtime-minted Bearer in `BEDROCK_MANTLE_API_KEY`. This gateway reaches us-east-1 over private peering. The Claude Bedrock Guardrail does not apply. |
| **Amazon Bedrock Guardrails** | Content filter + denied topics + PII | Referenced by LiteLLM by `guardrailIdentifier` + `guardrailVersion`. Claude only. |
| **Amazon Bedrock AgentCore — Gateway + Web Search Tool** | Managed web search for agents | A `AWS::BedrockAgentCore::Gateway` (MCP, **AWS_IAM** inbound) + `GatewayTarget` with the built-in `web-search` connector. LiteLLM calls it cross-region via SigV4 (`aws_service_name: bedrock-agentcore`, `InvokeGateway`). **us-east-1 GA.** Replaces self-hosted Tavily. See `shared/patterns/agentcore-websearch.md`. |
| **AWS Marketplace** | Mantle (GPT) model subscription | Task Role `aws-marketplace:Subscribe` → first call auto-subscribes (transient 5xx during ~1-min setup). |
| **ECS Fargate (ARM64/Graviton)** | Runs LiteLLM proxy (and Langfuse) | `runtimePlatform.cpuArchitecture = ARM64`; circuit breaker + health checks. |
| **Application Load Balancer (edge + internal)** | The **edge** for developer traffic + an internal path for the Token Service | TLS per `config.litellm.certMode`: `acm` = a **public, internet-facing ALB** on HTTPS:443; `http` = a **public, internet-facing ALB** on HTTP:80 (plaintext, PoC-only). In both modes SG ingress is restricted to `litellm.albIngressCidrs`. A separate **internal ALB (HTTP:4000)** always exists for the Token Service (SSM URL unchanged). `idleTimeout` = `config.litellm.albIdleTimeoutSeconds` (default 900s, **max 4000s**) governs long completions — no more 120s CloudFront ceiling. Langfuse (acm only) gets its own public ALB. |
| **AWS Certificate Manager (regional)** | TLS cert for the public ALB | `acm`: a **regional** public cert in `config.awsRegion` (existing ARN or Route53 DNS-issued) — **not** a us-east-1 CloudFront cert. Auto-renews. `http` uses no cert at all. |
| **Amazon Aurora Serverless v2 (PostgreSQL)** | LiteLLM state + Langfuse traces | Isolated subnets, `storageEncrypted`; verify `engineVersion` per region. |
| **Amazon API Gateway (REST)** | Token Service edge | `org-sso`: `AuthorizationType.IAM` (SigV4). `cognito-native`: `AuthorizationType.COGNITO` (`CognitoUserPoolsAuthorizer`, **no `authorizationScopes`** so it accepts the ID token — the client sends the id_token for its `email` claim). |
| **Amazon Cognito User Pool** | `cognito-native` identity source | Sole identity store when org-sso is unavailable (account instance / no IdC). Hosted UI login (PKCE), native User Pool Groups = teams via the `cognito:groups` claim. No external IdP, no IdC federation. From `config.cognitoNative`. |
| **AWS Lambda (Python 3.12, ARM64)** | Token Service + db-init Custom Resource | VPC-placed; least-privilege grants. |
| **Amazon DynamoDB** | Virtual-key cache | `PAY_PER_REQUEST`, TTL, PITR. |
| **AWS Secrets Manager** | Master key, DB secrets, Langfuse app secrets | `ecs.Secret.fromSecretsManager`; `grantRead` for consumers. |
| **AWS Systems Manager Parameter Store** | Runtime cross-stack wiring (LiteLLM internal URL) | Read by the Token Lambda by name. |
| **Amazon Route 53 (private hosted zone)** | Cross-region DNS for `bedrock-mantle.us-east-1.api.aws` | PHZ associated with both the peer VPC and the gateway VPC; aliased to the bedrock-mantle endpoint. |
| **VPC Peering (cross-region)** | Gateway VPC ↔ us-east-1 Mantle peer VPC | Not auto-accepted cross-region → acceptance custom resource. See `shared/patterns/mantle-peering.md`. |
| **Amazon CloudWatch** | Usage dashboard: token usage by model/team, spend, latency, failures (EMF from the `cloudwatch_usage` callback), per-user + hourly Logs Insights, ALB requests/5xx | Usage + infra/cost observability. |
| **VPC Endpoints** | Gateway (S3, DynamoDB) + Interface (bedrock-runtime, secrets, ssm, ecr, ecr-docker, logs, bedrock-agentcore) in the gateway VPC; `bedrock-mantle` interface endpoint in the us-east-1 peer VPC | Keep traffic off the public internet. |
| **IAM Identity Center (SSO)** | Identity source (`org-sso` only) | Organization-instance only: the `AWSReservedSSO_` ARN prefix is the trust anchor; settings come from `config.sso`. Account instances cannot host the required SAML app — use `cognito-native` (Cognito row above) instead. |

## Select the release and models

For a running gateway, use the [LiteLLM upgrade procedure](litellm-upgrade.md) to compare the current pin, test the replacement and retain a working rollback target. A new proxy release does not require a model change.

1. Resolve the [official latest LiteLLM release](https://api.github.com/repos/BerriAI/litellm/releases/latest). Use its plain stable `vX.Y.Z` tag (no draft, RC or dev release); verify the image in the release notes has a `linux/arm64` manifest (`docker buildx imagetools inspect ghcr.io/berriai/litellm:<tag>`). Record the tag **and index digest** in the generated Dockerfile. Reuse that pin on rebuilds; repeat discovery on an explicit upgrade. If a newer release cannot be verified, report the last verified pin rather than calling it latest.
2. Compare the [AWS model cards](https://docs.aws.amazon.com/bedrock/latest/userguide/model-cards.html) with [endpoint-specific discovery](https://docs.aws.amazon.com/bedrock/latest/userguide/models-get-info.html). For Claude, run `aws bedrock list-inference-profiles --region <gateway-region>`; choose an active profile allowed by the residency policy and use `get-inference-profile` to resolve its IAM targets. For GPT, list models using an authorized Bedrock credential at `GET https://bedrock-mantle.us-east-1.api.aws/v1/models`. Check status/access and the exact returned ID. The Mantle **discovery** path is `/v1/models`, even for models served under `/openai/v1/responses`. The runtime profile list does not establish Mantle availability.
3. Check each selected **backend key** against the model map shipped with the exact image. A Mantle GPT needs native Responses support (`mode: responses` or `/v1/responses` in `supported_endpoints`), `use_openai_responses_path: true`, and the correct Bedrock token prices. For Claude check the specific regional/profile pricing. When upstream data is newer than the image, take a **commit-pinned** [upstream model map](https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json), verify the rows against the AWS cards/pricing, and record its SHA-256. Bake it into the image as shown in [the Dockerfile](../patterns/litellm-gateway.md#21-dockerfile); never fetch a moving branch on gateway startup. A model missing either native routing or pricing stays out of the active list.
4. Generate `MODELS`, the ECS `*_MODEL`/`*_BACKEND` variables and LiteLLM `model_list` from the same approved selection. Put **client aliases**, not provider IDs, in team allowlists and `config.litellm.modelAliases`. For an upgrade preserve existing aliases/routes that are still used, add new aliases alongside them, and update existing teams explicitly. Publish a new default only after the [live model checks](constraints.md#model-smoke-test-before-onboarding) pass with that team's virtual key. If no verified replacement qualifies, retain a working previous route or omit the affected client.

### Verified examples · 2026-11-22

[LiteLLM v1.110.2](https://github.com/BerriAI/litellm/releases/tag/v1.110.2) is the stable baseline. Its bundled map predates GPT-6.2 and Fable 5.2; the Dockerfile pairs it with [upstream catalog revision 18fe30f](https://github.com/BerriAI/litellm/blob/18fe30f31d0b94683efa3b494e8da920f6b02f47/model_prices_and_context_window.json). These public model IDs do not imply access in a particular account:

| Client alias | LiteLLM backend (examples) | Role |
|---|---|---|
| [`claude-opus-5-5`](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-opus-5-5.html) | `bedrock/global.anthropic.claude-opus-5-5` | Opus |
| [`claude-sonnet-5-5`](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-sonnet-5-5.html) | `bedrock/global.anthropic.claude-sonnet-5-5` | Sonnet |
| [`claude-haiku-5-5`](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-haiku-5-5.html) | `bedrock/global.anthropic.claude-haiku-5-5` | Haiku |
| [`claude-fable-5-2`](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-fable-5-2.html) | `bedrock/global.anthropic.claude-fable-5-2` | Optional; account-owner consent for AWS review |
| [`gpt-6.2-sol`](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-6-2-sol.html) | `bedrock_mantle/openai.gpt-6.2-sol` | Standard Codex candidate |
| [`gpt-6.2-astra`](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-6-2-astra.html) | `bedrock_mantle/openai.gpt-6.2-astra` | Higher-cost reasoning candidate |
| [`gpt-6.1-terra`](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-6-1-terra.html), [`gpt-6-luna`](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-6-luna.html) | `bedrock_mantle/openai.gpt-6.1-terra`, `bedrock_mantle/openai.gpt-6-luna` | Optional lower-cost alternatives; qualify each separately |

The `global.` Claude routes illustrate one profile choice. Do not infer a geographic prefix, GPT tier suffix, or fallback from another model's name.

## Third-party

| Dependency | Role | Secret |
|---|---|---|
| **Langfuse v2** (self-hosted) | Trace/prompt observability | Postgres-only deployment; app secrets in Secrets Manager. |

> Web search no longer uses a third-party (Tavily) API key — it is the AWS-managed **AgentCore Web Search Tool** (see core services). Nothing to procure or store.

## Cost levers (order of impact)

1. NAT gateways (1 vs per-AZ).
2. Aurora ACU min (scales to 0.5 in dev).
3. Fargate task size + `desiredCount`.
4. Langfuse on/off.
5. `certMode` — both modes run the public ALB (~$16–22/mo) + the internal Token Service ALB; `acm` adds only the (free) ACM cert. No WAF cost.
