"""The pipeline eval's scripted human: answers by field, declines what it wasn't scripted for, and
the score surfaces what was left without a value."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from eval_agent_trajectory import (  # noqa: E402
    DiscerningReviewer,
    GroundTruth,
    build_fk_fields,
    is_spelling_variant,
    parse_answers,
)
from eval_pipeline import score  # noqa: E402

from amplify_excel_migrator.agent.models import (
    GroupFormError,
    GroupFormField,
    GroupSplitProposal,
    NewRecord,
    NewRecordProposal,
    ValueMapping,
    ValueMappingProposal,
)  # noqa: E402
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


from amplify_excel_migrator.agent.models import (
    GroupFormError,
    GroupFormField,
    GroupSplitProposal,
    ValueMapping,
    ValueMappingProposal,
)  # noqa: E402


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


def _mapping(column, from_value, to_value, id_="m1"):
    return ValueMapping(id_, "Observation", column, from_value, to_value, "", 1)


def _fk_reviewer():
    return DiscerningReviewer({}, GroundTruth({}), fk_fields={"reporter", "site"})


@pytest.mark.parametrize(
    "written, record, expected",
    [
        ("Eliran Luski", "Eliran Lusky", True),
        ("Reem Neri", "Re'em Neri", True),
        ("Kobi Twina.", "Kobi Twina", True),
        ("Eliran Luski", "ELIRAN  LUSKY", True),
        ("Dana Levi", "Dana Levi, Noa Bar", False),
        ("Dana Levi", "Noa Bar", False),
        ("Dana", "", False),
    ],
)
def test_a_name_change_is_judged_by_resemblance(written, record, expected):
    assert is_spelling_variant(written, record) is expected


def test_a_foreign_key_mapping_that_is_not_a_spelling_variant_is_rejected():
    reviewer = _fk_reviewer()
    proposal = ValueMappingProposal(
        summary="",
        mappings=[
            _mapping("Reporter", "Eliran Luski", "Eliran Lusky", "ok"),
            _mapping("Reporter", "Dana Levi", "Dana Levi, Noa Bar", "joint"),
        ],
    )

    result = reviewer.review_value_mappings(proposal)

    assert (result.approved_ids, result.rejected_ids) == (["ok"], ["joint"])
    assert "not a spelling variant" in reviewer.log[-1]["reason"]


def test_only_foreign_key_columns_are_judged_by_resemblance():
    proposal = ValueMappingProposal(summary="", mappings=[_mapping("distance", "100+", "100", "num")])

    assert _fk_reviewer().review_value_mappings(proposal).approved_ids == ["num"]


def test_a_mapping_to_nothing_is_still_rejected_for_a_foreign_key():
    proposal = ValueMappingProposal(summary="", mappings=[_mapping("Site", "Bar", "", "empty")])

    assert _fk_reviewer().review_value_mappings(proposal).rejected_ids == ["empty"]


class _Parser:
    def __init__(self, fields):
        self._fields = fields

    def parse_model_structure(self, _):
        return {"fields": self._fields}


class _Client:
    def get_model_structure(self, model):
        return {}


def test_foreign_key_columns_are_the_id_fields_without_their_suffix():
    fields = [
        {"name": "reporterId", "is_id": True},
        {"name": "owner", "is_id": True},
        {"name": "notes", "is_id": False},
    ]

    assert build_fk_fields(_Client(), _Parser(fields), "Observation") == {"reporter", "owner"}


def test_no_foreign_key_columns_when_the_schema_cannot_be_read():
    class Broken:
        def get_model_structure(self, model):
            raise RuntimeError("down")

    assert build_fk_fields(Broken(), _Parser([]), "Observation") == set()


def _group_proposal(total=5, drafted=True, errors=(), groups=({"width": 50.0}, {"width": 30.0})):
    return GroupSplitProposal(
        sheet_name="Observation",
        row=7,
        field_name="individualGroups",
        cells={"width": "x"},
        context={},
        total=total,
        fields=[GroupFormField("count", "Int", True, []), GroupFormField("width", "Float", False, [])],
        groups=list(groups),
        drafted_by_model=drafted,
        single_group={},
        unread={},
        errors=list(errors),
    )


@pytest.mark.parametrize("total, counts", [(5, [3, 2]), (2, [1, 1]), (None, [1, 1])])
def test_a_group_draft_is_saved_with_the_total_divided(total, counts):
    reviewer = _reviewer()
    saved = reviewer.split_groups(_group_proposal(total))
    assert saved == [{"count": counts[0], "width": 50.0}, {"count": counts[1], "width": 30.0}]
    assert reviewer.log == [{"kind": "group_form", "id": "Observation:7", "groups": saved, "decision": "saved"}]


def test_counts_the_draft_already_has_are_kept():
    saved = _reviewer().split_groups(_group_proposal(groups=({"count": 1, "width": 50.0}, {"count": 4, "width": 30.0})))
    assert [group["count"] for group in saved] == [1, 4]


@pytest.mark.parametrize(
    "proposal", [_group_proposal(drafted=False), _group_proposal(errors=[GroupFormError(0, "width", "bad")])]
)
def test_a_group_form_without_a_draft_or_with_errors_is_skipped(proposal):
    reviewer = _reviewer()
    assert reviewer.split_groups(proposal) is None
    assert reviewer.log[0]["decision"] == "skipped"


@pytest.mark.parametrize(
    "settings, expected",
    [
        ({}, ("skip", None)),
        ({"pick_first": True}, ("add", None)),
        ({"pick_first": True, "answers": {"reporter": "Arik"}}, ("use", "Arik")),
        ({"answers": {"group": "Sharks"}}, ("skip", None)),
    ],
)
def test_new_records_are_decided_as_the_single_question_would_be(settings, expected):
    reviewer = DiscerningReviewer({}, GroundTruth({}), **settings)
    record = NewRecord("Reporter:Dana", "Reporter", "Dana", ["Observation.reporter"], 1, None, [])

    decision = reviewer.review_new_records(NewRecordProposal("s", [record]))["Reporter:Dana"]

    assert (decision.action, decision.name) == expected
    assert reviewer.log[-1]["kind"] == "new_record"
