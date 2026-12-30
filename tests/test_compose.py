"""Compose configuration regression checks."""

from pathlib import Path

import yaml


REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "deploy"


def test_all_local_application_services_have_build_config():
    compose = yaml.safe_load((DEPLOY / "compose.yml").read_text())
    local_services = {
        name: service
        for name, service in compose["services"].items()
        if "book2sft-" in service.get("image", "")
    }

    assert local_services
    for name, service in local_services.items():
        assert "build" in service, f"{name} would be pulled from a remote registry"
        assert service["build"]["context"] == ".."
        assert (REPO / service["build"]["dockerfile"]).is_file()
