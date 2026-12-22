"""
What FlatCAM keeps of one AI client beyond one connection, for each bridge id. The records live as long as the
FlatCAM process, also over a restart of the server.
"""

from collections import OrderedDict
import secrets
from weakref import WeakKeyDictionary, ref

LIMIT = 8

_records = OrderedDict()
_keys = WeakKeyDictionary()


class Record:
    def __init__(self):
        # the project that the client saw (a weak reference) and its last known name
        self.project = None
        self._name = None
        self._resets = None
        # True after the client accepted a project in this process
        self.accepted = False
        # the folders that the user allowed: (folder, writing)
        self.grants = set()
        # the undo steps that the client made, each with the permissions that its Undo / Redo needs
        self.steps = WeakKeyDictionary()

    def bind(self, project):
        self.project = ref(project)
        self._name = project.name
        self._resets = project.resets

    def saw(self, project):
        return self.project is not None and self.project() is project

    def holds(self, project):
        """True if it is the project that the client saw, not emptied since then."""
        return self.saw(project) and self._resets == project.resets

    @property
    def name(self):
        bound = self.project() if self.project is not None else None
        return self._name if bound is None else bound.name

    def forget_grants(self, writing=None):
        """Delete the grants of 1 direction, or all of them."""
        self.grants.difference_update({grant for grant in self.grants if writing is None or grant[1] == writing})


def key_of(project):
    """The short key of a project. It stays after a new name or a Save As; emptying the project changes it."""
    resets, key = _keys.get(project, (None, None))
    if resets != project.resets:
        used = {entry[1] for entry in _keys.values()}
        key = secrets.token_hex(2)
        while key in used:
            key = secrets.token_hex(2)
        _keys[project] = (project.resets, key)
    return key


def record(bridge_id=None):
    """
    The record of the bridge `bridge_id`; above LIMIT bridges, the one not connected for the longest time goes.
    Without an id (no bridge), a new record that lasts as long as the connection.
    """
    if bridge_id is None:
        return Record()
    found = _records.pop(bridge_id, None) or Record()
    _records[bridge_id] = found
    while len(_records) > LIMIT:
        _records.popitem(last=False)
    return found


def forget_grants(writing=None):
    """Delete the grants of each bridge."""
    for entry in _records.values():
        entry.forget_grants(writing)
