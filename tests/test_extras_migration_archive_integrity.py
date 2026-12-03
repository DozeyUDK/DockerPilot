"""Verify mount archives across both transfer legs before restoring any bytes."""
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

SOURCE = {"id": "source"}
TARGET = {"id": "target"}
DATA = b"example archive data"
DIGEST = hashlib.sha256(DATA).hexdigest()


def volume(name):
    return {"type": "volume", "name": name, "destination": "/data"}


@pytest.fixture
def migration():
    docker = Mock(side_effect=lambda server, cmd: shlex.split(cmd)[-1] if cmd.startswith("volume inspect") else "")
    archives = {}

    def command(server, cmd):
        args = shlex.split(cmd)
        if args[0] == "sha256sum":
            path = args[-1]
            return hashlib.sha256(archives[(server["id"], path)]).hexdigest() + "  " + path
        if args[:2] == ["rm", "-f"]:
            archives.pop((server["id"], args[-1]), None)
            return ""
        if args[0] in ("mkdir", "install", "rmdir"):
            return ""
        raise AssertionError(cmd)

    def shell(server, script):
        if script.startswith("vol="):
            path = next(token.split("=", 1)[1].rstrip(";") for token in shlex.split(script)
                        if token.startswith("archive="))
            if server is None:
                Path(path).write_bytes(DATA)
            else:
                archives[(server["id"], path)] = DATA
        return ""

    command = Mock(side_effect=command)
    shell = Mock(side_effect=shell)
    resource = create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=command, execute_docker_command_via_ssh=docker,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
        execute_shell_script_via_ssh=shell,
    )()
    resource._seal_remote_archive = Mock()
    resource._download_file_from_server = Mock(
        side_effect=lambda server, remote, local, **kw: Path(local).write_bytes(archives[(server["id"], remote)]))
    resource._upload_file_to_server = Mock(
        side_effect=lambda server, local, remote, **kw: archives.__setitem__((server["id"], remote), Path(local).read_bytes()))
    resource._mount_archive_manifest = Mock(return_value={"fixture": "archive"})
    resource._verify_restored_mount = Mock()
    return resource, docker, shell, command, archives


def run(resource, source=SOURCE, target=TARGET, mounts=None):
    return resource._migrate_mount_data_between_servers(
        "demo", {"mounts": mounts or [volume("data-volume")]}, source, target, Mock(), Mock())


@pytest.mark.parametrize("source,target", [(None, TARGET), (SOURCE, None), (SOURCE, TARGET)])
def test_verified_archive_restores(migration, source, target):
    resource, docker, shell, command, archives = migration
    assert run(resource, source, target)["total_migrated"] == 1
    assert "docker volume inspect" in shell.call_args_list[0].args[1]
    assert "tar -xpf" in shell.call_args_list[-1].args[1]
    assert not archives


@pytest.mark.parametrize("leg", ["download", "upload"])
def test_same_size_corruption_blocks_restore(migration, leg):
    resource, docker, shell, command, archives = migration
    corrupt = b"x" * len(DATA)
    if leg == "download":
        resource._download_file_from_server.side_effect = lambda server, remote, local, **kw: Path(local).write_bytes(corrupt)
    else:
        resource._upload_file_to_server.side_effect = lambda server, local, remote, **kw: archives.__setitem__((server["id"], remote), corrupt)
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        run(resource)
    assert shell.call_count == 1
    if leg == "download":
        resource._upload_file_to_server.assert_not_called()
    assert not archives


@pytest.mark.parametrize("bad", ["", None, "a" * 64, "a" * 64 + "  /wrong", "invalid"])
def test_malformed_remote_checksum_fails_closed(migration, bad):
    resource, _, shell, command, _ = migration
    command.side_effect = None
    command.return_value = bad
    with pytest.raises(RuntimeError, match="Invalid remote archive SHA-256"):
        run(resource)
    resource._download_file_from_server.assert_not_called()
    assert shell.call_count == 1


@pytest.mark.parametrize("missing", ["", None, "other-volume"])
def test_missing_source_volume_blocks_all_archiving(migration, missing):
    resource, docker, shell, _, _ = migration
    def inspect(server, cmd):
        args = shlex.split(cmd)
        if args[:2] == ["volume", "inspect"]:
            return missing if args[-1] == "z-missing" else args[-1]
        return ""
    docker.side_effect = inspect
    with pytest.raises(RuntimeError, match="Source volume missing"):
        run(resource, mounts=[volume("a-present"), volume("z-missing")])
    shell.assert_not_called()


def test_source_volume_disappears_before_archive(migration):
    resource, docker, shell, _, _ = migration
    docker.side_effect = ["", "data-volume", ""]
    with pytest.raises(RuntimeError, match="Source volume missing"):
        run(resource)
    shell.assert_not_called()


def test_local_sha256_streaming_and_cancellation(migration, tmp_path):
    resource, _, _, _, _ = migration
    path = tmp_path / "archive.tar"
    data = b"x" * (2 * 1024 * 1024 + 1)
    path.write_bytes(data)
    cancel = Mock()
    assert resource._archive_sha256(None, str(path), cancel) == hashlib.sha256(data).hexdigest()
    assert cancel.call_count >= 4
    cancel.side_effect = RuntimeError("cancelled")
    with pytest.raises(RuntimeError, match="cancelled"):
        resource._archive_sha256(None, str(path), cancel)


@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_source_guard_blocks_restore_and_cleans_archives(migration, fail_at):
    resource, docker, shell, command, archives = migration
    guard = Mock(side_effect=[None] * (fail_at - 1) + [RuntimeError("source changed")])
    with pytest.raises(RuntimeError, match="source changed"):
        resource._migrate_mount_data_between_servers(
            "demo", {"mounts": [volume("data-volume")]}, SOURCE, TARGET,
            Mock(), Mock(), source_data_guard=guard,
        )
    assert guard.call_count == fail_at
    assert not any("tar -xpf" in call.args[1] for call in shell.call_args_list)
    assert not archives
    if fail_at <= 2:
        resource._upload_file_to_server.assert_not_called()


def test_source_guard_covers_all_archives(migration):
    resource, docker, shell, command, archives = migration
    guard = Mock()
    result = resource._migrate_mount_data_between_servers(
        "demo", {"mounts": [volume("one-volume"), volume("two-volume")]},
        SOURCE, TARGET, Mock(), Mock(), source_data_guard=guard,
    )
    assert result["total_migrated"] == 2
    assert guard.call_count == 6
    assert not archives


def test_invalid_source_manifest_blocks_target_writes(migration):
    resource, _, shell, _, archives = migration
    resource._mount_archive_manifest.side_effect = RuntimeError("invalid manifest")
    with pytest.raises(RuntimeError, match="invalid manifest"):
        run(resource)
    resource._upload_file_to_server.assert_not_called()
    resource._verify_restored_mount.assert_not_called()
    assert shell.call_count == 1
    assert not archives


def test_restore_verification_failure_blocks_next_mount(migration):
    resource, _, shell, _, archives = migration
    resource._verify_restored_mount.side_effect = RuntimeError("restored contents differ")
    with pytest.raises(RuntimeError, match="restored contents differ"):
        run(resource, mounts=[volume("first-volume"), volume("second-volume")])
    resource._verify_restored_mount.assert_called_once()
    assert resource._verify_restored_mount.call_args.args[2] == "first-volume"
    assert sum("tar -xpf" in call.args[1] for call in shell.call_args_list) == 1
    assert not archives


def test_copy_volume_verifies_actual_destination_name(migration):
    resource, _, _, _, archives = migration
    mount = {**volume("source-volume"), "copy_target_volume": "new-copy-volume"}
    assert run(resource, mounts=[mount])["total_migrated"] == 1
    resource._verify_restored_mount.assert_called_once()
    assert resource._verify_restored_mount.call_args.args[2] == "new-copy-volume"
    assert not archives


@pytest.mark.parametrize("failure,stage", [("restore", "attempted"), ("verify", "restored"), (None, "verified")])
def test_recovery_records_target_mount_stage(migration, failure, stage):
    from backend.services.migration_recovery import MigrationRecovery
    resource, _, shell, _, archives = migration
    ledger = MigrationRecovery()
    mount = {**volume("source-volume"), "copy_target_volume": "new-copy-volume"}
    if failure == "restore":
        original = shell.side_effect

        def fail_restore(server, script):
            if "tar -xpf" in script:
                raise RuntimeError("restore failed")
            return original(server, script)
        shell.side_effect = fail_restore
    elif failure == "verify":
        resource._verify_restored_mount.side_effect = RuntimeError("verify failed")

    def transfer():
        return resource._migrate_mount_data_between_servers(
            "demo", {"mounts": [mount]}, SOURCE, TARGET, Mock(), Mock(), recovery=ledger
        )

    if failure:
        with pytest.raises(RuntimeError, match=failure):
            transfer()
    else:
        assert transfer()["total_migrated"] == 1
    assert ledger.report()["resources"] == [
        {"kind": "volume", "reference": "new-copy-volume", "stage": stage}
    ]
    assert not archives


def test_real_unsafe_tar_is_blocked_before_target_upload(migration):
    import io
    import tarfile

    resource, _, shell, _, archives = migration
    del resource._mount_archive_manifest

    def archive_source(server, script):
        assert server is None and script.startswith("vol=")
        path = next(token.split("=", 1)[1].rstrip(";") for token in shlex.split(script)
                    if token.startswith("archive="))
        with tarfile.open(path, "w") as archive:
            root = tarfile.TarInfo(".")
            root.type = tarfile.DIRTYPE
            archive.addfile(root)
            member = tarfile.TarInfo("link")
            member.type = tarfile.SYMTYPE
            member.linkname = "inside"
            archive.addfile(member)
            member = tarfile.TarInfo("link/data")
            member.size = 4
            archive.addfile(member, io.BytesIO(b"data"))
        return ""

    shell.side_effect = archive_source
    with pytest.raises(RuntimeError, match="unsafe or missing parent"):
        run(resource, source=None, target=TARGET)
    resource._upload_file_to_server.assert_not_called()
    resource._verify_restored_mount.assert_not_called()
    assert shell.call_count == 1
    assert not archives


def test_copy_repeated_target_volume_restored_only_once(migration):
    resource, _, shell, _, archives = migration
    mounts = [
        {**volume("source-volume"), "copy_target_volume": "dockerpilot-copy-123"},
        {**volume("source-volume"), "copy_target_volume": "dockerpilot-copy-123",
         "destination": "/second"},
    ]
    result = run(resource, mounts=mounts)
    assert result["total_migrated"] == 2
    assert len(result["migrated"]) == 2
    assert result["migrated"][1]["archive_size_bytes"] == 0
    assert sum("tar -xpf" in call.args[1] for call in shell.call_args_list) == 1
    resource._verify_restored_mount.assert_called_once()
    assert not archives


def test_distinct_source_volumes_cannot_share_generated_target(migration):
    resource, docker, shell, _, archives = migration
    mounts = [
        {**volume("source-first"), "copy_target_volume": "dockerpilot-copy-123"},
        {**volume("source-second"), "copy_target_volume": "dockerpilot-copy-123",
         "destination": "/second"},
    ]
    with pytest.raises(ValueError, match="Different source volumes"):
        run(resource, mounts=mounts)
    docker.assert_not_called()
    shell.assert_not_called()
    resource._upload_file_to_server.assert_not_called()
    assert not archives
