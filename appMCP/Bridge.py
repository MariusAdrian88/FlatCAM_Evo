"""The stdio MCP server that an AI client starts. It hands the tool calls to the MCP server in FlatCAM.

This module imports only the standard library: it must start fast and answer while FlatCAM is closed.
"""
import glob
import http.client
import json
import os
import queue
import secrets
import select
import sys
import threading

from appMCP import Menu

PROTOCOL_VERSIONS = ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25')
# the server drops a request above 1 MiB without an answer
MAX_BODY = 1000000

NOT_RUNNING = ('FlatCAM MCP is not running. Ask the user to open FlatCAM and press Start MCP in Plugins > '
               'Automation. Call this tool again only after the user says that it runs.')
IN_USE = 'FlatCAM is in use by %s. Try again in 1 minute, or ask the user to disconnect it.'
DISCONNECTED = 'The user disconnected this client in FlatCAM.'
LOST = ('FlatCAM closed the connection during the call, so the call can be done or not done. '
        'Call flatcam_status and check before you call it again.')
TOO_LARGE = 'The call is too large. Send less data in one call.'


class _Refused(Exception):
    """The text for the model in place of a result."""


class _NotSent(Exception):
    """The server did not get the complete request, so it is safe to send it again."""


class _Lost(Exception):
    pass


class _Cancelled(Exception):
    pass


def _process(pid):
    """A value that stays the same while the process runs, None when it does not run."""
    if sys.platform != 'win32':
        try:
            os.kill(pid, 0)
        except PermissionError:
            return True
        except (OSError, OverflowError):
            return None
        return True
    # os.kill(pid, 0) can stop the process on Windows
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    handle = kernel.OpenProcess(0x00101000, False, pid)
    if not handle:
        # access denied: it runs
        return True if ctypes.get_last_error() == 5 else None
    try:
        if kernel.WaitForSingleObject(handle, 0) != 0x102:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            return True
        return times[0].dwHighDateTime, times[0].dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def _session_files(folder):
    """The session files of the running FlatCAM processes."""
    found = []
    for path in glob.glob(os.path.join(glob.escape(folder), 'session-*.json')):
        try:
            with open(path, encoding='utf-8') as file:
                data = json.loads(file.read(65536))
            token, instance = data['token'], data['instance']
            if not (type(data['port']) is int and 0 < data['port'] < 65536 and type(data['pid']) is int and
                    0 < data['pid'] < 2 ** 31 and isinstance(token, str) and isinstance(instance, str) and
                    (token + instance).isascii() and (token + instance).isprintable()):
                continue
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            continue
        if _process(data['pid']) is not None:
            found.append(data)
    return found


def _age(data):
    started = data.get('started')
    return (started if isinstance(started, (int, float)) else 0), str(started)


def _post(port, headers, body=None, method='POST', cancel=None, timeout=None):
    """One HTTP request on its own connection. A set `cancel` closes the connection."""
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    try:
        try:
            connection.connect()
            if cancel is not None and cancel.is_set():
                raise _Cancelled
            connection.request(method, '/mcp', body, headers)
        except OSError:
            # also safe to repeat after a part was sent: the server never runs a body shorter than its Content-Length
            raise _NotSent from None
        try:
            waited = 0
            while not select.select([connection.sock], [], [], 0.05)[0]:
                waited += 0.05
                if cancel is not None and cancel.is_set():
                    raise _Cancelled
                if timeout is not None and waited >= timeout:
                    raise _Lost
            connection.sock.settimeout(30)
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        except (OSError, http.client.HTTPException):
            raise _Lost from None
    finally:
        connection.close()


class _FlatCAM:
    """The connection to one FlatCAM process."""

    def __init__(self, session_dir):
        self.session_dir = session_dir
        self.bridge_id = secrets.token_hex(16)
        self.client_info = dict(name='MCP client', version='1')
        self.lock = threading.Lock()
        self.session = None
        # (instance, pid, process value) of the connected process
        self.home = None
        # the instance that the AI accepted
        self.accepted = None
        self.count = 0
        self.closing = False

    def target(self):
        """The session file to use, or None."""
        files = _session_files(self.session_dir)
        if self.home is not None:
            instance, pid, process = self.home
            for data in files:
                if data['instance'] == instance:
                    return data
            # its server is stopped: stay with this process while it runs
            if _process(pid) == process and not any(data['pid'] == pid for data in files):
                return None
        return max(files, key=_age, default=None)

    def headers(self, token, session=None):
        headers = {'Authorization': 'Bearer ' + token, 'X-FlatCAM-Bridge': self.bridge_id,
                   'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'}
        if self.accepted is not None:
            headers['X-FlatCAM-Instance'] = self.accepted
        if session is not None:
            headers['Mcp-Session-Id'] = session['id']
            headers['MCP-Protocol-Version'] = session['version']
        return headers

    def message(self, method, params, notification=False):
        message = dict(jsonrpc='2.0', method=method, params=params)
        if not notification:
            self.count += 1
            message['id'] = self.count
        return json.dumps(message).encode()

    @staticmethod
    def matches(session, target):
        return session is not None and all(session[key] == target[key] for key in ('instance', 'port', 'token'))

    def connect(self, target):
        session = self.session
        if self.matches(session, target):
            return session
        with self.lock:
            if self.matches(self.session, target):
                return self.session
            if self.closing:
                raise _Cancelled
            process = _process(target['pid'])
            body = self.message('initialize', dict(protocolVersion=PROTOCOL_VERSIONS[-1], capabilities={},
                                                   clientInfo=self.client_info))
            try:
                status, headers, reply = _post(target['port'], self.headers(target['token']), body, timeout=10)
                self.check(status, reply)
                session = dict(instance=target['instance'], port=target['port'], token=target['token'],
                               id=headers['Mcp-Session-Id'],
                               version=json.loads(reply)['result']['protocolVersion'])
                _post(session['port'], self.headers(session['token'], session),
                      self.message('notifications/initialized', {}, notification=True), timeout=10)
            except (_Lost, ValueError, KeyError, TypeError):
                raise _NotSent from None
            self.home = target['instance'], target['pid'], process
            if self.accepted is None:
                self.accepted = target['instance']
            self.session = session
            return session

    @staticmethod
    def check(status, reply):
        if status in (401, 404):
            raise _NotSent
        if status == 403:
            raise _Refused(DISCONNECTED)
        if status == 409:
            raise _Refused(IN_USE % (reply.decode('utf-8', 'replace').strip()[:100] or 'another client'))
        if status != 200:
            raise _Lost

    def call(self, params, cancel):
        """The `result` or `error` member of the answer to a tools/call."""
        for _attempt in range(2):
            target = self.target()
            if target is None:
                break
            session = None
            try:
                session = self.connect(target)
                body = self.message('tools/call', params)
                if len(body) > MAX_BODY:
                    raise _Refused(TOO_LARGE)
                status, headers, reply = _post(session['port'], self.headers(session['token'], session), body,
                                               cancel=cancel)
                self.check(status, reply)
                answer = json.loads(reply)
                answer = {key: answer[key] for key in ('result', 'error') if key in answer}
                if not answer:
                    raise _Lost
            except _NotSent:
                # a new connection for the next attempt, unless another call already made one
                if session is not None and self.session is session:
                    self.session = None
                continue
            except (_Lost, ValueError, TypeError):
                raise _Refused(LOST) from None
            if headers['X-FlatCAM-Accepted'] == '1':
                self.accepted = session['instance']
            return answer
        raise _Refused(NOT_RUNNING)

    def close(self):
        self.closing = True
        # wait for a connection that is being made, so that its place is released too
        locked = self.lock.acquire(timeout=5)
        try:
            session, self.session = self.session, None
            if session is not None and any(self.matches(session, data) for data in _session_files(self.session_dir)):
                _post(session['port'], self.headers(session['token'], session), method='DELETE', timeout=2)
        except (_NotSent, _Lost):
            pass
        finally:
            if locked:
                self.lock.release()


class _Bridge:
    def __init__(self, output, session_dir):
        self.output = output
        self.flatcam = _FlatCAM(session_dir)
        self.lines = queue.Queue()
        self.write_lock = threading.Lock()
        self.calls = {}
        self.broken = False

    def write(self, **message):
        data = (json.dumps(dict(jsonrpc='2.0', **message), separators=(',', ':')) + '\n').encode()
        with self.write_lock:
            if self.broken:
                return
            try:
                while data:
                    data = data[os.write(self.output, data):]
            except OSError:
                self.broken = True
                self.lines.put(None)

    def error(self, key, code, text):
        self.write(id=key, error=dict(code=code, message=text))

    def read(self, source):
        # os.read, not sys.stdin: a thread that waits in sys.stdin holds its lock at the exit
        parts = []
        try:
            while True:
                chunk = os.read(source, 65536)
                if not chunk:
                    break
                first, *rest = chunk.split(b'\n')
                parts.append(first)
                for piece in rest:
                    self.lines.put(b''.join(parts))
                    parts = [piece]
        except OSError:
            pass
        self.lines.put(None)

    def handle(self, line):
        if not line.strip():
            return
        try:
            request = json.loads(line.decode('utf-8-sig'))
        except (ValueError, RecursionError):
            return self.error(None, -32700, 'Parse error.')
        if not isinstance(request, dict) or not isinstance(request.get('method', ''), str):
            return self.error(None, -32600, 'Invalid request.')
        # an answer of the client; the bridge asks nothing
        if 'method' not in request:
            return
        method, params = request['method'], request.get('params', {})
        key = request.get('id')
        if 'id' not in request:
            if method == 'notifications/cancelled' and isinstance(params, dict) and \
                    isinstance(params.get('requestId'), (str, int)):
                cancel = self.calls.get(params['requestId'])
                if cancel is not None:
                    cancel.set()
            return
        if not isinstance(key, (str, int)):
            return self.error(None, -32600, 'Invalid request.')
        if not isinstance(params, dict):
            return self.error(key, -32602, 'params: expected an object.')
        if method == 'initialize':
            info = params.get('clientInfo')
            if isinstance(info, dict) and isinstance(info.get('name'), str) and info['name'].strip():
                self.flatcam.client_info = info
            version = params.get('protocolVersion')
            return self.write(id=key, result=dict(
                protocolVersion=version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
                capabilities={'tools': {}}, serverInfo=dict(name='FlatCAM', version='1'),
                instructions=Menu.INSTRUCTIONS))
        if method == 'ping':
            return self.write(id=key, result={})
        if method == 'tools/list':
            return self.write(id=key, result=dict(tools=Menu.catalog()))
        if method != 'tools/call':
            return self.error(key, -32601, 'Method not found.')
        # each call has its own thread and connection, so a machine stop never waits for another call
        cancel = self.calls[key] = threading.Event()
        threading.Thread(target=self.tool_call, args=(key, params, cancel), daemon=True).start()

    def tool_call(self, key, params, cancel):
        try:
            answer = self.flatcam.call(params, cancel)
        except _Refused as refused:
            answer = dict(result=dict(content=[dict(type='text', text=str(refused))], isError=True))
        except _Cancelled:
            answer = None
        except Exception:
            # no details: a text of an exception can have the token
            answer = dict(error=dict(code=-32603, message='Internal error in the FlatCAM bridge.'))
        if answer is not None and not cancel.is_set():
            self.write(id=key, **answer)
        if self.calls.get(key) is cancel:
            del self.calls[key]

    def run(self, source):
        threading.Thread(target=self.read, args=(source,), daemon=True).start()
        while not self.broken:
            line = self.lines.get()
            if line is None:
                break
            self.handle(line)
        self.flatcam.closing = True
        for cancel in list(self.calls.values()):
            cancel.set()
        self.flatcam.close()
        return 1 if self.broken else 0


def run(stdin, stdout, session_dir):
    """Serve the AI client until it closes stdin. The return value is the exit code."""
    # a windowed build has no sys.stdin and sys.stdout, but it has the pipes of the client
    source = 0 if stdin is None else stdin.fileno()
    output = 1 if stdout is None else stdout.fileno()
    if sys.platform == 'win32':
        import msvcrt
        msvcrt.setmode(source, os.O_BINARY)
        msvcrt.setmode(output, os.O_BINARY)
    return _Bridge(output, session_dir).run(source)
