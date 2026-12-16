"""Judge score integrity: `score_from_rationale` and AGENT_EVAL_JUDGE_EXTRA_BODY.

Observed on an rfe-creator baseline: Sonnet 5.5 under structured output wrote a
full rubric ending "TOTAL: 9/10" and then `"score": 0`, and a LiteLLM proxy with
response caching answered all `samples: 3` requests from one cached reply, so
the median could not outvote the slip.
"""

import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import score as sc  # noqa: E402
from agent_eval.config import EvalConfig  # noqa: E402

TOTAL = r"TOTAL:\s*(\d+)\s*/\s*10"


def _config(tmp_path, judges_yaml):
    p = tmp_path / "eval.yaml"
    p.write_text(
        f"name: t\nexecution: {{mode: case}}\n"
        f"dataset: {{path: {tmp_path}/cases}}\njudges:\n{judges_yaml}")
    return EvalConfig.from_yaml(p)


def _case(tmp_path):
    cd = tmp_path / "cases" / "case-1"
    cd.mkdir(parents=True)
    return cd


# --- _reconcile_rationale_score ------------------------------------------------

def test_disagreeing_score_takes_the_rationale_value():
    corr = []
    v = sc._reconcile_rationale_score(0, "WHAT: 2\nTOTAL: 9/10\nmore", re.compile(TOTAL),
                                      corr, 1, (0, 10, True))
    assert v == 9 and isinstance(v, int)
    assert corr == [{"sample": 1, "returned": 0, "rationale": 9}]


def test_agreeing_score_is_untouched():
    corr = []
    assert sc._reconcile_rationale_score(9, "TOTAL: 9/10", re.compile(TOTAL), corr, 0) == 9
    assert corr == []


ANCHORED = r"^TOTAL:\s*(\d+)\s*/\s*10"


def test_two_different_totals_are_no_statement():
    # a judge that states two totals has not given one deliberately: keep the field and
    # record the disagreement, never apply it (replaces "last stated total wins")
    corr, conf = [], []
    rat = "draft TOTAL: 7/10 ... revised: TOTAL: 8/10"
    v = sc._reconcile_rationale_score(0, rat, re.compile(TOTAL), corr, 2, (0, 10, True), conf)
    assert v == 0 and corr == []
    assert conf == [{"sample": 2, "returned": 0, "stated": [7.0, 8.0]}]


def test_a_quoted_total_from_the_artifact_cannot_rewrite_the_score():
    # the reviewer's reproduction: the judge's own TOTAL is 3, and it quotes the artifact's
    # self-assessment; previously the last match (10) won and was labelled a correction
    corr, conf = [], []
    rat = "TOTAL: 3/10\nNote the artifact itself claims TOTAL: 10/10, which is unjustified."
    v = sc._reconcile_rationale_score(3, rat, re.compile(TOTAL, re.MULTILINE), corr, 0,
                                      (0, 10, True), conf)
    assert v == 3 and corr == [] and conf[0]["stated"] == [3.0, 10.0]
    # the same with the field slipped to 0: still ambiguous, still no rewrite
    corr, conf = [], []
    assert sc._reconcile_rationale_score(0, rat, re.compile(TOTAL, re.MULTILINE), corr, 0,
                                         (0, 10, True), conf) == 0
    assert corr == [] and conf


def test_a_line_anchored_pattern_ignores_a_total_quoted_mid_sentence():
    corr, conf = [], []
    rat = "WHAT: 2\nThe draft says TOTAL: 10/10 of itself.\nTOTAL: 9/10\nraise HOW"
    v = sc._reconcile_rationale_score(0, rat, re.compile(ANCHORED, re.MULTILINE), corr, 0,
                                      (0, 10, True), conf)
    assert v == 9 and corr == [{"sample": 0, "returned": 0, "rationale": 9}] and conf == []


def test_the_same_total_stated_twice_is_one_statement():
    corr = []
    rat = "TOTAL: 9/10\nSummary: TOTAL: 9/10"
    assert sc._reconcile_rationale_score(0, rat, re.compile(TOTAL), corr, 0, (0, 10, True)) == 9
    assert corr == [{"sample": 0, "returned": 0, "rationale": 9}]


def test_score_cases_compiles_the_pattern_multiline(tmp_path, monkeypatch):
    # a ^-anchored pattern only matches a line start when the harness compiles it MULTILINE
    cfg = _config(tmp_path, """  - name: q
    prompt: "x"
    score_range: [0, 10]
    score_from_rationale: '^TOTAL:\\s*(\\d+)\\s*/\\s*10'
""")
    case = _case(tmp_path)
    scorer = lambda **kw: (0, "WHAT: 2\nTOTAL: 9/10")
    res = sc.score_cases([("q", scorer, None, "llm", 1)], [case], cfg)
    rec = res["per_case"][case.name]["q"]
    assert rec["value"] == 9 and rec["score_corrections"] == [
        {"sample": 0, "returned": 0, "rationale": 9}]


def test_score_cases_records_conflicts_without_applying_them(tmp_path, capsys):
    cfg = _config(tmp_path, """  - name: q
    prompt: "x"
    score_range: [0, 10]
    score_from_rationale: 'TOTAL:\\s*(\\d+)\\s*/\\s*10'
""")
    case = _case(tmp_path)
    scorer = lambda **kw: (3, "TOTAL: 3/10. The output claims TOTAL: 10/10.")
    res = sc.score_cases([("q", scorer, None, "llm", 1)], [case], cfg)
    rec = res["per_case"][case.name]["q"]
    assert rec["value"] == 3 and "score_corrections" not in rec
    assert rec["score_rationale_conflicts"] == [{"sample": 0, "returned": 3, "stated": [3.0, 10.0]}]
    assert "kept the score field" in capsys.readouterr().err


@pytest.mark.parametrize("value,rationale,pattern", [
    (0, "no total line here", re.compile(TOTAL)),  # nothing stated: keep the field
    (0, "TOTAL: 9/10", None),                       # no cross-check configured
    (True, "TOTAL: 9/10", re.compile(TOTAL)),        # bool verdicts are never rewritten
    (None, "TOTAL: 9/10", re.compile(TOTAL)),        # an errored sample stays errored
])
def test_no_correction(value, rationale, pattern):
    corr = []
    assert sc._reconcile_rationale_score(value, rationale, pattern, corr, 0) is value
    assert corr == []


# --- score_cases end to end ----------------------------------------------------

def test_fractional_rationale_total_on_an_integer_scale_is_not_applied():
    # a decimal-capturing pattern must not slip 8.5 into an integer judge's median
    corr = []
    pattern = re.compile(r"TOTAL:\s*([\d.]+)\s*/\s*10")
    v = sc._reconcile_rationale_score(0, "TOTAL: 8.5/10", pattern, corr, 0, (0, 10, True))
    assert v == 0 and corr == []
    # on a float scale the stated value is a valid score and still wins
    v = sc._reconcile_rationale_score(0.0, "TOTAL: 8.5/10", pattern, corr, 0, (0, 10, False))
    assert v == 8.5 and corr == [{"sample": 0, "returned": 0.0, "rationale": 8.5}]


def test_score_cases_records_the_correction(tmp_path, capsys):
    config = _config(tmp_path, (
        "  - name: quality\n"
        "    score_range: [0, 10]\n"
        f"    score_from_rationale: '{TOTAL}'\n"
        "    check: \"return (0, 'WHAT: 2\\\\nTOTAL: 9/10')\"\n"))
    result = sc.score_cases(sc.load_judges(config), [_case(tmp_path)], config)
    entry = result["per_case"]["case-1"]["quality"]
    assert entry["value"] == 9
    assert entry["score_corrections"] == [{"sample": 0, "returned": 0, "rationale": 9}]
    assert "disagreed with its rationale" in capsys.readouterr().err


def test_off_scale_rationale_value_is_still_an_error(tmp_path, capsys):
    config = _config(tmp_path, (
        "  - name: quality\n"
        "    score_range: [0, 10]\n"
        f"    score_from_rationale: '{TOTAL}'\n"
        "    check: \"return (0, 'TOTAL: 12/10')\"\n"))
    result = sc.score_cases(sc.load_judges(config), [_case(tmp_path)], config)
    entry = result["per_case"]["case-1"]["quality"]
    assert entry["value"] is None
    assert "outside its declared score_range" in entry["error"]
    # the rejected value was never used, so no correction may be claimed
    assert "score_corrections" not in entry
    assert "used the rationale's value" not in capsys.readouterr().err


def test_off_scale_correction_is_dropped_per_sample(tmp_path):
    # n > 1 shares one corrections list: only the rejected sample's record goes
    cfg = _config(tmp_path, """  - name: q
    prompt: "x"
    score_range: [0, 10]
    score_from_rationale: 'TOTAL:\\s*(\\d+)\\s*/\\s*10'
""")
    case = _case(tmp_path)
    replies = iter([(0, "TOTAL: 9/10"), (0, "TOTAL: 12/10"), (9, "TOTAL: 9/10")])
    scorer = lambda **kw: next(replies)
    res = sc.score_cases([("q", scorer, None, "llm", 3)], [case], cfg)
    rec = res["per_case"][case.name]["q"]
    assert rec["score_corrections"] == [{"sample": 0, "returned": 0, "rationale": 9}]


@pytest.mark.parametrize("rationale", [{"notes": "x"}, 12, ["TOTAL: 9/10"]])
def test_non_string_rationale_skips_the_cross_check(tmp_path, rationale):
    corr = []
    assert sc._reconcile_rationale_score(7, rationale, re.compile(TOTAL), corr, 0,
                                         (0, 10, True)) == 7
    assert corr == []
    config = _config(tmp_path, (
        "  - name: quality\n"
        "    score_range: [0, 10]\n"
        f"    score_from_rationale: '{TOTAL}'\n"
        f"    check: \"return (7, {rationale!r})\"\n"))
    result = sc.score_cases(sc.load_judges(config), [_case(tmp_path)], config)
    entry = result["per_case"]["case-1"]["quality"]
    assert entry["value"] == 7 and "error" not in entry
    assert "score_corrections" not in entry


def test_default_scale_judge_keeps_its_integer_value(tmp_path):
    # no declared score_range: the default [1, 5] integer scale still guards
    # against a decimal-capturing pattern turning an int into a float
    config = _config(tmp_path, (
        "  - name: quality\n"
        "    score_from_rationale: 'TOTAL:\\s*([\\d.]+)/5'\n"
        "    check: \"return (4, 'TOTAL: 4.5/5')\"\n"))
    result = sc.score_cases(sc.load_judges(config), [_case(tmp_path)], config)
    entry = result["per_case"]["case-1"]["quality"]
    assert entry["value"] == 4 and isinstance(entry["value"], int)
    assert "score_corrections" not in entry and "error" not in entry


def test_default_scale_is_not_enforced(tmp_path):
    # the default scale informs the integer guard only; a raw count above 5
    # from an undeclared judge is still accepted
    config = _config(tmp_path, (
        "  - name: quality\n"
        "    score_from_rationale: 'TOTAL:\\s*(\\d+)'\n"
        "    check: \"return (0, 'TOTAL: 12')\"\n"))
    result = sc.score_cases(sc.load_judges(config), [_case(tmp_path)], config)
    entry = result["per_case"]["case-1"]["quality"]
    assert entry["value"] == 12 and "error" not in entry
    assert entry["score_corrections"] == [{"sample": 0, "returned": 0, "rationale": 12}]


@pytest.mark.parametrize("reply,needle", [
    ((0, "TOTAL: 9/10"), "disagreed with its rationale"),
    ((3, "TOTAL: 3/10 vs TOTAL: 10/10"), "rationale stated different scores"),
])
def test_warnings_escape_case_id_and_judge_name(tmp_path, capsys, reply, needle):
    cfg = _config(tmp_path, """  - name: q
    prompt: "x"
    score_range: [0, 10]
    score_from_rationale: 'TOTAL:\\s*(\\d+)\\s*/\\s*10'
""")
    name = "q\n::error::forged"
    cfg.judges[0].name = name
    case = tmp_path / "cases" / "::warning::case\nX"
    case.mkdir(parents=True)
    sc.score_cases([(name, lambda **kw: reply, None, "llm", 1)], [case], cfg)
    lines = capsys.readouterr().err.splitlines()
    line = next(ln for ln in lines if needle in ln)
    assert "\\:\\:warning::case\\nX" in line and "q\\n::error::forged" in line
    assert not any(ln.lstrip().startswith("::") for ln in lines)


def test_without_the_option_the_field_is_kept(tmp_path):
    config = _config(tmp_path, (
        "  - name: quality\n"
        "    score_range: [0, 10]\n"
        "    check: \"return (0, 'TOTAL: 9/10')\"\n"))
    result = sc.score_cases(sc.load_judges(config), [_case(tmp_path)], config)
    entry = result["per_case"]["case-1"]["quality"]
    assert entry["value"] == 0
    assert "score_corrections" not in entry


# --- config validation ---------------------------------------------------------

@pytest.mark.parametrize("extra,msg", [
    ("score_from_rationale: 'TOTAL: \\d+'", "exactly one capture group"),
    ("score_from_rationale: '(a)(b)'", "exactly one capture group"),
    ("score_from_rationale: '(unclosed'", "not a valid regex"),
    ("feedback_type: bool\n    score_from_rationale: '(\\d+)'", "numeric judges only"),
])
def test_invalid_option_is_rejected_at_load(tmp_path, extra, msg):
    with pytest.raises(ValueError, match=msg):
        _config(tmp_path, f"  - name: q\n    prompt: p\n    {extra}\n")


def test_option_is_parsed(tmp_path):
    config = _config(tmp_path, f"  - name: q\n    prompt: p\n    score_from_rationale: '{TOTAL}'\n")
    assert config.judges[0].score_from_rationale == TOTAL


# --- AGENT_EVAL_JUDGE_EXTRA_BODY ----------------------------------------------

def test_extra_body_unset_leaves_kwargs_alone(monkeypatch):
    monkeypatch.delenv("AGENT_EVAL_JUDGE_EXTRA_BODY", raising=False)
    kw = {"model": "m"}
    assert sc._with_judge_extra_body(kw) is kw


def test_extra_body_is_merged_and_call_keys_win(monkeypatch):
    monkeypatch.setenv("AGENT_EVAL_JUDGE_EXTRA_BODY", '{"cache": {"no-cache": true}, "x": 1}')
    out = sc._with_judge_extra_body({"model": "m", "extra_body": {"x": 2}})
    assert out == {"model": "m", "extra_body": {"cache": {"no-cache": True}, "x": 2}}


@pytest.mark.parametrize("raw", ["not json", "[1, 2]"])
def test_bad_extra_body_fails_loudly(monkeypatch, raw):
    monkeypatch.setenv("AGENT_EVAL_JUDGE_EXTRA_BODY", raw)
    with pytest.raises(RuntimeError, match="AGENT_EVAL_JUDGE_EXTRA_BODY"):
        sc._with_judge_extra_body({})


def test_anthropic_structured_judge_sends_the_extra_body(monkeypatch):
    """The json_schema transport (the path the rfe-creator judges ran on)."""
    monkeypatch.setenv("AGENT_EVAL_JUDGE_EXTRA_BODY", '{"cache": {"no-cache": true}}')
    sent = []

    def create(**kw):
        sent.append(kw)
        return SimpleNamespace(
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text='{"rationale": "TOTAL: 9/10", "score": 9}')],
            usage=SimpleNamespace(input_tokens=1, output_tokens=1))

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    monkeypatch.setattr(sc, "_get_anthropic_client", lambda: client)
    value, _ = sc._call_structured_judge("p", "claude-test-json", "int", bounds=(0, 10, True),
                                         verdict="json_schema")
    assert value == 9
    assert sent and all(k.get("extra_body") == {"cache": {"no-cache": True}} for k in sent)
