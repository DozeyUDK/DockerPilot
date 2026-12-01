"""Recovery observations are bounded, conservative and contain no raw diagnostics."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "DockerPilotExtras"))
from backend.services.migration_recovery import MigrationRecovery, safe_recovery_report


def test_empty_recovery_is_absent():
    assert MigrationRecovery().report() is None


def test_resource_stage_updates_and_id_are_reported():
    ledger = MigrationRecovery()
    ledger.record("volume", "my-data", "attempted")
    ledger.record("volume", "my-data", "restored")
    ledger.record("volume", "my-data", "verified")
    ledger.record("container", "app", "attempted")
    ledger.record("container", "app", "id_returned", container_id="a" * 64)
    assert ledger.report() == {
        "resources": [
            {"kind": "volume", "reference": "my-data", "stage": "verified"},
            {"kind": "container", "reference": "app", "stage": "id_returned", "container_id": "a" * 64},
        ],
        "truncated": False, "manual_inspection_required": True, "ownership_confirmed": False,
    }


@pytest.mark.parametrize("kind,ref,stage", [
    ("bind", "/data/token=secret", "attempted"),
    ("volume", "data\n", "attempted"),
    ("container", "--force", "attempted"),
    ("image", "latest", "verified"),
    ("volume", "data", "removed"),
    ("bind", "relative", "attempted"),
])
def test_invalid_or_sensitive_references_omitted(kind, ref, stage):
    ledger = MigrationRecovery()
    ledger.record(kind, ref, stage)
    assert ledger.report()["resources"] == []
    assert ledger.report()["truncated"] is True


def test_bounded_inventory_preserves_updates():
    ledger = MigrationRecovery()
    for i in range(140):
        ledger.record("volume", f"volume-{i}", "attempted")
    ledger.record("volume", "volume-0", "verified")
    report = ledger.report()
    assert len(report["resources"]) == 128
    assert report["resources"][0]["stage"] == "verified"
    assert report["truncated"] is True


def test_sanitizer_removes_untrusted_extra_fields():
    report = safe_recovery_report({
        "resources": [{"kind": "volume", "reference": "data", "stage": "restored",
                       "secret": "raw-token", "container_id": "a" * 64}],
        "ownership_confirmed": True, "manual_inspection_required": False, "debug": "raw-token",
    })
    assert report["resources"] == [{"kind": "volume", "reference": "data", "stage": "restored"}]
    assert report["ownership_confirmed"] is False
    assert report["manual_inspection_required"] is True
    assert "raw-token" not in repr(report)


def test_journal_survives_abandoned_operation(tmp_path):
    import json
    from backend.services.migration_recovery import RecoveryJournal
    journal = RecoveryJournal(tmp_path / "recovery", "local", "remote")
    ledger = MigrationRecovery(journal)
    ledger.record("volume", "data", "attempted")
    path = journal.directory / (journal.id + ".json")
    payload = json.loads(path.read_text())
    assert payload["status"] == "in_progress"
    assert payload["target_server_id"] == "remote"
    assert payload["recovery"]["journal_id"] == journal.id
    assert payload["recovery"]["resources"][0]["stage"] == "attempted"
    del ledger, journal
    assert json.loads(path.read_text()) == payload


@pytest.mark.parametrize("success", [True, False])
def test_journal_terminal_status(tmp_path, success):
    import json
    from backend.services.migration_recovery import RecoveryJournal
    journal = RecoveryJournal(tmp_path / "recovery", "source", "target")
    ledger = MigrationRecovery(journal)
    ledger.record("container", "app", "attempted")
    ledger.record("container", "app", "id_returned", container_id="a" * 64)
    ledger.finish(success=success)
    payload = json.loads((journal.directory / (journal.id + ".json")).read_text())
    assert payload["status"] == ("completed" if success else "failed")
    assert payload["recovery"]["resources"][0]["container_id"] == "a" * 64
    assert not list(journal.directory.glob("*.tmp"))


def test_no_mutations_no_journal(tmp_path):
    from backend.services.migration_recovery import RecoveryJournal
    journal = RecoveryJournal(tmp_path / "recovery", "source", "target")
    MigrationRecovery(journal).finish(success=False)
    assert not journal.directory.exists()


def test_failed_replace_preserves_previous_durable_record(tmp_path, monkeypatch):
    import json
    from backend.services import migration_recovery as module
    journal = module.RecoveryJournal(tmp_path / "recovery", "source", "target")
    ledger = module.MigrationRecovery(journal)
    ledger.record("volume", "data", "attempted")
    def fail(*args):
        raise OSError("disk failure")
    monkeypatch.setattr(module.os, "replace", fail)
    with pytest.raises(module.RecoveryJournalError):
        ledger.record("volume", "data", "restored")
    payload = json.loads((journal.directory / (journal.id + ".json")).read_text())
    assert payload["recovery"]["resources"][0]["stage"] == "attempted"
    assert not list(journal.directory.glob("*.tmp"))


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX mode and directory fsync")
def test_private_permissions_and_directory_fsync(tmp_path, monkeypatch):
    import os
    import stat
    from backend.services import migration_recovery as module
    real_fsync = os.fsync
    synced = []
    def fsync(fd):
        synced.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        real_fsync(fd)
    monkeypatch.setattr(module.os, "fsync", fsync)
    journal = module.RecoveryJournal(tmp_path / "recovery", "source", "target")
    MigrationRecovery(journal).record("volume", "data", "attempted")
    path = journal.directory / (journal.id + ".json")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(journal.directory.stat().st_mode) == 0o700
    assert synced == [True, False, True]


@pytest.mark.parametrize("kind", ["symlink", "public"])
@pytest.mark.skipif(sys.platform != "linux", reason="POSIX directory safety")
def test_unsafe_journal_directory_blocks_write(tmp_path, kind):
    from backend.services.migration_recovery import RecoveryJournal, RecoveryJournalError
    root = tmp_path / "recovery"
    if kind == "symlink":
        victim = tmp_path / "victim"
        victim.mkdir(mode=0o700)
        root.symlink_to(victim, target_is_directory=True)
    else:
        root.mkdir(mode=0o755)
        root.chmod(0o755)
        victim = root
    with pytest.raises(RecoveryJournalError):
        MigrationRecovery(RecoveryJournal(root, "source", "target")).record("volume", "data", "attempted")
    assert not list(victim.iterdir())


def test_unrecordable_resource_blocks_persistent_mutation(tmp_path):
    from backend.services.migration_recovery import RecoveryJournal, RecoveryJournalError
    journal = RecoveryJournal(tmp_path / "recovery", "source", "target")
    ledger = MigrationRecovery(journal)
    with pytest.raises(RecoveryJournalError):
        ledger.record("bind", "/data/token=secret", "attempted")
    assert ledger.report()["truncated"] is True
    assert "secret" not in (journal.directory / (journal.id + ".json")).read_text()


def test_valid_journal_id_survives_metadata_sanitization():
    report = safe_recovery_report({"resources": [
        {"kind": "volume", "reference": "data", "stage": "attempted"}
    ], "journal_id": "a" * 32})
    assert report["journal_id"] == "a" * 32
    assert "journal_id" not in safe_recovery_report({**report, "journal_id": "../bad"})


def test_journal_survives_abrupt_process_exit(tmp_path):
    import json
    import os
    import subprocess
    root = tmp_path / "recovery"
    code = (
        "import os,sys;"
        "from backend.services.migration_recovery import RecoveryJournal,MigrationRecovery;"
        "j=RecoveryJournal(sys.argv[1],'source','target');"
        "MigrationRecovery(j).record('container','demo','attempted');"
        "os._exit(17)"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "DockerPilotExtras")
    result = subprocess.run([sys.executable, "-c", code, str(root)], env=env, check=False)
    assert result.returncode == 17
    files = list(root.glob("*.json"))
    assert len(files) == 1
    data = json.loads(files[0].read_text())
    assert data["status"] == "in_progress"
    assert data["recovery"]["resources"] == [
        {"kind": "container", "reference": "demo", "stage": "attempted"}
    ]


def test_bound_journal_never_rebinds_after_engine_change(tmp_path):
    import json
    from unittest.mock import Mock
    from backend.services.migration_recovery import RecoveryJournal, RecoveryJournalError
    journal = RecoveryJournal(tmp_path / "recovery", "source", "target")
    ledger = MigrationRecovery(journal)
    probe = Mock(side_effect=["engine-one", "engine-one", "engine-two"])
    ledger.bind_target_engine(probe)
    ledger.record("image", "sha256:" + "a" * 64, "attempted")
    with pytest.raises(RecoveryJournalError, match="engine changed"):
        ledger.record("volume", "data", "attempted")
    ledger.finish(success=False)
    data = json.loads((journal.directory / (journal.id + ".json")).read_text())
    assert data["schema_version"] == 2
    assert data["target_engine_id"] == "engine-one"
    assert data["status"] == "failed"
    assert len(data["recovery"]["resources"]) == 1
    with pytest.raises(RecoveryJournalError, match="already bound"):
        ledger.bind_target_engine(lambda: "engine-two")


@pytest.mark.parametrize("value", [None, "", "engine bad", "x" * 129])
def test_bad_engine_id_blocks_binding(tmp_path, value):
    from backend.services.migration_recovery import RecoveryJournal, RecoveryJournalError
    journal = RecoveryJournal(tmp_path / "recovery", "source", "target")
    ledger = MigrationRecovery(journal)
    with pytest.raises(RecoveryJournalError):
        ledger.bind_target_engine(lambda: value)
    assert not journal.directory.exists()


def test_copy_planning_engine_mismatch_blocks_binding(tmp_path):
    from backend.services.migration_recovery import RecoveryJournal, RecoveryJournalError
    ledger = MigrationRecovery(RecoveryJournal(tmp_path / "recovery", "local", "target"))
    with pytest.raises(RecoveryJournalError, match="engine changed"):
        ledger.bind_target_engine(lambda: "new-engine", expected="original-engine")


def test_unavailable_engine_blocks_next_mutation(tmp_path):
    from unittest.mock import Mock
    from backend.services.migration_recovery import RecoveryJournal, RecoveryJournalError
    ledger = MigrationRecovery(RecoveryJournal(tmp_path / "recovery", "source", "target"))
    ledger.bind_target_engine(Mock(side_effect=["engine-one", OSError("offline")]))
    with pytest.raises(RecoveryJournalError, match="Could not verify"):
        ledger.record("volume", "data", "attempted")
    assert ledger.report() is None


def test_source_binding_persists_both_engine_ids_and_blocks_rebind(tmp_path):
    import json
    from unittest.mock import Mock
    from backend.services.migration_recovery import RecoveryJournal, RecoveryJournalError
    journal = RecoveryJournal(tmp_path / "recovery", "source", "target")
    ledger = MigrationRecovery(journal)
    ledger.bind_target_engine(lambda: "target-engine")
    source = Mock(side_effect=["source-engine", "source-engine", "different-engine"])
    ledger.bind_source_engine(source)
    ledger.record("image", "sha256:" + "a" * 64, "attempted")
    with pytest.raises(RecoveryJournalError, match="Source Docker engine changed"):
        ledger.record("volume", "data", "attempted")
    ledger.finish(success=False)
    data = json.loads((journal.directory / (journal.id + ".json")).read_text())
    assert data["schema_version"] == 3
    assert data["source_engine_id"] == "source-engine"
    assert data["target_engine_id"] == "target-engine"
    assert len(data["recovery"]["resources"]) == 1
    with pytest.raises(RecoveryJournalError, match="already bound"):
        ledger.bind_source_engine(lambda: "other-engine")


@pytest.mark.parametrize("source_id,expected,message", [
    ("target-engine", None, "distinct Docker engines"),
    ("source-engine", "different-engine", "Source Docker engine changed"),
    ("", None, "verify Docker engine"),
])
def test_source_binding_rejects_ambiguous_engines(tmp_path, source_id, expected, message):
    from backend.services.migration_recovery import RecoveryJournal, RecoveryJournalError
    ledger = MigrationRecovery(RecoveryJournal(tmp_path / "recovery", "source", "target"))
    ledger.bind_target_engine(lambda: "target-engine")
    with pytest.raises(RecoveryJournalError, match=message):
        ledger.bind_source_engine(lambda: source_id, expected=expected)


def test_source_probe_failure_blocks_record(tmp_path):
    from unittest.mock import Mock
    from backend.services.migration_recovery import RecoveryJournal, RecoveryJournalError
    ledger = MigrationRecovery(RecoveryJournal(tmp_path / "recovery", "source", "target"))
    ledger.bind_target_engine(lambda: "target-engine")
    ledger.bind_source_engine(Mock(side_effect=["source-engine", OSError("offline")]))
    with pytest.raises(RecoveryJournalError, match="verify source Docker engine"):
        ledger.record("volume", "data", "attempted")
    assert ledger.report() is None
