"""Deterministic payloads only; no live platform, proxy, profile, token or personal data."""
import asyncio
import importlib.util
import ipaddress
import json
import socket
import sqlite3
import ssl
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from time import time

import pytest

from atlas.radar.db import RadarDB, canonicalize_url
from atlas.radar.models import RadarItem, RadarSourceConfig
from atlas.radar.scheduler import RadarScheduler
from atlas.radar.sources import base
from atlas.radar.sources.registry import PLUGINS, default_sources, validate_source

pytestmark = pytest.mark.unit
URL = "https://feed.example/story"
DATE = "2025-01-02T10:00:00Z"
RSS = f"<rss><channel><item><title>AI model news</title><guid>story</guid><link>{URL}</link><pubDate>Thu, 02 Jan 2025 10:00:00 GMT</pubDate></item></channel></rss>".encode()
ATOM = f'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>paper</id><title>AI model news</title><link rel="alternate" href="{URL}"/><published>{DATE}</published></entry></feed>'.encode()
JSON_FEED = json.dumps({"items":[{"id":"story","url":URL,"title":"AI model news","date_published":DATE}]}).encode()


def make_source(kind, **config):
    return RadarSourceConfig("fixture", "Fixture", kind, config_json=config)


def collect(s, body, expected, *, expect_auth=False):
    async def fetch(url, *, headers=None):
        assert url.startswith(expected)
        assert bool(headers)==expect_auth
        return body if isinstance(body,bytes) else json.dumps(body).encode()
    validate_source(s)
    return asyncio.run(PLUGINS[s.kind](s,fetch).collect())


@pytest.mark.parametrize("kind,config,body,url", [
    ("hn",{},{"hits":[{"objectID":"story","url":URL,"created_at":DATE,"title":"AI model news","points":4}]},"https://hn.algolia.com/api/v1/search_by_date?"),
    ("github",{},{"items":[{"id":"story","full_name":"org/repo","html_url":URL,"created_at":DATE,"stargazers_count":8}]},"https://api.github.com/search/repositories?"),
    ("hf_papers",{},[{"paper":{"id":"paper","title":"AI model news","publishedAt":DATE}}],"https://huggingface.co/api/daily_papers?"),
    ("hf_models",{},[{"id":"org/model","createdAt":DATE}],"https://huggingface.co/api/models?"),
    ("arxiv",{},ATOM,"https://export.arxiv.org/api/query?"),
    ("rss",{"url":URL},RSS,URL), ("rss",{"url":URL},ATOM,URL), ("rss",{"url":URL},JSON_FEED,URL),
    ("x_latest",{"bridge_url":URL},RSS,URL),
])
def test_public_adapters(kind,config,body,url,monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN",raising=False)
    rows = collect(make_source(kind,**config),body,url)
    assert len(rows)==1 and rows[0].published_at=="2025-01-02T10:00:00+00:00"
    assert rows[0].source_id=="fixture" and rows[0].platform==kind and rows[0].title


def test_preview_extracts_only_channel_messages():
    html = f'''<div data-post="Other/2"><div class="tgme_widget_message_text">ignore</div></div>
    <div class="tgme_widget_message" data-post="NewsAI/42"><div class="tgme_widget_message_text">
    Model <b>AI</b> <a href="{URL}">release</a></div><span class="tgme_widget_message_views">1.1K</span>
    <time datetime="{DATE}"></time></div>'''.encode()
    row, = collect(make_source("telegram",channels=["NewsAI"]),html,"https://t.me/s/NewsAI")
    assert row.external_id=="NewsAI/42" and row.title=="Model AI release" and row.url=="https://t.me/NewsAI/42"
    assert row.metrics_json=={"views_display":"1.1K","links":[URL]} and row.published_at.startswith("2025-01")


@pytest.mark.parametrize("cfg,path", [({"query":"agent release"},"tweets/search/recent?"),({"list_id":"42"},"lists/42/tweets?")])
def test_x_documented_api(cfg,path,monkeypatch):
    monkeypatch.setenv("ATLAS_RADAR_X_BEARER","synthetic-fixture")
    row, = collect(make_source("x_latest",**cfg),{"data":[{"id":"42","text":"AI","created_at":DATE}]},
                   "https://api.x.com/2/"+path,expect_auth=True)
    assert row.external_id=="42" and row.url.endswith("/42")


def test_quiet_optional_states_do_not_use_network(monkeypatch):
    async def nope(*args,**kwargs):
        pytest.fail("unexpected network")
    monkeypatch.delenv("ATLAS_RADAR_X_BEARER",raising=False)
    monkeypatch.setattr(importlib.util,"find_spec",lambda name:None)
    for s,status in [(make_source("x_latest",query="test"),"unconfigured"),(make_source("playwright"),"missing_optional_dep"),
                     (replace(make_source("playwright"),enabled=False),"disabled")]:
        with pytest.raises(base.QuietSkip,match=status):
            asyncio.run(PLUGINS[s.kind](s,nope).collect())


def test_db_identity_state_fts_defaults(tmp_path):
    path = tmp_path/"fixture.sqlite"
    db = RadarDB(path)
    assert len(db.list_sources())==len(list(default_sources()))
    src = replace(db.get_source("telegram"),enabled=False)
    db.save_source(src)
    assert not RadarDB(path).get_source("telegram").enabled
    i = RadarItem("one","rss","a",URL+"?utm_source=sample#fragment","ai release")
    key = db.upsert_item(i)
    with db.transaction() as c:
        c.execute("UPDATE radar_items SET saved_to_cortex=1,is_read=1,is_starred=1,is_dismissed=1 WHERE id=?",(key,))
    assert key==db.upsert_item(replace(i,external_id="mirror",url=URL,metrics_json={"votes":5},title="new benchmark"))
    other = db.upsert_item(replace(i,source_id="two"))
    assert other!=key
    assert db.search_ids('bench* " OR )')==[] and db.search_ids("benchmark")==[key]
    with db.connect() as c:
        row = dict(c.execute("SELECT * FROM radar_items WHERE id=?",(key,)).fetchone())
        assert all(row[f] for f in ("saved_to_cortex","is_read","is_starred","is_dismissed"))
        assert json.loads(row["metrics_json"])=={"votes":5}
        assert c.execute("PRAGMA journal_mode").fetchone()[0]=="wal"
        assert c.execute("PRAGMA busy_timeout").fetchone()[0]==5000
    assert canonicalize_url("javascript:alert")==""
    assert canonicalize_url(URL+"?access_token=synthetic")==""
    for s in db.list_sources():
        db.delete_source(s.id)
    assert not RadarDB(path).list_sources()  # no surprise reseeding after user deletes everything


def test_db_concurrent_replication_and_foreign_db_refusal(tmp_path):
    db = RadarDB(tmp_path/"radar.db")
    item = RadarItem("one","rss","a",URL,"sample")
    with ThreadPoolExecutor(4) as ex:
        assert len(set(ex.map(db.upsert_item,[item]*16)))==1
    path = tmp_path/"foreign.db"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE existing(id TEXT)")
    with pytest.raises(ValueError,match="not_a_radar"):
        RadarDB(path)
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT name FROM sqlite_master").fetchall()==[("existing",)]


@pytest.mark.parametrize("kind,cfg",[
    ("rss",{"url":"file:///etc/example"}),("rss",{"url":"https://localhost/path"}),("rss",{"url":"https://reader@feed.example/path"}),
    ("rss",{"url":URL+"?access_token=sample"}),("telegram",{"channels":["not/a/channel"]}),
    ("x_latest",{"auth_token":"synthetic"}),("playwright",{"profile":"arbitrary"}),
    ("rss",{"url":URL,"timeout_sec":True}),
])
def test_reject_non_public_or_unsupported_config(kind,cfg):
    with pytest.raises(ValueError):
        validate_source(make_source(kind,**cfg))


def test_transport_pins_ip_validates_tls_honors_proxy(monkeypatch):
    import urllib3

    ip = str(ipaddress.IPv4Address(0xc0000201))  # documentation range, authorized synthetic stub only
    proxy = "https://proxy.example"
    called = {}
    class Response:
        status = 200
        headers = {}
        def __enter__(self):
            return self
        def __exit__(self,*a):
            pass
        def read1(self,*a,**kw):
            return b""
    class Manager:
        def __init__(self, actual_proxy, **kw):
            called.update(proxy=actual_proxy,tls=kw)
        def request(self,method,dest,**kw):
            called.update(dest=dest,request=kw)
            return Response()
        def clear(self):
            pass
    monkeypatch.setattr(socket,"getaddrinfo",lambda *a,**kw:[(0,0,0,"",(ip,443))])
    monkeypatch.setattr(base,"_public_ip",lambda value:str(value)==ip)
    # 1. Proxy mode sends hostname URL to proxy (remote DNS, avoids local DNS poisoning)
    monkeypatch.setattr(base,"_proxy_for",lambda h:proxy)
    monkeypatch.setattr(urllib3,"ProxyManager",Manager)
    assert asyncio.run(base.public_fetch(URL, timeout=4))==b""
    assert called["proxy"] == proxy and called["tls"]["cert_reqs"] == ssl.CERT_REQUIRED
    assert not {"server_hostname", "assert_hostname"} & called["tls"].keys()
    assert called["tls"]["ssl_context"].check_hostname
    assert called["tls"]["proxy_ssl_context"].check_hostname
    assert called["dest"]==URL and called["request"]["headers"]["Host"]=="feed.example"
    assert called["request"]["redirect"] is False and called["request"]["retries"] is False
    # 2. Direct mode pins validated public IP and rejects non-public IPs
    direct = {}
    class DirectManager:
        def __init__(self, **kw):
            direct.update(tls=kw)
        def request(self,method,dest,**kw):
            direct.update(dest=dest,request=kw)
            return Response()
        def clear(self):
            pass
    monkeypatch.setattr(base,"_proxy_for",lambda h:None)
    monkeypatch.setattr(urllib3,"PoolManager",DirectManager)
    assert asyncio.run(base.public_fetch(URL, timeout=4))==b""
    assert direct["tls"]["server_hostname"] == direct["tls"]["assert_hostname"] == "feed.example"
    assert direct["tls"]["cert_reqs"] == ssl.CERT_REQUIRED
    assert ip in direct["dest"] and direct["request"]["headers"]["Host"]=="feed.example"
    Response.status = 302
    with pytest.raises(base.SourceError,match="http_302"):
        asyncio.run(base.public_fetch(URL, timeout=4))
    monkeypatch.setattr(base,"_public_ip",lambda value:False)
    with pytest.raises(base.SourceError,match="unsafe_destination"):
        asyncio.run(base.public_fetch(URL, timeout=4))


def test_scheduler_isolation_batch_and_redaction(tmp_path):
    db = RadarDB(tmp_path/"radar.db")
    for s in db.list_sources():
        db.delete_source(s.id)
    for key in ("good","bad"):
        db.save_source(RadarSourceConfig(key,key,"rss",config_json={"url":f"https://feed.example/{key}"}))
    ticks = []
    async def fetch(url,*,headers=None):
        if url.endswith("bad"):
            raise RuntimeError("synthetic private details must not surface")
        return RSS
    async def run():
        sched = RadarScheduler(db,fetcher=fetch,pipeline=lambda db:ticks.append(1))
        assert (await sched.poll_source("gone"))["status"]=="not_found"
        rows = await sched.poll_all_enabled()
        assert {r["source_id"]:r["status"] for r in rows}=={"bad":"error","good":"ok"}
        assert (await sched.poll_source("good"))["status"]=="cooldown"
        await sched.start()
        await sched.stop()
    asyncio.run(run())
    assert ticks==[1] and db.search_ids("model")
    health = {h.source_id:h for h in db.list_health()}
    assert health["bad"].last_error=="collection_failed" and health["bad"].consecutive_failures==1
    assert health["good"].last_success_at and health["good"].items_fetched==1

def test_proxy_env_precedence(monkeypatch):
    for k in ("HTTPS_PROXY","https_proxy","HTTP_PROXY","http_proxy","NO_PROXY","no_proxy","REQUEST_METHOD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HTTP_PROXY","http://proxy.example")
    assert base._proxy_for("feed.example")=="http://proxy.example"
    monkeypatch.setenv("HTTPS_PROXY","https://secure.example")
    assert base._proxy_for("feed.example")=="https://secure.example"
    monkeypatch.setenv("NO_PROXY","feed.example")
    assert base._proxy_for("feed.example") is None


@pytest.mark.parametrize("http_status",[403,429])
def test_rate_backoff_and_quiet_health(tmp_path, monkeypatch, http_status):
    db = RadarDB(tmp_path/"radar.db")
    monkeypatch.delenv("ATLAS_RADAR_X_BEARER",raising=False)
    db.save_source(replace(db.get_source("x_latest"),enabled=True))
    async def limited(url,*,headers=None):
        raise base.RateLimit(http_status,"7200")
    async def run():
        sched = RadarScheduler(db,fetcher=limited,pipeline=lambda db:None)
        assert (await sched.poll_source("hn"))["status"]=="error"
        assert (await sched.poll_source("x_latest"))["status"]=="unconfigured"
        # Database deadline survives object recreation and manual poll.
        restarted = RadarScheduler(RadarDB(db.path),fetcher=limited)
        assert (await restarted.poll_source("hn"))["status"]=="cooldown"
    asyncio.run(run())
    assert db.retry_until("hn") > time()+7100
    health = {h.source_id:h for h in db.list_health()}
    assert health["hn"].last_error==f"http_{http_status}"
    assert health["x_latest"].consecutive_failures==0 and health["x_latest"].last_error==""


@pytest.mark.parametrize("bad", ["  - Anthropic", "| Anthropic", "AI! - Anthropic", "---"])
def test_reject_fragment_before_storage(bad):
    source = base.BaseRadarSource(make_source("rss", url=URL))
    assert source.item("entry", URL, bad, publisher="Anthropic") is None


@pytest.mark.parametrize("description,expected", [
    ("Model release - Anthropic", ""),
    ("Model release", ""),
    ("Anthropic", ""),
    (" Modelrelease ", ""),
    ("Model release - Anthropic: Additional details", "Additional details"),
    ("Model release — 对比详情", "对比详情"),
    ("独立摘要" * 100, ("独立摘要" * 100)[:320]),
])
def test_feed_publisher_and_summary_before_storage(description, expected):
    body = f"""<rss><channel><item><guid>article</guid><link>{URL}</link>
    <title>Model release - Anthropic</title><source>Anthropic</source>
    <description>{description}</description></item></channel></rss>""".encode()
    item, = collect(make_source("rss", url=URL), body, URL)
    assert item.title == "Model release" and item.summary == expected
    assert item.published_at == "" and item.fetched_at


@pytest.mark.parametrize("interrupt,succeeds,expected_calls", [
    (ssl.SSLEOFError("interrupted"), True, 2),
    (TimeoutError("timed out"), False, 2),
    (base.RemoteDisconnected(), True, 2),
    (ssl.SSLCertVerificationError("invalid chain"), False, 1),
    (ssl.SSLError("incompatible protocol"), False, 1),
    (base.RateLimit(429, "60"), False, 1),
])
def test_one_retry_only_for_transient_read(monkeypatch, interrupt, succeeds, expected_calls):
    from urllib3.exceptions import ProtocolError

    calls = []
    def read(url, headers, deadline):
        calls.append(deadline)
        if succeeds and len(calls) == 2:
            return b"done"
        if isinstance(interrupt, base.RemoteDisconnected):
            raise ProtocolError("peer closed", interrupt)
        raise interrupt

    monkeypatch.setattr(base, "_read_once", read)
    if succeeds:
        assert asyncio.run(base.public_fetch(URL)) == b"done"
    else:
        with pytest.raises(type(interrupt)):
            asyncio.run(base.public_fetch(URL))
    assert len(calls) == expected_calls and len(set(calls)) == 1


def test_scheduler_serializes_shared_feed_host_and_keeps_other_host_parallel(tmp_path):
    from time import monotonic
    from urllib.parse import urlsplit

    db = RadarDB(tmp_path / "radar.db")
    for source in db.list_sources():
        db.delete_source(source.id)
    for index, host in enumerate(["one.example", "one.example", "two.example"]):
        db.save_source(RadarSourceConfig(str(index), str(index), "rss",
                                        config_json={"url": f"https://{host}/{index}"}))
    spans = {}
    async def fetch(url, *, headers=None):
        host = urlsplit(url).hostname
        start = monotonic()
        await asyncio.sleep(0.15)
        spans.setdefault(host, []).append((start, monotonic()))
        return RSS
    async def run():
        scheduler = RadarScheduler(db, fetcher=fetch, pipeline=lambda db: None)
        assert all(row["status"] == "ok" for row in await scheduler.poll_all_enabled())
    asyncio.run(run())
    first, second = spans["one.example"]
    (other,) = spans["two.example"]
    assert second[0] - first[1] >= 1.5
    assert max(first[0], other[0]) < min(first[1], other[1])


def test_host_retry_after_suppresses_waiting_sibling(monkeypatch):
    from atlas.radar.scheduler import _HostGate
    calls = []
    def deny(url, headers, deadline):
        calls.append(url)
        raise base.RateLimit(429, "120")
    monkeypatch.setattr(base, "_read_once", deny)
    async def run():
        gate = _HostGate()
        errors = await asyncio.gather(*(base.public_fetch(URL, host_gate=gate) for _ in range(2)),
                                      return_exceptions=True)
        assert all(isinstance(e, base.RateLimit) and e.not_before >= time() + 118 for e in errors)
    asyncio.run(run())
    assert calls == [URL]


def test_all_redirects_validated_and_paced_with_one_retry_budget(monkeypatch):
    from urllib.parse import urlsplit
    visited = []
    attempts = {}
    async def gate(host, operation):
        visited.append(host)
        return await operation()
    def read(url, headers, deadline):
        host = urlsplit(url).hostname
        attempts[host] = attempts.get(host, 0) + 1
        if host == "feed.example":
            if attempts[host] == 1:
                raise TimeoutError()
            return base._Redirect(302, "https://other.example/article")
        raise base.RemoteDisconnected()
    monkeypatch.setattr(base, "_read_once", read)
    with pytest.raises(base.RemoteDisconnected):
        asyncio.run(base.public_fetch(URL, host_gate=gate))
    assert visited == ["feed.example", "feed.example", "other.example"]
    visits = []
    def redirect(url, headers, deadline):
        visits.append(url)
        return base._Redirect(301, url)
    monkeypatch.setattr(base, "_read_once", redirect)
    with pytest.raises(base.SourceError, match="http_301"):
        asyncio.run(base.public_fetch(URL))
    assert visits == [URL] * 4
    monkeypatch.setattr(base, "_read_once", lambda *args: base._Redirect(302, "file:///example"))
    with pytest.raises(ValueError):
        asyncio.run(base.public_fetch(URL))
    monkeypatch.setattr(base, "_read_once", lambda *args: base._Redirect(302, "https://api.x.com/"))
    with pytest.raises(base.SourceError, match="invalid_headers"):
        asyncio.run(base.public_fetch("https://api.github.com/", headers={"Authorization": "synthetic"}))


def test_real_loopback_connect_tls_sni_hostname_and_trust(tmp_path, monkeypatch):
    """Private fixture only. CONNECT target never resolved locally or contacted externally."""
    from datetime import datetime, timedelta, timezone
    from threading import Thread
    from socketserver import BaseRequestHandler, ThreadingTCPServer
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    from urllib3.exceptions import SSLError

    def cert(subject, signer, public_key, sign_key, ca):
        now = datetime.now(timezone.utc)
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(signer)
                   .public_key(public_key).serial_number(x509.random_serial_number())
                   .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=1))
                   .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
                   .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
                   .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(sign_key.public_key()), critical=False)
                   .add_extension(x509.KeyUsage(True, False, False, False, False, ca, ca, False, False), critical=True))
        if not ca:
            builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName("feed.example")]), False)
        return builder.sign(sign_key, hashes.SHA256())

    ca_key, key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Radar Test CA")])
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "feed.example")])
    ca = cert(issuer, issuer, ca_key.public_key(), ca_key, True)
    server_cert = cert(name, issuer, key.public_key(), ca_key, False)
    pem = serialization.Encoding.PEM
    ca_file, crt_file, key_file = (tmp_path / n for n in ("ca.pem", "leaf.pem", "fixture.key"))
    ca_file.write_bytes(ca.public_bytes(pem))
    crt_file.write_bytes(server_cert.public_bytes(pem))
    key_file.write_bytes(key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(crt_file, key_file)
    connects, snis, origins = [], [], []
    tls.set_servername_callback(lambda sock, sni, ctx: snis.append(sni))
    class Endpoint(BaseRequestHandler):
        def handle(self):
            with self.request.makefile("rb") as incoming:
                connects.append(incoming.readline().split()[1].decode())
                while incoming.readline() not in (b"\r\n", b""):
                    pass
            self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            try:
                channel = tls.wrap_socket(self.request, server_side=True)
            except ssl.SSLError:
                return
            with channel, channel.makefile("rb") as request:
                lines = []
                while (line := request.readline()) not in (b"\r\n", b""):
                    lines.append(line.strip().lower())
                origins.append(lines)
                channel.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
    with ThreadingTCPServer(("localhost", 0), Endpoint) as server:
        runner = Thread(target=server.serve_forever, daemon=True)
        runner.start()
        try:
            monkeypatch.setattr(base, "_proxy_for", lambda host: f"http://localhost:{server.server_address[1]}")
            monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
            assert asyncio.run(base.public_fetch(URL)) == b"ok"
            with pytest.raises(SSLError):
                asyncio.run(base.public_fetch("https://wrong.example/story"))
            monkeypatch.delenv("SSL_CERT_FILE")
            with pytest.raises(SSLError):
                asyncio.run(base.public_fetch(URL))
        finally:
            server.shutdown()
            runner.join(5)
    assert connects == ["feed.example:443", "wrong.example:443", "feed.example:443"]
    assert snis == ["feed.example", "wrong.example", "feed.example"]
    assert len(origins) == 1 and b"host: feed.example" in origins[0]
