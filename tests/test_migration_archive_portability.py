"""Local staging works on Windows without POSIX-only APIs."""
import hashlib
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "DockerPilotExtras"))
from backend.resources import migration


@pytest.fixture
def resource():
    command = Mock()
    instance = migration.create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=command, execute_docker_command_via_ssh=Mock(),
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
    )()
    instance.test_command = command
    return instance


def exercise_archive(resource):
    path = Path(resource._new_local_archive())
    try:
        # CRLF and 0x1a detect accidental Windows text-mode handling.
        payload = b"archive\r\n\x1a\x00"
        path.write_bytes(payload)
        resource._seal_local_archive(str(path))
        assert resource._archive_sha256(None, str(path), Mock()) == hashlib.sha256(payload).hexdigest()
    finally:
        resource._cleanup_local_archive(str(path))
    assert not path.parent.exists()


def test_native_archive_lifecycle(resource):
    exercise_archive(resource)


def test_archive_lifecycle_without_posix_apis(resource, monkeypatch):
    # Simulate the missing APIs without modifying global os.name (which pathlib uses).
    import types
    portable_os = types.SimpleNamespace(**vars(os))
    portable_os.name = "nt"
    for name in ("fchmod", "O_NOFOLLOW", "O_NONBLOCK"):
        if hasattr(portable_os, name):
            delattr(portable_os, name)
    monkeypatch.setattr(migration, "os", portable_os)
    exercise_archive(resource)


def test_local_archive_rejects_directory(resource, tmp_path):
    with pytest.raises(RuntimeError, match="not a regular file"):
        resource._archive_sha256(None, str(tmp_path), Mock())


def test_remote_cleanup_uses_posix_paths(resource):
    # A Linux remote path must not be interpreted by the orchestrator's OS.
    resource._cleanup_remote_archive({"id": "remote"}, "/tmp/dockerpilot-import-example/archive.tar")
    assert resource.test_command.call_args_list[-1].args[1] == "rmdir -- /tmp/dockerpilot-import-example"
