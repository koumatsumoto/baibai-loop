"""Bounded official OECD industrial and manufacturing volume-index originals."""

from baibai_engine.data_collection.providers.world_oecd_stes_document import (
    CONTENT_TYPE as CONTENT_TYPE,
)
from baibai_engine.data_collection.providers.world_oecd_stes_document import (
    EDITION as EDITION,
)
from baibai_engine.data_collection.providers.world_oecd_stes_document import (
    TERMS_URL as TERMS_URL,
)
from baibai_engine.data_collection.providers.world_oecd_stes_document import (
    VolumeQuery,
)
from baibai_engine.data_collection.providers.world_oecd_stes_document import (
    requested_window as requested_window,
)

SOURCE_ID = "world_oecd_industrial_production"
_QUERY = VolumeQuery(SOURCE_ID, "PRVM", ("BTE", "C"), frozenset({"A", "P"}))
SOURCE_URL = _QUERY.source_url
request_url = _QUERY.request_url
accepted_document = _QUERY.accepted_document
document_levels = _QUERY.document_levels
document_window = _QUERY.document_window
