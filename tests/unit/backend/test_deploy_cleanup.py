"""Deployment retention policy, no Docker daemon required."""
from datetime import datetime, timedelta, timezone

from scripts.deploy.cleanup import plan


NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)
REPO = "aiive-backend"


def image(key, *tags, days=3):
    return {"Id": key, "RepoTags": [f"{REPO}:{tag}" for tag in tags],
            "Created": (NOW - timedelta(days=days)).isoformat()}


def test_keep_previous_healthy_release_even_if_another_image_was_built_later():
    images = [image("live", "latest"), image("old", "deploy-current", days=10),
              image("other", "staged-abcd123", "abcd123"), image("stopped", "1234567"),
              image("pin", "manual", "abcdefa"), image("young", days=0), image("unused")]
    actions = list(plan(REPO, images, "live", {"live", "stopped"}, NOW))
    assert actions[:2] == [("tag", "old", REPO + ":deploy-previous"),
                           ("tag", "live", REPO + ":deploy-current")]
    assert {ref for op, _, ref in actions if op == "remove"} == {
        REPO + ":staged-abcd123", REPO + ":abcd123", "unused",
    }


def test_first_run_keeps_newest_legacy_rollback_and_repeat_is_idle():
    images = [image("live", "latest"), image("old", "rollback-1234567"),
              image("ancient", "rollback-abcdef0", days=10)]
    actions = list(plan(REPO, images, "live", {"live"}, NOW))
    assert actions == [("tag", "old", REPO + ":deploy-previous"),
                       ("tag", "live", REPO + ":deploy-current"),
                       ("remove", "ancient", REPO + ":rollback-abcdef0")]
    pinned = [image("live", "latest", "deploy-current"), image("old", "deploy-previous")]
    assert not list(plan(REPO, pinned, "live", {"live"}, NOW))
    assert not list(plan(REPO, images, "unknown", set(), NOW))
