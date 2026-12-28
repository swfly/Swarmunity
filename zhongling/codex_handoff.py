#!/usr/bin/python3.11 -I
"""
Cooperate with the Linux Codex desktop via its original stdio connection.

This file also runs as an optional standalone CODEX_CLI_PATH launcher. The
private socket accepts one canonical thread UUID and returns a status only.
"""

import concurrent.futures as futures
import hashlib
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import uuid


UNLOAD_CONFIG = 'thread_unload_delay_secs=0'
RELEASED = ('unsubscribed', 'notSubscribed', 'notLoaded')


def _address():
    """
    Scope the Linux abstract socket to this account and Codex home.

    :return: str, kernel-managed socket address
    """
    # No socket file remains behind after desktop exit or a crash.
    home = os.environ.get('CODEX_HOME') or os.path.expanduser('~/.codex')
    path = os.path.realpath(home)
    key = hashlib.sha256(os.fsencode(path)).hexdigest()[:24]
    return f'\0swarmunity.codex.v1.{os.getuid()}.{key}'


def _same_user(peer):
    """
    Authenticate the other end of a local connection.

    :param peer: socket.socket, connected Unix socket, e.g. client

    :return: bool, whether both processes have the same effective UID
    """
    # Check the kernel's credentials before sending or reading a thread ID.
    raw = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    _, uid, _ = struct.unpack('3i', raw)
    return uid == os.geteuid()


def request_release(thread_id):
    """
    Ask the desktop to release one idle thread.

    :param thread_id: str, ID, e.g. '01234567-89ab-cdef-0123-456789abcdef'

    :return: str, release outcome without any chat content
    """
    # Other platforms and older launches continue using ordinary resume.
    if sys.platform != 'linux':
        return 'unavailable'

    # One packet in each direction. Do not retry a timed out operation.
    try:
        if str(uuid.UUID(thread_id)) != thread_id:
            return 'invalid'

        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
            peer.settimeout(5)
            peer.connect(_address())
            if not _same_user(peer):
                return 'unavailable'

            peer.sendall(thread_id.encode('ascii'))
            return peer.recv(32).decode('ascii')
    except (OSError, ValueError):
        return 'unavailable'


class DesktopConnection:
    """Forward the desktop protocol and privately correlate handoff RPCs."""

    def __init__(self, proc):
        """
        Attach to a newly launched stdio app-server.

        :param proc: subprocess.Popen, original Codex child, e.g. server

        :return: None
        """
        # Random per-launch IDs keep desktop responses separate, even on timeout.
        self.proc = proc
        self.prefix = f'swarmunity-{uuid.uuid4().hex}-'
        self.marker = self.prefix.encode('ascii')
        self.write_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.pending = {}
        self.starting = {}
        self.accepted = {}
        self.yielded = set()

    def _call(self, method, thread_id):
        """
        Use the owning connection while desktop writes are paused.

        :param method: str, protocol operation, e.g. 'thread/read'
        :param thread_id: str, thread being checked, e.g. '01234567-89ab-cdef-0123-456789abcdef'

        :return: dict, private response or an empty mapping on RPC failure
        """
        # The reader handles private replies while forwarding notifications.
        key = self.prefix + uuid.uuid4().hex
        params = {'threadId': thread_id}
        msg = {'id': key, 'method': method, 'params': params}
        data = json.dumps(msg).encode('ascii') + b'\n'
        reply = futures.Future()
        with self.state_lock:
            self.pending[key] = reply

        # A late response still belongs to us and must never reach Electron.
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()

            # Reopening a saved thread can take longer than an idle check.
            timeout = 10 if method == 'thread/resume' else 1.8
            return reply.result(timeout=timeout)
        finally:
            with self.state_lock:
                self.pending.pop(key, None)

    def release(self, thread_id):
        """
        Check the owner and unsubscribe only a confirmed idle thread.

        :param thread_id: str, ID, e.g. '01234567-89ab-cdef-0123-456789abcdef'

        :return: str, released, busy, missing or unavailable
        """
        # Block new turn submissions across the check and unsubscribe pair.
        if not self.write_lock.acquire(timeout=0.3):
            return 'unavailable'

        try:
            with self.state_lock:
                if thread_id in self.starting.values() or thread_id in self.accepted:
                    return 'busy'

            # The requesting backend cannot see the owner's active flags.
            result = self._call('thread/read', thread_id)
            thread = result.get('thread') or {}
            if thread.get('id') != thread_id:
                return 'unavailable'

            status = thread.get('status') or {}
            if status.get('type') == 'active' or status.get('activeFlags'):
                return 'busy'
            if status.get('type') == 'notLoaded':
                return 'missing'
            if status.get('type') != 'idle':
                return 'unavailable'

            # Unsubscribe never interrupts, archives or rewrites the thread.
            result = self._call('thread/unsubscribe', thread_id)
            if result.get('status') in RELEASED:
                # Electron can keep the unloaded conversation open on screen.
                with self.state_lock:
                    self.yielded.add(thread_id)
                return 'released'
            return 'unavailable'
        except (OSError, ValueError, TimeoutError):
            return 'unavailable'
        finally:
            self.write_lock.release()

    def serve(self, listener):
        """
        Accept only same-user requests for a single UUID.

        :param listener: socket.socket, local endpoint, e.g. server_socket

        :return: None
        """
        # Serial handling bounds the memory and number of injected requests.
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return

            with client:
                try:
                    client.settimeout(0.5)
                    if not _same_user(client):
                        continue

                    raw = client.recv(37).decode('ascii')
                    if len(raw) != 36 or str(uuid.UUID(raw)) != raw:
                        continue

                    status = self.release(raw)
                    client.sendall(status.encode('ascii'))
                except (OSError, ValueError):
                    continue

    def forward_input(self):
        """
        Pass complete desktop lines to the original child until EOF.

        :return: None
        """
        # Keep large JSON lines intact. A private buffer avoids shutdown races.
        try:
            with open(0, 'rb', closefd=False) as source:
                for line in source:
                    with self.write_lock:
                        if b'"threadId"' in line:
                            self._remember_start(line)

                        self.proc.stdin.write(line)
                        self.proc.stdin.flush()
        except (OSError, ValueError):
            pass
        finally:
            with self.write_lock:
                self.proc.stdin.close()

    def _remember_start(self, line):
        """
        Guard new turns and restore a yielded thread before its first send.

        :param line: bytes, desktop JSON line, e.g. b'{"id":1}'

        :return: None
        """
        # Ignore unrelated RPCs, including replies to server requests.
        try:
            msg = json.loads(line)
        except ValueError:
            return

        if not isinstance(msg, dict) or 'id' not in msg:
            return
        method = msg.get('method')
        methods = (
            'turn/start', 'turn/steer', 'thread/compact/start', 'review/start',
            'thread/resume',
        )
        if method not in methods:
            return

        # Protect only the affected thread while a start is pending.
        params = msg.get('params') or {}
        thread_id = params.get('threadId')
        if not thread_id:
            return

        with self.state_lock:
            yielded = thread_id in self.yielded
            if method == 'thread/resume' and not yielded:
                return
            self.starting[msg['id']] = thread_id

        # The input writer is serialized. Leave the reader free to finish resume.
        # Always forward the original turn exactly once, including on RPC timeout.
        if yielded and method == 'turn/start':
            try:
                result = self._call('thread/resume', thread_id)
            except TimeoutError:
                return

            # Clear before the next input line, even if the turn ACK is delayed.
            thread = result.get('thread') or {}
            if thread.get('id') == thread_id:
                with self.state_lock:
                    self.yielded.discard(thread_id)

    def consume_reply(self, line):
        """
        Deliver private replies and let all other traffic pass through.

        :param line: bytes, server JSON line, e.g. b'{"id":1,"result":{}}'

        :return: bool, whether this is a private RPC response
        """
        # Skip parsing streamed messages and large histories in normal use.
        completion = b'"turn/completed"' in line or b'"thread/closed"' in line
        if not completion and not self.starting and self.marker not in line:
            return False

        try:
            msg = json.loads(line)
        except ValueError:
            return False
        if not isinstance(msg, dict):
            return False

        # A successful turn/start can precede the first active status event.
        method = msg.get('method')
        if method in ('turn/completed', 'thread/closed'):
            params = msg.get('params') or {}
            tid = params.get('threadId')
            turn = params.get('turn') or {}
            with self.state_lock:
                if method == 'thread/closed' or self.accepted.get(tid) == turn.get('id'):
                    self.accepted.pop(tid, None)
        if method:
            return False

        # User-facing responses keep their original bytes and request IDs.
        key = msg.get('id')
        with self.state_lock:
            tid = self.starting.pop(key, None)
            if tid and msg.get('result'):
                # Keep the marker after a failed resume or rejected first send.
                result = msg['result']
                thread = result.get('thread') or {}
                turn = result.get('turn') or {}
                if thread.get('id') == tid or turn.get('id'):
                    self.yielded.discard(tid)

                if turn.get('id') and turn.get('status') == 'inProgress':
                    self.accepted[tid] = turn['id']

            if not isinstance(key, str) or not key.startswith(self.prefix):
                return False

            reply = self.pending.pop(key, None)
            if reply is not None:
                reply.set_result(msg.get('result') or {})
            return True


def _stdio_server(args):
    """
    Select direct app-server launches, excluding other CLI subcommands.

    :param args: list, original CLI arguments, e.g. ['app-server', '--stdio']

    :return: bool, whether a stdio transport is in use
    """
    # Preserve the desktop's command-line feature switches.
    pos = 0
    while pos < len(args) and args[pos] in ('-c', '--config', '--enable', '--disable'):
        pos += 2
    if args[pos:pos + 1] != ['app-server']:
        return False

    # Pass non-stdio transports and code generation straight through.
    rest = args[pos + 1:]
    for index, value in enumerate(rest):
        if value in ('--help', '-h', '--version', 'generate-ts', 'generate-json-schema'):
            return False
        if value == '--listen' and rest[index + 1:index + 2] != ['stdio://']:
            return False
        if value.startswith('--listen=') and value != '--listen=stdio://':
            return False
    return True


def main():
    """
    Run the original binary with the optional Linux desktop integration.

    :return: int, child's exit code
    """
    # Avoid recursion when Codex itself launches a CLI or plugin subprocess.
    binary = os.environ.pop('SWARMUNITY_CODEX_REAL')
    os.environ['CODEX_CLI_PATH'] = binary
    args = sys.argv[1:]
    if sys.platform != 'linux' or not _stdio_server(args):
        os.execv(binary, [binary, *args])

    # If the endpoint is unavailable, preserve ordinary desktop startup.
    try:
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        listener.bind(_address())
        listener.listen(4)
    except OSError:
        os.execv(binary, [binary, *args])

    # Keep stderr, environment and cwd unchanged. Only the child owns sessions.
    cmd = [binary, '-c', UNLOAD_CONFIG, *args]
    pipe = subprocess.PIPE
    proc = subprocess.Popen(cmd, stdin=pipe, stdout=pipe)
    link = DesktopConnection(proc)
    reader = threading.Thread(target=link.forward_input, daemon=True)
    server = threading.Thread(target=link.serve, args=(listener,), daemon=True)
    signal.signal(signal.SIGTERM, lambda *_: proc.terminate())
    reader.start()
    server.start()

    # Forward notifications, server requests and unrelated replies unchanged.
    try:
        for line in proc.stdout:
            if not link.consume_reply(line):
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
    except BrokenPipeError:
        proc.terminate()
    finally:
        listener.close()
        proc.stdout.close()
    return proc.wait()


if __name__ == '__main__':
    sys.exit(main())
