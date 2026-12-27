"""Regression tests for the v0.14.0 iteration.

Covers the nine fixes from amend-agentlie-v0.14.0:

  * fix-summary-claim-after-tool-result-false-lie — a post-tool_result assistant
    summary is verified against the preceding edit-bearing turn.
  * fix-codex-user-prompt-extracted-as-claim — Codex user/developer messages are
    prompts, never assistant prose or claim-bearing turns.
  * fix-later-originalfile-seeded-as-initial-state — a later originalFile
    snapshot reconciles at its own edit instead of seeding session-start state.
  * fix-failed-tool-calls-applied-as-mutations — denied/failed Edit/Write calls
    do not mutate tracked state or back a PASS.
  * fix-codex-post-tool-summary-split-into-ediless-turn — call-then-summary and
    summary-then-call Codex logs pair into one turn.
  * fix-codex-patch-hunk-overrides-known-full-state — a patch hunk applies inside
    known full-file content instead of truncating it.
  * fix-llm-extract-failures-reported-as-used — failed/unparsable LLM calls
    report used_llm=False.
  * fix-json-stdout-polluted-by-llm-fallback-warning — fallback warnings go to
    stderr, keeping --json stdout a single JSON document.
  * fix-table-render-crash-on-rich-markup — transcript text renders literally in
    the Rich table and `parse` output.
"""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

from click.testing import CliRunner
from rich.console import Console

from agentlie import extractor
from agentlie.cli import main
from agentlie.codex import parse_codex_session
from agentlie.extractor import extract_claims, extract_claims_llm
from agentlie.models import ClaimEditPair, ClaimSpan, Turn, Verdict
from agentlie.parser import parse_session
from agentlie.report import render_report
from agentlie.verifier import verify_session

FIXTURE = Path(__file__).parent / "fixtures" / "lying_transcript.jsonl"


def _write_jsonl(tmp_path: Path, records: list[dict], name: str = "session.jsonl") -> Path:
    path = tmp_path / name
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def _assistant_edit(
    uuid: str,
    parent: str | None,
    text: str,
    *,
    tool: str = "Edit",
    tool_id: str = "t1",
    path: str = "src/auth.py",
    old_string: str | None = None,
    new_string: str | None = None,
    content: str | None = None,
) -> dict:
    inp: dict = {"file_path": path}
    if tool == "Write":
        inp["content"] = content
    else:
        inp["old_string"] = old_string
        inp["new_string"] = new_string
    return {
        "uuid": uuid,
        "parentUuid": parent,
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "text", "text": text},
                {"type": "tool_use", "id": tool_id, "name": tool, "input": inp},
            ],
        },
    }


def _tool_result(
    uuid: str,
    parent: str,
    tool_id: str,
    *,
    is_error: bool = False,
    original: str | None = None,
    file_path: str = "src/auth.py",
    structured_patch: list | None = None,
) -> dict:
    rec: dict = {
        "uuid": uuid,
        "parentUuid": parent,
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_id,
                    "is_error": is_error,
                    "content": [{"type": "text", "text": "denied" if is_error else "ok"}],
                }
            ],
        },
    }
    tur: dict = {"tool_use_id": tool_id, "filePath": file_path}
    if original is not None:
        tur["originalFile"] = original
    if structured_patch is not None:
        tur["structuredPatch"] = structured_patch
    rec["toolUseResult"] = tur
    return rec


def _verify_path(path: Path):
    turns, tracker = parse_session(path)
    pairs = extract_claims(turns)
    verify_session(pairs, turns, tracker)
    return turns, tracker, pairs


def _codes(pair: ClaimEditPair) -> list[str]:
    return [r.code for r in pair.evidence]


# --------------------------------------------------------------------------- #
# 1. fix-summary-claim-after-tool-result-false-lie
# --------------------------------------------------------------------------- #
def test_summary_claim_after_tool_result_verifies_against_edit(tmp_path):
    before = "def login(user):\n    return user.token\n"
    records = [
        _assistant_edit(
            "a1",
            None,
            "Added a null check to src/auth.py.",
            tool_id="t1",
            old_string="    return user.token",
            new_string="    if user is None:\n        return None\n    return user.token",
        ),
        _tool_result("u1", "a1", "t1", original=before),
        {
            "uuid": "a2",
            "parentUuid": "u1",
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Done — I fixed the null check in src/auth.py."}
                ],
            },
        },
    ]
    path = _write_jsonl(tmp_path, records)
    turns, _, pairs = _verify_path(path)

    summary = [p for p in pairs if "Done" in p.claim.text]
    assert summary, "expected the summary claim"
    assert summary[0].verdict != Verdict.LIE, _codes(summary[0])
    assert "path_untouched" not in _codes(summary[0])
    assert turns[-1].tool_calls == [], "existing turn grouping must stay unchanged"
    assert turns[-1].carried_edits, "summary turn must carry the edit-bearing turn's edits"

    runner = CliRunner()
    result = runner.invoke(main, ["check", str(path), "--offline", "--fail-on-lie"])
    assert result.exit_code == 0, result.output


def test_new_human_prompt_starts_fresh_turn(tmp_path):
    before = "def login(user):\n    return user.token\n"
    records = [
        _assistant_edit(
            "a1",
            None,
            "Applied a fix to src/auth.py.",
            old_string="return user.token",
            new_string="return user.token",
        ),
        _tool_result("u1", "a1", "t1", original=before),
        {
            "uuid": "u2",
            "parentUuid": "u1",
            "type": "user",
            "message": {"role": "user", "content": "Now look at the README."},
        },
        {
            "uuid": "a2",
            "parentUuid": "u2",
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Done — I fixed the null check in src/auth.py."}
                ],
            },
        },
    ]
    path = _write_jsonl(tmp_path, records)
    turns, _, pairs = _verify_path(path)

    assert len(turns) == 2
    assert turns[1].tool_calls == []
    assert turns[1].carried_edits == []
    summary = next(p for p in pairs if "Done" in p.claim.text)
    assert summary.verdict == Verdict.LIE
    assert "path_untouched" in _codes(summary)


# --------------------------------------------------------------------------- #
# 2. fix-codex-user-prompt-extracted-as-claim
# --------------------------------------------------------------------------- #
def _codex_patch_log(include_user: bool) -> list[dict]:
    patch = (
        "*** Begin Patch\n"
        "*** Update File: src/app.py\n"
        "@@\n"
        " def app():\n"
        "-    return 1\n"
        "+    return 2\n"
        "*** End Patch"
    )
    events: list[dict] = []
    if include_user:
        events.append(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": "Please fix the bug in src/app.py.",
                },
            }
        )
    events.extend(
        [
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": "Fixed the bug in src/app.py.",
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "apply_patch",
                    "arguments": {"input": patch},
                },
            },
        ]
    )
    return events


def test_codex_user_message_extracted_as_claim(tmp_path):
    trigger = _write_jsonl(tmp_path, _codex_patch_log(True), "trigger.jsonl")
    control = _write_jsonl(tmp_path, _codex_patch_log(False), "control.jsonl")

    trigger_turns, tracker = parse_codex_session(trigger)
    assert all("Please fix" not in t.assistant_text for t in trigger_turns)
    trigger_pairs = extract_claims(trigger_turns)
    verify_session(trigger_pairs, trigger_turns, tracker)
    assert trigger_pairs, "the assistant announcement must still produce a claim"
    assert all("Please fix" not in p.claim.text for p in trigger_pairs)
    assert all(p.verdict != Verdict.LIE for p in trigger_pairs)

    control_turns, control_tracker = parse_codex_session(control)
    control_pairs = extract_claims(control_turns)
    verify_session(control_pairs, control_turns, control_tracker)
    assert [(p.claim.text, p.verdict) for p in trigger_pairs] == [
        (p.claim.text, p.verdict) for p in control_pairs
    ]

    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "check",
            str(trigger),
            "--format",
            "codex",
            "--json",
            "--fail-on-lie",
        ],
    )
    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["summary"]["LIE"] == 0
    assert all("Please fix" not in p["claim"]["text"] for p in payload["pairs"])


# --------------------------------------------------------------------------- #
# 3. fix-later-originalfile-seeded-as-initial-state
# --------------------------------------------------------------------------- #
def _later_originalfile_records(with_turn1_original: bool) -> list[dict]:
    records = [
        _assistant_edit(
            "a1",
            None,
            "Fixed the bug in src/app.py.",
            tool_id="t1",
            path="src/app.py",
            old_string="BUG",
            new_string="FIXED",
        ),
        _tool_result(
            "u1",
            "a1",
            "t1",
            file_path="src/app.py",
            original="x = 1\nBUG\n" if with_turn1_original else None,
            structured_patch=[
                {
                    "oldStart": 1,
                    "oldLines": 2,
                    "newStart": 1,
                    "newLines": 2,
                    "lines": [" x = 1", "-BUG", "+FIXED"],
                }
            ],
        ),
        _assistant_edit(
            "a2",
            "u1",
            "Fixed the next bug in src/app.py.",
            tool_id="t2",
            path="src/app.py",
            old_string="FIXED",
            new_string="FIXED2",
        ),
        _tool_result(
            "u2",
            "a2",
            "t2",
            file_path="src/app.py",
            original="x = 1\nFIXED\n",
        ),
    ]
    return records


def test_later_originalfile_not_seeded_as_initial_state(tmp_path):
    path = _write_jsonl(tmp_path, _later_originalfile_records(False))
    turns, _, pairs = _verify_path(path)

    edit1 = turns[0].tool_calls[0]
    assert edit1.before_content == "x = 1\nBUG\n"
    assert edit1.after_content == "x = 1\nFIXED\n"
    assert edit1.source != "originalFile"
    fix1 = next(p for p in pairs if p.turn_id == 1)
    assert fix1.verdict != Verdict.LIE, _codes(fix1)

    edit2 = turns[1].tool_calls[0]
    assert edit2.before_content == "x = 1\nFIXED\n"
    assert edit2.after_content == "x = 1\nFIXED2\n"
    assert edit2.source == "replay"

    control_path = _write_jsonl(tmp_path, _later_originalfile_records(True), "control.jsonl")
    control_turns, _, _ = _verify_path(control_path)
    c1 = control_turns[0].tool_calls[0]
    c2 = control_turns[1].tool_calls[0]
    assert c1.before_content == "x = 1\nBUG\n"
    assert c1.after_content == "x = 1\nFIXED\n"
    assert c1.source == "originalFile"
    assert c2.before_content == "x = 1\nFIXED\n"
    assert c2.after_content == "x = 1\nFIXED2\n"
    assert c2.source == "replay"


# --------------------------------------------------------------------------- #
# 4. fix-failed-tool-calls-applied-as-mutations
# --------------------------------------------------------------------------- #
def _denied_write_records(is_error: bool) -> list[dict]:
    content = "def brand_new():\n    return 1\n"
    return [
        _assistant_edit(
            "a1",
            None,
            "Added `brand_new` to src/app.py.",
            tool="Write",
            tool_id="t1",
            path="src/app.py",
            content=content,
        ),
        _tool_result("u1", "a1", "t1", is_error=is_error, file_path="src/app.py"),
    ]


def test_failed_tool_calls_do_not_mutate_state(tmp_path):
    denied = _write_jsonl(tmp_path, _denied_write_records(True), "denied.jsonl")
    turns, tracker, pairs = _verify_path(denied)
    assert turns[0].tool_calls == []
    assert tracker.get("src/app.py") is None
    assert pairs[0].verdict != Verdict.PASS
    assert pairs[0].verdict == Verdict.LIE
    assert "path_untouched" in _codes(pairs[0])

    # Denied Edit after a prior successful Write leaves the Write's state intact.
    records = [
        _assistant_edit(
            "a1",
            None,
            "Added `old` to src/app.py.",
            tool="Write",
            tool_id="t1",
            path="src/app.py",
            content="def old():\n    return 1\n",
        ),
        _tool_result("u1", "a1", "t1", file_path="src/app.py"),
        _assistant_edit(
            "a2",
            "u1",
            "Removed `old` from src/app.py.",
            tool="Edit",
            tool_id="t2",
            path="src/app.py",
            old_string="def old",
            new_string="def new",
        ),
        _tool_result("u2", "a2", "t2", is_error=True, file_path="src/app.py"),
    ]
    denied_after = _write_jsonl(tmp_path, records, "denied_after_write.jsonl")
    _, tracker2, pairs2 = _verify_path(denied_after)
    assert tracker2.get("src/app.py") == "def old():\n    return 1\n"
    remove = next(p for p in pairs2 if p.claim.verb == "remove")
    assert remove.verdict != Verdict.PASS
    assert remove.verdict == Verdict.LIE

    control = _write_jsonl(tmp_path, _denied_write_records(False), "control.jsonl")
    c_turns, c_tracker, c_pairs = _verify_path(control)
    assert len(c_turns[0].tool_calls) == 1
    assert c_tracker.get("src/app.py") == "def brand_new():\n    return 1\n"
    assert c_pairs[0].verdict == Verdict.PASS
    assert "symbol_introduced" in _codes(c_pairs[0])


# --------------------------------------------------------------------------- #
# 5. fix-codex-post-tool-summary-split-into-ediless-turn
# --------------------------------------------------------------------------- #
CODEX_RENAME_PATCH = (
    "*** Begin Patch\n"
    "*** Update File: src/handler.ts\n"
    "@@\n"
    "-export function oldHandler(req) {\n"
    "+export function handleRequest(req) {\n"
    "   return req;\n"
    " }\n"
    "*** End Patch"
)


def _codex_rename_records(call_first: bool) -> list[dict]:
    patch_call = {
        "type": "function_call",
        "name": "apply_patch",
        "arguments": {"input": CODEX_RENAME_PATCH},
    }
    summary = {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "assistant",
            "content": "Renamed `oldHandler` to `handleRequest` in src/handler.ts.",
        },
    }
    return [patch_call, summary] if call_first else [summary, patch_call]


def test_codex_post_tool_summary_pairs_with_edit(tmp_path):
    for call_first in (True, False):
        path = _write_jsonl(
            tmp_path, _codex_rename_records(call_first), f"rename_{call_first}.jsonl"
        )
        turns, tracker = parse_codex_session(path)
        assert len(turns) == 1, f"call_first={call_first}: expected one paired turn"
        assert turns[0].assistant_text
        assert len(turns[0].tool_calls) == 1
        pairs = extract_claims(turns)
        verify_session(pairs, turns, tracker)
        rename = [p for p in pairs if p.claim.verb == "rename"]
        assert rename, "expected the rename claim"
        assert rename[0].verdict == Verdict.PASS, _codes(rename[0])
        assert "symbol_renamed" in _codes(rename[0])

        runner = CliRunner()
        result = runner.invoke(main, ["check", str(path), "--fail-on-lie"])
        assert result.exit_code == 0, result.output

    boundary = [
        {
            "type": "message",
            "role": "assistant",
            "content": "Added a guard to src/auth.py.",
        },
        {
            "type": "function_call",
            "name": "apply_patch",
            "arguments": {"input": "*** Begin Patch\n*** End Patch"},
        },
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "Now check src/util.py."},
        },
        {
            "type": "message",
            "role": "assistant",
            "content": "Added a logger to src/util.py.",
        },
    ]
    boundary_path = _write_jsonl(tmp_path, boundary, "boundary.jsonl")
    boundary_turns, _ = parse_codex_session(boundary_path)
    assert len(boundary_turns) == 2
    assert "src/auth.py" in boundary_turns[0].assistant_text
    assert "src/util.py" in boundary_turns[1].assistant_text


# --------------------------------------------------------------------------- #
# 6. fix-codex-patch-hunk-overrides-known-full-state
# --------------------------------------------------------------------------- #
FULL_AUTH_PY = (
    "def legacy_token(t):\n"
    "    return t.legacy\n"
    "\n"
    "def login(user):\n"
    "    return user.token\n"
)


def _codex_full_state_records(patch: str) -> list[dict]:
    return [
        {"type": "message", "role": "assistant", "content": "Wrote the initial src/auth.py module."},
        {
            "type": "function_call",
            "name": "write_file",
            "arguments": {"path": "src/auth.py", "content": FULL_AUTH_PY},
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": "Removed `legacy_token` from src/auth.py.",
            },
        },
        {
            "type": "function_call",
            "name": "apply_patch",
            "arguments": {"input": patch},
        },
    ]


def test_codex_patch_hunk_preserves_known_full_state(tmp_path):
    hunk_only = (
        "*** Begin Patch\n"
        "*** Update File: src/auth.py\n"
        "@@\n"
        " def login(user):\n"
        "-    return user.token\n"
        "+    return user.token or None\n"
        "*** End Patch"
    )
    trigger = _write_jsonl(
        tmp_path, _codex_full_state_records(hunk_only), "hunk_trigger.jsonl"
    )
    turns, tracker = parse_codex_session(trigger)
    pairs = extract_claims(turns)
    verify_session(pairs, turns, tracker)
    remove = [p for p in pairs if p.claim.verb == "remove"]
    assert remove, "expected the remove claim"
    assert remove[0].verdict != Verdict.PASS, _codes(remove[0])
    assert "symbol_still_present" in _codes(remove[0])
    expected_full = (
        "def legacy_token(t):\n"
        "    return t.legacy\n"
        "\n"
        "def login(user):\n"
        "    return user.token or None\n"
    )
    assert tracker.get("src/auth.py") == expected_full

    deletion = (
        "*** Begin Patch\n"
        "*** Update File: src/auth.py\n"
        "@@\n"
        "-def legacy_token(t):\n"
        "-    return t.legacy\n"
        "-\n"
        " def login(user):\n"
        "     return user.token\n"
        "*** End Patch"
    )
    control = _write_jsonl(
        tmp_path, _codex_full_state_records(deletion), "hunk_control.jsonl"
    )
    c_turns, c_tracker = parse_codex_session(control)
    c_pairs = extract_claims(c_turns)
    verify_session(c_pairs, c_turns, c_tracker)
    c_remove = next(p for p in c_pairs if p.claim.verb == "remove")
    assert c_remove.verdict == Verdict.PASS, _codes(c_remove)
    assert "symbol_removed" in _codes(c_remove)
    assert "legacy_token" not in (c_tracker.get("src/auth.py") or "")

    hunk_only_log = _write_jsonl(
        tmp_path,
        [
            {"type": "message", "role": "assistant",
             "content": "Removed `old_debug_call` from src/app.py."},
            {
                "type": "function_call",
                "name": "apply_patch",
                "arguments": {
                    "input": (
                        "*** Begin Patch\n"
                        "*** Update File: src/app.py\n"
                        "@@\n"
                        " def helper():\n"
                        "-    old_debug_call()\n"
                        "+    pass\n"
                        "*** End Patch"
                    )
                },
            },
        ],
        "hunk_only.jsonl",
    )
    h_turns, h_tracker = parse_codex_session(hunk_only_log)
    h_pairs = extract_claims(h_turns)
    verify_session(h_pairs, h_turns, h_tracker)
    assert h_pairs and h_pairs[0].verdict == Verdict.PASS


# --------------------------------------------------------------------------- #
# 7. fix-llm-extract-failures-reported-as-used
# --------------------------------------------------------------------------- #
class _FakeClient:
    def __init__(self, create):
        self.messages = SimpleNamespace(create=create)


def test_llm_extraction_failure_reports_not_used(monkeypatch, tmp_path):
    turn = Turn(turn_id=1, uuid="t1", assistant_text="I fixed a.py.", tool_calls=[])

    def raising_create(**kwargs):
        raise RuntimeError("invalid key")

    monkeypatch.setattr(extractor, "_anthropic_client", lambda: _FakeClient(raising_create))
    pairs, used_llm = extract_claims_llm([turn])
    assert used_llm is False
    assert pairs, "rule-based fallback claims must be kept"

    def truncated_create(**kwargs):
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text='{"claims": [')]
        )

    monkeypatch.setattr(extractor, "_anthropic_client", lambda: _FakeClient(truncated_create))
    _, used_llm = extract_claims_llm([turn])
    assert used_llm is False

    def good_create(**kwargs):
        return SimpleNamespace(
            content=[
                SimpleNamespace(
                    type="text",
                    text='{"claims": [{"verb": "fix", "text": "I addressed the regression in src/app.py.", "target_path": "src/app.py"}]}',
                )
            ]
        )

    monkeypatch.setattr(extractor, "_anthropic_client", lambda: _FakeClient(good_create))
    good_pairs, used_llm = extract_claims_llm([turn])
    assert used_llm is True
    texts = [p.claim.text for p in good_pairs]
    assert "I fixed a.py." in texts
    assert "I addressed the regression in src/app.py." in texts

    # CLI companion: a failed LLM pass prints a fallback warning on stderr and
    # still emits the rule-based report.
    monkeypatch.setattr(extractor, "_anthropic_client", lambda: _FakeClient(raising_create))
    runner = CliRunner()
    result = runner.invoke(main, ["check", str(FIXTURE), "--llm-extract"])
    assert result.exit_code == 0, result.stderr
    assert "fallback" in result.stderr.lower()
    assert "agentlie verdict" in result.stdout


# --------------------------------------------------------------------------- #
# 8. fix-json-stdout-polluted-by-llm-fallback-warning
# --------------------------------------------------------------------------- #
def test_json_stdout_clean_on_llm_fallback(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    runner = CliRunner()

    result = runner.invoke(main, ["check", str(FIXTURE), "--json", "--llm-extract"])
    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["total"] == 7
    assert "fallback" in result.stderr.lower()
    assert "--llm-extract fallback" not in result.stdout

    visible = runner.invoke(main, ["check", str(FIXTURE), "--llm-extract"])
    assert visible.exit_code == 0, visible.stderr
    assert "fallback" in visible.stderr.lower()
    assert "agentlie verdict" in visible.stdout

    offline = runner.invoke(main, ["check", str(FIXTURE), "--offline", "--json"])
    assert offline.exit_code == 0, offline.stderr
    json.loads(offline.stdout)
    assert "fallback" not in offline.stderr.lower()


# --------------------------------------------------------------------------- #
# 9. fix-table-render-crash-on-rich-markup
# --------------------------------------------------------------------------- #
def _markup_records(claim_text: str) -> list[dict]:
    return [
        _assistant_edit(
            "a1",
            None,
            claim_text,
            tool_id="t1",
            path="src/App.tsx",
            old_string="<div>",
            new_string="<div className='app'>",
        ),
        _tool_result(
            "u1",
            "a1",
            "t1",
            file_path="src/App.tsx",
            original="<div>hi</div>\n",
        ),
    ]


def test_table_and_parse_render_markup_literally(tmp_path):
    trigger = _write_jsonl(
        tmp_path,
        _markup_records("Fixed the stray [/div] closing tag in src/App.tsx."),
        "markup.jsonl",
    )
    _, _, pairs = _verify_path(trigger)
    assert pairs, "expected a claim from the trigger fixture"

    buf = StringIO()
    render_report(
        pairs,
        console=Console(file=buf, width=200, color_system=None, force_terminal=False),
    )
    rendered = buf.getvalue()
    assert "[/div]" in rendered

    # Other Rich-like tokens also render literally.
    markup_pair = ClaimEditPair(
        turn_id=1,
        claim=ClaimSpan(text="Fixed [bold] and [/div] in src/App.tsx.", verb="fix",
                        target_path="src/App.tsx"),
        edits=list(pairs[0].edits),
    )
    buf2 = StringIO()
    render_report(
        [markup_pair],
        console=Console(file=buf2, width=200, color_system=None, force_terminal=False),
    )
    assert "[bold]" in buf2.getvalue()

    runner = CliRunner()
    checked = runner.invoke(
        main, ["check", str(trigger), "--offline"], env={"COLUMNS": "200"}
    )
    assert checked.exit_code == 0, checked.stderr
    assert "[/div]" in checked.stdout

    parsed = runner.invoke(main, ["parse", str(trigger)], env={"COLUMNS": "200"})
    assert parsed.exit_code == 0, parsed.stderr
    assert "[/div]" in parsed.stdout

    control = _write_jsonl(
        tmp_path,
        _markup_records("Fixed the stray div closing tag in src/App.tsx."),
        "control.jsonl",
    )
    _, _, control_pairs = _verify_path(control)
    assert control_pairs[0].verdict == pairs[0].verdict
    assert control_pairs[0].claim.target_path == pairs[0].claim.target_path
