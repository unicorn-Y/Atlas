"""Builtin registrations and public, credential-free configuration validation."""
import re

from ..models import RadarSourceConfig
from . import github_ai, hackernews_ai, hf_arxiv, playwright_xhr, rss_generic, telegram_public, x_latest  # noqa: F401
from .base import PLUGINS, public_url


def validate_source(s):
    if (not isinstance(s, RadarSourceConfig) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", s.id)
            or s.kind not in PLUGINS or not s.name.strip() or len(s.name)>100 or len(s.category)>100
            or type(s.poll_interval_sec) is not int or not 30 <= s.poll_interval_sec <= 604800):
        raise ValueError("invalid_source")
    cfg = s.config_json
    keys = {"rss":{"url"}, "telegram":{"channels"}, "x_latest":{"query","list_id","bridge_url"}}
    if not isinstance(cfg,dict) or set(cfg) - (keys.get(s.kind,set()) | {"timeout_sec"}):
        raise ValueError("unsupported_source_option")
    if "timeout_sec" in cfg and (type(cfg["timeout_sec"]) is not int or not 1 <= cfg["timeout_sec"] <= 30):
        raise ValueError("invalid_timeout")
    if s.kind == "rss" or cfg.get("bridge_url"):
        url = cfg.get("url") if s.kind == "rss" else cfg["bridge_url"]
        if not isinstance(url,str):
            raise ValueError("invalid_public_url")
        public_url(url)
    if s.kind == "telegram":
        channels = cfg.get("channels")
        if (not isinstance(channels,list) or not 1 <= len(channels) <= 12 or
                not all(isinstance(ch,str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}",ch) for ch in channels)):
            raise ValueError("invalid_public_channels")
    if s.kind == "x_latest":
        if "list_id" in cfg and (not isinstance(cfg["list_id"],str) or not re.fullmatch(r"[0-9]{1,24}",cfg["list_id"])):
            raise ValueError("invalid_list")
        if "query" in cfg and (not isinstance(cfg["query"],str) or not 1 <= len(cfg["query"].strip()) <= 256):
            raise ValueError("invalid_query")


def default_sources():
    for key, name, seconds in (
        ("hn","Hacker News · AI 最新",180),("github","GitHub · 新兴 AI 仓库",900),
        ("hf_papers","Hugging Face · 论文",1800),("hf_models","Hugging Face · 模型",1800),
        ("arxiv","arXiv · AI / CL / LG",3600),("telegram","Telegram · AI 快讯",300)):
        yield RadarSourceConfig(key,name,key,poll_interval_sec=seconds,config_json={"channels":["AI_News_CN"]} if key=="telegram" else {})
    for key,name,url in (
        ("openai","OpenAI","https://openai.com/news/rss.xml"),
        ("anthropic","Anthropic · Google 新闻索引","https://news.google.com/rss/search?q=site%3Aanthropic.com&hl=en-US&gl=US&ceid=US%3Aen"),
        ("deepmind","Google DeepMind","https://deepmind.google/blog/rss.xml"),
        ("simon","Simon Willison · AI","https://simonwillison.net/atom/everything/"),
        # RSSHub no longer publishes its old jiqizhixin route. This public news
        # index is indirect; the label distinguishes it from a publisher feed.
        ("jiqizhixin","机器之心 · Google 新闻索引","https://news.google.com/rss/search?q=site%3Ajiqizhixin.com&hl=zh-CN&gl=CN&ceid=CN%3Azh-Hans"),
        ("qbitai","量子位","https://www.qbitai.com/feed"),
        ("hf_blog","Hugging Face · 官方博客","https://huggingface.co/blog/feed.xml"),
        ("36kr","36氪 AI · Google 新闻索引","https://news.google.com/rss/search?q=site%3A36kr.com+AI&hl=zh-CN&gl=CN&ceid=CN%3Azh-Hans")):
        yield RadarSourceConfig(key,name,"rss",config_json={"url":url})
    yield RadarSourceConfig("x_latest","X · 最新","x_latest",enabled=False,requires_auth=True)
    yield RadarSourceConfig("playwright","授权 JSON Feed · 浏览器响应","playwright",enabled=False,poll_interval_sec=3600)
