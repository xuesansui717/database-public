from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import sync_feishu_design_shipping_info as module  # noqa: E402
from sync_feishu_design_shipping_info import (  # noqa: E402
    CellResolution,
    ChannelCandidate,
    ChannelInfo,
    Shipment,
    ShipmentChoice,
    WestFbaCandidate,
    build_fba_managed_values,
    build_managed_values,
    build_patch,
    channel_for_shipment,
    classify_channel,
    classify_unmatched_reason,
    fetch_west_fba_candidates,
    format_unmatched_message,
    load_unmatched_state,
    notify_unmatched_if_changed,
    save_unmatched_state,
    is_west_postal_code,
    keep_specific_existing_method,
    list_view_rows,
    normalize_text,
    normalize_text_cell,
    preserve_existing_values,
    select_earliest,
    select_earliest_arrival,
    select_forwarder_channel,
    select_west_fba,
    transit_days,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


class FakeResult:
    def __init__(self, rows: list[tuple]) -> None:
        self.rows = rows

    def fetchall(self) -> list[tuple]:
        return self.rows


class FakeConnection:
    def __init__(
        self,
        sku_rows: list[tuple] = (),
        style_rows: list[tuple] = (),
        digit_rows: list[tuple] = (),
        id_rows: list[tuple] = (),
    ) -> None:
        self.sku_rows = list(sku_rows)
        self.style_rows = list(style_rows)
        self.digit_rows = list(digit_rows)
        self.id_rows = list(id_rows)

    def execute(self, sql: str, params=None) -> FakeResult:
        if "business_sku" in sql:
            return FakeResult(self.sku_rows)
        if "regexp_replace" in sql:
            return FakeResult(self.digit_rows)
        if "upper(style_code) = ANY" in sql:
            return FakeResult(self.style_rows)
        if "style_code = ANY" in sql:
            return FakeResult(self.id_rows)
        raise AssertionError(f"unexpected SQL: {sql}")


def shipment(
    style_id: int,
    day: int,
    channel: str | None = "海运",
    shipment_id: int = 1,
    remark: str | None = None,
) -> Shipment:
    return Shipment(
        style_id=style_id,
        shipment_sn=f"SP{day}",
        shipment_time=datetime(2026, 9, day, 10, 0, tzinfo=SHANGHAI),
        update_time=datetime(2026, 9, day, 12, 0, tzinfo=SHANGHAI),
        inbound_shipment_id=shipment_id,
        logistics_channel_name=channel,
        remark=remark,
    )


def west_candidate(
    *,
    style_id: int = 11,
    inbound_id: int = 1,
    day: int | None = 1,
    update_day: int | None = None,
    fba_id: int = 100,
    number: str = "FBA100",
    postal: str | None = "90001",
) -> WestFbaCandidate:
    return WestFbaCandidate(
        style_id=style_id,
        inbound_shipment_id=inbound_id,
        shipment_time=(
            datetime(2026, 9, day, 10, 0, tzinfo=SHANGHAI)
            if day is not None
            else None
        ),
        update_time=(
            datetime(2026, 9, update_day or day or 1, 12, 0, tzinfo=SHANGHAI)
            if (update_day is not None or day is not None)
            else None
        ),
        fba_shipment_id=fba_id,
        shipment_number=number,
        postal_code=postal,
    )


def fba_availability(
    *,
    style_id: int = 11,
    fba_count: int = 0,
    shipped_count: int = 0,
    shipped_postal_count: int = 0,
    shipped_west_count: int = 0,
    shipped_west_number_count: int = 0,
    postals: tuple[str, ...] = (),
    statuses: tuple[str, ...] = (),
) -> module.FbaAvailability:
    return module.FbaAvailability(
        style_id=style_id,
        fba_count=fba_count,
        shipped_count=shipped_count,
        shipped_postal_count=shipped_postal_count,
        shipped_west_count=shipped_west_count,
        shipped_west_number_count=shipped_west_number_count,
        postals=postals,
        statuses=statuses,
    )


class TextTest(unittest.TestCase):
    def test_nfkc_and_uppercase(self) -> None:
        self.assertEqual(normalize_text("ｈｚ５０２０－蓝色"), "HZ5020-蓝色")

    def test_nested_cell_text(self) -> None:
        self.assertEqual(normalize_text([{"text": "HZ8001"}]), "HZ8001")


class ResolveStylesTest(unittest.TestCase):
    def test_new_style_format_with_embedded_letter(self) -> None:
        connection = FakeConnection(
            style_rows=[("HS0045S27", "HS0045S27")],
            id_rows=[("HS0045S27", 45)],
        )
        result = module.resolve_styles(connection, ["HS0045S27"])
        self.assertEqual(result["HS0045S27"].styles, {45})

    def test_annotated_style(self) -> None:
        connection = FakeConnection(
            style_rows=[("HZ8001", "HZ8001")], id_rows=[("HZ8001", 11)]
        )
        result = module.resolve_styles(connection, ["HZ8001新加色主图"])
        self.assertEqual(result["HZ8001新加色主图"].styles, {11})

    def test_unique_digit_suffix(self) -> None:
        connection = FakeConnection(
            digit_rows=[("HZ5078",)], id_rows=[("HZ5078", 78)]
        )
        result = module.resolve_styles(connection, ["5078"])
        self.assertEqual(result["5078"].styles, {78})

    def test_ambiguous_digit_suffix_is_skipped(self) -> None:
        connection = FakeConnection(digit_rows=[("HZ8001",), ("BL8001",)])
        result = module.resolve_styles(connection, ["8001"])
        self.assertEqual(result["8001"].styles, set())
        self.assertEqual(result["8001"].ambiguous_digits, ["8001"])

    def test_multi_sku_cell_keeps_all_styles(self) -> None:
        connection = FakeConnection(
            style_rows=[("HZ5080", "HZ5080"), ("HZ8003", "HZ8003")],
            id_rows=[("HZ5080", 80), ("HZ8003", 3)],
        )
        cell = "[HZ5080-BlueHeart](https://x) HZ5080-PinkBow HZ8003"
        result = module.resolve_styles(connection, [cell])
        self.assertEqual(result[cell].styles, {80, 3})

    def test_markdown_link_does_not_become_raw_sql_regex(self) -> None:
        class MarkdownConnection(FakeConnection):
            def execute(self, sql: str, params=None) -> FakeResult:
                if "unnest" in sql:
                    self.assert_no_regex(sql, params)
                    return FakeResult([])
                return super().execute(sql, params)

            @staticmethod
            def assert_no_regex(sql: str, params) -> None:
                if " ~ " in sql:
                    raise AssertionError("prefix lookup must not use a raw regex")
                prefixes = params[0]
                if any("[" in prefix or "HTTP" in prefix for prefix in prefixes):
                    raise AssertionError(f"unsafe prefix candidates: {prefixes}")

        cell = (
            "[HZ5020-LightBlue-120-FBA]"
            "(https://sellercentral.amazon.com/skucentral?mSku=HZ5020-LightBlue-120-FBA)"
        )
        result = module.resolve_styles(MarkdownConnection(), [cell])
        self.assertEqual(result[cell].styles, set())

    def test_full_sku_resolves_via_business_sku(self) -> None:
        connection = FakeConnection(
            sku_rows=[("HZ5020-LIGHTBLUE-120", "HZ5020")],
            id_rows=[("HZ5020", 20)],
        )
        result = module.resolve_styles(
            connection, ["HZ5020-LightBlue-120-FBA"]
        )
        self.assertEqual(result["HZ5020-LightBlue-120-FBA"].styles, {20})

    def test_digits_inside_sku_are_not_treated_as_style(self) -> None:
        connection = FakeConnection(
            sku_rows=[("HZ5020-LIGHTBLUE-120", "HZ5020")],
            id_rows=[("HZ5020", 20)],
        )
        result = module.resolve_styles(
            connection, ["HZ5020-LightBlue-120-FBA"]
        )
        self.assertNotIn("120", result["HZ5020-LightBlue-120-FBA"].ambiguous_digits)

    def test_sku_prefix_maps_to_different_style(self) -> None:
        class PrefixConnection(FakeConnection):
            def execute(self, sql: str, params=None) -> FakeResult:
                if "unnest" in sql:
                    return FakeResult([("HZ0152S27-01-10Y", "SE0029S27")])
                return super().execute(sql, params)

        connection = PrefixConnection(id_rows=[("SE0029S27", 29)])
        result = module.resolve_styles(connection, ["HZ0152S27"])
        self.assertEqual(result["HZ0152S27"].styles, {29})

    def test_ambiguous_sku_prefix_is_skipped(self) -> None:
        class AmbiguousConnection(FakeConnection):
            def execute(self, sql: str, params=None) -> FakeResult:
                if "unnest" in sql:
                    return FakeResult([
                        ("HZ0086S27-01-8Y", "HZ0016S27"),
                        ("HZ0086S27-01-10Y", "SE0033S27"),
                    ])
                return super().execute(sql, params)

        connection = AmbiguousConnection()
        result = module.resolve_styles(connection, ["HZ0086S27"])
        self.assertEqual(result["HZ0086S27"].styles, set())
        self.assertEqual(result["HZ0086S27"].ambiguous_prefix, ["HZ0086S27"])


class TransitTest(unittest.TestCase):
    def test_transit_days(self) -> None:
        self.assertEqual(transit_days("海运"), 30)
        self.assertEqual(transit_days("海运-快船"), 25)
        self.assertEqual(transit_days("海运-慢船"), 35)
        self.assertEqual(transit_days("空运"), 10)
        self.assertEqual(transit_days("快递"), 10)
        self.assertEqual(transit_days("ＡＷＤ"), 30)
        self.assertEqual(transit_days("铁路"), 35)
        self.assertEqual(transit_days("AGL-45天"), 10)
        self.assertIsNone(transit_days("拖车"))
        self.assertIsNone(transit_days(None))

    def test_empty_channel_only_writes_shipped_at(self) -> None:
        values = build_managed_values(shipment(1, 10, channel=None))
        self.assertEqual(values, {module.FIELD_SHIPPED_AT: "2026-09-10 10:00:00"})

    def test_known_channel_adds_natural_days(self) -> None:
        values = build_managed_values(shipment(1, 10, channel="海运"))
        self.assertEqual(values[module.FIELD_ARRIVAL], "2026-10-10 10:00:00")

    def test_slow_boat_adds_35_days(self) -> None:
        values = build_managed_values(shipment(1, 10, channel="海运-慢船"))
        self.assertEqual(values[module.FIELD_ARRIVAL], "2026-10-15 10:00:00")

    def test_unknown_channel_has_no_arrival(self) -> None:
        values = build_managed_values(shipment(1, 10, channel="拖车"))
        self.assertEqual(values[module.FIELD_METHOD], "拖车")
        self.assertNotIn(module.FIELD_ARRIVAL, values)

    def test_missing_shipment_time_has_no_dates(self) -> None:
        values = build_managed_values(
            Shipment(1, "SP1", None, None, 1, "空运")
        )
        self.assertEqual(values, {module.FIELD_METHOD: "空运"})


class ClassifyChannelTest(unittest.TestCase):
    def test_fast_boat_with_express_delivery(self) -> None:
        info = classify_channel("美国海运FBA美森限时达快递派专线")
        self.assertEqual(info.method, "海运-快船")
        self.assertEqual(info.delivery, "快递")
        self.assertEqual(info.transit_days, 25)

    def test_slow_boat_with_truck_delivery(self) -> None:
        info = classify_channel("普船快提FBA卡派")
        self.assertEqual(info.method, "海运-慢船")
        self.assertEqual(info.delivery, "卡派")
        self.assertEqual(info.transit_days, 35)

    def test_pure_express(self) -> None:
        info = classify_channel("大陆UPS")
        self.assertEqual(info.method, "快递")
        self.assertEqual(info.delivery, "快递")
        self.assertEqual(info.transit_days, 10)

    def test_rail_with_express_delivery(self) -> None:
        info = classify_channel("英国铁路FBA递延快递到门专线")
        self.assertEqual(info.method, "铁路")
        self.assertEqual(info.delivery, "快递")
        self.assertEqual(info.transit_days, 35)

    def test_hai_pai_is_express_delivery(self) -> None:
        info = classify_channel("美国-美森限时达海派")
        self.assertEqual(info.method, "海运-快船")
        self.assertEqual(info.delivery, "快递")

    def test_direct_delivery(self) -> None:
        info = classify_channel("美国-普船整柜直送")
        self.assertEqual(info.method, "海运-慢船")
        self.assertEqual(info.delivery, "直送")

    def test_unknown_channel_kept_without_transit(self) -> None:
        info = classify_channel("拖车")
        self.assertEqual(info.method, "拖车")
        self.assertIsNone(info.transit_days)
        self.assertIsNone(classify_channel(None))

    def test_agl_is_its_own_method(self) -> None:
        info = classify_channel("ZQ-MJT-...-2026.10.8AGL-45天")
        self.assertEqual(info.method, "AGL")
        self.assertEqual(info.transit_days, 10)

    def test_agl_word_boundary_does_not_match_other_words(self) -> None:
        info = classify_channel("TAGLINE")
        self.assertEqual(info.method, "TAGLINE")
        self.assertIsNone(info.transit_days)


class SelectForwarderChannelTest(unittest.TestCase):
    def test_earliest_arrival_beats_majority(self) -> None:
        fast = ChannelCandidate(
            ChannelInfo("海运-快船", "快递", 25, "美森", "forwarder"), 1, "美森"
        )
        slow = ChannelCandidate(
            ChannelInfo("海运-慢船", "卡派", 35, "普船", "forwarder"), 4, "普船"
        )
        chosen = select_forwarder_channel(
            [slow, fast], datetime(2026, 9, 10, tzinfo=SHANGHAI)
        )
        self.assertEqual(chosen.method, "海运-快船")

    def test_tie_prefers_more_fba_shipments(self) -> None:
        many = ChannelCandidate(
            ChannelInfo("海运-慢船", "卡派", 35, "普船A", "forwarder"), 3, "普船A"
        )
        few = ChannelCandidate(
            ChannelInfo("海运-慢船", "卡派", 35, "普船B", "forwarder"), 1, "普船B"
        )
        chosen = select_forwarder_channel(
            [few, many], datetime(2026, 9, 10, tzinfo=SHANGHAI)
        )
        self.assertEqual(chosen.raw, "普船A")


class ChannelForShipmentTest(unittest.TestCase):
    def _candidate(self, raw: str, count: int = 1) -> ChannelCandidate:
        return ChannelCandidate(classify_channel(raw, source="forwarder"), count, raw)

    def test_empty_inbound_uses_forwarder(self) -> None:
        chosen = channel_for_shipment(
            shipment(1, 10, channel=None), [self._candidate("普船快提FBA卡派")]
        )
        self.assertEqual(chosen.method, "海运-慢船")
        self.assertEqual(chosen.delivery, "卡派")
        self.assertEqual(chosen.source, "forwarder")

    def test_sea_inbound_is_refined_by_forwarder(self) -> None:
        chosen = channel_for_shipment(
            shipment(1, 10, channel="海运"),
            [self._candidate("美国海运FBA美森限时达快递派专线")],
        )
        self.assertEqual(chosen.method, "海运-快船")

    def test_awd_inbound_keeps_awd_but_takes_delivery(self) -> None:
        chosen = channel_for_shipment(
            shipment(1, 10, channel="AWD"), [self._candidate("普船快提FBA卡派")]
        )
        self.assertEqual(chosen.method, "AWD")
        self.assertEqual(chosen.delivery, "卡派")
        self.assertEqual(chosen.source, "inbound")

    def test_air_inbound_takes_express_delivery(self) -> None:
        chosen = channel_for_shipment(
            shipment(1, 10, channel="空运"), [self._candidate("大陆UPS")]
        )
        self.assertEqual(chosen.method, "空运")
        self.assertEqual(chosen.delivery, "快递")

    def test_sea_inbound_without_forwarder_stays_sea(self) -> None:
        chosen = channel_for_shipment(shipment(1, 10, channel="海运"), [])
        self.assertEqual(chosen.method, "海运")
        self.assertIsNone(chosen.delivery)

    def _hint(self, raw: str, source: str = "remark", count: int = 1) -> ChannelCandidate:
        return ChannelCandidate(classify_channel(raw, source=source), count, raw)

    def test_empty_inbound_uses_remark_hint(self) -> None:
        chosen = channel_for_shipment(
            shipment(1, 10, channel=None, remark="1019-HZ0027-慢船分仓"),
            [],
            [self._hint("1019-HZ0027-慢船分仓")],
        )
        self.assertEqual(chosen.method, "海运-慢船")
        self.assertEqual(chosen.source, "remark")

    def test_empty_inbound_uses_fba_name_hint(self) -> None:
        name = "10.21-1 美森 2箱 EQ0019S27 MDW2"
        chosen = channel_for_shipment(
            shipment(1, 10, channel=None), [],
            [self._hint(name, source="fba_name")],
        )
        self.assertEqual(chosen.method, "海运-快船")
        self.assertEqual(chosen.source, "fba_name")

    def test_generic_sea_is_refined_by_remark_hint(self) -> None:
        chosen = channel_for_shipment(
            shipment(1, 10, channel="海运", remark="2026.10.8快船"),
            [],
            [self._hint("2026.10.8快船")],
        )
        self.assertEqual(chosen.method, "海运-快船")

    def test_agl_remark_uses_default_ten_days(self) -> None:
        remark = "10.13-3号店-AGL-40-45天"
        chosen = channel_for_shipment(
            shipment(1, 10, channel=None, remark=remark), [],
            [self._hint(remark)],
        )
        self.assertEqual(chosen.method, "AGL")
        self.assertEqual(chosen.transit_days, 10)

    def test_forwarder_wins_over_hint(self) -> None:
        chosen = channel_for_shipment(
            shipment(1, 10, channel=None, remark="慢船"),
            [self._candidate("美国海运FBA美森限时达快递派专线")],
            [self._hint("慢船")],
        )
        self.assertEqual(chosen.method, "海运-快船")
        self.assertEqual(chosen.source, "forwarder")

    def test_specific_inbound_wins_over_hint(self) -> None:
        chosen = channel_for_shipment(
            shipment(1, 10, channel="海运-慢船", remark="美森快船"),
            [], [self._hint("美森快船")],
        )
        self.assertEqual(chosen.method, "海运-慢船")


class KeepSpecificExistingMethodTest(unittest.TestCase):
    def _existing(self, method: str, shipped_at: str = "2026-09-10 10:00:00",
                  delivery: str | None = None) -> dict:
        return {
            module.FIELD_SHIPPED_AT: shipped_at,
            module.FIELD_METHOD: method,
            module.FIELD_DELIVERY: delivery,
            module.FIELD_ARRIVAL: "2026-10-10 10:00:00",
        }

    def test_keeps_manual_fast_boat_for_same_shipment(self) -> None:
        channel = channel_for_shipment(shipment(1, 10, channel="海运"), [])
        kept = keep_specific_existing_method(
            shipment(1, 10, channel="海运"), channel,
            self._existing("海运-快船", delivery="卡派"),
        )
        self.assertEqual(kept.method, "海运-快船")
        self.assertEqual(kept.delivery, "卡派")
        self.assertEqual(kept.transit_days, 25)
        self.assertEqual(kept.source, "existing")

    def test_falls_back_to_inbound_delivery_when_base_empty(self) -> None:
        channel = channel_for_shipment(shipment(1, 10, channel="海运卡派"), [])
        kept = keep_specific_existing_method(
            shipment(1, 10, channel="海运卡派"), channel,
            self._existing("海运-快船"),
        )
        self.assertEqual(kept.method, "海运-快船")
        self.assertEqual(kept.delivery, "卡派")

    def test_does_not_keep_when_shipment_changed(self) -> None:
        channel = channel_for_shipment(shipment(1, 11, channel="海运"), [])
        kept = keep_specific_existing_method(
            shipment(1, 11, channel="海运"), channel,
            self._existing("海运-快船"),
        )
        self.assertEqual(kept.method, "海运")

    def test_keeps_manual_fast_boat_against_conflicting_hint(self) -> None:
        item = shipment(1, 10, channel=None, remark="1019-HZ0027-慢船分仓")
        hint = ChannelCandidate(
            classify_channel(item.remark, source="remark"), 0, item.remark
        )
        channel = channel_for_shipment(item, [], [hint])
        kept = keep_specific_existing_method(
            item, channel, self._existing("海运-快船", delivery="卡派"),
        )
        self.assertEqual(kept.method, "海运-快船")
        self.assertEqual(kept.delivery, "卡派")
        self.assertEqual(kept.transit_days, 25)
        self.assertEqual(kept.source, "existing")

    def test_does_not_keep_generic_or_forwarder_channel(self) -> None:
        channel = channel_for_shipment(shipment(1, 10, channel="海运"), [])
        kept = keep_specific_existing_method(
            shipment(1, 10, channel="海运"), channel,
            self._existing("海运"),
        )
        self.assertEqual(kept.method, "海运")

        forwarder_channel = ChannelInfo("海运", None, 30, "美国海运", "forwarder")
        kept = keep_specific_existing_method(
            shipment(1, 10, channel="海运"), forwarder_channel,
            self._existing("海运-快船"),
        )
        self.assertIs(kept, forwarder_channel)


class ShipmentQueryTest(unittest.TestCase):
    def test_uses_full_item_detail_and_shipped_status(self) -> None:
        connection = MagicMock()
        connection.execute.return_value.fetchall.return_value = []
        module.fetch_shipments(connection, {1})
        sql = connection.execute.call_args.args[0]
        self.assertIn("fi.is_current", sql)
        self.assertIn("i.shipment_status = '1'", sql)
        self.assertIn("b.fba_shipment_id = f.fba_shipment_id", sql)
        self.assertNotIn("b.sku", sql)
        self.assertNotIn("b.msku", sql)
        self.assertIn("DISTINCT ON (ps.product_style_id, i.inbound_shipment_id)", sql)
        self.assertIn("shipment_time ASC NULLS LAST", sql)
        self.assertIn("i.remark", sql)
        self.assertNotIn("DESC", sql)


class FbaNameHintsTest(unittest.TestCase):
    def test_classifies_and_filters_names(self) -> None:
        connection = MagicMock()
        connection.execute.return_value.fetchall.return_value = [
            (11, 1, "10.21-1 美森 2箱 EQ0019S27 MDW2", 5),
            (11, 1, "FBA STA (10/14/2026 08:40)-IND9", 5),
            (11, 1, "1019-HZ0027-慢船分仓", 2),
        ]
        hints = module.fetch_fba_name_hints(connection, {11})
        self.assertEqual(
            [hint.info.method for hint in hints[(11, 1)]],
            ["海运-快船", "海运-慢船"],
        )
        sql = connection.execute.call_args.args[0]
        self.assertIn("f.shipment_name", sql)
        self.assertIn("count(DISTINCT f.fba_shipment_id)", sql)

    def test_remark_and_fba_name_hints_are_combined(self) -> None:
        item = shipment(11, 10, channel=None, shipment_id=2, remark="AGL-45天")
        name = "10.21-1 美森 2箱"
        name_hints = {
            (11, 2): [
                ChannelCandidate(
                    classify_channel(name, source="fba_name"), 3, name
                )
            ]
        }
        hints = module.build_shipment_hints(item, name_hints, {11})
        self.assertEqual(
            {(hint.info.method, hint.info.source) for hint in hints},
            {("AGL", "remark"), ("海运-快船", "fba_name")},
        )


class SelectEarliestTest(unittest.TestCase):
    def test_earliest_across_styles(self) -> None:
        chosen = select_earliest([shipment(1, 10), shipment(2, 15)])
        self.assertEqual(chosen.style_id, 1)

    def test_null_time_loses_to_known_time(self) -> None:
        unknown = Shipment(1, "SP1", None, None, 9, "海运")
        self.assertEqual(select_earliest([unknown, shipment(2, 1)]).style_id, 2)

    def test_tie_breaks_by_update_time_then_id(self) -> None:
        first = Shipment(
            1, "A", datetime(2026, 9, 1, tzinfo=SHANGHAI),
            datetime(2026, 9, 2, tzinfo=SHANGHAI), 1, "海运",
        )
        second = Shipment(
            2, "B", datetime(2026, 9, 1, tzinfo=SHANGHAI),
            datetime(2026, 9, 3, tzinfo=SHANGHAI), 2, "海运",
        )
        self.assertEqual(select_earliest([first, second]).style_id, 1)


class SelectEarliestArrivalTest(unittest.TestCase):
    def _choice(self, day: int, raw: str | None, shipment_id: int = 1) -> ShipmentChoice:
        item = shipment(1, day, channel=None, shipment_id=shipment_id)
        channel = classify_channel(raw, source="forwarder") if raw else None
        return ShipmentChoice(item, (), channel, module.shipment_eta(item, channel))

    def test_later_fast_boat_beats_earlier_slow_boat(self) -> None:
        slow = self._choice(5, "普船快提FBA卡派", 1)
        fast = self._choice(10, "美国海运FBA美森限时达快递派专线", 2)
        chosen = select_earliest_arrival([slow, fast])
        self.assertIs(chosen, fast)

    def test_known_arrival_beats_unknown(self) -> None:
        unknown = self._choice(1, None, 1)
        known = self._choice(10, "普船快提FBA卡派", 2)
        self.assertIs(select_earliest_arrival([unknown, known]), known)

    def test_all_unknown_falls_back_to_earliest_shipped(self) -> None:
        first = self._choice(1, None, 1)
        second = self._choice(5, None, 2)
        self.assertIs(select_earliest_arrival([second, first]), first)

    def test_later_express_overrides_earlier_agl(self) -> None:
        agl = self._choice(5, "AGL", 1)
        express = self._choice(10, "大陆UPS", 2)
        self.assertIs(select_earliest_arrival([agl, express]), express)

    def test_latest_express_wins_when_there_are_multiple(self) -> None:
        first = self._choice(5, "DHL", 1)
        latest = self._choice(10, "大陆UPS", 2)
        self.assertIs(select_earliest_arrival([latest, first]), latest)

    def test_only_later_express_can_override_existing_values(self) -> None:
        agl = self._choice(5, "AGL", 1)
        express = self._choice(10, "大陆UPS", 2)
        self.assertTrue(module.is_later_express_choice(express, [agl, express]))
        self.assertFalse(module.is_later_express_choice(express, [express]))
        self.assertFalse(module.is_later_express_choice(agl, [agl, express]))


class WestPostalCodeTest(unittest.TestCase):
    def test_accepts_west_and_central_postal_codes(self) -> None:
        for value in ("90001", " 80001 ", "70001-1234", 90001):
            with self.subTest(value=value):
                self.assertTrue(is_west_postal_code(value))

    def test_rejects_missing_and_non_west_values(self) -> None:
        for value in (None, "", "10001", "07001", "US 90001", "A90001"):
            with self.subTest(value=value):
                self.assertFalse(is_west_postal_code(value))


class WestFbaTextTest(unittest.TestCase):
    def test_normalize_text_cell_trims_and_uppercases(self) -> None:
        self.assertEqual(normalize_text_cell("  fba123 "), "FBA123")
        self.assertIsNone(normalize_text_cell(None))
        self.assertIsNone(normalize_text_cell("   "))

    def test_build_fba_managed_values_skips_empty_number(self) -> None:
        self.assertEqual(
            build_fba_managed_values(" fba123 "),
            {module.FIELD_FBA_WEST: "FBA123"},
        )
        self.assertEqual(build_fba_managed_values(None), {})
        self.assertEqual(build_fba_managed_values("  "), {})

    def test_fba_text_difference_is_not_collapsed_to_none(self) -> None:
        current = {module.FIELD_FBA_WEST: "FBA123"}
        managed = {module.FIELD_FBA_WEST: "FBA999"}
        self.assertEqual(
            build_patch(current, managed),
            {module.FIELD_FBA_WEST: "FBA999"},
        )

    def test_fba_text_same_after_normalization_is_unchanged(self) -> None:
        current = {module.FIELD_FBA_WEST: " fba123 "}
        managed = {module.FIELD_FBA_WEST: "FBA123"}
        self.assertEqual(build_patch(current, managed), {})

    def test_existing_manual_fba_is_never_overwritten(self) -> None:
        for existing in (
            "FBA-OLD",
            ["FBA-OLD"],
            [{"text": "FBA-OLD"}],
            "2026-10-01",
        ):
            with self.subTest(existing=existing):
                self.assertEqual(
                    preserve_existing_values(
                        {module.FIELD_FBA_WEST: "FBA-NEW"},
                        {module.FIELD_FBA_WEST: existing},
                    ),
                    {},
                )


class FakeWestConnection:
    def __init__(self, rows: list[tuple] = ()) -> None:
        self.rows = list(rows)
        self.calls: list[tuple[str, tuple]] = []

    def execute(self, sql: str, params: tuple) -> FakeResult:
        self.calls.append((sql, params))
        return FakeResult(self.rows)


class WestFbaQueryTest(unittest.TestCase):
    def test_skips_non_west_postal_codes_and_empty_postal_rows(self) -> None:
        rows = [
            (11, 1, None, None, 100, "FBA100", " 90001-1234 "),
            (11, 1, None, None, 101, "FBA101", "10001"),
            (12, 2, None, None, 102, "FBA102", None),
        ]
        connection = FakeWestConnection(rows)
        candidates = fetch_west_fba_candidates(connection, {11, 12})
        self.assertEqual(len(candidates[11]), 1)
        self.assertEqual(candidates[11][0].shipment_number, "FBA100")
        self.assertEqual(candidates[11][0].postal_code, "90001-1234")
        self.assertNotIn(12, candidates)

    def test_query_filters_shipped_and_west_postal_codes(self) -> None:
        connection = FakeWestConnection()
        fetch_west_fba_candidates(connection, {11})
        sql, params = connection.calls[0]
        self.assertIn("i.shipment_status = '1'", sql)
        self.assertIn("IN ('7', '8', '9')", sql)
        self.assertIn("ship_to_address->>'postal_code'", sql)
        self.assertEqual(params, ([11],))

    def test_empty_styles_skip_database(self) -> None:
        connection = FakeWestConnection()
        self.assertEqual(fetch_west_fba_candidates(connection, set()), {})
        self.assertEqual(connection.calls, [])


class SelectWestFbaTest(unittest.TestCase):
    def test_earliest_shipment_wins_over_larger_later_fba(self) -> None:
        early = west_candidate(
            inbound_id=1, day=1, fba_id=1, number="FBA100"
        )
        late = west_candidate(
            inbound_id=2, day=5, fba_id=2, number="FBA999"
        )
        self.assertIs(select_west_fba([late, early]), early)

    def test_largest_fba_number_wins_within_same_shipment(self) -> None:
        small = west_candidate(fba_id=1, number="FBA100")
        large = west_candidate(fba_id=2, number="FBA999")
        self.assertIs(select_west_fba([small, large]), large)

    def test_preferred_express_shipment_overrides_earliest_shipment(self) -> None:
        early = west_candidate(
            inbound_id=1, day=1, fba_id=1, number="FBA100"
        )
        express = west_candidate(
            inbound_id=2, day=5, fba_id=2, number="FBA999"
        )
        self.assertIs(
            select_west_fba([early, express], preferred_inbound_id=2),
            express,
        )

    def test_fba_number_uses_natural_numeric_order(self) -> None:
        short = west_candidate(fba_id=1, number="FBA999")
        long = west_candidate(fba_id=2, number="FBA1000")
        self.assertIs(select_west_fba([short, long]), long)

    def test_min_order_selects_smallest_fba_number(self) -> None:
        small = west_candidate(fba_id=1, number="FBA100")
        large = west_candidate(fba_id=2, number="FBA999")
        with patch.object(module, "FBA_NUMBER_ORDER", "min"):
            self.assertIs(select_west_fba([small, large]), small)

    def test_unknown_shipment_time_loses_to_known_time(self) -> None:
        unknown = west_candidate(
            inbound_id=1, day=None, fba_id=1, number="FBA999"
        )
        known = west_candidate(
            inbound_id=2, day=10, fba_id=2, number="FBA100"
        )
        self.assertIs(select_west_fba([unknown, known]), known)

    def test_earlier_update_time_breaks_same_day_tie(self) -> None:
        first = west_candidate(
            inbound_id=2, day=1, update_day=2, fba_id=1, number="FBA999"
        )
        second = west_candidate(
            inbound_id=1, day=1, update_day=3, fba_id=2, number="FBA100"
        )
        self.assertIs(select_west_fba([first, second]), first)

    def test_empty_fba_numbers_are_skipped(self) -> None:
        empty = west_candidate(
            inbound_id=1, day=1, fba_id=1, number="  "
        )
        valid = west_candidate(
            inbound_id=2, day=5, fba_id=2, number="FBA100"
        )
        self.assertIs(select_west_fba([empty, valid]), valid)
        self.assertIsNone(select_west_fba([empty]))

    def test_duplicate_fba_from_repeated_styles_is_deduped(self) -> None:
        first = west_candidate(
            style_id=11, inbound_id=1, fba_id=100, number="FBA100"
        )
        second = west_candidate(
            style_id=12, inbound_id=1, fba_id=100, number="FBA100"
        )
        self.assertIs(select_west_fba([first, second]), first)


class ClassifyUnmatchedReasonTest(unittest.TestCase):
    def test_blank_part(self) -> None:
        self.assertEqual(
            classify_unmatched_reason(None, part_text="  "),
            "料号为空",
        )

    def test_unresolved_part_wins_over_availability(self) -> None:
        self.assertEqual(
            classify_unmatched_reason(
                fba_availability(fba_count=2),
                part_text="HZ8001",
                resolution_failed=True,
            ),
            "料号无法解析到款号",
        )

    def test_no_fba_shipment(self) -> None:
        self.assertEqual(
            classify_unmatched_reason(
                fba_availability(), part_text="HZ8001"
            ),
            "无FBA货件",
        )
        self.assertEqual(
            classify_unmatched_reason(None, part_text="HZ8001"),
            "无FBA货件",
        )

    def test_unshipped_statuses_are_explained(self) -> None:
        self.assertEqual(
            classify_unmatched_reason(
                fba_availability(fba_count=2, statuses=("-1", "0")),
                part_text="HZ8001",
            ),
            "发货单未发货（状态：待配货、待发货）",
        )

    def test_unknown_status_is_kept_verbatim(self) -> None:
        self.assertEqual(
            classify_unmatched_reason(
                fba_availability(fba_count=1, statuses=("2",)),
                part_text="HZ8001",
            ),
            "发货单未发货（状态：2）",
        )

    def test_fba_without_inbound_shipment(self) -> None:
        self.assertEqual(
            classify_unmatched_reason(
                fba_availability(fba_count=1), part_text="HZ8001"
            ),
            "FBA货件未关联发货单",
        )

    def test_west_candidate_without_selection_is_anomaly(self) -> None:
        self.assertEqual(
            classify_unmatched_reason(
                fba_availability(
                    fba_count=1,
                    shipped_count=1,
                    shipped_postal_count=1,
                    shipped_west_count=1,
                    shipped_west_number_count=1,
                    postals=("90001",),
                    statuses=("1",),
                ),
                part_text="HZ8001",
            ),
            "有7/8/9候选但未选出FBA（数据异常）",
        )

    def test_west_candidate_with_empty_number(self) -> None:
        self.assertEqual(
            classify_unmatched_reason(
                fba_availability(
                    fba_count=1,
                    shipped_count=1,
                    shipped_postal_count=1,
                    shipped_west_count=1,
                    postals=("90001",),
                    statuses=("1",),
                ),
                part_text="HZ8001",
            ),
            "7/8/9候选FBA号为空",
        )

    def test_shipped_fba_without_postal(self) -> None:
        self.assertEqual(
            classify_unmatched_reason(
                fba_availability(
                    fba_count=1,
                    shipped_count=1,
                    statuses=("1",),
                ),
                part_text="HZ8001",
            ),
            "已发货FBA收货邮编缺失",
        )

    def test_non_west_postals_are_listed(self) -> None:
        self.assertEqual(
            classify_unmatched_reason(
                fba_availability(
                    fba_count=2,
                    shipped_count=2,
                    shipped_postal_count=2,
                    postals=("10001", "60601"),
                    statuses=("1",),
                ),
                part_text="HZ8001",
            ),
            "已发货FBA收货邮编无7/8/9（实际：10001、60601）",
        )

    def test_many_postals_are_truncated_with_count(self) -> None:
        postals = tuple(str(10000 + index) for index in range(10))
        reason = classify_unmatched_reason(
            fba_availability(
                fba_count=10,
                shipped_count=10,
                shipped_postal_count=10,
                postals=postals,
                statuses=("1",),
            ),
            part_text="HZ8001",
        )
        self.assertIn("等 10 个", reason)
        self.assertNotIn(postals[-1], reason)


class FormatUnmatchedMessageTest(unittest.TestCase):
    def test_groups_by_reason_and_sorts_styles(self) -> None:
        text = format_unmatched_message(
            {
                "HZ8002": "无FBA货件",
                "HZ8001": "无FBA货件",
                "HZ9001": "料号无法解析到款号",
            },
            generated_at=datetime(2026, 11, 3, 9, 0, tzinfo=SHANGHAI),
        )
        self.assertIn("2026-11-03 09:00", text)
        self.assertIn("共 3 条", text)
        self.assertIn("【无FBA货件】2 条", text)
        self.assertIn("【料号无法解析到款号】1 条", text)
        self.assertLess(text.index("HZ8001"), text.index("HZ8002"))
        self.assertIn("已有人工值的行不在清单内", text)

    def test_limit_reports_remaining_count(self) -> None:
        unmatched = {
            f"HZ{index:04d}": "无FBA货件" for index in range(105)
        }
        text = format_unmatched_message(unmatched, limit=100)
        self.assertIn("共 105 条", text)
        self.assertIn("另有 5 条未在消息中列出。", text)


class UnmatchedNotificationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.state_path = Path(self.tempdir.name) / "unmatched.json"
        env = patch.dict(
            os.environ,
            {module.UNMATCHED_STATE_PATH_ENV: str(self.state_path)},
        )
        env.start()
        self.addCleanup(env.stop)

    def test_first_nonempty_list_sends_and_saves(self) -> None:
        with patch.object(module, "send_unmatched_message") as send:
            sent = notify_unmatched_if_changed({"HZ8001": "无FBA货件"})
        self.assertTrue(sent)
        send.assert_called_once()
        self.assertIn("HZ8001", send.call_args.args[0])
        self.assertEqual(
            load_unmatched_state(), {"HZ8001": "无FBA货件"}
        )

    def test_unchanged_list_does_not_send(self) -> None:
        save_unmatched_state({"HZ8001": "无FBA货件"})
        with patch.object(module, "send_unmatched_message") as send:
            sent = notify_unmatched_if_changed({"HZ8001": "无FBA货件"})
        self.assertFalse(sent)
        send.assert_not_called()

    def test_changed_list_sends_again(self) -> None:
        save_unmatched_state({"HZ8001": "无FBA货件"})
        with patch.object(module, "send_unmatched_message") as send:
            sent = notify_unmatched_if_changed({
                "HZ8001": "无FBA货件",
                "HZ8002": "料号无法解析到款号",
            })
        self.assertTrue(sent)
        send.assert_called_once()
        self.assertEqual(len(load_unmatched_state()), 2)

    def test_cleared_list_sends_all_clear_once(self) -> None:
        save_unmatched_state({"HZ8001": "无FBA货件"})
        with patch.object(module, "send_unmatched_message") as send:
            sent = notify_unmatched_if_changed({})
        self.assertTrue(sent)
        self.assertIn("已全部匹配", send.call_args.args[0])
        self.assertEqual(load_unmatched_state(), {})

    def test_first_empty_run_does_not_send(self) -> None:
        with patch.object(module, "send_unmatched_message") as send:
            sent = notify_unmatched_if_changed({})
        self.assertFalse(sent)
        send.assert_not_called()
        self.assertFalse(self.state_path.exists())
        self.assertEqual(load_unmatched_state(), {})

    def test_send_failure_keeps_previous_state(self) -> None:
        save_unmatched_state({"HZ8001": "无FBA货件"})
        with patch.object(
            module,
            "send_unmatched_message",
            side_effect=RuntimeError("dm failed"),
        ):
            with self.assertRaises(RuntimeError):
                notify_unmatched_if_changed({
                    "HZ8001": "无FBA货件",
                    "HZ8002": "无FBA货件",
                })
        self.assertEqual(
            load_unmatched_state(), {"HZ8001": "无FBA货件"}
        )

    def test_message_is_sent_as_bot_with_idempotency_key(self) -> None:
        with patch.object(module, "_run_lark") as run:
            module.send_unmatched_message("hello")
        args, identity = run.call_args.args
        self.assertEqual(identity, "bot")
        self.assertEqual(args[:4], [
            "im", "+messages-send", "--user-id", module.ZHAO_OPEN_ID,
        ])
        self.assertIn("--idempotency-key", args)
        self.assertIn("hello", args)


class PatchTest(unittest.TestCase):
    def test_normalizes_iso_datetime(self) -> None:
        current = {
            module.FIELD_SHIPPED_AT: "2026-09-10T10:00:00.000+08:00",
        }
        managed = {module.FIELD_SHIPPED_AT: "2026-09-10 10:00:00"}
        self.assertEqual(build_patch(current, managed), {})

    def test_different_value_is_patched(self) -> None:
        managed = {
            module.FIELD_SHIPPED_AT: "2026-09-10 10:00:00",
            module.FIELD_METHOD: "海运",
        }
        self.assertEqual(build_patch({}, managed), managed)

    def test_empty_managed_values_never_clear_cells(self) -> None:
        self.assertEqual(build_patch({}, {}), {})


class PreserveExistingValuesTest(unittest.TestCase):
    def _managed(self) -> dict[str, str]:
        return {
            module.FIELD_SHIPPED_AT: "2026-09-10 10:00:00",
            module.FIELD_METHOD: "海运-快船",
            module.FIELD_DELIVERY: "卡派",
            module.FIELD_ARRIVAL: "2026-10-05 10:00:00",
        }

    def test_existing_method_fills_other_blanks(self) -> None:
        self.assertEqual(
            preserve_existing_values(
                self._managed(), {module.FIELD_METHOD: "海运-慢船"}
            ),
            {
                module.FIELD_SHIPPED_AT: "2026-09-10 10:00:00",
                module.FIELD_DELIVERY: "卡派",
                module.FIELD_ARRIVAL: "2026-10-05 10:00:00",
            },
        )

    def test_existing_method_without_time_fills_other_blanks(self) -> None:
        managed = self._managed()
        managed.pop(module.FIELD_SHIPPED_AT)
        self.assertEqual(
            preserve_existing_values(
                managed, {module.FIELD_METHOD: ["海运-慢船"]}
            ),
            {
                module.FIELD_DELIVERY: "卡派",
                module.FIELD_ARRIVAL: "2026-10-05 10:00:00",
            },
        )

    def test_existing_shipped_at_is_not_overwritten(self) -> None:
        self.assertEqual(
            preserve_existing_values(
                self._managed(),
                {module.FIELD_SHIPPED_AT: "2026-09-09 10:00:00"},
            ),
            {
                module.FIELD_METHOD: "海运-快船",
                module.FIELD_DELIVERY: "卡派",
                module.FIELD_ARRIVAL: "2026-10-05 10:00:00",
            },
        )

    def test_existing_method_and_time_fill_other_blanks(self) -> None:
        self.assertEqual(
            preserve_existing_values(
                self._managed(),
                {
                    module.FIELD_METHOD: "海运-慢船",
                    module.FIELD_SHIPPED_AT: "2026-09-09 10:00:00",
                },
            ),
            {
                module.FIELD_DELIVERY: "卡派",
                module.FIELD_ARRIVAL: "2026-10-05 10:00:00",
            },
        )

    def test_all_existing_values_write_nothing(self) -> None:
        self.assertEqual(
            preserve_existing_values(
                self._managed(),
                {
                    module.FIELD_SHIPPED_AT: "2026-09-09 10:00:00",
                    module.FIELD_METHOD: "海运-慢船",
                    module.FIELD_DELIVERY: "直送",
                    module.FIELD_ARRIVAL: "2026-09-20 10:00:00",
                },
            ),
            {},
        )

    def test_existing_delivery_and_arrival_are_not_overwritten(self) -> None:
        self.assertEqual(
            preserve_existing_values(
                self._managed(),
                {
                    module.FIELD_DELIVERY: "直送",
                    module.FIELD_ARRIVAL: "2026-09-20 10:00:00",
                },
            ),
            {
                module.FIELD_SHIPPED_AT: "2026-09-10 10:00:00",
                module.FIELD_METHOD: "海运-快船",
            },
        )

    def test_blank_existing_values_keep_all_managed_values(self) -> None:
        managed = self._managed()
        self.assertEqual(
            preserve_existing_values(
                managed, {module.FIELD_METHOD: "", module.FIELD_SHIPPED_AT: ""}
            ),
            managed,
        )
        self.assertEqual(
            preserve_existing_values(managed, {}),
            managed,
        )


class ValidateTargetSchemaTest(unittest.TestCase):
    def test_reads_required_fields_from_second_page(self) -> None:
        first_page = [
            {"id": f"dummy-{index}", "name": f"字段{index}", "type": "text"}
            for index in range(module.FIELD_PAGE_SIZE)
        ]
        required = [
            {
                "id": field_id,
                "name": name,
                "type": module.EXPECTED_FIELD_TYPES[field_id],
            }
            for field_id, name in module.FIELD_NAMES.items()
        ]
        pages = [
            {"data": {"fields": first_page, "total": len(first_page) + len(required)}},
            {"data": {"fields": required, "total": len(first_page) + len(required)}},
        ]

        with patch.object(module, "run_lark", side_effect=pages) as run:
            module.validate_target_schema()

        self.assertEqual(run.call_count, 2)
        first_args = run.call_args_list[0].args[0]
        second_args = run.call_args_list[1].args[0]
        self.assertEqual(
            first_args[first_args.index("--limit") + 1],
            str(module.FIELD_PAGE_SIZE),
        )
        self.assertEqual(second_args[second_args.index("--offset") + 1], "200")


class ListRowsTest(unittest.TestCase):
    def test_pagination_uses_actual_row_count(self) -> None:
        pages = [
            {
                "data": {
                    "data": [["A", None, None, None, None]],
                    "record_id_list": ["r1"],
                    "has_more": True,
                }
            },
            {
                "data": {
                    "data": [
                        ["B", None, "海运", "卡派", None],
                        ["C", None, None, None, None],
                    ],
                    "record_id_list": ["r2", "r3"],
                    "has_more": False,
                }
            },
        ]
        with patch.object(module, "run_lark", side_effect=pages) as run:
            rows = list_view_rows()
        self.assertEqual([record_id for record_id, _ in rows], ["r1", "r2", "r3"])
        second_args = run.call_args_list[1].args[0]
        self.assertEqual(second_args[second_args.index("--offset") + 1], "1")

    def test_empty_page_with_more_raises(self) -> None:
        page = {
            "data": {"data": [], "record_id_list": [], "has_more": True}
        }
        with patch.object(module, "run_lark", return_value=page):
            with self.assertRaises(RuntimeError):
                list_view_rows()


class SyncTest(unittest.TestCase):
    def _connection(self) -> MagicMock:
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.__exit__.return_value = False
        factory = MagicMock(return_value=connection)
        return factory

    def test_dry_run_does_not_write(self) -> None:
        factory = self._connection()
        rows = [("r1", {module.FIELD_PART: "HZ8001", module.FIELD_SHIPPED_AT: None,
                        module.FIELD_METHOD: None, module.FIELD_DELIVERY: None,
                        module.FIELD_ARRIVAL: None})]
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HZ8001": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments",
                          return_value={11: [shipment(11, 10)]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={}), \
             patch.object(module, "write_patch") as write:
            stats = module.sync(dry_run=True, connection_factory=factory)
        write.assert_not_called()
        self.assertEqual(stats.changed, 1)
        self.assertEqual(stats.written, 0)

    def test_writes_and_verifies(self) -> None:
        factory = self._connection()
        rows = [("r1", {module.FIELD_PART: "HZ8001", module.FIELD_SHIPPED_AT: None,
                        module.FIELD_METHOD: None, module.FIELD_DELIVERY: None,
                        module.FIELD_ARRIVAL: None})]
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HZ8001": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments",
                          return_value={11: [shipment(11, 10)]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates") as verify:
            stats = module.sync(connection_factory=factory)
        write.assert_called_once()
        verify.assert_called_once()
        self.assertEqual(stats.written, 1)
        self.assertEqual(stats.verified, 1)

    def test_empty_channel_does_not_patch_method(self) -> None:
        factory = self._connection()
        rows = [("r1", {module.FIELD_PART: "HZ8001", module.FIELD_SHIPPED_AT: None,
                        module.FIELD_METHOD: None, module.FIELD_DELIVERY: None,
                        module.FIELD_ARRIVAL: None})]
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HZ8001": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments",
                          return_value={11: [shipment(11, 10, channel=None)]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates"):
            module.sync(connection_factory=factory)
        patch_payload = write.call_args.args[1]
        self.assertEqual(set(patch_payload), {module.FIELD_SHIPPED_AT})

    def test_forwarder_channel_fills_method_delivery_and_arrival(self) -> None:
        factory = self._connection()
        rows = [("r1", {module.FIELD_PART: "HZ8001", module.FIELD_SHIPPED_AT: None,
                        module.FIELD_METHOD: None, module.FIELD_DELIVERY: None,
                        module.FIELD_ARRIVAL: None})]
        candidate = ChannelCandidate(
            classify_channel("普船快提FBA卡派", source="forwarder"),
            3,
            "普船快提FBA卡派",
        )
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HZ8001": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments",
                          return_value={11: [shipment(11, 10, channel=None)]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={(11, 1): [candidate]}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates"):
            module.sync(connection_factory=factory)
        patch_payload = write.call_args.args[1]
        self.assertEqual(patch_payload[module.FIELD_METHOD], "海运-慢船")
        self.assertEqual(patch_payload[module.FIELD_DELIVERY], "卡派")
        self.assertEqual(
            patch_payload[module.FIELD_ARRIVAL], "2026-10-15 10:00:00"
        )

    def test_anchors_managed_values_to_existing_fba_shipment(self) -> None:
        """已有人工「已发货件-美西」时，托管字段跟随该 FBA 所属发货单。

        背景：HS0162S27 人工填了 FBA19Y7YMC1H（16:20 那票），旧逻辑仍取
        预计到仓最早的 14:28 那票，导致同一行混用两票数据。
        """
        factory = self._connection()
        rows = [("r1", {
            module.FIELD_PART: "HS0162S27",
            module.FIELD_SHIPPED_AT: None,
            module.FIELD_METHOD: None,
            module.FIELD_DELIVERY: None,
            module.FIELD_ARRIVAL: None,
            module.FIELD_FBA_WEST: "FBA19Y7YMC1H",
        })]
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HS0162S27": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments", return_value={11: [
                 shipment(11, 5, channel="AGL", shipment_id=1),
                 shipment(11, 10, channel="AGL", shipment_id=2),
             ]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={"FBA19Y7YMC1H": 2}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates"):
            stats = module.sync(connection_factory=factory)
        payload = write.call_args.args[1]
        # 取 10 号那票（16:20），而不是预计到仓更早的 5 号那票
        self.assertEqual(payload[module.FIELD_SHIPPED_AT], "2026-09-10 10:00:00")
        self.assertEqual(payload[module.FIELD_ARRIVAL], "2026-09-20 10:00:00")
        self.assertEqual(stats.anchored_to_fba, 1)

    def test_anchor_is_ignored_when_fba_not_in_candidates(self) -> None:
        """FBA 号无法映射到本款已发货单时，退回原来的选票规则。"""
        factory = self._connection()
        rows = [("r1", {
            module.FIELD_PART: "HS0162S27",
            module.FIELD_SHIPPED_AT: None,
            module.FIELD_METHOD: None,
            module.FIELD_DELIVERY: None,
            module.FIELD_ARRIVAL: None,
            module.FIELD_FBA_WEST: "FBANOTMINE",
        })]
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HS0162S27": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments", return_value={11: [
                 shipment(11, 5, channel="AGL", shipment_id=1),
                 shipment(11, 10, channel="AGL", shipment_id=2),
             ]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={"FBANOTMINE": 999}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates"):
            stats = module.sync(connection_factory=factory)
        payload = write.call_args.args[1]
        self.assertEqual(payload[module.FIELD_SHIPPED_AT], "2026-09-05 10:00:00")
        self.assertEqual(stats.anchored_to_fba, 0)

    def test_base_identity_is_bot(self) -> None:
        """Base 读写固定用应用身份，避免个人登录态过期导致任务失败。"""
        self.assertEqual(module.BASE_IDENTITY, "bot")
        with patch.object(module, "_run_lark") as run:
            module.run_lark(["base", "+record-list"])
        self.assertEqual(run.call_args.args[1], "bot")

    def test_chooses_shipment_with_earliest_arrival(self) -> None:
        factory = self._connection()
        rows = [("r1", {module.FIELD_PART: "HZ8001", module.FIELD_SHIPPED_AT: None,
                        module.FIELD_METHOD: None, module.FIELD_DELIVERY: None,
                        module.FIELD_ARRIVAL: None})]
        slow = ChannelCandidate(
            classify_channel("普船快提FBA卡派", source="forwarder"),
            1, "普船快提FBA卡派",
        )
        fast = ChannelCandidate(
            classify_channel("美国海运FBA美森限时达快递派专线", source="forwarder"),
            1, "美国海运FBA美森限时达快递派专线",
        )
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HZ8001": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments", return_value={11: [
                 shipment(11, 5, channel=None, shipment_id=1),
                 shipment(11, 10, channel=None, shipment_id=2),
             ]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={(11, 1): [slow], (11, 2): [fast]}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates"):
            stats = module.sync(connection_factory=factory)
        patch_payload = write.call_args.args[1]
        self.assertEqual(patch_payload[module.FIELD_METHOD], "海运-快船")
        self.assertEqual(
            patch_payload[module.FIELD_ARRIVAL], "2026-10-05 10:00:00"
        )
        self.assertEqual(stats.multi_shipment, 1)
        self.assertEqual(stats.arrival_reordered, 1)

    def test_later_express_overwrites_existing_agl_as_one_shipment(self) -> None:
        factory = self._connection()
        rows = [("r1", {
            module.FIELD_PART: "HZ8001",
            module.FIELD_SHIPPED_AT: "2026-09-05 10:00:00",
            module.FIELD_METHOD: "AGL",
            module.FIELD_DELIVERY: None,
            module.FIELD_ARRIVAL: "2026-09-15 10:00:00",
        })]
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HZ8001": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments", return_value={11: [
                 shipment(11, 5, channel="AGL", shipment_id=1),
                 shipment(11, 10, channel="快递", shipment_id=2),
             ]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates"):
            module.sync(connection_factory=factory)
        patch_payload = write.call_args.args[1]
        self.assertEqual(patch_payload, {
            module.FIELD_SHIPPED_AT: "2026-09-10 10:00:00",
            module.FIELD_METHOD: "快递",
            module.FIELD_DELIVERY: "快递",
            module.FIELD_ARRIVAL: "2026-09-20 10:00:00",
        })

    def test_existing_manual_method_only_syncs_shipped_at(self) -> None:
        factory = self._connection()
        rows = [("r1", {
            module.FIELD_PART: "HZ8001",
            module.FIELD_SHIPPED_AT: None,
            module.FIELD_METHOD: "海运-快船",
            module.FIELD_DELIVERY: "卡派",
            module.FIELD_ARRIVAL: "2026-10-10 10:00:00",
        })]
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HZ8001": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments",
                          return_value={11: [shipment(11, 10, channel="海运")]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates"):
            module.sync(connection_factory=factory)
        patch_payload = write.call_args.args[1]
        self.assertEqual(set(patch_payload), {module.FIELD_SHIPPED_AT})
        self.assertEqual(
            patch_payload[module.FIELD_SHIPPED_AT], "2026-09-10 10:00:00"
        )

    def test_existing_method_with_same_shipped_at_writes_nothing(self) -> None:
        factory = self._connection()
        rows = [("r1", {
            module.FIELD_PART: "HZ8001",
            module.FIELD_SHIPPED_AT: "2026-09-10 10:00:00",
            module.FIELD_METHOD: "海运-快船",
            module.FIELD_DELIVERY: "卡派",
            module.FIELD_ARRIVAL: "2026-10-10 10:00:00",
        })]
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HZ8001": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments",
                          return_value={11: [shipment(11, 10, channel="海运")]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates"):
            stats = module.sync(connection_factory=factory)
        write.assert_not_called()
        self.assertEqual(stats.changed, 0)
        self.assertEqual(stats.unchanged, 1)

    def test_existing_shipped_at_is_not_overwritten(self) -> None:
        factory = self._connection()
        rows = [("r1", {
            module.FIELD_PART: "HZ8001",
            module.FIELD_SHIPPED_AT: "2026-09-01 09:00:00",
            module.FIELD_METHOD: None,
            module.FIELD_DELIVERY: None,
            module.FIELD_ARRIVAL: None,
        })]
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HZ8001": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments",
                          return_value={11: [shipment(11, 10, channel="海运")]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates"):
            module.sync(connection_factory=factory)
        patch_payload = write.call_args.args[1]
        self.assertEqual(
            set(patch_payload), {module.FIELD_METHOD, module.FIELD_ARRIVAL}
        )
        self.assertEqual(patch_payload[module.FIELD_METHOD], "海运")
        self.assertEqual(
            patch_payload[module.FIELD_ARRIVAL], "2026-10-10 10:00:00"
        )

    def test_existing_delivery_and_arrival_are_not_overwritten(self) -> None:
        factory = self._connection()
        rows = [("r1", {
            module.FIELD_PART: "HZ8001",
            module.FIELD_SHIPPED_AT: None,
            module.FIELD_METHOD: None,
            module.FIELD_DELIVERY: "直送",
            module.FIELD_ARRIVAL: "2026-10-10 10:00:00",
        })]
        candidate = ChannelCandidate(
            classify_channel("普船快提FBA卡派", source="forwarder"),
            1,
            "普船快提FBA卡派",
        )
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HZ8001": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments",
                          return_value={11: [shipment(11, 10, channel=None)]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={(11, 1): [candidate]}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates"):
            module.sync(connection_factory=factory)
        patch_payload = write.call_args.args[1]
        self.assertEqual(
            set(patch_payload),
            {module.FIELD_SHIPPED_AT, module.FIELD_METHOD},
        )
        self.assertEqual(patch_payload[module.FIELD_METHOD], "海运-慢船")
        self.assertEqual(
            patch_payload[module.FIELD_SHIPPED_AT], "2026-09-10 10:00:00"
        )

    def test_remark_hint_fills_empty_channel(self) -> None:
        factory = self._connection()
        rows = [("r1", {module.FIELD_PART: "HZ8001", module.FIELD_SHIPPED_AT: None,
                        module.FIELD_METHOD: None, module.FIELD_DELIVERY: None,
                        module.FIELD_ARRIVAL: None})]
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HZ8001": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments",
                          return_value={11: [shipment(
                              11, 10, channel=None,
                              remark="1019-HZ0027-慢船分仓",
                          )]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates"):
            stats = module.sync(connection_factory=factory)
        patch_payload = write.call_args.args[1]
        self.assertEqual(patch_payload[module.FIELD_METHOD], "海运-慢船")
        self.assertEqual(
            patch_payload[module.FIELD_ARRIVAL], "2026-10-15 10:00:00"
        )
        self.assertEqual(stats.hint_channel, 1)

    def test_fba_name_hint_fills_empty_channel(self) -> None:
        factory = self._connection()
        rows = [("r1", {module.FIELD_PART: "HZ8001", module.FIELD_SHIPPED_AT: None,
                        module.FIELD_METHOD: None, module.FIELD_DELIVERY: None,
                        module.FIELD_ARRIVAL: None})]
        name = "10.21-1 美森 2箱 EQ0019S27 MDW2"
        hint = ChannelCandidate(
            classify_channel(name, source="fba_name"), 5, name
        )
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HZ8001": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments",
                          return_value={11: [shipment(11, 10, channel=None)]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={(11, 1): [hint]}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates"):
            stats = module.sync(connection_factory=factory)
        patch_payload = write.call_args.args[1]
        self.assertEqual(patch_payload[module.FIELD_METHOD], "海运-快船")
        self.assertEqual(
            patch_payload[module.FIELD_ARRIVAL], "2026-10-05 10:00:00"
        )
        self.assertEqual(stats.hint_channel, 1)

    def test_agl_remark_fills_method_and_ten_day_arrival(self) -> None:
        factory = self._connection()
        rows = [("r1", {module.FIELD_PART: "HZ8001", module.FIELD_SHIPPED_AT: None,
                        module.FIELD_METHOD: None, module.FIELD_DELIVERY: None,
                        module.FIELD_ARRIVAL: None})]
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", return_value=rows), \
             patch.object(module, "resolve_styles",
                          return_value={"HZ8001": CellResolution(styles={11})}), \
             patch.object(module, "fetch_shipments",
                          return_value={11: [shipment(
                              11, 10, channel=None,
                              remark="10.13-3号店-AGL-40-45天",
                          )]}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value={}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value={}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value={}), \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates"):
            module.sync(connection_factory=factory)
        patch_payload = write.call_args.args[1]
        self.assertEqual(patch_payload[module.FIELD_METHOD], "AGL")
        self.assertEqual(
            patch_payload[module.FIELD_ARRIVAL], "2026-09-20 10:00:00"
        )

    def test_failure_sends_one_notification(self) -> None:
        with patch.object(module, "sync", side_effect=RuntimeError("boom")), \
             patch.object(module, "send_ops_notification") as notify, \
             patch.object(sys, "argv", ["x"]):
            with self.assertRaises(RuntimeError):
                module.main()
        notify.assert_called_once()
        self.assertIn("boom", notify.call_args.args[2])


class SyncAutoTest(unittest.TestCase):
    def _connection(self) -> MagicMock:
        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.__exit__.return_value = False
        return MagicMock(return_value=connection)

    def _run_sync(
        self,
        *,
        legacy_rows: list[tuple[str, dict]] | None = None,
        auto_rows: list[tuple[str, dict]] | None = None,
        west_candidates: dict[int, list[WestFbaCandidate]] | None = None,
        availability: dict[int, module.FbaAvailability] | None = None,
        resolutions: dict[str, CellResolution] | None = None,
        shipments_by_style: dict[int, list[Shipment]] | None = None,
        forwarder: dict[tuple[int, int], list[ChannelCandidate]] | None = None,
        name_hints: dict[tuple[int, int], list[ChannelCandidate]] | None = None,
        inbound_by_fba: dict[str, int] | None = None,
        dry_run: bool = False,
    ):
        def fake_rows(
            view_id: str = module.VIEW_ID,
            field_order=module.READ_FIELD_ORDER,
        ):
            if view_id == module.AUTO_VIEW_ID:
                return auto_rows or []
            return legacy_rows or []

        if resolutions is None:
            resolutions = {"HZ8001": CellResolution(styles={11})}
        with patch.object(module, "validate_target_schema"), \
             patch.object(module, "list_view_rows", side_effect=fake_rows), \
             patch.object(module, "resolve_styles",
                          return_value=resolutions), \
             patch.object(module, "fetch_shipments",
                          return_value=shipments_by_style or {}), \
             patch.object(module, "fetch_forwarder_channels",
                          return_value=forwarder or {}), \
             patch.object(module, "fetch_fba_name_hints",
                          return_value=name_hints or {}), \
             patch.object(module, "fetch_inbound_id_by_fba_number",
                          return_value=inbound_by_fba or {}), \
             patch.object(module, "fetch_west_fba_candidates",
                          return_value=west_candidates or {}) as fetch_west, \
             patch.object(module, "fetch_fba_availability",
                          return_value=availability or {}), \
             patch.object(module, "notify_unmatched_if_changed") as notify, \
             patch.object(module, "write_patch") as write, \
             patch.object(module, "verify_updates") as verify:
            stats = module.sync(
                dry_run=dry_run, connection_factory=self._connection()
            )
        return stats, write, verify, fetch_west, notify

    def _auto_row(self, fba_value: Any = None) -> list[tuple[str, dict]]:
        return [(
            "rA",
            {
                module.FIELD_PART: "HZ8001",
                module.FIELD_FBA_WEST: fba_value,
            },
        )]

    def test_fills_empty_fba_from_auto_view(self) -> None:
        stats, write, verify, _, _ = self._run_sync(
            auto_rows=self._auto_row(),
            west_candidates={11: [west_candidate()]},
        )
        write.assert_called_once()
        self.assertEqual(
            write.call_args.args[1],
            {module.FIELD_FBA_WEST: "FBA100"},
        )
        self.assertEqual(stats.auto_scanned, 1)
        self.assertEqual(stats.auto_resolved, 1)
        self.assertEqual(stats.auto_changed, 1)
        self.assertEqual(stats.auto_written, 1)
        self.assertEqual(stats.auto_verified, 1)
        self.assertEqual(
            verify.call_args.kwargs["view_id"], module.AUTO_VIEW_ID
        )
        self.assertEqual(
            list(verify.call_args.kwargs["field_order"]),
            module.AUTO_READ_FIELD_ORDER,
        )

    def test_dry_run_does_not_write_auto_fields(self) -> None:
        stats, write, verify, _, _ = self._run_sync(
            auto_rows=self._auto_row(),
            west_candidates={11: [west_candidate()]},
            dry_run=True,
        )
        write.assert_not_called()
        verify.assert_not_called()
        self.assertEqual(stats.auto_changed, 1)
        self.assertEqual(stats.auto_written, 0)

    def test_existing_fba_value_is_kept(self) -> None:
        stats, write, _, _, _ = self._run_sync(
            auto_rows=self._auto_row("FBA-OLD"),
            west_candidates={11: [west_candidate(number="FBA-NEW")]},
        )
        write.assert_not_called()
        self.assertEqual(stats.auto_existing, 1)
        self.assertEqual(stats.auto_unchanged, 1)
        self.assertEqual(stats.auto_changed, 0)

    def test_later_express_overwrites_existing_fba_with_same_shipment(self) -> None:
        agl_fba = west_candidate(
            inbound_id=1, day=5, fba_id=1, number="FBA-AGL"
        )
        express_fba = west_candidate(
            inbound_id=2, day=10, fba_id=2, number="FBA-EXPRESS"
        )
        stats, write, _, _, _ = self._run_sync(
            auto_rows=self._auto_row("FBA-AGL"),
            west_candidates={11: [agl_fba, express_fba]},
            shipments_by_style={11: [
                shipment(11, 5, channel="AGL", shipment_id=1),
                shipment(11, 10, channel="快递", shipment_id=2),
            ]},
        )
        self.assertEqual(
            write.call_args.args[1],
            {module.FIELD_FBA_WEST: "FBA-EXPRESS"},
        )
        self.assertEqual(stats.auto_existing, 1)
        self.assertEqual(stats.auto_changed, 1)

    def test_no_candidate_writes_nothing(self) -> None:
        stats, write, _, _, _ = self._run_sync(
            auto_rows=self._auto_row(),
            west_candidates={},
        )
        write.assert_not_called()
        self.assertEqual(stats.auto_no_candidate, 1)
        self.assertEqual(stats.auto_changed, 0)

    def test_existing_fba_without_candidate_is_unchanged(self) -> None:
        stats, write, _, _, _ = self._run_sync(
            auto_rows=self._auto_row("FBA-OLD"),
            west_candidates={},
        )
        write.assert_not_called()
        self.assertEqual(stats.auto_existing, 1)
        self.assertEqual(stats.auto_no_candidate, 1)
        self.assertEqual(stats.auto_unchanged, 1)

    def test_unresolved_part_is_skipped(self) -> None:
        stats, write, _, _, _ = self._run_sync(
            auto_rows=self._auto_row(),
            west_candidates={11: [west_candidate()]},
            resolutions={"HZ8001": CellResolution()},
        )
        write.assert_not_called()
        self.assertEqual(stats.auto_unmatched, 1)
        self.assertEqual(stats.auto_resolved, 0)

    def test_stage_is_skipped_when_projection_lacks_fba_field(self) -> None:
        auto_rows = [("rA", {module.FIELD_PART: "HZ8001"})]
        stats, write, _, fetch_west, _ = self._run_sync(auto_rows=auto_rows)
        write.assert_not_called()
        fetch_west.assert_not_called()
        self.assertEqual(stats.auto_scanned, 0)

    def test_all_style_candidates_share_selection(self) -> None:
        early = west_candidate(
            style_id=11, inbound_id=1, day=1, fba_id=1, number="FBA100"
        )
        late = west_candidate(
            style_id=12, inbound_id=2, day=5, fba_id=2, number="FBA999"
        )
        stats, write, _, _, _ = self._run_sync(
            auto_rows=self._auto_row(),
            west_candidates={11: [early], 12: [late]},
            resolutions={
                "HZ8001": CellResolution(styles={11, 12}),
            },
        )
        self.assertEqual(
            write.call_args.args[1],
            {module.FIELD_FBA_WEST: "FBA100"},
        )
        self.assertEqual(stats.auto_has_candidate, 1)

    def test_unmatched_blank_row_notifies_reason(self) -> None:
        stats, write, _, _, notify = self._run_sync(
            auto_rows=self._auto_row(),
            west_candidates={},
            availability={11: fba_availability(fba_count=0)},
        )
        write.assert_not_called()
        self.assertEqual(stats.auto_no_candidate, 1)
        notify.assert_called_once_with({"HZ8001": "无FBA货件"})

    def test_non_west_postal_reason_is_notified(self) -> None:
        _, _, _, _, notify = self._run_sync(
            auto_rows=self._auto_row(),
            west_candidates={},
            availability={
                11: fba_availability(
                    fba_count=1,
                    shipped_count=1,
                    shipped_postal_count=1,
                    postals=("10001",),
                    statuses=("1",),
                )
            },
        )
        notify.assert_called_once_with({
            "HZ8001": "已发货FBA收货邮编无7/8/9（实际：10001）",
        })

    def test_existing_value_without_candidate_is_not_notified(self) -> None:
        _, write, _, _, notify = self._run_sync(
            auto_rows=self._auto_row("FBA-OLD"),
            west_candidates={},
            availability={11: fba_availability()},
        )
        write.assert_not_called()
        notify.assert_called_once_with({})

    def test_blank_part_with_existing_value_is_not_notified(self) -> None:
        auto_rows = [(
            "rA",
            {
                module.FIELD_PART: " ",
                module.FIELD_FBA_WEST: "FBA-OLD",
            },
        )]
        stats, _, _, _, notify = self._run_sync(auto_rows=auto_rows)
        self.assertEqual(stats.auto_existing, 1)
        self.assertEqual(stats.auto_unmatched, 1)
        notify.assert_called_once_with({})

    def test_blank_part_without_existing_value_is_notified(self) -> None:
        auto_rows = [(
            "rA",
            {
                module.FIELD_PART: "",
                module.FIELD_FBA_WEST: None,
            },
        )]
        stats, _, _, _, notify = self._run_sync(auto_rows=auto_rows)
        self.assertEqual(stats.auto_unmatched, 1)
        notify.assert_called_once_with({
            "（空料号 rA）": "料号为空",
        })

    def test_unresolved_part_reason_is_notified(self) -> None:
        _, _, _, _, notify = self._run_sync(
            auto_rows=self._auto_row(),
            resolutions={"HZ8001": CellResolution()},
        )
        notify.assert_called_once_with({
            "HZ8001": "料号无法解析到款号",
        })

    def test_dry_run_does_not_notify(self) -> None:
        _, write, _, _, notify = self._run_sync(
            auto_rows=self._auto_row(),
            west_candidates={},
            availability={11: fba_availability()},
            dry_run=True,
        )
        write.assert_not_called()
        notify.assert_not_called()

    def test_candidate_row_is_not_notified(self) -> None:
        _, _, _, _, notify = self._run_sync(
            auto_rows=self._auto_row(),
            west_candidates={11: [west_candidate()]},
        )
        notify.assert_called_once_with({})


class VerifyUpdatesTest(unittest.TestCase):
    """回读校验：飞书 Base 写后视图索引可能短暂返回旧值，需退避重读。"""

    def _empty_row(self) -> dict:
        return {field_id: None for field_id in module.READ_FIELD_ORDER}

    def _stale_then_fresh(
        self, record_id: str, field_id: str, value: Any
    ) -> list[list[tuple[str, dict]]]:
        stale = self._empty_row()
        fresh = self._empty_row()
        fresh[field_id] = value
        return [
            [(record_id, stale)],
            [(record_id, fresh)],
        ]

    def test_empty_expected_returns_without_reading(self) -> None:
        with patch.object(module, "list_view_rows") as read:
            module.verify_updates({})
        read.assert_not_called()

    def test_retry_rereads_after_stale_readback(self) -> None:
        expected = {"r1": {module.FIELD_METHOD: "快递"}}
        pages = self._stale_then_fresh("r1", module.FIELD_METHOD, ["快递"])
        with patch.object(module, "list_view_rows",
                          side_effect=pages) as read, \
             patch.object(module.time, "sleep") as sleep:
            module.verify_updates(expected)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(
            sleep.call_args.args[0], module.VERIFY_RETRY_DELAYS[0]
        )

    def test_raises_after_all_retries(self) -> None:
        expected = {"r1": {module.FIELD_METHOD: "快递"}}
        stale_only = [[("r1", self._empty_row())]]
        with patch.object(module, "list_view_rows",
                          side_effect=stale_only * 4), \
             patch.object(module.time, "sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                module.verify_updates(expected)
        self.assertIn("回读为 None", str(ctx.exception))
        self.assertIn("快递", str(ctx.exception))

    def test_missing_record_reported_after_retries(self) -> None:
        expected = {"r1": {module.FIELD_METHOD: "快递"}}
        with patch.object(module, "list_view_rows", return_value=[]), \
             patch.object(module.time, "sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                module.verify_updates(expected)
        self.assertIn("回读缺失", str(ctx.exception))

    def test_consistent_readback_passes_without_retry(self) -> None:
        expected = {
            "r1": {
                module.FIELD_METHOD: "快递",
                module.FIELD_SHIPPED_AT: "2026-10-12 11:55:43",
            }
        }
        row = self._empty_row()
        row[module.FIELD_METHOD] = ["快递"]
        row[module.FIELD_SHIPPED_AT] = "2026-10-12T11:55:43.000+08:00"
        with patch.object(module, "list_view_rows",
                          return_value=[("r1", row)]) as read, \
             patch.object(module.time, "sleep") as sleep:
            module.verify_updates(expected)
        self.assertEqual(read.call_count, 1)
        sleep.assert_not_called()

    def test_auto_view_readback_uses_auto_projection(self) -> None:
        expected = {"r1": {module.FIELD_FBA_WEST: "FBA123"}}
        row = {
            module.FIELD_PART: "HZ8001",
            module.FIELD_FBA_WEST: "FBA123",
        }
        with patch.object(module, "list_view_rows",
                          return_value=[("r1", row)]) as read:
            module.verify_updates(
                expected,
                view_id=module.AUTO_VIEW_ID,
                field_order=module.AUTO_READ_FIELD_ORDER,
            )
        read.assert_called_once_with(
            view_id=module.AUTO_VIEW_ID,
            field_order=module.AUTO_READ_FIELD_ORDER,
        )


if __name__ == "__main__":
    unittest.main()
