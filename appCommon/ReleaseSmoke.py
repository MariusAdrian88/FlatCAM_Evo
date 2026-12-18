"""Runtime checks run by the release check inside the frozen build."""


def terminal_smoke():
    """Load the lazy native-terminal and MCP modules and render into a pyte screen in RAM.

    Never spawns a shell and never instantiates the terminal widget: this runs unattended
    in the release check. It proves the frozen build bundles the SystemTerminal widget
    class, the pyte screen, and each platform pseudo-terminal backend: winpty's Backend
    and PTY (extension included) on Windows, or the stdlib pty/termios modules on Unix.
    """
    import sys

    # Import the widget class only; instantiating it or calling start() would spawn a shell.
    # The imports below are the check: a missing bundled module fails here on its own.
    from appPlugins.ToolShell.SystemTerminal import SystemTerminal  # noqa: F401
    from appPlugins.ToolShell.TerminalScreen import TerminalScreen

    sent = []
    screen = TerminalScreen(20, 5, sent.append)
    screen.feed("flatcam")
    if not screen.display[0].startswith("flatcam"):
        raise RuntimeError(f'Terminal screen did not render the smoke text: {screen.display!r}')

    # Module import must not spawn a shell; spawning is only in the backends' __init__.
    from appPlugins.ToolShell import TerminalProcess  # noqa: F401

    if sys.platform == 'win32':
        # PTY comes from the _winpty extension, so resolving it proves the bundled
        # native module loads. Spawning PowerShell is left to the interactive tab.
        from winpty import Backend, PTY  # noqa: F401
    else:
        # The Unix backend's path (pty in __init__, termios in resize()), without forking.
        import pty  # noqa: F401
        import termios  # noqa: F401

    import appMCP.Server  # noqa: F401  (Qt sockets + stdlib only; no MCP SDK dependency)

    print('FLATCAM_TERMINAL_SMOKE_OK', flush=True)


def virtual_controller_smoke():
    """Exercise production imports, factory and replies in RAM only; never discover hardware."""
    import time
    from appPlugins.Common.grbl.grbl_protocol import parse_grbl_status_report
    from appPlugins.ToolGcodeSender.SenderStatusUI import DroPanel
    from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port

    for backend in ('virtual_grbl', 'virtual_grblhal', 'virtual_ecut'):
        now = 0.0
        port = create_virtual_port(backend, clock=lambda: now)

        def write(command):
            if port.write(command) != len(command):
                raise RuntimeError(f'{backend}: incomplete write of {command!r}')

        def read_until(command, matches):
            nonlocal now
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                now += 1.0  # advance simulated motion independently of host speed
                line = port.readline().strip()
                if line.lower().startswith((b'error', b'alarm')):
                    raise RuntimeError(f'{backend}: {command!r}: {line!r}')
                if matches(line):
                    return line
            raise RuntimeError(f'{backend}: timed out waiting for {command!r}')

        try:
            if not port.is_open or b'virtual' not in port.readline().lower():
                raise RuntimeError(f'{backend}: missing virtual startup banner')
            for command in (b'$I\n', b'G21 G90\n', b'G1 X1 Y2 F600\n'):
                write(command)
                if command == b'$I\n':
                    read_until(command, lambda line: line.startswith(b'[VER:'))
                read_until(command, lambda line: line == b'ok')
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                write(b'?')
                line = read_until(b'?', lambda reply: reply.startswith(b'<'))
                report = parse_grbl_status_report(line.decode('ascii'))
                if report and report['state'] == 'Idle':
                    break
            else:
                raise RuntimeError(f'{backend}: job did not reach Idle')
            position = report.get('mpos', ())
            if position[:3] != (1.0, 2.0, 0.0):
                raise RuntimeError(f'{backend}: unexpected final machine position {position}')
            panel = DroPanel()
            panel.set_values(None, position, 'mm', state=report['state'])
            if tuple(panel.machine[axis].text() for axis in 'XYZ') != ('1.000', '2.000', '0.000'):
                raise RuntimeError(f'{backend}: incorrect Sender machine readout')
        finally:
            port.close()
        if port.is_open:
            raise RuntimeError(f'{backend}: port did not close')
    print('FLATCAM_VIRTUAL_CONTROLLER_SMOKE_OK', flush=True)
    print('FLATCAM_SENDER_DRO_PANEL_SMOKE_OK', flush=True)    # the DRO panel showed the virtual machine position


def pdf_runtime_smoke(application):
    """Run inside the application runtime, after pruning; no native dialog or hardware claim."""
    from io import BytesIO
    from PyQt6 import QtCore, QtPdf, QtPdfWidgets, QtPrintSupport, QtSvg, sip
    from reportlab.pdfgen.canvas import Canvas

    stream = BytesIO()
    canvas = Canvas(stream, pagesize=(144, 72))
    canvas.setFillColorRGB(1, 0, 0)
    canvas.rect(0, 0, 144, 72, fill=1, stroke=0)
    canvas.save()
    document = QtPdf.QPdfDocument(application)
    buffer = QtCore.QBuffer(document)
    buffer.setData(stream.getvalue())
    if not buffer.open(QtCore.QIODevice.OpenModeFlag.ReadOnly):
        raise RuntimeError('Frozen PDF buffer could not be opened')
    document.load(buffer)
    if document.status() != QtPdf.QPdfDocument.Status.Ready or document.pageCount() != 1:
        raise RuntimeError('Frozen PDF document could not be loaded')
    image = document.render(0, QtCore.QSize(144, 72))
    if image.isNull() or image.pixelColor(72, 36).name() != '#ff0000':
        raise RuntimeError('Frozen PDF page did not render the expected pixels')
    view = QtPdfWidgets.QPdfView(None)
    view.setDocument(document)
    printer = QtPrintSupport.QPrinter(QtPrintSupport.QPrinter.PrinterMode.HighResolution)
    dialog = QtPrintSupport.QPrintDialog(printer, None)
    renderer = QtSvg.QSvgRenderer(b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>')
    if not renderer.isValid():
        raise RuntimeError('Frozen QtSvg runtime is unavailable')
    sip.delete(dialog)
    sip.delete(view)
    document.close()
    sip.delete(document)
    print('FLATCAM_PDF_RUNTIME_SMOKE_OK', flush=True)
    from shapely import box
    from appPlugins.ToolFilm import FilmGen
    from appPlugins.ToolPDFViewer.PDFViewerUI import PDFViewerUI
    from appGUI.ImagePreview import ImagePreview

    svg = FilmGen.create_positive_svg(FilmGen.create_svg_geometry(box(0, 0, 20, 10), 0.01),
                                     (0, 0, 20, 10), 0, '#ff0000', 1, 'mm')
    pdf = FilmGen.render_film(svg, 'pdf', None, 'MM', (0, 0, 20, 10))
    preview = PDFViewerUI(pdf, 'smoke.pdf')
    if preview.document.pageCount() != 1:
        raise RuntimeError('Frozen Film PDF preview failed')
    image = preview.document.render(0, QtCore.QSize(100, 50))
    if image.isNull() or image.pixelColor(50, 25).name() != '#ff0000':
        raise RuntimeError('Frozen Film PDF preview pixels are incorrect')
    sip.delete(preview)
    png = FilmGen.render_film(svg, 'png', None, 'MM', (0, 0, 20, 10), 96)
    preview = ImagePreview(png, 'smoke.png', 96)
    if preview.pixel_size != QtCore.QSize(76, 38) or preview.data != png:
        raise RuntimeError('Frozen Film PNG preview failed')
    sip.delete(preview)
    print('FLATCAM_FILM_PREVIEW_SMOKE_OK', flush=True)
