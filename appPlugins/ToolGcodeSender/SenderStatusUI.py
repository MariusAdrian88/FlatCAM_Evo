# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     11/25/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################

import numpy as np
from PyQt6 import QtWidgets, QtGui, QtCore

from appGUI.GUIElements import FCButton

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext

STATE_COLORS = {
    'Idle': '#2e8b57',
    'Run': '#1e6fd9', 'Jog': '#1e6fd9', 'Home': '#1e6fd9',
    'Hold': '#d98c1e', 'Door': '#d98c1e', 'Tool': '#d98c1e',
    'Alarm': '#c0392b',
}
GREY = '#808080'
HUD_BUTTON_STYLE = """
    QPushButton, QToolButton {
        background-color: palette(button); color: palette(button-text);
        border: 1px solid palette(mid); border-radius: 6px; padding: 3px 6px;
    }
    QPushButton:checked, QToolButton:checked, QPushButton:pressed, QToolButton:pressed {
        background-color: palette(midlight);
    }
    QPushButton:disabled, QToolButton:disabled { color: palette(mid); }
    QPushButton:focus, QToolButton:focus { border: 1px solid palette(highlight); }
"""


# The background of every overlay section on Plot 3D: ONE place to tune. (r, g, b, alpha 0..1) per theme.
OVERLAY_PANEL = {
    'dark': {'fill': (200, 200, 200, 0.10), 'border': (255, 255, 255, 0.18)},
    'light': {'fill': (0, 0, 0, 0.05), 'border': (0, 0, 0, 0.15)},
}
_overlay_theme = ['light']


def set_overlay_theme(theme):
    """Pick the panel colors of the application theme (the option 'global_theme': 'dark' is the dark theme)."""
    _overlay_theme[0] = 'dark' if theme == 'dark' else 'light'


def overlay_panel_colors():
    """:return: the fill and the border QColor of an overlay section for the current theme."""
    def color(values):
        red, green, blue, alpha = values
        return QtGui.QColor(red, green, blue, int(round(alpha * 255)))

    panel = OVERLAY_PANEL[_overlay_theme[0]]
    return color(panel['fill']), color(panel['border'])


def overlay_panel_css(radius=6, padding='4px 8px'):
    """The same panel as a style sheet rule body (for a label that is not painted by _paint_hud)."""
    fill, border = overlay_panel_colors()
    return ('background-color: rgba(%d, %d, %d, %d); border: 1px solid rgba(%d, %d, %d, %d); '
            'border-radius: %dpx; padding: %s;' % (fill.red(), fill.green(), fill.blue(), fill.alpha(),
                                                   border.red(), border.green(), border.blue(), border.alpha(),
                                                   radius, padding))


def _paint_hud(widget):
    fill, border = overlay_panel_colors()
    painter = QtGui.QPainter(widget)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    painter.setPen(QtGui.QPen(border, 1))
    painter.setBrush(fill)
    painter.drawRoundedRect(QtCore.QRectF(widget.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 9, 9)


class _HudCard(QtWidgets.QFrame):
    def paintEvent(self, event):
        _paint_hud(self)


class _JogSection(_HudCard):
    """The jog pad on Plot 3D: a title row with a collapse arrow, and the pad below it."""
    collapse_toggled = QtCore.pyqtSignal(bool)

    def __init__(self, parent, body, collapsed):
        super().__init__(parent)
        self.setStyleSheet(HUD_BUTTON_STYLE)
        self.body = body
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(3, 2, 3, 3)
        layout.setSpacing(1)
        title_row = QtWidgets.QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        self.collapse_button = QtWidgets.QToolButton()
        self.collapse_button.setStyleSheet('QToolButton { border: none; background: transparent; padding: 0px; }')
        self.collapse_button.setCheckable(True)
        self.collapse_button.setAutoRaise(True)
        self.collapse_button.setToolTip(_("Collapse or expand the jog pad."))
        self.collapse_button.setAccessibleName(_("Jog pad"))
        title_row.addWidget(self.collapse_button)
        title_row.addWidget(QtWidgets.QLabel(_("Jog")), 1)
        layout.addLayout(title_row)
        layout.addWidget(body, 0, QtCore.Qt.AlignmentFlag.AlignHCenter)
        self.collapse_button.setChecked(collapsed)
        self._apply(collapsed)
        self.collapse_button.toggled.connect(self._toggled)

    @property
    def collapsed(self):
        return self.collapse_button.isChecked()

    def pad_visible(self):
        """True while the pad can be pressed."""
        return self.isVisible() and not self.collapsed and self.body.isVisible()

    def _apply(self, collapsed):
        self.collapse_button.setArrowType(
            QtCore.Qt.ArrowType.RightArrow if collapsed else QtCore.Qt.ArrowType.DownArrow)
        self.body.setVisible(not collapsed)
        self.layout().invalidate()
        self.adjustSize()

    def _toggled(self, collapsed):
        self._apply(collapsed)
        self.collapse_toggled.emit(collapsed)


class _ValueLabel(QtWidgets.QLabel):
    """A Work value that takes a click."""
    clicked = QtCore.pyqtSignal()

    def keyPressEvent(self, event):
        # Enter activates it like a click; Space stays the Hold / Resume key of the Sender
        if event.key() in (QtCore.Qt.Key.Key_Return, QtCore.Qt.Key.Key_Enter):
            self.clicked.emit()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class _VerticalToolButton(QtWidgets.QToolButton):
    def sizeHint(self):
        return super().sizeHint().transposed()

    def minimumSizeHint(self):
        return super().minimumSizeHint().transposed()

    def paintEvent(self, event):
        option = QtWidgets.QStyleOptionToolButton()
        self.initStyleOption(option)
        option.rect = QtCore.QRect(0, 0, self.height(), self.width())
        painter = QtWidgets.QStylePainter(self)
        painter.translate(0, self.height())
        painter.rotate(270)
        painter.drawComplexControl(QtWidgets.QStyle.ComplexControl.CC_ToolButton, option)


class DroPanel(QtWidgets.QFrame):
    """
    One row per axis (X, Y, Z and A when it exists), showing Work or Machine coordinates.
    compact=True: Work values only, no header.
    """
    dro_clicked = QtCore.pyqtSignal(str)
    zero_requested = QtCore.pyqtSignal(str)

    LETTERS = 'XYZA'

    def __init__(self, parent=None, compact=False):
        super().__init__(parent)
        self.compact = compact
        self._embedded = False
        self._axes = 'XYZ'
        font = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)
        font.setPointSize(16)
        font.setBold(True)
        self.setLayoutDirection(QtCore.Qt.LayoutDirection.LeftToRight)
        self.letters = {}
        self.work = {}
        self.machine = {}
        self.header = QtWidgets.QLabel()
        self.header.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.header.setVisible(not compact)
        if compact:
            layout = QtWidgets.QHBoxLayout(self)
            layout.setContentsMargins(0, 0, 0, 0)
        else:
            layout = QtWidgets.QGridLayout(self)
            layout.setContentsMargins(8, 4, 8, 4)
            layout.setVerticalSpacing(0)
            layout.addWidget(self.header, 0, 0, 1, 3)
            self.coordinate_mode_button = _VerticalToolButton()
            self.coordinate_mode_button.setStyleSheet(HUD_BUTTON_STYLE + 'QToolButton { min-width: 0px; min-height: 0px; }')
            self.coordinate_mode_button.setSizePolicy(QtWidgets.QSizePolicy.Policy.Fixed,
                                                      QtWidgets.QSizePolicy.Policy.Expanding)
            self.coordinate_mode_button.setCheckable(True)
            self.coordinate_mode_button.setText(_("Work"))
            self.coordinate_mode_button.setFixedWidth(self.coordinate_mode_button.sizeHint().width())
            self.coordinate_mode_button.setAccessibleName(_("Work"))
            self.coordinate_mode_button.setToolTip(_("Switch between work and machine coordinates"))
            self.coordinate_mode_button.toggled.connect(self._set_machine_mode)
            layout.addWidget(self.coordinate_mode_button, 2, 0, 4, 1, QtCore.Qt.AlignmentFlag.AlignLeft)
        for row, letter in enumerate(self.LETTERS, start=1):
            self.letters[letter] = QtWidgets.QLabel(letter) if compact else _ValueLabel(letter)
            if not compact:
                self.letters[letter].setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
                self.letters[letter].setAccessibleName(_("Zero %s") % letter)
                self.letters[letter].setToolTip(_("Zero work %s") % letter)
                self.letters[letter].clicked.connect(lambda axis=letter: self._emit_axis(self.zero_requested, axis))
            self.work[letter] = _ValueLabel()
            self.work[letter].setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
            self.work[letter].setAccessibleName(_("Work %s") % letter)
            self.work[letter].setFont(font)
            self.work[letter].clicked.connect(lambda axis=letter: self._emit_axis(self.dro_clicked, axis))
            self.machine[letter] = QtWidgets.QLabel()
            self.machine[letter].setFont(font)
            for label in ((self.letters[letter], self.machine[letter]) if compact else (self.machine[letter],)):
                label.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            if compact:
                layout.addWidget(self.letters[letter])
                layout.addWidget(self.work[letter])
            else:
                layout.addWidget(self.letters[letter], row + 1, 1)
                layout.addWidget(self.work[letter], row + 1, 2)
                layout.addWidget(self.machine[letter], row + 1, 2)
            self.machine[letter].setVisible(not compact)
        self.set_axes('XYZ')
        self.clear()

    def paintEvent(self, event):
        if self.compact or self._embedded:
            super().paintEvent(event)
        else:
            _paint_hud(self)

    def set_axes(self, letters):
        self._axes = letters
        for letter in self.LETTERS:
            shown = letter in letters
            self.letters[letter].setVisible(shown)
            self.work[letter].setVisible(shown and not self.machine_mode)
            self.machine[letter].setVisible(shown and self.machine_mode)
        if not self.compact:
            self.adjustSize()

    @property
    def machine_mode(self):
        return not self.compact and self.coordinate_mode_button.isChecked()

    def _emit_axis(self, signal, axis):
        if not self.machine_mode:
            signal.emit(axis)

    def _set_machine_mode(self, checked):
        self.coordinate_mode_button.setText(_("Machine") if checked else _("Work"))
        self.coordinate_mode_button.setAccessibleName(self.coordinate_mode_button.text())
        self.set_axes(self._axes)

    def set_embedded(self, embedded):
        self._embedded = embedded
        self.header.setVisible(not embedded and not self.compact)
        self.update()

    def set_values(self, work, machine, units, wcs=None, state=None, stale=False, not_homed=False):
        count = max(len(work) if work is not None else 0, len(machine) if machine is not None else 0, 3)
        self.set_axes(self.LETTERS[:max(3, min(count, 4))])
        fmt = '%.4f' if str(units).lower() in ('in', 'inch') else '%.3f'
        for index, letter in enumerate(self.LETTERS):
            for labels, values in ((self.work, work), (self.machine, machine)):
                text = '---'
                if values is not None and index < len(values) and np.isfinite(values[index]):
                    text = '%.3f°' % values[index] if letter == 'A' else fmt % values[index]  # A: degrees
                if labels[letter].text() != text:
                    labels[letter].setText(text)
        parts = (state, wcs, str(units).lower() if units else None, _("not homed") if not_homed else None)
        header = ' · '.join(str(part) for part in parts if part)
        if self.header.text() != header:
            self.header.setText(header)
        self.set_stale(stale)
        if not self.compact:
            self.adjustSize()

    def set_stale(self, stale):
        style = 'QLabel {color: %s;}' % GREY if stale else ''
        for labels in (self.work, self.machine):
            for label in labels.values():
                if label.styleSheet() != style:
                    label.setStyleSheet(style)

    def clear(self):
        self.set_values(None, None, None)


class SenderOverlay(QtCore.QObject):
    """Position live Sender controls directly over the plot viewport."""

    def __init__(self, parent, dro):
        super().__init__(parent)
        self.viewport = parent
        self.dro = dro
        self.header = None
        self.estop = None
        self.progress = None
        self.card = None
        self.jog = None
        self._jog_stop = None
        self._pending = False
        self._cleared = False
        self._filters = []
        self._watch(parent)
        self._watch(dro)

    def _watch(self, widget):
        widget.installEventFilter(self)
        self._filters.append(widget)

    def mount_controls(self, header, estop, progress=None, jog=None, jog_collapsed=False, jog_toggled=None,
                       jog_stop=None):
        """
        :param jog:           the jog pad frame: a collapsible section above the progress row.
        :param jog_collapsed: its start state.
        :param jog_toggled:   called with the collapsed state when the user collapses or expands it.
        :param jog_stop:      ends a running continuous jog: called before the section collapses or is taken down.
        """
        self.detach_controls()
        self.header, self.estop, self.progress = header, estop, progress
        self._jog_stop = jog_stop
        if jog is not None:
            self.jog = _JogSection(self.viewport, jog, jog_collapsed)
            self.jog.collapse_toggled.connect(self._jog_collapse_toggled)
            if jog_toggled is not None:
                self.jog.collapse_toggled.connect(jog_toggled)
            self._watch(self.jog)
            self.jog.show()
        self.card = _HudCard(self.viewport)
        layout = QtWidgets.QHBoxLayout(self.card)
        layout.setContentsMargins(8, 4, 8, 4)
        self.dro.set_embedded(True)
        layout.addWidget(header)
        layout.addWidget(self.dro)
        estop.setParent(self.viewport)
        if progress is not None:
            progress.setParent(self.viewport)
        for widget in [header, estop] + ([progress] if progress is not None else []) + header.findChildren(QtWidgets.QWidget):
            self._watch(widget)
        header.show()
        self.card.show()
        estop.show()
        self._position()

    def _jog_collapse_toggled(self, collapsed):
        if collapsed and self._jog_stop is not None:
            self._jog_stop()     # a continuous jog never survives the collapse of its pad
        self._position()

    def jog_pad_visible(self):
        return self.jog is not None and self.jog.pad_visible()

    def detach_controls(self):
        if self.jog is not None:
            if self._jog_stop is not None:
                self._jog_stop()     # the pad leaves the screen: its release would never come
            self.jog.hide()
            self.jog.layout().removeWidget(self.jog.body)
            self.jog.body.hide()
            self.jog.body.setParent(None)
            self.jog.deleteLater()
            self.jog = None
        self._jog_stop = None
        for widget in self._filters[2:]:
            widget.removeEventFilter(self)
        self._filters = self._filters[:2]
        if self.header is not None:
            self.header.hide()
            self.card.layout().removeWidget(self.header)
            self.header.setParent(None)
        if self.estop is not None:
            self.estop.hide()
            self.estop.setParent(None)
        if self.card is not None:
            self.card.layout().removeWidget(self.dro)
            self.dro.setParent(self.viewport)
            self.dro.set_embedded(False)
            self.dro.move(12, 12)
            self.card.hide()
            self.card.deleteLater()
        if self.progress is not None:
            self.progress.hide()
            self.progress.setParent(None)
        self.header = self.estop = self.progress = self.card = None

    def clear(self):
        self.detach_controls()
        for widget in self._filters:
            widget.removeEventFilter(self)
        self._filters = []
        if not self._cleared:
            self._cleared = True
            self.deleteLater()

    def eventFilter(self, watched, event):
        if event.type() in (QtCore.QEvent.Type.Resize, QtCore.QEvent.Type.Move,
                            QtCore.QEvent.Type.Show, QtCore.QEvent.Type.Hide,
                            QtCore.QEvent.Type.LayoutRequest, QtCore.QEvent.Type.FontChange,
                            QtCore.QEvent.Type.StyleChange):
            if not self._pending:
                self._pending = True
                QtCore.QTimer.singleShot(0, self._position)
        return False

    def _position(self):
        self._pending = False
        if self.card is None:
            return
        width, height = self.viewport.width(), self.viewport.height()
        left = min(12, max(0, width - 12))
        hint = self.card.sizeHint()
        self.card.setGeometry(left, min(12, max(0, height - 1)),
                              min(hint.width(), max(1, width - left - 12)),
                              min(hint.height(), max(1, height - 24)))
        size = self.estop.sizeHint().expandedTo(self.estop.minimumSizeHint()).expandedTo(self.estop.minimumSize())
        self.estop.resize(min(size.width(), max(1, width - 24)), size.height())
        self.estop.move(max(0, width - self.estop.width() - 12), max(0, height - self.estop.height() - 12))
        if self.progress is not None:
            available = self.estop.x() - 24
            layout = self.progress.layout()
            if layout is not None and layout.count() in (2, 3):
                spindle = layout.itemAt(0).widget() if layout.count() == 3 else None
                bar = layout.itemAt(layout.count() - 2).widget()
                time_label = layout.itemAt(layout.count() - 1).widget()
                natural_width = time_label.sizeHint().width()
                spindle_width = spindle.sizeHint().width() + layout.spacing() if spindle is not None else 0
                if spindle is not None:
                    spindle.setVisible(available >= natural_width + spindle_width)
                    if spindle.isHidden():
                        spindle_width = 0
                bar.setVisible(available >= natural_width + spindle_width + layout.spacing() + bar.minimumSizeHint().width())
                time_label.setMinimumWidth(min(natural_width, max(0, available)))
                needed = 1
                time_label.setFixedHeight(self.estop.height())
            else:
                needed = max(self.progress.minimumWidth(), self.progress.minimumSizeHint().width())
            if available >= needed and height >= self.progress.minimumSizeHint().height() + 24:
                progress_height = self.estop.height() if layout is not None else self.progress.sizeHint().height()
                self.progress.setGeometry(12, self.estop.y() if layout is not None else
                                          max(0, height - progress_height - 12), available, progress_height)
                self.progress.show()
                self.progress.raise_()
            else:
                self.progress.hide()
        if self.jog is not None:
            # just above the spindle control (the left end of the progress row), else above the E-Stop row
            anchor = self.progress.y() if self.progress is not None and self.progress.isVisible() else self.estop.y()
            hint = self.jog.sizeHint()
            jog_height = hint.height()
            jog_top = anchor - 8 - jog_height
            if jog_top >= self.card.geometry().bottom() + 8 and width >= 24 + 1:
                self.jog.setGeometry(12, jog_top, min(hint.width(), width - 24), jog_height)
                self.jog.show()
                self.jog.raise_()
            else:
                if self.jog.isVisible() and self._jog_stop is not None:
                    self._jog_stop()     # no room: the pad is hidden, a hold on it ends now
                self.jog.hide()
        self.card.raise_()
        self.estop.raise_()


class _ClickLabel(QtWidgets.QLabel):
    """A label that takes a left click; the click does not reach the widgets below it (the 3D canvas)."""
    clicked = QtCore.pyqtSignal()

    def mousePressEvent(self, event):
        event.accept()

    def mouseReleaseEvent(self, event):
        event.accept()
        if event.button() == QtCore.Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()


class SenderStatusStrip(QtWidgets.QWidget):
    """Machine state badge, 3 position readouts and the alarm row."""

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        row = QtWidgets.QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        self.state_label = QtWidgets.QLabel()
        row.addWidget(self.state_label)

        self.dro = DroPanel(compact=True)
        row.addWidget(self.dro)
        self.dro.hide()
        self.units_label = QtWidgets.QLabel()
        row.addWidget(self.units_label)
        self.wcs_label = _ClickLabel()
        self.wcs_label.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.wcs_label.setToolTip(_("Work coordinate system"))
        row.addWidget(self.wcs_label)
        row.addStretch()
        layout.addLayout(row)

        self.alarm_frame = QtWidgets.QWidget()
        self.alarm_row = QtWidgets.QHBoxLayout(self.alarm_frame)
        self.alarm_row.setContentsMargins(0, 0, 0, 0)
        self.alarm_label = QtWidgets.QLabel()
        self.alarm_label.setWordWrap(True)
        self.alarm_label.setStyleSheet("QLabel {color: #c0392b; font-weight: bold;}")
        self.alarm_row.addWidget(self.alarm_label, 1)
        layout.addWidget(self.alarm_frame)
        self.alarm_frame.setVisible(False)

        # the banner of an aborted job: latched, it does not follow the state reports
        self.recovery_frame = QtWidgets.QWidget()
        recovery_row = QtWidgets.QHBoxLayout(self.recovery_frame)
        recovery_row.setContentsMargins(0, 0, 0, 0)
        self.recovery_label = QtWidgets.QLabel()
        self.recovery_label.setWordWrap(True)
        self.recovery_label.setStyleSheet("QLabel {color: #c0392b; font-weight: bold;}")
        recovery_row.addWidget(self.recovery_label, 1)
        self.recovery_button = FCButton(_("Reset (spindle off)"))
        recovery_row.addWidget(self.recovery_button)
        layout.addWidget(self.recovery_frame)
        self.recovery_frame.setVisible(False)
        self.clear()

    def set_state(self, state):
        if state is None:
            text, color = _("Disconnected"), GREY
        else:
            text, color = state, STATE_COLORS.get(state.split(':')[0], GREY)
        self.state_label.setText(text)
        style = "QLabel {background-color: %s; color: white; font-weight: bold; padding: 2px 8px; border-radius: 6px;}" % color
        if self.state_label.styleSheet() != style:
            self.state_label.setStyleSheet(style)

    def set_position(self, pos, units):
        self.dro.set_values(pos, None, units)
        self.units_label.setText(str(units).lower() if pos is not None and units else '')

    def set_wcs(self, wcs):
        self.wcs_label.setText(wcs or '')

    def set_alarm(self, text):
        self.alarm_label.setText(text or '')
        self.alarm_frame.setVisible(bool(text))

    def set_recovery(self, text, button=True):
        """Show the latched recovery banner; None hides it. button=False: text only."""
        self.recovery_label.setText(text or '')
        self.recovery_button.setVisible(button)
        self.recovery_frame.setVisible(bool(text))

    def clear(self):
        self.set_state(None)
        self.set_position(None, None)
        self.set_wcs(None)
        self.set_alarm(None)
        self.set_recovery(None)
