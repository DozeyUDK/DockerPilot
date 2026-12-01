"""Compatibility and port probes must fail closed before mount writes."""
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "DockerPilotExtras"))
from backend.resources import migration

TARGET = {"id": "target"}
IMAGE = "sha256:" + "a" * 64


@pytest.fixture
def resource():
    docker = Mock()
    command = Mock()
    instance = migration.create_migration_resource(
        Resource=object, app=SimpleNamespace(logger=logging.getLogger(__name__)),
        request=None, datetime_cls=datetime, migration_progress={}, migration_cancel_flags={},
        load_servers_config=Mock(), get_dockerpilot=Mock(),
        execute_command_via_ssh=command, execute_docker_command_via_ssh=docker,
        save_deployment_config=Mock(), infer_port_mapping_for_host_network=Mock(),
    )()
    return instance, docker, command


@pytest.mark.parametrize("engine,image,expected", [
    ("linux/amd64", {"Os": "linux", "Architecture": "amd64"}, "linux/amd64"),
    ("linux/arm64", {"Os": "linux", "Architecture": "arm64", "Variant": "v8"}, "linux/arm64/v8"),
])
def test_native_platform_is_verified(resource, engine, image, expected):
    instance, docker, command = resource
    docker.side_effect = [engine, json.dumps(image)]
    result = instance._validate_architecture_compatibility(TARGET, IMAGE)
    assert result["migration_possible"] is True
    assert result["image_platform"] == expected
    assert result["target_arch"] == engine
    command.assert_not_called()


@pytest.mark.parametrize("engine,image", [
    ("", {"Os": "linux", "Architecture": "amd64"}),
    ("unknown", {"Os": "linux", "Architecture": "amd64"}),
    ("linux/amd64", {"Os": "linux"}),
    ("linux/amd64", {"Architecture": "amd64"}),
    ("linux/amd64", {"Os": "linux", "Architecture": "amd64", "Variant": "bad variant"}),
])
def test_unknown_platform_is_not_assumed(resource, engine, image):
    instance, docker, _ = resource
    docker.side_effect = [engine, json.dumps(image)]
    with pytest.raises(RuntimeError, match="verify"):
        instance._validate_architecture_compatibility(TARGET, IMAGE)


@pytest.mark.parametrize("entry,expected", [
    ("enabled\nflags: F\n", True),
    ("disabled\nflags: F\n", False),
    ("enabled\nflags: OC\n", False),
    ("", False),
])
def test_exact_emulation_handler_required(resource, entry, expected):
    instance, docker, command = resource
    docker.side_effect = ["linux/arm64", json.dumps({"Os": "linux", "Architecture": "amd64"})]
    command.side_effect = ["enabled\n", entry]
    result = instance._validate_architecture_compatibility(TARGET, IMAGE)
    assert result["migration_possible"] is expected
    assert command.call_args.args[1] == "cat /proc/sys/fs/binfmt_misc/qemu-x86_64"


def test_cross_os_and_unknown_arm_variant_blocked(resource):
    instance, docker, command = resource
    docker.side_effect = ["linux/amd64", json.dumps({"Os": "windows", "Architecture": "amd64"}),
                          "linux/arm", json.dumps({"Os": "linux", "Architecture": "arm", "Variant": "v7"})]
    assert instance._validate_architecture_compatibility(TARGET, IMAGE)["migration_possible"] is False
    assert instance._validate_architecture_compatibility(TARGET, IMAGE)["migration_possible"] is False
    command.assert_not_called()


def test_emulation_probe_failure_is_not_compatible(resource):
    instance, docker, command = resource
    docker.side_effect = ["linux/arm64", json.dumps({"Os": "linux", "Architecture": "amd64"})]
    command.side_effect = OSError("probe failed")
    with pytest.raises(OSError, match="probe failed"):
        instance._validate_architecture_compatibility(TARGET, IMAGE)


def test_port_inventory_includes_ranges_and_ipv6(resource):
    instance, docker, command = resource
    docker.return_value = json.dumps("0.0.0.0:8000-8005->80-85/tcp, :::9000->90/tcp") + "\n"
    command.return_value = "tcp LISTEN 0 128 [::]:443 [::]:*\nudp UNCONN 0 0 0.0.0.0:5353 0.0.0.0:*"
    assert instance._check_port_availability(TARGET, {
        "a": "8003", "b": "9000", "c": "443", "d": "5353", "e": "9999"
    }) == ["443", "5353", "8003", "9000"]


@pytest.mark.parametrize("inventory,sockets", [
    (None, ""), ("bad-json", ""), (json.dumps("host:bad->80/tcp"), ""),
    ("", None), ("", "garbage"),
])
def test_malformed_port_probe_fails_closed(resource, inventory, sockets):
    instance, docker, command = resource
    docker.return_value = inventory
    command.return_value = sockets
    with pytest.raises((RuntimeError, ValueError)):
        instance._check_port_availability(TARGET, {"80": "8080"})


@pytest.mark.parametrize("where", ["docker", "host"])
def test_failed_port_probe_fails_closed(resource, where):
    instance, docker, command = resource
    docker.return_value = ""
    (docker if where == "docker" else command).side_effect = OSError("probe failed")
    with pytest.raises(OSError, match="probe failed"):
        instance._check_port_availability(TARGET, {"80": "8080"})


def test_no_fixed_ports_no_probe(resource):
    instance, docker, command = resource
    assert instance._check_port_availability(TARGET, {"80": "0"}) == []
    docker.assert_not_called()
    command.assert_not_called()
