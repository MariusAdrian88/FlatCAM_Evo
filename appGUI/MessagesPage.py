# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# https://github.com/MariusAdrian88/FlatCAM_Evo            #
# MIT Licence                                              #
# ##########################################################

import html

from PyQt6 import QtCore, QtGui, QtWidgets

from appGUI.GUIElements import _BrowserTextEdit
from appCommon.Headless import console_write

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


class _MessagesBrowser(_BrowserTextEdit):
    """The read-only output of the Messages dock: the Tcl shell browser without its editing actions."""

    def __init__(self, app):
        super().__init__(version=str(app.version), app=app)
        # the Tcl shell browser menu without undo, redo, cut and delete: the output is read-only
        menu = QtWidgets.QMenu()
        menu.addAction(self.copy_action)
        menu.addAction(self.sel_all_action)
        menu.addAction(self.find_action)
        menu.addSeparator()
        menu.addAction(self.save_action)
        menu.addAction(self.clear_action)
        self.menu = menu

    def clear(self):
        QtWidgets.QTextEdit.clear(self)     # no Tcl banner in the Messages output

    def keyPressEvent(self, event) -> None:
        modifiers = QtWidgets.QApplication.keyboardModifiers()
        key = event.key()

        # the navigation keys scroll the output as in any read-only text
        if key in (QtCore.Qt.Key.Key_PageUp, QtCore.Qt.Key.Key_PageDown, QtCore.Qt.Key.Key_Up,
                   QtCore.Qt.Key.Key_Down, QtCore.Qt.Key.Key_Left, QtCore.Qt.Key.Key_Right,
                   QtCore.Qt.Key.Key_Home, QtCore.Qt.Key.Key_End):
            super(_BrowserTextEdit, self).keyPressEvent(event)
            return

        if modifiers == QtCore.Qt.KeyboardModifier.ControlModifier:
            if key == QtCore.Qt.Key.Key_A:
                self.selectAll()
            elif key == QtCore.Qt.Key.Key_C:
                self.copy_text()
            elif key == QtCore.Qt.Key.Key_F:
                self.find_text()
            elif key == QtCore.Qt.Key.Key_S:
                self.save_log(app=self.app)
        elif modifiers == QtCore.Qt.KeyboardModifier.ShiftModifier:
            if key == QtCore.Qt.Key.Key_Delete:
                self.clear()
        elif modifiers == QtCore.Qt.KeyboardModifier.NoModifier:
            if key == QtCore.Qt.Key.Key_S:
                self.app.ui.toggle_shell_ui()


class MessagesPage(QtWidgets.QWidget):
    """The content of the Messages dock: the Tcl shell output view without the command line and its history."""

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.front = False      # True while the dock shows this page (displayed tab or floating)
        # the messages are left to right, in a right-to-left application too (as in the Tcl shell)
        self.setLayoutDirection(QtCore.Qt.LayoutDirection.LeftToRight)

        self._browser = _MessagesBrowser(app=app)

        q_settings = QtCore.QSettings("Open Source", "FlatCAM_EVO")
        if q_settings.contains("textbox_font_size"):
            tb_fsize = q_settings.value('textbox_font_size', type=int)
        else:
            tb_fsize = 9
        self._browser.setStyleSheet("font: {0}pt \"Courier\";".format(tb_fsize))

        self._browser.setReadOnly(True)
        self._browser.document().setDefaultStyleSheet(
            self._browser.document().defaultStyleSheet() +
            "span {white-space:pre;}")
        self._browser.find_text = self.find_text
        self.setFocusProxy(self._browser)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(0)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._browser)

    def bind(self, dock) -> None:
        """Follow the dock: its visibilityChanged is true only when this page is the displayed tab (or floating)."""
        dock.visibilityChanged.connect(self._on_dock_visibility)

    def _on_dock_visibility(self, visible) -> None:
        self.front = bool(visible)

    def browser(self):
        return self._browser

    def find_text(self):
        searched_txt = self._browser.textCursor().selectedText()
        if searched_txt == '':
            searched_txt = QtWidgets.QApplication.clipboard().text()

        if self._browser.find(str(searched_txt)) is False:
            self._browser.moveCursor(QtGui.QTextCursor.MoveOperation.Start)
            self._browser.find(str(searched_txt))

    def _append_to_browser(self, style, text):
        """The same view as the Tcl shell output (TermWidget._append_to_browser)."""
        if self.app.headless_console:
            # headless mode: the widget is never shown, the console is the output
            console_write(style, text)
            return

        assert style in ('out', 'err', 'warning', 'success', 'selected')

        if style == 'selected':
            return      # the Tcl shell did not show the canvas selections: the status bar shows them

        text = html.escape(str(text)).replace('\n', '<br/>')

        colors = {'err': 'red', 'warning': '#f4b642', 'success': '#15b300'}
        if style in colors:
            idx = text.find(']')                     # the [TYPE] prefix keeps its color, the body stays bold
            mtype = text[:idx + 1].upper().replace('_NOTCL', '')
            text = '<span style="font-weight: bold; color: %s;">%s</span>' \
                   '<span style="font-weight: bold;">%s</span>' % (colors[style], mtype, text[idx + 1:])
        elif text.startswith('[log]'):
            text = '<span style="color: gray;">%s</span>' % text.replace('[log]', '', 1)
        else:
            # without span <br/> is ignored!!!
            text = '<span>%s</span>' % text

        scrollbar = self._browser.verticalScrollBar()

        # an independent cursor appends at the end without moving the current cursor or its selection
        cursor = QtGui.QTextCursor(self._browser.document())
        cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
        cursor.insertHtml(text)

        scrollbar.setValue(scrollbar.maximum())

    def append_output(self, text):
        self._append_to_browser('out', text)

    def append_error(self, text):
        self._append_to_browser('err', text)

    def append_warning(self, text):
        self._append_to_browser('warning', text)

    def append_success(self, text):
        self._append_to_browser('success', text)

    def append_selected(self, text):
        self._append_to_browser('selected', text)
