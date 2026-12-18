#!/usr/bin/env python3
"""领星广告网页接口客户端（ABA 搜索词）。

数据源固定为广告后台网页接口：
    POST https://ads.lingxing.com/ad_report/new_aba/search_term/index

该接口使用浏览器登录态（Cookie + CSRF），不是 OpenAPI，因此凭证单独放在
仓库外的会话文件里，由环境变量 LINGXING_ADS_SESSION_FILE 指向。任何日志和
异常都不得输出 Cookie / CSRF 原文。
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

ENDPOINT = "https://ads.lingxing.com/ad_report/new_aba/search_term/index"
REFERER = "https://ads.lingxing.com/ad_report/new_aba/search_term/list"
ORIGIN = "https://ads.lingxing.com"
PAGE_NAME = "/ad_report/new_aba/search_term/list"
SESSION_ENV = "LINGXING_ADS_SESSION_FILE"
DEFAULT_SESSION_PATH = Path("/opt/shujuku/shared/lingxing-ads-session.json")
DEFAULT_PAGE_SIZE = 200
# 接口实测 length>200 会直接返回空列表（不会报错），必须卡在上限内
MAX_PAGE_SIZE = 200
DEFAULT_MAX_PAGES = 1000
# 领星接口的最小请求间隔约束；不要为提速下调。
PAGE_INTERVAL_SECONDS = 1.05
RETRY_DELAYS = (2.0, 5.0, 10.0, 30.0, 60.0, 120.0)
# 业务 code=400 且 message 含“服务器繁忙”视为可重试（拉全量时会触发风控）
# 2026-11-09: 领星新增“请求太频繁:请一分钟 后重试”限流文案，同一分钟
# 内超过约 20 次请求即返回 code=400。不认这个文案会让周一 ABA 步骤
# 在只差最后几个词根时整体失败，因此一并按可重试处理（退避最长 120s，
# 足以跨过一分钟窗口）。
BUSY_MARKERS = (
    "服务器繁忙",
    "繁忙",
    "too busy",
    "server busy",
    "请求太频繁",
    "频繁",
    "rate limit",
)
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0.0.0 Safari/537.36"
)

TERM_KEYS = ("search_term", "searchterm", "seach_term", "query", "keyword")
RANK_KEYS = ("searchrank", "search_rank", "searchRank")
TOTAL_KEYS = (
    "total",
    "count",
    "total_count",
    "totalCount",
    "total_size",
    "recordsFiltered",
)
ROW_LIST_KEYS = ("list", "records", "rows", "items", "data")

AUTH_CODES = {401, 403, 1001, 1002, 1003, 1004, 2001}


class AbaSessionError(RuntimeError):
    """会话文件缺失、格式错误或权限过宽。"""


class AbaAuthError(RuntimeError):
    """领星网页登录态失效。"""


@dataclass(frozen=True)
class AbaSession:
    cookie: str
    csrf_token: str
    company_id: str
    profile_id: str
    user_agent: str = DEFAULT_USER_AGENT
    country: str = "US"


def _session_path(explicit: Path | str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env_value = os.getenv(SESSION_ENV)
    if env_value:
        return Path(env_value).expanduser()
    return DEFAULT_SESSION_PATH


def resolve_session_path(explicit: Path | str | None = None) -> Path:
    """返回会话文件路径（显式参数 > LINGXING_ADS_SESSION_FILE > 默认路径）。"""
    return _session_path(explicit)


def load_session(path: Path | str | None = None) -> AbaSession:
    session_path = _session_path(path)
    if not session_path.exists():
        raise AbaSessionError(
            "领星网页会话文件不存在: "
            f"{session_path}；请把 Cookie/CSRF 写入该文件（或设置 {SESSION_ENV}）"
        )
    mode = stat.S_IMODE(session_path.stat().st_mode)
    if mode & 0o077:
        raise AbaSessionError(
            f"会话文件权限过宽({oct(mode)})，请先执行: chmod 600 {session_path}"
        )
    try:
        payload = json.loads(session_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AbaSessionError(
            f"会话文件不是合法 JSON: {session_path} ({type(error).__name__})"
        ) from error
    if not isinstance(payload, dict):
        raise AbaSessionError(f"会话文件顶层必须是对象: {session_path}")

    cookie = payload.get("cookie")
    if not cookie and isinstance(payload.get("cookies"), dict):
        cookie = "; ".join(
            f"{name}={value}"
            for name, value in payload["cookies"].items()
            if value is not None and str(value) != ""
        )
    csrf_token = payload.get("csrf_token") or payload.get("csrfToken")
    company_id = payload.get("company_id") or payload.get("companyId")
    profile_id = payload.get("profile_id") or payload.get("profileId")
    missing = [
        name
        for name, value in (
            ("cookie", cookie),
            ("csrf_token", csrf_token),
            ("company_id", company_id),
            ("profile_id", profile_id),
        )
        if not value
    ]
    if missing:
        raise AbaSessionError(
            f"会话文件缺少字段: {', '.join(missing)}（{session_path}）"
        )
    return AbaSession(
        cookie=str(cookie),
        csrf_token=str(csrf_token),
        company_id=str(company_id),
        profile_id=str(profile_id),
        user_agent=str(payload.get("user_agent") or DEFAULT_USER_AGENT),
        country=str(payload.get("country") or "US"),
    )


def _headers(session: AbaSession) -> dict[str, str]:
    return {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": ORIGIN,
        "Referer": REFERER,
        "User-Agent": session.user_agent,
        "X-AK-Ad-Page-Name": PAGE_NAME,
        "X-AK-Company-Id": session.company_id,
        "X-AK-Cooperative-Key": "0",
        "X-CSRF-TOKEN": session.csrf_token,
        "Cookie": session.cookie,
    }


class _RetryableError(RuntimeError):
    """网络错误或服务端 5xx/429，外层按退避重试。"""


def _request_once(
    session: AbaSession,
    body: dict[str, Any],
    *,
    timeout: float,
) -> dict[str, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        ENDPOINT,
        data=data,
        headers=_headers(session),
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise AbaAuthError(
                "领星网页登录态已失效（HTTP "
                f"{error.code}），请重新导出 Cookie 并更新会话文件"
            ) from None
        if error.code in (429, 500, 502, 503, 504):
            raise _RetryableError(f"HTTP {error.code}") from None
        raise RuntimeError(f"领星 ABA 接口请求失败: HTTP {error.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise _RetryableError(f"网络异常 {type(error).__name__}") from None

    text = raw.decode("utf-8", "replace")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        raise AbaAuthError(
            "领星返回的不是 JSON（通常是登录态失效或跳转登录页），"
            "请重新导出 Cookie 并更新会话文件"
        ) from None
    if not isinstance(payload, dict):
        raise RuntimeError("领星 ABA 接口返回结构异常: 顶层不是对象")
    code = payload.get("code")
    if code is not None and code not in (0, 200, "0", "200"):
        if _as_int(code) in AUTH_CODES:
            raise AbaAuthError(
                f"领星网页登录态已失效（code={code}），请重新导出 Cookie 并更新会话文件"
            )
    return payload


def _request(
    session: AbaSession,
    body: dict[str, Any],
    *,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """带退避重试：网络/5xx/429、“服务器繁忙”与“请求太频繁”都重试。"""
    attempts = len(RETRY_DELAYS) + 1
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            payload = _request_once(session, body, timeout=timeout)
        except _RetryableError as error:
            last_error = error
            if attempt + 1 < attempts:
                print(
                    f"[重试 {attempt + 1}/{attempts - 1}] 领星接口 {error}，"
                    f"{RETRY_DELAYS[attempt]:.0f}s 后重试",
                    flush=True,
                )
                time.sleep(RETRY_DELAYS[attempt])
                continue
            raise RuntimeError(f"领星 ABA 接口重试后仍失败: {error}") from None
        code = payload.get("code")
        message = str(payload.get("msg") or payload.get("message") or "")
        if (
            code is not None
            and code not in (0, 200, "0", "200")
            and any(marker in message for marker in BUSY_MARKERS)
        ):
            last_error = RuntimeError(f"code={code}, message={message[:200]}")
            if attempt + 1 < attempts:
                print(
                    f"[重试 {attempt + 1}/{attempts - 1}] 领星接口繁忙"
                    f"（code={code}），{RETRY_DELAYS[attempt]:.0f}s 后重试",
                    flush=True,
                )
                time.sleep(RETRY_DELAYS[attempt])
                continue
            raise RuntimeError(
                f"领星 ABA 接口返回异常: {last_error}"
            ) from None
        if code is not None and code not in (0, 200, "0", "200"):
            raise RuntimeError(
                f"领星 ABA 接口返回异常: code={code}, message={message[:200]}"
            )
        return payload
    raise RuntimeError(  # pragma: no cover - 上面循环必 return 或 raise
        f"领星 ABA 接口重试失败: {last_error}"
    )


def _as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _first_value(mapping: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] not in (None, ""):
            return mapping[key]
    return None


def split_page(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], int | None]:
    """从响应 envelope 中取出数据行和 total。"""
    data = payload.get("data")
    rows: list[dict[str, Any]] = []
    total: int | None = None
    if isinstance(data, list):
        rows = [row for row in data if isinstance(row, dict)]
    elif isinstance(data, dict):
        for key in ROW_LIST_KEYS:
            value = data.get(key)
            if isinstance(value, list):
                rows = [row for row in value if isinstance(row, dict)]
                break
        total = _as_int(_first_value(data, TOTAL_KEYS))
        if total is None and rows:
            # 当前网页接口只返回分页行，不返回 total；空页仍是分页终点。
            total = None
    elif data is None:
        # 该周无数据时接口可能返回 data=null
        rows = []
    else:
        raise RuntimeError("领星 ABA 接口返回结构异常: data 既不是数组也不是对象")
    if total is None:
        total = _as_int(_first_value(payload, TOTAL_KEYS))
    return rows, total


def parse_term_row(row: dict[str, Any]) -> tuple[str, int] | None:
    term = _first_value(row, TERM_KEYS)
    rank = _as_int(_first_value(row, RANK_KEYS))
    if not isinstance(term, str) or not term.strip() or rank is None:
        return None
    return term.strip(), rank


def build_body(
    session: AbaSession,
    term: str,
    week_start: date,
    week_end: date,
    *,
    accurate: int,
    page: int,
    page_size: int,
    start: int | None = None,
) -> dict[str, Any]:
    return {
        "country": session.country,
        "report_period": "WEEK",
        "paging": 1,
        "order": [{"column": "searchrank", "sort": "asc"}],
        "start": max(page - 1, 0) * page_size if start is None else max(start, 0),
        "with_translation": 0,
        "length": page_size,
        "per_page": page_size,
        "page": page,
        "seach_term_accurate": accurate,
        "seach_term": term,
        "report_date": f"{week_start.isoformat()} - {week_end.isoformat()}",
        "searchrank": ["", ""],
        "clickrank": ["", ""],
        "cvrshare": ["", ""],
        "searchterm_length": ["", ""],
        "eliminate_searchterm": [],
        "profile_id": session.profile_id,
    }


def fetch_page(
    session: AbaSession,
    term: str,
    week_start: date,
    week_end: date,
    *,
    accurate: int,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    start: int | None = None,
) -> tuple[list[dict[str, Any]], int | None]:
    if page_size > MAX_PAGE_SIZE:
        print(
            f"[提示] page_size={page_size} 超过接口上限，按 {MAX_PAGE_SIZE} 请求",
            flush=True,
        )
        page_size = MAX_PAGE_SIZE
    payload = _request(
        session,
        build_body(
            session,
            term,
            week_start,
            week_end,
            accurate=accurate,
            page=page,
            page_size=page_size,
            start=start,
        ),
    )
    rows, total = split_page(payload)
    if rows:
        keys = set(rows[0])
        if not any(key in keys for key in TERM_KEYS) or not any(
            key in keys for key in RANK_KEYS
        ):
            raise RuntimeError(
                "领星 ABA 接口字段无法识别，返回字段为: "
                + ", ".join(sorted(keys))
            )
    return rows, total


class TermRankResult(dict):
    """{归一化搜索词: (排名, 原始词)}，附带本次抓取结果是否完整。

    继承 dict 是为了让 `fetch_term_ranks()` 的返回类型保持兼容（仍是 dict，
    老调用方、序列化与既有测试都无需改动）；`complete=False` 表示分页
    可能被截断：数据照常可用，但不应作为完整结果复用到别处
    （见 `sync_feishu_aba_search_terms._fetch_week` 的缓存逻辑）。
    """

    def __init__(
        self,
        terms: dict[str, tuple[int, str]] | None = None,
        *,
        complete: bool = True,
        reason: str = "",
    ) -> None:
        super().__init__(terms or {})
        self.complete = complete
        self.reason = reason


def fetch_term_ranks_with_meta(
    session: AbaSession,
    term: str,
    week_start: date,
    week_end: date,
    *,
    accurate: int,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int | None = None,
) -> TermRankResult:
    """抓取一个词根的全部匹配词，并标注结果是否完整。

    完整性判据（决定能否把同一份结果复用到别的部门/工作簿）：

    - `total` 已知且 `start >= total`：完整；
    - 正常短页/空页自然结束：完整；
    - 到分页上限且确实还有下一页：不完整；
    - 连续 2 页没有新增词：不完整；
    - 空页但 `total` 显示还有没取到的行：不完整。

    第 2 页及以后的空页会先重试一次（多 1 次请求，间隔
    `PAGE_INTERVAL_SECONDS`），吸收上游偶发的空返回；重试仍为空才按上面
    的规则收尾。
    """
    collected: dict[str, tuple[int, str]] = {}
    page = 1
    start = 0
    page_limit = max_pages or DEFAULT_MAX_PAGES
    stagnant_pages = 0
    while page <= page_limit:
        rows, total = fetch_page(
            session,
            term,
            week_start,
            week_end,
            accurate=accurate,
            page=page,
            page_size=page_size,
            start=start,
        )
        if not rows and page > 1:
            # 上游偶尔在中间页返回空（data=null）：间隔一拍重试同一页，
            # 仍为空才当作分页结束。首页为空属正常「该周未发布」，不重试。
            time.sleep(PAGE_INTERVAL_SECONDS)
            rows, total = fetch_page(
                session,
                term,
                week_start,
                week_end,
                accurate=accurate,
                page=page,
                page_size=page_size,
                start=start,
            )
        if not rows:
            if total is not None and start < total:
                return TermRankResult(
                    collected,
                    complete=False,
                    reason=f"第 {page} 页为空，但 total={total}、已取 {start} 行",
                )
            return TermRankResult(collected)
        before = len(collected)
        for row in rows:
            parsed = parse_term_row(row)
            if parsed is None:
                continue
            text, rank = parsed
            key = normalize_term(text)
            if not key:
                continue
            previous = collected.get(key)
            if previous is None or rank < previous[0]:
                collected[key] = (rank, text)
        # 接口可能把每页条数限制得比 page_size 更小，按实际返回行数推进，
        # 避免 start 跳跃漏数据。
        start += len(rows)
        if total is not None and start >= total:
            return TermRankResult(collected)
        stagnant_pages = stagnant_pages + 1 if len(collected) == before else 0
        if stagnant_pages >= 2:
            return TermRankResult(
                collected,
                complete=False,
                reason=f"连续 {stagnant_pages} 页无新增词（已取 {start} 行）",
            )
        if page == page_limit:
            if len(rows) >= page_size:
                print(
                    f"[警告] 词 {term!r} 达到分页上限 {page_limit} 页，"
                    f"可能未抓全（已收 {len(collected)} 个词）",
                    flush=True,
                )
                return TermRankResult(
                    collected,
                    complete=False,
                    reason=f"达到分页上限 {page_limit} 页",
                )
            return TermRankResult(collected)
        page += 1
        time.sleep(PAGE_INTERVAL_SECONDS)
    return TermRankResult(
        collected,
        complete=False,
        reason=f"达到分页上限 {page_limit} 页",
    )


def fetch_term_ranks(
    session: AbaSession,
    term: str,
    week_start: date,
    week_end: date,
    *,
    accurate: int,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int | None = None,
) -> dict[str, tuple[int, str]]:
    """抓取一个词根的全部匹配词，返回 {归一化搜索词: (排名, 原始词)}。

    兼容包装：需要判断结果是否完整（例如跨部门复用缓存）时用
    `fetch_term_ranks_with_meta()`。
    """
    return fetch_term_ranks_with_meta(
        session,
        term,
        week_start,
        week_end,
        accurate=accurate,
        page_size=page_size,
        max_pages=max_pages,
    )


def fetch_terms(
    session: AbaSession,
    term: str,
    week_start: date,
    week_end: date,
    *,
    accurate: int,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int | None = None,
) -> dict[str, int]:
    """抓取一个词根的全部匹配词，返回 {归一化搜索词: 排名}。"""
    ranks = fetch_term_ranks(
        session,
        term,
        week_start,
        week_end,
        accurate=accurate,
        page_size=page_size,
        max_pages=max_pages,
    )
    return {key: rank for key, (rank, _display) in ranks.items()}


def normalize_term(value: str) -> str:
    return " ".join(value.strip().casefold().split())


def aba_week_for(day: date) -> tuple[date, date]:
    """返回包含 day 的 ABA 周（周日–周六）。"""
    start = day - timedelta(days=(day.weekday() + 1) % 7)
    return start, start + timedelta(days=6)


def latest_completed_week(today: date) -> tuple[date, date]:
    """最近一个已经结束的 ABA 周（周六严格早于今天）。"""
    days_since_saturday = (today.weekday() - 5) % 7
    if days_since_saturday == 0:
        days_since_saturday = 7
    return aba_week_for(today - timedelta(days=days_since_saturday))


def candidate_weeks(today: date, count: int = 4) -> list[tuple[date, date]]:
    weeks = [latest_completed_week(today)]
    for _ in range(count - 1):
        start = weeks[-1][0] - timedelta(days=7)
        weeks.append((start, start + timedelta(days=6)))
    return weeks


def iso_year_weeks(
    year: int,
    *,
    today: date | None = None,
) -> list[tuple[date, date]]:
    """返回某 ISO 年的全部 ABA 周（周日–周六），截至最近完整周。

    领星周号按周六所在 ISO 周编号，因此“2026 年第 1 周”对应
    2025-12-28（周日）~ 2026-01-03（周六）。
    """
    latest_end = latest_completed_week(today or date.today())[1]
    total_weeks = date(year, 12, 28).isocalendar().week
    weeks: list[tuple[date, date]] = []
    for number in range(1, total_weeks + 1):
        monday = date.fromisocalendar(year, number, 1)
        start = monday - timedelta(days=1)
        end = monday + timedelta(days=5)
        if end > latest_end:
            break
        weeks.append((start, end))
    return weeks


def week_label(week_start: date, week_end: date) -> str:
    """日期区间，如 2026.10.18-10.24；跨年时补全年份。"""
    start_text = f"{week_start.year}.{week_start.month}.{week_start.day}"
    if week_end.year != week_start.year:
        end_text = f"{week_end.year}.{week_end.month}.{week_end.day}"
    else:
        end_text = f"{week_end.month}.{week_end.day}"
    return f"{start_text}-{end_text}"


def week_number_label(week_start: date, week_end: date) -> str:
    """领星周号列名，如“2026年第43周”，按该周周六所在 ISO 周。

    领星 ABA 周为周日–周六；截图中的“2026 年第 43 周”覆盖
    2026-10-18 ~ 2026-10-24，与 week_end（周六）的 ISO 周号一致。
    """
    iso = week_end.isocalendar()
    return f"{iso.year}年第{iso.week}周"


def week_end_label(week_start: date, week_end: date) -> str:
    """周列名，用该周结束日（周六）的中文日期，如“2026年6月20日”。"""
    return f"{week_end.year}年{week_end.month}月{week_end.day}日"


def resolve_week(today: date, report_week: str | None) -> tuple[date, date]:
    if report_week:
        value = datetime.strptime(report_week, "%Y-%m-%d").date()
        return aba_week_for(value)
    return latest_completed_week(today)


def probe_aba_search_terms(
    *,
    term: str = "bathing suit",
    report_week: str | None = None,
    session_file: Path | str | None = None,
    modes: str = "0,1,2,3",
) -> None:
    """打印指定词在各“精确度”档位下的返回结构，用于联调诊断。"""
    session = load_session(session_file)
    week = resolve_week(date.today(), report_week)
    mode_list = [int(value) for value in str(modes).split(",") if value.strip()]
    _probe(session, term, week, mode_list)


def _probe(session: AbaSession, term: str, week: tuple[date, date], modes: list[int]) -> None:
    print(f"接口: {ENDPOINT}")
    print(
        f"数据周: {week[0]} - {week[1]}"
        f"（{week_label(*week)} / {week_number_label(*week)}）"
    )
    print(f"词: {term}")
    for index, mode in enumerate(modes):
        if index:
            time.sleep(PAGE_INTERVAL_SECONDS)
        try:
            payload = _request(
                session,
                build_body(
                    session,
                    term,
                    week[0],
                    week[1],
                    accurate=mode,
                    page=1,
                    page_size=5,
                ),
            )
            rows, total = split_page(payload)
        except Exception as error:  # noqa: BLE001 - 探针需要逐档报告
            print(f"mode={mode}: 失败 {type(error).__name__}: {error}")
            continue
        keys = sorted(rows[0]) if rows else []
        print(f"mode={mode}: total={total}, 返回={len(rows)} 行, 字段={keys}")
        for row in rows[:5]:
            print("   ", {key: row.get(key) for key in keys if key in (
                *TERM_KEYS, *RANK_KEYS, "clickrank", "cvrshare", "searchterm_length",
            )})


def main() -> int:
    parser = argparse.ArgumentParser(description="领星 ABA 搜索词网页接口探针")
    parser.add_argument("--term", default="bathing suit")
    parser.add_argument("--week", help="YYYY-MM-DD，吸附到所在 ABA 周；默认最近完整周")
    parser.add_argument("--session-file", type=Path)
    parser.add_argument("--modes", default="0,1,2,3")
    args = parser.parse_args()
    try:
        session = load_session(args.session_file)
    except AbaSessionError as error:
        print(error, file=sys.stderr)
        return 2
    week = resolve_week(date.today(), args.week)
    modes = [int(value) for value in args.modes.split(",") if value.strip()]
    _probe(session, args.term, week, modes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
