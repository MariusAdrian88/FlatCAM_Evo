"""Application logging shared with spawn children; no Qt or geometry imports."""

import atexit
import logging
from importlib.metadata import PackageNotFoundError, version
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
import multiprocessing
from multiprocessing.connection import wait
from multiprocessing.managers import SyncManager
import os
import platform
import sys
import threading


_lock = threading.RLock()
_file_handler = None
_console_handler = None
_queue = None
_manager = None
_listener = None
_runtime_reported = False
_names = ('base', 'base2', 'vispy')


class _FileHandler(RotatingFileHandler):
    def flush(self):
        try:
            super().flush()
        except (OSError, ValueError):
            self.handleError(None)

    def close(self):
        try:
            super().close()
        except (OSError, ValueError):
            self.handleError(None)

    def handleError(self, record):
        # Disk full, locked backups, etc. must not break startup or a worker.
        if not getattr(self, '_failure_reported', False):
            self._failure_reported = True
            _report_failure('Could not write the application log', sys.exc_info()[1])


def _report_failure(message, error):
    try:
        sys.stderr.write('%s: %s\n' % (message, error))
        sys.stderr.flush()
    except (OSError, UnicodeError, AttributeError):
        pass


def configure_console(headless=False):
    """Keep existing console handlers; add only one application-owned handler."""
    global _console_handler
    with _lock:
        if _console_handler is None:
            _console_handler = logging.StreamHandler()
            _console_handler.setFormatter(logging.Formatter('[%(levelname)s][%(threadName)s] %(message)s'))
            logging.getLogger('base').addHandler(_console_handler)
        _console_handler.stream = sys.stderr
        _console_handler.setLevel(logging.WARNING if headless else logging.DEBUG)
        for name in _names:
            for handler in logging.getLogger(name).handlers:
                if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler):
                    if headless:
                        handler.setLevel(logging.WARNING)
        logging.getLogger('base').setLevel(logging.DEBUG)


def configure_logging(data_path, headless=False, max_bytes=5 * 1024 * 1024, backup_count=3):
    """Use one parent-owned rotating log.txt, preserving other handlers; return its path."""
    global _file_handler, _listener
    configure_console(headless)
    path = os.path.abspath(os.path.join(data_path, 'log.txt'))
    with _lock:
        if _file_handler is not None and _file_handler.baseFilename == path:
            return path
        if _listener is not None:
            _listener.stop()
            _listener = None
        if _file_handler is not None:
            logging.getLogger().removeHandler(_file_handler)
            _file_handler.close()
            _file_handler = None
        try:
            os.makedirs(data_path, exist_ok=True)
            _file_handler = _FileHandler(path, maxBytes=max_bytes, backupCount=backup_count,
                                        encoding='utf-8', errors='backslashreplace')
            _file_handler.setLevel(logging.INFO)
            _file_handler.setFormatter(logging.Formatter(
                '%(asctime)s [%(levelname)s][%(processName)s][%(threadName)s] %(name)s: %(message)s'))
            logging.getLogger().addHandler(_file_handler)
            for name in _names:
                logger = logging.getLogger(name)
                logger.propagate = True
                if logger.getEffectiveLevel() > logging.INFO:
                    logger.setLevel(logging.INFO)
        except (OSError, ValueError) as error:
            _report_failure('Could not open the application log', error)
        if _queue is not None:
            _start_listener()
    return path


def _start_listener():
    global _listener
    _listener = QueueListener(_queue, _file_handler or _console_handler, respect_handler_level=True)
    _listener.start()


def _stop_with_parent(sentinel):
    wait([sentinel])
    os._exit(0)


def _initialize_log_manager():
    # exec bypasses atexit. The parent's sentinel also closes across exec, so its transport server cannot linger.
    for logger in [logging.getLogger()] + [logging.getLogger(name) for name in _names]:
        for handler in list(logger.handlers):
            if isinstance(handler, logging.FileHandler):
                logger.removeHandler(handler)
                handler.close()
    parent = multiprocessing.parent_process()
    if parent is not None:
        threading.Thread(target=_stop_with_parent, args=(parent.sentinel,),
                         name='Logging parent monitor', daemon=True).start()


def start_pool_logging(context=None):
    """Return a queue from the pool's multiprocessing context, starting its parent listener once."""
    global _queue, _manager
    with _lock:
        if _queue is None:
            # Proxy puts are synchronous, without a child-side feeder thread. The existing terminate()/join()
            # shutdown therefore cannot corrupt this queue or lose an already queued record.
            manager = SyncManager(ctx=context or multiprocessing.get_context())
            manager.start(initializer=_initialize_log_manager)
            _manager = manager  # only a started manager can be shut down
            _queue = _manager.Queue()
            _start_listener()
            # Before multiprocessing's finalizers stop the transport server.
            atexit.unregister(stop_pool_logging)
            atexit.register(stop_pool_logging)
        return _queue


def pool_initializer(queue):
    """Spawn-safe initializer, also run for maxtasksperchild replacements. Only the parent opens files."""
    root = logging.getLogger()
    handler = QueueHandler(queue)
    handler.setLevel(logging.WARNING)
    # A fork must not inherit a file writer; spawn may already have imported a console logger.
    for logger in [root] + [logging.getLogger(name) for name in _names]:
        for existing in list(logger.handlers):
            if isinstance(existing, (logging.FileHandler, QueueHandler)):
                logger.removeHandler(existing)
                existing.close()
        if logger is not root:
            logger.propagate = True
        logger.setLevel(logging.WARNING)
    root.addHandler(handler)
    if not any(isinstance(item, logging.StreamHandler) for item in root.handlers if item is not handler):
        console = logging.StreamHandler()
        console.setLevel(logging.WARNING)
        root.addHandler(console)
    # multiprocessing's queue debug messages would otherwise log into that same queue recursively.
    mp_logger = multiprocessing.get_logger()
    mp_logger.propagate = False
    mp_logger.setLevel(logging.WARNING)


def flush_logging():
    """Drain records already queued and flush the file; children may keep producing afterwards."""
    global _listener
    with _lock:
        if _listener is not None:
            _listener.stop()
            _listener = None
            _start_listener()
        if _file_handler is not None:
            _file_handler.flush()


def stop_pool_logging():
    """Call after joining the pool, before exit/exec; drain before closing the queue."""
    global _listener, _queue, _manager
    with _lock:
        if _listener is not None:
            _listener.stop()
            _listener = None
        if _queue is not None:
            _queue = None
        if _manager is not None:
            _manager.shutdown()
            _manager = None
        if _file_handler is not None:
            _file_handler.flush()


def log_runtime():
    """Record versions and renderer switches once per application session."""
    global _runtime_reported
    with _lock:
        if _runtime_reported:
            return
        _runtime_reported = True
    versions = []
    for name in ('PyQt6', 'vispy', 'numpy', 'shapely', 'PyOpenGL'):
        try:
            versions.append('%s=%s' % (name, version(name)))
        except (PackageNotFoundError, OSError, ValueError):
            pass
    logging.getLogger('base').info('Runtime: Python=%s platform=%s %s; indexed_mesh=%s segment_line=%s patches=%s',
                                   platform.python_version(), platform.platform(), ' '.join(versions),
                                   os.environ.get('FLATCAM_VISPY_INDEXED_MESH', 'default'),
                                   os.environ.get('FLATCAM_VISPY_SEGMENT_LINE', 'default'),
                                   os.environ.get('FLATCAM_VISPY_PATCHES', 'default'))


atexit.register(stop_pool_logging)
