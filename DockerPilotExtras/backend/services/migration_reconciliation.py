"""Read-only recovery observations; never a cleanup authorization."""
import json
import os
import re
import shlex
import stat
from pathlib import Path

from backend.services.migration_recovery import (
    RecoveryJournal, RecoveryJournalError, _private_directory, safe_recovery_report, validated_engine_id,
)

_MAX_BYTES = 2 * 1024 * 1024
_ID = re.compile(r"[a-f0-9]{32}")
_CID = re.compile(r"[a-f0-9]{64}")
_IMAGE = re.compile(r"sha256:[a-f0-9]{64}")
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")


def _regular_private(info):
    return (stat.S_ISREG(info.st_mode)
            and not getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            and (os.name != "posix" or (info.st_uid == os.geteuid() and not info.st_mode & 0o077)))


def read_journal(directory, journal_id):
    if not isinstance(journal_id, str) or not _ID.fullmatch(journal_id):
        raise ValueError("Invalid journal ID.")
    directory = Path(directory)
    _private_directory(directory)
    path = directory / (journal_id + ".json")
    before = path.lstat()
    if not _regular_private(before) or before.st_size > _MAX_BYTES:
        raise RecoveryJournalError("Invalid recovery journal file.")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not _regular_private(opened) or not os.path.samestat(before, opened):
            raise RecoveryJournalError("Recovery journal changed while opening.")
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise RecoveryJournalError("Recovery journal too large.")
    data = json.loads(raw)
    if (not isinstance(data, dict) or type(data.get("schema_version")) is not int
            or data["schema_version"] not in (1, 2, 3) or data.get("journal_id") != journal_id
            or data.get("status") not in ("in_progress", "failed", "completed")):
        raise RecoveryJournalError("Invalid recovery journal.")
    report = safe_recovery_report(data.get("recovery"))
    source = RecoveryJournal._server_id(data.get("source_server_id"))
    target = RecoveryJournal._server_id(data.get("target_server_id"))
    if report is None or report.get("journal_id") != journal_id or source is None or target is None:
        raise RecoveryJournalError("Invalid recovery journal payload.")
    result = {"journal_id": journal_id, "status": data["status"],
              "source_server_id": source, "target_server_id": target,
              "schema_version": data["schema_version"], "recovery": report}
    if data["schema_version"] >= 2:
        result["target_engine_id"] = validated_engine_id(data.get("target_engine_id"))
    if data["schema_version"] == 3:
        result["source_engine_id"] = validated_engine_id(data.get("source_engine_id"))
        if result["source_engine_id"] == result["target_engine_id"]:
            raise RecoveryJournalError("Source and target engine identities are identical.")
    return result


def list_journals(directory, *, after=""):
    """Bound the returned page; invalid records remain visible as unreadable."""
    if after and not _ID.fullmatch(after):
        raise ValueError("Invalid journal cursor.")
    directory = Path(directory)
    try:
        _private_directory(directory)
    except FileNotFoundError:
        return {"journals": [], "next_cursor": None}
    # Select a bounded lexicographic page without retaining all directory entries.
    import heapq
    ids = heapq.nsmallest(101, (
        p.stem for p in directory.iterdir()
        if p.suffix == ".json" and _ID.fullmatch(p.stem) and p.stem > after
    ))
    entries = []
    for journal_id in ids[:100]:
        try:
            journal = read_journal(directory, journal_id)
            entries.append({k: journal[k] for k in (
                "journal_id", "status", "source_server_id", "target_server_id"
            )})
        except (OSError, ValueError, RecoveryJournalError):
            entries.append({"journal_id": journal_id, "status": "unreadable"})
    return {"journals": entries, "next_cursor": ids[99] if len(ids) > 100 else None}


def _inventory(execute, server, command, pattern):
    output = execute(server, command)
    if not isinstance(output, str) or len(output) > _MAX_BYTES:
        raise ValueError("Invalid inventory.")
    lines = output.splitlines()
    if any(not pattern.fullmatch(line) for line in lines):
        raise ValueError("Invalid inventory.")
    return set(lines)


def _containers(execute, server):
    output = execute(server, """container ls --all --no-trunc --format '{{json .ID}} {{json .Names}}'""")
    if not isinstance(output, str) or len(output) > _MAX_BYTES:
        raise ValueError("Invalid container inventory.")
    names, ids = {}, {}
    for line in output.splitlines():
        # IDs and Docker names cannot contain spaces.
        left, right = line.split(" ", 1)
        cid, name = json.loads(left), json.loads(right)
        if (not isinstance(cid, str) or not _CID.fullmatch(cid)
                or not isinstance(name, str) or not _NAME.fullmatch(name)
                or cid in ids or name in names):
            raise ValueError("Invalid container inventory.")
        names[name], ids[cid] = cid, name
    return names, ids


def reconcile_journal(journal, load_servers_config, execute_docker, execute_command):
    """Observe the currently registered host; journal v1 has no engine binding."""
    result = {**journal, "ownership_confirmed": False, "manual_inspection_required": True,
              "target_identity_verified": False, "observations": []}
    target_id = journal["target_server_id"]
    resources = journal["recovery"]["resources"]
    try:
        if target_id == "local":
            server = {"id": "local"}
        else:
            matches = [s for s in load_servers_config().get("servers", []) if s.get("id") == target_id]
            if len(matches) != 1:
                raise ValueError("Target registration missing or ambiguous.")
            server = matches[0]
        engine = execute_docker(server, "info --format '{{.ID}}'")
        if not isinstance(engine, str) or not re.fullmatch(r"[a-zA-Z0-9:_-]{1,128}", engine.strip()):
            raise ValueError("Invalid engine identity.")
        result["current_engine_id"] = engine.strip()
    except Exception:
        result["target_status"] = "unavailable"
        result["observations"] = [{**entry, "presence": "unknown"} for entry in resources]
        return result

    expected = journal.get("target_engine_id") if journal.get("schema_version") in (2, 3) else None
    if journal.get("schema_version") in (2, 3) and expected != result["current_engine_id"]:
        result["target_status"] = "engine_mismatch"
        result["observations"] = [{**entry, "presence": "unknown"} for entry in resources]
        return result
    result["target_status"] = "observed_verified_engine" if expected else "observed_unverified_engine"
    result["target_identity_verified"] = expected is not None
    inventories = {}
    for kind in {entry["kind"] for entry in resources}:
        try:
            if kind == "image":
                inventories[kind] = _inventory(execute_docker, server, "image ls --all --no-trunc --quiet", _IMAGE)
            elif kind == "volume":
                inventories[kind] = _inventory(execute_docker, server, "volume ls --quiet", _NAME)
            elif kind == "container":
                inventories[kind] = _containers(execute_docker, server)
        except Exception:
            inventories[kind] = None

    for entry in resources:
        kind, ref = entry["kind"], entry["reference"]
        observation = {**entry, "presence": "unknown"}
        inventory = inventories.get(kind)
        if kind in ("image", "volume") and inventory is not None:
            observation["presence"] = "present" if ref in inventory else "not_observed"
        elif kind == "container" and inventory is not None:
            names, ids = inventory
            cid = entry.get("container_id")
            if cid and cid in ids:
                observation["presence"] = "id_present"
                observation["name_matches"] = ids[cid] == ref
            elif ref in names:
                observation["presence"] = "different_id" if cid else "name_only"
                observation["observed_container_id"] = names[ref]
            else:
                observation["presence"] = "not_observed"
        elif kind == "bind":
            # Host stat failures cannot distinguish absence from permissions or
            # unavailable tools. Never report them as missing.
            try:
                output = execute_command(server, shlex.join(["stat", "--format=%f", "--", ref]))
                if isinstance(output, str) and re.fullmatch(r"[a-fA-F0-9]{1,8}", output.strip()):
                    observation["presence"] = "host_path_present"
            except Exception:
                pass
        result["observations"].append(observation)
    if expected is not None:
        try:
            observed = validated_engine_id(execute_docker(server, "info --format '{{.ID}}'"))
            status = "engine_mismatch" if observed != expected else None
        except Exception:
            status = "unavailable"
        if status is not None:
            result["target_identity_verified"] = False
            result["target_status"] = status
            result["observations"] = [{**entry, "presence": "unknown"} for entry in resources]
    return result
