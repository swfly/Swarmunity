"""Tests for `ctl engines`, dynamic assistant engine awareness, and OpenCode model editing (local & cloud)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from zhongling import assistant_session as asst
from zhongling import ctl
from zhongling.engine_base import ASSISTANT_ENGINES, registered_engine_ids
from zhongling.engine_settings import EngineSecretStore, EngineSettingsManager
from zhongling.opencode_providers import OpenCodeProviderManager


def _make_pmgr(tmp_path: Path) -> tuple[OpenCodeProviderManager, Path, Path]:
    settings_file = tmp_path / "engine_settings.json"
    secrets_file = tmp_path / "engine_secrets.json"
    smgr = EngineSettingsManager(settings_file)
    sstore = EngineSecretStore(secrets_file)
    return OpenCodeProviderManager(settings_mgr=smgr, secret_store=sstore), settings_file, secrets_file


def test_ctl_engines_json_and_text_output(capsys: pytest.CaptureFixture[str]) -> None:
    fake_payload = {
        "ok": True,
        "engines": {
            "agy": {
                "id": "agy",
                "name": "agy",
                "protocol": "acp",
                "installed": True,
                "enabled": True,
                "alive": True,
                "available": True,
                "pid": 4123,
                "supports_work_session": True,
                "supports_assistant": True,
                "supports_usage_monitor": True,
                "models": [{"id": "gemini-2.5-pro"}, {"id": "claude-sonnet-4"}],
                "sessions": {"total": 2, "active": 1, "running": 1},
                "error": "",
            },
            "claude": {
                "id": "claude",
                "name": "Claude Code",
                "protocol": "claude_code",
                "installed": True,
                "enabled": True,
                "alive": False,
                "available": True,
                "pid": None,
                "supports_work_session": True,
                "supports_assistant": False,
                "supports_usage_monitor": False,
                "models": [{"id": "sonnet"}],
                "sessions": {"total": 0, "active": 0, "running": 0},
                "error": "",
            },
            "opencode": {
                "id": "opencode",
                "name": "OpenCode",
                "protocol": "acp",
                "installed": False,
                "enabled": False,
                "alive": False,
                "available": False,
                "pid": None,
                "supports_work_session": True,
                "supports_assistant": True,
                "supports_usage_monitor": False,
                "models": [],
                "sessions": {"total": 0, "active": 0, "running": 0},
                "error": "binary not found",
            },
        },
    }

    with patch.object(ctl, "_req", return_value=fake_payload) as mock_req:
        ctl._cmd_engines(SimpleNamespace(json=True))
        mock_req.assert_called_once_with("GET", "/api/engines")
        out_json = json.loads(capsys.readouterr().out)
        assert out_json["ok"] is True
        assert out_json["count"] == 3
        by_id = {row["id"]: row for row in out_json["engines"]}
        assert by_id["agy"]["alive"] is True
        assert by_id["agy"]["pid"] == 4123
        assert by_id["agy"]["models_count"] == 2
        assert by_id["agy"]["roles_zh"] == ["会话", "助理", "额度"]
        assert by_id["claude"]["installed"] is True
        assert by_id["claude"]["supports_assistant"] is False
        assert by_id["claude"]["roles_zh"] == ["会话"]
        assert by_id["opencode"]["enabled"] is False
        assert by_id["opencode"]["error"] == "binary not found"

        # Human-readable text mode
        ctl._cmd_engines(SimpleNamespace(json=False))
        txt = capsys.readouterr().out
        assert "本机已注册引擎（共 3 个）" in txt
        assert "agy (agy, acp): 已安装 | 已启用 | 运行中(PID 4123) | 能力: 会话/助理/额度 | 模型数: 2" in txt
        assert "claude (Claude Code, claude_code): 已安装 | 已启用 | 待命 | 能力: 会话 | 模型数: 1" in txt
        assert "opencode (OpenCode, acp): 未安装 | 已停用 | 离线 | 能力: 会话/助理 | 模型数: 0 | 异常: binary not found" in txt


def test_ctl_parser_accepts_engines_subcommand() -> None:
    captured: list[tuple[str, bool]] = []

    def _fake_engines(args):
        captured.append(("engines", bool(getattr(args, "json", False))))

    with patch.object(ctl, "_cmd_engines", side_effect=_fake_engines):
        with patch("sys.argv", ["zhongling.ctl", "engines", "--json"]):
            ctl.main()
        with patch("sys.argv", ["zhongling.ctl", "engines"]):
            ctl.main()
    assert captured == [("engines", True), ("engines", False)]


def test_assistant_bootstrap_prompt_dynamically_lists_registered_engines(tmp_path: Path) -> None:
    sf = tmp_path / "assistant.json"
    mgr = asst.AssistantSessionManager(daemon_url_fn=lambda: "http://127.0.0.1:3722", state_file=sf)

    expected_work_pipe = "|".join(registered_engine_ids())
    expected_asst_pipe = "|".join(["auto", *ASSISTANT_ENGINES])
    assert "kiro" in expected_work_pipe
    assert "claude" in expected_work_pipe
    assert "gemini" in expected_work_pipe
    assert "qwen" in expected_work_pipe

    # Chinese bootstrap prompt
    with patch.object(asst, "is_english", return_value=False):
        guide_zh, _ = mgr._build_bootstrap_prefix()
    assert "python -m zhongling.ctl engines" in guide_zh
    assert f"[--engine {expected_work_pipe}]" in guide_zh
    assert f"assistant-engine [{expected_asst_pipe}]" in guide_zh
    assert "[--engine agy|codex|opencode]" not in guide_zh

    # English bootstrap prompt
    with patch.object(asst, "is_english", return_value=True):
        guide_en, _ = mgr._build_bootstrap_prefix()
    assert "python -m zhongling.ctl engines" in guide_en
    assert f"[--engine {expected_work_pipe}]" in guide_en
    assert f"assistant-engine [{expected_asst_pipe}]" in guide_en
    assert "[--engine agy|codex|opencode]" not in guide_en

    # Dynamic override: newly registered harness automatically reflected without editing prompt template
    with patch.object(asst, "registered_engine_ids", return_value=("agy", "codex", "opencode", "myharness")):
        with patch.object(asst, "is_english", return_value=False):
            guide_dyn, _ = mgr._build_bootstrap_prefix()
    assert "[--engine agy|codex|opencode|myharness]" in guide_dyn
    assert asst.ASSISTANT_CAP_VERSION >= 21
    assert "ctl engines" in asst._CAPABILITY_DELTAS[21]


def test_opencode_local_and_cloud_model_inline_edit_and_save(tmp_path: Path) -> None:
    pmgr, settings_file, secrets_file = _make_pmgr(tmp_path)

    # 1. Local keyless model server (e.g. Ollama / custom 127.0.0.1:11435)
    local_saved = pmgr.upsert_provider(
        {
            "id": "local-llm",
            "name": "Local Ollama Stub",
            "preset_id": "ollama",
            "base_url": "http://127.0.0.1:11435/v1",
            "models": ["qwen2.5-coder:14b", "llama3.1:8b"],
            "enabled": True,
            "requires_api_key": False,
        }
    )
    assert local_saved["has_key"] is False
    assert local_saved["models"] == ["qwen2.5-coder:14b", "llama3.1:8b"]

    # Fetch models probe returns both `models` and `models_preview`
    fake_models_resp = SimpleNamespace(
        status_code=200,
        content=json.dumps(
            {"data": [{"id": f"local-model-{i}"} for i in range(25)]}
        ).encode("utf-8"),
    )
    probe = pmgr.test_connection(
        {"base_url": "http://127.0.0.1:11435/v1"},
        http_get=lambda *a, **k: fake_models_resp,
    )
    assert probe["ok"] is True
    assert probe["models_count"] == 25
    assert len(probe["models"]) == 25
    assert len(probe["models_preview"]) == 20

    # Edit/rename an existing local model ID in place & persist
    local_edited = pmgr.upsert_provider(
        {
            "id": "local-llm",
            "name": "Local Ollama Stub",
            "preset_id": "ollama",
            "base_url": "http://127.0.0.1:11435/v1",
            "models": ["qwen2.5-coder:32b-instruct", "llama3.1:8b"],
            "enabled": True,
            "requires_api_key": False,
        }
    )
    assert local_edited["models"] == ["qwen2.5-coder:32b-instruct", "llama3.1:8b"]

    # 2. Cloud API provider with isolated 0600 secret
    secret_val = "sk-cloud-edit-regression-9988"
    cloud_saved = pmgr.upsert_provider(
        {
            "id": "deepseek",
            "name": "DeepSeek",
            "preset_id": "deepseek",
            "base_url": "https://api.deepseek.com/v1",
            "models": ["deepseek-chat", "deepseek-reasoner"],
            "api_key": secret_val,
            "enabled": True,
            "requires_api_key": True,
        }
    )
    assert cloud_saved["has_key"] is True
    assert cloud_saved["masked_key"] == "****9988"

    # Edit cloud model IDs without re-entering API key -> key stays preserved & isolated
    cloud_edited = pmgr.upsert_provider(
        {
            "id": "deepseek",
            "name": "DeepSeek",
            "preset_id": "deepseek",
            "base_url": "https://api.deepseek.com/v1",
            "models": ["deepseek-v3-0324", "deepseek-reasoner"],
            "enabled": True,
            "requires_api_key": True,
        }
    )
    assert cloud_edited["models"] == ["deepseek-v3-0324", "deepseek-reasoner"]
    assert cloud_edited["has_key"] is True
    assert cloud_edited["masked_key"] == "****9988"
    assert secret_val not in settings_file.read_text(encoding="utf-8")
    if os.name != "nt":
        assert stat.S_IMODE(secrets_file.stat().st_mode) == 0o600

    # Verify OPENCODE_CONFIG_CONTENT & catalog reflect edited model IDs for both local and cloud
    env = pmgr.build_subprocess_env(base_env={})
    assert env is not None
    cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert "qwen2.5-coder:32b-instruct" in cfg["provider"]["local-llm"]["models"]
    assert "qwen2.5-coder:14b" not in cfg["provider"]["local-llm"]["models"]
    assert "apiKey" not in cfg["provider"]["local-llm"]["options"]
    assert "deepseek-v3-0324" in cfg["provider"]["deepseek"]["models"]
    assert cfg["provider"]["deepseek"]["options"]["apiKey"] == f"{{env:{cloud_edited['env_var']}}}"
    assert secret_val not in env["OPENCODE_CONFIG_CONTENT"]
    assert env[cloud_edited["env_var"]] == secret_val

    catalog_ids = [m["id"] for m in pmgr.configured_model_entries()]
    assert "local-llm/qwen2.5-coder:32b-instruct" in catalog_ids
    assert "deepseek/deepseek-v3-0324" in catalog_ids
