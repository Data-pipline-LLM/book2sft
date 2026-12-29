"""Behavioral tests for the one-command startup script."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[1]
FAKE_DOCKER = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_DOCKER_LOG"
if [[ "$*" == *" version"* ]]; then
    exit 0
fi
if [[ "$1" == "info" ]]; then
    exit "${FAKE_DOCKER_INFO_EXIT:-0}"
fi
if [[ "$*" == *" config -q"* ]]; then
    exit "${FAKE_DOCKER_CONFIG_EXIT:-0}"
fi
exit 0
"""


def make_repo(tmp_path, examples):
    repo = tmp_path / "repo"
    (repo / "deploy/env").mkdir(parents=True)
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(REPO / "scripts/start.sh", repo / "scripts/start.sh")
    (repo / "docker-compose.yml").write_text("services: {}\n")
    for name, content in examples.items():
        (repo / "deploy/env" / name).write_text(content)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return repo, fake_bin


def run_start(tmp_path, repo, fake_bin, *args, extra_env=None):
    log = tmp_path / "docker.log"
    env = os.environ.copy()
    env.pop("FRONTEND_PORT", None)
    env["PATH"] = str(fake_bin) + os.pathsep + env["PATH"]
    env["FAKE_DOCKER_LOG"] = str(log)
    for key, value in (extra_env or {}).items():
        env[key] = str(value)
    cwd = tmp_path / "elsewhere"
    cwd.mkdir(exist_ok=True)
    completed = subprocess.run(
        [str(repo / "scripts/start.sh"), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    lines = log.read_text().splitlines() if log.exists() else []
    return completed, lines


def test_start_builds_starts_and_creates_only_missing_env_templates(tmp_path):
    repo, fake_bin = make_repo(
        tmp_path,
        {
            "infra.env.example": "INFRA_SETTING=from-template\n",
            "custom.env.example": "CUSTOM_SETTING=from-template\n",
        },
    )
    custom = repo / "deploy/env/custom.env"
    custom.write_text("CUSTOM_SETTING=keep-existing\n")

    completed, lines = run_start(tmp_path, repo, fake_bin)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    compose_lines = [line for line in lines if line.startswith("compose --env-file")]
    assert compose_lines == [
        "compose --env-file deploy/env/infra.env -f docker-compose.yml config -q",
        "compose --env-file deploy/env/infra.env -f docker-compose.yml up -d --build --wait",
        "compose --env-file deploy/env/infra.env -f docker-compose.yml ps",
    ]
    created = repo / "deploy/env/infra.env"
    assert created.read_text() == "INFRA_SETTING=from-template\n"
    assert stat.S_IMODE(created.stat().st_mode) == 0o600
    assert custom.read_text() == "CUSTOM_SETTING=keep-existing\n"
    assert "Stack is up: http://127.0.0.1:18080/" in completed.stdout


def test_start_no_build_skips_image_rebuild(tmp_path):
    repo, fake_bin = make_repo(
        tmp_path, {"infra.env.example": "INFRA_SETTING=from-template\n"}
    )

    completed, lines = run_start(tmp_path, repo, fake_bin, "--no-build")

    assert completed.returncode == 0, completed.stdout + completed.stderr
    compose_lines = [line for line in lines if line.startswith("compose --env-file")]
    assert compose_lines[1] == (
        "compose --env-file deploy/env/infra.env -f docker-compose.yml up -d --wait"
    )


def test_start_aborts_before_up_when_compose_config_is_invalid(tmp_path):
    repo, fake_bin = make_repo(
        tmp_path, {"infra.env.example": "INFRA_SETTING=from-template\n"}
    )

    completed, lines = run_start(
        tmp_path, repo, fake_bin, extra_env={"FAKE_DOCKER_CONFIG_EXIT": "1"}
    )

    assert completed.returncode != 0
    assert "docker compose configuration is invalid" in completed.stderr
    assert any(" config -q" in line for line in lines)
    assert not any(" up -d" in line for line in lines)


def test_start_reports_unreachable_docker_daemon(tmp_path):
    repo, fake_bin = make_repo(
        tmp_path, {"infra.env.example": "INFRA_SETTING=from-template\n"}
    )

    completed, lines = run_start(
        tmp_path, repo, fake_bin, extra_env={"FAKE_DOCKER_INFO_EXIT": "1"}
    )

    assert completed.returncode != 0
    assert "cannot reach the Docker daemon" in completed.stderr
    assert not any(" up -d" in line for line in lines)


def test_start_reports_missing_infra_env_without_template(tmp_path):
    repo, fake_bin = make_repo(tmp_path, {})

    completed, lines = run_start(tmp_path, repo, fake_bin)

    assert completed.returncode != 0
    assert "deploy/env/infra.env is missing" in completed.stderr
    assert not any(" up -d" in line for line in lines)


def test_start_rejects_unknown_flags(tmp_path):
    repo, fake_bin = make_repo(
        tmp_path, {"infra.env.example": "INFRA_SETTING=from-template\n"}
    )

    completed, lines = run_start(tmp_path, repo, fake_bin, "--unknown")

    assert completed.returncode == 2
    assert "Usage: ./scripts/start.sh" in completed.stderr
    assert lines == []
