## Heavy commands

Several machines are available through `smart-run`, which picks the freest one itself.

- Run builds, full test suites, benchmarks, batch scripts and ML or OCR jobs with `smart-run -- COMMAND`, or the
  `run_on_best_host` tool if you have it. Use `-c "a && b"` for shell syntax.
- Run everything quick, interactive or stateful locally as usual: `ls`, `git`, edits, a single quick test, dev servers.
- Do not check machine load first. That is what `smart-run` does.
- Files a command creates stay on the other machine. Ask for the ones you need: `--pull dist`.
- GPU jobs need `--gpu`. Jobs that need a tool or system only some machines have need `--needs TAG`.
- Exit code 125 means `smart-run` itself failed, not the command. If it says the connection was lost, the command may
  have finished: check before running it again.
