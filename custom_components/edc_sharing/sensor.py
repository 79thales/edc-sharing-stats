"""Sensors for EDC electricity sharing."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, Platform, UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import EdcConfigEntry
from .calculation import (
    PRAGUE_TZ,
    EanInfo,
    SharingStatistics,
    SurplusUtilization,
    TargetPeriodSummary,
    TargetSharingStatistics,
)
from .const import (
    CONF_SALE_PRICE,
    CONF_SSE_ID,
    CONF_SSE_NAME,
    DEFAULT_SALE_PRICE,
    DOMAIN,
)
from .coordinator import EdcSharingCoordinator
from .ean_settings import configured_ean_settings, ean_location, ean_name
from .economics import (
    CONF_ECONOMICS,
    configured_schedule,
    recipient_period,
    summarize_period,
)
from .energy import energy_statistic_id, energy_targets, target_hourly_statistic_id
from .surplus_analysis import daily_surplus_summary, hourly_surplus_cells


@dataclass(frozen=True, kw_only=True)
class EdcSensorDescription(SensorEntityDescription):
    value_fn: Callable[[SharingStatistics], Decimal]
    attributes_fn: Callable[[SharingStatistics], dict[str, Any]] | None = None


@dataclass(frozen=True, kw_only=True)
class TargetSensorDescription(SensorEntityDescription):
    """One value calculated independently for a target EAN."""

    value_fn: Callable[[TargetSharingStatistics], Decimal]
    attributes_fn: (
        Callable[[TargetSharingStatistics], dict[str, Any]] | None
    ) = None


ENERGY_TOTAL = {
    "device_class": SensorDeviceClass.ENERGY,
    "native_unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
    "state_class": SensorStateClass.TOTAL,
    "suggested_display_precision": 2,
}


def _latest_attributes(statistics: SharingStatistics) -> dict[str, Any]:
    """Describe which delayed EDC day is represented by the current value."""
    return {
        "data_date": statistics.latest_day.isoformat()
        if statistics.latest_day is not None
        else None
    }


def _utilization_attributes(value: SurplusUtilization) -> dict[str, Any]:
    """Expose the inputs and available range behind a utilization value."""
    return {
        "shared_kwh": float(value.shared),
        "production_surplus_kwh": float(value.production_surplus),
        "unused_surplus_kwh": float(value.unused_surplus),
        "data_start": value.data_start.isoformat() if value.data_start else None,
        "data_end": value.data_end.isoformat() if value.data_end else None,
        "available_days": value.available_days,
    }


SURPLUS_UTILIZATION = {
    "native_unit_of_measurement": PERCENTAGE,
    "state_class": SensorStateClass.MEASUREMENT,
    "suggested_display_precision": 1,
    "icon": "mdi:solar-power-variant",
}


def _target_latest_attributes(
    statistics: TargetSharingStatistics,
) -> dict[str, Any]:
    """Describe the delayed EDC day behind a target EAN value."""
    return {
        "data_date": statistics.latest_day.isoformat()
        if statistics.latest_day is not None
        else None,
        "sale_price_czk_per_kwh": float(statistics.sale_price),
    }


def _target_period_attributes(
    summary: TargetPeriodSummary, price: Decimal
) -> dict[str, Any]:
    """Expose the actual available range for a target period."""
    return {
        "data_start": summary.data_start.isoformat() if summary.data_start else None,
        "data_end": summary.data_end.isoformat() if summary.data_end else None,
        "available_days": summary.available_days,
        "sale_price_czk_per_kwh": float(price),
    }


SENSORS: tuple[EdcSensorDescription, ...] = (
    EdcSensorDescription(key="shared_today", translation_key="shared_today", value_fn=lambda x: x.latest.shared, attributes_fn=_latest_attributes, **ENERGY_TOTAL),
    EdcSensorDescription(key="consumption_today", translation_key="consumption_today", value_fn=lambda x: x.latest.consumption, attributes_fn=_latest_attributes, **ENERGY_TOTAL),
    EdcSensorDescription(key="grid_today", translation_key="grid_today", value_fn=lambda x: x.latest.grid_purchase, attributes_fn=_latest_attributes, **ENERGY_TOTAL),
    EdcSensorDescription(key="unused_today", translation_key="unused_today", value_fn=lambda x: x.latest.unused_overflow, attributes_fn=_latest_attributes, **ENERGY_TOTAL),
    EdcSensorDescription(
        key="coverage_today", translation_key="coverage_today", value_fn=lambda x: x.latest.coverage,
        native_unit_of_measurement=PERCENTAGE, state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
        attributes_fn=_latest_attributes,
    ),
    EdcSensorDescription(
        key="revenue_today", translation_key="revenue_today", value_fn=lambda x: x.latest.shared * x.sale_price,
        device_class=SensorDeviceClass.MONETARY, native_unit_of_measurement="CZK", state_class=SensorStateClass.TOTAL, suggested_display_precision=2,
        attributes_fn=_latest_attributes,
    ),
    EdcSensorDescription(key="shared_month", translation_key="shared_month", value_fn=lambda x: x.month_shared, **ENERGY_TOTAL),
    EdcSensorDescription(key="consumption_month", translation_key="consumption_month", value_fn=lambda x: x.month_consumption, **ENERGY_TOTAL),
    EdcSensorDescription(key="grid_month", translation_key="grid_month", value_fn=lambda x: x.month_grid_purchase, **ENERGY_TOTAL),
    EdcSensorDescription(key="overflow_month", translation_key="overflow_month", value_fn=lambda x: x.month_overflow, **ENERGY_TOTAL),
    EdcSensorDescription(key="unused_month", translation_key="unused_month", value_fn=lambda x: x.month_unused, **ENERGY_TOTAL),
    EdcSensorDescription(
        key="coverage_month", translation_key="coverage_month", value_fn=lambda x: x.month_coverage,
        native_unit_of_measurement=PERCENTAGE, state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
    EdcSensorDescription(
        key="production_profit_month", translation_key="production_profit_month", value_fn=lambda x: x.month_revenue,
        device_class=SensorDeviceClass.MONETARY, native_unit_of_measurement="CZK", state_class=SensorStateClass.TOTAL, suggested_display_precision=2,
        attributes_fn=lambda x: {"sale_price_czk_per_kwh": float(x.sale_price)},
    ),
    EdcSensorDescription(
        key="sale_price", translation_key="sale_price", value_fn=lambda x: x.sale_price,
        native_unit_of_measurement="CZK/kWh", state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=2,
    ),
    EdcSensorDescription(
        key="surplus_utilization_latest_available_day",
        translation_key="surplus_utilization_latest_available_day",
        value_fn=lambda x: x.surplus_utilization_latest_available_day.value,
        attributes_fn=lambda x: _utilization_attributes(
            x.surplus_utilization_latest_available_day
        ),
        **SURPLUS_UTILIZATION,
    ),
    EdcSensorDescription(
        key="surplus_utilization_this_week",
        translation_key="surplus_utilization_this_week",
        value_fn=lambda x: x.surplus_utilization_this_week.value,
        attributes_fn=lambda x: _utilization_attributes(
            x.surplus_utilization_this_week
        ),
        **SURPLUS_UTILIZATION,
    ),
    EdcSensorDescription(
        key="surplus_utilization_this_month",
        translation_key="surplus_utilization_this_month",
        value_fn=lambda x: x.surplus_utilization_this_month.value,
        attributes_fn=lambda x: _utilization_attributes(
            x.surplus_utilization_this_month
        ),
        **SURPLUS_UTILIZATION,
    ),
    EdcSensorDescription(
        key="surplus_utilization_this_year",
        translation_key="surplus_utilization_this_year",
        value_fn=lambda x: x.surplus_utilization_this_year.value,
        attributes_fn=lambda x: _utilization_attributes(
            x.surplus_utilization_this_year
        ),
        **SURPLUS_UTILIZATION,
    ),
    EdcSensorDescription(
        key="surplus_utilization_total",
        translation_key="surplus_utilization_total",
        value_fn=lambda x: x.surplus_utilization_total.value,
        attributes_fn=lambda x: _utilization_attributes(
            x.surplus_utilization_total
        ),
        **SURPLUS_UTILIZATION,
    ),
)


TARGET_SENSORS: tuple[TargetSensorDescription, ...] = (
    TargetSensorDescription(
        key="shared_latest_available_day",
        translation_key="target_shared_latest_available_day",
        value_fn=lambda x: x.latest.shared,
        attributes_fn=_target_latest_attributes,
        **ENERGY_TOTAL,
    ),
    TargetSensorDescription(
        key="consumption_latest_available_day",
        translation_key="target_consumption_latest_available_day",
        value_fn=lambda x: x.latest.consumption,
        attributes_fn=_target_latest_attributes,
        **ENERGY_TOTAL,
    ),
    TargetSensorDescription(
        key="grid_purchase_latest_available_day",
        translation_key="target_grid_purchase_latest_available_day",
        value_fn=lambda x: x.latest.grid_purchase,
        attributes_fn=_target_latest_attributes,
        **ENERGY_TOTAL,
    ),
    TargetSensorDescription(
        key="sharing_coverage_latest_available_day",
        translation_key="target_sharing_coverage_latest_available_day",
        value_fn=lambda x: x.latest.coverage,
        attributes_fn=_target_latest_attributes,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    TargetSensorDescription(
        key="sharing_value_latest_available_day",
        translation_key="target_sharing_value_latest_available_day",
        value_fn=lambda x: x.latest.revenue,
        attributes_fn=_target_latest_attributes,
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="CZK",
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
    ),
    TargetSensorDescription(
        key="shared_this_month",
        translation_key="target_shared_this_month",
        value_fn=lambda x: x.month.shared,
        attributes_fn=lambda x: _target_period_attributes(x.month, x.sale_price),
        **ENERGY_TOTAL,
    ),
    TargetSensorDescription(
        key="consumption_this_month",
        translation_key="target_consumption_this_month",
        value_fn=lambda x: x.month.consumption,
        attributes_fn=lambda x: _target_period_attributes(x.month, x.sale_price),
        **ENERGY_TOTAL,
    ),
    TargetSensorDescription(
        key="grid_purchase_this_month",
        translation_key="target_grid_purchase_this_month",
        value_fn=lambda x: x.month.grid_purchase,
        attributes_fn=lambda x: _target_period_attributes(x.month, x.sale_price),
        **ENERGY_TOTAL,
    ),
    TargetSensorDescription(
        key="sharing_coverage_this_month",
        translation_key="target_sharing_coverage_this_month",
        value_fn=lambda x: x.month.coverage,
        attributes_fn=lambda x: _target_period_attributes(x.month, x.sale_price),
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    TargetSensorDescription(
        key="sharing_value_this_month",
        translation_key="target_sharing_value_this_month",
        value_fn=lambda x: x.month.revenue,
        attributes_fn=lambda x: _target_period_attributes(x.month, x.sale_price),
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="CZK",
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
    ),
    TargetSensorDescription(
        key="electricity_sale_price",
        translation_key="target_electricity_sale_price",
        value_fn=lambda x: x.sale_price,
        native_unit_of_measurement="CZK/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        icon="mdi:currency-usd",
    ),
)

HISTORY_KEYS: dict[str, str] = {
    "shared_today": "shared",
    "consumption_today": "consumption",
    "grid_today": "grid",
    "unused_today": "unused",
    "coverage_today": "coverage",
    "revenue_today": "revenue",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EdcConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up all EDC sensors."""
    await _async_refresh_existing_entity_names(hass, entry)
    group_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, str(entry.data[CONF_SSE_ID]))},
        name=str(entry.data[CONF_SSE_NAME]),
        manufacturer="Elektroenergetické datové centrum, a. s.",
        model="Skupina sdílení elektřiny",
        configuration_url="https://portal.edc-cr.cz/sprava-dat/zobrazeni-dat",
    )
    async_add_entities(
        [EdcSharingSensor(entry, description) for description in SENSORS]
        + [
            EdcUpdateAttemptSensor(entry),
            EdcHistoryBackfillStatusSensor(entry),
            EdcHistoryEarliestDateSensor(entry),
            *(EdcEconomicsSensor(entry, key) for key in ECONOMICS_KEYS),
            EdcSurplusHoursSensor(entry),
        ]
    )
    known_eans: set[tuple[str, str]] = set()

    @callback
    def async_add_new_eans() -> None:
        new_eans = [
            ean_info
            for ean_info in entry.runtime_data.coordinator.eans
            if (ean_info.role, ean_info.ean) not in known_eans
        ]
        if not new_eans:
            return
        known_eans.update((item.role, item.ean) for item in new_eans)
        entities: list[SensorEntity] = [
            EdcEanSensor(entry, item) for item in new_eans
        ]
        for item in new_eans:
            if item.role == "target":
                entities.extend(
                    EdcTargetSensor(
                        entry,
                        item.ean,
                        description,
                        group_device.id,
                    )
                    for description in TARGET_SENSORS
                )
                entities.extend(
                    EdcEconomicsSensor(entry, key, item.ean)
                    for key in RECIPIENT_ECONOMICS_KEYS
                )
        async_add_entities(entities)

    async_add_new_eans()
    entry.async_on_unload(
        entry.runtime_data.coordinator.async_add_listener(async_add_new_eans)
    )


ECONOMICS_KEYS = (
    "economic_sharing_value", "economic_producer_benefit",
    "economic_recipient_savings", "economic_group_benefit",
)
RECIPIENT_ECONOMICS_KEYS = (
    "economic_sharing_cost", "economic_purchase_value",
    "economic_savings", "economic_savings_percentage",
)


class EdcEconomicsSensor(CoordinatorEntity[EdcSharingCoordinator], SensorEntity):
    """Výsledek posledního dostupného měsíce v Kč i při výpadku čtení EDC."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "CZK"
    _unrecorded_attributes: ClassVar[frozenset[str]] = frozenset({"periods"})

    def __init__(self, entry: EdcConfigEntry, key: str, ean: str | None = None) -> None:
        super().__init__(entry.runtime_data.coordinator)
        self._entry = entry
        self._key = key
        self._ean = ean
        self._attr_translation_key = key
        group_id = str(entry.data[CONF_SSE_ID])
        device_id = f"{group_id}_target_{ean}" if ean is not None else group_id
        self._attr_unique_id = f"{device_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, device_id)})
        if key == "economic_savings_percentage":
            self._attr_device_class = None
            self._attr_native_unit_of_measurement = PERCENTAGE

    def _summary(self, *, extended: bool = False) -> tuple[dict, dict]:
        """Přečte uložené dny. Vedle stavu měsíce nabízí další období v atributech."""
        options = self._entry.options
        if PRAGUE_TZ is None:
            return {}, {}
        group_price = Decimal(str(options.get(
            CONF_SALE_PRICE, self._entry.data.get(CONF_SALE_PRICE, DEFAULT_SALE_PRICE)
        )))
        prices = configured_ean_settings(options)
        today = datetime.now(PRAGUE_TZ).date()
        group_rows = self.coordinator._history_days
        targets = self.coordinator._history_target_days
        if self._ean is not None:
            rows = targets.get(self._ean, {})

            def calculate(start, end):
                return recipient_period(
                    rows, options, self._ean, group_price,
                    prices.get(self._ean, {}).get("price"), start, end,
                )
        else:
            rows = group_rows

            def calculate(start, end):
                return summarize_period(
                    group_rows, targets, options, group_price,
                    lambda ean: prices.get(ean, {}).get("price"), start, end,
                )
        dates = [day for day in rows if day < today]
        if not dates:
            return {}, {}
        end = max(dates)
        month_start = end.replace(day=1)
        values, attributes = calculate(month_start, end)
        if extended:
            if self._ean is not None:
                # Podíl je porovnatelný jen za shodné, úplné dny skupiny
                # a místa. U průměru dělíme počtem dnů v úplném období.
                expected = attributes["expected_days"]
                matching_group = [
                    group_rows[day] for day in rows
                    if month_start <= day <= end and day in group_rows
                    and rows[day].complete and group_rows[day].complete
                ]
                if len(matching_group) == expected:
                    total = sum((row.shared for row in matching_group), Decimal(0))
                    own = sum((rows[row.day].shared for row in matching_group), Decimal(0))
                    if total > 0 and own <= total:
                        attributes["sharing_share_percentage"] = float(own * 100 / total)
                savings = values.get("economic_savings")
                if savings is not None:
                    attributes["average_daily_savings_czk"] = float(savings / expected)
            previous_end = month_start - timedelta(days=1)
            periods = {}
            for name, first, last in (
                ("latest_day", end, end),
                ("previous_month", previous_end.replace(day=1), previous_end),
                ("year_to_date", end.replace(month=1, day=1), end),
                ("retained_history", min(dates), end),
            ):
                totals, coverage = calculate(first, last)
                value = totals.get(self._key)
                periods[name] = {**coverage, "value": float(value) if value is not None else None}
            attributes["periods"] = periods
            # Diagnostika uvádí počet zadaných sazeb tohoto rozsahu.
            scope = "group" if self._ean is None else self._ean
            from_options = options.get(CONF_ECONOMICS, {})
            attributes["configured_price_periods"] = {
                kind: len(value.splitlines())
                for kind, value in from_options.get(scope, {}).items()
            }
        return values, attributes

    @property
    def available(self) -> bool:
        return self.native_value is not None

    @property
    def native_value(self) -> Decimal | None:
        return self._summary()[0].get(self._key)

    @property
    def extra_state_attributes(self) -> dict:
        return self._summary(extended=True)[1]


class EdcSurplusHoursSensor(CoordinatorEntity[EdcSharingCoordinator], SensorEntity):
    """Časové profily za posledních 7, 30 a 90 dní dostupných hodin EDC."""

    _attr_has_entity_name = True
    _attr_translation_key = "surplus_hourly_analysis"
    # Matice slouží dashboardu. Recorder by opakovaně ukládal celý její obsah.
    _unrecorded_attributes: ClassVar[frozenset[str]] = frozenset(
        {"cells", "cells_7", "cells_90", "cells_month", "cells_previous_month",
         "cells_year", "cells_custom", "daily_summary", "daily_comparison"}
    )

    def __init__(self, entry: EdcConfigEntry) -> None:
        super().__init__(entry.runtime_data.coordinator)
        group_id = str(entry.data[CONF_SSE_ID])
        self._attr_unique_id = f"{group_id}_surplus_hourly_analysis"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, group_id)})

    @property
    def available(self) -> bool:
        return PRAGUE_TZ is not None and bool(self.coordinator._hours)

    @property
    def native_value(self) -> str | None:
        end = max(self.coordinator._hours, default=None)
        if end is None or PRAGUE_TZ is None:
            return None
        return end.astimezone(PRAGUE_TZ).date().isoformat()

    @property
    def extra_state_attributes(self) -> dict:
        """Předá kWh na vzorek a počet skutečných hodin pro každou buňku."""
        end = self.native_value
        if end is None or PRAGUE_TZ is None:
            return {}
        last_day = date.fromisoformat(end)
        attributes = {"data_end": end}
        month_start = last_day.replace(day=1)
        summary = daily_surplus_summary(
            row for day, row in self.coordinator._history_days.items()
            if month_start <= day <= last_day
        )
        attributes["daily_summary"] = {
            **{key: float(value) if isinstance(value, Decimal) else value
               for key, value in summary.items()},
            "expected_days": (last_day - month_start).days + 1,
        }
        # Modelová výkupní hodnota nevyužitých přetoků. Vyžaduje úplné
        # měření i sazbu pro každý zahrnutý den, včetně výslovné nuly.
        export = configured_schedule(self.coordinator.config_entry.options, "group", "export")
        daily = [
            row for day, row in self.coordinator._history_days.items()
            if month_start <= day <= last_day and row.complete
        ]
        rates = [export.price_on(row.day) for row in daily]
        if len(daily) == attributes["daily_summary"]["expected_days"] and all(
            rate is not None for rate in rates
        ):
            attributes["daily_summary"]["unused_export_value"] = float(sum(
                (row.unused_overflow * rate for row, rate in zip(daily, rates, strict=True)),
                Decimal(0),
            ))
        # Stejný počet dnů od začátku měsíce usnadňuje srovnání
        # průběžného měsíce. Skutečné pokrytí je uvedeno u obou stran.
        comparable = {}
        previous = month_start - timedelta(days=1)
        previous_year = last_day.year - 1
        for key, first, last_available in (
            ("previous_month", previous.replace(day=1), previous),
            ("previous_year", date(previous_year, last_day.month, 1),
             date(previous_year, last_day.month, 1) + timedelta(days=last_day.day - 1)),
        ):
            final = min(first + timedelta(days=last_day.day - 1), last_available)
            if final.month != first.month:
                # 29. únor při srovnání s rokem bez přestupného dne.
                final = final.replace(day=1) - timedelta(days=1)
            compared = daily_surplus_summary(
                row for day, row in self.coordinator._history_days.items()
                if first <= day <= final
            )
            comparable[key] = {
                **{name: float(value) if isinstance(value, Decimal) else value
                   for name, value in compared.items()},
                "expected_days": (final - first).days + 1,
                "start": first.isoformat(), "end": final.isoformat(),
            }
        attributes["daily_comparison"] = comparable
        ranges = {
            "cells_7": (last_day - timedelta(days=6), last_day),
            "cells": (last_day - timedelta(days=29), last_day),
            "cells_90": (last_day - timedelta(days=89), last_day),
            "cells_month": (month_start, last_day),
            "cells_year": (last_day.replace(month=1, day=1), last_day),
        }
        if month_start > date.min:
            previous_end = month_start - timedelta(days=1)
            ranges["cells_previous_month"] = (previous_end.replace(day=1), previous_end)
        custom = self.coordinator.config_entry.options.get("economics_efficiency_range")
        if custom:
            ranges["cells_custom"] = (
                date.fromisoformat(custom["start"]), date.fromisoformat(custom["end"])
            )
        for key, (first_day, final_day) in ranges.items():
            cells = hourly_surplus_cells(
                self.coordinator._hours.values(), first_day, final_day, PRAGUE_TZ
            )
            attributes[f"{key}_start"] = first_day.isoformat()
            attributes[f"{key}_end"] = final_day.isoformat()
            attributes[key] = {
                f"{weekday}_{hour}": {
                    "unused_kwh": float(cell.unused / cell.sample_count),
                    "shared_kwh": float(cell.shared / cell.sample_count),
                    "overflow_kwh": float(cell.overflow / cell.sample_count),
                    "consumption_kwh": float(cell.consumption / cell.sample_count),
                    "utilization": None if cell.utilization is None else float(cell.utilization),
                    "coverage": None if cell.coverage is None else float(cell.coverage),
                    "samples": cell.sample_count,
                    # Průnik součtů za hodinu je pouze horní odhad.
                    "unused_with_grid_kwh": float(cell.coincidence / cell.sample_count),
                }
                for (weekday, hour), cell in cells.items()
            }
        return attributes


async def _async_refresh_existing_entity_names(
    hass: HomeAssistant, entry: EdcConfigEntry
) -> None:
    """Replace generic legacy names without touching user customizations."""
    translations = await async_get_translations(
        hass, hass.config.language, "entity", {DOMAIN}
    )
    registry = er.async_get(hass)
    for description in SENSORS:
        entity_id = registry.async_get_entity_id(
            Platform.SENSOR,
            DOMAIN,
            f"{entry.data[CONF_SSE_ID]}_{description.key}",
        )
        if entity_id is None:
            continue
        registry_entry = registry.async_get(entity_id)
        if registry_entry is None or registry_entry.name is not None:
            continue
        name = translations.get(
            f"component.{DOMAIN}.entity.sensor.{description.translation_key}.name"
        )
        if name and registry_entry.original_name != name:
            registry.async_update_entity(entity_id, original_name=name)


class EdcSharingSensor(CoordinatorEntity[EdcSharingCoordinator], SensorEntity):
    """One calculated EDC sensor."""

    _attr_has_entity_name = True

    def __init__(self, entry: EdcConfigEntry, description: EdcSensorDescription) -> None:
        super().__init__(entry.runtime_data.coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.data[CONF_SSE_ID]}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(entry.data[CONF_SSE_ID]))},
            name=str(entry.data[CONF_SSE_NAME]),
            manufacturer="Elektroenergetické datové centrum, a. s.",
            model="Skupina sdílení elektřiny",
            configuration_url="https://portal.edc-cr.cz/sprava-dat/zobrazeni-dat",
        )

    @property
    def available(self) -> bool:
        """Zachovat poslední platný den/souhrny i při selhání nového načtení.

        HTTP stav není dostupnost uložených kWh. Prázdná historie se nadále
        nezobrazuje jako nulová energie; cena je známé nastavení, ne měření.
        ID, jednotky i význam stávajících senzorů zůstávají beze změny.
        """
        return self.coordinator.data is not None and (
            self.entity_description.key == "sale_price" or self.coordinator.has_available_history)

    @property
    def native_value(self) -> Decimal:
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        attributes = (
            self.entity_description.attributes_fn(self.coordinator.data)
            if self.entity_description.attributes_fn is not None
            else {}
        )
        attributes["last_fetch_result"] = self.coordinator.last_attempt_result
        attributes["data_source"] = "retained_history" if not self.coordinator.last_update_success else "edc_history"
        history_key = HISTORY_KEYS.get(self.entity_description.key)
        if history_key is not None:
            sse_id = self.coordinator.config_entry.data[CONF_SSE_ID]
            attributes.update(
                {
                    "daily_statistic_id": f"{DOMAIN}:{sse_id}_{history_key}_daily",
                    "hourly_statistic_id": f"{DOMAIN}:{sse_id}_{history_key}_hourly",
                }
            )
        return attributes or None


class EdcEanSensor(CoordinatorEntity[EdcSharingCoordinator], SensorEntity):
    """Diagnostic entity representing one EAN in the sharing group."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry: EdcConfigEntry, ean_info: EanInfo) -> None:
        super().__init__(entry.runtime_data.coordinator)
        self._ean_info = ean_info
        self._attr_unique_id = (
            f"{entry.data[CONF_SSE_ID]}_{ean_info.role}_ean_{ean_info.ean}"
        )
        self._attr_translation_key = f"{ean_info.role}_ean"
        self._attr_translation_placeholders = {"ean": ean_info.ean}
        self._attr_icon = (
            "mdi:transmission-tower-export"
            if ean_info.role == "sharing"
            else "mdi:transmission-tower-import"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(entry.data[CONF_SSE_ID]))},
            name=str(entry.data[CONF_SSE_NAME]),
            manufacturer="Elektroenergetické datové centrum, a. s.",
            model="Skupina sdílení elektřiny",
            configuration_url="https://portal.edc-cr.cz/sprava-dat/zobrazeni-dat",
        )

    @property
    def native_value(self) -> str:
        """Return the complete EAN without numeric conversion."""
        return self._ean_info.ean

    @property
    def available(self) -> bool:
        """EAN je uložená identita, nikoli živé měření či potvrzení členství.

        Neznepřístupnit známé ID pouze kvůli HTTP chybě. Diagnostika načtení
        zůstává oddělená; tento senzor netvrdí aktuální platnost alokace.
        """
        return bool(self._ean_info.ean)

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """Expose the stable role and optional user-facing EAN metadata."""
        attributes = {"role": self._ean_info.role}
        name = ean_name(self._ean_info.ean, self.coordinator.config_entry.options)
        if name != self._ean_info.ean:
            attributes["name"] = name
        if location := ean_location(
            self._ean_info.ean, self.coordinator.config_entry.options
        ):
            attributes["location"] = location
        if self._ean_info.role == "target" and self._ean_info.ean in energy_targets(
            self.coordinator.config_entry.options
        ):
            attributes["energy_revenue_statistic_id"] = energy_statistic_id(
                self.coordinator.config_entry.data[CONF_SSE_ID],
                (self._ean_info.ean,), "revenue",
            )
            attributes["energy_shared_statistic_id"] = energy_statistic_id(
                self.coordinator.config_entry.data[CONF_SSE_ID],
                (self._ean_info.ean,), "shared",
            )
        return attributes


class EdcTargetSensor(
    CoordinatorEntity[EdcSharingCoordinator], SensorEntity
):
    """Expose calculated values independently for one target EAN."""

    _attr_has_entity_name = True

    def __init__(
        self,
        entry: EdcConfigEntry,
        ean: str,
        description: TargetSensorDescription,
        group_device_id: str,
    ) -> None:
        super().__init__(entry.runtime_data.coordinator)
        self._ean = ean
        self.entity_description = description
        self._attr_unique_id = (
            f"{entry.data[CONF_SSE_ID]}_target_{ean}_{description.key}"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.data[CONF_SSE_ID]}_target_{ean}")},
            via_device_id=group_device_id,
            name=ean_name(ean, entry.options),
            manufacturer="Elektroenergetické datové centrum, a. s.",
            model="Cílové odběrné místo EDC",
            configuration_url="https://portal.edc-cr.cz/sprava-dat/zobrazeni-dat",
        )

    @property
    def _statistics(self) -> TargetSharingStatistics | None:
        if self.coordinator.data is None:
            return None
        return next(
            (
                item
                for item in self.coordinator.data.target_statistics
                if item.ean == self._ean
            ),
            None,
        )

    @property
    def native_value(self) -> Decimal | None:
        statistics = self._statistics
        if statistics is None:
            return None
        return self.entity_description.value_fn(statistics)

    @property
    def available(self) -> bool:
        return (
            self._statistics is not None and (
                self.entity_description.key == "electricity_sale_price"
                or self._statistics.latest_day is not None)
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        statistics = self._statistics
        if statistics is None:
            return None
        attributes = (
            self.entity_description.attributes_fn(statistics)
            if self.entity_description.attributes_fn is not None
            else {}
        )
        attributes["last_fetch_result"] = self.coordinator.last_attempt_result
        attributes["data_source"] = "retained_history" if not self.coordinator.last_update_success else "edc_history"
        if location := ean_location(self._ean, self.coordinator.config_entry.options):
            attributes["location"] = location
        metric = {
            "shared_latest_available_day": "shared",
            "consumption_latest_available_day": "consumption",
            "grid_purchase_latest_available_day": "grid",
            "sharing_coverage_latest_available_day": "coverage",
        }.get(self.entity_description.key)
        if metric:
            attributes["hourly_statistic_id"] = target_hourly_statistic_id(
                self.coordinator.config_entry.data[CONF_SSE_ID], self._ean, metric
            )
        return attributes or None


def _history_backfill_progress(coordinator: EdcSharingCoordinator) -> int:
    """Procenta znamenají prohledaný rozsah; úplnost určují stav a mezery."""
    if coordinator.history_backfill_status in {"completed", "completed_with_gaps"}:
        return 100
    total = coordinator.history_backfill_total_chunks
    if not total:
        return 0
    return round(coordinator.history_backfill_processed_chunks / total * 100)


def _history_backfill_attributes(
    coordinator: EdcSharingCoordinator,
) -> dict[str, Any]:
    """Sdílet prohledaný rozsah i neověřené mezery bez naměřených hodnot."""
    return {
        "history_backfill_status": coordinator.history_backfill_status,
        "history_backfill_progress": _history_backfill_progress(coordinator),
        "history_backfill_processed_chunks": (
            coordinator.history_backfill_processed_chunks
        ),
        "history_backfill_total_chunks": coordinator.history_backfill_total_chunks,
        "history_backfill_search_from": (
            coordinator.history_backfill_scan_start.isoformat()
            if coordinator.history_backfill_scan_start is not None
            else None
        ),
        "history_backfill_scanned_to": (
            coordinator.history_backfill_cursor.isoformat()
            if coordinator.history_backfill_cursor is not None
            else None
        ),
        "history_earliest_data": coordinator.history_earliest_date.isoformat()
        if coordinator.history_earliest_date is not None
        else None,
        "history_backfill_imported_days": coordinator.history_backfill_imported_days,
        "history_backfill_imported_hours": (
            coordinator.history_backfill_imported_hours
        ),
        "history_backfill_started": (
            coordinator.history_backfill_started_at.isoformat()
            if coordinator.history_backfill_started_at is not None
            else None
        ),
        "history_backfill_completed": (
            coordinator.history_backfill_completed_at.isoformat()
            if coordinator.history_backfill_completed_at is not None
            else None
        ),
        "history_backfill_error": coordinator.history_backfill_error,
        "history_backfill_pending_ranges": coordinator.history_backfill_pending_ranges,
        "history_backfill_pending_days": sum(
            (date.fromisoformat(item["end"]) - date.fromisoformat(item["start"])).days
            for item in coordinator.history_backfill_pending_ranges
        ),
    }


class EdcUpdateAttemptSensor(
    CoordinatorEntity[EdcSharingCoordinator], SensorEntity
):
    """Show when EDC data were last requested and when retry is expected."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_translation_key = "last_update_attempt"

    def __init__(self, entry: EdcConfigEntry) -> None:
        super().__init__(entry.runtime_data.coordinator)
        self._attr_unique_id = f"{entry.data[CONF_SSE_ID]}_last_update_attempt"
        self._attr_icon = "mdi:cloud-clock-outline"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(entry.data[CONF_SSE_ID]))},
            name=str(entry.data[CONF_SSE_NAME]),
            manufacturer="Elektroenergetické datové centrum, a. s.",
            model="Skupina sdílení elektřiny",
            configuration_url="https://portal.edc-cr.cz/sprava-dat/zobrazeni-dat",
        )

    @property
    def native_value(self) -> datetime | None:
        """Return the timestamp of the most recent attempt."""
        return self.coordinator.last_attempt_at

    @property
    def available(self) -> bool:
        """Keep diagnostics visible after a failed coordinator update."""
        return self.coordinator.last_attempt_at is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Zpřístupnit původní příčinu i při startu pouze s uchovanou cache.

        Aktuální čekání nesmí zastřít původní HTTP status/fázi. Ochranný
        whitelist neobsahuje EANy, hesla ani vzdálené volné zprávy; historické
        diagnostické atributy zůstávají zachované. Časy jsou aware ISO.
        """
        state = getattr(self.coordinator.api, "account_state", None)
        return {
            "original_failure": state.diagnostic_failure() if state is not None else None,
            "cached_startup": getattr(self.coordinator, "cached_startup", False),
            "result": self.coordinator.last_attempt_result,
            "last_success": self.coordinator.last_success_at.isoformat()
            if self.coordinator.last_success_at is not None
            else None,
            "next_attempt": self.coordinator.next_attempt_at.isoformat()
            if self.coordinator.next_attempt_at is not None
            else None,
            "error": self.coordinator.last_attempt_error,
            "data_quality": self.coordinator.data_quality,
            "http_status": getattr(self.coordinator.api, "last_status", None),
            "failure_category": getattr(self.coordinator.api, "last_failure_category", None),
            **_history_backfill_attributes(self.coordinator),
        }


class EdcHistoryBackfillStatusSensor(
    CoordinatorEntity[EdcSharingCoordinator], SensorEntity
):
    """Expose whether the one-year EDC history download is still running."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_translation_key = "history_backfill_status"
    _attr_options: ClassVar[list[str]] = [
        "not_started", "running", "paused", "failed", "completed", "completed_with_gaps",
    ]

    def __init__(self, entry: EdcConfigEntry) -> None:
        super().__init__(entry.runtime_data.coordinator)
        self._attr_unique_id = f"{entry.data[CONF_SSE_ID]}_history_backfill_status"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(entry.data[CONF_SSE_ID]))},
            name=str(entry.data[CONF_SSE_NAME]),
            manufacturer="Elektroenergetické datové centrum, a. s.",
            model="Skupina sdílení elektřiny",
            configuration_url="https://portal.edc-cr.cz/sprava-dat/zobrazeni-dat",
        )

    @property
    def native_value(self) -> str:
        """Return a translatable machine-readable status."""
        return self.coordinator.history_backfill_status

    @property
    def available(self) -> bool:
        """Keep persisted backfill diagnostics visible during API errors."""
        return True

    @property
    def icon(self) -> str:
        """Show the current download outcome at a glance."""
        return {
            "running": "mdi:database-sync",
            "paused": "mdi:database-clock-outline",
            "failed": "mdi:database-alert-outline",
            "completed": "mdi:database-check-outline",
            "completed_with_gaps": "mdi:database-alert-outline",
        }.get(self.coordinator.history_backfill_status, "mdi:database-outline")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Zpřístupnit prohledání, neověřené rozsahy, počítadla a chyby."""
        return _history_backfill_attributes(self.coordinator)


class EdcHistoryEarliestDateSensor(
    CoordinatorEntity[EdcSharingCoordinator], SensorEntity
):
    """Expose the oldest date actually returned by EDC."""

    _attr_device_class = SensorDeviceClass.DATE
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_translation_key = "history_earliest_date"
    _attr_icon = "mdi:calendar-start"

    def __init__(self, entry: EdcConfigEntry) -> None:
        super().__init__(entry.runtime_data.coordinator)
        self._attr_unique_id = f"{entry.data[CONF_SSE_ID]}_history_earliest_date"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(entry.data[CONF_SSE_ID]))},
            name=str(entry.data[CONF_SSE_NAME]),
            manufacturer="Elektroenergetické datové centrum, a. s.",
            model="Skupina sdílení elektřiny",
            configuration_url="https://portal.edc-cr.cz/sprava-dat/zobrazeni-dat",
        )

    @property
    def native_value(self) -> date | None:
        """Return the oldest date found while scanning EDC."""
        return self.coordinator.history_earliest_date

    @property
    def available(self) -> bool:
        """Keep the entity visible before the first history scan finishes."""
        return True

    @property
    def extra_state_attributes(self) -> dict[str, str | int | None]:
        """Expose scan status so the date cannot be mistaken for a final limit."""
        attributes = _history_backfill_attributes(self.coordinator)
        selected = energy_targets(self.coordinator.config_entry.options)
        if selected:
            for metric in ("revenue", "shared"):
                attributes[f"energy_{metric}_statistic_id"] = energy_statistic_id(
                    self.coordinator.config_entry.data[CONF_SSE_ID], selected, metric
                )
        return attributes
