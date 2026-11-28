"""Real HA permissions, private Store, profile gating and SMTP handoff tests."""

from __future__ import annotations

import json
import re
from base64 import b64decode
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components import frontend, websocket_api
from homeassistant.helpers import entity_registry as er
from homeassistant.loader import async_get_integration
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

# Obě testovací prostředí instalují pouze svůj odpovídající plugin.
try:
    from pytest_homeassistant.common import MockConfigEntry
except ModuleNotFoundError as error:
    if error.name != "pytest_homeassistant":
        raise
    from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.edc_sharing.billing import PANEL_PATH, BillingError
from custom_components.edc_sharing.billing_api import (
    BillingManager,
    async_setup_billing,
    websocket_billing,
    websocket_billing_groups,
)
from custom_components.edc_sharing.calculation import TargetDailySharing
from custom_components.edc_sharing.payment import payment_qr_data_uri
from custom_components.edc_sharing.report_profiles import default_profile


def sample_entry(hass, *, profiles=True):
    profile = default_profile("customer-profile") | {
        "name": "Example customer",
        "report_scope": "target",
        "target_eans": ["EAN-A"],
        "targets": ["notify.example"],
    }
    entry = MockConfigEntry(
        domain="edc_sharing",
        version=2,
        title="Example group",
        data={
            "sse_id": "example",
            "sse_name": "Example group",
            "username": "test@example.com",
            "password": "test-secret",
        },
        options={
            "sale_price": 2,
            **({"report_profiles": [profile]} if profiles else {}),
        },
    )
    entry.add_to_hass(hass)
    rows = tuple(
        TargetDailySharing(
            "EAN-A",
            date(2026, 1, day),
            Decimal(10),
            Decimal(0),
            Decimal(10),
            Decimal(100),
        )
        for day in (1, 2, 3)
    )
    entry.runtime_data = SimpleNamespace(
        coordinator=SimpleNamespace(
            data=SimpleNamespace(days=(), latest_day=date(2026, 1, 3)),
            target_days_for_range=lambda start, end: {
                "EAN-A": tuple(r for r in rows if start <= r.day < end)
            },
        )
    )
    return entry


def parameters():
    return {
        "profile_id": "customer-profile",
        "start": "2026-01-01",
        "end": "2026-01-03",
        "due": (dt_util.now().date() + timedelta(days=14)).isoformat(),
        "recipient": "Example customer",
        "recipient_address": "Example location",
    }


async def prepared_manager(hass):
    entry = sample_entry(hass)
    manager = BillingManager(hass, entry)
    await manager.action(
        "settings",
        {"issuer": "Example supplier", "tracking": True, "request_id": "configure-1"},
        0,
    )
    quote = await manager.action("preview", parameters(), None)
    assert "EAN EAN-A" in quote["html"]
    assert "Example supplier" in quote["html"]
    assert "PREVIEW" in quote["html"] or "NÁHLED" in quote["html"]
    document = await manager.action(
        "issue",
        {
            "parameters": parameters(),
            "preview_id": quote["preview_id"],
            "request_id": "issue-001",
        },
        1,
    )
    return manager, entry, document


def register_commands(hass):
    websocket_api.async_register_command(hass, websocket_billing)
    websocket_api.async_register_command(hass, websocket_billing_groups)


async def test_non_admin_cannot_read_or_mutate_financial_data(
    hass, hass_ws_client, hass_read_only_access_token
):
    entry = sample_entry(hass)
    register_commands(hass)
    client = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    await client.send_json({"id": 1, "type": "edc_sharing/billing/groups"})
    assert not (await client.receive_json())["success"]
    for message_id, action in enumerate(
        (
            "overview",
            "preview",
            "settings",
            "issue",
            "payment",
            "send",
            "document",
            "void_payment",
        ),
        2,
    ):
        await client.send_json(
            {
                "id": message_id,
                "type": "edc_sharing/billing/action",
                "entry_id": entry.entry_id,
                "action": action,
            }
        )
        assert not (await client.receive_json())["success"]
    assert not hass.data.get("edc_sharing_billing_managers")


async def test_no_profile_requires_creation_and_does_not_adapt_legacy_buttons(hass):
    entry = sample_entry(hass, profiles=False)
    hass.config_entries.async_update_entry(
        entry,
        options=dict(entry.options)
        | {"daily_report": True, "report_targets": ["notify.example"]},
    )
    manager = BillingManager(hass, entry)
    before = dict(entry.options)
    overview = await manager.action("overview", {}, None)
    assert overview["profiles"] == []
    assert overview["documents"] == []
    assert "test-secret" not in json.dumps(overview)
    assert "test@example.com" not in json.dumps(overview)
    with pytest.raises(BillingError, match="profile_required"):
        await manager.action(
            "settings",
            {"issuer": "Example", "tracking": False, "request_id": "settings-1"},
            0,
        )
    with pytest.raises(BillingError, match="profile_required"):
        await manager.action("preview", parameters(), None)
    assert entry.options == before


@pytest.mark.parametrize("language", ("cs", "en"))
async def test_preview_renders_a_real_local_qr_without_writes_or_final_symbol(
    hass, language
):
    entry = sample_entry(hass)
    profile = dict(entry.options["report_profiles"][0]) | {"language": language}
    hass.config_entries.async_update_entry(
        entry, options=dict(entry.options) | {
            "report_profiles": [profile],
            "payment_account_number": "120000001",
            "payment_bank_code": "9999",
        },
    )
    manager = BillingManager(hass, entry)
    await manager.action(
        "settings",
        {"issuer": "Example supplier", "tracking": True, "request_id": "settings-1"},
        0,
    )
    before = deepcopy(manager.ledger.state)
    before_options = deepcopy(dict(entry.options))
    with (
        patch.object(manager.store, "async_save", new=AsyncMock()) as save,
        patch.object(type(hass.services), "async_call", new=AsyncMock()) as send,
        patch(
            "custom_components.edc_sharing.billing_api.payment_qr_data_uri",
            wraps=payment_qr_data_uri,
        ) as generate,
    ):
        quote = await manager.action("preview", parameters(), None)
        again = await manager.action("preview", parameters(), None)
        payload = generate.call_args.args[0]
        assert "*AM:60.00*" in payload and "*X-VS:" not in payload
        assert "EAN EAN-A" in payload
        save.assert_not_awaited()
        send.assert_not_awaited()
    image = re.search(r'src="data:image/png;base64,([^"]+)"', quote["html"])
    assert image is not None
    png = b64decode(image.group(1), validate=True)
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 200
    assert quote["preview_id"] == again["preview_id"]
    assert ("Neplaťte podle tohoto náhledu" if language == "cs"
            else "Do not pay from this preview") in quote["html"]
    assert manager.ledger.state == before
    assert entry.options == before_options
    with patch(
        "custom_components.edc_sharing.billing_api.payment_qr_data_uri",
        wraps=payment_qr_data_uri,
    ) as generate:
        document = await manager.action(
            "issue",
            {"parameters": parameters(), "preview_id": quote["preview_id"],
             "request_id": "issue-preview-1"},
            1,
        )
        assert f"*X-VS:{document['variable_symbol']}" in generate.call_args.args[0]
        assert "Do not pay from this preview" not in document["html"]
        assert "Neplaťte podle tohoto náhledu" not in document["html"]


@pytest.mark.parametrize("reason", ("missing_account", "missing_day", "zero"))
async def test_preview_does_not_generate_qr_without_a_payable_complete_range(
    hass, reason
):
    entry = sample_entry(hass)
    if reason != "missing_account":
        hass.config_entries.async_update_entry(
            entry, options=dict(entry.options) | {
                "payment_account_number": "120000001", "payment_bank_code": "9999",
            },
        )
        coordinator = entry.runtime_data.coordinator
        rows = coordinator.target_days_for_range(date(2026, 1, 1), date(2026, 1, 4))
        if reason == "missing_day":
            rows["EAN-A"] = rows["EAN-A"][:2]
        else:
            rows["EAN-A"] = tuple(
                TargetDailySharing("EAN-A", row.day, *(Decimal(0),) * 4)
                for row in rows["EAN-A"]
            )
        coordinator.target_days_for_range = lambda start, end: rows
    manager = BillingManager(hass, entry)
    await manager.action(
        "settings",
        {"issuer": "Example supplier", "tracking": False, "request_id": "settings-1"},
        0,
    )
    before = deepcopy(manager.ledger.state)
    with patch(
        "custom_components.edc_sharing.billing_api.payment_qr_data_uri"
    ) as generate:
        quote = await manager.action("preview", parameters(), None)
        generate.assert_not_called()
    assert "data:image/png;base64," not in quote["html"]
    assert manager.ledger.state == before


async def test_explicit_partial_preview_issue_and_restart_preserve_omissions(hass):
    entry = sample_entry(hass)
    hass.config_entries.async_update_entry(
        entry, options=dict(entry.options) | {
            "payment_account_number": "120000001", "payment_bank_code": "9999",
        },
    )
    coordinator = entry.runtime_data.coordinator
    rows = coordinator.target_days_for_range(date(2026, 1, 1), date(2026, 1, 4))
    rows["EAN-A"] = rows["EAN-A"][-1:]
    coordinator.target_days_for_range = lambda start, end: rows
    manager = BillingManager(hass, entry)
    await manager.action(
        "settings",
        {"issuer": "Example supplier", "tracking": False, "request_id": "settings-1"},
        0,
    )
    request = parameters() | {"allow_missing": True}
    before = deepcopy(manager.ledger.state)
    with patch.object(type(hass.services), "async_call", new=AsyncMock()) as send:
        quote = await manager.action("preview", request, None)
        assert quote["can_issue"]
        assert "data:image/png;base64," in quote["html"]
        assert manager.ledger.state == before
        issued = await manager.action(
            "issue",
            {"parameters": request, "preview_id": quote["preview_id"],
             "request_id": "partial-issue-1"},
            manager.ledger.state["revision"],
        )
        send.assert_not_called()
    assert issued["missing_days"] == quote["missing_days"]
    restored = BillingManager(hass, entry)
    saved = await restored.action("document", {"document_id": issued["id"]}, None)
    assert saved["missing_days"] == quote["missing_days"]
    assert "2026-01-01" in saved["html"]
    assert "data:image/png;base64," in saved["html"]


async def test_private_store_round_trip_survives_restart_without_changing_history(hass):
    _manager, entry, document = await prepared_manager(hass)
    before = dict(entry.options)
    restored = BillingManager(hass, entry)
    saved = await restored.action("document", {"document_id": document["id"]}, None)
    assert saved["total"] == "60.00"
    assert saved["balance"]["remaining"] == "60.00"
    assert saved["number"] == document["number"]
    assert entry.options == before
    assert restored.store.version == 1
    assert entry.entry_id in restored.store.key and "example" in restored.store.key


async def test_preview_change_and_concurrent_revision_block_issue(hass):
    entry = sample_entry(hass)
    manager = BillingManager(hass, entry)
    await manager.action(
        "settings",
        {"issuer": "Example", "tracking": False, "request_id": "settings-1"},
        0,
    )
    quote = await manager.action("preview", parameters(), None)
    hass.config_entries.async_update_entry(
        entry, options=dict(entry.options) | {"sale_price": 3}
    )
    request = {
        "parameters": parameters(),
        "preview_id": quote["preview_id"],
        "request_id": "issue-001",
    }
    with pytest.raises(BillingError, match="preview_changed"):
        await manager.action("issue", request, 1)
    with pytest.raises(BillingError, match="stale_revision"):
        await manager.action("issue", request, 0)
    assert (await manager.action("overview", {}, None))["documents"] == []


async def test_storage_failure_leaves_financial_state_unchanged(hass):
    entry = sample_entry(hass)
    manager = BillingManager(hass, entry)
    await manager.action(
        "settings",
        {"issuer": "Example", "tracking": False, "request_id": "settings-1"},
        0,
    )
    quote = await manager.action("preview", parameters(), None)
    with (
        patch.object(
            manager.store,
            "async_save",
            new=AsyncMock(side_effect=OSError("private-path")),
        ),
        pytest.raises(OSError),
    ):
        await manager.action(
            "issue",
            {
                "parameters": parameters(),
                "preview_id": quote["preview_id"],
                "request_id": "issue-001",
            },
            1,
        )
    assert manager.ledger.state["documents"] == []
    assert manager.ledger.state["charges"] == {}
    assert manager.ledger.state["revision"] == 1


async def test_payment_lost_response_retry_does_not_duplicate_receipt(hass):
    manager, _, document = await prepared_manager(hass)
    payload = {
        "document_id": document["id"],
        "amount": "20.00",
        "paid_on": dt_util.now().date().isoformat(),
        "request_id": "payment-001",
    }
    first = await manager.action("payment", payload, 2)
    second = await manager.action("payment", payload, 2)
    assert first["payment"]["id"] == second["payment"]["id"]
    overview = await manager.action("overview", {}, None)
    assert len(overview["payments"]) == 1
    assert overview["balance"]["remaining"] == "40.00"
    with pytest.raises(BillingError, match="request_conflict"):
        await manager.action("payment", payload | {"amount": "30.00"}, 2)


async def test_smtp_handoff_is_not_payment_and_retry_never_auto_resends(hass):
    manager, _, document = await prepared_manager(hass)
    smtp_entry = MockConfigEntry(domain="smtp", data={})
    smtp_entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "notify",
        "smtp",
        "example-recipient",
        config_entry=smtp_entry,
        suggested_object_id="example",
    )
    calls = []

    async def send(call):
        calls.append(call)

    hass.services.async_register("smtp", "send_message", send)
    hass.states.async_set("notify.example", "unknown")
    payload = {"document_id": document["id"], "request_id": "send-0001"}
    result = await manager.action("send", payload, 2)
    await manager.action("send", payload, 2)
    assert len(calls) == 1
    assert "html" in calls[0].data and "attachments" not in calls[0].data
    assert result["deliveries"][-1]["status"] == "handed_to_smtp"
    assert result["balance"]["remaining"] == "60.00"
    assert manager.ledger.state["payments"] == []
    hass.states.async_set("notify.example", "unavailable")
    with pytest.raises(BillingError, match="smtp_unavailable"):
        await manager.action(
            "send",
            payload | {"request_id": "send-0002"},
            manager.ledger.state["revision"],
        )


async def test_removed_or_changed_profile_cannot_redirect_old_document(hass):
    manager, entry, document = await prepared_manager(hass)
    profiles = [
        dict(entry.options["report_profiles"][0]) | {"targets": ["notify.someone_else"]}
    ]
    hass.config_entries.async_update_entry(
        entry, options=dict(entry.options) | {"report_profiles": profiles}
    )
    with pytest.raises(BillingError, match="profile_changed"):
        await manager.action(
            "send", {"document_id": document["id"], "request_id": "send-0001"}, 2
        )
    hass.config_entries.async_update_entry(
        entry, options=dict(entry.options) | {"report_profiles": []}
    )
    assert (await manager.action("document", {"document_id": document["id"]}, None))[
        "total"
    ] == "60.00"
    with pytest.raises(BillingError, match="profile_required"):
        await manager.action(
            "send", {"document_id": document["id"], "request_id": "send-0002"}, 2
        )


async def test_corrupt_storage_is_not_reset(hass):
    entry = sample_entry(hass)
    manager = BillingManager(hass, entry)
    with (
        patch.object(
            manager.store,
            "async_load",
            new=AsyncMock(return_value={"unexpected": "private-value"}),
        ),
        patch.object(manager.store, "async_save", new=AsyncMock()) as save,
    ):
        with pytest.raises(BillingError, match="storage_invalid"):
            await manager.action("overview", {}, None)
        save.assert_not_called()


async def test_hidden_admin_panel_and_options_link_preserve_existing_settings(
    hass, hass_ws_client, hass_client
):
    from custom_components.edc_sharing.config_flow import EdcSharingOptionsFlow

    assert await async_setup_component(hass, "frontend", {})
    entry = sample_entry(hass)
    before = dict(entry.options)
    await async_setup_billing(hass)
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "get_panels"})
    panel = (await client.receive_json())["result"][PANEL_PATH]
    assert panel["require_admin"] is True and panel["title"] is None
    assert not panel.get("config_panel_domain")
    module_url = panel["config"]["_panel_custom"]["module_url"]
    integration = await async_get_integration(hass, "edc_sharing")
    assert module_url == f"/edc_sharing/billing.js?v={integration.manifest['version']}"
    http_client = await hass_client(hass)
    resource = await http_client.get(module_url)
    assert resource.status == 200
    source = await resource.text()
    assert (
        'id="back" class="back" href="/config/integrations/integration/edc_sharing"'
        in source
    )
    assert "Zpět do integrace" in source and "Back to integration" in source
    flow = EdcSharingOptionsFlow(entry)
    flow.hass = hass
    result = await flow.async_step_billing()
    assert entry.entry_id in result["description_placeholders"]["url"]
    assert (await flow.async_step_billing({}))["step_id"] == "init"
    assert entry.options == before


async def test_occupied_billing_panel_and_setup_failure_do_not_affect_edc(
    hass, hass_ws_client
):
    from custom_components.edc_sharing import async_setup

    assert await async_setup_component(hass, "frontend", {})
    frontend.async_register_built_in_panel(
        hass,
        component_name="map",
        frontend_url_path=PANEL_PATH,
        sidebar_title="Keep this panel",
    )
    await async_setup_billing(hass)
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "get_panels"})
    panel = (await client.receive_json())["result"][PANEL_PATH]
    assert panel["component_name"] == "map"
    with (
        patch(
            "custom_components.edc_sharing.billing_api.async_setup_billing",
            new=AsyncMock(side_effect=ValueError("private-error")),
        ),
        patch(
            "custom_components.edc_sharing.dashboard_api.async_setup_dashboard_generator",
            new=AsyncMock(),
        ),
    ):
        assert await async_setup(hass, {})


async def test_revised_history_keeps_issued_amounts_but_blocks_smtp_and_qr(hass):
    """Skutečný manager odhalí změnu kWh při otevření, náhledu i odeslání."""
    manager, entry, document = await prepared_manager(hass)
    before = deepcopy(manager.ledger.state)
    changed = tuple(TargetDailySharing("EAN-A", date(2026, 1, day), Decimal(8),
                                      Decimal(0), Decimal(8), Decimal(100))
                    for day in (1, 2, 3))
    entry.runtime_data.coordinator.target_days_for_range = lambda start, end: {"EAN-A": changed}
    viewed = await manager.action("document", {"document_id": document["id"]}, None)
    assert viewed["total"] == document["total"]
    assert viewed["data_review"]["required"]
    assert "10 → 8 kWh" in viewed["text"]
    quote = await manager.action("preview", parameters(), None)
    assert not quote["can_issue"]
    assert quote["data_review"]["required"]
    with pytest.raises(BillingError, match="data_revision_required"):
        await manager.action("send", {"document_id": document["id"], "request_id": "review-send-001"},
                             manager.ledger.state["revision"])
    assert manager.ledger.state == before
