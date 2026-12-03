"""Fetch items from every source in sources.yaml. One failing source never stops the run."""

import calendar
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)
UA = {"User-Agent": "Mozilla/5.0 (compatible; ai-trend-daily/1.0; +https://github.com/Jeinn-co/ai-trend-daily)"}
TIMEOUT = 20
WINDOW = timedelta(hours=48)

AI_WORDS = re.compile(
    r"(?<![A-Za-z])(AI|AGI|LLMs?|GPT[-\w.]*|RAG)(?![A-Za-z])"
    r"|artificial intelligence|machine learning|deep learning|neural|transformer|diffusion|"
    r"language model|openai|anthropic|claude|gemini|deepmind|llama|mistral|qwen|deepseek|kimi|"
    r"copilot|chatgpt|chatbot|agentic|inference|embedding|fine-tun|multimodal|world models?|humanoid|"
    r"人工智慧|人工智能|生成式|大模型|語言模型|语言模型|機器學習|机器学习|深度學習|深度学习|神經網路|神经网络|"
    r"智慧代理|智能體|智能体|聊天機器人|聊天机器人|算力|具身|人形機器人|人形机器人|豆包|文心|通义|元宝|智谱|月之暗面",
    re.IGNORECASE,
)


def load_sources(path="sources.yaml"):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)["sources"]


def get(url):
    r = requests.get(url, headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    return r


def is_ai(*texts):
    return bool(AI_WORDS.search(" ".join(t or "" for t in texts)))


def strip_html(html):
    return BeautifulSoup(html or "", "html.parser").get_text(" ", strip=True)


def safe_url(url):
    if not isinstance(url, str):
        return ""
    cleaned = url.strip()
    parts = urlsplit(cleaned)
    return cleaned if parts.scheme in ("http", "https") and parts.netloc else ""


def item(src, title, url, published, summary="", heat=None, extra_links=(), undated=False):
    valid_extra = []
    for link in extra_links:
        cleaned = safe_url(link.get("url"))
        if cleaned:
            valid_extra.append({**link, "url": cleaned})
    return {
        "source": src["name"],
        "group": src.get("group", src["name"]),
        "weight": src["weight"],
        "title": (title or "").strip(),
        "url": safe_url(url),
        "published": published,
        "summary": summary,
        "heat": heat,  # (kind, value) or None
        "extra_links": valid_extra,  # [{name, url}] e.g. the HN discussion page
        "undated": undated,  # trending lists have no publish date; published = this run
    }


def fetch_rss(src, now):
    feed = feedparser.parse(get(src["url"]).content)
    if not feed.entries:
        raise ValueError("feed has no entries")
    out = []
    for e in feed.entries:
        t = e.get("published_parsed") or e.get("updated_parsed")
        if not t:
            continue
        published = datetime.fromtimestamp(calendar.timegm(t), timezone.utc)
        # arXiv lists replacements too; keep only new submissions
        if e.get("arxiv_announce_type", "new") not in ("new", "cross"):
            continue
        summary = strip_html(e.get("summary", ""))
        if src.get("ai_filter") and not is_ai(e.get("title"), summary):
            continue
        out.append(item(src, e.get("title"), e.get("link"), published, summary))
    return out


def fetch_sitemap(src, now):
    xml = get(src["url"]).text
    out = []
    for loc, lastmod in re.findall(r"<loc>([^<]+)</loc>\s*<lastmod>([^<]+)</lastmod>", xml):
        if not loc.startswith(src["prefix"]) or loc.rstrip("/") == src["prefix"].rstrip("/"):
            continue
        published = datetime.fromisoformat(lastmod.replace("Z", "+00:00"))
        if now - published > WINDOW:
            continue
        # sitemaps carry no title; read it from the page itself
        soup = BeautifulSoup(get(loc).text, "html.parser")
        og = soup.find("meta", property="og:title")
        title = og["content"] if og and og.get("content") else (soup.title.string if soup.title else loc)
        out.append(item(src, title, loc, published))
    return out


def fetch_hn(src, now):
    since = int((now - WINDOW).timestamp())
    params = {
        "tags": "story",
        "numericFilters": f"points>{src.get('min_points', 100)},created_at_i>{since}",
        "hitsPerPage": 200,
    }
    hits = requests.get(src["url"], params=params, headers=UA, timeout=TIMEOUT).json()["hits"]
    out = []
    for h in hits:
        if not is_ai(h.get("title")):
            continue
        discussion = f"https://news.ycombinator.com/item?id={h['objectID']}"
        published = datetime.fromtimestamp(h["created_at_i"], timezone.utc)
        out.append(item(src, h["title"], h.get("url") or discussion, published, heat=("hn", h.get("points", 0)),
                        extra_links=[{"name": "Hacker News 討論", "url": discussion}]))
    return out


def fetch_readhub(src, now):
    # Readhub clusters Chinese tech coverage; siteCount = how many outlets reported the event
    topics = get(src["url"]).json()["data"]
    topics = topics.get("items", topics) if isinstance(topics, dict) else topics
    out = []
    for t in topics:
        summary = t.get("summary", "")
        if src.get("ai_filter") and not is_ai(t.get("title"), summary):
            continue
        published = datetime.fromisoformat(t["publishDate"].replace("Z", "+00:00"))
        out.append(item(src, t["title"], f"https://readhub.cn/topic/{t['uid']}", published, summary,
                        heat=("readhub", t.get("siteCount", 0))))
    return out


FETCHERS = {
    "rss": fetch_rss,
    "sitemap": fetch_sitemap,
    "hn": fetch_hn,
    "readhub": fetch_readhub,
}


def fetch_one(src, now):
    start = time.monotonic()
    try:
        items = [i for i in FETCHERS[src["type"]](src, now) if i["url"] and i["title"] and now - i["published"] <= WINDOW]
        items.sort(key=lambda i: i["published"], reverse=True)
        items = items[: src.get("limit", 200)]
        log.info("source ok: %s (%d items, %.1fs)", src["name"], len(items), time.monotonic() - start)
        return src["name"], items, None
    except Exception as e:  # noqa: BLE001 - any source failure is logged and skipped
        log.error("source failed: %s: %s: %s", src["name"], type(e).__name__, e)
        public_err = (
            f"HTTPError {e.response.status_code}"
            if isinstance(e, requests.HTTPError) and e.response is not None
            else type(e).__name__
        )
        return src["name"], [], public_err


def fetch_all(sources, now=None):
    now = now or datetime.now(timezone.utc)
    with ThreadPoolExecutor(12) as ex:
        results = list(ex.map(lambda s: fetch_one(s, now), sources))
    items = [i for _, found, _ in results for i in found]
    failed = {name: err for name, _, err in results if err}
    return items, failed
