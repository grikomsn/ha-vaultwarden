"""Move the app to the newest Vaultwarden release it can safely take.

Run by .github/workflows/sync-vaultwarden.yaml (see RELEASING.md). Standard
library only. It:

  1. lists Vaultwarden's GitHub releases newer than the tag in the Dockerfile,
     keeping those whose multi-arch image (amd64 + arm64) is on Docker Hub;
  2. rewrites the Dockerfile `FROM` (tag and index digest, computed from the
     manifest bytes), `version` in config.yaml, the version in README.md and a
     new CHANGELOG section;
  3. decides whether a person has to look first: a new major version, or
     anything the packaging leans on changed upstream (the image's entrypoint,
     CMD, environment, user, working directory, ports or volumes, the commands
     in docker/start.sh, which run.sh execs, or an environment variable run.sh
     sets that left .env.template).

Outputs (to $GITHUB_OUTPUT when set): `version` (empty when already
current), `review` (true/false). The pull request body goes to --body-file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

UPSTREAM = "dani-garcia/vaultwarden"
IMAGE = "docker.io/vaultwarden/server"
APP = "vaultwarden"
DOCKERFILE = Path(f"{APP}/Dockerfile")
CONFIG = Path(f"{APP}/config.yaml")
CHANGELOG = Path(f"{APP}/CHANGELOG.md")
README = Path("README.md")

FROM_RE = re.compile(
    r"^FROM docker\.io/vaultwarden/server:(?P<tag>\d+\.\d+\.\d+)-alpine"
    r"@(?P<digest>sha256:[0-9a-f]{64})$",
    re.M,
)
VERSION_RE = re.compile(r'^version: "[^"]*"$', re.M)
README_RE = re.compile(
    r"(\| \[Vaultwarden\]\(vaultwarden/\) \| Vaultwarden )\d+\.\d+\.\d+( with built-in)"
)
TAG_RE = re.compile(r"^(\d+\.\d+\.\d+)$")
# Release notes say "the bundled web vault is now v2026.10.1" when it moves.
WEB_VAULT_RE = re.compile(r"web[- ]vault is now v?(\d{4}\.\d+\.\d+)", re.I)

INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json"
)
MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json, "
    "application/vnd.docker.distribution.manifest.v2+json"
)
# What run.sh, the Dockerfile and the smoke test depend on in the upstream
# image's configuration (RELEASING.md, "The packaging leans on ...").
CONFIG_KEYS = ("Entrypoint", "Cmd", "Env", "User", "WorkingDir", "ExposedPorts", "Volumes")
# The variables run.sh sets, which upstream's .env.template documents. A
# rename upstream would silently stop the app's options from taking effect.
RUN_ENV = (
    "DOMAIN",
    "DATA_FOLDER",
    "ROCKET_PORT",
    "IP_HEADER",
    "IP_HEADER_TRUSTED_PROXIES",
    "LOG_LEVEL",
    "SIGNUPS_ALLOWED",
    "ADMIN_TOKEN",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_SECURITY",
    "SMTP_FROM",
    "SMTP_FROM_NAME",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "PUSH_ENABLED",
    "PUSH_INSTALLATION_ID",
    "PUSH_INSTALLATION_KEY",
    "PUSH_RELAY_URI",
    "PUSH_IDENTITY_URI",
)


def key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def http(url: str, headers: dict[str, str] | None = None) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "ha-vaultwarden-sync", **(headers or {})})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def github(path: str) -> object:
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = http(f"https://api.github.com/{path}", headers)
    return json.loads(body)


class Registry:
    def __init__(self) -> None:
        body = http(
            "https://auth.docker.io/token"
            "?service=registry.docker.io&scope=repository:vaultwarden/server:pull"
        )
        self.auth = {"Authorization": f"Bearer {json.loads(body)['token']}"}

    def get(self, path: str, accept: str | None = None) -> tuple[dict, str]:
        """The JSON at `path` and the sha256 digest of its exact bytes."""
        headers = dict(self.auth)
        if accept:
            headers["Accept"] = accept
        body = http(f"https://registry-1.docker.io/v2/vaultwarden/server/{path}", headers)
        return json.loads(body), f"sha256:{hashlib.sha256(body).hexdigest()}"

    def index(self, version: str) -> tuple[str, dict] | None:
        """(digest, index) of a multi-arch tag with amd64 and arm64, else None."""
        try:
            index, digest = self.get(f"manifests/{version}-alpine", INDEX_TYPES)
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            raise
        arches = {m.get("platform", {}).get("architecture") for m in index.get("manifests", [])}
        if not {"amd64", "arm64"} <= arches:
            return None
        return digest, index

    def runtime_config(self, index: dict) -> dict:
        amd64 = next(m for m in index["manifests"] if m["platform"]["architecture"] == "amd64")
        manifest, _ = self.get(f"manifests/{amd64['digest']}", MANIFEST_TYPES)
        blob, _ = self.get(f"blobs/{manifest['config']['digest']}")
        config = blob.get("config", {})
        return {k: config.get(k) for k in CONFIG_KEYS}


def start_script(version: str) -> list[str] | None:
    """docker/start.sh at a tag, without comments and blank lines."""
    try:
        body = http(f"https://raw.githubusercontent.com/{UPSTREAM}/{version}/docker/start.sh")
    except urllib.error.HTTPError:
        return None
    return [
        line.strip()
        for line in body.decode().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def env_template(version: str) -> str | None:
    """Upstream's .env.template at a tag."""
    try:
        return http(f"https://raw.githubusercontent.com/{UPSTREAM}/{version}/.env.template").decode()
    except urllib.error.HTTPError:
        return None


def web_vault(releases: dict[str, dict], shipped: list[str]) -> str | None:
    """The bundled web vault version, from the newest release note that says."""
    for version in reversed(shipped):
        match = WEB_VAULT_RE.search(releases[version].get("body") or "")
        if match:
            return match.group(1)
    return None


def write_output(**values: str) -> None:
    for name, value in values.items():
        print(f"{name}={value}")
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as out:
            for name, value in values.items():
                out.write(f"{name}={value}\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--body-file", default="sync-body.md")
    args = parser.parse_args()

    dockerfile = DOCKERFILE.read_text()
    current = FROM_RE.search(dockerfile)
    if current is None:
        print(f"::error file={DOCKERFILE}::No pinned `FROM {IMAGE}:<x.y.z>-alpine@sha256:...` line.")
        return 1
    tag = current.group("tag")

    releases = {}
    for page in range(1, 11):
        batch = github(f"repos/{UPSTREAM}/releases?per_page=100&page={page}")
        for release in batch:
            match = TAG_RE.match(release["tag_name"])
            if match and not release["draft"] and not release["prerelease"]:
                releases[match.group(1)] = release
        if len(batch) < 100:
            break
    if tag not in releases:
        print(f"::warning::Vaultwarden {tag} has no GitHub release.")

    newer = sorted((v for v in releases if key(v) > key(tag)), key=key)
    if not newer:
        print(f"Vaultwarden {tag} is the newest release.")
        write_output(version="", review="false")
        return 0

    registry = Registry()
    target = digest = target_index = None
    for version in reversed(newer):
        found = registry.index(version)
        if found is None:
            print(f"{version}: no multi-arch image on Docker Hub yet, skipped.")
            continue
        target, (digest, target_index) = version, found
        break
    if target is None:
        print(f"No release newer than {tag} has a published image yet.")
        write_output(version="", review="false")
        return 0

    # Does a person have to look before it ships?
    reasons = []
    if key(target)[0] != key(tag)[0]:
        reasons.append(
            f"This is a new major version ({tag} → {target}): read the release notes "
            "for breaking configuration changes."
        )
    old_index = registry.index(tag)
    if old_index is None:
        reasons.append(f"The image for {tag} is gone, so its configuration could not be compared.")
    else:
        old_config = registry.runtime_config(old_index[1])
        new_config = registry.runtime_config(target_index)
        for name in CONFIG_KEYS:
            if old_config[name] != new_config[name]:
                reasons.append(
                    f"The image's `{name}` changed: `{json.dumps(old_config[name])}` → "
                    f"`{json.dumps(new_config[name])}`."
                )
    old_start, new_start = start_script(tag), start_script(target)
    if old_start is None or new_start is None:
        reasons.append("`docker/start.sh` could not be read at both tags.")
    elif old_start != new_start:
        reasons.append(
            "`docker/start.sh` changed "
            f"([diff](https://github.com/{UPSTREAM}/compare/{tag}...{target})): "
            "check whether run.sh still hands over correctly."
        )
    old_env, new_env = env_template(tag), env_template(target)
    if old_env is None or new_env is None:
        reasons.append("`.env.template` could not be read at both tags.")
    else:
        gone = [
            name
            for name in RUN_ENV
            if re.search(rf"^#? *{name}=", old_env, re.M)
            and not re.search(rf"^#? *{name}=", new_env, re.M)
        ]
        if gone:
            reasons.append(
                "`run.sh` sets " + ", ".join(f"`{name}`" for name in gone)
                + ", which the upstream `.env.template` no longer lists: check whether "
                "the variable was renamed."
            )

    # Rewrite the files.
    DOCKERFILE.write_text(
        FROM_RE.sub(f"FROM {IMAGE}:{target}-alpine@{digest}", dockerfile, count=1)
    )
    CONFIG.write_text(VERSION_RE.sub(f'version: "{target}"', CONFIG.read_text(), count=1))
    readme = README.read_text()
    if README_RE.search(readme):
        README.write_text(README_RE.sub(rf"\g<1>{target}\g<2>", readme, count=1))
    else:
        print(f"::warning file={README}::No version row for Vaultwarden found; left unchanged.")

    shipped = [v for v in newer if key(v) <= key(target)]
    links = ", ".join(f"[{v}](https://github.com/{UPSTREAM}/releases/tag/{v})" for v in shipped)
    wv = web_vault(releases, shipped)
    based = f"Vaultwarden {target}" + (f" (web vault {wv})" if wv else "")
    section = f"## {target}\n\n- Based on {based}, Alpine image. Release notes: {links}.\n"
    changelog = CHANGELOG.read_text()
    if not re.search(rf"^## {re.escape(target)}\s*$", changelog, re.M):
        head, sep, rest = changelog.partition("\n## ")
        changelog = f"{head.rstrip()}\n\n{section}\n{sep.lstrip()}{rest}" if sep else f"{changelog.rstrip()}\n\n{section}"
        CHANGELOG.write_text(changelog)

    body = [
        f"Vaultwarden {tag} → **{target}** ({IMAGE}:{target}-alpine@`{digest}`).",
        "",
        "Release notes: " + links,
        "",
    ]
    if reasons:
        body += ["### Needs a look before merging", ""] + [f"- {r}" for r in reasons]
        body += ["", "See RELEASING.md for what the packaging depends on. Merge by hand once checked."]
    else:
        body += [
            "The image's entrypoint, CMD, environment, user and ports, the commands in "
            "`docker/start.sh` and the variables `run.sh` sets are unchanged, so this merges "
            "itself once CI (including the smoke test) passes."
        ]
    run = os.environ.get("GITHUB_RUN_ID")
    if run:
        repo = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
        body += ["", f"_Opened by the [Sync Vaultwarden]({repo}/actions/runs/{run}) workflow._"]
    Path(args.body_file).write_text("\n".join(body) + "\n")

    write_output(version=target, review="true" if reasons else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
