#!/usr/bin/env python3
"""ABA 搜索词每日探测 / 周更独立任务。

从主流水线拆出，timer 每天 04:00 触发一次，先判断要不要拉数据：
- 目标周已同步过（有完成标记）：直接跳过，不请求领星接口；
- 目标周未发布：只抓 1~2 个大词根第一页就退出，等第二天再探；
- 已发布：正常同步，成功后刷新 `aba搜索词.xlsx`；
- 部门工作簿无词根、或目标周列已完整：只读飞书判断，不拉数据。

状态文件默认 `/opt/shujuku/shared/run/aba-search-terms-state.json`，
可用 `ABA_SYNC_STATE_FILE` 覆盖。失败按“日期+原因”去重告警。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lingxing_ads_web import (  # noqa: E402
    AbaAuthError,
    AbaSessionError,
    latest_completed_week,
    week_end_label,
)
from notify_ops import send_ops_notification  # noqa: E402
from refresh_aba_excel_workbook import (  # noqa: E402
    EXCEL_TOKEN_ENV,    RefreshError,
    refresh_aba_excel_workbook,
)
from run_nightly_pipeline import aba_extra_workbooks  # noqa: E402
from sync_aba_excel_workbook import (  # noqa: E402
    ENV_TARGETS_FILE as ABA_EXCEL_TARGETS_ENV,
    DEFAULT_TARGETS_PATH as ABA_EXCEL_DEFAULT_TARGETS,
    ExcelSyncError,
    load_targets as load_aba_excel_targets,
    sync_aba_excel_target,
)
from sync_feishu_aba_search_terms import (  # noqa: E402
    AbaSyncError,
    FetchCache,
    SPREADSHEET_TOKEN_ENV,
    sync_feishu_aba_search_terms,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
STATE_ENV = "ABA_SYNC_STATE_FILE"
DEFAULT_STATE_PATH = Path("/opt/shujuku/shared/run/aba-search-terms-state.json")
CATEGORY_ENV = "ABA_SEARCH_TERM_CATEGORY"
ALERT_RETENTION_DAYS = 14
ROOTS_CHECKED_AT_KEY = "roots_checked_at"
ROOTS_EMPTY_KEY = "roots_empty"


def _default_state_path() -> Path:
    configured = os.getenv(STATE_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    if DEFAULT_STATE_PATH.parent.is_dir():
        return DEFAULT_STATE_PATH
    return Path.home() / ".cache" / "aba-search-terms-state.json"


def _load_state(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as error:
        print(f"状态文件读取失败，按空状态继续: {error}", file=sys.stderr, flush=True)
        return {}
    return payload if isinstance(payload, dict) else {}


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cutoff = (datetime.now(SHANGHAI).date() - timedelta(days=ALERT_RETENTION_DAYS)).isoformat()
    alerts = state.get("alerts")
    if isinstance(alerts, dict):
        for key in list(alerts):
            if str(key) < cutoff:
                alerts.pop(key, None)
    payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix=path.name + ".", delete=False
    ) as handle:
        handle.write(payload)
        temporary = Path(handle.name)
    temporary.replace(path)


def _now_text() -> str:
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


def _target_week() -> str:
    return week_end_label(*latest_completed_week(date.today()))


def _roots_checked_today(marker: dict[str, Any]) -> bool:
    """空词根工作簿每天只探测一次；新增词根最迟在当天下一班被发现。"""
    checked = str(marker.get(ROOTS_CHECKED_AT_KEY) or "")
    return bool(marker.get(ROOTS_EMPTY_KEY)) and checked[:10] == datetime.now(SHANGHAI).date().isoformat()


def _notify_once(
    state: dict[str, Any],
    *,
    reason: str,
    title: str,
    details: str,
    enabled: bool,
) -> bool:
    today = datetime.now(SHANGHAI).date().isoformat()
    alerts = state.setdefault("alerts", {})
    day = alerts.setdefault(today, {})
    if reason in day:
        print(f"当天已发过同类告警，跳过: {reason}", flush=True)
        return False
    day[reason] = _now_text()
    if enabled:
        send_ops_notification("ERROR", title, details[:1500])
    return True


def _empty_sheets(item: dict[str, Any]) -> list[str]:
    """返回该周没有写入任何词条的子表名。

    多个品类共用一次抓取时，某个品类上游晚发布会导致该品类子表缺列；
    此时不能写完成标记，下一次触发要再试。
    """
    return [
        str(sheet.get("sheet") or "?")
        for sheet in item.get("sheets") or []
        if isinstance(sheet, dict) and sheet.get("empty")
    ]


def _outcome(result: dict[str, Any], target_week: str) -> tuple[bool, str]:
    """返回 (目标周是否已成功写入, 说明)。"""
    if result.get("reason") == "no_roots":
        return False, "词根表为空"
    if result.get("empty"):
        return False, "目标周暂无数据"
    if result.get("failed_weeks"):
        failed = ", ".join(item.get("week", "?") for item in result["failed_weeks"][:3])
        return False, f"抓取失败: {failed}"
    details = result.get("weeks")
    if not details:
        details = [result] if result.get("week") else []
    matched = next(
        (item for item in details if isinstance(item, dict) and item.get("week") == target_week),
        None,
    )
    if matched is not None:
        missing = _empty_sheets(matched)
        if missing:
            return False, "部分子表暂无数据: " + "、".join(missing)
        return True, "目标周已写入"
    labels = [item.get("week") for item in details if isinstance(item, dict)]
    if labels:
        return False, f"本次写入的是 {labels[-1]}，目标周 {target_week} 尚未发布"
    return False, "目标周暂无数据"


def _run_workbook(
    *,
    token: str,
    name: str,
    category: str | None,
    state: dict[str, Any],
    state_path: Path,
    target_week: str,
    force: bool,
    dry_run: bool,
    skip_if_no_roots: bool,
    notify: bool,
    refresh_excel: bool,
) -> int:
    workbooks = state.setdefault("workbooks", {})
    marker = workbooks.setdefault(token, {})

    if (
        skip_if_no_roots
        and not force
        and not dry_run
        and _roots_checked_today(marker)
    ):
        print(f"{name}: 今日已确认词根为空，跳过重复读取飞书", flush=True)
        return 0

    if not force and not dry_run and marker.get("sync_week") == target_week:
        print(f"{name}: {target_week} 已同步完成，跳过接口抓取", flush=True)
    else:
        print(f"{name}: 同步目标周 {target_week}", flush=True)
        try:
            result = sync_feishu_aba_search_terms(
                spreadsheet_token=token,
                category=category,
                skip_if_complete=True,
                skip_if_no_roots=skip_if_no_roots,
                probe_empty=True,
                dry_run=dry_run,
            )
        except (AbaAuthError, AbaSessionError) as error:
            details = (
                f"领星登录态不可用: {error}\n"
                "请在能收到验证码的环境重新导出 lingxing-ads-session.json，"
                "或更新 LINGXING_ERP_CREDENTIALS_FILE 后重跑。"
            )
            _notify_once(
                state,
                reason=f"{token}:auth",
                title=f"ABA 搜索词同步登录失败（{name}）",
                details=details,
                enabled=notify,
            )
            _save_state(state_path, state)
            print(details, file=sys.stderr, flush=True)
            return 1
        except (AbaSyncError, RuntimeError) as error:
            _notify_once(
                state,
                reason=f"{token}:sync",
                title=f"ABA 搜索词同步失败（{name}）",
                details=f"{type(error).__name__}: {error}",
                enabled=notify,
            )
            _save_state(state_path, state)
            print(f"{name}: 同步失败 {error}", file=sys.stderr, flush=True)
            return 1

        if result.get("reason") == "no_roots" and not dry_run:
            marker[ROOTS_EMPTY_KEY] = True
            marker[ROOTS_CHECKED_AT_KEY] = _now_text()
            _save_state(state_path, state)
        elif not dry_run:
            marker[ROOTS_EMPTY_KEY] = False
            marker[ROOTS_CHECKED_AT_KEY] = _now_text()

        ok, message = _outcome(result, target_week)
        print(f"{name}: {message}", flush=True)
        if not ok:
            # 数据未发布/目标周未写入：不写完成标记，等待下一次 timer 重试。
            return 0

        if not dry_run:
            marker["sync_week"] = target_week
            marker["sync_at"] = _now_text()
            marker["result"] = {
                key: result.get(key)
                for key in ("week", "new_terms", "updated_terms", "skipped")
                if result.get(key) is not None
            }
            _save_state(state_path, state)

    if not refresh_excel:
        return 0
    excel_token = os.getenv(EXCEL_TOKEN_ENV, "").strip()
    if not excel_token:
        return 0
    if not force and not dry_run and marker.get("excel_week") == target_week:
        print(f"{name}: Excel 已刷新到 {target_week}，跳过", flush=True)
        return 0
    if dry_run:
        print(f"{name}: dry-run 不刷新 Excel", flush=True)
        return 0

    print(f"{name}: 刷新 aba搜索词.xlsx ...", flush=True)
    try:
        summary = refresh_aba_excel_workbook(verify=True)
    except RefreshError as error:
        _notify_once(
            state,
            reason=f"{token}:excel",
            title=f"ABA Excel 刷新失败（{name}）",
            details=f"{type(error).__name__}: {error}",
            enabled=notify,
        )
        _save_state(state_path, state)
        print(f"{name}: Excel 刷新失败 {error}", file=sys.stderr, flush=True)
        return 1

    marker["excel_week"] = target_week
    marker["excel_at"] = _now_text()
    marker["excel"] = {
        "size_bytes": summary.get("size_bytes"),
        "md5": summary.get("md5"),
    }
    _save_state(state_path, state)
    print(
        f"{name}: Excel 刷新完成 size={summary.get('size_bytes')} md5={summary.get('md5')}",
        flush=True,
    )
    return 0


def _backfill_new_roots_if_any(
    *,
    key: str,
    name: str,
    target: dict[str, Any],
    state: dict[str, Any],
    state_path: Path,
    force: bool,
    notify: bool,
) -> int:
    """检查「搜索词」页是否有新增词根；有新词就从年初第一周补历史。

    已知词根记在 state 的 `known_roots` 里（首次运行只记录、不触发回补，
    避免上线当天就把所有词重抓一遍）。
    """
    from sync_aba_excel_workbook import (
        download_excel, read_roots_from_excel, EXCEL_FILE_NAME,
        backfill_new_roots,
    )

    marker = state.setdefault("workbooks", {}).setdefault(key, {})
    known = set(marker.get("known_roots") or [])
    try:
        with tempfile.TemporaryDirectory(prefix="aba-roots-") as tmp:
            path = download_excel(
                str(target["file_token"]), Path(EXCEL_FILE_NAME), cwd=Path(tmp)
            )
            roots = read_roots_from_excel(path)
    except Exception as error:  # noqa: BLE001 - 读不到就交给主流程负责
        print(f"{name}: 读取词根失败（跳过新词回补）: {str(error)[:120]}", flush=True)
        return 1

    current = [r.text for r in roots]
    if not known:
        marker["known_roots"] = current
        _save_state(state_path, state)
        print(f"{name}: 首次记录已知词根 {len(current)} 个", flush=True)
        return 0

    new_roots = [t for t in current if t not in known]
    if not new_roots:
        return 0
    print(
        f"{name}: 发现新增词根 {len(new_roots)} 个（{', '.join(new_roots)}），"
        "从年初第一周补历史",
        flush=True,
    )
    try:
        result = backfill_new_roots(target, name=name, new_root_texts=new_roots)
    except (AbaAuthError, AbaSessionError) as error:
        detail = f"新词回补登录失败: {error}"
        _notify_once(state, reason=f"{key}:newroot_auth",
                     title=f"ABA 新词回补登录失败（{name}）",
                     details=detail, enabled=notify)
        _save_state(state_path, state)
        print(detail, file=sys.stderr, flush=True)
        return 1
    except Exception as error:  # noqa: BLE001
        detail = f"新词回补失败: {type(error).__name__}: {error}"
        _notify_once(state, reason=f"{key}:newroot",
                     title=f"ABA 新词回补失败（{name}）",
                     details=detail, enabled=notify)
        _save_state(state_path, state)
        print(detail, file=sys.stderr, flush=True)
        return 1

    marker["known_roots"] = current
    marker["newroot_backfill_at"] = _now_text()
    marker["newroot_backfill"] = {
        k: result.get(k) for k in ("weeks", "written", "empty") if result.get(k) is not None
    }
    _save_state(state_path, state)
    return 0


def _run_excel_target(
    *,
    key: str,
    name: str,
    target: dict[str, Any],
    state: dict[str, Any],
    state_path: Path,
    target_week: str,
    force: bool,
    dry_run: bool,
    notify: bool,
    cache: FetchCache | None = None,
) -> int:
    """部门自己的 `aba搜索词.xlsx`：读词根→抓周排名→写回同一文件。

    `cache` 是同一轮内跨部门共享的抓取缓存：不同部门的「搜索词」页经常填
    同一个词根，命中后不再重复请求领星（写出的 Excel 内容不变）。
    """
    workbooks = state.setdefault("workbooks", {})
    marker = workbooks.setdefault(key, {})

    if not force and not dry_run and marker.get("sync_week") == target_week:
        print(f"{name}: {target_week} 已同步完成，跳过", flush=True)
        return 0

    print(f"{name}: Excel 同步目标周 {target_week}", flush=True)

    # 业务规则（2026-11-24）：新增词根必须从**年初第一周**补齐历史，
    # 否则新词只有最近一周、与旧词不可比。先做新词回补，再做本周同步。
    if not dry_run:
        code = _backfill_new_roots_if_any(
            key=key, name=name, target=target,
            state=state, state_path=state_path,
            force=force, notify=notify,
        )
        if code:
            return code

    try:
        result = sync_aba_excel_target(
            target,
            name=name,
            force=force,
            dry_run=dry_run,
            verify=True,
            fetch_cache=cache,
        )
    except (AbaAuthError, AbaSessionError) as error:
        details = (
            f"领星登录态不可用: {error}\n"
            "请在能收到验证码的环境重新导出 lingxing-ads-session.json，"
            "或更新 LINGXING_ERP_CREDENTIALS_FILE 后重跑。"
        )
        _notify_once(
            state, reason=f"{key}:auth",
            title=f"ABA 搜索词同步登录失败（{name}）",
            details=details, enabled=notify,
        )
        _save_state(state_path, state)
        print(details, file=sys.stderr, flush=True)
        return 1
    except (AbaSyncError, ExcelSyncError, RuntimeError) as error:
        _notify_once(
            state, reason=f"{key}:sync",
            title=f"ABA 搜索词同步失败（{name}）",
            details=f"{type(error).__name__}: {error}", enabled=notify,
        )
        _save_state(state_path, state)
        print(f"{name}: 同步失败 {error}", file=sys.stderr, flush=True)
        return 1

    if dry_run:
        print(f"{name}: dry-run 结束", flush=True)
        return 0
    if result.get("reason") == "no_roots":
        marker["roots_empty"] = True
        marker["roots_checked_at"] = _now_text()
        _save_state(state_path, state)
        return 0
    if result.get("empty"):
        print(f"{name}: 目标周暂无数据，等待下次重试", flush=True)
        return 0

    marker["roots_empty"] = False
    marker["roots_checked_at"] = _now_text()
    written_week = str(result.get("week") or "")
    marker["last_written_week"] = written_week
    marker["last_written_at"] = _now_text()
    if written_week != target_week:
        # 实际写入的是更早的周（目标周上游尚未发布）。不能把 target_week
        # 标成已完成，否则次日会直接跳过、永远拉不到目标周。
        print(
            f"{name}: 本次写入 {written_week}，目标周 {target_week} 尚未发布，"
            "次日重试",
            flush=True,
        )
        _save_state(state_path, state)
        return 0
    marker["sync_week"] = target_week
    marker["sync_at"] = _now_text()
    marker["result"] = {
        "week": written_week,
        "weeks_added": result.get("weeks_added"),
        "md5": result.get("md5"),
    }
    _save_state(state_path, state)
    return 0


def _excel_targets_path() -> Path | None:
    configured = os.getenv(ABA_EXCEL_TARGETS_ENV, "").strip()
    path = Path(configured) if configured else ABA_EXCEL_DEFAULT_TARGETS
    return path if path.exists() else None


def main() -> int:
    parser = argparse.ArgumentParser(description="ABA 搜索词每日探测 / 周更独立任务")
    parser.add_argument("--state-file", type=Path, default=_default_state_path())
    parser.add_argument("--force", action="store_true", help="忽略完成标记，强制重跑")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-excel", action="store_true")
    parser.add_argument("--no-notify", action="store_true")
    args = parser.parse_args()

    state_path = args.state_file.expanduser()
    state = _load_state(state_path)
    target_week = _target_week()
    print(f"ABA 目标周: {target_week}（状态文件 {state_path}）", flush=True)

    # Excel 单文件模式（2026-11-20 业务确认）：每个部门自己那份 aba搜索词.xlsx
    excel_targets_path = _excel_targets_path()
    if excel_targets_path is not None:
        print(f"模式: 部门 Excel（{excel_targets_path}）", flush=True)
        try:
            targets = load_aba_excel_targets(excel_targets_path)
        except (ExcelSyncError, json.JSONDecodeError) as error:
            _notify_once(
                state, reason="config:excel_targets",
                title="ABA Excel 目标配置错误",
                details=f"{type(error).__name__}: {error}",
                enabled=not args.no_notify,
            )
            _save_state(state_path, state)
            print(f"配置错误: {error}", file=sys.stderr, flush=True)
            return 2

        exit_code = 0
        # 各部门常填相同词根：同一轮内只向领星请求一次，写出的表内容不变。
        cache = FetchCache()
        for name, target in targets.items():
            key = str(target.get("file_token") or name)
            exit_code = max(
                exit_code,
                _run_excel_target(
                    key=key, name=name, target=target,
                    state=state, state_path=state_path,
                    target_week=target_week, force=args.force,
                    dry_run=args.dry_run, notify=not args.no_notify,
                    cache=cache,
                ),
            )
        print(f"抓取缓存汇总: {cache.summary()}", flush=True)
        return exit_code

    token = os.getenv(SPREADSHEET_TOKEN_ENV, "").strip()
    if not token:
        detail = f"缺少环境变量 {SPREADSHEET_TOKEN_ENV}"
        _notify_once(
            state,
            reason="config:main_token",
            title="ABA 搜索词同步配置缺失",
            details=detail,
            enabled=not args.no_notify,
        )
        _save_state(state_path, state)
        print(detail, file=sys.stderr, flush=True)
        return 2

    exit_code = _run_workbook(
        token=token,
        name="主工作簿",
        category=os.getenv(CATEGORY_ENV) or None,
        state=state,
        state_path=state_path,
        target_week=target_week,
        force=args.force,
        dry_run=args.dry_run,
        skip_if_no_roots=False,
        notify=not args.no_notify,
        refresh_excel=not args.skip_excel,
    )

    workbooks, error = aba_extra_workbooks()
    if error:
        _notify_once(
            state,
            reason="config:extra_workbooks",
            title="ABA 部门工作簿配置错误",
            details=error,
            enabled=not args.no_notify,
        )
        _save_state(state_path, state)
        print(error, file=sys.stderr, flush=True)
        exit_code = max(exit_code, 2)
    for workbook in workbooks:
        code = _run_workbook(
            token=workbook["token"],
            name=workbook["name"],
            category=None,
            state=state,
            state_path=state_path,
            target_week=target_week,
            force=args.force,
            dry_run=args.dry_run,
            skip_if_no_roots=True,
            notify=not args.no_notify,
            refresh_excel=False,
        )
        exit_code = max(exit_code, code)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
