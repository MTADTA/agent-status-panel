"""Offline tests for status.py and progress.py: parsers, progress and time-left maths, the waiting and working
states, and the server routes. Processes are faked and files live in a temp dir; no real job, drive or T3 data is
read, and the server test uses an OS-picked port (never 47823). Run: python3.11 -I test_status.py"""
import importlib.util
import json
import socket
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_{time.monotonic_ns()}", HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


S = load("status")
P = load("progress")
TMP = tempfile.TemporaryDirectory(prefix="status-test-")
ROOT = Path(TMP.name)
S.REPORTS = P.JOBS = ROOT / "jobs"
S.DRIVES = ROOT / "drives.json"
S.T3_DB = ROOT / "no-t3.sqlite"          # never the real T3 database
WORK = Path("/work")
S.PROJECTS = {WORK / "lab": "Lab", WORK / "lab" / "admin": "Booking"}
S.ROOTS = dict(S.PROJECTS)


class FakeMac:
    uid, ncpu, mem_total, chip = 501, 12, 24 * 2 ** 30, "Test Mac"

    def __init__(self):
        self.args, self.io, self.files, self.env = {}, {}, {}, {}

    def argv(self, pid):
        return self.args.get(pid)

    def procargs(self, pid):
        return self.args.get(pid), self.env.get(pid, {})

    def rusage(self, pid):
        r, w = self.io.get(pid, (0, 0))
        return {"footprint": 0, "read": r, "written": w}

    def fd_file(self, pid, fd):
        return self.files.get((pid, fd))

    def fds(self, pid):
        return [(fd, 1) for (p, fd) in self.files if p == pid]

    def cwd(self, pid):
        return None


class SyncSlow:
    """Slow lookups answered at once, so a test never waits on a background thread."""

    def __init__(self):
        self.values = {}

    def get(self, key, ttl, fn, default=None):
        if key not in self.values:
            v = fn()
            if v is not None:
                self.values[key] = v
        return self.values.get(key, default)


def sampler():
    s = S.Sampler()
    s.mac, s.slow, s.lj = FakeMac(), SyncSlow(), None
    return s


def row(pid, comm, age, ppid=1, pgid=None, cpu=0.0, uid=501):
    return {"pid": pid, "ppid": ppid, "pgid": pgid or pid, "uid": uid, "cpu": cpu, "rss": 0, "age": age, "comm": comm}


def step(s, rows, now):
    table = {r["pid"]: r for r in rows}
    return {c["title"]: c for c in s.track(table, S.Owners(s, table), now)}


class Parsers(unittest.TestCase):
    def test_ps_keeps_spaces_in_the_command_path(self):
        t = S.parse_ps("  123     1   120   501  12.5  20480    01:02:03 /Applications/T3 Code (Nightly).app/Contents/MacOS/T3 Code (Nightly)\n"
                       "    9     1     9     0   0.0    512 2-03:04:05 /usr/libexec/logd\n  bad line\n")
        self.assertEqual(t[123]["comm"], "/Applications/T3 Code (Nightly).app/Contents/MacOS/T3 Code (Nightly)")
        self.assertEqual((t[123]["age"], t[123]["pgid"], t[123]["rss"], t[123]["cpu"]), (3723, 120, 20480 * 1024, 12.5))
        self.assertEqual(t[9]["age"], 2 * 86400 + 3 * 3600 + 4 * 60 + 5)
        self.assertEqual(S.etime_s("00:07"), 7)
        self.assertEqual(S.app_name(t[123]["comm"]), "T3 Code (Nightly)")
        self.assertEqual(S.app_name("/opt/homebrew/bin/ffmpeg"), "ffmpeg")

    def test_ffmpeg_command_line(self):
        a = ["ffmpeg", "-y", "-ss", "10", "-i", "/Volumes/Archive/My Clip.mov", "-t", "00:00:30", "-c:v", "libx264",
             "-progress", "/tmp/p.txt", "/out/final cut.mp4"]
        info = S.parse_ffmpeg(a)
        self.assertEqual(info["inputs"], ["/Volumes/Archive/My Clip.mov"])
        self.assertEqual((info["output"], info["ss"], info["t"], info["progress"]), ("/out/final cut.mp4", 10, 30, "/tmp/p.txt"))
        self.assertEqual(S.ffmpeg_total(info, [120.0]), (30, True))
        self.assertIsNone(S.parse_ffmpeg(["ffmpeg", "-i", "a.mp4", "-f", "null", "-"])["output"])

    def test_ffmpeg_expected_length(self):
        base = {"ss": None, "t": None, "to": None, "shortest": False, "concat": False, "loop": False}
        self.assertEqual(S.ffmpeg_total(dict(base, ss=10), [120.0]), (110.0, True))
        self.assertEqual(S.ffmpeg_total(dict(base, ss=10, to=50), [120.0]), (40.0, True))
        self.assertEqual(S.ffmpeg_total(dict(base), [100.0, 60.0]), (100.0, False))       # which input wins is a guess
        self.assertEqual(S.ffmpeg_total(dict(base, shortest=True), [100.0, 60.0]), (60.0, True))
        self.assertEqual(S.ffmpeg_total(dict(base), []), (None, False))                    # unknown stays unknown

    def test_ffmpeg_log_and_progress_file(self):
        log = ("Input #0, mov,mp4,m4a, from 'a.mp4':\n  Duration: 00:02:00.00, start: 0.000000, bitrate: 900 kb/s\n"
               "frame=  100 fps= 25 q=28.0 size=    1024kB time=00:00:30.00 bitrate= 184.3kbits/s speed=1.2x\n"
               "frame=  150 fps= 25 q=28.0 size=    2048kB time=00:00:45.50 bitrate= 184.3kbits/s speed=1.5x    \n")
        got = S.ffmpeg_log(log)
        self.assertEqual((got["time"], got["speed"], got["durations"]), (45.5, 1.5, [120.0]))
        pf = S.ffmpeg_progress_file("frame=10\nout_time_us=30000000\nspeed=2.0x\nprogress=continue\n")
        self.assertEqual((pf["time"], pf["speed"], pf["ended"]), (30.0, 2.0, False))
        self.assertTrue(S.ffmpeg_progress_file("out_time_us=1\nprogress=end\n")["ended"])

    def test_copy_command_lines(self):
        self.assertEqual(S.parse_copy("cp", ["cp", "-R", "/a/My Folder", "/Volumes/Archive/dst"]),
                         (["/a/My Folder"], "/Volumes/Archive/dst"))
        self.assertEqual(S.parse_copy("rsync", ["rsync", "-a", "--info=progress2", "-e", "ssh -p 22", "src/", "host:/dst"]),
                         (["src/"], "host:/dst"))
        self.assertIsNone(S.parse_copy("rsync", ["rsync", "--server", "-logDtpre.iLsfxC", ".", "/dst"]))
        self.assertEqual(S.parse_copy("ditto", ["ditto", "--arch", "arm64", "a", "b"]), (["a"], "b"))
        self.assertEqual(S.place("/Volumes/Archive/x/y.mov"), "Archive")
        self.assertEqual(S.place("host:/dst"), "host")
        self.assertEqual((S.place("/nowhere/Renders/"), S.place("/nowhere/Renders/final.mp4")), ("Renders", "Renders"))

    def test_rsync_progress(self):
        line = "  1,234,567  45%   12.3MB/s    0:00:10 (xfr#3, to-chk=7/20)\n"
        self.assertEqual(S.rsync_log(line, True)["pct"], 45.0)
        est = S.rsync_log(line, False)                       # per-file percent is not overall progress
        self.assertEqual((est["pct"], est["approx"]), (65.0, True))
        self.assertIsNone(S.rsync_log("building file list ... done\n", True)["pct"])

    def test_time_left(self):
        self.assertAlmostEqual(S.eta_from([(0, 10), (30, 20), (60, 30)], 60), 210, delta=1)
        self.assertIsNone(S.eta_from([(0, 10)], 5))
        self.assertIsNone(S.eta_from([(0, 10), (60, 10)], 60))          # no movement: no promise
        self.assertIsNone(S.eta_from([(0, 10), (4, 12)], 4))            # too little evidence yet

    def test_words(self):
        self.assertEqual((S.fmt_bytes(1.5e9), S.fmt_bytes(154e9), S.fmt_bytes(999)), ("1.5 GB", "154 GB", "999 B"))
        self.assertNotIn("abcdef1234567890", S.clean("upload token=abcdef1234567890 done"))
        self.assertNotIn("sk-", S.clean("key sk-abcdefghijklmnopqrstuvwx"))
        self.assertEqual(S.project_for(WORK / "lab" / "admin" / "leads"), "Booking")
        self.assertIsNone(S.project_for("/tmp/elsewhere"))
        self.assertEqual(S.project_label("Lab — everything", str(WORK / "lab")), "Lab")
        self.assertEqual(S.project_label("$ Growth", "/somewhere/new"), "Growth")


class Cards(unittest.TestCase):
    def guard(self, **kw):
        st = {"id": "20261201-1-x", "name": "solve-final", "state": "running", "started_t": 100.0, "pgid": 77,
              "cwd": str(WORK / "lab" / "admin")}
        st.update(kw)
        return S.guard_card(st, 200.0, {"20261201-0-y": "solve-prep"})

    def test_power_guard_states(self):
        self.assertEqual(self.guard()["state"], "running")
        self.assertEqual(self.guard()["owner"], "Booking")
        paused = self.guard(state="paused", paused_reason="on battery (41%)")
        self.assertEqual(paused["state"], "paused")
        self.assertIn("on battery (41%)", paused["note"])
        self.assertIn("Low Power Mode", self.guard(state="paused", paused_reason="Low Power Mode on")["note"])
        queued = self.guard(state="waiting", after="20261201-0-y")
        self.assertEqual((queued["state"], queued["note"]), ("queued", "Waiting for solve-prep to finish."))
        blocked = self.guard(state="waiting", after="20261201-0-y", attention=["2026-12-01T10:00:00", "released but preflight refuses: disk low", 1])
        self.assertEqual(blocked["state"], "blocked")
        self.assertIn("disk low", blocked["note"])
        self.assertEqual(self.guard(state="died")["state"], "lost")
        self.assertEqual((self.guard(state="finished")["state"], self.guard(state="finished")["pct"]), ("done", 100.0))
        self.assertEqual(self.guard(state="failed", exit_code=3)["note"], "exit 3")
        self.assertEqual(self.guard(state="orphaned")["state"], "running")

    def test_reported_job_states(self):
        now = 10_000.0
        base = {"id": "cuts", "name": "Recycle cuts", "state": "running", "done": 5, "total": 12, "unit": "clips",
                "started_t": now - 600, "updated_t": now - 5, "samples": [[now - 60, 30.0], [now - 5, 41.7]]}
        c = S.reported_card(base, {}, now)
        self.assertEqual((c["state"], round(c["pct"], 1), c["detail"]), ("running", 41.7, "5 of 12 clips"))
        self.assertIsNotNone(c["eta_s"])
        quiet = S.reported_card(dict(base, updated_t=now - 1500), {}, now)
        self.assertEqual(quiet["state"], "quiet")
        self.assertIn("25 min", quiet["note"])
        self.assertEqual(S.reported_card(dict(base, wait="waiting for the render"), {}, now)["state"], "queued")
        self.assertEqual(S.reported_card(dict(base, state="done"), {}, now)["state"], "done")
        self.assertEqual(S.reported_card(dict(base, state="failed", note="exit 1"), {}, now)["note"], "exit 1")
        unknown = S.reported_card({"id": "x", "state": "running", "updated_t": now}, {}, now)
        self.assertIsNone(unknown["pct"])                    # no figure given: none invented


class Processes(unittest.TestCase):
    def test_single_file_copy_has_exact_progress_speed_and_time_left(self):
        s, src = sampler(), ROOT / "master.mov"
        with open(src, "wb") as f:
            f.truncate(60_000_000)                           # sparse: takes no real space
        s.mac.args[40] = ["cp", str(src), "/Volumes/Archive/masters/"]
        got = None
        for age, moved in ((6, 6_000_000), (12, 12_000_000), (18, 18_000_000), (24, 24_000_000), (30, 30_000_000)):
            s.mac.files[(40, 4)] = {"path": str(src), "offset": moved, "read": True, "write": False}
            got = step(s, [row(40, "/bin/cp", age)], 1000.0 + age)
        card = got["Copy master.mov to Archive"]
        self.assertEqual((card["state"], round(card["pct"]), card["approx"]), ("running", 50, False))
        self.assertEqual(card["speed"], "1.0 MB/s")
        self.assertAlmostEqual(card["eta_s"], 30, delta=3)
        self.assertEqual(card["detail"], "30.0 MB of 60.0 MB moved")

    def test_copy_without_a_readable_offset_is_marked_as_an_estimate(self):
        s, src = sampler(), ROOT / "other.mov"
        with open(src, "wb") as f:
            f.truncate(10_000_000)
        s.mac.args[42] = ["cp", str(src), "/Volumes/Archive/"]
        s.mac.io[42] = (0, 2_500_000)                        # only the disk-write counter is available
        card = step(s, [row(42, "/bin/cp", 25)], 1500.0)["Copy other.mov to Archive"]
        self.assertEqual((round(card["pct"]), card["approx"]), (25, True))

    def test_young_process_has_no_card_yet(self):
        s = sampler()
        s.mac.args[41] = ["cp", "/a", "/b"]
        self.assertEqual(step(s, [row(41, "/bin/cp", 8)], 1000.0), {})

    def test_ffmpeg_progress_from_its_log_then_finished(self):
        s, log = sampler(), ROOT / "render.log"
        head = "Input #0, mov, from 'in.mov':\n  Duration: 00:02:00.00, start: 0.0\n"
        s.mac.args[50] = ["ffmpeg", "-i", "/nowhere/in.mov", "/out/final cut.mp4"]
        s.mac.files[(50, 2)] = {"path": str(log), "offset": 0, "read": False, "write": True}
        log.write_text(head + "frame=1 time=00:00:30.00 bitrate=1 speed=1.5x\n")
        step(s, [row(50, "/opt/homebrew/bin/ffmpeg", 30)], 2000.0)
        log.write_text(head + "frame=2 time=00:01:00.00 bitrate=1 speed=1.5x\n")
        card = step(s, [row(50, "/opt/homebrew/bin/ffmpeg", 70)], 2040.0)["Render final cut.mp4"]
        self.assertEqual((round(card["pct"]), card["approx"], card["speed"]), (50, False, "1.5× real time"))
        self.assertAlmostEqual(card["eta_s"], 40, delta=1)
        log.write_text(head + "video:10kB audio:2kB subtitle:0kB other streams:0kB global headers:0kB muxing overhead: 0.5%\n")
        done = step(s, [], 2050.0)["Render final cut.mp4"]
        self.assertEqual((done["state"], done["pct"]), ("done", 100.0))

    def test_ffmpeg_without_a_log_is_honestly_unknown(self):
        s = sampler()
        s.mac.args[51] = ["ffmpeg", "-i", "/nowhere/a.mov", "-i", "/nowhere/b.wav", "/out/mix.mp4"]
        card = step(s, [row(51, "/opt/homebrew/bin/ffmpeg", 40)], 3000.0)["Render mix.mp4"]
        self.assertIsNone(card["pct"])
        self.assertIn("log", card["unknown_why"])

    def test_a_run_that_stops_early_says_where_it_stopped(self):
        s, log = sampler(), ROOT / "stopped.log"
        log.write_text("Input #0, mov, from 'in.mov':\n  Duration: 00:02:00.00, start: 0.0\nframe=1 time=00:01:14.40 speed=1x\n")
        s.mac.args[52] = ["ffmpeg", "-i", "/nowhere/in.mov", "/out/cut.mp4"]
        s.mac.files[(52, 2)] = {"path": str(log), "offset": 0, "read": False, "write": True}
        step(s, [row(52, "/opt/homebrew/bin/ffmpeg", 80)], 4000.0)
        ended = step(s, [], 4010.0)["Render cut.mp4"]
        self.assertEqual((ended["state"], ended["result"]), ("ended", "stopped at about 62%"))
        self.assertEqual(step(s, [], 4010.0 + S.KEEP_ENDED_S + 1), {})       # and it does not linger

    def test_short_runs_fold_into_one_card(self):
        s, now = sampler(), 5000.0
        for i in range(4):                                   # four 10-second ffmpeg pieces, one after another
            pid = 60 + i
            s.mac.args[pid] = ["ffmpeg", "-i", f"/nowhere/seg{i}.mov", f"/out/seg{i}.mp4"]
            step(s, [row(pid, "/opt/homebrew/bin/ffmpeg", 2)], now)
            now += 10
            cards = step(s, [], now)
        self.assertEqual(list(cards), ["Rendering in short pieces"])
        card = cards["Rendering in short pieces"]
        self.assertEqual((card["state"], card["pct"], card["detail"]), ("running", None, "4 pieces finished"))
        self.assertEqual(step(s, [], now + S.PIECES_WINDOW_S + 1), {})        # quiet again once the stream stops

    def test_owner_is_the_thread_that_started_it(self):
        s = sampler()
        s.title_for = lambda kind, key: ("Film — Round 8 render", "Film") if key == "abcd1234-ef" else None
        s.mac.args[70] = ["/Users/x/.local/share/claude/versions/2.1/claude", "--session-id=abcd1234-ef"]
        s.mac.args[71] = ["cp", "/a/file", "/b/"]
        rows = [row(70, "/Users/x/.local/share/claude/versions/2.1/claude", 900), row(72, "/bin/zsh", 50, ppid=70),
                row(71, "/bin/cp", 40, ppid=72)]
        card = step(s, rows, 6000.0)["Copy file to b"]
        self.assertEqual(card["owner"], "Film — Round 8 render")
        other = S.Owners(s, {1: row(1, "/sbin/launchd", 9, uid=0), 80: row(80, "/usr/libexec/logd", 9, uid=0)}).of(80)
        self.assertEqual(other["label"], "macOS")


class WaitingAndWorking(unittest.TestCase):
    """The panel must represent both the waiting and the working scenarios."""

    def test_a_detached_job_keeps_its_thread(self):
        s = sampler()
        s.slow.values["title:thread:thread-abc-1234"] = ("Shop — Bench render", "Shop")
        table = {1: row(1, "/sbin/launchd", 9, uid=0), 70: row(70, "/opt/homebrew/bin/ffmpeg", 90, ppid=1)}
        s.mac.env[70] = {"thread": "thread-abc-1234"}
        own = S.Owners(s, table).of(70)
        self.assertEqual((own["title"], own["project"]), ("Shop — Bench render", "Shop"))
        table[71] = row(71, "/opt/homebrew/bin/ffmpeg", 90, ppid=1)
        self.assertIsNone(S.Owners(s, table).of(71)["label"])

    def test_demo_waiting_shows_every_kind_of_wait_beside_work(self):
        d = S.demo("waiting")
        waiting = {j["state"] for j in d["jobs"] if j["group"] == "waiting"}
        working = [j for j in d["jobs"] if j["group"] == "working"]
        self.assertTrue({"paused", "queued", "quiet"} <= waiting)
        self.assertEqual(len(d["agents"]["waiting"]), 2)                     # threads that need the user
        self.assertTrue(d["agents"]["working"])
        self.assertTrue(any(j["pct"] is not None and not j["approx"] for j in working))    # measured
        self.assertTrue(any(j["pct"] is not None and j["approx"] for j in working))        # estimated
        self.assertTrue(any(j["pct"] is None and j.get("unknown_why") for j in working))   # honestly unknown
        self.assertEqual(d["headline"]["level"], "attention")
        self.assertIn("waiting on you", d["headline"]["text"])
        self.assertTrue(any(v["mounted"] is False for v in d["volumes"]))

    def test_demo_busy_and_calm(self):
        busy, calm = S.demo("busy"), S.demo("calm")
        self.assertEqual(busy["headline"]["level"], "busy")
        self.assertIn("ffmpeg", busy["headline"]["text"])
        self.assertFalse([j for j in busy["jobs"] if j["group"] == "waiting"])
        self.assertGreaterEqual(len([j for j in busy["jobs"] if j["group"] == "working"]), 3)
        self.assertEqual(calm["headline"]["text"], "All quiet. Nothing is running and nothing is waiting.")
        for d in (busy, calm, S.demo("waiting")):
            json.dumps(d)                                                    # what the page receives
            for j in d["jobs"]:
                self.assertIn(j["group"], ("waiting", "working", "ended"))

    def test_live_jobs_sort_into_waiting_working_and_ended(self):
        for f in S.REPORTS.glob("*.json") if S.REPORTS.exists() else []:
            f.unlink()
        P.report("render", name="Render episode", done=3, total=10, unit="clips")
        P.report("upload", name="Upload masters", wait="waiting for the render to finish")
        P.report("old", name="Index rebuild", pct=71)
        P.report("thumbs", name="Thumbnails", done=4, total=4, state="done")
        stale = json.loads((S.REPORTS / "old.json").read_text())
        stale["updated_t"] -= S.QUIET_S + 60
        (S.REPORTS / "old.json").write_text(json.dumps(stale))
        s = sampler()
        jobs = s.jobs({}, S.Owners(s, {}), time.time())
        by = {j["title"]: j for j in jobs}
        self.assertEqual((by["Render episode"]["group"], round(by["Render episode"]["pct"])), ("working", 30))
        self.assertEqual((by["Upload masters"]["group"], by["Upload masters"]["state"]), ("waiting", "queued"))
        self.assertEqual((by["Index rebuild"]["group"], by["Index rebuild"]["state"]), ("waiting", "quiet"))
        self.assertEqual((by["Thumbnails"]["group"], by["Thumbnails"]["state"]), ("ended", "done"))
        self.assertEqual([j["group"] for j in jobs], sorted((j["group"] for j in jobs), key=["waiting", "working", "ended"].index))
        snap = dict(S.demo("calm"), jobs=jobs)
        self.assertIn("gone quiet", S.headline(snap)["text"] + S.headline(snap).get("sub", ""))

    def test_a_guard_job_adopts_the_transfer_it_started_and_agent_reports(self):
        s, src = sampler(), ROOT / "big.mov"
        src.write_bytes(b"\0" * 2_000_000)
        guard = S.guard_card({"id": "g1", "name": "vault-copy", "state": "running", "started_t": 1.0, "pgid": 900}, 2.0)
        s.read_guard = lambda: [dict(guard)]
        s.mac.args[91] = ["ditto", str(src), "/Volumes/Archive/big.mov"]
        s.mac.io[91] = (1_000_000, 1_000_000)
        table = {91: row(91, "/usr/bin/ditto", 30, pgid=900)}
        jobs = s.jobs(table, S.Owners(s, table), 7000.0)
        self.assertEqual(len(jobs), 1)                                       # one card, not two
        self.assertEqual((jobs[0]["title"], round(jobs[0]["pct"]), jobs[0]["detail"]), ("vault-copy", 50, "Copy big.mov to Archive"))

    def test_headline_puts_what_needs_you_first(self):
        d = S.demo("busy")
        d["agents"]["waiting"] = [{"title": "Inbox — Send staged replies", "project": "Inbox", "since": 1, "why": "asked you a question"}]
        self.assertEqual(S.headline(d)["text"], "“Inbox — Send staged replies” is waiting on you.")
        d = S.demo("busy")
        d["mem"]["pressure"] = "critical"
        self.assertEqual(S.headline(d)["level"], "critical")


class ProgressCli(unittest.TestCase):
    def test_report_file(self):
        P.main(["set", "ep12", "--name", "Render  episode 12", "--done", "5", "--total", "12", "--unit", "clips"])
        r = json.loads((P.JOBS / "ep12.json").read_text())
        self.assertEqual((r["name"], r["done"], r["total"], r["state"]), ("Render episode 12", 5.0, 12.0, "running"))
        self.assertEqual(len(r["samples"]), 1)
        P.main(["done", "ep12"])
        self.assertEqual(json.loads((P.JOBS / "ep12.json").read_text())["state"], "done")
        P.main(["set", "ep12", "--pct", "3"])                                # the id reused for a new run starts clean
        again = json.loads((P.JOBS / "ep12.json").read_text())
        self.assertEqual((again["state"], again["pct"], "done" in again), ("running", 3.0, False))
        P.main(["clear", "ep12"])
        self.assertFalse((P.JOBS / "ep12.json").exists())

    def test_ids_cannot_escape_the_folder(self):
        for bad in ("../x", "a/b", "", ".hidden", "x" * 80):
            with self.assertRaises(SystemExit):
                P.report(bad, pct=1)


class Server(unittest.TestCase):
    def test_routes_and_refusals(self):
        aw = load("agent_wall")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            aw.PORT = sock.getsockname()[1]
        server = aw.start_server(45)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{aw.PORT}"

        def get(path, **headers):
            try:
                with urllib.request.urlopen(urllib.request.Request(base + path, headers=headers), timeout=5) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                return e.code, b""

        code, page = get("/status")
        self.assertEqual(code, 200)
        self.assertIn(b"Waiting", page)
        self.assertIn(b"Working", page)
        code, body = get("/status.json?demo=waiting")
        self.assertEqual((code, json.loads(body)["demo"]), (200, "waiting"))
        self.assertEqual(get("/status.json?demo=waiting", Host="evil.example")[0], 403)             # DNS rebinding
        self.assertEqual(get("/status.json?demo=waiting", **{"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(get("/shutdown", **{"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertFalse(aw.STOP.is_set())
        self.assertEqual(get("/nope")[0], 404)
        self.assertEqual(get("/shutdown")[0], 200)
        self.assertTrue(aw.STOP.is_set())


if __name__ == "__main__":
    try:
        unittest.main(verbosity=1)
    finally:
        TMP.cleanup()
