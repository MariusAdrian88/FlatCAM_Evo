
import os

from PyQt6 import QtCore, QtGui, QtWidgets    # noqa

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
        self._last_bounds = None
        self._error_text = ""
        self._ui_connected = False
        self._runner_connected = None
        self.ui_connect()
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
        self.ui.mode_combo.currentTextChanged.connect(self._mode_changed)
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
        for signal in (self.ui.mode_combo.currentTextChanged, self.ui.speed_spin.valueChanged,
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
        self._runner_connected = runner
        if not self.activity:
            # A rebuilt panel (layout reset) shows the batch already completed.
            items = getattr(runner, 'items', None) or []
            for result in getattr(runner, 'results', None) or []:
                text = self._activity_text(result, items)
                self.activity.append(text)
                self.ui.activity_list.addItem(text)
        self.refresh()

    def _disconnect_runner(self):
        runner, self._runner_connected = self._runner_connected, None
        if runner is None:
            return
        for signal, slot in ((runner.completed, self._on_completed), (runner.finished, self.refresh)):
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass

    def _mode_changed(self, text):
        if self.runner is not None:
            self.runner.mode = text.lower()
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
        name = None
        if items is None and self.runner is not None:
            items = getattr(self.runner, 'items', None) or []
        if items and type(index) is int and 0 <= index < len(items) and isinstance(items[index], dict):
            name = items[index].get('op')
        return "#%s %s: %s (rev %s)" % (index, name or _("operation"), result.get('status'),
                                       result.get('revision'))

    def _on_completed(self, result):
        runner = self.runner
        text = self._activity_text(result, getattr(runner, 'items', None) if runner is not None else None)
        self.activity.append(text)
        self.ui.activity_list.addItem(text)
        if isinstance(result, dict) and result.get('bounds') is not None:
            self._last_bounds = result['bounds']
            if self.ui.outline_cb.isChecked() and runner is not None:
                try:
                    runner.set_outline(self._last_bounds)
                except (ValueError, TypeError):
                    pass
        if isinstance(result, dict) and result.get('status') == 'error':
            self._set_error(result.get('message', ''))
        capture = result.get('capture') if isinstance(result, dict) else None
        if isinstance(capture, dict) and capture.get('png'):
            self.show_capture(capture)
        self.refresh()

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
                mode = str(getattr(runner, 'mode', 'live')).capitalize()
                found = self.ui.mode_combo.findText(mode)
                if found >= 0:
                    self.ui.mode_combo.setCurrentIndex(found)
            with QtCore.QSignalBlocker(self.ui.speed_spin):
                self.ui.speed_spin.setValue(int(getattr(runner, 'interval', 250)))
            with QtCore.QSignalBlocker(self.ui.highlight_cb):
                self.ui.highlight_cb.setChecked(bool(getattr(runner, 'highlight', True)))
            with QtCore.QSignalBlocker(self.ui.follow_cb):
                self.ui.follow_cb.setChecked(bool(getattr(runner, 'follow', False)))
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

    def delete_object(self, name, confirm=None):
        runner = self.runner
        if runner is None or not runner.permissions.get('delete_object', False):
            self._set_error(_("Object deletion is not permitted."))
            return False
        try:
            obj = self.app.collection.get_by_name(name)
        except Exception:
            obj = None
        if obj is None:
            self._set_error(_("Object not found: %s") % name)
            return False
        if confirm is None:
            confirm = self._confirm_dialog
        if not confirm(_("Delete project object '%s'?") % name):
            return False
        self.app.delete_objects_now([obj])
        return True

    def _export_file(self, path):
        runner = self.runner
        target = getattr(runner, 'target', None) if runner is not None else None
        handler = getattr(self.app, 'f_handlers', None)
        if handler is None or not target:
            return False
        return handler.export_gerber(target, path, use_thread=False) != 'fail'

    def save_file(self, path, confirm=None, write=None):
        runner = self.runner
        if runner is None or not runner.permissions.get('save_file', False):
            self._set_error(_("File saving is not permitted."))
            return False
        if confirm is None:
            confirm = self._confirm_dialog
        message = _("Save file '%s'?") % path
        if os.path.exists(path):
            message += " " + _("This will replace the existing file.")
        if not confirm(message):
            return False
        if write is None:
            write = self._export_file
        try:
            result = write(path)
        except Exception as exc:
            self._set_error(str(exc))
            return False
        return result is not False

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

    def run(self, toggle=False):
        if getattr(self.app, 'plugin_tab_locked', False) is True:
            return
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
        self._disconnect_runner()
        self.ui_disconnect()
        AppTool.uninstall(self)
