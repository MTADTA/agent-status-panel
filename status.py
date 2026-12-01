"""Status view for the Agent wall: what is working, what is waiting, and how loaded the Mac is.

Stdlib only, no sudo, loopback only. Nothing is sampled unless a page (or `--once`) asks. One sample
costs one `ps` and one `ioreg` (about 40 ms of CPU); slow lookups (drives, power, folder sizes, media
durations, T3 thread titles, power-guard jobs) run in a background thread at their own slow pace.

  python3.11 status.py --once           print one JSON sample (two readings 0.5 s apart, for CPU %)
  python3.11 status.py --demo busy      print a canned sample: calm | busy | waiting
Served by agent_wall.py at /status and /status.json.

Jobs come from four places, and each says how it knows its progress:
  1. supervised long jobs      an optional adapter (`longjob_module` in the config), read, never copied
  2. agent-reported jobs       <data_dir>/jobs/<id>.json, written by ./progress
  3. ffmpeg                    its -progress file or log when it has one, else bytes read of its one input
  4. cp, mv, ditto, rsync      bytes moved by the process against the size of the source
Anything else that runs long shows under "Heaviest right now" with the thread that started it.
"""
from __future__ import annotations

import collections
import ctypes
import ctypes.util
import importlib.util
import json
import os
import re
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "status-config.json"      # optional; see status-config.example.json
T3_DB = Path.home() / ".t3" / "userdata" / "statev2.sqlite"
DEFAULT_CONFIG = {
    "pinned_drives": [],                                  # drive names that stay listed when unplugged
    "projects": {},                                       # {"~/folder": "Short label"}; longest prefix wins
    "data_dir": "~/.local/share/agent-status-panel",      # agent reports and the drives-last-seen file
    "longjob_module": None,                               # optional job-supervisor adapter (see README)
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(CONFIG.read_text()))
    except (OSError, ValueError):
        pass
    return cfg


def cfg_path(value) -> Path:
    """A config path: `~` expands, and a relative path is relative to this folder."""
    return (HERE / os.path.expanduser(str(value))).resolve()


CFG = load_config()
DATA = cfg_path(CFG["data_dir"])
REPORTS = DATA / "jobs"                  # agent-reported jobs (./progress)
DRIVES = DATA / "drives.json"            # last time each pinned drive was seen

SAMPLE_MIN_S = 2.0        # a second page asking sooner gets the cached sample
HISTORY = 60              # points kept per sparkline (about 3 minutes at the page's 3 s poll)
MIN_AGE_S = 6             # a cp or ffmpeg younger than this is not measured yet
SHOW_AGE_S = 20           # and it gets its own card only once it has run this long
SHORT_RUN_S = 60          # one that ends sooner than this leaves no "ended" card behind
PIECES_MIN = 3            # this many short runs from one owner inside PIECES_WINDOW_S show as one card
PIECES_WINDOW_S = 120
KEEP_ENDED_S = 180        # an ended transfer stays visible this long
KEEP_GUARD_ENDED_S = 900  # an ended power-guard or reported job stays visible this long
QUIET_S = 600             # a reported job with no update for this long is shown as waiting
BUSY_CPU = 85             # % of all cores, averaged over the last few samples
HEAVY_CPU = 50            # % of one core; below this a process is not worth naming
BOOT_WARN, BOOT_CRIT = 25e9, 10e9          # bytes free on the startup disk
EXT_WARN, EXT_CRIT = 0.10, 0.03            # fraction free on other drives
PS_ENV = {"LC_ALL": "C", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
SECRET = re.compile(
    r"(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abpr]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}"
    r"|(?i:(?:api[_-]?key|token|secret|password)\s*[=:]\s*)\S{6,})"
)
# Project folders -> short labels (longest prefix wins), from the config; T3's own projects are added
# when its database is read.
PROJECTS = {cfg_path(k): str(v) for k, v in (CFG.get("projects") or {}).items()}
ROOTS = dict(PROJECTS)
ACTIVE_RUNS = ("preparing", "starting", "running", "waiting")
WAIT_ORDER = {"blocked": 0, "lost": 1, "paused": 2, "quiet": 3, "queued": 4}     # most serious first


def clean(text, limit: int = 120) -> str:
    text = SECRET.sub("[redacted]", " ".join(str(text).split()))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def project_for(cwd) -> str | None:
    if not cwd:
        return None
    path, best, label = Path(cwd), -1, None
    for root, name in ROOTS.items():
        if (path == root or root in path.parents) and len(root.parts) > best:
            best, label = len(root.parts), name
    return label


def project_label(title, root) -> str | None:
    """The short label for a T3 project: the configured name for its folder, else T3's title."""
    if root and Path(root) in PROJECTS:
        return PROJECTS[Path(root)]
    return (title or "").lstrip("$ ").strip() or None


# ---------- macOS readings (ctypes; every call returns None rather than raising) ----------

class Mac:
    def __init__(self):
        self.libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        self.libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib", use_errno=True)
        c, p = self.libc, self.libproc
        c.mach_host_self.restype = ctypes.c_uint
        c.host_statistics.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
        c.host_statistics64.argtypes = c.host_statistics.argtypes
        c.host_processor_info.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.POINTER(ctypes.c_uint),
                                          ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint)]
        c.vm_deallocate.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t]
        c.sysctlbyname.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                                   ctypes.c_void_p, ctypes.c_size_t]
        c.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                             ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
        p.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        p.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        p.proc_pidfdinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        self.host = c.mach_host_self()               # once: each call would leak a port right
        self.task = ctypes.c_uint.in_dll(c, "mach_task_self_").value
        self.page = self.sysctl_int("hw.pagesize") or 16384
        self.ncpu = self.sysctl_int("hw.ncpu") or os.cpu_count() or 1
        self.mem_total = self.sysctl_u64("hw.memsize") or 0
        self.chip = (self.sysctl_raw("machdep.cpu.brand_string", 128) or b"").split(b"\0")[0].decode() or "Mac"
        self.uid = os.getuid()

    def sysctl_raw(self, name: str, size: int):
        buf, n = ctypes.create_string_buffer(size), ctypes.c_size_t(size)
        if self.libc.sysctlbyname(name.encode(), buf, ctypes.byref(n), None, 0) != 0:
            return None
        return buf.raw[: n.value]

    def sysctl_int(self, name: str):
        raw = self.sysctl_raw(name, 4)
        return struct.unpack("<i", raw)[0] if raw and len(raw) == 4 else None

    def sysctl_u64(self, name: str):
        raw = self.sysctl_raw(name, 8)
        return struct.unpack("<Q", raw)[0] if raw and len(raw) == 8 else None

    def cpu_ticks(self):
        """(user, system, idle, nice) ticks summed over all cores."""
        buf, n = (ctypes.c_uint * 4)(), ctypes.c_uint(4)
        if self.libc.host_statistics(self.host, 3, buf, ctypes.byref(n)) != 0:
            return None
        return tuple(buf)

    def core_ticks(self):
        """[(user, system, idle, nice)] per core."""
        ncpu, info, n = ctypes.c_uint(), ctypes.c_void_p(), ctypes.c_uint()
        if self.libc.host_processor_info(self.host, 2, ctypes.byref(ncpu), ctypes.byref(info), ctypes.byref(n)) != 0:
            return None
        try:
            arr = (ctypes.c_uint * n.value).from_address(info.value)
            return [tuple(arr[i * 4: i * 4 + 4]) for i in range(ncpu.value)]
        finally:
            self.libc.vm_deallocate(self.task, info, n.value * 4)

    def memory(self):
        """Activity Monitor's "Memory Used": app + wired + compressed. Pressure is the kernel's own level."""
        buf, n = (ctypes.c_uint * 64)(), ctypes.c_uint(64)
        if self.libc.host_statistics64(self.host, 4, buf, ctypes.byref(n)) != 0 or n.value * 4 < 152:
            return None
        f = struct.unpack_from("<4I9Q2I4Q4IQ", bytes(buf))
        wired, purgeable, compressed, internal = f[3], f[13], f[19], f[22]
        app = max(0, internal - purgeable)
        swap = self.sysctl_raw("vm.swapusage", 32)
        level = self.sysctl_int("kern.memorystatus_vm_pressure_level")
        return {
            "used": (app + wired + compressed) * self.page, "total": self.mem_total,
            "app": app * self.page, "wired": wired * self.page, "compressed": compressed * self.page,
            "swap_used": struct.unpack_from("<QQQ", swap)[2] if swap and len(swap) >= 24 else None,
            "pressure": {1: "normal", 2: "warning", 4: "critical"}.get(level, "unknown"),
        }

    def rusage(self, pid: int):
        """Bytes read/written to disk and memory footprint. Only for this user's processes."""
        buf = ctypes.create_string_buffer(16 + 40 * 8)
        if self.libproc.proc_pid_rusage(pid, 2, buf) != 0:
            return None
        f = struct.unpack_from("<18Q", buf.raw, 16)
        return {"footprint": f[7], "read": f[16], "written": f[17]}

    def fds(self, pid: int):
        """[(fd, type)]; type 1 is a file."""
        size = self.libproc.proc_pidinfo(pid, 1, 0, None, 0)
        if size <= 0:
            return []
        buf = ctypes.create_string_buffer(size + 512)
        size = self.libproc.proc_pidinfo(pid, 1, 0, buf, len(buf))
        return [struct.unpack_from("<iI", buf.raw, i) for i in range(0, max(0, size) - 7, 8)]

    def fd_file(self, pid: int, fd: int):
        """{path, offset, read, write} for an open file, None for a pipe, socket or tty."""
        buf = ctypes.create_string_buffer(1200)
        if self.libproc.proc_pidfdinfo(pid, fd, 2, buf, 1200) < 1200:
            return None
        flags, _, offset = struct.unpack_from("<IIq", buf.raw, 0)
        path = buf.raw[176:].split(b"\0", 1)[0].decode("utf-8", "replace")
        return {"path": path, "offset": offset, "read": bool(flags & 1), "write": bool(flags & 2)} if path else None

    def cwd(self, pid: int):
        buf = ctypes.create_string_buffer(2352)
        if self.libproc.proc_pidinfo(pid, 9, 0, buf, 2352) < 2352:
            return None
        return buf.raw[152:152 + 1024].split(b"\0", 1)[0].decode("utf-8", "replace") or None

    _argbuf = None

    def procargs(self, pid: int):
        """(exact arguments, owner ids). Own processes only. Of the environment, only the three
        ids in OWNER_KEYS are kept; nothing else in it is read into the result or stored."""
        if self._argbuf is None:
            self._argbuf = ctypes.create_string_buffer(self.sysctl_int("kern.argmax") or 1048576)
        buf, size = self._argbuf, ctypes.c_size_t(len(self._argbuf))
        mib = (ctypes.c_int * 3)(1, 49, pid)
        if self.libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0 or size.value < 8:
            return None, {}
        raw = ctypes.string_at(buf, size.value)
        argc = struct.unpack_from("<i", raw)[0]
        rest = raw[4:].split(b"\0", 1)[1].lstrip(b"\0") if b"\0" in raw[4:] else b""
        parts = rest.split(b"\0")
        ids = {}
        for item in parts[argc:]:
            key, eq, val = item.partition(b"=")
            if eq and key in OWNER_KEYS and re.fullmatch(rb"[A-Za-z0-9:._-]{1,80}", val):
                ids[OWNER_KEYS[key]] = val.decode()
        return [a.decode("utf-8", "replace") for a in parts[:argc]], ids

    def argv(self, pid: int):
        """Exact arguments (ps output cannot be split when paths have spaces)."""
        return self.procargs(pid)[0]

OWNER_KEYS = {b"T3CODE_THREAD_ID": "thread", b"CLAUDE_CODE_SESSION_ID": "session", b"GUARD_JOB_ID": "guard"}


def gpu():
    """GPU load from the IORegistry (what Activity Monitor's GPU History reads). No sudo."""
    try:
        out = subprocess.run(["/usr/sbin/ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"],
                             capture_output=True, text=True, timeout=3, env=PS_ENV).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {"available": False, "why": "ioreg did not answer"}
    use = [int(x) for x in re.findall(r'"Device Utilization %"=(\d+)', out)]
    if not use:
        return {"available": False, "why": "this Mac does not report GPU load without admin rights"}
    mem = [int(x) for x in re.findall(r'"In use system memory"=(\d+)', out)]
    return {"available": True, "pct": max(use), "mem": max(mem) if mem else None}


def etime_s(text: str) -> int:
    """ps etime `[[dd-]hh:]mm:ss` -> seconds."""
    days, _, rest = text.rpartition("-")
    parts = [int(p) for p in rest.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return (int(days) if days else 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def read_ps():
    """{pid: row}. `comm` is last because it is the only column that can hold spaces."""
    try:
        out = subprocess.run(["/bin/ps", "-Axww", "-o", "pid=,ppid=,pgid=,uid=,pcpu=,rss=,etime=,comm="],
                             capture_output=True, timeout=5, env=PS_ENV).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return parse_ps(out)


def parse_ps(text: str) -> dict:
    table = {}
    for line in text.splitlines():
        p = line.split(None, 7)
        if len(p) < 8:
            continue
        try:
            table[int(p[0])] = {"pid": int(p[0]), "ppid": int(p[1]), "pgid": int(p[2]), "uid": int(p[3]),
                                "cpu": float(p[4]), "rss": int(p[5]) * 1024, "age": etime_s(p[6]), "comm": p[7]}
        except ValueError:
            continue
    return table


def app_name(comm: str) -> str:
    """'/Applications/T3 Code (Nightly).app/Contents/…/Helper (Renderer)' -> 'T3 Code (Nightly)'."""
    m = re.match(r".*?/([^/]+)\.app/", comm)
    return m.group(1) if m else os.path.basename(comm)


# ---------- time, sizes ----------

def hms(text):
    """'01:02:03.5' or '12.5' -> seconds, None if neither."""
    try:
        parts = [float(p) for p in str(text).split(":")]
    except ValueError:
        return None
    secs = 0.0
    for p in parts:
        secs = secs * 60 + p
    return secs


def iso_t(text):
    try:
        return time.mktime(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone if text.endswith("Z") \
            else time.mktime(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError, AttributeError):
        return None


def eta_from(samples, now: float):
    """Seconds left from [(t, pct)]: the recent rate, steadied by the whole-run rate. None until it can be trusted."""
    pts = [(t, p) for t, p in samples if p is not None]
    if len(pts) < 2:
        return None
    (t0, p0), (t1, p1) = pts[0], pts[-1]
    if t1 - t0 < 10 or p1 - p0 <= 0 or p1 >= 100:
        return None
    whole = (p1 - p0) / (t1 - t0)
    recent = [(t, p) for t, p in pts if t >= t1 - 60]
    rate = whole
    if len(recent) >= 2 and recent[-1][0] - recent[0][0] >= 10 and recent[-1][1] > recent[0][1]:
        rate = 0.6 * (recent[-1][1] - recent[0][1]) / (recent[-1][0] - recent[0][0]) + 0.4 * whole
    left = (100 - p1) / rate - (now - t1)
    return max(0, left) if rate > 0 else None


# ---------- ffmpeg ----------

FF_VALUE_OPTS = {"-i", "-ss", "-t", "-to", "-progress", "-f", "-c", "-codec", "-vf", "-af", "-filter_complex",
                 "-map", "-r", "-s", "-b", "-crf", "-preset", "-pix_fmt", "-threads", "-loglevel", "-v",
                 "-metadata", "-movflags", "-shortest_buf_duration", "-stream_loop", "-loop", "-itsoffset",
                 "-frames", "-vframes", "-ar", "-ac", "-q", "-qscale", "-g", "-tune", "-profile", "-level",
                 "-maxrate", "-bufsize", "-vsync", "-fps_mode", "-an", "-vn", "-sn", "-y", "-n"}
FF_FLAGS = {"-y", "-n", "-an", "-vn", "-sn", "-dn", "-shortest", "-hide_banner", "-nostdin", "-nostats", "-stats",
            "-re", "-copyts", "-start_at_zero", "-accurate_seek", "-noaccurate_seek", "-ignore_unknown"}


def parse_ffmpeg(argv: list) -> dict:
    """inputs, output, -progress file and trims from an ffmpeg command line."""
    info = {"inputs": [], "output": None, "progress": None, "ss": None, "t": None, "to": None,
            "shortest": False, "concat": False, "loop": False}
    i, n = 1, len(argv)
    while i < n:
        a = argv[i]
        nxt = argv[i + 1] if i + 1 < n else None
        if a.startswith("-") and len(a) > 1:
            base = a.split(":", 1)[0]
            if base in FF_FLAGS:
                info["shortest"] |= base == "-shortest"
                i += 1
                continue
            if nxt is None:
                break
            if base == "-i":
                info["inputs"].append(nxt)
            elif base == "-progress":
                info["progress"] = nxt
            elif base in ("-ss", "-t", "-to"):
                if info[base[1:]] is None:
                    info[base[1:]] = hms(nxt)
            elif base in ("-filter_complex", "-lavfi", "-vf", "-af") and "concat" in nxt:
                info["concat"] = True
            elif base in ("-stream_loop", "-loop"):
                info["loop"] = True
            elif base == "-f" and nxt == "concat":
                info["concat"] = True
            i += 2                       # every other ffmpeg option takes one value
            continue
        if i == n - 1:
            info["output"] = a
        i += 1
    if info["output"] in ("-", "/dev/null") or (info["output"] or "").startswith("pipe:"):
        info["output"] = None
    return info


def ffmpeg_total(info: dict, durations: list):
    """(seconds of output expected, exact?) from trims and input durations."""
    durs = [d for d in durations if d and d > 0.5]
    base, exact = None, True
    if durs:
        if info["concat"] and len(durs) > 1:
            base, exact = sum(durs), False
        elif info["shortest"]:
            base = min(durs)
        else:
            base = max(durs)
            exact = max(durs) - min(durs) <= 0.02 * max(durs) or len(durs) == 1 or info["loop"]
    ss = info["ss"] or 0
    if info["t"]:
        return (min(info["t"], base - ss) if base and base - ss > 0 and not info["loop"] else info["t"]), True
    if info["to"]:
        return max(0.0, info["to"] - ss) or None, True
    if base is None:
        return None, False
    return max(0.0, base - ss) or None, exact


FF_TIME = re.compile(r"time=\s*(-?\d+):(\d\d):(\d\d(?:\.\d+)?)")
FF_SPEED = re.compile(r"speed=\s*([\d.]+)x")
FF_DUR = re.compile(r"Duration:\s*(\d+):(\d\d):(\d\d(?:\.\d+)?)")


def ffmpeg_log(tail: str) -> dict:
    """Latest position and speed from the end of an ffmpeg log, and the input durations it printed."""
    out = {"time": None, "speed": None, "durations": [], "ended": False}
    t = FF_TIME.findall(tail)
    if t:
        h, m, s = t[-1]
        out["time"] = abs(int(h)) * 3600 + int(m) * 60 + float(s)
    sp = FF_SPEED.findall(tail)
    if sp:
        out["speed"] = float(sp[-1])
    start = tail.rfind("Input #0,")
    if start >= 0:
        out["durations"] = [int(h) * 3600 + int(m) * 60 + float(s) for h, m, s in FF_DUR.findall(tail[start:])]
    return out


def ffmpeg_progress_file(tail: str) -> dict:
    """Latest block of an ffmpeg `-progress` file."""
    out = {"time": None, "speed": None, "ended": False}
    for key, val in re.findall(r"^(\w+)=(.*)$", tail, re.M):
        val = val.strip()
        if key in ("out_time_us", "out_time_ms") and val.lstrip("-").isdigit():
            out["time"] = abs(int(val)) / 1e6            # both are microseconds, despite the name
        elif key == "speed" and val.endswith("x"):
            try:
                out["speed"] = float(val[:-1])
            except ValueError:
                pass
        elif key == "progress":
            out["ended"] = val == "end"
    return out


def read_tail(path: str, size: int = 8192) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            end = f.tell()
            f.seek(max(0, end - size))
            return f.read().decode("utf-8", "replace").replace("\r", "\n")
    except OSError:
        return ""


# ---------- cp, mv, ditto, rsync ----------

RSYNC_VALUE = {"-e", "--rsh", "-f", "--filter", "-B", "--block-size", "-T", "--temp-dir", "--exclude", "--include",
               "--exclude-from", "--include-from", "--files-from", "--bwlimit", "--timeout", "--port", "--log-file",
               "--partial-dir", "--backup-dir", "--suffix", "--chmod", "--compare-dest", "--copy-dest",
               "--link-dest", "--out-format", "--password-file", "--max-size", "--min-size", "--modify-window",
               "--rsync-path", "--contimeout", "--address", "--sockopts", "--iconv", "--info", "--debug"}
DITTO_VALUE = {"--arch", "--bom", "--zlibCompressionLevel", "--password", "--sequesterRsrc?"}


def parse_copy(tool: str, argv: list):
    """(sources, destination) or None. Options are skipped; rsync and ditto options that take a value are known."""
    value = RSYNC_VALUE if tool == "rsync" else DITTO_VALUE if tool == "ditto" else set()
    pos, i, n, opts = [], 1, len(argv), True
    while i < n:
        a = argv[i]
        if opts and a == "--":
            opts = False
        elif opts and a.startswith("-") and len(a) > 1:
            if a in value:
                i += 1
        else:
            pos.append(a)
        i += 1
    if tool == "rsync" and "--server" in argv:
        return None
    return (pos[:-1], pos[-1]) if len(pos) >= 2 else None


RSYNC_PCT = re.compile(r"(\d{1,3})%\s+[\d.,]+\s?[kKMGT]?i?B/s")
RSYNC_CHK = re.compile(r"to-ch(?:ec)?k=(\d+)/(\d+)")


def rsync_log(tail: str, overall: bool) -> dict:
    """Percent from `--info=progress2` (whole run), else files checked from `to-chk=left/total`."""
    out = {"pct": None, "approx": False, "basis": None}
    pct = RSYNC_PCT.findall(tail)
    chk = RSYNC_CHK.findall(tail)
    if overall and pct:
        out.update(pct=min(100.0, float(pct[-1])), basis="rsync's own count")
    elif chk and int(chk[-1][1]) > 0:
        left, total = int(chk[-1][0]), int(chk[-1][1])
        out.update(pct=100.0 * (total - left) / total, approx=True, basis="files checked so far")
    return out


def place(path: str) -> str:
    """A short human name for where a path lives: the drive for /Volumes/X/…, else the folder."""
    m = re.match(r"/Volumes/([^/]+)", path)
    if m:
        return m.group(1)
    if ":" in path.split("/")[0]:
        return path.split(":", 1)[0]                      # rsync host:path
    folder = path.endswith("/") or os.path.isdir(path)
    path = path.rstrip("/")
    return os.path.basename(path if folder else os.path.dirname(path)) or os.path.basename(path) or path


# ---------- the sampler ----------

class Slow:
    """Values that are slow to read: served from cache, refreshed in one background thread."""

    def __init__(self):
        self.values, self.due, self.busy, self.lock = {}, {}, set(), threading.Lock()

    def get(self, key, ttl: float, fn, default=None):
        now = time.time()
        with self.lock:
            stale = now >= self.due.get(key, 0) and key not in self.busy
            if stale:
                self.busy.add(key)
        if stale:
            threading.Thread(target=self._run, args=(key, ttl, fn), daemon=True).start()
        return self.values.get(key, default)

    def _run(self, key, ttl, fn):
        try:
            value = fn()
        except Exception:
            value = None
        with self.lock:
            if value is not None:
                self.values[key] = value
            self.due[key] = time.time() + ttl
            self.busy.discard(key)
            if len(self.due) > 400:                         # one-off lookups (sizes, titles) do not pile up
                for old in sorted(self.due, key=self.due.get)[:200]:
                    self.due.pop(old, None)
                    self.values.pop(old, None)

    def wait(self, timeout: float = 3.0):
        end = time.time() + timeout
        while self.busy and time.time() < end:
            time.sleep(0.02)


def builtin_power() -> dict:
    """Charger, battery and Low Power Mode from `pmset` (no sudo). Used when no supervisor adapter is set."""
    def run(*args):
        try:
            return subprocess.run(["/usr/bin/pmset", *args], capture_output=True, text=True, timeout=3, env=PS_ENV).stdout
        except (OSError, subprocess.TimeoutExpired):
            return ""
    batt, prefs = run("-g", "batt"), run("-g")
    if not batt:
        return {}
    pct = re.search(r"(\d+)%", batt)
    low = re.search(r"lowpowermode\s+(\d)", prefs)
    return {"ac": "'AC Power'" in batt, "pct": int(pct.group(1)) if pct else None, "watts": None,
            "low_power": bool(low and low.group(1) == "1"), "thermal": None, "simulated": False}


def load_guard():
    try:
        if not CFG.get("longjob_module"):
            return None
        spec = importlib.util.spec_from_file_location("guard_longjob", cfg_path(CFG["longjob_module"]))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


class Sampler:
    TOOLS = {"ffmpeg": "render", "cp": "copy", "mv": "copy", "ditto": "copy", "rsync": "copy"}
    VERB = {"cp": "Copy", "mv": "Move", "ditto": "Copy", "rsync": "Sync"}

    def __init__(self):
        self.mac = Mac()
        self.cfg = load_config()
        self.slow = Slow()
        self.lj = load_guard()
        self.lock = threading.Lock()
        self.cache, self.cache_t = None, 0.0
        self.prev_ticks, self.prev_cores, self.prev_t = None, None, 0.0
        self.hist = collections.deque(maxlen=HISTORY)       # (t, cpu, mem, gpu)
        self.tracked = {}                                   # pid -> tracked tool process
        self.pieces = {}                                    # (tool, owner) -> short runs seen finishing
        self.guard_live = set()                             # guard job ids last seen not ended
        self.guard_first = True
        self.titles = {}                                    # session or thread id -> (title, project)
        self.argv_cache = {}                                # pid -> (age anchor, argv)
        self.cpu_self = (time.time(), sum(os.times()[:4]))

    # ----- snapshot -----

    def snapshot(self) -> dict:
        with self.lock:
            now = time.time()
            if self.cache and now - self.cache_t < SAMPLE_MIN_S:
                return self.cache
            if not self.prev_ticks or now - self.prev_t > 20:   # first look after a pause: take a short baseline
                self.prev_ticks, self.prev_cores, self.prev_t = self.mac.cpu_ticks(), self.mac.core_ticks(), now
                self.hist.clear()
                time.sleep(0.5)
            self.cache, self.cache_t = self.sample(), time.time()
            return self.cache

    def sample(self) -> dict:
        t0 = time.time()
        table = read_ps()
        cpu = self.cpu(t0)
        mem = self.mac.memory() or {"used": 0, "total": self.mac.mem_total, "pressure": "unknown"}
        mem["pct"] = round(100 * mem["used"] / mem["total"], 1) if mem.get("total") else None
        g = gpu()
        self.hist.append((t0, cpu["pct"], mem["pct"], g.get("pct")))
        for key, i in (("history", 1),):
            cpu[key] = [h[i] for h in self.hist]
        mem["history"] = [h[2] for h in self.hist]
        if g.get("available"):
            g["history"] = [h[3] for h in self.hist]
        owners = Owners(self, table)
        power = self.slow.get("power", 30, self.read_power, {})
        volumes = self.slow.get("volumes", 15, self.read_volumes, [])
        agents = self.slow.get("agents", 10, self.read_agents, {"working": [], "waiting": [], "available": False})
        jobs = self.jobs(table, owners, t0)
        heavy = self.heavy(table, owners, mem)
        snap = {
            "t": t0, "host": {"cores": self.mac.ncpu, "chip": self.mac.chip, "mem_total": self.mac.mem_total},
            "cpu": cpu, "mem": mem, "gpu": g, "power": power, "volumes": volumes,
            "agents": agents, "jobs": jobs, "heavy": heavy,
        }
        snap["headline"] = headline(snap)
        t1, used = time.time(), sum(os.times()[:4])          # this process and the ps/ioreg it ran
        last_t, last_used = self.cpu_self
        self.cpu_self = (t1, used)
        snap["cost"] = {"sample_ms": round((t1 - t0) * 1000, 1),
                        "cpu_pct": round(100 * (used - last_used) / max(0.5, t1 - last_t), 2)}
        return snap

    def cpu(self, now: float) -> dict:
        ticks, cores = self.mac.cpu_ticks(), self.mac.core_ticks()
        out = {"pct": None, "cores": [], "load": [round(x, 2) for x in os.getloadavg()]}

        def busy(a, b):
            d = [(y - x) & 0xFFFFFFFF for x, y in zip(a, b)]
            total = sum(d)
            return round(100 * (total - d[2]) / total, 1) if total else 0.0

        if ticks and self.prev_ticks:
            out["pct"] = busy(self.prev_ticks, ticks)
        if cores and self.prev_cores and len(cores) == len(self.prev_cores):
            out["cores"] = [busy(a, b) for a, b in zip(self.prev_cores, cores)]
        self.prev_ticks, self.prev_cores, self.prev_t = ticks, cores, now
        return out

    # ----- slow readings -----

    def read_power(self):
        if not self.lj:
            return builtin_power()
        p = self.lj.read_power()
        return {"ac": p.get("on_ac"), "pct": p.get("pct"), "watts": p.get("watts"), "low_power": p.get("low_power"),
                "thermal": {0: "nominal", 1: "moderate", 2: "heavy", 3: "trapping", 4: "sleeping"}.get(p.get("thermal")),
                "simulated": bool(p.get("simulated"))}

    def read_volumes(self):
        """Startup disk plus every drive that is not internal; pinned drives are listed even when unplugged."""
        vols, seen = [], {}
        try:
            seen = json.loads(DRIVES.read_text())
        except (OSError, ValueError):
            pass
        try:
            mounts = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=5, env=PS_ENV).stdout
        except (OSError, subprocess.TimeoutExpired):
            mounts = ""
        boot_name = self.slow.values.get("boot_name")
        if boot_name is None:
            boot_name = self.disk_info("/").get("VolumeName") or "Macintosh HD"
            self.slow.values["boot_name"] = boot_name
        vols.append(self.volume(boot_name, "/System/Volumes/Data", "startup"))
        for mp, fstype in re.findall(r"^\S.*? on (/Volumes/.+?) \(([^,)]+)[^)]*\)$", mounts, re.M):
            kinds = self.slow.values.setdefault("vol_kinds", {})
            if mp not in kinds:
                info = self.disk_info(mp)
                proto = str(info.get("BusProtocol", info.get("DeviceProtocol", "")))
                if fstype in ("smbfs", "afpfs", "nfs", "webdav"):
                    kinds[mp] = "network"
                elif proto == "Disk Image":
                    kinds[mp] = "image"
                elif info.get("Internal"):
                    kinds[mp] = "internal"
                else:
                    kinds[mp] = "card" if "Secure Digital" in proto else "external"
            if kinds[mp] in ("image", "internal"):
                continue
            v = self.volume(os.path.basename(mp), mp, kinds[mp])
            if v:
                vols.append(v)
        names = {v["name"] for v in vols if v}
        changed = False
        for v in vols:
            if v and v["name"] in self.cfg["pinned_drives"]:
                seen[v["name"]] = {"t": time.time(), "free": v["free"], "total": v["total"]}
                changed = True
        for name in self.cfg["pinned_drives"]:
            if name not in names:
                last = seen.get(name, {})
                vols.append({"name": name, "kind": "external", "mounted": False, "last_seen": last.get("t"),
                             "free": last.get("free"), "total": last.get("total"), "level": "off"})
        if changed:
            try:
                DATA.mkdir(parents=True, exist_ok=True)
                tmp = DRIVES.with_suffix(".tmp")
                tmp.write_text(json.dumps(seen))
                os.replace(tmp, DRIVES)
            except OSError:
                pass
        return [v for v in vols if v]

    @staticmethod
    def disk_info(mp: str) -> dict:
        import plistlib
        try:
            out = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", mp], capture_output=True, timeout=15,
                                 env=PS_ENV).stdout
            return plistlib.loads(out)
        except Exception:
            return {}

    @staticmethod
    def volume(name: str, mp: str, kind: str):
        try:
            st = os.statvfs(mp)
        except OSError:
            return None
        total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
        if not total:
            return None
        if kind == "startup":
            level = "critical" if free < BOOT_CRIT else "warning" if free < BOOT_WARN else "ok"
        else:
            level = "critical" if free / total < EXT_CRIT else "warning" if free / total < EXT_WARN else "ok"
        return {"name": name, "kind": kind, "mounted": True, "free": free, "total": total, "level": level}

    def read_agents(self):
        """T3 threads with a turn running, split into working and waiting on you. Read-only, titles only."""
        if not T3_DB.exists():
            return {"working": [], "waiting": [], "available": False}
        con = sqlite3.connect(f"file:{T3_DB}?mode=ro", uri=True, timeout=0.5)
        try:
            projects = {}
            for pid, title, root in con.execute("select project_id, title, workspace_root from projection_projects "
                                                "where deleted_at is null"):
                projects[pid] = project_label(title, root)
                if root and projects[pid]:
                    ROOTS.setdefault(Path(root), projects[pid])
            marks = ",".join("?" * len(ACTIVE_RUNS))
            running = con.execute(
                "select r.thread_id, t.title, t.project_id, min(r.requested_at) "
                "from orchestration_v2_projection_runs r "
                "join orchestration_v2_projection_threads t on t.thread_id = r.thread_id "
                f"where r.status in ({marks}) group by r.thread_id", ACTIVE_RUNS).fetchall()
            asks = con.execute(
                "select q.thread_id, t.title, t.project_id, q.created_at, q.kind "
                "from orchestration_v2_projection_runtime_requests q "
                "join orchestration_v2_projection_threads t on t.thread_id = q.thread_id "
                "where q.status = 'pending' order by q.created_at"
            ).fetchall()
        finally:
            con.close()
        waiting, ids = [], set()
        for tid, title, pid, created, kind in asks:
            if tid in ids:
                continue
            ids.add(tid)
            waiting.append({"title": clean(title or "Untitled thread", 80), "project": projects.get(pid),
                            "since": iso_t(created),
                            "why": "needs your approval" if kind == "command" else "asked you a question"})
        working = [{"title": clean(title or "Untitled thread", 80), "project": projects.get(pid), "since": iso_t(req)}
                   for tid, title, pid, req in running if tid not in ids]
        working.sort(key=lambda a: a["since"] or 0)
        return {"working": working, "waiting": waiting, "available": True}

    def title_for(self, kind: str, key: str):
        """(thread title, project) for a Claude session id or a T3 thread id; None until looked up."""
        if not key or not re.fullmatch(r"[A-Za-z0-9:._-]{8,80}", key):
            return None
        return self.slow.get(f"title:{kind}:{key}", 300, lambda: self.lookup_title(kind, key))

    def lookup_title(self, kind: str, key: str):
        if not T3_DB.exists():
            return ("", "")
        con = sqlite3.connect(f"file:{T3_DB}?mode=ro", uri=True, timeout=0.5)
        try:
            if kind == "session":
                row = con.execute(
                    "select t.title, t.project_id from orchestration_v2_projection_provider_threads p "
                    "join orchestration_v2_projection_threads t on t.thread_id = p.thread_id "
                    "where p.payload_json like ? limit 1", (f'%"nativeId":"{key}"%',)).fetchone()
            else:
                row = con.execute("select title, project_id from orchestration_v2_projection_threads "
                                  "where thread_id = ?", (key,)).fetchone()
            if not row:
                return ("", "")
            proj = con.execute("select title, workspace_root from projection_projects where project_id = ?",
                               (row[1],)).fetchone()
            return (clean(row[0] or "", 80), (project_label(*proj) or "") if proj else "")
        finally:
            con.close()

    def procargs(self, row: dict):
        pid = row["pid"]
        hit = self.argv_cache.get(pid)
        if hit and abs(hit[0] - (time.time() - row["age"])) < 5:
            return hit[1]
        if row["uid"] != self.mac.uid:
            got = (None, {})
        elif hasattr(self.mac, "procargs"):
            got = self.mac.procargs(pid)
        else:
            got = (self.mac.argv(pid), {})
        self.argv_cache[pid] = (time.time() - row["age"], got)
        if len(self.argv_cache) > 400:
            for k in list(self.argv_cache)[:200]:
                del self.argv_cache[k]
        return got

    def argv(self, row: dict):
        return self.procargs(row)[0]

    def ids(self, row: dict) -> dict:
        return self.procargs(row)[1]

    # ----- heaviest processes -----

    def heavy(self, table: dict, owners: "Owners", mem: dict) -> list:
        groups = {}
        for row in table.values():
            if row["cpu"] < 3 and row["rss"] < 1.5e9:
                continue
            owner = owners.of(row["pid"])
            name = owners.name(row)
            g = groups.setdefault((name, owner.get("title") or owner.get("label")), {
                "name": name, "count": 0, "cpu": 0.0, "mem": 0, "owner": owner.get("title"),
                "project": owner.get("project"), "who": owner.get("label")})
            g["count"] += 1
            g["cpu"] += row["cpu"]
            ru = self.mac.rusage(row["pid"]) if row["uid"] == self.mac.uid else None
            g["mem"] += ru["footprint"] if ru else row["rss"]
        rows = sorted(groups.values(), key=lambda g: -g["cpu"])
        top = [g for g in rows if g["cpu"] >= HEAVY_CPU][:5]
        if mem.get("pressure") in ("warning", "critical"):
            for g in sorted(rows, key=lambda g: -g["mem"])[:3]:
                if g not in top and g["mem"] >= 1.5e9:
                    top.append(g)
        for g in top:
            g["cpu"] = round(g["cpu"], 1)
        return top

    # ----- jobs -----

    def jobs(self, table: dict, owners: "Owners", now: float) -> list:
        guard = self.slow.get("guard", 8, self.read_guard, [])
        reported = self.read_reported(table, now)
        procs = self.track(table, owners, now)
        by_group = {}
        for j in guard:
            if j.get("pgid") and j["state"] in ("running", "paused"):
                by_group[j["pgid"]] = j
        guard_ids = {j["guard_id"]: j for j in guard}
        cards = [dict(j) for j in guard]
        cards_by_id = {c["id"]: c for c in cards}
        for r in reported:                       # a report made from inside a guard job fills that job's card
            host = guard_ids.get(r.get("guard_job"))
            card = cards_by_id.get(host["id"]) if host else None
            if card and card["state"] in ("running", "paused"):
                for k in ("pct", "approx", "basis", "detail", "eta_s", "speed"):
                    if r.get(k) is not None:
                        card[k] = r[k]
                if r.get("note"):
                    card["detail"] = r["note"] if not card.get("detail") else f"{card['detail']} · {r['note']}"
            else:
                cards.append(r)
        for p in procs:                          # a transfer started by a guard job nests under it
            host = by_group.get(p.pop("pgid", None))
            card = cards_by_id.get(host["id"]) if host else None
            if card is not None:
                card.setdefault("children", []).append(p)
            else:
                cards.append(p)
        for c in cards:
            kids = [k for k in c.get("children", []) if k["state"] == "running"]
            if c.get("pct") is None and len(kids) == 1 and kids[0].get("pct") is not None and len(c["children"]) == 1:
                for k in ("pct", "approx", "basis", "eta_s", "speed"):
                    c[k] = kids[0].get(k)
                c["detail"] = kids[0]["title"]
                c["children"] = []
            for k in ("guard_id", "pgid", "guard_job"):
                c.pop(k, None)
            c["group"] = ("waiting" if c["state"] in ("paused", "queued", "blocked", "quiet", "lost")
                          else "ended" if c["state"] in ("done", "failed", "stopped", "ended") else "working")
        order = {"waiting": 0, "working": 1, "ended": 2}
        cards.sort(key=lambda c: (order[c["group"]], WAIT_ORDER.get(c["state"], 9), c.get("started") or 0))
        return cards

    def read_guard(self):
        """power-guard long jobs as cards. State comes from longjob.py itself."""
        lj = self.lj
        if not lj or not os.path.isdir(lj.JOBS):
            return []
        now, found, live = time.time(), [], set()
        for entry in os.scandir(lj.JOBS):
            status = os.path.join(entry.path, "status.json")
            try:
                fresh = now - os.stat(status).st_mtime < KEEP_GUARD_ENDED_S
            except OSError:
                continue
            if not (fresh or self.guard_first or entry.name in self.guard_live):
                continue
            st = lj.read_status(entry.name)
            if not st:
                continue
            if st["state"] in lj.ENDED:
                if now - (st.get("ended_t") or 0) > KEEP_GUARD_ENDED_S:
                    continue
            else:
                st = lj.effective(st)
                live.add(entry.name)
            found.append(st)
        self.guard_live, self.guard_first = live, False
        names = {st["id"]: st.get("name") or st["id"] for st in found}
        return [guard_card(st, now, names) for st in found]

    def read_reported(self, table: dict, now: float) -> list:
        cards = []
        try:
            entries = [e for e in os.scandir(REPORTS) if e.name.endswith(".json")]
        except OSError:
            return cards
        for e in entries:
            try:
                r = json.loads(Path(e.path).read_text())
            except (OSError, ValueError):
                continue
            updated, state = r.get("updated_t") or 0, r.get("state", "running")
            if state != "running" and now - updated > KEEP_GUARD_ENDED_S or now - updated > 86400:
                try:
                    os.remove(e.path)            # the panel tidies up reports nobody closed
                except OSError:
                    pass
                continue
            cards.append(reported_card(r, table, now, self))
        return cards

    def track(self, table: dict, owners: "Owners", now: float) -> list:
        """ffmpeg and copy processes as cards. A long run gets its own card. A stream of short runs from one
        owner (a render made of many small ffmpeg calls) folds into a single "in short pieces" card."""
        seen = set()
        for row in table.values():
            tool = os.path.basename(row["comm"]).lower()
            if tool not in self.TOOLS or row["uid"] != self.mac.uid:
                continue
            pid, start = row["pid"], now - row["age"]
            job = self.tracked.get(pid)
            if job and abs(job["start"] - start) > 5:
                job = None                                           # the pid was reused
            if not job:
                job = self.new_tracked(row, tool, start, owners)
                if not job:
                    continue
                self.tracked[pid] = job
            seen.add(pid)
            job["pgid"], job["age"] = row["pgid"], row["age"]
            if not job["owner"].get("title"):
                job["owner"] = owners.of(pid)                        # the thread title arrives a moment later
            if row["age"] >= MIN_AGE_S:
                self.update_tracked(job, row, now)
        cards, groups = [], {}
        for pid, job in list(self.tracked.items()):
            if pid not in seen and not job.get("ended"):
                job["ended"] = now
                if now - job["start"] < SHORT_RUN_S:
                    self.note_piece(job, now)
                    del self.tracked[pid]                            # a short run leaves no card behind
                    continue
                self.final_read(job)
            if job.get("ended") and now - job["ended"] > KEEP_ENDED_S:
                del self.tracked[pid]
                continue
            if not job.get("ended") and job.get("age", 0) < SHOW_AGE_S:
                continue                                             # too young for its own card
            if job["tool"] == "rsync":                               # rsync runs as two or three processes
                key = (job["pgid"], tuple(job["argv"]))
                if key in groups:
                    first = groups[key]
                    first["moved_parts"][pid] = job.get("moved", 0)
                    if not job.get("ended"):
                        first.pop("ended", None)
                    continue
                groups[key] = job
                job["moved_parts"] = {pid: job.get("moved", 0)}
            cards.append(job)
        return [tracked_card(j, now) for j in cards] + self.piece_cards(now)

    def note_piece(self, job: dict, now: float):
        key = (job["tool"], job["owner"].get("anchor"))
        p = self.pieces.setdefault(key, {"tool": job["tool"], "count": 0, "first": job["start"],
                                         "times": collections.deque(maxlen=600)})
        p["count"] += 1
        p["times"].append(now)
        p["owner"], p["guarded"] = job["owner"], job.get("guarded")

    def piece_cards(self, now: float) -> list:
        cards = []
        for key, p in list(self.pieces.items()):
            while p["times"] and p["times"][0] < now - PIECES_WINDOW_S:
                p["times"].popleft()
            if not p["times"]:
                del self.pieces[key]
                continue
            live = [j for j in self.tracked.values() if not j.get("ended") and j["tool"] == key[0]
                    and j["owner"].get("anchor") == key[1] and j.get("age", 0) < SHOW_AGE_S]
            if len(p["times"]) < PIECES_MIN or (not live and now - p["times"][-1] > 30):
                continue
            for j in live:
                if j["owner"].get("title"):
                    p["owner"] = j["owner"]
            verb = "Rendering" if key[0] == "ffmpeg" else "Copying"
            running = f" · {len(live)} running now" if live else ""
            cards.append({"id": f"pieces:{key[0]}:{key[1]}", "title": f"{verb} in short pieces", "tool": key[0],
                          "kind": self.TOOLS[key[0]], "state": "running", "pct": None, "approx": False, "basis": None,
                          "speed": None, "eta_s": None, "started": p["first"], "ended": None,
                          "owner": owner_text(p["owner"]), "guarded": bool(p.get("guarded")),
                          "detail": f"{p['count']} pieces finished{running}",
                          "unknown_why": f"many short {key[0]} runs with no overall total"})
        return cards

    def final_read(self, job: dict):
        """One last look when a long run goes away: did it say it finished?"""
        try:
            if job["tool"] == "ffmpeg":
                if job.get("progress_file"):
                    job["finished"] = ffmpeg_progress_file(read_tail(job["progress_file"], 2048))["ended"]
                elif job.get("log") and not self.shares_log(job):
                    job["finished"] = "muxing overhead" in read_tail(job["log"], 4096)
            elif job.get("single") and job["tool"] in ("cp", "ditto"):
                src, dst = job["srcs"][0], job["dst"]
                if os.path.isdir(dst):
                    dst = os.path.join(dst, os.path.basename(src))
                job["finished"] = os.path.getsize(dst) == os.path.getsize(src)
        except OSError:
            pass

    def new_tracked(self, row: dict, tool: str, start: float, owners: "Owners"):
        argv = self.argv(row)
        if not argv:
            return None
        owner = owners.of(row["pid"])
        job = {"pid": row["pid"], "tool": tool, "start": start, "argv": argv, "owner": owner, "samples": collections.deque(maxlen=120),
               "io": collections.deque(maxlen=40), "guarded": owners.guarded(row["pid"])}
        if tool == "ffmpeg":
            ff = parse_ffmpeg(argv)
            job["ff"] = ff
            name = os.path.basename(ff["output"]) if ff["output"] else (
                os.path.basename(ff["inputs"][0]) if ff["inputs"] else "ffmpeg")
            job["title"] = clean(f"Render {name}" if ff["output"] else f"ffmpeg on {name}", 70)
            log = None
            for fd in (2, 1):
                f = self.mac.fd_file(row["pid"], fd)
                if f and os.path.isfile(f["path"]):
                    log = f["path"]
                    break
            job["log"] = log
            job["progress_file"] = ff["progress"] if ff["progress"] and os.path.isfile(ff["progress"]) else None
            files = [p for p in ff["inputs"] if os.path.isfile(p)]
            job["probe"] = files if len(files) == len(ff["inputs"]) and not ff["concat"] else []
        else:
            parsed = parse_copy(tool, argv)
            if not parsed:
                return None
            srcs, dst = parsed
            job["srcs"], job["dst"] = srcs, dst
            first = os.path.basename(srcs[0].rstrip("/")) or srcs[0]
            more = f" and {len(srcs) - 1} more" if len(srcs) > 1 else ""
            job["title"] = clean(f"{self.VERB[tool]} {first}{more} to {place(dst)}", 70)
            job["single"] = len(srcs) == 1 and os.path.isfile(srcs[0])
            if tool == "rsync":
                f = self.mac.fd_file(row["pid"], 1)
                job["log"] = f["path"] if f and os.path.isfile(f["path"]) else None
                job["overall"] = any("progress2" in a for a in argv)
        return job

    def update_tracked(self, job: dict, row: dict, now: float):
        pid, tool = job["pid"], job["tool"]
        ru = self.mac.rusage(pid)
        if ru:
            job["moved"] = max(ru["read"], ru["written"])     # disk I/O only: reads served from memory do not count
        pct, approx, basis, speed, eta, why = None, False, None, None, None, None
        measure = row["age"] >= SHOW_AGE_S                 # ffprobe and du only for runs that will get a card
        if tool == "ffmpeg":
            ff, pos = job["ff"], {}
            if job.get("progress_file"):
                pos, basis = ffmpeg_progress_file(read_tail(job["progress_file"], 2048)), "ffmpeg's progress file"
            elif job.get("log") and not self.shares_log(job):
                pos, basis = ffmpeg_log(read_tail(job["log"], 16384)), "ffmpeg's own log"
                if pos["durations"] and not job.get("log_durs"):
                    job["log_durs"] = pos["durations"]
                elif not job.get("log_durs") and not job.get("log_scanned"):
                    job["log_scanned"] = True
                    job["log_durs"] = ffmpeg_log(read_tail(job["log"], 4 * 1024 * 1024)).get("durations") or None
            durs = job.get("log_durs")
            if not durs and job.get("probe") and measure:
                key = "ffprobe:" + "|".join(job["probe"])
                durs = self.slow.get(key, 3600, lambda: probe_durations(job["probe"], row["comm"]))
            total, exact = ffmpeg_total(ff, durs or [])
            if pos.get("time") is not None and total:
                pct, approx = min(99.9, 100 * pos["time"] / total), not exact
                if pos.get("speed"):
                    speed = f"{pos['speed']:.2g}× real time"
                    eta = max(0, (total - pos["time"]) / pos["speed"]) if pos["speed"] > 0 else None
            elif len(ff["inputs"]) == 1 and not any(ff[k] for k in ("ss", "t", "to")) and not ff["loop"]:
                src = os.path.realpath(ff["inputs"][0]) if os.path.isfile(ff["inputs"][0]) else None
                size = os.path.getsize(src) if src else 0
                if size > 1_000_000:
                    for fd, kind in self.mac.fds(pid):
                        f = self.mac.fd_file(pid, fd) if kind == 1 else None
                        if f and f["read"] and not f["write"] and os.path.realpath(f["path"]) == src:
                            pct, approx, basis = min(99.0, 100 * f["offset"] / size), True, "how far into the input file it has read"
                            break
            if pct is None:
                basis = None
                why = ("waiting for ffmpeg's first progress line" if pos.get("time") is None and (job.get("progress_file") or job.get("log"))
                       else "the finished length can't be known ahead" if pos.get("time") is not None
                       else "ffmpeg isn't writing a log the panel can read")
        else:
            total, exact = None, None
            if job.get("single"):                             # one file: how far the copy has read into it
                src = os.path.realpath(job["srcs"][0])
                total = os.path.getsize(src)
                for fd, kind in self.mac.fds(pid):
                    f = self.mac.fd_file(pid, fd) if kind == 1 else None
                    if f and f["read"] and not f["write"] and os.path.realpath(f["path"]) == src:
                        exact = f["offset"]
                        break
            elif tool != "rsync" and job.get("srcs") and measure:
                key = "du:" + "|".join(job["srcs"])
                total = self.slow.get(key, 3600, lambda: tree_bytes(job["srcs"]))
            moved = exact if exact is not None else (
                max(job["moved_parts"].values()) if job.get("moved_parts") else job.get("moved", 0))
            job["bytes"] = moved
            job["io"].append((now, moved))
            if tool == "rsync" and job.get("log"):
                got = rsync_log(read_tail(job["log"], 4096), job.get("overall", False))
                pct, approx, basis = got["pct"], got["approx"], got["basis"]
            if pct is None and total and tool != "rsync":
                pct = min(99.5, 100 * moved / total)
                approx = exact is None
                basis = ("how far into the file it has read" if exact is not None else
                         "bytes written to disk so far" if job.get("single") else "bytes copied against the folder's size")
                job["total"] = total
            if pct is None:
                why = ("rsync isn't reporting overall progress" if tool == "rsync"
                       else "measuring the source" if total is None else "the source is too big to measure quickly")
            io = job["io"]
            recent = [x for x in io if x[0] >= now - 12]
            if len(recent) >= 2 and recent[-1][0] - recent[0][0] >= 3:
                rate = (recent[-1][1] - recent[0][1]) / (recent[-1][0] - recent[0][0])
                job["rate"] = rate
                if rate > 50_000:
                    speed = f"{fmt_bytes(rate)}/s"
        job["samples"].append((now, pct))
        if eta is None and pct is not None:
            eta = eta_from(job["samples"], now)
        job.update(pct=pct, approx=approx, basis=basis, speed=speed, eta_s=eta, why=why)

    def shares_log(self, job: dict) -> bool:
        return any(o is not job and o.get("log") == job["log"] and not o.get("ended") for o in self.tracked.values())


def fmt_bytes(n: float) -> str:
    """Decimal units, the way Finder shows them."""
    for unit, size in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if n >= size:
            v = n / size
            return f"{v:.0f} {unit}" if v >= 100 else f"{v:.1f} {unit}"
    return f"{n:.0f} B"


def probe_durations(paths: list, ffmpeg_path: str):
    probe = os.path.join(os.path.dirname(ffmpeg_path), "ffprobe")
    if not os.path.isfile(probe):
        probe = next((p for p in ("/opt/homebrew/bin/ffprobe", "/usr/local/bin/ffprobe") if os.path.isfile(p)), None)
    if not probe:
        return []
    out = []
    for p in paths[:6]:
        try:
            r = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", p],
                               capture_output=True, text=True, timeout=10)
            out.append(float(r.stdout.strip()))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            out.append(None)
    return out


def tree_bytes(paths: list):
    """Size of the sources of a copy. One low-priority `du`, given 20 s; unknown is an honest answer."""
    try:
        r = subprocess.run(["/usr/bin/nice", "-n", "19", "/usr/bin/du", "-sk", "--", *paths],
                           capture_output=True, text=True, timeout=20, env=PS_ENV)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    sizes = [int(line.split()[0]) for line in r.stdout.splitlines() if line.split() and line.split()[0].isdigit()]
    return sum(sizes) * 1024 if len(sizes) == len(paths) else 0


class Owners:
    """Who started a process: the T3 thread (through its Claude session), Codex, a T3 terminal, an app or macOS."""

    def __init__(self, sampler: Sampler, table: dict):
        self.s, self.table, self.memo = sampler, table, {}

    def chain(self, pid: int):
        seen = 0
        while pid in self.table and pid > 1 and seen < 24:
            yield self.table[pid]
            pid, seen = self.table[pid]["ppid"], seen + 1

    def guarded(self, pid: int) -> bool:
        for row in self.chain(pid):
            if "ython" in row["comm"]:
                args = self.s.argv(row) or []
                if any(a.endswith("power-guard/guard.py") for a in args[:4]) and "run" in args[:6]:
                    return True
        return False

    def name(self, row: dict) -> str:
        base = app_name(row["comm"])
        if "/claude/versions/" in row["comm"]:
            return "Claude agent"
        if base.lower().startswith(("python", "node", "ruby", "bash", "zsh", "sh")) and row["uid"] == self.s.mac.uid:
            args = self.s.argv(row) or []
            script = next((a for a in args[1:4] if not a.startswith("-") and "/" in a or a.endswith((".py", ".js", ".sh", ".mjs"))), None)
            if script:
                return clean(f"{base.split('.')[0].capitalize()} ({os.path.basename(script)})", 48)
        return clean(base, 48)

    def of(self, pid: int) -> dict:
        if pid in self.memo:
            return self.memo[pid]
        out = {"label": None, "title": None, "project": None, "anchor": None}
        row0 = self.table.get(pid)
        if row0 and row0["uid"] != self.s.mac.uid:
            out["label"] = "macOS"
        else:
            for row in self.chain(pid):
                comm = row["comm"]
                if "/claude/versions/" in comm or os.path.basename(comm) == "claude":
                    args = self.s.argv(row) or []
                    sid = next((a.split("=", 1)[1] for a in args if a.startswith(("--resume=", "--session-id="))), None)
                    got = self.s.title_for("session", sid) if sid else None
                    out["label"], out["anchor"] = "Claude agent", row["pid"]
                    out["project"] = (got[1] if got and got[1] else None) or project_for(self.s.mac.cwd(row["pid"]))
                    out["title"] = got[0] if got and got[0] else None
                    break
                if os.path.basename(comm) == "codex":
                    out["label"], out["anchor"] = "Codex agent", row["pid"]
                    out["project"] = project_for(self.s.mac.cwd(pid))
                    break
                if "T3 Code" in comm:
                    out["label"], out["anchor"] = "T3 terminal", row["pid"]
                    out["project"] = project_for(self.s.mac.cwd(pid))
                    break
            if not out["label"] and row0:
                # Detached from its parent (nohup, a job that outlived its shell): the ids it inherited still say whose it is.
                ids = self.s.ids(row0)
                got = self.s.title_for("thread", ids["thread"]) if ids.get("thread") else None
                if not (got and got[0]) and ids.get("session"):
                    got = self.s.title_for("session", ids["session"])
                if got and got[0]:
                    out["label"], out["title"], out["project"] = "Agent job", got[0], got[1] or None
                elif ids:
                    out["label"] = "Agent job"
                    out["project"] = project_for(self.s.mac.cwd(pid))
        self.memo[pid] = out
        return out


# ---------- cards ----------

def owner_text(owner: dict):
    if owner.get("title"):
        return owner["title"]
    if owner.get("project"):
        return f"{owner['project']} ({owner['label']})" if owner.get("label") else owner["project"]
    return owner.get("label")


def tracked_card(job: dict, now: float) -> dict:
    ended = job.get("ended")
    card = {"id": f"proc:{job['pid']}:{int(job['start'])}", "title": job["title"], "tool": job["tool"],
            "kind": Sampler.TOOLS[job["tool"]], "state": "ended" if ended else "running",
            "pct": job.get("pct"), "approx": bool(job.get("approx")), "basis": job.get("basis"),
            "speed": None if ended else job.get("speed"), "eta_s": None if ended else job.get("eta_s"),
            "started": job["start"], "ended": ended, "owner": owner_text(job["owner"]),
            "guarded": bool(job.get("guarded")), "pgid": job.get("pgid")}
    if job["tool"] != "ffmpeg" and job.get("bytes"):
        total = f" of {fmt_bytes(job['total'])}" if job.get("total") else ""
        card["detail"] = f"{fmt_bytes(job['bytes'])}{total} moved"
    if not ended and card["pct"] is None:
        card["unknown_why"] = job.get("why")
    if ended:                                  # the panel cannot see an exit status, so it says what it saw
        last = job.get("pct")
        if job.get("finished"):
            card.update(state="done", pct=100.0, approx=False)
        elif last is not None and last >= 97:
            card["result"] = f"reached about {last:.0f}%"
        elif last is not None and not job.get("approx"):
            card["result"] = f"stopped at about {last:.0f}%"
        else:
            card["pct"], card["result"] = None, "result unknown"
    return card


def guard_card(st: dict, now: float, names: dict | None = None) -> dict:
    state = st["state"]
    name = st.get("name") or os.path.basename((st.get("command") or ["job"])[0])
    card = {"id": f"guard:{st['id']}", "guard_id": st["id"], "title": clean(name, 70), "tool": "power-guard",
            "kind": "job", "pct": None, "approx": False, "basis": None, "speed": None, "eta_s": None,
            "started": st.get("started_t") or st.get("created_t"), "ended": st.get("ended_t"),
            "owner": project_for(st.get("cwd")), "guarded": True, "pgid": st.get("pgid")}
    att = st.get("attention")
    if state == "running":
        card["state"] = "running"
        if st.get("note"):
            card["note"] = clean(st["note"], 160)
    elif state == "paused":
        card["state"] = "paused"
        why = st.get("paused_reason") or ""
        card["note"] = (f"Paused while the Mac is {why}. It carries on by itself when the charger is back."
                        if why.startswith("on battery") else
                        "Paused while Low Power Mode is on. It carries on by itself when that is switched off."
                        if "Low Power" in why else f"Paused ({why})." if why else "Paused.")
    elif state in ("waiting", "starting"):
        after = (names or {}).get(st.get("after"), st.get("after"))
        card["state"] = "blocked" if att else "queued"
        card["note"] = (clean(att[1], 160) if att else
                        f"Waiting for {after} to finish." if after else "Starting.")
    elif state == "orphaned":
        card["state"] = "running"
        card["note"] = "Still running, but power-guard lost its supervisor, so nothing is watching the battery."
    elif state == "finished":
        card["state"], card["pct"] = "done", 100.0
    elif state == "failed":
        card["state"] = "failed"
        card["note"] = clean(st.get("ended_reason") or f"exit {st.get('exit_code')}", 120)
    elif state == "stopped":
        card["state"] = "stopped"
        card["note"] = clean(st.get("ended_reason") or "stopped", 120)
    elif state == "died":
        card["state"] = "lost"
        card["note"] = "Ended without an exit code (crash, reboot or restart). Ask an agent to run `guard job recover`."
    else:
        card["state"] = "running"
        card["note"] = clean(f"power-guard reports: {state}", 120)
    if att and card["state"] == "running":
        card["state"], card["note"] = "blocked", clean(att[1], 160)
    if card["state"] == "running":
        card["unknown_why"] = "this job doesn't report its progress"
    return card


def reported_card(r: dict, table: dict, now: float, sampler: Sampler | None = None) -> dict:
    state = {"running": "running", "done": "done", "failed": "failed", "waiting": "queued"}.get(r.get("state"), "running")
    pct = r.get("pct")
    if pct is None and r.get("total"):
        pct = 100.0 * (r.get("done") or 0) / r["total"]
    pct = None if pct is None else max(0.0, min(100.0, float(pct)))
    updated = r.get("updated_t") or now
    card = {"id": f"report:{r.get('id')}", "title": clean(r.get("name") or r.get("id") or "job", 70), "tool": "reported",
            "kind": "job", "state": state, "pct": 100.0 if state == "done" and pct is None else pct, "approx": False,
            "basis": "reported by the agent" if pct is not None else None, "speed": None, "eta_s": None,
            "started": r.get("started_t"), "ended": updated if state in ("done", "failed") else None,
            "owner": None, "guarded": bool(r.get("guard_job")), "guard_job": r.get("guard_job"),
            "note": clean(r["note"], 160) if r.get("note") else None}
    if r.get("total") and r.get("done") is not None:
        unit = f" {r['unit']}" if r.get("unit") else ""
        card["detail"] = f"{fmt_count(r['done'])} of {fmt_count(r['total'])}{unit}"
    got = sampler.title_for("thread", r.get("thread_id")) if sampler and r.get("thread_id") else None
    card["owner"] = (got[0] if got and got[0] else None) or project_for(r.get("cwd"))
    if state == "running":
        if pct is None:
            card["unknown_why"] = "no figure reported yet"
        samples = [tuple(s) for s in r.get("samples", []) if isinstance(s, list) and len(s) == 2]
        card["eta_s"] = eta_from(samples, now)
        if state == "running" and r.get("wait"):
            card["state"], card["note"] = "queued", clean(r["wait"], 160)
        elif now - updated > QUIET_S:
            mins = int((now - updated) // 60)
            card["state"] = "quiet"
            card["eta_s"] = None
            card["note"] = f"No update for {mins} min. It may have stopped without saying so."
    return card


def fmt_count(n) -> str:
    try:
        return f"{int(n):,}" if float(n) == int(n) else f"{float(n):,.1f}"
    except (TypeError, ValueError):
        return str(n)


# ---------- headline ----------

def headline(s: dict) -> dict:
    """One plain sentence for the top of the panel: what needs you first, then load, then calm."""
    jobs, agents = s.get("jobs", []), s.get("agents", {})
    waiting_jobs = sorted((j for j in jobs if j["group"] == "waiting"), key=lambda j: WAIT_ORDER.get(j["state"], 9))
    working_jobs = [j for j in jobs if j["group"] == "working"]
    asks = agents.get("waiting", [])
    cores, cpu, mem = s["host"]["cores"], s["cpu"], s["mem"]
    hist = [h for h in cpu.get("history", [])[-5:] if h is not None]
    avg = sum(hist) / len(hist) if hist else (cpu.get("pct") or 0)
    busy = avg >= BUSY_CPU
    top = s.get("heavy", [])[:1]
    full = [v for v in s.get("volumes", []) if v.get("level") == "critical"]

    def who(g):
        by = f" from “{g['owner']}”" if g.get("owner") else (f" ({g['project']})" if g.get("project") else "")
        many = f" ×{g['count']}" if g.get("count", 1) > 1 else ""
        return f"{g['name']}{many}{by}"

    if asks:
        n = len(asks)
        text = (f"“{asks[0]['title']}” is waiting on you." if n == 1 else f"{n} threads are waiting on you.")
        return {"level": "attention", "text": text, "sub": parts(working_jobs, waiting_jobs, agents)}
    if mem.get("pressure") == "critical":
        m = max(s.get("heavy", []), key=lambda g: g.get("mem", 0), default=None)
        text = "Memory is critically full."
        return {"level": "critical", "text": text,
                "sub": f"{who(m)} holds {fmt_bytes(m['mem'])}." if m else "Quit something large or pause a job."}
    if full:
        v = full[0]
        return {"level": "critical", "text": f"{v['name']} is almost full: {fmt_bytes(v['free'])} free.",
                "sub": parts(working_jobs, waiting_jobs, agents)}
    if waiting_jobs:
        j = waiting_jobs[0]
        more = f" ({len(waiting_jobs) - 1} more waiting)" if len(waiting_jobs) > 1 else ""
        word = {"paused": "is paused", "queued": "is waiting its turn", "blocked": "is blocked",
                "quiet": "has gone quiet", "lost": "ended without a result"}[j["state"]]
        return {"level": "attention" if j["state"] != "queued" else "calm",
                "text": f"“{j['title']}” {word}{more}.", "sub": j.get("note") or parts(working_jobs, [], agents)}
    if busy and top:
        g = top[0]
        return {"level": "busy", "text": f"The Mac is working hard: {who(g)} is using {g['cpu'] / 100:.1f} of {cores} cores.",
                "sub": parts(working_jobs, waiting_jobs, agents)}
    if busy:
        return {"level": "busy", "text": "The Mac is working hard across many small processes.",
                "sub": parts(working_jobs, waiting_jobs, agents)}
    if mem.get("pressure") == "warning":
        return {"level": "attention", "text": "Memory is getting tight.", "sub": parts(working_jobs, waiting_jobs, agents)}
    n_agents = len(agents.get("working", []))
    if working_jobs or n_agents:
        return {"level": "calm", "text": parts(working_jobs, [], agents).rstrip(".") + ". The Mac has room to spare.", "sub": None}
    return {"level": "calm", "text": "All quiet. Nothing is running and nothing is waiting.", "sub": None}


def parts(working_jobs: list, waiting_jobs: list, agents: dict) -> str:
    bits = []
    n = len(working_jobs)
    if n:
        bits.append(f"{n} job{'s' if n != 1 else ''} running")
    n = len(waiting_jobs)
    if n:
        bits.append(f"{n} waiting")
    n = len(agents.get("working", []))
    if n:
        bits.append(f"{n} agent{'s' if n != 1 else ''} working")
    return (", ".join(bits) + ".").capitalize() if bits else "Nothing else is running."


# ---------- demo data (for design checks and tests; the page labels it) ----------

def demo(kind: str = "busy") -> dict:
    now = time.time()
    wave = lambda base, amp: [round(max(0, min(100, base + amp * ((i * 37) % 11 - 5) / 5)), 1) for i in range(HISTORY)]
    vols = [
        {"name": "Macintosh HD", "kind": "startup", "mounted": True, "free": 38.4e9, "total": 994.7e9, "level": "ok"},
        {"name": "Media SSD", "kind": "external", "mounted": True, "free": 1.21e12, "total": 2.0e12, "level": "ok"},
        {"name": "Archive", "kind": "external", "mounted": True, "free": 2.9e12, "total": 8.0e12, "level": "ok"},
        {"name": "DJI", "kind": "card", "mounted": True, "free": 9.1e9, "total": 127.8e9, "level": "warning"},
    ]
    snap = {
        "t": now, "demo": kind, "host": {"cores": 12, "chip": "Apple M4 Pro", "mem_total": 24 * 2 ** 30},
        "cpu": {"pct": 18.0, "cores": [22, 31, 12, 9, 28, 14, 8, 6, 11, 5, 4, 3], "load": [2.1, 2.6, 3.0], "history": wave(18, 9)},
        "mem": {"used": 14.6 * 2 ** 30, "total": 24 * 2 ** 30, "pct": 60.8, "pressure": "normal",
                "swap_used": 0.4 * 2 ** 30, "history": wave(60, 2)},
        "gpu": {"available": True, "pct": 9, "mem": 0.8 * 2 ** 30, "history": wave(9, 6)},
        "power": {"ac": True, "pct": 100, "watts": 96, "low_power": False, "thermal": "nominal"},
        "volumes": vols, "agents": {"working": [], "waiting": [], "available": True}, "jobs": [], "heavy": [],
        "cost": {"sample_ms": 41.0, "cpu_pct": 0.9},
    }
    if kind in ("busy", "waiting"):
        snap["cpu"] = {"pct": 93.0, "cores": [100, 98, 97, 99, 96, 100, 95, 98, 88, 84, 90, 79],
                       "load": [19.8, 17.2, 12.4], "history": wave(92, 6)}
        snap["mem"].update(used=19.9 * 2 ** 30, pct=82.9, history=wave(82, 3))
        snap["gpu"].update(pct=64, history=wave(60, 14))
        snap["power"]["thermal"] = "moderate"
        snap["heavy"] = [
            {"name": "ffmpeg", "count": 3, "cpu": 742.0, "mem": 3.1e9, "owner": "Film — Round 8 render", "project": "Film", "who": "Claude agent"},
            {"name": "Python (run_final.py)", "count": 1, "cpu": 296.0, "mem": 5.4e9, "owner": "Solver — Final run", "project": "Solver", "who": "Claude agent"},
            {"name": "DaVinci Resolve", "count": 1, "cpu": 61.0, "mem": 4.2e9, "owner": None, "project": None, "who": None},
        ]
        snap["agents"] = {"available": True, "waiting": [], "working": [
            {"title": "Film — Round 8 render", "project": "Film", "since": now - 2520},
            {"title": "Solver — Final run", "project": "Solver", "since": now - 5400},
            {"title": "Shop — Weekly clips", "project": "Shop", "since": now - 610},
        ]}
        snap["jobs"] = [
            {"id": "d1", "title": "Render vertical-r8.mp4", "tool": "ffmpeg", "kind": "render", "state": "running", "group": "working",
             "pct": 62.4, "approx": False, "basis": "ffmpeg's own log", "speed": "1.4× real time", "eta_s": 372,
             "started": now - 1210, "owner": "Film — Round 8 render", "guarded": True},
            {"id": "d2", "title": "Copy masters to Archive", "tool": "ditto", "kind": "copy", "state": "running", "group": "working",
             "pct": 37.8, "approx": True, "basis": "bytes copied against the folder's size", "speed": "84.6 MB/s", "eta_s": 1130,
             "detail": "58.1 GB of 154 GB moved", "started": now - 700, "owner": "Film — Round 8 render", "guarded": True},
            {"id": "d3", "title": "solve-final", "tool": "power-guard", "kind": "job", "state": "running", "group": "working",
             "pct": None, "approx": False, "basis": None, "speed": None, "eta_s": None, "started": now - 4320,
             "owner": "Solver", "guarded": True, "unknown_why": "this job doesn't report its progress"},
            {"id": "d4", "title": "Weekly clip cuts", "tool": "reported", "kind": "job", "state": "running", "group": "working",
             "pct": 41.7, "approx": False, "basis": "reported by the agent", "detail": "5 of 12 clips", "speed": None,
             "eta_s": 840, "started": now - 600, "owner": "Shop — Weekly clips", "guarded": False, "note": "cutting clip 6"},
            {"id": "d5", "title": "Render lyric-pass-landscape.mov", "tool": "ffmpeg", "kind": "render", "state": "done", "group": "ended",
             "pct": 100.0, "approx": False, "basis": None, "speed": None, "eta_s": None, "started": now - 2400,
             "ended": now - 240, "owner": "Film — Round 8 render", "guarded": False},
        ]
    if kind == "waiting":
        snap["power"].update(ac=False, pct=41, watts=None)
        snap["cpu"].update(pct=34.0, cores=[60, 55, 48, 41, 38, 30, 22, 18, 12, 9, 8, 6], load=[6.2, 11.9, 12.1], history=wave(36, 12))
        snap["heavy"] = snap["heavy"][:1]
        snap["heavy"][0].update(cpu=212.0, count=1)
        snap["agents"]["waiting"] = [
            {"title": "Inbox — Send staged replies", "project": "Inbox", "since": now - 1260, "why": "asked you a question"},
            {"title": "Game — Publish build", "project": "Game", "since": now - 240, "why": "needs your approval"},
        ]
        snap["agents"]["working"] = snap["agents"]["working"][:1]
        snap["jobs"] = [
            {"id": "w1", "title": "solve-final", "tool": "power-guard", "kind": "job", "state": "paused", "group": "waiting",
             "pct": None, "approx": False, "basis": None, "speed": None, "eta_s": None, "started": now - 4320,
             "owner": "Solver", "guarded": True,
             "note": "Paused while the Mac is on battery (41%). It carries on by itself when the charger is back."},
            {"id": "w2", "title": "solve-report", "tool": "power-guard", "kind": "job", "state": "queued", "group": "waiting",
             "pct": None, "approx": False, "basis": None, "speed": None, "eta_s": None, "started": now - 4300,
             "owner": "Solver", "guarded": True, "note": "Waiting for solve-final to finish."},
            {"id": "w3", "title": "Index rebuild", "tool": "reported", "kind": "job", "state": "quiet", "group": "waiting",
             "pct": 71.0, "approx": False, "basis": "reported by the agent", "detail": "142 of 200 items", "speed": None,
             "eta_s": None, "started": now - 3900, "owner": "Catalog — Index rebuild", "guarded": False,
             "note": "No update for 23 min. It may have stopped without saying so."},
            snap["jobs"][0], snap["jobs"][1],
            {"id": "w6", "title": "Sync video vault to Media SSD", "tool": "rsync", "kind": "copy", "state": "running", "group": "working",
             "pct": None, "approx": False, "basis": None, "speed": "41.2 MB/s", "eta_s": None, "detail": "12.4 GB moved",
             "started": now - 420, "owner": "Shop (Claude agent)", "guarded": False,
             "unknown_why": "rsync isn't reporting overall progress"},
            {"id": "w8", "title": "Render clip-03.mp4", "tool": "ffmpeg", "kind": "render", "state": "ended", "group": "ended",
             "pct": 62.0, "approx": False, "basis": None, "speed": None, "eta_s": None, "started": now - 1500,
             "ended": now - 320, "owner": "Shop — Weekly clips", "guarded": False, "result": "stopped at about 62%"},
            {"id": "w7", "title": "film-thumbs", "tool": "power-guard", "kind": "job", "state": "failed", "group": "ended",
             "pct": None, "approx": False, "basis": None, "speed": None, "eta_s": None, "started": now - 3000,
             "ended": now - 500, "owner": "Film", "guarded": True, "note": "exit 1"},
        ]
        snap["volumes"][2] = {"name": "Archive", "kind": "external", "mounted": False, "last_seen": now - 5400,
                              "free": 2.9e12, "total": 8.0e12, "level": "off"}
        snap["volumes"][0].update(free=8.7e9, level="critical")
    snap["headline"] = headline(snap)
    return snap


SAMPLER = None


def snapshot(demo_kind: str | None = None) -> dict:
    global SAMPLER
    if demo_kind:
        return demo(demo_kind)
    if SAMPLER is None:
        SAMPLER = Sampler()
    return SAMPLER.snapshot()


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["--demo"]:
        print(json.dumps(demo(args[1] if len(args) > 1 else "busy"), indent=1))
        return 0
    if args[:1] == ["--once"]:
        s = Sampler()
        s.snapshot()
        s.slow.wait(8)
        time.sleep(SAMPLE_MIN_S + 0.1)
        snap = s.snapshot()
        s.slow.wait(8)
        print(json.dumps(snap, indent=1, default=list))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
