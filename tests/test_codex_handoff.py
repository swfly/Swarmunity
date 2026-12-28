"""Codex writer ownership and browser lifetime regressions."""

import asyncio
import importlib
import json
import threading
import unittest.mock as mock

import pytest

import zhongling.codex_backend as backend
import zhongling.daemon as daemon
import zhongling.codex_handoff as handoff; importlib.reload(handoff)


SID = '01234567-89ab-cdef-0123-456789abcdef'
OTHER = '11234567-89ab-cdef-0123-456789abcdef'
CONFLICT = f'Codex RPC Error: thread {SID} already has an active writer'


@pytest.fixture
def client():
    """
    Build a managed worker without reading any real threads.

    :return: CodexSwarmBackend, backend with simulated transport
    """
    # Keep the store and app-server entirely in memory.
    record = backend.ManagedRecord(work_id=SID, source_type='codex', title='A')
    store = mock.Mock()
    store.list_managed.return_value = [record]
    store.get.return_value = record
    manager = backend.CodexSwarmBackend(store)
    manager.ensure_started = mock.Mock()
    manager.is_alive = mock.Mock(return_value=True)
    manager._rpc_call = mock.Mock()
    return manager


@pytest.mark.parametrize('state', ['active', 'systemError', 'notLoaded', None])
def test_only_confirmed_idle_can_yield(state):
    """
    Reject active, missing and ambiguous desktop workers.

    :param state: str, reported status type, e.g. 'active'

    :return: None
    """
    # No destructive RPC is permitted even on a failed status check.
    link = handoff.DesktopConnection(None)
    thread = {'id': SID, 'status': {'type': state}}
    link._call = mock.Mock(return_value={'thread': thread})
    outcome = link.release(SID)
    assert outcome != 'released'
    if state == 'active':
        assert outcome == 'busy'
    link._call.assert_called_once_with('thread/read', SID)


def test_start_ack_before_active_and_private_replies():
    """
    Protect the gap between a turn request and its active notification.

    :return: None
    """
    # An accepted turn is still busy when thread/read momentarily says idle.
    link = handoff.DesktopConnection(None)
    idle = {'id': SID, 'status': {'type': 'idle'}}
    replies = [{'thread': idle}, {'status': 'unsubscribed'}]
    link._call = mock.Mock(side_effect=replies)
    msg = {'id': 1, 'method': 'turn/start', 'params': {'threadId': SID}}
    link._remember_start(json.dumps(msg))
    assert link.release(SID) == 'busy'
    ack = b'{"id":1,"result":{"turn":{"id":"one","status":"inProgress"}}}'
    assert not link.consume_reply(ack)
    assert link.release(SID) == 'busy'
    link._call.assert_not_called()

    # Preserve the desktop's original messages, even after a private timeout.
    params = {'threadId': SID, 'turn': {'id': 'one'}}
    completed = {'method': 'turn/completed', 'params': params}
    line = json.dumps(completed).encode()
    assert not link.consume_reply(line)
    assert link.release(SID) == 'released'
    assert link._call.call_args_list == [
        mock.call('thread/read', SID),
        mock.call('thread/unsubscribe', SID),
    ]
    late = {'id': link.prefix + 'expired', 'result': {}}
    assert link.consume_reply(json.dumps(late).encode())
    assert not link.consume_reply(b'{"id":"normal","result":{}}')


def test_first_desktop_send_after_handoff():
    """
    Reload only the yielded desktop thread before forwarding its original turn.

    :return: None
    """
    # The desktop leaves the old conversation visible after unsubscribe.
    proc = mock.Mock()
    link = handoff.DesktopConnection(proc)
    idle = {'id': SID, 'status': {'type': 'idle'}}
    released = {'status': 'unsubscribed'}
    replies = [{'thread': idle}, released, {'thread': idle}]
    link._call = mock.Mock(side_effect=replies)
    assert link.release(SID) == 'released'

    # Only one resume is needed, even with a second input waiting for an ACK.
    other = {'id': 1, 'method': 'turn/start', 'params': {'threadId': OTHER}}
    first = {'id': 2, 'method': 'turn/start', 'params': {'threadId': SID}}
    second = dict(first, id=3)
    messages = [other, first, second]
    lines = [json.dumps(msg).encode() + b'\n' for msg in messages]
    stream = mock.MagicMock()
    stream.__enter__.return_value = iter(lines)
    with mock.patch('builtins.open', return_value=stream):
        link.forward_input()

    # Check the exact bytes and the single private call for the correct ID.
    assert proc.stdin.write.call_args_list == [mock.call(line) for line in lines]
    assert link._call.call_args_list == [
        mock.call('thread/read', SID),
        mock.call('thread/unsubscribe', SID),
        mock.call('thread/resume', SID),
    ]
    assert SID not in link.yielded


def test_explicit_desktop_resume_clears_handoff():
    """
    Respect a successful desktop resume and keep failed resumes recoverable.

    :return: None
    """
    # A rejected request while the web writer is active must remain recoverable.
    link = handoff.DesktopConnection(None)
    link.yielded.add(SID)
    message = {'id': 1, 'method': 'thread/resume', 'params': {'threadId': SID}}
    line = json.dumps(message)
    link._remember_start(line)
    assert not link.consume_reply(b'{"id":1,"error":{"code":-32600}}')
    assert SID in link.yielded

    # An explicit desktop resume makes the next turn a normal pass-through.
    link._remember_start(line)
    reply = {'id': 1, 'result': {'thread': {'id': SID}}}
    assert not link.consume_reply(json.dumps(reply).encode())
    assert SID not in link.yielded
    message.update(id=2, method='turn/start')
    link._remember_start(json.dumps(message))
    assert link.starting == {2: SID}


def test_retry_only_the_same_wake(client, monkeypatch):
    """
    Retry a delayed unload exactly on the original thread.

    :param client: CodexSwarmBackend, simulated service, e.g. client
    :param monkeypatch: MonkeyPatch, isolated overrides, e.g. pytest.MonkeyPatch()

    :return: None
    """
    # The old history was loaded before the desktop appended another turn.
    release = mock.Mock(return_value='released')
    monkeypatch.setattr(handoff, 'request_release', release)
    worker = client._workers[SID]
    worker.history_loaded = True
    conflict = RuntimeError(CONFLICT)
    item = {'type': 'agentMessage', 'text': 'new message'}
    thread = {'id': SID, 'turns': [{'items': [item]}]}
    client._rpc_call.side_effect = [conflict, conflict, {'thread': thread}]
    assert client.wake_worker(SID).connected
    assert worker.messages[-1].text == 'new message'
    release.assert_called_once_with(SID)
    assert len(client._rpc_call.call_args_list) == 3
    for call in client._rpc_call.call_args_list:
        assert call.args[0] == 'thread/resume'
        assert call.args[1]['threadId'] == SID


def test_implicit_sends_and_other_failures_never_request_release(client, monkeypatch):
    """
    Restrict the handoff request to explicit, matching conflicts.

    :param client: CodexSwarmBackend, simulated service, e.g. client
    :param monkeypatch: MonkeyPatch, isolated overrides, e.g. pytest.MonkeyPatch()

    :return: None
    """
    # Background prompts, unrelated IDs and auth errors must leave Codex alone.
    release = mock.Mock()
    monkeypatch.setattr(handoff, 'request_release', release)
    client._rpc_call.side_effect = RuntimeError(CONFLICT)
    with pytest.raises(RuntimeError):
        client._ensure_worker_connected(SID)
    for detail in ('auth failed', CONFLICT.replace(SID, OTHER)):
        client._rpc_call.side_effect = RuntimeError(detail)
        with pytest.raises(RuntimeError):
            client.wake_worker(SID)
    release.assert_not_called()


def test_busy_wake_returns_conflict_and_stays_asleep(client, monkeypatch):
    """
    Report a nonfatal busy error and preserve the managed record.

    :param client: CodexSwarmBackend, simulated service, e.g. client
    :param monkeypatch: MonkeyPatch, isolated overrides, e.g. pytest.MonkeyPatch()

    :return: None
    """
    # In particular, a denied wake must not patch user_stage to active.
    runtime = mock.Mock()
    runtime.store = client._store
    runtime.backend_for.return_value = client
    monkeypatch.setattr(daemon, 'daemon_runtime', runtime)
    monkeypatch.setattr(handoff, 'request_release', mock.Mock(return_value='busy'))
    client._rpc_call.side_effect = RuntimeError(CONFLICT)
    with pytest.raises(daemon.HTTPException) as error:
        asyncio.run(daemon.wake_managed(SID))
    assert error.value.status_code == 409
    assert '正在执行' in error.value.detail
    assert client.get_worker_state(SID).status == 'hibernated'
    client._rpc_call.assert_called_once()
    runtime.store.patch_record.assert_not_called()


def test_release_waits_for_idle_and_retries_failures(client):
    """
    Protect jobs and permissions while yielding idle writers.

    :param client: CodexSwarmBackend, simulated service, e.g. client

    :return: None
    """
    # Running sessions and outstanding approvals remain available to the user.
    token = threading.Event()
    worker = client._workers[SID]
    worker.connected = True
    for state in ('running', 'waiting_permission'):
        worker.status = state
        assert client.release_idle_workers(token)
    client._rpc_call.assert_not_called()

    # Do not report success until the owner confirms the unsubscribe.
    worker.status = 'idle'
    client._rpc_call.side_effect = [TimeoutError(), {'status': 'unsubscribed'}]
    assert client.release_idle_workers(token)
    assert worker.connected
    assert not client.release_idle_workers(token)
    assert not worker.connected and worker.status == 'hibernated'
    assert not client._transitions
    for call in client._rpc_call.call_args_list:
        assert call.args == ('thread/unsubscribe', {'threadId': SID})


def test_page_lifetime_and_reconnect(monkeypatch):
    """
    Count real dashboard streams and cancel a handback during refresh.

    :param monkeypatch: MonkeyPatch, isolated overrides, e.g. pytest.MonkeyPatch()

    :return: None
    """
    # Only the last tab may initiate a batch. No real HTTP port is opened.
    runtime = daemon.DaemonRuntime.__new__(daemon.DaemonRuntime)
    runtime._dashboards = 0
    runtime._away = None
    runtime._return_task = None
    runtime.shutting_down = False
    runtime.subscribers = set()
    runtime.build_snapshot = mock.Mock()
    runtime.build_snapshot.return_value.model_dump.return_value = {}
    runtime.codex = mock.Mock()
    runtime.codex.release_idle_workers.return_value = False
    monkeypatch.setattr(daemon, 'daemon_runtime', runtime)
    monkeypatch.setattr(daemon, 'DASHBOARD_GRACE_SECONDS', 0.01)

    async def exercise():
        """
        Drain two real SSE response generators and simulate a refresh.

        :return: None
        """
        # A monitoring stream must not prevent the last page from leaving.
        streams = []
        for dashboard in (True, True, False):
            response = await daemon.sse_events(None, dashboard)
            stream = response.body_iterator
            await anext(stream)
            streams.append(stream)
        assert runtime._dashboards == 2
        await streams[0].aclose()
        assert runtime._return_task is None
        await streams[1].aclose()
        runtime.dashboard_opened()
        await runtime._return_task
        runtime.codex.release_idle_workers.assert_not_called()

        # The replacement page is now the final dashboard.
        runtime.dashboard_closed()
        await runtime._return_task
        runtime.codex.release_idle_workers.assert_called_once()
        await streams[2].aclose()
        assert not runtime.subscribers

    asyncio.run(exercise())


def test_restart_does_not_reclaim_codex(monkeypatch):
    """
    Leave returned Codex sessions available to the desktop after a restart.

    :param monkeypatch: MonkeyPatch, isolated overrides, e.g. pytest.MonkeyPatch()

    :return: None
    """
    # Old snapshots may still include IDs owned by the desktop.
    runtime = daemon.DaemonRuntime.__new__(daemon.DaemonRuntime)
    runtime.opencode = mock.Mock()
    runtime._restore_task = None
    runtime.load_awake_snapshot = mock.Mock(return_value=[SID])
    runtime.is_codex = mock.Mock(return_value=True)
    monkeypatch.setenv('SWARMUNITY_AUTO_WAKE', '1')
    asyncio.run(runtime.start())
    assert runtime._restore_task is None


def test_shutdown_closes_only_our_stdio_and_prevents_restart(client):
    """
    Close stdin before waiting and refuse late restarts.

    :param client: CodexSwarmBackend, simulated service, e.g. client

    :return: None
    """
    # The native server inherits the pipe through the npm CLI.
    proc = mock.Mock()
    proc.poll.return_value = 0
    client._proc = proc
    client._workers[SID].connected = True
    client.shutdown()
    proc.stdin.close.assert_called_once()
    proc.wait.assert_called_once()
    proc.terminate.assert_not_called()
    assert not client._workers[SID].connected
    with pytest.raises(RuntimeError):
        backend.CodexSwarmBackend.ensure_started(client)
