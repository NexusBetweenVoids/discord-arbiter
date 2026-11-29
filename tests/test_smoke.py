import arbiter
from arbiter.__main__ import main


def test_version_exposed():
    assert isinstance(arbiter.__version__, str) and arbiter.__version__


def test_main_loads_config_and_exits(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # avoid picking up a developer's real .env
    monkeypatch.setenv("DISCORD_TOKEN", "test-placeholder")
    monkeypatch.setenv("LLM_API_KEY", "test-placeholder")
    assert main() == 0


def test_main_reports_missing_config(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    assert main() == 2
