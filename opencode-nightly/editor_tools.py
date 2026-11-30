"""Two tools for the primary editor. Format only via stdin in a disposable container."""

import difflib
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nightly


def serve(workspace, state):
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("nightly")
    originals = {path: Path(path).read_bytes() for path in json.loads((state / "paths.json").read_text())}
    formatted = None

    @mcp.tool()
    def format_changed_files() -> str:
        """Format all edited source files and return their diff against the trusted base."""
        nonlocal formatted
        formatted = None
        files = nightly.valid_files(nightly.collect_edits(workspace, originals))
        lines = []
        replacements = {}
        for path, text in files.items():
            result = subprocess.run(
                ["docker", "run", "--rm", "-i", "--pull=never", "--network=none", "--cap-drop=ALL",
                 "--security-opt=no-new-privileges", "--pids-limit=256", "--memory=2g",
                 "nightly-formatter", "timeout", "80", "mix", "format", "--stdin-filename", path, "-"],
                input=text.encode(), capture_output=True, timeout=90,
            )
            if result.returncode or len(result.stdout) > nightly.MAX_FILE:
                raise ValueError(f"Formatter failed for {path}")
            replacements[path] = result.stdout.decode()
            lines.extend(difflib.unified_diff(originals[path].decode().splitlines(True),
                                              replacements[path].splitlines(True), path, path))
        diff = "".join(lines)
        if len(diff) > 64000:
            raise ValueError("Diff is too large to describe; narrow the change")
        if nightly.collect_edits(workspace, originals) != files:
            raise ValueError("Files changed during formatting; finish editing first")
        for path, text in replacements.items():
            (workspace / path).write_bytes(text.encode())
        formatted = nightly.fingerprint({p: text for p, text in replacements.items() if text.encode() != originals[p]})
        return diff or "No changes remain."

    @mcp.tool()
    def submit_summary(what_changed: str, why: str, behavior_preserved: str) -> str:
        """Record concise PR prose for the exact formatted edits you just inspected."""
        files = nightly.collect_edits(workspace, originals)
        if not formatted or nightly.fingerprint(files) != formatted:
            raise ValueError("Call format_changed_files and inspect its diff first")
        parts = [what_changed.strip(), why.strip(), behavior_preserved.strip()]
        summary = nightly.proposal_summary(" ".join(parts))
        if not all(parts) or not summary:
            raise ValueError("Use short plain prose without links, mentions or headings")
        (state / "summary.json").write_text(json.dumps({"files": formatted, "summary": summary}))
        return "Summary recorded."

    mcp.run()


if __name__ == "__main__":
    serve(Path(sys.argv[1]), Path(sys.argv[2]))
