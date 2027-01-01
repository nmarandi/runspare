#!/bin/bash
# End to end over real SSH to this same Linux machine. Used by CI; changes ~/.ssh and ~/.runspare.
set -euo pipefail
mkdir -p ~/.ssh ~/.runspare && chmod 700 ~/.ssh
[ -f ~/.ssh/id_ed25519 ] || ssh-keygen -q -t ed25519 -N '' -f ~/.ssh/id_ed25519
cat ~/.ssh/id_ed25519.pub >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys
ssh-keyscan -H localhost >> ~/.ssh/known_hosts
cat > ~/.runspare/hosts.json <<JSON
{"version": 1, "hosts": [
  {"alias": "local", "local": true, "os": "linux", "shells": {"bash": "/bin/bash"}},
  {"alias": "self", "ssh": "$USER@localhost", "os": "linux", "python": "${OLD_PYTHON:-python3}", "shells": {"bash": "/bin/bash"}}]}
JSON
runspare doctor
work=$(mktemp -d) && cd "$work" && echo hello > "in file.txt"
echo '{}' > .runspare.json
for mode in builtin rsync; do
    runspare --host self --sync $mode --pull out -c 'mkdir -p out && cat "in file.txt" > out/result && echo more >> out/result'
    [ "$(cat out/result)" = $'hello\nmore' ] && rm -r out
    echo hello > "in file.txt"
done
code=0; runspare --host self -c 'exit 7' || code=$?
[ $code = 7 ]
code=0; runspare --host self --timeout 2 sleep 30 || code=$?
[ $code = 124 ]
echo "SSH smoke test passed"
