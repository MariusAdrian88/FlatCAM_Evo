"""GUI-thread orchestration and canvas overlays for Milled Check."""

import builtins
import gettext
import logging

from PyQt6 import QtCore, QtWidgets
from shapely import LineString
from vispy.geometry import Rect

import appTranslation as fcTranslate
from appGUI.GUIElements import VerticalScrollArea
from appPlugins.ToolMilledCheck import MilledCheckGen as gen, MilledCheckJob as jobs
from appPlugins.ToolMilledCheck.MilledCheckUI import MilledCheckUI
from appTool import AppTool
from camlib import app_option
from defaults import AppDefaults

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext
log = logging.getLogger('base')


class ToolMilledCheck(AppTool):
    pluginName = MilledCheckUI.pluginName
    job_done = QtCore.pyqtSignal(int, object)

    def __init__(self, app):
        super().__init__(app)
        self._active = False
        self._run_id = 0
        self._sources = ()
        self._fingerprints = None
        self._units = None
        self._result = None
        self._markers = self._highlight = None
        self._collection = None
        self.ui = MilledCheckUI(self.layout, app)
        self.ui.gerber_combo.currentIndexChanged.connect(self._invalidate)
        self.ui.jobs_list.itemChanged.connect(self._invalidate)
        for entry in self.ui.numbers.values():
            entry.valueChanged.connect(self._invalidate)
        for entry in self.ui.toggles.values():
            entry.toggled.connect(self._invalidate)
        self.ui.check_button.clicked.connect(self._check)
        self.ui.make_button.clicked.connect(self._make_object)
        self.ui.remaining_button.clicked.connect(self._make_remaining_object)
        self.ui.clear_button.clicked.connect(self.clear_markers)
        self.ui.results_table.cellClicked.connect(self._select_row)
        self.job_done.connect(self._show_result, QtCore.Qt.ConnectionType.QueuedConnection)
        app.object_status_changed.connect(self._object_status)
        app.app_obj.object_changed.connect(self._object_changed)
        self._bind_collection(app.collection)

    def _opt(self, key):
        name = 'tools_milledcheck_' + key
        return app_option(self.app, name)

    def run(self, toggle=True, cncjob=None):
        app, ui = self.app, self.app.ui
        if app.plugin_tab_locked or not self.confirm_panel_change(app, keep=self):
            return
        index = ui.notebook.indexOf(ui.plugin_tab)
        if (toggle and cncjob is None and index >= 0 and ui.plugin_scroll_area.widget() is self
                and ui.notebook.currentWidget() is ui.plugin_tab):
            self.on_plugin_cleanup()
            ui.notebook.setCurrentWidget(ui.properties_tab)
            ui.notebook.removeTab(index)
            return
        if ui.splitter.sizes()[0] == 0:
            ui.splitter.setSizes([1, 1])
        if index < 0:
            try:
                ui.notebook.addTab(ui.plugin_tab, self.pluginName)
            except RuntimeError:
                ui.plugin_tab = QtWidgets.QWidget(objectName='plugin_tab')
                ui.plugin_tab_layout = QtWidgets.QVBoxLayout(ui.plugin_tab)
                ui.plugin_tab_layout.setContentsMargins(2, 2, 2, 2)
                ui.plugin_scroll_area = VerticalScrollArea()
                ui.plugin_tab_layout.addWidget(ui.plugin_scroll_area)
                ui.notebook.addTab(ui.plugin_tab, self.pluginName)
        super().run()
        if ui.plugin_scroll_area.widget() is not self:
            return
        ui.notebook.setTabText(ui.notebook.indexOf(ui.plugin_tab), self.pluginName)
        self._invalidate()
        self._active = True
        self._load_params()
        self._populate(cncjob=cncjob, reset=True)

    def _load_params(self):
        self._form_units = self.app.app_units.upper()
        self.ui.set_units(self._form_units)
        for key, entry in self.ui.numbers.items():
            entry.set_value(self._opt(key))
        for key, entry in self.ui.toggles.items():
            entry.setChecked(bool(self._opt(key)))

    @staticmethod
    def _is_job(obj):
        return obj.kind == 'cncjob' and str(obj.obj_options.get('type', '')).lower() == 'geometry'

    def _selection(self):
        listing = self.ui.jobs_list
        selected = tuple(item.data(QtCore.Qt.ItemDataRole.UserRole) for item in
                         (listing.item(i) for i in range(listing.count()))
                         if item.checkState() == QtCore.Qt.CheckState.Checked)
        return self.ui.gerber_combo.currentData(), selected

    def _populate(self, cncjob=None, reset=False):
        objects = self._collection.get_list()
        gerbers = [obj for obj in objects if obj.kind == 'gerber']
        candidates = [obj for obj in objects if self._is_job(obj)]
        gerber, selected = (None, ()) if reset else self._selection()
        if cncjob is not None and any(obj is cncjob for obj in candidates):
            source = cncjob.get_source_object()
            gerber = next((obj for obj in gerbers if obj is source), None)
            selected = tuple(obj for obj in candidates
                             if obj is cncjob or (gerber is not None and obj.get_source_object() is gerber))
        if reset:
            self.ui.hint_label.setText(_("Select the Gerber of this job") if cncjob is not None and gerber is None else '')
        combo, listing = self.ui.gerber_combo, self.ui.jobs_list
        with QtCore.QSignalBlocker(combo), QtCore.QSignalBlocker(listing):
            combo.clear()
            listing.clear()
            index = -1
            for row, obj in enumerate(gerbers):
                combo.addItem(obj.obj_options['name'], obj)
                if obj is gerber:
                    index = row
            combo.setCurrentIndex(index)
            selected_ids = {id(obj) for obj in selected}
            for obj in candidates:
                item = QtWidgets.QListWidgetItem(obj.obj_options['name'])
                item.setData(QtCore.Qt.ItemDataRole.UserRole, obj)
                item.setCheckState(QtCore.Qt.CheckState.Checked if id(obj) in selected_ids
                                   else QtCore.Qt.CheckState.Unchecked)
                listing.addItem(item)
        self.ui.fit_jobs_list()

    def _bind_collection(self, collection):
        for model, operation in ((self._collection, 'disconnect'), (collection, 'connect')):
            if model is not None:
                for name in ('rowsInserted', 'rowsRemoved', 'modelReset'):
                    getattr(getattr(model, name), operation)(self._collection_changed)
        self._collection = collection

    def set_project_collection(self, old_collection, collection):
        if old_collection is not collection:
            super().set_project_collection(old_collection, collection)
            self._invalidate()
            self._bind_collection(collection)
            self._populate(reset=True)

    def _collection_changed(self, *args):
        if self._active:
            if self._sources and not self._sources_current():
                self._invalidate()
            self._populate()

    def _object_status(self, obj, action, name):
        if action == 'delete_all' or action in ('delete', 'rename') and any(obj is o for o in self._sources):
            self._invalidate()
        if self._active and action == 'rename':
            self._populate()

    def _object_changed(self, obj):
        if any(obj is source for source in self._sources):
            self._invalidate()

    def _sources_current(self):
        present = {id(obj) for obj in self._collection.get_list()}
        if self._units != self.app.app_units.upper() or any(id(obj) not in present for obj in self._sources):
            return False
        return self._fingerprints == jobs.source_fingerprints(self.app, *self._selection())

    def units_changed(self):
        # The result and its markers are in the old units.
        self._invalidate()

    def _invalidate(self, *args):
        self._run_id += 1
        self._sources = ()
        self._fingerprints = None
        self._result = None
        self.clear_markers()
        self.ui.clear_result()

    def on_plugin_cleanup(self):
        self._active = False
        self._invalidate()

    def on_panel_replaced(self):
        self.on_plugin_cleanup()

    def event(self, event):
        result = super().event(event)
        if (event.type() in (QtCore.QEvent.Type.Hide, QtCore.QEvent.Type.ParentChange)
                and getattr(self, '_active', False)):
            QtCore.QTimer.singleShot(0, self._cleanup_if_detached)
        return result

    def _cleanup_if_detached(self):
        if not self._active:
            return
        ui = self.app.ui
        if ui.notebook.indexOf(ui.plugin_tab) < 0 or ui.plugin_scroll_area.widget() is not self:
            self.on_plugin_cleanup()

    def uninstall(self):
        self.on_plugin_cleanup()
        self._bind_collection(None)
        self.app.object_status_changed.disconnect(self._object_status)
        self.app.app_obj.object_changed.disconnect(self._object_changed)
        super().uninstall()

    def _check(self):
        self._invalidate()
        if not self._active:
            return
        if self._form_units != self.app.app_units.upper():
            self._load_params()
        gerber, selected = self._selection()
        params = {key: entry.get_value() for key, entry in self.ui.numbers.items()}
        params.update({key: entry.isChecked() for key, entry in self.ui.toggles.items()})
        self._sources = (gerber, *selected) if gerber is not None else ()
        self._units = self.app.app_units.upper()
        run_id = self._run_id
        # The machine profile question can run a nested event loop. Capture the token first.
        before, answers = jobs.source_fingerprints(self.app, gerber, selected)
        snapshot = jobs.prepare_snapshot(self.app, gerber, selected, params, interactive=True)
        if run_id != self._run_id or not self._active:
            return
        after, current_answers = jobs.source_fingerprints(self.app, gerber, selected)
        # Preparation can store the answer to a previously unanswered profile question.
        if before != after or any(old is not None and old != new for old, new in zip(answers, current_answers)):
            self._invalidate()
            return
        self._fingerprints = after, current_answers
        if isinstance(snapshot, gen.CheckResult):
            self._show_result(run_id, snapshot)
            return
        self._units = snapshot.units
        self.ui.summary_label.setText(_("Working..."))
        self.ui.summary_label.show()
        self.app.worker_task.emit({'fcn': self._worker, 'params': [run_id, snapshot]})

    def _worker(self, run_id, snapshot):
        def cancelled():
            return run_id != self._run_id or self.app.abort_flag

        try:
            with self.app.proc_container.new(_("Checking milled copper...")):
                result = gen.compute(snapshot, cancelled)
            if cancelled():
                result = None
        except gen.Cancelled:
            result = None
        except Exception as exc:
            log.exception('Milled Check worker failed')
            result = gen.CheckResult(error=str(exc), units=snapshot.units)
        self.job_done.emit(run_id, result)

    def _show_result(self, run_id, result):
        if run_id != self._run_id or not self._active:
            return
        if not self._sources_current():
            self._invalidate()
            return
        if result is None:
            self.ui.summary_label.setText(_("Cancelled."))
            self.ui.summary_label.show()
            return
        self.ui.show_result(result)
        if result.error is not None:
            return
        self._result = result
        if result.violations:
            self._markers = self.app.plotcanvas.new_shape_collection(layers=1)
            if self._markers:
                for violation in result.violations:
                    self._add_marker(self._markers, violation, 'marker_color', 2)
                self._markers.redraw()
                self.ui.clear_button.setEnabled(True)

    def _make_object(self):
        if not self._active or self._result is None:
            return
        if not self._sources_current():
            self._invalidate()
            return
        name = self._sources[0].obj_options['name'] + '_findings'
        jobs.make_findings_output(self.app, self._result, name, plot=True)

    def _make_remaining_object(self):
        if not self._active or self._result is None:
            return
        if not self._sources_current():
            self._invalidate()
            return
        name = self._sources[0].obj_options['name'] + '_milled'
        jobs.make_output(self.app, self._result, name, plot=True)

    def _add_marker(self, collection, violation, color, linewidth):
        x, y = violation.x, violation.y
        radius = (0.1 if linewidth == 2 else 0.15) / (25.4 if self._result.units == 'IN' else 1)
        for shape in (violation.marker.buffer(radius, quad_segs=6).boundary,
                      LineString([(x - radius, y), (x + radius, y)]),
                      LineString([(x, y - radius), (x, y + radius)])):
            collection.add(shape, color=self._opt(color), update=True, layer=0, tolerance=None, linewidth=linewidth)

    def _select_row(self, row, column):
        if self._result is None or not 0 <= row < len(self._result.violations):
            return
        if not self._sources_current():
            self._invalidate()
            return
        violation = self._result.violations[row]
        if not self._highlight:
            self._highlight = self.app.plotcanvas.new_shape_collection(layers=1)
        if self._highlight:
            self._highlight.clear(update=True)
            self._add_marker(self._highlight, violation, 'highlight_color', 4)
            self._highlight.redraw()
            self.ui.clear_button.setEnabled(True)
        x, y = violation.x, violation.y
        half = 2 / (25.4 if self._result.units == 'IN' else 1)
        self.app.plotcanvas.fit_center(loc=(x, y), rect=Rect(x - half, y - half, 2 * half, 2 * half))

    def clear_markers(self):
        for collection in (self._markers, self._highlight):
            if collection:
                collection.clear(update=True)
                collection.enabled = False
                collection.parent = None
        self._markers = self._highlight = None
        self.ui.clear_button.setEnabled(False)
