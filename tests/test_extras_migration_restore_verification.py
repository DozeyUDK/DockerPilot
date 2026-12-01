"""Read back restored mounts instead of trusting a successful extraction."""
import io
import logging
import os
import shlex
import subprocess
import sys
import tarfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "DockerPilotExtras"))
from backend.resources.migration import create_migration_resource


@pytest.fixture
def resource():
    shell, command, docker = Mock(), Mock(), Mock()
    instance = create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=command, execute_docker_command_via_ssh=docker,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
        execute_shell_script_via_ssh=shell,
    )()
    return instance, shell, command, docker


def write_archive(path, members):
    with tarfile.open(path, "w") as archive:
        for name, kind, value, mode, uid, gid in members:
            info = tarfile.TarInfo(name)
            info.mode, info.uid, info.gid = mode, uid, gid
            if kind == "file":
                info.size = len(value)
                archive.addfile(info, io.BytesIO(value))
            else:
                info.type = {
                    "dir": tarfile.DIRTYPE, "symlink": tarfile.SYMTYPE,
                    "hardlink": tarfile.LNKTYPE, "fifo": tarfile.FIFOTYPE,
                }[kind]
                if kind in ("symlink", "hardlink"):
                    info.linkname = value
                archive.addfile(info)
    return path


def file(name="a", data=b"abc", mode=0o644, uid=1000, gid=1000):
    return name, "file", data, mode, uid, gid


def manifest(instance, path):
    return instance._mount_archive_manifest(str(path), Mock())


def test_order_and_header_encoding_are_not_content_differences(resource, tmp_path):
    instance, *_ = resource
    directory = (".", "dir", "", 0o755, 1000, 1000)
    symlink = ("link", "symlink", "a", 0o777, 1000, 1000)
    first = write_archive(tmp_path / "first", [directory, file(), symlink])
    second = write_archive(tmp_path / "second", [symlink, file("./a"), directory])
    assert manifest(instance, first) == manifest(instance, second)


@pytest.mark.parametrize("changed", [
    file(data=b"abd"), file(mode=0o600), file(uid=0), file(gid=0),
    file(name="b"), ("a", "symlink", "b", 0o777, 1000, 1000),
    ("a", "fifo", "", 0o644, 1000, 1000),
])
def test_content_and_metadata_differences(resource, tmp_path, changed):
    instance, *_ = resource
    first = write_archive(tmp_path / "first", [file()])
    second = write_archive(tmp_path / "second", [changed])
    assert manifest(instance, first) != manifest(instance, second)


def test_hardlink_group_is_independent_of_tar_order(resource, tmp_path):
    instance, *_ = resource
    first = write_archive(tmp_path / "first", [
        file("a"), ("b", "hardlink", "a", 0o644, 1000, 1000),
        ("c", "hardlink", "b", 0o644, 1000, 1000)])
    second = write_archive(tmp_path / "second", [
        file("c"), ("a", "hardlink", "c", 0o644, 1000, 1000),
        ("b", "hardlink", "c", 0o644, 1000, 1000)])
    separate = write_archive(tmp_path / "separate", [file("a"), file("b"), file("c")])
    assert manifest(instance, first) == manifest(instance, second)
    assert manifest(instance, first) != manifest(instance, separate)


@pytest.mark.parametrize("members", [
    [], [file("../escape")], [file("/absolute")], [file(), file("./a")],
    [file(), ("b", "hardlink", "missing", 0o644, 1000, 1000)],
    [file(), ("b", "hardlink", "c", 0o644, 1000, 1000),
     ("c", "hardlink", "b", 0o644, 1000, 1000)],
])
def test_invalid_manifest_fails_closed(resource, tmp_path, members):
    instance, *_ = resource
    with pytest.raises(RuntimeError):
        manifest(instance, write_archive(tmp_path / "invalid", members))


def test_manifest_streams_data_and_checks_cancellation(resource, tmp_path):
    instance, *_ = resource
    path = write_archive(tmp_path / "large", [file(data=b"x" * (3 * 1024 * 1024))])
    cancel = Mock(side_effect=[None, None, RuntimeError("cancelled")])
    with pytest.raises(RuntimeError, match="cancelled"):
        instance._mount_archive_manifest(str(path), cancel)


@pytest.mark.parametrize("kind", ["dir", "file"])
@pytest.mark.parametrize("change", ["none", "content", "extra", "mode", "missing"])
def test_restore_readback_real_tar(resource, tmp_path, kind, change):
    instance, shell, _, _ = resource
    root = tmp_path / "restored data"
    root.mkdir()
    data = root / "data.bin"
    data.write_bytes(b"original")
    source = tmp_path / "source.tar"
    member = "./data.bin" if kind == "file" else "."
    subprocess.run(["tar", "-cpf", str(source), "-C", str(root), member], check=True)
    expected = manifest(instance, source)
    if change == "content":
        data.write_bytes(b"modified")
    elif change == "extra":
        (root / "extra").write_bytes(b"other")
    elif change == "mode":
        data.chmod(0o600 if data.stat().st_mode & 0o777 != 0o600 else 0o644)
    elif change == "missing":
        data.unlink()
    paths = []

    # Shell is simulated, but the readback archive is generated from real files.
    def archive_target(server, command):
        args = shlex.split(command)
        assert server is None
        assert args[args.index("--mount") + 1].endswith(",readonly")
        assert args[-4] == "/verify" and args[-3] == member and args[-2] == ">"
        paths.append(Path(args[-1]))
        subprocess.run(["tar", "-cpf", args[-1], "-C", str(root), member], check=True)
    shell.side_effect = archive_target
    target = data if kind == "file" else root
    if change == "none" or (change == "extra" and kind == "file"):
        instance._verify_restored_mount(None, "bind", str(target), kind, expected, Mock())
    else:
        with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
            instance._verify_restored_mount(None, "bind", str(target), kind, expected, Mock())
    assert paths and all(not p.exists() and not p.parent.exists() for p in paths)


def test_remote_volume_readback_uses_readonly_and_checksum(resource, tmp_path):
    instance, shell, command, docker = resource
    source = write_archive(tmp_path / "source", [file()])
    expected = manifest(instance, source)
    target = {"id": "target"}
    remote = "/tmp/dockerpilot-mount-verify-123/archive.tar"
    instance._new_remote_archive = Mock(return_value=remote)
    instance._seal_remote_archive = Mock()
    instance._cleanup_remote_archive = Mock()
    docker.return_value = "copied-volume"
    instance._archive_sha256 = Mock(return_value="a" * 64)
    local_paths = []
    def download(server, path, local):
        assert server == target and path == remote
        local_paths.append(Path(local))
        Path(local).write_bytes(source.read_bytes())
    instance._download_file_from_server = Mock(side_effect=download)
    instance._verify_restored_mount(target, "volume", "copied-volume", None, expected, Mock())
    args = shlex.split(shell.call_args.args[1])
    assert args[args.index("--mount") + 1] == "type=volume,source=copied-volume,target=/verify,readonly,volume-nocopy"
    assert instance._archive_sha256.call_count == 2
    instance._cleanup_remote_archive.assert_called_once_with(target, remote)
    assert not local_paths[0].parent.exists()
    instance._archive_sha256.side_effect = ["a" * 64, "b" * 64]
    with pytest.raises(RuntimeError, match="verification archive SHA-256"):
        instance._verify_restored_mount(target, "volume", "copied-volume", None, expected, Mock())
    assert instance._cleanup_remote_archive.call_count == 2
    assert not local_paths[-1].parent.exists()


@pytest.mark.parametrize("kind,value,mode", [
    ("symlink", "relative-target", 0o777),
    ("fifo", "", 0o600),
])
def test_nonregular_hardlink_groups_preserve_type_and_metadata(resource, tmp_path, kind, value, mode):
    instance, *_ = resource
    first = write_archive(tmp_path / "first", [
        ("a", kind, value, mode, 1000, 1000),
        ("b", "hardlink", "a", mode, 1000, 1000),
    ])
    reversed_order = write_archive(tmp_path / "reversed", [
        ("b", kind, value, mode, 1000, 1000),
        ("a", "hardlink", "b", mode, 1000, 1000),
    ])
    separate = write_archive(tmp_path / "separate", [
        ("a", kind, value, mode, 1000, 1000),
        ("b", kind, value, mode, 1000, 1000),
    ])
    expected = manifest(instance, first)
    assert expected == manifest(instance, reversed_order)
    assert expected != manifest(instance, separate)
    assert expected["a"] == expected["b"]
    assert expected["a"][0] == kind
    assert expected["a"][1] == (mode, 1000, 1000)
    if kind == "symlink":
        assert expected["a"][2] == value


@pytest.mark.skipif(sys.platform != "linux", reason="GNU TAR and POSIX hardlinked symlinks")
def test_real_tar_hardlinked_symlink_roundtrip(resource, tmp_path):
    instance, *_ = resource
    root = tmp_path / "source"
    root.mkdir()
    (root / "a").symlink_to("missing-target")
    os.link(root / "a", root / "b", follow_symlinks=False)
    assert (root / "a").lstat().st_ino == (root / "b").lstat().st_ino
    first, reversed_order = tmp_path / "first.tar", tmp_path / "reverse.tar"
    subprocess.run(["tar", "-cpf", str(first), "-C", str(root), "a", "b"], check=True)
    subprocess.run(["tar", "-cpf", str(reversed_order), "-C", str(root), "b", "a"], check=True)
    with tarfile.open(first) as archive:
        assert archive.getmember("a").issym()
        assert archive.getmember("b").islnk()
    expected = manifest(instance, first)
    assert expected == manifest(instance, reversed_order)
    restored = tmp_path / "restored"
    restored.mkdir()
    subprocess.run(["tar", "-xpf", str(first), "-C", str(restored)], check=True)
    readback = tmp_path / "readback.tar"
    subprocess.run(["tar", "-cpf", str(readback), "-C", str(restored), "b", "a"], check=True)
    assert expected == manifest(instance, readback)
    assert (restored / "a").is_symlink() and (restored / "b").is_symlink()
    assert (restored / "a").lstat().st_ino == (restored / "b").lstat().st_ino


def test_directory_hardlink_still_rejected(resource, tmp_path):
    instance, *_ = resource
    path = write_archive(tmp_path / "invalid", [
        ("a", "dir", "", 0o755, 1000, 1000),
        ("b", "hardlink", "a", 0o755, 1000, 1000),
    ])
    with pytest.raises(RuntimeError, match="Invalid mount archive hardlink target"):
        manifest(instance, path)


ROOT = (".", "dir", "", 0o755, 1000, 1000)


@pytest.mark.parametrize("members", [
    [ROOT, file("../outside")],
    [ROOT, file("/outside")],
    [ROOT, ("link", "symlink", "/outside", 0o777, 1000, 1000)],
    [ROOT, ("link", "symlink", "../outside", 0o777, 1000, 1000)],
    [ROOT, ("link", "symlink", "safe", 0o777, 1000, 1000), file("link/data")],
    [ROOT, file("regular"), file("regular/child")],
    [ROOT, file("missing-parent/child")],
    [ROOT, file("x", mode=0o4755)],
    [ROOT, ("link", "hardlink", "later", 0o644, 1000, 1000), file("later")],
    [ROOT, file("a"), ("link", "hardlink", "../a", 0o644, 1000, 1000)],
    [ROOT, file("a"), ("link", "hardlink", "/a", 0o644, 1000, 1000)],
    [ROOT, ("link", "symlink", "a", 0o777, 1000, 1000),
     ("alias", "hardlink", "link", 0o777, 1000, 1000), file("alias/child")],
    [file("missing-root")],
])
def test_unsafe_restore_namespace_rejected(resource, tmp_path, members):
    instance, *_ = resource
    path = write_archive(tmp_path / "unsafe.tar", members)
    with pytest.raises(RuntimeError):
        instance._mount_archive_manifest(str(path), Mock(), restore_scope=".")


@pytest.mark.parametrize("members", [
    [ROOT, file("data")],
    [file("data"), file("sibling")],
    [file("different")],
    [("data", "symlink", "sibling", 0o777, 1000, 1000)],
    [("data", "fifo", "", 0o600, 1000, 1000)],
])
def test_single_file_bind_scope_rejects_other_entries(resource, tmp_path, members):
    instance, *_ = resource
    path = write_archive(tmp_path / "unsafe.tar", members)
    with pytest.raises(RuntimeError, match="Single-file bind"):
        instance._mount_archive_manifest(str(path), Mock(), restore_scope="data")


def test_exact_single_file_bind_is_allowed(resource, tmp_path):
    instance, *_ = resource
    path = write_archive(tmp_path / "data.tar", [file("./data")])
    assert set(instance._mount_archive_manifest(str(path), Mock(), restore_scope="data")) == {"data"}


@pytest.mark.parametrize("entry_type", [tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.CONTTYPE])
def test_special_device_or_nonstandard_file_rejected(resource, tmp_path, entry_type):
    instance, *_ = resource
    path = tmp_path / "special.tar"
    with tarfile.open(path, "w") as archive:
        root = tarfile.TarInfo(".")
        root.type = tarfile.DIRTYPE
        archive.addfile(root)
        member = tarfile.TarInfo("special")
        member.type = entry_type
        archive.addfile(member)
    with pytest.raises(RuntimeError, match="Unsupported mount archive entry"):
        instance._mount_archive_manifest(str(path), Mock(), restore_scope=".")


def test_pax_extensions_rejected_for_restore(resource, tmp_path):
    instance, *_ = resource
    path = tmp_path / "pax.tar"
    with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as archive:
        root = tarfile.TarInfo(".")
        root.type = tarfile.DIRTYPE
        root.pax_headers = {"mtime": "1.5"}
        archive.addfile(root)
    with pytest.raises(RuntimeError, match="Unsupported mount archive entry"):
        instance._mount_archive_manifest(str(path), Mock(), restore_scope=".")


def test_safe_relative_links_and_hardlinks_allowed(resource, tmp_path):
    instance, *_ = resource
    directory = ("dir", "dir", "", 0o755, 1000, 1000)
    path = write_archive(tmp_path / "valid.tar", [
        ROOT, directory, file("dir/data"),
        ("link", "symlink", "dir/data", 0o777, 1000, 1000),
        ("alias", "hardlink", "link", 0o777, 1000, 1000),
        ("hard", "hardlink", "dir/data", 0o644, 1000, 1000),
    ])
    result = instance._mount_archive_manifest(str(path), Mock(), restore_scope=".")
    assert result["link"] == result["alias"]
    assert result["hard"] == result["dir/data"]


def _restore_script(instance, mount_type, target_source, bind_kind, archive_path):
    command = instance._mount_restore_command(mount_type, target_source, bind_kind, archive_path)
    argv = shlex.split(command)
    docker = argv[argv.index("docker", argv.index("&&") + 1):]
    if docker[:3] == ["docker", "volume", "create"]:
        docker = docker[docker.index("docker", 1):]
    assert docker[:2] == ["docker", "run"]
    assert docker[docker.index("--network") + 1] == "none"
    assert "--read-only" in docker
    assert docker[docker.index("--cap-drop") + 1] == "MKNOD"
    assert docker[docker.index("--security-opt") + 1] == "no-new-privileges"
    assert "-k" in docker[-3]
    return docker[docker.index("--mount") + 1], docker[-3]


@pytest.mark.parametrize("kind", ["volume", "dir", "file"])
def test_restore_helper_namespace_and_quoting(resource, tmp_path, kind):
    import csv
    instance, *_ = resource
    target = "data-volume" if kind == "volume" else "/srv/data, with spaces"
    mount, script = _restore_script(instance, "volume" if kind == "volume" else "bind",
                                    target, kind, str(tmp_path / "archive.tar"))
    options = next(csv.reader([mount]))
    if kind == "volume":
        assert options == ["type=volume", "source=data-volume", "target=/to", "volume-nocopy"]
    elif kind == "dir":
        assert options == ["type=bind", "source=/srv/data, with spaces", "target=/to"]
    else:
        assert options == ["type=bind", "source=/srv", "target=/to"]
        assert "'./data, with spaces'" in script


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX shell and TAR")
@pytest.mark.parametrize("existing", [None, "file", "hidden", "dangling"])
def test_directory_restore_refuses_existing_destination(resource, tmp_path, existing):
    instance, *_ = resource
    target = tmp_path / "target"
    target.mkdir()
    src = tmp_path / "source"
    src.mkdir()
    (src / "data").write_bytes(b"source")
    archive = tmp_path / "archive.tar"
    subprocess.run(["tar", "-cpf", str(archive), "-C", str(src), "."], check=True)
    instance._mount_archive_manifest(str(archive), Mock(), restore_scope=".")
    if existing == "file":
        (target / "data").write_bytes(b"existing")
    elif existing == "hidden":
        (target / ".hidden").write_bytes(b"existing")
    elif existing == "dangling":
        (target / "link").symlink_to("missing")
    _, script = _restore_script(instance, "volume", "data-volume", None, str(archive))
    script = script.replace("cd /to", "cd " + shlex.quote(str(target)), 1)
    with archive.open("rb") as stream:
        result = subprocess.run(["sh", "-c", script], stdin=stream, capture_output=True)
    if existing:
        assert result.returncode != 0
        assert not (target / "data").exists() or (target / "data").read_bytes() == b"existing"
    else:
        assert result.returncode == 0, result.stderr
        assert (target / "data").read_bytes() == b"source"


def test_root_level_file_bind_refused(resource):
    instance, *_ = resource
    with pytest.raises(RuntimeError, match="Root-level"):
        instance._mount_restore_command("bind", "/config", "file", "/tmp/archive.tar")


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX shell and TAR")
@pytest.mark.parametrize("existing", [None, "file", "symlink"])
def test_file_restore_never_replaces_sibling_or_existing_target(resource, tmp_path, existing):
    instance, *_ = resource
    parent = tmp_path / "target"
    parent.mkdir()
    sibling = parent / "sibling"
    sibling.write_bytes(b"untouched")
    target = parent / "data"
    if existing == "file":
        target.write_bytes(b"existing")
    elif existing == "symlink":
        target.symlink_to(sibling)
    archive = write_archive(tmp_path / "data.tar", [file("./data")])
    instance._mount_archive_manifest(str(archive), Mock(), restore_scope="data")
    _, script = _restore_script(instance, "bind", str(target), "file", str(archive))
    script = script.replace("cd /to", "cd " + shlex.quote(str(parent)), 1)
    with archive.open("rb") as stream:
        result = subprocess.run(["sh", "-c", script], stdin=stream, capture_output=True)
    assert sibling.read_bytes() == b"untouched"
    if existing:
        assert result.returncode != 0
        assert target.is_symlink() if existing == "symlink" else target.read_bytes() == b"existing"
    else:
        assert result.returncode == 0, result.stderr
        assert target.read_bytes() == b"abc"
