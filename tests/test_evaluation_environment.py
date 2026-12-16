import json
import os
import subprocess
import sys

import pytest

from evaluation.environment import read_env_file
from evaluation.runner import run_suite


def test_environment_file_is_literal_and_provider_aliases_are_normalized(tmp_path):
    path = tmp_path / ".env"
    path.write_text('# comment\nHKGAI_KEY="test-only-placeholder"\n'
                    "export HKGAI_URL=https://example.invalid/v1 # comment\n"
                    "HKGAI_MODEL_NAME='model-name'\nLLM_TIMEOUT_S=15\n", encoding="utf-8")
    values = read_env_file(path)
    assert values["LLM_API_KEY"] == "test-only-placeholder"
    assert values["LLM_BASE_URL"] == "https://example.invalid/v1"
    assert values["LLM_MODEL"] == "model-name"


@pytest.mark.parametrize("line", ['HKGAI_KEY="not-closed', "PATH=unexpected", "not-an-assignment"])
def test_invalid_environment_errors_do_not_echo_values(tmp_path, line):
    path = tmp_path / ".env"
    path.write_text(line, encoding="utf-8")
    with pytest.raises(ValueError) as caught:
        read_env_file(path)
    assert line not in str(caught.value)


def test_credentials_are_only_passed_to_worker_not_saved_in_snapshots(tmp_path, monkeypatch):
    from evaluation import runner
    from types import SimpleNamespace
    fixture = runner.PROJECT_ROOT / "evaluation/examples/offline-suite.json"
    path = tmp_path / ".env"
    path.write_text("HKGAI_KEY=test-only-secret-marker\n", encoding="utf-8")
    captured = []

    def worker(command, **kwargs):
        captured.append(kwargs["env"]["LLM_API_KEY"])
        return SimpleNamespace(returncode=2)

    monkeypatch.setattr(runner.subprocess, "run", worker)
    directory = run_suite(fixture, out=tmp_path / "runs", memory_root=tmp_path / "memory", env_file=path)
    assert captured == ["test-only-secret-marker"]
    for file in directory.rglob("*.json"):
        assert "test-only-secret-marker" not in file.read_text(encoding="utf-8")


def test_model_client_can_disable_windows_system_proxy():
    result = subprocess.run([sys.executable, "-c", "import runtime; assert not runtime.llm._session.trust_env"],
                            env={**os.environ, "LLM_TRUST_ENV": "false"}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
