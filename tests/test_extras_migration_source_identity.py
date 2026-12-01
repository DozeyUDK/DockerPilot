"""Source cutover must never stop a replacement container by name."""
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

ORIGINAL = "a" * 64
REPLACEMENT = "b" * 64
SOURCE = {"id": "source"}


def snapshot(container_id=ORIGINAL, running=True):
    return {"Id": container_id, "State": {
        "Running": running, "Restarting": False,
        "Status": "running" if running else "exited",
    }}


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


@pytest.mark.parametrize("value", [None, "", "demo", "a" * 12, "g" * 64, "sha256:" + ORIGINAL])
def test_require_full_source_id(resource, value):
    instance, docker = resource
    with pytest.raises(ValueError, match="full container ID"):
        instance._stop_original_source(SOURCE, value)
    docker.assert_not_called()


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("outcome", ["success", "replaced", "missing", "still_running", "inspect_failed", "stop_failed"])
def test_cutover_is_pinned_and_confirmed(resource, local, outcome):
    instance, docker = resource
    original = Mock(id=ORIGINAL, attrs=snapshot())
    replacement = Mock(id=REPLACEMENT, attrs=snapshot(REPLACEMENT))
    client = Mock()
    inspected = []

    def get(reference):
        inspected.append(reference)
        if reference == "demo":
            return replacement
        assert reference == ORIGINAL
        if outcome == "missing":
            raise RuntimeError("original missing")
        return replacement if outcome == "replaced" else original

    client.containers.get.side_effect = get

    def stop():
        if outcome == "stop_failed":
            raise RuntimeError("stop failed")

    def reload():
        if outcome == "inspect_failed":
            raise RuntimeError("inspect failed")
        original.attrs = snapshot(running=outcome == "still_running")

    original.stop.side_effect = stop
    original.reload.side_effect = reload
    commands = []

    def remote(server, command):
        assert server == SOURCE
        args = shlex.split(command)
        commands.append(args)
        assert args[-1] == ORIGINAL
        if args[:2] == ["container", "inspect"]:
            if len(commands) == 1:
                if outcome == "missing":
                    raise RuntimeError("original missing")
                return json.dumps(snapshot(REPLACEMENT if outcome == "replaced" else ORIGINAL))
            if outcome == "inspect_failed":
                raise RuntimeError("inspect failed")
            return json.dumps(snapshot(running=outcome == "still_running"))
        assert args == ["container", "stop", ORIGINAL]
        stop()
        return ORIGINAL

    docker.side_effect = remote
    if outcome == "success":
        instance._stop_original_source(SOURCE, ORIGINAL, local_client=client if local else None)
    else:
        with pytest.raises(RuntimeError):
            instance._stop_original_source(SOURCE, ORIGINAL, local_client=client if local else None)

    replacement.stop.assert_not_called()
    if local:
        assert inspected == [ORIGINAL]
        assert original.stop.call_count == (0 if outcome in ("replaced", "missing") else 1)
        docker.assert_not_called()
    else:
        assert all(args[-1] == ORIGINAL for args in commands)
        stops = [args for args in commands if args[:2] == ["container", "stop"]]
        assert len(stops) == (0 if outcome in ("replaced", "missing") else 1)


def test_local_sdk_identity_must_match_inspection(resource):
    instance, _ = resource
    client = Mock()
    original = Mock(id=REPLACEMENT, attrs=snapshot())
    client.containers.get.return_value = original
    with pytest.raises(RuntimeError, match="identity changed"):
        instance._stop_original_source(None, ORIGINAL, local_client=client)
    original.stop.assert_not_called()
