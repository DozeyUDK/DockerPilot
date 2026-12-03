"""Existing legacy mount destinations must never be silently reused."""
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


def volume(name, **kwargs):
    return {"type": "volume", "name": name, "destination": "/data", **kwargs}


def bind(path):
    return {"type": "bind", "source": str(path), "destination": "/data"}


@pytest.fixture
def migration():
    docker = Mock(return_value="")
    def execute(_target, script):
        if script.startswith("vol="):
            archive = next(token.split("=", 1)[1].rstrip(";") for token in shlex.split(script)
                           if token.startswith("archive="))
            Path(archive).write_bytes(b"archive")
        return "ABSENT\n"

    shell = Mock(side_effect=execute)
    resource = create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=Mock(), execute_docker_command_via_ssh=docker,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
        execute_shell_script_via_ssh=shell,
    )()
    resource._require_source_volume = Mock()
    resource._archive_sha256 = Mock(return_value="a" * 64)
    resource._mount_archive_manifest = Mock(return_value={"fixture": "archive"})
    resource._verify_restored_mount = Mock()
    return resource, docker, shell


@pytest.mark.parametrize("target", [None, {"id": "remote"}])
@pytest.mark.parametrize("existing", ["data-volume\n", "unused\ndata-volume\n"])
def test_volume_collision_blocks_entire_transfer(migration, target, existing):
    resource, docker, shell = migration
    docker.return_value = existing
    with pytest.raises(RuntimeError, match="Target volume already exists"):
        resource._migrate_mount_data_between_servers(
            "demo", {"mounts": [volume("new-volume"), volume("data-volume")]},
            None, target, Mock(), Mock(),
        )
    docker.assert_called_once_with(target, "volume ls --format '{{.Name}}'")
    shell.assert_not_called()


@pytest.mark.parametrize("inventory", [None, "invalid inventory!", "name with spaces"])
def test_invalid_inventory_fails_closed(migration, inventory):
    resource, docker, shell = migration
    docker.return_value = inventory
    with pytest.raises(RuntimeError, match="inventory"):
        resource._check_migration_mount_targets(None, [volume("data-volume")])
    shell.assert_not_called()


def test_copy_specific_volume_checks_generated_destination(migration):
    resource, docker, shell = migration
    mount = volume("data-volume", copy_target_volume="dockerpilot-copy-123")
    docker.return_value = "data-volume"
    resource._check_migration_mount_targets(None, [mount])
    docker.return_value = "dockerpilot-copy-123"
    with pytest.raises(RuntimeError, match="Target volume already exists"):
        resource._check_migration_mount_targets(None, [mount])
    shell.assert_not_called()


def test_exact_volume_match_only(migration):
    resource, docker, _ = migration
    docker.return_value = "data-volume-old\n"
    resource._check_migration_mount_targets(None, [volume("data-volume")])


@pytest.mark.parametrize("response", ["EXISTS", "", None, "UNKNOWN"])
def test_bind_collision_prevents_all_archiving(migration, response):
    resource, docker, shell = migration
    shell.side_effect = None
    shell.return_value = response
    with pytest.raises(RuntimeError, match="Target bind path exists or cannot be verified"):
        resource._migrate_mount_data_between_servers(
            "demo", {"mounts": [volume("new-volume"), bind("/srv/data")]},
            None, None, Mock(), Mock(),
        )
    assert shell.call_count == 1
    assert "tar " not in shell.call_args.args[1]


def test_real_bind_probe(migration, tmp_path):
    resource, _, shell = migration

    def execute(_target, script):
        return subprocess.run(["sh", "-c", script], check=True, capture_output=True, text=True).stdout

    shell.side_effect = execute
    resource._check_migration_mount_targets(None, [bind(tmp_path / "missing dir" / "data")])
    existing = tmp_path / "existing"
    existing.mkdir()
    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        resource._check_migration_mount_targets(None, [bind(existing)])
    link = tmp_path / "link"
    link.symlink_to(existing, target_is_directory=True)
    with pytest.raises(subprocess.CalledProcessError):
        resource._check_migration_mount_targets(None, [bind(link / "missing")])
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "not-found")
    with pytest.raises(subprocess.CalledProcessError):
        resource._check_migration_mount_targets(None, [bind(dangling)])


@pytest.mark.parametrize("paths", [["/srv/data", "/srv/data/sub"], ["/srv/data", "/srv/data"], ["/srv/../data"], ["relative"]])
def test_overlapping_or_ambiguous_bind_paths_rejected(migration, paths):
    resource, docker, shell = migration
    with pytest.raises(ValueError):
        resource._check_migration_mount_targets(None, [bind(path) for path in paths])
    docker.assert_not_called()
    shell.assert_not_called()


def test_late_volume_collision_blocks_restore(migration):
    resource, docker, shell = migration
    docker.side_effect = ["", "data-volume\n"]
    with pytest.raises(RuntimeError, match="Target volume already exists"):
        resource._migrate_mount_data_between_servers(
            "demo", {"mounts": [volume("data-volume")]}, None, None, Mock(), Mock()
        )
    assert shell.call_count == 1
    assert "tar -cpf" in shell.call_args.args[1]
    assert docker.call_count == 2


def test_repeated_named_volume_is_restored_once(migration):
    resource, docker, shell = migration
    mounts = [volume("data-volume"), {**volume("data-volume"), "destination": "/second"}]
    result = resource._migrate_mount_data_between_servers(
        "demo", {"mounts": mounts}, None, None, Mock(), Mock()
    )
    assert result["total_migrated"] == 2
    assert shell.call_count == 2
    assert "docker volume create" in shell.call_args.args[1]
    assert "|| true" not in shell.call_args.args[1]
