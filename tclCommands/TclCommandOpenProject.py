from tclCommands.TclCommand import TclCommandSignaled
from appWorkerStack import background_timeout_ms

import collections
import threading
from PyQt6 import QtCore
import builtins
import gettext

if '_' not in builtins.__dict__:
    _ = gettext.gettext


class TclCommandOpenProject(TclCommandSignaled):
    """
    Tcl shell command to open an application project.
    """

    # array of all command aliases, to be able use  old names for backward compatibility (add_poly, add_polygon)
    aliases = ['open_project']

    passes_timeout = True
    runs_in_worker = False

    description = '%s %s' % ("--", "Opens an application project file, parse it and recreate all the objects.")

    # Dictionary of types from Tcl command, needs to be ordered.
    # For positional arguments
    arg_names = collections.OrderedDict([
        ('filename', str)
    ])

    # Dictionary of types from Tcl command, needs to be ordered.
    # For options like -optionname value
    option_types = collections.OrderedDict([

    ])

    # array of mandatory options for current Tcl command: required = {'name','outname'}
    required = ['filename']

    # structured help for current command, args needs to be ordered
    help = {
        'main': "Opens an application project file, parse it and recreate all the objects.",
        'args': collections.OrderedDict([
            ('filename', 'Absolute path to file to open. Required.\n'
                         'WARNING: no spaces are allowed. If unsure enclose the entire path with quotes.'),
        ]),
        'examples': ['open_project D:\\my_project_file.FlatPrj',
                     'open_project "D:\\my_project_file with spaces in the name.FlatPrj"']
    }

    def execute(self, args, unnamed_args):
        """
        execute current TCL shell command

        :param args: array of known named arguments and options
        :param unnamed_args: array of other values which were passed into command
            without -somename and  we do not have them in known arg_names
        :return: None or exception
        """
        filename = args['filename']
        # if ' ' in filename:
        #     return "The absolute path to the project file contain spaces which is not allowed.\n" \
        #            "Please enclose the path within quotes."

        handlers = self.app.f_handlers
        done = threading.Event()
        result = {}
        own_load = None

        def on_done(success, loaded_name, skipped):
            if done.is_set():
                return
            result.update(success=success, skipped=skipped, reason=getattr(handlers, 'last_load_error', ''))
            done.set()

        def wait_for_done(timeout_ms):
            if done.is_set():
                return True
            qapp = QtCore.QCoreApplication.instance()
            if qapp is None or QtCore.QThread.currentThread() != qapp.thread():
                return done.wait(None if timeout_ms is None else timeout_ms / 1000.0)
            loop = QtCore.QEventLoop()
            poll = QtCore.QTimer()
            poll.setInterval(5)

            def check_done():
                if done.is_set():
                    loop.quit()

            poll.timeout.connect(check_done)
            limit = None
            if timeout_ms is not None:
                limit = QtCore.QTimer()
                limit.setSingleShot(True)
                limit.timeout.connect(loop.quit)
            poll.start()
            if limit is not None:
                limit.start(timeout_ms)
            try:
                if not done.is_set():
                    loop.exec()
            finally:
                poll.stop()
                if limit is not None:
                    limit.stop()
            return done.is_set()

        # this runs on the Tcl/GUI thread; the load runs on the GUI thread and emits project_load_done once at its end
        handlers.project_load_done.connect(on_done, QtCore.Qt.ConnectionType.DirectConnection)
        try:
            ret = handlers.open_project(filename, cli=True, plot=False, from_tcl=True)
            # only a queued request (True) emits project_load_done; an explicit result of the handler is the answer
            if ret is not True and not done.is_set():
                return ret
            if not done.is_set():
                own_load = getattr(handlers, '_load', None)
            # the -timeout of this call, else the global one; 0: no limit
            if args.get('timeout') is None:
                pref_timeout = self._app_option('global_background_timeout')
                try:
                    timeout = background_timeout_ms(pref_timeout, default=600000)
                except (ValueError, TypeError):
                    self.log.warning("Invalid global_background_timeout %r: using 600000 ms." % (pref_timeout,))
                    timeout = 600000
            else:
                try:
                    timeout = background_timeout_ms(args['timeout'], default=600000)
                except ValueError as bad:
                    self.raise_tcl_error(str(bad))
            if not wait_for_done(timeout):
                cancel = getattr(handlers, 'cancel_project_load', None)
                cancelled = bool(cancel and own_load is not None and cancel(own_load))
                if cancelled:
                    self.raise_tcl_error(_("Timed out while opening the project file: %s") % filename)
                if own_load is not None and getattr(own_load, 'commit_started', False) \
                        and not getattr(own_load, 'done', False) and not done.is_set():
                    # the restore already started: finish it instead of reporting a timeout before a later commit
                    wait_for_done(None)
                elif not done.is_set():
                    self.raise_tcl_error(_("Timed out while opening the project file: %s") % filename)
        finally:
            handlers.project_load_done.disconnect(on_done)

        if not result['success']:
            text = '%s: %s' % (_("Failed to open project file"), filename)
            if result.get('reason'):
                text = '%s. %s' % (text, result['reason'])
            self.raise_tcl_error(text)
        if result['skipped']:
            return '%s %s' % (_("Project opened. These objects could not be loaded:"), ', '.join(result['skipped']))
        return None
