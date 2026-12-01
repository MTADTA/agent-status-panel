"""Agent wall: a fullscreen "screensaver" showing every coding agent's live activity.

Reads Codex and Claude Code session logs from disk (no model calls, no network
beyond 127.0.0.1). Modes:
  preview  open the wall now; it closes when you touch the keyboard or mouse
  watch    open the wall after --idle minutes without input; close on input
  show     open the wall now and keep it up until Esc (used by the T3 button)
  serve    run only the local server (the T3 "Status" and "Agent wall" buttons); also serves the
           Status view at /status (jobs, transfers and the Mac's load; see status.py)
  stop     stop a running server
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path.home()
CODEX_SESSIONS = HOME / ".codex" / "sessions"
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("AGENT_WALL_PORT") or 47823)
QUIT = threading.Event()  # set by the page's Esc key via /quit
QUITS = [0]  # /quit count on the serving process; a window owner acts only on a rise after it opened
STOP = threading.Event()  # set by /shutdown (`agent_wall.py stop`)
STATUS = [None]  # status.py, loaded the first time the Status view asks for data
TAIL_BYTES = 1_200_000
LINES_PER_AGENT = 60

# Project folders -> labels shown on the wall (longest prefix wins): "projects" in status-config.json.
def load_projects() -> dict:
    try:
        cfg = json.loads((HERE / "status-config.json").read_text())
    except (OSError, ValueError):
        return {}
    return {(HERE / Path(str(k)).expanduser()).resolve(): str(v) for k, v in (cfg.get("projects") or {}).items()}


PROJECTS = load_projects()

SECRET = re.compile(
    r"(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abpr]-[A-Za-z0-9-]{10,}"
    r"|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|(?i:(?:api[_-]?key|token|secret|password)\s*[=:]\s*)\S{6,})"
)


MD_LINK = re.compile(r"\[([^\]]+)\]\((?:<[^>]*>|[^)]*)\)")


def clean(text: str, limit: int = 220) -> str:
    text = SECRET.sub("[redacted]", str(text))
    text = MD_LINK.sub(lambda m: m.group(1), text).replace("**", "").replace("`", "")
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def project_for(cwd: str | None) -> str:
    if not cwd:
        return "Unknown"
    path = Path(cwd)
    best, label = -1, path.name
    for root, name in PROJECTS.items():
        if (path == root or root in path.parents) and len(root.parts) > best:
            best, label = len(root.parts), name
    return label


def tail_lines(path: Path) -> list[str]:
    with path.open("rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        data = f.read().decode("utf-8", "replace")
    lines = data.splitlines()
    return lines[1:] if size > TAIL_BYTES else lines


def first_line(text: str) -> str:
    for line in str(text).splitlines():
        if line.strip():
            return line
    return ""


# --- Codex ---------------------------------------------------------------

CMD_RE = re.compile(r"""cmd\s*:\s*(["'`])((?:\\.|(?!\1).)*)\1""", re.S)


def codex_events(path: Path) -> dict:
    agent = {"provider": "Codex", "model": None, "cwd": None, "lines": [], "done": False}
    with path.open("r", errors="replace") as f:
        for _, raw in zip(range(80), f):  # session_meta / first turn_context
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            p = o.get("payload") or {}
            if o.get("type") in ("session_meta", "turn_context"):
                agent["cwd"] = p.get("cwd") or agent["cwd"]
                agent["model"] = p.get("model") or agent["model"]
    for raw in tail_lines(path):
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        p = o.get("payload") or {}
        t, kind = o.get("timestamp"), p.get("type")
        if o.get("type") == "turn_context":
            agent["model"] = p.get("model") or agent["model"]
            agent["cwd"] = p.get("cwd") or agent["cwd"]
            continue
        if kind == "task_started":
            agent["done"] = False
        elif kind == "task_complete":
            agent["done"] = True
            agent["lines"].append({"t": t, "k": "done", "x": "turn complete"})
        elif kind == "custom_tool_call":
            src = p.get("input") or ""
            m = CMD_RE.search(src)
            x = m.group(2).encode().decode("unicode_escape", "replace") if m else first_line(src)
            agent["lines"].append({"t": t, "k": "cmd", "x": clean(x)})
        elif kind == "function_call":
            args = p.get("arguments") or ""
            try:
                a = json.loads(args)
                x = a.get("cmd") or a.get("command") or args
                if isinstance(x, list):
                    x = " ".join(map(str, x))
            except ValueError:
                x = args
            agent["lines"].append({"t": t, "k": "cmd", "x": clean(f"{p.get('name')}: {x}")})
        elif kind in ("custom_tool_call_output", "function_call_output"):
            out = p.get("output")
            parts = out if isinstance(out, list) else [{"text": out}]
            texts = []
            for item in parts:
                text = str(item.get("text", "") if isinstance(item, dict) else item or "")
                if text.lstrip().startswith("{"):
                    try:
                        obj = json.loads(text)
                        text = str(obj.get("output", text)) if isinstance(obj, dict) else text
                    except ValueError:
                        pass
                texts.append(text)
            body = "\n".join(texts)
            body = body.replace("Script completed", "").replace("Output:", "")
            body = re.sub(r"Wall time [\d.]+ seconds", "", body)
            if first_line(body):
                agent["lines"].append({"t": t, "k": "out", "x": clean(first_line(body), 140)})
        elif kind == "message" and p.get("role") == "assistant":
            text = " ".join(c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict))
            if text.strip():
                agent["lines"].append({"t": t, "k": "say", "x": clean(text, 300)})
    return agent


# --- Claude Code ---------------------------------------------------------

def claude_tool(name: str, inp: dict) -> str:
    if name == "Bash":
        return inp.get("command", "")
    for key in ("file_path", "pattern", "url", "query", "description", "prompt"):
        if inp.get(key):
            return f"{name} {inp[key]}"
    return name


def claude_events(path: Path) -> dict:
    agent = {"provider": "Claude", "model": None, "cwd": None, "lines": [], "done": False}
    for raw in tail_lines(path):
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        typ, t = o.get("type"), o.get("timestamp")
        if typ not in ("assistant", "user"):
            continue
        agent["cwd"] = o.get("cwd") or agent["cwd"]
        msg = o.get("message") or {}
        agent["model"] = msg.get("model") or agent["model"]
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for c in content:
            ct = c.get("type")
            if typ == "assistant" and ct == "tool_use":
                agent["done"] = False
                agent["lines"].append({"t": t, "k": "cmd", "x": clean(claude_tool(c.get("name", ""), c.get("input") or {}))})
            elif typ == "assistant" and ct == "text" and c.get("text", "").strip():
                agent["lines"].append({"t": t, "k": "say", "x": clean(c["text"], 300)})
                agent["done"] = msg.get("stop_reason") == "end_turn"
            elif typ == "user" and ct == "tool_result":
                body = c.get("content")
                if isinstance(body, list):
                    body = " ".join(i.get("text", "") for i in body if isinstance(i, dict))
                if first_line(body or ""):
                    agent["lines"].append({"t": t, "k": "err" if c.get("is_error") else "out", "x": clean(first_line(body), 140)})
    return agent


# --- Feed ----------------------------------------------------------------

def recent(root: Path, pattern: str, since: float) -> list[Path]:
    if not root.exists():
        return []
    return [p for p in root.glob(pattern) if p.stat().st_mtime >= since]


def feed(window_min: float) -> dict:
    now = time.time()
    since = now - window_min * 60
    files = [(p, codex_events) for p in recent(CODEX_SESSIONS, "*/*/*/*.jsonl", since)]
    files += [(p, claude_events) for p in recent(CLAUDE_PROJECTS, "*/*.jsonl", since)]
    agents = []
    for path, parse in files:
        try:
            a = parse(path)
        except OSError:
            continue
        if not a["lines"]:
            continue
        age = now - path.stat().st_mtime
        a.update(
            id=path.stem[-12:],
            project=project_for(a["cwd"]),
            idle_s=round(age),
            status="done" if a["done"] and age > 20 else ("working" if age < 90 else "quiet"),
            lines=a["lines"][-LINES_PER_AGENT:],
        )
        del a["cwd"], a["done"]
        agents.append(a)
    agents.sort(key=lambda a: a["idle_s"])
    return {"now": now, "agents": agents[:9]}


def status_module():
    if STATUS[0] is None:
        spec = importlib.util.spec_from_file_location("agent_wall_status", HERE / "status.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        STATUS[0] = mod
    return STATUS[0]


class Handler(BaseHTTPRequestHandler):
    window = 45.0

    def do_GET(self):
        # Local pages only: a request that arrives under another host name (DNS rebinding) is refused, and
        # data and actions answer only to our own pages, never to a request another site triggers.
        port = self.server.server_address[1]
        if self.headers.get("Host", "") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self.send_error(403)
            return
        path, _, query = self.path.partition("?")
        page = path in ("/", "/index.html", "/status")
        if not page and self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            self.send_error(403)
            return
        if path == "/quit-state":
            body, ctype = str(QUITS[0]).encode(), "text/plain"
        elif path == "/quit":
            QUITS[0] += 1
            QUIT.set()
            body, ctype = b"ok", "text/plain"
        elif path == "/shutdown":
            STOP.set()
            body, ctype = b"stopping", "text/plain"
        elif path == "/feed":
            body = json.dumps(feed(self.window)).encode()
            ctype = "application/json"
        elif path == "/status.json":
            demo = re.search(r"(?:^|&)demo=(calm|busy|waiting)(?:&|$)", query)
            try:
                body = json.dumps(status_module().snapshot(demo.group(1) if demo else None), default=list).encode()
            except Exception as e:  # the page shows "not updating" rather than a stack trace
                self.send_error(500, type(e).__name__)
                return
            ctype = "application/json"
        elif path == "/status":
            body = (HERE / "status.html").read_bytes()
            ctype = "text/html; charset=utf-8"
        elif page:
            body = (HERE / "wall.html").read_bytes()
            ctype = "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def start_server(window: float) -> ThreadingHTTPServer | None:
    Handler.window = window
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:  # another agent_wall (e.g. watch) already serves the page
        return None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# --- Idle + window -------------------------------------------------------

def idle_seconds() -> float:
    out = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True).stdout
    m = re.search(r'"HIDIdleTime" = (\d+)', out)
    return int(m.group(1)) / 1e9 if m else 0.0


def browser() -> str | None:
    for app in ("Google Chrome", "Brave Browser"):
        exe = Path(f"/Applications/{app}.app/Contents/MacOS/{app}")
        if exe.exists():
            return str(exe)
    return None


class Wall:
    def __init__(self):
        self.proc = None
        self.profile = None

    def show(self):
        exe = browser()
        if not exe:
            subprocess.run(["open", f"http://127.0.0.1:{PORT}/"])
            return
        self.profile = tempfile.mkdtemp(prefix="agent-wall-")
        self.proc = subprocess.Popen(
            [exe, f"--user-data-dir={self.profile}", "--kiosk", f"--app=http://127.0.0.1:{PORT}/?kiosk=1",
             "--no-first-run", "--no-default-browser-check", "--disable-features=Translate"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def hide(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
        if self.profile:
            shutil.rmtree(self.profile, ignore_errors=True)
            self.profile = None

    @property
    def open(self) -> bool:
        return self.proc is not None and self.proc.poll() is None


def quit_count(owned: bool) -> int | None:
    """Esc presses so far, from this process's server or, when another agent_wall serves the page, from its
    /quit-state (None if that can't be read, e.g. an older serve process)."""
    if owned:
        return QUITS[0]
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/quit-state", timeout=1) as r:
            return int(r.read().decode().strip())
    except (OSError, ValueError):
        return None


def run(mode: str, idle_min: float, window: float):
    owned = start_server(window) is not None
    wall = Wall()
    shown_at = 0.0
    base = [None]

    def opened():
        wall.show()
        base[0] = quit_count(owned)  # only an Esc after this point closes this window

    def esc_pressed() -> bool:
        now = quit_count(owned)
        return base[0] is not None and now is not None and now > base[0]

    try:
        if mode == "show":
            opened()
            while wall.open and not esc_pressed() and not STOP.is_set():
                time.sleep(0.3)
            return
        if mode == "preview":
            opened()
            shown_at = time.time()
            time.sleep(4)
            while wall.open and idle_seconds() > 1.5 and not esc_pressed() and not STOP.is_set():
                time.sleep(0.5)
            return
        print(f"agent wall: watching; opens after {idle_min:g} min idle. Ctrl-C to stop.", flush=True)
        while not STOP.is_set():
            idle = idle_seconds()
            if wall.open and esc_pressed():
                wall.hide()
                shown_at = time.time()
            if not wall.open and idle >= idle_min * 60 and time.time() - shown_at > idle_min * 60:
                opened()
                shown_at = time.time()
            elif wall.open and idle < 1.5 and time.time() - shown_at > 4:
                wall.hide()
            time.sleep(0.5 if wall.open else 3)
    except KeyboardInterrupt:
        pass
    finally:
        wall.hide()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["show", "preview", "watch", "serve", "stop"])
    ap.add_argument("--idle", type=float, default=5, help="minutes without input before the wall opens (watch)")
    ap.add_argument("--window", type=float, default=45, help="show agents active in the last N minutes")
    args = ap.parse_args()
    if args.mode == "stop":
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/shutdown", timeout=3).read()
            print("agent wall: server stopped", flush=True)
        except OSError:
            print("agent wall: no server was running", flush=True)
        return
    if args.mode == "serve":
        if start_server(args.window) is None:
            print(f"already running: http://127.0.0.1:{PORT}/status and http://127.0.0.1:{PORT}/", flush=True)
            return
        print(f"status  http://127.0.0.1:{PORT}/status\nagents  http://127.0.0.1:{PORT}/\n"
              "Serving on this Mac only. Stop with: agent_wall.py stop", flush=True)
        try:
            STOP.wait()
        except KeyboardInterrupt:
            pass
        return
    run(args.mode, args.idle, args.window)


if __name__ == "__main__":
    sys.exit(main())
