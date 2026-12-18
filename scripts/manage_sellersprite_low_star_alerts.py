#!/usr/bin/env python3
"""事项 189：维护低星评论提醒配置（运营主管映射 + 站点生效日）。

不调用卖家精灵/领星接口，不发送消息。
用法示例：
    python scripts/data_platform.py manage-sellersprite-low-star-alerts supervisor-list
    python scripts/data_platform.py manage-sellersprite-low-star-alerts supervisor-add US B0XXXX supervisor-a --note '...'
    python scripts/data_platform.py manage-sellersprite-low-star-alerts supervisor-set US B0XXX a,b --source csv
    python scripts/data_platform.py manage-sellersprite-low-star-alerts supervisor-disable US B0XXX a
    python scripts/data_platform.py manage-sellersprite-low-star-alerts supervisor-import supervisors.csv
    python scripts/data_platform.py manage-sellersprite-low-star-alerts effective-list
    python scripts/data_platform.py manage-sellersprite-low-star-alerts effective-set US 2026-12-16 --note '...'
"""
from __future__ import annotations

import argparse
import csv
from datetime import date
from typing import Any, Iterable

from check_connection import database_connection


ALLOWED_MARKETPLACES = {"US", "UK"}


def normalize_marketplace(value: str) -> str:
    normalized = value.strip().upper()
    if normalized not in ALLOWED_MARKETPLACES:
        raise ValueError(f"不支持站点 {value!r}，仅 {sorted(ALLOWED_MARKETPLACES)}")
    return normalized


def parse_names(value: str) -> list[str]:
    names = [item.strip() for item in value.replace("，", ",").split(",")]
    return [item for item in names if item]


def list_supervisors(connection: Any, marketplace: str | None = None) -> list[tuple]:
    sql = """
        SELECT marketplace, parent_asin, supervisor_name, enabled, source, note,
               updated_at, updated_by
        FROM mdm.sellersprite_review_alert_supervisor
    """
    params: tuple[Any, ...] = ()
    if marketplace:
        sql += " WHERE marketplace = %s"
        params = (marketplace,)
    sql += " ORDER BY marketplace, parent_asin, supervisor_name"
    return connection.execute(sql, params).fetchall()


def upsert_supervisors(
    connection: Any,
    marketplace: str,
    parent_asin: str,
    names: Iterable[str],
    *,
    enabled: bool = True,
    source: str = "manual",
    note: str | None = None,
    updated_by: str | None = None,
) -> int:
    marketplace = normalize_marketplace(marketplace)
    parent_asin = parent_asin.strip()
    if not parent_asin:
        raise ValueError("parent_asin 不能为空")
    count = 0
    for name in dict.fromkeys(item.strip() for item in names if str(item).strip()):
        connection.execute(
            """
            INSERT INTO mdm.sellersprite_review_alert_supervisor (
                marketplace, parent_asin, supervisor_name, enabled, source, note, updated_by
            ) VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (marketplace, parent_asin, supervisor_name) DO UPDATE SET
                enabled=EXCLUDED.enabled,
                source=EXCLUDED.source,
                note=COALESCE(EXCLUDED.note, mdm.sellersprite_review_alert_supervisor.note),
                updated_at=now(),
                updated_by=EXCLUDED.updated_by
            """,
            (marketplace, parent_asin, name, enabled, source, note, updated_by),
        )
        count += 1
    connection.commit()
    return count


def import_supervisors_csv(
    connection: Any, path: str, *, source: str = "csv", updated_by: str | None = None
) -> int:
    required = {"marketplace", "parent_asin", "supervisor_name"}
    count = 0
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"CSV 缺列：{sorted(missing)}；需要 {sorted(required)}")
        for row in reader:
            count += upsert_supervisors(
                connection,
                row["marketplace"],
                row["parent_asin"],
                [row["supervisor_name"]],
                enabled=str(row.get("enabled", "true")).strip().lower() not in {"0", "false", "no"},
                source=row.get("source") or source,
                note=row.get("note") or None,
                updated_by=updated_by,
            )
    return count


def list_effective_dates(connection: Any) -> list[tuple]:
    return connection.execute(
        """
        SELECT marketplace, effective_from, note, updated_at
        FROM mdm.sellersprite_review_alert_effective_date
        ORDER BY marketplace
        """
    ).fetchall()


def set_effective_date(
    connection: Any, marketplace: str, effective_from: str, *, note: str | None = None
) -> None:
    marketplace = normalize_marketplace(marketplace)
    parsed = date.fromisoformat(effective_from)
    connection.execute(
        """
        INSERT INTO mdm.sellersprite_review_alert_effective_date
            (marketplace, effective_from, note)
        VALUES (%s,%s,%s)
        ON CONFLICT (marketplace) DO UPDATE SET
            effective_from=EXCLUDED.effective_from,
            note=COALESCE(EXCLUDED.note, mdm.sellersprite_review_alert_effective_date.note),
            updated_at=now()
        """,
        (marketplace, parsed, note),
    )
    connection.commit()


def list_outbox(connection: Any, status: str = "pending") -> list[tuple]:
    return connection.execute(
        """
        SELECT alert_key, marketplace, parent_asin, review_date, star,
               recipient_name, recipient_role, recipient_missing, note,
               first_generated_at, processed_at
        FROM dws.sellersprite_own_review_alert_outbox
        WHERE send_status = %s
        ORDER BY first_generated_at, alert_key
        """,
        (status,),
    ).fetchall()


def mark_outbox_status(
    connection: Any,
    alert_key: str,
    *,
    status: str = "processed",
) -> int:
    if status not in {"pending", "processed"}:
        raise ValueError("status 只能是 pending 或 processed")
    result = connection.execute(
        """
        UPDATE dws.sellersprite_own_review_alert_outbox
        SET send_status = %s,
            processed_at = CASE WHEN %s = 'processed' THEN now() ELSE NULL END
        WHERE alert_key = %s
        """,
        (status, status, alert_key),
    )
    connection.commit()
    return result.rowcount


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    subparsers = parser.add_subparsers(dest="action", required=True)

    list_parser = subparsers.add_parser("supervisor-list", help="列出运营主管映射")
    list_parser.add_argument("--marketplace", choices=("US", "UK"))

    add_parser = subparsers.add_parser("supervisor-add", help="新增/恢复一个或多个主管（逗号分隔）")
    add_parser.add_argument("marketplace", choices=("US", "UK"))
    add_parser.add_argument("parent_asin")
    add_parser.add_argument("names", help="主管姓名，多个用逗号分隔")
    add_parser.add_argument("--source", default="manual")
    add_parser.add_argument("--note")
    add_parser.add_argument("--updated-by")

    set_parser = subparsers.add_parser("supervisor-set", help="覆盖该站点+父体的主管名单")
    set_parser.add_argument("marketplace", choices=("US", "UK"))
    set_parser.add_argument("parent_asin")
    set_parser.add_argument("names", help="主管姓名，多个用逗号分隔；传空字符串表示清空")
    set_parser.add_argument("--source", default="manual")
    set_parser.add_argument("--note")
    set_parser.add_argument("--updated-by")

    disable_parser = subparsers.add_parser("supervisor-disable", help="停用指定主管")
    disable_parser.add_argument("marketplace", choices=("US", "UK"))
    disable_parser.add_argument("parent_asin")
    disable_parser.add_argument("names", help="主管姓名，多个用逗号分隔")

    import_parser = subparsers.add_parser("supervisor-import", help="从 CSV 导入")
    import_parser.add_argument("csv_path")
    import_parser.add_argument("--source", default="csv")
    import_parser.add_argument("--updated-by")

    subparsers.add_parser("effective-list", help="列出站点生效日")

    effective_parser = subparsers.add_parser("effective-set", help="设置站点生效日")
    effective_parser.add_argument("marketplace", choices=("US", "UK"))
    effective_parser.add_argument("effective_from", help="YYYY-MM-DD（站点当地日期，含）")
    effective_parser.add_argument("--note")

    outbox_parser = subparsers.add_parser("outbox-list", help="查看待发清单（默认 pending）")
    outbox_parser.add_argument(
        "--status", choices=("pending", "processed"), default="pending"
    )

    mark_parser = subparsers.add_parser(
        "mark-processed", help="人工标记待发行已处理（不发送消息）"
    )
    mark_parser.add_argument("alert_key")
    mark_parser.add_argument(
        "--status", choices=("pending", "processed"), default="processed"
    )
    return parser


def execute(args: argparse.Namespace, connection: Any) -> Any:
    if args.action == "supervisor-list":
        return list_supervisors(connection, args.marketplace)
    if args.action == "supervisor-add":
        return {
            "upserted": upsert_supervisors(
                connection, args.marketplace, args.parent_asin,
                parse_names(args.names), source=args.source,
                note=args.note, updated_by=args.updated_by,
            )
        }
    if args.action == "supervisor-set":
        names = parse_names(args.names)
        disabled = 0
        for row in list_supervisors(connection, args.marketplace):
            if row[1] == args.parent_asin and row[2] not in names and row[3]:
                result = connection.execute(
                    """
                    UPDATE mdm.sellersprite_review_alert_supervisor
                    SET enabled=false, updated_at=now(), updated_by=%s
                    WHERE marketplace=%s AND parent_asin=%s AND supervisor_name=%s
                    """,
                    (args.updated_by, args.marketplace, args.parent_asin, row[2]),
                )
                disabled += result.rowcount
        connection.commit()
        return {
            "upserted": upsert_supervisors(
                connection, args.marketplace, args.parent_asin, names,
                source=args.source, note=args.note, updated_by=args.updated_by,
            ),
            "disabled_others": disabled,
        }
    if args.action == "supervisor-disable":
        disabled = 0
        for name in parse_names(args.names):
            result = connection.execute(
                """
                UPDATE mdm.sellersprite_review_alert_supervisor
                SET enabled=false, updated_at=now()
                WHERE marketplace=%s AND parent_asin=%s AND supervisor_name=%s
                """,
                (args.marketplace, args.parent_asin, name),
            )
            disabled += result.rowcount
        connection.commit()
        return {"disabled": disabled}
    if args.action == "supervisor-import":
        return {
            "imported": import_supervisors_csv(
                connection, args.csv_path, source=args.source,
                updated_by=args.updated_by,
            )
        }
    if args.action == "effective-list":
        return list_effective_dates(connection)
    if args.action == "effective-set":
        set_effective_date(
            connection, args.marketplace, args.effective_from, note=args.note
        )
        return {"updated": args.marketplace}
    if args.action == "outbox-list":
        return list_outbox(connection, args.status)
    if args.action == "mark-processed":
        return {
            "updated": mark_outbox_status(
                connection, args.alert_key, status=args.status
            )
        }
    raise ValueError(f"未知操作 {args.action}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    args = parser.parse_args()
    with database_connection(profile="sync") as connection:
        result = execute(args, connection)
    if isinstance(result, dict):
        for key, value in result.items():
            print(f"{key}={value}")
    else:
        for row in result:
            print(row)


if __name__ == "__main__":
    main()
