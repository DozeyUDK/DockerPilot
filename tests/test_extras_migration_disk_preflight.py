"""Regression coverage for remote image transfer capacity checks."""
import logging
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "DockerPilotExtras"))
from backend.resources.migration import _check_target_disk_space


@pytest.mark.parametrize("size,available", [(10 * 1024**2, 11), (1, 0), (1024**2, 1)])
def test_known_insufficient_space_aborts(size, available):
    probe = Mock(return_value=f"Filesystem 1048576-blocks Used Available Capacity Mounted on\n/dev/test 100 0 {available} 0% /tmp")
    with pytest.raises(RuntimeError, match="Insufficient disk space"):
        _check_target_disk_space({}, size, probe, logging.getLogger(__name__))
    probe.assert_called_once_with({}, "df -Pm /tmp")


@pytest.mark.parametrize("available", [12, 13])
def test_sufficient_space_passes(available):
    probe = Mock(return_value=f"Filesystem Blocks Used Available Capacity Mounted\n/dev/test 100 0 {available} 0% /tmp")
    _check_target_disk_space({}, 10 * 1024**2, probe, logging.getLogger(__name__))


@pytest.mark.parametrize("output", ["", "invalid", "/dev/test 100 0 -1 0% /tmp"])
def test_unavailable_probe_preserves_warning(output, caplog):
    _check_target_disk_space({}, 1024, Mock(return_value=output), logging.getLogger(__name__))
    assert "continuing anyway" in caplog.text


def test_probe_exception_preserves_warning(caplog):
    _check_target_disk_space({}, 1024, Mock(side_effect=OSError("probe failed")), logging.getLogger(__name__))
    assert "continuing anyway" in caplog.text
