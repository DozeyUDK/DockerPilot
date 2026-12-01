"""Regression guards for the RMG name across the monorepo and scanner boundary."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "components" / "rmg"
FIXTURES = COMPONENT / "tests" / "fixtures"
EXTRAS = ROOT / "DockerPilotExtras"


def test_retired_component_name_absent_from_tracked_paths_and_text():
    if not (ROOT / ".git").exists() or not shutil.which("git"):
        pytest.skip("requires a Git checkout")
    paths = subprocess.check_output(
        ["git", "ls-files", "-z"], cwd=ROOT
    ).decode("utf-8").split("\0")
    # Keep the forbidden spelling out of the repository itself.
    legacy = re.compile("dozey" + r"[-_ ]?guard|\bdg_" + r"runner\b", re.I)
    violations = []
    for name in filter(None, paths):
        path = ROOT / name
        if legacy.search(name):
            violations.append(name)
        if path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data:
            continue
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if legacy.search(content):
            violations.append(name)
    assert not violations, sorted(set(violations))


def test_documentation_and_mermaid_name():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    diagrams = re.findall(r"(?:`{3}|~{3})mermaid\s*\n(.*?)(?:`{3}|~{3})", readme, re.S)
    assert "RMG (Rust-based Migration Guard)" in readme
    assert "RMG (Rust-based Migration Guard)" in (COMPONENT / "README.md").read_text(encoding="utf-8")
    assert len(diagrams) >= 2
    assert all("RMG" in diagram for diagram in diagrams[:2])
    assert (COMPONENT / "Cargo.toml").is_file()


def test_schema_mirrors_and_rule_namespace():
    installed = ROOT / "src" / "dockerpilot" / "secure_deploy" / "schemas"
    for path in (ROOT / "schemas").glob("*.schema.json"):
        mirror = installed / path.name
        if mirror.is_file():
            assert path.read_bytes() == mirror.read_bytes(), path.name
    plan = json.loads((installed / "deployment-plan-v1.schema.json").read_text(encoding="utf-8"))
    assert "rmg" in plan["required"]
    assert "rmg" in plan["properties"]
    spec = (installed / "secure-deployment-spec-v1.schema.json").read_text(encoding="utf-8")
    assert "^DG[0-9]{3}$" in spec


@pytest.mark.skipif(sys.platform != "linux", reason="broker pins artifacts using Linux file descriptors")
@pytest.mark.parametrize(("fixture", "exit_code"), [
    ("secure-compose.json", 0), ("insecure-compose.json", 2),
])
def test_real_rmg_agrees_across_extras_and_broker(monkeypatch, tmp_path, fixture, exit_code):
    binary = os.environ.get("RMG_TEST_BIN")
    if not binary:
        pytest.skip("set RMG_TEST_BIN to a freshly compiled scanner")
    monkeypatch.syspath_prepend(str(EXTRAS))
    from backend.secure_deploy.rmg_adapter import resolve_rmg_config, run_rmg_scan
    from dockerpilot.secure_deploy_broker.rmg_runner import run_broker_rmg
    from dockerpilot.secure_deploy_broker.verifier import resolve_broker_rmg_config

    executable = tmp_path / "rmg"
    shutil.copyfile(binary, executable)
    executable.chmod(0o700)
    policy = tmp_path / "policy.toml"
    shutil.copyfile(FIXTURES / "policy.toml", policy)
    policy.chmod(0o600)
    monkeypatch.setenv("RMG_BIN", str(executable))
    monkeypatch.setenv("RMG_POLICY_PATH", str(policy))
    monkeypatch.setenv("BROKER_RMG_BIN", str(executable))
    monkeypatch.setenv("BROKER_RMG_POLICY_PATH", str(policy))
    model = json.loads((FIXTURES / fixture).read_text(encoding="utf-8"))
    preview = run_rmg_scan(model, resolve_rmg_config())
    broker = run_broker_rmg(model, resolve_broker_rmg_config())
    assert preview["scanner"]["name"] == broker["scanner"]["name"] == "rmg"
    assert preview["result"]["exit_code"] == broker["result"]["exit_code"] == exit_code
    assert preview["result"]["result_sha256"] == broker["result"]["result_sha256"]
    assert preview["findings"] == broker["findings"]
    if exit_code:
        assert any(finding["rule_id"] == "DG001" for finding in preview["findings"])
