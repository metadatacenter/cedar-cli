"""Captured trains remain readable across an operational-tooling directory move."""
import hashlib
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from org.metadatacenter.release_support.planning import ReleasePlanner
from org.metadatacenter.release_support.acceptance import ReleaseAcceptance
from org.metadatacenter.release_support.readiness import _configuration


@pytest.mark.parametrize("legacy", [False, True])
def test_captured_train_configuration_uses_its_recorded_revision(legacy):
    revision = "a" * 40
    content = b'{"repositories": ["cedar-a"]}'
    result = ({"repositories": ["cedar-a"]}, content)
    http = Mock()
    http.read_json.side_effect = [None, result] if legacy else [result]
    config, url, digest = ReleasePlanner._development_config(
        SimpleNamespace(http=http), {"repositories": {"cedar-development": revision}},
        "build-train.json")
    prefix = f"https://raw.githubusercontent.com/metadatacenter/cedar-development/{revision}/ops/"
    assert config == result[0]
    assert digest == hashlib.sha256(content).hexdigest()
    assert url == prefix + ("build-train.json" if legacy else "build/build-train.json")
    assert http.read_json.call_args_list[0].args == (prefix + "build/build-train.json",)
    assert http.read_json.call_count == (2 if legacy else 1)


@pytest.mark.parametrize("legacy", [False, True])
def test_release_reads_and_validates_the_configuration_in_its_captured_checkout(tmp_path, monkeypatch, legacy):
    directory = tmp_path / "cedar-development" / "ops"
    if not legacy:
        directory /= "build"
    directory.mkdir(parents=True)
    frontend = {"frontends": [{"repository": "cedar-workspace"}]}
    build = {"repositories": ["cedar-parent"]}
    for name, content in (("frontend-train.json", frontend), ("build-train.json", build),
                          ("docker-train.json", {})):
        (directory / name).write_text(json.dumps(content))
    (directory / "build_train.py").write_text("")
    assert _configuration(tmp_path) == (frontend, build)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="validated", stderr=""))
    monkeypatch.setattr(subprocess, "run", run)
    manifest = {"versionPreparation": {"nextDevelopment": {"workspace": str(tmp_path)}},
                "nextDevelopmentVersion": "2.9.4-SNAPSHOT"}
    ReleaseAcceptance._run_development_validator(SimpleNamespace(environment={}), manifest)
    command = run.call_args.args[0]
    assert command[1] == str(directory / "build_train.py")
    for option, name in (("--config", "build-train.json"),
                         ("--frontend-config", "frontend-train.json"),
                         ("--docker-config", "docker-train.json")):
        assert command[command.index(option) + 1] == str(directory / name)
