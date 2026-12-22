"""
Optional fast fusion of Gerber polygons with Clipper2 (pyclipr).

``fuse_parts()`` replaces the GEOS closing ``MultiPolygon(parts).buffer(e).buffer(-e)``.
It returns ``None`` whenever the result could be unsafe, so the caller can use the GEOS code.
"""

import atexit
import multiprocessing
import multiprocessing.pool
import os
import pickle
import shutil
import tempfile
import threading
import time
from typing import Callable, Sequence

import numpy as np
import shapely
from shapely import Polygon
from shapely.geometry.base import BaseGeometry

from appCommon.clipper_ops import SCALE, polygon_parts, prepare_paths, tree_to_polygons

try:
    import pyclipr
except Exception:  # missing wheel, wrong platform, broken install
    pyclipr = None

# Fewer coordinates (about 1500 to 2000 pads): the call blocks the GUI below 1 s and the transfer costs more time
POOL_MIN_COORDS = 100_000
# Wait for a pool task, several times its expected duration (about 2e-5 s for each coordinate)
POOL_WAIT_MIN = 30.0
POOL_WAIT_PER_COORD = 1e-4
# (pool, job) of a task that was given up; a pool with a broken queue never ends it
_given_up = None
# (process id, path) of the private folder of the files of the pool tasks
_folder = None


def fuse_parts(parts: Sequence[BaseGeometry], closing: float = 1e-8) -> list[Polygon] | None:
    """
    Fuse polygons into one set of polygons: union, then a closing by ``closing`` (offset +/- with miter joins, 30% cheaper than round joins).

    :param parts: Polygons or MultiPolygons in file units.
    :param closing: Closing distance in file units, must be greater than 0.
    :return: List of Polygons, or None when GEOS must be used (no pyclipr, unsafe input or unsafe result).
    """
    try:
        return _fuse_parts(parts, closing)
    except Exception:
        return None


def _fuse_file(path: str) -> None:
    """
    The pool task of fuse_parts_pooled(): the parts and then the result are in the file. A large message in the
    pipe of the pool can block pool.terminate() for ever.
    """
    with open(path, 'rb') as file:
        parts = pickle.load(file)
    result = fuse_parts(parts)
    with open(path, 'r+b') as file:  # fails when the caller gave up and removed the file
        pickle.dump(result, file, pickle.HIGHEST_PROTOCOL)
        file.truncate()


def _remove_file(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _private_folder() -> str:
    """A folder that only this user can use: in a shared temporary folder another user can create any file name."""
    global _folder
    if _folder is None or _folder[0] != os.getpid() or not os.path.isdir(_folder[1]):
        _folder = os.getpid(), tempfile.mkdtemp(prefix='flatcam-fuse-')
    return _folder[1]


def remove_folder() -> None:
    """Call before the process ends. A forked child does not remove the folder of its parent."""
    if _folder is not None and _folder[0] == os.getpid():
        shutil.rmtree(_folder[1], ignore_errors=True)


atexit.register(remove_folder)


def fuse_parts_pooled(parts: Sequence[BaseGeometry], get_pool: Callable, check_abort: Callable) -> list[Polygon] | None:
    """
    fuse_parts() for a caller in a worker thread. pyclipr keeps the GIL, so a large input runs as 1 task of the
    process pool and the GUI stays usable. Without a usable pool the calculation runs here; the result is the same.

    :param parts:       as for fuse_parts()
    :param get_pool:    returns the present process pool of the application, or None
    :param check_abort: raises when the user aborts; called while the task runs
    :return:            as for fuse_parts()
    """
    global _given_up
    if pyclipr is None or threading.current_thread() is threading.main_thread() \
            or multiprocessing.parent_process() is not None:
        return fuse_parts(parts)
    coords = int(shapely.get_num_coordinates(np.array(parts, dtype=object)).sum())
    if coords < POOL_MIN_COORDS:
        return fuse_parts(parts)

    try:
        pool = get_pool()
        # a full queue (a long job of a plugin) is not waited for
        if pool is None or pool._state != multiprocessing.pool.RUN or len(pool._cache) >= pool._processes:
            return fuse_parts(parts)
        if _given_up is not None and _given_up[0] is pool and not _given_up[1].ready():
            return fuse_parts(parts)
        handle, path = tempfile.mkstemp(suffix='.fuse', dir=_private_folder())
    except Exception:
        return fuse_parts(parts)

    left = threading.Event()

    def clean_up(_):
        # a task that was given up can hold the file open (Windows), so its end removes the file
        if left.is_set():
            _remove_file(path)

    try:
        try:
            with os.fdopen(handle, 'wb') as file:
                pickle.dump(parts, file, pickle.HIGHEST_PROTOCOL)
            job = pool.apply_async(_fuse_file, (path,), callback=clean_up, error_callback=clean_up)
        except Exception:
            job = None

        # a task of a child that died, or of a terminated pool, never ends
        deadline = time.monotonic() + max(POOL_WAIT_MIN, coords * POOL_WAIT_PER_COORD)
        workers = set()
        while job is not None and not job.ready():
            check_abort()
            workers.update(pool._pool)
            if (get_pool() is not pool or pool._state != multiprocessing.pool.RUN or time.monotonic() > deadline
                    or any(worker.exitcode not in (None, 0) for worker in workers)):
                _given_up = pool, job
                break
            job.wait(0.05)
        if job is not None and job.ready():
            try:
                job.get()
                with open(path, 'rb') as file:
                    return pickle.load(file)
            except Exception:  # the task or the transfer failed
                pass
    finally:
        left.set()
        _remove_file(path)
    return fuse_parts(parts)


def _fuse_parts(parts: Sequence[BaseGeometry], closing: float) -> list[Polygon] | None:
    """Do the work of fuse_parts(); any exception is handled by the caller."""
    if len(parts) == 0:
        return []
    polys = polygon_parts(parts)
    if polys is None:
        return None
    if polys.size == 0:
        return []
    if not closing > 0:
        return None

    paths = prepare_paths(polys)
    if paths is None or pyclipr is None:
        return None

    has_area = bool(np.any(shapely.area(polys) > 0))

    clipper = pyclipr.Clipper()
    clipper.scaleFactor = SCALE
    clipper.addPaths(paths, pyclipr.Subject)
    united = clipper.execute(pyclipr.Union, pyclipr.FillRule.NonZero)
    if len(united) == 0:
        return None if has_area else []

    grown = pyclipr.ClipperOffset()
    grown.scaleFactor = SCALE
    grown.addPaths(united, pyclipr.JoinType.Miter, pyclipr.EndType.Polygon)
    expanded = grown.execute(closing)
    if len(expanded) == 0:
        return None

    shrunk = pyclipr.ClipperOffset()
    shrunk.scaleFactor = SCALE
    shrunk.addPaths(expanded, pyclipr.JoinType.Miter, pyclipr.EndType.Polygon)
    tree = shrunk.execute2(-closing)

    result = tree_to_polygons(tree)
    if len(result) == 0:
        return None if has_area else []
    # Clipper output is valid by construction (checked in the tests), no is_valid() pass here
    return result
