"""RSS 2, Atom (including arXiv), JSON Feed and ordinary RSSHub feeds."""
import json
import xml.etree.ElementTree as ET
from urllib.parse import urljoin

from .base import BaseRadarSource, SourceError, define_source


def parse_feed(source, body, base_url):
    data = body.decode("utf-8-sig").lstrip()
    if data.startswith("{"):
        doc = json.loads(data)
        if not isinstance(doc.get("items"), list):
            raise SourceError("invalid_feed")
        out = []
        for x in doc["items"][:100]:
            link = x.get("url") or x.get("external_url")
            authors = x.get("authors") or [x.get("author") or {}]
            row = source.item(x.get("id") or link, urljoin(base_url, link) if link else "",
                              x.get("title") or x.get("content_text"), summary=x.get("summary") or x.get("content_text"),
                              author=authors[0].get("name"), publisher=doc.get("title"),
                              published=x.get("date_published") or x.get("date_modified"))
            if row:
                out.append(row)
        return out
    if "<!DOCTYPE" in data.upper() or "<!ENTITY" in data.upper() or "\0" in data:
        raise SourceError("invalid_feed")
    root = ET.fromstring(data)
    tag = root.tag.rsplit("}", 1)[-1]
    if tag not in {"rss","feed","RDF"}:
        raise SourceError("invalid_feed")
    # Namespace-insensitive paths, with preference for the HTML alternate link.
    out = []
    for e in (root.findall("./{*}channel/{*}item") if tag=="rss" else root.findall("./{*}entry" if tag=="feed" else "./{*}item"))[:100]:
        def val(*keys):
            return next((t for k in keys if (t := e.findtext("{*}" + k))), "")
        link = val("link")
        if not link.strip():
            link = next((n.get("href") for n in e.findall("{*}link")
                         if n.attrib.get("rel","alternate")=="alternate" and n.get("href")), "")
        key = val("guid","id") or link
        if not link and key.startswith(("https://","http://")):
            link = key
        author = e.findtext("{*}author/{*}name") or val("author","creator")
        item = source.item(key, urljoin(base_url, link) if link else "", val("title"), summary=val("summary","description","content"),
                           author=author, publisher=val("source") or root.findtext("./{*}channel/{*}title") or root.findtext("{*}title"),
                           published=val("published","pubDate","date","updated"))
        if item:
            out.append(item)
    return out


@define_source("rss")
class RSS(BaseRadarSource):
    async def collect(self):
        url = self.src.config_json["url"]
        return parse_feed(self, await self.get(url), url)
