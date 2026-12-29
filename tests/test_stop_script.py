"""Behavioral tests for the one-command stop script."""

import os
import shutil
import stat
import subprocess
from pathlib import Path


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


def make_repo(tmp_path, *, infra_env=True):
    repo = tmp_path / "repo"
    (repo / "deploy/env").mkdir(parents=True)
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(REPO / "scripts/stop.sh", repo / "scripts/stop.sh")
    (repo / "docker-compose.yml").write_text("services: {}\n")
    if infra_env:
        (repo / "deploy/env/infra.env").write_text("STACK_NAME=test\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return repo, fake_bin


def run_stop(tmp_path, repo, fake_bin, *args, extra_env=None):
    log = tmp_path / "docker.log"
    env = os.environ.copy()
    env["PATH"] = str(fake_bin) + os.pathsep + env["PATH"]
    env["FAKE_DOCKER_LOG"] = str(log)
    for key, value in (extra_env or {}).items():
        env[key] = str(value)
    cwd = tmp_path / "elsewhere"
    cwd.mkdir(exist_ok=True)
    completed = subprocess.run(
        [str(repo / "scripts/stop.sh"), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    lines = log.read_text().splitlines() if log.exists() else []
    return completed, lines


def test_stop_checks_config_and_brings_stack_down_without_volumes(tmp_path):
    repo, fake_bin = make_repo(tmp_path)

    completed, lines = run_stop(tmp_path, repo, fake_bin)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    compose_lines = [line for line in lines if line.startswith("compose --env-file")]
    assert compose_lines == [
        "compose --env-file deploy/env/infra.env -f docker-compose.yml config -q",
        "compose --env-file deploy/env/infra.env -f docker-compose.yml down",
    ]
    assert "Named Docker volumes and data were preserved" in completed.stdout


def test_stop_aborts_when_compose_config_is_invalid(tmp_path):
    repo, fake_bin = make_repo(tmp_path)

    completed, lines = run_stop(
        tmp_path, repo, fake_bin, extra_env={"FAKE_DOCKER_CONFIG_EXIT": "1"}
    )

    assert completed.returncode != 0
    assert "docker compose configuration is invalid" in completed.stderr
    assert not any(" down" in line for line in lines)


def test_stop_reports_unreachable_docker_daemon(tmp_path):
    repo, fake_bin = make_repo(tmp_path)

    completed, lines = run_stop(
        tmp_path, repo, fake_bin, extra_env={"FAKE_DOCKER_INFO_EXIT": "1"}
    )

    assert completed.returncode != 0
    assert "cannot reach the Docker daemon" in completed.stderr
    assert not any("config -q" in line or " down" in line for line in lines)


def test_stop_reports_missing_infra_env(tmp_path):
    repo, fake_bin = make_repo(tmp_path, infra_env=False)

    completed, lines = run_stop(tmp_path, repo, fake_bin)

    assert completed.returncode != 0
    assert "deploy/env/infra.env is missing" in completed.stderr
    assert not any("config -q" in line or " down" in line for line in lines)


def test_stop_rejects_unknown_flags(tmp_path):
    repo, fake_bin = make_repo(tmp_path)

    completed, lines = run_stop(tmp_path, repo, fake_bin, "--unknown")

    assert completed.returncode == 2
    assert "Usage: ./scripts/stop.sh" in completed.stderr
    assert not any("config -q" in line or " down" in line for line in lines)
