"""fullsend runner — executes the skill under test through ``fullsend run``.

The eval workspace becomes fullsend's target repository and the project's own
``.fullsend/`` agent package supplies the agent definition, so an eval runs
the skill on the same path production does: an OpenShell sandbox with its
security hooks, the agent definition's system prompt, the harness's pinned
Claude Code build and ``env.sandbox`` as the only environment contract.

Artifacts reach the workspace the way they do in production: the project's
post-script (``fullsend run`` runs it after the agent) copies the agent's
outputs into ``--target-repo``, which is the eval workspace, where
``collect.py`` reads each configured ``outputs[*].path``. A run whose
post-script did not execute (``--no-post-script``) therefore produces no
artifacts and is reported as a failed case.

The run directory fullsend writes (``<output_dir>/<sandbox>/…``) is mapped
back onto :class:`RunResult`: ``metrics.json`` for the headline numbers, the
concatenated ``output.jsonl`` streams of every iteration (Claude Code
stream-json) as ``stdout`` so events, traces and reasoning judges work
unchanged, and every iteration's subagent transcripts copied into
``<workspace>/subagents/``. ``agent-result.json`` and the other files under
``iteration-N/output/`` are fullsend's own export and are not read.

fullsend's own console (stdout, then stderr) is ``RunResult.stderr``, read
from both pipes concurrently. With a log prefix (the harness sets one when it
logs progress) a filtered subset of it is streamed live under the same
``  <prefix> | `` the claude-code runner uses: the section and
step lines (``→``, ``•``, ``✓``, ``✗``, ``!``) with the indented detail lines
attached to them (the plan block, the ``→ Results`` block), the agent activity
lines (``💬`` text, ``⚙`` tool call, ``⏳`` heartbeat), plain
``Error``/``Warning``/``fatal`` lines and Claude Code's ``Ignoring N
permissions.allow entries`` line. A ``⚙`` line is forwarded without its raw
argument: a file tool keeps its path, ``Bash`` shows its program name alone
and every other tool (``Agent``, ``Skill``, an MCP tool…) its name alone.
Every forwarded line has its terminal control sequences and the Unicode bidi
and zero-width characters stripped, the values of the credential-named
variables of fullsend's environment masked, and is cut at
:data:`_MAX_STREAM_LINE_CHARS` before the pattern redaction — ``KEY=value``,
``--flag value`` and ``key: value`` whose key names a credential, the value
of an ``Authorization`` header and URL userinfo, shown as ``***`` — and a
``Bash`` program name is read from the cut command, so a line's cost is
bounded by the cut and nothing of a credential gets through it. The
per-finding ``! Sanitized […]`` lines, the assistant's thinking (``🧠``) and
multi-line text and the pre/post-script output are not forwarded; the
captured console keeps all of it, unstripped, with GitHub Actions
``::add-mask::`` declarations and their values scrubbed before persistence.
Forwarding ends with the case: a
pipe a descendant outside fullsend's process group still holds after the
bounded drain that follows a timeout or an interrupt is emptied on, but
nothing more of it is kept or printed. See :class:`_ConsoleFilter` and
:class:`_ConsoleCapture`.

:meth:`FullsendRunner.provenance` records what executed a run (fullsend and
OpenShell versions, sandbox image, agent harness commit) for the run-level
``run_result.json``; every field fails soft to ``None`` with a warning.
"""

import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

import yaml

from agent_eval._bootstrap import _SENTINEL, ensure_harness_root
from agent_eval.actions_mask import (
    ActionsMaskCollector, actions_mask_values, actions_mask_values_across_streams,
    actions_mask_values_in_data, redact_actions_masks,
    redact_actions_masks_in_data,
)
from agent_eval.config import resolve_env_value, workspace_source_roots
from agent_eval.workspace_provisioning import (
    dataset_protected_paths,
    is_protected,
    staged_workspace_error,
)
from .base import EvalRunner, RunResult, terminate_process_group
from .stream_capture import (
    count_subagent_turns, extract_usage, message_ids_for_run,
    combine_per_model_turns, extract_generation_ids, generation_ids_for_run,
)

_print_lock = threading.Lock()

# A tiny delay before the first selected line is forwarded lets declarations on
# either pipe be observed while their startup burst is drained, without turning
# an hours-long run into end-of-run console buffering.
_LIVE_MASK_SETTLE_S = 0.05

# Seconds between SIGTERM and SIGKILL when the harness timeout expires. fullsend
# tears its OpenShell sandbox down on SIGTERM (a podman sandbox takes several
# seconds to stop), so the default outlasts that; ``runner.term_grace_s``
# overrides it.
_DEFAULT_TERM_GRACE_S = 30

# Top-level workspace directory holding fullsend's run output. fullsend leaves
# the ``--output-dir`` tree out of the target-repo upload only when it is a
# top-level child of the target, so a run never uploads an earlier run's files.
RUN_BASE_DIRNAME = ".fullsend-runs"

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ITERATION_RE = re.compile(r"^iteration-(\d+)$")
_BLOCK_VALUES = {"block", "blocked", "deny", "denied"}
_SUBAGENT_MODEL_VAR = "AGENT_EVAL_SUBAGENT_MODEL"
# Read bounds for files the sandboxed agent's run directory contains.
_MAX_JSON_BYTES = 1_000_000
_MAX_TELEMETRY_BYTES = 10_000_000

# Run provenance (recorded in run_result.json eval_params and as MLflow params).
PROVENANCE_KEYS = (
    "fullsend_agent", "fullsend_version", "openshell_version", "sandbox_image",
    "sandbox_image_source", "sandbox_arch", "agent_harness_commit",
)


_PROBE_TIMEOUT_S = 15
_MAX_PREPARE_OUTPUT_CHARS = 4000
# One line of a preparation diagnostic (and each part of its JSON error):
# longer than a live-stream line, so an actionable error keeps its tail.
_MAX_PREPARE_LINE_CHARS = 2000
# Bound for `fullsend prepare`, independent of execution.timeout (a case
# may allow four hours): a hung preflight must not eat the job.
_PREPARE_TIMEOUT_S = 1800
_MAX_CONSOLE_SCAN_CHARS = 2_000_000
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# fullsend's console line naming the sandbox image it resolved, e.g.
# ``Image: ghcr.io/org/sandbox@sha256:…`` (any leading bullet or indent).
_IMAGE_LINE_RE = re.compile(r"^\W*Image:\s*(\S+)(.*)$")
_ARCH_VALUES = r"(amd64|arm64|x86_64|aarch64)"
_ARCH_LINE_RE = re.compile(
    r"^\W*(?:Sandbox\s+)?Arch(?:itecture)?:\s*" + _ARCH_VALUES + r"\b", re.IGNORECASE)
_ARCH_TOKEN_RE = re.compile(r"\b" + _ARCH_VALUES + r"\b")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")

# Live console streaming (``log_prefix`` set). Forwarded lines are cut here so
# a long batch stays well inside a CI job log's output limit.
_MAX_STREAM_LINE_CHARS = 200
# The most characters one read of a pipe takes. A longer line arrives in
# pieces that the capture joins back unchanged (the filter clips at
# _MAX_STREAM_LINE_CHARS anyway), and once detached each piece is dropped as
# it arrives, so a descendant writing without a newline cannot grow memory
# after the case returned.
_MAX_PIPE_READ_CHARS = 65_536
# Seconds to wait for the pipes to reach EOF once the process group is down
# (a descendant that inherited a pipe may outlive fullsend).
_PIPE_DRAIN_S = 5.0
# Console line shapes as fullsend 0.51 prints them (an optional U+FE0F after
# the marker is tolerated).
# Sections at column 0 (``→ Results``, the ``⚡ fullsend <version>`` banner);
# steps and agent activity indented by two spaces; a section or step may be
# followed by detail lines indented by four (the plan block, results, paths).
_SECTION_LINE_RE = re.compile(r"^(?:→|->|⚡)\ufe0f?(?:\s|$)")
_STEP_LINE_RE = re.compile(r"^ {2,}[•✓✗!]\ufe0f?(?:\s|$)")
# Agent activity: assistant text, tool call, heartbeat. Thinking (``🧠``) is
# not forwarded, as the claude-code runner never streams it.
_ACTIVITY_LINE_RE = re.compile(r"^ {2,}[💬⚙⏳]\ufe0f?(?:\s|$)")
_SANITIZED_LINE_RE = re.compile(r"^ {2,}!\s+Sanitized\s*\[")
# Plain alerts, and Claude Code's note that it dropped the workspace's
# permissions.allow entries (the line behind the eval permission denials).
_ALERT_LINE_RE = re.compile(
    r"^\s*(?:(?:error|warning|fatal)\b|ignoring \d+ permissions)", re.IGNORECASE)
# Redaction of a forwarded line (the capture is left as is; see _present).
# A key — of a KEY=value, a --flag value, a key: value field, an environment
# variable — names a credential when a credential word stands on its own in
# it, set off by the start, the end or a non-letter (JIRA_TOKEN, api-key,
# apiKey, AWS_ACCESS_KEY_ID, X-Api-Key, TOKEN_FILE, X-Amz-Signature), when
# it ends in key, token, secret, password or passphrase (MYSECRET,
# --sort-key: a false positive hides a progress detail, a miss shows a
# credential), or when it contains "credential". fullsend's ``Tokens:``
# usage line is none of these. Matched against the lowercased name.
_SECRET_KEY_RE = re.compile(
    r"(?:^|[^a-z])(?:token|secret|passw(?:or)?d|passphrase|api[_-]?key"
    r"|private[_-]?key|access[_-]?key|signature)(?:$|[^a-z])"
    r"|credential|(?:token|secret|passw(?:or)?d|passphrase|key)$")
# An environment variable is credential-named by the word "auth" or "oauth"
# as well (DOCKER_AUTH_CONFIG, GITHUB_OAUTH): a wider rule than the line
# redaction's, as masking a value can only hide text, never show any.
_ENV_AUTH_NAME_RE = re.compile(r"(?:^|[^a-z])o?auth(?:$|[^a-z])")
# Shortest value of a credential-named environment variable that is masked
# wherever it appears in a forwarded line (_secret_values).
_MIN_MASKED_VALUE_CHARS = 8
# Candidate keys, each found with one forward scan whose start positions are
# word starts only, so a long word is scanned once and the scan is linear in
# the line: a KEY=value (blanks around the = allowed), a --flag or -flag
# followed by a blank and its value, a key: value field (YAML, a header) or a
# "key": value one (JSON; a prefixed key, b'key' or f'key', too). Whether the key names a
# credential is decided on the capture (_SECRET_KEY_RE), never inside the
# scan.
_ASSIGNMENT_KEY_RE = re.compile(r"(?<![\w-])-{0,2}(?P<key>[\w-]+)\s*=\s*")
_FLAG_KEY_RE = re.compile(r"(?<!\S)-{1,2}(?P<key>[A-Za-z][\w-]*)\s+")
_FIELD_KEY_RE = re.compile(
    r"""(?<![\w-])(?:[bBrRuUfF]{1,2}(?=["']))?(?P<q>["']?)(?P<key>[\w-]+)(?P=q)\s*:\s*""")
_QUOTED_TAIL_RE = {
    '"': re.compile(r'(?:[^"\\]|\\.?)*(?:"|$)'),
    "'": re.compile(r"(?:[^'\\]|\\.?)*(?:'|$)"),
}
# The rest of a backtick substitution: to the closing backtick, an escaped
# one passed, or the end of the line. Kept apart from _QUOTED_TAIL_RE, whose
# keys are the quotes an assignment can open inside.
_BACKTICK_TAIL_RE = re.compile(r"(?:[^\x60\\]|\\.?)*(?:\x60|$)")
# The body of a quoted segment that is no part of a credential: blanks and
# delimiters alone (the ``", "`` of a stray quote before a JSON key).
_DELIMITER_BODY_RE = re.compile(r"[\s,;:]*$")
# The body of a quoted segment that is a bare key (the ``"password"`` of a
# JSON field glued after a credential word).
_KEY_BODY_RE = re.compile(r"[\w-]+$")
# What ends a bare run of an Authorization credential: a delimiter, a bracket
# or a backslash (an escaped line break), none of which a token holds.
_AUTH_BARE_STOPS = frozenset(",;()[]{}\\")
# A field's value: a string literal (_QUOTED_LITERAL; one continued by
# another literal, adjacent or after a ``+``, taken whole), or a bare scalar up to a JSON/YAML delimiter (``,`` ``;`` ``}`` ``]``) or the
# end of the line, blanks included — a multi-word password in prose
# (``password: correct horse battery staple``) is hidden whole, at the price
# of the rest of a line that merely reads ``token: …`` (the safe side).
# A string literal as a field value: an optional b/r/u/f prefix, then a
# triple-quoted, double-quoted or single-quoted string, an escaped quote
# passed, an unterminated one running to the end of the line.
_QUOTED_LITERAL = (
    r"""(?:(?:[bBrRuUfF]{1,2}|\$)(?=["']))?"""
    r"""(?:\"\"\"(?:\\.|(?!\"\"\").)*(?:\"\"\"|$)|\'\'\'(?:\\.|(?!\'\'\').)*(?:\'\'\'|$)"""
    r"""|"(?:[^"\\]|\\.?)*(?:"|$)|'(?:[^'\\]|\\.?)*(?:'|$)"""
    r"""|\x60(?:\\.|[^\x60])*(?:\x60|$))""")
_FIELD_VALUE_RE = re.compile(r"(?:" + _QUOTED_LITERAL + r"|[^,;}\]]+)")
# A quoted field value continued by another literal, adjacent or after a
# ``+`` (``"ab" "cd"``, ``"ab" + "cd"``): the credential is the whole. A bare
# run glued to the previous literal with no blank (``$'ab'cd``) is the rest of
# the same shell word; the ``+`` is left out of it, so `` + 'x'`` keeps going
# through the literal alternative.
_FIELD_CONTINUATION_RE = re.compile(
    r"(?:[ \t]*(?:\+[ \t]*)?" + _QUOTED_LITERAL + r"|[^\s,;}\]\"'\x60+]+)")
_LITERAL_START_RE = re.compile(r"""(?:[bBrRuUfF]{0,2}|\$)["'\x60]""")
# An ``Authorization`` value (``Proxy-Authorization``, ``X-Authorization``,
# ``HTTP_AUTHORIZATION`` too) has its credentials shown as ``***``
# (_redact_authorization). The header name is found bare (after a dot or a
# dash, ``headers.authorization:``, ``X-Custom-Authorization:``, a Markdown
# ``**Authorization**:`` or ``_Authorization_:``, an escaped line break as a
# logged raw request prints, ``\r\nAuthorization:``, included; after a ``/``
# it is a path), quoted as a JSON or dict key (a ``b``, ``r``, ``u`` or ``f``
# prefixed one too) or opening a quoted word (``-H 'Authorization: …'``),
# followed by ``:``, ``=`` or ``=>``. A quoted value, or the value of a header that
# opened a quoted word, is hidden through the closing quote, its scheme kept
# when the rule knows it (``"Authorization":"Basic ***"``,
# ``-H 'Authorization: Digest ***'``, ``'Authorization': '***'`` for a scheme
# it does not); when the string holds one word, the scheme alone, the
# credential is the operand concatenated after the closing quote, glued or
# after a ``+`` — a shell word, a quoted string, a ``$(…)`` substitution — a
# quoted scheme alone chaining once more (``-H 'Authorization: Basic '***``,
# ``'Authorization: ' + 'Basic ' + ***``), and failing one the word itself is
# hidden (``'Authorization: ***'``); a string holding the scheme and a first
# part of the credential is taken with the literals concatenated after it
# (``'Basic firsthalf' + 'secondhalf'``). A
# bare value is hidden after a token68 scheme as one word (``Bearer ***``,
# ``Basic ***``, ``token ***``; a ``name=value`` list there, Rails'
# ``Token token="…"``, as one), after a parameter scheme as its
# ``name=value`` list (``Digest ***``, ``AWS4-HMAC-SHA256 ***``; a quoted
# parameter value ends at a quote not followed by a word character, so the
# ``=``-padded token of a stray quoted header never passes for one and
# swallows the quote of the next field; a list that does not parse to a
# blank, a delimiter or the end of the line is hidden whole), when it opens a
# bracket through the closing one, the brackets kept (Go's header dump
# ``map[Authorization:[***]]``, a JSON list ``"Authorization":[***]``) and
# otherwise whole, through the next delimiter or quote glued to a word at
# bracket depth 0 — a quoted word, a bracketed part and a ``name="value"``
# whose quote ends a word passed, a ``,`` another ``name=value`` follows too,
# a ``name=`` whose quote does not end a word left to the assignment rule —
# or the end of the line
# (``Authorization: ***``: a scheme the rule does not know may carry a
# multi-word credential, and a prose ``authorization:`` loses the rest of
# its clause, the safe side). After a quoted name a bare value is hidden the
# same way as after a bare one (``"Authorization": SSWS ***``); an f-string's
# prefix makes it a literal. A bare word ends at a blank, a quote, a delimiter or a
# bracket, none of which a token holds: in compact JSON
# (``{"Authorization":"Bearer t1","password":"a b"}``) the credentials end
# with their own string rather than running into the next field, whose value
# past the first blank would then stand outside any key. A bare ``Bearer <x>``
# anywhere counts too (_BEARER_RE; a ``***`` already there is left with its
# delimiter, and a quote a blank follows opens no credential). The userinfo
# of a URL is shown whole as ``***@``: a username is
# a token as often as not (``https://<token>:x-oauth-basic@github.com``). The
# cut form takes the end of a clipped line for the ``@`` a userinfo cut
# before its host no longer has.
_AUTH_NAME = r"(?:proxy-|x-|http_)?authorization"
_AUTH_LEAD_RE = re.compile(
    r"(?i)(?:(?:[bruf]{1,2})?(?P<nq>[\"'])" + _AUTH_NAME + r"(?P=nq)|(?P<eq>[\"'])"
    + _AUTH_NAME + r"|(?:(?<![A-Za-z0-9/])|(?<=\\[nrt]))" + _AUTH_NAME + r"[*`_]*)"
    r"\s*(?::|=(?:>|(?!=)))\s*")
_AUTH_SCHEME_RE = re.compile(r"(?P<scheme>[A-Za-z][\w-]*)[ \t]+(?=\S)")
_TOKEN68_SCHEMES = frozenset({"bearer", "basic", "token", "negotiate", "ntlm"})
_PARAM_SCHEMES = frozenset({"digest", "oauth", "aws4-hmac-sha256", "hawk", "hoba",
                            "mutual", "vapid", "scram-sha-1", "scram-sha-256"})
_KNOWN_SCHEMES = _TOKEN68_SCHEMES | _PARAM_SCHEMES
_AUTH_WORD_RE = re.compile(r"""[^\s"',;()\[\]{}\\]+""")
_AUTH_PARAM_NAME_RE = re.compile(r"[\w-]+\s*=")
_AUTH_TIGHT_NAME_RE = re.compile(r"[\w-]+=")
# A parameter list: blanks around the "=" allowed after a parameter scheme
# (RFC 7235's BWS), none after a token68 one, where a "="-padded token and a
# blank must not take the next word for a value; a bare value holds no
# backslash, so an escaped line break ends it.
_AUTH_PARAMS_RE = re.compile(
    r"""(?:[\w-]+\s*=\s*(?:"[^"]*(?:"(?!\w)|$)|'[^']*(?:'(?!\w)|$)|[^\s,;"'()}\]\\]*)"""
    r"""(?:(?:[ \t]*[,;][ \t]*|[ \t]+)(?=[\w-]+\s*=))?)+""")
_AUTH_TIGHT_PARAMS_RE = re.compile(
    r"""(?:[\w-]+=(?:"[^"]*(?:"(?!\w)|$)|'[^']*(?:'(?!\w)|$)|[^\s,;"'()}\]\\]*)"""
    r"""(?:(?:[ \t]*[,;][ \t]*|[ \t]+)(?=[\w-]+=))?)+""")
_AUTH_OPENERS = {"[": "]", "(": ")", "{": "}"}
_AUTH_CLOSERS = frozenset("])}")
_QUOTED_BODY_RE = {
    '"': re.compile(r'((?:[^"\\]|\\.?)*)(?:"|$)'),
    "'": re.compile(r"((?:[^'\\]|\\.?)*)(?:'|$)"),
}
_BEARER_RE = re.compile(
    r"""(?i)\b(bearer\s+)(?!["']?\*\*\*(?:[\s"',;)}\]\\]|$))"""
    r"""(?:"(?:[^"]*"|(?!\s)[^"]*$)|'(?:[^']*'|(?!\s)[^']*$)|[^\s"']+)""")
_URL_USERINFO_RE = re.compile(
    r"(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]*://)[^\s/@]+(@)")
_URL_USERINFO_CUT_RE = re.compile(
    r"(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]*://)[^\s/@]+(@|$)")
# A ``⚙`` tool-call line, ``  ⚙ <Tool>: <argument>`` or ``  ⚙ <Tool>``, is
# forwarded without its raw argument (_render_tool_call): a file tool keeps
# its path or pattern, the useful progress signal; ``Bash`` shows the program
# name alone — the first shell word after any leading NAME=value assignments,
# when it is a plain program name; every other tool (Agent, Task, Skill,
# WebFetch, WebSearch, an MCP tool, an unknown name) shows its name alone,
# its argument being a command or a free-text prompt that can carry anything.
_TOOL_MARKER_RE = re.compile(r"^ {2,}⚙\ufe0f?")
_TOOL_LINE_RE = re.compile(r"^( {2,}⚙\ufe0f?)(?:\s+([\w.-]+)(?::\s*(.*))?)?$")
_FILE_TOOLS = frozenset(
    {"Read", "Write", "Edit", "MultiEdit", "Glob", "Grep", "NotebookEdit", "LS"})
_PROGRAM_NAME_RE = re.compile(r"[\w.+~/-]+")
_SHELL_ASSIGNMENT_RE = re.compile(r"[A-Za-z_]\w*=")
# Terminal control in a forwarded line, dropped before it is printed (the
# capture keeps it): CSI sequences (colour, cursor movement), OSC strings
# (title, hyperlink, clipboard — ended by BEL or ST), DCS/SOS/PM/APC strings
# (ended by ST), the nF and single-character escape sequences, then every
# other C0/C1 control character but the tab. The 8-bit C1 introducers and ST
# are taken as their 7-bit ``ESC`` forms are. A string with no terminator on
# the line runs to its end, as a terminal would take it. Then the Unicode
# format characters that reorder or hide text in a log viewer: the bidi
# controls (U+061C, U+200E/F, U+202A–U+202E, U+2066–U+2069), the line and
# paragraph separators (U+2028/9) and the zero-width characters (U+200B–D,
# U+2060–U+2064, U+FEFF). Ordinary non-ASCII text, the markers' U+FE0F
# included, stays.
_CONTROL_RE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"                        # CSI
    r"|(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|$)"               # OSC
    r"|(?:\x1b[PX^_]|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c|$)"  # DCS SOS PM APC
    r"|\x1b[ -/]*[0-~]"                                        # nF, Fp, Fe, Fs
    r"|[\x00-\x08\x0a-\x1f\x7f-\x9f]"                          # other C0/C1
    r"|[\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
_DETAIL_INDENT = " " * 4


class FullsendPrepareError(RuntimeError):
    """``fullsend prepare`` failed (or could not run) before any case."""


# ``error.kind`` values of ``fullsend prepare --json`` that name a problem of
# the one-attempt preflight sandbox itself. Every case's own ``fullsend run``
# retries sandbox creation, so these must not abort the eval. Any other kind
# (configuration, openshell-unavailable, gateway-unavailable,
# image-unresolvable, registry-auth, disk-space, canceled — or one a newer
# fullsend adds) fails the run before any case starts.
_PREPARE_TOLERATED_KINDS = frozenset({"sandbox-preflight", "sandbox-cleanup"})


def _parse_prepare_json(stdout: str):
    """``(info, rest)``: the JSON object ``fullsend prepare --json`` prints at
    the end of stdout and the stdout before it; ``(None, stdout)`` when there
    is no such object. fullsend pretty-prints the object over several lines
    (two-space indent), so it is the text from the last line that starts with
    ``{`` at column 0 to the end of stdout (a compact one-line object parses
    the same way); only a JSON object is accepted. Lines are split at ``\\n``
    only, so ``rest`` is an exact prefix of the raw stdout: no other line
    separator is rewritten before the diagnostics are redacted."""
    text = stdout or ""
    start = text.rfind("\n{") + 1 if "\n{" in text else (
        0 if text.startswith("{") else -1)
    if start < 0:
        return None, text
    try:
        info = json.loads(text[start:])
    except (ValueError, RecursionError):
        return None, text
    if not isinstance(info, dict):
        return None, text
    return info, text[:max(start - 1, 0)]


def _prepare_json_field(info: dict, *path) -> str:
    """A string field of the prepare JSON (``""`` when absent or not a string)."""
    value = info
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _prepare_error_summary(info: dict, masks, *, sandbox: bool = False) -> str:
    """The kind, message and hint of a prepare JSON ``error`` (plus the
    sandbox a failed cleanup left behind) as printable, redacted text.
    ``masks`` are the values of :func:`_prepare_masks`: each part is masked
    with them as emitted, before its terminal control is dropped, and with
    their normalised forms after; each part is bounded by
    :data:`_MAX_PREPARE_LINE_CHARS`."""
    parts = [_prepare_json_field(info, "error", "kind"),
             _prepare_json_field(info, "error", "message"),
             _prepare_json_field(info, "error", "hint")]
    if sandbox:
        left = _prepare_json_field(info, "preflight", "sandbox")
        if left:
            parts.append(f"sandbox left behind: {left}")
    secrets = _normalised_masks(masks)
    return "; ".join(
        _present(_CONTROL_RE.sub("", redact_actions_masks(part, masks)).strip(),
                 secrets, max_chars=_MAX_PREPARE_LINE_CHARS)
        for part in parts if part)


def _prepare_masks(stdout: str, stderr: str, env: dict) -> tuple:
    """The values to mask in preparation diagnostics, as fullsend emitted
    them, longest first: the Actions ``::add-mask::`` values declared in
    either original stream and the values of the credential-named
    environment variables."""
    return tuple(sorted(
        set(_secret_values(env))
        | set(actions_mask_values_across_streams(stdout or "", stderr or "")),
        key=lambda value: (-len(value), value)))


def _normalised_masks(masks) -> tuple:
    """``masks`` and their forms once the terminal control and line
    separators :data:`_CONTROL_RE` drops are gone (a value masked as emitted
    may be printed without them), longest first."""
    values = set(masks)
    for value in masks:
        plain = _CONTROL_RE.sub("", value).strip()
        if len(plain) >= _MIN_MASKED_VALUE_CHARS:
            values.add(plain)
    return tuple(sorted(values, key=lambda value: (-len(value), value)))


# ``runner.extra_args`` flags that change what ``fullsend prepare`` resolves
# (the forge, the event and environment files, offline mode) and that it
# accepts. Every other extra_arg is a run-only option.
_PREPARE_VALUE_FLAGS = frozenset({"--forge", "--event-file", "--env-file"})
_PREPARE_BOOL_FLAGS = frozenset({"--offline"})


def _prepare_extra_args(extra_args) -> list:
    """The ``runner.extra_args`` ``fullsend prepare`` understands, in their
    original order and spelling: ``--forge``, ``--event-file``, ``--env-file``
    (repeatable), each as ``--flag value`` or ``--flag=value``, and
    ``--offline``. Anything else is left out."""
    forwarded = []
    args = list(extra_args or ())
    index = 0
    while index < len(args):
        arg = args[index]
        name = arg.split("=", 1)[0]
        if name in _PREPARE_BOOL_FLAGS:
            forwarded.append(arg)
        elif name in _PREPARE_VALUE_FLAGS:
            forwarded.append(arg)
            if arg == name and index + 1 < len(args):
                index += 1
                forwarded.append(args[index])
        index += 1
    return forwarded


def _prepare_console_note(stdout: str, stderr: str, env: dict) -> str:
    """Redact captured preparation output before including it in an error.

    An outer workflow ``::stop-commands::`` can prevent GitHub from registering
    Fullsend's masks, so collect valid declarations locally. The collector still
    honours stop/resume blocks inside Fullsend's output: declarations inside
    those blocks are not masks, matching GitHub, but every declaration is
    rewritten to ``::add-mask::***`` so no payload is printed. The masks and
    the credential-named environment values are applied to the whole original
    streams, before they are split into lines or lose their terminal control,
    and their normalised forms again per line. Each line is bounded by
    :data:`_MAX_PREPARE_LINE_CHARS` and the result by
    :data:`_MAX_PREPARE_OUTPUT_CHARS`.
    """
    masks = _prepare_masks(stdout, stderr, env)
    secrets = _normalised_masks(masks)
    console = "\n".join(
        _present(_CONTROL_RE.sub("", line).rstrip(), secrets,
                 max_chars=_MAX_PREPARE_LINE_CHARS)
        for text in (stdout, stderr)
        for line in redact_actions_masks(text or "", masks).splitlines()
        if line.strip())
    if not console:
        return ""
    return ":\n" + console[-_MAX_PREPARE_OUTPUT_CHARS:]


class FullsendRunner(EvalRunner):
    """Runs a skill by invoking ``fullsend run <agent>`` on the workspace."""

    PROVENANCE_KEYS = PROVENANCE_KEYS

    @classmethod
    def from_config(cls, config, *, log_prefix=None, **overrides):
        runner = config.runner
        fullsend_dir = Path(runner.fullsend_dir or ".fullsend")
        if not fullsend_dir.is_absolute():
            fullsend_dir = config.project_root / fullsend_dir
        binary = runner.binary or "fullsend"
        # A relative binary containing a path separator is a project path (like
        # fullsend_dir); a bare name is looked up on PATH.
        if not Path(binary).is_absolute() and (
                "/" in binary or (os.sep != "/" and os.sep in binary)):
            binary = str((config.project_root / binary).resolve())
        return cls(
            agent=runner.agent,
            fullsend_dir=str(fullsend_dir.resolve()),
            binary=binary,
            extra_args=runner.extra_args,
            runner_env=runner.env,
            execution_env=config.execution.env,
            subagent_model=overrides.get("subagent_model"),
            effort=overrides.get("effort", runner.effort),
            term_grace_s=getattr(runner, "term_grace_s", None),
            log_prefix=log_prefix,
            allowed_roots=workspace_source_roots(config),
            protected_paths=dataset_protected_paths(config),
        )

    def __init__(
        self,
        agent: Optional[str],
        fullsend_dir: str = ".fullsend",
        binary: str = "fullsend",
        extra_args: Optional[list] = None,
        runner_env: Optional[dict] = None,
        execution_env: Optional[dict] = None,
        subagent_model: Optional[str] = None,
        effort: Optional[str] = None,
        term_grace_s: Optional[float] = None,
        log_prefix: Optional[str] = None,
        allowed_roots: Optional[list] = None,
        unrestricted_symlink_copy: bool = False,
        protected_paths: Optional[list] = None,
        **_kwargs,
    ):
        if not agent or not isinstance(agent, str):
            raise ValueError(
                "fullsend runner requires runner.agent: an agent name registered "
                "in <fullsend_dir>/config.yaml")
        self._agent = agent
        self._fullsend_dir = str(Path(fullsend_dir).resolve())
        self._binary = binary or "fullsend"
        self._extra_args = [str(a) for a in (extra_args or [])]
        self._runner_env = runner_env or {}
        self._execution_env = execution_env or {}
        self._subagent_model = subagent_model or ""
        self._effort = effort or ""
        self._term_grace_s = (
            float(_DEFAULT_TERM_GRACE_S) if term_grace_s is None
            else float(term_grace_s))
        self._log_prefix = log_prefix
        # Roots a workspace symlink may resolve into (project root + plugin
        # dirs). No roots means an empty allowlist: only the invocation
        # workspace itself is allowed. ``unrestricted_symlink_copy`` is the
        # explicit opt-in that disables the containment check (None here).
        self._allowed_roots = (
            None if unrestricted_symlink_copy
            else [Path(r).resolve() for r in (allowed_roots or [])])
        # Paths that never reach the sandbox, whatever links lead to them: the
        # dataset (annotations.yaml, reference answers) is evaluation material.
        self._protected_paths = [Path(p).resolve() for p in (protected_paths or [])]

    @property
    def name(self) -> str:
        return "fullsend"

    def provenance(self, console_texts=()) -> dict:
        """What executed this run, for ``eval_params`` in ``run_result.json``.

        ``console_texts`` are the captured console outputs (``RunResult.stderr``)
        of the run's invocations. ``sandbox_image`` is the ``Image:`` line
        fullsend printed there — authoritative, since ``FULLSEND_SANDBOX_IMAGE``
        in the fullsend environment replaces the harness's pinned image — and
        falls back to ``image:`` in the agent's harness file (registered in
        ``<fullsend_dir>/config.yaml``; see :func:`harness_file_image`) only
        when no console output has that line (``sandbox_image_source`` says
        which). ``sandbox_arch`` is set only when fullsend printed it. Every
        field is ``None`` when it cannot be determined, with a warning; this
        never raises."""
        # Probe with the environment fullsend itself runs in (execution.env and
        # runner.env over the process environment), so a PATH override that
        # selects a pinned fullsend/OpenShell install is the one recorded.
        probe_env = os.environ.copy()
        probe_env.update(self._env_entries("", None))
        probe_env.pop("FULLSEND_TASK", None)

        fullsend_version = probe_version(
            self._binary, ("fullsend", Path(self._binary).name), env=probe_env)
        if fullsend_version is None:
            _warn_provenance(f"could not read the version of {self._binary!r} "
                             f"(tried 'version' and '--version')")

        openshell = shutil.which("openshell", path=probe_env.get("PATH"))
        openshell_version = (
            probe_version(openshell, ("openshell",), env=probe_env)
            if openshell else None)
        if openshell is None:
            _warn_provenance("openshell is not on PATH; openshell_version is null")
        elif openshell_version is None:
            _warn_provenance(f"could not read the version of {openshell!r}")

        image = arch = None
        for text in console_texts or ():
            if not isinstance(text, str) or not text:
                continue
            found, found_arch = parse_sandbox_image(text[:_MAX_CONSOLE_SCAN_CHARS])
            if found and image is None:
                image = found
            elif found and found != image:
                _warn_provenance(f"invocations of this run printed different sandbox "
                                 f"images ({image} and {found}); recording the first")
            if found_arch and arch is None:
                arch = found_arch
        source = "fullsend-output" if image else None
        if image is None:
            image = harness_file_image(self._fullsend_dir, self._agent)
            if image:
                source = "harness-file"
                _warn_provenance(
                    "fullsend printed no 'Image:' line; sandbox_image is read from "
                    "the harness file and does not reflect a FULLSEND_SANDBOX_IMAGE "
                    "override")
            else:
                _warn_provenance("no sandbox image in fullsend's console output or "
                                 "the harness file; sandbox_image is null")

        commit = git_head(self._fullsend_dir)
        if commit is None:
            _warn_provenance(f"{self._fullsend_dir} is not inside a git checkout; "
                             f"agent_harness_commit is null")

        return {
            "fullsend_agent": self._agent,
            "fullsend_version": fullsend_version,
            "openshell_version": openshell_version,
            "sandbox_image": image,
            "sandbox_image_source": source,
            "sandbox_arch": arch,
            "agent_harness_commit": commit,
        }

    def execute(
        self,
        target: Optional[str],
        args: str,
        workspace: Path,
        model: str,
        settings_path: Optional[Path] = None,
        system_prompt: Optional[str] = None,
        max_budget_usd: float = 5.0,
        timeout_s: int = 600,
        extra_env: Optional[dict] = None,
    ) -> RunResult:
        # system_prompt is ignored (the agent definition replaces the system
        # prompt) and max_budget_usd is a hint only (the fullsend harness has
        # its own budget).
        if not target:
            raise ValueError(
                "fullsend runner does not support prompt mode (execution.prompt); "
                "it runs a skill as FULLSEND_TASK='/<skill> <args>' — set "
                "execution.skill")

        if _no_post_script(self._extra_args):
            return RunResult(
                exit_code=-1, stdout="", duration_s=0.0,
                stderr=("fullsend runner: runner.extra_args contains "
                        "--no-post-script, so the project's post-script (which "
                        "copies the agent's outputs into the workspace) would not "
                        "run and no artifacts could be collected; remove it"))

        workspace = workspace.resolve()
        # The dataset is kept out of a workspace when it is staged, for every
        # runner (a ``--agent fullsend`` override and a pipeline step receive
        # the same workspace). A workspace without that record predates the
        # filtering or was not staged by workspace.py: the upload would carry
        # whatever it holds, so it is refused and has to be staged again.
        stale = staged_workspace_error(workspace)
        if stale:
            return RunResult(
                exit_code=-1, stdout="", duration_s=0.0,
                stderr=f"fullsend runner: {stale}")
        original_settings = None
        try:
            try:
                # Sanitise before materialising: a workspace link that resolves
                # to .claude/settings.json (the workspace is an allowed root)
                # is copied as a regular file, and that copy must already be
                # free of the host-only env, harness hooks and directory grants. The
                # sanitiser refuses a symlinked canonical path, so nothing
                # unsanitised is left for the materialisation to copy.
                original_settings = _sanitize_settings(workspace)
                # Links resolving inside this invocation's own workspace (e.g.
                # a relative link in an isolated workspace) are always allowed.
                roots = (None if self._allowed_roots is None
                         else [*self._allowed_roots, workspace])
                materialize_symlinks(workspace, roots, self._protected_paths)
                output_dir = _run_base(workspace)
            except (OSError, ValueError, shutil.Error) as e:
                return RunResult(
                    exit_code=-1, stdout="", stderr=str(e), duration_s=0.0)
            return self._launch(
                target, args, workspace, output_dir, model, timeout_s, extra_env)
        finally:
            # The workspace is shared with later (non-fullsend) pipeline
            # steps, which still need the harness hooks, env and directory
            # grants.
            _restore_settings(workspace, original_settings)

    def prepare(self, extra_env: Optional[dict] = None,
                timeout_s: Optional[float] = None) -> None:
        """Run ``fullsend prepare <agent>`` once, before the cases (#348).

        The same resolved binary, agent, ``--fullsend-dir`` and environment
        the cases start from — the image can depend on ``execution.env`` /
        ``runner.env`` (``FULLSEND_SANDBOX_IMAGE``) and ``before_all`` hook
        ``env`` outputs — so fullsend resolves the image from that starting
        environment and pulls it once, before the first case, instead of
        once per concurrent case or inside the first case's sandbox-create
        window.
        ``before_each`` hook env is *not* part of it (prepare has already
        run by the time per-case hooks execute): environment values that
        affect the image resolution or the registry authentication the pull
        needs belong in ``runner.env`` / ``execution.env`` or a
        ``before_all`` hook, not per case. Of ``runner.extra_args`` only
        the flags prepare supports are forwarded (:func:`_prepare_extra_args`:
        ``--forge``, ``--event-file``, repeatable ``--env-file`` and
        ``--offline``); the runs keep all of them. Relative file paths are
        passed unchanged: prepare resolves them against the harness's
        working directory, a run against its case workspace.

        With a log prefix the call is announced and its outcome reported
        the way a run is (``Preparing: <cmd>``, then ``Prepared (Ns)`` or
        ``Preparation FAILED (exit N) (Ns)``).

        Everything else is :meth:`_run`, the run path's own machinery: the
        same console capture (live, credential-masked forwarding under the
        log prefix), the same process-group teardown on timeout or
        interrupt, and a bounded wait independent of ``execution.timeout``
        (:data:`_PREPARE_TIMEOUT_S`), so a hung preflight cannot eat the
        job.

        A fullsend without a ``prepare`` subcommand (probed with
        ``prepare --help``) is not a failure: a WARNING is printed and the
        cases run unprepared. ``prepare --json`` is run, and a failure whose
        ``error.kind`` is ``sandbox-preflight`` or ``sandbox-cleanup`` (the
        preflight makes one sandbox attempt where every case's run retries)
        is a WARNING too. Any other failure (another ``error.kind``, a
        non-zero exit without that JSON, timeout, launch error) raises
        :class:`FullsendPrepareError`; the caller fails the run before any
        case starts rather than letting every case hit the same broken
        environment.
        """
        env = os.environ.copy()
        env.update(self._env_entries("", extra_env))
        # Popped from env, not just the entries: a FULLSEND_TASK inherited
        # from the caller names some other run's task, and prepare runs no
        # agent. (Each case's own task overwrites it on the run path.)
        env.pop("FULLSEND_TASK", None)
        env.pop(_SENTINEL, None)
        ensure_harness_root(env)
        if not self._has_prepare(env):
            # A fullsend that predates the subcommand is not a failed
            # preparation: the cases still run, each pulling the image itself.
            with _print_lock:
                print(f"  WARNING: {self._binary} has no 'prepare' "
                      "subcommand, so the sandbox image is not prepared "
                      "before the cases and each will pull it "
                      "itself; fullsend-ai/fullsend v0.58.0 or later "
                      "ships 'prepare'", flush=True)
            return
        cmd = [self._binary, "prepare", self._agent,
               "--fullsend-dir", self._fullsend_dir, "--json",
               *_prepare_extra_args(self._extra_args)]
        if self._log_prefix:
            with _print_lock:
                print(f"  {self._log_prefix} | Preparing: {' '.join(cmd)[:120]}",
                      flush=True)
        # cwd is the harness's: a relative --env-file / --event-file resolves
        # against it. _run supplies the run's capture, masking and
        # process-group teardown unchanged.
        returncode, console_out, console_err, duration, note = self._run(
            cmd, Path.cwd(), env,
            _PREPARE_TIMEOUT_S if timeout_s is None else timeout_s)
        if self._log_prefix:
            status = ("Prepared" if returncode == 0
                      else f"Preparation FAILED (exit {returncode})")
            with _print_lock:
                print(f"  {self._log_prefix} | {status} ({duration:.0f}s)",
                      flush=True)
        if returncode == 0:
            return
        # --json prints one pretty-printed object at the end of stdout, on
        # failure too.
        # The harness timeout and a launch error (return code -1, a note)
        # carry none and fail as before.
        info, rest = (_parse_prepare_json(console_out)
                      if returncode > 0 else (None, console_out))
        masks = _prepare_masks(console_out, console_err, env)
        kind = _prepare_json_field(info, "error", "kind") if info else ""
        if kind in _PREPARE_TOLERATED_KINDS:
            # The preflight makes one sandbox attempt; every case's run
            # retries it, so a transient failure must not abort the eval.
            summary = _prepare_error_summary(
                info, masks, sandbox=(kind == "sandbox-cleanup"))
            with _print_lock:
                print(f"  WARNING: fullsend prepare failed ({summary}); "
                      "continuing, each case's run retries sandbox creation",
                      flush=True)
            return
        # The captured console — not only the live stream, which drops
        # arbitrary error lines and may not even be on (no log prefix) —
        # reaches the error, redacted and bounded by
        # _prepare_console_note (GitHub's ::stop-commands:: can disable
        # add-mask, so the harness masks for itself).
        head = (_prepare_error_summary(info, masks)
                if info and kind else "")
        raise FullsendPrepareError(
            (f"{head}\n" if head else "")
            + "fullsend prepare failed"
            + (f"\n{note}" if note else "")
            # The parsed object is dropped from the console only when its
            # head carries it; one without a usable error.kind stays in.
            + _prepare_console_note(rest if head else console_out,
                                    console_err, env))

    def _has_prepare(self, env: dict) -> bool:
        """Whether the binary has a ``prepare`` subcommand. Cobra answers
        ``--help`` before any PreRun hook, so ``prepare --help`` exits 0
        exactly when it exists. A probe that cannot run (launch error,
        timeout) says nothing about the binary's age: assume it has one and
        let the real call report the problem."""
        try:
            proc = subprocess.run(
                [self._binary, "prepare", "--help"], capture_output=True,
                stdin=subprocess.DEVNULL, timeout=_PROBE_TIMEOUT_S, env=env,
                check=False)
        except (OSError, subprocess.TimeoutExpired):
            return True
        return proc.returncode == 0

    def _launch(self, target, args, workspace, output_dir, model, timeout_s,
                extra_env) -> RunResult:
        # fullsend names each run directory itself; remember what is already
        # there so a run that fails before creating one maps nothing.
        known = {d.name for d in output_dir.iterdir()}

        self._warn_subagent_model_unreferenced()

        task = f"/{target} {args or ''}".rstrip()
        entries = self._env_entries(task, extra_env)

        # The variables travel through the inherited process environment, which
        # fullsend reads for its ${VAR} references — no env file, so no dotenv
        # quoting to match and no secrets written to disk.
        cmd = [self._binary, "run", self._agent,
               "--fullsend-dir", self._fullsend_dir,
               "--target-repo", str(workspace)]
        if model:
            cmd += ["--model", model]
        if self._effort:
            cmd += ["--effort", self._effort]
        cmd += ["--output-dir", str(output_dir), *self._extra_args]

        if self._log_prefix:
            with _print_lock:
                print(f"  {self._log_prefix} | Running: {' '.join(cmd)[:120]}",
                      flush=True)

        env = os.environ.copy()
        env.update(entries)
        # The harness's own bootstrap sentinel is per-process: carried into
        # the launcher it would make every skill script skip activation.
        env.pop(_SENTINEL, None)
        # Staged copies of agent_eval have no venv beside them; name the real
        # checkout for _bootstrap (see claude_code._build_env).
        ensure_harness_root(env)
        returncode, console_out, console_err, duration, console_note = self._run(
            cmd, workspace, env, timeout_s)

        if self._log_prefix:
            status = "OK" if returncode == 0 else f"FAIL (exit {returncode})"
            with _print_lock:
                print(f"  {self._log_prefix} | {status} ({duration:.0f}s)", flush=True)

        return self._map_run_dir(
            output_dir, workspace, returncode, console_out, console_err,
            duration, known=known, console_note=console_note)

    # ── Environment ──────────────────────────────────────────────────

    def _warn_subagent_model_unreferenced(self) -> None:
        """models.subagent only reaches the agent through the
        AGENT_EVAL_SUBAGENT_MODEL variable; warn when nothing under the
        .fullsend directory references it."""
        if not self._subagent_model:
            return
        root = Path(self._fullsend_dir)
        try:
            for f in root.rglob("*"):
                if f.is_file() and not f.is_symlink() and f.stat().st_size < 1_000_000:
                    try:
                        if _SUBAGENT_MODEL_VAR in f.read_text(errors="ignore"):
                            return
                    except OSError:
                        continue
        except OSError:
            pass
        with _print_lock:
            print(f"  WARNING: models.subagent is set but nothing under "
                  f"{self._fullsend_dir} references ${_SUBAGENT_MODEL_VAR}; the "
                  f"subagent model will not take effect in the fullsend sandbox "
                  f"(reference it from the agent definition, e.g. as "
                  f"CLAUDE_CODE_SUBAGENT_MODEL)", flush=True)

    def _env_entries(self, task: str, extra_env: Optional[dict]) -> dict:
        """Variables for the fullsend process:
        execution.env, runner.env, hook env (extra_env), then the harness's
        own keys, which always win."""
        entries = {}
        for source in (self._execution_env, self._runner_env):
            for k, v in source.items():
                resolved = resolve_env_value(v)
                if resolved is not None:
                    entries[k] = resolved
        for k, v in (extra_env or {}).items():
            entries[k] = str(v)
        entries["FULLSEND_TASK"] = task
        if self._subagent_model:
            entries[_SUBAGENT_MODEL_VAR] = self._subagent_model
        invalid = [k for k in entries if not _ENV_KEY_RE.match(str(k))]
        for k in invalid:
            with _print_lock:
                print(f"  WARNING: dropping invalid env var name {k!r} from the "
                      f"fullsend environment", flush=True)
            del entries[k]
        return entries

    # ── Process ──────────────────────────────────────────────────────

    def _run(self, cmd, workspace, env, timeout_s):
        start = time.monotonic()
        popen_kwargs = dict(
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # A byte the console cannot decode becomes U+FFFD in the capture
            # instead of raising out of the reader thread (and the case).
            errors="replace",
            cwd=str(workspace),
            env=env,
        )
        if sys.platform != "win32":
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except (OSError, subprocess.SubprocessError) as e:
            return -1, "", "", time.monotonic() - start, str(e)
        # Both pipes are read as they fill (neither can block fullsend) and,
        # with a log prefix, forwarded live — with the values of the
        # credential-named variables of fullsend's environment masked; the
        # readers own the pipes from here on, so the teardown below only reaps.
        secrets = _secret_values(env) if self._log_prefix else ()
        console = _ConsoleCapture(proc, self._log_prefix, secrets=secrets)
        try:
            try:
                # The contract of communicate(timeout): both pipes at EOF and
                # the process exited within the timeout, otherwise
                # TimeoutExpired with the leader still unreaped.
                if not console.join(timeout_s):
                    raise subprocess.TimeoutExpired(cmd, timeout_s)
                proc.wait(timeout=max(0.0, start + timeout_s - time.monotonic()))
            except subprocess.TimeoutExpired:
                # SIGTERM lets fullsend tear its sandbox down; the group is
                # killed only while the leader is still unreaped (see base.py).
                _, hung = terminate_process_group(
                    proc, self._term_grace_s, capture_output=False)
                if not console.join(_PIPE_DRAIN_S):
                    # A descendant outside the group still holds a pipe (what
                    # communicate(timeout) reported as the termination
                    # hanging): the console may be cut short.
                    hung = hung or "Console pipes still open after the group kill"
                # Exit code -1 with a "Timed out" note; the caller still maps
                # whatever the run directory holds (usage, stream, artifacts).
                timeout_note = "\n".join(
                    s for s in (f"Timed out after {timeout_s}s", hung) if s)
                return (-1, console.raw_stdout, console.raw_stderr,
                        time.monotonic() - start, timeout_note)
            except BaseException:
                # fullsend runs in its own session, so the terminal's SIGINT
                # never reaches it: stop the group (and its sandbox) before
                # re-raising, with the same bounded drain as a timeout.
                terminate_process_group(proc, self._term_grace_s, capture_output=False)
                console.join(_PIPE_DRAIN_S)
                raise
        finally:
            # The case is over, however it ended (a Ctrl-C that lands during
            # the timeout teardown included): a reader still up keeps its pipe
            # from filling but forwards and keeps nothing more, so a late
            # write of a descendant outside the group cannot land after this
            # case's status line or under a later case's prefix. A no-op once
            # both pipes reached EOF.
            console.detach()
        return (proc.returncode, console.raw_stdout, console.raw_stderr,
                time.monotonic() - start, "")

    # ── Run directory → RunResult ────────────────────────────────────

    def _map_run_dir(self, output_dir, workspace, exit_code, console_stdout,
                     console_stderr, duration, known=frozenset(),
                     console_note=""):
        run_dir = _newest_run_dir(output_dir, known)
        metrics = _read_json(run_dir / "metrics.json") if run_dir else {}
        iterations = _iterations(run_dir) if run_dir else []

        streams = []
        transcript_sources = []
        transcript_texts = []
        for number, iteration in iterations:
            stream = iteration / "output.jsonl"
            if stream.is_file() and not stream.is_symlink():
                try:
                    text = stream.read_text()
                except OSError:
                    text = ""
                if text:
                    streams.append(text if text.endswith("\n") else text + "\n")
            transcript_sources.append((number, iteration / "transcripts"))
            transcript_texts.extend(
                text for text in (
                    _read_subagent_transcript(path)
                    for path in _subagent_transcript_files(iteration / "transcripts"))
                if text is not None)
        stdout = "".join(streams)
        denials = _telemetry_denials(
            run_dir / "run-telemetry.jsonl") if run_dir else []
        mask_values = set(actions_mask_values_across_streams(
            stdout, console_stdout, console_stderr, *transcript_texts))
        mask_values.update(actions_mask_values_in_data(denials))
        mask_values = tuple(sorted(
            mask_values, key=lambda value: (-len(value), value)))
        console_stderr = "\n".join(
            text for text in (console_note, console_stdout, console_stderr)
            if text)

        with tempfile.TemporaryDirectory(prefix="fullsend-subagents-") as staging:
            # Stage this invocation's transcripts (every iteration) so per-model
            # turns and message ids cover only this run, then add them to the
            # shared workspace dir.
            invocation_subagents = Path(staging)
            for number, source in transcript_sources:
                _copy_subagent_transcripts(
                    source, invocation_subagents, invocation_subagents,
                    conflict_prefix=f"it{number}-", mask_values=mask_values)
            _copy_subagent_transcripts(
                invocation_subagents, workspace / "subagents", workspace,
                mask_values=mask_values)

            # extract_usage describes one invocation (each result event
            # overwrites the last), so read every iteration's stream on its own
            # and sum the iterations.
            (token_usage, cost_usd, num_turns, stream_ids, models_seen,
             per_model_usage, stream_ids_by_model) = _sum_iteration_usage(streams)
            # Transcript-only subagent turns count toward num_turns too (a valid
            # metrics.json num_turns still overrides below).
            subagent_turns = count_subagent_turns(
                invocation_subagents, already_seen=stream_ids)
            if subagent_turns:
                num_turns = (num_turns or 0) + subagent_turns
            per_model_turns = combine_per_model_turns(
                invocation_subagents, stream_ids_by_model)
            message_ids = message_ids_for_run(stream_ids, invocation_subagents)
            generation_ids = generation_ids_for_run(
                extract_generation_ids(stdout.splitlines()), invocation_subagents)

        resolved_model = None
        raw_output = {"run_dir": str(run_dir) if run_dir else None}
        if metrics:
            if _is_number(metrics.get("total_cost_usd")):
                cost_usd = metrics["total_cost_usd"]
            if isinstance(metrics.get("num_turns"), int):
                num_turns = metrics["num_turns"]
            if isinstance(metrics.get("model"), str) and metrics["model"]:
                resolved_model = metrics["model"]
            usage = metrics.get("token_usage")
            if isinstance(usage, dict):
                token_usage = {
                    "input": usage.get("input", 0),
                    "output": usage.get("output", 0),
                    "cache_read": usage.get("cache_read", 0),
                    "cache_create": usage.get(
                        "cache_creation", usage.get("cache_create", 0)),
                }
                raw_output["token_usage"] = usage
            for key in ("tool_calls", "iterations"):
                if key in metrics:
                    raw_output[key] = metrics[key]
        if run_dir is not None:
            raw_output["security_files"] = _count_files(run_dir / "security")

        denials = redact_actions_masks_in_data(denials, mask_values)
        stdout = redact_actions_masks(stdout, mask_values)
        console_stderr = redact_actions_masks(console_stderr, mask_values)

        return RunResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=console_stderr,
            duration_s=duration,
            token_usage=token_usage,
            cost_usd=cost_usd,
            num_turns=num_turns,
            resolved_model=resolved_model,
            models_used=sorted(models_seen) if models_seen else None,
            per_model_usage=per_model_usage,
            per_model_turns=per_model_turns,
            permission_denials=denials,
            raw_output=raw_output,
            message_ids=message_ids,
            generation_ids=generation_ids,
        )


# ── Console capture and live streaming ───────────────────────────────

class _ConsoleCapture:
    """fullsend's stdout and stderr, read concurrently.

    One daemon thread per pipe keeps every line — the text is what
    ``communicate`` would have returned: universal newlines, in order — and,
    given a log prefix, prints the lines :class:`_ConsoleFilter` selects under
    ``  <prefix> | `` as they arrive. Credential-named environment variables
    and same-pipe Actions mask declarations are masked before printing; a
    declaration on the other pipe is only a best-effort mask for a line already
    queued to print. Persistence always applies the complete cross-stream,
    transcript, and denial union.
    Reading both pipes at once is what keeps
    fullsend from blocking on a full one; the threads are daemons so a
    descendant that inherited a pipe and outlives fullsend cannot hang the
    harness (:meth:`join` is bounded, and what was read by then is kept).
    Once the run is over, :meth:`detach` ends the forwarding and the keeping;
    a reader still blocked on such a pipe goes on emptying it (a blocked read
    cannot be interrupted) and closes it at EOF. It reads in pieces of at
    most :data:`_MAX_PIPE_READ_CHARS` characters, so a descendant writing a
    line that never ends keeps nothing after detach: each piece is dropped as
    it arrives."""

    def __init__(self, proc: subprocess.Popen, log_prefix: Optional[str] = None,
                 secrets=()):
        self._lines: dict = {"stdout": [], "stderr": []}
        self._threads: list = []
        self._state_lock = threading.Lock()
        # Written under _state_lock by detach(); read before a live print.
        self._detached = False
        self._stop_forwarding = False
        self._forward_alive = bool(log_prefix)
        self._mask_values = set()
        self._mask_values_lock = threading.Lock()
        self._forward_queue = queue.Queue()
        if log_prefix:  # printed on every forwarded line: no workflow command
            log_prefix = _neutralise_commands(log_prefix)
        self._log_prefix = log_prefix
        self._secrets = secrets
        for name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr)):
            if stream is None:
                continue
            thread = threading.Thread(
                target=self._pump, args=(name, stream, log_prefix, secrets),
                name=f"fullsend-{name}", daemon=True)
            thread.start()
            self._threads.append(thread)
        if log_prefix:
            thread = threading.Thread(
                target=self._forward, name="fullsend-console", daemon=True)
            thread.start()
            self._threads.append(thread)

    def _pump(self, name: str, stream, log_prefix: Optional[str],
              secrets=()) -> None:
        lines = self._lines[name]
        collector = ActionsMaskCollector()
        select = _ConsoleFilter(secrets) if log_prefix else None
        mid_line = False
        pending_mask_line = ""
        try:
            while (line := stream.readline(_MAX_PIPE_READ_CHARS)):
                continued, mid_line = mid_line, not line.endswith("\n")
                with self._state_lock:
                    if self._detached:
                        continue
                    lines.append(line)
                if not line.endswith("\n"):
                    pending_mask_line += line
                    if select is not None and not continued:
                        shown = select.select(
                            line, mask_values=self._current_mask_values(),
                            present=False)
                        if shown is not None:
                            self._enqueue_forward(shown)
                    continue
                new_values = collector.observe_line(pending_mask_line + line)
                pending_mask_line = ""
                if new_values:
                    with self._mask_values_lock:
                        self._mask_values.update(new_values)
                if select is None or continued:
                    continue
                shown = select.select(
                    line, mask_values=self._current_mask_values(),
                    present=False)
                if shown is None:
                    continue
                self._enqueue_forward(shown)
        except (OSError, ValueError):
            pass  # the pipe closed under the reader: keep what was read
        finally:
            if pending_mask_line:
                new_values = ()
                with self._state_lock:
                    if not self._detached:
                        new_values = collector.observe_line(pending_mask_line)
                with self._mask_values_lock:
                    self._mask_values.update(new_values)
            try:
                stream.close()  # at EOF, or closed under the reader
            except OSError:
                pass

    def _enqueue_forward(self, text: str) -> None:
        with self._state_lock:
            if self._detached or not self._forward_alive:
                return
            self._forward_queue.put(text)

    def join(self, timeout_s: float) -> bool:
        """Wait up to ``timeout_s`` for both pipes to reach EOF; ``False``
        when one is still open."""
        deadline = time.monotonic() + max(0.0, timeout_s)
        for thread in self._threads:
            if thread.name == "fullsend-console":
                continue
            thread.join(max(0.0, deadline - time.monotonic()))
        return not any(thread.is_alive() for thread in self._threads
                       if thread.name != "fullsend-console")

    def detach(self) -> None:
        """End the keeping and forwarding of lines.

        On a normal return, the forwarding thread has drained its finite queue,
        so a forwarded line in flight has landed before this returns and none
        lands after it — the caller's status line, printed under the print lock,
        is the case's last. An interrupt sets a stop flag first, so the backlog
        does not keep printing after the exception. A reader still blocked on a
        pipe (a descendant outside the killed group holds it)
        goes on emptying the pipe, keeping nothing, and closes it at EOF;
        what was read before is what :attr:`stdout`/:attr:`stderr` return.
        Idempotent."""
        with self._state_lock:
            if self._detached:
                return
            self._detached = True
            self._forward_queue.put(None)
        try:
            for thread in self._threads:
                if thread.name == "fullsend-console":
                    thread.join()
        except BaseException:
            with self._state_lock:
                self._stop_forwarding = True
                self._forward_queue.put(None)
            raise

    def _forward(self) -> None:
        first = True
        forwarding = True
        try:
            while forwarding:
                text = self._forward_queue.get()
                if text is None:
                    break
                try:
                    if first:
                        first = False
                        time.sleep(_LIVE_MASK_SETTLE_S)
                    secrets = tuple(sorted(
                        set(self._secrets) | set(self._current_mask_values()),
                        key=lambda value: (-len(value), value)))
                    shown = _present(text, secrets)
                    with _print_lock:
                        with self._state_lock:
                            if self._stop_forwarding:
                                forwarding = False
                                break
                        print(f"  {self._log_prefix} | {shown}", flush=True)
                except (OSError, ValueError):
                    forwarding = False
        finally:
            with self._state_lock:
                self._forward_alive = False
            while True:
                try:
                    self._forward_queue.get_nowait()
                except queue.Empty:
                    break

    def _current_mask_values(self) -> tuple:
        with self._mask_values_lock:
            values = tuple(self._mask_values)
        return tuple(sorted(values, key=lambda value: (-len(value), value)))


    @property
    def raw_stdout(self) -> str:
        return self._raw_streams()[0]

    @property
    def raw_stderr(self) -> str:
        return self._raw_streams()[1]

    def _raw_streams(self) -> tuple:
        with self._state_lock:
            return ("".join(self._lines["stdout"]),
                    "".join(self._lines["stderr"]))

class _ConsoleFilter:
    """Picks the console lines worth forwarding live.

    Forwarded: section lines (``→ …``, the ``⚡`` banner), step lines (``•``,
    ``✓``, ``✗``, ``!``) except the per-finding ``! Sanitized […]`` ones, the
    detail lines indented under a section or step (the plan block after
    ``Harness loaded``, the ``→ Results`` block, an extracted path), the agent
    activity lines (``💬`` text, ``⚙`` tool call, ``⏳`` heartbeat), plain
    lines starting with Error/Warning/fatal and Claude Code's ``Ignoring N
    permissions.allow entries`` line. Dropped: everything else — the
    assistant's thinking (``🧠``) and the multi-line text after a ``💬``/``🧠``
    line, the pre/post-script output, the sandbox's own chatter. A line is
    matched, and forwarded, with its terminal control and the Unicode bidi
    and zero-width characters stripped (:data:`_CONTROL_RE`); a forwarded
    line is then rendered by :func:`_present` (a ``⚙`` line without its raw
    argument, ``secrets`` masked, cut, credentials redacted). One instance
    per pipe: the only state is whether a detail block is open."""

    def __init__(self, secrets=()):
        self._in_block = False
        self._secrets = tuple(secrets)

    def select(self, line: str, mask_values=(), present=True) -> Optional[str]:
        text = _CONTROL_RE.sub("", line).rstrip()
        if not text.strip():
            self._in_block = False
            return None
        if not self._picks(text):
            return None
        if not present:
            return text
        secrets = tuple(sorted(
            set(self._secrets) | set(mask_values),
            key=lambda value: (-len(value), value)))
        return _present(text, secrets)

    def _picks(self, text: str) -> bool:
        if _SECTION_LINE_RE.match(text) or (
                _STEP_LINE_RE.match(text) and not _SANITIZED_LINE_RE.match(text)):
            self._in_block = True
            return True
        if _ACTIVITY_LINE_RE.match(text):
            # Its continuation lines are the assistant's prose, not details.
            self._in_block = False
            return True
        if self._in_block and text.startswith(_DETAIL_INDENT):
            return True
        self._in_block = False
        return bool(_ALERT_LINE_RE.match(text))


_WORKFLOW_COMMAND_RE = re.compile(r":(?=:)")
_ENCODED_NEWLINE_RE = re.compile(r"%0[ad]", re.IGNORECASE)


def _neutralise_commands(text: str) -> str:
    """``text`` that cannot carry a GitHub Actions workflow command, as
    fullsend's own console does (``sanitizeStreamText``): ``::`` is written
    ``: :`` and an encoded line break (``%0A``, ``%0D``, any case) is a
    blank."""
    return _ENCODED_NEWLINE_RE.sub(" ", _WORKFLOW_COMMAND_RE.sub(": ", text))


def _present(text: str, secrets=(), max_chars: int = _MAX_STREAM_LINE_CHARS) -> str:
    """A console line as forwarded. A ``⚙`` line is rendered without its raw
    argument first (:func:`_render_tool_call`); ``secrets`` (the values of
    the credential-named environment variables and of the Actions
    ``::add-mask::`` declarations, merged and sorted longest first) are
    masked wherever they appear; the line is cut at ``max_chars``
    (:data:`_MAX_STREAM_LINE_CHARS` for the live stream)
    and then, cut, redacted (:func:`_redact`) — in that order, so the
    redaction's cost is bounded by the cut, as a ``Bash`` program name read
    from the cut command is. The cut cannot expose anything:
    a bare value cut short is still the rest of its word, a quoted one cut
    short runs to the end of the line, and a userinfo cut before its ``@``
    is taken for one. A line the redaction lengthened is cut again."""
    if _TOOL_MARKER_RE.match(text):
        text = _render_tool_call(text)
    for value in secrets:
        text = text.replace(value, "***")
    cut = len(text) > max_chars
    if cut:
        text = text[:max_chars - 1]
    text = _neutralise_commands(_redact(text, cut=cut))
    if cut or len(text) > max_chars:
        text = text[:max_chars - 1] + "…"
    return text


def _render_tool_call(text: str) -> str:
    """A ``⚙`` line without its raw argument (see :data:`_TOOL_LINE_RE`)."""
    m = _TOOL_LINE_RE.match(text)
    if m is None:  # a shape fullsend does not print: the marker alone
        return _TOOL_MARKER_RE.match(text).group(0)
    lead, tool, argument = m.groups()
    if tool is None:
        return lead
    if tool in _FILE_TOOLS:
        return f"{lead} {tool}: {argument}" if argument else f"{lead} {tool}"
    # From the cut command: the first word of a command displayed whole is
    # the same, and the shell scan — a per-character lexer, far slower than
    # the regex paths — is bounded by the cut like the redaction. A word the
    # cut splits is cut again below; one split inside a quote is no program.
    program = (_program_name(argument[:_MAX_STREAM_LINE_CHARS])
               if tool == "Bash" and argument else None)
    return f"{lead} {tool}: {program}" if program else f"{lead} {tool}"


def _program_name(command: str) -> Optional[str]:
    """The program a shell command line starts with: its first word after
    any leading NAME=value assignments, when that word is a plain program
    name (letters, digits, ``_ . + ~ / -``). ``None`` for an unterminated
    quote before it (the command was cut) or a word that is not one (an
    option, a subshell, a variable)."""
    lex = shlex.shlex(command, posix=True)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        for word in lex:
            if _SHELL_ASSIGNMENT_RE.match(word):
                continue
            return word if _PROGRAM_NAME_RE.fullmatch(word) else None
    except ValueError:  # no closing quotation, no escaped character
        return None
    return None


def _secret_values(env) -> tuple:
    """The values to mask in a forwarded line: those of the variables of
    ``env`` (the environment fullsend runs with — the process environment
    with execution.env, runner.env and the hook env over it) whose name names
    a credential (:func:`_sensitive_env_name`: the key rule, or
    ``auth``/``oauth`` as a word of the name — DOCKER_AUTH_CONFIG's ``auth``
    field is none of the key rule's words) and whose value, each line of a
    multi-line one on its own, is :data:`_MIN_MASKED_VALUE_CHARS` or longer;
    longest first, so a value another is a prefix of is masked whole. They
    are never printed."""
    values = set()
    for name, value in (env or {}).items():
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        if not _sensitive_env_name(name):
            continue
        for part in value.splitlines():
            part = part.strip()
            if len(part) >= _MIN_MASKED_VALUE_CHARS:
                values.add(part)
    return tuple(sorted(values, key=lambda value: (-len(value), value)))


def _sensitive_key(name: str) -> bool:
    return _SECRET_KEY_RE.search(name.lower()) is not None


def _sensitive_env_name(name: str) -> bool:
    lowered = name.lower()
    return (_SECRET_KEY_RE.search(lowered) is not None
            or _ENV_AUTH_NAME_RE.search(lowered) is not None)


def _redact(text: str, cut: bool = False) -> str:
    """Pattern-based redaction of a forwarded line (``cut``: the line was
    clipped, so its end may be a cut rather than a terminator): URL userinfo
    and ``Authorization`` values, then the keyed forms — ``KEY=value``,
    ``--flag value``, ``key: value`` — whose key names a credential. Each
    keyed form is found with one forward scan; its value is consumed whole
    (:func:`_shell_word_span`, :data:`_FIELD_VALUE_RE`), the key kept and the
    value shown as ``***``."""
    userinfo_re = _URL_USERINFO_CUT_RE if cut else _URL_USERINFO_RE
    text = userinfo_re.sub(r"\1***\2", text)
    text = _redact_authorization(text)
    text = _BEARER_RE.sub(r"\1***", text)
    text = _redact_keyed(text, _ASSIGNMENT_KEY_RE, _assignment_value_end)
    text = _redact_keyed(text, _FLAG_KEY_RE, _shell_word_end)
    return _redact_keyed(text, _FIELD_KEY_RE, _field_value_end)


def _redact_authorization(text: str) -> str:
    """``text`` with the credentials of every ``Authorization`` value shown as
    ``***`` (the forms: the comment above :data:`_AUTH_LEAD_RE`). One forward
    scan: the search resumes after the credentials, or after the name when
    the value has none."""
    out, kept, pos = [], 0, 0
    while (m := _AUTH_LEAD_RE.search(text, pos)) is not None:
        pos = m.end()
        span = _authorization_credentials(
            text, m.end(), m.group("nq") is not None, m.group("eq"))
        if span is None:
            continue
        out.append(text[kept:span[0]])
        out.append("***")
        kept = pos = span[1]
    out.append(text[kept:])
    return "".join(out)


def _authorization_credentials(text: str, i: int, quoted_name: bool, quote):
    """The ``(start, end)`` of the credentials of the ``Authorization`` value
    that begins at ``i`` — ``quote`` the quote the header opened in, if any —
    or ``None`` when there are none to hide."""
    n = len(text)
    if quote is None:
        j = i
        while j < n and j < i + 2 and text[j] in "bBrRuUfF":
            j += 1  # a bytes, raw, unicode or f-string literal's prefix
        if j < n and text[j] in "\"'":
            quote, i = text[j], j + 1
    if quote is not None:
        # A quoted value, or the value of a header that opened a quoted
        # word: through the closing quote, past a scheme the rule knows; a
        # string holding the scheme alone is concatenated with its credential.
        end = (_double_quote_close(text, i) if quote == '"'
               else _QUOTED_BODY_RE[quote].match(text, i).end(1))
        body = text[i:end].strip()
        if not body or " " not in body and "\t" not in body:
            # The scheme alone, or nothing: the credential is concatenated
            # after the closing quote, failing which the word itself hides.
            concatenated = _concatenated_credential(text, end)
            if concatenated is not None:
                if body and body.lower() not in _KNOWN_SCHEMES:
                    return i, concatenated[1]  # a raw token split in two: both halves
                return concatenated
            return (i, end) if end > i else None
        scheme = _AUTH_SCHEME_RE.match(text, i, end)
        if scheme is not None and scheme.group("scheme").lower() in _KNOWN_SCHEMES:
            i = scheme.end()
        # A string continued by another literal, adjacent or after a "+"
        # ('Basic firsthalf' + 'secondhalf'): the credential is the whole.
        if end < len(text) and text[end] == quote:
            j = end + 1
            while (more := _FIELD_CONTINUATION_RE.match(text, j)) is not None:
                j = more.end()
            if j > end + 1:
                end = j
        return (i, end) if end > i else None
    scheme = _AUTH_SCHEME_RE.match(text, i)
    name = scheme.group("scheme").lower() if scheme is not None else None
    if name in _KNOWN_SCHEMES:
        start = scheme.end()
        if name in _PARAM_SCHEMES:
            params = _AUTH_PARAMS_RE.match(text, start)
        elif _AUTH_TIGHT_NAME_RE.match(text, start) is not None:
            params = _AUTH_TIGHT_PARAMS_RE.match(text, start)
        else:
            params = None
        if params is not None:
            if params.end() > start:
                end = params.end()
                if end == n or text[end] in " \t,;)}].!?\\":
                    return start, end
                if name in _PARAM_SCHEMES:  # a list that does not parse: whole
                    return _trimmed(text, start, _bare_value_end(text, start, loose=True))
        dollar = text[start] == "$" and start + 1 < n and text[start + 1] in "\"'"
        if dollar or text[start] in "\"'":  # a quoted credential, hidden with its quotes
            q = start + 1 if dollar else start
            end = (_double_quoted_end(text, q + 1) if text[q] == '"'
                   else _QUOTED_TAIL_RE[text[q]].match(text, q + 1).end())
            while (more := _FIELD_CONTINUATION_RE.match(text, end)) is not None:
                end = more.end()  # and the literals concatenated after it
            return start, end
        if text[start] == "\x60" or text.startswith(("$(", "${"), start):
            # A substitution is one operand, blanks inside it included, and
            # the literals concatenated after it go with it.
            span = _operand(text, start)
            end = span[1]
            while (more := _FIELD_CONTINUATION_RE.match(text, end)) is not None:
                end = more.end()
            return start, end
        if text[start] in _AUTH_OPENERS:
            return _bracketed(text, start)
        if _AUTH_WORD_RE.match(text, start) is None:
            return None
        # One shell word: a quoted segment, a substitution or a bare run glued
        # to the word is part of it (first"second third", prefix$(cmd)). A
        # stray quote ending the value before a structured field
        # (abc", "password": "x") is left as terminator (_stray_quote).
        end = _shell_word_span(text, start, auth=True)
        bare_tail = text[end - 1] not in "\"'\x60)}"
        while bare_tail and end > start + 1 and text[end - 1] in ".!?":
            end -= 1  # a sentence's punctuation, which no token ends with
        return start, end
    if i < n and text[i] in _AUTH_OPENERS:
        return _bracketed(text, i)
    return _trimmed(text, i, _bare_value_end(text, i))


def _concatenated_credential(text: str, end: int):
    """The operand concatenated after the quote closing at ``end`` — glued to
    it, or after a ``+`` — the credential of a string that holds the scheme
    alone; a quoted scheme alone as that operand chains once more
    (``'Authorization: ' + 'Basic ' + ***``). ``None`` when the quote is not
    closed or nothing is concatenated."""
    n = len(text)
    if end >= n:
        return None
    shell_quote = text[end]
    j = end + 1
    for _ in range(3):
        k = j
        while k < n and text[k] in " \t":
            k += 1
        if k < n and text[k] == "+":
            k += 1
            while k < n and text[k] in " \t":
                k += 1
        elif k != j:
            return None  # a blank and no "+": nothing concatenated
        span = _operand(text, k, shell_quote)
        if span is None:
            return None
        first, last = text[span[0]], text[span[1] - 1]
        if first in "\"'" and last == first and span[1] - span[0] > 1 and (
                text[span[0] + 1:span[1] - 1].strip().lower() in _KNOWN_SCHEMES):
            j = span[1]
            continue
        return span[0], _concatenation_end(text, span[1], _quoted_operand(text, span))
    return None


def _quoted_operand(text: str, span) -> bool:
    """Whether the operand at ``span`` is a quoted string (``$'…'`` too)."""
    first = text[span[0]]
    return first in "\"'" or (
        first == "$" and span[1] - span[0] > 1 and text[span[0] + 1] in "\"'")


def _concatenation_end(text: str, end: int, quoted: bool) -> int:
    """Where the chain of operands concatenated after the one that ends at
    ``end`` stops: ``+`` operands of any kind (``+ encode(x) + '…'``), and,
    after a quoted operand, the literals and bare runs glued to it. A bare
    operand is not continued by a glued literal — that quote is the shell's
    own (curl -H '…Basic '<b64>' -H '…')."""
    n = len(text)
    while True:
        if quoted and (more := _FIELD_CONTINUATION_RE.match(text, end)) is not None:
            end = more.end()
            continue
        k = end
        while k < n and text[k] in " \t":
            k += 1
        if k >= n or text[k] != "+":
            return end
        k += 1
        while k < n and text[k] in " \t":
            k += 1
        span = _operand(text, k)
        if span is None:
            return end
        end, quoted = span[1], _quoted_operand(text, span)


def _operand(text: str, i: int, shell_quote: str = ""):
    """The span of the operand at ``i``: a quoted string, a ``$(…)``, ``${…}``
    or backquoted substitution, a bracketed group or one shell word (quoted
    segments and substitutions glued to it included, bar the ``shell_quote``
    the header was quoted with); ``None`` at a delimiter or the end of the
    line."""
    n = len(text)
    if i >= n:
        return None
    c = text[i]
    if c in "\"'":
        return i, (_double_quoted_end(text, i + 1) if c == '"'
                   else _QUOTED_TAIL_RE[c].match(text, i + 1).end())
    if c == "$" and i + 1 < n and text[i + 1] in "\"'":
        return i, (_double_quoted_end(text, i + 2) if text[i + 1] == '"'
                   else _QUOTED_TAIL_RE["'"].match(text, i + 2).end())
    if c == "`":
        return i, _BACKTICK_TAIL_RE.match(text, i + 1).end()
    if c == "$" and i + 1 < n and text[i + 1] in "({":
        return i, min(n, _group_end(text, i + 1) + 1)
    if c in _AUTH_OPENERS:
        return i, min(n, _group_end(text, i) + 1)
    if _AUTH_WORD_RE.match(text, i) is None:
        return None
    end = _shell_word_span(text, i, auth=True, shell_quote=shell_quote)
    if end < n and text[end] == "(":
        # A call expression (``btoa('…')``): the word and its arguments.
        return i, min(n, _group_end(text, end) + 1)
    return i, end


def _group_end(text: str, i: int) -> int:
    """The index of the bracket closing the one opened at ``i``; the end of
    the line when none does.

    One linear scan with a stack of the expected closers, so a closer of
    another type does not end a group. A single-quoted string or a backtick
    one (a backslash escape honoured inside it) is skipped whole — a bracket
    inside one is data, ``["a]SECRET"]`` — and so is a backslash escape
    outside; a double-quoted string is walked as the shell reads it, a
    ``$(…)`` or ``${…}`` inside it a group of its own with quotes of its own
    (:func:`_scan_closer`); a string never closed runs to the end of the
    line, and with it the group, so no fragment of the value gets through."""
    return _scan_closer(text, i, [])


def _double_quote_close(text: str, i: int) -> int:
    """The index of the ``"`` closing the double-quoted string whose body
    starts at ``i`` (just after the opening quote); the end of the line when
    none does. The body is read as the shell does: a backslash escape is
    passed, and a ``$(…)``, ``${…}`` or backtick substitution is one part
    whose quotes — ``"$(echo "$(echo ")" "x")")"`` — are its own."""
    return _scan_closer(text, i, ['"'])


def _double_quoted_end(text: str, i: int) -> int:
    """Where the double-quoted string whose body starts at ``i`` ends: just
    past its closing ``"``, the end of the line when it is never closed."""
    return min(len(text), _double_quote_close(text, i) + 1)


def _scan_closer(text: str, i: int, stack: list) -> int:
    """Scan from ``i`` with ``stack`` of the contexts open there — the closer
    each bracket expects, ``"`` for a double-quoted string — and return the
    index of the character that closes the last of them, the end of the line
    when it never closes.

    One iterative scan (no recursion, however deep the nesting), every
    character consumed once: linear. Inside a double-quoted string only an
    escape, a closing quote, a ``$(``/``${`` group and a backtick segment
    are special; elsewhere a ``"`` opens a string, a ``'`` or backtick
    segment is skipped whole and a bracket opens a group."""
    n = len(text)
    j = i
    while j < n:
        c = text[j]
        if c == "\\":
            j += 2
        elif stack and stack[-1] == '"':
            if c == '"':
                stack.pop()
                if not stack:
                    return j
                j += 1
            elif c == "$" and text.startswith(("(", "{"), j + 1):
                stack.append(_AUTH_OPENERS[text[j + 1]])
                j += 2
            elif c == "\x60":
                j = _BACKTICK_TAIL_RE.match(text, j + 1).end()
            else:
                j += 1
        elif c == '"':
            stack.append('"')
            j += 1
        elif c == "'":
            j = _QUOTED_TAIL_RE["'"].match(text, j + 1).end()
        elif c == "\x60":
            j = _BACKTICK_TAIL_RE.match(text, j + 1).end()
        else:
            if c in _AUTH_OPENERS:
                stack.append(_AUTH_OPENERS[c])
            elif stack and c == stack[-1]:
                stack.pop()
                if not stack:
                    return j
            j += 1
    return n


def _bracketed(text: str, i: int):
    """The inside of the bracketed value at ``i``, both brackets kept; an
    empty pair opens a value that runs on (``[]string{…}``)."""
    end = _group_end(text, i)
    if end > i + 1:
        return i + 1, end
    return _trimmed(text, i, _bare_value_end(text, i))


def _bare_value_end(text: str, i: int, loose: bool = False) -> int:
    """Where a bare value of no known scheme ends: at a delimiter or a
    closing bracket at depth 0, or at a quote glued to a word — a bracketed
    part, a quoted word and a ``name="value"`` whose closing quote ends a
    word (any, when ``loose``) are passed whole, a ``,`` or ``;`` that
    another ``name=value`` follows too — or at the end of the line. A
    ``name=`` whose quoted value ends the scan is left to the assignment
    rule."""
    j, n = i, len(text)
    while j < n:
        c = text[j]
        if c in _AUTH_OPENERS:
            j = _group_end(text, j) + 1
        elif c in "\"'":
            before = text[j - 1] if j > i else ""
            closed = _QUOTED_TAIL_RE[c].match(text, j + 1).end()
            if before in " \t":
                j = closed
            elif before == "=" and (loose or closed >= n or text[closed - 1] != c
                                    or not (text[closed].isalnum() or text[closed] == "_")):
                j = closed
            elif before == "=":
                k = j - 1
                while k > i and (text[k - 1].isalnum() or text[k - 1] in "_-"):
                    k -= 1
                return k
            elif _stray_quote(text, j):
                break
            else:
                # A quote glued to a word is a quoted part of the same shell
                # word (ab"cd ef"), a bare run glued after it too.
                j = _shell_word_span(text, j, auth=True)
        elif c in _AUTH_CLOSERS:
            break
        elif c in ",;":
            k = j + 1
            while k < n and text[k] in " \t":
                k += 1
            if _AUTH_PARAM_NAME_RE.match(text, k) is None:
                break
            j = k
        else:
            j += 1
    return min(j, n)


def _trimmed(text: str, start: int, end: int):
    """``(start, end)`` less the trailing blanks, ``None`` when nothing is
    left."""
    while end > start and text[end - 1].isspace():
        end -= 1
    return (start, end) if end > start else None


def _redact_keyed(text: str, key_re, value_end) -> str:
    """``text`` with the value after every credential-named ``key_re`` match
    replaced by ``***``; ``value_end(text, match)`` is where that value ends
    (``None`` when there is none). The scan resumes after a redacted value,
    and right after the key of any other match, so an assignment inside a
    non-credential value is still found."""
    out, kept, pos = [], 0, 0
    while (m := key_re.search(text, pos)) is not None:
        end = value_end(text, m) if _sensitive_key(m.group("key")) else None
        if end is None or end <= m.end():
            pos = m.end()
            continue
        out.append(text[kept:m.end()])
        out.append("***")
        kept = pos = end
    out.append(text[kept:])
    return "".join(out)


def _assignment_value_end(text: str, m) -> Optional[int]:
    start = m.end()
    opener = text[m.start() - 1] if m.start() else ""
    if opener in _QUOTED_TAIL_RE:
        # ``"api_key=ab cd"``: the quoted word the assignment opened inside
        # ends the value, with any concatenated part after it.
        start = _QUOTED_TAIL_RE[opener].match(text, start).end()
        return _shell_word_span(text, start)
    end = _shell_word_span(text, start)
    return end if end > start else None


def _shell_word_end(text: str, m) -> Optional[int]:
    end = _shell_word_span(text, m.end())
    return end if end > m.end() else None


def _shell_word_span(text: str, i: int, auth: bool = False,
                     shell_quote: str = "") -> int:
    """Where the shell word starting at ``i`` ends (``i`` when none starts
    there).

    The value of an assignment or a flag is one shell word: unquoted runs,
    backslash escapes (a blank included) and quoted parts in any order, up to
    an unescaped blank outside quotes and groups — TOKEN=ab"c d" and
    TOKEN=abc\\ def are one value each. A quote or a group never closed (the
    120-rune cut fullsend applies to a displayed command, or the forwarded
    line's own cut, landed inside it) runs to the end of the line, a trailing
    lone backslash included, so no fragment of the value gets through. An
    assignment that opens inside a quoted word ("api_key=ab cd") runs to that
    word's closing quote first (:func:`_assignment_value_end`).

    A ``$(…)`` substitution, a ``${…}`` expansion and a backtick substitution
    are one part of the word, blanks inside included, whether bare or inside
    a double-quoted segment (TOKEN=$(printf '%s' x) and
    TOKEN="$(printf "%s" "a b")" are one value each). A substitution is
    skipped with :func:`_group_end`, any depth deep, its quoted strings
    opaque, so a quoted ``)`` or ``}`` (TOKEN=$(printf ')' 'a b')) does not
    close it; a double-quoted segment is walked with
    :func:`_double_quote_close`, so the quotes of a substitution inside it
    (TOKEN="$(echo "$(echo ")" "x")")") are its own. A single-quoted segment
    is skipped whole, to its closing quote (a backslash-escaped one passed,
    as the other quote scanners do).

    ``auth`` reads a credential operand of an ``Authorization`` value: a
    bare run ends at a delimiter or bracket (``,`` ``;`` ``(`` ``)`` ``[``
    ``]`` ``{`` ``}``) or a backslash, none of which a token holds, and a
    quoted segment glued to the word joins it unless it is a stray quote
    (:func:`_stray_quote`) or the ``shell_quote`` the header itself was
    quoted with, which is the shell's own quote of the next argument.

    One forward scan, every part consumed once: linear."""
    n = len(text)
    j = i
    while j < n:
        c = text[j]
        if c in "\"'":
            if auth and j > i and (c == shell_quote or _stray_quote(text, j)):
                break
            if c == "'":
                j = _QUOTED_TAIL_RE["'"].match(text, j + 1).end()
            else:
                j = _double_quoted_end(text, j + 1)
        elif c == "$" and text.startswith(("(", "{"), j + 1):
            j = _group_end(text, j + 1) + 1
        elif c == "\x60":
            j = _BACKTICK_TAIL_RE.match(text, j + 1).end()
        elif auth and c in _AUTH_BARE_STOPS:
            break
        elif c == "\\":
            j += 2
        elif c.isspace():
            break
        else:
            j += 1  # a bare run: up to the next blank, quote, backslash or $
    return min(j, n)


def _stray_quote(text: str, j: int) -> bool:
    """Whether the quote at ``j``, glued to the word before it, is a stray
    one that ends the credential rather than a quoted part of it: a closed
    segment holding blanks and delimiters alone right before a word
    character (the ``", "`` of ``abc", "password": "x"``), or holding a bare
    key right before a ``:`` (the ``"password"`` of ``x"password":"z"``)."""
    n = len(text)
    q = text[j]
    close = (_double_quoted_end(text, j + 1) if q == '"'
             else _QUOTED_TAIL_RE[q].match(text, j + 1).end())
    if close - 1 <= j or text[close - 1] != q or close >= n:
        return False
    body = text[j + 1:close - 1]
    after = text[close]
    if after.isalnum() or after == "_":
        return _DELIMITER_BODY_RE.match(body) is not None
    return after == ":" and _KEY_BODY_RE.match(body) is not None


def _field_value_end(text: str, m) -> Optional[int]:
    if m.end() < len(text) and text[m.end()] in "[({":
        # A collection value: through the closing bracket, nesting honoured.
        return min(len(text), _group_end(text, m.end()) + 1)
    value = _FIELD_VALUE_RE.match(text, m.end())
    if value is None:
        return None
    end = value.end()
    if _LITERAL_START_RE.match(text, m.end()) is not None:
        while (more := _FIELD_CONTINUATION_RE.match(text, end)) is not None:
            end = more.end()
    return end


# ── Helpers ──────────────────────────────────────────────────────────

_TOKEN_KEYS = ("input", "output", "cache_read", "cache_create")


def _add_tokens(total: Optional[dict], part: Optional[dict]) -> Optional[dict]:
    if not part:
        return total
    total = total or dict.fromkeys(_TOKEN_KEYS, 0)
    for key in _TOKEN_KEYS:
        total[key] += part.get(key) or 0
    return total


def _sum_iteration_usage(streams: list) -> tuple:
    """:func:`extract_usage` over each iteration's stream, summed.

    Returns the same tuple shape as ``extract_usage``. Token totals, cost and
    the per-model breakdown add up across iterations; a partly finished
    iteration (no ``result`` event) still contributes the tokens of its
    assistant events. Message ids, models and per-model ids are unions, so
    turn counting and subagent-transcript deduplication span the whole
    invocation."""
    token_usage = None
    cost_usd = None
    per_model_usage = None
    stream_ids = set()
    models_seen = set()
    ids_by_model = {}
    for text in streams:
        (tokens, cost, _turns, ids, models, per_model,
         by_model) = extract_usage(text.splitlines())
        token_usage = _add_tokens(token_usage, tokens)
        if cost is not None:
            cost_usd = (cost_usd or 0) + cost
        if per_model:
            per_model_usage = per_model_usage or {}
            for model, stats in per_model.items():
                merged = per_model_usage.setdefault(
                    model, {**dict.fromkeys(_TOKEN_KEYS, 0), "cost_usd": None})
                _add_tokens(merged, stats)
                if stats.get("cost_usd") is not None:
                    merged["cost_usd"] = (merged["cost_usd"] or 0) + stats["cost_usd"]
        stream_ids |= ids
        models_seen |= models
        for model, model_ids in (by_model or {}).items():
            ids_by_model.setdefault(model, set()).update(model_ids)
    return (token_usage, cost_usd, len(stream_ids) or None, stream_ids,
            models_seen, per_model_usage, ids_by_model or None)


_FALSE_SPELLINGS = frozenset({"false", "0", "no", "off", "n", "f"})


def _no_post_script(extra_args) -> bool:
    """Whether ``runner.extra_args`` asks fullsend to skip the post-script.

    Matches the bare ``--no-post-script`` and the ``--no-post-script=<value>``
    form; any value other than a false-y spelling (``false``, ``0``, ``no``,
    ``off``, ``n``, ``f``) enables it, so a misspelt value fails the case
    rather than letting a run without artifacts through."""
    for arg in extra_args or ():
        if not isinstance(arg, str):
            continue
        if arg == "--no-post-script":
            return True
        if arg.startswith("--no-post-script="):
            value = arg.split("=", 1)[1].strip().lower()
            if value not in _FALSE_SPELLINGS:
                return True
    return False


def _restore_settings(workspace: Path,
                      original: Optional[tuple[bytes, Optional[int]]]) -> None:
    """Put back the ``.claude/settings.json`` bytes and permission bits saved by
    ``_sanitize_settings`` (no-op when nothing was changed). The mode is the
    one recorded before the run, never the post-run file's — the run could have
    loosened it — and falls back to owner-only when none was recorded."""
    if original is None:
        return
    content, original_mode = original
    claude_dir = workspace / ".claude"
    target = claude_dir / "settings.json"
    tmp_name = None
    try:
        # The run (or the project's post-script) may have replaced either path
        # with a link: refuse a link in the directory chain, and replace the
        # file entry itself rather than writing through whatever it points at.
        if _has_symlink_component(workspace, claude_dir) or not claude_dir.is_dir():
            raise OSError(f"{claude_dir} is not a regular directory")
        mode = 0o600 if original_mode is None else original_mode
        fd, tmp_name = tempfile.mkstemp(dir=claude_dir, prefix=".settings-")
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)  # replaces a symlink entry, never follows it
        tmp_name = None
    except OSError as exc:
        with _print_lock:
            print(f"  WARNING: could not restore {workspace}/.claude/settings.json "
                  f"after the fullsend run ({exc}); later steps in this "
                  f"workspace will run without its hooks and env", flush=True)
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _sanitize_settings(
        workspace: Path) -> Optional[tuple[bytes, Optional[int]]]:
    """Drop the host-only parts of the workspace ``.claude/settings.json``.

    The harness writes ``env`` (execution.env, already passed to fullsend through
    its own environment), its own hook entries (``SubagentStop`` capture and
    ``PreToolUse`` interception, whose commands run a script from the workspace's
    own ``hooks/`` directory, which does not exist in the sandbox) and
    ``permissions.additionalDirectories`` (host directories) for the other
    runners. fullsend uploads the settings file with the repository, and the
    agent definition owns the sandbox's environment, so those are removed here.
    The project's own hooks, carried over from ``<project>/.claude/settings.json``
    by ``workspace.py`` (relative commands such as ``python3 scripts/...`` that
    resolve inside the uploaded repository), are kept: production fullsend runs
    load exactly those from the checkout, and stripping them would run the eval
    with less recovery machinery than production. See ``_is_harness_hook``.
    Raises ``ValueError`` when the file exists but cannot be parsed, or when it
    or its ``.claude`` directory is a symlink, so the run is refused instead of
    uploading the file unsanitised.

    Returns ``(original bytes, original permission bits)`` when the file was
    rewritten (so the caller can restore both for later pipeline steps), else
    ``None``. The mode is ``None`` if it could not be read."""
    path = workspace / ".claude" / "settings.json"
    if _has_symlink_component(workspace, path):
        # Fail closed: a symlinked .claude or settings.json cannot be sanitised
        # in place (writing would follow the link), and once materialised its
        # copy would be uploaded unsanitised, env credentials included.
        raise ValueError(
            f"{path} or its .claude directory is a symlink; the fullsend runner "
            "cannot sanitise it before upload to the sandbox — replace the link "
            "with a regular file or directory")
    if not path.is_file():
        return None
    try:
        original = path.read_bytes()
        settings = json.loads(original.decode("utf-8"))
    except (OSError, ValueError) as exc:  # UnicodeDecodeError is a ValueError
        # Fail closed: an unreadable file may still carry literal env
        # credentials, and fullsend would upload it unchanged.
        raise ValueError(
            f"cannot sanitise {path} before upload to the fullsend sandbox "
            f"({exc}); fix or remove the file") from exc
    if not isinstance(settings, dict):
        return None
    changed = False
    if "env" in settings:
        del settings["env"]
        changed = True
    if "hooks" in settings:
        kept = _project_hooks(settings["hooks"], workspace)
        if kept != settings["hooks"]:
            changed = True
            if kept:
                settings["hooks"] = kept
            else:
                del settings["hooks"]
    perms = settings.get("permissions")
    if isinstance(perms, dict) and "additionalDirectories" in perms:
        del perms["additionalDirectories"]
        changed = True
    if not changed:
        return None
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = None
    try:
        path.write_text(json.dumps(settings, indent=2))
    except OSError:
        path.write_bytes(original)  # best effort: never leave a partial rewrite
        raise
    return original, mode


def _project_hooks(hooks, workspace: Path):
    """The ``hooks`` block without the harness-injected entries.

    Each event's list keeps only the groups ``_is_harness_hook`` rejects; an
    event left empty is dropped. A block that is not a mapping is returned
    as-is (the CLI rejects it either way)."""
    if not isinstance(hooks, dict):
        return hooks
    roots = _harness_hook_dirs(workspace)
    kept = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            kept[event] = groups
            continue
        remaining = [g for g in groups if not _is_harness_hook(g, workspace, roots)]
        if remaining:
            kept[event] = remaining
    return kept


def _harness_hook_dirs(workspace: Path) -> list:
    """The workspace's ``hooks/`` directory, resolved and as given: workspace.py
    may have written the path before symlink resolution (``/tmp`` versus
    ``/private/tmp`` on macOS)."""
    return [workspace.resolve() / "hooks", workspace / "hooks"]


def _is_harness_hook(group, workspace: Path, hook_dirs: Optional[list] = None) -> bool:
    """Whether a hook group was injected by the harness for the other runners.

    ``workspace.py`` sets no marker on its entries, but every one it writes
    (``setup_subagent_hook``, ``generate_interception``) runs a script from the
    staged workspace's own ``hooks/`` directory
    (``python3 '<workspace>/hooks/subagent_stop.py'``,
    ``python3 '<workspace>/hooks/tools.py'``). The project's hooks are copied
    verbatim from the checkout and never run a script from there. So a group is
    the harness's only when an absolute token of one of its command handlers
    resolves to a path under ``<workspace>/hooks``; every other hook, absolute
    paths included (``/usr/bin/python3 scripts/guard.py``), is kept. A command
    that does not tokenise is checked for ``/``-led tokens textually."""
    if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
        return False
    roots = _harness_hook_dirs(workspace) if hook_dirs is None else hook_dirs
    for handler in group["hooks"]:
        if not isinstance(handler, dict):
            continue
        command = handler.get("command")
        if isinstance(command, str) and _runs_workspace_hook(command, roots):
            return True
    return False


_ABS_TOKEN = re.compile(r"""(?:^|[\s"'=])(/[^\s"']*)""")


def _runs_workspace_hook(command: str, hook_dirs: list) -> bool:
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = _ABS_TOKEN.findall(command)
    for tok in tokens:
        if not tok.startswith("/"):
            continue
        real = _resolve_link(Path(tok))
        if real is not None and any(
                real == root or root in real.parents for root in hook_dirs):
            return True
    return False


def materialize_symlinks(workspace: Path, allowed_roots: Optional[list] = None,
                         protected: Optional[list] = None) -> None:
    """Replace every symlink at the workspace top level and under ``.claude/``
    with a real copy.

    fullsend uploads the target repository as a tar that preserves symlinks,
    and an absolute link target does not exist inside the sandbox. Copies
    follow nested links (resolved relative to the link's own directory), drop
    dangling ones and exclude ``.git``; a dangling top-level link is removed.
    With ``allowed_roots`` set, a link whose real target lies outside every
    root is dropped instead of copied, so host files never reach the sandbox.
    Only the workspace is modified — link targets are read, never written. Each
    copy is built under a temporary name and swapped in for the link last, so
    a failed copy leaves the link in place. ``protected`` paths (the dataset)
    are never copied: a link to one is dropped, and a protected directory
    inside a linked tree is left out of the copy.
    """
    # The workspace's own settings file is sanitised before this runs, so a
    # top-level link to it may be copied; a link to any other settings file, or
    # one to it from inside a copied tree, may not.
    canonical = _resolve_link(workspace / ".claude" / "settings.json")
    settings_ids = _settings_identities(workspace, allowed_roots)
    for entry in sorted(workspace.iterdir()):
        _materialize_link(entry, allowed_roots, canonical, settings_ids, protected)
    claude_dir = workspace / ".claude"
    if claude_dir.is_dir():
        for entry in sorted(claude_dir.iterdir()):
            _materialize_link(entry, allowed_roots, canonical, settings_ids, protected)


def _resolve_link(path: Path) -> Optional[Path]:
    try:
        return path.resolve()
    except (OSError, RuntimeError):  # unreadable or looping link
        return None


def _settings_identities(workspace: Path, allowed_roots: Optional[list]) -> frozenset:
    """Resolved paths of the Claude Code settings files and ``.claude``
    directories of every allowed root and of the workspace, so a link is
    recognised by what it points at whatever its own name or its target's
    name (``.claude`` may itself be a link to a differently named directory,
    and ``settings.local.json`` a link to a file elsewhere)."""
    roots = [workspace, *(allowed_roots or [])]
    found = set()
    for root in roots:
        claude = root / ".claude"
        real_claude = _resolve_link(claude)
        if real_claude is not None and real_claude.is_dir():
            found.add(real_claude)
        for name in _SETTINGS_FILE_NAMES:
            candidate = claude / name
            real = _resolve_link(candidate)
            if real is not None and candidate.exists():
                found.add(real)
        found |= _nested_settings_identities(root)
    return frozenset(found)


def _nested_settings_identities(root: Path) -> set:
    """Resolved targets of every ``settings.json`` / ``settings.local.json``
    inside a nested ``.claude`` directory under ``root``, so an alias reaching
    such a file through the link's own target is recognised like a direct link.
    ``.git`` is skipped and directory links are not followed by the walk. The
    one exception is a ``.claude`` entry that is itself a link: it is resolved
    and the directory plus the settings files directly inside it are
    registered (nothing beneath them is followed)."""
    found = set()
    for dirpath, dirnames, _files in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        if ".claude" in dirnames:
            linked = Path(dirpath) / ".claude"
            real_dir = _resolve_link(linked) if linked.is_symlink() else None
            if real_dir is not None and real_dir.is_dir():
                found.add(real_dir)
                for name in _SETTINGS_FILE_NAMES:
                    candidate = real_dir / name
                    real = _resolve_link(candidate)
                    if real is not None and candidate.exists():
                        found.add(real)
        if Path(dirpath).name != ".claude":
            continue
        for name in _SETTINGS_FILE_NAMES:
            candidate = Path(dirpath) / name
            real = _resolve_link(candidate)
            if real is not None and candidate.exists():
                found.add(real)
    return found


def _within_roots(path: Path, allowed_roots: Optional[list]) -> bool:
    if allowed_roots is None:
        return True
    return any(path == root or root in path.parents for root in allowed_roots)


def _materialize_link(path: Path, allowed_roots: Optional[list] = None,
                      canonical_settings: Optional[Path] = None,
                      settings_ids: frozenset = frozenset(),
                      protected: Optional[list] = None) -> None:
    if not path.is_symlink():
        return
    if _is_settings_destination(path):
        _warn_settings_link(path)
        path.unlink()
        return
    target = _resolve_link(path)
    if path.name == ".git" or target is None or not target.exists():
        path.unlink()
        return
    if not _within_roots(target, allowed_roots):
        _warn_outside_roots(path)
        path.unlink()
        return
    if is_protected(target, protected or ()):
        _warn_protected(path)
        path.unlink()
        return
    # A link to its own directory or an ancestor of it (``alias -> .``) would
    # copy the staging directory into itself without end: the copy is staged
    # next to the link, inside the target.
    parent = _resolve_link(path.parent)
    if parent is not None and (target == parent or target in parent.parents):
        _warn_self_referential(path)
        path.unlink()
        return
    # A link to a Claude Code settings file (or ``.claude`` directory) other
    # than this workspace's own (already sanitised) settings.json would upload
    # host settings the sanitiser never saw, e.g.
    # <project>/.claude/settings.local.json.
    if ((_is_settings_file(target) or target in settings_ids)
            and (canonical_settings is None or target != canonical_settings)):
        _warn_settings_link(path)
        path.unlink()
        return
    # A link to any directory named ``.claude`` (a nested one inside the
    # project, say, however the link itself is named) is a settings container.
    if _is_claude_dir(target):
        _warn_settings_container(path)
        path.unlink()
        return
    if not (target.is_dir() or target.is_file()):
        path.unlink()
        return
    scratch = Path(tempfile.mkdtemp(prefix=f".{path.name}.fullsend-", dir=str(path.parent)))
    try:
        staged = scratch / path.name
        if target.is_dir():
            _copy_tree(target, staged, allowed_roots, (target,), scratch.resolve(),
                       settings_ids, protected)
        else:
            shutil.copy2(target, staged)
        path.unlink()
        os.replace(staged, path)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _copy_tree(src: Path, dest: Path, allowed_roots, active: tuple,
               staging: Optional[Path] = None,
               settings_ids: frozenset = frozenset(),
               protected: Optional[list] = None) -> None:
    """Copy ``src`` into ``dest`` as real files, following symlinks.

    Each nested link resolves relative to its own parent. Dangling links,
    links leaving ``allowed_roots``, links back into a directory already being
    copied (cycles) and the ``staging`` directory this copy is being built in
    are skipped; ``.git`` is excluded. So is every Claude Code settings file
    (host settings the sanitiser never saw): an entry whose destination would
    be ``.claude/settings.json`` or ``.claude/settings.local.json``, a file
    that is one of ``settings_ids`` and a link resolving to one of them (a
    ``.claude`` directory included), regular or linked and however the tree
    was reached. Entries are also judged by what they resolve to: a resolved
    ``.claude/settings*.json`` file is skipped, and a resolved directory
    named ``.claude`` is not copied at all. An entry that resolves to, or into,
    a ``protected`` path (the dataset) is skipped, link or not."""
    dest.mkdir(parents=True, exist_ok=True)
    for entry in sorted(src.iterdir()):
        if entry.name == ".git":
            continue
        if _is_settings_destination(dest / entry.name):
            _warn_settings_entry(entry)
            continue
        real = entry
        if entry.is_symlink():
            real = _resolve_link(entry)
            if real is None or not real.exists():
                continue
            if not _within_roots(real, allowed_roots):
                _warn_outside_roots(entry)
                continue
        if protected and is_protected(_resolve_link(real) or real, protected):
            _warn_protected(entry)
            continue
        # Decide by source identity too, whether or not the entry is a link:
        # a resolved ``.claude/settings*.json`` file is never copied, and a
        # resolved ``.claude`` directory is a settings container that is not
        # copied at all.
        if _is_settings_file(real):
            if entry.is_symlink():
                _warn_settings_link(entry)
            else:
                _warn_settings_entry(entry)
            continue
        if _is_claude_dir(real):
            _warn_settings_container(entry)
            continue
        if real in settings_ids and (entry.is_symlink() or real.is_file()):
            _warn_settings_entry(entry)
            continue
        if real.is_dir():
            if staging is not None and _resolve_link(real) == staging:
                continue
            if real not in active:
                _copy_tree(real, dest / entry.name, allowed_roots, active + (real,),
                           staging, settings_ids, protected)
        elif real.is_file():
            shutil.copy2(real, dest / entry.name)


def _warn_outside_roots(path: Path) -> None:
    with _print_lock:
        print(f"  WARNING: not copying symlink {path.name!r} into the fullsend "
              f"workspace: its target is outside the project and plugin "
              f"directories", flush=True)


def _warn_protected(path: Path) -> None:
    with _print_lock:
        print(f"  WARNING: not copying {path.name!r} into the fullsend "
              f"workspace: it is, or links to, the eval dataset (answer keys)",
              flush=True)


_SETTINGS_FILE_NAMES = frozenset({"settings.json", "settings.local.json"})


def _is_settings_file(real: Path) -> bool:
    """``real`` (a resolved link target) is a Claude Code settings file: a
    file named ``settings.json`` or ``settings.local.json`` whose parent
    directory is ``.claude``."""
    return (real.name in _SETTINGS_FILE_NAMES and real.parent.name == ".claude"
            and real.is_file())


def _is_claude_dir(real: Path) -> bool:
    """``real`` (a resolved path) is a directory named ``.claude``: a settings
    container, whatever the name of the link that reached it."""
    return real.name == ".claude" and real.is_dir()


def _is_settings_destination(path: Path) -> bool:
    """``path`` (where an entry will land) is ``<...>/.claude/settings.json`` or
    ``.../settings.local.json``."""
    return path.name in _SETTINGS_FILE_NAMES and path.parent.name == ".claude"


def _warn_settings_entry(path: Path) -> None:
    with _print_lock:
        print(f"  WARNING: not copying {path.name!r} into the fullsend "
              f"workspace: it is a .claude settings file, which would be "
              f"uploaded unsanitised", flush=True)


def _warn_settings_link(path: Path) -> None:
    with _print_lock:
        print(f"  WARNING: not copying symlink {path.name!r} into the fullsend "
              f"workspace: its target is a .claude settings file, which would "
              f"be uploaded unsanitised", flush=True)


def _warn_settings_container(path: Path) -> None:
    with _print_lock:
        print(f"  WARNING: not copying {path.name!r} into the fullsend "
              f"workspace: it is, or links to, a .claude directory, which "
              f"may hold settings that would be uploaded unsanitised",
              flush=True)


def _warn_self_referential(path: Path) -> None:
    with _print_lock:
        print(f"  WARNING: not copying symlink {path.name!r} into the fullsend "
              f"workspace: its target is the link's own directory or an "
              f"ancestor of it", flush=True)


def _run_base(workspace: Path) -> Path:
    """``<workspace>/.fullsend-runs``: the ``--output-dir`` for every invocation.

    A top-level child of the workspace, so fullsend's upload of the target
    repository leaves it out and an invocation never sees an earlier run's
    files. Refuses a base that resolves outside the workspace."""
    base = workspace / RUN_BASE_DIRNAME
    base.mkdir(parents=True, exist_ok=True)
    real_base = base.resolve()
    if real_base.parent != workspace:
        raise ValueError(
            f"fullsend output directory {base} resolves outside the workspace")
    return real_base


def _newest_run_dir(output_dir: Path, known=frozenset()) -> Optional[Path]:
    """Newest run directory under ``output_dir`` not listed in ``known`` (the
    entries that existed before this invocation)."""
    if not output_dir.is_dir():
        return None
    dirs = [d for d in output_dir.iterdir()
            if d.is_dir() and not d.is_symlink() and d.name not in known]
    if not dirs:
        return None
    return max(dirs, key=lambda d: d.stat().st_mtime)


def _iterations(run_dir: Path) -> list:
    """``[(number, path)]`` of the run's ``iteration-N`` directories, in order."""
    found = []
    for d in run_dir.iterdir():
        m = _ITERATION_RE.match(d.name)
        if m and d.is_dir() and not d.is_symlink():
            found.append((int(m.group(1)), d))
    return sorted(found, key=lambda item: item[0])


def _has_symlink_component(root: Path, path: Path) -> bool:
    """True when ``path`` or any ancestor between ``root`` (exclusive) and
    ``path`` is a symlink, so reading or writing it could leave ``root``."""
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return True
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _copy_subagent_transcripts(src: Path, dest: Path, workspace: Path,
                               conflict_prefix: str = "",
                               mask_values=None) -> None:
    """Copy subagent transcripts from ``src`` into ``dest`` (under
    ``workspace``), never following a symlink at the source directory, any
    destination component, or an existing destination file. With
    ``conflict_prefix``, a file whose name is already present in ``dest`` is
    copied under the prefixed name instead of overwriting it."""
    if src.is_symlink() or not src.is_dir():
        return
    if _has_symlink_component(workspace, dest):
        return
    for f in _subagent_transcript_files(src):
        target = dest / f.name
        if conflict_prefix and target.exists():
            target = dest / f"{conflict_prefix}{f.name}"
        # An existing destination must be a regular file: a symlink or a
        # directory (copy2 would write inside it, following a nested link).
        if target.is_symlink() or (target.exists() and not target.is_file()):
            continue
        text = _read_subagent_transcript(f)
        if text is None:
            continue
        values = actions_mask_values(text) if mask_values is None else mask_values
        dest.mkdir(parents=True, exist_ok=True)
        target.write_text(redact_actions_masks(text, values))


def _subagent_transcript_files(src: Path) -> list:
    if src.is_symlink() or not src.is_dir():
        return []
    return [path for path in sorted(src.glob("*-agent-*.jsonl"))
            if _regular_file(path, _MAX_TELEMETRY_BYTES)]


def _read_subagent_transcript(path: Path):
    if not _regular_file(path, _MAX_TELEMETRY_BYTES):
        return None
    try:
        return path.read_text(errors="replace")
    except OSError:
        return None


def _regular_file(path: Path, max_bytes: int) -> bool:
    """True for a regular file (never a symlink) of at most ``max_bytes``.

    The run directory is written by the sandboxed agent's post-script, so its
    files are untrusted: a link could point at a host file and a huge file
    could exhaust memory."""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        return path.stat().st_size <= max_bytes
    except OSError:
        return False


def _read_json(path: Path) -> dict:
    if not _regular_file(path, _MAX_JSON_BYTES):
        return {}
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        with _print_lock:
            print(f"  WARNING: failed to parse {path}: {exc}", flush=True)
        return {}
    return data if isinstance(data, dict) else {}


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _count_files(path: Path) -> int:
    """Regular files under ``path``; a symlinked directory or file is not
    followed or counted."""
    if path.is_symlink() or not path.is_dir():
        return 0
    return sum(
        1 for _root, _dirs, names in os.walk(path, followlinks=False)
        for name in names if not (Path(_root) / name).is_symlink())


def _telemetry_denials(path: Path) -> list:
    """Hook block events from ``run-telemetry.jsonl`` (best effort).

    A line counts as a block when a ``decision``/``action``/``outcome``/
    ``result`` field (top level or under ``attributes``) is block/deny, or a
    ``blocked`` field is true. Returns ``[]`` when the file is absent."""
    if path.is_symlink() or not path.is_file():
        return []
    denials = []
    try:
        # Bounded read; a line cut at the limit simply fails to parse.
        with open(path, "r", errors="replace") as fh:
            lines = fh.read(_MAX_TELEMETRY_BYTES).splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        attrs = obj.get("attributes") if isinstance(obj.get("attributes"), dict) else {}
        fields = {**attrs, **obj}
        blocked = fields.get("blocked") is True or any(
            isinstance(fields.get(k), str) and fields[k].lower() in _BLOCK_VALUES
            for k in ("decision", "action", "outcome", "result"))
        if not blocked:
            continue
        denial = {
            "tool_name": (fields.get("tool_name") or fields.get("gen_ai.tool.name")
                          or fields.get("tool") or ""),
            "tool_use_id": (fields.get("tool_use_id") or fields.get("gen_ai.tool.call.id")
                            or ""),
            "tool_input": fields.get("tool_input") or {},
        }
        reason = fields.get("reason") or fields.get("detail")
        if reason:
            denial["reason"] = reason
        denials.append(denial)
    return denials


# ── Run provenance ───────────────────────────────────────────────────

def _warn_provenance(message: str) -> None:
    with _print_lock:
        print(f"  WARNING: fullsend provenance: {message}", flush=True)


def probe_version(binary: Optional[str], names=(), env=None) -> Optional[str]:
    """``<binary> version``, falling back to ``<binary> --version``, run with
    ``env`` (default: the process environment).

    Returns the first non-empty output line with a leading tool name (any of
    ``names``) and ``version`` word removed — ``fullsend version 212d119`` gives
    ``212d119`` — or ``None`` when the binary is missing, both probes fail, or
    they print nothing."""
    if not binary:
        return None
    for args in (["version"], ["--version"]):
        try:
            proc = subprocess.run(
                [binary, *args], capture_output=True, text=True,
                stdin=subprocess.DEVNULL, timeout=_PROBE_TIMEOUT_S, env=env)
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
        if proc.returncode != 0:
            continue
        version = _version_text(proc.stdout or proc.stderr or "", names)
        if version:
            return version
    return None


def _version_text(text: str, names=()) -> Optional[str]:
    for raw in text.splitlines():
        line = _ANSI_RE.sub("", raw).strip()
        if not line:
            continue
        prefixes = "|".join(re.escape(n) for n in names if n)
        if prefixes:
            line = re.sub(rf"^(?:{prefixes})\s+", "", line, flags=re.IGNORECASE)
        line = re.sub(r"^version\b[:\s]*", "", line, flags=re.IGNORECASE).strip()
        return line[:200] or None
    return None


def parse_sandbox_image(console: str) -> tuple:
    """``(image, arch)`` from fullsend's console output.

    ``image`` is the value of the first ``Image:`` line; ``arch`` is an
    architecture (amd64, arm64, …) printed on that line or on an
    ``Arch:``/``Architecture:`` line. Either is ``None`` when absent."""
    image = arch = None
    for raw in console.splitlines():
        line = _ANSI_RE.sub("", raw).strip()
        if image is None:
            m = _IMAGE_LINE_RE.match(line)
            if m:
                image = m.group(1)
                token = _ARCH_TOKEN_RE.search(m.group(2))
                if token and arch is None:
                    arch = token.group(1)
                continue
        if arch is None:
            m = _ARCH_LINE_RE.match(line)
            if m:
                arch = m.group(1).lower()
        if image is not None and arch is not None:
            break
    return image, arch


def _read_yaml_mapping(path: Path) -> Optional[dict]:
    """The mapping in a YAML file, or ``None`` (with a warning when the file
    exists but cannot be parsed) when it is absent, unreadable or not a mapping."""
    if not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text())
    except OSError:
        _warn_provenance(f"{path} could not be read")
        return None
    except (ValueError, yaml.YAMLError):
        # No parser text: it can quote the file's contents.
        _warn_provenance(f"{path} could not be parsed")
        return None
    return data if isinstance(data, dict) else None


_URL_SOURCE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")

# Bound on the harness files read while following a ``base:`` chain.
_MAX_BASE_CHAIN = 16


def _image_of(root: Path, path: Path) -> Optional[str]:
    """The first non-empty ``image:`` walking the harness file ``path`` and
    then its ``base:`` chain, the way fullsend composes a child harness: a
    local ``base:`` resolves relative to the directory of the file naming it,
    and an empty ``image:`` does not override the base's.

    ``None`` when a file in the chain is missing, unreadable or resolves
    outside ``root``, when a ``base:`` is a URL or an absolute path, when the
    chain loops, or when no file in it sets an image."""
    seen = set()
    while len(seen) < _MAX_BASE_CHAIN:
        resolved = _contained(root, path)
        if resolved is None or resolved in seen:
            return None
        seen.add(resolved)
        data = _read_yaml_mapping(resolved)
        if data is None:
            return None
        image = data.get("image")
        if isinstance(image, str) and image.strip():
            return image.strip()
        base = data.get("base")
        if not isinstance(base, str) or not base.strip():
            return None
        base = base.strip()
        if _URL_SOURCE_RE.match(base) or Path(base).is_absolute():
            return None
        path = path.parent / base
    return None


def _registered_agent_entry(config: dict, agent: str) -> Optional[dict]:
    """The last enabled ``agents[]`` entry of ``<fullsend_dir>/config.yaml``
    whose ``name`` or source stem (``#`` fragment stripped) equals ``agent``,
    case-insensitively — fullsend's ``findConfigAgentEntry`` lookup."""
    entries = config.get("agents")
    if not isinstance(entries, list):
        return None
    wanted = agent.casefold()
    match = None
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("enabled") is False:
            continue
        names = []
        if isinstance(entry.get("name"), str):
            names.append(entry["name"])
        source = entry.get("source")
        if isinstance(source, str) and source:
            names.append(Path(source.split("#", 1)[0]).stem)
        if any(n.casefold() == wanted for n in names):
            match = entry
    return match


def _contained(root: Path, path: Path) -> Optional[Path]:
    """``path`` resolved (symlinks followed), or ``None`` when it resolves
    outside ``root`` or cannot be resolved (a looping or unreadable link)."""
    resolved = _resolve_link(path)
    resolved_root = _resolve_link(root)
    if resolved is None or resolved_root is None:
        return None
    try:
        resolved.relative_to(resolved_root)
    except ValueError:
        return None
    return resolved


def harness_file_image(fullsend_dir, agent: str) -> Optional[str]:
    """``image:`` of the harness file fullsend would load for ``agent``.

    A per-repo install registers the agent in ``<fullsend_dir>/config.yaml``
    under ``agents[].source``, and fullsend resolves the harness as
    ``<fullsend_dir>/<source>``. A matching entry decides the answer: a
    relative ``source`` that stays inside ``fullsend_dir`` gives that file's
    ``image:``; a URL source, an override-only entry (no ``source``) or an
    unreadable file gives ``None``. Only when no entry matches is
    ``<fullsend_dir>/harness/<agent>.yaml`` (``.yml`` when no ``.yaml`` exists)
    tried. A file without an ``image:`` takes it from its ``base:`` chain
    (see :func:`_image_of`). ``None`` when nothing yields an image."""
    if not agent or not isinstance(agent, str) or Path(agent).name != agent:
        return None
    root = Path(fullsend_dir)
    config_path = _contained(root, root / "config.yaml")
    config = _read_yaml_mapping(config_path) if config_path else None
    entry = _registered_agent_entry(config, agent) if config else None
    if entry is not None:
        source = entry.get("source")
        if not isinstance(source, str):
            return None
        source = source.split("#", 1)[0].strip()
        if not source or _URL_SOURCE_RE.match(source) or Path(source).is_absolute():
            return None
        return _image_of(root, root / source)
    for suffix in (".yaml", ".yml"):
        candidate = root / "harness" / f"{agent}{suffix}"
        if candidate.is_file():
            return _image_of(root, candidate)
    return None


def git_head(directory) -> Optional[str]:
    """``git rev-parse HEAD`` of the checkout containing ``directory``, or
    ``None`` when it is not inside one (or git is unavailable)."""
    if not directory or not Path(directory).is_dir():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "HEAD"],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            timeout=_PROBE_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    sha = (proc.stdout or "").strip()
    return sha if proc.returncode == 0 and _GIT_SHA_RE.match(sha) else None
