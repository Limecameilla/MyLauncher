# -*- coding: utf-8 -*-
"""微软正版登录模块（MyLauncher 设备码登录，走微软 / Xbox / Mojang 官方接口）。

认证链（全部使用微软 / Xbox / Mojang 官方接口）：
    Microsoft 设备码 OAuth（无需 redirect_uri / localhost 回调）
        -> Xbox Live User Token（user.auth.xboxlive.com）
        -> XSTS Token（xsts.auth.xboxlive.com）
        -> Minecraft Services login_with_xbox（api.minecraftservices.com）
        -> Minecraft Profile（UUID + 玩家名称）

为什么不用 MSAL / localhost 回调：
    MSAL 的 acquire_token_interactive() 内部写死 redirect_uri=http://localhost:<port>，
    需要 Azure 应用注册里登记该回调；而设备码流根本不需要 redirect_uri，
    这就是 PCL 的做法：
    a) POST /consumers/oauth2/v2.0/devicecode 获取 user_code + verification_uri
    b) 打开浏览器输入代码（启动器自动复制到剪贴板）
    c) 轮询 /consumers/oauth2/v2.0/token（grant_type=urn:ietf:params:oauth:grant-type:device_code）
    d) 之后的 XBL -> XSTS -> Minecraft -> Profile 与所有启动器完全一致。

内置默认 Client ID：6a3728d6-27a3-4180-99bb-479895b8f88e
    这是 MyLauncher 内置的微软登录 Client ID（已被 Mojang 的
    Minecraft Services 批准）。想用自己的登录，可以在 Azure 注册
    一个应用（公共客户端，个人账户），把它的 Client ID 填到
    登录框的「应用 ID」里即可。

安全说明：
    - 不读取、不保存、不记录任何微软密码。
    - 不使用 client_secret（桌面公共客户端不需要，也不允许硬编码）。
    - 令牌只保存在本地 ms_token_cache.json；日志与提示都会经过 redact() 脱敏，
      绝不打印 access / refresh / XSTS token 与 Authorization 头。

错误诊断：
    每一层失败都会给出阶段（MICROSOFT_OAUTH / XBOX_LIVE / XSTS /
    MINECRAFT_SERVICES / PROFILE / NETWORK）与错误码
    （APP_REGISTRATION_ERROR、AADSTS700016、XErr 2148916233 等），
    UI 显示中文，开发日志记录脱敏后的详情。
"""

import json
import logging
import os
import re
import threading
import time
from pathlib import Path

import requests
from utils import get_base_dir

logger = logging.getLogger("MyLauncher")

# 个人微软账户（不接受公司/学校账户，避免 first party 授权被拒）。
AUTHORITY = "https://login.microsoftonline.com/consumers"

# PCL 同款设备码端点。
DEVICE_CODE_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/devicecode"
TOKEN_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
# PCL 同款刷新端点（v1 兼容端点，实测稳定；失败会自动回退到 TOKEN_URL）。
REFRESH_URL = "https://login.live.com/oauth20_token.srf"

# Xbox Live 业务 scope。直接发给微软 token 端点，不经过 MSAL，
# 因此不会触发 MSAL 的保留 scope 校验。
SCOPE = "XboxLive.signin offline_access"

# 内置默认 Client ID：MyLauncher 内置的、已被 Minecraft Services 批准的 ID。
DEFAULT_CLIENT_ID = "6a3728d6-27a3-4180-99bb-479895b8f88e"

# 旧版 Minecraft 官方客户端 ID：在现代 v2.0 平台上已停用（AADSTS700016）。
# 保留它仅用于在 UI 中明确提示用户，不再作为可用的默认值。
LEGACY_MS_CLIENT_ID = "00000000402b5328"

_AUTH_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "User-Agent": "MyLauncher/2.1 (official Microsoft device-code OAuth)",
}

_FORM_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "User-Agent": "MyLauncher/2.1 (official Microsoft device-code OAuth)",
    "Accept-Language": "en-US,en;q=0.5",
    "X-Requested-With": "XMLHttpRequest",
}

# 日志脱敏：XSTS 形如 XBL3.0 x=uhs;token，JWT 形如 aaa.bbb.ccc
_REDACT_XSTS = re.compile(r"XBL3\.0\s*x=\S+", re.IGNORECASE)
_REDACT_JWT = re.compile(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+")
_REDACT_BEARER = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_GUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_AADSTS_RE = re.compile(r"AADSTS\d+")


def resolve_client_id(value):
    """把配置里的 Client ID 解析成实际可用值：
    优先级：环境变量 MYLAUNCHER_MS_CLIENT_ID > 配置文件 > 内置默认 ID。
    空值或已停用的旧 Minecraft ID -> 返回内置默认 ID（已获 Minecraft Services 批准）。"""
    value = (value or "").strip()
    env = os.environ.get("MYLAUNCHER_MS_CLIENT_ID", "").strip()
    if env:
        value = env
    if value.lower() == LEGACY_MS_CLIENT_ID:
        return DEFAULT_CLIENT_ID
    return value or DEFAULT_CLIENT_ID


def client_id_status(cid):
    """返回 (ok, message)。给出比单纯格式校验更有用的中文提示。"""
    cid = (cid or "").strip()
    if not cid:
        return False, "未填写应用 Client ID。"
    if cid.lower() == LEGACY_MS_CLIENT_ID:
        return (
            False,
            "该旧版 Minecraft 官方 ID（00000000402b5328）已被微软停用，"
            "实测返回 AADSTS700016：应用在消费者目录中不存在。\n"
            "请注册你自己的 Azure 应用，并把它的 Client ID 填到这里。",
        )
    if not _GUID_RE.match(cid):
        return (
            False,
            "Client ID 格式不正确：应为 Azure 应用注册页里的 36 位 GUID，"
            "例如 12345678-1234-1234-1234-123456789abc。",
        )
    return True, ""


def redact(text):
    """去掉文本中的 token / 授权头，保证日志安全。"""
    if not text:
        return text
    text = _REDACT_BEARER.sub("Bearer <redacted>", str(text))
    text = _REDACT_XSTS.sub("XBL3.0 x=<redacted>", text)
    return _REDACT_JWT.sub("<jwt-redacted>", text)


_UI_MESSAGES = {
    "APP_REGISTRATION_ERROR": (
        "微软应用注册无效：当前 Client ID 无法被微软接受（可能未注册、"
        "不是公共客户端，或使用了已停用的旧 ID）。\n"
        "请在登录框点击“注册教程”，注册你自己的 Azure 应用后重试。"
    ),
    "OAUTH_ERROR": "微软 OAuth 授权失败，请查看下方错误详情。",
    "AUTHORIZATION_DECLINED": "你拒绝了授权，登录已取消。",
    "DEVICE_CODE_EXPIRED": "登录用时太长，设备码已过期，请重新登录。",
    "LOGIN_CANCELLED": "登录已取消。",
    "INVALID_GRANT": "微软拒绝了本次登录：登录状态已失效，请重新登录。",
    "TOKEN_EXPIRED": "登录状态已过期，请重新登录。",
    "XBOX_LIVE_ERROR": "Xbox Live 认证失败，请检查账号状态后重试。",
    "XSTS_ERROR": "XSTS 认证失败，请检查账号状态或网络后重试。",
    "MINECRAFT_SERVICES_ERROR": "Minecraft 服务拒绝了登录（可能尚未购买 Minecraft Java 版）。",
    "PROFILE_ERROR": "获取 Minecraft 玩家档案失败。",
    "NO_MINECRAFT": "该微软账号没有购买 Minecraft Java 版，无法正版登录。",
    "NETWORK_ERROR": "网络连接失败，请检查网络或代理后重试。",
}


class AuthError(Exception):
    """带认证阶段与错误码的异常，UI 据此显示结构化中文诊断。

    - stage:        认证阶段（MICROSOFT_OAUTH / XBOX_LIVE / XSTS / ...）
    - code:         错误类型（APP_REGISTRATION_ERROR / AADSTS700016 / ...）
    - http_status:  HTTP 状态码（网络层异常时为 None）
    - error_code:   微软侧错误码（AADSTS700016 / XErr 2148916233 / ...）
    - description:  脱敏后的错误描述
    """

    def __init__(self, stage, code, message=None, details="",
                 http_status=None, error_code=None, description=""):
        super().__init__(message or _UI_MESSAGES.get(code, "登录失败"))
        self.stage = stage
        self.code = code
        self.details = redact(details)
        self.http_status = http_status
        self.error_code = error_code
        self.description = redact(description)

    def user_message(self):
        """UI 展示：认证阶段 -> 错误类型 -> HTTP 状态码 -> 错误码 -> 错误描述。"""
        lines = [f"认证阶段：{self.stage}", f"错误类型：{self.code}"]
        if self.http_status is not None:
            lines.append(f"HTTP 状态码：{self.http_status}")
        if self.error_code:
            lines.append(f"错误码：{self.error_code}")
        if self.description:
            lines.append(f"错误描述：{self.description[:400]}")
        if self.args[0]:
            lines.append(f"提示：{self.args[0]}")
        return "\n".join(lines)

    def log_text(self):
        """开发日志：脱敏后的结构化信息，绝不包含任何 token。"""
        parts = [f"[{self.stage}] {self.code}"]
        if self.http_status is not None:
            parts.append(f"HTTP {self.http_status}")
        if self.error_code:
            parts.append(str(self.error_code))
        desc = self.description or self.details or self.args[0]
        if desc:
            parts.append(redact(str(desc))[:300])
        return " ".join(parts)


class MicrosoftAuthenticator:
    """微软正版登录（PCL 同款设备码流，桌面公共客户端）。

    - 登录：request_device_code() -> 浏览器输入代码 -> poll_token() -> 认证链
    - 静默：refresh_silent() 使用本地 ms_token_cache.json 续期，不弹浏览器
    """

    def __init__(self, config_path="config.json", cache_dir=None, client_id=None):
        self.config_path = config_path
        try:
            cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
        self.client_id = resolve_client_id(client_id or cfg.get("ms_client_id"))
        base = Path(cache_dir) if cache_dir else get_base_dir()
        self.cache_path = base / "ms_token_cache.json"
        self._cache_lock = threading.Lock()

    # ---------- token cache ----------
    def _load_cache(self):
        try:
            if self.cache_path.exists():
                return json.loads(self.cache_path.read_text(encoding="utf-8"))
        except Exception:
            pass
        return {}

    def _save_cache(self, cache):
        try:
            with self._cache_lock:
                tmp = self.cache_path.with_name(self.cache_path.name + ".tmp")
                tmp.write_text(
                    json.dumps(cache, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                tmp.replace(self.cache_path)
        except Exception:
            pass

    # ---------- 配置与网络检查 ----------
    def check_config(self):
        """检查 Client ID 是否合法。返回 (ok, message)。"""
        return client_id_status(self.client_id)

    def check_network(self):
        """逐个探测认证链各阶段域名是否可达，返回 [(阶段, 是否可达, 说明)]。"""
        endpoints = (
            ("微软登录(设备码)", DEVICE_CODE_URL, False),
            ("Xbox Live", "https://user.auth.xboxlive.com/user/authenticate", True),
            ("XSTS", "https://xsts.auth.xboxlive.com/xsts/authorize", True),
            ("Minecraft 服务", "https://api.minecraftservices.com/minecraft/profile", False),
        )
        results = []
        for name, url, is_post in endpoints:
            ok = False
            detail = ""
            for proxies in ({"http": None, "https": None}, None):
                try:
                    if is_post:
                        r = requests.post(url, json={}, headers=_AUTH_HEADERS,
                                          timeout=8, proxies=proxies)
                    else:
                        r = requests.get(url, headers=_AUTH_HEADERS,
                                         timeout=8, proxies=proxies)
                    ok = True
                    detail = f"HTTP {r.status_code}（已连通）"
                    break
                except Exception as e:
                    detail = redact(str(e))[:90]
            results.append((name, ok, detail))
        return results

    # ---------- 设备码 OAuth ----------
    def test_client_id(self):
        """实时向微软申请一次设备码，验证 Client ID 是否可用。
        返回 (ok, message)。只申请设备码，不产生任何登录/授权副作用。"""
        ok, msg = client_id_status(self.client_id)
        if not ok:
            return False, msg
        try:
            self.request_device_code()
        except AuthError as e:
            return False, e.user_message()
        return True, "Client ID 可用：微软已接受该应用的设备码申请。"

    def request_device_code(self):
        """申请设备码。成功返回 dict；失败抛 AuthError（APP_REGISTRATION_ERROR 等）。"""
        data = {
            "client_id": self.client_id,
            "tenant": "/consumers",
            "scope": SCOPE,
        }
        r = self._post_form(DEVICE_CODE_URL, data, "login.microsoftonline.com")
        try:
            j = r.json()
        except Exception:
            raise AuthError(
                "MICROSOFT_OAUTH", "OAUTH_ERROR",
                details=f"HTTP {r.status_code}: 响应不是 JSON",
                http_status=r.status_code,
                description=f"HTTP {r.status_code}: 响应不是 JSON",
            )
        if r.status_code != 200 or "device_code" not in j:
            raise self._oauth_error("MICROSOFT_OAUTH", j, r.status_code)
        return j

    def poll_token(self, device, status_cb=None, cancel_event=None):
        """轮询设备码登录结果（PCL 同款逻辑）。
        成功返回 {"access_token", "refresh_token", "expires_in"}。"""
        device_code = device.get("device_code", "")
        interval = max(2, int(device.get("interval") or 5))
        expires_at = time.time() + int(device.get("expires_in") or 900)
        unknown = 0
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise AuthError("MICROSOFT_OAUTH", "LOGIN_CANCELLED",
                                message="登录已取消。")
            if time.time() > expires_at:
                raise AuthError("MICROSOFT_OAUTH", "DEVICE_CODE_EXPIRED",
                                message="登录用时太长，设备码已过期，请重新登录。")
            data = {
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": self.client_id,
                "device_code": device_code,
                "scope": SCOPE,
            }
            try:
                r = self._post_form(TOKEN_URL, data, "login.microsoftonline.com")
                try:
                    j = r.json()
                except Exception:
                    j = {}
                if r.status_code == 200 and "access_token" in j:
                    return j
                err = j.get("error", "") or ""
                if err == "authorization_pending":
                    if status_cb:
                        status_cb(f"等待网页授权...（每 {interval} 秒自动检测）")
                    time.sleep(interval)
                    continue
                if err == "slow_down":
                    interval += 5
                    time.sleep(interval)
                    continue
                if err == "authorization_declined":
                    raise AuthError("MICROSOFT_OAUTH", "AUTHORIZATION_DECLINED",
                                    message="你拒绝了授权，登录已取消。")
                if err == "expired_token":
                    raise AuthError("MICROSOFT_OAUTH", "DEVICE_CODE_EXPIRED",
                                    message="登录用时太长，设备码已过期，请重新登录。")
                raise self._oauth_error("MICROSOFT_OAUTH", j, r.status_code)
            except AuthError:
                raise
            except Exception as e:
                unknown += 1
                if unknown <= 3:
                    time.sleep(2)
                    continue
                raise AuthError("NETWORK", "NETWORK_ERROR",
                                details=f"设备码轮询失败: {redact(str(e))}")

    def refresh_ms_token(self, refresh_token):
        """用 refresh_token 换取新的微软令牌（PCL 同款端点，失败自动回退 v2.0）。"""
        data = {
            "client_id": self.client_id,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
            "scope": SCOPE,
        }
        last_err = None
        for url, stage in ((REFRESH_URL, "oauth20_token.srf"), (TOKEN_URL, "token")):
            try:
                r = self._post_form(url, data, stage)
                try:
                    j = r.json()
                except Exception:
                    j = {}
                if r.status_code == 200 and "access_token" in j:
                    return j
                last_err = self._oauth_error("MICROSOFT_OAUTH", j, r.status_code)
            except AuthError as e:
                last_err = e
            except Exception as e:
                last_err = AuthError("NETWORK", "NETWORK_ERROR",
                                     details=f"刷新令牌: {redact(str(e))}")
        raise last_err

    # ---------- 认证链 ----------
    def login_device(self, status_cb=None, cancel_event=None, on_device_ready=None):
        """完整设备码登录。
        on_device_ready(verification_uri, user_code) 由 UI 负责打开浏览器/复制代码。
        成功返回 (profile, mc_token_dict)。"""
        if status_cb:
            status_cb("正在向微软申请设备码...")
        device = self.request_device_code()
        if on_device_ready:
            on_device_ready(
                device.get("verification_uri", "https://www.microsoft.com/link"),
                device.get("user_code", ""),
            )
        if status_cb:
            status_cb("已获取设备码，请在浏览器中完成授权...")
        tokens = self.poll_token(device, status_cb=status_cb, cancel_event=cancel_event)
        self._save_cache({
            "client_id": self.client_id,
            "access_token": tokens.get("access_token", ""),
            "refresh_token": tokens.get("refresh_token", ""),
            "expires_at": int(time.time()) + int(tokens.get("expires_in") or 3600),
        })
        if status_cb:
            status_cb("微软授权成功，正在验证 Xbox Live...")
        profile, mc = self.chain_from_token(tokens["access_token"], status_cb)
        return profile, mc

    def login(self, status_cb=None, cancel_event=None, on_device_ready=None):
        """兼容旧调用：等同 login_device。"""
        return self.login_device(status_cb=status_cb, cancel_event=cancel_event,
                                 on_device_ready=on_device_ready)

    def acquire_silent(self):
        """静默获取微软 Access Token；失败返回 None（不弹浏览器）。"""
        cache = self._load_cache()
        if not cache or cache.get("client_id", "").lower() != self.client_id.lower():
            return None
        refresh_token = cache.get("refresh_token")
        if refresh_token:
            try:
                tokens = self.refresh_ms_token(refresh_token)
            except AuthError as e:
                logger.info("静默刷新微软令牌失败: %s", e.log_text())
                return None
            self._save_cache({
                "client_id": self.client_id,
                "access_token": tokens.get("access_token", ""),
                "refresh_token": tokens.get("refresh_token", "") or refresh_token,
                "expires_at": int(time.time()) + int(tokens.get("expires_in") or 3600),
            })
            return tokens.get("access_token")
        ms_token = cache.get("access_token")
        expires_at = cache.get("expires_at") or 0
        if ms_token and expires_at > time.time() + 300:
            return ms_token
        return None

    def refresh_silent(self):
        """启动/启动游戏前的静默续期：只走本地 token cache，不弹浏览器。
        成功返回 (profile, mc_token_dict)，失败返回 None。"""
        token = self.acquire_silent()
        if not token:
            return None
        try:
            return self.chain_from_token(token)
        except AuthError as e:
            logger.info("静默续期失败: %s", e.log_text())
            return None

    def chain_from_token(self, ms_access_token, status_cb=None):
        """从微软 Access Token 开始走完认证链，返回 (profile, mc_token_dict)。"""
        if status_cb:
            status_cb("正在认证 Xbox Live...")
        xbl_token = self._xbl(ms_access_token)
        if status_cb:
            status_cb("正在认证 XSTS...")
        xsts_token, uhs = self._xsts(xbl_token)
        if status_cb:
            status_cb("正在登录 Minecraft 服务...")
        mc = self._mc(uhs, xsts_token)
        if status_cb:
            status_cb("正在获取玩家档案...")
        profile = self._profile(mc["access_token"])
        return profile, mc

    # ---------- 网络请求 ----------
    def _post_form(self, url, data, stage):
        try:
            try:
                r = requests.post(url, data=data, headers=_FORM_HEADERS, timeout=30,
                                  proxies={"http": None, "https": None})
            except Exception:
                r = requests.post(url, data=data, headers=_FORM_HEADERS, timeout=30)
            return r
        except Exception as e:
            raise AuthError("NETWORK", "NETWORK_ERROR",
                            details=f"{stage}: {redact(str(e))}")

    def _post(self, url, payload, stage):
        try:
            try:
                r = requests.post(url, json=payload, headers=_AUTH_HEADERS, timeout=30,
                                  proxies={"http": None, "https": None})
            except Exception:
                r = requests.post(url, json=payload, headers=_AUTH_HEADERS, timeout=30)
            return r
        except Exception as e:
            raise AuthError("NETWORK", "NETWORK_ERROR",
                            details=f"{stage}: {redact(str(e))}")

    def _oauth_error(self, stage, j, http_status):
        err = j.get("error", "") or ""
        desc = j.get("error_description", "") or ""
        code = "OAUTH_ERROR"
        low = desc.lower()
        if err == "unauthorized_client" or "700016" in desc:
            code = "APP_REGISTRATION_ERROR"
        elif err == "invalid_grant" or "70000" in desc:
            code = "INVALID_GRANT"
        elif err == "invalid_scope" or "invalid_scope" in low:
            code = "APP_REGISTRATION_ERROR"
        elif err == "authorization_declined":
            code = "AUTHORIZATION_DECLINED"
        elif err == "expired_token":
            code = "DEVICE_CODE_EXPIRED"
        aadsts = _AADSTS_RE.search(desc)
        return AuthError(
            stage,
            code,
            details=f"{err}: {desc}",
            http_status=http_status,
            error_code=aadsts.group(0) if aadsts else (err or None),
            description=desc,
        )

    # ---------- 各阶段请求 ----------
    def _xbl(self, ms_token):
        r = self._post(
            "https://user.auth.xboxlive.com/user/authenticate",
            {
                "Properties": {
                    "AuthMethod": "RPS",
                    "SiteName": "user.auth.xboxlive.com",
                    "RpsTicket": "d=" + ms_token,
                },
                "RelyingParty": "http://auth.xboxlive.com",
                "TokenType": "JWT",
            },
            "user.auth.xboxlive.com",
        )
        try:
            j = r.json()
        except Exception:
            raise AuthError("XBOX_LIVE", "XBOX_LIVE_ERROR",
                            details=f"HTTP {r.status_code}: 响应不是 JSON",
                            http_status=r.status_code,
                            description=f"HTTP {r.status_code}: 响应不是 JSON")
        if r.status_code != 200 or "Token" not in j:
            raise AuthError("XBOX_LIVE", "XBOX_LIVE_ERROR",
                            details=str(j)[:300],
                            http_status=r.status_code,
                            error_code=j.get("error") or j.get("ErrorCode"),
                            description=str(j)[:400])
        return j["Token"]

    def _xsts(self, xbl_token):
        r = self._post(
            "https://xsts.auth.xboxlive.com/xsts/authorize",
            {
                "Properties": {
                    "SandboxId": "RETAIL",
                    "UserTokens": [xbl_token],
                },
                "RelyingParty": "rp://api.minecraftservices.com/",
                "TokenType": "JWT",
            },
            "xsts.auth.xboxlive.com",
        )
        try:
            j = r.json()
        except Exception:
            raise AuthError("XSTS", "XSTS_ERROR",
                            details=f"HTTP {r.status_code}: 响应不是 JSON",
                            http_status=r.status_code,
                            description=f"HTTP {r.status_code}: 响应不是 JSON")
        if r.status_code != 200 or "Token" not in j:
            code = "XSTS_ERROR"
            message = None
            xerr = j.get("XErr")
            if xerr == 2148916227:
                message = "该账号可能已被微软封禁，无法登录。"
            elif xerr == 2148916233:
                message = "该微软账号尚未注册 Xbox。请先在 https://signup.live.com 注册，再回来登录。"
            elif xerr == 2148916235:
                message = "当前网络所在区域无法完成 Xbox 登录，请开启代理后重试。"
            elif xerr == 2148916238:
                message = "该账号年龄不符合 Xbox 登录要求，请先在微软账号页修改出生日期。"
            raise AuthError("XSTS", code, message=message,
                            details=str(j)[:300],
                            http_status=r.status_code,
                            error_code=xerr,
                            description=str(j)[:400])
        claims = j.get("DisplayClaims", {}).get("xui", [])
        if not claims or not claims[0].get("uhs"):
            raise AuthError("XSTS", "XSTS_ERROR", details="缺少 UHS 声明",
                            http_status=r.status_code)
        return j["Token"], claims[0]["uhs"]

    def _mc(self, uhs, xsts_token):
        r = self._post(
            "https://api.minecraftservices.com/authentication/login_with_xbox",
            {"identityToken": f"XBL3.0 x={uhs};{xsts_token}"},
            "api.minecraftservices.com",
        )
        try:
            j = r.json()
        except Exception:
            raise AuthError("MINECRAFT_SERVICES", "MINECRAFT_SERVICES_ERROR",
                            details=f"HTTP {r.status_code}: 响应不是 JSON",
                            http_status=r.status_code,
                            description=f"HTTP {r.status_code}: 响应不是 JSON")
        if r.status_code != 200 or "access_token" not in j:
            raise AuthError(
                "MINECRAFT_SERVICES", "MINECRAFT_SERVICES_ERROR",
                details=str(j)[:300],
                http_status=r.status_code,
                error_code=j.get("error") or j.get("errorCode"),
                description=str(j)[:400])
        return j

    def _profile(self, mc_token):
        try:
            try:
                r = requests.get(
                    "https://api.minecraftservices.com/minecraft/profile",
                    headers={"Authorization": "Bearer " + mc_token, **_AUTH_HEADERS},
                    timeout=30,
                    proxies={"http": None, "https": None},
                )
            except Exception:
                r = requests.get(
                    "https://api.minecraftservices.com/minecraft/profile",
                    headers={"Authorization": "Bearer " + mc_token, **_AUTH_HEADERS},
                    timeout=30,
                )
        except Exception as e:
            raise AuthError("NETWORK", "NETWORK_ERROR",
                            details=f"api.minecraftservices.com: {redact(str(e))}")
        try:
            j = r.json()
        except Exception:
            raise AuthError("PROFILE", "PROFILE_ERROR",
                            details=f"HTTP {r.status_code}: 响应不是 JSON",
                            http_status=r.status_code,
                            description=f"HTTP {r.status_code}: 响应不是 JSON")
        if r.status_code == 404 or j.get("error") == "NOT_FOUND":
            raise AuthError("PROFILE", "NO_MINECRAFT",
                            details=str(j)[:200],
                            http_status=r.status_code,
                            error_code=j.get("error") or "NOT_FOUND",
                            description=str(j)[:300])
        if r.status_code != 200 or "id" not in j:
            raise AuthError("PROFILE", "PROFILE_ERROR",
                            details=str(j)[:300],
                            http_status=r.status_code,
                            error_code=j.get("error") or j.get("errorCode"),
                            description=str(j)[:400])
        return j
