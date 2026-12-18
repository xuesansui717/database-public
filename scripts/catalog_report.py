from __future__ import annotations

from check_connection import database_connection


def main() -> None:
    with database_connection(profile="sync") as connection:
        summary = connection.execute(
            """
            SELECT
                metric_date,
                store_count,
                style_count,
                sku_count,
                listing_count,
                mapped_listing_count,
                unmapped_listing_count,
                missing_style_sku_count,
                calculated_at
            FROM dws.catalog_mapping_daily
            ORDER BY metric_date DESC
            LIMIT 1
            """
        ).fetchone()

        listing_coverage = connection.execute(
            """
            WITH per_store AS (
                SELECT
                    s.sid,
                    count(l.seller_sku) AS listing_count
                FROM stg.lingxing_store AS s
                LEFT JOIN stg.lingxing_listing AS l
                  ON l.source_account_id = s.source_account_id
                 AND l.sid = s.sid
                GROUP BY s.sid
            )
            SELECT
                count(*) AS store_count,
                count(*) FILTER (WHERE listing_count = 0) AS zero_listing_stores,
                count(*) FILTER (WHERE listing_count >= 1000) AS stores_at_page_cap,
                max(listing_count) AS max_listings_in_sample
            FROM per_store
            """
        ).fetchone()

        product_style_coverage = connection.execute(
            """
            SELECT
                count(*) AS product_count,
                count(*) FILTER (WHERE p.ps_id IS NOT NULL) AS products_with_ps_id,
                count(*) FILTER (WHERE s.ps_id IS NOT NULL) AS products_with_synced_spu
            FROM stg.lingxing_product AS p
            LEFT JOIN stg.lingxing_spu AS s
              ON s.source_account_id = p.source_account_id
             AND s.ps_id = p.ps_id
            """
        ).fetchone()

        listing_product_coverage = connection.execute(
            """
            SELECT
                count(*) AS listing_count,
                count(*) FILTER (WHERE NULLIF(trim(l.local_sku), '') IS NULL)
                    AS listings_without_local_sku,
                count(*) FILTER (WHERE p.product_id IS NOT NULL)
                    AS listings_matching_synced_product,
                count(*) FILTER (
                    WHERE NULLIF(trim(l.local_sku), '') IS NOT NULL
                      AND p.product_id IS NULL
                ) AS listings_outside_product_sample
            FROM stg.lingxing_listing AS l
            LEFT JOIN stg.lingxing_product AS p
              ON p.source_account_id = l.source_account_id
             AND p.sku = l.local_sku
            """
        ).fetchone()

        exception_breakdown = connection.execute(
            """
            SELECT exception_code, status, count(*)
            FROM meta.data_exception
            GROUP BY exception_code, status
            ORDER BY exception_code, status
            """
        ).fetchall()

    if summary is None:
        raise SystemExit("No catalog summary found; run sync_lingxing_catalog.py first")

    (
        metric_date,
        stores,
        styles,
        skus,
        listings,
        mapped,
        unmapped,
        missing_style,
        calculated_at,
    ) = summary
    print(f"Catalog snapshot: date={metric_date}, calculated_at={calculated_at}")
    print(
        f"  stores={stores}, styles={styles}, skus={skus}, listings={listings}, "
        f"mapped={mapped}, unmapped={unmapped}, skus_without_style={missing_style}"
    )

    stores, zero_stores, capped_stores, max_sample = listing_coverage
    print(
        f"Listing sample coverage: stores={stores}, zero_listing_stores={zero_stores}, "
        f"stores_at_1000_row_cap={capped_stores}, max_rows_per_store={max_sample}"
    )

    products, with_ps_id, with_synced_spu = product_style_coverage
    print(
        f"Product/SPU sample coverage: products={products}, with_ps_id={with_ps_id}, "
        f"matching_synced_spu={with_synced_spu}"
    )

    listings, no_local_sku, matching_product, outside_sample = listing_product_coverage
    print(
        f"Listing/product sample coverage: listings={listings}, "
        f"without_local_sku={no_local_sku}, matching_product_sample={matching_product}, "
        f"outside_product_sample={outside_sample}"
    )

    print("Exception classification:")
    if not exception_breakdown:
        print("  none")
    for exception_code, status, count in exception_breakdown:
        print(f"  {exception_code}/{status}={count}")


if __name__ == "__main__":
    main()
