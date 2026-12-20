"""Read public channel previews only. No Telegram login, private channel or Bot API."""
from html.parser import HTMLParser
import re

from ..db import canonicalize_url
from .base import BaseRadarSource, SourceError, define_source

_VOID = {"br","hr","img","meta","link","input","source","wbr","area","base","col","embed","param","track"}


class _Preview(HTMLParser):
    def __init__(self, channel):
        super().__init__()
        self.channel = channel
        self.stack = []
        self.rows = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        role = ""
        message = d.get("data-post", "")
        if self.current is None and re.fullmatch(re.escape(self.channel) + r"/[0-9]+", message, re.I):
            self.current = {"key":message,"text":[],"links":[],"date":"","views":[]}
            role = "post"
        if self.current is not None:
            classes = (d.get("class") or "").split()
            if "tgme_widget_message_text" in classes:
                role = "text"
            if "tgme_widget_message_views" in classes:
                role = "views"
            if tag=="time" and d.get("datetime"):
                self.current["date"] = d["datetime"]
            if tag=="a" and self.active("text") and (href := d.get("href", "")).startswith("https://"):
                if safe := canonicalize_url(href):
                    self.current["links"].append(safe)
            if tag=="br" and self.active("text"):
                self.current["text"].append(" ")
        if tag not in _VOID:
            self.stack.append((tag,role))

    def active(self, role):
        return any(r==role for _,r in self.stack)

    def handle_data(self, data):
        if self.current:
            for key in ("text","views"):
                if self.active(key):
                    self.current[key].append(data)

    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1,-1,-1):
            if self.stack[i][0]==tag:
                closed = self.stack[i:]
                del self.stack[i:]
                if any(role=="post" for _,role in closed):
                    self.rows.append(self.current)
                    self.current = None
                return


@define_source("telegram")
class TelegramPublic(BaseRadarSource):
    async def collect(self):
        result = []
        for channel in self.src.config_json["channels"]:
            p = _Preview(channel)
            p.feed((await self.get("https://t.me/s/" + channel)).decode("utf-8"))
            p.close()
            if not p.rows:
                raise SourceError("channel_preview_unavailable")
            for row in p.rows[-50:]:
                message = " ".join("".join(row["text"]).split())
                # Preserve the message permalink for attribution and different
                # posts about the same story; external article remains metadata.
                metrics = {"views_display":"".join(row["views"]).strip()[:20], "links":row["links"][:3]}
                i = self.item(row["key"],"https://t.me/" + row["key"],message[:180],summary=message,author=channel,
                              published=row["date"],metrics=metrics)
                if i:
                    result.append(i)
        return result
