# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     12/25/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################
"""The levelling part of the G-code Sender (tool.levelling): the probe points and the height map of the machine."""

import gettext
import appTranslation as fcTranslate
import builtins

from appPlugins.Common.levelling_core import LevellingCore

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


class SenderLevelling(LevellingCore):
    """self.host is the ToolGCodeSender: its UI, its 3D view and its GRBL client."""

    def on_level_changed(self, checked):
        """Beginner hides the web pendant, Optional stop, Block delete, the baud list menu and the Configuration tab."""
        super().on_level_changed(checked)
        self.host.ui.set_advanced(checked)
        self.host._connection_controls()
        self.host._pendant_show()    # a running pendant stays visible also in Beginner

    def on_avoid_exc_holes(self, state):
        super().on_avoid_exc_holes(state)
        self.host.ui.avoid_exc_label.setVisible(bool(state))
        self.host.ui.avoid_exc_combo.setVisible(bool(state))
        self.host._update_3d_excellon()

    def _avoidance_excellon_objects(self):
        name = self.host.ui.avoid_exc_combo.get_value()
        obj = self.app.collection.get_by_name(name) if name else None
        if obj is None or obj.kind != 'excellon':
            raise ValueError(_("Select an Excellon object to avoid its holes."))
        return [obj]

    def show_probing_geo(self, state, reset=False):
        if self.host.view3d is not None and (reset or not state):
            self.host.view3d.probing_shapes.clear(update=True)
        super().show_probing_geo(state, reset=reset)

    def add_probing_shape(self, **kwargs):
        key = super().add_probing_shape(**kwargs)
        if self.host.view3d is not None:
            self.host.view3d.probing_shapes.add(tolerance=self.host.drawing_tolerance, layer=0, **kwargs)
        return key

    def plot_probing_geo(self, geometry, visibility, custom_color=None):
        super().plot_probing_geo(geometry, visibility, custom_color=custom_color)
        if self.host.view3d is not None:
            if visibility:
                self.host.view3d.probing_shapes.redraw()
            else:
                self.host.view3d.probing_shapes.clear(update=True)

    def _al_arc_segment(self, target_obj):
        """The longest chord of 1 piece of a split arc, in the units of the job: a preference of the sender."""
        return self.host._mm_option("tools_grbl_arc_segment", 0.5, target_obj.units)

    # ------------------------------------------------------------------
    # hooks of the levelling core
    # ------------------------------------------------------------------
    def _al_set_buttons_enabled(self, enabled):
        self.host.ui.grbl_get_heightmap_button.setEnabled(enabled and self.host.action_allowed('probe') is None)
        self.host.ui.grbl_save_height_map_button.setDisabled(not enabled)

    def _is_supported_al_target(self, target_obj):
        return self.host._is_supported_target(target_obj)

    def _al_map_changed(self):
        # the 3D view holds a cached mesh; clear it when the map is gone or invalidated
        self.host._update_3d_height_map()

    def _al_result_lock(self):
        return self.host.grbl._grbl_op_lock

    def _al_result_retired(self, result):
        op = result.get('operation')
        return (op is not None and op.cancel.is_set()) or (
                'safety_generation' in result and
                result['safety_generation'] != self.host.grbl._grbl_safety_generation)

    def _al_on_publish_locked(self, result):
        # _on_al_result_ready() holds _grbl_op_lock: the heights and this increment are 1 step
        self.host.grbl._start_seq += 1

    def _invalidate_start_requests(self):
        """Make the pending levelled Start requests old. Never call it with _grbl_op_lock held."""
        with self.host.grbl._grbl_op_lock:
            self.host.grbl._start_seq += 1

    def _al_on_height_map_ready(self, target_obj, result=None):
        # _on_al_result_ready() calls this hook after it released _grbl_op_lock, so the helper is safe here
        # (the increment under the lock, before the publication, is _al_on_publish_locked)
        self._invalidate_start_requests()
        # the levelled job belongs to the old map; the next Start makes it again
        self.host.job_map_generation = None
        # the map belongs to the correction that its points were probed under (a probe log of an imported map
        # names it in its header); a map of no correction has None
        self.host._al_map_calibration = None if result is None else result.get('calibration')
        # bind the map to the GRBL frame of the probe; an imported map has no frame yet
        if result is not None and result.get('kind') == 'probe':
            self._al_map_frame = result.get('frame')
            self._al_map_imported = False
        else:
            self._al_map_frame = None
            self._al_map_imported = True
        self.app.inform.emit('[success] %s' % _("The height map is ready."))
        self.host._update_3d_height_map()
