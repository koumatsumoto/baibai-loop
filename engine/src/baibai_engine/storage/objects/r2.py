"""S3互換object転送。snapshotや候補政策を解釈せず、指定keyと条件だけを扱う。"""

from __future__ import annotations

import base64
import hashlib
import logging
import math
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, Never, Protocol, runtime_checkable

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)

from baibai_engine.storage.filesystem import fsync_directory

if TYPE_CHECKING:
    from botocore.awsrequest import AWSResponse
    from botocore.exceptions import _ClientErrorResponseTypeDef
    from botocore.model import OperationModel
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import (
        CompletedPartTypeDef,
        GetObjectRequestTypeDef,
        PutObjectRequestTypeDef,
    )

_TRANSPORT_ERRORS = (
    ConnectTimeoutError,
    ReadTimeoutError,
    ConnectionClosedError,
    EndpointConnectionError,
)

# Preserve the established per-attempt transfer budget and conditional-write errors.
_R2_ACCOUNT_ID = re.compile(r"^[0-9a-f]{32}$")

_BASE_OPERATION_TIMEOUT_SECONDS = 120

_MIN_TRANSFER_BYTES_PER_SECOND = 4 * 1024 * 1024
_MULTIPART_PART_BYTES = 64 * 1024 * 1024
_MULTIPART_MAX_PARTS = 10_000
_MULTIPART_COMPLETE_RETRY_EVENT = "needs-retry.s3.CompleteMultipartUpload"


class LakePublishError(RuntimeError):
    pass


class R2Error(LakePublishError):
    """R2 operation failed; source-contract errors keep the broader base type."""

    def __init__(self, message: str, *, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status

    @property
    def transport_uncertain(self) -> bool:
        """An identified transport failure, not an unclassified response or credentials error."""
        return self.http_status is None and isinstance(self.__cause__, _TRANSPORT_ERRORS)


class LakeCASConflict(LakePublishError):
    pass


class R2PinnedObjectMismatch(R2Error):
    """The same response that supplied the body did not name the requested version."""


class R2OperationStopped(BaseException):
    """A requested fail-closed pass must not continue through source error handlers."""

    def __init__(self, *args: object, http_status: int | None = None) -> None:
        super().__init__(*args)
        self.http_status = http_status


def _reject_multipart_complete_retry(
    *,
    response: tuple[AWSResponse, dict[str, Any]] | None,
    caught_exception: Exception | None,
    **_: object,
) -> None:
    # S3's region redirector is independent of Config.total_max_attempts.
    # Fail before it can change signing region, issue HeadBucket or resend Complete.
    if caught_exception is not None:
        raise caught_exception
    if response is not None and (response[0].status_code >= 300 or "Error" in response[1]):
        parsed = response[1]
        error = ClientError(
            {
                "Error": parsed.get("Error", {}),
                "ResponseMetadata": parsed.get("ResponseMetadata", {}),
            },
            "CompleteMultipartUpload",
        )
        if _error_code(error) == "AuthorizationHeaderMalformed" and _http_status(error) not in {
            401,
            403,
            429,
        }:
            raise R2OperationStopped("R2 multipart completion authorization was rejected")
        raise error


def _retry_after(error: ClientError) -> str | int | None:
    headers = _response_metadata(error).get("HTTPHeaders")
    value = headers.get("retry-after") if isinstance(headers, Mapping) else None
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 128:
        return "invalid"
    if value.isascii() and value.isdecimal():
        return int(value)
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            return "invalid"
        return parsed.astimezone(UTC).isoformat()
    except (TypeError, ValueError, OverflowError):
        return "invalid"


class _SerialRequests:
    def __init__(self, interval: float) -> None:
        self.interval = interval
        self.lock = Lock()
        self.next_start = 0.0
        self.stopped = False
        self.request_count = 0
        self.occupied_seconds = 0.0

    def check(self) -> None:
        if self.stopped:
            raise R2Error("R2 serial request scope stopped after HTTP 429")

    @contextmanager
    def request(self, operation: str) -> Iterator[None]:
        with self.lock:
            self.check()
            started = time.monotonic()
            delay = self.next_start - started
            if delay > 0:
                time.sleep(delay)
            self.request_count += 1
            try:
                yield
            except ClientError as error:
                status = _response_metadata(error).get("HTTPStatusCode")
                if status in (429, "429") or _error_code(error) == "429":
                    self.stopped = True
                    logging.getLogger(__name__).warning(
                        "R2 serial request stopped: operation=%s status=%s retry_after=%s",
                        operation,
                        _http_status(error) or "unknown",
                        _retry_after(error),
                    )
                raise
            finally:
                # Completion-based spacing also covers client setup and streamed bodies.
                completed = time.monotonic()
                self.occupied_seconds += completed - started
                self.next_start = completed + self.interval


@dataclass(frozen=True)
class RemoteObject:
    etag: str
    size: int
    metadata: Mapping[str, str]
    content_type: str
    # Optional transport-generation clock, not object contents or source receipt time.
    last_modified: datetime | None = field(default=None, compare=False)


class ObjectStore(Protocol):
    def head(self, key: str) -> RemoteObject | None: ...

    def get_bytes(self, key: str) -> bytes: ...

    def download_file(self, key: str, path: Path, *, expect_bytes: int | None = None) -> None: ...

    def put_file(
        self,
        key: str,
        path: Path,
        *,
        sha256: str,
        content_md5: str,
        content_type: str,
        if_match: str | None = None,
        if_none_match: bool = False,
    ) -> RemoteObject: ...


@contextmanager
def ordered_object_heads[T](
    store: ObjectStore, items: Iterable[T], *, key: Callable[[T], str]
) -> Iterator[Iterator[tuple[T, RemoteObject | None]]]:
    """Overlap bounded immutable HEADs, in input order; the caller owns writes."""

    def inspect(item: T) -> tuple[T, RemoteObject | None]:
        return item, store.head(key(item))

    with ThreadPoolExecutor(max_workers=8) as workers:
        yield workers.map(inspect, items, buffersize=8)


class PinnedDownloadStore(ObjectStore, Protocol):
    """The streamed response must be the selected object generation."""

    def download_file(
        self,
        key: str,
        path: Path,
        *,
        expect_bytes: int | None = None,
        expect_etag: str | None = None,
    ) -> None: ...


def _refuse_exact_reissue(
    *,
    operation: OperationModel,
    response: tuple[AWSResponse, _ClientErrorResponseTypeDef] | None = None,
    **_: object,
) -> None:
    # Region redirect is independent of total_max_attempts and can send a
    # second signed request or a HeadBucket probe. Surface the original failure.
    if response is not None and response[0].status_code >= 300:
        raise ClientError(response[1], operation.name)


@runtime_checkable
class ImmutableObjectDeleter(ObjectStore, Protocol):
    def delete_object(self, key: str) -> None: ...


@runtime_checkable
class ObjectMetadataReader(Protocol):
    """Optional atomic GET response access; byte-only stores retain their read contract."""

    def get_bytes_with_metadata(self, key: str) -> tuple[bytes, RemoteObject] | None: ...


@runtime_checkable
class VerifiedObjectReader(Protocol):
    """Optional bounded read of fixed bytes, including pre-body metadata checks."""

    def get_verified_bytes(self, key: str, *, sha256: str, max_bytes: int) -> bytes | None: ...


@runtime_checkable
class VerifiedObjectMetadataReader(Protocol):
    """Bounded fixed-object bytes and their metadata from one verified response."""

    def get_verified_object(
        self, key: str, *, sha256: str, max_bytes: int
    ) -> tuple[bytes, RemoteObject] | None: ...


@runtime_checkable
class CheckedObjectMetadataReader(Protocol):
    """Bounded bytes with same-response metadata and body-integrity validation."""

    def get_checked_object(
        self, key: str, *, max_bytes: int
    ) -> tuple[bytes, RemoteObject] | None: ...


@runtime_checkable
class ImmutableMultipartWriter(Protocol):
    def put_immutable_multipart_file(
        self,
        key: str,
        path: Path,
        *,
        size: int,
        sha256: str,
        content_md5: str,
        content_type: str,
        while_held: Callable[[], None],
    ) -> RemoteObject: ...


class Boto3R2Store:
    """S3-compatible R2 adapter with reusable in-process connections."""

    def __init__(
        self,
        *,
        bucket: str,
        env: Mapping[str, str] | None = None,
        verify_put_with_head: bool = True,
        socket_timeout_seconds: int | None = None,
    ) -> None:
        if socket_timeout_seconds is not None and (
            type(socket_timeout_seconds) is not int or socket_timeout_seconds < 1
        ):
            raise ValueError("socket timeout must be a positive integer")
        self._socket_timeout_seconds = socket_timeout_seconds
        source = dict(os.environ if env is None else env)
        account_id = _required(source, "R2_ACCOUNT_ID")
        if _R2_ACCOUNT_ID.fullmatch(account_id) is None:
            raise LakePublishError("R2_ACCOUNT_ID must be 32 lowercase hexadecimal characters")
        self.bucket = bucket
        self.endpoint = f"https://{account_id}.r2.cloudflarestorage.com"
        self.access_key_id = _required(source, "R2_ACCESS_KEY_ID")
        self.secret_access_key = _required(source, "R2_SECRET_ACCESS_KEY")
        self._clients: dict[tuple[int, int, bool], S3Client] = {}
        self._serial: _SerialRequests | None = None
        self._scope_lock = Lock()
        self.verify_put_with_head = verify_put_with_head
        mode = source.get("R2_STOP_ON_REJECTION", "0")
        if mode not in {"0", "1"}:
            raise ValueError("invalid R2 rejection stop mode")
        self._stop_on_rejection = mode == "1"
        stop_file = source.get("R2_REJECTION_STOP_FILE")
        self._stop_file = Path(stop_file) if stop_file else None
        if self._stop_file is not None and (
            not self._stop_on_rejection
            or not self._stop_file.is_absolute()
            or not self._stop_file.parent.is_dir()
        ):
            raise ValueError(
                "R2 rejection stop file requires strict mode and an existing directory"
            )
        self._rejected = False
        self._rejection_lock = Lock()
        self._fixed_worker_admit: Callable[[], None] | None = None
        self._fixed_worker_rejection: int | None = None

    @property
    def allows_read_ahead(self) -> bool:
        """For an exclusive owner, allow bounded reads without changing request policy."""
        return (
            not self._stop_on_rejection
            and self._serial is None
            and self._fixed_worker_admit is None
        )

    @contextmanager
    def fixed_get_worker_scope(self, admit: Callable[[], None]) -> Iterator[bool]:
        """Opt an exclusive owner into fixed reads and join every worker before leaving."""
        with self._scope_lock:
            if not self._stop_on_rejection and self._serial is None:
                self._fixed_worker_admit = admit
                try:
                    yield True
                finally:
                    self._fixed_worker_admit = None
                    self._fixed_worker_rejection = None
                return
        yield False

    def _admit_fixed_worker_read(self) -> None:
        if self._fixed_worker_admit is None:
            return
        # A worker waiting for client/other prep time is not yet admitted. Already
        # admitted SDK calls can finish under the existing socket/attempt bounds.
        with self._rejection_lock:
            if self._fixed_worker_rejection is not None:
                raise R2OperationStopped(
                    "R2 fixed-read scope previously stopped",
                    http_status=self._fixed_worker_rejection,
                )
            self._fixed_worker_admit()

    @contextmanager
    def serial_requests(self, *, min_interval_seconds: float) -> Iterator[_SerialRequests]:
        """Pace one joined group of small-object requests; never retry a 429.

        The caller must join its workers before leaving this store-wide scope.
        Unrelated work should use another store. The default adapter is unchanged.
        """
        if not math.isfinite(min_interval_seconds) or min_interval_seconds <= 0:
            raise ValueError("serial request interval must be positive and finite")
        state = _SerialRequests(min_interval_seconds)
        with self._scope_lock:
            if self._serial is not None:
                raise ValueError("serial request scopes cannot overlap")
            self._serial = state
        try:
            yield state
            state.check()
        finally:
            with self._scope_lock:
                self._serial = None

    @contextmanager
    def _request(self, operation: str, *, fixed_read: bool = False) -> Iterator[None]:
        # Serialize this strict store so queued requests cannot pass a rejection.
        # A shared file also stops subsequent stores and child processes; already
        # in-flight requests owned by other processes cannot be recalled.
        with self._rejection_lock if self._stop_on_rejection else nullcontext():
            if self._rejected or (self._stop_file is not None and self._stop_file.exists()):
                raise R2OperationStopped("R2 operation previously stopped")
            if self._fixed_worker_admit is not None and not fixed_read:
                raise ValueError(
                    "R2 fixed-read worker scope permits only one-attempt checked reads"
                )
            state = self._serial
            try:
                with state.request(operation) if state is not None else nullcontext():
                    yield
            except ClientError as error:
                status = _http_status(error)
                if self._fixed_worker_admit is not None and status in {403, 429}:
                    # Authorization and throttling take precedence over an inconsistent
                    # service error code. Do not change other callers' error classification.
                    with self._rejection_lock:
                        if self._fixed_worker_rejection is None:
                            self._fixed_worker_rejection = status
                        rejection = self._fixed_worker_rejection
                    raise R2OperationStopped(
                        f"R2 fixed-read scope stopped after HTTP {rejection}", http_status=rejection
                    ) from None
                if not self._stop_on_rejection or status not in {403, 429}:
                    raise
                self._rejected = True
                if self._stop_file is not None:
                    try:
                        descriptor = os.open(
                            self._stop_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                        )
                        with os.fdopen(descriptor, "w") as output:
                            output.write(f"{status}\n")
                            output.flush()
                            os.fsync(output.fileno())
                        fsync_directory(self._stop_file.parent)
                    except FileExistsError:
                        pass
                    except OSError:
                        raise R2OperationStopped(
                            "R2 rejection stop could not be persisted", http_status=status
                        ) from None
                raise R2OperationStopped(
                    f"R2 operation stopped after HTTP {status}", http_status=status
                ) from None

    def _client(
        self, payload_bytes: int | None = None, *, single_attempt: bool = False
    ) -> S3Client:
        timeout = self._socket_timeout_seconds or _operation_timeout(payload_bytes)
        attempts = 1 if single_attempt or self._stop_on_rejection or self._serial is not None else 3
        cache_key = (timeout, attempts, single_attempt)
        cached = self._clients.get(cache_key)
        if cached is not None:
            return cached
        # A store can be owned by a prefetch worker; never share boto3's default
        # session while separate workers construct their clients.
        client = boto3.session.Session().client(
            "s3",
            endpoint_url=self.endpoint,
            region_name="auto",
            aws_access_key_id=self.access_key_id,
            aws_secret_access_key=self.secret_access_key,
            config=Config(
                connect_timeout=self._socket_timeout_seconds or _BASE_OPERATION_TIMEOUT_SECONDS,
                read_timeout=timeout,
                retries={"mode": "standard", "total_max_attempts": attempts},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )
        if single_attempt:
            for operation in ("DeleteObject", "GetObject", "HeadObject", "PutObject"):
                client.meta.events.register_first(
                    f"needs-retry.s3.{operation}", _refuse_exact_reissue
                )
        self._clients[cache_key] = client
        return client

    def close(self) -> None:
        """Release the connections owned by this store."""
        for client in self._clients.values():
            client.close()
        self._clients.clear()

    def delete_object(self, key: str) -> None:
        """Delete one detached immutable key; the owner verifies its absence."""
        try:
            with self._request("delete-object"):
                self._client(single_attempt=True).delete_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            _raise_r2_error("delete-object", exc, key=key)
        except BotoCoreError as exc:
            _log_r2_failure("delete-object", exc, key=key)
            raise R2Error("R2 delete-object failed") from exc

    def head(
        self, key: str, *, single_attempt: bool = False, require_http_404: bool = False
    ) -> RemoteObject | None:
        try:
            with self._request("head-object", fixed_read=single_attempt):
                client = self._client(single_attempt=True) if single_attempt else self._client()
                self._admit_fixed_worker_read()
                value = client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if _object_not_found(exc, require_http_404=single_attempt or require_http_404):
                return None
            _raise_r2_error("head-object", exc, key=key)
        except (ConnectTimeoutError, ReadTimeoutError) as exc:
            _log_r2_failure("head-object", exc, key=key)
            raise R2Error("R2 head-object timed out") from exc
        except BotoCoreError as exc:
            _log_r2_failure("head-object", exc, key=key)
            raise R2Error("R2 head-object failed") from exc
        return _remote_object(value)

    def iter_objects(self, prefix: str) -> Iterator[tuple[str, int]]:
        """List keys and sizes under one prefix without downloading object bodies."""
        if self._serial is not None:
            raise ValueError("serial request scope supports small objects, not listing")
        try:
            pages = iter(
                self._client()
                .get_paginator("list_objects_v2")
                .paginate(Bucket=self.bucket, Prefix=prefix)
            )
            while True:
                try:
                    with self._request("list-objects"):
                        page = next(pages)
                except StopIteration:
                    break
                for item in page.get("Contents", []):
                    yield item["Key"], item["Size"]
        except ClientError as exc:
            _raise_r2_error("list-objects", exc)
        except BotoCoreError as exc:
            _log_r2_failure("list-objects", exc)
            raise R2Error("R2 list-objects failed") from exc

    def get_bytes(self, key: str) -> bytes:
        try:
            with self._request("get-object"):
                response = self._client().get_object(Bucket=self.bucket, Key=key)
                body = response["Body"]
                try:
                    return body.read()
                finally:
                    body.close()
        except (ConnectTimeoutError, ReadTimeoutError) as exc:
            _log_r2_failure("get-object", exc, key=key)
            raise R2Error("R2 get-object timed out") from exc
        except ClientError as exc:
            _raise_r2_error("get-object", exc, key=key)
        except BotoCoreError as exc:
            _log_r2_failure("get-object", exc, key=key)
            raise R2Error("R2 get-object failed") from exc

    def get_bytes_with_metadata(
        self, key: str, *, require_http_404: bool = False
    ) -> tuple[bytes, RemoteObject] | None:
        """Return the body and metadata from the same GET, without an extra HEAD."""
        try:
            with self._request("get-object"):
                response = self._client().get_object(Bucket=self.bucket, Key=key)
                body = response["Body"]
                try:
                    return body.read(), _remote_object(response)
                finally:
                    body.close()
        except (ConnectTimeoutError, ReadTimeoutError) as exc:
            _log_r2_failure("get-object", exc, key=key)
            raise R2Error("R2 get-object timed out") from exc
        except ClientError as exc:
            if _object_not_found(exc, require_http_404=require_http_404):
                return None
            _raise_r2_error("get-object", exc, key=key)
        except BotoCoreError as exc:
            _log_r2_failure("get-object", exc, key=key)
            raise R2Error("R2 get-object failed") from exc

    def get_verified_bytes(self, key: str, *, sha256: str, max_bytes: int) -> bytes | None:
        result = self.get_verified_object(key, sha256=sha256, max_bytes=max_bytes)
        return result[0] if result is not None else None

    def get_verified_object(
        self, key: str, *, sha256: str, max_bytes: int, single_attempt: bool = False
    ) -> tuple[bytes, RemoteObject] | None:
        if re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
            raise ValueError("invalid fixed object read contract")
        return self._get_checked_object(
            key, sha256=sha256, max_bytes=max_bytes, single_attempt=single_attempt
        )

    def get_checked_object(
        self, key: str, *, max_bytes: int, single_attempt: bool = False
    ) -> tuple[bytes, RemoteObject] | None:
        return self._get_checked_object(
            key, sha256=None, max_bytes=max_bytes, single_attempt=single_attempt
        )

    def _get_checked_object(
        self, key: str, *, sha256: str | None, max_bytes: int, single_attempt: bool = False
    ) -> tuple[bytes, RemoteObject] | None:
        """Use one response for bounded metadata/body integrity and an optional fixed digest.

        Check headers before consuming a successful body and read at most its
        declared size plus one byte. SDK error bodies/wire traffic are not bounded
        here. Mutable pointers still require their separate before/after contract.
        """
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("invalid fixed object read contract")
        try:
            with self._request("get-object", fixed_read=single_attempt):
                client = self._client(single_attempt=True) if single_attempt else self._client()
                self._admit_fixed_worker_read()
                response = client.get_object(Bucket=self.bucket, Key=key)
                body = response["Body"]
                try:
                    try:
                        metadata = _remote_object(response)
                    except KeyError as error:
                        # The optional checked read treats incomplete GET metadata as unusable.
                        # Required digest-pinned callers retain the original header failure.
                        if sha256 is not None:
                            raise
                        raise LakePublishError("fixed object is missing or changed") from error
                    digest = metadata.metadata.get("sha256", "")
                    if (
                        not metadata.etag
                        or not 0 < metadata.size <= max_bytes
                        or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                        or (sha256 is not None and digest != sha256)
                    ):
                        raise LakePublishError("fixed object is missing or changed")
                    payload = body.read(metadata.size + 1)
                    if (
                        len(payload) != metadata.size
                        or hashlib.sha256(payload).hexdigest() != digest
                    ):
                        raise LakePublishError("fixed object is missing or changed")
                    return payload, metadata
                finally:
                    body.close()
        except (ConnectTimeoutError, ReadTimeoutError) as exc:
            _log_r2_failure("get-object", exc, key=key)
            raise R2Error("R2 get-object timed out") from exc
        except ClientError as exc:
            if _object_not_found(exc, require_http_404=single_attempt):
                return None
            _raise_r2_error("get-object", exc, key=key)
        except BotoCoreError as exc:
            _log_r2_failure("get-object", exc, key=key)
            raise R2Error("R2 get-object failed") from exc

    def download_file(
        self,
        key: str,
        path: Path,
        *,
        expect_bytes: int | None = None,
        max_bytes: int | None = None,
        expect_etag: str | None = None,
    ) -> None:
        request: GetObjectRequestTypeDef = {"Bucket": self.bucket, "Key": key}
        if expect_etag is not None:
            request["IfMatch"] = f'"{expect_etag}"'
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".part",
        )
        os.close(descriptor)
        temporary_path = Path(temporary_name)
        try:
            with self._request("get-object"):
                response = self._client(expect_bytes).get_object(**request)
                body = response["Body"]
                try:
                    announced = response.get("ContentLength")
                    if expect_etag is not None and (
                        response.get("ETag", "").strip('"') != expect_etag
                        or (expect_bytes is not None and announced != expect_bytes)
                    ):
                        raise R2PinnedObjectMismatch(
                            "R2 get-object response differs from the pinned identity"
                        )
                    if announced is not None:
                        _require_download_size(announced, expect_bytes, max_bytes, complete=True)
                    written = 0
                    with temporary_path.open("wb") as target:
                        while chunk := body.read(8 * 1024 * 1024):
                            written += len(chunk)
                            _require_download_size(written, expect_bytes, max_bytes, complete=False)
                            target.write(chunk)
                        _require_download_size(written, expect_bytes, max_bytes, complete=True)
                        target.flush()
                        os.fsync(target.fileno())
                finally:
                    body.close()
            temporary_path.replace(path)
            fsync_directory(path.parent)
        except (ConnectTimeoutError, ReadTimeoutError) as exc:
            _log_r2_failure("get-object", exc, key=key)
            raise R2Error("R2 get-object timed out") from exc
        except ClientError as exc:
            _raise_r2_error("get-object", exc, key=key)
        except BotoCoreError as exc:
            _log_r2_failure("get-object", exc, key=key)
            raise R2Error("R2 get-object failed") from exc
        finally:
            temporary_path.unlink(missing_ok=True)

    def put_file(
        self,
        key: str,
        path: Path,
        *,
        sha256: str,
        content_md5: str,
        content_type: str,
        if_match: str | None = None,
        if_none_match: bool = False,
        single_attempt: bool = False,
        defer_head_to_readback: bool = False,
    ) -> RemoteObject:
        request: PutObjectRequestTypeDef = {
            "Bucket": self.bucket,
            "Key": key,
            "ContentType": content_type,
            "Metadata": {
                "sha256": sha256,
                "content-md5": content_md5,
                "integrity": "content-md5-v1",
            },
            "ContentMD5": content_md5,
        }
        if if_match is not None:
            # Store identities omit quotes; HTTP entity-tags require them on the wire.
            request["IfMatch"] = f'"{if_match}"'
        if if_none_match:
            request["IfNoneMatch"] = "*"
        try:
            with self._request("put-object"), path.open("rb") as body:
                request["Body"] = body
                size = path.stat().st_size
                client = (
                    self._client(size, single_attempt=True)
                    if single_attempt
                    else self._client(size)
                )
                response = client.put_object(**request)
        except (ConnectTimeoutError, ReadTimeoutError) as exc:
            _log_r2_failure("put-object", exc, key=key)
            raise R2Error("R2 put-object timed out") from exc
        except ClientError as exc:
            _raise_r2_error("put-object", exc, key=key)
        except BotoCoreError as exc:
            _log_r2_failure("put-object", exc, key=key)
            raise R2Error("R2 put-object failed") from exc
        if defer_head_to_readback or not self.verify_put_with_head:
            # The fixed JSON caller verifies the actual response body immediately.
            # Private acquisition uses the acknowledged conditional PUT generation.
            # Content-MD5 verifies the submitted bytes; metadata is part of that PUT.
            # An absent acknowledgement must stop, never be repaired by guessing.
            etag = response.get("ETag", "").strip('"')
            if not etag:
                raise R2Error("R2 put-object acknowledgement lacks a generation")
            return RemoteObject(
                etag=etag,
                size=path.stat().st_size,
                metadata=request["Metadata"],
                content_type=content_type,
            )
        result = self.head(key)
        if result is None:
            raise R2Error("R2 object missing after successful put")
        return result

    def put_immutable_multipart_file(
        self,
        key: str,
        path: Path,
        *,
        size: int,
        sha256: str,
        content_md5: str,
        content_type: str,
        while_held: Callable[[], None],
    ) -> RemoteObject:
        """Create a fresh large object, never retry an uncertain completion."""
        if not self._stop_on_rejection:
            raise R2Error("R2 immutable multipart requires rejection-stop mode")
        part_count = -(-size // _MULTIPART_PART_BYTES)
        if not 2 <= part_count <= _MULTIPART_MAX_PARTS or path.stat().st_size != size:
            raise R2Error("R2 immutable multipart size is not supported")
        metadata = {"sha256": sha256, "content-md5": content_md5, "integrity": "part-md5-v1"}
        whole_sha = hashlib.sha256()
        whole_md5 = hashlib.md5(usedforsecurity=False)
        combined_md5 = hashlib.md5(usedforsecurity=False)
        parts: list[CompletedPartTypeDef] = []
        upload_id = ""
        operation = "create-multipart-upload"
        while_held()
        try:
            with self._request(operation):
                started = self._client().create_multipart_upload(
                    Bucket=self.bucket, Key=key, ContentType=content_type, Metadata=metadata
                )
            upload_id = started.get("UploadId", "")
            if not upload_id:
                raise R2Error("R2 multipart acknowledgement lacks an upload ID")
            operation = "upload-part"
            remaining = size
            with path.open("rb") as source:
                for number in range(1, part_count + 1):
                    length = min(remaining, _MULTIPART_PART_BYTES)
                    payload = source.read(length)
                    if len(payload) != length:
                        raise R2Error("R2 multipart source size changed")
                    part_md5 = hashlib.md5(payload, usedforsecurity=False)
                    whole_sha.update(payload)
                    whole_md5.update(payload)
                    combined_md5.update(part_md5.digest())
                    with self._request(operation):
                        part = self._client(length).upload_part(
                            Bucket=self.bucket,
                            Key=key,
                            UploadId=upload_id,
                            PartNumber=number,
                            Body=payload,
                            ContentLength=length,
                            ContentMD5=base64.b64encode(part_md5.digest()).decode("ascii"),
                        )
                    part_etag = part.get("ETag", "")
                    if part_etag.strip('"') != part_md5.hexdigest():
                        raise R2Error("R2 multipart part acknowledgement differs from its bytes")
                    parts.append({"PartNumber": number, "ETag": part_etag})
                    remaining -= length
                if (
                    source.read(1)
                    or whole_sha.hexdigest() != sha256
                    or base64.b64encode(whole_md5.digest()).decode("ascii") != content_md5
                ):
                    raise R2Error("R2 multipart source bytes changed")

            # Once the second lease check or Complete starts, do not issue an
            # abort on failure: we no longer know the lease or upload outcome.
            operation = "complete-multipart-upload"
            while_held()
            with self._request(operation):
                client = self._client()
                events = client.meta.events
                events.register_first(
                    _MULTIPART_COMPLETE_RETRY_EVENT, _reject_multipart_complete_retry
                )
                try:
                    completed = client.complete_multipart_upload(
                        Bucket=self.bucket,
                        Key=key,
                        UploadId=upload_id,
                        IfNoneMatch="*",
                        MultipartUpload={"Parts": parts},
                    )
                finally:
                    events.unregister(
                        _MULTIPART_COMPLETE_RETRY_EVENT, _reject_multipart_complete_retry
                    )
        except Exception as error:
            # R2OperationStopped and process cancellation are BaseException.
            # They must not trigger more requests. Nor can a timed-out Complete
            # be retried/aborted or declared absent on the strength of a 404.
            denied = isinstance(error, ClientError) and _http_status(error) in {401, 403, 429}
            if upload_id and operation == "upload-part" and not denied:
                # A fresh lease check or explicit abort refusal may veto another
                # request. Only ordinary abort failures leave the primary error.
                while_held()
                with suppress(BotoCoreError):
                    try:
                        with self._request("abort-multipart-upload"):
                            self._client().abort_multipart_upload(
                                Bucket=self.bucket, Key=key, UploadId=upload_id
                            )
                    except ClientError as abort_error:
                        if _http_status(abort_error) in {401, 403, 429}:
                            _raise_r2_error("abort-multipart-upload", abort_error, key=key)
            if isinstance(error, ClientError):
                _raise_r2_error(operation, error, key=key)
            if isinstance(error, BotoCoreError):
                _log_r2_failure(operation, error, key=key)
                raise R2Error(f"R2 {operation} outcome is not confirmed") from error
            raise

        expected_etag = f"{combined_md5.hexdigest()}-{part_count}"
        if completed.get("ETag", "").strip('"') != expected_etag:
            raise R2Error("R2 multipart completion acknowledgement differs from its parts")
        actual = self.head(key)
        if (
            actual is None
            or actual.etag != expected_etag
            or actual.size != size
            or actual.content_type != content_type
            or any(actual.metadata.get(name) != value for name, value in metadata.items())
        ):
            raise R2Error("R2 multipart readback differs from the completed object")
        return actual


def _require_download_size(
    size: int, expected: int | None, maximum: int | None, *, complete: bool
) -> None:
    if maximum is not None and size > maximum:
        raise R2Error(f"R2 get-object exceeds size limit: {maximum}")
    if expected is not None and (size > expected or (complete and size != expected)):
        raise R2Error(f"R2 get-object size mismatch: expected {expected}, got {size}")


def _remote_object(value: Mapping[str, Any]) -> RemoteObject:
    clock = value.get("LastModified")
    return RemoteObject(
        etag=str(value["ETag"]).strip('"'),
        size=int(value["ContentLength"]),
        metadata={str(k): str(v) for k, v in value.get("Metadata", {}).items()},
        content_type=str(value.get("ContentType", "application/octet-stream")),
        last_modified=(
            clock.astimezone(UTC)
            if isinstance(clock, datetime) and clock.utcoffset() is not None
            else None
        ),
    )


def _error_code(error: ClientError) -> str:
    details = error.response.get("Error")
    code = details.get("Code") if isinstance(details, Mapping) else None
    return str(code) if isinstance(code, (str, int)) else ""


def _response_metadata(error: ClientError) -> Mapping[str, Any]:
    metadata = error.response.get("ResponseMetadata")
    return metadata if isinstance(metadata, Mapping) else {}


def _http_status(error: ClientError) -> int | None:
    # Error.Code is a service code, not evidence of the HTTP response status.
    status = _response_metadata(error).get("HTTPStatusCode")
    if isinstance(status, str) and re.fullmatch(r"[1-5][0-9]{2}", status):
        return int(status)
    return status if type(status) is int and 100 <= status <= 599 else None


def _object_not_found(error: ClientError, *, require_http_404: bool) -> bool:
    # A detached read is evidence for deletion; a service code cannot override HTTP status.
    return _error_code(error) in {"404", "NoSuchKey", "NotFound"} and (
        not require_http_404 or _http_status(error) == 404
    )


def _log_r2_failure(
    operation: str, error: ClientError | BotoCoreError, *, key: str | None = None
) -> None:
    status = _http_status(error) if isinstance(error, ClientError) else None
    unavailable = "transport_error" if isinstance(error, _TRANSPORT_ERRORS) else "unknown"
    # Never attach the exception: its message/cause can contain private request data.
    logging.getLogger(__name__).warning(
        "R2 request failed: operation=%s status=%s key_sha256=%s",
        operation,
        status if status is not None else unavailable,
        hashlib.sha256(key.encode("utf-8")).hexdigest() if key is not None else "none",
    )


def _raise_r2_error(operation: str, error: ClientError, *, key: str | None = None) -> Never:
    _log_r2_failure(operation, error, key=key)
    code = _error_code(error)
    status = _response_metadata(error).get("HTTPStatusCode")
    if code in {"PreconditionFailed", "ConditionalRequestConflict", "412", "409"} or status in (
        409,
        412,
    ):
        raise LakeCASConflict(f"R2 conditional write conflict: {operation}") from error
    raise R2Error(f"R2 {operation} failed", http_status=_http_status(error)) from error


def _operation_timeout(payload_bytes: int | None) -> int:
    """Leave time for control-plane latency and a conservative object transfer.

    Botocore applies this budget to each attempt, not the whole retry sequence.
    """
    if payload_bytes is None or payload_bytes <= 0:
        return _BASE_OPERATION_TIMEOUT_SECONDS
    transfer = -(-payload_bytes // _MIN_TRANSFER_BYTES_PER_SECOND)
    return _BASE_OPERATION_TIMEOUT_SECONDS + transfer


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if not value:
        raise LakePublishError(f"required environment variable is missing: {name}")
    return value
