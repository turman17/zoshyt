"""Run a command as if we were not there, and keep a copy of its output."""

import fcntl
import os
import select
import signal
import stat
import struct
import subprocess
import termios
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from types import FrameType

KEPT = 500_000  # bytes of the start of the output, and as many of its end
LEFT_BEHIND = 1.0  # seconds
_PIECE = 1 << 16


@dataclass(frozen=True)
class Ran:
    code: int  # as in a shell: 128 + the signal for a killed command
    seconds: float
    interrupted: bool  # by Ctrl+C
    output: bytes  # stdout and stderr in the order they arrived; the middle of a long one is cut
    missing: int  # bytes that were cut


def run(command: Sequence[str]) -> Ran:
    """Run a command with our input and output. Call it from the main thread.

    Raises OSError if the command cannot be started.

    - Its output goes through pipes, and each byte is passed on at once. So it can see that it does
      not write to a terminal.
    - If our stdout and stderr are the same, as after `2>&1` or in a terminal, it gets one pipe for
      both, and the order stays. Else it gets two, and what it writes to them at the same moment
      can arrive in another order. After `>a 2>a`, where each would overwrite the other, all is
      kept.
    - Ctrl+C reaches it from the terminal, as it is in our process group; we only wait for its end.
      A SIGINT sent to our process alone is not passed on: it looks the same to us, and passing it
      on could deliver Ctrl+C twice. SIGTERM and SIGHUP are passed on. Signals that we ignore, it
      ignores too.
    - If our reader closes, as `| head` does, the pipe of the command closes too, and its next
      write fails. A slow reader slows the command down.
    - Processes that it leaves behind are waited for at most a second. What they write later is
      lost, and the write fails: send the output of a server that is to stay to a file.
    """
    return _Run().run(command)


class _Copy:
    def __init__(self) -> None:
        self.size = 0
        self._start = bytearray()
        self._end = bytearray()

    def add(self, data: bytes) -> None:
        self.size += len(data)
        room = KEPT - len(self._start)
        self._start += data[:room]
        self._end += data[room:]
        if len(self._end) > 4 * KEPT:
            del self._end[:-KEPT]

    def finish(self) -> tuple[bytes, int]:
        start, end = bytes(self._start), bytes(self._end)
        if self.size <= 2 * KEPT:
            return start + end, 0
        end = end[-KEPT - 1 :]  # with the byte before, which can be a line end
        # Cut at line ends, unless a very long line is in the way.
        near = KEPT // 10
        start = start[: start.rfind(b"\n", KEPT - near) + 1] or start
        end = end[(end.find(b"\n", 0, near) + 1) or 1 :]
        missing = self.size - len(start) - len(end)
        line = f"… {missing:,} bytes of the output are missing here …\n".encode()
        return start + (b"" if start.endswith(b"\n") else b"\n") + line + end, missing


class _Stream:
    """One output of the command: where it comes from, and where it goes."""

    def __init__(self, source: int, target: int) -> None:
        self.source = source
        self.target = target
        self.read = 0  # bytes
        self.owed: int | None = None  # bytes until the end of the command; None while it runs
        self.done = False


class _Run:
    def __init__(self) -> None:
        self._lock = threading.Lock()  # for the copy and the streams
        self._copy = _Copy()
        self._signals: list[int] = []
        self._deadline = 0.0
        self._moved = 0.0  # when a byte was last passed on
        self._abandoned = False

    def run(self, command: Sequence[str]) -> Ran:
        shared = _same_destination(1, 2)  # before our own pipes can take the number of a closed one
        # Signals and threads wake us through this pipe, so that none comes just before we sleep.
        wake, self._waker = os.pipe()
        os.set_blocking(self._waker, False)
        # Closed at the end of the command, which wakes the threads.
        self._running, running = os.pipe()
        handlers = {}
        previous = signal.set_wakeup_fd(self._waker, warn_on_full_buffer=False)
        try:
            for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                if signal.getsignal(number) != signal.SIG_IGN:
                    handlers[number] = signal.signal(number, self._on_signal)
            began = time.monotonic()
            process, streams = self._start(command, shared)
            for stream in streams:
                threading.Thread(target=self._pass_on, args=[stream], daemon=True).start()
            waiter = threading.Thread(target=self._wait, args=[process], daemon=True)
            waiter.start()

            interrupted = stopped = False
            while True:
                ended = process.returncode is not None
                while self._signals:
                    number = self._signals.pop(0)
                    if number == signal.SIGINT:
                        interrupted = True
                    else:
                        stopped = True
                        process.send_signal(number)
                if ended:
                    break
                os.read(wake, 4096)
            seconds = time.monotonic() - began
            waiter.join()  # it still wakes us, and we close that pipe

            with self._lock:
                self._moved = time.monotonic()
                self._deadline = self._moved + LEFT_BEHIND
                for stream in streams:
                    stream.owed = stream.read + (0 if stream.done else _waiting(stream.source))
            os.close(running)
            running = -1
            self._drain(wake, streams, stopped)
        finally:
            for number, handler in handlers.items():
                signal.signal(number, handler)
            signal.set_wakeup_fd(previous)
            if running >= 0:
                os.close(running)
            if not self._abandoned:  # else a thread still uses them
                for fd in (wake, self._waker, self._running):
                    os.close(fd)
        code = process.returncode
        with self._lock:
            output, missing = self._copy.finish()
        return Ran(
            code=128 - code if code < 0 else code,
            seconds=seconds,
            interrupted=interrupted or code == -signal.SIGINT,
            output=output,
            missing=missing,
        )

    def _on_signal(self, number: int, frame: FrameType | None) -> None:
        self._signals.append(number)

    def _start(
        self, command: Sequence[str], shared: bool
    ) -> tuple[subprocess.Popen[bytes], list[_Stream]]:
        pipes = [os.pipe() for _ in range(1 if shared else 2)]
        try:
            # The command also gets the files that a shell opened for it, as in `diff <(a) <(b)`.
            process = subprocess.Popen(
                command, stdout=pipes[0][1], stderr=pipes[-1][1], close_fds=False
            )
        except BaseException:
            for source, _ in pipes:
                os.close(source)
            raise
        finally:
            for _, end in pipes:
                os.close(end)
        return process, [_Stream(source, n) for n, (source, _) in enumerate(pipes, 1)]

    def _drain(self, wake: int, streams: list[_Stream], stopped: bool) -> None:
        """Wait until all is passed on. After a signal, give up on a reader that takes nothing."""
        while not self._all_done(streams):
            select.select([wake], [], [], LEFT_BEHIND / 4 if stopped else None)
            stopped = stopped or bool(self._signals)
            if stopped and time.monotonic() - self._moved > LEFT_BEHIND:
                with self._lock:
                    self._abandoned = not all(stream.done for stream in streams)
                return
            if select.select([wake], [], [], 0)[0]:
                os.read(wake, 4096)

    def _all_done(self, streams: list[_Stream]) -> bool:
        with self._lock:  # a thread that is done has also woken us
            return all(stream.done for stream in streams)

    # In threads

    def _wake(self) -> None:
        try:
            os.write(self._waker, b"\0")
        except BlockingIOError:
            pass  # it is full, so we are awake

    def _wait(self, process: subprocess.Popen[bytes]) -> None:
        process.wait()
        self._wake()

    def _pass_on(self, stream: _Stream) -> None:
        try:
            for data in iter(lambda: self._read(stream), b""):
                self._write(stream.target, data)
        except OSError:
            pass  # our reader is gone; closing the pipe tells the command
        finally:
            with self._lock:
                os.close(stream.source)
                stream.done = True
                if not self._abandoned:
                    self._wake()

    def _read(self, stream: _Stream) -> bytes:
        """Return the next bytes, or none at the end or if our reader is gone."""
        poll = select.poll()
        poll.register(stream.source, select.POLLIN)
        if stream.owed is None:
            poll.register(self._running, select.POLLIN)
        if stat.S_ISFIFO(os.fstat(stream.target).st_mode):
            poll.register(stream.target, select.POLLHUP)
        while True:
            left = None if stream.owed is None else max(0.0, self._deadline - time.monotonic())
            ready = dict(poll.poll(None if left is None else left * 1000))
            if stream.target in ready:
                return b""
            if self._running in ready:
                poll.unregister(self._running)
                continue
            if left == 0 and (stream.source not in ready or stream.read >= (stream.owed or 0)):
                return b""
            if stream.source in ready:
                with self._lock:
                    if self._abandoned:
                        return b""
                    data = os.read(stream.source, _PIECE)
                    stream.read += len(data)
                    self._copy.add(data)
                return data

    def _write(self, target: int, data: bytes) -> None:
        rest = memoryview(data)
        while rest:
            try:
                rest = rest[os.write(target, rest) :]
                self._moved = time.monotonic()
            except BlockingIOError:
                select.select([], [target], [])


def _same_destination(one: int, other: int) -> bool:
    """Return whether both write to the same file, pipe or terminal; False if that is not known."""
    try:
        for fd in (one, other):
            if fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
                return False
        a, b = os.fstat(one), os.fstat(other)
    except OSError:  # closed
        return False
    # On macOS all network sockets have the number 0.
    return a.st_ino != 0 and (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _waiting(source: int) -> int:
    """Return how many bytes are in a pipe."""
    return struct.unpack("i", fcntl.ioctl(source, termios.FIONREAD, b"\0" * 4))[0]
