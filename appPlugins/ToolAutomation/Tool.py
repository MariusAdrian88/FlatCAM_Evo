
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
        self._last_bounds = None
        self._error_text = ""
        self._ui_connected = False
        self._runner_connected = None
        self._editor_shown = False
        self._editor_button = None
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
    def resume_button(self):
        return self.ui.resume_button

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
        except (ValueError, RuntimeError) as exc:
            self._set_error(str(exc))

    def _set_error(self, text):
        self._error_text = text
        self.ui.error_label.setText(text)

    def ui_connect(self):
        if self._ui_connected:
            return
        self.ui.pause_button.clicked.connect(lambda: self._guarded(self._pause))
        self.ui.resume_button.clicked.connect(lambda: self._guarded(self._resume))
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
        self.ui.delete_button.clicked.connect(self._delete_clicked)
        self.ui.save_button.clicked.connect(self._save_clicked)
        self._ui_connected = True

    def ui_disconnect(self):
        if not self._ui_connected:
            return
        for widget in (self.ui.pause_button, self.ui.resume_button, self.ui.step_button, self.ui.stop_button,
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
        self._last_bounds = None
        self.ui.capture_label.clear()
        self.ui.capture_label.setText(_("No capture yet"))

    def _session_started(self, session_id):
        if session_id != self._replay_key:
            self._replay_key = session_id
            self._replay_count = 0
            self._clear_session_ui()
        self.refresh()

    def _replay(self, runner):
        # Linear reconnect: replay only entries after the count already handled for
        # this session, through the same handling as live results (activity, errors,
        # bounds), then restore the latest capture preview. The log is lightweight
        # (no PNGs); the preview comes from runner.latest_capture.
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
            # Preview restore is independent of inspection bounds: the runner's
            # current outline (a later query, or none after rollback) stays as is.
            self.show_capture(latest, apply_outline=False)

    def _disconnect_runner(self):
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
        if checked and self._last_bounds is not None:
            try:
                runner.set_outline(self._last_bounds)
            except (ValueError, TypeError) as exc:
                self._set_error(str(exc))
        elif not checked:
            runner.clear_outline()

    def _grouped_changed(self, checked):
        runner = self.runner
        if runner is not None and not getattr(runner, 'session', None):
            runner.grouped_undo = bool(checked)

    def _permission_changed(self, key, checked):
        runner = self.runner
        if runner is not None:
            runner.permissions[key] = bool(checked)
        self.refresh()

    def _pause(self):
        if self.runner is not None and self.runner.session:
            self.runner.pause()
        self.refresh()

    def _resume(self):
        if self.runner is not None and self.runner.session:
            self.runner.resume()
        self.refresh()

    def _step(self):
        if self.runner is not None and self.runner.session:
            self.runner.step()
        self.refresh()

    def _stop(self):
        if self.runner is not None and self.runner.session:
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
        self._replay_count += 1
        self.refresh()

    def _handle_result(self, result, items=None):
        runner = self.runner
        text = self._activity_text(result, items if items is not None else
                                   getattr(runner, 'items', None) if runner is not None else None)
        self.activity.append(text)
        self.ui.activity_list.addItem(text)
        capture = result.get('capture') if isinstance(result, dict) else None
        bounds = None
        if isinstance(capture, dict) and capture.get('bounds') is not None:
            bounds = capture['bounds']
        elif isinstance(result, dict):
            bounds = result.get('bounds')
        if bounds is not None:
            self._last_bounds = bounds
            if self.ui.outline_cb.isChecked() and runner is not None:
                try:
                    runner.set_outline(bounds)
                except (ValueError, TypeError):
                    pass
        if isinstance(result, dict) and result.get('status') == 'error':
            self._set_error(result.get('message', ''))
        if isinstance(capture, dict) and capture.get('png'):
            self.show_capture(capture)
        self.refresh()

    def show_capture(self, frame, apply_outline=True):
        image = QtGui.QImage()
        if not image.loadFromData(frame.get('png', b'')):
            return False
        pixmap = QtGui.QPixmap.fromImage(image).scaled(
            240, 180, QtCore.Qt.AspectRatioMode.KeepAspectRatio,
            QtCore.Qt.TransformationMode.SmoothTransformation)
        self.ui.capture_label.setPixmap(pixmap)
        if isinstance(frame, dict) and frame.get('bounds') is not None:
            runner = self.runner
            if apply_outline:
                # Direct/live captures move the outline to the area actually inspected.
                self._last_bounds = frame['bounds']
                if self.ui.outline_cb.isChecked() and runner is not None:
                    try:
                        runner.set_outline(frame['bounds'])
                    except (ValueError, TypeError):
                        pass
            else:
                # Preview restore on reconnect: never revert or resurrect the outline.
                current = getattr(runner, 'outline_bounds', None) if runner is not None else None
                self._last_bounds = current if current is not None else frame['bounds']
        return True

    def refresh(self):
        runner = self.runner
        target = getattr(runner, 'target', None) if runner is not None else None
        self.ui.target_label.setText(_("Target: %s") % (target or "—"))
        self.ui.connection_label.setText(
            _("Local panel: connected") if runner is not None else _("Local panel: no automation"))
        if runner is not None:
            external = _("External access: enabled") if getattr(runner, 'external', False) \
                else _("External access: denied")
        else:
            external = _("External access: denied")
        self.ui.external_label.setText(external)
        active = runner is not None and bool(getattr(runner, 'session', None))
        for button in (self.ui.pause_button, self.ui.resume_button, self.ui.step_button,
                       self.ui.stop_button, self.ui.accept_button, self.ui.rollback_button):
            button.setEnabled(active)
        self.ui.grouped_cb.setEnabled(not active)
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
        editor = getattr(self.app, 'grb_editor', None)
        if editor is None or getattr(editor, 'gerber_obj', None) is None:
            return None
        return editor

    def _custom_box(self):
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
            if ui.properties_scroll_area.widget() is not editor.ui.grb_edit_widget:
                ui.properties_scroll_area.takeWidget()
                ui.properties_scroll_area.setWidget(editor.ui.grb_edit_widget)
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
        self.hide_editor_panel()
        self._remove_editor_button()
        self._disconnect_runner()
        self.ui_disconnect()
        AppTool.uninstall(self)
