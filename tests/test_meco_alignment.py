"""Behaviour that depends on MECO's team permissions, review status and soft delete."""

import base64
import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from amplify_excel_migrator.cli import commands
from amplify_excel_migrator.client import AmplifyClient
from amplify_excel_migrator.data import DataTransformer
from amplify_excel_migrator.graphql import GraphQLClient, QueryExecutor
from amplify_excel_migrator.graphql.client import GraphQLError
from amplify_excel_migrator.graphql.team_scope import TeamScope
from amplify_excel_migrator.migration import MigrationOrchestrator, ProgressReporter
from amplify_excel_migrator.schema import FieldParser, SchemaIntrospector

DELETED_AT = "2026-10-01T00:00:00.000Z"


@pytest.fixture
def mock_client():
    return MagicMock(spec=GraphQLClient)


@pytest.fixture
def executor(mock_client):
    return QueryExecutor(mock_client, batch_size=10)


def _index_page(*items, next_token=None, query="listObservationBySequentialId"):
    return {"data": {query: {"items": list(items), "nextToken": next_token}}}


def _submit_scope(**overrides):
    values = dict(
        submit_mutation="submitObservation",
        submit_args={"teamSlug": "String", "sequentialId": "Int!"},
        review_mutation="reviewObservation",
        review_args={"id": "ID!"},
        status_fields=["reviewStatus", "deletedAt"],
    )
    values.update(overrides)
    return TeamScope(**values)


async def _upload_one(executor, *pages):
    executor.client.request_async = AsyncMock(side_effect=list(pages))
    executor._create_scoped_async = AsyncMock(return_value={"id": "new"})
    return await executor.upload_batch_async(
        [{"sequentialId": 7}], "Observation", "sequentialId", True, "Int", team_scope=_submit_scope()
    )


class TestExistingRecords:
    @pytest.mark.asyncio
    async def test_approved_record_is_skipped_without_failure(self, executor):
        success, _, failed = await _upload_one(executor, _index_page({"id": "1", "reviewStatus": "APPROVED"}))

        assert success == 0
        assert failed == []
        executor._create_scoped_async.assert_not_called()
        query = executor.client.request_async.call_args.args[1]
        assert "reviewStatus" in query and "deletedAt" in query

    @pytest.mark.asyncio
    async def test_unapproved_record_is_reported(self, executor):
        _, _, failed = await _upload_one(executor, _index_page({"id": "1", "reviewStatus": "NEW"}))

        executor._create_scoped_async.assert_not_called()
        assert len(failed) == 1
        assert "not approved" in failed[0]["error"]

    @pytest.mark.asyncio
    async def test_deleted_record_is_reported(self, executor):
        page = _index_page({"id": "1", "reviewStatus": "APPROVED", "deletedAt": DELETED_AT})

        _, _, failed = await _upload_one(executor, page)

        executor._create_scoped_async.assert_not_called()
        assert "deleted" in failed[0]["error"]

    @pytest.mark.asyncio
    async def test_match_on_a_later_page_is_found(self, executor):
        success, _, failed = await _upload_one(
            executor, _index_page(next_token="page-2"), _index_page({"id": "1", "reviewStatus": "APPROVED"})
        )

        assert (success, failed) == (0, [])
        executor._create_scoped_async.assert_not_called()
        assert executor.client.request_async.call_args.args[2]["nextToken"] == "page-2"

    @pytest.mark.asyncio
    async def test_review_failure_without_a_message_names_the_error(self, executor):
        executor.team_resolver.slug_for = MagicMock(return_value="ISRAEL")
        executor.client.request_async = AsyncMock(
            side_effect=[{"data": {"submitObservation": {"id": "obs-1"}}}, TimeoutError()]
        )

        with pytest.raises(RuntimeError, match="reviewObservation failed: TimeoutError"):
            await executor.submit_record_async(
                MagicMock(), {"sequentialId": 7, "groupId": "g"}, "Observation", "sequentialId", _submit_scope()
            )

    def test_team_scope_asks_for_the_status_fields_the_model_has(self, executor):
        executor.schema.get_mutation_args = MagicMock(
            side_effect=lambda name: ({"teamSlug": "String"} if name == "submitObservation" else {"id": "ID!"})
        )
        structure = {"fields": [{"name": "sequentialId"}, {"name": "reviewStatus"}, {"name": "deletedAt"}]}

        scope = executor._team_scope_for("Observation", structure, [])

        assert scope.status_fields == ["reviewStatus", "deletedAt"]

    def test_upload_without_identifying_field_reports_every_record(self, executor):
        executor.get_primary_field_name = MagicMock(return_value=("", False, "String"))

        _, _, failed = executor.upload([{"a": 1}, {"a": 2}], "MediaMediaLabel", {"fields": []})

        assert len(failed) == 2

    def test_skipped_count_reaches_the_result(self):
        uploader = MagicMock()
        uploader.upload_records.return_value = (1, 2, [])
        orchestrator = MigrationOrchestrator(MagicMock(), MagicMock(), MagicMock(), MagicMock(), uploader)
        plan = MagicMock(records=[{}, {}, {}], parsing_failures=[], sheet_name="Observation")

        assert orchestrator._execute_sheet(plan).skipped_count == 2

    def test_summary_shows_skipped(self, capsys):
        ProgressReporter.print_migration_summary(1, 1, {}, total_skipped=2)

        assert "already exist" in capsys.readouterr().out


class TestTeamDuplicateKeys:
    @pytest.mark.parametrize("existing_group, expected_creates", [("g-isr", 0), ("g-gre", 1)])
    def test_common_name_duplicates_are_per_team(self, executor, existing_group, expected_creates):
        executor.get_primary_field_name = MagicMock(return_value=("speciesId", True, "ID"))
        executor._team_scope_for = MagicMock(return_value=None)
        executor.client.request_async = AsyncMock(
            return_value=_index_page(
                {"id": "1", "groupId": existing_group, "name": "Karish"}, query="listSpeciesCommonNameBySpeciesId"
            )
        )
        executor.create_record_async = AsyncMock(return_value={"id": "new"})

        executor.upload(
            [{"speciesId": "sp", "groupId": "g-isr", "name": "Karish"}], "SpeciesCommonName", {"fields": []}
        )

        assert executor.create_record_async.call_count == expected_creates


class TestReadFailures:
    @pytest.mark.parametrize("method", ["list_records_by_field", "list_records_by_secondary_index"])
    def test_failure_on_a_later_page_raises(self, executor, method):
        first = {"data": {"listStory": {"items": [{"id": "1"}], "nextToken": "n"}}}
        first["data"]["listStoryByTitle"] = first["data"]["listStory"]
        executor._get_list_query_name = MagicMock(return_value="listStory")
        executor.client.request = MagicMock(side_effect=[first, None])

        with pytest.raises(GraphQLError, match="Story"):
            getattr(executor, method)("Story", "title")

    def test_model_without_id_is_not_asked_for_one(self):
        client = AmplifyClient("https://example.invalid/graphql")
        client._executor.get_model_structure = MagicMock(return_value={"fields": [{"name": "observationId"}]})
        client._executor.get_primary_field_name = MagicMock(return_value=("observationId", True, "ID"))
        client._executor.get_records = MagicMock(return_value=[])
        parser = MagicMock(metadata_fields={"id"})
        parser.parse_model_structure.return_value = {
            "fields": [{"name": "observationId", "is_scalar": False, "is_enum": False, "is_id": True}]
        }

        client.get_model_records("ObservationVersion", parser)

        assert client._executor.get_records.call_args.kwargs["fields"] == ["observationId"]


class TestExportFailures:
    def test_export_reports_models_it_could_not_read(self, tmp_path, capsys):
        args = MagicMock(model=["Reporter", "Site"], output=str(tmp_path / "out.xlsx"), all=False)
        records = ([{"name": "A"}], "name")

        with patch.object(commands, "ConfigManager") as config_class, patch.object(
            commands, "CognitoAuthProvider"
        ), patch.object(commands, "AmplifyClient") as client_class:
            config_class.return_value.load.return_value = {"username": "u"}
            client_class.return_value.get_model_records.side_effect = [records, GraphQLError("page 2 failed")]
            with pytest.raises(SystemExit) as exit_info:
                commands.cmd_export_data(args)

        assert exit_info.value.code == 1
        assert "Export is incomplete: Site" in capsys.readouterr().out


def _token(*groups):
    payload = base64.urlsafe_b64encode(json.dumps({"cognito:groups": list(groups)}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


class TestCallerTeam:
    def _executor(self, mock_client, token):
        mock_client.auth_provider = MagicMock()
        mock_client.auth_provider.get_id_token.return_value = token
        mock_client.request_async = AsyncMock(return_value={"data": {"submitObservation": {"id": "obs-1"}}})
        executor = QueryExecutor(mock_client)
        executor.team_resolver.slug_for = MagicMock(return_value="GREECE")
        return executor

    async def _submit(self, executor):
        return await executor.submit_record_async(
            MagicMock(),
            {"sequentialId": 7, "groupId": "g"},
            "Observation",
            "sequentialId",
            _submit_scope(review_mutation=None),
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("groups", [("ISRAEL_ADMIN",), ("GREECE_ADMIN", "ISRAEL_USER")])
    async def test_rejects_rows_mecos_would_not_save_for_that_team(self, mock_client, groups):
        executor = self._executor(mock_client, _token(*groups))

        with pytest.raises(ValueError, match="SUPER_ADMINS"):
            await self._submit(executor)

        mock_client.request_async.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("groups", [("SUPER_ADMINS",), ("GREECE_USER", "GREECE_ADMIN")])
    async def test_allows_super_admins_and_the_callers_own_team(self, mock_client, groups):
        executor = self._executor(mock_client, _token(*groups))

        assert await self._submit(executor) == {"id": "obs-1"}


class TestSoftDeletedForeignKeys:
    def test_deleted_rows_are_not_linked(self, executor):
        executor.get_model_structure = MagicMock(return_value={"fields": [{"name": "deletedAt"}]})
        executor.get_primary_field_name = MagicMock(return_value=("sequentialId", True, "Int"))
        executor.get_records = MagicMock(
            return_value=[
                {"id": "live", "sequentialId": 5},
                {"id": "gone", "sequentialId": 5, "deletedAt": DELETED_AT},
                {"id": "gone-only", "sequentialId": 6, "deletedAt": DELETED_AT},
            ]
        )
        structure = {"fields": [{"name": "observationId", "is_id": True, "related_model": "Observation"}]}

        cache = executor.build_foreign_key_lookups(pd.DataFrame({"observation": [5]}), structure)

        assert cache["Observation"]["lookup"] == {"5": "live"}
        assert "deletedAt" in executor.get_records.call_args.kwargs["fields"]


class TestCompositeIndex:
    def test_uses_the_partition_key_as_a_plain_field(self, mock_client):
        introspector = SchemaIntrospector(mock_client)
        introspector.get_model_structure = MagicMock(
            return_value={"fields": [{"name": "listIndividualByLastNameAndFirstName"}]}
        )
        structure = {
            "fields": [
                {"name": "firstName", "type": "String", "is_required": True, "is_scalar": True},
                {"name": "lastName", "type": "String", "is_required": True, "is_scalar": True},
            ]
        }

        assert introspector.get_primary_field_name("Individual", structure) == ("lastName", False, "String")

    def test_individuals_are_duplicates_only_when_both_names_match(self, executor):
        executor.get_primary_field_name = MagicMock(return_value=("lastName", False, "String"))
        executor._team_scope_for = MagicMock(return_value=None)
        executor.upload_batch_async = AsyncMock(return_value=(1, 0, []))

        executor.upload([{"firstName": "A", "lastName": "B"}], "Individual", {"fields": []})

        assert executor.upload_batch_async.call_args.args[5] == ["firstName"]


class TestCallMutation:
    def test_sends_declared_argument_types(self, executor):
        executor.schema.get_mutation_args = MagicMock(return_value={"id": "ID!", "countryId": "ID", "date": "AWSDate"})
        executor.client.request = MagicMock(return_value={"data": {"updateObservationContent": {"id": "o"}}})

        result = executor.call_mutation("updateObservationContent", {"id": "o", "countryId": "c"})

        assert result == {"id": "o"}
        mutation, variables = executor.client.request.call_args.args
        assert "$id: ID!, $countryId: ID" in mutation
        assert variables == {"id": "o", "countryId": "c"}

    @pytest.mark.parametrize("args", [None, {"id": "ID!"}])
    def test_refuses_unknown_mutation_or_argument(self, executor, args):
        executor.schema.get_mutation_args = MagicMock(return_value=args)

        assert executor.call_mutation("updateObservationContent", {"id": "o", "countryId": "c"}) is None
        executor.client.request.assert_not_called()


class TestDateTimes:
    @pytest.mark.parametrize(
        "value, expected",
        [
            ("2024-03-05T10:30:00Z", "2024-03-05T10:30:00.000Z"),
            ("2024-03-05T10:30:00+02:00", "2024-03-05T08:30:00.000Z"),
            ("2024-03-05", "2024-03-05T00:00:00.000Z"),
            ("05/03/2024", "2024-03-05T00:00:00.000Z"),
            ("05/03/2024 10:30", "2024-03-05T10:30:00.000Z"),
            (datetime(2024, 3, 5, 10, 30), "2024-03-05T10:30:00.000Z"),
        ],
    )
    def test_datetime_keeps_the_time(self, value, expected):
        field = {"name": "entryDate", "type": "AWSDateTime"}

        assert FieldParser().parse_field_input(field, "entryDate", value) == expected

    def test_unparseable_datetime_is_rejected(self):
        field = {"name": "entryDate", "type": "AWSDateTime"}

        assert FieldParser().parse_field_input(field, "entryDate", "not a date") is None


class TestFailedRowExport:
    def test_failure_keeps_its_own_row_when_rows_share_the_primary_value(self):
        excel_reader = MagicMock()
        excel_reader.read_all_sheets.return_value = {
            "SpeciesCommonName": pd.DataFrame({"code": ["sp-1", "sp-1"], "name": ["first", "second"]})
        }
        amplify_client = MagicMock()
        amplify_client.get_primary_field_name.return_value = ("code", True, "String")
        amplify_client.build_foreign_key_lookups.return_value = {}
        field_parser = FieldParser()
        field_parser.parse_model_structure = MagicMock(
            return_value={"fields": [{**_sub_field(name), "is_id": False} for name in ("code", "name")]}
        )
        uploader = MagicMock()
        uploader.upload_records.side_effect = lambda records, *_: (
            1,
            1,
            [{"primary_field": "code", "primary_field_value": "sp-1", "error": "boom", "record": records[0]}],
        )
        orchestrator = MigrationOrchestrator(
            excel_reader, DataTransformer(field_parser), amplify_client, field_parser, uploader
        )

        result = orchestrator.execute(orchestrator.build_plan())

        assert result.all_failures()[0].original_row["name"] == "first"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing_step", ["check_record_exists_async", "_create_scoped_async"])
    async def test_upload_failures_carry_their_record(self, executor, failing_step):
        record = {"title": "a"}
        executor.check_record_exists_async = AsyncMock(return_value=record)
        executor._create_scoped_async = AsyncMock(return_value={"id": "1"})
        setattr(executor, failing_step, AsyncMock(side_effect=RuntimeError("boom")))

        _, _, failed = await executor.upload_batch_async([record], "Story", "title", False)

        assert failed[0]["record"] is record


def _sub_field(name, type_name="String", required=False):
    return {
        "name": name,
        "type": type_name,
        "is_required": required,
        "is_list": False,
        "is_scalar": True,
        "is_enum": False,
    }


GROUP_FIELD = {
    "name": "individualGroups",
    "type": "IndividualGroup",
    "is_id": False,
    "is_required": False,
    "is_custom_type": True,
    "custom_type_fields": [_sub_field("stage"), _sub_field("diskLength", "Float"), _sub_field("count", "Int")],
}


class TestCustomTypeColumns:
    def _groups(self, row):
        return DataTransformer(FieldParser()).parse_input(row, GROUP_FIELD, {})

    def test_dotted_columns_are_read(self):
        row = {"individualGroups.stage": "ADULT", "individualGroups.count": 2, "count": 9}

        assert self._groups(row) == [{"stage": "ADULT", "count": 2}]

    def test_parent_columns_are_ignored_once_dotted_columns_exist(self):
        assert self._groups({"individualGroups.stage": "ADULT", "count": 9}) == [{"stage": "ADULT"}]

    def test_blank_dotted_columns_mean_no_group(self):
        assert self._groups({"individualGroups.stage": None, "count": 9}) is None

    def test_bare_columns_still_work(self):
        assert self._groups({"stage": "ADULT", "count": 2}) == [{"stage": "ADULT", "count": 2}]

    def test_unknown_dotted_column_is_an_error(self):
        with pytest.raises(ValueError, match="individualGroups.stge"):
            self._groups({"individualGroups.stge": "ADULT"})

    def test_single_column_with_a_value_is_an_error(self):
        with pytest.raises(ValueError, match="individualGroups"):
            self._groups({"individualGroups": "[{'stage': 'ADULT'}]", "count": 9})

    @pytest.mark.parametrize("header", ["individualGroups.stage", "individualGroups.diskLength"])
    def test_header_renaming_keeps_dotted_names(self, header):
        assert DataTransformer.to_camel_case(header) == header
