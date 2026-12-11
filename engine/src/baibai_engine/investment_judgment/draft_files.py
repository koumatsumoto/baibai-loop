"""企業調査・市場評価・試算の原稿を、重複キーを許さずに読み取る。"""

import yaml

from baibai_engine.primitives.yaml import strict_safe_load


def parse_authored_yaml(document: str, *, label: str) -> object:
    """Reject conflicting mappings before a writer or reviewer can interpret them."""
    try:
        return strict_safe_load(document)
    except (yaml.YAMLError, ValueError):
        # Parser diagnostics can include draft text or private keys.
        raise ValueError(f"invalid {label} YAML") from None
