"""Persistent source links for clearing paths and their CNC jobs."""

from threading import Lock
from uuid import uuid4


OBJECT_UID = 'object_uid'
SOURCE_KEYS = ('source_operation', 'source_uid', 'source_name')
_uid_lock = Lock()


def ensure_object_uid(obj):
    # Multiple clearing workers can finish against the same source.
    with _uid_lock:
        uid = obj.obj_options.get(OBJECT_UID)
        if not uid:
            uid = uuid4().hex
            # Identity is metadata, not a UI option; assigning it must not emit a change from a worker.
            dict.__setitem__(obj.obj_options, OBJECT_UID, uid)
        return uid


def resolve_source(obj):
    """Return the unique live Gerber or Geometry identified by source_uid, never by name."""
    uid = obj.obj_options.get('source_uid')
    collection = obj.app.collection
    if not uid or collection is None:
        return None
    matches = [source for source in collection.get_list()
               if source is not obj and source.kind in ('gerber', 'geometry')
               and source.obj_options.get(OBJECT_UID) == uid]
    return matches[0] if len(matches) == 1 else None


def source_options(obj):
    options = obj.obj_options
    return {key: options[key] for key in SOURCE_KEYS if key in options}
