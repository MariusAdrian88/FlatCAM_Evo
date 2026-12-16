"""One central print preview following the most recently active printable tab."""

from PyQt6 import QtCore, QtWidgets, sip

from appEditors.text_editor.page_setup import create_printer
from appEditors.text_editor.preview import PrintPreview


def show_preview(app, source):
    area = app.ui.plot_tab_area
    tab = getattr(area, 'print_preview_tab', None)
    if tab is None or sip.isdeleted(tab):
        tab = LivePreview(app, area)
        area.print_preview_tab = tab
        area.addTab(tab, _("Print Preview"))
    tab.follow(source)
    if area.indexOf(tab) >= 0:
        area.setCurrentWidget(tab)
    else:
        tab.window().raise_()
        tab.window().activateWindow()


class LivePreview(PrintPreview):
    def __init__(self, app, area):
        super().__init__(app, create_printer(getattr(app, 'app_units', 'MM')), area)
        self.setObjectName('print_preview_tab')
        self.area = area
        self.history = []
        self.source = None
        self.timer = QtCore.QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.refresh)
        self.preview.paintRequested.connect(self.render_source)
        self.print_requested.connect(self.print_source)
        area.currentChanged.connect(self.tab_changed)
        # Programmatic removals don't emit the tab bar's close signal.
        self.stack = area.findChild(QtWidgets.QStackedWidget, options=QtCore.Qt.FindChildOption.FindDirectChildrenOnly)
        self.stack.widgetRemoved.connect(self.tab_removed)
        if hasattr(area, 'tab_detached'):
            area.tab_detached.connect(self.tab_detached)

    def showEvent(self, event):
        super().showEvent(event)
        view = self.preview.findChild(QtWidgets.QGraphicsView)
        if view is not None:
            view.setFocus()

    def tab_detached(self, window, name):
        for tab in self.history:
            if not sip.isdeleted(tab) and tab.window() is window:
                self.follow(tab)
                break

    def tab_changed(self, index):
        tab = self.area.widget(index)
        if callable(getattr(tab, 'render_preview', None)):
            self.follow(tab)

    def follow(self, source):
        if source is self.source:
            return
        self.timer.stop()
        if self.source is not None and not sip.isdeleted(self.source):
            editor = getattr(self.source, 'code_editor', None)
            if editor is not None and not sip.isdeleted(editor):
                editor.textChanged.disconnect(self.schedule_refresh)
            elif hasattr(self.source, 'content_changed'):
                self.source.content_changed.disconnect(self.schedule_refresh)
        self.source = source
        if source is None:
            self.preview.hide()
            self.setEnabled(False)
            return
        if source in self.history:
            self.history.remove(source)
        self.history.append(source)
        editor = getattr(source, 'code_editor', None)
        if editor is not None:
            editor.textChanged.connect(self.schedule_refresh)
        elif hasattr(source, 'content_changed'):
            source.content_changed.connect(self.schedule_refresh)
        self.setEnabled(True)
        self.preview.show()
        self.refresh()

    def schedule_refresh(self):
        self.timer.start()

    def render_source(self, printer):
        if self.source is not None and not sip.isdeleted(self.source):
            self.source.render_preview(printer)

    def print_source(self):
        if self.source is not None and not sip.isdeleted(self.source):
            self.source.handlePrint()

    def tab_removed(self, index):
        # Detaching also removes a tab, before Qt gives it a new parent.
        QtCore.QTimer.singleShot(0, self.check_tabs)

    def check_tabs(self):
        if sip.isdeleted(self.area) or self.area.print_preview_tab is not self:
            return
        if self.area.indexOf(self) < 0 and self.parent() is self.stack:
            self.area.currentChanged.disconnect(self.tab_changed)
            self.stack.widgetRemoved.disconnect(self.tab_removed)
            self.area.print_preview_tab = None
            self.follow(None)
            self.deleteLater()
            return
        detached = getattr(self.area, 'detachedTabs', {}).values()
        self.history = [tab for tab in self.history if not sip.isdeleted(tab)
                        and (self.area.indexOf(tab) >= 0 or tab.window() in detached)]
        if self.source not in self.history:
            fallback = next((self.area.widget(i) for i in range(self.area.count())
                             if callable(getattr(self.area.widget(i), 'render_preview', None))), None)
            self.follow(self.history[-1] if self.history else fallback)
