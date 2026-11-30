"""Tests for QueryExecutor class"""

import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from amplify_excel_migrator.graphql import QueryExecutor, GraphQLClient
from amplify_excel_migrator.graphql.client import GraphQLError


@pytest.fixture
def mock_client():
    """Create a mock GraphQL client"""
    client = MagicMock(spec=GraphQLClient)
    return client


@pytest.fixture
def executor(mock_client):
    """Create a QueryExecutor with mock client"""
    return QueryExecutor(mock_client, batch_size=2)


class TestQueryExecutorInit:
    """Test QueryExecutor initialization"""

    def test_initializes_with_client(self, mock_client):
        executor = QueryExecutor(mock_client)
        assert executor.client == mock_client
        assert executor.batch_size == 20
        assert executor.records_cache == {}

    def test_initializes_with_custom_batch_size(self, mock_client):
        executor = QueryExecutor(mock_client, batch_size=50)
        assert executor.batch_size == 50

    def test_initializes_with_composite_unique_fields(self, mock_client):
        executor = QueryExecutor(mock_client, composite_unique_fields={"Observation": ["country"]})
        assert executor.composite_unique_fields == {"Observation": ["country"]}

    def test_composite_unique_fields_defaults_to_empty_dict(self, mock_client):
        executor = QueryExecutor(mock_client)
        assert executor.composite_unique_fields == {}

    def test_enable_duplicate_check_defaults_to_true(self, mock_client):
        executor = QueryExecutor(mock_client)
        assert executor.enable_duplicate_check is True

    def test_enable_duplicate_check_can_be_disabled(self, mock_client):
        executor = QueryExecutor(mock_client, enable_duplicate_check=False)
        assert executor.enable_duplicate_check is False


class TestCompositeMatching:
    """Test composite duplicate-key helpers"""

    def test_resolve_keys_uses_id_suffix_when_present(self, executor):
        record = {"sequentialId": 5, "countryId": "c-red"}
        assert executor._resolve_composite_keys(["country"], record) == ["countryId"]

    def test_resolve_keys_uses_plain_name_when_present(self, executor):
        record = {"sequentialId": 5, "country": "c-red"}
        assert executor._resolve_composite_keys(["country"], record) == ["country"]

    def test_resolve_keys_raises_when_field_missing(self, executor):
        record = {"sequentialId": 5}
        with pytest.raises(ValueError, match="country"):
            executor._resolve_composite_keys(["country"], record)

    def test_item_matches_when_all_keys_equal(self, executor):
        record = {"countryId": "c-red"}
        item = {"id": "1", "countryId": "c-red"}
        assert executor._item_matches_record(item, ["countryId"], record) is True

    def test_item_does_not_match_on_different_value(self, executor):
        record = {"countryId": "c-red"}
        item = {"id": "1", "countryId": "c-med"}
        assert executor._item_matches_record(item, ["countryId"], record) is False

    def test_empty_keys_always_match(self, executor):
        assert executor._item_matches_record({"id": "1"}, [], {}) is True


class TestCheckRecordExistsComposite:
    """Composite-aware existence checks via the secondary index"""

    @pytest.mark.asyncio
    async def test_not_duplicate_when_discriminator_differs(self, executor):
        # Backend has sequentialId=5 with country c-med; incoming is c-red
        executor.client.request_async = AsyncMock(
            return_value={"data": {"listObservationBySequentialId": {"items": [{"id": "1", "countryId": "c-med"}]}}}
        )
        record = {"sequentialId": 5, "countryId": "c-red"}
        result = await executor.check_record_exists_async(
            session=MagicMock(),
            model_name="Observation",
            primary_field="sequentialId",
            value=5,
            is_secondary_index=True,
            record=record,
            field_type="Int",
            composite_fields=["country"],
        )
        assert result == record  # treated as new

    @pytest.mark.asyncio
    async def test_duplicate_when_discriminator_matches(self, executor):
        executor.client.request_async = AsyncMock(
            return_value={"data": {"listObservationBySequentialId": {"items": [{"id": "1", "countryId": "c-red"}]}}}
        )
        record = {"sequentialId": 5, "countryId": "c-red"}
        result = await executor.check_record_exists_async(
            session=MagicMock(),
            model_name="Observation",
            primary_field="sequentialId",
            value=5,
            is_secondary_index=True,
            record=record,
            field_type="Int",
            composite_fields=["country"],
        )
        assert result is None  # treated as duplicate

    @pytest.mark.asyncio
    async def test_single_field_behaviour_unchanged(self, executor):
        executor.client.request_async = AsyncMock(
            return_value={"data": {"listObservationBySequentialId": {"items": [{"id": "1"}]}}}
        )
        record = {"sequentialId": 5, "countryId": "c-red"}
        result = await executor.check_record_exists_async(
            session=MagicMock(),
            model_name="Observation",
            primary_field="sequentialId",
            value=5,
            is_secondary_index=True,
            record=record,
            field_type="Int",
            composite_fields=None,
        )
        assert result is None  # any match is a duplicate when no composite fields


class TestGetModelStructure:
    """Test get_model_structure method"""

    def test_delegates_to_schema_introspector(self, executor):
        executor.schema.get_model_structure = MagicMock(return_value={"fields": []})

        result = executor.get_model_structure("Story")

        executor.schema.get_model_structure.assert_called_once_with("Story")
        assert result == {"fields": []}


class TestGetPrimaryFieldName:
    """Test get_primary_field_name method"""

    def test_delegates_to_schema_introspector(self, executor):
        model_structure = {"fields": [{"name": "title"}]}
        executor.schema.get_primary_field_name = MagicMock(return_value=("title", False, "String"))

        result = executor.get_primary_field_name("Story", model_structure)

        executor.schema.get_primary_field_name.assert_called_once_with("Story", model_structure)
        assert result == ("title", False, "String")


class TestListRecordsBySecondaryIndex:
    """Test list_records_by_secondary_index method"""

    def test_lists_all_records_without_value(self, executor):
        executor._get_list_query_name = MagicMock(return_value="listStories")
        executor.client.request = MagicMock(
            return_value={"data": {"listStories": {"items": [{"id": "1"}], "nextToken": None}}}
        )

        result = executor.list_records_by_secondary_index("Story", "title")

        assert result == [{"id": "1"}]
        assert executor.client.request.call_count == 1

    def test_lists_records_with_pagination(self, executor):
        executor._get_list_query_name = MagicMock(return_value="listStories")
        executor.client.request = MagicMock(
            side_effect=[
                {"data": {"listStories": {"items": [{"id": "1"}], "nextToken": "token1"}}},
                {"data": {"listStories": {"items": [{"id": "2"}], "nextToken": None}}},
            ]
        )

        result = executor.list_records_by_secondary_index("Story", "title")

        assert result == [{"id": "1"}, {"id": "2"}]
        assert executor.client.request.call_count == 2

    def test_lists_records_with_specific_value(self, executor):
        executor.client.request = MagicMock(
            return_value={
                "data": {
                    "listStoryByTitle": {
                        "items": [{"id": "1", "title": "Test"}],
                        "nextToken": None,
                    }
                }
            }
        )

        result = executor.list_records_by_secondary_index("Story", "title", value="Test")

        assert result == [{"id": "1", "title": "Test"}]

    def test_returns_none_when_no_items_found(self, executor):
        executor._get_list_query_name = MagicMock(return_value="listStories")
        executor.client.request = MagicMock(return_value={"data": {"listStories": {"items": [], "nextToken": None}}})

        result = executor.list_records_by_secondary_index("Story", "title")

        assert result is None

    def test_handles_error_response(self, executor):
        executor._get_list_query_name = MagicMock(return_value="listStories")
        executor.client.request = MagicMock(return_value=None)

        with pytest.raises(GraphQLError, match="Story"):
            executor.list_records_by_secondary_index("Story", "title")


class TestListRecordsByField:
    """Test list_records_by_field method"""

    def test_lists_records_without_filter(self, executor):
        executor._get_list_query_name = MagicMock(return_value="listStories")
        executor.client.request = MagicMock(
            return_value={"data": {"listStories": {"items": [{"id": "1"}], "nextToken": None}}}
        )

        result = executor.list_records_by_field("Story", "title")

        assert result == [{"id": "1"}]

    def test_lists_records_with_filter(self, executor):
        executor._get_list_query_name = MagicMock(return_value="listStories")
        executor.client.request = MagicMock(
            return_value={
                "data": {
                    "listStories": {
                        "items": [{"id": "1", "title": "Test"}],
                        "nextToken": None,
                    }
                }
            }
        )

        result = executor.list_records_by_field("Story", "title", value="Test")

        assert result == [{"id": "1", "title": "Test"}]

    def test_returns_none_when_no_records(self, executor):
        executor._get_list_query_name = MagicMock(return_value="listStories")
        executor.client.request = MagicMock(return_value={"data": {"listStories": {"items": [], "nextToken": None}}})

        result = executor.list_records_by_field("Story", "title")

        assert result is None


class TestGetRecordById:
    """Test get_record_by_id method"""

    def test_gets_record_by_id(self, executor):
        executor.client.request = MagicMock(return_value={"data": {"getStory": {"id": "123", "title": "Test Story"}}})

        result = executor.get_record_by_id("Story", "123")

        assert result == {"id": "123", "title": "Test Story"}

    def test_returns_none_when_not_found(self, executor):
        executor.client.request = MagicMock(return_value={"data": {"getStory": None}})

        result = executor.get_record_by_id("Story", "999")

        assert result is None

    def test_returns_none_on_error(self, executor):
        executor.client.request = MagicMock(return_value=None)

        result = executor.get_record_by_id("Story", "123")

        assert result is None


class TestGetRecords:
    """Test get_records method"""

    def test_returns_cached_records(self, executor):
        cached_data = [{"id": "1"}]
        executor.records_cache["Story"] = cached_data

        result = executor.get_records("Story", "title", False)

        assert result == cached_data

    def test_fetches_and_caches_records(self, executor):
        executor.list_records_by_field = MagicMock(return_value=[{"id": "1"}])

        result = executor.get_records("Story", "title", False)

        assert result == [{"id": "1"}]
        assert executor.records_cache["Story"] == [{"id": "1"}]

    def test_uses_secondary_index_when_specified(self, executor):
        executor.list_records_by_secondary_index = MagicMock(return_value=[{"id": "1"}])

        result = executor.get_records("Story", "title", True)

        executor.list_records_by_secondary_index.assert_called_once()
        assert result == [{"id": "1"}]

    def test_returns_none_when_no_primary_field(self, executor):
        result = executor.get_records("Story", None, False)

        assert result is None


class TestGetRecord:
    """Test get_record method"""

    def test_gets_record_by_id_when_provided(self, executor):
        executor.get_record_by_id = MagicMock(return_value={"id": "123"})

        result = executor.get_record("Story", record_id="123")

        executor.get_record_by_id.assert_called_once_with("Story", "123")
        assert result == {"id": "123"}

    def test_gets_record_by_primary_field(self, executor):
        executor.get_records = MagicMock(
            return_value=[
                {"id": "1", "title": "Story 1"},
                {"id": "2", "title": "Story 2"},
            ]
        )

        result = executor.get_record("Story", primary_field="title", value="Story 2")

        assert result == {"id": "2", "title": "Story 2"}

    def test_returns_none_when_record_not_found(self, executor):
        executor.get_records = MagicMock(return_value=[{"id": "1", "title": "Story 1"}])

        result = executor.get_record("Story", primary_field="title", value="Story 999")

        assert result is None

    def test_derives_primary_field_from_structure(self, executor):
        model_structure = {"fields": []}
        executor.get_primary_field_name = MagicMock(return_value=("title", False, "String"))
        executor.get_records = MagicMock(return_value=[{"id": "1", "title": "Test"}])

        result = executor.get_record("Story", parsed_model_structure=model_structure, value="Test")

        executor.get_primary_field_name.assert_called_once_with("Story", model_structure)
        assert result == {"id": "1", "title": "Test"}


class TestUpload:
    """Test upload method"""

    def test_uploads_records_in_batches(self, executor):
        records = [{"title": "Story 1"}, {"title": "Story 2"}, {"title": "Story 3"}]
        model_structure = {"fields": []}

        executor.get_primary_field_name = MagicMock(return_value=("title", False, "String"))

        with patch("asyncio.run", return_value=(2, 0, [])):
            success, error, failed = executor.upload(records, "Story", model_structure)

        # With batch_size=2, should have 2 batches
        assert success > 0

    def test_returns_error_when_no_primary_field(self, executor):
        records = [{"title": "Story 1"}]
        model_structure = {"fields": []}

        executor.get_primary_field_name = MagicMock(return_value=(None, False, None))

        success, error, failed = executor.upload(records, "Story", model_structure)

        assert success == 0
        assert error == len(records)


class TestUploadPassesCompositeFields:
    def test_upload_looks_up_composite_fields_for_model(self, mock_client):
        executor = QueryExecutor(mock_client, batch_size=10, composite_unique_fields={"Observation": ["country"]})
        executor.get_primary_field_name = MagicMock(return_value=("sequentialId", True, "Int"))
        captured = {}

        async def fake_batch(
            batch, model_name, primary_field, is_secondary_index, field_type, composite_fields, team_scope=None
        ):
            captured["composite_fields"] = composite_fields
            return (len(batch), 0, [])

        executor.upload_batch_async = fake_batch
        executor.upload([{"sequentialId": 1, "countryId": "c"}], "Observation", {"fields": []})
        assert captured["composite_fields"] == ["country"]


class TestUploadBatchAsyncDuplicateCheckToggle:
    """upload_batch_async should honor enable_duplicate_check"""

    @pytest.mark.asyncio
    async def test_skips_duplicate_check_when_disabled(self, mock_client):
        executor = QueryExecutor(mock_client, batch_size=10, enable_duplicate_check=False)
        executor.check_record_exists_async = AsyncMock()
        executor.create_record_async = AsyncMock(return_value={"id": "1"})

        batch = [{"title": "Story 1"}, {"title": "Story 2"}]
        success, error, failed = await executor.upload_batch_async(batch, "Story", "title", False)

        executor.check_record_exists_async.assert_not_called()
        assert executor.create_record_async.call_count == 2
        assert success == 2
        assert error == 0
        assert failed == []

    @pytest.mark.asyncio
    async def test_runs_duplicate_check_when_enabled(self, mock_client):
        executor = QueryExecutor(mock_client, batch_size=10, enable_duplicate_check=True)
        record = {"title": "Story 1"}
        executor.check_record_exists_async = AsyncMock(return_value=record)
        executor.create_record_async = AsyncMock(return_value={"id": "1"})

        success, error, failed = await executor.upload_batch_async([record], "Story", "title", False)

        executor.check_record_exists_async.assert_called_once()
        assert success == 1
        assert error == 0

    @pytest.mark.asyncio
    async def test_duplicate_still_skipped_when_check_enabled(self, mock_client):
        executor = QueryExecutor(mock_client, batch_size=10, enable_duplicate_check=True)
        executor.check_record_exists_async = AsyncMock(return_value=None)  # duplicate found
        executor.create_record_async = AsyncMock()

        success, error, failed = await executor.upload_batch_async([{"title": "Story 1"}], "Story", "title", False)

        executor.create_record_async.assert_not_called()
        assert success == 0
        assert error == 1


class TestBuildForeignKeyLookups:
    """Test build_foreign_key_lookups method"""

    def test_builds_lookup_cache_for_id_fields(self, executor):
        import pandas as pd

        df = pd.DataFrame({"photographer": ["John Doe", "Jane Smith"]})
        model_structure = {"fields": [{"name": "photographerId", "is_id": True, "related_model": "Reporter"}]}

        executor.get_primary_field_name = MagicMock(return_value=("name", False, "String"))
        executor.get_records = MagicMock(
            return_value=[
                {"id": "1", "name": "John Doe"},
                {"id": "2", "name": "Jane Smith"},
            ]
        )

        result = executor.build_foreign_key_lookups(df, model_structure)

        assert "Reporter" in result
        assert result["Reporter"]["lookup"]["John Doe"] == "1"
        assert result["Reporter"]["lookup"]["Jane Smith"] == "2"
        assert result["Reporter"]["primary_field"] == "name"

    def test_skips_non_id_fields(self, executor):
        import pandas as pd

        df = pd.DataFrame({"title": ["Story 1"]})
        model_structure = {"fields": [{"name": "title", "is_id": False}]}

        result = executor.build_foreign_key_lookups(df, model_structure)

        assert result == {}

    def test_skips_fields_not_in_dataframe(self, executor):
        import pandas as pd

        df = pd.DataFrame({"title": ["Story 1"]})
        model_structure = {"fields": [{"name": "photographerId", "is_id": True, "related_model": "Reporter"}]}

        result = executor.build_foreign_key_lookups(df, model_structure)

        assert result == {}

    def test_infers_related_model_from_field_name(self, executor):
        import pandas as pd

        df = pd.DataFrame({"author": ["Author One"]})
        model_structure = {"fields": [{"name": "authorId", "is_id": True}]}

        executor.get_primary_field_name = MagicMock(return_value=("name", False, "String"))
        executor.get_records = MagicMock(return_value=[{"id": "1", "name": "Author One"}])

        result = executor.build_foreign_key_lookups(df, model_structure)

        assert "Author" in result

    def test_handles_errors_gracefully(self, executor):
        import pandas as pd

        df = pd.DataFrame({"photographer": ["John"]})
        model_structure = {"fields": [{"name": "photographerId", "is_id": True, "related_model": "Reporter"}]}

        executor.get_primary_field_name = MagicMock(side_effect=Exception("Error"))

        result = executor.build_foreign_key_lookups(df, model_structure)

        assert result == {}

    def test_deduplicates_same_related_model(self, executor):
        import pandas as pd

        df = pd.DataFrame({"photographer": ["John"], "editor": ["Jane"]})
        model_structure = {
            "fields": [
                {"name": "photographerId", "is_id": True, "related_model": "Reporter"},
                {"name": "editorId", "is_id": True, "related_model": "Reporter"},
            ]
        }

        executor.get_primary_field_name = MagicMock(return_value=("name", False, "String"))
        executor.get_records = MagicMock(return_value=[{"id": "1", "name": "John"}])

        result = executor.build_foreign_key_lookups(df, model_structure)

        assert len(result) == 1
        assert "Reporter" in result
        executor.get_primary_field_name.assert_called_once()


class TestTeamScopedCreates:
    """Team-scoped models: submit via custom mutation + approve, or stamp editorGroups"""

    SUBMIT_ARGS = {"teamSlug": "String", "sequentialId": "Int!", "speciesId": "ID!"}

    @pytest.fixture
    def submit_scope(self):
        from amplify_excel_migrator.graphql.team_scope import TeamScope

        return TeamScope(
            submit_mutation="submitObservation",
            submit_args=self.SUBMIT_ARGS,
            review_mutation="reviewObservation",
            review_args={"id": "ID!"},
        )

    @pytest.fixture
    def team_executor(self, mock_client):
        executor = QueryExecutor(mock_client, batch_size=10, enable_duplicate_check=False)
        executor.team_resolver.slug_for = MagicMock(side_effect=lambda gid: {"g-isr": "ISRAEL"}.get(gid))
        return executor

    @pytest.mark.asyncio
    async def test_submit_sends_accepted_args_with_team_slug_then_reviews(self, team_executor, submit_scope):
        team_executor.client.request_async = AsyncMock(
            side_effect=[
                {"data": {"submitObservation": {"id": "obs-1", "sequentialId": 7}}},
                {"data": {"reviewObservation": {"id": "obs-1"}}},
            ]
        )
        record = {"sequentialId": 7, "speciesId": "sp-1", "groupId": "g-isr", "checkDate": "2024-01-01T00:00:00Z"}

        created = await team_executor.submit_record_async(
            MagicMock(), record, "Observation", "sequentialId", submit_scope
        )

        assert created == {"id": "obs-1", "sequentialId": 7}
        submit_call, review_call = team_executor.client.request_async.call_args_list
        _, submit_mutation, submit_variables, _ = submit_call.args
        assert "submitObservation(sequentialId: $sequentialId, speciesId: $speciesId, teamSlug: $teamSlug)" in (
            submit_mutation
        )
        assert "$sequentialId: Int!" in submit_mutation
        assert submit_variables == {"sequentialId": 7, "speciesId": "sp-1", "teamSlug": "ISRAEL"}
        _, review_mutation, review_variables, _ = review_call.args
        assert "reviewObservation(id: $id)" in review_mutation
        assert review_variables == {"id": "obs-1"}

    @pytest.mark.asyncio
    async def test_submit_without_review_mutation_does_not_review(self, team_executor, submit_scope):
        submit_scope.review_mutation = None
        team_executor.client.request_async = AsyncMock(
            return_value={"data": {"submitObservation": {"id": "obs-1", "sequentialId": 7}}}
        )

        await team_executor.submit_record_async(
            MagicMock(), {"sequentialId": 7, "groupId": "g-isr"}, "Observation", "sequentialId", submit_scope
        )

        assert team_executor.client.request_async.call_count == 1

    @pytest.mark.asyncio
    async def test_submit_returning_no_data_skips_review(self, team_executor, submit_scope):
        team_executor.client.request_async = AsyncMock(return_value={"data": {"submitObservation": None}})

        created = await team_executor.submit_record_async(
            MagicMock(), {"sequentialId": 7, "groupId": "g-isr"}, "Observation", "sequentialId", submit_scope
        )

        assert created is None
        assert team_executor.client.request_async.call_count == 1

    @pytest.mark.asyncio
    async def test_unresolvable_team_raises_before_any_request(self, team_executor, submit_scope):
        team_executor.client.request_async = AsyncMock()

        with pytest.raises(ValueError, match="g-unknown"):
            await team_executor.submit_record_async(
                MagicMock(), {"sequentialId": 7, "groupId": "g-unknown"}, "Observation", "sequentialId", submit_scope
            )

        team_executor.client.request_async.assert_not_called()

    @pytest.mark.asyncio
    async def test_review_error_raises_with_created_id(self, team_executor, submit_scope):
        team_executor.client.request_async = AsyncMock(
            side_effect=[
                {"data": {"submitObservation": {"id": "obs-1", "sequentialId": 7}}},
                Exception("Unauthorized"),
            ]
        )

        with pytest.raises(RuntimeError, match="Created Observation obs-1 but reviewObservation failed: Unauthorized"):
            await team_executor.submit_record_async(
                MagicMock(), {"sequentialId": 7, "groupId": "g-isr"}, "Observation", "sequentialId", submit_scope
            )

    @pytest.mark.asyncio
    async def test_review_without_data_raises(self, team_executor, submit_scope):
        team_executor.client.request_async = AsyncMock(
            side_effect=[
                {"data": {"submitObservation": {"id": "obs-1", "sequentialId": 7}}},
                {"data": {"reviewObservation": None}},
            ]
        )

        with pytest.raises(RuntimeError, match="no data returned"):
            await team_executor.submit_record_async(
                MagicMock(), {"sequentialId": 7, "groupId": "g-isr"}, "Observation", "sequentialId", submit_scope
            )

    @pytest.mark.asyncio
    async def test_batch_reports_review_failure_as_record_failure(self, team_executor, submit_scope):
        team_executor.client.request_async = AsyncMock(
            side_effect=[
                {"data": {"submitObservation": {"id": "obs-1", "sequentialId": 7}}},
                Exception("Unauthorized"),
            ]
        )

        success, error, failed = await team_executor.upload_batch_async(
            [{"sequentialId": 7, "groupId": "g-isr"}],
            "Observation",
            "sequentialId",
            True,
            team_scope=submit_scope,
        )

        assert (success, error) == (0, 1)
        assert failed[0]["primary_field_value"] == 7
        assert "obs-1" in failed[0]["error"]

    @pytest.mark.asyncio
    async def test_batch_stamps_editor_groups_for_stamp_scope(self, team_executor):
        from amplify_excel_migrator.graphql.team_scope import TeamScope

        team_executor.create_record_async = AsyncMock(return_value={"id": "scn-1"})

        success, _, _ = await team_executor.upload_batch_async(
            [{"name": "Blue shark", "groupId": "g-isr"}],
            "SpeciesCommonName",
            "name",
            False,
            team_scope=TeamScope(stamp_editor_groups=True),
        )

        assert success == 1
        sent = team_executor.create_record_async.call_args.args[1]
        assert sent["editorGroups"] == ["ISRAEL_USER", "ISRAEL_ADMIN"]

    @pytest.mark.asyncio
    async def test_batch_without_scope_creates_record_unchanged(self, team_executor):
        team_executor.create_record_async = AsyncMock(return_value={"id": "sp-1"})
        record = {"name": "Blue shark"}

        await team_executor.upload_batch_async([record], "Species", "name", False)

        assert team_executor.create_record_async.call_args.args[1] is record

    def test_upload_detects_scope_and_passes_it_to_batches(self, team_executor, caplog):
        team_executor.get_primary_field_name = MagicMock(return_value=("sequentialId", True, "Int"))
        team_executor.schema.get_mutation_args = MagicMock(
            side_effect=lambda name: {
                "submitObservation": self.SUBMIT_ARGS,
                "reviewObservation": {"id": "ID!"},
            }.get(name)
        )
        captured = {}

        async def fake_batch(*args):
            captured["team_scope"] = args[-1]
            return (1, 0, [])

        team_executor.upload_batch_async = fake_batch
        with caplog.at_level("WARNING"):
            team_executor.upload(
                [{"sequentialId": 1, "groupId": "g-isr", "checkedByUser": "a@b.c"}],
                "Observation",
                {"fields": [{"name": "sequentialId"}, {"name": "groupId"}]},
            )

        assert captured["team_scope"].submit_mutation == "submitObservation"
        assert "does not accept checkedByUser" in caplog.text

    def test_upload_passes_no_scope_for_plain_models(self, team_executor):
        team_executor.get_primary_field_name = MagicMock(return_value=("name", False, "String"))
        team_executor.schema.get_mutation_args = MagicMock(return_value=None)
        captured = {}

        async def fake_batch(*args):
            captured["team_scope"] = args[-1]
            return (1, 0, [])

        team_executor.upload_batch_async = fake_batch
        team_executor.upload([{"name": "Blue shark"}], "Species", {"fields": [{"name": "name"}]})

        assert captured["team_scope"] is None
