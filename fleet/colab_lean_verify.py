"""Self-contained Colab job for colab-lean-verify. Runs from the extracted repo root."""
from collections import Counter
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys

ALLOWED = {"propext", "Classical.choice", "Quot.sound"}


def setup():
    # Independent Colab verification never uses Lake's development artifact cache; each
    # merge candidate is built from source in a fresh project directory.
    os.environ["LAKE_ARTIFACT_CACHE"] = "false"
    os.environ.pop("LAKE_CACHE_DIR", None)
    toolchain = Path("lean-toolchain").read_text().strip()
    if not toolchain or toolchain.startswith("-") or len(toolchain.split()) != 1:
        sys.exit("invalid lean-toolchain")
    home = Path.home()
    elan = home / ".elan/bin/elan"
    os.environ["PATH"] = f"{elan.parent}:{os.environ['PATH']}"
    if not elan.is_file():
        installer = subprocess.check_output([
            "curl", "-fsSL", "https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh",
        ])
        subprocess.run(["sh", "-s", "--", "-y", "--no-modify-path", "--default-toolchain", "none"],
                       input=installer, check=True)
    os.environ["ELAN_TOOLCHAIN"] = toolchain
    installed = subprocess.check_output(["elan", "toolchain", "list"], text=True)
    if toolchain not in installed.split():
        subprocess.run(["elan", "toolchain", "install", toolchain], check=True)

    # The pool removes each job's work tree. Share only pinned dependencies via HOME,
    # never the branch's own .lake/build or a previous job's sources.
    manifest = Path("lake-manifest.json")
    if not manifest.is_file():
        subprocess.run(["lake", "exe", "cache", "get"], check=True)
        return
    key = hashlib.sha256(toolchain.encode() + b"\0" + manifest.read_bytes()).hexdigest()
    cache = home / ".cache/colab-lean-verify" / key
    packages = cache / "packages"
    packages.mkdir(parents=True, exist_ok=True)
    Path(".lake").mkdir(exist_ok=True)
    Path(".lake/packages").symlink_to(packages, target_is_directory=True)
    ready = cache / "ready"
    if not (ready.is_file() and (packages / "mathlib").is_dir()):
        subprocess.run(["lake", "exe", "cache", "get"], check=True)
        ready.touch()


def declarations(source):
    # Match build_ax.sh's namespace/section stack and public declaration forms.
    stack = []
    depth = 0  # /- ... -/ comment nesting; a docstring line starting "theorem " is not a declaration
    for line in source.read_text().splitlines():
        start = depth
        depth = max(0, depth + line.count("/-") - line.count("-/"))
        if start > 0:
            continue
        if re.match(r"^namespace [^ ]+", line):
            stack.append(line.split()[1])
        elif re.match(r"^(noncomputable )?section( |$)", line):
            stack.append("")
        elif re.match(r"^end( |$)", line):
            if stack:
                stack.pop()
        elif match := re.match(r"^(?:@\[[^]]*\] )?(?:protected )?(?:theorem|lemma) +(\S+)", line):
            name = match[1]
            if name.startswith("_root_."):
                yield name.removeprefix("_root_.")
            else:
                yield "".join(part + "." for part in stack if part) + name


def verify(module):
    source = Path("Unification", module.removeprefix("Unification.").replace(".", "/") + ".lean")
    if not source.is_file():
        print(f"AUDIT FAIL: no source file {source}")
        return 2
    build = subprocess.run(["nice", "-n", "10", "lake", "build", module],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    lines = build.stdout.splitlines()
    print(f"{module} build rc={build.returncode} {lines[-1] if lines else ''}")
    for error in [line for line in lines if "error" in line][:5]:
        print(error)
    if build.returncode:
        return 3

    names = list(declarations(source))
    queries = f"import {module}\n" + "".join(f"#print axioms {name}\n" for name in names)
    lean = subprocess.run(["lake", "env", "lean", "--stdin"], input=queries,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    output = re.sub(r"\n(?=[ \]])", "", lean.stdout)
    results = re.findall(r"does not depend on any axioms|depends on axioms: \[[^]]*\]|unknown [a-z]+ '[^']*'|sorryAx",
                         output)
    # The lander pipes even an empty result through echo | sort | uniq -c.
    for result, count in sorted(Counter(results or [""]).items()):
        print(f"{count:4} {result}")
    n = sum("axioms" in result for result in results)
    if not n:
        print("AUDIT FAIL: no declaration audited")
        return 4
    if any("unknown" in result or "sorryAx" in result for result in results):
        print("AUDIT FAIL: unknown name or sorry")
        return 5
    used = {ax.strip() for result in results if "[" in result
            for ax in result.split("[", 1)[1].rstrip("]").split(",") if ax.strip()}
    if bad := sorted(used - ALLOWED):
        print("AUDIT FAIL: extra axioms: " + "\n".join(bad))
        return 6
    if lean.returncode or n != len(names):
        print(f"AUDIT FAIL: lean rc={lean.returncode}, audited {n} of {len(names)} declarations")
        return 4
    print(f"AUDIT OK: {n} declarations")
    return 0


if __name__ == "__main__":
    os.chdir("lean/mathlib")
    setup()
    status = 0
    for module in sys.argv[1:]:
        status = verify(module) or status
    sys.exit(status)
