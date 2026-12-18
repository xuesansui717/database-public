"""门户新前端的页面渲染（驾驶舱 + 采购履约看板）。

全部服务端渲染，图表是内联 SVG，页面里没有任何外部资源（无 CDN、无字体、无图片）。
所有动态文本都经过 ``html.escape``。
"""

from __future__ import annotations

from datetime import date, datetime
from html import escape
from typing import Any, Mapping, Sequence

from . import charts
from .domain_registry import DOMAINS, Domain
from .purchase_filters import ALLOWED_DAYS, ALLOWED_STATUSES, Filters


# 过渡期仍保留的 Metabase 看板（只做入口，不改它们的配置）。
LEGACY_PRESENTATION: dict[str, tuple[str, str, str]] = {
    "management-overview": ("◫", "管理驾驶舱", "#2F6FED"),
    "catalog-listing": ("◇", "商品渠道", "#0F9F8F"),
    "sales-analysis": ("↗", "销售表现", "#6C5CE7"),
    "logistics-fulfillment": ("⌁", "履约追踪", "#E88922"),
    "sync-health": ("✓", "系统运维", "#15836D"),
}
LEGACY_FALLBACK = ("•", "业务看板", "#2F6FED")
LEGACY_DESCRIPTIONS = {
    "management-overview": "核心经营指标、趋势和业务异常总览",
    "catalog-listing": "商品层级、Listing映射与异常覆盖分析",
    "sales-analysis": "按店铺、MSKU与商品分析销量趋势",
    "logistics-fulfillment": "FBA货件、物流时效与轨迹异常",
    "sync-health": "同步任务、数据时效与质量健康状态",
}

NATIVE_CODES = {domain.code for domain in DOMAINS if domain.online}

CSS = """
:root{
  --navy:#0b1830; --navy2:#132846; --accent:#2868f0;
  --ink:#162033; --muted:#748096; --line:#e7ecf4; --bg:#f4f7fb;
  --s1:#257de0; --s2:#f47230; --s3:#00b894;
  --good:#12b76a; --warn:#f79009; --bad:#f04438;
  --good-bg:#e9f8f2; --warn-bg:#fff4dc; --bad-bg:#fbecec;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
     font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;}
a{color:inherit}
.nav{min-height:64px;background:var(--navy);color:#fff;display:flex;align-items:center;
     justify-content:space-between;gap:16px;padding:10px 32px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:12px;font-size:17px;font-weight:700;letter-spacing:.3px}
.mark{width:32px;height:32px;border-radius:9px;display:grid;place-items:center;
      background:linear-gradient(135deg,#4b8cff,#2bd6c4);box-shadow:0 6px 16px #0004;font-size:16px}
.nav-links{display:flex;gap:4px;flex-wrap:wrap}
.nav-links a,.nav-links span{color:#c9d7ee;text-decoration:none;font-size:14px;padding:8px 14px;border-radius:8px}
.nav-links a.on{background:#ffffff1a;color:#fff;font-weight:600}
.nav-links span.off{color:#6f819e}
.who{display:flex;align-items:center;gap:10px;color:#c9d7ee;font-size:13px}
.who a{color:#c9d7ee;text-decoration:none}
.avatar{width:30px;height:30px;border-radius:50%;background:#2a4470;display:grid;place-items:center;font-size:12px;color:#fff}
.wrap{max-width:1400px;margin:0 auto;padding:26px 32px 60px}

.hero{background:linear-gradient(120deg,var(--navy2),#1d4f91 60%,#2678cd);border-radius:18px;
      padding:26px 30px;color:#fff;display:flex;align-items:center;justify-content:space-between;
      gap:20px;flex-wrap:wrap;box-shadow:0 14px 34px #234b7d22;position:relative;overflow:hidden}
.hero:after{content:"";position:absolute;width:260px;height:260px;border:52px solid #ffffff0c;
            border-radius:50%;right:-70px;top:-100px}
.hero h1{margin:0 0 6px;font-size:26px;font-weight:700}
.hero p{margin:0;color:#cfe0f7;font-size:14px}
.hero-right{display:flex;gap:10px;position:relative;z-index:1;flex-wrap:wrap}
.chip{background:#ffffff14;border:1px solid #ffffff26;border-radius:10px;padding:10px 14px;font-size:13px;color:#e6eefc}
.chip b{display:block;font-size:17px;margin-top:2px;color:#fff}

.kpis{display:grid;grid-template-columns:repeat(6,1fr);gap:14px;margin:18px 0 6px}
.kpi{background:#fff;border:1px solid var(--line);border-radius:15px;padding:16px 18px 14px;
     box-shadow:0 4px 14px #243b5a0a}
.kpi .lab{color:var(--muted);font-size:12px;display:flex;align-items:center;gap:6px}
.kpi .val{font-size:29px;font-weight:650;letter-spacing:-.5px;margin-top:6px;font-variant-numeric:tabular-nums}
.kpi .val small{font-size:13px;font-weight:500;color:var(--muted);margin-left:4px}
.kpi .val.pending{font-size:20px;color:var(--muted);letter-spacing:0}
.kpi .foot{margin-top:8px;font-size:12px;color:var(--muted)}
.kpi.warn{border-color:#fde4c4;background:linear-gradient(180deg,#fffdf7,#fff)}
.kpi.bad{border-color:#f8d4d1;background:linear-gradient(180deg,#fffafa,#fff)}

.sec{display:flex;align-items:baseline;justify-content:space-between;gap:12px;
     margin:30px 2px 12px;flex-wrap:wrap}
.sec h2{margin:0;font-size:17px;font-weight:650}
.sec span{color:var(--muted);font-size:12px}
.card{background:#fff;border:1px solid var(--line);border-radius:16px;padding:20px 22px;
      box-shadow:0 5px 16px #243b5a09;min-width:0}
.card h3{margin:0 0 2px;font-size:15px;font-weight:650}
.card .sub{color:var(--muted);font-size:12px;margin:0 0 14px}
.grid2{display:grid;grid-template-columns:1.55fr 1fr;gap:16px;align-items:start}
.grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:16px}
.grid2>*,.grid3>*,.domains>*{min-width:0}

.domains{display:grid;grid-template-columns:repeat(3,1fr);gap:16px}
.domain,.legacy-card{position:relative;background:#fff;border:1px solid var(--line);border-radius:16px;
      padding:22px 22px 18px;box-shadow:0 5px 16px #243b5a09;overflow:hidden}
.domain:before,.legacy-card:before{content:"";position:absolute;inset:0 0 auto;height:4px;background:var(--accent)}
.domain .top,.legacy-card .top{display:flex;align-items:center;justify-content:space-between}
.ic{width:42px;height:42px;border-radius:12px;display:grid;place-items:center;font-size:20px;
    background:#eef4ff;color:var(--accent)}
.badge{font-size:11px;border-radius:999px;padding:3px 9px;font-weight:600;background:var(--good-bg);color:#0b8b61}
.badge.off{background:#eef2f7;color:#68758b}
.domain h3,.legacy-card h3{margin:14px 0 4px;font-size:17px}
.domain p,.legacy-card p{margin:0;color:var(--muted);font-size:13px}
.mini{display:flex;gap:26px;margin:16px 0 14px;flex-wrap:wrap}
.mini b{display:block;font-size:19px;font-variant-numeric:tabular-nums}
.mini span{font-size:12px;color:var(--muted)}
.go,.off-note{display:inline-flex;align-items:center;gap:6px;font-size:13px;font-weight:600;
      color:var(--accent);text-decoration:none}
.off-note{color:#8c98ab;font-weight:500}
.domain.is-off{background:#fbfcfe}
.domain.is-off .ic{background:#f1f4f9;color:#9aa6b8}

.toolbar{display:flex;gap:10px;align-items:center;margin:14px 0 16px;flex-wrap:wrap}
.fchip{background:#fff;border:1px solid #d8e0ec;border-radius:10px;padding:7px 12px;font-size:13px;
       color:#3c4b63;display:inline-flex;align-items:center;gap:6px}
.fchip b{font-weight:600;color:var(--ink)}
.fchip select{border:0;background:transparent;font:inherit;color:var(--ink);font-weight:600;
       max-width:220px;outline:none;cursor:pointer}
.fapply{background:#2868f0;border:0;color:#fff;border-radius:10px;padding:9px 16px;font:inherit;
       font-weight:600;cursor:pointer}
.spacer{flex:1}
.stamp{font-size:12px;color:var(--muted)}

table{width:100%;border-collapse:collapse}
th{font-size:12px;color:#667085;text-align:left;padding:10px 12px;background:#f8fafd;
   border-bottom:1px solid #edf1f7;font-weight:600}
td{padding:12px;border-bottom:1px solid #f0f3f8;font-size:13.5px;font-variant-numeric:tabular-nums}
tr:last-child td{border-bottom:0}
.pill{display:inline-block;border-radius:999px;padding:3px 10px;font-size:12px;font-weight:600}
.pill.bad{background:var(--bad-bg);color:#b43a3a}
.pill.warn{background:var(--warn-bg);color:#a56800}
.pill.good{background:var(--good-bg);color:#0b8b61}
.pill.info{background:#eaf1ff;color:#2868f0}
.empty-row td{color:var(--muted);text-align:center;padding:26px 12px}

.legend{display:flex;gap:16px;font-size:12px;color:#667085;margin-top:10px;flex-wrap:wrap}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;vertical-align:-1px}
.chart{overflow-x:auto;margin:0 -2px}
.chart svg{display:block}
.up{color:var(--good);font-weight:600}
.down{color:var(--bad);font-weight:600}
.note{font-size:12px;color:#93a3bd;margin:8px 2px 0}
.pending-box{display:flex;align-items:center;justify-content:center;min-height:150px;
             border:1px dashed var(--line);border-radius:12px;background:#fbfcfe;
             color:var(--muted);font-size:14px;letter-spacing:.5px}
.deadlines{display:flex;gap:12px;margin:10px 0 4px;flex-wrap:wrap}
.deadlines>div{flex:1;min-width:88px;border-radius:12px;padding:14px}
.deadlines b{font-size:24px;font-variant-numeric:tabular-nums}
.deadlines span{display:block;font-size:12px}
.dl-bad{background:var(--bad-bg)} .dl-bad span{color:#b43a3a}
.dl-warn{background:var(--warn-bg)} .dl-warn span{color:#a56800}
.dl-ok{background:#eef4ff} .dl-ok span{color:#2868f0}
.alert{background:var(--warn-bg);border:1px solid #f6dfae;border-radius:12px;padding:12px 16px;
       font-size:13px;color:#8a5a00;margin:0 0 14px}
.alert ul{margin:6px 0 0;padding-left:18px}
.devbar{background:#0b1830;color:#ffd479;font-size:12.5px;text-align:center;padding:7px 12px}

@media (max-width:1100px){
  .kpis{grid-template-columns:repeat(3,1fr)}
  .grid2,.grid3,.domains{grid-template-columns:1fr 1fr}
}
@media (max-width:900px){
  .nav{padding:10px 16px}
  .wrap{padding:18px 16px 44px}
  .hero{padding:20px 18px}
  .hero h1{font-size:21px}
  .kpis,.grid2,.grid3,.domains{grid-template-columns:1fr 1fr}
  .card{padding:16px 14px}
  .fchip select{max-width:150px}
  table{font-size:13px}
  th,td{padding:9px 8px}
}
@media (max-width:620px){
  .kpis,.grid2,.grid3,.domains{grid-template-columns:1fr}
  .nav-links{gap:0}
  .nav-links a,.nav-links span{padding:6px 8px;font-size:12.5px}
  .chart.wide svg{min-width:640px}
  table.stack{border-collapse:separate}
  table.stack thead{display:none}
  table.stack tr{display:block;padding:10px 6px;border-bottom:1px solid var(--line)}
  table.stack tr:last-child{border-bottom:0}
  table.stack td{display:flex;justify-content:space-between;gap:14px;border:0;padding:3px 0;
       font-size:13px;text-align:left}
  table.stack td:before{content:attr(data-label);color:var(--muted);font-size:12px;flex:0 0 auto}
  table.stack td.empty-row{display:block;text-align:center}
  table.stack td.empty-row:before{content:""}
}
"""


def _e(value: Any) -> str:
    return escape("" if value is None else str(value), quote=True)


def _clock(value: datetime | None) -> str:
    if value is None:
        return "待同步"
    return value.strftime("%m-%d %H:%M")


def _greeting(hour: int) -> str:
    if hour < 6:
        return "夜深了"
    if hour < 12:
        return "早上好"
    if hour < 18:
        return "下午好"
    return "晚上好"


def nav(
    *,
    active: str,
    user: Mapping[str, Any],
    updated_at: datetime | None,
    extra: str = "",
    allowed: Any = None,
) -> str:
    allowed_codes = None if allowed is None else {str(code) for code in allowed}
    links = ['<a class="on" href="/feishu/portal">驾驶舱</a>' if active == "portal"
             else '<a href="/feishu/portal">驾驶舱</a>']
    for domain in DOMAINS:
        permitted = allowed_codes is None or domain.code in allowed_codes
        if domain.online and domain.entry and permitted:
            current = active == domain.code
            links.append(
                f'<a class="{"on" if current else ""}" href="{_e(domain.entry)}">'
                f"{_e(domain.title)}</a>"
            )
        else:
            links.append(f'<span class="off">{_e(domain.title)}</span>')
    name = str(user.get("name") or "")
    initial = name[:1] or "B"
    return f"""<nav class="nav">
<div class="brand"><span class="mark">▦</span> 跃志有纬 · 公司数据中心</div>
<div class="nav-links">{"".join(links)}</div>
<div class="who"><span>数据更新 {_e(_clock(updated_at))}</span>
{extra}<span class="avatar">{_e(initial)}</span><a href="/feishu/logout">退出</a></div>
</nav>"""


def page(
    *,
    title: str,
    active: str,
    user: Mapping[str, Any],
    body: str,
    updated_at: datetime | None = None,
    banner: str = "",
    extra_nav: str = "",
    allowed: Any = None,
) -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_e(title)}</title>
<style>{CSS}</style>
</head>
<body>
{banner}{nav(active=active, user=user, updated_at=updated_at, extra=extra_nav, allowed=allowed)}
<div class="wrap">
{body}
</div>
</body>
</html>"""


def dev_banner(text: str) -> str:
    return f'<div class="devbar">{_e(text)}</div>'


# ---------------------------------------------------------------------------
# 驾驶舱
# ---------------------------------------------------------------------------


def _kpi_card(item: Mapping[str, Any]) -> str:
    level = str(item.get("level") or "normal")
    klass = "kpi warn" if level == "warn" else "kpi bad" if level == "bad" else "kpi"
    if item.get("pending"):
        value = '<div class="val pending">待接</div>'
    else:
        unit = f"<small>{_e(item.get('unit'))}</small>" if item.get("unit") else ""
        value = f'<div class="val">{_e(format(int(item.get("value") or 0), ","))}{unit}</div>'
    foot = str(item.get("foot") or "")
    lead = str(item.get("foot_lead") or "")
    if lead and foot.startswith(lead):
        foot_html = (
            f'<span class="{_e(item.get("foot_dir") or "up")}">{_e(lead)}</span>'
            f"{_e(foot[len(lead):])}"
        )
    else:
        foot_html = _e(foot)
    return f"""<div class="{klass}"><div class="lab">{_e(item.get("label"))}</div>
{value}<div class="foot">{foot_html}</div></div>"""


def _domain_card(
    domain: Domain, cockpit: Mapping[str, Any] | None, allowed: bool = True
) -> str:
    if domain.online and domain.entry and allowed:
        counters = _domain_mini(domain.code, cockpit)
        return f"""<div class="domain" style="--accent:{_e(domain.accent)}">
<div class="top"><span class="ic">{_e(domain.icon)}</span><span class="badge">数据已接入</span></div>
<h3>{_e(domain.title)}</h3><p>{_e(domain.description)}</p>
{counters}
<a class="go" href="{_e(domain.entry)}">进入看板 →</a>
</div>"""
    if domain.online and domain.entry:
        # 已上线但当前账号没有权限：不显示入口，也不显示数据。
        return f"""<div class="domain is-off" style="--accent:{_e(domain.accent)}">
<div class="top"><span class="ic">{_e(domain.icon)}</span>
<span class="badge off">暂无权限</span></div>
<h3>{_e(domain.title)}</h3><p>{_e(domain.description)}</p>
<div class="mini"><div><b>—</b><span>未授权</span></div></div>
<span class="off-note">需要权限请联系BI管理员</span>
</div>"""
    return f"""<div class="domain is-off" style="--accent:{_e(domain.accent)}">
<div class="top"><span class="ic">{_e(domain.icon)}</span>
<span class="badge off">{_e(domain.soon_note)}</span></div>
<h3>{_e(domain.title)}</h3><p>{_e(domain.description)}</p>
<div class="mini"><div><b>—</b><span>尚未接入</span></div></div>
<span class="off-note">上线后在此进入</span>
</div>"""


def _domain_mini(code: str, cockpit: Mapping[str, Any] | None) -> str:
    if not cockpit or code != "purchase-fulfillment":
        return '<div class="mini"><div><b>—</b><span>指标待接</span></div></div>'
    counts = cockpit["purchase"]["counts"]
    today = _kpi_value(cockpit["kpis"], "collected_today")
    missing = counts["missing_shipment_groups"]
    ledger = counts["ledger_missing"]
    return (
        '<div class="mini">'
        f'<div><b>{_e(today)}</b><span>今日收单</span></div>'
        f'<div><b>{_e(format(missing, ","))}</b><span>货到没发单群</span></div>'
        f'<div><b>{_e(format(ledger, ","))}</b><span>台账待填</span></div>'
        "</div>"
    )


def _kpi_value(kpis: Sequence[Mapping[str, Any]], key: str) -> str:
    for item in kpis:
        if item.get("key") == key:
            if item.get("pending"):
                return "待接"
            return format(int(item.get("value") or 0), ",")
    return "待接"


EXCEPTION_COLUMNS = ("供应商群", "问题", "采购单", "持续", "状态", "指派")


def exception_table(rows: Sequence[Mapping[str, Any]], *, empty_text: str) -> str:
    if not rows:
        return (
            '<tr class="empty-row"><td colspan="6" class="empty-row">'
            f"{_e(empty_text)}</td></tr>"
        )
    labels = EXCEPTION_COLUMNS
    body = []
    for row in rows:
        days = row.get("duration_days")
        if days is None:
            duration = "—"
        elif int(days) <= 0:
            duration = "今天"
        else:
            duration = f"{int(days)} 天"
        pill = str(row.get("status_level") or "info")
        cells = [
            _e(row.get("group")),
            _e(row.get("issue")),
            _e(row.get("po")),
            _e(duration),
            f'<span class="pill {_e(pill)}">{_e(row.get("status_label"))}</span>',
            _e(row.get("assignee") or "—"),
        ]
        body.append(
            "<tr>"
            + "".join(
                f'<td data-label="{_e(labels[index])}">{cell}</td>'
                for index, cell in enumerate(cells)
            )
            + "</tr>"
        )
    return "".join(body)


def exception_head() -> str:
    widths = ("14%", "30%", "", "10%", "14%", "12%")
    return "<thead><tr>" + "".join(
        f'<th style="width:{width}">{_e(label)}</th>' if width else f"<th>{_e(label)}</th>"
        for label, width in zip(EXCEPTION_COLUMNS, widths, strict=True)
    ) + "</tr></thead>"


def render_cockpit(
    *,
    user: Mapping[str, Any],
    cockpit: Mapping[str, Any] | None,
    errors: Sequence[str],
    dashboards: Sequence[Mapping[str, Any]],
    now: datetime,
    banner: str = "",
    message: str = "",
    allowed: Any = None,
    extra_nav: str = "",
) -> str:
    allowed_codes = None if allowed is None else {str(code) for code in allowed}
    if message:
        body = f'<div class="card" style="margin-top:26px">{message}</div>'
        return page(
            title="公司BI门户",
            active="portal",
            user=user,
            body=body,
            updated_at=None,
            banner=banner,
            extra_nav=extra_nav,
            allowed=set(),
        )

    updated_at = (cockpit or {}).get("data_updated_at")
    domain_cards = "".join(
        _domain_card(
            domain, cockpit, allowed_codes is None or domain.code in allowed_codes
        )
        for domain in DOMAINS
    )
    legacy = _legacy_section(dashboards)
    alert = _error_alert(errors)
    greeting = f"{_e(_greeting(now.hour))}，今天 {now.month} 月 {now.day} 日"

    if cockpit is None:
        # 当前账号没有已上线看板的权限：不显示任何业务数字，只留入口结构。
        body = f"""
<div class="hero"><div><h1>{greeting}</h1>
<p>今天没有需要你处理的已上线看板</p></div></div>
{alert}
<div class="card" style="margin-top:18px"><h3>当前账号还没有已上线看板的权限</h3>
<p class="sub">采购履约看板已上线，需要权限请联系BI管理员开通。</p></div>
<div class="sec"><h2>业务看板</h2><span>点击进入对应看板</span></div>
<div class="domains">{domain_cards}</div>
{legacy}
"""
        return page(
            title="公司数据中心 · 驾驶舱",
            active="portal",
            user=user,
            body=body,
            updated_at=None,
            banner=banner,
            extra_nav=extra_nav,
            allowed=set(),
        )

    sync = cockpit.get("sync") or {}
    if sync.get("available"):
        sync_text = (
            f"{sync.get('job_count', 0)} 个任务，{sync.get('success_count', 0)} 个成功"
            + (
                f"、{sync.get('failed_count', 0)} 个失败"
                if int(sync.get("failed_count") or 0)
                else "、无失败"
            )
        )
    else:
        sync_text = "同步状态待接"
    hero_sub = (
        f"数据同步至 {_clock(updated_at)} · {sync_text}"
        f" · 采购待处理 {cockpit.get('exception_total', 0)} 项"
    )
    has_purchase = allowed_codes is None or "purchase-fulfillment" in allowed_codes
    chips = "".join(
        f'<div class="chip">{_e(label)}<b>{_e(value)}</b></div>'
        for label, value in (
            ("在售 Listing", _kpi_value(cockpit["kpis"], "active_listing")),
            ("逾期未签收货件", _kpi_value(cockpit["kpis"], "overdue_logistics")),
            ("需处理异常", f"{cockpit.get('exception_total', 0)} 项"),
        )
    )
    kpis = "".join(_kpi_card(item) for item in cockpit["kpis"])
    todo = cockpit.get("todo") or []
    todo_link = (
        '<a href="/feishu/dashboard/purchase-fulfillment">查看采购履约全部异常 →</a>'
        if has_purchase
        else ""
    )

    body = f"""
<div class="hero"><div>
<h1>{greeting}</h1>
<p>{_e(hero_sub)}</p></div>
<div class="hero-right">{chips}</div></div>

{alert}
<div class="kpis">{kpis}</div>

<div class="sec"><h2>业务看板</h2><span>点击进入对应看板</span></div>
<div class="domains">{domain_cards}</div>

<div class="sec"><h2>今天要处理的</h2><span>{todo_link}</span></div>
<div class="card" style="padding:6px 8px">
<table class="stack">{exception_head()}
{exception_table(todo, empty_text="当前没有需要处理的采购异常")}
</table></div>
<p class="note">数字全部取自数仓 ads 层，每天 07:00 与 14:30 两班同步后更新；处理完的条目会自动从清单消失。</p>
{legacy}
"""
    return page(
        title="公司数据中心 · 驾驶舱",
        active="portal",
        user=user,
        body=body,
        updated_at=updated_at,
        banner=banner,
        extra_nav=extra_nav,
        allowed=allowed_codes,
    )


def _legacy_section(dashboards: Sequence[Mapping[str, Any]]) -> str:
    rows = [item for item in dashboards if str(item.get("dashboard_code")) not in NATIVE_CODES]
    if not rows:
        return ""
    cards = []
    for item in rows:
        code = str(item.get("dashboard_code"))
        icon, label, accent = LEGACY_PRESENTATION.get(code, LEGACY_FALLBACK)
        description = str(item.get("description") or "") or LEGACY_DESCRIPTIONS.get(code, "经营数据分析")
        cards.append(
            f"""<div class="legacy-card" style="--accent:{accent}">
<div class="top"><span class="ic">{_e(icon)}</span><span class="badge off">Metabase</span></div>
<h3>{_e(item.get("title"))}</h3><p>{_e(description)}</p>
<div class="mini"><div><b>—</b><span>{_e(label)}</span></div></div>
<a class="go" href="/feishu/dashboard/{_e(code)}">进入看板 →</a>
</div>"""
        )
    return f"""
<div class="sec"><h2>原 Metabase 看板</h2><span>过渡期保留，新页面逐步替代</span></div>
<div class="domains">{"".join(cards)}</div>
"""


def _pending_box(text: str = "数据暂不可用，待接") -> str:
    """取数失败时的图表占位：明确写「待接」，不画 0 点也不写「没有数据」。"""
    return f'<div class="pending-box">{_e(text)}</div>'


def _error_alert(errors: Sequence[str]) -> str:
    if not errors:
        return ""
    items = "".join(f"<li>{_e(error)}</li>" for error in errors[:6])
    more = f"<li>另有 {len(errors) - 6} 项…</li>" if len(errors) > 6 else ""
    return (
        '<div class="alert"><b>数据暂不可用</b>：以下数据没取到，相关卡片显示「待接」。'
        f"<ul>{items}{more}</ul></div>"
    )


# ---------------------------------------------------------------------------
# 采购履约看板
# ---------------------------------------------------------------------------


def _select(name: str, options: Sequence[tuple[str, str]], current: str) -> str:
    rendered = "".join(
        f'<option value="{_e(value)}"{" selected" if value == current else ""}>'
        f"{_e(label)}</option>"
        for value, label in options
    )
    return f'<select name="{_e(name)}" onchange="this.form.submit()">{rendered}</select>'


def _status_options() -> list[tuple[str, str]]:
    return [(key, label) for key, label in ALLOWED_STATUSES.items()]


def render_purchase(
    *,
    user: Mapping[str, Any],
    dashboard: Mapping[str, Any],
    errors: Sequence[str],
    now: datetime,
    banner: str = "",
    extra_nav: str = "",
    allowed: Any = None,
) -> str:
    filters: Filters = dashboard["filters"]
    updated_at = dashboard.get("data_updated_at")
    groups = dashboard.get("groups") or []
    group_options = [("", "全部")] + [(name, name) for name in groups]
    day_options = [(str(days), f"近 {days} 天") for days in ALLOWED_DAYS]

    available = dashboard.get("available") or {}
    ledger_ok = bool(available.get("ledger", True))
    shipments_ok = bool(available.get("shipments", True))

    alerts = _error_alert(errors)
    if not ledger_ok:
        alerts += (
            '<div class="alert">台账相关卡片显示「待接」：群台账快照视图还没取到数据，'
            "请联系数据管理员确认群台账同步任务。</div>"
        )
    kpis = "".join(_kpi_card(item) for item in dashboard["kpis"])

    trend = dashboard["trend"]
    trend_pending = bool(trend.get("pending")) or not shipments_ok
    top_groups = dashboard["top_groups"]
    fill_rates = dashboard["fill_rates"]
    status_dist = dashboard["status_dist"]
    deadlines = dashboard["deadlines"]
    trend_svg = (
        _pending_box("送货单数据集暂不可用，趋势待接")
        if trend_pending
        else charts.area_line_chart(trend["series"], label_format=_month_day)
    )
    groups_svg = (
        _pending_box("送货单数据集暂不可用，按群收单待接")
        if trend_pending
        else charts.group_bar_chart(top_groups)
    )
    fill_svg = (
        _pending_box("台账数据集暂不可用，填写率待接")
        if not ledger_ok
        else charts.fill_rate_chart(fill_rates)
    )
    donut_svg = (
        _pending_box("台账数据集暂不可用，状态分布待接")
        if not ledger_ok
        else charts.donut_chart(status_dist["items"], total=status_dist["total"])
    )
    missing_count = sum(1 for row in top_groups if row.get("missing"))

    deadline_text = "按群台账最新快照"
    exceptions = dashboard["exceptions"]

    trend_sub = (
        "送货单数据集暂不可用，趋势显示「待接」"
        if trend_pending
        else f"按送货单在群里的提交时间统计，共 {trend['total']} 份"
    )
    top_sub = (
        "送货单数据集暂不可用，按群收单待接"
        if trend_pending
        else f"显示收单份数；红色为货到没发单的群（{missing_count} 个）"
    )
    ledger_span = (
        f"{deadline_text} · 在产 — 单" if not ledger_ok
        else f"{deadline_text} · 在产 {deadlines['total']} 单"
    )
    if ledger_ok:
        deadlines_html = f"""<div class="deadlines">
      <div class="dl-bad"><b>{deadlines["overdue"]}</b><span>已超期</span></div>
      <div class="dl-warn"><b>{deadlines["soon"]}</b><span>7 天内到期</span></div>
      <div class="dl-ok"><b>{deadlines["normal"]}</b><span>正常在产</span></div>
    </div>
    <div class="deadlines">
      <div class="dl-warn" style="flex:1"><b>{deadlines["undated"]}</b><span>日期未填（未计入临期与超期）</span></div>
    </div>
    <p class="note">「日期未填」单独列出，不参与临期与超期判断，避免把没有日期的单当成正常。</p>"""
    else:
        deadlines_html = _pending_box("台账数据集暂不可用，临期与超期待接")
    status_sub = (
        "台账数据集暂不可用" if not ledger_ok else f"在产单 {status_dist['total']} 单"
    )
    fill_sub = (
        "台账数据集暂不可用" if not ledger_ok else "「预计全部送出日期」已填比例"
    )

    body = f"""
<div style="display:flex;align-items:flex-end;justify-content:space-between;gap:16px;flex-wrap:wrap">
<div><h2 style="margin:0;font-size:22px">采购履约</h2>
<p style="margin:4px 0 0;color:var(--muted);font-size:13px">送货单收集 · 台账填写 · 临期订单 · 收货质检</p></div>
<span class="stamp">数据更新 {_e(_clock(updated_at))}</span></div>

<form class="toolbar" method="get" action="/feishu/dashboard/purchase-fulfillment">
  <label class="fchip">供应商群：{_select("group", group_options, filters.group)}</label>
  <label class="fchip">时间：{_select("days", day_options, str(filters.days))}</label>
  <label class="fchip">状态：{_select("status", _status_options(), filters.status)}</label>
  <button class="fapply" type="submit">应用</button>
  <span class="spacer"></span>
  <span class="stamp">口径：送货单按下单群归属；台账为最新快照；状态筛选只作用于趋势与按群收单</span>
</form>

{alerts}
<div class="kpis">{kpis}</div>

<div class="sec"><h2>送货单收集</h2><span>近 {filters.days} 天 · {_e(trend["status_label"])}</span></div>
<div class="grid2">
  <div class="card"><h3>每日收单趋势</h3>
    <p class="sub">{trend_sub}</p>
    <div class="chart wide">{trend_svg}</div>
    <div class="legend"><span><i style="background:#257de0"></i>每日收单份数</span>
    <span>纵轴：份</span></div>
  </div>
  <div class="card"><h3>按群收单（近 {filters.days} 天 Top 8）</h3>
    <p class="sub">{top_sub}</p>
    <div class="chart">{groups_svg}</div>
    <div class="legend"><span><i style="background:#257de0"></i>正常收单</span>
    <span><i style="background:#f47230"></i>该群另有货到没发单</span>
    <span><i style="background:#f04438"></i>完全没有送货单</span></div>
  </div>
</div>

<div class="sec"><h2>台账填写</h2><span>{ledger_span}</span></div>
<div class="grid3">
  <div class="card"><h3>按群填写率</h3>
    <p class="sub">{fill_sub}</p>
    <div class="chart">{fill_svg}</div>
    <div class="legend"><span><i style="background:#00b894"></i>≥75%</span>
    <span><i style="background:#f79009"></i>45–75%</span>
    <span><i style="background:#f04438"></i>&lt;45%</span></div>
  </div>
  <div class="card"><h3>生产状态分布</h3>
    <p class="sub">{status_sub}</p>
    <div class="chart">{donut_svg}</div>
  </div>
  <div class="card"><h3>临期与超期</h3>
    <p class="sub">按「预计全部送出日期」与今天比较</p>
    {deadlines_html}
  </div>
</div>

<div class="sec"><h2>异常清单</h2>
<span>货到没发单 · 被拒没下文 · 挂不上明细 · 形态不合规 · 待核对（{len(exceptions)} 条）</span></div>
<div class="card" style="padding:6px 8px">
<table class="stack">{exception_head()}
{exception_table(exceptions, empty_text="当前没有需要处理的采购异常")}
</table></div>
<p class="note">状态筛选不改变异常清单（异常本身就是待处理的全部项）；点上方筛选可按供应商群收窄。</p>
"""
    return page(
        title="采购履约 · 公司数据中心",
        active="purchase-fulfillment",
        user=user,
        body=body,
        updated_at=updated_at,
        banner=banner,
        extra_nav=extra_nav,
        allowed=allowed,
    )


def _month_day(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return f"{value.month:02d}-{value.day:02d}"
    text = str(value)
    return text[5:10] if len(text) >= 10 else text
