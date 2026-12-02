"""Report the verified LiteLLM base-image pin for an upgrade. No AWS calls or file writes."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.request import Request, urlopen

IMAGE = "ghcr.io/berriai/litellm"
RELEASES = "https://api.github.com/repos/BerriAI/litellm/releases"
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
TAG = r"v[0-9]+\.[0-9]+\.[0-9]+"
SOURCE_TAG = TAG + r"(?:-(?:alpha|beta|rc|dev)(?:[.-]?[0-9]+)?)?"
DIGEST = r"sha256:[a-f0-9]{64}"


def fetch(url, **headers):
    with urlopen(Request(url, headers={"User-Agent": "llm-gateway-release-check", **headers}), timeout=20) as r:
        return r.read(), r.headers


def dockerfile_pin(path):
    pattern = r"^\s*FROM[ \t]+(?:--platform=\S+[ \t]+)?" + re.escape(IMAGE) + r":(\S+)"
    pins = set(re.findall(pattern, path.read_text(encoding="utf-8"), re.I | re.M))
    if len(pins) != 1:
        raise ValueError("Cannot identify one literal LiteLLM FROM; verify its build arguments and pass --current")
    return pins.pop()


def check(current, target):
    old, _, old_digest = current.partition("@")
    if not re.fullmatch(SOURCE_TAG, old) or ("@" in current and not re.fullmatch(DIGEST, old_digest)):
        raise ValueError("Invalid current release tag or sha256 pin (expected e.g. v1.110.2 or v1.89.0-rc.1)")
    if target is not None and not re.fullmatch(TAG, target):
        raise ValueError("--target must be a plain stable vX.Y.Z tag")
    release = json.loads(fetch(RELEASES + ("/tags/" + target if target else "/latest"))[0])
    tag = release["tag_name"]
    if (release["draft"] is not False or release["prerelease"] is not False or not re.fullmatch(TAG, tag)
            or (target is not None and tag != target)):
        raise ValueError("GitHub did not return the requested stable release")
    if tuple(map(int, tag[1:].split("."))) < tuple(map(int, old[1:].split("-", 1)[0].split("."))):
        raise ValueError(f"{tag} is older than {old}; use the rollback procedure for a downgrade")

    token = json.loads(fetch("https://ghcr.io/token?service=ghcr.io&scope=repository:berriai/litellm:pull")[0])["token"]
    raw, headers = fetch("https://ghcr.io/v2/berriai/litellm/manifests/" + tag,
                         Authorization="Bearer " + token, Accept=", ".join(INDEX_TYPES))
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    if digest != headers.get("Docker-Content-Digest"):
        raise ValueError("Registry digest does not match the downloaded index")
    index = json.loads(raw)
    if index.get("mediaType") not in INDEX_TYPES:
        raise ValueError("Expected a multi-platform image index")
    arm = [m["digest"] for m in index["manifests"] if m.get("platform", {}).get("os") == "linux"
           and m["platform"].get("architecture") == "arm64" and re.fullmatch(DIGEST, m["digest"])]
    if not arm:
        raise ValueError("No linux/arm64 image in this release")
    if tag == old and old_digest and old_digest != digest:
        raise ValueError(f"The registry digest changed for the same tag {tag}; keep the existing pin and investigate")
    status = "upgrade_available" if tag != old else ("up_to_date" if old_digest else "digest_missing")
    return {"status": status, "current": current, "candidate": tag, "release_notes": release["html_url"],
            "base_image": f"{IMAGE}:{tag}@{digest}", "linux_arm64_manifests": arm}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dockerfile", type=Path, help="default: services/litellm/Dockerfile in the generated app")
    group.add_argument("--current", help="known source tag, optionally @sha256:...; historical RCs are accepted")
    parser.add_argument("--target", help="specific stable tag; defaults to GitHub's latest stable release")
    args = parser.parse_args()
    try:
        current = args.current if args.current is not None else dockerfile_pin(args.dockerfile or Path("services/litellm/Dockerfile"))
        print(json.dumps(check(current, args.target), indent=2))
    except (ValueError, KeyError, OSError, TypeError) as exc:
        sys.exit(f"Cannot verify LiteLLM release: {exc}")


if __name__ == "__main__":
    main()
