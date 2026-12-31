"""Tests for DataTransformer class"""

from collections import Counter
from io import BytesIO

import pytest
from unittest.mock import MagicMock
import pandas as pd
from amplify_excel_migrator.data import transformer as transformer_module
from amplify_excel_migrator.data.transformer import DataTransformer, FieldParseError, split_names
from amplify_excel_migrator.migration.models import FieldError
from amplify_excel_migrator.schema import FieldParser


@pytest.fixture
def mock_field_parser():
    parser = MagicMock()
    parser.clean_input.side_effect = lambda x: x
    parser.parse_field_input.side_effect = lambda field, name, value, **kwargs: value
    parser.parse_scalar_array.side_effect = lambda field, name, value: (
        value.split(",") if isinstance(value, str) else value
    )
    return parser


@pytest.fixture
def transformer(mock_field_parser):
    return DataTransformer(field_parser=mock_field_parser)


class TestDataTransformerInit:
    """Test DataTransformer initialization"""

    def test_initializes_with_field_parser(self, mock_field_parser):
        transformer = DataTransformer(field_parser=mock_field_parser)
        assert transformer.field_parser == mock_field_parser


class TestTransformRowsToRecords:
    """Test transform_rows_to_records method"""

    def test_transforms_all_rows_successfully(self, transformer):
        df = pd.DataFrame({"name": ["John", "Jane"], "age": [25, 30]})
        parsed_model = {
            "fields": [
                {
                    "name": "name",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                }
            ]
        }

        records, row_dict, failed = transformer.transform_rows_to_records(df, parsed_model, "name", {})

        assert len(records) == 2
        assert records[0]["name"] == "John"
        assert records[1]["name"] == "Jane"
        assert len(failed) == 0

    def test_creates_row_dict_by_primary_field(self, transformer):
        df = pd.DataFrame({"name": ["John", "Jane"], "age": [25, 30]})
        parsed_model = {
            "fields": [
                {
                    "name": "name",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                }
            ]
        }

        records, row_dict, failed = transformer.transform_rows_to_records(df, parsed_model, "name", {})

        assert "John" in row_dict
        assert "Jane" in row_dict
        assert row_dict["John"]["age"] == 25
        assert row_dict["Jane"]["age"] == 30

    def test_handles_transformation_errors(self, transformer):
        df = pd.DataFrame({"name": ["John", "Jane"], "age": [25, 30]})
        parsed_model = {
            "fields": [
                {
                    "name": "name",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                }
            ]
        }

        transformer.transform_row_to_record = MagicMock(side_effect=[{"name": "John"}, Exception("Transform error")])

        records, row_dict, failed = transformer.transform_rows_to_records(df, parsed_model, "name", {})

        assert len(records) == 1
        assert len(failed) == 1
        assert failed[0]["primary_field"] == "name"
        assert failed[0]["primary_field_value"] == "Jane"
        assert "Transform error" in failed[0]["error"]

    def test_uses_row_count_when_primary_field_missing(self, transformer):
        df = pd.DataFrame({"age": [25, 30]})
        parsed_model = {
            "fields": [
                {
                    "name": "age",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                }
            ]
        }

        records, row_dict, failed = transformer.transform_rows_to_records(df, parsed_model, "name", {})

        assert "Row 1" in row_dict
        assert "Row 2" in row_dict

    def test_skips_none_records(self, transformer):
        df = pd.DataFrame({"name": ["John", "Jane"]})
        parsed_model = {
            "fields": [
                {
                    "name": "name",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                }
            ]
        }

        transformer.transform_row_to_record = MagicMock(side_effect=[{"name": "John"}, None])

        records, row_dict, failed = transformer.transform_rows_to_records(df, parsed_model, "name", {})

        assert len(records) == 1
        assert records[0]["name"] == "John"

    def test_row_dict_by_primary_keyed_by_parsed_value_not_raw(self):
        """Regression: a raw primary-field value that differs from its parsed form
        (e.g. surrounding whitespace) must not orphan the row lookup used to
        reconstruct failed-record exports."""
        df = pd.DataFrame({"name": [" John ", "Jane"], "age": [25, 30]})
        parsed_model = {
            "fields": [
                {
                    "name": "name",
                    "type": "String",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": True,
                    "is_enum": False,
                }
            ]
        }
        transformer = DataTransformer(field_parser=FieldParser())

        records, row_dict, failed = transformer.transform_rows_to_records(df, parsed_model, "name", {})

        assert len(failed) == 0
        assert records[0]["name"] == "John"
        assert "John" in row_dict
        assert " John " not in row_dict
        assert row_dict["John"]["age"] == 25


class TestTransformRowToRecord:
    """Test transform_row_to_record method"""

    def test_transforms_row_with_all_fields(self, transformer):
        row_dict = {"name": "John", "age": 25}
        parsed_model = {
            "fields": [
                {
                    "name": "name",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                },
                {
                    "name": "age",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                },
            ]
        }

        result = transformer.transform_row_to_record(row_dict, parsed_model, {})

        assert result["name"] == "John"
        assert result["age"] == 25

    def test_skips_none_values(self, transformer):
        row_dict = {"name": "John", "age": 25}
        parsed_model = {
            "fields": [
                {
                    "name": "name",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                },
                {
                    "name": "email",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                },
            ]
        }

        transformer.parse_input = MagicMock(side_effect=[lambda: "John", lambda: None][0:2])
        transformer.parse_input.side_effect = ["John", None]

        result = transformer.transform_row_to_record(row_dict, parsed_model, {})

        assert "name" in result
        assert "email" not in result

    def test_processes_all_fields_in_model(self, transformer):
        row_dict = {"name": "John", "age": 25, "city": "NYC"}
        parsed_model = {
            "fields": [
                {
                    "name": "name",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                },
                {
                    "name": "age",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                },
                {
                    "name": "city",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                },
            ]
        }

        result = transformer.transform_row_to_record(row_dict, parsed_model, {})

        assert len(result) == 3

    def test_collects_all_field_errors_before_raising(self, transformer):
        """A row with 2 bad fields must report both errors, not just the first."""
        row_dict = {"name": "John", "depth": "bad", "temperature": "also_bad"}
        parsed_model = {
            "fields": [
                {
                    "name": "name",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "String",
                },
                {
                    "name": "depth",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "Float",
                },
                {
                    "name": "temperature",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "Float",
                },
            ]
        }

        def parse_side_effect(row, field, cache, group_totals=None, links=None):
            if field["name"] == "depth":
                raise ValueError("'depth' could not be parsed as Float (value: 'bad')")
            if field["name"] == "temperature":
                raise ValueError("'temperature' could not be parsed as Float (value: 'also_bad')")
            return row.get(field["name"])

        transformer.parse_input = MagicMock(side_effect=parse_side_effect)

        with pytest.raises(ValueError) as exc_info:
            transformer.transform_row_to_record(row_dict, parsed_model, {})

        error = str(exc_info.value)
        assert "'depth' could not be parsed as Float (value: 'bad')" in error
        assert "'temperature' could not be parsed as Float (value: 'also_bad')" in error

    def test_field_errors_joined_with_pipe_separator(self, transformer):
        parsed_model = {
            "fields": [
                {
                    "name": "a",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "Int",
                },
                {
                    "name": "b",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "Int",
                },
            ]
        }
        transformer.parse_input = MagicMock(
            side_effect=[
                ValueError("error A"),
                ValueError("error B"),
            ]
        )

        with pytest.raises(ValueError, match=r"error A \| error B"):
            transformer.transform_row_to_record({}, parsed_model, {})

    def test_raises_on_single_optional_field_error(self, transformer):
        parsed_model = {
            "fields": [
                {
                    "name": "name",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "String",
                },
                {
                    "name": "depth",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "Float",
                },
            ]
        }
        transformer.parse_input = MagicMock(
            side_effect=[
                "John",
                ValueError("'depth' could not be parsed as Float (value: 'invalid')"),
            ]
        )

        with pytest.raises(ValueError, match="depth"):
            transformer.transform_row_to_record({"name": "John", "depth": "invalid"}, parsed_model, {})

    def test_all_fields_are_attempted_even_after_error(self, transformer):
        """The loop must not stop at the first failing field."""
        call_order = []

        def parse_side_effect(row, field, cache, group_totals=None, links=None):
            call_order.append(field["name"])
            if field["name"] == "depth":
                raise ValueError("bad depth")
            return row.get(field["name"])

        transformer.parse_input = MagicMock(side_effect=parse_side_effect)

        parsed_model = {
            "fields": [
                {
                    "name": "name",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "String",
                },
                {
                    "name": "depth",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "Float",
                },
                {
                    "name": "temperature",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "Float",
                },
            ]
        }

        with pytest.raises(ValueError):
            transformer.transform_row_to_record(
                {"name": "John", "depth": "bad", "temperature": 25.0},
                parsed_model,
                {},
            )

        assert call_order == ["name", "depth", "temperature"]

    def test_no_error_raised_when_all_fields_parse_successfully(self, transformer):
        parsed_model = {
            "fields": [
                {
                    "name": "name",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "String",
                },
                {
                    "name": "depth",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "Float",
                },
            ]
        }
        transformer.parse_input = MagicMock(side_effect=["John", 10.5])

        result = transformer.transform_row_to_record({"name": "John", "depth": 10.5}, parsed_model, {})

        assert result == {"name": "John", "depth": 10.5}

    def test_required_and_optional_errors_both_collected(self, transformer):
        """Required field error and optional field error appear together in combined message."""
        parsed_model = {
            "fields": [
                {
                    "name": "date",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "AWSDate",
                },
                {
                    "name": "depth",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "Float",
                },
            ]
        }
        transformer.parse_input = MagicMock(
            side_effect=[
                ValueError("Required field 'date' is missing"),
                ValueError("'depth' could not be parsed as Float (value: 'bad')"),
            ]
        )

        with pytest.raises(ValueError) as exc_info:
            transformer.transform_row_to_record({}, parsed_model, {})

        error = str(exc_info.value)
        assert "date" in error
        assert "depth" in error

    def test_combined_error_ends_up_in_failed_rows(self, transformer):
        """End-to-end: transform_rows_to_records stores the combined error string."""
        df = pd.DataFrame([{"name": "John", "depth": "bad", "temperature": "bad"}])
        parsed_model = {
            "fields": [
                {
                    "name": "name",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "String",
                },
                {
                    "name": "depth",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "Float",
                },
                {
                    "name": "temperature",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "Float",
                },
            ]
        }

        def raise_on_bad(row, field, cache, group_totals=None, links=None):
            if field["name"] in ("depth", "temperature"):
                raise ValueError(f"'{field['name']}' could not be parsed as Float (value: 'bad')")
            return row.get(field["name"])

        transformer.parse_input = MagicMock(side_effect=raise_on_bad)

        _, _, failed = transformer.transform_rows_to_records(df, parsed_model, "name", {})

        assert len(failed) == 1
        error = failed[0]["error"]
        assert "depth" in error
        assert "temperature" in error


class TestStructuredFieldErrors:
    """parse failures are carried as structured FieldError objects, not just strings."""

    def test_fk_not_found_produces_structured_field_error(self, transformer):
        df = pd.DataFrame([{"species": "#REF!"}])
        parsed_model = {
            "fields": [
                {
                    "name": "speciesId",
                    "is_id": True,
                    "is_required": True,
                    "related_model": "Species",
                    "is_list": False,
                    "is_scalar": False,
                    "is_custom_type": False,
                }
            ]
        }
        fk_cache = {"Species": {"lookup": {"Panthera": "sp-1"}}}

        _, _, failed = transformer.transform_rows_to_records(df, parsed_model, "species", fk_cache)

        assert len(failed) == 1
        fes = failed[0]["field_errors"]
        assert len(fes) == 1
        assert (fes[0].column, fes[0].value, fes[0].kind) == ("species", "#REF!", "fk_not_found")

    def test_fk_field_error_carries_closest_existing_end_to_end(self, transformer):
        df = pd.DataFrame([{"site": "Qiryat Hayyim Beac"}])
        parsed_model = {
            "fields": [
                {
                    "name": "siteId",
                    "is_id": True,
                    "is_required": True,
                    "related_model": "Site",
                    "is_list": False,
                    "is_scalar": False,
                    "is_custom_type": False,
                }
            ]
        }
        fk_cache = {"Site": {"lookup": {"Qiryat Hayyim Beach": "site-1"}}}

        _, _, failed = transformer.transform_rows_to_records(df, parsed_model, "site", fk_cache)

        fe = failed[0]["field_errors"][0]
        assert fe.kind == "fk_not_found"
        assert fe.closest_existing[0]["name"] == "Qiryat Hayyim Beach"
        assert fe.closest_existing[0]["id"] == "site-1"

    def test_non_fk_field_error_has_empty_closest_existing(self, transformer):
        df = pd.DataFrame([{"other": "x"}])
        parsed_model = {
            "fields": [
                {
                    "name": "group",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": True,
                    "is_custom_type": False,
                }
            ]
        }

        _, _, failed = transformer.transform_rows_to_records(df, parsed_model, "group", {})

        fe = failed[0]["field_errors"][0]
        assert fe.kind == "missing_required"
        assert fe.closest_existing == []

    def test_missing_required_produces_structured_field_error(self, transformer):
        df = pd.DataFrame([{"other": "x"}])
        parsed_model = {
            "fields": [
                {
                    "name": "group",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "String",
                }
            ]
        }

        _, _, failed = transformer.transform_rows_to_records(df, parsed_model, "group", {})

        fes = failed[0]["field_errors"]
        assert (fes[0].column, fes[0].value, fes[0].kind) == ("group", None, "missing_required")

    def test_unparseable_value_produces_structured_field_error(self, transformer, mock_field_parser):
        mock_field_parser.parse_field_input.side_effect = None
        mock_field_parser.parse_field_input.return_value = None
        df = pd.DataFrame([{"depth": "bad"}])
        parsed_model = {
            "fields": [
                {
                    "name": "depth",
                    "is_id": False,
                    "is_required": False,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "Float",
                }
            ]
        }

        _, _, failed = transformer.transform_rows_to_records(df, parsed_model, "depth", {})

        fes = failed[0]["field_errors"]
        assert (fes[0].column, fes[0].value, fes[0].kind) == ("depth", "bad", "parse")

    def test_row_with_two_bad_fields_produces_two_structured_errors(self, transformer):
        df = pd.DataFrame([{"species": "#REF!"}])
        parsed_model = {
            "fields": [
                {
                    "name": "group",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "String",
                },
                {
                    "name": "speciesId",
                    "is_id": True,
                    "is_required": True,
                    "related_model": "Species",
                    "is_list": False,
                    "is_scalar": False,
                    "is_custom_type": False,
                },
            ]
        }
        fk_cache = {"Species": {"lookup": {"Panthera": "sp-1"}}}

        _, _, failed = transformer.transform_rows_to_records(df, parsed_model, "group", fk_cache)

        fes = failed[0]["field_errors"]
        assert {(fe.column, fe.value, fe.kind) for fe in fes} == {
            ("group", None, "missing_required"),
            ("species", "#REF!", "fk_not_found"),
        }

    def test_joined_error_string_still_produced_for_back_compat(self, transformer):
        df = pd.DataFrame([{"species": "#REF!"}])
        parsed_model = {
            "fields": [
                {
                    "name": "group",
                    "is_id": False,
                    "is_required": True,
                    "is_list": False,
                    "is_scalar": False,
                    "type": "String",
                },
                {
                    "name": "speciesId",
                    "is_id": True,
                    "is_required": True,
                    "related_model": "Species",
                    "is_list": False,
                    "is_scalar": False,
                    "is_custom_type": False,
                },
            ]
        }
        fk_cache = {"Species": {"lookup": {"Panthera": "sp-1"}}}

        _, _, failed = transformer.transform_rows_to_records(df, parsed_model, "group", fk_cache)

        error = failed[0]["error"]
        assert error.startswith("Parsing error: ")
        assert " | " in error
        assert "group" in error and "species" in error

    def test_non_field_parse_value_error_becomes_other_kind(self, transformer, mock_field_parser):
        mock_field_parser.build_custom_type_from_columns.side_effect = ValueError("boom")
        df = pd.DataFrame([{"length": "x"}])
        parsed_model = {
            "fields": [
                {
                    "name": "groups",
                    "is_id": False,
                    "is_required": False,
                    "is_list": True,
                    "is_scalar": False,
                    "is_custom_type": True,
                    "type": "IndividualGroup",
                    "custom_type_fields": [],
                }
            ]
        }

        _, _, failed = transformer.transform_rows_to_records(df, parsed_model, "groups", {})

        fes = failed[0]["field_errors"]
        assert (fes[0].column, fes[0].value, fes[0].kind, fes[0].message) == ("groups", None, "other", "boom")

    def test_unexpected_row_exception_becomes_single_other_field_error(self, transformer):
        transformer.transform_row_to_record = MagicMock(side_effect=RuntimeError("kaboom"))
        df = pd.DataFrame([{"name": "John"}])
        parsed_model = {"fields": []}

        _, _, failed = transformer.transform_rows_to_records(df, parsed_model, "name", {})

        fes = failed[0]["field_errors"]
        assert len(fes) == 1
        assert (fes[0].column, fes[0].value, fes[0].kind, fes[0].message) == (None, None, "other", "kaboom")


class TestParseInput:
    """Test parse_input method"""

    def test_parses_regular_field(self, transformer):
        row_dict = {"name": "John"}
        field = {
            "name": "name",
            "is_id": False,
            "is_required": True,
            "is_list": False,
            "is_scalar": False,
        }

        result = transformer.parse_input(row_dict, field, {})

        assert result == "John"

    def test_returns_none_for_missing_optional_field(self, transformer):
        row_dict = {"name": "John"}
        field = {
            "name": "email",
            "is_id": False,
            "is_required": False,
            "is_list": False,
            "is_scalar": False,
        }

        result = transformer.parse_input(row_dict, field, {})

        assert result is None

    def test_raises_error_for_missing_required_field(self, transformer):
        row_dict = {"name": "John"}
        field = {
            "name": "age",
            "is_id": False,
            "is_required": True,
            "is_list": False,
            "is_scalar": False,
        }

        with pytest.raises(ValueError, match="Required field 'age' is missing"):
            transformer.parse_input(row_dict, field, {})

    def test_returns_none_for_nan_values(self, transformer):
        row_dict = {"name": "John", "age": float("nan")}
        field = {
            "name": "age",
            "is_id": False,
            "is_required": False,
            "is_list": False,
            "is_scalar": False,
        }

        result = transformer.parse_input(row_dict, field, {})

        assert result is None

    def test_cleans_input_value(self, transformer, mock_field_parser):
        row_dict = {"name": "  John  "}
        field = {
            "name": "name",
            "is_id": False,
            "is_required": True,
            "is_list": False,
            "is_scalar": False,
        }
        mock_field_parser.clean_input.return_value = "John"

        result = transformer.parse_input(row_dict, field, {})

        mock_field_parser.clean_input.assert_called_once_with("  John  ")

    def test_resolves_foreign_key_field(self, transformer):
        row_dict = {"author": "John Doe"}
        field = {
            "name": "authorId",
            "is_id": True,
            "is_required": True,
            "related_model": "Author",
        }
        fk_cache = {"Author": {"lookup": {"John Doe": "author-123"}}}

        result = transformer.parse_input(row_dict, field, fk_cache)

        assert result == "author-123"

    def test_parses_scalar_array_field(self, transformer, mock_field_parser):
        row_dict = {"tags": "tag1,tag2,tag3"}
        field = {
            "name": "tags",
            "is_id": False,
            "is_required": False,
            "is_list": True,
            "is_scalar": True,
        }
        mock_field_parser.parse_scalar_array.return_value = ["tag1", "tag2", "tag3"]

        result = transformer.parse_input(row_dict, field, {})

        assert result == ["tag1", "tag2", "tag3"]

    def test_uses_field_parser_for_regular_fields(self, transformer, mock_field_parser):
        row_dict = {"age": "25"}
        field = {
            "name": "age",
            "is_id": False,
            "is_required": True,
            "is_list": False,
            "is_scalar": False,
        }
        mock_field_parser.parse_field_input.return_value = 25

        result = transformer.parse_input(row_dict, field, {})

        mock_field_parser.parse_field_input.assert_called_once()

    def test_raises_for_optional_field_when_parse_returns_none(self, transformer, mock_field_parser):
        """Optional field with a present value that fails to parse must raise, not silently drop."""
        row_dict = {"depth": "5-4"}
        field = {
            "name": "depth",
            "is_id": False,
            "is_required": False,
            "is_list": False,
            "is_scalar": False,
            "type": "Float",
        }
        mock_field_parser.parse_field_input.side_effect = None
        mock_field_parser.parse_field_input.return_value = None

        with pytest.raises(ValueError, match="'depth'"):
            transformer.parse_input(row_dict, field, {})

    def test_error_message_includes_field_name_type_and_value(self, transformer, mock_field_parser):
        row_dict = {"temperature": "warm"}
        field = {
            "name": "temperature",
            "is_id": False,
            "is_required": False,
            "is_list": False,
            "is_scalar": False,
            "type": "Float",
        }
        mock_field_parser.parse_field_input.side_effect = None
        mock_field_parser.parse_field_input.return_value = None

        with pytest.raises(ValueError) as exc_info:
            transformer.parse_input(row_dict, field, {})

        error = str(exc_info.value)
        assert "'temperature'" in error
        assert "Float" in error
        assert "warm" in error

    def test_does_not_raise_for_optional_field_absent_from_row(self, transformer):
        """Missing optional field → None is correct, must not raise."""
        row_dict = {}
        field = {
            "name": "depth",
            "is_id": False,
            "is_required": False,
            "is_list": False,
            "is_scalar": False,
            "type": "Float",
        }

        result = transformer.parse_input(row_dict, field, {})

        assert result is None

    def test_does_not_raise_for_optional_field_with_nan_value(self, transformer):
        """NaN optional field → None is correct, must not raise."""
        row_dict = {"depth": float("nan")}
        field = {
            "name": "depth",
            "is_id": False,
            "is_required": False,
            "is_list": False,
            "is_scalar": False,
            "type": "Float",
        }

        result = transformer.parse_input(row_dict, field, {})

        assert result is None

    def test_returns_falsy_non_none_values_correctly(self, transformer, mock_field_parser):
        """parse_field_input returning 0 must not be treated as a parse failure."""
        row_dict = {"count": 0}
        field = {
            "name": "count",
            "is_id": False,
            "is_required": False,
            "is_list": False,
            "is_scalar": False,
            "type": "Int",
        }
        mock_field_parser.parse_field_input.return_value = 0

        result = transformer.parse_input(row_dict, field, {})

        assert result == 0

    def test_returns_false_boolean_correctly(self, transformer, mock_field_parser):
        row_dict = {"pregnant": "N"}
        field = {
            "name": "pregnant",
            "is_id": False,
            "is_required": False,
            "is_list": False,
            "is_scalar": False,
            "type": "Boolean",
        }
        mock_field_parser.parse_field_input.side_effect = None
        mock_field_parser.parse_field_input.return_value = False

        result = transformer.parse_input(row_dict, field, {})

        assert result is False

    def test_calls_build_custom_type_for_custom_type_field(self, transformer, mock_field_parser):
        """is_custom_type field is handled by build_custom_type_from_columns, not parse_field_input."""
        row_dict = {"length": "80.5"}
        custom_type_fields = [{"name": "length", "type": "Float", "is_required": False}]
        field = {
            "name": "individualGroups",
            "is_id": False,
            "is_required": False,
            "is_list": True,
            "is_scalar": False,
            "is_custom_type": True,
            "type": "IndividualGroup",
            "custom_type_fields": custom_type_fields,
        }
        mock_field_parser.build_custom_type_from_columns.return_value = [{"length": 80.5}]

        result = transformer.parse_input(row_dict, field, {})

        assert result == [{"length": 80.5}]

    def test_passes_pd_series_to_build_custom_type(self, transformer, mock_field_parser):
        """build_custom_type_from_columns must receive a pd.Series, not a dict."""
        row_dict = {"length": "80.5"}
        custom_type_fields = [{"name": "length", "type": "Float", "is_required": False}]
        field = {
            "name": "individualGroups",
            "is_id": False,
            "is_required": False,
            "is_list": True,
            "is_scalar": False,
            "is_custom_type": True,
            "type": "IndividualGroup",
            "custom_type_fields": custom_type_fields,
        }
        mock_field_parser.build_custom_type_from_columns.return_value = [{"length": 80.5}]

        transformer.parse_input(row_dict, field, {})

        call_args = mock_field_parser.build_custom_type_from_columns.call_args
        assert isinstance(call_args[0][0], pd.Series)

    def test_custom_type_returns_none_when_all_sub_columns_absent(self, transformer, mock_field_parser):
        """When all sub-columns are absent, build_custom_type_from_columns returns None."""
        row_dict = {}  # no individualGroups sub-columns present
        field = {
            "name": "individualGroups",
            "is_id": False,
            "is_required": False,
            "is_list": True,
            "is_scalar": False,
            "is_custom_type": True,
            "type": "IndividualGroup",
            "custom_type_fields": [],
        }
        mock_field_parser.build_custom_type_from_columns.return_value = None

        result = transformer.parse_input(row_dict, field, {})

        assert result is None

    def test_custom_type_error_propagates_from_build_custom_type(self, transformer, mock_field_parser):
        """ValueError from build_custom_type_from_columns propagates out of parse_input."""
        row_dict = {"length": "bad"}
        field = {
            "name": "individualGroups",
            "is_id": False,
            "is_required": False,
            "is_list": True,
            "is_scalar": False,
            "is_custom_type": True,
            "type": "IndividualGroup",
            "custom_type_fields": [],
        }
        mock_field_parser.build_custom_type_from_columns.side_effect = ValueError(
            "'length' could not be parsed as Float (value: 'bad')"
        )

        with pytest.raises(ValueError, match="'length'"):
            transformer.parse_input(row_dict, field, {})

    def test_custom_type_does_not_require_field_name_in_row_dict(self, transformer, mock_field_parser):
        """Custom type fields span multiple columns — the field name itself is never a row key."""
        # row_dict has sub-columns but NOT "individualGroups" as a key
        row_dict = {"length": "80.5", "stage": "ADULT"}
        field = {
            "name": "individualGroups",
            "is_id": False,
            "is_required": False,
            "is_list": True,
            "is_scalar": False,
            "is_custom_type": True,
            "type": "IndividualGroup",
            "custom_type_fields": [],
        }
        mock_field_parser.build_custom_type_from_columns.return_value = [{"length": 80.5, "stage": "ADULT"}]

        result = transformer.parse_input(row_dict, field, {})

        assert result == [{"length": 80.5, "stage": "ADULT"}]


class TestResolveForeignKey:
    """Test _resolve_foreign_key static method"""

    def test_resolves_fk_with_explicit_related_model(self, transformer):
        field = {
            "name": "authorId",
            "is_id": True,
            "is_required": True,
            "related_model": "Author",
        }
        fk_cache = {"Author": {"lookup": {"John Doe": "author-123"}}}

        result = transformer._resolve_foreign_key(field, "John Doe", fk_cache)

        assert result == "author-123"

    def test_infers_related_model_from_field_name(self, transformer):
        field = {"name": "authorId", "is_id": True, "is_required": True}
        fk_cache = {"Author": {"lookup": {"John Doe": "author-123"}}}

        result = transformer._resolve_foreign_key(field, "John Doe", fk_cache)

        assert result == "author-123"

    def test_raises_error_for_missing_optional_fk(self, transformer):
        field = {
            "name": "authorId",
            "is_id": True,
            "is_required": False,
            "related_model": "Author",
        }
        fk_cache = {"Author": {"lookup": {"Jane Doe": "author-456"}}}

        with pytest.raises(ValueError, match="'author': 'John Doe' does not exist"):
            transformer._resolve_foreign_key(field, "John Doe", fk_cache)

    def test_fk_not_found_attaches_ranked_closest_existing(self, transformer):
        field = {"name": "siteId", "is_id": True, "is_required": True, "related_model": "Site"}
        fk_cache = {"Site": {"lookup": {"Qiryat Hayyim Beach": "site-1", "Tel Aviv Port": "site-2"}}}

        with pytest.raises(FieldParseError) as exc:
            transformer._resolve_foreign_key(field, "Qiryat Hayyim Beac", fk_cache)

        candidates = exc.value.closest_existing
        assert candidates[0]["name"] == "Qiryat Hayyim Beach"
        assert candidates[0]["id"] == "site-1"
        assert 0.0 <= candidates[0]["score"] <= 1.0

    def test_fk_not_found_candidates_empty_when_nothing_similar(self, transformer):
        field = {"name": "siteId", "is_id": True, "is_required": True, "related_model": "Site"}
        fk_cache = {"Site": {"lookup": {"Qiryat Hayyim Beach": "site-1"}}}

        with pytest.raises(FieldParseError) as exc:
            transformer._resolve_foreign_key(field, "zzzzzzzzz", fk_cache)

        assert exc.value.closest_existing == []

    def test_raises_error_for_missing_required_fk(self, transformer):
        field = {
            "name": "authorId",
            "is_id": True,
            "is_required": True,
            "related_model": "Author",
        }
        fk_cache = {"Author": {"lookup": {"Jane Doe": "author-456"}}}

        with pytest.raises(ValueError, match="'author': 'John Doe' does not exist"):
            transformer._resolve_foreign_key(field, "John Doe", fk_cache)

    def test_raises_error_for_missing_cache_optional_field(self, transformer):
        field = {
            "name": "authorId",
            "is_id": True,
            "is_required": False,
            "related_model": "Author",
        }
        fk_cache = {}

        with pytest.raises(ValueError, match="No pre-fetched data for 'author'"):
            transformer._resolve_foreign_key(field, "John Doe", fk_cache)

    def test_raises_error_for_missing_cache_required_field(self, transformer):
        field = {
            "name": "authorId",
            "is_id": True,
            "is_required": True,
            "related_model": "Author",
        }
        fk_cache = {}

        with pytest.raises(ValueError, match="No pre-fetched data for 'author'"):
            transformer._resolve_foreign_key(field, "John Doe", fk_cache)

    def test_converts_value_to_string_for_lookup(self, transformer):
        field = {
            "name": "categoryId",
            "is_id": True,
            "is_required": True,
            "related_model": "Category",
        }
        fk_cache = {"Category": {"lookup": {"123": "cat-abc"}}}

        result = transformer._resolve_foreign_key(field, 123, fk_cache)

        assert result == "cat-abc"


class TestToCamelCase:
    """Test to_camel_case static method"""

    def test_converts_snake_case(self, transformer):
        assert transformer.to_camel_case("first_name") == "firstName"
        assert transformer.to_camel_case("last_name") == "lastName"

    def test_converts_kebab_case(self, transformer):
        assert transformer.to_camel_case("first-name") == "firstName"
        assert transformer.to_camel_case("last-name") == "lastName"

    def test_converts_space_separated(self, transformer):
        assert transformer.to_camel_case("first name") == "firstName"
        assert transformer.to_camel_case("last name") == "lastName"

    def test_converts_pascal_case(self, transformer):
        assert transformer.to_camel_case("FirstName") == "firstName"
        assert transformer.to_camel_case("LastName") == "lastName"

    def test_handles_mixed_separators(self, transformer):
        assert transformer.to_camel_case("first_name-value") == "firstNameValue"
        assert transformer.to_camel_case("user ID_number") == "userIDNumber"

    def test_preserves_already_camel_case(self, transformer):
        assert transformer.to_camel_case("firstName") == "firstName"
        assert transformer.to_camel_case("lastName") == "lastName"

    def test_handles_single_word(self, transformer):
        assert transformer.to_camel_case("name") == "name"
        assert transformer.to_camel_case("age") == "age"

    def test_handles_empty_string(self, transformer):
        result = transformer.to_camel_case("")
        assert result == ""

    def test_handles_consecutive_separators(self, transformer):
        assert transformer.to_camel_case("first__name") == "firstName"
        assert transformer.to_camel_case("last--name") == "lastName"


class TestDefaultFkValues:
    """Test default_fk_values fallback for missing required FK fields."""

    def _fk_field(self, name="reporterId", related_model="Reporter"):
        return {
            "name": name,
            "is_id": True,
            "is_required": True,
            "related_model": related_model,
            "is_list": False,
            "is_scalar": False,
            "is_custom_type": False,
        }

    def test_uses_default_fk_id_when_fk_field_is_missing(self, mock_field_parser):
        transformer = DataTransformer(
            field_parser=mock_field_parser,
            default_fk_values={"Reporter": "default-reporter-id"},
        )
        result = transformer.parse_input({}, self._fk_field(), {})
        assert result == "default-reporter-id"

    def test_uses_default_fk_id_when_fk_field_is_nan(self, mock_field_parser):
        transformer = DataTransformer(
            field_parser=mock_field_parser,
            default_fk_values={"Reporter": "default-reporter-id"},
        )
        result = transformer.parse_input({"reporter": float("nan")}, self._fk_field(), {})
        assert result == "default-reporter-id"

    def test_raises_when_fk_missing_and_model_not_in_defaults(self, mock_field_parser):
        transformer = DataTransformer(
            field_parser=mock_field_parser,
            default_fk_values={"Photographer": "photographer-id"},
        )
        with pytest.raises(ValueError, match="Required field 'reporter' is missing"):
            transformer.parse_input({}, self._fk_field(), {})

    def test_raises_when_fk_missing_and_no_defaults_configured(self, mock_field_parser):
        transformer = DataTransformer(field_parser=mock_field_parser)
        with pytest.raises(ValueError, match="Required field 'reporter' is missing"):
            transformer.parse_input({}, self._fk_field(), {})

    def test_infers_related_model_from_field_name_when_no_related_model_key(self, mock_field_parser):
        field = {
            "name": "photographerId",
            "is_id": True,
            "is_required": True,
            "is_list": False,
            "is_scalar": False,
            "is_custom_type": False,
        }
        transformer = DataTransformer(
            field_parser=mock_field_parser,
            default_fk_values={"Photographer": "default-photographer-id"},
        )
        result = transformer.parse_input({}, field, {})
        assert result == "default-photographer-id"

    def test_normal_fk_lookup_still_works_when_value_is_present(self, mock_field_parser):
        transformer = DataTransformer(
            field_parser=mock_field_parser,
            default_fk_values={"Reporter": "default-reporter-id"},
        )
        mock_field_parser.clean_input.return_value = "Jane"
        fk_cache = {"Reporter": {"lookup": {"Jane": "real-reporter-id"}}}
        result = transformer.parse_input({"reporter": "Jane"}, self._fk_field(), fk_cache)
        assert result == "real-reporter-id"


class TestFillUnknown:
    """Test fill_unknown fallback for missing required non-FK fields."""

    def _field(self, name, field_type, *, is_enum=False):
        return {
            "name": name,
            "is_id": False,
            "is_required": True,
            "is_list": False,
            "is_scalar": True,
            "is_custom_type": False,
            "is_enum": is_enum,
            "type": field_type,
        }

    def test_string_field_returns_unknown(self, mock_field_parser):
        transformer = DataTransformer(field_parser=mock_field_parser, fill_unknown=True)
        result = transformer.parse_input({}, self._field("title", "String"), {})
        assert result == "UNKNOWN"

    def test_int_field_returns_zero(self, mock_field_parser):
        transformer = DataTransformer(field_parser=mock_field_parser, fill_unknown=True)
        result = transformer.parse_input({}, self._field("count", "Int"), {})
        assert result == 0

    def test_float_field_returns_zero(self, mock_field_parser):
        transformer = DataTransformer(field_parser=mock_field_parser, fill_unknown=True)
        result = transformer.parse_input({}, self._field("depth", "Float"), {})
        assert result == 0.0

    def test_boolean_field_returns_false(self, mock_field_parser):
        transformer = DataTransformer(field_parser=mock_field_parser, fill_unknown=True)
        result = transformer.parse_input({}, self._field("active", "Boolean"), {})
        assert result is False

    def test_aws_date_field_returns_epoch(self, mock_field_parser):
        transformer = DataTransformer(field_parser=mock_field_parser, fill_unknown=True)
        result = transformer.parse_input({}, self._field("date", "AWSDate"), {})
        assert result == "1970-01-01"

    def test_aws_datetime_field_returns_epoch(self, mock_field_parser):
        transformer = DataTransformer(field_parser=mock_field_parser, fill_unknown=True)
        result = transformer.parse_input({}, self._field("createdAt", "AWSDateTime"), {})
        assert result == "1970-01-01T00:00:00.000Z"

    def test_enum_field_returns_unknown(self, mock_field_parser):
        transformer = DataTransformer(field_parser=mock_field_parser, fill_unknown=True)
        result = transformer.parse_input({}, self._field("status", "Status", is_enum=True), {})
        assert result == "UNKNOWN"

    def test_raises_when_fill_unknown_is_false(self, transformer):
        with pytest.raises(ValueError, match="Required field 'title' is missing"):
            transformer.parse_input({}, self._field("title", "String"), {})

    def test_fk_field_still_raises_even_when_fill_unknown_is_true(self, mock_field_parser):
        transformer = DataTransformer(field_parser=mock_field_parser, fill_unknown=True)
        fk_field = {
            "name": "reporterId",
            "is_id": True,
            "is_required": True,
            "related_model": "Reporter",
            "is_list": False,
            "is_scalar": False,
            "is_custom_type": False,
        }
        with pytest.raises(ValueError, match="Required field 'reporter' is missing"):
            transformer.parse_input({}, fk_field, {})

    def test_custom_type_required_field_filled_when_fill_unknown_true(self):
        from amplify_excel_migrator.schema import FieldParser

        transformer = DataTransformer(field_parser=FieldParser(), fill_unknown=True)
        field = {
            "name": "groups",
            "is_id": False,
            "is_required": True,
            "is_list": True,
            "is_scalar": False,
            "is_custom_type": True,
            "type": "IndividualGroup",
            "custom_type_fields": [
                {"name": "count", "type": "Int", "is_required": True, "is_enum": False, "is_scalar": True},
                {"name": "note", "type": "String", "is_required": False, "is_enum": False, "is_scalar": True},
            ],
        }
        # row has no 'count' column — fill_unknown should substitute 0
        result = transformer.parse_input({}, field, {})
        assert result == [{"count": 0}]

    def test_custom_type_required_field_raises_when_fill_unknown_false(self):
        from amplify_excel_migrator.schema import FieldParser

        transformer = DataTransformer(field_parser=FieldParser(), fill_unknown=False)
        field = {
            "name": "groups",
            "is_id": False,
            "is_required": True,
            "is_list": True,
            "is_scalar": False,
            "is_custom_type": True,
            "type": "IndividualGroup",
            "custom_type_fields": [
                {"name": "count", "type": "Int", "is_required": True, "is_enum": False, "is_scalar": True},
            ],
        }
        with pytest.raises(ValueError, match="count"):
            transformer.parse_input({}, field, {})


class TestNumberRangesPerField:
    """A top-level field that totals a list of custom-type groups sums its dash parts; other numbers average."""

    @staticmethod
    def _model():
        def scalar(name, type_):
            return {
                "name": name,
                "type": type_,
                "is_id": False,
                "is_required": False,
                "is_list": False,
                "is_scalar": True,
                "is_enum": False,
                "is_custom_type": False,
            }

        group_fields = [
            {"name": "count", "type": "Int", "is_required": True, "is_enum": False, "is_scalar": True},
            {"name": "width", "type": "Float", "is_required": False, "is_enum": False, "is_scalar": True},
        ]
        return {
            "fields": [
                scalar("count", "Int"),
                scalar("depth", "Float"),
                scalar("distance", "Int"),
                {
                    "name": "individualGroups",
                    "type": "IndividualGroup",
                    "is_id": False,
                    "is_required": False,
                    "is_list": True,
                    "is_scalar": False,
                    "is_enum": False,
                    "is_custom_type": True,
                    "custom_type_fields": group_fields,
                },
            ]
        }

    def test_sums_the_group_total_and_averages_other_numbers(self):
        transformer = DataTransformer(field_parser=FieldParser())
        row = {"count": "3-2", "depth": "12-25", "distance": "50-150", "width": "40-60"}

        record = transformer.transform_row_to_record(row, self._model(), {})

        assert record["count"] == 5
        assert record["depth"] == 18.5
        assert record["distance"] == 100
        assert record["individualGroups"] == [{"count": 3, "width": 40.0}, {"count": 2, "width": 60.0}]

    def test_averages_every_number_when_the_model_has_no_custom_type_list(self):
        transformer = DataTransformer(field_parser=FieldParser())
        model = self._model()
        model["fields"] = [f for f in model["fields"] if not f["is_custom_type"]]

        record = transformer.transform_row_to_record({"count": "3-2", "depth": "12-25"}, model, {})

        assert record["count"] == 3
        assert record["depth"] == 18.5

    def test_divides_the_count_between_the_groups_a_size_range_creates(self):
        transformer = DataTransformer(field_parser=FieldParser())

        record = transformer.transform_row_to_record({"count": 3, "width": "40-60"}, self._model(), {})

        assert record["count"] == 3
        assert record["individualGroups"] == [{"count": 2, "width": 40.0}, {"count": 1, "width": 60.0}]

    def test_one_group_with_the_mean_size_when_fewer_animals_than_groups(self):
        transformer = DataTransformer(field_parser=FieldParser())

        record = transformer.transform_row_to_record({"count": 1, "width": "50-100"}, self._model(), {})

        assert record["count"] == 1
        assert record["individualGroups"] == [{"count": 1, "width": 75.0}]

    def test_copies_a_group_number_that_has_no_top_level_field(self):
        transformer = DataTransformer(field_parser=FieldParser())
        model = self._model()
        model["fields"][-1]["custom_type_fields"].append(
            {"name": "tagged", "type": "Int", "is_required": False, "is_enum": False, "is_scalar": True}
        )

        record = transformer.transform_row_to_record({"count": 3, "tagged": 2, "width": "40-60"}, model, {})

        assert record["individualGroups"] == [
            {"count": 2, "tagged": 2, "width": 40.0},
            {"count": 1, "tagged": 2, "width": 60.0},
        ]


from amplify_excel_migrator.data.transformer import RowParseError


def _sub(name, type_, **kw):
    return {
        "name": name,
        "type": type_,
        "is_required": False,
        "is_list": False,
        "is_scalar": True,
        "is_id": False,
        "is_enum": False,
        "is_custom_type": False,
        "inline_enum_values": [],
        **kw,
    }


IG = {
    "name": "individualGroups",
    "type": "IndividualGroup",
    "is_custom_type": True,
    "is_list": True,
    "is_required": False,
    "is_id": False,
    "is_scalar": False,
    "is_enum": False,
    "custom_type_fields": [
        _sub("width", "Float"),
        _sub(
            "condition",
            "IndividualGroupCondition",
            is_enum=True,
            is_scalar=False,
            inline_enum_values=["ALIVE_AND_FREE", "FOUND_DEAD"],
        ),
    ],
}


class TestStructuredValueErrors:
    def _errors(self, row, fields=(IG,)):
        with pytest.raises(RowParseError) as exc:
            DataTransformer(FieldParser()).transform_row_to_record(row, {"fields": list(fields)}, {})
        return exc.value.field_errors

    def test_bad_sub_field_is_reported_under_its_dotted_name(self):
        [fe] = self._errors({"width": "25/40", "condition": "ALIVE_AND_FREE"})
        assert (fe.column, fe.value, fe.kind) == ("individualGroups.width", "25/40", "parse")

    def test_dash_split_cell_is_reported_whole(self):
        [fe] = self._errors({"condition": "ALIVE_AND_FREE-Alive"})
        assert (fe.column, fe.value) == ("individualGroups.condition", "ALIVE_AND_FREE-Alive")

    def test_each_bad_sub_field_gets_its_own_error(self):
        errors = self._errors({"width": "25/40", "condition": "Alive"})
        assert {(e.column, e.value) for e in errors} == {
            ("individualGroups.width", "25/40"),
            ("individualGroups.condition", "Alive"),
        }

    def test_other_custom_type_errors_stay_unstructured(self):
        [fe] = self._errors({"individualGroups": "one cell"})
        assert (fe.column, fe.value, fe.kind) == ("individualGroups", None, "other")

    def test_bad_url_in_a_list_field_fails_the_row_with_the_whole_cell(self):
        urls = _sub("mediaUrlLinks", "AWSURL", is_list=True)
        [fe] = self._errors({"mediaUrlLinks": "https://a.com/x; Whatsapp"}, fields=(urls,))
        assert (fe.column, fe.value, fe.kind) == ("mediaUrlLinks", "https://a.com/x; Whatsapp", "parse")

    def test_enum_parse_message_lists_allowed_values(self):
        cond = _sub(
            "condition",
            "IndividualGroupCondition",
            is_enum=True,
            is_scalar=False,
            inline_enum_values=["ALIVE_AND_FREE", "FOUND_DEAD"],
        )
        [fe] = self._errors({"condition": "Alive"}, fields=(cond,))
        assert fe.kind == "parse" and "ALIVE_AND_FREE" in fe.message and "'Alive'" in fe.message


FK_FIELD = {"name": "photographerId", "is_id": True, "related_model": "Photographer"}


def _fk_cache(*names):
    return {"Photographer": {"lookup": {name: f"id-{i}" for i, name in enumerate(names)}}}


@pytest.mark.parametrize(
    "names, cell, expected_id, linked_to",
    [
        (["meron Segev"], "meron Segev", "id-0", None),
        (["meron Segev"], "Meron Segev", "id-0", "meron Segev"),
        (["Meron Segev"], "meron   segev", "id-0", "Meron Segev"),
        (["‏Meron Segev"], "meron segev", "id-0", "‏Meron Segev"),
        (["Meron Segev", "meron Segev"], "meron Segev", "id-1", None),
        (["Meron Segev"], "Meron\xa0Segev", "id-0", "Meron Segev"),
        (["Meron Segev"], "meron\t\nsegev", "id-0", "Meron Segev"),
    ],
)
def test_fk_matching(names, cell, expected_id, linked_to):
    links = []
    assert DataTransformer._resolve_foreign_key(FK_FIELD, cell, _fk_cache(*names), links) == expected_id
    assert links == ([] if linked_to is None else [("photographer", cell, linked_to)])


@pytest.mark.parametrize(
    "names, cell",
    [
        (["Meron Segev", "meron Segev"], "MERON SEGEV"),
        (["Meron Segev"], "MeronSegev"),
        (["Meron Segev"], "Dana Levi"),
        (["‏"], ""),
        (["‏"], "   "),
    ],
)
def test_fk_not_matched(names, cell):
    links = []
    with pytest.raises(FieldParseError) as error:
        DataTransformer._resolve_foreign_key(FK_FIELD, cell, _fk_cache(*names), links)
    assert error.value.kind == "fk_not_found"
    assert links == []


@pytest.mark.parametrize(
    "cell, expected",
    [
        ("Ran Golan , Naama Alon", ["Ran Golan", "Naama Alon"]),
        ("Andrey Aronov+Alex IFeerdive", ["Andrey Aronov", "Alex IFeerdive"]),
        ("A & B; C / D", ["A", "B", "C", "D"]),
        ("A\nB\r\nC", ["A", "B", "C"]),
        ("A and B", ["A", "B"]),
        ("A AND B", ["A", "B"]),
        ("Sandy Anderson", ["Sandy Anderson"]),
        ("A,A", ["A"]),
        ("A, ,B,", ["A", "B"]),
        ("Solo", ["Solo"]),
        ("", []),
        (None, []),
        (float("nan"), []),
        (12, ["12"]),
    ],
)
def test_split_names(cell, expected):
    assert split_names(cell) == expected


def _people(*names):
    return {"Photographer": {"lookup": {name: f"id-{name}" for name in names}}}


def _candidates(cell, *names):
    with pytest.raises(FieldParseError) as error:
        DataTransformer._resolve_foreign_key(FK_FIELD, cell, _people(*names))
    return error.value.closest_existing


def test_each_matching_person_in_a_cell_is_a_candidate():
    candidates = _candidates("Ran Golan , Naama Alon", "Naama Alon", "Ran Golan", "Dana Levi")

    assert candidates[:2] == [
        {"name": "Ran Golan", "id": "id-Ran Golan", "score": 1.0, "part": True},
        {"name": "Naama Alon", "id": "id-Naama Alon", "score": 1.0, "part": True},
    ]


def test_part_matching_ignores_case_and_spacing():
    candidates = _candidates("ran   golan + Someone Else", "Ran Golan")

    assert candidates[0] == {"name": "Ran Golan", "id": "id-Ran Golan", "score": 1.0, "part": True}


def test_a_person_is_listed_once_even_when_it_is_also_a_similar_name_or_named_twice():
    candidates = _candidates("Ran Golan, ran golan", "Ran Golan", "Ran Golen")

    assert [c["name"] for c in candidates].count("Ran Golan") == 1
    assert "part" not in next(c for c in candidates if c["name"] == "Ran Golen")


def test_cell_with_separator_but_no_matching_part_has_no_part_candidates():
    candidates = _candidates("Dr. Smith, Jr", "Dror Gilat", "Dr Smith")

    assert not any("part" in c for c in candidates)


def test_people_run_together_without_a_separator_are_found_by_their_words():
    candidates = _candidates("Chen Zur Omer Asiscovitch", "Chen Zur", "Omer Asiscovitch", "Alon Rabinovich")

    assert candidates[:2] == [
        {"name": "Chen Zur", "id": "id-Chen Zur", "score": 1.0, "part": True},
        {"name": "Omer Asiscovitch", "id": "id-Omer Asiscovitch", "score": 1.0, "part": True},
    ]


def test_a_run_together_cell_offers_the_one_person_it_names_first():
    candidates = _candidates("Chen Zur Omer Asiscovitch", "Chen Zur", "Alon Rabinovich")

    assert candidates[0] == {"name": "Chen Zur", "id": "id-Chen Zur", "score": 1.0, "part": True}


def test_a_longer_record_name_wins_over_the_shorter_one_inside_it():
    candidates = _candidates("Carmit Shatzman David Inbal Alterman", "Carmit Shatzman David", "Carmit Shatzman")

    assert [c["name"] for c in candidates if c.get("part")] == ["Carmit Shatzman David"]


def test_a_short_cell_is_not_searched_for_names_inside_it():
    candidates = _candidates("Yael Lavi Efrat", "Yael Lavi", "Yael Avivi Bar")

    assert not any("part" in c for c in candidates)


def test_single_name_cell_has_no_part_candidates():
    candidates = _candidates("Ran Golen", "Ran Golan")

    assert candidates and not any("part" in c for c in candidates)


def test_record_names_are_normalized_once_per_lookup(monkeypatch):
    calls = []
    original = transformer_module.normalize_name

    def counting(value):
        calls.append(value)
        return original(value)

    monkeypatch.setattr(transformer_module, "normalize_name", counting)
    cache = _fk_cache("Meron Segev", "Dana Levi", "Dror Gilat")

    for _ in range(10):
        DataTransformer._resolve_foreign_key(FK_FIELD, "meron segev", cache)

    assert len(calls) == 13


def test_links_count_only_rows_that_became_records():
    df = pd.DataFrame({"photographer": ["meron segev"] * 3, "count": [1, 2, None]})
    scalar = {"is_list": False, "is_scalar": True, "is_required": True, "is_enum": False}
    parsed_model = {
        "fields": [
            {**scalar, **FK_FIELD, "type": "ID"},
            {**scalar, "name": "count", "type": "Int", "is_id": False},
        ]
    }
    fk_links = Counter()

    records, _, failed = DataTransformer(FieldParser()).transform_rows_to_records(
        df, parsed_model, "count", _fk_cache("Meron Segev"), fk_links=fk_links
    )

    assert (len(records), len(failed)) == (2, 1)
    assert fk_links == Counter({("photographer", "meron segev", "Meron Segev"): 2})


class TestGroupsCell:
    CELL = '[{"count": 3, "width": 50, "sex": "BOTH"}, {"count": 1, "width": 30}]'
    GROUPS = [{"count": 3, "width": 50.0, "sex": "BOTH"}, {"count": 1, "width": 30.0}]
    SUB_FIELDS = [
        _sub("count", "Int", is_required=True),
        _sub("width", "Float"),
        _sub("sex", "Sex", is_enum=True, is_scalar=False, inline_enum_values=["MALE", "FEMALE", "BOTH"]),
    ]

    def _model(self, **groups):
        return {"fields": [_sub("count", "Int"), {**IG, "custom_type_fields": self.SUB_FIELDS, **groups}]}

    def _record(self, row, fill_unknown=False, **groups):
        transformer = DataTransformer(FieldParser(), fill_unknown=fill_unknown)
        return transformer.transform_row_to_record(row, self._model(**groups), {})

    def _error(self, row, **groups):
        with pytest.raises(RowParseError) as exc:
            self._record(row, **groups)
        [error] = exc.value.field_errors
        assert (error.column, error.value, error.kind) == ("individualGroups", None, "other")
        return error.message

    def test_groups_come_from_the_cell_and_the_other_columns_are_ignored(self):
        record = self._record({"count": 6, "width": "3 ברוחב 50 ו-1 ברוחב 30", "individualGroups": self.CELL})
        assert record["count"] == 6
        assert record["individualGroups"] == self.GROUPS

    def test_a_range_inside_a_group_is_its_midpoint(self):
        record = self._record({"count": 3, "individualGroups": '[{"count": 3, "width": "80-90"}]'})
        assert record["individualGroups"] == [{"count": 3, "width": 85.0}]

    def test_the_cell_wins_over_dotted_columns(self):
        row = {"count": 4, "individualGroups.width": "99", "individualGroups": self.CELL}
        assert self._record(row)["individualGroups"] == self.GROUPS

    @pytest.mark.parametrize("blank", [None, float("nan")])
    def test_a_blank_cell_leaves_the_row_as_it_is(self, blank):
        record = self._record({"count": 2, "width": "40-60", "individualGroups": blank})
        assert record["individualGroups"] == [{"count": 1, "width": 40.0}, {"count": 1, "width": 60.0}]

    @pytest.mark.parametrize(
        "text",
        ["one cell", "[]", "[1, 2]", '[{"count": 3}, 4]', '{"count": 3}', '[{"count": 3}', "[{'count': 3}]"],
    )
    def test_other_text_keeps_todays_error(self, text):
        assert "can't be imported as one cell" in self._error({"count": 3, "individualGroups": text})

    @pytest.mark.parametrize(
        "text, expected",
        [
            ('[{"count": 1, "wdth": 3}]', "unknown field 'wdth'"),
            ('[{"count": 1, "width": "x"}]', "'width'"),
            ('[{"count": 1, "width": "nan"}]', "'width'"),
            ('[{"count": 1, "width": 1e999}]', "'width'"),
            ('[{"count": 1, "width": true}]', "'width'"),
            ('[{"width": 3}]', "required field 'count' is missing"),
            ('[{"count": 2.5}]', "whole number"),
            ('[{"count": 1e999}]', "'count'"),
            ('[{"count": 1}, {}]', "group 2: has no values"),
            ('[{"count": 1}, {"count": null, "width": " "}]', "group 2: has no values"),
            ('[{"count": 1, "width": [1, 2]}]', "'width'"),
            ('[{"count": 1, "width": {"a": 1}}]', "'width'"),
        ],
    )
    def test_a_bad_group_fails_the_row(self, text, expected):
        assert expected in self._error({"count": 3, "individualGroups": text})

    def test_every_bad_group_is_named(self):
        message = self._error({"individualGroups": '[{"count": "x"}, {"count": 1, "width": "y"}]'})
        assert "group 1" in message and "group 2" in message

    def test_null_values_are_blank(self):
        record = self._record({"individualGroups": '[{"count": 1, "width": null, "sex": ""}]'})
        assert record["individualGroups"] == [{"count": 1}]

    def test_fill_unknown_fills_a_missing_required_value(self):
        record = self._record({"individualGroups": '[{"width": 3}]'}, fill_unknown=True)
        assert record["individualGroups"] == [{"count": 0, "width": 3.0}]

    def test_a_custom_type_that_is_not_a_list_does_not_take_the_cell(self):
        assert "can't be imported as one cell" in self._error({"individualGroups": self.CELL}, is_list=False)

    def test_groups_survive_an_excel_round_trip(self):
        buffer = BytesIO()
        frame = pd.DataFrame({"count": [4, 1], "width": ["3*50, 30", 70], "individualGroups": [self.CELL, None]})
        frame.to_excel(buffer, index=False)
        rows = pd.read_excel(buffer).to_dict("records")
        assert [self._record(row)["individualGroups"] for row in rows] == [
            self.GROUPS,
            [{"count": 1, "width": 70.0}],
        ]
