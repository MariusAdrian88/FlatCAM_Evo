"""VT screen state, loaded only when opening a system terminal."""

import re
from collections import deque

import pyte


class TerminalScreen(pyte.Screen):
    def __init__(self, columns, lines, send):
        self.send = send
        self.history = deque(maxlen=5000)
        self.primary = None
        self.pending = ""
        self.history_added = 0  # lines ever pushed into history, for keeping a scrolled view still
        super().__init__(columns, lines)
        self.stream = pyte.Stream(self)

    def write_process_input(self, data):
        self.send(data)

    def index(self):
        margins = self.margins
        if (self.primary is None and (margins is None or margins.top == 0)
                and self.cursor.y == (margins.bottom if margins else self.lines - 1)):
            self.history.append(self.buffer[0])
            self.history_added += 1
        super().index()

    def set_mode(self, *modes, **kwargs):
        if kwargs.get("private") and {47, 1047, 1049}.intersection(modes) and self.primary is None:
            self.primary = pyte.Screen(self.columns, self.lines)
            self._swap_buffers()
        super().set_mode(*modes, **kwargs)

    def reset_mode(self, *modes, **kwargs):
        if kwargs.get("private") and {47, 1047, 1049}.intersection(modes) and self.primary is not None:
            self._swap_buffers()
            self.primary = None
        super().reset_mode(*modes, **kwargs)

    def _swap_buffers(self):
        for name in ("buffer", "cursor", "margins", "savepoints", "tabstops"):
            value = getattr(self, name)
            setattr(self, name, getattr(self.primary, name))
            setattr(self.primary, name, value)

    def resize(self, lines=None, columns=None):
        for screen in (self, self.primary):
            if screen is None:
                continue
            if lines and lines < screen.lines:
                # pyte clips from the top. Drop rows below the cursor first so
                # docking a freshly opened shell doesn't erase its prompt.
                shift = max(0, screen.cursor.y + 1 - lines)
                if screen is self.primary or (screen is self and self.primary is None):
                    for y in range(shift):
                        self.history.append(screen.buffer[y])
                    self.history_added += shift
                kept = {y - shift: row for y, row in screen.buffer.items()
                        if shift <= y < shift + lines}
                screen.buffer.clear()
                screen.buffer.update(kept)
                screen.cursor.y -= shift
                screen.lines = lines
                screen.set_margins()
            pyte.Screen.resize(screen, lines, columns)
            screen.cursor.x = min(screen.cursor.x, screen.columns - 1)

    # Keep incomplete sequences between PTY reads. pyte doesn't recognize
    # secondary DA, keyboard protocol probes, or OSC palette queries.
    _escape = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|"
                         r"[P_^].*?\x1b\\|[^\[\]P_^])", re.S)

    def feed(self, text):
        text = self.pending + text
        self.pending = ""
        offset = 0
        while (start := text.find("\x1b", offset)) >= 0:
            self.stream.feed(text[offset:start])
            match = self._escape.match(text, start)
            if not match:
                self.pending = text[start:] if len(text) - start < 65536 else ""
                return
            sequence = match.group()
            offset = match.end()
            if sequence.endswith("m") and ":" in sequence:
                sequence = re.sub(r"([34]8):2:(?:0?:)?(\d+):(\d+):(\d+)",
                                  r"\1;2;\2;\3;\4", sequence)
            if sequence in ("\x1b[>c", "\x1b[>0c"):
                self.send("\x1b[>0;10;1c")
            elif sequence.startswith(("\x1b]10;?", "\x1b]11;?")):
                color = "dddd/dddd/dddd" if sequence[3] == "0" else "1818/1818/1818"
                self.send(sequence[:5] + "rgb:" + color + "\x1b\\")
            elif sequence == "\x1b[18t":
                self.send(f"\x1b[8;{self.lines};{self.columns}t")
            elif sequence.startswith(("\x1b]", "\x1bP", "\x1b_", "\x1b^")):
                continue
            elif sequence.startswith("\x1b[?") and sequence[-1] not in "hlJK":
                continue
            elif sequence.startswith("\x1b[") and (
                    sequence[-1] not in self.stream.csi or any(c in sequence for c in ">!:$<=")):
                continue
            else:
                self.stream.feed(sequence)
        self.stream.feed(text[offset:])
