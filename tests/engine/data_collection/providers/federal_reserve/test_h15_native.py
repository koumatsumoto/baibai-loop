"""Native source contracts for h15_native."""

from __future__ import annotations

from datetime import date
from typing import cast
from unittest import TestCase
from unittest.mock import patch

import requests
from tests.helpers.provider_fixtures import (
    _FakeResponse,
    _ForbiddenResponse,
    _StaticSession,
    h15_zip,
)

from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers.federal_reserve.h15 import (
    FrbH15Source,
    parse_h15_package,
)
from baibai_engine.data_collection.transport.context import (
    MAX_ZIP_RESPONSE_BYTES,
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    ProviderFetchStoppedError,
    SourceWithheldError,
)
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)


class NativeParserTests(TestCase):
    def test_h15_keeps_original_series_and_distinguishes_missing_from_absent(self) -> None:
        day = date(2026, 5, 1)
        data = {
            "RIFLGFCY02_N.B": {day: "ND"},
            "RIFLGFCY10_N.B": {day: "4.390"},
            "RIFLGFCY20_N.B": {day: "5.00"},
            "H0.RIFLGFCY20_N.B": {day: "7.50"},
            "RIFLGFCY30_N.B": {},
        }
        first = parse_h15_package(h15_zip(data), start=day, end=day)
        second = parse_h15_package(
            h15_zip(data, prepared="2026-07-27T16:40:00"), start=day, end=day
        )
        assert first == second
        (record,) = first[day]
        assert record["row"] == {
            "Time Period": "2026-05-01",
            "RIFLGFCY02_N.B": "ND",
            "RIFLGFCY10_N.B": "4.390",
            "RIFLGFCY20_N.B": "5.00",
            "RIFLGFCY30_N.B": "",
        }
        assert record["nd_values"] == {"RIFLGFCY02_N.B": "-9999"}
        assert record["xml_series"]["RIFLGFCY10_N.B"]["annotations"] == {
            "Long Description": "Synthetic yield"
        }
        assert record["xml_series"]["RIFLGFCY02_N.B"]["attributes"]["MATURITY"] == "Y2"
        assert parse_h15_package(h15_zip(data), start=date(2026, 5, 3), end=date(2026, 5, 4)) == {}

    def test_h15_invalid_or_empty_series_are_not_successful_empty_days(self) -> None:
        day = date(2026, 5, 1)
        for payload in (
            h15_zip({"RIFLGFCY10_N.B": {day: "-9999"}}),
            h15_zip({"RIFLGFCY10_N.B": {day: "4.5"}}, units="basis_points"),
            h15_zip({"RIFLGFCY10_N.B": {day: "4.5"}}, name="unrelated.xml"),
            h15_zip({"H0.RIFLGFCY20_N.B": {day: "4.5"}}),
            h15_zip({"RIFLGFCY10_N.B": {day: "<"}}),
            h15_zip({"RIFLGFCY10_N.B": {}}),
        ):
            with self.subTest(size=len(payload)), self.assertRaises(ProviderFetchStoppedError):
                parse_h15_package(payload, start=day, end=day)
        with (
            patch("baibai_engine.data_collection.providers.federal_reserve.h15._MAX_XML_BYTES", 10),
            self.assertRaisesRegex(ProviderFetchStoppedError, "bounded"),
        ):
            parse_h15_package(h15_zip({"RIFLGFCY10_N.B": {day: "4.5"}}), start=day, end=day)

    def test_h15_keeps_a_forbidden_response_without_a_browser_route(self) -> None:
        series = require_source("fed-h15")
        with FetchContext() as context:
            with (
                patch.object(context, "discard_cached_bytes") as discard,
                patch.object(context, "browser_fetcher") as browser,
                self.assertRaises(SourceWithheldError) as caught,
            ):
                FrbH15Source().fetch_records(
                    series,
                    start=date(2026, 5, 1),
                    end=date(2026, 5, 1),
                    session=cast(HttpSession, _StaticSession(_ForbiddenResponse())),
                    context=context,
                )
            discard.assert_not_called()
            self.assertEqual(context.bytes_cache, {})

        self.assertEqual(caught.exception.status_code, 403)
        self.assertIsInstance(caught.exception.__cause__, requests.HTTPError)
        self.assertEqual(str(caught.exception.__cause__), "403 Client Error: Forbidden")
        browser.assert_not_called()

    def test_h15_http_and_archive_failures_do_not_select_a_browser_route(self) -> None:
        class _HttpErrorResponse(_FakeResponse):
            def raise_for_status(self) -> None:
                response = requests.Response()
                response.status_code = self.status_code
                raise requests.HTTPError(f"HTTP {self.status_code}", response=response)

        responses = [
            *(_HttpErrorResponse(b"fixture", status_code=status) for status in (404, 429, 503)),
            _FakeResponse(b"\xff"),
        ]
        for response in responses:
            with (
                self.subTest(status=response.status_code, body=response.content),
                FetchContext() as context,
                patch.object(context, "browser_fetcher") as browser,
                patch(
                    "baibai_engine.data_collection.transport.context.wait_for_read_retry"
                ) as retry,
                patch.object(
                    context, "discard_cached_bytes", wraps=context.discard_cached_bytes
                ) as discard,
                self.assertRaises(IndicatorsProviderError),
            ):
                FrbH15Source().fetch_records(
                    require_source("fed-h15"),
                    start=date(2026, 5, 1),
                    end=date(2026, 5, 1),
                    session=cast(HttpSession, _StaticSession(response)),
                    context=context,
                )
            retry.assert_not_called()
            discard.assert_not_called()
            assert list(context.bytes_cache.values()) == (
                [b"\xff"] if response.status_code == 200 else []
            )
            browser.assert_not_called()

    def test_h15_explicit_denial_in_a_successful_response_never_selects_another_route(self) -> None:
        for body in (
            b"<!DOCTYPE html><html><title>Access Denied</title></html>",
            b"<HTML><TITLE> \n ACCESS\tDENIED </TITLE></HTML>",
            b"<title>Access&#32;Denied</title>",
        ):
            with (
                self.subTest(body=body),
                FetchContext() as context,
            ):
                response = _FakeResponse(body)
                session = _StaticSession(response)
                with (
                    patch.object(session, "get", wraps=session.get) as fetch,
                    patch.object(context, "discard_cached_bytes") as discard,
                    patch.object(context, "browser_fetcher") as browser,
                    self.assertRaisesRegex(
                        ProviderFetchStoppedError, "successful response explicitly denies access"
                    ) as caught,
                ):
                    FrbH15Source().fetch_records(
                        require_source("fed-h15"),
                        start=date(2026, 5, 1),
                        end=date(2026, 5, 1),
                        session=cast(HttpSession, session),
                        context=context,
                    )
                discard.assert_not_called()
                browser.assert_not_called()
                self.assertEqual(fetch.call_count, 1)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(list(context.bytes_cache.values()), [body])
                self.assertNotIsInstance(caught.exception, SourceWithheldError)
                self.assertNotIn("403", str(caught.exception))
                self.assertIsNone(caught.exception.__cause__)

    def test_h15_without_a_context_reports_the_response_instead_of_falling_back(self) -> None:
        series = require_source("fed-h15")
        render_page = b"<!DOCTYPE html><html><title>H.15 Data Download</title></html>"

        with self.assertRaisesRegex(IndicatorsProviderError, "not a valid ZIP"):
            FrbH15Source().fetch_records(
                series,
                start=date(2026, 5, 1),
                end=date(2026, 5, 1),
                session=cast(HttpSession, _StaticSession(_FakeResponse(render_page))),
            )

    def test_h15_explicit_denial_without_a_context_still_reports_the_successful_body(self) -> None:
        body = b"<!DOCTYPE html><html><title>Access Denied</title></html>"
        with self.assertRaisesRegex(
            ProviderFetchStoppedError,
            "successful response explicitly denies access: '<!DOCTYPE html>",
        ):
            FrbH15Source().fetch_records(
                require_source("fed-h15"),
                start=date(2026, 5, 1),
                end=date(2026, 5, 1),
                session=cast(HttpSession, _StaticSession(_FakeResponse(body))),
            )

    def test_one_published_package_serves_disjoint_windows_without_retaining_other_dates(
        self,
    ) -> None:
        source = require_source("fed-h15")
        readings = load_definitions().by_id()
        assert {readings[key].source_id for key in ("us.10y", "us.2y", "us.30y")} == {
            source.source_id
        }
        first, second = date(2026, 5, 1), date(2026, 5, 4)
        payload = h15_zip({"RIFLGFCY10_N.B": {first: "ND", second: "4.10"}})
        session = _StaticSession(_FakeResponse(payload))
        with FetchContext() as context, patch.object(session, "get", wraps=session.get) as fetch:
            for day, expected in ((first, "ND"), (second, "4.10")):
                records = FrbH15Source().fetch_records(
                    source, start=day, end=day, session=cast(HttpSession, session), context=context
                )
                assert set(records) == {day}
                assert records[day][0]["row"] == {
                    "Time Period": day.isoformat(),
                    "RIFLGFCY10_N.B": expected,
                }
        fetch.assert_called_once()
        assert fetch.call_args is not None
        assert fetch.call_args.kwargs["allow_redirects"] is False
        assert fetch.call_args.kwargs["params"] is None
        assert fetch.call_args.args == (
            "https://www.federalreserve.gov/releases/h15/data/FRB_h15_xml.zip",
        )

    def test_automated_package_failure_is_one_get_without_browser_or_another_url(self) -> None:
        for response, reason in (
            (_FakeResponse(b""), "empty response"),
            (_FakeResponse(b"<title>H.15 Download</title>"), "not a valid ZIP"),
            (_FakeResponse(h15_zip({})), "full package contains no observations"),
            (
                _FakeResponse(
                    b"redirect",
                    status_code=302,
                    headers={"Location": "https://example.test/other"},
                ),
                "not following redirect",
            ),
            (
                _FakeResponse(
                    b"wrong", headers={"Content-Length": str(MAX_ZIP_RESPONSE_BYTES + 1)}
                ),
                "too large",
            ),
        ):
            session = _StaticSession(response)
            with (
                self.subTest(reason=reason),
                FetchContext() as context,
                patch.object(session, "get", wraps=session.get) as fetch,
                patch.object(context, "browser_fetcher") as browser,
                self.assertRaisesRegex(IndicatorsProviderError, reason),
            ):
                FrbH15Source().fetch_records(
                    require_source("fed-h15"),
                    start=date(2026, 5, 1),
                    end=date(2026, 5, 1),
                    session=cast(HttpSession, session),
                    context=context,
                )
            fetch.assert_called_once()
            browser.assert_not_called()
