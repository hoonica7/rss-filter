import json
import subprocess
from types import SimpleNamespace

import pytest

import claude_code_client as cc

SCHEMA = {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"type": {"type": "STRING"}, "score": {"type": "INTEGER"}}}}


def fake_run(stdout, returncode=0):
    calls = []
    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(stdout=stdout, stderr="boom", returncode=returncode)
    return run, calls


def test_wraps_schema_sends_prompt_on_stdin_and_unwraps_items(monkeypatch):
    run, calls = fake_run(json.dumps({"is_error": False, "structured_output": {"items": [{"score": 7}]}}))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("RSS_CLAUDE_EFFORT", "medium")
    reply = cc.ClaudeCodeClient().models.generate_content(
        model="claude-opus-5-5", contents="PRIVATE PROMPT", config=SimpleNamespace(response_schema=SCHEMA))
    assert json.loads(reply.text) == [{"score": 7}]
    command, kwargs = calls[0]
    assert kwargs["input"] == "PRIVATE PROMPT" and "PRIVATE PROMPT" not in command
    assert command[command.index("--effort") + 1] == "medium"
    assert command[command.index("--tools") + 1] == ""
    assert "--bare" not in command  # bare mode ignores the subscription token
    schema = json.loads(command[command.index("--json-schema") + 1])
    items = schema["properties"]["items"]
    assert schema["type"] == "object" and items["type"] == "array"
    # A property that happens to be named "type" keeps its definition.
    assert items["items"]["properties"] == {"type": {"type": "string"}, "score": {"type": "integer"}}


@pytest.mark.parametrize("stdout, returncode", [
    (json.dumps({"is_error": True, "result": "usage limit reached"}), 0),
    (json.dumps({"is_error": False, "result": "x"}), 1),
    ("not json", 1),
])
def test_failures_raise(monkeypatch, stdout, returncode):
    monkeypatch.setattr(subprocess, "run", fake_run(stdout, returncode)[0])
    with pytest.raises(RuntimeError):
        cc.ClaudeCodeClient().generate_content(model="m", contents="p")


def test_slides_switch_to_claude_when_token_is_set(monkeypatch):
    import importlib
    import enhance_slides
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "x")
    try:
        slides = importlib.reload(enhance_slides)
        assert [label for label, _ in slides.gemini_clients] == ["CLAUDE"]
        assert slides.MODEL_CANDIDATES == ["claude-opus-5-5"]
    finally:
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
        importlib.reload(enhance_slides)


def test_previous_briefings_are_reused_but_fallback_text_is_not(tmp_path, monkeypatch):
    import enhance_slides as slides
    good, failed, new = ({"link": link, "title": link} for link in ("a", "b", "c"))
    old = [dict(good, briefing={"background": "real"}), dict(failed, briefing=slides.fallback_briefing(failed))]
    path = tmp_path / "previous_slides.html"
    path.write_text(slides.render_html(old), encoding="utf-8")
    monkeypatch.setenv("RSS_PREVIOUS_SLIDES", str(path))
    assert slides.previous_briefings([good, failed, new]) == {"a": {"background": "real"}}
    monkeypatch.delenv("RSS_PREVIOUS_SLIDES")
    assert slides.previous_briefings([good]) == {}


def test_api_status_is_kept_so_a_bad_token_is_not_retried_every_batch(monkeypatch):
    from gemini_runtime import FailureTracker, safe_error_summary
    run, _ = fake_run(json.dumps({"is_error": True, "api_error_status": 401, "result": "Authentication error"}))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError) as caught:
        cc.ClaudeCodeClient().generate_content("claude-opus-5-5", "prompt")
    assert safe_error_summary(caught.value) == "auth (HTTP 401, RuntimeError)"
    tracker = FailureTracker()
    tracker.record("CLAUDE", "claude-opus-5-5", caught.value)
    assert not tracker.can_try("CLAUDE", "claude-opus-5-5")


def test_claude_marked_audit_lines_still_count_as_decided():
    import restore_checkpoint
    text = "--- Nature ---\n  ✴️✅ One (https://x/1)\n  🤖❌ Two (https://x/2)\n  ✅ Three (https://x/3)\n"
    assert restore_checkpoint.audit_decisions(text) == {"Nature": {"link:https://x/1", "link:https://x/2", "link:https://x/3"}}
