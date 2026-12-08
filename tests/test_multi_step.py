"""Multi-step execution (execution.steps): config, execute, score, Harbor."""

import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))

import execute as ex  # noqa: E402  (skills/eval-run/scripts via conftest)
import score as sc  # noqa: E402
from agent_eval.agent.base import RunResult  # noqa: E402
from agent_eval.config import EvalConfig, resolve_arguments  # noqa: E402
from agent_eval.events import parse_stream_events  # noqa: E402


def _write(tmp_path, body, name="eval.yaml"):
    p = tmp_path / name
    p.write_text(body.replace("__TMP__", str(tmp_path)))
    return p


def _jsonl(text):
    return json.dumps({"type": "assistant",
                       "message": {"content": [{"type": "text",
                                                "text": text}]}}) + "\n"


def _result(exit_code=0, target=None, stdout=None):
    return RunResult(
        exit_code=exit_code, stdout=stdout if stdout is not None else _jsonl(f"OUT-{target}"),
        stderr="", duration_s=1.0, token_usage={"input": 1, "output": 1},
        cost_usd=0.01, num_turns=2, resolved_model="m", models_used=["m"],
        per_model_usage={}, per_model_turns={})


def test_extract_last_assistant_text_from_codex_jsonl():
    stdout = "\n".join(json.dumps(event) for event in [
        {"type": "item.completed", "item": {
            "id": "1", "type": "agent_message", "text": "first"}},
        {"type": "item.completed", "item": {
            "id": "2", "type": "command_execution", "command": "true",
            "aggregated_output": "", "exit_code": 0}},
        {"type": "item.completed", "item": {
            "id": "3", "type": "agent_message", "text": "final output"}},
    ])
    assert ex._extract_last_assistant_text(stdout) == "final output"


def test_run_cost_aggregate_preserves_unknown_cost():
    assert ex._sum_reported_costs({
        "a": {"cost_usd": None}, "b": {"cost_usd": None}}) is None
    assert ex._sum_reported_costs({
        "a": {"cost_usd": None}, "b": {"cost_usd": 0.25}}) == 0.25


class _FakeRunner:
    """Records calls, writes a per-target file into the shared workspace."""

    def __init__(self, capture=None, fail_targets=()):
        self.capture = capture if capture is not None else []
        self.fail_targets = set(fail_targets)

    @classmethod
    def from_config(cls, config, **kw):
        return cls()

    @property
    def name(self):
        return "fake"

    def execute(self, target=None, args="", workspace=None, model=None, **kw):
        self.capture.append({"target": target, "args": args})
        ws = Path(workspace)
        (ws / "output").mkdir(parents=True, exist_ok=True)
        (ws / "output" / f"{target or 'prompt'}.md").write_text(f"from {target}")
        ec = 1 if target in self.fail_targets else 0
        return _result(exit_code=ec, target=target)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

class TestConfig:

    def test_steps_and_per_step_runner_parse(self, tmp_path):
        cfg = EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  mode: case
  steps:
    - {id: a, skill: s1, arguments: "x", env: {K: v}}
    - {id: b, skill: s2, arguments: "{{ steps.a.output }}", runner: {type: claude-code, effort: high}}
"""))
        steps = cfg.execution.steps
        assert [s.id for s in steps] == ["a", "b"]
        assert steps[0].env == {"K": "v"}
        assert steps[1].runner.effort == "high"

    def test_single_skill_normalizes_to_one_step(self):
        c = EvalConfig()
        c.execution.skill = "my-skill"
        c.execution.arguments = "{{ input.x }}"
        rs = c.execution.resolved_steps()
        assert len(rs) == 1 and rs[0].skill == "my-skill"

    def test_multi_step_resolved_steps_verbatim(self, tmp_path):
        cfg = EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  steps:
    - {id: a, skill: s1}
    - {id: b, skill: s2}
"""))
        assert [s.id for s in cfg.execution.resolved_steps()] == ["a", "b"]

    @pytest.mark.parametrize("body,msg", [
        ("execution:\n  skill: x\n  steps:\n    - {id: a, skill: y}\n",
         "mutually exclusive"),
        ("execution:\n  mode: batch\n  steps:\n    - {id: a, skill: y}\n",
         "mode: case"),
        ("execution:\n  steps:\n    - {id: a, skill: y}\n    - {id: a, skill: z}\n",
         "unique"),
        ("execution:\n  steps:\n    - {skill: y}\n", "non-empty 'id'"),
        ("execution:\n  steps:\n    - {id: a}\n", "skill or prompt"),
        ("execution:\n  steps:\n    - {id: a, skill: y, prompt: z}\n",
         "mutually exclusive"),
    ])
    def test_validation_errors(self, tmp_path, body, msg):
        with pytest.raises(ValueError, match=msg):
            EvalConfig.from_yaml(_write(tmp_path, "name: t\n" + body))

    def test_unknown_judge_step_raises(self, tmp_path):
        with pytest.raises(ValueError, match="does not match any execution step"):
            EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  steps:
    - {id: a, skill: y}
judges:
  - {name: j, step: nope, prompt: p}
"""))

    def test_steps_template_namespace(self):
        assert resolve_arguments(
            "{{ steps.a.output }}", {}, steps={"a": {"output": "R"}}) == "R"

    def test_step_hook_phases_parse(self, tmp_path):
        cfg = EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  steps:
    - {id: a, skill: y}
hooks:
  before_step: [{command: "echo hi"}]
  after_step: [{command: "echo bye"}]
"""))
        assert cfg.hooks.before_step[0].command == "echo hi"
        assert cfg.hooks.after_step[0].command == "echo bye"

    def test_continue_from_parses(self, tmp_path):
        cfg = EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  steps:
    - {id: a, skill: y}
    - {id: b, prompt: fix it, continue_from: a}
    - {id: c, prompt: again, continue_from: b}
"""))
        assert [s.continue_from for s in cfg.execution.steps] == ["", "a", "b"]

    @pytest.mark.parametrize("body,msg", [
        # unknown, later, and self references
        ("execution:\n  steps:\n    - {id: a, skill: y, continue_from: nope}\n",
         "must name an earlier step"),
        ("execution:\n  steps:\n    - {id: a, skill: y, continue_from: b}\n"
         "    - {id: b, skill: z}\n", "must name an earlier step"),
        ("execution:\n  steps:\n    - {id: a, skill: y, continue_from: a}\n",
         "must name an earlier step"),
        ("execution:\n  steps:\n    - {id: a, skill: y}\n"
         "    - {id: b, skill: z, continue_from: [a]}\n", "must be a step id"),
        # falsy non-strings are rejected, not read as "unset"
        ("execution:\n  steps:\n    - {id: a, skill: y}\n"
         "    - {id: b, skill: z, continue_from: false}\n", "must be a step id"),
        ("execution:\n  steps:\n    - {id: a, skill: y}\n"
         "    - {id: b, skill: z, continue_from: 0}\n", "must be a step id"),
        ("execution:\n  steps:\n    - {id: a, skill: y}\n"
         "    - {id: b, skill: z, continue_from: []}\n", "must be a step id"),
        ("execution:\n  steps:\n    - {id: a, skill: y}\n"
         "    - {id: b, skill: z, continue_from: ''}\n", "must be a step id"),
        # a runner that cannot resume, at either end of the continue_from
        ("runner: {type: codex}\nexecution:\n  steps:\n    - {id: a, skill: y}\n"
         "    - {id: b, skill: z, continue_from: a}\n", "can resume a session"),
        ("execution:\n  steps:\n    - {id: a, skill: y, runner: {type: codex}}\n"
         "    - {id: b, skill: z, continue_from: a}\n", "step 'a' uses runner 'codex'"),
        ("execution:\n  steps:\n    - {id: a, skill: y}\n"
         "    - {id: b, skill: z, continue_from: a, runner: {type: codex}}\n",
         "step 'b' uses runner 'codex'"),
    ])
    def test_continue_from_validation_errors(self, tmp_path, body, msg):
        with pytest.raises(ValueError, match=msg):
            EvalConfig.from_yaml(_write(tmp_path, "name: t\n" + body))

    def test_null_continue_from_means_unset(self, tmp_path):
        cfg = EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  steps:
    - {id: a, skill: y}
    - {id: b, skill: z, continue_from: null}
"""))
        assert cfg.execution.steps[1].continue_from == ""

    def test_codex_steps_without_continue_from_still_load(self, tmp_path):
        cfg = EvalConfig.from_yaml(_write(tmp_path, """
name: t
runner: {type: codex}
execution:
  steps:
    - {id: a, skill: y}
    - {id: b, skill: z}
"""))
        assert [s.continue_from for s in cfg.execution.steps] == ["", ""]


# ---------------------------------------------------------------------------
# Execute
# ---------------------------------------------------------------------------

class TestExecute:

    def _cfg(self, tmp_path):
        return EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  mode: case
  steps:
    - {id: refine, skill: strategy-refine, arguments: "STRAT-{{ input.id }}"}
    - {id: review, skill: strategy-review, arguments: "{{ steps.refine.output }}"}
dataset: {path: __TMP__/cases}
outputs:
  - path: output
"""))

    def _case(self, tmp_path):
        cw = tmp_path / "cases" / "case-1"
        cw.mkdir(parents=True)
        (cw / "input.yaml").write_text("id: '99'\n")
        return cw

    def test_step_runner_system_prompt_override_wins(self, tmp_path, monkeypatch):
        cfg = EvalConfig.from_yaml(_write(tmp_path, """
name: t
runner: {type: claude-code, system_prompt: "Default charter."}
execution:
  mode: case
  steps:
    - {id: a, skill: s1, arguments: x}
    - {id: b, skill: s2, arguments: y,
       runner: {type: claude-code, system_prompt: "Step charter."}}
dataset: {path: __TMP__/cases}
outputs:
  - path: output
"""))
        cw = self._case(tmp_path)
        out = tmp_path / "run"
        out.mkdir()
        prompts = []

        class _PromptFake(_FakeRunner):
            @classmethod
            def from_config(cls, config, **kw):
                return cls(capture=prompts)

            def execute(self, target=None, args="", workspace=None,
                        model=None, system_prompt=None, **kw):
                prompts.append({"target": target,
                                "system_prompt": system_prompt})
                ws = Path(workspace)
                (ws / "output").mkdir(parents=True, exist_ok=True)
                (ws / "output" / f"{target}.md").write_text("x")
                return _result(exit_code=0, target=target)

        monkeypatch.setitem(ex.RUNNERS, "claude-code", _PromptFake)
        ex._run_multi_step_case(
            _PromptFake(), "case-1", cw, out, "opus", None, None,
            "Default charter.", 5.0, 600, 1, 1, cfg)

        by_target = {p["target"]: p["system_prompt"] for p in prompts}
        assert by_target["s1"] == "Default charter."
        assert by_target["s2"] == "Step charter."

    def test_step_loop_templating_and_shared_workspace(self, tmp_path):
        cfg = self._cfg(tmp_path)
        cw = self._case(tmp_path)
        out = tmp_path / "run"
        out.mkdir()
        cap = []
        _, res = ex._run_multi_step_case(
            _FakeRunner(cap), "case-1", cw, out, "opus", None, None, "",
            5.0, 600, 1, 1, cfg)
        # step 2's arguments referenced step 1's output
        assert [c["args"] for c in cap] == ["STRAT-99", "OUT-strategy-refine"]
        assert res["exit_code"] == 0
        assert list(res["steps"].keys()) == ["refine", "review"]
        assert res["cost_usd"] == pytest.approx(0.02)  # summed across steps
        # per-step stdout saved for step-scoped judges
        base = out / "cases" / "case-1" / "steps"
        assert (base / "refine" / "stdout.log").exists()
        assert (base / "review" / "stdout.log").exists()
        # shared workspace: both steps' files persist
        names = {p.name for p in (cw / "output").iterdir()}
        assert {"strategy-refine.md", "strategy-review.md"} <= names

    def test_step_logs_are_written_byte_for_byte(self, tmp_path):
        cfg = self._cfg(tmp_path)
        cw = self._case(tmp_path)
        out = tmp_path / "run"
        out.mkdir()

        class _NoNewline(_FakeRunner):
            def execute(self, target=None, **kw):
                super().execute(target=target, **kw)
                return _result(target=target, stdout="no-trailing-newline")

        ex._run_multi_step_case(_NoNewline(), "case-1", cw, out, "opus",
                                None, None, "", 5.0, 600, 1, 1, cfg)
        log = out / "cases" / "case-1" / "steps" / "refine" / "stdout.log"
        assert log.read_text() == "no-trailing-newline"

    def test_on_failure_fail_aborts_remaining_steps(self, tmp_path):
        cfg = self._cfg(tmp_path)
        cw = self._case(tmp_path)
        out = tmp_path / "run"
        out.mkdir()
        cap = []
        _, res = ex._run_multi_step_case(
            _FakeRunner(cap, fail_targets={"strategy-refine"}), "case-1", cw,
            out, "opus", None, None, "", 5.0, 600, 1, 1, cfg)
        assert [c["target"] for c in cap] == ["strategy-refine"]  # stopped
        assert res["exit_code"] == 1
        assert res.get("aborted_at_step") == "refine"


class _ResumeFake(_FakeRunner):
    """Records the resume kwargs each step got; reports a session id per
    target (``None`` for targets in ``no_session``)."""

    def __init__(self, capture=None, no_session=()):
        super().__init__(capture)
        self.no_session = set(no_session)
        self.cleaned = []

    def execute(self, target=None, args="", workspace=None, model=None, **kw):
        self.capture.append({"target": target, "args": args, **{
            k: kw[k] for k in ("resume_session_id", "keep_session") if k in kw}})
        res = _result(exit_code=0, target=target)
        res.session_id = None if target in self.no_session else f"sess-{target}"
        return res

    def cleanup_session(self, workspace):
        self.cleaned.append(Path(workspace))


class _PlainFake(_FakeRunner):
    """A runner without session support (no keep_session/resume kwargs)."""

    calls = []

    @classmethod
    def from_config(cls, config, **kw):
        return cls(capture=cls.calls)

    def execute(self, target=None, args="", workspace=None, model=None,
                settings_path=None, system_prompt=None, max_budget_usd=None,
                timeout_s=None, extra_env=None):
        self.capture.append({"target": target})
        return _result(exit_code=0, target=target)


class TestContinueFrom:

    def _run(self, tmp_path, steps_yaml, runner):
        cfg = EvalConfig.from_yaml(_write(tmp_path, f"""
name: t
execution:
  mode: case
  steps:
{steps_yaml}
dataset: {{path: __TMP__/cases}}
outputs:
  - path: output
"""))
        cw = tmp_path / "cases" / "case-1"
        cw.mkdir(parents=True)
        (cw / "input.yaml").write_text("id: '1'\n")
        out = tmp_path / "run"
        out.mkdir()
        _, res = ex._run_multi_step_case(
            runner, "case-1", cw, out, "opus", None, None, "",
            5.0, 600, 1, 1, cfg)
        return cw, res

    def test_chain_resumes_each_named_session_and_keeps_them(self, tmp_path):
        cap = []
        runner = _ResumeFake(cap)
        cw, res = self._run(tmp_path, """\
    - {id: a, skill: s1}
    - {id: b, skill: s2, continue_from: a}
    - {id: c, skill: s3}
    - {id: d, skill: s4, continue_from: b}
""", runner)
        assert res["exit_code"] == 0
        assert [c.get("resume_session_id") for c in cap] == [
            None, "sess-s1", None, "sess-s2"]
        # every step keeps its session: c's cleanup would otherwise delete
        # the session d still resumes
        assert all(c["keep_session"] is True for c in cap)
        assert runner.cleaned == [cw]   # released once, at case end

    def test_no_continue_from_sends_no_resume_kwargs(self, tmp_path):
        cap = []
        runner = _ResumeFake(cap)
        _, res = self._run(tmp_path, """\
    - {id: a, skill: s1}
    - {id: b, skill: s2}
""", runner)
        assert res["exit_code"] == 0
        assert all(set(c) == {"target", "args"} for c in cap)
        assert runner.cleaned == []

    def test_other_runner_steps_get_no_resume_kwargs(self, tmp_path,
                                                     monkeypatch):
        cap = []
        _PlainFake.calls = []
        monkeypatch.setitem(ex.RUNNERS, "codex", _PlainFake)
        _, res = self._run(tmp_path, """\
    - {id: a, skill: s1}
    - {id: b, skill: s2, continue_from: a}
    - {id: c, skill: s3, runner: {type: codex}}
""", _ResumeFake(cap))
        assert res["exit_code"] == 0, res.get("error")
        assert [c["target"] for c in _PlainFake.calls] == ["s3"]

    def test_resumed_step_reports_only_its_own_generation_ids(self, tmp_path):
        class _GenFake(_ResumeFake):
            def execute(self, target=None, **kw):
                res = super().execute(target=target, **kw)
                # b's resumed transcript also holds a's generation
                res.generation_ids = {"s1": ["gen-a"],
                                      "s2": ["gen-a", "gen-b"]}[target]
                return res

        _, res = self._run(tmp_path, """\
    - {id: a, skill: s1}
    - {id: b, skill: s2, continue_from: a}
""", _GenFake([]))
        assert res["steps"]["a"]["generation_ids"] == ["gen-a"]
        assert res["steps"]["b"]["generation_ids"] == ["gen-b"]
        assert res["generation_ids"] == ["gen-a", "gen-b"]

    def test_missing_session_id_fails_the_case_instead_of_starting_fresh(
            self, tmp_path):
        cap = []
        runner = _ResumeFake(cap, no_session={"s1"})
        cw, res = self._run(tmp_path, """\
    - {id: a, skill: s1}
    - {id: b, skill: s2, continue_from: a}
""", runner)
        assert [c["target"] for c in cap] == ["s1"]   # b never ran
        assert res["exit_code"] == 1
        assert "reported no session id" in res["error"]
        assert runner.cleaned == [cw]


# ---------------------------------------------------------------------------
# Score
# ---------------------------------------------------------------------------

class TestScore:

    def test_per_step_scoping(self, tmp_path):
        cfg = EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  mode: case
  steps:
    - {id: refine, skill: s1, arguments: x}
    - {id: review, skill: s2, arguments: y}
dataset: {path: __TMP__/cases}
judges:
  - {name: refine_j, step: refine, check: "return ('R1' in outputs.get('conversation','') and 'R2' not in outputs.get('conversation',''), '')"}
  - {name: whole_j, check: "return ('R2' in outputs.get('conversation',''), '')"}
"""))
        cd = tmp_path / "cases" / "case-1"
        (cd / "steps" / "refine").mkdir(parents=True)
        (cd / "steps" / "review").mkdir(parents=True)
        (cd / "steps" / "refine" / "stdout.log").write_text(_jsonl("R1"))
        (cd / "steps" / "review" / "stdout.log").write_text(_jsonl("R2"))
        (cd / "events.json").write_text(
            json.dumps(parse_stream_events(_jsonl("R2"))))
        res = sc.score_cases(sc.load_judges(cfg), [cd], cfg)
        pc = res["per_case"]["case-1"]
        assert pc["refine_j"]["value"] is True   # saw only refine's trace
        assert pc["refine_j"]["step"] == "refine"
        assert pc["whole_j"]["value"] is True     # whole case = final step


# ---------------------------------------------------------------------------
# Harbor generation
# ---------------------------------------------------------------------------

class TestHarbor:

    def _case(self, tmp_path):
        (tmp_path / "cases" / "case-1").mkdir(parents=True)
        (tmp_path / "cases" / "case-1" / "input.yaml").write_text("id: '5'\n")

    def test_generate_multi_step_package(self, tmp_path):
        from agent_eval.harbor.tasks import generate_tasks
        self._case(tmp_path)
        cfgf = _write(tmp_path, """
name: strat
execution:
  mode: case
  steps:
    - {id: create, skill: s-create, arguments: "X-{{ input.id }}"}
    - {id: review, skill: s-review, arguments: "X-{{ input.id }}"}
dataset: {path: __TMP__/cases}
outputs:
  - path: artifacts
judges:
  - {name: g, step: create, prompt: "p {{ conversation }}"}
  - {name: whole, prompt: "p {{ outputs }}"}
""")
        cfg = EvalConfig.from_yaml(cfgf)
        out = tmp_path / "tasks"
        generate_tasks(cfg, cfgf, out, "img", workdir="/workspace")
        td = out / "case-1"
        toml = (td / "task.toml").read_text()
        assert 'schema_version = "1.4"' in toml
        assert toml.count("[[steps]]") == 2
        assert 'multi_step_reward_strategy = "final"' in toml
        assert (td / "steps" / "create" / "instruction.md").read_text().strip() \
            == "/s-create X-5"
        create_j = yaml.safe_load(
            (td / "steps" / "create" / "tests" / "eval.yaml").read_text())["judges"]
        review_j = yaml.safe_load(
            (td / "steps" / "review" / "tests" / "eval.yaml").read_text())["judges"]
        assert [j["name"] for j in create_j] == ["g"]     # step-scoped here
        assert [j["name"] for j in review_j] == ["whole"]  # whole-case on final
        assert all("step" not in j for j in create_j + review_j)

    def test_no_judge_step_is_marked_unjudged_not_passed(self, tmp_path):
        from agent_eval.harbor.tasks import generate_tasks
        self._case(tmp_path)
        cfgf = _write(tmp_path, """
name: strat
execution:
  mode: case
  steps:
    - {id: setup, skill: s-setup, arguments: x}
    - {id: run, skill: s-run, arguments: y}
dataset: {path: __TMP__/cases}
judges:
  - {name: whole, prompt: "p {{ outputs }}"}
""")
        cfg = EvalConfig.from_yaml(cfgf)
        out = tmp_path / "tasks"
        generate_tasks(cfg, cfgf, out, "img")
        setup_test = (out / "case-1" / "steps" / "setup" / "tests" / "test.sh").read_text()
        assert '"reward": 0.0' in setup_test  # Harbor requires numeric reward
        assert '"agent_eval_unjudged": 1' in setup_test
        assert '"reward": 1.0' not in setup_test
        assert not (out / "case-1" / "steps" / "setup" / "tests" / "eval.yaml").exists()

    def test_no_llm_filter_marks_all_llm_step_unjudged(self, tmp_path):
        from agent_eval.harbor.tasks import generate_tasks
        self._case(tmp_path)
        cfgf = _write(tmp_path, """
name: strat
execution:
  mode: case
  steps:
    - {id: analyze, skill: s-analyze, arguments: x}
    - {id: finish, skill: s-finish, arguments: y}
dataset: {path: __TMP__/cases}
judges:
  - {name: quality, step: analyze, prompt: "rate it"}
  - {name: final, check: "true"}
""")
        cfg = EvalConfig.from_yaml(cfgf)
        out = tmp_path / "tasks"
        generate_tasks(cfg, cfgf, out, "img", no_llm_judges=True)
        test_sh = (out / "case-1" / "steps" / "analyze" /
                   "tests" / "test.sh").read_text()
        assert '"agent_eval_unjudged": 1' in test_sh
        assert '"reward": 1.0' not in test_sh
        task = pytest.importorskip("tomllib").loads(
            (out / "case-1" / "task.toml").read_text())
        assert task["metadata"]["judge_mode"] == "deterministic-only"

    def test_steps_template_ref_errors_for_harbor(self, tmp_path):
        from agent_eval.harbor.tasks import generate_tasks
        self._case(tmp_path)
        cfgf = _write(tmp_path, """
name: t
execution:
  mode: case
  steps:
    - {id: a, skill: s1, arguments: x}
    - {id: b, skill: s2, arguments: "{{ steps.a.output }}"}
dataset: {path: __TMP__/cases}
""")
        cfg = EvalConfig.from_yaml(cfgf)
        with pytest.raises(ValueError, match="do not round-trip to Harbor"):
            generate_tasks(cfg, cfgf, tmp_path / "tasks", "img")

    def test_continue_from_errors_for_harbor(self, tmp_path):
        from agent_eval.harbor.tasks import generate_tasks
        self._case(tmp_path)
        cfgf = _write(tmp_path, """
name: t
execution:
  mode: case
  steps:
    - {id: a, skill: s1, arguments: x}
    - {id: b, skill: s2, arguments: y, continue_from: a}
dataset: {path: __TMP__/cases}
""")
        cfg = EvalConfig.from_yaml(cfgf)
        with pytest.raises(ValueError, match="continue_from, which is local-only"):
            generate_tasks(cfg, cfgf, tmp_path / "tasks", "img")


# ---------------------------------------------------------------------------
# Hardening (CodeRabbit PR #172)
# ---------------------------------------------------------------------------

class TestHardening:

    @pytest.mark.parametrize("sid,msg", [
        ("../evil", "path separators"),
        ("a/b", "path separators"),
        ("..", "relative directory reference"),
    ])
    def test_step_id_path_traversal_rejected(self, tmp_path, sid, msg):
        with pytest.raises(ValueError, match=msg):
            EvalConfig.from_yaml(_write(
                tmp_path,
                "name: t\nexecution:\n  steps:\n"
                f'    - {{id: "{sid}", skill: y}}\n'))

    def test_step_env_must_be_mapping(self, tmp_path):
        with pytest.raises(ValueError, match="env must be a mapping"):
            EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  steps:
    - {id: a, skill: y, env: "K=v"}
"""))

    def test_step_timeout_must_be_positive_int(self, tmp_path):
        with pytest.raises(ValueError, match="timeout must be a positive integer"):
            EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  steps:
    - {id: a, skill: y, timeout: -5}
"""))

    def test_step_budget_must_be_non_negative(self, tmp_path):
        with pytest.raises(ValueError, match="max_budget_usd must be a non-negative"):
            EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  steps:
    - {id: a, skill: y, max_budget_usd: -1}
"""))

    def test_aggregate_negative_exit_not_masked(self):
        """A runner failure code (-1) followed by a 0 must not report success."""
        agg = ex._aggregate_step_metrics(
            {"a": {"exit_code": -1}, "b": {"exit_code": 0}})
        assert agg["exit_code"] != 0
        # all-zero stays zero; a positive failure still surfaces
        assert ex._aggregate_step_metrics(
            {"a": {"exit_code": 0}, "b": {"exit_code": 0}})["exit_code"] == 0
        assert ex._aggregate_step_metrics(
            {"a": {"exit_code": 0}, "b": {"exit_code": 2}})["exit_code"] == 2

    def test_harbor_per_step_timeout_honored(self, tmp_path):
        from agent_eval.harbor.tasks import generate_tasks
        (tmp_path / "cases" / "case-1").mkdir(parents=True)
        (tmp_path / "cases" / "case-1" / "input.yaml").write_text("id: '1'\n")
        cfgf = _write(tmp_path, """
name: t
execution:
  mode: case
  steps:
    - {id: a, skill: s1, arguments: x, timeout: 42}
    - {id: b, skill: s2, arguments: y}
dataset: {path: __TMP__/cases}
""")
        cfg = EvalConfig.from_yaml(cfgf)
        generate_tasks(cfg, cfgf, tmp_path / "tasks", "img", agent_timeout=1800.0)
        toml = (tmp_path / "tasks" / "case-1" / "task.toml").read_text()
        assert "timeout_sec = 42" in toml       # step a honored step.timeout
        assert "timeout_sec = 1800.0" in toml    # step b fell back to default

    def test_harbor_toml_escapes_quotes(self, tmp_path):
        tomllib = pytest.importorskip("tomllib")
        from agent_eval.harbor.tasks import generate_tasks
        (tmp_path / "cases" / "case-1").mkdir(parents=True)
        (tmp_path / "cases" / "case-1" / "input.yaml").write_text("id: '1'\n")
        cfgf = _write(tmp_path, """
name: 'weird "quoted" name'
execution:
  mode: case
  steps:
    - {id: a, skill: s1, arguments: x}
dataset: {path: __TMP__/cases}
""")
        cfg = EvalConfig.from_yaml(cfgf)
        generate_tasks(cfg, cfgf, tmp_path / "tasks", "img")
        toml = (tmp_path / "tasks" / "case-1" / "task.toml").read_text()
        parsed = tomllib.loads(toml)  # must be valid TOML despite the quotes
        assert '"quoted"' in parsed["task"]["name"]

    def test_harbor_step_instructions_carry_system_prompt(self, tmp_path):
        # Parity with local execution: the runners prepend
        # runner.system_prompt to every prompt, so step instructions must
        # carry it too — a per-step runner override wins over the default.
        from agent_eval.harbor.tasks import generate_tasks
        (tmp_path / "cases" / "case-1").mkdir(parents=True)
        (tmp_path / "cases" / "case-1" / "input.yaml").write_text("id: '1'\n")
        cfgf = _write(tmp_path, """
name: charter
runner: {type: claude-code, system_prompt: "Default charter."}
execution:
  mode: case
  steps:
    - {id: a, skill: s1, arguments: x}
    - {id: b, skill: s2, arguments: y,
       runner: {type: claude-code, system_prompt: "Step charter."}}
dataset: {path: __TMP__/cases}
""")
        cfg = EvalConfig.from_yaml(cfgf)
        generate_tasks(cfg, cfgf, tmp_path / "tasks", "img")
        steps = tmp_path / "tasks" / "case-1" / "steps"
        assert (steps / "a" / "instruction.md").read_text().startswith(
            "Default charter.\n\n/s1 x")
        assert (steps / "b" / "instruction.md").read_text().startswith(
            "Step charter.\n\n/s2 y")

    def test_harbor_multistep_reward_strategy_is_root_level(self, tmp_path):
        # multi_step_reward_strategy is a top-level TaskConfig field in Harbor's
        # schema; if it nests under [environment] (i.e. emitted after a table
        # header) Harbor ignores it and falls back to the "mean" default.
        tomllib = pytest.importorskip("tomllib")
        from agent_eval.harbor.tasks import generate_tasks
        (tmp_path / "cases" / "case-1").mkdir(parents=True)
        (tmp_path / "cases" / "case-1" / "input.yaml").write_text("id: '1'\n")
        cfgf = _write(tmp_path, """
name: strat
execution:
  mode: case
  steps:
    - {id: a, skill: s1, arguments: x}
    - {id: b, skill: s2, arguments: y}
dataset: {path: __TMP__/cases}
""")
        cfg = EvalConfig.from_yaml(cfgf)
        generate_tasks(cfg, cfgf, tmp_path / "tasks", "img")
        parsed = tomllib.loads(
            (tmp_path / "tasks" / "case-1" / "task.toml").read_text())
        assert parsed["multi_step_reward_strategy"] == "final"
        assert "multi_step_reward_strategy" not in parsed.get("environment", {})

    def test_harbor_multistep_toml_roundtrips_special_description(self, tmp_path):
        # The multi-step task.toml shares the single-step serializer, so a
        # description with newlines, quotes, and backslashes must round-trip.
        # (The old _toml_str emitted a bare newline and produced invalid TOML —
        # issue #148 — for multi-step packages.)
        tomllib = pytest.importorskip("tomllib")
        from agent_eval.harbor.tasks import generate_tasks
        (tmp_path / "cases" / "case-1").mkdir(parents=True)
        (tmp_path / "cases" / "case-1" / "input.yaml").write_text("id: '1'\n")
        description = 'Line one\nLine "two" uses \\ a path'
        cfgf = _write(tmp_path, f"""
name: strat
description: {json.dumps(description)}
execution:
  mode: case
  steps:
    - {{id: a, skill: s1, arguments: x}}
dataset: {{path: __TMP__/cases}}
""")
        cfg = EvalConfig.from_yaml(cfgf)
        generate_tasks(cfg, cfgf, tmp_path / "tasks", "img")
        toml = (tmp_path / "tasks" / "case-1" / "task.toml").read_text(
            encoding="utf-8")
        assert 'schema_version = "1.4"' in toml  # exercised the multi-step path
        assert tomllib.loads(toml)["task"]["description"] == description

    def test_harbor_missing_input_error_omits_steps_hint(self, tmp_path):
        from agent_eval.harbor.tasks import generate_tasks
        (tmp_path / "cases" / "case-1").mkdir(parents=True)
        (tmp_path / "cases" / "case-1" / "input.yaml").write_text("id: '1'\n")
        cfgf = _write(tmp_path, """
name: t
execution:
  mode: case
  steps:
    - {id: a, skill: s1, arguments: "{{ input.missing }}"}
dataset: {path: __TMP__/cases}
""")
        cfg = EvalConfig.from_yaml(cfgf)
        with pytest.raises(ValueError) as ei:
            generate_tasks(cfg, cfgf, tmp_path / "tasks", "img")
        assert "cannot be resolved" in str(ei.value)
        assert "round-trip to Harbor" not in str(ei.value)  # not a steps.* failure

    def test_score_skips_symlinked_step_stdout(self, tmp_path):
        import os
        secret = tmp_path / "secret.txt"
        # Parseable JSONL so that *following* the symlink WOULD surface
        # TOPSECRET in the conversation — otherwise the assertion passes even
        # if the guard regresses (the leaf just fails to parse).
        secret.write_text(_jsonl("TOPSECRET"))
        cfg = EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  mode: case
  steps:
    - {id: a, skill: s1, arguments: x}
dataset: {path: __TMP__/cases}
judges:
  - {name: j, step: a, check: "return (True, '')"}
"""))
        cd = tmp_path / "cases" / "case-1"
        (cd / "steps" / "a").mkdir(parents=True)
        os.symlink(secret, cd / "steps" / "a" / "stdout.log")  # planted symlink
        rec = sc.load_case_record(cd, cfg)
        assert "TOPSECRET" not in rec["steps"]["a"].get("conversation", "")

    def test_score_skips_symlinked_step_dir(self, tmp_path):
        """An ancestor (step-directory) symlink outside case_dir is not followed."""
        import os
        external = tmp_path / "external"
        external.mkdir()
        (external / "stdout.log").write_text(_jsonl("TOPSECRET"))
        cfg = EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  mode: case
  steps:
    - {id: a, skill: s1, arguments: x}
dataset: {path: __TMP__/cases}
judges:
  - {name: j, step: a, check: "return (True, '')"}
"""))
        cd = tmp_path / "cases" / "case-1"
        (cd / "steps").mkdir(parents=True)
        os.symlink(external, cd / "steps" / "a")  # symlinked step DIRECTORY
        rec = sc.load_case_record(cd, cfg)
        conv = (rec["steps"].get("a") or {}).get("conversation", "")
        assert "TOPSECRET" not in conv


def test_strict_exit_only_upgrades_a_successful_run():
    """--strict-cost / --strict-routing turn a clean run into exit 2; a run
    that already failed keeps its own code — a runner timeout's -1 is never
    flattened to 0 or masked by 2."""
    assert ex._apply_strict_exit(0, 2) == 2
    assert ex._apply_strict_exit(0, None) == 0
    assert ex._apply_strict_exit(0, 0) == 0
    assert ex._apply_strict_exit(-1, 2) == -1
    assert ex._apply_strict_exit(-1, 0) == -1
    assert ex._apply_strict_exit(1, 2) == 1


def test_finalize_strict_persists_the_final_exit_code(tmp_path, monkeypatch, capsys):
    """A strict failure is written back into run_result.json (exit_code 2 and
    the reasons), so readers never see a success the command reported as a
    failure; without a failure nothing is rewritten."""
    from types import SimpleNamespace

    from agent_eval.providers.base import ProviderPlan, parse_agent_model
    from agent_eval.providers.openrouter.routing import RoutingTable

    plan = ProviderPlan(
        kind="openrouter", base_url="https://openrouter.ai/api", key_scope="operator",
        key="k", key_env="OPENROUTER_API_KEY",
        skill=parse_agent_model("openrouter:/z-ai/glm-5.2"),
        subagent=parse_agent_model("openrouter:/z-ai/glm-5.2"), hook=None, background_model=None,
        routing=RoutingTable(), enforcement="audit", run_id="r", runner="claude-code",
        attribution=SimpleNamespace(referer=None, title="t", run_id_header=False),
        cli_budget_inflation=50, budget_run_usd=None)
    path = tmp_path / "run_result.json"
    monkeypatch.setattr(ex, "_PROVIDER_PLAN", plan)
    monkeypatch.setitem(ex._RECONCILE_OPTS, "strict_cost", True)
    run_meta = ex.write_run_result(path, {"exit_code": 0, "cost_usd": None, "cost_source": "unavailable"})
    run_meta, code = ex._finalize_strict(path, run_meta, 0)
    assert code == 2 and run_meta["exit_code"] == 2
    assert run_meta["strict_failures"] == ["cost_source unavailable"]
    on_disk = json.loads(path.read_text())
    assert on_disk["exit_code"] == 2 and on_disk["strict_failures"] == ["cost_source unavailable"]
    assert "STRICT: cost_source unavailable" in capsys.readouterr().err
    # a run that already failed keeps its code, and the reasons are still recorded
    _, code = ex._finalize_strict(path, dict(run_meta, exit_code=-1), -1)
    assert code == -1
    # nothing to fail: the file is left as written
    monkeypatch.setitem(ex._RECONCILE_OPTS, "strict_cost", False)
    clean = ex.write_run_result(path, {"exit_code": 0, "cost_usd": 1.0})
    same, code = ex._finalize_strict(path, clean, 0)
    assert code == 0 and same is clean and "strict_failures" not in json.loads(path.read_text())



# ---------------------------------------------------------------------------
# Named hook results + repeat_until / max_attempts (#210)
# ---------------------------------------------------------------------------

_VALIDATE_HOOK = """
hooks:
  after_step:
    - id: validate
      command: 'test "$(cat answer.txt)" = 42 || { echo "found $(cat answer.txt)"; exit 1; }'
"""


class _AnswerFake(_FakeRunner):
    """Writes the next answer for its target into answer.txt; records the
    prompt and resume kwargs of every call; reports one session per target."""

    def __init__(self, answers, fail_targets=()):
        super().__init__([], fail_targets)
        self.answers = {k: list(v) for k, v in answers.items()}

    def execute(self, target=None, args="", workspace=None, model=None, **kw):
        self.capture.append({"target": target, "args": args,
                             "resume": kw.get("resume_session_id")})
        Path(workspace, "answer.txt").write_text(self.answers[target].pop(0))
        res = _result(exit_code=1 if target in self.fail_targets else 0,
                      target=target)
        res.session_id = f"sess-{target}"
        return res

    def cleanup_session(self, workspace):
        pass


class TestRepeatUntil:

    _STEPS = """\
    - {id: analyze, skill: s-analyze}
    - id: fix
      continue_from: analyze
      prompt: "Validation failed: {{ hooks.validate.output }}"
      repeat_until: "{{ hooks.validate.exit_code == 0 }}"
      max_attempts: 2
"""

    def _run(self, tmp_path, runner, steps=None, hooks=_VALIDATE_HOOK):
        from agent_eval.hooks import build_hook_env
        cfgf = _write(tmp_path, f"""
name: t
execution:
  mode: case
  steps:
{steps or self._STEPS}
dataset: {{path: __TMP__/cases}}
outputs:
  - path: output
""" + hooks)
        cfg = EvalConfig.from_yaml(cfgf)
        cw = tmp_path / "cases" / "case-1"
        cw.mkdir(parents=True)
        (cw / "input.yaml").write_text("id: '1'\n")
        out = tmp_path / "run"
        out.mkdir()
        hook_env = build_hook_env(
            workspace=str(tmp_path), run_id="r", config_path=str(cfgf),
            project_root=str(Path.cwd()), model="opus")
        _, res = ex._run_multi_step_case(
            runner, "case-1", cw, out, "opus", None, None, "",
            5.0, 600, 1, 1, cfg, hook_env=hook_env)
        return res, out

    def test_retries_until_the_hook_passes(self, tmp_path):
        runner = _AnswerFake({"s-analyze": ["40"], None: ["41", "42"]})
        res, out = self._run(tmp_path, runner)
        assert res["exit_code"] == 0, res.get("error")
        fix = res["steps"]["fix"]
        assert fix["attempts"] == 2 and fix["repeat_until_met"] is True
        assert fix["cost_usd"] == pytest.approx(0.02)   # both attempts
        calls = runner.capture
        # the validator's latest output reached each attempt's prompt
        assert "found 40" in calls[1]["args"]
        assert "found 41" in calls[2]["args"]
        # attempt 1 resumes analyze; attempt 2 resumes fix's own session
        assert [c["resume"] for c in calls] == [None, "sess-s-analyze", "sess-None"]
        # every attempt in the step log; per-attempt hook logs kept
        stdout = (out / "cases" / "case-1" / "steps" / "fix" / "stdout.log").read_text()
        assert stdout.count("OUT-None") == 2
        logs = {p.name for p in (out / "hooks").iterdir()}
        assert any(n.startswith("after_step:fix.2") for n in logs)

    def test_already_passing_runs_zero_attempts(self, tmp_path):
        runner = _AnswerFake({"s-analyze": ["42"], None: []})
        res, _ = self._run(tmp_path, runner)
        assert [c["target"] for c in runner.capture] == ["s-analyze"]
        fix = res["steps"]["fix"]
        assert fix["attempts"] == 0 and fix["repeat_until_met"] is True
        assert res["exit_code"] == 0

    def test_step_judge_on_a_zero_attempt_step_sees_an_empty_trace(
            self, tmp_path):
        runner = _AnswerFake({"s-analyze": ["42"], None: []})
        res, out = self._run(tmp_path, runner)
        assert res["steps"]["fix"]["attempts"] == 0
        cd = out / "cases" / "case-1"
        # the whole case has a conversation (analyze ran), as collect leaves it
        (cd / "events.json").write_text(
            json.dumps(parse_stream_events(_jsonl("OUT-s-analyze"))))
        cfg = EvalConfig.from_yaml(_write(tmp_path, """
name: t
execution:
  mode: case
  steps:
    - {id: analyze, skill: s-analyze}
    - {id: fix, prompt: go, repeat_until: "{{ true }}", max_attempts: 1}
dataset: {path: __TMP__/cases}
judges:
  - {name: fix_j, step: fix, check: "return (outputs.get('conversation', '') == '', '')"}
""", name="score.yaml"))
        pc = sc.score_cases(sc.load_judges(cfg), [cd], cfg)["per_case"]["case-1"]
        assert pc["fix_j"]["value"] is True   # not the whole-case conversation

    def test_gives_up_after_max_attempts(self, tmp_path):
        runner = _AnswerFake({"s-analyze": ["40"], None: ["41", "41"]})
        res, _ = self._run(tmp_path, runner)
        fix = res["steps"]["fix"]
        assert fix["attempts"] == 2 and fix["repeat_until_met"] is False
        assert fix["exit_code"] == 1
        assert "still false after 2" in fix["error"]
        assert res["exit_code"] == 1
        assert res.get("aborted_at_step") == "fix"

    def test_give_up_with_on_failure_continue_runs_later_steps(self, tmp_path):
        runner = _AnswerFake({"s-analyze": ["40"], None: ["41"],
                              "s-report": ["x"]})
        res, _ = self._run(tmp_path, runner, steps="""\
    - {id: analyze, skill: s-analyze}
    - {id: fix, prompt: "fix it", repeat_until: "{{ hooks.validate.exit_code == 0 }}",
       max_attempts: 1, on_failure: continue}
    - {id: report, skill: s-report}
""")
        assert [c["target"] for c in runner.capture] == [
            "s-analyze", None, "s-report"]
        assert res["steps"]["fix"]["repeat_until_met"] is False
        assert res["exit_code"] == 1        # the step still failed the case

    def test_a_failed_attempt_aborts_like_any_step(self, tmp_path):
        runner = _AnswerFake({"s-analyze": ["40"], None: ["41", "42"]},
                             fail_targets={None})
        res, _ = self._run(tmp_path, runner)
        assert [c["target"] for c in runner.capture] == ["s-analyze", None]
        assert res.get("aborted_at_step") == "fix"

    def test_a_hook_that_has_not_run_yet_counts_as_not_done(self, tmp_path):
        runner = _AnswerFake({None: ["1", "2"]})
        res, _ = self._run(tmp_path, runner, steps="""\
    - {id: fix, prompt: go, repeat_until: "{{ hooks.never.exit_code == 0 }}",
       max_attempts: 2}
""", hooks="""
hooks:
  after_step:
    - {id: never, command: "true", condition: "false"}
""")
        assert res["steps"]["fix"]["attempts"] == 2
        assert res["steps"]["fix"]["repeat_until_met"] is False

    def test_misspelled_field_is_an_error_not_a_silent_retry(self, tmp_path):
        runner = _AnswerFake({"s-analyze": ["40"], None: ["41", "42"]})
        res, _ = self._run(tmp_path, runner, steps="""\
    - {id: analyze, skill: s-analyze}
    - {id: fix, prompt: go, repeat_until: "{{ hooks.validate.exit_cod == 0 }}",
       max_attempts: 2}
""")
        assert [c["target"] for c in runner.capture] == ["s-analyze"]  # no attempts spent
        assert res["exit_code"] == 1
        assert "undefined value" in res["error"]

    def test_only_zero_attempt_steps_is_a_result_not_a_crash(self, tmp_path):
        runner = _AnswerFake({})
        res, _ = self._run(tmp_path, runner, steps="""\
    - {id: fix, prompt: go, repeat_until: "{{ input.id == '1' }}", max_attempts: 2}
""", hooks="")
        assert runner.capture == []
        assert res["exit_code"] == 0 and not res.get("error")
        assert res["steps"]["fix"]["attempts"] == 0

    def test_continuing_a_zero_attempt_step_resumes_its_source(self, tmp_path):
        runner = _AnswerFake({"s-analyze": ["42"], "s-report": ["x"]})
        res, _ = self._run(tmp_path, runner, steps="""\
    - {id: analyze, skill: s-analyze}
    - {id: fix, prompt: go, continue_from: analyze,
       repeat_until: "{{ hooks.validate.exit_code == 0 }}", max_attempts: 2}
    - {id: report, skill: s-report, continue_from: fix}
""")
        assert res["exit_code"] == 0, res.get("error")
        assert [c["resume"] for c in runner.capture] == [None, "sess-s-analyze"]

    def test_attempt_without_a_session_falls_back_to_the_source(self, tmp_path):
        class _NoFirstSession(_AnswerFake):
            calls = 0

            def execute(self, target=None, **kw):
                res = super().execute(target=target, **kw)
                if target is None:
                    type(self).calls += 1
                    if self.calls == 1:
                        res.session_id = None   # attempt 1 never started one
                return res

        runner = _NoFirstSession({"s-analyze": ["40"], None: ["41", "42"]})
        res, _ = self._run(tmp_path, runner)
        assert res["exit_code"] == 0, res.get("error")
        assert [c["resume"] for c in runner.capture] == [
            None, "sess-s-analyze", "sess-s-analyze"]

    def test_non_boolean_repeat_until_is_an_error(self, tmp_path):
        runner = _AnswerFake({None: ["1"]})
        res, _ = self._run(tmp_path, runner, steps="""\
    - {id: fix, prompt: go, repeat_until: "{{ 'yes' }}", max_attempts: 2}
""", hooks="")
        assert res["exit_code"] == 1
        assert "must render True or False" in res["error"]

    def test_condition_skipped_hook_keeps_its_last_result(self):
        from agent_eval.config import HookEntry
        from agent_eval.hooks import HookResult
        hook = HookEntry(command="x", id="validate")
        ctx = {"validate": {"exit_code": 1, "output": "bad", "step": "a",
                            "timed_out": False}}
        ex._record_hook_results(ctx, [HookResult(
            hook=hook, phase="after_step:b", case_id="c", exit_code=0,
            duration_s=0.0, skipped=True, timed_out=False, log_file=None)], "b")
        assert ctx["validate"]["output"] == "bad"

    @pytest.mark.parametrize("body,msg", [
        ("execution:\n  steps:\n    - {id: a, skill: y, repeat_until: x}\n",
         "needs max_attempts"),
        ("execution:\n  steps:\n    - {id: a, skill: y, max_attempts: 2}\n",
         "needs repeat_until"),
        ("execution:\n  steps:\n    - {id: a, skill: y, repeat_until: x, max_attempts: 0}\n",
         "positive integer"),
        ("execution:\n  steps:\n    - {id: a, skill: y, repeat_until: x, max_attempts: true}\n",
         "positive integer"),
        # falsy non-strings are rejected, not read as "unset"
        ("execution:\n  steps:\n    - {id: a, skill: y, repeat_until: false, max_attempts: 2}\n",
         "must be a template string"),
        ("execution:\n  steps:\n    - {id: a, skill: y, repeat_until: 0, max_attempts: 2}\n",
         "must be a template string"),
        ("execution:\n  steps:\n    - {id: a, skill: y, repeat_until: '', max_attempts: 2}\n",
         "must be a template string"),
        ("execution:\n  steps:\n    - {id: a, skill: y}\n"
         "hooks:\n  after_step:\n    - {id: my-hook, command: x}\n",
         "must be an identifier"),
        ("execution:\n  steps:\n    - {id: a, skill: y}\n"
         "hooks:\n  before_step:\n    - {id: v, command: x}\n"
         "  after_step:\n    - {id: v, command: y}\n", "used more than once"),
        ("execution:\n  steps:\n    - {id: a, skill: y}\n"
         "hooks:\n  before_all:\n    - {id: v, command: x}\n",
         "id is only supported on"),
        # dict method names would resolve to the method in hooks.<id>
        ("execution:\n  steps:\n    - {id: a, skill: y}\n"
         "hooks:\n  after_step:\n    - {id: items, command: x}\n",
         "'items' is reserved"),
        ("execution:\n  steps:\n    - {id: a, skill: y}\n"
         "hooks:\n  before_step:\n    - {id: get, command: x}\n",
         "'get' is reserved"),
        ("execution:\n  steps:\n    - {id: a, skill: y, max_attempts: 2,\n"
         "       repeat_until: \"{{ hooks.validte.exit_code == 0 }}\"}\n"
         "hooks:\n  after_step:\n    - {id: validate, command: x}\n",
         "refers to hooks \\['validte'\\]"),
    ])
    def test_validation_errors(self, tmp_path, body, msg):
        with pytest.raises(ValueError, match=msg):
            EvalConfig.from_yaml(_write(tmp_path, "name: t\n" + body))

    def test_repeat_until_errors_for_harbor(self, tmp_path):
        from agent_eval.harbor.tasks import generate_tasks
        (tmp_path / "cases" / "case-1").mkdir(parents=True)
        (tmp_path / "cases" / "case-1" / "input.yaml").write_text("id: '5'\n")
        cfgf = _write(tmp_path, """
name: t
execution:
  mode: case
  steps:
    - {id: a, skill: s1, arguments: x, repeat_until: "{{ true }}", max_attempts: 2}
dataset: {path: __TMP__/cases}
""")
        cfg = EvalConfig.from_yaml(cfgf)
        with pytest.raises(ValueError, match="repeat_until, which is local-only"):
            generate_tasks(cfg, cfgf, tmp_path / "tasks", "img")


def test_hook_result_context_caps_output_and_refuses_symlinks(tmp_path):
    from agent_eval.config import HookEntry
    from agent_eval.hooks import (
        _MAX_HOOK_RESULT_OUTPUT, HookResult, hook_result_context)

    def _res(log):
        return HookResult(hook=HookEntry(command="x", id="v"), phase="p",
                          case_id="c", exit_code=3, duration_s=0.0,
                          skipped=False, timed_out=False, log_file=log)

    log = tmp_path / "h.log"
    log.write_text("A" * _MAX_HOOK_RESULT_OUTPUT + "THE-END")
    ctx = hook_result_context(_res(log), "s")
    assert ctx["exit_code"] == 3 and ctx["step"] == "s"
    assert ctx["output"].startswith("[... earlier output truncated ...]")
    assert ctx["output"].endswith("THE-END")
    assert len(ctx["output"]) < _MAX_HOOK_RESULT_OUTPUT + 100

    secret = tmp_path / "secret.txt"
    secret.write_text("do not leak")
    link = tmp_path / "link.log"
    link.symlink_to(secret)
    assert hook_result_context(_res(link))["output"] == ""
