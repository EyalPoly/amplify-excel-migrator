"""Query executor for high-level GraphQL operations."""

import asyncio
import logging
from typing import Dict, Any, Optional, List

import aiohttp

from .client import GraphQLClient, GraphQLError
from .query_builder import QueryBuilder
from .mutation_builder import MutationBuilder
from .team_scope import TeamResolver, TeamScope, detect_team_scope
from amplify_excel_migrator.core.permissions import (
    SUPER_ADMINS,
    team_slugs,
    token_groups,
)
from amplify_excel_migrator.schema import SchemaIntrospector

logger = logging.getLogger(__name__)

STATUS_FIELDS = ["reviewStatus", "deletedAt"]

# Keys that identify a record beyond the model's primary field, unless configured otherwise.
DEFAULT_COMPOSITE_KEYS = {
    "SpeciesCommonName": ["groupId", "name"],  # names are per team
    "Individual": ["firstName"],
}


class ExistingRecordError(Exception):
    """An existing record blocks the row, and it is not one the app shows as approved."""


class QueryExecutor:
    def __init__(
        self,
        client: GraphQLClient,
        batch_size: int = 20,
        composite_unique_fields: Optional[Dict[str, List[str]]] = None,
        enable_duplicate_check: bool = True,
    ):
        self.client = client
        self.batch_size = batch_size
        self.records_cache: Dict[str, List[Dict]] = {}
        self.schema = SchemaIntrospector(client)
        self.composite_unique_fields: Dict[str, List[str]] = composite_unique_fields or {}
        self.enable_duplicate_check = bool(enable_duplicate_check)
        self.team_resolver = TeamResolver(self)

    def get_model_structure(self, model_type: str) -> Dict[str, Any]:
        return self.schema.get_model_structure(model_type)

    def get_all_types(self) -> list[Dict[str, Any]]:
        return self.schema.get_all_types()

    def get_all_enums(self) -> Dict[str, list[str]]:
        return self.schema.get_all_enums()

    def get_primary_field_name(self, model_name: str, parsed_model_structure: Dict[str, Any]) -> tuple[str, bool, str]:
        return self.schema.get_primary_field_name(model_name, parsed_model_structure)

    def _get_list_query_name(self, model_name: str) -> Optional[str]:
        return self.schema.get_list_query_name(model_name)

    def list_records_by_secondary_index(
        self,
        model_name: str,
        secondary_index: str,
        value: Optional[str] = None,
        fields: Optional[List[str]] = None,
        field_type: str = "String",
    ) -> Optional[List[Dict]]:
        if fields is None:
            fields = ["id", secondary_index]

        all_items = []
        next_token = None

        if not value:
            query_name = self._get_list_query_name(model_name)
            query = QueryBuilder.build_list_query(model_name, fields=fields, query_name=query_name)

            while True:
                variables = QueryBuilder.build_variables_for_list(next_token=next_token)
                data = self._read_page(model_name, query, str(query_name), variables)
                all_items.extend(data.get("items", []))
                next_token = data.get("nextToken")
                if not next_token:
                    break
        else:
            query = QueryBuilder.build_secondary_index_query(
                model_name, secondary_index, fields=fields, field_type=field_type
            )
            query_name = f"list{model_name}By{secondary_index[0].upper() + secondary_index[1:]}"

            while True:
                variables = {
                    secondary_index: value,
                    "limit": 1000,
                    "nextToken": next_token,
                }
                data = self._read_page(model_name, query, query_name, variables)
                all_items.extend(data.get("items", []))
                next_token = data.get("nextToken")
                if not next_token:
                    break

        return all_items if all_items else None

    def _read_page(self, model_name: str, query: str, query_name: str, variables: Dict[str, Any]) -> Dict[str, Any]:
        result = self.client.request(query, variables)
        # A partial list would pass for the whole one in exports and lookups.
        if not (result and "data" in result):
            raise GraphQLError(f"Failed to read {model_name} records (see the error logged above)")
        page: Dict[str, Any] = result["data"].get(query_name) or {}
        return page

    def list_records_by_field(
        self,
        model_name: str,
        field_name: str,
        value: Optional[str] = None,
        fields: Optional[List[str]] = None,
    ) -> Optional[List[Dict]]:
        if fields is None:
            fields = ["id", field_name]

        all_items = []
        next_token = None
        query_name = self._get_list_query_name(model_name)

        if not value:
            query = QueryBuilder.build_list_query(model_name, fields=fields, query_name=query_name)

            while True:
                variables = QueryBuilder.build_variables_for_list(next_token=next_token)
                data = self._read_page(model_name, query, str(query_name), variables)
                all_items.extend(data.get("items", []))
                next_token = data.get("nextToken")
                if not next_token:
                    break
        else:
            query = QueryBuilder.build_list_query_with_filter(model_name, fields=fields, query_name=query_name)
            filter_input = QueryBuilder.build_filter_equals(field_name, value)

            while True:
                variables = {
                    "filter": filter_input,
                    "limit": 1000,
                    "nextToken": next_token,
                }
                data = self._read_page(model_name, query, str(query_name), variables)
                all_items.extend(data.get("items", []))
                next_token = data.get("nextToken")
                if not next_token:
                    break

        return all_items if all_items else None

    def get_record_by_id(self, model_name: str, record_id: str, fields: Optional[List[str]] = None) -> Optional[Dict]:
        if fields is None:
            fields = ["id"]

        query = QueryBuilder.build_get_by_id_query(model_name, fields=fields)
        query_name = f"get{model_name}"

        result = self.client.request(query, {"id": record_id})

        if result and "data" in result:
            record: Optional[Dict] = result["data"].get(query_name)
            return record

        return None

    def get_records(
        self,
        model_name: str,
        primary_field: Optional[str] = None,
        is_secondary_index: Optional[bool] = None,
        fields: Optional[List[str]] = None,
    ) -> Optional[List[Dict]]:
        if model_name in self.records_cache:
            return self.records_cache[model_name]

        if not primary_field:
            return None

        if is_secondary_index:
            records = self.list_records_by_secondary_index(model_name, primary_field, fields=fields)
        else:
            records = self.list_records_by_field(model_name, primary_field, fields=fields)

        if records:
            self.records_cache[model_name] = records
            logger.debug(f"💾 Cached {len(records)} records for {model_name}")

        return records

    def get_record(
        self,
        model_name: str,
        parsed_model_structure: Optional[Dict[str, Any]] = None,
        value: Optional[str] = None,
        record_id: Optional[str] = None,
        primary_field: Optional[str] = None,
        is_secondary_index: Optional[bool] = None,
        fields: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        if record_id:
            return self.get_record_by_id(model_name, record_id)

        if not primary_field:
            if not parsed_model_structure:
                logger.error("Parsed model structure required if primary_field not provided")
                return None
            primary_field, is_secondary_index, _ = self.get_primary_field_name(model_name, parsed_model_structure)

        records = self.get_records(model_name, primary_field, is_secondary_index, fields)
        if not records:
            return None

        return next((record for record in records if record.get(primary_field) == value), None)

    async def create_record_async(
        self,
        session: aiohttp.ClientSession,
        data: Dict,
        model_name: str,
        primary_field: str,
    ) -> Optional[Dict]:
        mutation = MutationBuilder.build_create_mutation(model_name, return_fields=["id", primary_field])
        variables = MutationBuilder.build_create_variables(data)

        context = f"{model_name}: {primary_field}={data.get(primary_field)}"
        result = await self.client.request_async(session, mutation, variables, context)

        if result and "data" in result:
            created: Optional[Dict] = result["data"].get(f"create{model_name}")
            if created:
                logger.info(f'Created {model_name} with {primary_field}="{data[primary_field]}" (ID: {created["id"]})')
            return created
        else:
            logger.error(f'Failed to create {model_name} with {primary_field}="{data[primary_field]}"')

        return None

    async def submit_record_async(
        self,
        session: aiohttp.ClientSession,
        data: Dict,
        model_name: str,
        primary_field: str,
        team_scope: TeamScope,
    ) -> Optional[Dict]:
        submit_mutation = str(team_scope.submit_mutation)
        team_slug = self.team_resolver.require_slug(data)
        self._require_team_access(team_slug)
        variables = team_scope.submit_variables(data, team_slug)
        mutation = MutationBuilder.build_custom_mutation(
            submit_mutation,
            {name: team_scope.submit_args[name] for name in variables},
            return_fields=["id", primary_field],
        )

        context = f"{model_name}: {primary_field}={data.get(primary_field)}"
        result = await self.client.request_async(session, mutation, variables, context)

        created: Optional[Dict] = result["data"].get(submit_mutation) if result and "data" in result else None
        if not created:
            logger.error(f'Failed to submit {model_name} with {primary_field}="{data.get(primary_field)}"')
            return None

        logger.info(f'Submitted {model_name} with {primary_field}="{data.get(primary_field)}" (ID: {created["id"]})')

        if team_scope.review_mutation:
            await self._review_record_async(session, created["id"], model_name, team_scope, context)

        return created

    def _require_team_access(self, team_slug: str) -> None:
        auth_provider = getattr(self.client, "auth_provider", None)
        groups = token_groups(auth_provider.get_id_token()) if auth_provider else None
        if groups is None or SUPER_ADMINS in groups or team_slugs(groups) == {team_slug}:
            return
        # The backend ignores teamSlug for these callers and saves under their own team.
        raise ValueError(f"Creating records for team {team_slug} requires {SUPER_ADMINS}")

    async def _review_record_async(
        self,
        session: aiohttp.ClientSession,
        record_id: str,
        model_name: str,
        team_scope: TeamScope,
        context: str,
    ) -> None:
        review_mutation = str(team_scope.review_mutation)
        mutation = MutationBuilder.build_custom_mutation(review_mutation, team_scope.review_args)
        failure = f"Created {model_name} {record_id} but {review_mutation} failed"

        try:
            result = await self.client.request_async(session, mutation, {"id": record_id}, context)
        except Exception as e:
            raise RuntimeError(f"{failure}: {str(e) or type(e).__name__}") from e

        if not (result and (result.get("data") or {}).get(review_mutation)):
            raise RuntimeError(f"{failure}: no data returned")

    async def _create_scoped_async(
        self,
        session: aiohttp.ClientSession,
        data: Dict,
        model_name: str,
        primary_field: str,
        team_scope: Optional[TeamScope],
    ) -> Optional[Dict]:
        if team_scope and team_scope.submit_mutation:
            return await self.submit_record_async(session, data, model_name, primary_field, team_scope)
        if team_scope and team_scope.stamp_editor_groups:
            data = self.team_resolver.with_editor_groups(data)
        return await self.create_record_async(session, data, model_name, primary_field)

    @staticmethod
    def _resolve_composite_keys(composite_fields: List[str], record: Dict) -> List[str]:
        resolved = []
        for field in composite_fields:
            if field in record:
                resolved.append(field)
            elif f"{field}Id" in record:
                resolved.append(f"{field}Id")
            else:
                raise ValueError(f"Composite key field '{field}' missing from record")
        return resolved

    @staticmethod
    def _item_matches_record(item: Dict, resolved_keys: List[str], record: Dict) -> bool:
        return all(item.get(key) == record.get(key) for key in resolved_keys)

    async def check_record_exists_async(
        self,
        session: aiohttp.ClientSession,
        model_name: str,
        primary_field: str,
        value: str,
        is_secondary_index: bool,
        record: Dict,
        field_type: str = "String",
        composite_fields: Optional[List[str]] = None,
        status_fields: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        context = f"{model_name}: {primary_field}={value}"
        composite_fields = composite_fields or []
        resolved_keys = self._resolve_composite_keys(composite_fields, record)
        fetch_fields = ["id"] + resolved_keys + (status_fields or [])

        if is_secondary_index:
            query = QueryBuilder.build_secondary_index_query(
                model_name, primary_field, fields=fetch_fields, field_type=field_type
            )
            variables: Dict[str, Any] = {primary_field: value}
            query_name: str = f"list{model_name}By{primary_field[0].upper() + primary_field[1:]}"
        else:
            query_name = self._get_list_query_name(model_name) or f"list{model_name}s"
            query = QueryBuilder.build_list_query_with_filter(model_name, fields=fetch_fields, query_name=query_name)
            conditions = [QueryBuilder.build_filter_equals(primary_field, value)]
            conditions += [QueryBuilder.build_filter_equals(key, record.get(key)) for key in resolved_keys]
            filter_input: Dict[str, Any] = conditions[0] if len(conditions) == 1 else {"and": conditions}
            variables = {"filter": filter_input, "limit": 1000}

        matches: List[Dict] = []
        next_token: Optional[str] = None
        while True:
            page_variables = {**variables, "nextToken": next_token} if next_token else variables
            result = await self.client.request_async(session, query, page_variables, context)
            if not (result and "data" in result):
                break
            page = result["data"].get(query_name) or {}
            matches.extend(
                item
                for item in page.get("items", [])
                if not is_secondary_index or self._item_matches_record(item, resolved_keys, record)
            )
            next_token = page.get("nextToken")
            if not next_token:
                break

        if not matches:
            return record

        self._raise_if_not_usable(matches, primary_field, value)
        logger.warning(f'Record with {primary_field}="{value}" already exists in {model_name}')
        return None

    @staticmethod
    def _raise_if_not_usable(matches: List[Dict], primary_field: str, value: Any) -> None:
        live = [item for item in matches if not item.get("deletedAt")]
        if not live:
            raise ExistingRecordError(
                f'Not imported: only a deleted record has {primary_field}="{value}". '
                "Restore it in the app, or remove this row"
            )
        if all(item.get("reviewStatus") == "NEW" for item in live):
            raise ExistingRecordError(
                f'A record with {primary_field}="{value}" exists but is not approved; it was not changed'
            )

    async def upload_batch_async(
        self,
        batch: List[Dict],
        model_name: str,
        primary_field: str,
        is_secondary_index: bool,
        field_type: str = "String",
        composite_fields: Optional[List[str]] = None,
        team_scope: Optional[TeamScope] = None,
    ) -> tuple[int, int, List[Dict]]:
        async with aiohttp.ClientSession() as session:
            failed_records: List[Dict] = []
            filtered_batch: List[Dict]

            if self.enable_duplicate_check:
                status_fields = team_scope.status_fields if team_scope else []
                duplicate_checks = [
                    self.check_record_exists_async(
                        session,
                        model_name,
                        primary_field,
                        record[primary_field],
                        is_secondary_index,
                        record,
                        field_type,
                        composite_fields,
                        status_fields,
                    )
                    for record in batch
                ]
                check_results = await asyncio.gather(*duplicate_checks, return_exceptions=True)

                filtered_batch = []
                for i, result in enumerate(check_results):
                    if isinstance(result, BaseException):
                        error_msg = (
                            str(result)
                            if isinstance(result, ExistingRecordError)
                            else f"Duplicate check error: {result}"
                        )
                        failed_records.append(
                            {
                                "primary_field": primary_field,
                                "primary_field_value": batch[i].get(primary_field, "Unknown"),
                                "error": error_msg,
                                "record": batch[i],
                            }
                        )
                        logger.error(f"Error checking duplicate: {result}")
                    elif result is not None:
                        filtered_batch.append(result)
            else:
                filtered_batch = batch

            if not filtered_batch:
                return 0, len(batch), failed_records

            create_tasks = [
                self._create_scoped_async(session, record, model_name, primary_field, team_scope)
                for record in filtered_batch
            ]
            create_results = await asyncio.gather(*create_tasks, return_exceptions=True)

            for i, create_result in enumerate(create_results):
                if isinstance(create_result, BaseException):
                    error_msg = str(create_result)
                    failed_records.append(
                        {
                            "primary_field": primary_field,
                            "primary_field_value": filtered_batch[i].get(primary_field, "Unknown"),
                            "error": error_msg,
                            "record": filtered_batch[i],
                        }
                    )
                elif not create_result:
                    failed_records.append(
                        {
                            "primary_field": primary_field,
                            "primary_field_value": filtered_batch[i].get(primary_field, "Unknown"),
                            "error": "Creation failed - no response",
                            "record": filtered_batch[i],
                        }
                    )

            success_count = sum(1 for r in create_results if r and not isinstance(r, BaseException))
            error_count = len(batch) - success_count

            return success_count, error_count, failed_records

    def upload(
        self,
        records: List[Dict],
        model_name: str,
        parsed_model_structure: Dict[str, Any],
    ) -> tuple[int, int, List[Dict]]:
        logger.info("Uploading to Amplify backend...")

        success_count = 0
        error_count = 0
        all_failed_records = []
        num_of_batches = (len(records) + self.batch_size - 1) // self.batch_size

        primary_field, is_secondary_index, field_type = self.get_primary_field_name(model_name, parsed_model_structure)
        if not primary_field:
            logger.error(f"Aborting upload for model {model_name}")
            error = f"Not uploaded: {model_name} has no field to identify records by"
            return (
                0,
                len(records),
                [
                    {
                        "primary_field": "",
                        "primary_field_value": f"Row {number}",
                        "error": error,
                        "record": record,
                    }
                    for number, record in enumerate(records, start=1)
                ],
            )

        composite_fields = self.composite_unique_fields.get(model_name) or DEFAULT_COMPOSITE_KEYS.get(model_name, [])
        team_scope = self._team_scope_for(model_name, parsed_model_structure, records)

        for i in range(0, len(records), self.batch_size):
            batch = records[i : i + self.batch_size]
            logger.info(f"Uploading batch {i // self.batch_size + 1} / {num_of_batches} ({len(batch)} items)...")

            batch_success, batch_error, batch_failed_records = asyncio.run(
                self.upload_batch_async(
                    batch, model_name, primary_field, is_secondary_index, field_type, composite_fields, team_scope
                )
            )
            success_count += batch_success
            error_count += batch_error
            all_failed_records.extend(batch_failed_records)

            logger.info(
                f"Processed batch {i // self.batch_size + 1} of model {model_name}: {success_count} success, {error_count} errors"
            )

        return success_count, error_count, all_failed_records

    def is_team_scoped(self, model_name: str, parsed_model_structure: Dict[str, Any]) -> bool:
        field_names = [field["name"] for field in parsed_model_structure["fields"]]
        return detect_team_scope(self.schema, model_name, field_names) is not None

    def _team_scope_for(
        self, model_name: str, parsed_model_structure: Dict[str, Any], records: List[Dict]
    ) -> Optional[TeamScope]:
        field_names = [field["name"] for field in parsed_model_structure["fields"]]
        team_scope = detect_team_scope(self.schema, model_name, field_names)
        if not team_scope:
            return None

        team_scope.status_fields = [name for name in STATUS_FIELDS if name in field_names]
        if team_scope.submit_mutation:
            logger.info(f"{model_name} is team-scoped: creating via {team_scope.submit_mutation}")
            dropped = team_scope.dropped_fields(records)
            if dropped:
                logger.warning(
                    f"{team_scope.submit_mutation} does not accept {', '.join(dropped)}; "
                    "these values will not be migrated"
                )
            if team_scope.review_mutation:
                logger.info(f"Created {model_name} records will be approved via {team_scope.review_mutation}")
        else:
            logger.info(f"{model_name} is team-scoped: stamping editorGroups from each record's group")

        return team_scope

    def call_mutation(
        self,
        mutation_name: str,
        variables: Dict[str, Any],
        return_fields: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        """Run a custom mutation; None if the backend lacks it or rejects the call."""
        args = self.schema.get_mutation_args(mutation_name)
        if not args or set(variables) - set(args):
            logger.error(f"Mutation {mutation_name} does not accept {', '.join(variables)}")
            return None

        mutation = MutationBuilder.build_custom_mutation(
            mutation_name,
            {name: args[name] for name in variables},
            return_fields=return_fields or ["id"],
        )
        result = self.client.request(mutation, variables)
        if result and "data" in result:
            data: Optional[Dict] = result["data"].get(mutation_name)
            return data
        return None

    def create_record(
        self,
        model_name: str,
        data: Dict[str, Any],
        return_fields: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        if return_fields is None:
            return_fields = ["id"]

        mutation = MutationBuilder.build_create_mutation(model_name, return_fields=return_fields)
        variables = MutationBuilder.build_create_variables(data)

        result = self.client.request(mutation, variables)

        if result and "data" in result:
            created: Optional[Dict] = result["data"].get(f"create{model_name}")
            return created

        return None

    def update_record(
        self,
        model_name: str,
        record_id: str,
        updates: Dict[str, Any],
        return_fields: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        if return_fields is None:
            return_fields = ["id"]

        mutation = MutationBuilder.build_update_mutation(model_name, return_fields=return_fields)
        variables = MutationBuilder.build_update_variables(record_id, updates)

        result = self.client.request(mutation, variables)

        if result and "data" in result:
            updated: Optional[Dict] = result["data"].get(f"update{model_name}")
            return updated

        return None

    def delete_record(
        self,
        model_name: str,
        record_id: str,
        return_fields: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        if return_fields is None:
            return_fields = ["id"]

        mutation = MutationBuilder.build_delete_mutation(model_name, return_fields=return_fields)
        variables = MutationBuilder.build_delete_variables(record_id)

        result = self.client.request(mutation, variables)

        if result and "data" in result:
            deleted: Optional[Dict] = result["data"].get(f"delete{model_name}")
            return deleted

        return None

    def _is_soft_deletable(self, model_name: str) -> bool:
        structure = self.get_model_structure(model_name) or {}
        return any(field.get("name") == "deletedAt" for field in structure.get("fields") or [])

    def build_model_lookup(
        self, related_model: str, parsed_model_structure: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """`{name: id}` of one model's live records, None when there are none or they cannot be read."""
        try:
            primary_field, is_secondary_index, _ = self.get_primary_field_name(related_model, parsed_model_structure)
            fields = ["id", primary_field, "deletedAt"] if self._is_soft_deletable(related_model) else None
            records = self.get_records(related_model, primary_field, is_secondary_index, fields=fields)
            records = [r for r in records or [] if not r.get("deletedAt")]
            if not records:
                return None
            lookup = {
                str(record.get(primary_field)): record.get("id") for record in records if record.get(primary_field)
            }
            logger.debug(f"  📦 Cached {len(lookup)} {related_model} records")
            return {"lookup": lookup, "primary_field": primary_field}
        except Exception as e:
            logger.warning(f"  ⚠️  Could not pre-fetch {related_model}: {e}")
            return None

    def build_foreign_key_lookups(self, df, parsed_model_structure: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        """
        Build a cache of foreign key lookups for all ID fields in the DataFrame.

        This pre-fetches all related records to avoid N+1 query problems during row processing.

        Args:
            df: pandas DataFrame containing the data to be processed
            parsed_model_structure: Parsed model structure containing field information

        Returns:
            Dictionary mapping model names to lookup dictionaries and primary fields
        """
        fk_lookup_cache = {}

        for field in parsed_model_structure["fields"]:
            if not field["is_id"]:
                continue

            field_name = field["name"][:-2]

            # Accept both reporter and reporterId as column names
            if field_name not in df.columns:
                if field["name"] in df.columns:
                    field_name = field["name"]
                else:
                    continue

            if "related_model" in field:
                related_model = field["related_model"]
            else:
                related_model = field_name[0].upper() + field_name[1:]

            if related_model in fk_lookup_cache:
                continue

            related = self.build_model_lookup(related_model, parsed_model_structure)
            if related:
                fk_lookup_cache[related_model] = related

        return fk_lookup_cache
