use agentkit::guard::Decision;
use agentkit::ledger;
use serde_json::{json, Value};
use std::fs;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::io::Write;

fn tmpdir(tag: &str) -> PathBuf {
    let d = std::env::temp_dir().join(format!("agentkit-ledger-{tag}-{}", std::process::id()));
    let _ = fs::remove_dir_all(&d);
    fs::create_dir_all(&d).unwrap();
    d
}

#[test]
fn a_deny_line_carries_rule_pid_and_a_redacted_command() {
    let key: &[u8] = &[7u8; 32];
    let call = json!({
        "tool_name": "Bash", "session_id": "s-1", "cwd": "/w",
        "tool_input": {"command": concat!("curl -H 'Author", "ization: Bearer abcdefghijklmnop1234' https://x.test?token=hunter2 && rm -rf ~/x")}
    });
    let d = Decision::deny("hard-delete", "no");
    let line = ledger::build_line("claude", "all", &call, &d, Some(key), "2026-11-22T00:00:00.000Z".into(), 10, 9);
    let v: Value = serde_json::from_str(&line).unwrap();
    assert_eq!(v["decision"], "deny");
    assert_eq!(v["rule"], "hard-delete");
    assert_eq!(v["provider"], "claude");
    assert_eq!(v["session"], "s-1");
    assert_eq!(v["ppid"], 9);
    let cmd = v["cmd"].as_str().unwrap();
    assert!(!cmd.contains("abcdefghijklmnop1234"), "{cmd}");
    assert!(!cmd.contains("hunter2"), "{cmd}");
    assert!(cmd.contains("token=<redacted:"), "{cmd}");
    assert!(cmd.contains("rm -rf ~/x"));
    assert_eq!(v["cmd_h"].as_str().unwrap().len(), 16);
    assert!(v["redacted"].as_u64().unwrap() >= 2);
}

#[test]
fn redaction_is_keyed_and_repeatable() {
    let (a, n) = ledger::redact("export X=sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAA", Some(b"kkkkkkkkkkkkkkkk"));
    let (b, _) = ledger::redact("again sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAA", Some(b"kkkkkkkkkkkkkkkk"));
    let (c, _) = ledger::redact("again sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAA", Some(b"zzzzzzzzzzzzzzzz"));
    assert_eq!(n, 1);
    let tag = |s: &str| s[s.find("<redacted:").unwrap()..].to_string();
    assert_eq!(tag(&a), tag(&b));
    assert_ne!(tag(&a), tag(&c));
    // Paths, names and ordinary flags survive.
    let (p, n) = ledger::redact("cd ~/Projects/fleet/.claude/worktrees/agent-a13fd94a9ede4dd99 && mkdir -p /var/tmp/x/Projects/fleet/bin && cargo test --offline -p agentkit --test ledger && ls ./target/debug/build/agentkit-0123abcd45", None);
    assert_eq!(n, 0, "{p}");
    let (h, n) = ledger::redact("echo 3f7a0c9e1b2d4f6a8c0e2b4d6f8a0c2e4b6d8f0a2c4e6b8d0f2a4c6e8b0d2f4a", None);
    assert_eq!(n, 1, "{h}");
    let (k, _) = ledger::redact("cat <<EOF\n-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----\nEOF", None);
    assert!(!k.contains("AAAA"), "{k}");
    let (u, _) = ledger::redact("psql postgres://user:pa55word@db.test/x", None);
    assert!(!u.contains("pa55word"), "{u}");
}

#[test]
fn iso_dates() {
    assert_eq!(ledger::iso_from(0, 0), "1970-01-01T00:00:00.000Z");
    assert_eq!(ledger::iso_from(1_795_261_397, 170), "2026-11-21T11:43:17.170Z");
    assert_eq!(ledger::iso_from(951_782_400, 0), "2000-02-29T00:00:00.000Z");
}

/// The hook, placed in a temporary tree by flags: it takes no path from the environment.
fn hook_at(home: &std::path::Path, state: &std::path::Path, ledger: Option<&str>) -> Command {
    provider_hook_at("claude", home, state, ledger)
}

fn provider_hook_at(provider: &str, home: &std::path::Path, state: &std::path::Path, ledger: Option<&str>) -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_agentkit"));
    cmd.args(["hook", provider, "all", "--home"])
        .arg(home)
        .arg("--state")
        .arg(state)
        .arg("--config")
        .arg(state.join("no-config"))
        .env("AGENTKIT_SKIP_SSH_RESOLVE", "1")
        .env("HOME", home)
        .env_remove("AGENTKIT_DECISIONS")
        .env_remove("AGENTKIT_STATE")
        .env_remove("AGENTKIT_CONFIG")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped());
    if let Some(v) = ledger {
        cmd.args(["--ledger", v]);
    }
    cmd
}

fn run_hook(state: &PathBuf, ledger_env: Option<&str>, payload: &str) -> (String, i32) {
    let mut cmd = hook_at(state, state, ledger_env);
    let mut child = cmd.spawn().unwrap();
    child.stdin.take().unwrap().write_all(payload.as_bytes()).unwrap();
    let out = child.wait_with_output().unwrap();
    (String::from_utf8_lossy(&out.stdout).into_owned(), out.status.code().unwrap_or(-1))
}

fn coverage_row(provider: &str, call: Value, backend: Option<&str>) -> Value {
    let state = tmpdir(std::thread::current().name().unwrap());
    let mut cmd = provider_hook_at(provider, &state, &state, None);
    cmd.env_remove("AGENTKIT_BACKEND").env_remove("AGENTKIT_BRIEF").env_remove("AGENTKIT_JOB_LABEL");
    if let Some(model) = backend {
        cmd.env("AGENTKIT_BACKEND", model);
    }
    let mut child = cmd.spawn().unwrap();
    child.stdin.take().unwrap().write_all(call.to_string().as_bytes()).unwrap();
    assert!(child.wait_with_output().unwrap().status.success());
    let row = parse_line(&fs::read_to_string(ledger::ledger_path(&state)).unwrap());
    fs::remove_dir_all(state).unwrap();
    assert_eq!(row["decision"], "allow", "{row}");
    row
}

#[test]
fn coverage_codex_command_forms_reach_the_ledger() {
    for (call, command) in [
        (json!({"tool_name":"exec_command","tool_input":{"cmd":"git push origin main"}}), "git push origin main"),
        (json!({"tool_name":"exec_command","tool_input":{"cmd":["git","push","origin","main"]}}), "git push origin main"),
        (json!({"tool_input":{"argv":["git","push","origin","main"]}}), "git push origin main"),
        (json!({"command":["git","push","origin","main"]}), "git push origin main"),
        (json!({"cmd":"git push origin main"}), "git push origin main"),
        (json!({"argv":["git","push","origin","main"]}), "git push origin main"),
        (json!({"tool_input":{"command":["bash","-lc","git push origin main"]}}), "bash -lc 'git push origin main'"),
    ] {
        let row = coverage_row("codex", call, None);
        assert_eq!(row["cmd"], command, "{row}");
        assert_eq!(row["sensitive"], true, "{row}");
        assert_eq!(row["task"], "unknown");
    }
}

#[test]
fn coverage_native_file_writers_tag_sensitive_paths() {
    for name in ["write_to_file", "write_file", "replace_file_content", "multi_replace_file_content", "edit_file"] {
        let row = coverage_row("agy", json!({"toolCall":{"name":name,"args":{"TargetFile":"/tmp/job.plist"}}}), None);
        assert_eq!(row["path"], "/tmp/job.plist");
        assert_eq!(row["sensitive"], true, "{name}: {row}");
        assert_eq!(row["task"], "unknown");
    }
    for (name, key) in [("Write","file_path"), ("Edit","file_path"), ("MultiEdit","file_path"), ("NotebookEdit","notebook_path")] {
        let row = coverage_row("claude", json!({"tool_name":name,"tool_input":{key:"/tmp/job.plist"}}), None);
        assert_eq!(row["sensitive"], true, "{name}: {row}");
    }
    let read = coverage_row("agy", json!({"toolCall":{"name":"view_file","args":{"AbsolutePath":"/tmp/job.plist"}}}), None);
    assert_eq!(read["path"], "/tmp/job.plist");
    assert!(read.get("sensitive").is_none());
}

#[test]
fn coverage_git_global_options_preserve_push_sensitivity() {
    for cmd in ["git -C '/tmp/my repo' push", "git -c a.b=c push", "git --repo origin push",
                "git --repo=origin push", "git -C /tmp -c a.b=c push --repo=origin",
                "git -c user.name='Build Agent' push", r"git -C /tmp/my\ repo push"] {
        let row = coverage_row("cursor", json!({"command":cmd}), None);
        assert_eq!(row["cmd"], cmd);
        assert_eq!(row["sensitive"], true, "{row}");
        assert_eq!(row["task"], "unknown");
    }
    let read = coverage_row("cursor", json!({"command":"git -C /tmp log --grep push"}), None);
    assert!(read.get("sensitive").is_none());
}

#[test]
fn coverage_backend_is_separate_from_the_harness() {
    let call = json!({"tool_name":"Bash","tool_input":{"command":"ls"}});
    let row = coverage_row("claude", call.clone(), Some("glm-5.4"));
    assert_eq!(row["provider"], "claude");
    assert_eq!(row["backend"], "glm-5.4");
    assert!(coverage_row("claude", call, None).get("backend").is_none());
}

#[test]
fn the_hook_writes_exactly_one_line_per_decision() {
    let state = tmpdir("hook");
    let call = json!({"tool_name": "Bash", "session_id": "abc", "tool_input": {"command": "rm -rf ~/Documents"}}).to_string();
    let (out, rc) = run_hook(&state, None, &call);
    assert_eq!(rc, 0);
    assert!(out.contains("deny"), "{out}");
    let text = fs::read_to_string(state.join("decisions.jsonl")).unwrap();
    assert_eq!(text.lines().count(), 1, "{text}");
    let v: Value = serde_json::from_str(text.lines().next().unwrap()).unwrap();
    assert_eq!(v["decision"], "deny");
    assert_eq!(v["session"], "abc");
    let allow = json!({"tool_name": "Bash", "tool_input": {"command": "ls"}}).to_string();
    run_hook(&state, None, &allow);
    let text = fs::read_to_string(state.join("decisions.jsonl")).unwrap();
    assert_eq!(text.lines().count(), 2);
    assert!(state.join("ledger.key").is_file());
    let _ = fs::remove_dir_all(&state);
}

#[test]
fn an_unwritable_ledger_never_changes_the_answer() {
    let state = tmpdir("unwritable");
    let call = json!({"tool_name": "Bash", "tool_input": {"command": "rm -rf ~/Documents"}}).to_string();
    let (out, rc) = run_hook(&state, Some("/nonexistent-dir-agentkit/x/decisions.jsonl"), &call);
    assert_eq!(rc, 0);
    assert!(out.contains("deny"), "{out}");
    let (out, rc) = run_hook(&state, Some("off"), &call);
    assert_eq!(rc, 0);
    assert!(out.contains("deny"));
    assert!(!state.join("decisions.jsonl").exists());
    let _ = fs::remove_dir_all(&state);
}

fn gone(text: &str, secret: &str) {
    let (out, n) = ledger::redact(text, Some(&[3u8; 32]));
    assert!(n >= 1, "nothing redacted in {text:?}");
    assert!(!out.contains(secret), "{secret:?} survived in {out:?}");
}

#[test]
fn quoted_values_are_redacted_to_the_closing_quote() {
    gone(r#"mysql --password="two words here" db"#, "two words");
    gone(r#"mysql --password="two words here" db"#, "here");
    gone("tool --token 'abc def ghi'", "def ghi");
    gone("tool --token='abc def'", "abc def");
    gone("tool --api-key s3cr3tvalue", "s3cr3tvalue");
    gone(r#"export PASSWORD="hunter2 with space""#, "hunter2");
    gone("echo password='x y z'", "x y z");
    gone(r#"echo '{"token": "abc123 xyz", "n": 1}'"#, "abc123");
    gone(r#"echo '{"client_secret":"ZZZtopsecret"}'"#, "ZZZtopsecret");
    gone("secret = 'spaced out'", "spaced out");
}

#[test]
fn headers_and_userinfo_are_redacted() {
    gone(concat!(r#"curl -H "Author"#, r#"ization: Bearer abc.def.ghi" https://x"#), "abc.def.ghi");
    gone(concat!(r#"curl -H 'Author"#, r#"ization: Basic dXNlcjpwYXNz' https://x"#), "dXNlcjpwYXNz");
    gone(concat!(r#"curl -H "author"#, r#"ization: token ghx123" https://x"#), "ghx123");
    gone(concat!(r#"curl -H "Author"#, r#"ization: rawvalue99" https://x"#), "rawvalue99");
    gone(concat!(r#"curl -H "X-Api-"#, r#"Key: k3y-v4lue" https://x"#), "k3y-v4lue");
    gone(concat!(r#"curl -H 'x-auth-"#, r#"token: tok_live_1' https://x"#), "tok_live_1");
    gone(concat!(r#"curl -H "x-goog-api-"#, r#"key: gkey" https://x"#), "gkey");
    gone(concat!(r#"curl -H "api-"#, r#"key: azurekey1" https://x"#), "azurekey1");
    gone(r#"curl -H "Cookie: session=abcdef" https://x"#, "abcdef");
    gone(concat!("curl -u ", "alice:wonderland https://x"), "wonderland");
    gone(concat!(r#"curl -u ""#, r#"alice:won der" https://x"#), "won");
    gone(concat!("curl --user=", "bob:builder https://x"), "builder");
    gone(concat!("git clone https://bob", ":p4ss@git.example/x.git"), "p4ss");
    gone(concat!("redis-cli -u redis://default", ":r3d1s@cache.test:6379"), "r3d1s");
}

#[test]
fn shorter_random_runs_with_slashes_and_dots_are_redacted() {
    gone("echo aB3dE5gH7jK9mN1pQ2rS4tU6vW", "aB3dE5gH7jK9mN1pQ2rS4tU6vW");
    gone(concat!("echo eyJhbGciOiJIUzI1NiJ9.", "eyJzdWIiOiIxMjM0NTY3ODkwIn0.sflKxwRJSMeKKF2QT4fwpM"), "eyJzdWIiOiIxMjM0NTY3ODkwIn0");
    gone("echo ab+cd/ef12GH34ij56KL78mn90opQR=", "ef12GH34ij56KL78mn90opQR");
}

fn mkfifo(path: &std::path::Path) {
    let st = Command::new("/usr/bin/mkfifo").arg(path).status().unwrap();
    assert!(st.success());
}

/// The hook answers within a few seconds or the test fails (a FIFO used to block it forever).
fn run_hook_bounded(state: &PathBuf, payload: &str) -> String {
    let mut child = hook_at(state, state, None).spawn().unwrap();
    child.stdin.take().unwrap().write_all(payload.as_bytes()).unwrap();
    let start = std::time::Instant::now();
    loop {
        if let Some(_) = child.try_wait().unwrap() {
            break;
        }
        if start.elapsed() > std::time::Duration::from_secs(5) {
            let _ = child.kill();
            panic!("hook blocked on the ledger");
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    }
    let out = child.wait_with_output().unwrap();
    String::from_utf8_lossy(&out.stdout).into_owned()
}

#[test]
fn a_fifo_or_symlink_at_the_ledger_or_key_never_stalls_the_hook() {
    let deny = json!({"tool_name": "Bash", "tool_input": {"command": "rm -rf ~/Documents"}}).to_string();
    let allow = json!({"tool_name": "Bash", "tool_input": {"command": "ls"}}).to_string();
    for which in ["decisions.jsonl", "ledger.key"] {
        let state = tmpdir(&format!("fifo-{which}"));
        mkfifo(&state.join(which));
        assert!(run_hook_bounded(&state, &deny).contains("deny"));
        assert_eq!(run_hook_bounded(&state, &allow), "");
        let _ = fs::remove_dir_all(&state);

        let state = tmpdir(&format!("link-{which}"));
        let fifo = state.join("elsewhere");
        mkfifo(&fifo);
        std::os::unix::fs::symlink(&fifo, state.join(which)).unwrap();
        assert!(run_hook_bounded(&state, &deny).contains("deny"));
        let _ = fs::remove_dir_all(&state);
    }
    // A ledger with a loose mode is not written to.
    let state = tmpdir("mode");
    fs::write(state.join("decisions.jsonl"), "").unwrap();
    use std::os::unix::fs::PermissionsExt;
    fs::set_permissions(state.join("decisions.jsonl"), fs::Permissions::from_mode(0o666)).unwrap();
    assert!(run_hook_bounded(&state, &deny).contains("deny"));
    assert_eq!(fs::read_to_string(state.join("decisions.jsonl")).unwrap(), "");
    let _ = fs::remove_dir_all(&state);
}

#[test]
fn agents_cannot_replace_the_ledger_or_its_key() {
    use agentkit::guard;
    use agentkit::site::GuardConfig;
    let mut c = GuardConfig::default();
    c.home = PathBuf::from("/var/tmp/fleet-guard-home");
    c.cwd = PathBuf::from("/var/tmp/fleet-guard-home/Projects/example");
    c.resolve_ssh = false;
    let d = |cmd: &str| guard::decide_value("guard-config", &json!({"tool_name": "Bash", "tool_input": {"command": cmd}}), &c);
    for cmd in [
        "mkfifo ~/.local/state/agentkit/ledger.key",
        "ln -sf /tmp/p ~/.local/state/agentkit/decisions.jsonl",
        "mv /tmp/x ~/.local/state/agentkit/decisions.jsonl",
        ": > ~/.local/state/agentkit/decisions.jsonl",
        "echo x >> ~/.local/state/agentkit/decisions.jsonl",
        "mv ~/.local/state/agentkit /tmp/gone",
        "chmod 666 ~/.local/state/agentkit/decisions.jsonl",
        "mv ~/.local/state /tmp/elsewhere",
        "mv ~/.local /tmp/elsewhere",
        "rm -rf ~/.local/state",
        "ln -s /tmp/x ~/.local/state/agentkit",
        "ln -sfn /tmp/x ~/.local/state/agentkit",
    ] {
        assert!(d(cmd).is_deny(), "{cmd} should be refused");
    }
    assert!(d("tail -5 ~/.local/state/agentkit/decisions.jsonl").is_allow());
    let w = json!({"tool_name": "Write", "tool_input": {"file_path": "/var/tmp/fleet-guard-home/.local/state/agentkit/ledger.key", "content": "x"}});
    assert!(guard::decide_value("guard-config", &w, &c).is_deny());
}

#[test]
fn tokens_inside_urls_and_paths_are_redacted() {
    gone("curl -X POST https://hooks.example/services/T0/B0/xAbC1dEf2GhI3jKl4MnO5pQr -d x", "xAbC1dEf2GhI3jKl4MnO5pQr");
    gone("cat /var/tmp/tokens/Zx9Yw8Vu7Ts6Rq5Po4Nm3Lk2", "Zx9Yw8Vu7Ts6Rq5Po4Nm3Lk2");
    gone("open https://x.test/cb?code=Q1w2E3r4T5y6U7i8O9p0A1s2D3f4&state=1", "Q1w2E3r4T5y6U7i8O9p0A1s2D3f4");
    let (out, _) = ledger::redact("curl https://hooks.example/services/T0/B0/xAbC1dEf2GhI3jKl4MnO5pQr", None);
    assert!(out.starts_with("curl https://hooks.example/services/T0/B0/<redacted:"), "{out}");
}

#[test]
fn a_custom_ledger_path_is_guarded_and_a_loose_folder_is_not_written() {
    let state = tmpdir("custom");
    let custom = state.join("elsewhere");
    fs::create_dir_all(&custom).unwrap();
    let ledger = custom.join("d.jsonl");
    let ledger_s = ledger.to_string_lossy().into_owned();
    for cmd in [
        format!("mkfifo {}", custom.join("ledger.key").display()),
        format!("ln -sf /tmp/p {ledger_s}"),
        format!("mv {} /tmp/gone", custom.display()),
    ] {
        let call = json!({"tool_name": "Bash", "tool_input": {"command": cmd}}).to_string();
        let (out, _) = run_hook(&state, Some(&ledger_s), &call);
        assert!(out.contains("deny"), "{cmd}: {out}");
    }
    // A folder others can write is not trusted: nothing is written there.
    use std::os::unix::fs::PermissionsExt;
    let loose = state.join("loose");
    fs::create_dir_all(&loose).unwrap();
    fs::set_permissions(&loose, fs::Permissions::from_mode(0o777)).unwrap();
    let call = json!({"tool_name": "Bash", "tool_input": {"command": "ls"}}).to_string();
    run_hook(&state, Some(&loose.join("d.jsonl").to_string_lossy()), &call);
    assert!(!loose.join("d.jsonl").exists());
    // A symlinked folder is not followed.
    let real = state.join("real");
    fs::create_dir_all(&real).unwrap();
    std::os::unix::fs::symlink(&real, state.join("linked")).unwrap();
    run_hook(&state, Some(&state.join("linked/d.jsonl").to_string_lossy()), &call);
    assert!(!real.join("d.jsonl").exists());
    let _ = fs::remove_dir_all(&state);
}

#[test]
fn short_and_padded_base64_secrets_are_redacted() {
    gone("echo dGhpcyBpcyBhIHNlY3JldA== | base64 -d", "dGhpcyBpcyBhIHNlY3JldA");
    gone("export X=Ab3dE5gH7jK9mN1pQ2rS", "Ab3dE5gH7jK9mN1pQ2rS");
    let (out, _) = ledger::redact("echo dGhpcyBpcyBhIHNlY3JldA==", None);
    assert!(!out.contains("=="), "{out}");
    let (keep, n) = ledger::redact("cargo build --release --target aarch64-apple-darwin && ls node_modules/typescript-language-server", None);
    assert_eq!(n, 0, "{keep}");
}

/// The hook with its state folder and ledger somewhere of their own (`--state`, `--ledger`).
fn hook_with_env(base: &PathBuf, placed: &[(&str, String)], payload: &str) -> String {
    let given = |flag: &str| placed.iter().find(|(f, _)| *f == flag).map(|(_, v)| v.clone());
    let state = given("--state").map(PathBuf::from).unwrap_or_else(|| base.join("home/.local/state/agentkit"));
    let mut cmd = hook_at(&base.join("home"), &state, given("--ledger").as_deref());
    let mut child = cmd.spawn().unwrap();
    child.stdin.take().unwrap().write_all(payload.as_bytes()).unwrap();
    String::from_utf8_lossy(&child.wait_with_output().unwrap().stdout).into_owned()
}

#[test]
fn custom_ledger_and_state_paths_and_their_ancestors_are_guarded_anywhere() {
    let base = tmpdir("anywhere");
    fs::create_dir_all(base.join("home")).unwrap();
    let state = base.join("var/agentkit");
    let ledger = base.join("logs/custom/dec.jsonl");
    fs::create_dir_all(&state).unwrap();
    fs::create_dir_all(ledger.parent().unwrap()).unwrap();
    let envs = [("--state", state.display().to_string()), ("--ledger", ledger.display().to_string())];
    let l = ledger.display();
    let cases = [
        format!("rm {l}"),
        format!("rm -f {}", ledger.with_file_name("ledger.key").display()),
        format!("truncate -s 0 {l}"),
        format!("> {l}"),
        format!("echo x > {l}"),
        format!("mv {l} /tmp/elsewhere"),
        format!("mv {} /tmp/elsewhere", base.join("logs").display()),
        format!("rm -rf {}", base.join("logs/custom").display()),
        format!("mv {} /tmp/elsewhere", base.join("var").display()),
        format!("ln -sfn /tmp/x {}", state.display()),
    ];
    for c in &cases {
        let call = json!({"tool_name": "Bash", "tool_input": {"command": c}}).to_string();
        assert!(hook_with_env(&base, &envs, &call).contains("deny"), "{c} should be refused");
    }
    // Reading is fine, and so is an unrelated write next door.
    for c in [format!("tail {l}"), format!("echo x > {}", base.join("logs/other.txt").display())] {
        let call = json!({"tool_name": "Bash", "tool_input": {"command": c}}).to_string();
        assert!(!hook_with_env(&base, &envs, &call).contains("guard-config"), "{c} should be allowed");
    }
    let _ = fs::remove_dir_all(&base);
}

#[test]
fn lower_case_tokens_and_uuids_are_redacted_but_words_are_not() {
    gone("export T=k3j4h5g6f7d8s9a0q1w2e3r4t5y6u7i8", "k3j4h5g6f7d8s9a0q1w2e3r4t5y6u7i8");
    gone("curl -d id=4be40b0a-e71e-491a-a7b6-b867f334e854 x", "4be40b0a-e71e-491a-a7b6-b867f334e854");
    gone(
        concat!("doctl auth init -t dop_", "v1_3f7a0c9e", "1b2d4f6a8c0e", "2b4d6f8a0c2e", "4b6d8f0a2c4e", "6b8d0f2a4c6e", "8b0d2f4a"),
        concat!("3f7a0c9e", "1b2d4f6a8c0e", "2b4d6f8a0c2e"),
    );
    let (keep, n) = ledger::redact("npm i typescript-language-server && ls internationalization_configuration/supercalifragilistic", None);
    assert_eq!(n, 0, "{keep}");
}

#[test]
fn prefixed_secret_names_and_whole_runs_are_redacted() {
    gone("PGPASSWORD=hunter2 psql -c 'select 1'", "hunter2");
    gone("MYSQL_PWD=s3cret mysql", "s3cret");
    gone("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY aws s3 ls", "wJalrXUtnFEMI");
    gone("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY aws s3 ls", "bPxRfiCYEXAMPLEKEY");
    gone("echo wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "K7MDENG");
    let tok = format!("GITHUB_{}=ghp_{}0123456789 gh api user", "TOKEN", "abcdefghijklmnopqrstuvwxyz");
    gone(&tok, "ghp_abcdef");
    gone(&format!("export OPENAI_API_{}='sk proj value'", "KEY"), "proj value");
    gone(&format!("export SLACK_{}=plainvalue", "SECRET"), "plainvalue");
    let (keep, n) = ledger::redact("cd /var/tmp/someone/Library/Application_Support/Code/User/workspaceStorage && ls ~/Projects/fleet/tools/security-evidence/evidence_chain.py", None);
    assert_eq!(n, 0, "{keep}");
}

#[test]
fn cwd_and_session_are_redacted_too() {
    let call = json!({"tool_name": "Bash", "session_id": "tok=abc sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAA",
                      "cwd": "/tmp/aB3dE5gH7jK9mN1pQ2rS4tU6vW", "tool_input": {"command": "ls"}});
    let line = ledger::build_line("claude", "all", &call, &Decision::allow(), Some(&[1u8; 32]), "t".into(), 1, 1);
    assert!(!line.contains("AAAAAAAAAAAA"), "{line}");
    assert!(!line.contains("aB3dE5gH7jK9mN1pQ2rS4tU6vW"), "{line}");
}

#[test]
fn links_and_copies_of_the_ledger_by_source_or_inode_are_refused() {
    use agentkit::guard;
    use agentkit::site::GuardConfig;
    let home = tmpdir("inode-home");
    let state = home.join(".local/state/agentkit");
    fs::create_dir_all(&state).unwrap();
    fs::write(state.join("decisions.jsonl"), "").unwrap();
    let other = home.join("Projects");
    fs::create_dir_all(&other).unwrap();
    fs::hard_link(state.join("decisions.jsonl"), other.join("alias.jsonl")).unwrap();
    let mut c = GuardConfig::default();
    c.home = home.clone();
    c.cwd = other.clone();
    c.resolve_ssh = false;
    let d = |cmd: &str| guard::decide_value("guard-config", &json!({"tool_name": "Bash", "tool_input": {"command": cmd}}), &c);
    for cmd in [
        "ln ~/.local/state/agentkit/decisions.jsonl ~/.local/state/agentkit/notes.jsonl".to_string(),
        "ln ~/.local/state/agentkit/decisions.jsonl /tmp/notes.jsonl".to_string(),
        "ln -s ~/.local/state/agentkit/ledger.key /tmp/k".to_string(),
        "link ~/.local/state/agentkit/decisions.jsonl /tmp/n".to_string(),
        "cp -l ~/.local/state/agentkit/decisions.jsonl /tmp/n".to_string(),
        ": > ~/.local/state/agentkit/notes.jsonl".to_string(),
        format!(": > {}", other.join("alias.jsonl").display()),
        format!("truncate -s0 {}", other.join("alias.jsonl").display()),
        "mv alias.jsonl /tmp/x".to_string(),
    ] {
        assert!(d(&cmd).is_deny(), "{cmd} should be refused");
    }
    assert!(d("ls ~/.local/state/agentkit && wc -l ~/.local/state/agentkit/decisions.jsonl").is_allow());
    let _ = fs::remove_dir_all(&home);
}

#[test]
fn a_hard_link_made_earlier_is_refused_on_the_fast_path_and_odd_copiers_are_refused() {
    use agentkit::guard;
    use agentkit::site::GuardConfig;
    let home = tmpdir("fast-home");
    let state = home.join(".local/state/agentkit");
    fs::create_dir_all(&state).unwrap();
    fs::write(state.join("decisions.jsonl"), "").unwrap();
    fs::hard_link(state.join("decisions.jsonl"), home.join("notes.jsonl")).unwrap();
    let mut c = GuardConfig::default();
    c.home = home.clone();
    c.cwd = home.clone();
    c.resolve_ssh = false;
    let d = |cmd: &str| guard::decide_value("guard-config", &json!({"tool_name": "Bash", "tool_input": {"command": cmd}}), &c);
    for cmd in [
        ": > ~/notes.jsonl",
        "echo > notes.jsonl",
        "gln ~/.local/state/agentkit/decisions.jsonl /tmp/x",
        "glink ~/.local/state/agentkit/decisions.jsonl /tmp/x",
        "ginstall ~/.local/state/agentkit/ledger.key /tmp/x",
        "pax -rw -l ~/.local/state/agentkit /tmp/x",
        "python3 tools/x.py ~/.local/state/agentkit/decisions.jsonl",
    ] {
        assert!(d(cmd).is_deny(), "{cmd} should be refused");
    }
    for cmd in ["cat ~/notes.jsonl", "tail -3 ~/.local/state/agentkit/decisions.jsonl", ": > ~/other.txt"] {
        assert!(d(cmd).is_allow(), "{cmd} should be allowed");
    }
    let _ = fs::remove_dir_all(&home);
}

#[test]
fn every_word_of_every_program_is_checked_against_the_ledger() {
    use agentkit::guard;
    use agentkit::site::GuardConfig;
    let home = tmpdir("words-home");
    let state = home.join(".local/state/agentkit");
    fs::create_dir_all(&state).unwrap();
    fs::write(state.join("decisions.jsonl"), "").unwrap();
    let mut c = GuardConfig::default();
    c.home = home.clone();
    c.cwd = home.clone();
    c.resolve_ssh = false;
    let d = |cmd: &str| guard::decide_value("guard-config", &json!({"tool_name": "Bash", "tool_input": {"command": cmd}}), &c);
    // (command, refused?)
    let table: &[(&str, bool)] = &[
        ("tree -o ~/.local/state/agentkit/decisions.jsonl /tmp", true),
        ("less -o ~/.local/state/agentkit/decisions.jsonl /etc/hosts", true),
        ("agentkit memory import --from /tmp/x --out=~/.local/state/agentkit/ledger.key", true),
        ("sort -o~/.local/state/agentkit/decisions.jsonl /tmp/x", true),
        ("tool --output=~/.local/state/agentkit/decisions.jsonl", true),
        ("dd if=/dev/zero of=~/.local/state/agentkit/decisions.jsonl count=0", true),
        ("cd ~/.local/state/agentkit && rm decisions.jsonl", true),
        ("cd ~/.local/state && pushd agentkit && : > ledger.key", true),
        ("cd ~/.local/state && mv agentkit /tmp/x", true),
        ("cat ~/.local/state/agentkit/decisions.jsonl", false),
        ("tail -n 5 ~/.local/state/agentkit/decisions.jsonl | jq .rule", false),
        ("grep deny ~/.local/state/agentkit/decisions.jsonl", false),
        ("cd ~/.local/state/agentkit && ls", false),
        ("sort -o /tmp/out /tmp/x", false),
    ];
    for (cmd, refused) in table {
        assert_eq!(d(cmd).is_deny(), *refused, "{cmd}");
    }
    let _ = fs::remove_dir_all(&home);
}

#[test]
fn multibyte_option_words_never_panic_and_a_panic_is_a_deny() {
    let state = tmpdir("panic");
    for cmd in ["ls -é", "grep -ü x /tmp/y", "echo -😀 🙂🙃", "tool -é~/.local/state/agentkit/decisions.jsonl"] {
        let call = json!({"tool_name": "Bash", "tool_input": {"command": cmd}}).to_string();
        let (out, rc) = run_hook(&state, Some("off"), &call);
        assert_eq!(rc, 0, "{cmd}");
        assert!(!out.contains("guard-panic"), "{cmd}: {out}");
    }
    let call = json!({"tool_name": "Bash", "tool_input": {"command": "tool -é~/.local/state/agentkit/decisions.jsonl"}}).to_string();
    assert!(run_hook(&state, Some("off"), &call).0.contains("deny"));
    let mut cmd = hook_at(&state, &state, Some("off"));
    cmd.env("AGENTKIT_TEST_PANIC", "1");
    let mut child = cmd.spawn().unwrap();
    child.stdin.take().unwrap().write_all(br#"{"tool_name":"Bash","tool_input":{"command":"ls"}}"#).unwrap();
    let out = child.wait_with_output().unwrap();
    let text = String::from_utf8_lossy(&out.stdout);
    assert!(text.contains("deny") && text.contains("guard-panic"), "{text}");
    let _ = fs::remove_dir_all(&state);
}

#[test]
fn unknown_working_folders_and_glued_options_are_judged_by_name() {
    use agentkit::guard;
    use agentkit::site::GuardConfig;
    let home = tmpdir("cwd-home");
    fs::create_dir_all(home.join(".local/state/agentkit")).unwrap();
    let mut c = GuardConfig::default();
    c.home = home.clone();
    c.cwd = home.clone();
    c.resolve_ssh = false;
    let d = |cmd: &str| guard::decide_value("guard-config", &json!({"tool_name": "Bash", "tool_input": {"command": cmd}}), &c);
    let table: &[(&str, bool)] = &[
        ("cd ~/.local/state/agentkit; cd /tmp || cd -; : > decisions.jsonl", true),
        ("false || cd /tmp; rm decisions.jsonl", true),
        ("cd $X && rm ledger.key", true),
        ("pushd ~/.local/state/agentkit && pushd +1 && rm decisions.jsonl", true),
        ("sort -o~/.local/state/agentkit/decisions.jsonl /tmp/x", true),
        ("rg --pre /tmp/evil x ~/.local/state/agentkit/decisions.jsonl", true),
        ("cd /tmp && rm notes.txt", false),
        ("cd /tmp || cd -; ls", false),
    ];
    for (cmd, refused) in table {
        assert_eq!(d(cmd).is_deny(), *refused, "{cmd}");
    }
    let _ = fs::remove_dir_all(&home);
}

#[test]
fn nested_cd_fails_closed_and_glued_values_are_resolved() {
    use agentkit::guard;
    use agentkit::site::GuardConfig;
    let home = tmpdir("nest-home");
    fs::create_dir_all(home.join(".local/state/agentkit")).unwrap();
    let mut c = GuardConfig::default();
    c.home = home.clone();
    c.cwd = home.clone();
    c.resolve_ssh = false;
    let d = |cmd: &str| guard::decide_value("guard-config", &json!({"tool_name": "Bash", "tool_input": {"command": cmd}}), &c);
    let table: &[(&str, bool)] = &[
        ("(cd ~/.local/state && : > agentkit/decisions.jsonl)", true),
        ("sh -c 'cd ~/.local/state; mv agentkit x'", true),
        ("tar -cf- -C~/.local/state agentkit", true),
        ("{ cd ~/.local/state; rm -rf agentkit; }", true),
        ("if true; then cd ~/.local; mv state /tmp/x; fi", true),
        ("cd /tmp && rm notes.txt", false),
        ("(cd /tmp && make)", false),
    ];
    for (cmd, refused) in table {
        assert_eq!(d(cmd).is_deny(), *refused, "{cmd}");
    }
    let _ = fs::remove_dir_all(&home);
}

#[test]
fn any_cd_into_the_ledger_folder_with_a_writer_refuses_the_command() {
    use agentkit::guard;
    use agentkit::site::GuardConfig;
    let home = tmpdir("anycd-home");
    fs::create_dir_all(home.join(".local/state/agentkit")).unwrap();
    let mut c = GuardConfig::default();
    c.home = home.clone();
    c.cwd = home.clone();
    c.resolve_ssh = false;
    let d = |cmd: &str| guard::decide_value("guard-config", &json!({"tool_name": "Bash", "tool_input": {"command": cmd}}), &c);
    let table: &[(&str, bool)] = &[
        ("(cd ~/.local/state/agentkit && : > *)", true),
        ("sh -c 'cd ~/.local/state/agentkit; truncate -s0 decisions.jsonl'", true),
        ("cd ~/.local/state && python3 -c 'x'", true),
        ("cd `echo /x` && make", false),
        ("cd \"$(git rev-parse --show-toplevel)\" && make", false),
        ("cd \"$dir\" && npm test", false),
        ("cd $(mktemp -d) && tar xf ~/x.tar", false),
        ("cd \"$X\" && : > *", true),
        ("cd $(echo ~/.local/state/agentkit) && truncate -s0 decisions.jsonl", true),
        ("cd - && rm -rf .", true),
        ("cd \"$X\" && rm notes.txt", true),
        ("cd ~/.local/state/agentkit && ls && tail -2 decisions.jsonl", false),
        ("cd /tmp && make", false),
        ("ls -la ~/.local/state/agent-tick/ 2>/dev/null | head -20; find ~/.local/state -maxdepth 2 -name 'decrypt-watch*' 2>/dev/null", false),
        ("find ~/.local/state -maxdepth 2 -type f 2>/dev/null | grep -v tripwire", false),
        ("find ~/.local/state -delete", true),
        ("find ~/.local/state -exec rm {} +", true),
        ("cd ~/.local/state && find . -maxdepth 1 -delete", true),
    ];
    for (cmd, refused) in table {
        assert_eq!(d(cmd).is_deny(), *refused, "{cmd}");
    }
    let _ = fs::remove_dir_all(&home);
}

#[test]
fn agy_tool_call_fields_populate_ledger_lines() {
    let shell_call = json!({
        "conversationId": "conv-42",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "rm -rf ~/Documents", "Cwd": "/var/tmp/ex/proj"}
        }
    });
    let line = ledger::build_line("agy", "all", &shell_call, &Decision::deny("icloud", "no"), None, "2026-11-24T00:00:00.000Z".into(), 1, 0);
    let v: Value = serde_json::from_str(&line).unwrap();
    assert_eq!(v["tool"], "run_command");
    assert_eq!(v["session"], "conv-42");
    assert_eq!(v["cwd"], "/var/tmp/ex/proj");
    assert_eq!(v["cmd"], "rm -rf ~/Documents");

    let file_call = json!({
        "trajectory_id": "traj-9",
        "workspacePaths": ["/var/tmp/ex/ws"],
        "toolCall": {
            "name": "write_to_file",
            "args": {"TargetFile": "/var/tmp/ex/ws/.config/agentkit/agentkit.toml"}
        }
    });
    let fline = ledger::build_line("agy", "all", &file_call, &Decision::deny("guard-config", "no"), None, "2026-11-24T00:00:00.000Z".into(), 2, 0);
    let fv: Value = serde_json::from_str(&fline).unwrap();
    assert_eq!(fv["tool"], "write_to_file");
    assert_eq!(fv["session"], "traj-9");
    assert_eq!(fv["cwd"], "/var/tmp/ex/ws");
    assert_eq!(fv["path"], "/var/tmp/ex/ws/.config/agentkit/agentkit.toml");
}

fn fixture(name: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("tests/fixtures")
        .join(name)
}

fn parse_line(line: &str) -> Value {
    serde_json::from_str(line).unwrap()
}

const TASK_KEY: &[u8] = &[9u8; 32];

fn sensitive_bash(command: &str, transcript: Option<&std::path::Path>) -> Value {
    let mut call =
        json!({"tool_name": "Bash", "session_id": "s-task", "tool_input": {"command": command}});
    if let Some(path) = transcript {
        call["transcript_path"] = json!(path.display().to_string());
    }
    let line = ledger::build_line(
        "claude",
        "all",
        &call,
        &Decision::allow(),
        Some(TASK_KEY),
        "2026-12-11T00:00:00.000Z".into(),
        3,
        2,
    );
    parse_line(&line)
}

/// `task_of` reads process env. Tests that set it take this lock and put the old values back.
struct TaskEnv {
    _guard: std::sync::MutexGuard<'static, ()>,
    brief: Option<String>,
    job: Option<String>,
}

static TASK_ENV: std::sync::Mutex<()> = std::sync::Mutex::new(());

impl TaskEnv {
    fn cleared() -> Self {
        let guard = TASK_ENV.lock().unwrap_or_else(|e| e.into_inner());
        let brief = std::env::var("AGENTKIT_BRIEF").ok();
        let job = std::env::var("AGENTKIT_JOB_LABEL").ok();
        unsafe {
            std::env::remove_var("AGENTKIT_BRIEF");
            std::env::remove_var("AGENTKIT_JOB_LABEL");
        }
        Self {
            _guard: guard,
            brief,
            job,
        }
    }

    fn set(key: &str, value: &str) {
        unsafe { std::env::set_var(key, value) }
    }
}

impl Drop for TaskEnv {
    fn drop(&mut self) {
        unsafe {
            match self.brief.take() {
                Some(v) => std::env::set_var("AGENTKIT_BRIEF", v),
                None => std::env::remove_var("AGENTKIT_BRIEF"),
            }
            match self.job.take() {
                Some(v) => std::env::set_var("AGENTKIT_JOB_LABEL", v),
                None => std::env::remove_var("AGENTKIT_JOB_LABEL"),
            }
        }
    }
}

#[test]
fn a_sensitive_row_records_the_owners_last_prompt_redacted() {
    let _env = TaskEnv::cleared();
    let v = sensitive_bash(
        "git push origin main",
        Some(&fixture("transcript_owner.jsonl")),
    );
    assert_eq!(v["sensitive"], true);
    assert_eq!(v["task_src"], "owner");
    let task = v["task"].as_str().unwrap();
    assert!(task.contains("rotate the keys"), "{task}");
    assert!(!task.contains("sk-ant-"), "{task}");
    assert!(!task.contains("REMINDER_LEAK"), "{task}");
    assert!(!task.contains("PASTE_LEAK"), "{task}");
    assert!(!task.contains("HOOK_LEAK"), "{task}");
    assert!(!task.contains("task-id"), "{task}");
    assert_eq!(v["task_h"].as_str().unwrap().len(), 16);
    assert!(task.chars().count() <= 300, "{}", task.chars().count());
}

#[test]
fn a_non_sensitive_row_has_no_task() {
    let _env = TaskEnv::cleared();
    let v = sensitive_bash("ls -la", Some(&fixture("transcript_owner.jsonl")));
    assert!(v.get("task").is_none(), "{v}");
    assert!(v.get("task_src").is_none(), "{v}");
    assert!(v.get("task_h").is_none(), "{v}");
    assert!(v.get("sensitive").is_none(), "{v}");
}

#[test]
fn a_missing_transcript_records_task_unknown() {
    let _env = TaskEnv::cleared();
    let missing =
        std::env::temp_dir().join(format!("agentkit-no-transcript-{}", std::process::id()));
    let v = sensitive_bash("git push origin main", Some(&missing));
    assert_eq!(v["task_src"], "unknown");
    assert_eq!(v["task"], "unknown");
    assert_eq!(v["sensitive"], true);
    let bare = sensitive_bash("git push origin main", None);
    assert_eq!(bare["task_src"], "unknown");
    let dir = tmpdir("transcript-dir");
    let mid = dir.join("mid.jsonl");
    fs::write(&mid, "{\"type\":\"user\",\"message\":").unwrap();
    let v = sensitive_bash("git push origin main", Some(&mid));
    assert_eq!(v["task_src"], "unknown");
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn a_huge_transcript_is_read_from_the_tail_within_50ms() {
    let dir = tmpdir("huge-transcript");
    let path = dir.join("huge.jsonl");
    {
        let mut f = std::io::BufWriter::new(fs::File::create(&path).unwrap());
        let pad =
            b"{\"type\":\"assistant\",\"message\":{\"role\":\"assistant\",\"content\":\"pad\"}}\n";
        let mut n = 0u64;
        while n < 50 * 1024 * 1024 {
            f.write_all(pad).unwrap();
            n += pad.len() as u64;
        }
        let tail = "{\"type\":\"user\",\"message\":{\"role\":\"user\",\"content\":\"tail-task-marker\"}}\n";
        f.write_all(tail.as_bytes()).unwrap();
        f.flush().unwrap();
    }
    let _env = TaskEnv::cleared();
    // Compile the lazily built regexes first: in a debug build that alone takes ~80 ms.
    let _ = sensitive_bash("git push origin main", None);
    let started = std::time::Instant::now();
    let v = sensitive_bash("git push origin main", Some(&path));
    let elapsed = started.elapsed();
    assert!(
        elapsed < std::time::Duration::from_millis(50),
        "build_line took {elapsed:?}"
    );
    assert_eq!(v["task_src"], "owner");
    assert!(
        v["task"].as_str().unwrap().contains("tail-task-marker"),
        "{}",
        v["task"]
    );
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn the_prompt_of_a_long_turn_is_found_far_back() {
    let dir = tmpdir("long-turn");
    let path = dir.join("long.jsonl");
    {
        let mut f = std::io::BufWriter::new(fs::File::create(&path).unwrap());
        let prompt = "{\"type\":\"user\",\"promptSource\":\"system\",\"message\":{\"role\":\"user\",\"content\":\"standing-request-marker\"}}\n";
        f.write_all(prompt.as_bytes()).unwrap();
        let output = format!(
            "{{\"type\":\"user\",\"message\":{{\"role\":\"user\",\"content\":[{{\"type\":\"tool_result\",\"content\":\"{}\"}}]}}}}\n",
            "x".repeat(4000)
        );
        let mut n = 0;
        while n < 20 * 1024 * 1024 {
            f.write_all(output.as_bytes()).unwrap();
            n += output.len();
        }
        // The end of a background job is a marked turn too, but says nothing about why.
        let note = "{\"type\":\"user\",\"promptSource\":\"system\",\"message\":{\"role\":\"user\",\"content\":\"<task-notification>done</task-notification>\"}}\n";
        f.write_all(note.as_bytes()).unwrap();
        f.flush().unwrap();
    }
    let _env = TaskEnv::cleared();
    let v = sensitive_bash("git push origin main", Some(&path));
    assert_eq!(v["task_src"], "wakeup");
    assert!(v["task"].as_str().unwrap().contains("standing-request-marker"), "{}", v["task"]);
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn a_transcript_made_to_be_slow_cannot_hold_the_hook() {
    // A hook that outlives its provider's limit counts as no answer, so the search must end by itself.
    let dir = tmpdir("slow-transcript");
    let path = dir.join("slow.jsonl");
    let prompt = |text: &str| {
        format!("{{\"type\":\"user\",\"promptSource\":\"typed\",\"message\":{{\"role\":\"user\",\"content\":\"{text}\"}}}}\n")
    };
    let secrets = |mib: usize| "key=Abc123 ".repeat(mib * 1024 * 1024 / 11);
    // Nothing but harness blocks: each row is parsed, stripped and passed over.
    let blocks = prompt(&"<system-reminder>a <b <c</system-reminder>".repeat(200)).repeat(40 * 1024 * 1024 / 8500);
    let _env = TaskEnv::cleared();
    let _ = sensitive_bash("git push origin main", None);
    for (content, src, task) in [
        (prompt("before") + &blocks, "", ""),                                    // in time or not, it ends
        (blocks.clone() + &prompt(&("long-but-real ".to_string() + &secrets(6))), "owner", "long-but-real"),
        (prompt("before") + &prompt(&secrets(20)), "unknown", "unknown"),        // not "before": that was not the reason
    ] {
        fs::write(&path, content).unwrap();
        let started = std::time::Instant::now();
        let v = sensitive_bash("git push origin main", Some(&path));
        let took = started.elapsed();
        assert!(took < std::time::Duration::from_secs(4), "{task}: {took:?}");
        assert!(src.is_empty() || v["task_src"] == src, "{}", v["task_src"]);
        assert!(v["task"].as_str().unwrap().starts_with(task), "{}", v["task"]);
    }
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn a_scheduled_wakeup_is_not_recorded_as_the_owner() {
    let _env = TaskEnv::cleared();
    let v = sensitive_bash(
        "git push origin main",
        Some(&fixture("transcript_wakeup.jsonl")),
    );
    assert_eq!(v["task_src"], "wakeup");
    let task = v["task"].as_str().unwrap();
    assert!(task.contains("check backups"), "{task}");
    assert!(!task.contains("REMINDER_LEAK"), "{task}");
}

#[test]
fn an_autonomous_loop_and_agent_mail_are_not_owner_typed() {
    let dir = tmpdir("task-src");
    let loop_path = dir.join("loop.jsonl");
    fs::write(
        &loop_path,
        "{\"type\":\"user\",\"message\":{\"role\":\"user\",\"content\":\"<<autonomous-loop>>\\nkeep going\"}}\n",
    )
    .unwrap();
    let mail_path = dir.join("mail.jsonl");
    fs::write(
        &mail_path,
        "{\"type\":\"user\",\"message\":{\"role\":\"user\",\"content\":\"\\ud83d\\udcec agent-mail: 1 unread for fleet\"}}\n",
    )
    .unwrap();
    let _env = TaskEnv::cleared();
    let loop_row = sensitive_bash("git push origin main", Some(&loop_path));
    assert_eq!(loop_row["task_src"], "wakeup");
    let mail_row = sensitive_bash("git push origin main", Some(&mail_path));
    assert_eq!(mail_row["task_src"], "mail");
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn a_subagent_transcript_uses_the_parent_sessions_task() {
    let dir = tmpdir("subagent");
    fs::write(
        dir.join("sess.jsonl"),
        "{\"type\":\"user\",\"message\":{\"role\":\"user\",\"content\":\"parent-task-text\"}}\n",
    )
    .unwrap();
    let sub = dir.join("sess/subagents");
    fs::create_dir_all(&sub).unwrap();
    fs::write(
        sub.join("agent-1.jsonl"),
        "{\"type\":\"user\",\"message\":{\"role\":\"user\",\"content\":\"child-task-text\"}}\n",
    )
    .unwrap();
    let _env = TaskEnv::cleared();
    let v = sensitive_bash("git push origin main", Some(&sub.join("agent-1.jsonl")));
    assert_eq!(v["task_src"], "owner");
    assert!(
        v["task"].as_str().unwrap().contains("parent-task-text"),
        "{}",
        v["task"]
    );
    assert!(
        !v["task"].as_str().unwrap().contains("child-task-text"),
        "{}",
        v["task"]
    );
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn the_brief_file_and_job_label_supply_the_task_when_set() {
    let dir = tmpdir("brief");
    let brief = dir.join("brief.txt");
    fs::write(&brief, "from-brief-file\n").unwrap();
    let _env = TaskEnv::cleared();
    TaskEnv::set("AGENTKIT_BRIEF", &brief.to_string_lossy());
    let v = sensitive_bash(
        "git push origin main",
        Some(&fixture("transcript_owner.jsonl")),
    );
    assert_eq!(v["task_src"], "brief");
    assert!(
        v["task"].as_str().unwrap().contains("from-brief-file"),
        "{}",
        v["task"]
    );
    unsafe { std::env::remove_var("AGENTKIT_BRIEF") };
    TaskEnv::set("AGENTKIT_JOB_LABEL", "com.example.daily");
    let v = sensitive_bash("git push origin main", None);
    assert_eq!(v["task_src"], "job");
    assert_eq!(v["task"], "job:com.example.daily");
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn note_appends_a_sensitive_redacted_row() {
    let state = tmpdir("note");
    let ledger_path = state.join("decisions.jsonl");
    let why = format!(
        "rotate sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAA {}",
        "n".repeat(400)
    );
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_agentkit"));
    cmd.args([
        "note",
        "--home",
        state.to_str().unwrap(),
        "--ledger",
        ledger_path.to_str().unwrap(),
        &why,
    ])
    .env("CLAUDE_SESSION_ID", "sess-9")
    .env("HOME", &state);
    let out = cmd.output().unwrap();
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let text = fs::read_to_string(&ledger_path).unwrap();
    assert_eq!(text.lines().count(), 1, "{text}");
    let v: Value = serde_json::from_str(text.lines().next().unwrap()).unwrap();
    assert_eq!(v["tool"], "note");
    assert_eq!(v["sensitive"], true);
    assert_eq!(v["session"], "sess-9");
    let note = v["note"].as_str().unwrap();
    assert!(note.contains("rotate"), "{note}");
    assert!(!note.contains("sk-ant-"), "{note}");
    assert_eq!(note.chars().count(), 300, "{note}");
    let _ = fs::remove_dir_all(&state);
}

#[test]
fn prompt_source_system_is_a_wakeup_even_without_a_marker() {
    let _env = TaskEnv::cleared();
    let v = sensitive_bash("git push origin main", Some(&fixture("transcript_system.jsonl")));
    assert_eq!(v["task_src"], "wakeup");
    assert!(v["task"].as_str().unwrap().contains("MEDIA COPY"));
}

#[test]
fn prompt_source_typed_is_the_owner() {
    let _env = TaskEnv::cleared();
    let dir = tmpdir("typed");
    let p = dir.join("t.jsonl");
    fs::write(
        &p,
        "{\"type\":\"user\",\"promptSource\":\"queued\",\"message\":{\"role\":\"user\",\"content\":\"<<autonomous-loop>> literally typed\"}}\n",
    )
    .unwrap();
    let v = sensitive_bash("git push origin main", Some(&p));
    assert_eq!(v["task_src"], "owner");
    let _ = fs::remove_dir_all(&dir);
}
