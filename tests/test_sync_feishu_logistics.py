from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import sync_feishu_logistics as logistics  # noqa: E402
from sync_feishu_logistics import (  # noqa: E402
    EXCLUDED_FEISHU_STATUSES,
    FIELD_MAPPING,
    FEISHU_FIELD_ORDER,
    TRACKING_FIELD_MAPPING,
    _normalize_cell,
    _count_tracking_numbers,
    _merge_tracking_numbers,
    _select_source_tracking,
    _system_numbers,
    build_feishu_row,
)


def test_cancelled_statuses_are_excluded_from_feishu_sync() -> None:
    assert EXCLUDED_FEISHU_STATUSES == {"CANCELLED", "DELETED", "DELETE"}


def test_ship_date_uses_logistics_shipping_at() -> None:
    shipping_at = datetime(2026, 8, 18, 22, 5, 34, tzinfo=ZoneInfo("Asia/Shanghai"))
    row = build_feishu_row({
        "fba_no": "FBA_TEST",
        "created_at": datetime(2026, 8, 1, tzinfo=ZoneInfo("Asia/Shanghai")),
        "shipping_at": shipping_at,
    })
    values = dict(zip(FEISHU_FIELD_ORDER, row, strict=True))
    assert values[FIELD_MAPPING["ship_date"]] == int(shipping_at.timestamp() * 1000)


def test_ship_date_stays_empty_without_logistics_time() -> None:
    row = build_feishu_row({
        "fba_no": "FBA_TEST",
        "created_at": datetime(2026, 8, 1, tzinfo=ZoneInfo("Asia/Shanghai")),
        "shipping_at": None,
    })
    values = dict(zip(FEISHU_FIELD_ORDER, row, strict=True))
    assert values[FIELD_MAPPING["ship_date"]] is None


def test_datetime_comparison_normalizes_feishu_iso_value() -> None:
    field_id = FIELD_MAPPING["ship_date"]
    iso_value = "2026-08-18T22:05:34.000+08:00"
    millis = int(datetime.fromisoformat(iso_value).timestamp() * 1000)
    assert _normalize_cell(field_id, iso_value) == _normalize_cell(field_id, millis)


def test_warehouse_code_comes_from_lingxing_destination_fc() -> None:
    row = build_feishu_row({
        "fba_no": "FBA_TEST",
        "warehouse_code": "IAH3",
    })
    values = dict(zip(FEISHU_FIELD_ORDER, row, strict=True))
    assert values[FIELD_MAPPING["warehouse_code"]] == "IAH3"


def test_arrival_and_signed_times_use_logistics_values() -> None:
    arrival = datetime(2026, 9, 4, tzinfo=ZoneInfo("Asia/Shanghai"))
    signed = datetime(2026, 9, 8, 12, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    row = build_feishu_row({
        "fba_no": "FBA_TEST",
        "expected_arrival_at": arrival,
        "delivered_at": signed,
    })
    values = dict(zip(FEISHU_FIELD_ORDER, row, strict=True))
    assert values[FIELD_MAPPING["arrival_time"]] == int(arrival.timestamp() * 1000)
    assert values[FIELD_MAPPING["signed_time"]] == int(signed.timestamp() * 1000)


def test_box_count_and_total_quantity_are_written() -> None:
    row = build_feishu_row({
        "fba_no": "FBA_TEST",
        "box_count": _count_tracking_numbers(
            "FBA_TESTU000001: 1Z001\nFBA_TESTU000002: 1Z002"
        ),
        "total_quantity": 120,
    })
    values = dict(zip(FEISHU_FIELD_ORDER, row, strict=True))
    assert values[FIELD_MAPPING["box_count"]] == 2
    assert values[FIELD_MAPPING["total_quantity"]] == 120


def test_empty_lingxing_tracking_numbers_have_zero_boxes() -> None:
    assert _count_tracking_numbers(None) == 0
    assert _count_tracking_numbers("") == 0


def test_postal_code_is_written_as_text() -> None:
    row = build_feishu_row({
        "fba_no": "FBA_TEST",
        "postal_code": "92316-3819",
    })
    values = dict(zip(FEISHU_FIELD_ORDER, row, strict=True))
    assert values[FIELD_MAPPING["postal_code"]] == "92316-3819"


def test_repair_shipment_counts_only_updates_existing_records(monkeypatch) -> None:
    fba_field = logistics.FIELD_MAPPING["fba_no"]
    box_field = logistics.FIELD_MAPPING["box_count"]
    total_field = logistics.FIELD_MAPPING["total_quantity"]
    existing = {
        "FBA_EXISTING": (
            "rec_existing",
            {fba_field: "FBA_EXISTING", box_field: None, total_field: 0},
        ),
    }
    calls = []
    monkeypatch.setattr(logistics, "list_existing_fba_records", lambda: existing)
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request",
        lambda method, suffix, **kwargs: calls.append((method, suffix, kwargs)) or {"code": 0},
    )

    result = logistics.repair_shipment_counts([
        {"fba_no": "FBA_EXISTING", "box_count": 3, "total_quantity": 120},
        {"fba_no": "FBA_NOT_IN_BASE", "box_count": 1, "total_quantity": 5},
    ])

    assert result == {"matched": 1, "updated": 1, "failed": 0}
    assert calls[0][2]["json"]["records"] == [{
        "record_id": "rec_existing",
        "fields": {"箱数": 3, "总数量": 120},
    }]


def test_repair_shipment_counts_never_overwrites_manual_values(monkeypatch) -> None:
    fba_field = logistics.FIELD_MAPPING["fba_no"]
    box_field = logistics.FIELD_MAPPING["box_count"]
    total_field = logistics.FIELD_MAPPING["total_quantity"]
    existing = {
        "FBA_MANUAL": (
            "rec_manual",
            {fba_field: "FBA_MANUAL", box_field: 73, total_field: 3179},
        ),
    }
    calls = []
    monkeypatch.setattr(logistics, "list_existing_fba_records", lambda: existing)
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request",
        lambda method, suffix, **kwargs: calls.append((method, suffix, kwargs)) or {"code": 0},
    )

    # AGL 等渠道领星没有箱数据，来源为 0；绝不能因此把人工填的 73 刷成 0。
    result = logistics.repair_shipment_counts([
        {"fba_no": "FBA_MANUAL", "box_count": 0, "total_quantity": 0},
    ])

    assert result == {"matched": 0, "updated": 0, "failed": 0}
    assert calls == []


def test_app_directory_resolves_exact_display_name(monkeypatch) -> None:
    pages = iter([
        {
            "code": 0,
            "data": {
                "items": [{"open_department_id": "od_test"}],
                "has_more": False,
            },
        },
        {
            "code": 0,
            "data": {
                "items": [{
                    "name": "员工丑",
                    "open_id": "ou_test",
                    "is_frozen": False,
                    "is_activated": True,
                }],
                "has_more": False,
            },
        },
    ])
    monkeypatch.setattr(logistics, "_contact_request", lambda *args, **kwargs: next(pages))
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(logistics, "_user_directory_cache", None)
    logistics._user_cache.clear()

    assert logistics.resolve_user_by_name(" 员工丑 ") == "ou_test"


def test_app_directory_reads_all_departments_and_user_pages(monkeypatch) -> None:
    calls = []
    pages = iter([
        {
            "code": 0,
            "data": {
                "items": [
                    {"open_department_id": "od_one"},
                    {"open_department_id": "od_two"},
                ],
                "has_more": False,
            },
        },
        {
            "code": 0,
            "data": {
                "items": [{
                    "name": "甲",
                    "open_id": "ou_a",
                    "is_frozen": False,
                    "is_activated": True,
                }],
                "has_more": True,
                "page_token": "user_page_2",
            },
        },
        {
            "code": 0,
            "data": {
                "items": [{
                    "name": "乙",
                    "open_id": "ou_b",
                    "is_frozen": False,
                    "is_activated": True,
                }],
                "has_more": False,
            },
        },
        {
            "code": 0,
            "data": {
                "items": [{
                    "name": "丙",
                    "open_id": "ou_c",
                    "is_frozen": False,
                    "is_activated": True,
                }],
                "has_more": False,
            },
        },
    ])

    def fake_contact_request(method, suffix, **kwargs):
        calls.append((method, suffix, kwargs["params"]))
        return next(pages)

    monkeypatch.setattr(logistics, "_contact_request", fake_contact_request)
    monkeypatch.setattr(logistics, "_user_directory_cache", None)

    directory = logistics._load_user_directory()

    assert directory == {"甲": "ou_a", "乙": "ou_b", "丙": "ou_c"}
    assert calls[0][1] == "/contact/v3/departments"
    assert calls[1][2]["department_id_type"] == "open_department_id"
    assert calls[2][2]["page_token"] == "user_page_2"
    assert calls[3][2]["department_id"] == "od_two"


def test_repair_missing_operators_only_patches_empty_records(monkeypatch) -> None:
    fba_field = logistics.FIELD_MAPPING["fba_no"]
    operator_field = logistics.FIELD_MAPPING["operator"]
    existing = {
        "FBA_EMPTY": ("rec_empty", {fba_field: "FBA_EMPTY", operator_field: None}),
        "FBA_FILLED": (
            "rec_filled",
            {fba_field: "FBA_FILLED", operator_field: [{"id": "ou_existing"}]},
        ),
    }
    calls = []
    monkeypatch.setattr(logistics, "list_existing_fba_records", lambda: existing)
    monkeypatch.setattr(logistics, "resolve_user_by_name", lambda name: "ou_new")
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request",
        lambda method, suffix, **kwargs: calls.append((method, suffix, kwargs)) or {"code": 0},
    )

    result = logistics.repair_missing_operators([
        {"fba_no": "FBA_EMPTY", "created_by": "新运营"},
        {"fba_no": "FBA_FILLED", "created_by": "不应覆盖"},
    ])

    assert result["updated"] == 1
    assert result["failed"] == 0
    assert calls == [(
        "POST",
        "/batch_update",
        {
            "json": {
                "records": [{
                    "record_id": "rec_empty",
                    "fields": {"运营": [{"id": "ou_new"}]},
                }],
            },
        },
    )]


def test_regular_sync_fills_existing_blank_operator(monkeypatch) -> None:
    fba_field = logistics.FIELD_MAPPING["fba_no"]
    operator_field = logistics.FIELD_MAPPING["operator"]
    existing = {
        "FBA_EMPTY": ("rec_empty", {fba_field: "FBA_EMPTY", operator_field: None}),
    }
    calls = []
    monkeypatch.setattr(logistics, "list_existing_fba_records", lambda: existing)
    monkeypatch.setattr(logistics, "resolve_user_by_name", lambda name: "ou_new")
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request",
        lambda method, suffix, **kwargs: calls.append((method, suffix, kwargs)) or {"code": 0},
    )

    result = logistics.sync_to_feishu([
        {"fba_no": "FBA_EMPTY", "created_by": "新运营"},
    ])

    assert result["updated"] == 1
    assert result["unresolved_operators"] == []
    assert calls[0][2]["json"]["records"][0]["fields"] == {
        "运营": [{"id": "ou_new"}],
    }


def test_tracking_supplement_updates_existing_blank_operator(monkeypatch) -> None:
    fba = "FBA_TRACKING"
    target_operator = logistics.TRACKING_FIELD_MAPPING["operator"]
    target_fba = logistics.TRACKING_FIELD_MAPPING["fba_no"]
    calls = []
    monkeypatch.setattr(
        logistics,
        "list_tracking_fba_records",
        lambda: {fba: ("rec_tracking", {target_fba: fba, target_operator: None})},
    )
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request_for",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"code": 0},
    )

    result = logistics.supplement_tracking_table(
        [{"fba_no": fba, "created_by": "新运营"}],
        {fba: ("source_rec", {
            logistics.FIELD_MAPPING["operator"]: [{"id": "ou_source"}],
        })},
    )

    assert result["updated"] == 1
    assert result["created"] == 0
    assert calls[0][1]["json"]["records"] == [{
        "record_id": "rec_tracking",
        "fields": {"运营": [{"id": "ou_source"}]},
    }]


def test_tracking_supplement_syncs_counts_for_existing_and_new_records(monkeypatch) -> None:
    fba_existing = "FBA_TRACKING_EXISTING"
    fba_new = "FBA_TRACKING_NEW"
    target_fba = logistics.TRACKING_FIELD_MAPPING["fba_no"]
    target_box = logistics.TRACKING_FIELD_MAPPING["box_count"]
    target_total = logistics.TRACKING_FIELD_MAPPING["total_quantity"]
    target_postal = logistics.TRACKING_FIELD_MAPPING["postal_code"]
    source_box = logistics.FIELD_MAPPING["box_count"]
    source_total = logistics.FIELD_MAPPING["total_quantity"]
    source_postal = logistics.FIELD_MAPPING["postal_code"]
    calls = []
    monkeypatch.setattr(
        logistics,
        "list_tracking_fba_records",
        lambda: {
            fba_existing: (
                "rec_existing",
                {
                    target_fba: fba_existing,
                    target_box: None,
                    target_total: None,
                    target_postal: "old",
                },
            ),
        },
    )
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request_for",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"code": 0},
    )

    result = logistics.supplement_tracking_table(
        [
            {"fba_no": fba_existing, "box_count": 3, "total_quantity": 120},
            {"fba_no": fba_new, "box_count": 2, "total_quantity": 80},
        ],
        {
            fba_existing: (
                "source_existing",
                {source_box: 3, source_total: 120, source_postal: "92316-3819"},
            ),
            fba_new: (
                "source_new",
                {source_box: 2, source_total: 80, source_postal: "27577"},
            ),
        },
    )

    assert result["updated"] == 1
    assert result["created"] == 1
    update_payload = next(
        kwargs["json"] for args, kwargs in calls if args[3] == "/batch_update"
    )
    assert update_payload["records"] == [{
        "record_id": "rec_existing",
        "fields": {"箱数": 3, "总数量": 120, "邮编": "92316-3819"},
    }]
    create_payload = next(
        kwargs["json"] for args, kwargs in calls if args[3] == "/batch_create"
    )
    assert create_payload["records"] == [{
        "fields": {
            "FBA号": fba_new,
            "箱数": 2,
            "总数量": 80,
            "邮编": "27577",
        },
    }]


def test_tracking_supplement_keeps_manual_box_count_when_lingxing_has_none(monkeypatch) -> None:
    """AGL 等渠道领星无箱数据时，不能用 0 覆盖同事手工填写的箱数。"""
    fba = "FBA_AGL"
    target_fba = logistics.TRACKING_FIELD_MAPPING["fba_no"]
    target_box = logistics.TRACKING_FIELD_MAPPING["box_count"]
    target_total = logistics.TRACKING_FIELD_MAPPING["total_quantity"]
    source_fba = logistics.FIELD_MAPPING["fba_no"]
    source_box = logistics.FIELD_MAPPING["box_count"]
    source_total = logistics.FIELD_MAPPING["total_quantity"]
    calls = []
    monkeypatch.setattr(
        logistics,
        "list_tracking_fba_records",
        lambda: {
            fba: (
                "rec_agl",
                {
                    target_fba: fba,
                    target_box: 73,
                    target_total: 3179,
                },
            ),
        },
    )
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request_for",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"code": 0},
    )

    result = logistics.supplement_tracking_table(
        [{"fba_no": fba, "box_count": 0, "total_quantity": 0}],
        {fba: ("source_agl", {source_fba: fba, source_box: 0, source_total: 0})},
    )

    assert result["updated"] == 0
    assert result["created"] == 0
    assert calls == []


def test_tracking_supplement_skips_zero_box_count_on_create(monkeypatch) -> None:
    fba = "FBA_AGL_NEW"
    target_fba = logistics.TRACKING_FIELD_MAPPING["fba_no"]
    source_fba = logistics.FIELD_MAPPING["fba_no"]
    source_box = logistics.FIELD_MAPPING["box_count"]
    source_total = logistics.FIELD_MAPPING["total_quantity"]
    calls = []
    monkeypatch.setattr(logistics, "list_tracking_fba_records", lambda: {})
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request_for",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"code": 0},
    )

    logistics.supplement_tracking_table(
        [{"fba_no": fba, "box_count": 0, "total_quantity": 0}],
        {fba: ("source_agl", {source_fba: fba, source_box: 0, source_total: 0})},
    )

    create_payload = next(
        kwargs["json"] for args, kwargs in calls if args[3] == "/batch_create"
    )
    assert create_payload["records"] == [{"fields": {"FBA号": fba}}]


def test_positive_int_treats_zero_and_empty_as_unknown() -> None:
    assert logistics._positive_int(0) is None
    assert logistics._positive_int(None) is None
    assert logistics._positive_int("") is None
    assert logistics._positive_int("0") is None
    assert logistics._positive_int(3) == 3
    assert logistics._positive_int("73") == 73


def test_tracking_supplement_repairs_logistics_metadata_for_existing_record(monkeypatch) -> None:
    fba = "FBA_TRACKING_METADATA"
    target = logistics.TRACKING_FIELD_MAPPING
    source = logistics.FIELD_MAPPING
    calls = []
    monkeypatch.setattr(
        logistics,
        "list_tracking_fba_records",
        lambda: {
            fba: (
                "rec_tracking",
                {
                    target["fba_no"]: fba,
                    target["provider"]: None,
                    target["service_channel"]: None,
                    target["ship_date"]: None,
                    target["country"]: None,
                    target["operator"]: None,
                    target["box_count"]: 2,
                    target["total_quantity"]: 92,
                    target["postal_code"]: None,
                },
            ),
        },
    )
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request_for",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"code": 0},
    )

    result = logistics.supplement_tracking_table(
        [{"fba_no": fba}],
        {
            fba: (
                "source_record",
                {
                    source["provider"]: "昂泰",
                    source["service_channel"]: "大陆UPS",
                    source["ship_date"]: "2026-10-22T11:49:35.000+08:00",
                    source["country"]: "美国",
                },
            ),
        },
    )

    assert result == {"created": 0, "updated": 1, "failed": 0, "skipped": 0}
    assert calls[0][1]["json"]["records"][0]["fields"] == {
        "物流商": "昂泰",
        "物流渠道": "大陆UPS",
        "渠道类型": "红单",
        "派送方式": "快递",
        "发货日期": 1792640975000,
        "国家": "US",
    }


def test_system_numbers_only_when_never_used_as_carrier_number() -> None:
    # zebra: shipment_no 本身就是 UPS 号，不能再当系统单号剔除
    assert _system_numbers("1Z53F19R0490667056", "1Z53F19R0490667056") == []
    # chhto: 系统单号和真实 UPS 号并存
    assert _system_numbers(
        "888260430002983\n1ZH910550327318137",
        "1ZH910550327318137",
    ) == ["888260430002983"]
    # 卡派：没有 carrier_tracking_no，系统单号保留用于兜底
    assert _system_numbers("SHW260813723", "") == ["SHW260813723"]


def test_merge_never_drops_carrier_number_misread_as_system() -> None:
    target = (
        "1Z53F19R0494319068\n"
        "1Z53F19R0494579073\n"
        "1Z53F19R0490667056"
    )
    source = "1Z53F19R0490667056"
    system = _system_numbers(source, source)
    assert _merge_tracking_numbers(target, source, system) is None


def test_select_source_tracking_drops_system_like_when_real_numbers_exist() -> None:
    assert _select_source_tracking(None, "10001539\n1ZA", []) == (
        "1ZA",
        [],
    )
    assert _select_source_tracking(None, "FT2605288261\n1ZA", []) == (
        "1ZA",
        [],
    )
    # 只有系统单号时保留，供卡派/未回填场景兜底
    assert _select_source_tracking(None, "10001539", []) == (
        "10001539",
        [],
    )


def test_select_source_tracking_prefers_current_stg_and_drops_system_number() -> None:
    assert _select_source_tracking(
        "10003202\n1ZOLD",
        "10003202\n1ZG2C1210335805211",
        "10003202",
    ) == ("1ZG2C1210335805211", ["10003202"])
    assert _select_source_tracking(
        "10003202\n1ZOLD", None, "10003202"
    ) == ("1ZOLD", ["10003202"])
    assert _select_source_tracking(None, "10003398", "10003398") == (
        "10003398",
        ["10003398"],
    )


def test_merge_tracking_numbers_safe_rules() -> None:
    system = ["10003202"]
    assert _merge_tracking_numbers(None, "10003202\n1ZA", system) == "1ZA"
    assert _merge_tracking_numbers("10003202", "1ZA", system) == "1ZA"
    assert _merge_tracking_numbers("1ZA", "1ZA\n1ZB", system) == "1ZA\n1ZB"
    assert _merge_tracking_numbers("1ZA", "10003202", system) is None
    assert _merge_tracking_numbers("1ZA", "", system) is None
    assert _merge_tracking_numbers(
        "10003202\n1ZA", "1ZB", system
    ) == "1ZA\n1ZB"


def test_lf_system_number_suffix_variants_are_not_duplicated() -> None:
    assert _merge_tracking_numbers("LF0010004290", "LF0010004290US", []) is None
    assert _merge_tracking_numbers("LF0010004290US", "LF0010004290", []) is None
    assert _merge_tracking_numbers("1ZA", "1ZB", []) == "1ZA\n1ZB"
    assert (
        _select_source_tracking(None, "LF0010004290\nLF0010004290US", [])[0]
        == "LF0010004290US"
    )


def test_space_or_comma_separated_target_numbers_are_not_duplicated() -> None:
    target = "9743307775 9743307776 9743307777"
    assert _merge_tracking_numbers(target, "9743307775", []) is None
    assert _merge_tracking_numbers(
        target, "9743307775\n9743307778", []
    ) == "9743307775\n9743307776\n9743307777\n9743307778"
    assert _merge_tracking_numbers("1ZA,1ZB", "1ZB", []) is None


def test_system_like_numbers_not_appended_to_real_tracking() -> None:
    for system_number in (
        "FT2605288261",
        "LF0010008992US",
        "LF0010004290",
        "10000977",
        "SHW260813723",
    ):
        assert _merge_tracking_numbers("1ZA", system_number, []) is None
    # 目标为空时仍保留系统单号兜底，不会写空
    assert _merge_tracking_numbers(None, "LF0010008992US", []) == "LF0010008992US"


def test_target_with_only_system_numbers_is_replaced_by_real_number() -> None:
    assert _merge_tracking_numbers(
        "SHW260602701 SHW260602841", "1ZH930G20316722588", []
    ) == "1ZH930G20316722588"
    # 系统单号没变化时不重复写
    assert _merge_tracking_numbers("10003398", "10003398", []) is None


def test_tracking_no_is_not_truncated() -> None:
    tracking = "\n".join(f"1Z{index:016d}" for index in range(10))
    row = build_feishu_row({"fba_no": "FBA_TEST", "tracking_no": tracking})
    values = dict(zip(FEISHU_FIELD_ORDER, row, strict=True))
    assert values[FIELD_MAPPING["tracking_no"]] == tracking


def test_regular_sync_does_not_clear_existing_tracking_no(monkeypatch) -> None:
    fba = "FBA_TRACKING"
    tracking_field = FIELD_MAPPING["tracking_no"]
    fba_field = FIELD_MAPPING["fba_no"]
    existing = {fba: ("rec", {fba_field: fba, tracking_field: "1ZOLD"})}
    calls = []
    monkeypatch.setattr(logistics, "list_existing_fba_records", lambda: existing)
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"code": 0},
    )

    result = logistics.sync_to_feishu([
        {"fba_no": fba, "tracking_no": None},
    ])

    assert result["updated"] == 0
    assert calls == []


def _run_tracking_supplement(
    monkeypatch,
    target_value,
    source_tracking,
    system_numbers,
):
    fba = "FBA_TRACKING"
    target = TRACKING_FIELD_MAPPING
    calls = []
    monkeypatch.setattr(
        logistics,
        "list_tracking_fba_records",
        lambda: {
            fba: (
                "rec_tracking",
                {
                    target["fba_no"]: fba,
                    target["tracking_no"]: target_value,
                },
            ),
        },
    )
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request_for",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"code": 0},
    )
    result = logistics.supplement_tracking_table(
        [{
            "fba_no": fba,
            "tracking_no": source_tracking,
            "system_numbers": system_numbers,
        }],
        {fba: ("source_rec", {})},
    )
    return result, calls


def test_tracking_supplement_fills_blank_tracking_no(monkeypatch) -> None:
    result, calls = _run_tracking_supplement(
        monkeypatch, None, "1ZA\n1ZB", []
    )
    assert result["updated"] == 1
    assert calls[0][1]["json"]["records"][0]["fields"] == {
        "跟踪单号": "1ZA\n1ZB",
    }


def test_tracking_supplement_replaces_system_number(monkeypatch) -> None:
    result, calls = _run_tracking_supplement(
        monkeypatch, "10003202", "10003202\n1ZA", ["10003202"]
    )
    assert result["updated"] == 1
    assert calls[0][1]["json"]["records"][0]["fields"] == {
        "跟踪单号": "1ZA",
    }


def test_tracking_supplement_preserves_existing_carrier_and_adds_new(monkeypatch) -> None:
    result, calls = _run_tracking_supplement(
        monkeypatch, "1ZA", "1ZA\n1ZB", []
    )
    assert result["updated"] == 1
    assert calls[0][1]["json"]["records"][0]["fields"] == {
        "跟踪单号": "1ZA\n1ZB",
    }


def test_tracking_supplement_does_not_write_system_number_over_carrier(monkeypatch) -> None:
    result, calls = _run_tracking_supplement(
        monkeypatch, "1ZA", "10003202", ["10003202"]
    )
    assert result["updated"] == 0
    assert calls == []


def test_list_tracking_fba_records_reads_tracking_no(monkeypatch) -> None:
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request_for",
        lambda *args, **kwargs: {
            "code": 0,
            "data": {
                "items": [{
                    "record_id": "rec1",
                    "fields": {
                        "FBA号": "FBA1",
                        "跟踪单号": "1Z1",
                        "货件状态": "RECEIVING",
                        "开始送达时间": 1792857600000,
                        "结束送达时间": 1793462400000,
                    },
                }],
                "has_more": False,
            },
        },
    )

    records = logistics.list_tracking_fba_records()

    current = records["FBA1"][1]
    assert current[TRACKING_FIELD_MAPPING["tracking_no"]] == "1Z1"
    assert current[TRACKING_FIELD_MAPPING["shipment_status"]] == "RECEIVING"
    assert current[TRACKING_FIELD_MAPPING["delivery_window_start"]] == 1792857600000
    assert current[TRACKING_FIELD_MAPPING["delivery_window_end"]] == 1793462400000


def test_tracking_supplement_cli_create_keeps_tracking_column(monkeypatch) -> None:
    fba_new = "FBA_NEW"
    calls = []

    class Result:
        returncode = 0
        stderr = ""
        stdout = ""

    def fake_run(command, **kwargs):
        calls.append(command)
        return Result()

    monkeypatch.setattr(logistics, "list_tracking_fba_records", lambda: {})
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: False)
    monkeypatch.setattr(logistics.subprocess, "run", fake_run)

    result = logistics.supplement_tracking_table(
        [{"fba_no": fba_new, "tracking_no": "1ZA", "system_numbers": []}],
        {fba_new: ("source_rec", {})},
    )

    assert result["created"] == 1
    payload = json.loads(calls[0][calls[0].index("--json") + 1])
    assert "跟踪单号" in payload["fields"]
    assert payload["rows"][0][payload["fields"].index("跟踪单号")] == "1ZA"


def test_datetime_millis_accepts_db_datetime_and_iso_text() -> None:
    value = datetime(2026, 10, 25, tzinfo=ZoneInfo("Asia/Shanghai"))
    expected = int(value.timestamp() * 1000)
    assert logistics._datetime_millis(value) == expected
    assert logistics._datetime_millis(value.isoformat()) == expected
    assert logistics._datetime_millis(None) is None
    assert logistics._datetime_millis("") is None


def test_delivery_status_patch_skips_unknown_status() -> None:
    patch = logistics._build_delivery_status_patch(
        {"shipment_status": "UNKNOWN_STATUS"},
        {},
    )
    assert patch == {}


def test_tracking_supplement_writes_status_and_delivery_windows(monkeypatch) -> None:
    fba = "FBA_WINDOW"
    target = TRACKING_FIELD_MAPPING
    old_start = datetime(2026, 11, 8, tzinfo=ZoneInfo("Asia/Shanghai"))
    new_start = datetime(2026, 10, 25, tzinfo=ZoneInfo("Asia/Shanghai"))
    new_end = datetime(2026, 11, 1, tzinfo=ZoneInfo("Asia/Shanghai"))
    calls = []
    monkeypatch.setattr(
        logistics,
        "list_tracking_fba_records",
        lambda: {
            fba: (
                "rec_window",
                {
                    target["fba_no"]: fba,
                    target["shipment_status"]: "SHIPPED",
                    target["delivery_window_start"]: int(old_start.timestamp() * 1000),
                    target["delivery_window_end"]: int(old_start.timestamp() * 1000),
                },
            ),
        },
    )
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request_for",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"code": 0},
    )

    result = logistics.supplement_tracking_table(
        [{
            "fba_no": fba,
            "shipment_status": "RECEIVING",
            "delivery_window_start": new_start,
            "delivery_window_end": new_end,
        }],
        {fba: ("source_rec", {})},
    )

    assert result["updated"] == 1
    assert calls[0][1]["json"]["records"] == [{
        "record_id": "rec_window",
        "fields": {
            "货件状态": "RECEIVING",
            "开始送达时间": int(new_start.timestamp() * 1000),
            "结束送达时间": int(new_end.timestamp() * 1000),
        },
    }]


def test_tracking_supplement_writes_status_and_windows_on_create(monkeypatch) -> None:
    fba = "FBA_WINDOW_NEW"
    start = datetime(2026, 11, 8, tzinfo=ZoneInfo("Asia/Shanghai"))
    end = datetime(2026, 11, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    calls = []
    monkeypatch.setattr(logistics, "list_tracking_fba_records", lambda: {})
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request_for",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"code": 0},
    )

    result = logistics.supplement_tracking_table(
        [{
            "fba_no": fba,
            "shipment_status": "WORKING",
            "delivery_window_start": start,
            "delivery_window_end": end,
        }],
        {fba: ("source_rec", {})},
    )

    assert result["created"] == 1
    assert calls[0][1]["json"]["records"] == [{
        "fields": {
            "FBA号": fba,
            "货件状态": "WORKING",
            "开始送达时间": int(start.timestamp() * 1000),
            "结束送达时间": int(end.timestamp() * 1000),
        },
    }]


def test_tracking_supplement_keeps_delivery_status_when_db_is_empty(monkeypatch) -> None:
    fba = "FBA_WINDOW_EMPTY"
    target = TRACKING_FIELD_MAPPING
    start = int(datetime(2026, 11, 8, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)
    end = int(datetime(2026, 11, 15, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)
    calls = []
    monkeypatch.setattr(
        logistics,
        "list_tracking_fba_records",
        lambda: {
            fba: (
                "rec_window",
                {
                    target["fba_no"]: fba,
                    target["shipment_status"]: "SHIPPED",
                    target["delivery_window_start"]: start,
                    target["delivery_window_end"]: end,
                },
            ),
        },
    )
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request_for",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"code": 0},
    )

    result = logistics.supplement_tracking_table(
        [{"fba_no": fba, "shipment_status": None,
          "delivery_window_start": None, "delivery_window_end": None}],
        {fba: ("source_rec", {})},
    )

    assert result["updated"] == 0
    assert calls == []


def test_repair_delivery_status_dry_run_and_write(monkeypatch) -> None:
    fba = "FBA_REPAIR"
    target = TRACKING_FIELD_MAPPING
    start = datetime(2026, 10, 25, tzinfo=ZoneInfo("Asia/Shanghai"))
    end = datetime(2026, 11, 1, tzinfo=ZoneInfo("Asia/Shanghai"))
    calls = []
    monkeypatch.setattr(
        logistics,
        "list_tracking_fba_records",
        lambda: {
            fba: (
                "rec_repair",
                {
                    target["fba_no"]: fba,
                    target["shipment_status"]: "SHIPPED",
                    target["delivery_window_start"]: None,
                    target["delivery_window_end"]: None,
                },
            ),
        },
    )
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request_for",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"code": 0},
    )

    dry = logistics.repair_delivery_status(
        [{
            "fba_no": fba,
            "shipment_status": "RECEIVING",
            "delivery_window_start": start,
            "delivery_window_end": end,
        }],
        dry_run=True,
    )
    assert dry == {"matched": 1, "updated": 1, "failed": 0, "skipped": 0}
    assert calls == []

    result = logistics.repair_delivery_status(
        [{
            "fba_no": fba,
            "shipment_status": "RECEIVING",
            "delivery_window_start": start,
            "delivery_window_end": end,
        }],
    )
    assert result == {"matched": 1, "updated": 1, "failed": 0, "skipped": 0}
    assert calls[0][1]["json"]["records"] == [{
        "record_id": "rec_repair",
        "fields": {
            "货件状态": "RECEIVING",
            "开始送达时间": int(start.timestamp() * 1000),
            "结束送达时间": int(end.timestamp() * 1000),
        },
    }]


# ── 收发差异（2026-11-27）─────────────────────────────────────────────────
# 背景：该字段此前只有物流发货仓库的 sync_fba_shipments_to_base.py 写，
# 那条 cron 已不在生产运行，最后一次写入 2026-08-21，之后 1,800+ 条新货件
# 全为空、已写入的值也随收货漂移（如 FBA19MBPKKLY 表里 55，实际已收齐 0）。
# 现在改由 sync_feishu_logistics.py 按数据库维护。

from sync_feishu_logistics import _shipment_difference  # noqa: E402


def test_shipment_difference_is_shipped_minus_received() -> None:
    assert _shipment_difference(55, 55, 32) == 0
    assert _shipment_difference(100, 97, 10) == 3
    # 亚马逊多收：负数必须保留，不能钳成 0
    assert _shipment_difference(50, 51, 3) == -1


def test_shipment_difference_skips_shipment_without_receipt() -> None:
    """在途货件（一件都没收到）不写差异。

    实测库内 695 条 SHIPPED 全部 quantity_received=0，若直接相减会把整表
    刷成上万条「差异=发货量」的伪信号，那不是业务要的收发差异。
    """
    assert _shipment_difference(116, 0, 5) is None
    assert _shipment_difference(116, None, 5) is None


def test_shipment_difference_skips_shipment_without_items() -> None:
    """没有商品明细的货件，总览兜底成 0/0，不能写成「差异 0」。"""
    assert _shipment_difference(0, 0, 0) is None
    assert _shipment_difference(None, None, 0) is None


def test_shipment_difference_ignores_single_zero_row() -> None:
    """判断“已开始收货”看总数量，不能看单行。

    店铺 4424 存在 2000 行 quantity_received=0 但货件整体已收货的数据，
    按单行判断会把整货件差异写成发货量。
    """
    assert _shipment_difference(40, 40, 28) == 0


def test_tracking_patch_writes_shipment_difference() -> None:
    target = TRACKING_FIELD_MAPPING
    patch = logistics._build_delivery_status_patch(
        {"shipment_difference": 55},
        {target["shipment_difference"]: 0},
    )
    assert patch == {"收发差异": 55}


def test_tracking_patch_keeps_value_when_difference_unknown() -> None:
    """库里算不出差异时保留飞书原值，不清空。"""
    target = TRACKING_FIELD_MAPPING
    patch = logistics._build_delivery_status_patch(
        {"shipment_difference": None},
        {target["shipment_difference"]: 55},
    )
    assert "收发差异" not in patch


def test_tracking_patch_skips_unchanged_difference() -> None:
    target = TRACKING_FIELD_MAPPING
    patch = logistics._build_delivery_status_patch(
        {"shipment_difference": 0},
        {target["shipment_difference"]: 0},
    )
    assert patch == {}


def test_repair_shipment_differences_writes_only_mismatched(monkeypatch) -> None:
    target = TRACKING_FIELD_MAPPING
    calls = []
    monkeypatch.setattr(
        logistics,
        "list_tracking_fba_records",
        lambda: {
            "FBA_CHANGED": ("rec_a", {target["shipment_difference"]: 55}),
            "FBA_SAME": ("rec_b", {target["shipment_difference"]: 0}),
            "FBA_UNKNOWN": ("rec_c", {target["shipment_difference"]: 7}),
        },
    )
    monkeypatch.setattr(logistics, "_use_app_identity", lambda: True)
    monkeypatch.setattr(
        logistics,
        "_bitable_request_for",
        lambda *args, **kwargs: calls.append(kwargs) or {"code": 0},
    )

    result = logistics.repair_shipment_differences([
        {"fba_no": "FBA_CHANGED", "shipment_difference": 0},
        {"fba_no": "FBA_SAME", "shipment_difference": 0},
        # 在途/未收货：库内算不出，飞书里的历史值保留
        {"fba_no": "FBA_UNKNOWN", "shipment_difference": None},
    ])

    assert result == {
        "matched": 1, "updated": 1, "failed": 0, "skipped": 1, "unchanged": 1,
    }
    assert calls[0]["json"]["records"] == [
        {"record_id": "rec_a", "fields": {"收发差异": 0}},
    ]


def test_repair_shipment_differences_dry_run_writes_nothing(monkeypatch) -> None:
    monkeypatch.setattr(
        logistics,
        "list_tracking_fba_records",
        lambda: {"FBA_X": ("rec_x", {TRACKING_FIELD_MAPPING["shipment_difference"]: 1})},
    )
    calls = []
    monkeypatch.setattr(
        logistics,
        "_bitable_request_for",
        lambda *args, **kwargs: calls.append(kwargs) or {"code": 0},
    )

    result = logistics.repair_shipment_differences(
        [{"fba_no": "FBA_X", "shipment_difference": 3}],
        dry_run=True,
    )

    assert result["matched"] == 1
    assert result["updated"] == 0
    assert result["dry_run"] is True
    assert calls == []
