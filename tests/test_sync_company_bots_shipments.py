from __future__ import annotations

import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from sync_company_bots_shipments import (  # noqa: E402
    _AlternatePoCandidateResolver,
    _PurchaseItemResolver,
    _date,
    _fact_items,
    _item_key,
    _normalize_po,
    _normalize_product_name,
    _normalize_sku,
    _normalize_supplier_code,
    _purchase_item_resolver,
    _shipment_items,
    _source_settings,
    _sku_variants,
    _style_conflict,
    _style_product_candidate,
)


def test_source_settings_use_dedicated_export_role() -> None:
    result = _source_settings({
        "RDS_HOST": "db.internal",
        "RDS_PORT": "5432",
        "COMPANY_BOTS_SOURCE_DB_PASSWORD": "secret",
    })
    assert result["dbname"] == "company_bots"
    assert result["user"] == "company_bots_shipment_export"
    assert result["host"] == "db.internal"


def test_source_settings_require_password() -> None:
    try:
        _source_settings({"RDS_HOST": "db.internal"})
    except ValueError as error:
        assert "COMPANY_BOTS_SOURCE_DB_PASSWORD" in str(error)
    else:
        raise AssertionError("missing password must fail closed")


def test_item_key_prefers_spreadsheet_row() -> None:
    assert _item_key({"row_index": 12, "sku": "A"}, 0) == "row:12"


def test_item_key_fallback_is_stable_and_position_aware() -> None:
    item = {"sku": "A", "qty_shipped": 3}
    assert _item_key(item, 0) == _item_key(dict(item), 0)
    assert _item_key(item, 0) != _item_key(item, 1)


def test_shipment_date_tolerates_supplier_formats() -> None:
    assert str(_date("2026-09-11")) == "2026-09-11"
    assert str(_date("2026.10.31")) == "2026-10-31"
    assert str(_date("2026/10/9")) == "2026-10-09"
    assert str(_date("2026年10月9日")) == "2026-10-09"
    assert str(_date("22026/10/21")) == "2026-10-21"
    assert str(_date("2026.11-1")) == "2026-11-01"
    assert str(_date("2026-10-31T12:00:00+08:00")) == "2026-10-31"
    assert _date("") is None
    assert _date("not-a-date") is None
    assert _date("2026-02-30") is None
    assert _date("1999-12-31") is None


def test_po_and_sku_normalization_keeps_matching_conservative() -> None:
    assert _normalize_po("P0260915012") == "PO260915012"
    assert _normalize_po("PO260909008尾数") == "PO260909008"
    assert _normalize_po("尾数") == "尾数"
    assert _normalize_sku("DH-YSS509-23-S") == "YSS509-23-S"
    assert _normalize_sku("20-YSS008-52-M") == "YSS008-52-M"
    assert _normalize_sku("AR0131S27-05玫红花-S") == "AR0131S27-5-S"
    assert _normalize_sku("SE0025S27-05-07Y") == "SE0025S27-5-7Y"
    assert "HZ5044-BLACK-160" in _sku_variants("HZ5044-Black160")
    # 固定尺码别名、全角/半角、下划线/空格/重复分隔符只归一匹配键，不改展示值
    assert _normalize_sku("DH-YS320-37-2xl") == "YS320-37-XXL"
    assert _normalize_sku("DH-YS208-2-3XL") == "YS208-2-XXXL"
    assert _normalize_sku("ＤＨ－ＹＳ２０８－２－Ｍ") == "YS208-2-M"
    assert _normalize_sku(" DH_YS208 . 2 - M ") == "YS208-2-M"
    assert _normalize_sku("DH-YS208--7-L") == "YS208-7-L"


def test_purchase_item_resolver_uses_unique_normalized_match() -> None:
    resolver = _PurchaseItemResolver([
        ("PO260916029", "DH-YSS509-23-S", 1),
        ("PO260813010", "XM0018S27-03-10Y", 2),
        ("PO260813010", "XM0018S27-03-12Y", 3),
    ])
    assert resolver.resolve("po260916029", "YSS509-23-S") == 1
    assert resolver.resolve(
        "PO260813010", "XM0018S27", "XM0018S27-03紫色叶子-10Y",
    ) == 2
    assert resolver.resolve("PO260916029", "UNKNOWN") is None


def test_purchase_item_resolver_skips_ambiguous_normalized_match() -> None:
    resolver = _PurchaseItemResolver([
        ("PO1", "DH-YSS509-23-S", 1),
        ("PO1", "YSS509-23-S", 2),
    ])
    assert resolver.resolve("PO1", "YSS509-23-S") == 2  # exact wins
    resolver = _PurchaseItemResolver([
        ("PO2", "DH-YSS509-23-S", 1),
        ("PO2", "20-YSS509-23-S", 2),
    ])
    assert resolver.resolve("PO2", "YSS509-23-S") is None


class _ResolverQueryTarget:
    """记录 _purchase_item_resolver 发出的 SQL，便于锁定取数口径。"""

    def __init__(self) -> None:
        self.queries: list[str] = []

    def execute(self, query: str, params: tuple = ()) -> "_FakeResult":
        self.queries.append(query)
        return _FakeResult([])


def test_purchase_item_resolver_prefers_non_empty_sku_identifier_row() -> None:
    """同一 sku 多行时识别码为空的行不能排在前面，否则会丢掉非空识别码。"""
    target = _ResolverQueryTarget()
    _purchase_item_resolver(target, ["PO1"])
    # 第一条是采购行取数 SQL（第二条是别名表）；跨行 SQL 先压平空白再比对。
    first_query = re.sub(r"\s+", " ", target.queries[0])
    assert (
        "ORDER BY (NULLIF(TRIM(am.sku_identifier), '') IS NULL), "
        "am.product_sku_id"
    ) in first_query


def test_product_name_normalization_keeps_chinese_colour_words() -> None:
    assert _normalize_product_name("XMS2090粉色美人鱼120") == "XMS2090粉色美人鱼120"
    assert _normalize_product_name("YSG633-09深紫色底花卉-10Y") == (
        "YSG63309深紫色底花卉10Y"
    )
    assert _style_product_candidate(
        "XMS2090粉色美人鱼120", "XMS2090粉色美人鱼",
    ) == "XMS2090粉色美人鱼120"
    assert _style_product_candidate(
        "EQ028-Black1-150", "EQ028黑色",
    ) == "EQ028黑色150"
    assert _style_conflict(
        "XMS602-CuteStrawberry-150", "BL8003蓝花",
    )
    assert _style_conflict(
        "DH-YSS563-14-20W", "YSS563-01军绿色花14W",
    )


def test_resolver_links_product_name_and_reports_conflicts() -> None:
    resolver = _PurchaseItemResolver([
        ("PO1", "XMS2090-PinkMermaid-120", 1, "XMS2090粉色美人鱼120"),
        ("PO1", "EQ028-Black-150", 2, "EQ028黑色150"),
        ("PO1", "BL8003-BlueFlower-150", 3, "BL8003蓝花150"),
        ("PO1", "DH-YSS563-01-20W", 4, "YSS563-01军绿色花20W"),
    ])
    result = resolver.resolve_link(
        "PO1", "XMS2090粉色美人鱼120", "XMS2090粉色美人鱼",
    )
    assert result.purchase_order_item_id == 1
    assert result.link_status == "linked_product_name"
    assert result.match_method == "product_name"

    result = resolver.resolve_link("PO1", "EQ028-Black1-150", "EQ028黑色")
    assert result.purchase_order_item_id == 2
    assert result.link_status == "linked_product_name"

    result = resolver.resolve_link(
        "PO1", "XMS602-CuteStrawberry-150", "BL8003蓝花",
    )
    assert result.purchase_order_item_id is None
    assert result.link_status == "unlinked_style_conflict"

    result = resolver.resolve_link(
        "PO1", "DH-YSS563-14-20W", "YSS563-01军绿色花14W",
    )
    assert result.purchase_order_item_id is None
    assert result.link_status == "unlinked_style_conflict"


def test_resolver_uses_supplier_alias_only_when_unique() -> None:
    resolver = _PurchaseItemResolver(
        [("PO1", "EQ028-BLACK-150", 2, "EQ028黑色150")],
        [("S1", "sku", "EQ028-BLACK1-150", "EQ028-BLACK-150")],
    )
    result = resolver.resolve_link("PO1", "EQ028-Black1-150", "", "S1")
    assert result.purchase_order_item_id == 2
    assert result.link_status == "linked_alias"
    assert result.match_method == "alias"
    assert resolver.resolve_link("PO1", "EQ028-Black1-150", "", "S2").link_status == (
        "unlinked_sku_not_in_po"
    )


def test_resolver_maps_sku_identifier_variants_uniquely() -> None:
    """供应商写数字色号识别码，采购行 SKU 是英文色名：按识别码唯一归属。"""
    resolver = _PurchaseItemResolver([
        ("PO1", "DH-YS208-White-M", 1, "YS208白色M", "YS208-2-M"),
        ("PO1", "DH-YS208-Deep Green-L", 2, "YS208深绿L", "YS208-7-L"),
        ("PO1", "20-YS320-Orange-XXL", 3, "YS320-37橙色大花朵-XXL", "YS320-37-XXL"),
        ("PO1", "20-YS320-Blue-S", 4, "YS320-05蓝色-S", "YS320-05-S"),
    ])
    cases = {
        "DH-YS208-2-M": 1,             # 数字色号 ↔ 英文色名（店铺前缀 DH-）
        "DH-YS208--7-L": 2,            # 重复分隔符
        "DH-YS320-37-2xl": 3,          # 小写 + 2XL→XXL 尺码别名
        "ＤＨ－ＹＳ２０８－２－Ｍ": 1,   # 全角字母/数字/连字符
        "DH-YS320-5-S": 4,             # 色号前导零 05→5 + 20- 前缀
    }
    for raw, expected in cases.items():
        result = resolver.resolve_link("PO1", raw)
        assert result.purchase_order_item_id == expected, raw
        assert result.link_status == "linked_sku_identifier", raw
        assert result.match_method == "sku_identifier", raw


def test_resolver_sku_identifier_ambiguous_or_non_matching_stays_unlinked() -> None:
    resolver = _PurchaseItemResolver([
        ("PO1", "DH-YS208-White-M", 1, "YS208白色M", "YS208-2-M"),
        ("PO1", "DH-YS208-White-M-1", 2, "YS208白色M", "YS208-2-M"),
        ("PO1", "DH-YS208-Purple-4XL", 3, "YS208紫色4XL", "YS208-28-4XL"),
        ("PO1", "DH-YS208-Black-XL", 4, "YS208黑色XL", "YS208-1-XL"),
        ("PO1", "20-YS320-20-XXL", 5, "YS320-20墨绿-XXL", "YS320-20-XXL"),
    ])
    # 同一采购单两行识别码相同 → 歧义，不猜
    result = resolver.resolve_link("PO1", "DH-YS208-2-M")
    assert result.purchase_order_item_id is None
    assert result.link_status == "unlinked_ambiguous"

    # 尺码写错（ZXL）：识别码对不上，不能模糊匹配
    result = resolver.resolve_link("PO1", "DH-YS208-28-ZXL", "YS208-28紫色")
    assert result.purchase_order_item_id is None
    assert result.link_status == "unlinked_sku_not_in_po"

    # 缺色号（DH-YS208-XL）：不在采购单里，留人工处理
    result = resolver.resolve_link("PO1", "DH-YS208-XL", "YS208-1黑色")
    assert result.purchase_order_item_id is None
    assert result.link_status == "unlinked_sku_not_in_po"

    # SKU 色号 21 与款式名色号 20 冲突、且本单没有该识别码 → 保持冲突不关联
    result = resolver.resolve_link("PO1", "DH-YS320-21-L", "YS320-20墨绿")
    assert result.purchase_order_item_id is None
    assert result.link_status == "unlinked_style_conflict"


def test_resolver_explains_missing_po_and_missing_sku() -> None:
    resolver = _PurchaseItemResolver([("PO1", "A-1", 1, "款A1")])
    assert resolver.resolve_link("PO999", "A-1").link_status == "unlinked_missing_po"
    assert resolver.resolve_link("PO1", "", "").link_status == "unlinked_missing_sku"


def test_fact_items_drop_summary_and_zero_quantity_rows() -> None:
    fields = {
        "po": "PO1",
        "items": [
            {"sku": "A", "qty_shipped": 3},
            {"sku": "合计", "qty_shipped": 999},
            {"sku": "B", "qty_shipped": None},
            {"sku": "C", "qty_shipped": "0"},
            {"sku": "备注\n下一行", "qty_shipped": 5},
        ],
    }
    assert _fact_items(fields, None) == [{"sku": "A", "qty_shipped": 3}]


def test_fact_items_drop_blank_sku_subtotal_with_repeated_style() -> None:
    fields = {
        "po": "PO1",
        "items": [
            {"sku": "XM0018S27", "style_name": "XM0018S27-04绿色-10Y",
             "qty_shipped": 25},
            {"sku": "", "style_name": "XM0018S27-04绿色-10Y",
             "qty_shipped": 200},
            {"sku": "", "style_name": "XM0018S27-05蓝色-12Y",
             "qty_shipped": 30},
        ],
    }
    result = _fact_items(fields, None)
    assert [item["qty_shipped"] for item in result] == [25, 30]


def test_fact_items_drop_verbatim_duplicated_rows() -> None:
    # 2026-11-30 生产实例：bots 源把同一提交的 8 行明细原样复制成 16 行，
    # 逐字段完全一致（含 row_index），若不去重会在同单内撞
    # (supplier_shipment_id, source_item_key) 唯一键并卡死水位。
    base = {"sku": "AR0135S27-03蓝色叶子-S", "style_name": "AR0135S27",
            "qty_shipped": 9.0, "row_index": 2}
    fields = {
        "po": "PO260930027",
        "items": [
            dict(base),
            dict(base),
            {**base, "sku": "AR0135S27-03蓝色叶子-M", "qty_shipped": 36.0,
             "row_index": 3},
        ],
    }
    result = _fact_items(fields, None)
    assert len(result) == 2
    assert [item["row_index"] for item in result] == [2, 3]


def test_fact_items_keep_non_identical_repeated_rows() -> None:
    # 同键但字段不完全一致（可能是真实两次发货）不丢行，交给插入侧键去撞。
    fields = {
        "po": "PO1",
        "items": [
            {"sku": "A", "qty_shipped": 9, "row_index": 2},
            {"sku": "A", "qty_shipped": 3, "row_index": 2},
        ],
    }
    assert len(_fact_items(fields, None)) == 2


def test_shipment_items_fall_back_to_matching_document_note() -> None:
    fields = {"po": "PO1", "tracking_no": "SF1"}
    parsed = {"notes": [
        {"po": "PO1", "tracking_no": "OTHER", "items": [{"sku": "X"}]},
        {"po": "PO1", "tracking_no": "SF1", "items": [{"sku": "A"}]},
    ]}
    assert _shipment_items(fields, parsed) == [{"sku": "A"}]


def test_shipment_items_prefer_submission_payload() -> None:
    fields = {"items": [{"sku": "NEW"}]}
    parsed = {"notes": [{"items": [{"sku": "OLD"}]}]}
    assert _shipment_items(fields, parsed) == [{"sku": "NEW"}]


def test_normalize_supplier_code_is_case_and_space_insensitive() -> None:
    assert _normalize_supplier_code(" lf00082 ") == "LF00082"
    assert _normalize_supplier_code(None) == ""


def test_alternate_candidate_unique_item() -> None:
    resolver = _AlternatePoCandidateResolver([
        ("PO2", "LF00082", "auditing", "A-1", "款A", 10),
    ])
    match = resolver.resolve_alternate("PO1", "A-1", "", "lf00082")
    assert match.status == "unique_item"
    assert match.po_sns == ("PO2",)
    assert match.match_method == "exact"
    assert match.candidate_count == 1


def test_alternate_candidate_unique_po() -> None:
    resolver = _AlternatePoCandidateResolver([
        ("PO2", "LF00082", "auditing", "DH-A-1", "款A", 10),
        ("PO2", "LF00082", "auditing", "20-A-1", "款A", 11),
    ])
    match = resolver.resolve_alternate("PO1", "A-1", "", "LF00082")
    assert match.status == "unique_po"
    assert match.po_sns == ("PO2",)
    assert match.match_method == "normalized"
    assert match.candidate_count == 2


def test_alternate_candidate_ambiguous_po_does_not_pick_one() -> None:
    resolver = _AlternatePoCandidateResolver([
        ("PO2", "LF00082", "auditing", "A-1", "款A", 10),
        ("PO3", "LF00082", "auditing", "A-1", "款A", 11),
    ])
    match = resolver.resolve_alternate("PO1", "A-1", "", "LF00082")
    assert match.status == "ambiguous_po"
    assert match.po_sns == ("PO2", "PO3")
    assert match.candidate_count == 2


def test_alternate_candidate_excludes_current_po_other_supplier_and_cancel() -> None:
    resolver = _AlternatePoCandidateResolver([
        ("PO1", "LF00082", "auditing", "A-1", "款A", 10),
        ("PO2", "LF99999", "auditing", "A-1", "款A", 11),
        ("PO3", "LF00082", -1, "A-1", "款A", 12),
    ])
    assert resolver.resolve_alternate("PO1", "A-1", "", "LF00082").status == "none"


def test_alternate_candidate_exact_wins_over_normalized() -> None:
    resolver = _AlternatePoCandidateResolver([
        ("PO2", "LF00082", "auditing", "SKU-1", "款A", 10),
        ("PO3", "LF00082", "auditing", "DH-SKU-1", "款A", 11),
    ])
    match = resolver.resolve_alternate("PO1", "SKU-1", "", "LF00082")
    assert match.status == "unique_item"
    assert match.po_sns == ("PO2",)
    assert match.match_method == "exact"


def test_alternate_candidate_uses_alias_and_product_name() -> None:
    alias_resolver = _AlternatePoCandidateResolver(
        [("PO2", "LF00082", "auditing", "EQ028-BLACK-150", "EQ028黑色150", 10)],
        [("LF00082", "sku", "EQ028-BLACK1-150", "EQ028-BLACK-150")],
    )
    match = alias_resolver.resolve_alternate(
        "PO1", "EQ028-Black1-150", "", "LF00082",
    )
    assert match.status == "unique_item"
    assert match.match_method == "alias"

    product_resolver = _AlternatePoCandidateResolver([
        ("PO2", "LF00082", "auditing", "XMS2090-PinkMermaid-120",
         "XMS2090粉色美人鱼120", 10),
    ])
    match = product_resolver.resolve_alternate(
        "PO1", "XMS2090粉色美人鱼120", "XMS2090粉色美人鱼", "LF00082",
    )
    assert match.status == "unique_item"
    assert match.match_method == "product_name"


def test_alternate_candidate_requires_supplier_and_sku_or_style() -> None:
    resolver = _AlternatePoCandidateResolver([
        ("PO2", "LF00082", "auditing", "A-1", "款A", 10),
    ])
    assert resolver.resolve_alternate("PO1", "A-1", "", "").status == "none"
    assert resolver.resolve_alternate("PO1", "", "", "LF00082").status == "none"


def test_alternate_candidate_does_not_change_ownership_resolution() -> None:
    rows = [("PO1", "A-1", 1, "款A")]
    ownership = _PurchaseItemResolver(rows)
    candidates = _AlternatePoCandidateResolver([
        ("PO2", "LF00082", "auditing", "A-1", "款A", 2),
    ])
    before = ownership.resolve_link("PO1", "A-1")
    candidates.resolve_alternate("PO1", "A-1", "", "LF00082")
    after = ownership.resolve_link("PO1", "A-1")
    assert before == after
    assert after.purchase_order_item_id == 1


class _FakeSource:
    """只记录每次取数上限，返回预先准备好的窗口。"""

    def __init__(self, windows: list[list[dict[str, object]]]) -> None:
        self._windows = list(windows)
        self.limits: list[int] = []

    def execute(self, query: str, params: tuple) -> "_FakeResult":
        self.limits.append(int(params[-1]))
        window = self._windows.pop(0) if self._windows else []
        limit = int(params[-1])
        return _FakeResult(window[:limit])


class _FakeResult:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[dict[str, object]]:
        return self._rows


def test_fetch_source_rows_grows_window_when_batch_is_full() -> None:
    """同时间戳的行超过 batch_size 时，必须放大上限，否则水位永远推不过去。"""
    from sync_company_bots_shipments import _fetch_source_rows

    window = [{"id": str(index)} for index in range(950)]
    source = _FakeSource([window, window])
    rows, first_limit = _fetch_source_rows(
        source, "SELECT 1 LIMIT %s", [], batch_size=500, full=False,
    )
    assert first_limit == 500
    assert source.limits == [500, 2000]
    assert len(rows) == 950


def test_fetch_source_rows_stops_when_window_not_full() -> None:
    from sync_company_bots_shipments import _fetch_source_rows

    source = _FakeSource([[{"id": "a"}, {"id": "b"}], [{"id": "a"}, {"id": "b"}]])
    rows, first_limit = _fetch_source_rows(
        source, "SELECT 1 LIMIT %s", ["param"], batch_size=500, full=False,
    )
    assert first_limit == 500
    assert source.limits == [500]
    assert [row["id"] for row in rows] == ["a", "b"]


def test_fetch_source_rows_caps_the_backlog() -> None:
    """超过上限时明确报错，让人跑 --full，而不是默默只同步一部分。"""
    from sync_company_bots_shipments import CATCHUP_MAX_ROWS, _fetch_source_rows

    full_window = [{"id": str(index)} for index in range(CATCHUP_MAX_ROWS)]
    source = _FakeSource([full_window] * 6)

    try:
        _fetch_source_rows(source, "SELECT 1 LIMIT %s", [], batch_size=500, full=False)
    except RuntimeError as error:
        assert "--full" in str(error)
    else:
        raise AssertionError("backlog above the cap must fail loudly")
