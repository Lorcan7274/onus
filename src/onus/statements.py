"""Line a document's table cells up with the evidence's, by row label and period.

Tier 1 asks whether the evidence holds a number. Where both sides are
statements there is a sharper question: what does the evidence print for this
row and this period? Four answers change a tier 1 result:

    confirmed     the evidence's cell for the row and period agrees
    contradicted  it holds another value, even if the document's number is
                  printed somewhere else (a neighbouring column's, say)
    uncheckable   the evidence has no column for the period at all: a fourth
                  quarter against an annual report. Nothing here can settle it,
                  so it is counted and reported, not called unsupported
    derived       a percentage the document's own table gives, from numbers
                  that were not themselves faulted

Only files named as evidence are lined up, never a directory's: a repository's
tables are not statements of the document's subject.
"""

from __future__ import annotations

import bisect
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cached_property

from onus import numbers
from onus.claims import Claim
from onus.evidence import GENERIC, Cell, Evidence, Passage, _subject, fits
from onus.verify import Failure

STATEMENT_CELLS = 40  # dated cells before evidence counts as statements, whose missing periods mean something

_SPANS = [(name, re.compile(pattern, re.I)) for name, pattern in (
    ("nine", r"\b(?:nine|9)[\s-]+months?\b|\b(?:39|40|thirty-nine|forty)[\s-]+weeks?\b|\b9m(?=\s?'?\d)"),
    ("half", r"\b(?:six|6)[\s-]+months?\b|\b(?:26|27|twenty-(?:six|seven))[\s-]+weeks?\b|\bfirst[\s-]+half\b"
             r"|\b[12]h(?=\s?'?\d)|\bh[12]\b|\b6m(?=\s?'?\d)"),
    ("quarter", r"\b(?:three|3)[\s-]+months?\b|\bquarters?\b|\bq[1-4]|\b[1-4]q"
                r"|\b(?:13|14|thirteen|fourteen)[\s-]+weeks?\b"),
    ("ytd", r"\bytd\b|\byear[\s-]+to[\s-]+date\b"),
    ("year", r"\b(?:twelve|12)[\s-]+months?\b|\byears?[\s-]+(?:ended|ending)\b|\bfull[\s-]+year\b|\bannual\b|\b[lt]tm\b"
             r"|\bfiscal\s+(?:year\b|\d)|\bfy\s?'?\d|\b(?:52|53|fifty-(?:two|three))[\s-]+weeks?\b"),
)]
_QUARTER = re.compile(r"\b(?:q([1-4])|([1-4])q)\s*(?:fy\s?)?'?(\d{4}|\d{2})?\b", re.I)
_SHORT_YEAR = re.compile(r"\b(?:fy|[69]m|[12]h)\s?'?(\d{2})\b", re.I)
_YEAR = re.compile(r"\b(?:19|20)\d\d\b")
_SLASHED = re.compile(r"\b(\d{1,2})/\d{1,2}/((?:19|20)?\d\d)\b")
_MONTH = re.compile(rf"\b({numbers.MONTH})\b", re.I)
_FISCAL_YEAR_END = re.compile(rf"\bfiscal\s+year[\s-]+end(?:ed|ing|s)?\s+(?:on\s+)?({numbers.MONTH})\b", re.I)
_YTD = {"quarter", "half", "nine", "year"}


@dataclass(frozen=True)
class Period:
    span: str  # "quarter" "half" "nine" "year" "ytd", or "" for a date alone
    year: int | None
    month: int | None = None
    quarter: int | None = None

    def within(self, other: Period) -> bool:
        """Whether a column for `other` covers this period, as far as both say."""
        if self.span == "ytd":
            if other.span not in _YTD:
                return False
        elif self.span and self.span != other.span:
            return False
        if self.year is not None and self.year != other.year:
            return False
        a, b = self.month or (self.quarter or 0) * 3, other.month or (other.quarter or 0) * 3
        return not a or not b or a == b


def _full(year: str) -> int:
    return int(year) + 2000 if len(year) == 2 else int(year)


def _last(found: list[tuple[int, int]]) -> int | None:
    return max(found)[1] if found else None


def period(column: str) -> Period | None:
    """The period a column's headers name. Headers read top to bottom, so where two disagree -- a report's
    title above the column's own dates -- the last is the column's."""
    spans = [(m.end(), name) for name, pattern in _SPANS for m in pattern.finditer(column)]
    quarters = list(_QUARTER.finditer(column))
    slashed = list(_SLASHED.finditer(column))
    year = _last([(m.start(), int(m.group())) for m in _YEAR.finditer(column)]
                 + [(m.start(), _full(m.group(3))) for m in quarters if m.group(3)]
                 + [(m.start(), _full(m.group(2))) for m in slashed]
                 + [(m.start(), _full(m.group(1))) for m in _SHORT_YEAR.finditer(column)])
    span = max(spans)[1] if spans else ""
    if year is None and not span:
        return None
    month = _last([(m.start(), numbers.MONTHS[m.group(1).lower()[:3]]) for m in _MONTH.finditer(column)]
                  + [(m.start(), int(m.group(1))) for m in slashed])
    quarter = _last([(m.start(), int(m.group(1) or m.group(2))) for m in quarters])
    return Period(span, year, month, quarter if span == "quarter" and month is None else None)


_FOOTNOTE = re.compile(r"\(\s*\w{1,2}\s*\)|(?<=[a-z])\s*\d{1,2}\b|[^a-z&%\s]", re.I)


def _label(text: str) -> str:
    return " ".join(_FOOTNOTE.sub(" ", text).lower().split())


@dataclass(frozen=True)
class Figure:
    value: float
    tolerance: float
    decimals: int
    percent: bool

    def agrees(self, other: Figure) -> bool:
        return self.scale(other) is not None

    def scale(self, other: Figure) -> float | None:
        """What `other` is multiplied by to state this figure: a release in millions, a filing in thousands."""
        if self.percent != other.percent:
            return None
        return next((k for k in _SCALES if abs(self.value - other.value * k)
                     <= max(self.tolerance, other.tolerance * k) * 1.001), None)

    def differs(self, other: Figure, k: float) -> bool:
        """Whether two cells of one row and period state different values of one thing, their tables' scales
        being `k` apart. A last digit that rounds the other way is no difference, and a per-share amount is
        no reading of a share count."""
        if self.percent != other.percent or not self.value or not other.value:
            return False
        if k == 1.0 and self.decimals != other.decimals or abs(math.log(self.value / (other.value * k))) > math.log(12):
            return False
        return abs(self.value - other.value * k) > max(self.tolerance, other.tolerance * k) * 3


_SCALES = (1.0, 1e3, 1e-3, 1e6, 1e-6)
_NUMBER = re.compile(numbers.NUM)


def figure(text: str) -> Figure | None:
    if (m := _NUMBER.search(text)) is None:
        return None
    digits = m.group().replace(",", "")
    decimals = len(digits.partition(".")[2])
    return Figure(float(digits), 0.5 * 10 ** -decimals, decimals, "%" in text)


@dataclass(frozen=True)
class Entry:
    """A table cell with a number: where it sits, what it says, and the period it is for."""
    cell: Cell
    text: str
    figure: Figure
    period: Period | None
    names: frozenset[str]  # what its column holds, beyond what every column of its table says
    source: Passage | None = None


# Words that make a column another measure even when every column beside it says them too.
_ANOTHER_MEASURE = re.compile(r"\b(?:average|change|variance|guidance|outlook|projected|adjusted|non-gaap|pro\s?forma"
                              r"|vs|versus)\b", re.I)


def _entries(tables: list[tuple[Cell, str, Passage | None]]) -> list[Entry]:
    subjects: dict[str, frozenset[str]] = {}
    periods: dict[str, Period | None] = {}
    columns: dict[tuple, set[str]] = defaultdict(set)
    for cell, _, source in tables:
        columns[id(source), cell.table].add(cell.column)
        if cell.column not in subjects:
            subjects[cell.column] = frozenset(_subject(cell.column) - GENERIC)
            periods[cell.column] = period(cell.column)
    shared = {key: frozenset.intersection(*(subjects[c] for c in found)) for key, found in columns.items()}
    return [Entry(cell, text, read, periods[cell.column],
                  subjects[cell.column] - shared[id(source), cell.table]
                  | {w.lower() for w in _ANOTHER_MEASURE.findall(cell.column)}, source)
            for cell, text, source in tables if (read := figure(text)) is not None]


class Statements:
    """The evidence's dated table cells, by row label."""

    def __init__(self, evidence: Evidence):
        named = [p for p in evidence.passages if not p.strict and p.kind != "code"]
        entries = _entries([(c, p.text[c.start:c.end], p) for p in named for c in p.cells])
        dated = [e for e in entries if e.period is not None and e.period.year is not None]
        self.rows: dict[str, list[Entry]] = defaultdict(list)
        for e in dated:
            self.rows[_label(e.cell.label)].append(e)
        self.periods = Counter(e.period for e in dated if e.period) if len(dated) >= STATEMENT_CELLS else Counter()
        ends = {m.group(1).lower()[:3] for p in named for m in _FISCAL_YEAR_END.finditer(p.text)}
        self.calendar = ends <= {"dec"}

    def lacks(self, when: Period | None) -> bool:
        """Whether these are statements with no column for `when`. "Q2" of a fiscal year that does not
        end in December names no month, so nothing is said about it."""
        if not self.periods or when is None or when.quarter and not self.calendar and self._has("quarter"):
            return False
        return not any(when.within(p) for p in self.periods)

    def has_row(self, label: str) -> bool:
        return _label(label) in self.rows

    def _has(self, span: str) -> bool:
        return any(p.span == span for p in self.periods)

    def beside(self, entry: Entry) -> list[Entry]:
        """The evidence's cells for the same row, period and kind of column."""
        when = entry.period
        if when is None or when.year is None:
            return []
        section = _label(entry.cell.section)
        found = [e for e in self.rows.get(_label(entry.cell.label), [])
                 if e.period is not None and e.period.span == when.span and when.within(e.period)
                 and e.names == entry.names and e.figure.percent == entry.figure.percent]
        return [e for e in found if section and _label(e.cell.section) == section] or found


def _place(claim: Claim, q: numbers.Quantity) -> Cell | None:
    """The table cell of the document `q` was read from."""
    places, text = claim.block.places, claim.block.text
    if not places:
        return None
    for offset in (max(0, text.find(claim.text)), 0):  # a missed number's position is its block's, not its sentence's
        if text[offset + q.start:offset + q.end].strip() == q.raw:
            i = bisect.bisect_right([c.start for c in places], offset + q.end - 1) - 1
            return places[i] if i >= 0 and offset + q.end <= places[i].end + 1 else None
    return None


class Review:
    """Tier 1's results for a document, reread with its tables lined up against the evidence's."""

    def __init__(self, checked: list[tuple[Claim, list[Failure]]], evidence: Evidence):
        self.checked = checked
        self.evidence = Statements(evidence)
        cells = {(c.block.id, cell): c.block.text[cell.start:cell.end] for c, _ in checked for cell in c.block.places}
        self.entries = {key: e for key, e in zip(
            [k for k, text in cells.items() if figure(text) is not None],
            _entries([(cell, text, None) for (_, cell), text in cells.items()]), strict=True)}
        self.verdicts = self._compare()
        self.faulted = {block for (block, _), (verdict, _) in self.verdicts.items() if verdict == "contradicted"}
        self.unchecked: list[tuple[Claim, str]] = []

    def _compare(self) -> dict[tuple[int, Cell], tuple[str, Entry | None]]:
        """Each cell against the evidence's cell for its row and period. A difference means something only
        where most of its table agrees, at one scale: a table on another basis (restated, adjusted, a
        segment's) differs all the way down, and is no run of errors."""
        out: dict[tuple[int, Cell], tuple[str, Entry | None]] = {}
        beside = {key: found for key, e in self.entries.items() if (found := self.evidence.beside(e))}
        scales: dict[int, Counter] = defaultdict(Counter)
        for key, found in beside.items():
            own = self.entries[key].figure
            agreeing = next((e for e in found if own.agrees(e.figure)), None)
            if agreeing is not None:
                out[key] = "confirmed", agreeing
                if own.value and (k := own.scale(agreeing.figure)) is not None:
                    scales[key[1].table][k] += 1
        differing: dict[int, list] = defaultdict(list)
        for key, found in beside.items():
            table, own = key[1].table, self.entries[key].figure
            if key in out or not scales[table]:
                continue
            k = 1.0 if own.percent else scales[table].most_common(1)[0][0]
            if all(own.differs(e.figure, k) and e.figure.agrees(found[0].figure) for e in found):
                differing[table].append((key, found[0]))
        for table, cells in differing.items():
            if len(cells) <= sum(scales[table].values()):
                out.update({key: ("contradicted", e) for key, e in cells})
        return out

    def _uncovered(self, key: tuple[int, Cell]) -> bool:
        """A number for a period the evidence lacks; but one in a contradicted row shares its row's doubt."""
        return key[0] not in self.faulted and self.evidence.lacks(self.entries[key].period)

    @cached_property
    def _tables(self) -> dict[tuple, list[tuple[tuple[int, Cell], Entry]]]:
        out = defaultdict(list)
        for key, e in self.entries.items():
            out[key[1].table, key[1].column].append((key, e))
        return out

    def _worked_out(self, key: tuple[int, Cell], failed: set[tuple[int, Cell]]) -> str | None:
        """The arithmetic in the document's own table that gives a percentage: the change between two
        neighbouring cells of its row, or a line of its column as a share of revenue."""
        own = self.entries[key]
        if not own.figure.percent:
            return None
        row = [(k, e) for k, e in self.entries.items() if k[0] == key[0] and not e.figure.percent] \
            if key[0] in self._rows else []
        for (ka, a), (kb, b) in zip(row, row[1:], strict=False):
            if b.figure.value and not {ka, kb} & failed:
                change = abs(a.figure.value - b.figure.value) / b.figure.value * 100
                if abs(change - own.figure.value) <= own.figure.tolerance * 1.01:
                    return f"{a.text} vs {b.text}"
        column = [(k, e) for k, e in self._tables[key[1].table, key[1].column]
                  if not e.figure.percent and k not in failed]
        for _, whole in column:
            if not whole.figure.value or not _REVENUE.search(whole.cell.label):
                continue
            for _, part in column:
                if (part is not whole and fits(part.cell, own.cell.label)
                        and abs(part.figure.value / whole.figure.value * 100 - own.figure.value)
                        <= own.figure.tolerance * 1.01):
                    return f"{part.text} / {whole.text}"
        return None

    @cached_property
    def _rows(self) -> set[int]:
        return {block for block, _ in self.entries}

    def run(self) -> list[tuple[Claim, list[Failure]]]:
        out = []
        failed = {(c.block.id, cell) for c, failures in self.checked for f in failures
                  if f.quantity is not None and (cell := _place(c, f.quantity)) is not None}
        doubtful = {k for k in failed if not self._settled(k)} | {
            k for k, (verdict, _) in self.verdicts.items() if verdict == "contradicted"}
        uncovered = [self.entries[k] for k in sorted(failed & self.entries.keys(), key=lambda k: k[0])
                     if self._uncovered(k)]
        for claim, failures in self.checked:
            kept, unchecked, by_place = [], False, {id(f.quantity): f for f in failures}
            worked = False
            for q in claim.quantities:
                f, cell = by_place.get(id(q)), _place(claim, q)
                key = (claim.block.id, cell) if cell is not None else None
                verdict, beside = self.verdicts.get(key, ("", None)) if key else ("", None)
                if verdict == "contradicted" and beside is not None:
                    kept.append(Failure(claim, q.raw, q.kind, q, _stated(beside),
                                        beside.source.source if beside.source else None))
                elif f is None or verdict == "confirmed":
                    continue
                elif key in self.entries and (how := self._worked_out(key, doubtful)):
                    worked = True
                    claim.derivations.append(f"{q.raw} = {how} in {claim.block.label}")
                elif (self._uncovered(key) if key in self.entries
                      else not cell and self._restates(claim, q, uncovered)):
                    unchecked = True
                    self.unchecked.append((claim, q.raw))
                else:
                    f.known_row = cell is not None and self.evidence.has_row(cell.label)
                    kept.append(f)
            if claim.quantities:
                claim.status = ("contradicted" if any(f.stated for f in kept) else "unsupported" if kept
                                else "uncheckable" if unchecked
                                else "derived" if worked or claim.derivations else "supported")
            out.append((claim, kept))
        return out

    def _settled(self, key: tuple[int, Cell]) -> bool:
        return key in self.entries and (self.verdicts.get(key, ("", None))[0] == "confirmed" or self._uncovered(key))

    def _restates(self, claim: Claim, q: numbers.Quantity, uncovered: list[Entry]) -> bool:
        """Whether a sentence repeats a table's number for a period the evidence lacks."""
        if q.group not in ("money", "count") or not uncovered:
            return False
        said = f"{claim.block.context} {claim.subject or ''} {claim.text}"
        return any(abs(q.value - e.figure.value * k) <= max(q.tolerance, e.figure.tolerance * k) * 1.001
                   and fits(e.cell, said) for e in uncovered if not e.figure.percent for k in (1.0, 1e3, 1e6))


_REVENUE = re.compile(r"\b(?:revenues?|sales)\b", re.I)


def _stated(entry: Entry) -> str:
    return f"the evidence states {entry.text} for {entry.cell.label}, {entry.cell.column}"

