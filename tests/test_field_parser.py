"""Tests for FieldParser class"""

import pytest
import pandas as pd
from datetime import time
from amplify_excel_migrator.schema import FieldParser


class TestExtractRelationshipInfo:
    """Test _extract_relationship_info method"""

    def test_extracts_belongsto_relationship(self):
        """Test extracting belongsTo relationship info"""
        parser = FieldParser()

        field = {
            "name": "photographer",
            "type": {"kind": "OBJECT", "name": "Reporter", "ofType": None},
            "args": [],
        }

        result = parser._extract_relationship_info(field)

        assert result is not None
        assert result["target_model"] == "Reporter"
        assert result["foreign_key"] == "photographerId"

    def test_extracts_with_non_null_wrapper(self):
        """Test extracting relationship with NON_NULL wrapper"""
        parser = FieldParser()

        field = {
            "name": "author",
            "type": {
                "kind": "NON_NULL",
                "name": None,
                "ofType": {"kind": "OBJECT", "name": "User", "ofType": None},
            },
            "args": [],
        }

        result = parser._extract_relationship_info(field)

        assert result is not None
        assert result["target_model"] == "User"
        assert result["foreign_key"] == "authorId"

    def test_extracts_from_all_fields(self):
        """Test that _extract_relationship_info filters out Connection types"""
        parser = FieldParser()

        # Connection types should be filtered out by _extract_relationship_info
        field = {
            "name": "posts",
            "type": {"kind": "OBJECT", "name": "ModelPostConnection", "ofType": None},
            "args": [],
        }

        result = parser._extract_relationship_info(field)

        # Connection types are filtered, so result should be None
        assert result is None


class TestParseModelStructure:
    """Test parse_model_structure method with belongsTo relationships"""

    def test_raises_value_error_on_empty_introspection(self):
        """Test that ValueError is raised when introspection result is empty"""
        parser = FieldParser()

        with pytest.raises(ValueError, match="Introspection result cannot be empty"):
            parser.parse_model_structure(None)

        with pytest.raises(ValueError, match="Introspection result cannot be empty"):
            parser.parse_model_structure({})

    def test_includes_all_fields_except_metadata(self):
        """Test that all fields except metadata and relationship objects are included"""
        parser = FieldParser()

        introspection_result = {
            "name": "Story",
            "kind": "OBJECT",
            "description": None,
            "fields": [
                {
                    "name": "id",
                    "type": {
                        "kind": "NON_NULL",
                        "name": None,
                        "ofType": {"kind": "SCALAR", "name": "ID"},
                    },
                    "description": None,
                },
                {
                    "name": "photographerId",
                    "type": {
                        "kind": "NON_NULL",
                        "name": None,
                        "ofType": {"kind": "SCALAR", "name": "ID"},
                    },
                    "description": None,
                },
                {
                    "name": "photographer",
                    "type": {"kind": "OBJECT", "name": "Reporter", "ofType": None},
                    "description": None,
                    "args": [],
                },
                {
                    "name": "title",
                    "type": {"kind": "SCALAR", "name": "String", "ofType": None},
                    "description": None,
                },
            ],
        }

        result = parser.parse_model_structure(introspection_result)

        field_names = [f["name"] for f in result["fields"]]

        # Should include all fields except metadata (id) and relationship objects (photographer)
        assert "photographerId" in field_names
        assert "photographer" not in field_names  # Relationship OBJECT fields are filtered
        assert "title" in field_names
        assert "id" not in field_names  # metadata filtered

    def test_adds_related_model_to_foreign_key(self):
        """Test that foreign key fields get related_model property"""
        parser = FieldParser()

        introspection_result = {
            "name": "Story",
            "kind": "OBJECT",
            "description": None,
            "fields": [
                {
                    "name": "photographerId",
                    "type": {
                        "kind": "NON_NULL",
                        "name": None,
                        "ofType": {"kind": "SCALAR", "name": "ID"},
                    },
                    "description": None,
                },
                {
                    "name": "photographer",
                    "type": {"kind": "OBJECT", "name": "Reporter", "ofType": None},
                    "description": None,
                    "args": [],
                },
            ],
        }

        result = parser.parse_model_structure(introspection_result)

        photographer_id_field = next(f for f in result["fields"] if f["name"] == "photographerId")

        assert "related_model" in photographer_id_field
        assert photographer_id_field["related_model"] == "Reporter"

    def test_handles_multiple_relationships(self):
        """Test handling multiple belongsTo relationships"""
        parser = FieldParser()

        introspection_result = {
            "name": "Story",
            "kind": "OBJECT",
            "description": None,
            "fields": [
                {
                    "name": "authorId",
                    "type": {"kind": "SCALAR", "name": "ID", "ofType": None},
                    "description": None,
                },
                {
                    "name": "author",
                    "type": {"kind": "OBJECT", "name": "User", "ofType": None},
                    "description": None,
                    "args": [],
                },
                {
                    "name": "editorId",
                    "type": {"kind": "SCALAR", "name": "ID", "ofType": None},
                    "description": None,
                },
                {
                    "name": "editor",
                    "type": {"kind": "OBJECT", "name": "User", "ofType": None},
                    "description": None,
                    "args": [],
                },
            ],
        }

        result = parser.parse_model_structure(introspection_result)

        field_names = [f["name"] for f in result["fields"]]

        # ID fields are included, relationship objects are filtered
        assert "authorId" in field_names
        assert "author" not in field_names  # Relationship objects are filtered
        assert "editorId" in field_names
        assert "editor" not in field_names  # Relationship objects are filtered

        # Check related_model properties on ID fields
        author_id_field = next(f for f in result["fields"] if f["name"] == "authorId")
        editor_id_field = next(f for f in result["fields"] if f["name"] == "editorId")

        assert author_id_field["related_model"] == "User"
        assert editor_id_field["related_model"] == "User"

    def test_preserves_custom_types(self):
        """Test that custom type OBJECT fields are preserved (not filtered)"""
        parser = FieldParser()

        introspection_result = {
            "name": "User",
            "kind": "OBJECT",
            "description": None,
            "fields": [
                {
                    "name": "name",
                    "type": {"kind": "SCALAR", "name": "String", "ofType": None},
                    "description": None,
                },
                {
                    "name": "addresses",
                    "type": {
                        "kind": "LIST",
                        "name": None,
                        "ofType": {"kind": "OBJECT", "name": "Address", "ofType": None},
                    },
                    "description": None,
                },
            ],
        }

        result = parser.parse_model_structure(introspection_result)

        field_names = [f["name"] for f in result["fields"]]

        # Custom type list should be preserved
        assert "addresses" in field_names
        addresses_field = next(f for f in result["fields"] if f["name"] == "addresses")
        assert addresses_field["is_custom_type"] is True
        assert addresses_field["is_list"] is True

    def test_detects_enum_wrapped_in_non_null(self):
        """Test that required (NON_NULL-wrapped) enum fields are correctly detected as enums"""
        parser = FieldParser()

        introspection_result = {
            "name": "Individual",
            "kind": "OBJECT",
            "description": None,
            "fields": [
                {
                    "name": "group",
                    "type": {
                        "kind": "NON_NULL",
                        "name": None,
                        "ofType": {"kind": "ENUM", "name": "IndividualGroup", "ofType": None},
                    },
                    "description": None,
                },
            ],
        }

        result = parser.parse_model_structure(introspection_result)

        group_field = next(f for f in result["fields"] if f["name"] == "group")
        assert group_field["is_enum"] is True
        assert group_field["is_required"] is True
        assert group_field["type"] == "IndividualGroup"

    def test_extracts_inline_enum_values_from_field_type(self):
        """Inline enums (a.enum() inside custom types) embed enumValues in the field type — these must be extracted"""
        parser = FieldParser()

        introspection_result = {
            "name": "IndividualGroup",
            "kind": "OBJECT",
            "description": None,
            "fields": [
                {
                    "name": "stage",
                    "type": {
                        "kind": "ENUM",
                        "name": "IndividualGroupStage",
                        "enumValues": [
                            {"name": "NA"},
                            {"name": "JUVENILE"},
                            {"name": "ADULT"},
                        ],
                        "ofType": None,
                    },
                    "description": None,
                },
            ],
        }

        result = parser.parse_model_structure(introspection_result)

        stage_field = next(f for f in result["fields"] if f["name"] == "stage")
        assert stage_field["is_enum"] is True
        assert stage_field["inline_enum_values"] == ["NA", "JUVENILE", "ADULT"]

    def test_extracts_inline_enum_values_through_non_null_wrapper(self):
        """Inline enum values must be extracted even when the ENUM is wrapped in NON_NULL"""
        parser = FieldParser()

        introspection_result = {
            "name": "IndividualGroup",
            "kind": "OBJECT",
            "description": None,
            "fields": [
                {
                    "name": "stage",
                    "type": {
                        "kind": "NON_NULL",
                        "name": None,
                        "enumValues": None,
                        "ofType": {
                            "kind": "ENUM",
                            "name": "IndividualGroupStage",
                            "enumValues": [{"name": "NA"}, {"name": "JUVENILE"}],
                            "ofType": None,
                        },
                    },
                    "description": None,
                },
            ],
        }

        result = parser.parse_model_structure(introspection_result)

        stage_field = next(f for f in result["fields"] if f["name"] == "stage")
        assert stage_field["is_enum"] is True
        assert stage_field["inline_enum_values"] == ["NA", "JUVENILE"]


class TestParseFieldWithRelationships:
    """Test _parse_field method behavior with relationship fields"""

    def test_marks_custom_type_correctly(self):
        """Test that custom type fields are marked correctly"""
        parser = FieldParser()

        field = {
            "name": "address",
            "type": {"kind": "OBJECT", "name": "Address", "ofType": None},
            "description": None,
        }

        result = parser._parse_field(field)

        assert result["is_custom_type"] is True
        assert result["type"] == "Address"

    def test_skips_connections(self):
        """Test that Connection types are skipped"""
        parser = FieldParser()

        field = {
            "name": "posts",
            "type": {"kind": "OBJECT", "name": "ModelPostConnection", "ofType": None},
            "description": None,
        }

        result = parser._parse_field(field)

        assert result == {}

    def test_skips_metadata_fields(self):
        """Test that metadata fields are skipped"""
        parser = FieldParser()

        for field_name in ["id", "createdAt", "updatedAt", "owner"]:
            field = {
                "name": field_name,
                "type": {"kind": "SCALAR", "name": "String", "ofType": None},
                "description": None,
            }

            result = parser._parse_field(field)

            assert result == {}, f"Should skip metadata field: {field_name}"


class TestCleanInput:
    """Test clean_input static method for Unicode character cleaning"""

    def test_strips_whitespace(self):
        """Test that leading and trailing whitespace is stripped"""
        parser = FieldParser()

        assert parser.clean_input("  test  ") == "test"
        assert parser.clean_input("\t test \n") == "test"
        assert parser.clean_input("   ") == ""

    def test_removes_unicode_control_characters(self):
        """Test that Unicode control characters (Cc) are removed"""
        parser = FieldParser()

        # NULL character (U+0000)
        assert parser.clean_input("test\x00value") == "testvalue"
        # BELL character (U+0007)
        assert parser.clean_input("test\x07value") == "testvalue"
        # BACKSPACE character (U+0008)
        assert parser.clean_input("test\x08value") == "testvalue"

    def test_removes_unicode_format_characters(self):
        """Test that Unicode format characters (Cf) are removed"""
        parser = FieldParser()

        # Zero-width space (U+200B)
        assert parser.clean_input("test\u200bvalue") == "testvalue"
        # Zero-width non-joiner (U+200C)
        assert parser.clean_input("test\u200cvalue") == "testvalue"
        # Soft hyphen (U+00AD)
        assert parser.clean_input("test\u00advalue") == "testvalue"
        # Left-to-right mark (U+200E)
        assert parser.clean_input("test\u200evalue") == "testvalue"

    def test_preserves_newline_tab_carriage_return(self):
        """Test that newline, tab, and carriage return are preserved"""
        parser = FieldParser()

        # Newline (U+000A)
        assert parser.clean_input("test\nvalue") == "test\nvalue"
        # Tab (U+0009)
        assert parser.clean_input("test\tvalue") == "test\tvalue"
        # Carriage return (U+000D)
        assert parser.clean_input("test\rvalue") == "test\rvalue"

    def test_handles_non_string_input(self):
        """Test that non-string values are returned unchanged"""
        parser = FieldParser()

        assert parser.clean_input(123) == 123
        assert parser.clean_input(123.45) == 123.45
        assert parser.clean_input(None) is None
        assert parser.clean_input(True) is True
        assert parser.clean_input([1, 2, 3]) == [1, 2, 3]

    def test_handles_empty_string(self):
        """Test that empty string is handled correctly"""
        parser = FieldParser()

        assert parser.clean_input("") == ""

    def test_preserves_valid_unicode_characters(self):
        """Test that valid Unicode characters are preserved"""
        parser = FieldParser()

        # Emoji
        assert parser.clean_input("test 😀 value") == "test 😀 value"
        # Hebrew
        assert parser.clean_input("שלום") == "שלום"
        # Chinese
        assert parser.clean_input("你好") == "你好"
        # Arabic
        assert parser.clean_input("مرحبا") == "مرحبا"

    def test_complex_string_with_multiple_control_chars(self):
        """Test cleaning string with multiple control characters"""
        parser = FieldParser()

        # Mix of control characters that should be removed and preserved
        input_str = "  test\x00\u200b\nvalue\t\u00adend  "
        expected = "test\nvalue\tend"
        assert parser.clean_input(input_str) == expected


class TestIntegrationBelongsToFlow:
    """Integration tests for full belongsTo relationship flow"""

    def test_full_story_model_with_photographer(self):
        """Test complete Story model with photographer belongsTo relationship"""
        parser = FieldParser()

        # Simulate real GraphQL introspection response
        introspection_result = {
            "data": {
                "__type": {
                    "name": "Story",
                    "kind": "OBJECT",
                    "description": None,
                    "fields": [
                        {
                            "name": "id",
                            "type": {
                                "kind": "NON_NULL",
                                "name": None,
                                "ofType": {
                                    "kind": "SCALAR",
                                    "name": "ID",
                                    "ofType": None,
                                },
                            },
                            "description": None,
                        },
                        {
                            "name": "title",
                            "type": {
                                "kind": "NON_NULL",
                                "name": None,
                                "ofType": {
                                    "kind": "SCALAR",
                                    "name": "String",
                                    "ofType": None,
                                },
                            },
                            "description": None,
                        },
                        {
                            "name": "photographerId",
                            "type": {
                                "kind": "NON_NULL",
                                "name": None,
                                "ofType": {
                                    "kind": "SCALAR",
                                    "name": "ID",
                                    "ofType": None,
                                },
                            },
                            "description": None,
                        },
                        {
                            "name": "photographer",
                            "type": {
                                "kind": "OBJECT",
                                "name": "Reporter",
                                "ofType": None,
                            },
                            "description": None,
                            "args": [],
                        },
                        {
                            "name": "createdAt",
                            "type": {
                                "kind": "NON_NULL",
                                "name": None,
                                "ofType": {
                                    "kind": "SCALAR",
                                    "name": "AWSDateTime",
                                    "ofType": None,
                                },
                            },
                            "description": None,
                        },
                        {
                            "name": "updatedAt",
                            "type": {
                                "kind": "NON_NULL",
                                "name": None,
                                "ofType": {
                                    "kind": "SCALAR",
                                    "name": "AWSDateTime",
                                    "ofType": None,
                                },
                            },
                            "description": None,
                        },
                    ],
                }
            }
        }

        result = parser.parse_model_structure(introspection_result)

        # Verify model info
        assert result["name"] == "Story"
        assert result["kind"] == "OBJECT"

        # Get field names
        field_names = [f["name"] for f in result["fields"]]

        # Should include regular fields and foreign key, but not relationship object fields
        assert "title" in field_names
        assert "photographerId" in field_names
        assert "photographer" not in field_names  # Relationship OBJECT fields are filtered

        # Should NOT include metadata fields
        assert "id" not in field_names
        assert "createdAt" not in field_names
        assert "updatedAt" not in field_names

        # Verify photographerId has related_model
        photographer_id_field = next(f for f in result["fields"] if f["name"] == "photographerId")
        assert photographer_id_field["is_id"] is True
        assert photographer_id_field["is_required"] is True
        assert photographer_id_field["related_model"] == "Reporter"
        assert photographer_id_field["type"] == "ID"

    def test_model_without_relationships(self):
        """Test model without any belongsTo relationships"""
        parser = FieldParser()

        introspection_result = {
            "name": "User",
            "kind": "OBJECT",
            "description": None,
            "fields": [
                {
                    "name": "id",
                    "type": {
                        "kind": "NON_NULL",
                        "name": None,
                        "ofType": {"kind": "SCALAR", "name": "ID"},
                    },
                    "description": None,
                },
                {
                    "name": "name",
                    "type": {
                        "kind": "NON_NULL",
                        "name": None,
                        "ofType": {"kind": "SCALAR", "name": "String"},
                    },
                    "description": None,
                },
                {
                    "name": "email",
                    "type": {"kind": "SCALAR", "name": "String", "ofType": None},
                    "description": None,
                },
            ],
        }

        result = parser.parse_model_structure(introspection_result)

        field_names = [f["name"] for f in result["fields"]]

        # Should have regular fields (no id as it's metadata)
        assert "name" in field_names
        assert "email" in field_names
        assert "id" not in field_names

        # No fields should have related_model
        for field in result["fields"]:
            assert "related_model" not in field


class TestParseScalarArray:
    """Test parse_scalar_array method for handling array fields"""

    def test_parses_json_array_format(self):
        """Test parsing JSON array format"""
        parser = FieldParser()
        field = {"name": "urls", "type": "AWSURL", "is_list": True, "is_scalar": True}

        result = parser.parse_scalar_array(
            field,
            "urls",
            '["https://url1.com", "https://url2.com", "https://url3.com"]',
        )

        assert result == ["https://url1.com", "https://url2.com", "https://url3.com"]

    def test_parses_semicolon_separated(self):
        """Test parsing semicolon-separated values"""
        parser = FieldParser()
        field = {"name": "urls", "type": "AWSURL", "is_list": True, "is_scalar": True}

        result = parser.parse_scalar_array(field, "urls", "https://url1.com; https://url2.com; https://url3.com")

        assert result == ["https://url1.com", "https://url2.com", "https://url3.com"]

    def test_url_with_commas_not_split(self):
        parser = FieldParser()
        field = {"name": "urls", "type": "AWSURL", "is_list": True, "is_scalar": True}

        result = parser.parse_scalar_array(field, "urls", "https://www.ynet.co.il/articles/0,7340,L-4753523,00.html")

        assert result == ["https://www.ynet.co.il/articles/0,7340,L-4753523,00.html"]

    def test_parses_comma_separated(self):
        """Test parsing comma-separated values"""
        parser = FieldParser()
        field = {"name": "tags", "type": "String", "is_list": True, "is_scalar": True}

        result = parser.parse_scalar_array(field, "tags", "tag1, tag2, tag3")

        assert result == ["tag1", "tag2", "tag3"]

    def test_parses_space_separated(self):
        """Test parsing space-separated values"""
        parser = FieldParser()
        field = {"name": "tags", "type": "String", "is_list": True, "is_scalar": True}

        result = parser.parse_scalar_array(field, "tags", "tag1 tag2 tag3")

        assert result == ["tag1", "tag2", "tag3"]

    def test_parses_int_array(self):
        """Test parsing integer array"""
        parser = FieldParser()
        field = {"name": "numbers", "type": "Int", "is_list": True, "is_scalar": True}

        result = parser.parse_scalar_array(field, "numbers", "1, 2, 3, 4, 5")

        assert result == [1, 2, 3, 4, 5]

    def test_parses_float_array(self):
        """Test parsing float array"""
        parser = FieldParser()
        field = {"name": "scores", "type": "Float", "is_list": True, "is_scalar": True}

        result = parser.parse_scalar_array(field, "scores", "1.5, 2.7, 3.9")

        assert result == [1.5, 2.7, 3.9]

    def test_parses_boolean_array(self):
        """Test parsing boolean array"""
        parser = FieldParser()
        field = {"name": "flags", "type": "Boolean", "is_list": True, "is_scalar": True}

        result = parser.parse_scalar_array(field, "flags", "true, false, yes, no")

        assert result == [True, False, True, False]

    def test_returns_none_for_empty_value(self):
        """Test that empty values return None"""
        parser = FieldParser()
        field = {"name": "tags", "type": "String", "is_list": True, "is_scalar": True}

        assert parser.parse_scalar_array(field, "tags", "") is None
        assert parser.parse_scalar_array(field, "tags", None) is None
        import pandas as pd

        assert parser.parse_scalar_array(field, "tags", pd.NA) is None

    def test_handles_single_value_as_array(self):
        """Test that single value is returned as single-item array"""
        parser = FieldParser()
        field = {"name": "tags", "type": "String", "is_list": True, "is_scalar": True}

        result = parser.parse_scalar_array(field, "tags", "single-value")

        assert result == ["single-value"]

    def test_skips_empty_elements(self):
        """Test that empty elements are skipped"""
        parser = FieldParser()
        field = {"name": "tags", "type": "String", "is_list": True, "is_scalar": True}

        result = parser.parse_scalar_array(field, "tags", "tag1, , tag3, , tag5")

        assert result == ["tag1", "tag3", "tag5"]

    def test_cleans_whitespace_from_elements(self):
        """Test that whitespace is cleaned from elements"""
        parser = FieldParser()
        field = {"name": "tags", "type": "String", "is_list": True, "is_scalar": True}

        result = parser.parse_scalar_array(field, "tags", "  tag1  ,  tag2  ,  tag3  ")

        assert result == ["tag1", "tag2", "tag3"]

    def test_handles_mixed_separators_prioritizes_semicolon(self):
        """Test that semicolon takes priority over comma and space"""
        parser = FieldParser()
        field = {"name": "values", "type": "String", "is_list": True, "is_scalar": True}

        # When semicolon is present, use it (even if commas exist)
        result = parser.parse_scalar_array(field, "values", "val1, val2; val3, val4")

        assert result == ["val1, val2", "val3, val4"]

    def test_handles_json_array_with_numbers(self):
        """Test JSON array with numbers"""
        parser = FieldParser()
        field = {"name": "numbers", "type": "Int", "is_list": True, "is_scalar": True}

        result = parser.parse_scalar_array(field, "numbers", "[1, 2, 3, 4, 5]")

        assert result == [1, 2, 3, 4, 5]

    def test_handles_invalid_type_conversion_gracefully(self):
        """Test that invalid type conversions are skipped with warning"""
        parser = FieldParser()
        field = {"name": "numbers", "type": "Int", "is_list": True, "is_scalar": True}

        # Mix of valid and invalid integers
        result = parser.parse_scalar_array(field, "numbers", "1, abc, 3, xyz, 5")

        # Only valid numbers should be included
        assert result == [1, 3, 5]

    def test_handles_enum_array(self):
        """Test parsing enum array"""
        parser = FieldParser()
        field = {
            "name": "statuses",
            "type": "Status",
            "is_list": True,
            "is_scalar": True,
            "is_enum": True,
        }

        result = parser.parse_scalar_array(field, "statuses", "active, pending, completed")

        assert result == ["ACTIVE", "PENDING", "COMPLETED"]


class TestBuildCustomTypeFromColumns:
    """Tests for build_custom_type_from_columns and its error handling"""

    def test_builds_single_object_from_valid_value(self):
        parser = FieldParser()
        custom_type_fields = [
            {"name": "length", "type": "Float", "is_required": False, "is_enum": False, "is_scalar": True}
        ]
        row = pd.Series({"length": "80.5"})

        result = parser.build_custom_type_from_columns(row, custom_type_fields, "IndividualGroup")

        assert result == [{"length": 80.5}]

    def test_dash_notation_creates_two_objects(self):
        parser = FieldParser()
        custom_type_fields = [
            {"name": "length", "type": "Float", "is_required": False, "is_enum": False, "is_scalar": True}
        ]
        row = pd.Series({"length": "80-130"})

        result = parser.build_custom_type_from_columns(row, custom_type_fields, "IndividualGroup")

        assert result is not None
        assert len(result) == 2
        assert result[0]["length"] == 80
        assert result[1]["length"] == 130

    def test_returns_none_when_all_sub_fields_absent(self):
        parser = FieldParser()
        custom_type_fields = [
            {"name": "length", "type": "Float", "is_required": False, "is_enum": False, "is_scalar": True}
        ]
        row = pd.Series({})  # length column not present

        result = parser.build_custom_type_from_columns(row, custom_type_fields, "IndividualGroup")

        assert result is None

    def test_raises_when_present_sub_field_value_fails_to_parse(self):
        """A present value that fails to parse must raise, not silently drop."""
        parser = FieldParser()
        custom_type_fields = [
            {"name": "length", "type": "Float", "is_required": False, "is_enum": False, "is_scalar": True}
        ]
        row = pd.Series({"length": "abc"})  # "abc" cannot be parsed as Float

        with pytest.raises(ValueError, match="'length'"):
            parser.build_custom_type_from_columns(row, custom_type_fields, "IndividualGroup")

    def test_error_message_includes_type_and_value(self):
        parser = FieldParser()
        custom_type_fields = [
            {"name": "length", "type": "Float", "is_required": False, "is_enum": False, "is_scalar": True}
        ]
        row = pd.Series({"length": "not_a_number"})

        with pytest.raises(ValueError) as exc_info:
            parser.build_custom_type_from_columns(row, custom_type_fields, "IndividualGroup")

        error = str(exc_info.value)
        assert "Float" in error
        assert "not_a_number" in error

    def test_fill_unknown_substitutes_default_for_missing_required_field(self):
        parser = FieldParser()
        custom_type_fields = [
            {"name": "count", "type": "Int", "is_required": True, "is_enum": False, "is_scalar": True},
            {"name": "note", "type": "String", "is_required": False, "is_enum": False, "is_scalar": True},
        ]
        row = pd.Series({})  # both fields missing

        result = parser.build_custom_type_from_columns(row, custom_type_fields, "IndividualGroup", fill_unknown=True)

        assert result == [{"count": 0}]  # Int default=0, optional 'note' skipped

    def test_fill_unknown_false_still_raises_for_missing_required_field(self):
        parser = FieldParser()
        custom_type_fields = [
            {"name": "count", "type": "Int", "is_required": True, "is_enum": False, "is_scalar": True},
        ]
        row = pd.Series({})

        with pytest.raises(ValueError, match="count"):
            parser.build_custom_type_from_columns(row, custom_type_fields, "IndividualGroup", fill_unknown=False)


class TestGroupTotals:
    """A single total (`count`) on a row that a dash splits into groups is divided between the groups."""

    FIELDS = [
        {"name": "count", "type": "Int", "is_required": True, "is_enum": False, "is_scalar": True},
        {"name": "sex", "type": "Sex", "is_required": False, "is_enum": True, "is_scalar": False},
        {"name": "width", "type": "Float", "is_required": False, "is_enum": False, "is_scalar": True},
        {"name": "length", "type": "Float", "is_required": False, "is_enum": False, "is_scalar": True},
        {"name": "age", "type": "Int", "is_required": False, "is_enum": False, "is_scalar": True},
    ]

    def _build(self, row, total_fields=("count",), fill_unknown=False):
        return FieldParser().build_custom_type_from_columns(
            pd.Series(row), self.FIELDS, "IndividualGroup", fill_unknown, total_fields=total_fields
        )

    @pytest.mark.parametrize(
        "count, width, expected_counts",
        [
            (3, "40-60", [2, 1]),
            (40, "40-60", [20, 20]),
            (2, "40-60", [1, 1]),
            (5, "40-50-60", [2, 2, 1]),
            (7, "40-50-60", [3, 2, 2]),
        ],
    )
    def test_divides_the_total_with_the_remainder_in_the_first_groups(self, count, width, expected_counts):
        groups = self._build({"count": count, "width": width})

        assert [g["count"] for g in groups] == expected_counts

    def test_keeps_each_group_its_own_size(self):
        assert self._build({"count": 3, "width": "40-60"}) == [{"count": 2, "width": 40.0}, {"count": 1, "width": 60.0}]

    @pytest.mark.parametrize("count", [3.0, "3", " 3 "])
    def test_reads_a_total_pandas_gave_as_a_float_or_string(self, count):
        assert [g["count"] for g in self._build({"count": count, "width": "40-60"})] == [2, 1]

    def test_keeps_a_total_that_is_already_split(self):
        assert [g["count"] for g in self._build({"count": "3-2", "width": "40-60"})] == [3, 2]

    def test_copies_a_value_that_is_not_a_total(self):
        assert [g["count"] for g in self._build({"count": 3, "width": "40-60"}, total_fields=())] == [3, 3]

    def test_one_group_with_the_mean_size_when_fewer_animals_than_groups(self):
        assert self._build({"count": 1, "width": "50-100", "length": "80-130"}) == [
            {"count": 1, "width": 75.0, "length": 105.0}
        ]

    def test_collapsed_whole_number_mean_rounds_half_up(self):
        assert self._build({"count": 1, "age": "2-3"}) == [{"count": 1, "age": 3}]

    def test_collapses_a_non_number_value_that_is_the_same_in_every_group(self):
        assert self._build({"count": 1, "sex": "female - female", "width": "50-100"}) == [
            {"count": 1, "sex": "FEMALE", "width": 75.0}
        ]

    def test_refuses_to_collapse_groups_that_differ_in_a_non_number_value(self):
        with pytest.raises(ValueError, match="sex"):
            self._build({"count": 1, "sex": "male-female", "width": "50-100"})

    def test_an_unparseable_total_still_fails_as_a_parse_error(self):
        with pytest.raises(ValueError, match="'count' could not be parsed as Int"):
            self._build({"count": "dozens", "width": "40-60"})

    def test_a_blank_total_is_filled_per_group_as_before(self):
        assert self._build({"width": "40-60"}, fill_unknown=True) == [
            {"count": 0, "width": 40.0},
            {"count": 0, "width": 60.0},
        ]


class TestNumberRanges:
    """A dash range in a top-level number field: summed by default, averaged with average_ranges."""

    FLOAT = {"name": "depth", "type": "Float", "is_enum": False}
    INT = {"name": "distance", "type": "Int", "is_enum": False}

    def test_sums_a_range_by_default(self):
        assert FieldParser().parse_field_input(self.FLOAT, "depth", "12-25") == 37.0

    def test_averages_a_range_when_asked(self):
        assert FieldParser().parse_field_input(self.FLOAT, "depth", "12-25", average_ranges=True) == 18.5

    def test_averages_decimal_parts(self):
        assert FieldParser().parse_field_input(self.FLOAT, "depth", "2.5-3", average_ranges=True) == 2.75

    def test_int_mean_rounds_half_up(self):
        parser = FieldParser()
        assert parser.parse_field_input(self.INT, "distance", "25-26", average_ranges=True) == 26
        assert parser.parse_field_input(self.INT, "distance", "70-150", average_ranges=True) == 110

    @pytest.mark.parametrize("value", [pd.Timestamp(2026, 5, 4), "2026-05-04 00:00:00"])
    def test_averages_a_range_pandas_read_as_a_date(self, value):
        assert FieldParser().parse_field_input(self.FLOAT, "depth", value, average_ranges=True) == 4.5

    def test_still_sums_a_range_pandas_read_as_a_date_by_default(self):
        assert FieldParser().parse_field_input(self.FLOAT, "depth", pd.Timestamp(2026, 5, 4)) == 9.0

    @pytest.mark.parametrize("average_ranges", [False, True])
    def test_keeps_the_sign_of_a_negative_number(self, average_ranges):
        assert FieldParser().parse_field_input(self.FLOAT, "depth", "-5", average_ranges=average_ranges) == -5.0

    def test_leaves_a_plain_decimal_in_an_int_field_truncated(self):
        assert FieldParser().parse_field_input(self.INT, "distance", "2.7", average_ranges=True) == 2


def _f(name, type_, **kw):
    base = {
        "name": name,
        "type": type_,
        "is_required": False,
        "is_list": False,
        "is_scalar": True,
        "is_id": False,
        "is_enum": False,
        "is_custom_type": False,
        "inline_enum_values": [],
    }
    return {**base, **kw}


COND = _f(
    "condition",
    "IndividualGroupCondition",
    is_enum=True,
    is_scalar=False,
    inline_enum_values=["ALIVE_AND_FREE", "FOUND_DEAD"],
)
MEDIA = _f(
    "mediaPlatfrom",
    "ObservationMediaPlatfrom",
    is_enum=True,
    is_scalar=False,
    inline_enum_values=["FACEBOOK", "FB_SHARKS_GROUP", "WHATSAPP"],
)
TIME = _f("time", "AWSTime")
URLS = _f("mediaUrlLinks", "AWSURL", is_list=True)
EMAIL = _f("checkedByUser", "AWSEmail")
FLOAT = _f("temperature", "Float")
INTS = _f("numbers", "Int", is_list=True)


class TestValueChecks:
    parser = FieldParser()

    def test_enum_value_outside_the_list_does_not_parse(self):
        assert self.parser.parse_field_input(COND, "condition", "Alive") is None

    def test_enum_value_valid_after_normalising_still_parses(self):
        assert self.parser.parse_field_input(MEDIA, "mediaPlatfrom", "fb sharks group") == "FB_SHARKS_GROUP"

    def test_enum_without_a_value_list_is_not_checked(self):
        assert self.parser.parse_field_input({**COND, "inline_enum_values": []}, "condition", "Alive") == "ALIVE"

    @pytest.mark.parametrize(
        "value, expected",
        [
            ("14:30", "14:30"),
            ("9:30", "09:30"),
            ("14:30:15.250Z", "14:30:15.250Z"),
            ("14:30:15+02:00", "14:30:15+02:00"),
            (time(14, 30), "14:30:00"),
        ],
    )
    def test_aws_time_accepts_appsync_formats(self, value, expected):
        assert self.parser.parse_field_input(TIME, "time", value) == expected

    @pytest.mark.parametrize("value", ["Light", "Morning", "25:00", "14h30"])
    def test_aws_time_rejects_non_times(self, value):
        assert self.parser.parse_field_input(TIME, "time", value) is None

    def test_aws_url_needs_a_scheme(self):
        assert (
            self.parser.parse_field_input(_f("u", "AWSURL"), "u", "https://facebook.com/x") == "https://facebook.com/x"
        )
        assert self.parser.parse_field_input(_f("u", "AWSURL"), "u", "www.facebook.com/x") is None
        assert self.parser.parse_field_input(_f("u", "AWSURL"), "u", "Whatsapp") is None

    def test_aws_email_shape(self):
        assert self.parser.parse_field_input(EMAIL, "checkedByUser", "a@b.co") == "a@b.co"
        assert self.parser.parse_field_input(EMAIL, "checkedByUser", "Adi") is None
        assert self.parser.parse_field_input(EMAIL, "checkedByUser", "a@b") is None

    def test_bad_url_in_a_url_list_fails_the_field(self):
        with pytest.raises(ValueError, match="Whatsapp"):
            self.parser.parse_scalar_array(URLS, "mediaUrlLinks", "https://a.com/x; Whatsapp")

    def test_bad_int_in_an_int_list_is_still_skipped(self):
        assert self.parser.parse_scalar_array(INTS, "numbers", "1; abc; 3") == [1, 3]

    def test_expected_format_lists_enum_values(self):
        text = FieldParser.expected_format(COND)
        assert "IndividualGroupCondition" in text and "ALIVE_AND_FREE, FOUND_DEAD" in text

    def test_expected_format_names_plain_types(self):
        assert FieldParser.expected_format(FLOAT) == "Float"

    def test_value_fits_top_level(self):
        assert self.parser.value_fits(FLOAT, "23-26") is True
        assert self.parser.value_fits(FLOAT, "23-26°") is False

    def test_value_fits_in_groups_checks_each_dash_part(self):
        assert self.parser.value_fits(COND, "ALIVE_AND_FREE-FOUND_DEAD", in_groups=True) is True
        assert self.parser.value_fits(COND, "ALIVE_AND_FREE-Alive", in_groups=True) is False

    def test_value_fits_scalar_list(self):
        assert self.parser.value_fits(URLS, "https://a.com/x; https://b.com/y") is True
        assert self.parser.value_fits(URLS, "Whatsapp") is False
