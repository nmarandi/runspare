# Appendix: other tools

Nothing here is built in. It is a guide to what to use when `smart-run` is not the right fit.

## When to use something else, or both

| Need | Tool | With `smart-run`? |
|---|---|---|
| Many independent small jobs on one machine | [GNU Parallel](https://www.gnu.org/software/parallel/) with `--load` and `--memfree` | Yes: send the whole `parallel` command to one host |
| One large C or C++ build spread over machines | [distcc](https://www.distcc.org) with [ccache](https://ccache.dev), or [Icecream](https://github.com/icecc/icecream), which also picks free machines itself | Instead of it, for that build. All machines need matching compilers |
| Docker image builds on a stronger machine | [BuildKit remote builders](https://docs.docker.com/build/builders/) (`docker buildx create`) | Instead of it: Docker sends its own files and cache |
| Python, OCR or ML work split into tasks that share data | [Ray](https://www.ray.io) | Instead of it, once one machine is not enough for one job |
| Many machines, queues, restarts, services | [HashiCorp Nomad](https://www.nomadproject.io), which also has community MCP servers | Instead of it |

`smart-run` sends one whole command to one machine. It does not split work.

## Related projects

Checked in January 2027.

| Project | What it is for | How `smart-run` differs |
|---|---|---|
| [bvisible/mcp-ssh-manager](https://github.com/bvisible/mcp-ssh-manager) | Managing servers over SSH, with approvals and an audit trail | You or the agent name the server each time |
| [tufantunc/ssh-mcp](https://github.com/tufantunc/ssh-mcp), [Harsh-2002/SSH-MCP](https://github.com/Harsh-2002/SSH-MCP) | Letting an agent run commands on servers over SSH | The agent picks the server and moves files itself |
| [LDenninger/claude-remote-ssh](https://github.com/LDenninger/claude-remote-ssh) | Working on a remote machine from a Claude Code session | You choose the machine; made for remote work rather than sharing load |
| [ToxicPine/offloads](https://github.com/ToxicPine/offloads) | Handing a whole task to an agent elsewhere | Moves the agent, not one command |

With general SSH tools, the agent has to read each machine's load, compare, copy files and choose, and pays tokens for
every step, every time. `smart-run` does that in code with one call, and gives the same answer for the same readings.
They are the better choice for managing servers.

**Security note:** `mcp-ssh-manager` before 3.6.7 let crafted arguments to its database tools run any command on the
server ([CVE-2026-77383](https://osv.dev/vulnerability/CVE-2026-77383)). More advisories have followed, so use its
latest version.
