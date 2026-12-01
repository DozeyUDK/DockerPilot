"""Named volume transfers reject active or unverifiable Docker writers."""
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
from backend.resources.migration import create_migration_resource

CID = "a" * 64
OTHER = "b" * 64
SERVER = {"id": "source"}
VOLUME = "shared-data"


def row(cid=CID, status="running", rw=True, name=VOLUME):
    return {"id": cid, "state": {
        "Status": status,
        "Running": status in ("running", "paused", "restarting"),
        "Paused": status == "paused", "Restarting": status == "restarting",
        "Dead": status == "dead",
    }, "mounts": [{"Type": "volume", "Name": name, "RW": rw}]}


@pytest.fixture
def resource():
    docker = Mock()
    instance = create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=Mock(), execute_docker_command_via_ssh=docker,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
    )()
    return instance, docker


@pytest.mark.parametrize("server", [None, SERVER])
@pytest.mark.parametrize("status", ["running", "paused", "restarting"])
def test_active_rw_writer_blocks(resource, server, status):
    instance, docker = resource
    docker.side_effect = [CID + "\n", json.dumps(row(status=status))]
    with pytest.raises(RuntimeError, match="potential active writer"):
        instance._check_shared_volume_writers(server, {VOLUME})
    assert docker.call_args_list[0].args[0] == server
    assert shlex.split(docker.call_args.args[1])[-1] == CID
    assert ".Config" not in docker.call_args.args[1]


@pytest.mark.parametrize("entry", [
    row(status="created"), row(status="exited"), row(rw=False),
    row(name="shared-data-other"), row(name="other"),
])
def test_unrelated_or_readonly_or_stopped_does_not_block(resource, entry):
    instance, docker = resource
    docker.side_effect = [CID, json.dumps(entry)]
    instance._check_shared_volume_writers(SERVER, {VOLUME})


@pytest.mark.parametrize("value", [None, "true", 0])
def test_unknown_rw_is_not_assumed_readonly(resource, value):
    instance, docker = resource
    docker.side_effect = [CID, json.dumps(row(rw=value))]
    with pytest.raises(RuntimeError, match="potential active writer"):
        instance._check_shared_volume_writers(SERVER, {VOLUME})


@pytest.mark.parametrize("inventory,inspection", [
    (None, ""), ("short-id", ""), (CID + "\n" + CID, ""),
    (CID, ""), (CID, "invalid"), (CID, json.dumps(row(cid=OTHER))),
    (CID, json.dumps(row(rw=False)) + "\n" + json.dumps(row(rw=False))),
    (CID, json.dumps({**row(), "mounts": None})),
    (CID, json.dumps({**row(), "state": None})),
    (CID, json.dumps({**row(), "mounts": [{"Type": "volume"}]})),
])
def test_malformed_inventory_fails_closed(resource, inventory, inspection):
    instance, docker = resource
    docker.side_effect = [inventory, inspection]
    with pytest.raises((RuntimeError, ValueError)):
        instance._check_shared_volume_writers(SERVER, {VOLUME})


def test_all_inventory_batches_checked(resource):
    instance, docker = resource
    ids = [f"{i:064x}" for i in range(51)]
    docker.side_effect = [
        "\n".join(ids),
        "\n".join(json.dumps(row(cid=cid, rw=False)) for cid in ids[:50]),
        json.dumps(row(cid=ids[-1])),
    ]
    with pytest.raises(RuntimeError, match="potential active writer"):
        instance._check_shared_volume_writers(SERVER, {VOLUME})
    assert docker.call_count == 3
    assert shlex.split(docker.call_args_list[1].args[1])[-50:] == ids[:50]


def test_transport_failure_blocks(resource):
    instance, docker = resource
    docker.side_effect = [CID, OSError("inspect failed")]
    with pytest.raises(OSError, match="inspect failed"):
        instance._check_shared_volume_writers(SERVER, {VOLUME})


def test_no_named_volumes_no_probe(resource):
    instance, docker = resource
    instance._check_shared_volume_writers(SERVER, set())
    docker.assert_not_called()


def test_source_volume_names_use_original_not_copy_destination(resource):
    instance, _ = resource
    assert instance._source_volume_names({"mounts": [
        {"type": "volume", "name": VOLUME, "copy_target_volume": "new-volume"},
        {"type": "bind", "source": "/tmp/data"},
    ]}) == {VOLUME}
    assert instance._source_volume_names({"volumes": {VOLUME: "/data", "/tmp/bind": "/bind"}}) == {VOLUME}
