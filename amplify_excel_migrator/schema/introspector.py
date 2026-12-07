"""Schema introspection for GraphQL models."""

import logging
from typing import Dict, Any, Optional

import inflect

from amplify_excel_migrator.graphql import GraphQLClient
from amplify_excel_migrator.graphql.query_builder import QueryBuilder

logger = logging.getLogger(__name__)


class SchemaIntrospector:
    def __init__(self, client: GraphQLClient):
        self.client = client
        self._model_structures: Dict[str, Dict[str, Any]] = {}
        self._mutation_args: Optional[Dict[str, Dict[str, str]]] = None

    def get_model_structure(self, model_type: str) -> Dict[str, Any]:
        if model_type in self._model_structures:
            return self._model_structures[model_type]

        query = QueryBuilder.build_introspection_query(model_type)
        response = self.client.request(query)

        if response and "data" in response and "__type" in response["data"]:
            type_data: Dict[str, Any] = response["data"]["__type"]
            if type_data:
                self._model_structures[model_type] = type_data
            return type_data

        return {}

    def get_all_types(self) -> list[Dict[str, Any]]:
        query = QueryBuilder.build_schema_introspection_query()
        response = self.client.request(query)

        if response and "data" in response and "__schema" in response["data"]:
            types: list[Dict[str, Any]] = response["data"]["__schema"].get("types", [])
            return types

        return []

    def get_all_enums(self) -> Dict[str, list[str]]:
        """Return all ENUM types in the schema with their values, keyed by type name.

        Fetches directly from __schema.types so enum names are the canonical GraphQL names
        rather than being discovered reactively through model field traversal.
        """
        all_types = self.get_all_types()
        enums: Dict[str, list[str]] = {}
        for type_info in all_types:
            if type_info.get("kind") == "ENUM" and not type_info.get("name", "").startswith("__"):
                enum_values = type_info.get("enumValues") or []
                values = [ev["name"] for ev in enum_values]
                if values:
                    enums[type_info["name"]] = values
        return enums

    def get_mutation_args(self, mutation_name: str) -> Optional[Dict[str, str]]:
        """Return the mutation's arguments as {name: GraphQL type, e.g. "Int!"}, or None if it doesn't exist."""
        if not self._mutation_args:
            self._mutation_args = self._load_mutation_args()
        return self._mutation_args.get(mutation_name)

    def _load_mutation_args(self) -> Dict[str, Dict[str, str]]:
        response = self.client.request(QueryBuilder.build_mutation_args_introspection_query())
        mutation_type = (response or {}).get("data", {}).get("__type") or {}
        return {
            field["name"]: {arg["name"]: self._render_type(arg["type"]) for arg in field.get("args") or []}
            for field in mutation_type.get("fields") or []
        }

    @classmethod
    def _render_type(cls, type_ref: Dict[str, Any]) -> str:
        if type_ref["kind"] == "NON_NULL":
            return f"{cls._render_type(type_ref['ofType'])}!"
        if type_ref["kind"] == "LIST":
            return f"[{cls._render_type(type_ref['ofType'])}]"
        return str(type_ref["name"])

    def get_primary_field_name(self, model_name: str, parsed_model_structure: Dict[str, Any]) -> tuple[str, bool, str]:
        secondary_index = self._get_secondary_index(model_name)
        partition_key = self._partition_key_of_composite(secondary_index, parsed_model_structure)
        if partition_key:
            # The index query takes a sort key too, so match on a filter instead.
            for field in parsed_model_structure["fields"]:
                if field["name"] == partition_key:
                    return partition_key, False, field["type"]
        if secondary_index:
            field_type = "String"
            for field in parsed_model_structure["fields"]:
                if field["name"] == secondary_index:
                    field_type = field["type"]
                    break
            return secondary_index, True, field_type

        for field in parsed_model_structure["fields"]:
            if field["is_required"] and field["is_scalar"] and field["name"] != "id":
                return field["name"], False, field["type"]

        logger.error("No suitable primary field found (required scalar field other than id)")
        return "", False, "String"

    @staticmethod
    def _partition_key_of_composite(index_name: str, parsed_model_structure: Dict[str, Any]) -> Optional[str]:
        """For an index named like `lastNameAndFirstName`, the `lastName` part."""
        field_names = {f["name"] for f in parsed_model_structure.get("fields", [])}
        if index_name in field_names:
            return None
        parts = index_name.split("And")
        for count in range(1, len(parts)):
            candidate = "And".join(parts[:count])
            if candidate in field_names:
                return candidate
        return None

    def _get_secondary_index(self, model_name: str) -> str:
        query_structure = self.get_model_structure("Query")
        if not query_structure:
            logger.error("Query type not found in schema")
            return ""

        query_fields = query_structure["fields"]
        prefix = f"list{model_name}By"

        for query in query_fields:
            query_name = query["name"]
            if query_name.startswith(prefix):
                field_name = query_name[len(prefix) :]
                return field_name[0].lower() + field_name[1:] if field_name else ""

        return ""

    def get_list_query_name(self, model_name: str) -> Optional[str]:
        query_structure = self.get_model_structure("Query")
        if not query_structure:
            logger.error("Query type not found in schema")
            return f"list{model_name}s"

        query_fields = query_structure["fields"]
        p = inflect.engine()

        candidates = [f"list{model_name}"]
        capitals = [i for i, c in enumerate(model_name) if c.isupper()]

        if len(capitals) > 1:
            last_word_start = capitals[-1]
            prefix = model_name[:last_word_start]
            last_word = model_name[last_word_start:]

            last_word_plural = str(p.plural(last_word.lower()))
            last_word_plural_cap = last_word_plural[0].upper() + last_word_plural[1:] if last_word_plural else ""

            pascal_plural = f"{prefix}{last_word_plural_cap}"
            candidates.append(f"list{pascal_plural}")

        full_plural = str(p.plural(model_name.lower()))
        full_plural_cap = full_plural[0].upper() + full_plural[1:] if full_plural else ""
        candidates.append(f"list{full_plural_cap}")

        for query in query_fields:
            query_name = query["name"]
            if query_name in candidates and "By" not in query_name:
                return str(query_name)

        logger.error(f"No list query found for model {model_name}, tried: {candidates}")
        return None
