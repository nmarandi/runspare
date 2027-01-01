# One live page: short design

**Why:** see how busy every machine is right now, and where the next job would go.

**What people get:** `runspare stats` opens one page. On top: moving charts of processor, memory and graphics card for each
machine over the last 60 readings. Below: the statistics, which pick up new runs every 10 seconds. It runs until Ctrl+C.

**Approaches**

1. *A small web server on this computer while the command runs (chosen).* Same look as the statistics page.
2. Updating bars in the terminal: smallest, but not what was asked for.
3. A service that always runs: costs load and setup when nobody is watching.

**Decided**

- Nothing runs when nobody is watching: everything ends with the command.
- One SSH connection per machine stays open and sends a reading every 5 seconds (`live_seconds`), instead of a new connection each time.

**My calls**

- Without a terminal and a screen, `runspare stats` prints the summary and ends, so agents and scripts never wait.
- `probe.py` does the measuring, so nothing has to be installed. Glances is not used here.
- On Linux and macOS the page shows the processor use of this moment. Choosing a machine still uses the one-minute average.
- "Next job goes to" comes from the same code that chooses for real, for a plain command without tags or GPU.
- The server listens on 127.0.0.1 only, and its address holds a random key, so other users and websites cannot read it.
- The other side stops by itself when the connection closes, or when it hears nothing for a minute.
- Each run is saved with the id of the Claude Code or Codex session that started it. Claude Code titles are looked up for the
  page only, and not saved.
- Temperature is for information only and never changes the choice. It is marked "may not be real" unless it surely is the
  processor's own sensor, which only Linux tells. macOS gives it to administrators only, so nothing is shown there.
- A machine that does not answer is tried again every 5 seconds and shown as offline meanwhile.
