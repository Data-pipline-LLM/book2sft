"""Run the browser-monitoring regression tests against both JS copies."""

import shutil
import subprocess
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[1]


def test_monitoring_js_behaviour():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to test the frontend monitoring script")
    completed = subprocess.run(
        [node, "--test", str(REPO / "tests/js/monitoring.test.cjs")],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + "\n" + completed.stderr


def test_monitoring_pages_wire_required_elements():
    text = (REPO / "services/frontend/src/index.html").read_text()
    assert 'id="kpiEtaSub"' in text
    assert 'id="liveLLMClients"' in text
    assert "monitoring.js" in text
