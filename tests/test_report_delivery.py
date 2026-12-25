"""Exercise real report rendering/sending with mocked HA clock, storage and notify."""

import importlib
import sys
import unittest
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, call, patch


class ReportDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = datetime(2026, 9, 5, 8, tzinfo=UTC)
        self.saved = None
        testcase = self

        class Store:
            def __init__(self, *args):
                pass

            async def async_load(self):
                return deepcopy(testcase.saved)

            async def async_save(self, value):
                testcase.saved = deepcopy(value)

        class HomeAssistantError(Exception):
            pass

        names = (
            "homeassistant",
            "homeassistant.core",
            "homeassistant.exceptions",
            "homeassistant.helpers",
            "homeassistant.helpers.event",
            "homeassistant.helpers.storage",
            "homeassistant.util",
            "homeassistant.util.dt",
        )
        modules = {name: ModuleType(name) for name in names}
        modules["homeassistant.core"].HomeAssistant = object
        modules["homeassistant.core"].callback = lambda fn: fn
        modules["homeassistant.exceptions"].HomeAssistantError = HomeAssistantError
        modules["homeassistant.helpers.event"].async_track_time_change = (
            lambda *args, **kwargs: lambda: None
        )
        modules["homeassistant.helpers.storage"].Store = Store
        modules["homeassistant.util.dt"].now = lambda: self.now
        modules["homeassistant.util.dt"].as_local = lambda value: value
        modules["homeassistant.util.dt"].as_utc = lambda value: value.astimezone(UTC)
        package = ModuleType("_edc_delivery_test")
        package.__path__ = [
            str(Path(__file__).parents[1] / "custom_components/edc_sharing")
        ]
        modules[package.__name__] = package
        api = ModuleType(package.__name__ + ".api")
        api.EdcApiError = type("EdcApiError", (Exception,), {})
        api.EdcAuthenticationError = type("EdcAuthenticationError", (Exception,), {})
        modules[api.__name__] = api
        self.modules_patch = patch.dict(sys.modules, modules)
        self.modules_patch.start()
        self.addCleanup(self.modules_patch.stop)
        self.runtime = importlib.import_module(package.__name__ + ".profile_report")
        self.rules = importlib.import_module(package.__name__ + ".report_profiles")
        calculation = importlib.import_module(package.__name__ + ".calculation")
        self.error = HomeAssistantError
        self.hass = SimpleNamespace(
            services=SimpleNamespace(async_call=AsyncMock()),
            config=SimpleNamespace(language="cs", path=lambda *parts: str(Path(*parts))),
            async_add_executor_job=AsyncMock(),
        )
        self.entry = SimpleNamespace(
            entry_id="test",
            options={},
            data={"sse_id": "test", "sse_name": "Test group", "sale_price": 2},
        )
        d = Decimal
        self.day = calculation.DailySharing(
            date(2026, 9, 3), d(10), d(6), d(4), d(7), d(4), d(3), d(40), d(0)
        )
        self.coordinator = SimpleNamespace(
            data=SimpleNamespace(latest_day=self.day.day, latest=self.day),
            eans=[
                SimpleNamespace(role="sharing", ean="producer-example"),
                SimpleNamespace(role="target", ean="consumer-example"),
            ],
        )
        reporter_class = importlib.import_module(
            package.__name__ + ".report"
        ).EdcReportManager
        self.reporter = reporter_class(self.hass, self.entry, self.coordinator)
        self.manager = self.runtime.ProfileReportManager(self.reporter)
        await self.manager.async_initialize()
        self.profile = self.rules.default_profile("one") | {
            "name": "Owner",
            "enabled": True,
            "targets": ["notify.one", "notify.two"],
        }

    async def test_group_and_target_report_fetches_pass_calendar_ranges(self):
        """Reporty musí předávat stejné nepřekrývající se dny jako obnova."""
        self.entry.data["sse_id"] = "1"
        self.coordinator.api = SimpleNamespace(
            async_get_daily_profile=AsyncMock(return_value={"content": []})
        )
        expected = [
            call(1, date(2026, 9, 1), date(2026, 10, 2)),
            call(1, date(2026, 10, 2), date(2026, 10, 14)),
        ]
        for fetch in (self.reporter._async_fetch_days, self.reporter._async_fetch_target_days):
            with self.subTest(fetch=fetch.__name__):
                self.coordinator.api.async_get_daily_profile.reset_mock()
                await fetch(date(2026, 9, 1), date(2026, 10, 14))
                self.assertEqual(
                    self.coordinator.api.async_get_daily_profile.await_args_list, expected
                )

    async def test_profile_language_content_and_recipient_isolation(self):
        first = self.profile | {
            "targets": ["notify.one"],
            "language": "cs",
            "finance": False,
            "ean_mode": "hidden",
        }
        second = self.profile | {
            "id": "two",
            "targets": ["notify.two"],
            "language": "en",
            "energy": False,
        }
        await self.manager.async_send(first)
        await self.manager.async_send(second)
        calls = self.hass.services.async_call.call_args_list
        self.assertEqual(calls[0].kwargs["target"], {"entity_id": "notify.one"})
        self.assertEqual(calls[1].kwargs["target"], {"entity_id": "notify.two"})
        self.assertIn("Spotřeba: 10.00", calls[0].args[2]["message"])
        self.assertNotIn("CZK", calls[0].args[2]["message"])
        self.assertNotIn("EAN", calls[0].args[2]["message"])
        self.assertIn("Sharing value: 8.00 CZK", calls[1].args[2]["message"])
        self.assertNotIn("Consumption:", calls[1].args[2]["message"])
        self.assertNotIn("producer-example", calls[1].args[2]["message"])

    async def test_restart_and_duplicate_schedule_do_not_resend(self):
        await self.manager.async_send(self.profile, scheduled=True)
        self.assertEqual(self.hass.services.async_call.await_count, 2)
        restarted = self.runtime.ProfileReportManager(self.reporter)
        await restarted.async_initialize()
        await restarted.async_send(self.profile, scheduled=True)
        self.assertEqual(self.hass.services.async_call.await_count, 2)
        await restarted.async_send(self.profile)
        self.assertEqual(self.hass.services.async_call.await_count, 4)

    async def test_interrupted_send_is_not_reported_as_still_running(self):
        await self.manager.async_send(self.profile, scheduled=True)
        self.saved["one"]["result"] = "sending"
        restarted = self.runtime.ProfileReportManager(self.reporter)
        await restarted.async_initialize()
        self.assertEqual(restarted.state["one"]["result"], "interrupted")
        await restarted.async_send(self.profile, scheduled=True)
        self.assertEqual(self.hass.services.async_call.await_count, 2)

    async def test_unload_cancels_in_flight_sending(self):
        import asyncio

        started = asyncio.Event()

        async def wait_for_notify(*args, **kwargs):
            started.set()
            await asyncio.Future()

        self.hass.services.async_call.side_effect = wait_for_notify
        task = asyncio.create_task(self.manager.async_send(self.profile))
        await asyncio.wait_for(started.wait(), 1)
        self.manager.close()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.manager.tasks)
        with self.assertRaises(self.error):
            await self.manager.async_send(self.profile)

    async def test_failed_recipient_does_not_block_others_or_leak_exception(self):
        self.hass.services.async_call.side_effect = [
            RuntimeError("private SMTP credentials"),
            None,
        ]
        with self.assertRaises(self.error) as error:
            await self.manager.async_send(self.profile)
        self.assertNotIn("private", str(error.exception))
        self.assertEqual(self.hass.services.async_call.await_count, 2)
        self.assertEqual(self.manager.state["one"]["result"], "partial_failure")
        self.assertNotIn("private", str(self.saved))
        self.hass.services.async_call.side_effect = None
        await self.manager.async_send(self.profile, scheduled=True)
        self.assertEqual(self.hass.services.async_call.await_count, 3)
        self.assertEqual(
            self.hass.services.async_call.call_args.kwargs["target"],
            {"entity_id": "notify.one"},
        )

    async def test_new_data_only_and_revised_data(self):
        profile = self.profile | {"only_new": True}
        await self.manager.async_send(profile, scheduled=True)
        self.now = datetime(2026, 9, 6, 8, tzinfo=UTC)
        await self.manager.async_send(profile, scheduled=True)
        self.assertEqual(self.hass.services.async_call.await_count, 2)
        from dataclasses import replace

        self.coordinator.data.latest = replace(self.day, shared=Decimal(5))
        await self.manager.async_send(profile, scheduled=True)
        self.assertEqual(self.hass.services.async_call.await_count, 4)

    async def test_current_period_missing_data_preview_and_combination(self):
        profile = self.profile | {"periods": ["daily", "monthly"], "combined": True}
        with patch.object(
            self.runtime.ProfileRenderer,
            "_async_fetch_days",
            AsyncMock(return_value=(self.day,)),
        ):
            combined = await self.manager.preview(profile)
            self.assertEqual(len(combined), 1)
            self.assertIn("(1/5)", combined[0][1])
            self.assertIn("Neúplné období", combined[0][1])
            separate = await self.manager.preview(profile | {"combined": False})
            self.assertEqual(len(separate), 2)
        self.hass.services.async_call.assert_not_awaited()
        self.assertIsNone(self.saved)

    async def test_target_ean_profile_uses_its_metadata_and_own_price(self):
        calculation = importlib.import_module(
            "_edc_delivery_test.calculation"
        )
        target_day = calculation.TargetDailySharing(
            "consumer-example",
            self.day.day,
            Decimal(10),
            Decimal(6),
            Decimal(4),
            Decimal(40),
        )
        self.entry.options["ean_settings"] = {
            "consumer-example": {
                "name": "Flat 2",
                "location": "Prague",
                "price": "3.5",
            }
        }
        profile = self.profile | {
            "report_scope": "target",
            "target_eans": ["consumer-example"],
            "periods": ["daily"],
            "combined": False,
            "ean_mode": "hidden",
        }
        with patch.object(
            self.runtime.ProfileRenderer,
            "_async_fetch_target_days",
            AsyncMock(return_value={"consumer-example": (target_day,)}),
        ):
            messages = await self.manager.preview(profile)
        self.assertEqual(len(messages), 1)
        body = messages[0][1]
        self.assertIn("Cílové odběrné místo: Flat 2", body)
        self.assertIn("Lokalita: Prague", body)
        self.assertIn("Hodnota sdílení: 14.00 CZK", body)
        self.assertNotIn("Přetok výrobny", body)
        self.assertNotIn("consumer-example", body)

    async def test_group_finance_uses_target_prices_and_checks_completeness(self):
        calculation = importlib.import_module("_edc_delivery_test.calculation")
        rows = {
            ean: (calculation.TargetDailySharing(
                ean, self.day.day, Decimal(5), Decimal(3),
                Decimal(2), Decimal(40)),)
            for ean in ("target-a", "target-b")
        }
        self.entry.options["ean_settings"] = {"target-a": {"price": "3", "name": "Flat A"}}
        profile = self.profile | {"group_finance_mode": "ean_prices", "ean_mode": "hidden"}
        with patch.object(self.runtime.ProfileRenderer, "_async_fetch_target_days", AsyncMock(return_value=rows)):
            body = (await self.manager.preview(profile))[0][1]
            self.assertIn("Hodnota sdílení celkem: 10.00 CZK", body)
            self.assertIn("Flat A: 2.00 kWh × 3.00 CZK/kWh = 6.00 CZK", body)
            self.assertNotIn("target-b", body)
            del rows["target-b"]
            body = (await self.manager.preview(profile))[0][1]
            self.assertIn("Celkovou hodnotu nelze potvrdit", body)
            self.assertNotIn("Hodnota sdílení celkem:", body)
        with patch.object(self.runtime.ProfileRenderer, "_async_fetch_target_days", AsyncMock()) as fetch:
            body = (await self.manager.preview(self.profile))[0][1]
            self.assertIn("Hodnota sdílení: 8.00 CZK", body)
            fetch.assert_not_awaited()

    async def test_dated_recipient_report_keeps_other_eans_private(self):
        calculation = importlib.import_module("_edc_delivery_test.calculation")
        day = self.day.day
        rows = {
            ean: (calculation.TargetDailySharing(
                ean, day, Decimal(10), Decimal(6), Decimal(4), Decimal(40),
            ),)
            for ean in ("consumer-example", "private-other")
        }
        self.entry.options["economics_schedules_v1"] = {
            "group": {"sale": f"{day};;2", "export": f"{day};;0.5"},
            "consumer-example": {"purchase": f"{day};;5"},
            "private-other": {"purchase": f"{day};;999"},
        }
        profile = self.profile | {
            "report_scope": "target", "target_eans": ["consumer-example"],
            "economics": True, "ean_mode": "hidden",
        }
        with patch.object(self.runtime.ProfileRenderer, "_async_fetch_target_days", AsyncMock(return_value=rows)):
            body = (await self.manager.preview(profile))[0][1]
        self.assertIn("Hodnota podle ceníku: 8.00 CZK", body)
        self.assertIn("Úspora proti nákupu podle ceníku: 12.00 CZK", body)
        self.assertNotIn("private-other", body)
        self.assertNotIn("999", body)

    async def test_qr_payment_uses_smtp_only_for_complete_monthly_value(self):
        from dataclasses import replace

        self.entry.options.update(
            {"payment_account_number": "120000001", "payment_bank_code": "9999"}
        )
        profile = self.profile | {
            "periods": ["monthly"],
            "combined": False,
            "payment_qr": True,
        }
        self.hass.async_add_executor_job.side_effect = lambda job, *args: job(*args)
        complete_days = tuple(
            replace(self.day, day=date(2026, 9, number)) for number in range(1, 6)
        )
        with patch.object(
            self.runtime.ProfileRenderer,
            "_async_fetch_days",
            AsyncMock(return_value=complete_days),
        ), patch.object(
            self.runtime,
            "payment_qr_data_uri",
            return_value="data:image/png;base64,cXItcG5n",
        ):
            await self.manager.async_send(profile)
        calls = self.hass.services.async_call.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(call.args[:2] == ("smtp", "send_message") for call in calls))
        data = calls[0].args[2]
        self.assertIn("Platba QR:", data["message"])
        self.assertIn("data:image/png;base64,cXItcG5n", data["html"])
        self.assertNotIn("attachments", data)

    async def test_qr_payment_is_absent_for_incomplete_period(self):
        self.entry.options.update(
            {"payment_account_number": "120000001", "payment_bank_code": "9999"}
        )
        profile = self.profile | {"periods": ["monthly"], "payment_qr": True}
        with patch.object(
            self.runtime.ProfileRenderer,
            "_async_fetch_days",
            AsyncMock(return_value=(self.day,)),
        ):
            _title, body = (await self.manager.preview(profile))[0]
        self.assertNotIn("Platba QR:", body)

    async def test_current_year_qr_uses_contiguous_available_data_and_target_identity(self):
        calculation = importlib.import_module("_edc_delivery_test.calculation")
        ean = "859000000" + "000000001"
        self.entry.options.update(
            {
                "payment_account_number": "120000001",
                "payment_bank_code": "9999",
                "ean_settings": {ean: {"name": "Flat 2", "location": "Prague"}},
            }
        )
        profile = self.profile | {
            "report_scope": "target",
            "target_eans": [ean],
            "periods": ["yearly"],
            "combined": False,
            "payment_qr": True,
            "ean_mode": "hidden",
        }
        rows = tuple(
            calculation.TargetDailySharing(
                ean,
                date(2026, 1, day),
                Decimal(10),
                Decimal(6),
                Decimal(4),
                Decimal(60),
            )
            for day in range(1, 4)
        )
        with patch.object(
            self.runtime.ProfileRenderer,
            "_async_fetch_target_days",
            AsyncMock(return_value={ean: rows}),
        ):
            _title, body = (await self.manager.preview(profile))[0]
        self.assertIn("Platba QR:", body)
        self.assertIn("EDC rok 2026 do 01-03 Flat 2 Prague", body)
        self.assertIn(f"EAN {ean}", body)

        incomplete = rows[:1] + rows[2:]
        with patch.object(
            self.runtime.ProfileRenderer,
            "_async_fetch_target_days",
            AsyncMock(return_value={ean: incomplete}),
        ):
            _title, body = (await self.manager.preview(profile))[0]
        self.assertNotIn("Platba QR:", body)

    async def test_profile_overview_shows_scope_and_shared_audience(self):
        overview = importlib.import_module("_edc_delivery_test.profile_overview")
        profile = self.profile | {"report_scope": "target", "target_eans": ["target-a"]}
        rendered = overview.format_overview(
            [profile], {"notify.one": "Owner"}, {}, czech=True, local_tz=UTC,
            ean_labels={"target-a": "Flat A — Prague"},
        )
        self.assertIn("Flat A", rendered)
        self.assertIn("Owner", rendered)
        self.assertIn("Všichni příjemci tohoto profilu dostanou stejný obsah", rendered)

    async def test_individual_daily_dates_and_private_subjects(self):
        calculation = importlib.import_module("_edc_delivery_test.calculation")
        def row(ean, day):
            return calculation.TargetDailySharing(ean, day, Decimal(5), Decimal(3), Decimal(2), Decimal(40))
        from unittest.mock import Mock
        self.coordinator.target_days_for_range = Mock(return_value={
            "target-a": (row("target-a", date(2026, 9, 1)), row("target-a", date(2026, 9, 3))),
            "target-b": (row("target-b", date(2026, 9, 2)),),
            "other": (row("other", date(2026, 8, 1)),),
        })
        profile = self.profile | {"report_scope": "target", "target_eans": ["target-a", "target-b", "missing"],
                                  "target_daily_mode": "per_ean_day", "ean_mode": "hidden"}
        subject, body = (await self.manager.preview(profile))[0]
        self.assertIn("Owner", subject)
        self.assertIn("2026-09-02 – 2026-09-03", subject)
        self.assertIn("Datum dat: 2026-09-02", body)
        self.assertIn("Datum dat: 2026-09-03", body)
        self.assertNotIn("(1/2)", body)
        self.assertIn("nejsou v období dostupná", body)
        self.assertNotIn("target-a", subject)
        self.assertNotIn("2026-08-01", body)
        self.entry.options["ean_settings"] = {"target-a": {"name": "Flat\r\nA"}}
        subject, _ = (await self.manager.preview(profile | {"target_eans": ["target-a"], "language": "en"}))[0]
        self.assertIn("Flat A", subject)
        self.assertIn("Daily: 2026-09-03", subject)
        self.assertNotIn("\n", subject)

    async def test_only_new_ignores_advancing_calendar_heading(self):
        profile = self.profile | {"periods": ["monthly"], "only_new": True}
        with patch.object(
            self.runtime.ProfileRenderer,
            "_async_fetch_days",
            AsyncMock(return_value=(self.day,)),
        ):
            await self.manager.async_send(profile, scheduled=True)
            self.now = datetime(2026, 9, 6, 8, tzinfo=UTC)
            await self.manager.async_send(profile, scheduled=True)
        self.assertEqual(self.hass.services.async_call.await_count, 2)

    async def test_fetch_failure_sends_nothing_and_is_sanitized(self):
        profile = self.profile | {"periods": ["monthly"]}
        with patch.object(
            self.runtime.ProfileRenderer,
            "_async_fetch_days",
            AsyncMock(side_effect=ValueError("private token")),
        ):
            await self.manager.async_send(profile, scheduled=True)
        self.hass.services.async_call.assert_not_awaited()
        self.assertEqual(self.manager.state["one"]["result"], "failed")
        self.assertNotIn("private", str(self.saved))
