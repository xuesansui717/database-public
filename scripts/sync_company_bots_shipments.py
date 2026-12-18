"""Incrementally copy bot-owned supplier shipments into company_data facts."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterator, NamedTuple

import psycopg
from psycopg.types.json import Jsonb

from check_connection import database_connection
from source_db import company_bots_source_connection, company_bots_source_settings


DEFAULT_OVERLAP_MINUTES = 10
DEFAULT_BATCH_SIZE = 500
# 单轮最多取多少行：正常增量远低于这个数；只有同时间戳堆积的行特别多时才会被放大。
CATCHUP_MAX_ROWS = 100_000

# 源库物理删除/去重重编号后的软删标记。见迁移 147。
DELETION_REASON_SOURCE_MISSING = "source_missing"
DELETION_COLUMNS = ("is_current", "deleted_at", "deleted_reason")
# 单轮软删占当前行数的比例上限。源库权限/RLS 异常返回空集或极少行时，
# 不能让仓库把正常单据整批标成删除；超过阈值必须人工用对账工具 --apply。
DEFAULT_MAX_DELETE_RATIO = 0.25


SOURCE_APPLICATION_NAME = "company-data-supplier-shipment-sync"


def _source_settings(environ: dict[str, str] | None = None) -> dict[str, object]:
    return company_bots_source_settings(SOURCE_APPLICATION_NAME, environ)


@contextmanager
def source_connection() -> Iterator[psycopg.Connection]:
    with company_bots_source_connection(SOURCE_APPLICATION_NAME) as connection:
        yield connection


def _payload_hash(row: dict[str, Any]) -> str:
    value = {
        key: row.get(key)
        for key in (
            "id", "org_id", "service_id", "supplier_id", "chat_id",
            "submitted_by", "source_message_id", "status", "fields",
            "warnings", "created_at", "updated_at",
        )
    }
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()
    ).hexdigest()


_DATE_TEXT_RE = re.compile(r"^(\d{4,5})[./\-](\d{1,2})[./\-](\d{1,2})$")
_SUMMARY_HINTS = ("合计", "总计", "小计", "共计", "备注", "说明")
_SKU_SPLIT_RE = re.compile(r"[./\s_]+")
# 领星识别码/供应商送货单里常见的固定尺码别名；与机器人侧 _SIZE_ALIASES 一致。
_SKU_SIZE_ALIASES = {"2XL": "XXL", "3XL": "XXXL", "4XL": "XXXXL", "5XL": "XXXXXL"}


def _nfkc(value: Any) -> str:
    """Fold full-width letters/digits/punctuation to half-width for matching."""
    return unicodedata.normalize("NFKC", str(value or ""))


def _date(value: Any):
    """Parse the date spellings suppliers actually type into delivery notes.

    The old ``fromisoformat``-only parser silently turned ``2026.10.31`` and
    ``2026/10/9`` into NULL, which made those shipments disappear from
    date-based digests.  Keep this tolerant parser local so the data-platform
    sync does not depend on bot-side code.
    """
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not text:
        return None
    normalized = text.replace("年", "-").replace("月", "-").replace("日", "")
    match = _DATE_TEXT_RE.fullmatch(normalized)
    if match:
        year_text, month_text, day_text = match.groups()
        if len(year_text) == 5:
            # Supplier typo: 22026/10/21.  Accept it only when dropping the
            # leading duplicate digit yields a plausible four-digit year.
            if year_text[0] != "2":
                return None
            year_text = year_text[1:]
        try:
            parsed = date(int(year_text), int(month_text), int(day_text))
        except ValueError:
            return None
        return parsed if 2000 <= parsed.year <= 2100 else None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.date() if 2000 <= parsed.year <= 2100 else None


def _number(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value).strip().replace(",", ""))
    except (TypeError, ValueError):
        return None


def _normalize_po(value: Any) -> str:
    """Normalize common purchase-order typos without inventing a new PO."""
    text = str(value or "").strip().upper()
    text = re.sub(r"^P0(?=\d)", "PO", text)
    match = re.match(r"^(PO\d{9})", text)
    return match.group(1) if match else text


def _normalize_supplier_code(value: Any) -> str:
    """Compare supplier codes case-insensitively; never use Chinese names."""
    return str(value or "").strip().upper()


def _normalize_sku(value: Any) -> str:
    """Normalize supplier SKU spellings for matching only, never for display."""
    # 唯一与机器人 _norm 的口径分歧：这里把空格折成 '-' 参与分段，
    # 机器人侧则直接删空格（见 shipment_validation._norm 注释），方向更保守。
    text = _nfkc(value).strip().upper()
    text = re.sub(r"[一-鿿]+", "", text)
    text = _SKU_SPLIT_RE.sub("-", text)
    text = re.sub(r"^(?:DH|20)-", "", text)
    parts: list[str] = []
    for part in (item for item in text.split("-") if item):
        match = re.fullmatch(r"0*(\d+)([A-Z]*)", part)
        if match:
            part = str(int(match.group(1))) + match.group(2)
        part = _SKU_SIZE_ALIASES.get(part, part)
        parts.append(part)
    return "-".join(parts)


def _sku_variants(value: Any) -> tuple[str, ...]:
    normalized = _normalize_sku(value)
    if not normalized:
        return ()
    variants = [normalized]
    split_trailing_size = re.sub(r"([A-Z]+)(\d+)$", r"\1-\2", normalized)
    if split_trailing_size != normalized:
        variants.append(split_trailing_size)
    return tuple(dict.fromkeys(variants))


# Buyer product names include the size, while style_name often omits it.
# Match only after removing separators so "YSG633-09...-10Y" and
# "YSG633-09...10Y" are the same key; Chinese colour words are preserved.
_TRAILING_SIZE_RE = re.compile(
    r"(?:[- ]|(?<=[一-鿿]))(\d{1,3}[A-Z]{0,2}|[SMLX]{1,3})$",
    re.IGNORECASE,
)


def _normalize_product_name(value: Any) -> str:
    text = _nfkc(value).strip().upper()
    return re.sub(r"[\s./_\-]+", "", text)


def _trailing_size(value: Any) -> str:
    match = _TRAILING_SIZE_RE.search(_nfkc(value).strip())
    return match.group(1) if match else ""


def _strip_trailing_size(value: Any) -> str:
    text = _nfkc(value).strip()
    match = _TRAILING_SIZE_RE.search(text)
    if not match:
        return text
    return text[:match.start()].strip(" -")


def _style_code(value: Any) -> str:
    text = _nfkc(value).strip().upper()
    text = re.sub(r"^(?:DH|20)-", "", text)
    match = re.match(r"^([A-Z0-9]+?)(?=[一-鿿]|[-/]|$)", text)
    return match.group(1) if match else ""


def _color_code(value: Any) -> str:
    text = _nfkc(value).strip().upper()
    text = re.sub(r"^(?:DH|20)-", "", text)
    style = re.match(r"^([A-Z0-9]+?)(?=[一-鿿]|[-/]|$)", text)
    if not style:
        return ""
    rest = text[style.end():]
    match = re.match(r"^[- ]?(\d{1,3})(?=[一-鿿]|[-/]|$)", rest)
    return str(int(match.group(1))) if match else ""


def _style_conflict(raw_sku: Any, style_name: Any) -> bool:
    """True when the SKU and style name point at different styles/colours."""
    raw_text = str(raw_sku or "").strip()
    style_text = str(style_name or "").strip()
    if not raw_text or not style_text:
        return False
    raw_code = _style_code(raw_text)
    style_code = _style_code(style_text)
    if raw_code and style_code and raw_code != style_code:
        return True
    raw_color = _color_code(raw_text)
    style_color = _color_code(style_text)
    return bool(raw_color and style_color and raw_color != style_color)


def _style_product_candidate(raw_sku: Any, style_name: Any) -> str:
    """Build a product-name key from style_name plus the SKU's size.

    This handles suppliers who put a Chinese product name in the SKU column
    (``XMS2090粉色美人鱼120``) or use a colour alias (``EQ028-Black1-150``
    with style ``EQ028黑色``).  Conflicting style/colour codes are rejected
    instead of guessing.
    """
    raw_text = str(raw_sku or "").strip()
    style_text = str(style_name or "").strip()
    if not raw_text or not style_text or _style_conflict(raw_text, style_text):
        return ""
    size = _trailing_size(raw_text)
    style_base = _strip_trailing_size(style_text)
    if not size or not style_base:
        return ""
    return _normalize_product_name(style_base + size)


class LinkResult(NamedTuple):
    purchase_order_item_id: int | None
    link_status: str
    link_reason: str
    match_method: str


def _looks_like_summary(item: dict[str, Any]) -> bool:
    text = f"{item.get('sku') or ''}|{item.get('style_name') or ''}"
    return "\n" in text or any(hint in text for hint in _SUMMARY_HINTS)


def _is_fact_item(item: dict[str, Any]) -> bool:
    """Only positive, non-total lines become shipment facts."""
    if not isinstance(item, dict) or _looks_like_summary(item):
        return False
    quantity = _number(item.get("qty_shipped"))
    return quantity is not None and quantity > 0


def _item_identity(item: dict[str, Any]) -> str:
    """Canonical JSON identity used to drop verbatim-duplicated source rows."""
    return json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)


def _fact_items(fields: dict[str, Any], parsed_payload: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen_styles: set[str] = set()
    seen_identities: set[str] = set()
    for item in _shipment_items(fields, parsed_payload):
        if not _is_fact_item(item):
            continue
        sku = str(item.get("sku") or "").strip()
        style = str(item.get("style_name") or "").strip().casefold()
        # 空 SKU + 重复款名通常是 Excel 的颜色/整单小计行（如 200 件合计），
        # 不能当成又发了一次货。只有当空 SKU 行是首次出现的款才保留。
        if not sku and style and style in seen_styles:
            continue
        if style:
            seen_styles.add(style)
        # 2026-11-30 实测：bots 源库把同一提交的 items 原样复制成两倍
        # （8 行变 16 行、逐字段完全一致），导致同单内 source_item_key 重复、
        # 明细插入撞唯一键且失败不推进水位，5 分钟一班的任务被同一条毒数据
        # 卡死并每轮告警。逐字节重复的行不携带任何信息，直接丢弃；
        # 字段不完全一致的重复（可能是真实两次发货）仍保留，由插入侧键去撞兜底。
        identity = _item_identity(item)
        if identity in seen_identities:
            continue
        seen_identities.add(identity)
        result.append(item)
    return result


def _item_key(item: dict[str, Any], index: int) -> str:
    row_index = item.get("row_index")
    if row_index not in (None, ""):
        return f"row:{row_index}"
    identity = json.dumps(
        {key: item.get(key) for key in ("sku", "style_name", "box_no", "qty_shipped")},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return f"item:{index}:{hashlib.sha256(identity.encode()).hexdigest()[:16]}"


def _shipment_items(fields: dict[str, Any], parsed_payload: Any) -> list[dict[str, Any]]:
    direct = fields.get("items") or []
    if direct:
        return [item for item in direct if isinstance(item, dict)]
    if not isinstance(parsed_payload, dict):
        return []
    po = str(fields.get("po") or "").strip()
    tracking = str(fields.get("tracking_no") or "").strip()
    for note in parsed_payload.get("notes") or []:
        if not isinstance(note, dict):
            continue
        if str(note.get("po") or "").strip() != po:
            continue
        if tracking and str(note.get("tracking_no") or "").strip() != tracking:
            continue
        return [item for item in note.get("items") or [] if isinstance(item, dict)]
    return []


class _PurchaseItemResolver:
    """Resolve a shipped line to one current purchase item, or leave it NULL.

    Exact match wins.  If the supplier wrote ``YSS509-23-S`` while the purchase
    order says ``DH-YSS509-23-S`` (or supplied the style code in the SKU column
    and the full size/colour in ``style_name``), a normalized variant is used
    only when it identifies exactly one purchase item.  Ambiguous matches stay
    unlinked rather than silently inflating another SKU.

    Product-name matching is deliberately last and only exact after
    normalization.  It catches Chinese colour names such as
    ``XMS2090粉色美人鱼120`` and colour aliases such as ``EQ028-Black1-150``
    without falling back to fuzzy matching.  Conflicting style/colour codes
    remain unlinked for human review.
    """

    def __init__(
        self,
        rows: (
            list[tuple[str, str, int]]
            | list[tuple[str, str, int, str]]
            | list[tuple[str, str, int, str, str]]
        ),
        aliases: list[tuple[str, str, str, str]] | None = None,
    ) -> None:
        self._exact: dict[tuple[str, str], int | None] = {}
        self._normalized: dict[tuple[str, str], int | None] = {}
        self._identifiers: dict[tuple[str, str], int | None] = {}
        self._product_names: dict[tuple[str, str], int | None] = {}
        self._purchase_orders: set[str] = set()
        for row in rows:
            normalized_po = _normalize_po(row[0])
            if not normalized_po:
                continue
            self._purchase_orders.add(normalized_po)
            sku = str(row[1] or "")
            item_id = int(row[2])
            product_name = str((row[3] if len(row) > 3 else "") or "")
            sku_identifier = str((row[4] if len(row) > 4 else "") or "")
            self._remember(self._exact, (normalized_po, sku), item_id)
            for variant in _sku_variants(sku):
                self._remember(self._normalized, (normalized_po, variant), item_id)
            for variant in _sku_variants(sku_identifier):
                self._remember(self._identifiers, (normalized_po, variant), item_id)
            product_key = _normalize_product_name(product_name)
            if product_key:
                self._remember(
                    self._product_names, (normalized_po, product_key), item_id,
                )

        self._aliases: dict[tuple[str, str, str], set[str]] = {}
        for row in aliases or []:
            supplier_id, alias_kind, normalized_value, canonical_sku = row[:4]
            key = (
                str(supplier_id or ""),
                str(alias_kind or ""),
                str(normalized_value or ""),
            )
            self._aliases.setdefault(key, set()).add(_normalize_sku(canonical_sku))

    @staticmethod
    def _remember(
        mapping: dict[tuple[str, str], int | None],
        key: tuple[str, str],
        item_id: int,
    ) -> None:
        current = mapping.get(key)
        if current is None:
            if key in mapping:
                return  # already known ambiguous
            mapping[key] = item_id
        elif current != item_id:
            mapping[key] = None

    def _alias_candidates(self, supplier_id: Any, value: Any) -> set[str]:
        normalized = _normalize_sku(value)
        if not normalized:
            return set()
        for owner in (str(supplier_id or ""), ""):
            for alias_kind in ("sku", "style"):
                candidates = self._aliases.get((owner, alias_kind, normalized))
                if candidates:
                    return candidates
        return set()

    def resolve_link(
        self,
        po: Any,
        sku: Any,
        style_name: Any = "",
        supplier_id: Any = "",
    ) -> LinkResult:
        normalized_po = _normalize_po(po)
        if not normalized_po:
            return LinkResult(None, "unlinked_missing_po", "采购单号为空", "")
        if normalized_po not in self._purchase_orders:
            return LinkResult(
                None, "unlinked_missing_po",
                "采购单号不在当前采购数据中，需确认是否已同步或填错",
                "",
            )

        raw_sku = str(sku or "").strip()
        style = str(style_name or "").strip()
        if not raw_sku and not style:
            return LinkResult(
                None, "unlinked_missing_sku", "送货明细没有 SKU 或款式名", "",
            )

        exact = self._exact.get((normalized_po, raw_sku))
        if exact:
            return LinkResult(exact, "linked_exact", "", "exact")

        ambiguous = False
        for value in (raw_sku, style):
            if not value:
                continue
            for variant in _sku_variants(value):
                key = (normalized_po, variant)
                if key not in self._normalized:
                    continue
                item_id = self._normalized[key]
                if item_id:
                    return LinkResult(
                        item_id, "linked_normalized", "", "normalized",
                    )
                ambiguous = True

        for value in (raw_sku, style):
            for canonical_sku in self._alias_candidates(supplier_id, value):
                for variant in _sku_variants(canonical_sku):
                    key = (normalized_po, variant)
                    if key not in self._normalized:
                        continue
                    item_id = self._normalized[key]
                    if item_id:
                        return LinkResult(
                            item_id, "linked_alias", "", "alias",
                        )
                    ambiguous = True

        # 领星识别码（工厂码-色号-尺码）是 SKU 三要素的权威编码。供应商常写
        # 数字色号识别码（DH-YS208-2-M），采购行 SKU 却是英文色名
        # （DH-YS208-White-M）；规范化后与采购行识别码唯一相等才归属。
        for variant in _sku_variants(raw_sku):
            key = (normalized_po, variant)
            if key not in self._identifiers:
                continue
            item_id = self._identifiers[key]
            if item_id:
                return LinkResult(
                    item_id, "linked_sku_identifier", "", "sku_identifier",
                )
            ambiguous = True

        product_keys = [key for key in (
            _normalize_product_name(raw_sku),
            _style_product_candidate(raw_sku, style),
        ) if key]
        for product_key in dict.fromkeys(product_keys):
            key = (normalized_po, product_key)
            if key not in self._product_names:
                continue
            item_id = self._product_names[key]
            if item_id:
                return LinkResult(
                    item_id, "linked_product_name", "", "product_name",
                )
            ambiguous = True

        if _style_conflict(raw_sku, style):
            return LinkResult(
                None, "unlinked_style_conflict",
                "SKU 与款式名指向不同款式或颜色，需人工确认",
                "",
            )
        if ambiguous:
            return LinkResult(
                None, "unlinked_ambiguous",
                "存在多个可匹配的采购明细，未自动归属",
                "",
            )
        return LinkResult(
            None, "unlinked_sku_not_in_po",
            "采购单中找不到对应 SKU/款式，可能是样品单、漏下单或送错单",
            "",
        )

    def resolve(
        self,
        po: Any,
        sku: Any,
        style_name: Any = "",
        supplier_id: Any = "",
    ) -> int | None:
        return self.resolve_link(po, sku, style_name, supplier_id).purchase_order_item_id


class AlternatePoMatch(NamedTuple):
    status: str
    po_sns: tuple[str, ...]
    match_method: str
    candidate_count: int


class _AlternatePoCandidateResolver:
    """Find the same supplier's other purchase orders for an unlinked line.

    This is deliberately independent of :class:`_PurchaseItemResolver`.  It only
    produces diagnostic evidence and never changes ``purchase_order_item_id``.
    A candidate is returned only when the SKU/style evidence is unique or when
    all evidence lands on one purchase order; multiple POs stay ambiguous.
    """

    def __init__(
        self,
        rows: list[tuple[str, str, Any, str, str, int]],
        aliases: list[tuple[str, str, str, str]] | None = None,
    ) -> None:
        self._exact: dict[tuple[str, str], set[tuple[str, int]]] = {}
        self._normalized: dict[tuple[str, str], set[tuple[str, int]]] = {}
        self._product_names: dict[tuple[str, str], set[tuple[str, int]]] = {}
        for row in rows:
            po = _normalize_po(row[0])
            supplier_code = _normalize_supplier_code(row[1])
            status = str(row[2] if len(row) > 2 else "").strip()
            sku = str(row[3] if len(row) > 3 else "").strip()
            product_name = str((row[4] if len(row) > 4 else "") or "")
            item_id = int(row[5])
            if not po or not supplier_code or status == "-1":
                continue
            if sku:
                self._remember(self._exact, (supplier_code, sku), po, item_id)
            for variant in _sku_variants(sku):
                self._remember(
                    self._normalized, (supplier_code, variant), po, item_id,
                )
            product_key = _normalize_product_name(product_name)
            if product_key:
                self._remember(
                    self._product_names,
                    (supplier_code, product_key),
                    po,
                    item_id,
                )

        self._aliases: dict[tuple[str, str, str], set[str]] = {}
        for row in aliases or []:
            supplier_code, alias_kind, normalized_value, canonical_sku = row[:4]
            key = (
                _normalize_supplier_code(supplier_code),
                str(alias_kind or ""),
                str(normalized_value or ""),
            )
            self._aliases.setdefault(key, set()).add(_normalize_sku(canonical_sku))

    @staticmethod
    def _remember(
        mapping: dict[tuple[str, str], set[tuple[str, int]]],
        key: tuple[str, str],
        po: str,
        item_id: int,
    ) -> None:
        mapping.setdefault(key, set()).add((po, item_id))

    def _alias_candidates(self, supplier_code: str, value: Any) -> set[str]:
        normalized = _normalize_sku(value)
        if not normalized:
            return set()
        for owner in (supplier_code, ""):
            for alias_kind in ("sku", "style"):
                candidates = self._aliases.get((owner, alias_kind, normalized))
                if candidates:
                    return candidates
        return set()

    @staticmethod
    def _candidates(
        mapping: dict[tuple[str, str], set[tuple[str, int]]],
        supplier_code: str,
        keys: tuple[str, ...] | list[str],
        current_po: str,
    ) -> set[tuple[str, int]]:
        result: set[tuple[str, int]] = set()
        for key in keys:
            result.update(mapping.get((supplier_code, key), set()))
        return {
            (po, item_id)
            for po, item_id in result
            if po and po != current_po
        }

    @staticmethod
    def _pack(
        candidates: set[tuple[str, int]], match_method: str,
    ) -> AlternatePoMatch:
        item_ids = {item_id for _, item_id in candidates}
        po_sns = sorted({po for po, _ in candidates})
        if len(item_ids) == 1:
            status = "unique_item"
        elif len(po_sns) == 1:
            status = "unique_po"
        else:
            status = "ambiguous_po"
        return AlternatePoMatch(status, tuple(po_sns), match_method, len(item_ids))

    def resolve_alternate(
        self,
        po: Any,
        sku: Any,
        style_name: Any = "",
        supplier_code: Any = "",
    ) -> AlternatePoMatch:
        current_po = _normalize_po(po)
        code = _normalize_supplier_code(supplier_code)
        raw_sku = str(sku or "").strip()
        style = str(style_name or "").strip()
        if not code or (not raw_sku and not style):
            return AlternatePoMatch("none", (), "", 0)

        candidates = self._candidates(
            self._exact, code, (raw_sku,) if raw_sku else (), current_po,
        )
        if candidates:
            return self._pack(candidates, "exact")

        normalized_keys: list[str] = []
        for value in (raw_sku, style):
            if value:
                normalized_keys.extend(_sku_variants(value))
        candidates = self._candidates(
            self._normalized, code, normalized_keys, current_po,
        )
        if candidates:
            return self._pack(candidates, "normalized")

        alias_keys: list[str] = []
        for value in (raw_sku, style):
            for canonical_sku in self._alias_candidates(code, value):
                alias_keys.extend(_sku_variants(canonical_sku))
        candidates = self._candidates(
            self._normalized, code, alias_keys, current_po,
        )
        if candidates:
            return self._pack(candidates, "alias")

        product_keys = [
            key for key in (
                _normalize_product_name(raw_sku),
                _style_product_candidate(raw_sku, style),
            ) if key
        ]
        candidates = self._candidates(
            self._product_names, code, list(dict.fromkeys(product_keys)), current_po,
        )
        if candidates:
            return self._pack(candidates, "product_name")

        return AlternatePoMatch("none", (), "", 0)


def _purchase_item_resolver(target, order_sns: list[str]) -> _PurchaseItemResolver:
    if not order_sns:
        return _PurchaseItemResolver([])
    try:
        rows = target.execute(
            """
            SELECT po.order_sn, i.sku, i.product_name, i.purchase_order_item_id,
                   COALESCE(m.sku_identifier, '')
            FROM dwd.fact_purchase_order AS po
            JOIN dwd.fact_purchase_order_item AS i USING (purchase_order_id)
            LEFT JOIN LATERAL (
                SELECT NULLIF(TRIM(am.sku_identifier), '') AS sku_identifier
                FROM ads.sku_master AS am
                WHERE am.sku = i.sku
                -- 识别码为空的行排后面，避免最低 product_sku_id 恰好
                -- 识别码为空时，把另一行的非空识别码丢掉。
                ORDER BY (NULLIF(TRIM(am.sku_identifier), '') IS NULL),
                         am.product_sku_id
                LIMIT 1
            ) AS m ON TRUE
            WHERE i.is_current AND COALESCE(i.is_delete, 0) = 0
              AND po.order_sn = ANY(%s)
            """,
            (order_sns,),
        ).fetchall()
    except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
        # Allows the script to run before ads.sku_master (migration 136) exists.
        target.rollback()
        rows = target.execute(
            """
            SELECT po.order_sn, i.sku, i.product_name, i.purchase_order_item_id
            FROM dwd.fact_purchase_order AS po
            JOIN dwd.fact_purchase_order_item AS i USING (purchase_order_id)
            WHERE i.is_current AND COALESCE(i.is_delete, 0) = 0
              AND po.order_sn = ANY(%s)
            """,
            (order_sns,),
        ).fetchall()
    try:
        aliases = target.execute(
            """
            SELECT supplier_id, alias_kind, normalized_value, canonical_sku
            FROM dwd.supplier_link_alias
            WHERE enabled
            """
        ).fetchall()
    except psycopg.errors.UndefinedTable:
        # Allows the script to run before migration 088 is applied; once the
        # migration exists, aliases are read normally.
        target.rollback()
        aliases = []
    return _PurchaseItemResolver(
        [
            (
                str(row[0]), str(row[1] or ""), int(row[3]), str(row[2] or ""),
                str((row[4] if len(row) > 4 else "") or ""),
            )
            for row in rows
        ],
        [
            (str(row[0] or ""), str(row[1] or ""), str(row[2] or ""), str(row[3] or ""))
            for row in aliases
        ],
    )


def _alternate_candidate_resolver(
    target, supplier_codes: list[str],
) -> _AlternatePoCandidateResolver:
    codes = sorted({
        _normalize_supplier_code(code) for code in supplier_codes
        if _normalize_supplier_code(code)
    })
    if not codes:
        return _AlternatePoCandidateResolver([])
    rows = target.execute(
        """
        SELECT po.order_sn, po.supplier_name AS supplier_code, po.status,
               i.sku, i.product_name, i.purchase_order_item_id
        FROM dwd.fact_purchase_order AS po
        JOIN dwd.fact_purchase_order_item AS i USING (purchase_order_id)
        WHERE i.is_current AND COALESCE(i.is_delete, 0) = 0
          AND upper(trim(po.supplier_name)) = ANY(%s)
        """,
        (codes,),
    ).fetchall()
    aliases: list[tuple[str, str, str, str]] = []
    try:
        with target.transaction():
            aliases = target.execute(
                """
                SELECT supplier_id, alias_kind, normalized_value, canonical_sku
                FROM dwd.supplier_link_alias
                WHERE enabled
                """
            ).fetchall()
    except psycopg.errors.UndefinedTable:
        aliases = []
    return _AlternatePoCandidateResolver(
        [
            (
                str(row[0]), str(row[1] or ""), row[2],
                str(row[3] or ""), str(row[4] or ""), int(row[5]),
            )
            for row in rows
        ],
        [
            (str(row[0] or ""), str(row[1] or ""), str(row[2] or ""), str(row[3] or ""))
            for row in aliases
        ],
    )


_ALTERNATE_COLUMNS = (
    "alternate_po_match_status",
    "alternate_po_sns",
    "alternate_match_method",
    "alternate_checked_at",
)


def _refresh_alternate_po_candidates(target, supported: bool = False) -> dict[str, int]:
    """Recompute candidate evidence for every accepted unlinked line.

    The candidate columns are additive (migration 089).  Return zeroed stats
    when the migration has not been applied yet so the shipment sync keeps
    working during a rolling deployment.
    """
    stats = {
        "items_candidates_refreshed": 0,
        "items_with_other_po": 0,
        "items_unique_item": 0,
        "items_unique_po": 0,
        "items_ambiguous_po": 0,
    }
    present = target.execute(
        """
        SELECT count(*)
        FROM information_schema.columns
        WHERE table_schema = 'dwd'
          AND table_name = 'fact_supplier_shipment_item'
          AND column_name = ANY(%s)
        """,
        (list(_ALTERNATE_COLUMNS),),
    ).fetchone()[0]
    if int(present) < len(_ALTERNATE_COLUMNS):
        return stats

    rows = target.execute(
        f"""
        SELECT i.supplier_shipment_item_id, i.sku, i.style_name,
               COALESCE(s.purchase_order_sn_normalized, s.purchase_order_sn)
                   AS purchase_order_sn,
               s.supplier_id
        FROM dwd.fact_supplier_shipment_item AS i
        JOIN dwd.fact_supplier_shipment AS s
          ON s.supplier_shipment_id = i.supplier_shipment_id
        WHERE s.status = 'accepted'
          AND i.purchase_order_item_id IS NULL
          {'AND s.is_current' if supported else ''}
        """
    ).fetchall()
    if not rows:
        return stats

    resolver = _alternate_candidate_resolver(
        target, [str(row[4] or "") for row in rows],
    )
    for row in rows:
        match = resolver.resolve_alternate(
            row[3], row[1], row[2], row[4],
        )
        target.execute(
            """
            UPDATE dwd.fact_supplier_shipment_item
               SET alternate_po_match_status = %s,
                   alternate_po_sns = %s,
                   alternate_match_method = %s,
                   alternate_checked_at = now()
             WHERE supplier_shipment_item_id = %s
            """,
            (
                match.status,
                list(match.po_sns) or None,
                match.match_method or None,
                row[0],
            ),
        )
        stats["items_candidates_refreshed"] += 1
        if match.status != "none":
            stats["items_with_other_po"] += 1
            stats[f"items_{match.status}"] += 1
    return stats


def _watermark(target, overlap_minutes: int) -> datetime:
    value = target.execute(
        "SELECT max(source_updated_at) FROM dwd.fact_supplier_shipment"
    ).fetchone()[0]
    if value is None:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    return value - timedelta(minutes=max(0, overlap_minutes))


def soft_delete_supported(target) -> bool:
    """True once migration 147 has added the soft-delete columns.

    The sync must keep working against a database where the migration has not
    been applied yet (rolling deployment), so every soft-delete statement is
    gated on this check.  Before the migration all warehouse rows are,
    semantically, current.
    """
    present = target.execute(
        """
        SELECT count(*)
        FROM information_schema.columns
        WHERE table_schema = 'dwd'
          AND table_name = 'fact_supplier_shipment'
          AND column_name = ANY(%s)
        """,
        (list(DELETION_COLUMNS),),
    ).fetchone()[0]
    return int(present) == len(DELETION_COLUMNS)


def fetch_source_submission_ids(source) -> list[str]:
    """Every shipment submission that currently exists in the bots source DB."""
    rows = source.execute(
        """
        SELECT id
        FROM company_bots.supplier_submissions
        WHERE kind = 'shipment'
        ORDER BY id
        """
    ).fetchall()
    # Source connections use dict_row; the warehouse ones use tuples.
    return [
        str(row["id"] if isinstance(row, dict) else row[0])
        for row in rows
    ]


def fetch_warehouse_shipment_summaries(
    target, *, supported: bool | None = None,
) -> list[dict[str, Any]]:
    """Current warehouse shipments with item count and shipped quantity."""
    if supported is None:
        supported = soft_delete_supported(target)
    where = "WHERE s.is_current" if supported else ""
    rows = target.execute(
        f"""
        WITH item_rollup AS (
            SELECT supplier_shipment_id,
                   count(*) AS item_count,
                   sum(COALESCE(quantity_shipped, 0)) AS shipped_qty
            FROM dwd.fact_supplier_shipment_item
            GROUP BY supplier_shipment_id
        )
        SELECT s.source_submission_id::text,
               s.status,
               s.last_synced_at,
               COALESCE(i.item_count, 0),
               COALESCE(i.shipped_qty, 0)
        FROM dwd.fact_supplier_shipment AS s
        LEFT JOIN item_rollup AS i USING (supplier_shipment_id)
        {where}
        ORDER BY s.source_created_at, s.source_submission_id
        """
    ).fetchall()
    return [
        {
            "source_submission_id": str(row[0]),
            "status": str(row[1]),
            "last_synced_at": row[2].isoformat() if row[2] else None,
            "item_count": int(row[3] or 0),
            "shipped_qty": float(row[4] or 0),
        }
        for row in rows
    ]


def fetch_deleted_source_submission_ids(target) -> list[str]:
    """Shipments previously soft-deleted because the source had dropped them."""
    rows = target.execute(
        """
        SELECT source_submission_id::text
        FROM dwd.fact_supplier_shipment
        WHERE NOT is_current
          AND deleted_reason = %s
        ORDER BY source_submission_id
        """,
        (DELETION_REASON_SOURCE_MISSING,),
    ).fetchall()
    return [str(row[0]) for row in rows]


def summarize_source_missing(
    summaries: list[dict[str, Any]],
    source_ids: list[str],
    *,
    max_delete_ratio: float = DEFAULT_MAX_DELETE_RATIO,
    allow_mass_delete: bool = False,
) -> dict[str, Any]:
    """Compare warehouse current rows against the source ID set.

    Pure function so the sync, the one-off reconciliation tool and the tests
    all share one definition of "source no longer has this shipment".
    """
    source_set = {str(value) for value in source_ids}
    total = len(summaries)
    if total and not source_set:
        raise RuntimeError(
            "source returned zero shipment ids while the warehouse has "
            f"{total} current rows; refusing to soft-delete them"
        )
    missing = [
        row for row in summaries
        if str(row["source_submission_id"]) not in source_set
    ]
    ratio = len(missing) / total if total else 0.0
    if missing and ratio > max_delete_ratio and not allow_mass_delete:
        raise RuntimeError(
            f"source is missing {len(missing)}/{total} current shipments "
            f"({ratio:.1%}), above the {max_delete_ratio:.0%} safety limit; "
            "rerun the reconciliation tool with --allow-mass-delete after "
            "confirming the source export is complete"
        )

    by_status: dict[str, dict[str, Any]] = {}
    for row in missing:
        bucket = by_status.setdefault(
            str(row["status"]),
            {"shipments": 0, "items": 0, "shipped_qty": 0.0},
        )
        bucket["shipments"] += 1
        bucket["items"] += int(row["item_count"])
        bucket["shipped_qty"] += float(row["shipped_qty"])

    return {
        "source_submission_ids": len(source_set),
        "warehouse_current_shipments": total,
        "missing_shipments": len(missing),
        "missing_ratio": round(ratio, 4),
        "missing_items": sum(int(row["item_count"]) for row in missing),
        "missing_shipped_qty": sum(float(row["shipped_qty"]) for row in missing),
        "by_status": {
            status: {
                "shipments": bucket["shipments"],
                "items": bucket["items"],
                "shipped_qty": round(bucket["shipped_qty"], 3),
            }
            for status, bucket in sorted(by_status.items())
        },
        "rows": missing,
    }


def _uuid_chunks(values: list[str], size: int = 1000) -> Iterator[list[uuid.UUID]]:
    parsed = [uuid.UUID(str(value)) for value in values]
    for start in range(0, len(parsed), size):
        yield parsed[start:start + size]


def mark_shipments_deleted(
    target, source_submission_ids: list[str],
    *, reason: str = DELETION_REASON_SOURCE_MISSING,
) -> int:
    """Soft-delete warehouse shipments whose source row no longer exists."""
    updated = 0
    for chunk in _uuid_chunks(source_submission_ids):
        result = target.execute(
            """
            UPDATE dwd.fact_supplier_shipment
               SET is_current = false,
                   deleted_at = now(),
                   deleted_reason = %s
             WHERE is_current
               AND source_submission_id = ANY(%s)
            """,
            (reason, chunk),
        )
        updated += max(0, result.rowcount)
    return updated


def restore_shipments(target, source_submission_ids: list[str]) -> int:
    """Undo a source-missing soft delete when the source row reappears."""
    restored = 0
    for chunk in _uuid_chunks(source_submission_ids):
        result = target.execute(
            """
            UPDATE dwd.fact_supplier_shipment
               SET is_current = true,
                   deleted_at = NULL,
                   deleted_reason = NULL
             WHERE NOT is_current
               AND deleted_reason = %s
               AND source_submission_id = ANY(%s)
            """,
            (DELETION_REASON_SOURCE_MISSING, chunk),
        )
        restored += max(0, result.rowcount)
    return restored


def reconcile_source_deletions(
    target,
    source,
    *,
    max_delete_ratio: float = DEFAULT_MAX_DELETE_RATIO,
    allow_mass_delete: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Shared deletion reconciler used by the sync and the one-off tool."""
    supported = soft_delete_supported(target)
    summaries = fetch_warehouse_shipment_summaries(target, supported=supported)
    source_ids = fetch_source_submission_ids(source)
    plan = summarize_source_missing(
        summaries,
        source_ids,
        max_delete_ratio=max_delete_ratio,
        # A dry run is diagnostic: report a suspicious mass shrink instead of
        # refusing to show it.  Writes still need the explicit opt-in.
        allow_mass_delete=allow_mass_delete or dry_run,
    )
    plan["mass_delete_blocked"] = (
        not allow_mass_delete
        and plan["missing_shipments"] > 0
        and plan["missing_ratio"] > max_delete_ratio
    )
    plan["soft_delete_supported"] = supported
    if not supported:
        plan["applied"] = 0
        plan["restored"] = 0
        plan["note"] = "migration 147 not applied; dry-run only"
        return plan

    deleted_ids = fetch_deleted_source_submission_ids(target)
    source_set = {str(value) for value in source_ids}
    restorable = [value for value in deleted_ids if value in source_set]
    plan["restorable_shipments"] = len(restorable)
    plan["restorable_ids"] = restorable
    if dry_run:
        plan["applied"] = 0
        plan["restored"] = 0
        return plan

    plan["applied"] = mark_shipments_deleted(
        target, [row["source_submission_id"] for row in plan["rows"]],
    )
    plan["restored"] = restore_shipments(target, restorable)
    return plan


def _fetch_source_rows(
    source, query: str, params: list[Any], *, batch_size: int, full: bool,
) -> tuple[list[dict[str, Any]], int]:
    """取本轮待同步的源行；窗口被装满时放大上限再取一次。

    水位是 `max(fact.source_updated_at) - overlap`，同一条增量窗口里若有一大批行
    的 `updated_at` 完全相同（例如 2026-11-12 那次送货单号回填把几百行刷成同一时刻），
    `LIMIT batch_size` 会每轮只读到这批同时刻的最前面若干行，无法把水位推过它们，
    比它们更新的送货单就永远同步不进来。所以窗口装满时放大上限，直到取完为止。
    """
    limit = CATCHUP_MAX_ROWS if full else max(1, min(batch_size, 5000))
    first_limit = limit
    while True:
        rows = [dict(row) for row in source.execute(query, tuple([*params, limit])).fetchall()]
        if full or len(rows) < limit:
            return rows, first_limit
        if limit >= CATCHUP_MAX_ROWS:
            raise RuntimeError(
                f"supplier shipment backlog exceeds {CATCHUP_MAX_ROWS} rows; "
                "run once with --full to reconcile everything"
            )
        limit = min(limit * 4, CATCHUP_MAX_ROWS)


def _shipment_upsert_sql(supported: bool) -> str:
    """INSERT ... ON CONFLICT used for every source shipment row.

    Migration 147 columns are only referenced when they exist, so the sync
    keeps working during a rolling deployment.  When they do exist, a source
    row that reappears after a soft delete is restored to current here.
    """
    soft_delete_columns = ", is_current" if supported else ""
    soft_delete_values = ", true" if supported else ""
    soft_delete_update = (
        ",\n                    is_current = true,"
        "\n                    deleted_at = NULL,"
        "\n                    deleted_reason = NULL"
        if supported else ""
    )
    return f"""
                INSERT INTO dwd.fact_supplier_shipment (
                    source_submission_id, source_document_id, org_id, service_id,
                    supplier_id, source_chat_id, submitted_by, source_message_id,
                    purchase_order_sn, purchase_order_sn_raw,
                    purchase_order_sn_normalized, tracking_no, ship_date, status, delivery_note_no,
                    warnings, source_created_at, source_updated_at, source_payload_hash
                    {soft_delete_columns}
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    {soft_delete_values}
                )
                ON CONFLICT (source_submission_id) DO UPDATE SET
                    source_document_id = EXCLUDED.source_document_id,
                    supplier_id = EXCLUDED.supplier_id,
                    source_chat_id = EXCLUDED.source_chat_id,
                    submitted_by = EXCLUDED.submitted_by,
                    source_message_id = EXCLUDED.source_message_id,
                    purchase_order_sn = EXCLUDED.purchase_order_sn,
                    purchase_order_sn_raw = EXCLUDED.purchase_order_sn_raw,
                    purchase_order_sn_normalized = EXCLUDED.purchase_order_sn_normalized,
                    tracking_no = EXCLUDED.tracking_no,
                    ship_date = EXCLUDED.ship_date,
                    status = EXCLUDED.status,
                    warnings = EXCLUDED.warnings,
                    source_updated_at = EXCLUDED.source_updated_at,
                    delivery_note_no = EXCLUDED.delivery_note_no,
                    source_payload_hash = EXCLUDED.source_payload_hash
                    {soft_delete_update},
                    last_synced_at = now()
                RETURNING supplier_shipment_id
                """


def sync_supplier_shipments(
    *,
    overlap_minutes: int = DEFAULT_OVERLAP_MINUTES,
    batch_size: int = DEFAULT_BATCH_SIZE,
    full: bool = False,
    reconcile_deletions: bool = True,
) -> dict[str, int]:
    stats = {
        "read": 0,
        "shipments_upserted": 0,
        "items_upserted": 0,
        "items_unlinked": 0,
        "items_linked_by_product_name": 0,
        "items_linked_by_alias": 0,
        "items_linked_by_sku_identifier": 0,
        "items_skipped": 0,
        "items_candidates_refreshed": 0,
        "items_with_other_po": 0,
        "items_unique_item": 0,
        "items_unique_po": 0,
        "items_ambiguous_po": 0,
        "source_submission_ids": 0,
        "shipments_marked_deleted": 0,
        "shipments_restored": 0,
        "deletion_reconcile_skipped": 0,
        "full": int(full),
    }
    with database_connection(profile="sync") as target, source_connection() as source:
        supported = soft_delete_supported(target)
        watermark = None if full else _watermark(target, overlap_minutes)
        where = "s.kind = 'shipment'"
        params: list[Any] = []
        if watermark is not None:
            where += " AND s.updated_at >= %s"
            params.append(watermark)
        query = f"""
            SELECT s.id, s.org_id, s.service_id, s.supplier_id, s.chat_id,
                   s.submitted_by, s.source_message_id, s.status, s.fields,
                   s.warnings, s.created_at, s.updated_at, d.parsed_payload
            FROM company_bots.supplier_submissions AS s
            LEFT JOIN company_bots.supplier_documents AS d
              ON d.id = NULLIF(s.fields->>'document_id', '')::uuid
            WHERE {where}
            ORDER BY s.updated_at, s.id
            LIMIT %s
            """
        rows, limit = _fetch_source_rows(
            source, query, params, batch_size=batch_size, full=full,
        )
        if full and len(rows) >= limit:
            raise RuntimeError(
                f"full shipment sync reached the {limit}-row safety limit; "
                "increase the limit before rerunning"
            )
        stats["read"] = len(rows)
        if len(rows) >= max(1, min(batch_size, 5000)):
            # 批次已装满：说明有一大批同时间戳的行在堆积，放大上限才取全（见 _fetch_source_rows）。
            print(
                f"supplier-shipments: batch filled at {batch_size}, "
                f"read {len(rows)} rows in one round",
                flush=True,
            )
        order_sns = sorted({
            _normalize_po((row["fields"] or {}).get("po"))
            for row in rows
            if _normalize_po((row["fields"] or {}).get("po"))
        })
        resolver = _purchase_item_resolver(target, order_sns)
        shipment_upsert_sql = _shipment_upsert_sql(supported)
        for row in rows:
            fields = row["fields"] or {}
            all_items = _shipment_items(fields, row.get("parsed_payload"))
            source_items = _fact_items(fields, row.get("parsed_payload"))
            stats["items_skipped"] += len(all_items) - len(source_items)
            item_dates = [
                parsed for parsed in (
                    _date(item.get("ship_date")) for item in source_items
                ) if parsed is not None
            ]
            header_ship_date = _date(fields.get("ship_date")) or (
                max(item_dates) if item_dates else None
            )
            raw_po = str(fields.get("po") or "").strip()
            normalized_po = _normalize_po(raw_po)
            shipment = target.execute(
                shipment_upsert_sql,
                (
                    row["id"], fields.get("document_id"), row["org_id"], row["service_id"],
                    row["supplier_id"], row["chat_id"], row["submitted_by"],
                    row["source_message_id"], raw_po or None,
                    raw_po or None, normalized_po or None,
                    str(fields.get("tracking_no") or "").strip() or None,
                    header_ship_date, row["status"], str(fields.get("delivery_note_no") or "").strip() or None,
                    Jsonb(row["warnings"] or []),
                    row["created_at"], row["updated_at"], _payload_hash(dict(row)),
                ),
            ).fetchone()[0]
            target.execute(
                "DELETE FROM dwd.fact_supplier_shipment_item WHERE supplier_shipment_id = %s",
                (shipment,),
            )
            po = raw_po
            seen_item_keys: set[str] = set()
            for index, item in enumerate(source_items):
                sku = str(item.get("sku") or "").strip()
                link = resolver.resolve_link(
                    po, sku, item.get("style_name"), row["supplier_id"],
                )
                purchase_item_id = link.purchase_order_item_id
                if purchase_item_id is None:
                    stats["items_unlinked"] += 1
                elif link.match_method == "product_name":
                    stats["items_linked_by_product_name"] += 1
                elif link.match_method == "alias":
                    stats["items_linked_by_alias"] += 1
                elif link.match_method == "sku_identifier":
                    stats["items_linked_by_sku_identifier"] += 1
                item_key = _item_key(item, index)
                if item_key in seen_item_keys:
                    # 来源同单内出现同键但非逐字节重复的行（真实数据异常）时，
                    # 不丢行也不让整批回滚：键追加序号保持可区分，具体内容仍
                    # 完整保留在 source_payload 供人工核对。
                    suffix = 2
                    while f"{item_key}#{suffix}" in seen_item_keys:
                        suffix += 1
                    item_key = f"{item_key}#{suffix}"
                seen_item_keys.add(item_key)
                target.execute(
                    """
                    INSERT INTO dwd.fact_supplier_shipment_item (
                        supplier_shipment_id, source_item_key, source_row_index,
                        purchase_order_item_id, sku, style_name, quantity_ordered,
                        quantity_shipped, quantity_inspected, box_no, tracking_no,
                        ship_date, warnings, source_payload,
                        link_status, link_reason, match_method, link_checked_at
                    ) VALUES (
                        %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now()
                    )
                    """,
                    (
                        shipment, item_key, item.get("row_index"), purchase_item_id,
                        sku or None, item.get("style_name"),
                        _number(item.get("qty_ordered")),
                        _number(item.get("qty_shipped")),
                        _number(item.get("qty_inspected")), item.get("box_no"),
                        item.get("tracking_no") or fields.get("tracking_no"),
                        _date(item.get("ship_date")) or _date(fields.get("ship_date")),
                        Jsonb(item.get("warnings") or []), Jsonb(item),
                        link.link_status, link.link_reason or None,
                        link.match_method or None,
                    ),
                )
                stats["items_upserted"] += 1
            stats["shipments_upserted"] += 1
        if reconcile_deletions and supported:
            # 先提交本轮 upsert：源头 ID 集合的异常（权限/导出不完整）不应
            # 回滚已经成功写入的增量；对账失败仍会让本轮 service 非零退出并告警。
            target.commit()
            # 源库物理删除/重编号不会产生 updated_at 变化，也不会推事件；只能靠
            # 全量 ID 集合比对发现。每轮多读一次源 ID（约 2 千行）换取不再永久残留。
            deletion = reconcile_source_deletions(
                target,
                source,
                max_delete_ratio=DEFAULT_MAX_DELETE_RATIO,
            )
            stats["source_submission_ids"] = deletion["source_submission_ids"]
            stats["shipments_marked_deleted"] = deletion["applied"]
            stats["shipments_restored"] = deletion["restored"]
            if deletion["applied"] or deletion["restored"]:
                print(
                    "supplier-shipments: deletion reconcile "
                    f"marked {deletion['applied']} source-missing, "
                    f"restored {deletion['restored']} reappeared",
                    flush=True,
                )
        elif reconcile_deletions:
            stats["deletion_reconcile_skipped"] = 1
        try:
            with target.transaction():
                stats.update(_refresh_alternate_po_candidates(target, supported))
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
            # Migration 089 not applied yet: keep the shipment sync usable.
            pass
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--overlap-minutes", type=int, default=DEFAULT_OVERLAP_MINUTES)
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument(
        "--full",
        action="store_true",
        help="ignore the source_updated_at watermark and reconcile every shipment",
    )
    parser.add_argument(
        "--skip-deletion-reconcile",
        action="store_true",
        help=(
            "do not compare the source ID set against the warehouse; use only "
            "for break-glass runs when the source export is known to be partial"
        ),
    )
    args = parser.parse_args()
    result = sync_supplier_shipments(
        overlap_minutes=args.overlap_minutes,
        batch_size=args.batch_size,
        full=args.full,
        reconcile_deletions=not args.skip_deletion_reconcile,
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
