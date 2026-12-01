"""Bounded recovery observations, never authorization to delete resources."""

import json
import os
import re
import stat
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from backend.security import redact_sensitive_text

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
    result = {"resources": resources, "truncated": truncated, "manual_inspection_required": True,
              "ownership_confirmed": False}
    journal_id = value.get("journal_id")
    if isinstance(journal_id, str) and re.fullmatch(r"[a-f0-9]{32}", journal_id):
        result["journal_id"] = journal_id
    return result


def validated_engine_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9:_-]{1,128}", value.strip()):
        raise RecoveryJournalError("Could not verify Docker engine identity.")
    return value.strip()


class RecoveryJournalError(RuntimeError):
    """The recovery record could not be made durable."""


def _private_directory(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
        raise RecoveryJournalError("Invalid migration recovery journal directory.")
    if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise RecoveryJournalError("Migration recovery journal directory must be private and owned by the backend.")


def _sync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class RecoveryJournal:
    """Atomic operation-scoped JSON snapshots in a private local directory.

    Linux/POSIX durability requires a filesystem honoring file and directory
    fsync. Windows inherits the configured directory's ACL and has no
    portable directory-fsync API.
    """
    def __init__(self, directory, source_server_id, target_server_id):
        self.directory = Path(directory)
        self.id = uuid.uuid4().hex
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.source_server_id = self._server_id(source_server_id)
        self.target_server_id = self._server_id(target_server_id)
        self.target_engine_id = None
        self.source_engine_id = None

    @staticmethod
    def _server_id(value):
        if (not isinstance(value, str) or not 0 < len(value) <= 128
                or not re.fullmatch(r"[a-zA-Z0-9_.:-]+", value)
                or redact_sensitive_text(value) != value):
            return None
        return value

    def write(self, report, status):
        tmp = None
        try:
            if self.target_server_id is None or self.source_server_id is None:
                raise RecoveryJournalError("Migration recovery server identity is invalid.")
            if status not in ("in_progress", "completed", "failed"):
                raise RecoveryJournalError("Invalid migration recovery status.")
            # Existing CONFIG_DIR is provided by the application, not the request.
            parent = self.directory.parent
            parent_info = parent.lstat()
            if (not stat.S_ISDIR(parent_info.st_mode)
                    or getattr(parent_info, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                    or (os.name == "posix" and
                        (parent_info.st_uid != os.geteuid() or parent_info.st_mode & 0o022))):
                raise RecoveryJournalError("Invalid migration recovery configuration directory.")
            try:
                self.directory.mkdir(mode=0o700)
            except FileExistsError:
                pass
            _private_directory(self.directory)
            _sync_directory(parent)
            path = self.directory / (self.id + ".json")
            if path.is_symlink():
                raise RecoveryJournalError("Invalid migration recovery journal path.")
            payload = {
                "schema_version": 3 if self.source_engine_id is not None else (2 if self.target_engine_id is not None else 1),
                **({"source_engine_id": self.source_engine_id} if self.source_engine_id is not None else {}),
                "journal_id": self.id, "status": status,
                **({"target_engine_id": self.target_engine_id} if self.target_engine_id is not None else {}),
                "source_server_id": self.source_server_id,
                "target_server_id": self.target_server_id,
                "created_at": self.created_at,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "recovery": report,
            }
            fd, tmp = tempfile.mkstemp(prefix=".journal-", suffix=".tmp", dir=self.directory)
            with os.fdopen(fd, "wb") as stream:
                if os.name == "posix":
                    os.fchmod(stream.fileno(), 0o600)
                stream.write(json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8") + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
            tmp = None
            _sync_directory(self.directory)
        except Exception as exc:
            raise RecoveryJournalError("Could not persist migration recovery journal.") from exc
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


class MigrationRecovery:
    """Track attempted target writes, even when the response is lost."""
    def __init__(self, journal=None):
        self._resources = {}
        self._truncated = False
        self._journal = journal
        self._engine_probe = None
        self._source_engine_probe = None

    def bind_target_engine(self, probe, *, expected=None):
        """Pin the first observed engine; never silently rebind an operation."""
        if self._journal is None:
            return
        if self._engine_probe is not None:
            raise RecoveryJournalError("Target Docker engine already bound.")
        engine = validated_engine_id(probe())
        if expected is not None and engine != validated_engine_id(expected):
            raise RecoveryJournalError("Target Docker engine changed.")
        self._journal.target_engine_id = engine
        self._engine_probe = probe

    def bind_source_engine(self, probe, *, expected=None):
        if self._journal is None:
            return
        if self._source_engine_probe is not None:
            raise RecoveryJournalError("Source Docker engine already bound.")
        engine = validated_engine_id(probe())
        if expected is not None and engine != validated_engine_id(expected):
            raise RecoveryJournalError("Source Docker engine changed.")
        if engine == self._journal.target_engine_id:
            raise RecoveryJournalError("Source and target must be distinct Docker engines.")
        self._journal.source_engine_id = engine
        self._source_engine_probe = probe

    def check_source_engine(self):
        if self._source_engine_probe is None:
            return
        try:
            actual = validated_engine_id(self._source_engine_probe())
        except Exception as exc:
            raise RecoveryJournalError("Could not verify source Docker engine identity.") from exc
        if actual != self._journal.source_engine_id:
            raise RecoveryJournalError("Source Docker engine changed; refusing further migration operations.")

    def check_engines(self):
        self.check_source_engine()
        self.check_target_engine()

    def check_target_engine(self):
        if self._engine_probe is None:
            return
        try:
            actual = validated_engine_id(self._engine_probe())
        except Exception as exc:
            raise RecoveryJournalError("Could not verify target Docker engine identity.") from exc
        if actual != self._journal.target_engine_id:
            raise RecoveryJournalError("Target Docker engine changed; refusing further migration operations.")

    def _persist(self, status):
        if self._journal is not None:
            report = self.report()
            if report is not None:
                self._journal.write(report, status)

    def finish(self, *, success):
        self._persist("completed" if success else "failed")

    def record(self, kind, reference, stage, *, container_id=None):
        self.check_engines()
        entry = _safe_entry({"kind": kind, "reference": reference, "stage": stage,
                             "container_id": container_id})
        if entry is None or ((kind, reference) not in self._resources and len(self._resources) >= _LIMIT):
            self._truncated = True
            self._persist("in_progress")
            if self._journal is not None:
                raise RecoveryJournalError("Target resource cannot be recorded in the recovery journal.")
            return
        self._resources[(kind, reference)] = entry
        self._persist("in_progress")

    def report(self):
        return safe_recovery_report({"resources": list(self._resources.values()),
                                     "truncated": self._truncated,
                                     "journal_id": self._journal.id if self._journal is not None else None})
