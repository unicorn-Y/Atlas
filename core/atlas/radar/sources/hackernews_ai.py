from urllib.parse import urlencode
from .base import BaseRadarSource, define_source


@define_source("hn")
class HackerNewsAI(BaseRadarSource):
    async def collect(self):
        found = {}
        for term in ("AI", "LLM", "AI agent", "MCP"):
            q = urlencode({"query":term, "tags":"story", "hitsPerPage":30})
            data = await self.json("https://hn.algolia.com/api/v1/search_by_date?" + q)
            for x in data["hits"][:30]:
                key = str(x.get("objectID", ""))
                item = self.item(key, x.get("url") or f"https://news.ycombinator.com/item?id={key}", x.get("title"),
                                 summary=x.get("story_text"), author=x.get("author"), published=x.get("created_at"),
                                 metrics={"points":x.get("points"), "comments":x.get("num_comments")})
                if item:
                    found[key] = item
        return sorted(found.values(), key=lambda i: i.published_at, reverse=True)
