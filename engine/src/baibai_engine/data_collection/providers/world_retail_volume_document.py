"""Bounded official OECD retail trade volume excluding motor vehicles and motorcycles."""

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

SOURCE_ID = "world_oecd_retail_volume"
# Keep the sender's estimated level in the source; it cannot become an ordinary
# observed growth comparison. Industrial production's A/P-only policy is unchanged.
_QUERY = VolumeQuery(SOURCE_ID, "TOVM", ("G47",), frozenset({"A", "P", "E"}))
SOURCE_URL = _QUERY.source_url
request_url = _QUERY.request_url
accepted_document = _QUERY.accepted_document
document_levels = _QUERY.document_levels
document_window = _QUERY.document_window
