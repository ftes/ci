"""Stdio MCP tool that gives the reviewer a schema for its final submission."""

import json
import sys


SUBMIT = {
    "name": "submit",
    "description": "Submit the completed PR review. OpenCode records the arguments for the review publisher.",
    "inputSchema": {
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
                        "side": {"enum": ["LEFT", "RIGHT"]},
                        "body": {"type": "string", "minLength": 1, "maxLength": 3000},
                    },
                },
            },
        },
    },
}


def respond(request):
    method = request["method"]
    if method == "initialize":
        return {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "review", "version": "1"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [SUBMIT]}
    if method == "tools/call" and request["params"]["name"] == SUBMIT["name"]:
        # The publisher still validates the recorded arguments before using them.
        return {"content": [{"type": "text", "text": "Submission recorded. Finish the turn."}]}
    return None


if __name__ == "__main__":
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        result = respond(request)
        reply = ({"result": result} if result is not None
                 else {"error": {"code": -32601, "message": "Method not found"}})
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], **reply}), flush=True)
