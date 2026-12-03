"""Transport for schema-backed workflow results. The calling workflow validates and publishes."""

import json
from pathlib import Path
import sys


TOOL = "workflow_output_submit"
REVIEW_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "open_blocking", "open_non_blocking", "findings"],
    "properties": {
        "summary": {"type": "string", "minLength": 1, "maxLength": 12000},
        "open_blocking": {"type": "integer", "minimum": 0, "maximum": 100},
        "open_non_blocking": {"type": "integer", "minimum": 0, "maximum": 100},
        "findings": {
            "type": "array",
            "maxItems": 30,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "line", "side", "body"],
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                    "line": {"type": "integer"},
                    "side": {"type": "string", "enum": ["LEFT", "RIGHT"]},
                    "body": {"type": "string", "minLength": 1, "maxLength": 3000},
                },
            },
        },
    },
}
COMMAND_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["reply", "title"],
    "properties": {
        "reply": {"type": "string", "minLength": 1, "maxLength": 12000},
        "title": {"type": "string", "maxLength": 200,
                  "description": "One-line commit title if you edited files; otherwise empty."},
    },
}
INSTRUCTIONS = f"When finished, call {TOOL} with the final result, then finish the turn."


def configure(settings, schema):
    settings["mcp"] = {"servers": {"workflow_output": {
        "type": "local",
        "codemode": False,
        "protocol": "legacy",
        "command": ["/usr/bin/env", "-i", sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                    json.dumps(schema)],
    }}}
    settings["policies"].extend([
        {"action": "mcp.use", "resource": "workflow_output", "effect": "allow"},
        {"action": "tool.use", "resource": f"{TOOL}:*", "effect": "allow"},
    ])
    settings["permissions"].append({"action": TOOL, "resource": "*", "effect": "allow"})
    return settings


def result_from_events(events, *, allow_other_tools=True):
    submission = None
    finished = False
    for number, line in enumerate(events, 1):
        try:
            event = json.loads(line)
            kind = event["type"]
            if not isinstance(kind, str):
                raise TypeError
            if kind == "tool_use":
                tool = event["part"]["tool"]
                if tool == TOOL:
                    state = event["part"]["state"]
                    submission = state.get("input") if state["status"] == "completed" else None
                elif tool not in ("read", "glob", "grep"):
                    # Preserve results across reads; require a fresh result after any tool that could change the work.
                    submission = None
            if kind == "step_start":
                finished = False
            if kind == "step_finish":
                finished = event["part"]["reason"] == "stop"
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ValueError(f"OpenCode response [invalid_event_stream]: invalid record {number}") from None
        if kind == "error":
            error = event.get("error")
            label = error.get("type") if isinstance(error, dict) else None
            if label not in ("provider.auth", "provider.rate-limit", "provider.quota", "provider.content-filter",
                             "provider.transport", "provider.internal", "provider.invalid-output", "provider.timeout",
                             "permission.rejected", "tool.execution"):
                label = "unknown"
            raise ValueError(f"OpenCode response [upstream_error]: {label}")
        if kind == "tool_use" and not allow_other_tools and tool != TOOL:
            raise ValueError("OpenCode response [unexpected_tool]: used a tool other than the submission tool")
    if not finished:
        raise ValueError("OpenCode response [not_final]: OpenCode did not finish its final answer")
    if type(submission) is not dict:
        raise ValueError(f"OpenCode response [missing_submission]: OpenCode did not submit structured output with {TOOL}")
    return submission


def respond(request, schema):
    method = request["method"]
    if method == "initialize":
        return {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "workflow_output", "version": "1"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [{"name": "submit", "description": "Submit the final workflow result.",
                           "inputSchema": schema}]}
    if method == "tools/call" and request["params"]["name"] == "submit":
        # The publisher still validates the recorded arguments before using them.
        return {"content": [{"type": "text", "text": "Submission received for validation. Finish the turn."}]}
    return None


if __name__ == "__main__":
    schema = json.loads(sys.argv[1])
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        result = respond(request, schema)
        reply = ({"result": result} if result is not None
                 else {"error": {"code": -32601, "message": "Method not found"}})
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], **reply}), flush=True)
