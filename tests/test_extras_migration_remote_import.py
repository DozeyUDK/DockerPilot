"""Remote import owns its archive and closes transfer resources on every exit."""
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


@pytest.fixture
def importer(tmp_path):
    local = tmp_path / "image.tar"
    local.write_bytes(b"image")
    ssh, sftp, docker, command, connect = (Mock() for _ in range(5))
    connect.return_value = ssh
    ssh.open_sftp.return_value = sftp
    sftp.stat.return_value.st_size = 5
    docker.return_value = ("Loaded image: example:test", "")
    command.side_effect = lambda server, cmd: "fs 100 1 99 1% /tmp" if cmd.startswith("df ") else ""
    resource = create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=command, execute_docker_command_via_ssh=docker,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
        open_ssh_client_for_transfer=connect,
    )()
    return resource, local, ssh, sftp, docker, command, connect


@pytest.mark.parametrize("failure", [None, "probe", "connect", "open", "put", "stat", "size", "cancel", "load"])
def test_remote_import_cleanup(importer, failure):
    resource, local, ssh, sftp, docker, command, connect = importer
    cancel, progress, update = Mock(), Mock(), Mock()
    if failure == "probe":
        command.side_effect = ["fs 100 1 99 1% /tmp", OSError("probe"), ""]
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
        cancel.side_effect = [None, None, None, None, RuntimeError("cancel")]
    elif failure == "load":
        docker.side_effect = RuntimeError(failure)
    if failure:
        with pytest.raises((OSError, RuntimeError), match="File size mismatch" if failure == "size" else failure):
            resource._load_remote_image({}, str(local), progress, cancel, update)
    else:
        assert resource._load_remote_image({}, str(local), progress, cancel, update) == docker.return_value
    calls = [c.args[1] for c in command.call_args_list]
    probe = shlex.split(calls[1])[1]
    assert probe.startswith("/tmp/dockerpilot-import-") and probe.endswith(".tar.test")
    assert calls[2] == f"rm -f {probe}"
    archive = probe.removesuffix(".test")
    if failure in (None, "put", "stat", "size", "cancel", "load"):
        assert calls[-1] == f"rm -f {archive}"
        sftp.put.assert_called_once_with(str(local), archive, callback=progress)
        sftp.close.assert_called_once()
    else:
        assert len(calls) == 3
    if failure not in ("probe", "connect"):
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
        resource._load_remote_image({}, str(local), Mock(), Mock(), Mock())
    command.assert_called_once_with({}, "df -Pm /tmp")
    connect.assert_not_called()
    docker.assert_not_called()


def test_cleanup_failure_preserves_original_error(importer, caplog):
    resource, local, ssh, sftp, docker, command, _ = importer
    sftp.put.side_effect = OSError("upload failed")
    sftp.close.side_effect = OSError("close failed")
    ssh.close.side_effect = OSError("close failed")
    command.side_effect = ["fs 100 1 99 1% /tmp", "", "", OSError("cleanup failed")]
    with pytest.raises(OSError, match="upload failed"):
        resource._load_remote_image({}, str(local), Mock(), Mock(), Mock())
    assert "Could not clean remote import" in caplog.text
    assert "Could not close transfer connection" in caplog.text
    docker.assert_not_called()


def test_imports_use_unique_archives(importer):
    resource, local, _, sftp, _, _, _ = importer
    for _ in range(2):
        resource._load_remote_image({}, str(local), Mock(), Mock(), Mock())
    assert len({c.args[1] for c in sftp.put.call_args_list}) == 2
