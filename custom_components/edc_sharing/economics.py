"""Časově platné ceny a ekonomika sdílení z denních hodnot EDC."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from itertools import pairwise

CONF_ECONOMICS = "economics_schedules_v1"
CONF_ECONOMICS_BASELINE = "economics_baseline_v1"


@dataclass(frozen=True)
class PricePeriod:
    """Cena v Kč/kWh od prvního do posledního dne včetně.

    Datum patří kalendářnímu dni EDC v Praze. Chybějící konec označuje
    dobu neurčitou. Záporná cena je přípustná pro alternativní výkup.
    """

    start: date
    end: date | None
    price: Decimal
    note: str = ""

    def __post_init__(self) -> None:
        if self.end is not None and self.end < self.start:
            raise ValueError("Konec platnosti předchází začátku.")
        if not self.price.is_finite():
            raise ValueError("Cena musí být konečné desetinné číslo.")


@dataclass(frozen=True)
class PriceSchedule:
    """Seřazené intervaly bez překryvu. Mezery vracejí chybějící cenu."""

    periods: tuple[PricePeriod, ...] = ()

    def __post_init__(self) -> None:
        ordered = tuple(sorted(self.periods, key=lambda period: period.start))
        for earlier, later in pairwise(ordered):
            if earlier.end is None or later.start <= earlier.end:
                raise ValueError("Intervaly platnosti cen se překrývají.")
        object.__setattr__(self, "periods", ordered)

    def price_on(self, day: date) -> Decimal | None:
        """Vybere cenu platnou pro den dodávky, včetně výslovné nuly."""
        for period in reversed(self.periods):
            if day >= period.start:
                return period.price if period.end is None or day <= period.end else None
        return None


def parse_schedule(text: str, *, allow_negative: bool = False) -> PriceSchedule:
    """Načte začátek;konec;cenu a volitelnou poznámku v odděleném poli."""
    periods = []
    for line in text.splitlines():
        if not line.strip():
            continue
        start, end, amount, *notes = (part.strip() for part in line.split(";", 3))
        try:
            price = Decimal(amount.replace(",", "."))
        except InvalidOperation as error:
            raise ValueError("Cena nemá platný desetinný formát.") from error
        if not price.is_finite() or (price < 0 and not allow_negative):
            raise ValueError("Cena je mimo povolený rozsah.")
        periods.append(PricePeriod(
            date.fromisoformat(start), date.fromisoformat(end) if end else None, price,
            notes[0] if notes else "",
        ))
    return PriceSchedule(tuple(periods))


def schedule_text(schedule: PriceSchedule) -> str:
    """Uloží přesné desetinné ceny jako text vhodný i pro opětovnou editaci."""
    return "\n".join(
        f"{period.start};{period.end or ''};{period.price}"
        + (f";{period.note}" if period.note else "")
        for period in schedule.periods
    )


def configured_schedule(
    options: Mapping, scope: str, kind: str, legacy: Decimal | None = None
) -> PriceSchedule:
    """Virtuální migrace původní ceny pro dosud nenastavený rozsah.

    Původní cena platí pro celou dostupnou historii. U výslovně
    uloženého ceníku se mezery nepřepisují původní cenou.
    """
    text = options.get(CONF_ECONOMICS, {}).get(scope, {}).get(kind)
    if text is not None:
        return parse_schedule(text, allow_negative=kind == "export")
    if kind == "sale" and options.get(CONF_ECONOMICS):
        baseline = options.get(CONF_ECONOMICS_BASELINE, {}).get(scope)
        if baseline is not None:
            legacy = Decimal(baseline)
    if legacy is not None:
        return PriceSchedule((PricePeriod(date.min, None, legacy),))
    return PriceSchedule()


def sale_price_on(day: date, group: PriceSchedule, target: PriceSchedule) -> Decimal | None:
    """Rozliší nulovou individuální cenu od dědění platné skupinové ceny."""
    specific = target.price_on(day)
    return group.price_on(day) if specific is None else specific


def sharing_value(rows, group: PriceSchedule, target: PriceSchedule | None = None):
    """Ocení předané dny po jednotlivých dodávkách, v Kč bez zaokrouhlení."""
    total = Decimal(0)
    if target is None:
        target = PriceSchedule()
    for row in rows:
        price = sale_price_on(row.day, group, target)
        if price is None or price < 0:
            return None
        total += row.shared * price
    return total


def price_impact(
    rows: Mapping, before: Mapping, after: Mapping, fallback: Decimal,
    overrides: Mapping, today: date,
) -> tuple[int, int, Decimal, bool]:
    """Porovná prodejní ceny nad úplnými uloženými dny, částka v Kč.

    Částečný podklad dovoluje spočítat pouze známé rozdíly. Ztrátu
    dříve platné ceny označí zvlášť kvůli existujícím statistikám.
    """
    group_before = configured_schedule(before, "group", "sale", fallback)
    group_after = configured_schedule(after, "group", "sale", fallback)
    changed = missing = 0
    lost_price = False
    difference = Decimal(0)
    for ean, days in rows.items():
        old_sale = configured_schedule(before, ean, "sale", overrides.get(ean))
        new_sale = configured_schedule(after, ean, "sale", overrides.get(ean))
        for day, row in days.items():
            if day >= today or not row.complete:
                continue
            old = sale_price_on(day, group_before, old_sale)
            new = sale_price_on(day, group_after, new_sale)
            changed += int(old != new)
            if old is None or new is None:
                missing += 1
                lost_price |= old is not None and new is None
            else:
                difference += row.shared * (new - old)
    return changed, missing, difference, lost_price


@dataclass(frozen=True)
class DailyEconomics:
    """Srovnání v Kč za jeden den a odběrné místo."""

    day: date
    shared_kwh: Decimal
    sharing_value: Decimal
    alternative_export: Decimal | None
    alternative_purchase: Decimal | None

    @property
    def producer_benefit(self) -> Decimal | None:
        if self.alternative_export is None:
            return None
        return self.sharing_value - self.alternative_export

    @property
    def recipient_savings(self) -> Decimal | None:
        if self.alternative_purchase is None:
            return None
        return self.alternative_purchase - self.sharing_value

    @property
    def recipient_savings_percentage(self) -> Decimal | None:
        if self.alternative_purchase is None or self.alternative_purchase <= 0:
            return None
        return (
            (self.alternative_purchase - self.sharing_value)
            / self.alternative_purchase * 100
        )


def calculate_daily_economics(
    day: date,
    shared_kwh: Decimal,
    *,
    group_sale: PriceSchedule,
    target_sale: PriceSchedule,
    alternative_export: PriceSchedule,
    alternative_purchase: PriceSchedule,
) -> DailyEconomics | None:
    """Ocení ověřený denní součet po výběru cen platných ke dni EDC.

    Volající předává jen kompletní měření daného místa. Výkupní ceník
    lze použít, pokud pro vstupní energii platí společná nebo jednoznačně
    přiřazená sazba. Chybějící alternativní ceny ponechají příslušnou
    stranu srovnání nedostupnou. Výpočty nezaokrouhlují peníze na haléře.
    """
    if not shared_kwh.is_finite() or shared_kwh < 0:
        raise ValueError("Nasdílená energie musí být nezáporná a konečná.")
    sale = sale_price_on(day, group_sale, target_sale)
    if sale is None:
        return None
    export = alternative_export.price_on(day)
    purchase = alternative_purchase.price_on(day)
    if sale < 0 or (purchase is not None and purchase < 0):
        raise ValueError("Prodejní a alternativní nákupní cena musí být nezáporná.")
    return DailyEconomics(
        day,
        shared_kwh,
        shared_kwh * sale,
        None if export is None else shared_kwh * export,
        None if purchase is None else shared_kwh * purchase,
    )


def group_benefit(rows: Iterable[DailyEconomics]) -> Decimal | None:
    """Sečte čistý rozdíl alternativ pro předanou množinu záznamů.

    Volající ověřuje pokrytí všech členů a období. Pokud pro některý
    záznam schází alternativa, úplný součet nelze spočítat. Interní
    hodnota sdílení se ve skupinovém výsledku vzájemně vyruší.
    """
    total = None
    for row in rows:
        if row.alternative_export is None or row.alternative_purchase is None:
            return None
        total = (Decimal(0) if total is None else total) + (
            row.alternative_purchase - row.alternative_export
        )
    return total


def summarize_month(group_rows, target_rows, options, group_price, target_price, today):
    """Vybere hranice posledního dostupného měsíce podle kalendáře EDC."""
    end = max((day for day in group_rows if day < today), default=None)
    if end is None:
        return {}, {}
    return summarize_period(
        group_rows, target_rows, options, group_price, target_price,
        end.replace(day=1), end,
    )


def summarize_period(group_rows, target_rows, options, group_price, target_price, start, end):
    """Souhrn za dny EDC od start do end včetně bez odhadování mezer.

    Příjemce se započte za den s úplným měřením. Součet skupiny se zveřejní
    pouze při shodě denní energie skupiny a příjemců, úplných cenách a
    souvislé historii od začátku měsíce po poslední uzavřený den EDC.
    """
    sale = configured_schedule(options, "group", "sale", group_price)
    export = configured_schedule(options, "group", "export")
    schedules = {
        ean: (
            configured_schedule(options, ean, "sale", target_price(ean)),
            configured_schedule(options, ean, "purchase"),
        )
        for ean in target_rows
    }
    results = []
    checked = 0
    priced_days = set()
    for day in sorted(day for day in group_rows if start <= day <= end):
        source = group_rows[day]
        if not source.complete:
            continue
        matching = {
            ean: rows[day].shared for ean, rows in target_rows.items()
            if day in rows and rows[day].complete
        }
        if not matching or abs(sum(matching.values(), Decimal(0)) - source.shared) > Decimal("0.000001"):
            continue
        checked += 1
        day_results = []
        for ean, energy in matching.items():
            target_sale, purchase = schedules[ean]
            result = calculate_daily_economics(
                day, energy, group_sale=sale, target_sale=target_sale,
                alternative_export=export, alternative_purchase=purchase,
            )
            day_results.append(result)
        if all(result is not None for result in day_results):
            priced_days.add(day)
        results.extend(day_results)
    expected = (end - start).days + 1
    attributes = {
        "data_start": start.isoformat(), "data_end": end.isoformat(),
        "verified_days": checked, "expected_days": expected,
        "days_with_sale_price": len(priced_days),
    }
    if checked != expected or any(row is None for row in results):
        return {}, attributes

    def total(field):
        values = [getattr(row, field) for row in results]
        if any(value is None for value in values):
            return None
        return sum(values, Decimal(0))

    return {
        "economic_sharing_value": total("sharing_value"),
        "economic_alternative_export": total("alternative_export"),
        "economic_producer_benefit": total("producer_benefit"),
        "economic_recipient_savings": total("recipient_savings"),
        "economic_group_benefit": group_benefit(results),
    }, attributes


def recipient_period(rows, options, ean, group_price, target_price, start, end):
    """Souhrn jednoho EANu v Kč a procentech, s dostupností každé metriky."""
    group = configured_schedule(options, "group", "sale", group_price)
    target = configured_schedule(options, ean, "sale", target_price)
    purchase = configured_schedule(options, ean, "purchase")
    days = {day: row for day, row in rows.items() if start <= day <= end and row.complete}
    expected = (end - start).days + 1
    attributes = {
        "data_start": start.isoformat(), "data_end": end.isoformat(),
        "verified_days": len(days), "expected_days": expected,
    }
    if not days or len(days) != expected:
        return {}, attributes
    sales = {day: sale_price_on(day, group, target) for day in days}
    purchases = {day: purchase.price_on(day) for day in days}
    attributes["days_with_sale_price"] = sum(price is not None for price in sales.values())
    attributes["days_with_purchase_price"] = sum(price is not None for price in purchases.values())

    def value(prices):
        if any(price is None for price in prices.values()):
            return None
        return sum((row.shared * prices[day] for day, row in days.items()), Decimal(0))

    cost = value(sales)
    alternative = value(purchases)
    savings = None if cost is None or alternative is None else alternative - cost
    return {
        "economic_sharing_cost": cost,
        "economic_purchase_value": alternative,
        "economic_savings": savings,
        "economic_savings_percentage": (
            savings * 100 / alternative
            if savings is not None and alternative is not None and alternative > 0 else None
        ),
    }, attributes
