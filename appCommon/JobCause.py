"""
The cause of a refused job, for the caller of a Tcl command or of an automation tool.

A job says why it stops with an error message of the application and then returns 'fail'. JobCause collects those
messages while the job runs, only the ones of its own thread.
"""

import re
import threading

from PyQt6 import QtCore

_local = threading.local()
_PREFIX = re.compile(r'^\s*\[(ERROR|WARNING)(?:_NOTCL)?\]\s*', re.IGNORECASE)


def _scopes():
    try:
        return _local.scopes
    except AttributeError:
        _local.scopes = []
        return _local.scopes


class JobCause:
    def __init__(self, app):
        self.app = app
        self.error = self.warning = ''
        self._thread = self._connection = None

    def __enter__(self):
        self._thread = threading.get_ident()
        try:
            # direct: the slot runs in the thread that emits, so it can tell whose message it is
            self._connection = self.app.inform.connect(self._hear, QtCore.Qt.ConnectionType.DirectConnection)
        except (AttributeError, TypeError):
            self._connection = None     # an application without the Qt signal
        _scopes().append(self)
        return self

    def __exit__(self, *exc_info):
        _scopes().remove(self)
        if self._connection is not None:
            # by function: disconnect(connection) of PyQt 6.12.2 can remove the connection of another object instead
            self.app.inform.disconnect(self._hear)

    def _hear(self, message):
        if threading.get_ident() != self._thread:
            return
        found = _PREFIX.match(message)
        if found:
            text = ' '.join(message[found.end():].split())
            if found.group(1).upper() == 'ERROR':
                self.error = text
            else:
                self.warning = text

    @staticmethod
    def note(text):
        """A cause that no message of the application holds."""
        for scope in _scopes():
            scope.error = str(text)

    @staticmethod
    def explain(message):
        """The message of a failure, followed by the cause that the running job of this thread gave."""
        scopes = _scopes()
        cause = (scopes[-1].error or scopes[-1].warning) if scopes else ''
        if not cause or cause in message:
            return message
        return '%s: %s' % (message.rstrip('.'), cause)
