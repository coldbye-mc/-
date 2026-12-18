"""Microsoft / Xbox Live / Minecraft 正版登录。

流程：Microsoft OAuth 设备代码 → Xbox Live 用户认证 → XSTS → Minecraft
登录 → 获取档案。所有请求只发往微软/Xbox/Minecraft 官方端点，不经过
BMCLAPI 等镜像；访问令牌和刷新令牌不写入日志。

注意：新注册的 Client ID 需要经过 Minecraft AppID 审核/白名单，否则
Minecraft 登录接口会返回 403 Invalid app registration。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .. import __version__

DEVICE_CODE_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/devicecode"
TOKEN_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
XBOX_USER_AUTH_URL = "https://user.auth.xboxlive.com/user/authenticate"
XSTS_AUTH_URL = "https://xsts.auth.xboxlive.com/xsts/authorize"
MINECRAFT_LOGIN_URL = "https://api.minecraftservices.com/authentication/login_with_xbox"
MINECRAFT_PROFILE_URL = "https://api.minecraftservices.com/minecraft/profile"
OAUTH_SCOPE = "XboxLive.signin offline_access"
USER_AGENT = f"MingZheLauncher/{__version__}"


class MicrosoftAuthError(RuntimeError):
    pass


class AuthCancelled(MicrosoftAuthError):
    pass


class ReauthRequiredError(MicrosoftAuthError):
    pass


class XboxAuthError(MicrosoftAuthError):
    pass


class AppRegistrationError(MicrosoftAuthError):
    pass


class AccountNotOwnedError(MicrosoftAuthError):
    pass


class _AuthHttpError(Exception):
    def __init__(self, status: int, payload: Any, text: str) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.payload = payload
        self.text = text


class _AuthNetworkError(Exception):
    pass


@dataclass(frozen=True)
class DeviceCodeInfo:
    device_code: str
    user_code: str
    verification_uri: str
    expires_in: int
    interval: int
    message: str = ""


@dataclass(frozen=True)
class MinecraftProfile:
    uuid: str
    name: str
    skin_url: str | None = None


@dataclass(frozen=True)
class MicrosoftAccountSession:
    profile: MinecraftProfile
    minecraft_access_token: str
    microsoft_refresh_token: str
    expires_in: int
    xuid: str | None
    client_id: str


@dataclass(frozen=True)
class _OAuthToken:
    access_token: str
    refresh_token: str
    expires_in: int


@dataclass(frozen=True)
class _XblToken:
    token: str
    user_hash: str
    xuid: str | None = None


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _try_json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _oauth_error(payload: Any) -> tuple[str, str]:
    if not isinstance(payload, Mapping):
        return "", ""
    return str(payload.get("error") or ""), str(payload.get("error_description") or "")


def _oauth_error_message(error: str, description: str) -> str:
    mapping = {
        "invalid_client": "Microsoft 应用 Client ID 无效，或该应用没有启用公共客户端流。",
        "unauthorized_client": "该 Microsoft 应用未被允许使用设备代码登录。",
        "invalid_grant": "微软登录已过期或被撤销，请重新登录。",
        "invalid_scope": "Microsoft 应用没有提供 Xbox Live 登录所需的权限范围。",
        "unsupported_grant_type": "微软登录请求的授权类型不受支持。",
        "temporarily_unavailable": "微软登录服务暂时不可用，请稍后重试。",
        "server_error": "微软登录服务出现错误，请稍后重试。",
    }
    message = mapping.get(error)
    if message:
        return message
    if error:
        return f"微软登录失败（{error}）"
    return "微软登录失败，请稍后重试。"


_XERR_MESSAGES = {
    2148916233: "该 Microsoft 账号还没有 Xbox 档案。请先登录 xbox.com 创建档案后再试。",
    2148916238: "该账号是未成年人账号，需要由监护人加入 Microsoft 家庭组并批准后才能登录。",
    2148916235: "该账号所在国家或地区目前无法使用 Xbox Live。",
    2148916227: "该 Xbox 账号已被封禁。",
    2148916236: "该账号需要完成成年人验证后才能使用 Xbox Live。",
    2148916237: "该账号暂时无法使用 Xbox Live，请确认账号状态。",
    2148916200: "Xbox Live 地区/账号限制导致授权失败。",
}


class MicrosoftAuthenticator:
    """配置了 Client ID 的微软正版认证器。"""

    def __init__(self, client_id: str, *, timeout: float = 30.0) -> None:
        client_id = (client_id or "").strip()
        if not client_id:
            raise MicrosoftAuthError(
                "缺少 Microsoft 应用 Client ID。请先在 Microsoft Entra 注册应用，"
                "获取 Client ID，并完成 Minecraft AppID 审核。"
            )
        self.client_id = client_id
        self.timeout = timeout

    # ---------- HTTP 基础 ----------
    def _request_json(
        self,
        method: str,
        url: str,
        *,
        form: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if headers:
            request_headers.update(headers)
        data: bytes | None = None
        if form is not None:
            data = urlencode(form).encode("utf-8")
            request_headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=request_headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except HTTPError as exc:
            try:
                raw = exc.read()
            except OSError:
                raw = b""
            text = raw.decode("utf-8", errors="replace")[:4000]
            raise _AuthHttpError(exc.code, _try_json(raw), text) from exc
        except (URLError, TimeoutError, OSError, HTTPException) as exc:
            raise _AuthNetworkError(str(exc)) from exc
        payload = _try_json(raw)
        if payload is None:
            raise _AuthNetworkError("服务器返回了非 JSON 内容")
        return payload

    def _post_form(self, url: str, form: Mapping[str, str]) -> Any:
        return self._request_json("POST", url, form=form)

    def _post_json(self, url: str, payload: Mapping[str, Any], *, headers: Mapping[str, str] | None = None) -> Any:
        return self._request_json("POST", url, json_body=payload, headers=headers)

    def _get_json(self, url: str, *, headers: Mapping[str, str] | None = None) -> Any:
        return self._request_json("GET", url, headers=headers)

    # ---------- 设备代码 ----------
    def request_device_code(self) -> DeviceCodeInfo:
        try:
            payload = self._post_form(
                DEVICE_CODE_URL,
                {"client_id": self.client_id, "scope": OAUTH_SCOPE},
            )
        except _AuthHttpError as exc:
            error, description = _oauth_error(exc.payload)
            raise MicrosoftAuthError(_oauth_error_message(error, description)) from exc
        except _AuthNetworkError as exc:
            raise MicrosoftAuthError(f"无法连接微软登录服务: {exc}") from exc
        if not isinstance(payload, Mapping):
            raise MicrosoftAuthError("微软设备代码响应格式不正确")
        device_code = payload.get("device_code")
        user_code = payload.get("user_code")
        verification_uri = payload.get("verification_uri") or payload.get("verification_url")
        if not all(isinstance(value, str) and value for value in (device_code, user_code, verification_uri)):
            raise MicrosoftAuthError("微软设备代码响应缺少必要字段")
        return DeviceCodeInfo(
            device_code=device_code,
            user_code=user_code,
            verification_uri=verification_uri,
            expires_in=_as_int(payload.get("expires_in"), 900),
            interval=max(1, _as_int(payload.get("interval"), 5)),
            message=str(payload.get("message") or ""),
        )

    @staticmethod
    def _interruptible_sleep(seconds: float, cancel_event: threading.Event | None) -> bool:
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.25, remaining))

    def poll_device_code(
        self,
        device: DeviceCodeInfo,
        cancel_event: threading.Event | None = None,
    ) -> _OAuthToken:
        interval = max(1, device.interval)
        deadline = time.monotonic() + max(1, device.expires_in)
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise AuthCancelled("已取消登录")
            if time.monotonic() >= deadline:
                raise MicrosoftAuthError("等待 Microsoft 授权超时，请重新发起登录。")
            try:
                payload = self._post_form(
                    TOKEN_URL,
                    {
                        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                        "client_id": self.client_id,
                        "device_code": device.device_code,
                    },
                )
                return self._parse_oauth_token(payload)
            except _AuthHttpError as exc:
                error, description = _oauth_error(exc.payload)
                if error == "authorization_pending":
                    pass
                elif error == "slow_down":
                    interval += 5
                elif error == "expired_token":
                    raise MicrosoftAuthError("设备代码已过期，请重新发起登录。") from exc
                elif error == "authorization_declined":
                    raise AuthCancelled("你已取消 Microsoft 授权。") from exc
                elif error == "bad_verification_code":
                    raise MicrosoftAuthError("设备代码无效，请重新发起登录。") from exc
                else:
                    raise MicrosoftAuthError(_oauth_error_message(error, description)) from exc
            except _AuthNetworkError as exc:
                # 网络抖动时继续轮询，直到设备代码过期。
                description = str(exc)
            wait = min(interval, max(0.0, deadline - time.monotonic()))
            if wait <= 0:
                raise MicrosoftAuthError("等待 Microsoft 授权超时，请重新发起登录。")
            if self._interruptible_sleep(wait, cancel_event):
                raise AuthCancelled("已取消登录")

    # ---------- 令牌与账号链 ----------
    def _parse_oauth_token(self, payload: Any, fallback_refresh_token: str | None = None) -> _OAuthToken:
        if not isinstance(payload, Mapping):
            raise MicrosoftAuthError("微软令牌响应格式不正确")
        access_token = payload.get("access_token")
        refresh_token = payload.get("refresh_token") or fallback_refresh_token
        if not isinstance(access_token, str) or not access_token:
            error, description = _oauth_error(payload)
            raise MicrosoftAuthError(_oauth_error_message(error, description))
        if not isinstance(refresh_token, str) or not refresh_token:
            raise MicrosoftAuthError("微软没有返回刷新令牌，无法保存登录状态")
        return _OAuthToken(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=_as_int(payload.get("expires_in"), 3600),
        )

    def _build_session(
        self,
        ms_access_token: str,
        ms_refresh_token: str,
        ms_expires_in: int,
    ) -> MicrosoftAccountSession:
        xbl = self._xbox_user_auth(ms_access_token)
        xsts = self._xsts_authorize(xbl.token)
        access_token, mc_expires_in = self._minecraft_login(xsts)
        profile = self._minecraft_profile(access_token)
        return MicrosoftAccountSession(
            profile=profile,
            minecraft_access_token=access_token,
            microsoft_refresh_token=ms_refresh_token,
            expires_in=mc_expires_in,
            xuid=xsts.xuid,
            client_id=self.client_id,
        )

    def complete_device_login(
        self,
        device: DeviceCodeInfo,
        cancel_event: threading.Event | None = None,
    ) -> MicrosoftAccountSession:
        oauth = self.poll_device_code(device, cancel_event=cancel_event)
        return self._build_session(oauth.access_token, oauth.refresh_token, oauth.expires_in)

    def login_with_refresh_token(self, refresh_token: str) -> MicrosoftAccountSession:
        if not refresh_token:
            raise ReauthRequiredError("没有保存的刷新令牌，请先登录 Microsoft 账号。")
        try:
            payload = self._post_form(
                TOKEN_URL,
                {
                    "client_id": self.client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "scope": OAUTH_SCOPE,
                },
            )
            oauth = self._parse_oauth_token(payload, fallback_refresh_token=refresh_token)
        except _AuthHttpError as exc:
            error, description = _oauth_error(exc.payload)
            if error in ("invalid_grant", "interaction_required", "consent_required"):
                raise ReauthRequiredError("Microsoft 登录已过期或被撤销，请重新登录正版账号。") from exc
            raise MicrosoftAuthError(_oauth_error_message(error, description)) from exc
        except _AuthNetworkError as exc:
            raise MicrosoftAuthError(f"刷新 Microsoft 登录失败: {exc}") from exc
        return self._build_session(oauth.access_token, oauth.refresh_token, oauth.expires_in)

    # ---------- Xbox / Minecraft ----------
    def _raise_xbox_http_error(self, exc: _AuthHttpError) -> None:
        xerr = None
        if isinstance(exc.payload, Mapping):
            raw = exc.payload.get("XErr")
            try:
                xerr = int(raw) if raw is not None else None
            except (TypeError, ValueError):
                xerr = None
        if xerr is None:
            xerr = getattr(exc, "xerr", None)
        if xerr is not None:
            message = _XERR_MESSAGES.get(xerr, f"Xbox Live 授权失败（错误码 {xerr}）")
            raise XboxAuthError(message) from exc
        raise XboxAuthError(f"Xbox Live 授权失败（HTTP {exc.status}）") from exc

    def _xbox_user_auth(self, ms_access_token: str) -> _XblToken:
        body = {
            "Properties": {
                "AuthMethod": "RPS",
                "SiteName": "user.auth.xboxlive.com",
                "RpsTicket": "d=" + ms_access_token,
            },
            "RelyingParty": "http://auth.xboxlive.com",
            "TokenType": "JWT",
        }
        try:
            payload = self._post_json(XBOX_USER_AUTH_URL, body)
        except _AuthHttpError as exc:
            if exc.status == 401 and isinstance(exc.payload, Mapping):
                raw = exc.payload.get("XErr")
                try:
                    exc.xerr = int(raw) if raw is not None else None  # type: ignore[attr-defined]
                except (TypeError, ValueError):
                    exc.xerr = None  # type: ignore[attr-defined]
            self._raise_xbox_http_error(exc)
        except _AuthNetworkError as exc:
            raise MicrosoftAuthError(f"连接 Xbox Live 失败: {exc}") from exc
        if not isinstance(payload, Mapping):
            raise XboxAuthError("Xbox Live 响应格式不正确")
        token = payload.get("Token")
        claims = payload.get("DisplayClaims")
        xui = claims.get("xui") if isinstance(claims, Mapping) else None
        first = xui[0] if isinstance(xui, list) and xui and isinstance(xui[0], Mapping) else None
        user_hash = first.get("uhs") if isinstance(first, Mapping) else None
        if not isinstance(token, str) or not isinstance(user_hash, str):
            raise XboxAuthError("Xbox Live 响应缺少令牌信息")
        return _XblToken(token=token, user_hash=user_hash)

    def _xsts_authorize(self, xbl_token: str) -> _XblToken:
        body = {
            "Properties": {"SandboxId": "RETAIL", "UserTokens": [xbl_token]},
            "RelyingParty": "rp://api.minecraftservices.com/",
            "TokenType": "JWT",
        }
        try:
            payload = self._post_json(XSTS_AUTH_URL, body)
        except _AuthHttpError as exc:
            self._raise_xbox_http_error(exc)
        except _AuthNetworkError as exc:
            raise MicrosoftAuthError(f"连接 Xbox XSTS 失败: {exc}") from exc
        if not isinstance(payload, Mapping):
            raise XboxAuthError("XSTS 响应格式不正确")
        token = payload.get("Token")
        claims = payload.get("DisplayClaims")
        xui = claims.get("xui") if isinstance(claims, Mapping) else None
        first = xui[0] if isinstance(xui, list) and xui and isinstance(xui[0], Mapping) else None
        user_hash = first.get("uhs") if isinstance(first, Mapping) else None
        xuid = first.get("xid") if isinstance(first, Mapping) else None
        if not isinstance(token, str) or not isinstance(user_hash, str):
            raise XboxAuthError("XSTS 响应缺少令牌信息")
        return _XblToken(token=token, user_hash=user_hash, xuid=str(xuid) if xuid else None)

    def _minecraft_login(self, xsts: _XblToken) -> tuple[str, int]:
        body = {"identityToken": f"XBL3.0 x={xsts.user_hash};{xsts.token}"}
        try:
            payload = self._post_json(MINECRAFT_LOGIN_URL, body)
        except _AuthHttpError as exc:
            lowered = exc.text.lower()
            if exc.status == 403 and ("invalid app registration" in lowered or "appreginfo" in lowered or "app registration" in lowered):
                raise AppRegistrationError(
                    "Minecraft 拒绝了该应用的登录请求（403 Invalid app registration）。"
                    "请先为这个 Client ID 完成 Minecraft AppID 审核/白名单，"
                    "通过后再登录；这不是账号密码或网络问题。"
                ) from exc
            raise MicrosoftAuthError(f"Minecraft 登录失败（HTTP {exc.status}）") from exc
        except _AuthNetworkError as exc:
            raise MicrosoftAuthError(f"连接 Minecraft 登录服务失败: {exc}") from exc
        if not isinstance(payload, Mapping):
            raise MicrosoftAuthError("Minecraft 登录响应格式不正确")
        access_token = payload.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise MicrosoftAuthError("Minecraft 登录响应缺少访问令牌")
        return access_token, _as_int(payload.get("expires_in"), 86400)

    def _minecraft_profile(self, access_token: str) -> MinecraftProfile:
        headers = {"Authorization": f"Bearer {access_token}"}
        try:
            payload = self._get_json(MINECRAFT_PROFILE_URL, headers=headers)
        except _AuthHttpError as exc:
            if exc.status == 404:
                raise AccountNotOwnedError(
                    "该 Microsoft 账号没有购买 Minecraft Java 版，或尚未创建 Minecraft 档案。"
                ) from exc
            raise MicrosoftAuthError(f"获取 Minecraft 档案失败（HTTP {exc.status}）") from exc
        except _AuthNetworkError as exc:
            raise MicrosoftAuthError(f"连接 Minecraft 档案服务失败: {exc}") from exc
        if not isinstance(payload, Mapping):
            raise MicrosoftAuthError("Minecraft 档案响应格式不正确")
        uuid = payload.get("id")
        name = payload.get("name")
        if not isinstance(uuid, str) or not isinstance(name, str):
            raise MicrosoftAuthError("Minecraft 档案缺少玩家名或 UUID")
        skin_url = None
        skins = payload.get("skins")
        if isinstance(skins, list):
            for skin in skins:
                if isinstance(skin, Mapping) and skin.get("state") == "ACTIVE":
                    url = skin.get("url")
                    if isinstance(url, str):
                        skin_url = url
                    break
        return MinecraftProfile(uuid=uuid, name=name, skin_url=skin_url)
