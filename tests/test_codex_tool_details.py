"""Regression checks for live and restored tool descriptions."""

import asyncio
import json
import unittest.mock as mock

import pytest

import zhongling.codex_backend as backend
import zhongling.daemon as daemon


def test_tool_details_are_scoped_and_not_broadcast(monkeypatch):
    """
    Keep complete commands available separately from public event payloads.

    :param monkeypatch: MonkeyPatch, test overrides, e.g. pytest.MonkeyPatch()

    :return: None
    """
    # Create two isolated sessions without connecting to a real app-server.
    store = mock.Mock()
    record = backend.ManagedRecord(work_id='a', source_type='codex')
    other = backend.ManagedRecord(work_id='b', source_type='codex')
    store.list_managed.return_value = [record, other]
    client = backend.CodexSwarmBackend(store)
    runtime = mock.Mock(codex=client)
    runtime.is_codex.return_value = True
    monkeypatch.setattr(daemon, 'daemon_runtime', runtime)

    # The same preview can belong to two different commands.
    prefix = 'python ' + 'x' * 250 + '\n'
    base = {'threadId': 'a', 'turnId': 't'}
    start = {'threadId': 'a', 'turn': {'id': 't'}}
    client._handle_notification('turn/started', start)
    for call_id in ('first', 'second'):
        command = prefix + 'end-' + call_id
        item = {'type': 'commandExecution', 'id': call_id, 'command': command}
        client._handle_notification('item/started', dict(base, item=item))

    # A later status-only event must still refer to the original full command.
    item = {'type': 'commandExecution', 'id': 'first'}
    client._handle_notification('item/completed', dict(base, item=item))
    state = client.get_worker_state('a')
    assert state.status_tool_id == 'first'
    assert len(state.streaming_message.tools) == 2
    assert state.streaming_message.tools[0]['has_detail']
    assert 'end-first' not in state.model_dump_json()
    assert 'tool_details' not in state.streaming_message.model_dump()

    # Only the requested session can return the full text.
    response = asyncio.run(daemon.get_managed_tool_detail('a', 'first'))
    payload = json.loads(response.body)
    assert payload['text'] == '执行命令: ' + prefix + 'end-first'
    assert response.headers['cache-control'] == 'no-store'
    with pytest.raises(daemon.HTTPException) as error:
        asyncio.run(daemon.get_managed_tool_detail('b', 'first'))
    assert error.value.status_code == 404

    # A completion between the click and request must not lose the details.
    store.get.return_value = record
    end = {'threadId': 'a', 'turn': {'id': 't', 'status': 'completed'}}
    client._handle_notification('turn/completed', end)
    assert client.get_tool_detail('a', 'second').endswith('end-second')
    assert client.get_worker_state('a').status_tool_id is None
    assert 'end-second' not in client.get_messages('a')[-1].model_dump_json()


def test_history_preserves_command_and_short_queries():
    """
    Rebuild expandable tool data without growing the historical previews.

    :return: None
    """
    # Keep the original command as text, including newlines and markup.
    command = 'echo ' + 'a' * 2048 + '\n<literal>'
    items = [
        {'type': 'commandExecution', 'id': 'long', 'command': command},
        {'type': 'webSearch', 'id': 'short', 'query': 'Swarmunity'},
    ]
    messages = backend._turns_to_messages([{'items': items}])
    message = messages[0]
    assert message.tool_details == {'long': '执行命令: ' + command}
    assert message.tools[0]['title'].endswith('…')
    assert message.tools[1]['title'] == '搜索: Swarmunity'
    assert not message.tools[1].get('has_detail')
    assert '<literal>' not in message.model_dump_json()
