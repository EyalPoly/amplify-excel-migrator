import pandas as pd
import pytest

from amplify_excel_migrator.agent.group_form import GroupRow, build_proposal, check_answer, draft_groups
from amplify_excel_migrator.agent.models import GroupFormField
from amplify_excel_migrator.schema import FieldParser


def _f(name, type_, required=False, values=()):
    return {
        "name": name,
        "type": type_,
        "is_required": required,
        "is_list": False,
        "is_scalar": not values,
        "is_id": False,
        "is_enum": bool(values),
        "is_custom_type": False,
        "inline_enum_values": list(values),
    }


FIELDS = [
    _f("count", "Int", required=True),
    _f("width", "Float"),
    _f("length", "Float"),
    _f("sex", "Sex", values=["NA", "MALE", "FEMALE", "BOTH"]),
    _f("condition", "Condition", values=["ALIVE_AND_FREE", "FOUND_DEAD"]),
]


def _row(total, failing=("width",), **cells):
    return GroupRow(fields=FIELDS, cells=cells, failing=list(failing), total_field="count", total=total)


def _draft(row, split):
    return draft_groups(row, split, FieldParser())


def test_model_values_are_parsed_and_the_rest_is_shared():
    row = _row(4, count=4, width="3 ברוחב 50 ו-1 ברוחב 30", sex="Both")
    groups, unread = _draft(row, [{"count": 3, "width": "50"}, {"count": 1, "width": "30"}])
    assert groups == [{"count": 3, "width": 50.0, "sex": "BOTH"}, {"count": 1, "width": 30.0, "sex": "BOTH"}]
    assert unread == {}


def test_a_range_becomes_its_midpoint():
    groups, _ = _draft(_row(4, count=4, width="x"), [{"count": 3, "width": "80-90"}, {"count": 1, "width": "130"}])
    assert [g["width"] for g in groups] == [85.0, 130.0]


@pytest.mark.parametrize("count, total", [(4, 4), (1, 1), (None, None), ("2-3-1", 6), ("2-x", None)])
def test_counts_the_sheet_does_not_give_per_group_stay_blank(count, total):
    groups, unread = _draft(_row(total, count=count, width="x"), [{"width": "60"}, {"width": "70"}])
    assert groups == [{"width": 60.0}, {"width": 70.0}] and unread == {}


def test_partly_missing_counts_stay_blank():
    groups, _ = _draft(_row(4, count=4, width="x"), [{"count": 1, "width": "90"}, {"width": "60"}])
    assert groups == [{"count": 1, "width": 90.0}, {"width": 60.0}]


def test_a_field_given_for_one_group_is_not_shared_with_the_others():
    groups, _ = _draft(_row(2, sex="Both", width="x"), [{"width": "80", "sex": "MALE"}, {"width": "90"}])
    assert [g.get("sex") for g in groups] == ["MALE", None]


@pytest.mark.parametrize("name, text", [("condition", "Alive"), ("length", "nan"), ("length", "tail")])
def test_a_shared_value_that_does_not_parse_is_reported(name, text):
    groups, unread = _draft(_row(2, width="60 80", **{name: text}), [{"width": "60"}, {"width": "80"}])
    assert unread == {name: text} and all(name not in g for g in groups)


def test_a_dash_in_another_column_gives_one_part_per_group():
    groups, unread = _draft(_row(2, width="60 80", length="40-50"), [{"width": "60"}, {"width": "80"}])
    assert [g["length"] for g in groups] == [40.0, 50.0] and unread == {}


def test_a_dash_with_another_number_of_parts_is_reported_not_summed():
    groups, unread = _draft(_row(3, width="x", length="40-50"), [{"width": "60"}] * 3)
    assert unread == {"length": "40-50"} and all("length" not in g for g in groups)


def test_a_dash_part_that_does_not_parse_leaves_the_whole_field_out():
    groups, unread = _draft(_row(2, width="x", length="40-tail"), [{"width": "60"}] * 2)
    assert unread == {"length": "40-tail"} and all("length" not in g for g in groups)


def test_a_split_count_cell_keeps_its_parts():
    groups, _ = _draft(_row(5, count="1-4", width="60 80"), [{"width": "60"}, {"width": "80"}])
    assert [g["count"] for g in groups] == [1, 4]


def test_a_date_in_a_number_column_is_reported():
    _, unread = _draft(_row(2, width="x", length=pd.Timestamp("2025-05-04")), [{}, {}])
    assert list(unread) == ["length"]


def test_no_split_gives_shared_values_only():
    row = _row(4, count=4, width="60 80", sex="Both")
    assert _draft(row, [{}, {}])[0] == [{"sex": "BOTH"}] * 2
    assert _draft(row, [{}])[0] == [{"count": 4, "sex": "BOTH"}]


def test_fields_follow_the_schema_order():
    groups, _ = _draft(_row(2, sex="Male", length=10, width="x"), [{"width": "60", "count": 1}, {"count": 1}])
    assert list(groups[0]) == ["count", "width", "length", "sex"]


def _check(answer):
    return check_answer(FIELDS, "count", answer, FieldParser())


def test_answer_is_parsed():
    groups, errors = _check([{"count": "3", "width": "80-90", "sex": "both"}])
    assert groups == [{"count": 3, "width": 85.0, "sex": "BOTH"}]
    assert errors == []


@pytest.mark.parametrize("blank", [None, "", "  ", float("nan")])
def test_blank_values_are_left_out(blank):
    assert _check([{"count": 1, "width": blank, "sex": blank}]) == ([{"count": 1}], [])


@pytest.mark.parametrize(
    "answer, group, field",
    [
        ([], None, None),
        (None, None, None),
        ("text", None, None),
        ([{"count": 1}, {}], 1, None),
        ([{"count": 1}, "text"], 1, None),
        ([{"width": 50}], 0, "count"),
        ([{"count": 1, "width": "tail"}], 0, "width"),
        ([{"count": 1, "width": "nan"}], 0, "width"),
        ([{"count": 1, "width": "inf"}], 0, "width"),
        ([{"count": 1, "width": [1]}], 0, "width"),
        ([{"count": 1, "width": pd.Timestamp("2025-05-04")}], 0, "width"),
        ([{"count": "2.5"}], 0, "count"),
        ([{"count": 2.5}], 0, "count"),
        ([{"count": "2-3"}], 0, "count"),
        ([{"count": "inf"}], 0, "count"),
        ([{"count": True}], 0, "count"),
        ([{"count": 0}], 0, "count"),
        ([{"count": "-2"}], 0, "count"),
        ([{"wdth": 3, "count": 1}], 0, "wdth"),
    ],
)
def test_errors_name_the_group_and_field(answer, group, field):
    groups, [error] = _check(answer)
    assert groups == []
    assert (error.group, error.field) == (group, field)
    assert error.message


def test_all_errors_are_returned_together():
    _, errors = _check([{"count": 1, "width": "tail"}, {"count": "x", "sex": "neither"}])
    assert [(e.group, e.field) for e in errors] == [(0, "width"), (1, "count"), (1, "sex")]


def test_one_group_is_a_valid_answer():
    assert _check([{"count": 4}]) == ([{"count": 4}], [])


def test_a_model_without_a_total_field_takes_any_whole_number():
    assert check_answer(FIELDS, None, [{"count": 0}], FieldParser()) == ([{"count": 0}], [])


def _proposal(split, **cells):
    row = _row(4, count=4, width="3 ברוחב 50 ו-1 ברוחב 30", sex="Both", **cells)
    return build_proposal(
        "Observation", 12, "individualGroups", {"Width": row.cells["width"]}, {"Count": 4}, row, split, FieldParser()
    )


def test_proposal_holds_the_draft_and_the_single_group():
    proposal = _proposal([{"width": "50"}, {"width": "30"}])
    assert proposal.groups == [{"width": 50.0, "sex": "BOTH"}, {"width": 30.0, "sex": "BOTH"}]
    assert proposal.single_group == {"count": 4, "sex": "BOTH"}
    assert proposal.drafted_by_model is True
    assert proposal.fields[0] == GroupFormField("count", "Int", True, [])
    assert proposal.fields[3].allowed_values == ["NA", "MALE", "FEMALE", "BOTH"]
    assert (proposal.row, proposal.total, proposal.errors) == (12, 4, [])


def test_proposal_without_a_draft():
    proposal = _proposal([])
    assert proposal.groups == [{"sex": "BOTH"}] * 2
    assert proposal.drafted_by_model is False


def test_unread_holds_what_either_form_had_to_leave_blank():
    # one part per group fits the two drafted groups, but not the single one
    assert _proposal([{"width": "50"}, {"width": "30"}], length="40-50", condition="Alive").unread == {
        "length": "40-50",
        "condition": "Alive",
    }
