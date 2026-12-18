
import os

from PyQt6 import QtCore, QtGui, QtWidgets    # noqa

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
)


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
        self.mcp = None
        # Remote batches can start or stop without a session change or a result.
        self._playback_timer = QtCore.QTimer(self)
        self._playback_timer.setInterval(100)
        self._playback_timer.timeout.connect(self._refresh_pause)
        self.ui.mcp_button.clicked.connect(lambda: self._guarded(self._toggle_mcp))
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
    def target_label(self):
        return self.ui.target_label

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

    def _toggle_mcp(self):
        if self.mcp is None:
            from appMCP.Server import Server
            self.mcp = Server(self.app)
            self.mcp.identity.connect(self._client_changed)
            self.mcp.error.connect(self._set_error)
        if self.mcp.listener.isListening():
            self.mcp.stop()
            self.ui.mcp_button.setText(_("Start MCP"))
            for field in (self.ui.mcp_url, self.ui.mcp_token):
                field.clear()
                field.hide()
        else:
            self.mcp.start()
            self.ui.mcp_button.setText(_("Stop MCP"))
            self.ui.mcp_url.setText(self.mcp.url)
            self.ui.mcp_token.setText(self.mcp.token)
            self.ui.mcp_url.show()
            self.ui.mcp_token.show()
        self.refresh()

    def _client_changed(self, name):
        self.ui.mcp_client.setText(_("MCP client: %s") % name if name else "")
        self.refresh()

    def _permission_changed(self, key, checked):
        runner = self.runner
        if runner is not None:
            runner.permissions[key] = bool(checked)
            if not checked and self.mcp and self.mcp.stream:
                self.mcp.stream.abort()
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
        running = bool(runner and runner.session and runner.running)
        self.ui.pause_button.setEnabled(running)
        self.ui.pause_button.setText(_("Resume") if running and runner.paused else _("Pause"))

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
        if self.mcp and self.mcp.stream and self.mcp.client.session == self.runner.session:
            self.mcp.stream.abort()
        elif self.runner is not None and self.runner.session:
            self.runner.stop()
        self.refresh()

    def _accept(self):
        runner = self.runner
        if runner is not None and runner.session:
            runner.commit(runner.session)
            self.activity.append(_("Accepted"))
            self.ui.activity_list.addItem(_("Accepted"))
        self.refresh()

    def _rollback(self):
        runner = self.runner
        if runner is not None and runner.session:
            runner.rollback(runner.session)
            self.activity.append(_("Rolled back"))
            self.ui.activity_list.addItem(_("Rolled back"))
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
        target = getattr(runner, 'target', None) if runner is not None else None
        self.ui.target_label.setText(_("Target: %s") % (target or "—"))
        self.ui.connection_label.setText(
            _("Local panel: connected") if runner is not None else _("Local panel: no automation"))
        if runner is not None:
            connected = self.mcp and self.mcp.stream and self.mcp.initialized
            external = _("External access: enabled") if connected or getattr(runner, 'external', False) \
                else _("External access: denied")
        else:
            external = _("External access: denied")
        self.ui.external_label.setText(external)
        active = runner is not None and bool(getattr(runner, 'session', None))
        self._refresh_pause()
        if active and self._runner_connected is runner:
            self._playback_timer.start()
        else:
            self._playback_timer.stop()
        for button in (self.ui.step_button,
                       self.ui.stop_button, self.ui.accept_button, self.ui.rollback_button):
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
                self._editor_button = QtWidgets.QPushButton(_("Automation"))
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
        # Editing can leave the plugin tab detached from the notebook; put it back so
        # the normal launch is visible again (the editor tools re-add it the same way).
        ui = getattr(self.app, 'ui', None)
        try:
            if ui is not None and ui.notebook.indexOf(ui.plugin_tab) == -1:
                ui.notebook.addTab(ui.plugin_tab, _("Plugin"))
        except (AttributeError, RuntimeError):
            pass
        AppTool.run(self)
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
        if self.mcp:
            self.mcp.stop()
        self.hide_editor_panel()
        self._remove_editor_button()
        self._disconnect_runner()
        # Leave child-widget slots to Qt: disconnecting their lambdas queues
        # deferred cleanup that keeps the replaced plugin alive.
        AppTool.uninstall(self)
