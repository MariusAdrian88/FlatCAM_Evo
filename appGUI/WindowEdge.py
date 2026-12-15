# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# License:  MIT Licence                                    #
# ##########################################################
"""
A 1 px edge for the dialog windows on Linux. Qt's client-side Wayland frame has no visible edge on a dark desktop: the
window needs a line a small step away from its own color.
"""

from PyQt6 import QtCore, QtGui, QtWidgets
from PyQt6.QtCore import Qt, QEvent

EDGE_PROPERTY = 'fc_edge'
EDGE_APPLIED = '_fc_edge_applied'


class WindowEdgeFilter(QtCore.QObject):
    """
    An application event filter: when a dialog window is shown, its own style sheet gets one rule with a property
    selector, so only that window (no child widget) draws the border and no existing rule changes. Nothing is set on
    the application, so the widgets keep the native style in the 'default' styling mode.
    """

    WINDOW_TYPES = (Qt.WindowType.Dialog, Qt.WindowType.Window)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Show and isinstance(obj, QtWidgets.QWidget) and obj.isWindow():
            self.apply_edge(obj)
        return False

    @classmethod
    def wants_edge(cls, widget):
        """True for a top-level window that has the native (client-side) frame and is no popup or main window."""
        flags = widget.windowFlags()
        if flags & Qt.WindowType.FramelessWindowHint:
            return False
        if Qt.WindowType(flags & Qt.WindowType.WindowType_Mask) not in cls.WINDOW_TYPES:
            return False
        return not isinstance(widget, (QtWidgets.QMainWindow, QtWidgets.QDockWidget, QtWidgets.QMenu,
                                       QtWidgets.QSplashScreen))

    @classmethod
    def apply_edge(cls, widget):
        if widget.property(EDGE_APPLIED) or not cls.wants_edge(widget):
            return
        widget.setProperty(EDGE_APPLIED, True)
        color = widget.palette().color(QtGui.QPalette.ColorRole.Window)
        edge = color.lighter(130) if color.lightness() < 128 else color.darker(112)
        widget.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        widget.setProperty(EDGE_PROPERTY, True)
        rule = '\n*[%s="true"] { border: 1px solid %s; }' % (EDGE_PROPERTY, edge.name())
        widget.setStyleSheet(widget.styleSheet() + rule)
