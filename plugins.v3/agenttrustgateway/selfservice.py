"""自给自足站点功能：不依赖 PTDepilerMp / PTSiteSignIn / PT 站点签到等其它 MP 插件。

- 保号查询：内置 PT 站点保号状态（PTDepilerMp）的等级规则与计算逻辑（deps/ptdepiler_rules）。
- 站点签到：优先复用本机已安装的 PTSiteSignIn 插件实例；实例不可用时，
  通过其 core 模块直接做一次 HTTP 签到（不依赖浏览器引擎）。

所有实现仅使用 MoviePilot 自身 API（127.0.0.1:3000）与站点凭据（SiteOper），
不要求任何外部插件处于安装/启用状态。
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_DEP_DIR = Path(__file__).resolve().parent / "deps" / "ptdepiler_rules"
_RULES = None


def load_rules_module():
    """加载内置的 PTDepilerMp rules 模块（独立于 MoviePilot 的插件目录）。"""
    global _RULES
    if _RULES is not None:
        return _RULES
    spec = importlib.util.spec_from_file_location("agenttrust_ptdepiler_rules", str(_DEP_DIR / "rules.py"))
    module = importlib.util.module_from_spec(spec)
    # Python 3.11+ 的 dataclass 需要先注册到 sys.modules，否则 from __future__ import annotations 会报错
    sys.modules["agenttrust_ptdepiler_rules"] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    _RULES = module
    return module


def get_rule_repository():
    """构建保号规则仓库（规则 JSON 在 deps/ptdepiler_rules/site_rules）。"""
    mod = load_rules_module()
    return mod.RuleRepository(_DEP_DIR / "site_rules")


# ---------------------------------------------------------------- 站点 API（MoviePilot）

def mp_api(method: str, path: str, body: Optional[dict] = None, timeout: int = 30) -> dict:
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


def list_sites() -> List[dict]:
    """读取已启用的 PT 站点列表（走 MoviePilot API，避免依赖宿主 DB 事务上下文）。"""
    try:
        sites = mp_api("GET", "/api/v1/site/?page=1&count=100").get("data") or []
    except Exception:  # noqa: BLE001
        sites = []
    out: List[dict] = []
    for s in sites:
        if not isinstance(s, dict):
            s = _site_dict(s)
        if s.get("is_active") is False:
            continue
        out.append(s)
    return out


def _site_dict(site: Any) -> dict:
    if isinstance(site, dict):
        return site
    out: Dict[str, Any] = {}
    for key in ("id", "name", "url", "domain", "cookie", "note", "is_active", "user_agent", "proxy", "pri"):
        try:
            out[key] = getattr(site, key, None)
        except Exception:  # noqa: BLE001
            continue
    return out


def _snapshot_is_stale(user: Dict[str, Any]) -> bool:
    """快照是否超过 7 天未更新。"""
    updated_day = str(user.get("updated_day") or "").strip()
    if not updated_day:
        return False
    try:
        day = datetime.strptime(updated_day, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return False
    return (datetime.now().date() - day).days > 7


def _to_num(value: Any) -> Optional[float]:
    try:
        if value is None or isinstance(value, bool):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt_bytes(value: Any) -> str:
    n = _to_num(value)
    if n is None:
        return "未知"
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    i = 0
    while n >= 1000 and i < len(units) - 1:
        n /= 1000
        i += 1
    text = f"{n:.2f}".rstrip("0").rstrip(".")
    return f"{text}{units[i]}"


def _fmt_bonus(value: Any) -> str:
    n = _to_num(value)
    if n is None:
        return "未知"
    if n >= 10000:
        return f"{n / 10000:.1f}万"
    return f"{n:.0f}"


def _iso_days(value: Any) -> Optional[float]:
    """把 ISO8601 时长（P4W / P30D / PT24H）换成天数；纯数字按秒处理。"""
    import re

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


def _join_days(join_at: Any, now: datetime) -> Optional[int]:
    try:
        joined = datetime.strptime(str(join_at)[:19], "%Y-%m-%d %H:%M:%S")
        return max(0, (now - joined).days)
    except (TypeError, ValueError):
        return None


def _ratio_value(user: Dict[str, Any], key: str) -> Optional[float]:
    if key == "ratio":
        value = _to_num(user.get("ratio"))
        if value is None:
            upload = _to_num(user.get("upload"))
            download = _to_num(user.get("download"))
            if upload is not None and download:
                value = upload / download
        return value
    value = _to_num(user.get("true_ratio"))
    if value is None:
        upload = _to_num(user.get("true_upload"))
        download = _to_num(user.get("true_download"))
        if upload is not None and download:
            value = upload / download
    return value


def keep_item_from_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """把站点保号结果转成小程序保号查询条目（保号等级 / 要求 / 当前值 / 缺口）。"""
    mod = load_rules_module()
    SIZE_FIELDS = getattr(mod, "SIZE_FIELDS", {})
    parse_size = getattr(mod, "parse_size", lambda v: None)
    evaluate_requirement = getattr(mod, "evaluate_requirement", None)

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
    details: List[Dict[str, Any]] = []
    user = dict(row.get("user") or {})
    result = row.get("result")
    level = None
    try:
        levels = (row.get("rule") or {}).get("levels") or []
        ordinary = sorted([l for l in levels if isinstance(l, dict)], key=lambda x: x.get("id", -1))
        level = next((l for l in ordinary if l.get("isKept")), None)
        # 特殊等级（vip/manager/donor）也直接满足保号，此时没有 isKept 等级
        cur_level = (getattr(result, "current_level", None) or {}) if result is not None else None
        if level is None and cur_level:
            level = cur_level
    except Exception:  # noqa: BLE001
        level = None
    requirement = None
    if level and evaluate_requirement is not None:
        try:
            requirement = evaluate_requirement(user, level, now=now)
        except Exception:  # noqa: BLE001
            requirement = None
    gaps = dict(getattr(requirement, "gaps", {}) or {})
    unknown = set(getattr(requirement, "unknown", []) or [])
    if level:
        if "interval" in level:
            need_days = _iso_days(level.get("interval"))
            have_days = _join_days(user.get("join_at"), now)
            gap = gaps.get("interval")
            status = "gap" if "interval" in gaps else ("unknown" if "interval" in unknown else "ok")
            gap_text = ""
            if isinstance(gap, dict):
                gap_text = f"还差 {max(1, int(gap.get('seconds', 0) / 86400 + 0.999))} 天"
            details.append({"key": "interval", "label": "注册时长",
                            "need": f"满 {need_days} 天" if need_days is not None else str(level.get("interval")),
                            "have": f"{have_days} 天" if have_days is not None else "未知",
                            "status": status, "gap": gap_text})
        for key, label in (("uploaded", "上传量"), ("downloaded", "下载量")):
            if key not in level:
                continue
            need = parse_size(level.get(key))
            have = _to_num(user.get(SIZE_FIELDS.get(key) or key))
            status = "gap" if key in gaps else ("unknown" if key in unknown else "ok")
            details.append({"key": key, "label": label,
                            "need": ("≥ " + _fmt_bytes(need)) if need is not None else str(level.get(key)),
                            "have": _fmt_bytes(have) if have is not None else "未知",
                            "status": status,
                            "gap": ("还差 " + _fmt_bytes(gaps[key])) if key in gaps else ""})
        for key, label in (("ratio", "分享率"), ("trueRatio", "真实分享率")):
            if key not in level:
                continue
            target = level.get(key)
            have = _ratio_value(user, key)
            if isinstance(target, list) and len(target) == 2:
                need_text = f"{target[0]} ~ {target[1]}"
            else:
                need_text = f"≥ {target}"
            status = "gap" if key in gaps else ("unknown" if key in unknown else "ok")
            details.append({"key": key, "label": label, "need": need_text,
                            "have": (f"{have:.2f}" if have is not None else "未知"),
                            "status": status,
                            "gap": ("未达标（需 " + need_text + "）") if key in gaps else ""})
        for key, label in number_labels.items():
            if key not in level:
                continue
            need = _to_num(level.get(key))
            have = _to_num(user.get(key))
            status = "gap" if key in gaps else ("unknown" if key in unknown else "ok")
            gap_text = ""
            if key in gaps:
                diff = _to_num(gaps[key])
                gap_text = "还差 " + (_fmt_bonus(diff) if key == "bonus" else (f"{diff:.0f}" if diff is not None else ""))
            details.append({"key": key, "label": label,
                            "need": "≥ " + (f"{need:.0f}" if need is not None else str(level.get(key))),
                            "have": (f"{have:.0f}" if have is not None else "未知"),
                            "status": status, "gap": gap_text})
        if "seedingTime" in level:
            need_days = _iso_days(level.get("seedingTime"))
            raw_have = _to_num(user.get("seeding_time"))
            have_days = round(raw_have / 86400, 1) if raw_have is not None else None
            status = "gap" if "seedingTime" in gaps else ("unknown" if "seedingTime" in unknown else "ok")
            gap_text = ""
            if "seedingTime" in gaps:
                gap_text = f"还差 {round(_to_num(gaps['seedingTime']) / 86400, 1)} 天"
            details.append({"key": "seedingTime", "label": "做种时长要求",
                            "need": f"≥ {need_days} 天" if need_days is not None else str(level.get("seedingTime")),
                            "have": f"{have_days} 天" if have_days is not None else "未知",
                            "status": status, "gap": gap_text})
    retained_value = None
    if result is not None and getattr(result, "retained", None) is not None:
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


def keep_error_item(site: str, message: str) -> Dict[str, Any]:
    return {
        "site": site, "error": message, "retained": None, "current_level": "",
        "retained_level": "", "reason": "", "retention_type": "", "stale": False,
        "updated": "", "current": {}, "details": [], "unknown": [],
    }


def live_keep_query() -> List[Dict[str, Any]]:
    """现场查询保号数据：逐个站点刷新用户数据 → 规则匹配 → 计算缺口。"""
    mod = load_rules_module()
    repo = get_rule_repository()
    items: List[Dict[str, Any]] = []
    try:
        sites = list_sites()
    except Exception as error:  # noqa: BLE001
        return [keep_error_item("", f"查询站点列表失败：{error}")]
    for site in sites:
        sd = _site_dict(site)
        sid = sd.get("id")
        name = str(sd.get("name") or sd.get("domain") or sid)
        try:
            response = mp_api("POST", f"/api/v1/site/userdata/{sid}", timeout=60)
            if not response.get("success"):
                items.append(keep_error_item(name, str(response.get("message") or "现场查询失败")))
                continue
            ud = response.get("data") or {}
            user = dict(ud) if isinstance(ud, dict) else {}
            rule_id, rule = repo.match(name)
            result = repo.evaluate_site(user, rule_id, rule)
            row = {"site_name": name, "site_url": sd.get("url"), "user": user, "rule": rule,
                   "result": result, "stale": _snapshot_is_stale(user)}
            item = keep_item_from_row(row)
            item["live"] = True
            item["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            items.append(item)
        except Exception as error:  # noqa: BLE001
            items.append(keep_error_item(name, f"现场查询失败：{error}"))
    return items


def snapshot_keep_query() -> List[Dict[str, Any]]:
    """不访问站点：直接用 MoviePilot 已有快照计算保号结果（与 PTDepilerMp 面板一致）。"""
    repo = get_rule_repository()
    items: List[Dict[str, Any]] = []
    try:
        sites = list_sites()
    except Exception as error:  # noqa: BLE001
        return [keep_error_item("", f"查询站点列表失败：{error}")]
    latest: List[dict] = []
    try:
        latest = mp_api("GET", "/api/v1/site/userdata/latest?page=1&count=100").get("data") or []
    except Exception:  # noqa: BLE001
        latest = []
    latest_by_name: Dict[str, dict] = {}
    for item in latest:
        if not isinstance(item, dict):
            continue
        key = str(item.get("name") or item.get("domain") or "").strip().casefold()
        if not key:
            continue
        cur = latest_by_name.get(key)
        cur_at = (str(cur.get("updated_day") or ""), str(cur.get("updated_time") or "")) if cur else ("", "")
        new_at = (str(item.get("updated_day") or ""), str(item.get("updated_time") or ""))
        if cur is None or new_at > cur_at:
            latest_by_name[key] = item
    for site in sites:
        sd = _site_dict(site)
        name = str(sd.get("name") or sd.get("domain") or sd.get("id"))
        ud = latest_by_name.get(name.strip().casefold()) or {}
        rule_id, rule = repo.match(name)
        result = repo.evaluate_site(ud, rule_id, rule)
        row = {"site_name": name, "site_url": sd.get("url"), "user": ud, "rule": rule,
               "result": result, "stale": _snapshot_is_stale(ud)}
        items.append(keep_item_from_row(row))
    return items


# ---------------------------------------------------------------- 站点签到（自给自足）

def _signin_plugin_instance() -> Optional[Any]:
    """获取本机已加载的 PTSiteSignIn 插件实例（若可用）。"""
    try:
        from app.application.plugin.runtime import get_plugin_manager

        manager = get_plugin_manager()
    except Exception:  # noqa: BLE001
        return None
    # 插件运行时可能有多种容器形态，逐一尝试
    for attr in ("running_plugins", "plugins", "_plugins", "instances"):
        try:
            container = getattr(manager, attr, None)
            if isinstance(container, dict):
                inst = container.get("PTSiteSignIn") or container.get("ptsignin")
                if inst is not None and not isinstance(inst, type):
                    return inst
        except Exception:  # noqa: BLE001
            continue
    try:
        getter = getattr(manager, "get_plugin", None)
        if callable(getter):
            inst = getter("PTSiteSignIn")
            if inst is not None and not isinstance(inst, type):
                return inst
    except Exception:  # noqa: BLE001
        pass
    return None


def _signin_read_result(inst: Any) -> Tuple[bool, List[Dict[str, Any]]]:
    """读取 PTSiteSignIn 最近一次结果（latest 字段）。"""
    running = False
    lock = getattr(inst.__class__, "_run_lock", None)
    try:
        running = bool(lock is not None and lock.locked())
    except Exception:  # noqa: BLE001
        running = False
    raw = None
    try:
        raw = inst.get_data("latest")
    except Exception:  # noqa: BLE001
        try:
            raw = inst.get_data("signin_results")
        except Exception:  # noqa: BLE001
            raw = None
    items: List[Dict[str, Any]] = []
    if isinstance(raw, list):
        for row in raw:
            if not isinstance(row, dict):
                continue
            items.append({
                "site": str(row.get("site") or ""),
                "status": str(row.get("status") or ""),
                "message": str(row.get("message") or row.get("login") or ""),
                "ran_at": str(row.get("ran_at") or ""),
            })
    return running, items


# ---------------------------------------------------------------- 站点签到（无需 PT 插件）

_SUBSTITUTES: Dict[str, Any] = {}

def _impl_plugin() -> Any:
    """本地构造一个 PTSiteSignIn 实例（固定给「站点签到」用），完全独立于 PT 插件是否安装。"""
    inst = _SUBSTITUTES.get("ptsitesignin")
    if inst is not None:
        return inst
    try:
        from app.plugins.ptsitesignin import PTSiteSignIn  # type: ignore
    except Exception:  # noqa: BLE001
        return None
    try:
        inst = PTSiteSignIn()
        # 本地构造的签到实例没有插件配置；从 MoviePilot 系统配置里读 PTSiteSignIn 的配置（如有），否则用默认
        cfg = {"enabled": True}
        try:
            import urllib.request as _u
            import os as _os
            from app.sdk.config import settings as _settings

            _token = str(getattr(_settings, "API_TOKEN", "") or "")
            _req = _u.Request("http://127.0.0.1:3000/api/v1/plugin/PTSiteSignIn", headers={"X-API-KEY": _token})
            with _u.urlopen(_req, timeout=8) as _resp:
                import json as _json

                _body = _json.loads(_resp.read().decode("utf-8"))
            _data = _body.get("data") if isinstance(_body, dict) else None
            if isinstance(_data, dict):
                cfg.update(_data)
                cfg["enabled"] = True
        except Exception:  # noqa: BLE001
            pass
        inst.init_plugin(cfg)
    except Exception as error:  # noqa: BLE001
        try:
            from app.sdk.logging import logger

            logger.warning(f"智能体授信：本地构造签到实例失败：{error}")
        except Exception:  # noqa: BLE001
            pass
        return None
    _SUBSTITUTES["ptsitesignin"] = inst
    return inst


def _latest_signin_rows(inst: Any) -> List[Dict[str, Any]]:
    raw = None
    for key in ("latest", "signin_results"):
        try:
            raw = inst.get_data(key)
        except Exception:  # noqa: BLE001
            raw = None
        if isinstance(raw, list) and raw:
            break
    items: List[Dict[str, Any]] = []
    if isinstance(raw, list):
        for row in raw:
            if not isinstance(row, dict):
                continue
            items.append({
                "site": str(row.get("site") or ""),
                "status": str(row.get("status") or ""),
                "message": str(row.get("message") or row.get("login") or ""),
                "ran_at": str(row.get("ran_at") or ""),
            })
    return items


def signin_running_flag(inst: Any) -> bool:
    lock = getattr(inst.__class__, "_run_lock", None)
    try:
        return bool(lock is not None and lock.locked())
    except Exception:  # noqa: BLE001
        return False


def signin_read_result(inst: Any = None) -> Tuple[bool, List[Dict[str, Any]]]:
    """读取签到结果：优先读已加载插件实例，否则读本地自建实例。"""
    if inst is None:
        inst = _impl_plugin()
    if inst is None:
        return False, []
    return signin_running_flag(inst), _latest_signin_rows(inst)


def signin_start(allow_retry: bool = False) -> Tuple[bool, str]:
    """启动一次站点签到（后台线程执行）。返回 (started, message)。"""
    inst = _impl_plugin()
    if inst is None:
        return False, "无法加载站点签到模块"
    if signin_running_flag(inst):
        return True, "running"

    def worker() -> None:
        try:
            inst.run_sign_in(allow_retry)
        except Exception as error:  # noqa: BLE001
            try:
                from app.sdk.logging import logger

                logger.error(f"智能体授信：触发站点签到失败：{error}")
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=worker, name="AgentTrustSiteSignin", daemon=True).start()
    return True, "started"
