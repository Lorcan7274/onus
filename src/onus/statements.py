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
from dataclasses import dataclass, replace
from functools import cached_property

from onus import numbers
from onus.claims import Claim
from onus.evidence import GENERIC, Cell, Evidence, Passage, _stems, _subject, fits
from onus.verify import Failure

STATEMENT_CELLS = 40  # dated cells before evidence counts as statements, whose missing periods mean something

_SPANS = [(name, re.compile(pattern, re.I)) for name, pattern in (
    ("nine", r"\b(?:nine|9)[\s-]+months?\b|\b(?:36|39|40|thirty-(?:six|nine)|forty)[\s-]+weeks?\b"
             r"|\b9m(?=\s?'?\d)"),
    ("half", r"\b(?:six|6)[\s-]+months?\b|\b(?:24|26|27|28|twenty-(?:four|six|seven|eight))[\s-]+weeks?\b"
             r"|\b(?:first|second)[\s-]+half\b"
             r"|\b[12]h(?=\s?'?\d)|\bh[12]\b|\b6m(?=\s?'?\d)"),
    ("quarter", r"\b(?:three|3)[\s-]+months?\b|\bquarters?\b|\bq[1-4]|\b[1-4]q"
                r"|\b(?:12|13|14|16|twelve|thirteen|fourteen|sixteen)[\s-]+weeks?\b"),
    ("ytd", r"\bytd\b|\byear[\s-]+to[\s-]+date\b"),
    ("year", r"\b(?:twelve|12)[\s-]+months?\b|\byears?[\s-]+(?:ended|ending)\b|\bfull[\s-]+year\b|\bannual\b|\b[lt]tm\b"
             r"|\bfiscal\s+(?:year\b|\d)|\bfy\s?'?\d|\b(?:52|53|fifty-(?:two|three))[\s-]+weeks?\b"),
)]
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4}
_ORDINAL = "|".join(_ORDINALS)
_QUARTER = re.compile(rf"\b(?:q([1-4])|([1-4])q|({_ORDINAL})(?:\s+fiscal)?[\s-]+quarter)"
                      r"(?:\s*'?(\d{4}|\d{2})(?![\d,]))?", re.I)
_BARE_ORDINAL = re.compile(rf"\b({_ORDINAL})\b(?![\s-]+half)", re.I)  # "Quarter" spanning "First | Second"
_HALF = re.compile(r"\b(?:h([12])|([12])h|(first|second)[\s-]+half|(6)m)", re.I)
# "Q2 FY2024" and "third quarter of fiscal 2024" are quarters, not years.
_OF_FISCAL = re.compile(rf"(\bq[1-4]|\b[1-4]q|\b(?:{_ORDINAL})[\s-]+quarter)\s*(?:,|of)?\s*(?:the\s+)?"
                        r"(?:fiscal(?:\s+year)?|fy)\s*'?(\d{4}|\d{2})\b", re.I)
_SHORT_YEAR = re.compile(r"\b(?:fy|[69]m|[12]h)\s?'?(\d{2})\b", re.I)
_YEAR = re.compile(r"(?<![\d.,])(?:19|20)\d\d\b")
_SLASHED = re.compile(r"\b(\d{1,2})/(\d{1,2})/((?:19|20)?\d\d)\b")
_MONTH = re.compile(rf"\b(?!may\s+[a-z])({numbers.MONTH})\b(?:\.?\s+(\d{{1,2}})\b)?", re.I)
_FISCAL_YEAR_END = re.compile(r"\bfiscal\s+year[\s-]+end(?:ed|ing|s)?\s+(?:[a-z]+\s+){0,6}?"
                              rf"({numbers.MONTH})\b", re.I)
_YTD = {"quarter", "half", "nine", "year"}


_LENGTH = {"quarter": 3, "half": 6, "nine": 9, "year": 12}


@dataclass(frozen=True)
class Period:
    span: str  # "quarter" "half" "nine" "year" "ytd", or "" for a date alone
    year: int | None
    month: int | None = None
    number: int | None = None  # which quarter or half, where no month says

    @property
    def end(self) -> int | None:
        """The month it ends in, in a calendar year."""
        if self.month or self.span not in _LENGTH:
            return self.month
        return _LENGTH[self.span] * (self.number or 1) if self.number or self.span in ("nine", "year") else None

    def _undated(self) -> bool:
        return not self.span and self.month is None

    def within(self, other: Period) -> bool:
        """Whether a column for `other` may cover this period, as far as both say."""
        if self.span == "ytd":
            if other.span not in _YTD:
                return False
        elif self.span and self.span != other.span and not (self.span == "year" and other._undated()):
            return False
        if self.year is not None and self.year != other.year:
            return False
        if "year" in (self.span, other.span) and None in (self.month, other.month):
            return True
        return not self.end or not other.end or self.end == other.end

    def same(self, other: Period, calendar: bool) -> bool:
        """Whether both name one period, so that two values for it conflict. A bare "2024" is the year, not
        some date in it, and a numbered quarter has a month only in a calendar year."""
        if self.year is None or self.year != other.year:
            return False
        if self.span != other.span:
            return {self.span, other.span} == {"", "year"} and (self._undated() or other._undated())
        if not self.span:
            return self.month == other.month
        if self.span == "year":
            return self.month is None or other.month is None or self.month == other.month
        if not calendar and (self.month is None) != (other.month is None):
            return False
        return self.end is not None and self.end == other.end


def _full(year: str) -> int:
    return int(year) + 2000 if len(year) == 2 else int(year)


def _last(found: list[tuple[int, int]]) -> int | None:
    return max(found)[1] if found else None


def _dates(column: str) -> list[tuple[int, int, int | None]]:
    """Each month `column` names: where, which, and its day."""
    out = [(m.start(), numbers.MONTHS[m.group(1).lower()[:3]], int(m.group(2)) if m.group(2) else None)
           for m in _MONTH.finditer(column)]
    for m in _SLASHED.finditer(column):
        month, day = int(m.group(1)), int(m.group(2))
        out.append((m.start(), *((day, month) if month > 12 else (month, day))))
    return [d for d in out if 1 <= d[1] <= 12]


def period(column: str) -> Period | None:
    """The period a column's headers name. Headers read top to bottom, so where two disagree -- a report's
    title above the column's own dates -- the last is the column's."""
    column = _OF_FISCAL.sub(r"\1 \2", column)
    spans = [(m.end(), name) for name, pattern in _SPANS for m in pattern.finditer(column)]
    quarters = list(_QUARTER.finditer(column))
    year = _last([(m.start(), int(m.group())) for m in _YEAR.finditer(column)]
                 + [(m.start(), _full(m.group(4))) for m in quarters if m.group(4)]
                 + [(m.start(), _full(m.group(3))) for m in _SLASHED.finditer(column)]
                 + [(m.start(), _full(m.group(1))) for m in _SHORT_YEAR.finditer(column)])
    span = max(spans)[1] if spans else ""
    if year is None and not span:
        return None
    numbered: list[tuple[int, int]] = []
    if span == "quarter":
        numbered = [(m.start(), int(m.group(1) or m.group(2) or _ORDINALS[m.group(3).lower()])) for m in quarters]
        numbered = numbered or [(m.start(), _ORDINALS[m.group(1).lower()]) for m in _BARE_ORDINAL.finditer(column)]
    elif span == "half":
        numbered = [(m.start(), 1 if m.group(4) else int(m.group(1) or m.group(2) or _ORDINALS[m.group(3).lower()]))
                    for m in _HALF.finditer(column)]
    dates = _dates(column)
    if span == "quarter" and not numbered and not dates and re.search(r"\btotal\b", column, re.I):
        return None  # "Quarter" spanning "First | Second | Third | Fourth | Total"
    if numbered and (not dates or max(numbered)[0] > max(dates)[0]):
        return Period(span, year, None, max(numbered)[1])
    if not dates:
        return Period(span, year)
    _, month, day = max(dates)
    if day is not None and day <= 7:  # a 52-week year's period ends a few days into the next month
        month, year = (month - 1, year) if month > 1 else (12, year - 1 if year is not None else None)
    return Period(span, year, month)


_FOOTNOTE = re.compile(r"\(\s*(?:notes?\s+)?\w{1,2}\s*\)|(?<=[a-z]{3})\d{1,2}\b|[^a-z0-9&%\s]", re.I)


def _label(text: str) -> str:
    return " ".join(_FOOTNOTE.sub(" ", text).lower().split())


@dataclass(frozen=True)
class Figure:
    value: float
    tolerance: float
    decimals: int
    percent: bool

    def agrees(self, other: Figure, k: float) -> bool:
        """Whether this is `other` times `k`, to the precision this one is written with."""
        return self.percent == other.percent and abs(self.value - other.value * k) <= self.tolerance * 1.001

    @property
    def digits(self) -> int:
        """How many digits it states: a "4" says little about what a table's scale is."""
        return len(f"{self.value:.{self.decimals}f}".replace(".", "").lstrip("0"))

    def differs(self, other: Figure, k: float) -> bool:
        """Whether two cells of one row and period state different values of one thing, their tables' scales
        being `k` apart. A last digit that rounds the other way is no difference, and a per-share amount is
        no reading of a share count."""
        if self.percent != other.percent or not self.value or not other.value:
            return False
        if k == 1.0 and self.decimals != other.decimals or abs(math.log(self.value / (other.value * k))) > math.log(12):
            return False
        return abs(self.value - other.value * k) > max(self.tolerance, other.tolerance * k) * 3


_SCALE_DIGITS = 4  # digits that must agree before a table is read as at another scale than the evidence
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


_INITIALS = re.compile(r"\b[A-Z]{1,3}&[A-Z]{1,3}\b")  # "F&S", a segment


def _entries(tables: list[tuple[Cell, str, Passage | None]]) -> list[Entry]:
    subjects: dict[str, frozenset[str]] = {}
    periods: dict[tuple[str, str], Period | None] = {}
    columns: dict[tuple, set[str]] = defaultdict(set)
    for cell, _, source in tables:
        columns[id(source), cell.table].add(cell.column)
        if cell.column not in subjects:
            subjects[cell.column] = frozenset(_subject(cell.column) - GENERIC - _ORDINALS.keys()) | {
                w.lower() for w in _INITIALS.findall(cell.column)}
        if (cell.column, cell.dated) not in periods:
            when = period(cell.column)
            if cell.dated != cell.column and (when is None and re.search(r"\b(?:quarter|total)\b", cell.dated, re.I)
                                              or when is not None and (when.year is None or not when.span)):
                when = period(cell.dated)
            periods[cell.column, cell.dated] = when
    shared = {key: frozenset.intersection(*(subjects[c] for c in found)) for key, found in columns.items()}
    return [Entry(cell, text, read, periods[cell.column, cell.dated],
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
        years = Counter(e.period.month for e in dated if e.period and e.period.span == "year" and e.period.month)
        self.calendar = ends <= {"dec"} and (not years or years.most_common(1)[0][0] == 12)
        self.undated = {_label(e.cell.label) for e in entries
                        if e.period is not None and e.period.span == "quarter" and e.period.year is None}
        by_row = {when for p in named for c in p.cells if (when := period(c.label)) and when.year and when.span}
        if self.periods:
            self.periods.update(when for when in by_row if when.span != "year")

    def lacks(self, when: Period | None) -> bool:
        """Whether these are statements with no column for `when`. "Q2" of a fiscal year that does not
        end in December names no month, so nothing is said about it."""
        if not self.periods or when is None or when.number and not self.calendar and self._has(when.span):
            return False
        return not any(when.within(p) for p in self.periods)

    def elsewhere(self, periods: set[Period]) -> bool:
        """Whether they have none of a table's periods but do have others as long in the same year: the June
        quarter against a filing for September. Its headings are then as likely to be the mistake."""
        flows = {p for p in periods if p.span}
        return bool(flows) and all(self.lacks(p) for p in flows) and any(
            p.span == q.span and p.year == q.year for p in flows for q in self.periods)

    def silent(self, entry: Entry) -> bool:
        """Whether they lack `entry`'s period and also print nothing for its row that could be its number: a
        quarter in a column with no year, or a balance on the period's last day."""
        when, label = entry.period, _label(entry.cell.label)
        if when is None or not self.lacks(when) or when.span == "quarter" and label in self.undated:
            return False
        return not any(e.period and not e.period.span and e.period.month and e.period.year == when.year
                       and e.period.month == when.end for e in self.rows.get(label, []))

    def has_row(self, label: str) -> bool:
        return _label(label) in self.rows

    def _has(self, span: str) -> bool:
        return any(p.span == span for p in self.periods)

    def beside(self, entry: Entry) -> tuple[list[Entry], list[Entry]]:
        """The evidence's cells for the same row, period and kind of column; and every cell of a row with its
        label that could be for its period, whatever section or kind of column it is in."""
        when = entry.period
        if when is None or when.year is None:
            return [], []
        loose = [e for e in self.rows.get(_label(entry.cell.label), []) if e.period is not None
                 and e.figure.percent == entry.figure.percent
                 and (when.within(e.period) or e.period.within(when) or when.same(e.period, self.calendar))]
        exact = [e for e in loose if e.period is not None and when.same(e.period, self.calendar)
                 and e.names == entry.names]
        return exact, loose


def position(claim: Claim, q: numbers.Quantity) -> int:
    """Where `q` starts in its claim's block."""
    return max(0, claim.block.text.find(claim.text)) + q.start


def _place(claim: Claim, q: numbers.Quantity) -> Cell | None:
    """The table cell of the document `q` was read from."""
    places, start = claim.block.places, position(claim, q)
    end = start + q.end - q.start
    if not places or claim.block.text[start:end].strip() != q.raw:
        return None
    i = bisect.bisect_right([c.start for c in places], end - 1) - 1
    return places[i] if i >= 0 and end <= places[i].end + 1 else None


Key = tuple[int, Cell]  # a cell of the document: its block, and its place there


def _row(key: Key) -> tuple[int, int]:
    """Its table and row: a Word table's cells are each a block of their own."""
    return key[1].table, key[1].row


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
        self.faulted = {_row(key) for key, (verdict, _) in self.verdicts.items() if verdict == "contradicted"}
        self.unchecked: list[Failure] = []
        dated: dict[int, set[Period]] = defaultdict(set)
        for (_, cell), e in self.entries.items():
            if e.period is not None and e.period.year is not None:
                dated[cell.table].add(e.period)
        self.misheaded = {table for table, periods in dated.items() if self.evidence.elsewhere(periods)}

    def _compare(self) -> dict[Key, tuple[str, Entry | None]]:
        """Each cell against the evidence's cell for its row and period. A difference means something only
        where most of its table agrees, at one scale: a table on another basis (restated, adjusted, a
        segment's) differs all the way down, and is no run of errors."""
        out: dict[Key, tuple[str, Entry | None]] = {}
        beside = {key: self.evidence.beside(e) for key, e in self.entries.items()}
        votes: dict[int, Counter] = defaultdict(Counter)
        for key, (exact, _) in beside.items():
            own = self.entries[key].figure
            k = next((k for k in _SCALES if any(own.agrees(e.figure, k) for e in exact)), None)
            if k is not None and own.value and not own.percent:
                votes[key[1].table][k] += own.digits
        scales = {table: k for table, found in votes.items()
                  for k, digits in found.most_common(1) if k == 1.0 or digits >= _SCALE_DIGITS}

        def agreeing(key: Key, entries: list[Entry]) -> Entry | None:
            own = self.entries[key].figure
            ks = {1.0} if own.percent else {1.0, scales.get(key[1].table, 1.0)}
            return next((e for e in entries for k in ks if own.agrees(e.figure, k)), None)

        agreed: Counter = Counter()
        for key, (exact, _) in beside.items():
            if (found := agreeing(key, exact)) is not None:
                out[key] = "confirmed", found
                agreed[key[1].table] += bool(self.entries[key].figure.value)
        differing: dict[int, list] = defaultdict(list)
        for key, (exact, loose) in beside.items():
            table, entry = key[1].table, self.entries[key]
            own = entry.figure
            k = 1.0 if own.percent else scales.get(table)
            if key in out or k is None or not exact or self._repeated(key) or agreeing(key, loose) is not None:
                continue
            section = _label(entry.cell.section)
            if not _stems(entry.cell.label) - GENERIC and not section:
                continue  # "Total" of what?
            rivals = ([e for e in exact if _label(e.cell.section) == section]
                      or [e for e in exact if not section or not e.cell.section])
            if rivals and all(own.differs(e.figure, k) and any(e.figure.agrees(rivals[0].figure, s)
                              or rivals[0].figure.agrees(e.figure, 1 / s) for s in _SCALES) for e in rivals):
                differing[table].append((key, rivals[0]))
        for table, cells in differing.items():
            if len(cells) <= agreed[table]:
                out.update({key: ("contradicted", e) for key, e in cells})
        return out

    @cached_property
    def _labelled(self) -> dict[tuple, set[float]]:
        out = defaultdict(set)
        for (_, cell), e in self.entries.items():
            out[cell.table, cell.column, cell.section, _label(cell.label), e.figure.percent].add(e.figure.value)
        return out

    def _repeated(self, key: Key) -> bool:
        """Whether its label heads several rows of its table, so which of the evidence's it is cannot be told."""
        cell = key[1]
        return len(self._labelled[cell.table, cell.column, cell.section, _label(cell.label),
                                  self.entries[key].figure.percent]) > 1

    def _uncovered(self, key: Key) -> bool:
        """A number for a period the evidence lacks; but one in a contradicted row shares its row's doubt."""
        return (key[1].table not in self.misheaded and _row(key) not in self.faulted
                and self.evidence.silent(self.entries[key]))

    @cached_property
    def _tables(self) -> dict[tuple, list[tuple[Key, Entry]]]:
        out = defaultdict(list)
        for key, e in self.entries.items():
            out[key[1].table, key[1].column].append((key, e))
        return out

    def _worked_out(self, key: Key, failed: set[Key]) -> tuple[str, bool] | None:
        """The arithmetic in the document's own table that gives a percentage: the change between two
        neighbouring cells of its row, or a line of its column as a share of revenue. With it, whether
        the evidence covers both numbers."""
        own = self.entries[key]
        if not own.figure.percent:
            return None

        def gives(value: float) -> bool:
            return abs(value - own.figure.value) <= own.figure.tolerance * 1.01

        row = self._rows[_row(key)]
        for (ka, a), (kb, b) in zip(row, row[1:], strict=False):
            if (b.figure.value and not {ka, kb} & failed and a.period and b.period and a.period.span == b.period.span
                    and gives(abs(a.figure.value - b.figure.value) / b.figure.value * 100)
                    and (_negative(a.text) or _negative(b.text)
                         or _negative(own.text) == (a.figure.value < b.figure.value))):
                return f"{a.text} vs {b.text}", not (self._uncovered(ka) or self._uncovered(kb))
        column = [(k, e) for k, e in self._tables[key[1].table, key[1].column]
                  if not e.figure.percent and k not in failed]
        names = _stems(own.cell.label) - GENERIC - {"margin", "revenue"}
        for kw, whole in column:
            label = whole.cell.label
            if not whole.figure.value or not _REVENUE.search(label) or _NOT_REVENUE.search(label):
                continue
            for kp, part in column:
                if (part is not whole and fits(part.cell, own.cell.label) and names <= _stems(part.cell.label)
                        and (not _MARGIN.search(own.cell.label) or _PROFIT.search(part.cell.label))
                        and gives(part.figure.value / whole.figure.value * 100)):
                    return f"{part.text} / {whole.text}", not (self._uncovered(kp) or self._uncovered(kw))
        return None

    @cached_property
    def _rows(self) -> dict[tuple[int, int], list[tuple[Key, Entry]]]:
        out = defaultdict(list)
        for key, e in self.entries.items():
            if not e.figure.percent:
                out[_row(key)].append((key, e))
        return out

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
                                        beside.source.source if beside.source else None, f is not None))
                    if beside.source:
                        claim.evidence_source, claim.quote = beside.source.source, _quoted(beside)
                elif f is None:
                    continue
                elif verdict == "confirmed":
                    if beside and beside.source and claim.evidence_source is None:
                        claim.evidence_source, claim.quote = beside.source.source, _quoted(beside)
                elif key in self.entries and (how := self._worked_out(key, doubtful)):
                    if how[1]:
                        worked = True
                        claim.derivations.append(f"{q.raw} = {how[0]} in {claim.block.label}")
                    else:
                        unchecked = True
                        self.unchecked.append(f)
                elif (self._uncovered(key) if key in self.entries
                      else not cell and self._restates(claim, q, uncovered)):
                    unchecked = True
                    self.unchecked.append(f)
                else:
                    f.known_row = cell is not None and self.evidence.has_row(cell.label)
                    kept.append(f)
            if claim.quantities:
                claim.status = ("contradicted" if any(f.stated for f in kept) else "unsupported" if kept
                                else "uncheckable" if unchecked
                                else "derived" if worked or claim.derivations else "supported")
            out.append((claim, kept))
        return out

    def _settled(self, key: Key) -> bool:
        return key in self.entries and (self.verdicts.get(key, ("", None))[0] == "confirmed" or self._uncovered(key))

    def _restates(self, claim: Claim, q: numbers.Quantity, uncovered: list[Entry]) -> bool:
        """Whether a sentence repeats a table's number for a period the evidence lacks."""
        if q.group not in ("money", "count") or not uncovered:
            return False
        said = f"{claim.block.context} {claim.subject or ''} {claim.text}"
        named = [p for part in _CLAUSE.split(claim.text) if (p := period(part) or _month_alone(part))]
        return any(abs(q.value - e.figure.value * k) <= max(q.tolerance, e.figure.tolerance * k) * 1.001
                   and fits(e.cell, said) and (not named or any(self._may_mean(p, e.period) for p in named))
                   for e in uncovered if not e.figure.percent for k in (1.0, 1e3, 1e6))

    def _may_mean(self, said: Period, when: Period | None) -> bool:
        """Whether a sentence's period may be the uncovered `when`, not one the evidence covers."""
        if when is None:
            return False
        said = replace(said, year=when.year) if said.year is None else said
        return said.within(when) and (bool(said.span) or self.evidence.lacks(said))


_CLAUSE = re.compile(r"[,;(]|\b(?:compared|versus|vs|from|than|and|while)\b", re.I)
_MARGIN = re.compile(r"\bmargin\b", re.I)
_PROFIT = re.compile(r"\b(?:profits?|income|loss|earnings|margin|ebitdar?|ebita?|noi|cash\s+flows?)\b", re.I)
_NOT_REVENUE = re.compile(r"\b(?:costs?|expenses?|marketing|deferred|unearned|receivables?|taxe?s?|loss|income|profit"
                          r"|proceeds|purchases)\b", re.I)


def _month_alone(text: str) -> Period | None:
    dates = _dates(text)
    return Period("", None, max(dates)[1]) if dates else None


def _negative(text: str) -> bool:
    return bool(re.match(r"\s*[-\u2212\u2013(]|\s*[$€£]\s*[-\u2212\u2013(]", text))


def _quoted(entry: Entry) -> str:
    """The evidence's row that holds it."""
    text, cell = entry.source.text if entry.source else "", entry.cell
    end = text.find("\n", cell.end)
    return text[text.rfind("\n", 0, cell.start) + 1:end if end >= 0 else len(text)].strip()


_REVENUE = re.compile(r"\b(?:revenues?|sales)\b", re.I)


def _stated(entry: Entry) -> str:
    return f"the evidence states {entry.text} for {entry.cell.label}, {entry.cell.column}"

