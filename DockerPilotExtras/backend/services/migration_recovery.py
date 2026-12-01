"""Bounded recovery observations, never authorization to delete resources."""

from backend.security import redact_sensitive_text
import re

_LIMIT = 128
_STAGES = {
    "image": {"attempted", "verified"},
    "volume": {"attempted", "restored", "verified"},
    "bind": {"attempted", "restored", "verified"},
    "container": {"attempted", "id_returned", "verified"},
}


def _safe_entry(value):
    if not isinstance(value, dict):
        return None
    kind, stage, reference = (value.get(k) for k in ("kind", "stage", "reference"))
    if not isinstance(kind, str) or kind not in _STAGES or not isinstance(stage, str) or stage not in _STAGES[kind]:
        return None
    if (not isinstance(reference, str) or not 0 < len(reference) <= 1024
            or any(ord(c) < 32 or ord(c) == 127 for c in reference)
            or redact_sensitive_text(reference) != reference):
        return None
    if kind == "image" and not re.fullmatch(r"sha256:[a-f0-9]{64}", reference):
        return None
    if kind in ("container", "volume") and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", reference):
        return None
    if kind == "bind" and not reference.startswith("/"):
        return None
    result = {"kind": kind, "stage": stage, "reference": reference}
    cid = value.get("container_id")
    if kind == "container" and isinstance(cid, str) and re.fullmatch(r"[a-f0-9]{64}", cid):
        result["container_id"] = cid
    return result


def safe_recovery_report(value):
    """Allowlist the executor's structured observations, not arbitrary result bodies."""
    if not isinstance(value, dict) or not isinstance(value.get("resources"), list):
        return None
    raw = value["resources"]
    resources = []
    for item in raw[:_LIMIT]:
        entry = _safe_entry(item)
        if entry is not None:
            resources.append(entry)
    truncated = value.get("truncated") is True or len(raw) > _LIMIT or len(resources) != len(raw)
    if not resources and not truncated:
        return None
    return {"resources": resources, "truncated": truncated, "manual_inspection_required": True,
            "ownership_confirmed": False}


class MigrationRecovery:
    """Track attempted target writes, even when the response is lost."""
    def __init__(self):
        self._resources = {}
        self._truncated = False

    def record(self, kind, reference, stage, *, container_id=None):
        entry = _safe_entry({"kind": kind, "reference": reference, "stage": stage,
                             "container_id": container_id})
        if entry is None:
            self._truncated = True
            return
        key = (kind, reference)
        if key not in self._resources and len(self._resources) >= _LIMIT:
            self._truncated = True
            return
        self._resources[key] = entry

    def report(self):
        return safe_recovery_report({"resources": list(self._resources.values()),
                                     "truncated": self._truncated})
