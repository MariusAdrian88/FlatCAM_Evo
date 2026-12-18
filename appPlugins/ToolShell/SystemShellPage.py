# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# https://github.com/MariusAdrian88/FlatCAM_Evo            #
# MIT Licence                                              #
# ##########################################################

from PyQt6 import QtCore, QtWidgets

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


def _load_system_terminal_class():
    """Import the native system terminal only when its page is first shown (never at startup or headless)."""
    from appPlugins.ToolShell.SystemTerminal import SystemTerminal
    return SystemTerminal


class SystemShellPage(QtWidgets.QWidget):
    """The content of the System Shell dock. The terminal is created when the page is first shown."""

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.terminal = None
        self.front = False      # True while the dock shows this page (displayed tab or floating)

        self._layout = QtWidgets.QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self._label = QtWidgets.QLabel(_("System Shell"))
        self._label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self._layout.addWidget(self._label)

        # quit stops the terminal without asking
        QtWidgets.QApplication.instance().aboutToQuit.connect(self.shutdown)

    def bind(self, dock) -> None:
        """Follow the dock: its visibilityChanged is true only when this page is the displayed tab (or floating).

        A page of a not displayed tab reports isVisible() too, so showEvent cannot tell when to start the terminal.
        """
        dock.visibilityChanged.connect(self._on_dock_visibility)

    def _on_dock_visibility(self, visible) -> None:
        self.front = bool(visible)
        if visible:
            self._show_terminal()

    def _show_terminal(self) -> None:
        if self.terminal is None:
            if self.app.headless:
                return
            try:
                terminal = _load_system_terminal_class()(parent=None, app=self.app)
            except Exception as error:
                if isinstance(error, ImportError) and error.name:
                    text = _("System terminal is unavailable: the Python module '%s' is missing. "
                             "Install it with: pip install -r requirements.txt") % error.name
                else:
                    text = _("System terminal is unavailable: %s") % str(error)
                self._label.setText(text)
                self.app.log.error("SystemShellPage: system terminal unavailable: %s" % str(error))
                return
            terminal._flatcam_system_terminal = True
            self.terminal = terminal
            self._label.hide()
            self._layout.addWidget(terminal)
            # give the terminal the page size now: the shell process takes its columns at start, and the prompt it
            # prints at once does not reflow after a later resize
            terminal.setGeometry(self.contentsRect())
        try:
            if not self.terminal.is_running():
                self.terminal.start()     # first start, or restart after the shell process exited
            self.terminal.setFocus()
        except Exception as error:     # a failing shell process must not break the page
            self.app.log.error("SystemShellPage: system terminal start failed: %s" % str(error))

    def shutdown(self) -> None:
        """Stop the terminal if it was started (idempotent)."""
        if self.terminal is not None:
            try:
                self.terminal.shutdown()
            except Exception as error:     # quit/close must go on whatever the terminal process does
                self.app.log.error("SystemShellPage.shutdown() --> %s" % str(error))
