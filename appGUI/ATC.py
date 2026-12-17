"""Show ATC pocket numbers in a tool table's '#' column.

The item text stays the sequential tool ID (other code reads it back with
``int(item.text())``); a delegate only paints the ATC display string.
"""

import builtins
import gettext

from PyQt6 import QtGui, QtWidgets
from PyQt6.QtCore import Qt

from appCommon.atc import atc_number

if '_' not in builtins.__dict__:
    _ = gettext.gettext

# One dedicated role, far from the commonly used UserRole + 1, +2, ...,
# holds (painted text, the item's own tooltip). Absence means ATC is not
# shown on the item, so items ATC never touched stay untouched.
_ATC_ROLE = Qt.ItemDataRole.UserRole + 0x10000

_HEADER_TEXT = '# [ATC]'


def _physical_number(value):
    # the validated slot of a raw value: bool, a fraction and anything
    # outside 1..ATC_MAX is Auto (0); an ordinary integer argument is kept
    try:
        return atc_number({'data': {'atc_tool_number': value}})
    except (TypeError, ValueError, OverflowError):
        return 0


def _atc_state(data):
    if isinstance(data, (tuple, list)) and len(data) == 2 and \
            isinstance(data[0], str) and isinstance(data[1], str):
        return data
    return None


def atc_tool_label(sequential, number):
    physical = _physical_number(number)
    if physical:
        return '%d [ATC]' % physical
    return '%s [%s]' % (sequential, _('Auto'))


def _tooltip_text(sequential_text, physical):
    if physical:
        return '%s: %s' % (sequential_text, atc_tool_label(sequential_text, physical))
    return '%s [%s]' % (sequential_text, _('Auto'))


class _ATCDelegate(QtWidgets.QStyledItemDelegate):
    # previous_delegate paints everything but the text; restore_delegate is
    # the column's own delegate before ATC (None: no column delegate). The
    # saved_* values are what disabling restores; they are set once, when
    # this delegate is created, and never overwritten on reuse.
    def __init__(self, previous_delegate, restore_delegate, column, parent=None):
        super().__init__(parent)
        self.column = column
        self._previous_delegate = previous_delegate
        self._restore_delegate = restore_delegate
        self.saved_header_text = None
        self.saved_header_exists = True
        self.saved_width = None
        self.saved_resize_mode = None

    def initStyleOption(self, option, index):
        if self._previous_delegate is not None:
            self._previous_delegate.initStyleOption(option, index)
        else:
            super().initStyleOption(option, index)
        if index.isValid() and index.column() == self.column:
            state = _atc_state(index.data(_ATC_ROLE))
            if state is not None and state[0]:
                option.text = state[0]

    def sizeHint(self, option, index):
        previous = self._previous_delegate
        if not index.isValid() or index.column() != self.column:
            if previous is not None:
                return previous.sizeHint(option, index)
            return super().sizeHint(option, index)
        opt = QtWidgets.QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        if previous is not None:
            size = previous.sizeHint(opt, index)
        else:
            size = super().sizeHint(opt, index)
        if opt.text:
            needed = QtGui.QFontMetrics(opt.font).horizontalAdvance(opt.text) + 8
            size.setWidth(max(size.width(), needed))
        return size


def _fit_column(table, column):
    """Grow *column* (never shrink) until the header and 'Auto' fit."""
    header = table.horizontalHeader()
    width = max(
        header.sectionSizeHint(column),
        QtGui.QFontMetrics(header.font()).horizontalAdvance(_HEADER_TEXT),
        QtGui.QFontMetrics(table.font()).horizontalAdvance('9999'),
        QtGui.QFontMetrics(table.font()).horizontalAdvance(_('Auto')),
    )
    style = table.style()
    margin = style.pixelMetric(
        QtWidgets.QStyle.PixelMetric.PM_FocusFrameHMargin, None, table) + 1 if style else 1
    width += 2 * margin + 4
    if width > header.sectionSize(column):
        header.resizeSection(column, width)


def _clear_item(item):
    state = _atc_state(item.data(_ATC_ROLE))
    if state is None:
        return
    item.setToolTip(state[1])
    item.setData(_ATC_ROLE, None)


def _disable_atc_column(table, column):
    current = table.itemDelegateForColumn(column)
    if not isinstance(current, _ATCDelegate) or current.column != column:
        return  # never enabled: leave items, header, width and delegate alone

    was_blocked = table.signalsBlocked()
    table.blockSignals(True)
    try:
        for row in range(table.rowCount()):
            item = table.item(row, column)
            if item is not None:
                _clear_item(item)

        table.setItemDelegateForColumn(column, current._restore_delegate)

        header_item = table.horizontalHeaderItem(column)
        if current.saved_header_exists:
            if header_item is None:
                table.setHorizontalHeaderItem(
                    column, QtWidgets.QTableWidgetItem(current.saved_header_text or ''))
            else:
                header_item.setText(current.saved_header_text or '')
        else:
            try:
                table.setHorizontalHeaderItem(column, None)
            except (TypeError, RuntimeError):
                if header_item is not None:
                    header_item.setText('')

        header = table.horizontalHeader()
        if current.saved_resize_mode is not None:
            header.setSectionResizeMode(column, current.saved_resize_mode)
        if current.saved_width is not None:
            header.resizeSection(column, current.saved_width)

        current.setParent(None)  # detach ours so it is freed, not accumulated
    finally:
        table.blockSignals(was_blocked)


def set_atc_column(table, enabled, numbers, column=0):
    """Paint ATC numbers in *table*'s *column* when *enabled* is True.

    *numbers* holds one physical pocket per row (0 or None means Auto);
    rows past its end are left untouched. Disabling restores the header,
    width, resize mode, delegate and tooltips from before enabling.
    """
    if enabled is not True:
        _disable_atc_column(table, column)
        return

    values = [] if numbers is None else list(numbers)

    was_blocked = table.signalsBlocked()
    table.blockSignals(True)
    try:
        current = table.itemDelegateForColumn(column)
        if isinstance(current, _ATCDelegate) and current.column == column:
            delegate = current
        else:
            header = table.horizontalHeader()
            header_item = table.horizontalHeaderItem(column)
            delegate = _ATCDelegate(
                current if current is not None else table.itemDelegate(),
                current, column, parent=table)
            delegate.saved_header_text = header_item.text() if header_item is not None else None
            delegate.saved_header_exists = header_item is not None
            delegate.saved_width = header.sectionSize(column)
            delegate.saved_resize_mode = header.sectionResizeMode(column)
            table.setItemDelegateForColumn(column, delegate)

        # On every refresh: the header may have been recreated since the
        # delegate was installed (e.g. by setHorizontalHeaderLabels()).
        header_item = table.horizontalHeaderItem(column)
        if header_item is None:
            table.setHorizontalHeaderItem(column, QtWidgets.QTableWidgetItem(_HEADER_TEXT))
        elif header_item.text() != _HEADER_TEXT:
            header_item.setText(_HEADER_TEXT)

        _fit_column(table, column)

        for row, value in enumerate(values[:table.rowCount()]):
            item = table.item(row, column)
            if item is None:
                continue
            state = _atc_state(item.data(_ATC_ROLE))
            saved_tooltip = state[1] if state is not None else (item.toolTip() or '')
            physical = _physical_number(value)
            item.setData(_ATC_ROLE, (
                str(physical) if physical else _('Auto'), saved_tooltip))
            item.setToolTip(_tooltip_text(item.text().strip(), physical))

        # Rows that fell out of *numbers* must not keep a stale ATC display.
        for row in range(len(values), table.rowCount()):
            item = table.item(row, column)
            if item is not None:
                _clear_item(item)
    finally:
        table.blockSignals(was_blocked)
