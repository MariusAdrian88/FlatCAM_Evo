"""Page layout shared by print preview and direct printing."""

import sys

from PyQt6 import QtCore, QtGui, QtPrintSupport, QtWidgets


Unit = QtGui.QPageLayout.Unit
PageSize = QtGui.QPageSize


def _settings():
    settings = QtCore.QSettings("Open Source", "FlatCAM_EVO")
    settings.beginGroup("print/page")
    return settings


def _unit(units):
    return Unit.Inch if units.upper() == 'IN' else Unit.Millimeter


def _set_units(layout, units):
    unit = _unit(units)
    if layout.units() != unit:
        # QPageLayout.setUnits rounds to hundredths of an inch. Preserve the
        # physical margins when changing the display units.
        margins = layout.margins(Unit.Millimeter)
        layout.setUnits(unit)
        if unit == Unit.Inch:
            margins /= 25.4
        layout.setMargins(margins)


def save_page(printer):
    settings = _settings()
    printer.page_orientation_selected = True
    layout = printer.pageLayout()
    page = layout.pageSize()
    settings.setValue("size", page.id().value)
    settings.setValue("dimensions", page.size(PageSize.Unit.Millimeter))
    settings.setValue("orientation", layout.orientation().value)
    margins = layout.margins(Unit.Millimeter)
    settings.setValue("margins", [margins.left(), margins.top(), margins.right(), margins.bottom()])
    if printer.printerName():
        settings.setValue("source/" + printer.printerName(), printer.paperSource().value)


def create_printer(units):
    printer = QtPrintSupport.QPrinter()
    restore_page(printer, units)
    return printer


def restore_page(printer, units):
    settings = _settings()
    layout = printer.pageLayout()
    layout.setUnits(Unit.Millimeter)
    if settings.contains("size"):
        try:
            page_id = PageSize.PageSizeId(int(settings.value("size")))
            if page_id == PageSize.PageSizeId.Custom:
                page = PageSize(settings.value("dimensions"), PageSize.Unit.Millimeter)
            else:
                page = PageSize(page_id)
            orientation = QtGui.QPageLayout.Orientation(int(settings.value("orientation")))
            margins = QtCore.QMarginsF(*map(float, settings.value("margins")))
            if page.isValid():
                printer.page_orientation_selected = True
                layout.setPageSize(page, layout.minimumMargins())
                layout.setOrientation(orientation)
                layout.setMargins(margins, QtGui.QPageLayout.OutOfBoundsPolicy.Clamp)
        except (TypeError, ValueError, OverflowError):
            # Keep driver defaults if the saved layout cannot be decoded.
            pass
    _set_units(layout, units)
    printer.setPageLayout(layout)
    if printer.printerName():
        source = settings.value("source/" + printer.printerName())
        if source is not None:
            try:
                printer.setPaperSource(printer.PaperSource(int(source)))
            except (TypeError, ValueError, OverflowError):
                pass


def setup_page(printer, units, parent):
    layout = printer.pageLayout()
    _set_units(layout, units)
    printer.setPageLayout(layout)
    dialog = QtPrintSupport.QPageSetupDialog(printer, parent)
    if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
        return False
    if sys.platform == 'darwin':
        # NSPageLayout supplies paper and orientation, not our editor margins.
        printer.setPageMargins(layout.margins(), layout.units())
    save_page(printer)
    return True


def edit_margins(printer, units, parent):
    """Supplement the native macOS paper panel with FlatCAM-unit margins."""
    dialog = QtWidgets.QDialog(parent)
    dialog.setWindowTitle(_("Margins"))
    form = QtWidgets.QFormLayout(dialog)
    layout = printer.pageLayout()
    _set_units(layout, units)
    margins = layout.margins()
    minimum = layout.minimumMargins()
    fields = []
    for label, side in zip((_("Left"), _("Top"), _("Right"), _("Bottom")),
                           ("left", "top", "right", "bottom")):
        field = QtWidgets.QDoubleSpinBox(dialog)
        field.setDecimals(4 if layout.units() == Unit.Inch else 2)
        field.setRange(getattr(minimum, side)(), 10000)
        field.setSuffix(" " + units.lower())
        field.setValue(getattr(margins, side)())
        form.addRow(label, field)
        fields.append(field)
    buttons = QtWidgets.QDialogButtonBox
    actions = buttons(buttons.StandardButton.Ok | buttons.StandardButton.Cancel)
    actions.accepted.connect(dialog.accept)
    actions.rejected.connect(dialog.reject)
    form.addRow(actions)
    while dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
        margins = QtCore.QMarginsF(*(field.value() for field in fields))
        if layout.setMargins(margins) and layout.paintRect().isValid() and printer.setPageLayout(layout):
            save_page(printer)
            return True
        QtWidgets.QMessageBox.warning(dialog, _("Margins"), _("Margins must leave a printable area."))
    return False
