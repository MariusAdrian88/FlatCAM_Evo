def bind_cutout_depth_fields(ui):
    """Keep the Cutout tool and its Preferences page on the same visibility rules."""
    def update_visibility():
        strategy = ui.depth_strategy_combo.get_value()
        for label, entry, visible in (
                (ui.maxdepth_label, ui.maxdepth_entry, strategy in ('multi', 'ramp')),
                (ui.advance_label, ui.advance_entry, strategy == 'helical'),
                (ui.ramp_angle_label, ui.ramp_angle_entry, strategy == 'ramp')):
            label.setVisible(visible)
            entry.setVisible(visible)

    ui.depth_strategy_combo.currentIndexChanged.connect(update_visibility)
    update_visibility()
