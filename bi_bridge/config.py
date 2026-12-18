from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")


def _csv(name: str) -> frozenset[str]:
    return frozenset(
        value.strip().lower()
        for value in os.getenv(name, "").split(",")
        if value.strip()
    )


def _flag(name: str, *, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    app_id: str
    app_secret: str
    redirect_uri: str
    session_secret: str
    metabase_url: str
    metabase_sso_mode: str
    metabase_jwt_secret: str
    default_dashboard: str
    allowed_open_ids: frozenset[str]
    allowed_email_domains: frozenset[str]
    admin_open_ids: frozenset[str]
    embedding_secret: str
    host: str
    port: int
    # 自建看板的数仓只读连接开关（生产默认开）。单测直接构造 Settings 时默认关，
    # 避免测试环境意外连到生产库。
    warehouse_enabled: bool = False
    # 仅本机开发：免登录预览 + 示例数据。生产环境变量里不得出现。
    # 两个开关必须成对出现：免登录只允许配示例数据，示例数据也只允许配免登录，
    # 避免「生产误开免登录」或「生产误用假数据」中的任何一个单点事故。
    dev_no_auth: bool = False
    dev_sample_data: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        settings = cls(
            app_id=os.getenv("FEISHU_BI_APP_ID", "").strip(),
            app_secret=os.getenv("FEISHU_BI_APP_SECRET", "").strip(),
            redirect_uri=os.getenv(
                "FEISHU_BI_REDIRECT_URI",
                "https://bi.example.com/feishu/oauth/callback",
            ).strip(),
            session_secret=os.getenv("FEISHU_BI_SESSION_SECRET", "").strip(),
            metabase_url=os.getenv(
                "METABASE_URL", "https://bi.example.com"
            ).rstrip("/"),
            metabase_sso_mode=os.getenv(
                "METABASE_SSO_MODE", "login-page"
            ).strip().lower(),
            metabase_jwt_secret=os.getenv(
                "METABASE_JWT_SHARED_SECRET", ""
            ).strip(),
            default_dashboard=os.getenv(
                "FEISHU_BI_DEFAULT_DASHBOARD", "/"
            ).strip(),
            allowed_open_ids=_csv("FEISHU_BI_ALLOWED_OPEN_IDS"),
            allowed_email_domains=_csv("FEISHU_BI_ALLOWED_EMAIL_DOMAINS"),
            admin_open_ids=_csv("FEISHU_BI_ADMIN_OPEN_IDS"),
            embedding_secret=os.getenv(
                "METABASE_EMBEDDING_SECRET_KEY", ""
            ).strip(),
            host=os.getenv("FEISHU_BI_HOST", "127.0.0.1"),
            port=int(os.getenv("FEISHU_BI_PORT", "8010")),
            warehouse_enabled=_flag("BI_WAREHOUSE_ENABLED", default=True),
            dev_no_auth=_flag("BI_DEV_NO_AUTH", default=False),
            dev_sample_data=_flag("BI_DEV_SAMPLE_DATA", default=False),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.metabase_sso_mode not in {"login-page", "jwt"}:
            raise ValueError("METABASE_SSO_MODE 必须是 login-page 或 jwt")
        if self.metabase_sso_mode == "jwt" and not self.metabase_jwt_secret:
            raise ValueError("JWT SSO 模式缺少 METABASE_JWT_SHARED_SECRET")
        if self.redirect_uri and urlparse(self.redirect_uri).scheme != "https":
            raise ValueError("生产 FEISHU_BI_REDIRECT_URI 必须使用 HTTPS")
        if self.default_dashboard and not self.default_dashboard.startswith("/"):
            raise ValueError("FEISHU_BI_DEFAULT_DASHBOARD 必须是站内绝对路径")
        # 开发开关：两个开关必须双向成对。
        # 注意这里校验的「绑定地址」只是一层兜底，**不是**安全边界：生产 Caddy 反代到
        # 127.0.0.1，绑定地址与 request.remote 在生产拓扑下天然成立。真正的判据在
        # app._dev_preview_allowed 里（请求 Host 头必须是本机），改这里不改变那层判定。
        if self.dev_no_auth != self.dev_sample_data:
            raise ValueError(
                "BI_DEV_NO_AUTH 与 BI_DEV_SAMPLE_DATA 必须同时开启或同时关闭"
            )
        if self.dev_no_auth and self.host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("BI_DEV_NO_AUTH 只允许绑定 127.0.0.1")

    @property
    def oauth_ready(self) -> bool:
        return bool(self.app_id and self.app_secret and self.session_secret)
