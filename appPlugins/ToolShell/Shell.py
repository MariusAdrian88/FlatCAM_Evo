# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# https://github.com/MariusAdrian88/FlatCAM_Evo            #
# Author: Juan Pablo Caram (c)                             #
# Date: 2/5/2014                                           #
# MIT Licence                                              #
# ##########################################################

from PyQt6 import QtCore, QtGui, QtWidgets, sip
from appPlugins.ToolShell.ShellUI import TermWidget
from camlib import app_option
from defaults import AppDefaults
from appCommon.Headless import install_tcl_puts
from appCommon.TclExecution import catch_tcl, completion_code

import traceback

import tkinter as tk
import tclCommands

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


def _load_system_terminal_class():
    """Import the native system terminal only when its tab is first selected (never at startup or headless)."""
    from appPlugins.ToolShell.SystemTerminal import SystemTerminal
    return SystemTerminal


def widget_in_system_terminal(widget):
    """True if widget is the System Shell terminal or one of its child widgets."""
    while widget is not None:
        if getattr(widget, '_flatcam_system_terminal', False):
            return True
        try:
            widget = widget.parentWidget()
        except (AttributeError, RuntimeError):
            return False
    return False


class FCShell(TermWidget):

    tcl_error_signal = QtCore.pyqtSignal(object, object)

    def __init__(self, app, version, *args):
        """
        Initialize the TCL Shell. A dock widget that holds the GUI interface to the FlatCAM command line.

        :param app:    When instantiated the sysShell will be actually the FlatCAMApp.App() class
        :param version:     FlatCAM version string
        :param args:        Parameters passed to the TermWidget parent class
        """
        TermWidget.__init__(self, version, *args, app=app)
        self.app = app

        self.tcl_commands_storage = {}
        self.tcl = None

        self.init_tcl()

        app_icon = QtGui.QIcon()
        app_icon.addFile(self.app.resource_location + '/app16.png', QtCore.QSize(16, 16))
        app_icon.addFile(self.app.resource_location + '/app24.png', QtCore.QSize(24, 24))
        app_icon.addFile(self.app.resource_location + '/app32.png', QtCore.QSize(32, 32))

        self.setWindowIcon(app_icon)
        self.setWindowTitle(_("FlatCAM Evo Shell"))
        self.resize(*app_option(self.app, "global_shell_shape"))
        self._append_to_browser('in', "FlatCAM Evo %s - " % version)
        self.append_output('%s\n\n' % _("Type >help< to get started"))

        self._setup_shell_tabs()

        # first try to disconnect the signals since within the app the Tcl Tool can be reinitialized
        try:
            self.app.inform_shell[str].disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.app.inform_shell[str, bool].disconnect()
        except (TypeError, AttributeError):
            pass

        # signal for displaying messages in the shell
        self.app.inform_shell[str].connect(self.app.info_shell)
        self.app.inform_shell[str, bool].connect(self.app.info_shell)

        # used to signal that an error happened in the TCL
        self.tcl_error_signal.connect(self.display_tcl_error)

        self._browser.find_text = self.find_text
        self._edit.on_escape_key = self.on_escape_key

    def _setup_shell_tabs(self):
        """Put this Tcl shell and the (lazy) System Shell in one tabbed container inside the existing dock.

        The dock keeps its identity and this shell keeps its Tcl interpreter and references; the Tcl page is the
        default, exactly as before. The system terminal is created only when its tab is first selected.
        """
        self._system_terminal = None
        self._system_tab_index = 1
        self._quit_connected = False

        dock = self.app.ui.shell_dock
        old_widget = dock.widget() if isinstance(dock, QtWidgets.QWidget) else None
        old_shell = getattr(old_widget, '_fcshell', None)
        retained_terminal = None
        retained_index = 0
        had_terminal_focus = False
        had_tcl_focus = False
        if old_shell is not None and old_shell is not self:
            retained_terminal = getattr(old_shell, '_system_terminal', None)
            # the superseded shell must not react to its tabs again: moving the retained terminal out of
            # its tab widget (or deleting its container) fires its tab handler, which would otherwise
            # create/start a terminal on the dying shell; disconnect both handlers at the C++ level
            old_tabs = getattr(old_shell, '_shell_tabs', None)
            if old_tabs is not None:
                for signal, slot in ((old_tabs.currentChanged, old_shell._on_shell_tab_changed),
                                     (old_tabs.tabCloseRequested, old_shell._on_shell_tab_close_requested)):
                    try:
                        signal.disconnect(slot)
                    except (TypeError, RuntimeError):
                        pass
            if retained_terminal is not None:
                # reinstall (New Project/open): the running terminal is retained, never stopped silently --
                # ownership (and the aboutToQuit callback) moves to this shell, the old one drops both
                retained_index = 0 if old_shell.tcl_page_is_current() else self._system_tab_index
                # window-local focus: QApplication.focusWidget() is None while the window is inactive
                try:
                    focus_widget = old_tabs.window().focusWidget() if old_tabs is not None else None
                except (AttributeError, RuntimeError):
                    focus_widget = None
                if focus_widget is None:
                    focus_widget = QtWidgets.QApplication.focusWidget()
                if focus_widget is not None and self._same_widget(focus_widget, retained_terminal):
                    had_terminal_focus = True
                old_edit = getattr(old_shell, '_edit', None)
                if retained_index == 0 and focus_widget is not None and old_edit is not None and \
                        self._same_widget(focus_widget, old_edit):
                    had_tcl_focus = True
                old_shell._system_terminal = None
                old_shell._disconnect_about_to_quit()
            else:
                old_shell.shutdown_system_terminal()     # no terminal: still drop the old quit callback

        container = QtWidgets.QWidget()
        container._fcshell = self
        layout = QtWidgets.QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        tabs = QtWidgets.QTabWidget(container)
        tabs.setObjectName('shell_tabs')
        layout.addWidget(tabs)
        tabs.addTab(self, _("TCL Shell"))
        placeholder, _label = self._make_system_placeholder()
        tabs.addTab(placeholder, _("System Shell"))
        tabs.setTabsClosable(True)    # only the System Shell tab gets a close button (below); the Tcl tab never closes
        self._remove_tcl_tab_close_button(tabs)
        tabs.currentChanged.connect(self._on_shell_tab_changed)
        tabs.tabCloseRequested.connect(self._on_shell_tab_close_requested)

        self._shell_tabs_container = container
        self._shell_tabs = tabs
        if retained_terminal is not None:
            self._insert_system_terminal(retained_terminal)     # reparented, still running, not restarted
            tabs.setCurrentIndex(retained_index)                # keep the page the user was on
        dock.setWidget(container)
        if old_widget is not None and old_shell is not None:
            old_widget.deleteLater()
        self._connect_about_to_quit()
        # setWidget leaves the focus on the tab bar: give it back to the page that had it
        if had_terminal_focus:
            QtCore.QTimer.singleShot(0, self._restore_terminal_focus)
        elif had_tcl_focus:
            QtCore.QTimer.singleShot(0, self._restore_tcl_focus)

    @staticmethod
    def _remove_tcl_tab_close_button(tabs):
        """No close affordance on the Tcl tab (index 0); only the System Shell tab is closable."""
        tab_bar = tabs.tabBar()
        tab_bar.setTabButton(0, QtWidgets.QTabBar.ButtonPosition.LeftSide, None)
        tab_bar.setTabButton(0, QtWidgets.QTabBar.ButtonPosition.RightSide, None)

    def _make_system_placeholder(self):
        page = QtWidgets.QWidget()
        label = QtWidgets.QLabel(_("System Shell"))
        label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        layout = QtWidgets.QVBoxLayout(page)
        layout.addWidget(label)
        self._system_placeholder = page
        self._system_placeholder_label = label
        return page, label

    def _connect_about_to_quit(self):
        if getattr(self, '_quit_connected', False):
            return
        qapp = QtWidgets.QApplication.instance()
        if qapp is None:
            return
        try:
            qapp.aboutToQuit.connect(self._shutdown_system_terminal_on_quit)
            self._quit_connected = True
        except (TypeError, RuntimeError):
            pass

    def _disconnect_about_to_quit(self):
        if not getattr(self, '_quit_connected', False):
            return
        self._quit_connected = False
        qapp = QtWidgets.QApplication.instance()
        if qapp is None:
            return
        try:
            qapp.aboutToQuit.disconnect(self._shutdown_system_terminal_on_quit)
        except (TypeError, RuntimeError):
            pass

    def _shutdown_system_terminal_on_quit(self):
        self.shutdown_system_terminal()

    def shutdown_system_terminal(self):
        """Stop the system terminal if it was started, and drop its references (idempotent).

        A terminal retained by a successor shell (reinstall/New Project) is no longer in this shell's tabs:
        never stop it from here, whichever Python wrapper of this shell a caller holds.
        """
        terminal = getattr(self, '_system_terminal', None)
        tabs = getattr(self, '_shell_tabs', None)
        if terminal is not None and tabs is not None:
            try:
                if tabs.indexOf(terminal) < 0:
                    terminal = None
            except RuntimeError:
                terminal = None
        self._system_terminal = None
        self._disconnect_about_to_quit()
        if terminal is not None:
            try:
                terminal.shutdown()
            except Exception as error:
                try:
                    self.app.log.error("FCShell.shutdown_system_terminal() --> %s" % str(error))
                except Exception:
                    pass

    @staticmethod
    def _same_widget(first, second):
        """True when two Python wrappers are the same C++ widget (sip may re-wrap on signal delivery)."""
        if first is second:
            return True
        if first is None or second is None:
            return False
        try:
            return sip.unwrapinstance(first) == sip.unwrapinstance(second)
        except Exception:
            return False

    def _is_current_dock_widget(self):
        """True when this shell's tab container is still the dock's widget (not superseded or dying)."""
        try:
            dock = getattr(getattr(self.app, 'ui', None), 'shell_dock', None)
            container = getattr(self, '_shell_tabs_container', None)
            if dock is None or container is None or not isinstance(dock, QtWidgets.QWidget):
                return True
            current = dock.widget()
            return current is None or self._same_widget(current, container)
        except (AttributeError, RuntimeError, TypeError):
            return False

    def _ensure_system_terminal(self):
        """Create and insert the system terminal on first explicit selection of its tab (never headless)."""
        terminal = getattr(self, '_system_terminal', None)
        if terminal is not None:
            return terminal
        tabs = getattr(self, '_shell_tabs', None)
        placeholder = getattr(self, '_system_placeholder', None)
        if tabs is not None and tabs.count() > self._system_tab_index:
            page = tabs.widget(self._system_tab_index)
            if page is not None and not self._same_widget(page, self) and \
                    (placeholder is None or not self._same_widget(page, placeholder)) and \
                    callable(getattr(page, 'start', None)) and callable(getattr(page, 'is_running', None)) and \
                    callable(getattr(page, 'shutdown', None)):
                self._system_terminal = page      # a terminal page is already inserted: adopt, never duplicate
                return page
        if getattr(self.app, 'headless', False):
            return None
        try:
            terminal = _load_system_terminal_class()(parent=None)
        except Exception as error:
            label = getattr(self, '_system_placeholder_label', None)
            if label is not None:
                label.setText(_("System terminal is unavailable: %s") % str(error))
            try:
                self.app.log.error("FCShell: system terminal unavailable: %s" % str(error))
            except Exception:
                pass
            return None

        self._insert_system_terminal(terminal)
        return terminal

    def _insert_system_terminal(self, terminal):
        """Put the terminal widget in the System Shell tab, replacing the placeholder page."""
        terminal._flatcam_system_terminal = True
        tabs = self._shell_tabs
        placeholder = getattr(self, '_system_placeholder', None)
        # insertTab can re-enter the tab-change handler (forwarded from the tab bar, past blockSignals)
        # while the placeholder is swapped out; disconnect it for the swap so it cannot create a second
        # terminal or restart this one, then reconnect it below
        self._system_terminal = terminal
        self._system_placeholder = None
        try:
            tabs.currentChanged.disconnect(self._on_shell_tab_changed)
        except (TypeError, RuntimeError):
            pass
        tabs.blockSignals(True)
        try:
            if placeholder is not None:
                tabs.removeTab(self._system_tab_index)
            tabs.insertTab(self._system_tab_index, terminal, _("System Shell"))
            self._remove_tcl_tab_close_button(tabs)
            tabs.setCurrentIndex(self._system_tab_index)
        finally:
            tabs.blockSignals(False)
            tabs.currentChanged.connect(self._on_shell_tab_changed)
        if placeholder is not None:
            placeholder.deleteLater()
        self._connect_about_to_quit()

    def _on_shell_tab_changed(self, index):
        if index != getattr(self, '_system_tab_index', -1):
            return
        # a superseded or dying shell (reinstall, deferred deletion) must never create a terminal:
        # its tabs can still fire this handler while the successor already owns the dock
        if not self._is_current_dock_widget():
            return
        tabs = getattr(self, '_shell_tabs', None)
        if tabs is None or not tabs.isVisible():
            return
        terminal = self._ensure_system_terminal()
        if terminal is None:
            return
        try:
            if not terminal.is_running():
                terminal.start()     # first start, or explicit restart after the shell process exited
            if self._shell_tabs.isVisible():
                terminal.setFocus()
        except Exception as error:
            try:
                self.app.log.error("FCShell: system terminal start failed: %s" % str(error))
            except Exception:
                pass

    def _on_shell_tab_close_requested(self, index):
        if index != getattr(self, '_system_tab_index', -1):
            return
        terminal = getattr(self, '_system_terminal', None)
        if terminal is None:
            return
        try:
            running = terminal.is_running()
        except Exception:
            running = False
        if running:
            answer = QtWidgets.QMessageBox.question(
                self, _("Close System Shell"),
                _("The system terminal is running. Close it and stop the terminal?"),
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No)
            if answer != QtWidgets.QMessageBox.StandardButton.Yes:
                return

        self.shutdown_system_terminal()     # before the tab is removed: it is still this shell's terminal then
        tabs = self._shell_tabs
        tabs.blockSignals(True)
        try:
            tabs.removeTab(index)
            placeholder, _label = self._make_system_placeholder()
            tabs.insertTab(index, placeholder, _("System Shell"))
            self._remove_tcl_tab_close_button(tabs)
            tabs.setCurrentIndex(0)
        finally:
            tabs.blockSignals(False)
        self._restore_tcl_focus()                              # the Tcl input takes the focus back...
        QtCore.QTimer.singleShot(0, self._restore_tcl_focus)   # ...and again once the terminal widget is deleted
        try:
            terminal.deleteLater()
        except RuntimeError:
            pass

    def tcl_page_is_current(self):
        tabs = getattr(self, '_shell_tabs', None)
        return tabs is None or tabs.currentIndex() == 0

    def show_tcl_page(self, focus=False):
        """Display the Tcl page (programmatic Tcl output/errors/end of a script), optionally focusing its edit."""
        tabs = getattr(self, '_shell_tabs', None)
        if tabs is not None:
            tabs.setCurrentIndex(0)
        if focus:
            try:
                self._edit.setFocus()
            except Exception:
                pass

    def show_tcl_in_dock(self):
        """Show the shell dock on the Tcl page (explicit Tcl display: script run, preference toggle, startup)."""
        dock = getattr(getattr(self.app, 'ui', None), 'shell_dock', None)
        try:
            if dock is not None and dock.isHidden():
                dock.show()
        except (AttributeError, RuntimeError):
            pass
        self.show_tcl_page()

    def _restore_terminal_focus(self):
        """Give the keyboard focus back to the retained terminal when its tab is displayed."""
        terminal = getattr(self, '_system_terminal', None)
        tabs = getattr(self, '_shell_tabs', None)
        try:
            if terminal is not None and tabs is not None and tabs.isVisible() and \
                    self._same_widget(tabs.currentWidget(), terminal):
                terminal.setFocus()     # window-local focus; never activate the window for this
        except (AttributeError, RuntimeError):
            pass

    def _restore_tcl_focus(self):
        """Give the keyboard focus back to the Tcl input when the Tcl page is displayed."""
        tabs = getattr(self, '_shell_tabs', None)
        try:
            if tabs is not None and tabs.isVisible() and self._same_widget(tabs.currentWidget(), self):
                self._edit.setFocus()   # window-local focus; never activate the window for this
        except (AttributeError, RuntimeError):
            pass

    def focus_active_shell_page(self):
        """Focus the displayed page: the Tcl edit, or the running system terminal."""
        terminal = getattr(self, '_system_terminal', None)
        if terminal is not None and not self.tcl_page_is_current():
            try:
                terminal.setFocus()
                return
            except RuntimeError:
                pass
        try:
            self._edit.setFocus()
        except Exception:
            pass

    def on_escape_key(self):
        self.app.plotcanvas.native.setFocus()

    def find_text(self):
        edit_cursor = self._edit.textCursor()
        txt = edit_cursor.selectedText()
        clipboard = QtWidgets.QApplication.clipboard()

        searched_txt = txt if txt != '' else clipboard.text()

        r = self._browser.find(str(searched_txt))
        if r is False:
            self._browser.moveCursor(QtGui.QTextCursor.MoveOperation.Start)
            self._browser.find(str(searched_txt))

    def init_tcl(self):
        if hasattr(self, 'tcl') and self.tcl is not None:
            # self.tcl = None
            # new object cannot be used here as it will not remember values created for next passes,
            # because tcl was executed in old instance of TCL
            pass
        else:
            self.tcl = tk.Tcl()
            self.setup_shell()

    def setup_shell(self):
        """
        Creates shell functions. Runs once at startup.

        :return: None
        """

        '''
            How to implement TCL shell commands:

            All parameters passed to command should be possible to set as None and test it afterwards.
            This is because we need to see error caused in tcl,
            if None value as default parameter is not allowed TCL will return empty error.
            Use:
                def mycommand(name=None,...):

            Test it like this:
            if name is None:

                self.raise_tcl_error('Argument name is missing.')

            When error occurred, always use raise_tcl_error, never return "some text" on error,
            otherwise we will miss it and processing will silently continue.
            Method raise_tcl_error  pass error into TCL interpreter, then raise python exception,
            which is caught in exec_command and displayed in TCL shell console with red background.
            Error in console is displayed  with TCL  trace.

            This behavior works only within main thread,
            errors with promissed tasks can be catched and detected only with log.
            TODO: this problem have to be addressed somehow, maybe rewrite promissing to be blocking somehow for
            TCL shell.

            Kamil's comment: I will rewrite existing TCL commands from time to time to follow this rules.

        '''

        # Import/overwrite tcl commands as objects of TclCommand descendants
        # This modifies the variable 'self.tcl_commands_storage'.
        tclCommands.register_all_commands(self.app, self.tcl_commands_storage)

        # Add commands to the tcl interpreter
        for cmd in self.tcl_commands_storage:
            self.tcl.createcommand(cmd, self.tcl_commands_storage[cmd]['fcn'])

        self._tcl_output = []
        self._tcl_output_size = 0
        self._tcl_output_channel = 'stdout'
        install_tcl_puts(self.tcl, self.write_tcl_output)

    def write_tcl_output(self, channel, text):
        if channel != self._tcl_output_channel:
            self.flush_tcl_output()
        self._tcl_output_channel = channel
        self._tcl_output.append(text)
        self._tcl_output_size += len(text)
        if self._tcl_output_size >= 8192 or getattr(self.app, 'script_state', '') != 'running':
            self.flush_tcl_output()
        return ''

    def flush_tcl_output(self):
        if not self._tcl_output:
            return
        text = ''.join(self._tcl_output)
        self._tcl_output.clear()
        self._tcl_output_size = 0
        if self._tcl_output_channel == 'stderr':
            self.append_error(text)
        else:
            self.append_output(text)

    def is_command_complete(self, text):

        # def skipQuotes(txt):
        #     quote = txt[0]
        #     text_val = txt[1:]
        #     endIndex = str(text_val).index(quote)
        #     return text[endIndex:]

        # I'm disabling this because I need to be able to load paths that have spaces by
        # enclosing them in quotes --- Marius Stanciu
        # while text:
        #     if text[0] in ('"', "'"):
        #         try:
        #             text = skipQuotes(text)
        #         except ValueError:
        #             return False
        #     text = text[1:]

        return self.tcl.getboolean(self.tcl.call('info', 'complete', text))

    def child_exec_command(self, text):
        self.exec_command(text)

    def exec_command(self, text, no_echo=False):
        """
        Handles input from the shell. See FlatCAMApp.setup_shell for shell commands.
        Also handles execution in separated threads

        :param text:        FlatCAM TclCommand with parameters
        :param no_echo:     If True it will not try to print to the Shell because most likely the shell is hidden and it
                            will create crashes of the _Expandable_Edit widget
        :return:            output if there was any
        """
        return self.exec_command_test(text, False, no_echo=no_echo)

    def exec_command_test(self, text, reraise=True, no_echo=False):
        """
        Same as exec_command(...) with additional control over  exceptions.
        Handles input from the shell. See FlatCAMApp.setup_shell for shell commands.

        :param text: Input command
        :param reraise: Re-raise TclError exceptions in Python (mostly for unittests).
        :param no_echo: If True it will not try to print to the Shell because most likely the shell is hidden and it
        will create crashes of the _Expandable_Edit widget
        :return: Output from the command
        """

        tcl_command_string = str(text)

        busy_error = None
        if getattr(self.app, 'script_state', '') == 'running':
            busy_error = 'A script is already running.'
        pending = getattr(self.app, 'script_pending_work', None)
        if pending is not None:
            pending[:] = [h for h in pending if not h.done()]
        if pending:
            busy_error = 'Timed-out work is still running; changes are not rolled back.'
        if busy_error:
            if reraise:
                raise tk.TclError(busy_error)
            if no_echo is False:
                self.append_error(busy_error + '\n')
            return 'fail'

        self.app.script_state = 'running'
        self.app.script_cancelled = False
        result_var = '::flatcam_shell_result'
        options_var = '::flatcam_shell_options'
        details = ''
        try:
            if no_echo is False:
                self.open_processing()  # Disables input box.

            if not self.tcl.getboolean(self.tcl.call('info', 'complete', tcl_command_string)):
                raise tk.TclError('Incomplete Tcl script; no commands were executed.')
            code = catch_tcl(self.app, self.tcl, tcl_command_string, result_var, options_var)
            result = self.tcl.eval('set ::flatcam_shell_result')
            options = self.tcl.getvar(options_var)
            code = completion_code(self.tcl, code, options)
            if self.app.script_cancelled:
                raise tk.TclError('Script cancelled; completed changes are not rolled back.')
            if code != 0:
                if self.tcl.getboolean(self.tcl.call('dict', 'exists', options, '-errorinfo')):
                    details = str(self.tcl.call('dict', 'get', options, '-errorinfo'))
                raise tk.TclError(result or 'Unexpected Tcl completion code: %s' % code)
            self.flush_tcl_output()
            if result not in ('', 'None') and no_echo is False:
                self.append_output(result + '\n')
            self.app.script_state = 'completed'

        except tk.TclError as e:
            pending = getattr(self.app, 'script_pending_work', None)
            self.app.script_state = ('timed_out_work' if pending and any(not h.done() for h in pending)
                                     else 'cancelled' if self.app.script_cancelled else 'failed')
            self.flush_tcl_output()
            # This will display more precise answer if something in TCL shell fails
            result = details or str(e)
            self.app.log.error("Exception on Tcl Command execution: %s" % (result + '\n'))
            if no_echo is False:
                self.append_error('ERROR Report: ' + result + '\n')
            # Show error in console and just return or in test raise exception
            if reraise:
                raise e
        finally:
            self.tcl.call('unset', '-nocomplain', result_var, options_var)
            self.flush_tcl_output()
            if self.app.script_state == 'running':
                self.app.script_state = 'failed'
            if no_echo is False:
                self.close_processing()
            pass
        return result

    def raise_tcl_unknown_error(self, unknownException):
        """
        Raise exception if is different type than TclErrorException
        this is here mainly to show unknown errors inside TCL shell console.

        :param unknownException:
        :return:
        """

        if not isinstance(unknownException, self.TclErrorException):
            self.raise_tcl_error("Unknown error: %s" % str(unknownException))
        else:
            raise unknownException

    def display_tcl_error(self, error: str | Exception | None, error_info=None):
        """
        Escape bracket [ with '\' otherwise there is error
        "ERROR: missing close-bracket" instead of real error

        :param error: it may be text  or exception
        :param error_info: Some informations about the error
        :return: None
        """
        if error is None:
            error = "no error provided"

        if isinstance(error, Exception):
            exc_type, exc_value, exc_traceback = error_info or (type(error), error, error.__traceback__)
            if not isinstance(error, self.TclErrorException):
                show_trace = 1
            else:
                show_trace = int(app_option(self.app, 'global_verbose_error_level'))

            if show_trace > 0:
                trc = traceback.format_list(traceback.extract_tb(exc_traceback))
                trc_formated = []
                for a in reversed(trc):
                    trc_formated.append(a.replace("    ", " > ").replace("\n", ""))
                text = "%s\nPython traceback: %s\n%s" % (exc_value, exc_type, "\n".join(trc_formated))
            else:
                text = "%s" % error
        else:
            text = error

        self.tcl.call('error', str(text))

    def raise_tcl_error(self, text):
        """
        This method  pass exception from python into TCL as error, so we get stacktrace and reason

        :param text: text of error
        :return: raise exception
        """

        raise self.TclErrorException(text)

    class TclErrorException(Exception):
        """
        this exception is defined here, to be able catch it if we successfully handle all errors from shell command
        """
        pass

    # """
    # Code below is unsused. Saved for later.
    # """

    # parts = re.findall(r'([\w\\:\.]+|".*?")+', text)
    # parts = [p.replace('\n', '').replace('"', '') for p in parts]
    # self.log.debug(parts)
    # try:
    #     if parts[0] not in commands:
    #         self.shell.append_error("Unknown command\n")
    #         return
    #
    #     #import inspect
    #     #inspect.getargspec(someMethod)
    #     if (type(commands[parts[0]]["params"]) is not list and len(parts)-1 != commands[parts[0]]["params"]) or \
    #             (type(commands[parts[0]]["params"]) is list and len(parts)-1 not in commands[parts[0]]["params"]):
    #         self.shell.append_error(
    #             "Command %s takes %d arguments. %d given.\n" %
    #             (parts[0], commands[parts[0]]["params"], len(parts)-1)
    #         )
    #         return
    #
    #     cmdfcn = commands[parts[0]]["fcn"]
    #     cmdconv = commands[parts[0]]["converters"]
    #     if len(parts) - 1 > 0:
    #         retval = cmdfcn(*[cmdconv[i](parts[i + 1]) for i in range(len(parts)-1)])
    #     else:
    #         retval = cmdfcn()
    #     retfcn = commands[parts[0]]["retfcn"]
    #     if retval and retfcn(retval):
    #         self.shell.append_output(retfcn(retval) + "\n")
    #
    # except Exception as e:
    #     #self.shell.append_error(''.join(traceback.format_exc()))
    #     #self.shell.append_error("?\n")
    #     self.shell.append_error(str(e) + "\n")
