"""Use the exact SDK signing/response path; the fixture runs no network."""

from contextlib import closing
from dataclasses import replace
from io import BytesIO
from urllib.parse import urlsplit

import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import IncompleteReadError, ReadTimeoutError
from botocore.httpsession import URLLib3Session
from tests.helpers.lake_release import lake as lake
from tests.jobs.publication.test_machine_current import HEAD, _candidate
from tests.jobs.publication.test_machine_current import incumbent as incumbent

from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakePublishError,
    R2Error,
    R2OperationStopped,
)
from baibai_engine.storage.snapshots.models import canonical_lake_model_bytes
from baibai_jobs.publication import machine_current as machine
from baibai_jobs.publication.lease import LeaseError

pytestmark = pytest.mark.usefixtures("lake")


class _Raw(BytesIO):
    def stream(self, *_args, **_kwargs):
        yield self.read()


@pytest.mark.parametrize(
    ("status", "code", "region"),
    [
        (301, "PermanentRedirect", "us-west-2"),
        (301, "PermanentRedirect", None),
        (400, "AuthorizationHeaderMalformed", "us-west-2"),
        (500, "InternalError", None),
        (401, "AccessDenied", None),
        (403, "AuthorizationHeaderMalformed", "us-west-2"),
        (429, "AuthorizationHeaderMalformed", "us-west-2"),
        (None, None, None),
        (200, None, None),
    ],
)
def test_machine_head_cas_sends_only_one_signed_put(
    incumbent, tmp_path, monkeypatch, status, code, region
):
    fake, _, base = incumbent
    staged = _candidate(fake, tmp_path, "next")
    payload = canonical_lake_model_bytes(staged.pointer)
    calls = []
    acked = False

    def send(_session, request):
        nonlocal acked
        calls.append(request.method)
        auth = request.headers["Authorization"]
        assert b"AWS4-HMAC-SHA256" in auth
        if request.method == "HEAD":
            # An unguarded SDK can attempt this independent bucket discovery.
            return AWSResponse(request.url, 200, {"x-amz-bucket-region": "us-west-2"}, _Raw())
        assert request.method == "PUT"
        assert request.url.endswith(f"/{HEAD}")
        assert request.headers["If-Match"] == f'"{base.precondition.etag}"'.encode()
        assert b"if-match" in auth
        if calls.count("PUT") > 1 or status == 200:
            acked = True
            return AWSResponse(request.url, 200, {"etag": '"next"'}, _Raw())
        if status is None:
            raise ReadTimeoutError(endpoint_url=request.url)
        headers = {"content-type": "application/xml"}
        if region is not None:
            headers["x-amz-bucket-region"] = region
        detail = f"<Region>{region}</Region>" if region else ""
        return AWSResponse(
            request.url,
            status,
            headers,
            _Raw(f"<Error><Code>{code}</Code>{detail}</Error>".encode()),
        )

    monkeypatch.setattr(URLLib3Session, "send", send)
    # Independent fixtures prove these guards; isolate the real write SDK from
    # pre- and postcondition reader calls so discovery cannot blend into them.
    monkeypatch.setattr(machine, "_require_staged_lake", lambda *_: None)
    monkeypatch.setattr(machine, "_require_members", lambda *_: None)

    def readback(_, *, single_attempt):
        assert single_attempt
        assert status not in {401, 403, 429}, "terminal rejection must stop before reconcile"
        return replace(base, pointer=staged.pointer, payload=payload) if acked else base

    monkeypatch.setattr(machine, "read_pointer_snapshot", readback)
    with closing(
        Boto3R2Store(
            bucket="test-vessel",
            env={
                "R2_ACCOUNT_ID": "a" * 32,
                "R2_ACCESS_KEY_ID": "local-fixture",
                "R2_SECRET_ACCESS_KEY": "local-fixture",
                "R2_STOP_ON_REJECTION": "1",
            },
            verify_put_with_head=False,
        )
    ) as store:
        if status == 200:
            assert (
                machine.activate_machine(store, staged, before_switch=lambda: None).current.payload
                == payload
            )
        else:
            error = (
                R2OperationStopped
                if status in {403, 429}
                else R2Error
                if status == 401
                else machine.MachineSwitchUnconfirmed
            )
            with pytest.raises(error):
                machine.activate_machine(store, staged, before_switch=lambda: None)
    assert calls == ["PUT"]


@pytest.mark.parametrize(
    ("replies", "failure"),
    [
        (("timeout", "ok"), None),
        (("timeout", "timeout"), R2Error),
        (("timeout", "corrupt"), LakePublishError),
        (("missing",), LakePublishError),
        (("redirect",), R2Error),
        ((400,), R2Error),
        ((401,), R2Error),
        ((403,), R2OperationStopped),
        (("timeout", 403), R2OperationStopped),
        ((429,), R2OperationStopped),
    ],
)
def test_machine_retries_only_transport_failure_of_the_staged_manifest(
    incumbent, tmp_path, monkeypatch, replies, failure
):
    fake, _, base = incumbent
    staged = _candidate(fake, tmp_path, "retry-manifest")
    manifest_key = staged.pointer.manifest_key
    members = staged.pointer.machine
    assert members is not None
    payload = canonical_lake_model_bytes(staged.pointer)
    faults = iter(replies)
    calls = []
    lease_checks = []

    def send(_session, request):
        key = urlsplit(request.url).path.removeprefix("/test-vessel/")
        method = request.method
        calls.append((method, key))
        if method == "PUT":
            assert key == HEAD
            assert request.headers["If-Match"] == f'"{base.precondition.etag}"'.encode()
            fake.store_object(key, request.body.read())
            return AWSResponse(request.url, 200, {"etag": fake.values[key].etag}, _Raw())
        stored = fake.values[key]
        body = stored.body
        if key == manifest_key:
            assert method == "GET"
            assert b"/auto/s3/aws4_request" in request.headers["Authorization"]
            fault = next(faults)
            if fault == "timeout":
                raise ReadTimeoutError(endpoint_url=request.url)
            if fault == "corrupt":
                body = b"!" * len(body)
            if fault in {"missing", "redirect"} or isinstance(fault, int):
                headers = {"content-type": "application/xml"}
                detail = ""
                if fault == "missing":
                    status, code = 404, "NoSuchKey"
                elif fault == "redirect":
                    # A redirect lacking a region can trigger an independent HeadBucket.
                    status, code = 301, "PermanentRedirect"
                else:
                    status, code = fault, "AuthorizationHeaderMalformed"
                    headers["x-amz-bucket-region"] = "us-west-2"
                    detail = "<Region>us-west-2</Region>"
                return AWSResponse(
                    request.url,
                    status,
                    headers,
                    _Raw(f"<Error><Code>{code}</Code>{detail}</Error>".encode()),
                )
        return AWSResponse(
            request.url,
            200,
            {
                "etag": stored.etag,
                "content-length": str(len(body)),
                "content-type": stored.content_type,
                **{f"x-amz-meta-{k}": value for k, value in stored.metadata.items()},
            },
            _Raw(body if method == "GET" else b""),
        )

    def verify_lease():
        lease_checks.append(True)

    monkeypatch.setattr(URLLib3Session, "send", send)
    with closing(
        Boto3R2Store(
            bucket="test-vessel",
            env={
                "R2_ACCOUNT_ID": "a" * 32,
                "R2_ACCESS_KEY_ID": "local-fixture",
                "R2_SECRET_ACCESS_KEY": "local-fixture",
                "R2_STOP_ON_REJECTION": "1",
            },
            verify_put_with_head=False,
        )
    ) as store:
        if failure is None:
            committed = machine.activate_machine(store, staged, before_switch=verify_lease)
            assert committed.current.pointer == staged.pointer
            assert committed.current.payload == payload
        else:
            with pytest.raises(failure):
                machine.activate_machine(store, staged, before_switch=verify_lease)
    expected = [("GET", manifest_key)] * len(replies)
    if failure is None:
        expected += [("HEAD", members.market.key), ("HEAD", members.runs.key)]
        expected += [("PUT", HEAD), ("GET", HEAD)]
        assert lease_checks == [True]
    else:
        assert not lease_checks
        assert fake.values[HEAD].etag == base.precondition.etag
        assert {members.market.key, members.runs.key} <= fake.values.keys()
        assert not fake.delete_keys
    assert calls == expected


@pytest.mark.parametrize(
    ("role", "replies", "failure"),
    [
        ("market", ("ok",), None),
        ("market", ("timeout", "ok"), None),
        ("runs", ("timeout", "ok"), None),
        ("market", ("timeout", "timeout"), R2Error),
        ("runs", ("timeout", "size"), machine.MachineMemberUnavailable),
        ("market", ("etag",), machine.MachineMemberUnavailable),
        ("market", (404,), machine.MachineMemberUnavailable),
        ("market", (301,), R2Error),
        ("market", (401,), R2Error),
        ("runs", (403,), R2OperationStopped),
        ("market", (429,), R2OperationStopped),
        ("market", ("timeout", 403), R2OperationStopped),
        ("market", (500,), R2Error),
        ("market", ("other",), R2Error),
        ("market", ("timeout", "ok"), LeaseError),
    ],
)
def test_machine_retries_only_transport_failure_of_a_staged_member(
    incumbent, tmp_path, monkeypatch, role, replies, failure
):
    fake, _, base = incumbent
    staged = _candidate(fake, tmp_path, "retry-member")
    members = staged.pointer.machine
    assert members is not None
    market_key, runs_key = members.market.key, members.runs.key
    fault_key = market_key if role == "market" else runs_key
    old_pointer = fake.values[HEAD]
    old_keys = set(fake.values)
    faults = iter(replies)
    calls = []

    def send(_session, request):
        key = urlsplit(request.url).path.removeprefix("/test-vessel/")
        method = request.method
        calls.append((method, key))
        assert b"/auto/s3/aws4_request" in request.headers["Authorization"]
        if method == "PUT":
            assert key == HEAD
            assert request.headers["If-Match"] == f'"{base.precondition.etag}"'.encode()
            fake.store_object(key, request.body.read())
            return AWSResponse(request.url, 200, {"etag": fake.values[key].etag}, _Raw())

        stored = fake.values[key]
        size = len(stored.body)
        etag = stored.etag
        if method == "HEAD" and key == fault_key:
            outcome = next(faults)
            if outcome == "timeout":
                raise ReadTimeoutError(endpoint_url=request.url)
            if outcome == "other":
                raise IncompleteReadError(actual_bytes=1, expected_bytes=2)
            if isinstance(outcome, int):
                # A 301 without a region could otherwise trigger HeadBucket.
                return AWSResponse(request.url, outcome, {}, _Raw())
            if outcome == "etag":
                etag = '"changed"'
            if outcome == "size":
                size += 1
        return AWSResponse(
            request.url,
            200,
            {
                "etag": etag,
                "content-length": str(size),
                "content-type": stored.content_type,
                **{f"x-amz-meta-{k}": value for k, value in stored.metadata.items()},
            },
            _Raw(stored.body if method == "GET" else b""),
        )

    def verify_lease():
        calls.append(("lease", None))
        if failure is LeaseError:
            raise LeaseError("fixture lease lost before switch")

    monkeypatch.setattr(URLLib3Session, "send", send)
    with closing(
        Boto3R2Store(
            bucket="test-vessel",
            env={
                "R2_ACCOUNT_ID": "a" * 32,
                "R2_ACCESS_KEY_ID": "local-fixture",
                "R2_SECRET_ACCESS_KEY": "local-fixture",
                "R2_STOP_ON_REJECTION": "1",
            },
            verify_put_with_head=False,
        )
    ) as store:
        if failure is None:
            committed = machine.activate_machine(store, staged, before_switch=verify_lease)
            assert committed.current.payload == canonical_lake_model_bytes(staged.pointer)
        else:
            with pytest.raises(failure):
                machine.activate_machine(store, staged, before_switch=verify_lease)
            assert fake.values[HEAD] == old_pointer
    assert set(fake.values) == old_keys
    assert not fake.delete_keys
    expected = [("GET", staged.pointer.manifest_key)]
    if role == "runs":
        expected.append(("HEAD", market_key))
    expected.extend([("HEAD", fault_key)] * len(replies))
    if failure is None or failure is LeaseError:
        if role == "market":
            expected.append(("HEAD", runs_key))
        expected.append(("lease", None))
    if failure is None:
        expected.extend([("PUT", HEAD), ("GET", HEAD)])
    assert calls == expected


@pytest.mark.parametrize(
    ("acknowledged", "replies", "failure"),
    [
        (True, ("timeout", "candidate"), None),
        (False, ("timeout", "candidate"), None),
        (False, ("timeout", "predecessor"), machine.MachineSwitchUnconfirmed),
        (False, ("timeout", "missing"), machine.MachineSwitchUnconfirmed),
        (True, ("timeout", "timeout"), machine.MachineSwitchUnconfirmed),
        (False, ("predecessor",), machine.MachineSwitchUnconfirmed),
        (True, ("corrupt",), machine.MachineSwitchUnconfirmed),
        (True, ("redirect",), machine.MachineSwitchUnconfirmed),
        (True, (401,), machine.MachineSwitchUnconfirmed),
        (True, (403,), R2OperationStopped),
        (True, (429,), R2OperationStopped),
        (True, (503,), machine.MachineSwitchUnconfirmed),
    ],
)
def test_machine_retries_only_transport_failure_of_the_post_cas_pointer_read(
    incumbent, tmp_path, monkeypatch, acknowledged, replies, failure
):
    fake, predecessor, base = incumbent
    staged = _candidate(fake, tmp_path, "retry-current")
    payload = canonical_lake_model_bytes(staged.pointer)
    faults = iter(replies)
    calls = []

    def send(_session, request):
        calls.append(request.method)
        assert request.url.endswith(f"/{HEAD}")
        assert b"/auto/s3/aws4_request" in request.headers["Authorization"]
        if request.method == "PUT":
            assert request.headers["If-Match"] == f'"{base.precondition.etag}"'.encode()
            assert request.body.read() == payload
            if not acknowledged:
                raise ReadTimeoutError(endpoint_url=request.url)
            fake.store_object(HEAD, payload)
            return AWSResponse(request.url, 200, {"etag": fake.values[HEAD].etag}, _Raw())

        assert request.method == "GET"
        fault = next(faults)
        if fault == "timeout":
            raise ReadTimeoutError(endpoint_url=request.url)
        if fault == "candidate" and not acknowledged:
            # The original request can commit after losing its response.
            fake.store_object(HEAD, payload)
        if fault in {"missing", "redirect"} or isinstance(fault, int):
            if fault == "missing":
                status, code = 404, "NoSuchKey"
            elif fault == "redirect":
                status, code = 301, "PermanentRedirect"
            else:
                status, code = fault, "InternalError"
            return AWSResponse(
                request.url,
                status,
                {"content-type": "application/xml"},
                _Raw(f"<Error><Code>{code}</Code></Error>".encode()),
            )

        stored = fake.values[HEAD]
        body = b"!" * len(stored.body) if fault == "corrupt" else stored.body
        return AWSResponse(
            request.url,
            200,
            {
                "etag": stored.etag,
                "content-length": str(len(body)),
                "content-type": stored.content_type,
                **{f"x-amz-meta-{key}": value for key, value in stored.metadata.items()},
            },
            _Raw(body),
        )

    monkeypatch.setattr(URLLib3Session, "send", send)
    monkeypatch.setattr(machine, "_require_staged_lake", lambda *_: None)
    monkeypatch.setattr(machine, "_require_members", lambda *_: None)
    with closing(
        Boto3R2Store(
            bucket="test-vessel",
            env={
                "R2_ACCOUNT_ID": "a" * 32,
                "R2_ACCESS_KEY_ID": "local-fixture",
                "R2_SECRET_ACCESS_KEY": "local-fixture",
                "R2_STOP_ON_REJECTION": "1",
            },
            verify_put_with_head=False,
        )
    ) as store:
        if failure is None:
            committed = machine.activate_machine(store, staged, before_switch=lambda: None)
            assert committed.current.payload == payload
            assert predecessor.machine is not None
            assert committed.detached == (
                predecessor.machine.market.key,
                predecessor.machine.runs.key,
            )
        else:
            with pytest.raises(failure):
                machine.activate_machine(store, staged, before_switch=lambda: None)

    assert calls == ["PUT", *(["GET"] * len(replies))]
