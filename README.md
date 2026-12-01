# Agent status panel

A calm, local status page for a Mac that runs coding agents: what is **waiting**, what is **working** (with progress, speed and time left where it can be known), and how loaded the machine is. Built to sit in [T3 Code](https://github.com/pingdotgg/t3code)'s preview panel, but it is a plain web page and works in any browser.

Python standard library only. No sudo, no dependencies, no network beyond `127.0.0.1`, no model calls.

![The panel with work in progress](docs/busy.png)

![The panel with things waiting](docs/waiting.png)

## What it shows

- **Waiting:** T3 threads that need you (an approval or a question), and jobs that are paused, queued, blocked or have gone quiet.
- **Working:** renders, copies and agent jobs, each with a progress bar, speed and time left when those can be measured, and an honest "progress unknown" with the reason when they can't. Each job names the agent thread that started it.
- **Just ended:** what finished, failed or stopped in the last few minutes.
- **This Mac:** processor (with per-core strip and recent average and peak), memory pressure, graphics load, power and thermal state, and the heaviest apps right now with the thread behind them.
- **Storage:** free space on the startup disk and every external drive; drives you pin stay listed when unplugged, with when they were last seen.

The **Agents** tab is a second view: a wall of every Codex and Claude Code session's live activity, read from their session logs on disk. It shows real agent text (obvious keys and tokens are redacted), so mind who can see your screen.

## Where the numbers come from

| Job | Progress source | Exact? |
|---|---|---|
| ffmpeg | its `-progress` file or log against the input's length | yes |
| one-file `cp` | the source file's read position | yes |
| folder `cp`, `ditto`, `rsync` | bytes written against the source size | estimate, marked "about" |
| anything an agent reports | `./progress set …` | as reported |
| anything else | shown as running, progress unknown | n/a |

Machine readings use direct system calls (`host_statistics`, `proc_pid_rusage`, `sysctl`) plus one `ps` and one `ioreg` per sample. GPU load is the figure macOS publishes without admin rights, so there is no per-app GPU. Thread names come from T3's local database, opened read-only; only titles are read, never message text.

## Run it

Requires macOS and Python 3.11 or newer.

```sh
python3 agent_wall.py serve      # then open http://127.0.0.1:47823/status
python3 agent_wall.py stop
```

Try it without real jobs: add `?demo=calm`, `?demo=busy` or `?demo=waiting` to the URL. `?theme=dark` or `?theme=light` forces a theme. Set `AGENT_WALL_PORT` to use another port.

It samples only while a page is open and visible (every 3 seconds). Measured on an M4 Pro: about 45–70 ms per sample, 1–3% of one core. Closed or hidden, it does nothing. Nothing starts at login.

### In T3 Code

Add a project action (Settings → Projects → Actions) that runs `python3 /path/to/agent_wall.py serve` with preview URL `http://127.0.0.1:47823/status` and "open preview" on. Bind a key to it in T3's keybindings with the command `script.<action-id>.run`.

## Report progress from an agent or script

```sh
./progress set  ep12 --name "Render episode 12" --done 5 --total 12 --unit clips
./progress set  ep12 --done 6 --total 12 --note "cutting clip 7"
./progress set  upload --name "Upload masters" --wait "waiting for the render"
./progress done ep12        # or: ./progress fail ep12 --note "exit 1"
```

From Python: `from progress import report; report("ep12", done=6, total=12)`. The panel works out speed and time left from successive calls. A job that stops reporting for 10 minutes is shown as "gone quiet". Names and notes appear on screen, so don't put secrets in them.

## Configure

Copy `status-config.example.json` to `status-config.json` (git-ignored):

- `pinned_drives`: drive names that stay listed when unplugged.
- `projects`: folder → short label, used to name the project behind a job.
- `data_dir`: where agent reports and the drives-last-seen file live.
- `longjob_module`: optional path to a Python adapter for a job supervisor. It must provide `all_jobs()` and `effective(state)`; the panel shows those jobs as "power-guard" cards with paused, queued and blocked states. Leave `null` if you don't have one.

## Test

```sh
python3 -I test_status.py        # 27 tests: parsers, progress maths, states, routes
python3 -I test_agent_wall.py
```

Tests fake the process table and use a temp folder and an OS-picked port; they read no real jobs, drives or T3 data.

## Limits

- macOS only.
- A job detached from its agent keeps its thread name only when its program is not a built-in macOS tool (macOS hides those programs' environment), so a detached `cp` or `ditto` shows its project instead.
- T3's database layout is not a public interface; if it changes, thread names and the "needs you" list go blank and the rest keeps working.

## How this differs from T3 Code's own diagnostics

T3 Code ships a resource monitor (Settings → Maintenance → Diagnostics, plus a sidebar warning when the machine is under pressure). That is a deep diagnostic of T3's own process tree: CPU, memory and I/O history per process, traces, logs and kill controls. This panel answers a different question at a glance: which job is how far along, when it will finish, what is waiting on you, and how much room each drive has. It also sees work T3 didn't start.

Not affiliated with T3 Code. MIT licence.
