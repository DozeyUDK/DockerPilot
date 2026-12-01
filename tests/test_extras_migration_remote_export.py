"""Remote export must release transfer resources and its temporary archive."""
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
def test_remote_export_cleans_up(export, failure):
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
            resource._export_remote_image({}, "example:test", "/local.tar", progress, cancel)
    else:
        resource._export_remote_image({}, "example:test", "/local.tar", progress, cancel)
    args = shlex.split(docker.call_args.args[1])
    path = args[2]
    assert path.startswith("/tmp/dockerpilot-export-")
    command.assert_called_once_with({}, f"rm -f {path}")
    if failure in (None, "download"):
        sftp.get.assert_called_once_with(path, "/local.tar", callback=progress)
        sftp.close.assert_called_once()
    if failure in (None, "open", "download"):
        ssh.close.assert_called_once()


def test_cleanup_failure_does_not_mask_export_failure(export, caplog):
    resource, _, _, docker, command = export
    docker.side_effect = RuntimeError("export failed")
    command.side_effect = OSError("cleanup failed")
    with pytest.raises(RuntimeError, match="export failed"):
        resource._export_remote_image({}, "example:test", "/local.tar", Mock(), Mock())
    assert "Could not clean remote export" in caplog.text


def test_cancel_before_export_does_not_touch_remote(export):
    resource, _, _, docker, command = export
    with pytest.raises(RuntimeError, match="cancel"):
        resource._export_remote_image({}, "example:test", "/local.tar", Mock(),
                                      Mock(side_effect=RuntimeError("cancel")))
    docker.assert_not_called()
    command.assert_not_called()


def test_remote_exports_use_distinct_paths(export):
    resource, _, _, docker, _ = export
    for _ in range(2):
        resource._export_remote_image({}, "example:test", "/local.tar", Mock(), Mock())
    paths = [shlex.split(call.args[1])[2] for call in docker.call_args_list]
    assert len(set(paths)) == 2
