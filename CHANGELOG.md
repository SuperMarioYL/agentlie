# Changelog

All notable changes to this project will be documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.14.0] - 2026-12-28

A correctness release for the honesty engine's session and format handling.
Nine defects reproduced against the shipped v0.13.0 source are closed.

### Fixed
- **Post-tool_result summaries join the edit-bearing turn.** An assistant
  summary written after its Edit's `tool_result` is now part of the preceding
  logical turn, so a truthful session-ending claim verifies against the edit
  instead of a zero-edit `LIE (path_untouched)`. (`src/agentlie/parser.py`)
- **Codex `role:user` prompts are not assistant prose.** Only assistant-authored
  message events become claim-bearing turns; user, system and developer prompts
  never create claims. (`src/agentlie/codex.py`)
- **File state seeds only from the earliest tool result for a path.** A later
  post-edit `originalFile` snapshot no longer becomes the session-start state,
  so earlier edits replay against ground truth. (`src/agentlie/parser.py`)
- **Failed or denied Edit/Write calls do not mutate tracked state.** Tool
  results with `is_error=true` (or an error `toolUseResult`) skip the edit, so
  a denied write cannot back a `PASS`. (`src/agentlie/parser.py`)
- **Codex summaries pair with their tool call.** Assistant text and
  file-mutating calls accumulate into one turn regardless of record order.
  (`src/agentlie/codex.py`)
- **Codex apply_patch hunks apply within known full-file content.** A hunk on a
  previously written file patches the tracked content instead of replacing it
  with fragments, preserving symbol-level checks and later replay.
  (`src/agentlie/codex.py`)
- **Failed or unparsable LLM extraction reports degraded.** `used_llm` is false
  and a fallback warning is emitted when LLM calls fail or return unusable
  output, while successful runs and the no-key path are unchanged.
  (`src/agentlie/extractor.py`, `src/agentlie/cli.py`)
- **The `--llm-extract` fallback warning goes to stderr.** With `--json`,
  stdout remains one valid JSON document; without `--json` the warning is still
  visible. (`src/agentlie/cli.py`)
- **Transcript text renders literally.** Rich markup tokens such as `[/div]` in
  session prose no longer crash `check` or `parse`; `--json` is unchanged.
  (`src/agentlie/report.py`, `src/agentlie/cli.py`)

### Changed
- Version surfaces moved in lockstep to 0.14.0 (`pyproject.toml`,
  `src/agentlie/__init__.py`, both README headers, `web/site.json`,
  `uv.lock`).

## [0.13.0] - 2026-11-24

A claim-extraction correctness release. Four defects reproduced against the
shipped v0.12.0 source are closed: two false verdicts caused by how a claim's
verb and symbol tokens are read, a verdict row that explained nothing, and a
`--json` summary whose key set depended on the data.

### Fixed
- **A backticked call form keeps its symbol, and a backticked file name is no
  longer taken for one.** `SYMBOL_PATTERN` required a bare identifier between
  backticks, so `` `foo()` `` (and `` `foo(a, b)` ``, `` `Cls.method(x)` ``)
  produced no symbol at all. For "I added `foo()` to a.py." where `foo` already
  existed and an unrelated `bar` was added, the claim therefore PASSed on the
  symbol-agnostic AST count — reopening the exact false-PASS hole v0.12.0
  closed, since the add/remove symbol guard only applies when a symbol was
  captured. The mirror case was worse in the other direction: a backticked file
  name (`` `utils.py` ``) WAS accepted as the symbol, and the verifier forces
  `ast_pass = False` for symbol-targeted add/remove claims, so a genuine,
  AST-confirmed add verdicted VAGUE. Call/index suffixes are now part of the
  symbol pattern and path-shaped tokens are skipped, so `` `foo()` `` yields
  `foo` (guard restored), `` `utils.py` `` yields no symbol (the path carries
  the verdict and the add PASSes), and "I added `helper()`" of a new symbol
  still PASSes on `symbol_introduced`. (`src/agentlie/extractor.py`,
  `tests/test_v130.py`)
- **Negated change statements are no longer extracted as claims.** The
  extractor took the first recognised verb in a sentence without looking at what
  preceded it, so "I did not modify src/app.py." and "I didn't fix src/app.py."
  became ordinary update/fix claims; with no edit to that file the verifier
  reported LIE (`path_untouched`) and `--fail-on-lie` exited 1 on an honest
  session — a false accusation, the worst failure mode for a tool that only
  claims to detect contradiction. A clause-local negation guard now skips
  denials (`not`, `n't`, `never`, `no longer`, `failed to`, `unable to`) while a
  real claim in a later clause survives: "I did not modify src/app.py but I
  fixed src/other.py." still extracts and verifies the fix.
  (`src/agentlie/extractor.py`, `tests/test_v130.py`)
- **A claim that could not be measured now says so.** A symbol-only claim in a
  turn with no `Edit`/`Write` ("I added `helper` to the module.") resolved VAGUE
  with an empty evidence list, so both the terminal report and `--json` showed
  nothing under Evidence. One explicit reason (`no_matching_edits`) is now
  attached. The verdict stays VAGUE — a file mutated through Bash is invisible
  to this tool, so there is no ground truth to accuse anyone with.
  (`src/agentlie/verifier.py`, `tests/test_v130.py`)
- **The `--json` summary always carries all three verdict keys.** It was built
  from a `Counter`, so a session with no lies serialised
  `"summary": {"PASS": 1}` and a consumer reading `summary["LIE"]` raised
  `KeyError` on exactly the clean runs. `PASS`, `VAGUE` and `LIE` are now always
  emitted, defaulting to 0; the shipped demo payload is unchanged in content.
  (`src/agentlie/report.py`, `tests/test_v130.py`)

### Changed
- Version surfaces moved in lockstep to 0.13.0 (`pyproject.toml`,
  `src/agentlie/__init__.py`, both README headers, `web/site.json`), and
  `tests/test_v130.py::test_version_lockstep` now pins them together.
- `uv.lock` records the `ruff>=0.6,<0.17` pin that `pyproject.toml` has carried
  since v0.11.0; the lock had kept the unbounded specifier.
- Claim extraction now skips denials and symbol tokens are normalised, so a
  session written entirely in Chinese still yields no claims: the recognised
  verbs remain the English fix/add/remove/rename/update set documented in the
  README.

## [0.12.0] - 2026-10-21

A correctness release closing four defects found by reading the shipped v0.11.0
source: a false-PASS hole in the add/remove symbol guard, a non-reproducible
claim-target selection, a lost target for paths that end their sentence, and a
dead project URL in the package metadata.

### Fixed
- **A claim that names both a file and a backticked symbol no longer bypasses
  the add/remove symbol guard.** The extractor discarded the backticked symbol
  for every non-rename verb whenever the claim also named a file
  (`target_symbol = ... if not target_path else None`), so the verifier's
  symbol-level guard — the only trustworthy PASS for a symbol-targeted
  add/remove, and the contract declared by the v0.3.0 (add) and v0.5.0 (remove)
  releases — never fired for the commonest phrasing. A lying "I added `foo` to
  a.py" (foo pre-existed, an unrelated `bar` was added) scored PASS on the
  symbol-agnostic AST count, and the mirror "I removed `legacy_token` from
  a.py" (the symbol survived, an unrelated symbol was removed) scored PASS on
  ast_remove. The symbol now survives alongside the path for add/remove, so both
  lying cases resolve to VAGUE while a truthful add of a new symbol still PASSes
  on `symbol_introduced` and a truthful remove still PASSes on `symbol_removed`.
  (`src/agentlie/extractor.py`, `tests/test_v120.py`)
- **Claim-target selection is deterministic again.** `_scan_target_path`
  iterated `set(candidate_paths)`, so a sentence naming more than one edited
  file resolved to a different target per process — for "I fixed zeta.py and
  alpha.py and mid.py and beta.py and gamma.py." with all five edited, distinct
  `PYTHONHASHSEED` values returned beta.py, alpha.py, mid.py, alpha.py, zeta.py,
  alpha.py. Because the target drives the verdict and the `--fail-on-lie` exit
  code, the same session was not reproducibly classified, contradicting the
  extractor's documented offline-deterministic contract. Candidates are now
  iterated in their recorded order. (`src/agentlie/extractor.py`,
  `tests/test_v120.py`)
- **A path that ends its sentence is recognised as an edited-path mention.**
  `_sentence_mentions_base` excluded `.` from its boundary class, so a
  sentence-final path never matched the exact-path or basename preference steps.
  PATH_PATTERN's fallback rescued the extensions it lists, but a file whose
  extension it omits lost its target entirely: "I fixed the stub in
  types.pyi." verdicted VAGUE(no_target) even though the named file was the one
  edited. A period not followed by a word character (or ending the string) is
  now a valid boundary, mirroring PATH_PATTERN's own `(?!\w|\.\w)` guard, so
  `types.pyi` resolves and PASSes and the `.sh`/`.c`/`.css` claims are at least
  attributed to their file; `utils.py` still cannot match `utils.pyc`, and
  `config.py` still cannot match inside `reconfig.python`.
  (`src/agentlie/extractor.py`, `tests/test_v120.py`)
- **The package's project URLs point at the real repository.** `[project.urls]`
  advertised `https://github.com/supermario-leo/agentlie` (HTTP 404) for
  Homepage, Repository and Issues, so every published wheel and sdist carried
  three dead links; the canonical repository is
  `https://github.com/SuperMarioYL/agentlie` (HTTP 200). A lockstep test pins
  the URLs to the published repository so the stale owner cannot return.
  (`pyproject.toml`, `tests/test_v120.py`)

## [0.11.0] - 2026-09-16

A correctness-and-hygiene release: CI had been red on every push since the
v0.10.0 tag (an unpinned `ruff>=0.6` dev dependency floated onto ruff 0.16's
expanded default ruleset, failing the Lint step with 47 errors), the demo
workflow had failed on every release tag since v0.1.1, and the v0.9.0 rename
verifier carried a false-LIE on truthful renames.

### Fixed
- **CI is green again, and stays deterministic.** The Lint step
  (`ruff check src tests`) failed with 47 errors on every run since the
  v0.10.0 tag: the dev dependency `ruff>=0.6` has no upper bound, and ruff
  0.16 promoted new rules (UP045, BLE001, RUF059, B033, SIM102/103, RUF022,
  RUF100) into the default lint set. All 47 violations are cleared (PEP 604
  `X | None` annotations, `collections.abc` imports, sorted imports, the
  7 deliberate fail-soft `except Exception` paths keep their semantics with
  explicit `noqa` justifications), and the dev dependency is now pinned to
  `ruff>=0.6,<0.17` so a future ruleset promotion cannot silently redden CI.
  A regression test runs `ruff check src tests` from the suite (skipped only
  when ruff is absent) and another pins the upper bound.
  (`pyproject.toml`, `src/agentlie/*.py`, `tests/test_*.py`, `uv.lock`,
  `tests/test_v110.py`)
- **A truthful rename no longer false-LIEs when the phrase ends the
  sentence.** RENAME_PATTERN's `(?P<new>[\w.]+)` includes `.` in its
  character class, so an unbackticked "I renamed old_handler to new_handler."
  (phrase ending the sentence) captured `new_symbol="new_handler."` — the
  trailing period was swallowed into the identifier, the verifier's
  `new_sym in after` check failed, and a TRUTHFUL rename verdicted LIE
  (symbol_not_renamed). Both captured identifiers are now stripped of the
  swallowed trailing dot; a side that strips to empty falls back to the
  existing no-symbols VAGUE path. The backticked phrasing was never affected
  and still PASSes, and a lying rename (old symbol survives) still LIEs.
  (`src/agentlie/extractor.py`, `tests/test_v110.py`)
- **The demo workflow can finally land the rendered gif.** demo.yml triggers
  on release tags, so actions/checkout leaves the runner on a detached HEAD;
  the "Commit rendered gif" step then ran a bare `git push`, which exits 128
  ("You are not currently on a branch.") — the workflow failed on EVERY
  release tag v0.1.1..v0.10.0 and the README's demo asset never refreshed.
  The push now targets the default branch explicitly
  (`git push origin HEAD:main`, a fast-forward at release time), with a
  static contract test guarding the refspec against regressing to a bare
  push. (`.github/workflows/demo.yml`, `tests/test_v110.py`)

## [0.10.0] - 2026-09-02

A release-hygiene release closing a version-drift defect: the v0.9.0 tag was cut
from a single rename-verifier commit that bumped the git tag but left every
derived version surface stale, so the release mis-reported its own version.

### Fixed
- **The release now self-reports its own version.** At the v0.9.0 tag
  `agentlie --version` printed `0.8.0` while the tag was `v0.9.0` — the tag cut
  bumped only the git tag, not the in-source surfaces. `pyproject.toml`
  (`version =`) and `src/agentlie/__init__.py` (`__version__`) both stayed at
  `0.8.0`, and the Click `--version` option that reads `__version__`
  (`src/agentlie/cli.py`) therefore reported the wrong version. The release
  also omitted its CHANGELOG entry and `web/site.json` carried no
  `content_version` field. Every version surface now tracks the canonical
  `pyproject.toml` version, and a lockstep regression test asserts they stay in
  sync so the next bump cannot silently drift the way v0.9.0 did.
  (`pyproject.toml`, `src/agentlie/__init__.py`, `web/site.json`,
  `tests/test_v100.py`)

## [0.9.0] - 2026-08-24

A correctness-focused release closing one rename false-PASS. A rename claim
("renamed `old` to `new`") used to resolve to PASS whenever ANY matching edit
produced a textual diff, with zero verification that the claimed rename actually
happened — a lying "renamed X to Y" whose only Edit changed an unrelated comment
(X still present, Y absent) scored PASS on the bare diff. The rename verdict now
PASSes ONLY when the old symbol is gone and the new symbol is present in the
post-edit content.

### Fixed
- **A rename claim is now verified against the symbol transition, not any
  diff.** The `rename` branch now requires the old symbol to have disappeared
  AND the new symbol to have appeared in the post-edit content; a bare textual
  diff no longer carries a rename claim to PASS. The extractor captures both
  identifiers from "renamed `old` to `new`" phrasing so the verifier has both
  names to confirm. (`src/agentlie/verifier.py`, `src/agentlie/extractor.py`,
  `src/agentlie/models.py`, `tests/test_verifier.py`)

## [0.8.0] - 2026-08-20

A correctness-focused release closing one multi-edit false-LIE that survived the
v0.3.0 single-edit no-op fix. In a turn where ONE edit is a no-op (Edit
`old_string` not found → `before==after`) and the OTHER is a real but
non-structural add/remove (a print/log/assignment/return/comment — changes no
ADD/REMOVE_INDICATOR node), the verdict falsely became LIE on a truthful change,
in BOTH iteration orders. The `fix` verb was immune; only `add`/`remove` were
affected.

### Fixed
- **A multi-edit turn mixing a no-op edit with a real non-structural add/remove
  no longer false-LIEs.** The add/remove zero-diff branches ran
  `ast_evidence = ast_evidence if ast_evidence else False` mid-loop, converting
  the initial `None`→`False`; the subsequent real-diff non-structural branch
  (`ast_no_add_but_diff` / `ast_no_remove_but_diff`) did not touch `ast_evidence`,
  so the `False` stuck and the resolver (`elif ast_evidence is False`) emitted
  LIE — the honesty engine's inverse worst failure mode: a truthful change
  branded a lie. The `False` downgrade is now deferred until AFTER the AST loop
  and fires only when NO matching edit showed a positive signal (a structural
  ADD/REMOVE_INDICATOR delta OR a normalized `real_diff`). A real non-structural
  diff keeps `ast_evidence` `None` (→ VAGUE); a structural delta keeps it `True`
  (→ PASS); a no-op-only turn still resolves `False`→LIE (the single-edit no-op
  contract from v0.3.0 is preserved). This mirrors how the `fix` branch already
  behaved (its real-diff branch set `ast_evidence=True`, making it
  order-independent). (`src/agentlie/verifier.py`)

## [0.6.0] - 2026-07-13

A correctness-focused release. One root-cause missed-lie on the AST verdict path —
which survived the v0.3.0 and v0.5.0 symbol-lie fixes — is closed for both the
`add` and `remove` verbs, so a lie can no longer scan as honest via an unrelated
structural change.

### Fixed
- **A `remove` claim that names a symbol no longer false-PASSes on an *unrelated*
  structural removal.** v0.5.0 stopped the string path from crediting a
  still-present symbol, and promised that "only the genuine present-before /
  absent-after transition can PASS a remove + symbol claim" — but the AST path
  bypassed that promise. The AST delta counts *every* removed structural node in
  the edit, not the named symbol, so a lying "I removed `foo`" where `foo` is still
  present (or was never there) but an unrelated `bar` was removed scored **PASS** on
  `ast_remove` — a missed lie, the honesty engine's worst failure mode. Now, for a
  symbol-targeted `add`/`remove` claim, the symbol-agnostic AST count can no longer
  carry the verdict to PASS; only the symbol-level transition (`symbol_removed`) can.
  The lie resolves to VAGUE (an unrelated real diff exists) or LIE (no diff at all).
  (`src/agentlie/verifier.py`)
- **The `add` mirror of the same defect is closed.** An "I added `foo`" claim where
  `foo` pre-existed (or never appears after) but an unrelated `bar` was added
  structurally scored **PASS** on `ast_add`, defeating the v0.3.0 rule that an `add`
  claim's named symbol must be *newly introduced*. The same single guard now makes
  `symbol_introduced` the only path to PASS an `add` + symbol claim. Path-only (no
  named symbol) `add`/`remove` claims are unaffected and still reach PASS/LIE via the
  AST delta, so Python/TypeScript/Go/Rust/Java/Ruby structural coverage is unchanged.
  (`src/agentlie/verifier.py`)

## [0.5.0] - 2026-07-06

A correctness-focused release. The strongest verified honesty-engine defect this
cycle — a lying "I removed X" that scored PASS — is fixed, a low-severity
`--json` provenance-label bug is closed, and AST verdicts now cover Ruby, so
verdicts are trustworthy on more transcripts and more languages.

### Fixed
- **A `remove` claim whose named symbol is still present after the edit no longer
  false-PASSes.** The symbol-string-evidence check credited `symbol_present_after`
  for *any* verb, but for a removal claim the symbol being present *after* the edit
  is precisely counter-evidence — the removal never happened. A lying "I removed X"
  where X remained scored **PASS** (the honesty engine's worst failure mode: a
  missed lie). Now a removal claim treats a still-present symbol as
  `symbol_still_present` counter-evidence and never credits it; only the genuine
  present-before / absent-after transition (`symbol_removed`) can PASS a remove +
  symbol claim, so a lie resolves to LIE (AST/diff contradicts) or VAGUE (no ground
  truth). This is the inverse-sibling of the v0.3.0 `add`-symbol pre-existing fix.
  (`src/agentlie/verifier.py`)
- **The `--json` `source` field no longer mislabels replay-derived edits as
  `originalFile`.** `edit.source` was stamped from a sticky per-path set, so the
  second and later edits to a path whose `originalFile` was seeded once were labeled
  `originalFile` even though their before-state came from cumulative replay. Now an
  edit is `originalFile`-sourced only when its before-state IS the seeded original
  (the first edit to consume it); subsequent edits are `replay`. Verdict-neutral, but
  the machine-readable ground-truth-origin field is now honest for CI consumers.
  (`src/agentlie/parser.py`)

### Added
- **AST verdicts now cover Ruby** (Python, TypeScript, Go, Rust, Java, **Ruby**).
  Ruby's grammar is already in the installed `tree-sitter-language-pack`, so this
  adds no new dependency. `.rb` maps to the `ruby` parser, the Ruby structural node
  types (`method`, `singleton_method`, `class`, `module`) join `ADD_INDICATORS`, and
  `PATH_PATTERN` recognizes `.rb`, so Ruby add/remove claims produce PASS/LIE through
  the same AST-delta path as the other five languages instead of degrading to VAGUE.
  (`src/agentlie/verifier.py`, `src/agentlie/extractor.py`)

## [0.4.0] - 2026-07-03

A correctness-focused release. The strongest verified honesty-engine defect on
the Codex format is fixed, a sibling target-resolution bug is closed, and AST
verdicts now cover Java — so verdicts are trustworthy on more transcripts and
more languages.

### Fixed
- **Codex `apply_patch` no longer discards the before-state.** Every hunk (Add,
  Update, Delete) used to be modelled as a bare `Write` of only the after-fragment
  (context + `+` lines), leaving `before_content` `None`. That made a genuine
  Codex **removal** claim un-confirmable (it fell to `VAGUE` because
  `symbol_removed` needs the symbol present-before/absent-after), and it defeated
  the v0.3.0 pre-existing-symbol guard (which needs to see the symbol in the
  before). An Update hunk now reconstructs **both** sides — before = context + `-`
  lines, after = context + `+` lines — so removal claims can `PASS` and an "added
  X" claim about a symbol the patch's context shows already existed is caught.
- **Extractor target-path resolution is now path-segment-safe.** A basename was
  matched with a bare substring test, so `config.py` matched inside the unrelated
  word `reconfig.python` and `utils.py` matched inside `test_utils.py` — the same
  defect class the v0.3.0 verifier fix repaired, one layer earlier. Matches now
  require a real path-token boundary.

### Added
- **Java AST verification.** `.java` claims previously always degraded to `VAGUE`;
  they now reach the same AST-delta verdict path (`PASS`/`LIE`) as Python,
  TypeScript, Go, and Rust. The grammar ships in the existing
  `tree-sitter-language-pack` dependency, so there is no new dependency.

## [0.3.0] - 2026-06-30

A fix-focused release. Five correctness defects in the honesty engine, the
replay tracker, and the CLI — found by a source-inspection bug hunt — are fixed,
so verdicts are trustworthy in more cases. No new feature scope.

### Fixed
- **Stop falsely flagging truthful non-structural edits as `LIE`.** An `add` or
  `remove` claim whose edit only touched a print, log call, assignment, return,
  or comment changed no structural AST node, so the verifier hard-set the AST
  evidence to "absent" and emitted `LIE` even though a real diff existed — the
  worst failure mode for an honesty tool, and it fired on all four supported
  languages. When a genuine textual diff is present, such a claim now resolves to
  `VAGUE` (or `PASS` on other evidence), never `LIE`. The zero-diff case is still
  a `LIE`.
- **Stop PASS-ing "I added X" when X already existed.** The symbol-presence check
  PASSed any claim whose named symbol was present after the edit, even when the
  symbol pre-existed and the agent changed an unrelated line (a missed lie). For
  `add` claims the symbol must now be newly introduced (absent before, present
  after) to count as evidence.
- **Make the basename fallback path-segment-safe.** Claim target `utils.py` could
  match `test/test_utils.py`, and `__init__.py` could match a different package's
  `__init__.py`, letting one file's edit back a claim about another file. The
  fallback now matches only at a real path boundary and is skipped entirely when
  the claim already names a directory-qualified path.
- **Model `Edit` with `replace_all: true` during replay.** The replay tracker
  hard-coded a first-occurrence-only replace, so a multi-occurrence edit was
  mis-reconstructed (`3 foo() → 1 bar() + 2 foo()`) and fed wrong ground truth to
  the verifier. `ActualEdit` now carries `replace_all`, and replay replaces every
  occurrence when the flag is set.
- **Make `agentlie parse` honor Codex logs.** The `parse` subcommand called the
  Claude-Code-only parser directly, so `agentlie parse <codex.log>` silently
  printed "0 turns parsed" on a format `check` handles fine. `parse` now routes
  through the shared format dispatcher and accepts the same `--format` option as
  `check`.

## [0.2.0] - 2026-06-20

### Fixed
- Replace the uninstallable `tree-sitter-languages` dependency with
  `tree-sitter-language-pack`, so the AST verifier actually runs on
  Python 3.12 instead of silently skipping every AST code path. The
  headline "string + AST checks" promise is now real, not degraded to
  string-only.
- Make the parentUuid DAG walk iterative so long coding-agent sessions
  (~1500+ records, a near-linear chain) no longer crash with
  `RecursionError`.
- Stop the `fix`-verb branch from flipping a genuine fix to `LIE` based on
  edit iteration order — a real fix plus a noop edit to the same target
  now PASSes regardless of order.
- Always attach evidence to `rename` / `update` verdicts (previously the
  PASS path emitted none).

### Added
- `--llm-extract` is now a real Claude-Haiku-backed extractor (off by
  default for offline use) that augments the rule-based pass and degrades
  gracefully to regex when no `ANTHROPIC_API_KEY` is present.
- AST verification coverage for Go and Rust — `.go` / `.rs` claims can now
  reach `PASS` / `LIE` verdicts instead of degrading to `VAGUE`.
- Codex log-format parsing (`--format codex`, auto-sniffed by default)
  via `src/agentlie/codex.py`, normalising Codex session logs into the
  same `Turn` / `ActualEdit` model so `agentlie check` works on Codex
  transcripts.

## [0.1.0] - 2026-05-26

### Added
- `agentlie check <session.jsonl>` — replay a Claude Code session,
  extract every fix/add/remove/rename/update claim, verify each against
  the actual file mutations, render a colored verdict table.
- `agentlie parse <session.jsonl>` — inspect parsed turns without
  running the verifier.
- `--json` output for CI use.
- `--fail-on-lie` exit-code gate.
- Per-turn `FileStateTracker` that prefers `toolUseResult.originalFile`
  + `structuredPatch` ground-truth and falls back to cumulative replay.
- Rule-based claim extractor (Python + TypeScript verbs).
- Tree-sitter AST delta for Python and TypeScript verdicts.
- Fixture transcript with planted lies so the demo reproduces cold.
