"""A successful docker run is not sufficient to stop the source container."""
import json
import logging
import shlex
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "DockerPilotExtras"))
from backend.resources import migration

CID = "c" * 64
IMAGE = "sha256:" + "a" * 64
SOURCE = {"id": "source"}
TARGET = {"id": "target"}


def snapshot(health=None, **state_overrides):
    state = {
        "Status": "running", "Running": True, "Restarting": False,
        "Paused": False, "Dead": False, "OOMKilled": False,
        "StartedAt": "2026-01-01T00:00:00Z",
    }
    if health is not None:
        state["Health"] = {"Status": health}
    state.update(state_overrides)
    return {"id": CID, "image": IMAGE, "restart_count": 0, "state": state}


@pytest.fixture
def ready(monkeypatch):
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(migration, "time", SimpleNamespace(
        monotonic=lambda: clock.now,
        sleep=lambda seconds: setattr(clock, "now", clock.now + seconds),
    ))
    commands = Mock()
    resource = migration.create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=Mock(), execute_docker_command_via_ssh=commands,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
    )()
    return resource, commands, clock


@pytest.mark.parametrize("health", [None, "healthy"])
def test_two_consistent_observations(ready, health):
    resource, commands, clock = ready
    commands.return_value = json.dumps(snapshot(health))
    assert resource._wait_for_target_ready(TARGET, CID, IMAGE, Mock()) == (health or "not_configured")
    assert clock.now == 2
    assert commands.call_count == 2
    assert shlex.split(commands.call_args.args[1])[-1] == CID


def test_starting_waits_for_healthy(ready):
    resource, commands, clock = ready
    commands.side_effect = [json.dumps(snapshot(h)) for h in ("starting", "healthy", "healthy")]
    assert resource._wait_for_target_ready(TARGET, CID, IMAGE, Mock()) == "healthy"
    assert clock.now == 4


@pytest.mark.parametrize("response", [
    snapshot("unhealthy"), snapshot(Status="exited", Running=False),
    snapshot(Restarting=True), snapshot(Paused=True), snapshot(OOMKilled=True),
    snapshot(Dead=True), snapshot("unknown"), snapshot(Health={}),
    {**snapshot(), "restart_count": 1}, {**snapshot(), "id": "d" * 64},
    {**snapshot(), "image": "sha256:" + "b" * 64}, {"state": {}}, "invalid",
])
def test_bad_target_fails_closed(ready, response):
    resource, commands, _ = ready
    commands.return_value = json.dumps(response) if isinstance(response, dict) else response
    with pytest.raises(RuntimeError):
        resource._wait_for_target_ready(TARGET, CID, IMAGE, Mock())
    commands.assert_called_once()


def test_start_timestamp_change_blocks_cutover(ready):
    resource, commands, _ = ready
    commands.side_effect = [json.dumps(snapshot()), json.dumps(snapshot(StartedAt="different"))]
    with pytest.raises(RuntimeError, match="restarted"):
        resource._wait_for_target_ready(TARGET, CID, IMAGE, Mock())


def test_health_timeout(ready):
    resource, commands, clock = ready
    commands.return_value = json.dumps(snapshot("starting"))
    with pytest.raises(RuntimeError, match="timed out"):
        resource._wait_for_target_ready(TARGET, CID, IMAGE, Mock(), timeout=5)
    assert clock.now == 5


def test_invalid_container_id_never_inspected(ready):
    resource, commands, _ = ready
    with pytest.raises(RuntimeError, match="full container ID"):
        resource._wait_for_target_ready(TARGET, "demo", IMAGE, Mock())
    commands.assert_not_called()


def test_inspect_failure_and_cancel(ready):
    resource, commands, _ = ready
    commands.side_effect = OSError("connection lost")
    with pytest.raises(OSError, match="connection lost"):
        resource._wait_for_target_ready(TARGET, CID, IMAGE, Mock())
    commands.reset_mock()
    with pytest.raises(RuntimeError, match="cancel"):
        resource._wait_for_target_ready(TARGET, CID, IMAGE, Mock(side_effect=RuntimeError("cancel")))
    commands.assert_not_called()


@pytest.mark.parametrize("target_id", ["local", "target"])
@pytest.mark.parametrize("outcome", ["ready", "not_ready", "stop_failure", "keep_source", "preflight_ports", "preflight_arch", "preflight_error", "source_running", "source_restarted", "source_changed_after_copy", "source_stopped", "source_shared_writer", "source_writer_after_copy", "source_bind_changed", "journal_write_failed", "journal_success", "journal_engine_changed", "journal_engine_changed_after_ready", "journal_source_changed", "journal_source_changed_after_ready", "journal_same_engine", "healthcheck_ready", "healthcheck_lost", "healthcheck_exec_override"])
def test_cutover_order(monkeypatch, tmp_path, target_id, outcome):
    events = []
    engine = ["engine-target"]
    source_engine = ["engine-target" if outcome == "journal_same_engine" else "engine-source"]
    source_id = "d" * 64
    attrs = {"Id": source_id, "Image": IMAGE, "Config": {"Image": "test:latest"}}
    if outcome.startswith("healthcheck_"):
        attrs["Config"]["Healthcheck"] = (
            {"Test": ["CMD", "custom-check"]} if outcome == "healthcheck_exec_override" else _HEALTH
        )
    def remote(server, command, **kwargs):
        args = shlex.split(command)
        if args[:2] == ["container", "inspect"]:
            if args[-1] == "demo":
                return json.dumps(attrs)
            assert args[-1] == source_id
            return json.dumps({"Id": source_id, "State": {
                "Running": False, "Restarting": False, "Status": "exited"
            }})
        if args[0] == "info":
            return source_engine[0] if server == SOURCE else engine[0]
        if args[0] == "ps":
            return ""
        if args[:2] == ["image", "inspect"]:
            if "{{json .Config.Healthcheck}}" in args:
                return "null"
            return IMAGE
        if args[0] == "tag":
            return ""
        if args[0] == "run":
            if outcome.startswith("healthcheck_"):
                assert "--health-cmd=" + _HEALTH["Test"][1] in args
            events.append("run")
            return CID
        if args[:2] == ["container", "stop"]:
            assert args[-1] == source_id
            events.append("stop")
            if outcome == "stop_failure":
                raise OSError("connection lost")
            return "demo"
        raise AssertionError(args)
    images = Mock()
    images.get.return_value = Mock(id=IMAGE)
    resource = migration.create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=lambda: {"servers": [SOURCE, TARGET]},
        get_dockerpilot=lambda: SimpleNamespace(client=SimpleNamespace(images=images, info=lambda: {"ID": engine[0]})),
        execute_command_via_ssh=Mock(), execute_docker_command_via_ssh=remote,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
        recovery_journal_dir=tmp_path / "journal" if outcome.startswith("journal_") else None,
    )()
    if not outcome.startswith("healthcheck_"):
        resource._extract_container_config_from_inspect = Mock(return_value={})
    resource._export_remote_image = Mock(return_value="a" * 64)
    if outcome in ("journal_engine_changed", "journal_source_changed"):
        def export_and_change(*args, **kwargs):
            (source_engine if outcome == "journal_source_changed" else engine)[0] = "different-engine"
            return "a" * 64
        resource._export_remote_image.side_effect = export_and_change
    resource._archive_sha256 = Mock(return_value="a" * 64)
    resource._load_remote_image = Mock()
    resource._get_server_architecture = Mock(return_value="linux/amd64")
    resource._check_port_availability = Mock(return_value=[])
    resource._validate_architecture_compatibility = Mock(return_value={
        "image_platform": "linux/amd64", "target_arch": "linux/amd64", "migration_possible": True
    })
    if outcome == "preflight_ports":
        resource._check_port_availability.return_value = ["8080"]
    elif outcome == "preflight_arch":
        resource._validate_architecture_compatibility.return_value = {
            "image_platform": "linux/amd64", "target_arch": "linux/arm64", "migration_possible": False
        }
    elif outcome == "preflight_error":
        resource._check_port_availability.side_effect = OSError("probe failed")
    stateful = outcome.startswith("source_")
    if stateful:
        resource._extract_container_config_from_inspect.return_value = {
            "mounts": [{"type": "volume", "name": "data-volume", "destination": "/data"}]
        }
    resource._check_shared_volume_writers = Mock()
    resource._stopped_source_snapshot = Mock(return_value=("start", "finish", 0))
    if outcome == "source_bind_changed":
        resource._extract_container_config_from_inspect.return_value = {
            "mounts": [{"type": "bind", "source": "/srv/data", "destination": "/data"}]
        }
        resource._check_shared_volume_writers.side_effect = [
            {"/srv/data": "/srv/original"}, {"/srv/data": "/srv/replaced"}
        ]
    elif outcome == "source_shared_writer":
        resource._check_shared_volume_writers.side_effect = RuntimeError("potential active writer")
    elif outcome == "source_writer_after_copy":
        resource._check_shared_volume_writers.side_effect = [
            None, None, RuntimeError("potential active writer")
        ]
    if outcome == "source_running":
        resource._stopped_source_snapshot.side_effect = RuntimeError("Stop the source container")
    elif outcome == "source_restarted":
        resource._stopped_source_snapshot.side_effect = [
            ("start", "finish", 0), ("new-start", "new-finish", 0)
        ]
    elif outcome == "source_changed_after_copy":
        resource._stopped_source_snapshot.side_effect = [
            ("start", "finish", 0), ("start", "finish", 0), ("new-start", "new-finish", 0)
        ]
    resource._migrate_mount_data_between_servers = Mock(return_value={"skipped": []})
    def subprocess_run(args, **kwargs):
        if args[1] == "run":
            if outcome.startswith("healthcheck_"):
                assert "--health-cmd=" + _HEALTH["Test"][1] in args
            events.append("run")
        return SimpleNamespace(returncode=0, stdout=CID, stderr="")
    monkeypatch.setattr(migration.subprocess, "run", subprocess_run)

    def verify(server, container_id, image_id, check_cancel, *, expected_healthcheck):
        assert container_id == CID and image_id == IMAGE
        events.append("verify")
        if outcome.startswith("healthcheck_"):
            assert expected_healthcheck == migration._normalize_healthcheck(_HEALTH)
        if outcome in ("not_ready", "healthcheck_lost"):
            raise RuntimeError("unhealthy or missing healthcheck")
        if outcome in ("journal_engine_changed_after_ready", "journal_source_changed_after_ready"):
            (source_engine if outcome == "journal_source_changed_after_ready" else engine)[0] = "different-engine"
        return "healthy"
    resource._wait_for_target_ready = Mock(side_effect=verify)
    context = Mock()
    context.cancelled.return_value = False
    context.update_progress.side_effect = lambda stage, *args: events.append(stage) if stage == "completed" else None
    if outcome == "journal_write_failed":
        from backend.services.migration_recovery import RecoveryJournal, RecoveryJournalError
        monkeypatch.setattr(RecoveryJournal, "write", Mock(side_effect=RecoveryJournalError("journal failure")))
    result = resource.execute_migration({
        "container_name": "demo", "source_server_id": "source",
        "target_server_id": target_id, "stop_source": outcome != "keep_source",
        "include_data": outcome.startswith("preflight_") or stateful,
    }, operation_context=context)
    if outcome == "journal_write_failed":
        body, status = result
        assert status == 500
        assert body["code"] == "RECOVERY_JOURNAL_FAILED"
        resource._load_remote_image.assert_not_called()
        context.begin_finalization.assert_not_called()
        assert events == []
    elif outcome == "healthcheck_exec_override":
        body, status = result
        assert status == 400
        assert body["code"] == "UNSUPPORTED_HEALTHCHECK"
        resource._export_remote_image.assert_not_called()
        resource._load_remote_image.assert_not_called()
        context.begin_finalization.assert_not_called()
        assert events == []
    elif outcome == "healthcheck_lost":
        body, status = result
        assert status == 500 and body["code"] == "TARGET_NOT_READY"
        assert events == ["run", "verify"]
    elif outcome == "healthcheck_ready":
        assert result["success"] is True
        assert events == ["run", "verify", "stop", "completed"]
    elif outcome == "journal_same_engine":
        body, status = result
        assert status == 500
        assert "distinct Docker engines" in body["error"]
        resource._export_remote_image.assert_not_called()
        resource._load_remote_image.assert_not_called()
        assert events == []
    elif outcome in ("journal_engine_changed", "journal_source_changed"):
        body, status = result
        assert status == 500
        assert "engine changed" in body["error"]
        resource._load_remote_image.assert_not_called()
        context.begin_finalization.assert_not_called()
        assert events == []
    elif outcome in ("journal_engine_changed_after_ready", "journal_source_changed_after_ready"):
        body, status = result
        assert status == 500
        assert body["code"] == "TARGET_NOT_READY"
        assert events == ["run", "verify"]
        payload = json.loads(next((tmp_path / "journal").glob("*.json")).read_text())
        assert payload["target_engine_id"] == "engine-target"
        assert payload["status"] == "failed"
    elif outcome == "journal_success":
        assert result["success"] is True
        payload = json.loads(next((tmp_path / "journal").glob("*.json")).read_text())
        assert payload["status"] == "completed"
        assert payload["schema_version"] == 3
        assert payload["source_engine_id"] == "engine-source"
        assert payload["target_engine_id"] == "engine-target"
        assert payload["recovery"]["resources"][-1]["container_id"] == CID
        assert events == ["run", "verify", "stop", "completed"]
    elif outcome.startswith("preflight_"):
        body, status = result
        assert status == {"preflight_ports": 409, "preflight_arch": 400, "preflight_error": 500}[outcome]
        assert body["code"] == {"preflight_ports": "TARGET_PORT_CONFLICT",
                                "preflight_arch": "EMULATION_UNAVAILABLE",
                                "preflight_error": "TARGET_PREFLIGHT_FAILED"}[outcome]
        context.begin_finalization.assert_not_called()
        resource._migrate_mount_data_between_servers.assert_not_called()
        assert events == []
    elif outcome in ("source_running", "source_restarted", "source_shared_writer", "source_bind_changed"):
        body, status = result
        assert status == 409
        assert body["code"] == "SOURCE_DATA_NOT_QUIESCENT"
        if outcome == "source_bind_changed":
            assert "Source bind path changed" in body["error"]
        context.begin_finalization.assert_not_called()
        resource._migrate_mount_data_between_servers.assert_not_called()
        assert events == []
        if outcome in ("source_running", "source_shared_writer"):
            resource._export_remote_image.assert_not_called()
    elif outcome in ("source_changed_after_copy", "source_writer_after_copy"):
        body, status = result
        assert status == 500
        assert ("Source lifecycle changed" if outcome == "source_changed_after_copy" else "potential active writer") in body["error"]
        resource._migrate_mount_data_between_servers.assert_called_once()
        assert events == []
    elif outcome in ("ready", "source_stopped"):
        assert result["success"] is True
        if outcome == "source_stopped":
            assert callable(resource._migrate_mount_data_between_servers.call_args.kwargs["source_data_guard"])
        assert events == ["run", "verify", "stop", "completed"]
    elif outcome == "keep_source":
        assert result["target_health"] == "healthy"
        assert events == ["run", "verify", "completed"]
    else:
        body, status = result
        assert status == 500
        assert body["code"] == ("TARGET_NOT_READY" if outcome == "not_ready" else "SOURCE_STOP_UNCONFIRMED")
        assert body["recovery"]["ownership_confirmed"] is False
        assert body["recovery"]["resources"] == [
            {"kind": "image", "reference": IMAGE, "stage": "verified"},
            {"kind": "container", "reference": "demo", "stage": "id_returned" if outcome == "not_ready" else "verified",
             "container_id": CID},
        ]
        assert events == (["run", "verify"] if outcome == "not_ready" else ["run", "verify", "stop"])


@pytest.mark.parametrize("server", [None, {"id": "local"}])
@pytest.mark.parametrize("sdk_id", ["cli-engine", "other-engine", None])
def test_local_engine_cli_sdk_identity(server, sdk_id):
    from backend.services.migration_recovery import RecoveryJournalError
    docker = Mock(return_value="cli-engine")
    resource = migration.create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(),
        get_dockerpilot=lambda: SimpleNamespace(client=SimpleNamespace(info=lambda: {"ID": sdk_id})),
        execute_command_via_ssh=Mock(), execute_docker_command_via_ssh=docker,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
    )()
    if sdk_id == "cli-engine":
        assert resource._migration_engine_id(server) == "cli-engine"
    else:
        with pytest.raises(RecoveryJournalError):
            resource._migration_engine_id(server)
    docker.assert_called_once_with(server, "info --format '{{.ID}}'")


_HEALTH = {"Test": ["CMD-SHELL", "curl -f localhost"], "Interval": 5_000_000_000}


@pytest.mark.parametrize("actual,health,error", [
    (None, None, "configuration differs"),
    ({"Test": ["NONE"]}, None, "configuration differs"),
    ({**_HEALTH, "Retries": 5}, "healthy", "configuration differs"),
    (_HEALTH, None, "state is missing"),
    (_HEALTH, "not_configured", "Invalid target container health"),
])
def test_expected_runtime_healthcheck_cannot_be_silently_lost(ready, actual, health, error):
    resource, commands, _ = ready
    commands.return_value = json.dumps({**snapshot(health), "healthcheck": actual})
    with pytest.raises(RuntimeError, match=error):
        resource._wait_for_target_ready(TARGET, CID, IMAGE, Mock(),
            expected_healthcheck=migration._normalize_healthcheck(_HEALTH))
    commands.assert_called_once()


def test_runtime_healthcheck_waits_for_healthy_and_checks_config(ready):
    resource, commands, _ = ready
    commands.side_effect = [
        json.dumps({**snapshot(health), "healthcheck": _HEALTH})
        for health in ("starting", "healthy", "healthy")
    ]
    assert resource._wait_for_target_ready(TARGET, CID, IMAGE, Mock(),
        expected_healthcheck=migration._normalize_healthcheck(_HEALTH)) == "healthy"


def test_health_state_disappears_between_checks(ready):
    resource, commands, _ = ready
    commands.side_effect = [json.dumps(snapshot("starting")), json.dumps(snapshot())]
    with pytest.raises(RuntimeError, match="disappeared"):
        resource._wait_for_target_ready(TARGET, CID, IMAGE, Mock())


@pytest.mark.parametrize("config", [None, {"Test": ["NONE"]}])
def test_disabled_healthcheck_preserves_no_health_state(ready, config):
    resource, commands, _ = ready
    commands.return_value = json.dumps({**snapshot(), "healthcheck": config})
    assert resource._wait_for_target_ready(TARGET, CID, IMAGE, Mock(),
        expected_healthcheck=migration._normalize_healthcheck(config)) == "not_configured"
    commands.return_value = json.dumps({**snapshot("healthy"), "healthcheck": config})
    with pytest.raises(RuntimeError, match="Unexpected target healthcheck state"):
        resource._wait_for_target_ready(TARGET, CID, IMAGE, Mock(),
            expected_healthcheck=migration._normalize_healthcheck(config))
