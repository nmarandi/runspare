## Heavy commands

Several machines are available through `runspare`, which picks the freest one itself.

- Run builds, full test suites, benchmarks, batch scripts and ML or OCR jobs with `runspare -- COMMAND`, or the
  `run_on_best_host` tool if you have it. Use `-c "a && b"` for shell syntax.
- Run everything quick, interactive or stateful locally as usual: `ls`, `git`, edits, a single quick test, dev servers.
- Do not check machine load first. That is what `runspare` does.
- When all machines are busy, the command waits in line and starts by itself. Do not send it again or run it directly;
  do other work meanwhile, with the command in the background if you can.
- Files a command creates stay on the other machine. Ask for the ones you need: `--pull dist`.
- GPU jobs need `--gpu`. Jobs that need a tool or system only some machines have need `--needs TAG`.
- Exit code 125 means `runspare` itself failed, not the command. If it says the connection was lost, the command may
  have finished: check before running it again.
