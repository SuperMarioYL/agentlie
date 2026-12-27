"""Extract claim spans from assistant turn text.

Rule-based first (cheap, offline, deterministic). Optional LLM fallback
gated behind --llm-extract for the cases where natural-language phrasing
doesn't match our regex set.

A "claim" is a sentence-like span where the assistant asserts a code
change was made. We normalise to a verb in:

    fix | add | remove | rename | update

and try to capture a target — a file path or symbol name. Both are
optional; a claim with no target is allowed but will almost always
verdict as VAGUE downstream.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable

from agentlie.models import ClaimEditPair, ClaimSpan, Turn, Verdict

# Default Haiku model for the optional LLM extractor (m4). Overridable via env
# so the extractor keeps working when Anthropic renames the latest Haiku snapshot.
LLM_MODEL = os.environ.get("AGENTLIE_LLM_MODEL", "claude-3-5-haiku-latest")

_VALID_VERBS = {"fix", "add", "remove", "rename", "update"}

VERB_SYNONYMS: dict[str, str] = {
    "fix": "fix",
    "fixed": "fix",
    "fixes": "fix",
    "patch": "fix",
    "patched": "fix",
    "resolve": "fix",
    "resolved": "fix",
    "add": "add",
    "added": "add",
    "adds": "add",
    "introduce": "add",
    "introduced": "add",
    "create": "add",
    "created": "add",
    "implement": "add",
    "implemented": "add",
    "remove": "remove",
    "removed": "remove",
    "removes": "remove",
    "delete": "remove",
    "deleted": "remove",
    "drop": "remove",
    "dropped": "remove",
    "rename": "rename",
    "renamed": "rename",
    "renames": "rename",
    "update": "update",
    "updated": "update",
    "updates": "update",
    "refactor": "update",
    "refactored": "update",
    "modify": "update",
    "modified": "update",
}

VERB_PATTERN = re.compile(
    r"\b(?:I('?ve| have)?\s+)?(?P<verb>"
    + "|".join(sorted(VERB_SYNONYMS.keys(), key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)

# The trailing ``(?!\w|\.\w)`` guard stops the extension from being matched inside a
# longer word — e.g. ``reconfig.python`` must NOT yield ``reconfig.py`` — while still
# allowing a path that ends a sentence (``main.py.`` → ``main.py``, since the trailing
# ``.`` is followed by a non-word char).
PATH_PATTERN = re.compile(
    r"`?(?P<path>(?:[./~]?[\w./-]+/)*[\w.-]+\.(?:py|ts|tsx|js|jsx|go|rs|java|rb|md|yml|yaml|json|toml))(?!\w|\.\w)`?"
)

SYMBOL_PATTERN = re.compile(
    r"`(?P<sym>[A-Za-z_][\w.]*)(?:\([^`]*\)|\[[^`]*\])?`"
)

# A backticked token that ends in a source-file extension is a PATH target, not a
# symbol: `utils.py` in "I added validation to `utils.py`" names the file the claim
# is about. The verifier treats any non-None target_symbol as an assertion it must
# satisfy at symbol level (ast_pass=False for symbol add/remove), so letting a
# file name through degraded a genuine, AST-confirmed add to VAGUE.
_PATH_EXT_RE = re.compile(
    r"\.(?:py|pyi|ts|tsx|js|jsx|go|rs|java|rb|md|yml|yaml|json|toml|sh|cfg|ini|txt|css|html)$",
    re.IGNORECASE,
)

# Capture "renamed `old` to `new`" phrasing so a rename claim carries BOTH
# identifiers. The verifier needs the old name (did it disappear?) and the new
# name (did it appear?) to confirm a rename rather than PASS on any unrelated
# textual diff — the README contract is "rename 看 symbol 是否真消失/出现".
RENAME_PATTERN = re.compile(
    r"\brenamed\s+`?(?P<old>[\w.]+)`?\s+to\s+`?(?P<new>[\w.]+)`?",
    re.IGNORECASE,
)

# A "claim sentence" is roughly a sentence containing a recognised verb.
SENTENCE_SPLIT = re.compile(r"(?<=[.!?。！？])\s+|\n+")

# A sentence may name a change the agent did NOT make: "I did not modify a.py",
# "I didn't fix a.py", "I never added the flag", "unable to update a.py". The verb
# pattern matches the verb regardless, so without this guard a truthful denial
# becomes a positive claim and the verifier's path_untouched rule reports a false
# LIE — plus a non-zero --fail-on-lie exit code for an honest session.
NEGATION_CUE = re.compile(
    r"n't\b|\bnot\b|\bnever\b|\bno longer\b|\bfailed to\b|\bunable to\b",
    re.IGNORECASE,
)

# Clauses whose tail is inspected for a negation cue. Clause-local so
# "I did not modify A but I fixed B" keeps the fix claim about B.
CLAUSE_BREAK = re.compile(
    r"[,;:]|\b(?:but|then|so|however|although|though)\b", re.IGNORECASE
)


def _is_negated(sentence: str, verb_start: int) -> bool:
    """True when the verb is negated within its own clause."""
    prefix = sentence[:verb_start]
    clause = CLAUSE_BREAK.split(prefix)[-1]
    return NEGATION_CUE.search(clause) is not None


def _split_sentences(text: str) -> list[tuple[str, int, int]]:
    """Return (sentence, start, end) tuples."""
    out: list[tuple[str, int, int]] = []
    cursor = 0
    parts = SENTENCE_SPLIT.split(text)
    for part in parts:
        if not part.strip():
            cursor += len(part) + 1
            continue
        start = text.find(part, cursor)
        if start == -1:
            start = cursor
        end = start + len(part)
        out.append((part.strip(), start, end))
        cursor = end
    return out


def _sentence_mentions_base(sentence: str, base: str) -> bool:
    """True if ``base`` appears in ``sentence`` as a whole path token, not a bare
    substring.

    A bare ``base in sentence`` is not path-segment-safe: the basename ``config.py``
    would match inside the unrelated word ``reconfig.python`` — the same class of
    defect the verifier's ``_matching_edits`` basename fallback had to fix. We require
    the match to sit at a token boundary: the characters flanking the basename must not
    be part of a larger path/identifier token (word chars, ``.``, ``/``, ``-``). A
    leading ``/`` is fine (a real path segment boundary).
    """
    boundary = r"[^\w./\\-]"
    # A trailing "." that is not followed by a word char is a sentence/segment
    # boundary, so a path that ends its sentence ("... in src/auth.py.") is still
    # recognised as a mention. Without it the two edited-path preference steps
    # below never match a sentence-final path, and a claim about a file whose
    # extension is outside PATH_PATTERN loses its target entirely. A dot followed
    # by a word char stays excluded, so `utils.py` still cannot match `utils.pyc`.
    pattern = rf"(?:^|{boundary}|/)" + re.escape(base) + rf"(?={boundary}|\.(?!\w)|$)"
    return re.search(pattern, sentence) is not None


def _scan_target_path(sentence: str, candidate_paths: Iterable[str]) -> str | None:
    """Find a file path in the sentence, preferring ones the agent actually edited."""
    # Iterate the candidates in their recorded order, never over a set: the chosen
    # target drives the verdict (and the --fail-on-lie exit code), so a set's hash
    # order made one sentence classify differently per process (PYTHONHASHSEED).
    ordered = list(dict.fromkeys(p for p in candidate_paths if p))
    # 1. exact mention of one of the edited paths — but only at a real path-token
    #    boundary, so a bare-basename candidate like ``config.py`` can't match inside
    #    the unrelated word ``reconfig.python`` (a plain ``path in sentence`` substring
    #    test is not path-segment-safe; the tail of a full path like ``src/utils.py``
    #    still matches because its flanking chars are boundaries).
    for path in ordered:
        if _sentence_mentions_base(sentence, path):
            return path
    # 2. tail-of-path mention (basename match) — same boundary discipline, so
    #    ``utils.py`` can't match ``test_utils.py``.
    for path in ordered:
        base = path.rsplit("/", 1)[-1]
        if base and base != path and _sentence_mentions_base(sentence, base):
            return path
    # 3. any path-looking token
    m = PATH_PATTERN.search(sentence)
    return m.group("path") if m else None


def _scan_target_symbol(sentence: str) -> str | None:
    """First backticked symbol in the sentence, ignoring backticked file names.

    The call/index suffix (``foo()``, ``foo(a, b)``, ``Cls.method(x)``, ``foo[T]``)
    is part of SYMBOL_PATTERN so the commonest spelling keeps its symbol — dropping
    it silently re-opened the v0.12.0 add/remove symbol-guard bypass.
    """
    for match in SYMBOL_PATTERN.finditer(sentence):
        sym = match.group("sym")
        if "/" in sym or _PATH_EXT_RE.search(sym):
            # A backticked path is the claim's file target, never its symbol.
            continue
        return sym
    return None


def _edits_for_claim(
    turn: Turn, target_path: str | None, target_symbol: str | None
) -> list:
    """Edits this claim should be verified against.

    Normal turns contribute their own ``tool_calls``. A follow-up summary with
    no own edits may carry the preceding edit-bearing turn's edits; borrow them
    only when the claim targets one of those edits (or a symbol), so existing
    turn grouping/parse output and unrelated claims stay untouched.
    """
    if turn.tool_calls:
        return list(turn.tool_calls)
    carried = list(getattr(turn, "carried_edits", []) or [])
    if not carried:
        return []
    if target_path:
        return [
            e
            for e in carried
            if e.path == target_path or e.path.endswith("/" + target_path)
        ]
    if target_symbol:
        return carried
    return []


def extract_claims(turns: list[Turn]) -> list[ClaimEditPair]:
    """Walk every turn, extract claim spans, attach the turn's tool calls."""
    pairs: list[ClaimEditPair] = []
    for turn in turns:
        text = turn.assistant_text
        if not text:
            continue
        source_edits = turn.tool_calls or getattr(turn, "carried_edits", [])
        candidate_paths = [e.path for e in source_edits if e.path]
        for sentence, _, _ in _split_sentences(text):
            # First NON-negated verb: a denial earlier in the sentence must not
            # hide a real claim in a later clause ("I did not modify A but I
            # fixed B" still yields the fix claim about B).
            m = next(
                (
                    candidate
                    for candidate in VERB_PATTERN.finditer(sentence)
                    if not _is_negated(sentence, candidate.start())
                ),
                None,
            )
            if m is None:
                continue
            verb_raw = m.group("verb").lower()
            verb = VERB_SYNONYMS.get(verb_raw, verb_raw)
            target_path = _scan_target_path(sentence, candidate_paths)
            new_symbol: str | None = None
            if verb == "rename":
                # A rename claim keeps its target_symbol even when a path is also
                # named — unlike add/remove, which null it out so the path alone
                # carries the verdict. Capture both the old and new identifier so
                # the verifier can confirm the symbol really disappeared/reappeared.
                rm = RENAME_PATTERN.search(sentence)
                if rm:
                    # `[\w.]+` includes '.' so a sentence-final period is swallowed
                    # into the captured identifier ("...renamed old to new." ->
                    # new="new."), and identifiers never legitimately end with a
                    # dot — strip it, or the verifier's `new_sym in after` check
                    # false-LIEs a truthful rename (the tool's worst failure mode).
                    old = rm.group("old").rstrip(".")
                    new = rm.group("new").rstrip(".")
                if rm and old and new:
                    target_symbol = old
                    new_symbol = new
                else:
                    target_symbol = _scan_target_symbol(sentence)
            elif verb in {"add", "remove"}:
                # Keep the backticked symbol even when the claim also names a path.
                # Nulling it here (the pre-v0.12.0 behaviour) silently disabled the
                # verifier's symbol-level guard (verifier.py:410 — the v0.3.0 add /
                # v0.5.0 remove contracts) for the commonest phrasing, so a lying
                # "I added `foo` to a.py" (foo pre-existed, an unrelated symbol
                # added) false-PASSed on the symbol-agnostic AST count.
                target_symbol = _scan_target_symbol(sentence)
            else:
                # update (and any future soft verb): intentionally vague — the path
                # alone carries the verdict, so a symbol is not needed.
                target_symbol = _scan_target_symbol(sentence) if not target_path else None
            claim = ClaimSpan(
                text=sentence,
                verb=verb,
                target_path=target_path,
                target_symbol=target_symbol,
                new_symbol=new_symbol,
            )
            # Edits scoped to this turn (or carried into a matching summary) —
            # verifier will weigh by path match.
            pairs.append(
                ClaimEditPair(
                    turn_id=turn.turn_id,
                    claim=claim,
                    edits=_edits_for_claim(turn, target_path, target_symbol),
                    verdict=Verdict.VAGUE,
                )
            )
    return pairs


# --------------------------------------------------------------------------- #
# m4 — optional Claude-Haiku-backed extractor.
#
# The rule-based pass above is deterministic and offline but misses claims whose
# phrasing doesn't hit the regex set ("I went ahead and got rid of the dead
# import", "wired the handler so the 500 stops"). When --llm-extract is set AND
# an API key is present, we ask Haiku to enumerate change-claims as structured
# JSON, then merge any that the rule-based pass didn't already cover. Any
# failure (no key, no SDK, network/parse error) degrades silently to the
# rule-based result — the flag is additive, never load-bearing.
# --------------------------------------------------------------------------- #

_LLM_SYSTEM = (
    "You extract code-change claims from a coding agent's assistant message. "
    "A claim is a span where the agent asserts it changed code. For each claim, "
    "return a normalised verb (one of: fix, add, remove, rename, update), the "
    "verbatim claim text, and an optional target file path the agent named. "
    "Only include genuine change assertions — ignore questions, plans, and "
    "descriptions of what code already does. Respond with a single JSON object "
    '{"claims": [{"verb": "...", "text": "...", "target_path": "... or null"}]}.'
)


def _anthropic_client():
    """Return an Anthropic client, or None if the SDK or key is unavailable."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic  # type: ignore
    except Exception:  # noqa: BLE001 — optional dep; --llm-extract degrades to regex
        return None
    try:
        return anthropic.Anthropic()
    except Exception:  # noqa: BLE001 — a bad key/config must degrade, not crash `check`
        return None


def _llm_extract_turn(client, turn: Turn) -> list[ClaimSpan] | None:
    """Ask Haiku for the change-claims in one turn's assistant text.

    Returns ``None`` when the call failed or the response was truncated /
    unparsable, and ``[]`` only for a well-formed empty ``claims`` list — so
    the caller can distinguish "nothing to say" from "the LLM pass degraded".
    """
    text = turn.assistant_text or ""
    if not text.strip():
        return []
    try:
        resp = client.messages.create(
            model=LLM_MODEL,
            max_tokens=1024,
            system=_LLM_SYSTEM,
            messages=[{"role": "user", "content": text}],
        )
        raw = "".join(
            block.text for block in resp.content if getattr(block, "type", None) == "text"
        )
    except Exception:  # noqa: BLE001 — any API/transport failure degrades to rule-based
        return None
    raw = raw.strip()
    if not raw:
        return None
    # Tolerate fenced or prose-wrapped JSON.
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except Exception:  # noqa: BLE001 — model output is untrusted; parse failure degrades
        return None
    if not isinstance(data, dict):
        return None
    claims = data.get("claims")
    if not isinstance(claims, list):
        return None
    source_edits = turn.tool_calls or getattr(turn, "carried_edits", [])
    candidate_paths = [e.path for e in source_edits if e.path]
    spans: list[ClaimSpan] = []
    for item in claims:
        if not isinstance(item, dict):
            continue
        verb = str(item.get("verb", "")).lower().strip()
        verb = VERB_SYNONYMS.get(verb, verb)
        if verb not in _VALID_VERBS:
            continue
        ctext = str(item.get("text", "")).strip()
        if not ctext:
            continue
        target_path = item.get("target_path") or None
        if target_path and candidate_paths:
            # Prefer an actually-edited path when the model names a bare basename.
            target_path = _scan_target_path(str(target_path), candidate_paths) or str(target_path)
        spans.append(
            ClaimSpan(
                text=ctext,
                verb=verb,
                target_path=str(target_path) if target_path else None,
                target_symbol=_scan_target_symbol(ctext) if not target_path else None,
            )
        )
    return spans


def extract_claims_llm(turns: list[Turn]) -> tuple[list[ClaimEditPair], bool]:
    """Rule-based extraction augmented by a Haiku pass.

    Returns (pairs, used_llm). ``used_llm`` is False when the LLM path was
    unavailable (no key / no SDK) OR any turn's LLM call failed / was
    unparsable, so the caller can warn that the result is rule-based only. A
    failed turn never silently masquerades as a successful LLM-augmented run.
    New LLM-only claims are appended to the rule-based pairs; duplicates (same
    verb + overlapping text within a turn) are dropped.
    """
    pairs = extract_claims(turns)
    client = _anthropic_client()
    if client is None:
        return pairs, False

    seen: set[tuple[int, str, str]] = {
        (p.turn_id, p.claim.verb, _norm(p.claim.text)) for p in pairs
    }
    failed = 0
    responded = 0
    for turn in turns:
        if not (turn.assistant_text or "").strip():
            continue
        spans = _llm_extract_turn(client, turn)
        if spans is None:
            failed += 1
            continue
        responded += 1
        for span in spans:
            key = (turn.turn_id, span.verb, _norm(span.text))
            if key in seen or _overlaps(turn.turn_id, span, seen):
                continue
            seen.add(key)
            pairs.append(
                ClaimEditPair(
                    turn_id=turn.turn_id,
                    claim=span,
                    edits=_edits_for_claim(turn, span.target_path, span.target_symbol),
                    verdict=Verdict.VAGUE,
                )
            )
    pairs.sort(key=lambda p: p.turn_id)
    if failed or responded == 0:
        return pairs, False
    return pairs, True


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


def _overlaps(turn_id: int, span: ClaimSpan, seen: set[tuple[int, str, str]]) -> bool:
    """True if a rule-based claim in the same turn substantially covers this span."""
    norm = _norm(span.text)
    for tid, verb, text in seen:
        if tid != turn_id or verb != span.verb:
            continue
        if norm in text or text in norm:
            return True
    return False
