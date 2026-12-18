from __future__ import annotations

import argparse
import asyncio
import hashlib
import random
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

import orjson
import psycopg
from psycopg.types.json import Jsonb


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    # Keep sibling modules in scripts/ ahead of release-root compatibility
    # files.  Some older release bundles retained stale root-level copies.
    sys.path.append(str(ROOT))

from lingxing_sdk import ApiResponse, LingxingClient  # noqa: E402
from lingxing_limits import RequestBudget, interval_for  # noqa: E402
from check_connection import database_connection  # noqa: E402


SHANGHAI = ZoneInfo("Asia/Shanghai")
UTC = timezone.utc
RESOURCE_ORDER = ("stores", "spus", "products", "listings")
CHECKPOINT_LOOKBACK = timedelta(hours=24)


@dataclass
class SyncStats:
    rows_read: int = 0
    rows_inserted: int = 0
    rows_skipped: int = 0
    request_count: int = 0


@dataclass(frozen=True)
class SourceContext:
    source_system_id: int
    source_account_id: int


def _integer(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _datetime(value: Any, default_timezone: ZoneInfo | Any = UTC) -> datetime | None:
    if value in (None, "", 0, "0"):
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
        return datetime.fromtimestamp(int(value), tz=UTC)

    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=default_timezone)
    return parsed


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _payload_hash(record: dict[str, Any]) -> str:
    payload = orjson.dumps(record, option=orjson.OPT_SORT_KEYS)
    return hashlib.sha256(payload).hexdigest()


def _source_times(resource: str, record: dict[str, Any]) -> tuple[datetime | None, datetime | None]:
    if resource == "product":
        return _datetime(record.get("create_time")), _datetime(record.get("update_time"))
    if resource == "spu":
        return _datetime(record.get("create_time"), SHANGHAI), None
    if resource == "listing":
        created = _datetime(record.get("open_date_display"))
        updated = _datetime(record.get("listing_update_date"), UTC)
        return created, updated
    return None, None


def _source_record_id(resource: str, record: dict[str, Any]) -> str:
    if resource == "store":
        return str(record["sid"])
    if resource == "spu":
        return str(record["ps_id"])
    if resource == "product":
        return str(record["id"])
    if resource == "listing":
        return f"{record['sid']}:{record['seller_sku']}"
    raise ValueError(f"Unsupported resource: {resource}")


# 公司 SKU 编码规范:款号(BB LLL S YY) - 颜色码(2位) - 尺码码(1~4位)
# 详见 docs/编码规范-产品SPU-SKU-v1.md。颜色名/尺码名不在此解析,需查对照表。
BUSINESS_SKU_PATTERN = re.compile(
    r"^([A-Z]{2})(\d{3})([A-Z])(\d{2})-(\d{2})-([A-Z0-9]{1,4})$"
)


def parse_business_sku(sku: str | None) -> dict[str, str] | None:
    """解析"老式公司 SKU"(如 KY041S26-01-03T)。

    **已不是编码解析入口**：新代码一律用 `parse_identifier()` 从识别码解析。
    这个函数保留给仍按 SKU 编码假设写的旧报表/临时脚本，避免一次性大改；
    它对 `HZ0171S27-05-16Y`（4 位流水号）这类新编码会返回 None。
    """
    if not sku:
        return None
    match = BUSINESS_SKU_PATTERN.match(sku.strip())
    if match is None:
        return None
    brand, serial, season, year, color, size = match.groups()
    style_code = f"{brand}{serial}{season}{year}"
    return {
        "style_code": style_code,
        "brand_code": brand,
        "serial": serial,
        "season": season,
        "year": year,
        "colorway_code": f"{style_code}-{color}",
        "color_code": color,
        "size_code": size,
    }


# 识别码(产品管理 sku_identifier)才是标准编码，`sku` 只是 Listing 配对键。
#   识别码 HZ0171S27-05-16Y → 款号 HZ0171S27 / 颜色 05 / 尺码 16Y
# 颜色必须是两位数字；历史数据里的单数字（`YSS009-4`）按补零归一为 `04`。
IDENTIFIER_SPLIT_PATTERN = re.compile(r"^([^-]+)-([^-]+)-(.+)$")


def parse_identifier(identifier: str | None) -> dict[str, str] | None:
    """解析产品管理识别码；结构不合规或颜色不是 1~2 位数字时返回 None。

    供脚本/报表/测试复用；SQL 侧对应 `_refresh_mdm` 里的同名表达式，
    两处规则必须一致（迁移 107 的注释也引用这里）。
    """
    if not identifier:
        return None
    match = IDENTIFIER_SPLIT_PATTERN.match(identifier.strip())
    if match is None:
        return None
    style_code, color_raw, size_code = match.groups()
    if not color_raw.isdigit() or len(color_raw) > 2:
        # 款号本身含连字符时（如 `20-YT001-20-XXL`），左切会把款号截断，
        # 此时改为右切：倒数第 2 段是色号、最后一段是尺码。
        # 与数据库函数 mdm.parse_sku_identifier() 的规则保持一致（迁移 109）。
        parts = identifier.strip().split("-")
        if len(parts) < 4 or not parts[-2].isdigit() or len(parts[-2]) > 2:
            return None
        style_code = "-".join(parts[:-2])
        color_code = parts[-2].zfill(2)
        size_code = parts[-1]
        return {
            "style_code": style_code,
            "color_code": color_code,
            "size_code": size_code,
            "colorway_code": f"{style_code}-{color_code}",
        }
    color_code = color_raw.zfill(2)
    return {
        "style_code": style_code,
        "color_code": color_code,
        "size_code": size_code,
        "colorway_code": f"{style_code}-{color_code}",
    }


def parse_colorway_code(code: str | None) -> dict[str, str] | None:
    """解析花色/SPU 编码（两段：款号-色号）。

    与识别码解析分开：识别码必须 ≥3 段（款号-色号-尺码），而花色码只有两段
    （`HZ0171S27-05`），且第 2 段可以是色名（`20-YP159-Baby Blue`，此时色号留空）。
    SQL 侧对应 `mdm.parse_colorway_code()`（迁移 112）。
    """
    if not code:
        return None
    parts = code.strip().split("-")
    if len(parts) < 2:
        return None
    color_raw = parts[-1]
    style_code = "-".join(parts[:-1])
    if not style_code:
        return None
    color_code = color_raw.zfill(2) if color_raw.isdigit() and len(color_raw) <= 2 else None
    return {
        "style_code": style_code,
        "color_code": color_code,
        "colorway_code": f"{style_code}-{color_code}" if color_code else code.strip(),
    }


# 2026-08-24 冻结日：该日期之前已在 mdm 建档、又不符合编码规范的 SKU 属于历史存量，
# 一次性标记 legacy_sku_grandfathered 后不再每天重新告警；之后新建的 SKU 仍必须合规。
# 2026-11-09 修复：此前只靠 attributes 上的标记，历史存量里 35k+ 个 SKU 没有标记，
# 每天商品同步都会把它们的 sku_format_invalid 异常重新打开（42k 行，纯写放大）。
LEGACY_SKU_FREEZE_DATE = "2026-08-24"
LEGACY_SKU_FREEZE_DATE_SQL = f"DATE '{LEGACY_SKU_FREEZE_DATE}'"
BUSINESS_SKU_REGEX_SQL = (
    "'^[A-Z]{2}[0-9]{3}[A-Z][0-9]{2}-[0-9]{2}-[A-Z0-9]{1,4}$'"
)


LEGACY_SIZE_TOKEN_PATTERN = re.compile(
    r"^(?:\d{1,3}[A-Z]?|XS|S|M|L|XL|XXL|XXXL|[2-9]XL)$",
    re.IGNORECASE,
)


# 识别码有效性：款号-颜色-尺码 至少三段，且颜色必须是 1~2 位数字
# （单数字视为可归一的写法，如 `YSS009-4` 会被补零成 `04`）。
# 判定对象是 **识别码**，不是 `sku`——`sku` 带 `20-` / `DH-` / `90-` 之类历史
# 前缀，按它判会把 29,641 个识别码完全合规的产品误标成"编码不合规"。
IDENTIFIER_VALID_SQL = (
    "btrim(p.sku_identifier) ~ '^[^-]+-[^-]+-.+$' "
    "AND split_part(btrim(p.sku_identifier), '-', 2) ~ '^[0-9]{1,2}$'"
)

SKU_FORMAT_EXCEPTION_INSERT_SQL = f"""
INSERT INTO meta.data_exception (
    exception_code, severity, source_account_id, resource_code,
    source_record_id, entity_type, fingerprint, message, details
)
SELECT
    'sku_format_invalid',
    'warn',
    p.source_account_id,
    'product',
    p.product_id::text,
    'product_sku',
    md5('sku_format_invalid:' || p.source_account_id::text || ':' || p.product_id::text),
    '识别码不符合编码规范(款号-颜色-尺码)',
    jsonb_build_object(
        'sku', p.sku,
        'sku_identifier', p.sku_identifier,
        'ps_id', p.ps_id
    )
FROM stg.lingxing_product AS p
WHERE p.source_account_id = %s
  AND NOT ({IDENTIFIER_VALID_SQL})
  AND NOT EXISTS (
      SELECT 1
      FROM mdm.product_sku AS ps
      WHERE ps.business_sku = trim(p.sku)
        AND (
            COALESCE((ps.attributes ->> 'legacy_sku_grandfathered')::boolean, false)
            OR ps.created_at < {LEGACY_SKU_FREEZE_DATE_SQL}
        )
  )
ON CONFLICT (fingerprint) WHERE status IN ('open', 'assigned')
DO UPDATE SET last_seen_at = now(), details = EXCLUDED.details, updated_at = now()
"""

SKU_FORMAT_EXCEPTION_RESOLVE_SQL = f"""
UPDATE meta.data_exception AS e
SET status = 'resolved', resolved_at = now(), updated_at = now()
WHERE e.source_account_id = %s
  AND e.exception_code = 'sku_format_invalid'
  AND e.status IN ('open', 'assigned')
  AND EXISTS (
      SELECT 1 FROM stg.lingxing_product AS p
      WHERE p.source_account_id = e.source_account_id
        AND p.product_id::text = e.source_record_id
        AND (
            ({IDENTIFIER_VALID_SQL})
            OR EXISTS (
                SELECT 1
                FROM mdm.product_sku AS ps
                WHERE ps.business_sku = trim(p.sku)
                  AND (
                      COALESCE(
                          (ps.attributes ->> 'legacy_sku_grandfathered')::boolean,
                          false
                      )
                      OR ps.created_at < {LEGACY_SKU_FREEZE_DATE_SQL}
                  )
            )
        )
  )
"""

# 历史存量补标记：只补没标记过的，跑过一次后不再命中任何行。
LEGACY_SKU_GRANDFATHER_MARK_SQL = f"""
UPDATE mdm.product_sku AS ps
SET attributes = ps.attributes || '{{"legacy_sku_grandfathered": true}}'::jsonb,
    updated_at = now()
WHERE ps.created_at < {LEGACY_SKU_FREEZE_DATE_SQL}
  AND trim(ps.business_sku) !~ {BUSINESS_SKU_REGEX_SQL}
  AND NOT COALESCE((ps.attributes ->> 'legacy_sku_grandfathered')::boolean, false)
"""

# 尺码字典校验已停用（2026-11-13）。
# 原规则：SKU 尺码码不在《尺码对照表》(mdm.size_code) 内就告警。改成按识别码
# 判定后会炸：mdm.size_code 只有 43 行，而识别码里出现 4,751 种尺码写法
# （`104-110`、`18M`、`2T`、`XXS`…），开出来全是噪音，没人会处理。
# 现在"尺码为空"由识别码结构校验（`sku_format_invalid`）覆盖，
# 尺码名称映射等字典补齐后再单独立规则。这里只保留"关闭历史异常"。
SIZE_CODE_EXCEPTION_RESOLVE_SQL = f"""
UPDATE meta.data_exception AS e
SET status = 'resolved', resolved_at = now(), updated_at = now()
WHERE e.source_account_id = %s
  AND e.exception_code = 'size_code_unknown'
  AND e.status IN ('open', 'assigned')
  AND EXISTS (
      SELECT 1
      FROM mdm.product_sku AS ps
      WHERE ps.business_sku = trim(e.details ->> 'sku')
        AND (
            COALESCE((ps.attributes ->> 'legacy_sku_grandfathered')::boolean, false)
            OR ps.created_at < {LEGACY_SKU_FREEZE_DATE_SQL}
            OR EXISTS (
                SELECT 1 FROM mdm.size_code AS sc
                WHERE sc.size_code = split_part(trim(ps.business_sku), '-', 3)
            )
        )
  )
"""


def parse_legacy_business_sku(
    sku: str | None,
    *,
    product_name: str | None = None,
    sku_identifier: str | None = None,
    known_size_codes: set[str] | None = None,
) -> dict[str, str | None] | None:
    """Parse a grandfathered SKU without weakening the new-SKU validator.

    The style is taken from the leading ASCII code in the product name when it
    is also a complete SKU segment. This correctly ignores old channel
    prefixes such as ``90-YD107-...``. ``sku_identifier`` is used only to
    locate the size segment; the business SKU remains the naming baseline.
    """
    if not sku or parse_business_sku(sku) is not None:
        return None

    parts = [part.strip() for part in sku.strip().split("-")]
    if len(parts) < 2 or any(not part for part in parts):
        return None

    style_index: int | None = None
    if product_name:
        match = re.match(r"^([A-Za-z0-9]+)", product_name.strip())
        if match:
            candidate = match.group(1)
            style_index = next(
                (
                    index
                    for index, part in enumerate(parts)
                    if part.casefold() == candidate.casefold()
                ),
                None,
            )
            if style_index is None and len(candidate) >= 3:
                style_index = next(
                    (
                        index
                        for index, part in enumerate(parts)
                        if part.casefold().startswith(candidate.casefold())
                    ),
                    None,
                )

    if style_index is None:
        style_index = 0

    style_code = parts[style_index]
    trailing_indexes = range(style_index + 1, len(parts))
    size_index: int | None = None

    identifier_parts = [
        part.strip() for part in (sku_identifier or "").split("-") if part.strip()
    ]
    if len(identifier_parts) >= 2:
        identifier_size = identifier_parts[-1]
        matching_indexes = [
            index
            for index in trailing_indexes
            if parts[index].casefold() == identifier_size.casefold()
        ]
        if matching_indexes:
            size_index = matching_indexes[-1]

    if size_index is None:
        candidate_index = len(parts) - 1
        candidate = parts[candidate_index]
        known_sizes = {code.casefold() for code in (known_size_codes or set())}
        if (
            candidate.casefold() in known_sizes
            or LEGACY_SIZE_TOKEN_PATTERN.fullmatch(candidate) is not None
        ):
            size_index = candidate_index

    size_start_index = size_index
    size_code = parts[size_index] if size_index is not None else None
    if size_index == len(parts) - 1 and size_index - 1 > style_index:
        range_start = parts[size_index - 1]
        range_end = parts[size_index]
        if (
            range_start.isdigit()
            and range_end.isdigit()
            and int(range_start) >= 60
            and 0 < int(range_end) - int(range_start) <= 30
        ):
            size_start_index = size_index - 1
            size_code = f"{range_start}-{range_end}"

    color_parts = parts[
        style_index
        + 1 : size_start_index if size_start_index is not None else len(parts)
    ]
    if (
        not color_parts
        and len(identifier_parts) >= 3
        and identifier_parts[0].casefold() == style_code.casefold()
    ):
        color_parts = identifier_parts[1:-1]
    color_code = "-".join(color_parts) or None
    return {
        "style_code": style_code,
        "colorway_code": f"{style_code}-{color_code}" if color_code else None,
        "color_code": color_code,
        "size_code": size_code,
    }


class RateLimitedLingxingClient:
    """按 path 的令牌桶容量限速，并统计/限制本次任务的请求量。

    `minimum_interval` 现在是**调用方下限**（只会放慢、不会加速），实际间隔由
    `lingxing_limits.interval_for(path, floor=minimum_interval)` 按领星容量决定：
    容量 1 的 path 仍是 1.05 秒，容量 3 的 FBA 库存自动变成 0.35 秒，
    父ASIN 报告这类硬性 60 秒的接口由调用方传入 floor=60 保持不变。
    """

    def __init__(
        self,
        client: LingxingClient,
        minimum_interval: float | None = None,
        retry_jitter: float = 0.0,
        *,
        budget_label: str = "",
    ) -> None:
        self.client = client
        self.minimum_interval = minimum_interval
        self.retry_jitter = max(float(retry_jitter), 0.0)
        self._last_call_by_path: dict[str, float] = {}
        self.budget = RequestBudget(label=budget_label)

    def interval(self, path: str) -> float:
        return interval_for(path, floor=self.minimum_interval)

    @property
    def request_count(self) -> int:
        return self.budget.count

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        attempts: int = 4,
        retry_delays: tuple[float, ...] | None = None,
    ) -> ApiResponse:
        delays = retry_delays or tuple(
            min(2 ** attempt, 10) for attempt in range(1, attempts)
        )
        for attempt in range(1, attempts + 1):
            # 2026-11-09: 旧实现是“先读上次时间 → 睡够间隔 → 再写时间”，并发调用时
            # 多个协程会在同一个时刻读到同一个旧时间、一起睡完再一起发出，等于
            # 突发，领星直接回 code=3001008 new requests too frequently。
            # 改成先占位（把未来的起发时刻写回去）再睡，槽位按调用顺序单调递增，
            # 串行调用行为与旧代码完全一致。
            interval = self.interval(path)
            if interval > 0:
                now = time.monotonic()
                last = self._last_call_by_path.get(path, 0.0)
                start_at = max(now, last + interval)
                self._last_call_by_path[path] = start_at
                if start_at > now:
                    await asyncio.sleep(start_at - now)

            self.budget.add(1, path=path)
            response = await self.client.request(method, path, body=body)

            if not response.ok:
                # Transport failures are retried centrally by LingxingClient.
                # Some Lingxing endpoints return transient connection failures
                # as a successful HTTP response with business code 500. Retry
                # those at the same slow API layer as rate-limit responses.
                retryable_codes = {103, 429, 500, 502, 503, 504, 3001008}
                if response.code in retryable_codes and attempt < attempts:
                    retry_delay = delays[attempt - 1]
                    if self.retry_jitter:
                        retry_delay += random.uniform(0.0, self.retry_jitter)
                    reason = (
                        "领星接口限流"
                        if response.code in {103, 429}
                        else "领星接口临时错误"
                    )
                    print(
                        f"{reason} code={response.code}，{retry_delay:.1f}秒后重试: "
                        f"path={path}, attempt={attempt}/{attempts - 1}",
                        flush=True,
                    )
                    await asyncio.sleep(retry_delay)
                    continue
                raise RuntimeError(
                    f"Lingxing API failed: path={path}, code={response.code}, "
                    f"message={response.message}, request_id={response.request_id}"
                )
            return response
        raise RuntimeError(f"Lingxing API failed after {attempts} attempts: {path}")


def _source_context(connection: psycopg.Connection) -> SourceContext:
    row = connection.execute(
        """
        SELECT ss.source_system_id, sa.source_account_id
        FROM meta.source_system AS ss
        JOIN meta.source_account AS sa
          ON sa.source_system_id = ss.source_system_id
        WHERE ss.source_code = 'lingxing'
          AND sa.account_code = 'primary'
          AND ss.enabled
          AND sa.enabled
        """
    ).fetchone()
    if row is None:
        raise RuntimeError(
            "Lingxing source account is not initialized; "
            "apply the approved bootstrap migration plan first"
        )
    return SourceContext(source_system_id=row[0], source_account_id=row[1])


def _start_run(
    connection: psycopg.Connection,
    context: SourceContext,
    job_code: str,
    partition_key: str = "default",
) -> int:
    row = connection.execute(
        """
        INSERT INTO meta.sync_run (
            job_code, status, source_account_id, partition_key
        )
        VALUES (%s, 'running', %s, %s)
        RETURNING sync_run_id
        """,
        (job_code, context.source_account_id, partition_key),
    ).fetchone()
    connection.commit()
    return int(row[0])


def _save_progress(
    connection: psycopg.Connection,
    sync_run_id: int,
    stats: SyncStats,
) -> None:
    connection.execute(
        """
        UPDATE meta.sync_run
        SET rows_read = %s,
            rows_inserted = %s,
            rows_skipped = %s,
            request_count = %s
        WHERE sync_run_id = %s
        """,
        (
            stats.rows_read,
            stats.rows_inserted,
            stats.rows_skipped,
            stats.request_count,
            sync_run_id,
        ),
    )


def _finish_run(
    connection: psycopg.Connection,
    sync_run_id: int,
    status: str,
    stats: SyncStats,
    error_message: str | None = None,
) -> None:
    connection.execute(
        """
        UPDATE meta.sync_run
        SET status = %s,
            finished_at = now(),
            rows_read = %s,
            rows_inserted = %s,
            rows_skipped = %s,
            request_count = %s,
            error_message = %s
        WHERE sync_run_id = %s
        """,
        (
            status,
            stats.rows_read,
            stats.rows_inserted,
            stats.rows_skipped,
            stats.request_count,
            error_message[:4000] if error_message else None,
            sync_run_id,
        ),
    )
    connection.commit()


def _read_checkpoint(
    connection: psycopg.Connection,
    context: SourceContext,
    job_code: str,
    partition_key: str,
) -> datetime | None:
    row = connection.execute(
        """
        SELECT source_updated_at
        FROM meta.sync_job_partition
        WHERE job_code = %s
          AND source_account_id = %s
          AND partition_key = %s
          AND enabled
        """,
        (job_code, context.source_account_id, partition_key),
    ).fetchone()
    if row:
        return row[0]
    if partition_key != "default":
        return None
    row = connection.execute(
        """
        SELECT source_updated_at
        FROM meta.sync_checkpoint
        WHERE job_code = %s
        """,
        (job_code,),
    ).fetchone()
    return row[0] if row else None


def _checkpoint_window(
    connection: psycopg.Connection,
    context: SourceContext,
    job_code: str,
    partition_key: str,
    *,
    full: bool,
    window_end: datetime,
) -> tuple[datetime | None, datetime]:
    if full:
        return None, window_end
    checkpoint = _read_checkpoint(
        connection, context, job_code, partition_key
    )
    if checkpoint is None:
        return None, window_end
    return checkpoint - CHECKPOINT_LOOKBACK, window_end


def _set_run_window(
    connection: psycopg.Connection,
    sync_run_id: int,
    window_start: datetime | None,
    window_end: datetime,
    *,
    mode: str,
) -> None:
    connection.execute(
        """
        UPDATE meta.sync_run
        SET window_start = %s,
            window_end = %s,
            details = details || jsonb_build_object(
                'sync_mode', %s::text,
                'lookback_hours', %s::integer
            )
        WHERE sync_run_id = %s
        """,
        (
            window_start,
            window_end,
            mode,
            int(CHECKPOINT_LOOKBACK.total_seconds() // 3600),
            sync_run_id,
        ),
    )
    connection.commit()


def _advance_checkpoints(
    connection: psycopg.Connection,
    context: SourceContext,
    job_code: str,
    partitions: Iterable[str],
    source_updated_at: datetime,
    sync_run_id: int,
    *,
    mode: str,
) -> None:
    partition_list = tuple(dict.fromkeys(partitions))
    for partition_key in partition_list:
        connection.execute(
            """
            INSERT INTO meta.sync_job_partition (
                job_code, source_account_id, partition_key,
                cursor_value, source_updated_at, last_success_run_id, details
            )
            VALUES (%s, %s, %s, %s, %s, %s,
                    jsonb_build_object('sync_mode', %s::text))
            ON CONFLICT (job_code, source_account_id, partition_key) DO UPDATE
            SET cursor_value = EXCLUDED.cursor_value,
                source_updated_at = EXCLUDED.source_updated_at,
                last_success_run_id = EXCLUDED.last_success_run_id,
                details = EXCLUDED.details,
                enabled = true,
                updated_at = now()
            """,
            (
                job_code,
                context.source_account_id,
                partition_key,
                source_updated_at.isoformat(),
                source_updated_at,
                sync_run_id,
                mode,
            ),
        )
    connection.execute(
        """
        INSERT INTO meta.sync_checkpoint (
            job_code, cursor_value, source_updated_at,
            last_success_run_id, details
        )
        VALUES (%s, %s, %s, %s,
                jsonb_build_object(
                    'sync_mode', %s::text,
                    'partitions', %s::integer
                ))
        ON CONFLICT (job_code) DO UPDATE
        SET cursor_value = EXCLUDED.cursor_value,
            source_updated_at = EXCLUDED.source_updated_at,
            last_success_run_id = EXCLUDED.last_success_run_id,
            details = EXCLUDED.details,
            updated_at = now()
        """,
        (
            job_code,
            source_updated_at.isoformat(),
            source_updated_at,
            sync_run_id,
            mode,
            len(partition_list),
        ),
    )
    connection.commit()


def _insert_raw(
    connection: psycopg.Connection,
    context: SourceContext,
    resource: str,
    record: dict[str, Any],
    sync_run_id: int,
) -> tuple[int, bool]:
    source_created_at, source_updated_at = _source_times(resource, record)
    source_record_id = _source_record_id(resource, record)
    payload_hash = _payload_hash(record)
    row = connection.execute(
        """
        INSERT INTO ods.source_api_raw (
            source_system_id,
            source_account_id,
            resource_code,
            source_record_id,
            source_created_at,
            source_updated_at,
            payload,
            payload_hash,
            sync_run_id
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT DO NOTHING
        RETURNING raw_id
        """,
        (
            context.source_system_id,
            context.source_account_id,
            resource,
            source_record_id,
            source_created_at,
            source_updated_at,
            Jsonb(record),
            payload_hash,
            sync_run_id,
        ),
    ).fetchone()
    if row is not None:
        return int(row[0]), True

    existing = connection.execute(
        """
        SELECT raw_id
        FROM ods.source_api_raw
        WHERE source_account_id = %s
          AND resource_code = %s
          AND source_record_id = %s
          AND source_record_version = ''
          AND payload_hash = %s
        """,
        (context.source_account_id, resource, source_record_id, payload_hash),
    ).fetchone()
    if existing is None:
        raise RuntimeError(f"Raw idempotency lookup failed for {resource}:{source_record_id}")
    return int(existing[0]), False


def _upsert_store(
    connection: psycopg.Connection,
    context: SourceContext,
    record: dict[str, Any],
    raw_id: int,
) -> None:
    connection.execute(
        """
        INSERT INTO stg.lingxing_store (
            source_account_id, sid, mid, store_name, seller_id,
            seller_account_id, account_name, region, country, marketplace_id,
            has_ads_setting, status, raw_id, source_payload
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (source_account_id, sid) DO UPDATE
        SET mid = EXCLUDED.mid,
            store_name = EXCLUDED.store_name,
            seller_id = EXCLUDED.seller_id,
            seller_account_id = EXCLUDED.seller_account_id,
            account_name = EXCLUDED.account_name,
            region = EXCLUDED.region,
            country = EXCLUDED.country,
            marketplace_id = EXCLUDED.marketplace_id,
            has_ads_setting = EXCLUDED.has_ads_setting,
            status = EXCLUDED.status,
            raw_id = EXCLUDED.raw_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now()
        """,
        (
            context.source_account_id,
            int(record["sid"]),
            _integer(record.get("mid")),
            _text(record.get("name")) or f"领星店铺 {record['sid']}",
            _text(record.get("seller_id")),
            _integer(record.get("seller_account_id")),
            _text(record.get("account_name")),
            _text(record.get("region")),
            _text(record.get("country")),
            _text(record.get("marketplace_id")),
            bool(_integer(record.get("has_ads_setting")) or 0),
            _integer(record.get("status")),
            raw_id,
            Jsonb(record),
        ),
    )


def _upsert_spu(
    connection: psycopg.Connection,
    context: SourceContext,
    record: dict[str, Any],
    raw_id: int,
) -> None:
    connection.execute(
        """
        INSERT INTO stg.lingxing_spu (
            source_account_id, ps_id, spu, spu_name, model, category_id, brand_id,
            developer_uid, buyer_uid, purchase_price, purchase_lead_time_days,
            status, source_created_at, raw_id, source_payload
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (source_account_id, ps_id) DO UPDATE
        SET spu = EXCLUDED.spu,
            spu_name = EXCLUDED.spu_name,
            model = EXCLUDED.model,
            category_id = EXCLUDED.category_id,
            brand_id = EXCLUDED.brand_id,
            developer_uid = EXCLUDED.developer_uid,
            buyer_uid = EXCLUDED.buyer_uid,
            purchase_price = EXCLUDED.purchase_price,
            purchase_lead_time_days = EXCLUDED.purchase_lead_time_days,
            status = EXCLUDED.status,
            source_created_at = EXCLUDED.source_created_at,
            raw_id = EXCLUDED.raw_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now()
        """,
        (
            context.source_account_id,
            int(record["ps_id"]),
            _text(record.get("spu")),
            _text(record.get("spu_name")),
            _text(record.get("model")),
            _integer(record.get("cid")),
            _integer(record.get("bid")),
            _integer(record.get("developer_uid")),
            _integer(record.get("cg_uid")),
            _decimal(record.get("cg_price")),
            _integer(record.get("cg_delivery")),
            _integer(record.get("status")),
            _datetime(record.get("create_time"), SHANGHAI),
            raw_id,
            Jsonb(record),
        ),
    )


def _upsert_product(
    connection: psycopg.Connection,
    context: SourceContext,
    record: dict[str, Any],
    raw_id: int,
) -> None:
    connection.execute(
        """
        INSERT INTO stg.lingxing_product (
            source_account_id, product_id, ps_id, spu, sku, sku_identifier,
            product_name, category_id, category_name, brand_id, brand_name,
            status, status_text, is_combo, purchase_price,
            purchase_lead_time_days, source_created_at, source_updated_at,
            attributes, custom_fields, supplier_quotes,
            developer_uid, buyer_uid, image_url, enabled, global_tags, purchase_shipping,
            raw_id, source_payload
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s,
            %s, %s
        )
        ON CONFLICT (source_account_id, product_id) DO UPDATE
        SET ps_id = EXCLUDED.ps_id,
            spu = EXCLUDED.spu,
            sku = EXCLUDED.sku,
            sku_identifier = EXCLUDED.sku_identifier,
            product_name = EXCLUDED.product_name,
            category_id = EXCLUDED.category_id,
            category_name = EXCLUDED.category_name,
            brand_id = EXCLUDED.brand_id,
            brand_name = EXCLUDED.brand_name,
            status = EXCLUDED.status,
            status_text = EXCLUDED.status_text,
            is_combo = EXCLUDED.is_combo,
            purchase_price = EXCLUDED.purchase_price,
            purchase_lead_time_days = EXCLUDED.purchase_lead_time_days,
            source_created_at = EXCLUDED.source_created_at,
            source_updated_at = EXCLUDED.source_updated_at,
            attributes = EXCLUDED.attributes,
            custom_fields = EXCLUDED.custom_fields,
            supplier_quotes = EXCLUDED.supplier_quotes,
            developer_uid = EXCLUDED.developer_uid,
            buyer_uid = EXCLUDED.buyer_uid,
            image_url = EXCLUDED.image_url,
            enabled = EXCLUDED.enabled,
            global_tags = EXCLUDED.global_tags,
            purchase_shipping = EXCLUDED.purchase_shipping,
            raw_id = EXCLUDED.raw_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now()
        """,
        (
            context.source_account_id,
            int(record["id"]),
            _integer(record.get("ps_id")),
            _text(record.get("spu")),
            _text(record.get("sku")) or "",
            _text(record.get("sku_identifier")),
            _text(record.get("product_name")),
            _integer(record.get("cid")),
            _text(record.get("category_name")),
            _integer(record.get("bid")),
            _text(record.get("brand_name")),
            _integer(record.get("status")),
            _text(record.get("status_text")),
            bool(_integer(record.get("is_combo")) or 0),
            _decimal(record.get("cg_price")),
            _integer(record.get("cg_delivery")),
            _datetime(record.get("create_time")),
            _datetime(record.get("update_time")),
            Jsonb(record.get("attribute") or []),
            Jsonb(record.get("custom_fields") or []),
            Jsonb(record.get("supplier_quote") or []),
            _integer(record.get("product_developer_uid")),
            _integer(record.get("cg_opt_uid")),
            _text(record.get("pic_url")),
            bool(_integer(record.get("open_status"))),
            Jsonb(record.get("global_tags") or []),
            _decimal(record.get("cg_transport_costs")),
            raw_id,
            Jsonb(record),
        ),
    )


def _upsert_listing(
    connection: psycopg.Connection,
    context: SourceContext,
    record: dict[str, Any],
    raw_id: int,
) -> None:
    connection.execute(
        """
        INSERT INTO stg.lingxing_listing (
            source_account_id, sid, seller_sku, listing_id, local_sku, local_name,
            asin, parent_asin, fnsku, marketplace, currency_code, price, status,
            is_deleted, fulfillment_channel_type, source_opened_at,
            source_updated_at, pair_updated_at,
            operator_info, image_url, item_title, landed_price, listing_price,
            shipping_fee, global_tags, first_order_at, category_rank,
            raw_id, source_payload
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s
        )
        ON CONFLICT (source_account_id, sid, seller_sku) DO UPDATE
        SET listing_id = EXCLUDED.listing_id,
            local_sku = EXCLUDED.local_sku,
            local_name = EXCLUDED.local_name,
            asin = EXCLUDED.asin,
            parent_asin = EXCLUDED.parent_asin,
            fnsku = EXCLUDED.fnsku,
            marketplace = EXCLUDED.marketplace,
            currency_code = EXCLUDED.currency_code,
            price = EXCLUDED.price,
            status = EXCLUDED.status,
            is_deleted = EXCLUDED.is_deleted,
            fulfillment_channel_type = EXCLUDED.fulfillment_channel_type,
            source_opened_at = EXCLUDED.source_opened_at,
            source_updated_at = EXCLUDED.source_updated_at,
            pair_updated_at = EXCLUDED.pair_updated_at,
            operator_info = EXCLUDED.operator_info,
            image_url = EXCLUDED.image_url,
            item_title = EXCLUDED.item_title,
            landed_price = EXCLUDED.landed_price,
            listing_price = EXCLUDED.listing_price,
            shipping_fee = EXCLUDED.shipping_fee,
            global_tags = EXCLUDED.global_tags,
            first_order_at = EXCLUDED.first_order_at,
            category_rank = EXCLUDED.category_rank,
            raw_id = EXCLUDED.raw_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now()
        """,
        (
            context.source_account_id,
            int(record["sid"]),
            _text(record.get("seller_sku")) or "",
            _text(record.get("listing_id")),
            _text(record.get("local_sku")),
            _text(record.get("local_name")),
            _text(record.get("asin")),
            _text(record.get("parent_asin")),
            _text(record.get("fnsku")),
            _text(record.get("marketplace")),
            _text(record.get("currency_code")),
            _decimal(record.get("price")),
            _integer(record.get("status")),
            bool(_integer(record.get("is_delete")) or 0),
            _text(record.get("fulfillment_channel_type")),
            _datetime(record.get("open_date_display")),
            _datetime(record.get("listing_update_date"), UTC),
            _datetime(record.get("pair_update_time"), SHANGHAI),
            Jsonb(record.get("principal_info") or []),
            _text(record.get("small_image_url")),
            _text(record.get("item_name")),
            _decimal(record.get("landed_price")),
            _decimal(record.get("listing_price")),
            _decimal(record.get("shipping")),
            Jsonb(record.get("global_tags") or []),
            _datetime(record.get("first_order_time"))
            and _datetime(record.get("first_order_time")).date(),
            Jsonb(record.get("small_rank") or []),
            raw_id,
            Jsonb(record),
        ),
    )


UPSERT_FUNCTIONS: dict[
    str,
    Callable[[psycopg.Connection, SourceContext, dict[str, Any], int], None],
] = {
    "store": _upsert_store,
    "spu": _upsert_spu,
    "product": _upsert_product,
    "listing": _upsert_listing,
}


def _persist_records(
    connection: psycopg.Connection,
    context: SourceContext,
    resource: str,
    records: Iterable[dict[str, Any]],
    sync_run_id: int,
    stats: SyncStats,
) -> None:
    upsert = UPSERT_FUNCTIONS[resource]
    for record in records:
        raw_id, inserted = _insert_raw(
            connection, context, resource, record, sync_run_id
        )
        upsert(connection, context, record, raw_id)
        stats.rows_read += 1
        if inserted:
            stats.rows_inserted += 1
        else:
            stats.rows_skipped += 1
    _save_progress(connection, sync_run_id, stats)
    connection.commit()


def _records(response: ApiResponse, path: str) -> list[dict[str, Any]]:
    if response.data is None:
        return []
    if not isinstance(response.data, list):
        raise TypeError(f"Expected list response from {path}, got {type(response.data).__name__}")
    return [record for record in response.data if isinstance(record, dict)]


async def _sync_single_page(
    connection: psycopg.Connection,
    context: SourceContext,
    api: RateLimitedLingxingClient,
    *,
    resource: str,
    job_code: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> SyncStats:
    stats = SyncStats()
    run_id = _start_run(connection, context, job_code)
    try:
        response = await api.request(method, path, body=body)
        stats.request_count += 1
        _persist_records(
            connection, context, resource, _records(response, path), run_id, stats
        )
    except Exception as error:
        connection.rollback()
        _finish_run(connection, run_id, "failed", stats, str(error))
        raise
    _finish_run(connection, run_id, "success", stats)
    return stats


async def _sync_paged(
    connection: psycopg.Connection,
    context: SourceContext,
    api: RateLimitedLingxingClient,
    *,
    resource: str,
    job_code: str,
    path: str,
    page_size: int,
    base_body: dict[str, Any] | None = None,
    max_pages: int | None = None,
    checkpoint_partition: str | None = None,
    checkpoint_window: tuple[datetime | None, datetime] | None = None,
    sync_mode: str = "full",
) -> SyncStats:
    stats = SyncStats()
    run_id = _start_run(connection, context, job_code)
    if checkpoint_window is not None:
        _set_run_window(
            connection,
            run_id,
            checkpoint_window[0],
            checkpoint_window[1],
            mode=sync_mode,
        )
    offset = 0
    page = 0
    try:
        while True:
            page += 1
            body = dict(base_body or {})
            body.update({"offset": offset, "length": page_size})
            response = await api.request("POST", path, body=body)
            stats.request_count += 1
            records = _records(response, path)
            _persist_records(
                connection, context, resource, records, run_id, stats
            )

            offset += len(records)
            if not records or len(records) < page_size:
                break
            if response.total is not None and offset >= response.total:
                break
            if max_pages is not None and page >= max_pages:
                break
    except Exception as error:
        connection.rollback()
        _finish_run(connection, run_id, "failed", stats, str(error))
        raise
    _finish_run(connection, run_id, "success", stats)
    if (
        checkpoint_partition is not None
        and checkpoint_window is not None
        and max_pages is None
    ):
        _advance_checkpoints(
            connection,
            context,
            job_code,
            (checkpoint_partition,),
            checkpoint_window[1],
            run_id,
            mode=sync_mode,
        )
    return stats


async def _sync_listings(
    connection: psycopg.Connection,
    context: SourceContext,
    api: RateLimitedLingxingClient,
    max_pages: int | None,
    *,
    full: bool,
    window_end: datetime,
) -> SyncStats:
    stores = connection.execute(
        """
        SELECT sid, store_name
        FROM stg.lingxing_store
        WHERE source_account_id = %s
          AND COALESCE(status, 1) <> 0
        ORDER BY sid
        """,
        (context.source_account_id,),
    ).fetchall()
    if not stores:
        raise RuntimeError("No active stores found; sync stores before listings")

    stats = SyncStats()
    run_id = _start_run(connection, context, "lingxing_listing", "all_stores")
    store_windows = {
        int(sid): _checkpoint_window(
            connection,
            context,
            "lingxing_listing",
            f"sid:{sid}",
            full=full,
            window_end=window_end,
        )
        for sid, _store_name in stores
    }
    starts = [start for start, _end in store_windows.values() if start]
    mode = "full" if full else ("incremental" if starts else "bootstrap_full")
    _set_run_window(
        connection,
        run_id,
        min(starts) if starts else None,
        window_end,
        mode=mode,
    )
    try:
        for sid, store_name in stores:
            window_start, _ = store_windows[int(sid)]
            if window_start is None:
                filters: tuple[tuple[str, dict[str, Any]], ...] = (("full", {}),)
            else:
                filters = (
                    (
                        "listing_update",
                        {
                            "listing_update_start_time": window_start.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"),
                            "listing_update_end_time": window_end.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"),
                        },
                    ),
                    (
                        "pair_update",
                        {
                            "is_pair": 1,
                            "pair_update_start_time": window_start.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S"),
                            "pair_update_end_time": window_end.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S"),
                        },
                    ),
                )

            seen: set[str] = set()
            for filter_name, filter_body in filters:
                offset = 0
                page = 0
                while True:
                    page += 1
                    body = {
                        "sid": str(sid),
                        "offset": offset,
                        "length": 1000,
                        **filter_body,
                    }
                    response = await api.request(
                        "POST", "/erp/sc/data/mws/listing", body=body
                    )
                    stats.request_count += 1
                    records = _records(response, "/erp/sc/data/mws/listing")
                    unique_records: list[dict[str, Any]] = []
                    for record in records:
                        record_id = _source_record_id("listing", record)
                        if record_id not in seen:
                            seen.add(record_id)
                            unique_records.append(record)
                    _persist_records(
                        connection,
                        context,
                        "listing",
                        unique_records,
                        run_id,
                        stats,
                    )
                    offset += len(records)
                    print(
                        f"  listing store={store_name} sid={sid} "
                        f"filter={filter_name} page={page} "
                        f"rows={len(records)} unique={len(unique_records)}",
                        flush=True,
                    )
                    if not records or len(records) < 1000:
                        break
                    if response.total is not None and offset >= response.total:
                        break
                    if max_pages is not None and page >= max_pages:
                        break
    except Exception as error:
        connection.rollback()
        _finish_run(connection, run_id, "failed", stats, str(error))
        raise
    _finish_run(connection, run_id, "success", stats)
    if max_pages is None:
        _advance_checkpoints(
            connection,
            context,
            "lingxing_listing",
            (f"sid:{sid}" for sid, _store_name in stores),
            window_end,
            run_id,
            mode=mode,
        )
    return stats


def _refresh_mdm(connection: psycopg.Connection, context: SourceContext) -> dict[str, int]:
    account_id = context.source_account_id
    system_id = context.source_system_id

    connection.execute(
        """
        INSERT INTO mdm.brand (brand_name)
        SELECT DISTINCT trim(brand_name)
        FROM stg.lingxing_product
        WHERE source_account_id = %s
          AND NULLIF(trim(brand_name), '') IS NOT NULL
        ON CONFLICT (brand_name) DO UPDATE SET updated_at = now()
        """,
        (account_id,),
    )
    connection.execute(
        """
        INSERT INTO mdm.product_category (category_name)
        SELECT DISTINCT trim(category_name)
        FROM stg.lingxing_product
        WHERE source_account_id = %s
          AND NULLIF(trim(category_name), '') IS NOT NULL
        ON CONFLICT (category_name) DO UPDATE SET updated_at = now()
        """,
        (account_id,),
    )
    connection.execute(
        """
        -- 款号层:由领星 model 去重生成;model 缺失时退回 spu 的款号前缀
        INSERT INTO mdm.product_style (
            style_code, style_name, model, lifecycle_status
        )
        SELECT DISTINCT ON (style_code)
            style_code,
            style_name,
            style_code,
            lifecycle_status
        FROM (
            SELECT
                COALESCE(
                    NULLIF(trim(model), ''),
                    NULLIF(split_part(trim(spu), '-', 1), ''),
                    'LX-PS-' || ps_id::text
                ) AS style_code,
                COALESCE(
                    NULLIF(trim(model), ''),
                    NULLIF(split_part(trim(spu), '-', 1), '')
                ) AS style_name,
                CASE status
                    WHEN 0 THEN 'discontinued'
                    WHEN 1 THEN 'active'
                    WHEN 2 THEN 'developing'
                    WHEN 3 THEN 'clearance'
                    ELSE 'unknown'
                END AS lifecycle_status,
                ps_id
            FROM stg.lingxing_spu
            WHERE source_account_id = %s
        ) AS derived
        ORDER BY style_code, ps_id
        ON CONFLICT (style_code) DO UPDATE
        SET style_name = COALESCE(EXCLUDED.style_name, mdm.product_style.style_name),
            model = EXCLUDED.model,
            lifecycle_status = EXCLUDED.lifecycle_status,
            updated_at = now()
        """,
        (account_id,),
    )
    # 花色编码覆盖（迁移 120）：领星 SPU 原码可能是色名式（`AL001-BlueBow`），
    # 业务要求必须是 `款号-色号`（`AL001-26`）。**必须在写入时就换成规范编码**，
    # 否则每班都会把源编码当新花色插回来、把 SKU 从规范花色拉走（实测过）。
    has_colorway_override = bool(
        connection.execute(
            "SELECT to_regclass('mdm.colorway_code_override') IS NOT NULL"
        ).fetchone()[0]
    )
    colorway_code_expr = (
        "COALESCE(o.canonical_colorway_code, "
        "COALESCE(NULLIF(trim(s.spu), ''), 'LX-SPU-' || s.ps_id::text))"
        if has_colorway_override
        else "COALESCE(NULLIF(trim(s.spu), ''), 'LX-SPU-' || s.ps_id::text)"
    )
    colorway_override_join = (
        """
            LEFT JOIN mdm.colorway_code_override AS o
              ON o.enabled
             AND o.source_colorway_code =
                 COALESCE(NULLIF(trim(s.spu), ''), 'LX-SPU-' || s.ps_id::text)"""
        if has_colorway_override
        else ""
    )
    connection.execute(
        f"""
        -- 花色/SPU 层:由领星 spu 生成,挂到对应款号;颜色码从 spu 解析
        INSERT INTO mdm.product_colorway (
            colorway_code, product_style_id, color_code, colorway_name,
            lifecycle_status, source_updated_at
        )
        SELECT
            src.colorway_code,
            src.product_style_id,
            src.color_code,
            src.colorway_name,
            src.lifecycle_status,
            src.source_created_at
        FROM (
            -- 领星允许同一 SPU 编码被重新建档并分配新 ps_id。
            -- colorway_code 是 MDM 业务唯一键，因此同批写入前先取最新来源记录，
            -- 避免单条 INSERT ... ON CONFLICT 二次更新同一目标行。
            SELECT DISTINCT ON ({colorway_code_expr})
                {colorway_code_expr} AS colorway_code,
                pst.product_style_id,
                -- 色号由解析函数给出（1~2 位数字才认，色名如 `-Baby Blue` 留空），
                -- 与 SKU 层同一实现，避免两套规则。
                (x).color_code AS color_code,
                s.spu_name AS colorway_name,
                CASE s.status
                    WHEN 0 THEN 'discontinued'
                    WHEN 1 THEN 'active'
                    WHEN 2 THEN 'developing'
                    WHEN 3 THEN 'clearance'
                    ELSE 'unknown'
                END AS lifecycle_status,
                s.source_created_at
            FROM stg.lingxing_spu AS s
            CROSS JOIN LATERAL mdm.parse_colorway_code(s.spu) AS x
            {colorway_override_join}
            JOIN mdm.product_style AS pst
              ON pst.style_code = COALESCE(
                     NULLIF(trim(s.model), ''),
                     NULLIF(split_part(trim(s.spu), '-', 1), ''),
                     'LX-PS-' || s.ps_id::text
                 )
            WHERE s.source_account_id = %s
            ORDER BY
                {colorway_code_expr},
                s.source_created_at DESC NULLS LAST,
                s.ps_id DESC
        ) AS src
        ON CONFLICT (colorway_code) DO UPDATE
        SET product_style_id = EXCLUDED.product_style_id,
            -- 解析不出色号（色名/畸形编码）时保留库内已有值，不得写回 NULL
            color_code = COALESCE(EXCLUDED.color_code, mdm.product_colorway.color_code),
            colorway_name = EXCLUDED.colorway_name,
            lifecycle_status = EXCLUDED.lifecycle_status,
            source_updated_at = EXCLUDED.source_updated_at,
            updated_at = now()
        """,
        (account_id,),
    )
    connection.execute(
        """
        -- 款号来自识别码解析（`sku` 带历史前缀，不能用于解析）。
        -- 2026-11-12：改用 mdm.parse_sku_identifier()，款号本身含连字符时
        -- （如 `20-YT001-20-XXL`）不会再被截成 `20`。
        INSERT INTO mdm.product_style (
            style_code, style_name, model, lifecycle_status, attributes
        )
        SELECT DISTINCT ON (x.style_code)
            x.style_code,
            x.style_code,
            x.style_code,
            CASE p.status
                WHEN 0 THEN 'discontinued'
                WHEN 1 THEN 'active'
                WHEN 2 THEN 'developing'
                WHEN 3 THEN 'clearance'
                ELSE 'unknown'
            END,
            jsonb_build_object('derived_from_identifier', true)
        FROM stg.lingxing_product AS p
        CROSS JOIN LATERAL mdm.parse_sku_identifier(p.sku_identifier) AS x
        WHERE p.source_account_id = %s
          AND x.style_code IS NOT NULL
        ORDER BY x.style_code,
                 p.source_updated_at DESC NULLS LAST
        ON CONFLICT (style_code) DO NOTHING
        """,
        (account_id,),
    )
    connection.execute(
        """
        -- 识别码前两段固定是花色（款号+色号）。
        INSERT INTO mdm.product_colorway (
            colorway_code, product_style_id, color_code, colorway_name,
            lifecycle_status, source_updated_at, attributes
        )
        SELECT DISTINCT ON (x.style_code || '-' || x.color_code)
            x.style_code || '-' || x.color_code,
            pst.product_style_id,
            x.color_code,
            x.style_code || '-' || x.color_code,
            CASE p.status
                WHEN 0 THEN 'discontinued'
                WHEN 1 THEN 'active'
                WHEN 2 THEN 'developing'
                WHEN 3 THEN 'clearance'
                ELSE 'unknown'
            END,
            p.source_updated_at,
            jsonb_build_object('derived_from_identifier', true)
        FROM stg.lingxing_product AS p
        CROSS JOIN LATERAL mdm.parse_sku_identifier(p.sku_identifier) AS x
        JOIN mdm.product_style AS pst ON pst.style_code = x.style_code
        WHERE p.source_account_id = %s
          AND x.color_code IS NOT NULL
        ORDER BY
            x.style_code || '-' || x.color_code,
            p.source_updated_at DESC NULLS LAST
        ON CONFLICT (colorway_code) DO NOTHING
        """,
        (account_id,),
    )
    connection.execute(
        """
        INSERT INTO mdm.entity_xref (
            entity_type, entity_id, source_system_id, source_account_id,
            source_entity_type, source_record_id, source_business_code
        )
        SELECT
            'product_colorway',
            cw.product_colorway_id,
            %s,
            s.source_account_id,
            'spu',
            s.ps_id::text,
            s.spu
        FROM stg.lingxing_spu AS s
        JOIN mdm.product_colorway AS cw
          ON cw.colorway_code = COALESCE(NULLIF(trim(s.spu), ''), 'LX-SPU-' || s.ps_id::text)
        WHERE s.source_account_id = %s
        ON CONFLICT (source_account_id, source_entity_type, source_record_id)
        WHERE is_current
        DO UPDATE SET
            entity_type = EXCLUDED.entity_type,
            entity_id = EXCLUDED.entity_id,
            source_business_code = EXCLUDED.source_business_code,
            updated_at = now()
        """,
        (system_id, account_id),
    )
    connection.execute(
        """
        -- SKU 层:挂到花色层,款号经花色继承;
        -- 颜色码/尺码码一律从**识别码 sku_identifier** 解析(business_sku 只是
        -- Listing 配对键,带各种历史前缀,不能当编码标准)。
        INSERT INTO mdm.product_sku (
            business_sku, sku_identifier, sku_name, product_colorway_id,
            product_style_id, brand_id, product_category_id, color_code, size_code,
            lifecycle_status, is_combo, source_updated_at,
            image_url, enabled, global_tags, purchase_shipping,
            attributes
        )
        SELECT
            p.sku,
            btrim(p.sku_identifier),
            p.product_name,
            COALESCE(cw.product_colorway_id, parsed_cw.product_colorway_id),
            COALESCE(cw.product_style_id, parsed_cw.product_style_id),
            b.brand_id,
            c.product_category_id,
            -- 颜色/尺码：统一走 mdm.parse_sku_identifier()，与回填/测试同一实现。
            -- 优先左切三段；款号含连字符（`20-YT001-20-XXL`）时改为右切；
            -- 色号必须是 1~2 位数字并补零；解析不了时留空，不猜。
            x.color_code,
            x.size_code,
            CASE p.status
                WHEN 0 THEN 'discontinued'
                WHEN 1 THEN 'active'
                WHEN 2 THEN 'developing'
                WHEN 3 THEN 'clearance'
                ELSE 'unknown'
            END,
            COALESCE(p.is_combo, false),
            p.source_updated_at,
            p.image_url,
            p.enabled,
            p.global_tags,
            p.purchase_shipping,
            jsonb_build_object(
                'lingxing_product_id', p.product_id,
                'sku_identifier', p.sku_identifier,
                'source_attributes', p.attributes,
                'custom_fields', p.custom_fields,
                'developer_uid', p.developer_uid,
                'buyer_uid', p.buyer_uid
            )
        FROM (
            -- business_sku 是公司 SKU 唯一键。来源端重新建档后可能保留
            -- 多个 product_id，MDM 取最近修改/观察到的一条，原始记录仍全部保留。
            SELECT DISTINCT ON (trim(sku)) *
            FROM stg.lingxing_product
            WHERE source_account_id = %s
              AND NULLIF(trim(sku), '') IS NOT NULL
            ORDER BY
                trim(sku),
                source_updated_at DESC NULLS LAST,
                last_seen_at DESC NULLS LAST,
                product_id DESC
        ) AS p
        CROSS JOIN LATERAL mdm.parse_sku_identifier(p.sku_identifier) AS x
        LEFT JOIN mdm.entity_xref AS sx
          ON sx.source_account_id = p.source_account_id
         AND sx.source_entity_type = 'spu'
         AND sx.source_record_id = p.ps_id::text
         AND sx.is_current
        LEFT JOIN mdm.product_colorway AS cw
          ON cw.product_colorway_id = sx.entity_id
        LEFT JOIN mdm.product_colorway AS parsed_cw
          ON btrim(p.sku_identifier) ~ '^[^-]+-[^-]+-.+$'
         AND parsed_cw.colorway_code =
             split_part(btrim(p.sku_identifier), '-', 1) || '-' ||
             split_part(btrim(p.sku_identifier), '-', 2)
        LEFT JOIN mdm.brand AS b ON b.brand_name = NULLIF(trim(p.brand_name), '')
        LEFT JOIN mdm.product_category AS c
          ON c.category_name = NULLIF(trim(p.category_name), '')
        ON CONFLICT (business_sku) DO UPDATE
        SET sku_identifier = COALESCE(
                EXCLUDED.sku_identifier, mdm.product_sku.sku_identifier
            ),
            sku_name = EXCLUDED.sku_name,
            product_colorway_id = COALESCE(
                EXCLUDED.product_colorway_id,
                mdm.product_sku.product_colorway_id
            ),
            product_style_id = COALESCE(
                EXCLUDED.product_style_id,
                mdm.product_sku.product_style_id
            ),
            brand_id = EXCLUDED.brand_id,
            product_category_id = EXCLUDED.product_category_id,
            color_code = COALESCE(EXCLUDED.color_code, mdm.product_sku.color_code),
            size_code = COALESCE(EXCLUDED.size_code, mdm.product_sku.size_code),
            lifecycle_status = EXCLUDED.lifecycle_status,
            is_combo = EXCLUDED.is_combo,
            source_updated_at = EXCLUDED.source_updated_at,
            image_url = EXCLUDED.image_url,
            enabled = EXCLUDED.enabled,
            global_tags = EXCLUDED.global_tags,
            purchase_shipping = EXCLUDED.purchase_shipping,
            attributes = mdm.product_sku.attributes || EXCLUDED.attributes,
            updated_at = now()
        """,
        (account_id,),
    )
    connection.execute(
        """
        INSERT INTO mdm.entity_xref (
            entity_type, entity_id, source_system_id, source_account_id,
            source_entity_type, source_record_id, source_business_code
        )
        SELECT
            'product_sku',
            ps.product_sku_id,
            %s,
            p.source_account_id,
            'product',
            p.product_id::text,
            p.sku
        FROM stg.lingxing_product AS p
        JOIN mdm.product_sku AS ps ON ps.business_sku = p.sku
        WHERE p.source_account_id = %s
          AND NULLIF(trim(p.sku), '') IS NOT NULL
        ON CONFLICT (source_account_id, source_entity_type, source_record_id)
        WHERE is_current
        DO UPDATE SET
            entity_id = EXCLUDED.entity_id,
            source_business_code = EXCLUDED.source_business_code,
            updated_at = now()
        """,
        (system_id, account_id),
    )
    # 款号覆盖（迁移 114，2026-11-17）。
    # 领星部分 SPU 的 model 填的是平台前缀(90/20/DH/MJT/YZ/CD)、工厂码(GZ52-46)
    # 或数字 id(3634)，多个真实款因此被并进同一个假款号，按款号汇总会算错。
    # 覆盖表 mdm.sku_style_override 按 SKU 记录正确款号，必须紧跟在上面的
    # product_sku upsert 之后、同一个事务里执行：来源值刚写完就被 re-point，
    # 本班结束后的下游（DWS/业务表）拿到的才是正确款号。
    # 迁移未执行时静默跳过，不影响商品同步。
    if connection.execute(
        "SELECT to_regclass('mdm.sku_style_override') IS NOT NULL"
    ).fetchone()[0]:
        override_enabled, override_moved, override_missing = connection.execute(
            "SELECT * FROM mdm.apply_sku_style_overrides()"
        ).fetchone()
        if override_moved or override_missing:
            print(
                f"款号覆盖: 启用 {override_enabled} 条，本班移动 {override_moved} 个 SKU，"
                f"SKU 已不存在 {override_missing} 条",
                flush=True,
            )
    # 花色编码覆盖（迁移 120，2026-11-18）。
    # 业务确认花色编码必须是 `款号-色号`（`YT101-05`），不能是色名
    # （`YT101-Camel`）。覆盖表记录「来源编码 → 规范编码」，必须紧跟 SKU
    # upsert 之后、同一事务内应用，否则下游 DWS/业务表仍拿旧编码。
    # 只做「目标编码不存在」的安全改名；目标已存在的合并场景函数只计数不处理。
    if connection.execute(
        "SELECT to_regclass('mdm.colorway_code_override') IS NOT NULL"
    ).fetchone()[0]:
        cw_enabled, cw_renamed, cw_conflicts = connection.execute(
            "SELECT * FROM mdm.apply_colorway_code_overrides()"
        ).fetchone()
        if cw_renamed or cw_conflicts:
            print(
                f"花色编码覆盖: 启用 {cw_enabled} 条，本班改名 {cw_renamed} 条，"
                f"待合并冲突 {cw_conflicts} 条",
                flush=True,
            )
    # 编码规范校验:格式不符 -> 异常;格式正确或属于历史存量后自动关闭旧异常。
    # 历史存量（LEGACY_SKU_FREEZE_DATE 之前建档）先补标记，避免每天重复告警。
    connection.execute(LEGACY_SKU_GRANDFATHER_MARK_SQL)
    connection.execute(SKU_FORMAT_EXCEPTION_INSERT_SQL, (account_id,))
    connection.execute(SKU_FORMAT_EXCEPTION_RESOLVE_SQL, (account_id,))
    # 尺码字典校验已停用，只关闭历史遗留的 size_code_unknown
    connection.execute(SIZE_CODE_EXCEPTION_RESOLVE_SQL, (account_id,))
    connection.execute(
        """
        INSERT INTO mdm.marketplace (
            channel_id, external_marketplace_id, marketplace_name, country_code
        )
        SELECT DISTINCT
            ch.channel_id,
            COALESCE(NULLIF(s.marketplace_id, ''), 'lingxing-mid:' || COALESCE(s.mid, s.sid)::text),
            s.country,
            NULL
        FROM stg.lingxing_store AS s
        CROSS JOIN mdm.channel AS ch
        WHERE s.source_account_id = %s
          AND ch.channel_code = 'amazon'
        ON CONFLICT (channel_id, external_marketplace_id) DO UPDATE
        SET marketplace_name = EXCLUDED.marketplace_name,
            updated_at = now()
        """,
        (account_id,),
    )
    connection.execute(
        """
        INSERT INTO mdm.store (
            channel_id, store_code, store_name, external_seller_id,
            marketplace_id, region_code, country_name, status, attributes
        )
        SELECT
            ch.channel_id,
            'amazon:' || COALESCE(NULLIF(s.seller_id, ''), 'unknown') || ':' ||
                COALESCE(NULLIF(s.marketplace_id, ''), 'sid-' || s.sid::text),
            s.store_name,
            s.seller_id,
            mp.marketplace_id,
            s.region,
            s.country,
            CASE s.status
                WHEN 0 THEN 'sync_stopped'
                WHEN 1 THEN 'active'
                WHEN 2 THEN 'authorization_error'
                WHEN 3 THEN 'service_suspended'
                ELSE 'unknown'
            END,
            jsonb_build_object('lingxing_sid', s.sid, 'seller_account_id', s.seller_account_id)
        FROM stg.lingxing_store AS s
        CROSS JOIN mdm.channel AS ch
        JOIN mdm.marketplace AS mp
          ON mp.channel_id = ch.channel_id
         AND mp.external_marketplace_id = COALESCE(
                NULLIF(s.marketplace_id, ''),
                'lingxing-mid:' || COALESCE(s.mid, s.sid)::text
             )
        WHERE s.source_account_id = %s
          AND ch.channel_code = 'amazon'
        ON CONFLICT (store_code) DO UPDATE
        SET store_name = EXCLUDED.store_name,
            external_seller_id = EXCLUDED.external_seller_id,
            marketplace_id = EXCLUDED.marketplace_id,
            region_code = EXCLUDED.region_code,
            country_name = EXCLUDED.country_name,
            status = EXCLUDED.status,
            attributes = mdm.store.attributes || EXCLUDED.attributes,
            updated_at = now()
        """,
        (account_id,),
    )
    connection.execute(
        """
        INSERT INTO mdm.entity_xref (
            entity_type, entity_id, source_system_id, source_account_id,
            source_entity_type, source_record_id, source_business_code
        )
        SELECT
            'store',
            ms.store_id,
            %s,
            s.source_account_id,
            'store',
            s.sid::text,
            s.store_name
        FROM stg.lingxing_store AS s
        JOIN mdm.store AS ms
          ON ms.store_code = 'amazon:' || COALESCE(NULLIF(s.seller_id, ''), 'unknown') || ':' ||
             COALESCE(NULLIF(s.marketplace_id, ''), 'sid-' || s.sid::text)
        WHERE s.source_account_id = %s
        ON CONFLICT (source_account_id, source_entity_type, source_record_id)
        WHERE is_current
        DO UPDATE SET
            entity_id = EXCLUDED.entity_id,
            source_business_code = EXCLUDED.source_business_code,
            updated_at = now()
        """,
        (system_id, account_id),
    )
    connection.execute(
        """
        INSERT INTO mdm.channel_listing (
            store_id, product_sku_id, seller_sku, listing_id, asin,
            parent_asin, fnsku, listing_name, currency_code, current_price,
            fulfillment_type, status, source_updated_at,
            image_url, main_image_url, item_title, landed_price, listing_price,
            global_tags, first_order_at, category_rank,
            fbm_available_qty, fba_available_qty, fba_reserved_qty,
            fba_unsellable_qty, fba_inbound_qty,
            sales_30d_qty, sales_30d_amount,
            review_count, rating_score, brand_name, category_name,
            best_seller_rank,
            attributes
        )
        SELECT
            sx.entity_id,
            ps.product_sku_id,
            l.seller_sku,
            l.listing_id,
            l.asin,
            l.parent_asin,
            l.fnsku,
            l.local_name,
            l.currency_code,
            l.price,
            l.fulfillment_channel_type,
            CASE
                WHEN l.is_deleted THEN 'deleted'
                WHEN l.status = 1 THEN 'active'
                WHEN l.status = 0 THEN 'inactive'
                ELSE 'unknown'
            END,
            l.source_updated_at,
            l.image_url,
            CASE
                WHEN l.image_url IS NOT NULL AND l.image_url LIKE '%%._S%%_.%%'
                THEN regexp_replace(l.image_url, '\\._S[LM][0-9]+_\\.', '.')
                ELSE l.image_url
            END,
            l.item_title,
            l.landed_price,
            l.listing_price,
            l.global_tags,
            l.first_order_at,
            l.category_rank,
            CASE
                WHEN NULLIF(l.source_payload->>'quantity', '') IS NOT NULL
                    THEN (l.source_payload->>'quantity')::integer
            END,
            CASE
                WHEN NULLIF(l.source_payload->>'afn_fulfillable_quantity', '') IS NOT NULL
                    THEN (l.source_payload->>'afn_fulfillable_quantity')::integer
            END,
            CASE
                WHEN NULLIF(l.source_payload->>'afn_reserved_quantity', '') IS NOT NULL
                    THEN (l.source_payload->>'afn_reserved_quantity')::integer
            END,
            CASE
                WHEN NULLIF(l.source_payload->>'afn_unsellable_quantity', '') IS NOT NULL
                    THEN (l.source_payload->>'afn_unsellable_quantity')::integer
            END,
            COALESCE(
                NULLIF(l.source_payload->>'afn_inbound_shipped_quantity', '')::integer,
                0
            ) + COALESCE(
                NULLIF(l.source_payload->>'afn_inbound_working_quantity', '')::integer,
                0
            ) + COALESCE(
                NULLIF(l.source_payload->>'afn_inbound_receiving_quantity', '')::integer,
                0
            ),
            CASE
                WHEN NULLIF(l.source_payload->>'thirty_volume', '') IS NOT NULL
                    THEN (l.source_payload->>'thirty_volume')::integer
            END,
            CASE
                WHEN NULLIF(l.source_payload->>'thirty_amount', '') IS NOT NULL
                    THEN (l.source_payload->>'thirty_amount')::numeric
            END,
            CASE
                WHEN NULLIF(l.source_payload->>'review_num', '') IS NOT NULL
                    THEN (l.source_payload->>'review_num')::integer
            END,
            CASE
                WHEN NULLIF(l.source_payload->>'last_star', '') IS NOT NULL
                    THEN (l.source_payload->>'last_star')::numeric
            END,
            NULLIF(btrim(l.source_payload->>'seller_brand'), ''),
            COALESCE(
                NULLIF(
                    NULLIF(
                        btrim(l.source_payload->'seller_category_new'->>0),
                        ''
                    ),
                    '[]'
                ),
                CASE
                    WHEN NULLIF(btrim(l.source_payload->>'seller_category'), '') IS NULL
                        THEN NULL
                    WHEN btrim(l.source_payload->>'seller_category') ~ '^\\[.*\\]$'
                        THEN NULLIF(
                            NULLIF(
                                btrim(
                                    (l.source_payload->>'seller_category')::jsonb->>0
                                ),
                                ''
                            ),
                            '[]'
                        )
                    ELSE NULLIF(btrim(l.source_payload->>'seller_category'), '')
                END
            ),
            CASE
                WHEN NULLIF(l.source_payload->>'seller_rank', '') IS NOT NULL
                    THEN (l.source_payload->>'seller_rank')::integer
            END,
            jsonb_build_object(
                'lingxing_sid', l.sid,
                'local_sku', l.local_sku,
                'marketplace', l.marketplace,
                'operator_info', l.operator_info
            )
        FROM stg.lingxing_listing AS l
        JOIN mdm.entity_xref AS sx
          ON sx.source_account_id = l.source_account_id
         AND sx.source_entity_type = 'store'
         AND sx.source_record_id = l.sid::text
         AND sx.is_current
        LEFT JOIN mdm.product_sku AS ps ON ps.business_sku = l.local_sku
        WHERE l.source_account_id = %s
        ON CONFLICT (store_id, seller_sku) DO UPDATE
        SET product_sku_id = EXCLUDED.product_sku_id,
            listing_id = EXCLUDED.listing_id,
            asin = EXCLUDED.asin,
            parent_asin = EXCLUDED.parent_asin,
            fnsku = EXCLUDED.fnsku,
            listing_name = EXCLUDED.listing_name,
            currency_code = EXCLUDED.currency_code,
            current_price = EXCLUDED.current_price,
            fulfillment_type = EXCLUDED.fulfillment_type,
            status = EXCLUDED.status,
            source_updated_at = EXCLUDED.source_updated_at,
            image_url = EXCLUDED.image_url,
            main_image_url = EXCLUDED.main_image_url,
            item_title = EXCLUDED.item_title,
            landed_price = EXCLUDED.landed_price,
            listing_price = EXCLUDED.listing_price,
            global_tags = EXCLUDED.global_tags,
            first_order_at = EXCLUDED.first_order_at,
            category_rank = EXCLUDED.category_rank,
            fbm_available_qty = EXCLUDED.fbm_available_qty,
            fba_available_qty = EXCLUDED.fba_available_qty,
            fba_reserved_qty = EXCLUDED.fba_reserved_qty,
            fba_unsellable_qty = EXCLUDED.fba_unsellable_qty,
            fba_inbound_qty = EXCLUDED.fba_inbound_qty,
            sales_30d_qty = EXCLUDED.sales_30d_qty,
            sales_30d_amount = EXCLUDED.sales_30d_amount,
            review_count = EXCLUDED.review_count,
            rating_score = EXCLUDED.rating_score,
            brand_name = EXCLUDED.brand_name,
            category_name = EXCLUDED.category_name,
            best_seller_rank = EXCLUDED.best_seller_rank,
            attributes = mdm.channel_listing.attributes || EXCLUDED.attributes,
            updated_at = now()
        """,
        (account_id,),
    )
    connection.execute(
        """
        INSERT INTO mdm.entity_xref (
            entity_type, entity_id, source_system_id, source_account_id,
            source_entity_type, source_record_id, source_business_code
        )
        SELECT
            'channel_listing',
            cl.channel_listing_id,
            %s,
            l.source_account_id,
            'listing',
            l.sid::text || ':' || l.seller_sku,
            l.seller_sku
        FROM stg.lingxing_listing AS l
        JOIN mdm.entity_xref AS sx
          ON sx.source_account_id = l.source_account_id
         AND sx.source_entity_type = 'store'
         AND sx.source_record_id = l.sid::text
         AND sx.is_current
        JOIN mdm.channel_listing AS cl
          ON cl.store_id = sx.entity_id
         AND cl.seller_sku = l.seller_sku
        WHERE l.source_account_id = %s
        ON CONFLICT (source_account_id, source_entity_type, source_record_id)
        WHERE is_current
        DO UPDATE SET
            entity_id = EXCLUDED.entity_id,
            source_business_code = EXCLUDED.source_business_code,
            updated_at = now()
        """,
        (system_id, account_id),
    )
    connection.execute(
        """
        UPDATE meta.data_exception AS e
        SET status = 'resolved',
            resolved_at = now(),
            updated_at = now()
        WHERE e.source_account_id = %s
          AND e.exception_code = 'listing_local_sku_missing'
          AND e.status IN ('open', 'assigned')
          AND EXISTS (
              SELECT 1
              FROM stg.lingxing_listing AS l
              WHERE l.source_account_id = e.source_account_id
                AND l.sid::text || ':' || l.seller_sku = e.source_record_id
                AND NULLIF(trim(l.local_sku), '') IS NOT NULL
          )
        """,
        (account_id,),
    )
    connection.execute(
        """
        INSERT INTO meta.data_exception (
            exception_code, severity, source_account_id, resource_code,
            source_record_id, entity_type, fingerprint, message, details
        )
        SELECT
            'listing_local_sku_missing',
            'error',
            l.source_account_id,
            'listing',
            l.sid::text || ':' || l.seller_sku,
            'channel_listing',
            md5(
                'listing_local_sku_missing:' || l.source_account_id::text || ':' ||
                l.sid::text || ':' || l.seller_sku
            ),
            'Listing 缺少领星产品管理 local_sku 配对',
            jsonb_build_object(
                'sid', l.sid,
                'seller_sku', l.seller_sku,
                'local_sku', l.local_sku,
                'asin', l.asin
            )
        FROM stg.lingxing_listing AS l
        WHERE l.source_account_id = %s
          AND NULLIF(trim(l.local_sku), '') IS NULL
        ON CONFLICT (fingerprint) WHERE status IN ('open', 'assigned')
        DO UPDATE SET
            last_seen_at = now(),
            message = EXCLUDED.message,
            details = EXCLUDED.details,
            updated_at = now()
        """,
        (account_id,),
    )
    connection.execute(
        """
        INSERT INTO dws.catalog_mapping_daily (
            metric_date, source_account_id, store_count, style_count, sku_count,
            listing_count, mapped_listing_count, unmapped_listing_count,
            missing_style_sku_count, calculated_at
        )
        SELECT
            CURRENT_DATE,
            %s,
            (SELECT count(*) FROM stg.lingxing_store WHERE source_account_id = %s),
            (SELECT count(DISTINCT COALESCE(
                NULLIF(trim(model), ''),
                NULLIF(split_part(trim(spu), '-', 1), ''),
                'LX-PS-' || ps_id::text
             )) FROM stg.lingxing_spu WHERE source_account_id = %s),
            (SELECT count(*) FROM stg.lingxing_product WHERE source_account_id = %s),
            (SELECT count(*) FROM stg.lingxing_listing WHERE source_account_id = %s),
            (
                SELECT count(*)
                FROM stg.lingxing_listing AS l
                JOIN mdm.product_sku AS ps ON ps.business_sku = l.local_sku
                WHERE l.source_account_id = %s
            ),
            (
                SELECT count(*)
                FROM stg.lingxing_listing AS l
                LEFT JOIN mdm.product_sku AS ps ON ps.business_sku = l.local_sku
                WHERE l.source_account_id = %s
                  AND ps.product_sku_id IS NULL
            ),
            (
                SELECT count(*)
                FROM stg.lingxing_product AS p
                JOIN mdm.product_sku AS ps ON ps.business_sku = p.sku
                WHERE p.source_account_id = %s
                  AND ps.product_style_id IS NULL
            ),
            now()
        ON CONFLICT (metric_date, source_account_id) DO UPDATE
        SET store_count = EXCLUDED.store_count,
            style_count = EXCLUDED.style_count,
            sku_count = EXCLUDED.sku_count,
            listing_count = EXCLUDED.listing_count,
            mapped_listing_count = EXCLUDED.mapped_listing_count,
            unmapped_listing_count = EXCLUDED.unmapped_listing_count,
            missing_style_sku_count = EXCLUDED.missing_style_sku_count,
            calculated_at = now()
        """,
        (account_id,) * 8,
    )
    connection.commit()

    row = connection.execute(
        """
        SELECT
            store_count,
            style_count,
            sku_count,
            listing_count,
            mapped_listing_count,
            unmapped_listing_count,
            missing_style_sku_count
        FROM dws.catalog_mapping_daily
        WHERE metric_date = CURRENT_DATE
          AND source_account_id = %s
        """,
        (account_id,),
    ).fetchone()
    labels = (
        "stores",
        "styles",
        "skus",
        "listings",
        "mapped_listings",
        "unmapped_listings",
        "skus_without_style",
    )
    return dict(zip(labels, row, strict=True))


async def _run(
    resources: tuple[str, ...],
    max_pages: int | None,
    *,
    full: bool = False,
) -> None:
    client = LingxingClient()
    api = RateLimitedLingxingClient(client)
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            window_end = datetime.now(UTC).replace(microsecond=0)
            for resource in resources:
                print(f"Syncing {resource}...", flush=True)
                if resource == "stores":
                    stats = await _sync_single_page(
                        connection,
                        context,
                        api,
                        resource="store",
                        job_code="lingxing_store",
                        method="GET",
                        path="/erp/sc/data/seller/lists",
                    )
                elif resource == "spus":
                    stats = await _sync_paged(
                        connection,
                        context,
                        api,
                        resource="spu",
                        job_code="lingxing_spu",
                        path="/erp/sc/routing/storage/spu/spuList",
                        page_size=200,
                        max_pages=max_pages,
                    )
                elif resource == "products":
                    product_window = _checkpoint_window(
                        connection,
                        context,
                        "lingxing_product",
                        "default",
                        full=full,
                        window_end=window_end,
                    )
                    product_body: dict[str, Any] = {}
                    if product_window[0] is not None:
                        product_body = {
                            "update_time_start": int(product_window[0].timestamp()),
                            "update_time_end": int(product_window[1].timestamp()),
                        }
                    product_mode = (
                        "full"
                        if full
                        else (
                            "incremental"
                            if product_window[0] is not None
                            else "bootstrap_full"
                        )
                    )
                    stats = await _sync_paged(
                        connection,
                        context,
                        api,
                        resource="product",
                        job_code="lingxing_product",
                        path="/erp/sc/routing/data/local_inventory/productList",
                        page_size=1000,
                        base_body=product_body,
                        max_pages=max_pages,
                        checkpoint_partition="default",
                        checkpoint_window=product_window,
                        sync_mode=product_mode,
                    )
                elif resource == "listings":
                    stats = await _sync_listings(
                        connection,
                        context,
                        api,
                        max_pages=max_pages,
                        full=full,
                        window_end=window_end,
                    )
                else:
                    raise ValueError(f"Unsupported resource: {resource}")
                print(
                    f"  completed rows={stats.rows_read} "
                    f"new_raw={stats.rows_inserted} duplicate_raw={stats.rows_skipped} "
                    f"requests={stats.request_count}",
                    flush=True,
                )

            summary = _refresh_mdm(connection, context)
            print("Catalog summary:", flush=True)
            for key, value in summary.items():
                print(f"  {key}={value}", flush=True)
    finally:
        await client.close()


def _parse_resources(value: str) -> tuple[str, ...]:
    requested = tuple(part.strip() for part in value.split(",") if part.strip())
    unknown = sorted(set(requested) - set(RESOURCE_ORDER))
    if unknown:
        raise argparse.ArgumentTypeError(
            f"Unknown resources: {', '.join(unknown)}; choose from {', '.join(RESOURCE_ORDER)}"
        )
    return tuple(resource for resource in RESOURCE_ORDER if resource in requested)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sync Lingxing stores, SPUs, products, and Amazon listings"
    )
    parser.add_argument(
        "--resources",
        type=_parse_resources,
        default=RESOURCE_ORDER,
        help="Comma-separated resources: stores,spus,products,listings",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        help="Limit pages per resource/store for a controlled test run",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Ignore checkpoints and run a full reconciliation",
    )
    args = parser.parse_args()
    asyncio.run(_run(args.resources, args.max_pages, full=args.full))


if __name__ == "__main__":
    main()
