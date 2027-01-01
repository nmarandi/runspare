# Contributing

Thank you for helping. Bug reports, fixes and reports of what works on your machines are all welcome.

- **Found a bug?** [Open an issue](https://github.com/nmarandi/runspare/issues/new/choose). `runspare doctor` shows
  most setup problems.
- **Found a security problem?** Report it [privately](SECURITY.md), not in an issue.
- **Want a new feature?** Open an issue first, so nobody writes code that does not fit.

## Run the tests

You need Python 3.11 or newer and git. In a virtual environment:

```sh
pip install -e ".[dev]"
pytest -q -n 4
```

The tests need no second machine. GitHub runs them on Windows, Linux and macOS for every pull request, plus
`tests/ssh_smoke.sh` over real SSH.

## Rules for changes

- `runner.py`, `probe.py` and `detect.py` are sent to the other machines. They use only Python's standard library and
  must run on Python 3.9.
- Never put text from a user or an agent into a command line or path unquoted. Start local programs without a shell.
- Machines come only from the user's `hosts.json`, never from an agent.
- A fix comes with a test that fails without it.
- Keep it small. A new dependency or option needs a good reason.
- Use made-up names and addresses in examples and tests, never those of real machines.

By contributing you agree that your work is shared under the [MIT license](../LICENSE), and that you follow the
[code of conduct](CODE_OF_CONDUCT.md).
