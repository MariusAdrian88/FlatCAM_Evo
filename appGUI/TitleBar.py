from PyQt6 import QtCore, QtGui, QtWidgets

import builtins
import gettext
import sys
from weakref import WeakSet
import appTranslation as fcTranslate

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


class WindowsTitleBarFilter(QtCore.QAbstractNativeEventFilter):
    """Keep Windows' resize frame and caption actions behind the custom titlebar."""

    def __init__(self, title_bar):
        super().__init__()
        import ctypes
        from ctypes import wintypes

        class MONITORINFO(ctypes.Structure):
            _fields_ = [('cbSize', wintypes.DWORD), ('rcMonitor', wintypes.RECT),
                        ('rcWork', wintypes.RECT), ('dwFlags', wintypes.DWORD)]

        self.monitor_info_type = MONITORINFO
        self.title_bar = title_bar
        self.handle = 0
        self.maximize_pressed = False
        self.normal_geometry = None
        self.user32 = ctypes.windll.user32
        self.user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.user32.DefWindowProcW.restype = wintypes.LPARAM
        self.user32.GetDpiForWindow.argtypes = [wintypes.HWND]
        self.user32.IsZoomed.argtypes = [wintypes.HWND]
        self.user32.IsIconic.argtypes = [wintypes.HWND]
        self.user32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        self.user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                            ctypes.c_int, ctypes.c_int, wintypes.UINT]
        self.user32.MonitorFromRect.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]
        self.user32.MonitorFromRect.restype = wintypes.HANDLE
        self.user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        self.user32.GetMonitorInfoW.restype = wintypes.BOOL
        self.user32.EqualRect.argtypes = [ctypes.POINTER(wintypes.RECT), ctypes.POINTER(wintypes.RECT)]
        self.user32.EqualRect.restype = wintypes.BOOL

    def set_handle(self, handle):
        if self.handle == handle:
            return
        self.handle = handle
        if handle:
            if self.normal_geometry is None:
                self.normal_geometry = QtCore.QRect(self.title_bar.window().geometry())
            # Recalculate the caption once per HWND, including OpenGL surface recreation.
            self.user32.SetWindowPos(handle, None, 0, 0, 0, 0, 0x0037)  # FRAMECHANGED, no move/size/activate/z-order

    def remember_normal_geometry(self):
        window = self.title_bar.window()
        if window.isMaximized() or window.isMinimized() or window.isFullScreen():
            return
        if self.handle and (self.user32.IsZoomed(self.handle) or self.user32.IsIconic(self.handle)):
            return
        self.normal_geometry = QtCore.QRect(window.geometry())

    def nativeEventFilter(self, event_type, message):
        import ctypes
        from ctypes import wintypes

        msg = wintypes.MSG.from_address(int(message))
        if not self.handle or msg.hWnd != self.handle or msg.message not in (
                0x0083, 0x0084, 0x00a0, 0x00a1, 0x00a2, 0x00a3,
                0x0200, 0x0202, 0x0215, 0x001f, 0x02a2):
            return False, 0
        window = self.title_bar.window()
        if window.isFullScreen():
            return False, 0
        if msg.message == 0x0083 and msg.wParam:  # WM_NCCALCSIZE
            # Paint the whole restored frame; native side/bottom gutters flash white on the first GL resize.
            if self.user32.IsZoomed(msg.hWnd):
                rect = wintypes.RECT.from_address(msg.lParam)
                top = rect.top
                self.user32.DefWindowProcW(msg.hWnd, msg.message, msg.wParam, msg.lParam)
                dpi = self.user32.GetDpiForWindow(msg.hWnd)
                border = self.user32.GetSystemMetricsForDpi(33, dpi) + self.user32.GetSystemMetricsForDpi(92, dpi)
                # Keep the maximized resize border outside the work area.
                rect.top = top + border
                monitor = self.user32.MonitorFromRect(ctypes.byref(rect), 0)  # MONITOR_DEFAULTTONULL
                if monitor:
                    info = self.monitor_info_type()
                    info.cbSize = ctypes.sizeof(info)
                    if (self.user32.GetMonitorInfoW(monitor, ctypes.byref(info)) and
                            self.user32.EqualRect(ctypes.byref(rect), ctypes.byref(info.rcMonitor))):
                        # Qt treats an exact monitor-sized client as fullscreen, hiding the titlebar.
                        rect.bottom -= 1
            return True, 0
        button = self.title_bar.maximize_button
        if msg.message in (0x0215, 0x001f):  # WM_CAPTURECHANGED / WM_CANCELMODE
            self.maximize_pressed = False
            button.setDown(False)
            return False, 0
        if msg.message == 0x02a2:  # WM_NCMOUSELEAVE
            self.maximize_pressed = False
            button.setDown(False)
            button.setAttribute(QtCore.Qt.WidgetAttribute.WA_UnderMouse, False)
            button.update()
            return False, 0
        if msg.message == 0x0083:
            return False, 0
        point = wintypes.POINT(ctypes.c_short(msg.lParam & 0xffff).value,
                               ctypes.c_short((msg.lParam >> 16) & 0xffff).value)
        if msg.message not in (0x0200, 0x0202):
            self.user32.ScreenToClient(msg.hWnd, ctypes.byref(point))
        scale = window.devicePixelRatioF()
        position = QtCore.QPoint(round(point.x / scale), round(point.y / scale))
        over_button = button.isEnabled() and button.rect().contains(button.mapFrom(window, position))
        if msg.message == 0x0084:  # WM_NCHITTEST
            widget = window.childAt(position)
            if widget is button and over_button:
                return True, 9  # HTMAXBUTTON: native maximize/restore and Windows 11 Snap Layouts.
            if widget in (self.title_bar, self.title_bar.title_label):
                return True, 2  # HTCAPTION: native dragging, edge snap and double-click.
        elif msg.message in (0x00a0, 0x0200):  # Native/client mouse move; preserve the Qt hover style.
            if over_button != button.underMouse():
                button.setAttribute(QtCore.Qt.WidgetAttribute.WA_UnderMouse, over_button)
                button.update()
            if self.maximize_pressed:
                button.setDown(over_button)
                # Native hover must reach Windows so its Snap flyout stays open while held.
                return msg.message == 0x0200, 0
        elif msg.message in (0x00a1, 0x00a3) and msg.wParam == 9:  # Native press/double-click.
            self.maximize_pressed = True
            button.setDown(True)
            return True, 0
        elif msg.message in (0x00a2, 0x0202) and self.maximize_pressed:  # Native/client release.
            self.maximize_pressed = False
            button.setDown(False)
            if over_button:
                button.click()
            return True, 0
        return False, 0


class WindowResizeHandle(QtWidgets.QWidget):
    """Let Qt's window manager resize first; support platforms without that API."""

    def __init__(self, window, edges, cursor):
        super().__init__(window)
        self.edges = edges
        self.start_position = None
        self.start_geometry = None
        self.setCursor(cursor)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)

    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            window = self.window()
            if window.isMaximized() or window.isFullScreen():
                return
            if not window.windowHandle().startSystemResize(self.edges):
                self.start_position = event.globalPosition().toPoint()
                self.start_geometry = window.geometry()
            event.accept()

    def mouseMoveEvent(self, event):
        if self.start_position is None:
            return
        window = self.window()
        delta = event.globalPosition().toPoint() - self.start_position
        left = bool(self.edges & QtCore.Qt.Edge.LeftEdge)
        right = bool(self.edges & QtCore.Qt.Edge.RightEdge)
        top = bool(self.edges & QtCore.Qt.Edge.TopEdge)
        bottom = bool(self.edges & QtCore.Qt.Edge.BottomEdge)
        minimum = window.minimumSize().expandedTo(window.minimumSizeHint())
        maximum = window.maximumSize()
        width = self.start_geometry.width() + (-delta.x() if left else delta.x() if right else 0)
        height = self.start_geometry.height() + (-delta.y() if top else delta.y() if bottom else 0)
        width = min(max(width, minimum.width()), maximum.width())
        height = min(max(height, minimum.height()), maximum.height())
        x = self.start_geometry.right() - width + 1 if left else self.start_geometry.x()
        y = self.start_geometry.bottom() - height + 1 if top else self.start_geometry.y()
        window.setGeometry(x, y, width, height)
        event.accept()

    def mouseReleaseEvent(self, event):
        self.start_position = None
        self.start_geometry = None
        event.accept()


class WindowControlButton(QtWidgets.QToolButton):
    """Monochrome caption glyphs follow the current window's text palette."""

    def __init__(self, control, parent):
        super().__init__(parent)
        self.control = control

    def paintEvent(self, event):
        super().paintEvent(event)
        color = self.palette().color(QtGui.QPalette.ColorRole.ButtonText)
        if self.control == 'close' and self.underMouse() and self.isEnabled():
            color = QtGui.QColor('white')
        painter = QtGui.QPainter(self)
        painter.setPen(QtGui.QPen(color, 1.0))
        painter.translate(self.width() / 2, self.height() / 2)
        scale = self.iconSize().width() / 16.0
        painter.scale(scale, scale)
        x = -4.5
        y = -4.5
        if self.control == 'minimize':
            painter.drawLine(QtCore.QPointF(x, y + 5), QtCore.QPointF(x + 9, y + 5))
        elif self.control == 'close':
            painter.drawLine(QtCore.QPointF(x, y), QtCore.QPointF(x + 9, y + 9))
            painter.drawLine(QtCore.QPointF(x + 9, y), QtCore.QPointF(x, y + 9))
        elif self.window().isMaximized():
            painter.drawPolyline(QtGui.QPolygonF([
                QtCore.QPointF(x + 3, y + 2), QtCore.QPointF(x + 3, y),
                QtCore.QPointF(x + 9, y), QtCore.QPointF(x + 9, y + 6),
                QtCore.QPointF(x + 7, y + 6)]))
            painter.drawRect(QtCore.QRectF(x, y + 3, 6, 6))
        else:
            painter.drawRect(QtCore.QRectF(x, y, 9, 9))


class TitleIconButton(QtWidgets.QToolButton):
    icon_ink = None

    def drawing_color(self):
        if self.isEnabled() and self.icon_ink is not None:
            return self.icon_ink
        return self.palette().color(QtGui.QPalette.ColorRole.ButtonText)


class MenuButton(TitleIconButton):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.setPen(QtGui.QPen(self.drawing_color(), 0.8))
        width = self.iconSize().width()
        x = (self.width() - width) / 2
        y = (self.height() - width * 0.75) / 2
        for index in range(4):
            offset = y + index * width / 4
            painter.drawLine(QtCore.QPointF(x, offset), QtCore.QPointF(x + width, offset))


class FileMenuButton(TitleIconButton):
    """The File menu as a button with a document icon."""

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.setPen(QtGui.QPen(self.drawing_color(), 0.8))
        # a page of 9 x 10 pixels at the 12 px icon size, on the middle of the pixels: a blurred outline looks smaller.
        # Its bottom edge is on the last line of MenuButton.
        size = self.iconSize().width()
        scale = size / 12.0
        left = int((self.width() - 9 * scale) / 2) + 0.5
        bottom = int((self.height() + size * 0.75) / 2) + 0.5
        painter.translate(left, bottom)
        painter.scale(scale, scale)
        painter.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(x, y) for x, y in (
            (0, -10), (6, -10), (9, -7), (9, 0), (0, 0))]))
        painter.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(x, y) for x, y in ((6, -10), (6, -7), (9, -7))]))
        for y in (-5, -3):
            painter.drawLine(QtCore.QPointF(2, y), QtCore.QPointF(7, y))


class CornerMenuButton(MenuButton):
    """The main menu button of the notebook corner: QTabWidget places the tab bar after the size hint."""

    def sizeHint(self):
        return QtCore.QSize(30, 24)


class NotebookButton(TitleIconButton):
    def paintEvent(self, event):
        option = QtWidgets.QStyleOptionToolButton()
        self.initStyleOption(option)
        option.icon = QtGui.QIcon()
        option.text = ''
        painter = QtWidgets.QStylePainter(self)
        painter.drawComplexControl(QtWidgets.QStyle.ComplexControl.CC_ToolButton, option)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        color = self.drawing_color()
        painter.setPen(QtGui.QPen(color, 0.8))
        scale = self.iconSize().width() / 16.0
        painter.translate(self.width() / 2, self.height() / 2)
        painter.scale(scale, scale)
        x, y = -8, -7
        painter.drawRect(QtCore.QRectF(x, y, 16, 14))
        # the bar shows the side of the notebook: on the right in a right-to-left application
        bar_x = x + 10.6 if self.isRightToLeft() else x + 0.4
        painter.fillRect(QtCore.QRectF(bar_x, y + 0.4, 5, 13.2), color)


def icon_color(app):
    """The color of the toolbar icon files (the Preferences recolor them), read from the Undo icon."""
    get_icon = getattr(app, 'get_icon', None)
    icon = get_icon('undo', 64) if callable(get_icon) else None
    if not isinstance(icon, QtGui.QIcon):
        icon = QtGui.QIcon()
    pixmap = icon.pixmap(64, 64)
    if pixmap.isNull():
        image = QtGui.QImage(1, 1, QtGui.QImage.Format.Format_ARGB32)
        image.fill(QtCore.Qt.GlobalColor.transparent)
    else:
        image = pixmap.toImage().convertToFormat(QtGui.QImage.Format.Format_ARGB32)
    color = QtGui.QColor('black')
    best = 0
    for y in range(image.height()):
        for x in range(image.width()):
            pixel = image.pixelColor(x, y)
            if pixel.alpha() > best:
                best = pixel.alpha()
                color = QtGui.QColor(pixel.red(), pixel.green(), pixel.blue())
    return color


def drawn_rows(font, text):
    """The first row, relative to the baseline, and the number of rows that the drawn text covers (alpha over
    half)."""
    metrics = QtGui.QFontMetrics(font)
    height = 2 * metrics.height()
    image = QtGui.QImage(metrics.horizontalAdvance(text) + 8, height, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QtCore.Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(image)
    painter.setFont(font)
    painter.setPen(QtGui.QColor('black'))
    baseline = metrics.height() + metrics.ascent() // 2
    painter.drawText(4, baseline, text)
    painter.end()
    rows = [y for y in range(height) if any(image.pixelColor(x, y).alpha() > 128 for x in range(image.width()))]
    if not rows:
        return -metrics.ascent(), 0
    return rows[0] - baseline, rows[-1] - rows[0] + 1


def name_icon(name, color):
    """The workspace size name as a thin text icon: a 14 px cap height (the height of the Undo, Redo and menu
    icons), drawn as hinted text at 1x and 2x so each stroke is one line as thin as the other icons (1 px, 2 px at
    2x). A long name only gets wider. Returns the icon and its display size."""
    # an underscore (HALF_LETTER) would hang below the cap line: a space keeps every name the full height
    text = name.replace('_', ' ')
    icon = QtGui.QIcon()
    size = None
    for dpr in (1, 2):
        font = QtGui.QFont()
        font.setWeight(QtGui.QFont.Weight.Light)
        font.setHintingPreference(QtGui.QFont.HintingPreference.PreferFullHinting)
        # the metrics can report one row more than the hinted glyph covers: measure the drawn H
        cap_top = None
        for px in range(10 * dpr, 40 * dpr):
            font.setPixelSize(px)
            if QtGui.QFontMetrics(font).tightBoundingRect('H').height() < 14 * dpr - 1:
                continue
            cap_top, cap_height = drawn_rows(font, 'H')
            if cap_height >= 14 * dpr:
                break
        rect = QtGui.QFontMetrics(font).tightBoundingRect(text)
        if size is None:
            size = QtCore.QSize(rect.width() + 2, 16)
        image = QtGui.QImage(size * dpr, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QtCore.Qt.GlobalColor.transparent)
        painter = QtGui.QPainter(image)
        painter.setFont(font)
        painter.setPen(color)
        # the cap height fills rows 1..14 of the 16 px icon like the Undo icon (2..29 at 2x), round overshoots
        # stay inside the 16
        painter.drawText((image.width() - rect.width()) // 2 - rect.left(), dpr - cap_top, text)
        painter.end()
        image.setDevicePixelRatio(dpr)
        icon.addPixmap(QtGui.QPixmap.fromImage(image))
    return icon, size



class TitleBar(QtWidgets.QWidget):
    """Project title, existing application menus and portable window controls."""

    def __init__(self, window, menu, notebook_action, history_actions=(), hamburger=True,
                 file_menu=None, file_button=True):
        super().__init__(window)
        self.menu = menu
        self.workspace_name = ''
        # when False, the menu bar is always shown and the hamburger button is not used
        self.hamburger = True
        # when True, the File menu has its own button while the menu bar is collapsed
        self.show_file_button = bool(file_button) and file_menu is not None
        self.project_title = None
        self.connected_menus = WeakSet()
        self.move_position = None
        self.move_geometry = None
        self.setObjectName('title_bar')
        self.native_filter = None
        native_frame = sys.platform == 'win32' and QtWidgets.QApplication.platformName() == 'windows'
        if not native_frame:
            window.setWindowFlags(window.windowFlags() | QtCore.Qt.WindowType.FramelessWindowHint)

        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(6, 0, 0, 0)
        layout.setSpacing(1)
        self.setMinimumHeight(30)
        self.setStyleSheet("""
            QWidget#title_bar QToolButton {
                padding: 0px; margin: 0px; border: 0px; min-height: 0px; min-width: 0px;
            }
            QWidget#title_bar > QToolButton { min-width: 22px; max-width: 22px; }
            QWidget#title_bar WindowControlButton { min-width: 46px; max-width: 46px; }
            QWidget#title_bar QToolButton:hover { background-color: rgba(127, 127, 127, 0.2); }
            QWidget#title_bar QToolButton#title_close:hover {
                background-color: #c42b1c; border-top-right-radius: 8px;
            }
            QMenuBar#title_menu { padding: 0px; margin: 0px; border: 0px; background: transparent; }
            QMenuBar#title_menu::item { padding: 0px 6px; }
            QToolBar#title_toolbar { padding: 0px; margin: 0px; border: 0px; spacing: 2px; }
            QToolBar#title_toolbar QToolButton { padding: 4px 3px; }
        """)

        self.save_button = QtWidgets.QToolButton(self)
        self.save_button.setDefaultAction(window.menufilesaveproject)
        self.save_button.setToolTip(_('Save Project') + ' (Ctrl+S)')
        self.save_button.setAccessibleName(_('Save Project'))
        self.system_menu = QtWidgets.QMenu(self)
        self.restore_action = self.system_menu.addAction(_('Restore'), window.showNormal)
        self.minimize_action = self.system_menu.addAction(_('Minimize'), window.showMinimized)
        self.maximize_action = self.system_menu.addAction(_('Maximize'), window.showMaximized)
        self.system_menu.addSeparator()
        self.close_action = self.system_menu.addAction(_('Close'), window.close)
        layout.addWidget(self.save_button)
        self.window_menu_shortcut = QtGui.QShortcut(QtGui.QKeySequence('Alt+Space'), window)
        self.window_menu_shortcut.activated.connect(
            lambda: self.system_menu.popup(self.mapToGlobal(QtCore.QPoint(0, self.height()))))

        menu.removeAction(notebook_action)
        self.notebook_button = NotebookButton(self)
        self.notebook_button.setDefaultAction(notebook_action)
        layout.addWidget(self.notebook_button)

        # Undo / Redo of the app history, just before the main menu button
        self.history_buttons = []
        for action in history_actions:
            button = QtWidgets.QToolButton(self)
            button.setDefaultAction(action)
            button.setAccessibleName(action.text())
            layout.addWidget(button)
            self.history_buttons.append(button)

        # the same File menu as in the menu bar, reachable without the main menu button
        self.file_button = FileMenuButton(self)
        self.file_button.setToolTip(_('File'))
        self.file_button.setAccessibleName(_('File'))
        self.file_button.setMenu(file_menu)
        self.file_button.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        self.file_button.setStyleSheet('QToolButton::menu-indicator { image: none; width: 0px; }')
        layout.addWidget(self.file_button)

        self.menu_button = MenuButton(self)
        self.menu_button.setToolTip(_('Main menu'))
        self.menu_button.setAccessibleName(_('Main menu'))
        self.menu_button.clicked.connect(self.expand_menu)
        layout.addWidget(self.menu_button)

        # in full screen the title bar is hidden: a copy of the main menu button sits before the notebook tabs
        self.fullscreen_menu = QtWidgets.QMenu(self)
        self.fullscreen_menu.aboutToShow.connect(self.fill_fullscreen_menu)
        self.fullscreen_menu_button = CornerMenuButton(window.notebook)
        self.fullscreen_menu_button.setToolTip(_('Main menu'))
        self.fullscreen_menu_button.setAccessibleName(_('Main menu'))
        self.fullscreen_menu_button.setAutoRaise(True)
        self.fullscreen_menu_button.setMenu(self.fullscreen_menu)
        self.fullscreen_menu_button.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        self.fullscreen_menu_button.setStyleSheet('QToolButton::menu-indicator { image: none; width: 0px; }')
        self.fullscreen_menu_button.setFixedSize(30, 24)
        self.fullscreen_menu_button.setIconSize(QtCore.QSize(16, 16))
        window.notebook.setCornerWidget(self.fullscreen_menu_button, QtCore.Qt.Corner.TopLeftCorner)
        self.fullscreen_menu_button.hide()

        menu.setNativeMenuBar(False)
        menu.setObjectName('title_menu')
        menu.setSizePolicy(QtWidgets.QSizePolicy.Policy.Preferred, QtWidgets.QSizePolicy.Policy.Fixed)
        layout.addWidget(menu, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        menu.hide()
        menu.triggered.connect(self.collapse_menu)

        self.title_label = QtWidgets.QLabel(self)
        self.title_label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.title_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.title_label.setMinimumWidth(0)
        self.title_label.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        self.title_label.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout.addStretch(1)

        self.toolbar = QtWidgets.QToolBar(self)
        self.toolbar.setObjectName('title_toolbar')
        self.toolbar.setMovable(False)
        self.toolbar.setFloatable(False)
        self.toolbar.setIconSize(QtCore.QSize(12, 12))
        self.toolbar.setSizePolicy(QtWidgets.QSizePolicy.Policy.Maximum, QtWidgets.QSizePolicy.Policy.Ignored)
        layout.addWidget(self.toolbar)

        # Axis, HUD, Workspace and Preferences: the same actions as the Status Toolbar buttons
        app = window.app
        self.expanded_state = None
        self.collapsed_toolbars = []
        self.view_buttons = {}
        for key, tip, action in (
                ('axis', _("Toggle the display of axis on canvas"), lambda: app.plotcanvas.on_toggle_axis()),
                ('hud', _("HUD (Heads up display)"), lambda: app.plotcanvas.on_toggle_hud()),
                ('workspace', _("Draw a delimiting rectangle on canvas.\n"
                                "The purpose is to illustrate the limits for our work."),
                 lambda: app.on_workspace_toggle()),
                ('preferences', _("Preferences"), lambda: app.on_toggle_preferences()),
                ('toolbars', _("Hide main toolbars"), self.toggle_toolbars)):
            button = QtWidgets.QToolButton(self)
            button.setAutoRaise(True)
            button.setToolTip(tip)
            button.setAccessibleName(tip)
            button.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
            button.clicked.connect(action)
            layout.addWidget(button)
            self.view_buttons[key] = button
        self.reload_view_icons()

        self.minimize_button = WindowControlButton('minimize', self)
        self.minimize_button.setToolTip(_('Minimize'))
        self.minimize_button.setAccessibleName(_('Minimize'))
        self.minimize_button.clicked.connect(window.showMinimized)
        self.maximize_button = WindowControlButton('maximize', self)
        self.maximize_button.clicked.connect(self.toggle_maximized)
        self.close_button = WindowControlButton('close', self)
        self.close_button.setObjectName('title_close')
        self.close_button.setToolTip(_('Close'))
        self.close_button.setAccessibleName(_('Close'))
        self.close_button.clicked.connect(window.close)
        for button in (self.save_button, self.notebook_button, *self.history_buttons, self.file_button, self.menu_button,
                       *self.view_buttons.values(), self.minimize_button, self.maximize_button, self.close_button):
            button.setMinimumSize(30, 26)
            button.setSizePolicy(QtWidgets.QSizePolicy.Policy.Preferred, QtWidgets.QSizePolicy.Policy.Ignored)
            size = 16 if isinstance(button, WindowControlButton) else 12
            button.setIconSize(QtCore.QSize(size, size))
        self.view_buttons['preferences'].setIconSize(QtCore.QSize(14, 14))
        window_controls = QtWidgets.QHBoxLayout()
        window_controls.setContentsMargins(22 - layout.spacing(), 0, 0, 0)
        window_controls.setSpacing(0)
        for button in (self.minimize_button, self.maximize_button, self.close_button):
            button.setFixedWidth(46)
            window_controls.addWidget(button)
        layout.addLayout(window_controls)

        edge = QtCore.Qt.Edge
        cursor = QtCore.Qt.CursorShape
        self.resize_handles = {}
        for edges, shape in (
                (edge.LeftEdge, cursor.SizeHorCursor), (edge.RightEdge, cursor.SizeHorCursor),
                (edge.TopEdge, cursor.SizeVerCursor), (edge.BottomEdge, cursor.SizeVerCursor),
                (edge.TopEdge | edge.LeftEdge, cursor.SizeFDiagCursor),
                (edge.BottomEdge | edge.RightEdge, cursor.SizeFDiagCursor),
                (edge.TopEdge | edge.RightEdge, cursor.SizeBDiagCursor),
                (edge.BottomEdge | edge.LeftEdge, cursor.SizeBDiagCursor)):
            self.resize_handles[edges] = WindowResizeHandle(window, edges, shape)

        window.windowTitleChanged.connect(self.update_title)
        self.resize_timer = QtCore.QTimer(self)
        self.resize_timer.setSingleShot(True)
        self.resize_timer.timeout.connect(self.update_resize_handles)
        self.resize_timer.timeout.connect(self.update_title)
        self.update_menu_font()
        QtWidgets.QApplication.instance().installEventFilter(self)
        if native_frame:
            self.native_filter = WindowsTitleBarFilter(self)
            qapp = QtWidgets.QApplication.instance()
            qapp.installNativeEventFilter(self.native_filter)
            native_filter = self.native_filter
            self.destroyed.connect(lambda: qapp.removeNativeEventFilter(native_filter))
        self.set_hamburger(hamburger)
        self.update_title()
        self.update_window_state()

    def toggle_toolbars(self):
        window = self.window()
        if self.expanded_state is None:
            self.expanded_state = window.saveState(0)
            self.collapsed_toolbars = [
                bar for bar in window.findChildren(QtWidgets.QToolBar)
                if window.toolBarArea(bar) != QtCore.Qt.ToolBarArea.NoToolBarArea and bar.isVisible()
            ]
            for bar in self.collapsed_toolbars:
                bar.hide()
        else:
            self.expanded_state = None
            for bar in self.collapsed_toolbars:
                bar.show()
            self.collapsed_toolbars.clear()
        self.update_toolbar_button()

    def update_toolbar_button(self):
        collapsed = self.expanded_state is not None
        button = self.view_buttons['toolbars']
        tip = _("Restore main toolbars") if collapsed else _("Hide main toolbars")
        button.setToolTip(tip)
        button.setAccessibleName(tip)
        name = 'titlebar_expand' if collapsed else 'titlebar_collapse'
        icon = self.window().app.get_icon(name, 12)
        if isinstance(icon, QtGui.QIcon):
            button.setIcon(icon)

    def reload_view_icons(self):
        """Tint the original title bar glyphs without changing their outlines."""
        app = self.window().app
        ink = icon_color(app)
        self.update_toolbar_button()
        for key, size in (('axis', 64), ('hud', 64), ('preferences', 18)):
            icon = app.get_icon('titlebar_' + key, size)
            if not isinstance(icon, QtGui.QIcon):
                continue
            pixmap = icon.pixmap(size, size)
            if not pixmap.isNull():
                painter = QtGui.QPainter(pixmap)
                painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_SourceIn)
                painter.fillRect(pixmap.rect(), ink)
                painter.end()
            self.view_buttons[key].setIcon(QtGui.QIcon(pixmap))
        for button in (self.notebook_button, self.file_button, self.menu_button, self.fullscreen_menu_button):
            button.icon_ink = ink
            button.update()
        self.set_workspace_name(self.workspace_name)

    def set_workspace_name(self, name):
        """The workspace button shows the size name, wider than the other buttons for a long name."""
        self.workspace_name = name
        button = self.view_buttons['workspace']
        if not name:
            button.setIcon(QtGui.QIcon())
            return
        icon, size = name_icon(name, icon_color(self.window().app))
        button.setIcon(icon)
        button.setIconSize(size * 0.75)
        button.setFixedWidth(max(22, size.width() + 8))

    def set_hamburger(self, on):
        self.hamburger = bool(on)
        if self.hamburger:
            self.collapse_menu()
        else:
            self.expand_menu()
        self.update_file_button()

    def set_file_button(self, on):
        self.show_file_button = bool(on) and self.file_button.menu() is not None
        self.update_file_button()

    def update_file_button(self):
        """The File button shows only while the menu bar, which has its own File entry, is collapsed."""
        self.file_button.setVisible(self.show_file_button and self.menu.isHidden())

    def update_title(self):
        # Symmetric bounds keep the text centered on the window, not the remaining space.
        left_widget = self.menu_button if self.menu.isHidden() else self.menu
        right_widget = self.minimize_button if self.toolbar.isHidden() else self.toolbar
        spacing = self.layout().spacing()
        margin = max(left_widget.geometry().right() + 1 + spacing,
                     self.width() - right_widget.x() + spacing)
        width = max(0, self.width() - 2 * margin)
        margins = self.layout().contentsMargins()
        self.title_label.setGeometry((self.width() - width) // 2, margins.top(), width,
                                     max(0, self.height() - margins.top() - margins.bottom()))
        title = self.project_title or self.window().windowTitle() or _('Untitled')
        title = '%s %s' % (_('Project:'), title)
        self.title_label.setToolTip(title)
        self.title_label.setText(self.title_label.fontMetrics().elidedText(
            title, QtCore.Qt.TextElideMode.ElideMiddle, self.title_label.contentsRect().width()))

    def update_menu_font(self):
        general_font = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.GeneralFont)
        title_font = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.TitleFont)
        for widget, selector, font in (
                (self.menu, 'QMenuBar, QMenu', general_font),
                (self.system_menu, 'QMenu', general_font),
                (self.fullscreen_menu, 'QMenu', general_font),
                (self.menu_button, 'QToolButton', general_font),
                (self.title_label, 'QLabel', title_font)):
            size = font.pointSizeF()
            unit = 'pt'
            if size <= 0:
                size = font.pixelSize()
                unit = 'px'
            widget.setFont(font)
            widget.setStyleSheet(
                '%s { font-family: "%s"; font-size: %.2f%s; font-weight: %d; icon-size: %dpx; }' %
                (selector, font.family(), size, unit, font.weight(), 12 if widget is self.menu_button else 16))
        self.setMinimumHeight(max(30, self.title_label.sizeHint().height()))
        self.update_title()

    def update_native_corners(self):
        window_id = self.window().effectiveWinId()
        # A frame change on a hidden window (QSplashScreen.finish() creates it before show) makes Qt grow the
        # geometry by the native frame margins on each start. The Show event applies it.
        if self.native_filter is not None and self.window().isVisible():
            self.native_filter.set_handle(int(window_id) if window_id else 0)
        if sys.platform != 'win32' or not window_id:
            return
        import ctypes
        from ctypes import wintypes

        class WindowCompositionAttributeData(ctypes.Structure):
            _fields_ = [('attribute', ctypes.c_int), ('data', ctypes.c_void_p), ('size', ctypes.c_size_t)]

        # Older Windows versions ignore the Windows 11 rounded-corner preference.
        flat = self.window().isMaximized() or self.window().isFullScreen()
        handle = wintypes.HWND(int(window_id))
        # No DwmExtendFrameIntoClientArea: an extended DWM frame stops the Snap Layouts flyout of a normal window.
        color = self.palette().color(QtGui.QPalette.ColorRole.Window)
        # ACCENT_ENABLE_GRADIENT with opaque ABGR replaces the translucent glass behind unpainted pixels.
        accent = (ctypes.c_uint32 * 4)(1, 0, 0xff000000 | color.red() | color.green() << 8 | color.blue() << 16, 0)
        attribute = WindowCompositionAttributeData(19, ctypes.addressof(accent), ctypes.sizeof(accent))
        ctypes.windll.user32.SetWindowCompositionAttribute(handle, ctypes.byref(attribute))  # WCA_ACCENT_POLICY
        dark = ctypes.c_int(color.lightness() < 128)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            handle, 20, ctypes.byref(dark), ctypes.sizeof(dark))  # DWMWA_USE_IMMERSIVE_DARK_MODE
        transitions = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            handle, 3, ctypes.byref(transitions), ctypes.sizeof(transitions))  # DWMWA_TRANSITIONS_FORCEDISABLED
        preference = ctypes.c_int(1 if flat else 2)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            handle, 33,
            ctypes.byref(preference), ctypes.sizeof(preference))
        # DWMWA_BORDER_COLOR: COLOR_NONE when maximized, COLOR_DEFAULT when restored.
        border = ctypes.c_uint32(0xfffffffe if flat else 0xffffffff)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            handle, 34, ctypes.byref(border), ctypes.sizeof(border))

    def expand_menu(self):
        for menu in self.menus():
            if menu not in self.connected_menus:
                menu.triggered.connect(self.collapse_menu)
                self.connected_menus.add(menu)
        self.menu_button.hide()
        self.menu.show()
        self.update_file_button()

    def fill_fullscreen_menu(self):
        """The full screen menu holds the current actions of the main menu: editors change them."""
        self.fullscreen_menu.clear()
        self.fullscreen_menu.addActions([action for action in self.menu.actions() if action.isVisible()])

    def menus(self):
        pending = self.menu.findChildren(QtWidgets.QMenu)
        pending.extend(action.menu() for action in self.menu.actions() if action.menu() is not None)
        seen = set()
        while pending:
            menu = pending.pop()
            if menu in seen:
                continue
            seen.add(menu)
            yield menu
            pending.extend(action.menu() for action in menu.actions() if action.menu() is not None)

    def collapse_menu(self):
        if not self.hamburger or self.menu.isHidden():
            return
        for menu in self.menus():
            menu.close()
        self.menu.setActiveAction(None)
        self.menu.hide()
        self.menu_button.show()
        self.update_file_button()

    def toggle_maximized(self):
        if self.window().isMaximized():
            self.window().showNormal()
        else:
            self.window().showMaximized()

    def update_window_state(self):
        window = self.window()
        maximized = window.isMaximized()
        fullscreen = window.isFullScreen()
        self.setVisible(not fullscreen)
        self.fullscreen_menu_button.setVisible(fullscreen)
        if not fullscreen:
            self.fullscreen_menu.close()
        self.restore_action.setEnabled(maximized or fullscreen or window.isMinimized())
        self.minimize_action.setEnabled(not window.isMinimized())
        self.maximize_action.setEnabled(not maximized and not fullscreen)
        self.maximize_button.setToolTip(_('Restore') if maximized else _('Maximize'))
        self.maximize_button.setAccessibleName(self.maximize_button.toolTip())
        self.maximize_button.update()
        self.update_native_corners()
        if fullscreen:
            self.collapse_menu()
        self.update_resize_handles()

    def update_resize_handles(self):
        window = self.window()
        width, height = window.size().width(), window.size().height()
        border = 5
        corner = 10
        edge = QtCore.Qt.Edge
        for edges, handle in self.resize_handles.items():
            horizontal = bool(edges & (edge.LeftEdge | edge.RightEdge))
            vertical = bool(edges & (edge.TopEdge | edge.BottomEdge))
            if horizontal and vertical:
                x = 0 if edges & edge.LeftEdge else width - corner
                y = 0 if edges & edge.TopEdge else height - corner
                handle.setGeometry(x, y, corner, corner)
            elif horizontal:
                x = 0 if edges & edge.LeftEdge else width - border
                handle.setGeometry(x, corner, border, max(0, height - 2 * corner))
            else:
                y = 0 if edges & edge.TopEdge else height - border
                handle.setGeometry(corner, y, max(0, width - 2 * corner), border)
            handle.setVisible(window.isVisible() and not window.isMaximized() and not window.isFullScreen())
            handle.raise_()

    def eventFilter(self, obj, event):
        event_type = event.type()
        if obj is self.window():
            if self.native_filter is not None and event_type in (QtCore.QEvent.Type.Move, QtCore.QEvent.Type.Resize):
                self.native_filter.remember_normal_geometry()
            if event_type in (QtCore.QEvent.Type.WindowStateChange, QtCore.QEvent.Type.Show,
                              QtCore.QEvent.Type.StyleChange):
                self.update_window_state()
                self.resize_timer.start(0)
            elif event_type == QtCore.QEvent.Type.Resize:
                self.update_resize_handles()
                self.resize_timer.start(0)
            elif event_type in (QtCore.QEvent.Type.LayoutRequest, QtCore.QEvent.Type.ChildAdded):
                # QMainWindow may stack newly added docks/status widgets above the handles.
                self.resize_timer.start(0)
            elif event_type == QtCore.QEvent.Type.WinIdChange:
                self.update_native_corners()
            elif event_type == QtCore.QEvent.Type.WindowDeactivate and not self.menu.isHidden():
                self.collapse_menu()
        if obj is self.title_label and event_type == QtCore.QEvent.Type.Resize:
            self.update_title()
        if obj in (self.menu, self.menu_button, self.toolbar, self.minimize_button) and event_type in (
                QtCore.QEvent.Type.Move, QtCore.QEvent.Type.Resize):
            self.update_title()
        if obj is self and event_type == QtCore.QEvent.Type.FontChange:
            self.update_menu_font()
        if obj is self and event_type in (QtCore.QEvent.Type.Resize, QtCore.QEvent.Type.LayoutRequest):
            self.resize_timer.start(0)
        if self.hamburger and not self.menu.isHidden():
            if event_type == QtCore.QEvent.Type.KeyPress and event.key() == QtCore.Qt.Key.Key_Escape:
                self.collapse_menu()
                return True
            if event_type == QtCore.QEvent.Type.MouseButtonPress:
                position = event.globalPosition().toPoint()
                widgets = [self.menu] + list(self.menus())
                if not any(widget.isVisible() and widget.rect().contains(widget.mapFromGlobal(position))
                           for widget in widgets):
                    self.collapse_menu()
        return super().eventFilter(obj, event)

    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            window = self.window()
            self.move_position = event.globalPosition().toPoint()
            self.move_geometry = QtCore.QRect(window.pos(), window.size())
            if not window.isMaximized() and window.windowHandle().startSystemMove():
                self.move_position = None
                self.move_geometry = None
            event.accept()
        elif event.button() == QtCore.Qt.MouseButton.RightButton:
            self.system_menu.popup(event.globalPosition().toPoint())

    def mouseMoveEvent(self, event):
        if self.move_position is None:
            return
        window = self.window()
        position = event.globalPosition().toPoint()
        if window.isMaximized():
            if (position - self.move_position).manhattanLength() < QtWidgets.QApplication.startDragDistance():
                return
            restore_size = window.normalGeometry().size()
            ratio = (self.move_position.x() - self.move_geometry.x()) / max(1, self.move_geometry.width())
            offset_y = min(self.height() - 1, max(0, self.move_position.y() - self.move_geometry.y()))
            window.showNormal()
            # Wayland: the compositor restores the size and places the window; a resize while it still holds the
            # maximized state is a protocol error that closes the connection
            if QtWidgets.QApplication.platformName() != 'wayland':
                window.resize(restore_size)
                window.move(position.x() - round(restore_size.width() * ratio), position.y() - offset_y)
            self.move_position = position
            self.move_geometry = QtCore.QRect(window.pos(), window.size())
            if window.windowHandle().startSystemMove():
                self.move_position = None
                self.move_geometry = None
                event.accept()
                return
        window.move(self.move_geometry.topLeft() + position - self.move_position)
        event.accept()

    def mouseReleaseEvent(self, event):
        self.move_position = None
        self.move_geometry = None
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.toggle_maximized()
            event.accept()
