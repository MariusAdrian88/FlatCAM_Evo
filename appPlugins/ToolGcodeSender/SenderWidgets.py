# ##########################################################
# FlatCAM Evo: PCB CAM software                            #
# File Author: Marius Adrian Stanciu (c)                   #
# MIT Licence                                              #
# ##########################################################

from PyQt6 import QtCore, QtWidgets


class NoWheelValue(QtCore.QObject):
    """
    A spin box takes no mouse wheel: for the value field of a small dialog, which has the focus at open.
    Install it on 1 spin box, or use it as a context around a static input dialog.
    """

    def eventFilter(self, obj, event):
        if event.type() == QtCore.QEvent.Type.Wheel and isinstance(obj, QtWidgets.QAbstractSpinBox):
            event.ignore()
            return True
        return False

    def __enter__(self):
        QtWidgets.QApplication.instance().installEventFilter(self)
        return self

    def __exit__(self, *exc):
        QtWidgets.QApplication.instance().removeEventFilter(self)


class NoWheelTabBar(QtWidgets.QTabBar):
    """A tab bar that the mouse wheel switches only with the focus, so a scroll over it changes no page."""

    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()
