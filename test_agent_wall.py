"""Offline tests for agent_wall.py quit handling. No browser: Wall is replaced by a fake. Uses an OS-picked free
127.0.0.1 port (never 47823). Run: python3.11 -I test_agent_wall.py"""
import importlib.util
import socket
import subprocess
import sys
import threading
import time
import types
import unittest
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "agent_wall.py"


def load():
    spec = importlib.util.spec_from_file_location(f"aw_{time.monotonic_ns()}", SRC)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeWall:
    log = []

    def __init__(self):
        self.is_open = False

    def show(self):
        self.is_open = True
        FakeWall.log.append(("show", time.monotonic()))

    def hide(self):
        if self.is_open:
            FakeWall.log.append(("hide", time.monotonic()))
        self.is_open = False

    @property
    def open(self):
        return self.is_open


def get(port, path):
    return urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3).read()


class QuitTests(unittest.TestCase):
    def test_esc_closes_show_when_another_process_serves(self):
        port = free_port()
        code = (f"import importlib.util,sys\nspec=importlib.util.spec_from_file_location('aw',{str(SRC)!r})\n"
                "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)\n"
                f"m.PORT={port}\nsys.argv=['agent_wall.py','serve']\nm.main()\n")
        serve = subprocess.Popen([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE, text=True)
        try:
            serve.stdout.readline()  # printed once it is listening
            aw = load()
            aw.PORT, aw.Wall = port, FakeWall
            t = threading.Thread(target=aw.run, args=("show", 5, 45), daemon=True)
            t.start()
            time.sleep(0.8)
            self.assertTrue(t.is_alive())
            get(port, "/quit")
            t.join(5)
            self.assertFalse(t.is_alive(), "Esc (/quit on the serving process) did not close the show window")
        finally:
            serve.terminate()
            serve.wait(5)

    def test_quit_while_closed_does_not_close_the_next_watch_wall(self):
        aw = load()
        aw.PORT, aw.Wall = free_port(), FakeWall
        FakeWall.log = []
        state = {"n": 0}

        def idle():
            state["n"] += 1
            if state["n"] == 3:
                get(aw.PORT, "/quit")  # Esc in a panel page while the wall is closed
            if state["n"] > 40:
                raise KeyboardInterrupt
            return 0.0 if state["n"] <= 3 else 9999.0  # user active (wall closed) until after the Esc
        aw.idle_seconds = idle
        aw.time = types.SimpleNamespace(time=time.time, sleep=lambda s: time.sleep(0.02))
        aw.run("watch", 0.0001, 45)
        hides = [e for e in FakeWall.log if e[0] == "hide"]
        self.assertEqual(len(hides), 1, FakeWall.log)  # only the final cleanup hide


if __name__ == "__main__":
    unittest.main()
