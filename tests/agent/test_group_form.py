import pandas as pd
import pytest

from amplify_excel_migrator.agent.group_form import GroupRow, draft_groups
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
