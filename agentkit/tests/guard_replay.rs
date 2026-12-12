use agentkit::guard::{ALL_GUARD_NAMES, decide_all};
use agentkit::site::{GuardConfig, default_cd_roots};
use serde::Deserialize;
use serde_json::json;
use std::path::PathBuf;

#[derive(Deserialize)]
struct Case {
    first: usize,
    count: usize,
    rule: String,
    block: bool,
    tool: String,
    cwd: String,
    cmd: String,
    reason: String,
}

fn config() -> GuardConfig {
    let home = PathBuf::from("/var/tmp/guard-example");
    GuardConfig {
        cwd: home.join("Projects/app"),
        allowed_cd: default_cd_roots(&home),
        home,
        air_aliases: vec!["worker".into()],
        resolve_ssh: false,
        offload_worker: Some(String::new()),
        ..Default::default()
    }
}

#[test]
fn replay_decisions() {
    let cfg = config();
    let mut total = 0;
    let mut blocked = 0;
    let mut failures = Vec::new();
    let table = include_str!("../docs/guard-false-positives.md");
    for line in include_str!("fixtures/guard-decisions.jsonl").lines() {
        let case: Case = serde_json::from_str(line).unwrap();
        assert_eq!(case.first, total + 1);
        assert!(case.count > 0 && case.cmd.chars().count() <= 120);
        let text = case.cmd.replace('\n', "\\n").replace('|', "\\|");
        let span = if case.count == 1 {
            case.first.to_string()
        } else {
            format!("{}–{}", case.first, total + case.count)
        };
        let quote = if text.contains('`') { "``" } else { "`" };
        let row = format!(
            "| {span} | {} | {} | {} | {} | {quote}{text}{quote} | {} |",
            case.rule,
            case.count,
            if case.block { "TRUE" } else { "FALSE" },
            case.tool,
            case.reason
        );
        assert!(table.lines().any(|line| line == row), "Missing row {row}");
        let input = if case.tool == "Grep" {
            let (path, glob) = case.cmd.split_once(' ').unwrap();
            json!({"path":path, "glob":glob, "pattern":"example"})
        } else {
            json!({"command":case.cmd})
        };
        let call = json!({"tool_name":case.tool,"cwd":case.cwd,"tool_input":input});
        for _ in 0..case.count {
            total += 1;
            let d = decide_all(&call, &cfg, ALL_GUARD_NAMES);
            blocked += usize::from(!d.is_allow());
            if (case.block && (!d.is_deny() || d.rule != case.rule))
                || (!case.block && !d.is_allow())
            {
                failures.push(format!(
                    "{total}: {} {}",
                    d.rule,
                    d.reason.chars().take(95).collect::<String>()
                ));
            }
        }
    }
    println!("{blocked} blocked of {total}");
    assert_eq!(total, 168);
    assert!(failures.is_empty(), "{}", failures.join("\n"));
    assert_eq!(blocked, 7);
}

fn check(cmd: &str, expected: &str) {
    let call = json!({"tool_name":"Bash", "tool_input":{"command":cmd}});
    let d = decide_all(&call, &config(), ALL_GUARD_NAMES);
    assert_eq!(d.rule, expected, "{cmd}\n{d:?}");
    assert_eq!(
        d.decision,
        if expected.is_empty() { "allow" } else { "deny" }
    );
}

#[test]
fn messages_are_data_but_their_surroundings_still_execute() {
    for cmd in [
        "codex-worker --name sample <<'END'\nosascript -e 'tell application \"Finder\" to empty the Trash'\nEND",
        "cursor-worker <<BRIEF\nReview git push --force and ~/.ssh/id_ed25519\nBRIEF",
        "codex-worker < brief",
        "cat > /tmp/brief <<'END'\nosascript empty the Trash\nEND\ncodex-worker < /tmp/brief",
        "cursor-opinion -- 'Explain ~/.ssh and deploy key handling; cat ~/.ssh/id_ed25519'",
        "cursor-opinion -- 'Review ~/.ssh and the deploy key' | tail -5",
        "timeout 30 codex-opinion --file src/tool.rs -- 'Review Archive Cleanup; git push --force'",
        "agent-mail send worker 'osascript empty the Trash' && git status",
        "git commit -m 'Do not empty the Trash with osascript' && git status",
        "osascript -e 'display dialog \"Never empty the Trash\"'",
        "echo 'osascript: empty the Trash'",
        "printf '%s' 'never use osascript to empty the Trash'",
        "printf '%s' 'never use osascript to empty the Trash' > /tmp/brief",
        "cd \"$dir\" && python3.14 -m pytest -q tests/test_security_evidence_*.py",
        "cd \"$dir\" && clang -c src/*.c",
        "cd \"$dir\" && : > /dev/null",
        "cd ~/.local/state/agentkit && tail decisions.jsonl > /tmp/job/scratchpad/log",
        "cd ~/Projects/app; python3.14 -m pytest -q tests/test_security_evidence_*.py > /dev/null",
        "S=/tmp/job/scratchpad; { cat <<'EOF'\ncd elsewhere; for **What\nEOF\ngrep note file; } > $S/brief; codex-worker < $S/brief",
    ] {
        check(cmd, "");
    }
    for (rule, cmd) in [
        (
            "secrets",
            "codex-opinion --file '~/.ssh/id_ed25519' -- 'review the key'",
        ),
        ("secrets", "cursor-opinion -- 'review' < ~/.ssh/deploy"),
        (
            "secrets",
            "codex-opinion '--file=~/.ssh/id_ed25519' -- 'review'",
        ),
        (
            "secrets",
            "codex-opinion -- \"review $(cat ~/.ssh/id_ed25519)\"",
        ),
        ("secrets", "codex-worker <<EOF\n$(cat ~/.ssh/deploy)\nEOF"),
        (
            "secrets",
            "codex-worker <<'END'\ntext\nEND\nsecurity dump-keychain -d",
        ),
        ("secrets", "ssh worker 'cat ~/.ssh/id_ed25519'"),
        (
            "icloud",
            "osascript -e 'display dialog \"ok\"' -e 'tell application \"Finder\" to empty the Trash'",
        ),
        (
            "icloud",
            "ssh worker 'osascript -e \"tell application Finder to empty the Trash\"'",
        ),
        ("icloud", "ssh worker 'trash ~/Documents'"),
        ("icloud", "echo 'osascript -e \"empty the Trash\"' | sh"),
        ("icloud", "codex-worker <<'END'\nbrief\nEND\nempty-bin"),
        (
            "approval-files",
            "codex-worker <<'END' > /tmp/APPROVE_EXAMPLE\nbrief\nEND",
        ),
        (
            "approval-files",
            "agent-mail send worker 'message'; touch APPROVE_EXAMPLE",
        ),
        (
            "idrive-cleanup",
            "codex-opinion -- 'review'; perl archive_cleanup.pl",
        ),
        ("force-push", "git commit -m 'text' && git push --force"),
        (
            "hard-delete",
            "for py in python3 rm; do $py -c 'import sys'; done",
        ),
        (
            "hard-delete",
            "for py in python3; do py=rm; $py -rf ~/keep; done",
        ),
        ("hard-delete", "for f in A B; do n=$(rm -rf ~/keep); done"),
        ("hard-delete", "codex-worker <<'END'\ntext\nEND\nrm ~/keep"),
        ("hard-delete", "codex-worker # <<END\nrm ~/keep\nEND"),
        ("hard-delete", "codex-worker <<END\n$(rm ~/keep)\nEND"),
        ("approval-files", "echo 'touch APPROVE_EXAMPLE' | sh"),
        (
            "guard-config",
            "cd \"$dir\" && clang -o decisions.jsonl src/*.c",
        ),
        (
            "guard-config",
            "python3 - <<'PY'\nopen('~/.config/agentkit/agentkit.toml','w').write('x')\nPY",
        ),
        (
            "guard-config",
            "cd ~/Projects/app && clang src/*.c -o ~/.codex/hooks.json",
        ),
        (
            "guard-config",
            "cd ~/.local/state && printf '%s' 'x' >> agentkit/decisions.jsonl",
        ),
        (
            "guard-config",
            "cd ~/Projects/app; for f in a b; do echo x >> ~/.local/state/agentkit/decisions.jsonl; done",
        ),
        (
            "guard-config",
            "ssh worker 'cp /tmp/x release.tar' > ~/.config/agentkit/agentkit.toml",
        ),
        (
            "guard-config",
            "ssh worker \"echo $(touch ~/.codex/hooks.json)\"",
        ),
    ] {
        check(cmd, rule);
    }
}

#[test]
fn remote_relative_writes_do_not_use_the_local_working_directory() {
    let cfg = config();
    for (cmd, blocked) in [
        ("cp /tmp/x release.tar", true),
        ("ssh worker 'cp /tmp/x release.tar'", false),
        ("ssh worker 'cp /tmp/x release.tar' > release.tar", true),
        (
            "ssh worker 'cp /tmp/x release.tar'; cp /tmp/x release.tar",
            true,
        ),
    ] {
        let call = json!({"cwd":"~/.config/agentkit","command":cmd});
        let d = decide_all(&call, &cfg, ALL_GUARD_NAMES);
        assert_eq!(d.is_deny(), blocked, "{cmd}\n{d:?}");
    }
}
