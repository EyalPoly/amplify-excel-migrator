"""Data transformation from Excel rows to Amplify records."""

import json
import logging
import re
from collections import Counter
from typing import Dict, Any, Optional, List, Set, Tuple

import pandas as pd

from amplify_excel_migrator.schema import FieldParser
from amplify_excel_migrator.schema.field_parser import CustomTypeParseError
from amplify_excel_migrator.migration.models import FieldError
from amplify_excel_migrator.data.similarity import closest

logger = logging.getLogger(__name__)


class FieldParseError(ValueError):
    def __init__(
        self,
        message: str,
        column: Optional[str],
        value: Any,
        kind: str,
        closest_existing: Optional[List[Dict[str, Any]]] = None,
    ):
        super().__init__(message)
        self.column = column
        self.value = value
        self.kind = kind
        self.closest_existing = closest_existing or []


class RowParseError(ValueError):
    def __init__(self, field_errors: List[FieldError]):
        self.field_errors = field_errors
        super().__init__(" | ".join(fe.message for fe in field_errors))


def normalize_name(value: Any) -> str:
    return " ".join(str(FieldParser.clean_input(value)).split()).casefold()


# A shorter cell is more likely one person's full name than two people written together.
_RUN_TOGETHER_MIN_WORDS = 4
_RUN_TOGETHER_LONGEST_NAME = 3
_NAME_SEPARATOR = re.compile(r"[,+&;/\r\n]|\s+and\s+", re.IGNORECASE)


def split_names(value: Any) -> List[str]:
    """The names a cell lists, in order and without repeats."""
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return []
    parts = (part.strip() for part in _NAME_SEPARATOR.split(str(value)))
    return list(dict.fromkeys(part for part in parts if part))


class DataTransformer:
    def __init__(
        self,
        field_parser: FieldParser,
        default_fk_values: Optional[Dict[str, str]] = None,
        fill_unknown: bool = False,
    ):
        self.field_parser = field_parser
        self.default_fk_values = default_fk_values or {}
        self.fill_unknown = fill_unknown

    def transform_rows_to_records(
        self,
        df: pd.DataFrame,
        parsed_model_structure: Dict[str, Any],
        primary_field: str,
        fk_lookup_cache: Dict[str, Dict[str, Any]],
        record_rows: Optional[List[Tuple[Dict, Dict]]] = None,
        fk_links: Optional[Counter] = None,
    ) -> Tuple[List[Dict], Dict[str, Dict], List[Dict]]:
        """
        `record_rows`, if given, collects each record with the row it came from.
        `fk_links`, if given, counts records per (column, cell value, differently spelled record name).
        """
        records = []
        row_dict_by_primary = {}
        failed_rows = []
        row_count = 0

        for row_dict in df.to_dict("records"):
            row_count += 1
            primary_field_value = row_dict.get(primary_field, f"Row {row_count}")

            try:
                links: List[Tuple[str, str, str]] = []
                record = self.transform_row_to_record(row_dict, parsed_model_structure, fk_lookup_cache, links)
                if record:
                    records.append(record)
                    if fk_links is not None:
                        fk_links.update(links)
                    if record_rows is not None:
                        record_rows.append((record, row_dict.copy()))
                    # Key by the parsed value (not the raw one) so upload-failure lookups,
                    # which report the parsed value, always find their original row.
                    row_dict_by_primary[str(record.get(primary_field, primary_field_value))] = row_dict.copy()
            except Exception as e:
                error_msg = str(e)
                if isinstance(e, RowParseError):
                    field_errors = e.field_errors
                else:
                    field_errors = [FieldError(column=None, value=None, kind="other", message=error_msg)]
                logger.error(f"Error transforming row {row_count} ({primary_field}={primary_field_value}): {error_msg}")
                failed_rows.append(
                    {
                        "primary_field": primary_field,
                        "primary_field_value": primary_field_value,
                        "error": f"Parsing error: {error_msg}",
                        "field_errors": field_errors,
                        "original_row": row_dict,
                    }
                )

        logger.info(f"Prepared {len(records)} records for upload")

        return records, row_dict_by_primary, failed_rows

    def transform_row_to_record(
        self,
        row_dict: Dict,
        parsed_model_structure: Dict[str, Any],
        fk_lookup_cache: Dict[str, Dict[str, Any]],
        links: Optional[List[Tuple[str, str, str]]] = None,
    ) -> Optional[Dict]:
        model_record = {}
        field_errors: List[FieldError] = []
        group_totals = self._group_total_fields(parsed_model_structure)

        for field in parsed_model_structure["fields"]:
            try:
                input_value = self.parse_input(row_dict, field, fk_lookup_cache, group_totals, links)
                if input_value is not None:
                    model_record[field["name"]] = input_value
            except FieldParseError as e:
                field_errors.append(
                    FieldError(
                        column=e.column, value=e.value, kind=e.kind, message=str(e), closest_existing=e.closest_existing
                    )
                )
            except CustomTypeParseError as e:
                field_errors.extend(
                    FieldError(
                        column=f"{field['name']}.{sub.sub_field}", value=sub.value, kind="parse", message=sub.message
                    )
                    for sub in e.errors
                )
            except ValueError as e:
                field_errors.append(FieldError(column=field["name"], value=None, kind="other", message=str(e)))

        if field_errors:
            raise RowParseError(field_errors)

        return model_record

    @staticmethod
    def _group_total_fields(parsed_model_structure: Dict[str, Any]) -> Set[str]:
        """
        Top-level fields that a custom-type list also has (e.g. `count` and `individualGroups.count`).
        The top-level value is the total of the groups, so a dash range in it is summed and a single value
        is divided between the groups a dash elsewhere creates; every other number range is averaged.
        """
        top_level_names = {field["name"] for field in parsed_model_structure["fields"]}
        return {
            sub_field["name"]
            for field in parsed_model_structure["fields"]
            if field.get("is_custom_type") and field.get("is_list")
            for sub_field in field.get("custom_type_fields", [])
            if sub_field["name"] in top_level_names
        }

    def parse_input(
        self,
        row_dict: Dict,
        field: Dict[str, Any],
        fk_lookup_cache: Dict[str, Dict[str, Any]],
        group_totals: Optional[Set[str]] = None,
        links: Optional[List[Tuple[str, str, str]]] = None,
    ) -> Any:
        field_name = field["name"][:-2] if field["is_id"] else field["name"]

        # Also accept the full field name with Id suffix (e.g. reporterId as well as reporter)
        if field["is_id"] and field_name not in row_dict and field["name"] in row_dict:
            field_name = field["name"]

        if field.get("is_custom_type"):
            custom_type_fields = field.get("custom_type_fields", [])
            groups = self._groups_in_cell(row_dict.get(field["name"])) if field.get("is_list") else None
            if groups is not None:
                return self.field_parser.build_custom_type_from_groups(
                    groups, custom_type_fields, field["type"], self.fill_unknown
                )
            columns = self._custom_type_columns(row_dict, field)
            if columns is None:
                return None
            return self.field_parser.build_custom_type_from_columns(
                pd.Series(columns),
                custom_type_fields,
                field["type"],
                self.fill_unknown,
                total_fields=(group_totals or set()) if field.get("is_list") else set(),
            )

        if field_name not in row_dict or pd.isna(row_dict[field_name]):
            if field["is_required"]:
                if field["is_id"] and self.default_fk_values:
                    related_model = self._get_related_model(field)
                    if related_model in self.default_fk_values:
                        return self.default_fk_values[related_model]
                elif self.fill_unknown and not field["is_id"]:
                    return self._default_for_field(field)
                raise FieldParseError(
                    f"Required field '{field_name}' is missing",
                    column=field_name,
                    value=None,
                    kind="missing_required",
                )
            return None

        value = self.field_parser.clean_input(row_dict[field_name])

        if field["is_id"]:
            return self._resolve_foreign_key(field, value, fk_lookup_cache, links)
        elif field["is_list"] and field["is_scalar"]:
            try:
                return self.field_parser.parse_scalar_array(field, field_name, row_dict[field_name])
            except ValueError as e:
                raise FieldParseError(str(e), column=field_name, value=row_dict[field_name], kind="parse") from e
        else:
            result = self.field_parser.parse_field_input(
                field, field_name, value, average_ranges=field_name not in (group_totals or set())
            )
            if result is None:
                raise FieldParseError(
                    f"'{field_name}' could not be parsed as {FieldParser.expected_format(field)} (value: '{value}')",
                    column=field_name,
                    value=value,
                    kind="parse",
                )
            return result

    @staticmethod
    def _groups_in_cell(cell: Any) -> Optional[List[Dict[str, Any]]]:
        """The groups a cell writes out as a JSON list of objects, None when it holds anything else."""
        if not isinstance(cell, str):
            return None
        try:
            groups = json.loads(cell)
        except ValueError:
            return None
        if not isinstance(groups, list) or not groups or not all(isinstance(group, dict) for group in groups):
            return None
        return groups

    @staticmethod
    def _custom_type_columns(row_dict: Dict, field: Dict[str, Any]) -> Optional[Dict]:
        """The columns a custom type is built from: `<field>.<name>` ones if present, else bare names."""
        name = field["name"]
        prefix = f"{name}."
        if name in row_dict and pd.notna(row_dict[name]):
            raise ValueError(f"Column '{name}' can't be imported as one cell; use '{prefix}<field>' columns")

        dotted = {key: value for key, value in row_dict.items() if str(key).startswith(prefix)}
        if not dotted:
            return row_dict

        known = {prefix + sub_field["name"] for sub_field in field.get("custom_type_fields", [])}
        unknown = sorted(set(dotted) - known)
        if unknown:
            raise ValueError(f"Unknown column(s) for {field['type']}: {', '.join(unknown)}")

        columns = {key[len(prefix) :]: value for key, value in dotted.items() if pd.notna(value)}
        # Entirely blank columns mean the row has no entry, unless the field is required.
        return columns if columns or field["is_required"] else None

    @staticmethod
    def _get_related_model(field: Dict[str, Any]) -> str:
        if "related_model" in field:
            return str(field["related_model"])
        temp = str(field["name"])[:-2]
        return temp[0].upper() + temp[1:]

    @staticmethod
    def _default_for_field(field: Dict[str, Any]) -> Any:
        field_type = field["type"]
        if field_type in ("Int", "Integer", "AWSTimestamp"):
            return 0
        if field_type == "Float":
            return 0.0
        if field_type == "Boolean":
            return False
        if field_type == "AWSDate":
            return "1970-01-01"
        if field_type == "AWSDateTime":
            return "1970-01-01T00:00:00.000Z"
        return "UNKNOWN"

    @staticmethod
    def _resolve_foreign_key(
        field: Dict[str, Any],
        value: Any,
        fk_lookup_cache: Dict[str, Dict[str, Any]],
        links: Optional[List[Tuple[str, str, str]]] = None,
    ) -> Optional[str]:
        related_model = DataTransformer._get_related_model(field)
        column_name = field["name"][:-2] if field["name"].endswith("Id") else field["name"]

        if related_model in fk_lookup_cache:
            lookup_dict: Dict[str, str] = fk_lookup_cache[related_model]["lookup"]
            record_id = lookup_dict.get(str(value))

            if not record_id:
                record_name = DataTransformer._differently_spelled_name(value, fk_lookup_cache[related_model])
                if record_name is not None:
                    record_id = lookup_dict[record_name]
                    if links is not None:
                        links.append((column_name, str(value), record_name))

            if record_id:
                return record_id
            else:
                named = DataTransformer._people_named_in(value, fk_lookup_cache[related_model])
                named_names = {person["name"] for person in named}
                candidates = named + [
                    {"name": name, "id": lookup_dict[name], "score": round(score, 2)}
                    for name, score in closest(value, lookup_dict.keys())
                    if name not in named_names
                ]
                raise FieldParseError(
                    f"'{column_name}': '{value}' does not exist",
                    column=column_name,
                    value=value,
                    kind="fk_not_found",
                    closest_existing=candidates,
                )
        else:
            raise ValueError(f"No pre-fetched data for '{column_name}'")

    @staticmethod
    def _people_named_in(value: Any, related: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The records a multi-person cell names, so a person can pick the one a single field should hold."""
        parts = split_names(value)
        if len(parts) == 1 and len(parts[0].split()) >= _RUN_TOGETHER_MIN_WORDS:
            names = DataTransformer._record_names_within(parts[0].split(), related)
        elif len(parts) >= 2:
            names = [DataTransformer._record_name(part, related) for part in parts]
        else:
            return []
        lookup = related["lookup"]
        return [
            {"name": name, "id": lookup[name], "score": 1.0, "part": True}
            for name in dict.fromkeys(name for name in names if name is not None)
        ]

    @staticmethod
    def _record_name(text: str, related: Dict[str, Any]) -> Optional[str]:
        return text if text in related["lookup"] else DataTransformer._differently_spelled_name(text, related)

    @staticmethod
    def _record_names_within(words: List[str], related: Dict[str, Any]) -> List[Optional[str]]:
        """Records named by runs of words, longest first, for people written side by side with no separator."""
        names: List[Optional[str]] = []
        start = 0
        while start < len(words):
            for size in range(min(_RUN_TOGETHER_LONGEST_NAME, len(words) - start), 1, -1):
                name = DataTransformer._record_name(" ".join(words[start : start + size]), related)
                if name is not None:
                    names.append(name)
                    start += size
                    break
            else:
                start += 1
        return names

    @staticmethod
    def _differently_spelled_name(value: Any, related: Dict[str, Any]) -> Optional[str]:
        """The only record name equal to `value` apart from case, spacing and invisible characters."""
        # Kept with the lookup so the record names are not normalized again for every missed cell.
        if "normalized" not in related:
            index: Dict[str, List[str]] = {}
            for name in related["lookup"]:
                index.setdefault(normalize_name(name), []).append(name)
            related["normalized"] = index

        key = normalize_name(value)
        names = related["normalized"].get(key, [])
        return names[0] if key and len(names) == 1 else None

    @staticmethod
    def to_camel_case(s: str) -> str:
        s_with_spaces = re.sub(r"(?<!^)(?=[A-Z])", " ", s)
        parts = re.split(r"[\s_\-]+", s_with_spaces.strip())
        return parts[0].lower() + "".join(word.capitalize() for word in parts[1:])
