# Security

## Report a problem

Use the [private form](https://github.com/nmarandi/runspare/security/advisories/new). Please do not open a public issue.
Say which version you use, what an attacker could do and how to repeat it. Leave out real passwords, keys and addresses.

This is a small volunteer project, so there is no promised response time.

Only the newest release gets fixes.

## What counts

runspare runs commands on your own machines with your full rights. That is its job, and it is not a sandbox. `allow`
and `deny` rules prevent accidents, not attacks.

These are security problems:

- Text in an argument, path or file name runs as a command of its own.
- An agent reaches a machine that is not in `hosts.json`.
- A project's setup step runs on another machine before you approved it with `runspare trust`.
- Files are read or written outside the project and runspare's own folders.
- Files that git ignores are sent without being listed in `include`.

These are not:

- A command you or your agent started does something harmful.
- Someone who already controls your account or one of your machines can control runspare too.
