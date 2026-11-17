"""MCP 远程服务器的 OAuth 2.1：发现、动态注册、PKCE 授权与令牌刷新。

规范给了 MCP 客户端一条固定的发现链，本模块按顺序实现它：

```text
连接受保护的服务器
  → 401 + WWW-Authenticate: Bearer resource_metadata="…"
  → GET 受保护资源元数据（RFC 9728）        /.well-known/oauth-protected-resource<path>
  → 它的 authorization_servers[0] 就是授权服务器
  → GET 授权服务器元数据（RFC 8414）        /.well-known/oauth-authorization-server<path>
  → 没有 client_id 就去 registration_endpoint 动态注册（RFC 7591）
  → 授权码 + PKCE(S256) 换令牌，之后用 refresh_token 续期
```

## 为什么必须 PKCE

MCP 的客户端是**公开客户端**：它跑在用户机器上，没有可以保住的 ``client_secret``。
授权码在没有 PKCE 时可以被同机的另一个程序截获并兑换。S256 把「截获的授权码」
变成废纸，这是 MCP 规范把 PKCE 列为必选的原因。

## 令牌存哪里

``~/.braid/agent/mcp_oauth.json``，权限 0600，写入走「临时文件 + 原子替换」。
存三类东西：客户端注册信息（``client_id`` 与可选的 secret）、令牌（含过期时间）、
发现到的授权服务器元数据。存元数据是为了令牌过期时不必重新走一遍发现。

## 刷新语义

访问令牌在过期前 60 秒就被当成过期：留出这段余量，一次请求不会因为「发出时还有
2 秒、到达服务端时已过期」而失败。刷新失败返回 ``None``，由调用方决定是提示用户
重新授权还是让本次调用失败——本模块不抛异常去中断整条连接。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import secrets
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx

from braid_ai.types import JsonValue

#: 授权服务器的网络请求超时（秒）。发现与换票都是短交互，不需要长超时。
HTTP_TIMEOUT_S = 20.0
#: 访问令牌的提前过期余量（秒）。
EXPIRY_SKEW_S = 60.0
#: 动态注册时声明的授权类型。
GRANT_TYPES = ("authorization_code", "refresh_token")
#: 令牌存储文件名（相对 ``~/.braid/agent``）。
TOKEN_FILE_NAME = "mcp_oauth.json"


class OAuthError(Exception):
    """OAuth 流程失败。消息里带服务端给的 ``error`` 与 ``error_description``。"""


@dataclass(slots=True)
class TokenSet:
    """一次授权得到的令牌。``expires_at`` 是 Unix 秒，``None`` 表示服务端没给。"""

    access_token: str
    token_type: str = "Bearer"
    refresh_token: str | None = None
    expires_at: float | None = None
    scope: str | None = None

    def is_expired(self, *, skew_seconds: float = EXPIRY_SKEW_S) -> bool:
        if self.expires_at is None:
            return False
        return time.time() + skew_seconds >= self.expires_at

    def authorization(self) -> str:
        """``Authorization`` 头的值。"""
        token_type = self.token_type.strip() or "Bearer"
        return f"{token_type} {self.access_token}"

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "access_token": self.access_token,
            "token_type": self.token_type,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "scope": self.scope,
        }

    @classmethod
    def from_json(cls, value: Mapping[str, JsonValue]) -> TokenSet:
        access_token = value.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise OAuthError("令牌文件里缺少 access_token")
        refresh_token = value.get("refresh_token")
        token_type = value.get("token_type")
        scope = value.get("scope")
        expires_at = value.get("expires_at")
        return cls(
            access_token=access_token,
            token_type=token_type if isinstance(token_type, str) and token_type else "Bearer",
            refresh_token=refresh_token if isinstance(refresh_token, str) else None,
            expires_at=float(expires_at) if isinstance(expires_at, (int, float)) else None,
            scope=scope if isinstance(scope, str) else None,
        )


@dataclass(slots=True)
class ClientRegistration:
    """动态注册的结果。``token_endpoint_auth_method="none"`` 是公开客户端的默认值。"""

    client_id: str
    client_secret: str | None = None
    token_endpoint_auth_method: str = "none"

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "token_endpoint_auth_method": self.token_endpoint_auth_method,
        }

    @classmethod
    def from_json(cls, value: Mapping[str, JsonValue]) -> ClientRegistration:
        client_id = value.get("client_id")
        if not isinstance(client_id, str) or not client_id:
            raise OAuthError("客户端注册信息里缺少 client_id")
        secret = value.get("client_secret")
        method = value.get("token_endpoint_auth_method")
        return cls(
            client_id=client_id,
            client_secret=secret if isinstance(secret, str) else None,
            token_endpoint_auth_method=(method if isinstance(method, str) and method else "none"),
        )


@dataclass(slots=True)
class ResourceMetadata:
    """受保护资源元数据（RFC 9728）。"""

    resource: str
    authorization_servers: tuple[str, ...] = ()
    scopes_supported: tuple[str, ...] = ()

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "resource": self.resource,
            "authorization_servers": list(self.authorization_servers),
            "scopes_supported": list(self.scopes_supported),
        }

    @classmethod
    def from_json(cls, value: Mapping[str, JsonValue]) -> ResourceMetadata:
        servers = value.get("authorization_servers")
        scopes = value.get("scopes_supported")
        return cls(
            resource=str(value.get("resource", "")),
            authorization_servers=tuple(item for item in servers if isinstance(item, str))
            if isinstance(servers, list)
            else (),
            scopes_supported=tuple(item for item in scopes if isinstance(item, str))
            if isinstance(scopes, list)
            else (),
        )


@dataclass(slots=True)
class AuthorizationServerMetadata:
    """授权服务器元数据（RFC 8414）。只建模客户端会用到的字段。"""

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None = None
    scopes_supported: tuple[str, ...] = ()
    code_challenge_methods: tuple[str, ...] = ()

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": self.authorization_endpoint,
            "token_endpoint": self.token_endpoint,
            "registration_endpoint": self.registration_endpoint,
            "scopes_supported": list(self.scopes_supported),
            "code_challenge_methods": list(self.code_challenge_methods),
        }

    @classmethod
    def from_json(cls, value: Mapping[str, JsonValue]) -> AuthorizationServerMetadata:
        issuer = value.get("issuer")
        authorization_endpoint = value.get("authorization_endpoint")
        token_endpoint = value.get("token_endpoint")
        if (
            not isinstance(issuer, str)
            or not isinstance(authorization_endpoint, str)
            or not isinstance(token_endpoint, str)
        ):
            raise OAuthError(
                "授权服务器元数据缺少 issuer / authorization_endpoint / token_endpoint"
            )
        registration = value.get("registration_endpoint")
        scopes = value.get("scopes_supported")
        challenges = value.get("code_challenge_methods_supported")
        return cls(
            issuer=issuer,
            authorization_endpoint=authorization_endpoint,
            token_endpoint=token_endpoint,
            registration_endpoint=registration if isinstance(registration, str) else None,
            scopes_supported=tuple(item for item in scopes if isinstance(item, str))
            if isinstance(scopes, list)
            else (),
            code_challenge_methods=tuple(item for item in challenges if isinstance(item, str))
            if isinstance(challenges, list)
            else (),
        )


@dataclass(slots=True)
class AuthorizationDiscovery:
    """一次发现的完整结果：资源、授权服务器地址与元数据。"""

    metadata: AuthorizationServerMetadata
    resource: ResourceMetadata | None = None


@dataclass(slots=True)
class StoredAuthorization:
    """一个服务器在令牌文件里的一整条记录。"""

    metadata: AuthorizationServerMetadata
    client: ClientRegistration
    tokens: TokenSet
    resource: str


@dataclass(slots=True)
class TokenStore:
    """``mcp_oauth.json`` 的读写。文件权限 0600，写入原子替换。"""

    path: Path

    def load(self, server: str) -> StoredAuthorization | None:
        document = self._read()
        entry = document.get(server)
        if not isinstance(entry, dict):
            return None
        try:
            tokens_value = entry.get("tokens")
            metadata_value = entry.get("metadata")
            client_value = entry.get("client")
            if not isinstance(tokens_value, dict):
                return None
            if not isinstance(metadata_value, dict):
                return None
            if not isinstance(client_value, dict):
                return None
            resource = entry.get("resource")
            return StoredAuthorization(
                metadata=AuthorizationServerMetadata.from_json(metadata_value),
                client=ClientRegistration.from_json(client_value),
                tokens=TokenSet.from_json(tokens_value),
                resource=resource if isinstance(resource, str) else "",
            )
        except OAuthError:
            return None

    def save(self, server: str, authorization: StoredAuthorization) -> None:
        document = self._read()
        document[server] = {
            "resource": authorization.resource,
            "metadata": authorization.metadata.to_json(),
            "client": authorization.client.to_json(),
            "tokens": authorization.tokens.to_json(),
        }
        self._write(document)

    def remove(self, server: str) -> bool:
        document = self._read()
        if server not in document:
            return False
        del document[server]
        self._write(document)
        return True

    def servers(self) -> list[str]:
        return sorted(self._read())

    def _read(self) -> dict[str, JsonValue]:
        if not self.path.is_file():
            return {}
        try:
            payload: JsonValue = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        if not isinstance(payload, dict):
            return {}
        servers = payload.get("servers")
        return dict(servers) if isinstance(servers, dict) else {}

    def _write(self, servers: dict[str, JsonValue]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"servers": servers}
        handle, temporary = tempfile.mkstemp(
            dir=self.path.parent, prefix=".mcp_oauth.", suffix=".json"
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise


# ------------------------------------------------------------------ 发现


def well_known_url(base: str, name: str) -> str:
    """在 ``base`` 的路径前插入 ``/.well-known/<name>``。

    RFC 8414 与 RFC 9728 都把 well-known 段放在主机与资源路径之间：
    ``https://as.example.com/tenant1`` → ``https://as.example.com/.well-known/oauth-authorization-server/tenant1``。
    """
    parsed = urlsplit(base)
    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme, parsed.netloc, f"/.well-known/{name}{path}", "", ""))


async def fetch_resource_metadata(
    client: httpx.AsyncClient, resource_url: str
) -> ResourceMetadata | None:
    """读受保护资源元数据。404 表示服务端没声明，不算错误。"""
    value = await _get_json(client, well_known_url(resource_url, "oauth-protected-resource"))
    if value is None:
        return None
    if not isinstance(value, dict):
        raise OAuthError("受保护资源元数据不是 JSON 对象")
    return ResourceMetadata.from_json(value)


async def fetch_authorization_server_metadata(
    client: httpx.AsyncClient, issuer: str
) -> AuthorizationServerMetadata:
    """读授权服务器元数据：先看 RFC 8414 的位置，再看 OIDC 的位置。"""
    for name in ("oauth-authorization-server", "openid-configuration"):
        value = await _get_json(client, well_known_url(issuer, name))
        if value is None:
            continue
        if not isinstance(value, dict):
            raise OAuthError(f"{issuer} 的授权服务器元数据不是 JSON 对象")
        return AuthorizationServerMetadata.from_json(value)
    raise OAuthError(
        f"找不到授权服务器元数据：{well_known_url(issuer, 'oauth-authorization-server')}"
    )


async def discover(
    client: httpx.AsyncClient,
    *,
    resource_url: str,
    authorization_server: str | None = None,
) -> AuthorizationDiscovery:
    """按规范顺序发现：资源元数据 → 授权服务器 → 它的元数据。

    ``authorization_server`` 给出时跳过资源元数据里的选择，直接用配置指定的那一台。
    """
    resource = await fetch_resource_metadata(client, resource_url)
    issuer = authorization_server
    if issuer is None and resource is not None and resource.authorization_servers:
        issuer = resource.authorization_servers[0]
    if issuer is None:
        parsed = urlsplit(resource_url)
        issuer = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    metadata = await fetch_authorization_server_metadata(client, issuer)
    return AuthorizationDiscovery(metadata=metadata, resource=resource)


# ------------------------------------------------------------------ 注册


async def register_client(
    client: httpx.AsyncClient,
    metadata: AuthorizationServerMetadata,
    *,
    redirect_uris: tuple[str, ...],
    client_name: str,
    scopes: tuple[str, ...] = (),
) -> ClientRegistration:
    """动态客户端注册（RFC 7591）。服务器不支持时要求配置里写 ``client_id``。"""
    endpoint = metadata.registration_endpoint
    if endpoint is None:
        raise OAuthError(
            "授权服务器没有 registration_endpoint：请在 mcp.json 的 oauth 里写 client_id"
        )
    payload: dict[str, JsonValue] = {
        "client_name": client_name,
        "redirect_uris": list(redirect_uris),
        "grant_types": list(GRANT_TYPES),
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    if scopes:
        payload["scope"] = " ".join(scopes)
    try:
        response = await client.post(endpoint, json=payload)
    except httpx.HTTPError as error:
        raise OAuthError(f"动态客户端注册失败：{error}") from error
    body = _json_body(response, "动态客户端注册")
    if not isinstance(body, dict):
        raise OAuthError("动态客户端注册返回的不是 JSON 对象")
    client_id = body.get("client_id")
    if not isinstance(client_id, str) or not client_id:
        raise OAuthError("动态客户端注册没有返回 client_id")
    secret = body.get("client_secret")
    return ClientRegistration(
        client_id=client_id,
        client_secret=secret if isinstance(secret, str) else None,
        token_endpoint_auth_method="none",
    )


# ------------------------------------------------------------------ 授权码


def create_pkce_pair() -> tuple[str, str]:
    """生成 ``(verifier, challenge)``。challenge 是 sha256 的 base64url（无填充）。"""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorization_url(
    metadata: AuthorizationServerMetadata,
    *,
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    state: str,
    scopes: tuple[str, ...] = (),
    resource: str | None = None,
) -> str:
    """拼授权页地址。``resource``（RFC 8707）告诉服务器这张票是给谁的。"""
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    if scopes:
        params["scope"] = " ".join(scopes)
    if resource:
        params["resource"] = resource
    separator = "&" if "?" in metadata.authorization_endpoint else "?"
    return f"{metadata.authorization_endpoint}{separator}{urlencode(params)}"


async def exchange_authorization_code(
    client: httpx.AsyncClient,
    metadata: AuthorizationServerMetadata,
    *,
    code: str,
    code_verifier: str,
    client_id: str,
    client_secret: str | None,
    redirect_uri: str,
    resource: str | None = None,
) -> TokenSet:
    """授权码换令牌。"""
    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": code_verifier,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
    }
    if client_secret:
        form["client_secret"] = client_secret
    if resource:
        form["resource"] = resource
    return await _token_request(client, metadata.token_endpoint, form, "授权码换令牌")


async def refresh_access_token(
    client: httpx.AsyncClient,
    metadata: AuthorizationServerMetadata,
    *,
    refresh_token: str,
    client_id: str,
    client_secret: str | None,
    resource: str | None = None,
) -> TokenSet:
    """用 refresh_token 续期。响应里通常没有新的 refresh_token，沿用旧的。"""
    form: dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    if client_secret:
        form["client_secret"] = client_secret
    if resource:
        form["resource"] = resource
    tokens = await _token_request(client, metadata.token_endpoint, form, "刷新令牌")
    if tokens.refresh_token is None:
        tokens.refresh_token = refresh_token
    return tokens


async def _token_request(
    client: httpx.AsyncClient, endpoint: str, form: dict[str, str], what: str
) -> TokenSet:
    try:
        response = await client.post(endpoint, data=form, headers={"Accept": "application/json"})
    except httpx.HTTPError as error:
        raise OAuthError(f"{what}请求失败：{error}") from error
    body = _json_body(response, what)
    if not isinstance(body, dict):
        raise OAuthError(f"{what}返回的不是 JSON 对象")
    access_token = body.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise OAuthError(f"{what}没有返回 access_token（{_describe_error(body)}）")
    expires_in = body.get("expires_in")
    expires_at = (
        time.time() + float(expires_in)
        if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool)
        else None
    )
    token_type = body.get("token_type")
    refresh = body.get("refresh_token")
    scope = body.get("scope")
    return TokenSet(
        access_token=access_token,
        token_type=token_type if isinstance(token_type, str) and token_type else "Bearer",
        refresh_token=refresh if isinstance(refresh, str) else None,
        expires_at=expires_at,
        scope=scope if isinstance(scope, str) else None,
    )


# ------------------------------------------------------------------ 令牌提供者


class OAuthTokenProvider:
    """给 HTTP 传输用的令牌来源：过期就刷新，401 时强制刷新一次。"""

    def __init__(
        self,
        store: TokenStore,
        server: str,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._store = store
        self._server = server
        self._client = client
        self._authorization = store.load(server)
        self._skew_seconds = EXPIRY_SKEW_S

    @property
    def stored(self) -> StoredAuthorization | None:
        """磁盘上的授权记录；没有授权时为 ``None``。"""
        return self._authorization

    async def authorization(self) -> str | None:
        stored = self._authorization
        if stored is None or not stored.tokens.access_token:
            return None
        if stored.tokens.is_expired(skew_seconds=self._skew_seconds):
            refreshed = await self._refresh()
            if refreshed is None:
                return None
            return refreshed.authorization()
        return stored.tokens.authorization()

    async def refresh(self) -> str | None:
        refreshed = await self._refresh()
        return None if refreshed is None else refreshed.authorization()

    async def _refresh(self) -> TokenSet | None:
        stored = self._authorization
        if stored is None or stored.tokens.refresh_token is None:
            return None
        client = self._client
        if client is None:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as ephemeral:
                return await self._refresh_with(ephemeral, stored)
        return await self._refresh_with(client, stored)

    async def _refresh_with(
        self, client: httpx.AsyncClient, stored: StoredAuthorization
    ) -> TokenSet | None:
        try:
            tokens = await refresh_access_token(
                client,
                stored.metadata,
                refresh_token=cast(str, stored.tokens.refresh_token),
                client_id=stored.client.client_id,
                client_secret=stored.client.client_secret,
                resource=stored.resource or None,
            )
        except OAuthError:
            return None
        self._authorization = StoredAuthorization(
            metadata=stored.metadata,
            client=stored.client,
            tokens=tokens,
            resource=stored.resource,
        )
        self._store.save(self._server, self._authorization)
        return tokens


# ------------------------------------------------------------------ 内部


async def _get_json(client: httpx.AsyncClient, url: str) -> JsonValue | None:
    """GET 一个 JSON 文档；404 返回 ``None``。"""
    try:
        response = await client.get(url, headers={"Accept": "application/json"})
    except httpx.HTTPError as error:
        raise OAuthError(f"请求 {url} 失败：{error}") from error
    if response.status_code == 404:
        await response.aclose()
        return None
    if response.status_code != 200:
        await response.aclose()
        raise OAuthError(f"GET {url} 返回 HTTP {response.status_code}")
    return _json_body(response, url)


def _json_body(response: httpx.Response, what: str) -> JsonValue:
    try:
        value: JsonValue = response.json()
    except ValueError as error:
        raise OAuthError(f"{what}返回的不是 JSON：HTTP {response.status_code}") from error
    if response.status_code >= 400:
        raise OAuthError(
            f"{what}失败：HTTP {response.status_code} {_describe_error(value)}".strip()
        )
    return value


def _describe_error(value: JsonValue) -> str:
    if not isinstance(value, dict):
        return ""
    error = value.get("error")
    description = value.get("error_description")
    parts = [str(error)] if isinstance(error, str) else []
    if isinstance(description, str):
        parts.append(description)
    return "：".join(parts)


def token_store(agent_dir: Path) -> TokenStore:
    """``~/.braid/agent/mcp_oauth.json`` 的默认位置。"""
    return TokenStore(agent_dir / TOKEN_FILE_NAME)


__all__ = [
    "EXPIRY_SKEW_S",
    "GRANT_TYPES",
    "HTTP_TIMEOUT_S",
    "TOKEN_FILE_NAME",
    "AuthorizationDiscovery",
    "AuthorizationServerMetadata",
    "ClientRegistration",
    "OAuthError",
    "OAuthTokenProvider",
    "ResourceMetadata",
    "StoredAuthorization",
    "TokenSet",
    "TokenStore",
    "build_authorization_url",
    "create_pkce_pair",
    "discover",
    "exchange_authorization_code",
    "fetch_authorization_server_metadata",
    "fetch_resource_metadata",
    "refresh_access_token",
    "register_client",
    "token_store",
    "well_known_url",
]
