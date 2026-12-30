"""Rotate AIive Compose images on the host. Dry-run unless --apply is supplied."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

# Only automatically generated version tags, never latest or custom pins.
VERSION = re.compile(r"(?:(?:rollback|staged|pending)-)?[a-f0-9]{7,40}(?:-\d+)?")
GRACE = timedelta(days=1)


def docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True).strip()


def inventory(kind: str, *filters: str) -> list[dict]:
    ids = sorted(set(docker(kind, "ls", "-aq", "--no-trunc", *filters).split()))
    return json.loads(docker(kind, "inspect", *ids)) if ids else []


def labels(obj: dict) -> dict:
    return obj["Config"].get("Labels") or {}


def plan(repo: str, images: list[dict], active: str, used: set[str], now: datetime):
    """Pin the last healthy deployment before moving the current tag."""
    current, previous = f"{repo}:deploy-current", f"{repo}:deploy-previous"
    tags = {tag: img["Id"] for img in images for tag in img["RepoTags"] or []}
    if active not in {img["Id"] for img in images}:
        return
    old = tags.get(current)
    rollback = old if old and old != active else tags.get(previous)
    if not rollback:
        # Bootstrap from legacy deployments, which tagged the previous release by SHA.
        candidates = [img for img in images if img["Id"] != active and any(
            tag.startswith(f"{repo}:rollback-") for tag in img["RepoTags"] or [])]
        if candidates:
            rollback = max(candidates, key=lambda img: img["Created"])["Id"]
    if rollback and tags.get(previous) != rollback:
        yield ("tag", rollback, previous)
    if old != active:
        yield ("tag", active, current)

    protected = used | {active, rollback}
    for img in images:
        image_id = img["Id"]
        if image_id in protected or datetime.fromisoformat(img["Created"]) > now - GRACE:
            continue
        refs = img["RepoTags"] or []
        if all(ref.startswith(repo + ":") and VERSION.fullmatch(ref.split(":")[1]) for ref in refs):
            for ref in refs or [image_id]:
                yield ("remove", image_id, ref)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--project", default="aiive")
    parser.add_argument("--cache", action="store_true", help="also reclaim old host build cache under pressure")
    args = parser.parse_args()
    root = docker("info", "--format", "{{.DockerRootDir}}")
    before = shutil.disk_usage(root).free
    containers = inventory("container")
    used = {c["Image"] for c in containers}  # includes stopped containers
    project = "com.docker.compose.project"
    service = "com.docker.compose.service"
    images = inventory("image", "--filter", f"label={project}={args.project}")
    for name in ("backend", "frontend"):
        live = [c for c in containers if labels(c).get(project) == args.project
                and labels(c).get(service) == name and c["State"]["Running"]]
        if len(live) != 1 or live[0]["State"].get("Health", {}).get("Status", "healthy") != "healthy":
            print(f"Skipping {name}: no single healthy deployment")
            continue
        owned = [img for img in images if labels(img).get(service) == name]
        for action, image_id, ref in plan(f"{args.project}-{name}", owned, live[0]["Image"],
                                          used, datetime.now(timezone.utc)):
            print(action, ref, image_id[:19], flush=True)
            if not args.apply:
                continue
            if action == "tag":
                docker("image", "tag", image_id, ref)
            elif docker("image", "inspect", "--format", "{{.Id}}", ref) == image_id:
                docker("image", "rm", "--no-prune", ref)

    reserve = int(os.environ.get("AIIVE_DEVELOPMENT_RESERVE_GIB", "6"))
    if args.cache and shutil.disk_usage(root).free < reserve * 1024**3:
        print(f"BuildKit: reclaim unused cache older than 24h, target {reserve} GiB free")
        if args.apply:
            result = docker("buildx", "prune", "--force", "--filter", "until=24h", "--min-free-space", str(reserve * 1024**3))
            print(result.splitlines()[-1] if result else "No eligible cache")
    after = shutil.disk_usage(root).free
    print(f"Docker disk free: {before / 1024**3:.2f} -> {after / 1024**3:.2f} GiB")


if __name__ == "__main__":
    main()
