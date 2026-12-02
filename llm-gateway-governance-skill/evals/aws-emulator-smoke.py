"""Run inside the gateway image via run-aws-emulator.sh; all AWS calls use loopback."""
import ast
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
import types
import urllib.error
import urllib.request
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.exceptions import ClientError

BASE = "https://127.0.0.1:9297"
REGION = "us-east-1"
STATE = Path("/home/emulator/.aws/emulator/9297")
TEST_KEY = "sk-local-test-only"


def connect():
    for name in list(os.environ):
        if name.startswith("AWS_"):
            del os.environ[name]
    os.environ.update(AWS_REGION=REGION, AWS_DEFAULT_REGION=REGION, AWS_ENDPOINT_URL=BASE,
                      AWS_EC2_METADATA_DISABLED="true", AWS_DISABLE_HOST_PREFIX_INJECTION="true",
                      AWS_CONFIG_FILE=str(STATE / "config"),
                      AWS_SHARED_CREDENTIALS_FILE=str(STATE / "emulator_credentials"),
                      AWS_CA_BUNDLE=str(STATE / "ca.pem"), SSL_CERT_FILE=str(STATE / "ca.pem"),
                      LITELLM_LOCAL_MODEL_COST_MAP="True", AWS_MAX_ATTEMPTS="1")
    for _ in range(60):
        try:
            ctx = ssl.create_default_context(cafile=STATE / "ca.pem")
            with urllib.request.urlopen(BASE + "/__admin/health", context=ctx, timeout=1) as r:
                if r.status == 200:
                    return boto3.client("sts").get_caller_identity()["Account"]
        except (OSError, urllib.error.URLError):
            time.sleep(0.25)
    raise RuntimeError("AWS Emulator did not become ready")


def reference_handler():
    # Assemble Section 1 as instructed by the skill: the auth-aware handler and
    # key factory use the shared helper functions from the legacy excerpt.
    doc = Path("/test/handlers.md").read_text().split("## Section 1: Token Service", 1)[1]
    blocks = re.findall(r"^```python\n(.*?)\n```", doc.split("## Section 1A:", 1)[0], re.S | re.M)
    main, factory, legacy = blocks
    source = main + "\n" + factory
    defined = {n.name for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)}
    for n in ast.parse(legacy).body:
        if isinstance(n, ast.FunctionDef) and n.name not in defined:
            source += "\n" + ast.get_source_segment(legacy, n) + "\n"
    mod = types.ModuleType("reference_token_handler")
    sys.modules[mod.__name__] = mod
    exec(compile(source, "/test/handlers.md", "exec"), mod.__dict__)
    return mod


def test_token_service(account):
    table = boto3.resource("dynamodb").create_table(
        TableName="gateway-cache", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k in ("pk", "sk")])
    table.wait_until_exists()
    secret = boto3.client("secretsmanager").create_secret(Name="gateway-master", SecretString='{"key":"local-master"}')
    endpoint = "http://127.0.0.1:4000"
    boto3.client("ssm").put_parameter(Name="/gateway/url", Type="String", Value=endpoint)
    os.environ.update(CONFIG_TABLE_NAME=table.name, LITELLM_MASTER_KEY_ARN=secret["ARN"],
                      LITELLM_ENDPOINT_SSM="/gateway/url", KEY_DURATION_SECONDS="3600")
    service = reference_handler()
    # Only the upstream LiteLLM admin API is a fixture here. AWS clients run unchanged.
    def admin(method, url, key, body=None):
        assert key == "local-master"
        if (method, url) == ("GET", endpoint + "/team/list"):
            return [{"team_alias": "GatewayTeam", "team_id": "team-fixture"}]
        assert (method, url) == ("POST", endpoint + "/key/generate")
        assert body["team_id"] == "team-fixture" and body["duration"] == "3600s"
        return {"key": TEST_KEY}

    arn = f"arn:aws:sts::{account}:assumed-role/AWSReservedSSO_GatewayTeam_abc/local-user"
    cases = [("org-sso", f"{account}:local-user", {"identity": {"userArn": arn}}),
             ("cognito-native", "local@example.test", {"authorizer": {"claims":
              {"email": "local@example.test", "sub": "fixture", "cognito:groups": ["GatewayTeam"]}}})]
    for mode, user, context in cases:
        service.AUTH_MODE = mode
        with patch.object(service, "_litellm", side_effect=admin):
            result = service.handler({"requestContext": context}, None)
        assert result["statusCode"] == 200 and json.loads(result["body"])["api_key"] == TEST_KEY, mode
        item = table.get_item(Key={"pk": "USER#" + user, "sk": "VIRTUAL_KEY"}, ConsistentRead=True)["Item"]
        assert item["key_alias"] == mode + "-" + user and 0 < int(item["ttl"]) - time.time() < 3600, mode
        with patch.object(service, "_litellm", side_effect=AssertionError("cache miss")):
            cached = service.handler({"requestContext": context}, None)
        assert cached == result, mode
        assert service.handler({}, None)["statusCode"] == 403, mode
    print("PASS token handler: SSM + Secrets Manager + DynamoDB, cache hit, both identity fixtures")


def test_claude():
    bedrock = boto3.client("bedrock")
    runtime = boto3.client("bedrock-runtime")
    pages = bedrock.get_paginator("list_inference_profiles").paginate()
    profiles = {p["inferenceProfileId"] for page in pages for p in page["inferenceProfileSummaries"]}
    profile = "us.anthropic.claude-3-5-sonnet-20241022-v2:0"  # emulator control only
    assert profile in profiles, "Recheck the control profile in this emulator release"
    guard = bedrock.create_guardrail(name="gateway-test", blockedInputMessaging="Blocked input",
        blockedOutputsMessaging="Blocked output", sensitiveInformationPolicyConfig={
            "piiEntitiesConfig": [{"type": "EMAIL", "action": "ANONYMIZE"}]})["guardrailId"]
    ver = bedrock.create_guardrail_version(guardrailIdentifier=guard)["version"]
    result = runtime.apply_guardrail(guardrailIdentifier=guard, guardrailVersion=ver, source="INPUT",
        content=[{"text": {"text": "Contact local@example.com"}}])
    assert result["action"] == "GUARDRAIL_INTERVENED" and "{EMAIL}" in result["outputs"][0]["text"]
    print("PASS Bedrock Guardrail: versioned policy masks an email in the fixture")

    # Run the actual proxy HTTP route with a clearly separate local alias and no Aurora.
    config = {"general_settings": {"master_key": TEST_KEY}, "model_list": [{"model_name": "emulator-claude",
              "litellm_params": {"model": "bedrock/" + profile, "aws_region_name": REGION,
                                 "aws_bedrock_runtime_endpoint": BASE}}]}
    auth = {"Authorization": "Bearer " + TEST_KEY, "Content-Type": "application/json"}
    messages = [{"role": "user", "content": "Reply OK"}]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "config.yaml"
        path.write_text(json.dumps(config))  # JSON is valid YAML.
        proxy = subprocess.Popen(["litellm", "--config", str(path), "--host", "127.0.0.1", "--port", "4000"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if proxy.poll() is not None:
                    raise RuntimeError(f"LiteLLM exited during startup: {proxy.returncode}")
                try:
                    req = urllib.request.Request("http://127.0.0.1:4000/v1/models", headers=auth)
                    with urllib.request.urlopen(req, timeout=1) as r:
                        assert "emulator-claude" in [m["id"] for m in json.load(r)["data"]]
                    break
                except urllib.error.HTTPError:
                    raise
                except OSError:
                    time.sleep(0.2)
            else:
                raise RuntimeError("LiteLLM did not become ready")
            body = json.dumps({"model": "emulator-claude", "max_tokens": 32, "messages": messages}).encode()
            req = urllib.request.Request("http://127.0.0.1:4000/v1/messages", data=body, headers=auth)
            with urllib.request.urlopen(req, timeout=15) as r:
                out = json.load(r)
            assert out["type"] == "message" and any(c.get("text") for c in out["content"])
        finally:
            proxy.terminate()
            try:
                proxy.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proxy.kill()
                proxy.wait()
    print(f"PASS LiteLLM {version('litellm')} /v1/messages → emulated Bedrock Runtime ({profile}; synthetic response)")
    for suffix in ("opus-5-5", "sonnet-5-5", "haiku-5-5", "fable-5-2"):
        model = f"global.anthropic.claude-{suffix}"
        try:
            reply = runtime.invoke_model(modelId=model, contentType="application/json", accept="application/json",
                body=json.dumps({"anthropic_version": "bedrock-2023-05-31", "max_tokens": 32, "messages": messages}))
        except ClientError as e:
            err = e.response["Error"]
            if err["Code"] != "ValidationException" or "model identifier is invalid" not in err["Message"]:
                raise
            assert model not in profiles, f"Emulator advertised but rejected {model}"
            print(f"GAP  {model}: absent from emulator profiles; InvokeModel rejects the ID")
        else:
            assert json.load(reply["body"])["content"]
            print(f"LOCAL {model}: emulator accepts this ID; no real inference")


def probe_mantle():
    # Use the real service name for dispatch; TLS connects only to 127.0.0.1.
    creds = boto3.Session().get_credentials().get_frozen_credentials()
    probes = [("/v1/models", None)] + [("/openai/v1/responses", {"model": "openai.gpt-6.2-" + role,
              "input": "Reply OK", "max_output_tokens": 32}) for role in ("sol", "astra")]
    for path, payload in probes:
        body = json.dumps(payload).encode() if payload else None
        req = AWSRequest(method="POST" if payload else "GET", url=BASE + path, data=body,
                         headers={"Host": "bedrock-mantle.us-east-1.api.aws", "Content-Type": "application/json"})
        SigV4Auth(creds, "bedrock-mantle", REGION).add_auth(req)
        wire = urllib.request.Request(req.url, data=body, headers=dict(req.headers), method=req.method)
        label = payload["model"] if payload else "catalog"
        try:
            with urllib.request.urlopen(wire, timeout=5) as r:
                result = json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 404 or json.load(e).get("__type") != "UnknownService":
                raise
            print(f"GAP  Mantle {label} {path}: 404 UnknownService")
        else:
            assert ("output" if payload else "data") in result
            print(f"LOCAL Mantle {label}: emulator API responded; verify the Bearer route on AWS")


if __name__ == "__main__":
    account = connect()
    test_token_service(account)
    test_claude()
    probe_mantle()
