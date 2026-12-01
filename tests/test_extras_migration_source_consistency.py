"""Cold-copy migration rejects active or changing sources."""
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

SOURCE = {"id": "source"}
TARGET = {"id": "target"}
CID = "a" * 64
IMAGE = "sha256:" + "b" * 64


def snapshot(**overrides):
    data = {"Id": CID, "Image": IMAGE, "RestartCount": 0, "State": {
        "Status": "exited", "Running": False, "Restarting": False,
        "Paused": False, "Dead": False, "StartedAt": "start", "FinishedAt": "finish",
    }}
    data.update(overrides)
    return data


@pytest.fixture
def resource():
    docker = Mock()
    instance = migration.create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=Mock(), execute_docker_command_via_ssh=docker,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
    )()
    return instance, docker


@pytest.mark.parametrize("server", [None, SOURCE])
@pytest.mark.parametrize("status", ["created", "exited"])
def test_stopped_source_snapshot(resource, server, status):
    instance, docker = resource
    attrs = snapshot()
    attrs["State"]["Status"] = status
    docker.return_value = json.dumps(attrs)
    assert instance._stopped_source_snapshot(server, CID, IMAGE) == ("start", "finish", 0)
    assert shlex.split(docker.call_args.args[1])[-1] == CID
    assert docker.call_args.args[0] == server


@pytest.mark.parametrize("field,value", [
    ("Running", True), ("Restarting", True), ("Paused", True), ("Dead", True),
    ("Status", "running"), ("Status", "paused"), ("Status", "restarting"),
    ("StartedAt", None), ("FinishedAt", ""),
])
def test_bad_source_state_blocks_copy(resource, field, value):
    instance, docker = resource
    attrs = snapshot()
    attrs["State"][field] = value
    docker.return_value = json.dumps(attrs)
    with pytest.raises(RuntimeError):
        instance._stopped_source_snapshot(SOURCE, CID, IMAGE)


@pytest.mark.parametrize("override", [
    {"Id": "c" * 64}, {"Image": "sha256:" + "c" * 64},
    {"RestartCount": None}, {"RestartCount": True}, {"State": None},
])
def test_invalid_snapshot_fails_closed(resource, override):
    instance, docker = resource
    docker.return_value = json.dumps(snapshot(**override))
    with pytest.raises(RuntimeError):
        instance._stopped_source_snapshot(SOURCE, CID, IMAGE)


def test_source_probe_error_is_not_safe(resource):
    instance, docker = resource
    docker.side_effect = OSError("probe failed")
    with pytest.raises(OSError, match="probe failed"):
        instance._stopped_source_snapshot(SOURCE, CID, IMAGE)
