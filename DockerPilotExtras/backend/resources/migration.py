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
import tempfile
import time
import uuid

from backend.security import redact_sensitive_text as _redact_sensitive_text
from backend.security import safe_error_message as _safe_error_message
from backend.services.migration_runner import MigrationRunner, MigrationSpec


_MAX_SAFE_ERROR_LENGTH = 500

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

        def _create_stopped_copy(self, source, target, config, include_data, image_id, target_engine, check_cancel, update_progress, operation_context):
            if self._copy_engine_id(target) != target_engine:
                raise ValueError("The destination Docker engine changed.")
            self._check_copy_target(target, source.name)
            self._verify_image_identity(target, image_id)
            check_cancel()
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
                source.reload()
                if source.status not in {"created", "exited"}:
                    raise ValueError("Source must remain stopped while copying volume data.")
                summary = self._migrate_mount_data_between_servers(
                    source.name, {**config, "mounts": mounts}, None, target, check_cancel, update_progress
                )
                if summary["total_migrated"] != len(mounts):
                    raise ValueError("One or more named volumes could not be copied.")
            update_progress("creating", 95, "Creating stopped container on target...")
            cmd = self._build_docker_run_command(config, source.name, image_id, create_only=True)
            created_id = execute_docker_command_via_ssh(target, cmd).strip()
            if not re.fullmatch(r"[a-f0-9]{64}", created_id):
                raise ValueError("Target Docker did not return a container ID.")
            return {"success": True, "created_container_id": created_id, "target_engine_id": target_engine}

        def execute_migration(self, data, *, operation_context=None):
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
                        
                        self._load_remote_image(
                            target_server, image_export_path, upload_progress,
                            check_cancel, update_progress, expected_sha256=expected_image_sha256,
                        )

                    destination = None if target_server_id == 'local' else target_server
                    self._verify_image_identity(destination, image_id)
                    if not copy_only:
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
                    )

                # Step 4: Recheck before any irreversible target-side changes.
                update_progress('preparing', 80, 'Preparing target server...')
                check_cancel()
                conflict = self._migration_target_conflict(target_server, container_name)
                if conflict:
                    update_progress('failed', 0, conflict)
                    return {'error': conflict}, 409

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
                
                # Step 5: Pre-flight checks before creating container
                update_progress('validating', 89, 'Validating target server compatibility...')
                check_cancel()
                
                try:
                    # Check CPU architecture compatibility
                    source_arch = self._get_server_architecture(source_server if source_server_id != 'local' else None)
                    target_arch = self._get_server_architecture(target_server)
                    
                    app.logger.info(f"Source server architecture: {source_arch}, Target server architecture: {target_arch}")
                    
                    # Check if architectures differ
                    if source_arch != target_arch:
                        app.logger.warning(f"Architecture mismatch: source={source_arch}, target={target_arch}")
                        # Will add --platform flag to docker run command
                    
                    # Check port availability on target server
                    port_conflicts = self._check_port_availability(target_server, container_config.get('port_mapping', {}))
                    if port_conflicts:
                        conflict_ports = ', '.join(port_conflicts)
                        error_msg = f"Port(s) already in use on target server: {conflict_ports}. Please stop the containers using these ports or choose different ports."
                        update_progress('failed', 0, error_msg)
                        return {'error': error_msg}, 400
                    
                except Exception as e:
                    app.logger.warning(
                        "Pre-flight checks failed (continuing anyway): %s",
                        _safe_error_message(e),
                    )
                    # Don't fail migration on pre-flight check errors, but log them
                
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
                    
                    # Validate architecture compatibility and get platform flag
                    # This function detects both target server and image platform, and determines
                    # if --platform flag is needed for cross-architecture execution
                    arch_validation = self._validate_architecture_compatibility(
                        target_server,
                        target_image_tag
                    )
                    
                    # Get source server architecture for logging
                    source_arch = self._get_server_architecture(source_server if source_server_id != 'local' else None)
                    
                    # Use platform flag from validation (this is the image's platform)
                    # This ensures Docker uses the correct architecture or attempts emulation
                    # ALWAYS prefer image platform over target server architecture
                    image_platform = arch_validation.get('image_platform')
                    platform_flag = arch_validation.get('platform_flag')
                    target_server_arch = arch_validation.get('target_arch')
                    
                    app.logger.info(
                        f"Architecture validation results: "
                        f"target_server={target_server_arch}, "
                        f"image_platform={image_platform}, "
                        f"platform_flag={platform_flag}, "
                        f"compatible={arch_validation.get('compatible')}, "
                        f"needs_emulation={arch_validation.get('needs_emulation')}"
                    )
                    
                    # Use image platform if available, otherwise use target arch
                    # This is critical: we MUST use image's platform, not target server's
                    target_arch_for_run = image_platform if image_platform else (platform_flag if platform_flag else target_server_arch)
                    
                    # If we still don't have a platform, try to detect it directly
                    if not target_arch_for_run:
                        app.logger.warning("Could not determine platform from validation, attempting direct detection...")
                        detected_platform = self._get_image_platform(target_server, target_image_tag)
                        if detected_platform:
                            target_arch_for_run = detected_platform
                            app.logger.info(f"Directly detected image platform: {detected_platform}")
                        else:
                            # Last resort: try to get platform from docker inspect on remote server
                            app.logger.warning("Direct detection failed, trying docker inspect on remote server...")
                            try:
                                if target_server_id != 'local':
                                    # Try to get ImageManifestDescriptor.platform from docker inspect JSON
                                    inspect_output = execute_docker_command_via_ssh(
                                        target_server,
                                        f"inspect {target_image_tag}",
                                        check_exit_status=False
                                    )
                                    if inspect_output:
                                        inspect_data = json.loads(inspect_output)
                                        if isinstance(inspect_data, list) and len(inspect_data) > 0:
                                            manifest_descriptor = inspect_data[0].get('ImageManifestDescriptor', {})
                                            if manifest_descriptor:
                                                platform_info = manifest_descriptor.get('platform', {})
                                                if platform_info:
                                                    arch = platform_info.get('architecture', '').lower()
                                                    os_type = platform_info.get('os', 'linux').lower()
                                                    variant = platform_info.get('variant', '').lower()
                                                    
                                                    if variant:
                                                        target_arch_for_run = f'{os_type}/{arch}/{variant}'
                                                    else:
                                                        target_arch_for_run = f'{os_type}/{arch}'
                                                    
                                                    app.logger.info(f"Detected platform from ImageManifestDescriptor on remote: {target_arch_for_run}")
                            except Exception as e:
                                app.logger.warning("Failed to get platform from remote docker inspect: %s", _safe_error_message(e))
                            
                            # Final fallback: use target server architecture (but this is wrong for cross-arch!)
                            if not target_arch_for_run:
                                target_arch_for_run = target_server_arch
                                app.logger.error(
                                    f"WARN  CRITICAL: Could not detect image platform! "
                                    f"Using target server architecture as fallback: {target_arch_for_run}. "
                                    f"This may cause 'exec format error' if image architecture differs!"
                                )
                    
                    # Final check: if image platform is different from target server, we MUST use image platform
                    if image_platform and target_server_arch and image_platform != target_server_arch:
                        if target_arch_for_run != image_platform:
                            app.logger.warning(
                                f"WARN  Platform mismatch detected! "
                                f"Image platform ({image_platform}) differs from target server ({target_server_arch}). "
                                f"Overriding target_arch_for_run to use image platform: {image_platform}"
                            )
                            target_arch_for_run = image_platform
                    
                    app.logger.info(f"Final target_arch_for_run: {target_arch_for_run} (will be used for --platform flag)")
                    
                    # Check if migration is possible
                    migration_possible = arch_validation.get('migration_possible', True)
                    app.logger.info(
                        f"SEARCH Migration possibility check: "
                        f"migration_possible={migration_possible}, "
                        f"compatible={arch_validation.get('compatible')}, "
                        f"needs_emulation={arch_validation.get('needs_emulation')}, "
                        f"emulation_supported={arch_validation.get('emulation_supported')}"
                    )
                    
                    if not migration_possible:
                        error_msg = (
                            f"Cannot migrate container: Image architecture ({arch_validation.get('image_platform')}) "
                            f"does not match target server ({arch_validation.get('target_arch')}), "
                            f"and emulation is not available. {arch_validation.get('emulation_message', '')} "
                            f"To enable emulation on Raspberry Pi, install: "
                            f"sudo apt-get update && sudo apt-get install -y qemu-user-static binfmt-support"
                        )
                        app.logger.error(f"ERROR BLOCKING MIGRATION: {error_msg}")
                        update_progress('failed', 0, error_msg)
                        
                        # Explicit error payload for frontend to display a hard-blocking message
                        return {
                            'success': False,
                            'error': error_msg,
                            'code': 'EMULATION_UNAVAILABLE',
                            'details': {
                                'image_platform': arch_validation.get('image_platform'),
                                'target_arch': arch_validation.get('target_arch'),
                                'needs_emulation': arch_validation.get('needs_emulation'),
                                'emulation_supported': arch_validation.get('emulation_supported'),
                                'emulation_message': arch_validation.get('emulation_message')
                            }
                        }, 400
                    
                    # Extra hard guard: if image != target arch and emulation not supported, abort (defensive)
                    if arch_validation.get('needs_emulation') and not arch_validation.get('emulation_supported'):
                        error_msg = (
                            f"Architecture mismatch (image={arch_validation.get('image_platform')}, "
                            f"target={arch_validation.get('target_arch')}) and emulation not supported. "
                            f"Migration aborted to avoid exec format error."
                        )
                        app.logger.error(f"ERROR HARD BLOCK: {error_msg}")
                        update_progress('failed', 0, error_msg)
                        return {
                            'success': False,
                            'error': error_msg,
                            'code': 'EMULATION_UNAVAILABLE',
                            'details': {
                                'image_platform': arch_validation.get('image_platform'),
                                'target_arch': arch_validation.get('target_arch'),
                                'needs_emulation': arch_validation.get('needs_emulation'),
                                'emulation_supported': arch_validation.get('emulation_supported'),
                                'emulation_message': arch_validation.get('emulation_message')
                            }
                        }, 400
                    
                    if arch_validation.get('needs_emulation'):
                        if arch_validation.get('emulation_supported'):
                            app.logger.warning(
                                f"WARN  Cross-architecture execution detected. "
                                f"Image ({arch_validation.get('image_platform')}) will run on "
                                f"target server ({arch_validation.get('target_arch')}) with emulation. "
                                f"{arch_validation.get('emulation_message', '')}"
                            )
                        else:
                            # This should not happen if migration_possible check above works, but just in case
                            error_msg = (
                                f"Cannot migrate: Emulation required but not available. "
                                f"{arch_validation.get('emulation_message', '')}"
                            )
                            app.logger.error(f"ERROR {error_msg}")
                            update_progress('failed', 0, error_msg)
                            return {'error': error_msg}, 400
                    
                    # Log container config before building docker run command
                    app.logger.info(f"Container config for docker run: image={target_image_tag}, ports={container_config.get('port_mapping', {})}, env={len(container_config.get('environment', {}))} vars, volumes={len(container_config.get('volumes', {}))} mounts")
                    
                    # Final safety check: ensure target_arch_for_run is set
                    if not target_arch_for_run:
                        app.logger.error(
                            f"ERROR CRITICAL: target_arch_for_run is None! "
                            f"This will cause 'exec format error'. "
                            f"Attempting emergency platform detection..."
                        )
                        # Emergency fallback: try to get platform from ImageManifestDescriptor
                        try:
                            if target_server_id == 'local':
                                pilot = get_dockerpilot()
                                image = pilot.client.images.get(target_image_tag)
                                manifest = image.attrs.get('ImageManifestDescriptor', {})
                                if manifest:
                                    platform_info = manifest.get('platform', {})
                                    if platform_info:
                                        arch = platform_info.get('architecture', '').lower()
                                        os_type = platform_info.get('os', 'linux').lower()
                                        target_arch_for_run = f'{os_type}/{arch}'
                                        app.logger.info(f"Emergency detection: {target_arch_for_run}")
                            else:
                                # Remote server - use docker inspect
                                inspect_output = execute_docker_command_via_ssh(
                                    target_server,
                                    f"inspect {target_image_tag}",
                                    check_exit_status=False
                                )
                                if inspect_output:
                                    inspect_data = json.loads(inspect_output)
                                    if isinstance(inspect_data, list) and len(inspect_data) > 0:
                                        manifest = inspect_data[0].get('ImageManifestDescriptor', {})
                                        if manifest:
                                            platform_info = manifest.get('platform', {})
                                            if platform_info:
                                                arch = platform_info.get('architecture', '').lower()
                                                os_type = platform_info.get('os', 'linux').lower()
                                                target_arch_for_run = f'{os_type}/{arch}'
                                                app.logger.info(f"Emergency detection (remote): {target_arch_for_run}")
                        except Exception as e:
                            app.logger.error("Emergency platform detection failed: %s", _safe_error_message(e))
                    
                    # Build docker run command from config
                    # Use platform_flag (image platform) for target_arch parameter
                    docker_run_cmd = self._build_docker_run_command(
                        container_config, 
                        container_name, 
                        target_image_tag,
                        target_arch=target_arch_for_run,
                        source_arch=source_arch
                    )
                    
                    # Verify that --platform flag is in the command
                    if target_arch_for_run and f'--platform {target_arch_for_run}' not in docker_run_cmd:
                        app.logger.error(
                            f"ERROR CRITICAL: --platform flag is missing from docker run command! "
                            f"target_arch_for_run={target_arch_for_run}"
                        )
                        # Force add the platform flag
                        # Find where 'run' is and add --platform after it
                        parts = docker_run_cmd.split()
                        if 'run' in parts:
                            run_idx = parts.index('run')
                            parts.insert(run_idx + 1, '--platform')
                            parts.insert(run_idx + 2, target_arch_for_run)
                            docker_run_cmd = ' '.join(parts)
                            app.logger.info("Added missing platform flag to docker run command")
                    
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
                    
                    update_progress('validating', 94, 'Checking target container readiness before cutover...')
                    try:
                        target_health = self._wait_for_target_ready(
                            target_server, created_container_id, image_id, check_cancel
                        )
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
                        self._stop_original_source(
                            source_server, source_container_id,
                            local_client=pilot.client if source_server_id == 'local' else None,
                        )
                    except Exception as e:
                        app.logger.warning("Failed to stop source container: %s", _safe_error_message(e))
                        message = "Target verified, but source stop could not be confirmed; manual inspection required."
                        update_progress('failed', 0, message)
                        return {'error': message, 'code': 'SOURCE_STOP_UNCONFIRMED',
                                'created_container_id': created_container_id,
                                'source_container_id': source_container_id}, 500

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

        def _stop_original_source(self, server, source_id, *, local_client=None):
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
                original.stop()
                original.reload()
                verify_stopped(original.attrs)
                return

            inspect_format = '{"Id":{{json .Id}},"State":{{json .State}}}'
            inspect_command = shlex.join([
                "container", "inspect", "--format", inspect_format, source_id
            ])

            def inspect_original():
                return json.loads(execute_docker_command_via_ssh(server, inspect_command))

            verify_identity(inspect_original())
            execute_docker_command_via_ssh(server, shlex.join(["container", "stop", source_id]))
            verify_stopped(inspect_original())

        def _wait_for_target_ready(self, target, container_id, image_id, check_cancel,
                                   *, timeout=120, interval=2):
            """Gate cutover on the exact new container, not its reusable name."""
            if not isinstance(container_id, str) or not re.fullmatch(r"[a-f0-9]{64}", container_id):
                raise RuntimeError("Target Docker did not return a full container ID.")
            deadline = time.monotonic() + timeout
            previous = None
            inspect_format = (
                '{"id":{{json .Id}},"image":{{json .Image}},'
                '"restart_count":{{json .RestartCount}},"state":{{json .State}}}'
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
                                 progress_callback, check_cancel):
            """Remove the operation-owned remote archive even on failure."""
            check_cancel()
            remote_path = self._new_remote_archive(server_config, "export")
            try:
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
                               check_cancel, update_progress, *, expected_sha256):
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
                    # Copy to Host already uses operation-specific volume names.
                    if mount.get("copy_target_volume"):
                        continue
                    name = (mount.get("name") or mount.get("source") or "").strip()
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

        def _migrate_mount_data_between_servers(
            self,
            container_name: str,
            container_config: dict,
            source_server,
            target_server,
            check_cancel,
            update_progress,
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
            bind_skip_prefixes = (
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
                    if any(source.startswith(prefix) for prefix in bind_skip_prefixes):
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
                if mount_type == "volume" and not mount.get("copy_target_volume") and effective_volume in restored_volumes:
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
                            "tar -cpf \"$archive\" -C \"$(dirname \"$src\")\" \"$(basename \"$src\")\" && "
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

                    # 4) Restore archive on target mount
                    update_progress(
                        'migrating_data',
                        min(stage_progress + 4, 89),
                        f"[{idx}/{total}] Restoring data into target mount..."
                    )
                    if mount_type == 'bind':
                        target_source = mount_source
                        if bind_kind == 'file':
                            restore_host_path = os.path.dirname(target_source) or '/'
                        else:
                            restore_host_path = target_source
                        restore_host_q = shlex.quote(restore_host_path)
                        archive_q = shlex.quote(target_archive_path)
                        # Restore bind mounts through docker to avoid direct host FS permission issues
                        # (docker daemon can create/access host path as needed).
                        restore_cmd = (
                            "docker run --rm -i "
                            f"-v {restore_host_q}:/to "
                            f"alpine sh -c 'cd /to && tar -xpf -' < {archive_q}"
                        )
                        execute_shell_script_via_ssh(target_server, restore_cmd)
                    else:
                        vol_q = shlex.quote(mount.get("copy_target_volume") or effective_volume)
                        archive_q = shlex.quote(target_archive_path)
                        restore_cmd = (
                            f"docker volume create {vol_q} >/dev/null && "
                            "docker run --rm -i "
                            f"-v {vol_q}:/to "
                            f"alpine sh -c 'cd /to && tar -xpf -' < {archive_q}"
                        )
                        execute_shell_script_via_ssh(target_server, restore_cmd)
    
                    if mount_type == "volume" and not mount.get("copy_target_volume"):
                        restored_volumes.add(effective_volume)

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
            """Get CPU architecture of a server (local or remote)"""
            try:
                # Check if this is local server (None or id == 'local')
                is_local = server_config is None or server_config.get('id') == 'local'
                
                if is_local:
                    # Local server
                    import platform
                    machine = platform.machine().lower()
                    if 'arm64' in machine or 'aarch64' in machine:
                        return 'linux/arm64'
                    elif 'amd64' in machine or 'x86_64' in machine:
                        return 'linux/amd64'
                    elif 'arm' in machine:
                        return 'linux/arm/v7'
                    return f'linux/{machine}'
                else:
                    # Remote server - check via SSH
                    arch_output = execute_command_via_ssh(server_config, "uname -m", check_exit_status=False)
                    if arch_output:
                        arch = arch_output.strip().lower()
                        # Normalize architecture names
                        if 'arm64' in arch or 'aarch64' in arch:
                            return 'linux/arm64'
                        elif 'amd64' in arch or 'x86_64' in arch:
                            return 'linux/amd64'
                        elif 'arm' in arch:
                            return 'linux/arm/v7'
                        return f'linux/{arch}'
            except Exception as e:
                app.logger.warning("Could not determine server architecture: %s", _safe_error_message(e))
                return None
        
        def _get_image_platform(self, server_config, image_tag):
            """Get platform/architecture of a Docker image
            
            Tries multiple methods to detect platform:
            1. ImageManifestDescriptor.platform (most reliable for loaded images)
            2. Architecture/Os/Variant from image attributes
            3. Fallback to docker inspect with format
            
            Returns:
                str: Platform in format 'linux/amd64', 'linux/arm64', etc. or None if cannot determine
            """
            try:
                is_local = server_config is None or server_config.get('id') == 'local'
                
                if is_local:
                    # Local server - use Docker SDK
                    try:
                        from docker import get_docker_client
                        client = get_docker_client()
                        image = client.images.get(image_tag)
                        
                        # Method 1: Try ImageManifestDescriptor.platform (most reliable)
                        # This is especially important for images loaded via docker load
                        try:
                            # Get full inspect JSON
                            import json
                            inspect_json = image.attrs
                            
                            # Check ImageManifestDescriptor.platform
                            manifest_descriptor = inspect_json.get('ImageManifestDescriptor', {})
                            if manifest_descriptor:
                                platform_info = manifest_descriptor.get('platform', {})
                                if platform_info:
                                    arch = platform_info.get('architecture', '').lower()
                                    os_type = platform_info.get('os', 'linux').lower()
                                    variant = platform_info.get('variant', '').lower()
                                    
                                    # Build platform string
                                    if variant:
                                        platform = f'{os_type}/{arch}/{variant}'
                                    else:
                                        platform = f'{os_type}/{arch}'
                                    
                                    app.logger.info(f"Detected image platform from ImageManifestDescriptor: {platform}")
                                    return platform
                        except Exception as e:
                            app.logger.debug(f"Could not get platform from ImageManifestDescriptor: {e}")
                        
                        # Method 2: Get architecture from image attributes
                        arch = image.attrs.get('Architecture', '').lower()
                        os_type = image.attrs.get('Os', 'linux').lower()
                        variant = image.attrs.get('Variant', '').lower()
                        
                        if arch:
                            # Normalize to Docker platform format
                            if 'arm64' in arch or 'aarch64' in arch:
                                platform = f'{os_type}/arm64'
                            elif 'amd64' in arch or 'x86_64' in arch:
                                platform = f'{os_type}/amd64'
                            elif 'arm' in arch:
                                if variant and ('v7' in variant or 'v6' in variant):
                                    platform = f'{os_type}/arm/v7'
                                else:
                                    platform = f'{os_type}/arm64'
                            else:
                                platform = f'{os_type}/{arch}'
                            
                            app.logger.info(f"Detected image platform from attributes: {platform}")
                            return platform
                        
                        return None
                    except Exception as e:
                        app.logger.debug(f"Could not get image platform via Docker SDK: {e}")
                        return None
                else:
                    # Remote server - use docker inspect via SSH
                    try:
                        # Method 1: Try to get ImageManifestDescriptor.platform from full JSON
                        try:
                            import json
                            inspect_json_output = execute_docker_command_via_ssh(
                                server_config,
                                f"inspect {image_tag}",
                                check_exit_status=False
                            )
                            if inspect_json_output:
                                inspect_data = json.loads(inspect_json_output)
                                if isinstance(inspect_data, list) and len(inspect_data) > 0:
                                    manifest_descriptor = inspect_data[0].get('ImageManifestDescriptor', {})
                                    if manifest_descriptor:
                                        platform_info = manifest_descriptor.get('platform', {})
                                        if platform_info:
                                            arch = platform_info.get('architecture', '').lower()
                                            os_type = platform_info.get('os', 'linux').lower()
                                            variant = platform_info.get('variant', '').lower()
                                            
                                            if variant:
                                                platform = f'{os_type}/{arch}/{variant}'
                                            else:
                                                platform = f'{os_type}/{arch}'
                                            
                                            app.logger.info(f"Detected image platform from ImageManifestDescriptor (remote): {platform}")
                                            return platform
                        except json.JSONDecodeError:
                            app.logger.debug("Could not parse docker inspect JSON")
                        except Exception as e:
                            app.logger.debug(f"Could not get platform from ImageManifestDescriptor (remote): {e}")
                        
                        # Method 2: Use docker inspect with format
                        inspect_output = execute_docker_command_via_ssh(
                            server_config,
                            f"inspect {image_tag} --format '{{{{.Architecture}}}}|{{{{.Os}}}}|{{{{.Variant}}}}'",
                            check_exit_status=False
                        )
                        if inspect_output:
                            parts = inspect_output.strip().split('|')
                            arch = parts[0].lower() if len(parts) > 0 else ''
                            os_type = (parts[1].lower() if len(parts) > 1 else 'linux')
                            variant = (parts[2].lower() if len(parts) > 2 else '')
                            
                            if arch:
                                # Normalize to Docker platform format
                                if 'arm64' in arch or 'aarch64' in arch:
                                    platform = f'{os_type}/arm64'
                                elif 'amd64' in arch or 'x86_64' in arch:
                                    platform = f'{os_type}/amd64'
                                elif 'arm' in arch:
                                    if 'v7' in variant or 'v6' in variant:
                                        platform = f'{os_type}/arm/v7'
                                    else:
                                        platform = f'{os_type}/arm64'
                                else:
                                    platform = f'{os_type}/{arch}'
                                
                                app.logger.info(f"Detected image platform from inspect format (remote): {platform}")
                                return platform
                        
                        return None
                    except Exception as e:
                        app.logger.debug(f"Could not get image platform via docker inspect: {e}")
                        return None
            except Exception as e:
                app.logger.warning("Could not determine image platform: %s", _safe_error_message(e))
                return None
        
        def _check_emulation_support(self, server_config):
            """Check if target server supports cross-architecture emulation (QEMU/binfmt_misc)
            
            Returns:
                dict: {
                    'supported': bool,
                    'qemu_available': bool,
                    'binfmt_misc_available': bool,
                    'message': str
                }
            """
            try:
                is_local = server_config is None or server_config.get('id') == 'local'
                
                qemu_available = False
                binfmt_misc_available = False
                
                if is_local:
                    # Local server - check directly
                    import os
                    # Check for binfmt_misc
                    binfmt_misc_path = '/proc/sys/fs/binfmt_misc'
                    if os.path.exists(binfmt_misc_path):
                        try:
                            entries = os.listdir(binfmt_misc_path)
                            binfmt_misc_available = len(entries) > 0
                            # Check for qemu entries
                            qemu_available = any('qemu' in entry.lower() for entry in entries)
                        except:
                            pass
                    
                    # Check for qemu-x86_64-static
                    import shutil
                    if shutil.which('qemu-x86_64-static'):
                        qemu_available = True
                else:
                    # Remote server - check via SSH
                    app.logger.info(f"Checking emulation support on remote server {server_config.get('hostname')}...")
                    
                    # Check binfmt_misc
                    try:
                        binfmt_check = execute_command_via_ssh(
                            server_config,
                            "ls -1 /proc/sys/fs/binfmt_misc/",
                            check_exit_status=False
                        )
                        app.logger.debug(f"binfmt_misc check output: {binfmt_check}")
                        if any('qemu' in line.lower() for line in (binfmt_check or '').splitlines()):
                            binfmt_misc_available = True
                            qemu_available = True
                            app.logger.info("OK binfmt_misc with QEMU found on remote server")
                        else:
                            app.logger.info("ERROR binfmt_misc with QEMU NOT found on remote server")
                    except Exception as e:
                        app.logger.warning("Could not check binfmt_misc on remote server: %s", _safe_error_message(e))
                    
                    # Check for qemu-x86_64-static
                    try:
                        qemu_check = execute_command_via_ssh(
                            server_config,
                            "which qemu-x86_64-static",
                            check_exit_status=False
                        )
                        app.logger.debug(f"qemu-x86_64-static check output: {qemu_check}")
                        if (qemu_check or '').strip():
                            qemu_available = True
                            app.logger.info("OK qemu-x86_64-static found on remote server")
                        else:
                            app.logger.info("ERROR qemu-x86_64-static NOT found on remote server")
                    except Exception as e:
                        app.logger.warning("Could not check qemu-x86_64-static on remote server: %s", _safe_error_message(e))
                
                supported = qemu_available or binfmt_misc_available
                
                message = ""
                if supported:
                    if qemu_available and binfmt_misc_available:
                        message = "QEMU emulation is available (binfmt_misc + qemu-x86_64-static)"
                    elif qemu_available:
                        message = "QEMU emulation is available (qemu-x86_64-static found)"
                    else:
                        message = "QEMU emulation is available (binfmt_misc found)"
                else:
                    message = "QEMU emulation is NOT available. Cross-architecture containers will fail with 'exec format error'."
                
                return {
                    'supported': supported,
                    'qemu_available': qemu_available,
                    'binfmt_misc_available': binfmt_misc_available,
                    'message': message
                }
            except Exception as e:
                app.logger.warning("Could not check emulation support: %s", _safe_error_message(e))
                return {
                    'supported': False,
                    'qemu_available': False,
                    'binfmt_misc_available': False,
                    'message': f"Could not check emulation support: {_redact_sensitive_text(e)}"
                }
        
        def _validate_architecture_compatibility(self, server_config, image_tag, image_platform=None):
            """Validate architecture compatibility between image and target server
            
            This function:
            1. Detects target server architecture
            2. Detects image platform (if not provided)
            3. Determines if --platform flag is needed
            4. Returns recommended platform flag value
            
            Args:
                server_config: Target server configuration (None for local)
                image_tag: Docker image tag to check
                image_platform: Optional pre-detected image platform (if None, will be detected)
                
            Returns:
                dict: {
                    'target_arch': str,  # Target server architecture (e.g., 'linux/arm64')
                    'image_platform': str,  # Image platform (e.g., 'linux/amd64')
                    'platform_flag': str or None,  # Recommended --platform flag value
                    'compatible': bool,  # True if architectures match
                    'needs_emulation': bool  # True if emulation will be needed
                }
            """
            try:
                # Get target server architecture
                target_arch = self._get_server_architecture(server_config)
                if not target_arch:
                    app.logger.warning("Could not determine target server architecture")
                    target_arch = 'linux/amd64'  # Default fallback
                
                # Get image platform if not provided
                if not image_platform:
                    image_platform = self._get_image_platform(server_config, image_tag)
                
                if not image_platform:
                    app.logger.warning(f"Could not determine image platform for {image_tag}, assuming target architecture")
                    image_platform = target_arch
                
                # Normalize platform strings for comparison
                def normalize_platform(platform_str):
                    """Normalize platform string for comparison"""
                    if not platform_str:
                        return None
                    # Remove variant if present (e.g., 'linux/arm/v7' -> 'linux/arm')
                    parts = platform_str.split('/')
                    if len(parts) >= 2:
                        # Keep os and arch, ignore variant
                        return f"{parts[0]}/{parts[1]}"
                    return platform_str
                
                target_normalized = normalize_platform(target_arch)
                image_normalized = normalize_platform(image_platform)
                
                # Check if architectures match
                compatible = (target_normalized == image_normalized)
                needs_emulation = not compatible
                
                # If emulation is needed, check if it's available
                emulation_support = None
                if needs_emulation:
                    app.logger.info(f"SEARCH Checking emulation support for cross-architecture migration (image: {image_platform}, target: {target_arch})...")
                    emulation_support = self._check_emulation_support(server_config)
                    app.logger.info(
                        f"Emulation check results: supported={emulation_support.get('supported')}, "
                        f"qemu={emulation_support.get('qemu_available')}, "
                        f"binfmt_misc={emulation_support.get('binfmt_misc_available')}, "
                        f"message={emulation_support.get('message')}"
                    )
                    if not emulation_support.get('supported'):
                        app.logger.error(
                            f"ERROR CRITICAL: Cross-architecture migration requires emulation, but it's NOT available on target server. "
                            f"Image platform: {image_platform}, Target server: {target_arch}. "
                            f"Message: {emulation_support.get('message')}"
                        )
                
                # Determine platform flag value
                # ALWAYS use image platform for --platform flag
                # This ensures Docker uses the correct architecture (or attempts emulation)
                platform_flag = image_platform if image_platform else None
                
                # Determine if migration is possible
                # Migration is possible if:
                # 1. Architectures are compatible (no emulation needed), OR
                # 2. Emulation is needed AND emulation is supported
                if compatible:
                    migration_possible = True
                elif needs_emulation:
                    if emulation_support and emulation_support.get('supported'):
                        migration_possible = True
                    else:
                        migration_possible = False
                else:
                    # Should not happen, but default to True for safety
                    migration_possible = True
                
                result = {
                    'target_arch': target_arch,
                    'image_platform': image_platform,
                    'platform_flag': platform_flag,
                    'compatible': compatible,
                    'needs_emulation': needs_emulation,
                    'emulation_supported': emulation_support.get('supported') if emulation_support else (True if not needs_emulation else False),
                    'emulation_message': emulation_support.get('message') if emulation_support else None,
                    'migration_possible': migration_possible
                }
                
                app.logger.info(
                    f"Migration possibility calculation: "
                    f"compatible={compatible}, "
                    f"needs_emulation={needs_emulation}, "
                    f"emulation_support={emulation_support is not None}, "
                    f"emulation_supported={result.get('emulation_supported')}, "
                    f"migration_possible={migration_possible}"
                )
                
                # Log detailed information
                if compatible:
                    app.logger.info(f"Architecture compatibility: OK Image ({image_platform}) matches target server ({target_arch})")
                else:
                    if emulation_support and emulation_support.get('supported'):
                        app.logger.warning(
                            f"Architecture mismatch: ERROR Image ({image_platform}) does not match target server ({target_arch}). "
                            f"Will use --platform {image_platform} with emulation. {emulation_support.get('message')}"
                        )
                    else:
                        app.logger.error(
                            f"ERROR Architecture mismatch: ERROR Image ({image_platform}) does not match target server ({target_arch}). "
                            f"Emulation is NOT available: {emulation_support.get('message') if emulation_support else 'unknown'}. "
                            f"Migration will FAIL with 'exec format error'!"
                        )
                
                return result
                
            except Exception as e:
                app.logger.error("Error validating architecture compatibility: %s", _safe_error_message(e))
                # Return safe defaults
                return {
                    'target_arch': 'linux/amd64',
                    'image_platform': 'linux/amd64',
                    'platform_flag': None,
                    'compatible': True,
                    'needs_emulation': False
                }
        
        def _check_port_availability(self, server_config, port_mapping):
            """Check if ports are available on target server"""
            if not port_mapping:
                return []
            
            # Check if this is local server
            is_local = server_config is None or server_config.get('id') == 'local'
            
            conflicts = []
            try:
                # Get list of used ports on target server using multiple methods
                used_ports = set()
                
                # Method 1: Check docker ps output for port mappings
                try:
                    if is_local:
                        # Local server - use Docker client directly
                        import docker
                        client = docker.from_env()
                        containers = client.containers.list(all=True)
                        import re
                        for container in containers:
                            ports = container.attrs.get('NetworkSettings', {}).get('Ports', {})
                            for container_port, host_bindings in ports.items():
                                if host_bindings:
                                    for binding in host_bindings:
                                        host_port = binding.get('HostPort', '')
                                        if host_port:
                                            used_ports.add(host_port)
                    else:
                        # Remote server - check via SSH
                        ps_output = execute_docker_command_via_ssh(server_config, "ps --format '{{.Ports}}'", check_exit_status=False)
                        if ps_output:
                            import re
                            # Parse formats like:
                            # "0.0.0.0:61208->61208/tcp"
                            # "::61208->61208/tcp"
                            # "0.0.0.0:61208->61208/tcp, 0.0.0.0:61209->61209/tcp"
                            for line in ps_output.strip().split('\n'):
                                if line.strip():
                                    # Match host ports (before ->)
                                    port_matches = re.findall(r':(\d+)->', line)
                                    for port in port_matches:
                                        used_ports.add(port)
                except Exception as e:
                    app.logger.debug(f"Could not check ports via docker ps: {e}")
                
                # Method 2: Check system ports using netstat or ss (more reliable)
                try:
                    if is_local:
                        # Local server - use socket to check ports
                        import socket
                        for container_port, host_port in port_mapping.items():
                            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                            sock.settimeout(1)
                            result = sock.connect_ex(('127.0.0.1', int(host_port)))
                            sock.close()
                            if result == 0:
                                conflicts.append(str(host_port))
                    else:
                        # Remote server - parse socket-listener output locally.
                        port_output = execute_command_via_ssh(
                            server_config,
                            "ss -tln",
                            check_exit_status=False,
                        )
                        if not (port_output or '').strip():
                            port_output = execute_command_via_ssh(
                                server_config,
                                "netstat -tln",
                                check_exit_status=False,
                            )
                        for line in (port_output or '').splitlines():
                            for port in re.findall(r':(\d+)\b', line):
                                used_ports.add(port)
                        
                        # Check if any of our ports are in use
                        for container_port, host_port in port_mapping.items():
                            if str(host_port) in used_ports:
                                conflicts.append(str(host_port))
                except Exception as e:
                    app.logger.debug(f"Could not check ports via netstat/ss: {e}")
                        
            except Exception as e:
                app.logger.warning("Could not check port availability: %s", _safe_error_message(e))
                # Don't fail on port check errors - let Docker handle it
            
            return conflicts
        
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
