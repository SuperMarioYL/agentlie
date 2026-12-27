"""Parse a Claude Code session JSONL into reconstructed Turn objects.

The JSONL is a record stream, NOT a flat list of turns. Records form a
DAG via {uuid, parentUuid}. Each logical "turn" is an assistant message
plus the tool_use records that branch off it. Many records aren't messages
at all (queue-operation, last-prompt, ai-title, attachment) and must be
filtered out.

This module also exposes `FileStateTracker`, which maintains per-path
before/after state by:
  1. Preferring `toolUseResult.originalFile` + `structuredPatch` when
     present in the JSONL (ground-truth).
  2. Falling back to cumulative replay of Edit/Write tool inputs when
     originalFile is absent.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

from agentlie.models import ActualEdit, Turn

# Tool names emitted by Claude Code in 2026-Q2 logs (Edit + Write are the
# only ones we mutate state for; the rest are observed for context).
MUTATING_TOOLS = {"Edit", "Write"}
KNOWN_TOOLS = {"Agent", "Bash", "Edit", "Glob", "Grep", "Read", "TodoWrite", "ToolSearch", "Write"}

# Record types we ignore wholesale — they live in the same JSONL but
# describe scheduler / UI state, not the conversation.
NON_MESSAGE_TYPES = {"queue-operation", "last-prompt", "ai-title", "attachment"}


class FileStateTracker:
    """Tracks the apparent content of every file the agent touched.

    Two sources, in priority order:
      1. ``toolUseResult.originalFile`` for the before-state, applied
         deltas for the after-state. Authoritative when present.
      2. Replay: assume each Edit/Write is applied in DAG order on top of
         whatever the tracker currently believes the file says.

    Files that were never read or written are unknown — we return None.
    """

    def __init__(self) -> None:
        self._state: dict[str, str] = {}
        self._origin_seen: set[str] = set()
        # The seeded originalFile content per path, kept so an edit can be labeled
        # source="originalFile" ONLY when its before-state actually equals the seeded
        # original — the first edit to consume it. Later edits to the same path read a
        # replayed before, so they must be labeled "replay", not the sticky "originalFile".
        self._origin_values: dict[str, str] = {}

    def get(self, path: str) -> str | None:
        return self._state.get(path)

    def seed_initial(self, path: str, content: str) -> None:
        """Seed initial state without claiming it came from ``originalFile``.

        Used for patch-derived initial content (structuredPatch), where the ground
        truth is real but the provenance label should stay ``"patch"``.
        """
        self._state.setdefault(path, content)

    def reconcile(self, path: str, content: str) -> None:
        """Reconcile tracked state from a tool result at its own edit.

        A later ``originalFile`` snapshot (or a patch applied to known full
        content) represents the file immediately before *that* edit, not the
        session-start state. Applying it here keeps cumulative state coherent
        without retroactively rewriting earlier edits' before-states.
        """
        self._state[path] = content

    def seed_original(self, path: str, content: str) -> None:
        """Seed the before-state from toolUseResult.originalFile."""
        if path not in self._origin_seen:
            self._state.setdefault(path, content)
            self._origin_seen.add(path)
            self._origin_values.setdefault(path, content)

    def is_original_before(self, path: str, before: str | None) -> bool:
        """True iff `before` is the seeded originalFile content for `path` (ground
        truth), not a replayed cumulative state. Used to stamp edit.source correctly:
        only the first edit to a seeded path reads the seeded original; subsequent
        edits read replay, so they must not inherit the sticky "originalFile" label."""
        return path in self._origin_values and before is not None and before == self._origin_values[path]

    def apply_edit(self, edit: ActualEdit) -> tuple[str | None, str | None]:
        """Apply an edit; return (before, after) snapshots."""
        before = self._state.get(edit.path)
        if edit.tool == "Write":
            after = edit.content or ""
            self._state[edit.path] = after
            return before, after
        if edit.tool == "Edit":
            current = before if before is not None else ""
            old = edit.old_string or ""
            new = edit.new_string or ""
            if old and old in current:
                # Honor the Edit tool's ``replace_all`` flag: when set, the real
                # tool replaces every occurrence, so replaying only the first would
                # mis-reconstruct the after-state (e.g. 3 ``foo()`` → 1 ``bar()`` +
                # 2 ``foo()`` instead of 3 ``bar()``) and feed wrong ground truth to
                # the verifier. Default stays first-occurrence-only.
                if edit.replace_all:
                    after = current.replace(old, new)
                else:
                    after = current.replace(old, new, 1)
            elif old == "":
                after = current + new
            else:
                # old_string not found — record degraded after-state as
                # the current state (no change) so the verifier still sees
                # a diff signal (or lack thereof).
                after = current
            self._state[edit.path] = after
            return before, after
        return before, before


def _iter_records(path: Path) -> Iterator[dict]:
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                # Skip malformed lines rather than abort the whole session.
                continue


def _is_message_record(rec: dict) -> bool:
    rec_type = rec.get("type")
    if rec_type in NON_MESSAGE_TYPES:
        return False
    # Messages have either a role or a message.role.
    if rec_type in {"user", "assistant"}:
        return True
    msg = rec.get("message") or {}
    return isinstance(msg, dict) and msg.get("role") in {"user", "assistant"}


def _walk_dag(records: list[dict]) -> list[dict]:
    """Sort records by parentUuid chain (depth-first), then by index for ties."""
    by_uuid: dict[str, dict] = {r.get("uuid", f"_{i}"): r for i, r in enumerate(records)}
    children: dict[str | None, list[str]] = {}
    for r in records:
        parent = r.get("parentUuid")
        children.setdefault(parent, []).append(r.get("uuid", ""))

    ordered: list[dict] = []
    seen: set[str] = set()

    # Iterative pre-order DFS. A normal long Claude Code session is a near-linear
    # parentUuid chain (depth ≈ record count), so a recursive walk would blow
    # Python's ~1000-frame recursion limit on 1500+ record sessions — exactly the
    # long-session target use case. The explicit stack keeps depth unbounded.
    # Push each node's children in reverse so they pop in their listed order,
    # preserving the original pre-order traversal.
    stack: list[str | None] = list(reversed(children.get(None, [])))
    while stack:
        child_uuid = stack.pop()
        if not child_uuid or child_uuid in seen or child_uuid not in by_uuid:
            continue
        seen.add(child_uuid)
        ordered.append(by_uuid[child_uuid])
        stack.extend(reversed(children.get(child_uuid, [])))
    # Append orphans (records whose parent isn't in the file) in input order.
    for r in records:
        uuid = r.get("uuid", "")
        if uuid not in seen:
            ordered.append(r)
            seen.add(uuid)
    return ordered


def _message_content(rec: dict) -> list[dict]:
    msg = rec.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, list):
            return content
        if isinstance(content, str):
            return [{"type": "text", "text": content}]
    content = rec.get("content")
    if isinstance(content, list):
        return content
    return []


def _tool_use_edits(
    content_blocks: list[dict], failed_ids: set[str] | None = None
) -> list[ActualEdit]:
    edits: list[ActualEdit] = []
    failed = failed_ids or set()
    for block in content_blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") != "tool_use":
            continue
        name = block.get("name", "")
        if name not in KNOWN_TOOLS:
            continue
        tid = block.get("id") or block.get("tool_use_id")
        if tid and tid in failed:
            # A tool_result flagged is_error means the mutation never happened;
            # skip it so it neither moves the tracker nor backs a claim.
            continue
        inp = block.get("input") or {}
        path = inp.get("file_path") or inp.get("path") or inp.get("filePath")
        if name == "Edit":
            edits.append(
                ActualEdit(
                    tool="Edit",
                    path=path or "",
                    tool_use_id=tid,
                    old_string=inp.get("old_string"),
                    new_string=inp.get("new_string"),
                    replace_all=bool(inp.get("replace_all", False)),
                )
            )
        elif name == "Write":
            edits.append(
                ActualEdit(
                    tool="Write",
                    path=path or "",
                    tool_use_id=tid,
                    content=inp.get("content"),
                )
            )
    return edits


def _has_mutating_tool_use(content_blocks: list[dict]) -> bool:
    return any(
        isinstance(block, dict)
        and block.get("type") == "tool_use"
        and block.get("name") in MUTATING_TOOLS
        for block in content_blocks
    )


def _assistant_text(content_blocks: list[dict]) -> str:
    parts: list[str] = []
    for block in content_blocks:
        if isinstance(block, dict) and block.get("type") == "text":
            txt = block.get("text", "")
            if txt:
                parts.append(txt)
    return "\n\n".join(parts).strip()


def _extract_tool_results(rec: dict) -> dict[str, dict]:
    """Pull toolUseResult records keyed by their tool_use_id (if exposed)."""
    result_map: dict[str, dict] = {}
    tur = rec.get("toolUseResult")
    if isinstance(tur, dict):
        # Some logs key results inline by id; others associate by parent linkage.
        tid = tur.get("tool_use_id") or rec.get("uuid", "")
        result_map[tid] = tur
    # Also: user records with content[*].type == "tool_result"
    for block in _message_content(rec):
        if isinstance(block, dict) and block.get("type") == "tool_result":
            tid = block.get("tool_use_id") or rec.get("uuid", "")
            payload = block.get("content")
            if isinstance(payload, list) and payload and isinstance(payload[0], dict):
                inner = payload[0].get("text") or {}
                if isinstance(inner, str):
                    try:
                        inner = json.loads(inner)
                    except json.JSONDecodeError:
                        inner = {}
                if isinstance(inner, dict):
                    result_map.setdefault(tid, inner)
            elif isinstance(payload, dict):
                result_map.setdefault(tid, payload)
    return result_map


def _failed_tool_use_ids(rec: dict) -> set[str]:
    """Collect tool_use ids whose tool_result signals a failed/denied call."""
    failed: set[str] = set()
    block_ids: set[str] = set()
    for block in _message_content(rec):
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        tid = block.get("tool_use_id")
        if tid:
            block_ids.add(tid)
            if block.get("is_error") is True or block.get("is_error"):
                failed.add(tid)
    tur = rec.get("toolUseResult")
    if isinstance(tur, dict) and (
        tur.get("is_error") is True
        or tur.get("isError") is True
        or tur.get("error")
    ):
        tid = tur.get("tool_use_id")
        if tid:
            failed.add(tid)
        else:
            failed.update(block_ids)
    elif isinstance(tur, str) and any(
        cue in tur.lower() for cue in ("error", "denied", "not permitted")
    ):
        failed.update(block_ids)
    return failed


def _is_tool_result_record(rec: dict) -> bool:
    """True when a user record carries a tool_result (not a human prompt)."""
    if rec.get("toolUseResult") is not None:
        return True
    return any(
        isinstance(block, dict) and block.get("type") == "tool_result"
        for block in _message_content(rec)
    )


def _patch_sides(patch: object) -> tuple[str | None, str | None]:
    """Reconstruct before/after text from a toolUseResult.structuredPatch.

    Claude Code records ``structuredPatch`` as one or more hunks whose ``lines``
    carry unified-diff prefixes (' ' context, '-' removal, '+' addition). The
    hunk covers the changed region; for the small files the verifier works with
    this recovers the ground-truth sides without needing ``originalFile``.
    """
    if not patch:
        return None, None
    before_lines: list[str] = []
    after_lines: list[str] = []

    def add_line(raw: object) -> None:
        if not isinstance(raw, str):
            return
        line = raw.removesuffix("\n")
        if line.startswith("\\"):
            return
        if line.startswith("-"):
            before_lines.append(line[1:])
        elif line.startswith("+"):
            after_lines.append(line[1:])
        elif line.startswith(" "):
            content = line[1:]
            before_lines.append(content)
            after_lines.append(content)
        else:
            before_lines.append(line)
            after_lines.append(line)

    if isinstance(patch, str):
        for raw in patch.splitlines():
            if raw.startswith(("---", "+++", "@@")):
                continue
            add_line(raw)
    else:
        hunks = patch if isinstance(patch, list) else [patch]
        for hunk in hunks:
            if isinstance(hunk, dict):
                lines = hunk.get("lines")
                if isinstance(lines, str):
                    lines = lines.splitlines()
                if isinstance(lines, list):
                    for raw in lines:
                        add_line(raw)
    if not before_lines and not after_lines:
        return None, None
    before = "\n".join(before_lines) + ("\n" if before_lines else "")
    after = "\n".join(after_lines) + ("\n" if after_lines else "")
    return before, after


def parse_session(path: str | Path) -> tuple[list[Turn], FileStateTracker]:
    """Parse the JSONL at `path` into Turn objects + a populated FileStateTracker."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"session JSONL not found: {path}")

    raw = list(_iter_records(path))
    ordered = _walk_dag(raw)
    tracker = FileStateTracker()

    # Harvest tool results keyed by tool_use_id and failed ids. We deliberately do
    # NOT seed every originalFile up front: a later tool result's originalFile is a
    # snapshot at THAT edit, not the session-start state (seeding it retroactively
    # corrupted the earlier edit's replay). Each edit resolves its own tool result
    # during the chronological walk instead.
    tool_results: dict[str, dict] = {}
    failed_ids: set[str] = set()
    for rec in ordered:
        tool_results.update(_extract_tool_results(rec))
        failed_ids.update(_failed_tool_use_ids(rec))

    turns: list[Turn] = []
    turn_id = 0
    seen_edit_paths: set[str] = set()
    # Edits from the most recent edit-bearing assistant turn, carried into a
    # follow-up summary assistant record that continues the same logical turn
    # after a tool_result (no new human prompt in between).
    carry_edits: list[ActualEdit] = []
    after_tool_result = False

    for rec in ordered:
        if not _is_message_record(rec):
            continue
        msg = rec.get("message") or {}
        role = msg.get("role") if isinstance(msg, dict) else rec.get("type")
        if role != "assistant":
            if role == "user" or rec.get("type") == "user":
                if _is_tool_result_record(rec):
                    after_tool_result = True
                else:
                    # A new human prompt starts a fresh logical turn.
                    after_tool_result = False
                    carry_edits = []
            continue
        blocks = _message_content(rec)
        edits = _tool_use_edits(blocks, failed_ids)
        text = _assistant_text(blocks)
        has_tool_use = _has_mutating_tool_use(blocks)

        # Apply edits cumulatively so `before/after` reflect DAG order.
        for edit in edits:
            if not edit.path:
                continue
            first_edit = edit.path not in seen_edit_paths
            res = tool_results.get(edit.tool_use_id) if edit.tool_use_id else None
            if not isinstance(res, dict):
                res = None
            original = res.get("originalFile") if res is not None else None
            patch_before = patch_after = None
            if res is not None and original is None:
                patch_before, patch_after = _patch_sides(res.get("structuredPatch"))

            if original is not None:
                if first_edit:
                    tracker.seed_original(edit.path, original)
                else:
                    # Reconciliation at this edit's own point in the walk; never
                    # retroactively seeds the session-start state.
                    tracker.reconcile(edit.path, original)
                before, after = tracker.apply_edit(edit)
                edit.before_content = before
                edit.after_content = after
                edit.source = "originalFile" if first_edit else "replay"
            elif patch_before is not None:
                if first_edit:
                    if tracker.get(edit.path) is None:
                        tracker.seed_initial(edit.path, patch_before)
                    before, after = tracker.apply_edit(edit)
                    if patch_after is not None:
                        after = patch_after
                        tracker.reconcile(edit.path, after)
                    edit.before_content = before
                    edit.after_content = after
                    edit.source = "patch"
                else:
                    before, after = tracker.apply_edit(edit)
                    edit.before_content = before
                    edit.after_content = after
                    edit.source = "replay"
            else:
                before, after = tracker.apply_edit(edit)
                edit.before_content = before
                edit.after_content = after
                edit.source = "replay"
            seen_edit_paths.add(edit.path)

        carried: list[ActualEdit] = []
        if edits:
            carry_edits = list(edits)
            turn_edits = edits
        elif has_tool_use:
            # A mutating tool call that failed/was denied is not a summary and
            # must not inherit an earlier turn's edits.
            carry_edits = []
            turn_edits = []
        elif after_tool_result and carry_edits and text:
            # Keep existing turn grouping (own tool_calls stay empty) but carry
            # the preceding edit-bearing turn's edits for claim verification.
            carried = list(carry_edits)
            turn_edits = []
        else:
            turn_edits = []
            if not after_tool_result:
                carry_edits = []
        after_tool_result = False

        if not text and not turn_edits:
            continue

        turn_id += 1
        turns.append(
            Turn(
                turn_id=turn_id,
                uuid=rec.get("uuid", ""),
                parent_uuid=rec.get("parentUuid"),
                assistant_text=text,
                tool_calls=turn_edits,
                carried_edits=carried,
                timestamp=rec.get("timestamp"),
            )
        )
    return turns, tracker
