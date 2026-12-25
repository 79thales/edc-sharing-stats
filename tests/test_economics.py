"""Kontroly denní platnosti ceníku a srovnání alternativ obou stran."""

import importlib.util
import sys
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

MODULE_PATH = (
    Path(__file__).parents[1] / "custom_components" / "edc_sharing" / "economics.py"
)
SPEC = importlib.util.spec_from_file_location("edc_economics", MODULE_PATH)
assert SPEC and SPEC.loader
economics = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = economics
SPEC.loader.exec_module(economics)

PricePeriod = economics.PricePeriod
PriceSchedule = economics.PriceSchedule
calculate_daily_economics = economics.calculate_daily_economics
group_benefit = economics.group_benefit

DAY = date(2026, 4, 1)


def schedule(amount: str) -> PriceSchedule:
    """Jedna cena v Kč/kWh platná od referenčního dne."""
    return PriceSchedule((PricePeriod(DAY, None, Decimal(amount)),))


def test_reference_economics() -> None:
    """Vnitřní platba se ve společném přínosu nezapočte dvakrát."""
    row = calculate_daily_economics(
        DAY, Decimal(500), group_sale=schedule("2.50"),
        target_sale=PriceSchedule(), alternative_export=schedule("0.80"),
        alternative_purchase=schedule("3.50"),
    )
    assert row is not None
    assert row.sharing_value == Decimal(1250)
    assert row.alternative_export == Decimal(400)
    assert row.producer_benefit == Decimal(850)
    assert row.recipient_savings == Decimal(500)
    assert group_benefit([row]) == Decimal(1350)


def test_zero_target_price_and_negative_export() -> None:
    """Nulová individuální cena má přednost a záporný výkup je přípustný."""
    row = calculate_daily_economics(
        DAY, Decimal(2), group_sale=schedule("2"),
        target_sale=schedule("0"), alternative_export=schedule("-1"),
        alternative_purchase=PriceSchedule(),
    )
    assert row is not None
    assert row.sharing_value == 0
    assert row.producer_benefit == 2
    assert row.recipient_savings is None
    assert group_benefit([row]) is None


def test_price_on_respects_end_and_next_start() -> None:
    """Den po skončení ceny zůstane nepokrytý až do další platnosti."""
    march = PricePeriod(date(2026, 3, 1), date(2026, 3, 31), Decimal(2))
    may = PricePeriod(date(2026, 5, 1), None, Decimal(3))
    prices = PriceSchedule((may, march))
    assert prices.price_on(date(2026, 3, 31)) == 2
    assert prices.price_on(DAY) is None
    assert prices.price_on(date(2026, 5, 1)) == 3


def test_overlapping_periods_are_rejected() -> None:
    """Dvě ceny nesmí platit ani jediný společný kalendářní den."""
    with unittest.TestCase().assertRaisesRegex(ValueError, "překrývají"):
        PriceSchedule((
            PricePeriod(date(2026, 3, 1), DAY, Decimal(2)),
            PricePeriod(DAY, None, Decimal(3)),
        ))


def test_month_uses_dated_prices_and_requires_reconciled_days() -> None:
    """Oprava ceny od druhého dne zachová první den a odhalí chybějící EAN."""
    second = date(2026, 4, 2)
    today = date(2026, 4, 3)
    measurement = SimpleNamespace(shared=Decimal(10), complete=True)
    group = {DAY: measurement, second: measurement}
    targets = {"a": dict(group)}
    options = {economics.CONF_ECONOMICS: {
        "group": {"sale": "2026-04-01;2026-04-01;2\n2026-04-02;;3", "export": "2026-04-01;;1"},
        "a": {"purchase": "2026-04-01;;4"},
    }}
    values, attributes = economics.summarize_month(
        group, targets, options, Decimal(7), lambda _: None, today
    )
    assert values["economic_sharing_value"] == 50
    assert values["economic_group_benefit"] == 60
    assert attributes["verified_days"] == 2
    del targets["a"][second]
    values, attributes = economics.summarize_month(
        group, targets, options, Decimal(7), lambda _: None, today
    )
    assert not values
    assert attributes["verified_days"] == 1


def load_tests(loader, tests, pattern):
    """Zařadí samostatné scénáře do existujícího unittest discovery."""
    for scenario in (
        test_reference_economics,
        test_zero_target_price_and_negative_export,
        test_price_on_respects_end_and_next_start,
        test_overlapping_periods_are_rejected,
        test_month_uses_dated_prices_and_requires_reconciled_days,
    ):
        tests.addTest(unittest.FunctionTestCase(scenario))
    return tests
