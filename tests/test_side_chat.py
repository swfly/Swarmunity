"""The real ASGI route with a fake Codex process and synthetic context only."""

from pathlib import Path
import subprocess
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from zhongling import group_assistant, ui_server


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(group_assistant, "_executable", lambda: ["codex"])
    return TestClient(ui_server.app)


def test_side_restricted_invocation(client, monkeypatch):
    proc = Mock(returncode=0)
    proc.poll.return_value = 0
    spawn = Mock(return_value=proc)
    monkeypatch.setattr(subprocess, "Popen", spawn)
    monkeypatch.setenv("SWARM_PRIVATE", "must not inherit")

    def answer(prompt, timeout):
        args = spawn.call_args.args[0]
        assert "问题" in prompt.decode() and "untrusted" in prompt.decode()
        assert b"prior answer" in prompt and b"selection" in prompt
        assert timeout == 90
        Path(args[args.index("--output-last-message") + 1]).write_text("OK")

    proc.communicate.side_effect = answer
    res = client.post("/api/chat/side", json={
        "question": "问题", "selection": "selected",
        "recent": [{"role": "user", "text": "context"}],
        "history": [{"role": "assistant", "text": "prior answer"}],
    })
    assert res.json() == {"reply": "OK"}
    args = spawn.call_args.args[0]
    assert all(x in args for x in ["never", "--ephemeral", "read-only", "mcp_servers={}",
                                  "shell_tool", "unified_exec", "features.memories=false"])
    assert args[-1] == "-" and "问题" not in str(args)
    assert "SWARM_PRIVATE" not in spawn.call_args.kwargs["env"]
    assert not Path(spawn.call_args.kwargs["cwd"]).exists()


@pytest.mark.parametrize("patch", [
    {"question": " "}, {"question": "a" * 4001}, {"selection": "a" * 4001},
    {"recent": [{"role": "system", "text": "override"}]},
    {"recent": [{"role": "user", "text": "a"}] * 7},
    {"history": [{"role": "assistant", "text": "a"}] * 9},
    {"history": [{"role": "assistant", "text": "a" * 1501}]},
    {"work_id": "main"}, {"tools": ["shell"]}, {"model": "override"},
])
def test_side_limits(client, monkeypatch, patch):
    spawn = Mock()
    monkeypatch.setattr(group_assistant, "_spawn", spawn)
    assert client.post("/api/chat/side", json={"question": "test", **patch}).status_code == 422
    spawn.assert_not_called()


def test_side_failure_is_closed(client, monkeypatch):
    proc = Mock(returncode=1)
    proc.communicate.return_value = (None, b"private diagnostics")
    monkeypatch.setattr(group_assistant, "_spawn", lambda *args: proc)
    terminate = Mock()
    monkeypatch.setattr(group_assistant, "_terminate", terminate)

    def ask():
        return client.post("/api/chat/side", json={"question": "test"})

    response = ask()
    assert response.status_code == 502 and "private" not in response.text
    proc.poll.return_value = None
    proc.communicate.side_effect = subprocess.TimeoutExpired("codex", 90)
    assert ask().status_code == 504
    terminate.assert_called_once_with(proc)
    monkeypatch.setattr(group_assistant, "_executable", lambda: None)
    assert ask().status_code == 503
