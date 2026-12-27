# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     11/26/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################

import hmac
import ipaddress
import json
import math
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

from appPlugins.ToolGcodeSender.SenderPendantPage import PAGE_HTML

MAX_BODY = 4096
CLIENT_TIMEOUT = 10         # s; the read timeout of a client socket
MAX_CONNECTIONS = 16        # open connections; more are closed at once
MAX_PER_ADDRESS = 8         # open connections of one address; one client cannot take every slot (Stop must connect)
FAILURE_DELAY_S = 0.5       # s; a wrong token is answered this late
FAILURE_LIMIT = 5           # wrong tokens of one address within FAILURE_WINDOW_S lock that address
FAILURE_WINDOW_S = 60.0
LOCKOUT_S = 30.0
REPORT_FRESH_S = 3.0       # a report older than this is stale (the stale look of the position readout)
STATE_MAX_AGE_S = 2.0      # a jog that names an older /state does not run: it was late on the network

JOG_DIRECTIONS = ('xplus', 'xminus', 'yplus', 'yminus', 'zplus', 'zminus', 'aplus', 'aminus',
                  'xminus_yplus', 'xplus_yplus', 'xminus_yminus', 'xplus_yminus')
AXES = ('x', 'y', 'z', 'a', 'all')
FEED_VALUES = ('+10', '-10', '100')
SAFE_ACTIONS = ('hold', 'resume', 'stop', 'estop', 'feed_ov')
MOTION_ACTIONS = ('jog', 'zero', 'home')


def new_token():
    return secrets.token_hex(16)


class _BadRequest(Exception):
    pass


class _LimitedServer(ThreadingHTTPServer):
    """A connection over the limit is closed at once, with no handler thread."""

    # On Windows SO_REUSEADDR lets a second socket bind a port that is in use. On Linux and macOS it only
    # lets a restart bind a port with old connections, so it stays on there.
    allow_reuse_address = sys.platform != 'win32'

    def server_bind(self):
        if sys.platform == 'win32':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, address, handler, limit):
        if ':' in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, handler)
        self._limit = limit
        self._open = {}                 # request -> [client address, gave the token, thread], oldest first
        self._open_lock = threading.Lock()

    def _release(self, request):
        with self._open_lock:
            self._open.pop(request, None)

    def trust_current(self):
        """The connection of this thread gave the right token: it is never dropped for a newer one."""
        with self._open_lock:
            for entry in self._open.values():
                if entry[2] == threading.get_ident():
                    entry[1] = True

    def process_request(self, request, client_address):
        oldest = None
        with self._open_lock:
            over = sum(entry[0] == client_address[0] for entry in self._open.values()) >= MAX_PER_ADDRESS
            if not over and len(self._open) >= self._limit:
                # Slow clients without the token must not keep a Stop request out.
                oldest = next((held for held, entry in self._open.items() if not entry[1]), None)
                if oldest is None:
                    over = True
                else:
                    del self._open[oldest]
            if not over:
                self._open[request] = [client_address[0], False, None]
        if oldest is not None:
            try:
                oldest.shutdown(socket.SHUT_RDWR)     # its thread closes it
            except OSError:
                pass                                  # it ended already
        if over:
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release(request)
            raise

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):     # a dropped or lost client is no error of the server
            super().handle_error(request, client_address)

    def process_request_thread(self, request, client_address):
        with self._open_lock:
            if request in self._open:
                self._open[request][2] = threading.get_ident()
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(request)


class PendantServer:
    """Web pendant. The server thread only calls snapshot() and post(); it never touches a widget or a port."""

    def __init__(self, snapshot, post, token, motion_allowed, max_jog_step, host='127.0.0.1', port=8080):
        self.snapshot = snapshot
        self.post = post
        self.token = token
        self.motion_allowed = motion_allowed
        self.max_jog_step = max_jog_step
        self.host = (host or '').strip().strip('[]') or '127.0.0.1'     # an empty host would bind every interface
        self._port = port
        self._httpd = None
        self._thread = None
        self._fail_lock = threading.Lock()
        self._failures = {}         # client address -> times of the wrong tokens
        self._locked_until = {}     # client address -> monotonic time

    @property
    def port(self):
        return self._httpd.server_address[1] if self._httpd else self._port

    def url(self):
        host = '[%s]' % self.host if ':' in self.host else self.host
        return 'http://%s:%d/?t=%s' % (host, self.port, self.token)

    def start(self):
        if self._httpd:
            return
        self._httpd = _LimitedServer((self.host, self._port), self._handler(), MAX_CONNECTIONS)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, name='SenderPendant', daemon=True)
        self._thread.start()

    def stop(self):
        httpd, self._httpd = self._httpd, None
        if httpd:
            self._port = httpd.server_address[1]
            httpd.shutdown()
            httpd.server_close()
        if self._thread:
            self._thread.join(2)
            self._thread = None

    def trust_current(self):
        if self._httpd is not None:
            self._httpd.trust_current()

    @staticmethod
    def state_number():
        """The sequence number of a /state reply (ms of the monotonic clock), which a jog must send back."""
        return int(time.monotonic() * 1000)

    def locked_out(self, client):
        """True while a client address is locked after too many wrong tokens."""
        with self._fail_lock:
            until = self._locked_until.get(client, 0.0)
            if until > time.monotonic():
                return True
            if until:
                del self._locked_until[client]
            return False

    def note_failure(self, client):
        now = time.monotonic()
        with self._fail_lock:
            recent = [t for t in self._failures.get(client, []) if now - t < FAILURE_WINDOW_S]
            recent.append(now)
            if len(recent) >= FAILURE_LIMIT:
                self._locked_until[client] = now + LOCKOUT_S
                recent = []
            if len(self._failures) > 256 and client not in self._failures:
                self._failures.clear()      # a flood of addresses must not grow the table
            self._failures[client] = recent

    @staticmethod
    def _host_of(value):
        """The host name or address of a Host header or an Origin URL ('' if it has none)."""
        value = (value or '').strip().lower()
        if '://' in value:
            value = value.split('://', 1)[1]
        value = value.split('/', 1)[0]
        if value.startswith('['):
            return value[1:].split(']', 1)[0]
        return (value.rsplit(':', 1)[0] if value.count(':') == 1 else value).rstrip('.')   # 'localhost.' too

    def _loopback_bind(self):
        """True for any loopback bind address (127.x, ::1, an IPv4-mapped one) and for 'localhost', in any case."""
        host = (self.host or '').strip().lower().strip('[]')
        if host == 'localhost':
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def origin_ok(self, host_header, origin):
        """
        On a loopback bind the Host must be an address or 'localhost' (a DNS name that a web page points to this
        machine is refused: DNS rebinding); a bind to the network accepts any name, the operator chose it. An Origin,
        when a browser sends one, must be the same host as Host (a page of another site cannot send a command).
        """
        if host_header is None:
            return True     # no browser: a page of another site always sends a Host
        host = self._host_of(host_header)
        if not host:
            return False
        if self._loopback_bind():
            try:
                ipaddress.ip_address(host)
            except ValueError:
                if host != 'localhost':
                    return False
        return origin is None or self._host_of(origin) == host

    @staticmethod
    def check_authority(data, snapshot):
        """Movement authority expires from the displayed state, not from HTTP receipt."""
        seq = data.get('seq')
        if isinstance(seq, bool) or not isinstance(seq, int):
            raise PermissionError('Reload the page.')
        if not 0 <= PendantServer.state_number() - seq <= STATE_MAX_AGE_S * 1000:
            raise PermissionError('The status of the page is too old.')
        if not data.get('machine') or data['machine'] != snapshot.get('machine'):
            raise PermissionError('Machine session changed. Reload the page.')
        if snapshot.get('fresh') is not True:
            raise PermissionError('No fresh controller status.')

    def checked_command(self, body):
        """Return (action, plain args) for a body that passes every rule; raise _BadRequest or PermissionError."""
        try:
            data = json.loads(body.decode('utf-8'))
        except ValueError:
            raise _BadRequest('bad json')
        if not isinstance(data, dict):
            raise _BadRequest('bad json')
        action = data.get('action')
        if action not in SAFE_ACTIONS and action not in MOTION_ACTIONS:
            raise _BadRequest('unknown action')
        snapshot = self.snapshot()
        if snapshot.get('monitor_only'):
            raise PermissionError('Monitor only: commands are disabled.')
        if action in MOTION_ACTIONS and not self.motion_allowed():
            raise PermissionError('motion not allowed')
        authority = {}
        if action in MOTION_ACTIONS or action == 'resume':
            self.check_authority(data, snapshot)
            authority = {'seq': data['seq'], 'machine': data['machine']}
        if action == 'feed_ov':
            if data.get('value') not in FEED_VALUES:
                raise _BadRequest('bad value')
            return action, {'value': data['value']}
        if action == 'jog':
            step = data.get('step')
            if data.get('direction') not in JOG_DIRECTIONS:
                raise _BadRequest('bad direction')
            if isinstance(step, bool) or not isinstance(step, (int, float)):
                raise _BadRequest('bad step')
            try:
                step = float(step)      # an integer of 400 digits is no float: OverflowError
            except (OverflowError, ValueError, TypeError):
                raise _BadRequest('bad step')
            args = dict(authority, direction=data['direction'], step=step, units=data.get('units'))
            cap = self.max_jog_step()
            if data['direction'] in ('aplus', 'aminus'):
                linear = snapshot.get('a_linear')
                if linear is None or data.get('a_linear', False) is not linear:
                    raise _BadRequest('unknown or changed A axis units')
                args['a_linear'] = linear
                if not linear:
                    cap = 360.0
            if not math.isfinite(step) or step <= 0 or step > cap:
                raise _BadRequest('bad step')
            if data.get('units') not in ('MM', 'IN'):
                raise _BadRequest('bad units')     # a step has no meaning without the units that the page shows
            return action, args
        if action == 'zero':
            if data.get('axis') not in AXES:
                raise _BadRequest('bad axis')
            return action, dict(authority, axis=data['axis'])
        return action, authority

    def _handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            timeout = CLIENT_TIMEOUT        # an incomplete request ends its thread

            def log_message(self, format, *args):
                pass

            def _send(self, code, body, kind='application/json'):
                self.send_response(code)
                self.send_header('Content-Type', kind)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Referrer-Policy', 'no-referrer')     # the link holds the token
                self.end_headers()
                self.wfile.write(body)

            def _json(self, code, payload):
                self._send(code, json.dumps(payload, separators=(',', ':')).encode('utf-8'))

            def _authorized(self, query):
                client = self.client_address[0]
                given = self.headers.get('X-Token') or (query.get('t') or [''])[0]
                token = server.token
                if bool(token) and hmac.compare_digest(given.encode('utf-8'), token.encode('utf-8')):
                    server.trust_current()
                    return True     # the right token is never delayed or locked out: Stop/hold must stay immediate
                if not server.locked_out(client):
                    server.note_failure(client)
                # also for a locked address, else the lockout makes guessing faster; the connection limits
                # bound the sleeping threads
                time.sleep(FAILURE_DELAY_S)
                return False

            def _origin_ok(self):
                return server.origin_ok(self.headers.get('Host'), self.headers.get('Origin'))

            def do_GET(self):
                parts = urlsplit(self.path)
                if not self._origin_ok():
                    return self._json(403, {'error': 'forbidden'})
                if parts.path == '/':
                    # No token: the page holds no secret and a reload has no token in its URL.
                    return self._send(200, PAGE_HTML, 'text/html; charset=utf-8')
                if not self._authorized(parse_qs(parts.query)):
                    return self._json(403, {'error': 'forbidden'})
                if parts.path == '/state':
                    return self._json(200, dict(server.snapshot(), seq=server.state_number()))
                self._json(404, {'error': 'not found'})

            def do_POST(self):
                parts = urlsplit(self.path)
                if not self._origin_ok():
                    return self._json(403, {'error': 'forbidden'})
                if not self._authorized(parse_qs(parts.query)):
                    return self._json(403, {'error': 'forbidden'})
                if parts.path != '/cmd':
                    return self._json(404, {'error': 'not found'})
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                except ValueError:
                    size = -1
                if size < 0 or size > MAX_BODY:
                    return self._json(400, {'error': 'bad body'})
                try:
                    action, args = server.checked_command(self.rfile.read(size))
                except _BadRequest as err:
                    return self._json(400, {'error': str(err)})
                except PermissionError as err:
                    return self._json(403, {'error': str(err)})
                request_id = server.post(action, args)
                self._json(200, {'status': 'queued', 'id': request_id})

        return Handler
