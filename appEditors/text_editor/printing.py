"""Paginate editor content once using the printer's printable rectangle."""

from PyQt6 import QtCore, QtGui


def print_editor(editor, printer):
    from appEditors.text_editor.code_edit import CodeEdit

    if isinstance(editor, CodeEdit):
        # CodeEdit completes syntax highlighting and temporarily unfolds the document.
        editor.print(printer)
    else:
        print_document(editor.document(), printer)


def print_document(source, printer):
    # QTextDocument.print adds 20 mm on each side for unpaginated documents.
    # Lay out a copy so printing never changes wrapping or undo in the editor.
    document = source.clone()
    document.documentLayout().setPaintDevice(printer)
    document.setDocumentMargin(0)
    option = document.defaultTextOption()
    option.setWrapMode(QtGui.QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    document.setDefaultTextOption(option)
    block = source.begin()
    copy = document.begin()
    while block.isValid() and copy.isValid():
        formats = block.layout().formats()
        if formats:
            copy.layout().setFormats(formats)
        block = block.next()
        copy = copy.next()

    painter = QtGui.QPainter(printer)
    if not painter.isActive():
        return
    try:
        page = printer.pageLayout().paintRectPixels(printer.resolution())
        font = document.defaultFont()
        font.setPointSize(9)
        painter.setFont(font)
        footer = painter.fontMetrics().height()
        height = page.height() - footer
        if height <= 0 or page.width() <= 0:
            return
        document.setPageSize(QtCore.QSizeF(page.width(), height))
        context = QtGui.QAbstractTextDocumentLayout.PaintContext()
        context.palette.setColor(QtGui.QPalette.ColorRole.Text, QtCore.Qt.GlobalColor.black)
        ranges = printer.pageRanges()
        pages = [i for i in range(document.pageCount()) if ranges.isEmpty() or ranges.contains(i + 1)]
        if printer.pageOrder() == printer.PageOrder.LastPageFirst:
            pages.reverse()
        for position, index in enumerate(pages):
            if position and not printer.newPage():
                break
            painter.save()
            painter.translate(0, -index * height)
            rect = QtCore.QRectF(0, index * height, page.width(), height)
            painter.setClipRect(rect)
            context.clip = rect
            document.documentLayout().draw(painter, context)
            painter.restore()
            painter.drawText(QtCore.QRect(0, height, page.width(), footer),
                             QtCore.Qt.AlignmentFlag.AlignRight, str(index + 1))
    finally:
        painter.end()
