# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     11/26/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################

import json
import re

from PyQt6 import QtCore, QtWidgets

from appPlugins.ToolGcodeSender import SenderGen

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext

OPTION = "tools_grbl_user_buttons"
MAX_BUTTONS = 24
COLUMNS = 4


def clean_button(item):
    """:return: {'name', 'tip', 'lines'} made of a dict, or None if it is not a button."""
    if not isinstance(item, dict):
        return None
    name = str(item.get('name') or '').strip()
    lines = item.get('lines')
    if isinstance(lines, str):
        lines = lines.splitlines()
    if not name or not isinstance(lines, (list, tuple)):
        return None
    lines = [part.strip() for line in lines for part in str(line).splitlines() if part.strip()]
    if not lines:
        return None
    return {'name': name, 'tip': str(item.get('tip') or ''), 'lines': lines}


class MacroDialog(QtWidgets.QDialog):
    """Name, tooltip and G-code lines of one user button."""

    def __init__(self, button=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(_("Button"))
        button = button or {'name': '', 'tip': '', 'lines': []}
        layout = QtWidgets.QFormLayout(self)
        self.name_entry = QtWidgets.QLineEdit(button['name'])
        self.tip_entry = QtWidgets.QLineEdit(button['tip'])
        self.lines_edit = QtWidgets.QPlainTextEdit('\n'.join(button['lines']))
        layout.addRow(_("Name"), self.name_entry)
        layout.addRow(_("Tooltip"), self.tip_entry)
        layout.addRow(_("G-code"), self.lines_edit)
        box = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout.addRow(box)

    def accept(self):
        if self.get_button() is None:
            QtWidgets.QMessageBox.warning(self, _("Button"), _("The button needs a name and at least one G-code line."))
            return
        super().accept()

    def get_button(self):
        """:return: the button of the entries, or None if the name or the lines are empty."""
        return clean_button({'name': self.name_entry.text(), 'tip': self.tip_entry.text(),
                             'lines': self.lines_edit.toPlainText().splitlines()}) or None


class MacroPage(QtWidgets.QWidget):
    """The user buttons: a grid of buttons that send their lines to the controller."""

    def __init__(self, tool, parent=None):
        super().__init__(parent)
        self.tool = tool
        self._run_enabled = True
        layout = QtWidgets.QVBoxLayout(self)
        self.grid_widget = QtWidgets.QWidget()
        self.grid = QtWidgets.QGridLayout(self.grid_widget)
        layout.addWidget(self.grid_widget)
        row = QtWidgets.QHBoxLayout()
        self.add_button = QtWidgets.QPushButton(_("Add"))
        self.import_button = QtWidgets.QPushButton(_("Import"))
        self.export_button = QtWidgets.QPushButton(_("Export"))
        for button in (self.add_button, self.import_button, self.export_button):
            row.addWidget(button)
        row.addStretch()
        layout.addLayout(row)
        layout.addStretch()
        self.add_button.clicked.connect(self.add)
        self.import_button.clicked.connect(lambda _checked=False: self.import_file())
        self.export_button.clicked.connect(lambda _checked=False: self.export_file())
        self.rebuild()

    def buttons(self):
        """:return: the list of the buttons in the options (the one list; edited in place)."""
        return self.tool.app.options.setdefault(OPTION, [])

    def _button_enabled(self, button):
        if self._run_enabled:
            return True
        stream = SenderGen.clean_lines('\n'.join(button['lines']))
        return (bool(stream) and all(self.tool._setup_maintenance(line) for line in stream)
                and self.tool.action_allowed('maintenance_macro') is None)

    def set_run_enabled(self, enabled):
        """A tool setup blocks cutting buttons, but not a maintenance-only button."""
        self._run_enabled = bool(enabled)
        for index, button in enumerate(self.buttons()):
            item = self.grid.itemAt(index)
            if item is not None:
                item.widget().setEnabled(self._button_enabled(button))

    def rebuild(self):
        while self.grid.count():
            item = self.grid.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        for index, button in enumerate(self.buttons()):
            widget = QtWidgets.QPushButton(button['name'])
            widget.setToolTip(button['tip'])
            widget.setEnabled(self._button_enabled(button))
            widget.installEventFilter(self)
            widget.clicked.connect(lambda _checked=False, i=index: self.run(i))
            self.grid.addWidget(widget, index // COLUMNS, index % COLUMNS)
        self.add_button.setEnabled(len(self.buttons()) < MAX_BUTTONS)

    def run(self, index):
        button = self.buttons()[index]
        lines = list(button['lines'])
        if not lines:
            QtWidgets.QMessageBox.information(self, _("Button"), _("This button has no G-code lines. Edit it to add some."))
            return
        stream = SenderGen.clean_lines('\n'.join(lines))
        changes = [line for line in stream if self.tool._setting_ids([line])
                   or re.match(r'\$(N[^=]*|I)=', ''.join(line.split()), re.IGNORECASE)]
        warnings = []
        if changes:
            warnings.append('%s\n%s' % (_("This button changes the settings of the controller:"), '\n'.join(changes[:10])))
        program = [line for line in stream if not line.startswith('$') or ''.join(line.split()).upper().startswith('$J=')]
        if SenderGen._program_end_error(program):
            warnings.append(_("This button continues the program after M2 or M30. GRBL resets modal settings, "
                              "including the work coordinate system (G54)."))
        if warnings:
            grbl = self.tool.grbl
            port, generation = grbl.grbl_ser_port, grbl._grbl_safety_generation
            if QtWidgets.QMessageBox.question(
                    self, _("Controller settings") if changes else _("Button"),
                    '\n\n'.join(warnings + [_("Run it?")]),
                    QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                    QtWidgets.QMessageBox.StandardButton.No) != QtWidgets.QMessageBox.StandardButton.Yes:
                return
            buttons = self.buttons()
            if (self.tool.grbl is not grbl or grbl.grbl_ser_port is not port or generation != grbl._grbl_safety_generation
                    or index >= len(buttons) or buttons[index] is not button or button['lines'] != lines):
                return
        self.tool.run_macro(lines)

    def add(self):
        dialog = MacroDialog(parent=self)
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            button = dialog.get_button()
            if button is not None and len(self.buttons()) < MAX_BUTTONS:
                self.buttons().append(button)
                self.rebuild()

    def edit(self, index):
        dialog = MacroDialog(self.buttons()[index], parent=self)
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            button = dialog.get_button()
            if button is not None:
                self.buttons()[index] = button
                self.rebuild()

    def delete(self, index):
        del self.buttons()[index]
        self.rebuild()

    def move(self, index, step):
        buttons = self.buttons()
        target = index + step
        if 0 <= target < len(buttons):
            buttons[index], buttons[target] = buttons[target], buttons[index]
            self.rebuild()

    def eventFilter(self, obj, event):
        # not customContextMenuRequested: a disabled button does not emit it, but its event filter gets the event
        if event.type() == QtCore.QEvent.Type.ContextMenu:
            index = self.grid.indexOf(obj)
            if index >= 0:
                self._menu(index, event.globalPos())
            return True
        return super().eventFilter(obj, event)

    def _menu(self, index, global_pos):
        menu = QtWidgets.QMenu(self)
        menu.addAction(_("Edit"), lambda: self.edit(index))
        menu.addAction(_("Delete"), lambda: self.delete(index))
        menu.addAction(_("Move left"), lambda: self.move(index, -1))
        menu.addAction(_("Move right"), lambda: self.move(index, 1))
        menu.exec(global_pos)

    def import_file(self, filename=None):
        if filename is None:
            filename, _filter = QtWidgets.QFileDialog.getOpenFileName(
                self, _("Import the buttons"), '', "JSON (*.json);;%s (*.*)" % _("All Files"))
        if not filename:
            return False
        try:
            with open(filename, encoding='utf-8') as f:
                data = json.load(f)
            if not isinstance(data, list):
                raise ValueError(_("The file has no list of buttons."))
        except (OSError, ValueError) as err:
            QtWidgets.QMessageBox.warning(self, _("Import the buttons"),
                                          '%s\n%s' % (_("The file could not be read."), str(err)))
            return False
        buttons = [button for button in map(clean_button, data) if button is not None][:MAX_BUTTONS]
        if self.buttons() and QtWidgets.QMessageBox.question(
                self, _("Import the buttons"),
                _("Replace the %d buttons with the %d buttons of the file?") % (len(self.buttons()), len(buttons)),
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No) != QtWidgets.QMessageBox.StandardButton.Yes:
            return False
        self.buttons()[:] = buttons
        self.rebuild()
        return True

    def export_file(self, filename=None):
        if filename is None:
            filename, _filter = QtWidgets.QFileDialog.getSaveFileName(
                self, _("Export the buttons"), 'buttons.json', "JSON (*.json)")
        if not filename:
            return False
        try:
            with open(filename, 'w', encoding='utf-8') as f:
                json.dump(self.buttons(), f, indent=2)
        except OSError as err:
            QtWidgets.QMessageBox.warning(self, _("Export the buttons"), str(err))
            return False
        return True
