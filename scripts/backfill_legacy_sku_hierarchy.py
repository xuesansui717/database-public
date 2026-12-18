from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from typing import Iterable

from check_connection import database_connection
from sync_lingxing_catalog import parse_legacy_business_sku


@dataclass(frozen=True)
class LegacySkuRow:
    business_sku: str
    product_name: str | None
    sku_identifier: str | None
    lifecycle_status: str | None


def _load_candidates(connection) -> list[LegacySkuRow]:
    rows = connection.execute(
        """
        WITH latest_product AS (
            SELECT DISTINCT ON (trim(sku))
                trim(sku) AS business_sku,
                product_name,
                NULLIF(trim(sku_identifier), '') AS sku_identifier
            FROM stg.lingxing_product
            WHERE NULLIF(trim(sku), '') IS NOT NULL
            ORDER BY
                trim(sku),
                source_updated_at DESC NULLS LAST,
                last_seen_at DESC NULLS LAST,
                product_id DESC
        )
        SELECT
            ps.business_sku,
            lp.product_name,
            lp.sku_identifier,
            ps.lifecycle_status
        FROM mdm.product_sku AS ps
        JOIN latest_product AS lp USING (business_sku)
        WHERE (
              ps.product_style_id IS NULL
              OR COALESCE(
                  (ps.attributes ->> 'legacy_sku_grandfathered')::boolean,
                  false
              )
          )
          AND ps.business_sku !~
              '^[A-Z]{2}[0-9]{3}[A-Z][0-9]{2}-[0-9]{2}-[A-Z0-9]{1,4}$'
        ORDER BY ps.business_sku
        """
    ).fetchall()
    return [LegacySkuRow(*row) for row in rows]


def _parsed_rows(connection) -> tuple[list[tuple[LegacySkuRow, dict]], list[LegacySkuRow]]:
    known_sizes = {
        row[0] for row in connection.execute("SELECT size_code FROM mdm.size_code")
    }
    parsed: list[tuple[LegacySkuRow, dict]] = []
    unresolved: list[LegacySkuRow] = []
    for row in _load_candidates(connection):
        result = parse_legacy_business_sku(
            row.business_sku,
            product_name=row.product_name,
            sku_identifier=row.sku_identifier,
            known_size_codes=known_sizes,
        )
        if result is None:
            unresolved.append(row)
        else:
            parsed.append((row, result))
    return parsed, unresolved


def _deduplicate(values: Iterable[tuple]) -> list[tuple]:
    return list(dict.fromkeys(values))


def run(*, apply: bool, profile: str) -> None:
    with database_connection(profile=profile) as connection:
        parsed, unresolved = _parsed_rows(connection)
        counts = Counter(
            "with_colorway" if result["colorway_code"] else "style_only"
            for _row, result in parsed
        )
        print(
            "legacy candidates="
            f"{len(parsed) + len(unresolved)} parsed={len(parsed)} "
            f"with_colorway={counts['with_colorway']} "
            f"style_only={counts['style_only']} unresolved={len(unresolved)}"
        )
        for row, result in parsed[:12]:
            print(
                f"  {row.business_sku} -> "
                f"款号={result['style_code']} "
                f"花色={result['colorway_code'] or '-'} "
                f"尺码={result['size_code'] or '-'}"
            )
        for row in unresolved[:12]:
            print(f"  unresolved: {row.business_sku} ({row.product_name or '-'})")

        if not apply:
            connection.rollback()
            print("dry-run only; pass --apply to write changes")
            return

        styles = _deduplicate(
            (
                result["style_code"],
                result["style_code"],
                result["style_code"],
                row.lifecycle_status or "unknown",
            )
            for row, result in parsed
        )
        colorways = _deduplicate(
            (
                result["colorway_code"],
                result["style_code"],
                result["color_code"],
                result["colorway_code"],
                row.lifecycle_status or "unknown",
            )
            for row, result in parsed
            if result["colorway_code"]
        )

        with connection.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO mdm.product_style (
                    style_code, style_name, model, lifecycle_status, attributes
                )
                VALUES (%s, %s, %s, %s, '{"legacy_sku_grandfathered": true}'::jsonb)
                ON CONFLICT (style_code) DO NOTHING
                """,
                styles,
            )
            cursor.executemany(
                """
                INSERT INTO mdm.product_colorway (
                    colorway_code, product_style_id, color_code, colorway_name,
                    lifecycle_status, attributes
                )
                SELECT
                    %s, pst.product_style_id, %s, %s, %s,
                    '{"legacy_sku_grandfathered": true}'::jsonb
                FROM mdm.product_style AS pst
                WHERE pst.style_code = %s
                ON CONFLICT (colorway_code) DO NOTHING
                """,
                [
                    (colorway, color_code, colorway_name, status, style)
                    for colorway, style, color_code, colorway_name, status in colorways
                ],
            )
            cursor.executemany(
                """
                UPDATE mdm.product_sku AS ps
                SET product_style_id = pst.product_style_id,
                    product_colorway_id = cw.product_colorway_id,
                    color_code = COALESCE(%s, ps.color_code),
                    size_code = COALESCE(%s, ps.size_code),
                    attributes = ps.attributes || jsonb_build_object(
                        'legacy_sku_grandfathered', true,
                        'legacy_style_code', %s::text,
                        'legacy_colorway_code', %s::text,
                        'legacy_split_source', 'product_name_and_business_sku',
                        'legacy_split_at', now()
                    ),
                    updated_at = now()
                FROM mdm.product_style AS pst
                LEFT JOIN mdm.product_colorway AS cw
                  ON cw.colorway_code = %s
                 AND cw.product_style_id = pst.product_style_id
                WHERE ps.business_sku = %s
                  AND pst.style_code = %s
                """,
                [
                    (
                        result["color_code"],
                        result["size_code"],
                        result["style_code"],
                        result["colorway_code"],
                        result["colorway_code"],
                        row.business_sku,
                        result["style_code"],
                    )
                    for row, result in parsed
                ],
            )

        connection.execute(
            """
            UPDATE meta.data_exception AS e
            SET status = 'resolved', resolved_at = now(), updated_at = now()
            WHERE e.exception_code = 'sku_format_invalid'
              AND e.status IN ('open', 'assigned')
              AND EXISTS (
                  SELECT 1
                  FROM mdm.product_sku AS ps
                  WHERE ps.business_sku = e.details ->> 'sku'
                    AND COALESCE(
                        (ps.attributes ->> 'legacy_sku_grandfathered')::boolean,
                        false
                    )
              )
            """
        )
        connection.commit()

        validation = connection.execute(
            """
            SELECT
                count(*) FILTER (
                    WHERE COALESCE(
                        (attributes ->> 'legacy_sku_grandfathered')::boolean,
                        false
                    )
                ) AS grandfathered,
                count(*) FILTER (WHERE product_style_id IS NULL) AS missing_style,
                count(*) FILTER (WHERE product_colorway_id IS NULL) AS missing_colorway
            FROM mdm.product_sku
            """
        ).fetchone()
        print(
            "applied: "
            f"grandfathered={validation[0]} "
            f"all_missing_style={validation[1]} "
            f"all_missing_colorway={validation[2]}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="One-time backfill for grandfathered legacy SKU hierarchy"
    )
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--profile", default="admin")
    args = parser.parse_args()
    run(apply=args.apply, profile=args.profile)


if __name__ == "__main__":
    main()
