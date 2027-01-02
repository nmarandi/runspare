# Waiting line: short design

**Why:** when every machine is busy, one more task makes all of them slow, or fails because memory runs out.

**What people get:** a task starts at once if a machine is free. Otherwise it waits in line, says its place, and starts as soon
as a machine is free. After 10 minutes it starts anyway on the freest one.

**Approaches**

1. *Every waiting task checks for itself, with small files in `~/.runspare/queue` as the line (chosen).* Nothing to install or
   keep running, and a closed task leaves the line by itself because its file lock goes away.
2. A background service that hands out tasks: exact, but one more program to start, update and repair.
3. A fixed number of tasks per machine: simple, but blind to everything that was not started by runspare.

**Decided**

- Busy means processor above 90% (`busy_cpu_percent`) or memory above 85% (`busy_memory_percent`).
- First come, first served over all sessions on this computer. A task only waits for those ahead that could use the same machine.
- One start at a time per machine: the next task waits until the last one has run for 10 seconds and shows up in the load.
- After `max_wait_minutes` (default 10) the task runs anyway on the freest machine. 0 turns the line off.

**My calls**

- A machine that was busy must be free in two readings, 5 seconds apart. A new task does not wait when a machine is free.
- Only tasks that could be next measure the machines. The others just watch the line.
- Copying files or a setup step keeps a machine reserved for 2 minutes at most.
- `--host NAME` never waits: you chose. `--dry-run` only says that a real run would wait.
- `--timeout` and the saved times count without the waiting. Results have `waited_seconds`.
- Linux and macOS use the processor use of this moment here, because the one-minute average reacts too late. The score is unchanged.
- If the line itself breaks, for example on a full disk, the task runs without it and says so.

**Left out:** waiting for GPU memory (still an error, as before), tasks started on other computers (they only count as load),
priorities, and moving tasks in the line.
