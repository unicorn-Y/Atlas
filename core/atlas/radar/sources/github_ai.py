import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from .base import BaseRadarSource, define_source


@define_source("github")
class GitHubAI(BaseRadarSource):
    async def collect(self):
        since = (datetime.now(timezone.utc) - timedelta(days=14)).date().isoformat()
        token = os.getenv("GITHUB_TOKEN")
        headers = {"Authorization":"Bearer " + token} if token else None
        found = {}
        for topic in ("llm", "artificial-intelligence", "ai-agents"):
            query = urlencode({"q":f"topic:{topic} created:>={since} fork:false","sort":"stars","order":"desc","per_page":25})
            obj = await self.json("https://api.github.com/search/repositories?" + query, headers)
            for x in obj["items"][:25]:
                i = self.item(x.get("id"), x.get("html_url"), x.get("full_name"),
                              summary=x.get("description"), author=(x.get("owner") or {}).get("login"),
                              published=x.get("created_at"), metrics={"stars":x.get("stargazers_count")}, tags=[topic])
                if i:
                    found[i.external_id] = i
        return list(found.values())
