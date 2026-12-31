"""Print preview controls for the central tab area."""

import sys

from PyQt6 import QtCore, QtGui, QtPrintSupport, QtWidgets

from appEditors.text_editor.page_setup import edit_margins, save_page, setup_page


class PrintPreview(QtWidgets.QWidget):
    print_requested = QtCore.pyqtSignal()

    def __init__(self, app, printer, parent=None):
        super().__init__(parent)
        self.app = app
        self.printer = printer
        self.preview = QtPrintSupport.QPrintPreviewWidget(printer, self)
        view = self.preview.findChild(QtWidgets.QGraphicsView)
        if view is not None:
            view.installEventFilter(self)
            view.viewport().installEventFilter(self)
        self.toolbar = QtWidgets.QToolBar(self)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.toolbar)
        layout.addWidget(self.preview)

        get_icon = getattr(self.app, 'get_icon', None)
        _ic = get_icon('zoom-fit-width-', 32) if callable(get_icon) else None
        self.width_action = self.toolbar.addAction(
            _ic if isinstance(_ic, QtGui.QIcon) else QtGui.QIcon(":/qt-project.org/dialogs/qprintpreviewdialog/images/zoom-fit-width-32.png"),
            _("Fit Width"), self.preview.fitToWidth)
        _ic = get_icon('zoom-fit-page-', 32) if callable(get_icon) else None
        self.page_action = self.toolbar.addAction(
            _ic if isinstance(_ic, QtGui.QIcon) else QtGui.QIcon(":/qt-project.org/dialogs/qprintpreviewdialog/images/zoom-fit-page-32.png"),
            _("Fit Page"), self.preview.fitInView)
        self.width_action.setCheckable(True)
        self.page_action.setCheckable(True)
        self.zoom = QtWidgets.QDoubleSpinBox()
        self.zoom.setDecimals(1)
        self.zoom.setRange(1, 5000)
        self.zoom.setSuffix('%')
        self.zoom.setKeyboardTracking(False)
        self.zoom.setSingleStep(10)
        self.zoom.valueChanged.connect(self.change_zoom)
        self.toolbar.addWidget(self.zoom)
        self.toolbar.addAction('−', lambda: self.change_zoom(self.zoom.value() / 1.2)).setToolTip(_("Zoom Out"))
        self.toolbar.addAction('+', lambda: self.change_zoom(self.zoom.value() * 1.2)).setToolTip(_("Zoom In"))
        self.toolbar.addSeparator()
        self.orientation = QtWidgets.QComboBox()
        self.orientation.addItems([_("Portrait"), _("Landscape")])
        self.orientation.activated.connect(self.change_orientation)
        self.toolbar.addWidget(self.orientation)
        self.toolbar.addSeparator()

        icons = QtWidgets.QStyle.StandardPixmap
        self.first = self.navigation(icons.SP_MediaSkipBackward, _("First Page"), lambda: self.go_to(1))
        self.previous = self.navigation(icons.SP_ArrowLeft, _("Previous Page"), lambda: self.go_to(self.page.value() - 1))
        self.page = QtWidgets.QSpinBox()
        self.page.setKeyboardTracking(False)
        self.page.valueChanged.connect(self.go_to)
        self.toolbar.addWidget(self.page)
        self.next = self.navigation(icons.SP_ArrowRight, _("Next Page"), lambda: self.go_to(self.page.value() + 1))
        self.last = self.navigation(icons.SP_MediaSkipForward, _("Last Page"), lambda: self.go_to(self.page.maximum()))
        self.toolbar.addSeparator()
        self.view = QtWidgets.QComboBox()
        self.view.addItems([_("Single Page"), _("Facing Pages"), _("All Pages")])
        self.view.activated.connect(self.change_view)
        self.toolbar.addWidget(self.view)
        self.toolbar.addSeparator()
        _ic = get_icon('page-setup-', 32) if callable(get_icon) else None
        self.toolbar.addAction(
            _ic if isinstance(_ic, QtGui.QIcon) else QtGui.QIcon(":/qt-project.org/dialogs/qprintpreviewdialog/images/page-setup-32.png"),
            _("Page Setup"), lambda: self.configure(setup_page))
        if sys.platform == 'darwin':
            self.toolbar.addAction(_("Margins"), lambda: self.configure(edit_margins))
        _ic = get_icon('printer-', 32) if callable(get_icon) else None
        self.toolbar.addAction(
            _ic if isinstance(_ic, QtGui.QIcon) else QtGui.QIcon(":/qt-project.org/dialogs/qprintpreviewdialog/images/printer-32.png"),
            _("Print"), lambda: self.print_requested.emit())
        self.preview.previewChanged.connect(self.update_controls)
        for keys, factor in (("Ctrl++", 1.1), ("Ctrl+=", 1.1), ("Ctrl+-", 1 / 1.1)):
            shortcut = QtGui.QShortcut(QtGui.QKeySequence(keys), self)
            shortcut.setContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(lambda factor=factor: self.change_zoom(self.zoom.value() * factor))

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QtCore.QEvent.Type.Wheel, QtCore.QEvent.Type.KeyPress) and (
                event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier):
            if kind == QtCore.QEvent.Type.Wheel:
                delta = event.angleDelta().y() or event.pixelDelta().y()
                if delta:
                    self.change_zoom(self.zoom.value() * (1.1 if delta > 0 else 1 / 1.1))
                event.accept()
                return True
            if event.key() in (QtCore.Qt.Key.Key_Plus, QtCore.Qt.Key.Key_Equal):
                self.change_zoom(self.zoom.value() * 1.1)
                event.accept()
                return True
            if event.key() == QtCore.Qt.Key.Key_Minus:
                self.change_zoom(self.zoom.value() / 1.1)
                event.accept()
                return True
        return super().eventFilter(watched, event)

    def navigation(self, icon, label, callback):
        return self.toolbar.addAction(self.style().standardIcon(icon), label, callback)

    def configure(self, configure_page):
        if configure_page(self.printer, getattr(self.app, 'app_units', 'MM'), self):
            self.refresh()

    def change_orientation(self, index):
        self.preview.setOrientation(QtGui.QPageLayout.Orientation(index))
        save_page(self.printer)
        self.update_controls()

    def change_view(self, index):
        self.preview.setViewMode(self.preview.ViewMode(index))
        self.update_controls()

    def change_zoom(self, percent):
        self.preview.setZoomFactor(max(self.zoom.minimum(), min(self.zoom.maximum(), percent)) / 100)
        self.update_controls()

    def go_to(self, number):
        self.preview.setCurrentPage(number)
        self.update_controls()

    def update_controls(self):
        count = max(1, self.preview.pageCount())
        current = self.preview.currentPage()
        with QtCore.QSignalBlocker(self.page), QtCore.QSignalBlocker(self.zoom):
            self.page.setMaximum(count)
            self.page.setSuffix(' / %d' % count)
            self.page.setValue(current)
            self.zoom.setValue(self.preview.zoomFactor() * 100)
        self.orientation.setCurrentIndex(self.printer.pageLayout().orientation().value)
        self.width_action.setChecked(self.preview.zoomMode() == self.preview.ZoomMode.FitToWidth)
        self.page_action.setChecked(self.preview.zoomMode() == self.preview.ZoomMode.FitInView)
        navigating = self.preview.viewMode() != self.preview.ViewMode.AllPagesView
        self.page.setEnabled(navigating)
        self.first.setEnabled(navigating and current > 1)
        self.previous.setEnabled(navigating and current > 1)
        self.next.setEnabled(navigating and current < count)
        self.last.setEnabled(navigating and current < count)

    def refresh(self):
        view = self.preview.findChild(QtWidgets.QGraphicsView)
        if view:
            position = view.horizontalScrollBar().value(), view.verticalScrollBar().value()
        self.preview.updatePreview()
        if view:
            view.horizontalScrollBar().setValue(position[0])
            view.verticalScrollBar().setValue(position[1])
        self.update_controls()
