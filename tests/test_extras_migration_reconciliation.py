"""Read-only reconciliation must not infer ownership or absence from failures."""
import json
import os
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "DockerPilotExtras"))
from backend.services.migration_recovery import MigrationRecovery, RecoveryJournal, RecoveryJournalError
from backend.services.migration_reconciliation import list_journals, read_journal, reconcile_journal
from backend.resources.migration_recovery import create_recovery_resources

CID = "a" * 64
OTHER = "b" * 64
IMAGE = "sha256:" + "c" * 64


@pytest.fixture
def saved(tmp_path):
    journal = RecoveryJournal(tmp_path / "recovery", "source", "target")
    ledger = MigrationRecovery(journal)
    ledger.record("image", IMAGE, "verified")
    ledger.record("container", "app", "id_returned", container_id=CID)
    ledger.record("volume", "data", "restored")
    ledger.record("bind", "/srv/data with spaces", "attempted")
    return journal


def test_reads_abandoned_journal_without_modifying_it(saved):
    path = saved.directory / (saved.id + ".json")
    before = path.read_bytes()
    result = read_journal(saved.directory, saved.id)
    assert result["status"] == "in_progress"
    assert result["recovery"]["ownership_confirmed"] is False
    assert list_journals(saved.directory)["journals"][0]["journal_id"] == saved.id
    assert path.read_bytes() == before


@pytest.mark.parametrize("journal_id", ["../escape", "a" * 31, "A" * 32, "/etc/passwd"])
def test_invalid_id_rejected(saved, journal_id):
    with pytest.raises(ValueError):
        read_journal(saved.directory, journal_id)


@pytest.mark.parametrize("bad", ["schema", "id", "status", "nested_id", "json"])
def test_corrupt_record_is_unreadable(saved, bad):
    path = saved.directory / (saved.id + ".json")
    data = json.loads(path.read_text())
    if bad == "schema":
        data["schema_version"] = True
    elif bad == "id":
        data["journal_id"] = "d" * 32
    elif bad == "status":
        data["status"] = "removed"
    elif bad == "nested_id":
        data["recovery"]["journal_id"] = "d" * 32
    path.write_text("invalid json" if bad == "json" else json.dumps(data))
    with pytest.raises((ValueError, RecoveryJournalError)):
        read_journal(saved.directory, saved.id)
    assert list_journals(saved.directory)["journals"] == [
        {"journal_id": saved.id, "status": "unreadable"}
    ]


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX file safety")
@pytest.mark.parametrize("kind", ["symlink", "fifo", "public", "oversize"])
def test_unsafe_journal_file_rejected(saved, kind, tmp_path):
    path = saved.directory / (saved.id + ".json")
    if kind == "public":
        path.chmod(0o644)
    elif kind == "oversize":
        with path.open("wb") as stream:
            stream.truncate(2 * 1024 * 1024 + 1)
    else:
        path.unlink()
        if kind == "symlink":
            path.symlink_to(tmp_path / "not-readable")
        else:
            os.mkfifo(path, 0o600)
    with pytest.raises(RecoveryJournalError):
        read_journal(saved.directory, saved.id)


def test_pagination_and_missing_directory(tmp_path):
    directory = tmp_path / "recovery"
    assert list_journals(directory) == {"journals": [], "next_cursor": None}
    directory.mkdir(mode=0o700)
    for i in range(101):
        path = directory / f"{i:032x}.json"
        path.write_text("bad")
        path.chmod(0o600)
    first = list_journals(directory)
    assert len(first["journals"]) == 100
    second = list_journals(directory, after=first["next_cursor"])
    assert len(second["journals"]) == 1
    assert second["next_cursor"] is None
    with pytest.raises(ValueError):
        list_journals(directory, after="../bad")


def observe(saved, *, containers=None, images=IMAGE, volumes="data", bind="41ed", fail=None):
    journal = read_journal(saved.directory, saved.id)
    server = {"id": "target"}
    def execute(target, command):
        assert target == server
        kind = shlex.split(command)[0]
        if kind == fail:
            raise OSError("raw-secret")
        return {
            "info": "engine-123",
            "image": images,
            "volume": volumes,
            "container": containers if containers is not None else json.dumps(CID) + ' "app"',
        }[kind]
    docker = Mock(side_effect=execute)
    command = Mock(return_value=bind)
    result = reconcile_journal(journal, lambda: {"servers": [server]}, docker, command)
    return result, docker, command


def test_observations_are_read_only_and_not_ownership(saved):
    result, docker, command = observe(saved)
    assert result["target_status"] == "observed_unverified_engine"
    assert result["target_identity_verified"] is False
    assert result["ownership_confirmed"] is False
    assert [entry["presence"] for entry in result["observations"]] == [
        "present", "id_present", "present", "host_path_present"
    ]
    assert result["observations"][1]["name_matches"] is True
    assert shlex.split(command.call_args.args[1]) == [
        "stat", "--format=%f", "--", "/srv/data with spaces"
    ]
    assert {shlex.split(call.args[1])[0] for call in docker.call_args_list} == {
        "info", "image", "volume", "container"
    }


@pytest.mark.parametrize("inventory,expected", [
    ('"' + OTHER + '" "app"', "different_id"),
    ('"' + CID + '" "renamed"', "id_present"),
    ("", "not_observed"),
    ("malformed", "unknown"),
])
def test_container_identity_not_inferred_from_name(saved, inventory, expected):
    result, _, _ = observe(saved, containers=inventory)
    entry = result["observations"][1]
    assert entry["presence"] == expected
    if inventory.endswith('"renamed"'):
        assert entry["name_matches"] is False


def test_inventory_failure_and_empty_inventory_are_distinct(saved):
    result, _, _ = observe(saved, images="", fail="volume", bind="bad stat")
    assert [entry["presence"] for entry in result["observations"]] == [
        "not_observed", "id_present", "unknown", "unknown"
    ]
    assert "raw-secret" not in repr(result)


def test_target_unavailable_returns_unknown_without_more_probes(saved):
    result, docker, command = observe(saved, fail="info")
    assert result["target_status"] == "unavailable"
    assert all(entry["presence"] == "unknown" for entry in result["observations"])
    assert docker.call_count == 1
    command.assert_not_called()


def test_deleted_registration_never_probes_another_host(saved):
    docker, command = Mock(), Mock()
    result = reconcile_journal(read_journal(saved.directory, saved.id),
                               lambda: {"servers": [{"id": "other"}]}, docker, command)
    assert result["target_status"] == "unavailable"
    docker.assert_not_called()
    command.assert_not_called()


def test_detail_is_local_only_unless_explicitly_requested(saved):
    request = SimpleNamespace(args={})
    docker, command = Mock(), Mock()
    collection, detail = create_recovery_resources(
        Resource=object, request=request, directory=saved.directory,
        load_servers_config=lambda: {"servers": []}, execute_docker=docker,
        execute_command=command, access_allowed=lambda: True,
    )
    assert collection().get()["journals"][0]["journal_id"] == saved.id
    assert detail().get(saved.id)["status"] == "in_progress"
    docker.assert_not_called()
    command.assert_not_called()
    request.args["reconcile"] = "true"
    assert detail().get(saved.id)["target_status"] == "unavailable"
    assert detail().get("bad")[1] == 400
    assert detail().get("d" * 32)[1] == 404


def test_demo_access_denied_before_files_or_network(saved):
    request = SimpleNamespace(args={"reconcile": "true"})
    docker, command = Mock(), Mock()
    collection, detail = create_recovery_resources(
        Resource=object, request=request, directory=saved.directory,
        load_servers_config=Mock(), execute_docker=docker,
        execute_command=command, access_allowed=lambda: False,
    )
    assert collection().get()[1] == 403
    assert detail().get(saved.id)[1] == 403
    docker.assert_not_called()
    command.assert_not_called()


@pytest.mark.parametrize("first,last,expected", [
    ("engine-one", "engine-one", "observed_verified_engine"),
    ("engine-two", "engine-two", "engine_mismatch"),
    ("engine-one", "engine-two", "engine_mismatch"),
    ("engine-one", None, "unavailable"),
])
def test_v2_reconciliation_engine_binding(tmp_path, first, last, expected):
    journal = RecoveryJournal(tmp_path / "recovery", "source", "target")
    ledger = MigrationRecovery(journal)
    ledger.bind_target_engine(lambda: "engine-one")
    ledger.record("volume", "data", "attempted")
    data = read_journal(journal.directory, journal.id)
    assert data["schema_version"] == 2
    assert data["target_engine_id"] == "engine-one"
    ids = iter([first, last])
    def probe(server, cmd):
        if cmd.startswith("info"):
            return next(ids)
        assert cmd == "volume ls --quiet"
        return "data"
    docker = Mock(side_effect=probe)
    command = Mock()
    result = reconcile_journal(data, lambda: {"servers": [{"id": "target"}]}, docker, command)
    assert result["target_status"] == expected
    assert result["target_identity_verified"] is (expected == "observed_verified_engine")
    assert result["observations"][0]["presence"] == ("present" if expected == "observed_verified_engine" else "unknown")
    assert result["ownership_confirmed"] is False
    if first != "engine-one":
        assert docker.call_count == 1
    command.assert_not_called()


def test_v2_missing_engine_is_unreadable(saved):
    path = saved.directory / (saved.id + ".json")
    body = json.loads(path.read_text())
    body["schema_version"] = 2
    path.write_text(json.dumps(body))
    with pytest.raises(RecoveryJournalError):
        read_journal(saved.directory, saved.id)


@pytest.mark.parametrize("source_id", ["source-engine", "target-engine", None])
def test_v3_journal_reading_and_target_verification(tmp_path, source_id):
    journal = RecoveryJournal(tmp_path / "recovery", "source", "target")
    ledger = MigrationRecovery(journal)
    ledger.bind_target_engine(lambda: "target-engine")
    ledger.bind_source_engine(lambda: "source-engine")
    ledger.record("volume", "data", "attempted")
    path = journal.directory / (journal.id + ".json")
    payload = json.loads(path.read_text())
    payload["source_engine_id"] = source_id
    path.write_text(json.dumps(payload))
    if source_id != "source-engine":
        with pytest.raises(RecoveryJournalError):
            read_journal(journal.directory, journal.id)
        return
    data = read_journal(journal.directory, journal.id)
    assert data["source_engine_id"] == "source-engine"
    docker = Mock(side_effect=["target-engine", "data", "target-engine"])
    report = reconcile_journal(data, lambda: {"servers": [{"id": "target"}]}, docker, Mock())
    assert report["target_identity_verified"] is True
    assert report["observations"][0]["presence"] == "present"
