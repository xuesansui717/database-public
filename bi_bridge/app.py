from __future__ import annotations

import asyncio
import logging
import re
import secrets
from datetime import date, datetime
from html import escape
from typing import Mapping
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from aiohttp import ClientSession, ClientTimeout, web

from . import views
from .config import Settings
from .database import (
    admin_snapshot,
    get_allowed_dashboard,
    get_user,
    list_user_dashboards,
    user_has_role,
    update_user_access,
    upsert_dashboard,
    upsert_user,
)
from .domain_registry import DOMAINS
from .feishu import AUTHORIZE_URL, FeishuOAuthError, FeishuUser
from .feishu import exchange_code, get_user_info
from .security import create_jwt, sign_payload, verify_payload
from .metabase import (
    MetabaseProvisionError,
    create_backend_session,
    deactivate_analyst,
    metabase_session_user_id,
    provision_analyst,
)
from .purchase_data import load_purchase, today_shanghai
from .purchase_filters import Filters
from .purchase_metrics import build_cockpit, build_purchase_dashboard


LOG = logging.getLogger("bi_bridge")
SESSION_COOKIE = "company_bi_session"

SHANGHAI = ZoneInfo("Asia/Shanghai")
PURCHASE_DASHBOARD_CODE = "purchase-fulfillment"
PURCHASE_DASHBOARD_PATH = f"/dashboard/{PURCHASE_DASHBOARD_CODE}"
DEV_USER = {
    "open_id": "dev-local-preview",
    "name": "本地预览",
    "email": "",
    "status": "active",
    "is_admin": True,
    "metabase_user_id": None,
    "metabase_email": "",
}


LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})
LOOPBACK_REMOTES = frozenset({"127.0.0.1", "::1"})

# Host 头严格解析：主机名（或方括号 IPv6 字面量）+ 可选端口，其余一律不认。
# 不能用 `_hostname_only` 的宽松切分：`127.0.0.1:80@evil.com` 会被切成 127.0.0.1。
_HOST_HEADER_RE = re.compile(
    r"^(?P<host>\[(?P<v6>[0-9A-Fa-f:]+)\]|(?P<name>[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?))"
    r"(?::(?P<port>[0-9]{1,5}))?$"
)


def _hostname_only(value: str | None) -> str:
    """去掉端口，只留主机名；兼容 ``[::1]:8099`` 与裸 IPv6。

    只用于**配置项与对端地址**（`settings.host` / `request.remote`），
    不可用于解析请求 Host 头（外部可控，必须走 `_is_loopback_host_header`）。
    """
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        return raw[1:].split("]", 1)[0]
    if raw.count(":") == 1:  # host:port（裸 IPv6 会多于一个冒号）
        return raw.split(":", 1)[0]
    return raw


def _is_loopback_host_header(raw: str) -> bool:
    """Host 头是否**严格**是本机回环地址。

    * 允许：``127.0.0.1``、``127.0.0.1:8099``、``localhost[:port]``、``[::1][:port]``；
    * 拒绝：空/缺 Host、首尾空白、userinfo（``127.0.0.1:80@evil.com``）、
      多冒号（裸 IPv6 无方括号）、非法字符、端口非 1~65535。
    """
    if not raw or raw != raw.strip():
        return False
    match = _HOST_HEADER_RE.fullmatch(raw)
    if match is None:
        return False
    port = match.group("port")
    if port is not None and not 1 <= int(port) <= 65535:
        return False
    if match.group("v6") is not None:
        return match.group("v6").lower() == "::1"
    return match.group("name").lower() in {"127.0.0.1", "localhost"}


def _host_header(request: web.Request) -> str:
    """只读请求头里的 Host，**不回退**到 socket 地址。

    aiohttp 的 ``request.host`` 在缺少 Host 头时会回退到本地 socket 地址
    （HTTP/1.0 场景），在 Caddy 反代后就是 127.0.0.1，会被误判为本机预览。
    """
    return str(request.headers.get("Host") or "")


def _dev_preview_allowed(settings: Settings, request: web.Request) -> bool:
    """免登录预览：三个条件同时成立才生效。

    1. ``BI_DEV_NO_AUTH`` 与 ``BI_DEV_SAMPLE_DATA`` 都已显式打开（生产两个都不许出现）；
    2. 对端地址是本机回环；
    3. **请求自带 Host 头且严格是本机** —— 这条才是真正的安全边界。

    生产 ``company-bi-gateway`` 只监听 127.0.0.1 且由 Caddy 反代，``request.remote``
    与 ``settings.host`` 在生产拓扑下**恒为 127.0.0.1**，单看它们等于没有校验；
    而公网访问经 Caddy 转发时 Host 是 ``bi.example.com``，据此拒绝。
    没有 Host 头（HTTP/1.0）也直接拒绝：不能依赖 ``request.host`` 的 socket 回退。
    绑定地址只作兜底，不作为安全依据。
    """
    if not (settings.dev_no_auth and settings.dev_sample_data):
        return False
    if _hostname_only(settings.host) not in LOOPBACK_HOSTNAMES:
        # 兜底（validate() 已在启动时拦），不作为安全依据。
        return False
    if _hostname_only(request.remote) not in LOOPBACK_REMOTES:
        return False
    return _is_loopback_host_header(_host_header(request))


def _dev_banner(settings: Settings) -> str:
    if not settings.dev_no_auth:
        return ""
    suffix = " · 示例数据（非生产）" if settings.dev_sample_data else ""
    return views.dev_banner(f"本地预览模式：免登录{suffix}，仅 127.0.0.1 可访问")


def _now() -> datetime:
    return datetime.now(SHANGHAI)


def _safe_next(value: str | None, default: str) -> str:
    if value and value.startswith("/") and not value.startswith("//"):
        return value
    return default


def _email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].lower() if "@" in email else ""


def _allowed(settings: Settings, user: FeishuUser) -> bool:
    if not settings.allowed_open_ids and not settings.allowed_email_domains:
        return True
    return (
        user.open_id.lower() in settings.allowed_open_ids
        or _email_domain(user.email) in settings.allowed_email_domains
    )


def _metabase_redirect(settings: Settings, user: FeishuUser, target: str) -> str:
    if settings.metabase_sso_mode == "login-page":
        return f"{settings.metabase_url}{target}"
    if not user.email:
        raise web.HTTPForbidden(
            text="飞书账号没有可用邮箱，无法创建 Metabase 个人账号"
        )
    token = create_jwt(
        {
            "email": user.email,
            "first_name": user.name or user.email.split("@", 1)[0],
            "last_name": "",
        },
        settings.metabase_jwt_secret,
    )
    query = urlencode({"token": "true", "jwt": token, "return_to": target})
    return f"{settings.metabase_url}/auth/sso?{query}"


def _html(title: str, body: str, *, status: int = 200) -> web.Response:
    return web.Response(
        text=f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)}</title>
<style>
:root{{--navy:#0b1830;--navy2:#132846;--blue:#2868f0;--ink:#162033;--muted:#748096;--line:#e7ebf2;--bg:#f4f7fb}}
*{{box-sizing:border-box}} html,body{{min-height:100%;width:100%}} body{{margin:0;background:var(--bg);color:var(--ink);font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif}}
.wrap{{width:100%;max-width:none;min-height:100vh;margin:0;padding:0 34px 28px}}
.navbar{{height:68px;margin:0 -34px;padding:0 34px;display:flex;align-items:center;justify-content:space-between;background:var(--navy);color:#fff}}
.brand{{display:flex;align-items:center;gap:12px;font-size:18px;font-weight:700;letter-spacing:.3px}}
.brand-mark{{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;background:linear-gradient(135deg,#4b8cff,#2bd6c4);box-shadow:0 6px 18px #0004}}
.nav-actions{{display:flex;align-items:center;gap:10px}} .nav-actions a{{color:#dce8ff;text-decoration:none;padding:8px 12px;border-radius:8px}}
.nav-actions a:hover{{background:#ffffff18;color:#fff}}
.hero{{margin:26px 0 22px;padding:30px 32px;border-radius:18px;color:#fff;background:linear-gradient(120deg,var(--navy2),#1d4f91 62%,#2678cd);box-shadow:0 14px 36px #234b7d25;position:relative;overflow:hidden}}
.hero:after{{content:"";position:absolute;width:280px;height:280px;border:55px solid #ffffff0c;border-radius:50%;right:-75px;top:-105px}}
.eyebrow{{font-size:12px;letter-spacing:2px;text-transform:uppercase;color:#a9c9f5;font-weight:700}}
.hero h1{{font-size:30px;line-height:1.2;margin:9px 0 8px}} .hero p{{margin:0;color:#d7e6fa;font-size:15px}}
.section-head{{display:flex;align-items:end;justify-content:space-between;margin:26px 2px 14px}}
.section-head h2{{font-size:19px;margin:0}} .section-head span{{color:var(--muted);font-size:13px}}
.card{{background:#fff;border:1px solid var(--line);border-radius:15px;padding:22px;margin:12px 0;box-shadow:0 5px 18px #243b5a0a}}
.stats{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin:20px 0}}
.stat{{background:#fff;border:1px solid var(--line);border-radius:14px;padding:17px 19px}} .stat b{{display:block;font-size:24px;margin-top:4px}} .stat span{{color:var(--muted);font-size:12px}}
.badge{{display:inline-block;border-radius:999px;padding:3px 9px;font-size:12px;font-weight:600}}
.badge-active{{background:#e9f8f2;color:#0b8b61}} .badge-pending{{background:#fff4dc;color:#a56800}} .badge-disabled{{background:#fbecec;color:#b43a3a}} .badge-admin{{background:#eaf1ff;color:#2868f0;margin-left:5px}}
.toolbar{{display:flex;align-items:center;justify-content:space-between;gap:14px;margin-bottom:14px}} .search{{width:280px}}
.admin-card{{padding:0;overflow:hidden}} .admin-card .card-heading{{padding:20px 22px;border-bottom:1px solid var(--line)}} .admin-card .card-heading h2{{margin:0 0 3px;font-size:18px}}
.permission-form{{display:grid;gap:8px}} .permission-actions{{display:flex;justify-content:space-between;align-items:center;gap:10px}}
.form-grid{{display:grid;grid-template-columns:1.2fr 1.4fr .7fr 1.5fr auto;gap:10px;align-items:end}} .field label{{display:block;color:#657086;font-size:12px;margin-bottom:5px}} .field input,.field select{{width:100%}}
.empty{{text-align:center;padding:58px 24px}} .empty-icon{{width:62px;height:62px;margin:0 auto 15px;border-radius:18px;display:grid;place-items:center;background:#eef4ff;color:#2868f0;font-size:27px}}
.viewer{{width:calc(100% + 68px);height:100vh;margin:0 -34px;display:flex;flex-direction:column;overflow:hidden;background:#eef3f9}}
.viewer .navbar{{height:64px;min-height:64px;margin:0;padding:0 28px;box-shadow:0 6px 24px #07132924;z-index:3}}
.viewer-brand-copy{{display:flex;align-items:center;gap:10px;min-width:0}}
.viewer-title{{max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:16px;font-weight:700}}
.viewer-status{{display:inline-flex;align-items:center;gap:6px;color:#b9c9e2;font-size:12px;font-weight:500}}
.viewer-status:before{{content:"";width:7px;height:7px;border-radius:50%;background:#31d39a;box-shadow:0 0 0 4px #31d39a1d}}
.viewer-subbar{{min-height:44px;padding:9px 28px;display:flex;align-items:center;justify-content:space-between;gap:18px;background:#fff;border-bottom:1px solid var(--line);color:#657086;font-size:12px;z-index:2}}
.viewer-tip{{display:flex;align-items:center;gap:7px;white-space:nowrap;color:#49617f}} .viewer-tip:before{{content:"i";width:18px;height:18px;border-radius:50%;display:grid;place-items:center;background:color-mix(in srgb,var(--dashboard-accent,#2d6fef) 12%,white);color:var(--dashboard-accent,#2d6fef);font-weight:800}}
.viewer-frame{{position:relative;flex:1;min-height:0;padding:12px 14px 14px}}
.viewer-frame iframe{{width:100%;height:100%;border:1px solid #e2e8f0;border-radius:14px;background:#fff;box-shadow:0 10px 30px #1c385b10}}
.viewer-loading{{position:absolute;inset:12px 14px 14px;z-index:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;border-radius:14px;background:#f8fafe;color:#718096;transition:opacity .2s ease}}
.viewer-loading.is-hidden{{opacity:0;pointer-events:none}} .spinner{{width:34px;height:34px;border:3px solid #dbe6f5;border-top-color:var(--blue);border-radius:50%;animation:spin .8s linear infinite}}
@keyframes spin{{to{{transform:rotate(360deg)}}}}
.nav-control{{padding:8px 11px;border:1px solid #ffffff22;background:#ffffff0d;color:#dce8ff;box-shadow:none;font-size:13px}}
.nav-control:hover{{background:#ffffff1d;color:#fff}} .nav-control.primary{{background:var(--dashboard-accent,#2d6fef);border-color:var(--dashboard-accent,#2d6fef);color:#fff}}
.viewer .brand-mark{{background:linear-gradient(135deg,var(--dashboard-accent,#4b8cff),#2bd6c4)}}
.viewer:fullscreen{{width:100%;height:100vh;margin:0;background:#eef3f9}}
.grid{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}}
.dashboard-card{{position:relative;overflow:hidden;background:#fff;border:1px solid var(--line);border-radius:16px;padding:25px 21px 21px;min-height:190px;display:flex;flex-direction:column;box-shadow:0 5px 18px #243b5a0a;transition:.2s ease}}
.dashboard-card:before{{content:"";position:absolute;inset:0 0 auto;height:4px;background:var(--accent,#2f6fed)}}
.dashboard-card:hover{{transform:translateY(-3px);box-shadow:0 13px 32px #243b5a16;border-color:#cdd9eb}}
.card-top{{display:flex;align-items:center;justify-content:space-between}}
.icon{{width:44px;height:44px;border-radius:13px;display:grid;place-items:center;font-size:21px;background:color-mix(in srgb,var(--accent,#2f6fed) 11%,white);color:var(--accent,#2f6fed)}}
.tag{{font-size:11px;color:var(--accent,#52709d);background:color-mix(in srgb,var(--accent,#2f6fed) 8%,white);border-radius:999px;padding:4px 9px}}
.dashboard-card h3{{font-size:18px;margin:17px 0 7px}} .dashboard-card p{{color:var(--muted);margin:0 0 20px;min-height:42px}}
.card-footer{{margin-top:auto;display:flex;align-items:center;justify-content:space-between}}
.dashboard-card .btn{{background:var(--accent,#2f6fed);box-shadow:0 5px 12px color-mix(in srgb,var(--accent,#2f6fed) 28%,transparent)}}
.fresh{{font-size:12px;color:#8b96a8}} .fresh:before{{content:"";display:inline-block;width:7px;height:7px;border-radius:50%;background:#20b486;margin-right:6px}}
a.btn,button{{display:inline-flex;align-items:center;gap:6px;background:var(--blue);color:#fff;border:0;border-radius:9px;padding:9px 15px;text-decoration:none;cursor:pointer;font-weight:600;box-shadow:0 5px 12px #2868f028}}
a.btn:hover,button:hover{{background:#1f58d5}} .muted{{color:var(--muted)}} .pending{{border-left:4px solid #f5a623}} .ok{{border-left:4px solid #20b486}}
table{{width:100%;border-collapse:collapse;background:#fff}} th{{background:#f7f9fc;color:#596579}} th,td{{padding:12px;border-bottom:1px solid #edf0f4;text-align:left;vertical-align:top}}
select,input{{padding:8px 10px;border:1px solid #cfd6e1;border-radius:7px;max-width:100%;background:#fff}}
select[multiple]{{min-height:82px}}
.roles label{{display:inline-block;margin:7px 10px 8px 0}} iframe{{display:block;border:0}}
@media(max-width:900px){{.grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}.stats{{grid-template-columns:repeat(2,1fr)}}.form-grid{{grid-template-columns:1fr 1fr}}.wrap{{padding:0 18px 30px}}.navbar{{margin:0 -18px;padding:0 18px}}.viewer{{width:calc(100% + 36px);margin:0 -18px}}.viewer .navbar{{margin:0;padding:0 18px}}}}
@media(max-width:600px){{.grid{{grid-template-columns:1fr}}.hero{{padding:24px}}.hero h1{{font-size:24px}}.nav-actions .admin-text{{display:none}}.viewer-status,.viewer-subbar>span:first-child{{display:none}}.viewer-subbar{{justify-content:center;padding:8px 14px}}.viewer .navbar{{padding:0 12px}}.viewer-title{{max-width:120px}}.nav-control{{padding:7px 9px}}.viewer-frame{{padding:8px}}.viewer-loading{{inset:8px}}}}
</style></head><body><div class="wrap">{body}</div></body></html>""",
        content_type="text/html",
        status=status,
    )


@web.middleware
async def error_pages(
    request: web.Request,
    handler: object,
) -> web.StreamResponse:
    try:
        return await handler(request)  # type: ignore[operator]
    except web.HTTPException as error:
        if error.status < 400 or request.path == "/healthz":
            raise
        labels = {
            400: ("请求无法处理", "请返回上一页重试"),
            401: ("身份验证失败", "请从飞书工作台重新进入应用"),
            403: ("暂无访问权限", "如需查看，请联系BI门户管理员"),
            404: ("页面不存在", "该页面可能已经移动或被删除"),
            503: ("服务暂未就绪", "管理员正在完成系统配置，请稍后再试"),
        }
        title, hint = labels.get(
            error.status, ("暂时无法访问", "请稍后重试")
        )
        return _html(
            title,
            f"""<nav class="navbar"><div class="brand"><span class="brand-mark">BI</span>
<span>公司数据中心</span></div></nav><div class="card empty" style="margin-top:40px">
<div class="empty-icon">!</div><h1>{escape(title)}</h1>
<p class="muted">{escape(error.text or hint)}</p>
<a class="btn" href="/feishu/portal">返回门户</a></div>""",
            status=error.status,
        )


def _session(request: web.Request) -> dict[str, object]:
    settings: Settings = request.app["settings"]
    if _dev_preview_allowed(settings, request):
        return {"open_id": DEV_USER["open_id"], "user": dict(DEV_USER)}
    token = request.cookies.get(SESSION_COOKIE, "")
    if not token:
        raise web.HTTPFound("/feishu/login")
    try:
        session = verify_payload(token, settings.session_secret)
    except ValueError as error:
        raise web.HTTPFound("/feishu/login") from error
    user = get_user(str(session.get("open_id") or ""))
    if not user or user["status"] == "disabled":
        raise web.HTTPForbidden(text="你的BI访问权限已停用，请联系管理员")
    return {**session, "user": user}


def _csrf(request: web.Request, session: dict[str, object]) -> None:
    if request.headers.get("Content-Type", "").startswith(
        "application/x-www-form-urlencoded"
    ):
        return
    raise web.HTTPBadRequest(text="不支持的请求类型")


async def _load_warehouse(
    settings: Settings, filters: Filters
) -> tuple[dict[str, list[dict[str, object]]], list[str]]:
    """取数统一入口：示例数据 → 未启用 → 真实只读连接（线程池里跑，不阻塞事件循环）。"""
    if settings.dev_sample_data:
        return load_purchase(filters, sample=True)
    if not settings.warehouse_enabled:
        return {}, ["数仓只读连接未启用（BI_WAREHOUSE_ENABLED=0）"]
    return await asyncio.to_thread(load_purchase, filters)


def _dev_dashboards() -> list[dict[str, object]]:
    """本地预览不查权限库，直接按域注册表放开已上线看板。"""
    return [
        {
            "dashboard_code": domain.code,
            "title": domain.title,
            "description": domain.description,
        }
        for domain in DOMAINS
        if domain.online
    ]


def _nav_allowed(
    settings: Settings, request: web.Request, user: Mapping[str, object], verified: str
) -> set[str]:
    """自建页面导航里可以点亮的看板集合（只放**已确认有权限**的域）。

    ``nav()`` 拿到 ``None`` 会把所有已上线域渲染成可点链接，所以自建页面必须显式传集合，
    否则第二个域上线后，未授权用户也能在采购页导航里看到并点进去。
    当前只有一个域上线，直接点亮刚校验过的这一个；多域上线后改为读用户全部已授权看板
    （与 ``portal`` 同源），避免每次渲染都多打一次权限库。
    """
    if _dev_preview_allowed(settings, request):
        return {str(item["dashboard_code"]) for item in _dev_dashboards()}
    online = {domain.code for domain in DOMAINS if domain.online and domain.entry}
    if len(online) > 1:
        return {str(item["dashboard_code"]) for item in list_user_dashboards(str(user["open_id"]))}
    return {verified}


def _nav_extra(user: Mapping[str, object]) -> str:
    parts = []
    if user.get("is_admin"):
        parts.append('<a href="/feishu/admin">权限管理</a>')
        parts.append('<a href="/feishu/backend">BI后台</a>')
    return "".join(parts)


async def portal(request: web.Request) -> web.Response:
    session = _session(request)
    user = session["user"]
    assert isinstance(user, dict)
    settings: Settings = request.app["settings"]
    now = _now()
    banner = _dev_banner(settings)
    if _dev_preview_allowed(settings, request):
        dashboards = _dev_dashboards()
    else:
        dashboards = list_user_dashboards(str(user["open_id"]))

    if user["status"] == "pending":
        message = """<div class="empty-icon">⌛</div>
<h2>账号已识别，等待管理员授权</h2>
<p class="muted">你已经通过飞书身份验证。管理员分配权限后，重新打开本应用即可查看看板。</p>"""
        return _page(
            views.render_cockpit(
                user=user,
                cockpit=None,
                errors=[],
                dashboards=[],
                now=now,
                banner=banner,
                message=message,
                extra_nav=_nav_extra(user),
            )
        )

    allowed = {str(item["dashboard_code"]) for item in dashboards}
    cockpit = None
    errors: list[str] = []
    if PURCHASE_DASHBOARD_CODE in allowed:
        data, errors = await _load_warehouse(settings, Filters(days=30))
        cockpit = build_cockpit(data, today_shanghai())

    return _page(
        views.render_cockpit(
            user=user,
            cockpit=cockpit,
            errors=errors,
            dashboards=dashboards,
            now=now,
            banner=banner,
            allowed=allowed,
            extra_nav=_nav_extra(user),
        )
    )


async def purchase_fulfillment(request: web.Request) -> web.Response:
    session = _session(request)
    user = session["user"]
    assert isinstance(user, dict)
    if user["status"] != "active":
        raise web.HTTPForbidden(text="账号尚未启用，请联系BI管理员")
    settings: Settings = request.app["settings"]
    dev = _dev_preview_allowed(settings, request)
    if not dev and not get_allowed_dashboard(
        str(user["open_id"]), PURCHASE_DASHBOARD_CODE
    ):
        raise web.HTTPForbidden(text="你没有采购履约看板的访问权限，请联系BI管理员")

    filters = Filters.from_query(dict(request.query))
    data, errors = await _load_warehouse(settings, filters)
    dashboard = build_purchase_dashboard(data, filters, today_shanghai())
    return _page(
        views.render_purchase(
            user=user,
            dashboard=dashboard,
            errors=errors,
            now=_now(),
            banner=_dev_banner(settings),
            extra_nav=_nav_extra(user),
            allowed=_nav_allowed(settings, request, user, PURCHASE_DASHBOARD_CODE),
        )
    )


def _page(html: str, *, status: int = 200) -> web.Response:
    return web.Response(
        text=html,
        status=status,
        content_type="text/html",
        charset="utf-8",
    )


async def admin(request: web.Request) -> web.Response:
    session = _session(request)
    current = session["user"]
    assert isinstance(current, dict)
    if not current["is_admin"]:
        raise web.HTTPForbidden(text="仅BI门户管理员可访问")
    users, roles = admin_snapshot()
    active_count = sum(user["status"] == "active" for user in users)
    pending_count = sum(user["status"] == "pending" for user in users)
    disabled_count = sum(user["status"] == "disabled" for user in users)
    role_options = "".join(
        f'<option value="{escape(str(role["role_code"]))}">{escape(str(role["role_name"]))}</option>'
        for role in roles
    )
    rows = []
    for user in users:
        checkboxes = "".join(
            f"""<label><input type="checkbox" name="role" value="{escape(str(role['role_code']))}"
            {'checked' if role['role_code'] in user['roles'] else ''}>
            {escape(str(role['role_name']))}</label>"""
            for role in roles
        )
        disabled = "disabled" if user["is_admin"] else ""
        status_label = {
            "active": '<span class="badge badge-active">已启用</span>',
            "pending": '<span class="badge badge-pending">待分配</span>',
            "disabled": '<span class="badge badge-disabled">已停用</span>',
        }.get(str(user["status"]), escape(str(user["status"])))
        rows.append(
            f"""<tr class="user-row"><td><strong>{escape(str(user['name']))}</strong><br>
<span class="muted">{escape(str(user['email']) or '飞书账号')}</span></td>
<td>{status_label}{'<span class="badge badge-admin">管理员</span>' if user['is_admin'] else ''}</td>
<td><form method="post" action="/feishu/admin/users/{escape(str(user['open_id']))}">
<div class="permission-form">
<select name="status" {disabled}>
<option value="pending" {'selected' if user['status']=='pending' else ''}>待分配</option>
<option value="active" {'selected' if user['status']=='active' else ''}>启用</option>
<option value="disabled" {'selected' if user['status']=='disabled' else ''}>停用</option>
</select><div class="roles">{checkboxes}</div>
<input type="hidden" name="csrf" value="{escape(str(session['csrf']))}">
<div class="permission-actions"><span class="muted">权限修改将记录审计日志</span>
<button {disabled}>保存权限</button></div></div></form></td></tr>"""
        )
    return _html(
        "BI权限管理",
        f"""<nav class="navbar"><div class="brand"><span class="brand-mark">BI</span>
<span>权限与内容管理</span></div><div class="nav-actions">
<a href="/feishu/portal">返回门户</a><a href="/feishu/logout">退出</a></div></nav>
<section class="hero"><div class="eyebrow">Access Control</div>
<h1>BI权限管理</h1><p>管理员工准入、岗位角色和可见看板，所有变更均保留审计记录。</p></section>
<div class="stats"><div class="stat"><span>已登记员工</span><b>{len(users)}</b></div>
<div class="stat"><span>已启用</span><b>{active_count}</b></div>
<div class="stat"><span>待分配</span><b>{pending_count}</b></div>
<div class="stat"><span>已停用</span><b>{disabled_count}</b></div></div>
<div class="card admin-card"><div class="card-heading toolbar"><div><h2>员工权限</h2>
<span class="muted">员工首次打开飞书应用后自动出现在这里</span></div>
<input class="search" id="user-search" placeholder="搜索员工姓名" oninput="filterUsers(this.value)"></div>
<table><tr><th style="width:20%">员工</th><th style="width:14%">状态</th><th>角色权限</th></tr>
{''.join(rows)}</table></div>
<div class="card admin-card"><div class="card-heading"><h2>登记Metabase看板</h2>
<span class="muted">看板必须先在Metabase启用访客嵌入并发布</span></div>
<form class="form-grid" style="padding:20px 22px" method="post" action="/feishu/admin/dashboards">
<div class="field"><label>看板代码</label><input name="dashboard_code" placeholder="sales-overview" required></div>
<div class="field"><label>看板名称</label><input name="title" placeholder="销量分析" required></div>
<div class="field"><label>Metabase ID</label><input name="metabase_dashboard_id" type="number" min="1" required></div>
<div class="field"><label>可见角色（可多选）</label><select name="role" multiple>{role_options}</select></div>
<input type="hidden" name="csrf" value="{escape(str(session['csrf']))}">
<button>保存看板</button></form></div>
<script>function filterUsers(q){{q=q.trim().toLowerCase();document.querySelectorAll('.user-row').forEach(r=>r.style.display=r.innerText.toLowerCase().includes(q)?'':'none')}}</script>""",
    )


async def admin_update_user(request: web.Request) -> web.StreamResponse:
    session = _session(request)
    current = session["user"]
    assert isinstance(current, dict)
    if not current["is_admin"]:
        raise web.HTTPForbidden(text="仅BI门户管理员可操作")
    data = await request.post()
    if not secrets.compare_digest(str(data.get("csrf", "")), str(session["csrf"])):
        raise web.HTTPForbidden(text="CSRF校验失败")
    target_open_id = request.match_info["open_id"]
    requested_roles = tuple(str(value) for value in data.getall("role", []))
    requested_status = str(data.get("status", "pending"))
    should_have_backend = (
        requested_status == "active" and "analyst" in requested_roles
    )
    try:
        if should_have_backend:
            provision_analyst(target_open_id)
        update_user_access(
            actor_open_id=str(current["open_id"]),
            target_open_id=target_open_id,
            status=requested_status,
            roles=requested_roles,
        )
        if not should_have_backend:
            deactivate_analyst(target_open_id)
    except MetabaseProvisionError as error:
        raise web.HTTPServiceUnavailable(text=str(error)) from error
    raise web.HTTPFound("/feishu/admin")


async def backend(request: web.Request) -> web.StreamResponse:
    session = _session(request)
    user = session["user"]
    assert isinstance(user, dict)
    has_analyst_role = user_has_role(str(user["open_id"]), "analyst")
    if user["status"] != "active" or not (
        user["is_admin"] or has_analyst_role
    ):
        raise web.HTTPForbidden(text="管理员尚未授予你BI后台编辑权限")
    settings: Settings = request.app["settings"]
    # 飞书门户管理员和 Metabase 超级管理员是两套独立权限。
    # 门户管理员同时拥有 analyst 角色时，应与其他分析员一样换取
    # 个人 Metabase 会话，不自动获得 Metabase 超级管理员权限。
    # 未分配 analyst 的门户管理员则保留密码登录入口，用于紧急管理。
    if not has_analyst_role:
        raise web.HTTPFound(settings.metabase_url)
    mapped_id = user.get("metabase_user_id")
    existing_session = request.cookies.get("metabase.SESSION", "")
    if mapped_id and metabase_session_user_id(existing_session) == int(mapped_id):
        raise web.HTTPFound(settings.metabase_url)
    try:
        session_id = create_backend_session(str(user["open_id"]))
    except MetabaseProvisionError as error:
        raise web.HTTPServiceUnavailable(text=str(error)) from error
    response = web.HTTPFound(settings.metabase_url)
    response.set_cookie(
        "metabase.SESSION",
        session_id,
        max_age=12 * 60 * 60,
        httponly=True,
        secure=True,
        samesite="Lax",
        path="/",
    )
    raise response


async def admin_upsert_dashboard(request: web.Request) -> web.StreamResponse:
    session = _session(request)
    current = session["user"]
    assert isinstance(current, dict)
    if not current["is_admin"]:
        raise web.HTTPForbidden(text="仅BI门户管理员可操作")
    data = await request.post()
    if not secrets.compare_digest(str(data.get("csrf", "")), str(session["csrf"])):
        raise web.HTTPForbidden(text="CSRF校验失败")
    upsert_dashboard(
        actor_open_id=str(current["open_id"]),
        dashboard_code=str(data.get("dashboard_code", "")).strip(),
        title=str(data.get("title", "")).strip(),
        metabase_dashboard_id=int(data.get("metabase_dashboard_id", 0)),
        roles=tuple(str(value) for value in data.getall("role", [])),
    )
    raise web.HTTPFound("/feishu/admin")


async def dashboard(request: web.Request) -> web.Response:
    code = request.match_info["dashboard_code"]
    if code == PURCHASE_DASHBOARD_CODE:
        # 自建看板，不经 Metabase 嵌入；走 /feishu 前缀由 Caddy 转发。
        raise web.HTTPFound(f"/feishu{PURCHASE_DASHBOARD_PATH}")
    session = _session(request)
    user = session["user"]
    assert isinstance(user, dict)
    if user["status"] != "active":
        raise web.HTTPForbidden(text="账号尚未启用")
    settings: Settings = request.app["settings"]
    if not settings.embedding_secret:
        raise web.HTTPServiceUnavailable(text="Metabase安全嵌入尚未配置")
    item = get_allowed_dashboard(str(user["open_id"]), code)
    if not item:
        raise web.HTTPForbidden(text="你没有该看板权限")
    token = create_jwt(
        {
            "resource": {"dashboard": item["metabase_dashboard_id"]},
            "params": item["locked_params"],
        },
        settings.embedding_secret,
        expires_in=600,
    )
    source = (
        f"{settings.metabase_url}/embed/dashboard/{token}"
        "#bordered=false&titled=true&refresh=300&background=false"
    )
    description = escape(
        str(item.get("description") or "使用顶部筛选器定位数据范围")
    )
    accents = {
        "management-overview": "#2F6FED",
        "catalog-listing": "#0F9F8F",
        "sales-analysis": "#6C5CE7",
        "logistics-fulfillment": "#E88922",
        "sync-health": "#15836D",
    }
    accent = accents.get(str(item["dashboard_code"]), "#2F6FED")
    return _html(
        str(item["title"]),
        f"""<div class="viewer" id="dashboard-viewer" style="--dashboard-accent:{accent}"><nav class="navbar">
<div class="brand"><span class="brand-mark">BI</span><div class="viewer-brand-copy">
<span class="viewer-title">{escape(str(item['title']))}</span>
<span class="viewer-status">数据自动刷新</span></div></div>
<div class="nav-actions"><button class="nav-control" type="button" onclick="reloadDashboard()">刷新</button>
<button class="nav-control primary" id="fullscreen-button" type="button" onclick="toggleFullscreen()">全屏</button>
<a href="/feishu/portal">全部看板</a>
{'<a href="/feishu/admin">权限管理</a>' if user['is_admin'] else ''}</div></nav>
<div class="viewer-subbar"><span>{description}</span>
<span class="viewer-tip">选择筛选条件后点击“应用”更新看板</span></div>
<div class="viewer-frame"><div class="viewer-loading" id="viewer-loading">
<span class="spinner"></span><span id="loading-copy">正在加载看板…</span></div>
<iframe id="dashboard-frame" title="{escape(str(item['title']))}"
src="{escape(source)}" onload="dashboardReady()" allowfullscreen></iframe></div></div>
<script>
let loadingTimer=setTimeout(()=>{{
  document.getElementById('loading-copy').textContent='数据量较大，仍在加载…';
}},8000);
function dashboardReady(){{
  clearTimeout(loadingTimer);
  document.getElementById('viewer-loading').classList.add('is-hidden');
}}
function reloadDashboard(){{window.location.reload()}}
async function toggleFullscreen(){{
  const viewer=document.getElementById('dashboard-viewer');
  if(!document.fullscreenElement){{await viewer.requestFullscreen()}}
  else{{await document.exitFullscreen()}}
}}
document.addEventListener('fullscreenchange',()=>{{
  document.getElementById('fullscreen-button').textContent=
    document.fullscreenElement?'退出全屏':'全屏';
}});
</script>""",
    )


async def logout(request: web.Request) -> web.StreamResponse:
    response = web.HTTPFound("/feishu/login")
    response.del_cookie(SESSION_COOKIE, path="/feishu")
    response.del_cookie("metabase.SESSION", path="/")
    response.del_cookie("metabase.DEVICE", path="/")
    response.del_cookie("metabase.TIMEOUT", path="/")
    raise response


async def health(request: web.Request) -> web.Response:
    settings: Settings = request.app["settings"]
    return web.json_response(
        {
            "status": "ok",
            "oauth_ready": settings.oauth_ready,
            "sso_mode": settings.metabase_sso_mode,
        }
    )


async def login(request: web.Request) -> web.StreamResponse:
    settings: Settings = request.app["settings"]
    if not settings.oauth_ready:
        raise web.HTTPServiceUnavailable(
            text="飞书 BI 应用尚未完成配置，请联系管理员。"
        )
    target = _safe_next(
        request.query.get("next"), settings.default_dashboard
    )
    nonce = secrets.token_urlsafe(24)
    state = sign_payload(
        {"nonce": nonce, "next": target},
        settings.session_secret,
        expires_in=300,
    )
    query = urlencode(
        {
            "client_id": settings.app_id,
            "redirect_uri": settings.redirect_uri,
            "response_type": "code",
            "state": state,
        }
    )
    raise web.HTTPFound(f"{AUTHORIZE_URL}?{query}")


async def callback(request: web.Request) -> web.StreamResponse:
    settings: Settings = request.app["settings"]
    code = request.query.get("code", "")
    state = request.query.get("state", "")
    if not code or not state:
        raise web.HTTPBadRequest(text="OAuth回调缺少 code 或 state")
    try:
        state_payload = verify_payload(state, settings.session_secret)
        target = _safe_next(
            str(state_payload.get("next") or ""),
            settings.default_dashboard,
        )
        timeout = ClientTimeout(total=15)
        async with ClientSession(timeout=timeout) as session:
            access_token = await exchange_code(
                session,
                app_id=settings.app_id,
                app_secret=settings.app_secret,
                code=code,
                redirect_uri=settings.redirect_uri,
            )
            user = await get_user_info(session, access_token)
    except (ValueError, FeishuOAuthError) as error:
        LOG.warning("飞书OAuth失败: %s", error)
        raise web.HTTPUnauthorized(text=str(error)) from error
    if not _allowed(settings, user):
        LOG.warning("拒绝未授权飞书用户: open_id=%s", user.open_id)
        raise web.HTTPForbidden(text="你的飞书账号暂未开通 BI 权限")
    record = upsert_user(
        user,
        is_admin=user.open_id.lower() in settings.admin_open_ids,
    )
    LOG.info(
        "飞书用户通过BI入口: open_id=%s email=%s mode=%s",
        user.open_id,
        user.email or "-",
        settings.metabase_sso_mode,
    )
    if settings.metabase_sso_mode == "jwt":
        raise web.HTTPFound(_metabase_redirect(settings, user, target))
    session_token = sign_payload(
        {
            "open_id": user.open_id,
            "csrf": secrets.token_urlsafe(24),
        },
        settings.session_secret,
        expires_in=12 * 60 * 60,
    )
    destination = "/feishu/portal"
    if (
        record["status"] == "active"
        and not record["is_admin"]
        and user_has_role(user.open_id, "analyst")
    ):
        destination = "/feishu/backend"
    response = web.HTTPFound(destination)
    response.set_cookie(
        SESSION_COOKIE,
        session_token,
        max_age=12 * 60 * 60,
        httponly=True,
        secure=True,
        samesite="Lax",
        path="/feishu",
    )
    raise response


def create_app(settings: Settings | None = None) -> web.Application:
    app = web.Application(middlewares=[error_pages])
    app["settings"] = settings or Settings.from_env()
    app.router.add_get("/healthz", health)
    app.router.add_get("/login", login)
    app.router.add_get("/oauth/callback", callback)
    app.router.add_get("/portal", portal)
    app.router.add_get("/admin", admin)
    app.router.add_post("/admin/users/{open_id}", admin_update_user)
    app.router.add_post("/admin/dashboards", admin_upsert_dashboard)
    # 自建看板的静态路径必须注册在 /dashboard/{dashboard_code} 之前，否则会被通配路由吃掉。
    app.router.add_get(PURCHASE_DASHBOARD_PATH, purchase_fulfillment)
    app.router.add_get("/dashboard/{dashboard_code}", dashboard)
    app.router.add_get("/backend", backend)
    app.router.add_get("/logout", logout)
    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = Settings.from_env()
    # 默认 access log 会把 OAuth callback 的一次性 code/state 写入 journald。
    # 业务审计仅记录已验证后的 open_id/email，不记录任何令牌或授权码。
    web.run_app(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        access_log=None,
    )


if __name__ == "__main__":
    main()
