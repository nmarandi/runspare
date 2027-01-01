# Statistics page: short design

**Why:** see how long each task takes and on which machine, and whether sending work away pays off.

**What people get:** `runspare stats` writes one local page, opens it in the browser when run in a terminal, and prints a
short summary. Both cover the last 30 days: totals, time per machine, each task side by side per machine, latest runs.

**Approaches**

1. *Local page written on demand, plus a terminal summary (chosen).* No server, nothing uploaded. A snapshot. Replaced by the live page in 0.3.0.
2. Terminal table only: smaller, but not the page that was asked for.
3. Live web page: needs a server running all the time for little benefit.

**Decided**

- After each run one JSON line is added to `~/.runspare/history.jsonl`, from the command line and the MCP server alike.
- The command text is saved, shortened to 300 characters. Values given with `--env` are not.
- `"history_runs"` in `hosts.json` sets how many runs are kept, 10000 unless changed. 0 turns saving off.
- Two times are saved: the whole run, and the command alone. The page sums the command alone and shows both as typical.

**My calls**

- Runs that never started a command, and dry runs, are not saved. Cancelled and lost ones are.
- "Typical" is the middle value of the runs that succeeded, because failed ones often stop early.
- A task is the same command in the same folder.
- Saving never makes a run fail.
- Since 0.3.0 this is the lower part of the live page, see the [live design](2027-01-01-live-design.md). No page file is saved.
- The page opens with a 24-hour clock, one ring per machine, brighter where it was busier. Then a chart per day, bars per
  task and machine, and the latest runs. Each machine keeps one color everywhere.
- "Faster" is only said when two machines each have three successful runs of a task, and it counts copying.

**Limits:** only runs started through runspare, on the PC they were started from, from this version on.
