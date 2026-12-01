"""Private staging protects sensitive migration archives from other host users."""
import logging
import os
import shlex
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "DockerPilotExtras"))
from backend.resources import migration

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="POSIX archive staging")


@pytest.fixture
def resource():
    def command(_server, cmd):
        return subprocess.run(
            shlex.split(cmd), check=True, capture_output=True, text=True
        ).stdout

    def script(_server, cmd):
        return subprocess.run(
            ["sh", "-c", cmd], check=True, capture_output=True, text=True
        ).stdout

    return migration.create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=command, execute_docker_command_via_ssh=Mock(),
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
        execute_shell_script_via_ssh=script,
    )()


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.parametrize("mask", [0o000, 0o022, 0o077])
def test_local_archive_private_from_creation(resource, mask):
    previous = os.umask(mask)
    try:
        path = Path(resource._new_local_archive())
    finally:
        os.umask(previous)
    try:
        assert mode(path) == 0o600
        assert mode(path.parent) == 0o700
        path.write_bytes(b"private")
        assert mode(path) == 0o600
    finally:
        resource._cleanup_local_archive(str(path))
    assert not path.parent.exists()


def test_remote_archive_private_from_creation(resource):
    previous = os.umask(0)
    try:
        path = Path(resource._new_remote_archive({"id": "test"}, "test"))
    finally:
        os.umask(previous)
    try:
        assert mode(path) == 0o600
        assert mode(path.parent) == 0o700
        path.chmod(0o644)
        resource._seal_remote_archive({"id": "test"}, str(path))
        assert mode(path) == 0o600
    finally:
        resource._cleanup_remote_archive({"id": "test"}, str(path))
    assert not path.parent.exists()


def test_existing_remote_directory_not_removed(resource, monkeypatch):
    identifier = migration.uuid.uuid4()
    monkeypatch.setattr(migration.uuid, "uuid4", lambda: identifier)
    directory = Path(f"/tmp/dockerpilot-test-{identifier.hex}")
    directory.mkdir(mode=0o700)
    existing = directory / "archive.tar"
    existing.write_bytes(b"do not touch")
    try:
        with pytest.raises(subprocess.CalledProcessError):
            resource._new_remote_archive({"id": "test"}, "test")
        assert existing.read_bytes() == b"do not touch"
    finally:
        existing.unlink()
        directory.rmdir()


@pytest.mark.parametrize("remote", [False, True])
def test_sealing_refuses_symlink(resource, tmp_path, remote):
    victim = tmp_path / "victim"
    victim.write_bytes(b"unchanged")
    victim.chmod(0o644)
    link = tmp_path / "archive.tar"
    link.symlink_to(victim)
    with pytest.raises((OSError, RuntimeError, subprocess.CalledProcessError)):
        if remote:
            resource._seal_remote_archive({"id": "test"}, str(link))
        else:
            resource._seal_local_archive(str(link))
    assert mode(victim) == 0o644
    assert victim.read_bytes() == b"unchanged"


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_local_checksum_rejects_nonregular_archive(resource, tmp_path, kind):
    path = tmp_path / "archive.tar"
    if kind == "fifo":
        os.mkfifo(path)
    else:
        path.symlink_to(tmp_path / "missing")
    with pytest.raises((OSError, RuntimeError)):
        resource._archive_sha256(None, str(path), Mock())


def test_cleanup_does_not_remove_unexpected_files(resource):
    path = Path(resource._new_local_archive())
    other = path.parent / "unexpected"
    other.write_bytes(b"preserve")
    try:
        resource._cleanup_local_archive(str(path))
        assert not path.exists()
        assert other.read_bytes() == b"preserve"
    finally:
        other.unlink()
        path.parent.rmdir()


def test_remote_preallocation_failure_cleans_owned_directory(monkeypatch, tmp_path):
    identifier = migration.uuid.uuid4()
    monkeypatch.setattr(migration.uuid, "uuid4", lambda: identifier)
    directory = Path(f"/tmp/dockerpilot-test-{identifier.hex}")
    calls = []

    def command(_server, cmd):
        calls.append(cmd)
        if cmd.startswith("install "):
            raise OSError("preallocation failed")
        return subprocess.run(shlex.split(cmd), check=True, capture_output=True, text=True).stdout

    resource = migration.create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=command, execute_docker_command_via_ssh=Mock(),
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
    )()
    with pytest.raises(OSError, match="preallocation failed"):
        resource._new_remote_archive({"id": "test"}, "test")
    assert not directory.exists()
    assert calls[-1] == f"rmdir -- {directory}"
