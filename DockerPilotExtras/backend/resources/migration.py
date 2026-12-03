"""Container migration API resource."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import posixpath
import re
import shlex
import subprocess
import stat
import tarfile
import tempfile
import time
import uuid

from backend.security import redact_sensitive_text as _redact_sensitive_text
from backend.security import safe_error_message as _safe_error_message
from backend.services.migration_runner import MigrationRunner, MigrationSpec
from backend.services.migration_recovery import MigrationRecovery, RecoveryJournal, RecoveryJournalError, validated_engine_id


_MAX_SAFE_ERROR_LENGTH = 500

_BIND_SKIP_PREFIXES = (
    '/proc',
    '/sys',
    '/dev',
    '/run',
    '/var/run',
    '/etc/hosts',
    '/etc/hostname',
    '/etc/resolv.conf',
    '/etc/localtime',
    '/etc/timezone',
    '/var/run/docker.sock',
)

# Linux Docker/runc system-path defaults from the Docker Engine HostConfig
# schema. Only these known baseline restrictions are replayable through Docker
# CLI defaults; custom path policies require a manual deployment.
_STANDARD_MASKED_PATHS = frozenset({
    "/proc/asound", "/proc/acpi", "/proc/kcore", "/proc/keys",
    "/proc/latency_stats", "/proc/timer_list", "/proc/timer_stats",
    "/proc/sched_debug", "/proc/scsi", "/sys/firmware",
})
_STANDARD_READONLY_PATHS = frozenset({
    "/proc/bus", "/proc/fs", "/proc/irq", "/proc/sys", "/proc/sysrq-trigger",
})


def _validate_copy_system_paths(host_config):
    """Fail closed for non-default masked/read-only OCI paths.

    Docker CLI exposes systempaths=unconfined but not a safe option for
    replaying arbitrary per-path masks. Never silently discard custom policy.
    """
    masked = host_config.get("MaskedPaths")
    readonly = host_config.get("ReadonlyPaths")
    if masked is not None:
        if (not isinstance(masked, list) or not all(isinstance(p, str) for p in masked)
                or frozenset(masked) not in (
                    _STANDARD_MASKED_PATHS,
                    _STANDARD_MASKED_PATHS | {"/sys/devices/virtual/powercap"},
                )):
            raise ValueError("Custom MaskedPaths require manual deployment.")
    if readonly is not None:
        if (not isinstance(readonly, list) or not all(isinstance(p, str) for p in readonly)
                or frozenset(readonly) != _STANDARD_READONLY_PATHS):
            raise ValueError("Custom ReadonlyPaths require manual deployment.")


_HEALTHCHECK_UNSPECIFIED = object()
_HEALTH_DURATIONS = {
    "Interval": "--health-interval",
    "Timeout": "--health-timeout",
    "StartPeriod": "--health-start-period",
    "StartInterval": "--health-start-interval",
}


def _normalize_healthcheck(value):
    """Normalize Docker's effective Healthcheck without exposing command text."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - ({"Test", "Retries"} | set(_HEALTH_DURATIONS)):
        raise ValueError("Unsupported Docker healthcheck configuration; manual deployment required.")
    test = value.get("Test")
    if test is None or test == []:
        if any(value.get(key, 0) != 0 for key in (*_HEALTH_DURATIONS, "Retries")):
            raise ValueError("Healthcheck without a test cannot be replayed safely.")
        return None
    if (not isinstance(test, list) or not test
            or any(not isinstance(arg, str) or "\x00" in arg for arg in test)):
        raise ValueError("Invalid Docker healthcheck test.")
    if test == ["NONE"]:
        return {"Test": ["NONE"]}
    if not ((test[0] == "CMD-SHELL" and len(test) == 2 and test[1].strip())
            or (test[0] == "CMD" and len(test) >= 2 and test[1])):
        raise ValueError("Unsupported Docker healthcheck test; manual deployment required.")
    result = {"Test": list(test)}
    for key in (*_HEALTH_DURATIONS, "Retries"):
        number = value.get(key, 0)
        if type(number) is not int or not 0 <= number <= 2**63 - 1:
            raise ValueError("Invalid Docker healthcheck timing or retry configuration.")
        result[key] = number
    return result


def _healthcheck_args(value):
    health = _normalize_healthcheck(value)
    if health is None:
        return []
    test = health["Test"]
    if test == ["NONE"]:
        return ["--no-healthcheck"]
    args = []
    if test[0] == "CMD-SHELL":
        # Docker CLI accepts a shell-form string, never an exec-form array.
        args.append("--health-cmd=" + test[1])
    for key, flag in _HEALTH_DURATIONS.items():
        if health[key]:
            if health[key] < 1_000_000:
                raise ValueError("Healthcheck duration below Docker CLI minimum; manual deployment required.")
            args.extend([flag, str(health[key]) + "ns"])
    if health["Retries"]:
        args.extend(["--health-retries", str(health["Retries"])])
    return args


def _require_image_id(value):
    """Only accept the full, immutable Docker image config digest."""
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", value):
        raise ValueError("Source or target Docker did not return a full image ID.")
    return value


def _require_source_container_id(value):
    """Only accept the full ID returned by the original source inspection."""
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("Source Docker did not return a full container ID.")
    return value


def _check_target_disk_space(target_server, file_size, execute_command, logger):
    """Reject known insufficient capacity; preserve best-effort probe failures."""
    try:
        output = execute_command(target_server, "df -Pm /tmp")
        lines = [line for line in (output or "").splitlines() if line.strip()]
        fields = lines[-1].split() if lines else []
        if len(fields) < 4:
            raise ValueError("Unexpected df output")
        available_mb = int(fields[3])
        if available_mb < 0:
            raise ValueError("Negative available space")
    except Exception as exc:
        logger.warning("Could not check disk space: %s; continuing anyway",
                       _safe_error_message(exc))
        return

    # Round up the 20% safety margin using integer arithmetic.
    denominator = 5 * 1024 * 1024
    required_mb = (file_size * 6 + denominator - 1) // denominator
    logger.info("Available disk space on target server /tmp: %d MB", available_mb)
    if available_mb < required_mb:
        raise RuntimeError(
            f"Insufficient disk space on target server. Required: {required_mb} MB, "
            f"Available: {available_mb} MB"
        )


def _classify_container_start_error(value, source_arch=None, target_arch=None):
    """Keep actionable Docker errors without returning raw command output."""
    safe_text = _redact_sensitive_text(value)
    lowered = safe_text.lower()
    if 'platform' in lowered and (
        'does not match' in lowered or 'no specific platform' in lowered or 'exec format error' in lowered
    ):
        return (
            "Architecture mismatch detected. "
            f"The image platform ({source_arch or 'unknown'}) does not match "
            f"the target server ({target_arch or 'unknown'})."
        )
    if 'port is already allocated' in lowered or (
        'bind' in lowered and ('failed' in lowered or 'address already in use' in lowered)
    ):
        return "Port conflict detected. One or more target ports are already in use."
    return "Docker run command failed"


def create_migration_resource(
    *,
    Resource,
    app,
    request,
    datetime_cls,
    migration_progress,
    migration_cancel_flags,
    load_servers_config,
    get_dockerpilot,
    execute_command_via_ssh,
    execute_docker_command_via_ssh,
    save_deployment_config,
    execute_shell_script_via_ssh=None,
    open_ssh_client_for_transfer=None,
    infer_port_mapping_for_host_network,
    recovery_journal_dir=None,
):
    """Return the container migration resource class with injected dependencies."""

    datetime = datetime_cls
    _migration_progress = migration_progress
    _migration_cancel_flags = migration_cancel_flags
    _infer_port_mapping_for_host_network = infer_port_mapping_for_host_network

    # Backward-compatible defaults for callers that only construct the resource
    # for validation/unit tests. Production app wiring injects the strict
    # script executor and verified SFTP client explicitly.
    if execute_shell_script_via_ssh is None:
        execute_shell_script_via_ssh = execute_command_via_ssh
    if open_ssh_client_for_transfer is None:
        def open_ssh_client_for_transfer(_server_config):
            raise RuntimeError("Verified SSH transfer client is required for remote migration")

    class ContainerMigrate(Resource):
        """Migrate container from one server to another"""
        def post(self):
            spec = MigrationSpec.from_payload(request.get_json())
            if spec.copy_only is not False:
                return {"error": "Use the asynchronous copy endpoint."}, 400
            return self.migration_runner.run_inline(spec).to_response()

        def _copy_inputs(self, data):
            if not isinstance(data, dict):
                raise ValueError("Copy parameters are required")
            name = data.get("container_name")
            target_id = data.get("target_server_id")
            source_id = data.get("source_container_id")
            include_data = data.get("include_data", False)
            if (
                data.get("source_server_id") != "local"
                or data.get("copy_only") is not True
                or data.get("stop_source", False) is not False
                or not isinstance(include_data, bool)
                or not isinstance(name, str)
                or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name)
                or not isinstance(source_id, str)
                or not re.fullmatch(r"[a-f0-9]{12,64}", source_id)
                or not isinstance(target_id, str)
                or target_id == "local"
            ):
                raise ValueError("Select a local source container and a different registered target.")
            target = next(
                (server for server in load_servers_config().get("servers", [])
                 if server.get("id") == target_id), None
            )
            if target is None:
                raise ValueError("Target server is not registered.")
            client = get_dockerpilot().client
            local_id = client.info().get("ID")
            target_engine = self._copy_engine_id(target)
            if not local_id or data.get("source_engine_id") != local_id or local_id == target_engine:
                raise ValueError("Local and target Docker engines must match the selected, distinct hosts.")
            source = client.containers.get(source_id)
            if source.name != name or not source.id.startswith(source_id):
                raise ValueError("Source selection changed. Refresh the container list.")
            self._check_copy_target(target, name)
            return source, target, include_data, target_engine

        def _copy_engine_id(self, target):
            engine = execute_docker_command_via_ssh(target, "info --format '{{.ID}}'").strip()
            if not re.fullmatch(r"[a-zA-Z0-9:_-]{1,128}", engine):
                raise ValueError("Could not identify the target Docker engine.")
            return engine

        def _migration_engine_id(self, server):
            """The CLI and SDK must address the same local Docker daemon."""
            cli_id = validated_engine_id(
                execute_docker_command_via_ssh(server, "info --format '{{.ID}}'")
            )
            if server is None or server.get("id") == "local":
                sdk_id = validated_engine_id(get_dockerpilot().client.info().get("ID"))
                if sdk_id != cli_id:
                    raise RecoveryJournalError("Local Docker SDK and CLI engine identity mismatch.")
            return cli_id

        def _check_copy_target(self, target, name):
            names = execute_docker_command_via_ssh(target, "ps -a --format '{{.Names}}'")
            if not isinstance(names, str):
                raise ValueError("Could not list containers on the target Docker engine.")
            if name in names.splitlines():
                raise ValueError("A container with this name already exists on the target.")

        def copy_plan(self, data):
            source, target, include_data, _ = self._copy_inputs(data)
            config = self._copy_configuration(source, target, include_data)
            return {
                "container": source.name,
                "image": source.attrs.get("Config", {}).get("Image"),
                "target": target.get("name") or target.get("hostname"),
                "network": config["network"],
                "ports": config["copy_ports"],
                "mounts": [
                    {"destination": m["destination"], "type": m["type"],
                     "copy": include_data and m["type"] == "volume"}
                    for m in config["mounts"] if m["type"] != "tmpfs"
                ] + [
                    {"destination": destination, "type": "tmpfs", "copy": False}
                    for destination in config["copy_tmpfs"]
                ],
                "compose_project": (source.attrs.get("Config", {}).get("Labels") or {}).get("com.docker.compose.project"),
            }

        def _copy_configuration(self, source, target, include_data):
            attrs = source.attrs
            host_config = attrs.get("HostConfig") or {}
            config = self._extract_container_config(source)
            self._validate_healthcheck_replay(config.get("healthcheck"), None, attrs.get("Image"))
            target_platform = execute_docker_command_via_ssh(target, "version --format '{{.Server.Os}}/{{.Server.Arch}}'").strip()
            image = source.image.attrs
            if target_platform != f"{image.get('Os')}/{image.get('Architecture')}":
                raise ValueError("The source image platform does not match the target Docker platform.")
            network = config["network"]
            if network in {"host"} or network.startswith("container:") or len((attrs.get("NetworkSettings") or {}).get("Networks") or {}) > 1:
                raise ValueError("Host, shared and multiple Docker networks require manual deployment.")
            if any(host_config.get(key) for key in ("Privileged", "Devices", "DeviceRequests", "CapAdd", "SecurityOpt", "PidMode", "DeviceCgroupRules", "VolumesFrom")):
                raise ValueError("Containers with host privileges, device mappings or custom security options require manual deployment.")
            _validate_copy_system_paths(host_config)
            groups = host_config.get("GroupAdd") or []
            if not isinstance(groups, list) or any(
                not isinstance(group, str) or not group.strip() for group in groups
            ):
                raise ValueError("Unsupported supplementary group configuration requires manual deployment.")
            if any(m.get("type") == "volume" and not m.get("name") for m in config["mounts"]):
                raise ValueError("A source volume has no Docker volume name.")
            tmpfs = host_config.get("Tmpfs") or {}
            if any(mount.get("Type") == "tmpfs" for mount in (host_config.get("Mounts") or [])) or any(
                mount["type"] == "tmpfs" and mount["destination"] not in tmpfs
                for mount in config["mounts"]
            ):
                raise ValueError("Tmpfs mounts that cannot be restored from HostConfig.Tmpfs require manual deployment.")
            config["copy_tmpfs"] = tmpfs
            named_volumes = [m["name"] for m in config["mounts"] if m["type"] == "volume"]
            if include_data and named_volumes:
                if source.status not in {"created", "exited"}:
                    raise ValueError("Stop the source before copying volume data, or copy without data.")
                if len(named_volumes) != len(set(named_volumes)):
                    raise ValueError("A named volume mounted more than once requires manual deployment.")
            if network not in {"bridge", "none", "host"}:
                execute_docker_command_via_ssh(target, shlex.join(["network", "inspect", network]))
            ports = []
            allocated = {}
            for port, bindings in (host_config.get("PortBindings") or {}).items():
                for binding in bindings or []:
                    ip = binding.get("HostIp") or ""
                    if ":" in ip:
                        ip = f"[{ip}]"
                    host_port = binding.get("HostPort") or ""
                    ports.append(f"{ip}:{host_port}:{port}" if ip else f"{host_port}:{port}")
                    if host_port:
                        allocated[str(len(allocated))] = host_port
            conflicts = self._check_port_availability(target, allocated)
            if conflicts:
                raise ValueError("Target Docker ports already in use: " + ", ".join(conflicts))
            config["copy_ports"] = ports
            config["copy_cap_drop"] = host_config.get("CapDrop") or []
            config["copy_group_add"] = groups
            config["copy_read_only_rootfs"] = bool(host_config.get("ReadonlyRootfs"))
            config["restart_policy"] = "no"
            config["copy_user"] = (attrs.get("Config") or {}).get("User")
            config["copy_workdir"] = (attrs.get("Config") or {}).get("WorkingDir")
            config["port_mapping"] = {}
            return config

        def start_copy(self, metadata):
            target = next(
                (server for server in load_servers_config().get("servers", [])
                 if server.get("id") == metadata["target_server_id"]), None
            )
            if target is None:
                raise ValueError("Target server is no longer registered.")
            container_id = metadata["created_container_id"]
            if not re.fullmatch(r"[a-f0-9]{64}", container_id):
                raise ValueError("Invalid destination container ID.")
            if not metadata.get("target_engine_id") or self._copy_engine_id(target) != metadata["target_engine_id"]:
                raise ValueError("The destination Docker engine changed.")
            status = execute_docker_command_via_ssh(
                target, shlex.join(["inspect", "--type", "container", "--format", "{{.State.Status}}", container_id])
            ).strip()
            if status != "created":
                raise ValueError("The target copy is no longer in the created state.")
            execute_docker_command_via_ssh(target, shlex.join(["start", container_id]))
            return {"success": True, "container_id": container_id}

        def _validate_healthcheck_replay(self, health, source_server, image_id):
            """Reject exec overrides that cannot be represented by Docker CLI."""
            _healthcheck_args(health)
            if health is None or health["Test"][0] != "CMD":
                return
            image_id = _require_image_id(image_id)
            try:
                if source_server is None or source_server.get("id") == "local":
                    raw = get_dockerpilot().client.images.get(image_id).attrs.get("Config", {}).get("Healthcheck")
                else:
                    raw = json.loads(execute_docker_command_via_ssh(
                        source_server, shlex.join(["image", "inspect", "--format", "{{json .Config.Healthcheck}}", image_id])
                    ))
                inherited = _normalize_healthcheck(raw)
            except Exception:
                raise ValueError("Could not verify inherited exec-form healthcheck; manual deployment required.") from None
            if inherited is None or inherited["Test"] != health["Test"]:
                raise ValueError("Runtime exec-form healthcheck cannot be replayed by Docker CLI; manual deployment required.")

        def _verify_created_healthcheck(self, target, container_id, image_id, expected):
            try:
                output = execute_docker_command_via_ssh(target, shlex.join([
                    "container", "inspect", "--format",
                    '{"id":{{json .Id}},"image":{{json .Image}},"healthcheck":{{json .Config.Healthcheck}}}',
                    container_id,
                ]))
                snapshot = json.loads(output)
                if (not isinstance(snapshot, dict) or snapshot.get("id") != container_id
                        or snapshot.get("image") != image_id or "healthcheck" not in snapshot
                        or _normalize_healthcheck(snapshot["healthcheck"]) != expected):
                    raise ValueError("mismatch")
            except Exception:
                raise RuntimeError("Target container healthcheck configuration could not be verified.") from None

        def _create_stopped_copy(self, source, target, config, include_data, image_id, target_engine, check_cancel, update_progress, operation_context, *, recovery=None):
            if self._copy_engine_id(target) != target_engine:
                raise ValueError("The destination Docker engine changed.")
            self._check_copy_target(target, source.name)
            self._verify_image_identity(target, image_id)
            check_cancel()
            source_data_guard = None
            if include_data:
                names = self._source_volume_names(config)
                if names:
                    def source_data_guard():
                        check_cancel()
                        source.reload()
                        if source.status not in {"created", "exited"}:
                            raise ValueError("Source must remain stopped while copying volume data.")
                        self._check_shared_volume_writers(None, names)
                    source_data_guard()
            if operation_context is not None:
                operation_context.begin_finalization()
            mounts = [mount.copy() for mount in config["mounts"] if mount["type"] == "volume"]
            config["volumes"] = {}
            config["copy_volume_mounts"] = []
            destination_volumes = {}
            for mount in mounts:
                name = mount["name"]
                if name not in destination_volumes:
                    destination_volumes[name] = "dockerpilot-copy-" + uuid.uuid4().hex
                volume = destination_volumes[name]
                mount["copy_target_volume"] = volume
                read_only = mount["rw"] is False or (
                    mount["rw"] is None and "ro" in mount["mode"].split(",")
                )
                config["copy_volume_mounts"].append((volume, mount["destination"], read_only))
            if include_data and mounts:
                summary = self._migrate_mount_data_between_servers(
                    source.name, {**config, "mounts": mounts}, None, target, check_cancel, update_progress,
                    source_data_guard=source_data_guard, recovery=recovery,
                )
                if summary["total_migrated"] != len(mounts):
                    raise ValueError("One or more named volumes could not be copied.")
            if source_data_guard is not None:
                source_data_guard()
            update_progress("creating", 95, "Creating stopped container on target...")
            cmd = self._build_docker_run_command(config, source.name, image_id, create_only=True)
            if recovery is not None:
                if not include_data:
                    for volume in destination_volumes.values():
                        recovery.record("volume", volume, "attempted")
                recovery.record("container", source.name, "attempted")
            created_id = execute_docker_command_via_ssh(target, cmd).strip()
            if not re.fullmatch(r"[a-f0-9]{64}", created_id):
                raise ValueError("Target Docker did not return a container ID.")
            if recovery is not None:
                recovery.record("container", source.name, "id_returned", container_id=created_id)
            self._verify_created_healthcheck(target, created_id, image_id, config.get("healthcheck"))
            return {"success": True, "created_container_id": created_id, "target_engine_id": target_engine}

        def execute_migration(self, data, *, operation_context=None):
            """Return bounded recovery observations on unsuccessful operations."""
            journal = None
            if recovery_journal_dir is not None:
                journal = RecoveryJournal(
                    recovery_journal_dir, data.get("source_server_id", "local"),
                    data.get("target_server_id"),
                )
            recovery = MigrationRecovery(journal)
            result = self._execute_migration(data, operation_context=operation_context, recovery=recovery)
            try:
                recovery.finish(success=isinstance(result, dict) and result.get("success") is True)
            except RecoveryJournalError:
                app.logger.error("Could not finalize migration recovery journal.")
                result = ({"error": "Could not finalize migration recovery journal; manual inspection required.",
                           "code": "RECOVERY_JOURNAL_FAILED"}, 500)
            if isinstance(result, tuple) and len(result) >= 2 and result[1] >= 400:
                report = recovery.report()
                if report is not None:
                    result = ({**result[0], "recovery": report}, *result[1:])
            return result

        def _execute_migration(self, data, *, operation_context=None, recovery):
            """Run the legacy migration without reading Flask request state."""
            try:
                container_name = data.get('container_name')
                source_server_id = data.get('source_server_id', 'local')
                target_server_id = data.get('target_server_id')
                copy_only = data.get('copy_only', False)
                include_data = data.get('include_data', False)  # Whether to migrate volumes/data
                stop_source = data.get('stop_source', False)  # Whether to stop source container
                
                if not container_name or not target_server_id:
                    return {'error': 'container_name and target_server_id are required'}, 400
                
                if source_server_id == target_server_id:
                    return {'error': 'Source and target servers must be different'}, 400
                
                if copy_only is not False:
                    try:
                        copy_source, copy_target, include_data, target_engine = self._copy_inputs(data)
                        copy_config = self._copy_configuration(copy_source, copy_target, include_data)
                    except ValueError as exc:
                        return {"error": str(exc)}, 400
                    except Exception:
                        return {"error": "Could not verify the source or target Docker host"}, 502

                # Initialize progress tracking
                if operation_context is None:
                    _migration_progress[container_name] = {
                        'stage': 'initializing',
                        'progress': 0,
                        'message': f'Inicjalizacja migracji {container_name}...',
                        'timestamp': datetime.now().isoformat(),
                        'logs': [f"[{datetime.now().strftime('%H:%M:%S')}] Initializing migration for {container_name}"],
                    }
                    _migration_cancel_flags[container_name] = False

                def cancellation_requested():
                    if operation_context is not None:
                        return operation_context.cancelled()
                    return _migration_cancel_flags.get(container_name, False)
                
                def check_cancel():
                    """Check if migration was cancelled"""
                    if cancellation_requested():
                        raise Exception('Migration was cancelled by user')
                
                def update_progress(stage, progress, message):
                    """Update migration progress"""
                    if operation_context is not None:
                        operation_context.update_progress(stage, progress, message)
                    elif not _migration_cancel_flags.get(container_name, False):
                        prev = _migration_progress.get(container_name, {})
                        logs = list(prev.get('logs', []))
                        line = f"[{datetime.now().strftime('%H:%M:%S')}] {message}"
                        if not logs or logs[-1] != line:
                            logs.append(line)
                        logs = logs[-300:]  # keep recent lines only
                        _migration_progress[container_name] = {
                            'stage': stage,
                            'progress': progress,
                            'message': message,
                            'timestamp': datetime.now().isoformat(),
                            'logs': logs
                        }
                
                # Load server configs
                config = load_servers_config()
                target_server = None
                if target_server_id == 'local':
                    # Local server - create a dummy config for local operations
                    target_server = {'id': 'local', 'hostname': 'localhost'}
                else:
                    for server in config.get('servers', []):
                        if server.get('id') == target_server_id:
                            target_server = server
                            break
                    
                    if not target_server:
                        update_progress('failed', 0, 'Target server not found')
                        return {'error': 'Target server not found'}, 404
                
                # Get source server config
                source_server = None
                if source_server_id != 'local':
                    for server in config.get('servers', []):
                        if server.get('id') == source_server_id:
                            source_server = server
                            break
                    if not source_server:
                        update_progress('failed', 0, 'Source server not found')
                        return {'error': 'Source server not found'}, 404
                
                if recovery_journal_dir is not None:
                    # Copy planning may have read a separate config snapshot.
                    # Use its validated target consistently for the entire copy.
                    if copy_only:
                        target_server = copy_target
                    recovery.bind_target_engine(
                        lambda: self._migration_engine_id(target_server),
                        expected=target_engine if copy_only else None,
                    )
                    recovery.bind_source_engine(
                        lambda: self._migration_engine_id(source_server),
                        expected=data.get("source_engine_id") if copy_only else None,
                    )

                app.logger.info(f"Starting migration of {container_name} from {source_server_id} to {target_server_id}")
                
                # Step 1: Extract container configuration from source
                update_progress('extracting', 10, 'Extracting container configuration from source...')
                check_cancel()
                
                container_config = None
                image_tag = None
                source_container_id = None
                export_image_tag = None  # Tag used for export/import
                
                # Create export image tag early (needed for deployment config)
                timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
                export_image_tag = f"{container_name}_migrated:{timestamp}-{uuid.uuid4().hex}"
                if copy_only:
                    export_image_tag = 'dockerpilot-copy:' + uuid.uuid4().hex
                
                if source_server_id == 'local':
                    # Get from local Docker
                    pilot = get_dockerpilot()
                    try:
                        container = copy_source if copy_only else pilot.client.containers.get(container_name)
                        attrs = container.attrs
                        image_id = _require_image_id(attrs.get("Image"))
                        if not copy_only:
                            source_container_id = _require_source_container_id(attrs.get("Id"))
                        
                        # Extract image tag
                        image_tag = attrs.get('Config', {}).get('Image', '')
                        if not image_tag:
                            image_tag = container.image.tags[0] if container.image.tags else container.image.id
                        
                        # Extract full configuration
                        container_config = copy_config if copy_only else self._extract_container_config(container)
                    except Exception as e:
                        safe_error = _redact_sensitive_text(e)
                        app.logger.error(
                            "Error extracting container config for %s: %s",
                            container_name,
                            _safe_error_message(e),
                        )
                        update_progress('failed', 0, f'Error extracting container configuration: {safe_error}')
                        return {'error': f'Failed to get container from source: {safe_error}'}, 500
                else:
                    # Get from remote server via SSH
                    try:
                        # Get container inspect output
                        inspect_output = execute_docker_command_via_ssh(
                            source_server,
                            shlex.join(["container", "inspect", "--format", "{{json .}}", container_name])
                        )
                        # Clean up inspect output - remove any trailing whitespace/newlines
                        inspect_output = inspect_output.strip()
                        # Try to parse JSON
                        try:
                            attrs = json.loads(inspect_output)
                        except json.JSONDecodeError as e:
                            app.logger.error(
                                "Failed to parse docker inspect JSON for %s (output_length=%d)",
                                container_name,
                                len(inspect_output),
                            )
                            update_progress('failed', 0, f'Error parsing container configuration: {_redact_sensitive_text(e)}')
                            raise Exception(f"Failed to parse container inspect output as JSON: {_redact_sensitive_text(e)}")
                        
                        image_id = _require_image_id(attrs.get('Image'))
                        source_container_id = _require_source_container_id(attrs.get('Id'))
                        image_tag = attrs.get('Config', {}).get('Image') or image_id
                        
                        # Extract configuration from inspect output
                        container_config = self._extract_container_config_from_inspect(attrs)
                    except json.JSONDecodeError as e:
                        app.logger.error("JSON decode error for container %s: %s", container_name, _safe_error_message(e))
                        update_progress('failed', 0, f'Błąd podczas parsowania konfiguracji kontenera: {_redact_sensitive_text(e)}')
                        return {'error': f'Failed to parse container inspect output: {_redact_sensitive_text(e)}'}, 500
                    except Exception as e:
                        safe_error = _redact_sensitive_text(e)
                        app.logger.error(
                            "Error extracting container config from remote for %s: %s",
                            container_name,
                            _safe_error_message(e),
                        )
                        update_progress('failed', 0, f'Error extracting container configuration: {safe_error}')
                        return {'error': f'Failed to get container from source server: {safe_error}'}, 500
    
                recovery.check_engines()
                try:
                    self._validate_healthcheck_replay(container_config.get("healthcheck"), source_server, image_id)
                except ValueError as exc:
                    message = str(exc)
                    update_progress('failed', 0, message)
                    return {'error': message, 'code': 'UNSUPPORTED_HEALTHCHECK'}, 400
                # Legacy migration has no transactional rollback for existing
                # containers or their mount data. Refuse replacement before export.
                conflict = self._migration_target_conflict(target_server, container_name)
                if conflict:
                    update_progress('failed', 0, conflict)
                    return {'error': conflict}, 409

                if container_config and container_config.get('skipped_bind_mounts'):
                    skipped = container_config['skipped_bind_mounts']
                    app.logger.warning(
                        f"Skipping {len(skipped)} bind mount(s) during migration for {container_name}: {skipped}"
                    )
                
                # Cold-copy gate for classic migration. Never stop a running source
                # implicitly. No-data migration and stopped-copy planning retain their semantics.
                source_data_guard = None
                if not copy_only and include_data and (
                    container_config.get("mounts") or container_config.get("volumes")
                ):
                    try:
                        baseline = self._stopped_source_snapshot(source_server, source_container_id, image_id)
                        source_volumes = self._source_volume_names(container_config)
                        source_binds = self._source_bind_paths(container_config)
                        bind_baseline = self._check_shared_volume_writers(
                            source_server, source_volumes, bind_paths=source_binds
                        )
                    except Exception as exc:
                        message = "Source data preflight failed: " + _redact_sensitive_text(exc)
                        update_progress('failed', 0, message)
                        return {'error': message, 'code': 'SOURCE_DATA_NOT_QUIESCENT'}, 409

                    def source_data_guard():
                        check_cancel()
                        if self._stopped_source_snapshot(source_server, source_container_id, image_id) != baseline:
                            raise RuntimeError("Source lifecycle changed during data migration; refusing cutover.")
                        if self._check_shared_volume_writers(
                            source_server, source_volumes, bind_paths=source_binds
                        ) != bind_baseline:
                            raise RuntimeError("Source bind path changed during data migration.")

                if not copy_only:
                    # Step 1.5: Save deployment config (YAML) for proper container recreation
                    update_progress('saving_config', 15, 'Saving deployment configuration...')
                    check_cancel()
                
                    try:
                        # Create deployment config structure
                        deployment_config = {
                            'deployment': {
                                'image_tag': container_config.get('image_tag', image_tag),
                                'container_name': container_name,
                                'port_mapping': container_config.get('port_mapping', {}),
                                'environment': container_config.get('environment', {}),
                                'volumes': container_config.get('volumes', {}),
                                'restart_policy': container_config.get('restart_policy', 'unless-stopped'),
                                'network': container_config.get('network', 'bridge'),
                                'cpu_limit': container_config.get('cpu_limit'),
                                'memory_limit': container_config.get('memory_limit')
                            }
                        }
                    
                        # Add command if present
                        if container_config.get('command'):
                            # Convert list to string if needed
                            cmd = container_config['command']
                            if isinstance(cmd, list):
                                deployment_config['deployment']['command'] = ' '.join(cmd) if cmd else None
                            else:
                                deployment_config['deployment']['command'] = cmd
                    
                        # Save deployment config
                        config_path = save_deployment_config(
                            container_name,
                            deployment_config,
                            image_tag=export_image_tag
                        )
                        app.logger.info(f"Saved deployment config to: {config_path}")
                    except Exception as e:
                        app.logger.warning(
                            "Failed to save deployment config: %s. Continuing with migration...",
                            _safe_error_message(e),
                        )
                        # Don't fail migration if config save fails
                
                # Step 2: Export image from source
                recovery.check_source_engine()
                update_progress('exporting', 20, f'Exporting image {image_tag} from source...')
                check_cancel()
                
                app.logger.info(f"Exporting image {image_tag} from source...")
                image_export_path = None
                
                # export_image_tag was already created earlier (before saving deployment config)
                if source_server_id == 'local':
                    # Export image locally
                    image_export_path = self._new_local_archive()
                    
                    try:
                        # Get the image object
                        source_image = pilot.client.images.get(image_id)
                        if source_image.id != image_id:
                            raise RuntimeError('Source image ID mismatch.')
                        app.logger.info(f"Source image ID: {image_id}, Tags: {source_image.tags}")
                        
                        # Tag the image with export tag
                        app.logger.info(f"Tagging image {image_tag} as {export_image_tag}...")
                        source_image.tag(export_image_tag)
                        
                        self._verify_image_identity(None, image_id, export_image_tag)

                        # Save image to tar using image ID (more reliable than tag)
                        # But also include the tag so it's preserved
                        app.logger.info(f"Saving image {export_image_tag} (ID: {image_id}) to {image_export_path}...")
                        recovery.check_source_engine()
                        result = subprocess.run(
                            ['docker', 'save', '-o', image_export_path, export_image_tag],
                            capture_output=True,
                            text=True,
                            timeout=300
                        )
                        if result.returncode != 0:
                            app.logger.error(
                                "docker save failed (exit=%d, stdout_length=%d, stderr_length=%d)",
                                result.returncode,
                                len(result.stdout or ''),
                                len(result.stderr or ''),
                            )
                            # Try with image ID as fallback
                            app.logger.info(f"Trying docker save with image ID as fallback...")
                            recovery.check_source_engine()
                            result = subprocess.run(
                                ['docker', 'save', '-o', image_export_path, image_id],
                                capture_output=True,
                                text=True,
                                timeout=300
                            )
                            if result.returncode != 0:
                                raise Exception(f"Failed to save image: {result.stderr}")
                            app.logger.warning(f"Saved using image ID instead of tag. Tag may not be preserved.")
                        
                        self._seal_local_archive(image_export_path)
                        if os.path.getsize(image_export_path) == 0:
                            raise RuntimeError("Source image archive is empty.")
                        expected_image_sha256 = self._archive_sha256(
                            None, image_export_path, check_cancel
                        )
                        app.logger.info(f"Image saved successfully. File size: {os.path.getsize(image_export_path)} bytes")
                    except Exception as e:
                        error_msg = f'Failed to export image: {_redact_sensitive_text(e)}'
                        app.logger.error("Migration error during local image export: %s", _safe_error_message(e))
                        self._cleanup_local_archive(image_export_path)
                        update_progress('failed', 0, error_msg)
                        return {'error': error_msg}, 500
                else:
                    # Export image from remote server
                    image_export_path = self._new_local_archive()
                    
                    try:
                        # export_image_tag is already defined above
                        # Tag and save image on remote server
                        execute_docker_command_via_ssh(
                            source_server,
                            shlex.join(["tag", image_id, export_image_tag])
                        )
                        
                        self._verify_image_identity(source_server, image_id, export_image_tag)
                        app.logger.info(f"Tagged image on remote source with tag: {export_image_tag}")
                        
                        last_download_logged_percent = -1
                        
                        # Add callback to check for cancellation during download
                        def download_progress(transferred, total):
                            # Check if migration was cancelled during download
                            if cancellation_requested():
                                app.logger.info(f"Migration cancelled during download at {transferred / (1024*1024):.2f} MB")
                                raise Exception('Migration was cancelled by user')
                            if total > 0:
                                nonlocal last_download_logged_percent
                                percent = (transferred / total) * 100
                                current_bucket = int(percent) // 10
                                if current_bucket > last_download_logged_percent:
                                    update_progress(
                                        'exporting',
                                        25 + int(percent * 0.2),  # 25-45
                                        f"Downloading image from source: {percent:.1f}% ({transferred / (1024*1024):.2f} MB / {total / (1024*1024):.2f} MB)"
                                    )
                                    last_download_logged_percent = current_bucket
                        
                        expected_image_sha256 = self._export_remote_image(
                            source_server, export_image_tag, image_export_path,
                            download_progress, check_cancel,
                            **({"engine_guard": recovery.check_source_engine} if recovery_journal_dir is not None else {}),
                        )
                    except Exception as e:
                        error_msg = f'Failed to export image from remote: {_redact_sensitive_text(e)}'
                        app.logger.error("Migration error during remote image export: %s", _safe_error_message(e))
                        self._cleanup_local_archive(image_export_path)
                        update_progress('failed', 0, error_msg)
                        return {'error': error_msg}, 500
                
                # Step 3: Transfer image to target server
                try:
                    if target_server_id == 'local':
                        update_progress('loading', 70, 'Loading image on local server...')
                        if self._archive_sha256(None, image_export_path, check_cancel) != expected_image_sha256:
                            raise RuntimeError("Image archive SHA-256 mismatch before load.")
                        check_cancel()
                        recovery.record("image", image_id, "attempted")
                        result = subprocess.run(
                            ['docker', 'load', '-i', image_export_path],
                            capture_output=True, text=True, timeout=300
                        )
                        if result.returncode != 0:
                            raise RuntimeError(f"Failed to load image: {_redact_sensitive_text(result.stderr)}")
                    else:
                        update_progress('transferring', 50, 'Transferring image to target server...')
                        check_cancel()
                        last_logged_percent = -1
                        def upload_progress(transferred, total):
                            nonlocal last_logged_percent
                            # Check if migration was cancelled during upload
                            if cancellation_requested():
                                app.logger.info(f"Migration cancelled during upload at {transferred / (1024*1024):.2f} MB")
                                raise Exception('Migration was cancelled by user')
                            
                            if total > 0:
                                percent = (transferred / total) * 100
                                if int(percent) // 10 > last_logged_percent:  # Log every 10%
                                    app.logger.info(f"Upload progress: {percent:.1f}% ({transferred / (1024*1024):.2f} MB / {total / (1024*1024):.2f} MB)")
                                    update_progress(
                                        'transferring',
                                        50 + int(percent * 0.2),  # 50-70
                                        f"Uploading image to target: {percent:.1f}% ({transferred / (1024*1024):.2f} MB / {total / (1024*1024):.2f} MB)"
                                    )
                                    last_logged_percent = int(percent) // 10
                        
                        recovery.record("image", image_id, "attempted")
                        self._load_remote_image(
                            target_server, image_export_path, upload_progress,
                            check_cancel, update_progress, expected_sha256=expected_image_sha256,
                            **({"engine_guard": recovery.check_engines} if recovery_journal_dir is not None else {}),
                        )

                    destination = None if target_server_id == 'local' else target_server
                    self._verify_image_identity(destination, image_id)
                    recovery.record("image", image_id, "verified")
                    if not copy_only:
                        recovery.check_engines()
                        # Preserve the deployment-config tag even when save fell back to the ID.
                        # The tag is operation-specific and is never used to select the runtime image.
                        if destination is None:
                            get_dockerpilot().client.images.get(image_id).tag(export_image_tag)
                        else:
                            execute_docker_command_via_ssh(
                                destination, shlex.join(["tag", image_id, export_image_tag])
                            )
                        self._verify_image_identity(destination, image_id, export_image_tag)
                except Exception as e:
                    error_msg = f'Failed to transfer or verify image: {_redact_sensitive_text(e)}'
                    app.logger.error("Migration image verification failed: %s", _safe_error_message(e))
                    update_progress('failed', 0, error_msg)
                    return {'error': error_msg}, 500
                finally:
                    self._cleanup_local_archive(image_export_path)

                if copy_only:
                    return self._create_stopped_copy(
                        copy_source, copy_target, copy_config, include_data,
                        image_id, target_engine, check_cancel, update_progress, operation_context,
                        recovery=recovery,
                    )

                # Step 4: Recheck before any irreversible target-side changes.
                update_progress('preparing', 80, 'Preparing target server...')
                check_cancel()
                conflict = self._migration_target_conflict(target_server, container_name)
                if conflict:
                    update_progress('failed', 0, conflict)
                    return {'error': conflict}, 409

                try:
                    source_arch = self._get_server_architecture(source_server)
                    arch_validation = self._validate_architecture_compatibility(target_server, image_id)
                    target_arch = arch_validation["target_arch"]
                    target_arch_for_run = arch_validation["image_platform"]
                    if arch_validation.get("migration_possible") is not True:
                        message = "Target cannot execute the image platform; required emulation is unavailable."
                        update_progress('failed', 0, message)
                        return {'error': message, 'code': 'EMULATION_UNAVAILABLE'}, 400
                    conflicts = self._check_port_availability(target_server, container_config.get('port_mapping', {}))
                    if conflicts:
                        message = "Port(s) already in use on target server: " + ", ".join(conflicts)
                        update_progress('failed', 0, message)
                        return {'error': message, 'code': 'TARGET_PORT_CONFLICT'}, 409
                    check_cancel()
                except Exception as exc:
                    message = "Target preflight failed: " + _redact_sensitive_text(exc)
                    update_progress('failed', 0, message)
                    return {'error': message, 'code': 'TARGET_PREFLIGHT_FAILED'}, 500

                if source_data_guard is not None:
                    try:
                        source_data_guard()
                    except Exception as exc:
                        message = "Source data preflight failed: " + _redact_sensitive_text(exc)
                        update_progress('failed', 0, message)
                        return {'error': message, 'code': 'SOURCE_DATA_NOT_QUIESCENT'}, 409

                # Mount transfer and container creation cannot be rolled back atomically.
                if operation_context is not None:
                    operation_context.begin_finalization()

                # Step 4.5: Migrate mounted data (bind mounts + named volumes) when requested
                migration_summary = {
                    'migrated': [],
                    'skipped': [],
                    'total_migrated': 0,
                    'total_skipped': 0,
                    'total_transferable': 0,
                }
                if include_data:
                    update_progress('migrating_data', 84, 'Migrating mount data to target server...')
                    check_cancel()
                    try:
                        migration_summary = self._migrate_mount_data_between_servers(
                            container_name=container_name,
                            container_config=container_config,
                            source_server=source_server if source_server_id != 'local' else None,
                            target_server=target_server if target_server_id != 'local' else None,
                            check_cancel=check_cancel,
                            update_progress=update_progress,
                            source_data_guard=source_data_guard, recovery=recovery,
                        )
    
                        skipped_mounts = migration_summary.get('skipped', []) if isinstance(migration_summary, dict) else []
                        source_mounts = container_config.get('mounts') or []
                        volume_destinations = [
                            (m.get('destination') or '').rstrip('/')
                            for m in source_mounts
                            if (m.get('type') or '').strip() == 'volume' and (m.get('destination') or '').strip()
                        ]
    
                        # Remove skipped bind mounts from runtime config to avoid masking migrated volume data.
                        skipped_bind_sources = {
                            (item.get('source') or '').strip()
                            for item in skipped_mounts
                            if (item.get('type') or '').strip() == 'bind' and (item.get('source') or '').strip()
                        }
                        if skipped_bind_sources:
                            for skipped_source in skipped_bind_sources:
                                if skipped_source in (container_config.get('volumes') or {}):
                                    container_config['volumes'].pop(skipped_source, None)
                            container_config['mounts'] = [
                                m for m in source_mounts
                                if not (
                                    (m.get('type') or '').strip() == 'bind'
                                    and (m.get('source') or '').strip() in skipped_bind_sources
                                )
                            ]
    
                        def _starts_with_path(path_value: str, prefix: str) -> bool:
                            normalized = (path_value or '').rstrip('/')
                            base = (prefix or '').rstrip('/')
                            return normalized == base or normalized.startswith(base + '/')
    
                        critical_data_prefixes = (
                            '/database',
                            '/data',
                            '/var/lib',
                            '/hadr',
                            '/bitnami',
                            '/usr/share/elasticsearch/data',
                            '/kafka',
                        )
    
                        risky_skips = []
                        for skipped in skipped_mounts:
                            destination = (skipped.get('destination') or '').rstrip('/')
                            reason = skipped.get('reason') or 'unknown'
                            overlaps_volume = any(_starts_with_path(destination, vol_dest) for vol_dest in volume_destinations if vol_dest)
                            is_critical_destination = any(_starts_with_path(destination, critical) for critical in critical_data_prefixes)
                            if overlaps_volume or is_critical_destination or reason in ('placeholder_path', 'missing_source'):
                                risky_skips.append({
                                    'source': skipped.get('source', ''),
                                    'destination': destination,
                                    'reason': reason,
                                    'overlaps_volume': overlaps_volume,
                                })
    
                        if risky_skips:
                            preview = ', '.join(
                                f"{item.get('source') or '<unknown>'}->{item.get('destination') or '<unknown>'} ({item.get('reason')})"
                                for item in risky_skips[:4]
                            )
                            error_msg = (
                                "Stateful data migration blocked: one or more critical bind mounts were skipped or unresolved. "
                                f"Refusing to continue to avoid false-success empty container. Affected mounts: {preview}"
                            )
                            app.logger.error(error_msg)
                            update_progress('failed', 0, error_msg)
                            return {'error': error_msg, 'data_migration': migration_summary}, 400
    
                        if skipped_mounts:
                            app.logger.warning(
                                f"Data migration skipped {len(skipped_mounts)} non-critical mount(s) for {container_name}: {skipped_mounts}"
                            )
                            update_progress(
                                'migrating_data',
                                89,
                                f"Skipped {len(skipped_mounts)} non-critical mount(s); continuing migration."
                            )
                    except Exception as e:
                        error_msg = f"Data migration failed: {_redact_sensitive_text(e)}"
                        app.logger.error("Data migration failed: %s", _safe_error_message(e))
                        update_progress('failed', 0, error_msg)
                        return {'error': error_msg}, 500
                
                # Step 6: Create and run container on target server
                update_progress('creating', 90, 'Creating and starting container on target server...')
                check_cancel()
                
                # Always create from the verified immutable image ID, not a mutable tag.
                target_image_tag = image_id
                self._verify_image_identity(
                    None if target_server_id == 'local' else target_server, image_id
                )

                app.logger.info(f"Creating container on target server using image tag: {target_image_tag}...")
                try:
                    
                    if source_data_guard is not None:
                        source_data_guard()
                    # Recheck mutable port and platform conditions before creating the container.
                    arch_validation = self._validate_architecture_compatibility(target_server, image_id)
                    if (arch_validation.get("migration_possible") is not True
                            or arch_validation["target_arch"] != target_arch
                            or arch_validation["image_platform"] != target_arch_for_run):
                        raise RuntimeError("Target architecture or emulation changed after preflight.")
                    conflicts = self._check_port_availability(target_server, container_config.get('port_mapping', {}))
                    if conflicts:
                        raise RuntimeError("Port(s) already in use on target server: " + ", ".join(conflicts))

                    # Build docker run command from config
                    # Use platform_flag (image platform) for target_arch parameter
                    docker_run_cmd = self._build_docker_run_command(
                        container_config, 
                        container_name, 
                        target_image_tag,
                        target_arch=target_arch_for_run,
                        source_arch=source_arch
                    )
                    
                    app.logger.info(
                        "Prepared docker run command for %s "
                        "(image=%s, env_count=%d, port_count=%d, volume_count=%d)",
                        container_name,
                        target_image_tag,
                        len(container_config.get('environment', {})),
                        len(container_config.get('port_mapping', {})),
                        len(container_config.get('volumes', {})),
                    )

                    self._verify_image_identity(
                        None if target_server_id == 'local' else target_server, image_id
                    )

                    conflict = self._migration_target_conflict(target_server, container_name)
                    if conflict:
                        update_progress('failed', 0, conflict)
                        return {'error': conflict}, 409

                    # A lost docker run response does not imply nothing was created.
                    recovery.record("container", container_name, "attempted")
                    # Execute on target server
                    if target_server_id == 'local':
                        # Local server: execute Docker argv directly; never invoke a shell.
                        docker_run_argv = ['docker', *shlex.split(docker_run_cmd)]
                        app.logger.info("Executing prepared docker run command locally for %s", container_name)
                        result = subprocess.run(
                            docker_run_argv,
                            shell=False,
                            capture_output=True,
                            text=True,
                            timeout=300
                        )
                        app.logger.info(f"Command exit code: {result.returncode}")
                        app.logger.debug(
                            "docker run output captured (stdout_length=%d, stderr_length=%d)",
                            len(result.stdout or ''),
                            len(result.stderr or ''),
                        )
                        if result.returncode != 0:
                            app.logger.error(
                                "docker run failed (exit=%d, stderr=%s)",
                                result.returncode,
                                _redact_sensitive_text(result.stderr or '')[:_MAX_SAFE_ERROR_LENGTH],
                            )
                            raise Exception(
                                _classify_container_start_error(
                                    result.stderr or '',
                                    source_arch=source_arch,
                                    target_arch=target_arch,
                                )
                            )
                        created_container_id = (result.stdout or '').strip()
                    else:
                        # Remote server - use SSH
                        app.logger.info(
                            "Executing prepared docker run command remotely for %s on %s",
                            container_name,
                            target_server.get('hostname'),
                        )
                        try:
                            output = execute_docker_command_via_ssh(target_server, docker_run_cmd)
                            created_container_id = output.strip() if isinstance(output, str) else None
                            app.logger.debug(
                                "Remote docker run completed (output_length=%d)",
                                len(output or ''),
                            )
                        except Exception as ssh_error:
                            app.logger.error(
                                "Remote docker run failed: %s",
                                _safe_error_message(ssh_error),
                            )
                            raise Exception(
                                _classify_container_start_error(
                                    ssh_error,
                                    source_arch=source_arch,
                                    target_arch=target_arch,
                                )
                            ) from ssh_error
                    
                    if isinstance(created_container_id, str) and re.fullmatch(r"[a-f0-9]{64}", created_container_id):
                        recovery.record("container", container_name, "id_returned", container_id=created_container_id)
                    update_progress('validating', 94, 'Checking target container readiness before cutover...')
                    try:
                        target_health = self._wait_for_target_ready(
                            target_server, created_container_id, image_id, check_cancel,
                            expected_healthcheck=container_config.get("healthcheck"),
                        )
                        recovery.record("container", container_name, "verified", container_id=created_container_id)
                    except Exception as exc:
                        message = (
                            "Target readiness verification failed; source was not stopped. "
                            "Target container and migrated data may remain for manual inspection. "
                            + _redact_sensitive_text(exc)
                        )
                        update_progress('failed', 0, message)
                        return {'error': message, 'code': 'TARGET_NOT_READY'}, 500
                    
                except Exception as e:
                    check_cancel()  # Check if it was cancelled
                    error_msg = _redact_sensitive_text(e)
                    
                    # Provide helpful error messages for common issues
                    if 'platform' in error_msg.lower() and ('does not match' in error_msg.lower() or 'no specific platform' in error_msg.lower()):
                        error_msg = f"Architecture mismatch detected. The image platform ({source_arch if source_arch else 'unknown'}) does not match target server ({target_arch}). " \
                                   f"Try using a multi-arch image or specify --platform flag. Original error: {error_msg}"
                    elif 'port is already allocated' in error_msg.lower() or 'bind' in error_msg.lower() and 'failed' in error_msg.lower():
                        error_msg = f"Port conflict detected. One or more ports are already in use on the target server. " \
                                   f"Please stop the containers using these ports or modify port mappings. Original error: {error_msg}"
                    
                    update_progress('failed', 0, f'Error creating container: {error_msg}')
                    return {'error': f'Failed to create container on target: {error_msg}'}, 500
                
                # Step 7: Optionally stop source container
                if stop_source:
                    update_progress('stopping_source', 95, 'Stopping source container...')
                    check_cancel()
                    try:
                        recovery.check_engines()
                        self._stop_original_source(
                            source_server, source_container_id,
                            local_client=pilot.client if source_server_id == 'local' else None,
                            **({"engine_guard": recovery.check_engines} if recovery_journal_dir is not None else {}),
                        )
                    except Exception as e:
                        app.logger.warning("Failed to stop source container: %s", _safe_error_message(e))
                        message = "Target verified, but source stop could not be confirmed; manual inspection required."
                        update_progress('failed', 0, message)
                        return {'error': message, 'code': 'SOURCE_STOP_UNCONFIRMED',
                                'created_container_id': created_container_id,
                                'source_container_id': source_container_id}, 500

                recovery.check_engines()
                update_progress('completed', 100, f'Migration completed successfully! Container {container_name} is running on target server.')

                # Clean up progress after success
                if operation_context is None and container_name in _migration_progress:
                    # Keep progress for a short time to show success message
                    import threading
                    def cleanup_progress():
                        import time
                        time.sleep(5)  # Keep for 5 seconds
                        if container_name in _migration_progress:
                            del _migration_progress[container_name]
                        if container_name in _migration_cancel_flags:
                            del _migration_cancel_flags[container_name]
                    threading.Thread(target=cleanup_progress, daemon=True).start()
                
                return {
                    'success': True,
                    'message': f'Container {container_name} migrated successfully from {source_server_id} to {target_server_id}',
                    'container_name': container_name,
                    'source_server': source_server_id,
                    'target_server': target_server_id,
                    'data_migration': migration_summary if include_data else None,
                    'created_container_id': created_container_id,
                    'target_health': target_health,
                    'source_container_id': source_container_id,
                }
                
            except Exception as e:
                error_msg = _redact_sensitive_text(e)
                app.logger.error("Migration failed: %s", _safe_error_message(e))
                
                # Update progress with error (only if container_name is defined)
                if operation_context is None and container_name and container_name in _migration_progress:
                    if 'cancelled' in error_msg.lower():
                        _migration_progress[container_name] = {
                            'stage': 'cancelled',
                            'progress': _migration_progress[container_name].get('progress', 0),
                            'message': 'Migration was cancelled',
                            'timestamp': datetime.now().isoformat()
                        }
                    else:
                        _migration_progress[container_name] = {
                            'stage': 'failed',
                            'progress': _migration_progress[container_name].get('progress', 0),
                            'message': f'Migration error: {error_msg}',
                            'timestamp': datetime.now().isoformat()
                        }
                
                # Ensure we always return a proper error response
                return {'error': error_msg}, 500
        
        def _extract_container_config(self, container):
            """Extract container configuration from Docker container object"""
            attrs = container.attrs
            host_config = attrs.get('HostConfig', {})  # used early for PortBindings fallback
            network_mode = host_config.get('NetworkMode', 'bridge') if isinstance(host_config, dict) else 'bridge'
            if network_mode == 'default':
                network_mode = 'bridge'
            
            config = {
                'image_tag': attrs.get('Config', {}).get('Image', ''),
                'port_mapping': {},
                'environment': {},
                'volumes': {},
                'mounts': [],
                'restart_policy': 'no',
                'network': 'bridge',
                'cpu_limit': None,
                'memory_limit': None,
                'privileged': False,
                'command': None,
                'entrypoint': None,
                'skipped_bind_mounts': []
            }
            
            # Extract command and entrypoint
            container_config = attrs.get('Config', {})
            config['healthcheck'] = _normalize_healthcheck(container_config.get('Healthcheck'))
            if container_config.get('Cmd'):
                config['command'] = container_config['Cmd']
            if container_config.get('Entrypoint'):
                config['entrypoint'] = container_config['Entrypoint']
            
            # Extract ports
            if 'NetworkSettings' in attrs:
                ports = attrs['NetworkSettings'].get('Ports', {})
                app.logger.debug(f"Extracting ports from NetworkSettings.Ports: {ports}")
                for container_port, host_bindings in ports.items():
                    if host_bindings:
                        port_num = container_port.split('/')[0]
                        host_port = host_bindings[0].get('HostPort', '')
                        if host_port:
                            config['port_mapping'][port_num] = host_port
                            app.logger.debug(f"Extracted port mapping: {port_num} -> {host_port}")
                
                # NOTE:
                # Do not auto-map Config.ExposedPorts to host ports.
                # Exposed port means "container can listen", not "publish on host".
                # Auto-mapping (e.g. 22 -> 22) creates false conflicts during migrations.
                # Fallback: HostConfig.PortBindings (e.g. when NetworkSettings.Ports is empty or container uses host network)
                if not config['port_mapping'] and attrs.get('HostConfig', {}).get('PortBindings'):
                    for key, bindings in attrs['HostConfig']['PortBindings'].items():
                        if bindings and isinstance(bindings, list):
                            host_port = bindings[0].get('HostPort', '') if isinstance(bindings[0], dict) else ''
                            if host_port:
                                port_num = key.split('/')[0]
                                config['port_mapping'][port_num] = host_port
                                app.logger.debug(f"Extracted port from PortBindings: {port_num} -> {host_port}")
                
                if not config['port_mapping'] and network_mode == 'host':
                    inferred = _infer_port_mapping_for_host_network(attrs, config.get('image_tag', ''))
                    if inferred:
                        config['port_mapping'].update(inferred)
                        app.logger.info(
                            f"Inferred host-network port mapping for migration: {config['port_mapping']}"
                        )
    
                app.logger.info(f"Final port_mapping: {config['port_mapping']}")
            
            # Extract environment
            env_list = attrs.get('Config', {}).get('Env', [])
            for env_var in env_list:
                if '=' in env_var:
                    key, value = env_var.split('=', 1)
                    config['environment'][key] = value
            
            # Extract volumes and mount metadata (both bind mounts and named volumes)
            mounts = attrs.get('Mounts', [])
            for mount in mounts:
                mount_type = mount.get('Type', '')
                source = mount.get('Source', '')
                destination = mount.get('Destination', '')
                volume_name = mount.get('Name', '')
                if not destination:
                    continue
                config['mounts'].append({
                    'type': mount_type,
                    'source': source,
                    'destination': destination,
                    'name': volume_name,
                    'mode': mount.get('Mode') or '',
                    'rw': mount.get('RW'),
                })
                if mount_type == 'bind':
                    if source:
                        config['volumes'][source] = destination
                    continue
                if mount_type == 'volume':
                    volume_source = volume_name or source
                    if volume_source:
                        config['volumes'][volume_source] = destination
            
            # Extract restart policy
            restart_policy_config = host_config.get('RestartPolicy', {})
            if restart_policy_config:
                config['restart_policy'] = restart_policy_config.get('Name', 'no')
            
            # Extract network
            config['network'] = network_mode
            
            # Extract resource limits
            if 'NanoCpus' in host_config:
                try:
                    nano_cpus = int(host_config.get('NanoCpus', 0) or 0)
                    if nano_cpus > 0:
                        config['cpu_limit'] = str(nano_cpus / 1000000000)
                except Exception:
                    pass
            if 'Memory' in host_config and host_config['Memory'] > 0:
                memory_mb = host_config['Memory'] / (1024 * 1024)
                if memory_mb >= 1024:
                    config['memory_limit'] = f"{int(memory_mb / 1024)}Gi"
                else:
                    config['memory_limit'] = f"{int(memory_mb)}Mi"
            
            # Privileged flag
            config['privileged'] = host_config.get('Privileged', False)
            
            return config
        
        def _extract_container_config_from_inspect(self, attrs):
            """Extract container configuration from docker inspect JSON"""
            config = {
                'image_tag': attrs.get('Config', {}).get('Image', ''),
                'port_mapping': {},
                'environment': {},
                'volumes': {},
                'mounts': [],
                'restart_policy': 'no',
                'network': 'bridge',
                'cpu_limit': None,
                'memory_limit': None,
                'privileged': False,
                'command': None,
                'entrypoint': None,
                'skipped_bind_mounts': []
            }
            host_config = attrs.get('HostConfig', {})
            network_mode = host_config.get('NetworkMode', 'bridge') if isinstance(host_config, dict) else 'bridge'
            if network_mode == 'default':
                network_mode = 'bridge'
            
            # Extract command and entrypoint
            container_config = attrs.get('Config', {})
            config['healthcheck'] = _normalize_healthcheck(container_config.get('Healthcheck'))
            if container_config.get('Cmd'):
                config['command'] = container_config['Cmd']
            if container_config.get('Entrypoint'):
                config['entrypoint'] = container_config['Entrypoint']
            
            # Extract ports
            if 'NetworkSettings' in attrs:
                ports = attrs['NetworkSettings'].get('Ports', {})
                app.logger.debug(f"Extracting ports from NetworkSettings.Ports: {ports}")
                for container_port, host_bindings in ports.items():
                    if host_bindings:
                        port_num = container_port.split('/')[0]
                        host_port = host_bindings[0].get('HostPort', '')
                        if host_port:
                            config['port_mapping'][port_num] = host_port
                            app.logger.debug(f"Extracted port mapping: {port_num} -> {host_port}")
                
                # NOTE:
                # Do not auto-map Config.ExposedPorts to host ports.
                # Exposed port means "container can listen", not "publish on host".
                # Auto-mapping (e.g. 22 -> 22) creates false conflicts during migrations.
                # Fallback: HostConfig.PortBindings (e.g. when NetworkSettings.Ports is empty or container uses host network)
                if not config['port_mapping'] and attrs.get('HostConfig', {}).get('PortBindings'):
                    for key, bindings in attrs['HostConfig']['PortBindings'].items():
                        if bindings and isinstance(bindings, list):
                            host_port = bindings[0].get('HostPort', '') if isinstance(bindings[0], dict) else ''
                            if host_port:
                                port_num = key.split('/')[0]
                                config['port_mapping'][port_num] = host_port
                                app.logger.debug(f"Extracted port from PortBindings: {port_num} -> {host_port}")
                
                if not config['port_mapping'] and network_mode == 'host':
                    inferred = _infer_port_mapping_for_host_network(attrs, config.get('image_tag', ''))
                    if inferred:
                        config['port_mapping'].update(inferred)
                        app.logger.info(
                            f"Inferred host-network port mapping from inspect: {config['port_mapping']}"
                        )
    
                app.logger.info(f"Final port_mapping: {config['port_mapping']}")
            
            # Extract environment
            env_list = attrs.get('Config', {}).get('Env', [])
            for env_var in env_list:
                if '=' in env_var:
                    key, value = env_var.split('=', 1)
                    config['environment'][key] = value
            
            # Extract volumes and mount metadata (both bind mounts and named volumes)
            mounts = attrs.get('Mounts', [])
            for mount in mounts:
                mount_type = mount.get('Type', '')
                source = mount.get('Source', '')
                destination = mount.get('Destination', '')
                volume_name = mount.get('Name', '')
                if not destination:
                    continue
                config['mounts'].append({
                    'type': mount_type,
                    'source': source,
                    'destination': destination,
                    'name': volume_name,
                    'mode': mount.get('Mode', ''),
                })
                if mount_type == 'bind':
                    if source:
                        config['volumes'][source] = destination
                    continue
                if mount_type == 'volume':
                    volume_source = volume_name or source
                    if volume_source:
                        config['volumes'][volume_source] = destination
            
            # Extract restart policy
            restart_policy_config = host_config.get('RestartPolicy', {})
            if restart_policy_config:
                config['restart_policy'] = restart_policy_config.get('Name', 'no')
            
            # Extract network
            config['network'] = network_mode
            
            # Extract resource limits
            if 'NanoCpus' in host_config:
                try:
                    nano_cpus = int(host_config.get('NanoCpus', 0) or 0)
                    if nano_cpus > 0:
                        config['cpu_limit'] = str(nano_cpus / 1000000000)
                except Exception:
                    pass
            if 'Memory' in host_config and host_config['Memory'] > 0:
                memory_mb = host_config['Memory'] / (1024 * 1024)
                if memory_mb >= 1024:
                    config['memory_limit'] = f"{int(memory_mb / 1024)}Gi"
                else:
                    config['memory_limit'] = f"{int(memory_mb)}Mi"
            
            # Privileged flag
            config['privileged'] = host_config.get('Privileged', False)
            
            return config
    
        def _open_ssh_client_for_transfer(self, server_config):
            """Open a strictly verified SSH client for SFTP transfers."""
            return open_ssh_client_for_transfer(server_config)

        def _source_volume_names(self, config):
            mounts = config.get("mounts") or []
            if mounts:
                names = {(m.get("name") or m.get("source") or "").strip()
                         for m in mounts if (m.get("type") or "").strip() == "volume"}
            else:
                names = {str(name).strip() for name in (config.get("volumes") or {})
                         if not str(name).startswith("/")}
            if any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+", name) for name in names):
                raise ValueError("Invalid source volume name.")
            return names

        def _source_bind_paths(self, config):
            mounts = config.get("mounts") or []
            paths = (
                {(m.get("source") or "").strip() for m in mounts
                 if (m.get("type") or "").strip() == "bind"}
                if mounts else
                {str(path).strip() for path in (config.get("volumes") or {})
                 if str(path).startswith("/")}
            )
            return {path for path in paths if path and path != "/"
                    and not any(path.startswith(prefix) for prefix in _BIND_SKIP_PREFIXES)}

        def _resolve_bind_path(self, server, path):
            if (not isinstance(path, str) or not path.startswith("/")
                    or any(char in path for char in ("\n", "\r", "\0"))):
                raise RuntimeError("Invalid source bind path.")
            output = execute_command_via_ssh(
                server, shlex.join(["realpath", "-e", "--", path])
            )
            if not isinstance(output, str):
                raise RuntimeError("Could not resolve source bind path.")
            resolved = output.removesuffix("\n")
            if (not resolved.startswith("/") or resolved.startswith("//")
                    or posixpath.normpath(resolved) != resolved
                    or any(char in resolved for char in ("\n", "\r", "\0"))):
                raise RuntimeError("Could not resolve source bind path.")
            return resolved

        def _bind_paths_overlap(self, first, second):
            return posixpath.commonpath([first, second]) in (first, second)

        def _check_shared_volume_writers(self, server, names, *, bind_paths=()):
            """Reject observed active RW users of named volumes or overlapping binds."""
            resolved = {path: self._resolve_bind_path(server, path) for path in sorted(bind_paths)}
            if not names and not resolved:
                return resolved
            cache = dict(resolved)
            output = execute_docker_command_via_ssh(
                server, "container ls --all --quiet --no-trunc"
            )
            if not isinstance(output, str):
                raise RuntimeError("Could not verify source container inventory.")
            ids = output.splitlines()
            if any(not re.fullmatch(r"[a-f0-9]{64}", cid) for cid in ids) or len(set(ids)) != len(ids):
                raise RuntimeError("Invalid source container inventory.")
            # Batch inspections and request only state/mount metadata, never environment.
            inspect_format = (
                '{"id":{{json .Id}},"state":{"Status":{{json .State.Status}},'
                '"Running":{{json .State.Running}},"Restarting":{{json .State.Restarting}},'
                '"Paused":{{json .State.Paused}},"Dead":{{json .State.Dead}}},'
                '"mounts":{{json .Mounts}}}'
            )
            for offset in range(0, len(ids), 50):
                batch = ids[offset:offset + 50]
                response = execute_docker_command_via_ssh(
                    server, shlex.join(["container", "inspect", "--format", inspect_format, *batch])
                )
                if not isinstance(response, str):
                    raise RuntimeError("Invalid source container inspection.")
                observed = set()
                for line in response.splitlines():
                    row = json.loads(line)
                    if (not isinstance(row, dict) or row.get("id") not in batch
                            or row["id"] in observed):
                        raise RuntimeError("Source container inventory changed during inspection.")
                    cid = row["id"]
                    observed.add(cid)
                    state, mounts = row.get("state"), row.get("mounts")
                    if not isinstance(state, dict) or not isinstance(mounts, list):
                        raise RuntimeError("Invalid source mount inventory.")
                    stopped = (state.get("Status") in ("created", "exited")
                               and all(state.get(key) is False for key in
                                       ("Running", "Restarting", "Paused", "Dead")))
                    for mount in mounts:
                        if not isinstance(mount, dict) or not isinstance(mount.get("Type"), str):
                            raise RuntimeError("Invalid source mount inventory.")
                        if mount["Type"] == "bind" and resolved and not stopped and mount.get("RW") is not False:
                            path = mount.get("Source")
                            if not isinstance(path, str):
                                raise RuntimeError("Invalid source bind inventory.")
                            if path not in cache:
                                cache[path] = self._resolve_bind_path(server, path)
                            if any(self._bind_paths_overlap(cache[path], source)
                                   for source in resolved.values()):
                                raise RuntimeError(
                                    f"Source bind mount has a potential active writer "
                                    f"(container {cid[:12]}); stop shared writers before copying."
                                )
                        if mount["Type"] != "volume":
                            continue
                        name = mount.get("Name")
                        if not isinstance(name, str) or not name:
                            raise RuntimeError("Invalid source volume identity.")
                        if name in names and not stopped and mount.get("RW") is not False:
                            raise RuntimeError(
                                f"Source volume {name} has a potential active writer "
                                f"(container {cid[:12]}); stop shared writers before copying."
                            )
                if observed != set(batch):
                    raise RuntimeError("Incomplete source container inspection.")
            return resolved

        def _stopped_source_snapshot(self, server, source_id, image_id):
            """Observe a stopped source by immutable ID and capture lifecycle markers."""
            source_id = _require_source_container_id(source_id)
            output = execute_docker_command_via_ssh(
                server, shlex.join(["container", "inspect", "--format", "{{json .}}", source_id])
            )
            attrs = json.loads(output)
            if (not isinstance(attrs, dict) or attrs.get("Id") != source_id
                    or attrs.get("Image") != image_id):
                raise RuntimeError("Source container identity could not be verified.")
            state = attrs.get("State")
            if (not isinstance(state, dict) or state.get("Status") not in ("created", "exited")
                    or any(state.get(key) is not False for key in
                           ("Running", "Restarting", "Paused", "Dead"))):
                raise RuntimeError("Stop the source container before copying mounted data.")
            started, finished = state.get("StartedAt"), state.get("FinishedAt")
            restarts = attrs.get("RestartCount")
            if (not isinstance(started, str) or not started
                    or not isinstance(finished, str) or not finished
                    or type(restarts) is not int or restarts < 0):
                raise RuntimeError("Source lifecycle markers could not be verified.")
            return started, finished, restarts

        def _stop_original_source(self, server, source_id, *, local_client=None, engine_guard=None):
            """Stop only the originally inspected container; verify the result."""
            source_id = _require_source_container_id(source_id)

            def verify_identity(snapshot):
                if not isinstance(snapshot, dict) or snapshot.get("Id") != source_id:
                    raise RuntimeError("Source container identity changed; refusing stop.")

            def verify_stopped(snapshot):
                verify_identity(snapshot)
                state = snapshot.get("State")
                if (not isinstance(state, dict) or state.get("Running") is not False
                        or state.get("Restarting") is not False
                        or state.get("Status") not in ("exited", "created")):
                    raise RuntimeError("Original source container stop not confirmed.")

            if local_client is not None:
                original = local_client.containers.get(source_id)
                verify_identity(original.attrs)
                if original.id != source_id:
                    raise RuntimeError("Source container identity changed; refusing stop.")
                if engine_guard is not None:
                    engine_guard()
                original.stop()
                original.reload()
                if engine_guard is not None:
                    engine_guard()
                verify_stopped(original.attrs)
                return

            inspect_format = '{"Id":{{json .Id}},"State":{{json .State}}}'
            inspect_command = shlex.join([
                "container", "inspect", "--format", inspect_format, source_id
            ])

            def inspect_original():
                return json.loads(execute_docker_command_via_ssh(server, inspect_command))

            verify_identity(inspect_original())
            if engine_guard is not None:
                engine_guard()
            execute_docker_command_via_ssh(server, shlex.join(["container", "stop", source_id]))
            if engine_guard is not None:
                engine_guard()
            verify_stopped(inspect_original())

        def _wait_for_target_ready(self, target, container_id, image_id, check_cancel,
                                   *, timeout=120, interval=2, expected_healthcheck=_HEALTHCHECK_UNSPECIFIED):
            """Gate cutover on the exact new container, not its reusable name."""
            if not isinstance(container_id, str) or not re.fullmatch(r"[a-f0-9]{64}", container_id):
                raise RuntimeError("Target Docker did not return a full container ID.")
            deadline = time.monotonic() + timeout
            previous = None
            inspect_format = (
                '{"id":{{json .Id}},"image":{{json .Image}},'
                '"restart_count":{{json .RestartCount}},"state":{{json .State}},'
                '"healthcheck":{{json .Config.Healthcheck}}}'
            )
            while time.monotonic() < deadline:
                check_cancel()
                output = execute_docker_command_via_ssh(
                    target, shlex.join(["container", "inspect", "--format", inspect_format, container_id])
                )
                check_cancel()
                try:
                    snapshot = json.loads(output)
                except (TypeError, ValueError):
                    raise RuntimeError("Invalid target container state response.") from None
                if (not isinstance(snapshot, dict) or snapshot.get("id") != container_id
                        or snapshot.get("image") != image_id):
                    raise RuntimeError("Target container identity mismatch.")
                if expected_healthcheck is not _HEALTHCHECK_UNSPECIFIED:
                    try:
                        if ("healthcheck" not in snapshot
                                or _normalize_healthcheck(snapshot["healthcheck"]) != expected_healthcheck):
                            raise ValueError("mismatch")
                    except ValueError:
                        raise RuntimeError("Target healthcheck configuration differs from source.") from None
                state = snapshot.get("state")
                if not isinstance(state, dict):
                    raise RuntimeError("Invalid target container state response.")
                if (state.get("Status") != "running" or state.get("Running") is not True
                        or any(state.get(key) is not False for key in
                               ("Restarting", "Paused", "Dead", "OOMKilled"))
                        or type(snapshot.get("restart_count")) is not int
                        or snapshot["restart_count"] != 0):
                    raise RuntimeError("Target container is not stably running; refusing cutover.")
                started = state.get("StartedAt")
                if not isinstance(started, str) or not started:
                    raise RuntimeError("Invalid target container start timestamp.")
                health = state.get("Health")
                if "Health" in state and not isinstance(health, dict):
                    raise RuntimeError("Invalid target container health response.")
                active_expected = (expected_healthcheck is not _HEALTHCHECK_UNSPECIFIED
                                   and expected_healthcheck is not None
                                   and expected_healthcheck["Test"] != ["NONE"])
                if active_expected and health is None:
                    raise RuntimeError("Expected target healthcheck state is missing.")
                if (expected_healthcheck is not _HEALTHCHECK_UNSPECIFIED
                        and not active_expected and health is not None):
                    raise RuntimeError("Unexpected target healthcheck state.")
                if health is not None and health.get("Status") not in ("starting", "healthy", "unhealthy"):
                    raise RuntimeError("Invalid target container health response.")
                if previous is not None and previous[1] != "not_configured" and health is None:
                    raise RuntimeError("Target healthcheck state disappeared.")
                health_status = health.get("Status") if health is not None else "not_configured"
                if health_status == "unhealthy":
                    raise RuntimeError("Target container is unhealthy; refusing cutover.")
                if health_status not in ("starting", "healthy", "not_configured"):
                    raise RuntimeError("Invalid target container health response.")
                if previous is not None and previous[0] != started:
                    raise RuntimeError("Target container restarted; refusing cutover.")
                if time.monotonic() >= deadline:
                    break
                if (health_status in ("healthy", "not_configured")
                        and previous == (started, health_status)):
                    return health_status
                previous = (started, health_status)
                time.sleep(min(interval, max(0, deadline - time.monotonic())))
            raise RuntimeError("Target container readiness timed out; refusing cutover.")

        def _migration_target_conflict(self, target, name):
            """Fail closed if the target name is already occupied."""
            names = execute_docker_command_via_ssh(target, "ps -a --format '{{.Names}}'")
            if not isinstance(names, str):
                raise RuntimeError("Could not list containers on the target Docker engine.")
            if name in {line.strip() for line in names.splitlines()}:
                return (
                    "A container with this name already exists on the target. "
                    "Automatic replacement is disabled because mount data and container state "
                    "cannot be rolled back safely. Use a separate target or plan a manual migration."
                )
            return None

        def _verify_image_identity(self, server_config, expected_id, reference=None):
            expected_id = _require_image_id(expected_id)
            reference = reference or expected_id
            if server_config is None:
                actual_id = get_dockerpilot().client.images.get(reference).id
            else:
                actual_id = execute_docker_command_via_ssh(
                    server_config, shlex.join(["image", "inspect", reference, "--format", "{{.Id}}"])
                ).strip()
            if _require_image_id(actual_id) != expected_id:
                raise RuntimeError("Docker image ID mismatch; refusing migration.")
            return expected_id

        def _new_local_archive(self):
            # Windows inherits the ACL of the user's temporary directory.
            directory = tempfile.mkdtemp(prefix="dockerpilot-archive-")
            path = os.path.join(directory, "archive.tar")
            try:
                if os.name == "posix":
                    os.chmod(directory, 0o700)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | getattr(os, "O_BINARY", 0), 0o600)
                try:
                    if os.name == "posix":
                        os.fchmod(fd, 0o600)
                finally:
                    os.close(fd)
                return path
            except Exception:
                self._cleanup_local_archive(path)
                raise

        def _open_local_archive(self, path):
            """Reject links/reparse points and nonregular inputs on both platforms."""
            def require_regular(info):
                if (not stat.S_ISREG(info.st_mode)
                        or getattr(info, "st_file_attributes", 0)
                        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                    raise RuntimeError("Archive is not a regular file.")

            before = os.lstat(path)
            require_regular(before)
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
            try:
                opened = os.fstat(fd)
                require_regular(opened)
                after = os.lstat(path)
                require_regular(after)
                if not os.path.samestat(before, opened) or not os.path.samestat(after, opened):
                    raise RuntimeError("Archive changed during open.")
                return fd
            except Exception:
                os.close(fd)
                raise

        def _cleanup_local_archive(self, path):
            if not path:
                return
            for remove, item in ((os.unlink, path), (os.rmdir, os.path.dirname(path))):
                try:
                    remove(item)
                except FileNotFoundError:
                    pass
                except Exception as exc:
                    app.logger.warning("Could not clean local archive: %s", _safe_error_message(exc))

        def _seal_local_archive(self, path):
            fd = self._open_local_archive(path)
            try:
                if os.name == "posix":
                    os.fchmod(fd, 0o600)
            finally:
                os.close(fd)

        def _new_remote_archive(self, server, purpose):
            directory = f"/tmp/dockerpilot-{purpose}-{uuid.uuid4().hex}"
            path = directory + "/archive.tar"
            # mkdir must succeed exclusively: never clean up a pre-existing directory.
            execute_command_via_ssh(server, f"mkdir -m 700 -- {shlex.quote(directory)}")
            try:
                execute_command_via_ssh(server, f"install -m 600 -- /dev/null {shlex.quote(path)}")
                return path
            except Exception:
                self._cleanup_remote_archive(server, path)
                raise

        def _seal_remote_archive(self, server, path):
            quoted = shlex.quote(path)
            execute_shell_script_via_ssh(
                server, f"test ! -L {quoted} && test -f {quoted} && chmod 600 -- {quoted}"
            )

        def _cleanup_remote_archive(self, server, path):
            for command in (
                f"rm -f -- {shlex.quote(path)}",
                f"rmdir -- {shlex.quote(posixpath.dirname(path))}",
            ):
                try:
                    execute_command_via_ssh(server, command)
                except Exception as exc:
                    app.logger.warning("Could not clean remote archive: %s", _safe_error_message(exc))

        def _export_remote_image(self, server_config, image_tag, local_path,
                                 progress_callback, check_cancel, *, engine_guard=None):
            """Remove the operation-owned remote archive even on failure."""
            check_cancel()
            remote_path = self._new_remote_archive(server_config, "export")
            try:
                if engine_guard is not None:
                    engine_guard()
                execute_docker_command_via_ssh(
                    server_config, f"save -o {remote_path} {shlex.quote(image_tag)}"
                )
                check_cancel()
                self._seal_remote_archive(server_config, remote_path)
                expected_sha256 = self._archive_sha256(server_config, remote_path, check_cancel)
                self._download_file_from_server(
                    server_config, remote_path, local_path, progress_callback
                )
                if os.path.getsize(local_path) == 0:
                    raise RuntimeError("Source image archive is empty.")
                if self._archive_sha256(None, local_path, check_cancel) != expected_sha256:
                    raise RuntimeError("Image archive SHA-256 mismatch after download.")
                return expected_sha256
            finally:
                self._cleanup_remote_archive(server_config, remote_path)

        def _load_remote_image(self, server_config, local_path, progress_callback,
                               check_cancel, update_progress, *, expected_sha256, engine_guard=None):
            """Upload and load an operation-owned archive, releasing all resources."""
            file_size = os.path.getsize(local_path)
            if file_size == 0:
                raise RuntimeError("Source image archive is empty.")
            if not isinstance(expected_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
                raise RuntimeError("Invalid expected image archive SHA-256.")
            check_cancel()
            if self._archive_sha256(None, local_path, check_cancel) != expected_sha256:
                raise RuntimeError("Image archive SHA-256 mismatch before upload.")
            _check_target_disk_space(
                server_config, file_size, execute_command_via_ssh, app.logger
            )
            def close(connection):
                try:
                    connection.close()
                except Exception as exc:
                    app.logger.warning("Could not close transfer connection: %s", _safe_error_message(exc))

            check_cancel()
            remote_path = self._new_remote_archive(server_config, "import")
            try:
                check_cancel()
                ssh = self._open_ssh_client_for_transfer(server_config)
                try:
                    sftp = ssh.open_sftp()
                    try:
                        check_cancel()
                        sftp.put(local_path, remote_path, callback=progress_callback)
                        remote_size = sftp.stat(remote_path).st_size
                        if remote_size != file_size:
                            raise RuntimeError(
                                f"File size mismatch. Local: {file_size} bytes, Remote: {remote_size} bytes"
                            )
                    finally:
                        close(sftp)
                finally:
                    close(ssh)
                self._seal_remote_archive(server_config, remote_path)
                update_progress('loading', 70, 'Loading image on target server...')
                if self._archive_sha256(server_config, remote_path, check_cancel) != expected_sha256:
                    raise RuntimeError("Image archive SHA-256 mismatch before load.")
                check_cancel()
                if engine_guard is not None:
                    engine_guard()
                return execute_docker_command_via_ssh(
                    server_config, f"load -i {remote_path}", return_stderr=True
                )
            finally:
                self._cleanup_remote_archive(server_config, remote_path)

        def _download_file_from_server(self, server_config, remote_path: str, local_path: str, progress_callback=None):
            """Download file from remote server via SFTP."""
            ssh = self._open_ssh_client_for_transfer(server_config)
            try:
                sftp = ssh.open_sftp()
                try:
                    sftp.get(remote_path, local_path, callback=progress_callback)
                finally:
                    sftp.close()
            finally:
                ssh.close()
    
        def _upload_file_to_server(self, server_config, local_path: str, remote_path: str, progress_callback=None):
            """Upload file to remote server via SFTP."""
            ssh = self._open_ssh_client_for_transfer(server_config)
            try:
                sftp = ssh.open_sftp()
                try:
                    sftp.put(local_path, remote_path, callback=progress_callback)
                finally:
                    sftp.close()
            finally:
                ssh.close()
    
        def _check_migration_mount_targets(self, target_server, mounts):
            """Refuse existing legacy mount destinations, even when currently empty."""
            import posixpath

            volumes = set()
            binds = set()
            for mount in mounts:
                if mount["type"].strip() == "volume":
                    # Operation-specific copy names must also be absent.
                    name = (mount.get("copy_target_volume") or mount.get("name") or mount.get("source") or "").strip()
                    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+", name):
                        raise ValueError("Invalid target volume name.")
                    volumes.add(name)
                else:
                    path = (mount.get("source") or "").strip()
                    if (not path.startswith("/") or path.startswith("//")
                            or posixpath.normpath(path) != path or path == "/"):
                        raise ValueError("Target bind path must be absolute and normalized.")
                    if any(path == other or path.startswith(other + "/")
                           or other.startswith(path + "/") for other in binds):
                        raise ValueError("Overlapping target bind paths require manual migration.")
                    binds.add(path)

            if volumes:
                output = execute_docker_command_via_ssh(
                    target_server, "volume ls --format '{{.Name}}'"
                )
                if not isinstance(output, str):
                    raise RuntimeError("Could not verify target volume inventory.")
                names = {line.strip() for line in output.splitlines() if line.strip()}
                if any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+", name) for name in names):
                    raise RuntimeError("Invalid target volume inventory.")
                collisions = volumes & names
                if collisions:
                    raise RuntimeError(
                        "Target volume already exists; refusing to overwrite: "
                        + ", ".join(sorted(collisions))
                    )

            for path in sorted(binds):
                # Walk from root so inaccessible or symlinked ancestors cannot
                # turn an existing path into an apparently absent destination.
                script = (
                    f"remaining={shlex.quote(path.lstrip('/'))}; parent=/; "
                    'while [ -n "$remaining" ]; do '
                    '[ -d "$parent" ] && [ -x "$parent" ] || exit 1; '
                    'part=${remaining%%/*}; '
                    'case "$remaining" in */*) remaining=${remaining#*/};; *) remaining=;; esac; '
                    'candidate="${parent%/}/$part"; '
                    'if [ -L "$candidate" ]; then exit 1; fi; '
                    'if [ ! -e "$candidate" ]; then printf "%s\n" ABSENT; exit 0; fi; '
                    'parent="$candidate"; '
                    'done; printf "%s\n" EXISTS'
                )
                output = execute_shell_script_via_ssh(target_server, script)
                if not isinstance(output, str) or output.strip() != "ABSENT":
                    raise RuntimeError("Target bind path exists or cannot be verified; refusing to overwrite: " + path)

        def _require_source_volume(self, server, name):
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+", name):
                raise ValueError("Invalid source volume name.")
            actual = execute_docker_command_via_ssh(
                server, shlex.join(["volume", "inspect", "--format", "{{.Name}}", name])
            )
            if not isinstance(actual, str) or actual.strip() != name:
                raise RuntimeError("Source volume missing or could not be verified: " + name)

        def _archive_sha256(self, server, path, check_cancel):
            check_cancel()
            if server is None or server.get("id") == "local":
                digest = hashlib.sha256()
                fd = self._open_local_archive(path)
                with os.fdopen(fd, "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise RuntimeError("Archive is not a regular file.")
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        check_cancel()
                        digest.update(chunk)
                return digest.hexdigest()
            output = execute_command_via_ssh(
                server, shlex.join(["sha256sum", "--", path])
            )
            check_cancel()
            if not isinstance(output, str):
                raise RuntimeError("Invalid remote archive SHA-256 response.")
            match = re.fullmatch(r"([0-9a-f]{64}) [ *]" + re.escape(path), output.rstrip("\n"))
            if not match:
                raise RuntimeError("Invalid remote archive SHA-256 response.")
            return match.group(1)

        def _mount_archive_manifest(self, path, check_cancel, *, restore_scope=None):
            """Compare filesystem semantics, not TAR ordering or header encoding."""
            def member_path(name):
                if not name or name.startswith("/") or ".." in name.split("/"):
                    raise RuntimeError("Unsafe mount archive member path.")
                return posixpath.normpath(name)

            entries = {}
            links = {}
            fd = self._open_local_archive(path)
            with os.fdopen(fd, "rb") as stream, tarfile.open(fileobj=stream, mode="r|") as archive:
                for member in archive:
                    check_cancel()
                    name = member_path(member.name)
                    if name in entries or name in links:
                        raise RuntimeError("Duplicate mount archive member.")
                    metadata = (member.mode & 0o7777, member.uid, member.gid)
                    if restore_scope is not None:
                        # Conservative subset shared by source and target TAR.
                        if (member.pax_headers or member.issparse()
                                or member.type not in (
                                    tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE,
                                    tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE
                                )):
                            raise RuntimeError("Unsupported mount archive entry for safe restore.")
                        if member.size < 0 or (not member.isreg() and member.size != 0):
                            raise RuntimeError("Invalid mount archive entry size.")
                        if member.isreg() and member.mode & 0o6000:
                            raise RuntimeError("Set-ID files require manual mount restore.")
                        if member.issym():
                            target = member.linkname
                            if not target or target.startswith("/") or ".." in target.split("/"):
                                raise RuntimeError("Unsafe mount archive symlink target.")
                    if member.isreg():
                        digest = hashlib.sha256()
                        payload = archive.extractfile(member)
                        if payload is None:
                            raise RuntimeError("Missing mount archive file data.")
                        with payload:
                            for chunk in iter(lambda: payload.read(1024 * 1024), b""):
                                check_cancel()
                                digest.update(chunk)
                        entries[name] = ("file", metadata, member.size, digest.hexdigest())
                    elif member.isdir():
                        entries[name] = ("dir", metadata)
                    elif member.issym():
                        entries[name] = ("symlink", metadata, member.linkname)
                    elif member.islnk():
                        target = member_path(member.linkname)
                        if restore_scope is not None and target not in entries and target not in links:
                            raise RuntimeError("Mount archive hardlink must refer to an earlier entry.")
                        links[name] = target
                    elif member.isfifo():
                        entries[name] = ("fifo", metadata)
                    elif member.ischr() or member.isblk():
                        entries[name] = ("char" if member.ischr() else "block", metadata,
                                         member.devmajor, member.devminor)
                    else:
                        raise RuntimeError("Unsupported mount archive member type.")
            if not entries:
                raise RuntimeError("Mount archive contains no filesystem entries.")

            # TAR implementations may choose a different first member for a
            # hardlink group. Normalize by the set of linked filesystem paths.
            roots = {}
            groups = {}
            for name in links:
                check_cancel()
                chain = []
                seen = set()
                target = name
                while target in links and target not in roots:
                    if target in seen:
                        raise RuntimeError("Cyclic mount archive hardlink.")
                    seen.add(target)
                    chain.append(target)
                    target = links[target]
                target = roots.get(target, target)
                # POSIX hardlinks can reference non-directory inodes, including
                # symlinks themselves. Preserve the underlying type and metadata.
                if target not in entries or entries[target][0] not in (
                    "file", "symlink", "fifo", "char", "block"
                ):
                    raise RuntimeError("Invalid mount archive hardlink target.")
                for item in chain:
                    roots[item] = target
                groups.setdefault(target, set()).add(name)
            for root, group in groups.items():
                paths = tuple(sorted(group | {root}))
                record = entries[root] + (paths,)
                for name in paths:
                    entries[name] = record
            if restore_scope is not None:
                self._validate_mount_restore_scope(entries, restore_scope, check_cancel)
            return entries

        def _validate_mount_restore_scope(self, entries, scope, check_cancel):
            if scope != ".":
                # A file bind is restored inside its parent. Never replay
                # siblings, links, special files or parent metadata.
                if (not scope or "/" in scope or scope == ".."
                        or set(entries) != {scope} or entries[scope][0] != "file"):
                    raise RuntimeError("Single-file bind archive exceeds its restore scope.")
                return
            if "." not in entries or entries["."][0] != "dir":
                raise RuntimeError("Directory mount archive must contain a directory root.")
            for name in entries:
                check_cancel()
                parent = posixpath.dirname(name)
                while parent and parent != ".":
                    if parent not in entries or entries[parent][0] != "dir":
                        raise RuntimeError("Mount archive contains an unsafe or missing parent directory.")
                    parent = posixpath.dirname(parent)

        def _mount_restore_command(self, mount_type, target_source, bind_kind, archive_path):
            if mount_type == "volume":
                options = ["type=volume", f"source={target_source}", "target=/to", "volume-nocopy"]
                prefix = "docker volume create " + shlex.quote(target_source) + " >/dev/null && "
            else:
                parent = posixpath.dirname(target_source) or "/"
                if bind_kind == "file" and parent == "/":
                    raise RuntimeError("Root-level file bind restore requires manual deployment.")
                host_path = parent if bind_kind == "file" else target_source
                options = ["type=bind", f"source={host_path}", "target=/to"]
                prefix = "mkdir -p -- " + shlex.quote(parent) + " && "
                if bind_kind != "file":
                    prefix += "mkdir -- " + shlex.quote(target_source) + " && "
            if mount_type == "bind" and bind_kind == "file":
                path = shlex.quote("./" + posixpath.basename(target_source))
                guard = f"test ! -e {path} && test ! -L {path} && "
                script = "cd /to && " + guard + "tar -xpf - -k"
            else:
                guard = (
                    'for item in .[!.]* ..?* *; do '
                    '[ ! -e "$item" ] && [ ! -L "$item" ] || exit 1; done; '
                )
                script = "cd /to || exit 1; " + guard + "tar -xpf - -k"
            buffer = io.StringIO()
            csv.writer(buffer, lineterminator="").writerow(options)
            command = shlex.join([
                "docker", "run", "--rm", "-i", "--network", "none", "--read-only",
                "--cap-drop", "MKNOD", "--security-opt", "no-new-privileges",
                "--mount", buffer.getvalue(), "alpine", "sh", "-c", script,
            ])
            return prefix + command + " < " + shlex.quote(archive_path)

        def _verify_restored_mount(self, target, mount_type, target_source, bind_kind,
                                   source_manifest, check_cancel):
            """Read the actual restored filesystem back via a read-only helper."""
            check_cancel()
            local_path = self._new_local_archive()
            remote_path = None
            try:
                if target is not None:
                    remote_path = self._new_remote_archive(target, "mount-verify")
                path = remote_path or local_path
                if mount_type == "volume":
                    self._require_source_volume(target, target_source)
                    options = ["type=volume", f"source={target_source}", "target=/verify",
                               "readonly", "volume-nocopy"]
                    member = "."
                else:
                    host_path = (posixpath.dirname(target_source) or "/"
                                 if bind_kind == "file" else target_source)
                    options = ["type=bind", f"source={host_path}", "target=/verify", "readonly"]
                    member = "./" + posixpath.basename(target_source) if bind_kind == "file" else "."
                # Docker's --mount argument uses CSV quoting.
                buffer = io.StringIO()
                csv.writer(buffer, lineterminator="").writerow(options)
                command = shlex.join([
                    "docker", "run", "--rm", "--mount", buffer.getvalue(),
                    "alpine", "tar", "-cpf", "-", "-C", "/verify", member,
                ])
                execute_shell_script_via_ssh(target, command + " > " + shlex.quote(path))
                check_cancel()
                if remote_path:
                    self._seal_remote_archive(target, path)
                    expected = self._archive_sha256(target, path, check_cancel)
                    self._download_file_from_server(target, path, local_path)
                    if self._archive_sha256(None, local_path, check_cancel) != expected:
                        raise RuntimeError("Restore verification archive SHA-256 mismatch.")
                else:
                    self._seal_local_archive(local_path)
                actual = self._mount_archive_manifest(local_path, check_cancel)
                if actual != source_manifest:
                    raise RuntimeError("Restored mount contents or metadata differ from source archive.")
            finally:
                self._cleanup_local_archive(local_path)
                if remote_path:
                    self._cleanup_remote_archive(target, remote_path)

        def _migrate_mount_data_between_servers(
            self,
            container_name: str,
            container_config: dict,
            source_server,
            target_server,
            check_cancel,
            update_progress,
            *,
            source_data_guard=None,
            recovery=None,
        ):
            """Migrate mount data (bind mounts + named volumes) from source to target server."""
            import shlex
    
            summary = {
                'migrated': [],
                'skipped': [],
                'total_migrated': 0,
                'total_skipped': 0,
                'total_transferable': 0,
            }
    
            def record_skip(mount: dict, reason: str):
                summary['skipped'].append({
                    'type': (mount.get('type') or '').strip(),
                    'source': (mount.get('source') or '').strip(),
                    'name': (mount.get('name') or '').strip(),
                    'destination': (mount.get('destination') or '').strip(),
                    'reason': reason,
                })
    
            mounts = container_config.get('mounts') or []
            if not mounts:
                # Fallback for older configs without mount metadata.
                mounts = []
                for source, destination in (container_config.get('volumes') or {}).items():
                    mount_type = 'bind' if str(source).startswith('/') else 'volume'
                    mounts.append(
                        {
                            'type': mount_type,
                            'source': source,
                            'destination': destination,
                            'name': source if mount_type == 'volume' else '',
                        }
                    )
    
            if not mounts:
                app.logger.info("No mounts detected for data migration")
                return summary
    
            # Skip dangerous/system bind mounts.

    
            transferable = []
            for mount in mounts:
                mount_type = (mount.get('type') or '').strip()
                source = (mount.get('source') or '').strip()
                name = (mount.get('name') or '').strip()
                destination = (mount.get('destination') or '').strip()
                if not destination:
                    record_skip(mount, 'missing_destination')
                    continue
                if mount_type == 'bind':
                    if not source:
                        record_skip(mount, 'missing_source')
                        continue
                    if source == '/':
                        app.logger.info(f"Skipping root bind mount during data migration: {source} -> {destination}")
                        container_config.setdefault('skipped_bind_mounts', []).append(source)
                        record_skip(mount, 'root_path')
                        continue
                    if any(source.startswith(prefix) for prefix in _BIND_SKIP_PREFIXES):
                        app.logger.info(f"Skipping system bind mount during data migration: {source} -> {destination}")
                        container_config.setdefault('skipped_bind_mounts', []).append(source)
                        record_skip(mount, 'system_path')
                        continue
                    transferable.append(mount)
                elif mount_type == 'volume':
                    if name or source:
                        transferable.append(mount)
                    else:
                        record_skip(mount, 'missing_volume_name')
                else:
                    record_skip(mount, f"unsupported_type:{mount_type or 'unknown'}")
    
            if not transferable:
                app.logger.info("No transferable mounts for data migration")
                summary['total_skipped'] = len(summary['skipped'])
                return summary
    
            # Fail closed if distinct source volumes would be collapsed into a
            # single destination (including a generated Copy to Host volume).
            # This must happen before any archive or target mutation.
            volume_sources_by_target = {}
            for item in transferable:
                if (item.get("type") or "").strip() != "volume":
                    continue
                source_name = ((item.get("name") or "").strip()
                               or (item.get("source") or "").strip())
                target_name = ((item.get("copy_target_volume") or "").strip()
                               or source_name)
                previous = volume_sources_by_target.setdefault(target_name, source_name)
                if previous != source_name:
                    raise ValueError(
                        "Different source volumes must not share a target volume."
                    )

            # Preflight every destination before creating any mount archive.
            check_cancel()
            self._check_migration_mount_targets(target_server, transferable)
            # Verify all source volumes before any archive or destination write.
            source_volumes = {
                ((mount.get("name") or "").strip() or (mount.get("source") or "").strip())
                for mount in transferable if mount["type"].strip() == "volume"
            }
            for name in sorted(source_volumes):
                check_cancel()
                self._require_source_volume(source_server, name)
            # Key by effective destination, not just source volume name.
            # Generated Copy to Host names need deduplication too.
            restored_volumes = set()

            total = len(transferable)
            summary['total_transferable'] = total
            app.logger.info(f"Migrating data for {total} mount(s) of container {container_name}")
    
            for idx, mount in enumerate(transferable, start=1):
                check_cancel()
                mount_type = (mount.get('type') or '').strip()
                mount_source = (mount.get('source') or '').strip()
                mount_name = (mount.get('name') or '').strip()
                destination = (mount.get('destination') or '').strip()
                effective_volume = mount_name or mount_source
    
                # The same named volume may be mounted more than once.
                # Transfer its contents only once, while preserving summary entries.
                target_volume = (mount.get("copy_target_volume") or effective_volume)
                if mount_type == "volume" and target_volume in restored_volumes:
                    summary["migrated"].append({
                        "type": mount_type, "source": mount_source, "name": mount_name,
                        "effective_volume": effective_volume, "destination": destination,
                        "archive_size_bytes": 0,
                    })
                    continue

                stage_msg = f"Migrating data [{idx}/{total}] {mount_type}:{destination}"
                stage_progress = 84 + int((idx - 1) * 5 / max(total, 1))
                update_progress('migrating_data', stage_progress, stage_msg)
    
                def make_transfer_callback(step_name: str, progress_start: int, progress_span: int):
                    """Create throttled transfer callback with progress updates + cancel checks."""
                    last_bucket = {'value': -1}
    
                    def _callback(transferred: int, total_bytes: int):
                        check_cancel()
                        if total_bytes <= 0:
                            return
    
                        percent = min(100.0, (float(transferred) / float(total_bytes)) * 100.0)
                        bucket = int(percent // 5)
                        if bucket <= last_bucket['value']:
                            return
                        last_bucket['value'] = bucket
    
                        progress_value = min(
                            progress_start + int((percent / 100.0) * progress_span),
                            89,
                        )
                        transferred_mb = transferred / (1024 * 1024)
                        total_mb = total_bytes / (1024 * 1024)
                        update_progress(
                            'migrating_data',
                            progress_value,
                            f"[{idx}/{total}] {step_name}: {percent:.1f}% "
                            f"({transferred_mb:.2f} MB / {total_mb:.2f} MB)",
                        )
    
                    return _callback
    
                local_archive_path = self._new_local_archive()
                source_remote_archive = None
                target_remote_archive = None
                archive_size_bytes = 0

                try:
                    if recovery is not None:
                        recovery.check_engines()
                    if source_data_guard is not None:
                        source_data_guard()
                    # 1) Create archive on source side
                    update_progress(
                        'migrating_data',
                        stage_progress,
                        f"[{idx}/{total}] Archiving mount data on source ({mount_type}:{destination})..."
                    )
                    if source_server is None:
                        source_archive_path = local_archive_path
                    else:
                        source_remote_archive = self._new_remote_archive(source_server, "mount-source")
                        source_archive_path = source_remote_archive
                    if mount_type == 'bind':
                        src_q = shlex.quote(mount_source)
                        archive_q = shlex.quote(source_archive_path)
                        create_cmd = (
                            f"src={src_q}; archive={archive_q}; "
                            "if [ -d \"$src\" ]; then "
                            "tar -cpf \"$archive\" -C \"$src\" . && "
                            "echo '__MOUNT_KIND__:dir'; "
                            "elif [ -f \"$src\" ]; then "
                            "tar -cpf \"$archive\" -C \"$(dirname \"$src\")\" \"./$(basename \"$src\")\" && "
                            "echo '__MOUNT_KIND__:file'; "
                            "else "
                            "echo \"Bind source path not found: $src\" >&2; exit 1; "
                            "fi"
                        )
                        create_output = execute_shell_script_via_ssh(source_server, create_cmd)
                        marker = (create_output or '').strip()
                        if marker not in ('__MOUNT_KIND__:file', '__MOUNT_KIND__:dir'):
                            raise RuntimeError('Source bind archive did not report a valid mount kind.')
                        bind_kind = marker.split(':', 1)[1]
                    else:
                        if not effective_volume:
                            raise Exception(f"Missing volume name/source for mount {mount}")
                        self._require_source_volume(source_server, effective_volume)
                        vol_q = shlex.quote(effective_volume)
                        archive_q = shlex.quote(source_archive_path)
                        create_cmd = (
                            f"vol={vol_q}; archive={archive_q}; "
                            "docker volume inspect \"$vol\" >/dev/null && "
                            "docker run --rm "
                            "-v \"$vol\":/from:ro "
                            "alpine sh -c 'cd /from && tar -cpf - .' > \"$archive\""
                        )
                        execute_shell_script_via_ssh(source_server, create_cmd)
    
                    if recovery is not None:
                        recovery.check_engines()
                    if source_data_guard is not None:
                        source_data_guard()
                    if source_remote_archive:
                        self._seal_remote_archive(source_server, source_remote_archive)
                    else:
                        self._seal_local_archive(local_archive_path)
                    expected_sha256 = self._archive_sha256(
                        source_server, source_archive_path, check_cancel
                    )

                    # 2) Ensure archive is local (download from source if needed)
                    if source_server is not None:
                        update_progress(
                            'migrating_data',
                            min(stage_progress + 1, 88),
                            f"[{idx}/{total}] Downloading mount archive from source server..."
                        )
                        download_callback = make_transfer_callback(
                            "Downloading mount archive from source server",
                            stage_progress,
                            2,
                        )
                        self._download_file_from_server(
                            source_server,
                            source_archive_path,
                            local_archive_path,
                            progress_callback=download_callback,
                        )
                    archive_size_bytes = os.path.getsize(local_archive_path)
                    if archive_size_bytes == 0:
                        raise RuntimeError("Source mount archive is empty.")

                    if self._archive_sha256(None, local_archive_path, check_cancel) != expected_sha256:
                        raise RuntimeError("Mount archive SHA-256 mismatch after download.")

                    restore_scope = (
                        posixpath.basename(mount_source)
                        if mount_type == "bind" and bind_kind == "file" else "."
                    )
                    if (mount_type == "bind" and bind_kind == "file"
                            and posixpath.dirname(mount_source) == "/"):
                        raise RuntimeError("Root-level file bind restore requires manual deployment.")
                    source_manifest = self._mount_archive_manifest(
                        local_archive_path, check_cancel, restore_scope=restore_scope,
                    )

                    # 3) Place archive on target (upload if remote)
                    if target_server is None:
                        target_archive_path = local_archive_path
                    else:
                        update_progress(
                            'migrating_data',
                            min(stage_progress + 2, 89),
                            f"[{idx}/{total}] Uploading mount archive to target server..."
                        )
                        target_remote_archive = self._new_remote_archive(target_server, "mount-target")
                        target_archive_path = target_remote_archive
                        upload_callback = make_transfer_callback(
                            "Uploading mount archive to target server",
                            min(stage_progress + 2, 89),
                            2,
                        )
                        self._upload_file_to_server(
                            target_server,
                            local_archive_path,
                            target_archive_path,
                            progress_callback=upload_callback,
                        )
    
                    if target_remote_archive:
                        self._seal_remote_archive(target_server, target_remote_archive)
                    # Recheck just before writing, in case the target changed.
                    check_cancel()
                    self._check_migration_mount_targets(target_server, [mount])

                    if self._archive_sha256(target_server, target_archive_path, check_cancel) != expected_sha256:
                        raise RuntimeError("Mount archive SHA-256 mismatch before restore.")

                    if recovery is not None:
                        recovery.check_engines()
                    if source_data_guard is not None:
                        source_data_guard()
                    # 4) Restore archive on target mount
                    update_progress(
                        'migrating_data',
                        min(stage_progress + 4, 89),
                        f"[{idx}/{total}] Restoring data into target mount..."
                    )
                    recovery_reference = (mount_source if mount_type == "bind"
                                          else (mount.get("copy_target_volume") or effective_volume))
                    if recovery is not None:
                        recovery.record(mount_type, recovery_reference, "attempted")
                    restore_cmd = self._mount_restore_command(
                        mount_type, recovery_reference,
                        bind_kind if mount_type == "bind" else None,
                        target_archive_path,
                    )
                    execute_shell_script_via_ssh(target_server, restore_cmd)

                    if recovery is not None:
                        recovery.record(mount_type, recovery_reference, "restored")
                    update_progress('migrating_data', 89, f"[{idx}/{total}] Verifying restored mount...")
                    self._verify_restored_mount(
                        target_server, mount_type,
                        mount_source if mount_type == "bind" else (mount.get("copy_target_volume") or effective_volume),
                        bind_kind if mount_type == "bind" else None,
                        source_manifest, check_cancel,
                    )
                    if recovery is not None:
                        recovery.record(mount_type, recovery_reference, "verified")

                    if mount_type == "volume":
                        restored_volumes.add(target_volume)

                    app.logger.info(
                        f"Data migration succeeded for mount {idx}/{total}: "
                        f"type={mount_type}, source={mount_source or effective_volume}, destination={destination}"
                    )
                    summary['migrated'].append({
                        'type': mount_type,
                        'source': mount_source,
                        'name': mount_name,
                        'effective_volume': effective_volume,
                        'destination': destination,
                        'archive_size_bytes': archive_size_bytes,
                    })
                finally:
                    self._cleanup_local_archive(local_archive_path)
                    if source_remote_archive:
                        self._cleanup_remote_archive(source_server, source_remote_archive)
                    if target_remote_archive:
                        self._cleanup_remote_archive(target_server, target_remote_archive)
            summary['total_migrated'] = len(summary['migrated'])
            summary['total_skipped'] = len(summary['skipped'])
            return summary
        
        def _get_server_architecture(self, server_config=None):
            """Query the Docker engine, not the orchestrator host CPU."""
            output = execute_docker_command_via_ssh(
                server_config, "version --format '{{.Server.Os}}/{{.Server.Arch}}'"
            )
            if not isinstance(output, str) or not re.fullmatch(r"[a-z0-9]+/[a-z0-9]+", output.strip()):
                raise RuntimeError("Could not verify Docker engine architecture.")
            return output.strip()

        def _get_image_platform(self, server_config, image_tag):
            output = execute_docker_command_via_ssh(
                server_config, shlex.join(["image", "inspect", "--format", "{{json .}}", image_tag])
            )
            attrs = json.loads(output)
            if not isinstance(attrs, dict):
                raise RuntimeError("Could not verify image platform.")
            os_name, arch = attrs.get("Os"), attrs.get("Architecture")
            variant = attrs.get("Variant") or ""
            if (not all(isinstance(v, str) and re.fullmatch(r"[a-z0-9]+", v) for v in (os_name, arch))
                    or not isinstance(variant, str)
                    or (variant and not re.fullmatch(r"[a-z0-9]+", variant))):
                raise RuntimeError("Could not verify image platform.")
            return "/".join([os_name, arch] + ([variant] if variant else []))

        def _check_emulation_support(self, server_config, image_platform):
            # A random QEMU binary or unrelated binfmt handler is not evidence
            # that Docker can run this architecture in a container.
            parts = image_platform.split("/")
            handler = {
                "amd64": "qemu-x86_64", "arm64": "qemu-aarch64",
                "arm": "qemu-arm", "386": "qemu-i386", "ppc64le": "qemu-ppc64le",
                "s390x": "qemu-s390x", "riscv64": "qemu-riscv64",
            }.get(parts[1])
            if parts[0] != "linux" or not handler:
                return False
            root = "/proc/sys/fs/binfmt_misc/"
            status = execute_command_via_ssh(server_config, "cat " + root + "status")
            if not isinstance(status, str) or status.strip() != "enabled":
                return False
            entry = execute_command_via_ssh(server_config, "cat " + root + handler)
            if not isinstance(entry, str):
                raise RuntimeError("Could not verify target emulation.")
            lines = entry.splitlines()
            return bool(lines and lines[0].strip() == "enabled"
                        and any(line.startswith("flags:") and "F" in line.split(":", 1)[1] for line in lines))

        def _validate_architecture_compatibility(self, server_config, image_tag, image_platform=None):
            target = self._get_server_architecture(server_config)
            platform = image_platform or self._get_image_platform(server_config, image_tag)
            if not isinstance(platform, str) or not re.fullmatch(r"[a-z0-9]+/[a-z0-9]+(?:/[a-z0-9]+)?", platform):
                raise RuntimeError("Could not verify image platform.")
            image_os, image_arch, *_ = platform.split("/")
            target_os, target_cpu = target.split("/")
            same_os = image_os == target_os
            # Do not silently assume compatibility between ARM variants.
            # Docker version reports no variant; arm/v6/v7 need manual verification.
            variant_unknown = image_arch == target_cpu == "arm"
            compatible = same_os and image_arch == target_cpu and not variant_unknown
            needs_emulation = same_os and image_arch != target_cpu
            emulation = needs_emulation and target_os == "linux" and self._check_emulation_support(server_config, platform)
            return {
                "target_arch": target, "image_platform": platform,
                "platform_flag": platform, "compatible": compatible,
                "needs_emulation": needs_emulation, "emulation_supported": bool(emulation),
                "migration_possible": compatible or bool(emulation),
            }

        def _check_port_availability(self, server_config, port_mapping):
            """Conservative conflict check; transport and parsing errors are fatal."""
            if not port_mapping:
                return []
            requested = set()
            for port in port_mapping.values():
                if not re.fullmatch(r"[0-9]{1,5}", str(port)) or not 0 <= int(port) <= 65535:
                    raise ValueError("Invalid target host port.")
                if int(port) != 0:  # Docker chooses an ephemeral published port.
                    requested.add(int(port))
            if not requested:
                return []
            used = set()
            output = execute_docker_command_via_ssh(server_config, "ps --format '{{json .Ports}}'")
            if not isinstance(output, str):
                raise RuntimeError("Could not verify Docker port inventory.")
            for line in output.splitlines():
                ports = json.loads(line)
                if not isinstance(ports, str):
                    raise RuntimeError("Invalid Docker port inventory.")
                for binding in ports.split(","):
                    if "->" not in binding:
                        continue
                    match = re.search(r":([0-9]+)(?:-([0-9]+))?->", binding)
                    if not match:
                        raise RuntimeError("Invalid Docker published port binding.")
                    start, end = int(match[1]), int(match[2] or match[1])
                    if not 1 <= start <= end <= 65535:
                        raise RuntimeError("Invalid Docker published port range.")
                    used.update(port for port in requested if start <= port <= end)
            if server_config is None or server_config.get("id") == "local":
                import socket
                import errno
                families = [(socket.AF_INET, "0.0.0.0")]
                if socket.has_ipv6:
                    families.append((socket.AF_INET6, "::"))
                for port in requested - used:
                    for family, address in families:
                        try:
                            with socket.socket(family, socket.SOCK_STREAM) as sock:
                                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                                if family == socket.AF_INET6:
                                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                                sock.bind((address, port))
                        except OSError as exc:
                            if family == socket.AF_INET6 and exc.errno in (errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT, errno.EADDRNOTAVAIL):
                                continue
                            if exc.errno not in (errno.EADDRINUSE, errno.EACCES) and getattr(exc, "winerror", None) not in (10013, 10048):
                                raise
                            used.add(port)
                            break
            else:
                output = execute_command_via_ssh(server_config, "ss -H -lntu")
                if not isinstance(output, str):
                    raise RuntimeError("Could not verify target socket inventory.")
                for line in output.splitlines():
                    fields = line.split()
                    if len(fields) < 6 or fields[0] not in ("tcp", "udp"):
                        raise RuntimeError("Invalid target socket inventory.")
                    port = fields[4].rsplit(":", 1)[-1]
                    if not port.isdecimal():
                        raise RuntimeError("Invalid target socket port.")
                    used.add(int(port))
            return [str(port) for port in sorted(requested & used)]

        def _build_docker_run_command(self, config, container_name, image_tag, target_arch=None, source_arch=None, *, create_only=False):
            """Build docker run command from configuration"""
            import shlex
    
            cmd_parts = (['create'] if create_only else ['run', '-d']) + ['--name', container_name]
            
            # Helper to normalize memory limits for docker CLI (expects m/g, not Mi/Gi)
            def _normalize_memory_limit(mem_value):
                if not mem_value:
                    return mem_value
                val = str(mem_value).strip()
                lower = val.lower()
                replacements = {
                    'mib': 'm',
                    'gib': 'g',
                    'mi': 'm',
                    'gi': 'g'
                }
                for suffix, repl in replacements.items():
                    if lower.endswith(suffix):
                        # keep the numeric part, replace suffix
                        return val[: -len(suffix)] + repl
                return val
            
            # Add --pull=never to prevent Docker from trying to pull image from registry
            # We've already loaded the image, so we don't want Docker to try pulling it
            cmd_parts.extend(['--pull', 'never'])
            
            # ALWAYS add platform flag if target_arch is set
            # This is critical for cross-architecture migration (e.g., amd64 image on arm64 server)
            # The target_arch parameter should be the IMAGE's platform, not the target server's architecture
            if target_arch:
                app.logger.info(
                    f"OK Adding --platform flag to docker run: {target_arch} "
                    f"(source server: {source_arch or 'unknown'})"
                )
                cmd_parts.extend(['--platform', target_arch])
            elif not create_only:
                app.logger.error(
                    "ERROR CRITICAL ERROR: No --platform flag will be added! "
                    "target_arch is None. This WILL cause 'exec format error' if image architecture differs from target server. "
                    f"image_tag={image_tag}, container_name={container_name}"
                )
            
            cmd_parts.extend(_healthcheck_args(config.get('healthcheck')))

            # Add restart policy
            if not create_only and config.get('restart_policy') and config['restart_policy'] != 'no':
                cmd_parts.extend(['--restart', config['restart_policy']])
            
            # Add port mappings
            for container_port, host_port in config.get('port_mapping', {}).items():
                cmd_parts.extend(['-p', f"{host_port}:{container_port}"])
            
            if create_only:
                if config.get("copy_read_only_rootfs"):
                    cmd_parts.append("--read-only")
                for destination, options in config.get("copy_tmpfs", {}).items():
                    mount_arg = f"{destination}:{options}" if options else destination
                    cmd_parts.extend(["--tmpfs", mount_arg])
                for capability in config.get("copy_cap_drop", []):
                    cmd_parts.extend(["--cap-drop", capability])
                for group in config.get("copy_group_add", []):
                    cmd_parts.extend(["--group-add", group])
                if config.get("copy_user"):
                    cmd_parts.extend(["--user", config["copy_user"]])
                if config.get("copy_workdir"):
                    cmd_parts.extend(["--workdir", config["copy_workdir"]])
                for volume, destination, read_only in config.get("copy_volume_mounts", []):
                    options = ["type=volume", f"source={volume}", f"target={destination}", "volume-nocopy"]
                    if read_only:
                        options.append("readonly")
                    mount_arg = io.StringIO()
                    csv.writer(mount_arg).writerow(options)
                    cmd_parts.extend(["--mount", mount_arg.getvalue().removesuffix("\r\n")])
                for binding in config["copy_ports"]:
                    cmd_parts.extend(["-p", binding])

            # Add environment variables
            for key, value in config.get('environment', {}).items():
                cmd_parts.extend(['-e', f"{key}={value}"])
            
            # Add volumes
            for source, destination in config.get('volumes', {}).items():
                # Validate source/destination; skip invalid to avoid "invalid mode" errors
                if not source or not destination:
                    app.logger.warning(f"Skipping volume with missing path: source='{source}', dest='{destination}'")
                    continue
                # Basic safety: disallow mistaken mode-only entries (e.g., '/rootfs' treated as mode)
                if source.startswith(':') or destination.startswith(':'):
                    app.logger.warning(f"Skipping volume with leading colon (likely malformed): {source}:{destination}")
                    continue
                
                # Handle accidental mode embedded in destination (e.g., "/rootfs:ro" or "/:/rootfs")
                dest_part = destination
                mode_part = None
                if ':' in destination:
                    split_dest = destination.split(':', 1)
                    dest_part = split_dest[0]
                    mode_part = split_dest[1].strip() or None
                
                # Destination cannot be '/' (Docker rejects binding to root)
                if dest_part == '/':
                    app.logger.warning(f"Skipping volume because destination cannot be '/': {source}:{destination}")
                    continue
                
                # If mode_part looks invalid (e.g., '/rootfs'), drop it
                valid_modes = {'ro', 'rw', 'z', 'Z', 'shared', 'rshared', 'slave', 'rslave', 'private', 'rprivate', 'delegated', 'cached'}
                if mode_part and mode_part not in valid_modes:
                    app.logger.warning(f"Dropping invalid volume mode '{mode_part}' for {source}:{destination}; using destination '{dest_part}' only")
                    mode_part = None
                
                if mode_part:
                    cmd_parts.extend(['-v', f"{source}:{dest_part}:{mode_part}"])
                else:
                    cmd_parts.extend(['-v', f"{source}:{dest_part}"])
            
            # Add network. If source had --network host but we have port_mapping, use bridge on target
            # so that -p is applied (Docker ignores -p when using host network).
            network = config.get('network') or 'bridge'
            if config.get('port_mapping') and network == 'host':
                app.logger.info("Using bridge network on target so port mappings apply (source had host network)")
                network = 'bridge'
            if network and network != 'bridge':
                cmd_parts.extend(['--network', network])
            
            # Preserve privileged mode exactly as observed on the source container.
            # Migration must never increase host authority based on image/container names.
            if config.get('privileged', False):
                cmd_parts.append('--privileged')
            
            # Add resource limits
            if config.get('cpu_limit'):
                try:
                    cpu_value = float(str(config['cpu_limit']).strip())
                    if cpu_value > 0:
                        cmd_parts.extend(['--cpus', str(cpu_value)])
                    else:
                        app.logger.warning(
                            f"Skipping invalid/non-positive cpu_limit during docker run build: {config['cpu_limit']}"
                        )
                except (TypeError, ValueError):
                    app.logger.warning(
                        f"Skipping non-numeric cpu_limit during docker run build: {config['cpu_limit']}"
                    )
            if config.get('memory_limit'):
                normalized_mem = _normalize_memory_limit(config['memory_limit'])
                if normalized_mem != config['memory_limit']:
                    app.logger.info(f"Normalized memory limit for docker run: {config['memory_limit']} -> {normalized_mem}")
                cmd_parts.extend(['--memory', normalized_mem])
            
            # Add entrypoint if present. Docker allows only ONE executable for --entrypoint;
            # if the image has Entrypoint=["tini", "--", "/docker-entrypoint.sh"], we must pass
            # only "tini" to --entrypoint and put the rest ("--", "/docker-entrypoint.sh") in the
            # command after the image, otherwise " -- " is parsed as end-of-options and breaks the run.
            entrypoint_args_to_append = []  # rest of entrypoint list to pass as command prefix
            if config.get('entrypoint'):
                entrypoint = config['entrypoint']
                if isinstance(entrypoint, list):
                    if len(entrypoint) > 1:
                        entrypoint_str = entrypoint[0]
                        entrypoint_args_to_append = entrypoint[1:]
                    else:
                        entrypoint_str = entrypoint[0] if entrypoint else None
                else:
                    entrypoint_str = entrypoint
                if entrypoint_str:
                    cmd_parts.extend(['--entrypoint', entrypoint_str])
            
            # Add image (must come right after options; nothing between --entrypoint and IMAGE)
            cmd_parts.append(image_tag)
            
            # Add command: first any extra entrypoint args (e.g. "--", "/docker-entrypoint.sh"), then Cmd
            for arg in entrypoint_args_to_append:
                cmd_parts.append(str(arg))
            if config.get('command'):
                command = config['command']
                if isinstance(command, list):
                    for cmd_part in command:
                        cmd_parts.append(str(cmd_part))
                else:
                    cmd_parts.append(str(command))
            
            # Join all parts with spaces
            # Note: This creates a shell command string, so proper quoting is important
            return ' '.join(shlex.quote(str(part)) for part in cmd_parts)
    

    ContainerMigrate.migration_runner = MigrationRunner(
        lambda payload, **kwargs: ContainerMigrate().execute_migration(
            payload,
            **kwargs,
        )
    )
    return ContainerMigrate
