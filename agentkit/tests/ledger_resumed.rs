//! A resumed Claude session: the hook is given a title-only stub, the turns are in a sibling file.
use std::fs;

fn tmpdir(tag: &str) -> std::path::PathBuf {
    let d = std::env::temp_dir().join(format!("agentkit-resumed-{tag}-{}", std::process::id()));
    let _ = fs::remove_dir_all(&d);
    fs::create_dir_all(&d).unwrap();
    d
}

#[test]
fn resumed_session_reads_the_sibling_file_for_this_session_only() {
    let d = tmpdir("a");
    let stub = d.join("stub.jsonl");
    fs::write(&stub, "{\"type\":\"custom-title\",\"customTitle\":\"x\",\"sessionId\":\"S1\"}\n").unwrap();
    std::thread::sleep(std::time::Duration::from_millis(20));
    let real = d.join("real.jsonl");
    fs::write(
        &real,
        concat!(
            "{\"type\":\"user\",\"promptSource\":\"typed\",\"session_id\":\"S1\",\"message\":{\"role\":\"user\",\"content\":\"sure, go\"}}\n",
            "{\"type\":\"user\",\"isMeta\":true,\"turnCompanion\":true,\"sourceToolUseID\":\"t1\",\"session_id\":\"S1\",\"message\":{\"role\":\"user\",\"content\":\"Base directory for this skill\"}}\n",
            "{\"type\":\"user\",\"promptSource\":\"typed\",\"session_id\":\"OTHER\",\"message\":{\"role\":\"user\",\"content\":\"someone else\"}}\n",
        ),
    )
    .unwrap();
    let v = serde_json::json!({"session_id": "S1", "transcript_path": stub.to_str().unwrap()});
    let (task, src) = agentkit::ledger::task_of(&v);
    assert_eq!(src, "owner");
    assert_eq!(task, "sure, go");
    let _ = fs::remove_dir_all(&d);
}

#[test]
fn a_session_id_is_stored_as_is() {
    let call = serde_json::json!({"tool_name": "Bash", "session_id": "6d2dcf7a-7369-40b8-ad46-66f806e5426b", "tool_input": {"command": "ls"}});
    let line = agentkit::ledger::build_line("claude", "all", &call, &agentkit::guard::Decision::allow(), Some(b"k"), "2026-12-11T00:00:00.000Z".into(), 1, 1);
    let v: serde_json::Value = serde_json::from_str(&line).unwrap();
    assert_eq!(v["session"], "6d2dcf7a-7369-40b8-ad46-66f806e5426b");
}
