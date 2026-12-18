"""Embedded system shell. No terminal dependencies are needed by the Tcl console."""

import os
import time
import weakref
from functools import lru_cache

from PyQt6 import QtCore, QtGui, QtWidgets


Qt = QtCore.Qt
Key = Qt.Key
Mod = Qt.KeyboardModifier


# ANSI colors readable on the dark terminal background (pyte names; "brown" is ANSI yellow)
_ANSI = {
    "black": "#000000", "red": "#cd3131", "green": "#0dbc79", "brown": "#e5e510",
    "blue": "#2472c8", "magenta": "#bc3fbc", "cyan": "#11a8cd", "white": "#e5e5e5",
    "brightblack": "#666666", "brightred": "#f14c4c", "brightgreen": "#23d18b", "brightbrown": "#f5f543",
    "brightblue": "#3b8eea", "brightmagenta": "#d670d6", "brightcyan": "#29b8db", "brightwhite": "#ffffff",
}


@lru_cache(maxsize=512)
def _color(name, default):
    if name == "default":
        name = default
    elif name in _ANSI:
        name = _ANSI[name]
    elif len(name) == 6 and all(c in "0123456789abcdefABCDEF" for c in name):
        name = "#" + name
    return QtGui.QColor(name)


FONT_FAMILIES = ("JetBrains Mono", "Cascadia Mono", "Consolas", "DejaVu Sans Mono", "Ubuntu Mono", "Menlo",
                 "SF Mono")


FONT_SIZE_RANGE = (6, 32)


def terminal_font(family="", size=10):
    """The terminal font. An empty or not installed family uses the automatic chain of FONT_FAMILIES."""
    installed = set(QtGui.QFontDatabase.families())
    if not family or family not in installed:
        family = next((name for name in FONT_FAMILIES if name in installed), None)
    if family:
        font = QtGui.QFont(family)
    else:
        font = QtGui.QFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
    try:
        size = int(size)
    except (TypeError, ValueError):
        size = 10
    font.setPointSize(min(max(size, FONT_SIZE_RANGE[0]), FONT_SIZE_RANGE[1]))
    font.setStyleHint(QtGui.QFont.StyleHint.TypeWriter)
    font.setFixedPitch(True)
    return font


class SystemTerminal(QtWidgets.QWidget):
    instances = weakref.WeakSet()

    def __init__(self, parent=None, app=None):
        """app: the application whose terminal_font_family / terminal_font_size preferences give the font."""
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled)
        family, size = "", 10
        if app is not None:
            from camlib import app_option
            family, size = app_option(app, "terminal_font_family"), app_option(app, "terminal_font_size")
        self.setFont(terminal_font(family or "", size))
        self._measure_font()
        SystemTerminal.instances.add(self)
        self.process = self.screen = None
        self.error = ""
        self.offset = 0
        self.selection = None
        self.wheel_remainder = 0  # angle delta not yet turned into a whole 120-unit step
        self.pressed_button = None  # mouse button whose press was reported to the program
        self.last_cell = None
        self.seen_history = 0
        self.setMouseTracking(True)  # DEC mode 1003 reports motion without a button
        self.scrollbar = QtWidgets.QScrollBar(Qt.Orientation.Vertical, self)
        self.scrollbar.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scrollbar.valueChanged.connect(self._scrolled)
        self.timer = QtCore.QTimer(self)
        self.output = ""
        self.timer.timeout.connect(self._poll)
        QtWidgets.QApplication.instance().aboutToQuit.connect(self.shutdown)

    def _measure_font(self):
        metrics = self.fontMetrics()
        self.cell_width = max(1, metrics.horizontalAdvance("M"))
        self.cell_height = metrics.height()
        self.baseline = metrics.ascent()

    def set_terminal_font(self, family="", size=10):
        """Apply a new font: the cell metrics, the screen and the pseudo-terminal size follow, then a repaint."""
        self.setFont(terminal_font(family, size))
        self._measure_font()
        self._refit()
        self.update()

    @classmethod
    def apply_font_preferences(cls, family, size):
        """Give every open terminal the font of the Preferences."""
        for terminal in list(cls.instances):
            terminal.set_terminal_font(family or "", size)

    def _bar_width(self):
        # the style's own extent: a stylesheet or a not yet polished widget can make sizeHint() 0 or odd
        return max(8, self.style().pixelMetric(QtWidgets.QStyle.PixelMetric.PM_ScrollBarExtent, None, self.scrollbar))

    def _place_scrollbar(self):
        width = self._bar_width()
        self.scrollbar.setGeometry(self.width() - width, 0, width, self.height())
        self.scrollbar.raise_()

    def _size(self):
        width = self.width() - self._bar_width()
        return max(2, width // self.cell_width), max(2, self.height() // self.cell_height)

    def _scrolled(self, value):
        if self.screen and self.screen.primary is None:
            self.offset = len(self.screen.history) - value
            self.selection = None
            self.update()

    def _update_scrollbar(self):
        screen = self.screen
        history = len(screen.history) if screen and screen.primary is None else 0
        self.scrollbar.blockSignals(True)
        self.scrollbar.setRange(0, history)
        self.scrollbar.setPageStep(screen.lines if screen else 1)
        self.scrollbar.setValue(history - min(self.offset, history))
        self.scrollbar.blockSignals(False)
        self.scrollbar.setEnabled(bool(history))

    def _absorb_history(self):
        # New lines went into history: keep a scrolled-back view where it is.
        if not self.screen:
            return
        added = self.screen.history_added - self.seen_history
        self.seen_history = self.screen.history_added
        if self.offset and added and self.screen.primary is None:
            self.offset = min(len(self.screen.history), self.offset + added)
        self._update_scrollbar()

    def start(self):
        if self.is_running():
            return
        self.shutdown()
        self.error = ""
        self.offset = 0
        self.seen_history = 0
        self.wheel_remainder = 0
        self.pressed_button = None
        self.selection = None
        try:
            from .TerminalProcess import UnixTerminal, WindowsTerminal
            from .TerminalScreen import TerminalScreen

            columns, rows = self._size()
            self.screen = TerminalScreen(columns, rows, self._send)
            backend = WindowsTerminal if os.name == "nt" else UnixTerminal
            self.process = backend(columns, rows)
            self.timer.start(16)
        except Exception as exc:
            self.error = str(exc)
        self._place_scrollbar()
        self._update_scrollbar()
        self.update()

    def is_running(self):
        return self.process is not None and self.process.running()

    def shutdown(self):
        self.timer.stop()
        self.output = ""
        process, self.process = self.process, None
        if process:
            try:
                process.close()
            except Exception as exc:
                self.error = str(exc)
        self.update()

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)

    def _poll(self):
        try:
            deadline = time.monotonic() + 0.008
            while time.monotonic() < deadline and self.process is not None:
                if not self.output:
                    self.output = self.process.read()
                    self.output_position = 0
                if not self.output:
                    if not self.is_running():
                        self.shutdown()
                    break
                start = self.output_position
                data = self.output[start:start + 2048]
                self.output_position += len(data)
                if self.output_position == len(self.output):
                    self.output = ""
                self.screen.feed(data)
                self.update()
            self._absorb_history()
        except Exception as exc:
            if self.process is not None:  # else _send already stopped the terminal and kept its error
                self.error = str(exc) if self.is_running() else ""
                self.shutdown()

    def _send(self, text):
        if self.process:
            try:
                self.process.write(text)
            except BufferError:
                QtWidgets.QToolTip.showText(self.mapToGlobal(self.rect().center()),
                                            self.tr("Terminal input full. Try a smaller paste."), self)
            except Exception as exc:
                self.error = str(exc)
                self.shutdown()

    def resizeEvent(self, event):
        self._place_scrollbar()
        self._refit()
        super().resizeEvent(event)

    def _refit(self):
        if self.screen:
            columns, rows = self._size()
            self.selection = None
            try:
                self.screen.resize(rows, columns)
                if self.process:
                    self.process.resize(columns, rows)
            except Exception as exc:
                self.error = str(exc)
                self.shutdown()
            self._absorb_history()

    def _row(self, y):
        if self.screen.primary is None:
            y -= min(self.offset, len(self.screen.history))
        return self.screen.history[y] if y < 0 else self.screen.buffer[y]

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), QtGui.QColor("#181818"))
        painter.setClipRect(0, 0, max(0, self.width() - self._bar_width()), self.height())  # nothing under the bar
        screen = self.screen
        if screen:
            font = self.font()
            w, h = self.cell_width, self.cell_height
            selection = sorted(self.selection) if self.selection else None
            blank = screen.default_char
            for y in range(screen.lines):
                row = self._row(y)
                for x in range(screen.columns):
                    cell = row.get(x, blank)
                    if not cell.data:  # continuation of a double-width glyph
                        continue
                    selected = selection and selection[0] <= (y, x) <= selection[1]
                    if not selected and cell.data == " " and cell.bg == "default" and not cell.reverse and not cell.underscore:
                        continue
                    fg = _color(cell.fg, "#dddddd")
                    bg = _color(cell.bg, "#181818")
                    if cell.reverse:
                        fg, bg = bg, fg
                    if selected:
                        bg = QtGui.QColor("#395e84")
                    wide = x + 1 < screen.columns and not row.get(x + 1, blank).data
                    painter.fillRect(x * w, y * h, 2 * w if wide else w, h, bg)
                    font.setBold(cell.bold)
                    font.setItalic(cell.italics)
                    font.setUnderline(cell.underscore)
                    font.setStrikeOut(cell.strikethrough)
                    painter.setFont(font)
                    painter.setPen(fg)
                    painter.drawText(x * w, y * h + self.baseline, cell.data)
            cursor = screen.cursor
            if self.process and not cursor.hidden and not self.offset:
                painter.fillRect(min(cursor.x, screen.columns - 1) * w, (cursor.y + 1) * h - 2,
                                 w, 2, QtGui.QColor("#eeeeee"))
        if self.error or (screen and not self.process):
            painter.setPen(QtGui.QColor("#ffcc88"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignBottom | Qt.TextFlag.TextWordWrap,
                             self.error or self.tr("Shell exited. Press Enter to restart."))
        painter.end()

    def _position(self, event):
        point = event.position().toPoint() if hasattr(event, "position") else event.pos()
        return (max(0, min(self.screen.lines - 1, point.y() // self.cell_height)),
                max(0, min(self.screen.columns - 1, point.x() // self.cell_width)))

    def _tracking(self):
        """The mouse tracking mode (9, 1000, 1002, 1003) the program asked for, else 0."""
        if self.screen:
            modes = self.screen.mode
            for mode in (1003, 1002, 1000, 9):
                if mode << 5 in modes:
                    return mode
        return 0

    def _reporting(self, modifiers):
        # Shift always selects locally (xterm rule). Scrolled back, the view is ours.
        return bool(self._tracking() and not self.offset and not modifiers & Mod.ShiftModifier)

    def _report(self, button, modifiers, cell, release=False, motion=False):
        mode = self.screen.mode
        code = button
        if self._tracking() != 9:
            code += 4 * bool(modifiers & Mod.ShiftModifier) + 8 * bool(modifiers & Mod.AltModifier)
            code += 16 * bool(modifiers & Mod.ControlModifier)
        code += 32 * motion
        row, column = cell[0] + 1, cell[1] + 1
        if 1006 << 5 in mode:
            self._send(f"\x1b[<{code};{column};{row}{'m' if release else 'M'}")
            return
        if release:
            code = (code & ~3) | 3
        if 1015 << 5 in mode:
            self._send(f"\x1b[{code + 32};{column};{row}M")
        else:
            self._send("\x1b[M" + chr(32 + code) + chr(32 + min(column, 223)) + chr(32 + min(row, 223)))

    @staticmethod
    def _button_code(button):
        return {Qt.MouseButton.LeftButton: 0, Qt.MouseButton.MiddleButton: 1,
                Qt.MouseButton.RightButton: 2}.get(button)

    def mousePressEvent(self, event):
        if not self.screen:
            return
        code = self._button_code(event.button())
        if code is not None and self._reporting(event.modifiers()):
            self.pressed_button = code
            self.last_cell = self._position(event)
            self._report(code, event.modifiers(), self.last_cell)
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self.selection = (self._position(event),) * 2
            self.update()

    def mouseReleaseEvent(self, event):
        code = self._button_code(event.button())
        if self.screen and code is not None and code == self.pressed_button:
            self.pressed_button = None
            if self._tracking() > 9:
                self._report(code, event.modifiers(), self._position(event), release=True)

    def mouseMoveEvent(self, event):
        if not self.screen:
            return
        mode = self._tracking()
        if mode >= 1002 and self._reporting(event.modifiers()):
            cell = self._position(event)
            if (self.pressed_button is not None or mode == 1003) and cell != self.last_cell:
                self.last_cell = cell
                self._report(3 if self.pressed_button is None else self.pressed_button,
                             event.modifiers(), cell, motion=True)
            return
        if self.selection and event.buttons() & Qt.MouseButton.LeftButton:
            self.selection = self.selection[0], self._position(event)
            self.update()

    def contextMenuEvent(self, event):
        if not self.screen or self._reporting(event.modifiers()):
            return
        menu = QtWidgets.QMenu(self)
        copy = menu.addAction(self.tr("Copy"))
        copy.setEnabled(bool(self.selection))
        copy.triggered.connect(self.copy)
        menu.addAction(self.tr("Paste")).triggered.connect(self.paste)
        menu.exec(event.globalPos())

    def focusInEvent(self, event):
        if self.screen and 1004 << 5 in self.screen.mode:
            self._send("\x1b[I")
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        if self.screen and 1004 << 5 in self.screen.mode:
            self._send("\x1b[O")
        super().focusOutEvent(event)

    def inputMethodQuery(self, query):
        if query == Qt.InputMethodQuery.ImEnabled:
            return True
        if query == Qt.InputMethodQuery.ImCursorRectangle and self.screen:
            cursor = self.screen.cursor
            return QtCore.QRect(min(cursor.x, self.screen.columns - 1) * self.cell_width,
                                cursor.y * self.cell_height, self.cell_width, self.cell_height)
        if query == Qt.InputMethodQuery.ImFont:
            return self.font()
        return super().inputMethodQuery(query)

    def copy(self):
        if self.selection:
            (top, left), (bottom, right) = sorted(self.selection)
            lines = []
            for y in range(top, bottom + 1):
                row = self._row(y)
                start = left if y == top else 0
                end = right + 1 if y == bottom else self.screen.columns
                lines.append("".join(row[x].data for x in range(start, end)).rstrip())
            QtWidgets.QApplication.clipboard().setText("\n".join(lines))

    def paste(self):
        text = QtWidgets.QApplication.clipboard().text().replace("\r\n", "\n").replace("\n", "\r")
        if self.screen and 2004 << 5 in self.screen.mode:
            text = "\x1b[200~" + text.replace("\x1b", "") + "\x1b[201~"
        self._send(text)

    def wheelEvent(self, event):
        if not self.screen:
            return
        self.wheel_remainder += event.angleDelta().y()
        steps = int(self.wheel_remainder / 120)  # whole steps, truncated toward zero
        if not steps:
            return
        self.wheel_remainder -= steps * 120
        if self._reporting(event.modifiers()):
            cell = self._position(event)
            for _ in range(abs(steps)):
                self._report(64 if steps > 0 else 65, event.modifiers(), cell)
        elif self.screen.primary is not None:
            self._send(("\x1b[A" if steps > 0 else "\x1b[B") * abs(steps))
        else:
            self._absorb_history()
            self.offset = max(0, min(len(self.screen.history), self.offset + steps * 3))
            self.selection = None
            self._update_scrollbar()
            self.update()

    def showEvent(self, event):
        self._place_scrollbar()
        super().showEvent(event)

    def event(self, event):
        if event.type() in (QtCore.QEvent.Type.StyleChange, QtCore.QEvent.Type.Polish,
                            QtCore.QEvent.Type.ParentChange):
            result = super().event(event)
            self._place_scrollbar()
            return result
        if event.type() == QtCore.QEvent.Type.ShortcutOverride:
            event.accept()
            return True
        if event.type() == QtCore.QEvent.Type.KeyPress:
            self.keyPressEvent(event)
            return True
        return super().event(event)

    def inputMethodEvent(self, event):
        self._send(event.commitString())

    def keyPressEvent(self, event):
        key, mods = event.key(), event.modifiers()
        ctrl = bool(mods & Mod.ControlModifier)
        alt = bool(mods & Mod.AltModifier)
        shift = bool(mods & Mod.ShiftModifier)
        if ctrl and shift and key == Key.Key_C:
            self.copy()
            return
        if ctrl and shift and key == Key.Key_V or shift and key == Key.Key_Insert:
            self.paste()
            return
        if not self.process and key in (Key.Key_Return, Key.Key_Enter):
            self.start()
            return
        if not self.screen:
            return
        self.offset = 0
        self.selection = None
        modifier = 1 + shift + 2 * alt + 4 * ctrl
        arrows = {Key.Key_Up: "A", Key.Key_Down: "B", Key.Key_Right: "C", Key.Key_Left: "D",
                  Key.Key_Home: "H", Key.Key_End: "F"}
        numbered = {Key.Key_Insert: 2, Key.Key_Delete: 3, Key.Key_PageUp: 5, Key.Key_PageDown: 6}
        special = {Key.Key_Tab: "\t", Key.Key_Backtab: "\x1b[Z", Key.Key_Return: "\r", Key.Key_Enter: "\r",
                   Key.Key_Backspace: "\x7f", Key.Key_Escape: "\x1b"}
        if Key.Key_F1 <= key <= Key.Key_F12:
            index = key - Key.Key_F1
            if index < 4:
                arrows[key] = "PQRS"[index]
            else:
                numbered[key] = (15, 17, 18, 19, 20, 21, 23, 24)[index - 4]
        if key in arrows:
            # ConPTY (DEC 9001) translates CSI cursor keys for the application.
            modes = self.screen.mode
            application = 1 << 5 in modes and 9001 << 5 not in modes
            prefix = "\x1bO" if application or Key.Key_F1 <= key <= Key.Key_F4 else "\x1b["
            text = (prefix if modifier == 1 else f"\x1b[1;{modifier}") + arrows[key]
        elif key in numbered:
            suffix = "" if modifier == 1 else f";{modifier}"
            text = f"\x1b[{numbered[key]}{suffix}~"
        elif ctrl and Key.Key_A <= key <= Key.Key_Z and not alt:
            text = chr(key - Key.Key_A + 1)
        elif ctrl and key == Key.Key_Space:
            text = "\0"
        elif shift and not ctrl and not alt and key in (Key.Key_Return, Key.Key_Enter):
            text = "\x1b\r"  # new line without running the command
        else:
            text = special.get(key, event.text())
            if alt and not ctrl and text:
                text = "\x1b" + text
        if text:
            self.screen.send(text)
        self._update_scrollbar()
        self.update()
