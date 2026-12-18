#!/usr/bin/env python3
"""用领星 ERP 账号密码登录，自动导出广告系统会话文件。

流程：erp.lingxing.com/login（账号密码，页面自己加密）→ 跳转广告系统授权 →
ads.lingxing.com → 取 Cookie + X-CSRF-TOKEN → 校验接口 → 写会话文件（600）。

凭证来源（优先级从高到低）：
  1. 环境变量 LINGXING_ERP_USERNAME / LINGXING_ERP_PASSWORD
  2. --credentials-file（默认 ~/.config/lingxing-login.json，权限必须 600）
  3. 交互终端隐藏输入
  4. macOS 原生对话框（Claude Code 的 `!` 不是 TTY 时使用）

脚本不会打印账号、密码、Cookie 或 CSRF；会话文件写好后可直接给
sync-feishu-aba-search-terms 使用。
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lingxing_ads_web import (  # noqa: E402
    AbaAuthError,
    AbaSession,
    fetch_page,
    latest_completed_week,
    week_label,
)
from save_lingxing_ads_session import (  # noqa: E402
    DEFAULT_COMPANY_ID,
    DEFAULT_PATH as DEFAULT_SESSION_PATH,
    DEFAULT_PROFILE_ID,
    write_session_file,
)
import lingxing_erp_auth as erp_auth  # noqa: E402
import lingxing_mfa_relay as mfa_relay  # noqa: E402

DEFAULT_CREDENTIALS_PATH = Path.home() / ".config" / "lingxing-login.json"
DEFAULT_PROFILE_DIR = Path.home() / ".cache" / "lingxing-playwright"
ERP_LOGIN_URL = "https://erp.lingxing.com/login"
ERP_HOME_URL = "https://erp.lingxing.com/erp/home"
ERP_AUTH_WAIT_SECONDS = 10.0
ERP_HANDOFF_URL = (
    "https://erp.lingxing.com/erp/adverAuthLogin?adver_url="
    + quote("http://ads.lingxing.com/erp/login", safe="")
)
ADS_RESTART_URL = "https://ads.lingxing.com/restartLogin"
ADS_HOME_URL = "https://ads.lingxing.com/home"
ABA_URL = "https://ads.lingxing.com/ad_report/new_aba/search_term/list"
LOGIN_MARKERS = ("账号或密码", "用户名或密码", "密码错误", "账号不存在")


def _location(url: str) -> str:
    """只输出主机和路径，避免把 query 里的 token 打到日志里。"""
    parsed = urlparse(url)
    return f"{parsed.netloc}{parsed.path or '/'}"


def _read_credentials_file(path: Path) -> dict[str, str] | None:
    if not path.exists():
        return None
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        raise SystemExit(
            f"凭证文件权限过宽({oct(mode)})，请先执行: chmod 600 {path}"
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SystemExit(f"凭证文件不是合法 JSON: {path} ({type(error).__name__})")
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    if not username or not password:
        raise SystemExit(f"凭证文件缺少 username / password: {path}")
    return {
        "username": username,
        "password": password,
        "company_id": str(payload.get("company_id") or DEFAULT_COMPANY_ID),
        "profile_id": str(payload.get("profile_id") or DEFAULT_PROFILE_ID),
    }


def _osascript_dialog(prompt: str, *, hidden: bool) -> str:
    """macOS 原生输入框；密码不出现在命令行和终端输出里。"""
    options = 'default answer "" with title "领星自动登录"'
    if hidden:
        options += " with hidden answer"
    script = (
        "display dialog "
        + json.dumps(prompt, ensure_ascii=False)
        + " "
        + options
        + ' buttons {"取消", "确定"} default button "确定"'
    )
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit("已取消登录（或系统未允许自动化弹窗）")
    output = result.stdout.strip()
    prefix = "text returned:"
    index = output.find(prefix)
    if index < 0:
        raise SystemExit("系统对话框没有返回输入内容")
    return output[index + len(prefix):].strip()


def load_credentials(
    path: Path,
    *,
    allow_dialog: bool,
) -> dict[str, str]:
    env_user = os.getenv("LINGXING_ERP_USERNAME", "").strip()
    env_password = os.getenv("LINGXING_ERP_PASSWORD", "")
    if env_user and env_password:
        return {
            "username": env_user,
            "password": env_password,
            "company_id": os.getenv("LINGXING_COMPANY_ID") or DEFAULT_COMPANY_ID,
            "profile_id": os.getenv("LINGXING_PROFILE_ID") or DEFAULT_PROFILE_ID,
        }
    from_file = _read_credentials_file(path)
    if from_file:
        return from_file
    if sys.stdin.isatty():
        username = input("领星 ERP 账号（手机号/用户名/邮箱）: ").strip()
        password = getpass.getpass("领星 ERP 密码: ")
        if not username or not password:
            raise SystemExit("账号或密码为空")
        return {
            "username": username,
            "password": password,
            "company_id": DEFAULT_COMPANY_ID,
            "profile_id": DEFAULT_PROFILE_ID,
        }
    if allow_dialog and sys.platform == "darwin":
        print("请在系统弹窗里输入领星 ERP 账号和密码（不会显示在对话里）。")
        username = _osascript_dialog("领星 ERP 账号（手机号/用户名/邮箱）", hidden=False)
        password = _osascript_dialog("领星 ERP 密码", hidden=True)
        if not username or not password:
            raise SystemExit("账号或密码为空")
        return {
            "username": username,
            "password": password,
            "company_id": DEFAULT_COMPANY_ID,
            "profile_id": DEFAULT_PROFILE_ID,
        }
    raise SystemExit(
        "没有可用凭证：请设置 LINGXING_ERP_USERNAME / LINGXING_ERP_PASSWORD，"
        f"或创建 600 权限的 {path}，或在系统“终端”App 里运行本脚本"
    )


def _visible_captcha(page: Any) -> bool:
    try:
        return bool(
            page.evaluate(
                """() => [...document.querySelectorAll('iframe')]
                  .some(f => (f.src || '').includes('tcaptcha'))"""
            )
        )
    except Exception:  # noqa: BLE001 - 页面跳转瞬间 evaluate 可能失败
        return False


def _dialog_text(page: Any) -> str:
    try:
        return page.evaluate(
            """() => [...document.querySelectorAll('.el-dialog, .el-message')]
              .map(e => (e.innerText || '').trim())
              .filter(Boolean)
              .join(' | ')"""
        )
    except Exception:  # noqa: BLE001
        return ""


def _accept_terms(page: Any) -> bool:
    """勾选登录页的“阅读并同意”复选框。

    2026-11-23 定位：不勾选时点“登录”无任何反应，页面停在 /login，最终
    报成“滑块未完成或页面未跳转”（误导）。勾选后才会跳到 /bindMobile 两步验证页。
    兼容两种实现：点“阅读并同意”文字（Element UI 的 label），失败时直接置 checked。
    """
    try:
        checkbox = page.locator("input[name=agreeTerm]")
        if not checkbox.count():
            return False
        if checkbox.first.is_checked():
            return True
    except Exception:  # noqa: BLE001
        pass
    for attempt in ("text", "js"):
        try:
            if attempt == "text":
                page.get_by_text("阅读并同意", exact=False).first.click(timeout=5000)
            else:
                page.evaluate(
                    """() => { const el = document.querySelector('input[name=agreeTerm]');
                                if (!el) return false;
                                el.checked = true;
                                el.dispatchEvent(new Event('change', {bubbles: true}));
                                return true; }"""
                )
            if page.locator("input[name=agreeTerm]").first.is_checked():
                print("已勾选“阅读并同意”条款")
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _is_logged_in(context: Any, page: Any) -> bool:
    """登录成功后 ERP 会同时写入 isLogin 和 authToken 两个 cookie。"""
    try:
        if "erp.lingxing.com" not in page.url:
            return False
        path = urlparse(page.url).path.rstrip("/")
        if path.endswith("/login") or path.endswith("/oauth2login"):
            return False
        cookies = {item["name"]: item["value"] for item in context.cookies()}
        return cookies.get("isLogin") in ("true", "1") and bool(
            cookies.get("authToken") or cookies.get("auth-token")
        )
    except Exception:  # noqa: BLE001
        return False


def _capture_csrf(page: Any, context: Any) -> str:
    captured: dict[str, str] = {}

    def on_request(request: Any) -> None:
        if "ads.lingxing.com" not in request.url:
            return
        headers = request.headers
        token = headers.get("x-csrf-token") or headers.get("X-CSRF-TOKEN")
        if token:
            captured["csrf"] = token

    # 广告系统可能在 ERP 点击后开新标签页；给所有页面都挂上监听
    seen_pages: set[int] = set()
    for candidate in context.pages:
        seen_pages.add(id(candidate))
        candidate.on("request", on_request)
    if id(page) not in seen_pages:
        page.on("request", on_request)
    for cookie in context.cookies(["https://ads.lingxing.com"]):
        if "csrf" in cookie["name"].lower() or "xsrf" in cookie["name"].lower():
            captured.setdefault("csrf", cookie["value"])
    # ABA 页在广告系统里是 SPA 内跳转，未必再发带 X-CSRF-TOKEN 的请求；
    # 广告首页的仪表盘 XHR 一定带该头，所以按 ABA → 首页 → ABA 的顺序尝试。
    for index, target in enumerate((ABA_URL, ADS_HOME_URL, ABA_URL)):
        if index:
            print(f"尚未捕获 CSRF，改走 {_location(target)} 重试……")
        try:
            page.goto(target, wait_until="domcontentloaded", timeout=60000)
        except Exception:  # noqa: BLE001 - 页面结构变化不应阻止提取
            pass
        deadline = time.time() + 15
        while time.time() < deadline and "csrf" not in captured:
            try:
                page.wait_for_timeout(500)
            except Exception:  # noqa: BLE001
                time.sleep(0.5)
        if "csrf" in captured:
            break
    if "csrf" in captured:
        return captured["csrf"]
    try:
        meta = page.evaluate(
            """() => {
              const node = document.querySelector(
                'meta[name*=csrf i], meta[id*=csrf i], input[name*=csrf i]'
              );
              return node ? (node.content || node.value || '') : '';
            }"""
        )
    except Exception:  # noqa: BLE001
        meta = ""
    if meta:
        return meta
    try:
        global_token = page.evaluate(
            """() => {
              for (const key of Object.keys(window)) {
                if (/csrf/i.test(key) && typeof window[key] === 'string' && window[key]) {
                  return window[key];
                }
              }
              return '';
            }"""
        )
    except Exception:  # noqa: BLE001
        global_token = ""
    if global_token:
        return global_token
    try:
        storage = page.evaluate(
            """() => {
              const out = {};
              for (const area of [localStorage, sessionStorage]) {
                for (let i = 0; i < area.length; i += 1) {
                  const key = area.key(i);
                  out[key] = area.getItem(key);
                }
              }
              return out;
            }"""
        )
    except Exception:  # noqa: BLE001
        storage = {}
    for key, value in (storage or {}).items():
        if "csrf" in str(key).lower() and isinstance(value, str) and value:
            return value
    raise SystemExit(
        "登录成功但没拿到 X-CSRF-TOKEN（广告系统页面可能改版）；"
        "请用 save_lingxing_ads_session.py 手动导入请求头"
    )


def _ads_ready(url: str) -> bool:
    return (
        "ads.lingxing.com" in url
        and "restartLogin" not in url
        and "/erp/login" not in url
    )


def _wait_for_ads(context: Any, page: Any, timeout: float) -> Any:
    """等待页面（或新标签页）落到广告系统首页。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for candidate in context.pages:
            if _ads_ready(candidate.url):
                return candidate
        try:
            page.wait_for_timeout(1000)
        except Exception:  # noqa: BLE001
            time.sleep(1)
    return None


def _goto_ads(context: Any, page: Any, timeout: float) -> Any:
    for target in (ERP_HANDOFF_URL, ADS_RESTART_URL):
        print(f"尝试进入广告系统: {_location(target)}")
        try:
            page.goto(target, wait_until="domcontentloaded", timeout=60000)
        except Exception:  # noqa: BLE001 - 继续尝试下一种入口
            continue
        found = _wait_for_ads(context, page, timeout=min(timeout, 30))
        if found is not None:
            return found
        print(f"未跳转，当前页面: {_location(page.url)}")
    # 兜底：在广告域写入 erpHost，让 restartLogin 自己跳回 ERP 授权
    print("尝试通过 restartLogin 跳回 ERP 授权……")
    try:
        page.goto(ADS_RESTART_URL, wait_until="domcontentloaded", timeout=60000)
        page.evaluate(
            """() => {
              localStorage.setItem('erpHost', 'https://erp.lingxing.com');
              localStorage.setItem('erpHostTime', String(Date.now()));
            }"""
        )
        page.reload(wait_until="domcontentloaded")
        found = _wait_for_ads(context, page, timeout=min(timeout, 30))
        if found is not None:
            return found
    except Exception:  # noqa: BLE001
        pass
    # 最后兜底：在 ERP 首页找广告入口
    try:
        page.goto(
            "https://erp.lingxing.com/erp/home",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        page.wait_for_timeout(3000)
        links = page.eval_on_selector_all(
            "a",
            """els => els.map(e => e.href)
                 .filter(h => h.includes('ads.lingxing.com'))""",
        )
        for link in links[:3]:
            print(f"从 ERP 菜单进入广告系统: {_location(link)}")
            page.goto(link, wait_until="domcontentloaded", timeout=60000)
            found = _wait_for_ads(context, page, timeout=min(timeout, 30))
            if found is not None:
                return found
    except Exception:  # noqa: BLE001
        pass
    return _wait_for_ads(context, page, timeout=timeout)


def _erp_auth_token_from_request(request: Any) -> tuple[str, str] | None:
    """从真实 ERP/gw 请求头捕获 auth-token（返回 (token, host)）。

    只认 `erp.lingxing.com` / `gw.lingxingerp.com` 的请求头，不从 Cookie 猜测。
    """
    try:
        parsed = urlparse(str(request.url))
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host not in erp_auth.ERP_AUTH_HOSTS:
        return None
    try:
        headers = request.headers
    except Exception:  # noqa: BLE001
        return None
    token = erp_auth.extract_token_from_headers(headers)
    if not token:
        return None
    return token, host


def _install_erp_auth_capture(context: Any, captured: dict[str, str]) -> None:
    """给 context/现有页面/新开页面挂请求监听，首次捕获到即停。"""

    def on_request(request: Any) -> None:
        if captured.get("auth_token"):
            return
        found = _erp_auth_token_from_request(request)
        if not found:
            return
        token, host = found
        captured["auth_token"] = token
        captured["source"] = "request_header"
        captured["request_host"] = host
        captured["captured_at"] = datetime.now().astimezone().isoformat(timespec="seconds")

    context.on("request", on_request)
    for candidate in context.pages:
        candidate.on("request", on_request)
    context.on("page", lambda new_page: new_page.on("request", on_request))


def _wait_for_erp_auth_token(
    captured: dict[str, str], page: Any, timeout: float
) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline and not captured.get("auth_token"):
        try:
            page.wait_for_timeout(250)
        except Exception:  # noqa: BLE001
            time.sleep(0.25)


def _ensure_erp_auth_token(
    context: Any,
    page: Any,
    captured: dict[str, str],
    timeout: float = ERP_AUTH_WAIT_SECONDS,
) -> None:
    """ERP 登录成功后确保已捕获 auth-token；必要时打开 ERP 首页触发 /api/ 请求。"""
    if captured.get("auth_token"):
        return
    _wait_for_erp_auth_token(captured, page, min(timeout, 4.0))
    if captured.get("auth_token"):
        return
    probe_page = None
    try:
        probe_page = context.new_page()
        probe_page.goto(ERP_HOME_URL, wait_until="domcontentloaded", timeout=60000)
        _wait_for_erp_auth_token(captured, probe_page, timeout)
    except Exception as error:  # noqa: BLE001
        print(f"读取 ERP 页面时出错（不影响广告会话刷新）: {type(error).__name__}")
    finally:
        if probe_page is not None:
            try:
                probe_page.close()
            except Exception:  # noqa: BLE001
                pass


def _login_with_playwright(args: argparse.Namespace, credentials: dict[str, str]) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright  # 延迟导入，--help 不依赖

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            str(args.profile_dir),
            headless=args.headless,
            locale="zh-CN",
            viewport={"width": 1280, "height": 900},
        )
        page = context.pages[0] if context.pages else context.new_page()
        captured_erp: dict[str, str] = {}
        _install_erp_auth_capture(context, captured_erp)
        page.goto(ERP_LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
        # 已登录的浏览器配置会从 /login 跳到 ERP 首页，给跳转留时间
        page.wait_for_timeout(3000)
        already_logged_in = _is_logged_in(context, page)
        if already_logged_in:
            print("检测到 ERP 已登录（浏览器配置仍有效），跳过账号密码输入")
        elif args.manual:
            print("请在浏览器窗口里登录领星 ERP（账号密码直接输在网页里，不经过对话）。")
        elif args.sms_relay_file:
            # 短信接力：脚本自己填账号密码并点登录，MFA 验证码由人工接力
            page.wait_for_selector("input[name=account]", timeout=60000)
            _accept_terms(page)
            page.fill("input[name=account]", credentials["username"])
            page.fill("input[name=pwd]", credentials["password"])
            page.click("button.loginBtn")
            print("已提交登录，等待短信接力（验证码发到绑定手机）……")
        else:
            page.wait_for_selector("input[name=account]", timeout=60000)
            _accept_terms(page)
            page.fill("input[name=account]", credentials["username"])
            page.fill("input[name=pwd]", credentials["password"])
            page.click("button.loginBtn")
            print("已提交登录，等待结果……（如出现滑块/验证码，请在浏览器窗口里完成）")
        deadline = time.time() + args.timeout
        captcha_notice = False
        company_notice = False
        mfa_relayed = False
        error_notice = ""
        logged_in = _is_logged_in(context, page)
        last_location = ""
        while time.time() < deadline:
            location = _location(page.url)
            if location and location != last_location:
                print(f"当前页面: {location}")
                last_location = location
            if args.sms_relay_file and not mfa_relayed and mfa_relay.is_mfa_page(page.url):
                try:
                    mfa_relay.relay_login(
                        page,
                        args.sms_relay_file,
                        wait_seconds=max(deadline - time.time(), 30.0),
                        on_event=print,
                    )
                except TimeoutError as error:
                    raise SystemExit(
                        f"{error}；请重跑并在收到短信后尽快把验证码写入 {args.sms_relay_file}"
                    ) from error
                mfa_relayed = True
                continue
            if _is_logged_in(context, page):
                logged_in = True
                break
            if not captcha_notice and _visible_captcha(page):
                print("检测到滑块验证码，请在浏览器窗口完成验证（最长等待 "
                      f"{int(args.timeout)} 秒）。")
                captcha_notice = True
            text = _dialog_text(page)
            if text and any(marker in text for marker in LOGIN_MARKERS):
                error_notice = text[:200]
                break
            if text and ("验证码" in text and "登录" in text and not captcha_notice):
                print("登录要求二次验证，请在浏览器窗口完成。")
            if text and "选择" in text and "公司" in text and not company_notice:
                print("如需选择公司/店铺，请在浏览器窗口里完成。")
                company_notice = True
            try:
                page.wait_for_timeout(1000)
            except Exception:  # noqa: BLE001
                time.sleep(1)
        if not logged_in:
            context.close()
            if error_notice:
                raise SystemExit(f"领星登录失败：{error_notice}")
            if mfa_relayed:
                raise SystemExit(
                    "短信验证码已提交但登录未成功：验证码错误或已过期；"
                    "请重跑并使用新收到的验证码"
                )
            if args.sms_relay_file:
                raise SystemExit(
                    "领星登录超时：未进入短信两步验证页（账号密码可能已变更，"
                    "或被滑块/风控拦截）"
                )
            raise SystemExit("领星登录超时：滑块未完成或页面未跳转")

        _ensure_erp_auth_token(context, page, captured_erp)
        if captured_erp.get("auth_token"):
            print(
                "已捕获 ERP auth-token 请求头"
                f"（host={captured_erp.get('request_host', '')}；不打印内容）"
            )
        else:
            print("未捕获到 ERP auth-token 请求头（不影响广告会话刷新；自动配对 token 不更新）")

        if args.manual:
            print(
                "ERP 登录成功。请在当前 Chromium 窗口里从 ERP 点击进入“广告”模块，"
                f"脚本会自动检测（最长等待 {int(args.timeout)} 秒）……"
            )
            ads_page = _wait_for_ads(context, page, timeout=args.timeout)
        else:
            print("ERP 登录成功，正在进入广告系统……")
            ads_page = _goto_ads(context, page, timeout=min(args.timeout, 60))
            if ads_page is None:
                print(
                    "没有自动进入广告系统，请在浏览器窗口里手动打开“广告”模块"
                    f"（最长等待 {int(args.timeout)} 秒）……"
                )
                ads_page = _wait_for_ads(context, page, timeout=args.timeout)
        if ads_page is None:
            context.close()
            raise SystemExit("ERP 已登录，但没能进入广告系统；请在浏览器里手动打开广告模块后重试")

        csrf = _capture_csrf(ads_page, context)
        cookies = context.cookies(["https://ads.lingxing.com"])
        if not cookies:
            context.close()
            raise SystemExit("广告系统没有下发 Cookie，登录态异常")
        cookie_header = "; ".join(f"{item['name']}={item['value']}" for item in cookies)
        company_id = next(
            (item["value"] for item in cookies if item["name"] == "company_id"),
            credentials["company_id"],
        )
        result: dict[str, Any] = {
            "cookie": cookie_header,
            "csrf_token": csrf,
            "company_id": company_id or DEFAULT_COMPANY_ID,
            "profile_id": credentials["profile_id"],
        }
        if captured_erp.get("auth_token"):
            result["erp_auth"] = {
                "auth_token": captured_erp["auth_token"],
                "source": captured_erp.get("source") or "request_header",
                "request_host": captured_erp.get("request_host", ""),
                "captured_at": captured_erp.get("captured_at", ""),
            }
        context.close()
        return result


def _validate(session_payload: dict[str, Any], accurate: int) -> None:
    session = AbaSession(
        cookie=session_payload["cookie"],
        csrf_token=session_payload["csrf_token"],
        company_id=session_payload["company_id"],
        profile_id=session_payload["profile_id"],
    )
    week = latest_completed_week(date.today())
    rows, total = fetch_page(
        session, "bathing suit", week[0], week[1], accurate=accurate, page=1, page_size=5
    )
    print(
        f"接口校验通过：{week_label(*week)} 的 bathing suit 共 {total or len(rows)} 条"
        f"（档位 {accurate}）"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="领星 ERP 自动登录并导出广告会话")
    parser.add_argument("--credentials-file", type=Path, default=DEFAULT_CREDENTIALS_PATH)
    parser.add_argument("--path", type=Path, default=DEFAULT_SESSION_PATH)
    parser.add_argument("--profile-dir", type=Path, default=DEFAULT_PROFILE_DIR)
    parser.add_argument("--headless", action="store_true", help="不显示浏览器（有验证码时会失败）")
    parser.add_argument(
        "--manual",
        action="store_true",
        help="不读凭证，打开浏览器由你在页面里登录（最安全，适合本机首次使用）",
    )
    parser.add_argument("--timeout", type=float, default=300.0, help="等待登录/验证码的秒数")
    parser.add_argument(
        "--sms-relay-file",
        type=Path,
        default=None,
        help="短信接力文件：登录遇两步验证时自动发短信，人工把收到的 6 位"
        "验证码写入该文件即完成登录（发到服务器的用"
        " `ssh root@<ecs> \"echo <验证码> > <该文件>\"`）",
    )
    parser.add_argument("--accurate", type=int, default=3)
    parser.add_argument(
        "--erp-token-path",
        type=Path,
        default=erp_auth.DEFAULT_TOKEN_PATH,
        help=(
            "ERP auth-token 侧车文件（600 权限，供 Listing 自动配对刷新链路推送）；"
            f"默认 {erp_auth.DEFAULT_TOKEN_PATH}"
        ),
    )
    parser.add_argument("--skip-validate", action="store_true")
    args = parser.parse_args()
    if args.manual and args.headless:
        print("--manual 需要显示浏览器窗口，不能和 --headless 一起用", file=sys.stderr)
        return 2
    if args.sms_relay_file and args.manual:
        print("--sms-relay-file 需要自动填账号密码，不能和 --manual 一起用", file=sys.stderr)
        return 2

    if args.manual:
        credentials = {
            "username": "",
            "password": "",
            "company_id": DEFAULT_COMPANY_ID,
            "profile_id": DEFAULT_PROFILE_ID,
        }
    else:
        credentials = load_credentials(args.credentials_file, allow_dialog=True)
    payload = _login_with_playwright(args, credentials)
    erp_auth_payload = payload.pop("erp_auth", None)
    if not args.skip_validate:
        try:
            _validate(payload, args.accurate)
        except AbaAuthError as error:
            raise SystemExit(f"登录后接口校验失败：{error}")
        except RuntimeError as error:
            raise SystemExit(f"登录后接口校验失败：{error}")
    path = write_session_file(args.path, payload)
    print(f"会话已写入 {path}（权限 600）。请勿提交或外发该文件。")
    if isinstance(erp_auth_payload, dict) and erp_auth_payload.get("auth_token"):
        try:
            erp_path = erp_auth.write_token_file(
                args.erp_token_path, erp_auth_payload
            )
        except (erp_auth.TokenFormatError, OSError) as error:
            print(f"ERP auth-token 侧车写入失败：{error}（不影响广告会话）", file=sys.stderr)
        else:
            print(
                f"ERP auth-token 已写入 {erp_path}（权限 600，来源="
                f"{erp_auth_payload.get('source', 'request_header')}）。请勿提交或外发该文件。"
            )
    else:
        removed = erp_auth.clear_token_file(args.erp_token_path)
        print(
            "未捕获到 ERP auth-token 请求头：自动配对 token 不会更新"
            + ("（已清理旧侧车文件）" if removed else "")
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
