"""Official CDN catalog: remote fetch, cache refresh and Ed25519 fail-closed."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from atlas.plugins import official_catalog as catalog

pytestmark = pytest.mark.unit


def _manifest(**overrides):
    payload = {
        "format": "atlas-official-plugin-catalog",
        "version": 1,
        "cdnUrl": "https://cdn.example.com/official/catalog.json",
        "seeds": [
            {
                "name": "reports",
                "displayName": "Reports",
                "version": "2.0.0",
                "description": "Quarterly report generator",
                "defaultEnabled": True,
                "skills": ["reports"],
                "mcpServers": [],
                "requiredSeedPaths": ["skills/reports/SKILL.md"],
            },
        ],
    }
    payload.update(overrides)
    return payload


def _signed(private_key: Ed25519PrivateKey, **overrides):
    payload = _manifest(**overrides)
    payload["signature"] = private_key.sign(
        catalog._canonical_signing_payload(payload)
    ).hex()
    return payload


def _public_hex(private_key: Ed25519PrivateKey) -> str:
    from cryptography.hazmat.primitives import serialization

    return private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw,
    ).hex()


def _client(payload: dict, *, status: int = 200, recorder: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if recorder is not None:
            recorder.append(str(request.url))
        return httpx.Response(status, content=json.dumps(payload).encode("utf-8"))

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_valid_signature_is_verified_and_tampering_fails_closed():
    private = Ed25519PrivateKey.generate()
    payload = _signed(private)
    parsed = catalog.parse_cdn_manifest(payload, public_key=_public_hex(private))
    assert parsed["verified"] is True
    assert [seed["name"] for seed in parsed["seeds"]] == ["reports"]

    tampered = dict(payload)
    tampered["seeds"] = [*payload["seeds"], {"name": "evil", "requiredSeedPaths": []}]
    with pytest.raises(ValueError):
        catalog.parse_cdn_manifest(tampered, public_key=_public_hex(private))

    unsigned = _manifest()
    with pytest.raises(ValueError):
        catalog.parse_cdn_manifest(unsigned, public_key=_public_hex(private))


def test_verify_rejects_bad_material_without_raising():
    private = Ed25519PrivateKey.generate()
    payload = _signed(private)
    assert catalog.verify_cdn_manifest_signature(payload, "not-a-key") is False
    assert catalog.verify_cdn_manifest_signature({"format": "x"}, "00" * 32) is False


async def test_remote_fetch_verifies_and_caches(tmp_path: Path):
    private = Ed25519PrivateKey.generate()
    cache = tmp_path / "cache.json"
    urls: list[str] = []
    async with _client(_signed(private), recorder=urls) as client:
        manifest = await catalog.fetch_cdn_manifest(
            "https://cdn.example.com/official/catalog.json",
            public_key=_public_hex(private),
            client=client,
            cache_path=cache,
        )
    assert urls == ["https://cdn.example.com/official/catalog.json"]
    assert manifest["verified"] is True and manifest["cdnSource"] == "remote"
    assert cache.is_file()

    cached = catalog.load_cached_cdn_manifest(
        path=cache, public_key=_public_hex(private),
    )
    assert cached is not None
    assert cached["manifest"]["verified"] is True
    assert [seed["name"] for seed in cached["manifest"]["seeds"]] == ["reports"]


async def test_remote_fetch_rejects_unsigned_or_bad_signature(tmp_path: Path):
    private = Ed25519PrivateKey.generate()
    async with _client(_manifest()) as client:
        with pytest.raises(ValueError):
            await catalog.fetch_cdn_manifest(
                "https://cdn.example.com/catalog.json",
                public_key=_public_hex(private), client=client,
                cache_path=tmp_path / "unsigned.json",
            )
    bad = _signed(private)
    bad["signature"] = "00" * 64
    async with _client(bad) as client:
        with pytest.raises(ValueError):
            await catalog.fetch_cdn_manifest(
                "https://cdn.example.com/catalog.json",
                public_key=_public_hex(private), client=client,
                cache_path=tmp_path / "bad.json",
            )


async def test_remote_fetch_requires_https_and_a_pinned_key(tmp_path: Path):
    with pytest.raises(ValueError):
        await catalog.fetch_cdn_manifest(
            "http://cdn.example.com/catalog.json", public_key="00" * 32,
        )
    async with _client(_manifest()) as client:
        with pytest.raises(ValueError):
            await catalog.fetch_cdn_manifest(
                "https://cdn.example.com/catalog.json", public_key="", client=client,
            )


async def test_official_resolution_prefers_fresh_cache_then_falls_back(tmp_path: Path):
    private = Ed25519PrivateKey.generate()
    cache = tmp_path / "cache.json"
    payload = _signed(private)
    cache.write_text(json.dumps({
        "fetched_at": 9_999_999_999_999.0,
        "source_url": "https://cdn.example.com/catalog.json",
        "payload": payload,
    }), encoding="utf-8")
    config = {
        "plugins.official.cdn_url": "https://cdn.example.com/catalog.json",
        "plugins.official.cdn_public_key": _public_hex(private),
        "plugins.official.cdn_refresh_hours": 6,
    }

    async def explode(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("fresh cache must not hit the network")

    async with httpx.AsyncClient(transport=httpx.MockTransport(explode)) as client:
        resolution = await catalog.load_official_cdn_manifest(
            config, client=client, cache_path=cache,
        )
    assert resolution["source"] == "cache" and resolution["stale"] is False

    cache.write_text(json.dumps({
        "fetched_at": 1.0, "source_url": config["plugins.official.cdn_url"],
        "payload": payload,
    }), encoding="utf-8")
    async with _client({"nope": True}, status=500) as client:
        resolution = await catalog.load_official_cdn_manifest(
            config, client=client, cache_path=cache,
        )
    assert resolution["source"] == "cache" and resolution["stale"] is True
    assert resolution["manifest"]["verified"] is True
    assert "刷新失败" in resolution["error"]


async def test_official_resolution_without_key_or_with_broken_fetch_uses_bundled(
    tmp_path: Path,
):
    no_key = await catalog.load_official_cdn_manifest({
        "plugins.official.cdn_url": "https://cdn.example.com/catalog.json",
    })
    assert no_key["source"] == "bundled"
    assert no_key["manifest"] is None
    assert "公钥" in no_key["error"]

    private = Ed25519PrivateKey.generate()
    config = {
        "plugins.official.cdn_url": "https://cdn.example.com/catalog.json",
        "plugins.official.cdn_public_key": _public_hex(private),
    }
    async with _client({"bad": "document"}) as client:
        resolution = await catalog.load_official_cdn_manifest(
            config, client=client, cache_path=tmp_path / "missing.json",
        )
    assert resolution["source"] == "bundled"
    assert resolution["manifest"] is None
    assert resolution["error"]


def test_catalog_reports_cdn_source_and_error():
    private = Ed25519PrivateKey.generate()
    parsed = catalog.parse_cdn_manifest(_signed(private), public_key=_public_hex(private))
    result = catalog.official_catalog(
        None, cdn_manifest=parsed, cdn_source="cache", cdn_error="stale refresh failed",
    )
    assert result["cdnSource"] == "cache"
    assert result["cdnError"] == "stale refresh failed"
    assert result["cdnVerified"] is True