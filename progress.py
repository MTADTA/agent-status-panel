"""Tell the Status panel how far along a long job is. No server needed: it writes one small file.

  ./progress set  ep12-render --name "Render episode 12" --done 5 --total 12 --unit clips
  ./progress set  ep12-render --done 6 --total 12 --note "cutting clip 7"
  ./progress set  vault-copy --pct 41.5
  ./progress set  upload --name "Upload masters" --wait "waiting for the render to finish"
  ./progress done ep12-render
  ./progress fail ep12-render --note "ffmpeg exited 1 on clip 7"
  ./progress list | clear <id>

Call `set` whenever the number changes (every few seconds is plenty). The panel works out speed and time
left from successive calls, shows the job under Working (or Waiting with --wait), and moves it to
"Just ended" on done or fail. A job that stops reporting for 10 minutes is shown as "gone quiet";
a finished one is cleared 15 minutes later. Inside a power-guard job the report fills that job's card.

From Python:  from progress import report; report("ep12-render", done=6, total=12)
Names and notes appear on screen: describe the work, never paste secrets or private messages.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def jobs_dir() -> Path:
    """Same folder status.py reads: `data_dir` in status-config.json, else the default."""
    data = "~/.local/share/agent-status-panel"
    try:
        data = json.loads((HERE / "status-config.json").read_text()).get("data_dir") or data
    except (OSError, ValueError):
        pass
    return (HERE / os.path.expanduser(str(data))).resolve() / "jobs"


JOBS = jobs_dir()
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def path_for(job_id: str) -> Path:
    if not ID.fullmatch(job_id or ""):
        raise SystemExit("progress: the id must be 1-64 letters, digits, dots, dashes or underscores")
    return JOBS / f"{job_id}.json"


def read(job_id: str) -> dict:
    try:
        return json.loads(path_for(job_id).read_text())
    except (OSError, ValueError):
        return {}


def report(job_id: str, name: str | None = None, done: float | None = None, total: float | None = None,
           pct: float | None = None, unit: str | None = None, note: str | None = None, wait: str | None = None,
           state: str = "running") -> dict:
    """Create or update a job report. Returns what was written."""
    now = time.time()
    path, r = path_for(job_id), read(job_id)
    if r.get("state") in ("done", "failed") and state == "running":
        r = {}                                      # the id is being reused for a new run
    r.setdefault("id", job_id)
    r.setdefault("started_t", now)
    r.setdefault("cwd", os.getcwd())
    for key, env in (("thread_id", "T3CODE_THREAD_ID"), ("guard_job", "GUARD_JOB_ID")):
        if os.environ.get(env):
            r.setdefault(key, os.environ[env])
    if name:
        r["name"] = " ".join(name.split())[:80]
    if unit is not None:
        r["unit"] = unit[:16]
    if done is not None:
        r["done"] = done
    if total is not None:
        r["total"] = total
    if pct is not None:
        r["pct"] = max(0.0, min(100.0, float(pct)))
    elif done is not None or total is not None:
        r.pop("pct", None)                          # counts win over an older percentage
    r["note"] = " ".join(note.split())[:200] if note else None
    r["wait"] = " ".join(wait.split())[:200] if wait else None
    r["state"], r["updated_t"] = state, now
    cur = r.get("pct")
    if cur is None and r.get("total"):
        cur = 100.0 * (r.get("done") or 0) / r["total"]
    samples = r.get("samples") or []
    if cur is not None and state == "running":
        if samples and now - samples[-1][0] < 5:
            samples[-1] = [round(now, 1), round(cur, 3)]
        else:
            samples.append([round(now, 1), round(cur, 3)])
    r["samples"] = samples[-60:]
    JOBS.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(r))
    os.replace(tmp, path)
    return r


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="progress", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("set", "done", "fail"):
        p = sub.add_parser(cmd)
        p.add_argument("id")
        p.add_argument("--name")
        p.add_argument("--note")
        if cmd == "set":
            p.add_argument("--done", type=float)
            p.add_argument("--total", type=float)
            p.add_argument("--pct", type=float)
            p.add_argument("--unit")
            p.add_argument("--wait", help="what the job is waiting for; shows it under Waiting")
    sub.add_parser("clear").add_argument("id")
    sub.add_parser("list")
    a = ap.parse_args(argv)
    if a.cmd == "set":
        if a.total is not None and a.total <= 0:
            raise SystemExit("progress: --total must be above zero")
        report(a.id, a.name, a.done, a.total, a.pct, a.unit, a.note, a.wait)
    elif a.cmd in ("done", "fail"):
        report(a.id, a.name, note=a.note, state="done" if a.cmd == "done" else "failed")
    elif a.cmd == "clear":
        try:
            path_for(a.id).unlink()
        except FileNotFoundError:
            pass
    else:
        for f in sorted(JOBS.glob("*.json")):
            try:
                r = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            pct = r.get("pct") if r.get("pct") is not None else (100 * (r.get("done") or 0) / r["total"] if r.get("total") else None)
            print(f"{r.get('id'):<24} {r.get('state'):<8} {'' if pct is None else f'{pct:5.1f}%':<7} {r.get('name') or ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
