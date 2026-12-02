#!/usr/bin/env python3
"""gen-onboarding.py — generate post-deploy onboarding HTML from cdk outputs.

Emitted into the generated CDK app as `scripts/gen-onboarding.py`. Produces two
self-contained HTML docs from the token-ized templates in `templates/onboarding/`:
  - developer-setup.html   (SHAREABLE: Claude Code / Codex setup only, NO secrets)
  - admin-onboarding.html  (OPERATOR-ONLY: real values incl. secrets, password-change, offboarding)
Also produces developer-bundle.zip: the developer guide, client scripts, and
a public outputs.json carrying only endpoint/SSO fields and the selected aliases.

Inputs: outputs.json (from `cdk deploy --outputs-file`) + config/dev.json.
The admin doc embeds the LiteLLM master key (config.litellm.masterKey) and, with
--fetch-secrets, the Langfuse admin secret from AWS Secrets Manager. The admin file is
written 0600 with a "do not share/commit" banner — add it to .gitignore.

Usage:
  python scripts/gen-onboarding.py --outputs outputs.json --config config/dev.json \
      --templates templates/onboarding --out-dir onboarding [--fetch-secrets]
"""
import argparse, json, os, re, stat, subprocess, sys, zipfile
from html import escape
from pathlib import Path

from onboarding_models import audience_sso_role, claude_model_fields, selected_aliases


def flatten_outputs(o):
    flat = {}
    for _stack, kv in (o or {}).items():
        if isinstance(kv, dict):
            flat.update(kv)
    return flat


def pick(d, *keys, default=""):
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return default


def strip_conditionals(html, active):
    """Keep <!--IF cond-->..<!--ENDIF--> only when `cond` is in `active`."""
    def repl(m):
        return m.group(2) if m.group(1).strip() in active else ""
    rendered = re.sub(r"<!--IF ([^>]+)-->(.*?)<!--ENDIF-->", repl, html, flags=re.S)
    return re.sub(r"^[ \t]+$", "", rendered, flags=re.M)


def fill(html, tokens):
    # Values are text, never a second template pass or markup.
    return re.sub(r"{{([A-Z_]+)}}", lambda m: escape(str(tokens[m[1]]), quote=False), html)


def build_tokens(flat, config, fetch_secrets=False):
    """Token dict + active-conditional set from flattened cdk outputs + config.
    Shared by main() and docs/onboarding-preview/regen-preview.py (which feeds
    sample values and showcases the auth/certificate alternatives)."""
    litellm = config.get("litellm", {})
    lf = config.get("langfuse", {})
    aliases = selected_aliases(litellm.get("modelAliases"))
    claude = claude_model_fields(aliases)

    auth_mode = config.get("authMode", "org-sso")
    cert_mode = litellm.get("certMode", "acm")
    region = config.get("awsRegion") or os.environ.get("AWS_REGION", "us-east-1")

    # Gateway URL: prefer an explicit output; fall back to ALB DNS (http mode serves plain HTTP).
    gateway_url = pick(flat, "GatewayUrl", "LiteLlmUrl")
    if not gateway_url:
        alb = pick(flat, "AlbDns", "PublicAlbDns")
        scheme = "http" if cert_mode == "http" else "https"
        if not alb:
            raise ValueError("outputs.json is missing GatewayUrl/AlbDns")
        gateway_url = "%s://%s" % (scheme, alb)

    langfuse_url = pick(flat, "LangfuseUrl", "LangfuseCfDomain")
    langfuse_on = bool(langfuse_url) or bool(config.get("enableLangfuse"))

    langfuse_pw = lf.get("adminPassword", "(Secrets Manager 참조)")
    langfuse_secret = pick(flat, "LangfuseAdminSecretArn", default="%s-langfuse-admin" % config.get("projectPrefix", "llmgw"))
    if fetch_secrets and langfuse_on:
        try:
            import boto3
            sm = boto3.client("secretsmanager", region_name=region)
            val = json.loads(sm.get_secret_value(SecretId=langfuse_secret)["SecretString"])
            langfuse_pw = val.get("password", langfuse_pw)
        except Exception as e:  # noqa: BLE001
            print("WARN: could not fetch Langfuse secret: %s" % e, file=sys.stderr)

    # POSIX commands (the .sh launchers / files written by `gateway_auth.py setup`).
    token_cmd = litellm.get("helperPath", "./scripts/get-gateway-token.sh")
    mcp_headers_cmd = "~/.llm-gateway/get-mcp-headers.sh"  # written by setup (POSIX)
    # Windows commands — no bash: the doc must show the python form against the
    # ~/.llm-gateway copy that `setup` installs for MCP and use the native
    # PowerShell launcher for command-line checks.
    token_cmd_win = litellm.get("helperPathWindows", r".\scripts\get-gateway-token.ps1")
    mcp_headers_cmd_win = r'py -3 "%USERPROFILE%\.llm-gateway\gateway_auth.py" mcp-headers'
    claude_settings = {}
    if claude:
        env = {"ANTHROPIC_BASE_URL": gateway_url, **claude["env"]}
        if auth_mode == "org-sso":
            env["AWS_PROFILE"] = "llm-gateway"
        claude_settings = {"env": env, "availableModels": claude["availableModels"],
                           "apiKeyHelper": "<absolute bundle path>/scripts/get-gateway-token.sh",
                           "permissions": {"deny": ["WebSearch"]}}

    tokens = {
        "GATEWAY_URL": gateway_url,
        "ADMIN_UI_URL": pick(flat, "AdminUiUrl", default=gateway_url + "/ui/"),
        "TOKEN_SERVICE_URL": pick(flat, "TokenServiceUrl"),
        # ObservabilityStack outputs (usage dashboard). '(disabled)' when dashboardEnabled=false.
        "DASHBOARD_URL": pick(flat, "DashboardUrl",
                              default="(CloudWatch console → Dashboards → %s)" % pick(flat, "DashboardName", default="disabled")),
        "LANGFUSE_URL": langfuse_url or "(비활성)",
        "REGION": region, "AUTH_MODE": auth_mode, "CERT_MODE": cert_mode,
        "REFRESH_DAYS": config.get("cognitoNative", {}).get("refreshTokenValidityDays", 30),
        "CLIENTS": " / ".join(name for name, on in (("Claude Code", claude), ("Codex", "gpt" in aliases)) if on),
        "MODEL_LIST": ", ".join(dict.fromkeys(aliases.values())),
        "CLAUDE_SETTINGS": json.dumps(claude_settings, ensure_ascii=False, indent=2),
        "GPT": aliases.get("gpt", ""),
        "GPT_TOML": json.dumps(aliases.get("gpt"), ensure_ascii=False),
        "TOKEN_CMD": token_cmd,
        "TOKEN_CMD_WIN": token_cmd_win,
        "MCP_HEADERS_CMD": mcp_headers_cmd, "MCP_HEADERS_CMD_WIN": json.dumps(mcp_headers_cmd_win),
        "COGNITO_POOL_ID": pick(flat, "CognitoUserPoolId"),
        "COGNITO_CLIENT_ID": pick(flat, "CognitoAppClientId"),
        "COGNITO_HOSTED_UI": pick(flat, "CognitoHostedUiDomain"),
        "COGNITO_ISSUER": pick(flat, "CognitoIssuer"),
        "TEAM_GROUP_PREFIX": pick(flat, "CognitoTeamGroupPrefix", default="llmgw-"),
        "SSO_START_URL": pick(flat, "SsoStartUrl"), "SSO_ACCOUNT_ID": pick(flat, "SsoAccountId"),
        "SSO_ROLE_NAME": audience_sso_role(config, flat),
        "MASTER_KEY": litellm.get("masterKey", "(config.litellm.masterKey 참조)"),
        "MASTER_KEY_SECRET": pick(flat, "MasterKeySecretArn", default="%s-litellm-admin-key" % config.get("projectPrefix", "llmgw")),
        "LANGFUSE_ADMIN_EMAIL": lf.get("adminEmail", "admin@example.com"),
        "LANGFUSE_ADMIN_PW": langfuse_pw, "LANGFUSE_SECRET": langfuse_secret,
        "ECS_CLUSTER": pick(flat, "EcsCluster", default="%s-litellm" % config.get("projectPrefix", "llmgw")),
        "ECS_SERVICE": pick(flat, "EcsService", default="litellm"),
        "EXAMPLE_TEAM": pick(flat, "CognitoTeamGroupPrefix", default="llmgw-") + "team1",
    }
    active = {"authMode=%s" % auth_mode, "certMode=%s" % cert_mode}
    if langfuse_on:
        active.add("langfuse=on")
    if claude:
        active.add("client=claude")
    if "gpt" in aliases:
        active.add("client=codex")
    return tokens, active


def write_developer_bundle(out, scripts, flat, config, tokens):
    # Allowlist both files and output fields; the deploy directory and dev.json
    # may contain the master key, Langfuse credentials, or unrelated stack secrets.
    cognito = config.get("authMode") == "cognito-native"
    if not cognito:
        flat = {**flat, "SsoRoleName": tokens["SSO_ROLE_NAME"]}  # same audience as both guides
    fields = (("CognitoAppClientId", "CognitoHostedUiDomain") if cognito
              else ("SsoStartUrl", "SsoAccountId", "SsoRoleName"))
    required = ("TokenServiceUrl", *fields)
    missing = [k for k in required if not flat.get(k)]
    if missing:
        raise ValueError("incomplete client outputs: " + ", ".join(missing))
    public = {k: flat[k] for k in required}
    if not cognito and flat.get("SsoRegion"):
        public["SsoRegion"] = flat["SsoRegion"]
    public.update(GatewayUrl=tokens["GATEWAY_URL"], ModelAliases=selected_aliases(config["litellm"].get("modelAliases")))

    launchers = ["setup-developer", "get-gateway-token", "healthcheck"] + (["llmgw-login"] if cognito else [])
    names = ["gateway_auth.py", "onboarding_models.py", *(f"{s}.{ext}" for s in launchers for ext in ("sh", "ps1"))]
    files = {f"scripts/{name}": (scripts / name).read_bytes() for name in names}
    files["outputs.json"] = json.dumps({"DeveloperOnboarding": public}, indent=2).encode()
    files["developer-setup.html"] = (out / "developer-setup.html").read_bytes()
    bundle = out / "developer-bundle.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        for name, data in files.items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3  # preserve executable POSIX launchers, even when packaged on Windows
            info.external_attr = (stat.S_IFREG | (0o755 if name.endswith(".sh") else 0o644)) << 16
            archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
    print("wrote %s (share this archive with the team)" % bundle)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outputs", default="outputs.json")
    ap.add_argument("--config", default="config/dev.json")
    ap.add_argument("--templates", default="templates/onboarding")
    ap.add_argument("--scripts-dir", default="scripts", help="generated client core and launchers to include")
    ap.add_argument("--out-dir", default="onboarding")
    ap.add_argument("--fetch-secrets", action="store_true",
                    help="pull the Langfuse admin secret value from AWS Secrets Manager (needs AWS creds)")
    args = ap.parse_args()

    flat = flatten_outputs(json.loads(Path(args.outputs).read_text()))
    config = json.loads(Path(args.config).read_text())
    tokens, active = build_tokens(flat, config, fetch_secrets=args.fetch_secrets)

    tdir = Path(args.templates)
    out = Path(args.out_dir); out.mkdir(parents=True, exist_ok=True)

    for name, secret in (("developer-setup", False), ("admin-onboarding", True)):
        html = (tdir / ("%s.html.tmpl" % name)).read_text(encoding="utf-8")
        fields = tokens if secret else {k: v for k, v in tokens.items()
                                        if k not in ("MASTER_KEY", "LANGFUSE_ADMIN_PW")}
        html = fill(strip_conditionals(html, active), fields)
        dst = out / ("%s.html" % name)
        dst.write_text(html, encoding="utf-8")
        if secret:
            os.chmod(dst, stat.S_IRUSR | stat.S_IWUSR)  # 0600 (POSIX)
            if os.name == "nt":
                # chmod is a NO-OP on Windows (read-only flag only) — enforce
                # user-only access via icacls instead (best-effort).
                try:
                    user = os.environ.get("USERNAME", "")
                    if user:
                        subprocess.run(["icacls", str(dst), "/inheritance:r",
                                        "/grant:r", "%s:F" % user],
                                       capture_output=True, check=False)
                except Exception as e:  # noqa: BLE001
                    print("WARN: could not restrict Windows ACL on %s: %s" % (dst, e), file=sys.stderr)
            print("⚠  %s contains REAL admin secrets (master key, Langfuse pw)." % dst)
            print("   Do NOT commit or share broadly. Add it to .gitignore.")
        print("wrote %s" % dst)
    write_developer_bundle(out, Path(args.scripts_dir), flat, config, tokens)


if __name__ == "__main__":
    main()
