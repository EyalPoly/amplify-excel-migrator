"""The pipeline eval's scripted human: answers by field, declines what it wasn't scripted for, and
the score surfaces what was left without a value."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from eval_agent_trajectory import DiscerningReviewer, GroundTruth, parse_answers  # noqa: E402
from eval_pipeline import score  # noqa: E402

from amplify_excel_migrator.agent.pipeline import PipelineReport, header_question  # noqa: E402


def _reviewer(answers=None):
    return DiscerningReviewer({}, GroundTruth({}), answers=answers)


def test_answer_returns_the_scripted_value_for_the_field_the_question_names():
    reviewer = _reviewer({"groupId": "Sharks"})
    question = "Sheet 'Observation': required field 'groupId' is empty in 2 row(s)"
    assert reviewer.answer(question) == "Sharks"
    assert reviewer.log == [{"kind": "answer", "question": question, "answer": "Sharks"}]


def test_scripted_answer_is_found_when_choices_are_given():
    reviewer = _reviewer({"reporter": "Dror Gilat"})
    question = "Sheet 'Observation': 'Drorr' in 'reporter' (2 row(s)) matches no record."

    assert reviewer.answer(question, choices=["A", "B"]) == "Dror Gilat"
    assert reviewer.log == [{"kind": "answer", "question": question, "answer": "Dror Gilat", "choices": ["A", "B"]}]


def test_answer_declines_a_question_it_has_no_value_for():
    reviewer = _reviewer({"groupId": "Sharks"})
    assert reviewer.answer("required field 'count' is empty") == ""
    assert reviewer.log[-1]["answer"] == ""


def test_answer_matches_the_whole_quoted_field_name_not_a_prefix():
    assert _reviewer({"group": "Sharks"}).answer("required field 'groupId' is empty") == ""


def test_reviewer_built_without_answers_declines():
    # eval_agent_trajectory.py constructs the reviewer without answers; its ask_user path must not crash.
    assert DiscerningReviewer({}, GroundTruth({})).answer("required field 'groupId'") == ""


def test_pick_first_answers_a_question_with_choices_by_its_first_choice():
    reviewer = DiscerningReviewer({}, GroundTruth({}), pick_first=True)

    assert reviewer.answer("'Drorr' in 'reporter'", ["Dror Gilat", "Arik"]) == "Dror Gilat"


def test_pick_first_declines_a_question_without_choices():
    assert DiscerningReviewer({}, GroundTruth({}), pick_first=True).answer("required field 'groupId'") == ""


def test_a_scripted_answer_wins_over_pick_first():
    reviewer = DiscerningReviewer({}, GroundTruth({}), answers={"reporter": "Arik"}, pick_first=True)

    assert reviewer.answer("'Drorr' in 'reporter'", ["Dror Gilat", "Arik"]) == "Arik"


def test_without_pick_first_a_question_with_choices_is_declined():
    assert DiscerningReviewer({}, GroundTruth({})).answer("'Drorr' in 'reporter'", ["Dror Gilat"]) == ""


def test_parse_answers_splits_on_the_first_equals():
    assert parse_answers(["groupId=Sharks", " count = 1 ", "note=a=b"]) == {
        "groupId": "Sharks",
        "count": "1",
        "note": "a=b",
    }
    assert parse_answers(None) == {}


@pytest.mark.parametrize("bad", ["groupId", "=Sharks", "groupId=", "groupId=  "])
def test_parse_answers_rejects_malformed_pairs(bad):
    with pytest.raises(SystemExit):
        parse_answers([bad])


def test_pipeline_score_reports_needs_value_and_missing_required_counts():
    report = PipelineReport(
        needs_value=[{"sheet": "Observation", "column": "group", "rows": 2, "reason": "no answer given"}]
    )
    events = [
        {"kind": "missing_required_resolution", "payload": {}},
        {"kind": "human_answer", "payload": {}},
        {"kind": "report", "payload": {}},
    ]

    result = score(events, report)

    assert result["needs_value"] == report.needs_value
    assert result["counts"]["missing_required_resolutions"] == 1
    assert result["counts"]["human_answers"] == 1


from amplify_excel_migrator.agent.models import ValueMapping, ValueMappingProposal  # noqa: E402


def test_enum_mapping_on_a_bare_sub_field_column_is_judged_against_its_enum():
    reviewer = DiscerningReviewer({"condition": {"ALIVE_AND_FREE"}}, GroundTruth({}))
    bad = ValueMapping(
        id="a", sheet_name="Observation", column="Condition", from_value="Alive", to_value="ALIVE", rationale=""
    )
    good = ValueMapping(
        id="b",
        sheet_name="Observation",
        column="Condition",
        from_value="Alive",
        to_value="ALIVE_AND_FREE",
        rationale="",
    )
    result = reviewer.review_value_mappings(ValueMappingProposal(summary="s", mappings=[bad, good]))
    assert result.rejected_ids == ["a"] and result.approved_ids == ["b"]


def test_pipeline_score_counts_value_resolutions():
    events = [{"kind": "value_resolution", "payload": {}}, {"kind": "report", "payload": {}}]
    assert score(events, PipelineReport())["counts"]["value_resolutions"] == 1


def _header_reviewer(expected, header="Remark", **kwargs):
    return DiscerningReviewer({}, GroundTruth({"Observation": {header: expected}}), **kwargs)


@pytest.mark.parametrize("pick_first", [False, True])
@pytest.mark.parametrize("expected, answer", [("notes", "notes"), (None, ""), ("elsewhere", "")])
def test_a_header_question_is_answered_from_the_ground_truth(expected, answer, pick_first):
    reviewer = _header_reviewer(expected, pick_first=pick_first)
    question = header_question("Observation", "Remark", ["a"])

    assert reviewer.answer(question, choices=["count", "notes"]) == answer


def test_a_header_with_a_quote_is_read_whole():
    reviewer = _header_reviewer("notes", header="Finder's note")
    question = header_question("Observation", "Finder's note", [])

    assert reviewer.answer(question, choices=["notes"]) == "notes"


def test_an_answered_header_counts_as_an_approved_rename():
    reviewer = _header_reviewer("notes")

    reviewer.answer(header_question("Observation", "Remark", []), choices=["notes"])

    assert [(e["kind"], e.get("decision")) for e in reviewer.log] == [("rename", "approved"), ("answer", None)]
