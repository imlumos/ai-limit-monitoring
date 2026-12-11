"""Grok Build（原 Cursor）用量。手填 Cookie 优先，也支持旧版桌面和统一版 CLI 登录。

【凭据来源】
  1) 用户手填的 Cookie(可选):整段 "Cookie:" 请求头,或只填 WorkosCursorSessionToken 的值;
  2) 留空 → 读旧版客户端存储的明文登录状态:
     <配置目录>/Cursor/User/globalStorage/state.vscdb 的 ItemTable['cursorAuth/accessToken'](JWT),
     拼成 WorkosCursorSessionToken=<userId>%3A%3A<accessToken>,userId = JWT sub 最后一个 "|" 之后的部分。
  3) 桌面登录不可用时，读取 Grok Build 统一版 CLI 的 cursor::session，
     使用 DashboardService 查询用量和套餐周期（协议参考 usage-monitor）。
  token 由对应客户端管理，本程序只读登录状态。

【响应】金额字段单位是美分;*PercentUsed 已经是 0~100 的百分比。

【Grok Bot 周额度】(内部叫 "Sand")POST /api/dashboard/get-sand-usage-status,body {}。
  usagePercent 同样已是百分比;nextResetTimestampUtc 是每周重置时间(ISO)。
  这个接口是附加信息:失败/超时只丢掉这一档,不影响 Cursor 本身的用量。
  isUnified=true(统一套餐,Cursor 与 Grok 共用每周池)时,这一档取代月度套餐和 Auto/API 档。
"""
from datetime import datetime, timezone
import base64
import json
import logging
import math
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from api._http import get_json, post_json
from api.models import (QuotaSnapshot, QuotaTier, KIND_PERCENT, KIND_MONEY,
                        TIER_CREDITS, TIER_MONTHLY, TIER_WEEKLY_LIMIT,
                        DeterministicError, TransientFetchError)
from api.provider_base import QuotaProvider, CredentialField, ProviderError, CATEGORY_CUSTOM
from api.registry import register
from api.time_utils import format_reset_time_iso, format_reset_time_seconds

logger = logging.getLogger(__name__)

USAGE_SUMMARY_URL = "https://cursor.com/api/usage-summary"
SAND_USAGE_URL = "https://cursor.com/api/dashboard/get-sand-usage-status"
SAND_TIMEOUT = 5.0
_DASHBOARD_API = "https://api2.cursor.sh/aiserver.v1.DashboardService"
_CLI_USAGE_URL = f"{_DASHBOARD_API}/GetCurrentPeriodUsage"
_CLI_PLAN_URL = f"{_DASHBOARD_API}/GetPlanInfo"
_CLI_LOGIN_HINT = "请在 Grok Build 统一版 CLI 运行 grok login，完成登录后刷新"
SESSION_COOKIE = "WorkosCursorSessionToken"
_ENCRYPTED_TOKEN_PREFIX = "cursor-safe-storage:"
_USER_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

_PLAN_NAMES = {"free": "Free", "pro": "Pro", "pro_plus": "Pro+", "ultra": "Ultra",
               "business": "Business", "enterprise": "Enterprise"}


def _state_db_candidates() -> List[Path]:
    """各系统 Cursor 客户端 state.vscdb 的位置(Windows / macOS / Linux)。"""
    home = Path.home()
    paths = []
    if os.environ.get("APPDATA"):
        paths.append(Path(os.environ["APPDATA"]))
    paths.append(home / "Library" / "Application Support")
    paths.append(Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config"))
    return [p / "Cursor" / "User" / "globalStorage" / "state.vscdb" for p in paths]


def _read_local_token() -> Optional[str]:
    for db in _state_db_candidates():
        if not db.exists():
            continue
        try:
            con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.25)
            try:
                row = con.execute("SELECT value FROM ItemTable "
                                  "WHERE key = 'cursorAuth/accessToken' LIMIT 1").fetchone()
            finally:
                con.close()
        except sqlite3.Error as e:
            logger.warning("[cursor] 读取本地登录状态失败(%s)", type(e).__name__)
            continue
        if row and isinstance(row[0], str) and row[0].strip():
            return row[0].strip()
    return None


def _read_cli_session() -> Optional[str]:
    grok_home = Path(os.environ.get("GROK_HOME") or Path.home() / ".grok")
    try:
        auth = json.loads((grok_home / "auth.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entry = auth.get("cursor::session") if isinstance(auth, dict) else None
    token = entry.get("key") if isinstance(entry, dict) else None
    if isinstance(token, str) and re.fullmatch(r"[!-~]+", token):
        return token
    return None


def _jwt_payload(token: str) -> dict:
    try:
        part = token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return payload if isinstance(payload, dict) else {}
    except (IndexError, ValueError):
        return {}


def _cookie_from_token(token: str) -> Tuple[Optional[str], Optional[str]]:
    """本地 JWT → (Cookie 头, 错误提示)。"""
    payload = _jwt_payload(token)
    user_id = str(payload.get("sub", "")).split("|")[-1]
    if not _USER_ID_RE.match(user_id):
        return None, "无法读取本机 Grok Build 登录状态，请填写网页 Cookie"
    exp = payload.get("exp")
    if isinstance(exp, (int, float)) and exp <= time.time() + 60:
        return None, "本机 Grok Build 登录已过期，请重新登录客户端或填写网页 Cookie"
    return f"{SESSION_COOKIE}={user_id}%3A%3A{token}", None


def _cookie_from_manual(text: str) -> str:
    """手填内容:带 "=" 当整段 Cookie 头(可带 "Cookie:" 前缀),否则当会话 cookie 的值。"""
    text = text.strip()
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    return text if "=" in text else f"{SESSION_COOKIE}={text}"


def _num(v) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _plan_percent(plan: dict) -> Optional[float]:
    """套餐已用%:totalPercentUsed → auto/api 平均 → 单项 → used/limit(与 CodexBar 同序)。"""
    total = _num(plan.get("totalPercentUsed"))
    if total is not None:
        return total
    auto, api = _num(plan.get("autoPercentUsed")), _num(plan.get("apiPercentUsed"))
    if auto is not None and api is not None:
        return (auto + api) / 2
    if api is not None or auto is not None:
        return api if api is not None else auto
    used, limit = _num(plan.get("used")), _num(plan.get("limit"))
    if used is not None and limit:
        return used / limit * 100
    return None


def _clamp(p: float) -> float:
    return max(0.0, min(100.0, p))


def _cli_number(value) -> Optional[float]:
    # Connect JSON 可用字符串承载数字，尤其是 64 位时间戳。
    try:
        number = float(value) if isinstance(value, str) else _num(value)
    except ValueError:
        return None
    return number if number is not None and math.isfinite(number) else None


def _cli_reset_time(value) -> Optional[str]:
    number = _cli_number(value)
    if number is not None:
        seconds = number / 1000 if number >= 1e12 else number
        return format_reset_time_seconds(seconds) or None
    return (format_reset_time_iso(value) or None) if isinstance(value, str) else None


def parse_cli_usage(usage, plan) -> Tuple[List[QuotaTier], Optional[str]]:
    spend = usage.get("planUsage") if isinstance(usage, dict) else None
    if not isinstance(spend, dict):
        return [], None

    period = plan.get("includedUsagePeriod")
    weekly = isinstance(period, str) and "WEEKLY" in period.upper()
    monthly = isinstance(period, str) and "MONTHLY" in period.upper()
    name = TIER_WEEKLY_LIMIT if weekly else TIER_MONTHLY if monthly else TIER_CREDITS
    reset_at = _cli_reset_time(plan.get("includedUsageResetsAt"))
    if reset_at is None and not weekly:
        reset_at = _cli_reset_time(usage.get("billingCycleEnd"))

    total = _cli_number(spend.get("totalPercentUsed"))
    auto = _cli_number(spend.get("autoPercentUsed"))
    api = _cli_number(spend.get("apiPercentUsed"))
    tiers = []
    if total is not None:
        tiers.append(QuotaTier(name=name, kind=KIND_PERCENT, utilization=_clamp(total),
                               resets_at=reset_at))
    if not weekly or not tiers:
        for name, label, percent in (("cursor_auto", "Grok Build 模型", auto),
                                    ("cursor_api", "其他模型", api)):
            if percent is not None:
                tiers.append(QuotaTier(name=name, kind=KIND_PERCENT, utilization=_clamp(percent),
                                       resets_at=reset_at, display_label=label))
    plan_name = plan.get("planName")
    message = f"Grok Build {plan_name.strip()}" if isinstance(plan_name, str) and plan_name.strip() else None
    return tiers, message


def parse_usage_summary(body) -> Tuple[List[QuotaTier], Optional[str]]:
    if not isinstance(body, dict):
        raise ProviderError("Cursor 响应格式无效")
    resets = format_reset_time_iso(body.get("billingCycleEnd")) or None
    individual = body.get("individualUsage") or {}
    plan = individual.get("plan") or {}
    # 团队/企业成员没有个人 plan 时,退回个人上限(overall)或团队池(pooled)
    if not plan:
        plan = individual.get("overall") or (body.get("teamUsage") or {}).get("pooled") or {}

    tiers: List[QuotaTier] = []
    percent = _plan_percent(plan)
    if percent is not None:
        tiers.append(QuotaTier(name=TIER_MONTHLY, kind=KIND_PERCENT,
                               utilization=_clamp(percent), resets_at=resets))
    for key, label, title in (("autoPercentUsed", "Auto", "Grok Build 模型"),
                              ("apiPercentUsed", "API", "其他模型")):
        p = _num(plan.get(key))
        if p is not None:
            tiers.append(QuotaTier(name=f"cursor_{label.lower()}", kind=KIND_PERCENT,
                                   utilization=_clamp(p), resets_at=resets,
                                   display_label=f"每月·{title}", display_short_label=label))

    on_demand = individual.get("onDemand") or {}
    if on_demand.get("enabled"):
        used = (_num(on_demand.get("used")) or 0) / 100
        limit = _num(on_demand.get("limit"))
        total = limit / 100 if limit is not None else None
        tiers.append(QuotaTier(name="cursor_on_demand", kind=KIND_MONEY, used=used, total=total,
                               remaining=(total - used) if total is not None else None,
                               unit="USD", resets_at=resets,
                               display_label="按量付费", display_short_label="按量"))

    plan_type = body.get("membershipType")
    message = f"Grok Build {_PLAN_NAMES.get(plan_type, plan_type)}" if plan_type else None
    return tiers, message


def _parse_iso(value) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_sand_usage(body, now: Optional[datetime] = None) -> Tuple[Optional[QuotaTier], bool]:
    """Grok Bot 用量 → (档位或 None, 是否统一套餐共用每周池)。

    有非零包含额度,或在有效试用期内,才算有这一档(与 CodexBar 一致);试用期没有每周重置。
    """
    if not isinstance(body, dict):
        return None, False
    now = now or datetime.now(timezone.utc)
    zero = body.get("includedLimitZero")
    has_limit = (not zero) if isinstance(zero, bool) else body.get("hasNonZeroIncludedLimit") is True
    trial_end = _parse_iso(body.get("sandTrialExpiresAt"))
    has_trial = not has_limit and trial_end is not None and trial_end > now
    percent = _num(body.get("usagePercent"))
    if not (has_limit or has_trial) or percent is None:
        return None, False
    reset = None if has_trial else _parse_iso(body.get("nextResetTimestampUtc"))
    tier = QuotaTier(name="cursor_grok_bot", kind=KIND_PERCENT, utilization=_clamp(percent),
                     resets_at=(format_reset_time_iso(reset.isoformat()) or None) if reset else None,
                     display_label="Grok Bot·试用" if has_trial else "Grok Bot·每周",
                     display_short_label="Grok")
    shared_pool = body.get("isUnified") is True and reset is not None and reset > now
    return tier, shared_pool


@register
class CursorProvider(QuotaProvider):
    provider_id = "cursor"
    display_name = "Grok Build（原 Cursor）"
    category = CATEGORY_CUSTOM
    credential_schema = [
        CredentialField("cookie", "Cookie(可选)", required=False,
                        placeholder="留空自动读取本机登录状态"),
    ]

    def fetch(self, credentials: Dict[str, str], *, base_url=None) -> QuotaSnapshot:
        manual = (credentials.get("cookie") or "").strip()
        if manual:
            cookie = _cookie_from_manual(manual)
        else:
            token = _read_local_token()
            encrypted = bool(token and token.startswith(_ENCRYPTED_TOKEN_PREFIX))
            cookie, msg = _cookie_from_token(token) if token and not encrypted else (None, None)
            if not cookie:
                cli_token = _read_cli_session()
                if cli_token:
                    return self._fetch_cli_usage(cli_token)
                reason = ("Grok Build 桌面客户端已加密登录凭据" if encrypted else
                          msg or "未找到本机 Grok Build 登录状态")
                return QuotaSnapshot.failure_snapshot(
                    self.provider_id, credential_status="expired" if msg else "not_found",
                    error_message=f"{reason}。{_CLI_LOGIN_HINT}")

        headers = {"Accept": "application/json", "Cookie": cookie}
        try:
            body, _status = get_json(self._session, USAGE_SUMMARY_URL, headers)
        except DeterministicError as e:
            if e.status_code in (401, 403):
                action = ("请登录 cursor.com/dashboard 后更新网页 Cookie" if manual else
                          "请重新登录 Grok Build，或填写网页 Cookie")
                return QuotaSnapshot.failure_snapshot(
                    self.provider_id, credential_status="expired",
                    error_message=f"用量接口拒绝当前登录凭据（HTTP {e.status_code}）。{action}")
            return self._failure_from_deterministic(e)
        # TransientFetchError 原样上抛,轮询层保留上次好值

        try:
            tiers, message = parse_usage_summary(body)
        except ProviderError as e:
            return QuotaSnapshot.failure_snapshot(
                self.provider_id, credential_status="parse_error", error_message=str(e))
        sand, shared_pool = self._fetch_sand(headers)
        if sand is not None:
            if shared_pool:
                # 统一套餐:Cursor 与 Grok 共用每周池,月度套餐/Auto/API 不再代表真实额度
                tiers = [sand] + [t for t in tiers if t.kind == KIND_MONEY]
            else:
                money_at = next((i for i, t in enumerate(tiers) if t.kind == KIND_MONEY), len(tiers))
                tiers.insert(money_at, sand)
        if not tiers:
            return QuotaSnapshot.failure_snapshot(
                self.provider_id, credential_status="parse_error",
                error_message="未解析到 Cursor 用量,可能是不支持的套餐类型")
        logger.info("[cursor] 取额度成功:%d 档", len(tiers))
        return QuotaSnapshot.success_snapshot(self.provider_id, tiers, credential_message=message)

    def _fetch_cli_usage(self, token: str) -> QuotaSnapshot:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                   "Accept": "application/json", "Connect-Protocol-Version": "1"}
        try:
            usage, _ = post_json(self._session, _CLI_USAGE_URL, headers, {})
        except DeterministicError as e:
            if e.status_code in (401, 403):
                return QuotaSnapshot.failure_snapshot(
                    self.provider_id, credential_status="expired",
                    error_message=f"Grok Build 用量接口拒绝 CLI 会话（HTTP {e.status_code}）。{_CLI_LOGIN_HINT}")
            return self._failure_from_deterministic(e)

        try:
            result, _ = post_json(self._session, _CLI_PLAN_URL, headers, {}, timeout=SAND_TIMEOUT)
            plan = result.get("planInfo") if isinstance(result, dict) else None
        except (DeterministicError, TransientFetchError):
            # 套餐元数据缺失时仍可显示用量，周期留空。
            plan = None
        tiers, message = parse_cli_usage(usage, plan if isinstance(plan, dict) else {})
        if not tiers:
            return QuotaSnapshot.failure_snapshot(
                self.provider_id, credential_status="parse_error",
                error_message="Grok Build CLI 用量接口未返回可显示的额度")
        logger.info("[cursor] 从 CLI 会话读取额度成功:%d 档", len(tiers))
        return QuotaSnapshot.success_snapshot(self.provider_id, tiers, credential_message=message)

    def _fetch_sand(self, headers: Dict[str, str]) -> Tuple[Optional[QuotaTier], bool]:
        """Grok Bot 周额度;任何失败都只记日志、返回 (None, False)。"""
        try:
            body, _ = post_json(self._session, SAND_USAGE_URL, headers, {}, timeout=SAND_TIMEOUT,
                                extra_headers={"Content-Type": "application/json",
                                               "Origin": "https://cursor.com"})
            return parse_sand_usage(body)
        except (TransientFetchError, DeterministicError) as e:
            logger.info("[cursor] Grok Bot 用量获取失败,跳过(%s)", type(e).__name__)
        except Exception as e:
            logger.warning("[cursor] Grok Bot 用量解析失败,跳过(%s)", type(e).__name__)
        return None, False
