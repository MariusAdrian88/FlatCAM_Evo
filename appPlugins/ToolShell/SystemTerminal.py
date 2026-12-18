"""Embedded system shell. No terminal dependencies are needed by the Tcl console."""

import os
import time
from functools import lru_cache

from PyQt6 import QtCore, QtGui, QtWidgets


Qt = QtCore.Qt
Key = Qt.Key
Mod = Qt.KeyboardModifier


@lru_cache(maxsize=512)
def _color(name, default):
    if name == "default":
        name = default
    elif len(name) == 6 and all(c in "0123456789abcdefABCDEF" for c in name):
        name = "#" + name
    elif name.startswith("bright"):
        return QtGui.QColor(name[6:]).lighter(150)
    elif name == "brown":
        name = "#c4a000"
    return QtGui.QColor(name)


class SystemTerminal(QtWidgets.QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled)
        self.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        metrics = self.fontMetrics()
        self.cell_width = max(1, metrics.horizontalAdvance("M"))
        self.cell_height = metrics.height()
        self.baseline = metrics.ascent()
        self.process = self.screen = None
        self.error = ""
        self.offset = 0
        self.selection = None
        self.timer = QtCore.QTimer(self)
        self.output = ""
        self.timer.timeout.connect(self._poll)
        QtWidgets.QApplication.instance().aboutToQuit.connect(self.shutdown)

    def _size(self):
        return max(2, self.width() // self.cell_width), max(2, self.height() // self.cell_height)

    def start(self):
        if self.is_running():
            return
        self.shutdown()
        self.error = ""
        self.offset = 0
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
            while time.monotonic() < deadline:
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
        except Exception as exc:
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
        super().resizeEvent(event)

    def _row(self, y):
        if self.screen.primary is None:
            y -= min(self.offset, len(self.screen.history))
        return self.screen.history[y] if y < 0 else self.screen.buffer[y]

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), QtGui.QColor("#181818"))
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
        return (max(0, min(self.screen.lines - 1, event.pos().y() // self.cell_height)),
                max(0, min(self.screen.columns - 1, event.pos().x() // self.cell_width)))

    def mousePressEvent(self, event):
        if self.screen and event.button() == Qt.MouseButton.LeftButton:
            self.selection = (self._position(event),) * 2
            self.update()

    def mouseMoveEvent(self, event):
        if self.selection:
            self.selection = self.selection[0], self._position(event)
            self.update()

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
        steps = event.angleDelta().y() // 120
        if self.screen.primary is not None:
            self._send(("\x1b[A" if steps > 0 else "\x1b[B") * abs(steps))
        else:
            self.offset = max(0, min(len(self.screen.history), self.offset + steps * 3))
            self.selection = None
            self.update()

    def event(self, event):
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
        else:
            text = special.get(key, event.text())
            if alt and not ctrl and text:
                text = "\x1b" + text
        if text:
            self.screen.send(text)
        self.update()
