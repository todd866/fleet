use agentkit::sensitive;

/// Dropping `git push` from the classifier would let an allowed push through untagged.
#[test]
fn git_push_is_sensitive_even_when_the_guard_allows_it() {
    assert!(sensitive::is_sensitive(
        "Bash",
        "git push origin main",
        "",
        "allow"
    ));
}

/// An ordinary listing is not a sensitive action.
#[test]
fn ls_is_not_sensitive() {
    assert!(!sensitive::is_sensitive("Bash", "ls -la", "", "allow"));
}

/// A refusal is sensitive whatever the command was.
#[test]
fn a_deny_of_ls_is_sensitive() {
    assert!(sensitive::is_sensitive("Bash", "ls", "", "deny"));
}

/// Each spec B1 pattern is sensitive on its own; near-misses are not.
#[test]
fn the_fixed_list_matches_commands_and_write_paths() {
    let allow = [
        ("Bash", "git push origin main", "", true),
        ("Bash", "ls -la", "", false),
        ("Bash", "  cred get site", "", true),
        ("Bash", "anthropic-key-rotate --check", "", true),
        ("Bash", "credentials helper", "", false),
        (
            "Bash",
            "security find-generic-password -a acct -w",
            "",
            true,
        ),
        ("Bash", "security find-generic-password -a acct", "", false),
        (
            "Bash",
            "launchctl bootstrap gui/501 ~/Library/LaunchAgents/x.plist",
            "",
            true,
        ),
        (
            "Bash",
            "launchctl load ~/Library/LaunchAgents/x.plist",
            "",
            true,
        ),
        ("Bash", "launchctl enable gui/501/com.example", "", true),
        ("Bash", "launchctl list", "", false),
        ("Bash", "deploy-service com.example.job", "", true),
        ("Bash", "ssh other-host hostname", "", true),
        ("Bash", "ssh-keygen -l -f id_ed25519.pub", "", false),
        ("Bash", "gh repo create example --private", "", true),
        ("Bash", "gh repo list", "", false),
        ("Bash", "trash ~/old-export", "", true),
        ("Bash", "agent-bin /var/tmp/build --why retired", "", true),
        ("Bash", "docker run -v /var/tmp/data:/data alpine", "", true),
        (
            "Bash",
            "docker run --mount type=bind,source=/var/tmp,target=/x alpine",
            "",
            true,
        ),
        ("Bash", "limactl start --mount /var/tmp guest", "", true),
        ("Bash", "docker run alpine echo hi", "", false),
        ("Write", "", "~/.config/fleet/placement.toml", true),
        ("Edit", "", "~/.local/bin/deploy-service", true),
        (
            "Write",
            "",
            "~/Library/LaunchAgents/com.example.job.plist",
            true,
        ),
        (
            "Read",
            "",
            "~/Library/LaunchAgents/com.example.job.plist",
            false,
        ),
        ("Bash", "cat ~/.config/fleet/placement.toml", "", false),
    ];
    for (tool, cmd, path, want) in allow {
        assert_eq!(
            sensitive::is_sensitive(tool, cmd, path, "allow"),
            want,
            "{tool} {cmd} {path}"
        );
    }
    assert!(sensitive::is_sensitive("Bash", "ls", "", "ask"));
    assert!(!sensitive::is_sensitive("Bash", "ls", "", "allow"));
}
