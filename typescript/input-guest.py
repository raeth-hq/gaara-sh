"""Runs in the sandbox with python3 -ISB -c. Arguments never become source."""

import base64
import json
import os
import socket
import stat
import sys
import time

if __name__ == "__main__":
    action, identifier = sys.argv[1:3]
    folder = "/tmp/.gaara-" + identifier
    address = folder + "/in"


def send(request):
    until = time.monotonic() + (1 if request[0] == "open" else 0)
    while True:
        try:
            info = os.lstat(folder)
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o700):
                return "occupied"
            if not stat.S_ISSOCK(os.lstat(address).st_mode):
                return "occupied"
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(3)
                client.connect(address)
                client.sendall(json.dumps(request).encode())
                client.shutdown(socket.SHUT_WR)
                with client.makefile("rb") as stream:
                    return json.loads(stream.readline(256))
        except (FileNotFoundError, ConnectionRefusedError):
            if time.monotonic() >= until:
                if request[0] == "open":
                    return "occupied" if os.path.lexists(folder) else "absent"
                return "closed"
            time.sleep(0.02)


if __name__ == "__main__" and action == "send":
    try:
        print(json.dumps(send(sys.argv[3:])))
    except (OSError, ValueError):
        print('"retry"')
    sys.exit(0)


# Runner
import errno
import fcntl
import select
import signal
import struct
import termios

TICK = 5
TICKS = 24
LIMIT = 1024 * 1024


def resize(fd, cols, rows):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", int(rows), int(cols), 0, 0))


def launch(argv, cols, rows):
    if cols:
        master, child = os.openpty()
        resize(child, cols, rows)
        os.environ.setdefault("TERM", "xterm-256color")
    else:
        child, master = os.pipe()
    pid = os.fork()
    if not pid:
        os.close(master)
        if cols:
            os.setsid()
            fcntl.ioctl(child, termios.TIOCSCTTY, 0)
        for fd in range(3 if cols else 1):
            os.dup2(child, fd)
        os.close(child)
        for sig in (signal.SIGINT, signal.SIGPIPE, signal.SIGTERM):
            signal.signal(sig, signal.SIG_DFL)
        try:
            os.execvp(argv[0], argv)
        except FileNotFoundError:
            os._exit(127)
        except OSError:
            os._exit(126)
    os.close(child)
    os.set_blocking(master, False)
    return pid, master


class Input:
    def __init__(self, fd, terminal):
        self.fd = fd
        self.terminal = terminal
        self.buffer = bytearray()
        self.closed = False
        self.position = 0
        self.writer = self.last = None
        self.writer_ticks = 0
        self.ticks = 0

    def close(self):
        if not self.closed:
            self.closed = True
            if self.terminal:
                # Flush a partial line, then send end-of-file at a line boundary.
                self.buffer.extend(b"\x04\x04")
        if not self.terminal and not self.buffer and self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def accept(self, request):
        op = request[0]
        if op == "write":
            _, token, start, final, content = request
            offset = int(start)
            if self.last == (token, offset):
                return self.position
            if self.closed:
                return "closed"
            if self.writer not in (None, token) or offset != self.position:
                return "conflict"
            self.ticks = self.writer_ticks = 0
            chunk = base64.b64decode(content, validate=True)
            if len(self.buffer) + len(chunk) > LIMIT:
                return "busy"
            self.buffer.extend(chunk)
            self.last = token, offset
            self.position += len(chunk)
            self.writer = None if final == "1" else token
        elif self.closed:
            return "closed"
        elif op == "close":
            if self.writer or int(request[1]) != self.position:
                return "conflict"
            self.close()
        elif op == "resize":
            if not self.terminal:
                return "unsupported"
            resize(self.fd, *request[1:])
        elif op not in ("open", "beat"):
            return "unsupported"
        self.ticks = 0
        return self.position

    def flush(self):
        try:
            sent = os.write(self.fd, self.buffer[:65536])
            del self.buffer[:sent]
        except BlockingIOError:
            return
        except OSError:
            self.buffer.clear()
            self.closed = True
        if self.closed:
            self.close()

    def output(self):
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return False
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            data = b""
        if not data:
            os.close(self.fd)
            self.fd = None
            self.closed = True
            self.buffer.clear()
            return False
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return True


def serve(server, channel):
    with server.accept()[0] as client:
        try:
            client.settimeout(1)
            with client.makefile("rb") as stream:
                request = json.loads(stream.readline(30000))
            result = channel.accept(request)
            client.sendall(json.dumps(result).encode() + b"\n")
        except (ValueError, OSError, IndexError, TypeError):
            # The sender can repeat the same position after a lost reply.
            pass


def run(server, argv, cols, rows):
    # The engine signals every process in the group. Stay alive to drain
    # terminal output while the program handles TERM during the grace period.
    signal.signal(signal.SIGTERM, lambda *_: None)
    pid, fd = launch(argv, cols, rows)
    channel = Input(fd, bool(cols))
    last = time.monotonic()
    while True:
        now = time.monotonic()
        if now - last >= TICK:
            # A suspended VM counts at most one tick when it comes back.
            last = now
            channel.ticks += 1
            # A killed writer must not hold the channel forever while another
            # client keeps it alive. Outlast the 30-second progress timeout.
            if channel.writer:
                channel.writer_ticks += 1
                if channel.writer_ticks >= 8:
                    channel.writer = None
            if channel.ticks >= TICKS:
                channel.close()
        read = [server]
        if cols and channel.fd is not None:
            read.append(channel.fd)
        write = [channel.fd] if channel.buffer else []
        ready, writable, _ = select.select(read, write, [], 0.05)
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            while cols and channel.fd is not None and channel.output():
                pass
            return os.waitstatus_to_exitcode(status)
        if server in ready:
            serve(server, channel)
        if channel.fd in ready:
            channel.output()
        if channel.fd in writable:
            channel.flush()


def main():
    os.mkdir(folder, 0o700)
    try:
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(address)
            server.listen(8)
            return run(server, sys.argv[5:], *map(int, sys.argv[3:5]))
    finally:
        try:
            os.unlink(address)
        except FileNotFoundError:
            pass
        os.rmdir(folder)


if __name__ == "__main__":
    try:
        code = main()
    except (ValueError, OSError):
        sys.exit(126)
    if code < 0:
        if -code not in (signal.SIGKILL, signal.SIGSTOP):
            signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    sys.exit(code)
