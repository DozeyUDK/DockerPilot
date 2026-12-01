"""Legacy migration cannot implicitly replace target containers."""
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
SOURCE = {"id": "source"}
TARGET = {"id": "target"}
ATTRS = {"Id": "c" * 64, "Image": IMAGE, "Config": {"Image": "mutable:latest"}}


@pytest.mark.parametrize("target_id", ["local", "target"])
@pytest.mark.parametrize("phase", ["early", "late", "inventory_error", "invalid_inventory", "similar"])
@pytest.mark.parametrize("include_data", [False, True])
def test_existing_target_never_modified(monkeypatch, target_id, phase, include_data):
    commands = []
    inventory_count = 0

    def remote(server, cmd, **kwargs):
        nonlocal inventory_count
        args = shlex.split(cmd)
        commands.append((server, args))
        if args[:2] == ["container", "inspect"]:
            return json.dumps(ATTRS)
        if args[0] == "ps":
            inventory_count += 1
            if phase == "inventory_error":
                raise OSError("inventory unavailable")
            if phase == "invalid_inventory":
                return None
            if phase == "early" or (phase == "late" and inventory_count == 2):
                return "demo\n"
            return "demo-old\nother-demo\n"
        if args[:2] == ["image", "inspect"]:
            return IMAGE
        if args[0] == "tag":
            return ""
        raise AssertionError(f"Unexpected command: {args[0]}")

    image = Mock(id=IMAGE)
    client = SimpleNamespace(images=Mock())
    client.images.get.return_value = image
    resource = migration.create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=lambda: {"servers": [SOURCE, TARGET]},
        get_dockerpilot=lambda: SimpleNamespace(client=client),
        execute_command_via_ssh=Mock(), execute_docker_command_via_ssh=remote,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
    )()
    resource._extract_container_config_from_inspect = Mock(return_value={})
    resource._export_remote_image = Mock(return_value="a" * 64)
    resource._archive_sha256 = Mock(return_value="a" * 64)
    resource._load_remote_image = Mock()
    resource._get_server_architecture = Mock(return_value="linux/amd64")
    resource._validate_architecture_compatibility = Mock(return_value={
        "target_arch": "linux/amd64", "image_platform": "linux/amd64", "migration_possible": True
    })
    resource._check_port_availability = Mock(return_value=[])
    resource._migrate_mount_data_between_servers = Mock()
    monkeypatch.setattr(migration.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=0, stdout="", stderr="")))
    context = Mock()
    context.cancelled.return_value = False
    context.begin_finalization.side_effect = RuntimeError("test finalization boundary")
    result, status = resource.execute_migration(
        {"container_name": "demo", "source_server_id": "source", "target_server_id": target_id,
         "include_data": include_data}, operation_context=context,
    )
    if phase in ("early", "late"):
        assert status == 409
        assert "Automatic replacement is disabled" in result["error"]
    elif phase == "similar":
        assert status == 500
        assert "test finalization boundary" in result["error"]
        context.begin_finalization.assert_called_once()
    else:
        assert status == 500
    if phase != "similar":
        context.begin_finalization.assert_not_called()
    if phase in ("early", "inventory_error", "invalid_inventory"):
        resource._export_remote_image.assert_not_called()
    else:
        resource._export_remote_image.assert_called_once()
    resource._migrate_mount_data_between_servers.assert_not_called()
    assert not any(args[0] in {"stop", "rm", "rename", "run", "create"} for _, args in commands)
