# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# https://github.com/MariusAdrian88/FlatCAM_Evo            #
# MIT Licence                                              #
# ##########################################################

import sys

from PyQt6 import QtCore, QtWidgets, sip

from appGUI.GUIElements import FCDock

_BOTTOM = QtCore.Qt.DockWidgetArea.BottomDockWidgetArea


class DockTabs:
    """The docks of the lower group: the home dock (the Messages dock) and its tab docks, each a native Qt dock.

    The main window (docking options set by MainGUI) does the reorder, drag out, drag in and the transfer between
    groups. The bottom area is the home position: the close of a dock that is floating or at another edge puts it at
    the bottom (as a tab of a dock that is there, else alone); the close of a dock at the bottom does nothing. Only
    the group toggle hides the docks. A dock that is a tab at the bottom has no title bar: its tab is the handle.
    """

    def __init__(self, window: QtWidgets.QMainWindow, home: FCDock):
        self.window = window
        self.home = home
        self.docks = []
        self._parked = set()     # tab docks hidden together with the group
        self._bars_pending = False
        self._guards = []
        # the dock layout of the main window changes on its LayoutRequest: the tab lists are current only after it
        self._guards.append(_BarGuard(window, self))     # a Python reference: else the Python filter is collected
        window.installEventFilter(self._guards[-1])
        self._follow(home)

    def add(self, name: str, title: str, widget: QtWidgets.QWidget) -> FCDock:
        """A new tab dock in the home group."""
        dock = FCDock(title)
        dock.setObjectName(name)
        dock.setAllowedAreas(QtCore.Qt.DockWidgetArea.AllDockWidgetAreas)
        dock.setFeatures(QtWidgets.QDockWidget.DockWidgetFeature.DockWidgetMovable |
                         QtWidgets.QDockWidget.DockWidgetFeature.DockWidgetFloatable |
                         QtWidgets.QDockWidget.DockWidgetFeature.DockWidgetClosable)
        dock.setWidget(widget)
        self.window.addDockWidget(_BOTTOM, dock)
        self.window.tabifyDockWidget(self.home, dock)
        dock.setVisible(not self.home.isHidden())     # isHidden: true only after an explicit hide, not before show
        self.home.raise_()                            # the home dock stays the front (default) tab
        self.docks.append(dock)
        self._follow(dock)
        return dock

    def _follow(self, dock: FCDock) -> None:
        dock.close_callback = lambda: self._on_close(dock)
        dock.dockLocationChanged.connect(self._schedule_title_bars)
        dock.topLevelChanged.connect(self._schedule_title_bars)
        dock.visibilityChanged.connect(self._schedule_title_bars)
        self._guards.append(_BarGuard(dock, self))
        dock.installEventFilter(self._guards[-1])
        self._schedule_title_bars()

    def _at_bottom(self, dock) -> bool:
        # a dock in a floating group window (a drop onto a floating dock) is not a window itself, but is not in the
        # main window either: only a dock whose top-level window is the main window is docked
        return (not dock.isFloating() and dock.window() is self.window
                and self.window.dockWidgetArea(dock) == _BOTTOM)

    def _on_close(self, dock: FCDock):
        """The close never hides the dock (False vetoes it): away from the bottom, the dock moves to the bottom."""
        if not self._at_bottom(dock):
            # Qt finishes the vetoed close (and a drag) first, then the dock moves
            QtCore.QTimer.singleShot(0, lambda: self.send_to_bottom(dock))
        return False

    def send_to_bottom(self, dock: FCDock) -> None:
        """Put the dock at the bottom: a tab of a dock that is there (the home dock first), else alone."""
        if self._at_bottom(dock):
            return
        if dock.isFloating():
            dock.setFloating(False)
        others = [self.home] + [d for d in self.window.findChildren(QtWidgets.QDockWidget) if d is not self.home]
        target = next((d for d in others if d is not dock and self._at_bottom(d)
                       and (d is self.home or d.isVisible())), None)
        if target is None:
            self.window.addDockWidget(_BOTTOM, dock)
        else:
            self.window.tabifyDockWidget(target, dock)
        if target is self.home and self.home.isHidden():
            self._parked.add(dock)
            dock.hide()
        else:
            dock.show()
            dock.raise_()      # the moved dock is the displayed tab
        self._schedule_title_bars()

    def in_home_group(self, dock) -> bool:
        """True for the home dock and the docks tabbed with it (a dock hidden with the group counts)."""
        # Qt lists only visible docks in tabifiedDockWidgets: the parked ones are tracked here
        return dock is self.home or dock in self._parked or dock in self.window.tabifiedDockWidgets(self.home)

    def is_group_visible(self) -> bool:
        """True while the group is shown: the home dock is explicitly hidden only together with the group.

        A tab dock behind the front tab reports not visible, so the group state cannot be read from it.
        """
        return not self.home.isHidden()

    def set_group_visible(self, visible: bool) -> None:
        """Show or hide the home dock and every tab dock in its group; showing raises the home dock."""
        if visible:
            self.home.show()
            for dock in self.docks:
                if dock in self._parked:
                    dock.show()
            self._parked.clear()
            self.home.raise_()
        else:
            for dock in self.docks:
                if self.in_home_group(dock) and dock not in self._parked:
                    self._parked.add(dock)
                    dock.hide()
            self.home.hide()

    def regroup(self) -> None:
        """Every tab dock goes back into the home group (after the saved layout is restored).

        A restore can split off a parked (hidden) dock too, and Qt does not list hidden docks as tabified: so each
        dock is tabbed again, without a raise, and the home dock stays the front tab.
        """
        home_shown = not self.home.isHidden()
        for dock in self.docks:
            if dock.isFloating():
                dock.setFloating(False)
            self.window.tabifyDockWidget(self.home, dock)
            if home_shown:
                self._parked.discard(dock)
                dock.show()
            else:
                self._parked.add(dock)
                dock.hide()
        if home_shown:
            self.home.raise_()
        self._schedule_title_bars()

    def _schedule_title_bars(self, *args) -> None:
        # the dock signals come in bursts (and from a title bar change itself): one update after them
        if not self._bars_pending:
            self._bars_pending = True
            QtCore.QTimer.singleShot(0, self.update_title_bars)

    def update_title_bars(self) -> None:
        """A dock that is a tab at the bottom shows no title bar; floating, alone or at another edge it shows one."""
        self._bars_pending = False
        # A queued update can outlive the window or a dock during Qt teardown.
        if sip.isdeleted(self.window):
            return
        for dock in [self.home] + self.docks:
            if sip.isdeleted(dock):
                continue
            hide = self._at_bottom(dock) and bool(self.window.tabifiedDockWidgets(dock))
            bar = dock.titleBarWidget()
            if hide and bar is None:
                dock.setTitleBarWidget(QtWidgets.QWidget(dock))     # an empty widget: a title bar of no height
            elif not hide and bar is not None:
                _show_bar(dock)


def _show_bar(dock) -> None:
    bar = dock.titleBarWidget()
    dock.setTitleBarWidget(None)
    bar.deleteLater()
    if dock.isWindow():
        _dark_native_frame(dock)


def _dark_native_frame(dock) -> None:
    """Give a floating dock the dark native frame of the Windows dark theme.

    Qt sets it only when it creates the native window: a dock that floated with the empty title bar was created with
    no frame, and the frame it gets when the title bar comes back is light.
    """
    if sys.platform != 'win32':
        return
    import ctypes
    dark = ctypes.c_int(QtWidgets.QApplication.styleHints().colorScheme() == QtCore.Qt.ColorScheme.Dark)
    handle = ctypes.c_void_p(int(dock.winId()))
    ctypes.windll.dwmapi.DwmSetWindowAttribute(handle, 20, ctypes.byref(dark), ctypes.sizeof(dark))   # dark mode
    # SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED: repaint the frame now
    ctypes.windll.user32.SetWindowPos(handle, None, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)


class _BarGuard(QtCore.QObject):
    """A dock outside the main window gets its title bar back at once: without it the window has no handle.

    On the main window it only asks for a title bar update after each dock layout change.
    """

    def __init__(self, watched, tabs):
        super().__init__(watched)
        self.tabs = tabs

    def eventFilter(self, watched, event):
        if watched is self.tabs.window:
            if event.type() == QtCore.QEvent.Type.LayoutRequest:
                self.tabs._schedule_title_bars()     # runs after the main window has done the layout request
            elif event.type() == QtCore.QEvent.Type.ChildPolished:
                child = event.child()
                if isinstance(child, QtWidgets.QTabBar) and not child.property('_dock_tabs_watched'):
                    child.setProperty('_dock_tabs_watched', True)
                    guard = _TabDragGuard(child, self.tabs)
                    self.tabs._guards.append(guard)     # a Python reference: else the Python filter is collected
                    child.installEventFilter(guard)
            return False
        if event.type() in (QtCore.QEvent.Type.ParentChange, QtCore.QEvent.Type.Show):
            if watched.titleBarWidget() is not None and watched.window() is not self.tabs.window:
                _show_bar(watched)
            self.tabs._schedule_title_bars()
        return False


class _TabDragGuard(QtCore.QObject):
    """On a dock tab bar of the main window: the title bars come back before a tab drag floats its dock.

    Qt makes the native window of the floating dock at the drag start, with its frame and theme. A dock that still
    has the empty title bar then gets no frame, and a bar added later gets a frame without the theme. The filter sees
    the mouse move before the tab bar, so the bars are back when the tab bar starts the drag.
    """

    def __init__(self, tab_bar, tabs):
        super().__init__(tab_bar)
        self.tabs = tabs
        self.armed = False

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind == QtCore.QEvent.Type.MouseButtonPress and event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.armed = True
        elif kind == QtCore.QEvent.Type.MouseMove and self.armed:
            # the same limit as the tab bar of QMainWindow (GroupedDragging): out of it, the dock drag starts
            offset = (QtWidgets.QApplication.startDragDistance() + 1) * 3
            area = watched.rect().adjusted(-offset, -offset, offset, offset)
            if not area.contains(event.position().toPoint()):
                self.armed = False
                for dock in [self.tabs.home] + self.tabs.docks:
                    if dock.titleBarWidget() is not None and not dock.isWindow():
                        _show_bar(dock)
        elif kind == QtCore.QEvent.Type.MouseButtonRelease:
            self.armed = False
            self.tabs._schedule_title_bars()
        return False
