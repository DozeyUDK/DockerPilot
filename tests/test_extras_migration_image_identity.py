"""Migration pins the inspected source image and fails closed before replacement."""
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
OTHER = "sha256:" + "b" * 64
SOURCE = {"id": "source"}
TARGET = {"id": "target"}
ATTRS = {"Id": "c" * 64, "Image": IMAGE, "Config": {"Image": "mutable:latest"}}


@pytest.mark.parametrize("value", [None, "", "latest", "a" * 64, "sha256:abcd", "sha256:" + "g" * 64])
def test_require_full_image_id(value):
    with pytest.raises(ValueError, match="full image ID"):
        migration._require_image_id(value)


@pytest.mark.parametrize("source_id,target_id,actual_id,corrupt_archive", [
    (source, target, actual, False)
    for source, target in [("local", "target"), ("source", "local"), ("source", "target")]
    for actual in [IMAGE, OTHER, "", None]
] + [("source", "local", IMAGE, True)])
def test_identity_checked_before_finalization(monkeypatch, source_id, target_id, actual_id, corrupt_archive):
    image = Mock(id=IMAGE, tags=["mutable:latest"])
    container = Mock(attrs=ATTRS)
    images = Mock()
    images.get.return_value = image if source_id == "local" else Mock(id=actual_id)
    client = SimpleNamespace(images=images, containers=Mock())
    client.containers.get.return_value = container
    commands = []
    def remote(server, cmd, **kwargs):
        args = shlex.split(cmd)
        commands.append((server, args))
        if args[:2] == ["container", "inspect"]:
            return json.dumps(ATTRS)
        if args[:2] == ["image", "inspect"]:
            return IMAGE if server == SOURCE else actual_id or ""
        if args[0] == "ps":
            return ""
        if args[0] == "tag":
            return ""
        raise AssertionError(f"Unexpected command: {args[0]}")
    resource = migration.create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=lambda: {"servers": [SOURCE, TARGET]},
        get_dockerpilot=lambda: SimpleNamespace(client=client),
        execute_command_via_ssh=Mock(), execute_docker_command_via_ssh=remote,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
    )()
    resource._extract_container_config = Mock(return_value={})
    resource._extract_container_config_from_inspect = Mock(return_value={})
    resource._export_remote_image = Mock(return_value="a" * 64)
    resource._archive_sha256 = Mock(return_value=("b" if corrupt_archive else "a") * 64)
    resource._load_remote_image = Mock()
    resource._get_server_architecture = Mock(return_value="linux/amd64")
    resource._validate_architecture_compatibility = Mock(return_value={
        "target_arch": "linux/amd64", "image_platform": "linux/amd64", "migration_possible": True
    })
    resource._check_port_availability = Mock(return_value=[])
    def fake_run(args, **kwargs):
        if args[:2] == ["docker", "save"]:
            Path(args[args.index("-o") + 1]).write_bytes(b"image")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    subprocess_run = Mock(side_effect=fake_run)
    monkeypatch.setattr(migration.subprocess, "run", subprocess_run)
    context = Mock()
    context.cancelled.return_value = False
    context.begin_finalization.side_effect = RuntimeError("test finalization boundary")
    result, status = resource.execute_migration(
        {"container_name": "demo", "source_server_id": source_id, "target_server_id": target_id},
        operation_context=context,
    )
    assert status == 500
    if corrupt_archive:
        context.begin_finalization.assert_not_called()
        subprocess_run.assert_not_called()
        assert "SHA-256 mismatch before load" in result["error"]
        local_archive = resource._export_remote_image.call_args.args[2]
        assert not Path(local_archive).exists()
    elif actual_id == IMAGE:
        context.begin_finalization.assert_called_once()
        assert "test finalization boundary" in result["error"]
    else:
        context.begin_finalization.assert_not_called()
        assert "image ID" in result["error"]
    assert not any(args[0] in {"stop", "rm", "run", "create"} for _, args in commands)
    if source_id == "local":
        assert images.get.call_args_list[0].args == (IMAGE,)
        assert all(call.args != ("mutable:latest",) for call in images.get.call_args_list)
    else:
        assert any(server == SOURCE and args[:2] == ["tag", IMAGE] for server, args in commands)
    if target_id != "local":
        assert any(server == TARGET and args[:3] == ["image", "inspect", IMAGE] for server, args in commands)


def test_runtime_reference_is_immutable_and_no_pull():
    resource = migration.create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(), execute_command_via_ssh=Mock(),
        execute_docker_command_via_ssh=Mock(), save_deployment_config=Mock(),
        infer_port_mapping_for_host_network=Mock(),
    )()
    args = shlex.split(resource._build_docker_run_command({}, "demo", IMAGE))
    assert args[-1] == IMAGE
    assert args[args.index("--pull") + 1] == "never"
