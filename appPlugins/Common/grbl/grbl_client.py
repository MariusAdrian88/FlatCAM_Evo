# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     10/16/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################
"""
The GRBL serial client of the GRBL Sender Plugin: 1 operation owns the port at
a time, every reply is classified, and an uncertain motion latches recovery.

GrblClient is an object of its own. The plugin makes it with GrblClient(self) and keeps it as self.grbl. The client
reaches the plugin only through self.host; GrblHost lists what the plugin must have.
"""

import math
import re
import time
import threading
from typing import Protocol

import serial
import serial.tools.list_ports

import gettext
import appTranslation as fcTranslate
import builtins

from appPlugins.Common.grbl.grbl_protocol import (
    parse_grbl_probe_output,
    parse_grbl_active_wcs,
    parse_grbl_offsets,
    parse_grbl_work_offset,
    grbl_reply_error,
    probe_timeout_s,
    grbl_report_scale,
    parse_grbl_setting,
    parse_grbl_status_state,
    parse_grbl_status_report,
    parse_grbl_ownership_claim,
    parse_grbl_modal,
    work_position,
    grbl_modes_confirmed,
    parse_grbl_identity,
    grbl_capabilities,
    GRBL_RX_BUFFER,
    GRBL_MAX_LINE,
)
from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
from appPlugins.Common.grbl.grbl_messages import code_text
from appPlugins.Common.levelling_interp import match_nearest_point

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


# the startup banner of the E-Cut USB adapter (appPlugins/Common/ecut); it is not a GRBL banner
ECUT_BANNER = "E-Cut host adapter 1.0 ['$' for help]"

# grblHAL NEWOPT RT-: the printable real-time commands are off, only the top-bit-set forms are read
GRBL_TOP_BIT_REALTIME = {b'?': b'\x80', b'~': b'\x81', b'!': b'\x82'}


def is_controller_banner(line):
    """True for a controller startup banner: a GRBL or grblHAL banner, or the E-Cut adapter banner."""
    text = (line or '').strip().lower()
    return text.startswith('grbl ') or text.startswith('grblhal ') or text.startswith('e-cut host adapter ')


def is_grblhal_banner(line):
    """True for the grblHAL startup banner. A grblHAL build at a higher compatibility level prints 'Grbl '."""
    return (line or '').strip().lower().startswith('grblhal ')


def is_native_jog_banner(line):
    """True for the banner of a controller with the $J jog command: GRBL 1.1 and grblHAL."""
    text = (line or '').strip()
    return is_grblhal_banner(text) or (text.startswith('Grbl 1.1') and len(text) > 8 and text[8].isalpha())


_GCODE_WORD_RE = re.compile(r'([A-Za-z])\s*([+-]?(?:\d+\.?\d*|\.\d+))')
_GCODE_COMMENT_RE = re.compile(r'\([^)]*\)')
# a home cycle command ($H, $HX, ...), not $HELP
# the longest time that a moving machine may take for 1 reply, on top of the limit of the caller (s)
MOTION_REPLY_LIMIT = 600.0
HOMING_LINE_RE = re.compile(r'\$H[XYZABCUVW]*', re.IGNORECASE)


# the console shows a controller reply on its own line: 'Answer:' tells it from the command
CONSOLE_ANSWER = 'Answer:             '

# the name of the idle status query operation (Sender._poll_idle_status); it is short, so a new
# operation waits for its end instead of a "busy" message
STATUS_POLL = 'status poll'
# the same query while the IO tab monitors the controller (read only, also in recovery)
IO_STATUS = 'IO status'
# the seconds between the status requests of the IO monitor
IO_STATUS_PERIOD = 0.5
# the operations of the status monitor: they are not operator operations for the action rules
MONITOR_OPS = (STATUS_POLL, IO_STATUS)


def spindle_state_of_line(line):
    """
    :param line: 1 G-code line that the controller accepted.
    :return: True if it starts the spindle (M3, M4), False if it stops it (M5, M2, M30),
        None if it does not change the spindle.
    """
    text = _code_of(line or '')
    if text.lstrip().startswith('$'):
        return None
    state = None
    for letter, value in _GCODE_WORD_RE.findall(text):
        if letter.upper() != 'M':
            continue
        try:
            code = float(value)
        except ValueError:
            continue
        if code in (3, 4):
            state = True
        elif code in (5, 2, 30):
            state = False
    return state


def is_tool_change_line(line):
    """
    :param line: 1 line of G-Code.
    :return: True for M6, including a block that also contains motion.
    """
    text = _code_of(line or '')
    if text.lstrip().startswith('$'):
        return False
    return M6_WORD_RE.search(text) is not None


def validate_stream_lines(lines, rx_size=GRBL_RX_BUFFER, max_line=GRBL_MAX_LINE):
    """
    :param lines:    list of str, no line ends.
    :param rx_size:  the receive buffer size of the controller.
    :param max_line: the longest line that the controller accepts, with the line end.
    :return: the index of the first line that is longer than min(rx_size, max_line)
        bytes (encoded, with the line end), or None if all lines fit.
    """
    limit = min(rx_size, max_line)
    for index, line in enumerate(lines):
        if len((line + '\n').encode('utf-8')) > limit:
            return index
    return None


def dwell_seconds(line):
    """
    :param line: 1 line of G-Code.
    :return: the P value of a G4 line (GRBL reads P as seconds), else 0.0.
    """
    text = _GCODE_COMMENT_RE.sub('', line or '').split(';')[0]
    words = _GCODE_WORD_RE.findall(text)
    if not any(letter.upper() == 'G' and float(value) == 4.0 for letter, value in words):
        return 0.0
    for letter, value in words:
        if letter.upper() == 'P':
            seconds = float(value)
            return seconds if math.isfinite(seconds) and seconds > 0.0 else 0.0
    return 0.0


class StepGate:
    """
    Single block: the stream writes a job line only after a release. `release()` runs on the GUI thread,
    `ready()` and `consume()` on the stream thread. `enabled` is set on the GUI thread; off, the gate lets
    every line go.
    """

    def __init__(self):
        self.mode = (True, 0)
        self._tokens = 0
        self._lock = threading.Lock()

    @property
    def enabled(self):
        return self.mode[0]

    @enabled.setter
    def enabled(self, enabled):
        with self._lock:
            was_enabled, revision = self.mode
            if enabled != was_enabled:
                self._tokens = 0
                self.mode = (enabled, revision + 1)

    def release(self):
        with self._lock:
            self._tokens += 1

    def reset(self):
        """Drop the presses of an ended stream: each stream starts without a token."""
        with self._lock:
            self._tokens = 0

    def ready(self):
        with self._lock:
            return self._tokens > 0

    def consume(self):
        with self._lock:
            if self._tokens > 0:
                self._tokens -= 1


def _code_of(line):
    return re.sub(r'\([^)]*\)', '', line).split(';')[0]


# the one M6 word rule: M6, M06, M6.0, M06.0 in any case; not M60, M61 or M6.1. A word starts at its letter,
# also after a number (T2M6, G1X2M6).
M6_WORD_RE = re.compile(r'M\s*\+?\s*(?:0\s*)*6(?:\s*\.(?:\s*0)*)?(?!\s*[0-9.])', re.IGNORECASE)


def _has_m6_word(line):
    return M6_WORD_RE.search(_code_of(line)) is not None


def _is_m0_only(line):
    return re.fullmatch(r'\s*(?:N\d+\s*)?M0{1,2}\s*', _code_of(line), re.IGNORECASE) is not None


def write_all(port, data):
    """
    Write `data` to the port. A port that took only a part of it is an error: the controller holds half a command.

    :raises serial.SerialException: on a partial write (and what the write of the port raises)
    """
    count = port.write(data)
    if isinstance(count, int) and count < len(data):
        raise serial.SerialException("Partial write: %d of %d bytes" % (count, len(data)))


def stream_lines(lines, write, readline, rx_size=GRBL_RX_BUFFER, max_line=GRBL_MAX_LINE, check_mode=False,
                 on_progress=None, on_line=None, poll_status=False, poll_interval=0.2,
                 on_status=None, clock=time.monotonic, stall_timeout=30.0,
                 status_request=b'?', write_control=None, tool_change_ack=False,
                 on_tool_change=None, tool_command=None, on_tool_command_done=None, reply_timeout=5.0,
                 step_gate=None, on_step_wait=None, host_tool_change=False, on_manual_tool_change=None,
                 spindle_command=None, error_reset=False, cancelled=None, ordered=0, write_spindle=None):
    """
    Send `lines` to GRBL with the character-counting protocol: a new line
    is written only while the bytes of the lines in flight (each line + '\\n')
    fit in the GRBL receive buffer. Each 'ok' or 'error:N' frees the oldest
    line. Runs in a worker thread; it reads no widgets, and it never touches
    a port: all I/O goes through `write` and `readline`.

    Without polling, the streamer does not see motion, so a long move can
    time out. The sender always passes poll_status=True.

    :param cancelled:    callable() -> True on Stop, even while the reply fence prevents polling.
    :param ordered:      the number of leading lines (a preparation) that are not character-counted: each must
        have its `ok` before the next line, also the first one behind them, is written.
    :param lines:        list of str, no line ends, no empty lines.
    :param write:        callable(data: bytes) -> 'ok', 'cancelled', 'port_error' or 'stale'.
        The streamer calls it for each job line and for each status request. On any status
        but 'ok', the streamer returns that status at once and writes nothing more.
    :param readline:     callable() -> bytes, 1 line (or a part of it, or b'' on a read timeout).
        An exception (serial.SerialException, OSError) gives 'port_error'.
    :param rx_size:      the receive buffer size of GRBL.
    :param max_line:     the longest line that the controller accepts, with the line end.
    :param check_mode:  True in $C mode: an error does not stop the stream, it is counted.
    :param on_progress:  callable(done, total), after each acknowledged line.
    :param on_line:      callable(text), for each job line written and each reply line read
        (not for the status request and not for status reports).
    :param poll_status:  True to send a status request every poll_interval s.
    :param on_status:    callable(text), for each status report line.
    :param clock:        callable() -> seconds (monotonic).
    :param stall_timeout: seconds without progress while lines are in flight -> 'timeout'.
        Only these events are progress: an 'ok' or 'error:N'; a status report with the
        state Run, Jog, Home, Hold, Door or Tool (also if the position is the same). A Check report is only
        link liveness.
        An Idle report is not progress.
        A G4 line gets dwell_seconds(line) more seconds, 1 time for that line: with
        poll_status=True when a status report shows Idle while the G4 is the oldest line
        in flight, else when the G4 becomes the oldest line in flight.
    :param reply_timeout: seconds without any line from the controller while lines are in flight
        -> 'timeout'. Only with poll_status=True (else a long move is silent).
    :param status_request: the byte written to request a status report ('?', or 0x80 on a grblHAL
        that reports RT-).
    :param write_control: callable(data: bytes) -> status, for the real-time bytes; by default `write`.
    :param write_spindle: like `write`, for manual spindle requests outside the program.
    :param tool_change_ack: True to acknowledge the grblHAL Tool state (a manual M6) with 0xA3.
        No job line is written while the state is Tool: the controller accepts no motion until
        the tool change is completed by a Cycle Start.
    :param on_tool_change: callable(), once after 0xA3 and the temporary stream's $G reply fence.
    :param on_manual_tool_change: callable(M6 line index), at the manual tool-change reply fence.
    :param tool_command: callable() -> a queued command, (command, guard) or None after the fence in Tool.
        A guarded write can return 'refused' without sending a command or expecting an acknowledgement.
        Temporary commands have separate acknowledgements; finish them before issuing Cycle Start.
    :param on_tool_command_done: callable(text), only after a successful touch-off/jog acknowledgement.
        A temporary command/fence error returns 'error' with 'tool_command' and 'last_text', without
        unblocking the caller's busy state before it latches recovery.
    :param step_gate:    a StepGate (single block, needs poll_status=True): a job line is written only when
        nothing is in flight, the line before is complete and the gate has a token. A line is complete when the
        `ok` of the internal sync line G4 P0 came (it is no job line: no progress, no on_line; after an
        M6 line it goes out when the tool change flow has ended). The wait is no stall.
    :param on_step_wait: callable(line index), 1 time per line, when the stream waits for a token.
    :param spindle_command: callable() -> a queued spindle-only command, (command, guard) or None. Sent in order by
        this reader, with normal receive-buffer accounting, but never counted as source progress. A write that the
        guard refuses sends nothing: `on_line` tells the operator and the job goes on.
    :param host_tool_change: True (not in check mode): an M6 line is not written. The stream waits until nothing
        is in flight and an Idle report came after the last acknowledgement (no stall), counts the M6 line and an
        M0-only line that follows it as done, and returns 'tool_change' with 'index' (the next line).
    :param error_reset: True on grblHAL, only used in check mode: after an error grblHAL refuses every G-code line
        until an empty line. 1 empty line follows each job line, so each line gets its own result.
    :return: dict: 'status' ('finished', 'tool_change', 'error', 'alarm', 'timeout', 'port_error',
        'cancelled', 'stale', 'line_too_long' or 'unexpected_reset'), 'done' (acknowledged lines),
        'errors' (list of (line index, reply text)), 'last_text' (the last reply line), 'command' (the text of a
        refused or too long spindle command: it is no line of the job),
        'in_flight' (lines written but not acknowledged) and, for 'line_too_long',
        'line_index'. 'unexpected_reset' means a Grbl banner was seen mid-stream (controller reset).
    """
    total = len(lines)
    # (line index, byte count, command text) of the lines written but not acknowledged. Index -1 is no line of
    # the job: a spindle command (its text) or an empty line (None)
    in_flight = []
    used = 0
    sent = 0
    done = 0
    errors = []
    buf = b''
    partial_until = None
    last_text = ''
    last_progress = clock()
    last_reply = last_progress   # the last time any data came from the controller
    last_position = None    # the position of the last status report
    dwell_index = None      # the line that got its dwell extension
    dwell_until = None
    next_poll = clock()
    tool_wait = False       # the controller waits in the Tool state (a manual M6)
    tool_index = None       # M6 barrier: acknowledgement plus completion status, never a timed bypass
    tool_acked = False
    tool_ready = False      # the $G marker and its ok fence off any early M6 reply
    tool_fence_marker = False
    tool_fence_deadline = None
    tool_status_requested = False
    idle_since_ack = True   # the latest report after the last acknowledgement is Idle
    sync_needed = False     # single block: the line is acknowledged, its G4 P0 sync line is not written yet
    sync_inflight = False   # single block: the G4 P0 sync line waits for its acknowledgement
    sync_index = None
    step_wait_key = None
    poll_pending = False
    poll_sent_at = None     # a lost status reply must not stop polling forever
    manual_command = None
    manual_deadline = None
    pending_spindle = None
    pending_guard = None    # the approval of pending_spindle, checked at its write
    reset_pending = False   # grblHAL check mode: the empty line that did not fit with its job line
    control = write if write_control is None else write_control
    state_unreadable = False    # check mode: no job line until a report shows Check again
    final_check_deadline = None
    final_check_confirmed = False
    final_check_empty = False

    def result(status, **extra):
        res = {'status': status, 'done': done, 'errors': errors, 'last_text': last_text,
               'in_flight': len(in_flight)}
        res.update(extra)
        return res

    def arm_dwell():
        # the extension of a G4 line: 1 time for that line
        nonlocal dwell_index, dwell_until
        if in_flight and in_flight[0][0] >= 0 and in_flight[0][0] != dwell_index:
            seconds = dwell_seconds(lines[in_flight[0][0]])
            if seconds > 0.0:
                dwell_index = in_flight[0][0]
                dwell_until = clock() + seconds + stall_timeout

    bad_index = validate_stream_lines(lines, rx_size, max_line)
    if bad_index is not None:
        return result('line_too_long', line_index=bad_index)

    while True:
        if cancelled is not None and cancelled():
            return result('cancelled')
        if (not buf and spindle_command is not None and not check_mode and not tool_wait and tool_index is None
                and manual_command is None and not sync_inflight and pending_spindle is None):
            pending_spindle = spindle_command()
            pending_guard = None
            if isinstance(pending_spindle, tuple):
                pending_spindle, pending_guard = pending_spindle
        if not buf and pending_spindle is not None:
            if validate_stream_lines([pending_spindle], rx_size, max_line) is not None:
                return result('error', command=pending_spindle, last_text='Spindle command is too long.')
            data = (pending_spindle + '\n').encode('utf-8')
            if used + len(data) <= rx_size:
                refusals = []   # the reason of the guard, for the operator

                def checked():
                    refusals.append(pending_guard())
                    return refusals[-1]

                try:
                    send = write if write_spindle is None else write_spindle
                    status = send(data, guard=checked) if pending_guard is not None else send(data)
                except (serial.SerialException, OSError):
                    return result('port_error')
                if status == 'refused':
                    if on_line is not None:
                        on_line(_('Not sent: %s. %s') % (pending_spindle, refusals[-1]))
                elif status != 'ok':
                    return result(status)
                else:
                    in_flight.append((-1, len(data), pending_spindle))
                    used += len(data)
                    if on_line is not None:
                        on_line(pending_spindle)
                pending_spindle = None
        if (not buf and done == total and not in_flight and tool_index is None and not tool_wait
                and manual_command is None and pending_spindle is None and not reset_pending):
            if state_unreadable:
                return result('error', last_text='The controller check state is unreadable.')
            if not check_mode:
                break
            if final_check_deadline is None:
                # Do not let the reset used to leave Check discard a separately queued contradiction.
                # Confirm Check after the last acknowledgement, then drain through an empty read.
                final_check_deadline = clock() + reply_timeout
                if poll_status:
                    try:
                        status = write(status_request)
                    except (serial.SerialException, OSError):
                        return result('port_error')
                    if status != 'ok':
                        return result(status)
                    poll_pending = True
                    poll_sent_at = clock()
                    next_poll = final_check_deadline
                else:
                    final_check_confirmed = True
            elif final_check_confirmed and final_check_empty:
                break
        if final_check_deadline is not None and clock() >= final_check_deadline:
            return result('timeout', last_text='The final check-mode confirmation did not complete.')
        # write while the next line fits; the Tool state of a manual M6 takes no motion
        while (not buf and not tool_wait and tool_index is None and manual_command is None
               and (sent < total or reset_pending) and pending_spindle is None):
            if reset_pending:
                # before the next job line: grblHAL refuses it if the line before had an error
                if used + 1 > rx_size:
                    break
                try:
                    status = write(b'\n')
                except (serial.SerialException, OSError):
                    return result('port_error')
                if status != 'ok':
                    return result(status)
                in_flight.append((-1, 1, None))
                used += 1
                reset_pending = False
                continue
            if state_unreadable:
                break
            if sync_inflight:
                break   # the `ok` of G4 P0 comes first: no line before it (also when single block is switched off)
            if sync_needed:
                # GRBL and grblHAL run the planner dry before a dwell, so the `ok` of G4 P0 proves that the
                # motion of the last line has ended (an Idle report after `ok` does not)
                if in_flight:
                    break
                try:
                    status = write(b'G4 P0\n')
                except (serial.SerialException, OSError):
                    return result('port_error')
                if status != 'ok':
                    return result(status)
                sync_needed = False
                sync_inflight = True
                last_progress = clock()
                break
            if 0 < sent <= ordered and in_flight:
                break
            if host_tool_change and not check_mode and _has_m6_word(lines[sent]):
                if in_flight or not idle_since_ack:
                    break   # a Run report is progress; Idle reports with a lost ok must time out
                done += 1
                if on_progress is not None:
                    on_progress(done, total)
                next_index = sent + 1
                if next_index < total and _is_m0_only(lines[next_index]):
                    done += 1
                    next_index += 1
                    if on_progress is not None:
                        on_progress(done, total)
                return result('tool_change', index=next_index)
            changing_tool = tool_change_ack and not check_mode and is_tool_change_line(lines[sent])
            if changing_tool and (in_flight or poll_pending):
                break  # retire every earlier acknowledgement before sending M6
            line = lines[sent]
            if host_tool_change and check_mode:
                # The host owns M6, not the controller parser. Validate every other word
                # and keep one reply per source row, including a bare M6.
                line = ' '.join(M6_WORD_RE.sub(' ', line).split()) or 'G4 P0'
            data = (line + '\n').encode('utf-8')
            # the empty line has its own `ok`: it takes 1 byte and 1 reply, and it is no line of the job
            reset = b'\n' if check_mode and error_reset else b''
            if used + len(data) > rx_size:
                break
            defer_reset = used + len(data) + len(reset) > rx_size
            if defer_reset:
                reset = b''
            # in Check mode the controller does not move and reports Check, never Idle: no gate
            enabled, revision = step_gate.mode if step_gate is not None else (False, 0)
            stepping = enabled and poll_status and not check_mode
            if stepping:
                if in_flight or sync_inflight:
                    break
                if not step_gate.ready():
                    last_progress = clock()     # waiting for the operator is no stall
                    # A rapid off/on can happen without the stream observing the disabled mode.
                    if step_wait_key != (sent, revision):
                        step_wait_key = (sent, revision)
                        if on_step_wait is not None:
                            on_step_wait(sent)
                    break
            try:
                status = write(data + reset)
            except (serial.SerialException, OSError):
                return result('port_error')
            if status != 'ok':
                return result(status)
            if stepping:
                step_gate.consume()
            in_flight.append((sent, len(data), None))
            used += len(data)
            if reset:
                in_flight.append((-1, len(reset), None))
                used += len(reset)
            reset_pending = defer_reset
            if on_line is not None:
                on_line(lines[sent])
            sent += 1
            if changing_tool:
                # grblHAL flushes its input buffer when the tool change is acknowledged: a line written
                # after the M6 would be dropped, so none is written until the tool change is done
                tool_index = sent - 1
                tool_acked = tool_status_requested = False
                tool_ready = tool_fence_marker = False
                tool_fence_deadline = None
                break
        if not poll_status:
            arm_dwell()

        if not buf and tool_wait and tool_change_ack and not tool_ready and tool_fence_deadline is None:
            try:
                status = control(b'\xa3')
            except (serial.SerialException, OSError):
                return result('port_error')
            if status != 'ok':
                return result(status)
            # $G is permitted in Tool. Its synchronous [GC:...] then ok establishes
            # reply ownership without assuming that an empty serial read drained M6.
            try:
                status = write(b'$G\n')
            except (serial.SerialException, OSError):
                return result('port_error', tool_command='$G')
            if status != 'ok':
                return result(status, tool_command='$G')
            tool_fence_deadline = clock() + stall_timeout
            if on_line is not None:
                on_line('$G')

        if (tool_wait and tool_ready and not buf and
                manual_command is None and tool_command is not None):
            manual_command = tool_command()
            if manual_command is not None:
                guard = None
                if isinstance(manual_command, tuple):
                    manual_command, guard = manual_command
                if validate_stream_lines([manual_command], rx_size, max_line) is not None:
                    return result('error', tool_command=manual_command, last_text='Tool change command is too long.')
                try:
                    data = (manual_command + '\n').encode('utf-8')
                    status = write(data, guard=guard) if guard is not None else write(data)
                except (serial.SerialException, OSError):
                    return result('port_error')
                if status == 'refused':
                    manual_command = None
                    continue
                if status != 'ok':
                    return result(status)
                manual_deadline = clock() + stall_timeout
                manual_limit = manual_deadline + MOTION_REPLY_LIMIT
                if on_line is not None:
                    on_line(manual_command)

        if (poll_status and poll_pending and poll_sent_at is not None and
                clock() - poll_sent_at > max(poll_interval * 5.0, 1.0)):
            # the status reply is lost: drop the request so polling and a queued M6 can resume
            poll_pending = False
            poll_sent_at = None
        # Don't solicit asynchronous parser-state reports while the $G fence is pending.
        if (not buf and poll_status and (not tool_change_ack or not poll_pending) and clock() >= next_poll and
                tool_fence_deadline is None):
            try:
                status = write(status_request)
            except (serial.SerialException, OSError):
                return result('port_error')
            if status != 'ok':
                return result(status)
            next_poll = clock() + poll_interval
            poll_pending = True
            poll_sent_at = clock()
            if tool_acked or tool_ready:
                tool_status_requested = True

        try:
            chunk = readline()
        except (serial.SerialException, OSError):
            return result('port_error')
        if final_check_deadline is not None:
            final_check_empty = not chunk
        if chunk:
            buf += chunk
            last_reply = clock()
        while b'\n' in buf:
            raw, buf = buf.split(b'\n', 1)
            text = raw.decode('utf-8', errors='replace').strip()
            if not text:
                continue
            if text.startswith('<'):
                poll_pending = False
                poll_sent_at = None
                if on_status is not None:
                    on_status(text)
                report = parse_grbl_status_report(text)
                idle_since_ack = report is not None and report['state'] == 'Idle'
                if report is None:
                    # a bad field: only the state word and an ownership claim still count
                    state = parse_grbl_status_state(text)
                    claim = parse_grbl_ownership_claim(text)
                    if check_mode and state is not None and state != 'Alarm' and not claim:
                        return result('error', last_text='Ambiguous controller status in check mode.')
                    if state is None:
                        if claim:
                            return result('error', last_text='External SD/MPG execution owns the controller.')
                        if check_mode and done == total and not in_flight:
                            return result('error', last_text='The controller check state is unreadable.')
                        state_unreadable = state_unreadable or (check_mode and poll_status)
                        continue
                    if state != 'Alarm' and not check_mode and not claim:
                        continue
                    report = {'state': state, 'substate': text.split('|')[0].partition(':')[2].rstrip('> '), **claim}
                state_unreadable = False
                position = report.get('mpos', report.get('wpos'))
                state = report['state']
                if state == 'Alarm':
                    # no ALARM line came: the last reply line (an `ok`) is not the cause
                    substate = report.get('substate')
                    last_text = 'ALARM:%s' % substate if substate else 'Alarm'
                    return result('alarm')
                if check_mode and state != 'Check':
                    # the controller left the check mode: the next line would move the machine
                    return result('error', last_text='The controller is not in check mode: %s.' % state)
                if check_mode and state == 'Check' and final_check_deadline is not None:
                    final_check_confirmed = True
                if report.get('mpg') or ',' in report.get('sd', '') or report.get('sd') == 'Pending':
                    return result('error', last_text='External SD/MPG execution owns the controller.')
                if state in ('Run', 'Jog', 'Home', 'Hold', 'Door', 'Tool'):
                    last_progress = clock()     # Check is link liveness, not command progress
                    if manual_deadline is not None and state in ('Run', 'Jog', 'Home'):
                        # a tool command that still moves the machine ($TPW) is not overdue
                        manual_deadline = min(max(manual_deadline, clock() + stall_timeout), manual_limit)
                elif state == 'Idle' and poll_status:
                    arm_dwell()
                if position is not None:
                    last_position = position
                if state == 'Tool':
                    # a manual M6 of grblHAL: no job line until the tool change is done, after the acknowledge
                    if not tool_wait:
                        tool_wait = True
                        if not tool_change_ack and on_tool_change is not None:
                            on_tool_change()
                elif (state == 'Idle' and not report.get('tool_pending') and
                      (tool_status_requested or not tool_change_ack)):
                    # a backend without a manual acknowledgement (ATC / E-Cut) clears on Idle alone
                    if tool_fence_deadline is not None:
                        return result('error', tool_command='$G',
                                      last_text='Tool change completed before the reply fence.')
                    tool_wait = False
                    if tool_acked:
                        tool_index = None
                        tool_ready = False
                continue
            last_text = text
            if on_line is not None:
                on_line(text)
            lowered = text.lower()
            if lowered.startswith('alarm:'):
                return result('alarm')
            if is_controller_banner(text):
                # An unexpected controller reset mid-stream: the banner discards all pending
                # replies and leaves Check mode. Stop writing job lines; the caller must recover.
                return result('unexpected_reset')
            if text.startswith('[GC:') and tool_fence_deadline is not None:
                if tool_fence_marker or re.fullmatch(r'\[GC:[^\[\]]+\]', text) is None:
                    return result('error', tool_command='$G', last_text='Ambiguous tool change reply fence.')
                tool_fence_marker = True
                continue
            if lowered == 'ok' or lowered.startswith('error:'):
                if tool_fence_deadline is not None:
                    if lowered.startswith('error:'):
                        return result('error', tool_command='$G')
                    if tool_fence_marker:
                        tool_fence_deadline = None
                        tool_ready = True
                        last_progress = clock()
                        if on_manual_tool_change is not None:
                            on_manual_tool_change(tool_index)
                        if on_tool_change is not None:
                            on_tool_change()
                        continue
                    if tool_acked or not in_flight or in_flight[0][0] != tool_index:
                        return result('error', tool_command='$G', last_text='Missing tool change reply fence marker.')
                    # Before [GC:...] only the original program M6 may retire.
                if manual_command is not None:
                    if lowered.startswith('error:'):
                        return result('error', tool_command=manual_command)
                    manual_command = None
                    manual_deadline = None
                    last_progress = clock()
                    if on_tool_command_done is not None:
                        on_tool_command_done(text)
                    continue
                if sync_inflight and not in_flight:
                    sync_inflight = False
                    last_progress = clock()
                    if lowered.startswith('error:'):
                        errors.append((sync_index, text))
                        return result('error')
                    continue
                if not in_flight:
                    if lowered.startswith('error:'):
                        # an error that belongs to no line of the job: the reply stream is out of step, the job stops
                        errors.append((done, text))
                        return result('error')
                    continue
                index, size, command = in_flight.pop(0)
                used -= size
                if index == -1:
                    last_progress = clock()
                    if lowered.startswith('error:'):
                        return result('error') if command is None else result('error', command=command)
                    continue
                done += 1
                idle_since_ack = False
                if step_gate is not None and step_gate.enabled and poll_status and not check_mode:
                    if sent < total:
                        # an M6 line too: nothing is written while the tool change flow runs, so its sync
                        # goes out after the flow ended (and covers a move back from the tool change position)
                        sync_needed = True
                        sync_index = index
                if index == tool_index:
                    tool_acked = True
                    if not poll_status:
                        return result('error', last_text='M6 requires status polling.')
                last_progress = clock()
                if dwell_index == index:
                    dwell_index = None
                    dwell_until = None
                if lowered.startswith('error:'):
                    errors.append((index, text))
                    if not check_mode:
                        return result('error')
                if on_progress is not None:
                    on_progress(done, total)

        if tool_fence_deadline is not None and clock() > tool_fence_deadline:
            return result('timeout', tool_command='$G', last_text='Tool change reply fence did not acknowledge.')
        # A partial reset or ownership report blocks writes and completion even after the last ok.
        if not buf:
            partial_until = None
        elif partial_until is None or b'\n' in chunk:
            partial_until = clock() + reply_timeout
        elif clock() >= partial_until:
            return result('timeout')
        if in_flight or tool_index is not None or tool_wait or sent < total:
            deadline = last_progress + stall_timeout
            if dwell_until is not None and dwell_until > deadline:
                deadline = dwell_until
            if clock() > deadline:
                return result('timeout')
            if poll_status and clock() > last_reply + reply_timeout:
                return result('timeout')
        if manual_deadline is not None and clock() > manual_deadline:
            return result('timeout', last_text='Tool change command did not acknowledge.')
    return result('finished')


def spindle_reported_off(gc_text):
    """
    :param gc_text: the reply of the '$G' command.
    :return: True only if the controller reports M5 as the only spindle mode. No report is not 'off'.
    """
    words = gc_text.replace('[GC:', '').replace(']', '').split()
    spindle = [float(match.group(2)) for match in _GCODE_WORD_RE.finditer(gc_text)
               if match.group(1).upper() == 'M' and 3.0 <= float(match.group(2)) < 6.0]
    return '[GC:' in gc_text and 'M5' in words and spindle == [5.0]


class _GrblProbeAbort(Exception):
    """
    Stops a GRBL probing run.

    status: 'error', 'timeout', 'cancelled', 'port_error', 'not_idle',
    'unknown_units', 'modes_not_confirmed', 'probe_failed' or 'probe_invalid'.
    """

    def __init__(self, command, text, status):
        super().__init__(status)
        self.command = command
        self.text = text
        self.status = status


class _GrblOperation:
    """
    1 operation that sends commands to GRBL and reads the replies. While it
    exists, it owns the serial port: no other operation can start.

    :param name:   short name for messages, for example 'probe' or 'jog'.
    :param motion: True if the operation can move the machine; it then needs
                   a machine that is not in recovery.
    """

    def __init__(self, name, motion=False):
        self.name = name
        self.motion = motion
        self.cancel = threading.Event()
        self.failed = False
        self.safety_generation = 0
        self.port = None
        # True while a home cycle command of this operation has no reply: a Stop must reset at once
        self.homing = False
        # the controller state that the prepared job depends on (a JobStart of the Sender), read again before the
        # first job line; None: the job sets its modes itself
        self.live_start = None
        self.job_inputs = None
        # stream: the count of stop requests at reservation, before preflight
        self.stops_before_stream = None
        # a hold or jog cancel kept a command or the first job line back
        self.held_write = False
        # why the guard of a write refused it: nothing was written, so it is no controller error
        self.guard_refused = None
        # the text for a Home or Check that the startup lines refused, if it has a specific reason
        self.startup_refusal = None


def list_serial_ports():
    """
    List the serial ports of the system. The ports are not opened, so this
    is fast and does not reset a board through DTR.

    :returns: a list of port names
    """
    return [port_info.device for port_info in serial.tools.list_ports.comports()]


class GrblHost(Protocol):
    """
    What GrblClient needs from the plugin that owns it. The client reads each member at the time of the use.
    The signals belong to the plugin, because only a QObject can have them; a worker thread can emit them.
    """
    app: object
    units: str
    grbl_port_closed_sig: object
    op_changed_sig: object
    console_line_sig: object
    spindle_state_sig: object
    reply_overdue_sig: object
    al_result_ready_sig: object
    edge_probe_result_sig: object

    def emit_sender_status(self, report, op): ...

    def service_stream_spindle(self, op) -> bool: ...

    def simulation_open(self) -> bool: ...


class GrblClient:
    def __init__(self, host: GrblHost):
        self.host = host
        self.app = host.app
        # True while the IO tab monitors the controller (set by the Sender, set_io_monitor)
        self._io_monitor_active = False
        # Counts the events that make a pending levelled Start request old (A8.3). It changes only
        # under _grbl_op_lock.
        self._start_seq = 0
        # $13 of GRBL: True (the status reports are in inches), False (mm) or None (not known)
        self._grbl_report_inches = None
        # the last work offset that the controller reported, or None
        self._last_wco = None
        self.grbl_probe_result = ''
        self.grbl_work_offset = (0.0, 0.0, 0.0)

        # serial session: 1 operation that reads GRBL replies at a time
        # not reentrant: _grbl_read_more_locked frees it for the read; GUI code runs after the lock is released
        self._grbl_op_lock = threading.Lock()
        # counts the requested hold, jog cancel, door and reset bytes: a command that waits for one is not written
        self._grbl_stop_requests = 0
        # A reset receive boundary must not overlap a blocking read from an old operation.
        self._grbl_receive_lock = threading.RLock()
        self._grbl_op = None
        # None, 'needs_reset' or 'needs_home'; motion is blocked until it is None again
        self._grbl_recovery = None
        # True if a disconnect waits for the running operation to stop
        self._grbl_close_pending = False
        self._grbl_connected = False
        self._grbl_connect_attempt = None
        self._grbl_safety_generation = 0
        self._grbl_rx_port = None
        self._grbl_rx_buffer = b''
        self._grbl_reply_pending = False
        # True after the user was told that an earlier command never got its reply
        self._grbl_stale_notified = False
        self._grbl_reset_pending = False
        # True from the first write of a stream until a confirmed completion or the reset banner:
        # GRBL can still hold lines (and their ok replies) of the stopped job
        self._grbl_stream_dirty = False
        # the state of the last report, its time and its safety generation (None: the present generation)
        self._controller_state = 'Idle'
        # no report yet: the default state is not evidence that the machine stands still
        self._controller_state_time = float('-inf')
        self._controller_state_generation = None
        # the continuous jog operation whose refusal the operator already saw
        self._grbl_jog_refused_op = None
        # the operation whose last line got an error reply, or None
        self._grbl_error_op = None
        # the newest status report that _grbl_prepare_locked() read, or None
        self._grbl_drained_status = None
        # set by a 'port_error' failure (worker thread); _grbl_release() closes the port
        self._grbl_port_lost = False
        # set when the lost port is closed: None, or 'job' (an operation was running) / 'idle'
        self._grbl_lost_close = None

        # grblHAL: its own banner was seen, and the answer of $I+ and what it allows
        self._grbl_grblhal = False
        self._grbl_identity = None
        self._grbl_caps = None
        # grblHAL NEWOPT RT-: write the top-bit-set real-time commands
        self._grbl_top_bit_realtime = False
        # text that blocks motion (an unsupported grblHAL configuration), or None
        self._grbl_motion_blocked = None
        # True while the controller waits in the Tool state for a manual M6
        self._grbl_tool_change_pending = False
        # True until the controller identity of the connect read is known
        self._grbl_identity_pending = False
        # A Check entered after $N verification, tied to this port and safety epoch.
        self._grbl_check_startup_verified = None
        self._grbl_tool_commands = []
        self._grbl_tool_command_busy = False
        # True while an MPG pendant has taken the input stream (grblHAL |MPG:1)
        self._grbl_mpg_owned = False
        self._grbl_sd_owned = False
        # True after an external owner released: it can have written $13, so the Sender reads it again
        self._grbl_units_stale = False

        self.grbl_ser_port = None
        # ports whose close() raised: they can still hold the device, so no new connection starts until they close
        # (a list: a second failed close must not forget the first; guarded by _grbl_op_lock)
        self._grbl_unclosed_ports = []
        # E-Cut ports that a worker closes now: no new connection starts until the close ended (_grbl_op_lock)
        self._grbl_closing_ports = []

    def _grbl_close_port(self, port=None, attempt=None, closed_text=None, wait=False):
        """
        Close the serial port now. Safe in a worker thread (the UI changes through a signal).

        :param closed_text: the status text after a good close (an E-Cut port closes in a worker: the text
            comes from there); a failed close shows its error instead.
        :param wait: close in this thread, also an E-Cut port: the process ends before a worker task runs.
        """
        with self._grbl_op_lock:
            if ((attempt is not None and self._grbl_connect_attempt is not attempt) or
                    (port is not None and self.grbl_ser_port is not port)):
                return False
            # a pending levelled Start request is old (we hold the lock: no helper call)
            self._start_seq += 1
            port = self.grbl_ser_port
            self.grbl_ser_port = None
            self._grbl_connected = False
            # the WCO and the report units belong to the session that ended
            self._last_wco = None
            self._grbl_report_inches = None
            self._grbl_connect_attempt = None
            self._grbl_close_pending = False
            self._grbl_port_lost = False
            if port is not None:
                self._grbl_rx_port = None
                self._grbl_rx_buffer = b''
                self._grbl_reply_pending = False
        if port is not None:
            ecut_port = callable(getattr(port, 'prepare_program', None))

            # a worker close must catch every error: nothing else reports it
            errors = (Exception,) if ecut_port else (serial.SerialException, OSError)

            def close_port():
                try:
                    port.close()
                except errors as err:
                    with self._grbl_op_lock:
                        self._grbl_unclosed_ports.append(port)
                    self.app.log.error("GrblClient._grbl_close_port() -> %s" % str(err))
                    self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("The port did not close"), str(err)))
                else:
                    if closed_text:
                        self.app.inform.emit("%s" % closed_text)
                finally:
                    with self._grbl_op_lock:
                        if port in self._grbl_closing_ports:
                            self._grbl_closing_ports.remove(port)

            if ecut_port and not wait and threading.current_thread() is threading.main_thread():
                # the E-Cut close joins the port worker and can block the GUI
                with self._grbl_op_lock:
                    self._grbl_closing_ports.append(port)
                self.app.worker_task.emit({'fcn': close_port, 'params': []})
            else:
                close_port()
        elif closed_text:
            self.app.inform.emit("%s" % closed_text)
        try:
            self.host.grbl_port_closed_sig.emit()
        except RuntimeError:
            pass  # a new project deleted the plugin: the port is closed and no UI is left to update
        return True

    def _grbl_disconnect(self):
        """
        Close the port. During an operation: stop the operation (feed hold if it
        can move the machine) and close the port when the operation releases it.
        """
        with self._grbl_op_lock:
            self._start_seq += 1
            self._grbl_safety_generation += 1
            self._grbl_reset_pending = False
            op = self._grbl_op
            if op is not None:
                op.cancel.set()
                if op.motion:
                    self._grbl_write_realtime_locked(b'!')
                    self._grbl_recovery = 'needs_reset'
                self._grbl_close_pending = True

        if op is not None:
            if op.name != STATUS_POLL:
                self.app.inform.emit('[WARNING_NOTCL] %s' % _("The port closes when the running operation stops."))
            return

        # the text comes after a good close (an E-Cut port closes in a worker); a failed close tells its error
        self._grbl_close_port(closed_text=_("Port disconnected."))

    def _grbl_force_close(self):
        """Close the port now, also during an operation (the application ends)."""
        with self._grbl_op_lock:
            self._start_seq += 1
            self._grbl_safety_generation += 1
            self._grbl_reset_pending = False
            op = self._grbl_op
            if op is not None:
                op.cancel.set()
                if op.motion:
                    self._grbl_write_realtime_locked(b'!')
                    self._grbl_recovery = 'needs_reset'
        self._grbl_close_port(wait=True)
        # an E-Cut close that still waits for its worker task (Disconnect just before): the process can end first
        with self._grbl_op_lock:
            closing = list(self._grbl_closing_ports)
        for port in closing:
            deadline = time.monotonic() + 5.0
            while True:
                try:
                    port.close()    # raises while the other close still joins the port worker
                    break
                except Exception as err:
                    if time.monotonic() > deadline:
                        self.app.log.error("GrblClient._grbl_force_close() -> %s" % str(err))
                        break
                    time.sleep(0.05)

    def _grbl_shutdown(self):
        """
        Stop immediately, then close. A positively idle native controller needs output-off commands,
        not a reset which could execute its resident startup blocks. Uncertain/active work still resets.
        """
        port = None
        sent = True
        with self._grbl_op_lock:
            # A recently reported Idle can predate an accepted line. Only the normal idle
            # exit may take a bounded status reading. Active work goes straight to the stop.
            check_idle = (self._grbl_port_ready() and self._controller_state == 'Idle'
                          and self._controller_state_generation == self._grbl_safety_generation
                          and time.monotonic() - self._controller_state_time <= 3.0
                          and (self._grbl_op is None or self._grbl_op.name in MONITOR_OPS)
                          and not self._grbl_stream_dirty and self._grbl_recovery is None
                          and not self._grbl_reset_pending and not self._grbl_reply_pending
                          and not self._grbl_mpg_owned and not self._grbl_sd_owned
                          and not callable(getattr(self.grbl_ser_port, 'prepare_program', None)))
            generation = self._grbl_safety_generation
        report = self._grbl_refresh_state() if check_idle else None
        with self._grbl_op_lock:
            op = self._grbl_op
            recovery = self._grbl_recovery
            moving = (op is not None and op.motion) or self._grbl_stream_dirty
            idle = (report is not None and report['state'] == 'Idle' and generation == self._grbl_safety_generation
                    and not moving and op is None
                    and recovery is None and not self._grbl_reset_pending and not self._grbl_reply_pending
                    and not self._grbl_mpg_owned and not self._grbl_sd_owned)
            # cancel before the stop bytes, in 1 locked section: the worker writes nothing after the reset
            self._start_seq += 1
            self._grbl_safety_generation += 1
            if op is not None:
                op.cancel.set()
            if self._grbl_port_ready():
                held = True if idle else self._grbl_write_physical_locked(b'!')
                # grblHAL may block G-code after a refused line; an empty line releases that error block.
                sent = self._grbl_write_physical_locked(b'\nM5\nM9\n' if idle else b'\x18') and held
                port = self.grbl_ser_port
            elif moving:
                sent = False        # no port took the stop of this motion
        # the worker ends before the port closes; a task that never started must not hang the quit (1 s)
        deadline = time.monotonic() + 1.0
        while op is not None and self._grbl_op is op and time.monotonic() < deadline:
            time.sleep(0.01)
        # the 2 bytes must leave the output buffer before the close; a dead port must not hang the quit (0.5 s)
        deadline = time.monotonic() + 0.5
        try:
            while port is not None and getattr(port, 'out_waiting', 0) and time.monotonic() < deadline:
                time.sleep(0.01)
            left = getattr(port, 'out_waiting', 0)
            if isinstance(left, int) and left:
                sent = False        # the reset did not leave the output buffer
        except (serial.SerialException, OSError) as err:
            sent = False
            self.app.log.error("GrblClient._grbl_shutdown() -> %s" % str(err))
        self._grbl_force_close()
        if not sent:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "Could not send the shutdown stop. Check the machine and spindle immediately."))
        with self._grbl_op_lock:
            # a stop that nothing confirmed stays known through a second shutdown and a reconnect: only the
            # startup banner and Home (or the reset that keeps the position) end it
            if recovery == 'needs_reset' or not sent:
                self._grbl_recovery = 'needs_reset'
            else:
                self._grbl_recovery = 'needs_home' if moving or recovery is not None else None
            self._grbl_stream_dirty = False
            self._grbl_reset_pending = False
            self._grbl_reply_pending = False

    def _grbl_port_ready(self):
        """:return: True only after an open port has completed the GRBL handshake."""
        port = self.grbl_ser_port
        return self._grbl_connected and port is not None and bool(getattr(port, 'is_open', False))

    def _grbl_recovery_text(self):
        if self._grbl_recovery == 'needs_reset':
            return _("GRBL needs recovery. Press Reset, then Home.")
        if callable(getattr(self.grbl_ser_port, 'reference_axes', None)):
            return _("The controller needs recovery. Press Home, or set the machine home of X, Y and Z "
                     "in the E-Cut settings.")
        return _("GRBL needs recovery. Press Home.")

    def _grbl_reserve(self, name, motion=False, allow_in_recovery=False, read_only=False):
        """
        Reserve the serial port for 1 operation. Call it in the GUI thread,
        before the worker task is scheduled.

        :param name:              short name of the operation.
        :param motion:            True if the operation can move the machine.
        :param allow_in_recovery: True only for the home cycle, which ends the recovery.
        :param read_only:         True for the status monitor (never with motion): it is allowed with a
            dirty stream and in recovery, and an external owner (MPG, SD) does not block it. It is
            refused without a message while a reset waits for its banner.
        :return: a _GrblOperation, or None (the user was told why).
        """
        if self.host.simulation_open():
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Close the simulation first."))
            return None
        if not self._grbl_port_ready() or self._grbl_close_pending:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Not connected to a GRBL controller."))
            return None

        # the idle status query takes milliseconds (its answer time limit is 0.5 s)
        with self._grbl_op_lock:
            busy = self._grbl_op
        if name not in MONITOR_OPS and busy is not None and busy.name in MONITOR_OPS:
            deadline = time.monotonic() + 0.7
            while self._grbl_op is busy and time.monotonic() < deadline:
                time.sleep(0.005)

        if motion and self._grbl_op is None and self._grbl_reported_busy(name):
            # the report can be up to 1.5 s old: ask the controller before a refusal
            self._grbl_refresh_state()

        with self._grbl_op_lock:
            if self._grbl_op is not None:
                if not read_only:
                    self.app.inform.emit('[WARNING_NOTCL] %s: %s. %s' % (
                        _("GRBL is busy"), self._grbl_op.name, _("Wait, or press Stop.")))
                return None
            if read_only:
                if self._grbl_reset_pending:
                    return None
                op = _GrblOperation(name, False)
                op.safety_generation = self._grbl_safety_generation
                op.port = self.grbl_ser_port
                self._grbl_op = op
                return op
            if self._grbl_stream_dirty and not (name in ('home', 'reset') and allow_in_recovery):
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "GRBL can still have lines of the stopped job. Press Reset, then Home."))
                return None
            if motion and self._grbl_recovery is not None and not (
                    allow_in_recovery and (self._grbl_recovery == 'needs_home' or (
                        name == 'home' and self._grbl_recovery == 'needs_reset' and self._grbl_reset_pending))):
                self.app.inform.emit('[ERROR_NOTCL] %s' % self._grbl_recovery_text())
                return None
            # an unsupported controller configuration (for example more than the X, Y and Z axes) takes no motion
            blocked = self._grbl_motion_blocked
            if motion and blocked:
                self.app.inform.emit('[ERROR_NOTCL] %s' % blocked)
                return None
            if motion and self._grbl_identity_pending and not (name == 'home' and allow_in_recovery):
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "Controller discovery is incomplete. Wait, or reconnect after the external job finishes."))
                return None
            # a pendant that has taken the input stream would run our motion under its own control
            if motion and self._grbl_mpg_owned:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "The MPG pendant has control of the input stream. Release it in the pendant."))
                return None
            if motion and self._grbl_sd_owned:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "An SD job owns the controller. Finish or stop it at its source before sending motion."))
                return None
            # a report from before a reset, a stop or a failure (an older safety generation) is not the present state
            # (GRBL queues a step jog in the Jog state: the state of the last report of a jog that ended is old for a
            # moment. A continuous jog needs Idle: it ends with a cancel that would also cut the step jog in flight)
            if motion and self._grbl_reported_busy(name):
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("The controller is busy. Wait, or press Stop."))
                return None
            if name == 'probe' and (self._grbl_caps or {}).get('probe') is False:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("The controller has no probe input. Probing is unavailable."))
                return None
            op = _GrblOperation(name, motion)
            if name == 'stream':
                op.stops_before_stream = self._grbl_stop_requests
            op.safety_generation = self._grbl_safety_generation
            op.port = self.grbl_ser_port
            self._grbl_op = op
        if name not in MONITOR_OPS:
            self.host.op_changed_sig.emit()
        return op

    def _grbl_reported_busy(self, name):
        """:return: True if the last report (of this safety generation) says that the machine is busy for `name`."""
        busy_states = ('Run', 'Home', 'Tool') if name == 'jog' else ('Run', 'Jog', 'Home', 'Tool')
        return self._controller_state in busy_states and self._controller_state_generation in (
            None, self._grbl_safety_generation)

    def _grbl_refresh_state(self):
        """
        Ask the controller for its state now and wait for the answer (GUI thread, 0.7 s maximum; no operation holds
        the port and the lock is free). The query runs in its own thread: a report that is read on this thread would
        run the GUI slots under the lock. Without a valid answer the state of the last report stays.

        :return: the parsed status report of the answer (it has the substate), or None without a valid answer.
        """
        answer = []

        def task(op):
            answer.append(self._grbl_query_status(op, timeout=0.5, observe=True))

        def wait_monitor():
            deadline = time.monotonic() + 0.7
            while (op := self._grbl_op) is not None and op.name in MONITOR_OPS and time.monotonic() < deadline:
                time.sleep(0.005)

        wait_monitor()
        generation = self._grbl_safety_generation
        if self._grbl_op is not None or not self._grbl_start_op(STATUS_POLL, task, own_thread=True, read_only=True):
            return
        wait_monitor()
        state = parse_grbl_status_state(answer[0]) if answer else None
        if state is not None and generation == self._grbl_safety_generation:
            self._controller_state = state
            self._controller_state_time = time.monotonic()
            self._controller_state_generation = generation
            return parse_grbl_status_report(answer[0])

    def _grbl_release(self, op):
        """Free the serial port after the operation `op` ended; close it if a disconnect waits."""
        close_now = False
        lost = None
        with self._grbl_op_lock:
            if self._grbl_op is op:
                self._grbl_op = None
                close_now = self._grbl_close_pending
            if self._grbl_port_lost:
                # a flag of an old port is cleared without a close
                self._grbl_port_lost = False
                if self.grbl_ser_port is op.port:
                    lost = op.port
                    self._grbl_lost_close = 'idle' if op.name in MONITOR_OPS else 'job'
        if op.name not in MONITOR_OPS:
            self.host.op_changed_sig.emit()
        if close_now:
            self._grbl_close_port()
        if lost is not None:
            self._grbl_close_port(port=lost)
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Connection lost."))

    def _grbl_start_op(self, name, fn, motion=False, allow_in_recovery=False, own_thread=False,
                       read_only=False):
        """
        Reserve the port now (GUI thread) and run fn(op) in a worker thread.
        The port is released when fn ends, also after an exception.

        :param own_thread: True: a new thread, not the app worker pool. A short operation then never
            waits in the queue behind a long job while it holds the port.
        :return: True if the worker task was scheduled.
        """
        op = self._grbl_reserve(name, motion=motion, allow_in_recovery=allow_in_recovery, read_only=read_only)
        if op is None:
            return False

        def worker_task():
            try:
                result = fn(op)
                if motion and not allow_in_recovery and result is not False:
                    self._grbl_wait_idle(op)
            except (serial.SerialException, OSError) as err:
                with self._grbl_op_lock:
                    self._grbl_failure_locked(op, 'port_error')
                self.app.log.error("GrblClient._grbl_start_op(%s) -> %s" % (name, str(err)))
                self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("The serial port failed"), str(err)))
            finally:
                self._grbl_release(op)

        if own_thread:
            threading.Thread(target=worker_task, name='GrblSender-' + name, daemon=True).start()
        else:
            self.app.worker_task.emit({'fcn': worker_task, 'params': []})
        return True

    def _grbl_active_locked(self, op, port=None):
        """The caller holds the operation lock; a cancelled reply is never success."""
        if self._grbl_op is op and not op.cancel.is_set() and (
                not self._grbl_port_ready() or self.grbl_ser_port is not op.port):
            self._grbl_failure_locked(op, 'port_error')
        return (self._grbl_op is op and not op.cancel.is_set() and not op.failed
                and self._grbl_port_ready() and self.grbl_ser_port is op.port
                and (port is None or self.grbl_ser_port is port))

    def _grbl_failure_locked(self, op, status, text='', observe=False):
        """
        Latch alarm/uncertain motion before attempting hold. Caller holds the lock.

        :param observe: True for the status monitor: an Alarm status report (`<Alarm...>`) while a
            recovery is already set is known, so it changes neither the recovery nor the safety
            generation. An `ALARM:n` line, a new Alarm without a recovery, a reset banner and a port
            failure are handled as always.
        """
        if op is not None and (self._grbl_op is not op or op.cancel.is_set() or op.failed):
            return
        discovering = ((status == 'handshake' or
                        (op is not None and op.name in ('units', 'home') and self._grbl_identity_pending)) and
                       not self._grbl_stream_dirty and not self._grbl_reset_pending)
        if discovering and self._grbl_recovery is None and any(
                parse_grbl_status_state(line) == 'Alarm' for line in (text or '').splitlines()):
            # A stationary startup Alarm is discoverable, not proof of an interrupted move.
            self._grbl_recovery = 'needs_home'
        known_alarm_state = (observe and self._grbl_recovery is not None) or discovering
        alarm = any(line.lstrip().lower().startswith('alarm:')
                    or (not known_alarm_state and parse_grbl_status_state(line) == 'Alarm')
                    for line in (text or '').splitlines())
        unexpected_reset = status != 'handshake' and any(
            is_controller_banner(line) for line in (text or '').splitlines())
        uncertain = status in ('timeout', 'port_error', 'probe_invalid', 'reply_conflict')
        if status == 'port_error':
            self._grbl_port_lost = True
        if alarm or unexpected_reset or status == 'probe_failed' or (uncertain and (op is None or op.motion)):
            self._grbl_recovery = 'needs_reset'
            self._grbl_reset_pending = False
            self._grbl_safety_generation += 1
            if op is not None:
                op.failed = True
            if (uncertain or unexpected_reset) and not alarm:
                if op is None or self.grbl_ser_port is op.port:
                    self._grbl_write_realtime_locked(b'!')
                else:
                    # Never send the old operation's hold to a replacement controller.
                    try:
                        op.port.write(self._grbl_realtime_byte(b'!'))
                    except (serial.SerialException, OSError) as err:
                        self.app.log.error("GrblClient._grbl_failure_locked() -> %s" % str(err))

    def _grbl_readline(self, op, port):
        """One reader across the reset boundary; never acquire the operation lock here."""
        with self._grbl_receive_lock:
            if (op.cancel.is_set() or op.safety_generation != self._grbl_safety_generation or
                    op.port is not port or self.grbl_ser_port is not port):
                return b''
            # pyserial's readline restarts its timeout for every byte. Take one bounded
            # chunk instead; the caller buffers partial lines and checks the epoch again.
            if isinstance(port, serial.serialutil.SerialBase):
                return port.read(max(1, min(port.in_waiting, 1024)))
            return port.readline()

    def _grbl_read_more_locked(self, op, port):
        """
        Buffer 1 more readline() of `port`; the operation lock is free during the read.
        The caller holds the lock and must treat everything it checked before as stale.

        :return: None if the data was buffered, else 'port_error' or 'cancelled'.
        """
        error = None
        chunk = b''
        self._grbl_op_lock.release()
        try:
            try:
                chunk = self._grbl_readline(op, port)
            except (serial.SerialException, OSError) as err:
                error = err
            if not chunk:
                time.sleep(0.01)
        finally:
            self._grbl_op_lock.acquire()
        if error is not None:
            self.app.log.error("GrblClient._grbl_read_more_locked() -> %s" % str(error))
            self._grbl_failure_locked(op, 'port_error')
            return 'port_error'
        if not self._grbl_active_locked(op, port):
            return 'cancelled'
        self._grbl_rx_buffer += chunk or b''
        return None

    def _grbl_drain_reply_locked(self, op, line):
        """Consume stale replies, but never let a late error contradict this operation's ok."""
        reply = line.strip().lower()
        if reply.startswith('error:') and not self._grbl_reply_pending and op.__dict__.get('transaction_acknowledged'):
            self._grbl_error_op = op
            self._grbl_failure_locked(op, 'reply_conflict')
            op.failed = True
            return False
        if reply == 'ok' or reply.startswith('error:'):
            self._grbl_reply_pending = False
        return True

    def _grbl_prepare_locked(self, op, port, observe=False):
        """
        Classify buffered async data before writing; old ok is not a new acknowledgement.

        A partial line is read to its end (up to 0.5 s) before it is classified. A reply that is
        still pending from an earlier command gets 1 s to arrive; it is consumed, never reused.
        A long read gives the lock away every 10 ms, as _grbl_read_more_locked does.

        :param observe: True for the status monitor: a known Alarm report is not a new alarm (see
            _grbl_failure_locked), and a reply that is still pending does not stop the status request
            (a real-time byte). The pending flag stays set until its ok/error is consumed.
        """
        if self._grbl_rx_port is not port:
            self._grbl_rx_port = port
            self._grbl_rx_buffer = b''
            self._grbl_reply_pending = False
        partial_until = pending_until = None
        bytes_left = 65536
        while True:
            try:
                # socket:// reports readability (0/1), not the number of queued bytes: limit the bytes and
                # the time, not the reads. Refuse the write if the peer never goes quiet or makes no progress.
                quiet_until = time.monotonic() + 0.5
                yield_at = time.monotonic() + 0.01
                while (waiting := port.in_waiting):
                    if waiting > bytes_left or time.monotonic() >= quiet_until:
                        self._grbl_failure_locked(op, 'timeout')
                        return '', 'timeout'
                    chunk = port.read(waiting)
                    if not chunk:
                        self._grbl_failure_locked(op, 'timeout')
                        return '', 'timeout'
                    self._grbl_rx_buffer += chunk
                    bytes_left -= len(chunk)
                    if time.monotonic() >= yield_at:
                        # Hold, Stop and E-Stop need this lock: a real-time byte never waits for the read
                        self._grbl_op_lock.release()
                        try:
                            time.sleep(0.001)
                        finally:
                            self._grbl_op_lock.acquire()
                        if not self._grbl_active_locked(op, port):
                            return '', 'cancelled'
                        yield_at = time.monotonic() + 0.01
            except (serial.SerialException, OSError) as err:
                self.app.log.error("GrblClient._grbl_prepare_locked() -> %s" % str(err))
                self._grbl_failure_locked(op, 'port_error')
                return '', 'port_error'
            lines = self._grbl_rx_buffer.split(b'\n')
            self._grbl_rx_buffer = lines.pop()
            text = '\n'.join(line.decode('utf-8', errors='replace').strip() for line in lines)
            self._grbl_report_jog_refusal(op, text)
            # a drained status report is a report: ownership and the GUI know it before any write guard runs
            for line in text.split('\n'):
                if line.startswith('<'):
                    self._grbl_publish_status(line, op)
                    # A malformed newer report must not leave an earlier Check or Idle in force.
                    self._grbl_drained_status = line
                    if op.__dict__.get('require_check'):
                        report = parse_grbl_status_report(line)
                        if not report or report['state'] != 'Check':
                            self._grbl_abort_stream_locked(op, 'error', text)
                            return text, 'error'
            self._grbl_failure_locked(op, 'error', text, observe=observe)
            if op.failed:
                return text, 'error'
            for line in text.splitlines():
                if not self._grbl_drain_reply_locked(op, line):
                    return text, 'error'
            if op.motion and any(line.strip().startswith('[PRB:') for line in text.splitlines()):
                self._grbl_failure_locked(op, 'probe_invalid')
                return text, 'error'
            if self._grbl_rx_buffer:
                # A line is still arriving: wait for its end before it is classified.
                if partial_until is None:
                    partial_until = time.monotonic() + 0.5
                elif time.monotonic() >= partial_until:
                    self._grbl_failure_locked(op, 'probe_invalid')
                    return text, 'error'
            else:
                partial_until = None
                if observe or not self._grbl_reply_pending:
                    return '', None
                if self._grbl_stale_notified:
                    self._grbl_failure_locked(op, 'timeout')
                    return text, 'timeout'
                if pending_until is None:
                    pending_until = time.monotonic() + 1.0
                elif time.monotonic() >= pending_until:
                    self._grbl_stale_notified = True
                    self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                        "GRBL did not answer an earlier command. Press Reset, then Home."))
                    self._grbl_failure_locked(op, 'timeout')
                    return text, 'timeout'
            status = self._grbl_read_more_locked(op, port)
            if status is not None:
                return text, status

    def _grbl_wait_idle(self, op):
        """
        Keep motion ownership while the controller reports a busy state; acceptance is not completion.
        There is no overall deadline: a long move, a feed hold or an open door ends with Stop, Idle
        or a failure. An unanswered status query already latches a timeout.
        """
        while True:
            with self._grbl_op_lock:
                if not self._grbl_active_locked(op):
                    return False
            if op.name == 'stream':
                op.guard_refused = None
                if not self.host.service_stream_spindle(op):
                    if op.guard_refused is None:
                        with self._grbl_op_lock:
                            self._grbl_failure_locked(op, 'error')
                        return False
                    # nothing was written: the approval of the spindle command ended
                    self.app.inform.emit('[ERROR_NOTCL] %s' % op.guard_refused)
            state = parse_grbl_status_state(self._grbl_query_status(op))
            with self._grbl_op_lock:
                if not self._grbl_active_locked(op):
                    return False
                # a typed command or a macro can turn the check mode on ($C): nothing moves there
                if state == 'Idle' or (state == 'Check' and op.name in ('command', 'macro')):
                    return True
                # Tool (grblHAL M6) waits for the operator's cycle start, as Hold and Door do; Stop ends any wait
                if state not in ('Run', 'Jog', 'Hold', 'Door', 'Home', 'Tool'):
                    self._grbl_failure_locked(op, 'probe_invalid')
                    return False
            time.sleep(0.05)

    def _grbl_realtime_byte(self, data):
        """
        The real-time command byte to write: the printable form, or its top-bit-set form on a grblHAL
        that reported RT- (its printable real-time commands are off).

        :param data: b'?', b'!' or b'~' (another byte is returned unchanged).
        :return: bytes
        """
        if self._grbl_top_bit_realtime:
            return GRBL_TOP_BIT_REALTIME.get(data, data)
        return data

    def _grbl_write_realtime_locked(self, data):
        """
        Write a GRBL real-time command (1 byte, no newline, no reply read).
        The caller must hold self._grbl_op_lock.

        :return: True if the byte was written.
        """
        if data in (b'!', b'\x85', b'\x84', b'\x18'):
            self._grbl_stop_requests += 1
        if self.host.simulation_open() or not self._grbl_port_ready():
            return False
        return self._grbl_write_physical_locked(data)

    def _grbl_write_physical_locked(self, data):
        """The caller checked the port. Only shutdown may bypass the simulation guard."""
        try:
            write_all(self.grbl_ser_port, self._grbl_realtime_byte(data))
        except (serial.SerialException, OSError) as err:
            self.app.log.error("GrblClient._grbl_write_realtime_locked() -> %s" % str(err))
            return False
        return True

    def _grbl_report_jog_refusal(self, op, text):
        """Show why the controller refused the continuous jog of `op`: 'error:N' (+ [MSG:]) in `text`. Once."""
        if op.name != 'continuous jog' or self._grbl_jog_refused_op is op or op.failed:
            return
        lines = [line.strip() for line in text.splitlines()]
        error = next((line for line in lines if line.lower().startswith('error:')), None)
        if error is None:
            return
        self._grbl_jog_refused_op = op
        message = next((line[5:].rstrip(']') for line in lines if line.startswith('[MSG:')), None)
        reason = message or code_text(grbl_reply_error(error), self._grbl_grblhal) or error
        self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Jog failed"), reason))

    def _grbl_publish_status(self, line, op):
        """
        The 1 delivery of a status report to the GUI (the signal of the Sender), for every reader
        that holds the port: the stream, the status queries and the transactions.
        The ownership of the input stream (MPG, SD) is updated at once, in the reader.

        :return: the parsed report, or None if `line` is not a valid report.
        """
        report = parse_grbl_status_report(line)
        if report is not None:
            self._grbl_update_ownership(report)
            self.host.emit_sender_status(report, op)
        else:
            self._grbl_claim_ownership(line)
        return report

    def _grbl_claim_ownership(self, line):
        """A report that cannot be parsed can set an external owner, it never releases one."""
        claim = parse_grbl_ownership_claim(line)
        if 'mpg' in claim:
            self._grbl_mpg_owned = True
        if 'sd' in claim:
            self._grbl_sd_owned = True
        if self._grbl_mpg_owned or self._grbl_sd_owned:
            self._grbl_check_startup_verified = None

    def _grbl_transact(self, op, command, timeout=10.0, echo=True, guard=None):
        """
        Send 1 line to GRBL for the operation `op`, and read the reply until
        'ok', 'error:N' or 'ALARM:N', the time limit, a stop of `op`, or a port error.

        Cancellation and operation identity are checked before writes and after
        reads under the Stop lock. Buffered asynchronous alarms are classified,
        and residual acknowledgements are consumed before the next write.
        The read uses the port that was written to, never a replacement port.

        While the IO monitor is active, the read loop sends the status request every
        IO_STATUS_PERIOD s and publishes each status report. A status report is not the reply,
        it does not clear the pending acknowledgement.

        A motion operation (with `timeout` over 1 s) sends the status request too, because the controller
        answers some lines only when the machine is done. The dwell of a G4 line is added to `timeout`.
        Run, Jog and Home reports move the limit on, up to MOTION_REPLY_LIMIT more. Hold, Door and Tool
        wait for the operator and have no limit. A limit that ends while the machine still moves stops it
        (reply_overdue_sig).

        :param guard: callable() run under the operation lock after the buffer preparation and just
            before the write. It may raise, or return a reason (str): nothing is written then and the
            result is (reason, 'error').
        :return: (text, status). text: the decoded reply lines joined by '\\n'.
            status: 'ok', 'error', 'timeout', 'cancelled' or 'port_error'.
        """
        cmd = command.strip()
        stops = self._grbl_stop_requests     # before the startup check, which is a part of this command
        if not callable(getattr(op.port, 'prepare_program', None)):
            system = self._grbl_startup_command(cmd)
            # Stock GRBL reads the slot with read_float, including signed and fractional indices.
            startup_write = re.fullmatch(r'\$N[+\-.\d]+=(.*)', system)
            if startup_write is not None and not self._grbl_benign_startup(startup_write[1]):
                return _("Startup writes execute during validation. Only benign modal startup blocks are allowed."), 'error'
            if startup_write is not None:
                op.startup_verified = None
                self._grbl_check_startup_verified = None
            if system == '$C' or HOMING_LINE_RE.fullmatch(system):
                op.startup_refused = False
                op.startup_refusal = None
                # In Check, $C leaves it: GRBL resets, and the spindle stops before the startup lines run.
                if not self._grbl_verify_startup(op, spindle_runs=system != '$C' or self._controller_state != 'Check'):
                    if op.cancel.is_set():
                        return '', 'cancelled'
                    op.startup_refused = True
                    reason = op.startup_refusal or _(
                        "Startup blocks are unsafe or could not be verified. No Home or Check command was sent.")
                    return reason, 'error'
        if (self._grbl_caps or {}).get('probe') is False and re.search(
                r'G\s*38\.[2345](?!\d)', cmd, re.IGNORECASE):
            return _("The controller has no probe input. Probing is unavailable."), 'error'
        # grblHAL protocol.c "Block if error is active": after an error it refuses each G-code line until an empty line
        # or a $ line. A new operation starts clean; the lines that follow in the failed operation stay refused.
        failed_op = self._grbl_error_op
        if cmd and failed_op is not None and failed_op is not op:
            # a controller in Hold takes no line: the mark stays for the next line
            held = self._controller_state in ('Hold', 'Door', 'Tool')
            if cmd and not cmd.startswith('$') and self._grbl_grblhal and not held:
                text, status = self._grbl_transact(op, '', timeout=min(timeout, 5.0), echo=False)
                if status != 'ok':
                    return text, status
            if not held or cmd.startswith('$'):
                self._grbl_error_op = None
        with self._grbl_op_lock:
            if not self._grbl_active_locked(op) or self._grbl_reset_pending:
                return '', 'cancelled'
            port = self.grbl_ser_port
            text, status = self._grbl_prepare_locked(op, port)
            if status is not None:
                return text, status
            if (op.motion and (self._grbl_mpg_owned or self._grbl_sd_owned) and
                    cmd.upper() not in ('', '$G', '$#', '$$', '$I', '$+', '$X', 'M5')):
                return _("External SD/MPG execution owns the controller. Release it at its source first."), 'error'
            # Tool measurements must also retire changed settings/requests at the write boundary.
            if guard is not None:
                reason = guard()
                if isinstance(reason, str) and reason:
                    op.guard_refused = reason
                    return reason, 'error'
            # The preparation gives the lock away. After a hold that came then, the controller is in Hold and would
            # keep the command until the next Resume, which must not start it (after a jog cancel it is Idle and
            # would run the command at once). A spindle or coolant stop is always written.
            if op.motion and stops != self._grbl_stop_requests and cmd.upper() not in ('M5', 'M9'):
                op.held_write = True
                op.cancel.set()
                return '', 'cancelled'
            try:
                self._grbl_reply_pending = True
                self._grbl_stale_notified = False
                op.transaction_acknowledged = False
                op.homing = HOMING_LINE_RE.fullmatch(cmd.replace(' ', '')) is not None
                write_all(port, (cmd + '\n').encode('utf-8'))
            except (serial.SerialException, OSError) as err:
                self.app.log.error("GrblClient._grbl_transact() -> %s" % str(err))
                self._grbl_failure_locked(op, 'port_error')
                return '', 'port_error'

        if echo:
            self.host.console_line_sig.emit(cmd)

        decoded_lines = []
        follow = op.motion and timeout > 1.0
        allowed = timeout + dwell_seconds(cmd)
        start = time.monotonic()
        deadline = start + allowed
        last_limit = deadline + MOTION_REPLY_LIMIT
        state, polled = None, False
        next_status = start + IO_STATUS_PERIOD
        while time.monotonic() < min(deadline, last_limit):
            monitor = self._io_monitor_active
            with self._grbl_op_lock:
                if not self._grbl_active_locked(op, port):
                    return '\n'.join(decoded_lines), 'cancelled'
                if (monitor or follow) and time.monotonic() >= next_status:
                    polled = True
                    next_status = time.monotonic() + IO_STATUS_PERIOD
                    if not self._grbl_write_realtime_locked(b'?'):
                        self._grbl_failure_locked(op, 'port_error')
                        return '\n'.join(decoded_lines), 'port_error'
            try:
                chunk = b'' if b'\n' in self._grbl_rx_buffer else self._grbl_readline(op, port)
            except (serial.SerialException, OSError) as err:
                self.app.log.error("GrblClient._grbl_transact() -> %s" % str(err))
                with self._grbl_op_lock:
                    self._grbl_failure_locked(op, 'port_error')
                return '\n'.join(decoded_lines), 'port_error'
            with self._grbl_op_lock:
                if not self._grbl_active_locked(op, port):
                    return '\n'.join(decoded_lines), 'cancelled'
                self._grbl_rx_buffer += chunk
                complete = self._grbl_rx_buffer.rsplit(b'\n', 1)[0] if b'\n' in self._grbl_rx_buffer else b''
                self._grbl_failure_locked(op, 'error', complete.decode('utf-8', errors='replace'), observe=monitor)
                if op.failed:
                    self._grbl_rx_buffer = self._grbl_rx_buffer.rsplit(b'\n', 1)[-1]
                    return '\n'.join(decoded_lines + [complete.decode('utf-8', errors='replace').strip()]), 'error'
                while b'\n' in self._grbl_rx_buffer:
                    raw_line, self._grbl_rx_buffer = self._grbl_rx_buffer.split(b'\n', 1)
                    decoded_line = raw_line.decode('utf-8', errors='replace').strip()
                    if not decoded_line:
                        continue
                    if decoded_line.startswith('<'):
                        published = self._grbl_publish_status(decoded_line, op)
                        state = parse_grbl_status_state(decoded_line)
                        now = time.monotonic()
                        if state in ('Run', 'Jog', 'Home'):
                            deadline = max(deadline, now + allowed)
                        elif state in ('Hold', 'Door', 'Tool'):
                            deadline = now + allowed
                            last_limit = deadline + MOTION_REPLY_LIMIT
                        if published is not None and (monitor or polled):
                            continue
                    decoded_lines.append(decoded_line)
                    if echo:
                        self.host.console_line_sig.emit(CONSOLE_ANSWER + decoded_line.upper())
                    lowered = decoded_line.lower()
                    if lowered == 'ok':
                        self._grbl_reply_pending = False
                        op.homing = False
                        op.transaction_acknowledged = True
                        text, status = self._grbl_prepare_locked(op, port, observe=monitor)
                        if status is not None:
                            return '\n'.join(decoded_lines + [text]), status
                        if self._grbl_startup_command(cmd) == '$C' and '[msg:enabled]' in '\n'.join(decoded_lines).lower():
                            self._grbl_check_startup_verified = getattr(op, 'startup_verified', None)
                        spindle = spindle_state_of_line(cmd)
                        if spindle is not None:
                            self.host.spindle_state_sig.emit(spindle)
                        return '\n'.join(decoded_lines), 'ok'
                    if lowered.startswith('error:'):
                        self._grbl_reply_pending = False
                        op.homing = False
                        self._grbl_error_op = op
                        return '\n'.join(decoded_lines), 'error'

        with self._grbl_op_lock:
            if not self._grbl_active_locked(op, port):
                return '\n'.join(decoded_lines), 'cancelled'
            self._grbl_failure_locked(op, 'timeout')
        if follow and state in ('Run', 'Jog', 'Home'):
            self.host.reply_overdue_sig.emit()
        return '\n'.join(decoded_lines), 'timeout'

    def _grbl_update_ownership(self, report):
        """Regular status reports identify an external input owner, not just its transport."""
        owned = self._grbl_mpg_owned or self._grbl_sd_owned
        if 'mpg' in report:
            self._grbl_mpg_owned = report['mpg']
        sd = report.get('sd', '')
        self._grbl_sd_owned = sd == 'Pending' or ',' in sd
        if owned or self._grbl_mpg_owned or self._grbl_sd_owned:
            self._grbl_check_startup_verified = None
        if owned and not (self._grbl_mpg_owned or self._grbl_sd_owned):
            self._grbl_report_inches = None
            self._grbl_units_stale = True

    def _grbl_query_status(self, op, timeout=2.0, observe=False):
        """
        Request a fresh status report, preserving async alarm and cancellation evidence.
        Each report that is read is published (_grbl_publish_status).

        :param observe: True for the status monitor (see _grbl_failure_locked and _grbl_prepare_locked):
            a known Alarm does not change the recovery, and an acknowledgement that is still pending
            from an earlier command does not stop the request. The ok/error of that command is
            consumed here, once, and clears the pending flag.
        """
        with self._grbl_op_lock:
            if not self._grbl_active_locked(op) or self._grbl_reset_pending:
                return None
            port = self.grbl_ser_port
            text, status = self._grbl_prepare_locked(op, port, observe=observe)
            if status is not None:
                return None
            try:
                write_all(port, self._grbl_realtime_byte(b'?'))
                if self._grbl_identity_pending and not callable(getattr(port, 'prepare_program', None)):
                    write_all(port, b'\x80')
            except (serial.SerialException, OSError) as err:
                self.app.log.error("GrblClient._grbl_query_status() -> %s" % str(err))
                self._grbl_failure_locked(op, 'port_error')
                return None

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._grbl_op_lock:
                if not self._grbl_active_locked(op, port):
                    return None
            try:
                chunk = b'' if b'\n' in self._grbl_rx_buffer else self._grbl_readline(op, port)
            except (serial.SerialException, OSError):
                with self._grbl_op_lock:
                    self._grbl_failure_locked(op, 'port_error')
                return None
            with self._grbl_op_lock:
                if not self._grbl_active_locked(op, port):
                    return None
                self._grbl_rx_buffer += chunk or b''
                complete = self._grbl_rx_buffer.rsplit(b'\n', 1)[0] if b'\n' in self._grbl_rx_buffer else b''
                text = complete.decode('utf-8', errors='replace')
                self._grbl_failure_locked(op, 'error', text, observe=observe)
                self._grbl_report_jog_refusal(op, text)
                answer = None
                while b'\n' in self._grbl_rx_buffer:
                    raw_line, self._grbl_rx_buffer = self._grbl_rx_buffer.split(b'\n', 1)
                    line = raw_line.decode('utf-8', errors='replace').strip()
                    if not self._grbl_drain_reply_locked(op, line):
                        return None
                    if line.startswith('[MSG:'):
                        self.host.console_line_sig.emit(line)
                    if line.startswith('<'):
                        report = self._grbl_publish_status(line, op)
                        if op.motion and (self._grbl_mpg_owned or self._grbl_sd_owned):
                            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                                "External SD/MPG execution owns the controller. Release it at its source first."))
                            return None
                        if report is None and op.motion:
                            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                                "Invalid controller position report. Only finite XYZ reports are supported; "
                                "check the controller axis configuration."))
                            return None
                        state = parse_grbl_status_state(line)
                        if state is None:
                            self._grbl_failure_locked(op, 'probe_invalid')
                            return None
                        answer = line
                        break
                if answer is not None:
                    # the newest report is the state: reports that came with the first one, or after it, replace it
                    self._grbl_drained_status = None
                    text, status = self._grbl_prepare_locked(op, port, observe=observe)
                    if status is not None and parse_grbl_status_state(answer) != 'Alarm':
                        return None
                    if op.motion and (self._grbl_mpg_owned or self._grbl_sd_owned):
                        return None
                    if self._grbl_drained_status is not None:
                        answer = self._grbl_drained_status
                        if parse_grbl_status_state(answer) is None or (
                                op.motion and parse_grbl_status_report(answer) is None):
                            return None
                    return answer
                if op.failed:
                    return None
        with self._grbl_op_lock:
            if self._grbl_active_locked(op, port):
                self._grbl_failure_locked(op, 'timeout')
        return None

    def _grbl_confirm_reset(self, op, timeout=10.0):
        """The home worker ignores old replies until this reset epoch's startup banner."""
        port = op.port
        with self._grbl_op_lock:
            if not self._grbl_active_locked(op, port) or op.safety_generation != self._grbl_safety_generation:
                return False
            if self._grbl_rx_port is not port:
                self._grbl_rx_port = port
                self._grbl_rx_buffer = b''

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._grbl_op_lock:
                if (not self._grbl_active_locked(op, port) or not self._grbl_reset_pending
                        or op.safety_generation != self._grbl_safety_generation):
                    return False
            try:
                chunk = b'' if b'\n' in self._grbl_rx_buffer else self._grbl_readline(op, port)
            except (serial.SerialException, OSError) as err:
                self.app.log.error("GrblClient._grbl_confirm_reset() -> %s" % str(err))
                with self._grbl_op_lock:
                    if (self._grbl_op is op and self.grbl_ser_port is port and
                            op.safety_generation == self._grbl_safety_generation):
                        self._grbl_reset_pending = False
                    self._grbl_failure_locked(op, 'port_error')
                return False
            with self._grbl_op_lock:
                if (not self._grbl_active_locked(op, port) or not self._grbl_reset_pending
                        or op.safety_generation != self._grbl_safety_generation):
                    return False
                self._grbl_rx_buffer += chunk or b''
                while b'\n' in self._grbl_rx_buffer:
                    raw_line, self._grbl_rx_buffer = self._grbl_rx_buffer.split(b'\n', 1)
                    line = raw_line.decode('utf-8', errors='replace').strip()
                    if is_controller_banner(line):
                        # Only the same uncancelled reset epoch can retire old reply evidence.
                        self._grbl_reply_pending = False
                        self._grbl_reset_pending = False
                        self._grbl_stream_dirty = False
                        self._grbl_recovery = 'needs_home'
                        text, status = self._grbl_prepare_locked(op, port, observe=True)
                        return status is None
                    # Pre-banner ok/error/ALARM/MSG lines belong to the previous controller epoch
                    # (GRBL 1.1 prints ALARM:3 before the banner when the reset hits a moving machine).

        with self._grbl_op_lock:
            if self._grbl_active_locked(op, port) and op.safety_generation == self._grbl_safety_generation:
                # The banner wait ended, but only a confirmed reset can retire dirty replies.
                self._grbl_reset_pending = False
                self._grbl_failure_locked(op, 'timeout')
        return False

    def _grbl_abort_stream_locked(self, op, reason, text=''):
        """
        A stream of `op` failed with lines in GRBL: hold, latch recovery. Caller holds the lock.
        It does nothing if `op` is cancelled, failed or replaced, or if a newer safety epoch
        exists (a Stop or a Reset of the user owns the recovery state then).

        It never changes _grbl_stream_dirty: only a confirmed completion or the reset banner do.

        :param reason: 'port_error', 'timeout', 'error', 'alarm' or 'line_too_long'.
        :param text:   the last reply line of GRBL.
        :return: True if this call (or the failure latch inside it) latched the recovery.
        """
        if (self._grbl_op is not op or op.cancel.is_set() or op.failed
                or op.safety_generation != self._grbl_safety_generation):
            return False
        self._grbl_failure_locked(op, reason, text)
        if op.failed:
            return True
        try:
            write_all(op.port, self._grbl_realtime_byte(b'!'))
        except (serial.SerialException, OSError) as err:
            self.app.log.error("GrblClient._grbl_abort_stream_locked() -> %s" % str(err))
        self._grbl_recovery = 'needs_reset'
        self._grbl_reset_pending = False
        self._grbl_safety_generation += 1
        op.failed = True
        return True

    def _grbl_commit_success_locked(self, op):
        """
        Make a success final. Caller holds the lock.

        :return: True if `op` still owns the port, is not cancelled or failed, and no newer
            safety epoch exists. Then the stream epoch is clean.
        """
        if (self._grbl_op is not op or op.cancel.is_set() or op.failed
                or op.safety_generation != self._grbl_safety_generation):
            return False
        self._grbl_stream_dirty = False
        return True

    def _grbl_begin_reset_epoch_locked(self, port):
        """
        The receive boundary of a reset: everything received before it belongs to the old
        controller epoch. Caller holds the lock.

        :return: True if the receive buffer of the port was cleared.
        """
        self._grbl_rx_buffer = b''
        self._grbl_rx_port = port
        try:
            port.reset_input_buffer()
        except (serial.SerialException, OSError) as err:
            self.app.log.error("GrblClient._grbl_begin_reset_epoch_locked() -> %s" % str(err))
            return False
        return True

    def _grbl_post_reset_state(self, op, timeout=2.0):
        """
        Read the machine state after a confirmed reset. Not _grbl_query_status: that one sends the
        report text to _grbl_failure_locked, which takes '<Alarm|...>' as a new alarm. After a reset
        with the homing lock, Alarm is the expected state.

        :return: the latest complete state in the response, or None (an ALARM:N line, a timeout,
            a port error or a stop; the failure is latched where it applies).
        """
        with self._grbl_op_lock:
            if not self._grbl_active_locked(op):
                return None
            port = self.grbl_ser_port
            try:
                write_all(port, self._grbl_realtime_byte(b'?'))
            except (serial.SerialException, OSError) as err:
                self.app.log.error("GrblClient._grbl_post_reset_state() -> %s" % str(err))
                self._grbl_failure_locked(op, 'port_error')
                return None

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._grbl_op_lock:
                if not self._grbl_active_locked(op, port):
                    return None
            try:
                chunk = b'' if b'\n' in self._grbl_rx_buffer else self._grbl_readline(op, port)
            except (serial.SerialException, OSError) as err:
                self.app.log.error("GrblClient._grbl_post_reset_state() -> %s" % str(err))
                with self._grbl_op_lock:
                    self._grbl_failure_locked(op, 'port_error')
                return None
            with self._grbl_op_lock:
                if not self._grbl_active_locked(op, port):
                    return None
                self._grbl_rx_buffer += chunk or b''
                state = None
                while b'\n' in self._grbl_rx_buffer:
                    raw_line, self._grbl_rx_buffer = self._grbl_rx_buffer.split(b'\n', 1)
                    line = raw_line.decode('utf-8', errors='replace').strip()
                    if line.lower().startswith('alarm:') or is_controller_banner(line):
                        self._grbl_failure_locked(op, 'error', line)
                        return None
                    if line.startswith('<'):
                        # the GUI learns the state after the reset (not a failure check: Alarm is expected)
                        self._grbl_publish_status(line, op)
                        state = parse_grbl_status_state(line)
                    # '[MSG:...]' and 'ok' lines are ignored
                if state is not None:
                    return state

        with self._grbl_op_lock:
            if self._grbl_active_locked(op, port):
                self._grbl_failure_locked(op, 'timeout')
        return None

    @staticmethod
    def _grbl_startup_command(line):
        # Match native comment/space/block-delete removal; never pass a hidden word to the allow-list.
        text = re.sub(r'\([^)]*(?:\)|$)|;.*', '', line)
        return ''.join(text.split()).replace('/', '').upper()

    @classmethod
    def _grbl_benign_startup(cls, line):
        """
        Only modal selections, S and F values and output-off words; no motion, stored edits, outputs-on or plugins.
        G0 and G1 without an axis word only select the motion mode. An axis word is no word of the list.
        """
        command = cls._grbl_startup_command(line)
        words = re.findall(r'[GMSF]\d+(?:\.\d+)?', command)
        return ''.join(words) == command and all(word[0] in 'SF' or word in (
            'G0', 'G00', 'G1', 'G01', 'G61', 'G17', 'G18', 'G19', 'G20', 'G21', 'G40', 'G49', 'G54', 'G55', 'G56', 'G57', 'G58', 'G59',
            'G80', 'G90', 'G91', 'G93', 'G94', 'M5', 'M9') for word in words)

    def _grbl_verify_startup(self, op, spindle_runs=False):
        """Read resident $N blocks, never write/clear them. This qualifies the GRBL $N interface only,
        not vendor boot macros or grblHAL plugins outside that interface.

        :param spindle_runs: True before a Home or Check, which keep a running spindle: an S word of a
            startup line would change its speed, so it needs a confirmed M5 then. False for a connect and
            for the exit from Check, which must not be held up by the spindle."""
        if callable(getattr(op.port, 'prepare_program', None)):
            return True                     # E-Cut has no GRBL startup-block execution
        text, status = self._grbl_transact(op, '$N', timeout=5.0, echo=False)
        if status == 'cancelled':
            return False                    # nothing is wrong with the startup lines
        blocks = {}
        valid = status == 'ok'
        for line in text.splitlines():
            if not line.startswith('$N'):
                continue
            match = re.fullmatch(r'\$N(\d+)=(.*)', line)
            if match is None or int(match[1]) in blocks:
                valid = False
                continue
            blocks[int(match[1])] = match[2]
        valid = (valid and 0 in blocks and 1 in blocks
                 and sorted(blocks) == list(range(len(blocks)))
                 and all(self._grbl_benign_startup(line) for line in blocks.values()))
        if not valid:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "Startup policy could not be verified: $N must report benign modal/output-off blocks only. "
                "No stored configuration was changed. Vendor boot scripts and grblHAL plugins require separate qualification."))
            return valid
        speed = next((n for n, line in blocks.items() if 'S' in self._grbl_startup_command(line)), None)
        if spindle_runs and speed is not None:
            text, status = self._grbl_transact(op, '$G', timeout=5.0, echo=False)
            if status != 'ok':
                return False
            if not spindle_reported_off(text):
                op.startup_refusal = _("Stop the spindle first: the startup line $N%d sets a spindle speed.") % speed
                self.app.inform.emit('[ERROR_NOTCL] %s' % op.startup_refusal)
                return False
        op.startup_verified = (op.port, self._grbl_safety_generation)
        return valid

    def _grbl_exit_check_mode(self, op):
        """
        Leave the check mode of GRBL with $C. GRBL resets when it leaves the check mode, so this is
        a reset epoch: the banner confirms it. Call it only after a complete validation.

        :return: 'idle' (recovery is clear), 'alarm' (GRBL is in alarm after the reset: it needs
            Home; the recovery stays 'needs_home') or 'failed' (the caller must not commit).
        """
        # Stock GRBL permits $N only in Idle/Alarm, not Check. Retain the verified Check entry for
        # this connection/epoch, including separate console operations. Writes/external owners invalidate it.
        if self._grbl_check_startup_verified != (op.port, self._grbl_safety_generation):
            if not self._grbl_verify_startup(op):
                return 'failed'
        with self._grbl_op_lock:
            if not self._grbl_active_locked(op):
                return 'failed'
            port = op.port
            if not self._grbl_begin_reset_epoch_locked(port):
                self._grbl_failure_locked(op, 'port_error')
                return 'failed'
            self._grbl_safety_generation += 1
            op.safety_generation = self._grbl_safety_generation
            self._grbl_reset_pending = True
            self._grbl_recovery = 'needs_reset'
            self._grbl_reply_pending = False
            try:
                write_all(port, b'$C\n')
            except (serial.SerialException, OSError) as err:
                self.app.log.error("GrblClient._grbl_exit_check_mode() -> %s" % str(err))
                self._grbl_failure_locked(op, 'port_error')
                return 'failed'

        # [MSG:Disabled] and ok come before the banner: _grbl_confirm_reset ignores them
        if not self._grbl_confirm_reset(op):
            return 'failed'
        state = self._grbl_post_reset_state(op)
        with self._grbl_op_lock:
            if (self._grbl_op is not op or op.cancel.is_set() or op.failed
                    or op.safety_generation != self._grbl_safety_generation):
                return 'failed'
            if state == 'Idle':
                # check mode made no motion, and GRBL keeps its position at a reset in Idle
                self._grbl_recovery = None
                return 'idle'
            if state == 'Alarm':
                return 'alarm'
            self._grbl_failure_locked(op, 'probe_invalid')
            return 'failed'

    @staticmethod
    def _grbl_probe_retract(op, mm_scale):
        """
        The retract that the port does by itself after a probe contact, in job units. 0 for a serial controller:
        there the tool stays where it stopped.
        """
        return op.port.probe_retract_mm * mm_scale if isinstance(op.port, EcutSenderPort) else 0.0

    def _grbl_probe_run(self, op, context, points, tol, travel_z, depth, probe_fr, units_cmd, probe_timeout,
                        commanded=None, calibration=None):
        """
        Probe every point. Runs in a worker thread and reads no widgets.

        `commanded` ({key: (x, y)}) holds the work points that the controller is sent to when the points are the
        design points of a machine profile with a correction (W = C(D)); the reply is matched to them and the
        height is stored under the key of the design point. `calibration` is the hash of that correction: the
        result carries it.

        Preconditions before any motion: GRBL is Idle, setting $13 is known,
        the units, G90 and G94 are acknowledged and confirmed by $G, and $G reports M5.
        Each probe must give 1 valid record for its point before the next move.
        A complete result goes to the GUI thread through al_result_ready_sig.
        """
        modes_ok = False
        offset = None
        staged = {}
        evidence = {'context': context, 'operation': op, 'safety_generation': op.safety_generation}
        precision = getattr(op, 'precision_inputs', ())

        def step(command, timeout=10.0):
            text, status = self._grbl_transact(op, command, timeout=timeout)
            if status != 'ok':
                raise _GrblProbeAbort(command, text, status)
            return text

        def position_report(text):
            # The general status parser retains only the last repeated field.
            if any((text or '').count(field) > 1 for field in ('|MPos:', '|WPos:', '|WCO:', '|WCS:', '|Pn:')):
                raise _GrblProbeAbort('?', _('Ambiguous GRBL status report.'), 'probe_invalid')
            return parse_grbl_status_report(text)

        def motor_rounding(settings):
            # $100–102 are steps/mm regardless of $13. A position is a whole number of motor steps: allow the
            # half step, at most 0.1 mm. A missing or unusable setting widens nothing.
            limits = []
            for number in (100, 101, 102):
                steps = parse_grbl_setting(settings, number)
                if steps and 0 < steps < 5:
                    raise _GrblProbeAbort('$$', _(
                        "The motor steps in $100 to $102 are below 5 steps/mm. Probing was not started."), 'error')
                limits.append(0.5 * mm_scale / steps if steps and steps > 0 else 0.0)
            return limits

        def check_position(report, expected=(None, None, None)):
            # Each independently rounded field contributes half a report step.
            # Intersect the possible offsets before subtracting from MPos, so
            # neither a direct WCO nor WPos inherits the looser $# allowance.
            half = resolution / 2
            position = work_position(report, offset)
            if position is None or report.get('wcs', active_wcs) != active_wcs:
                raise _GrblProbeAbort('?', _('Missing position or changed work frame.'), 'probe_invalid')
            for axis, target in enumerate(expected):
                allowance = motor_limits[axis] + 1e-12
                radius = offset_fields[axis] * half
                low, high = offset[axis] * scale - radius, offset[axis] * scale + radius
                if 'wco' in report:
                    wco = report['wco'][axis] * scale
                    low, high = max(low, wco - half), min(high, wco + half)
                    if low > high + 1e-12:
                        raise _GrblProbeAbort('?', _('The reported work offset changed.'), 'probe_invalid')
                if 'mpos' in report:
                    machine = report['mpos'][axis] * scale
                    low, high = machine - half - high, machine + half - low
                if 'wpos' in report:
                    work = report['wpos'][axis] * scale
                    if 'mpos' in report and (work + half < low - 1e-12 or work - half > high + 1e-12):
                        raise _GrblProbeAbort('?', _('Conflicting position reports.'), 'probe_invalid')
                    if target is not None and abs(work - round(target, 4)) > half + allowance:
                        raise _GrblProbeAbort('?', _('GRBL did not reach the commanded position.'), 'probe_invalid')
                if ('mpos' in report and target is not None
                        and not low - allowance <= round(target, 4) <= high + allowance):
                    raise _GrblProbeAbort('?', _('GRBL did not reach the commanded position.'), 'probe_invalid')
            if expected[2] is not None and position[2] * scale <= round(depth, 4):
                raise _GrblProbeAbort('?', _('Probe start is at or below depth.'), 'probe_invalid')
            return position[2] * scale

        def check_release(expected, synchronized=False):
            if not synchronized:
                step('G4 P0', timeout=120.0)
            report = position_report(self._grbl_query_status(op))
            if not report or report['state'] != 'Idle':
                raise _GrblProbeAbort('?', _('GRBL did not confirm Idle after retract.'), 'probe_invalid')
            if 'P' in report.get('pins', ''):
                raise _GrblProbeAbort('?', _('The probe is still touching after retract.'), 'probe_invalid')
            return check_position(report, expected)

        def check_contact(stopped_z, height, command, text):
            # Deceleration may carry the tool past the contact, further down, but
            # stopping above the reported contact (past one report/motor step) is
            # not the position the PRB record claims. The E-Cut adapter lifts the
            # tool itself: there it stands from the contact up to that retract.
            tolerance = resolution + motor_limits[2] + 1e-9
            if (stopped_z > height + auto_retract + tolerance or
                    (auto_retract and stopped_z < height - tolerance)):
                raise _GrblProbeAbort(command, text, 'probe_invalid')

        def check_frame(expected=(None, None, None), release=False):
            # A changed/unknown coordinate frame must not produce a guessed lift.
            try:
                text = step('$G')
                if not spindle_reported_off(text):
                    raise ValueError(_('GRBL must explicitly report M5.'))
                settings = step('$$')
                if parse_grbl_setting(settings, 13) != report_setting:
                    raise ValueError('report units changed')
                if motor_rounding(settings) != motor_limits:
                    raise ValueError('motor step settings changed')
                if not grbl_modes_confirmed(text, units_cmd) or parse_grbl_active_wcs(text) != active_wcs:
                    raise ValueError('distance mode, units or active WCS changed')
                if parse_grbl_work_offset(step('$#'), active_wcs) != offset:
                    raise ValueError('work offset changed')
                report = position_report(self._grbl_query_status(op))
                if not report or report['state'] != 'Idle':
                    raise ValueError('GRBL is not Idle')
                if not release and 'P' in report.get('pins', ''):
                    raise ValueError(_('The probe is still touching.'))
                return check_position(report, expected)
            except ValueError as err:
                raise _GrblProbeAbort('$G / $# / ?', str(err), 'probe_invalid')
            except _GrblProbeAbort as abort:
                if abort.status == 'error':
                    raise _GrblProbeAbort(abort.command, abort.text, 'probe_invalid')
                raise

        try:
            status_text = self._grbl_query_status(op)
            state = parse_grbl_status_state(status_text)
            if state != 'Idle':
                raise _GrblProbeAbort('?', state or _("no answer"), 'not_idle')
            status = position_report(status_text) or {}
            if 'P' in status.get('pins', ''):
                raise _GrblProbeAbort('?', '', 'already_triggered')

            settings = step('$$')
            report_setting = parse_grbl_setting(settings, 13)
            if report_setting not in (0.0, 1.0):
                raise _GrblProbeAbort('$$', '', 'unknown_units')
            scale = grbl_report_scale(context.units, report_setting == 1.0)
            mm_scale = grbl_report_scale(context.units, False)
            # Contact depth slack is not a blanket clearance tolerance.
            slack = 0.02 * mm_scale
            auto_retract = self._grbl_probe_retract(op, mm_scale)
            motor_limits = motor_rounding(settings)
            start = work_position(status)
            if start is not None and start[2] * scale <= depth:
                raise _GrblProbeAbort('?', '', 'below_depth')
            resolution = (0.0001 if report_setting == 1.0 else 0.001) * scale
            if precision and precision[1] <= resolution:
                raise _GrblProbeAbort('precision retract', _(
                    'Increase the precision retract above the GRBL position report resolution.'), 'error')

            step(units_cmd)
            step('G90')
            step('G94')
            gc_text = step('$G')
            if not spindle_reported_off(gc_text):
                raise _GrblProbeAbort('$G', _(
                    "Stop the spindle before probing. GRBL must explicitly report M5."), 'spindle_active')
            if not grbl_modes_confirmed(gc_text, units_cmd):
                raise _GrblProbeAbort('$G', gc_text, 'modes_not_confirmed')
            active_wcs = parse_grbl_active_wcs(gc_text)
            offset_text = step('$#')
            offset = parse_grbl_work_offset(offset_text, active_wcs)
            # G54–G59 plus G92, and TLO on Z (all axes for vector TLO).
            vector_tlo = isinstance(parse_grbl_offsets(offset_text)['TLO'], tuple)
            offset_fields = (3, 3, 3) if vector_tlo else (2, 2, 3)
            modes_ok = True
            self.grbl_work_offset = offset

            if start is None:
                # no WCO in that report: get the work position from the $# offset, before any motion
                if 'mpos' not in status:
                    raise _GrblProbeAbort('?', '', 'no_position')
                if (status['mpos'][2] - offset[2]) * scale <= depth:
                    raise _GrblProbeAbort('?', '', 'below_depth')

            check_position(status)
            probe_cmd = 'G38.2 Z{0:.4f} F{1:.4f}'.format(depth, probe_fr)
            work_points = points if commanded is None else commanded
            step('G0 Z{0:.4f}'.format(travel_z))
            clearance = (None, None, travel_z)
            check_release(clearance)
            for key, (x, y) in work_points.items():
                check_frame(clearance)
                clearance = (x, y, travel_z)
                step('G0 X{0:.4f} Y{1:.4f}'.format(x, y))
                # GRBL answers 'ok' to G4 P0 only when all queued moves are done,
                # so the probe time limit starts when the probe move starts
                step('G4 P0', timeout=120.0)
                check_frame(clearance)
                text = step(probe_cmd, timeout=probe_timeout)
                height = self._al_check_probe_reply(probe_cmd, text, key, work_points, tol, offset, scale)
                if not depth - slack <= height or round(height, 4) >= round(travel_z, 4):
                    raise _GrblProbeAbort(probe_cmd, text, 'probe_invalid')
                if precision:
                    fine_feed, retract = precision
                    retract_z = round(height + retract, 4)
                    if not depth <= height or not height + resolution + 1e-12 < retract_z <= travel_z:
                        raise _GrblProbeAbort(probe_cmd, _(
                            'Contact or precision retract is outside the depth/clearance limits.'), 'probe_invalid')
                    stopped_z = check_frame((x, y, None), release=True)
                    check_contact(stopped_z, height, probe_cmd, text)
                    if stopped_z >= retract_z and not auto_retract:
                        raise _GrblProbeAbort('?', _('Precision retract would not lift Z.'), 'probe_invalid')
                    if stopped_z < retract_z:
                        # PRB is machine position in report units. height is already
                        # converted to the active work frame and job units. Stay G90
                        # so every normal/error recovery lift uses the same frame.
                        step('G0 Z{0:.4f}'.format(retract_z))
                        step('G4 P0', timeout=120.0)
                        check_frame((x, y, retract_z))
                        fine_start, expected = retract_z, (x, y, retract_z)
                    else:
                        # the adapter lifted higher already: do not move back towards the board
                        fine_start, expected = stopped_z, (x, y, None)
                    if check_release(expected) <= height:
                        raise _GrblProbeAbort('?', _('Precision retract did not lift Z.'), 'probe_invalid')
                    fine_cmd = 'G38.2 Z{0:.4f} F{1:.4f}'.format(depth, fine_feed)
                    text = step(fine_cmd, timeout=probe_timeout_s(fine_start, depth, fine_feed))
                    height = self._al_check_probe_reply(fine_cmd, text, key, work_points, tol, offset, scale)
                    if not depth <= height < retract_z:
                        raise _GrblProbeAbort(fine_cmd, text, 'probe_invalid')
                stopped_z = check_frame((x, y, None), release=True)
                check_contact(stopped_z, height, fine_cmd if precision else probe_cmd, text)
                # The adapter's retract ends at the probe start at the latest: then the lift has no length.
                if (stopped_z > round(travel_z, 4) + resolution + motor_limits[2] + 1e-9 if auto_retract
                        else stopped_z >= round(travel_z, 4)):
                    raise _GrblProbeAbort('?', _('Retract would not lift Z.'), 'probe_invalid')
                step('G0 Z{0:.4f}'.format(travel_z))
                check_release(clearance)
                staged[key] = height

            with self._grbl_op_lock:
                if not self._grbl_active_locked(op) or self._grbl_safety_generation != op.safety_generation:
                    raise _GrblProbeAbort('G4 P0', '', 'cancelled')
        except _GrblProbeAbort as abort:
            if modes_ok and abort.status == 'error' and not op.failed:
                try:
                    if check_frame(release=True) > round(travel_z, 4):
                        raise _GrblProbeAbort('?', _('Recovery would lower Z.'), 'probe_invalid')
                except _GrblProbeAbort as unsafe:
                    abort = unsafe
            self._grbl_handle_abort(op, abort, travel_z, modes_ok and not op.failed)
            if modes_ok and abort.status == 'error' and not op.failed:
                try:
                    check_release((None, None, travel_z), synchronized=True)
                except _GrblProbeAbort as unsafe:
                    self._grbl_handle_abort(op, unsafe, travel_z, False)
            self.host.al_result_ready_sig.emit(dict(evidence, kind='failed'))
            return False
        except ValueError as err:
            # the $G or $# reply could not be read; the modes are confirmed, so lift Z
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not read the GRBL work offset"), str(err)))
            if precision or offset is not None:
                self._grbl_hold_for_recovery()
                self.app.inform.emit('[ERROR_NOTCL] %s' % self._grbl_recovery_text())
            self.host.al_result_ready_sig.emit(dict(evidence, kind='failed'))
            return False

        self.app.inform.emit('%s' % _("Finished probing. Doing the autolevelling."))
        # the frame of the map: the WCS, the work offset and the report units of GRBL ($13)
        frame = (active_wcs, offset, report_setting == 1.0)
        extra = {} if calibration is None else {'calibration': calibration}
        self.host.al_result_ready_sig.emit(dict(evidence, kind='probe', heights=staged, frame=frame, **extra))
        return True

    def _emit_edge_probe_result(self, result):
        """Publish 1 complete directional-probe result."""
        self.host.edge_probe_result_sig.emit(result)

    def _grbl_edge_probe_run(self, op, units, directions, travel_z, distance, feed, pulloff,
                             units_cmd, probe_timeout):
        """
        Probe 1 edge, or the 4 opposed edges of a hole/ring, at the current work Z.
        Runs in a worker thread and reads no widgets.

        A contact is published in the active work coordinates of the controller, in
        `units`. GRBL reports the PRB record in machine coordinates and in the report
        units ($13), so the active work offset is subtracted and the report scale is
        applied. The work offsets are never changed.

        Preconditions before any motion: GRBL is Idle, setting $13 is known, the
        units, G90 and G94 are acknowledged and confirmed by $G. Every contact is a
        valid PRB record at the commanded point. A complete result goes to the GUI
        thread through edge_probe_result_sig; a failed or partial run publishes none.
        """
        if not directions or any(direction not in ('xplus', 'xminus', 'yplus', 'yminus')
                                 for direction in directions):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The edge probing direction is not valid."))
            self._emit_edge_probe_result({'kind': 'failed', 'operation': op, 'units': units,
                                          'safety_generation': op.safety_generation})
            return False

        modes_ok = False
        offset = None
        motion_started = False
        original_modes = None
        staged = {}
        evidence = {'operation': op, 'units': units, 'safety_generation': op.safety_generation}

        def guard():
            if str(self.host.units).upper() != units or str(self.app.app_units).upper() != units:
                raise _GrblProbeAbort('', _(
                    "The probe units changed. Probing stopped; refresh the Sender before probing again."),
                    'units_changed')

        def check_spindle(text):
            if not spindle_reported_off(text):
                raise _GrblProbeAbort('$G', _(
                    "Stop the spindle before probing. GRBL must explicitly report M5."), 'spindle_active')

        def step(command, timeout=10.0, release=False):
            nonlocal motion_started
            guard()
            if command.startswith(('G0 ', 'G38.2 ')):
                check_frame(release)
                guard()
                motion_started = True
            text, status = self._grbl_transact(op, command, timeout=timeout, guard=guard)
            guard()
            if status != 'ok':
                raise _GrblProbeAbort(command, text, status)
            return text

        def mode_word(text, choices):
            return next((match.group(1).upper() + match.group(2)
                         for match in _GCODE_WORD_RE.finditer(text or '')
                         if (match.group(1).upper() + match.group(2)) in choices), None)

        def position_report(text):
            # The general status parser retains only the last repeated field.
            if any((text or '').count(field) > 1 for field in ('|MPos:', '|WPos:', '|WCO:', '|WCS:', '|Pn:')):
                raise _GrblProbeAbort('?', _('Ambiguous GRBL status report.'), 'probe_invalid')
            return parse_grbl_status_report(text)

        def motor_rounding(settings):
            # $100-102 are steps/mm regardless of $13: allow half a motor step.
            mm_scale = grbl_report_scale(units, False)
            limits = []
            for number in (100, 101, 102):
                steps = parse_grbl_setting(settings, number)
                limits.append(0.5 * mm_scale / steps if steps and steps > 0 else 0.0)
            return limits

        def check_position(report, expected=(None, None, None)):
            # Each independently rounded field contributes half a report step.
            half = resolution / 2
            position = work_position(report, offset)
            if position is None or report.get('wcs', active_wcs) != active_wcs:
                raise _GrblProbeAbort('?', _('Missing position or changed work frame.'), 'probe_invalid')
            for axis, target in enumerate(expected):
                allowance = motor_limits[axis] + 1e-12
                radius = offset_fields[axis] * half
                low, high = offset[axis] * scale - radius, offset[axis] * scale + radius
                if 'wco' in report:
                    wco = report['wco'][axis] * scale
                    low, high = max(low, wco - half), min(high, wco + half)
                    if low > high + 1e-12:
                        raise _GrblProbeAbort('?', _('The reported work offset changed.'), 'probe_invalid')
                if 'mpos' in report:
                    machine = report['mpos'][axis] * scale
                    low, high = machine - half - high, machine + half - low
                if 'wpos' in report:
                    work = report['wpos'][axis] * scale
                    if 'mpos' in report and (work + half < low - 1e-12 or work - half > high + 1e-12):
                        raise _GrblProbeAbort('?', _('Conflicting position reports.'), 'probe_invalid')
                    if target is not None and abs(work - round(target, 4)) > half + allowance:
                        raise _GrblProbeAbort('?', _('GRBL did not reach the commanded position.'), 'probe_invalid')
                if ('mpos' in report and target is not None
                        and not low - allowance <= round(target, 4) <= high + allowance):
                    raise _GrblProbeAbort('?', _('GRBL did not reach the commanded position.'), 'probe_invalid')
            return tuple(value * scale for value in position[:3])

        def check_frame(release, expected=(None, None, None)):
            # A changed/unknown coordinate frame must not produce a guessed move.
            try:
                text = step('$G')
                check_spindle(text)
                settings = step('$$')
                if parse_grbl_setting(settings, 13) != report_setting:
                    raise ValueError('report units changed')
                if motor_rounding(settings) != motor_limits:
                    raise ValueError('motor step settings changed')
                if not grbl_modes_confirmed(text, units_cmd) or parse_grbl_active_wcs(text) != active_wcs:
                    raise ValueError('distance mode, units or active WCS changed')
                if parse_grbl_work_offset(step('$#'), active_wcs) != offset:
                    raise ValueError('work offset changed')
                report = position_report(self._grbl_query_status(op))
                if not report or report['state'] != 'Idle':
                    raise ValueError('GRBL is not Idle')
                if not release and 'P' in report.get('pins', ''):
                    raise ValueError(_('The probe is still touching.'))
                return check_position(report, expected)
            except ValueError as err:
                raise _GrblProbeAbort('$G / $# / ?', str(err), 'probe_invalid')
            except _GrblProbeAbort as abort:
                if abort.status == 'error':
                    raise _GrblProbeAbort(abort.command, abort.text, 'probe_invalid')
                raise

        try:
            guard()
            initial = parse_grbl_status_report(self._grbl_query_status(op))
            state = initial and initial['state']
            if state != 'Idle':
                raise _GrblProbeAbort('?', state or _("no answer"), 'not_idle')
            if 'P' in initial.get('pins', ''):
                raise _GrblProbeAbort('?', '', 'already_triggered')

            settings = step('$$')
            report_setting = parse_grbl_setting(settings, 13)
            if report_setting not in (0.0, 1.0):
                raise _GrblProbeAbort('$$', '', 'unknown_units')
            scale = grbl_report_scale(units, report_setting == 1.0)
            motor_limits = motor_rounding(settings)
            resolution = (0.0001 if report_setting == 1.0 else 0.001) * scale
            auto_retract = self._grbl_probe_retract(op, grbl_report_scale(units, False))

            # Keep the supported modal state that the probe forces, and restore it after the run.
            original_gc = step('$G')
            check_spindle(original_gc)
            original_modes = (mode_word(original_gc, ('G20', 'G21')),
                              mode_word(original_gc, ('G90', 'G91')),
                              mode_word(original_gc, ('G93', 'G94')))

            step(units_cmd)
            step('G90')
            step('G94')
            gc_text = step('$G')
            check_spindle(gc_text)
            if not grbl_modes_confirmed(gc_text, units_cmd):
                raise _GrblProbeAbort('$G', gc_text, 'modes_not_confirmed')
            active_wcs = parse_grbl_active_wcs(gc_text)
            offset_text = step('$#')
            offset = parse_grbl_work_offset(offset_text, active_wcs)
            # G54-G59 plus G92, and TLO on Z (all axes for vector TLO).
            vector_tlo = isinstance(parse_grbl_offsets(offset_text)['TLO'], tuple)
            offset_fields = (3, 3, 3) if vector_tlo else (2, 2, 3)
            modes_ok = True
            self.grbl_work_offset = offset

            status_text = self._grbl_query_status(op)
            report = parse_grbl_status_report(status_text)
            if parse_grbl_status_state(status_text) != 'Idle' or report is None:
                raise ValueError('GRBL did not report a stationary position')
            if 'mpos' in report:
                start = tuple((machine - origin) * scale
                              for machine, origin in zip(report['mpos'][:3], offset[:3]))
            else:
                work = work_position(report)
                if work is None:
                    raise ValueError('GRBL did not report a work position')
                start = tuple(value * scale for value in work[:3])
            if not all(math.isfinite(value) for value in start):
                raise ValueError('the work position is not finite')

            # The safe Z is used after every contact; it must not move the probe down first.
            if travel_z <= start[2] + 1e-9:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "The probe Z travel must be above the current Z. Probing was not started."))
                # No motion follows: put the modes the probe forced back before leaving.
                changed = [mode for mode in original_modes
                           if mode is not None and mode not in (units_cmd, 'G90', 'G94')]
                for mode in changed:
                    step(mode)
                self._emit_edge_probe_result(dict(evidence, kind='failed'))
                return False

            # Where the next probe starts. The return move has 4 decimals, so GRBL ends at most some steps
            # from `start`: the PRB record is compared with the position proven after the return.
            pose = start
            for index, direction in enumerate(directions):
                axis = direction[0]
                sign = 1.0 if direction.endswith('plus') else -1.0
                primary_start = start[0] if axis == 'x' else start[1]
                target = primary_start + sign * distance
                command = 'G38.2 %s%.4f F%.4f' % (axis.upper(), target, feed)
                text = step(command, timeout=probe_timeout)
                primary_axis = 0 if axis == 'x' else 1
                held = list(pose)
                held[primary_axis] = start[primary_axis]
                position = self._al_check_axis_probe_reply(
                    command, text, direction, held, distance, offset, scale, report_setting == 1.0)
                expected = [None, None, None]
                expected[1 - primary_axis] = start[1 - primary_axis]
                expected[2] = start[2]
                stopped = check_frame(True, tuple(expected))
                # Deceleration may carry the probe past the contact, further along
                # the approach, but not back behind it (past one report/motor step).
                # The E-Cut adapter backs off itself: there up to that retract behind.
                beyond = (stopped[primary_axis] - position[primary_axis]) * sign
                tolerance = resolution + motor_limits[primary_axis] + 1e-9
                if beyond < -(auto_retract + tolerance) or (auto_retract and beyond > tolerance):
                    raise _GrblProbeAbort(command, text, 'probe_invalid')
                staged[direction] = position

                # Pull off the contact along the approach axis, then lift to the safe Z.
                # A pull-off past the known-free start can cross the opposite wall of a
                # small hole at the probing Z, so bound it by the travel to the start.
                travelled = ((position[0] if axis == 'x' else position[1])
                             - primary_start) * sign
                tolerance = 1e-6 * max(1.0, abs(primary_start), abs(target), distance)
                if travelled <= tolerance:
                    raise _GrblProbeAbort(command, text, 'probe_invalid')
                safe_pulloff = min(pulloff, travelled)
                if safe_pulloff < pulloff - tolerance:
                    self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                        "The pull-off is limited to the contact-to-start travel. "
                        "The probe does not cross the opposite wall."))
                endpoint = (position[0] if axis == 'x' else position[1]) - sign * safe_pulloff
                if safe_pulloff >= travelled - tolerance:
                    endpoint = primary_start
                if axis == 'x':
                    step('G0 X%.4f' % endpoint, release=True)
                else:
                    step('G0 Y%.4f' % endpoint, release=True)
                step('G4 P0', timeout=120.0)
                pulloff_pose = [start[0], start[1], start[2]]
                pulloff_pose[primary_axis] = endpoint
                check_frame(False, tuple(pulloff_pose))
                step('G0 Z%.4f' % travel_z)
                step('G4 P0', timeout=120.0)
                # The lift must be attained before any lateral travel at probing Z.
                check_frame(False, (pulloff_pose[0], pulloff_pose[1], travel_z))

                if index + 1 < len(directions):
                    # return to the starting point at the safe Z, then to the probing Z
                    step('G0 X%.4f Y%.4f' % (start[0], start[1]))
                    step('G4 P0', timeout=120.0)
                    check_frame(False, (start[0], start[1], travel_z))
                    step('G0 Z%.4f' % start[2])
                    step('G4 P0', timeout=120.0)
                    pose = check_frame(False, start)
            with self._grbl_op_lock:
                if not self._grbl_active_locked(op) or self._grbl_safety_generation != op.safety_generation:
                    raise _GrblProbeAbort('G4 P0', '', 'cancelled')

            frame = (active_wcs, offset, report_setting == 1.0)
            if len(directions) == 4:
                x_plus, x_minus = staged['xplus'][0], staged['xminus'][0]
                y_plus, y_minus = staged['yplus'][1], staged['yminus'][1]
                tolerance = 1e-6 * max(1.0, abs(x_plus), abs(x_minus), abs(y_plus), abs(y_minus),
                                       distance)
                if x_plus - x_minus <= tolerance or y_plus - y_minus <= tolerance:
                    raise _GrblProbeAbort('centre', _(
                        'The opposed contacts are inverted or coincident. No centre was calculated.'),
                        'probe_invalid')
                if not (x_minus + tolerance < start[0] < x_plus - tolerance and
                        y_minus + tolerance < start[1] < y_plus - tolerance):
                    raise _GrblProbeAbort('centre', _(
                        'The probing start point is outside the measured hole. '
                        'No centre was calculated.'), 'probe_invalid')
                result = dict(evidence, kind='center', contacts=staged,
                              center=((x_plus + x_minus) / 2.0, (y_plus + y_minus) / 2.0),
                              frame=frame)
            else:
                result = dict(evidence, kind='edge', contacts=staged,
                              contact=staged[directions[0]], frame=frame)

            # No motion follows: restore the units/distance/feed mode that the probe forced.
            for mode in original_modes:
                if mode is not None and mode not in (units_cmd, 'G90', 'G94'):
                    step(mode)
        except _GrblProbeAbort as abort:
            # Recovery writes use the same guard as the normal path; never guess a
            # retract after units or spindle evidence became unsafe.
            try:
                guard()
            except _GrblProbeAbort as changed:
                abort = changed
            unsafe = abort.status in ('units_changed', 'spindle_active')
            if unsafe:
                self.app.inform.emit('[ERROR_NOTCL] %s' % abort.text)
                if motion_started:
                    self._grbl_hold_for_recovery()
            elif abort.status in ('error', 'modes_not_confirmed') and modes_ok:
                self.app.inform.emit('[ERROR_NOTCL] %s: %s -> %s' % (
                    _("GRBL refused a command"), abort.command, grbl_reply_error(abort.text) or abort.text))
                try:
                    if (abort.status == 'error' and abort.command.startswith('G38.2')
                            and self._grbl_error_block(op, abort.text)):
                        step('', timeout=5.0)
                    step('G0 Z%.4f' % travel_z, timeout=30.0)
                    step('G4 P0', timeout=120.0)
                except _GrblProbeAbort as recovery_abort:
                    self.app.inform.emit('[ERROR_NOTCL] %s' % recovery_abort.text)
                    self._grbl_hold_for_recovery()
            else:
                self._grbl_handle_abort(op, abort, None, False)
            changed_modes = [mode for mode in (original_modes or ())
                             if mode is not None and mode not in (units_cmd, 'G90', 'G94')]
            if changed_modes and modes_ok:
                # A controller that refused a command is still responsive and Idle, and
                # the safety retract has run: put the original modes back. In alarm, hold,
                # reset, disconnect or cancel the modes cannot be restored safely; say so.
                if abort.status == 'error' and self._grbl_recovery is None and not op.failed and not unsafe:
                    try:
                        for mode in changed_modes:
                            step(mode)
                    except _GrblProbeAbort as recovery_abort:
                        self.app.inform.emit('[ERROR_NOTCL] %s' % recovery_abort.text)
                        self._grbl_hold_for_recovery()
                else:
                    self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                        "The original units, distance and feed mode were not restored. "
                        "Reset GRBL before relying on its modal state."))
            self._emit_edge_probe_result(dict(evidence, kind='failed'))
            return False
        except ValueError as err:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (
                _("Could not read the GRBL work position"), str(err)))
            changed = [mode for mode in (original_modes or ())
                       if mode is not None and mode not in (units_cmd, 'G90', 'G94')]
            try:
                guard()
                if motion_started and offset is not None:
                    step('G0 Z%.4f' % travel_z, timeout=30.0)
                    step('G4 P0', timeout=120.0)
                if modes_ok and self._grbl_recovery is None and not op.failed:
                    for mode in changed:
                        step(mode)
            except _GrblProbeAbort as recovery_abort:
                self.app.inform.emit('[ERROR_NOTCL] %s' % recovery_abort.text)
                if motion_started:
                    self._grbl_hold_for_recovery()
            self._emit_edge_probe_result(dict(evidence, kind='failed'))
            return False

        self.app.inform.emit('%s' % _("Finished probing."))
        self._emit_edge_probe_result(result)
        return True

    def _al_check_axis_probe_reply(self, command, text, direction, start, distance, offset, scale, report_inches):
        """
        Check the reply of 1 directional G38.2 move.

        :return: the contact (x, y, z) in the active work frame and application units.
        :raises _GrblProbeAbort: 'probe_failed' if a finite record proves no contact;
            'probe_invalid' if the record is malformed/nonfinite, does not lie on the
            commanded ray, or travels farther than `distance`.
        """
        x, y, z = self._al_probe_record(command, text, offset, scale)
        axis = direction[0]
        sign = 1.0 if direction.endswith('plus') else -1.0
        if axis == 'x':
            primary, primary_start, other, other_start = x, start[0], y, start[1]
        else:
            primary, primary_start, other, other_start = y, start[1], x, start[0]
        tolerance = 1e-6 * max(1.0, abs(primary_start), abs(primary), distance)
        travelled = (primary - primary_start) * sign
        if travelled <= tolerance or abs(primary - primary_start) > distance + tolerance:
            raise _GrblProbeAbort(command, text, 'probe_invalid')
        # Status and PRB are rounded independently, to three mm or four inch decimals: 1 report step apart.
        resolution = (0.0001 if report_inches else 0.001) * scale
        if abs(other - other_start) > resolution + 1e-9 or abs(z - start[2]) > resolution + 1e-9:
            raise _GrblProbeAbort(command, text, 'probe_invalid')
        return x, y, z

    def _al_probe_record(self, command, text, offset, scale):
        """
        Check 1 PRB record and convert it from machine report units into the active
        work frame and application units.

        :return: (x, y, z).
        :raises _GrblProbeAbort: as _al_check_probe_reply().
        """
        try:
            results = parse_grbl_probe_output(text)
        except ValueError:
            # Validate the numeric record separately from its contact flag. A bad
            # number is uncertainty, not evidence that GRBL entered Alarm.
            records = [line.strip() for line in text.splitlines() if line.strip().startswith('[PRB:')]
            if len(records) == 1 and records[0].endswith(':0]'):
                try:
                    valid = parse_grbl_probe_output(records[0][:-3] + ':1]')
                except ValueError:
                    valid = []
                if len(valid) == 1:
                    raise _GrblProbeAbort(command, text, 'probe_failed')
            raise _GrblProbeAbort(command, text, 'probe_invalid')
        if len(results) != 1:
            raise _GrblProbeAbort(command, text, 'probe_invalid')

        mx, my, mz = results[0]
        ox, oy, oz = offset[:3]
        position = ((mx - ox) * scale, (my - oy) * scale, (mz - oz) * scale)
        if not all(math.isfinite(value) for value in position):
            raise _GrblProbeAbort(command, text, 'probe_invalid')
        return position

    def _grbl_read_live_frame(self, op, units_cmd):
        """
        Read the frame of GRBL as _grbl_probe_run() does, with no motion and no mode command:
        $$ ($13), $G (units, G90, G94, active WCS) and $# (work offset), then a status report
        that must be Idle. Call it only when the last status was Idle. A worker thread; no widgets.

        :param units_cmd: 'G20' or 'G21': the units of the height map.
        :return: {'frame': (active_wcs, offset, report_inches)}, or {'error': text} (the text is for the
            user), with 'cancelled': True if the operation was stopped.
        """
        def step(command):
            text, status = self._grbl_transact(op, command, timeout=5.0, echo=False)
            if status != 'ok':
                raise _GrblProbeAbort(command, text, status)
            return text

        try:
            report_setting = parse_grbl_setting(step('$$'), 13)
            self._grbl_report_inches = report_setting == 1.0 if report_setting in (0.0, 1.0) else None
            if report_setting not in (0.0, 1.0):
                return {'error': _("GRBL did not report the setting $13. The levelled job was not started.")}
            gc_text = step('$G')
            if not grbl_modes_confirmed(gc_text, units_cmd):
                return {'error': _(
                    "GRBL is not in the units of the height map, or not in G90/G94. "
                    "The levelled job was not started.")}
            active_wcs = parse_grbl_active_wcs(gc_text)
            offset_text = step('$#')
            offset = parse_grbl_work_offset(offset_text, active_wcs)
            # The combined work offset permits an absent TLO; restart needs an actual record.
            tlo = (parse_grbl_offsets(offset_text)['TLO']
                   if any(line.strip().startswith('[TLO:') for line in offset_text.splitlines()) else None)
            state = parse_grbl_status_state(self._grbl_query_status(op))
        except _GrblProbeAbort as abort:
            if abort.status == 'cancelled' or op.cancel.is_set():
                return {'error': _("The Start was stopped."), 'cancelled': True}
            return {'error': '%s: %s %s' % (
                _("Could not read the machine frame of GRBL"), abort.command, abort.text or abort.status)}
        except ValueError as err:
            return {'error': '%s: %s' % (_("Could not read the GRBL work offset"), str(err))}
        if op.cancel.is_set():
            return {'error': _("The Start was stopped."), 'cancelled': True}
        if state != 'Idle':
            return {'error': '%s: %s.' % (_("GRBL must be Idle to start the job. State"), state or _("no answer"))}
        modal = parse_grbl_modal(gc_text)
        return {'frame': (active_wcs, offset, report_setting == 1.0), 'tlo': tlo,
                'modes': (modal['plane'], modal['motion_mode'])}

    def _al_check_probe_reply(self, command, text, expected_key, points, tol, offset, scale):
        """
        Check the reply of 1 G38.2 move.

        :return: the height (app units) for expected_key.
        :raises _GrblProbeAbort: 'probe_failed' if a finite record proves no contact;
            'probe_invalid' if the record is malformed/nonfinite or not unique,
            or if the record is not at the commanded point.
        """
        x, y, z = self._al_probe_record(command, text, offset, scale)
        if match_nearest_point(points, x, y, tol) != expected_key:
            raise _GrblProbeAbort(command, text, 'probe_invalid')
        return z

    def _grbl_hold_for_recovery(self):
        """Feed hold now; the machine needs a reset and a home cycle."""
        with self._grbl_op_lock:
            self._grbl_failure_locked(self._grbl_op, 'probe_invalid')

    def _grbl_restore_modes(self, op, modes):
        """
        Put back the units/distance/feed modes that a probe forced.

        Call it only on a responsive, Idle controller, and only after the safety retract,
        so the retract still runs in the units it was computed in.

        :return: True when every mode was acknowledged; otherwise the machine is in hold.
        """
        for mode in modes:
            text, status = self._grbl_transact(op, mode)
            if status == 'ok':
                continue
            if status != 'cancelled':
                self._grbl_hold_for_recovery()
                self.app.inform.emit('[ERROR_NOTCL] %s: %s. %s' % (
                    _("The original GRBL modes could not be restored"),
                    grbl_reply_error(text) or status, self._grbl_recovery_text()))
            return False
        return True

    def _grbl_error_block(self, op, text):
        """
        :param text: the reply of the refused line.
        :return: True if an empty line is due: grblHAL can refuse each G-code line after an 'error:N'
            until an empty line. Never for an alarm or outside Idle.
        """
        if not self._grbl_grblhal or not (grbl_reply_error(text) or '').lower().startswith('error:'):
            return False
        return parse_grbl_status_state(self._grbl_query_status(op)) == 'Idle'

    def _grbl_retract(self, op, travel_z):
        """
        Lift Z to travel_z. Call it only after the units and G90 are confirmed.

        :return: True only after the accepted move physically completed.
        """
        status = 'ok'
        if self._grbl_grblhal:
            # grblHAL refuses each G-code line after an error until an empty line
            text, status = self._grbl_transact(op, '', timeout=5.0, echo=False)
        if status == 'ok':
            text, status = self._grbl_transact(op, 'G0 Z{0:.4f}'.format(travel_z), timeout=30.0)
        if status == 'ok':
            text, status = self._grbl_transact(op, 'G4 P0', timeout=120.0)
            if status == 'ok':
                return True
        if status == 'cancelled':
            return False
        self._grbl_hold_for_recovery()
        self.app.inform.emit('[ERROR_NOTCL] %s: %s. %s' % (
            _("The Z retract failed"), grbl_reply_error(text) or status, self._grbl_recovery_text()))
        return False

    def _grbl_handle_abort(self, op, abort, travel_z, modes_ok):
        """Tell the user why the probing run stopped, and make the machine safe."""
        status = abort.status
        if status == 'cancelled':
            # Stop, Reset or a disconnect already sent the hold or the reset
            text = _("Probing was stopped.")
            if self._grbl_recovery is not None:
                text += ' ' + self._grbl_recovery_text()
            self.app.inform.emit('[WARNING_NOTCL] %s' % text)
            return

        if status == 'spindle_active':
            self.app.inform.emit('[ERROR_NOTCL] %s' % abort.text)
            return

        if status == 'not_idle':
            self.app.inform.emit('[ERROR_NOTCL] %s: %s. %s' % (
                _("GRBL state"), abort.text, _("GRBL must be Idle before probing. Reset or home GRBL.")))
            return

        if status == 'unknown_units':
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "GRBL did not report setting $13 (report units). Probing was not started."))
            return

        if status == 'already_triggered':
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "The probe was already touching at the start. Raise the tool and try again."))
            return

        if status == 'below_depth':
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "The tool is at or below the probe depth. Raise it and try again."))
            return

        if status == 'no_position':
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "GRBL did not report a position. Probing was not started."))
            return

        if status in ('timeout', 'probe_invalid', 'port_error'):
            # the machine state is not known: stop the motion now
            self._grbl_hold_for_recovery()
            self.app.inform.emit('[ERROR_NOTCL] %s: %s (%s). %s' % (
                _("Probing stopped"), abort.command, status, self._grbl_recovery_text()))
            if status == 'probe_invalid' and abort.text:
                self.app.inform.emit('[ERROR_NOTCL] %s' % abort.text)
            return

        if status == 'probe_failed' or 'alarm' in (abort.text or '').lower():
            # GRBL is in alarm: it accepts no motion until a reset
            with self._grbl_op_lock:
                self._grbl_failure_locked(op, status, abort.text)
            self.app.inform.emit('[ERROR_NOTCL] %s: %s. %s' % (
                _("The probe did not touch the surface or GRBL is in alarm"), abort.command,
                self._grbl_recovery_text()))
            return

        # 'error' or 'modes_not_confirmed': GRBL refused a command
        self.app.inform.emit('[ERROR_NOTCL] %s: %s -> %s' % (
            _("GRBL refused a command"), abort.command, grbl_reply_error(abort.text) or abort.text))
        if modes_ok:
            self._grbl_retract(op, travel_z)
        else:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "No Z retract was sent, because the units and the distance mode were not confirmed."))
