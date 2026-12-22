
import hashlib
import html
import json
import os
from pathlib import Path

from PyQt6 import QtCore, QtGui, QtWidgets    # noqa

from appCommon.DataPath import default_data_path
from appGUI.GUIElements import FCButton
from appHandlers.appHistory import history_of
from appTool import AppTool
from appPlugins.ToolAutomation.ToolUI import AutomationUI

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext

PERMISSION_WIDGETS = (
    ('inspect', 'inspect_cb'), ('capture', 'capture_cb'), ('create', 'create_cb'),
    ('modify', 'modify_cb'), ('remove_shape', 'remove_shape_cb'),
    ('delete_object', 'delete_object_cb'), ('save_file', 'save_file_cb'),
    ('read_file', 'read_file_cb'), ('manage_project', 'manage_project_cb'), ('settings', 'settings_cb'),
    ('machine', 'machine_cb'),
)

DEFAULT_MCP_PORT = 8765


class ToolAutomation(AppTool):

    def __init__(self, app):
        AppTool.__init__(self, app)
        self.ui = AutomationUI(layout=self.layout, app=self.app)
        self.pluginName = self.ui.pluginName
        self.activity = []
        self._replay_key = None
        self._replay_count = 0
        self._error_text = ""
        self._ui_connected = False
        self._runner_connected = None
        self._editor_shown = False
        self._editor_button = None
        self._mcp_client_name = ""
        self._copied_setup_hash = None
        self._mcp_descriptor_available = False
        self._mcp_signals_connected = False
        self._permissions_unreviewed = False
        self._mcp_port = self._load_mcp_port()
        permissions_path = os.path.join(self._mcp_data_dir(), 'mcp', 'permissions.ini')
        self._permission_settings = QtCore.QSettings(permissions_path, QtCore.QSettings.Format.IniFormat)
        self.ui.mcp_profile_combo.currentIndexChanged.connect(self._mcp_profile_changed)
        self.mcp = None
        # Remote batches can start or stop without a session change or a result.
        self._playback_timer = QtCore.QTimer(self)
        self._playback_timer.setInterval(100)
        self._playback_timer.timeout.connect(self._refresh_pause)
        self.ui.mcp_button.clicked.connect(lambda: self._guarded(self._toggle_mcp))
        self.ui.copy_ai_button.clicked.connect(lambda: self._guarded(self._copy_ai_setup_instructions))
        self.ui.info_button.clicked.connect(lambda: self._guarded(self._edit_mcp_port))
        self.ui_connect()
        self.install_editor_button()
        self.refresh()

    @property
    def runner(self):
        return getattr(self.app, 'automation', None)

    # FlatCAM also exposes the controls under the plain names used by the panel tests.
    @property
    def step_button(self):
        return self.ui.step_button

    @property
    def pause_button(self):
        return self.ui.pause_button

    @property
    def stop_button(self):
        return self.ui.stop_button

    @property
    def accept_button(self):
        return self.ui.accept_button

    @property
    def rollback_button(self):
        return self.ui.rollback_button

    @property
    def mode_combo(self):
        return self.ui.mode_combo

    @property
    def speed_spin(self):
        return self.ui.speed_spin

    @property
    def highlight_cb(self):
        return self.ui.highlight_cb

    @property
    def follow_cb(self):
        return self.ui.follow_cb

    @property
    def outline_cb(self):
        return self.ui.outline_cb

    @property
    def grouped_cb(self):
        return self.ui.grouped_cb

    @property
    def create_cb(self):
        return self.ui.create_cb

    @property
    def remove_shape_cb(self):
        return self.ui.remove_shape_cb

    def _guarded(self, call):
        try:
            call()
        except (ValueError, RuntimeError, OSError) as exc:
            self._set_error(str(exc))

    def _set_error(self, text):
        self._error_text = text
        self.ui.error_label.setText(text)

    def ui_connect(self):
        if self._ui_connected:
            return
        self.ui.pause_button.clicked.connect(lambda: self._guarded(self._toggle_pause))
        self.ui.step_button.clicked.connect(lambda: self._guarded(self._step))
        self.ui.stop_button.clicked.connect(lambda: self._guarded(self._stop))
        self.ui.accept_button.clicked.connect(lambda: self._guarded(self._accept))
        self.ui.rollback_button.clicked.connect(lambda: self._guarded(self._rollback))
        self.ui.mode_combo.currentIndexChanged.connect(self._mode_changed)
        self.ui.speed_spin.valueChanged.connect(self._speed_changed)
        self.ui.highlight_cb.toggled.connect(self._highlight_changed)
        self.ui.follow_cb.toggled.connect(self._follow_changed)
        self.ui.outline_cb.toggled.connect(self._outline_changed)
        self.ui.grouped_cb.toggled.connect(self._grouped_changed)
        for key, widget in PERMISSION_WIDGETS:
            getattr(self.ui, widget).toggled.connect(
                lambda checked, name=key: self._permission_changed(name, checked))
        for key, checkbox in self.ui.replay_permissions.items():
            checkbox.toggled.connect(lambda checked, name=key: self._replay_permission_changed(name, checked))
        self.ui.delete_button.clicked.connect(self._delete_clicked)
        self.ui.save_button.clicked.connect(self._save_clicked)
        self.ui.recording_button.clicked.connect(lambda: self._guarded(self._record))
        self.ui.save_recording_button.clicked.connect(lambda: self._guarded(self._save_recording))
        self.ui.replay_button.clicked.connect(lambda: self._guarded(self._load_recording))
        self.ui.back_button.clicked.connect(lambda: self._guarded(self._back))
        self._ui_connected = True

    def ui_disconnect(self):
        if not self._ui_connected:
            return
        for widget in (self.ui.pause_button, self.ui.step_button, self.ui.stop_button,
                       self.ui.recording_button, self.ui.save_recording_button, self.ui.replay_button, self.ui.back_button,
                       self.ui.accept_button, self.ui.rollback_button, self.ui.delete_button, self.ui.save_button):
            try:
                widget.clicked.disconnect()
            except (TypeError, RuntimeError):
                pass
        for signal in (self.ui.mode_combo.currentIndexChanged, self.ui.speed_spin.valueChanged,
                       self.ui.highlight_cb.toggled, self.ui.follow_cb.toggled, self.ui.outline_cb.toggled,
                       self.ui.grouped_cb.toggled):
            try:
                signal.disconnect()
            except (TypeError, RuntimeError):
                pass
        for checkbox in self.ui.replay_permissions.values():
            checkbox.toggled.disconnect()
        for _key, widget in PERMISSION_WIDGETS:
            try:
                getattr(self.ui, widget).toggled.disconnect()
            except (TypeError, RuntimeError):
                pass
        self._ui_connected = False

    def _connect_runner(self):
        runner = self.runner
        if runner is None or self._runner_connected is runner:
            self.refresh()
            return
        self._disconnect_runner()
        runner.completed.connect(self._on_completed)
        runner.finished.connect(self.refresh)
        captured = getattr(runner, 'captured', None)
        if captured is not None:
            captured.connect(self.show_capture)
        started = getattr(runner, 'started', None)
        if started is not None:
            started.connect(self._session_started)
        ended = getattr(runner, 'ended', None)
        if ended is not None:
            ended.connect(self.refresh)
        self._runner_connected = runner
        self._replay(runner)
        self.refresh()

    def _clear_session_ui(self):
        self.activity = []
        self.ui.activity_list.clear()
        self._error_text = ''
        self.ui.error_label.setText('')
        self.ui.capture_label.clear()
        self.ui.capture_label.setText(_("No capture yet"))

    def _session_started(self, session_id):
        if session_id != self._replay_key:
            self._replay_key = session_id
            self._replay_count = 0
            self._clear_session_ui()
        self.refresh()

    def _replay(self, runner):
        # Replay activity and errors only. The runner owns the current inspection.
        session_id = getattr(runner, 'session', None)
        if session_id is not None and session_id != self._replay_key:
            self._replay_key = session_id
            self._replay_count = 0
            self._clear_session_ui()
        log = getattr(runner, 'completed_log', None) or []
        for result in list(log)[self._replay_count:]:
            self._handle_result(result, getattr(runner, 'items', None))
            self._replay_count += 1
        latest = getattr(runner, 'latest_capture', None)
        if latest is not None:
            self.show_capture(latest)

    def _disconnect_runner(self):
        self._playback_timer.stop()
        runner, self._runner_connected = self._runner_connected, None
        if runner is None:
            return
        pairs = [(runner.completed, self._on_completed), (runner.finished, self.refresh)]
        captured = getattr(runner, 'captured', None)
        if captured is not None:
            pairs.append((captured, self.show_capture))
        started = getattr(runner, 'started', None)
        if started is not None:
            pairs.append((started, self._session_started))
        ended = getattr(runner, 'ended', None)
        if ended is not None:
            pairs.append((ended, self.refresh))
        for signal, slot in pairs:
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass

    def _mode_changed(self, _index=None):
        data = self.ui.mode_combo.currentData()
        if self.runner is not None and data in ('live', 'animated', 'instant'):
            self.runner.mode = data
        self.refresh()

    def _speed_changed(self, value):
        if self.runner is not None:
            self.runner.interval = int(value)

    def _highlight_changed(self, checked):
        if self.runner is not None:
            self.runner.highlight = bool(checked)

    def _follow_changed(self, checked):
        if self.runner is not None:
            self.runner.follow = bool(checked)

    def _outline_changed(self, checked):
        runner = self.runner
        if runner is None:
            return
        runner.outline_enabled = bool(checked)
        if checked and runner.session and runner.inspection_bounds is not None:
            try:
                runner.set_outline(runner.inspection_bounds)
            except (ValueError, TypeError) as exc:
                self._set_error(str(exc))
        elif not checked:
            runner.clear_outline()

    def _grouped_changed(self, checked):
        runner = self.runner
        if runner is not None and not getattr(runner, 'session', None):
            runner.grouped_undo = bool(checked)

    def _mcp_data_dir(self):
        candidate = getattr(self.app, 'data_path', None)
        if isinstance(candidate, str):
            pass
        elif isinstance(candidate, Path):
            candidate = os.fspath(candidate)
        else:
            candidate = None
        if candidate and candidate.strip():
            return candidate
        return default_data_path()

    def _mcp_descriptor_path(self):
        return os.path.join(self._mcp_data_dir(), 'mcp', 'connection.json')

    @staticmethod
    def _valid_port(value):
        if isinstance(value, bool):
            return None
        try:
            if isinstance(value, float) and not value.is_integer():
                return None
            port = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return port if 1 <= port <= 65535 else None

    def _load_mcp_port(self):
        # The descriptor is the single source for the configured port. Its host
        # and endpoint are never trusted; validate the port and profile.
        self._mcp_descriptor_available = False
        try:
            with open(self._mcp_descriptor_path(), 'r', encoding='utf-8') as stream:
                descriptor = json.load(stream)
        except (OSError, UnicodeError, ValueError):
            return DEFAULT_MCP_PORT
        if not isinstance(descriptor, dict):
            return DEFAULT_MCP_PORT
        port = self._valid_port(descriptor.get('port'))
        if port is None:
            return DEFAULT_MCP_PORT
        if descriptor.get('profile') == 'compact':
            self.ui.mcp_profile_combo.setCurrentIndex(self.ui.mcp_profile_combo.findData('compact'))
        self._mcp_descriptor_available = True
        return port

    def _mcp_profile_changed(self, _index):
        if self.runner is not None:
            self.runner.mcp_profile = self.ui.mcp_profile_combo.currentData()
        self._save_mcp_port(self._mcp_port)

    def _save_mcp_port(self, value):
        port = self._valid_port(value)
        if port is None:
            raise ValueError(_("Port must be between 1 and 65535."))
        self._mcp_port = port
        descriptor = {
            'port': port,
            'profile': self.ui.mcp_profile_combo.currentData(),
            'protocol': 'MCP',
            'transport': 'Streamable HTTP',
            'endpoint': 'http://127.0.0.1:%d/mcp' % port,
            'auth_type': 'bearer',
            'auth': 'bearer',
        }
        path = self._mcp_descriptor_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as stream:
                json.dump(descriptor, stream, indent=2)
                stream.write('\n')
        except OSError:
            # A read-only portable folder keeps the runtime port for this session.
            self._mcp_descriptor_available = False
            return False
        self._mcp_descriptor_available = True
        return True

    def _mcp_running(self):
        listener = getattr(self.mcp, 'listener', None)
        if listener is None:
            return False
        try:
            return bool(listener.isListening())
        except (AttributeError, RuntimeError, TypeError):
            return False

    def _server_endpoint(self):
        # The Streamable HTTP endpoint only; never fall back to the legacy SSE URL.
        endpoint = getattr(self.mcp, 'streamable_url', None)
        return str(endpoint) if endpoint else ''

    def _mcp_connected(self):
        return self.mcp is not None and bool(self.mcp.connected)

    def _disconnect_mcp_client(self):
        if self.mcp is not None:
            self.mcp.disconnect_client()

    def _mcp_endpoint(self):
        if self._mcp_running():
            return self._server_endpoint() or '—'
        return 'http://127.0.0.1:%d/mcp' % self._mcp_port

    def _edit_mcp_port(self):
        if self._mcp_running():
            return
        port, accepted = QtWidgets.QInputDialog.getInt(
            self, _("MCP port"), _("Port for the MCP server (1-65535):"),
            self._mcp_port, 1, 65535, 1)
        if not accepted:
            return
        if self._valid_port(port) is None:
            self._set_error(_("Port must be between 1 and 65535."))
            return
        if not self._save_mcp_port(port):
            self._set_error(_("Could not save the MCP connection descriptor; "
                              "using the port for this session only."))
        self.refresh()

    def _connect_mcp_signals(self):
        if self.mcp is None or self._mcp_signals_connected:
            return
        self.mcp.identity.connect(self._client_changed)
        self.mcp.error.connect(self._set_error)
        self.mcp.stopped.connect(self._on_mcp_stopped)
        self._mcp_signals_connected = True

    def _disconnect_mcp_signals(self):
        if self.mcp is None or not self._mcp_signals_connected:
            return
        self.mcp.identity.disconnect(self._client_changed)
        self.mcp.error.disconnect(self._set_error)
        self.mcp.stopped.disconnect(self._on_mcp_stopped)
        self._mcp_signals_connected = False

    def _on_mcp_stopped(self):
        # Also fired on a normal application quit (the server stops itself):
        # drop the copied secret while the clipboard still holds exactly it.
        self._clear_copied_setup()
        self.refresh()

    def _toggle_mcp(self):
        if self.mcp is None:
            from appMCP.Server import Server
            self.mcp = Server(self.app)
        self._connect_mcp_signals()
        if self.mcp.listener.isListening():
            self.mcp.stop()  # the stopped signal clears any copied setup
        else:
            if not self._confirm_restored_permissions():
                return
            if self.runner is not None:
                self.runner.mcp_profile = self.ui.mcp_profile_combo.currentData()
            self.mcp.start(port=self._mcp_port)
        self.refresh()

    def _confirm_restored_permissions(self):
        if not self._permissions_unreviewed:
            return True
        runner = self.runner
        labels = []
        for key, widget in PERMISSION_WIDGETS:
            if runner is not None and runner.permissions.get(key):
                labels.append(getattr(self.ui, widget).text().replace('<', r'\x3c'))
        if not labels:
            return True
        text = _("External permissions were restored from the previous session:\n%s\n\n"
                 "Start MCP with these permissions?") % '\n'.join('- ' + label for label in labels)
        if not self._confirm_dialog(text):
            return False
        self._permissions_unreviewed = False
        return True

    def _client_changed(self, name):
        self._mcp_client_name = str(name) if name else ""
        self.refresh()

    def _ai_working_instructions(self):
        # Only the app-wide preference (app.defaults) is read, fresh on every
        # copy; project-controlled options never contribute to the copied text.
        defaults = getattr(self.app, 'defaults', None)
        if defaults is None:
            return ''
        value = defaults.get('global_automation_ai_instructions')
        return value if isinstance(value, str) else ''

    def _ai_setup_instructions(self):
        endpoint = self._server_endpoint()
        token = str(getattr(self.mcp, 'token', '') or '')
        lines = [
            _("Connect an MCP client to the running FlatCAM Automation MCP server."),
            '',
            _("Warning: this prompt contains a secret bearer token. Anyone who can see your clipboard "
              "or chat can use it while MCP is running. Treat the token as a secret."),
            '',
            _("Endpoint: %s") % endpoint,
            _("Transport: MCP Streamable HTTP. Use this endpoint for MCP requests."),
            _('Authorization: Bearer %s') % token,
            _("Send the Authorization header above on all requests."),
        ]
        descriptor_path = self._mcp_descriptor_path()
        if self._mcp_descriptor_available and os.path.isfile(descriptor_path):
            lines.append(_("Connection descriptor: %s") % os.path.abspath(descriptor_path))
        lines += [
            '',
            _("Instructions:"),
            _("- Configure this server in memory only. If your client requires saving the token, "
              "use a temporary HTTP client instead. Preserve existing servers and settings."),
            _("- Use the token only in memory for this running session: do not persist it to disk "
              "or a file, and do not echo, print, or log it."),
            _("- For a temporary client, run the entire check in one script invocation: initialize "
              "once, send notifications/initialized, call tools/list, discover schemas, query project "
              "objects and close the session before returning any results. Do not split these steps "
              "across separate executions or initialize again to fetch schemas."),
            _("- Reuse your active session. When initializing, keep the Mcp-Session-Id response "
              "header in memory and send it on every subsequent request in that session."),
            _("- FlatCAM accepts one client at a time. On HTTP 409 during initialization, report "
              "the busy session and stop. Do not retry while it is active or send a session-less DELETE."),
            _("- For a temporary verification session, use a finally block to send DELETE to the "
              "MCP endpoint with authorization and that session's Mcp-Session-Id, even after errors. "
              "Report cleanup failures. Never close another client's session."),
            _("- Call tools/list. Refresh after state changes and discover tools on demand."),
            _("- If permission is denied, report the required checkbox under Automation > External "
              "permissions ('inspect' requires Inspection). Leave permissions unchanged and "
              "report inaccessible project objects as unknown, not as an empty project."),
            _("- Verify read-only with current permissions. Report connection status, endpoint, "
              "tool count (not the catalog) and project objects. Never report the token."),
        ]
        text = '\n'.join(lines)
        instructions = self._ai_working_instructions()
        if instructions.strip():
            # Plain concatenation only: the configured text is appended verbatim
            # (no formatting or interpolation) at the very end of the setup text.
            text += '\n\n' + _("Working instructions for subsequent tasks") + '\n' + instructions
        return text

    def _copy_ai_setup_instructions(self):
        if not self._mcp_running():
            return
        if not self._server_endpoint() or not str(getattr(self.mcp, 'token', '') or ''):
            return
        clipboard = QtWidgets.QApplication.clipboard()
        if clipboard is None:
            return
        text = self._ai_setup_instructions()
        clipboard.setText(text)
        # Keep only a hash, so no copy of the secret prompt is retained here.
        self._copied_setup_hash = hashlib.sha256(text.encode('utf-8')).hexdigest()

    def _clear_copied_setup(self):
        copied_hash, self._copied_setup_hash = self._copied_setup_hash, None
        if not copied_hash:
            return
        clipboard = QtWidgets.QApplication.clipboard()
        if clipboard is None:
            return
        try:
            current = clipboard.text() or ''
        except (RuntimeError, TypeError):
            return
        if hashlib.sha256(current.encode('utf-8')).hexdigest() == copied_hash:
            clipboard.clear()

    def _refresh_mcp_status(self, runner, target, external_enabled):
        # Rich text: every label (translated) and value is escaped and lines
        # are joined with <br>, so Qt renders names literally instead of
        # showing the entities themselves.
        def escaped(value):
            return html.escape(str(value), quote=True)

        def row(label, value):
            return '%s: %s' % (escaped(label), escaped(value))

        running = self._mcp_running()
        rows = [
            row(_("Target"), target or '—'),
            escaped(_("Local panel: connected") if runner is not None else _("Local panel: no automation")),
            escaped(_("External access: enabled") if external_enabled else _("External access: denied")),
            escaped(_("MCP: running") if running else _("MCP: stopped")),
            row(_("Endpoint"), self._mcp_endpoint()),
            row(_("MCP client"), self._mcp_client_name or '—'),
        ]
        tip = '<br>'.join(rows)
        self.ui.title_label.setToolTip(tip)
        if running:
            self.ui.info_button.setToolTip(tip)
            self.ui.info_button.setAccessibleDescription(_("Stop MCP to change the MCP port."))
        else:
            self.ui.info_button.setToolTip(tip + '<br>' + escaped(_("Click to change the MCP port.")))
            self.ui.info_button.setAccessibleDescription(_("Click to change the MCP port."))
        self.ui.mcp_button.setText(_("Stop MCP") if running else _("Start MCP"))
        self.ui.mcp_button.setIcon(self.ui.mcp_stop_icon if running else self.ui.mcp_start_icon)
        self.ui.copy_ai_button.setEnabled(running)

    def restore_permissions(self):
        for key, _widget in PERMISSION_WIDGETS:
            if self._permission_settings.contains(key):
                self.runner.permissions[key] = self._permission_settings.value(key, type=str) == 'true'
        self._permissions_unreviewed = any(self.runner.permissions.get(key) for key, _widget in PERMISSION_WIDGETS)
        self.refresh()

    def _permission_changed(self, key, checked):
        self._permissions_unreviewed = False
        runner = self.runner
        if runner is not None:
            runner.permissions[key] = bool(checked)
            self._permission_settings.setValue(key, bool(checked))
            self._permission_settings.sync()
            if self._permission_settings.status() != QtCore.QSettings.Status.NoError:
                self._set_error(_("Could not save external permissions. Previous settings may return on restart."))
            if not checked and self._mcp_connected():
                # Immediate disconnect (either transport); the server detaches
                # the client and rolls its session back, as an SSE abort did.
                self._disconnect_mcp_client()
        self.refresh()

    def _replay_permission_changed(self, key, checked):
        if self.runner is not None:
            self.runner.replay_permissions[key] = bool(checked)

    def _record(self):
        self.runner.record(self.runner.session)
        self.refresh()

    def _save_recording(self):
        path, _filter = QtWidgets.QFileDialog.getSaveFileName(self, _("Save recording"), "", "JSON (*.json)")
        if path:
            self.runner.save_recording(path)

    def _load_recording(self):
        runner = self.runner
        obj = self._editor_object()
        if obj is None:
            raise ValueError(_("Open a supported object in the editor first."))
        path, _filter = QtWidgets.QFileDialog.getOpenFileName(self, _("Replay"), "", "JSON (*.json)")
        if path:
            if runner is not self.runner or obj is not self._editor_object():
                raise ValueError(_("The editor target changed."))
            runner.replay(path, obj.obj_options['name'])
            self.refresh()

    def _back(self):
        self.runner.step_back()
        self._clear_session_ui()
        self._replay_count = 0
        self._replay(self.runner)
        self.refresh()

    def _refresh_pause(self):
        runner = self.runner
        active = bool(runner and runner.session)
        running = bool(active and getattr(runner, 'running', False))
        self.ui.pause_button.setEnabled(running)
        self.ui.pause_button.setText(_("Resume") if running and getattr(runner, 'paused', False) else _("Pause"))
        self.ui.accept_button.setEnabled(active and not running)

    def _toggle_pause(self):
        runner = self.runner
        if runner and runner.session and runner.running:
            if runner.paused:
                runner.resume()
            else:
                runner.pause()
        self.refresh()

    def _step(self):
        if self.runner is not None and self.runner.session:
            self.runner.step()
        self.refresh()

    def _stop(self):
        runner = self.runner
        client = getattr(self.mcp, 'client', None) if self.mcp is not None else None
        if client is not None and runner is not None and getattr(client, 'session', None) is not None \
                and client.session == runner.session and self._mcp_connected():
            self._disconnect_mcp_client()
        elif runner is not None and runner.session:
            runner.stop()
        self.refresh()

    def _accept(self):
        runner = self.runner
        if runner is not None and runner.session and not getattr(runner, 'running', False):
            runner.commit(runner.session)
            self.activity.append(_("Accepted"))
            self.ui.activity_list.addItem(_("Accepted"))
        self.refresh()

    @staticmethod
    def _has_pending_changes(runner):
        return bool(getattr(runner, 'revision', 0)) or bool(getattr(runner, 'running', False))

    def _rollback(self):
        runner = self.runner
        if runner is None or not runner.session:
            self.refresh()
            return
        session = runner.session
        paused_by_us = False
        if getattr(runner, 'running', False) and not getattr(runner, 'paused', False):
            runner.pause()
            paused_by_us = bool(getattr(runner, 'paused', False))
        try:
            if self._has_pending_changes(runner) and not self._confirm_dialog(
                    _("Roll back the pending automation session and discard its changes?")):
                if paused_by_us and self.runner is runner and runner.session == session \
                        and getattr(runner, 'running', False) and getattr(runner, 'paused', False):
                    runner.resume()
                return
            if self.runner is not runner or runner.session != session:
                return
            runner.rollback(session)
            self.activity.append(_("Rolled back"))
            self.ui.activity_list.addItem(_("Rolled back"))
        finally:
            self.refresh()

    def _activity_text(self, result, items=None):
        index = result.get('index') if isinstance(result, dict) else None
        name = result.get('op') if isinstance(result, dict) else None
        if not name:
            if items is None and self.runner is not None:
                items = getattr(self.runner, 'items', None) or []
            if items and type(index) is int and 0 <= index < len(items) and isinstance(items[index], dict):
                name = items[index].get('op')
        return "#%s %s: %s (rev %s)" % (index, name or _("operation"), result.get('status'),
                                       result.get('revision'))

    def _on_completed(self, result):
        self._handle_result(result)
        capture = result.get('capture')
        if isinstance(capture, dict) and capture.get('png'):
            self.show_capture(capture)
        self._replay_count += 1
        self.refresh()

    def _handle_result(self, result, items=None):
        runner = self.runner
        text = self._activity_text(result, items if items is not None else
                                   getattr(runner, 'items', None) if runner is not None else None)
        self.activity.append(text)
        self.ui.activity_list.addItem(text)
        if isinstance(result, dict) and result.get('status') == 'error':
            self._set_error(result.get('message', ''))

    def show_capture(self, frame):
        image = QtGui.QImage()
        if not image.loadFromData(frame.get('png', b'')):
            return False
        pixmap = QtGui.QPixmap.fromImage(image).scaled(
            240, 180, QtCore.Qt.AspectRatioMode.KeepAspectRatio,
            QtCore.Qt.TransformationMode.SmoothTransformation)
        self.ui.capture_label.setPixmap(pixmap)
        return True

    def refresh(self):
        runner = self.runner
        if runner is not None:
            runner.mcp_profile = self.ui.mcp_profile_combo.currentData()
        target = getattr(runner, 'target', None) if runner is not None else None
        external_enabled = bool(runner is not None
                                and (self._mcp_connected() or getattr(runner, 'external', False)))
        self._refresh_mcp_status(runner, target, external_enabled)
        active = runner is not None and bool(getattr(runner, 'session', None))
        self._refresh_pause()
        if active and self._runner_connected is runner:
            self._playback_timer.start()
        else:
            self._playback_timer.stop()
        for button in (self.ui.step_button, self.ui.stop_button, self.ui.rollback_button):
            button.setEnabled(active)
        self.ui.grouped_cb.setEnabled(not active)
        self.ui.recording_button.setEnabled(active)
        self.ui.save_recording_button.setEnabled(getattr(runner, 'recording', None) is not None)
        self.ui.replay_button.setEnabled(runner is not None and not active)
        self.ui.back_button.setEnabled(active and getattr(runner, 'replay_units', None) is not None
                                       and bool(runner.results))
        if runner is not None:
            with QtCore.QSignalBlocker(self.ui.mode_combo):
                found = self.ui.mode_combo.findData(str(getattr(runner, 'mode', 'live')))
                if found >= 0:
                    self.ui.mode_combo.setCurrentIndex(found)
            with QtCore.QSignalBlocker(self.ui.speed_spin):
                self.ui.speed_spin.setValue(int(getattr(runner, 'interval', 250)))
            with QtCore.QSignalBlocker(self.ui.highlight_cb):
                self.ui.highlight_cb.setChecked(bool(getattr(runner, 'highlight', True)))
            with QtCore.QSignalBlocker(self.ui.follow_cb):
                self.ui.follow_cb.setChecked(bool(getattr(runner, 'follow', False)))
            with QtCore.QSignalBlocker(self.ui.outline_cb):
                self.ui.outline_cb.setChecked(bool(getattr(runner, 'outline_enabled', False)))
            with QtCore.QSignalBlocker(self.ui.grouped_cb):
                self.ui.grouped_cb.setChecked(bool(getattr(runner, 'grouped_undo', True)))
            permissions = getattr(runner, 'permissions', {})
            local = getattr(runner, 'replay_permissions', {})
            for key, checkbox in self.ui.replay_permissions.items():
                with QtCore.QSignalBlocker(checkbox):
                    checkbox.setChecked(bool(local.get(key, False)))
            for key, widget in PERMISSION_WIDGETS:
                checkbox = getattr(self.ui, widget)
                with QtCore.QSignalBlocker(checkbox):
                    checkbox.setChecked(bool(permissions.get(key, False)))
            items = getattr(runner, 'items', None) or []
            results = getattr(runner, 'results', None) or []
            self.ui.progress_bar.setRange(0, max(1, len(items)))
            self.ui.progress_bar.setValue(min(len(results), max(1, len(items))))
        if runner is not None:
            self._refresh_objects()

    def _refresh_objects(self):
        try:
            names = list(self.app.collection.get_names())
        except (TypeError, AttributeError):
            names = []
        current = self.ui.object_combo.currentText()
        self.ui.object_combo.clear()
        self.ui.object_combo.addItems([str(name) for name in names])
        if current:
            found = self.ui.object_combo.findText(current)
            if found >= 0:
                self.ui.object_combo.setCurrentIndex(found)

    def _confirm_dialog(self, text):
        answer = QtWidgets.QMessageBox.question(
            self, _("Automation"), text,
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No)
        return answer == QtWidgets.QMessageBox.StandardButton.Yes

    def _editing_blocked(self, what):
        # Mirror AppObjectOps.on_delete: project objects change only outside the editors,
        # and never underneath a pending automation session.
        if getattr(self.app, 'call_source', 'app') != 'app':
            self._set_error(_("%s is not available while editing. Finish editing first.") % what)
            return True
        runner = self.runner
        if runner is not None and getattr(runner, 'session', None):
            self._set_error(_("%s is not available during an automation session.") % what)
            return True
        return False

    def _fetch_object(self, name):
        try:
            return self.app.collection.get_by_name(name)
        except Exception:
            return None

    def delete_object(self, name, confirm=None):
        runner = self.runner
        if runner is None or not runner.permissions.get('delete_object', False):
            self._set_error(_("Object deletion is not permitted."))
            return False
        if self._editing_blocked(_("Object deletion")):
            return False
        obj = self._fetch_object(name)
        if obj is None:
            self._set_error(_("Object not found: %s") % name)
            return False
        if confirm is None:
            confirm = self._confirm_dialog
        if not confirm(_("Delete project object '%s'?") % name):
            return False
        # The modal may have changed permissions, editing state or the exact object.
        if self.runner is not runner or not runner.permissions.get('delete_object', False):
            self._set_error(_("Object deletion is not permitted."))
            return False
        if self._editing_blocked(_("Object deletion")):
            return False
        if self._fetch_object(name) is not obj:
            self._set_error(_("Object changed while confirming deletion: %s") % name)
            return False
        # The low-level delete refuses while a script pumps events: guard BEFORE the
        # history step so a refusal never leaves a phantom undo entry.
        if getattr(self.app, '_script_event_pump', False) is True:
            self._set_error(_("Stop the running script before deleting objects."))
            return False
        ops = getattr(self.app, 'object_ops', None)
        sender_job = getattr(ops, 'sender_job_uses', None) if ops is not None else None
        if callable(sender_job):
            try:
                busy = sender_job([obj])
            except Exception:
                busy = False
            if busy is True:
                self._set_error(_("A job of this object is running."))
                return False
        # The normal project-history path (AppObjectOps.on_delete): record, then delete
        # the exact confirmed object only — the current selection is never touched.
        # App.delete_objects_now discards the result, so call the ops deleter when
        # present and propagate its 'fail' instead of reporting success.
        history_of(self.app).record_delete("%s: %s" % (_("Delete"), name), [obj])
        deleter = getattr(ops, 'delete_objects_now', None) if ops is not None else None
        if not callable(deleter):
            deleter = self.app.delete_objects_now
        return deleter([obj]) != 'fail'

    def _export_file(self, path, obj=None, name=None):
        # The real disk path (local_use=None): regenerates the source and writes the
        # file. local_use would only return the text and write nothing (appIO).
        handler = getattr(self.app, 'f_handlers', None)
        if handler is None or obj is None or getattr(obj, 'kind', None) != 'gerber':
            return False
        name = name or obj.obj_options.get('name')
        if not name:
            return False
        return handler.export_gerber(name, path, use_thread=False) != 'fail'

    def save_file(self, path, confirm=None, write=None, name=None):
        runner = self.runner
        if runner is None or not runner.permissions.get('save_file', False):
            self._set_error(_("File saving is not permitted."))
            return False
        # The source is the exact object selected in the panel, never runner.target:
        # it must be a committed collection object, chosen even before any session.
        selected = name if name is not None else self.ui.object_combo.currentText()
        if not selected:
            self._set_error(_("Select a Gerber object to save."))
            return False
        # Exporting needs the finished editor object: never a pending session or an
        # editor still holding provisional geometry.
        if self._editing_blocked(_("File saving")):
            return False
        obj = self._fetch_object(selected)
        if obj is None:
            self._set_error(_("Object not found: %s") % selected)
            return False
        if getattr(obj, 'kind', None) != 'gerber':
            self._set_error(_("Only Gerber objects can be saved as Gerber files: %s") % selected)
            return False
        if confirm is None:
            confirm = self._confirm_dialog
        message = _("Save file '%s'?") % path
        if os.path.exists(path):
            message += " " + _("This will replace the existing file.")
        if not confirm(message):
            return False
        if self.runner is not runner or not runner.permissions.get('save_file', False):
            self._set_error(_("File saving is not permitted."))
            return False
        if self._editing_blocked(_("File saving")):
            return False
        if self._fetch_object(selected) is not obj:
            self._set_error(_("Source object changed while confirming save: %s") % selected)
            return False
        if write is None:
            if not self._export_file(path, obj, selected):
                self._set_error(_("Export failed: %s") % path)
                return False
            return True
        try:
            result = write(path)
        except Exception as exc:
            self._set_error(str(exc))
            return False
        if result is False:
            self._set_error(_("Export failed: %s") % path)
            return False
        return True

    def _delete_clicked(self):
        name = self.ui.object_combo.currentText()
        if name:
            self.delete_object(name)
        self.refresh()

    def _save_clicked(self):
        path, _filter = QtWidgets.QFileDialog.getSaveFileName(
            self, _("Save Gerber"), "", _("Gerber (*.gbr *.gtl *.gbl);;All files (*.*)"))
        if path:
            self.save_file(path)
        self.refresh()

    def _editor(self):
        source = getattr(self.app, 'call_source', None)
        if source in ('geo_editor', 'exc_editor'):
            return getattr(self.app, source)
        editor = getattr(self.app, 'grb_editor', None)
        if editor is None or getattr(editor, 'gerber_obj', None) is None:
            return None
        return editor

    def _editor_object(self):
        field = {'geo_editor': 'fcgeometry', 'exc_editor': 'edited_obj'}.get(
            getattr(self.app, 'call_source', None), 'gerber_obj')
        editor = self.runner.gerber_editor if field == 'gerber_obj' else self._editor()
        return getattr(editor, field, None)

    def _editor_widget(self):
        field = {'geo_editor': 'geo_edit_widget', 'exc_editor': 'exc_edit_widget'}.get(
            getattr(self.app, 'call_source', None), 'grb_edit_widget')
        return getattr(self._editor().ui, field)

    def _custom_box(self):
        if getattr(self.app, 'call_source', None) in ('geo_editor', 'exc_editor'):
            return self._editor_widget().layout()
        # Installing the button only needs the editor widget to exist (it is built
        # before gerber_obj is assigned during activation); showing the panel
        # additionally requires an active edit, checked via _editor().
        editor = getattr(self.app, 'grb_editor', None)
        return getattr(getattr(editor, 'ui', None), 'custom_box', None) if editor is not None else None

    def install_editor_button(self):
        # A visible text button at the top of the editor widget's custom box: it lives
        # inside the persistent editor widget, so layout/toolbar rebuilds cannot lose it
        # (re-checked on every editor activation) and build_ui reseats carry it along.
        box = self._custom_box()
        if box is None:
            return
        if self._editor_button is not None:
            try:
                if box.indexOf(self._editor_button) >= 0:
                    return
            except (AttributeError, TypeError, RuntimeError):
                pass
        try:
            if self._editor_button is None:
                self._editor_button = FCButton(_("Automation"), bold=True)
                self._editor_button.setIcon(QtGui.QIcon(self.app.resource_location + '/automation64.png'))
                self._editor_button.setToolTip(_("Show or hide the Automation panel"))
                self._editor_button.clicked.connect(self._toggle_editor_panel)
            box.insertWidget(0, self._editor_button)
        except (AttributeError, TypeError, RuntimeError):
            self._editor_button = None

    def _remove_editor_button(self):
        button, self._editor_button = self._editor_button, None
        if button is None:
            return
        box = self._custom_box()
        if box is not None:
            try:
                box.removeWidget(button)
            except (AttributeError, TypeError, RuntimeError):
                pass
        try:
            button.deleteLater()
        except (AttributeError, RuntimeError):
            pass

    def _toggle_editor_panel(self):
        if self._editor_shown:
            self.hide_editor_panel()
        else:
            self.show_editor_panel()

    def show_editor_panel(self):
        editor = self._editor()
        box = self._custom_box()
        if editor is None or box is None:
            self.run(toggle=False)
            return
        self.install_editor_button()
        ui = getattr(self.app, 'ui', None)
        try:
            # Seat the editor widget first (the CopperPour/region pattern): the panel
            # is a child of it, so editor refreshes that reseat it keep the panel.
            widget = self._editor_widget()
            if ui.properties_scroll_area.widget() is not widget:
                ui.properties_scroll_area.takeWidget()
                ui.properties_scroll_area.setWidget(widget)
            if ui.splitter.sizes()[0] == 0:
                ui.splitter.setSizes([1, 1])
            ui.notebook.setCurrentWidget(ui.properties_tab)
        except (AttributeError, TypeError, IndexError, RuntimeError):
            pass
        try:
            if box.indexOf(self) == -1:
                at = box.indexOf(self._editor_button) + 1 if self._editor_button is not None else 0
                box.insertWidget(at, self)
        except (AttributeError, TypeError, RuntimeError):
            pass
        self._editor_shown = True
        self.ui_connect()
        self._connect_runner()
        self.refresh()
        self.show()

    def hide_editor_panel(self):
        # Detach without committing: a pending session stays on the runner until the
        # user accepts or rolls it back (normal editor exit blocks while pending).
        if not self._editor_shown:
            return
        self._editor_shown = False
        self._disconnect_runner()
        box = self._custom_box()
        if box is not None:
            try:
                box.removeWidget(self)
            except (AttributeError, TypeError, RuntimeError):
                pass
        self.hide()
        try:
            self.setParent(None)
        except (AttributeError, RuntimeError):
            pass

    def run(self, toggle=False):
        if getattr(self.app, 'plugin_tab_locked', False) is True:
            return
        if self._editor_shown:
            # The panel is embedded in the active editor: a launch from the menu
            # must keep it there. Seating it in the plugin scroll area would
            # reparent it out of the editor and leave _editor_shown stale.
            try:
                embedded = self._editor() is not None and self._custom_box() is not None
            except (AttributeError, TypeError, RuntimeError):
                embedded = False
            if embedded:
                self.show_editor_panel()
                return
            self._editor_shown = False    # the editor is gone: fall through to the normal launch
        # Editing can leave the plugin tab detached from the notebook; put it back so
        # the normal launch is visible again (the editor tools re-add it the same way).
        ui = getattr(self.app, 'ui', None)
        try:
            if ui is not None and ui.notebook.indexOf(ui.plugin_tab) == -1:
                ui.notebook.addTab(ui.plugin_tab, _("Plugin"))
        except (AttributeError, RuntimeError):
            pass
        AppTool.run(self)
        # Name the tab for this plugin, as Markers and Etch Compensation do after
        # AppTool.run(); the index is dynamic because other tabs come and go.
        # Restore a collapsed sidebar so the panel is visible again. The embedded
        # editor panel does not come through here and keeps its Editor tab.
        try:
            if ui is not None and ui.plugin_scroll_area.widget() is self:
                index = ui.notebook.indexOf(ui.plugin_tab)
                if index >= 0:
                    ui.notebook.setTabText(index, self.pluginName)
                if ui.splitter.sizes()[0] == 0:
                    ui.splitter.setSizes([1, 1])
        except (AttributeError, TypeError, IndexError, RuntimeError):
            pass
        self.ui_connect()
        self._connect_runner()
        self.refresh()

    def on_panel_replaced(self):
        # Closing the panel only drops the live signals: the pending session on
        # the runner stays recoverable and nothing is committed here.
        self._disconnect_runner()

    def confirm_panel_release(self, reason):
        return True

    def uninstall(self):
        self._clear_copied_setup()
        self._disconnect_mcp_signals()
        if self.mcp:
            self.mcp.stop()
        self.hide_editor_panel()
        self._remove_editor_button()
        self._disconnect_runner()
        # Leave child-widget slots to Qt: disconnecting their lambdas queues
        # deferred cleanup that keeps the replaced plugin alive.
        AppTool.uninstall(self)
