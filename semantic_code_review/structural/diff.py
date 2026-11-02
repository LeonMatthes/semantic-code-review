"""Deterministic base→head symbol delta (ADR 0001).

The `Symbol` forest carries *where the code is*; this module carries
*what changed between two revisions*. Buckets are a `qualified_name`
set-diff over the flattened base and head forests, refined by comparing
the two sides' declared signature and span text:

  * added     — qualified name present on head only
  * removed   — present on base only
  * modified  — present on both, and the code differs; `reason` says
                whether the *declaration* moved (`SIGNATURE` — an API
                change) or only the body (`BODY`)
  * moved     — present on both with byte-identical span text: a pure
                relocation, no code change

`moved` is a bucket rather than a `reason` on `modified` because it is
the overwhelming majority and carries no information about the change:
on a measured 6-file diff, 244 of 262 same-name-both-sides symbols had
shifted only because lines above them moved. Keeping them out of
`modified` means "what changed" needs no filtering by every consumer.

Span *text* is what every comparison here turns on — not the span. A
body edit that adds and removes the same number of lines preserves
`end - start`, so a length comparison reports it as a pure shift;
measured on the same diff, that misfiled one of the six real API
changes. Conversely an in-place edit that leaves the span byte-for-byte
unmoved *is* flagged: the range is not the signal.

Cross-file relocation is resolved in `merge`, diff-wide: a qualified
name that is `removed` at one path and `added` at another *with
identical span text* is one move, not two events, and collapses into a
single `moved` entry carrying `from_path`. Identity is required, not
similarity — `qualified_name` is only unique within a file, so two
unrelated files each defining `helper` must not be linked. A symbol
that both moved file and changed stays as separate added/removed
entries; calling those one event would be an inference, and ADR 0001
keeps this layer to parse-and-compare. The rule reads a one-line
boilerplate definition (`log = logging.getLogger(__name__)` deleted from
one module, present in another) as a move. Deterministically true, and
not worth a span-length threshold to suppress.

Each `ChangedSymbol` carries its `path` (the delta is diff-wide, across
files) and the span on its *live* side: head for added/modified/moved,
base for removed.
"""

from __future__ import annotations

import enum
import hashlib
from collections.abc import Iterable

from pydantic import BaseModel, Field

from .symbols import Symbol, SymbolRange


class ChangeReason(enum.StrEnum):
    """Why a symbol is in `SymbolDelta.modified`."""

    SIGNATURE = "signature"
    """The declared header differs — an API change."""

    BODY = "body"
    """The header is unchanged; the implementation differs."""


class ChangedSymbol(BaseModel):
    """One symbol that changed between base and head.

    Flat (the tree is flattened by `qualified_name` before diffing), so
    `children` is intentionally absent. `range` is the symbol's span on
    its live side — head for added/modified/moved, base for removed.
    `reason` is set on `modified` entries only. `from_path` is set on a
    `moved` entry whose relocation crossed files, and names the base-side
    path.

    `body_sha` digests the symbol's span text. It is the comparison key
    for `moved` — including across files, where `merge` has the entries
    but not the sources — and is excluded from every serialisation: it is
    an internal identity, not part of the `Symbol` currency the ADR pins.
    """

    path: str
    kind: str
    name: str
    qualified_name: str
    range: SymbolRange
    signature: str | None = None
    reason: ChangeReason | None = None
    from_path: str | None = None
    body_sha: str = Field(exclude=True)


class SymbolDelta(BaseModel):
    """The diff-wide structural delta, bucketed by what changed."""

    added: list[ChangedSymbol] = Field(default_factory=list)
    removed: list[ChangedSymbol] = Field(default_factory=list)
    modified: list[ChangedSymbol] = Field(default_factory=list)
    moved: list[ChangedSymbol] = Field(default_factory=list)


def flatten(symbols: list[Symbol]) -> dict[str, Symbol]:
    """Map `qualified_name → Symbol` over the whole forest, depth-first.

    Within a file `qualified_name` is unique (the dotted path through
    enclosing definitions), so collisions don't occur; insertion order
    is source order, which the diff buckets inherit.
    """
    out: dict[str, Symbol] = {}

    def walk(syms: list[Symbol]) -> None:
        for s in syms:
            out[s.qualified_name] = s
            walk(s.children)

    walk(symbols)
    return out


def _body_sha(src: str | None, sym: Symbol, source_lines: list[bytes] | None = None) -> str:
    """Digest of a symbol's span text.

    `src` is `None` only when the file is absent on that side, in which
    case no symbol from it can exist.
    """
    if src is None:
        raise ValueError(f"no source for {sym.qualified_name}: a symbol cannot come from an absent file")
    lines = source_lines if source_lines is not None else src.encode("utf-8").splitlines()
    span = lines[sym.range.start_line - 1 : sym.range.end_line]
    if span and not sym.pair_by_name:
        span[-1] = span[-1][: sym.range.end_col]
        span[0] = span[0][sym.range.start_col :]
    return hashlib.sha256(b"\n".join(span)).hexdigest()


def _changed(
    path: str,
    sym: Symbol,
    src: str | None,
    *,
    reason: ChangeReason | None = None,
) -> ChangedSymbol:
    return ChangedSymbol(
        path=path,
        kind=sym.kind,
        name=sym.name,
        qualified_name=sym.qualified_name,
        range=sym.range,
        signature=sym.signature,
        reason=reason,
        body_sha=_body_sha(src, sym),
    )


def diff_file(
    path: str,
    base: list[Symbol],
    head: list[Symbol],
    *,
    base_src: str | None,
    head_src: str | None,
) -> SymbolDelta:
    """Per-file `qualified_name` set-diff between two `Symbol` forests.

    An added file passes `base=[]` and `base_src=None`; a deleted file
    passes `head=[]` and `head_src=None`. The sources are the text the
    forests were parsed from — `moved` vs `modified` compares span text,
    which the `Symbol` tree does not carry.

    Cross-file relocation is not visible here; `merge` resolves it.
    """
    base_symbols = flatten(base)
    head_symbols = flatten(head)
    base_lines = base_src.encode("utf-8").splitlines() if base_src is not None else []
    head_lines = head_src.encode("utf-8").splitlines() if head_src is not None else []
    base_digests = {name: _body_sha(base_src, symbol, base_lines) for name, symbol in base_symbols.items()}
    head_digests = {name: _body_sha(head_src, symbol, head_lines) for name, symbol in head_symbols.items()}
    anonymous_candidates: dict[tuple[str, str, str], list[Symbol]] = {}
    for name, symbol in reversed(list(base_symbols.items())):
        if not symbol.pair_by_name:
            anonymous_candidates.setdefault((name.rpartition(".")[0], symbol.kind, base_digests[name]), []).append(
                symbol
            )
    pairs: dict[str, Symbol] = {}
    used_base: set[str] = set()
    for name, symbol in head_symbols.items():
        candidate = base_symbols.get(name) if symbol.pair_by_name else None
        if candidate is not None and not candidate.pair_by_name:
            candidate = None
        if not symbol.pair_by_name:
            parent_name = name.rpartition(".")[0]
            parent = pairs.get(parent_name)
            if parent is not None:
                candidates = anonymous_candidates.get((parent.qualified_name, symbol.kind, head_digests[name]), [])
                candidate = candidates.pop() if candidates else None
        if candidate is not None:
            pairs[name] = candidate
            used_base.add(candidate.qualified_name)
    delta = SymbolDelta(
        added=[_changed(path, symbol, head_src) for name, symbol in head_symbols.items() if name not in pairs],
        removed=[_changed(path, symbol, base_src) for name, symbol in base_symbols.items() if name not in used_base],
    )
    for name, base_symbol in pairs.items():
        head_symbol = head_symbols[name]
        if head_digests[name] == base_digests[base_symbol.qualified_name]:
            if head_symbol.range != base_symbol.range:
                delta.moved.append(_changed(path, head_symbol, head_src))
            continue
        reason = ChangeReason.SIGNATURE if head_symbol.signature != base_symbol.signature else ChangeReason.BODY
        delta.modified.append(_changed(path, head_symbol, head_src, reason=reason))
    return delta


def merge(deltas: Iterable[SymbolDelta]) -> SymbolDelta:
    """Concatenate per-file deltas into one diff-wide delta, order preserved.

    Collapses cross-file relocations: an `added` entry whose
    `(qualified_name, body_sha)` also appears in some other file's
    `removed` is the same code in a new home, so both entries are
    replaced by one `moved` entry carrying `from_path`. Pairing is
    one-to-one in source order.
    """
    out = SymbolDelta()
    for d in deltas:
        out.added.extend(d.added)
        out.removed.extend(d.removed)
        out.modified.extend(d.modified)
        out.moved.extend(d.moved)

    candidates: dict[tuple[str, str], list[ChangedSymbol]] = {}
    for r in out.removed:
        candidates.setdefault((r.qualified_name, r.body_sha), []).append(r)

    relocated: list[ChangedSymbol] = []
    paired: set[int] = set()
    kept_added: list[ChangedSymbol] = []
    for a in out.added:
        queue = candidates.get((a.qualified_name, a.body_sha))
        source = next((r for r in queue if r.path != a.path and id(r) not in paired), None) if queue else None
        if source is None:
            kept_added.append(a)
            continue
        paired.add(id(source))
        relocated.append(a.model_copy(update={"from_path": source.path}))

    out.added = kept_added
    out.removed = [r for r in out.removed if id(r) not in paired]
    out.moved.extend(relocated)
    return out
