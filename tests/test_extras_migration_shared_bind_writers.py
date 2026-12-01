"""Overlapping source bind paths must not be copied with active Docker writers."""
import json
import logging
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "DockerPilotExtras"))
from backend.resources.migration import create_migration_resource

CID = "a" * 64
SERVER = {"id": "source"}


@pytest.fixture
def resource():
    docker = Mock()
    command = Mock(side_effect=lambda server, cmd: shlex.split(cmd)[-1] + "\n")
    instance = create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=command, execute_docker_command_via_ssh=docker,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
    )()
    return instance, docker, command


def row(path, *, rw=True, stopped=False):
    return {"id": CID, "state": {
        "Status": "exited" if stopped else "running", "Running": not stopped,
        "Restarting": False, "Paused": False, "Dead": False,
    }, "mounts": [{"Type": "bind", "Source": path, "RW": rw}]}


@pytest.mark.parametrize("server", [None, SERVER])
@pytest.mark.parametrize("path", ["/srv/data", "/srv", "/srv/data/sub", "/"])
def test_overlapping_active_writer_blocks(resource, server, path):
    instance, docker, command = resource
    docker.side_effect = [CID, json.dumps(row(path))]
    with pytest.raises(RuntimeError, match="potential active writer"):
        instance._check_shared_volume_writers(server, set(), bind_paths={"/srv/data"})
    assert command.call_args.args[0] == server


@pytest.mark.parametrize("entry", [
    row("/srv/database"), row("/srv/data", rw=False),
    row("/srv/data", stopped=True), row("/elsewhere"),
])
def test_unrelated_or_readonly_or_stopped(resource, entry):
    instance, docker, _ = resource
    docker.side_effect = [CID, json.dumps(entry)]
    assert instance._check_shared_volume_writers(SERVER, set(), bind_paths={"/srv/data"}) == {"/srv/data": "/srv/data"}


def test_symlink_alias_resolved_on_source_host(resource, tmp_path):
    instance, docker, command = resource
    directory = tmp_path / "data with spaces"
    directory.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(directory, target_is_directory=True)
    command.side_effect = lambda server, cmd: subprocess.check_output(shlex.split(cmd), text=True)
    docker.side_effect = [CID, json.dumps(row(str(alias)))]
    with pytest.raises(RuntimeError, match="potential active writer"):
        instance._check_shared_volume_writers(SERVER, set(), bind_paths={str(directory)})


@pytest.mark.parametrize("output", [None, "", "relative", "/srv/../data", "/a\n/b", "//data"])
def test_invalid_resolution_fails_closed(resource, output):
    instance, docker, command = resource
    command.side_effect = None
    command.return_value = output
    with pytest.raises(RuntimeError, match="resolve"):
        instance._check_shared_volume_writers(SERVER, set(), bind_paths={"/srv/data"})
    docker.assert_not_called()


def test_writer_resolution_failure_fails_closed(resource):
    instance, docker, command = resource
    docker.side_effect = [CID, json.dumps(row("/srv/alias"))]
    command.side_effect = ["/srv/data\n", OSError("permission denied")]
    with pytest.raises(OSError, match="permission denied"):
        instance._check_shared_volume_writers(SERVER, set(), bind_paths={"/srv/data"})


def test_unknown_rw_is_not_readonly(resource):
    instance, docker, _ = resource
    docker.side_effect = [CID, json.dumps(row("/srv/data", rw=None))]
    with pytest.raises(RuntimeError, match="potential active writer"):
        instance._check_shared_volume_writers(SERVER, set(), bind_paths={"/srv/data"})


def test_select_only_transferable_source_binds(resource):
    instance, _, _ = resource
    assert instance._source_bind_paths({"mounts": [
        {"type": "bind", "source": "/"},
        {"type": "bind", "source": "/proc/1"},
        {"type": "bind", "source": "/srv/data"},
        {"type": "volume", "source": "/var/lib/docker/volumes/data"},
    ]}) == {"/srv/data"}
    assert instance._source_bind_paths({"volumes": {"/srv/data": "/data", "named": "/named"}}) == {"/srv/data"}


def test_resolution_cache_does_not_repeat_identical_paths(resource):
    instance, docker, command = resource
    entry = row("/unrelated")
    entry["mounts"] *= 2
    docker.side_effect = [CID, json.dumps(entry)]
    instance._check_shared_volume_writers(SERVER, set(), bind_paths={"/srv/data"})
    assert command.call_count == 2
