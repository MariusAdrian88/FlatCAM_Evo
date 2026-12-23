"""MCP transports on one authenticated loopback listener: HTTP+SSE (2024-11-05) at /sse
and Streamable HTTP at /mcp. Qt owns sockets and dispatch."""
import base64
from concurrent.futures import Future
import json
import logging
import os
import re
import secrets
import tempfile
import time
import weakref

from PyQt6 import QtCore, QtNetwork

from appCommon import DataPath
from appMCP import Approvals, Menu, MenuRouter, Records
from appMCP.Bridge import DISCONNECTED, _process
from appMCP.Gerber import ArgumentError, Client, NoSession, UserEditing

PROTOCOL_VERSIONS = ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25')
HTTP_PROTOCOL_VERSIONS = ('2025-03-26', '2025-06-18', '2025-11-25')

log = logging.getLogger('base')
_servers = weakref.WeakSet()
INSTANCE = secrets.token_hex(16)  # the id of this FlatCAM process in its session file
_SESSION_NAME = re.compile(r'session-(\d+)(?:\.json|-.*\.tmp)\Z')


def _process_runs(pid):
    return 0 < pid < 2 ** 31 and _process(pid) is not None


def _on_local_drive(folder):
    if os.name != 'nt':
        return True
    import ctypes
    for resolve in (os.path.abspath, os.path.realpath):  # the second one follows a redirected folder
        drive = os.path.splitdrive(resolve(folder))[0]
        # removable, fixed or RAM drive
        if not drive.endswith(':') or ctypes.windll.kernel32.GetDriveTypeW(drive + '\\') not in (2, 3, 6):
            return False
    return True


def _remove_file(path):
    for _attempt in range(5):
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.01)  # on Windows a reader keeps the file for a moment
    log.warning('An MCP session file was not deleted: %s', path)


def stop_servers():
    """Stop each MCP server of this process. True when one was running."""
    running = False
    for server in list(_servers):
        try:
            running = server.listener.isListening() or running
            server.stop()
        except Exception:
            log.exception('The MCP server did not stop.')
    return running


def _close_in_fork_child():
    # A forked child (a pool process on Linux) has a copy of each socket, so the port stays open after close()
    for server in list(_servers):
        try:
            sockets = [server.listener, *server.sockets]
        except RuntimeError:
            continue
        for socket in sockets:
            try:
                os.close(int(socket.socketDescriptor()))
            except (OSError, RuntimeError):
                pass


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_close_in_fork_child)


def tool_result(result, units=None):
    """The MCP form of a result. With 'units' it is a result of a menu tool: short and as text only."""
    images = []
    if units is not None:
        result = MenuRouter.shorten(result, units)

    def encode(value):
        if isinstance(value, bytes):
            images.append(dict(type='image', mimeType='image/png', data=base64.b64encode(value).decode()))
            return {'image': len(images) - 1}
        raise ValueError('Unsupported result type.')

    text = json.dumps(result, default=encode, allow_nan=False, separators=(',', ':'))
    answer = dict(content=[dict(type='text', text=text), *images], isError=result.get('status') == 'error')
    if units is None:
        answer['structuredContent'] = json.loads(text)
    return answer


def _changed(result):
    """True or False if a shape edit says that it changed something, else None. For the call log."""
    objects = result.get('objects')
    parts = [result, *(objects.values() if isinstance(objects, dict) else ())]
    found = [part['changed'] for part in parts if isinstance(part, dict) and isinstance(part.get('changed'), bool)]
    return any(found) if found else None


class Server(QtCore.QObject):
    identity = QtCore.pyqtSignal(str)
    error = QtCore.pyqtSignal(str)
    stopped = QtCore.pyqtSignal()
    _stop_requested = QtCore.pyqtSignal()

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.listener = QtNetwork.QTcpServer(self)
        self.listener.newConnection.connect(self.accept)
        self.sockets = set()
        self.stream = self.client = self.pending = None
        self.port = 0
        self.token = ''
        self.url = self.streamable_url = ''
        self.path = None
        self.session_file = None  # None while running: the file was not written
        self.initialized = self.ready = False
        self.last_tools = None
        self.transport = None
        self.protocol_version = None
        self.http_session_id = None
        self.http_stream = None
        self._http_posts = {}
        self._http_session_reply = False
        # seconds without a call: then another client can take the place, or the server releases it
        self.takeover_timeout = 60.0
        self.http_idle_timeout = 600.0
        self._http_last_active = 0.0
        # the client that has the place: its bridge id (None without a bridge) and its name
        self.bridge_id = None
        self.client_name = ''
        self.refused = set()  # the bridge ids that the user disconnected
        self.refused_names = set()  # the same for the clients without a bridge: their names
        # Optional record of the tool calls: sizes and results, never arguments or the token.
        self.call_log = os.environ.get('FLATCAM_MCP_LOG')
        self._call = None
        self.announces_changes = False  # set by initialize
        self._http_idle_timer = QtCore.QTimer(self, interval=250)
        self._http_idle_timer.timeout.connect(self._check_http_idle)
        self._http_idle_timer.start()
        self.timer = QtCore.QTimer(self, interval=15)
        self.timer.timeout.connect(self.progress)
        # Local editor changes can happen without an MCP request.
        self.tools_timer = QtCore.QTimer(self, interval=200)
        self.tools_timer.timeout.connect(self.check_tools)
        QtCore.QCoreApplication.instance().aboutToQuit.connect(self.stop)
        self._stop_requested.connect(self.stop, QtCore.Qt.ConnectionType.QueuedConnection)
        _servers.add(self)

    def start(self, port=0):
        if port is None:
            port = 0
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ValueError('Port must be between 0 and 65535.')
        self.app.automation._thread()
        if self.listener.isListening():
            if port and port != self.port:
                raise RuntimeError('Server is already listening on port %d.' % self.port)
            return
        if not self.listener.listen(QtNetwork.QHostAddress.SpecialAddress.LocalHost, port):
            raise RuntimeError(self.listener.errorString())
        self.port = self.listener.serverPort()
        self.refused.clear()
        self.refused_names.clear()
        self.token = secrets.token_urlsafe(32)
        self.url = 'http://127.0.0.1:%d/sse' % self.port
        self.streamable_url = 'http://127.0.0.1:%d/mcp' % self.port
        self._write_session_file()

    def _write_session_file(self):
        """Tell the bridge of this user how to connect. Without the file only Direct HTTP works."""
        temporary = None
        try:
            folder = DataPath.mcp_session_dir()
            if not _on_local_drive(folder):
                log.warning('No MCP session file: its folder is not on a local drive.')
                return
            os.makedirs(folder, mode=0o700, exist_ok=True)
            if os.name != 'nt':
                os.chmod(folder, 0o700)
            for name in os.listdir(folder):
                found = _SESSION_NAME.match(name)
                if found and (int(found[1]) == os.getpid() or not _process_runs(int(found[1]))):
                    _remove_file(os.path.join(folder, name))
            # mkstemp makes the file with mode 0600
            handle, temporary = tempfile.mkstemp(prefix='session-%d-' % os.getpid(), suffix='.tmp', dir=folder)
            with os.fdopen(handle, 'w', encoding='utf-8') as stream:
                json.dump(dict(port=self.port, token=self.token, pid=os.getpid(), started=time.time(),
                               instance=INSTANCE), stream)
            path = os.path.join(folder, 'session-%d.json' % os.getpid())
            os.replace(temporary, path)
            self.session_file = path
        except Exception:
            log.warning('The MCP session file was not written.', exc_info=True)
            if temporary:
                _remove_file(temporary)

    def _remove_session_file(self):
        path, self.session_file = self.session_file, None
        if path:
            _remove_file(path)

    @property
    def connected(self):
        return self.client is not None

    def stop(self):
        """Close the port and release the client. It never raises; a failed part does not skip the others."""
        self._remove_session_file()  # first: it does not wait for the thread of the sockets
        if QtCore.QThread.currentThread() != self.thread():
            # the sockets belong to their thread: refuse each request now and close there, without a wait
            self.token = ''
            self._stop_requested.emit()
            return

        def attempt(part):
            try:
                part()
            except Exception:
                log.exception('A part of the MCP server did not stop.')

        listening = self.listener.isListening()
        attempt(self.listener.close)
        self.token = ''
        self.stream, self.path = None, None
        attempt(self._terminate_http)
        attempt(lambda: Approvals.forget(self.client))
        for socket in list(self.sockets):
            attempt(socket.abort)
        if self.client is not None:
            attempt(self._detach_client)
        if listening:
            self.stopped.emit()

    def disconnect_client(self, reason='user'):
        """
        Take the place from the client. 'user': the user does not want this client, so its bridge (without a bridge:
        its name) is refused until the next start and the folder grants of each bridge go. 'permission': the same
        bridge can connect again with its record.
        """
        # Immediate revocation without stopping the listener: dropping the
        # client closes it through the same path as a lost connection, so a
        # pending request dies and its external session is stopped/released.
        if reason == 'user' and self.client is not None:
            if self.bridge_id is not None:
                self.refused.add(self.bridge_id)
            elif self.client_name:
                self.refused_names.add(self.client_name)
            Approvals.forget(self.client)
        stream, self.stream = self.stream, None
        self.path = None
        if stream is not None:
            stream.abort()
        self._terminate_http()
        if self.client is not None:
            self._detach_client()

    def _detach_client(self):
        self.timer.stop()
        self.tools_timer.stop()
        self._log_dropped()
        self.pending = None
        client, self.client = self.client, None
        self.bridge_id, self.client_name = None, ''
        self.initialized = self.ready = False
        self.last_tools = None
        self.transport = None
        self.protocol_version = None
        if client is not None:
            try:
                client.close()
            except Exception as exc:
                log.exception('The MCP client did not close.')
                self.error.emit(str(exc))
            self.identity.emit('')

    def _terminate_http(self):
        stream, self.http_stream = self.http_stream, None
        posts = list(self._http_posts.values())
        self._http_posts.clear()
        self.http_session_id = None
        self._http_session_reply = False
        if stream is not None:
            stream.abort()
        for socket in posts:
            socket.abort()
        if self.transport == 'http':
            self._detach_client()

    def _touch_http(self):
        self._http_last_active = time.monotonic()

    def _idle_time(self):
        """Seconds without a call of a HTTP client that can be gone; 0 while it is connected or at work."""
        if self.http_session_id is None or self.http_stream is not None:
            return 0.0
        if self.pending or self._http_posts or (self.client is not None and self.client.busy()):
            self._touch_http()
            return 0.0
        return time.monotonic() - self._http_last_active

    def _release(self):
        """Take the place from a client that made no call for a long time."""
        if self.client is not None:
            try:
                self.client.roll_back()
            except Exception as exc:
                log.exception('The edit session of the MCP client was not rolled back.')
                self.error.emit(str(exc))
        self._terminate_http()

    def _check_http_idle(self):
        # A session whose client vanished without DELETE (no GET stream and
        # no request in flight) must not hold the sole-client slot forever.
        # An open GET stream or work of the client protects the session for as
        # long as it lasts; an open edit session only until this timeout.
        if self._idle_time() >= self.http_idle_timeout:
            self._release()

    def _taken(self):
        return self.transport is not None or self.stream is not None or \
            self.http_session_id is not None or self.client is not None

    def _refuse_taken(self, socket):
        self._respond(socket, b'409 Conflict', self.client_name.encode('utf-8', 'replace'),
                      b'text/plain; charset=utf-8')

    def _cancel_pending(self):
        # The response channel for the pending request is gone (or the
        # client cancelled it): abandon the client exactly like a lost
        # legacy stream. Detaching closes the client, which stops/releases
        # its external work for local recovery, and the HTTP session is
        # invalidated immediately instead of lingering half-connected.
        if not self.pending:
            return
        self._log_dropped()
        self.pending = None
        self.timer.stop()
        if self.transport == 'http':
            # Explicit cancellation still needs to abort the original POST.
            self._terminate_http()
        elif self.client is not None:
            try:
                self.client.close()
            except (ValueError, RuntimeError) as exc:
                self.error.emit(str(exc))

    def accept(self):
        socket = self.listener.nextPendingConnection()
        self.sockets.add(socket)
        socket.setReadBufferSize(1048577)
        socket.readyRead.connect(lambda: self.receive(socket))
        socket.disconnected.connect(lambda: self.drop(socket))
        timeout = QtCore.QTimer(socket, singleShot=True)
        timeout.timeout.connect(lambda: socket.abort() if socket is not self.stream and
                                socket is not self.http_stream and
                                socket not in self._http_posts.values() else None)
        timeout.start(10000)

    def drop(self, socket):
        self.sockets.discard(socket)
        socket.deleteLater()
        if socket is self.http_stream:
            # The GET stream is resumable: the session and client survive it,
            # but the idle clock starts now if the client never reconnects.
            self.http_stream = None
            self._touch_http()
            return
        lost = [key for key, post in self._http_posts.items() if post is socket]
        for key in lost:
            del self._http_posts[key]
        if lost:
            # A dropped POST abandons its client: cancel the work and
            # invalidate the session instead of leaving either half running.
            if self.transport == 'http' and self.pending and self.pending[0] in lost:
                self._cancel_pending()
            return
        if socket is self.stream:
            self.stream = None
            self.path = None
            self._detach_client()

    @staticmethod
    def _respond(socket, status, body=b'', content_type=None, headers=()):
        lines = [b'HTTP/1.1 ' + status, b'Connection: close']
        if content_type:
            lines.append(b'Content-Type: ' + content_type)
        for key, value in headers:
            lines.append(key.encode() + b': ' + value.encode())
        lines.append(b'Content-Length: %d' % len(body))
        socket.write(b'\r\n'.join(lines) + b'\r\n\r\n' + body)
        socket.disconnectFromHost()

    @classmethod
    def reply(cls, socket, status):
        cls._respond(socket, status)

    def receive(self, socket):
        if socket is self.stream or socket is self.http_stream or socket.bytesAvailable() > 1048576:
            socket.abort()
            return
        header, marker, body = bytes(socket.peek(socket.bytesAvailable())).partition(b'\r\n\r\n')
        if not marker:
            return
        try:
            line, *lines = header.decode('ascii').split('\r\n')
            method, path, version = line.split()
            headers = {}
            for line in lines:
                key, value = line.split(':', 1)
                key = key.strip().lower()
                if key in headers:
                    raise ValueError
                headers[key] = value.strip()
            if headers.get('host') != '127.0.0.1:%d' % self.port or \
                    'transfer-encoding' in headers or version != 'HTTP/1.1':
                raise ValueError
            if 'origin' in headers:
                if path == '/mcp':
                    return self.reply(socket, b'403 Forbidden')
                raise ValueError
            allowed = HTTP_PROTOCOL_VERSIONS if path == '/mcp' else PROTOCOL_VERSIONS
            if 'mcp-protocol-version' in headers and headers['mcp-protocol-version'] not in allowed:
                raise ValueError
            if not secrets.compare_digest(headers.get('authorization', ''), 'Bearer ' + self.token):
                return self._respond(socket, b'401 Unauthorized', headers=(('WWW-Authenticate', 'Bearer'),))
            length = int(headers.get('content-length', '0'))
            if len(body) < length:
                return
            if len(body) != length:
                raise ValueError
            socket.readAll()
            if method == 'GET' and path == '/sse' and not body:
                if self.stream or self.http_session_id is not None:
                    return self._refuse_taken(socket)
                self.stream = socket
                self.transport = 'sse'
                self.path = '/messages?session_id=' + secrets.token_hex(24)
                self.client = Client(self.app, Records.record())
                self.initialized = self.ready = False
                socket.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\n'
                             b'Connection: close\r\n\r\nevent: endpoint\ndata: ' + self.path.encode() + b'\n\n')
                return
            if path == '/mcp':
                return self._http_receive(socket, method, headers, body)
            if method != 'POST' or not self.stream or path != self.path:
                return self.reply(socket, b'404 Not Found')
            request = self._parse(body)
        except (ValueError, RecursionError):
            return self.reply(socket, b'400 Bad Request')
        self.reply(socket, b'202 Accepted')
        self.dispatch(request)

    @staticmethod
    def _parse(body):
        request = json.loads(body)
        # Reject non-JSON NaN/Infinity and floats that overflowed while decoding.
        json.dumps(request, allow_nan=False)
        if not isinstance(request, dict) or request.get('jsonrpc') != '2.0' or \
                not isinstance(request.get('method'), str) or not isinstance(request.get('params', {}), dict) or \
                ('id' in request and type(request['id']) not in (str, int)):
            raise ValueError
        return request

    def _session_matches(self, given):
        return given is not None and self.http_session_id is not None and \
            secrets.compare_digest(given, self.http_session_id)

    def _http_receive(self, socket, method, headers, body):
        session = headers.get('mcp-session-id')
        bridge = headers.get('x-flatcam-bridge', '')[:100] or None
        if method == 'DELETE' and bridge is not None and session is not None:
            # a bridge sends it only when its process ends, also after it lost the place or was disconnected
            Records.forget(bridge)
        if bridge in self.refused:
            return self._respond(socket, b'403 Forbidden', DISCONNECTED.encode(), b'text/plain; charset=utf-8')
        if method == 'GET':
            if body:
                return self.reply(socket, b'400 Bad Request')
            if session is None:
                return self.reply(socket, b'400 Bad Request')
            if not self._session_matches(session):
                return self.reply(socket, b'404 Not Found')
            if self.http_stream is not None and \
                    self.http_stream.state() == QtNetwork.QAbstractSocket.SocketState.ConnectedState:
                return self.reply(socket, b'409 Conflict')
            self._touch_http()
            self.http_stream = socket
            socket.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\n'
                         b'Connection: close\r\n\r\n')
            self.check_tools()
            return
        if method == 'DELETE':
            if body:
                return self.reply(socket, b'400 Bad Request')
            if session is None:
                return self.reply(socket, b'400 Bad Request')
            if not self._session_matches(session):
                return self.reply(socket, b'404 Not Found')
            self._terminate_http()
            return self.reply(socket, b'200 OK')
        if method != 'POST':
            return self.reply(socket, b'405 Method Not Allowed')
        try:
            request = self._parse(body)
        except (ValueError, RecursionError):
            return self.reply(socket, b'400 Bad Request')
        if request['method'] == 'initialize' and 'id' in request and session is None:
            info = request.get('params', {}).get('clientInfo')
            if not isinstance(info, dict) or not isinstance(info.get('name'), str) or not info['name'].strip():
                body = json.dumps(dict(jsonrpc='2.0', id=request['id'],
                                       error=dict(code=-32602, message='Expected client identity.'))).encode()
                return self._respond(socket, b'200 OK', body, b'application/json')
            if bridge is None and info['name'][:100] in self.refused_names:
                return self._respond(socket, b'403 Forbidden', DISCONNECTED.encode(), b'text/plain; charset=utf-8')
            if self._taken():
                if self._idle_time() < self.takeover_timeout or self.client.editing():
                    return self._refuse_taken(socket)
                self._release()
            self.http_session_id = secrets.token_hex(24)
            self.bridge_id = bridge
            self.client = Client(self.app, Records.record(bridge))
            self.client.bridge = bridge is not None
            self.initialized = self.ready = False
            self.last_tools = self.pending = None
            self.transport = 'http'
            self._touch_http()
        elif session is None:
            return self.reply(socket, b'400 Bad Request')
        elif not self._session_matches(session):
            return self.reply(socket, b'404 Not Found')
        else:
            self._touch_http()
        self.client.foreign = headers.get('x-flatcam-instance', INSTANCE) != INSTANCE
        if 'id' not in request:
            self.reply(socket, b'202 Accepted')
            self.dispatch(request)
            return
        self._http_session_reply = request['method'] == 'initialize'
        self._http_posts[request['id']] = socket
        self.dispatch(request)

    def send(self, key=None, **response):
        if self.transport == 'http':
            if key is not None:
                socket = self._http_posts.pop(key, None)
                if socket is None:
                    return
                headers = []
                if self._http_session_reply and self.http_session_id is not None:
                    headers.append(('Mcp-Session-Id', self.http_session_id))
                self._http_session_reply = False
                if self.client is not None and self.client.accepted_now:
                    self.client.accepted_now = False
                    headers.append(('X-FlatCAM-Accepted', '1'))
                body = json.dumps(dict(jsonrpc='2.0', id=key, **response), allow_nan=False).encode()
                self._respond(socket, b'200 OK', body, b'application/json', headers)
                self._touch_http()
                return
            if self.http_stream is not None:
                message = json.dumps(dict(jsonrpc='2.0', **response), allow_nan=False).encode()
                self.http_stream.write(b'event: message\ndata: ' + message + b'\n\n')
                self._touch_http()
            return
        if self.stream:
            if key is not None:
                response['id'] = key
            message = json.dumps(dict(jsonrpc='2.0', **response)).encode()
            self.stream.write(b'event: message\ndata: ' + message + b'\n\n')

    def check_tools(self):
        # Keep the last advertised catalog until GET reconnects or tools/list refreshes it.
        if self.transport == 'http' and self.http_stream is None:
            return
        if self.tools_timer.isActive() and self.client is not None:
            tools = self.client.tools
            if tools != self.last_tools:
                self.last_tools = tools
                if self.announces_changes:  # the panel can pick another list for a client of the menu
                    self.send(method='notifications/tools/list_changed')

    def dispatch(self, request):
        method = request['method']
        params = request.get('params', {})
        if 'id' not in request:
            if method == 'notifications/initialized' and self.initialized and not self.ready:
                self.ready = True
                self.last_tools = self.client.tools
                self.tools_timer.start()
            elif method == 'notifications/cancelled' and self.pending and params.get('requestId') == self.pending[0]:
                if self.transport == 'http':
                    self._cancel_pending()
                else:
                    self.stream.abort()
            return
        key = request['id']
        if method == 'initialize' and not self.initialized:
            info = params.get('clientInfo')
            if not isinstance(info, dict) or not isinstance(info.get('name'), str) or not info['name'].strip():
                return self.send(key, error=dict(code=-32602, message='Expected client identity.'))
            requested = params.get('protocolVersion')
            if self.transport == 'http':
                self.protocol_version = requested if requested in HTTP_PROTOCOL_VERSIONS else \
                    HTTP_PROTOCOL_VERSIONS[-1]
            else:
                self.protocol_version = requested if requested in PROTOCOL_VERSIONS else '2024-11-05'
            self.initialized = True
            self.client_name = info['name'][:100]
            self.identity.emit(self.client_name)
            menu = self.client.profile == 'menu'
            self.announces_changes = not menu  # the menu list never changes
            result = dict(protocolVersion=self.protocol_version,
                          capabilities={'tools': {'listChanged': True} if self.announces_changes else {}},
                          serverInfo=dict(name='FlatCAM', version='1'))
            if menu:
                result['instructions'] = Menu.INSTRUCTIONS
            return self.send(key, result=result)
        if method == 'ping':
            return self.send(key, result={})
        if not self.ready:
            return self.send(key, error=dict(code=-32600, message='Initialize first.'))
        if method == 'tools/list':
            self.last_tools = self.client.tools
            return self.send(key, result=dict(tools=list(self.last_tools.values())))
        if method != 'tools/call':
            return self.send(key, error=dict(code=-32601, message='Unsupported method.'))
        if self.pending:
            if self.client.urgent(params.get('name'), params.get('arguments', {})):
                return self._urgent(key, params)
            return self.send(key, error=dict(code=-32600, message='Another tool is running.'))
        client = self.client
        self.pending = (key, None)
        self._call = params
        try:
            result = client.call(params.get('name'), params.get('arguments', {}))
            if client is not self.client:
                return
            if result is None or isinstance(result, Future):
                self.pending = (key, result)
                self.timer.start()
            else:
                self.finish(result)
        except Exception as exc:
            self.fail(exc)

    def _urgent(self, key, params):
        """Run a stop or a hold of the machine beside the pending call, which stays as it is."""
        try:
            result = self.client.call(params.get('name'), params.get('arguments', {}))
        except Exception as exc:
            result = self._refusal(exc)
        response = self._tool_result(result, params)
        if self.call_log:
            self._log_call(result, response, params)
        self.send(key, result=response)

    def _tool_result(self, result, call):
        menu = call.get('name') in Menu.GROUPS
        return tool_result(result, self.client.app.app_units if menu else None)

    def _log_dropped(self):
        """Write the line of a pending call that gets no answer."""
        if self.pending and self.call_log:
            result = dict(status='error', code='cancelled', message='Call cancelled.')
            self._log_call(result, self._tool_result(result, self._call))

    def _log_call(self, result, response, call=None):
        try:
            call = self._call if call is None else call
            arguments = call.get('arguments', {})
            action = arguments.get('action') if isinstance(arguments, dict) else None
            line = dict(time=time.time(), tool=str(call.get('name'))[:100],
                        # only a plain word, so that no free text of an argument is written
                        action=action if isinstance(action, str) and action.isidentifier() else None,
                        ok=not response['isError'], code=result.get('code') if response['isError'] else None,
                        changed=_changed(result),
                        in_chars=len(json.dumps(arguments, separators=(',', ':'))),
                        out_chars=len(response['content'][0]['text']), images=len(response['content']) - 1)
            with open(self.call_log, 'a', encoding='utf-8') as stream:
                stream.write(json.dumps(line, separators=(',', ':')) + '\n')
        except Exception as error:
            log.debug('MCP call log not written: %s', error)

    def progress(self):
        if not self.pending:
            return
        key, future = self.pending
        try:
            if future is None:
                result = self.client.progress()
            elif future.done():
                result = future.result()
            else:
                return
            if result is not None:
                self.finish(result)
        except Exception as exc:
            self.fail(exc)

    @staticmethod
    def _refusal(exc):
        if isinstance(exc, PermissionError):
            code = 'permission_denied'
        else:
            code = exc.code if isinstance(exc, (ArgumentError, UserEditing, NoSession)) else 'invalid_request'
        return dict(status='error', code=code, message=str(exc))

    def fail(self, exc):
        self.finish(Server._refusal(exc))

    def finish(self, result):
        if not self.pending:
            return
        # a read of a project that is not the bound one names it
        if self.client.read_of and result.get('code') != 'project_changed':
            result = dict(result, project=self.client.read_of)
        response = self._tool_result(result, self._call)
        key, _ = self.pending
        self.pending = None
        self.timer.stop()
        if self.call_log:
            self._log_call(result, response)
        if response['isError']:
            self.error.emit('%s: %s' % (result.get('code', 'operation_failed'), result.get('message', '')))
        self.send(key, result=response)
        self.check_tools()
