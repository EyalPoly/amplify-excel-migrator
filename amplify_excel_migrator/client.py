import logging
from typing import Dict, Any, Optional, List

from amplify_excel_migrator.graphql import GraphQLClient, QueryExecutor
from amplify_auth import AuthenticationProvider

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


class AmplifyClient:
    """
    Simplified client for Amplify GraphQL API operations.

    Provides a clean interface for schema introspection, foreign key lookup,
    and batch uploading. Delegates to GraphQLClient and QueryExecutor.
    """

    def __init__(
        self,
        api_endpoint: str,
        auth_provider: Optional[AuthenticationProvider] = None,
        composite_unique_fields: Optional[Dict[str, List[str]]] = None,
        enable_duplicate_check: bool = True,
    ):
        self.api_endpoint = api_endpoint
        self._auth_provider = auth_provider

        self._client = GraphQLClient(api_endpoint, auth_provider)
        self._executor = QueryExecutor(
            self._client,
            batch_size=20,
            composite_unique_fields=composite_unique_fields,
            enable_duplicate_check=enable_duplicate_check,
        )

    @property
    def auth_provider(self) -> Optional[AuthenticationProvider]:
        return self._auth_provider

    @auth_provider.setter
    def auth_provider(self, value: Optional[AuthenticationProvider]):
        self._auth_provider = value
        self._client.auth_provider = value

    def get_model_structure(self, model_type: str) -> Dict[str, Any]:
        return self._executor.get_model_structure(model_type)

    def get_all_types(self) -> list[Dict[str, Any]]:
        return self._executor.get_all_types()

    def get_all_enums(self) -> Dict[str, list[str]]:
        return self._executor.get_all_enums()

    def get_primary_field_name(self, model_name: str, parsed_model_structure: Dict[str, Any]) -> tuple[str, bool, str]:
        return self._executor.get_primary_field_name(model_name, parsed_model_structure)

    def build_foreign_key_lookups(self, df, parsed_model_structure: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        return self._executor.build_foreign_key_lookups(df, parsed_model_structure)

    def build_model_lookup(self, model_name: str, parsed_model_structure: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        return self._executor.build_model_lookup(model_name, parsed_model_structure)

    def get_model_records(self, model_name: str, field_parser) -> tuple[List[Dict], str]:
        raw_structure = self.get_model_structure(model_name)
        parsed_structure = field_parser.parse_model_structure(raw_structure)
        primary_field, is_secondary_index, _ = self.get_primary_field_name(model_name, parsed_structure)

        # Models with a composite identifier have no `id` to select.
        declared = [f.get("name") for f in (raw_structure or {}).get("fields") or []]
        fields = [] if declared and "id" not in declared else ["id"]
        for field in parsed_structure["fields"]:
            if field["name"] in field_parser.metadata_fields:
                continue
            if field["is_scalar"] or field["is_enum"] or field["is_id"]:
                fields.append(field["name"])
            elif field.get("is_custom_type"):
                custom_raw = self.get_model_structure(field["type"])
                custom_parsed = field_parser.parse_model_structure(custom_raw)
                sub_fields = [f["name"] for f in custom_parsed["fields"] if f.get("is_scalar") or f.get("is_enum")]
                if sub_fields:
                    fields.append(f"{field['name']} {{ {' '.join(sub_fields)} }}")

        records = self._executor.get_records(model_name, primary_field, is_secondary_index, fields=fields)

        return records or [], primary_field

    def is_team_scoped(self, model_name: str, parsed_model_structure: Dict[str, Any]) -> bool:
        return self._executor.is_team_scoped(model_name, parsed_model_structure)

    def forget_records(self, model_name: str) -> None:
        """Drop the cached records of a model so the next lookup refetches them."""
        self._executor.records_cache.pop(model_name, None)

    def call_mutation(
        self,
        mutation_name: str,
        variables: Dict[str, Any],
        return_fields: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        return self._executor.call_mutation(mutation_name, variables, return_fields)

    def create_record(
        self,
        model_name: str,
        data: Dict[str, Any],
        return_fields: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        return self._executor.create_record(model_name, data, return_fields)

    def update_record(
        self,
        model_name: str,
        record_id: str,
        updates: Dict[str, Any],
        return_fields: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        return self._executor.update_record(model_name, record_id, updates, return_fields)

    def delete_record(
        self,
        model_name: str,
        record_id: str,
        return_fields: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        return self._executor.delete_record(model_name, record_id, return_fields)

    def upload(
        self,
        records: List[Dict],
        model_name: str,
        parsed_model_structure: Dict[str, Any],
    ) -> tuple[int, int, List[Dict]]:
        return self._executor.upload(records, model_name, parsed_model_structure)
