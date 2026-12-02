# Upgrade LiteLLM on an existing gateway

Use this procedure for a proxy version change. Keep the current model aliases, backends, team grants/budgets, keys, secrets and client settings. Adding a model is a [separate change](litellm-admin-guide.md#24-adding-a-new-model-to-an-already-deployed-environment-allowlist-migration). A request to check for updates or prepare a plan ends with the proposed pin, tests and rollback target; it does not deploy anything.

## 1. Compare the running gateway with a stable release

Start in the generated CDK application, with its current `services/litellm/Dockerfile`. The Python 3 checker reads that file, queries the official GitHub release and GHCR, verifies the image index digest against the downloaded bytes, and finds the Linux ARM64 manifest. It requires neither AWS credentials nor Docker.

```sh
python3 scripts/check-litellm-release.py
# To qualify a particular stable patch instead of the latest:
# python3 scripts/check-litellm-release.py --target vX.Y.Z
```

For an older generated app without the helper, run [the copy in this skill](../scripts/check-litellm-release.py) with `--dockerfile /path/to/app/services/litellm/Dockerfile`. For a Dockerfile that gets the version from a build argument, resolve that argument and pass `--current 'vX.Y.Z@sha256:…'` instead. A historical prerelease such as `v1.89.0-rc.1` is accepted as the **source**; candidates must be stable.

| Checker result | Action |
|---|---|
| `up_to_date` | The source already pins this release and digest. If ECS is running the matching build, there is no version update to deploy. |
| `upgrade_available` | Use the exact `base_image` value as the proposed Dockerfile `FROM`. Follow the linked release notes, including intervening releases, for breaking changes and database migrations. |
| `digest_missing` | The source has the same version but only a tag. Verify what is running before proposing the immutable pin. |
| Error | A prerelease candidate, downgrade, moved tag, missing ARM64 image, or unavailable upstream is not a verified upgrade. Keep the current pin. |

Record the **rollback target before editing**: deployed source revision and catalog checksum, ECS task definition revision, and final **gateway ECR repository, tag and digest**. This image includes the callbacks and config; it is different from the upstream base image. For a multi-platform ECR image, record the index and the ARM64 child reported by the running task. Use the deployed account and region. For example:

```sh
aws ecs describe-services --cluster "$CLUSTER" --services "$SERVICE" \
  --query 'services[0].{taskDefinition:taskDefinition,desired:desiredCount,deployments:deployments[].rolloutState}'
aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$RUNNING_TASK_ARN" \
  --query 'tasks[0].containers[].{name:name,image:image,digest:imageDigest}'
```

Take the task ARN from `aws ecs list-tasks --cluster "$CLUSTER" --service-name "$SERVICE"`. Reconcile any mixed revisions or source/deployment drift. Retain the old ECR image and config through the rollback window.

## 2. Change the image and check its model catalog

1. Edit the base `FROM` in `services/litellm/Dockerfile`. Use the checker's tag **and index digest**. Follow the target release's image-signature verification instructions when published. Review the pinned helper dependencies and any changed CLI flags, config keys or callback interfaces against the target release.
2. Check the **unmodified candidate base image’s bundled model map** for every active backend before carrying over the old catalog override. The [offline catalog check](../patterns/litellm-gateway.md#21-dockerfile) works on a pulled base image and on the final gateway image. Check Claude profile-specific pricing and Mantle native Responses routing, `/openai/v1/responses`, and input/output, cache and context-tier prices against Bedrock’s published rates.
3. If the candidate ships all required rows and rates, remove the old catalog `ADD`/checksum/copy stanza but retain `LITELLM_LOCAL_MODEL_COST_MAP=True`. Otherwise, choose a reviewed upstream catalog revision, pin its **full commit SHA**, calculate the file's SHA-256, and update the URL and checksum together. Verify the map path for the new image. An older override can hide fixes in the new release. If an existing route cannot be qualified, hold the upgrade.

For the override path only, set `CATALOG_COMMIT` to that reviewed 40-character commit and hash the exact bytes used by Docker:

```sh
catalog_file=$(mktemp)
curl -fsSL "https://raw.githubusercontent.com/BerriAI/litellm/$CATALOG_COMMIT/model_prices_and_context_window.json" -o "$catalog_file" \
  && python3 -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$catalog_file"
```

Build the candidate with the app’s existing image-build mode. With local Docker:

```sh
docker buildx build --platform linux/arm64 --load -t llmgw-gateway:candidate services/litellm
docker run --rm --network none --entrypoint /app/.venv/bin/python llmgw-gateway:candidate \
  -c 'from importlib.metadata import version; print(version("litellm"))'
docker run --rm --network none --entrypoint litellm llmgw-gateway:candidate --help
```

With **CodeBuild/ECR**, do steps 1 and 2 of [ImageBuildStack](../patterns/cdk-stacks.md#4-1-imagebuildstack-conditional--build-the-litellm-image-in-codebuild-when-local-docker-is-unavailable) now, before staging: deploy only the image-build stack to its own outputs file, start the project named by `ImageBuildProjectName`, wait for `SUCCEEDED`, and verify the exact content-hash tag from `LitellmImageUri` with `aws ecr describe-images`. Record the digest. Leave the running service alone while the candidate is tested.

Check the installed version matches the candidate, the entrypoint's flags exist, and the configured callbacks import. Run the offline catalog check again on this **final** image. Run the repository's [AWS Emulator test](../../evals/aws-emulator.md) with that tag (`sh evals/run-aws-emulator.sh llmgw-gateway:candidate` from the skill checkout). On a CodeBuild-only host, run these Docker checks on an ARM-capable build/test runner using the candidate ECR image. Emulator `GAP` results for current Claude or Mantle cannot qualify those routes on AWS.

## 3. Rehearse database and client compatibility

Follow the target's [upgrade guide](https://docs.litellm.ai/docs/proxy/upgrade_guide) and [database migration guide](https://docs.litellm.ai/docs/proxy/database_migrations). Record an Aurora cluster snapshot or recoverable point in time. Restore an isolated staging copy, retain the same key/salt configuration as appropriate for that copy, and check old **and** candidate versions can read and write keys, teams and spend after migration.

1. **Protect old tasks first.** For releases before v1.104.0 or using the legacy resolver, roll out `DISABLE_SCHEMA_UPDATE=true` to *every* old deployment that can restart on this database while the old schema is still in place. Record this protected task revision for rollback. Keep schema updates disabled on all serving tasks during and after the rollout.
2. **Give the one-off task a writer connection.** The gateway’s normal shell entrypoint constructs `DATABASE_URL` from `DATABASE_USER`, `DATABASE_PASSWORD` and `DATABASE_HOST`, then always starts the server. A migration task that replaces this entrypoint must inject a full writer `DATABASE_URL` via Secrets Manager (database `litellm`, correctly escaped credentials), or use a migration-only wrapper that constructs and requires that URL before invoking the CLI. Point the rehearsal at the **copy's writer**. Do not print the URL.
3. **Rehearse before production.** If present in the candidate’s `--help`, dry-run `litellm --check_migrations_against_existing_data` on the copy. Apply required migrations once per shared DB with the candidate image, a dedicated ECS task definition (`entryPoint: ["litellm"]`, `command: ["--skip_server_startup"]`) and `DISABLE_SCHEMA_UPDATE=false`. Overriding only the ECS command will not replace the image's shell entrypoint. If a future release replaces this flag, use its documented migration command. Verify exit 0 **and** the expected migration entries/schema objects on that writer; an exit without a DB connection proves nothing. Run both app versions on the migrated copy.

In staging, exercise a representative existing scoped key: Claude → GPT → Claude if both are enabled; streaming and the Claude Guardrail; a Codex tool call and follow-up; correct team and nonzero spend for each enabled alias; and denial of an alias outside a restricted team's allowlist. Check key issuance/renewal in the configured auth mode and any enabled MCP/observability integrations. Use the [model smoke test](constraints.md#model-smoke-test-before-onboarding). If the CLI, schema compatibility, request paths, permissions or spend cannot be verified, stop before production.

## 4. Roll out and verify, or recover

After staging passes, repeat any required one-off migration against the production writer and verify its schema before updating the service.

- **Local Docker/CDK asset:** review `npx cdk diff "$LITELLM_STACK"` for the intended task-definition/service changes. A change to the Dockerfile changes the `fromAsset` hash. For an existing gateway with unchanged dependencies, deploy only this stack (example below).
- **CodeBuild/ECR:** diff and deploy only LiteLLMStack referencing the content-hash tag built and verified in step 2. Do not rebuild or overwrite that tag. For both modes, promote the tested artifact; if a separate build produces a different digest, requalify that artifact before production.

```sh
# After staging checks and rollout authorization, in the target account/region:
upgrade_outputs=$(mktemp -d)
npx cdk deploy "$LITELLM_STACK" --exclusively --outputs-file "$upgrade_outputs/litellm.json"
aws ecs wait services-stable --cluster "$CLUSTER" --services "$SERVICE"
```

Use separate output files for *all* subset deploys, including the image-build stack; the canonical `outputs.json` belongs to the full application. Before a rolling production update, ensure spare task/DB capacity, healthy replacements before retiring old tasks, and a drain interval tested with a long stream. A single-task installation without replacement capacity needs a maintenance window or additional capacity. Verify the **new** task revision and image are serving (ECS can also stabilize after an automatic rollback). Repeat the scoped-key checks and compare 5xx, latency, interrupted streams and per-model spend with the pre-upgrade baseline.

**Rollback:** Stop promotion on a failed check. The ECS circuit breaker can recover startup failures; it cannot detect wrong spend or undo a database migration.

- If the previous app passed against the current schema, restore the saved configuration and **built ECR image**, with serving-task schema updates still disabled. For CodeBuild, synthesize from the saved source; check that its previous content-hash tag still resolves to the recorded ECR digest, then deploy only LiteLLMStack **without running CodeBuild**. If the tag moved, or a local CDK asset would be rebuilt, explicitly select the saved digest with `ecs.ContainerImage.fromEcrRepository(repository, previousGatewayDigest)`. Confirm the synthesized image is `repository@sha256:…` and the digest is still present before deploying. Verify the running revision/digest, key issuance, routing and spend.
- If the old app cannot use the migrated schema, stop affected writes and use the rehearsed forward fix or restore to a **separate** Aurora cluster. Reconcile keys and usage written since the snapshot before switching over; do not automatically restore over the live database.

## Updating the reusable skill baseline

After a release is qualified for use as the new reference, update the [reference Dockerfile](../patterns/litellm-gateway.md#21-dockerfile), the dated [release/catalog entry](aws-services.md#select-the-release-and-models), README and dated references in the canonical Claude Code `SKILL.md`. Keep historical test results labelled with the version actually tested. Change CDK routes, team examples and onboarding defaults only if a model migration is also requested. From the solution repository root run `bash scripts/sync-skills.sh llm-gateway-governance-skill` and `bash scripts/sync-skills.sh verify` to update the Codex and Kiro copies.
