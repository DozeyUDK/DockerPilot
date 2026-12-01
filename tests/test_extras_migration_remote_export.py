"""Remote export must release transfer resources and its temporary archive."""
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


@pytest.fixture
def export():
    ssh, sftp, docker, command = Mock(), Mock(), Mock(), Mock()
    ssh.open_sftp.return_value = sftp
    sftp.get.side_effect = lambda remote, local, **kw: Path(local).write_bytes(b"image")
    command.side_effect = lambda server, cmd: (
        hashlib.sha256(b"image").hexdigest() + "  " + shlex.split(cmd)[-1]
        if cmd.startswith("sha256sum ") else ""
    )
    resource = create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=command, execute_docker_command_via_ssh=docker,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
        open_ssh_client_for_transfer=Mock(return_value=ssh),
    )()
    return resource, ssh, sftp, docker, command


@pytest.mark.parametrize("failure", [None, "save", "cancel", "open", "download"])
def test_remote_export_cleans_up(export, failure, tmp_path):
    local = str(tmp_path / "image.tar")
    resource, ssh, sftp, docker, command = export
    cancel, progress = Mock(), Mock()
    if failure == "save":
        docker.side_effect = RuntimeError(failure)
    elif failure == "cancel":
        cancel.side_effect = [None, RuntimeError(failure)]
    elif failure == "open":
        ssh.open_sftp.side_effect = RuntimeError(failure)
    elif failure == "download":
        sftp.get.side_effect = RuntimeError(failure)
    if failure:
        with pytest.raises(RuntimeError, match=failure):
            resource._export_remote_image({}, "example:test", local, progress, cancel)
    else:
        resource._export_remote_image({}, "example:test", local, progress, cancel)
    args = shlex.split(docker.call_args.args[1])
    path = args[2]
    assert path.startswith("/tmp/dockerpilot-export-")
    command.assert_any_call({}, f"rm -f -- {path}")
    command.assert_called_with({}, f"rmdir -- {Path(path).parent}")
    if failure in (None, "download"):
        sftp.get.assert_called_once_with(path, local, callback=progress)
        sftp.close.assert_called_once()
    if failure in (None, "open", "download"):
        ssh.close.assert_called_once()


def test_cleanup_failure_does_not_mask_export_failure(export, caplog, tmp_path):
    resource, _, _, docker, command = export
    docker.side_effect = RuntimeError("export failed")
    command.side_effect = lambda server, cmd: (_ for _ in ()).throw(OSError("cleanup failed")) if cmd.startswith("rm ") else ""
    with pytest.raises(RuntimeError, match="export failed"):
        resource._export_remote_image({}, "example:test", str(tmp_path / "image.tar"), Mock(), Mock())
    assert "Could not clean remote archive" in caplog.text


def test_cancel_before_export_does_not_touch_remote(export):
    resource, _, _, docker, command = export
    with pytest.raises(RuntimeError, match="cancel"):
        resource._export_remote_image({}, "example:test", "/local.tar", Mock(),
                                      Mock(side_effect=RuntimeError("cancel")))
    docker.assert_not_called()
    command.assert_not_called()


def test_remote_exports_use_distinct_paths(export, tmp_path):
    resource, _, _, docker, _ = export
    for _ in range(2):
        resource._export_remote_image({}, "example:test", str(tmp_path / "image.tar"), Mock(), Mock())
    paths = [shlex.split(call.args[1])[2] for call in docker.call_args_list]
    assert len(set(paths)) == 2


@pytest.mark.parametrize("data, message", [(b"imAge", "SHA-256 mismatch"), (b"", "archive is empty")])
def test_corrupt_or_empty_download_rejected(export, tmp_path, data, message):
    resource, _, sftp, _, command = export
    sftp.get.side_effect = lambda remote, local, **kw: Path(local).write_bytes(data)
    local = str(tmp_path / "image.tar")
    with pytest.raises(RuntimeError, match=message):
        resource._export_remote_image({}, "example:test", local, Mock(), Mock())
    remote = sftp.get.call_args.args[0]
    command.assert_any_call({}, f"rm -f -- {remote}")
    command.assert_called_with({}, f"rmdir -- {Path(remote).parent}")


def test_remote_export_returns_original_digest(export, tmp_path):
    resource, _, _, _, _ = export
    assert resource._export_remote_image({}, "example:test", str(tmp_path / "image.tar"), Mock(), Mock()) == hashlib.sha256(b"image").hexdigest()
