"""Keeps one emulator for c64re.vice, and makes sure that nothing of the processes it started is left. You do not run this
yourself.

It is a small process between your program and the emulator. It starts the emulator, and a virtual screen if one is needed.
When your program says so, or ends in any way, also by a crash or "kill -9", its end of the pipe closes. The keeper then
ends the two programs that it started, and removes their private folder. It touches nothing else.

The first line that it reads is the order, in JSON: folder, command, environment, display. It answers with one line when the
emulator has been started or could not be, and with another one when the emulator ends by itself.
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import threading

PATIENCE = 5                    # seconds that the virtual screen gets to end by itself, so that it removes its own files


def say(**answer):
    try:
        print(json.dumps(answer), flush=True)
    except OSError:             # nobody listens any more
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def start_screen(started):
    """Start a virtual screen, which chooses a free number itself. Returns the number."""
    reader, writer = os.pipe()
    try:
        started.append(subprocess.Popen(
            ["Xvfb", "-displayfd", str(writer), "-screen", "0", "1280x1024x24", "-nolisten", "tcp"],
            pass_fds=[writer], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    finally:
        os.close(writer)
    with os.fdopen(reader) as file:
        number = file.readline().strip()
    if not number:
        raise OSError("the virtual screen, Xvfb, did not start")
    return number


def keep(order, started):
    environment = order["environment"]
    if order["display"]:
        try:
            environment["DISPLAY"] = ":" + start_screen(started)
        except FileNotFoundError:
            raise OSError("Xvfb, the virtual screen, is not installed") from None
    with open(os.path.join(order["folder"], "emulator.log"), "wb") as log:
        emulator = subprocess.Popen(order["command"], cwd=order["folder"], env=environment, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT)
    started.append(emulator)
    say(started=emulator.pid)
    threading.Thread(target=lambda: say(ended=emulator.wait()), daemon=True).start()
    sys.stdin.read()            # returns when the pipe closes


def end(started):
    for process in reversed(started):
        if process.args[0] == "Xvfb":
            process.terminate()
            try:
                process.wait(PATIENCE)
                continue
            except subprocess.TimeoutExpired:
                pass
        process.kill()
        process.wait()


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    line = sys.stdin.readline()
    if not line:                # your program ended, or changed its mind, before it gave an order
        return
    order, started = json.loads(line), []
    try:
        keep(order, started)
    except OSError as error:
        say(failed=str(error))
        sys.stdin.read()
    finally:
        end(started)
        shutil.rmtree(order["folder"], ignore_errors=True)


if __name__ == "__main__":
    main()
