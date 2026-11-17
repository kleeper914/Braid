"""OAuth 流程的端到端测试：真实授权服务器、真实 PKCE、真实令牌刷新。

覆盖四段：发现链、动态注册 + 授权码换票、刷新与令牌落盘、失败关闭
（缺 client_id、PKCE 不匹配、坏令牌文件）。
"""

from __future__ import annotations

import os
import stat
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from oauth_server import OAuthServer, s256

from braid_mcp import (
    AuthorizationServerMetadata,
    ClientRegistration,
    OAuthError,
    OAuthTokenProvider,
    StoredAuthorization,
    TokenSet,
    TokenStore,
    build_authorization_url,
    create_pkce_pair,
    discover,
    exchange_authorization_code,
    refresh_access_token,
    register_client,
    well_known_url,
)

REDIRECT_URI = "http://127.0.0.1:9/callback"


def metadata_for(server: OAuthServer) -> AuthorizationServerMetadata:
    value = server.server_metadata()
    return AuthorizationServerMetadata(
        issuer=str(value["issuer"]),
        authorization_endpoint=str(value["authorization_endpoint"]),
        token_endpoint=str(value["token_endpoint"]),
        registration_endpoint=str(value["registration_endpoint"]),
        scopes_supported=("mcp.read",),
        code_challenge_methods=("S256",),
    )


def test_well_known_url_inserts_the_segment_before_the_path() -> None:
    assert (
        well_known_url("https://as.example.com/tenant1", "oauth-authorization-server")
        == "https://as.example.com/.well-known/oauth-authorization-server/tenant1"
    )
    assert (
        well_known_url("https://mcp.example.com", "oauth-protected-resource")
        == "https://mcp.example.com/.well-known/oauth-protected-resource"
    )


async def test_discovery_reads_resource_then_authorization_server() -> None:
    with OAuthServer() as server:
        issuer = server.issuer
        async with httpx.AsyncClient() as client:
            discovery = await discover(client, resource_url=f"{issuer}/mcp")
    assert discovery.resource is not None
    assert discovery.resource.authorization_servers == (issuer,)
    assert discovery.metadata.token_endpoint == f"{issuer}/token"
    assert discovery.metadata.registration_endpoint == f"{issuer}/register"


async def test_registration_and_pkce_authorization_code_flow() -> None:
    with OAuthServer() as server:
        async with httpx.AsyncClient() as client:
            discovery = await discover(client, resource_url=f"{server.issuer}/mcp")
            registration = await register_client(
                client,
                discovery.metadata,
                redirect_uris=(REDIRECT_URI,),
                client_name="braid",
                scopes=("mcp.read",),
            )
            assert registration.client_id
            assert server.registered_clients[0]["token_endpoint_auth_method"] == "none"

            verifier, challenge = create_pkce_pair()
            url = build_authorization_url(
                discovery.metadata,
                client_id=registration.client_id,
                redirect_uri=REDIRECT_URI,
                code_challenge=challenge,
                state="state-1",
                scopes=("mcp.read",),
                resource=f"{server.issuer}/mcp",
            )
            authorization = await client.get(url)
            assert authorization.status_code == 302
            location = authorization.headers["location"]
            query = parse_qs(urlparse(location).query)
            assert query["state"] == ["state-1"]

            tokens = await exchange_authorization_code(
                client,
                discovery.metadata,
                code=query["code"][0],
                code_verifier=verifier,
                client_id=registration.client_id,
                client_secret=None,
                redirect_uri=REDIRECT_URI,
                resource=f"{server.issuer}/mcp",
            )
    assert tokens.access_token in server.access_tokens
    assert tokens.refresh_token is not None
    assert tokens.expires_at is not None and tokens.expires_at > time.time()
    assert tokens.authorization() == f"Bearer {tokens.access_token}"


async def test_wrong_pkce_verifier_is_rejected() -> None:
    with OAuthServer() as server:
        async with httpx.AsyncClient() as client:
            discovery = await discover(client, resource_url=f"{server.issuer}/mcp")
            _, challenge = create_pkce_pair()
            code = server.issue_code(challenge=challenge, redirect_uri=REDIRECT_URI)
            with pytest.raises(OAuthError) as error:
                await exchange_authorization_code(
                    client,
                    discovery.metadata,
                    code=code,
                    code_verifier="not-the-verifier",
                    client_id="client-1",
                    client_secret=None,
                    redirect_uri=REDIRECT_URI,
                )
    assert "pkce" in str(error.value).lower()


async def test_registration_without_endpoint_requires_configured_client() -> None:
    with OAuthServer(include_registration=False) as server:
        async with httpx.AsyncClient() as client:
            discovery = await discover(client, resource_url=f"{server.issuer}/mcp")
            with pytest.raises(OAuthError) as error:
                await register_client(
                    client,
                    discovery.metadata,
                    redirect_uris=(REDIRECT_URI,),
                    client_name="braid",
                )
    assert "client_id" in str(error.value)


def test_token_store_roundtrip_uses_private_permissions(tmp_path: Path) -> None:
    path = tmp_path / "mcp_oauth.json"
    store = TokenStore(path)
    authorization = StoredAuthorization(
        metadata=AuthorizationServerMetadata(
            issuer="https://as.example.com",
            authorization_endpoint="https://as.example.com/authorize",
            token_endpoint="https://as.example.com/token",
        ),
        client=ClientRegistration(client_id="client-1"),
        tokens=TokenSet(
            access_token="token-1",
            refresh_token="refresh-1",
            expires_at=time.time() + 3600,
            scope="mcp.read",
        ),
        resource="https://mcp.example.com/mcp",
    )
    store.save("remote", authorization)

    loaded = store.load("remote")
    assert loaded is not None
    assert loaded.tokens.access_token == "token-1"
    assert loaded.tokens.refresh_token == "refresh-1"
    assert loaded.client.client_id == "client-1"
    assert loaded.metadata.token_endpoint == "https://as.example.com/token"
    assert store.servers() == ["remote"]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    assert store.remove("remote") is True
    assert store.load("remote") is None
    assert store.remove("remote") is False


def test_corrupt_token_file_is_treated_as_empty(tmp_path: Path) -> None:
    path = tmp_path / "mcp_oauth.json"
    path.write_text("{not json", encoding="utf-8")
    store = TokenStore(path)
    assert store.load("remote") is None
    assert store.servers() == []


async def test_provider_refreshes_expired_token_and_persists_it(tmp_path: Path) -> None:
    with OAuthServer() as server:
        issued = server.issue_tokens()
        refresh = str(issued["refresh_token"])
        store = TokenStore(tmp_path / "mcp_oauth.json")
        store.save(
            "remote",
            StoredAuthorization(
                metadata=metadata_for(server),
                client=ClientRegistration(client_id="client-1"),
                tokens=TokenSet(
                    access_token="stale",
                    refresh_token=refresh,
                    expires_at=time.time() - 10,
                ),
                resource=f"{server.issuer}/mcp",
            ),
        )
        async with httpx.AsyncClient() as client:
            provider = OAuthTokenProvider(store, "remote", client=client)
            header = await provider.authorization()

        assert header is not None and header.startswith("Bearer ")
        assert header != "Bearer stale"
        assert len(server.token_requests) == 1
        assert server.token_requests[0]["grant_type"] == "refresh_token"
        persisted = store.load("remote")
        assert persisted is not None
        assert persisted.tokens.access_token != "stale"
        assert persisted.tokens.expires_at is not None


async def test_provider_without_refresh_token_returns_none(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "mcp_oauth.json")
    store.save(
        "remote",
        StoredAuthorization(
            metadata=AuthorizationServerMetadata(
                issuer="https://as.example.com",
                authorization_endpoint="https://as.example.com/authorize",
                token_endpoint="https://as.example.com/token",
            ),
            client=ClientRegistration(client_id="client-1"),
            tokens=TokenSet(access_token="stale", expires_at=time.time() - 10),
            resource="https://mcp.example.com/mcp",
        ),
    )
    provider = OAuthTokenProvider(store, "remote")
    assert await provider.authorization() is None


async def test_refresh_token_request_carries_resource_and_secret() -> None:
    with OAuthServer() as server:
        issuer = server.issuer
        issued = server.issue_tokens()
        metadata = metadata_for(server)
        async with httpx.AsyncClient() as client:
            tokens = await refresh_access_token(
                client,
                metadata,
                refresh_token=str(issued["refresh_token"]),
                client_id="client-1",
                client_secret="s3cret",
                resource=f"{issuer}/mcp",
            )
        form = server.token_requests[-1]
    assert form["client_secret"] == "s3cret"
    assert form["resource"] == f"{issuer}/mcp"
    assert tokens.refresh_token is not None


def test_pkce_challenge_matches_verifier() -> None:
    verifier, challenge = create_pkce_pair()
    assert s256(verifier) == challenge
    assert 43 <= len(verifier) <= 128
