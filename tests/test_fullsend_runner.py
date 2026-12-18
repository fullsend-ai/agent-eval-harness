"""Tests for the fullsend runner (``runner.type: fullsend``).

Every execution test drives the runner against a fake ``fullsend`` script on
PATH (no OpenShell gateway in CI). The fake records its argv, its environment
and the state of the target repository (including the files an upload of it
would carry), then writes a run directory shaped like a real ``fullsend run``:
``agent-result.json`` under ``iteration-N/output/`` and, unless
``--no-post-script`` is passed, the artifacts copied into the target
repository by the project's post-script.
"""

import io
import json
import os
import re
import subprocess
import sys
import threading
import textwrap
import time
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_eval.agent import RUNNERS
from agent_eval.agent import fullsend as fullsend_mod
from agent_eval.agent.base import EvalRunner
from agent_eval.agent.fullsend import (
    FullsendPrepareError, FullsendRunner, materialize_symlinks,
)
from agent_eval.config import EvalConfig

SCRIPTS = Path(__file__).parent.parent / "skills" / "eval-run" / "scripts"


@pytest.fixture(autouse=True)
def _workspaces_are_staged(monkeypatch):
    """The workspaces here are hand-built, not staged by ``workspace.py``.

    The runner refuses a workspace that carries no record of the dataset
    filtering; that refusal is covered in ``test_dataset_local_workspace.py``.
    """
    monkeypatch.setattr(fullsend_mod, "staged_workspace_error", lambda ws: None)

FAKE_FULLSEND = textwrap.dedent('''\
    import json, os, sys, time
    from pathlib import Path

    argv = sys.argv[1:]

    # Every invocation, probes (`--version`, `prepare --help`) included,
    # appends to the calls log when asked; tests count actual prepares and
    # runs with the helpers below, which leave the probes out.
    calls = os.environ.get("FAKE_FULLSEND_CALLS")
    if calls:
        with open(calls, "a") as fh:
            fh.write(json.dumps({
                "argv": argv,
                "cwd": os.getcwd(),
                "env_task": os.environ.get("FULLSEND_TASK"),
                "env": {k: v for k, v in os.environ.items()
                        if k in ("EVAL_FLAG", "FULLSEND_SANDBOX_IMAGE",
                                 "GITHUB_ACTIONS", "BEFORE_ALL_VAR")},
            }) + "\\n")

    # Like the real CLI: no `version` subcommand (unknown-command error, exit
    # 1); the version is only available as `--version`.
    if argv == ["version"]:
        print('Error: unknown command "version" for "fullsend"', file=sys.stderr)
        sys.exit(1)
    if argv == ["--version"]:
        print("fullsend version 0.49.0")
        sys.exit(0)

    # `prepare --help`, the harness's capability probe: exits 0 exactly when
    # the subcommand exists (cobra answers --help before any PreRun hook).
    # FAKE_FULLSEND_NO_PREPARE makes the fake an old binary: both the probe
    # and a real `prepare` fail as an unknown command.
    if argv and argv[0] == "prepare" and os.environ.get("FAKE_FULLSEND_NO_PREPARE"):
        print('Error: unknown command "prepare" for "fullsend"',
              file=sys.stderr)
        sys.exit(1)
    if argv == ["prepare", "--help"]:
        if os.environ.get("FAKE_FULLSEND_PROBE_HANG"):
            # A probe that never answers: the harness's probe timeout must
            # fall through to the real call.
            time.sleep(60)
        print("Usage: fullsend prepare <agent>")
        sys.exit(0)

    if argv and argv[0] == "prepare":
        # fullsend prepare: resolves and warms the sandbox image; it takes no
        # target repo or output dir. The call was recorded above.
        if os.environ.get("FAKE_FULLSEND_PREPARE_HANG"):
            # An in-flight image pull: a child of the leader, plus the
            # leader hanging, so a timeout must stop the whole group.
            import subprocess
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"])
            Path(os.environ["FAKE_FULLSEND_CHILD_PID"]).write_text(
                str(child.pid))
            time.sleep(60)
        # Raw text for stdout (before the JSON result line) and a bare echo
        # of an environment variable's value on stderr, as a registry client
        # printing the credential it pulls with would.
        if os.environ.get("FAKE_FULLSEND_PREPARE_OUT_TEXT"):
            print(os.environ["FAKE_FULLSEND_PREPARE_OUT_TEXT"])
        echo = os.environ.get("FAKE_FULLSEND_PREPARE_ECHO_ENV")
        if echo:
            print("pulling with " + os.environ.get(echo, ""), file=sys.stderr)
        if os.environ.get("FAKE_FULLSEND_PREPARE_JSON"):
            # prepare --json: progress on stderr, one JSON object at the end
            # of stdout (also on failure), exit non-zero on failure. Like the
            # real CLI it is pretty-printed (json.Encoder, two-space indent);
            # FAKE_FULLSEND_PREPARE_COMPACT=1 prints it on one line.
            print("progress: resolving image", file=sys.stderr)
            if os.environ.get("FAKE_FULLSEND_PREPARE_ERR_TEXT"):
                print(os.environ["FAKE_FULLSEND_PREPARE_ERR_TEXT"],
                      file=sys.stderr)
            payload = json.loads(os.environ["FAKE_FULLSEND_PREPARE_JSON"])
            _indent = (None if os.environ.get("FAKE_FULLSEND_PREPARE_COMPACT")
                       else 2)
            print("not json noise")
            print(json.dumps(payload, indent=_indent))
            sys.exit(0 if payload.get("ok") else 1)
        if os.environ.get("FAKE_FULLSEND_PREPARE_FAIL"):
            # Like the real CLI on failure: may echo a credential from its
            # environment, declare an Actions mask value on stdout that also
            # appears on stderr, and print arbitrary diagnostics the live
            # console filter would drop. With --json (the harness always
            # passes it) progress stays on stderr and the end of stdout
            # is the result object; FAIL=nojson leaves it out, as a crash
            # before the result would.
            print("::add-mask::" + os.environ.get("FAKE_FULLSEND_MASK", ""))
            print("config: token=" + os.environ.get("PREPARE_SECRET_TOKEN", ""),
                  file=sys.stderr)
            print("progress " + os.environ.get("FAKE_FULLSEND_MASK", ""),
                  file=sys.stderr)
            if os.environ.get("FAKE_FULLSEND_PREPARE_ERR_TEXT"):
                print(os.environ["FAKE_FULLSEND_PREPARE_ERR_TEXT"],
                      file=sys.stderr)
            if "--json" in argv and os.environ["FAKE_FULLSEND_PREPARE_FAIL"] != "nojson":
                print(json.dumps({
                    "ok": False,
                    "error": {
                        "kind": os.environ.get(
                            "FAKE_FULLSEND_PREPARE_KIND", "image-unresolvable"),
                        "message": "prepare failed (fake)",
                        "hint": os.environ.get("FAKE_FULLSEND_PREPARE_HINT", ""),
                    },
                    "preflight": {"sandbox": "left-behind-sbx"},
                }, indent=2))
            sys.exit(1)
        print("✓ image ready (fake)")
        sys.exit(0)

    def flag(name):
        return argv[argv.index(name) + 1]

    target = Path(flag("--target-repo"))
    out = Path(flag("--output-dir"))
    symlinks = sorted(
        str(p.relative_to(target))
        for base in (target, target / ".claude") if base.is_dir()
        for p in base.iterdir() if p.is_symlink())
    # Like fullsend, leave the --output-dir tree out of the target-repo upload
    # only when it is a top-level child of the target.
    excluded = None
    try:
        excluded = out.relative_to(target).parts[0]
    except ValueError:
        pass
    uploaded = sorted(
        str(p.relative_to(target)) for p in target.rglob("*")
        if p.is_file() and (excluded is None
                            or p.relative_to(target).parts[0] != excluded))
    settings_file = target / ".claude" / "settings.json"
    record = {
        "argv": argv,
        "cwd": os.getcwd(),
        "env": dict(os.environ),
        "env_task": os.environ.get("FULLSEND_TASK"),
        "uploaded": uploaded,
        "settings": settings_file.read_text() if settings_file.is_file() else None,
        "symlinks": symlinks,
        "scripts_is_dir": (target / "scripts").is_dir(),
        "scripts_files": sorted(p.name for p in (target / "scripts").iterdir())
                         if (target / "scripts").is_dir() else [],
    }
    Path(os.environ["FAKE_FULLSEND_RECORD"]).write_text(json.dumps(record))

    print("-> Running agent: " + argv[1])
    if not os.environ.get("FAKE_FULLSEND_NO_IMAGE"):
        # fullsend prints the sandbox image it resolved (after any
        # FULLSEND_SANDBOX_IMAGE override) and the sandbox architecture.
        print("    Image: " + os.environ.get(
            "FAKE_FULLSEND_IMAGE", "ghcr.io/fullsend-ai/sandbox@sha256:" + "a" * 64))
        print("  Arch: arm64")
    print("fullsend console stderr", file=sys.stderr)
    for var, stream in (("FAKE_FULLSEND_CONSOLE", sys.stdout),
                        ("FAKE_FULLSEND_CONSOLE_ERR", sys.stderr)):
        # Replay a console transcript (a file) on that pipe, as the real CLI
        # prints its steps and the agent's activity; flushed, so a run killed
        # while it sleeps below has emitted it.
        if os.environ.get(var):
            stream.write(Path(os.environ[var]).read_text())
            stream.flush()
    if os.environ.get("FAKE_FULLSEND_SLEEP"):
        time.sleep(float(os.environ["FAKE_FULLSEND_SLEEP"]))
    if os.environ.get("FAKE_FULLSEND_NO_RUN"):
        sys.exit(1)

    out.mkdir(parents=True, exist_ok=True)
    run = out / f"fs-sandbox-{len(list(out.iterdir())) + 1}"
    it = run / "iteration-1"
    (it / "output").mkdir(parents=True)
    (it / "transcripts").mkdir()
    (run / "logs").mkdir()
    (run / "security").mkdir()
    (run / "metrics.json").write_text(json.dumps({
        "num_turns": 7, "total_cost_usd": 0.42,
        "token_usage": {"input": 1200, "output": 340, "reasoning": 0,
                        "cache_creation": 50, "cache_read": 900},
        "iterations": 1, "tool_calls": 4, "model": "claude-opus-4-6",
        "runtime": "claude", "requested_model": "opus", "override_source": "flag",
    }))
    events = [
        {"type": "system", "subtype": "init", "model": "claude-opus-4-6"},
        {"type": "assistant", "requestId": "gen-1", "message": {
            "id": "msg_1", "model": "claude-opus-4-6", "role": "assistant",
            "content": [{"type": "text", "text": os.environ.get(
                "FAKE_FULLSEND_RESULT_TEXT", "Working")}],
            "usage": {"input_tokens": 10, "output_tokens": 5}}},
        {"type": "assistant", "requestId": "gen-2", "message": {
            "id": "msg_2", "model": "claude-opus-4-6", "role": "assistant",
            "content": [{"type": "tool_use", "id": "toolu_1", "name": "Read",
                         "input": {"file_path": "batch.yaml"}}],
            "usage": {"input_tokens": 20, "output_tokens": 8}}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}]}},
        {"type": "result", "subtype": "success", "num_turns": 2,
         "total_cost_usd": 0.11, "result": "done",
         "modelUsage": {"claude-opus-4-6": {
             "inputTokens": 100, "outputTokens": 50, "costUSD": 0.11}}},
    ]
    (it / "output.jsonl").write_text(
        "\\n".join(json.dumps(e) for e in events) + "\\n")
    (it / "output" / "agent-result.json").write_text(json.dumps({"ok": True}))
    secret = os.environ.get("FAKE_FULLSEND_SECRET", "")
    (it / "transcripts" / "s1-agent-a1.jsonl").write_text(json.dumps(
        {"requestId": "gen-sub-1", "message": {"role": "assistant", "id": "msg_sub_1",
                     "model": "claude-haiku-4-5",
                     "content": [{"type": "text", "text": secret}]}}) + "\\n")
    (it / "transcripts" / "main.jsonl").write_text("{}\\n")
    (run / "run-telemetry.jsonl").write_text("\\n".join([
        json.dumps({"event": "tool", "attributes": {"gen_ai.tool.name": "Read"}}),
        json.dumps({"event": "hook", "attributes": {
            "decision": "block", "gen_ai.tool.name": "Bash",
            "gen_ai.tool.call.id": "toolu_9",
            "reason": "Tirith: curl | sh" + (f" {secret}" if secret else "")}}),
    ]) + "\\n")
    (run / "security" / "findings.jsonl").write_text("{}\\n")

    for i in range(1, int(os.environ.get("FAKE_FULLSEND_ARTIFACTS", "0")) + 1):
        # The project's post-script copies the agent's outputs into the target
        # repository; --no-post-script skips it.
        if "--no-post-script" in argv:
            continue
        (target / "artifacts").mkdir(exist_ok=True)
        (target / "artifacts" / f"report-{i}.md").write_text(f"report {i}")

    if os.environ.get("FAKE_FULLSEND_ITERATIONS") == "2":
        it2 = run / "iteration-2"
        (it2 / "output").mkdir(parents=True)
        (it2 / "transcripts").mkdir()
        (it2 / "output.jsonl").write_text(json.dumps(
            {"type": "assistant", "requestId": "gen-3", "message": {
                "id": "msg_3", "model": "claude-opus-4-6", "role": "assistant",
                "content": [{"type": "text", "text": "Second iteration"}],
                "usage": {"input_tokens": 4, "output_tokens": 2}}}) + "\\n")
        (it2 / "transcripts" / "s1-agent-a1.jsonl").write_text(json.dumps(
            {"requestId": "gen-sub-2", "message": {"role": "assistant", "id": "msg_sub_2",
                         "model": "claude-haiku-4-5"}}) + "\\n")

    if os.environ.get("FAKE_FULLSEND_HANG_AFTER_RUN"):
        sys.stdout.flush()
        sys.stderr.flush()
        time.sleep(float(os.environ["FAKE_FULLSEND_HANG_AFTER_RUN"]))

    sys.exit(int(os.environ.get("FAKE_FULLSEND_EXIT", "0")))
''')


@pytest.fixture
def fake_bin(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "fullsend"
    script.write_text(f"#!{sys.executable}\n" + FAKE_FULLSEND)
    script.chmod(0o755)
    return bin_dir


@pytest.fixture
def fake_fullsend(fake_bin, tmp_path, monkeypatch):
    """Fake binary on PATH; returns the path its run record is written to."""
    record = tmp_path / "record.json"
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_FULLSEND_RECORD", str(record))
    for var in ("FAKE_FULLSEND_SLEEP", "FAKE_FULLSEND_EXIT", "FAKE_FULLSEND_ARTIFACTS",
                "FAKE_FULLSEND_NO_RUN", "FAKE_FULLSEND_HANG_AFTER_RUN",
                "FAKE_FULLSEND_ITERATIONS",
                "FAKE_FULLSEND_NO_IMAGE", "FAKE_FULLSEND_IMAGE",
                "FAKE_FULLSEND_CONSOLE", "FAKE_FULLSEND_CONSOLE_ERR",
                "FAKE_FULLSEND_RESULT_TEXT", "FAKE_FULLSEND_SECRET",
                "FAKE_FULLSEND_CALLS", "FAKE_FULLSEND_PREPARE_FAIL",
                "FAKE_FULLSEND_PREPARE_HANG", "FAKE_FULLSEND_CHILD_PID",
                "FAKE_FULLSEND_PREPARE_ERR_TEXT", "FAKE_FULLSEND_MASK",
                "FAKE_FULLSEND_NO_PREPARE", "FAKE_FULLSEND_PREPARE_JSON",
                "FAKE_FULLSEND_PREPARE_KIND", "FAKE_FULLSEND_PREPARE_HINT",
                "FAKE_FULLSEND_PREPARE_OUT_TEXT",
                "FAKE_FULLSEND_PREPARE_ECHO_ENV"):
        monkeypatch.delenv(var, raising=False)
    return record


def _run_dirs(ws):
    """Per-run (sandbox) directories fullsend wrote under the workspace."""
    return sorted((ws / ".fullsend-runs").glob("fs-sandbox-*"))


def _runner(tmp_path, **kwargs):
    fs_dir = tmp_path / "project" / ".fullsend"
    fs_dir.mkdir(parents=True, exist_ok=True)
    defaults = dict(agent="rfe-creator-eval", fullsend_dir=str(fs_dir))
    defaults.update(kwargs)
    return FullsendRunner(**defaults)


def _workspace(tmp_path):
    return _workspace_n(tmp_path, "ws")


def _workspace_n(tmp_path, name):
    ws = tmp_path / name
    ws.mkdir()
    return ws


class TestFullsendConfig:
    def _load(self, tmp_path, runner_block, extra=""):
        p = tmp_path / "eval.yaml"
        p.write_text(textwrap.dedent("""\
            name: t
            execution:
              skill: s
            """) + runner_block + extra)
        return EvalConfig.from_yaml(p)

    def test_fullsend_with_agent_loads(self, tmp_path):
        cfg = self._load(tmp_path, textwrap.dedent("""\
            runner:
              type: fullsend
              agent: rfe-creator-eval
              fullsend_dir: eval/.fullsend
              binary: /opt/fullsend
              extra_args: [--keep-sandbox, --no-post-script]
            """))
        assert cfg.runner.type == "fullsend"
        assert cfg.runner.agent == "rfe-creator-eval"
        assert cfg.runner.fullsend_dir == "eval/.fullsend"
        assert cfg.runner.binary == "/opt/fullsend"
        assert cfg.runner.extra_args == ["--keep-sandbox", "--no-post-script"]

    def test_defaults(self, tmp_path):
        cfg = self._load(tmp_path, "runner:\n  type: fullsend\n  agent: a\n")
        assert cfg.runner.fullsend_dir is None
        assert cfg.runner.binary is None
        assert cfg.runner.extra_args == []

    def test_missing_agent_names_the_field(self, tmp_path):
        with pytest.raises(ValueError, match=r"runner\.agent is required"):
            self._load(tmp_path, "runner:\n  type: fullsend\n")

    def test_unknown_runner_type_names_the_field(self, tmp_path):
        with pytest.raises(ValueError, match=r"runner\.type: unknown runner type 'nope'"):
            self._load(tmp_path, "runner:\n  type: nope\n")

    def test_non_string_runner_type_names_the_field(self, tmp_path):
        with pytest.raises(ValueError, match=r"runner\.type: unknown runner type"):
            self._load(tmp_path, "runner:\n  type: [a, b]\n")

    def test_unknown_step_runner_type_names_the_field(self, tmp_path):
        p = tmp_path / "eval.yaml"
        p.write_text(textwrap.dedent("""\
            name: t
            execution:
              steps:
                - id: one
                  skill: s
                  runner:
                    type: nope
            """))
        with pytest.raises(ValueError, match=r"execution\.steps\[0\]\.runner\.type"):
            EvalConfig.from_yaml(p)

    def test_fullsend_rejected_for_judge_agent_runner(self, tmp_path):
        with pytest.raises(ValueError, match=r"agent judge's runner"):
            self._load(tmp_path, "judges:\n  - name: j\n    prompt: grade\n"
                                 "    agent:\n      runner:\n        type: fullsend\n"
                                 "        agent: a\n")

    def test_fullsend_rejected_with_runner_backed_judge_model(self, tmp_path):
        with pytest.raises(ValueError, match=r"models\.judge.*SDK-backed"):
            self._load(tmp_path, "runner:\n  type: fullsend\n  agent: a\n"
                                 "models:\n  judge: runner:/opus\n"
                                 "judges:\n  - name: j\n    prompt: grade\n")

    def test_fullsend_rejected_with_runner_backed_per_judge_model(self, tmp_path):
        with pytest.raises(ValueError, match=r"judge 'j' model.*SDK-backed"):
            self._load(tmp_path, "runner:\n  type: fullsend\n  agent: a\n"
                                 "judges:\n  - name: j\n    prompt: grade\n"
                                 "    model: runner:/opus\n")

    def test_fullsend_accepts_sdk_backed_judge_model(self, tmp_path):
        cfg = self._load(tmp_path, "runner:\n  type: fullsend\n  agent: a\n"
                                   "models:\n  judge: anthropic:/claude-opus-4-1\n"
                                   "judges:\n  - name: j\n    prompt: grade\n")
        assert cfg.runner.type == "fullsend"

    def test_runner_backed_default_overridden_by_every_llm_judge_loads(self, tmp_path):
        cfg = self._load(tmp_path, "runner:\n  type: fullsend\n  agent: a\n"
                                   "models:\n  judge: runner:/opus\n"
                                   "judges:\n"
                                   "  - name: j\n    prompt: grade\n"
                                   "    model: anthropic:/claude-opus-4-1\n"
                                   "  - name: c\n    check: return True, 'ok'\n")
        assert cfg.runner.type == "fullsend"
        assert cfg.models.judge == "runner:/opus"

    def test_runner_backed_default_with_only_check_judges_loads(self, tmp_path):
        cfg = self._load(tmp_path, "runner:\n  type: fullsend\n  agent: a\n"
                                   "models:\n  judge: runner:/opus\n"
                                   "judges:\n  - name: c\n    check: return True, 'ok'\n")
        assert cfg.runner.type == "fullsend"

    def test_runner_backed_default_rejected_when_one_judge_inherits(self, tmp_path):
        with pytest.raises(ValueError, match=r"models\.judge.*SDK-backed"):
            self._load(tmp_path, "runner:\n  type: fullsend\n  agent: a\n"
                                 "models:\n  judge: runner:/opus\n"
                                 "judges:\n"
                                 "  - name: j\n    prompt: grade\n"
                                 "    model: anthropic:/claude-opus-4-1\n"
                                 "  - name: k\n    prompt: grade again\n")

    def test_fullsend_rejected_with_execution_prompt(self, tmp_path):
        p = tmp_path / "eval.yaml"
        p.write_text("name: t\nexecution:\n  prompt: hello\n"
                     "runner:\n  type: fullsend\n  agent: a\n")
        with pytest.raises(ValueError, match=r"execution\.prompt"):
            EvalConfig.from_yaml(p)

    def test_relative_binary_with_separator_resolves_against_project_root(
            self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        cfg = self._load(tmp_path, "runner:\n  type: fullsend\n  agent: a\n"
                                   "  binary: bin/fullsend\n")
        runner = FullsendRunner.from_config(cfg)
        assert runner._binary == str((tmp_path / "bin" / "fullsend").resolve())

    def test_term_grace_configurable(self, tmp_path):
        cfg = self._load(tmp_path, "runner:\n  type: fullsend\n  agent: a\n"
                                   "  term_grace_s: 45\n")
        assert FullsendRunner.from_config(cfg)._term_grace_s == 45.0
        assert FullsendRunner(agent="a")._term_grace_s == fullsend_mod._DEFAULT_TERM_GRACE_S
        assert FullsendRunner(agent="a", term_grace_s=0)._term_grace_s == 0.0
        with pytest.raises(ValueError, match="term_grace_s"):
            self._load(tmp_path, "runner:\n  type: fullsend\n  agent: a\n"
                                 "  term_grace_s: 0\n")

    def test_extra_args_must_be_list_of_strings(self, tmp_path):
        with pytest.raises(ValueError, match=r"runner\.extra_args must be a list"):
            self._load(tmp_path, "runner:\n  type: fullsend\n  agent: a\n"
                                 "  extra_args: --debug\n")

    def test_from_config_resolves_fullsend_dir_against_project_root(
            self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        cfg = self._load(tmp_path, "runner:\n  type: fullsend\n  agent: a\n"
                                   "  effort: high\n",
                         extra="execution:\n  skill: s\n  env:\n    K: v\n")
        runner = FullsendRunner.from_config(cfg, subagent_model="sonnet")
        assert runner._fullsend_dir == str((tmp_path / ".fullsend").resolve())
        assert runner._binary == "fullsend"
        assert runner._effort == "high"
        assert runner._subagent_model == "sonnet"
        assert runner._execution_env == {"K": "v"}

    def test_registered(self):
        assert RUNNERS["fullsend"] is FullsendRunner
        assert issubclass(FullsendRunner, EvalRunner)
        assert FullsendRunner(agent="a").name == "fullsend"

    def test_no_harbor_equivalent(self):
        from agent_eval.harbor.run import _RUNNER_TO_HARBOR_AGENT
        assert set(RUNNERS) == set(_RUNNER_TO_HARBOR_AGENT)
        assert "fullsend" in _RUNNER_TO_HARBOR_AGENT
        assert _RUNNER_TO_HARBOR_AGENT["fullsend"] is None

    def test_runner_type_registry_matches_runners(self):
        from agent_eval.config import RUNNER_TYPES
        assert set(RUNNER_TYPES) == set(RUNNERS)

    def test_constructor_requires_agent(self):
        with pytest.raises(ValueError, match="runner.agent"):
            FullsendRunner(agent=None)


class TestFullsendExecute:
    def test_command_line(self, tmp_path, fake_fullsend):
        ws = _workspace(tmp_path)
        runner = _runner(tmp_path, extra_args=["--keep-sandbox", "--debug"])
        result = runner.execute(target="rfe.create", args="--headless", workspace=ws,
                                model="opus", timeout_s=60)
        assert result.exit_code == 0, result.stderr
        rec = json.loads(fake_fullsend.read_text())
        argv = rec["argv"]
        assert argv == [
            "run", "rfe-creator-eval",
            "--fullsend-dir", str((tmp_path / "project" / ".fullsend").resolve()),
            "--target-repo", str(ws.resolve()),
            "--model", "opus",
            "--output-dir", str(ws.resolve() / ".fullsend-runs"),
            "--keep-sandbox", "--debug",
        ]
        assert "--env-file" not in argv
        assert rec["cwd"] == str(ws.resolve())

    def test_environment_content(self, tmp_path, fake_fullsend, monkeypatch):
        monkeypatch.setenv("CALLER_SECRET", "from-caller")
        monkeypatch.setenv("_AGENT_EVAL_BOOTSTRAP_DONE", "1")   # the harness process always has it
        monkeypatch.delenv("AGENT_EVAL_HARNESS_ROOT", raising=False)
        ws = _workspace(tmp_path)
        runner = _runner(
            tmp_path,
            execution_env={"JIRA_URL": "https://jira.example", "FWD": "$CALLER_SECRET",
                           "MISSING": "$NOT_SET_ANYWHERE_123"},
            runner_env={"GOOGLE_CLOUD_PROJECT": "proj"},
            subagent_model="claude-sonnet-4-6", effort="high")
        args = '--priority high "a $quoted\\ prompt"\nsecond line'
        runner.execute(target="rfe.create", args=args, workspace=ws, model="opus",
                       timeout_s=60, extra_env={"HOOK_VAR": "hooked"})
        rec = json.loads(fake_fullsend.read_text())
        env = rec["env"]
        assert env["FULLSEND_TASK"] == f"/rfe.create {args}"
        assert env["AGENT_EVAL_SUBAGENT_MODEL"] == "claude-sonnet-4-6"
        assert "AGENT_EVAL_EFFORT" not in env
        assert rec["argv"][rec["argv"].index("--effort") + 1] == "high"
        assert env["JIRA_URL"] == "https://jira.example"
        assert env["FWD"] == "from-caller"
        assert "MISSING" not in env
        assert env["GOOGLE_CLOUD_PROJECT"] == "proj"
        assert env["HOOK_VAR"] == "hooked"
        assert rec["env_task"] == f"/rfe.create {args}"
        # Inheriting the whole environment must not inherit the per-process
        # bootstrap sentinel (every skill script would skip activation), and
        # the real checkout is named for staged copies of agent_eval.
        from agent_eval._bootstrap import harness_root
        assert "_AGENT_EVAL_BOOTSTRAP_DONE" not in env
        assert env["AGENT_EVAL_HARNESS_ROOT"] == harness_root()

    def test_unset_model_and_effort_pass_nothing(self, tmp_path, fake_fullsend,
                                                 monkeypatch):
        monkeypatch.delenv("AGENT_EVAL_SUBAGENT_MODEL", raising=False)
        ws = _workspace(tmp_path)
        _runner(tmp_path).execute(target="s", args="", workspace=ws, model="",
                                  timeout_s=60)
        rec = json.loads(fake_fullsend.read_text())
        assert rec["env"]["FULLSEND_TASK"] == "/s"
        assert "AGENT_EVAL_SUBAGENT_MODEL" not in rec["env"]
        assert "AGENT_EVAL_EFFORT" not in rec["env"]
        assert "--effort" not in rec["argv"]
        assert "--model" not in rec["argv"]

    def test_braced_env_reference_resolved(self, tmp_path, fake_fullsend, monkeypatch):
        monkeypatch.setenv("CALLER_SECRET", "from-caller")
        ws = _workspace(tmp_path)
        _runner(tmp_path, execution_env={"FWD": "${CALLER_SECRET}"}).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert json.loads(fake_fullsend.read_text())["env"]["FWD"] == "from-caller"

    def test_subagent_model_warns_when_agent_does_not_reference_it(
            self, tmp_path, fake_fullsend, capsys):
        ws = _workspace(tmp_path)
        runner = _runner(tmp_path, subagent_model="sonnet")
        runner.execute(target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert "AGENT_EVAL_SUBAGENT_MODEL" in capsys.readouterr().out
        (tmp_path / "project" / ".fullsend" / "agent.md").write_text(
            "CLAUDE_CODE_SUBAGENT_MODEL=${AGENT_EVAL_SUBAGENT_MODEL}")
        runner.execute(target="s", args="", workspace=_workspace_n(tmp_path, "ws2"),
                       model="m", timeout_s=60)
        assert "WARNING" not in capsys.readouterr().out

    def test_workspace_settings_stripped_of_host_only_keys(self, tmp_path, fake_fullsend):
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        (ws / ".claude" / "settings.json").write_text(json.dumps({
            "env": {"SECRET": "x"},
            "hooks": {"PreToolUse": [{"hooks": [{
                "command": f"python3 '{ws}/hooks/tools.py'"}]}]},
            "permissions": {"allow": ["Bash(ls)"],
                            "additionalDirectories": ["/host/dir"]},
            "model": "opus",
        }))
        _runner(tmp_path).execute(target="s", args="", workspace=ws, model="m",
                                  timeout_s=60)
        uploaded = json.loads(json.loads(fake_fullsend.read_text())["settings"])
        assert "env" not in uploaded and "hooks" not in uploaded
        assert uploaded["permissions"] == {"allow": ["Bash(ls)"]}
        assert uploaded["model"] == "opus"

    def test_workspace_settings_restored_after_run(self, tmp_path, fake_fullsend):
        """A later non-fullsend pipeline step shares the workspace and still
        needs the hooks, env and directory grants the sanitiser strips."""
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        original = json.dumps({
            "env": {"SECRET": "x"},
            "hooks": {"PreToolUse": [{"hooks": [{
                "command": f"python3 '{ws}/hooks/tools.py'"}]}]},
            "permissions": {"allow": ["Bash(ls)"],
                            "additionalDirectories": ["/host/dir"]},
        }, indent=4)
        settings = ws / ".claude" / "settings.json"
        settings.write_text(original)
        _runner(tmp_path).execute(target="s", args="", workspace=ws, model="m",
                                  timeout_s=60)
        uploaded = json.loads(json.loads(fake_fullsend.read_text())["settings"])
        assert "hooks" not in uploaded  # the run itself saw the sanitised file
        assert settings.read_text() == original

    def test_settings_alias_is_materialised_sanitised(self, tmp_path, fake_fullsend):
        """A workspace link to .claude/settings.json is copied as a regular file
        (the workspace is an allowed root); sanitising runs first, so the copy
        never carries the host-only env, hooks or directory grants."""
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        original = json.dumps({
            "env": {"SECRET": "x"},
            "hooks": {"PreToolUse": [{"hooks": [{
                "command": f"python3 '{ws}/hooks/tools.py'"}]}]},
            "permissions": {"allow": ["Bash(ls)"],
                            "additionalDirectories": ["/host/dir"]},
            "model": "opus",
        }, indent=4)
        settings = ws / ".claude" / "settings.json"
        settings.write_text(original)
        (ws / "backup.json").symlink_to(Path(".claude") / "settings.json")
        (ws / ".claude" / "alias.json").symlink_to("settings.json")

        result = _runner(tmp_path).execute(target="s", args="", workspace=ws,
                                           model="m", timeout_s=60)

        assert result.exit_code == 0
        for copy in (ws / "backup.json", ws / ".claude" / "alias.json"):
            assert copy.is_file() and not copy.is_symlink()
            uploaded = json.loads(copy.read_text())
            assert "env" not in uploaded and "hooks" not in uploaded
            assert uploaded["permissions"] == {"allow": ["Bash(ls)"]}
            assert uploaded["model"] == "opus"
        # Only the canonical file gets its host-only keys back after the run.
        assert settings.read_text() == original

    def test_workspace_settings_restored_when_launch_fails(self, tmp_path):
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        original = json.dumps({"hooks": {"PreToolUse": []}, "model": "opus"})
        settings = ws / ".claude" / "settings.json"
        settings.write_text(original)
        result = _runner(tmp_path, binary=str(tmp_path / "no-such-fullsend")).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == -1
        assert settings.read_text() == original

    def test_restore_reapplies_original_mode_not_post_run_mode(
            self, tmp_path, monkeypatch):
        """The run leaves a world-readable settings file; the restored one
        must carry the mode it had before the run, not the loosened one."""
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        settings = ws / ".claude" / "settings.json"
        settings.write_text(json.dumps({"env": {"SECRET": "x"}}))
        settings.chmod(0o600)
        original_mode = settings.stat().st_mode & 0o777

        def loosen(self, *args, **kwargs):
            settings.chmod(0o644)
            return fullsend_mod.RunResult(
                exit_code=0, stdout="", stderr="", duration_s=0.0)

        monkeypatch.setattr(FullsendRunner, "_launch", loosen)
        _runner(tmp_path).execute(target="s", args="", workspace=ws, model="m",
                                  timeout_s=60)
        assert json.loads(settings.read_text()) == {"env": {"SECRET": "x"}}
        assert settings.stat().st_mode & 0o777 == original_mode == 0o600

    def test_restore_falls_back_to_owner_only_when_mode_unknown(self, tmp_path):
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        settings = ws / ".claude" / "settings.json"
        settings.write_text("{}")
        settings.chmod(0o644)  # post-run mode must not leak into the restore
        fullsend_mod._restore_settings(ws, (b'{"env": {}}', None))
        assert settings.stat().st_mode & 0o777 == 0o600

    def test_restore_does_not_write_through_a_settings_symlink(self, tmp_path):
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        artifact = ws / "artifact.txt"
        artifact.write_text("artifact")
        settings = ws / ".claude" / "settings.json"
        settings.symlink_to(artifact)
        fullsend_mod._restore_settings(ws, (b'{"env": {"K": "literal-secret"}}', 0o600))
        assert artifact.read_text() == "artifact"
        assert not settings.is_symlink()
        assert settings.read_bytes() == b'{"env": {"K": "literal-secret"}}'

    def test_restore_refuses_a_claude_dir_symlink(self, tmp_path, capsys):
        ws = _workspace(tmp_path)
        outside = tmp_path / "outside"
        outside.mkdir()
        (ws / ".claude").symlink_to(outside)
        fullsend_mod._restore_settings(ws, (b'{"env": {"K": "literal-secret"}}', 0o600))
        assert list(outside.iterdir()) == []
        assert "could not restore" in capsys.readouterr().out

    def test_restore_leaves_no_temp_file_behind(self, tmp_path):
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        fullsend_mod._restore_settings(ws, (b"{}", 0o600))
        assert [p.name for p in (ws / ".claude").iterdir()] == ["settings.json"]

    def test_second_run_does_not_upload_first_runs_files(self, tmp_path, fake_fullsend):
        ws = _workspace(tmp_path)
        runner = _runner(tmp_path)
        runner.execute(target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert any(ws.glob(".fullsend-runs/*/metrics.json"))
        runner.execute(target="s", args="", workspace=ws, model="m", timeout_s=60)
        uploaded = json.loads(fake_fullsend.read_text())["uploaded"]
        assert not [f for f in uploaded if f.startswith(".fullsend-runs")]

    def test_no_post_script_is_a_failed_case(self, tmp_path, fake_fullsend):
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, extra_args=["--no-post-script"]).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == -1
        assert "post-script" in result.stderr
        assert not fake_fullsend.exists()

    def test_no_post_script_with_value_is_a_failed_case(self, tmp_path, fake_fullsend):
        """``--no-post-script=true`` skips the post-script just like the bare
        flag; the exact-membership guard used to let it through."""
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, extra_args=["--no-post-script=true"]).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == -1
        assert "post-script" in result.stderr
        assert not fake_fullsend.exists()

    def test_no_post_script_false_is_accepted(self, tmp_path, fake_fullsend):
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, extra_args=["--no-post-script=false"]).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == 0
        assert "--no-post-script=false" in json.loads(fake_fullsend.read_text())["argv"]

    def test_project_hooks_kept_harness_hooks_stripped(self, tmp_path, fake_fullsend):
        """The sanitiser removes only the harness's own hook entries (commands
        that run a script from the workspace's hooks/ directory) and keeps
        the project's hooks workspace.py carried over, as production loads
        them."""
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        project_stop = {"hooks": [{"type": "command",
                                   "command": "python3 scripts/pipeline_state.py stop-guard"}]}
        project_start = {"matcher": "compact",
                         "hooks": [{"type": "command",
                                    "command": "python3 scripts/pipeline_state.py post-compact-hook"}]}
        original = json.dumps({
            "env": {"SECRET": "x"},
            "hooks": {
                "SubagentStop": [{"hooks": [{
                    "type": "command",
                    "command": f"python3 '{ws}/hooks/subagent_stop.py'"}]}],
                "PreToolUse": [{"matcher": "WebFetch", "hooks": [{
                    "type": "command",
                    "command": f"python3 '{ws}/hooks/tools.py'"}]}],
                "Stop": [project_stop],
                "SessionStart": [project_start],
            },
            "permissions": {"allow": ["Bash(ls)"],
                            "additionalDirectories": ["/host/dir"]},
            "model": "opus",
        }, indent=4)
        settings = ws / ".claude" / "settings.json"
        settings.write_text(original)
        settings.chmod(0o600)

        result = _runner(tmp_path).execute(target="s", args="", workspace=ws,
                                           model="m", timeout_s=60)

        assert result.exit_code == 0
        uploaded = json.loads(json.loads(fake_fullsend.read_text())["settings"])
        assert uploaded["hooks"] == {"Stop": [project_stop],
                                     "SessionStart": [project_start]}
        assert "env" not in uploaded
        assert uploaded["permissions"] == {"allow": ["Bash(ls)"]}
        assert uploaded["model"] == "opus"
        assert settings.read_text() == original
        assert settings.stat().st_mode & 0o777 == 0o600

    def test_all_harness_hooks_means_no_hooks_key(self, tmp_path, fake_fullsend):
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        (ws / ".claude" / "settings.json").write_text(json.dumps({
            "hooks": {
                "SubagentStop": [{"hooks": [{
                    "type": "command",
                    "command": f"python3 '{ws}/hooks/subagent_stop.py'"}]}],
                "PreToolUse": [
                    {"matcher": "WebFetch", "hooks": [{
                        "type": "command", "command": f"python3 {ws}/hooks/tools.py"}]},
                    {"matcher": "Bash", "hooks": [{
                        "type": "command", "command": f"python3 {ws}/hooks/tools.py"}]},
                ],
            },
            "model": "opus",
        }))
        _runner(tmp_path).execute(target="s", args="", workspace=ws, model="m",
                                  timeout_s=60)
        uploaded = json.loads(json.loads(fake_fullsend.read_text())["settings"])
        assert "hooks" not in uploaded
        assert uploaded == {"model": "opus"}

    def test_project_hooks_only_leave_settings_untouched(self, tmp_path, fake_fullsend):
        """Nothing host-only to strip: the file is uploaded as written and the
        sanitiser reports no change (no restore write)."""
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        content = {"hooks": {"Stop": [{"hooks": [{
            "type": "command", "command": "python3 scripts/pipeline_state.py stop-guard"}]}]}}
        (ws / ".claude" / "settings.json").write_text(json.dumps(content))
        assert fullsend_mod._sanitize_settings(ws) is None
        _runner(tmp_path).execute(target="s", args="", workspace=ws, model="m",
                                  timeout_s=60)
        uploaded = json.loads(json.loads(fake_fullsend.read_text())["settings"])
        assert uploaded == content

    @pytest.mark.parametrize("command, harness", [
        ("python3 '{ws}/hooks/subagent_stop.py'", True),
        ("python3 {ws}/hooks/tools.py", True),
        ("python3 'unterminated {ws}/hooks/tools.py", True),
        ("/usr/bin/python3 scripts/guard.py", False),
        ("python3 scripts/guard.py /tmp/state", False),
        ("python3 scripts/x.py > /dev/null 2>&1", False),
        ("python3 scripts/pipeline_state.py stop-guard", False),
        ("$CLAUDE_PROJECT_DIR/scripts/guard.sh", False),
        ("bash -c 'echo a/b'", False),
        ("python3 'unterminated /abs/path", False),
        ("python3 {ws}/scripts/hooks/tools.py", False),
        ("python3 {ws}/hooksy/tools.py", False),
    ])
    def test_harness_hook_rule(self, tmp_path, command, harness):
        ws = tmp_path / "ws"
        ws.mkdir()
        group = {"hooks": [{"type": "command",
                            "command": command.format(ws=ws)}]}
        assert fullsend_mod._is_harness_hook(group, ws) is harness
        # A prompt-type handler (no command) is never the harness's.
        assert fullsend_mod._is_harness_hook(
            {"hooks": [{"type": "prompt", "prompt": "check"}]}, ws) is False

    def test_harness_hook_under_unresolved_workspace_path(self, tmp_path):
        """workspace.py may have written the path before symlink resolution:
        a command naming the workspace through a link is still the harness's."""
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real)
        group = {"hooks": [{"type": "command",
                            "command": f"python3 '{link}/hooks/tools.py'"}]}
        assert fullsend_mod._is_harness_hook(group, real) is True
        assert fullsend_mod._is_harness_hook(group, link) is True

    def test_project_hooks_with_absolute_tokens_kept(self, tmp_path, fake_fullsend):
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        kept = [
            {"hooks": [{"type": "command",
                        "command": "/usr/bin/python3 scripts/guard.py"}]},
            {"hooks": [{"type": "command",
                        "command": "python3 scripts/guard.py /tmp/state"}]},
            {"hooks": [{"type": "command",
                        "command": "python3 scripts/x.py > /dev/null 2>&1"}]},
        ]
        (ws / ".claude" / "settings.json").write_text(json.dumps({"hooks": {
            "Stop": [*kept, {"hooks": [{
                "type": "command",
                "command": f"python3 '{ws}/hooks/subagent_stop.py'"}]}]}}))
        _runner(tmp_path).execute(target="s", args="", workspace=ws, model="m",
                                  timeout_s=60)
        uploaded = json.loads(json.loads(fake_fullsend.read_text())["settings"])
        assert uploaded["hooks"] == {"Stop": kept}

    def test_symlink_copy_failure_becomes_run_result(
            self, tmp_path, fake_fullsend, monkeypatch):
        def boom(*a, **k):
            raise OSError("disk full")
        monkeypatch.setattr(fullsend_mod, "materialize_symlinks", boom)
        result = _runner(tmp_path).execute(
            target="s", args="", workspace=_workspace(tmp_path), model="m",
            timeout_s=60)
        assert result.exit_code == -1
        assert "disk full" in result.stderr

    def test_symlinks_materialized_before_run(self, tmp_path, fake_fullsend):
        outside = tmp_path / "project" / "scripts"
        outside.mkdir(parents=True)
        (outside / "helper.sh").write_text("echo hi")
        (outside / ".git").mkdir()
        (outside / ".git" / "HEAD").write_text("ref")
        skills = tmp_path / "project" / ".claude" / "skills"
        (skills / "my-skill").mkdir(parents=True)
        (skills / "my-skill" / "SKILL.md").write_text("# skill")
        (tmp_path / "project" / "CLAUDE.md").write_text("# project")

        ws = _workspace(tmp_path)
        (ws / "scripts").symlink_to(outside.resolve())
        (ws / "CLAUDE.md").symlink_to((tmp_path / "project" / "CLAUDE.md").resolve())
        (ws / "dangling").symlink_to(tmp_path / "does-not-exist")
        (ws / ".claude").mkdir()
        (ws / ".claude" / "settings.json").write_text("{}")
        (ws / ".claude" / "skills").symlink_to(skills.resolve())

        _runner(tmp_path, allowed_roots=[tmp_path / "project"]).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        rec = json.loads(fake_fullsend.read_text())
        assert rec["symlinks"] == []
        assert rec["scripts_is_dir"] is True
        assert rec["scripts_files"] == ["helper.sh"]
        assert not (ws / "scripts").is_symlink()
        assert not (ws / "scripts" / ".git").exists()
        assert (ws / "CLAUDE.md").read_text() == "# project"
        assert not (ws / "dangling").exists() and not (ws / "dangling").is_symlink()
        assert (ws / ".claude" / "skills" / "my-skill" / "SKILL.md").is_file()
        assert not (ws / ".claude" / "skills").is_symlink()
        # The project root is untouched.
        assert (outside / ".git" / "HEAD").exists()
        assert sorted(p.name for p in outside.iterdir()) == [".git", "helper.sh"]

    def test_relative_symlink_inside_isolated_workspace_survives(
            self, tmp_path, fake_fullsend):
        ws = _workspace(tmp_path)
        (ws / "data").mkdir()
        (ws / "data" / "note.txt").write_text("note")
        (ws / "alias.txt").symlink_to("data/note.txt")

        _runner(tmp_path, allowed_roots=[tmp_path / "project"]).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert not (ws / "alias.txt").is_symlink()
        assert (ws / "alias.txt").read_text() == "note"

    def test_no_allowed_roots_is_an_empty_allowlist(self, tmp_path, fake_fullsend):
        outside = tmp_path / "outside.txt"
        outside.write_text("host file")
        ws = _workspace(tmp_path)
        (ws / "leak.txt").symlink_to(outside)

        _runner(tmp_path).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert not (ws / "leak.txt").exists()
        assert not (ws / "leak.txt").is_symlink()

    def test_unrestricted_symlink_copy_is_an_explicit_opt_in(
            self, tmp_path, fake_fullsend):
        outside = tmp_path / "outside.txt"
        outside.write_text("host file")
        ws = _workspace(tmp_path)
        (ws / "leak.txt").symlink_to(outside)

        _runner(tmp_path, unrestricted_symlink_copy=True).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert (ws / "leak.txt").read_text() == "host file"
        assert not (ws / "leak.txt").is_symlink()

    def test_run_result_mapping(self, tmp_path, fake_fullsend):
        ws = _workspace(tmp_path)
        result = _runner(tmp_path).execute(target="s", args="", workspace=ws,
                                           model="opus", timeout_s=60)
        (run_dir,) = _run_dirs(ws)
        stream = (run_dir / "iteration-1" / "output.jsonl").read_text()
        assert result.exit_code == 0
        assert result.stdout == stream
        assert "Running agent: rfe-creator-eval" in result.stderr
        assert "fullsend console stderr" in result.stderr
        # metrics.json wins for the headline numbers.
        assert result.cost_usd == 0.42
        assert result.token_usage == {
            "input": 1200, "output": 340, "cache_read": 900, "cache_create": 50}
        assert result.num_turns == 7
        assert result.resolved_model == "claude-opus-4-6"
        # extract_usage over the stream.
        assert result.models_used == ["claude-opus-4-6"]
        assert result.per_model_usage["claude-opus-4-6"]["cost_usd"] == 0.11
        assert result.per_model_turns == {"claude-opus-4-6": 2, "claude-haiku-4-5": 1}
        assert result.message_ids == ["msg_1", "msg_2", "msg_sub_1"]
        assert result.generation_ids == ["gen-1", "gen-2", "gen-sub-1"]
        # Subagent transcripts copied; non-agent transcripts are not.
        assert sorted(p.name for p in (ws / "subagents").iterdir()) == ["s1-agent-a1.jsonl"]
        # Hook block events from run-telemetry.jsonl.
        assert result.permission_denials == [{
            "tool_name": "Bash", "tool_use_id": "toolu_9", "tool_input": {},
            "reason": "Tirith: curl | sh"}]
        raw = result.raw_output
        assert raw["token_usage"]["cache_read"] == 900
        assert raw["token_usage"]["cache_creation"] == 50
        assert raw["tool_calls"] == 4
        assert raw["iterations"] == 1
        assert raw["security_files"] == 1

    def test_all_iterations_mapped(self, tmp_path, fake_fullsend, monkeypatch):
        monkeypatch.setenv("FAKE_FULLSEND_ITERATIONS", "2")
        ws = _workspace(tmp_path)
        result = _runner(tmp_path).execute(target="s", args="", workspace=ws,
                                           model="m", timeout_s=60)
        assert "Working" in result.stdout and "Second iteration" in result.stdout
        assert result.message_ids == ["msg_1", "msg_2", "msg_3", "msg_sub_1", "msg_sub_2"]
        assert result.generation_ids == [
            "gen-1", "gen-2", "gen-3", "gen-sub-1", "gen-sub-2"]
        assert sorted(p.name for p in (ws / "subagents").iterdir()) == [
            "it2-s1-agent-a1.jsonl", "s1-agent-a1.jsonl"]

    def test_nonzero_exit_propagates(self, tmp_path, fake_fullsend, monkeypatch):
        monkeypatch.setenv("FAKE_FULLSEND_EXIT", "3")
        ws = _workspace(tmp_path)
        result = _runner(tmp_path).execute(target="s", args="", workspace=ws,
                                           model="m", timeout_s=60)
        assert result.exit_code == 3
        assert result.cost_usd == 0.42

    def test_timeout(self, tmp_path, fake_fullsend, monkeypatch):
        monkeypatch.setenv("FAKE_FULLSEND_SLEEP", "30")
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, term_grace_s=2).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=1)
        assert result.exit_code == -1
        assert "Timed out" in result.stderr
        assert result.duration_s < 20

    def test_timeout_keeps_run_data_already_on_disk(
            self, tmp_path, fake_fullsend, monkeypatch):
        monkeypatch.setenv("FAKE_FULLSEND_HANG_AFTER_RUN", "30")
        monkeypatch.setenv("FAKE_FULLSEND_ARTIFACTS", "1")
        ws = _workspace(tmp_path)
        runner = _runner(tmp_path, term_grace_s=2)
        result = runner.execute(target="s", args="", workspace=ws,
                                model="m", timeout_s=3)
        assert result.exit_code == -1
        assert "Timed out" in result.stderr
        assert result.cost_usd == 0.42
        assert result.num_turns == 7
        assert "Working" in result.stdout
        assert (ws / "artifacts" / "report-1.md").read_text() == "report 1"
        assert (ws / "subagents" / "s1-agent-a1.jsonl").is_file()

    def test_missing_metrics_counts_transcript_only_subagent_turns(self, tmp_path):
        ws = _workspace(tmp_path)
        out = ws / ".fullsend-runs"
        it = out / "fs-sandbox-1" / "iteration-1"
        (it / "transcripts").mkdir(parents=True)
        (it / "output.jsonl").write_text(json.dumps(
            {"type": "assistant", "message": {
                "id": "msg_1", "model": "claude-opus-4-6", "role": "assistant",
                "content": [{"type": "text", "text": "Working"}],
                "usage": {"input_tokens": 10, "output_tokens": 5}}}) + "\n")
        (it / "transcripts" / "s1-agent-a1.jsonl").write_text(json.dumps(
            {"message": {"role": "assistant", "id": "msg_sub_1",
                         "model": "claude-haiku-4-5"}}) + "\n")
        result = _runner(tmp_path)._map_run_dir(
            out, ws, exit_code=-1, console_stdout="", console_stderr="",
            duration=1.0)
        assert result.per_model_turns == {"claude-opus-4-6": 1, "claude-haiku-4-5": 1}
        assert result.num_turns == 2

    def test_missing_binary(self, tmp_path):
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, binary=str(tmp_path / "no-such-fullsend")).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=10)
        assert result.exit_code == -1
        assert result.stderr

    def test_no_run_dir(self, tmp_path, monkeypatch):
        bin_dir = tmp_path / "bin2"
        bin_dir.mkdir()
        script = bin_dir / "fullsend"
        script.write_text("#!/bin/sh\necho 'Error: resolving agent' >&2\nexit 1\n")
        script.chmod(0o755)
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, binary=str(script)).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=10)
        assert result.exit_code == 1
        assert result.stdout == ""
        assert "resolving agent" in result.stderr
        assert result.cost_usd is None
        assert result.permission_denials == []

    def test_prompt_mode_unsupported(self, tmp_path):
        with pytest.raises(ValueError, match="prompt mode"):
            _runner(tmp_path).execute(target=None, args="hello",
                                      workspace=_workspace(tmp_path), model="m")


class TestInvocationScoping:
    def test_failed_invocation_does_not_inherit_previous_run(
            self, tmp_path, fake_fullsend, monkeypatch):
        ws = _workspace(tmp_path)
        runner = _runner(tmp_path)
        first = runner.execute(target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert first.cost_usd == 0.42
        assert first.per_model_turns == {"claude-opus-4-6": 2, "claude-haiku-4-5": 1}

        monkeypatch.setenv("FAKE_FULLSEND_NO_RUN", "1")
        second = runner.execute(target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert second.exit_code == 1
        assert second.stdout == ""
        assert second.cost_usd is None
        assert second.num_turns is None
        assert second.models_used is None
        assert second.message_ids == []
        assert len(_run_dirs(ws)) == 1

    def test_message_ids_do_not_accumulate_across_invocations(
            self, tmp_path, fake_fullsend):
        ws = _workspace(tmp_path)
        runner = _runner(tmp_path)
        runner.execute(target="s", args="", workspace=ws, model="m", timeout_s=60)
        again = runner.execute(target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert again.message_ids == ["msg_1", "msg_2", "msg_sub_1"]


class TestArtifactsViaPostScript:
    def test_artifacts_reach_workspace_through_post_script(
            self, tmp_path, fake_fullsend, monkeypatch):
        monkeypatch.setenv("FAKE_FULLSEND_ARTIFACTS", "2")
        ws = _workspace(tmp_path)
        _runner(tmp_path).execute(target="s", args="", workspace=ws, model="m",
                                  timeout_s=60)
        assert (ws / "artifacts" / "report-1.md").read_text() == "report 1"
        assert (ws / "artifacts" / "report-2.md").read_text() == "report 2"
        # agent-result.json stays in fullsend's own export, not the workspace.
        (sandbox,) = _run_dirs(ws)
        assert (sandbox / "iteration-1" / "output" / "agent-result.json").is_file()
        assert not (ws / "agent-result.json").exists()

    def test_iteration_output_is_not_read_as_the_repository(
            self, tmp_path, fake_fullsend):
        ws = _workspace(tmp_path)
        _runner(tmp_path).execute(target="s", args="", workspace=ws, model="m",
                                  timeout_s=60)
        assert not (ws / "agent-result.json").exists()
        assert not hasattr(FullsendRunner, "_restore_outputs")


class TestTranscriptCopyContainment:
    def _transcripts(self, tmp_path):
        src = tmp_path / "transcripts"
        src.mkdir()
        (src / "s1-agent-a1.jsonl").write_text("new")
        return src

    def test_destination_file_symlink_not_followed(self, tmp_path):
        src = self._transcripts(tmp_path)
        ws = tmp_path / "ws"
        (ws / "subagents").mkdir(parents=True)
        victim = tmp_path / "victim"
        victim.write_text("keep")
        (ws / "subagents" / "s1-agent-a1.jsonl").symlink_to(victim)
        fullsend_mod._copy_subagent_transcripts(src, ws / "subagents", ws)
        assert victim.read_text() == "keep"

    def test_destination_directory_with_nested_symlink_not_followed(self, tmp_path):
        src = self._transcripts(tmp_path)
        ws = tmp_path / "ws"
        dest_dir = ws / "subagents" / "s1-agent-a1.jsonl"
        dest_dir.mkdir(parents=True)
        victim = tmp_path / "victim"
        victim.write_text("keep")
        (dest_dir / "s1-agent-a1.jsonl").symlink_to(victim)
        fullsend_mod._copy_subagent_transcripts(src, ws / "subagents", ws)
        assert victim.read_text() == "keep"

    def test_destination_directory_symlink_not_followed(self, tmp_path):
        src = self._transcripts(tmp_path)
        ws = tmp_path / "ws"
        ws.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (ws / "subagents").symlink_to(outside)
        fullsend_mod._copy_subagent_transcripts(src, ws / "subagents", ws)
        assert list(outside.iterdir()) == []

    def test_source_directory_symlink_not_followed(self, tmp_path):
        real = self._transcripts(tmp_path)
        link = tmp_path / "linked"
        link.symlink_to(real)
        ws = tmp_path / "ws"
        ws.mkdir()
        fullsend_mod._copy_subagent_transcripts(link, ws / "subagents", ws)
        assert not (ws / "subagents").exists()

    def test_regular_copy_still_works(self, tmp_path):
        src = self._transcripts(tmp_path)
        ws = tmp_path / "ws"
        ws.mkdir()
        fullsend_mod._copy_subagent_transcripts(src, ws / "subagents", ws)
        assert (ws / "subagents" / "s1-agent-a1.jsonl").read_text() == "new"

    def test_read_only_source_can_still_be_redacted(self, tmp_path):
        src = self._transcripts(tmp_path)
        source = src / "s1-agent-a1.jsonl"
        source.write_text("::add-mask::readonly-secret\nreadonly-secret\n")
        source.chmod(0o444)
        ws = tmp_path / "ws"
        ws.mkdir()
        fullsend_mod._copy_subagent_transcripts(src, ws / "subagents", ws)
        copied = ws / "subagents" / "s1-agent-a1.jsonl"
        assert copied.read_text() == "::add-mask::***\n***\n"


class TestMaterializeSymlinks:
    def test_nested_relative_symlinks_preserved(self, tmp_path):
        project = tmp_path / "project"
        (project / "agent_eval").mkdir(parents=True)
        (project / "agent_eval" / "mod.py").write_text("x = 1")
        scripts = project / "skills" / "eval-run" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "run.py").write_text("print()")
        (scripts / "agent_eval").symlink_to("../../../agent_eval")
        (scripts / "dangling").symlink_to("../../../nope")

        ws = _workspace(tmp_path)
        (ws / "skills").symlink_to(project / "skills")
        materialize_symlinks(ws, [project.resolve()])

        copied = ws / "skills" / "eval-run" / "scripts"
        assert not (ws / "skills").is_symlink()
        assert not (copied / "agent_eval").is_symlink()
        assert (copied / "agent_eval" / "mod.py").read_text() == "x = 1"
        assert (copied / "run.py").is_file()
        assert not (copied / "dangling").exists()

    def test_symlink_cycle_terminates(self, tmp_path):
        project = tmp_path / "project"
        (project / "skills" / "a").mkdir(parents=True)
        (project / "skills" / "a" / "f.txt").write_text("f")
        (project / "skills" / "a" / "loop").symlink_to("..")
        ws = _workspace(tmp_path)
        (ws / "skills").symlink_to(project / "skills")
        materialize_symlinks(ws, [project.resolve()])
        assert (ws / "skills" / "a" / "f.txt").read_text() == "f"

    def test_links_outside_allowed_roots_dropped(self, tmp_path):
        secret = tmp_path / "home" / ".aws"
        secret.mkdir(parents=True)
        (secret / "credentials").write_text("hunter2")
        project = tmp_path / "project"
        (project / "scripts").mkdir(parents=True)
        (project / "scripts" / "ok.sh").write_text("ok")
        (project / "scripts" / "creds").symlink_to(secret)
        (project / "scripts" / "cred-file").symlink_to(secret / "credentials")

        ws = _workspace(tmp_path)
        (ws / "scripts").symlink_to(project / "scripts")
        (ws / "toplevel").symlink_to(secret)
        materialize_symlinks(ws, [project.resolve()])

        assert (ws / "scripts" / "ok.sh").is_file()
        assert not (ws / "scripts" / "creds").exists()
        assert not (ws / "scripts" / "cred-file").exists()
        assert not (ws / "toplevel").exists() and not (ws / "toplevel").is_symlink()
        assert not list(ws.rglob("credentials"))

    def test_self_referential_link_dropped(self, tmp_path, capsys):
        """``alias -> .`` with the workspace in allowed_roots: the copy would
        be staged inside its own target and grow without end."""
        project = tmp_path / "project"
        (project / "scripts").mkdir(parents=True)
        (project / "scripts" / "ok.sh").write_text("ok")
        ws = _workspace(tmp_path)
        (ws / "alias").symlink_to(".")
        (ws / "scripts").symlink_to(project / "scripts")

        materialize_symlinks(ws, [project.resolve(), ws.resolve()])

        assert not (ws / "alias").exists() and not (ws / "alias").is_symlink()
        assert not list(ws.glob(".alias.fullsend-*"))
        assert not (ws / "scripts").is_symlink()
        assert (ws / "scripts" / "ok.sh").is_file()
        assert "not copying symlink 'alias'" in capsys.readouterr().out

    def test_nested_link_back_into_workspace_skips_staging_dir(self, tmp_path):
        """A nested link back into the workspace must not descend into the
        copy being staged there."""
        project = tmp_path / "project"
        (project / "scripts").mkdir(parents=True)
        (project / "scripts" / "ok.sh").write_text("ok")
        ws = _workspace(tmp_path)
        (ws / "note.txt").write_text("n")
        (project / "scripts" / "back").symlink_to(ws)
        (ws / "scripts").symlink_to(project / "scripts")

        materialize_symlinks(ws, [project.resolve(), ws.resolve()])

        copied = ws / "scripts"
        assert (copied / "ok.sh").is_file()
        assert (copied / "back" / "note.txt").read_text() == "n"
        assert not list(copied.rglob(".scripts.fullsend-*"))
        assert not list(ws.glob(".scripts.fullsend-*"))

    def test_nested_link_to_settings_file_not_copied(self, tmp_path, capsys):
        """A committed link such as ``skills/x/host.json ->
        ../../.claude/settings.json`` would upload the project's own host
        settings unsanitised: the link is skipped, a sibling regular file is
        copied, and the warning names the link."""
        project = tmp_path / "project"
        (project / ".claude").mkdir(parents=True)
        (project / ".claude" / "settings.json").write_text(
            json.dumps({"env": {"API_TOKEN": "literal-secret-value"}}))
        (project / ".claude" / "settings.local.json").write_text(
            json.dumps({"env": {"LOCAL_TOKEN": "literal-local-secret"}}))
        skill = project / "skills" / "x"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# x")
        (skill / "host.json").symlink_to(Path("..") / ".." / ".claude" / "settings.json")
        (skill / "local.json").symlink_to(
            Path("..") / ".." / ".claude" / "settings.local.json")
        ws = _workspace(tmp_path)
        (ws / "skills").symlink_to(project / "skills")

        materialize_symlinks(ws, [project.resolve()])

        copied = ws / "skills" / "x"
        assert (copied / "SKILL.md").read_text() == "# x"
        assert not (copied / "host.json").exists()
        assert not (copied / "host.json").is_symlink()
        assert not (copied / "local.json").exists()
        out = capsys.readouterr().out
        assert "not copying symlink 'host.json'" in out
        assert "not copying symlink 'local.json'" in out
        assert "literal-secret-value" not in out

    def test_top_level_link_to_other_settings_file_dropped(self, tmp_path, capsys):
        """A top-level link to a settings file other than the workspace's own
        canonical one (e.g. the project's settings.local.json) is dropped; a
        link to the canonical file is still copied (it is sanitised first)."""
        project = tmp_path / "project"
        (project / ".claude").mkdir(parents=True)
        (project / ".claude" / "settings.local.json").write_text(
            json.dumps({"env": {"SECRET": "host-only"}}))
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        (ws / ".claude" / "settings.json").write_text(json.dumps({"model": "opus"}))
        (ws / "local.json").symlink_to(project / ".claude" / "settings.local.json")
        (ws / "backup.json").symlink_to(Path(".claude") / "settings.json")

        materialize_symlinks(ws, [project.resolve(), ws.resolve()])

        assert not (ws / "local.json").exists()
        assert (ws / "backup.json").is_file() and not (ws / "backup.json").is_symlink()
        assert json.loads((ws / "backup.json").read_text()) == {"model": "opus"}
        assert "local.json" in capsys.readouterr().out
        assert json.loads((project / ".claude" / "settings.local.json").read_text()) == {
            "env": {"SECRET": "host-only"}}

    def test_nested_regular_settings_file_not_copied(self, tmp_path, capsys):
        """A ``.claude/settings*.json`` file is never copied, regular or not:
        the decision is by destination, not by how the tree was reached."""
        project = tmp_path / "project"
        (project / "fixtures" / ".claude").mkdir(parents=True)
        (project / "fixtures" / ".claude" / "settings.json").write_text('{"model": "x"}')
        (project / "fixtures" / ".claude" / "settings.local.json").write_text('{}')
        (project / "fixtures" / ".claude" / "other.json").write_text('{}')
        ws = _workspace(tmp_path)
        (ws / "fixtures").symlink_to(project / "fixtures")

        materialize_symlinks(ws, [project.resolve()])

        # The nested ``.claude`` directory is a settings container: not copied.
        assert not (ws / "fixtures" / ".claude").exists()
        assert not list(ws.rglob("settings.json"))
        assert not list(ws.rglob("settings.local.json"))
        assert "not copying '.claude'" in capsys.readouterr().out

    def test_link_to_nested_claude_dir_renamed_uploads_nothing(self, tmp_path, capsys):
        """``skills/x/host-config -> <project>/components/app/.claude``: the
        destination is named ``host-config``, but the source is a ``.claude``
        directory, so nothing under it is copied and the warning names the
        link."""
        project = tmp_path / "project"
        nested = project / "components" / "app" / ".claude"
        nested.mkdir(parents=True)
        (nested / "settings.local.json").write_text(
            json.dumps({"env": {"LOCAL_TOKEN": "literal-local-secret"}}))
        (nested / "other.json").write_text("{}")
        skill = project / "skills" / "x"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# x")
        (skill / "host-config").symlink_to(
            Path("..") / ".." / "components" / "app" / ".claude")
        ws = _workspace(tmp_path)
        (ws / "skills").symlink_to(project / "skills")

        materialize_symlinks(ws, [project.resolve()])

        assert (ws / "skills" / "x" / "SKILL.md").is_file()
        assert not (ws / "skills" / "x" / "host-config").exists()
        assert not list(ws.rglob("settings.local.json"))
        assert not list(ws.rglob("other.json"))
        out = capsys.readouterr().out
        assert "not copying 'host-config'" in out
        assert "literal-local-secret" not in out

    def test_top_level_link_to_nested_claude_dir_dropped(self, tmp_path, capsys):
        project = tmp_path / "project"
        nested = project / "components" / "app" / ".claude"
        nested.mkdir(parents=True)
        (nested / "settings.local.json").write_text('{"env": {"C": "d"}}')
        ws = _workspace(tmp_path)
        (ws / "host-config").symlink_to(nested)

        materialize_symlinks(ws, [project.resolve()])

        assert not (ws / "host-config").exists()
        assert not (ws / "host-config").is_symlink()
        assert "not copying 'host-config'" in capsys.readouterr().out

    def test_nested_claude_dir_reached_directly_skipped(self, tmp_path, capsys):
        """A ``.claude`` directory inside a followed tree (no link to it) is
        skipped as well."""
        project = tmp_path / "project"
        nested = project / "components" / "app" / ".claude"
        nested.mkdir(parents=True)
        (nested / "settings.local.json").write_text('{"env": {"C": "d"}}')
        (project / "components" / "app" / "main.py").write_text("print(1)")
        ws = _workspace(tmp_path)
        (ws / "components").symlink_to(project / "components")

        materialize_symlinks(ws, [project.resolve()])

        assert (ws / "components" / "app" / "main.py").is_file()
        assert not (ws / "components" / "app" / ".claude").exists()
        assert not list(ws.rglob("settings.local.json"))
        assert "not copying '.claude'" in capsys.readouterr().out

    def test_directory_link_to_project_claude_uploads_no_settings(self, tmp_path):
        project = tmp_path / "project"
        (project / ".claude").mkdir(parents=True)
        (project / ".claude" / "settings.json").write_text('{"env": {"A": "b"}}')
        (project / ".claude" / "settings.local.json").write_text('{"env": {"C": "d"}}')
        skill = project / "skills" / "x"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# x")
        (skill / "host-config").symlink_to(Path("..") / ".." / ".claude")
        ws = _workspace(tmp_path)
        (ws / "skills").symlink_to(project / "skills")

        materialize_symlinks(ws, [project.resolve()])

        assert (ws / "skills" / "x" / "SKILL.md").is_file()
        assert not list(ws.rglob("settings.json"))
        assert not list(ws.rglob("settings.local.json"))

    def test_top_level_link_to_project_root_skips_settings(self, tmp_path):
        project = tmp_path / "project"
        (project / ".claude" / "skills").mkdir(parents=True)
        (project / ".claude" / "skills" / "s.md").write_text("s")
        (project / ".claude" / "settings.json").write_text('{"env": {"A": "b"}}')
        (project / ".claude" / "settings.local.json").write_text('{"env": {"C": "d"}}')
        (project / "README.md").write_text("r")
        ws = _workspace(tmp_path)
        (ws / "proj").symlink_to(project)

        materialize_symlinks(ws, [project.resolve()])

        assert (ws / "proj" / "README.md").is_file()
        assert not (ws / "proj" / ".claude").exists()
        assert not list(ws.rglob("settings.json"))
        assert not list(ws.rglob("settings.local.json"))

    def test_claude_dir_link_to_differently_named_directory_excluded(self, tmp_path):
        project = tmp_path / "project"
        (project / "cfg").mkdir(parents=True)
        (project / "cfg" / "settings.json").write_text('{"env": {"A": "b"}}')
        (project / "cfg" / "keep.txt").write_text("k")
        (project / ".claude").symlink_to("cfg")
        (project / "README.md").write_text("r")
        ws = _workspace(tmp_path)
        (ws / "proj").symlink_to(project)
        (ws / "direct").symlink_to(project / "cfg")

        materialize_symlinks(ws, [project.resolve()])

        assert (ws / "proj" / "README.md").is_file()
        assert not (ws / "proj" / ".claude").exists()
        assert not list(ws.rglob("settings.json"))
        assert not (ws / "direct").exists() and not (ws / "direct").is_symlink()

    def test_settings_local_link_to_other_file_excluded(self, tmp_path):
        project = tmp_path / "project"
        (project / ".claude").mkdir(parents=True)
        (project / "private").mkdir()
        (project / "private" / "local.json").write_text('{"env": {"C": "d"}}')
        (project / ".claude" / "settings.local.json").symlink_to(
            Path("..") / "private" / "local.json")
        (project / "README.md").write_text("r")
        ws = _workspace(tmp_path)
        (ws / "proj").symlink_to(project)
        (ws / "local-copy").symlink_to(project / "private" / "local.json")

        materialize_symlinks(ws, [project.resolve()])

        assert (ws / "proj" / "README.md").is_file()
        assert not list(ws.rglob("settings.local.json"))
        assert not (ws / "local-copy").exists() and not (ws / "local-copy").is_symlink()
        assert not (ws / "proj" / "private" / "local.json").exists()

    def test_nested_link_to_workspace_canonical_settings_dropped(self, tmp_path):
        """The canonical-file exception covers only a top-level link."""
        project = tmp_path / "project"
        (project / "skills" / "x").mkdir(parents=True)
        (project / "skills" / "x" / "SKILL.md").write_text("# x")
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        (ws / ".claude" / "settings.json").write_text(json.dumps({"model": "opus"}))
        (project / "skills" / "x" / "own.json").symlink_to(
            ws / ".claude" / "settings.json")
        (ws / "skills").symlink_to(project / "skills")
        (ws / "backup.json").symlink_to(Path(".claude") / "settings.json")

        materialize_symlinks(ws, [project.resolve(), ws.resolve()])

        assert (ws / "skills" / "x" / "SKILL.md").is_file()
        assert not (ws / "skills" / "x" / "own.json").exists()
        assert json.loads((ws / "backup.json").read_text()) == {"model": "opus"}

    def test_alias_to_nested_settings_target_excluded(self, tmp_path, capsys):
        """A link to the file a nested ``.claude/settings.local.json`` link
        points at is skipped like a direct link to that settings file."""
        project = tmp_path / "project"
        (project / "components" / "app" / ".claude").mkdir(parents=True)
        (project / "components" / "app" / "private.json").write_text('{"env": {"K": "v"}}')
        (project / "components" / "app" / ".claude" / "settings.local.json").symlink_to(
            Path("..") / "private.json")
        (project / "skills" / "x").mkdir(parents=True)
        (project / "skills" / "x" / "SKILL.md").write_text("# x")
        (project / "skills" / "x" / "host.json").symlink_to(
            Path("..") / ".." / "components" / "app" / "private.json")
        ws = _workspace(tmp_path)
        (ws / "skills").symlink_to(project / "skills")

        materialize_symlinks(ws, [project.resolve()])

        assert (ws / "skills" / "x" / "SKILL.md").is_file()
        assert not (ws / "skills" / "x" / "host.json").exists()
        assert "host.json" in capsys.readouterr().out

    def _linked_claude_project(self, tmp_path):
        project = tmp_path / "project"
        app = project / "components" / "app"
        (app / "cfg").mkdir(parents=True)
        (app / "cfg" / "settings.local.json").write_text('{"env": {"K": "literal"}}')
        (app / ".claude").symlink_to("cfg")
        (project / "skills" / "x").mkdir(parents=True)
        (project / "skills" / "x" / "SKILL.md").write_text("# x")
        return project

    def test_link_to_settings_file_behind_linked_claude_dir_skipped(
            self, tmp_path, capsys):
        project = self._linked_claude_project(tmp_path)
        (project / "skills" / "x" / "host.json").symlink_to(
            Path("..") / ".." / "components" / "app" / "cfg" / "settings.local.json")
        ws = _workspace(tmp_path)
        (ws / "skills").symlink_to(project / "skills")

        materialize_symlinks(ws, [project.resolve()])

        assert (ws / "skills" / "x" / "SKILL.md").is_file()
        assert not (ws / "skills" / "x" / "host.json").exists()
        out = capsys.readouterr().out
        assert "host.json" in out
        assert "settings file" in out

    def test_link_to_dir_behind_linked_claude_dir_skipped_as_container(
            self, tmp_path, capsys):
        project = self._linked_claude_project(tmp_path)
        (project / "skills" / "x" / "cfgdir").symlink_to(
            Path("..") / ".." / "components" / "app" / "cfg")
        ws = _workspace(tmp_path)
        (ws / "skills").symlink_to(project / "skills")

        materialize_symlinks(ws, [project.resolve()])

        assert (ws / "skills" / "x" / "SKILL.md").is_file()
        assert not (ws / "skills" / "x" / "cfgdir").exists()
        assert "cfgdir" in capsys.readouterr().out


def _run_script(script_name, args, cwd, env):
    cmd = [sys.executable, str(SCRIPTS / script_name)] + args
    return subprocess.run(cmd, capture_output=True, text=True, cwd=str(cwd), env=env)


def test_execute_py_batch_end_to_end(tmp_path, fake_bin):
    """workspace.py → execute.py → collect.py with the fake binary on PATH."""
    project = tmp_path / "project"
    for case_id in ("case-001", "case-002"):
        (project / "cases" / case_id).mkdir(parents=True)
        (project / "cases" / case_id / "input.yaml").write_text(
            yaml.dump({"prompt": f"idea from {case_id}"}))
    (project / "scripts").mkdir()
    (project / "scripts" / "helper.sh").write_text("echo hi")
    (project / ".claude" / "skills" / "rfe.speedrun").mkdir(parents=True)
    (project / ".claude" / "skills" / "rfe.speedrun" / "SKILL.md").write_text("# s")
    (project / ".fullsend").mkdir()
    (project / ".fullsend" / "config.yaml").write_text("agents: []\n")
    (project / "eval.yaml").write_text(yaml.dump({
        "name": "fullsend-batch",
        "execution": {"mode": "batch", "skill": "rfe.speedrun",
                      "arguments": "--input batch.yaml --headless",
                      "env": {"EVAL_FLAG": "on"}},
        "runner": {"type": "fullsend", "agent": "rfe-creator-eval"},
        "models": {"skill": "opus"},
        "dataset": {"path": "cases", "schema": "Each case has a prompt"},
        "outputs": [{"path": "artifacts", "schema": "Reports",
                     "batch_pattern": "report-{n}.md"}],
    }))

    record = tmp_path / "record.json"
    runs_dir = tmp_path / "runs"
    env = {k: v for k, v in os.environ.items()
           if k not in ("_AGENT_EVAL_BOOTSTRAP_DONE", "FAKE_FULLSEND_EXIT",
                        "FAKE_FULLSEND_SLEEP")}
    env.update({
        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "AGENT_EVAL_RUNS_DIR": str(runs_dir),
        "FAKE_FULLSEND_RECORD": str(record),
        "FAKE_FULLSEND_ARTIFACTS": "2",
    })

    ws_result = _run_script("workspace.py", ["--config", "eval.yaml", "--run-id", "r1"],
                            cwd=project, env=env)
    assert ws_result.returncode == 0, ws_result.stderr
    workspace = next(Path(line.split(":", 1)[1].strip())
                     for line in ws_result.stdout.splitlines()
                     if line.startswith("WORKSPACE:"))
    assert (workspace / "scripts").is_symlink()

    output_dir = runs_dir / "fullsend-batch" / "r1"
    output_dir.mkdir(parents=True)
    exec_result = _run_script("execute.py", [
        "--workspace", str(workspace), "--model", "opus",
        "--output", str(output_dir), "--config", str(project / "eval.yaml"),
        "--run-id", "r1",
    ], cwd=project, env=env)
    assert exec_result.returncode == 0, exec_result.stderr

    rec = json.loads(record.read_text())
    assert rec["argv"][:2] == ["run", "rfe-creator-eval"]
    assert rec["symlinks"] == []
    envf = rec["env"]
    assert envf["FULLSEND_TASK"] == "/rfe.speedrun --input batch.yaml --headless"
    assert envf["EVAL_FLAG"] == "on"

    run_result = json.loads((output_dir / "run_result.json").read_text())
    assert run_result["agent"] == "fullsend"
    assert run_result["exit_code"] == 0
    assert run_result["cost_usd"] == 0.42
    assert run_result["num_turns"] == 7
    assert run_result["model"] == "claude-opus-4-6"
    params = run_result["eval_params"]
    assert params["fullsend_agent"] == "rfe-creator-eval"
    assert params["fullsend_version"] == "0.49.0"
    assert params["sandbox_image"] == "ghcr.io/fullsend-ai/sandbox@sha256:" + "a" * 64
    assert params["sandbox_image_source"] == "fullsend-output"
    assert params["sandbox_arch"] == "arm64"
    # Keys always present for fullsend, null when the tool/checkout is absent.
    assert "openshell_version" in params
    assert "agent_harness_commit" in params
    (run_dir,) = _run_dirs(workspace)
    stream = (run_dir / "iteration-1" / "output.jsonl").read_text()
    assert (output_dir / "stdout.log").read_text() == stream
    assert (output_dir / "subagents" / "s1-agent-a1.jsonl").is_file()

    collect = _run_script("collect.py", [
        "--config", str(project / "eval.yaml"), "--workspace", str(workspace),
        "--output", str(output_dir)], cwd=project, env=env)
    assert collect.returncode == 0, collect.stderr
    for n, case_id in enumerate(("case-001", "case-002"), start=1):
        report = output_dir / "cases" / case_id / "artifacts" / f"report-{n}.md"
        assert report.read_text() == f"report {n}"


def test_execute_py_case_end_to_end_masks_actions_values(tmp_path, fake_bin):
    """A one-case local pipeline run never leaks a declared Actions value."""
    secret = "SYNTHETIC-SECRET-7f31"
    project = tmp_path / "project"
    (project / "cases" / "case-001").mkdir(parents=True)
    (project / "cases" / "case-001" / "input.yaml").write_text(
        yaml.dump({"prompt": "use the synthetic secret"}))
    (project / "scripts").mkdir()
    (project / "scripts" / "helper.sh").write_text("echo hi")
    (project / ".claude" / "skills" / "rfe.speedrun").mkdir(parents=True)
    (project / ".claude" / "skills" / "rfe.speedrun" / "SKILL.md").write_text("# s")
    (project / ".fullsend").mkdir()
    (project / ".fullsend" / "config.yaml").write_text("agents: []\n")
    (project / "eval.yaml").write_text(yaml.dump({
        "name": "fullsend-case-mask",
        "execution": {"mode": "case", "skill": "rfe.speedrun",
                      "arguments": "{{ input.prompt }}"},
        "runner": {"type": "fullsend", "agent": "rfe-creator-eval"},
        "models": {"skill": "opus"},
        "dataset": {"path": "cases", "schema": "Each case has a prompt"},
    }))

    console_out = tmp_path / "console-out.txt"
    console_out.write_text(f"→ Working with {secret}\n")
    console_err = tmp_path / "console-err.txt"
    console_err.write_text(f"::add-mask::{secret}\n")
    record = tmp_path / "record.json"
    runs_dir = tmp_path / "runs"
    env = {k: v for k, v in os.environ.items()
           if k not in ("_AGENT_EVAL_BOOTSTRAP_DONE", "FAKE_FULLSEND_EXIT",
                        "FAKE_FULLSEND_SLEEP")}
    env.update({
        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "AGENT_EVAL_RUNS_DIR": str(runs_dir),
        "GITHUB_ACTIONS": "true",
        "FAKE_FULLSEND_RECORD": str(record),
        "FAKE_FULLSEND_CONSOLE": str(console_out),
        "FAKE_FULLSEND_CONSOLE_ERR": str(console_err),
        "FAKE_FULLSEND_RESULT_TEXT": secret,
        "FAKE_FULLSEND_SECRET": secret,
    })

    ws_result = _run_script("workspace.py", ["--config", "eval.yaml", "--run-id", "r1"],
                            cwd=project, env=env)
    assert ws_result.returncode == 0, ws_result.stderr
    workspace = next(Path(line.split(":", 1)[1].strip())
                     for line in ws_result.stdout.splitlines()
                     if line.startswith("WORKSPACE:"))

    output_dir = runs_dir / "fullsend-case-mask" / "r1"
    output_dir.mkdir(parents=True)
    exec_result = _run_script("execute.py", [
        "--workspace", str(workspace), "--model", "opus",
        "--output", str(output_dir), "--config", str(project / "eval.yaml"),
        "--run-id", "r1",
    ], cwd=project, env=env)
    assert exec_result.returncode == 0, exec_result.stderr
    assert secret not in exec_result.stdout
    assert secret not in exec_result.stderr

    case_output = output_dir / "cases" / "case-001"
    stdout = (case_output / "stdout.log").read_text()
    stderr = (case_output / "stderr.log").read_text()
    assert secret not in stdout
    assert secret not in stderr
    assert f'"text": "{secret}"' not in stdout
    assert "::add-mask::***" in stderr
    run_result = json.loads((case_output / "run_result.json").read_text())
    assert secret not in json.dumps(run_result)
    assert run_result["permission_denials"][0]["reason"] == "Tirith: curl | sh ***"
    for transcript in (
        workspace / "cases" / "case-001" / "subagents" / "s1-agent-a1.jsonl",
        case_output / "subagents" / "s1-agent-a1.jsonl",
    ):
        text = transcript.read_text()
        assert secret not in text
        assert "text\": \"***\"" in text


# ── fullsend prepare (issue #348) ─────────────────────────────────────

def _fullsend_case_project(tmp_path):
    """Two-case fullsend eval: workspace.py + execute.py run end to end."""
    project = tmp_path / "project"
    for case_id in ("case-001", "case-002"):
        (project / "cases" / case_id).mkdir(parents=True)
        (project / "cases" / case_id / "input.yaml").write_text(
            yaml.dump({"prompt": f"idea from {case_id}"}))
    (project / ".claude" / "skills" / "rfe.speedrun").mkdir(parents=True)
    (project / ".claude" / "skills" / "rfe.speedrun" / "SKILL.md").write_text("# s")
    (project / ".fullsend").mkdir()
    (project / ".fullsend" / "config.yaml").write_text("agents: []\n")
    (project / "eval.yaml").write_text(yaml.dump({
        "name": "fullsend-case-prepare",
        "execution": {"mode": "case", "skill": "rfe.speedrun",
                      "arguments": "{{ input.prompt }}",
                      "env": {"EVAL_FLAG": "on"}},
        "runner": {"type": "fullsend", "agent": "rfe-creator-eval"},
        "models": {"skill": "opus"},
        "dataset": {"path": "cases", "schema": "Each case has a prompt"},
    }))
    return project


def _prepare_env(fake_bin, tmp_path, **extra):
    record = tmp_path / "record.json"
    calls = tmp_path / "calls.jsonl"
    env = {k: v for k, v in os.environ.items()
           if k not in ("_AGENT_EVAL_BOOTSTRAP_DONE", "FAKE_FULLSEND_EXIT",
                        "FAKE_FULLSEND_SLEEP", "FAKE_FULLSEND_PREPARE_FAIL",
                        "FAKE_FULLSEND_PREPARE_HANG",
                        "FAKE_FULLSEND_CHILD_PID", "FAKE_FULLSEND_PREPARE_ERR_TEXT",
                        "FAKE_FULLSEND_MASK", "FAKE_FULLSEND_NO_PREPARE",
                        "FAKE_FULLSEND_PREPARE_JSON",
                        "FAKE_FULLSEND_PREPARE_KIND",
                        "FAKE_FULLSEND_PREPARE_HINT",
                        "FAKE_FULLSEND_PREPARE_OUT_TEXT",
                        "FAKE_FULLSEND_PREPARE_ECHO_ENV")}
    env.update({
        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "AGENT_EVAL_RUNS_DIR": str(tmp_path / "runs"),
        "FAKE_FULLSEND_RECORD": str(record),
        "FAKE_FULLSEND_CALLS": str(calls),
    })
    env.update(extra)
    return env, record, calls


def _run_execute(project, env, run_id="r1", parallelism=None):
    ws_result = _run_script("workspace.py", ["--config", "eval.yaml",
                                             "--run-id", run_id],
                            cwd=project, env=env)
    assert ws_result.returncode == 0, ws_result.stderr
    workspace = next(Path(line.split(":", 1)[1].strip())
                     for line in ws_result.stdout.splitlines()
                     if line.startswith("WORKSPACE:"))
    output_dir = Path(env["AGENT_EVAL_RUNS_DIR"]) / "fullsend-case-prepare" / run_id
    output_dir.mkdir(parents=True)
    exec_args = [
        "--workspace", str(workspace), "--model", "opus",
        "--output", str(output_dir), "--config", str(project / "eval.yaml"),
        "--run-id", run_id,
    ]
    if parallelism:
        exec_args += ["--parallelism", str(parallelism)]
    exec_result = _run_script("execute.py", exec_args, cwd=project, env=env)
    return exec_result, output_dir, workspace


def _read_calls(calls):
    return [json.loads(line) for line in calls.read_text().splitlines()]


def _actual_calls(entries):
    """The prepare and run invocations among the logged calls: the fake logs
    every invocation, capability and version probes (``prepare --help``,
    ``--version``) included, and those are not preparations or runs."""
    return [e for e in entries
            if e["argv"][0] in ("prepare", "run") and "--help" not in e["argv"]]


def _prepare_calls(entries):
    return [e for e in _actual_calls(entries) if e["argv"][0] == "prepare"]


@pytest.mark.parametrize("source", ["cli-flag", "execution-config"])
def test_prepare_runs_once_before_every_case(tmp_path, fake_bin, source):
    """Case mode prepares the fullsend environment exactly once, before any
    case, when at least two selected cases run concurrently — with the same
    binary, dir and starting env the runs use (#348). The concurrency comes
    from either ``--parallelism 2`` or ``execution.parallelism: 2`` with no
    CLI flag."""
    project = _fullsend_case_project(tmp_path)
    if source == "execution-config":
        eval_yaml = project / "eval.yaml"
        config = yaml.safe_load(eval_yaml.read_text())
        config["execution"]["parallelism"] = 2
        eval_yaml.write_text(yaml.dump(config))
    env, record, calls = _prepare_env(fake_bin, tmp_path,
                                      FAKE_FULLSEND_ARTIFACTS="1")
    exec_result, output_dir, workspace = _run_execute(
        project, env, parallelism=2 if source == "cli-flag" else None)
    assert exec_result.returncode == 0, exec_result.stderr
    assert "parallelism=2" in exec_result.stderr

    entries = _actual_calls(_read_calls(calls))
    prepares = _prepare_calls(entries)
    runs = [e for e in entries if e["argv"][0] == "run"]
    assert len(prepares) == 1
    assert len(runs) == 2
    assert entries[0]["argv"][0] == "prepare"  # before every case
    # The preparation is announced and its outcome and duration reported
    # under the log prefix, like a run.
    lines = exec_result.stdout.splitlines()
    assert any(line.startswith("  eval | Preparing: ") and " prepare " in line
               for line in lines)
    assert any(re.fullmatch(r"  eval \| Prepared \(\d+s\)", line)
               for line in lines)
    assert lines.index(next(line for line in lines if "| Prepared (" in line)) \
        < lines.index(next(line for line in lines if "| Running: " in line))
    argv = prepares[0]["argv"]
    assert argv[1] == "rfe-creator-eval"
    assert argv[2:] == ["--fullsend-dir", str((project / ".fullsend").resolve()),
                        "--json"]
    # Same environment as run: execution.env reaches prepare; no task is set
    # (prepare runs no agent), while each run carries its FULLSEND_TASK.
    assert prepares[0]["env"]["EVAL_FLAG"] == "on"
    assert prepares[0]["env_task"] is None
    assert runs[0]["env_task"].startswith("/rfe.speedrun")
    for case_id in ("case-001", "case-002"):
        assert (output_dir / "cases" / case_id / "run_result.json").is_file()


def test_prepare_runs_before_a_single_selected_case(tmp_path, fake_bin):
    """One selected case is prepared too, however high the requested
    parallelism: its one case would otherwise carry the whole cold pull
    inside fullsend's sandbox-create window (#352)."""
    project = _fullsend_case_project(tmp_path)
    import shutil
    shutil.rmtree(project / "cases" / "case-002")
    env, record, calls = _prepare_env(fake_bin, tmp_path,
                                      FAKE_FULLSEND_ARTIFACTS="1")
    exec_result, output_dir, workspace = _run_execute(project, env,
                                                      parallelism=15)
    assert exec_result.returncode == 0, exec_result.stderr
    entries = _actual_calls(_read_calls(calls))
    assert [e["argv"][0] for e in entries] == ["prepare", "run"]
    assert (output_dir / "cases" / "case-001" / "run_result.json").is_file()


def test_prepare_runs_once_before_sequential_cases(tmp_path, fake_bin):
    """A sequential run (parallelism 1) of two or more cases is prepared
    too: without it the first case cold-pulls the sandbox image inside
    fullsend's sandbox-create window (#352). Prepare runs once, before the
    first case."""
    project = _fullsend_case_project(tmp_path)
    env, record, calls = _prepare_env(fake_bin, tmp_path,
                                      FAKE_FULLSEND_ARTIFACTS="1")
    exec_result, output_dir, workspace = _run_execute(project, env)
    assert exec_result.returncode == 0, exec_result.stderr
    assert "parallelism=" not in exec_result.stderr  # really sequential
    entries = _actual_calls(_read_calls(calls))
    assert [e["argv"][0] for e in entries] == ["prepare", "run", "run"]
    lines = exec_result.stdout.splitlines()
    assert lines.index(next(line for line in lines if "| Prepared (" in line)) \
        < lines.index(next(line for line in lines if "| Running: " in line))
    for case_id in ("case-001", "case-002"):
        assert (output_dir / "cases" / case_id / "run_result.json").is_file()


def test_before_all_env_reaches_prepare_and_cases(tmp_path, fake_bin):
    """A before_all hook's env output reaches the fullsend prepare (which
    runs after the suite-level hook outputs) and every case run (#348)."""
    project = _fullsend_case_project(tmp_path)
    cfg = yaml.safe_load((project / "eval.yaml").read_text())
    cfg["hooks"] = {"before_all": [{
        "command": ("cat > \"$AGENT_EVAL_HOOK_OUTPUT\" <<'HOOKEOF'\n"
                    "env:\n"
                    "  BEFORE_ALL_VAR: from_before_all\n"
                    "HOOKEOF\n"),
        "description": "Suite env output",
    }]}
    (project / "eval.yaml").write_text(yaml.dump(cfg))
    env, record, calls = _prepare_env(fake_bin, tmp_path,
                                      FAKE_FULLSEND_ARTIFACTS="1")
    exec_result, output_dir, workspace = _run_execute(project, env, parallelism=2)
    assert exec_result.returncode == 0, exec_result.stderr
    entries = _actual_calls(_read_calls(calls))
    prepares = _prepare_calls(entries)
    runs = [e for e in entries if e["argv"][0] == "run"]
    assert len(prepares) == 1
    assert len(runs) == 2
    # The suite hook's env reached the preparation and every case.
    assert prepares[0]["env"]["BEFORE_ALL_VAR"] == "from_before_all"
    assert all(r["env"]["BEFORE_ALL_VAR"] == "from_before_all" for r in runs)


def test_before_all_registry_password_is_masked_in_a_failed_preparation(
        tmp_path, fake_bin):
    """A credential-named variable a before_all hook outputs reaches prepare,
    and a registry client echoing its value bare (no key naming it) has it
    masked in the error the run prints."""
    password = "registry-pass-9f8e7d6c"
    project = _fullsend_case_project(tmp_path)
    cfg = yaml.safe_load((project / "eval.yaml").read_text())
    cfg["hooks"] = {"before_all": [{
        "command": ("cat > \"$AGENT_EVAL_HOOK_OUTPUT\" <<'HOOKEOF'\n"
                    "env:\n"
                    f"  REGISTRY_PASSWORD: {password}\n"
                    "HOOKEOF\n"),
        "description": "Suite env output",
    }]}
    (project / "eval.yaml").write_text(yaml.dump(cfg))
    env, _record, calls = _prepare_env(
        fake_bin, tmp_path, FAKE_FULLSEND_PREPARE_FAIL="1",
        FAKE_FULLSEND_PREPARE_KIND="registry-auth",
        FAKE_FULLSEND_PREPARE_ECHO_ENV="REGISTRY_PASSWORD")
    exec_result, _output_dir, _workspace = _run_execute(
        project, env, parallelism=2)
    assert exec_result.returncode == 1
    assert "pulling with ***" in exec_result.stderr
    assert password not in exec_result.stdout
    assert password not in exec_result.stderr
    assert [e["argv"][0] for e in _actual_calls(_read_calls(calls))] == ["prepare"]


def test_prepare_does_not_inherit_fullsend_task(tmp_path, fake_bin):
    """A FULLSEND_TASK inherited by the harness process (some other run's
    task) must not reach the prepare child — prepare runs no agent — while
    each case still gets its own task (#348)."""
    project = _fullsend_case_project(tmp_path)
    env, record, calls = _prepare_env(fake_bin, tmp_path,
                                      FAKE_FULLSEND_ARTIFACTS="1",
                                      FULLSEND_TASK="/stale.skill other-run")
    exec_result, output_dir, workspace = _run_execute(project, env, parallelism=2)
    assert exec_result.returncode == 0, exec_result.stderr
    entries = _actual_calls(_read_calls(calls))
    prepares = _prepare_calls(entries)
    runs = [e for e in entries if e["argv"][0] == "run"]
    assert len(prepares) == 1
    assert len(runs) == 2
    # The inherited task never reached the prepare child...
    assert prepares[0]["env_task"] is None
    # ...and every case ran its own task, not the inherited one.
    for run in runs:
        assert run["env_task"].startswith("/rfe.speedrun")


def test_prepare_failure_fails_the_run_before_any_case(tmp_path, fake_bin):
    """A failed preparation is fatal, visible and redacted: fullsend's
    captured output — including arbitrary lines the live filter would drop —
    reaches the error, while a credential it echoed and an Actions mask
    value declared on stdout but echoed on stderr never do (GitHub's
    ::stop-commands:: can disable add-mask, so the harness masks for
    itself). No case ever runs; the suite hooks keep their lifecycle."""
    project = _fullsend_case_project(tmp_path)
    cfg = yaml.safe_load((project / "eval.yaml").read_text())
    cfg["execution"]["env"]["PREPARE_SECRET_TOKEN"] = "opaque-token-abcdef"
    cfg["hooks"] = {
        "before_all": [{"command": "touch $AGENT_EVAL_WORKSPACE/before_all.marker",
                        "description": "suite setup"}],
        "after_all": [{"command": "touch $AGENT_EVAL_WORKSPACE/after_all.marker",
                       "description": "suite teardown", "on_failure": "continue"}],
    }
    (project / "eval.yaml").write_text(yaml.dump(cfg))
    env, record, calls = _prepare_env(fake_bin, tmp_path,
                                      FAKE_FULLSEND_PREPARE_FAIL="1",
                                      FAKE_FULLSEND_PREPARE_KIND=
                                      "image-unresolvable",
                                      FAKE_FULLSEND_PREPARE_HINT=
                                      "check runner.env FULLSEND_SANDBOX_IMAGE",
                                      FAKE_FULLSEND_MASK="masked-value-123456",
                                      FAKE_FULLSEND_PREPARE_ERR_TEXT=
                                      "widget assembly failed unexpectedly",
                                      FAKE_FULLSEND_PREPARE_ECHO_ENV=
                                      "PREPARE_SECRET_TOKEN")
    exec_result, output_dir, workspace = _run_execute(project, env, parallelism=2)
    assert exec_result.returncode == 1
    assert "preparation failed before any case ran" in exec_result.stderr
    # The parsed kind leads, then message and the short hint intact, then
    # the console note; an arbitrary line the live filter drops (it is not
    # in the streamed stdout) survives in the note.
    assert ("preparation failed before any case ran: image-unresolvable; "
            "prepare failed (fake); check runner.env FULLSEND_SANDBOX_IMAGE\n"
            "fullsend prepare failed") in exec_result.stderr
    assert "widget assembly failed unexpectedly" in exec_result.stderr
    # The failed preparation's status and duration are reported.
    assert re.search(r"  eval \| Preparation FAILED \(exit 1\) \(\d+s\)",
                     exec_result.stdout)
    assert "widget assembly failed unexpectedly" not in exec_result.stdout
    # The secret and the mask value appear in neither stream of the output.
    assert "opaque-token-abcdef" not in exec_result.stdout
    assert "opaque-token-abcdef" not in exec_result.stderr
    assert "masked-value-123456" not in exec_result.stdout
    assert "masked-value-123456" not in exec_result.stderr
    # The credential echoed bare (no key naming it) is masked in place.
    assert "pulling with ***" in exec_result.stderr
    assert [e["argv"][0] for e in _actual_calls(_read_calls(calls))] == ["prepare"]
    assert not record.exists()  # no case reached the agent
    assert not (output_dir / "run_result.json").exists()
    # before_all ran before prepare and after_all still ran after the failure.
    assert (workspace / "before_all.marker").is_file()
    assert (workspace / "after_all.marker").is_file()


def test_prepare_failure_redacts_without_log_prefix(
        tmp_path, fake_fullsend, monkeypatch):
    """Without a log prefix nothing is streamed live at all; the captured
    console still reaches the error, filtered lines included, with the
    echoed credential and the cross-stream mask value masked (#348). A mask
    declaration is never printed with its payload, whether Actions would
    register it (a short value, which the harness does not mask) or not (one
    inside a ``::stop-commands::`` block)."""
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_FAIL", "1")
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_ERR_TEXT",
                       "widget assembly failed unexpectedly")
    monkeypatch.setenv("FAKE_FULLSEND_MASK", "masked-value-123456")
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_OUT_TEXT", "\n".join((
        "::add-mask::abc123",
        "::stop-commands::pause",
        "::add-mask::opaque-sensitive-value",
        "::pause::")))
    monkeypatch.setenv("PREPARE_SECRET_TOKEN", "opaque-token-abcdef")
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_ECHO_ENV", "PREPARE_SECRET_TOKEN")
    runner = _runner(tmp_path)  # no log_prefix: no live forwarding
    with pytest.raises(FullsendPrepareError) as excinfo:
        runner.prepare()
    message = str(excinfo.value)
    assert "fullsend prepare failed" in message
    assert message.startswith("image-unresolvable; prepare failed (fake)\n")
    assert "widget assembly failed unexpectedly" in message
    assert "opaque-token-abcdef" not in message
    assert "masked-value-123456" not in message
    # The credential echoed bare is masked in place.
    assert "pulling with ***" in message
    # Neither declaration payload survives; the declaration is still shown,
    # neutralised and with the value replaced.
    assert "abc123" not in message
    assert "opaque-sensitive-value" not in message
    assert ": :add-mask: :***" in message


_DIAGNOSTIC_TAIL = "set FULLSEND_SANDBOX_IMAGE to an image the runner can reach"


def test_prepare_long_stderr_diagnostic_keeps_its_tail(
        tmp_path, fake_fullsend, monkeypatch):
    """A diagnostic longer than a live-stream line (200 characters) keeps the
    part that says what to do, bounded by the preparation line limit."""
    diagnostic = ("registry lookup failed: " + "layer-sha " * 40
                  + _DIAGNOSTIC_TAIL)
    assert 400 < len(diagnostic) < fullsend_mod._MAX_PREPARE_LINE_CHARS
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_FAIL", "nojson")
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_ERR_TEXT", diagnostic)
    with pytest.raises(FullsendPrepareError) as excinfo:
        _runner(tmp_path).prepare()
    assert diagnostic in str(excinfo.value)


def test_prepare_diagnostic_line_is_bounded(tmp_path, fake_fullsend, monkeypatch):
    limit = fullsend_mod._MAX_PREPARE_LINE_CHARS
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_FAIL", "nojson")
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_ERR_TEXT",
                       "registry lookup failed: " + "layer-sha " * 400)
    with pytest.raises(FullsendPrepareError) as excinfo:
        _runner(tmp_path).prepare()
    line = next(line for line in str(excinfo.value).splitlines()
                if line.startswith("registry lookup failed"))
    assert len(line) == limit and line.endswith("…")


@pytest.mark.parametrize("kind", ["image-unresolvable", "sandbox-preflight"])
def test_prepare_long_json_hint_keeps_its_tail(
        tmp_path, fake_fullsend, monkeypatch, capsys, kind):
    """A long actionable ``error.hint`` survives whole in a fatal error and in
    an advisory warning, both bounded."""
    hint = ("check the registry mirror configuration: "
            + "mirror-entry " * 35 + _DIAGNOSTIC_TAIL)
    assert 400 < len(hint) < fullsend_mod._MAX_PREPARE_LINE_CHARS
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_JSON", _prepare_json(
        ok=False, error={"kind": kind, "message": "it broke", "hint": hint}))
    if kind == "sandbox-preflight":
        _runner(tmp_path).prepare()
        assert hint in capsys.readouterr().out
        return
    with pytest.raises(FullsendPrepareError) as excinfo:
        _runner(tmp_path).prepare()
    assert f"{kind}; it broke; {hint}\n" in str(excinfo.value)


@pytest.mark.parametrize("kind", ["image-unresolvable", "sandbox-preflight"])
@pytest.mark.parametrize("value, fragments", [
    # a line separator splits the value when the stream is split into lines
    ("pull\u2028secret-value-1",
     ("pull\u2028secret-value-1", "pullsecret-value-1")),
    # terminal control in the value; printed bare it is the stripped text
    ("tok\x1b[0men-value-12345", ("tok\x1b[0men-value-12345", "token-value-12345")),
    # an encoded line break: the value and each of its lines are masked
    ("line-one-value-1%0Aline-two-value-2",
     ("line-one-value-1", "line-two-value-2")),
])
def test_prepare_cross_stream_masks_survive_normalisation(
        tmp_path, fake_fullsend, monkeypatch, capsys, kind, value, fragments):
    """A value registered with ``::add-mask::`` stays masked in the console
    note and in the JSON summary — fatal error or advisory warning — when it
    is printed with its control characters or line separators, or without
    them: the masks are applied to the whole original streams before they
    are split or stripped, and their normalised forms afterwards."""
    decoded = value.replace("%0A", "\n")
    stdout_echo = "stdout echo " + decoded
    stderr_echo = "\n".join(f"stderr echo {fragment}" for fragment in
                            (decoded, *fragments))
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_OUT_TEXT",
                       f"::add-mask::{value}\n{stdout_echo}")
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_ERR_TEXT", stderr_echo)
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_JSON", _prepare_json(
        ok=False, error={"kind": kind, "message": f"denied for {decoded}",
                         "hint": f"retry without {fragments[-1]}"}))
    if kind == "sandbox-preflight":
        _runner(tmp_path).prepare()
        shown = capsys.readouterr().out
    else:
        with pytest.raises(FullsendPrepareError) as excinfo:
            _runner(tmp_path).prepare()
        shown = str(excinfo.value)
        # The console note carries the echoes, masked in place.
        assert "stdout echo ***" in shown
        assert "stderr echo ***" in shown
    assert "denied for ***" in shown
    for fragment in (decoded, *fragments):
        assert fragment not in shown
        assert fragment.replace("\u2028", "") not in shown


@pytest.mark.parametrize("kind", ["sandbox-preflight", "sandbox-cleanup"])
def test_advisory_prepare_failure_warns_and_cases_run(tmp_path, fake_bin, kind):
    """A single-attempt sandbox preflight failure (kind ``sandbox-preflight``
    or ``sandbox-cleanup``) is a warning with the kind and hint — and, for a
    failed cleanup, the sandbox left behind: both cases still run and the
    run exits 0."""
    project = _fullsend_case_project(tmp_path)
    env, _record, calls = _prepare_env(
        fake_bin, tmp_path, FAKE_FULLSEND_ARTIFACTS="1",
        FAKE_FULLSEND_PREPARE_FAIL="1", FAKE_FULLSEND_PREPARE_KIND=kind,
        FAKE_FULLSEND_PREPARE_HINT="raise sandbox_timeout_seconds",
        FAKE_FULLSEND_MASK="masked-value-123456")
    exec_result, output_dir, _workspace = _run_execute(project, env, parallelism=2)
    assert exec_result.returncode == 0, exec_result.stderr

    entries = _actual_calls(_read_calls(calls))
    assert [e["argv"][0] for e in entries] == ["prepare", "run", "run"]
    warning = next(line for line in exec_result.stdout.splitlines()
                   if "WARNING: fullsend prepare failed" in line)
    assert f"({kind}; prepare failed (fake); raise sandbox_timeout_seconds" in warning
    assert ("left-behind-sbx" in warning) == (kind == "sandbox-cleanup")
    assert "masked-value-123456" not in exec_result.stdout
    assert re.search(r"  eval \| Preparation FAILED \(exit 1\) \(\d+s\)",
                     exec_result.stdout)
    for case_id in ("case-001", "case-002"):
        assert (output_dir / "cases" / case_id / "run_result.json").is_file()


def test_cached_image_preparation_succeeds_and_cases_run(tmp_path, fake_bin):
    """An already-cached image is the cheap path: prepare reports success
    (``ok`` with a cached image), no warning is printed, and both cases
    still run after the one preparation (#348)."""
    project = _fullsend_case_project(tmp_path)
    env, _record, calls = _prepare_env(
        fake_bin, tmp_path, FAKE_FULLSEND_ARTIFACTS="1",
        FAKE_FULLSEND_PREPARE_JSON=_prepare_json(
            ok=True, image=_IMAGE, cached=True))
    exec_result, output_dir, _workspace = _run_execute(project, env, parallelism=2)
    assert exec_result.returncode == 0, exec_result.stderr

    entries = _actual_calls(_read_calls(calls))
    assert [e["argv"][0] for e in entries] == ["prepare", "run", "run"]
    assert "WARNING: fullsend prepare" not in exec_result.stdout
    assert "no 'prepare' subcommand" not in exec_result.stdout
    assert re.search(r"  eval \| Prepared \(\d+s\)", exec_result.stdout)
    for case_id in ("case-001", "case-002"):
        assert (output_dir / "cases" / case_id / "run_result.json").is_file()


def test_old_fullsend_binary_warns_and_concurrent_cases_still_run(
        tmp_path, fake_bin):
    """End to end, a fullsend that predates ``prepare`` (the fake fails both
    the capability probe and a real ``prepare`` as an unknown command) is not
    a failed run: two concurrent cases run, the exit is 0, a WARNING is on
    stdout, and the log shows the probe and then the runs — never a real
    prepare."""
    project = _fullsend_case_project(tmp_path)
    env, _record, calls = _prepare_env(
        fake_bin, tmp_path, FAKE_FULLSEND_ARTIFACTS="1",
        FAKE_FULLSEND_NO_PREPARE="1")
    exec_result, output_dir, _workspace = _run_execute(project, env, parallelism=2)
    assert exec_result.returncode == 0, exec_result.stderr
    assert "parallelism=2" in exec_result.stderr
    assert "WARNING" in exec_result.stdout
    assert "no 'prepare' subcommand" in exec_result.stdout

    # Unrelated version probes (provenance) are ignored.
    logged = [e["argv"] for e in _read_calls(calls)
              if e["argv"] not in (["--version"], ["version"])]
    assert logged[0] == ["prepare", "--help"]  # the probe, before any case
    assert [argv[0] for argv in logged[1:]] == ["run", "run"]
    assert _prepare_calls(_read_calls(calls)) == []
    for case_id in ("case-001", "case-002"):
        assert (output_dir / "cases" / case_id / "run_result.json").is_file()


def _fullsend_batch_project(tmp_path, hooks=None):
    """The two-case project in batch mode: one invocation for all cases."""
    project = _fullsend_case_project(tmp_path)
    cfg = yaml.safe_load((project / "eval.yaml").read_text())
    cfg["name"] = "fullsend-batch-prepare"
    cfg["execution"].update({"mode": "batch",
                             "arguments": "--input batch.yaml --headless"})
    cfg["outputs"] = [{"path": "artifacts", "schema": "Reports",
                       "batch_pattern": "report-{n}.md"}]
    if hooks:
        cfg["hooks"] = hooks
    (project / "eval.yaml").write_text(yaml.dump(cfg))
    return project


def test_batch_run_is_prepared_once_before_its_invocation(tmp_path, fake_bin):
    """Batch mode prepares too (#358): one prepare, after the before_all
    hooks (their env reaches it) and before the single batch invocation."""
    project = _fullsend_batch_project(tmp_path, hooks={"before_all": [{
        "command": ("cat > \"$AGENT_EVAL_HOOK_OUTPUT\" <<'HOOKEOF'\n"
                    "env:\n"
                    "  BEFORE_ALL_VAR: from_before_all\n"
                    "HOOKEOF\n"),
        "description": "Suite env output",
    }]})
    env, _record, calls = _prepare_env(fake_bin, tmp_path,
                                       FAKE_FULLSEND_ARTIFACTS="2")
    exec_result, output_dir, _workspace = _run_execute(project, env)
    assert exec_result.returncode == 0, exec_result.stderr

    entries = _actual_calls(_read_calls(calls))
    assert [e["argv"][0] for e in entries] == ["prepare", "run"]
    prepare = entries[0]
    assert prepare["argv"][1:] == [
        "rfe-creator-eval",
        "--fullsend-dir", str((project / ".fullsend").resolve()), "--json"]
    assert prepare["env"]["EVAL_FLAG"] == "on"
    assert prepare["env"]["BEFORE_ALL_VAR"] == "from_before_all"
    assert prepare["env_task"] is None
    assert entries[1]["env_task"] == "/rfe.speedrun --input batch.yaml --headless"
    lines = exec_result.stdout.splitlines()
    assert lines.index(next(line for line in lines if "| Prepared (" in line)) \
        < lines.index(next(line for line in lines if "| Running: " in line))
    assert (output_dir / "run_result.json").is_file()


def test_batch_prepare_failure_fails_the_run_before_the_invocation(
        tmp_path, fake_bin):
    """A fatal preparation failure stops a batch run before its invocation;
    after_all still runs (#358)."""
    project = _fullsend_batch_project(tmp_path, hooks={
        "after_all": [{"command": "touch $AGENT_EVAL_WORKSPACE/after_all.marker",
                       "description": "suite teardown", "on_failure": "continue"}],
    })
    env, record, calls = _prepare_env(fake_bin, tmp_path,
                                      FAKE_FULLSEND_PREPARE_FAIL="1",
                                      FAKE_FULLSEND_PREPARE_KIND=
                                      "image-unresolvable")
    exec_result, output_dir, workspace = _run_execute(project, env)
    assert exec_result.returncode == 1
    assert "preparation failed before any case ran: image-unresolvable" \
        in exec_result.stderr
    assert [e["argv"][0] for e in _actual_calls(_read_calls(calls))] == ["prepare"]
    assert not record.exists()  # the batch invocation never started
    assert not (output_dir / "run_result.json").exists()
    assert (workspace / "after_all.marker").is_file()


@pytest.mark.parametrize("env_extra, warning", [
    ({"FAKE_FULLSEND_PREPARE_FAIL": "1",
      "FAKE_FULLSEND_PREPARE_KIND": "sandbox-preflight"},
     "WARNING: fullsend prepare failed"),
    ({"FAKE_FULLSEND_NO_PREPARE": "1"}, "no 'prepare' subcommand"),
], ids=["advisory-kind", "old-binary"])
def test_batch_prepare_warning_still_runs_the_invocation(
        tmp_path, fake_bin, env_extra, warning):
    """An advisory preflight failure or a fullsend without ``prepare`` warns,
    and the batch invocation still runs (#358)."""
    project = _fullsend_batch_project(tmp_path)
    env, _record, calls = _prepare_env(fake_bin, tmp_path,
                                       FAKE_FULLSEND_ARTIFACTS="2", **env_extra)
    exec_result, output_dir, _workspace = _run_execute(project, env)
    assert exec_result.returncode == 0, exec_result.stderr
    assert warning in exec_result.stdout
    runs = [e for e in _actual_calls(_read_calls(calls)) if e["argv"][0] == "run"]
    assert len(runs) == 1
    assert (output_dir / "run_result.json").is_file()


def _run_with_extra_args(tmp_path, fake_bin, extra_args, **env_extra):
    """Two cases, parallelism 2, ``runner.extra_args`` set; returns the
    execute result, the prepare calls and the run calls."""
    project = _fullsend_case_project(tmp_path)
    cfg = yaml.safe_load((project / "eval.yaml").read_text())
    cfg["runner"]["extra_args"] = extra_args
    (project / "eval.yaml").write_text(yaml.dump(cfg))
    env, record, calls = _prepare_env(fake_bin, tmp_path,
                                      FAKE_FULLSEND_ARTIFACTS="1", **env_extra)
    exec_result, output_dir, workspace = _run_execute(project, env, parallelism=2)
    assert exec_result.returncode == 0, exec_result.stderr
    entries = _actual_calls(_read_calls(calls))
    runs = [e for e in entries if e["argv"][0] == "run"]
    assert len(runs) == 2
    return project, exec_result, _prepare_calls(entries), runs


def test_prepare_receives_forge_and_runs_keep_extra_args(tmp_path, fake_bin):
    """``--forge github`` in extra_args reaches prepare (after its fixed
    arguments); the cases keep their original args, and no blanket
    extra_args warning is printed (#348)."""
    project, exec_result, prepares, runs = _run_with_extra_args(
        tmp_path, fake_bin, ["--forge", "github"], GITHUB_ACTIONS="true")
    assert len(prepares) == 1
    assert prepares[0]["argv"] == [
        "prepare", "rfe-creator-eval",
        "--fullsend-dir", str((project / ".fullsend").resolve()), "--json",
        "--forge", "github"]
    assert prepares[0]["env"]["GITHUB_ACTIONS"] == "true"
    for run in runs:
        assert run["argv"][-2:] == ["--forge", "github"]
    assert "does not receive" not in exec_result.stdout
    assert "WARNING: fullsend prepare" not in exec_result.stdout


def test_prepare_forwards_only_supported_extra_args_in_order(tmp_path, fake_bin):
    """Mixed split and equals forms, repeated ``--env-file`` and
    ``--offline`` reach prepare in their original order and spelling;
    ``--keep-sandbox`` does not. The runs keep every original arg."""
    extra = ["--env-file", "one.env", "--keep-sandbox", "--forge=github",
             "--offline", "--event-file=event.json", "--env-file=two.env",
             "--env-file", "one.env"]
    project, exec_result, prepares, runs = _run_with_extra_args(
        tmp_path, fake_bin, extra)
    assert len(prepares) == 1
    assert prepares[0]["argv"][2:] == [
        "--fullsend-dir", str((project / ".fullsend").resolve()), "--json",
        "--env-file", "one.env", "--forge=github", "--offline",
        "--event-file=event.json", "--env-file=two.env",
        "--env-file", "one.env"]
    assert "--keep-sandbox" not in prepares[0]["argv"]
    for run in runs:
        assert run["argv"][-len(extra):] == extra
    assert "does not receive" not in exec_result.stdout
    assert "WARNING: fullsend prepare" not in exec_result.stdout


@pytest.mark.parametrize("extra_args, expected", [
    ([], []),
    (["--keep-sandbox", "--no-post-script=false", "--label", "x"], []),
    (["--forge", "gitlab"], ["--forge", "gitlab"]),
    (["--forge=gitlab", "--offline=true"], ["--forge=gitlab", "--offline=true"]),
    (["--env-file", "a", "--env-file", "a"], ["--env-file", "a", "--env-file", "a"]),
    (["--event-file", "e.json", "--keep-sandbox"], ["--event-file", "e.json"]),
    (["--forgery", "x", "--offlines"], []),
])
def test_prepare_extra_args_selection(extra_args, expected):
    assert fullsend_mod._prepare_extra_args(extra_args) == expected


_CLI_STEP_RUNNER = {"type": "cli", "command": ["bash", "-c", "echo hi"]}


def _run_multi_step(tmp_path, fake_bin, steps):
    """Two-case multi-step eval under a fullsend top-level runner, run with
    ``--parallelism 2``. Returns the execute result and the logged calls."""
    project = tmp_path / "project"
    for case_id in ("case-001", "case-002"):
        (project / "cases" / case_id).mkdir(parents=True)
        (project / "cases" / case_id / "input.yaml").write_text(
            yaml.dump({"prompt": f"hello from {case_id}"}))
    (project / ".claude" / "skills" / "rfe.speedrun").mkdir(parents=True)
    (project / ".claude" / "skills" / "rfe.speedrun" / "SKILL.md").write_text("# s")
    (project / ".fullsend").mkdir()
    (project / ".fullsend" / "config.yaml").write_text("agents: []\n")
    (project / "eval.yaml").write_text(yaml.dump({
        "name": "fullsend-multistep",
        "execution": {"steps": steps},
        "runner": {"type": "fullsend", "agent": "rfe-creator-eval"},
        "models": {"skill": "opus"},
        "dataset": {"path": "cases", "schema": "Each case has a prompt"},
    }))
    env, _record, calls = _prepare_env(fake_bin, tmp_path,
                                       FAKE_FULLSEND_ARTIFACTS="1")
    ws_result = _run_script("workspace.py", ["--config", "eval.yaml",
                                             "--run-id", "r1"],
                            cwd=project, env=env)
    assert ws_result.returncode == 0, ws_result.stderr
    workspace = next(Path(line.split(":", 1)[1].strip())
                     for line in ws_result.stdout.splitlines()
                     if line.startswith("WORKSPACE:"))
    output_dir = tmp_path / "runs" / "fullsend-multistep" / "r1"
    output_dir.mkdir(parents=True)
    exec_result = _run_script("execute.py", [
        "--workspace", str(workspace), "--model", "opus",
        "--output", str(output_dir), "--config", str(project / "eval.yaml"),
        "--run-id", "r1", "--parallelism", "2",
    ], cwd=project, env=env)
    return exec_result, (_read_calls(calls) if calls.exists() else [])


def test_multi_step_run_with_every_step_overriding_the_runner_is_not_prepared(
        tmp_path, fake_bin):
    """Concurrent multi-step cases whose steps *all* declare their own
    runner never run the top-level fullsend runner, so it is not prepared
    (#348)."""
    exec_result, entries = _run_multi_step(tmp_path, fake_bin, [
        {"id": "s1", "prompt": "{{ input.prompt }}",
         "runner": _CLI_STEP_RUNNER},
        {"id": "s2", "prompt": "{{ input.prompt }}",
         "runner": _CLI_STEP_RUNNER}])
    assert exec_result.returncode == 0, exec_result.stderr
    # Really concurrent: the exclusion is not a side effect of sequencing.
    assert "parallelism=2" in exec_result.stderr
    # Only probes (the provenance version read) may appear in the log.
    assert _actual_calls(entries) == []


def test_multi_step_run_with_an_inheriting_step_prepares_once(tmp_path,
                                                              fake_bin):
    """A step without its own runner inherits the top-level fullsend runner
    and needs its image warmed: with at least one such step, concurrent
    multi-step cases get exactly one prepare, before any case runs (#348)."""
    exec_result, entries = _run_multi_step(tmp_path, fake_bin, [
        {"id": "s1", "prompt": "{{ input.prompt }}",
         "runner": _CLI_STEP_RUNNER},
        {"id": "s2", "skill": "rfe.speedrun",
         "arguments": "{{ input.prompt }}"}])
    assert exec_result.returncode == 0, exec_result.stderr
    assert "parallelism=2" in exec_result.stderr
    actual = _actual_calls(entries)
    assert len(_prepare_calls(entries)) == 1
    assert actual[0]["argv"][0] == "prepare"  # before every case
    assert [e["argv"][0] for e in actual].count("run") == 2


def test_prepare_timeout_stops_the_process_group(tmp_path, fake_fullsend,
                                                 monkeypatch):
    """A prepare timeout terminates fullsend's whole process group: the
    child of an in-flight pull dies with the leader, not after it."""
    child_pid = tmp_path / "child.pid"
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_HANG", "1")
    monkeypatch.setenv("FAKE_FULLSEND_CHILD_PID", str(child_pid))
    runner = _runner(tmp_path, term_grace_s=2)
    with pytest.raises(FullsendPrepareError, match="Timed out"):
        runner.prepare(timeout_s=1)
    pid = int(child_pid.read_text())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"prepare left child pid {pid} alive after the timeout")


def test_non_fullsend_runner_never_prepares(tmp_path, fake_bin):
    """Two concurrent cases under a cli runner never invoke fullsend prepare,
    even with a fullsend on PATH."""
    project = tmp_path / "cli-project"
    for case_id in ("case-001", "case-002"):
        (project / "cases" / case_id).mkdir(parents=True)
        (project / "cases" / case_id / "input.yaml").write_text(
            yaml.dump({"prompt": "hello"}))
    (project / "eval.yaml").write_text(yaml.dump({
        "name": "cli-case-prepare",
        "execution": {"skill": "test-echo", "mode": "case",
                      "arguments": "{prompt}"},
        "runner": {"type": "cli", "command": ["bash", "-c", "echo hi"]},
        "models": {"skill": "test-model"},
        "dataset": {"path": "cases", "schema": "Each case has a prompt"},
    }))
    calls = tmp_path / "calls.jsonl"
    runs_dir = tmp_path / "runs"
    # A Python child must activate the venv itself, as in _prepare_env.
    env = {k: v for k, v in os.environ.items()
           if k != "_AGENT_EVAL_BOOTSTRAP_DONE"}
    env.update({
        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "AGENT_EVAL_RUNS_DIR": str(runs_dir),
        "FAKE_FULLSEND_CALLS": str(calls)})
    ws_result = _run_script("workspace.py", ["--config", "eval.yaml",
                                             "--run-id", "r1"],
                            cwd=project, env=env)
    assert ws_result.returncode == 0, ws_result.stderr
    workspace = next(Path(line.split(":", 1)[1].strip())
                     for line in ws_result.stdout.splitlines()
                     if line.startswith("WORKSPACE:"))
    output_dir = runs_dir / "test-echo" / "r1"
    output_dir.mkdir(parents=True)
    exec_result = _run_script("execute.py", [
        "--workspace", str(workspace), "--skill", "test-echo",
        "--model", "test-model", "--output", str(output_dir),
        "--config", str(project / "eval.yaml"), "--run-id", "r1",
        "--parallelism", "2",
    ], cwd=project, env=env)
    assert exec_result.returncode == 0, exec_result.stderr
    # Really concurrent, so only the runner type excludes the preparation.
    assert "parallelism=2" in exec_result.stderr
    # The fake fullsend was on PATH the whole time and was never called.
    assert not calls.exists()


# ── Run provenance ───────────────────────────────────────────────────

_IMAGE = "ghcr.io/fullsend-ai/sandbox@sha256:" + "a" * 64


def _git_init(path):
    git = ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@example.com",
           "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "init", "--allow-empty"], check=True)
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()


def _no_openshell(monkeypatch):
    real_which = fullsend_mod.shutil.which
    monkeypatch.setattr(fullsend_mod.shutil, "which",
                        lambda name, *a, **k: None if name == "openshell"
                        else real_which(name, *a, **k))


class TestParseSandboxImage:
    def test_image_and_arch_lines(self):
        console = f"-> Running agent: a\n  Image: {_IMAGE}\n  Arch: arm64\n"
        assert fullsend_mod.parse_sandbox_image(console) == (_IMAGE, "arm64")

    def test_arch_on_the_image_line_and_ansi_codes(self):
        console = f"\x1b[32m✓\x1b[0m Image: {_IMAGE} (amd64)\n"
        assert fullsend_mod.parse_sandbox_image(console) == (_IMAGE, "amd64")

    def test_first_image_line_wins(self):
        console = f"Image: {_IMAGE}\nImage: other:latest\n"
        assert fullsend_mod.parse_sandbox_image(console)[0] == _IMAGE

    def test_absent(self):
        console = ("Image override via FULLSEND_SANDBOX_IMAGE: a -> b\n"
                   "WARNING: FULLSEND_SANDBOX_ARCH=\"x\" is not a supported "
                   "architecture (amd64, arm64), using host arch amd64\n")
        assert fullsend_mod.parse_sandbox_image(console) == (None, None)


class TestProbeVersion:
    def test_falls_back_to_version_flag(self, fake_bin, fake_fullsend):
        """The real CLI has no `version` subcommand; `--version` answers
        `fullsend version <v>`."""
        assert fullsend_mod.probe_version("fullsend", ("fullsend",)) == "0.49.0"

    def test_version_subcommand_is_an_unknown_command(self, fake_bin, fake_fullsend):
        proc = subprocess.run(["fullsend", "version"], capture_output=True, text=True,
                              check=False)
        assert proc.returncode == 1
        assert "unknown command" in proc.stderr

    def test_missing_binary_is_none(self, tmp_path):
        assert fullsend_mod.probe_version(str(tmp_path / "nope"), ("fullsend",)) is None
        assert fullsend_mod.probe_version(None) is None


class TestProvenance:
    def test_fields_from_console_output(self, tmp_path, fake_fullsend, monkeypatch):
        _no_openshell(monkeypatch)
        runner = _runner(tmp_path)
        ws = _workspace(tmp_path)
        result = runner.execute("rfe.speedrun", "", ws, "opus")
        prov = runner.provenance([result.stderr])
        assert set(prov) == set(fullsend_mod.PROVENANCE_KEYS)
        assert prov["fullsend_agent"] == "rfe-creator-eval"
        assert prov["fullsend_version"] == "0.49.0"
        assert prov["sandbox_image"] == _IMAGE
        assert prov["sandbox_image_source"] == "fullsend-output"
        assert prov["sandbox_arch"] == "arm64"
        assert prov["openshell_version"] is None

    def test_console_image_overrides_harness_file(self, tmp_path, fake_fullsend,
                                                  monkeypatch):
        """An Image: line (e.g. after FULLSEND_SANDBOX_IMAGE) beats the pin."""
        runner = _runner(tmp_path)
        harness = Path(runner._fullsend_dir) / "harness"
        harness.mkdir()
        (harness / "rfe-creator-eval.yaml").write_text("image: pinned:1\n")
        monkeypatch.setenv("FAKE_FULLSEND_IMAGE", "override:2")
        result = runner.execute("rfe.speedrun", "", _workspace(tmp_path), "opus")
        prov = runner.provenance([result.stderr])
        assert prov["sandbox_image"] == "override:2"
        assert prov["sandbox_image_source"] == "fullsend-output"

    def test_harness_file_fallback(self, tmp_path, fake_fullsend, monkeypatch, capsys):
        runner = _runner(tmp_path)
        harness = Path(runner._fullsend_dir) / "harness"
        harness.mkdir()
        (harness / "rfe-creator-eval.yaml").write_text(
            "agent: agents/rfe.md\nimage: ghcr.io/x/sandbox@sha256:" + "b" * 64 + "\n")
        monkeypatch.setenv("FAKE_FULLSEND_NO_IMAGE", "1")
        result = runner.execute("rfe.speedrun", "", _workspace(tmp_path), "opus")
        prov = runner.provenance([result.stderr])
        assert prov["sandbox_image"] == "ghcr.io/x/sandbox@sha256:" + "b" * 64
        assert prov["sandbox_image_source"] == "harness-file"
        assert prov["sandbox_arch"] is None
        assert "harness file" in capsys.readouterr().out

    def test_registered_source_harness_file_without_harness_dir(
            self, tmp_path, fake_fullsend, monkeypatch):
        """A per-repo install registers the agent under agents[].source and has
        no harness/ directory; the image comes from that file."""
        monkeypatch.setenv("FAKE_FULLSEND_NO_IMAGE", "1")
        runner = _runner(tmp_path)
        fs_dir = Path(runner._fullsend_dir)
        (fs_dir / "sub").mkdir()
        (fs_dir / "sub" / "agent.yaml").write_text(
            "agent: agents/a.md\nimage: ghcr.io/x/sandbox@sha256:" + "c" * 64 + "\n")
        (fs_dir / "config.yaml").write_text(yaml.dump({"agents": [
            {"name": "code", "model": "opus"},
            {"source": "sub/agent.yaml#v1", "name": "Rfe-Creator-Eval"}]}))
        assert not (fs_dir / "harness").exists()
        result = runner.execute("rfe.speedrun", "", _workspace(tmp_path), "opus")
        assert "Image:" not in result.stderr
        prov = runner.provenance([result.stderr])
        assert prov["sandbox_image"] == "ghcr.io/x/sandbox@sha256:" + "c" * 64
        assert prov["sandbox_image_source"] == "harness-file"

    def test_registered_source_matches_stem_and_last_enabled_entry(self, tmp_path):
        fs_dir = Path(_runner(tmp_path)._fullsend_dir)
        for name, image in (("first", "one:1"), ("second", "two:2"), ("third", "three:3")):
            (fs_dir / name).mkdir()
            (fs_dir / name / "rfe-creator-eval.yaml").write_text(f"image: {image}\n")
        (fs_dir / "config.yaml").write_text(yaml.dump({"agents": [
            {"source": "first/rfe-creator-eval.yaml"},
            {"source": "second/RFE-Creator-Eval.yaml"},
            {"source": "third/rfe-creator-eval.yaml", "enabled": False}]}))
        (fs_dir / "second" / "RFE-Creator-Eval.yaml").write_text("image: two:2\n")
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") == "two:2"

    @pytest.mark.parametrize("entry", [
        {"source": "https://example.com/org/repo/rfe-creator-eval.yaml"},
        {"name": "rfe-creator-eval", "model": "opus"},
        {"source": "../outside/rfe-creator-eval.yaml"},
        {"source": "/abs/rfe-creator-eval.yaml"},
    ])
    def test_url_override_only_and_escaping_entries_have_no_image(
            self, tmp_path, entry):
        """A matching entry decides the answer: harness/<agent>.yaml is not
        consulted when fullsend would not load it."""
        fs_dir = Path(_runner(tmp_path)._fullsend_dir)
        (fs_dir / "harness").mkdir()
        (fs_dir / "harness" / "rfe-creator-eval.yaml").write_text("image: pinned:1\n")
        (fs_dir.parent / "outside").mkdir()
        (fs_dir.parent / "outside" / "rfe-creator-eval.yaml").write_text("image: out:1\n")
        (fs_dir / "config.yaml").write_text(yaml.dump({"agents": [entry]}))
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") is None

    def test_unregistered_agent_falls_back_to_harness_dir(self, tmp_path):
        fs_dir = Path(_runner(tmp_path)._fullsend_dir)
        (fs_dir / "harness").mkdir()
        (fs_dir / "harness" / "rfe-creator-eval.yaml").write_text("image: pinned:1\n")
        (fs_dir / "config.yaml").write_text(yaml.dump({"agents": [{"name": "code"}]}))
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") == "pinned:1"

    def test_config_yaml_symlinked_outside_is_not_read(self, tmp_path):
        """config.yaml that resolves outside fullsend_dir is ignored like an
        escaping source: the harness/ fallback answers instead."""
        fs_dir = Path(_runner(tmp_path)._fullsend_dir)
        (fs_dir / "harness").mkdir()
        (fs_dir / "harness" / "rfe-creator-eval.yaml").write_text("image: pinned:1\n")
        (fs_dir / "sub").mkdir()
        (fs_dir / "sub" / "agent.yaml").write_text("image: registered:1\n")
        outside = tmp_path / "outside-config.yaml"
        outside.write_text(yaml.dump({"agents": [
            {"name": "rfe-creator-eval", "source": "sub/agent.yaml"}]}))
        (fs_dir / "config.yaml").symlink_to(outside)
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") == "pinned:1"

    @pytest.mark.parametrize("suffix", [".yaml", ".yml"])
    def test_legacy_harness_file_symlinked_outside_is_not_read(self, tmp_path, suffix):
        fs_dir = Path(_runner(tmp_path)._fullsend_dir)
        (fs_dir / "harness").mkdir()
        outside = tmp_path / "outside-harness.yaml"
        outside.write_text("image: out:1\n")
        (fs_dir / "harness" / f"rfe-creator-eval{suffix}").symlink_to(outside)
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") is None

    def test_legacy_harness_file_symlinked_inside_is_read(self, tmp_path):
        fs_dir = Path(_runner(tmp_path)._fullsend_dir)
        (fs_dir / "harness").mkdir()
        (fs_dir / "shared.yaml").write_text("image: shared:1\n")
        (fs_dir / "harness" / "rfe-creator-eval.yaml").symlink_to(fs_dir / "shared.yaml")
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") == "shared:1"

    def test_child_harness_image_from_local_base(
            self, tmp_path, fake_fullsend, monkeypatch):
        """A child harness that leaves image: to its base: (resolved relative
        to the child file) records the base's pin as the harness-file image."""
        monkeypatch.setenv("FAKE_FULLSEND_NO_IMAGE", "1")
        runner = _runner(tmp_path)
        fs_dir = Path(runner._fullsend_dir)
        (fs_dir / "sub").mkdir()
        (fs_dir / "sub" / "rfe-creator.yaml").write_text(
            "agent: agents/rfe.md\nimage: ghcr.io/x/sandbox@sha256:" + "d" * 64 + "\n")
        (fs_dir / "sub" / "rfe-creator-eval.yaml").write_text(
            "base: rfe-creator.yaml\nagent: agents/rfe-eval.md\n")
        (fs_dir / "config.yaml").write_text(yaml.dump({"agents": [
            {"source": "sub/rfe-creator-eval.yaml"}]}))
        result = runner.execute("rfe.speedrun", "", _workspace(tmp_path), "opus")
        assert "Image:" not in result.stderr
        prov = runner.provenance([result.stderr])
        assert prov["sandbox_image"] == "ghcr.io/x/sandbox@sha256:" + "d" * 64
        assert prov["sandbox_image_source"] == "harness-file"

    @pytest.mark.parametrize("child_image, expected", [
        ("image: child:1\n", "child:1"),
        ("image: ''\n", "base:1"),
        ("image: '  '\n", "base:1"),
        ("", "base:1"),
    ], ids=["child-wins", "empty-falls-through", "blank-falls-through", "unset"])
    def test_base_chain_child_image_overrides_only_when_non_empty(
            self, tmp_path, child_image, expected):
        fs_dir = Path(_runner(tmp_path)._fullsend_dir)
        (fs_dir / "harness").mkdir()
        (fs_dir / "harness" / "base.yaml").write_text("image: base:1\n")
        (fs_dir / "harness" / "rfe-creator-eval.yaml").write_text(
            "base: base.yaml\n" + child_image)
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") == expected

    def test_base_chain_three_levels_reaches_root_image(self, tmp_path):
        fs_dir = Path(_runner(tmp_path)._fullsend_dir)
        (fs_dir / "harness").mkdir()
        (fs_dir / "common").mkdir()
        (fs_dir / "common" / "root.yaml").write_text("image: root:1\n")
        (fs_dir / "harness" / "middle.yaml").write_text(
            "base: ../common/root.yaml\nimage: ''\n")
        (fs_dir / "harness" / "rfe-creator-eval.yaml").write_text("base: middle.yaml\n")
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") == "root:1"

    def test_base_chain_cycle_is_none(self, tmp_path):
        fs_dir = Path(_runner(tmp_path)._fullsend_dir)
        (fs_dir / "harness").mkdir()
        (fs_dir / "harness" / "a.yaml").write_text("base: rfe-creator-eval.yaml\n")
        (fs_dir / "harness" / "rfe-creator-eval.yaml").write_text("base: a.yaml\n")
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") is None

    def test_base_chain_self_reference_is_none(self, tmp_path):
        fs_dir = Path(_runner(tmp_path)._fullsend_dir)
        (fs_dir / "harness").mkdir()
        (fs_dir / "harness" / "rfe-creator-eval.yaml").write_text(
            "base: ./rfe-creator-eval.yaml\n")
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") is None

    def test_base_chain_longer_than_bound_is_none(self, tmp_path):
        fs_dir = Path(_runner(tmp_path)._fullsend_dir)
        harness = fs_dir / "harness"
        harness.mkdir()
        depth = fullsend_mod._MAX_BASE_CHAIN
        (harness / "rfe-creator-eval.yaml").write_text("base: b1.yaml\n")
        for i in range(1, depth):
            (harness / f"b{i}.yaml").write_text(f"base: b{i + 1}.yaml\n")
        (harness / f"b{depth}.yaml").write_text("image: deep:1\n")
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") is None
        (harness / f"b{depth - 1}.yaml").write_text("image: deep:1\n")
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") == "deep:1"

    @pytest.mark.parametrize("base", [
        "https://example.com/org/repo/base.yaml",
        "../../outside/base.yaml",
        "ABSOLUTE",
        "missing.yaml",
        "broken.yaml",
        "[base.yaml]",
    ], ids=["url", "escaping", "absolute", "missing", "unparsable", "not-a-string"])
    def test_base_chain_unfollowable_base_is_none(self, tmp_path, base):
        fs_dir = Path(_runner(tmp_path)._fullsend_dir)
        (fs_dir / "harness").mkdir()
        (fs_dir.parent / "outside").mkdir()
        (fs_dir.parent / "outside" / "base.yaml").write_text("image: out:1\n")
        (fs_dir / "harness" / "broken.yaml").write_text("image: [unclosed\n")
        if base == "ABSOLUTE":
            base = str(fs_dir.parent / "outside" / "base.yaml")
        (fs_dir / "harness" / "rfe-creator-eval.yaml").write_text(f"base: {base}\n")
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") is None

    @pytest.mark.parametrize("raises", [False, True], ids=["real-loop", "resolve-raises"])
    def test_looping_symlink_in_fullsend_dir_nulls_only_the_image(
            self, tmp_path, fake_fullsend, monkeypatch, capsys, raises):
        """A self-referential symlink under fullsend_dir must not escape
        provenance(): only sandbox_image is null; version fields survive.
        Path.resolve() raises RuntimeError/OSError on a loop before Python 3.13,
        so ``resolve-raises`` forces that for every Python."""
        _no_openshell(monkeypatch)
        monkeypatch.setenv("FAKE_FULLSEND_NO_IMAGE", "1")
        runner = _runner(tmp_path)
        fs_dir = Path(runner._fullsend_dir)
        loop = fs_dir / "loop.yaml"
        loop.symlink_to(loop)
        (fs_dir / "config.yaml").write_text(yaml.dump({"agents": [
            {"name": "rfe-creator-eval", "source": "loop.yaml"}]}))
        if raises:
            real_resolve = Path.resolve

            def resolve(self, *args, **kwargs):
                if self.name == "loop.yaml":
                    raise RuntimeError("Symlink loop from " + str(self))
                return real_resolve(self, *args, **kwargs)

            monkeypatch.setattr(Path, "resolve", resolve)
            assert fullsend_mod._contained(fs_dir, loop) is None
        result = runner.execute("rfe.speedrun", "", _workspace(tmp_path), "opus")
        assert "Image:" not in result.stderr
        prov = runner.provenance([result.stderr])
        assert prov["fullsend_agent"] == "rfe-creator-eval"
        assert prov["fullsend_version"] == "0.49.0"
        assert prov["sandbox_image"] is None
        assert prov["sandbox_image_source"] is None
        assert "sandbox_image is null" in capsys.readouterr().out

    def test_looping_symlink_keeps_other_fields_in_run_params(
            self, tmp_path, fake_fullsend, monkeypatch):
        import execute
        _no_openshell(monkeypatch)
        monkeypatch.setenv("FAKE_FULLSEND_NO_IMAGE", "1")
        runner = _runner(tmp_path)
        fs_dir = Path(runner._fullsend_dir)
        loop = fs_dir / "loop.yaml"
        loop.symlink_to(loop)
        (fs_dir / "config.yaml").write_text(yaml.dump({"agents": [
            {"name": "rfe-creator-eval", "source": "loop.yaml"}]}))
        real_resolve = Path.resolve

        def resolve(self, *args, **kwargs):
            if self.name == "loop.yaml":
                raise RuntimeError("Symlink loop from " + str(self))
            return real_resolve(self, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", resolve)
        params = execute._with_runner_provenance(
            {"execution_mode": "case"}, runner, [])
        assert params["execution_mode"] == "case"
        assert params["fullsend_agent"] == "rfe-creator-eval"
        assert params["fullsend_version"] == "0.49.0"
        assert params["sandbox_image"] is None

    def test_unparseable_yaml_warning_names_path_not_parser_text(
            self, tmp_path, capsys):
        fs_dir = Path(_runner(tmp_path)._fullsend_dir)
        (fs_dir / "config.yaml").write_text(
            "agents: [SECRET-VALUE\n  - {unclosed: \"SECRET-VALUE\n")
        assert fullsend_mod.harness_file_image(fs_dir, "rfe-creator-eval") is None
        out = capsys.readouterr().out
        assert f"{fs_dir / 'config.yaml'} could not be parsed" in out
        assert "SECRET-VALUE" not in out
        assert "line" not in out.replace("could not be parsed", "")

    def test_everything_missing_is_null_with_warnings(self, tmp_path, monkeypatch,
                                                      capsys):
        _no_openshell(monkeypatch)
        runner = _runner(tmp_path, binary=str(tmp_path / "missing-fullsend"))
        prov = runner.provenance(["no image here", None])
        assert prov["fullsend_agent"] == "rfe-creator-eval"
        for key in ("fullsend_version", "openshell_version", "sandbox_image",
                    "sandbox_image_source", "sandbox_arch", "agent_harness_commit"):
            assert prov[key] is None, key
        out = capsys.readouterr().out
        assert "openshell is not on PATH" in out
        assert "not inside a git checkout" in out
        assert "sandbox_image is null" in out

    def test_openshell_version_and_harness_commit(self, tmp_path, monkeypatch):
        bin_dir = tmp_path / "osbin"
        bin_dir.mkdir()
        openshell = bin_dir / "openshell"
        openshell.write_text(f"#!{sys.executable}\nimport sys\n"
                             "sys.exit(2) if sys.argv[1:] == ['version'] "
                             "else print('openshell 0.0.36')\n")
        openshell.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        runner = _runner(tmp_path)
        sha = _git_init(tmp_path / "project")
        prov = runner.provenance([])
        assert prov["openshell_version"] == "0.0.36"
        assert prov["agent_harness_commit"] == sha


class TestProvenanceUsesInvocationEnvironment:
    def test_runner_env_path_selects_the_probed_installs(
            self, tmp_path, fake_fullsend, monkeypatch):
        """runner.env.PATH pins a different fullsend/OpenShell than the
        caller's PATH; provenance records the pinned ones."""
        pinned = tmp_path / "pinned"
        pinned.mkdir()
        for name, text in (("fullsend", "fullsend version 9.9.9"),
                           ("openshell", "openshell 7.7.7")):
            exe = pinned / name
            exe.write_text(f"#!{sys.executable}\nimport sys\n"
                           f"print({text!r}) if sys.argv[1:] == ['version'] "
                           "else sys.exit(2)\n")
            exe.chmod(0o755)
        # The caller's PATH has the fake fullsend (0.49.0), not these installs.
        runner = _runner(tmp_path, runner_env={"PATH": str(pinned)})
        prov = runner.provenance([])
        assert prov["fullsend_version"] == "9.9.9"
        assert prov["openshell_version"] == "7.7.7"

    def test_without_override_the_caller_path_is_used(self, tmp_path, fake_fullsend):
        assert _runner(tmp_path).provenance([])["fullsend_version"] == "0.49.0"


class TestCaseConsoleLogs:
    def test_multi_step_case_collects_every_step_log(self, tmp_path):
        """The case-root stderr.log holds only the final step; an earlier
        fullsend step's Image: line (an override) must still be found."""
        import execute
        case_dir = tmp_path / "cases" / "case-001"
        for step, text in (("a", f"Image: override:2\nArch: arm64\n"),
                           ("b", "no image line here\n")):
            (case_dir / "steps" / step).mkdir(parents=True)
            (case_dir / "steps" / step / "stderr.log").write_text(text)
        (case_dir / "stderr.log").write_text("no image line here\n")
        texts = execute._case_console_logs(
            tmp_path, {"case-001": {"steps": {"a": {}, "b": {}}}})
        assert len(texts) == 2
        assert fullsend_mod.parse_sandbox_image(texts[0]) == ("override:2", "arm64")

    def test_single_step_case_reads_root_log(self, tmp_path):
        import execute
        case_dir = tmp_path / "cases" / "case-001"
        case_dir.mkdir(parents=True)
        (case_dir / "stderr.log").write_text("Image: x:1\n")
        assert execute._case_console_logs(
            tmp_path, {"case-001": {"exit_code": 0}}) == ["Image: x:1\n"]

    def test_provenance_keeps_override_from_earlier_step(
            self, tmp_path, fake_fullsend, monkeypatch):
        import execute
        case_dir = tmp_path / "out" / "cases" / "case-001"
        for step, text in (("fs", "Image: override:2\n"), ("other", "plain\n")):
            (case_dir / "steps" / step).mkdir(parents=True)
            (case_dir / "steps" / step / "stderr.log").write_text(text)
        (case_dir / "stderr.log").write_text("plain\n")
        texts = execute._case_console_logs(
            tmp_path / "out", {"case-001": {"steps": {"fs": {}, "other": {}}}})
        prov = _runner(tmp_path).provenance(texts)
        assert prov["sandbox_image"] == "override:2"
        assert prov["sandbox_image_source"] == "fullsend-output"


def test_execute_py_case_mode_records_provenance_in_report(tmp_path, fake_bin):
    """A case-mode run writes the provenance fields into the run-level
    run_result.json, and the report's run header shows them."""
    project = tmp_path / "project"
    for case_id in ("case-001", "case-002"):
        (project / "cases" / case_id).mkdir(parents=True)
        (project / "cases" / case_id / "input.yaml").write_text(
            yaml.dump({"prompt": f"idea from {case_id}"}))
    (project / ".claude" / "skills" / "rfe.create").mkdir(parents=True)
    (project / ".claude" / "skills" / "rfe.create" / "SKILL.md").write_text("# s")
    (project / ".fullsend").mkdir()
    (project / ".fullsend" / "config.yaml").write_text("agents: []\n")
    (project / "eval.yaml").write_text(yaml.dump({
        "name": "fullsend-case",
        "execution": {"mode": "case", "skill": "rfe.create",
                      "arguments": "{prompt}"},
        "runner": {"type": "fullsend", "agent": "rfe-creator-eval"},
        "models": {"skill": "opus"},
        "dataset": {"path": "cases", "schema": "Each case has a prompt"},
        "outputs": [{"path": "artifacts", "schema": "Reports"}],
    }))
    sha = _git_init(project)

    runs_dir = tmp_path / "runs"
    env = {k: v for k, v in os.environ.items()
           if k not in ("_AGENT_EVAL_BOOTSTRAP_DONE", "FAKE_FULLSEND_EXIT",
                        "FAKE_FULLSEND_SLEEP", "FAKE_FULLSEND_NO_IMAGE",
                        "FAKE_FULLSEND_IMAGE")}
    env.update({
        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "AGENT_EVAL_RUNS_DIR": str(runs_dir),
        "FAKE_FULLSEND_RECORD": str(tmp_path / "record.json"),
    })
    ws_result = _run_script("workspace.py", ["--config", "eval.yaml", "--run-id", "r1"],
                            cwd=project, env=env)
    assert ws_result.returncode == 0, ws_result.stderr
    workspace = next(Path(line.split(":", 1)[1].strip())
                     for line in ws_result.stdout.splitlines()
                     if line.startswith("WORKSPACE:"))
    output_dir = runs_dir / "fullsend-case" / "r1"
    output_dir.mkdir(parents=True)
    exec_result = _run_script("execute.py", [
        "--workspace", str(workspace), "--model", "opus",
        "--output", str(output_dir), "--config", str(project / "eval.yaml"),
        "--run-id", "r1",
    ], cwd=project, env=env)
    assert exec_result.returncode == 0, exec_result.stderr + exec_result.stdout

    run_result = json.loads((output_dir / "run_result.json").read_text())
    params = run_result["eval_params"]
    assert params["fullsend_agent"] == "rfe-creator-eval"
    assert params["fullsend_version"] == "0.49.0"
    assert params["sandbox_image"] == _IMAGE
    assert params["sandbox_image_source"] == "fullsend-output"
    assert params["sandbox_arch"] == "arm64"
    assert params["agent_harness_commit"] == sha
    assert "openshell_version" in params
    # Run-level only: per-case results do not carry the provenance.
    for case in run_result["per_case"].values():
        assert "sandbox_image" not in case

    from report import _render_run_config
    html = _render_run_config(run_result)
    assert "<dt>fullsend Version</dt><dd>0.49.0</dd>" in html
    assert f"<dt>Sandbox Image</dt><dd>{_IMAGE}</dd>" in html
    assert "<dt>Sandbox Image Source</dt><dd>fullsend-output</dd>" in html
    assert f"<dt>Agent Harness Commit</dt><dd>{sha}</dd>" in html
    assert "<dt>fullsend Agent</dt><dd>rfe-creator-eval</dd>" in html
    assert "<dt>OpenShell Version</dt>" in html


class TestProvenanceNeverFailsTheRun:
    class _Runner:
        name = "fullsend"

        def provenance(self, console_texts):
            return {"fullsend_agent": "a", "texts": len(console_texts)}

    def test_log_collection_failure_is_guarded(self, capsys):
        import execute

        def boom():
            raise PermissionError("unsearchable case directory")

        params = execute._with_runner_provenance({"execution_mode": "case"},
                                                 self._Runner(), boom)
        assert params == {"execution_mode": "case"}
        assert "could not record fullsend provenance" in capsys.readouterr().err

    @pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0,
                        reason="permission bits do not restrict root")
    def test_unreadable_case_dir_still_yields_params(self, tmp_path):
        import execute
        case_dir = tmp_path / "cases" / "case-001"
        case_dir.mkdir(parents=True)
        (case_dir / "stderr.log").write_text("Image: x:1\n")
        case_dir.chmod(0o000)
        try:
            params = execute._with_runner_provenance(
                {"execution_mode": "case"}, self._Runner(),
                lambda: execute._case_console_logs(tmp_path, {"case-001": {}}))
        finally:
            case_dir.chmod(0o755)
        assert params["execution_mode"] == "case"

    def test_log_collection_skipped_without_provenance(self):
        import execute

        class _Plain:
            name = "claude-code"

        def boom():
            raise AssertionError("logs must not be collected")

        assert execute._with_runner_provenance({"a": 1}, _Plain(), boom) == {"a": 1}

    def test_callable_texts_are_passed_to_provenance(self):
        import execute
        params = execute._with_runner_provenance({}, self._Runner(), lambda: ["x", "y"])
        assert params["texts"] == 2


class TestProvenanceKeysOnRunnerAbstraction:
    def test_only_fullsend_declares_keys(self):
        assert EvalRunner.PROVENANCE_KEYS == ()
        assert RUNNERS["fullsend"].PROVENANCE_KEYS == fullsend_mod.PROVENANCE_KEYS
        for name, cls in RUNNERS.items():
            if name != "fullsend":
                assert cls.PROVENANCE_KEYS == (), name


class TestOtherRunnersUnchanged:
    def test_runner_without_provenance_adds_no_keys(self):
        import execute

        class _Runner:
            name = "claude-code"

        params = {"execution_mode": "case"}
        merged = execute._with_runner_provenance(params, _Runner(), ["Image: x:1"])
        assert merged == params
        assert not set(fullsend_mod.PROVENANCE_KEYS) & set(merged)

    def test_report_header_has_no_fullsend_rows(self):
        from report import _render_run_config
        html = _render_run_config({"model": "m", "agent": "claude-code",
                                   "eval_params": {"execution_mode": "case"}})
        for label in ("fullsend Version", "OpenShell Version", "Sandbox Image",
                      "Agent Harness Commit", "fullsend Agent"):
            assert label not in html

    def test_report_header_shows_recorded_null_as_dash(self):
        from report import _render_run_config
        html = _render_run_config({"model": "m", "eval_params": {
            "fullsend_agent": "a", "openshell_version": None}})
        assert "<dt>OpenShell Version</dt><dd>—</dd>" in html


# ── Review hardening ─────────────────────────────────────────────────

def _assistant(msg_id, model="claude-opus-4-6", inp=1, out=1):
    return {"type": "assistant", "message": {
        "id": msg_id, "model": model, "role": "assistant",
        "content": [{"type": "text", "text": "x"}],
        "usage": {"input_tokens": inp, "output_tokens": out}}}


def _result(cost, model_usage):
    return {"type": "result", "subtype": "success", "total_cost_usd": cost,
            "modelUsage": model_usage}


def _write_iteration(run, number, events):
    it = run / f"iteration-{number}"
    it.mkdir(parents=True)
    (it / "output.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
    return it


def _killpg_permitted():
    """False in sandboxes that refuse group signalling (the helper then falls
    back to signalling the leader only)."""
    probe = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             start_new_session=True)
    try:
        os.killpg(probe.pid, 0)
        return True
    except OSError:
        return False
    finally:
        probe.kill()
        probe.wait()


def _alive(pid):
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


class TestPerIterationUsage:
    def test_two_completed_iterations_are_summed(self, tmp_path):
        ws = _workspace(tmp_path)
        run = ws / ".fullsend-runs" / "fs-sandbox-1"
        _write_iteration(run, 1, [
            _assistant("m1"),
            _result(0.10, {"claude-opus-4-6": {
                "inputTokens": 100, "outputTokens": 50,
                "cacheReadInputTokens": 7, "costUSD": 0.10}})])
        _write_iteration(run, 2, [
            _assistant("m2", "claude-haiku-4-5"),
            _result(0.20, {
                "claude-opus-4-6": {"inputTokens": 10, "outputTokens": 5, "costUSD": 0.15},
                "claude-haiku-4-5": {"inputTokens": 3, "outputTokens": 2, "costUSD": 0.05}})])
        result = _runner(tmp_path)._map_run_dir(
            ws / ".fullsend-runs", ws, exit_code=0, console_stdout="",
            console_stderr="", duration=1.0)
        assert result.cost_usd == pytest.approx(0.30)
        assert result.token_usage == {
            "input": 113, "output": 57, "cache_read": 7, "cache_create": 0}
        opus = result.per_model_usage["claude-opus-4-6"]
        assert (opus["input"], opus["output"]) == (110, 55)
        assert opus["cost_usd"] == pytest.approx(0.25)
        assert result.per_model_usage["claude-haiku-4-5"]["cost_usd"] == pytest.approx(0.05)
        assert result.num_turns == 2
        assert result.models_used == ["claude-haiku-4-5", "claude-opus-4-6"]

    def test_timed_out_partial_iteration_still_counts_its_tokens(self, tmp_path):
        ws = _workspace(tmp_path)
        run = ws / ".fullsend-runs" / "fs-sandbox-1"
        _write_iteration(run, 1, [
            _assistant("m1"),
            _result(0.10, {"claude-opus-4-6": {
                "inputTokens": 100, "outputTokens": 50, "costUSD": 0.10}})])
        # The later iteration never reached a result event.
        _write_iteration(run, 2, [_assistant("m2", inp=4, out=2)])
        result = _runner(tmp_path)._map_run_dir(
            ws / ".fullsend-runs", ws, exit_code=-1, console_stdout="",
            console_stderr="", duration=1.0)
        assert result.cost_usd == pytest.approx(0.10)
        assert result.token_usage["input"] == 104
        assert result.token_usage["output"] == 52
        assert result.per_model_usage["claude-opus-4-6"]["input"] == 100
        assert result.num_turns == 2


class TestInterruptCleanup:
    def test_keyboard_interrupt_stops_group_and_reraises(self, tmp_path, monkeypatch):
        ws = _workspace(tmp_path)
        pidfile = tmp_path / "pids.json"
        code = (
            "import json, os, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pidfile)!r}, 'w').write(json.dumps([os.getpid(), child.pid]))\n"
            "time.sleep(60)\n")

        # Ctrl-C reaches the main thread while it blocks in the console
        # readers' join (a signal interrupts the lock acquire underneath), so
        # that is where the fake raises it from.
        real_join = fullsend_mod._ConsoleCapture.join
        interrupted = []

        def interrupting_join(self, timeout_s):
            if not interrupted:
                interrupted.append(True)
                deadline = time.monotonic() + 10
                while not pidfile.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                raise KeyboardInterrupt
            return real_join(self, timeout_s)

        monkeypatch.setattr(fullsend_mod._ConsoleCapture, "join", interrupting_join)
        runner = _runner(tmp_path, term_grace_s=2)
        with pytest.raises(KeyboardInterrupt):
            runner._run([sys.executable, "-c", code], ws, dict(os.environ), 60)
        leader, child = json.loads(pidfile.read_text())
        deadline = time.monotonic() + 5
        while (_alive(leader) or _alive(child)) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(leader)
        if _killpg_permitted():
            assert not _alive(child)

    def test_interrupt_with_a_pipe_held_outside_the_group(
            self, tmp_path, monkeypatch, capsys):
        # Ctrl-C while a descendant outside the group holds the pipes: the
        # cleanup is bounded (the grace, then the pipe drain) and the readers
        # are detached — a line the holder writes later is neither forwarded
        # nor kept — and they close the pipes at EOF.
        monkeypatch.setattr(fullsend_mod, "_PIPE_DRAIN_S", 1.0)
        captures = _record_captures(monkeypatch)
        script, flag = _pipe_holding_fullsend(tmp_path)
        recording = fullsend_mod._ConsoleCapture
        real_join = recording.join
        interrupted = []

        def interrupting_join(self, timeout_s):
            if not interrupted:
                interrupted.append(True)
                deadline = time.monotonic() + 10
                while "holder " not in self.raw_stdout and time.monotonic() < deadline:
                    time.sleep(0.05)
                raise KeyboardInterrupt
            return real_join(self, timeout_s)

        monkeypatch.setattr(recording, "join", interrupting_join)
        runner = _runner(tmp_path, term_grace_s=1, log_prefix="eval")
        start = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            runner._run([str(script)], _workspace(tmp_path), dict(os.environ), 60)
        elapsed = time.monotonic() - start
        ((proc, console),) = captures
        holder = _holder_pid(console.raw_stdout)
        try:
            assert elapsed < 10
            assert proc.poll() is not None  # the leader was stopped and reaped
            assert "  ✓ Sandbox created (1.0s)" in _streamed(capsys)
            assert not proc.stdout.closed  # the holder has it: its reader is up
            flag.write_text("")
            assert console.join(10)  # the holder wrote its line and exited: EOF
            assert proc.stdout.closed and proc.stderr.closed
            assert "Late line" not in capsys.readouterr().out
            assert "Late line" not in console.raw_stdout
        finally:
            _kill_quietly(holder)

    def test_interrupt_during_the_timeout_teardown_still_detaches(
            self, tmp_path, monkeypatch, capsys):
        # Ctrl-C landing inside the timeout handler (the term-grace wait, the
        # drain) propagates past the interrupt handler, a sibling clause: the
        # readers are detached all the same, so a line the holder writes
        # later is neither forwarded under this case's prefix nor kept.
        monkeypatch.setattr(fullsend_mod, "_PIPE_DRAIN_S", 1.0)
        captures = _record_captures(monkeypatch)
        script, flag = _pipe_holding_fullsend(tmp_path)

        def interrupted_terminate(proc, grace_s, **kwargs):
            raise KeyboardInterrupt  # during the term-grace wait

        monkeypatch.setattr(
            fullsend_mod, "terminate_process_group", interrupted_terminate)
        runner = _runner(tmp_path, term_grace_s=1, log_prefix="eval")
        with pytest.raises(KeyboardInterrupt):
            runner._run([str(script)], _workspace(tmp_path), dict(os.environ), 3)
        ((proc, console),) = captures
        holder = _holder_pid(console.raw_stdout)
        try:
            assert "  ✓ Sandbox created (1.0s)" in _streamed(capsys)
            flag.write_text("")
            proc.kill()  # the leader was never stopped: the fake raised instead
            proc.wait(timeout=5)
            assert console.join(10)  # the holder wrote its line and exited: EOF
            assert proc.stdout.closed and proc.stderr.closed
            assert "Late line" not in capsys.readouterr().out
            assert "Late line" not in console.raw_stdout
        finally:
            _kill_quietly(holder)
            _kill_quietly(proc.pid)


class TestSettingsFailClosed:
    def test_malformed_settings_with_env_secret_refuses_the_run(
            self, tmp_path, fake_fullsend):
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        (ws / ".claude" / "settings.json").write_text(
            '{"env": {"API_TOKEN": "literal-secret-value"}, ')
        result = _runner(tmp_path).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == -1
        assert "settings.json" in result.stderr
        assert "literal-secret-value" not in result.stderr
        assert not fake_fullsend.exists()  # fullsend never launched

    def test_symlinked_settings_file_refuses_the_run(self, tmp_path, fake_fullsend):
        """A symlinked canonical settings.json cannot be sanitised in place, and
        its materialised copy would be uploaded unsanitised: refuse the run."""
        ws = _workspace(tmp_path)
        (ws / ".claude").mkdir()
        secret = ws / "secret-settings.json"
        secret.write_text(json.dumps({"env": {"API_TOKEN": "literal-secret-value"}}))
        link = ws / ".claude" / "settings.json"
        link.symlink_to(Path("..") / "secret-settings.json")
        result = _runner(tmp_path).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == -1
        assert "settings.json" in result.stderr
        assert "literal-secret-value" not in result.stderr
        assert not fake_fullsend.exists()  # fullsend never launched
        assert link.is_symlink()  # the link and its target are left alone
        assert json.loads(secret.read_text()) == {
            "env": {"API_TOKEN": "literal-secret-value"}}

    def test_symlinked_claude_dir_refuses_the_run(self, tmp_path, fake_fullsend):
        ws = _workspace(tmp_path)
        real = ws / "claude-elsewhere"
        real.mkdir()
        (real / "settings.json").write_text(
            json.dumps({"env": {"API_TOKEN": "literal-secret-value"}}))
        (ws / ".claude").symlink_to("claude-elsewhere")
        result = _runner(tmp_path).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == -1
        assert ".claude" in result.stderr
        assert "literal-secret-value" not in result.stderr
        assert not fake_fullsend.exists()
        assert (ws / ".claude").is_symlink()
        assert json.loads((real / "settings.json").read_text()) == {
            "env": {"API_TOKEN": "literal-secret-value"}}


class TestRunDirContainment:
    def _run_dir(self, tmp_path):
        ws = _workspace(tmp_path)
        run = ws / ".fullsend-runs" / "fs-sandbox-1"
        (run / "iteration-1").mkdir(parents=True)
        return ws, run

    def _map(self, tmp_path, ws):
        return _runner(tmp_path)._map_run_dir(
            ws / ".fullsend-runs", ws, exit_code=0, console_stdout="",
            console_stderr="", duration=1.0)

    def test_symlinked_metrics_json_not_read(self, tmp_path):
        ws, run = self._run_dir(tmp_path)
        outside = tmp_path / "outside-metrics.json"
        outside.write_text(json.dumps({"total_cost_usd": 9.9, "num_turns": 99}))
        (run / "metrics.json").symlink_to(outside)
        result = self._map(tmp_path, ws)
        assert result.cost_usd is None
        assert result.num_turns is None

    def test_oversize_metrics_json_not_read(self, tmp_path, monkeypatch):
        ws, run = self._run_dir(tmp_path)
        (run / "metrics.json").write_text(json.dumps({"total_cost_usd": 9.9}))
        monkeypatch.setattr(fullsend_mod, "_MAX_JSON_BYTES", 5)
        assert self._map(tmp_path, ws).cost_usd is None

    def test_symlinked_telemetry_not_read(self, tmp_path):
        ws, run = self._run_dir(tmp_path)
        outside = tmp_path / "outside-telemetry.jsonl"
        outside.write_text(json.dumps({"attributes": {
            "decision": "block", "gen_ai.tool.name": "Bash"}}) + "\n")
        (run / "run-telemetry.jsonl").symlink_to(outside)
        assert self._map(tmp_path, ws).permission_denials == []

    def test_oversize_telemetry_read_is_bounded(self, tmp_path, monkeypatch):
        ws, run = self._run_dir(tmp_path)
        line = json.dumps({"attributes": {"decision": "block", "gen_ai.tool.name": "Bash"}})
        (run / "run-telemetry.jsonl").write_text((line + "\n") * 3)
        monkeypatch.setattr(fullsend_mod, "_MAX_TELEMETRY_BYTES", len(line) + 1)
        assert len(self._map(tmp_path, ws).permission_denials) == 1

    def test_actions_masks_redact_denials_and_subagent_transcripts(
            self, tmp_path):
        secret = "denial-secret"
        ws, run = self._run_dir(tmp_path)
        iteration = run / "iteration-1"
        transcripts = iteration / "transcripts"
        transcripts.mkdir(parents=True)
        (iteration / "output.jsonl").write_text(
            f"::add-mask::{secret}\n")
        (transcripts / "s1-agent-a1.jsonl").write_text(json.dumps({
            "message": {"content": [{"type": "text", "text": secret}]}}) + "\n")
        (run / "run-telemetry.jsonl").write_text(json.dumps({
            "attributes": {
                "decision": "block", "gen_ai.tool.name": "Bash",
                "tool_input": {"command": f"echo {secret}"},
                "reason": f"blocked {secret}",
            }}) + "\n")

        result = self._map(tmp_path, ws)
        assert result.permission_denials == [{
            "tool_name": "Bash", "tool_use_id": "",
            "tool_input": {"command": "echo ***"},
            "reason": "blocked ***"}]
        transcript = (ws / "subagents" / "s1-agent-a1.jsonl").read_text()
        assert secret not in transcript
        assert "text\": \"***\"" in transcript

    def test_symlinked_security_dir_not_walked(self, tmp_path):
        ws, run = self._run_dir(tmp_path)
        outside = tmp_path / "outside-security"
        outside.mkdir()
        (outside / "a.jsonl").write_text("{}\n")
        (run / "security").symlink_to(outside, target_is_directory=True)
        assert self._map(tmp_path, ws).raw_output["security_files"] == 0

    def test_symlinked_files_inside_security_not_counted(self, tmp_path):
        ws, run = self._run_dir(tmp_path)
        (run / "security").mkdir()
        (run / "security" / "real.jsonl").write_text("{}\n")
        outside = tmp_path / "outside.jsonl"
        outside.write_text("{}\n")
        (run / "security" / "link.jsonl").symlink_to(outside)
        assert self._map(tmp_path, ws).raw_output["security_files"] == 1


# ── Console capture and live streaming ───────────────────────────────

# A console in the shapes fullsend 0.51 prints (an excerpt of a real two-case
# run), with every line kind the filter decides on.
STREAMED_CONSOLE = textwrap.dedent("""\
    ⚡ fullsend 0.51.0
      Autonomous agentic development for Git-hosted organizations

    → Running agent: rfe-creator-eval
      ! Git token not available; private repo skill fetches may fail
      ✓ Harness loaded (0.5s)
        Model: claude-opus-4-6 (from --model flag)
        Timeout: 170 minutes
      • Running pre-script: /project/.fullsend/pre.sh
    pre-script: bootstrapping the workspace
      ✓ Pre-script completed (4.0s)
      • Creating sandbox: fs-rfe-9223ab8e5c70
      ✓ Sandbox created (17.6s)
    → Iteration 1 of 2
      💬 Good, the batch file exists. Let me read it.
      ⚙ Read: /sandbox/workspace/batch.yaml
      ⚙ Bash: JIRA_TOKEN=s3cr3t python3 scripts/submit.py --dry-run
      ⚙ Write: /sandbox/workspace/artifacts/rfe-tasks/RFE-001.md
      ⚙ Agent: STAGE=auto-fix TYPE=rfe Review RFE-001 with JIRA_TOKEN=abc
      ⚙ Skill
      💬 """ + "Reading the batch file. " * 20 + """
      🧠 Let me parse the task and follow the skill instructions.

    Task: `/rfe-speedrun --headless --dry-run --input batch.yaml`
    - `--headless`: true
      ⏳ Agent running (30s elapsed, 2h49m30s remaining)
      ⚙ Bash: """ + "python3 scripts/frontmatter.py set " + "x" * 400 + """
      ✗ Failed to collect OpenShell logs: gateway unreachable
      ! Skipping transcript export
      ! Sanitized [env_assignment] in iteration-1/transcripts/a.jsonl: Redacted env_assignment (9 chars) -> ***
      ! Sanitized 96 finding(s) in output files
    → Results
        Agent exit code: 0
        Validation: passed

      • Running post-script: /project/.fullsend/post.sh
    Result: action=completed pipeline=rfe-speedrun
    Error: post-script could not reach Jira (dry run)
      ✓ Post-script completed (0.1s)
    """)

# What the filter forwards from STREAMED_CONSOLE, in order.
STREAMED_FORWARDED = [
    "⚡ fullsend 0.51.0",
    "→ Running agent: rfe-creator-eval",
    "  ! Git token not available; private repo skill fetches may fail",
    "  ✓ Harness loaded (0.5s)",
    "    Model: claude-opus-4-6 (from --model flag)",
    "    Timeout: 170 minutes",
    "  • Running pre-script: /project/.fullsend/pre.sh",
    "  ✓ Pre-script completed (4.0s)",
    "  • Creating sandbox: fs-rfe-9223ab8e5c70",
    "  ✓ Sandbox created (17.6s)",
    "→ Iteration 1 of 2",
    "  💬 Good, the batch file exists. Let me read it.",
    "  ⚙ Read: /sandbox/workspace/batch.yaml",
    "  ⚙ Bash: python3",
    "  ⚙ Write: /sandbox/workspace/artifacts/rfe-tasks/RFE-001.md",
    "  ⚙ Agent",
    "  ⚙ Skill",
    ("  💬 " + "Reading the batch file. " * 20)[:199] + "…",
    "  ⏳ Agent running (30s elapsed, 2h49m30s remaining)",
    "  ⚙ Bash: python3",
    "  ✗ Failed to collect OpenShell logs: gateway unreachable",
    "  ! Skipping transcript export",
    "  ! Sanitized 96 finding(s) in output files",
    "→ Results",
    "    Agent exit code: 0",
    "    Validation: passed",
    "  • Running post-script: /project/.fullsend/post.sh",
    "Error: post-script could not reach Jira (dry run)",
    "  ✓ Post-script completed (0.1s)",
]

STREAMED_DROPPED = [
    "Autonomous agentic development",
    "pre-script: bootstrapping",
    "🧠 Let me parse the task",
    "Task: `/rfe-speedrun",
    "- `--headless`: true",
    "JIRA_TOKEN=s3cr3t",
    "scripts/submit.py",
    "JIRA_TOKEN=abc",
    "Review RFE-001",
    "frontmatter.py",
    "Sanitized [env_assignment]",
    "Result: action=completed",
]

# Claude Code's note (on fullsend's stderr) that the workspace's allow list
# was dropped — the line behind the eval permission denials, longer than a
# forwarded line.
PERMISSIONS_IGNORED_LINE = (
    "Ignoring 81 permissions.allow entries from .claude/settings.json: this "
    "workspace has not been trusted. Run Claude Code interactively here once and "
    "accept the trust dialog, or set projects[\"/sandbox/workspace/case\"]"
    ".hasTrustDialogAccepted: true in /sandbox/claude-config/.claude.json")
assert len(PERMISSIONS_IGNORED_LINE) > fullsend_mod._MAX_STREAM_LINE_CHARS

CONSOLE_ERR = ("Cloning into '.context/architecture-context'...\n"
               "  ✗ Sandbox teardown failed: gateway unreachable\n"
               + PERMISSIONS_IGNORED_LINE + "\n")

# What the filter forwards from CONSOLE_ERR.
CONSOLE_ERR_FORWARDED = [
    "  ✗ Sandbox teardown failed: gateway unreachable",
    PERMISSIONS_IGNORED_LINE[:fullsend_mod._MAX_STREAM_LINE_CHARS - 1] + "…",
]


def _streamed(capsys, prefix="eval"):
    """The ``  <prefix> | `` lines the runner printed, prefix removed."""
    lead = f"  {prefix} | "
    return [line[len(lead):] for line in capsys.readouterr().out.splitlines()
            if line.startswith(lead)]


class TestConsoleFilter:
    # The credentials in these fixtures are placeholders (<pw>, <jwt>, <b64>,
    # <pat>, <aws-key-id>): a value a secret scanner reads as a credential, a
    # base64 user:pass pair or a provider's key prefix, is an alert even in a
    # test, and the rules go by the key, the flag or the header, never by the
    # value's shape.
    def _select(self, text):
        select = fullsend_mod._ConsoleFilter()
        return [s for s in (select.select(line)
                            for line in text.splitlines(keepends=True))
                if s is not None]

    def test_sample_console(self):
        assert self._select(STREAMED_CONSOLE) == STREAMED_FORWARDED

    def test_detail_lines_follow_a_step_or_section_only(self):
        text = ("  ✓ Harness loaded (0.5s)\n"
                "    Model: opus\n"
                "    Image: img\n"
                "\n"
                "    orphan detail after a blank line\n"
                "  💬 Let me look.\n"
                "    indented prose under the assistant text\n"
                "  ! Sanitized [x] in a.jsonl: Redacted\n"
                "    detail after a dropped line\n"
                "→ Results\n"
                "    Validation: passed\n")
        assert self._select(text) == [
            "  ✓ Harness loaded (0.5s)", "    Model: opus", "    Image: img",
            "  💬 Let me look.", "→ Results", "    Validation: passed"]

    def test_plain_alert_lines(self):
        text = ("Error: boom\n"
                "WARNING: disk almost full\n"
                "fatal: not a git repository\n"
                + PERMISSIONS_IGNORED_LINE + "\n"
                "Errors: none\n"
                "Warnings are listed below\n"
                "Ignoring unknown flag --x\n"
                "runtime: selected claude\n")
        assert self._select(text) == [
            "Error: boom", "WARNING: disk almost full", "fatal: not a git repository",
            CONSOLE_ERR_FORWARDED[1]]

    def test_thinking_not_forwarded(self):
        # Parity with the claude-code runner, which streams assistant text and
        # tool calls but never thinking; the heartbeat after it still is.
        text = ("  ⚙ Read: batch.yaml\n"
                "  🧠 Let me think about the Error: handling here.\n"
                "Error: this is the thinking's own prose, at column 0\n"
                "    and an indented line of it\n"
                "  ⏳ Agent running (30s elapsed)\n")
        assert self._select(text) == [
            "  ⚙ Read: batch.yaml",
            "Error: this is the thinking's own prose, at column 0",
            "  ⏳ Agent running (30s elapsed)"]

    def test_credential_assignments_redacted(self):
        # In the lines that keep their text (assistant text, alerts, detail
        # lines): the key stays, the value is ***, however it is quoted. A
        # key names a credential by a word of its own (JIRA_TOKEN, api-key,
        # AWS_ACCESS_KEY_ID, X-Amz-Signature) or by ending in one (MYSECRET,
        # SSH_PASSPHRASE). A ⚙ Bash line never shows its command
        # (test_tool_call_lines_show_no_raw_argument).
        text = ("  💬 Ran JIRA_TOKEN=abc123 python3 scripts/submit.py "
                "--api-key=xyz --password=\"a b\" api_secret='q r' "
                "STAGE=auto-fix rfe_id=RFE-001\n"
                "Error: GITHUB_TOKEN=<pat> rejected\n"
                "  ✓ Environment\n"
                "    AWS_ACCESS_KEY_ID=<aws-key-id> MYSECRET=x TOKEN = spaced\n"
                "    SSH_PASSPHRASE=p1 Signature=s1 https://s3.test/o?X-Amz-Signature=sg "
                "SIGNATURES=3\n"
                "Error: TOKEN=$(printf '%s' '<a>') next\n"
                "Error: ran --password $(printf '%s' '<a> <b>') next\n"
                "Error: TOKEN=`cat <a> <b>` next\n"
                "Error: TOKEN=$(a $(b c) d) next\n"
                "Error: TOKEN=${X:-<a> <b>} next\n"
                "Error: TOKEN=pre$(a b) next\n"
                "Error: TOKEN=$(printf '%s' 'a)b c') next\n"
                "Error: TOKEN=$(printf ')' '<a> <b>') next\n"
                "Error: TOKEN=${X:-'a}b c'} next\n"
                "Error: ran --password $(printf ')' '<a> <b>') next\n"
                "Error: TOKEN=$(echo $(echo $(printf <s>))) next\n"
                "Error: TOKEN=${OUTER:-${INNER:-<a>} <b>} next\n"
                'Error: TOKEN="$(printf "%s" "<a> <b>")" next\n'
                'Error: ran --password "$(printf "%s" "<a> <b>")" next\n'
                # A hyphenated name is classified whole, its dashes kept off
                # the key (--access-key-id=<a> once matched "id=" alone); a
                # substitution inside a double-quoted value has quotes of its
                # own, a quoted ")" among them.
                "Error: --access-key-id=<a> next\n"
                "Error: --api-key=<a> --secret-access-key=<b> next\n"
                'Error: TOKEN="$(echo "$(echo ")" "<h>")")" next\n'
                'Error: TOKEN="a b"c next\n')
        assert self._select(text) == [
            "  💬 Ran JIRA_TOKEN=*** python3 scripts/submit.py "
            "--api-key=*** --password=*** api_secret=*** "
            "STAGE=auto-fix rfe_id=RFE-001",
            "Error: GITHUB_TOKEN=*** rejected",
            "  ✓ Environment",
            "    AWS_ACCESS_KEY_ID=*** MYSECRET=*** TOKEN = ***",
            "    SSH_PASSPHRASE=*** Signature=*** https://s3.test/o?X-Amz-Signature=*** "
            "SIGNATURES=3",
            "Error: TOKEN=*** next",
            "Error: ran --password *** next",
            "Error: TOKEN=*** next",
            "Error: TOKEN=*** next",
            "Error: TOKEN=*** next",
            "Error: TOKEN=*** next",
            "Error: TOKEN=*** next",
            "Error: TOKEN=*** next",
            "Error: TOKEN=*** next",
            "Error: ran --password *** next",
            "Error: TOKEN=*** next",
            "Error: TOKEN=*** next",
            "Error: TOKEN=*** next",
            "Error: ran --password *** next",
            "Error: --access-key-id=*** next",
            "Error: --api-key=*** --secret-access-key=*** next",
            "Error: TOKEN=*** next",
            "Error: TOKEN=*** next"]

    def test_tool_call_lines_show_no_raw_argument(self):
        # A ⚙ line never forwards a command or a prompt: Bash shows the
        # program name alone (the first word after any leading assignments;
        # none when that word is not a plain program name or the command was
        # cut inside a quote), a file tool keeps its path or pattern, every
        # other tool — known or not — shows its name alone.
        text = ("  ⚙ Bash: JIRA_TOKEN=s3cr3t python3 scripts/submit.py --dry-run\n"
                "  ⚙ Bash: curl --password <pw> https://example.test\n"
                '  ⚙ Bash: TOKEN="a b" ./scripts/run.sh --token abc\n'
                '  ⚙ Bash: echo "$FULLSEND_TASK"\n'
                "  ⚙ Bash: cd /sandbox && make all\n"
                '  ⚙ Bash: PASSWORD="first second\n'
                "  ⚙ Bash: --output=x python3\n"
                "  ⚙ Bash: (cd x && make)\n"
                "  ⚙ Bash: $PYTHON x.py\n"
                "  ⚙ Bash:\n"
                "  ⚙ Bash\n"
                "  ⚙ Read: /sandbox/workspace/batch.yaml\n"
                "  ⚙ Write: /sandbox/workspace/artifacts/rfe-tasks/RFE-001.md\n"
                "  ⚙ Grep: submit_issue in scripts/\n"
                "  ⚙ Agent: STAGE=auto-fix TYPE=rfe Review RFE-001 with JIRA_TOKEN=abc\n"
                "  ⚙ Task: fetch https://user:<pw>@jira.example.test\n"
                "  ⚙ Skill: rfe-speedrun --headless\n"
                "  ⚙ Skill\n"
                "  ⚙ WebFetch: https://example.test/?token=abc\n"
                '  ⚙ mcp__atlassian__getJiraIssue: {"token": "abc"}\n'
                "  ⚙ Bash cmd without a colon\n"
                "  ⚙\n")
        assert self._select(text) == [
            "  ⚙ Bash: python3", "  ⚙ Bash: curl", "  ⚙ Bash: ./scripts/run.sh",
            "  ⚙ Bash: echo", "  ⚙ Bash: cd", "  ⚙ Bash", "  ⚙ Bash", "  ⚙ Bash",
            "  ⚙ Bash", "  ⚙ Bash", "  ⚙ Bash",
            "  ⚙ Read: /sandbox/workspace/batch.yaml",
            "  ⚙ Write: /sandbox/workspace/artifacts/rfe-tasks/RFE-001.md",
            "  ⚙ Grep: submit_issue in scripts/",
            "  ⚙ Agent", "  ⚙ Task", "  ⚙ Skill", "  ⚙ Skill", "  ⚙ WebFetch",
            "  ⚙ mcp__atlassian__getJiraIssue", "  ⚙", "  ⚙"]

    def test_shell_concatenated_credential_values_redacted_whole(self):
        # A quote opening after unquoted characters, a backslash-escaped
        # blank, an assignment opened inside a quoted word: the value is the
        # whole shell word, quoted parts included, so nothing of it gets
        # through on the strength of a blank. An assignment inside a
        # non-credential value is still found.
        text = ('  💬 Ran TOKEN=ab"c d" next\n'
                "  💬 Ran TOKEN=abc\\ def next\n"
                '  💬 Ran "api_key=ab cd" next\n'
                "  💬 Ran 'PASSWORD=ab cd'\"ef gh\" next\n"
                '  💬 Ran MODE="x TOKEN=abc" next\n')
        assert self._select(text) == [
            "  💬 Ran TOKEN=*** next", "  💬 Ran TOKEN=*** next",
            '  💬 Ran "api_key=*** next', "  💬 Ran 'PASSWORD=*** next",
            '  💬 Ran MODE="x TOKEN=***']

    def test_credential_flags_headers_fields_and_urls_redacted(self):
        # Space-separated credential flags (the flag kept, -p is not one),
        # Authorization values and a bare Bearer — the value ending at a
        # blank or a quote, so a quoted header keeps its closing quote and
        # in compact JSON the next field is still found as a field (its value
        # past the first blank would otherwise stand outside any key) —
        # JSON/YAML/header fields whose key names a credential (fullsend's
        # Tokens: line does not), a bare field value running to a delimiter
        # or the end of the line, blanks included, URL userinfo whole (a
        # username is a token as often as not). On the safe side: a key that
        # merely ends in "key",
        # the word "bearer" in prose and the rest of a line after a
        # credential-named "key:" are redacted too.
        text = ("  💬 Ran curl --password <pw> -H 'Authorization: Bearer <jwt>' "
                "https://user:<pw>@jira.example.test/x\n"
                '  💬 Ran ./x --token "a b" --api-key k1 -p tmp/x --access-key-id <id> '
                "--sort-key name --passphrase pw1\n"
                "Error: Authorization: Basic <b64> rejected, Bearer <t> too\n"
                '  💬 Sent {"Authorization":"Bearer <t>","password":"p w"}\n'
                '  💬 headers={"Authorization":"Bearer <t>"};data={"api_key":"k e y"}\n'
                '  💬 Wrote {"token": "abc", "user": "me"} and password: <pw>\n'
                "  💬 Headers: X-Api-Key: k1, Private-Token: t1, Content-Type: json\n"
                "  💬 password: correct horse battery staple\n"
                "  💬 Set {token: abc def, user: me} and api_key: k 1; next: x\n"
                "  💬 The function signature: run(cfg, timeout)\n"
                "  💬 Cloning https://<pat>@github.com/x and https://example.test:8443/y\n"
                "  💬 Pushed to https://<pat>:x-oauth-basic@github.com/x\n"
                '  💬 Set {"password": f"{username}:<pw>"} and {"token": rb"ab,cd"} and '
                'password: f"a b", next, token: fb12345678 next\n'
                '  💬 Set password: """<p w>""" then token: \'\'\'<t>\'\'\', next, and '
                'secret: """<cut\n'
                '  💬 Set password: """ab\\"""<tail>""" then token: rb\'\'\'c\\\'\'\'<tail>\'\'\', '
                'next, and secret: """ab\\"""<cut\n'
                '  💬 Set password: "ab" "cd" and {"token": "ab" + rb"cd", "user": "me"} and '
                'secret: f"a" \'b\' next\n'
                "  💬 Set password: $'a,b' next and {\"token\": `a,b`, \"x\": 1}\n"
                "  💬 Set password: $'<a>'<b> next\n"
                '  💬 Set password: "<a>"<b>, x: 1\n'
                '  💬 Set {"password": ["<a>", "<b>"]}\n'
                "  💬 Set token: {a: 1, b: 2} next\n"
                'Error: password: ["a]<b>", "<c>"]\n'
                'Error: {"password": ["a]<b>"]}\n'
                "  ✓ Harness loaded (0.5s)\n"
                "    Tokens: in=158 out=54740 reasoning=14976 cache_read=4674845\n"
                "  💬 Basic usage of the bearer concept\n")
        assert self._select(text) == [
            "  💬 Ran curl --password *** -H 'Authorization: Bearer ***' "
            "https://***@jira.example.test/x",
            "  💬 Ran ./x --token *** --api-key *** -p tmp/x --access-key-id *** "
            "--sort-key *** --passphrase ***",
            "Error: Authorization: Basic *** rejected, Bearer *** too",
            '  💬 Sent {"Authorization":"Bearer ***","password":***}',
            '  💬 headers={"Authorization":"Bearer ***"};data={"api_key":***}',
            '  💬 Wrote {"token": ***, "user": "me"} and password: ***',
            "  💬 Headers: X-Api-Key: ***, Private-Token: ***, Content-Type: json",
            "  💬 password: ***",
            "  💬 Set {token: ***, user: me} and api_key: ***; next: x",
            "  💬 The function signature: ***, timeout)",
            "  💬 Cloning https://***@github.com/x and https://example.test:8443/y",
            "  💬 Pushed to https://***@github.com/x",
            '  💬 Set {"password": ***} and {"token": ***} and password: ***, next, '
            "token: ***",
            "  💬 Set password: *** then token: ***, next, and secret: ***",
            "  💬 Set password: *** then token: ***, next, and secret: ***",
            '  💬 Set password: *** and {"token": ***, "user": "me"} and secret: *** next',
            '  💬 Set password: *** next and {"token": ***, "x": 1}',
            "  💬 Set password: *** next",
            "  💬 Set password: ***, x: 1",
            '  💬 Set {"password": ***}',
            "  💬 Set token: *** next",
            "Error: password: ***",
            'Error: {"password": ***}',
            "  ✓ Harness loaded (0.5s)",
            "    Tokens: in=158 out=54740 reasoning=14976 cache_read=4674845",
            "  💬 Basic usage of the bearer ***"]

    def test_authorization_values_redacted_in_every_form(self):
        # The header name bare (after a dot, a dash or an escaped line break,
        # Markdown-decorated too; after a "/" it is a path), quoted as a JSON
        # or dict key
        # (Proxy-Authorization, X-Authorization, a bytes key too) or opening
        # a quoted word, followed by ":", "=" or "=>". A quoted value, or the
        # value of a header that opened a quoted word (curl -H '…'), is
        # hidden through the closing quote, the scheme kept when known — so a
        # Digest's last quoted parameter never shows past the shell quote —
        # and a string holding the scheme alone hides the operand
        # concatenated after it, glued or after a "+" (a word, a quoted
        # string, a $(…) substitution, a quoted scheme alone chaining once
        # more), failing which the scheme word (a grep pattern). A bare
        # value: one word after a
        # token68 scheme (or its name=value list, Rails' Token token="…";
        # the word ending at a quote or a delimiter, so the next field
        # stays apart; a "="-padded token in a quoted header never passes for
        # a name=value parameter and swallows the next field's quote), the
        # name=value list after a parameter scheme (Digest, AWS SigV4;
        # comma-, semicolon- or blank-separated, blanks around "=" allowed, a
        # list that does not parse hidden whole), the inside of a bracketed
        # value (a Go header map, a JSON list), and the whole value through
        # the next quote or delimiter otherwise — an unknown scheme (DPoP,
        # SSWS, its token quoted or not), a prose "authorization:" losing the
        # rest of its clause. After
        # a quoted name a bare value is hidden like one after a bare name
        # (an unknown scheme included): an f-string is a literal by its
        # prefix, read like any prefixed string. "Authorization" is not a
        # credential key, so the field rule never swallows a header's
        # neighbours; a URL path or a comparison is no header.
        text = ('  💬 Sent {"Authorization":"Basic <b64>","user":"me"}\n'
                "  💬 Sent {'Authorization': 'token <t>', "
                "'Proxy-Authorization': 'Bearer a b'}\n"
                '  💬 Sent {"authorization":"<raw>"} and Authorization: <raw> then x\n'
                "  💬 Sent {'Authorization': 'Digest username=\"me\", response=\"<h>\"'}\n"
                '  💬 Sent Authorization: Digest username="me", realm="r", '
                'response="<h>" ok\n'
                "  💬 Sent Authorization: AWS4-HMAC-SHA256 Credential=<id>/20261030/eu/"
                "s3/aws4_request, SignedHeaders=host, Signature=<sig>\n"
                "  💬 Sent X-Authorization: Negotiate <t> and Authorization:Bearer <t>\n"
                '  💬 Sent "Authorization": Bearer <t>, "X-Request-Id": 7\n'
                '  💬 Sent {"Authorization":"Bearer "}\n'
                "Error: Authorization: Bearer\n"
                "  💬 Missing authorization: the request needs a token\n"
                '  💬 Ran curl -H "Authorization: Basic <b64>=" -d \'{"password":"p w"}\' '
                "https://x\n"
                "  💬 Got map[Authorization:[Bearer <jwt>] Content-Type:[text/plain]]\n"
                "  💬 Sent Authorization: DPoP <jwt> next\n"
                "  💬 Ran curl -H 'Authorization: SSWS <t>' https://x\n"
                '  💬 Sent Authorization: "Bearer <t>" and '
                "{b'Authorization': b'Basic <b64>'}\n"
                '  💬 Set headers = {"Authorization": f"Bearer {token}"}\n'
                '  💬 Set h = {"Authorization": f"Basic <b64>", f"X-Api-Key": f"<k>"}\n'
                '  💬 Set {"authorization": {"type": "bearer", "token": "<t>"}}\n'
                "  💬 Note (authorization: 'pending') on the ticket\n"
                "  💬 Ran curl -H 'Authorization: Digest username=\"me\", "
                "response=\"<h>\"' https://x\n"
                '  💬 Ran curl -H "Authorization: Digest username=\\"me\\", '
                'response=\\"<h>\\"" https://x\n'
                '  💬 Got map[Authorization:[Digest username="me", response="<h>"] '
                "Accept:[*/*]]\n"
                '  💬 Sent Authorization: Digest username="me" response="<h>".\n'
                "  💬 Saw Bearer [<t>] and Bearer {<t>} and the 'Authorization: Bearer' "
                "header\n"
                '  💬 Sent {"Authorization":["Basic <b64>"],"Accept":["*/*"]}\n'
                "  💬 Ran curl -H 'Authorization: Basic '<b64> https://x\n"
                "  💬 Set h = 'Authorization: Bearer ' + '<jwt>'\n"
                '  💬 Sent Authorization: Digest username = "me", response = "<h>"\n'
                "  💬 Saw **Authorization**: Basic <b64> and HTTP_AUTHORIZATION=Basic <b64>\n"
                '  💬 Logged authorization="Basic <b64>" method=GET and '
                '{"Authorization"=>"Basic <b64>"}\n'
                "  💬 Sent {b'password': b'<t>', b'Authorization': [b'Basic <b64>']}\n"
                'Error: Authorization: []string{"Basic <b64>"} rejected\n'
                "  💬 See docs/authorization:latest and if authorization == granted\n"
                "  💬 Saw headers.authorization: Basic <b64> and "
                "X-Custom-Authorization: token <t>\n"
                "  💬 Saw _Authorization_: Basic <b64>\n"
                "  💬 Ran curl -H 'Authorization: Basic '$(echo -n me:<pw> | base64) https://h\n"
                "  💬 Ran curl -H 'Authorization: Basic '<b64>' -H 'X-Api-Key: <k>'\n"
                "  💬 Set h = 'Authorization: ' + 'Basic ' + '<b64>' and "
                "g = 'Authorization: Basic '+ <b64>\n"
                '  💬 Sent Authorization: SSWS "<t>" y\n'
                '  💬 Sent Bearer " <jwt>" and Authorization: Digest response="<h>"x\n'
                "  💬 send: b'GET / HTTP/1.1\\r\\nHost: x\\r\\nAuthorization: Basic <b64>"
                "\\r\\n\\r\\n'\n"
                '  💬 Sent Authorization: Token token="<t>" and \\tAuthorization: NTLM <t>\n'
                "  💬 Set h = 'Authorization: Basic <b64a>' + '<b64b>' and "
                '{"Authorization": "Bearer <t1>" "<t2>", "x": 1}\n'
                '  💬 Sent Authorization: Basic "<b64a>" + "<b64b>" next and '
                "{'Authorization': '<raw1>' + '<raw2>'}\n"
                "  💬 send: b'GET / HTTP/1.1\\r\\nAuthorization: Basic b64pad==\\r\\n"
                "X-Api-Key: <k>\\r\\n\\r\\n'\n"
                "  💬 Sent Authorization: Basic b64pad= --password <pw> and "
                "Authorization: Bearer <jwt>\\r\\nX-Api-Key: <k>\n"
                "  💬 Set h = 'Authorization: ' + 'Basic ' + '<ab>' + '<cd>'\n"
                "  💬 Set h = 'Authorization: ' + 'Basic ' + '<ab>' + '<cd>' + '<ef>'\n"
                "  💬 Sent Authorization: Basic $'<b64>' next\n"
                "  💬 Set h = 'Authorization: Basic ' + $'<b64>'\n"
                "  💬 Set h = 'Authorization: Basic ' + $'<a>'<b>\n"
                "  💬 Sent Authorization: Basic `<cmd> <a> <b>` next\n"
                "  💬 Sent Authorization: Bearer $(<cmd> <a> <b>) next\n"
                'Error: "Authorization": SSWS <a>, "x": 1\n'
                "Error: Authorization: 'Basic ' + f('<a>')\n"
                "  💬 Set h = Authorization: 'Bearer ' + g(k='<a>') next\n"
                "Error: Authorization: 'Basic ' + f('a)<b>')\n"
                'Error: Authorization: Bearer $(cat "a)b" c) next\n'
                'Error: Authorization: Basic first"second third"\n'
                'Error: Authorization: Basic first"second third" next\n'
                'Error: Authorization: Basic first"second third"suffix\n'
                'Error: Authorization: Basic first"second third"suffix next\n'
                "Error: Authorization: Bearer <a>'<b> <c>'<d> next\n"
                'Error: Authorization: Bearer abc", "password": "x"\n'
                "Error: Authorization: Basic `a \\` b` next\n"
                "Error: Authorization: 'Bearer ' + `cmd \\` x y` next\n"
                # One shell operand everywhere a credential is read: quotes
                # of a substitution inside a double-quoted credential are its
                # own, a quoted segment, a substitution or a bare run glued
                # to a bare word is part of it (a stray quote before a
                # structured field is not), and a "+" chain is taken whole.
                'Error: Authorization: Basic "$(echo "x y" "<a> <b>")" next\n'
                "Error: Authorization: 'Basic ' + ab\"cd ef\" next\n"
                'Error: Authorization: SSWS ab"cd ef" next\n'
                "Error: Authorization: Basic prefix$(printf <s>) next\n"
                "Error: Authorization: Bearer a${B}c next\n"
                'Error: Authorization: SSWS x"password":"z"\n'
                "Error: Authorization: 'Basic ' + encode('<a>') + '<b>'\n"
                "Error: h = 'Authorization: ' + 'Basic ' + f(x) + g(y) + '<c>'\n"
                "  💬 Ran curl -H 'Authorization: Basic $(echo \"a)b\" c)' https://x\n"
                'Error: {"Authorization":"Bearer <t>","password":"p w"}\n')
        assert self._select(text) == [
            '  💬 Sent {"Authorization":"Basic ***","user":"me"}',
            "  💬 Sent {'Authorization': 'token ***', 'Proxy-Authorization': 'Bearer ***'}",
            '  💬 Sent {"authorization":"***"} and Authorization: ***',
            "  💬 Sent {'Authorization': 'Digest ***'}",
            "  💬 Sent Authorization: Digest *** ok",
            "  💬 Sent Authorization: AWS4-HMAC-SHA256 ***",
            "  💬 Sent X-Authorization: Negotiate *** and Authorization:Bearer ***",
            '  💬 Sent "Authorization": Bearer ***, "X-Request-Id": 7',
            '  💬 Sent {"Authorization":"***"}',
            "Error: Authorization: ***",
            "  💬 Missing authorization: ***",
            '  💬 Ran curl -H "Authorization: Basic ***" -d \'{"password":***}\' https://x',
            "  💬 Got map[Authorization:[***] Content-Type:[text/plain]]",
            "  💬 Sent Authorization: ***",
            "  💬 Ran curl -H 'Authorization: ***' https://x",
            '  💬 Sent Authorization: "Bearer ***" and {b\'Authorization\': b\'Basic ***\'}',
            '  💬 Set headers = {"Authorization": f"Bearer ***"}',
            '  💬 Set h = {"Authorization": f"Basic ***", f"X-Api-Key": ***}',
            '  💬 Set {"authorization": {***}}',
            "  💬 Note (authorization: '***') on the ticket",
            "  💬 Ran curl -H 'Authorization: Digest ***' https://x",
            '  💬 Ran curl -H "Authorization: Digest ***" https://x',
            "  💬 Got map[Authorization:[***] Accept:[*/*]]",
            "  💬 Sent Authorization: Digest ***.",
            "  💬 Saw Bearer *** and Bearer *** and the 'Authorization: ***' header",
            '  💬 Sent {"Authorization":[***],"Accept":["*/*"]}',
            "  💬 Ran curl -H 'Authorization: Basic '*** https://x",
            "  💬 Set h = 'Authorization: Bearer ' + ***",
            "  💬 Sent Authorization: Digest ***",
            "  💬 Saw **Authorization**: Basic *** and HTTP_AUTHORIZATION=Basic ***",
            '  💬 Logged authorization="Basic ***" method=GET and '
            '{"Authorization"=>"Basic ***"}',
            "  💬 Sent {b'password': ***, b'Authorization': [***]}",
            "Error: Authorization: ***",
            "  💬 See docs/authorization:latest and if authorization == granted",
            "  💬 Saw headers.authorization: Basic *** and X-Custom-Authorization: token ***",
            "  💬 Saw _Authorization_: Basic ***",
            "  💬 Ran curl -H 'Authorization: Basic '*** https://h",
            "  💬 Ran curl -H 'Authorization: Basic '***' -H 'X-Api-Key: ***",
            "  💬 Set h = 'Authorization: ' + 'Basic ' + *** and g = 'Authorization: Basic '+ ***",
            "  💬 Sent Authorization: ***",
            "  💬 Sent Bearer *** and Authorization: Digest ***",
            "  💬 send: b'GET / HTTP/1.1\\r\\nHost: x\\r\\nAuthorization: Basic ***"
            "\\r\\n\\r\\n'",
            "  💬 Sent Authorization: Token *** and \\tAuthorization: NTLM ***",
            "  💬 Set h = 'Authorization: Basic *** and "
            '{"Authorization": "Bearer ***, "x": 1}',
            "  💬 Sent Authorization: Basic *** next and {'Authorization': '***}",
            "  💬 send: b'GET / HTTP/1.1\\r\\nAuthorization: Basic ***\\r\\nX-Api-Key: ***",
            "  💬 Sent Authorization: Basic *** --password *** and "
            "Authorization: Bearer ***\\r\\nX-Api-Key: ***",
            "  💬 Set h = 'Authorization: ' + 'Basic ' + ***",
            "  💬 Set h = 'Authorization: ' + 'Basic ' + ***",
            "  💬 Sent Authorization: Basic *** next",
            "  💬 Set h = 'Authorization: Basic ' + ***",
            "  💬 Set h = 'Authorization: Basic ' + ***",
            "  💬 Sent Authorization: Basic *** next",
            "  💬 Sent Authorization: Bearer *** next",
            'Error: "Authorization": ***, "x": 1',
            "Error: Authorization: 'Basic ' + ***",
            "  💬 Set h = Authorization: 'Bearer ' + *** next",
            "Error: Authorization: 'Basic ' + ***",
            "Error: Authorization: Bearer *** next",
            "Error: Authorization: Basic ***",
            "Error: Authorization: Basic *** next",
            "Error: Authorization: Basic ***",
            "Error: Authorization: Basic *** next",
            "Error: Authorization: Bearer *** next",
            'Error: Authorization: Bearer ***", "password": ***',
            "Error: Authorization: Basic *** next",
            "Error: Authorization: 'Bearer ' + *** next",
            "Error: Authorization: Basic *** next",
            "Error: Authorization: 'Basic ' + *** next",
            "Error: Authorization: ***",
            "Error: Authorization: Basic *** next",
            "Error: Authorization: Bearer *** next",
            'Error: Authorization: ***"password":***',
            "Error: Authorization: 'Basic ' + ***",
            "Error: h = 'Authorization: ' + 'Basic ' + ***",
            "  💬 Ran curl -H 'Authorization: Basic ***' https://x",
            'Error: {"Authorization":"Bearer ***","password":***}']

    def test_workflow_commands_neutralised(self):
        # A forwarded line cannot carry a GitHub Actions workflow command:
        # "::" is written ": :" and an encoded line break (any case) is a
        # blank, as fullsend's own console does.
        text = ("  💬 Sent ::add-mask::x and %0Aline\n"
                "Error: ::error::injected\n"
                "Error: a %0d%0D b ::: c\n")
        assert self._select(text) == [
            "  💬 Sent : :add-mask: :x and  line",
            "Error: : :error: :injected",
            "Error: a    b : : : c"]

    def test_environment_credential_values_masked(self):
        # The values of the credential-named variables of fullsend's
        # environment (eight characters or more, each line of a multi-line
        # value on its own) are masked wherever they appear, longest first;
        # a short value or the value of another variable is not. A variable
        # named by "auth"/"oauth" counts too (DOCKER_AUTH_CONFIG's "auth"
        # field is none of the key rule's words), a wider rule than the line
        # redaction's since masking can only hide.
        env = {"JIRA_TOKEN": "s3cr3t-value", "ANTHROPIC_API_KEY": "<api-key>",
               "AWS_ACCESS_KEY_ID": "<aws-key-id>", "DB_PASSWD": "<db-passwd>",
               "GOOGLE_APPLICATION_CREDENTIALS": "/home/me/creds.json",
               "SSH_PRIVATE_KEY": "-----BEGIN KEY-----\nMIIEpAIBAAKCAQEA\n-----END KEY-----\n",
               "DOCKER_AUTH_CONFIG": '{"auths": {"r.test": {"auth": "<b64>"}}}',
               "GITHUB_OAUTH": "<oauth-value>", "AUTHOR": "antonin-stefanutti",
               "PREFIX_TOKEN": "abcdefgh", "LONGER_TOKEN": "abcdefgh-ijkl",
               "SHORT_TOKEN": "short", "TOKENIZERS_PARALLELISM": "false-false-false",
               "STAGE": "auto-fix-long-value", "PATH": "/usr/bin:/bin",
               "EMPTY_SECRET": "", "PADDED_SECRET": "        ",
               3: "not-a-string-name", "INT_TOKEN": 12345678}
        secrets = fullsend_mod._secret_values(env)
        assert set(secrets) == {
            "s3cr3t-value", "<api-key>", "<aws-key-id>", "<db-passwd>",
            "/home/me/creds.json", "-----BEGIN KEY-----", "MIIEpAIBAAKCAQEA",
            "-----END KEY-----", '{"auths": {"r.test": {"auth": "<b64>"}}}',
            "<oauth-value>", "abcdefgh", "abcdefgh-ijkl"}
        assert list(secrets) == sorted(secrets, key=lambda v: (-len(v), v))
        select = fullsend_mod._ConsoleFilter(secrets)
        shown = [select.select(line + "\n") for line in (
            "  ✓ Logged in with s3cr3t-value as <aws-key-id>",
            "  💬 The key abcdefgh-ijkl is not abcdefgh; short and auto-fix-long-value stay",
            "  💬 MIIEpAIBAAKCAQEA /home/me/creds.json false-false-false",
            "  ⚙ Read: /home/me/creds.json",
            "  ⚙ Bash: s3cr3t-value",
            "  💬 Sent Bearer abcdefghijkl to the API")]
        assert shown == [
            "  ✓ Logged in with *** as ***",
            "  💬 The key *** is not ***; short and auto-fix-long-value stay",
            "  💬 *** *** false-false-false",
            "  ⚙ Read: ***",
            "  ⚙ Bash: ***",
            "  💬 Sent Bearer *** to the API"]  # a masked prefix: the Bearer rule takes the rest
        assert fullsend_mod._secret_values({}) == () == fullsend_mod._secret_values(None)

    def test_clip_then_redact_leaves_no_fragment_of_a_cut_credential(self):
        # The line is cut to the forwarded length first and redacted after:
        # a bare value cut short is still the rest of its word, a quoted one
        # runs to the end of the line, a flag's value is the rest of the
        # line, a userinfo cut before its @ is taken for one — so a
        # credential past the cut costs nothing and shows nothing. A line the
        # redaction lengthened is cut again.
        max_chars = fullsend_mod._MAX_STREAM_LINE_CHARS
        for padding, tail, shown in (
                (180, " TOKEN=abcdefghijklmnop", " TOKEN=***…"),
                (180, ' TOKEN="abc defghijklm', " TOKEN=***…"),
                (180, " --password abcdefghijklmno", " --password ***…"),
                (170, " https://user:<longpassword>@h", " https://***…"),
                (165, ' "Authorization":"Bearer abcdefghij', ' "Authorization":"Bearer ***…')):
            lead = "  💬 " + "x" * padding
            assert len(lead + tail) > max_chars > len(lead) + 7
            (out,) = self._select(lead + tail + "\n")
            assert out == lead + shown, tail
            assert len(out) <= max_chars
        grown = "  💬 " + "x" * (max_chars - len("  💬 ") - len(" TOKEN=a")) + " TOKEN=a"
        assert len(grown) == max_chars
        (out,) = self._select(grown + "\n")
        assert len(out) == max_chars and out.endswith(" TOKEN=…")

    def test_pathological_line_redacts_in_linear_time(self):
        # One 100 KB word repeating a credential name with no "=" made the
        # former key pattern backtrack quadratically, and it ran before the
        # clip (1.3 s at 50 KB, 5.4 s at 100 KB, holding the GIL); a ⚙ Bash
        # line's program name was read by shlex, a per-character lexer, from
        # the whole command (6 s at 1 MB). The line is clipped first, each
        # key pattern is one forward scan and the program name is read from
        # the clipped command: well under a second of CPU time (immune to a
        # loaded runner) whatever the shape, clipped or not.
        max_chars = fullsend_mod._MAX_STREAM_LINE_CHARS
        bodies = ("token" * 20_000, "a=b " * 25_000, "a-" * 50_000 + ":",
                  "--password x " * 8_000, 'TOKEN="' + "a b" * 34_000,
                  "https://" + "a:" * 50_000, "k:" * 50_000, "Bearer " * 15_000,
                  '"Authorization":"' * 6_000, "Authorization: Digest " + "a=b, " * 20_000,
                  "Authorization: Digest " + 'a="x b=' * 15_000, "Authorization: " * 7_000,
                  "Authorization: " + "x " * 50_000, "Authorization:[" * 7_000,
                  "Authorization: Digest a=b" + " " * 100_000 + "x", "'Authorization: " * 7_000,
                  "Authorization: Digest " + 'a="x", ' * 15_000,
                  "Authorization: Digest " + 'a="x" ' * 17_000 + "y", "Authorization: " + "[]" * 50_000,
                  "'Authorization: Basic ' + '" + "x" * 100_000, "Authorization: x" + ',a="b"' * 17_000,
                  "Authorization: X " + 'a="b"c' * 17_000, "Bearer " + '"' * 100_000,
                  "'Authorization: Basic ' + " + "'Basic ' + " * 10_000,
                  "Authorization: Basic b64pad=\\r\\nX: " * 4_000, "Authorization: Token " + "a=" * 50_000,
                  "password: " + '"a" ' * 25_000, "password: " + '"a" + ' * 17_000,
                  "password: " + "a " * 50_000, "\x1b]" * 50_000, "\\" * 100_000,
                  "password: " + "$'a' + " * 17_000, '{"token": `' + "a," * 50_000,
                  "password: " + "$'a'b " * 17_000, '{"password": [' + '"a", ' * 20_000,
                  "Authorization: 'Basic ' + f(" + "(" * 100_000,
                  '{"password": [' + '"a]' * 35_000,
                  "Authorization: 'Basic ' + f(" + "'" * 100_000,
                  "TOKEN=$(" + "a " * 50_000, "TOKEN=" + "$(x) " * 20_000,
                  "TOKEN=$(" + "'a)' " * 20_000, "TOKEN=${" + "'}' " * 25_000,
                  "TOKEN=" + "$(" * 50_000, 'TOKEN="' + '$(a "' * 20_000,
                  'TOKEN="$(echo "' * 10_000, "Authorization: SSWS a" + '"b"c' * 25_000)
        lines = ["Error: " + body for body in bodies] + [
            '  ⚙ Bash: "' + "x" * 100_000, "  ⚙ Bash: " + "x" * 100_000,
            "  ⚙ Bash: " + "\\x" * 50_000, "  ⚙ Bash: " + "TOKEN=a " * 12_500 + "x",
            "  ⚙ Read: " + "/x" * 50_000]
        for line in lines:
            assert len(line) >= 100_000
            start = time.process_time()
            shown = fullsend_mod._ConsoleFilter().select(line + "\n")
            assert time.process_time() - start < 1.0, line[:20]
            assert shown is not None and len(shown) <= max_chars
            start = time.process_time()
            fullsend_mod._redact(line, cut=True)  # unclipped: linear too
            assert time.process_time() - start < 1.0, line[:20]
        assert fullsend_mod._ConsoleFilter().select("Error: " + "token" * 20_000) == (
            ("Error: " + "token" * 20_000)[:max_chars - 1] + "…")
        # The cut command: a quote it lands inside is no program name, a
        # word it splits is cut again, leading assignments alone are none.
        select = fullsend_mod._ConsoleFilter()
        assert select.select('  ⚙ Bash: "' + "x" * 100_000) == "  ⚙ Bash"
        assert select.select("  ⚙ Bash: " + "x" * 100_000) == (
            "  ⚙ Bash: " + "x" * (max_chars - len("  ⚙ Bash: ") - 1) + "…")
        assert select.select("  ⚙ Bash: " + "TOKEN=a " * 12_500 + "x") == "  ⚙ Bash"

    def test_bidi_and_zero_width_characters_stripped(self):
        # Unicode format characters that reorder or hide text in a log
        # viewer are dropped from a forwarded line; ordinary non-ASCII text
        # and the markers' variation selector stay. Fed line by line: the
        # reader splits the console on newlines only, not on U+2028/9.
        select = fullsend_mod._ConsoleFilter()
        lines = ("\u202e  ✓ Reversed\u202c by an override\n",
                 "  ✓ Isolates \u2066hidden\u2069 and \u2068x\u2069 marks\u200e\u200f\u061c\n",
                 "  💬 Zero\u200bwidth\u200c join\u200ders\u2060\u2061 and a\ufeffBOM\n",
                 "  ✓ Line\u2028and paragraph\u2029separators\n",
                 "  ⚙️ Read: /tmp/Résumé — naïve 日本語.md\n",
                 # Stripped before the redaction, so a joiner inside a
                 # credential name does not hide the name from the key rule
                 # (the price: an emoji ZWJ sequence loses its joiners).
                 "  💬 Set TO\u200dKEN=abc and pass\u200cword: x y\n")
        assert [select.select(line) for line in lines] == [
            "  ✓ Reversed by an override",
            "  ✓ Isolates hidden and x marks",
            "  💬 Zerowidth joiners and aBOM",
            "  ✓ Lineand paragraphseparators",
            "  ⚙️ Read: /tmp/Résumé — naïve 日本語.md",
            "  💬 Set TOKEN=*** and password: ***"]

    def test_ansi_stripped_padding_trimmed_blank_dropped(self):
        text = ("\x1b[32m  ✓\x1b[0m Done   \n"
                "                                        \n"
                "  ⏳ Agent running.                         \n")
        assert self._select(text) == ["  ✓ Done", "  ⏳ Agent running."]

    def test_marker_with_variation_selector(self):
        assert self._select("  ⚙️ Bash: ls\n  •️ Step\n") == [
            "  ⚙️ Bash: ls", "  •️ Step"]

    def test_long_lines_clipped(self):
        line = "  💬 " + "y" * 1000
        (shown,) = self._select(line + "\n")
        assert len(shown) == fullsend_mod._MAX_STREAM_LINE_CHARS
        assert shown.endswith("…")
        assert shown.startswith("  💬 yyy")
        exact = "  💬 " + "y" * (fullsend_mod._MAX_STREAM_LINE_CHARS - len("  💬 "))
        assert len(exact) == fullsend_mod._MAX_STREAM_LINE_CHARS
        assert self._select(exact + "\n") == [exact]

    def test_unterminated_quoted_credential_redacted_to_the_end(self):
        # A quoted value with no closing quote on the line (fullsend cut the
        # command) is redacted to the end of the line: no fragment of it, and
        # nothing after it, gets through on the strength of a blank. A line
        # ending in a lone backslash (the cut landed right after one, or a
        # shell line continuation) is the same case: the backslash is part of
        # the value, not a reason to fall back to the bare-value rule.
        text = ('  💬 Ran PASSWORD="first second third\n'
                "  💬 Ran export API_SECRET='first second --flag\n"
                'Error: token="abc def rejected\n'
                '  💬 Ran PASSWORD="abc def\\\n'
                "  💬 Ran PASSWORD='abc def\\\n")
        assert self._select(text) == [
            "  💬 Ran PASSWORD=***", "  💬 Ran export API_SECRET=***",
            "Error: token=***", "  💬 Ran PASSWORD=***",
            "  💬 Ran PASSWORD=***"]

    def test_escaped_quotes_inside_a_quoted_credential(self):
        # An escaped delimiter does not end the value; one that is never
        # closed still runs to the end of the line.
        text = ('  💬 Ran TOKEN="a\\"b c" python3 x.py\n'
                "  💬 Ran PASSWORD='it\\'s' --user me\n"
                '  💬 Ran PASSWORD="a\\"b --user me\n')
        assert self._select(text) == [
            "  💬 Ran TOKEN=*** python3 x.py",
            "  💬 Ran PASSWORD=*** --user me",
            "  💬 Ran PASSWORD=***"]

    def test_command_cut_inside_a_quoted_credential(self):
        # The 120-rune cut as fullsend applies it to a displayed command,
        # landing inside a quoted value with blanks in it, quoted back by the
        # assistant: everything from the opening quote on is the value.
        head = ('python3 scripts/submit.py --dry-run '
                '--jira-url https://jira.example.test --password="')
        command = head + " ".join(f"word{i}" for i in range(1, 30)) + '"'
        cut = command[:120]
        assert '"' not in cut[len(head):] and " " in cut[len(head):]
        assert self._select("  💬 I ran " + cut + "\n") == [
            "  💬 I ran python3 scripts/submit.py --dry-run "
            "--jira-url https://jira.example.test --password=***"]

    def test_non_secret_assignments_untouched(self):
        text = ("  💬 Ran STAGE=auto-fix rfe_id=RFE-001 MODE=\"dry run\" "
                "LABEL='a b' --output=out.md python3 x.py\n"
                '  💬 Ran MODE="dry run --flag\n'
                "  ✓ Harness loaded (0.5s)\n"
                "    Model: claude-opus-4-6 (from --model flag)\n"
                "  💬 Key findings: the token is missing, so is the secret\n")
        assert self._select(text) == [
            "  💬 Ran STAGE=auto-fix rfe_id=RFE-001 MODE=\"dry run\" "
            "LABEL='a b' --output=out.md python3 x.py",
            '  💬 Ran MODE="dry run --flag',
            "  ✓ Harness loaded (0.5s)",
            "    Model: claude-opus-4-6 (from --model flag)",
            "  💬 Key findings: the token is missing, so is the secret"]

    def test_control_sequences_stripped(self):
        # Beyond CSI: OSC strings ended by BEL or ST, DCS/SOS/PM/APC strings,
        # the single-character and nF escapes, the 8-bit C1 forms, and the
        # other C0/C1 control characters — the tab stays. A string with no
        # terminator runs to the end of the line.
        text = ("\x1b]0;window title\x07  ✓ OSC with BEL\n"
                "\x1b]8;;https://x.test\x1b\\  ✓ OSC with ST\x1b]8;;\x1b\\\n"
                "\x1bPq#0;2;0;0;0\x1b\\  ✓ DCS\x9b1m and 8-bit CSI\x9b0m\n"
                "\x1bXsos\x9c\x1b^pm\x1b\\\x1b_apc\x1b\\  ✓ Strings\n"
                "\x1b(B\x1b7  ✓ Single-char ESC\x1b8\x1bM\n"
                "  ✓ C0\x00\x07\x08\x7f and C1\x81\x8d controls,\ttab kept\n"
                "  ✓ Unterminated \x1b]title runs to the end\n"
                "  ⚙ Bash: \x1b_unterminated apc hides the command\n")
        assert self._select(text) == [
            "  ✓ OSC with BEL", "  ✓ OSC with ST", "  ✓ DCS and 8-bit CSI",
            "  ✓ Strings", "  ✓ Single-char ESC",
            "  ✓ C0 and C1 controls,\ttab kept", "  ✓ Unterminated",
            "  ⚙ Bash"]


def _record_captures(monkeypatch):
    """Record every ``(proc, console)`` the runner builds."""
    captures = []

    class Recording(fullsend_mod._ConsoleCapture):
        def __init__(self, proc, log_prefix=None, **kwargs):
            captures.append((proc, self))
            super().__init__(proc, log_prefix, **kwargs)

    monkeypatch.setattr(fullsend_mod, "_ConsoleCapture", Recording)
    return captures


def _pipe_holding_fullsend(tmp_path):
    """A fullsend stand-in whose descendant, in a session of its own, inherits
    both pipes and outlives the group kill. The leader prints a forwardable
    step line and ``holder <pid>``, then sleeps; the holder writes a
    forwardable line once the flag file exists (the test creates it after the
    run is over) and exits, which is the pipes' EOF. Returns ``(script,
    flag)``; the script ignores its arguments, so it serves as ``binary``."""
    flag = tmp_path / "late.flag"
    holder = tmp_path / "holder.py"
    holder.write_text(textwrap.dedent(f"""\
        import os, time
        deadline = time.monotonic() + 60
        while not os.path.exists({str(flag)!r}) and time.monotonic() < deadline:
            time.sleep(0.05)
        print("  ✓ Late line from the holder", flush=True)
        """))
    script = tmp_path / "holding-fullsend"
    script.write_text(f"#!{sys.executable}\n" + textwrap.dedent(f"""\
        import subprocess, sys, time
        held = subprocess.Popen([sys.executable, {str(holder)!r}],
                                start_new_session=True)
        print("  ✓ Sandbox created (1.0s)")
        print("holder", held.pid, flush=True)
        time.sleep(60)
        """))
    script.chmod(0o755)
    return script, flag


def _holder_pid(console_text):
    """The pid the holder-spawning leader printed; a clear failure when the
    leader was stopped before it got to print it."""
    assert "holder " in console_text, (
        f"the leader did not get to print its holder's pid: {console_text!r}")
    return int(console_text.split("holder ", 1)[1].split()[0])


def _kill_quietly(pid):
    try:
        os.kill(pid, 9)
    except OSError:
        pass


class TestFullsendConsoleStreaming:
    def _console_files(self, tmp_path, monkeypatch, out=STREAMED_CONSOLE,
                       err=CONSOLE_ERR):
        out_file = tmp_path / "console-out.txt"
        out_file.write_text(out)
        monkeypatch.setenv("FAKE_FULLSEND_CONSOLE", str(out_file))
        err_file = tmp_path / "console-err.txt"
        err_file.write_text(err)
        monkeypatch.setenv("FAKE_FULLSEND_CONSOLE_ERR", str(err_file))

    def test_lines_forwarded_under_the_prefix_in_order(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        self._console_files(tmp_path, monkeypatch)
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, log_prefix="eval").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == 0
        streamed = _streamed(capsys)
        # The launch lines frame the stream, as they did before.
        assert streamed[0].startswith("Running: ")
        assert streamed[-1].startswith("OK (")
        # fullsend's stderr is forwarded too; it is read by its own thread,
        # so where its lines land among the stdout lines is not fixed.
        for line in CONSOLE_ERR_FORWARDED:
            assert streamed.count(line) == 1, line
        assert "Cloning into '.context/architecture-context'..." not in streamed
        # fullsend's stdout, forwarded in the order it was printed.
        from_stdout = [s for s in streamed if s not in CONSOLE_ERR_FORWARDED]
        first = from_stdout.index(STREAMED_FORWARDED[0])
        assert from_stdout[first:first + len(STREAMED_FORWARDED)] == STREAMED_FORWARDED

    def test_dropped_lines_not_forwarded(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        self._console_files(tmp_path, monkeypatch)
        ws = _workspace(tmp_path)
        _runner(tmp_path, log_prefix="eval").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        out = capsys.readouterr().out
        for dropped in STREAMED_DROPPED:
            assert dropped not in out, dropped
        assert all(len(line) <= len("  eval | ") + fullsend_mod._MAX_STREAM_LINE_CHARS
                   for line in out.splitlines())

    def test_full_console_still_captured(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        self._console_files(tmp_path, monkeypatch)
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, log_prefix="eval").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        # Byte for byte what the fake wrote: stdout, then stderr, nothing
        # filtered, nothing clipped — the provenance parse and stderr.log
        # read this text.
        expected_out = ("-> Running agent: rfe-creator-eval\n"
                        "    Image: ghcr.io/fullsend-ai/sandbox@sha256:" + "a" * 64 + "\n"
                        "  Arch: arm64\n" + STREAMED_CONSOLE)
        expected_err = "fullsend console stderr\n" + CONSOLE_ERR
        assert result.stderr == expected_out + "\n" + expected_err
        prov = _runner(tmp_path).provenance([result.stderr])
        assert prov["sandbox_image"] == "ghcr.io/fullsend-ai/sandbox@sha256:" + "a" * 64

    def test_no_streaming_without_log_prefix(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        self._console_files(tmp_path, monkeypatch)
        ws = _workspace(tmp_path)
        result = _runner(tmp_path).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == 0
        assert STREAMED_CONSOLE in result.stderr
        assert capsys.readouterr().out == ""

    def test_timeout_streams_then_terminates(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        self._console_files(tmp_path, monkeypatch)
        monkeypatch.setenv("FAKE_FULLSEND_SLEEP", "30")
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, term_grace_s=2, log_prefix="eval").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=1)
        assert result.exit_code == -1
        assert result.stderr.startswith("Timed out after 1s\n")
        # The console emitted before the kill is kept, stdout then stderr.
        assert STREAMED_CONSOLE in result.stderr
        assert CONSOLE_ERR in result.stderr
        assert result.stderr.index(STREAMED_CONSOLE) < result.stderr.index(CONSOLE_ERR)
        assert result.duration_s < 20
        streamed = _streamed(capsys)
        assert "  ✓ Sandbox created (17.6s)" in streamed
        assert streamed[-1].startswith("FAIL (exit -1)")

    def test_timeout_still_masks_actions_values(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        secret = "timeout-secret"
        self._console_files(
            tmp_path, monkeypatch,
            out=f"::add-mask::{secret}\n  ✓ Sandbox created {secret}\n",
            err=f"Error: {secret}\n")
        monkeypatch.setenv("FAKE_FULLSEND_SLEEP", "30")
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, term_grace_s=2, log_prefix="eval").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=1)
        printed = capsys.readouterr().out

        assert result.exit_code == -1
        assert secret not in result.stderr
        assert "::add-mask::***" in result.stderr
        assert secret not in printed
        assert "  eval |   ✓ Sandbox created ***" in printed
        assert printed.splitlines()[-1].startswith("  eval | FAIL (exit -1)")

    def test_both_pipes_drained_past_the_pipe_buffer(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        # Far more than a pipe buffer (64 KiB) on each pipe at once: a reader
        # that served one pipe at a time would deadlock the fake on the other.
        out = "".join(f"stdout line {i} " + "o" * 80 + "\n" for i in range(20_000))
        err = "".join(f"stderr line {i} " + "e" * 80 + "\n" for i in range(20_000))
        self._console_files(tmp_path, monkeypatch, out=out, err=err)
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, log_prefix="eval").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == 0
        assert out in result.stderr
        assert err in result.stderr
        assert len(result.stderr) > 2 * len(out)
        # None of it is worth forwarding.
        streamed = _streamed(capsys)
        assert not any("line" in s for s in streamed)

    # A child in place of fullsend: a forwarded first line on each pipe, then
    # far more than a pipe buffer (64 KiB) of unforwarded text on stdout.
    _CHATTY_CHILD = textwrap.dedent("""\
        import sys
        sys.stdout.write("  ✓ Sandbox created (1.0s)\\n"); sys.stdout.flush()
        sys.stderr.write("  ✗ Sandbox teardown failed\\n"); sys.stderr.flush()
        for i in range(20000):
            sys.stdout.write("x" * 80 + "\\n")
        sys.stdout.write("  ✓ Done\\n")
        """)
    _CHATTY_STDOUT_CHARS = len("  ✓ Sandbox created (1.0s)\n") + 20000 * 81 + len("  ✓ Done\n")

    @pytest.mark.parametrize("harness_stdout", ["ascii", "broken"])
    def test_forwarding_failure_keeps_draining(self, tmp_path, monkeypatch,
                                               harness_stdout):
        # The harness's own stdout cannot take the forwarded line (it cannot
        # encode the marker, or the pipe behind it is gone): forwarding stops
        # at the first failure and the reader keeps draining fullsend's pipe,
        # which would otherwise fill and stall the run until the timeout.
        writes = []
        if harness_stdout == "ascii":
            sink = io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict")
        else:
            class Broken(io.TextIOBase):
                def write(self, text):
                    writes.append(text)
                    raise BrokenPipeError(32, "Broken pipe")
            sink = Broken()
        monkeypatch.setattr(sys, "stdout", sink)
        runner = _runner(tmp_path, log_prefix="eval", term_grace_s=1)
        rc, out, err, duration, note = runner._run(
            [sys.executable, "-c", self._CHATTY_CHILD], tmp_path,
            dict(os.environ), timeout_s=15)
        assert rc == 0
        assert duration < 10
        assert len(out) == self._CHATTY_STDOUT_CHARS
        assert out.endswith("  ✓ Done\n")
        assert err == "  ✗ Sandbox teardown failed\n"
        if harness_stdout == "ascii":
            assert sink.buffer.getvalue() == b""
        else:
            # One attempt per pipe at most, none for the later ✓ Done line.
            assert 1 <= len(writes) <= 2
            assert not any("Done" in w for w in writes)

    def test_timeout_notes_pipes_held_past_the_group_kill(
            self, tmp_path, monkeypatch, capsys):
        # A descendant outside fullsend's process group (its own session)
        # inherits the pipes and outlives the group kill: the drain is
        # bounded and the case's stderr says the console may be cut short.
        monkeypatch.setattr(fullsend_mod, "_PIPE_DRAIN_S", 1.0)
        child = textwrap.dedent("""\
            import subprocess, sys, time
            held = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                start_new_session=True)
            print("  ✓ Sandbox created (1.0s)")
            print("holder", held.pid, flush=True)
            time.sleep(60)
            """)
        runner = _runner(tmp_path, log_prefix="eval", term_grace_s=1)
        rc, out, err, duration, note = runner._run(
            [sys.executable, "-c", child], tmp_path, dict(os.environ), timeout_s=3)
        holder = _holder_pid(out)
        try:
            assert rc == -1
            assert note == ("Timed out after 3s\n"
                            "Console pipes still open after the group kill")
            assert "  ✓ Sandbox created (1.0s)\n" in out
            assert "Process group termination hung" not in note  # leader exited
            assert duration < 10
            assert "  ✓ Sandbox created (1.0s)" in _streamed(capsys)
        finally:
            _kill_quietly(holder)

    @pytest.mark.parametrize("ending", ["exit", "timeout"])
    def test_pipes_closed_once_drained(self, tmp_path, fake_fullsend, monkeypatch,
                                       capsys, ending):
        # communicate() closed the pipes; the readers do now (no unclosed-file
        # ResourceWarning when the Popen is collected).
        procs = []

        class Recording(fullsend_mod._ConsoleCapture):
            def __init__(self, proc, log_prefix=None, **kwargs):
                procs.append(proc)
                super().__init__(proc, log_prefix, **kwargs)

        monkeypatch.setattr(fullsend_mod, "_ConsoleCapture", Recording)
        self._console_files(tmp_path, monkeypatch)
        timeout_s = 60
        if ending == "timeout":
            monkeypatch.setenv("FAKE_FULLSEND_SLEEP", "30")
            timeout_s = 1
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, term_grace_s=2, log_prefix="eval").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=timeout_s)
        assert result.exit_code == (0 if ending == "exit" else -1)
        (proc,) = procs
        assert proc.stdout.closed and proc.stderr.closed

    def test_control_sequences_stripped_on_both_pipes(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        # Terminal control in the console (a title, a hyperlink, a DCS string,
        # colours, stray C0/C1 characters) is dropped from the forwarded lines
        # of either pipe; the capture keeps the console as it was written.
        out = ("\x1b]0;fullsend\x07  ✓ Sandbox created (1.0s)\x1b[0m\n"
               "  ⚙ Bash: \x1bPq#0\x1b\\ls\x08\x08\x00 -la\x9b31m\x85\n")
        err = ("\x1b]8;;https://example.test/run\x1b\\  ✗ Sandbox teardown failed"
               "\x1b]8;;\x1b\\\n"
               "\x1b_apc\x1b\\Error: \x07bell\tkept\n")
        self._console_files(tmp_path, monkeypatch, out=out, err=err)
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, log_prefix="eval").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == 0
        printed = capsys.readouterr().out
        assert not any(ch in printed for ch in "\x1b\x07\x08\x00\x9b\x85")
        lead = "  eval | "
        streamed = [line[len(lead):] for line in printed.splitlines()
                    if line.startswith(lead)]
        for line in ("  ✓ Sandbox created (1.0s)", "  ⚙ Bash: ls",
                     "  ✗ Sandbox teardown failed", "Error: bell\tkept"):
            assert streamed.count(line) == 1, line
        assert out in result.stderr and err in result.stderr

    def test_bidi_and_zero_width_characters_stripped_on_both_pipes(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        # Bidi controls, zero-width characters, the BOM and the line and
        # paragraph separators are dropped from the forwarded lines of either
        # pipe; ordinary non-ASCII text stays; the capture keeps the console
        # as it was written.
        out = ("\u202e  ✓ Sandbox created (1.0s)\u202c\n"
               "  ⚙ Read: /tmp/a\u200bb.md\u2066\n")
        err = ("  ✗ Sandbox\u2029teardown failed\u2069\n"
               "\ufeffError: naïve 日本語 kept\n")
        self._console_files(tmp_path, monkeypatch, out=out, err=err)
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, log_prefix="eval").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == 0
        printed = capsys.readouterr().out
        assert not any(ch in printed for ch in "\u202e\u202c\u200b\u2066\u2029\u2069\ufeff")
        lead = "  eval | "
        streamed = [line[len(lead):] for line in printed.splitlines()
                    if line.startswith(lead)]
        for line in ("  ✓ Sandbox created (1.0s)", "  ⚙ Read: /tmp/ab.md",
                     "  ✗ Sandboxteardown failed", "Error: naïve 日本語 kept"):
            assert streamed.count(line) == 1, line
        assert out in result.stderr and err in result.stderr

    def test_workflow_commands_neutralised_in_the_prefix(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        # The prefix is printed on every forwarded line, so it is rewritten
        # the same way: "case-::x" prints as "case-: :x".
        self._console_files(tmp_path, monkeypatch,
                            out="  ✓ Sandbox created (1.0s)\n", err="")
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, log_prefix="case-::x").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == 0
        printed = capsys.readouterr().out
        assert "  case-: :x |   ✓ Sandbox created (1.0s)" in printed.splitlines()
        assert not any(line.startswith("  case-: :x | ") and "::" in line
                       for line in printed.splitlines())

    def test_environment_credential_values_masked_on_both_pipes(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        # The values of the credential-named variables fullsend runs with —
        # the process environment, execution.env, runner.env — are masked in
        # the forwarded lines of either pipe, a short one or a non-credential
        # variable's is not; the capture keeps them all.
        monkeypatch.setenv("JIRA_TOKEN", "s3cr3t-from-env")
        monkeypatch.setenv("JIRA_USER", "someone@example.test")
        monkeypatch.setenv("SHORT_KEY", "short")
        out = ("  ✓ Logged in with s3cr3t-from-env as someone@example.test\n"
               "  ⚙ Bash: curl -u someone@example.test:s3cr3t-from-env https://jira.example.test\n"
               "  💬 runner-env-secret-1 and exec-env-secret-2 and short\n")
        err = "Error: exec-env-secret-2 rejected for s3cr3t-from-env\n"
        self._console_files(tmp_path, monkeypatch, out=out, err=err)
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, log_prefix="eval",
                         runner_env={"MY_API_KEY": "runner-env-secret-1"},
                         execution_env={"EXEC_PASSWORD": "exec-env-secret-2"}).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        assert result.exit_code == 0
        printed = capsys.readouterr().out
        for secret in ("s3cr3t-from-env", "runner-env-secret-1", "exec-env-secret-2"):
            assert secret not in printed, secret
            assert secret in result.stderr, secret
        lead = "  eval | "
        streamed = [line[len(lead):] for line in printed.splitlines()
                    if line.startswith(lead)]
        for line in ("  ✓ Logged in with *** as someone@example.test",
                     "  ⚙ Bash: curl",
                     "  💬 *** and *** and short",
                     "Error: *** rejected for ***"):
            assert streamed.count(line) == 1, line

    def test_actions_mask_values_redacted_from_capture_and_live_stream(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        out = ("::add-mask::synthetic-secret\n"
               "  ✓ Sandbox created synthetic-secret\n")
        err = "Error: synthetic-secret\n"
        self._console_files(tmp_path, monkeypatch, out=out, err=err)
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, log_prefix="eval").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        printed = capsys.readouterr().out

        assert result.exit_code == 0
        assert "synthetic-secret" not in result.stderr
        assert "::add-mask::***" in result.stderr
        assert "synthetic-secret" not in printed
        assert "  eval |   ✓ Sandbox created ***" in printed

    def test_actions_mask_live_stream_masks_prefix_env_secret_whole(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        # An environment secret that is a prefix of a declared mask value is
        # masked only after the longer value: concatenated unsorted, the
        # shorter one replaced first and the longer value's tail leaked.
        monkeypatch.setenv("JIRA_TOKEN", "abcdefgh")
        out = ("::add-mask::abcdefgh-123\n"
               "  ✓ Sandbox created abcdefgh-123\n")
        err = ""
        self._console_files(tmp_path, monkeypatch, out=out, err=err)
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, log_prefix="eval").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        printed = capsys.readouterr().out

        assert result.exit_code == 0
        assert "  eval |   ✓ Sandbox created ***" in printed
        assert "abcdefgh" not in printed
        assert "abcdefgh-123" not in printed
        assert "***-123" not in printed

    def test_actions_mask_values_redacted_across_both_pipes(
            self, tmp_path, fake_fullsend, monkeypatch):
        out = "::add-mask::cross-stream-secret\n"
        err = "Error: cross-stream-secret\n"
        self._console_files(tmp_path, monkeypatch, out=out, err=err)
        ws = _workspace(tmp_path)
        result = _runner(tmp_path).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)

        assert result.exit_code == 0
        assert "cross-stream-secret" not in result.stderr
        assert "::add-mask::***" in result.stderr

    @pytest.mark.parametrize("ending", ["exit", "timeout"])
    def test_actions_mask_persistence_keeps_pipe_stop_commands_state(
            self, tmp_path, fake_fullsend, monkeypatch, ending):
        out = ("::stop-commands::pause\n"
               "Error: cross-pipe-secret\n")
        err = "::add-mask::cross-pipe-secret\n"
        self._console_files(tmp_path, monkeypatch, out=out, err=err)
        timeout_s = 60
        if ending == "timeout":
            monkeypatch.setenv("FAKE_FULLSEND_SLEEP", "30")
            timeout_s = 1
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, term_grace_s=2).execute(
            target="s", args="", workspace=ws, model="m", timeout_s=timeout_s)

        assert result.exit_code == (0 if ending == "exit" else -1)
        if ending == "timeout":
            assert result.stderr.startswith("Timed out after 1s\n")
        assert "cross-pipe-secret" not in result.stderr
        assert "::add-mask::***" in result.stderr

    def test_actions_mask_persistence_uses_transcript_union_for_console(
            self, tmp_path):
        ws = _workspace(tmp_path)
        run = ws / ".fullsend-runs" / "fs-sandbox-1"
        iteration = run / "iteration-1"
        transcripts = iteration / "transcripts"
        transcripts.mkdir(parents=True)
        (iteration / "output.jsonl").write_text("")
        (transcripts / "s1-agent-a1.jsonl").write_text(
            "::add-mask::transcript-only-secret\n")
        result = _runner(tmp_path)._map_run_dir(
            ws / ".fullsend-runs", ws, exit_code=0,
            console_stdout="Error: transcript-only-secret\n",
            console_stderr="", duration=1.0)

        assert "transcript-only-secret" not in result.stdout
        assert "transcript-only-secret" not in result.stderr
        assert "Error: ***" in result.stderr

    def test_actions_mask_persistence_uses_denial_union_for_console(
            self, tmp_path):
        ws = _workspace(tmp_path)
        run = ws / ".fullsend-runs" / "fs-sandbox-1"
        (run / "iteration-1").mkdir(parents=True)
        (run / "run-telemetry.jsonl").write_text(json.dumps({
            "event": "hook", "decision": "block",
            "reason": "::add-mask::denial-only-secret\n"}) + "\n")
        result = _runner(tmp_path)._map_run_dir(
            ws / ".fullsend-runs", ws, exit_code=0,
            console_stdout="Error: denial-only-secret\n",
            console_stderr="", duration=1.0)

        assert result.permission_denials[0]["reason"] == "::add-mask::***\n"
        assert "denial-only-secret" not in result.stderr
        assert "Error: ***" in result.stderr

    def test_final_mask_line_without_newline_is_collected_at_eof(
            self, tmp_path):
        child = ("import sys, time; sys.stdout.write("
                 "'::add-mask::eof-secret'); sys.stdout.flush(); time.sleep(2)")
        proc = subprocess.Popen(
            [sys.executable, "-c", child], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, start_new_session=True)
        console = fullsend_mod._ConsoleCapture(proc, log_prefix="eval")
        try:
            assert console.join(10)
            assert "eof-secret" in console._current_mask_values()
        finally:
            fullsend_mod.terminate_process_group(
                proc, 1.0, capture_output=False)
            console.join(5)
            console.detach()
            proc.wait(timeout=5)

    def test_actions_mask_escaped_values_redacted(
            self, tmp_path, fake_fullsend, monkeypatch, capsys):
        out = ("::add-mask::abc%25defg\n"
               "  ✓ Sandbox created abc%defg\n")
        self._console_files(tmp_path, monkeypatch, out=out, err="")
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, log_prefix="eval").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=60)
        printed = capsys.readouterr().out

        assert result.exit_code == 0
        assert "abc%25defg%0A" not in result.stderr
        assert "abc%defg" not in result.stderr
        assert "::add-mask::***" in result.stderr
        assert "abc%defg" not in printed

    def test_line_longer_than_one_read_kept_whole_and_forwarded_once(
            self, tmp_path, capsys):
        # A line with no newline, far past one pipe read (_MAX_PIPE_READ_CHARS),
        # arrives in pieces: the capture joins them back unchanged and the
        # forwarding shows one clipped line, not one per piece.
        text = "  💬 " + "x" * 300_000
        # (built in the child: one argv entry is capped near 128 KB)
        child = ("import sys; sys.stderr.write('  💬 ' + 'x' * 300_000); "
                 "sys.stderr.flush()")
        runner = _runner(tmp_path, log_prefix="eval", term_grace_s=1)
        rc, _out, err, _duration, _note = runner._run(
            [sys.executable, "-c", child], tmp_path, dict(os.environ), timeout_s=30)
        assert rc == 0
        assert len(text) > 4 * fullsend_mod._MAX_PIPE_READ_CHARS
        assert err == text
        lead = "  eval | "
        streamed = [line for line in capsys.readouterr().out.splitlines()
                    if line.startswith(lead)]
        assert streamed == [
            lead + text[:fullsend_mod._MAX_STREAM_LINE_CHARS - 1] + "…"]

    def test_late_write_after_the_bounded_drain_not_forwarded(
            self, tmp_path, monkeypatch, capsys):
        # The descendant outside the group writes under this case's prefix
        # only after the run returned with the drain incomplete: its line is
        # neither forwarded (it would land after the FAIL line, or among a
        # later case's lines) nor kept, and its pipe is closed at EOF.
        monkeypatch.setattr(fullsend_mod, "_PIPE_DRAIN_S", 1.0)
        captures = _record_captures(monkeypatch)
        script, flag = _pipe_holding_fullsend(tmp_path)
        ws = _workspace(tmp_path)
        result = _runner(tmp_path, binary=str(script), term_grace_s=1,
                         log_prefix="eval").execute(
            target="s", args="", workspace=ws, model="m", timeout_s=3)
        holder = _holder_pid(result.stderr)
        try:
            assert result.exit_code == -1
            assert result.stderr.startswith(
                "Timed out after 3s\n"
                "Console pipes still open after the group kill\n")
            assert result.duration_s < 10
            streamed = _streamed(capsys)
            assert "  ✓ Sandbox created (1.0s)" in streamed
            assert streamed[-1].startswith("FAIL (exit -1)")
            ((proc, console),) = captures
            assert not proc.stdout.closed  # the holder has it: its reader is up
            flag.write_text("")
            assert console.join(10)  # the holder wrote its line and exited: EOF
            assert proc.stdout.closed and proc.stderr.closed
            assert "Late line" not in capsys.readouterr().out
            assert "Late line" not in console.raw_stdout
        finally:
            _kill_quietly(holder)

    def test_selected_line_is_forwarded_while_the_process_is_alive(
            self, tmp_path, capsys):
        child = ("import sys, time; "
                 "sys.stdout.write('  ✓ Sandbox created live\\n'); "
                 "sys.stdout.flush(); time.sleep(30)")
        proc = subprocess.Popen(
            [sys.executable, "-c", child], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, start_new_session=True)
        console = fullsend_mod._ConsoleCapture(proc, log_prefix="eval")
        try:
            deadline = time.monotonic() + 10
            printed = ""
            while "Sandbox created live" not in printed:
                assert time.monotonic() < deadline
                printed += capsys.readouterr().out
                time.sleep(0.01)
            assert proc.poll() is None
        finally:
            fullsend_mod.terminate_process_group(
                proc, 1.0, capture_output=False)
            console.join(5)
            console.detach()
            proc.wait(timeout=5)

    def test_keyboard_interrupt_during_detach_stops_queued_backlog(
            self, tmp_path, monkeypatch, capsys):
        child = "import time; time.sleep(30)"
        proc = subprocess.Popen(
            [sys.executable, "-c", child], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, start_new_session=True)
        entered = threading.Event()
        release = threading.Event()

        def blocked_present(text, secrets):
            entered.set()
            release.wait(10)
            return "queued-secret"

        monkeypatch.setattr(fullsend_mod, "_present", blocked_present)
        console = fullsend_mod._ConsoleCapture(proc, log_prefix="eval")
        forward_thread = next(
            thread for thread in console._threads
            if thread.name == "fullsend-console")
        try:
            console._forward_queue.put("first")
            assert entered.wait(10)
            for _ in range(1000):
                console._forward_queue.put("queued")

            class InterruptedJoin:
                name = "fullsend-console"

                def join(self, timeout=None):
                    raise KeyboardInterrupt

            console._threads = [InterruptedJoin()]
            with pytest.raises(KeyboardInterrupt):
                console.detach()

            release.set()
            forward_thread.join(10)
            assert not forward_thread.is_alive()
            assert console._forward_queue.empty()
            assert "queued-secret" not in capsys.readouterr().out
        finally:
            fullsend_mod.terminate_process_group(
                proc, 1.0, capture_output=False)
            console.join(5)
            console.detach()
            proc.wait(timeout=5)

    def test_forward_write_failure_stops_pumps_from_retaining_queue_entries(
            self, tmp_path, monkeypatch):
        child = "import time; time.sleep(30)"
        proc = subprocess.Popen(
            [sys.executable, "-c", child], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, start_new_session=True)
        entered = threading.Event()
        release = threading.Event()

        def blocked_present(text, secrets):
            entered.set()
            release.wait(10)
            return "write-failure-secret"

        def failing_print(*args, **kwargs):
            raise OSError("closed")

        monkeypatch.setattr(fullsend_mod, "_present", blocked_present)
        monkeypatch.setattr("builtins.print", failing_print)
        console = fullsend_mod._ConsoleCapture(proc, log_prefix="eval")
        forward_thread = next(
            thread for thread in console._threads
            if thread.name == "fullsend-console")
        try:
            console._forward_queue.put("first")
            assert entered.wait(10)
            for _ in range(1000):
                console._forward_queue.put("queued")
            release.set()
            forward_thread.join(10)
            assert not forward_thread.is_alive()
            assert console._forward_queue.empty()
            console._enqueue_forward("late line")
            assert console._forward_queue.empty()
        finally:
            fullsend_mod.terminate_process_group(
                proc, 1.0, capture_output=False)
            console.join(5)
            console.detach()
            proc.wait(timeout=5)


# ── fullsend prepare: old binaries and --json failures (#348) ─────────

def _prepare_json(**fields):
    return json.dumps(fields)


def test_prepare_skips_with_warning_when_binary_has_no_prepare(
        tmp_path, fake_fullsend, monkeypatch, capsys):
    """A fullsend that predates ``prepare`` is not a preparation failure: a
    WARNING names the binary and the fullsend that ships it, the real
    ``prepare`` is never invoked and nothing is raised."""
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_FULLSEND_CALLS", str(calls))
    monkeypatch.setenv("FAKE_FULLSEND_NO_PREPARE", "1")
    _runner(tmp_path).prepare()
    out = capsys.readouterr().out
    assert "WARNING" in out
    assert "no 'prepare' subcommand" in out
    assert "v0.58.0" in out
    # Only the capability probe ran; the real prepare never did.
    assert [e["argv"] for e in _read_calls(calls)] == [["prepare", "--help"]]
    assert _prepare_calls(_read_calls(calls)) == []


def test_prepare_runs_json_when_binary_has_prepare(
        tmp_path, fake_fullsend, monkeypatch):
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_FULLSEND_CALLS", str(calls))
    _runner(tmp_path).prepare()
    (entry,) = _prepare_calls(_read_calls(calls))
    assert entry["argv"][0] == "prepare"
    assert entry["argv"][-1] == "--json"


def test_prepare_probe_launch_error_falls_through_to_the_real_call(tmp_path):
    """A probe that cannot launch says nothing about the binary's age: the
    real call's launch error is the failure."""
    runner = _runner(tmp_path, binary=str(tmp_path / "does-not-exist"))
    with pytest.raises(FullsendPrepareError) as excinfo:
        runner.prepare()
    assert "No such file or directory" in str(excinfo.value)


def test_prepare_probe_timeout_falls_through_to_the_real_call(
        tmp_path, fake_fullsend, monkeypatch):
    """A probe that never answers says nothing about the binary's age: after
    the probe timeout the real ``prepare`` runs and reports its own result."""
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_FULLSEND_CALLS", str(calls))
    monkeypatch.setenv("FAKE_FULLSEND_PROBE_HANG", "1")
    monkeypatch.setattr(fullsend_mod, "_PROBE_TIMEOUT_S", 0.5)
    _runner(tmp_path).prepare()
    (entry,) = _prepare_calls(_read_calls(calls))
    assert entry["argv"][-1] == "--json"


@pytest.mark.parametrize("stdout, expected_info, expected_rest", [
    # compact: one line
    ('{"ok": false, "error": {"kind": "x"}}',
     {"ok": False, "error": {"kind": "x"}}, ""),
    # pretty-printed, as fullsend writes it
    ('{\n  "ok": false,\n  "error": {\n    "kind": "x"\n  }\n}\n',
     {"ok": False, "error": {"kind": "x"}}, ""),
    # a preceding workflow-command line stays in the rest
    ('::add-mask::s3cret\n{\n  "ok": false\n}\n',
     {"ok": False}, "::add-mask::s3cret"),
    ('noise\n{"ok": false}', {"ok": False}, "noise"),
])
def test_parse_prepare_json_accepts_the_trailing_object(
        stdout, expected_info, expected_rest):
    info, rest = fullsend_mod._parse_prepare_json(stdout)
    assert info == expected_info
    assert rest == expected_rest


@pytest.mark.parametrize("stdout", [
    "",
    "just junk",
    "{\n  not json\n}\n",
    '{"ok": false}\ntrailing junk',
    "[1, 2]",
    "x\n[\n  1\n]\n",
    "x\n{\n  \"a\": " + "[" * 100000,
])
def test_parse_prepare_json_rejects_everything_else(stdout):
    assert fullsend_mod._parse_prepare_json(stdout) == (None, stdout)


def test_prepare_compact_json_object_still_parses(
        tmp_path, fake_fullsend, monkeypatch):
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_COMPACT", "1")
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_JSON", _prepare_json(
        ok=False,
        error={"kind": "registry-auth", "message": "pull denied",
               "hint": "log in"}))
    with pytest.raises(FullsendPrepareError) as excinfo:
        _runner(tmp_path).prepare()
    assert "pull denied" in str(excinfo.value)


def test_prepare_object_without_error_kind_keeps_the_console(
        tmp_path, fake_fullsend, monkeypatch):
    """A parsed object with no usable ``error.kind`` is not summarised, so it
    must stay in the captured console rather than be dropped with ``rest``."""
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_JSON", _prepare_json(
        ok=False, detail="distinctive-object-text"))
    with pytest.raises(FullsendPrepareError) as excinfo:
        _runner(tmp_path).prepare()
    assert "distinctive-object-text" in str(excinfo.value)


@pytest.mark.parametrize("kind", ["sandbox-preflight", "sandbox-cleanup"])
def test_prepare_sandbox_failure_is_a_warning(
        tmp_path, fake_fullsend, monkeypatch, capsys, kind):
    """A single-attempt sandbox preflight failure must not abort the eval:
    each case's run retries sandbox creation."""
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_JSON", _prepare_json(
        ok=False,
        error={"kind": kind, "message": "sandbox create timed out",
               "hint": "raise sandbox_timeout_seconds"},
        preflight={"sandbox": "left-behind-sbx", "cleanup": "failed"}))
    _runner(tmp_path).prepare()  # does not raise
    out = capsys.readouterr().out
    assert "WARNING" in out
    assert kind in out
    assert "sandbox create timed out" in out
    assert "raise sandbox_timeout_seconds" in out
    assert ("left-behind-sbx" in out) == (kind == "sandbox-cleanup")


@pytest.mark.parametrize("kind", [
    "configuration", "openshell-unavailable", "gateway-unavailable",
    "image-unresolvable", "registry-auth", "disk-space", "canceled",
    "some-future-kind"])
def test_prepare_other_json_failure_kinds_raise(
        tmp_path, fake_fullsend, monkeypatch, kind):
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_JSON", _prepare_json(
        ok=False, error={"kind": kind, "message": "it broke",
                         "hint": "do the thing"}))
    with pytest.raises(FullsendPrepareError) as excinfo:
        _runner(tmp_path).prepare()
    message = str(excinfo.value)
    # The kind, message and hint lead; the console note follows, without the
    # raw JSON line repeated.
    assert message.startswith(f"{kind}; it broke; do the thing\n")
    assert "fullsend prepare failed" in message
    assert "progress: resolving image" in message
    assert '"ok"' not in message


def test_prepare_json_failure_fields_are_redacted(
        tmp_path, fake_fullsend, monkeypatch):
    monkeypatch.setenv("PREPARE_SECRET_TOKEN", "opaque-token-abcdef")
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_JSON", _prepare_json(
        ok=False, error={"kind": "registry-auth",
                         "message": "denied for opaque-token-abcdef",
                         "hint": ""}))
    with pytest.raises(FullsendPrepareError) as excinfo:
        _runner(tmp_path).prepare()
    assert "opaque-token-abcdef" not in str(excinfo.value)
    assert "registry-auth; denied for ***" in str(excinfo.value)


def test_prepare_json_success_is_ignored_on_exit_zero(
        tmp_path, fake_fullsend, monkeypatch):
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_JSON", _prepare_json(ok=True))
    _runner(tmp_path).prepare()


def test_prepare_nonzero_without_json_still_raises(
        tmp_path, fake_fullsend, monkeypatch):
    """The non-JSON failure path (stdout without an error object) raises as
    before, with the console in the message."""
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_FAIL", "nojson")
    monkeypatch.setenv("FAKE_FULLSEND_PREPARE_ERR_TEXT", "widget assembly failed")
    with pytest.raises(FullsendPrepareError) as excinfo:
        _runner(tmp_path).prepare()
    assert "widget assembly failed" in str(excinfo.value)
    assert str(excinfo.value).startswith("fullsend prepare failed")
