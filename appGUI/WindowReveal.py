# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# License:  MIT Licence                                    #
# ##########################################################
"""
No white flash when a dialog opens on Windows. Windows shows a new window white until its first paint, so each dialog
stays transparent until its first paint reached the screen.
"""

import weakref

from PyQt6 import QtCore, QtWidgets, sip
from PyQt6.QtCore import Qt, QEvent
from PyQt6.QtOpenGLWidgets import QOpenGLWidget


class WindowRevealFilter(QtCore.QObject):
    """An application event filter: one for all the dialogs, the message boxes and the other secondary windows."""

    WINDOW_TYPES = (Qt.WindowType.Dialog, Qt.WindowType.Window, Qt.WindowType.Tool)
    # the longest time a window can stay transparent if no paint comes, in ms
    TIMEOUT = 1000

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pending = weakref.WeakSet()

    def eventFilter(self, obj, event):
        event_type = event.type()
        if event_type == QEvent.Type.Show:
            if not event.spontaneous() and isinstance(obj, QtWidgets.QWidget) and self.wants_reveal(obj):
                self.pending.add(obj)
                obj.setWindowOpacity(0.0)
                self.reveal_later(obj, self.TIMEOUT)
        elif event_type == QEvent.Type.Paint and self.pending and obj in self.pending:
            if isinstance(obj, QtWidgets.QProgressDialog):
                # it can get only one processEvents() call before the GUI thread is busy: a later reveal is too late
                self.reveal(obj)
            else:
                # the backing store is flushed when this event ends: reveal after it
                self.reveal_later(obj, 0)
        return False

    @classmethod
    def wants_reveal(cls, widget):
        if not widget.isWindow() or widget.windowType() not in cls.WINDOW_TYPES:
            return False
        # the main window has its own native background; a floating dock can be in the middle of a drag
        if isinstance(widget, QtWidgets.QDockWidget) or widget.metaObject().className() == 'MainGUI':
            return False
        # a window that sets its own opacity (the Preferences window) keeps it
        if widget.windowOpacity() < 1.0:
            return False
        # a layered window is not safe for an OpenGL canvas
        return widget.findChild(QOpenGLWidget) is None

    def reveal_later(self, widget, delay):
        ref = weakref.ref(widget)
        QtCore.QTimer.singleShot(delay, lambda: self.reveal(ref()))

    def reveal(self, widget):
        if widget is None or widget not in self.pending:
            return
        self.pending.discard(widget)
        if not sip.isdeleted(widget):
            widget.setWindowOpacity(1.0)
