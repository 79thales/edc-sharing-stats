"""Kontroly pokrytí a časování hodin pro tepelnou mapu EDC."""

import importlib.util
import sys
import unittest
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from test_calculation import _Prague2026Timezone

MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components" / "edc_sharing" / "surplus_analysis.py"
)
SPEC = importlib.util.spec_from_file_location("edc_surplus_analysis", MODULE_PATH)
assert SPEC and SPEC.loader
analysis = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = analysis
SPEC.loader.exec_module(analysis)


def sample(hour: int, overflow: str, shared: str) -> SimpleNamespace:
    """Vytvoří úplnou hodinu v UTC před nebo po podzimním přechodu."""
    surplus = Decimal(overflow)
    used = Decimal(shared)
    return SimpleNamespace(
        start=datetime(2026, 10, 25, hour, tzinfo=UTC),
        producer_overflow=surplus,
        used_overflow=used,
        unused_overflow=surplus - used,
        shared=used,
        consumption=Decimal(10),
        grid_purchase=Decimal(10) - used,
    )


class SurplusAnalysisTest(unittest.TestCase):
    """Ověří skutečné počty hodin a vážená procenta."""

    def test_fall_back_preserves_both_hours(self):
        day = date(2026, 10, 25)
        first = sample(0, "4", "4")
        second = sample(1, "16", "4")
        cells = analysis.hourly_surplus_cells(
            [first, second, first], day, day, _Prague2026Timezone()
        )
        cell = cells[(6, 2)]
        self.assertEqual(cell.sample_count, 2)
        self.assertEqual(cell.utilization, Decimal(40))
        self.assertNotIn((6, 3), cells)

    def test_measured_zero_retains_sample(self):
        day = date(2026, 10, 25)
        cells = analysis.hourly_surplus_cells(
            [sample(0, "0", "0")], day, day, _Prague2026Timezone()
        )
        self.assertEqual(cells[(6, 2)].sample_count, 1)
        self.assertEqual(cells[(6, 2)].unused, Decimal(0))
        self.assertIsNone(cells[(6, 2)].utilization)
