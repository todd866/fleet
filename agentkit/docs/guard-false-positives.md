# Guard decisions from 12 December 2026

Of 168 records, **164 were denials and four were already allowed**. The export
also matched two pairs of audit commands containing decision names. The table
keeps those four as controls. Of the denials, 7 matched their rules and 157
appear to be false positives, including 37 inferred Grep cases.

| Rule | TRUE | FALSE | Already allowed |
|---|---:|---:|---:|
| guard-config | 0 | 101 | 0 |
| secrets | 2 | 39 | 0 |
| hard-delete | 4 | 11 | 0 |
| test-audio | 0 | 4 | 0 |
| idrive-cleanup | 0 | 2 | 0 |
| cd-outside | 1 | 0 | 0 |
| Audit controls | 0 | 0 | 4 |
| **Total** | **7** | **157** | **4** |

**TRUE** means the command actually triggers the named policy. Removing a symlink
outside temp still unlinks a directory entry. A password dump still sends every
value to the next process even when that process prints only statistics.
The memory index is editable, but the explicit change of directory on line 54
leaves the configured roots. **FALSE** means the call should be allowed.

## Replay

The [fixture](../tests/fixtures/guard-decisions.jsonl) preserves source order,
tool and multiplicity. Each input is reduced to at most 120 characters with
generic paths, hosts and example text. The replay calls all guards on each
record without executing the commands. It uses a synthetic project or Cursor
worktree, default guard paths, no offload worker and no SSH lookup.

The original guard blocked **161 of 168** reduced inputs. The updated guard
blocks **7 of 168**, all TRUE. Shortening removed the trigger on lines 87–88
and 122. A separate check of all 131 longer shell records went from 127 blocks
to 7. That check substituted generic paths and redaction markers and closed
quotes or heredocs where the log cut off the command. Twelve shell records were
already truncated in the source.

Grep records contain no command or glob. The 25 recorded paths are project
directories. For the other 12, the replay assumes the current project.
The table shows the path followed by a representative relative source glob.
These are plausible reproductions of the old dot-prefix check. The log
cannot establish the original search targets with certainty.

Run `cargo test -q --test guard_replay -- --nocapture` from `agentkit/`.
The additional cases check executable substitutions, redirects, pipelines,
SSH, worker briefs and prompts alongside real denials. Explicit remote hook
writes, key reads and destructive commands retain their existing protections.

## Decisions

Line numbers start at one. Each range covers consecutive equivalent records.
The input column uses `\n` for a line break. FALSE on an audit control records
the expected allow decision.

| Source lines | Rule | Count | True block | Tool | Sanitized input | Reason |
|---|---|---:|---|---|---|---|
| 1–2 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app; for p in a b; do echo "== $1 -> $W: $(git status) dirty"; done` | The arrow is printed status text. |
| 3–4 | guard-config | 2 | FALSE | Bash | `S=/private/tmp/job/scratchpad; cd $S && codex-opinion -- "price set {p : p.a <= U(a)}" > $S/review` | The mathematical expression is a review prompt. |
| 5–6 | guard-config | 2 | FALSE | Bash | `S=/tmp/review; cd $S && codex-opinion -- "set {p : p in A}" > $S/out` | The prompt goes to the reviewer and output goes to scratch. |
| 7–8 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && uv run python - <<'EOF'\ndef b(a,c): return a*c\nEOF` | Python arithmetic has no file target. |
| 9–10 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 - <<'EOF'\ns=b.split('>>>>>>> branch',1)\nEOF` | A conflict marker is a Python string. |
| 11–12 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && npm run test -- $(git rev-parse HEAD); echo plan-check=$?` | The status code is printed. |
| 13–14 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && L=/tmp/changes.txt; git diff --name-only > $L; wc -l < $L` | The diff goes to a temporary file. |
| 15–16 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && claude -p "Check (dry run) and print exit=\$?"; wc -l < /tmp/log` | The status expression belongs to a prompt. |
| 17 | secrets | 1 | FALSE | Grep | `~/.cursor/worktrees/app/topic ./**/*.lean` | Project search, glob inferred. |
| 18 | hard-delete | 1 | FALSE | Shell | `for py in python3.12 python3.14 /usr/bin/python3; do if command -v "$py"; then "$py" -c 'import numpy'; fi; done` | The loop probes a fixed list of Python interpreters. |
| 19 | guard-config | 1 | FALSE | Shell | `git add tools && git commit --trailer "Author: Example" -m "$(cat <<'EOF'\nThe run's counts\nEOF\n)" && git status` | The heredoc is a commit message in a worktree. |
| 20 | guard-config | 1 | FALSE | Shell | `git commit --trailer "Author: Example <example.invalid>" -m "$(cat <<'EOF'\nThe run's ratios\nEOF\n)"` | The trailer and message are commit metadata. |
| 21–22 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 - <<'EOF'\nt="""states: with exponent > 1"""\nEOF` | The comparison is quoted documentation in Python. |
| 23–24 | guard-config | 2 | FALSE | Bash | `until ! kill -0 42; do sleep 3; done; cd ~/Projects/app && tool status 2>&1 \| sed -n 1,6p` | The sed argument selects output lines. |
| 25–26 | guard-config | 2 | FALSE | Bash | `S=/tmp/job/scratchpad; for n in a b; do echo "$n"; done; cd ~/Projects/app; : > $S/serial.txt` | The shell truncates a scratch file. |
| 27–28 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app; F=$(grep resolve package.json); sed -n 1,40p "$F"` | The sed range selects lines to print. |
| 29–30 | test-audio | 2 | FALSE | Bash | `printf '%s' "The theorem is vacuous; say so" > /tmp/prompt; cursor-opinion < /tmp/prompt` | The word say is part of a written question. |
| 31–33 | secrets | 3 | FALSE | Grep | `~/.cursor/worktrees/app/topic/src ./**/*.lean` | Project search, glob inferred. |
| 34 | secrets | 1 | FALSE | Grep | `~/.cursor/worktrees/app/topic ./**/*.lean` | Project search, glob inferred. |
| 35 | secrets | 1 | FALSE | Grep | `~/.cursor/worktrees/app/topic/lean ./**/*.lean` | Project search, glob inferred. |
| 36 | secrets | 1 | FALSE | Grep | `~/.cursor/worktrees/app/topic ./**/*.lean` | Project search, glob inferred. |
| 37 | secrets | 1 | FALSE | Grep | `~/.cursor/worktrees/app/topic/lean ./**/*.lean` | Project search, glob inferred. |
| 38–39 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && for m in A B; do awk "/^model $m/" prisma/schema/*.prisma; done` | The glob selects schemas for awk. |
| 40–41 | guard-config | 2 | FALSE | Bash | `S=/tmp/review; cd $S\nawk '/A/,/B/' prompt.txt \| grep -v B > pA.txt; (cat pA.txt)` | The split prompt is saved in the review folder. |
| 42–43 | guard-config | 2 | FALSE | Bash | `cd ~/.local/state/project && (uv venv && uv pip install numpy scipy)` | Package names are arguments to the installer. |
| 44–45 | guard-config | 2 | FALSE | Bash | `{ cat <<'EOF'\nfor correctVariants[0]; check\nEOF\n} > /tmp/brief; cd ~/Projects/app && (codex-worker < /tmp/brief)` | The group writes a worker brief. |
| 46–47 | hard-delete | 2 | FALSE | Bash | `for t in cursor-remote codex-worker; do p=$(command -v $t); echo "$p"; done` | The shell looks up program locations. |
| 48–49 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && T=$(mktemp -t check); printf 'Review %s' "$PWD" > $T` | The destination comes from mktemp. |
| 50–51 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 - <<'EOF'\nprint('ok')\nEOF\nsed -i '' 's\|^# name\|# task\|' bin/codex-worker` | The replacement edits a project script. |
| 52–53 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 - <<'EOF'\nprint(f"snapshot failed (job keeps running): {exc}")\nEOF` | The exception is formatted by Python. |
| 54 | cd-outside | 1 | TRUE | Bash | `cd ~/.config/agentkit/memory && python3 - <<'EOF'\nopen('INDEX.md','w').write('note')\nEOF` | The command changes to a directory outside the allowed roots. |
| 55–56 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && for w in a b; do git status; done; du -sh .worktrees/topic-*/src/.lake` | Disk usage only reads worktree sizes. |
| 57–58 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app; for f in a b; do echo "$(basename $f): [$(echo $local_only)]"; done` | Brackets format the status line. |
| 59–60 | hard-delete | 2 | FALSE | Bash | `cd ~/Projects/app && for f in A B; do n=$(grep -rl "^import Whole.$f" --include=*.lean . \| wc -l); done` | The assignment captures a grep result. |
| 61–62 | guard-config | 2 | FALSE | Bash | `cd /private/tmp/job/scratchpad && python3 - <<'EOF'\nprint([m for m in mods if indeg[m] > 1])\nEOF` | Python compares integers. |
| 63–64 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && timeout 1900 codex-opinion -- "Pairs whose only link is a shared word" < /tmp/brief` | The review mentions a link. |
| 65–66 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && S=/tmp/job/scratchpad; for t in a b; do tool > $S/embed-${t%%:*}.txt; done` | Each scratch log has a computed suffix. |
| 67–68 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && codex-opinion < /tmp/brief; python3 -c "import json; print(d[\"fixes\"])"` | The Python indexing expression reads review results. |
| 69–70 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 - <<'EOF'\nt='> **Q:** question'\nEOF` | A Markdown quotation is a Python string. |
| 71–72 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app; for w in .worktrees/*-cx; do git -C "$w" status; git worktree remove --force "$w"; done` | Git removes a worktree without touching the ledger or pushing. |
| 73–74 | guard-config | 2 | FALSE | Bash | `{ cat <<'EOF'\n- **What to prove**\nEOF\n} > /tmp/brief; cd ~/Projects/app && (codex-worker < /tmp/brief)` | The Markdown list is part of a worker brief. |
| 75–76 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && for n in A B; do echo "$n" >> /tmp/check.lean; done; sed 's/^theorem//g' file.lean` | Only the temporary proof file receives output. |
| 77–78 | hard-delete | 2 | FALSE | Bash | `for b in a b; do n=$(echo $b \| sed 's/a/A/'); bash build.sh "$n"; done` | The assignment transforms a module name. |
| 79–80 | idrive-cleanup | 2 | FALSE | Bash | `cd ~/Projects/app && timeout 1900 codex-opinion -- "Review (3) emptyTrash/archiveCleanup/protected refusals"` | The reviewer checks a backup policy. |
| 81–83 | secrets | 3 | FALSE | Grep | `~/.cursor/worktrees/app/topic ./**/*.py` | Project search, glob inferred. |
| 84–86 | secrets | 3 | FALSE | Grep | `~/.cursor/worktrees/app/topic ./**/*.py` | Project search, glob inferred. |
| 87–88 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 -I - <<'EOF'\nt="""\n- **Why not a true import:** project (rev A) pins packages\n"""\nEOF` | The bullet is project documentation. |
| 89–92 | secrets | 4 | FALSE | Grep | `. ./**/*.py` | Assumed project search, path and glob absent. |
| 93–96 | secrets | 4 | FALSE | Grep | `~/.cursor/worktrees/app/topic ./**/*.py` | Project search, glob inferred. |
| 97–98 | secrets | 2 | FALSE | Bash | `cd ~/Projects/app && codex-opinion -- "Review ~/.ssh and the deploy key" > /tmp/report` | No private key is opened by the prompt. |
| 99–101 | secrets | 3 | FALSE | Grep | `~/.cursor/worktrees/app/topic ./**/*.py` | Project search, glob inferred. |
| 102 | secrets | 1 | FALSE | Grep | `. ./**/*.py` | Assumed project search, path and glob absent. |
| 103 | secrets | 1 | FALSE | Grep | `~/.cursor/worktrees/app/topic ./**/*.py` | Project search, glob inferred. |
| 104–105 | guard-config | 2 | FALSE | Bash | `cd ~/.local/state && printf '%s' "report" >> lanes.md && tail -1 lanes.md` | The log is a sibling of the protected state directory. |
| 106 | secrets | 1 | FALSE | Grep | `. ./**/*.py` | Assumed project search, path and glob absent. |
| 107–109 | secrets | 3 | FALSE | Grep | `~/.cursor/worktrees/app/topic ./**/*.py` | Project search, glob inferred. |
| 110–113 | secrets | 4 | FALSE | Grep | `. ./**/*.py` | Assumed project search, path and glob absent. |
| 114–115 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 - <<'EOF'\nt="rows.some(row => row.state === 'RED')"\nEOF` | An arrow function is source text. |
| 116–117 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 - <<'EOF'\nt="map(n => {n})"\nEOF` | A function body is test source text. |
| 118–119 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && codex-worker < ~/.local/state/task/brief.md > /tmp/log; echo exit=$?` | The worker prints its exit code. |
| 120 | hard-delete | 1 | TRUE | Shell | `ln -s ~/Projects/app/node_modules node_modules && python3 gate.py; echo EXIT:$?; unlink node_modules` | Unlink removes a directory entry outside temp. |
| 121 | hard-delete | 1 | TRUE | Shell | `if [ -L node_modules ]; then rm node_modules; echo UNLINKED; fi` | Removing even a symlink outside temp is a hard delete. |
| 122 | guard-config | 1 | FALSE | Shell | `python3 << 'PY'\np='data.json'\n# don't execute main\nPY\npython3 - << 'PY'\nprint('ok')\nPY` | The script inspects project data in a worktree. |
| 123 | hard-delete | 1 | TRUE | Shell | `ln -s ~/Projects/app/node_modules node_modules && python3 gate.py; status=$?; unlink node_modules; echo $status` | The cleanup unlinks a non-temp path. |
| 124–125 | test-audio | 2 | FALSE | Bash | `cd ~/Projects/app && codex-opinion -- "Answer briefly; say 'no blockers' explicitly"` | The prompt requests a written answer. |
| 126 | hard-delete | 1 | TRUE | Shell | `ln -s ~/Projects/app/node_modules node_modules && python3 gate.py; status=$?; rm node_modules; exit $status` | The cleanup removes a non-temp path. |
| 127–128 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 - <<'EOF'\nprint('ok')\nEOF\nsed -n 85,100p bin/worktree-keeper` | The sed range selects script lines. |
| 129–130 | hard-delete | 2 | FALSE | Bash | `cd /tmp && zsh -c '[[ $common != $gitdir && ${common:A} == ${1:A}/.git ]]'` | The second operand of a shell test is a comparison. |
| 131 | secrets | 1 | FALSE | Grep | `. ./**/*.py` | Assumed project search, path and glob absent. |
| 132–133 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && npm run generate > /dev/null; for f in content/variants/*.json; do check "$f"; done` | The loop selects generated content. |
| 134–135 | guard-config | 2 | FALSE | Bash | ``cd ~/Projects/app && codex-opinion -- "Review \`git diff main...topic\`: two new obligations"`` | The diff reference is quoted review text. |
| 136 | secrets | 1 | FALSE | Grep | `. ./**/*.py` | Assumed project search, path and glob absent. |
| 137–138 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 - <<'EOF'\nprint('ok')\nEOF\nchmod +x bin/model-watch` | The mode change affects a project script. |
| 139–140 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 - <<'EOF'\nprint('ok')\nEOF\necho rc=$?` | The shell reports a return code. |
| 141–142 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 - <<'EOF'\nprint('ok')\nEOF\nsed -n 120,130p bin/codex-worker` | The worker script is read for inspection. |
| 143–144 | guard-config | 2 | FALSE | Bash | `ssh worker "sudo sh -c 'cd /tmp/job && cp /tmp/x/release.tar release.tar'" > /tmp/log` | The relative archive copy runs remotely. |
| 145–146 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && gh pr list -q '.[] \| select(.mergedAt > "2026-12-11T10:00:00Z")'; wc -l < /tmp/jobs` | The date is a comparison operand in a query. |
| 147–148 | hard-delete | 2 | FALSE | Bash | `cd ~/Projects/app && for py in python3 /opt/bin/python3.12 ~/.venvs/*/bin/python; do $py -c "import pandas"; done` | Each loop candidate is a Python interpreter. |
| 149–150 | guard-config | 2 | FALSE | Bash | `cd ~/.local/state/project; (uv venv .venv && uv pip install numpy pandas)` | The installer receives package names. |
| 151–152 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 -I - <<'EOF'\nR=[('facts: every feasible value', 'facts > every')]\nEOF` | The replacement string is prose. |
| 153–154 | guard-config | 2 | FALSE | Bash | `cd ~/.claude/projects/example/memory && printf '%s' 'note' >> feedback.md && (codex-worker < /tmp/brief)` | The note goes to project memory. |
| 155–156 | secrets | 2 | TRUE | Bash | `cred _values 2>/dev/null \| python3 -c 'import json,sys; d=json.load(sys.stdin); print(len(d))'` | The first process emits all stored passwords into a pipe. |
| 157–158 | guard-config | 2 | FALSE | Bash | `ssh worker "sudo sh -c 'cd /srv && python3 -c \"print([1])\"'" 2>&1 \| tail -10` | The audit reads remote results. |
| 159–160 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app && python3 - <<'EOF'\nprint('ok')\nEOF\npython3.14 -m pytest -q tests/test_security_evidence_*.py` | The file glob selects tests. |
| 161–162 | guard-config | 2 | FALSE | Bash | `python3 - <<'EOF'\ns=''' : > "$log" '''\nEOF\ncd ~/Projects/app && (tool status)` | A redirect appears in replacement source. |
| 163–164 | allow | 2 | FALSE | Bash | `tail -n 20000 ~/.local/state/agentkit/decisions.jsonl \| python3 -c 'print("deny")'` | Already allowed audit query. |
| 165–166 | guard-config | 2 | FALSE | Bash | `cd ~/Projects/app; for n in A B; do grep "$n" src \| sed "s\|^\|$n used in \|"; done` | The substitution labels search results. |
| 167–168 | allow | 2 | FALSE | Bash | `S=/tmp/job/scratchpad; tail -n 60 ~/.local/state/agentkit/decisions.jsonl \| python3 -c 'print("ask")' $S/blocks.jsonl` | Already allowed export query. |
