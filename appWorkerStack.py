
import logging
import os
import sys
import threading
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from PyQt6 import QtCore

# pydevd attaches only when FLATCAM_PYDEVD=1 (read once)
PYDEVD_ENABLED = os.environ.get('FLATCAM_PYDEVD') == '1'

_current = threading.local()                    # the handle of the task that a worker thread runs


def current_task():
    """The TaskHandle of the task that runs in this thread, None outside of a worker task."""
    return getattr(_current, 'handle', None)


def _adopt_task(handle):
    _current.handle = handle


class TaskThreadPool(ThreadPoolExecutor):
    """Thread pool for the parts of one job: its threads see the Stop request of the task that made the pool."""

    def __init__(self, max_workers):
        super().__init__(max_workers=max_workers, initializer=_adopt_task, initargs=(current_task(),))


@contextmanager
def gui_task(app):
    """
    One job of the GUI thread: it has its own Stop request, so it sees only a press made while it runs.
    A job inside another one, or inside a worker task, keeps the request that there is.
    """
    stack = getattr(app, 'workers', None)
    if current_task() is not None or not isinstance(stack, WorkerStack) or \
            QtCore.QThread.currentThread() != stack.thread():
        yield
        return
    handle = stack._make_handle(gui_task, (), WorkerStack.PRIORITY_NORMAL, False)
    _current.handle = handle
    try:
        yield
    finally:
        _current.handle = None
        stack._live.discard(handle)
        app.app_is_idle()       # the flag of the application can wait only for this job


class StopRequest:
    """
    The Stop request of one chain of GUI and worker steps (an import). It keeps a press from its start to close(),
    also when the flag of the application is cleared between 2 steps; a chain that starts later does not see it.
    Make it in the GUI thread. A worker task reads app.abort_flag instead.
    """

    def __init__(self, cleanup):
        self.pressed = False
        self._cleanup = cleanup
        cleanup.connect(self._press)

    def _press(self):
        self.pressed = True

    def close(self):
        if self._cleanup is not None:
            self._cleanup.disconnect(self._press)
            self._cleanup = None


def background_timeout_ms(value, default=None):
    """
    Turn a timeout setting (milliseconds) into the wait of TaskHandle.wait: None = no limit.
    0 = no limit (None). None = the default of the reader (itself ms or None). A negative or too large value
    raises ValueError with the text of the Tcl -timeout check.
    """
    if value is None:
        return default
    value = int(value)
    if not 0 <= value <= 2147483647:
        raise ValueError('Timeout must be between 0 and 2147483647 milliseconds')
    return value or None


def _task_name(fcn):
    """Name of a task for logs and messages: the qualified name without '.<locals>'. Never stringifies the callable."""
    try:
        name = getattr(fcn, '__qualname__', type(fcn).__name__)
    except Exception:
        name = type(fcn).__name__
    if not isinstance(name, str):
        name = type(fcn).__name__
    return name.replace('.<locals>', '')


class TaskHandle:
    """
    The handle of one task of the WorkerStack: its state, result and failure.
    Made by WorkerStack.submit() (or by add_task). Use done(), wait(), result() and exception().
    """

    def __init__(self, fcn, params, priority, report, stack):
        self.name = _task_name(fcn)
        self.exc_info = None            # sys.exc_info() of the failure, else None
        self.cancelled = False          # the user asked to stop this task
        self._fcn = fcn
        self._params = params
        self._priority = priority
        self._report = report
        self._stack = stack
        self._worker_name = None
        self._result = None
        self._exception = None
        self._event = threading.Event()

    def done(self):
        """True when the task ended, with a result or with a failure."""
        return self._event.is_set()

    def wait(self, timeout_ms=None):
        """
        Wait until the task ends. Return True when it ended, False on the timeout.
        In the GUI thread the events keep running (the GUI does not freeze); in other threads it blocks.
        """
        if self._event.is_set():
            return True
        timeout_s = None if timeout_ms is None else max(0, timeout_ms) / 1000
        if self._stack is None or QtCore.QThread.currentThread() != self._stack.thread():
            return self._event.wait(timeout_s)

        loop = QtCore.QEventLoop()
        timer = QtCore.QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)

        def on_finished(handle):
            if handle is self:
                loop.quit()

        self._stack.task_finished.connect(on_finished)
        try:
            if timeout_ms is not None:
                timer.start(max(0, timeout_ms))
            loop.exec()
        finally:
            timer.stop()
            self._stack.task_finished.disconnect(on_finished)
        return self._event.is_set()

    def result(self):
        """Return the value of the task. Raise the exception of the task if it failed, RuntimeError if not done."""
        if not self._event.is_set():
            raise RuntimeError('The task %s did not end yet' % self.name)
        if self._exception is not None:
            raise self._exception
        return self._result

    def exception(self):
        """The exception that ended the task, else None."""
        return self._exception


class _Worker(QtCore.QObject):
    """Runs the tasks it gets, one at a time, in its own QThread."""

    task_done = QtCore.pyqtSignal(object)           # the TaskHandle that ended
    worker_task_signal = QtCore.pyqtSignal(object)  # per-worker dispatch signal: a TaskHandle

    def __init__(self, stack, name):
        super().__init__()
        self.stack = stack
        self.name = name
        self.thread_ident = None
        self.pydevd_failed = False      # one debugger attempt per worker, also when it succeeds
        # connected here (a real slot follows moveToThread), so a task sent before the thread started is queued
        self.worker_task_signal.connect(self.do_worker_task)

    def allow_debug(self):
        """Allow debugging/breakpoints in this thread (PyCharm and PyDev)."""
        if PYDEVD_ENABLED and not self.pydevd_failed:
            self.pydevd_failed = True
            try:
                import pydevd
                pydevd.settrace(suspend=False, trace_only_current_thread=True)
            except ImportError:
                pass

    def run(self):
        self.thread_ident = threading.get_ident()
        if self.name:
            threading.current_thread().name = self.name
        self.allow_debug()

    @QtCore.pyqtSlot(object)
    def do_worker_task(self, handle):
        self.allow_debug()
        _current.handle = handle
        try:
            handle._result = handle._fcn(*handle._params)
        except Exception as e:
            handle._exception = e
            handle.exc_info = sys.exc_info()
            worker_name = self.name if isinstance(self.name, str) else 'unknown'
            if handle._report:
                # Persist before queued GUI delivery, which may never run during shutdown.
                logging.getLogger('base').exception(
                    "Unhandled exception in worker %s, task %s", worker_name, handle.name)
                try:
                    e.flatcam_task = handle.name
                except Exception:
                    pass   # read-only exception object: the message then has no task name
                self.stack.thread_exception.emit(e)
            else:
                logging.getLogger('base').debug(
                    "Task %s failed in worker %s", handle.name, worker_name, exc_info=True)
        except BaseException as e:
            # SystemExit, KeyboardInterrupt: kept for result(), then raised as before (never swallowed)
            handle._exception = e
            handle.exc_info = sys.exc_info()
            raise
        finally:
            # the caller reads result/exception; the function and its arguments (a closure over big objects) go
            handle._fcn = handle._params = None
            _current.handle = None
            handle._event.set()
            self.task_done.emit(handle)


class WorkerStack(QtCore.QObject):
    """
    Manages a pool of worker threads with a central task queue. Two ways to start a task:

        app.worker_task.emit({'fcn': my_func, 'params': [arg1], 'priority': 'normal'})   # fire and forget
        h = app.workers.submit(my_func, arg1, priority='normal')   # any thread; h.wait(ms), h.result()

    HIGH and NORMAL priority tasks wait in one FIFO queue (HIGH first). A task goes to a worker
    only when that worker is idle, so no task waits behind a long task of a busy worker while
    another worker is free.

    LOW priority tasks have BARRIER semantics: they are held in a
    deferred list and only dispatched when no high/normal task is queued or running.
    This guarantees finalization tasks (like plot_all) run after all regular work is done.

    Priority levels:
        'high'   (0)  - Queued before the normal tasks
        'normal' (5)  - Default. Given to the next idle worker
        'low'    (10) - Barrier: deferred until no high/normal task is queued or running
    """

    thread_exception = QtCore.pyqtSignal(object)
    task_finished = QtCore.pyqtSignal(object)       # a TaskHandle, delivered in the GUI thread
    _enqueue_requested = QtCore.pyqtSignal(object)  # submit() from another thread -> GUI thread

    SLOW_TASK_S = 60            # a task running longer gets one warning with its stack
    SLOW_CHECK_MS = 10000       # interval of the slow task check
    LOG_TASK_S = 2              # a task running longer than this gets a debug line at its end

    # Priority constants (lower number = higher priority)
    PRIORITY_HIGH = 0
    PRIORITY_NORMAL = 5
    PRIORITY_LOW = 10  # Barrier: deferred until all other tasks complete

    # Map string names to numeric values
    _PRIORITY_MAP = {
        'high': PRIORITY_HIGH,
        'normal': PRIORITY_NORMAL,
        'low': PRIORITY_LOW
    }

    def __init__(self, workers_number):
        super(WorkerStack, self).__init__()

        self.workers = []
        self.threads = []
        self.load = {}                              # {'worker_name': 1 if it runs a task else 0}
        self.worker_map = {}                        # 'worker_name' -> _Worker instance

        self._high_queue = deque()                  # HIGH handles waiting for an idle worker
        self._normal_queue = deque()                # NORMAL handles waiting for an idle worker
        self._deferred_tasks = []                   # LOW priority handles waiting for barrier
        self._low_running = set()                   # workers that run a LOW task now
        self._running = {}                          # worker_name -> [handle, start, warned]
        self._live = set()                          # handles that are made and not completed

        self._enqueue_requested.connect(self._enqueue, QtCore.Qt.ConnectionType.QueuedConnection)

        # Create workers crew
        for i in range(0, workers_number):
            worker = _Worker(self, 'Slogger-' + str(i))
            thread = QtCore.QThread()
            thread.setObjectName(worker.name)

            worker.moveToThread(thread)
            thread.started.connect(worker.run)
            worker.task_done.connect(self.on_task_completed)

            thread.start(QtCore.QThread.Priority.NormalPriority)

            self.workers.append(worker)
            self.threads.append(thread)
            self.load[worker.name] = 0
            self.worker_map[worker.name] = worker

        self._slow_timer = QtCore.QTimer(self)
        self._slow_timer.setInterval(self.SLOW_CHECK_MS)
        self._slow_timer.timeout.connect(self.check_slow_tasks)
        self._slow_timer.start()

    def _make_handle(self, fcn, params, priority, report):
        # Accept both string names and numeric values
        if isinstance(priority, str):
            priority = self._PRIORITY_MAP.get(priority, self.PRIORITY_NORMAL)
        handle = TaskHandle(fcn, list(params), priority, report, self)
        parent = current_task()
        handle.cancelled = parent is not None and parent.cancelled
        self._live.add(handle)
        return handle

    def submit(self, fcn, *params, priority='normal', report=True):
        """
        Start fcn(*params) in a worker and return its TaskHandle. Callable from any thread; the dispatch
        itself always happens in the GUI thread.

        :param priority: 'high', 'normal', 'low' (barrier) or numeric 0-10
        :param report: True: a failure is logged and emitted on thread_exception.
                       False: a failure is only kept in the handle (the caller shows it).

        A HIGH or NORMAL task must not submit a LOW task and wait on it: the LOW task waits for the HIGH and
        NORMAL tasks to end, so the two wait on each other (deadlock).
        """
        handle = self._make_handle(fcn, params, priority, report)
        # connected directly to app.worker_task too: the handle must be made in the thread that asks for the task
        if QtCore.QThread.currentThread() == self.thread():
            self._enqueue(handle)
        else:
            self._enqueue_requested.emit(handle)
        return handle

    def add_task(self, task):
        """
        Add a task for execution. It waits in the central queue until a worker is idle.

        HIGH tasks go before the queued NORMAL tasks. LOW tasks are deferred until no high/normal
        task is queued or running (barrier).

        :param task: dict with keys:
            'fcn'      - callable to execute (required)
            'params'   - list of arguments (required)
            'priority' - 'high', 'normal' (default), 'low', or numeric 0-10 (optional)
        """
        self.submit(task['fcn'], *task['params'], priority=task.get('priority', 'normal'))

    def _enqueue(self, handle):
        priority = handle._priority
        if priority >= self.PRIORITY_LOW:
            self._deferred_tasks.append(handle)
        elif priority <= self.PRIORITY_HIGH:
            self._high_queue.append(handle)
        else:
            self._normal_queue.append(handle)
        self._dispatch()

    def on_task_completed(self, handle):
        """Called via signal when a worker finishes its current task."""
        worker_name = handle._worker_name
        self.load[worker_name] -= 1
        self._live.discard(handle)
        self._low_running.discard(worker_name)
        info = self._running.pop(worker_name, None)
        if info is not None:
            elapsed = time.monotonic() - info[1]
            if elapsed > self.LOG_TASK_S:
                logging.getLogger('base').debug(
                    'Worker %s finished task %s after %.1f s', worker_name, info[0].name, elapsed)
        self.task_finished.emit(handle)
        self._dispatch()

    def mark_tasks(self, cancelled):
        """Set or remove the stop request of each task that is queued or runs now."""
        for handle in list(self._live):
            handle.cancelled = cancelled

    def cancelled_count(self):
        """The number of tasks with a stop request that did not end yet."""
        return sum(handle.cancelled for handle in list(self._live))

    def pending_count(self):
        """
        Return the number of tasks that are queued or run now, including the deferred low priority tasks.
        """
        return len(self._high_queue) + len(self._normal_queue) + sum(self.load.values()) + len(self._deferred_tasks)

    def _dispatch(self):
        """Give a queued task to each idle worker. The only path that starts a task (GUI thread)."""
        for worker_name in self.load:
            if self.load[worker_name]:
                continue
            low = False
            if self._high_queue:
                handle = self._high_queue.popleft()
            elif self._normal_queue:
                handle = self._normal_queue.popleft()
            elif self._deferred_tasks and len(self._low_running) == sum(self.load.values()):
                # the barrier: only LOW tasks run now
                handle = self._deferred_tasks.pop(0)
                low = True
            else:
                break
            self.load[worker_name] = 1
            handle._worker_name = worker_name
            self._running[worker_name] = [handle, time.monotonic(), False]
            if low:
                self._low_running.add(worker_name)
            self.worker_map[worker_name].worker_task_signal.emit(handle)

    def _stack_text(self, worker_name):
        frame = sys._current_frames().get(self.worker_map[worker_name].thread_ident)
        return ''.join(traceback.format_stack(frame)) if frame is not None else '  (no stack)\n'

    def check_slow_tasks(self):
        """Warn once per task that runs longer than SLOW_TASK_S (GUI thread timer)."""
        if not self._running:
            return
        now = time.monotonic()
        for worker_name, info in list(self._running.items()):
            if info[2] or now - info[1] <= self.SLOW_TASK_S:
                continue
            info[2] = True
            logging.getLogger('base').warning(
                'Slow task: worker %s, task %s, running %.1f s\n%s',
                worker_name, info[0].name, now - info[1], self._stack_text(worker_name))

    def __del__(self):
        self.quit()

    def quit(self, timeout_ms=3000):
        """Stop all worker threads within a shared timeout."""
        self._slow_timer.stop()
        for thread in self.threads:
            thread.requestInterruption()
            thread.quit()

        deadline = time.monotonic() + max(0, timeout_ms) / 1000
        for thread in self.threads:
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if thread.wait(remaining_ms) or not thread.isRunning():
                continue

            logging.getLogger('base').warning("Forcing worker thread shutdown after timeout.")
            thread.terminate()
            if not thread.wait(1000):
                logging.getLogger('base').error("Worker thread did not terminate after forced shutdown.")
