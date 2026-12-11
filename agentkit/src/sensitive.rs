//! Which hook calls are sensitive. The list is `sensitive.toml`, compiled in so a
//! running hook cannot be pointed at another file.

use fancy_regex::Regex;
use serde::Deserialize;
use std::sync::OnceLock;

#[derive(Deserialize)]
struct Table {
    r#match: Vec<Raw>,
}

#[derive(Deserialize)]
struct Raw {
    field: String,
    regex: String,
    /// Kept so a reviewer of `sensitive.toml` can see why the row exists.
    #[allow(dead_code)]
    why: String,
    #[serde(default)]
    tool: Option<String>,
}

struct Rule {
    field: String,
    re: Regex,
    tool: Option<Regex>,
}

fn rules() -> &'static [Rule] {
    static RULES: OnceLock<Vec<Rule>> = OnceLock::new();
    RULES.get_or_init(|| {
        let table: Table =
            toml::from_str(include_str!("../sensitive.toml")).expect("sensitive.toml");
        table
            .r#match
            .into_iter()
            .map(|raw| {
                if !matches!(raw.field.as_str(), "tool" | "cmd" | "path" | "decision") {
                    panic!(
                        "sensitive.toml: field {:?} is not tool, cmd, path, or decision",
                        raw.field
                    );
                }
                let re = Regex::new(&raw.regex)
                    .unwrap_or_else(|e| panic!("sensitive.toml regex {:?}: {e}", raw.regex));
                let tool = raw.tool.as_ref().map(|p| {
                    Regex::new(p).unwrap_or_else(|e| panic!("sensitive.toml tool regex {p:?}: {e}"))
                });
                Rule {
                    field: raw.field,
                    re,
                    tool,
                }
            })
            .collect()
    })
}

fn hits(re: &Regex, text: &str) -> bool {
    matches!(re.is_match(text), Ok(true))
}

/// True when this tool call is one the security review should see.
pub fn is_sensitive(tool: &str, cmd: &str, path: &str, decision: &str) -> bool {
    rules().iter().any(|rule| {
        let hay = match rule.field.as_str() {
            "tool" => tool,
            "cmd" => cmd,
            "path" => path,
            "decision" => decision,
            _ => return false,
        };
        if !hits(&rule.re, hay) {
            return false;
        }
        match &rule.tool {
            Some(tool_re) => hits(tool_re, tool),
            None => true,
        }
    })
}
