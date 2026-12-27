from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from prometheus_client.parser import text_string_to_metric_families

from app.core.metrics import REGISTRY
from tests.conftest import ROOT

ALERTS = ROOT / "deploy/monitoring/alerts.yml"
RUNBOOK = ROOT / "docs/RUNBOOK.md"
PROMTOOL = shutil.which("promtool")


def rules() -> list[dict[str, Any]]:
    groups = yaml.safe_load(ALERTS.read_text())["groups"]
    return [rule for group in groups for rule in group["rules"]]


def test_prometheus_rule_matches_alerts_file() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "sync_rule", ROOT / "scripts/sync_prometheus_rule.py"
    )
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    current = (ROOT / "k8s/monitoring/prometheusrule.yaml").read_text()
    assert current == module.render(), "run: python scripts/sync_prometheus_rule.py"


def test_alerts_use_metrics_the_app_exports() -> None:
    from prometheus_client import generate_latest

    exported = {"up"}
    for family in text_string_to_metric_families(generate_latest(REGISTRY).decode()):
        exported.add(family.name)
        if family.type == "counter":
            exported.add(f"{family.name}_total")
        if family.type == "histogram":
            exported.update(f"{family.name}_{suffix}" for suffix in ("bucket", "count", "sum"))
    names = set()
    for rule in rules():
        names.update(re.findall(r"\b([a-z_]+)\{", rule["expr"]))
    assert names, "no metric found in the rules"
    unknown = names - exported
    assert not unknown, f"alerts reference metrics the app does not export: {unknown}"


def _anchor(heading: str) -> str:
    text = heading.strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def test_every_alert_links_to_a_runbook_section() -> None:
    anchors = {
        _anchor(line.lstrip("#"))
        for line in RUNBOOK.read_text().splitlines()
        if line.startswith("#")
    }
    for rule in rules():
        link = rule["annotations"]["runbook"]
        path, _, anchor = link.partition("#")
        assert path == "docs/RUNBOOK.md", rule["alert"]
        assert anchor in anchors, f"{rule['alert']}: no section #{anchor} in RUNBOOK.md"
        assert rule["labels"]["severity"] in {"critical", "warning"}


@pytest.mark.skipif(PROMTOOL is None, reason="promtool is not installed")
@pytest.mark.parametrize(
    "args",
    [
        ["check", "rules", "deploy/monitoring/alerts.yml"],
        ["test", "rules", "deploy/monitoring/alerts.test.yml"],
        ["check", "config", "--syntax-only", "deploy/monitoring/prometheus.yml"],
    ],
)
def test_promtool(args: list[str]) -> None:
    assert PROMTOOL is not None
    result = subprocess.run(  # noqa: S603
        [PROMTOOL, *args], cwd=Path(ROOT), capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
