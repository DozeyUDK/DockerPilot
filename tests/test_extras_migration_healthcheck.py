"""Preserve Docker healthcheck semantics and verify the actual target config."""
import json
import logging
import shlex
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "DockerPilotExtras"))
from backend.resources import migration

IMAGE = "sha256:" + "a" * 64
CID = "b" * 64
TARGET = {"id": "target"}
SHELL = {"Test": ["CMD-SHELL", "curl -fsS 'http://localhost:8080/a b' || exit 1"],
         "Interval": 5_123_456_789, "Timeout": 2_000_000_000,
         "StartPeriod": 30_000_000_000, "StartInterval": 1_000_000_000,
         "Retries": 4}
EXEC = {"Test": ["CMD", "/bin/check", "argument with spaces", "$HOME", ""],
        "Interval": 10_000_000_000}


@pytest.fixture
def resource():
    docker = Mock()
    image = Mock(attrs={"Config": {"Healthcheck": EXEC}})
    instance = migration.create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(),
        get_dockerpilot=lambda: SimpleNamespace(client=SimpleNamespace(images=SimpleNamespace(get=Mock(return_value=image)))),
        execute_command_via_ssh=Mock(), execute_docker_command_via_ssh=docker,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
    )()
    return instance, docker, image


@pytest.mark.parametrize("create_only", [False, True])
def test_shell_healthcheck_preserves_exact_command_and_nanoseconds(resource, create_only):
    instance, _, _ = resource
    config = {"healthcheck": SHELL, "copy_ports": []}
    argv = shlex.split(instance._build_docker_run_command(
        config, "demo", IMAGE, create_only=create_only
    ))
    assert "--health-cmd=" + SHELL["Test"][1] in argv
    for field, flag in migration._HEALTH_DURATIONS.items():
        assert argv[argv.index(flag) + 1] == str(SHELL[field]) + "ns"
    assert argv[argv.index("--health-retries") + 1] == "4"
    assert argv[-1] == IMAGE


@pytest.mark.parametrize("value", [None, {}, {"Test": []}, {"Test": None, "Interval": 0}])
def test_no_healthcheck_defaults(value):
    assert migration._normalize_healthcheck(value) is None
    assert migration._healthcheck_args(value) == []


def test_explicit_none_preserved():
    assert migration._normalize_healthcheck({"Test": ["NONE"]}) == {"Test": ["NONE"]}
    assert migration._healthcheck_args({"Test": ["NONE"]}) == ["--no-healthcheck"]


@pytest.mark.parametrize("value", [
    "CMD-SHELL", {"Test": ["CMD-SHELL"]}, {"Test": ["CMD-SHELL", ""]},
    {"Test": ["CMD-SHELL", "x", "y"]}, {"Test": ["CMD"]},
    {"Test": ["NONE", "x"]}, {"Test": ["CMD", ""]},
    {"Test": ["CMD-SHELL", "x\x00"]}, {"Test": ["CMD", 42]},
    {"Test": ["CMD", "x"], "Retries": True},
    {"Test": ["CMD", "x"], "Interval": -1},
    {"Test": ["CMD", "x"], "StartInterval": 1},
    {"Test": ["CMD", "x"], "Timeout": 2**63},
    {"Test": [], "Retries": 3},
    {"Test": ["CMD", "x"], "Unknown": 1},
])
def test_unsupported_healthcheck_fails_closed(value):
    with pytest.raises(ValueError):
        migration._healthcheck_args(value)


@pytest.mark.parametrize("server", [None, TARGET])
def test_inherited_exec_healthcheck_keeps_argv(resource, server):
    instance, docker, _ = resource
    docker.return_value = json.dumps(EXEC)
    health = migration._normalize_healthcheck({**EXEC, "Retries": 5})
    instance._validate_healthcheck_replay(health, server, IMAGE)
    args = migration._healthcheck_args(health)
    assert not any(arg.startswith("--health-cmd") for arg in args)
    assert args == ["--health-interval", "10000000000ns", "--health-retries", "5"]
    if server is not None:
        assert shlex.split(docker.call_args.args[1])[-1] == IMAGE


@pytest.mark.parametrize("server", [None, TARGET])
def test_custom_exec_override_rejected_before_replay(resource, server):
    instance, docker, _ = resource
    docker.return_value = json.dumps(EXEC)
    health = migration._normalize_healthcheck({"Test": ["CMD", "/other-check", "private-argument"]})
    with pytest.raises(ValueError, match="Runtime exec-form") as error:
        instance._validate_healthcheck_replay(health, server, IMAGE)
    assert "private-argument" not in str(error.value)


def test_local_and_remote_extract_same_runtime_healthcheck(resource):
    instance, _, _ = resource
    attrs = {"Config": {"Healthcheck": SHELL, "Image": "test:latest"}}
    local = instance._extract_container_config(SimpleNamespace(attrs=attrs))
    remote = instance._extract_container_config_from_inspect(attrs)
    assert local["healthcheck"] == remote["healthcheck"] == migration._normalize_healthcheck(SHELL)


@pytest.mark.parametrize("actual,valid", [
    (SHELL, True), (None, False), ({"Test": ["NONE"]}, False),
    ({**SHELL, "Retries": 5}, False), ({**SHELL, "Test": ["CMD-SHELL", "true"]}, False),
])
def test_stopped_copy_verifies_actual_config(resource, actual, valid):
    instance, docker, _ = resource
    docker.return_value = json.dumps({"id": CID, "image": IMAGE, "healthcheck": actual})
    expected = migration._normalize_healthcheck(SHELL)
    if valid:
        instance._verify_created_healthcheck(TARGET, CID, IMAGE, expected)
    else:
        with pytest.raises(RuntimeError, match="healthcheck configuration"):
            instance._verify_created_healthcheck(TARGET, CID, IMAGE, expected)
    assert shlex.split(docker.call_args.args[1])[-1] == CID
