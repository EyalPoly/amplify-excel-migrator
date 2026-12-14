"""Tests for the headless MigrationOrchestrator (plan/execute)."""

import pytest
from unittest.mock import MagicMock
import pandas as pd

from amplify_excel_migrator.data.transformer import DataTransformer
from amplify_excel_migrator.schema import FieldParser
from amplify_excel_migrator.migration.orchestrator import MigrationOrchestrator
from amplify_excel_migrator.migration.models import RecordFailure, FieldError, FkLink, NewRecordShape


@pytest.fixture
def mock_excel_reader():
    reader = MagicMock()
    reader.file_path = "/path/to/test.xlsx"
    return reader


@pytest.fixture
def mock_data_transformer():
    return MagicMock()


@pytest.fixture
def mock_amplify_client():
    return MagicMock()


@pytest.fixture
def mock_batch_uploader():
    return MagicMock()


@pytest.fixture
def mock_field_parser():
    return MagicMock()


@pytest.fixture
def orchestrator(
    mock_excel_reader,
    mock_data_transformer,
    mock_amplify_client,
    mock_field_parser,
    mock_batch_uploader,
):
    return MigrationOrchestrator(
        excel_reader=mock_excel_reader,
        data_transformer=mock_data_transformer,
        amplify_client=mock_amplify_client,
        field_parser=mock_field_parser,
        batch_uploader=mock_batch_uploader,
    )


class TestBuildPlan:
    def test_builds_ready_sheet_with_record_count(self, orchestrator, mock_excel_reader):
        df = pd.DataFrame({"name": ["a", "b"]})
        mock_excel_reader.read_all_sheets.return_value = {"Reporter": df}
        orchestrator._get_parsed_model_structure = MagicMock(return_value={"fields": []})
        orchestrator._transform_rows_to_records = MagicMock(
            return_value=([{"name": "a"}, {"name": "b"}], {"a": {"name": "a"}}, [])
        )

        plan = orchestrator.build_plan()

        assert len(plan.sheets) == 1
        sheet = plan.sheets[0]
        assert sheet.sheet_name == "Reporter"
        assert sheet.status == "ready"
        assert sheet.record_count == 2
        assert sheet.total_rows == 2

    def test_captures_parsing_failures_in_plan(self, orchestrator, mock_excel_reader):
        df = pd.DataFrame({"name": ["a"]})
        mock_excel_reader.read_all_sheets.return_value = {"Reporter": df}
        failure = RecordFailure("name", "a", "bad", {"name": "a"})
        orchestrator._get_parsed_model_structure = MagicMock(return_value={"fields": []})
        orchestrator._transform_rows_to_records = MagicMock(return_value=([], {}, [failure]))

        plan = orchestrator.build_plan()

        assert plan.sheets[0].parsing_failures == [failure]

    def test_threads_field_errors_onto_record_failure(self, orchestrator, mock_amplify_client, mock_data_transformer):
        fe = FieldError(
            column="species", value="#REF!", kind="fk_not_found", message="'species': '#REF!' does not exist"
        )
        mock_amplify_client.get_primary_field_name = MagicMock(return_value=("name", False, "String"))
        mock_amplify_client.build_foreign_key_lookups = MagicMock(return_value={})
        mock_data_transformer.to_camel_case = lambda s: s
        mock_data_transformer.transform_rows_to_records = MagicMock(
            return_value=(
                [],
                {},
                [
                    {
                        "primary_field": "name",
                        "primary_field_value": "r1",
                        "error": "Parsing error: 'species': '#REF!' does not exist",
                        "field_errors": [fe],
                        "original_row": {"name": "r1"},
                    }
                ],
            )
        )

        records, row_dict, failures = orchestrator._transform_rows_to_records(
            pd.DataFrame({"name": ["r1"]}), {"fields": []}, "Reporter"
        )

        assert failures[0].field_errors == [fe]
        assert failures[0].error == "Parsing error: 'species': '#REF!' does not exist"

    def test_marks_sheet_skipped_when_model_not_found(self, orchestrator, mock_excel_reader):
        df = pd.DataFrame({"name": ["a"]})
        mock_excel_reader.read_all_sheets.return_value = {"Unknown": df}
        orchestrator._get_parsed_model_structure = MagicMock(
            side_effect=ValueError("Introspection result cannot be empty")
        )

        plan = orchestrator.build_plan()

        sheet = plan.sheets[0]
        assert sheet.status == "skipped"
        assert "Introspection result cannot be empty" in sheet.skip_reason
        assert sheet.record_count == 0

    def test_does_not_upload_during_planning(self, orchestrator, mock_excel_reader, mock_batch_uploader):
        df = pd.DataFrame({"name": ["a"]})
        mock_excel_reader.read_all_sheets.return_value = {"Reporter": df}
        orchestrator._get_parsed_model_structure = MagicMock(return_value={"fields": []})
        orchestrator._transform_rows_to_records = MagicMock(return_value=([{"name": "a"}], {}, []))

        orchestrator.build_plan()

        mock_batch_uploader.upload_records.assert_not_called()

    def test_does_not_mutate_input_frames(
        self, orchestrator, mock_excel_reader, mock_amplify_client, mock_data_transformer
    ):
        df = pd.DataFrame({"Reporter Name": ["a"], "ERROR": ["x"]})
        original = df.copy()
        mock_excel_reader.read_all_sheets.return_value = {"Reporter": df}
        orchestrator._get_parsed_model_structure = MagicMock(return_value={"fields": []})
        mock_amplify_client.get_primary_field_name = MagicMock(return_value=("name", False, "String"))
        mock_amplify_client.build_foreign_key_lookups = MagicMock(return_value={})
        mock_data_transformer.to_camel_case = lambda s: s.replace(" ", "").lower()
        mock_data_transformer.transform_rows_to_records = MagicMock(return_value=([], {}, []))

        orchestrator.build_plan()

        pd.testing.assert_frame_equal(df, original)


def _ready_sheet_plan(sheet_name="Reporter", records=None, parsing_failures=None, row_dict=None):
    from amplify_excel_migrator.migration.models import SheetPlan

    records = records if records is not None else [{"name": "a"}]
    return SheetPlan(
        sheet_name=sheet_name,
        status="ready",
        skip_reason=None,
        total_rows=len(records) + (len(parsing_failures) if parsing_failures else 0),
        record_count=len(records),
        records=records,
        parsing_failures=parsing_failures or [],
        parsed_model_structure={"fields": []},
        row_dict_by_primary=row_dict or {},
    )


class TestExecute:
    def test_uploads_selected_sheet_and_counts_success(self, orchestrator, mock_batch_uploader):
        from amplify_excel_migrator.migration.models import MigrationPlan

        plan = MigrationPlan(sheets=[_ready_sheet_plan(records=[{"name": "a"}, {"name": "b"}])])
        mock_batch_uploader.upload_records.return_value = (2, 0, [])

        result = orchestrator.execute(plan, selected_sheets={"Reporter"})

        assert result.total_success == 2
        assert result.sheets[0].success_count == 2
        mock_batch_uploader.upload_records.assert_called_once_with(
            [{"name": "a"}, {"name": "b"}], "Reporter", {"fields": []}
        )

    def test_skips_unselected_sheets(self, orchestrator, mock_batch_uploader):
        from amplify_excel_migrator.migration.models import MigrationPlan

        plan = MigrationPlan(sheets=[_ready_sheet_plan("Reporter"), _ready_sheet_plan("Article")])
        mock_batch_uploader.upload_records.return_value = (1, 0, [])

        result = orchestrator.execute(plan, selected_sheets={"Reporter"})

        assert [s.sheet_name for s in result.sheets] == ["Reporter"]
        assert mock_batch_uploader.upload_records.call_count == 1

    def test_none_selection_uploads_all_ready_sheets(self, orchestrator, mock_batch_uploader):
        from amplify_excel_migrator.migration.models import MigrationPlan

        plan = MigrationPlan(sheets=[_ready_sheet_plan("Reporter"), _ready_sheet_plan("Article")])
        mock_batch_uploader.upload_records.return_value = (1, 0, [])

        result = orchestrator.execute(plan)

        assert {s.sheet_name for s in result.sheets} == {"Reporter", "Article"}

    def test_empty_selection_uploads_nothing(self, orchestrator, mock_batch_uploader):
        from amplify_excel_migrator.migration.models import MigrationPlan

        plan = MigrationPlan(sheets=[_ready_sheet_plan("Reporter")])

        result = orchestrator.execute(plan, selected_sheets=set())

        assert result.sheets == []
        assert result.total_success == 0
        mock_batch_uploader.upload_records.assert_not_called()

    def test_skipped_sheets_are_never_executed(self, orchestrator, mock_batch_uploader):
        from amplify_excel_migrator.migration.models import MigrationPlan, SheetPlan

        skipped = SheetPlan(
            sheet_name="Unknown",
            status="skipped",
            skip_reason="x",
            total_rows=1,
            record_count=0,
            records=[],
            parsing_failures=[],
            parsed_model_structure=None,
            row_dict_by_primary={},
        )
        plan = MigrationPlan(sheets=[skipped])

        result = orchestrator.execute(plan)

        assert result.sheets == []
        mock_batch_uploader.upload_records.assert_not_called()

    def test_merges_parsing_and_upload_failures(self, orchestrator, mock_batch_uploader):
        from amplify_excel_migrator.migration.models import MigrationPlan

        parse_failure = RecordFailure("name", "p1", "parse error", {"name": "p1"})
        sheet = _ready_sheet_plan(
            records=[{"name": "u1"}],
            parsing_failures=[parse_failure],
            row_dict={"u1": {"name": "u1"}},
        )
        plan = MigrationPlan(sheets=[sheet])
        mock_batch_uploader.upload_records.return_value = (
            0,
            1,
            [{"primary_field": "name", "primary_field_value": "u1", "error": "upload error"}],
        )

        result = orchestrator.execute(plan)

        failures = result.sheets[0].failures
        assert [f.error for f in failures] == ["parse error", "upload error"]
        assert failures[1].original_row == {"name": "u1"}


class TestTransformRowsToRecords:
    def test_returns_parse_failures_as_record_failures(self, orchestrator, mock_data_transformer):
        df = pd.DataFrame({"name": ["Test"]})
        parsed_model = {"fields": []}
        failed_rows = [
            {
                "primary_field": "name",
                "primary_field_value": "Test",
                "error": "Transform error",
                "original_row": {"name": "Test"},
            }
        ]
        orchestrator.amplify_client.get_primary_field_name = MagicMock(return_value=("name", False, "String"))
        orchestrator.amplify_client.build_foreign_key_lookups = MagicMock(return_value={})
        mock_data_transformer.transform_rows_to_records = MagicMock(return_value=([], {}, failed_rows))

        records, row_dict, parsing_failures = orchestrator._transform_rows_to_records(df, parsed_model, "TestSheet")

        assert records == []
        assert len(parsing_failures) == 1
        assert parsing_failures[0].error == "Transform error"
        assert parsing_failures[0].original_row == {"name": "Test"}

    def test_builds_foreign_key_lookups(self, orchestrator, mock_amplify_client):
        df = pd.DataFrame({"name": ["Test"]})
        parsed_model = {"fields": []}
        orchestrator.data_transformer.to_camel_case = lambda s: s
        orchestrator.amplify_client.get_primary_field_name = MagicMock(return_value=("name", False, "String"))
        mock_amplify_client.build_foreign_key_lookups = MagicMock(return_value={"Reporter": {}})
        orchestrator.data_transformer.transform_rows_to_records = MagicMock(return_value=([], {}, []))

        orchestrator._transform_rows_to_records(df, parsed_model, "TestSheet")

        mock_amplify_client.build_foreign_key_lookups.assert_called_once()
        passed_df, passed_model = mock_amplify_client.build_foreign_key_lookups.call_args[0]
        pd.testing.assert_frame_equal(passed_df, df)
        assert passed_df is not df  # planning works on a copy, never the caller's frame
        assert passed_model is parsed_model


def _transform(orchestrator, mock_amplify_client, lookups):
    orchestrator.data_transformer.to_camel_case = lambda s: s
    orchestrator.amplify_client.get_primary_field_name = MagicMock(return_value=("name", False, "String"))
    mock_amplify_client.build_foreign_key_lookups = MagicMock(return_value=lookups)
    orchestrator.data_transformer.transform_rows_to_records = MagicMock(return_value=([], {}, []))
    orchestrator._transform_rows_to_records(pd.DataFrame({"name": ["Test"]}), {"fields": []}, "TestSheet")


def test_orchestrator_exposes_the_looked_up_record_names(orchestrator, mock_amplify_client):
    assert orchestrator.record_names("Reporter") == {}

    _transform(orchestrator, mock_amplify_client, {"Reporter": {"lookup": {"Ran Golan": "id-1"}}, "Site": {}})

    assert orchestrator.record_names("Reporter") == {"Ran Golan": "id-1"}
    assert orchestrator.record_names("Site") == {}
    assert orchestrator.record_names("Unknown") == {}


def test_record_names_are_refreshed_on_every_lookup(orchestrator, mock_amplify_client):
    _transform(orchestrator, mock_amplify_client, {"Reporter": {"lookup": {"Ran Golan": "id-1"}}})
    _transform(orchestrator, mock_amplify_client, {"Reporter": {"lookup": {"Naama Alon": "id-2"}}})

    assert orchestrator.record_names("Reporter") == {"Naama Alon": "id-2"}


def test_plan_lists_linked_fk_values_grouped_by_column_most_rows_first(
    mock_excel_reader, mock_amplify_client, mock_batch_uploader
):
    orchestrator = MigrationOrchestrator(
        excel_reader=mock_excel_reader,
        data_transformer=DataTransformer(FieldParser()),
        amplify_client=mock_amplify_client,
        field_parser=FieldParser(),
        batch_uploader=mock_batch_uploader,
    )
    fk = {"is_id": True, "is_required": True, "is_list": False, "is_scalar": True, "type": "ID"}
    parsed_model = {
        "fields": [
            {**fk, "name": "reporterId", "related_model": "Reporter"},
            {**fk, "name": "photographerId", "related_model": "Photographer"},
        ]
    }
    mock_excel_reader.read_all_sheets.return_value = {
        "Sighting": pd.DataFrame(
            {
                "reporter": ["dana levi", "Dana Levi", "Dana Levi"],
                "photographer": ["MERON SEGEV", "meron segev", "meron segev"],
            }
        )
    }
    orchestrator._get_parsed_model_structure = MagicMock(return_value=parsed_model)
    mock_amplify_client.get_primary_field_name.return_value = ("reporter", False, "ID")
    mock_amplify_client.build_foreign_key_lookups.return_value = {
        "Reporter": {"lookup": {"Dana Levi": "r-1"}},
        "Photographer": {"lookup": {"Meron Segev": "p-1"}},
    }

    links = orchestrator.build_plan().sheets[0].fk_links

    assert links == [
        FkLink("photographer", "meron segev", "Meron Segev", 2),
        FkLink("photographer", "MERON SEGEV", "Meron Segev", 1),
        FkLink("reporter", "dana levi", "Dana Levi", 1),
    ]
    assert str(links[0]) == "photographer: 'meron segev' → 'Meron Segev' (2 rows)"
    assert str(links[1]) == "photographer: 'MERON SEGEV' → 'Meron Segev' (1 row)"


class TestGetParsedModelStructure:
    def test_gets_model_structure_from_client(self, orchestrator, mock_amplify_client):
        mock_amplify_client.get_model_structure.return_value = {"fields": [{"name": "id"}]}
        orchestrator.field_parser.parse_model_structure = MagicMock(return_value={"fields": [{"name": "id"}]})

        orchestrator._get_parsed_model_structure("TestModel")

        mock_amplify_client.get_model_structure.assert_called_once_with("TestModel")

    def test_embeds_custom_type_sub_fields_into_field(self, orchestrator, mock_amplify_client, mock_field_parser):
        mock_amplify_client.get_model_structure.side_effect = [{"name": "Observation"}, {"name": "IndividualGroup"}]
        mock_field_parser.parse_model_structure.side_effect = [
            {
                "name": "Observation",
                "fields": [
                    {"name": "individualGroups", "type": "IndividualGroup", "is_custom_type": True},
                    {"name": "date", "type": "AWSDate", "is_custom_type": False},
                ],
            },
            {"name": "IndividualGroup", "fields": [{"name": "length", "type": "Float", "is_required": False}]},
        ]

        result = orchestrator._get_parsed_model_structure("Observation")

        groups_field = next(f for f in result["fields"] if f["name"] == "individualGroups")
        assert groups_field["custom_type_fields"] == [{"name": "length", "type": "Float", "is_required": False}]

    def test_raises_clear_error_when_custom_type_not_in_schema(
        self, orchestrator, mock_amplify_client, mock_field_parser
    ):
        mock_amplify_client.get_model_structure.return_value = {"name": "Observation"}
        mock_field_parser.parse_model_structure.side_effect = [
            {
                "name": "Observation",
                "fields": [{"name": "individualGroups", "type": "IndividualGroup", "is_custom_type": True}],
            },
            ValueError("Introspection result cannot be empty"),
        ]

        with pytest.raises(ValueError, match="IndividualGroup"):
            orchestrator._get_parsed_model_structure("Observation")


def _scalar(name, required=True, **extra):
    return {"name": name, "type": "String", "is_required": required, "is_scalar": True, **extra}


class TestNewRecordShape:
    @pytest.fixture(autouse=True)
    def reporter_model(self, mock_amplify_client, mock_field_parser):
        mock_field_parser.metadata_fields = FieldParser().metadata_fields
        mock_amplify_client.get_primary_field_name.return_value = ("name", False, "String")
        mock_amplify_client.is_team_scoped.return_value = False

    def _shape(self, orchestrator, mock_field_parser, *fields):
        mock_field_parser.parse_model_structure.return_value = {"name": "Reporter", "fields": list(fields)}
        return orchestrator.new_record_shape("Reporter")

    def test_new_record_shape_for_a_model_needing_only_its_name(self, orchestrator, mock_field_parser):
        shape = self._shape(
            orchestrator, mock_field_parser, _scalar("id"), _scalar("name"), _scalar("email", required=False)
        )

        assert shape == NewRecordShape("name", None)

    def test_new_record_shape_carries_the_team_model_when_group_is_required(self, orchestrator, mock_field_parser):
        shape = self._shape(orchestrator, mock_field_parser, _scalar("name"), _scalar("groupId", related_model="Team"))

        assert shape == NewRecordShape("name", "Team")

    def test_new_record_shape_assumes_the_group_model_when_the_team_field_names_none(
        self, orchestrator, mock_field_parser
    ):
        shape = self._shape(orchestrator, mock_field_parser, _scalar("name"), _scalar("groupId"))

        assert shape == NewRecordShape("name", "Group")

    def test_new_record_shape_ignores_an_optional_group(self, orchestrator, mock_field_parser):
        shape = self._shape(orchestrator, mock_field_parser, _scalar("name"), _scalar("groupId", required=False))

        assert shape == NewRecordShape("name", None)

    def test_new_record_shape_needs_the_team_of_a_team_scoped_model_even_when_the_group_is_optional(
        self, orchestrator, mock_amplify_client, mock_field_parser
    ):
        mock_amplify_client.is_team_scoped.return_value = True

        shape = self._shape(orchestrator, mock_field_parser, _scalar("name"), _scalar("groupId", required=False))

        assert shape == NewRecordShape("name", "Group")

    def test_new_record_shape_is_none_for_a_team_scoped_model_with_no_group_field(
        self, orchestrator, mock_amplify_client, mock_field_parser
    ):
        mock_amplify_client.is_team_scoped.return_value = True

        assert self._shape(orchestrator, mock_field_parser, _scalar("name")) is None

    def test_new_record_shape_is_none_when_another_field_is_required(self, orchestrator, mock_field_parser):
        assert self._shape(orchestrator, mock_field_parser, _scalar("name"), _scalar("phone")) is None

    def test_new_record_shape_is_none_without_a_primary_field(
        self, orchestrator, mock_amplify_client, mock_field_parser
    ):
        mock_amplify_client.get_primary_field_name.return_value = ("", False, "String")

        assert self._shape(orchestrator, mock_field_parser, _scalar("name", required=False)) is None

    def test_new_record_shape_is_none_when_the_model_cannot_be_read(self, orchestrator, mock_amplify_client):
        mock_amplify_client.get_model_structure.side_effect = ValueError("no such model")

        assert orchestrator.new_record_shape("Reporter") is None


class TestCreateRecord:
    PARSED = {"name": "Reporter", "fields": [_scalar("name")]}

    @pytest.fixture(autouse=True)
    def reporter_model(self, mock_field_parser):
        mock_field_parser.parse_model_structure.return_value = self.PARSED

    def test_create_record_uploads_through_the_batch_uploader_and_forgets_the_cache(
        self, orchestrator, mock_amplify_client, mock_batch_uploader
    ):
        mock_batch_uploader.upload_records.return_value = (1, 0, [])

        assert orchestrator.create_record("Reporter", {"name": "New Person"}) is None
        mock_batch_uploader.upload_records.assert_called_once_with([{"name": "New Person"}], "Reporter", self.PARSED)
        mock_amplify_client.forget_records.assert_called_once_with("Reporter")

    def test_create_record_counts_an_existing_record_as_success(
        self, orchestrator, mock_amplify_client, mock_batch_uploader
    ):
        # The uploader reports a skipped duplicate as one "error" with no failed record.
        mock_batch_uploader.upload_records.return_value = (0, 1, [])

        assert orchestrator.create_record("Reporter", {"name": "New Person"}) is None
        mock_amplify_client.forget_records.assert_called_once_with("Reporter")

    def test_create_record_returns_the_upload_error(self, orchestrator, mock_amplify_client, mock_batch_uploader):
        failed = {"primary_field": "name", "primary_field_value": "New Person", "error": "denied"}
        mock_batch_uploader.upload_records.return_value = (0, 1, [failed])

        assert orchestrator.create_record("Reporter", {"name": "New Person"}) == "denied"
        mock_amplify_client.forget_records.assert_not_called()

    def test_create_record_returns_a_raised_error(self, orchestrator, mock_amplify_client, mock_batch_uploader):
        mock_batch_uploader.upload_records.side_effect = ValueError("needs SUPER_ADMINS")

        assert orchestrator.create_record("Reporter", {"name": "New Person"}) == "needs SUPER_ADMINS"
        mock_amplify_client.forget_records.assert_not_called()


class TestLookupNames:
    GROUP = {"name": "Group", "fields": [_scalar("name")]}

    def test_lookup_names_fetches_a_model_no_dry_run_has_looked_up(
        self, orchestrator, mock_amplify_client, mock_field_parser
    ):
        mock_field_parser.parse_model_structure.return_value = self.GROUP
        mock_amplify_client.build_model_lookup.return_value = {"lookup": {"Dolphins": "g-1"}, "primary_field": "name"}

        assert orchestrator.lookup_names("Group") == {"Dolphins": "g-1"}
        mock_amplify_client.build_model_lookup.assert_called_once_with("Group", self.GROUP)

    def test_lookup_names_uses_the_dry_run_lookup_when_there_is_one(self, orchestrator, mock_amplify_client):
        orchestrator._record_names = {"Group": {"Dolphins": "g-1"}}

        assert orchestrator.lookup_names("Group") == {"Dolphins": "g-1"}
        mock_amplify_client.build_model_lookup.assert_not_called()

    def test_lookup_names_is_empty_when_the_model_has_no_records(
        self, orchestrator, mock_amplify_client, mock_field_parser
    ):
        mock_field_parser.parse_model_structure.return_value = self.GROUP
        mock_amplify_client.build_model_lookup.return_value = None

        assert orchestrator.lookup_names("Group") == {}

    def test_lookup_names_is_empty_when_the_model_cannot_be_read(self, orchestrator, mock_amplify_client):
        mock_amplify_client.get_model_structure.side_effect = ValueError("no such model")

        assert orchestrator.lookup_names("Group") == {}
