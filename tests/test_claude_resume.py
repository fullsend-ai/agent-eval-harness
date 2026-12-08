"""The claude-code runner's session resume (``execution.steps[].continue_from``):
``--resume <id>`` on the command line, the session id on the RunResult, and
the session directory kept on disk only when ``keep_session`` is set.

Runs against a fake ``claude`` that records its argv and emits a stream-json
session id; ``HOME`` points at a temp dir so session cleanup never touches
the real ``~/.claude``."""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent_eval.agent.claude_code import ClaudeCodeRunner  # noqa: E402
from agent_eval.agent.stream_capture import claude_session_dir_name  # noqa: E402

_FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys
sys.stdin.read()
with open(os.path.join(os.getcwd(), "argv.json"), "w") as f:
    json.dump(sys.argv[1:], f)
for event in (
    {"type": "system", "subtype": "init", "session_id": "sess-123"},
    {"type": "assistant", "session_id": "sess-123", "message": {
        "id": "msg_1", "model": "m", "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 1, "output_tokens": 1}}},
    {"type": "result", "subtype": "success", "session_id": "sess-123",
     "result": "ok", "num_turns": 1, "total_cost_usd": 0.001,
     "usage": {"input_tokens": 1, "output_tokens": 1}},
):
    print(json.dumps(event), flush=True)
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text(_FAKE_CLAUDE)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    ws = tmp_path / "ws"
    ws.mkdir()
    session_dir = home / ".claude" / "projects" / claude_session_dir_name(ws)
    session_dir.mkdir(parents=True)
    (session_dir / "sess-123.jsonl").write_text("{}\n")
    return ws, session_dir


def _execute(ws, **kw):
    runner = ClaudeCodeRunner(log_prefix="t")
    result = runner.execute(target=None, args="hi", workspace=ws, model="m",
                            max_budget_usd=1.0, timeout_s=60, **kw)
    return runner, result, json.loads((ws / "argv.json").read_text())


def test_fresh_run_reports_its_session_and_cleans_up(env):
    ws, session_dir = env
    _, result, argv = _execute(ws)
    assert result.exit_code == 0
    assert result.session_id == "sess-123"
    assert "--resume" not in argv
    assert not session_dir.exists()          # unchanged default: cleaned per run


def test_resume_passes_the_session_id(env):
    ws, _ = env
    _, _, argv = _execute(ws, resume_session_id="sess-abc")
    assert argv[argv.index("--resume") + 1] == "sess-abc"


def test_keep_session_leaves_it_for_the_caller_to_release(env):
    ws, session_dir = env
    runner, _, _ = _execute(ws, keep_session=True)
    assert session_dir.exists()
    runner.cleanup_session(ws)
    assert not session_dir.exists()
