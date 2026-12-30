from typing import Any, Callable, Dict, List, Optional, Tuple


def build_schema_provider(client: Any, field_parser: Any) -> Tuple[Callable[..., Dict[str, Any]], Dict[str, List[str]]]:
    enums: Dict[str, List[str]] = client.get_all_enums()

    def schema_provider(model: Optional[str] = None) -> Dict[str, Any]:
        if model:
            try:
                parsed = field_parser.parse_model_structure(client.get_model_structure(model))
            except Exception:
                return {}
            return {**parsed, "enums": enums}
        return {
            "models": [t.get("name") for t in client.get_all_types()],
            "enums": enums,
        }

    return schema_provider, enums
