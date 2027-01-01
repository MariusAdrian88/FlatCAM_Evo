
from PyQt6 import QtCore, QtGui
from PyQt6.QtCore import QSettings

from appGUI.GUIElements import FCDoubleSpinner, FCCheckBox, FCComboBox, RadioSet, OptionalInputSection, FCSpinner, \
    FCColorEntry, FCLabel, GLay, FCFrame
from appGUI.preferences.OptionsGroupUI import OptionsGroupUI
from appDatabase import _database_option

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


class GeneralAPPSetGroupUI(OptionsGroupUI):
    def __init__(self, app, parent=None):
        super(GeneralAPPSetGroupUI, self).__init__(self, parent=parent)

        self.setTitle(str(_("App Settings")))
        self.decimals = app.decimals
        self.options = app.options

        theme_settings = QtCore.QSettings("Open Source", "FlatCAM_EVO")
        if theme_settings.contains("theme"):
            theme = theme_settings.value('theme', type=str)
        else:
            theme = 'light'

        if theme == 'light':
            self.resource_loc = 'assets/resources'
        else:
            self.resource_loc = 'assets/resources'

        # #############################################################################################################
        # Grid Settings Frame
        # #############################################################################################################
        # GRID Settings
        self.grid_label = FCLabel('%s' % _("Grid Settings"), bold=True)
        self.layout.addWidget(self.grid_label)

        grids_frame = FCFrame()
        self.layout.addWidget(grids_frame)

        # Create a grid layout for the Application general settings
        grids_grid = GLay(v_spacing=5, h_spacing=3)
        grids_frame.setLayout(grids_grid)

        # Grid X Entry
        self.gridx_label = FCLabel('%s:' % _('X value'))
        self.gridx_label.setToolTip(
           _("This is the Grid snap value on X axis.")
        )
        self.gridx_entry = FCDoubleSpinner()
        self.gridx_entry.set_precision(self.decimals)
        self.gridx_entry.setSingleStep(0.1)

        grids_grid.addWidget(self.gridx_label, 2, 0)
        grids_grid.addWidget(self.gridx_entry, 2, 1)

        # Grid Y Entry
        self.gridy_label = FCLabel('%s:' % _('Y value'))
        self.gridy_label.setToolTip(
            _("This is the Grid snap value on Y axis.")
        )
        self.gridy_entry = FCDoubleSpinner()
        self.gridy_entry.set_precision(self.decimals)
        self.gridy_entry.setSingleStep(0.1)

        grids_grid.addWidget(self.gridy_label, 4, 0)
        grids_grid.addWidget(self.gridy_entry, 4, 1)

        # Snap Max Entry
        self.snap_max_label = FCLabel('%s:' % _('Snap Max'))
        self.snap_max_label.setToolTip(_("Max. magnet distance"))
        self.snap_max_dist_entry = FCDoubleSpinner()
        self.snap_max_dist_entry.set_precision(self.decimals)
        self.snap_max_dist_entry.setSingleStep(0.1)

        grids_grid.addWidget(self.snap_max_label, 6, 0)
        grids_grid.addWidget(self.snap_max_dist_entry, 6, 1)

        # Opt-in canvas grid upgrades (issue #114); off by default the 1.0 decimal grid is kept
        self.grid_snap_sync_cb = FCCheckBox('%s' % _('Snap sync'))
        self.grid_snap_sync_cb.setToolTip(
            _("Tie the 2D grid minor step to the snap grid and draw a major line\n"
              "every selected number of minor steps."))
        grids_grid.addWidget(self.grid_snap_sync_cb, 8, 0, 1, 2)

        self.grid_major_every_lbl = FCLabel('%s:' % _('Major every'))
        self.grid_major_every_lbl.setToolTip(
            _("Number of minor steps between two major grid lines."))
        self.grid_major_every_spinner = FCSpinner()
        self.grid_major_every_spinner.set_range(1, 100)
        grids_grid.addWidget(self.grid_major_every_lbl, 10, 0)
        grids_grid.addWidget(self.grid_major_every_spinner, 10, 1)

        self.grid_contrast_lbl = FCLabel('%s:' % _('Grid contrast'))
        self.grid_contrast_lbl.setToolTip(
            _("Multiplier of the grid line alpha. 1.0 keeps the default contrast."))
        self.grid_contrast_spinner = FCDoubleSpinner()
        self.grid_contrast_spinner.set_precision(1)
        self.grid_contrast_spinner.set_range(0.0, 5.0)
        self.grid_contrast_spinner.setSingleStep(0.1)
        grids_grid.addWidget(self.grid_contrast_lbl, 12, 0)
        grids_grid.addWidget(self.grid_contrast_spinner, 12, 1)

        self.grid_scaling_lbl = FCLabel('%s:' % _('Scaling mode'))
        self.grid_scaling_lbl.setToolTip(
            _("Step ladder of the decimal grid: the 1.0 progression or the 1/2/5 progression."))
        self.grid_scaling_combo = FCComboBox()
        self.grid_scaling_combo.addItems(['decimal', 'one_two_five'])
        grids_grid.addWidget(self.grid_scaling_lbl, 14, 0)
        grids_grid.addWidget(self.grid_scaling_combo, 14, 1)

        # separator_line = QtWidgets.QFrame()
        # separator_line.setFrameShape(QtWidgets.QFrame.Shape.HLine)
        # separator_line.setFrameShadow(QtWidgets.QFrame.Shadow.Sunken)
        # grids_grid.addWidget(separator_line, 8, 0, 1, 2)

        # #############################################################################################################
        # Workspace Frame
        # #############################################################################################################
        # Workspace
        self.workspace_label = FCLabel('%s' % _("Workspace Settings"), bold=True)
        self.layout.addWidget(self.workspace_label)

        wk_frame = FCFrame()
        self.layout.addWidget(wk_frame)

        wk_grid = GLay(v_spacing=5, h_spacing=3)
        wk_frame.setLayout(wk_grid)

        self.workspace_cb = FCCheckBox('%s' % _('Active'))
        self.workspace_cb.setToolTip(
           _("Draw a delimiting rectangle on canvas.\n"
             "The purpose is to illustrate the limits for our work.")
        )

        wk_grid.addWidget(self.workspace_cb, 0, 0, 1, 2)

        self.workspace_type_lbl = FCLabel('%s:' % _('Size'))
        self.workspace_type_lbl.setToolTip(
           _("Select the type of rectangle to be used on canvas,\n"
             "as valid workspace.")
        )
        self.wk_cb = FCComboBox()

        wk_grid.addWidget(self.workspace_type_lbl, 2, 0)
        wk_grid.addWidget(self.wk_cb, 2, 1)

        self.pagesize = {}
        self.pagesize.update(
            {
                'A0': (841, 1189),
                'A1': (594, 841),
                'A2': (420, 594),
                'A3': (297, 420),
                'A4': (210, 297),
                'A5': (148, 210),
                'A6': (105, 148),
                'A7': (74, 105),
                'A8': (52, 74),
                'A9': (37, 52),
                'A10': (26, 37),

                'B0': (1000, 1414),
                'B1': (707, 1000),
                'B2': (500, 707),
                'B3': (353, 500),
                'B4': (250, 353),
                'B5': (176, 250),
                'B6': (125, 176),
                'B7': (88, 125),
                'B8': (62, 88),
                'B9': (44, 62),
                'B10': (31, 44),

                'C0': (917, 1297),
                'C1': (648, 917),
                'C2': (458, 648),
                'C3': (324, 458),
                'C4': (229, 324),
                'C5': (162, 229),
                'C6': (114, 162),
                'C7': (81, 114),
                'C8': (57, 81),
                'C9': (40, 57),
                'C10': (28, 40),

                # American paper sizes
                'LETTER': (8.5, 11),
                'LEGAL': (8.5, 14),
                'ELEVENSEVENTEEN': (11, 17),

                # From https://en.wikipedia.org/wiki/Paper_size
                'JUNIOR_LEGAL': (5, 8),
                'HALF_LETTER': (5.5, 8),
                'GOV_LETTER': (8, 10.5),
                'GOV_LEGAL': (8.5, 13),
                'LEDGER': (17, 11),
            }
        )

        page_size_list = list(self.pagesize.keys())

        self.wk_cb.addItems(page_size_list)

        # Page orientation
        self.wk_orientation_label = FCLabel('%s:' % _("Orientation"))
        self.wk_orientation_label.setToolTip(_("Can be:\n"
                                               "- Portrait\n"
                                               "- Landscape"))

        self.wk_orientation_radio = RadioSet([{'label': _('Portrait'), 'value': 'p'},
                                              {'label': _('Landscape'), 'value': 'l'},
                                              ], compact=True)

        wk_grid.addWidget(self.wk_orientation_label, 4, 0)
        wk_grid.addWidget(self.wk_orientation_radio, 4, 1)

        # #############################################################################################################
        # Font Frame
        # #############################################################################################################
        # Font Size
        self.font_size_label = FCLabel('%s' % _("Font Size"), bold=True)
        self.layout.addWidget(self.font_size_label)

        fnt_frame = FCFrame()
        self.layout.addWidget(fnt_frame)

        fnt_grid = GLay(v_spacing=5, h_spacing=3)
        fnt_frame.setLayout(fnt_grid)

        # Notebook Font Size
        self.notebook_font_size_label = FCLabel('%s:' % _('Notebook'))
        self.notebook_font_size_label.setToolTip(
            _("This sets the font size for the elements found in the Notebook.\n"
              "The notebook is the collapsible area in the left side of the GUI,\n"
              "and include the Project, Selected and Tool tabs.")
        )

        self.notebook_font_size_spinner = FCSpinner()
        self.notebook_font_size_spinner.set_range(8, 40)
        self.notebook_font_size_spinner.setWrapping(True)

        q_settings = QSettings("Open Source", "FlatCAM_EVO")
        if q_settings.contains("notebook_font_size"):
            self.notebook_font_size_spinner.set_value(q_settings.value('notebook_font_size', type=int))
        else:
            self.notebook_font_size_spinner.set_value(12)

        fnt_grid.addWidget(self.notebook_font_size_label, 0, 0)
        fnt_grid.addWidget(self.notebook_font_size_spinner, 0, 1)

        # Axis Font Size
        self.axis_font_size_label = FCLabel('%s:' % _('Axis'))
        self.axis_font_size_label.setToolTip(
            _("This sets the font size for canvas axis. In points.")
        )

        self.axis_font_size_spinner = FCSpinner()
        self.axis_font_size_spinner.set_range(0, 40)
        self.axis_font_size_spinner.setWrapping(True)

        q_settings = QSettings("Open Source", "FlatCAM_EVO")
        if q_settings.contains("axis_font_size"):
            self.axis_font_size_spinner.set_value(q_settings.value('axis_font_size', type=int))
        else:
            self.axis_font_size_spinner.set_value(8)

        fnt_grid.addWidget(self.axis_font_size_label, 2, 0)
        fnt_grid.addWidget(self.axis_font_size_spinner, 2, 1)

        # TextBox Font Size
        self.textbox_font_size_label = FCLabel('%s:' % _('Textbox'))
        self.textbox_font_size_label.setToolTip(
            _("This sets the font size for the Textbox GUI\n"
              "elements that are used in the application.")
        )

        self.textbox_font_size_spinner = FCSpinner()
        self.textbox_font_size_spinner.set_range(8, 40)
        self.textbox_font_size_spinner.setWrapping(True)

        q_settings = QSettings("Open Source", "FlatCAM_EVO")
        if q_settings.contains("textbox_font_size"):
            self.textbox_font_size_spinner.set_value(q_settings.value('textbox_font_size', type=int))
        else:
            self.textbox_font_size_spinner.set_value(10)

        fnt_grid.addWidget(self.textbox_font_size_label, 4, 0)
        fnt_grid.addWidget(self.textbox_font_size_spinner, 4, 1)

        # HUD Font Size
        self.hud_font_size_label = FCLabel('%s:' % _('HUD'))
        self.hud_font_size_label.setToolTip(
            _("This sets the font size for the Heads Up Display.")
        )

        self.hud_font_size_spinner = FCSpinner()
        self.hud_font_size_spinner.set_range(8, 40)
        self.hud_font_size_spinner.setWrapping(True)

        q_settings = QSettings("Open Source", "FlatCAM_EVO")
        if q_settings.contains("hud_font_size"):
            self.hud_font_size_spinner.set_value(q_settings.value('hud_font_size', type=int))
        else:
            self.hud_font_size_spinner.set_value(8)

        fnt_grid.addWidget(self.hud_font_size_label, 6, 0)
        fnt_grid.addWidget(self.hud_font_size_spinner, 6, 1)

        # #############################################################################################################
        # HUD Frame
        # #############################################################################################################
        self.hud_label = FCLabel('%s' % _("HUD"), bold=True)
        self.layout.addWidget(self.hud_label)

        hud_frame = FCFrame()
        self.layout.addWidget(hud_frame)

        hud_grid = GLay(v_spacing=5, h_spacing=3)
        hud_frame.setLayout(hud_grid)

        # HUD Position
        self.hud_position_label = FCLabel('%s:' % _('Position'))
        self.hud_position_label.setToolTip(
            _("Set the corner of the canvas where the HUD is placed:\n"
              "- TL -> top-left\n"
              "- TR -> top-right\n"
              "- BL -> bottom-left\n"
              "- BR -> bottom-right")
        )
        self.hud_position_combo = FCComboBox()
        self.hud_position_combo.addItems(['TL', 'TR', 'BL', 'BR'])

        hud_grid.addWidget(self.hud_position_label, 0, 0)
        hud_grid.addWidget(self.hud_position_combo, 0, 1)

        # HUD Text Color Enable
        self.hud_text_color_cb = FCCheckBox(label='%s' % _('Text Color'))
        self.hud_text_color_cb.setToolTip(
            _("Check this box to set the color of the HUD text.\n"
              "Unchecked, the color is chosen automatically to contrast with the canvas.")
        )
        hud_grid.addWidget(self.hud_text_color_cb, 2, 0, 1, 2)

        # HUD Text Color
        self.hud_text_color_label = FCLabel('%s:' % _('Color'))
        self.hud_text_color_label.setToolTip(
            _("Set the color of the HUD text.")
        )
        self.hud_text_color_entry = FCColorEntry(icon=QtGui.QIcon(self.app.resource_location + '/set_colors64.png'))

        hud_grid.addWidget(self.hud_text_color_label, 4, 0)
        hud_grid.addWidget(self.hud_text_color_entry, 4, 1)

        self.hud_ois = OptionalInputSection(
            self.hud_text_color_cb,
            [
                self.hud_text_color_label,
                self.hud_text_color_entry
            ]
        )

        # HUD Background
        self.hud_bg_label = FCLabel('%s:' % _('Background'))
        self.hud_bg_label.setToolTip(
            _("Set the background color of the HUD.\n"
              "First 6 digits are the color and the last 2\n"
              "digits are for alpha (transparency) level.")
        )
        self.hud_bg_color_entry = FCColorEntry(icon=QtGui.QIcon(self.app.resource_location + '/set_colors64.png'))

        hud_grid.addWidget(self.hud_bg_label, 6, 0)
        hud_grid.addWidget(self.hud_bg_color_entry, 6, 1)

        # HUD Offset
        self.hud_offset_label = FCLabel('%s:' % _('Offset'))
        self.hud_offset_label.setToolTip(
            _("Set the distance, in pixels, between the HUD and the two nearest canvas edges.")
        )
        self.hud_offset_entry = FCSpinner()
        self.hud_offset_entry.set_range(0, 500)
        self.hud_offset_entry.set_step(1)

        hud_grid.addWidget(self.hud_offset_label, 8, 0)
        hud_grid.addWidget(self.hud_offset_entry, 8, 1)

        # #############################################################################################################
        # Axis Frame
        # #############################################################################################################
        # Axis Size
        self.axis_label = FCLabel('%s' % _("Axis"), bold=True)
        self.layout.addWidget(self.axis_label)

        ax_frame = FCFrame()
        self.layout.addWidget(ax_frame)

        ax_grid = GLay(v_spacing=5, h_spacing=3)
        ax_frame.setLayout(ax_grid)

        # Axis Color
        self.axis_color_label = FCLabel('%s:' % _('Axis Color'))
        self.axis_color_label.setToolTip(
            _("Set the color of the screen axis.")
        )
        self.axis_color_entry = FCColorEntry(icon=QtGui.QIcon(self.app.resource_location + '/set_colors64.png'))

        ax_grid.addWidget(self.axis_color_label, 0, 0)
        ax_grid.addWidget(self.axis_color_entry, 0, 1)

        # Axis Width
        self.axis_width_label = FCLabel('%s:' % _('Axis Width'))
        self.axis_width_label.setToolTip(
            _("Set the line width of the screen axis, in pixels.")
        )
        self.axis_width_entry = FCSpinner()
        self.axis_width_entry.set_range(1, 10)
        self.axis_width_entry.setWrapping(True)

        ax_grid.addWidget(self.axis_width_label, 2, 0)
        ax_grid.addWidget(self.axis_width_entry, 2, 1)

        # Origin marker (issue #114): opt-in +X/+Y stubs and a ring at document (0,0)
        self.origin_marker_cb = FCCheckBox('%s' % _('Origin marker'))
        self.origin_marker_cb.setToolTip(
            _("Draw constant-screen-size +X/+Y stubs and a ring near document (0,0).\n"
              "Follows the Axis toggle."))
        ax_grid.addWidget(self.origin_marker_cb, 4, 0, 1, 2)

        self.origin_stub_x_lbl = FCLabel('%s:' % _('+X stub'))
        self.origin_stub_x_lbl.setToolTip(_("Color of the +X origin stub."))
        self.origin_stub_x_color_entry = FCColorEntry()
        ax_grid.addWidget(self.origin_stub_x_lbl, 6, 0)
        ax_grid.addWidget(self.origin_stub_x_color_entry, 6, 1)

        self.origin_stub_y_lbl = FCLabel('%s:' % _('+Y stub'))
        self.origin_stub_y_lbl.setToolTip(_("Color of the +Y origin stub."))
        self.origin_stub_y_color_entry = FCColorEntry()
        ax_grid.addWidget(self.origin_stub_y_lbl, 8, 0)
        ax_grid.addWidget(self.origin_stub_y_color_entry, 8, 1)

        self.origin_stub_length_lbl = FCLabel('%s:' % _('Stub length'))
        self.origin_stub_length_lbl.setToolTip(_("Length of the origin stubs, in pixels."))
        self.origin_stub_length_spinner = FCSpinner()
        self.origin_stub_length_spinner.set_range(10, 500)
        ax_grid.addWidget(self.origin_stub_length_lbl, 10, 0)
        ax_grid.addWidget(self.origin_stub_length_spinner, 10, 1)

        self.origin_ring_radius_lbl = FCLabel('%s:' % _('Ring radius'))
        self.origin_ring_radius_lbl.setToolTip(_("Radius of the origin ring, in pixels."))
        self.origin_ring_radius_spinner = FCSpinner()
        self.origin_ring_radius_spinner.set_range(1, 100)
        ax_grid.addWidget(self.origin_ring_radius_lbl, 12, 0)
        ax_grid.addWidget(self.origin_ring_radius_spinner, 12, 1)

        # #############################################################################################################
        # Canvas Background Frame (issue #114)
        # #############################################################################################################
        self.canvas_bg_label = FCLabel('%s' % _("Canvas Background"), bold=True)
        self.layout.addWidget(self.canvas_bg_label)

        cb_frame = FCFrame()
        self.layout.addWidget(cb_frame)

        cb_grid = GLay(v_spacing=5, h_spacing=3)
        cb_frame.setLayout(cb_grid)

        self.canvas_gradient_cb = FCCheckBox('%s' % _('Gradient'))
        self.canvas_gradient_cb.setToolTip(
            _("Paint the 2D canvas background with a vertical screen-space gradient\n"
              "instead of the solid theme background. The 3D canvas is not affected."))
        cb_grid.addWidget(self.canvas_gradient_cb, 0, 0, 1, 2)

        self.canvas_grad_top_lbl = FCLabel('%s:' % _('Top color'))
        self.canvas_grad_top_lbl.setToolTip(
            _("Top color of the gradient. Empty keeps the theme gradient colors."))
        self.canvas_gradient_top_color_entry = FCColorEntry()
        cb_grid.addWidget(self.canvas_grad_top_lbl, 2, 0)
        cb_grid.addWidget(self.canvas_gradient_top_color_entry, 2, 1)

        self.canvas_grad_bottom_lbl = FCLabel('%s:' % _('Bottom color'))
        self.canvas_grad_bottom_lbl.setToolTip(
            _("Bottom color of the gradient. Empty keeps the theme gradient colors."))
        self.canvas_gradient_bottom_color_entry = FCColorEntry()
        cb_grid.addWidget(self.canvas_grad_bottom_lbl, 4, 0)
        cb_grid.addWidget(self.canvas_gradient_bottom_color_entry, 4, 1)

        # #############################################################################################################
        # Mouse Frame
        # #############################################################################################################
        self.mouse_lbl = FCLabel('%s' % _("Mouse Settings"), bold=True)
        self.layout.addWidget(self.mouse_lbl)

        m_frame = FCFrame()
        self.layout.addWidget(m_frame)

        m_grid = GLay(v_spacing=5, h_spacing=3)
        m_frame.setLayout(m_grid)

        # Mouse Cursor Shape
        self.cursor_lbl = FCLabel('%s:' % _('Cursor Shape'))
        self.cursor_lbl.setToolTip(
           _("Choose a mouse cursor shape.\n"
             "- Small -> with a customizable size.\n"
             "- Big -> Infinite lines")
        )

        self.cursor_radio = RadioSet([
            {"label": _("Small"), "value": "small"},
            {"label": _("Big"), "value": "big"}
        ], orientation='horizontal', compact=True)

        m_grid.addWidget(self.cursor_lbl, 0, 0)
        m_grid.addWidget(self.cursor_radio, 0, 1)

        # Axis markers of the small cursor
        self.axis_markers_cb = FCCheckBox(label='%s' % _('Axis Markers'))
        self.axis_markers_cb.setToolTip(
            _("Show a thin line on each axis of the Plot Area,\n"
              "at the position of the mouse cursor.\n"
              "Available only for the Small cursor shape.")
        )
        m_grid.addWidget(self.axis_markers_cb, 1, 0, 1, 2)

        # Mouse Cursor Size
        self.cursor_size_lbl = FCLabel('%s:' % _('Cursor Size'))
        self.cursor_size_lbl.setToolTip(
           _("Set the size of the mouse cursor, in pixels.")
        )

        self.cursor_size_entry = FCSpinner()
        self.cursor_size_entry.set_range(10, 70)
        self.cursor_size_entry.setWrapping(True)

        m_grid.addWidget(self.cursor_size_lbl, 2, 0)
        m_grid.addWidget(self.cursor_size_entry, 2, 1)

        # Cursor Width
        self.cursor_width_lbl = FCLabel('%s:' % _('Cursor Width'))
        self.cursor_width_lbl.setToolTip(
           _("Set the line width of the mouse cursor, in pixels.")
        )

        self.cursor_width_entry = FCSpinner()
        self.cursor_width_entry.set_range(1, 10)
        self.cursor_width_entry.setWrapping(True)

        m_grid.addWidget(self.cursor_width_lbl, 4, 0)
        m_grid.addWidget(self.cursor_width_entry, 4, 1)

        # Cursor Color Enable
        self.mouse_cursor_color_cb = FCCheckBox(label='%s' % _('Cursor Color'))
        self.mouse_cursor_color_cb.setToolTip(
            _("Check this box to color mouse cursor.")
        )
        m_grid.addWidget(self.mouse_cursor_color_cb, 6, 0, 1, 2)

        # Cursor Color
        self.mouse_color_label = FCLabel('%s:' % _('Cursor Color'))
        self.mouse_color_label.setToolTip(
            _("Set the color of the mouse cursor.")
        )
        self.mouse_cursor_entry = FCColorEntry(icon=QtGui.QIcon(self.app.resource_location + '/set_colors64.png'))

        m_grid.addWidget(self.mouse_color_label, 8, 0)
        m_grid.addWidget(self.mouse_cursor_entry, 8, 1)

        self.mois = OptionalInputSection(
            self.mouse_cursor_color_cb,
            [
                self.mouse_color_label,
                self.mouse_cursor_entry
            ]
        )

        # Select mouse pan button
        self.panbuttonlabel = FCLabel('%s:' % _('Pan Button'))
        self.panbuttonlabel.setToolTip(
            _("Select the mouse button to use for panning:\n"
              "- MMB --> Middle Mouse Button\n"
              "- RMB --> Right Mouse Button")
        )
        self.pan_button_radio = RadioSet([{'label': _('MMB'), 'value': '3'},
                                          {'label': _('RMB'), 'value': '2'}], compact=True)

        m_grid.addWidget(self.panbuttonlabel, 10, 0)
        m_grid.addWidget(self.pan_button_radio, 10, 1)

        # Multiple Selection Modifier Key
        self.mselectlabel = FCLabel('%s:' % _('Multi-Selection'))
        self.mselectlabel.setToolTip(
            _("Select the key used for multiple selection.")
        )
        self.mselect_radio = RadioSet([{'label': _('CTRL'), 'value': 'Control'},
                                       {'label': _('SHIFT'), 'value': 'Shift'}], compact=True)

        m_grid.addWidget(self.mselectlabel, 50, 0)
        m_grid.addWidget(self.mselect_radio, 50, 1)

        # #############################################################################################################
        # Parameters Frame
        # #############################################################################################################
        self.par_label = FCLabel(_('Parameters'), bold=True)
        self.layout.addWidget(self.par_label)

        par_frame = FCFrame()
        self.layout.addWidget(par_frame)

        par_grid = GLay(v_spacing=5, h_spacing=3)
        par_frame.setLayout(par_grid)

        # Delete confirmation
        self.delete_conf_cb = FCCheckBox(_('Delete object confirmation'))
        self.delete_conf_cb.setToolTip(
            _("When checked the application will ask for user confirmation\n"
              "whenever the Delete object(s) event is triggered, either by\n"
              "menu shortcut or key shortcut.")
        )
        par_grid.addWidget(self.delete_conf_cb, 0, 0, 1, 2)

        # Ask to save on exit
        self.ask_save_exit_cb = FCCheckBox(_('Ask to save on exit'))
        self.ask_save_exit_cb.setToolTip(
            _("When checked the application will ask to save the project(s)\n"
              "with unsaved changes when the application is closed.\n"
              "When unchecked the unsaved changes are discarded on exit.")
        )
        par_grid.addWidget(self.ask_save_exit_cb, 1, 0, 1, 2)

        self.allow_edit_cb = FCCheckBox(_("Allow Edit"))
        self.allow_edit_cb.setToolTip(
            _("When checked, the user can edit the object names in the Project Tab\n"
              "by clicking on the object name. Active after restart.")
        )
        par_grid.addWidget(self.allow_edit_cb, 2, 0, 1, 2)

        # Open behavior
        self.open_style_cb = FCCheckBox('%s' % _('"Open" behavior'))
        self.open_style_cb.setToolTip(
            _("When checked the path for the last saved file is used when saving files,\n"
              "and the path for the last opened file is used when opening files.\n\n"
              "When unchecked the path for opening files is the one used last: either the\n"
              "path for saving files or the path for opening files.")
        )

        par_grid.addWidget(self.open_style_cb, 4, 0, 1, 2)

        # Enable/Disable ToolTips globally
        self.toggle_tooltips_cb = FCCheckBox(label=_('Enable ToolTips'))
        self.toggle_tooltips_cb.setToolTip(
            _("Check this box if you want to have toolTips displayed\n"
              "when hovering with mouse over items throughout the App.")
        )

        par_grid.addWidget(self.toggle_tooltips_cb, 6, 0, 1, 2)

        # Bookmarks Limit in the Help Menu
        self.bm_limit_spinner = FCSpinner()
        self.bm_limit_spinner.set_range(0, 9999)
        self.bm_limit_label = FCLabel('%s:' % _('Bookmarks limit'))
        self.bm_limit_label.setToolTip(
            _("The maximum number of bookmarks that may be installed in the menu.\n"
              "The number of bookmarks in the bookmark manager may be greater\n"
              "but the menu will hold only so much.")
        )

        par_grid.addWidget(self.bm_limit_label, 8, 0)
        par_grid.addWidget(self.bm_limit_spinner, 8, 1)

        # Activity monitor icon
        self.activity_label = FCLabel('%s:' % _("Activity Icon"))
        self.activity_label.setToolTip(
            _("Select the GIF that show activity when FlatCAM is active.")
        )
        self.activity_combo = FCComboBox()
        self.activity_combo.addItems(['Ball black', 'Ball green', 'Arrow green', 'Spinner green', 'Eclipse green'])

        par_grid.addWidget(self.activity_label, 10, 0)
        par_grid.addWidget(self.activity_combo, 10, 1)

        # Undo / Redo history limits
        self.history_steps_spinner = FCSpinner()
        self.history_steps_spinner.set_range(1, 1000)
        self.history_steps_label = FCLabel('%s:' % _('Undo steps'))
        self.history_steps_label.setToolTip(
            _("The number of actions that Undo can go back, for each project.")
        )
        par_grid.addWidget(self.history_steps_label, 11, 0)
        par_grid.addWidget(self.history_steps_spinner, 11, 1)

        self.history_memory_spinner = FCSpinner()
        self.history_memory_spinner.set_range(16, 4096)
        self.history_memory_label = FCLabel('%s:' % _('Undo RAM'))
        self.history_memory_label.setToolTip(
            _("The memory that the Undo history can keep for each project.\n"
              "The oldest steps are dropped first. In megabytes.")
        )
        par_grid.addWidget(self.history_memory_label, 12, 0)
        par_grid.addWidget(self.history_memory_spinner, 12, 1)

        GLay.set_common_column_size(
            [grids_grid, m_grid, par_grid, wk_grid, fnt_grid, hud_grid, ax_grid, cb_grid], 0
        )

        self.layout.addStretch()

        self.cursor_radio.activated_custom.connect(lambda val: self.axis_markers_cb.setEnabled(val == 'small'))
        self.axis_markers_cb.stateChanged.connect(self.on_axis_markers)
        self.mouse_cursor_color_cb.stateChanged.connect(self.on_mouse_cursor_color_enable)
        self.mouse_cursor_entry.editingFinished.connect(self.on_mouse_cursor_entry)

        self.axis_color_entry.editingFinished.connect(self.on_axis_color_entry)
        self.axis_width_entry.valueChanged.connect(self.on_axis_width_entry)

        for key, widget, signal in (
                ('global_hud_position', self.hud_position_combo, self.hud_position_combo.currentIndexChanged),
                ('global_hud_text_color_enabled', self.hud_text_color_cb, self.hud_text_color_cb.stateChanged),
                ('global_hud_text_color', self.hud_text_color_entry, self.hud_text_color_entry.editingFinished),
                ('global_hud_bg_color', self.hud_bg_color_entry, self.hud_bg_color_entry.editingFinished),
                ('global_hud_offset', self.hud_offset_entry, self.hud_offset_entry.valueChanged)):
            signal.connect(lambda *_args, k=key, w=widget: self.on_hud_changed(k, w))

        # the opt-in canvas grid options (issue #114): each write applies the changed option to the canvas
        for key, widget, signal, apply_attr in (
                ('global_grid_snap_sync', self.grid_snap_sync_cb, self.grid_snap_sync_cb.stateChanged, 'apply_grid_spacing'),
                ('global_grid_major_every', self.grid_major_every_spinner, self.grid_major_every_spinner.valueChanged, 'apply_grid_spacing'),
                ('global_grid_contrast', self.grid_contrast_spinner, self.grid_contrast_spinner.valueChanged, 'apply_grid_spacing'),
                ('global_grid_scaling_mode', self.grid_scaling_combo, self.grid_scaling_combo.currentIndexChanged, 'apply_grid_spacing'),
                ('global_origin_marker', self.origin_marker_cb, self.origin_marker_cb.stateChanged, 'apply_origin_marker'),
                ('global_origin_stub_x_color', self.origin_stub_x_color_entry, self.origin_stub_x_color_entry.editingFinished, 'apply_origin_marker'),
                ('global_origin_stub_y_color', self.origin_stub_y_color_entry, self.origin_stub_y_color_entry.editingFinished, 'apply_origin_marker'),
                ('global_origin_stub_length', self.origin_stub_length_spinner, self.origin_stub_length_spinner.valueChanged, 'apply_origin_marker'),
                ('global_origin_ring_radius', self.origin_ring_radius_spinner, self.origin_ring_radius_spinner.valueChanged, 'apply_origin_marker'),
                ('global_canvas_gradient', self.canvas_gradient_cb, self.canvas_gradient_cb.stateChanged, 'apply_canvas_gradient'),
                ('global_canvas_gradient_top_color', self.canvas_gradient_top_color_entry, self.canvas_gradient_top_color_entry.editingFinished, 'apply_canvas_gradient'),
                ('global_canvas_gradient_bottom_color', self.canvas_gradient_bottom_color_entry, self.canvas_gradient_bottom_color_entry.editingFinished, 'apply_canvas_gradient')):
            signal.connect(lambda *_args, k=key, w=widget, a=apply_attr: self.on_canvas_option_changed(k, w, a))

    def on_mouse_cursor_color_enable(self, val):
        if val:
            self.app.cursor_color_3D = _database_option(self.app, "global_cursor_color")
        else:
            theme_settings = QtCore.QSettings("Open Source", "FlatCAM_EVO")
            if theme_settings.contains("theme"):
                theme = theme_settings.value('theme', type=str)
            else:
                theme = 'default'

            if theme_settings.contains("dark_canvas"):
                dark_canvas = theme_settings.value('dark_canvas', type=bool)
            else:
                dark_canvas = False

            if (theme == 'default' or theme == 'light') and not dark_canvas:
                self.app.cursor_color_3D = 'black'
            else:
                self.app.cursor_color_3D = 'gray'
        self._apply_cursor_color()

    def on_mouse_cursor_entry(self):
        self.app.options['global_cursor_color'] = self.mouse_cursor_entry.get_value()
        if self.mouse_cursor_color_cb.get_value():
            self.app.cursor_color_3D = _database_option(self.app, "global_cursor_color")
            self._apply_cursor_color()

    def _apply_cursor_color(self):
        # the canvas cursors (small and big) draw with plotcanvas.cursor_color, not with app.cursor_color_3D
        plotcanvas = getattr(self.app, 'plotcanvas', None)
        if plotcanvas is not None and hasattr(plotcanvas, 'cursor_h_line'):
            plotcanvas.cursor_color = self.app.cursor_color_3D

    def on_axis_markers(self, *args):
        self.app.options['global_cursor_axis_markers'] = self.axis_markers_cb.get_value()
        plotcanvas = getattr(self.app, 'plotcanvas', None)
        if plotcanvas is not None:
            plotcanvas.update()

    def on_axis_color_entry(self):
        self.app.options['global_axis_color'] = self.axis_color_entry.get_value()
        self.app.plotcanvas.apply_axis_color()

    def on_axis_width_entry(self, *args):
        self.app.options['global_axis_width'] = self.axis_width_entry.get_value()
        plotcanvas = getattr(self.app, 'plotcanvas', None)
        if plotcanvas is not None:
            plotcanvas.apply_axis_width()

    def on_hud_changed(self, key, widget):
        # only the changed option is written: the other widgets may still hold stale values while the form loads
        self.app.options[key] = widget.get_value()
        plotcanvas = getattr(self.app, 'plotcanvas', None)
        if plotcanvas is not None:
            plotcanvas.apply_hud_options()

    def on_canvas_option_changed(self, key, widget, apply_attr):
        # only the changed option is written: the other widgets may still hold stale values while the form loads
        self.app.options[key] = widget.get_value()
        plotcanvas = getattr(self.app, 'plotcanvas', None)
        if plotcanvas is not None and hasattr(plotcanvas, apply_attr):
            getattr(plotcanvas, apply_attr)()
