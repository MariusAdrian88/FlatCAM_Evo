from PyQt6 import QtWidgets, QtCore, QtGui
from appGUI.GUIElements import FCLabel, FCButton, FCFrame, GLay, FCComboBox, FCCheckBox, \
    RadioSet, FCDoubleSpinner

import gettext
import appTranslation as fcTranslate
import builtins
from appPlugins.Common.icon_fallback import icon_or_legacy

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


class TeardropDiagram(QtWidgets.QWidget):
    """Illustrate the original copper, added flare, and relative dimensions."""

    def __init__(self, kind, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.curved = True
        self.curvature = 50.0
        self.setMinimumSize(220, 100)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                           QtWidgets.QSizePolicy.Policy.Fixed)
        self.setAccessibleName(_("Teardrop dimensions"))

    def set_profile(self, curved, curvature=None):
        self.curved = bool(curved)
        if curvature is not None:
            self.curvature = float(curvature)
        self.update()

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.scale(self.width() / 260.0, self.height() / 110.0)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor('#c7a342'))
        if self.kind == 'via':
            painter.drawEllipse(QtCore.QRectF(25, 30, 50, 50))
            painter.drawRect(QtCore.QRectF(50, 49, 175, 12))
            points = [(62, 33), (130, 49), (130, 61), (62, 77)]
        elif self.kind == 'smd':
            painter.drawRoundedRect(QtCore.QRectF(25, 25, 65, 60), 5, 5)
            painter.drawRect(QtCore.QRectF(80, 49, 145, 12))
            points = [(86, 35), (150, 49), (150, 61), (86, 75)]
        elif self.kind == 'tracks':
            painter.drawRect(QtCore.QRectF(25, 32, 80, 46))
            painter.drawRect(QtCore.QRectF(100, 49, 125, 12))
            points = [(100, 32), (170, 49), (170, 61), (100, 78)]
        else:
            painter.drawRect(QtCore.QRectF(25, 40, 200, 28))
            painter.drawRect(QtCore.QRectF(119, 54, 12, 45))
            points = [(75, 65), (119, 93), (131, 93), (175, 65)]
        painter.setBrush(QtGui.QColor('#d87538'))
        if self.curved:
            painter.drawPath(self._curved_path(self.handle_factor(self.curvature)))
        else:
            painter.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(x, y) for x, y in points]))
        if self.kind == 'via':
            painter.setBrush(self.palette().window())
            painter.drawEllipse(QtCore.QRectF(41, 46, 18, 18))
        painter.setPen(QtGui.QPen(self.palette().text().color(), 1))
        if self.kind == 'junction':
            self.dimension(painter, 75, 19, 175, 19, _("Length"))
            self.dimension(painter, 238, 65, 238, 93, _("Height"), vertical=True)
        else:
            start = {'via': 62, 'smd': 86, 'tracks': 100}[self.kind]
            end = {'via': 130, 'smd': 150, 'tracks': 170}[self.kind]
            self.dimension(painter, start, 17, end, 17, _("Length"))
            self.dimension(painter, 238, 33, 238, 77, _("Width"), vertical=True)
        painter.end()

    @staticmethod
    def handle_factor(curvature):
        curvature = max(1.0, min(100.0, float(curvature)))
        return 0.1 + 0.85 * (curvature - 1.0) / 99.0

    def _curved_sides(self):
        if self.kind == 'via':
            return (((62, 33), (22, 12), (130, 49), (1, 0)),
                    ((130, 61), (1, 0), (62, 77), (22, -12)))
        if self.kind == 'smd':
            return (((86, 35), (0, 1), (150, 49), (1, 0)),
                    ((150, 61), (1, 0), (86, 75), (0, 1)))
        if self.kind == 'tracks':
            return (((100, 32), (0, 1), (170, 49), (1, 0)),
                    ((170, 61), (1, 0), (100, 78), (0, 1)))
        return (((75, 65), (1, 0), (119, 93), (0, 1)),
                ((131, 93), (0, 1), (175, 65), (1, 0)))

    @staticmethod
    def _side_handles(start, start_tangent, end, end_tangent, factor):
        cross = start_tangent[0] * end_tangent[1] - start_tangent[1] * end_tangent[0]
        if abs(cross) < 1e-9:
            c1 = (start[0] + (end[0] - start[0]) * factor,
                  start[1] + (end[1] - start[1]) * factor)
            c2 = (end[0] + (start[0] - end[0]) * factor,
                  end[1] + (start[1] - end[1]) * factor)
            return c1, c2
        dx = end[0] - start[0]
        dy = end[1] - start[1]
        t = (dx * end_tangent[1] - dy * end_tangent[0]) / cross
        ix = start[0] + start_tangent[0] * t
        iy = start[1] + start_tangent[1] * t
        c1 = (start[0] + (ix - start[0]) * factor, start[1] + (iy - start[1]) * factor)
        c2 = (end[0] + (ix - end[0]) * factor, end[1] + (iy - end[1]) * factor)
        return c1, c2

    def _curved_path(self, factor):
        top, bottom = self._curved_sides()
        start, start_tangent, tip, tip_tangent = top
        c1, c2 = self._side_handles(start, start_tangent, tip, tip_tangent, factor)
        path = QtGui.QPainterPath()
        path.moveTo(QtCore.QPointF(*start))
        path.cubicTo(QtCore.QPointF(*c1), QtCore.QPointF(*c2), QtCore.QPointF(*tip))
        tip_bottom, tip_bottom_tangent, end, end_tangent = bottom
        path.lineTo(QtCore.QPointF(*tip_bottom))
        c1, c2 = self._side_handles(tip_bottom, tip_bottom_tangent, end, end_tangent, factor)
        path.cubicTo(QtCore.QPointF(*c1), QtCore.QPointF(*c2), QtCore.QPointF(*end))
        path.closeSubpath()
        return path

    @staticmethod
    def dimension(painter, x1, y1, x2, y2, text, vertical=False):
        painter.drawLine(QtCore.QPointF(x1, y1), QtCore.QPointF(x2, y2))
        for x, y in ((x1, y1), (x2, y2)):
            if vertical:
                painter.drawLine(QtCore.QPointF(x - 3, y), QtCore.QPointF(x + 3, y))
            else:
                painter.drawLine(QtCore.QPointF(x, y - 3), QtCore.QPointF(x, y + 3))
        if vertical:
            painter.save()
            painter.translate(x1 + 12, (y1 + y2) / 2)
            painter.rotate(-90)
            painter.drawText(QtCore.QRectF(-35, -8, 70, 16),
                             QtCore.Qt.AlignmentFlag.AlignCenter, text)
            painter.restore()
        else:
            painter.drawText(QtCore.QRectF(x1 - 15, y1 - 17, x2 - x1 + 30, 16),
                             QtCore.Qt.AlignmentFlag.AlignCenter, text)


class TeardropsUI:
    pluginName = _("Teardrops")

    def __init__(self, layout, app):
        self.app = app
        self.layout = layout
        self.tools_frame = QtWidgets.QFrame()
        self.tools_frame.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.tools_frame)
        self.tools_box = QtWidgets.QVBoxLayout(self.tools_frame)
        self.tools_box.setContentsMargins(0, 0, 0, 0)
        self.tools_box.addWidget(FCLabel(self.pluginName, size=16, bold=True))
        self.tools_box.addWidget(FCLabel(_("Source Object"), color='darkorange', bold=True))
        self.gerber_combo = FCComboBox()
        self.gerber_combo.setModel(app.collection)
        self.gerber_combo.setRootModelIndex(app.collection.index(0, 0, QtCore.QModelIndex()))
        self.gerber_combo.is_last = False
        self.gerber_combo.obj_type = "Gerber"
        self.tools_box.addWidget(self.gerber_combo)
        self.tools_box.addWidget(FCLabel(_("Excellon (optional)"), bold=True))
        drill_row = QtWidgets.QHBoxLayout()
        self.exc_combo = FCComboBox()
        self.exc_combo.setModel(app.collection)
        self.exc_combo.setRootModelIndex(app.collection.index(1, 0, QtCore.QModelIndex()))
        self.exc_combo.is_last = False
        self.exc_combo.obj_type = "Excellon"
        self.exc_combo.setPlaceholderText(_("None"))
        drill_row.addWidget(self.exc_combo, 1)
        self.exc_none_button = QtWidgets.QToolButton()
        self.exc_none_button.setAutoRaise(True)
        self.exc_none_button.setIcon(icon_or_legacy(self.app, 'teardrop_delete', 64, '/teardrop_delete64.png'))
        self.exc_none_button.setIconSize(QtCore.QSize(16, 16))
        self.exc_none_button.setFixedSize(24, 24)
        self.exc_none_button.setToolTip(_("Clear Excellon selection"))
        self.exc_none_button.setAccessibleName(_("Clear Excellon selection"))
        self.exc_none_button.clicked.connect(self.clear_exc_selection)
        drill_row.addWidget(self.exc_none_button)
        self.tools_box.addLayout(drill_row)
        self.fallback_label = FCLabel(_("Pad classification without drills"), bold=True)
        self.tools_box.addWidget(self.fallback_label)
        self.fallback_radio = RadioSet([
            {'label': _("Auto"), 'value': 'auto'},
            {'label': _("All via"), 'value': 'via'},
            {'label': _("All SMD"), 'value': 'smd'}
        ])
        self.fallback_radio.setToolTip(_("With drills selected, drilled pads are vias and other pads are SMD."))
        self.tools_box.addWidget(self.fallback_radio)
        profile_row = QtWidgets.QHBoxLayout()
        self.profile_label = FCLabel(_("Profile:"), bold=True)
        profile_row.addWidget(self.profile_label)
        self.profile_radio = RadioSet([
            {'label': _("Linear"), 'value': 'linear'},
            {'label': _("Curved"), 'value': 'curved'}
        ], compact=True)
        self.profile_radio.setToolTip(_("Shape of the added teardrop sides."))
        profile_row.addWidget(self.profile_radio, 1)
        self.tools_box.addLayout(profile_row)
        curvature_row = QtWidgets.QHBoxLayout()
        self.curvature_label = FCLabel(_("Curvature:"), bold=True)
        self.curvature_label.setToolTip(_("Depth of the curved teardrop sides."))
        curvature_row.addWidget(self.curvature_label)
        self.curvature_entry = FCDoubleSpinner(suffix='%')
        self.curvature_entry.set_precision(1)
        self.curvature_entry.set_range(1.0, 100.0)
        self.curvature_entry.setToolTip(_("Depth of the curved teardrop sides."))
        curvature_row.addWidget(self.curvature_entry, 1)
        self.tools_box.addLayout(curvature_row)
        self.exc_combo.currentIndexChanged.connect(self.on_exc_changed)
        self.profile_radio.activated_custom.connect(self.on_profile_changed)
        self.curvature_entry.valueChanged.connect(self.on_curvature_changed)
        self._entries = {}
        self._checks = {}
        self._diagrams = []
        sections = [
            ('via', _("Via / through-hole pads"), [
                ('via_length', _("Length"), 30, _("Percent of pad diameter")),
                ('via_width', _("Width"), 70, _("Percent of pad diameter"))]),
            ('smd', _("SMD pads"), [
                ('smd_length', _("Length"), 100, _("Percent of narrow trace width")),
                ('smd_width', _("Width"), 200, _("Percent of narrow trace width"))]),
            ('tracks', _("Track width transitions"), [
                ('tracks_length', _("Length"), 100, _("Percent of wide trace width"))]),
            ('junction', _("T-junctions"), [
                ('junction_length', _("Length"), 300, _("Percent of through trace width")),
                ('junction_height', _("Height"), 100, _("Percent of through trace width"))])
        ]
        for kind, title, parameters in sections:
            checkbox = FCCheckBox(title)
            self._checks[kind] = checkbox
            setattr(self, kind + '_cb', checkbox)
            self.tools_box.addWidget(checkbox)
            frame = FCFrame()
            self.tools_box.addWidget(frame)
            grid = GLay(v_spacing=5, h_spacing=3)
            frame.setLayout(grid)
            diagram = TeardropDiagram(kind)
            self._diagrams.append(diagram)
            grid.addWidget(diagram, 0, 0, 1, 2)
            for row, (key, label, default, explanation) in enumerate(parameters, 1):
                entry = FCDoubleSpinner(suffix='%')
                entry.set_precision(1)
                entry.set_range(0.1, 10000.0)
                entry.setToolTip(explanation)
                label_widget = FCLabel('%s:' % label)
                label_widget.setToolTip(explanation)
                grid.addWidget(label_widget, row, 0)
                grid.addWidget(entry, row, 1)
                self._entries[key] = (entry, default)
                setattr(self, key + '_entry', entry)
            description = FCLabel(parameters[0][3])
            description.setWordWrap(True)
            grid.addWidget(description, len(parameters) + 1, 0, 1, 2)
            checkbox.toggled.connect(frame.setEnabled)
        self.results_label = FCLabel('')
        self.results_label.setWordWrap(True)
        self.tools_box.addWidget(self.results_label)
        self.apply_button = FCButton(_("Apply"), bold=True)
        self.apply_button.setIcon(icon_or_legacy(self.app, 'teardrop', 64, '/teardrop64.png'))
        self.apply_button.setToolTip(_("Generate teardrops for the selected Gerber object."))
        self.tools_box.addWidget(self.apply_button)
        self.clear_button = FCButton(_("Clear"))
        self.clear_button.setIcon(icon_or_legacy(self.app, 'clean', 32, '/clean32.png'))
        self.clear_button.setToolTip(_("Clear the generated teardrop preview."))
        self.tools_box.addWidget(self.clear_button)
        layout.addStretch(1)
        self.reset_button = FCButton(_("Reset Tool"), bold=True)
        self.reset_button.setIcon(icon_or_legacy(self.app, 'reset', 32, '/reset32.png'))
        self.reset_button.setToolTip(_("Will reset the tool parameters."))
        layout.addWidget(self.reset_button)
        self.reset_button.clicked.connect(self.reset)
        self.reset()

    def clear_exc_selection(self):
        self.exc_combo.setCurrentIndex(-1)
        self.on_exc_changed(-1)

    def exc_name(self) -> str | None:
        if self.exc_combo.currentIndex() < 0:
            return None
        return self.exc_combo.currentText() or None

    def on_exc_changed(self, index):
        enabled = self.exc_name() is None
        self.fallback_radio.setEnabled(enabled)
        self.fallback_label.setEnabled(enabled)

    def on_profile_changed(self, value=None):
        curved = self.profile_radio.get_value() == 'curved'
        self.curvature_entry.setEnabled(curved)
        self.curvature_label.setEnabled(curved)
        self.update_diagrams()

    def on_curvature_changed(self, value=None):
        self.update_diagrams()

    def update_diagrams(self):
        curved = self.profile_radio.get_value() == 'curved'
        curvature = self.curvature_entry.get_value()
        for diagram in self._diagrams:
            diagram.set_profile(curved, curvature)

    def settings(self):
        values = {key: checkbox.get_value() for key, checkbox in self._checks.items()}
        values.update({key: entry.get_value() for key, (entry, default) in self._entries.items()})
        values['fallback'] = self.fallback_radio.get_value()
        values['curved'] = self.profile_radio.get_value() == 'curved'
        values['curvature'] = self.curvature_entry.get_value()
        return values

    def reset(self):
        for checkbox in self._checks.values():
            checkbox.set_value(True)
        for entry, default in self._entries.values():
            entry.set_value(default)
        self.exc_combo.setCurrentIndex(-1)
        self.fallback_radio.set_value('auto')
        self.profile_radio.set_value('curved')
        self.curvature_entry.set_value(50)
        self.on_exc_changed(-1)
        self.on_profile_changed()
        self.set_results(0, 0, 0)

    def set_results(self, generated, corrected, conflicts):
        self.results_label.setText(
            _("Generated: {generated} | Corrected: {corrected} | Conflicts: {conflicts}").format(
                generated=generated, corrected=corrected, conflicts=conflicts))
