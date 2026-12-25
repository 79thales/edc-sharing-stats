"""Agregace úplných hodin EDC pro tepelnou mapu využití přetoků."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .calculation import DailySharing, HourlySharing


def daily_surplus_summary(rows: Iterable[DailySharing]) -> dict[str, Decimal | int | str | None]:
    """Sečte úplné denní agregace v kWh a vážená procenta za platné dny."""
    days = sorted((row for row in rows if row.complete), key=lambda row: row.day)
    if not days:
        return {"verified_days": 0}
    shared = sum((row.shared for row in days), Decimal(0))
    overflow = sum((row.producer_overflow for row in days), Decimal(0))
    used = sum((row.used_overflow for row in days), Decimal(0))
    consumption = sum((row.consumption for row in days), Decimal(0))
    return {
        "verified_days": len(days),
        "shared_kwh": shared,
        "surplus_kwh": overflow,
        "unused_kwh": sum((row.unused_overflow for row in days), Decimal(0)),
        "utilization": used * 100 / overflow if overflow > 0 else None,
        "coverage": shared * 100 / consumption if consumption > 0 else None,
        "average_shared_kwh": shared / len(days),
        "best_day": max(days, key=lambda row: row.shared).day.isoformat(),
        "lowest_day": min(days, key=lambda row: row.shared).day.isoformat(),
    }


@dataclass(frozen=True)
class SurplusCell:
    """Součty v kWh a počet skutečných hodin pro jeden den týdne a hodinu."""

    sample_count: int
    overflow: Decimal
    used: Decimal
    unused: Decimal
    shared: Decimal
    consumption: Decimal
    grid_purchase: Decimal
    coincidence: Decimal

    @property
    def utilization(self) -> Decimal | None:
        """Využití v procentech vážené energií, dostupné při kladném přetoku."""
        return self.used * 100 / self.overflow if self.overflow > 0 else None

    @property
    def coverage(self) -> Decimal | None:
        """Pokrytí spotřeby v procentech při kladné spotřebě."""
        return self.shared * 100 / self.consumption if self.consumption > 0 else None


def hourly_surplus_cells(
    rows: Iterable[HourlySharing],
    first_day: date,
    last_day: date,
    local_tz: tzinfo,
) -> dict[tuple[int, int], SurplusCell]:
    """Seskupí hodiny podle místního dne týdne (pondělí = 0) a hodiny.

    Rozsah místních dat je oboustranně včetně. Vstup tvoří skutečné úplné
    hodiny z parseru EDC, po případném nahrazení opravených záznamů.
    Zdvojená podzimní hodina má dva různé UTC začátky a oba se započtou.
    Chybějící buňka znamená nulový počet vzorků. Naměřenou nulu reprezentuje
    přítomná buňka s kladným počtem vzorků. Kolidující duplicita je chyba.
    """
    if first_day > last_day:
        raise ValueError("Konec období předchází začátku.")
    groups: dict[tuple[int, int], list[HourlySharing]] = {}
    seen: dict[datetime, HourlySharing] = {}
    for row in rows:
        if not getattr(row, "complete", True):
            continue
        if row.start.utcoffset() is None:
            raise ValueError("Čas měření musí obsahovat časové pásmo.")
        instant = row.start.astimezone(UTC)
        local = instant.astimezone(local_tz)
        if not first_day <= local.date() <= last_day:
            continue
        if instant in seen:
            if seen[instant] != row:
                raise ValueError("Pro stejnou hodinu existují různé hodnoty.")
            continue
        seen[instant] = row
        groups.setdefault((local.weekday(), local.hour), []).append(row)

    return {
        key: SurplusCell(
            len(group),
            sum((row.producer_overflow for row in group), Decimal(0)),
            sum((row.used_overflow for row in group), Decimal(0)),
            sum((row.unused_overflow for row in group), Decimal(0)),
            sum((row.shared for row in group), Decimal(0)),
            sum((row.consumption for row in group), Decimal(0)),
            sum((row.grid_purchase for row in group), Decimal(0)),
            sum((min(row.unused_overflow, row.grid_purchase) for row in group), Decimal(0)),
        )
        for key, group in groups.items()
    }
