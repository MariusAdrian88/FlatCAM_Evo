import builtins
import gettext
from appGUI.icon_fallback import icon_or_legacy

from PyQt6 import QtGui

from appGUI.GUIElements import FCCheckBox, FCColorEntry, FCDoubleSpinner, FCFrame, FCLabel, GLay
from appGUI.preferences.OptionsGroupUI import OptionsGroupUI
import appTranslation as fcTranslate

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


class ToolsMilledCheckPrefGroupUI(OptionsGroupUI):
    def __init__(self, app, parent=None):
        super().__init__(self, parent=parent)
        self.setTitle(_("Milled Check Plugin"))

        self.layout.addWidget(FCLabel(_("Parameters"), bold=True))
        frame = FCFrame()
        self.layout.addWidget(frame)
        grid = GLay(v_spacing=5, h_spacing=3)
        frame.setLayout(grid)

        self.margin_entry = FCDoubleSpinner()
        self.min_width_entry = FCDoubleSpinner()
        self.sliver_area_entry = FCDoubleSpinner()
        self.cut_tolerance_entry = FCDoubleSpinner()
        parameters = (
            (_("Margin"), self.margin_entry, _("Length")),
            (_("Minimum width"), self.min_width_entry, _("Length")),
            (_("Sliver area"), self.sliver_area_entry, _("Area in square units")),
            (_("Cut tolerance"), self.cut_tolerance_entry, _("Length")),
        )
        for row, (text, entry, tip) in enumerate(parameters):
            label = FCLabel('%s:' % text)
            label.setToolTip(tip)
            entry.set_precision(max(app.decimals, 8))
            entry.set_range(0.0, 10000.0)
            entry.setSingleStep(0.001)
            grid.addWidget(label, row, 0)
            grid.addWidget(entry, row, 1)

        self.layout.addWidget(FCLabel(_("Checks"), bold=True))
        self.shorts_cb = FCCheckBox(_("Shorts"))
        self.opens_cb = FCCheckBox(_("Opens"))
        self.cuts_cb = FCCheckBox(_("Cuts"))
        self.necks_cb = FCCheckBox(_("Thin necks"))
        self.slivers_cb = FCCheckBox(_("Slivers"))
        for checkbox in (self.shorts_cb, self.opens_cb, self.cuts_cb, self.necks_cb, self.slivers_cb):
            self.layout.addWidget(checkbox)

        icon = icon_or_legacy(app, 'set_colors', 64, '/set_colors64.png')
        self.marker_color_entry = FCColorEntry(icon=icon)
        self.highlight_color_entry = FCColorEntry(icon=icon)
        color_frame = FCFrame()
        self.layout.addWidget(color_frame)
        color_grid = GLay(v_spacing=5, h_spacing=3)
        color_frame.setLayout(color_grid)
        color_grid.addWidget(FCLabel('%s:' % _("Marker color")), 0, 0)
        color_grid.addWidget(self.marker_color_entry, 0, 1)
        color_grid.addWidget(FCLabel('%s:' % _("Highlight color")), 1, 0)
        color_grid.addWidget(self.highlight_color_entry, 1, 1)

        self.layout.addStretch()
