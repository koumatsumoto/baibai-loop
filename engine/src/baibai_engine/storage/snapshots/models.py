"""市場lake dataset・releaseの不整合を止めるimmutable manifest model。"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_serializer,
    field_validator,
    model_validator,
)

from baibai_engine.storage.json import canonical_json
from baibai_engine.storage.snapshots.contracts import LakeDataset, ParquetSourceKind, freeze_catalog
from baibai_engine.storage.snapshots.keys import (
    LakeLayer,
    PartitionValue,
    canonical_object_key,
    dataset_manifest_key,
    release_manifest_key,
    validate_dataset_name,
    validate_identifier,
    validate_lake_object_key,
    validate_partition_layout,
    validate_sha256,
)

CoverageStatus = Literal["complete", "partial"]
ReleaseProfile = Literal["production"]
MAX_LAKE_JSON_BYTES = 16 * 1024 * 1024


class _SourceRefBase(BaseModel):
    """What every lineage reference states: which generation, and its exact bytes."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source_id: str
    sha256: str

    @field_validator("source_id")
    @classmethod
    def validate_source_id(cls, value: str) -> str:
        return validate_identifier(value, label="source_id")

    @field_validator("sha256")
    @classmethod
    def validate_digest(cls, value: str) -> str:
        return validate_sha256(value)


class SQLiteSnapshotSourceRef(_SourceRefBase):
    """Lake exportが読んだ一時SQLite snapshotのschema・digest・取得時刻を示す。

    snapshotは一回のbuild中の読取世代を固定する。sourceは保持objectのkeyを持たず、
    build完了後のsnapshot bytes取得や、全入力の再構築を保証しない。
    """

    kind: Literal["sqlite_snapshot"]
    schema_version: int = Field(ge=1)
    captured_at: datetime

    @field_validator("captured_at")
    @classmethod
    def validate_captured_at(cls, value: datetime) -> datetime:
        if value.utcoffset() != timedelta(0):
            raise ValueError("captured_at must be UTC")
        return value

    @model_validator(mode="after")
    def validate_identity(self) -> SQLiteSnapshotSourceRef:
        if self.source_id != f"market-v{self.schema_version}-{self.sha256[:24]}":
            raise ValueError("sqlite_snapshot source_id does not match its schema and digest")
        return self


class LakeReleaseSourceRef(_SourceRefBase):
    """固定releaseのquery / hydrateへID・manifest key・digestを渡す読取参照。"""

    key: str
    kind: Literal["lake_release"]
    manifest_version: Literal[2]

    @field_validator("key")
    @classmethod
    def validate_key(cls, value: str) -> str:
        key = validate_lake_object_key(value)
        if not key.startswith("lake/manifests/releases/market/") or not key.endswith(".json"):
            raise ValueError("lake_release must reference a market release manifest")
        return key

    @model_validator(mode="after")
    def validate_identity(self) -> LakeReleaseSourceRef:
        if self.key != release_manifest_key(release_id=self.source_id):
            raise ValueError("lake_release key does not match source_id")
        return self


class L1DatasetSourceRef(_SourceRefBase):
    """The exact L1 dataset manifest used to derive a current L2 partition."""

    kind: Literal["l1_dataset"]
    dataset: str
    build_id: str
    key: str

    @model_validator(mode="after")
    def validate_identity(self) -> L1DatasetSourceRef:
        if self.source_id != f"l1-{self.sha256[:24]}":
            raise ValueError("L1 source identity does not match its digest")
        if self.key != dataset_manifest_key(dataset=self.dataset, build_id=self.build_id):
            raise ValueError("L1 source key does not match its dataset and build")
        return self


class NativeL1SourceRef(_SourceRefBase):
    """Immutable native selection, retained outside the disposable lake graph."""

    kind: Literal["native_l1"]
    namespace: str
    key: str

    @classmethod
    def from_selection(cls, namespace: str, *, prefix: str, digest: str) -> NativeL1SourceRef:
        return cls(
            kind="native_l1",
            source_id=f"native-l1-{digest[:24]}",
            sha256=digest,
            namespace=namespace,
            key=f"{prefix}selections/{digest}.json",
        )

    @model_validator(mode="after")
    def validate_identity(self) -> NativeL1SourceRef:
        validate_identifier(self.namespace, label="native namespace")
        if self.source_id != f"native-l1-{self.sha256[:24]}":
            raise ValueError("native source identity does not match its digest")
        if self.key != f"fixed-inputs/{self.namespace}/v1/selections/{self.sha256}.json":
            raise ValueError("native source key does not match its namespace and digest")
        return self


class ReceiptObjectSetSourceRef(_SourceRefBase):
    """The immutable public-page receipt object inventory, not a second store."""

    kind: Literal["receipt_object_set"]
    dataset: Literal["equity_web.source_responses"]

    @classmethod
    def from_partitions(cls, partitions: Iterable[PartitionManifest]) -> ReceiptObjectSetSourceRef:
        digest = receipt_object_set_sha256(partitions)
        return cls(
            kind="receipt_object_set",
            dataset="equity_web.source_responses",
            source_id=f"receipt-objects-{digest[:24]}",
            sha256=digest,
        )

    @model_validator(mode="after")
    def validate_identity(self) -> ReceiptObjectSetSourceRef:
        if self.source_id != f"receipt-objects-{self.sha256[:24]}":
            raise ValueError("receipt object set identity does not match its digest")
        return self


# SQLite-backed L1/L2 share a seal; derived L2 names its exact L1. Only
# the immutable public-page receipt owner can name an original object set.
type SourceRef = Annotated[
    SQLiteSnapshotSourceRef | L1DatasetSourceRef | NativeL1SourceRef | ReceiptObjectSetSourceRef,
    Field(discriminator="kind"),
]


def parquet_source_kind(sources: Iterable[SourceRef]) -> ParquetSourceKind:
    """layerではなく、実際に固定したlineageでParquetの出所を決める。"""
    # The receipt-object-set owner retains the original v1 physical Arrow tag.
    # Source ownership changes, not the immutable Parquet schema or bytes.
    return (
        "l1_derived"
        if any(source.kind in {"l1_dataset", "native_l1"} for source in sources)
        else "sqlite_snapshot"
    )


def _source_identity(source: SourceRef) -> tuple[str, str, str]:
    """入力snapshotが同じ世代かを識別する。"""

    return (source.kind, source.source_id, source.sha256)


class LakeObject(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    key: str
    sha256: str
    bytes: int = Field(gt=0)
    rows: int = Field(ge=0)
    min_key: tuple[str, ...] = Field(min_length=1)
    max_key: tuple[str, ...] = Field(min_length=1)

    @field_validator("key")
    @classmethod
    def validate_key(cls, value: str) -> str:
        return validate_lake_object_key(value)

    @field_validator("sha256")
    @classmethod
    def validate_digest(cls, value: str) -> str:
        return validate_sha256(value)

    @model_validator(mode="after")
    def validate_key_range(self) -> LakeObject:
        if len(self.min_key) != len(self.max_key):
            raise ValueError("min_key and max_key must have the same arity")
        if self.min_key > self.max_key:
            raise ValueError("min_key cannot sort after max_key")
        return self


class PartitionManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    values: Mapping[str, PartitionValue] = Field(min_length=1)
    objects: tuple[LakeObject, ...] = Field(min_length=1)
    sources: tuple[SourceRef, ...] = ()

    @field_validator("values")
    @classmethod
    def freeze_values(cls, values: Mapping[str, PartitionValue]) -> Mapping[str, PartitionValue]:
        return MappingProxyType(dict(values))

    @field_serializer("values")
    def serialize_values(self, values: Mapping[str, PartitionValue]) -> dict[str, PartitionValue]:
        return dict(values)

    @field_validator("sources")
    @classmethod
    def validate_sources(cls, values: tuple[SourceRef, ...]) -> tuple[SourceRef, ...]:
        identities = {_source_identity(item) for item in values}
        if len(identities) != len(values):
            raise ValueError("partition sources cannot contain duplicates")
        return values


def receipt_object_set_sha256(partitions: Iterable[PartitionManifest]) -> str:
    """Bind exact objects to their calendar partitions, in inventory order."""
    inventory = [
        {
            "values": dict(part.values),
            "objects": [obj.model_dump(mode="json") for obj in part.objects],
        }
        for part in partitions
    ]
    return sha256(
        canonical_json(
            {
                "dataset": "equity_web.source_responses",
                "contract_version": 1,
                "partitions": inventory,
            }
        )
    ).hexdigest()


class ManifestTotals(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    objects: int = Field(ge=0)
    bytes: int = Field(ge=0)
    rows: int = Field(ge=0)


class DatasetManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    manifest_version: Literal[2]
    dataset: str
    layer: LakeLayer
    contract_version: int = Field(ge=1)
    build_id: str
    sources: tuple[SourceRef, ...]
    producer_git_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    created_at: datetime
    coverage_start: date
    data_as_of: date
    population_count: int | None = Field(default=None, ge=0)
    """How many distinct subjects the dataset covers, where that is a meaningful count.

    A per-issue fact table reports how many subjects are actually represented.
    Historical counts are not a minimum size promised by the provider. A trading
    calendar or a filing index has no such subject: each row is a day or document.
    Reporting zero there would claim an empty population instead of an inapplicable
    question, so the absence is `None`.
    """
    coverage_status: CoverageStatus
    unavailable_dates: tuple[date, ...] = Field(default=(), exclude_if=lambda value: not value)
    """Owner-declared unavailable boundaries, distinct from unrequested sparse dates."""
    partition_by: tuple[str, ...] = Field(min_length=1)
    partitions: tuple[PartitionManifest, ...] = Field(min_length=1)
    totals: ManifestTotals

    @field_validator("dataset")
    @classmethod
    def validate_dataset(cls, value: str) -> str:
        return validate_dataset_name(value)

    @field_validator("build_id")
    @classmethod
    def validate_build_id(cls, value: str) -> str:
        return validate_identifier(value, label="build_id")

    @field_validator("producer_git_commit")
    @classmethod
    def validate_producer_commit(cls, value: str) -> str:
        if value == "0" * 40:
            raise ValueError("producer_git_commit cannot be an unknown zero identity")
        return value

    @field_validator("sources")
    @classmethod
    def validate_sources(cls, values: tuple[SourceRef, ...]) -> tuple[SourceRef, ...]:
        identities = {_source_identity(item) for item in values}
        if len(identities) != len(values):
            raise ValueError("dataset sources cannot contain duplicates")
        return values

    @field_validator("created_at")
    @classmethod
    def validate_created_at(cls, value: datetime) -> datetime:
        if value.utcoffset() != timedelta(0):
            raise ValueError("created_at must be UTC")
        return value

    @field_validator("partition_by")
    @classmethod
    def validate_partition_by(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return validate_partition_layout(value)

    @model_validator(mode="after")
    def validate_semantics(self) -> DatasetManifest:
        if self.coverage_start > self.data_as_of:
            raise ValueError("coverage_start cannot be after data_as_of")
        if self.population_count is not None and self.population_count > self.totals.rows:
            raise ValueError("population_count cannot exceed total rows")
        if self.population_count is not None and self.population_count == 0:
            raise ValueError("lake dataset population_count must be positive")
        if self.sources:
            raise ValueError("lake datasets keep lineage on each partition")
        if any(not partition.sources for partition in self.partitions):
            raise ValueError("each lake partition requires source lineage")
        if (
            self.receipt_object_set_source() is None
            and self.layer == "l1_source"
            and any(
                source.kind != "sqlite_snapshot"
                for part in self.partitions
                for source in part.sources
            )
        ):
            raise ValueError("L1 source partitions cannot depend on a derived dataset")
        partition_identities: set[tuple[tuple[str, PartitionValue], ...]] = set()
        object_keys: set[str] = set()
        object_count = 0
        byte_count = 0
        row_count = 0
        for partition in self.partitions:
            identity = tuple(sorted(partition.values.items()))
            if identity in partition_identities:
                raise ValueError("partition values cannot be repeated")
            partition_identities.add(identity)
            for lake_object in partition.objects:
                expected_key = canonical_object_key(
                    layer=self.layer,
                    dataset=self.dataset,
                    contract_version=self.contract_version,
                    partition_values=partition.values,
                    content_sha256=lake_object.sha256,
                    partition_by=self.partition_by,
                )
                if lake_object.key != expected_key:
                    raise ValueError("object key does not match manifest identity")
                if lake_object.key in object_keys:
                    raise ValueError("object keys cannot be repeated")
                object_keys.add(lake_object.key)
                object_count += 1
                byte_count += lake_object.bytes
                row_count += lake_object.rows
        expected_totals = (object_count, byte_count, row_count)
        actual_totals = (self.totals.objects, self.totals.bytes, self.totals.rows)
        if actual_totals != expected_totals:
            raise ValueError("totals must equal the manifest object inventory")
        return self

    def receipt_object_set_source(self) -> ReceiptObjectSetSourceRef | None:
        sources = {
            ref
            for part in self.partitions
            for ref in part.sources
            if isinstance(ref, ReceiptObjectSetSourceRef)
        }
        if not sources:
            return None
        source = next(iter(sources))
        if (
            self.dataset != source.dataset
            or self.layer != "l1_source"
            or self.contract_version != 1
            or self.partition_by != ("year", "month")
            or any(part.sources != (source,) for part in self.partitions)
            or source.sha256 != receipt_object_set_sha256(self.partitions)
        ):
            raise ValueError(
                "receipt object set must bind the exact public-page original inventory"
            )
        return source


class ReleaseDataset(BaseModel):
    """One dataset build a release pins, named by identity and closed by digest.

    ``manifest_sha256`` is what makes the release fix data rather than names. A
    dataset manifest key is derived from ``(dataset, build_id)``, so without the
    digest the same release could be made to resolve to different objects by
    republishing that key — and every downstream check would pass, because the
    object digests it compares against come from the replaced manifest.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    build_id: str
    layer: LakeLayer
    contract_version: int = Field(ge=1)
    manifest_sha256: str
    data_as_of: date
    coverage_status: CoverageStatus
    totals: ManifestTotals

    @field_validator("build_id")
    @classmethod
    def validate_build_id(cls, value: str) -> str:
        return validate_identifier(value, label="build_id")

    @field_validator("manifest_sha256")
    @classmethod
    def validate_manifest_digest(cls, value: str) -> str:
        return validate_sha256(value)


class ReleaseManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    manifest_version: Literal[2]
    release_id: str
    profile: ReleaseProfile
    created_at: datetime
    data_as_of: date
    datasets: Mapping[str, ReleaseDataset] = Field(min_length=1)

    @field_validator("release_id")
    @classmethod
    def validate_release_id(cls, value: str) -> str:
        return validate_identifier(value, label="release_id")

    @field_validator("created_at")
    @classmethod
    def validate_created_at(cls, value: datetime) -> datetime:
        if value.utcoffset() != timedelta(0):
            raise ValueError("created_at must be UTC")
        return value

    @field_validator("datasets")
    @classmethod
    def validate_datasets(
        cls, values: Mapping[str, ReleaseDataset]
    ) -> Mapping[str, ReleaseDataset]:
        for dataset in values:
            validate_dataset_name(dataset)
        return MappingProxyType(dict(values))

    @field_serializer("datasets")
    def serialize_datasets(self, values: Mapping[str, ReleaseDataset]) -> dict[str, ReleaseDataset]:
        return dict(values)

    @model_validator(mode="after")
    def validate_inventory(self) -> ReleaseManifest:
        if self.data_as_of != min(item.data_as_of for item in self.datasets.values()):
            raise ValueError("release data_as_of must equal the oldest dataset watermark")
        return self


class ReleaseDatasetPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    dataset: str
    required: bool
    require_complete_coverage: bool = True
    """Whether this dataset must prove complete coverage to enter a release.

    A source with no fetch record cannot prove it, and refusing it would mean the lake
    can never carry it. Serving what it holds while saying so is the honest state; the
    flag is per dataset because completeness is a property of what records the source,
    not of the release the dataset happens to join.
    """
    allow_partial_native_l1: bool = False
    """Allow partial coverage only when every partition has exclusively native lineage."""

    @field_validator("dataset")
    @classmethod
    def validate_dataset(cls, value: str) -> str:
        return validate_dataset_name(value)


class ReleasePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    policy_version: Literal[1]
    profile: ReleaseProfile
    datasets: tuple[ReleaseDatasetPolicy, ...] = Field(min_length=1)
    max_manifest_bytes: int = Field(gt=0)
    max_objects: int = Field(gt=0)
    # Current production always requires native membership; generic historical
    # immutable graph fixtures may describe the old physical source.
    native_receipt_owner: bool = False

    @model_validator(mode="after")
    def validate_dataset_inventory(self) -> ReleasePolicy:
        names = [item.dataset for item in self.datasets]
        if len(names) != len(set(names)):
            raise ValueError("release policy datasets cannot contain duplicates")
        if not any(item.required for item in self.datasets):
            raise ValueError("release policy requires at least one dataset")
        return self


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _load_json_object(raw: str | bytes) -> dict[str, object]:
    wire_bytes = raw if isinstance(raw, bytes) else raw.encode()
    if len(wire_bytes) > MAX_LAKE_JSON_BYTES:
        raise ValueError("lake JSON payload exceeds the wire size limit")
    try:
        payload = json.loads(wire_bytes, object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("invalid JSON payload") from None
    if not isinstance(payload, dict):
        raise ValueError("JSON root must be an object")
    return payload


def _validate_payload[LakeModelT: BaseModel](
    payload: dict[str, object], model: type[LakeModelT]
) -> LakeModelT:
    try:
        canonical = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return model.model_validate_json(canonical)
    except ValidationError as exc:
        error = exc.errors(
            include_url=False,
            include_context=False,
            include_input=False,
        )[0]
        location = ".".join(str(item) for item in error["loc"]) or "root"
        raise ValueError(f"invalid {model.__name__}: {error['type']} at {location}") from None


def load_lake_model_json[LakeModelT: BaseModel](
    raw: str | bytes, model: type[LakeModelT]
) -> LakeModelT:
    """Parse one lake wire model with duplicate-key rejection and redacted errors."""
    return _validate_payload(_load_json_object(raw), model)


def canonical_lake_model_bytes(model: BaseModel) -> bytes:
    """Serialize one validated lake model for immutable storage and digesting."""
    return canonical_json(model.model_dump(mode="json")) + b"\n"


def validate_dataset_contract(manifest: DatasetManifest, contract: LakeDataset) -> None:
    """Accept a concrete owner schema without consulting a global domain registry."""
    if manifest.dataset != contract.name:
        raise ValueError("dataset name does not match its owner contract")
    if manifest.layer != contract.layer:
        raise ValueError("dataset layer does not match its current contract")
    if manifest.contract_version != contract.contract_version:
        raise ValueError(
            f"dataset {manifest.dataset} publishes contract v{manifest.contract_version}; "
            f"this reader accepts only v{contract.contract_version}"
        )
    if tuple(manifest.partition_by) != contract.partition_by:
        raise ValueError("dataset contract version pins its partition layout")


class ReleasePolicyReason(StrEnum):
    PROFILE_MISMATCH = "profile_mismatch"
    UNKNOWN_POLICY_DATASET = "unknown_policy_dataset"
    UNKNOWN_RELEASE_DATASET = "unknown_release_dataset"
    REQUIRED_DATASET_MISSING = "required_dataset_missing"
    MANIFEST_SET_MISMATCH = "manifest_set_mismatch"
    SOURCE_GENERATION_MISMATCH = "source_generation_mismatch"
    MANIFEST_IDENTITY_MISMATCH = "manifest_identity_mismatch"
    MANIFEST_CLOCK_MISMATCH = "manifest_clock_mismatch"
    DATASET_CONTRACT_MISMATCH = "dataset_contract_mismatch"
    MANIFEST_DIGEST_MISMATCH = "manifest_digest_mismatch"
    MANIFEST_INVENTORY_MISMATCH = "manifest_inventory_mismatch"
    INCOMPLETE_COVERAGE = "incomplete_coverage"
    EMPTY_DATASET = "empty_dataset"
    POPULATION_MISSING = "population_missing"
    MANIFEST_BUDGET_EXCEEDED = "manifest_budget_exceeded"
    OBJECT_BUDGET_EXCEEDED = "object_budget_exceeded"


class ReleasePolicyError(ValueError):
    """Keep detailed errors local; callers may disclose only the code and known dataset."""

    def __init__(
        self, message: str, *, reason: ReleasePolicyReason, dataset: str | None = None
    ) -> None:
        super().__init__(message)
        self.reason = ReleasePolicyReason(reason)
        self.dataset = dataset


def validate_release_policy(
    release: ReleaseManifest,
    manifests: Mapping[str, DatasetManifest],
    *,
    policy: ReleasePolicy,
    catalog: Mapping[str, LakeDataset],
) -> None:
    """Validate this release's structure and current publication requirements.

    Freshness is a consumer concern; a paused source must not block unrelated reads.
    """
    catalog = freeze_catalog(catalog)
    if release.profile != policy.profile:
        raise ReleasePolicyError(
            "release profile differs from the supplied acceptance policy",
            reason=ReleasePolicyReason.PROFILE_MISMATCH,
        )
    policy_by_dataset = {item.dataset: item for item in policy.datasets}
    if not policy_by_dataset.keys() <= catalog.keys():
        raise ReleasePolicyError(
            "release policy references a dataset missing from its catalog",
            reason=ReleasePolicyReason.UNKNOWN_POLICY_DATASET,
        )
    unknown = set(release.datasets) - set(policy_by_dataset)
    if unknown:
        raise ReleasePolicyError(
            "release contains a dataset outside its profile",
            reason=ReleasePolicyReason.UNKNOWN_RELEASE_DATASET,
        )
    required = {item.dataset for item in policy.datasets if item.required}
    if not required.issubset(release.datasets):
        raise ReleasePolicyError(
            "release is missing a required dataset",
            reason=ReleasePolicyReason.REQUIRED_DATASET_MISSING,
            dataset=min(required - release.datasets.keys()),
        )
    if set(manifests) != set(release.datasets):
        raise ReleasePolicyError(
            "release validation requires every referenced dataset manifest",
            reason=ReleasePolicyReason.MANIFEST_SET_MISMATCH,
        )
    # Whether these datasets are one picture of the store at all comes before what the
    # picture says.
    validate_source_generations(release, manifests)
    if (
        policy.native_receipt_owner
        and (raw := manifests.get("equity_web.source_responses")) is not None
        and raw.receipt_object_set_source() is None
    ):
        raise ReleasePolicyError(
            "production Market requires the native public-page original owner",
            reason=ReleasePolicyReason.SOURCE_GENERATION_MISMATCH,
            dataset="equity_web.source_responses",
        )

    total_manifest_bytes = len(canonical_lake_model_bytes(release))
    total_objects = 0
    for dataset, release_dataset in release.datasets.items():
        manifest = manifests[dataset]
        dataset_policy = policy_by_dataset[dataset]
        if manifest.dataset != dataset:
            raise ReleasePolicyError(
                f"{dataset}: release accepts matching lake dataset manifests only",
                reason=ReleasePolicyReason.MANIFEST_IDENTITY_MISMATCH,
                dataset=dataset,
            )
        if manifest.created_at > release.created_at:
            raise ReleasePolicyError(
                f"{dataset}: release cannot predate a referenced dataset manifest",
                reason=ReleasePolicyReason.MANIFEST_CLOCK_MISMATCH,
                dataset=dataset,
            )
        try:
            validate_dataset_contract(manifest, catalog[dataset])
        except ValueError as error:
            raise ReleasePolicyError(
                str(error), reason=ReleasePolicyReason.DATASET_CONTRACT_MISMATCH, dataset=dataset
            ) from error
        manifest_bytes = canonical_lake_model_bytes(manifest)
        if release_dataset.manifest_sha256 != sha256(manifest_bytes).hexdigest():
            raise ReleasePolicyError(
                f"{dataset}: release dataset manifest digest does not match",
                reason=ReleasePolicyReason.MANIFEST_DIGEST_MISMATCH,
                dataset=dataset,
            )
        if (
            release_dataset.build_id != manifest.build_id
            or release_dataset.layer != manifest.layer
            or release_dataset.contract_version != manifest.contract_version
            or release_dataset.data_as_of != manifest.data_as_of
            or release_dataset.coverage_status != manifest.coverage_status
            or release_dataset.totals != manifest.totals
        ):
            raise ReleasePolicyError(
                f"{dataset}: release dataset inventory does not match its manifest",
                reason=ReleasePolicyReason.MANIFEST_INVENTORY_MISMATCH,
                dataset=dataset,
            )
        native_partial = (
            dataset_policy.allow_partial_native_l1
            and manifest.coverage_status == "partial"
            and all(
                partition.sources
                and all(source.kind == "native_l1" for source in partition.sources)
                for partition in manifest.partitions
            )
        )
        if (
            dataset_policy.require_complete_coverage
            and manifest.coverage_status != "complete"
            and not native_partial
        ):
            raise ReleasePolicyError(
                f"{dataset}: coverage is {manifest.coverage_status}, but its profile requires "
                "complete",
                reason=ReleasePolicyReason.INCOMPLETE_COVERAGE,
                dataset=dataset,
            )
        if manifest.totals.rows == 0:
            raise ReleasePolicyError(
                f"{dataset}: a published dataset must contain observations",
                reason=ReleasePolicyReason.EMPTY_DATASET,
                dataset=dataset,
            )
        if catalog[dataset].population_column is not None and manifest.population_count is None:
            raise ReleasePolicyError(
                f"{dataset}: does not report the population declared by its contract",
                reason=ReleasePolicyReason.POPULATION_MISSING,
                dataset=dataset,
            )
        total_manifest_bytes += len(manifest_bytes)
        total_objects += manifest.totals.objects

    if total_manifest_bytes > policy.max_manifest_bytes:
        raise ReleasePolicyError(
            "release manifest graph exceeds the profile byte budget",
            reason=ReleasePolicyReason.MANIFEST_BUDGET_EXCEEDED,
        )
    if total_objects > policy.max_objects:
        raise ReleasePolicyError(
            "release object inventory exceeds the profile budget",
            reason=ReleasePolicyReason.OBJECT_BUDGET_EXCEEDED,
        )


def validate_source_generations(
    release: ReleaseManifest, manifests: Mapping[str, DatasetManifest]
) -> None:
    """SQLite-backed datasets share a seal; derived L2 names exact lake or native L1."""
    seals: set[tuple[str, str, int]] = set()
    has_receipt_object_set = False
    for manifest in manifests.values():
        if manifest.receipt_object_set_source() is not None:
            _require_receipt_headers(release, manifests, manifest)
            has_receipt_object_set = True
        sources = {source for partition in manifest.partitions for source in partition.sources}
        sqlite_sources = {
            source for source in sources if isinstance(source, SQLiteSnapshotSourceRef)
        }
        l1_sources = {source for source in sources if isinstance(source, L1DatasetSourceRef)}
        native_sources = {source for source in sources if isinstance(source, NativeL1SourceRef)}
        if native_sources and (manifest.layer != "l2_processed" or len(native_sources) != 1):
            raise ReleasePolicyError(
                "native L2 must reference exactly one fixed selection",
                reason=ReleasePolicyReason.SOURCE_GENERATION_MISMATCH,
                dataset=manifest.dataset,
            )
        if sum(bool(group) for group in (sqlite_sources, l1_sources, native_sources)) > 1:
            raise ReleasePolicyError(
                f"{manifest.dataset} mixes SQLite and L1 source generations",
                reason=ReleasePolicyReason.SOURCE_GENERATION_MISMATCH,
                dataset=manifest.dataset,
            )
        if sqlite_sources:
            if len(sqlite_sources) != 1:
                raise ReleasePolicyError(
                    f"{manifest.dataset} must reference exactly one SQLite snapshot generation",
                    reason=ReleasePolicyReason.SOURCE_GENERATION_MISMATCH,
                    dataset=manifest.dataset,
                )
            sqlite_source = next(iter(sqlite_sources))
            seals.add((sqlite_source.source_id, sqlite_source.sha256, sqlite_source.schema_version))
        for source in l1_sources:
            target = release.datasets.get(source.dataset)
            if (
                manifest.layer != "l2_processed"
                or target is None
                or target.layer != "l1_source"
                or target.build_id != source.build_id
                or target.manifest_sha256 != source.sha256
            ):
                raise ReleasePolicyError(
                    f"{manifest.dataset} does not reference the release's exact L1 dataset",
                    reason=ReleasePolicyReason.SOURCE_GENERATION_MISMATCH,
                    dataset=manifest.dataset,
                )
    if "equity_web.receipt_headers" in manifests and not has_receipt_object_set:
        raise ReleasePolicyError(
            "receipt headers require the native receipt object set in the same release",
            reason=ReleasePolicyReason.SOURCE_GENERATION_MISMATCH,
            dataset="equity_web.receipt_headers",
        )
    if len(seals) > 1:
        raise ReleasePolicyError(
            "lake release datasets must share one SQLite snapshot generation",
            reason=ReleasePolicyReason.SOURCE_GENERATION_MISMATCH,
        )


def _require_receipt_headers(
    release: ReleaseManifest,
    manifests: Mapping[str, DatasetManifest],
    raw: DatasetManifest,
) -> None:
    """A cold receipt owner and its derived hot membership enter the same release."""
    header = manifests.get("equity_web.receipt_headers")
    raw_entry = release.datasets.get(raw.dataset)
    if raw_entry is None:
        raise ReleasePolicyError(
            "receipt object set is absent from the release",
            reason=ReleasePolicyReason.SOURCE_GENERATION_MISMATCH,
            dataset=raw.dataset,
        )
    expected_source = L1DatasetSourceRef(
        kind="l1_dataset",
        dataset=raw.dataset,
        build_id=raw.build_id,
        key=dataset_manifest_key(dataset=raw.dataset, build_id=raw.build_id),
        source_id=f"l1-{raw_entry.manifest_sha256[:24]}",
        sha256=raw_entry.manifest_sha256,
    )

    def counts(manifest: DatasetManifest) -> dict[tuple[tuple[str, PartitionValue], ...], int]:
        return {
            tuple(sorted(part.values.items())): sum(obj.rows for obj in part.objects)
            for part in manifest.partitions
        }

    if (
        header is None
        or header.layer != "l2_processed"
        or header.partition_by != raw.partition_by
        or header.totals.rows != raw.totals.rows
        or header.coverage_start != raw.coverage_start
        or header.data_as_of != raw.data_as_of
        or header.coverage_status != raw.coverage_status
        or header.population_count != raw.population_count
        or header.unavailable_dates != raw.unavailable_dates
        or counts(header) != counts(raw)
        or any(part.sources != (expected_source,) for part in header.partitions)
    ):
        raise ReleasePolicyError(
            "receipt headers must describe the same fixed raw membership",
            reason=ReleasePolicyReason.SOURCE_GENERATION_MISMATCH,
            dataset=raw.dataset,
        )
