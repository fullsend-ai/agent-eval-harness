"""Tests for agent_eval.events — structured event parser."""

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "skills" / "eval-run" / "scripts"))

from agent_eval.events import (
    parse_stream_events, merge_subagent_transcripts, extract_conversation_text,
    extract_read_calls, extract_tool_trace, _codex_command_read_paths,
)
from conftest import (
    make_assistant, make_result, make_system_init, make_user,
)


def _to_stdout(events):
    """Convert event dicts to JSONL string (what parse_stream_events expects)."""
    return "\n".join(json.dumps(e) for e in events)


# ---------------------------------------------------------------------------
# T003: parse_stream_events basic tests
# ---------------------------------------------------------------------------

class TestParseStreamEvents:
    def test_empty_input(self):
        assert parse_stream_events("") == []
        assert parse_stream_events(None) == []

    def test_non_jsonl_content(self):
        assert parse_stream_events("this is plain text\nnot json at all") == []

    def test_system_init_event(self):
        events = [make_system_init(model="claude-opus-4-6")]
        result = parse_stream_events(_to_stdout(events))
        assert len(result) == 1
        assert result[0]["type"] == "system"
        assert result[0]["subtype"] == "init"
        assert result[0]["model"] == "claude-opus-4-6"
        assert result[0]["timestamp"] is not None

    def test_assistant_text(self):
        events = [make_assistant("msg_001", text="Hello world")]
        result = parse_stream_events(_to_stdout(events))
        assert len(result) == 1
        assert result[0]["type"] == "assistant"
        assert result[0]["text"] == "Hello world"
        assert result[0]["tools"] == []
        assert result[0]["_msg_id"] == "msg_001"

    def test_assistant_with_tool_calls(self):
        events = [
            make_assistant("msg_001", tools=[
                ("Read", "tu_001", {"file_path": "/path/to/file"}),
                ("Bash", "tu_002", {"command": "ls"}),
            ]),
        ]
        result = parse_stream_events(_to_stdout(events))
        assert len(result) == 1
        assert len(result[0]["tools"]) == 2
        assert result[0]["tools"][0]["name"] == "Read"
        assert result[0]["tools"][0]["id"] == "tu_001"
        assert result[0]["tools"][0]["input"]["file_path"] == "/path/to/file"
        assert result[0]["tools"][1]["name"] == "Bash"

    def test_tool_results_from_user_events(self):
        events = [
            make_assistant("msg_001", tools=[("Read", "tu_001", {"file_path": "/f"})]),
            make_user(tool_results=[("tu_001", "file contents here")]),
        ]
        result = parse_stream_events(_to_stdout(events))
        assert len(result) == 2
        assert result[0]["type"] == "assistant"
        assert result[1]["type"] == "tool_result"
        assert result[1]["tool_use_id"] == "tu_001"
        assert result[1]["tool_name"] == "Read"
        assert result[1]["content"] == "file contents here"
        assert result[1]["is_error"] is False

    def test_tool_result_error(self):
        events = [
            make_assistant("msg_001", tools=[("Bash", "tu_001", {"command": "fail"})]),
            make_user(tool_results=[("tu_001", "command failed", True)]),
        ]
        result = parse_stream_events(_to_stdout(events))
        tool_result = result[1]
        assert tool_result["is_error"] is True

    def test_result_event(self):
        events = [make_result(cost_usd=0.25, num_turns=7)]
        result = parse_stream_events(_to_stdout(events))
        assert len(result) == 1
        assert result[0]["type"] == "result"
        assert result[0]["cost_usd"] == 0.25
        assert result[0]["num_turns"] == 7
        assert result[0]["timestamp"] is None

    def test_full_conversation(self):
        events = [
            make_system_init(),
            make_assistant("msg_001", text="Let me read that file."),
            make_assistant("msg_002", tools=[("Read", "tu_001", {"file_path": "/f"})]),
            make_user(tool_results=[("tu_001", "file content")]),
            make_assistant("msg_003", text="Here is the result."),
            make_result(cost_usd=0.10, num_turns=3),
        ]
        result = parse_stream_events(_to_stdout(events))
        types = [e["type"] for e in result]
        assert types == ["system", "assistant", "assistant", "tool_result",
                         "assistant", "result"]

    def test_codex_jsonl_maps_messages_tools_and_result(self):
        events = [
            {"type": "item.completed", "item": {
                "id": "item_0", "type": "agent_message", "text": "Starting"}},
            {"type": "item.completed", "item": {
                "id": "item_1", "type": "command_execution",
                "command": "/bin/bash -lc \"sed -n '1,20p' README.md\"",
                "aggregated_output": "contents", "exit_code": 0,
                "status": "completed"}},
            {"type": "item.completed", "item": {
                "id": "item_2", "type": "agent_message", "text": "Done"}},
            {"type": "turn.completed", "usage": {
                "input_tokens": 10, "cached_input_tokens": 4,
                "output_tokens": 2}},
        ]

        parsed = parse_stream_events(_to_stdout(events))

        assert [event["type"] for event in parsed] == [
            "assistant", "assistant", "tool_result", "assistant", "result"]
        assert parsed[1]["tools"] == [{
            "name": "Bash", "id": "item_1",
            "input": {
                "command": "/bin/bash -lc \"sed -n '1,20p' README.md\"",
                "read_paths": ["README.md"],
            },
        }]
        assert parsed[2]["content"] == "contents"
        assert extract_conversation_text(parsed) == "Starting\n\nDone"
        assert extract_read_calls(parsed) == [{
            "file_path": "README.md", "timestamp": None}]

    def test_codex_turns_fold_into_single_result_event(self):
        events = [
            {"type": "item.completed", "item": {
                "id": "item_0", "type": "agent_message", "text": "One"}},
            {"type": "turn.completed", "usage": {"input_tokens": 5}},
            {"type": "item.completed", "item": {
                "id": "item_1", "type": "agent_message", "text": "Two"}},
            {"type": "turn.completed", "usage": {"input_tokens": 7}},
        ]

        parsed = parse_stream_events(_to_stdout(events))

        assert [event["type"] for event in parsed] == [
            "assistant", "assistant", "result"]
        assert parsed[-1]["num_turns"] == 2
        assert parsed[-1]["cost_usd"] is None

    def test_codex_read_paths_skip_redirections_and_substitutions(self):
        assert _codex_command_read_paths(
            "cat notes.md 2>/dev/null") == ["notes.md"]
        assert _codex_command_read_paths(
            "cat notes.md > copy.md") == ["notes.md"]
        assert _codex_command_read_paths("head -n5 a.md 2>&1") == ["a.md"]
        assert _codex_command_read_paths("cat $(find . -name '*.md')") == []
        assert _codex_command_read_paths("cat `ls docs`") == []
        assert _codex_command_read_paths("cat <(sort a.md)") == []
        assert _codex_command_read_paths("cat a.md &") == []

    def test_codex_item_variants_map_to_flat_schema(self):
        events = [
            {"type": "item.completed", "item": {
                "id": "r1", "type": "reasoning", "text": "thinking hard"}},
            {"type": "item.completed", "item": {
                "id": "m1", "type": "mcp_tool_call", "server": "jira",
                "tool": "create_issue", "arguments": {"summary": "s"},
                "result": "OCPBUGS-1"}},
            {"type": "item.completed", "item": {
                "id": "c1", "type": "collab_tool_call", "tool": "ask",
                "prompt": "which?", "status": "failed", "message": "no reply"}},
            {"type": "item.completed", "item": {
                "id": "w1", "type": "web_search", "query": "harbor docs",
                "result": "top hit"}},
            {"type": "item.completed", "item": {
                "id": "f1", "type": "file_change",
                "changes": [{"path": "a.py", "kind": "update"}],
                "status": "completed"}},
        ]

        parsed = parse_stream_events(_to_stdout(events))

        assert [e["type"] for e in parsed] == [
            "assistant",                    # reasoning
            "assistant", "tool_result",     # mcp
            "assistant", "tool_result",     # collab
            "assistant", "tool_result",     # web_search
            "assistant", "tool_result",     # file_change
        ]
        assert parsed[0]["thinking"] == "thinking hard"
        assert parsed[1]["tools"][0]["name"] == "mcp__jira__create_issue"
        assert parsed[2]["content"] == "OCPBUGS-1"
        assert parsed[2]["is_error"] is False
        assert parsed[3]["tools"][0]["name"] == "ask"
        assert parsed[4]["is_error"] is True
        assert parsed[5]["tools"][0]["name"] == "WebSearch"
        assert parsed[5]["tools"][0]["input"] == {"query": "harbor docs"}
        assert parsed[7]["tools"][0]["name"] == "Edit"
        assert parsed[7]["tools"][0]["input"]["file_path"] == "a.py"
        assert parsed[8]["is_error"] is False

    def test_codex_read_paths_reject_unspaced_operators(self):
        # shlex does not split on unquoted operators without whitespace, so
        # these arrive as single tokens; substring detection must bail.
        assert _codex_command_read_paths("cat docs/api.md|head -20") == []
        assert _codex_command_read_paths("cat secret.txt;touch pwned") == []
        assert _codex_command_read_paths("cat a.md&&cat b.md") == []
        # Fused redirections are stripped before the operator scan, so the
        # ampersand in 2>&1 must not trigger the bail.
        assert _codex_command_read_paths("head -n5 a.md 2>&1") == ["a.md"]

    def test_timestamps_preserved(self):
        events = [make_assistant("msg_001", text="test")]
        result = parse_stream_events(_to_stdout(events))
        assert result[0]["timestamp"] == "2026-04-14T20:00:00.000Z"

    def test_subagent_events_in_stream(self):
        events = [
            make_assistant("msg_001", text="Delegating to agent.",
                           tools=[("Agent", "tu_agent", {"prompt": "do stuff"})]),
            make_assistant("msg_sub_001", parent_tool_use_id="tu_agent",
                           text="Working on it...",
                           tools=[("Read", "tu_sub_001", {"file_path": "/sub"})]),
        ]
        # Add agent_id to the raw event (conftest doesn't set it)
        raw = json.loads(json.dumps(events[1]))
        raw["agent_id"] = "agent-001"
        stdout = json.dumps(events[0]) + "\n" + json.dumps(raw)

        result = parse_stream_events(stdout)
        assert len(result) == 2
        sub_event = result[1]
        assert sub_event["parent_tool_use_id"] == "tu_agent"
        assert sub_event["agent_id"] == "agent-001"
        assert sub_event["text"] == "Working on it..."
        assert sub_event["tools"][0]["name"] == "Read"


# ---------------------------------------------------------------------------
# T003a: tool input capping
# ---------------------------------------------------------------------------

class TestToolInputCapping:
    def test_small_input_not_truncated(self):
        events = [
            make_assistant("msg_001", tools=[
                ("Write", "tu_001", {"file_path": "/f", "content": "short"}),
            ]),
        ]
        result = parse_stream_events(_to_stdout(events), result_cap=100)
        tool = result[0]["tools"][0]
        assert tool["input"]["content"] == "short"
        assert "_truncated" not in tool["input"]

    def test_large_input_truncated(self):
        large_content = "x" * 200
        events = [
            make_assistant("msg_001", tools=[
                ("Write", "tu_001", {"file_path": "/f", "content": large_content}),
            ]),
        ]
        result = parse_stream_events(_to_stdout(events), result_cap=50)
        tool = result[0]["tools"][0]
        assert tool["input"]["content"] == "x" * 50 + "[truncated]"
        assert tool["input"]["_truncated"]["content"]["truncated"] is True
        assert tool["input"]["_truncated"]["content"]["original_length"] == 200

    def test_tool_result_content_truncated(self):
        large_result = "y" * 200
        events = [
            make_assistant("msg_001", tools=[("Read", "tu_001", {})]),
            make_user(tool_results=[("tu_001", large_result)]),
        ]
        result = parse_stream_events(_to_stdout(events), result_cap=50)
        tr = result[1]
        assert tr["content"] == "y" * 50 + "[truncated]"
        assert tr["truncated"] is True
        assert tr["original_length"] == 200

    def test_result_cap_default(self):
        content = "z" * 50001
        events = [
            make_assistant("msg_001", tools=[("Read", "tu_001", {})]),
            make_user(tool_results=[("tu_001", content)]),
        ]
        result = parse_stream_events(_to_stdout(events))
        tr = result[1]
        assert tr["truncated"] is True
        assert tr["original_length"] == 50001
        assert tr["content"].endswith("[truncated]")
        assert len(tr["content"]) == 50000 + len("[truncated]")


# ---------------------------------------------------------------------------
# T015-T017, T020-T027: subagent and edge case tests
# (placed here since they all test the events module)
# ---------------------------------------------------------------------------

class TestSubagentEvents:
    def test_subagent_tagging_in_stream(self):
        """T015: events with parent_tool_use_id carry both tags."""
        raw_event = {
            "type": "assistant",
            "parent_tool_use_id": "tu_agent_001",
            "agent_id": "agent-001",
            "message": {
                "id": "msg_sub_001",
                "role": "assistant",
                "model": "claude-sonnet-4-5",
                "content": [{"type": "text", "text": "working"}],
                "usage": {"input_tokens": 10, "output_tokens": 5,
                           "cache_read_input_tokens": 0,
                           "cache_creation_input_tokens": 0},
            },
            "timestamp": "2026-04-14T20:00:02.000Z",
        }
        result = parse_stream_events(json.dumps(raw_event))
        assert len(result) == 1
        assert result[0]["parent_tool_use_id"] == "tu_agent_001"
        assert result[0]["agent_id"] == "agent-001"

    def test_transcript_merging(self, tmp_path):
        """T016: subagent transcripts merged with agent_id, deduplicated."""
        events = [
            make_assistant("msg_001", text="root message"),
        ]
        parsed = parse_stream_events(_to_stdout(events))

        # Write transcript with 2 messages, one overlapping
        subdir = tmp_path / "subagents"
        subdir.mkdir()
        transcript = [
            {"message": {"id": "msg_new_001", "role": "assistant",
                         "content": [{"type": "text", "text": "new work"}]},
             "timestamp": "2026-04-14T20:00:03.000Z"},
            {"message": {"id": "msg_new_002", "role": "assistant",
                         "content": [{"type": "text", "text": "more work"}]},
             "timestamp": "2026-04-14T20:00:04.000Z"},
        ]
        (subdir / "agent-sub1.jsonl").write_text(
            "\n".join(json.dumps(e) for e in transcript))

        merged = merge_subagent_transcripts(parsed, str(subdir))
        sub_events = [e for e in merged if e.get("agent_id")]
        assert len(sub_events) == 2
        assert all(e["agent_id"] == "agent-sub1" for e in sub_events)

    def test_transcript_dedup(self, tmp_path):
        """T016/T024: already-streamed events not duplicated."""
        events = [
            make_assistant("msg_sub_001", parent_tool_use_id="tu_agent",
                           text="streamed"),
        ]
        parsed = parse_stream_events(_to_stdout(events))

        subdir = tmp_path / "subagents"
        subdir.mkdir()
        transcript = [
            {"message": {"id": "msg_sub_001", "role": "assistant",
                         "content": [{"type": "text", "text": "streamed"}]},
             "timestamp": "2026-04-14T20:00:01.000Z"},
            {"message": {"id": "msg_sub_002", "role": "assistant",
                         "content": [{"type": "text", "text": "new"}]},
             "timestamp": "2026-04-14T20:00:02.000Z"},
        ]
        (subdir / "agent-sub1.jsonl").write_text(
            "\n".join(json.dumps(e) for e in transcript))

        merged = merge_subagent_transcripts(parsed, str(subdir))
        assert len(merged) == 2  # original + 1 new (msg_sub_002)

    def test_merge_preserves_result_event_at_end(self, tmp_path):
        """Result events (timestamp=None) stay at end after merge."""
        events = [
            make_system_init(),
            make_assistant("msg_001", text="root"),
            make_result(cost_usd=0.10),
        ]
        parsed = parse_stream_events(_to_stdout(events))
        assert parsed[-1]["type"] == "result"

        subdir = tmp_path / "subagents"
        subdir.mkdir()
        transcript = [
            {"message": {"id": "msg_new", "role": "assistant",
                         "content": [{"type": "text", "text": "sub work"}]},
             "timestamp": "2026-04-14T20:00:05.000Z"},
        ]
        (subdir / "agent-sub1.jsonl").write_text(
            "\n".join(json.dumps(e) for e in transcript))

        merged = merge_subagent_transcripts(parsed, str(subdir))
        assert merged[-1]["type"] == "result"

    def test_root_only_filtering(self):
        """T017: filtering by not parent_tool_use_id yields only root events."""
        raw_events = [
            make_assistant("msg_001", text="root"),
        ]
        raw_sub = {
            "type": "assistant",
            "parent_tool_use_id": "tu_agent",
            "agent_id": "agent-001",
            "message": {
                "id": "msg_sub", "role": "assistant",
                "model": "claude-sonnet-4-5",
                "content": [{"type": "text", "text": "sub"}],
                "usage": {"input_tokens": 10, "output_tokens": 5,
                           "cache_read_input_tokens": 0,
                           "cache_creation_input_tokens": 0},
            },
            "timestamp": "2026-04-14T20:00:01.000Z",
        }
        stdout = _to_stdout(raw_events) + "\n" + json.dumps(raw_sub)
        parsed = parse_stream_events(stdout)
        root_only = [e for e in parsed if not e.get("parent_tool_use_id")]
        assert len(root_only) == 1
        assert root_only[0]["text"] == "root"


class TestToolTraceSubagentAttribution:
    """extract_tool_trace marks subagent calls via parent_tool_use_id or agent_id."""

    def _events(self):
        return [
            {"type": "assistant", "text": "", "timestamp": "t1",
             "tools": [{"name": "Read", "input": {"file_path": "root.md"}}]},
            # Sidechain transcript event: agent_id only, no parent_tool_use_id
            {"type": "assistant", "text": "", "timestamp": "t2",
             "agent_id": "agent-abc",
             "tools": [{"name": "Bash", "input": {"command": "ls"}}]},
            {"type": "assistant", "text": "", "timestamp": "t3",
             "parent_tool_use_id": "tu_agent",
             "tools": [{"name": "Grep", "input": {"pattern": "foo"}}]},
        ]

    def test_agent_id_only_events_marked_subagent(self):
        trace = extract_tool_trace(self._events())
        assert trace.splitlines() == [
            "1. Read: root.md",
            "  [subagent] 2. Bash: ls",
            "  [subagent] 3. Grep: foo",
        ]

    def test_include_subagents_false_drops_agent_id_events(self):
        trace = extract_tool_trace(self._events(), include_subagents=False)
        assert trace.splitlines() == ["1. Read: root.md"]

    def test_merged_transcript_calls_marked_subagent(self, tmp_path):
        events = [
            make_assistant("msg_001", tools=[
                ("Agent", "tu_agent", {"description": "do wave"})]),
        ]
        parsed = parse_stream_events(_to_stdout(events))

        subdir = tmp_path / "subagents"
        subdir.mkdir()
        transcript = [
            {"message": {"id": "msg_sub_001", "role": "assistant",
                         "content": [{"type": "tool_use", "id": "tu_w",
                                      "name": "Write",
                                      "input": {"file_path": "out.md"}}]},
             "timestamp": "2099-01-01T00:00:00.000Z"},
        ]
        (subdir / "agent-sub1.jsonl").write_text(
            "\n".join(json.dumps(e) for e in transcript))

        merged = merge_subagent_transcripts(parsed, str(subdir))
        assert extract_tool_trace(merged).splitlines() == [
            '1. Agent: "do wave"',
            "  [subagent] 2. Write: out.md",
        ]


class TestSubagentFilterAfterMerge:
    """Root-only filters in text/read extraction drop merged agent_id-only events."""

    def _merged(self, tmp_path):
        events = [
            make_assistant("msg_001", text="root text", tools=[
                ("Read", "tu_root", {"file_path": "root.md"}),
                ("Agent", "tu_agent", {"description": "do wave"})]),
        ]
        parsed = parse_stream_events(_to_stdout(events))

        subdir = tmp_path / "subagents"
        subdir.mkdir()
        transcript = [
            {"message": {"id": "msg_sub_001", "role": "assistant",
                         "content": [
                             {"type": "text", "text": "sub text"},
                             {"type": "tool_use", "id": "tu_sub",
                              "name": "Read",
                              "input": {"file_path": "sub.md"}}]},
             "timestamp": "2099-01-01T00:00:00.000Z"},
        ]
        (subdir / "agent-sub1.jsonl").write_text(
            "\n".join(json.dumps(e) for e in transcript))
        merged = merge_subagent_transcripts(parsed, str(subdir))
        # Precondition: the merged event is agent_id-only.
        sub = [e for e in merged if e.get("agent_id")]
        assert sub and not any(e.get("parent_tool_use_id") for e in sub)
        return merged

    def test_conversation_text_excludes_merged_subagent(self, tmp_path):
        text = extract_conversation_text(self._merged(tmp_path))
        assert "root text" in text
        assert "sub text" not in text

    def test_read_calls_exclude_merged_subagent_when_disabled(self, tmp_path):
        merged = self._merged(tmp_path)
        root_only = extract_read_calls(merged, include_subagents=False)
        assert [r["file_path"] for r in root_only] == ["root.md"]

    def test_read_calls_include_merged_subagent_by_default(self, tmp_path):
        reads = extract_read_calls(self._merged(tmp_path))
        assert sorted(r["file_path"] for r in reads) == ["root.md", "sub.md"]


# ---------------------------------------------------------------------------
# T004-T005: US1 integration tests (collect.py and load_case_record)
# ---------------------------------------------------------------------------

class TestEventsJsonGeneration:
    """T004: verify collect.py writes events.json from stdout.log."""

    def test_events_json_written(self, tmp_path):
        events = [
            make_system_init(),
            make_assistant("msg_001", text="Hello",
                           tools=[("Read", "tu_001", {"file_path": "/f"})]),
            make_user(tool_results=[("tu_001", "content")]),
            make_result(cost_usd=0.10),
        ]
        # In case mode, execute.py writes stdout.log to the output dir,
        # not the workspace case dir.
        case_dir = tmp_path / "workspace" / "cases" / "case_dir"
        case_dir.mkdir(parents=True)

        output_dir = tmp_path / "output" / "cases" / "case_dir"
        output_dir.mkdir(parents=True)
        (output_dir / "stdout.log").write_text(_to_stdout(events))

        from collect import _generate_events_json
        from agent_eval.config import EvalConfig

        config = EvalConfig()
        config.traces.events = True
        _generate_events_json(case_dir, output_dir, config)

        events_json = output_dir / "events.json"
        assert events_json.exists()
        loaded = json.loads(events_json.read_text())
        types = [e["type"] for e in loaded]
        assert "system" in types
        assert "assistant" in types
        assert "tool_result" in types
        assert "result" in types

    def test_events_json_fallback_to_workspace(self, tmp_path):
        """stdout.log in workspace case_dir is used when not in output_dir."""
        events = [make_assistant("msg_001", text="Fallback test")]
        case_dir = tmp_path / "workspace" / "cases" / "case_dir"
        case_dir.mkdir(parents=True)
        (case_dir / "stdout.log").write_text(_to_stdout(events))

        output_dir = tmp_path / "output" / "cases" / "case_dir"
        output_dir.mkdir(parents=True)

        from collect import _generate_events_json
        from agent_eval.config import EvalConfig

        config = EvalConfig()
        config.traces.events = True
        _generate_events_json(case_dir, output_dir, config)

        events_json = output_dir / "events.json"
        assert events_json.exists()
        loaded = json.loads(events_json.read_text())
        assert len(loaded) > 0
        assert any(e.get("text") == "Fallback test" for e in loaded)

    def test_events_json_not_written_when_disabled(self, tmp_path):
        """T023: traces.events=false means no events.json and record["events"]=[]."""
        events = [make_assistant("msg_001", text="Hello")]
        stdout_path = tmp_path / "case_dir" / "stdout.log"
        stdout_path.parent.mkdir(parents=True)
        stdout_path.write_text(_to_stdout(events))

        output_dir = tmp_path / "output"
        output_dir.mkdir(parents=True)

        from collect import _generate_events_json
        from agent_eval.config import EvalConfig

        config = EvalConfig()
        config.traces.events = True
        _generate_events_json(stdout_path.parent, output_dir, config)
        assert (output_dir / "events.json").exists()

        # Now verify that the caller gate (traces.events) controls this
        output_dir2 = tmp_path / "output2"
        output_dir2.mkdir(parents=True)
        config2 = EvalConfig()
        config2.traces.events = False
        # _generate_events_json still writes if called, but the caller
        # in _collect_per_case guards with `if config.traces.events:`
        # Verify load_case_record returns [] when no events.json exists
        from score import load_case_record
        record = load_case_record(output_dir2, config2)
        assert record["events"] == []


class TestLoadCaseRecord:
    """T005: verify load_case_record loads events from events.json."""

    def test_events_loaded(self, tmp_path):
        case_dir = tmp_path / "cases" / "test-case"
        case_dir.mkdir(parents=True)

        events = [
            {"type": "assistant", "text": "hello", "tools": [],
             "timestamp": "2026-04-14T20:00:00.000Z"},
        ]
        (case_dir / "events.json").write_text(json.dumps(events))

        from score import load_case_record
        from agent_eval.config import EvalConfig

        config = EvalConfig()
        record = load_case_record(case_dir, config)
        assert record["events"] == events
        assert "stdout" not in record

    def test_malformed_events_json(self, tmp_path):
        """T026: malformed events.json returns [] with warning."""
        case_dir = tmp_path / "cases" / "test-case"
        case_dir.mkdir(parents=True)
        (case_dir / "events.json").write_text("not valid json{{{")

        from score import load_case_record
        from agent_eval.config import EvalConfig

        config = EvalConfig()
        record = load_case_record(case_dir, config)
        assert record["events"] == []

    def test_missing_events_json(self, tmp_path):
        """T023: no events.json → record["events"] is []."""
        case_dir = tmp_path / "cases" / "test-case"
        case_dir.mkdir(parents=True)

        from score import load_case_record
        from agent_eval.config import EvalConfig

        config = EvalConfig()
        record = load_case_record(case_dir, config)
        assert record["events"] == []


# ---------------------------------------------------------------------------
# T010: {{ conversation }} rendering
# ---------------------------------------------------------------------------

class TestConversationRendering:
    """T010: verify {{ conversation }} renders root-only assistant text."""

    def test_conversation_variable(self):
        events = [
            {"type": "system", "subtype": "init", "model": "claude-opus-4-6",
             "timestamp": "2026-04-14T20:00:00.000Z"},
            {"type": "assistant", "text": "Let me check that file.",
             "tools": [{"name": "Read", "id": "tu_001",
                        "input": {"file_path": "/f"}}],
             "timestamp": "2026-04-14T20:00:01.000Z"},
            {"type": "assistant", "text": "Subagent working...",
             "tools": [], "parent_tool_use_id": "tu_agent",
             "agent_id": "agent-001",
             "timestamp": "2026-04-14T20:00:02.000Z"},
            {"type": "assistant", "text": "Here is the result.",
             "tools": [],
             "timestamp": "2026-04-14T20:00:03.000Z"},
        ]

        rendered = extract_conversation_text(events)
        assert "Let me check that file." in rendered
        assert "Here is the result." in rendered
        assert "Subagent working..." not in rendered

    def test_conversation_empty_when_no_text(self):
        events = [
            {"type": "assistant", "text": "",
             "tools": [{"name": "Read", "id": "tu_001", "input": {}}],
             "timestamp": "2026-04-14T20:00:01.000Z"},
        ]
        assert extract_conversation_text(events) == ""


class TestThinkingPreservation:
    """Extended-thinking (chain-of-thought) blocks must survive parsing and,
    via extract_conversation_text(include_thinking=True), reach the
    reasoning-quality judge through {{ reasoning }}. Without
    this the judge grades only terse inter-tool narration (e.g. "DONE RFE-017").
    The plain {{ conversation }} (include_thinking=False) stays visible-text-only
    so judges that grade output (e.g. safety) don't see private CoT."""

    def test_parse_stream_preserves_thinking(self):
        """Main-stream assistant events keep thinking alongside text/tools."""
        raw = {
            "type": "assistant",
            "message": {
                "id": "msg_t1",
                "role": "assistant",
                "content": [
                    {"type": "thinking",
                     "thinking": "Let me weigh the rubric criteria.",
                     "signature": "sig"},
                    {"type": "text", "text": "DONE RFE-017"},
                    {"type": "tool_use", "name": "Write", "id": "tu_1",
                     "input": {"file_path": "/f"}},
                ],
            },
            "timestamp": "2026-04-14T20:00:01.000Z",
        }
        events = parse_stream_events(json.dumps(raw))
        assert len(events) == 1
        assert events[0]["thinking"] == "Let me weigh the rubric criteria."
        assert events[0]["text"] == "DONE RFE-017"
        assert events[0]["tools"][0]["name"] == "Write"

    def test_parse_stream_no_thinking_key_when_absent(self):
        """Events without thinking blocks omit the key (backward compatible)."""
        raw = {
            "type": "assistant",
            "message": {"id": "msg_t2", "role": "assistant",
                        "content": [{"type": "text", "text": "hi"}]},
            "timestamp": "2026-04-14T20:00:01.000Z",
        }
        events = parse_stream_events(json.dumps(raw))
        assert "thinking" not in events[0]

    def test_parse_null_thinking_does_not_crash(self):
        """A null/non-string thinking value (non-Anthropic provider) is skipped,
        not fatal — otherwise the whole stream parse would abort."""
        raw = {
            "type": "assistant",
            "message": {"id": "msg_n", "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": None},
                            {"type": "text", "text": "ok"},
                        ]},
            "timestamp": "2026-04-14T20:00:01.000Z",
        }
        events = parse_stream_events(json.dumps(raw))  # must not raise
        assert events[0]["text"] == "ok"
        assert "thinking" not in events[0]

    def test_redacted_thinking_marker(self):
        """redacted_thinking contributes a marker so a redacted turn isn't
        mistaken for absence of reasoning."""
        raw = {
            "type": "assistant",
            "message": {"id": "msg_r", "role": "assistant",
                        "content": [
                            {"type": "redacted_thinking", "data": "enc"},
                            {"type": "tool_use", "name": "Read", "id": "tu_r",
                             "input": {}},
                        ]},
            "timestamp": "2026-04-14T20:00:01.000Z",
        }
        events = parse_stream_events(json.dumps(raw))
        assert events[0]["thinking"] == "[redacted thinking]"
        assert "[redacted thinking]" in extract_conversation_text(
            events, include_thinking=True)

    def test_multiple_thinking_blocks_separated(self):
        """Multiple thinking blocks in one message keep their boundaries."""
        raw = {
            "type": "assistant",
            "message": {"id": "msg_m", "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "first"},
                            {"type": "thinking", "thinking": "second"},
                        ]},
            "timestamp": "2026-04-14T20:00:01.000Z",
        }
        events = parse_stream_events(json.dumps(raw))
        assert events[0]["thinking"] == "first\nsecond"

    def test_merge_subagent_preserves_thinking(self, tmp_path):
        """Subagent transcripts (the reasoning_quality source) keep thinking."""
        subdir = tmp_path / "subagents"
        subdir.mkdir()
        transcript = [
            {"message": {"id": "msg_s1", "role": "assistant",
                         "content": [
                             {"type": "thinking",
                              "thinking": "Deliberating S/M/L sizing."},
                             {"type": "text", "text": "sized M"},
                         ]},
             "timestamp": "2026-04-14T20:00:01.000Z"},
        ]
        (subdir / "agent-sub1.jsonl").write_text(
            "\n".join(json.dumps(e) for e in transcript))
        merged = merge_subagent_transcripts([], str(subdir))
        assert len(merged) == 1
        assert merged[0]["thinking"] == "Deliberating S/M/L sizing."
        assert merged[0]["agent_id"] == "agent-sub1"

    def test_merge_backfills_thinking_on_dedup(self, tmp_path):
        """Case mode: a thinking-less stdout copy seen first gets its CoT
        backfilled from the transcript copy rather than dropped."""
        stream = {
            "type": "assistant",
            "parent_tool_use_id": "tu_agent",
            "agent_id": "agent-sub1",
            "message": {"id": "msg_dup", "role": "assistant",
                        "content": [{"type": "tool_use", "name": "Read",
                                     "id": "tu_x", "input": {"file_path": "/f"}}]},
            "timestamp": "2026-04-14T20:00:01.000Z",
        }
        seed = parse_stream_events(json.dumps(stream))
        assert "thinking" not in seed[0]

        subdir = tmp_path / "subagents"
        subdir.mkdir()
        transcript = [
            {"message": {"id": "msg_dup", "role": "assistant",
                         "content": [
                             {"type": "thinking", "thinking": "the real CoT"},
                             {"type": "tool_use", "name": "Read", "id": "tu_x",
                              "input": {"file_path": "/f"}},
                         ]},
             "timestamp": "2026-04-14T20:00:01.000Z"},
        ]
        (subdir / "agent-sub1.jsonl").write_text(
            "\n".join(json.dumps(e) for e in transcript))
        merged = merge_subagent_transcripts(seed, str(subdir))
        dup = [e for e in merged if e.get("_msg_id") == "msg_dup"]
        assert len(dup) == 1  # deduped, not duplicated
        assert dup[0]["thinking"] == "the real CoT"

    def test_conversation_default_excludes_thinking(self):
        """Default extract stays visible-text-only (safety judge / baseline safe)."""
        events = [
            {"type": "assistant", "thinking": "private cot", "text": "visible",
             "tools": [], "timestamp": "2026-04-14T20:00:01.000Z"},
        ]
        rendered = extract_conversation_text(events)  # include_thinking=False
        assert rendered == "visible"
        assert "private cot" not in rendered
        assert "[thinking]" not in rendered

    def test_conversation_includes_thinking_before_text(self):
        """include_thinking emits thinking (labeled) before visible text."""
        events = [
            {"type": "assistant",
             "thinking": "Deliberating S/M/L sizing.",
             "text": "sized M", "tools": [],
             "timestamp": "2026-04-14T20:00:01.000Z"},
        ]
        rendered = extract_conversation_text(events, include_thinking=True)
        assert "[thinking]" in rendered
        assert "Deliberating S/M/L sizing." in rendered
        assert rendered.index("Deliberating") < rendered.index("sized M")

    def test_conversation_thinking_only(self):
        """A turn with only thinking (no visible text) still contributes."""
        events = [
            {"type": "assistant", "thinking": "pure reasoning", "text": "",
             "tools": [], "timestamp": "2026-04-14T20:00:01.000Z"},
        ]
        assert "pure reasoning" in extract_conversation_text(
            events, include_thinking=True)

    def test_conversation_skips_subagent_thinking(self):
        """Subagent-embedded events (parent_tool_use_id) remain filtered even
        with include_thinking."""
        events = [
            {"type": "assistant", "thinking": "sub cot", "text": "sub text",
             "tools": [], "parent_tool_use_id": "tu_agent",
             "agent_id": "agent-001",
             "timestamp": "2026-04-14T20:00:01.000Z"},
        ]
        assert extract_conversation_text(events, include_thinking=True) == ""

    def test_conversation_thinking_capped(self):
        """Reasoning-inclusive conversation is capped so a verbose run can't
        overflow the judge prompt."""
        from agent_eval.events import CONVERSATION_THINKING_CAP
        big = "x" * (CONVERSATION_THINKING_CAP + 5000)
        events = [
            {"type": "assistant", "thinking": big, "text": "", "tools": [],
             "timestamp": "2026-04-14T20:00:01.000Z"},
        ]
        rendered = extract_conversation_text(events, include_thinking=True)
        assert rendered.endswith("[conversation truncated]")
        assert len(rendered) <= CONVERSATION_THINKING_CAP + len(
            "\n\n[conversation truncated]")



# ---------------------------------------------------------------------------
# T014: process quality judge pattern
# ---------------------------------------------------------------------------

class TestProcessQualityPattern:
    """T014: verify iterating events gives correct tool call sequence."""

    def test_tool_call_sequence(self):
        events = [
            make_system_init(),
            make_assistant("msg_001", tools=[
                ("Read", "tu_001", {"file_path": "/f"}),
            ]),
            make_user(tool_results=[("tu_001", "content")]),
            make_assistant("msg_002", tools=[
                ("Write", "tu_002", {"file_path": "/g", "content": "x"}),
            ]),
        ]
        parsed = parse_stream_events(_to_stdout(events))
        tool_sequence = []
        for event in parsed:
            if event["type"] == "assistant":
                for tool in event.get("tools", []):
                    tool_sequence.append(tool["name"])
        assert tool_sequence == ["Read", "Write"]


class TestEdgeCases:
    def test_empty_stdout(self):
        """T020: empty/missing stdout returns []."""
        assert parse_stream_events("") == []

    def test_non_jsonl_content(self):
        """T021: plain text lines skipped."""
        assert parse_stream_events("not json\nalso not json\n") == []

    def test_tool_result_exceeding_cap(self):
        """T022: tool result truncated with marker and metadata."""
        large = "a" * 60000
        events = [
            make_assistant("msg_001", tools=[("Read", "tu_001", {})]),
            make_user(tool_results=[("tu_001", large)]),
        ]
        result = parse_stream_events(_to_stdout(events), result_cap=50000)
        tr = result[1]
        assert tr["content"].endswith("[truncated]")
        assert tr["truncated"] is True
        assert tr["original_length"] == 60000

    def test_subagent_dedup(self, tmp_path):
        """T024: events in both stdout and transcript not double-counted."""
        events = [
            make_assistant("msg_sub_001", parent_tool_use_id="tu_agent",
                           text="I'm in both"),
        ]
        parsed = parse_stream_events(_to_stdout(events))

        subdir = tmp_path / "subagents"
        subdir.mkdir()
        (subdir / "agent-sub.jsonl").write_text(json.dumps({
            "message": {"id": "msg_sub_001", "role": "assistant",
                        "content": [{"type": "text", "text": "I'm in both"}]},
            "timestamp": "2026-04-14T20:00:01.000Z",
        }))

        merged = merge_subagent_transcripts(parsed, str(subdir))
        assert len(merged) == 1

    def test_non_utf8_content(self):
        """T025: binary content replaced with placeholder."""
        from agent_eval.events import _sanitize_text
        result = _sanitize_text(b"\x80\x81\x82\xff\xfe")
        assert result == "(binary content, 5 bytes)"

    def test_sanitize_valid_utf8(self):
        from agent_eval.events import _sanitize_text
        assert _sanitize_text("hello") == "hello"
        assert _sanitize_text(b"hello") == "hello"

    def test_benchmark_parse_linear_scaling(self):
        """T027: parsing scales ~linearly (not O(n^2)) with input size.

        Compares *per-line* parse cost between two adequately-sized inputs,
        taking the best of several iterations to damp scheduler/GC jitter.

        A sub-millisecond baseline (e.g. 10 lines ~= 50us) is deliberately
        avoided: dividing by such a tiny number makes the ratio dominated by
        timer noise, which is flaky under CI load. Linear parsing keeps the
        per-line cost roughly constant (ratio ~1); an O(n^2) regression would
        scale per-line cost ~10x between these sizes, which the 4x bound catches.
        """
        import time

        def make_stdout(n_lines):
            events = []
            for i in range(n_lines):
                events.append(make_assistant(
                    f"msg_{i}", text=f"message {i}",
                    tools=[("Read", f"tu_{i}", {"file_path": f"/f{i}"})]))
                events.append(make_user(tool_results=[(f"tu_{i}", f"content {i}")]))
            return _to_stdout(events)

        def best_per_line(n_lines, iterations=5):
            stdout = make_stdout(n_lines)
            parse_stream_events(stdout)  # warm up caches/imports
            best = float("inf")
            for _ in range(iterations):
                start = time.perf_counter()
                parse_stream_events(stdout)
                best = min(best, time.perf_counter() - start)
            return best / n_lines

        small = best_per_line(100)
        large = best_per_line(1000)
        ratio = large / small if small > 0 else 1.0
        assert ratio < 4.0, (
            f"Parsing appears super-linear: per-line 100 lines={small * 1e6:.2f}us, "
            f"1000 lines={large * 1e6:.2f}us, ratio={ratio:.2f}")

    def test_mixed_valid_and_invalid_lines(self):
        """Lines that aren't valid JSON are silently skipped."""
        stdout = "garbage\n" + json.dumps(make_system_init()) + "\nmore garbage\n"
        result = parse_stream_events(stdout)
        assert len(result) == 1
        assert result[0]["type"] == "system"


class TestCursorStreamEvents:
    """Cursor Agent emits type=tool_call with *ToolCall payloads."""

    def test_started_tool_calls_are_ignored(self):
        stdout = json.dumps({
            "type": "tool_call",
            "subtype": "started",
            "call_id": "call_1",
            "tool_call": {
                "readToolCall": {
                    "args": {"path": "/repo/AGENTS.md"},
                },
            },
        })
        assert parse_stream_events(stdout) == []

    def test_session_id_does_not_reclassify_claude_events_as_cursor(self):
        first = make_assistant("m1", text="first")
        second = make_assistant("m2", text="second")
        first["session_id"] = second["session_id"] = "claude-session"
        result = {
            "type": "result",
            "session_id": "claude-session",
            "result": "final",
            "total_cost_usd": 0.1,
            "num_turns": 2,
        }

        parsed = parse_stream_events(_to_stdout([first, second, result]))

        assert extract_conversation_text(parsed) == "first\n\nsecond"

    def test_read_tool_call_maps_path_to_file_path(self):
        stdout = json.dumps({
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "call_read",
            "timestamp_ms": 1787797579959,
            "tool_call": {
                "readToolCall": {
                    "args": {"path": "/repo/ai-docs/ARCHITECTURE.md"},
                    "result": {"success": {"path": "/repo/ai-docs/ARCHITECTURE.md"}},
                },
                "toolCallId": "call_read",
            },
        })
        events = parse_stream_events(stdout)
        assert [e["type"] for e in events] == ["assistant", "tool_result"]
        tool = events[0]["tools"][0]
        assert tool["name"] == "Read"
        assert tool["id"] == "call_read"
        assert tool["input"]["file_path"] == "/repo/ai-docs/ARCHITECTURE.md"
        assert events[0]["timestamp"] == 1787797579959
        reads = extract_read_calls(events)
        assert [r["file_path"] for r in reads] == ["/repo/ai-docs/ARCHITECTURE.md"]

    def test_grep_completed_counts_matched_files(self):
        stdout = json.dumps({
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "call_grep",
            "tool_call": {
                "grepToolCall": {
                    "args": {
                        "pattern": "cache",
                        "path": "/repo",
                    },
                    "result": {
                        "success": {
                            "path": "/repo",
                            "outputMode": "files_with_matches",
                            "workspaceResults": {
                                "/repo": {
                                    "files": {
                                        "files": [
                                            "./ai-docs/ARCHITECTURE.md",
                                            "./REVIEW.md",
                                        ],
                                    },
                                },
                            },
                        },
                    },
                },
            },
        })
        events = parse_stream_events(stdout)
        tool = events[0]["tools"][0]
        assert tool["name"] == "Grep"
        assert tool["input"]["read_paths"] == [
            "ai-docs/ARCHITECTURE.md",
            "REVIEW.md",
        ]
        reads = extract_read_calls(events)
        assert "ai-docs/ARCHITECTURE.md" in [r["file_path"] for r in reads]
        assert "REVIEW.md" in [r["file_path"] for r in reads]

    def test_grep_content_mode_uses_match_file_field(self):
        stdout = json.dumps({
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "call_grep_content",
            "tool_call": {
                "grepToolCall": {
                    "args": {"pattern": "label", "path": "/repo/ai-docs"},
                    "result": {
                        "success": {
                            "workspaceResults": {
                                "/repo": {
                                    "content": {
                                        "matches": [
                                            {"file": "ai-docs/DEVELOPMENT.md",
                                             "matches": [{"lineNumber": 3}]},
                                        ],
                                    },
                                },
                            },
                        },
                    },
                },
            },
        })
        events = parse_stream_events(stdout)
        reads = extract_read_calls(events)
        assert [r["file_path"] for r in reads] == [
            "/repo/ai-docs",
            "ai-docs/DEVELOPMENT.md",
        ]

    def test_glob_completed_counts_matched_files(self):
        stdout = json.dumps({
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "call_glob",
            "tool_call": {
                "globToolCall": {
                    "args": {"globPattern": "**/*_types.go", "targetDirectory": "/repo"},
                    "result": {
                        "success": {
                            "files": ["api/operator/v1alpha1/certmanager_types.go"],
                        },
                    },
                },
            },
        })
        events = parse_stream_events(stdout)
        tool = events[0]["tools"][0]
        assert tool["name"] == "Glob"
        assert tool["input"]["files"] == [
            "api/operator/v1alpha1/certmanager_types.go",
        ]
        reads = extract_read_calls(events)
        assert reads == []

    def test_task_tool_call_maps_without_counting_as_read(self):
        stdout = json.dumps({
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "call_task",
            "tool_call": {
                "taskToolCall": {
                    "args": {"description": "Inspect docs", "prompt": "Read AGENTS.md"},
                    "result": {"success": {"conversationSteps": []}},
                },
            },
        })
        events = parse_stream_events(stdout)
        assert events[0]["tools"][0]["name"] == "Task"
        assert extract_read_calls(events) == []

    def test_function_tool_call_shape_is_normalized(self):
        stdout = json.dumps({
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "call_function_read",
            "timestamp_ms": 1787797579959,
            "tool_call": {
                "function": {
                    "name": "read",
                    "arguments": json.dumps({"path": "./README.md"}),
                },
                "result": {"success": {"path": "./README.md"}},
            },
        })

        events = parse_stream_events(stdout)

        assert events[0]["tools"] == [{
            "name": "Read",
            "id": "call_function_read",
            "input": {
                "path": "./README.md",
                "file_path": "./README.md",
            },
        }]
        assert extract_read_calls(events)[0]["file_path"] == "./README.md"
