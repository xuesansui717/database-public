#!/usr/bin/env python3
"""同步领星ERP账号，并维护 Listing 运营负责人 SCD2 历史。"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
from typing import Any

import orjson
from psycopg.types.json import Jsonb

from check_connection import database_connection
from lingxing_sdk import LingxingClient
from sync_lingxing_catalog import (
    SHANGHAI,
    SourceContext,
    SyncStats,
    _datetime,
    _finish_run,
    _integer,
    _source_context,
    _start_run,
    _text,
)


ENDPOINT = "/erp/sc/data/account/lists"
RESOURCE_CODE = "account"
JOB_CODE = "lingxing_account"


def _payload_hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(
        orjson.dumps(record, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()


def _account_records(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, list):
        raise TypeError(
            f"Expected account list response, got {type(data).__name__}"
        )
    return [record for record in data if isinstance(record, dict)]


def _persist_account(
    connection,
    context: SourceContext,
    record: dict[str, Any],
    sync_run_id: int,
) -> bool:
    uid = _integer(record.get("uid"))
    if uid is None:
        raise ValueError("Lingxing account record is missing uid")
    source_record_id = str(uid)
    payload_hash = _payload_hash(record)
    source_created_at = _datetime(record.get("create_time"), SHANGHAI)
    row = connection.execute(
        """
        INSERT INTO ods.source_api_raw (
            source_system_id, source_account_id, resource_code,
            source_record_id, source_created_at, payload, payload_hash,
            sync_run_id
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT DO NOTHING
        RETURNING raw_id
        """,
        (
            context.source_system_id,
            context.source_account_id,
            RESOURCE_CODE,
            source_record_id,
            source_created_at,
            Jsonb(record),
            payload_hash,
            sync_run_id,
        ),
    ).fetchone()
    inserted = row is not None
    if row is None:
        row = connection.execute(
            """
            SELECT raw_id
            FROM ods.source_api_raw
            WHERE source_account_id = %s
              AND resource_code = %s
              AND source_record_id = %s
              AND source_record_version = ''
              AND payload_hash = %s
            """,
            (
                context.source_account_id,
                RESOURCE_CODE,
                source_record_id,
                payload_hash,
            ),
        ).fetchone()
    if row is None:
        raise RuntimeError(f"raw id lookup failed for account:{uid}")
    raw_id = int(row[0])

    connection.execute(
        """
        INSERT INTO stg.lingxing_account (
            source_account_id, uid, zid, real_name, username, email, mobile,
            status, role_name, seller_permissions, is_master, login_count,
            last_login_at, source_created_at, raw_id, sync_run_id,
            source_payload
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s
        )
        ON CONFLICT (source_account_id, uid) DO UPDATE
        SET zid = EXCLUDED.zid,
            real_name = EXCLUDED.real_name,
            username = EXCLUDED.username,
            email = EXCLUDED.email,
            mobile = EXCLUDED.mobile,
            status = EXCLUDED.status,
            role_name = EXCLUDED.role_name,
            seller_permissions = EXCLUDED.seller_permissions,
            is_master = EXCLUDED.is_master,
            login_count = EXCLUDED.login_count,
            last_login_at = EXCLUDED.last_login_at,
            source_created_at = EXCLUDED.source_created_at,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now()
        """,
        (
            context.source_account_id,
            uid,
            _integer(record.get("zid")),
            _text(record.get("realname")),
            _text(record.get("username")),
            _text(record.get("email")),
            _text(record.get("mobile")),
            _integer(record.get("status")),
            _text(record.get("role")),
            _text(record.get("seller")),
            _integer(record.get("is_master")),
            _integer(record.get("login_num")),
            _datetime(record.get("last_login_time"), SHANGHAI),
            source_created_at,
            raw_id,
            sync_run_id,
            Jsonb(record),
        ),
    )
    return inserted


def _refresh_employees(
    connection,
    context: SourceContext,
    *,
    include_historical_owners: bool,
) -> int:
    """账号为主，Listing姓名用于账号缺失时创建临时人员。"""
    historical_sql = """
        UNION ALL
        SELECT
            r.source_account_id,
            NULLIF(owner->>'principal_uid', '')::bigint AS uid,
            NULLIF(owner->>'principal_name', '') AS real_name,
            NULL::text AS username,
            NULL::text AS email,
            NULL::text AS mobile,
            NULL::integer AS status,
            NULL::text AS role_name,
            r.ingested_at AS observed_at,
            2 AS source_priority
        FROM ods.source_api_raw AS r
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE
                WHEN jsonb_typeof(r.payload->'principal_info') = 'array'
                THEN r.payload->'principal_info'
                ELSE '[]'::jsonb
            END
        ) AS owner
        WHERE r.source_account_id = %(source_account_id)s
          AND r.resource_code = 'listing'
          AND NULLIF(owner->>'principal_uid', '') ~ '^[0-9]+$'
    """ if include_historical_owners else ""

    connection.execute(
        f"""
        WITH candidates AS (
            SELECT
                a.source_account_id,
                a.uid,
                a.real_name,
                a.username,
                a.email,
                a.mobile,
                a.status,
                a.role_name,
                a.last_seen_at AS observed_at,
                0 AS source_priority
            FROM stg.lingxing_account AS a
            WHERE a.source_account_id = %(source_account_id)s

            UNION ALL
            SELECT
                l.source_account_id,
                NULLIF(owner->>'principal_uid', '')::bigint AS uid,
                NULLIF(owner->>'principal_name', '') AS real_name,
                NULL::text AS username,
                NULL::text AS email,
                NULL::text AS mobile,
                NULL::integer AS status,
                NULL::text AS role_name,
                l.last_seen_at AS observed_at,
                1 AS source_priority
            FROM stg.lingxing_listing AS l
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE
                    WHEN jsonb_typeof(l.operator_info) = 'array'
                    THEN l.operator_info
                    ELSE '[]'::jsonb
                END
            ) AS owner
            WHERE l.source_account_id = %(source_account_id)s
              AND NULLIF(owner->>'principal_uid', '') ~ '^[0-9]+$'
            {historical_sql}
        ),
        preferred AS (
            SELECT DISTINCT ON (source_account_id, uid)
                source_account_id, uid, real_name, username, email, mobile,
                status, role_name, observed_at
            FROM candidates
            WHERE uid IS NOT NULL
            ORDER BY source_account_id, uid, source_priority, observed_at DESC
        )
        INSERT INTO mdm.employee (
            employee_code, full_name, username, email, mobile, role_name,
            employment_status, source_updated_at, attributes
        )
        SELECT
            'lingxing:' || source_account_id::text || ':' || uid::text,
            COALESCE(real_name, username, '领星用户#' || uid::text),
            username,
            email,
            mobile,
            role_name,
            CASE status WHEN 1 THEN 'active' WHEN 0 THEN 'inactive'
                        ELSE 'unknown' END,
            observed_at,
            jsonb_build_object(
                'lingxing_uid', uid,
                'lingxing_source_account_id', source_account_id
            )
        FROM preferred
        ON CONFLICT (employee_code) DO UPDATE
        SET full_name = CASE
                WHEN EXCLUDED.full_name LIKE '领星用户#%%'
                THEN mdm.employee.full_name
                ELSE EXCLUDED.full_name
            END,
            username = COALESCE(EXCLUDED.username, mdm.employee.username),
            email = COALESCE(EXCLUDED.email, mdm.employee.email),
            mobile = COALESCE(EXCLUDED.mobile, mdm.employee.mobile),
            role_name = COALESCE(EXCLUDED.role_name, mdm.employee.role_name),
            employment_status = CASE
                WHEN EXCLUDED.employment_status = 'unknown'
                THEN mdm.employee.employment_status
                ELSE EXCLUDED.employment_status
            END,
            source_updated_at = GREATEST(
                mdm.employee.source_updated_at,
                EXCLUDED.source_updated_at
            ),
            attributes = mdm.employee.attributes || EXCLUDED.attributes,
            updated_at = now()
        """,
        {"source_account_id": context.source_account_id},
    )

    connection.execute(
        """
        INSERT INTO mdm.entity_xref (
            entity_type, entity_id, source_system_id, source_account_id,
            source_entity_type, source_record_id, source_business_code
        )
        SELECT
            'employee', e.employee_id, %s, %s,
            'account', e.attributes->>'lingxing_uid',
            COALESCE(NULLIF(a.real_name, ''), NULLIF(a.username, ''))
        FROM mdm.employee AS e
        LEFT JOIN stg.lingxing_account AS a
          ON a.source_account_id = %s
         AND a.uid::text = e.attributes->>'lingxing_uid'
        WHERE e.attributes->>'lingxing_source_account_id' = %s
          AND NULLIF(e.attributes->>'lingxing_uid', '') IS NOT NULL
        ON CONFLICT (source_account_id, source_entity_type, source_record_id)
            WHERE is_current
        DO UPDATE
        SET entity_type = EXCLUDED.entity_type,
            entity_id = EXCLUDED.entity_id,
            source_business_code = EXCLUDED.source_business_code,
            updated_at = now()
        """,
        (
            context.source_system_id,
            context.source_account_id,
            context.source_account_id,
            str(context.source_account_id),
        ),
    )
    return connection.execute(
        """
        SELECT count(*)
        FROM mdm.employee
        WHERE attributes->>'lingxing_source_account_id' = %s
        """,
        (str(context.source_account_id),),
    ).fetchone()[0]


def _backfill_owner_history(connection, context: SourceContext) -> int:
    existing = connection.execute(
        """
        SELECT count(*)
        FROM mdm.channel_listing_owner_assignment
        WHERE source_account_id = %s
        """,
        (context.source_account_id,),
    ).fetchone()[0]
    if existing:
        raise RuntimeError(
            "Owner history backfill requires an empty assignment set for "
            f"source_account_id={context.source_account_id}; found {existing} rows"
        )

    connection.execute(
        """
        WITH observations AS (
            SELECT
                r.source_account_id,
                r.source_record_id,
                r.raw_id,
                r.sync_run_id,
                r.ingested_at,
                CASE
                    WHEN jsonb_typeof(r.payload->'principal_info') = 'array'
                    THEN r.payload->'principal_info'
                    ELSE '[]'::jsonb
                END AS owner_info
            FROM ods.source_api_raw AS r
            WHERE r.source_account_id = %s
              AND r.resource_code = 'listing'
        ),
        marked AS (
            SELECT
                o.*,
                lag(owner_info) OVER (
                    PARTITION BY source_account_id, source_record_id
                    ORDER BY ingested_at, raw_id
                ) AS previous_owner_info
            FROM observations AS o
        ),
        changes AS (
            SELECT *
            FROM marked
            WHERE previous_owner_info IS DISTINCT FROM owner_info
        ),
        intervals AS (
            SELECT
                c.*,
                lead(ingested_at) OVER (
                    PARTITION BY source_account_id, source_record_id
                    ORDER BY ingested_at, raw_id
                ) AS valid_to
            FROM changes AS c
        ),
        expanded AS (
            SELECT
                x.entity_id AS channel_listing_id,
                i.source_account_id,
                NULLIF(owner->>'principal_uid', '') AS source_user_id,
                i.ingested_at AS valid_from,
                i.valid_to,
                i.raw_id,
                i.sync_run_id,
                owner AS source_owner
            FROM intervals AS i
            JOIN mdm.entity_xref AS x
              ON x.source_account_id = i.source_account_id
             AND x.source_entity_type = 'listing'
             AND x.source_record_id = i.source_record_id
             AND x.is_current
            CROSS JOIN LATERAL jsonb_array_elements(i.owner_info) AS owner
            WHERE NULLIF(owner->>'principal_uid', '') ~ '^[0-9]+$'
        )
        INSERT INTO mdm.channel_listing_owner_assignment (
            channel_listing_id, employee_id, role_code, source_system_id,
            source_account_id, source_user_id, valid_from, valid_to,
            is_current, raw_id, sync_run_id, first_seen_at, last_seen_at,
            attributes
        )
        SELECT
            e.channel_listing_id,
            p.employee_id,
            'operator',
            %s,
            e.source_account_id,
            e.source_user_id,
            e.valid_from,
            e.valid_to,
            e.valid_to IS NULL,
            e.raw_id,
            e.sync_run_id,
            e.valid_from,
            COALESCE(e.valid_to, now()),
            jsonb_build_object(
                'history_source', 'ods_listing_observation',
                'source_owner', e.source_owner
            )
        FROM expanded AS e
        JOIN mdm.employee AS p
          ON p.employee_code =
             'lingxing:' || e.source_account_id::text || ':' ||
             e.source_user_id
        """,
        (context.source_account_id, context.source_system_id),
    )
    return connection.execute(
        """
        SELECT count(*)
        FROM mdm.channel_listing_owner_assignment
        WHERE source_account_id = %s
        """,
        (context.source_account_id,),
    ).fetchone()[0]


def _refresh_current_owners(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> dict[str, int]:
    connection.execute(
        """
        CREATE TEMP TABLE current_listing_owner_observation
        ON COMMIT DROP AS
        SELECT DISTINCT
            x.entity_id AS channel_listing_id,
            l.source_account_id,
            NULLIF(owner->>'principal_uid', '') AS source_user_id,
            l.raw_id,
            COALESCE(r.sync_run_id, %s) AS source_sync_run_id,
            owner AS source_owner
        FROM stg.lingxing_listing AS l
        JOIN mdm.entity_xref AS x
          ON x.source_account_id = l.source_account_id
         AND x.source_entity_type = 'listing'
         AND x.source_record_id = l.sid::text || ':' || l.seller_sku
         AND x.is_current
        LEFT JOIN ods.source_api_raw AS r ON r.raw_id = l.raw_id
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE
                WHEN jsonb_typeof(l.operator_info) = 'array'
                THEN l.operator_info
                ELSE '[]'::jsonb
            END
        ) AS owner
        WHERE l.source_account_id = %s
          AND NULLIF(owner->>'principal_uid', '') ~ '^[0-9]+$'
        """,
        (sync_run_id, context.source_account_id),
    )
    connection.execute(
        """
        CREATE UNIQUE INDEX ON current_listing_owner_observation (
            channel_listing_id, source_user_id
        )
        """
    )

    updated = connection.execute(
        """
        UPDATE mdm.channel_listing_owner_assignment AS a
        SET last_seen_at = now(),
            raw_id = o.raw_id,
            sync_run_id = o.source_sync_run_id,
            attributes = a.attributes || jsonb_build_object(
                'source_owner', o.source_owner
            ),
            updated_at = now()
        FROM current_listing_owner_observation AS o
        WHERE a.channel_listing_id = o.channel_listing_id
          AND a.source_account_id = o.source_account_id
          AND a.source_user_id = o.source_user_id
          AND a.role_code = 'operator'
          AND a.is_current
        """
    ).rowcount

    closed = connection.execute(
        """
        UPDATE mdm.channel_listing_owner_assignment AS a
        SET valid_to = now(),
            is_current = false,
            updated_at = now()
        WHERE a.source_account_id = %s
          AND a.role_code = 'operator'
          AND a.is_current
          AND NOT EXISTS (
              SELECT 1
              FROM current_listing_owner_observation AS o
              WHERE o.channel_listing_id = a.channel_listing_id
                AND o.source_user_id = a.source_user_id
          )
        """,
        (context.source_account_id,),
    ).rowcount

    inserted = connection.execute(
        """
        INSERT INTO mdm.channel_listing_owner_assignment (
            channel_listing_id, employee_id, role_code, source_system_id,
            source_account_id, source_user_id, valid_from, is_current,
            raw_id, sync_run_id, attributes
        )
        SELECT
            o.channel_listing_id,
            e.employee_id,
            'operator',
            %s,
            o.source_account_id,
            o.source_user_id,
            now(),
            true,
            o.raw_id,
            o.source_sync_run_id,
            jsonb_build_object(
                'history_source', 'current_listing_observation',
                'source_owner', o.source_owner
            )
        FROM current_listing_owner_observation AS o
        JOIN mdm.employee AS e
          ON e.employee_code =
             'lingxing:' || o.source_account_id::text || ':' ||
             o.source_user_id
        WHERE NOT EXISTS (
            SELECT 1
            FROM mdm.channel_listing_owner_assignment AS a
            WHERE a.channel_listing_id = o.channel_listing_id
              AND a.employee_id = e.employee_id
              AND a.role_code = 'operator'
              AND a.is_current
        )
        """,
        (context.source_system_id,),
    ).rowcount

    current = connection.execute(
        """
        SELECT count(*)
        FROM mdm.channel_listing_owner_assignment
        WHERE source_account_id = %s AND role_code = 'operator' AND is_current
        """,
        (context.source_account_id,),
    ).fetchone()[0]
    return {
        "owners_updated": updated,
        "owners_closed": closed,
        "owners_inserted": inserted,
        "owners_current": current,
    }


async def sync_people(*, backfill_owner_history: bool = False) -> dict[str, int]:
    client = LingxingClient(default_timeout=60)
    stats = SyncStats()
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            run_id = _start_run(connection, context, JOB_CODE)
            try:
                response = await client.get(ENDPOINT)
                stats.request_count = 1
                if not response.ok:
                    raise RuntimeError(
                        f"Lingxing API failed: path={ENDPOINT}, "
                        f"code={response.code}, message={response.message}, "
                        f"request_id={response.request_id}"
                    )
                records = _account_records(response.data)
                for record in records:
                    inserted = _persist_account(
                        connection, context, record, run_id
                    )
                    stats.rows_read += 1
                    stats.rows_inserted += int(inserted)
                    stats.rows_skipped += int(not inserted)
                connection.execute(
                    """
                    UPDATE meta.sync_run
                    SET rows_read = %s, rows_inserted = %s,
                        rows_skipped = %s, request_count = %s,
                        details = details || jsonb_build_object(
                            'account_snapshot_count', %s,
                            'owner_history_backfill', %s
                        )
                    WHERE sync_run_id = %s
                    """,
                    (
                        stats.rows_read,
                        stats.rows_inserted,
                        stats.rows_skipped,
                        stats.request_count,
                        len(records),
                        backfill_owner_history,
                        run_id,
                    ),
                )

                employee_count = _refresh_employees(
                    connection,
                    context,
                    include_historical_owners=backfill_owner_history,
                )
                history_rows = 0
                if backfill_owner_history:
                    history_rows = _backfill_owner_history(connection, context)
                owner_stats = _refresh_current_owners(
                    connection, context, run_id
                )
                connection.execute(
                    """
                    UPDATE meta.sync_run
                    SET details = details || %s
                    WHERE sync_run_id = %s
                    """,
                    (
                        Jsonb(
                            {
                                "employee_count": employee_count,
                                "owner_history_rows": history_rows,
                                **owner_stats,
                            }
                        ),
                        run_id,
                    ),
                )
                connection.commit()
            except BaseException as error:
                connection.rollback()
                _finish_run(
                    connection,
                    run_id,
                    "failed",
                    stats,
                    f"{type(error).__name__}: {error}",
                )
                raise
            _finish_run(connection, run_id, "success", stats)
            return {
                "accounts": stats.rows_read,
                "new_raw": stats.rows_inserted,
                "duplicate_raw": stats.rows_skipped,
                "employees": employee_count,
                "owner_history_rows": history_rows,
                **owner_stats,
            }
    finally:
        await client.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="同步领星账号和Listing运营负责人历史"
    )
    parser.add_argument(
        "--backfill-owner-history",
        action="store_true",
        help="首次上线时从ODS Listing版本回建负责人观察历史；仅允许执行一次",
    )
    args = parser.parse_args()
    result = asyncio.run(
        sync_people(backfill_owner_history=args.backfill_owner_history)
    )
    for key, value in result.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
