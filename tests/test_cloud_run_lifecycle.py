"""The app service leaves to the deploy what the deploy sets, so a plan after a deploy has nothing to change."""

import re
from pathlib import Path

CLOUD_RUN = Path(__file__).resolve().parents[1] / "src" / "terraform" / "cloud_run.tf"


def _app_ignore_changes() -> set[str]:
    text = CLOUD_RUN.read_text()
    block = text[text.index('resource "google_cloud_run_v2_service" "app"') :]
    match = re.search(r"ignore_changes\s*=\s*\[(.*)\]\s*$", block, re.MULTILINE)
    assert match, "the app service has no lifecycle ignore_changes"
    return {item.strip() for item in match.group(1).split(",") if item.strip()}


def test_the_app_ignores_what_each_deploy_sets() -> None:
    # The rollout names each revision and sets its image; Terraform reverting either would roll out a revision the
    # deploy never smoke-tested.
    assert {"template[0].containers[0].image", "template[0].revision"} <= _app_ignore_changes()
