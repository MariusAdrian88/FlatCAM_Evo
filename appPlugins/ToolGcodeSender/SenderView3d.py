# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     10/16/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################

"""The visuals of the GRBL Sender in the Plot 3D tab: toolpath, accepted path, tool marker, height map."""

import numpy as np
from PyQt6 import QtCore, QtWidgets
from vispy import scene
from vispy.color import Colormap

from appPlugins.ToolGcodeSender.SenderStatusUI import DroPanel, SenderOverlay

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext

RAPID_COLOR = (0.55, 0.55, 0.55, 0.6)
CUT_COLOR = (0.10, 0.45, 0.90, 1.0)
# an arc that the sender streams as an arc and the display could not split: drawn as its chord
CHORD_COLOR = (0.35, 0.35, 0.35, 1.0)
ACCEPTED_COLOR = (0.10, 0.70, 0.30, 1.0)
SELECTED_COLOR = (0.90, 0.10, 0.10, 1.0)
TOOL_COLOR = (0.90, 0.10, 0.10, 1.0)


MAX_LINES = 1000000     # about 0.4 GB for the path: a longer program is not drawn (the job itself is not affected)


def drawable(lines):
    """:return: the display lines, or no line when the program is too long for the 3D view"""
    return lines if len(lines) <= MAX_LINES else []


def incomplete_note(lines, chord_lines=()):
    """
    The 3D path draws a move only when its start and its end are known (gcode_segment.parse_toolpath()).

    :param lines:       the display lines that parse_toolpath() got.
    :param chord_lines: the line indexes of the arcs that are drawn as 1 straight line.
    :return: a note for the operator when the path is not complete, else None.
    """
    from appPlugins.Common.gcode_segment import _ModalState

    if len(lines) > MAX_LINES:
        return _("The program is too long for the 3D view. The path is not drawn. The job is not affected.")
    state = _ModalState(None)
    known = gaps = False
    for line in lines:
        info = state.advance(line)
        if info is None or not info['axes'] or info['blocked'] or state.motion not in (0, 1, 2, 3):
            continue
        if known and None in [info['start'][axis] for axis in 'XYZ'] + [state.pos[axis] for axis in 'XYZ']:
            # the position was known and got lost: the moves until X, Y and Z are known again are not drawn
            gaps = True
        known = known or None not in state.pos.values()
    notes = []
    if gaps:
        notes.append(_("Some moves are not drawn: the position is not known after G53, G92, G10, G28/G30 "
                       "or a change of the work offset or the tool length."))
    if chord_lines:
        notes.append(_("Some arcs are drawn as straight lines (arcs in G18/G19 or arcs that could not be split)."))
    if not notes:
        return None
    return '%s %s' % (_("The 3D view is not complete for this job."), ' '.join(notes))


class SenderView3d:
    def __init__(self, canvas):
        """:param canvas: the PlotCanvas3d of app.plotcanvas3d."""
        self.canvas = canvas
        parent = canvas.view.scene
        self.path = scene.visuals.Line(parent=parent, connect='segments', width=1.5, method='gl')
        self.accepted = scene.visuals.Line(parent=parent, connect='segments', width=2.5, method='gl')
        self.selected = scene.visuals.Line(parent=parent, connect='segments', width=3.5, method='gl')
        self.selected.set_gl_state('translucent', depth_test=False)
        self._selection_timer = QtCore.QTimer(getattr(canvas, 'native', None))
        self._selection_timer.setInterval(500)
        self._selection_timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self._selection_timer.timeout.connect(self._flash_selection)
        self.tool = scene.visuals.Markers(parent=parent)
        self.probing_shapes = canvas.new_shape_collection(layers=1)
        self.excellon_shapes = canvas.new_shape_collection(layers=1)
        self.mesh = None
        self.z_scale = 10.0
        self._segments = []
        self._pos = np.zeros((0, 3), dtype=np.float32)
        self._seg_lines = np.zeros(0, dtype=int)
        self._accepted_k = -1
        self.has_selection = False
        self._cleared = False
        native = getattr(canvas, 'native', None)
        self.dro = DroPanel(native) if isinstance(native, QtWidgets.QWidget) else None
        self.overlay = SenderOverlay(native, self.dro) if self.dro is not None else None
        self._coordinate_timer = QtCore.QTimer(native)
        self._coordinate_timer.setSingleShot(True)
        self._coordinate_timer.setInterval(3000)
        # no report for 3 s: the values stay, in the stale look
        self._coordinate_timer.timeout.connect(lambda: self.dro.set_stale(True) if self.dro is not None else None)
        if self.dro is not None:
            self.dro.move(12, 12)
            self.set_coordinates(None, None, None)

    def mount_controls(self, header, estop, progress=None, **jog):
        """:param jog: jog, jog_collapsed, jog_toggled, jog_stop: see SenderOverlay.mount_controls()."""
        if self.overlay is not None:
            self.overlay.mount_controls(header, estop, progress, **jog)

    def jog_pad_visible(self):
        return self.overlay is not None and self.overlay.jog_pad_visible()

    def detach_controls(self):
        if self.overlay is not None:
            self.overlay.detach_controls()

    def set_coordinates(self, work, machine, units, stale=False, wcs=None, state=None, not_homed=False):
        """
        The DRO panel is a Qt child of the viewport: independent of every scene/camera transform. It stays
        visible while a report comes (state is given); with no state and no values it is hidden.
        """
        self._coordinate_timer.stop()
        if self.dro is None:
            return
        if state is None and work is None and machine is None:
            self.dro.clear()
            self.dro.hide()
            return
        self.dro.set_values(work, machine, units if units in ('MM', 'IN') else None, wcs, state, stale, not_homed)
        self.dro.show()
        self.dro.raise_()
        if work is not None or machine is not None:
            self._coordinate_timer.start()

    def set_toolpath(self, segments, chord_lines=()):
        """
        :param segments:    the list of gcode_segment.parse_toolpath(): (stream line index, start, end, rapid).
        :param chord_lines: the stream line indexes whose segment is the chord of an arc that was not split:
                            they are drawn in the grey CHORD_COLOR.
        """
        self.set_prepared_toolpath(self.prepare_toolpath(segments, chord_lines))

    @staticmethod
    def prepare_toolpath(segments, chord_lines=()):
        """Build the path buffers in a worker, without accessing the scene."""
        segments = list(segments)
        chord_lines = set(chord_lines)
        pos = np.array([p for _i, a, b, _r in segments for p in (a, b)], dtype=np.float32).reshape(-1, 3)
        colors = np.array(
            [c for i, _a, _b, r in segments
             for c in ((CHORD_COLOR if i in chord_lines else (RAPID_COLOR if r else CUT_COLOR)),) * 2],
            dtype=np.float32).reshape(-1, 4)
        return segments, pos, colors

    def set_prepared_toolpath(self, prepared):
        """Upload prepared buffers on the GUI thread."""
        self._segments, pos, colors = prepared
        self._pos = pos
        self._seg_lines = np.array([s[0] for s in self._segments])
        self._accepted_k = -1
        # VisPy cannot draw an empty color array: an empty path gets 1 color
        self.path.set_data(pos=pos, color=colors if len(colors) else CUT_COLOR)
        self.accepted.set_data(pos=np.zeros((0, 3), dtype=np.float32))
        self.set_selected_line(None)

    def set_accepted(self, last_line_index):
        """
        Draw the segments of the lines up to and including `last_line_index` in the accepted color:
        the lines that GRBL accepted. The tool marker shows the real position of the tool.
        """
        # the line index of the segments does not decrease; each segment has 2 vertices
        k = int(np.searchsorted(self._seg_lines, last_line_index, side='right'))
        if k == self._accepted_k:
            return
        self._accepted_k = k
        if k == 0:
            self.accepted.set_data(pos=np.zeros((0, 3), dtype=np.float32))
            return
        self.accepted.set_data(pos=self._pos[:2 * k], color=ACCEPTED_COLOR)

    def set_selected_line(self, line_index):
        """Highlight one program line or a collection of lines, preserving accepted progress."""
        indexes = {line_index} if line_index is None or isinstance(line_index, int) else set(line_index)
        pos = np.array([p for i, a, b, _r in self._segments if i in indexes for p in (a, b)],
                       dtype=np.float32).reshape(-1, 3)
        self.selected.set_data(pos=pos, color=SELECTED_COLOR)
        self.has_selection = len(pos) > 0
        self.selected.visible = True
        if len(pos):
            self._selection_timer.start()
        else:
            self._selection_timer.stop()

    def _flash_selection(self):
        self.selected.visible = not self.selected.visible

    def set_tool_position(self, xyz):
        self.tool.set_data(pos=np.array([tuple(xyz)[:3]], dtype=np.float32), face_color=TOOL_COLOR, size=10)

    def set_height_map(self, grid_data, z_scale=None):
        """
        :param grid_data: (xs, ys, grid) of build_bilinear_grid(), or None to remove the mesh.
        :param z_scale:   the factor of the height for the display.
        """
        if z_scale is not None:
            self.z_scale = z_scale
        if self.mesh is not None:
            self.mesh.parent = None
            self.mesh = None
        if grid_data is None:
            return
        xs, ys, grid = grid_data
        vertices = np.array([(x, y, grid[j][i] * self.z_scale)
                             for j, y in enumerate(ys) for i, x in enumerate(xs)], dtype=np.float32)
        faces = []
        nx = len(xs)
        for j in range(len(ys) - 1):
            for i in range(nx - 1):
                a = j * nx + i
                faces.append((a, a + 1, a + nx))
                faces.append((a + 1, a + nx + 1, a + nx))
        z = vertices[:, 2]
        span = float(z.max() - z.min()) or 1.0
        cmap = Colormap([(0.13, 0.27, 0.65), (0.19, 0.72, 0.47), (0.84, 0.19, 0.15)])
        colors = cmap.map((z - z.min()) / span)
        self.mesh = scene.visuals.Mesh(vertices=vertices, faces=np.array(faces, dtype=np.uint32),
                                       vertex_colors=colors, parent=self.canvas.view.scene)
        self.mesh.opacity = 0.7

    def clear(self):
        """Remove the visuals from the scene. It is safe to call it more than 1 time."""
        if self._cleared:
            return
        self._cleared = True
        # the callers drop the view after clear(): the timers and their slots must not keep it (and its arrays)
        for timer in (self._selection_timer, self._coordinate_timer):
            timer.stop()
            timer.timeout.disconnect()
            timer.deleteLater()
        self._segments = []
        self._pos = np.zeros((0, 3), dtype=np.float32)
        self._seg_lines = np.zeros(0, dtype=int)
        if self.overlay is not None:
            self.overlay.clear()
            self.overlay = None
        if self.dro is not None:
            self.dro.hide()
            self.dro.deleteLater()
            self.dro = None
        self.probing_shapes.clear(update=True)
        self.probing_shapes.parent = None
        self.excellon_shapes.clear(update=True)
        self.excellon_shapes.parent = None
        for visual in (self.path, self.accepted, self.selected, self.tool):
            if visual.parent is not None:
                visual.parent = None
        self.set_height_map(None)
