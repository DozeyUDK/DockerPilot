"""Remote import owns its archive and closes transfer resources on every exit."""
import hashlib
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


DIGEST = hashlib.sha256(b"image").hexdigest()


@pytest.fixture
def importer(tmp_path):
    local = tmp_path / "image.tar"
    local.write_bytes(b"image")
    ssh, sftp, docker, command, connect = (Mock() for _ in range(5))
    connect.return_value = ssh
    ssh.open_sftp.return_value = sftp
    sftp.stat.return_value.st_size = 5
    docker.return_value = ("Loaded image: example:test", "")
    def remote_command(server, cmd):
        if cmd.startswith("df "):
            return "fs 100 1 99 1% /tmp"
        if cmd.startswith("sha256sum "):
            return DIGEST + "  " + shlex.split(cmd)[-1]
        return ""
    command.side_effect = remote_command
    resource = create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=command, execute_docker_command_via_ssh=docker,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
        open_ssh_client_for_transfer=connect,
    )()
    return resource, local, ssh, sftp, docker, command, connect


@pytest.mark.parametrize("failure", [None, "mkdir", "connect", "open", "put", "stat", "size", "cancel", "load"])
def test_remote_import_cleanup(importer, failure):
    resource, local, ssh, sftp, docker, command, connect = importer
    cancel, progress, update = Mock(), Mock(), Mock()
    if failure == "mkdir":
        command.side_effect = ["fs 100 1 99 1% /tmp", OSError("mkdir")]
    elif failure == "connect":
        connect.side_effect = OSError(failure)
    elif failure == "open":
        ssh.open_sftp.side_effect = OSError(failure)
    elif failure == "put":
        sftp.put.side_effect = OSError(failure)
    elif failure == "stat":
        sftp.stat.side_effect = OSError(failure)
    elif failure == "size":
        sftp.stat.return_value.st_size = 4
    elif failure == "cancel":
        cancel.side_effect = [None] * 6 + [RuntimeError("cancel")]
    elif failure == "load":
        docker.side_effect = RuntimeError(failure)
    if failure:
        with pytest.raises((OSError, RuntimeError), match="File size mismatch" if failure == "size" else failure):
            resource._load_remote_image({}, str(local), progress, cancel, update, expected_sha256=DIGEST)
    else:
        assert resource._load_remote_image({}, str(local), progress, cancel, update, expected_sha256=DIGEST) == docker.return_value
    calls = [c.args[1] for c in command.call_args_list]
    directory = shlex.split(calls[1])[-1]
    assert directory.startswith("/tmp/dockerpilot-import-")
    assert calls[1] == f"mkdir -m 700 -- {directory}"
    archive = directory + "/archive.tar"
    if failure == "mkdir":
        assert len(calls) == 2
    else:
        assert calls[2] == f"install -m 600 -- /dev/null {archive}"
        assert calls[-2:] == [f"rm -f -- {archive}", f"rmdir -- {directory}"]
    if failure in (None, "put", "stat", "size", "cancel", "load"):
        sftp.put.assert_called_once_with(str(local), archive, callback=progress)
        sftp.close.assert_called_once()
    if failure not in ("mkdir", "connect"):
        ssh.close.assert_called_once()
    if failure not in (None, "load"):
        docker.assert_not_called()
    else:
        docker.assert_called_once_with({}, f"load -i {archive}", return_stderr=True)


def test_low_disk_does_not_open_or_write(importer):
    resource, local, _, _, docker, command, connect = importer
    command.side_effect = None
    command.return_value = "fs 100 100 0 100% /tmp"
    with pytest.raises(RuntimeError, match="Insufficient disk space"):
        resource._load_remote_image({}, str(local), Mock(), Mock(), Mock(), expected_sha256=DIGEST)
    command.assert_called_once_with({}, "df -Pm /tmp")
    connect.assert_not_called()
    docker.assert_not_called()


def test_cleanup_failure_preserves_original_error(importer, caplog):
    resource, local, ssh, sftp, docker, command, _ = importer
    sftp.put.side_effect = OSError("upload failed")
    sftp.close.side_effect = OSError("close failed")
    ssh.close.side_effect = OSError("close failed")
    command.side_effect = ["fs 100 1 99 1% /tmp", "", "", OSError("cleanup failed"), ""]
    with pytest.raises(OSError, match="upload failed"):
        resource._load_remote_image({}, str(local), Mock(), Mock(), Mock(), expected_sha256=DIGEST)
    assert "Could not clean remote archive" in caplog.text
    assert "Could not close transfer connection" in caplog.text
    docker.assert_not_called()


def test_imports_use_unique_archives(importer):
    resource, local, _, sftp, _, _, _ = importer
    for _ in range(2):
        resource._load_remote_image({}, str(local), Mock(), Mock(), Mock(), expected_sha256=DIGEST)
    assert len({c.args[1] for c in sftp.put.call_args_list}) == 2


@pytest.mark.parametrize("response", ["mismatch", "malformed"])
def test_remote_checksum_blocks_load_and_cleans_archive(importer, response):
    resource, local, ssh, sftp, docker, command, _ = importer
    normal = command.side_effect

    def remote(server, cmd):
        if cmd.startswith("sha256sum "):
            if response == "malformed":
                return "garbage"
            return "a" * 64 + "  " + shlex.split(cmd)[-1]
        return normal(server, cmd)

    command.side_effect = remote
    with pytest.raises(RuntimeError, match="SHA-256"):
        resource._load_remote_image({}, str(local), Mock(), Mock(), Mock(), expected_sha256=DIGEST)
    archive = sftp.put.call_args.args[1]
    command.assert_any_call({}, f"rm -f -- {archive}")
    command.assert_called_with({}, f"rmdir -- {Path(archive).parent}")
    docker.assert_not_called()
    sftp.close.assert_called_once()
    ssh.close.assert_called_once()


@pytest.mark.parametrize("data, expected, message", [
    (b"imAge", DIGEST, "SHA-256 mismatch"),
    (b"", DIGEST, "archive is empty"),
    (b"image", None, "Invalid expected"),
])
def test_invalid_local_archive_does_not_touch_target(importer, data, expected, message):
    resource, local, _, _, docker, command, connect = importer
    local.write_bytes(data)
    with pytest.raises(RuntimeError, match=message):
        resource._load_remote_image({}, str(local), Mock(), Mock(), Mock(), expected_sha256=expected)
    command.assert_not_called()
    connect.assert_not_called()
    docker.assert_not_called()
