from urllib.parse import urlencode
from .base import BaseRadarSource, define_source
from .rss_generic import parse_feed


@define_source("hf_papers")
class HFPapers(BaseRadarSource):
    async def collect(self):
        rows = await self.json("https://huggingface.co/api/daily_papers?sort=publishedAt&limit=40")
        out = []
        for entry in rows[:40]:
            p = entry.get("paper") or {}
            key = p.get("id")
            i = self.item(key, f"https://huggingface.co/papers/{key}", p.get("title") or entry.get("title"),
                          summary=p.get("summary"), published=p.get("publishedAt") or entry.get("publishedAt"),
                          metrics={"upvotes":p.get("upvotes")}, tags=["paper"])
            if i:
                out.append(i)
        return out


@define_source("hf_models")
class HFModels(BaseRadarSource):
    async def collect(self):
        rows = await self.json("https://huggingface.co/api/models?sort=trendingScore&limit=40&expand%5B%5D=createdAt")
        out = []
        for x in rows[:40]:
            key = x.get("id")
            i = self.item(key, f"https://huggingface.co/{key}", key, author=x.get("author"),
                          published=x.get("createdAt") or x.get("lastModified"),
                          metrics={"likes":x.get("likes"), "downloads":x.get("downloads")},tags=["model"])
            if i:
                out.append(i)
        return out


@define_source("arxiv")
class ArxivAI(BaseRadarSource):
    async def collect(self):
        q = urlencode({"search_query":"cat:cs.AI OR cat:cs.CL OR cat:cs.LG", "sortBy":"submittedDate",
                       "sortOrder":"descending","max_results":50})
        url = "https://export.arxiv.org/api/query?" + q
        return parse_feed(self, await self.get(url), url)
