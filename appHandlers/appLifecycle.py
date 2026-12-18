# FlatCAM Evo: 2D Post-processing for Manufacturing
# https://github.com/MariusAdrian88/FlatCAM_Evo
# MIT Licence
# by Marius Stanciu (2019)

import sys
import os
import traceback

import builtins
import gettext

if '_' not in builtins.__dict__:
    _ = gettext.gettext

from PyQt6 import QtCore, sip
from camlib import app_option
from appGUI.GUIElements import FCMessageBox
from appGUI.VisPyVisuals import stop_deferred_updates
from appCommon.Headless import HeadlessExit
from appCommon.Logging import stop_pool_logging


def confirm_job_exit(app, question):
    """
    An exit or a restart stops a running machine (MachineSafety.stop_all() at aboutToQuit). Ask first; the default
    answer is No. Headless runs and a closed Sender panel never ask.

    :return: True if there is no job or the operator answered Yes
    """
    from PyQt6 import QtWidgets

    if getattr(app, 'headless', False):
        return True
    sender = getattr(app, 'grbl_sender_tool', None)
    if sender is None or sender.job_active() is not True:
        return True
    answer = QtWidgets.QMessageBox.question(
        app.ui, _("Job running"), question,
        QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
        QtWidgets.QMessageBox.StandardButton.No)
    return answer == QtWidgets.QMessageBox.StandardButton.Yes


class AppLifecycle(QtCore.QObject):
    """Handler for app lifecycle methods: startup, shutdown, version check."""

    # start_delayed_quit() called in a worker thread: the timer is made in the GUI thread (delay, filename, should_quit)
    delayed_quit_requested = QtCore.pyqtSignal(int, str, object)

    def __init__(self, app):
        """Cache only dependencies available during early construction.

        App creates this handler before UI, collection, and plotcanvas setup.
        Don't access those attributes here; lifecycle methods may use self.app after setup.
        """
        super().__init__()
        self.app = app
        self.log = app.log
        self.inform = app.inform
        self.defaults = app.defaults
        self.options = app.options

        # queued when emitted in a worker thread: this object lives in the GUI thread
        self.delayed_quit_requested.connect(self.start_delayed_quit)

    # --------------------------------------------------------------------------
    # Method 1: on_options_value_changed
    # --------------------------------------------------------------------------
    def on_options_value_changed(self, key_changed):
        if key_changed == 'units' or key_changed.startswith('tools_grbl_toolchange_'):
            sender = getattr(self.app, 'grbl_sender_tool', None)
            if sender is not None:
                sender._toolchange_settings_changed()
        if key_changed == 'cncjob_atc':
            self.update_atc_fields()
        # when changing those properties the associated keys change, so we get an updated Properties default Tab
        if key_changed in [
            "global_grid_lines", "global_grid_snap", "global_axis", "global_workspace", "global_workspaceT",
            "global_workspace_orientation", "global_hud"
        ]:
            self.app.on_properties_tab_click()

        if key_changed == 'global_default_units':
            self.inform.emit(_("New projects use: %s") % self.app.options[key_changed])

    def update_atc_fields(self):
        """The ATC option changed: the open Milling, Drilling, Isolation, NCC, Paint, CutOut and Tools Database show or hide their ATC Tool field."""
        for plugin in (getattr(self.app, 'milling_tool', None), getattr(self.app, 'drilling_tool', None),
                       getattr(self.app, 'isolation_tool', None), getattr(self.app, 'ncclear_tool', None),
                       getattr(self.app, 'paint_tool', None), getattr(self.app, 'cutout_tool', None)):
            # a plugin that was never opened has no UI yet; a deleted plugin's widgets are gone:
            # both read the option when their UI is built
            if plugin is None or plugin.ui is None:
                continue
            if isinstance(plugin, QtCore.QObject) and sip.isdeleted(plugin):
                continue
            plugin._update_atc_visibility()
        database = getattr(self.app, 'tools_db_tab', None)
        if database is not None and not (isinstance(database, QtCore.QObject) and sip.isdeleted(database)):
            database.update_atc_visibility()

    # --------------------------------------------------------------------------
    # Method 2: on_app_restart
    # --------------------------------------------------------------------------
    def on_app_restart(self):
        if not self.app.preferencesUiManager.resolve_pending_edits():
            return False
        if getattr(self.app, 'script_state', '') == 'running':
            self.inform.emit('[WARNING_NOTCL] %s' % _("Stop the running script before restarting."))
            return False
        if not confirm_job_exit(self.app, _("A job is running. Stop the machine and restart?")):
            return False
        # make sure that the Sys Tray icon is hidden before restart otherwise it will
        # be left in the SySTray
        try:
            self.app.trayIcon.hide()
        except Exception:
            pass

        import appTranslation as fcTranslate
        fcTranslate.restart_program(app=self.app, confirmed=True)

    # --------------------------------------------------------------------------
    # Method 3: on_layout
    # --------------------------------------------------------------------------
    def on_layout(self, lay=None, connect_signals=True):
        """
        Set the toolbars layout (location).

        :param connect_signals: Useful when used in the App.__init__(); bool
        :param lay:             Type of layout to be set on the toolbar
        :return:                None
        """
        from PyQt6.QtCore import QSettings
        from PyQt6 import QtWidgets
        from PyQt6.QtCore import Qt

        self.defaults.report_usage("on_layout()")
        self.log.debug(" ---> New Layout")

        # QComboBox.activated supplies an index, not a layout name.
        if isinstance(lay, str) and lay:
            current_layout = lay
        else:
            current_layout = self.app.ui.general_pref_form.general_gui_group.layout_combo.get_value()

        self.options['global_layout'] = current_layout
        lay_settings = QSettings("Open Source", "FlatCAM_EVO")
        lay_settings.setValue('layout', current_layout)

        # This will write the setting to the platform specific storage.
        del lay_settings

        # first remove the toolbars:
        self.log.debug(" -> Remove Toolbars")
        try:
            self.app.ui.removeToolBar(self.app.ui.toolbarfile)
            self.app.ui.removeToolBar(self.app.ui.toolbaredit)
            self.app.ui.removeToolBar(self.app.ui.toolbarview)
            self.app.ui.removeToolBar(self.app.ui.toolbarshell)
            self.app.ui.removeToolBar(self.app.ui.toolbarplugins)
            self.app.ui.removeToolBar(self.app.ui.exc_edit_toolbar)
            self.app.ui.removeToolBar(self.app.ui.geo_edit_toolbar)
            self.app.ui.removeToolBar(self.app.ui.grb_edit_toolbar)
            self.app.ui.removeToolBar(self.app.ui.toolbarshell)
        except Exception:
            pass

        self.log.debug(" -> Add New Toolbars")
        if current_layout == 'compact':
            # ## TOOLBAR INSTALLATION # ##
            self.app.ui.toolbarfile = QtWidgets.QToolBar('File Toolbar')
            self.app.ui.toolbarfile.setObjectName('File_TB')
            self.app.ui.toolbarfile.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(Qt.ToolBarArea.LeftToolBarArea, self.app.ui.toolbarfile)

            self.app.ui.toolbaredit = QtWidgets.QToolBar('Edit Toolbar')
            self.app.ui.toolbaredit.setObjectName('Edit_TB')
            self.app.ui.toolbaredit.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(Qt.ToolBarArea.LeftToolBarArea, self.app.ui.toolbaredit)

            self.app.ui.toolbarshell = QtWidgets.QToolBar('Shell Toolbar')
            self.app.ui.toolbarshell.setObjectName('Shell_TB')
            self.app.ui.toolbarshell.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(Qt.ToolBarArea.LeftToolBarArea, self.app.ui.toolbarshell)

            self.app.ui.toolbarplugins = QtWidgets.QToolBar('Plugin Toolbar')
            self.app.ui.toolbarplugins.setObjectName('Plugins_TB')
            self.app.ui.toolbarplugins.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(Qt.ToolBarArea.LeftToolBarArea, self.app.ui.toolbarplugins)

            self.app.ui.geo_edit_toolbar = QtWidgets.QToolBar('Geometry Editor Toolbar')
            self.app.ui.geo_edit_toolbar.setObjectName('GeoEditor_TB')
            self.app.ui.geo_edit_toolbar.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(Qt.ToolBarArea.RightToolBarArea, self.app.ui.geo_edit_toolbar)

            self.app.ui.toolbarview = QtWidgets.QToolBar('View Toolbar')
            self.app.ui.toolbarview.setObjectName('View_TB')
            self.app.ui.toolbarview.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(Qt.ToolBarArea.RightToolBarArea, self.app.ui.toolbarview)

            self.app.ui.addToolBarBreak(area=Qt.ToolBarArea.RightToolBarArea)

            self.app.ui.grb_edit_toolbar = QtWidgets.QToolBar('Gerber Editor Toolbar')
            self.app.ui.grb_edit_toolbar.setObjectName('GrbEditor_TB')
            self.app.ui.grb_edit_toolbar.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(Qt.ToolBarArea.RightToolBarArea, self.app.ui.grb_edit_toolbar)

            self.app.ui.exc_edit_toolbar = QtWidgets.QToolBar('Excellon Editor Toolbar')
            self.app.ui.exc_edit_toolbar.setObjectName('ExcEditor_TB')
            self.app.ui.exc_edit_toolbar.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(Qt.ToolBarArea.RightToolBarArea, self.app.ui.exc_edit_toolbar)
        else:
            # ## TOOLBAR INSTALLATION # ##
            self.app.ui.toolbarfile = QtWidgets.QToolBar('File Toolbar')
            self.app.ui.toolbarfile.setObjectName('File_TB')
            self.app.ui.toolbarfile.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(self.app.ui.toolbarfile)

            self.app.ui.toolbaredit = QtWidgets.QToolBar('Edit Toolbar')
            self.app.ui.toolbaredit.setObjectName('Edit_TB')
            self.app.ui.toolbaredit.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(self.app.ui.toolbaredit)

            self.app.ui.toolbarview = QtWidgets.QToolBar('View Toolbar')
            self.app.ui.toolbarview.setObjectName('View_TB')
            self.app.ui.toolbarview.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(self.app.ui.toolbarview)

            self.app.ui.toolbarshell = QtWidgets.QToolBar('Shell Toolbar')
            self.app.ui.toolbarshell.setObjectName('Shell_TB')
            self.app.ui.toolbarshell.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(self.app.ui.toolbarshell)

            self.app.ui.toolbarplugins = QtWidgets.QToolBar('Plugin Toolbar')
            self.app.ui.toolbarplugins.setObjectName('Plugins_TB')
            self.app.ui.toolbarplugins.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(self.app.ui.toolbarplugins)

            self.app.ui.exc_edit_toolbar = QtWidgets.QToolBar('Excellon Editor Toolbar')
            # self.ui.exc_edit_toolbar.setVisible(False)
            self.app.ui.exc_edit_toolbar.setObjectName('ExcEditor_TB')
            self.app.ui.exc_edit_toolbar.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(self.app.ui.exc_edit_toolbar)

            self.app.ui.addToolBarBreak()

            self.app.ui.geo_edit_toolbar = QtWidgets.QToolBar('Geometry Editor Toolbar')
            # self.ui.geo_edit_toolbar.setVisible(False)
            self.app.ui.geo_edit_toolbar.setObjectName('GeoEditor_TB')
            self.app.ui.geo_edit_toolbar.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(self.app.ui.geo_edit_toolbar)

            self.app.ui.grb_edit_toolbar = QtWidgets.QToolBar('Gerber Editor Toolbar')
            # self.ui.grb_edit_toolbar.setVisible(False)
            self.app.ui.grb_edit_toolbar.setObjectName('GrbEditor_TB')
            self.app.ui.grb_edit_toolbar.setStyleSheet("QToolBar{spacing:0px;border:0px;}")
            self.app.ui.addToolBar(self.app.ui.grb_edit_toolbar)

        # The File Toolbar is off in all the layout presets; the user can show it from the toolbar context menu.
        self.app.ui.toolbarfile.setVisible(False)

        if current_layout == 'minimal':
            self.app.ui.toolbarview.setVisible(False)
            self.app.ui.toolbarshell.setVisible(False)
            self.app.ui.geo_edit_toolbar.setVisible(False)
            self.app.ui.grb_edit_toolbar.setVisible(False)
            self.app.ui.exc_edit_toolbar.setVisible(False)

        # add all the actions to the toolbars
        self.app.ui.populate_toolbars()

        # Rebuilt toolbars must match the menu state; minimal keeps its locked preset.
        self.app.ui.lock_toolbar(lock=True if current_layout == 'minimal' else self.app.ui.lock_action.isChecked())
        self.app.ui.show_text_under_action(show_text=self.app.ui.show_text_action.isChecked())

        try:
            # reconnect all the signals to the toolbar actions
            if connect_signals is True:
                self.app.connect_toolbar_signals()
        except Exception as e:
            self.log.error(
                "App.on_layout() - connect toolbar signals -> %s" % str(e))

        # Editor Toolbars Signals
        try:
            self.app.connect_editors_toolbar_signals()
        except Exception as m_err:
            self.log.error("App.on_layout() - connect editor signals -> %s" % str(m_err))

        self.app.ui.grid_snap_btn.setChecked(True)

        self.app.ui.corner_snap_btn.setVisible(False)
        self.app.ui.snap_magnet.setVisible(False)

        from appHandlers.appUnits import snap_entry_text
        units = self.options.get('units')
        for entry, key, fallback in ((self.app.ui.grid_gap_x_entry, 'global_gridx', 1.0),
                                     (self.app.ui.grid_gap_y_entry, 'global_gridy', 1.0),
                                     (self.app.ui.snap_max_dist_entry, 'global_snap_max', 0.05)):
            entry.setText(snap_entry_text(app_option(self, key, fallback), units))
        self.app.ui.grid_gap_link_cb.setChecked(True)

    # --------------------------------------------------------------------------
    # Method 4: final_save
    # --------------------------------------------------------------------------
    def final_save(self):
        """
        Callback for doing a preferences save to file whenever the application is about to quit.
        If the project has changes, it will ask the user to save the project.

        :return: None
        """
        from PyQt6 import QtGui, QtWidgets

        if not self.app.preferencesUiManager.resolve_pending_edits():
            return False
        if self.app.headless is True:
            return self.quit_application()

        if getattr(self.app, 'script_state', '') == 'running' and not getattr(self.app, 'headless', False):
            self.inform.emit('[WARNING_NOTCL] %s' % _("Stop the running script before closing."))
            return False

        if getattr(getattr(self.app, 'geo_editor', None), '_source_save_pending', False) is True:
            self.inform.emit('[WARNING_NOTCL] %s' % _("Geometry save is running. Wait until it ends."))
            return False

        # project_save_pending stays set until the GUI has the result of a File -> Save; before that, the dirty
        # flag of a failed save is not restored yet
        if self.app.save_in_progress or getattr(self.app, 'project_save_pending', False):
            # the app closes when the save ends (check_project_file_size()); not after a failed save
            self.app.close_after_save = True
            self.inform.emit('[WARNING_NOTCL] %s' % _("Saving the project. FlatCAM closes when the save ends."))
            return

        # with more than 1 project, ask about each project that has unsaved changes
        ask_save = app_option(self, 'global_ask_save_on_exit', True)
        projects = getattr(self.app, 'projects', None)
        if projects is not None:
            start = projects.active
            # quit_application() also asks a question (the Tools Database) and can refuse the quit
            quitting = False
            try:
                for ctx in (projects.dirty_contexts() if ask_save else []):
                    answer = projects.ask_save(ctx)
                    if answer == 'cancel' or (answer == 'yes' and not projects.save_context(ctx, visuals=False)):
                        return
                quitting = self.quit_application() is True
            finally:
                if not quitting:
                    # the exit stops (a cancel, a failed save, a refused quit or an error). The save
                    # of an inactive project made it active, but the canvas still shows start: make start active
                    projects.return_to(start)
            if quitting:
                # QApplication.quit() only posts the quit event, so the tray icon is hidden before the app ends
                try:
                    self.app.trayIcon.hide()
                except Exception:
                    pass
            return

        if ask_save and self.app.should_we_save and (
                self.app.collection.get_list() or self.app.project_filename is not None or
                self.app.settings_changed):
            msgbox = FCMessageBox(parent=self.app.ui)
            title = _("Save changes")
            txt = _("There are files/objects modified.\n"
                    "Do you want to Save the project?")
            msgbox.setWindowTitle(title)  # taskbar still shows it
            msgbox.setWindowIcon(QtGui.QIcon(self.app.resource_location + '/app128.png'))
            msgbox.setText('<b>%s</b>' % title)
            msgbox.setInformativeText(txt)
            msgbox.setIconPixmap(QtGui.QPixmap(self.app.resource_location + '/save_as.png'))

            bt_yes = msgbox.addButton(_('Yes'), QtWidgets.QMessageBox.ButtonRole.YesRole)
            bt_no = msgbox.addButton(_('No'), QtWidgets.QMessageBox.ButtonRole.NoRole)
            bt_cancel = msgbox.addButton(_('Cancel'), QtWidgets.QMessageBox.ButtonRole.RejectRole)

            msgbox.setDefaultButton(bt_yes)
            msgbox.exec()
            response = msgbox.clickedButton()

            if response == bt_yes:
                try:
                    self.app.trayIcon.hide()
                except Exception:
                    pass
                self.app.f_handlers.on_file_save_project_as(use_thread=True, quit_action=True)
            elif response == bt_no:
                try:
                    self.app.trayIcon.hide()
                except Exception:
                    pass
                self.quit_application()
            elif response == bt_cancel:
                return
        else:
            try:
                self.app.trayIcon.hide()
            except Exception:
                pass
            self.quit_application()

    # --------------------------------------------------------------------------
    # Method 5: quit_application
    # --------------------------------------------------------------------------
    def _confirm_tools_database(self):
        try:
            database = self.app.tools_db_tab
        except (AttributeError, RuntimeError):
            return True

        if database is None:
            return True

        try:
            if getattr(database, "_close_preapproved", False) is True:
                return True
            confirm_close = getattr(database, 'confirm_close', None)
            if not callable(confirm_close) or not confirm_close():
                return False
            database._close_preapproved = True
        except RuntimeError:
            return True
        except Exception as error:
            self.log.error("AppLifecycle._confirm_tools_database() --> %s" % str(error))
            return False
        return True

    def _confirm_system_terminal(self):
        """Ask before quitting stops a running System Shell terminal; its shutdown happens only after this."""
        from PyQt6 import QtWidgets

        shell = getattr(self.app, 'shell', None)
        terminal = getattr(shell, '_system_terminal', None)
        if terminal is None or not isinstance(terminal, QtWidgets.QWidget):
            return True

        try:
            if not terminal.is_running():
                return True
            answer = QtWidgets.QMessageBox.question(
                getattr(self.app, 'ui', None), _("Quit FlatCAM?"),
                _("The System Shell terminal is running. Quit and stop the terminal?"),
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No)
            return answer == QtWidgets.QMessageBox.StandardButton.Yes
        except RuntimeError:
            return True
        except Exception as error:
            self.log.error("AppLifecycle._confirm_system_terminal() --> %s" % str(error))
            return False

    def quit_application(self, silent=False, mode=None, terminal_preconfirmed=False):
        """
        Called (as a pyslot or not) when the application is quit.
        Direct implementation - does NOT delegate back to App to avoid circular call.

        :return: bool
        """
        from PyQt6.QtCore import QSettings
        from PyQt6 import QtCore, QtWidgets

        if not self.app.preferencesUiManager.resolve_pending_edits():
            return False

        if getattr(self.app, 'script_state', '') == 'running' and not getattr(self.app, 'headless', False):
            self.inform.emit('[WARNING_NOTCL] %s' % _("Stop the running script before closing."))
            return False

        if getattr(getattr(self.app, 'geo_editor', None), '_source_save_pending', False) is True:
            self.inform.emit('[WARNING_NOTCL] %s' % _("Geometry save is running. Wait until it ends."))
            return False

        if getattr(self.app, 'headless', False):
            # headless mode: quit_app ends the run; the preferences and the window state of the user stay as they are
            self.app.headless_exit_code = 0
            raise HeadlessExit(0)

        # the quit stops a running machine (MachineSafety.stop_all() at aboutToQuit): the operator decides first
        # the updater path asked before it started the updater (App._updater_shutdown_preflight)
        if mode != "updater" and not confirm_job_exit(self.app, _("A job is running. Stop the machine and quit?")):
            return False

        if not self._confirm_tools_database():
            return False

        # stopping the system terminal at aboutToQuit must not silently kill its running work; the updater
        # path already asked in _updater_shutdown_preflight, before the updater was launched -- asking again
        # here would prompt after the launch. The update dialog's Exit passes terminal_preconfirmed for the
        # same reason (its preflight just asked). getattr/callable as there: a namespace double may lack it
        confirm_terminal = getattr(self, '_confirm_system_terminal', None)
        if mode != "updater" and not terminal_preconfirmed and callable(confirm_terminal) and not confirm_terminal():
            return False

        # Tools DB confirmation can process a geometry Save request in its modal event loop.
        if getattr(getattr(self.app, 'geo_editor', None), '_source_save_pending', False) is True:
            self.inform.emit('[WARNING_NOTCL] %s' % _("Geometry save is running. Wait until it ends."))
            return False

        # Keep the application layout before hiding the window or deactivating editors changes its toolbars.
        gui_state = getattr(self.app, '_editor_gui_state', None)
        if getattr(self.app, 'call_source', 'app') == 'app' or not isinstance(gui_state, QtCore.QByteArray):
            gui_state = self.app.ui.saveState(0)

        # Persist Preferences without replacing them with the active project's settings.
        # WARNING !!! Do not hide UI before saving the state of the UI in the defaults file !!!
        # The update path saved the Preferences (and asked) before the updater started; a refusal now would leave
        # the app open next to a running updater.
        if mode != "updater" and not self.app.preferencesUiManager.save_defaults_before_exit():
            return False

        if silent is False:
            self.log.debug("AppLifecycle.quit_application() --> App Defaults saved.")

        # hide the UI so the user experiences a faster shutdown
        self.app.ui.hide()

        # stop listening for the files of a second launch
        try:
            if self.app.new_launch is not None:
                self.app.new_launch.close()
        except Exception as e:
            self.log.exception("AppLifecycle.quit_application() --> %s" % str(e))

        # Welcome is open and the workspace was never shown: no editor was activated and the canvas has no GL context
        # (clearing the editor shapes raises "Gloo requires a Canvas"). The Welcome window closes with the quit and
        # must not open the workspace.
        workspace_never_shown = getattr(self.app, '_startup_workspace_pending', False) is True
        if workspace_never_shown:
            self.app._startup_workspace_shown = True

        # close editors before quitting the app, if they are open
        for kind, editor_name in (('geometry', 'Geo Editor'), ('excellon', 'Excellon Editor'),
                                  ('gerber', 'Gerber Editor'), ('cncjob', 'GCode Editor')):
            editor = self.app._editor_for(kind)
            if editor is not None and not workspace_never_shown:
                self.app._deactivate_editor(kind)
                # Keep destroyed() connections intact; Qt disconnects signals when the editor is destroyed.
                if silent is False:
                    self.log.debug("App.quit_application() --> %s deactivated." % editor_name)

        # disconnect the mouse events
        self.app.plotcanvas.graph_event_disconnect('mouse_move', self.app.on_mouse_move_over_plot)
        self.app.plotcanvas.graph_event_disconnect('mouse_press', self.app.on_mouse_click_over_plot)
        self.app.plotcanvas.graph_event_disconnect('mouse_release', self.app.on_mouse_click_release_over_plot)
        self.app.plotcanvas.graph_event_disconnect('mouse_double_click', self.app.on_mouse_double_click_over_plot)
        self.app.plotcanvas.graph_event_disconnect('key_press', self.app.ui.keyPressEvent)

        # Release VisPy OpenGL resources early so the GL thread has time to
        # fully exit before QApplication.quit() processes the quit event
        try:
            # a deferred redraw that runs after the close fails: Gloo has no canvas
            stop_deferred_updates()
            self.app.plotcanvas.close()
        except Exception:
            pass

        # save app state to file
        if self.app.ui.saveState(0) != gui_state:
            self.app.ui.restoreState(gui_state, 0)
        stgs = QSettings("Open Source", "FlatCAM_EVO")
        stgs.setValue('saved_gui_state', gui_state)
        stgs.setValue('maximized_gui', self.app.ui.isMaximized())
        if not self.app.ui.isMaximized():
            # Updater and Tcl quits do not pass through MainGUI.closeEvent().
            g_rect = self.app.ui.geometry()
            stgs.setValue('window_geometry', (g_rect.x(), g_rect.y(), g_rect.width(), g_rect.height()))
        stgs.setValue(
            'language',
            self.app.ui.general_pref_form.general_app_group.language_combo.get_value()
        )
        stgs.setValue(
            'notebook_font_size',
            self.app.ui.general_pref_form.general_app_set_group.notebook_font_size_spinner.get_value()
        )
        stgs.setValue(
            'axis_font_size',
            self.app.ui.general_pref_form.general_app_set_group.axis_font_size_spinner.get_value()
        )
        stgs.setValue(
            'textbox_font_size',
            self.app.ui.general_pref_form.general_app_set_group.textbox_font_size_spinner.get_value()
        )
        stgs.setValue(
            'hud_font_size',
            self.app.ui.general_pref_form.general_app_set_group.hud_font_size_spinner.get_value()
        )
        # This will write the setting to the platform specific storage.
        del stgs

        if silent is False:
            self.log.debug("AppLifecycle.quit_application() --> App UI state saved.")

        # terminate workers
        # self.workers.__del__()
        try:
            self.app.pool.terminate()
            self.app.pool.join()
        except (ValueError, AttributeError):
            pass

        self.app.workers.quit()
        stop_pool_logging()

        # quit app directly - do NOT call back to App
        QtWidgets.QApplication.quit()
        # QApplication.quit() does nothing while the event loop does not run: a --shellfile runs in App.__init__(),
        # before app.exec(), and with only the line above `quit_app` left a hidden application running. The queued
        # quit ends the application as soon as the event loop starts.
        QtCore.QTimer.singleShot(0, QtWidgets.QApplication.quit)
        return True

    # --------------------------------------------------------------------------
    # Method 6: kill_app
    # --------------------------------------------------------------------------
    @staticmethod
    def kill_app():
        from PyQt6.QtCore import QCoreApplication
        QCoreApplication.instance().quit()
        # When the main event loop is not started yet in which case the qApp.quit() will do nothing
        # we use the following command
        sys.exit(0)
        # raise SystemExit

    # --------------------------------------------------------------------------
    # Method 8: on_defaults_dict_change
    # --------------------------------------------------------------------------
    def on_defaults_dict_change(self, field):
        """
        Called whenever a key changed in the "self.options" dictionary. It will set the required GUI element in the
        Edit -> Preferences tab window.

        :param field:   the key of the "self.options" dictionary that was changed.
        :return:        None
        """
        from defaults import is_project_key

        manager = self.app.preferencesUiManager
        if self.app.headless is True or manager._writing_form:
            return
        if is_project_key(field) and manager.scope != 'project':
            return
        if manager.has_pending_edits():
            return
        manager.defaults_write_form_field(field=field)
        if manager._shown_values is not None and field in manager.defaults_form_fields:
            manager._shown_values[field] = manager.defaults_form_fields[field].get_value()
        if field == 'units':
            # the clearing error is shown in micrometers or mils by the units of the project
            self.app.preferencesUiManager.defaults_write_form_field(field='tools_clearing_error')

    # --------------------------------------------------------------------------
    # Method 9: on_defaults2options
    # --------------------------------------------------------------------------
    def on_defaults2options(self):
        """
        Set the project options of a new project from the application defaults
        and show them in the Preferences form, unless the form has a pending draft.

        :return:    None
        """

        self.options.reset_from_defaults(self.options['global_default_units'])
        if not self.app.preferencesUiManager.has_pending_edits():
            self.app.preferencesUiManager.defaults_write_form()

    # --------------------------------------------------------------------------
    # Method 10: setup_obj_classes
    # --------------------------------------------------------------------------
    def setup_obj_classes(self):
        """
        Sets up application specifics on the FlatCAMObj class. This way the object.app attribute will point to the App
        class.

        :return: None
        """
        # FlatCAMObj.app = self
        # ObjectCollection.app = self
        # Gerber.app = self
        # Excellon.app = self
        # Geometry.app = self
        # CNCjob.app = self
        # FCProcess.app = self
        # FCProcessContainer.app = self
        from appGUI.preferences.OptionsGroupUI import OptionsGroupUI
        OptionsGroupUI.app = self.app

    # --------------------------------------------------------------------------
    # Method 11: version_check
    # --------------------------------------------------------------------------
    def version_check(self, forced=False):
        """
        Checks for the latest version of the program. Alerts the
        user if theirs is outdated. This method is meant to be run
        in a separate thread.

        Manifest parsing now performs the old ``"version" not in data`` guard
        and uses ``data.get("name")`` / ``data.get("message")`` semantics.

        :return: None
        """
        self.log.debug("version_check()")
        from services.updater.provider import checker_for, run_provider_check

        # The checker is rebuilt when the update source preference changed since it was cached.
        checker = checker_for(self.app)
        return run_provider_check(self.app, checker, forced=forced)

    # --------------------------------------------------------------------------
    # Method 12: start_delayed_quit
    # --------------------------------------------------------------------------
    def start_delayed_quit(self, delay, filename, should_quit=None):
        """

        :param delay:           period of checking if project file size is more than zero; in seconds
        :param filename:        the name of the project file to be checked periodically for size more than zero
        :param should_quit:     if the task finished will be followed by an app quit; boolean
        :return:
        """
        from PyQt6.QtCore import QTimer

        if QtCore.QThread.currentThread() is not self.thread():
            # the save task calls this in a worker: a timer of the worker thread fires only when that worker is free
            # again, so a long task queued after the save kept the save in progress (no close, no project switch)
            self.delayed_quit_requested.emit(int(delay), str(filename), should_quit)
            return

        to_quit = should_quit
        self.app.save_timer = QTimer()
        self.app.save_timer.setInterval(delay)
        self.app.save_timer.timeout.connect(lambda: self.check_project_file_size(filename=filename, should_quit=to_quit))
        self.app.save_timer.start()

    # --------------------------------------------------------------------------
    # Method 13: check_project_file_size
    # --------------------------------------------------------------------------
    def check_project_file_size(self, filename, should_quit=None):
        """

        :param filename:        the name of the project file to be checked periodically for size more than zero
        :param should_quit:     will quit the app if True; boolean
        :return:
        """

        try:
            if os.stat(filename).st_size > 0:
                self.app.save_in_progress = False
                self.app.save_timer.stop()
                # a close during the save is used by this save only (the quit can still be cancelled)
                close_requested = getattr(self.app, 'close_after_save', False)
                self.app.close_after_save = False
                if should_quit:
                    self.app.app_quit.emit()
                elif close_requested:
                    # the app was closed during the save: close the main window now, as the user did (this
                    # method can run in a worker thread)
                    QtCore.QMetaObject.invokeMethod(self.app.ui, 'close', QtCore.Qt.ConnectionType.QueuedConnection)
        except Exception:
            traceback.print_exc()

