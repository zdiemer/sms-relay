"""Preflight every destination before the first push. Only 404 means unused."""
import argparse
import http.client
import json
import os
from pathlib import Path
import re

import yaml

ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])


def check(image, version, force):
    repo, _, tag = image.rpartition(":")
    host, _, path = repo.partition("/")
    if not re.fullmatch(r"[a-z0-9.-]+(?::[0-9]+)?", host) or not re.fullmatch(
        r"[a-z0-9._-]+(?:/[a-z0-9._-]+)*", path
    ) or not re.fullmatch(r"[\w][\w.-]{0,127}", tag, re.ASCII):
        raise SystemExit(f"Invalid image: {image}")
    if tag != version:
        raise SystemExit(f"{image} disagrees with Chart.yaml appVersion {version}")
    if force:
        return
    config = Path(os.getenv("DOCKER_CONFIG", Path.home() / ".docker")) / "config.json"
    auths = json.loads(config.read_text()).get("auths", {}) if config.exists() else {}
    auth = auths.get(host, {}).get("auth")
    headers = {"Accept": ACCEPT}
    if auth:
        headers["Authorization"] = "Basic " + auth
    conn = http.client.HTTPSConnection(host, timeout=15)
    try:
        conn.request("HEAD", f"/v2/{path}/manifests/{tag}", headers=headers)
        status = conn.getresponse().status
    finally:
        conn.close()
    if status == 200:
        raise SystemExit(f"{image} already exists. Bump the tag or explicitly use --force.")
    if status != 404:
        raise SystemExit(f"Cannot verify {image} (HTTP {status}). Check registry access.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="skip registry checks only")
    parser.add_argument("chart", type=Path)
    parser.add_argument("images", nargs="+")
    args = parser.parse_args()
    version = str(yaml.safe_load((args.chart / "Chart.yaml").read_text())["appVersion"])
    for image in args.images:
        check(image, version, args.force)
