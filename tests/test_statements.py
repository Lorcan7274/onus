"""Table cells lined up by row and period: contradicted, confirmed, or about a period the evidence lacks."""

import io

import docx
import pytest
from pptx import Presentation

from onus import cli
from onus import evidence as ev
from onus.engine import check
from onus.report import as_dict, render_text
from onus.settings import Settings
from onus.statements import Period, period

FILING = """\
(In thousands, except per share data)

|  | Three Months Ended June 30, |  | Six Months Ended June 30, |  |
| --- | --- | --- | --- | --- |
|  | 2024 | 2023 | 2024 | 2023 |
| Ride revenue | $55,425 | $53,336 | $100,382 | $99,175 |
| Repair costs | 32,798 | 33,314 | 60,358 | 62,872 |
| Gross profit | 22,627 | 20,022 | 40,024 | 36,303 |
| Staff costs | 16,252 | 14,772 | 31,090 | 28,865 |
| Operating income | 6,375 | 5,250 | 8,934 | 7,438 |
| Interest expense | 578 | 860 | 1,054 | 1,779 |
| Income tax expense | 1,412 | 998 | 1,935 | 1,318 |
| Net income | 4,452 | 3,443 | 6,089 | 4,432 |
| Net income per share: |  |  |  |  |
| Basic | $1.21 | $0.97 | $1.66 | $1.25 |
| Diluted | $1.09 | $0.96 | $1.47 | $1.20 |
| Shares outstanding: |  |  |  |  |
| Basic | 3,679 | 3,555 | 3,664 | 3,548 |
| Diluted | 4,088 | 3,591 | 4,143 | 3,694 |
"""


@pytest.mark.parametrize(("header", "expected"), [
    ("Three Months Ended June 30, 2024", Period("quarter", 2024, 6)),
    ("SECOND QUARTER REPORT 2024 Three Months Ended June 30, 2023", Period("quarter", 2023, 6)),
    ("Nine months ended September 30, 2024", Period("nine", 2024, 9)),
    ("Years Ended December 31, 2021", Period("year", 2021, 12)),
    ("Last Twelve Months Ended March 31, 2026", Period("year", 2026, 3)),
    ("2021 Q3", Period("quarter", 2021, None, 3)),
    ("4Q24", Period("quarter", 2024, None, 4)),
    ("9M24", Period("nine", 2024, None)),
    ("FY 2021", Period("year", 2021, None)),
    ("December 31, 2023", Period("", 2023, 12)),
    ("9/30/2024", Period("", 2024, 9)),
    ("% Change", None),
    ("Total", None),
])
def test_a_column_header_is_read_as_a_period(header, expected):
    assert period(header) == expected


def run(tmp_path, document, filing=FILING, **settings):
    path = tmp_path / "release.md"
    path.write_text(document)
    evidence = ev.Evidence()
    evidence.add("filing.md", filing)
    return check(path, evidence, Settings(llm=False, **settings))


def flagged(result):
    return [(f.code, f.message.split(":")[0]) for f in result.sorted()]


QUARTER = ("| (In thousands) | Three Months Ended June 30, 2024 | Three Months Ended June 30, 2023 |\n"
           "| --- | --- | --- |\n")


def test_a_cell_that_differs_from_the_evidence_cell_for_its_row_and_period_is_contradicted(tmp_path):
    r = run(tmp_path, QUARTER + "| Ride revenue | $55,425 | $55,336 |\n| Net income | 4,452 | 3,443 |\n")
    assert flagged(r) == [("ONS005", "$55,336")]
    assert "$53,336" in r.findings[0].message
    assert r.findings[0].evidence == "filing.md"


def test_a_number_from_the_wrong_column_is_contradicted_though_the_evidence_has_it_elsewhere(tmp_path):
    r = run(tmp_path, QUARTER + "| Ride revenue | $55,425 | $53,336 |\n| Net income | 4,452 | 6,089 |\n")
    assert flagged(r) == [("ONS005", "6,089")]


def test_a_cell_rounded_or_at_another_scale_agrees(tmp_path):
    r = run(tmp_path, QUARTER.replace("thousands", "millions")
            + "| Ride revenue | $55.4 | $53.3 |\n| Net income | 4.5 | 3.4 |\n")
    assert flagged(r) == []


def test_a_last_digit_that_rounds_the_other_way_is_not_a_contradiction(tmp_path):
    r = run(tmp_path, QUARTER + "| Ride revenue | $55,426 | $53,336 |\n| Net income | 4,452 | 3,443 |\n")
    assert "ONS005" not in {c for c, _ in flagged(r)}


def test_rows_with_one_label_in_two_sections_are_told_apart(tmp_path):
    r = run(tmp_path, QUARTER + "| Net income per share: |  |  |\n"
                                "| Basic | $1.21 | $0.79 |\n| Diluted | $1.09 | $0.96 |\n")
    assert [m for _, m in flagged(r)] == ["$0.79"]


def test_a_column_that_holds_an_adjustment_is_not_lined_up_with_the_plain_one(tmp_path):
    r = run(tmp_path, "|  | Three Months Ended June 30, 2024 |  |\n| --- | --- | --- |\n"
                      "| (In thousands) | GAAP | Non-GAAP |\n| Net income | 4,452 | 5,118 |\n"
                      "| Ride revenue | 55,425 | 55,425 |\n")
    assert flagged(r) == [("ONS001", "5,118")]


FIRST_QUARTER = ("| (In thousands) | Three Months Ended June 30, 2024 | Three Months Ended March 31, 2024 |\n"
                 "| --- | --- | --- |\n| Ride revenue | $55,425 | $44,957 |\n| Net income | 4,452 | 1,637 |\n")


def test_a_table_on_another_basis_is_not_read_as_a_run_of_errors(tmp_path):
    r = run(tmp_path, QUARTER + "| Ride revenue | $54,118 | $51,102 |\n| Repair costs | 32,798 | 30,871 |\n"
                                "| Net income | 4,452 | 3,107 |\n| Staff costs | 15,911 | 14,772 |\n")
    assert {c for c, _ in flagged(r)} == {"ONS001"}


def test_a_period_the_evidence_has_no_column_for_is_not_checked_and_the_result_says_so(tmp_path):
    r = run(tmp_path, FIRST_QUARTER)
    assert flagged(r) == [("ONS002", "March 31")], "the header's date still says the evidence lacks the period"
    assert r.unchecked == 2
    assert any("2 numbers not checked" in n and "ONS006" in n for n in r.notes)
    assert {c.status for c in r.claims if "44,957" in c.text} == {"uncheckable"}


def test_the_uncovered_numbers_can_be_listed(tmp_path):
    assert flagged(run(tmp_path, FIRST_QUARTER, select=("ONS006",))) == [
        ("ONS006", "$44,957"), ("ONS006", "1,637")]


def test_a_sentence_restating_an_uncovered_cell_is_not_checked_either(tmp_path):
    r = run(tmp_path, FIRST_QUARTER + "\nRide revenue was $45.0 million in the first quarter.\n\n"
                                      "Fares were $71.3 million.\n")
    assert flagged(r) == [("ONS002", "March 31"), ("ONS001", "$71.3 million")]
    assert r.unchecked == 3


def test_an_uncovered_cell_is_still_flagged_when_its_row_is_contradicted(tmp_path):
    r = run(tmp_path, FIRST_QUARTER.replace("4,452", "4,425"))
    assert flagged(r) == [("ONS002", "March 31"), ("ONS001", "1,637"), ("ONS005", "4,425")]


def test_evidence_without_statements_leaves_every_column_checked(tmp_path):
    r = run(tmp_path, FIRST_QUARTER, "Ride revenue was $55.4 million and net income $4.5 million for June 30, 2024.")
    assert ("ONS001", "$44,957") in flagged(r) and r.unchecked == 0


def test_a_percentage_the_documents_own_supported_row_gives_is_derived(tmp_path):
    table = ("| (In thousands) | Three Months Ended June 30, 2024 | Three Months Ended June 30, 2023 | % Change |\n"
             "| --- | --- | --- | --- |\n| Repair costs | 32,798 | 33,314 | {} |\n| Gross margin | {} | 37.5% | |\n"
             "| Ride revenue | 55,425 | 53,336 | |\n| Gross profit | 22,627 | 20,022 | |\n")
    assert flagged(run(tmp_path, table.format("(1.5)%", "40.8%"))) == []
    assert flagged(run(tmp_path, table.format("(5.1)%", "48.0%"))) == [("ONS001", "(5.1)%"), ("ONS001", "48.0%")]
    listed = run(tmp_path, table.format("(1.5)%", "40.8%"), extend_select=("ONS004",))
    assert "ONS004" in {c for c, _ in flagged(listed)}


def test_findings_are_ranked_with_contradictions_first(tmp_path):
    r = run(tmp_path, "Seven depots opened, 71.3% of them new, in 2019.\n\n" + QUARTER
            + "| Ride revenue | $55,425 | $55,336 |\n| Net income | 4,452 | 3,443 |\n")
    assert [f.code for f in r.ranked()][:2] == ["ONS005", "ONS001"]


def test_a_table_split_by_a_page_break_keeps_its_columns():
    page = "| | Q1 2024 | Q2 2024 |\n| --- | --- | --- |\n| Rides | 1,204 | 1,377 |\n| Repairs | 311 | 298 |\n"
    rest = "\n| Depots | 14,200 | 15,100 |\n| --- | --- | --- |\n| Docks | 9,700 | 9,900 |\n"
    assert {c.label: c.column for c in ev.table_cells(page + rest)} == dict.fromkeys(
        ("Rides", "Repairs", "Depots", "Docks"), "Q2 2024")
    wider = "\n| Depots | 14,200 | 15,100 | 16,000 |\n| Docks | 9,700 | 9,900 | 9,950 |\n"
    assert {c.column for c in ev.table_cells(page + wider) if c.label == "Docks"} == {""}


def test_within_a_rule_numbers_in_rows_the_evidence_also_has_rank_higher(tmp_path):
    r = run(tmp_path, QUARTER + "| Ride revenue | $55,425 | $53,336 |\n| Depot goodwill | 7,719 | 3,443 |\n"
                                "| Staff costs | 912 | 14,772 |\n")
    assert [f.message.split(":")[0] for f in r.ranked()] == ["912", "7,719", "3,443"]


def test_a_finding_says_which_of_two_equal_numbers_in_a_row_it_means(tmp_path):
    r = run(tmp_path, QUARTER + "| Ride revenue | $55,425 | $55,425 |\n| Net income | 4,452 | 3,443 |\n")
    [f] = r.findings
    assert (f.code, f.start) == ("ONS005", f.snippet.rindex("$55,425"))
    assert as_dict(r)["findings"][0]["start"] == f.start


ROWS = [["(In thousands)", "Three Months Ended June 30, 2024", "Three Months Ended June 30, 2023"],
        ["Ride revenue", "$55,425", "$55,336"], ["Repair costs", "32,798", "33,314"], ["Net income", "4,452", "3,443"]]


def _docx_table(path):
    d = docx.Document()
    table = d.add_table(len(ROWS), 3)
    for i, row in enumerate(ROWS):
        for j, text in enumerate(row):
            table.cell(i, j).text = text
    d.save(str(path))


def _pptx_table(path):
    deck = Presentation()
    shape = deck.slides.add_slide(deck.slide_layouts[6]).shapes.add_table(len(ROWS), 3, 0, 0, 9000000, 3000000)
    for i, row in enumerate(ROWS):
        for j, text in enumerate(row):
            shape.table.cell(i, j).text = text
    deck.save(str(path))


@pytest.mark.parametrize(("name", "write"), [("memo.docx", _docx_table), ("deck.pptx", _pptx_table)])
def test_a_word_or_powerpoint_table_is_lined_up_too(tmp_path, name, write):
    write(tmp_path / name)
    evidence = ev.Evidence()
    evidence.add("filing.md", FILING)
    r = check(tmp_path / name, evidence, Settings(llm=False))
    assert flagged(r) == [("ONS005", "$55,336")]


def test_the_summary_does_not_call_unchecked_numbers_supported(tmp_path):
    out = io.StringIO()
    render_text([run(tmp_path, FIRST_QUARTER, ignore=("ONS002",))], out)
    assert "supported" not in out.getvalue()
    assert "No findings across 3 claims; 2 numbers not checked (numbers only)." in out.getvalue()
    assert as_dict(run(tmp_path, FIRST_QUARTER))["unchecked"] == 2


def test_top_prints_only_the_strongest_findings_and_says_how_many_there_were(tmp_path, capsys):
    (tmp_path / "filing.md").write_text(FILING)
    (tmp_path / "release.md").write_text("Fares were $71.3 million in 2019.\n\n" + QUARTER
                                         + "| Ride revenue | $55,425 | $55,336 |\n| Net income | 4,452 | 3,443 |\n")
    command = [str(tmp_path / "release.md"), "--evidence", str(tmp_path / "filing.md"), "--no-llm", "--top"]
    assert cli.main([*command, "1"]) == 1
    out = capsys.readouterr().out
    assert "ONS005 $55,336" in out and "ONS001" not in out
    assert "the 1 strongest of 3 findings" in out
    with pytest.raises(SystemExit):
        cli.main([*command, "0"])
