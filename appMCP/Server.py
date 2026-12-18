"""Optional MCP HTTP+SSE transport (2024-11-05). Qt owns sockets and dispatch."""
import base64
from concurrent.futures import Future
import json
import secrets

from PyQt6 import QtCore, QtNetwork

from appMCP.Gerber import Client


def tool_result(result):
    images = []

    def encode(value):
        if isinstance(value, bytes):
            images.append(dict(type='image', mimeType='image/png', data=base64.b64encode(value).decode()))
            return {'image': len(images) - 1}
        raise ValueError('Unsupported result type.')

    text = json.dumps(result, default=encode, allow_nan=False, separators=(',', ':'))
    return dict(content=[dict(type='text', text=text), *images], structuredContent=json.loads(text),
                isError=result['status'] == 'error')


class Server(QtCore.QObject):
    identity = QtCore.pyqtSignal(str)
    error = QtCore.pyqtSignal(str)

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.listener = QtNetwork.QTcpServer(self)
        self.listener.newConnection.connect(self.accept)
        self.sockets = set()
        self.stream = self.client = self.pending = None
        self.timer = QtCore.QTimer(self, interval=15)
        self.timer.timeout.connect(self.progress)
        # Local editor changes can happen without an MCP request.
        self.tools_timer = QtCore.QTimer(self, interval=200)
        self.tools_timer.timeout.connect(self.check_tools)
        QtCore.QCoreApplication.instance().aboutToQuit.connect(self.stop)

    def start(self):
        self.app.automation._thread()
        if self.listener.isListening():
            return
        if not self.listener.listen(QtNetwork.QHostAddress.SpecialAddress.LocalHost):
            raise RuntimeError(self.listener.errorString())
        self.port = self.listener.serverPort()
        self.token = secrets.token_urlsafe(32)
        self.url = 'http://127.0.0.1:%d/sse' % self.port

    def stop(self):
        self.listener.close()
        self.token = ''
        for socket in list(self.sockets):
            socket.abort()

    def accept(self):
        socket = self.listener.nextPendingConnection()
        self.sockets.add(socket)
        socket.setReadBufferSize(1048577)
        socket.readyRead.connect(lambda: self.receive(socket))
        socket.disconnected.connect(lambda: self.drop(socket))
        timeout = QtCore.QTimer(socket, singleShot=True)
        timeout.timeout.connect(lambda: socket.abort() if socket is not self.stream else None)
        timeout.start(10000)

    def drop(self, socket):
        self.sockets.discard(socket)
        socket.deleteLater()
        if socket is self.stream:
            self.timer.stop()
            self.tools_timer.stop()
            self.pending = self.stream = None
            client, self.client = self.client, None
            try:
                client.close()
            except (ValueError, RuntimeError) as exc:
                self.error.emit(str(exc))
            self.identity.emit('')

    @staticmethod
    def reply(socket, status):
        socket.write(b'HTTP/1.1 ' + status + b'\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
        socket.disconnectFromHost()

    def receive(self, socket):
        if socket is self.stream or socket.bytesAvailable() > 1048576:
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
            if headers.get('host') != '127.0.0.1:%d' % self.port or 'origin' in headers or \
                    'transfer-encoding' in headers or version != 'HTTP/1.1':
                raise ValueError
            if not secrets.compare_digest(headers.get('authorization', ''), 'Bearer ' + self.token):
                return self.reply(socket, b'401 Unauthorized')
            length = int(headers.get('content-length', '0'))
            if len(body) < length:
                return
            if len(body) != length:
                raise ValueError
            socket.readAll()
            if method == 'GET' and path == '/sse' and not body:
                if self.stream:
                    return self.reply(socket, b'409 Conflict')
                self.stream = socket
                self.path = '/messages?session_id=' + secrets.token_hex(24)
                self.client = Client(self.app)
                self.initialized = self.ready = False
                socket.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\n'
                             b'Connection: close\r\n\r\nevent: endpoint\ndata: ' + self.path.encode() + b'\n\n')
                return
            if method != 'POST' or not self.stream or path != self.path:
                return self.reply(socket, b'404 Not Found')
            request = json.loads(body)
            # Reject non-JSON NaN/Infinity and floats that overflowed while decoding.
            json.dumps(request, allow_nan=False)
            if not isinstance(request, dict) or request.get('jsonrpc') != '2.0' or \
                    not isinstance(request.get('method'), str) or not isinstance(request.get('params', {}), dict) or \
                    ('id' in request and type(request['id']) not in (str, int)):
                raise ValueError
        except (ValueError, RecursionError):
            return self.reply(socket, b'400 Bad Request')
        self.reply(socket, b'202 Accepted')
        self.dispatch(request)

    def send(self, key=None, **response):
        if self.stream:
            if key is not None:
                response['id'] = key
            message = json.dumps(dict(jsonrpc='2.0', **response)).encode()
            self.stream.write(b'event: message\ndata: ' + message + b'\n\n')

    def check_tools(self):
        if self.tools_timer.isActive():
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
                self.stream.abort()
            return
        key = request['id']
        if method == 'initialize' and not self.initialized:
            info = params.get('clientInfo')
            if not isinstance(info, dict) or not isinstance(info.get('name'), str) or not info['name'].strip():
                return self.send(key, error=dict(code=-32602, message='Expected client identity.'))
            self.initialized = True
            self.identity.emit(info['name'][:100])
            return self.send(key, result=dict(protocolVersion='2024-11-05', capabilities={'tools': {'listChanged': True}},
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
            self.error.emit('%s: %s' % (result['code'], result.get('message', '')))
        self.send(key, result=response)
        self.check_tools()
