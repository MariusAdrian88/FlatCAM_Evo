"""Form and result presentation for Milled Check."""

import builtins
import gettext

from PyQt6 import QtCore, QtWidgets

from appGUI.GUIElements import FCButton, FCCheckBox, FCComboBox, FCDoubleSpinner, FCFrame, FCLabel, GLay
import appTranslation as fcTranslate

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


class MilledCheckUI:
    pluginName = _("Milled Check")

    def __init__(self, layout, app):
        self.decimals = app.decimals
        layout.addWidget(FCLabel(self.pluginName, size=16, bold=True))

        def section(title):
            layout.addWidget(FCLabel(title, bold=True))
            frame = FCFrame()
            grid = GLay(v_spacing=5, h_spacing=3)
            frame.setLayout(grid)
            layout.addWidget(frame)
            return grid

        sources = section(_("Sources"))
        self.gerber_combo = FCComboBox()
        sources.addWidget(FCLabel(_("Gerber")), 0, 0)
        sources.addWidget(self.gerber_combo, 0, 1)
        self.hint_label = FCLabel('')
        sources.addWidget(self.hint_label, 1, 0, 1, 2)
        sources.addWidget(FCLabel(_("Geometry CNCJobs")), 2, 0, 1, 2)
        self.jobs_list = QtWidgets.QListWidget()
        self.jobs_list.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sources.addWidget(self.jobs_list, 3, 0, 1, 2)
        self.fit_jobs_list()

        parameters = section(_("Parameters"))
        self.numbers, self.toggles = {}, {}
        self.unit_labels = []
        for row, (key, label) in enumerate((('margin', _("Margin")), ('min_width', _("Minimum width")),
                                            ('sliver_area', _("Sliver area")),
                                            ('cut_tolerance', _("Cut tolerance")))):
            entry = FCDoubleSpinner()
            entry.set_precision(max(6, self.decimals))
            entry.set_range(0, 1e9)
            self.numbers[key] = entry
            caption = FCLabel('')
            self.unit_labels.append((caption, label, key == 'sliver_area'))
            parameters.addWidget(caption, row, 0)
            parameters.addWidget(entry, row, 1)
        first_row = parameters.rowCount()
        for index, (key, label) in enumerate((('shorts', _("Shorts")), ('opens', _("Opens")), ('cuts', _("Cuts")),
                                              ('necks', _("Necks")), ('slivers', _("Slivers")))):
            entry = FCCheckBox(label)
            self.toggles[key] = entry
            parameters.addWidget(entry, first_row + index // 2, index % 2)

        self.check_button = FCButton(_("Check"), bold=True)
        self.check_button.setObjectName('fullwidthCheck')
        self.check_button.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                        QtWidgets.QSizePolicy.Policy.Fixed)
        layout.addWidget(self.check_button)

        results = section(_("Results"))
        results.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop)
        self.summary_label, self.warnings_label = FCLabel(''), FCLabel('')
        for row, label in enumerate((self.summary_label, self.warnings_label)):
            label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            results.addWidget(label, row, 0, 1, 2)
        self.results_table = QtWidgets.QTableWidget(0, 6)
        self.results_table.setHorizontalHeaderLabels(['#', _("Kind"), _("Identities"), _("Value"), 'X', 'Y'])
        self.results_table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.results_table.horizontalHeader().setStretchLastSection(True)
        self.results_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.results_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.results_table.verticalHeader().hide()
        self.results_table.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.results_table.horizontalScrollBar().rangeChanged.connect(self.fit_results_table)
        results.addWidget(self.results_table, 2, 0, 1, 2)
        self.make_button = FCButton(_("Make object"))
        self.make_button.setToolTip(_("Create a Gerber with all findings in the results table."))
        self.clear_button = FCButton(_("Clear markers"))
        results.addWidget(self.make_button, 3, 0)
        results.addWidget(self.clear_button, 3, 1)
        self.remaining_button = FCButton(_("Remaining Copper"))
        self.remaining_button.setToolTip(_("Create a Gerber with all copper predicted to remain after milling."))
        layout.addWidget(self.remaining_button)
        layout.addStretch()
        self.clear_result()

    def fit_jobs_list(self):
        # Show all rows: the plugin panel scrolls, the list does not.
        listing = self.jobs_list
        rows = sum(max(listing.sizeHintForRow(i), 0) for i in range(listing.count()))
        rows = max(rows, listing.fontMetrics().height() + 4)
        listing.setFixedHeight(rows + 2 * listing.frameWidth())

    def fit_results_table(self, *args):
        table = self.results_table
        height = table.horizontalHeader().height() + 2 * table.frameWidth()
        height += sum(table.rowHeight(row) for row in range(table.rowCount()))
        scrollbar = table.horizontalScrollBar()
        if scrollbar.maximum() > 0:
            height += scrollbar.sizeHint().height()
        table.setFixedHeight(height)

    def set_units(self, units):
        for caption, label, squared in self.unit_labels:
            caption.setText(f'{label} ({units}{"²" if squared else ""})')

    def clear_result(self):
        self.summary_label.clear()
        self.summary_label.hide()
        self.warnings_label.clear()
        self.warnings_label.hide()
        self.results_table.setRowCount(0)
        self.results_table.horizontalHeader().setStretchLastSection(False)
        self.results_table.resizeColumnsToContents()
        self.results_table.horizontalHeader().setStretchLastSection(True)
        self.fit_results_table()
        self.make_button.setEnabled(False)
        self.remaining_button.setEnabled(False)
        self.clear_button.setEnabled(False)

    def show_result(self, result):
        self.summary_label.show()
        if result.error is not None:
            self.summary_label.setText(_("Check failed: %s") % result.error)
            return
        rows = result.violations
        summary = _("Conflicts: %d") % len(rows) if rows else _("No conflicts found in the enabled checks.")
        if result.status == 'approximate':
            summary = _("Conflicts detected: %d") % len(rows)
        self.summary_label.setText(f'{result.status_text}\n{summary}')
        self.warnings_label.setText('\n'.join(dict.fromkeys((*result.reasons, *result.warnings))))
        self.warnings_label.setVisible(bool(self.warnings_label.text()))

        kinds = {'short': _("Short"), 'open': _("Open"), 'source_conflict': _("Source conflict"),
                 'thin_neck': _("Thin neck"), 'cut_copper': _("Cut copper"),
                 'copper_removed': _("Copper removed"), 'sliver': _("Sliver")}
        self.results_table.setRowCount(len(rows))
        for row, violation in enumerate(rows):
            value = '—'
            if violation.value is not None:
                value = (f'{violation.value:.{self.decimals}f} {violation.unit}' if violation.unit
                         else str(violation.value))
            identities = ', '.join(f'{kind}: {name}' for kind, name in violation.identities)
            cells = (str(row + 1), kinds.get(violation.kind, violation.kind), identities, value,
                     f'{violation.x:.{self.decimals}f} {result.units}', f'{violation.y:.{self.decimals}f} {result.units}')
            for column, text in enumerate(cells):
                self.results_table.setItem(row, column, QtWidgets.QTableWidgetItem(text))
        self.results_table.horizontalHeader().setStretchLastSection(False)
        self.results_table.resizeColumnsToContents()
        self.results_table.horizontalHeader().setStretchLastSection(True)
        self.fit_results_table()
        self.make_button.setEnabled(bool(rows))
        self.remaining_button.setEnabled(result.remaining is not None and not result.remaining.is_empty)
