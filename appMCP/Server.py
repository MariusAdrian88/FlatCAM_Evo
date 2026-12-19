"""MCP transports on one authenticated loopback listener: HTTP+SSE (2024-11-05) at /sse
and Streamable HTTP at /mcp. Qt owns sockets and dispatch."""
import base64
from concurrent.futures import Future
import json
import secrets
import time

from PyQt6 import QtCore, QtNetwork

from appMCP.Gerber import Client

PROTOCOL_VERSIONS = ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25')
HTTP_PROTOCOL_VERSIONS = ('2025-03-26', '2025-06-18', '2025-11-25')


def tool_result(result):
    images = []

    def encode(value):
        if isinstance(value, bytes):
            images.append(dict(type='image', mimeType='image/png', data=base64.b64encode(value).decode()))
            return {'image': len(images) - 1}
        raise ValueError('Unsupported result type.')

    text = json.dumps(result, default=encode, allow_nan=False, separators=(',', ':'))
    return dict(content=[dict(type='text', text=text), *images], structuredContent=json.loads(text),
                isError=result.get('status') == 'error')


class Server(QtCore.QObject):
    identity = QtCore.pyqtSignal(str)
    error = QtCore.pyqtSignal(str)
    stopped = QtCore.pyqtSignal()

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
        self.initialized = self.ready = False
        self.last_tools = None
        self.transport = None
        self.protocol_version = None
        self.http_session_id = None
        self.http_stream = None
        self._http_posts = {}
        self._http_session_reply = False
        self.http_idle_timeout = 60.0
        self._http_last_active = 0.0
        self._http_idle_timer = QtCore.QTimer(self, interval=250)
        self._http_idle_timer.timeout.connect(self._check_http_idle)
        self._http_idle_timer.start()
        self.timer = QtCore.QTimer(self, interval=15)
        self.timer.timeout.connect(self.progress)
        # Local editor changes can happen without an MCP request.
        self.tools_timer = QtCore.QTimer(self, interval=200)
        self.tools_timer.timeout.connect(self.check_tools)
        QtCore.QCoreApplication.instance().aboutToQuit.connect(self.stop)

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
        self.token = secrets.token_urlsafe(32)
        self.url = 'http://127.0.0.1:%d/sse' % self.port
        self.streamable_url = 'http://127.0.0.1:%d/mcp' % self.port

    @property
    def connected(self):
        return self.client is not None

    def stop(self):
        listening = self.listener.isListening()
        self.listener.close()
        self.token = ''
        self.stream, self.path = None, None
        self._terminate_http()
        for socket in list(self.sockets):
            socket.abort()
        if self.client is not None:
            self._detach_client()
        if listening:
            self.stopped.emit()

    def disconnect_client(self):
        # Immediate revocation without stopping the listener: dropping the
        # client closes it through the same path as a lost connection, so a
        # pending request dies and its external session is stopped/released.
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
        self.pending = None
        client, self.client = self.client, None
        self.initialized = self.ready = False
        self.last_tools = None
        self.transport = None
        self.protocol_version = None
        if client is not None:
            try:
                client.close()
            except (ValueError, RuntimeError) as exc:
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

    def _check_http_idle(self):
        # A session whose client vanished without DELETE (no GET stream and
        # no request in flight) must not hold the sole-client slot forever.
        # An open GET stream, a pending request, or active editor work
        # (Client.session) protects the session for as long as it lasts,
        # however long a legitimate job runs without an optional GET stream.
        if self.http_session_id is None or self.http_stream is not None or \
                self.pending or self._http_posts:
            return
        if self.client is not None and getattr(self.client, 'session', None):
            return
        if time.monotonic() - self._http_last_active >= self.http_idle_timeout:
            self._terminate_http()

    def _cancel_pending(self):
        # The response channel for the pending request is gone (or the
        # client cancelled it): abandon the client exactly like a lost
        # legacy stream. Detaching closes the client, which stops/releases
        # its external work for local recovery, and the HTTP session is
        # invalidated immediately instead of lingering half-connected.
        if not self.pending:
            return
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
                    return self.reply(socket, b'409 Conflict')
                self.stream = socket
                self.transport = 'sse'
                self.path = '/messages?session_id=' + secrets.token_hex(24)
                self.client = Client(self.app)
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
            if self.transport is not None or self.stream is not None or \
                    self.http_session_id is not None or self.client is not None:
                return self.reply(socket, b'409 Conflict')
            info = request.get('params', {}).get('clientInfo')
            if not isinstance(info, dict) or not isinstance(info.get('name'), str) or not info['name'].strip():
                body = json.dumps(dict(jsonrpc='2.0', id=request['id'],
                                       error=dict(code=-32602, message='Expected client identity.'))).encode()
                return self._respond(socket, b'200 OK', body, b'application/json')
            self.http_session_id = secrets.token_hex(24)
            self.client = Client(self.app)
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
            self.identity.emit(info['name'][:100])
            return self.send(key, result=dict(protocolVersion=self.protocol_version,
                                              capabilities={'tools': {'listChanged': True}},
                                              serverInfo=dict(name='FlatCAM', version='1')))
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
            return self.send(key, error=dict(code=-32600, message='Another tool is running.'))
        client = self.client
        self.pending = (key, None)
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

    def fail(self, exc):
        code = 'permission_denied' if isinstance(exc, PermissionError) else 'invalid_request'
        self.finish(dict(status='error', code=code, message=str(exc)))

    def finish(self, result):
        if not self.pending:
            return
        response = tool_result(result)
        key, _ = self.pending
        self.pending = None
        self.timer.stop()
        if response['isError']:
            self.error.emit('%s: %s' % (result.get('code', 'operation_failed'), result.get('message', '')))
        self.send(key, result=response)
        self.check_tools()
