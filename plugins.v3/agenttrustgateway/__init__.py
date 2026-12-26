"""微信直连网关版插件。

维护可使用 MoviePilot 智能体的「授信用户」名单：
管理员（is_superuser）默认具备权限，普通用户只有加入名单后才视为授信用户。

另提供小程序主动推送：通过微信订阅消息（一次性订阅）向已绑定微信的用户推送
「订阅成功 / 开始下载 / 入库完成」三类通知。
"""

import html
import ipaddress
import json
import os
import re
import secrets
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Body, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.plugins import _PluginBase
from app.schemas.token import TokenPayload
from app.sdk.logging import logger
from app.sdk.security import verify_token

try:
    from . import selfservice as _selfservice
except Exception:  # noqa: BLE001
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    import selfservice as _selfservice  # type: ignore

# 站点刷新后台任务状态
_SITE_JOB_LOCK = threading.Lock()
_SITE_JOB: Dict[str, Any] = {"running": False, "done": False, "items": [], "started": 0.0}
# 保号现场查询任务状态
_KEEP_JOB_LOCK = threading.Lock()
_KEEP_JOB: Dict[str, Any] = {"running": False, "done": False, "items": [], "started": 0.0}


def cron_from_schedule(date_text: str, time_text: str) -> Tuple[str, str]:
    """把用户选择的日期/时间转换为 cron 表达式。返回 (cron, 错误信息)。"""
    time_text = str(time_text or "").strip() or "08:00"
    m = re.match(r"^(\d{1,2}):(\d{2})$", time_text)
    if not m:
        return "", "执行时间格式应为 HH:MM"
    hour = int(m.group(1))
    minute = int(m.group(2))
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        return "", "执行时间超出范围"
    date_text = str(date_text or "").strip()
    if date_text:
        try:
            dt = datetime.strptime(date_text, "%Y-%m-%d")
        except ValueError:
            return "", "执行日期格式应为 YYYY-MM-DD"
        return f"{minute} {hour} {dt.day} {dt.month} *", ""
    return f"{minute} {hour} * * *", ""


class AgentTrustGateway(_PluginBase):
    """微信直连网关版：在微信直连标准版基础上增加阿里云 ESA 自动配置与免费 SSL 证书。"""

    # 插件名称
    plugin_name = "微信直连网关版"
    # 插件描述
    plugin_desc = "直连网关版：在微信直连标准版（授信/通知/微信推送/站点/插件/系统管理）基础上，增加阿里云 ESA 自动配置、CNAME/回源维护与免费 SSL 证书自动申请/续签，并支持定时自动站点签到与时间设置。"
    # 插件图标
    plugin_icon = "agenttrust.png"
    # 插件版本
    plugin_version = "1.6.0"
    # 插件标签
    plugin_label = "工具,微信,网关"
    # 插件作者
    plugin_author = "chendouzi"
    # 作者主页
    author_url = "https://github.com/chendouzi111"
    # 插件配置项ID前缀
    plugin_config_prefix = "agenttrustgateway_"
    # 加载顺序
    plugin_order = 102
    # 可使用的用户级别
    auth_level = 1

    # 是否启用
    _enabled = False
    # 授信用户名列表
    _trusted: List[str] = []
    # 定时自动站点签到
    _auto_signin_enabled = False
    _auto_signin_date = ""
    _auto_signin_time = "08:00"
    _auto_signin_cron = ""
    # 小程序推送配置
    _wx_appid: str = ""
    _wx_secret: str = ""
    _wx_tpl: str = ""
    _wx_state: str = "trial"
    _wx_token: str = ""
    _wx_token_exp: float = 0.0
    _esa_enabled = False
    _aliyun_ak: str = ""
    _aliyun_sk: str = ""
    _ddns_domain: str = ""
    _origin_domain: str = ""
    _origin_port: int = 3000
    _ipv6_file: str = "/config/relay-allinone-host-ipv6.txt"
    _ssl_auto_enabled = True
    _ssl_renew_days = 30
    _cert_dir: str = "/config/agenttrust-gateway/certs"
    _cert_lock = threading.RLock()
    _page_nonce: str = ""
    # 用户相关的通知主题：订阅添加、订阅达成、下载开始
    _NOTIFICATION_TOPICS = (
        "subscribe.added.notification",
        "subscribe.complete.notification",
        "download.added.notification",
    )
    # 微信推送关注的 outbox 主题
    _PUSH_TOPICS = (
        "subscribe.added.notification",
        "download.added.notification",
        "transfer.completed",
    )
    # 插件数据键
    _DATA_BINDINGS = "wx_bindings"
    _DATA_QUOTA = "wx_quota"
    _DATA_CURSOR = "wx_cursor"
    _DATA_TRANSFER_BUFFER = "wx_transfer_buffer"
    _WX_TRANSFER_DELAY = 180
    # 微信接口地址
    _WX_API = "https://api.weixin.qq.com"

    def init_plugin(self, config: Optional[dict] = None) -> None:
        """
        根据插件配置初始化运行状态。

        :param config: 插件配置字典
        """
        self.stop_service()
        self._enabled = False
        self._trusted = []
        self._auto_signin_enabled = False
        self._auto_signin_date = ""
        self._auto_signin_time = "08:00"
        self._auto_signin_cron = ""
        self._wx_appid = ""
        self._wx_secret = ""
        self._wx_tpl = ""
        self._wx_state = "trial"
        self._esa_enabled = False
        self._aliyun_ak = ""
        self._aliyun_sk = ""
        self._ddns_domain = ""
        self._origin_domain = ""
        self._origin_port = 3000
        self._ipv6_file = "/config/relay-allinone-host-ipv6.txt"
        self._ssl_auto_enabled = True
        self._ssl_renew_days = 30
        self._cert_dir = "/config/agenttrust-gateway/certs"
        self._page_nonce = ""
        if not config:
            return
        self._enabled = bool(config.get("enabled"))
        raw = config.get("trusted_users") or []
        if isinstance(raw, str):
            raw = [raw]
        self._trusted = [str(item).strip() for item in raw if str(item).strip()]
        self._wx_appid = str(config.get("wechat_appid") or "").strip()
        self._wx_secret = str(config.get("wechat_appsecret") or "").strip()
        self._wx_tpl = str(config.get("wechat_template_id") or "").strip()
        state = str(config.get("wechat_state") or "trial").strip()
        self._wx_state = state if state in ("developer", "trial", "formal") else "trial"
        self._auto_signin_enabled = bool(config.get("auto_signin_enabled"))
        self._auto_signin_date = str(config.get("auto_signin_date") or "").strip()
        self._auto_signin_time = str(config.get("auto_signin_time") or "08:00").strip() or "08:00"
        self._auto_signin_cron = ""
        if self._auto_signin_enabled:
            cron, err = cron_from_schedule(self._auto_signin_date, self._auto_signin_time)
            if err:
                logger.warning(f"微信直连网关版：自动签到时间配置无效：{err}")
            else:
                self._auto_signin_cron = cron
        esa_enabled = config.get("esa_enabled", False)
        if isinstance(esa_enabled, str):
            esa_enabled = esa_enabled.strip().lower() not in ("0", "false", "off", "no", "")
        self._esa_enabled = bool(esa_enabled)
        self._aliyun_ak = str(config.get("aliyun_access_key_id") or "").strip()
        self._aliyun_sk = str(config.get("aliyun_access_key_secret") or "").strip()
        # 表单只填一个「网关访问域名」；实际 AAAA 回源子域名自动派生
        gateway_domain = str(config.get("gateway_domain") or config.get("origin_domain") or config.get("ddns_domain") or "").strip().lower().strip(".")
        self._origin_domain = gateway_domain
        self._ddns_domain = self._derive_ddns_domain(gateway_domain)
        try:
            self._origin_port = int(config.get("origin_port") or 3000)
        except (TypeError, ValueError):
            self._origin_port = 3000
        self._ipv6_file = str(config.get("ipv6_file") or "/config/relay-allinone-host-ipv6.txt").strip()
        ssl_auto = config.get("ssl_auto_enabled", True)
        if isinstance(ssl_auto, str):
            ssl_auto = ssl_auto.strip().lower() not in ("0", "false", "off", "no", "")
        self._ssl_auto_enabled = bool(ssl_auto)
        try:
            self._ssl_renew_days = max(1, min(90, int(config.get("ssl_renew_days") or 30)))
        except (TypeError, ValueError):
            self._ssl_renew_days = 30
        self._cert_dir = str(config.get("cert_dir") or "/config/agenttrust-gateway/certs").strip() or "/config/agenttrust-gateway/certs"
        logger.info(
            f"微信直连网关版：{'已启用' if self._enabled else '未启用'}，授信用户：{self._trusted}，"
            f"微信推送：{'已配置' if (self._wx_appid and self._wx_secret and self._wx_tpl) else '未配置'}"
        )
        if self._enabled and self._esa_enabled:
            # 保存/启用 ESA 后立即在后台探测一次 IPv6，不用等下一个 60 秒定时周期
            try:
                threading.Thread(target=self.esa_sync_tick, name="agenttrustgateway-ipv6-kick", daemon=True).start()
            except Exception:  # noqa: BLE001
                pass

    def get_state(self) -> bool:
        """获取插件启用状态。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件远程命令列表（本插件不提供命令）。"""
        return []

    def _get_api_base(self) -> List[Dict[str, Any]]:
        """返回插件基础 API 列表。"""
        return [
            {
                "path": "/trusted",
                "endpoint": self.api_trusted,
                "methods": ["GET"],
                "auth": "apikey",
                "summary": "查询授信用户名单",
            },
            {
                "path": "/check",
                "endpoint": self.api_check,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "校验当前登录用户是否可使用智能体",
            },
            {
                "path": "/notifications",
                "endpoint": self.api_notifications,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询当前登录用户的最近通知",
            },
            {
                "path": "/wx/bind",
                "endpoint": self.api_wx_bind,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "绑定当前用户的微信 openid（wx.login code 换取）",
            },
            {
                "path": "/wx/quota",
                "endpoint": self.api_wx_quota,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "上报微信订阅消息授权次数",
            },
            {
                "path": "/wx/status",
                "endpoint": self.api_wx_status,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询微信绑定与剩余推送次数",
            },
            {
                "path": "/site/status",
                "endpoint": self.api_site_status,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "站点状态与用户数据（仅管理员）",
            },
            {
                "path": "/site/signin/start",
                "endpoint": self.api_site_signin_start,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "开始站点签到（仅管理员）",
            },
            {
                "path": "/site/signin/result",
                "endpoint": self.api_site_signin_result,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询站点签到结果（仅管理员）",
            },
            {
                "path": "/site/refresh/start",
                "endpoint": self.api_site_refresh_start,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "开始站点刷新（连接测试 + 用户数据，仅管理员）",
            },
            {
                "path": "/site/refresh/result",
                "endpoint": self.api_site_refresh_result,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询站点刷新结果（仅管理员）",
            },
            {
                "path": "/site/keep/start",
                "endpoint": self.api_site_keep_start,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "开始保号现场查询：刷新站点用户数据并计算缺口（仅管理员）",
            },
            {
                "path": "/site/keep/result",
                "endpoint": self.api_site_keep_result,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询保号现场查询结果（仅管理员）",
            },
            {
                "path": "/admin/plugins",
                "endpoint": self.api_admin_plugins,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "已安装插件列表（仅管理员）",
            },
            {
                "path": "/admin/plugin/toggle",
                "endpoint": self.api_admin_plugin_toggle,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "启用/停用插件（仅管理员）",
            },
            {
                "path": "/admin/plugin/reload",
                "endpoint": self.api_admin_plugin_reload,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "重载插件（仅管理员）",
            },
            {
                "path": "/admin/system",
                "endpoint": self.api_admin_system,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "系统状态摘要（仅管理员）",
            },
            {
                "path": "/net/check",
                "endpoint": self.api_net_check,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "网络状态检测：GitHub 等（仅管理员）",
            },
        ]

    def api_trusted(self) -> Dict[str, Any]:
        """返回智能助手权限来源（已统一到 MoviePilot 用户管理的 permissions.agent）。"""
        return {
            "success": True,
            "data": {
                "enabled": self._enabled,
                "trusted": [],
                "permission_source": "moviepilot",
            },
        }

    def _official_agent_permission(self, username: str, is_admin: bool) -> bool:
        """读取 MoviePilot 用户管理中的官方 permissions.agent 权限。"""
        if is_admin:
            return True
        username = str(username or "").strip()
        if not username:
            return False
        try:
            data = self._mp_api("GET", f"/api/v1/user/{urllib.parse.quote(username, safe='')}", timeout=8).get("data") or {}
        except Exception as error:  # noqa: BLE001
            logger.warning(f"智能助手权限查询失败：{error}")
            return False
        if not isinstance(data, dict) or not data.get("is_active", True):
            return False
        if data.get("is_superuser"):
            return True
        permissions = data.get("permissions") or {}
        return bool(isinstance(permissions, dict) and permissions.get("agent") is True)

    def api_check(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """
        按当前登录用户返回是否具备智能体使用权限（统一读取 MoviePilot 用户管理的 permissions.agent）。

        :param payload: 当前登录用户令牌载荷
        :return: 包含用户名、是否管理员、官方智能助手权限、是否可用等字段的结果
        """
        username = str(payload.username or "")
        is_admin = bool(payload.super_user)
        agent_permission = self._official_agent_permission(username, is_admin)
        trusted = bool(self._enabled and agent_permission)
        return {
            "success": True,
            "data": {
                "username": username,
                "super_user": is_admin,
                "agent_permission": agent_permission,
                "trusted": trusted,
                "allowed": is_admin or trusted,
                "enabled": self._enabled,
                "permission_source": "moviepilot",
            },
        }

    # ------------------------------------------------------------------
    # 微信绑定 / 额度
    # ------------------------------------------------------------------

    def _wx_bindings(self) -> Dict[str, str]:
        data = self.get_data(self._DATA_BINDINGS)
        return dict(data) if isinstance(data, dict) else {}

    def _wx_quotas(self) -> Dict[str, int]:
        data = self.get_data(self._DATA_QUOTA)
        if not isinstance(data, dict):
            return {}
        quotas: Dict[str, int] = {}
        for key, value in data.items():
            try:
                quotas[str(key)] = max(0, int(value))
            except (TypeError, ValueError):
                continue
        return quotas

    def _wx_config_ready(self) -> bool:
        return bool(self._wx_appid and self._wx_secret and self._wx_tpl)

    def _wx_http_json(self, url: str, payload: Optional[dict] = None, timeout: int = 10) -> dict:
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return json.loads(response.read().decode("utf-8"))

    def api_wx_bind(
        self,
        body: Dict[str, Any] = Body(...),
        payload: TokenPayload = Depends(verify_token),
    ) -> Dict[str, Any]:
        """用小程序 wx.login 的 code 换取 openid 并绑定到当前登录用户。"""
        username = str(payload.username or "")
        code = str((body or {}).get("code") or "").strip()
        if not username:
            return {"success": False, "message": "无效的用户"}
        if not code:
            return {"success": False, "message": "缺少 code"}
        if not (self._wx_appid and self._wx_secret):
            return {"success": False, "message": "未配置小程序 AppID / AppSecret"}
        url = (
            f"{self._WX_API}/sns/jscode2session?appid={urllib.parse.quote(self._wx_appid)}"
            f"&secret={urllib.parse.quote(self._wx_secret)}&js_code={urllib.parse.quote(code)}"
            "&grant_type=authorization_code"
        )
        try:
            result = self._wx_http_json(url, timeout=10)
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信直连网关版：微信 code2session 请求失败：{error}")
            return {"success": False, "message": "微信接口请求失败"}
        if result.get("errcode"):
            logger.warning(f"微信直连网关版：code2session 失败：{result.get('errcode')} {result.get('errmsg')}")
            return {"success": False, "message": f"微信校验失败（{result.get('errcode')}）"}
        openid = str(result.get("openid") or "").strip()
        if not openid:
            return {"success": False, "message": "未获取到 openid"}
        bindings = self._wx_bindings()
        bindings[username] = openid
        self.save_data(self._DATA_BINDINGS, bindings)
        quotas = self._wx_quotas()
        return {
            "success": True,
            "data": {"bound": True, "quota": quotas.get(username, 0), "openid_tail": openid[-4:]},
        }

    def api_wx_quota(
        self,
        body: Dict[str, Any] = Body(...),
        payload: TokenPayload = Depends(verify_token),
    ) -> Dict[str, Any]:
        """上报小程序里用户授权订阅消息的次数（每次允许 +1 条）。"""
        username = str(payload.username or "")
        if not username:
            return {"success": False, "message": "无效的用户"}
        try:
            count = int((body or {}).get("count") or 1)
        except (TypeError, ValueError):
            count = 1
        count = max(1, min(count, 10))
        quotas = self._wx_quotas()
        quotas[username] = min(50, quotas.get(username, 0) + count)
        self.save_data(self._DATA_QUOTA, quotas)
        return {"success": True, "data": {"quota": quotas[username]}}

    def api_wx_status(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """查询当前用户的微信绑定状态、剩余推送次数与推送是否就绪。"""
        username = str(payload.username or "")
        bindings = self._wx_bindings()
        quotas = self._wx_quotas()
        return {
            "success": True,
            "data": {
                "bound": username in bindings,
                "quota": quotas.get(username, 0),
                "push_ready": bool(self._enabled and self._wx_config_ready()),
            },
        }

    # ------------------------------------------------------------------
    # 站点管理（仅管理员）：状态 / 签到 / 刷新 / 网络检测
    # ------------------------------------------------------------------

    def _mp_api(self, method: str, path: str, body: Optional[dict] = None, timeout: int = 30) -> dict:
        """调用本机 MoviePilot API（使用 API_TOKEN）。"""
        from app.sdk.config import settings

        api_token = str(getattr(settings, "API_TOKEN", "") or "")
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"X-API-KEY": api_token}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request("http://127.0.0.1:3000" + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return json.loads(response.read().decode("utf-8"))

    @staticmethod
    def _is_admin(payload: TokenPayload) -> bool:
        return bool(payload and payload.super_user)

    def api_site_status(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """返回站点列表 + 最新用户数据（仅管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        try:
            sites = self._mp_api("GET", "/api/v1/site/?page=1&count=100").get("data") or []
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信直连网关版：查询站点列表失败：{error}")
            return {"success": False, "message": "查询站点列表失败"}
        try:
            userdata = self._mp_api("GET", "/api/v1/site/userdata/latest?page=1&count=100").get("data") or []
        except Exception as error:  # noqa: BLE001
            logger.warning(f"微信直连网关版：查询站点用户数据失败：{error}")
            userdata = []
        by_domain: Dict[str, dict] = {}
        for item in userdata:
            if isinstance(item, dict) and item.get("domain"):
                by_domain[str(item.get("domain"))] = item
        rows: List[Dict[str, Any]] = []
        for site in sites:
            if not isinstance(site, dict):
                continue
            domain = str(site.get("domain") or "")
            ud = by_domain.get(domain) or {}
            rows.append(
                {
                    "id": site.get("id"),
                    "name": site.get("name") or domain,
                    "domain": domain,
                    "active": site.get("is_active") is not False,
                    "user_level": ud.get("user_level") or "",
                    "username": ud.get("username") or "",
                    "ratio": ud.get("ratio"),
                    "upload": ud.get("upload"),
                    "download": ud.get("download"),
                    "seeding": ud.get("seeding"),
                    "leeching": ud.get("leeching"),
                    "seeding_size": ud.get("seeding_size"),
                    "bonus": ud.get("bonus"),
                    "join_at": ud.get("join_at") or "",
                    "updated_day": ud.get("updated_day") or "",
                    "updated_time": ud.get("updated_time") or "",
                    "err_msg": ud.get("err_msg") or "",
                    "has_userdata": bool(ud),
                }
            )
        return {"success": True, "data": {"sites": rows}}

    def api_site_signin_start(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """触发一次 PT 站点签到（后台线程执行，内置签到引擎覆盖全部启用站点）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        started, message = _selfservice.signin_start(False)
        if message == "running":
            return {"success": True, "data": {"started": False, "running": True}}
        if not started:
            return {"success": False, "message": message or "无法启动站点签到"}
        return {"success": True, "data": {"started": True, "running": True}}

    def api_site_signin_result(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """返回内置签到引擎最近一次结果与运行状态。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        running, items = _selfservice.signin_read_result()
        return {"success": True, "data": {"running": running, "items": items}}

    def api_site_refresh_start(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """触发站点刷新：逐个连接测试 + 刷新站点用户数据（后台线程执行）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        with _SITE_JOB_LOCK:
            if _SITE_JOB.get("running"):
                return {"success": True, "data": {"started": False, "running": True}}
            _SITE_JOB.update({"running": True, "done": False, "items": [], "started": time.time()})

        def worker() -> None:
            results: List[Dict[str, Any]] = []
            try:
                sites = self._mp_api("GET", "/api/v1/site/?page=1&count=100").get("data") or []
            except Exception as error:  # noqa: BLE001
                sites = []
                results.append({"site": "站点列表", "ok": False, "message": f"查询站点失败：{error}"})
            for site in sites:
                if not isinstance(site, dict) or site.get("is_active") is False:
                    continue
                sid = site.get("id")
                name = str(site.get("name") or site.get("domain") or sid)
                entry = {"site": name, "ok": False, "message": ""}
                try:
                    test = self._mp_api("GET", f"/api/v1/site/test/{sid}", timeout=45)
                    if not test.get("success"):
                        entry["message"] = str(test.get("message") or "连接测试失败")
                except Exception as error:  # noqa: BLE001
                    entry["message"] = f"连接测试异常：{error}"
                try:
                    refreshed = self._mp_api("POST", f"/api/v1/site/userdata/{sid}", timeout=60)
                    if refreshed.get("success"):
                        entry["ok"] = True
                        entry["message"] = (entry["message"] + " · " if entry["message"] else "") + "已刷新站点数据"
                    else:
                        extra = "用户数据刷新失败：" + str(refreshed.get("message") or "")
                        entry["message"] = (entry["message"] + " · " if entry["message"] else "") + extra
                except Exception as error:  # noqa: BLE001
                    extra = f"用户数据刷新异常：{error}"
                    entry["message"] = (entry["message"] + " · " if entry["message"] else "") + extra
                results.append(entry)
            with _SITE_JOB_LOCK:
                _SITE_JOB.update({"running": False, "done": True, "items": results})

        threading.Thread(target=worker, name="AgentTrustSiteRefresh", daemon=True).start()
        return {"success": True, "data": {"started": True, "running": True}}

    def api_site_refresh_result(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """查询站点刷新任务状态与结果。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        with _SITE_JOB_LOCK:
            data = {
                "running": bool(_SITE_JOB.get("running")),
                "done": bool(_SITE_JOB.get("done")),
                "items": list(_SITE_JOB.get("items") or []),
            }
        return {"success": True, "data": data}

    # ---- 保号查询（复用 PT 站点保号状态插件 PTDepilerMp 的规则与快照）----

    @staticmethod
    def _depiler_plugin() -> Optional[Any]:
        """获取已安装的保号插件实例（PTDepilerMp）。"""
        try:
            from app.application.plugin.runtime import get_plugin_manager

            manager = get_plugin_manager()
            for attr in ("running_plugins", "plugins"):
                try:
                    container = getattr(manager, attr, None) or {}
                    inst = container.get("PTDepilerMp") if isinstance(container, dict) else None
                    if inst is not None and not isinstance(inst, type):
                        return inst
                except Exception:  # noqa: BLE001
                    continue
        except Exception as error:  # noqa: BLE001
            logger.debug(f"微信直连网关版：获取保号插件失败：{error}")
        return None

    @staticmethod
    def _to_num(value: Any) -> Optional[float]:
        try:
            if value is None or isinstance(value, bool):
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _fmt_bytes(cls, value: Any) -> str:
        n = cls._to_num(value)
        if n is None:
            return "未知"
        units = ["B", "KB", "MB", "GB", "TB", "PB"]
        i = 0
        while n >= 1000 and i < len(units) - 1:
            n /= 1000
            i += 1
        text = f"{n:.2f}".rstrip("0").rstrip(".")
        return f"{text}{units[i]}"

    @classmethod
    def _fmt_bonus(cls, value: Any) -> str:
        n = cls._to_num(value)
        if n is None:
            return "未知"
        if n >= 10000:
            return f"{n / 10000:.1f}万"
        return f"{n:.0f}"

    @staticmethod
    def _iso_days(value: Any) -> Optional[float]:
        """把 ISO8601 时长（P4W / P30D / PT24H）换成天数；纯数字按秒处理。"""
        text = str(value or "").strip().upper()
        if not text:
            return None
        match = re.match(r"^P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$", text)
        if not match:
            try:
                return round(float(text) / 86400, 1)
            except ValueError:
                return None
        years, months, weeks, days, hours, minutes, seconds = [int(x or 0) for x in match.groups()]
        total = years * 365 + months * 30 + weeks * 7 + days + hours / 24 + minutes / 1440 + seconds / 86400
        if total <= 0:
            return None
        return int(total) if float(total).is_integer() else round(total, 1)

    @staticmethod
    def _join_days(join_at: Any, now: datetime) -> Optional[int]:
        try:
            joined = datetime.strptime(str(join_at)[:19], "%Y-%m-%d %H:%M:%S")
            return max(0, (now - joined).days)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _ratio_value(cls, user: Dict[str, Any], key: str) -> Optional[float]:
        if key == "ratio":
            value = cls._to_num(user.get("ratio"))
            if value is None:
                upload = cls._to_num(user.get("upload"))
                download = cls._to_num(user.get("download"))
                if upload is not None and download:
                    value = upload / download
            return value
        value = cls._to_num(user.get("true_ratio"))
        if value is None:
            upload = cls._to_num(user.get("true_upload"))
            download = cls._to_num(user.get("true_download"))
            if upload is not None and download:
                value = upload / download
        return value

    def _keep_row_item(self, inst: Any, row: Dict[str, Any]) -> Dict[str, Any]:
        """把一个站点的用户数据行转成保号查询条目（保号等级 / 要求 / 当前值 / 缺口）。"""
        try:
            from app.plugins.ptdepilermp.rules import SIZE_FIELDS, evaluate_requirement, parse_size
        except Exception:  # noqa: BLE001
            _rules_mod = _selfservice.load_rules_module()
            SIZE_FIELDS = getattr(_rules_mod, "SIZE_FIELDS", {})
            evaluate_requirement = getattr(_rules_mod, "evaluate_requirement", None)
            parse_size = getattr(_rules_mod, "parse_size", lambda v: None)

        now = datetime.now()
        number_labels = {
            "seeding": "做种数",
            "bonus": "魔力值",
            "bonusPerHour": "每小时魔力",
            "uploads": "发布数",
            "leeching": "下载中任务",
            "snatches": "完成数",
            "posts": "发帖数",
            "adoptions": "认领数",
            "perfectFlacs": "完美 Flac",
            "groups": "发布组",
        }
        items: List[Dict[str, Any]] = []
        user = dict(row.get("user") or {})
        result = row.get("result")
        try:
            level = inst._retention_level(row)  # noqa: SLF001
        except Exception:  # noqa: BLE001
            level = None
        requirement = evaluate_requirement(user, level) if level else None
        gaps = dict(requirement.gaps) if requirement else {}
        unknown = set(requirement.unknown) if requirement else set()
        details: List[Dict[str, Any]] = []
        if level:
            if "interval" in level:
                need_days = self._iso_days(level.get("interval"))
                have_days = self._join_days(user.get("join_at"), now)
                gap = gaps.get("interval")
                status = "gap" if "interval" in gaps else ("unknown" if "interval" in unknown else "ok")
                gap_text = ""
                if isinstance(gap, dict):
                    gap_text = f"还差 {max(1, int(gap.get('seconds', 0) / 86400 + 0.999))} 天"
                details.append({
                    "key": "interval",
                    "label": "注册时长",
                    "need": f"满 {need_days} 天" if need_days is not None else str(level.get("interval")),
                    "have": f"{have_days} 天" if have_days is not None else "未知",
                    "status": status,
                    "gap": gap_text,
                })
            for key, label in (("uploaded", "上传量"), ("downloaded", "下载量")):
                if key not in level:
                    continue
                need = parse_size(level.get(key))
                have = self._to_num(user.get(SIZE_FIELDS.get(key) or key))
                status = "gap" if key in gaps else ("unknown" if key in unknown else "ok")
                details.append({
                    "key": key,
                    "label": label,
                    "need": ("≥ " + self._fmt_bytes(need)) if need is not None else str(level.get(key)),
                    "have": self._fmt_bytes(have) if have is not None else "未知",
                    "status": status,
                    "gap": ("还差 " + self._fmt_bytes(gaps[key])) if key in gaps else "",
                })
            for key, label in (("ratio", "分享率"), ("trueRatio", "真实分享率")):
                if key not in level:
                    continue
                target = level.get(key)
                have = self._ratio_value(user, key)
                if isinstance(target, list) and len(target) == 2:
                    need_text = f"{target[0]} ~ {target[1]}"
                else:
                    need_text = f"≥ {target}"
                status = "gap" if key in gaps else ("unknown" if key in unknown else "ok")
                gap_text = "未达标（需 " + need_text + "）" if key in gaps else ""
                details.append({
                    "key": key,
                    "label": label,
                    "need": need_text,
                    "have": (f"{have:.2f}" if have is not None else "未知"),
                    "status": status,
                    "gap": gap_text,
                })
            shown_keys = {item["key"] for item in details}
            for gap_key, gap_label in (("uploaded", "上传量（按分享率折算）"), ("trueUploaded", "真实上传量（按分享率折算）")):
                if gap_key in gaps and gap_key not in shown_keys and "uploaded" not in {d["key"] for d in details if d["key"] == gap_key and d.get("status") == "ok"}:
                    if gap_key in shown_keys:
                        continue
                    have = self._to_num(user.get(SIZE_FIELDS.get(gap_key) or gap_key))
                    details.append({
                        "key": gap_key + "_gap",
                        "label": gap_label,
                        "need": "满足分享率所需",
                        "have": self._fmt_bytes(have) if have is not None else "未知",
                        "status": "gap",
                        "gap": "还差 " + self._fmt_bytes(gaps[gap_key]),
                    })
            for key in ("seedingTime", "averageSeedingTime"):
                if key not in level:
                    continue
                need_days = self._iso_days(level.get(key))
                raw_have = self._to_num(user.get("seeding_time" if key == "seedingTime" else "average_seeding_time"))
                have_days = round(raw_have / 86400, 1) if raw_have is not None else None
                status = "gap" if key in gaps else ("unknown" if key in unknown else "ok")
                gap_text = ""
                if key in gaps:
                    gap_text = f"还差 {round(self._to_num(gaps[key]) / 86400, 1)} 天"
                details.append({
                    "key": key,
                    "label": "做种时长要求" if key == "seedingTime" else "平均做种时长",
                    "need": f"≥ {need_days} 天" if need_days is not None else str(level.get(key)),
                    "have": f"{have_days} 天" if have_days is not None else "未知",
                    "status": status,
                    "gap": gap_text,
                })
            for key, label in number_labels.items():
                if key not in level:
                    continue
                need = self._to_num(level.get(key))
                have = self._to_num(user.get(key))
                status = "gap" if key in gaps else ("unknown" if key in unknown else "ok")
                gap_text = ""
                if key in gaps:
                    diff = self._to_num(gaps[key])
                    if key == "bonus":
                        gap_text = "还差 " + self._fmt_bonus(diff)
                    else:
                        gap_text = "还差 " + (f"{diff:.0f}" if diff is not None else "")
                details.append({
                    "key": key,
                    "label": label,
                    "need": ("≥ " + (f"{need:.0f}" if need is not None else str(level.get(key)))),
                    "have": (f"{have:.0f}" if have is not None else "未知"),
                    "status": status,
                    "gap": gap_text,
                })
            if "hnrUnsatisfied" in level:
                status = "gap" if "hnrUnsatisfied" in gaps else ("unknown" if "hnrUnsatisfied" in unknown else "ok")
                details.append({
                    "key": "hnrUnsatisfied",
                    "label": "H&R 未达标",
                    "need": f"≤ {level.get('hnrUnsatisfied')}",
                    "have": str(user.get("hnr_unsatisfied", "未知")),
                    "status": status,
                    "gap": "超出上限" if "hnrUnsatisfied" in gaps else "",
                })
            if "alternative" in level:
                status = "gap" if "alternative" in gaps else ("unknown" if "alternative" in unknown else "ok")
                details.append({
                    "key": "alternative",
                    "label": "备选条件",
                    "need": "满足任一备选条件",
                    "have": "—",
                    "status": status,
                    "gap": "备选条件均未满足" if "alternative" in gaps else "",
                })
        retained_value = None
        if result is not None and result.retained is not None:
            retained_value = bool(result.retained)
        return {
            "site": row.get("site_name") or "",
            "current_level": user.get("user_level") or "",
            "retained_level": (level or {}).get("name") or "",
            "retained": retained_value,
            "reason": (getattr(result, "reason", "") or "") if result is not None else "",
            "retention_type": (getattr(result, "retention_type", "") or "") if result is not None else "",
            "stale": bool(row.get("stale")),
            "updated": " ".join(x for x in [str(user.get("updated_day") or ""), str(user.get("updated_time") or "")] if x),
            "current": {
                "level": user.get("user_level") or "",
                "ratio": user.get("ratio"),
                "seeding": user.get("seeding"),
                "upload": user.get("upload"),
                "download": user.get("download"),
                "bonus": user.get("bonus"),
                "join_at": user.get("join_at") or "",
            },
            "details": details,
            "unknown": sorted(unknown),
    }

    @staticmethod
    def _keep_error_item(site: str, message: str) -> Dict[str, Any]:
        """现场查询失败时的条目。"""
        return {
            "site": site, "error": message, "retained": None, "current_level": "",
            "retained_level": "", "reason": "", "retention_type": "", "stale": False,
            "updated": "", "current": {}, "details": [], "unknown": [],
        }

    def api_site_keep_start(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """现场查询保号数据：逐个站点刷新用户数据后计算保号缺口（后台线程执行）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        with _KEEP_JOB_LOCK:
            if _KEEP_JOB.get("running"):
                return {"success": True, "data": {"started": False, "running": True}}
            _KEEP_JOB.update({"running": True, "done": False, "items": [], "started": time.time()})

        def worker() -> None:
            items: List[Dict[str, Any]] = []
            try:
                inst = self._depiler_plugin()
                if inst is None:
                    # 未安装/未加载 PT 站点保号状态插件：使用内置规则自给查询
                    items.extend(_selfservice.live_keep_query())
                else:
                    sites = self._mp_api("GET", "/api/v1/site/?page=1&count=100").get("data") or []
                    donor_keys = {str(x).strip().casefold() for x in (getattr(inst, "_donor_sites", None) or [])}
                    for site in sites:
                        if not isinstance(site, dict) or site.get("is_active") is False:
                            continue
                        sid = site.get("id")
                        name = str(site.get("name") or site.get("domain") or sid)
                        try:
                            response = self._mp_api("POST", f"/api/v1/site/userdata/{sid}", timeout=60)
                            if not response.get("success"):
                                items.append(self._keep_error_item(name, str(response.get("message") or "现场查询失败")))
                                continue
                            ud = response.get("data") or {}
                            user = dict(ud) if isinstance(ud, dict) else {}
                            user["is_donor"] = name.strip().casefold() in donor_keys
                            rule_id, rule = inst._repository.match(name)  # noqa: SLF001
                            result = inst._repository.evaluate_site(user, rule_id, rule)  # noqa: SLF001
                            row = {"site_name": name, "site_url": site.get("url"), "user": user, "rule": rule, "result": result, "stale": False}
                            item = self._keep_row_item(inst, row)
                            item["live"] = True
                            item["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            items.append(item)
                        except Exception as error:  # noqa: BLE001
                            items.append(self._keep_error_item(name, f"现场查询失败：{error}"))
            except Exception as error:  # noqa: BLE001
                items.append(self._keep_error_item("", f"现场查询异常：{error}"))
            with _KEEP_JOB_LOCK:
                _KEEP_JOB.update({"running": False, "done": True, "items": items})

        threading.Thread(target=worker, name="AgentTrustSiteKeep", daemon=True).start()
        return {"success": True, "data": {"started": True, "running": True}}

    def api_site_keep_result(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """查询保号现场查询任务状态与结果。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        with _KEEP_JOB_LOCK:
            data = {
                "running": bool(_KEEP_JOB.get("running")),
                "done": bool(_KEEP_JOB.get("done")),
                "items": list(_KEEP_JOB.get("items") or []),
            }
        if not data["done"] and not data["running"]:
            # 首次没有保存结果时：用已有站点数据快照即时算一遍（不访问站点）
            try:
                data["items"] = _selfservice.snapshot_keep_query()
                data["done"] = True
            except Exception as error:  # noqa: BLE001
                logger.warning(f"微信直连网关版：保号快照查询失败：{error}")
        return {"success": True, "data": data}

    # ---- 插件管理 / 系统状态（仅管理员）----

    def _installed_plugins(self) -> List[Dict[str, Any]]:
        """汇总所有已安装插件（遍历目录分页，过滤已安装）。"""
        collected: List[Dict[str, Any]] = []
        page = 1
        while page <= 10:
            batch = self._mp_api("GET", f"/api/v1/plugin/?state=installed&page={page}&count=100").get("data") or []
            if not isinstance(batch, list) or not batch:
                break
            collected.extend(item for item in batch if isinstance(item, dict) and item.get("installed"))
            if len(batch) < 100:
                break
            page += 1
        seen = set()
        result: List[Dict[str, Any]] = []
        for item in collected:
            plugin_id = item.get("id")
            if not plugin_id or plugin_id in seen:
                continue
            seen.add(plugin_id)
            result.append(item)
        result.sort(key=lambda x: str(x.get("plugin_name") or x.get("id")).lower())
        return result

    def api_admin_plugins(self, page: int = 1, count: int = 10, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """已安装插件分页列表（含启用状态，仅管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        try:
            installed = self._installed_plugins()
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信直连网关版：查询插件列表失败：{error}")
            return {"success": False, "message": "查询插件列表失败"}
        page = max(1, int(page or 1))
        count = max(1, min(20, int(count or 10)))
        total = len(installed)
        items: List[Dict[str, Any]] = []
        for plugin in installed[(page - 1) * count: page * count]:
            items.append({
                "id": plugin.get("id"),
                "name": plugin.get("plugin_name") or plugin.get("id"),
                "version": plugin.get("plugin_version") or "",
                "author": plugin.get("plugin_author") or "",
                "desc": plugin.get("plugin_desc") or "",
                "enabled": bool(plugin.get("state")),
                "instance_loaded": bool(plugin.get("is_enabled")),
                "is_local": bool(plugin.get("is_local")),
                "has_update": bool(plugin.get("has_update")),
                "auth_level": plugin.get("auth_level"),
            })
        return {
            "success": True,
            "data": {
                "items": items,
                "total": total,
                "page": page,
                "count": count,
                "enabled_count": sum(1 for plugin in installed if plugin.get("state")),
            },
        }

    def api_admin_plugin_toggle(self, id: str = "", enabled: str = "", payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """启用 / 停用插件：读取完整配置后只改 enabled 字段再提交（仅管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        plugin_id = str(id or "").strip()
        if not plugin_id:
            return {"success": False, "message": "缺少插件 ID"}
        target = str(enabled).strip().lower() in ("1", "true", "yes", "on")
        if plugin_id == "AgentTrustGateway" and not target:
            return {"success": False, "message": "微信直连网关版插件不能停用（停用后直连小程序功能将不可用）"}
        quoted = urllib.parse.quote(plugin_id)
        try:
            # 与 MP 面板「启用插件」开关一致：插件实例保持加载，只改配置里的 enabled 位
            if target:
                # 若实例此前被卸载（is_enabled=false），先重新加载实例，配置表单才可读写
                try:
                    info = None
                    for pg in (1, 2):
                        batch = self._mp_api("GET", f"/api/v1/plugin/?state=installed&page={pg}&count=100").get("data") or []
                        for item in batch:
                            if isinstance(item, dict) and item.get("id") == plugin_id:
                                info = item
                                break
                        if info is not None:
                            break
                    if info is not None and not info.get("is_enabled"):
                        self._mp_api("POST", f"/api/v1/plugin/instance/{quoted}/enabled", body={"enabled": True}, timeout=30)
                        time.sleep(0.6)
                except Exception as error:  # noqa: BLE001
                    logger.warning(f"微信直连网关版：确保插件实例加载失败（{plugin_id}）：{error}")
            config = self._mp_api("GET", f"/api/v1/plugin/{quoted}").get("data")
            if not isinstance(config, dict):
                return {"success": False, "message": "读取插件配置失败"}
            config = dict(config)
            config["enabled"] = target
            resp = self._mp_api("PUT", f"/api/v1/plugin/{quoted}", body=config, timeout=30)
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信直连网关版：切换插件 {plugin_id} 状态失败：{error}")
            return {"success": False, "message": f"操作失败：{error}"}
        if not resp.get("success"):
            return {"success": False, "message": str(resp.get("message") or "操作失败")}
        # 有些插件会在 init 里校验配置并自行把 enabled 改回去（例如配置无效），回读确认
        time.sleep(0.4)
        try:
            latest = self._mp_api("GET", f"/api/v1/plugin/{quoted}").get("data") or {}
            actual = bool(latest.get("enabled")) if isinstance(latest, dict) else None
        except Exception:  # noqa: BLE001
            actual = None
        if actual is not None and actual != target:
            return {
                "success": False,
                "message": ("插件未启用成功（可能缺少必填配置或配置校验未通过），请检查插件配置" if target
                            else "插件未能停用（插件拒绝了配置修改），请稍后重试"),
            }
        return {"success": True, "message": ("已启用" if target else "已停用") + f"：{plugin_id}"}

    def api_admin_plugin_reload(self, id: str = "", payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """重载插件（仅管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        plugin_id = str(id or "").strip()
        if not plugin_id:
            return {"success": False, "message": "缺少插件 ID"}
        try:
            resp = self._mp_api("POST", f"/api/v1/plugin/reload/{urllib.parse.quote(plugin_id)}", timeout=30)
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信直连网关版：重载插件 {plugin_id} 失败：{error}")
            return {"success": False, "message": f"重载失败：{error}"}
        ok = bool(resp.get("success"))
        return {"success": ok, "message": str(resp.get("message") or ("已重载" if ok else "重载失败"))}

    def api_admin_system(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """系统状态摘要：版本/运行时长/CPU/内存/存储/本月入库/插件运行时（仅管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}

        endpoints = {
            "system": "/api/v1/dashboard/system",
            "cpu": "/api/v1/dashboard/cpu",
            "memory": "/api/v1/dashboard/memory",
            "storage": "/api/v1/dashboard/storage",
            "statistic": "/api/v1/dashboard/statistic",
            "plugins": "/api/v1/plugin/runtime",
        }

        def _safe(path: str) -> Any:
            try:
                return self._mp_api("GET", path, timeout=20).get("data")
            except Exception as error:  # noqa: BLE001
                logger.warning(f"微信直连网关版：读取 {path} 失败：{error}")
                return None

        # 6 个只读接口并发拉取，避免串行等待拖慢卡片
        with ThreadPoolExecutor(max_workers=len(endpoints)) as pool:
            values = list(pool.map(_safe, list(endpoints.values())))
        data = {key: (values[index] if values[index] is not None else ({} if key != "cpu" else None)) for index, key in enumerate(endpoints)}
        return {"success": True, "data": data}

    def api_net_check(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """检测 NAS（本机）访问 GitHub 各域名的连通性与耗时。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        targets = [
            ("GitHub 主站", "https://github.com/"),
            ("GitHub API", "https://api.github.com/"),
            ("GitHub Raw", "https://raw.githubusercontent.com/robots.txt"),
            ("GitHub Codeload", "https://codeload.github.com/"),
        ]

        # NAS 直连 GitHub 常常不通（DNS/路由被干扰），失败时自动改走本机 Clash 代理再测一次
        proxy_url = "http://172.17.0.1:7890"

        def request_once(url: str, via_proxy: bool, timeout: int) -> int:
            handlers = [urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})] if via_proxy else [urllib.request.ProxyHandler({})]
            opener = urllib.request.build_opener(*handlers)
            request = urllib.request.Request(url, headers={"User-Agent": "MoviePilot-NetCheck/1.0"})
            try:
                with opener.open(request, timeout=timeout) as response:  # noqa: S310
                    return int(getattr(response, "status", 0) or response.getcode() or 0)
            except urllib.error.HTTPError as http_error:
                return int(http_error.code or 0)

        def check(name: str, url: str) -> Dict[str, Any]:
            started = time.time()
            code = 0
            error_text = ""
            via = "直连"
            note = ""
            ok = False
            try:
                code = request_once(url, False, 5)
                ok = 0 < code < 500
            except Exception as error:  # noqa: BLE001
                error_text = str(error)[:80]
            if not ok:
                try:
                    code = request_once(url, True, 8)
                    if 0 < code < 500:
                        ok = True
                        via = "代理"
                        note = "直连不可用，经本机代理可访问"
                        error_text = ""
                except Exception as error:  # noqa: BLE001
                    if not error_text:
                        error_text = str(error)[:80]
            return {
                "name": name,
                "url": url,
                "ok": ok,
                "code": code,
                "ms": int((time.time() - started) * 1000),
                "via": via,
                "note": note,
                "error": error_text,
            }

        with ThreadPoolExecutor(max_workers=4) as executor:
            items = list(executor.map(lambda t: check(t[0], t[1]), targets))
        return {"success": True, "data": {"items": items}}

    # ------------------------------------------------------------------
    # 通知查询（小程序内通知）
    # ------------------------------------------------------------------

    @staticmethod
    def _format_time(value: Optional[str]) -> str:
        """
        把 outbox 的 UTC 时间转成与消息表一致的本地时间文本。

        :param value: ISO 时间字符串
        :return: 本地时间文本，解析失败时原样返回
        """
        try:
            cleaned = str(value or "").replace("Z", "+00:00")
            parsed = datetime.fromisoformat(cleaned)
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(timezone(timedelta(hours=8)))
            return parsed.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:  # noqa: BLE001
            return str(value or "")

    def api_notifications(
        self, payload: TokenPayload = Depends(verify_token), limit: int = 30
    ) -> Dict[str, Any]:
        """
        返回当前登录用户可见的最近通知：入库完成（全员）与本人的订阅、下载开始通知。

        :param payload: 当前登录用户令牌载荷
        :param limit: 返回条数上限
        :return: 按时间倒序排列的通知条目
        """
        username = str(payload.username or "")
        try:
            limit = max(1, min(int(limit or 30), 60))
        except (TypeError, ValueError):
            limit = 30
        items: List[Dict[str, Any]] = []
        try:
            from app.db import Engine
            from app.db.models.message import Message
            from app.db.models.outbox import OutboxMessage

            with Session(Engine) as session:
                rows = (
                    session.execute(
                        select(Message)
                        .where(Message.action == 1, Message.mtype == "整理入库")
                        .order_by(Message.reg_time.desc(), Message.id.desc())
                        .limit(limit)
                    )
                    .scalars()
                    .all()
                )
                for row in rows:
                    items.append(
                        {
                            "key": f"m{row.id}",
                            "mtype": row.mtype or "",
                            "title": row.title or "",
                            "text": row.text or "",
                            "poster": row.poster or "",
                            "time": row.reg_time or "",
                        }
                    )
                outbox_rows = (
                    session.execute(
                        select(OutboxMessage)
                        .where(OutboxMessage.topic.in_(self._NOTIFICATION_TOPICS))
                        .order_by(OutboxMessage.id.desc())
                        .limit(200)
                    )
                    .scalars()
                    .all()
                )
                for row in outbox_rows:
                    message = (row.payload or {}).get("message") or {}
                    if str(message.get("username") or "") != username:
                        continue
                    items.append(
                        {
                            "key": f"o{row.id}",
                            "mtype": message.get("mtype") or "",
                            "title": message.get("title") or "",
                            "text": message.get("text") or "",
                            "poster": message.get("poster") or "",
                            "time": self._format_time(row.created_at),
                        }
                    )
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信直连网关版：查询通知失败：{error}")
            return {"success": False, "message": "查询通知失败"}
        items.sort(key=lambda item: str(item.get("time") or ""), reverse=True)
        return {"success": True, "data": {"items": items[:limit]}}

    # ------------------------------------------------------------------
    # 微信订阅消息推送
    # ------------------------------------------------------------------

    @staticmethod
    def _squeeze(text: Any, limit: int = 20, fallback: str = "暂无") -> str:
        """清洗为微信 thing 字段可用文本：去空白/表情，超长截断。"""
        value = re.sub(r"\s+", " ", str(text or "")).strip()
        value = "".join(ch for ch in value if ord(ch) <= 0xFFFF)
        value = value.replace("｜", " ").replace("|", " ").strip()
        if not value:
            return fallback
        if len(value) > limit:
            value = value[: limit - 1] + "…"
        return value

    @staticmethod
    def _clean_title(title: Any) -> str:
        """从通知标题里提取片名：去掉前缀表情与「｜xxx」和年份括号。"""
        value = str(title or "").strip()
        if "｜" in value:
            value = value.rsplit("｜", 1)[-1].strip()
        value = re.sub(r"\s*[（(]\d{4}[)）]\s*$", "", value).strip()
        value = re.sub(r"\s+S\d+(E\d+)?\s*$", "", value).strip()
        return value

    def _wx_get_token(self, force: bool = False) -> str:
        """获取并缓存小程序 access_token。"""
        now = time.time()
        if not force and self._wx_token and now < self._wx_token_exp - 60:
            return self._wx_token
        url = (
            f"{self._WX_API}/cgi-bin/token?grant_type=client_credential"
            f"&appid={urllib.parse.quote(self._wx_appid)}&secret={urllib.parse.quote(self._wx_secret)}"
        )
        result = self._wx_http_json(url, timeout=10)
        token = str(result.get("access_token") or "")
        if not token:
            raise RuntimeError(f"获取 access_token 失败：{result.get('errcode')} {result.get('errmsg')}")
        self._wx_token = token
        self._wx_token_exp = now + int(result.get("expires_in") or 7200)
        return token

    def _wx_send_subscribe(self, openid: str, data: Dict[str, Any], retry: bool = True) -> Tuple[int, str]:
        """调用 subscribeMessage.send 发送一条订阅消息。"""
        token = self._wx_get_token()
        url = f"{self._WX_API}/cgi-bin/message/subscribe/send?access_token={urllib.parse.quote(token)}"
        payload = {
            "touser": openid,
            "template_id": self._wx_tpl,
            "page": "pages/chat/chat",
            "miniprogram_state": self._wx_state,
            "lang": "zh_CN",
            "data": data,
        }
        try:
            result = self._wx_http_json(url, payload=payload, timeout=10)
        except Exception as error:  # noqa: BLE001
            return -1, str(error)
        code = int(result.get("errcode") or 0)
        if code in (40001, 42001) and retry:
            self._wx_get_token(force=True)
            return self._wx_send_subscribe(openid, data, retry=False)
        return code, str(result.get("errmsg") or "")

    def _fetch_media_detail(self, media_source: str, media_id: str, type_name: str, cache: Dict[str, Any]) -> Tuple[List[str], float]:
        """通过本机 MP API 查询媒体详情，取主演与评分（带缓存）。"""
        key = f"{media_source}:{media_id}"
        if key in cache:
            return cache[key]
        actors: List[str] = []
        vote = 0.0
        try:
            from app.sdk.config import settings

            api_token = str(getattr(settings, "API_TOKEN", "") or "")
            url = (
                f"http://127.0.0.1:3000/api/v1/media/{urllib.parse.quote(str(media_id))}"
                f"?media_source={urllib.parse.quote(media_source)}&type_name={urllib.parse.quote(type_name or '')}"
            )
            request = urllib.request.Request(url, headers={"X-API-KEY": api_token})
            with urllib.request.urlopen(request, timeout=8) as response:  # noqa: S310
                body = json.loads(response.read().decode("utf-8"))
            data = body.get("data") or {}
            for actor in data.get("actors") or []:
                if isinstance(actor, dict) and actor.get("name"):
                    actors.append(str(actor.get("name")))
            vote = float(data.get("vote_average") or 0)
        except Exception as error:  # noqa: BLE001
            logger.debug(f"微信直连网关版：查询媒体详情失败（{key}）：{error}")
        result = (actors[:3], vote)
        cache[key] = result
        return result

    @staticmethod
    def _parse_actors(text: str) -> List[str]:
        """从通知正文里解析演员列表/主演。"""
        value = str(text or "")
        match = re.search(r"演员列表｜([^\n]+)", value)
        if match:
            return [item.strip() for item in re.split(r"[、,，/]", match.group(1)) if item.strip()][:3]
        match = re.search(r"主演[:：]\s*([^\n]+)", value)
        if match:
            raw = match.group(1).split("[")[0]
            return [item.strip() for item in re.split(r"[/、,，]", raw) if item.strip()][:3]
        return []

    @staticmethod
    def _parse_vote(text: str) -> float:
        match = re.search(r"媒体评分｜\s*([0-9]+(?:\.[0-9]+)?)", str(text or ""))
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                return 0.0
        return 0.0

    @staticmethod
    def _pick_sub(subs: List[Any], username: str, title: str) -> Optional[Any]:
        """按用户名与片名匹配最贴近的订阅记录。"""
        best = None
        best_len = 0
        for sub in subs:
            if str(getattr(sub, "username", "") or "") != username:
                continue
            name = str(getattr(sub, "name", "") or "")
            if not name:
                continue
            if name in title or title in name:
                if len(name) > best_len:
                    best = sub
                    best_len = len(name)
        return best

    @staticmethod
    def _wx_transfer_episode_info(row: Any) -> Tuple[str, Optional[int], List[int]]:
        """返回入库事件的分组媒体键、季号和集号列表。"""
        payload = dict(getattr(row, "payload", None) or {})
        media = dict(payload.get("mediainfo") or {})
        meta = dict(payload.get("meta") or {})
        name = str(media.get("title") or "")
        year = str(media.get("year") or "")
        media_source = str(media.get("media_source") or "")
        media_id = str(media.get("media_id") or "")
        raw_season = meta.get("begin_season")
        if raw_season is None:
            raw_season = media.get("season")
        try:
            season = int(raw_season) if raw_season is not None else None
        except (TypeError, ValueError):
            season = None
        episodes: List[int] = []
        raw_episodes = meta.get("episode_list")
        if isinstance(raw_episodes, list):
            for item in raw_episodes:
                try:
                    episodes.append(int(item))
                except (TypeError, ValueError):
                    continue
        if not episodes:
            for key in ("begin_episode", "end_episode"):
                value = meta.get(key)
                if value is not None:
                    try:
                        episodes.append(int(value))
                    except (TypeError, ValueError):
                        pass
        identity = f"{media_source}:{media_id}" if media_source and media_id else f"{name}:{year}"
        group = f"{identity}|season:{season}"
        return group, season, sorted(set(episodes))

    @staticmethod
    def _wx_format_episode_label(season: Optional[int], episodes: List[int]) -> str:
        """把集号压缩为微信 thing 字段可用的 E01-E04、E06-E12 形式。"""
        nums = sorted({int(item) for item in episodes if str(item).isdigit()})
        if not nums:
            return ""
        ranges: List[Tuple[int, int]] = []
        start = prev = nums[0]
        for number in nums[1:]:
            if number == prev + 1:
                prev = number
                continue
            ranges.append((start, prev))
            start = prev = number
        ranges.append((start, prev))

        def fmt(begin: int, end: int) -> str:
            if begin == end:
                return f"E{begin:02d}"
            return f"E{begin:02d}-E{end:02d}"

        label = "、".join(fmt(begin, end) for begin, end in ranges)
        if season is not None and season > 0:
            label = f"S{season:02d} {label}"
        return label

    def _wx_merge_transfer_entries(self, entries: List[Dict[str, Any]]) -> Dict[str, Any]:
        """把同一媒体同一季的多个入库事件合并成一条订阅消息数据。"""
        data = json.loads(json.dumps(entries[-1].get("data") or {}, ensure_ascii=False))
        seasons = {entry.get("season") for entry in entries if entry.get("season") is not None}
        season = next(iter(seasons)) if len(seasons) == 1 else None
        episodes: List[int] = []
        for entry in entries:
            for ep in entry.get("episodes") or []:
                try:
                    episodes.append(int(ep))
                except (TypeError, ValueError):
                    continue
        label = self._wx_format_episode_label(season, sorted(set(episodes)))
        text = "入库完成" + (f" {label}" if label else "")
        if len(text) > 20 and label:
            label = self._wx_format_episode_label(None, sorted(set(episodes)))
            text = "入库完成" + (f" {label}" if label else "")
        data.setdefault("thing5", {"value": "入库完成"})
        data["thing5"]["value"] = self._squeeze(text)
        data["time6"] = {
            "value": datetime.now(timezone(timedelta(hours=8))).strftime("%Y年%m月%d日 %H:%M")
        }
        return data

    def _build_push_message(self, row: Any, subs: List[Any], detail_cache: Dict[str, Any]) -> Tuple[str, List[str], Dict[str, Any]]:
        """把一条 outbox 事件转成推送的 remark、目标用户与模板数据。"""
        topic = str(getattr(row, "topic", "") or "")
        payload = dict(getattr(row, "payload", None) or {})
        remark = ""
        targets: List[str] = []
        name = ""
        actors: List[str] = []
        vote = 0.0
        if topic == "transfer.completed":
            remark = "入库完成"
            media = dict(payload.get("mediainfo") or {})
            name = str(media.get("title") or "")
            try:
                vote = float(media.get("vote_average") or 0)
            except (TypeError, ValueError):
                vote = 0.0
            for actor in media.get("actors") or []:
                if isinstance(actor, dict) and actor.get("name"):
                    actors.append(str(actor.get("name")))
                elif isinstance(actor, str) and actor:
                    actors.append(actor)
            actors = actors[:3]
            media_source = str(media.get("media_source") or "")
            media_id = str(media.get("media_id") or "")
            for sub in subs:
                same_media = (
                    media_id
                    and str(getattr(sub, "media_id", "") or "") == media_id
                    and str(getattr(sub, "media_source", "") or "") == media_source
                )
                if same_media or (name and str(getattr(sub, "name", "") or "") == name):
                    owner = str(getattr(sub, "username", "") or "")
                    if owner and owner not in targets:
                        targets.append(owner)
            if not name:
                for item in payload.get("file_list") or []:
                    if isinstance(item, dict) and item.get("name"):
                        name = str(item.get("name"))
                        break
        else:
            message = dict(payload.get("message") or {})
            remark = "订阅成功" if topic == "subscribe.added.notification" else "开始下载"
            username = str(message.get("username") or "")
            title = self._clean_title(message.get("title") or "")
            text = str(message.get("text") or "")
            sub = self._pick_sub(subs, username, title) if username else None
            if sub is not None:
                name = str(getattr(sub, "name", "") or title)
                try:
                    vote = float(getattr(sub, "vote", 0) or 0)
                except (TypeError, ValueError):
                    vote = 0.0
                media_source = str(getattr(sub, "media_source", "") or "")
                media_id = str(getattr(sub, "media_id", "") or "")
                type_name = str(getattr(sub, "type", "") or "")
                if media_source and media_id:
                    fetched_actors, fetched_vote = self._fetch_media_detail(media_source, media_id, type_name, detail_cache)
                    if fetched_actors:
                        actors = fetched_actors
                    if not vote and fetched_vote:
                        vote = fetched_vote
            if not name:
                name = title
            if not actors:
                actors = self._parse_actors(text)
            if not vote:
                vote = self._parse_vote(text)
            targets = [username] if username else []
        vote_text = f"{vote:.1f}" if vote > 0 else "N/A"
        now_text = datetime.now(timezone(timedelta(hours=8))).strftime("%Y年%m月%d日 %H:%M")
        data = {
            "thing1": {"value": self._squeeze(name)},
            "thing2": {"value": self._squeeze("、".join(actors[:3]), 20)},
            "character_string4": {"value": vote_text},
            "time6": {"value": now_text},
            "thing5": {"value": remark},
        }
        return remark, targets, data

    def wx_push_pending(self) -> None:
        """后台服务：扫描 outbox 新事件，向已绑定微信的用户推送订阅消息。"""
        if not (self._enabled and self._wx_config_ready()):
            return
        bindings = self._wx_bindings()
        if not bindings:
            return
        try:
            from app.db import Engine
            from app.db.models.outbox import OutboxMessage
            from app.db.models.subscribe import Subscribe

            with Session(Engine) as session:
                cursor = int(self.get_data(self._DATA_CURSOR) or 0)
                if not cursor:
                    max_id = session.execute(select(func.max(OutboxMessage.id))).scalar() or 0
                    self.save_data(self._DATA_CURSOR, int(max_id))
                    logger.info(f"微信直连网关版：微信推送游标初始化为 {max_id}")
                    return
                rows = (
                    session.execute(
                        select(OutboxMessage)
                        .where(
                            OutboxMessage.id > cursor,
                            OutboxMessage.topic.in_(self._PUSH_TOPICS),
                        )
                        .order_by(OutboxMessage.id.asc())
                        .limit(30)
                    )
                    .scalars()
                    .all()
                )
                subs = list(session.execute(select(Subscribe)).scalars().all()) if rows else []
            quotas = self._wx_quotas()
            buffer = self.get_data(self._DATA_TRANSFER_BUFFER) or []
            if not isinstance(buffer, list):
                buffer = []
            detail_cache: Dict[str, Any] = {}
            last_id = cursor

            def deliver(remark: str, targets: List[str], data: Dict[str, Any]) -> None:
                for username in targets:
                    openid = bindings.get(username)
                    if not openid:
                        continue
                    if quotas.get(username, 0) <= 0:
                        logger.debug(f"微信直连网关版：用户 {username} 无订阅消息额度，跳过 {remark}")
                        continue
                    code, errmsg = self._wx_send_subscribe(openid, data)
                    if code == 0:
                        quotas[username] = max(0, quotas.get(username, 0) - 1)
                        logger.info(f"微信直连网关版：已向 {username} 推送微信订阅消息（{remark}），剩余 {quotas[username]} 条")
                    elif code == 43101:
                        quotas[username] = 0
                        logger.warning(f"微信直连网关版：{username} 的订阅消息额度已用尽（43101）")
                    else:
                        logger.error(f"微信直连网关版：推送微信订阅消息失败（{username} / {remark}）：{code} {errmsg}")

            for row in rows:
                last_id = int(row.id)
                try:
                    remark, targets, data = self._build_push_message(row, subs, detail_cache)
                except Exception as error:  # noqa: BLE001
                    logger.error(f"微信直连网关版：解析推送事件失败（id={row.id}）：{error}")
                    continue
                if not targets:
                    continue
                if str(getattr(row, "topic", "") or "") == "transfer.completed":
                    group_key, season, episodes = self._wx_transfer_episode_info(row)
                    group_key = f"{group_key}|targets:{','.join(sorted(targets))}"
                    buffer.append(
                        {
                            "id": int(row.id),
                            "ts": time.time(),
                            "group": group_key,
                            "remark": remark,
                            "targets": targets,
                            "data": data,
                            "season": season,
                            "episodes": episodes,
                        }
                    )
                    continue
                deliver(remark, targets, data)

            if buffer:
                now = time.time()
                grouped: Dict[str, List[Dict[str, Any]]] = {}
                for entry in buffer:
                    if not isinstance(entry, dict):
                        continue
                    grouped.setdefault(str(entry.get("group") or ""), []).append(entry)
                remaining: List[Dict[str, Any]] = []
                for entries in grouped.values():
                    last_ts = max(float(entry.get("ts") or 0) for entry in entries)
                    if now - last_ts >= self._WX_TRANSFER_DELAY:
                        targets = entries[-1].get("targets") or []
                        merged = self._wx_merge_transfer_entries(entries)
                        deliver("入库完成", list(targets), merged)
                    else:
                        remaining.extend(entries)
                self.save_data(self._DATA_TRANSFER_BUFFER, remaining)
            self.save_data(self._DATA_QUOTA, quotas)
            self.save_data(self._DATA_CURSOR, last_id)
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信直连网关版：微信推送服务异常：{error}")

    def auto_signin_tick(self) -> None:
        """定时自动站点签到：命中配置的日期/时间时触发一次本地签到。"""
        if not (self._enabled and self._auto_signin_enabled and self._auto_signin_cron):
            return
        parts = self._auto_signin_cron.split()
        if len(parts) != 5:
            return
        try:
            minute, hour = int(parts[0]), int(parts[1])
        except ValueError:
            return
        dom, month = parts[2], parts[3]
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        if self._auto_signin_date and today != self._auto_signin_date:
            return
        if now.minute != minute or now.hour != hour:
            return
        if dom != "*" and dom != str(now.day):
            return
        if month != "*" and month != str(now.month):
            return
        key = today + " " + now.strftime("%H:%M")
        if self.get_data("auto_signin_last") == key:
            return
        try:
            started, message = _selfservice.signin_start(False)
            self.save_data("auto_signin_last", key)
            self.save_data("auto_signin_result", {"time": key, "started": bool(started), "message": str(message)})
            logger.info(f"微信直连网关版：定时自动签到已触发 {key} ({message})")
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信直连网关版：定时自动签到失败：{error}")

    def get_service(self) -> Optional[List[Dict[str, Any]]]:
        """注册后台服务：微信订阅推送与 ESA/DDNS 自动同步。"""
        services: List[Dict[str, Any]] = []
        try:
            from apscheduler.triggers.interval import IntervalTrigger

            if self.get_state() and self._wx_config_ready():
                services.append({
                    "id": "AgentTrustGateway.WxSubscribePush",
                    "name": "微信直连网关版 - 微信订阅消息推送",
                    "trigger": IntervalTrigger(seconds=15),
                    "func": self.wx_push_pending,
                    "kwargs": {},
                })
            if self.get_state() and self._auto_signin_enabled and self._auto_signin_cron:
                services.append({
                    "id": "AgentTrustGateway.AutoSignIn",
                    "name": "微信直连网关版 - 定时自动站点签到",
                    "trigger": IntervalTrigger(seconds=30),
                    "func": self.auto_signin_tick,
                    "kwargs": {},
                })
            if self.get_state() and self._esa_enabled:
                services.append({
                    "id": "AgentTrustGateway.EsaSync",
                    "name": "微信直连网关版 - ESA/DDNS 自动同步",
                    "trigger": IntervalTrigger(seconds=60),
                    "func": self.esa_sync_tick,
                    "kwargs": {},
                })
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信直连网关版：注册后台服务失败：{error}")
        return services

    _IPV6_PROBE_URL = "http://test6.ustc.edu.cn/results/result.php"
    _IPV6_PROBE_INTERVAL = 600
    _IPV6_STABLE_SECONDS = 600

    @staticmethod
    def _valid_global_ipv6(value: str) -> str:
        """只接受公网可路由的单播 IPv6，拒绝 ULA/link-local/loopback 等地址。"""
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            addr = ipaddress.IPv6Address(text)
        except Exception:
            return ""
        if not addr.is_global or addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast:
            return ""
        return str(addr)

    @staticmethod
    def _derive_ddns_domain(domain: str) -> str:
        """由「网关访问域名」自动派生 ESA 回源用的隐藏子域名（如 gw.example.com -> gw-origin.example.com）。"""
        value = str(domain or "").strip().lower().strip(".")
        if not value:
            return ""
        labels = value.split(".")
        if len(labels) >= 3:
            first = f"{labels[0][:55]}-origin"
            return first + "." + ".".join(labels[1:])
        return "origin." + value

    def _read_ipv6(self) -> str:
        try:
            with open(self._ipv6_file, "r") as f:
                value = f.read().strip().splitlines()[0].strip()
        except Exception:
            return ""
        return self._valid_global_ipv6(value)

    def _probe_public_ipv6(self) -> Tuple[str, str]:
        """从测速站获取当前出口 IPv6（容器经 Docker IPv6 NAT 看到的宿主 IPv6）。"""
        probe = self.get_data("ipv6_probe_state") or {}
        if not isinstance(probe, dict):
            probe = {}
        now = time.time()
        last = float(probe.get("last_probe") or 0)
        if last and now - last < self._IPV6_PROBE_INTERVAL:
            return self._valid_global_ipv6(probe.get("last_ip") or ""), str(probe.get("last_error") or "")
        probe["last_probe"] = now
        try:
            request = urllib.request.Request(
                self._IPV6_PROBE_URL,
                headers={"User-Agent": "Mozilla/5.0 (compatible; MoviePilot-AgentTrust/1.0)"},
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(request, timeout=10) as response:  # noqa: S310
                body = response.read(65536).decode("utf-8", "replace")
            match = re.search(r"您的IP地址是\s*[:：]\s*([0-9a-fA-F:.]+)", body)
            ipv6 = self._valid_global_ipv6(match.group(1).strip(".") if match else "")
            if not ipv6:
                raise RuntimeError("测速站未返回有效 IPv6")
            probe["last_ip"] = ipv6
            probe["last_error"] = ""
            self.save_data("ipv6_probe_state", probe)
            return ipv6, ""
        except Exception as error:  # noqa: BLE001
            probe["last_ip"] = ""
            probe["last_error"] = str(error)[:200]
            self.save_data("ipv6_probe_state", probe)
            return "", str(error)

    def _detect_ipv6(self, state: Optional[Dict[str, Any]] = None, now: Optional[float] = None) -> Tuple[str, str, str]:
        """双通道获取 IPv6（测速站优先、宿主机文件回退），并做稳定性确认。"""
        now = float(now or time.time())
        state = state if isinstance(state, dict) else (self.get_data("esa_state") or {})
        probe = self.get_data("ipv6_probe_state") or {}
        if not isinstance(probe, dict):
            probe = {}
        confirmed = self._valid_global_ipv6(probe.get("confirmed") or state.get("ipv6") or "")
        ip, err = self._probe_public_ipv6()
        # _probe_public_ipv6 会单独保存 last_ip/last_error；重新读取避免旧字典覆盖线路一探测结果
        probe = self.get_data("ipv6_probe_state") or {}
        if not isinstance(probe, dict):
            probe = {}
        candidate, source, note = "", "", ""
        if ip:
            candidate, source = ip, "speedtest"
        else:
            file_ip = self._read_ipv6()
            if file_ip:
                candidate, source, note = file_ip, "file", ("测速站失败，使用宿主文件：" + err) if err else ""
            else:
                note = ("测速站失败且宿主 IPv6 文件不可用：" + err) if err else "未获取到 IPv6"
        if not candidate:
            probe.update({"confirmed": confirmed, "last_source": "none"})
            self.save_data("ipv6_probe_state", probe)
            return confirmed, "none", note
        if not confirmed:
            probe.update({"confirmed": candidate, "pending_ipv6": "", "pending_since": 0, "last_source": source})
            self.save_data("ipv6_probe_state", probe)
            return candidate, source, note
        if candidate == confirmed:
            probe.update({"confirmed": confirmed, "pending_ipv6": "", "pending_since": 0, "last_source": source})
            self.save_data("ipv6_probe_state", probe)
            return confirmed, source, note
        pending = self._valid_global_ipv6(probe.get("pending_ipv6") or "")
        since = float(probe.get("pending_since") or 0)
        if pending == candidate and since > 0:
            if now - since >= self._IPV6_STABLE_SECONDS:
                probe.update({"confirmed": candidate, "pending_ipv6": "", "pending_since": 0, "last_source": source})
                self.save_data("ipv6_probe_state", probe)
                return candidate, source, ((note + "；") if note else "") + "新 IPv6 已稳定确认"
            probe.update({"confirmed": confirmed, "last_source": source})
            self.save_data("ipv6_probe_state", probe)
            return confirmed, source, ((note + "；") if note else "") + f"新 IPv6 {candidate} 待稳定确认（已观察 {int(now - since)} 秒）"
        probe.update({"confirmed": confirmed, "pending_ipv6": candidate, "pending_since": now, "last_source": source})
        self.save_data("ipv6_probe_state", probe)
        return confirmed, source, ((note + "；") if note else "") + f"发现新 IPv6 {candidate}，等待下一次低频确认"

    def _cert_domains(self) -> List[str]:
        """返回需要申请免费证书的域名：只申请对外访问的网关访问域名；隐藏回源子域名仅供 ESA 边缘 HTTP 回源。"""
        domain = str(self._origin_domain or self._ddns_domain or "").strip().lower().rstrip(".")
        return [domain] if domain else []

    def _save_certificate(self, result: Dict[str, Any], domains: List[str]) -> Dict[str, Any]:
        """把证书 PEM 和元数据保存到本地磁盘与插件数据中；不保存私钥（ESA 不导出）。"""
        pem = str(result.get("pem") or "").strip()
        info = result.get("certificate") if isinstance(result.get("certificate"), dict) else {}
        if not pem:
            raise RuntimeError("阿里云 ESA 未返回证书内容")
        cert_dir = str(self._cert_dir or "/config/relay-allinone/certs")
        os.makedirs(cert_dir, mode=0o700, exist_ok=True)
        cert_path = os.path.join(cert_dir, "cert.pem")
        meta_path = os.path.join(cert_dir, "meta.json")
        tmp_path = cert_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(pem)
            if not pem.endswith("\n"):
                f.write("\n")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, cert_path)
        now = time.time()
        record = {
            "ok": True,
            "domains": list(domains),
            "cert_id": str(info.get("Id") or ""),
            "name": str(info.get("Name") or ""),
            "status": str(info.get("Status") or "OK"),
            "common_name": str(info.get("CommonName") or ""),
            "san": str(info.get("SAN") or ""),
            "issuer": str(info.get("Issuer") or ""),
            "issuer_cn": str(info.get("IssuerCN") or ""),
            "type": str(info.get("Type") or "free"),
            "not_before": str(info.get("NotBefore") or ""),
            "not_after": str(info.get("NotAfter") or ""),
            "fingerprint": str(info.get("FingerprintSha256") or ""),
            "days_left": result.get("days_left"),
            "renew_days": int(result.get("renew_days") or self._ssl_renew_days or 30),
            "action": str(result.get("action") or ""),
            "saved_path": cert_path,
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "last_check": now,
            "last_error": "",
            "auto_renew": bool(self._ssl_auto_enabled),
            "note": "ESA 免费证书私钥由阿里云托管，接口仅返回证书公钥内容，无法导出私钥",
        }
        if result.get("message"):
            record["message"] = str(result.get("message"))
        try:
            with open(meta_path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(record, f, ensure_ascii=False, indent=2)
            os.chmod(meta_path + ".tmp", 0o600)
            os.replace(meta_path + ".tmp", meta_path)
        except Exception:
            pass
        self.save_data("ssl_cert", record)
        return record

    def _auto_certificate_tick(self, esa, site_id: str, now: float) -> None:
        """自动申请/续签免费 SSL 证书。"""
        if not self._ssl_auto_enabled or not site_id:
            return
        domains = self._cert_domains()
        if not domains:
            return
        with self._cert_lock:
            record = self.get_data("ssl_cert") or {}
            last_check = float(record.get("last_check") or 0)
            days = record.get("days_left")
            try:
                days_num = int(days) if days is not None else None
            except (TypeError, ValueError):
                days_num = None
            saved_path = str(record.get("saved_path") or "")
            missing_file = not saved_path or not os.path.exists(saved_path)
            if record.get("last_error") and now - last_check < 600:
                return
            due = (
                not record.get("cert_id")
                or missing_file
                or days_num is None
                or days_num <= int(self._ssl_renew_days)
                or now - last_check >= 6 * 3600
            )
            if not due:
                return
            try:
                result = esa.ensure_certificate(
                    site_id,
                    domains,
                    renew_days=self._ssl_renew_days,
                    force=False,
                    auto_renew=True,
                )
                saved = self._save_certificate(result, domains)
                logger.info(
                    "微信直连网关版：免费 SSL 证书同步完成 action=%s days_left=%s not_after=%s domains=%s"
                    % (saved.get("action"), saved.get("days_left"), saved.get("not_after"), ",".join(domains))
                )
            except Exception as error:  # noqa: BLE001
                failed = dict(record)
                failed.update({
                    "last_check": now,
                    "last_error": str(error)[:300],
                    "auto_renew": True,
                })
                try:
                    self.save_data("ssl_cert", failed)
                except Exception:
                    pass
                logger.warning(f"微信直连网关版：免费 SSL 证书自动申请/续签失败：{error}")

    def renew_certificate(self, force: bool = False) -> Dict[str, Any]:
        """手动续签证书；返回统一结果字典。"""
        if not self._esa_enabled:
            return {"success": False, "message": "ESA 自动配置未开启"}
        if not (self._aliyun_ak and self._aliyun_sk):
            return {"success": False, "message": "未配置阿里云 AccessKey ID / Secret"}
        domains = self._cert_domains()
        if not domains:
            return {"success": False, "message": "请先填写 DDNS 域名或回源域名"}
        try:
            from .esa_sync import AliyunESA

            esa = AliyunESA(self._aliyun_ak, self._aliyun_sk)
            site = esa.find_site(self._ddns_domain or self._origin_domain)
            site_id = str(site.get("SiteId") or "")
            if not site_id:
                raise RuntimeError("未找到对应的阿里云 ESA 站点")
            with self._cert_lock:
                result = esa.ensure_certificate(
                    site_id,
                    domains,
                    renew_days=self._ssl_renew_days,
                    force=force,
                    auto_renew=True,
                )
                record = self._save_certificate(result, domains)
            action = str(result.get("action") or "")
            if action == "renewed":
                message = "证书已续签并保存到本地"
            elif action == "applied":
                message = "免费证书申请成功并保存到本地"
            elif action == "existing":
                message = result.get("message") or "当前证书仍有效，已同步到本地"
            elif action == "unchanged":
                message = "证书仍有效，无需续签"
            else:
                message = "证书状态已刷新"
            return {"success": True, "message": message, "data": record}
        except Exception as error:  # noqa: BLE001
            logger.warning(f"微信直连网关版：手动续签证书失败：{error}")
            old = self.get_data("ssl_cert") or {}
            if isinstance(old, dict):
                old.update({"last_check": time.time(), "last_error": str(error)[:300]})
                try:
                    self.save_data("ssl_cert", old)
                except Exception:
                    pass
            return {"success": False, "message": str(error)}

    def _cleanup_if_uninstalled(self) -> None:
        """MP 卸载普通插件时会保留插件数据；延迟确认已从已安装列表移除后清除证书。"""
        time.sleep(4.0)
        try:
            from app.application.configuration import get_configured_system_config
            from app.schemas.types import SystemConfigKey

            installed = get_configured_system_config().get(SystemConfigKey.UserInstalledPlugins) or []
            if self.__class__.__name__ in installed:
                return
            cert_dir = str(self._cert_dir or "/config/relay-allinone/certs")
            if os.path.isdir(cert_dir):
                shutil.rmtree(cert_dir, ignore_errors=True)
            try:
                self.del_data("ssl_cert")
            except Exception:
                try:
                    self.save_data("ssl_cert", {})
                except Exception:
                    pass
            logger.info("微信直连网关版：检测到插件已卸载，已清除本地 SSL 证书与证书数据")
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信直连网关版：卸载清理证书检查失败：{error}")

    def esa_sync_tick(self) -> None:
        """定时双线路获取 IPv6（测速站优先、IPv6 文件回退）；启用 ESA 后即使未填阿里云密钥也先自动检测并展示地址，配置完整后再同步 ESA。"""
        if not (self._enabled and self._esa_enabled):
            return
        state = self.get_data("esa_state") or {}
        if not isinstance(state, dict):
            state = {}
        now = time.time()
        if now - float(state.get("last_attempt") or 0) < 20:
            return
        ipv6, source, note = self._detect_ipv6(state, now)
        if not ipv6:
            error_text = note or "未获取到 IPv6"
            if state.get("error") != error_text or state.get("ipv6_source") != source:
                new_state = dict(state)
                new_state.update({"error": error_text, "last_attempt": now, "ipv6_source": source})
                self.save_data("esa_state", new_state)
            return
        if not (self._aliyun_ak and self._aliyun_sk and (self._ddns_domain or self._origin_domain)):
            new_state = dict(state)
            new_state.update({
                "ipv6": ipv6,
                "ipv6_source": source,
                "detect_note": note,
                "last_attempt": now,
                "error": "",
            })
            if state.get("ipv6") != ipv6 or state.get("ipv6_source") != source or state.get("last_attempt") != now:
                self.save_data("esa_state", new_state)
            return
        try:
            from .esa_sync import AliyunESA

            esa = AliyunESA(self._aliyun_ak, self._aliyun_sk)
            site_id = str(state.get("site_id") or "")
            need_sync = not (
                state.get("ipv6") == ipv6
                and state.get("ok")
                and now - float(state.get("last_ok") or 0) < 3600
            )
            if need_sync:
                result = esa.sync(ipv6, self._ddns_domain, self._origin_domain or self._ddns_domain, self._origin_port)
                result.update({"ok": True, "last_ok": now, "last_attempt": now, "error": "", "ipv6_source": source, "detect_note": note})
                self.save_data("esa_state", result)
                site_id = str(result.get("site_id") or site_id)
                logger.info(f"微信直连网关版：ESA 同步完成（来源 {source}）{result}")
            if self._ssl_auto_enabled and site_id:
                self._auto_certificate_tick(esa, site_id, now)
        except Exception as error:  # noqa: BLE001
            err_state = dict(state)
            err_state.update({"ok": False, "ipv6": ipv6, "last_attempt": now, "error": str(error), "ipv6_source": source})
            self.save_data("esa_state", err_state)
            logger.warning(f"微信直连网关版：ESA 同步失败：{error}")


    def _ipv6_page_component(self) -> Dict[str, Any]:
        """插件页显示当前使用的 IPv6、来源线路，以及两条线路各自获取到的地址。"""
        state = self.get_data("esa_state") or {}
        probe = self.get_data("ipv6_probe_state") or {}
        if not isinstance(state, dict):
            state = {}
        if not isinstance(probe, dict):
            probe = {}
        current = self._valid_global_ipv6(state.get("ipv6") or probe.get("confirmed") or "")
        source = str(state.get("ipv6_source") or probe.get("last_source") or "none").strip().lower()
        source_labels = {"speedtest": "线路一（容器内测速站）", "file": "线路二（IPv6 文件）", "none": "未获取"}
        source_label = source_labels.get(source, "未知")
        badge_color = {"speedtest": "#2563eb", "file": "#d97706", "none": "#6b7280"}.get(source, "#6b7280")
        badge = {"speedtest": "线路一", "file": "线路二", "none": "未获取"}.get(source, "未知")
        line1_ip = self._valid_global_ipv6(probe.get("last_ip") or "")
        line1_error = str(probe.get("last_error") or "").strip()
        line1_text = line1_ip or ("失败：" + line1_error if line1_error else "尚未探测")
        line2_ip = self._read_ipv6()
        line2_text = line2_ip or f"未读取到（{self._ipv6_file}）"
        pending = self._valid_global_ipv6(probe.get("pending_ipv6") or "")
        pending_since = float(probe.get("pending_since") or 0)
        pending_text = ""
        if pending and pending != current:
            pending_text = f"待稳定确认：{pending}" + (f"（已观察 {max(0, int(time.time() - pending_since))} 秒）" if pending_since else "")
        ts = state.get("last_ok") or state.get("last_attempt") or probe.get("last_probe")
        try:
            last_text = datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S") if ts else "-"
        except Exception:
            last_text = "-"
        rows = [
            ("当前使用地址", current or "尚未获取到 IPv6"),
            ("获取线路", source_label),
            ("线路一（测速站）", line1_text),
            ("线路二（IPv6 文件）", line2_text),
            ("最近检测时间", last_text),
        ]
        if pending_text:
            rows.append(("新地址状态", pending_text))
        last_error = str(state.get("error") or "").strip()
        if last_error:
            rows.append(("最近同步错误", last_error))
        rows_html = "".join(
            f'<div style="display:flex;gap:10px;padding:5px 0;border-bottom:1px dashed rgba(120,100,180,.16);font-size:12px;">'
            f'<div style="width:112px;color:#6b7280;flex-shrink:0;">{html.escape(k)}</div>'
            f'<div style="color:#1f2937;word-break:break-all;">{html.escape(str(v))}</div></div>'
            for k, v in rows
        )
        card = (
            '<div style="margin:10px 0 6px;border:1px solid #dbeafe;border-radius:16px;overflow:hidden;background:#fff;box-shadow:0 4px 16px rgba(37,99,235,.08);">'
            '<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:13px 16px;background:linear-gradient(135deg,#eff6ff,#f5f0ff);">'
            '<div><div style="font-size:15px;font-weight:800;color:#1e3a8a;">🌐 IPv6 地址（双线路）</div>'
            '<div style="margin-top:2px;font-size:11px;color:#6b7280;">当前地址及获取线路（线路一优先，失败自动走线路二）</div></div>'
            f'<div style="flex-shrink:0;padding:5px 11px;border-radius:999px;background:{badge_color}18;color:{badge_color};font-size:12px;font-weight:700;">{html.escape(badge)}</div></div>'
            f'<div style="padding:10px 16px 12px;">{rows_html}</div></div>'
        )
        return {"component": "div", "html": card}

    def _cert_page_component(self) -> Dict[str, Any]:
        """生成插件页的免费 SSL 证书状态卡片与手动续签按钮。"""
        record = self.get_data("ssl_cert") or {}
        if not isinstance(record, dict):
            record = {}
        configured = bool(self._aliyun_ak and self._aliyun_sk and (self._ddns_domain or self._origin_domain))
        self._page_nonce = secrets.token_urlsafe(16)
        nonce_json = json.dumps(self._page_nonce)
        days = record.get("days_left")
        try:
            days_num = int(days) if days is not None else None
        except (TypeError, ValueError):
            days_num = None
        last_error = str(record.get("last_error") or "")
        if not configured:
            badge, badge_color = "未配置", "#6b7280"
            summary = "填写阿里云 AccessKey 和网关访问域名后，将自动申请免费 SSL 证书。"
        elif record.get("cert_id"):
            if days_num is not None and days_num <= 0:
                badge, badge_color = "已过期", "#dc2626"
                summary = "证书已过期，请点击右侧按钮手动续签。"
            elif days_num is not None and days_num <= int(self._ssl_renew_days):
                badge, badge_color = "即将到期", "#d97706"
                summary = f"证书将在 {days_num} 天后到期，建议现在续签。"
            else:
                badge, badge_color = "证书有效", "#059669"
                summary = "免费证书已签发并保存到本地，到期前会自动续签。"
        elif last_error:
            badge, badge_color = "申请失败", "#dc2626"
            summary = "自动申请证书失败：" + last_error
        else:
            badge, badge_color = "等待申请", "#d97706"
            summary = "已配置域名，等待后台自动申请免费证书。"
        domains = ", ".join(record.get("domains") or self._cert_domains()) or "-"
        rows = [
            ("证书域名", domains),
            ("有效期至", record.get("not_after") or "-"),
            ("剩余天数", (f"{days_num} 天" if days_num is not None else "-")),
            ("签发机构", record.get("issuer_cn") or record.get("issuer") or "-"),
            ("本地证书", record.get("saved_path") or "尚未保存"),
            ("自动续签", f"开启（提前 {self._ssl_renew_days} 天）" if self._ssl_auto_enabled else "关闭"),
        ]
        rows_html = "".join(
            f'<div style="display:flex;gap:10px;padding:5px 0;border-bottom:1px dashed rgba(120,100,180,.16);font-size:12px;">'
            f'<div style="width:72px;color:#6b7280;flex-shrink:0;">{html.escape(k)}</div>'
            f'<div style="color:#1f2937;word-break:break-all;">{html.escape(str(v))}</div></div>'
            for k, v in rows
        )
        error_html = ""
        if last_error and record.get("cert_id"):
            error_html = f'<div style="margin-top:8px;padding:8px 10px;border-radius:8px;background:#fef2f2;color:#b91c1c;font-size:12px;">最近一次续签/申请错误：{html.escape(last_error)}</div>'
        button_html = ""
        if configured:
            js = (
                "(function(btn){var out=document.getElementById('agenttrust-cert-msg');"
                "if(btn.disabled)return false;btn.disabled=true;var old=btn.innerText;btn.innerText='正在申请/续签，请稍候…';"
                "if(out){out.innerText='正在请求阿里云 ESA，最长可能需要约 1 分钟，请不要关闭页面…';out.style.color='#6b7280';}"
                "fetch('/api/v1/plugin/AgentTrustGateway/cert/renew',{method:'POST',cache:'no-store',headers:{'Content-Type':'application/json'},body:JSON.stringify({nonce:" + nonce_json + "})})"
                ".then(function(r){return r.json();}).then(function(d){"
                "btn.disabled=false;btn.innerText=old;"
                "if(out){out.innerText=(d&&d.success?'✅ ':'❌ ')+((d&&d.message)||'操作完成');out.style.color=(d&&d.success)?'#059669':'#dc2626';}"
                "}).catch(function(e){btn.disabled=false;btn.innerText=old;if(out){out.innerText='请求失败：'+e;out.style.color='#dc2626';}});"
                "return false;})(this)"
            )
            button_html = (
                f'<button type="button" onclick="{html.escape(js, quote=True)}" '
                'style="margin-top:12px;width:100%;padding:10px 14px;border:0;border-radius:10px;background:linear-gradient(135deg,#7c3aed,#4f46e5);color:#fff;font-size:13px;font-weight:700;cursor:pointer;box-shadow:0 4px 12px rgba(79,70,229,.25);">'
                '🔄 立即续签证书</button>'
                '<div id="agenttrust-cert-msg" style="margin-top:8px;font-size:12px;color:#6b7280;min-height:18px;"></div>'
            )
        else:
            button_html = '<div style="margin-top:10px;font-size:12px;color:#6b7280;">配置完成后，此按钮可用于手动续签。</div>'
        note = "说明：ESA 免费证书私钥由阿里云托管，接口只返回证书公钥内容，因此本地保存的是 cert.pem（公钥）和 meta.json，不包含私钥。"
        card = (
            '<div style="margin:10px 0 6px;border:1px solid #e3d9ff;border-radius:16px;overflow:hidden;background:#fff;box-shadow:0 4px 16px rgba(90,70,170,.08);">'
            '<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:13px 16px;background:linear-gradient(135deg,#f5f0ff,#eef6ff);">'
            '<div><div style="font-size:15px;font-weight:800;color:#312e81;">🔐 免费 SSL 证书</div>'
            f'<div style="margin-top:2px;font-size:11px;color:#6b7280;">{html.escape(summary)}</div></div>'
            f'<div style="flex-shrink:0;padding:5px 11px;border-radius:999px;background:{badge_color}18;color:{badge_color};font-size:12px;font-weight:700;">{html.escape(badge)}</div>'
            '</div>'
            f'<div style="padding:10px 16px 12px;">{rows_html}{error_html}{button_html}'
            f'<div style="margin-top:10px;padding:8px 10px;border-radius:8px;background:#f8fafc;color:#64748b;font-size:11px;line-height:1.6;">{html.escape(note)}</div>'
            '</div></div>'
        )
        return {"component": "div", "html": card}

    async def api_cert_renew(self, request: Request) -> Dict[str, Any]:
        """手动续签免费 SSL 证书（插件页按钮携带页面 nonce 调用）。"""
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        nonce = str((payload or {}).get("nonce") or "")
        if not self._page_nonce or not nonce or not secrets.compare_digest(nonce, self._page_nonce):
            return {"success": False, "message": "页面已刷新或授权已失效，请重新打开插件页后再试"}
        return self.renew_certificate(force=False)

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件 API 列表（含手动续签证书按钮接口）。"""
        routes = list(self._get_api_base())
        routes.append({
            "path": "/cert/renew",
            "endpoint": self.api_cert_renew,
            "methods": ["POST"],
            "allow_anonymous": True,
            "summary": "手动续签免费 SSL 证书（插件页按钮）",
        })
        return routes

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """返回插件配置表单（ESA 板块按开关条件显示）。"""
        form, defaults = self._get_form_base()
        defaults.update({
            "esa_enabled": False,
            "aliyun_access_key_id": "",
            "aliyun_access_key_secret": "",
            "gateway_domain": self._origin_domain,
            "origin_port": 3000,
            "ipv6_file": "/config/relay-allinone-host-ipv6.txt",
            "ssl_auto_enabled": True,
            "ssl_renew_days": 30,
            "auto_signin_enabled": False,
            "auto_signin_date": "",
            "auto_signin_time": "08:00",
        })
        if form and isinstance(form[0], dict) and form[0].get("component") == "VForm":
            content = form[0].setdefault("content", [])
            content.append({
                "component": "VRow",
                "content": [
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [{
                            "component": "VSwitch",
                            "props": {
                                "model": "auto_signin_enabled",
                                "label": "定时自动站点签到",
                                "hint": "开启后按下面日期时间自动执行站点签到",
                                "persistent-hint": True,
                            },
                        }],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [{
                            "component": "VTextField",
                            "props": {
                                "model": "auto_signin_date",
                                "label": "自动签到日期（留空=每天）",
                                "type": "date",
                                "hint": "留空表示每天执行；选择日期后仅在当天执行一次",
                                "persistent-hint": True,
                            },
                        }],
                    },
                    {
                        "component": "VCol",
                        "props": {"cols": 12, "md": 4},
                        "content": [{
                            "component": "VTextField",
                            "props": {
                                "model": "auto_signin_time",
                                "label": "自动签到时间",
                                "type": "time",
                                "hint": "保存后自动转换为 cron 表达式执行",
                                "persistent-hint": True,
                            },
                        }],
                    },
                ],
            })
            content.append({
                "component": "VRow",
                "content": [{
                    "component": "VCol",
                    "props": {"cols": 12, "md": 6},
                    "content": [{
                        "component": "VSwitch",
                        "props": {
                            "model": "esa_enabled",
                            "label": "启用 ESA 自动配置（默认关闭）",
                            "hint": "打开后立即显示阿里云 AccessKey、网关访问域名、回源端口、自动证书等配置；关闭后隐藏且不运行任何 ESA 功能",
                            "persistent-hint": True,
                        },
                    }],
                }],
            })

            def field(model, label, placeholder="", field_type="text", hint=None):
                props = {"model": model, "label": label, "placeholder": placeholder, "type": field_type, "show": "esa_enabled"}
                if hint:
                    props["hint"] = hint
                    props["persistent-hint"] = True
                return {"component": "VCol", "props": {"cols": 12, "md": 6, "show": "esa_enabled"}, "content": [{"component": "VTextField", "props": props}]}

            def esw(model, label, hint):
                return {"component": "VCol", "props": {"cols": 12, "md": 6, "show": "esa_enabled"}, "content": [{"component": "VSwitch", "props": {"model": model, "label": label, "hint": hint, "persistent-hint": True, "show": "esa_enabled"}}]}

            content.append({
                "component": "VRow",
                "props": {"show": "esa_enabled"},
                "content": [
                    field("aliyun_access_key_id", "阿里云 AccessKey ID", "LTAI..."),
                    field("aliyun_access_key_secret", "阿里云 AccessKey Secret", "填写后自动配置 ESA/DDNS", "password"),
                    field("gateway_domain", "网关访问域名", "mp.example.com", "text", "小程序访问网关使用的域名；绑定/回源与证书统一使用这个域名（只需填一个）"),
                    field("origin_port", "回源端口", "3000", "text", "MoviePilot 对外端口，默认 3000"),
                    field("ipv6_file", "线路二 IPv6 文件", "/config/relay-allinone-host-ipv6.txt", "text", "线路一（容器内测速站）失败时才读取此文件作为回退；默认路径一般不用改"),
                    field("ssl_renew_days", "证书提前续签天数", "30", "number", "证书到期前多少天自动申请续签（1-90，建议 30）"),
                    esw("ssl_auto_enabled", "自动申请 / 自动续签免费 SSL 证书", "使用上方「网关访问域名」自动创建 ESA 解析/回源并申请免费证书"),
                ],
            })
            content.append({
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "show": "esa_enabled",
                    "text": "ESA 自动配置：只需填写阿里云 AccessKey ID/Secret 和「网关访问域名」。插件会自动派生隐藏回源子域名并维护 AAAA/CNAME 解析与回源规则，同时为该访问域名申请免费 SSL 证书。IPv6 采用双线路：线路一优先容器内每 10 分钟从测速站获取当前出口 IPv6，失败时回退线路二（IPv6 文件）；当前地址与实际使用的线路会显示在插件页 IPv6 卡片中。新地址需连续两次观察一致（≥10 分钟）才切换，过滤临时地址轮换。证书公钥保存到本地 /config/agenttrust-gateway/certs，私钥由阿里云 ESA 托管；插件卸载时会自动删除本地证书。",
                },
            })
        return form, defaults

    def get_page(self) -> Optional[List[dict]]:
        """返回插件详情页；开启 ESA 时追加免费证书状态卡片。"""
        comps = list(self._get_page_base() or [])
        if self._enabled and self._esa_enabled:
            comps.append(self._ipv6_page_component())
            comps.append(self._cert_page_component())
        return comps

    # ------------------------------------------------------------------
    # 表单与详情页
    # ------------------------------------------------------------------

    @staticmethod
    def _user_items() -> List[Dict[str, str]]:
        """读取 MoviePilot 本地用户并构造表单选项。"""
        try:
            from app.db.oper.user import UserOper

            users = UserOper().list() or []
        except Exception as error:  # noqa: BLE001
            logger.error(f"微信直连网关版：读取用户列表失败：{error}")
            return []
        items: List[Dict[str, str]] = []
        for user in users:
            if getattr(user, "account_type", "local") != "local":
                continue
            tag = "管理员" if getattr(user, "is_superuser", False) else "普通用户"
            items.append({"title": f"{user.name}（{tag}）", "value": str(user.name)})
        return items

    def _get_form_base(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """返回插件基础配置表单与默认配置。"""
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                            "hint": "启用后插件生效；智能助手权限由 MoviePilot 用户管理统一控制",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                            "component": "VAlert",
                                            "props": {
                                                "type": "info",
                                                "variant": "tonal",
                                                "text": "智能助手权限统一在 MoviePilot 用户管理 → 用户权限 → 智能助手 中设置；超级管理员始终可用。",
                                            },
                                        }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "wechat_appid",
                                            "label": "微信小程序 AppID",
                                            "hint": "用于订阅消息推送，留空则不推送",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "wechat_appsecret",
                                            "label": "微信小程序 AppSecret",
                                            "type": "password",
                                            "hint": "仅保存在插件配置中，用于换取 access_token 与 openid",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 8},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "wechat_template_id",
                                            "label": "订阅消息模板 ID",
                                            "hint": "微信订阅消息模板（新电视剧订阅通知）",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "wechat_state",
                                            "label": "跳转版本",
                                            "hint": "体验版选 trial，正式发布后改 formal",
                                            "persistent-hint": True,
                                            "items": [
                                                {"title": "开发版（developer）", "value": "developer"},
                                                {"title": "体验版（trial）", "value": "trial"},
                                                {"title": "正式版（formal）", "value": "formal"},
                                            ],
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "trusted_users": [],
            "wechat_appid": "",
            "wechat_appsecret": "",
            "wechat_template_id": "",
            "wechat_state": "trial",
        }

    def _get_page_base(self) -> Optional[List[dict]]:
        """返回插件基础详情页，展示当前授信用户名单与微信推送状态。"""
        if not self._enabled:
            return [
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "variant": "tonal",
                        "text": "插件未启用。",
                    },
                }
            ]
        names = "、".join(self._trusted) if self._trusted else "（暂无）"
        bindings = self._wx_bindings() if self._wx_config_ready() else {}
        quotas = self._wx_quotas()
        bound_text = "、".join(f"{name}（剩余 {quotas.get(name, 0)} 条）" for name in bindings) or "（暂无绑定）"
        push_text = (
            f"微信推送已配置：模板 {self._wx_tpl}，跳转版本 {self._wx_state}；已绑定用户：{bound_text}"
            if self._wx_config_ready()
            else "微信推送未配置：请填写小程序 AppID / AppSecret / 订阅消息模板 ID。"
        )
        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": "智能助手权限统一由 MoviePilot 用户管理 → 用户权限 → 智能助手 控制。",
                },
            },
            {
                "component": "VAlert",
                "props": {
                    "type": "success",
                    "variant": "tonal",
                    "text": "插件 /check 会实时读取官方 permissions.agent；超级管理员始终可用。",
                },
            },
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": push_text,
                },
            },
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": self._auto_signin_page_text(),
                },
            },
        ]

    def _auto_signin_page_text(self) -> str:
        """生成详情页定时签到状态文字。"""
        if self._auto_signin_enabled and self._auto_signin_cron:
            date_text = self._auto_signin_date or "每天"
            text = f"定时自动签到：{date_text} {self._auto_signin_time} 执行（cron: {self._auto_signin_cron}）"
            last = self.get_data("auto_signin_result")
            if isinstance(last, dict) and last.get("time"):
                text += f"；最近触发：{last.get('time')}（{last.get('message')}）"
            return text
        if self._auto_signin_enabled:
            return "定时自动签到配置无效：请检查执行日期与时间格式。"
        return "定时自动签到：未开启"

    def stop_service(self) -> None:
        """停止插件后台服务；卸载后延迟清理本地证书。"""
        try:
            threading.Thread(target=self._cleanup_if_uninstalled, daemon=True).start()
        except Exception:
            pass
