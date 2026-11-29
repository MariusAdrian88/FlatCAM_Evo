from PyQt6.QtCore import QSignalBlocker


def refresh_unit_views(app) -> None:
    """Show the active project's lengths without writing widget values back."""
    ui = getattr(app, 'ui', None)
    if ui is None:
        return
    for name, key in (('grid_gap_x_entry', 'global_gridx'), ('grid_gap_y_entry', 'global_gridy')):
        entry = getattr(ui, name, None)
        if entry is not None:
            with QSignalBlocker(entry):
                # Gerber snapping reads the grid spacing from this text.
                entry.setText(str(app.options[key]))
    preferences = getattr(app, 'preferencesUiManager', None)
    if preferences is not None:
        preferences.defaults_write_form(source_dict=dict(app.options))
