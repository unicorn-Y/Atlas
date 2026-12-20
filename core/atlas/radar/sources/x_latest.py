"""Use X's published v2 API or an operator-supplied public feed; never browser cookies."""
import os
from urllib.parse import urlencode

from .base import BaseRadarSource, QuietSkip, define_source
from .rss_generic import parse_feed


@define_source("x_latest")
class XLatest(BaseRadarSource):
    async def collect(self):
        cfg = self.src.config_json
        if url := cfg.get("bridge_url"):
            return parse_feed(self, await self.get(url), url)
        bearer = os.getenv("ATLAS_RADAR_X_BEARER")
        if not bearer or not (cfg.get("list_id") or cfg.get("query")):
            raise QuietSkip("unconfigured")
        q = {"tweet.fields":"created_at,author_id","max_results":25}
        if cfg.get("list_id"):
            url = f"https://api.x.com/2/lists/{cfg['list_id']}/tweets?"
        else:
            url = "https://api.x.com/2/tweets/search/recent?"
            q.update(query=cfg["query"],sort_order="recency")
        data = await self.json(url + urlencode(q), {"Authorization":"Bearer " + bearer})
        out = []
        for x in data.get("data", [])[:25]:
            key = x.get("id")
            i = self.item(key, f"https://x.com/i/web/status/{key}", x.get("text"),summary=x.get("text"),
                          author=x.get("author_id"),published=x.get("created_at"))
            if i:
                out.append(i)
        return out
