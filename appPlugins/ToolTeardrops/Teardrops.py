"""Teardrop tool orchestration; geometry workers never receive live objects."""

from copy import deepcopy
import gettext
import logging

from PyQt6 import QtCore, QtWidgets
from shapely import LineString

from appTool import AppTool
from appWorkerStack import StopRequest
from appHandlers.appHistory import states_equal
from appPlugins.Common.editor_state import editor_is_open
from camlib import deepcopy_keep_geometry
from appGUI.GUIElements import VerticalScrollArea
from .TeardropsUI import TeardropsUI
from .TeardropsGen import generate
from .TeardropsHistory import apply_result

_ = gettext.gettext


class ToolTeardrops(AppTool):
    pluginName = _("Teardrops")
    completed = QtCore.pyqtSignal(object, object, object, object)

    def __init__(self, app):
        super().__init__(app)
        self._token = 0
        self._stop = None       # the StopRequest of the last Apply
        self._markers = None
        self._marker_points = ([], [])
        self.ui = TeardropsUI(self.layout, app)
        self.ui.apply_button.clicked.connect(self.on_apply)
        self.ui.clear_button.clicked.connect(self.clear_markers)
        self.ui.reset_button.clicked.connect(self.reset)
        self.ui.gerber_combo.currentIndexChanged.connect(self.cancel)
        self.completed.connect(self._on_completed, QtCore.Qt.ConnectionType.QueuedConnection)

    def run(self, toggle=True):
        if self.app.plugin_tab_locked or not self.confirm_panel_change(self.app, keep=self):
            return
        gui = self.app.ui
        if gui.splitter.sizes()[0] == 0:
            gui.splitter.setSizes([1, 1])
        index = gui.notebook.indexOf(gui.plugin_tab)
        if toggle and index >= 0 and gui.plugin_scroll_area.widget() is self:
            if gui.notebook.currentWidget() is gui.plugin_tab:
                self.on_plugin_cleanup()
                gui.notebook.setCurrentWidget(gui.properties_tab)
                gui.notebook.removeTab(index)
                return
        if index < 0:
            try:
                gui.notebook.addTab(gui.plugin_tab, _("Plugin"))
            except RuntimeError:
                gui.plugin_tab = QtWidgets.QWidget()
                gui.plugin_tab.setObjectName("plugin_tab")
                gui.plugin_tab_layout = QtWidgets.QVBoxLayout(gui.plugin_tab)
                gui.plugin_tab_layout.setContentsMargins(2, 2, 2, 2)
                gui.plugin_scroll_area = VerticalScrollArea()
                gui.plugin_tab_layout.addWidget(gui.plugin_scroll_area)
                gui.notebook.addTab(gui.plugin_tab, _("Plugin"))
        super().run()
        gui.notebook.setTabText(gui.notebook.indexOf(gui.plugin_tab), self.pluginName)

    def cancel(self, *args):
        self._token += 1
        self.ui.apply_button.setEnabled(True)

    def reset(self):
        self.cancel()
        self.clear_markers()
        self.ui.reset()

    def on_plugin_cleanup(self):
        self.cancel()
        self.clear_markers()

    def on_panel_replaced(self):
        self.on_plugin_cleanup()

    def uninstall(self):
        self.on_plugin_cleanup()
        super().uninstall()

    def set_project_collection(self, old_collection, collection):
        self.on_plugin_cleanup()
        super().set_project_collection(old_collection, collection)

    def _selected_object(self):
        return self.app.collection.get_by_name(self.ui.gerber_combo.currentText())

    def on_apply(self):
        obj = self._selected_object()
        if obj is None or obj.kind != 'gerber':
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Select a Gerber object."))
            return
        drills = None
        name = self.ui.exc_name()
        if name:
            exc = self.app.collection.get_by_name(name)
            if exc is None or exc.kind != 'excellon':
                self.app.inform.emit('[WARNING_NOTCL] %s' % _("Select an Excellon object."))
                return
            drills = [point for tool in exc.tools.values() for point in tool.get('drills', [])]
        snapshot = deepcopy_keep_geometry((obj.tools, obj.solid_geometry))
        tools, geometry = snapshot
        settings = deepcopy(self.ui.settings())
        self.cancel()
        token = self._token
        if self._stop is not None:
            self._stop.close()
        self._stop = StopRequest(self.app.cleanup)
        self.ui.apply_button.setEnabled(False)
        # References are retained only for completion validation, never passed to generate().
        def worker():
            try:
                result = generate(tools, geometry, drills, settings)
                error = None
            except Exception as err:
                result, error = None, str(err)
            self.completed.emit(token, obj, snapshot, (result, error))
        self.app.worker_task.emit({'fcn': worker, 'params': []})

    def _on_completed(self, token, obj, snapshot, outcome):
        if token != self._token:
            return
        self.ui.apply_button.setEnabled(True)
        self._stop.close()
        if self._stop.pressed or self._selected_object() is not obj:
            return
        if self.app.collection.get_by_name(obj.obj_options['name']) is not obj:
            return
        # the editor holds its own copy: its save would overwrite the teardrops
        if editor_is_open(self.app):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Save the work in Editor and try again ..."))
            return
        if not states_equal((obj.tools, obj.solid_geometry), snapshot):
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("The source changed. Apply Teardrops again."))
            return
        result, error = outcome
        if error is not None:
            self.app.inform.emit('[ERROR_NOTCL] %s' % error)
            return
        try:
            apply_result(self.app, obj, result, self.show_markers, self._marker_points)
        except Exception as err:
            logging.getLogger('base').exception("ToolTeardrops: could not apply result")
            self.app.inform.emit('[ERROR_NOTCL] %s' % str(err))
            return
        self.ui.set_results(result.generated, len(result.corrections), len(result.conflicts))

    def clear_markers(self):
        if self._markers is not None:
            self._markers.clear(update=True)
        self._marker_points = ([], [])

    def show_markers(self, corrections, conflicts):
        self.clear_markers()
        self._marker_points = (list(corrections), list(conflicts))
        if not corrections and not conflicts:
            return
        if self._markers is None:
            self._markers = self.app.plotcanvas.new_shape_collection(layers=1)
        if self._markers is None:
            return
        size = 0.3 if self.app.app_units.upper() == 'MM' else 0.012
        for points, color in ((corrections, '#FFA500FF'), (conflicts, '#FF0000FF')):
            for point in points:
                x, y = point.x, point.y
                for coords in (((x - size, y), (x + size, y)), ((x, y - size), (x, y + size))):
                    self._markers.add(LineString(coords), color=color, layer=0, update=False, tolerance=None)
        self._markers.redraw()
