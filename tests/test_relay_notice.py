"""Tests for 1-slot relay notice push (online + reconnect) and assistant-delegated OTA update."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from zhongling import relay, ui_server


def test_relay_notice_mgmt_crud_validation_and_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(relay, "RELEASES_DIR", tmp_path)
    monkeypatch.setattr(relay.relay_state, "mgmt_token", "test-mgmt-secret")

    client = TestClient(relay.app)
    hdrs = {"Authorization": "Bearer test-mgmt-secret"}

    # Auth required
    assert client.get("/internal/mgmt/notice").status_code == 401
    assert client.get("/internal/mgmt/notice", headers={"Authorization": "Bearer wrong"}).status_code == 403

    # Initially empty
    r0 = client.get("/internal/mgmt/notice", headers=hdrs)
    assert r0.status_code == 200
    assert r0.json()["notice"] is None

    # Reject non-https action_url
    r_bad = client.post(
        "/internal/mgmt/notice",
        headers=hdrs,
        json={"kind": "announcement", "title": "Bad", "body": "x", "action_type": "link", "action_url": "javascript:alert(1)"},
    )
    assert r_bad.status_code == 400

    # Set active 1-slot notice
    r1 = client.post(
        "/internal/mgmt/notice",
        headers=hdrs,
        json={
            "kind": "ota_recommend",
            "title": "推荐更新 v2027.01.02",
            "body": "大幅降低流量消耗并优化手机表格体验",
            "target_version": "2027.01.02-1730",
            "action_type": "delegate_ota",
            "ttl_hours": 48,
        },
    )
    assert r1.status_code == 200
    n1 = r1.json()["notice"]
    assert n1["kind"] == "ota_recommend"
    assert n1["target_version"] == "2027.01.02-1730"
    assert n1["action_type"] == "delegate_ota"
    assert (tmp_path / "relay_notice.json").is_file()

    # Overwriting replaces the single slot (no history list)
    r2 = client.post(
        "/internal/mgmt/notice",
        headers=hdrs,
        json={
            "kind": "announcement",
            "title": "门户公告",
            "body": "欢迎体验新版功能",
            "action_type": "link",
            "action_url": "https://www.smucloud.com/",
        },
    )
    assert r2.status_code == 200
    n2 = r2.json()["notice"]
    assert n2["title"] == "门户公告"
    assert n2["id"] != n1["id"]

    r_get = client.get("/internal/mgmt/notice", headers=hdrs)
    assert r_get.json()["notice"]["id"] == n2["id"]

    # Expired notice automatically returns None
    expired = dict(n2, expires_at="2020-01-01T00:00:00Z")
    (tmp_path / "relay_notice.json").write_text(json.dumps(expired), encoding="utf-8")
    assert relay._read_relay_notice(tmp_path) is None

    # Delete clears slot cleanly
    r_del = client.delete("/internal/mgmt/notice", headers=hdrs)
    assert r_del.status_code == 200
    assert r_del.json()["notice"] is None
    assert not (tmp_path / "relay_notice.json").exists()


def test_ui_relay_notify_auth_and_sse_broadcast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ui_server, "load_bridge_config", lambda: {"secret": "bridge-sec-123"})
    broadcasted: list[tuple[str, dict]] = []
    monkeypatch.setattr(ui_server, "_broadcast_sse_event", lambda name, payload: broadcasted.append((name, payload)))
    monkeypatch.setattr(ui_server, "_relay_notice_current", None)

    client = TestClient(ui_server.app)

    # Reject missing or mismatched bridge secret
    assert client.post("/api/relay/notify", json={"type": "relay_notice", "notice": None}).status_code == 403
    assert (
        client.post(
            "/api/relay/notify",
            json={"type": "relay_notice", "notice": None},
            headers={"X-Swarmunity-Bridge-Push": "wrong"},
        ).status_code
        == 403
    )

    # Accept authenticated relay_notice push and broadcast SSE
    r = client.post(
        "/api/relay/notify",
        headers={"X-Swarmunity-Bridge-Push": "bridge-sec-123"},
        json={
            "type": "relay_notice",
            "notice": {
                "id": "notice_abc",
                "kind": "ota_recommend",
                "title": "发现重要更新",
                "body": "建议交给助理升级",
                "target_version": "2027.01.02-1800",
                "action_type": "delegate_ota",
                "expires_at": "2099-01-01T00:00:00Z",
            },
        },
    )
    assert r.status_code == 200
    assert r.json()["notice"]["id"] == "notice_abc"
    assert any(ev == "relay_notice" and p["notice"]["id"] == "notice_abc" for ev, p in broadcasted)

    # GET /api/relay/notice returns current active notice
    r_get = client.get("/api/relay/notice")
    assert r_get.status_code == 200
    assert r_get.json()["notice"]["id"] == "notice_abc"

    # Clear notice via null push
    r_clr = client.post(
        "/api/relay/notify",
        headers={"X-Swarmunity-Bridge-Push": "bridge-sec-123"},
        json={"type": "relay_notice", "notice": None},
    )
    assert r_clr.status_code == 200
    assert client.get("/api/relay/notice").json()["notice"] is None


def test_delegate_ota_to_assistant_sends_safe_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_calls: list[dict] = []

    class FakeAssistant:
        def send_message(self, message, attachments=None, model="", voice_mode=False, interrupt_if_running=False, display_content="", handoff_meta=None, quiet_trigger=False):
            sent_calls.append({"message": message, "display_content": display_content})
            return {"running": True, "messages": [{"id": "u1", "role": "user", "content": display_content}]}

    class FakeUpdater:
        def get_status(self):
            return {
                "configured": True,
                "current": {"version": "2027.01.02-1000"},
                "remote": {"version": "2027.01.02-1800", "sha256": "a" * 64, "notes": "修复手机表格与流量问题"},
                "update_available": True,
            }

    async def _fake_resolve_model(_req):
        return ""

    monkeypatch.setattr(ui_server, "assistant_mgr", FakeAssistant())
    monkeypatch.setattr(ui_server, "node_updater", FakeUpdater())
    monkeypatch.setattr(ui_server, "_resolve_agentic_model", _fake_resolve_model)

    client = TestClient(ui_server.app)
    r = client.post("/api/update/delegate-assistant", json={})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["target_version"] == "2027.01.02-1800"
    assert len(sent_calls) == 1
    assert "git status" in sent_calls[0]["message"]
    assert "3722" in sent_calls[0]["message"]
    assert "修复手机表格与流量问题" in sent_calls[0]["message"]
    assert "2027.01.02-1800" in sent_calls[0]["display_content"]
