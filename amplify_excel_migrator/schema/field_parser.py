from typing import Dict, Any, Collection, List, Optional, Tuple
import logging
import math
import pandas as pd
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, time

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

INT_TYPES = frozenset({"Int", "Integer"})
NUMBER_TYPES = INT_TYPES | {"Float"}
CHECKED_AWS_TYPES = frozenset({"AWSTime", "AWSURL", "AWSEmail"})

_AWS_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d(:[0-5]\d(\.\d{1,3})?)?(Z|[+-]\d{2}:\d{2})?$")
_AWS_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://\S+$")
_AWS_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass
class SubFieldError:
    sub_field: str
    value: Any
    message: str


class CustomTypeParseError(ValueError):
    def __init__(self, errors: List[SubFieldError]):
        self.errors = errors
        super().__init__(" | ".join(e.message for e in errors))


class FieldParser:
    """Parse GraphQL model fields from introspection results"""

    def __init__(self):
        self.scalar_types = {
            "String",
            "Int",
            "Float",
            "Boolean",
            "AWSDate",
            "AWSTime",
            "AWSDateTime",
            "AWSTimestamp",
            "AWSEmail",
            "AWSJSON",
            "AWSURL",
            "AWSPhone",
            "AWSIPAddress",
        }
        self.metadata_fields = {"id", "createdAt", "updatedAt", "owner"}

    def parse_model_structure(self, introspection_result: Dict) -> Dict[str, Any]:
        if not introspection_result:
            logger.error("Empty introspection result received", exc_info=True)
            raise ValueError("Introspection result cannot be empty - Invalid sheet name or model does not exist")

        if "data" in introspection_result and "__type" in introspection_result["data"]:
            type_data = introspection_result["data"]["__type"]
        else:
            type_data = introspection_result

        model_info = {
            "name": type_data.get("name"),
            "kind": type_data.get("kind"),
            "description": type_data.get("description"),
            "fields": [],
        }

        relationships = {}
        relationship_field_names = set()

        if type_data.get("fields"):
            all_field_names = {field.get("name") for field in type_data["fields"]}

            for field in type_data["fields"]:
                rel_info = self._extract_relationship_info(field)
                if rel_info:
                    relationships[rel_info["foreign_key"]] = rel_info["target_model"]
                    if rel_info["foreign_key"] in all_field_names:
                        relationship_field_names.add(field.get("name"))

            for field in type_data["fields"]:
                if field.get("name") in relationship_field_names:
                    continue

                parsed_field = self._parse_field(field)
                if parsed_field:
                    if parsed_field["name"] in relationships:
                        parsed_field["related_model"] = relationships[parsed_field["name"]]
                    model_info["fields"].append(parsed_field)

        return model_info

    def _extract_relationship_info(self, field: Dict) -> Dict[str, str] | None:
        base_type = self.get_base_type_name(field.get("type", {}))
        type_kind = self._get_type_kind(field.get("type", {}))
        field_name = field.get("name", "")

        if type_kind != "OBJECT" or "Connection" in base_type or field_name in self.metadata_fields:
            return None

        inferred_foreign_key = f"{field_name}Id"
        return {"target_model": base_type, "foreign_key": inferred_foreign_key}

    def _parse_field(self, field: Dict) -> Dict[str, Any]:
        base_type = self.get_base_type_name(field.get("type", {}))
        type_kind = self._get_type_kind(field.get("type", {}))

        if "Connection" in base_type or field.get("name") in self.metadata_fields or type_kind == "INTERFACE":
            return {}

        field_info = {
            "name": field.get("name"),
            "description": field.get("description"),
            "type": base_type,
            "is_required": self._is_required_field(field.get("type", {})),
            "is_list": self._is_list_type(field.get("type", {})),
            "is_scalar": base_type in self.scalar_types,
            "is_id": base_type == "ID",
            "is_enum": self._get_type_kind(field.get("type", {})) == "ENUM",
            "is_custom_type": type_kind == "OBJECT",
            "inline_enum_values": self._extract_inline_enum_values(field.get("type", {})),
        }

        return field_info

    def _extract_inline_enum_values(self, type_obj: Dict) -> List[str]:
        if not type_obj:
            return []
        enum_values = type_obj.get("enumValues")
        if enum_values:
            return [ev["name"] for ev in enum_values]
        if type_obj.get("ofType"):
            return self._extract_inline_enum_values(type_obj["ofType"])
        return []

    def get_base_type_name(self, type_obj: Dict) -> str:
        """
        Get the base type name, unwrapping NON_NULL and LIST wrappers
        """

        if not type_obj:
            return "Unknown"

        name = type_obj.get("name")
        if name:
            return str(name)

        if type_obj.get("ofType"):
            return self.get_base_type_name(type_obj["ofType"])

        return "Unknown"

    def _get_type_kind(self, type_obj: Dict) -> str:
        if not type_obj:
            return "UNKNOWN"

        if type_obj["kind"] in ["NON_NULL", "LIST"] and type_obj.get("ofType"):
            return self._get_type_kind(type_obj["ofType"])

        return str(type_obj.get("kind", "UNKNOWN"))

    @staticmethod
    def _is_required_field(type_obj: Dict) -> bool:
        return bool(type_obj and type_obj.get("kind") == "NON_NULL")

    def _is_list_type(self, type_obj: Dict) -> bool:
        if not type_obj:
            return False

        if type_obj["kind"] == "LIST":
            return True

        if type_obj.get("ofType"):
            return self._is_list_type(type_obj["ofType"])

        return False

    def build_custom_type_from_columns(
        self,
        row: pd.Series,
        custom_type_fields: list,
        custom_type_name: str,
        fill_unknown: bool = False,
        total_fields: Collection[str] = (),
    ) -> Optional[list]:
        """
        Build custom type objects from Excel columns; a dash in a column splits the row into groups.
        `total_fields` are whole-number fields whose single value covers all the groups, so it is divided
        between them rather than copied into each.
        """

        field_values, max_count = self._collect_custom_type_fields_values(row, custom_type_fields)
        if max_count > 1:
            max_count = self._divide_totals(
                row, custom_type_fields, custom_type_name, field_values, max_count, total_fields
            )

        custom_type_objects = self._build_custom_type_objects(
            row, custom_type_fields, custom_type_name, field_values, max_count, fill_unknown
        )

        return custom_type_objects if custom_type_objects else None

    @staticmethod
    def _collect_custom_type_fields_values(
        row: pd.Series, custom_type_fields: list
    ) -> tuple[Dict[str, List[Optional[str]]], int]:
        field_values: Dict[str, List[Optional[str]]] = {}
        max_count = 1

        for custom_field in custom_type_fields:
            custom_field_name = custom_field["name"]
            if custom_field_name in row.index and pd.notna(row[custom_field_name]):
                value = row[custom_field_name]

                if isinstance(value, str) and "-" in str(value):
                    parts: List[Optional[str]] = [p.strip() for p in str(value).split("-") if p.strip()]
                    if len(parts) > 1:
                        field_values[custom_field_name] = parts
                        max_count = max(max_count, len(parts))
                    else:
                        field_values[custom_field_name] = [None]
                else:
                    field_values[custom_field_name] = [value]
            else:
                field_values[custom_field_name] = [None]

        return field_values, max_count

    def _divide_totals(
        self,
        row: pd.Series,
        custom_type_fields: list,
        custom_type_name: str,
        field_values: Dict[str, list],
        group_count: int,
        total_fields: Collection[str],
    ) -> int:
        """
        Divides each single total between the groups, extras to the first ones (3 over 2 groups -> 2, 1).
        A total smaller than the group count can't give every group a member, so the groups are merged
        into one with mean values. Returns the resulting group count.
        """
        totals = {}
        for field in custom_type_fields:
            name = field["name"]
            if (
                name in total_fields
                and field["type"] in ("Int", "Integer")
                and len(field_values[name]) == 1
                and field_values[name][0] is not None
            ):
                try:
                    totals[name] = self.parse_group_value(field, field_values[name][0])
                except ValueError as e:
                    raise CustomTypeParseError([SubFieldError(name, row[name], str(e))]) from e
        if not totals:
            return group_count

        if min(totals.values()) < group_count:
            self._merge_groups(custom_type_fields, custom_type_name, field_values, totals)
            return 1

        for name, total in totals.items():
            share, extra = divmod(total, group_count)
            field_values[name] = [share + 1 if i < extra else share for i in range(group_count)]
        return group_count

    def _merge_groups(
        self,
        custom_type_fields: list,
        custom_type_name: str,
        field_values: Dict[str, list],
        totals: Dict[str, int],
    ) -> None:
        total_text = ", ".join(f"{name} {total}" for name, total in totals.items())
        ranges = {}
        for field in custom_type_fields:
            name = field["name"]
            parts = field_values[name]
            if len(parts) == 1:
                continue
            ranges[name] = "-".join(parts)
            if field["type"] in ("Int", "Integer", "Float"):
                field_values[name] = [self.parse_group_value(field, ranges[name], average_ranges=True)]
                continue
            distinct = {self.parse_group_value(field, part) for part in parts}
            if len(distinct) > 1:
                raise ValueError(
                    f"'{name}' differs between the {custom_type_name} groups ({ranges[name]}), "
                    f"but {total_text} is less than the number of groups"
                )
            field_values[name] = [distinct.pop()]

        logger.warning(
            f"{total_text} is less than the number of {custom_type_name} groups, "
            f"so they were merged into one with mean values ({', '.join(f'{n}: {r}' for n, r in ranges.items())})"
        )

    def parse_group_value(self, field: Dict[str, Any], value: Any, average_ranges: bool = False) -> Any:
        parsed_value = self.parse_field_input(field, field["name"], value, average_ranges=average_ranges)
        if parsed_value is None:
            raise ValueError(
                f"'{field['name']}' could not be parsed as {self.expected_format(field)} (value: '{value}')"
            )
        return parsed_value

    @staticmethod
    def is_blank(value: Any) -> bool:
        if isinstance(value, (list, dict)):
            return False
        return bool(pd.isna(value)) or (isinstance(value, str) and not value.strip())

    @staticmethod
    def dash_pieces(value: Any) -> List[str]:
        return [piece.strip() for piece in value.split("-") if piece.strip()] if isinstance(value, str) else []

    def read_group_value(self, field: Dict[str, Any], value: Any) -> Any:
        """One group's value, a range as its midpoint. Raises ValueError also where parse_group_value would let
        "nan" through, cut 2.5 animals down to 2, or read a date as the range Excel made it from."""
        name = field["name"]
        is_number = field["type"] in NUMBER_TYPES
        if isinstance(value, (list, dict)) or (is_number and isinstance(value, (bool, date))):
            raise ValueError(f"'{name}' must be a single {self.expected_format(field)} value (value: '{value}')")
        try:
            parsed = self.parse_group_value(field, self.clean_input(value), average_ranges=True)
            if isinstance(parsed, float) and not math.isfinite(parsed):
                raise ValueError(f"'{name}' must be a number (value: '{value}')")
            if field["type"] in INT_TYPES and len(self.dash_pieces(value)) < 2 and float(value) != parsed:
                raise ValueError(f"'{name}' must be a whole number (value: '{value}')")
        except OverflowError as e:
            raise ValueError(f"'{name}' must be a number (value: '{value}')") from e
        return parsed

    def read_group(
        self, group: Any, custom_type_fields: list, fill_unknown: bool = False
    ) -> Tuple[Dict[str, Any], List[Tuple[Optional[str], str]]]:
        """The parsed values of one group written out field by field, and every problem as (field, message);
        a problem of the whole group has no field."""
        if not isinstance(group, dict):
            return {}, [(None, "must be an object with a value per field")]
        given = {name: value for name, value in group.items() if not self.is_blank(value)}
        if not given:
            return {}, [(None, "has no values")]

        known = {field["name"] for field in custom_type_fields}
        problems: List[Tuple[Optional[str], str]] = [
            (name, f"unknown field '{name}'") for name in given if name not in known
        ]
        values: Dict[str, Any] = {}
        for field in custom_type_fields:
            name = field["name"]
            if name in given:
                try:
                    values[name] = self.read_group_value(field, given[name])
                except ValueError as e:
                    problems.append((name, str(e)))
            elif field["is_required"]:
                if fill_unknown:
                    values[name] = self._default_for_field(field)
                else:
                    problems.append((name, f"required field '{name}' is missing"))
        return values, problems

    def build_custom_type_from_groups(
        self,
        groups: List[Dict[str, Any]],
        custom_type_fields: list,
        custom_type_name: str,
        fill_unknown: bool = False,
    ) -> list:
        """The custom-type objects of a cell that writes its groups out, rather than splitting columns on dashes.

        Raises a plain ValueError: a CustomTypeParseError would blame the sub-field's own column."""
        objects = []
        errors = []
        for position, group in enumerate(groups, start=1):
            values, problems = self.read_group(group, custom_type_fields, fill_unknown)
            objects.append(values)
            errors += [f"{custom_type_name} group {position}: {message}" for _, message in problems]
        if errors:
            raise ValueError(" | ".join(errors))
        return objects

    @staticmethod
    def _default_for_field(field: dict) -> Any:
        t = field["type"]
        if t in ("Int", "Integer", "AWSTimestamp"):
            return 0
        if t == "Float":
            return 0.0
        if t == "Boolean":
            return False
        if t == "AWSDate":
            return "1970-01-01"
        if t == "AWSDateTime":
            return "1970-01-01T00:00:00.000Z"
        return "UNKNOWN"

    def _build_custom_type_objects(
        self,
        row: pd.Series,
        custom_type_fields: list,
        custom_type_name: str,
        field_values: Dict[str, list],
        max_count: int,
        fill_unknown: bool = False,
    ) -> list:
        custom_type_objects = []
        sub_field_errors: Dict[str, SubFieldError] = {}

        for i in range(max_count):
            obj = {}

            for custom_field in custom_type_fields:
                custom_field_name = custom_field["name"]
                values_list = field_values.get(custom_field_name, [None])

                if i < len(values_list):
                    value = values_list[i]
                elif len(values_list) == 1:
                    value = values_list[0]
                else:
                    value = None

                if value is None or pd.isna(value):
                    if custom_field["is_required"]:
                        if fill_unknown:
                            value = self._default_for_field(custom_field)
                        else:
                            raise ValueError(
                                f"Required field '{custom_field_name}' is missing in custom type '{custom_type_name}' "
                                f"for row {row.name}, group {i + 1}"
                            )
                    else:
                        continue

                try:
                    obj[custom_field_name] = self.parse_group_value(custom_field, value)
                except ValueError as e:
                    sub_field_errors.setdefault(
                        custom_field_name, SubFieldError(custom_field_name, row[custom_field_name], str(e))
                    )

            if obj:
                custom_type_objects.append(obj)

        if sub_field_errors:
            raise CustomTypeParseError(list(sub_field_errors.values()))

        return custom_type_objects

    def _convert_single_value(
        self,
        field: Dict[str, Any],
        field_name: str,
        input_value: Any,
        use_dash_notation: bool = False,
        index: Optional[int] = None,
        average_ranges: bool = False,
    ) -> Any:
        if field["type"] in ["Int", "Integer"]:
            if use_dash_notation:
                parsed_value = self.parse_number_dash_notation(input_value, average=average_ranges)
                if average_ranges and self._dash_parts(input_value) is not None:
                    return math.floor(parsed_value + 0.5)
                return int(parsed_value)
            return int(input_value)
        elif field["type"] == "Float":
            if use_dash_notation:
                parsed_value = self.parse_number_dash_notation(input_value, average=average_ranges)
                return float(parsed_value)
            return float(input_value)
        elif field["type"] == "Boolean":
            if isinstance(input_value, bool):
                return input_value
            input_str = str(input_value).strip().lower()
            if input_str in ["true", "1", "v", "y", "yes"]:
                return True
            elif input_str in ["false", "0", "n", "x", "no"]:
                return False
            else:
                context = f"array '{field_name}[{index}]'" if index is not None else f"field '{field_name}'"
                logger.error(f"Invalid Boolean value for {context}: {input_value}")
                return None
        elif field.get("is_enum", False):
            enum_value = str(input_value).strip().replace(" ", "_").upper()
            allowed = field.get("inline_enum_values")
            return enum_value if not allowed or enum_value in allowed else None
        elif field["type"] == "AWSDate":
            return self.parse_date(input_value)
        elif field["type"] == "AWSDateTime":
            return self.parse_datetime(input_value)
        elif field["type"] == "AWSTime":
            return self._parse_aws_time(input_value)
        elif field["type"] in CHECKED_AWS_TYPES:
            pattern = _AWS_URL if field["type"] == "AWSURL" else _AWS_EMAIL
            text = str(input_value).strip()
            return text if pattern.match(text) else None
        else:
            return str(input_value).strip()

    @staticmethod
    def _parse_aws_time(input_value: Any) -> Optional[str]:
        text = input_value.strftime("%H:%M:%S") if isinstance(input_value, time) else str(input_value).strip()
        if re.match(r"^\d:", text):
            text = "0" + text
        return text if _AWS_TIME.match(text) else None

    @staticmethod
    def expected_format(field: Dict[str, Any]) -> str:
        field_type = field["type"]
        values = field.get("inline_enum_values")
        if field.get("is_enum") and values:
            return f"{field_type} (one of {', '.join(values)})"
        return {
            "AWSTime": "AWSTime (hh:mm[:ss[.sss]], optional Z or ±hh:mm)",
            "AWSURL": "AWSURL (scheme://…)",
            "AWSEmail": "AWSEmail (name@domain.tld)",
        }.get(field_type, str(field_type))

    def value_fits(self, field: Dict[str, Any], value: Any, in_groups: bool = False) -> bool:
        """Whether the transformer would read this cell value for the field without a parse failure."""
        field_name = field.get("name", "")
        if field.get("is_list") and field.get("is_scalar"):
            try:
                return self.parse_scalar_array(field, field_name, value) is not None
            except ValueError:
                return False
        if in_groups and isinstance(value, str) and "-" in value:
            parts = [p.strip() for p in value.split("-") if p.strip()]
            return all(self.parse_field_input(field, field_name, self.clean_input(p)) is not None for p in parts)
        return self.parse_field_input(field, field_name, self.clean_input(value)) is not None

    def parse_field_input(
        self, field: Dict[str, Any], field_name: str, input_value: Any, average_ranges: bool = False
    ) -> Any:
        """Parse a single field value from Excel; a number range "a-b" is summed, or averaged with average_ranges"""
        try:
            return self._convert_single_value(
                field, field_name, input_value, use_dash_notation=True, average_ranges=average_ranges
            )
        except (ValueError, TypeError, OverflowError) as e:
            logger.warning(
                f"Failed to parse field '{field_name}' with value '{input_value}' (type: {type(input_value).__name__}) "
                f"for field type '{field['type']}': {e}",
                exc_info=True,
            )
            return None

    def parse_scalar_array(self, field: Dict[str, Any], field_name: str, input_value: Any) -> list | None:
        """
        Parse scalar array from Excel cell supporting multiple formats:
        - JSON: ["value1", "value2", "value3"]
        - Semicolon: value1; value2; value3
        - Comma: value1, value2, value3
        - Space: value1 value2 value3
        """
        if pd.isna(input_value):
            return None

        input_str = str(input_value).strip()
        if not input_str:
            return None

        if input_str.startswith("[") and input_str.endswith("]"):
            try:
                import json

                parsed_json = json.loads(input_str)
                if isinstance(parsed_json, list):
                    return self._convert_array_elements(field, field_name, parsed_json)
            except json.JSONDecodeError:
                logger.warning(f"Failed to parse JSON array for field '{field_name}': {input_str}")

        if ";" in input_str:
            values = [v.strip() for v in input_str.split(";") if v.strip()]
            return self._convert_array_elements(field, field_name, values)

        # Skip comma-splitting for URLs: commas appear legitimately inside URL paths
        if "," in input_str and "://" not in input_str:
            values = [v.strip() for v in input_str.split(",") if v.strip()]
            return self._convert_array_elements(field, field_name, values)

        values = [v.strip() for v in input_str.split() if v.strip()]
        if len(values) > 1:
            return self._convert_array_elements(field, field_name, values)

        return self._convert_array_elements(field, field_name, [input_str])

    def _convert_array_elements(self, field: Dict[str, Any], field_name: str, values: list) -> Optional[list]:
        converted = []
        for i, value in enumerate(values):
            cleaned_value = self.clean_input(value)

            if not cleaned_value or (isinstance(cleaned_value, str) and not cleaned_value.strip()):
                continue

            checked = field["type"] in CHECKED_AWS_TYPES
            try:
                result = self._convert_single_value(field, field_name, cleaned_value, use_dash_notation=False, index=i)
            except (ValueError, TypeError) as e:
                if checked:
                    raise ValueError(self._element_error(field, field_name, i, value)) from e
                logger.warning(
                    f"Failed to convert array element '{field_name}[{i}]' with value '{cleaned_value}' "
                    f"to type '{field['type']}': {e}"
                )
                continue
            if result is not None:
                converted.append(result)
            elif checked:
                raise ValueError(self._element_error(field, field_name, i, value))

        return converted if converted else None

    @classmethod
    def _element_error(cls, field: Dict[str, Any], field_name: str, index: int, value: Any) -> str:
        return f"'{field_name}[{index}]' could not be parsed as {cls.expected_format(field)} (value: '{value}')"

    @staticmethod
    def _dash_parts(input_value: Any) -> Optional[List[float]]:
        """The numbers of a dash range like "2-5", or None when the value isn't one."""
        if isinstance(input_value, (pd.Timestamp, datetime)):
            input_value = str(input_value)
        if not isinstance(input_value, str):
            return None

        # Excel and pandas turn a range like "4-5" into a date ("2025-05-04 00:00:00");
        # its month and day are the two ends of the range.
        if " " in input_value and ":" in input_value:
            date_part = input_value.split(" ")[0]
            if "-" in date_part:
                pieces = date_part.split("-")
                return [float(pieces[1]), float(pieces[2])] if len(pieces) == 3 else [float(p) for p in pieces]

        pieces = [p.strip() for p in input_value.split("-") if p.strip()]
        # a single piece is a plain (possibly negative) number, not a range
        return [float(p) for p in pieces] if len(pieces) > 1 else None

    @staticmethod
    def parse_number_dash_notation(input_value: Any, average: bool = False) -> int | float:
        """
        Parse number-dash notation: a range is summed ("2-2" -> 4), or averaged when `average`
        ("12-25" -> 18.5). Handles ranges pandas auto-converted to a datetime.

        Examples:
        - "2-2" -> 4, "2-2-2" -> 6
        - "12-25" with average -> 18.5
        - datetime(2025, 5, 4) -> 9, or 4.5 with average (the range "4-5")
        """
        parts = FieldParser._dash_parts(input_value)
        if parts is not None:
            return sum(parts) / len(parts) if average else sum(parts)

        return int(input_value) if isinstance(input_value, int) else float(input_value)

    @staticmethod
    def clean_input(input_value: Any) -> Any:
        if isinstance(input_value, str):
            input_value = input_value.strip()

            input_value = "".join(
                char
                for char in input_value
                if unicodedata.category(char) not in ("Cf", "Cc") or char in ("\n", "\r", "\t")
            )

        return input_value

    @staticmethod
    def parse_datetime(input_value: Any) -> str | None:
        """UTC ISO 8601, as AWSDateTime requires; values without a zone are taken as UTC."""
        parsed = None
        if isinstance(input_value, (pd.Timestamp, datetime)):
            parsed = pd.Timestamp(input_value)
        else:
            input_str = str(input_value).strip()
            day_first = [f"%d{sep}%m{sep}%Y{time}" for sep in "/-" for time in ("", " %H:%M", " %H:%M:%S")]
            for date_format in day_first + [None]:
                try:
                    parsed = pd.to_datetime(input_str, format=date_format)
                    break
                except (ValueError, OverflowError):
                    continue

        if parsed is None or pd.isna(parsed):
            logger.error(f"Failed to parse datetime '{input_value}'")
            return None

        if parsed.tzinfo is None:
            parsed = parsed.tz_localize("UTC")
        else:
            parsed = parsed.tz_convert("UTC")
        return f"{parsed:%Y-%m-%dT%H:%M:%S}.{parsed.microsecond // 1000:03d}Z"

    @staticmethod
    def parse_date(input: Any) -> str | None:
        if isinstance(input, (pd.Timestamp, datetime)):
            return str(input.date().isoformat())

        input_str = str(input).strip()

        try:
            result: str = pd.to_datetime(input_str, format="%d/%m/%Y").date().isoformat()
            return result
        except (ValueError, OverflowError):
            try:
                result = pd.to_datetime(input_str, format="%d-%m-%Y").date().isoformat()
                return result
            except (ValueError, OverflowError):
                try:
                    result = pd.to_datetime(input_str).date().isoformat()
                    return result
                except (ValueError, OverflowError) as e:
                    logger.error(f"Failed to parse date '{input}': {e}")
                    return None
