"""Run classification through Claude Code headless (`claude -p`).

Exposes the one method Filter_RSS calls on a Gemini client, so the existing
batching, parsing, coverage check, recheck and pending-queue logic is reused
unchanged. Authentication comes from CLAUDE_CODE_OAUTH_TOKEN (subscription),
read by the CLI itself. The prompt goes in on stdin and output is captured, so
neither the private ranking profile nor raw errors reach the Actions log.
"""

import json
import os
import subprocess
import sys
import tempfile
from types import SimpleNamespace

SYSTEM_PROMPT = "You score scientific papers for one reader. Follow the instructions in the message and return only the requested JSON."


def _json_schema(schema):
    """Gemini-style schema (uppercase type names) -> JSON Schema."""
    if hasattr(schema, "model_dump"):
        schema = schema.model_dump(mode="json", exclude_none=True)
    if isinstance(schema, dict):
        out = {key: _json_schema(value) for key, value in schema.items()}
        if isinstance(out.get("type"), str):
            out["type"] = out["type"].lower()
        return out
    if isinstance(schema, list):
        return [_json_schema(value) for value in schema]
    return schema


class ClaudeCodeClient:
    def __init__(self):
        self.models = self

    def generate_content(self, model, contents, config=None):
        command = [
            "claude", "-p", "--model", model,
            "--effort", os.getenv("RSS_CLAUDE_EFFORT") or "high",
            "--output-format", "json", "--tools", "", "--no-session-persistence",
            "--system-prompt", SYSTEM_PROMPT,
        ]
        schema = getattr(config, "response_schema", None)
        if schema:
            # Structured output needs an object at the top level; wrap the array.
            command += ["--json-schema", json.dumps({
                "type": "object", "properties": {"items": _json_schema(schema)}, "required": ["items"]})]
        done = subprocess.run(command, input=contents, capture_output=True, text=True, timeout=600,
                              cwd=tempfile.gettempdir())  # the checkout is published to gh-pages
        try:
            result = json.loads(done.stdout)
        except ValueError:
            raise RuntimeError(f"claude exited {done.returncode} without JSON: {done.stderr[-300:]}") from None
        if done.returncode or result.get("is_error"):
            # The text is only inspected for quota/rate-limit wording, never logged.
            error = RuntimeError(f"claude failed: {str(result.get('result'))[:300]}")
            # HTTP status (401 bad token, 429 limit, 5xx) lets the shared tracker
            # stop retrying a dead token instead of spending minutes per batch.
            error.code = result.get("api_error_status")
            raise error
        usage = result.get("usage") or {}
        print(f"      claude usage: in={usage.get('input_tokens')} out={usage.get('output_tokens')} "
              f"api-equivalent=${result.get('total_cost_usd') or 0:.2f}", file=sys.stderr)
        structured = result.get("structured_output")
        text = json.dumps(structured["items"]) if structured else result.get("result") or ""
        return SimpleNamespace(text=text, usage=result.get("usage"), cost_usd=result.get("total_cost_usd"))
