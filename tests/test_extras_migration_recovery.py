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
