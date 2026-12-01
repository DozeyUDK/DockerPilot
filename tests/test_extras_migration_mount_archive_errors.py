"""Mount archive errors must fail closed and release temporary archives."""
import logging
import os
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

SOURCE = {"id": "source"}
TARGET = {"id": "target"}
VOLUME = {"type": "volume", "name": "data-volume", "destination": "/data"}


@pytest.fixture
def migration():
    docker = Mock(return_value="")
    shell = Mock(return_value="")
    command = Mock()
    resource = create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=command, execute_docker_command_via_ssh=docker,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
        execute_shell_script_via_ssh=shell,
    )()
    resource._check_migration_mount_targets = Mock()
    resource._download_file_from_server = Mock(
        side_effect=lambda server, remote, local, **kw: Path(local).write_bytes(b"archive"))
    resource._upload_file_to_server = Mock()
    resource._require_source_volume = Mock()
    resource._seal_remote_archive = Mock()
    resource._archive_sha256 = Mock(return_value="a" * 64)
    resource._mount_archive_manifest = Mock(return_value={"fixture": "archive"})
    resource._verify_restored_mount = Mock()
    return resource, shell, command


@pytest.mark.parametrize("failure", [None, "archive", "download", "empty", "upload", "restore"])
def test_remote_archive_cleanup(migration, failure):
    resource, shell, command = migration
    if failure == "archive":
        shell.side_effect = RuntimeError(failure)
    elif failure == "download":
        resource._download_file_from_server.side_effect = RuntimeError(failure)
    elif failure == "empty":
        resource._download_file_from_server.side_effect = None
    elif failure == "upload":
        resource._upload_file_to_server.side_effect = RuntimeError(failure)
    elif failure == "restore":
        shell.side_effect = ["", RuntimeError(failure)]
    if failure:
        with pytest.raises(RuntimeError, match=failure):
            resource._migrate_mount_data_between_servers(
                "demo", {"mounts": [VOLUME]}, SOURCE, TARGET, Mock(), Mock())
    else:
        result = resource._migrate_mount_data_between_servers(
            "demo", {"mounts": [VOLUME]}, SOURCE, TARGET, Mock(), Mock())
        assert result["total_migrated"] == 1
    source_path = next(token.split("=", 1)[1].rstrip(";") for token in
                       shlex.split(shell.call_args_list[0].args[1]) if token.startswith("archive="))
    assert source_path.startswith("/tmp/dockerpilot-mount-source-")
    command.assert_any_call(SOURCE, f"rm -f -- {source_path}")
    if failure not in ("archive", "download", "empty"):
        upload = resource._upload_file_to_server.call_args.args
        assert upload[2].startswith("/tmp/dockerpilot-mount-target-")
        assert upload[2] != source_path
        command.assert_any_call(TARGET, f"rm -f -- {upload[2]}")
        assert not Path(upload[1]).exists()
    else:
        resource._upload_file_to_server.assert_not_called()
        assert command.call_count == 4
    if failure not in (None, "restore"):
        assert shell.call_count == 1


@pytest.mark.parametrize("kind", ["file", "dir"])
def test_tar_failure_not_masked_by_marker(migration, tmp_path, kind):
    resource, shell, _ = migration
    source = tmp_path / "source"
    if kind == "file":
        source.write_text("test")
    else:
        source.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    tar = fake_bin / "tar"
    tar.write_text("#!/bin/sh\nexit 42\n")
    tar.chmod(0o700)
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    shell.side_effect = lambda server, script: subprocess.run(
        ["sh", "-c", script], env=env, capture_output=True, text=True, check=True).stdout
    with pytest.raises(subprocess.CalledProcessError) as error:
        resource._migrate_mount_data_between_servers(
            "demo", {"mounts": [{"type": "bind", "source": str(source), "destination": "/data"}]},
            None, TARGET, Mock(), Mock())
    assert error.value.returncode == 42
    resource._upload_file_to_server.assert_not_called()
    assert shell.call_count == 1


def test_bind_restore_failure_not_retried(migration):
    resource, shell, _ = migration
    shell.side_effect = ["__MOUNT_KIND__:dir", RuntimeError("restore failed")]
    with pytest.raises(RuntimeError, match="restore failed"):
        resource._migrate_mount_data_between_servers(
            "demo", {"mounts": [{"type": "bind", "source": "/srv/data", "destination": "/data"}]},
            SOURCE, TARGET, Mock(), Mock())
    assert shell.call_count == 2
    assert " < /tmp/dockerpilot-mount-target-" in shell.call_args.args[1]


def test_cleanup_failure_preserves_archive_error(migration, caplog):
    resource, shell, command = migration
    shell.side_effect = RuntimeError("archive failed")
    command.side_effect = lambda server, cmd: (_ for _ in ()).throw(OSError("cleanup failed")) if cmd.startswith("rm ") else ""
    with pytest.raises(RuntimeError, match="archive failed"):
        resource._migrate_mount_data_between_servers(
            "demo", {"mounts": [VOLUME]}, SOURCE, TARGET, Mock(), Mock())
    assert "Could not clean remote archive" in caplog.text
