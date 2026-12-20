"""
Weekly Digest — fetch, summarize, email.

Config lives in config.yaml. This file rarely needs editing.

Usage:
    python digest.py             # full run + send email
    python digest.py --dry-run   # print to terminal, no email
"""

import argparse
import hashlib
import logging
import os
import re
import sqlite3
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import anthropic as anthropic_lib
import feedparser
import httpx
import yaml
from anthropic import Anthropic
from dotenv import load_dotenv

# Shared HTTP client — connection pooling, timeouts, reused across all fetches
_http = httpx.Client(timeout=httpx.Timeout(20.0, read=60.0), follow_redirects=True)

# Whisper model cache — load once per model name per process
_whisper_models: dict = {}

load_dotenv(override=True)

# ─────────────────────────────────────────────────────────────────────────────
# LOAD CONFIG
# ─────────────────────────────────────────────────────────────────────────────

CONFIG_PATH = Path(__file__).parent / "config.yaml"

def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)

# ─────────────────────────────────────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────────────────────────────────────

Path("logs").mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[
        logging.FileHandler("logs/digest.log"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("digest")

# ─────────────────────────────────────────────────────────────────────────────
# DATABASE
# ─────────────────────────────────────────────────────────────────────────────

DB_PATH = Path(__file__).parent / "digest.db"

def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS seen (
            url_hash TEXT PRIMARY KEY,
            url      TEXT,
            seen_at  TEXT
        )
    """)
    conn.commit()
    return conn

def is_seen(conn, url: str) -> bool:
    h = hashlib.sha256(url.encode()).hexdigest()
    return conn.execute("SELECT 1 FROM seen WHERE url_hash=?", (h,)).fetchone() is not None

def mark_seen(conn, url: str):
    h = hashlib.sha256(url.encode()).hexdigest()
    conn.execute(
        "INSERT OR IGNORE INTO seen (url_hash, url, seen_at) VALUES (?,?,?)",
        (h, url, datetime.now(timezone.utc).isoformat()),
    )
    # No commit here — caller batches and commits once after the loop

# ─────────────────────────────────────────────────────────────────────────────
# FETCH
# ─────────────────────────────────────────────────────────────────────────────

def fetch_full_text(url: str) -> str:
    try:
        resp = _http.get(f"https://r.jina.ai/{url}")
        if resp.status_code == 200 and len(resp.text) > 300:
            return resp.text[:12000]
    except Exception as e:
        log.warning(f"Jina fetch failed for {url}: {e}")
    return ""

def fetch_rss_items(source: dict, cutoff: datetime, conn, max_items: int) -> list[dict]:
    log.info(f"Fetching: {source['name']}")
    feed = feedparser.parse(source["url"])
    items = []
    for entry in feed.entries[:max_items * 3]:
        pub = entry.get("published_parsed") or entry.get("updated_parsed")
        if pub:
            pub_dt = datetime(*pub[:6], tzinfo=timezone.utc)
            if pub_dt < cutoff:
                continue
        if is_seen(conn, entry.link):
            continue
        body = fetch_full_text(entry.link) or entry.get("summary", "")
        if not body:
            continue
        items.append({
            "source": source["name"],
            "title":  entry.get("title", "Untitled"),
            "url":    entry.link,
            "body":   body,
            "type":   "article",
        })
        if len(items) >= max_items:
            break
    return items

def fetch_reddit_items(source: dict, cutoff: datetime, conn, max_items: int) -> list[dict]:
    subreddit = source.get("subreddit") or source["name"].lstrip("r/").lstrip("/")
    time_window = source.get("time", "day")
    log.info(f"Fetching reddit: r/{subreddit} (top/{time_window})")

    api_url = f"https://www.reddit.com/r/{subreddit}/top.json?t={time_window}&limit={max(max_items, 3)}"
    headers = {"User-Agent": "daily-reader/1.0 by tungjustin"}
    try:
        resp = _http.get(api_url, headers=headers)
        if resp.status_code != 200:
            log.warning(f"Reddit returned {resp.status_code} for r/{subreddit}")
            return []
        data = resp.json()
    except Exception as e:
        log.warning(f"Reddit fetch failed for r/{subreddit}: {e}")
        return []

    candidates = []
    for child in data.get("data", {}).get("children", []):
        post = child.get("data", {})
        if post.get("stickied") or post.get("over_18"):
            continue
        created = post.get("created_utc")
        if created:
            created_dt = datetime.fromtimestamp(created, tz=timezone.utc)
            if created_dt < cutoff:
                continue
        candidates.append(post)

    candidates.sort(
        key=lambda p: (p.get("score", 0) + p.get("num_comments", 0), p.get("score", 0)),
        reverse=True,
    )

    items = []
    for post in candidates:
        permalink = "https://www.reddit.com" + post.get("permalink", "")
        if is_seen(conn, permalink):
            continue
        score = post.get("score", 0)
        num_comments = post.get("num_comments", 0)
        title = post.get("title", "Untitled")
        if post.get("is_self"):
            body = post.get("selftext", "").strip()
            if not body:
                continue
        else:
            link_url = post.get("url", "")
            body = fetch_full_text(link_url) if link_url else ""
            if not body:
                continue

        body = f"[Reddit r/{subreddit} — score: {score}, comments: {num_comments}]\n\n{body}"
        items.append({
            "source": source["name"],
            "title":  title,
            "url":    permalink,
            "body":   body,
            "type":   "article",
        })
        if len(items) >= max_items:
            break
    return items

_SITEMAP_NS = {
    "sm":   "http://www.sitemaps.org/schemas/sitemap/0.9",
    "news": "http://www.google.com/schemas/sitemap-news/0.9",
}

def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

def fetch_sitemap_items(source: dict, cutoff: datetime, conn, max_items: int) -> list[dict]:
    """For newsletters with no RSS feed (e.g. beehiiv sites that turned it off).

    Reads the site's sitemap.xml, keeps URLs under `path_prefix`, and pulls
    each post's full text through Jina. A post's <lastmod> is never earlier
    than its publish date, so it's used to skip old posts without fetching
    them; the publish date Jina reports then drops old posts that were
    merely edited this week. Sitemaps list posts newest first, so the scan
    stops after a couple of posts in a row that are older than the cutoff.
    """
    log.info(f"Fetching sitemap: {source['name']}")
    try:
        resp = _http.get(source["url"], headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
    except Exception as e:
        log.warning(f"Sitemap fetch failed for {source['name']}: {e}")
        return []

    prefix = source.get("path_prefix", "/p/")
    candidates = []
    for url_el in root.findall("sm:url", _SITEMAP_NS):
        loc = (url_el.findtext("sm:loc", "", _SITEMAP_NS) or "").strip()
        if prefix not in loc or is_seen(conn, loc):
            continue
        lastmod = _parse_iso(url_el.findtext("sm:lastmod", None, _SITEMAP_NS))
        if lastmod and lastmod < cutoff - timedelta(days=1):  # lastmod is date-only
            continue
        news_date = _parse_iso(url_el.findtext("news:news/news:publication_date", None, _SITEMAP_NS))
        candidates.append((loc, news_date))

    items = []
    old_in_a_row = 0
    for loc, news_date in candidates[:max_items * 4]:
        body = fetch_full_text(loc)
        if not body:
            continue
        pub_match = re.search(r"^Published Time:\s*(\S+)", body, re.MULTILINE)
        published = _parse_iso(pub_match.group(1)) if pub_match else news_date
        if published and published < cutoff:
            old_in_a_row += 1
            if old_in_a_row >= 2:
                break
            continue
        old_in_a_row = 0
        title_match = re.search(r"^Title:\s*(.+)$", body, re.MULTILINE)
        items.append({
            "source": source["name"],
            "title":  title_match.group(1).strip() if title_match else loc.rstrip("/").rsplit("/", 1)[-1],
            "url":    loc,
            "body":   body,
            "type":   "article",
        })
        if len(items) >= max_items:
            break
    return items

def fetch_podcast_items(source: dict, cutoff: datetime, conn, max_items: int, whisper_model: str) -> list[dict]:
    log.info(f"Fetching podcast: {source['name']}")
    feed = feedparser.parse(source["url"])
    items = []
    for entry in feed.entries[:max_items]:
        pub = entry.get("published_parsed") or entry.get("updated_parsed")
        if pub:
            pub_dt = datetime(*pub[:6], tzinfo=timezone.utc)
            if pub_dt < cutoff:
                continue
        audio_url = next(
            (e.href for e in entry.get("enclosures", []) if "audio" in e.get("type", "")),
            None
        )
        if not audio_url or is_seen(conn, entry.link):
            continue
        transcript = transcribe_audio(audio_url, entry.get("title", ""), whisper_model)
        if not transcript:
            continue
        items.append({
            "source": source["name"],
            "title":  entry.get("title", "Untitled"),
            "url":    entry.link,
            "body":   transcript,
            "type":   "podcast",
        })
    return items

def transcribe_audio(audio_url: str, title: str, whisper_model: str) -> str:
    try:
        import whisper
    except ImportError:
        log.error("whisper not installed — skipping podcast")
        return ""
    log.info(f"Transcribing: {title}")
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
        tmp_path = tmp.name
    try:
        with _http.stream("GET", audio_url, timeout=httpx.Timeout(120.0)) as r:
            with open(tmp_path, "wb") as f:
                for chunk in r.iter_bytes(chunk_size=8192):
                    f.write(chunk)
        if whisper_model not in _whisper_models:
            log.info(f"Loading Whisper model '{whisper_model}'...")
            _whisper_models[whisper_model] = whisper.load_model(whisper_model)
        result = _whisper_models[whisper_model].transcribe(tmp_path, fp16=False)
        return result["text"][:12000]
    except Exception as e:
        log.error(f"Transcription failed for {title}: {e}")
        return ""
    finally:
        Path(tmp_path).unlink(missing_ok=True)

# ─────────────────────────────────────────────────────────────────────────────
# SUMMARIZE
# ─────────────────────────────────────────────────────────────────────────────

client: Anthropic = None  # initialized in run() after dotenv loads

def build_prompts(persona: str) -> tuple[str, str, str]:
    article_prompt = f"""Summarize the following article for {persona}.

Format:
**TL;DR** (1 sentence)
**Key points** (3 bullets, max 15 words each)
**Why it matters** (1 sentence relevance to revenue operations or AI)

Under 120 words. Be direct, skip filler phrases.

Article: {{body}}"""

    podcast_prompt = f"""Summarize this podcast transcript for {persona}.

Format:
**Episode summary** (2 sentences)
**Top 3 takeaways** (bullets, max 15 words each)
**Best quote** (most insightful line verbatim)

Under 150 words.

Transcript: {{body}}"""

    rollup_prompt = f"""You are {persona}. Given today's article summaries, write a 3-sentence big-picture paragraph connecting the themes. What's the signal across all of these?

Summaries:
{{summaries}}"""

    return article_prompt, podcast_prompt, rollup_prompt


def summarize(item: dict, article_prompt: str, podcast_prompt: str, model: str):
    template = podcast_prompt if item["type"] == "podcast" else article_prompt
    try:
        msg = client.messages.create(
            model=model,
            max_tokens=400,
            messages=[{"role": "user", "content": template.format(body=item["body"][:10000])}]
        )
        return msg.content[0].text
    except Exception as e:
        log.error(f"Summarization failed for {item['title']}: {e}")
        return None

def generate_rollup(summaries: list[str], rollup_prompt: str, model: str) -> str:
    if len(summaries) < 2:
        return ""
    try:
        combined = "\n\n---\n\n".join(summaries[:10])
        msg = client.messages.create(
            model=model,
            max_tokens=200,
            messages=[{"role": "user", "content": rollup_prompt.format(summaries=combined)}]
        )
        return msg.content[0].text
    except Exception as e:
        log.error(f"Rollup failed: {e}")
        return ""

def generate_top5(items: list[dict], persona: str, model: str) -> list[dict]:
    """Pick 5 highest-signal items from the past week. Reuses existing summaries (no re-summarization)."""
    if len(items) <= 5:
        return [dict(it, editor_note="") for it in items]
    listing = "\n\n".join(
        f"[{i}] {it['title']} ({it['source']})\n{it['summary']}"
        for i, it in enumerate(items)
    )
    prompt = f"""You are {persona}. From these {len(items)} article/podcast summaries from the past week, pick the 5 highest-signal items — those with the most insight, novelty, or actionable takeaway for someone in this role.

For each pick, write a 1-sentence editor's note (max 25 words) on why it matters this week.

Output strictly this format, no preamble:
INDEX: <number>
NOTE: <editor's note>
---
INDEX: <number>
NOTE: <editor's note>
---
(repeat for 5 picks total)

Summaries:
{listing}"""
    try:
        msg = client.messages.create(
            model=model,
            max_tokens=600,
            messages=[{"role": "user", "content": prompt}],
        )
        text = msg.content[0].text
    except Exception as e:
        log.error(f"Top 5 generation failed: {e}")
        return []

    picks: list[dict] = []
    seen_idx: set[int] = set()
    for block in text.split("---"):
        idx_match = re.search(r"INDEX:\s*(\d+)", block)
        note_match = re.search(r"NOTE:\s*(.+?)(?=\nINDEX:|\Z)", block, re.DOTALL)
        if idx_match and note_match:
            idx = int(idx_match.group(1))
            if 0 <= idx < len(items) and idx not in seen_idx:
                seen_idx.add(idx)
                pick = dict(items[idx])
                pick["editor_note"] = note_match.group(1).strip()
                picks.append(pick)
        if len(picks) >= 5:
            break
    return picks

# ─────────────────────────────────────────────────────────────────────────────
# TWITTER SECTION (weekly, Sundays only)
# ─────────────────────────────────────────────────────────────────────────────

TWITTER_BATCH_SIZE    = 5        # fewer people per batch → more focused searches
TWITTER_BATCH_DELAY   = 3        # seconds between search batches
TWITTER_SEARCH_MODEL  = "claude-haiku-4-5-20251001"   # Haiku for cheaper tool use
TWITTER_SUMMARY_MODEL = "claude-haiku-4-5-20251001"  # Haiku for cheap summarization
TWITTER_MAX_SEARCHES  = 6        # web_search uses per batch call


def _twitter_search_batch(people_batch: list[dict], since_date: str) -> str:
    lines = []
    for p in people_batch:
        lines.append(f'- {p["name"]} (@{p["handle"]}): search for \'{p["name"]} site:x.com\' OR \'@{p["handle"]} tweet {since_date[:7]}\'')
    search_instructions = "\n".join(lines)
    prompt = f"""You MUST use the web_search tool for each of the following people to find their real, recent posts on X/Twitter since {since_date}.

For each person below, run a web search and report any actual post content you find:
{search_instructions}

IMPORTANT:
- Use web_search tool NOW — do not answer from memory or training data
- Report only actual post text found in search results, with the author name and @handle
- Include the date if visible
- Skip retweets, replies, or purely promotional content
- If a search returns no tweet content for someone, move on
- Format: "**Name (@handle)** — [post text] (date if known)"
"""

    for attempt in range(3):
        try:
            response = client.messages.create(
                model=TWITTER_SEARCH_MODEL,
                max_tokens=4000,
                tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": TWITTER_MAX_SEARCHES}],
                messages=[{"role": "user", "content": prompt}],
            )
            return "".join(b.text for b in response.content if hasattr(b, "text"))
        except anthropic_lib.RateLimitError:
            wait = 60 * (attempt + 1)
            log.warning(f"Twitter batch rate limited — waiting {wait}s (attempt {attempt + 1}/3)")
            time.sleep(wait)
        except (anthropic_lib.AuthenticationError, anthropic_lib.BadRequestError) as e:
            log.error(f"Twitter batch non-retryable error: {e}")
            return ""
    log.error("Twitter batch: rate limit retries exhausted")
    return ""


def gather_hashtag_section(since_date: str) -> str:
    """Top 10 most engaged tweets for work-relevant hashtags in the past week."""
    try:
        from twitter_people import HASHTAGS
    except ImportError:
        return ""
    tags_str = " OR ".join(HASHTAGS)
    tag_list = " ".join(HASHTAGS)
    prompt = f"""Use the web_search tool to find highly engaged tweets posted since {since_date} about RevOps, GTM, SaaS, and B2B growth.

Run searches like:
- "{tag_list} tweets {since_date[:7]}"
- "top tweets {tags_str}"
- site:x.com OR site:twitter.com {tags_str}

IMPORTANT: Use web_search tool now. Report actual tweet content found in search results.
For each tweet: @handle, tweet text, any engagement info visible, relevant hashtag.
Find 8-10 substantive posts with original insights, data, frameworks, or bold takes. Skip pure self-promotion."""

    for attempt in range(3):
        try:
            response = client.messages.create(
                model=TWITTER_SEARCH_MODEL,
                max_tokens=3000,
                tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}],
                messages=[{"role": "user", "content": prompt}],
            )
            raw = "".join(b.text for b in response.content if hasattr(b, "text"))
            if not raw.strip():
                return ""
            summary = client.messages.create(
                model=TWITTER_SUMMARY_MODEL,
                max_tokens=2000,
                messages=[{"role": "user", "content": f"""Format these top tweets as clean HTML for an email digest.

<tweets>
{raw}
</tweets>

Output a numbered list of top 10 (or fewer if less found). Each entry:
<p><strong>1. @handle</strong> — "Tweet text" <em>(~1.2k likes · #RevOps)</em></p>
Use only <p>, <strong>, <em>. Start directly with item 1. If the input contains no real tweets, output an empty string."""}],
            )
            return "".join(b.text for b in summary.content if hasattr(b, "text"))
        except anthropic_lib.RateLimitError:
            wait = 60 * (attempt + 1)
            log.warning(f"Hashtag search rate limited — waiting {wait}s")
            time.sleep(wait)
        except (anthropic_lib.AuthenticationError, anthropic_lib.BadRequestError) as e:
            log.error(f"Hashtag search non-retryable error: {e}")
            return ""
    return ""


def gather_twitter_section(since_date: str) -> str:
    try:
        from twitter_people import PEOPLE
    except ImportError:
        log.warning("twitter_people.py not found — skipping twitter section")
        return ""

    batches = [PEOPLE[i:i + TWITTER_BATCH_SIZE] for i in range(0, len(PEOPLE), TWITTER_BATCH_SIZE)][:10]
    raw_parts = []
    for i, batch in enumerate(batches, 1):
        log.info(f"Twitter search batch {i}/{len(batches)}")
        result = _twitter_search_batch(batch, since_date)
        if result.strip():
            raw_parts.append(result)
        if i < len(batches):
            time.sleep(TWITTER_BATCH_DELAY)

    if not raw_parts:
        log.warning("No tweets found — omitting twitter section")
        return ""

    raw = "\n\n---\n\n".join(raw_parts)
    log.info("Summarizing tweets by theme...")
    try:
        response = client.messages.create(
            model=TWITTER_SUMMARY_MODEL,
            max_tokens=5000,
            messages=[{"role": "user", "content": f"""These are tweets from the past week from a curated list of thinkers, founders, and researchers:

<tweets>
{raw}
</tweets>

Create a digest organized into 5–8 themes (e.g. AI/Tech, Economics, Science, Society, Ideas).
For each theme:
1. Bold thematic title as <h2>
2. A 2–4 sentence paragraph summarizing the key ideas and discussions in that category — do NOT quote tweets directly, write in your own words
3. End with: <p><em>Most interesting voice: Name (@handle) — one sentence on why their take stood out</em></p>

Rules:
- If a person posted multiple tweets on the same topic, combine them into one summary
- Never show raw tweet text
- Only include genuinely interesting content
- Output clean HTML using only <h2>, <p>, <em>, <strong>
Start directly with the first <h2> — no preamble."""}],
        )
        return "".join(b.text for b in response.content if hasattr(b, "text"))
    except Exception as e:
        log.error(f"Twitter summarization failed: {e}")
        return ""


# ─────────────────────────────────────────────────────────────────────────────
# RENDER EMAIL
# ─────────────────────────────────────────────────────────────────────────────

def render_html(items: list[dict], rollup: str, twitter_section: str = "", hashtag_section: str = "", top5: list[dict] | None = None) -> str:
    today = datetime.now().strftime("%A, %B %-d")
    sections = ""
    for item in items:
        icon = "🎙" if item["type"] == "podcast" else "📄"
        summary_html = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", item["summary"])
        summary_html = summary_html.replace("\n", "<br>")
        sections += f"""
        <div style="margin-bottom:28px;padding-bottom:24px;border-bottom:1px solid #e8e8e8">
          <p style="margin:0 0 4px;font-size:11px;color:#888;text-transform:uppercase;letter-spacing:.08em">{icon} {item['source']}</p>
          <h2 style="margin:0 0 10px;font-size:18px;font-weight:600;color:#1a1a1a;line-height:1.3">
            <a href="{item['url']}" style="color:#1a1a1a;text-decoration:none">{item['title']}</a>
          </h2>
          <div style="font-size:14px;line-height:1.7;color:#333">{summary_html}</div>
          <p style="margin:10px 0 0"><a href="{item['url']}" style="font-size:12px;color:#4f6ef7">Read full →</a></p>
        </div>"""

    rollup_section = ""
    if rollup:
        rollup_section = f"""
        <div style="background:#f5f7ff;border-left:3px solid #4f6ef7;padding:16px 20px;margin-bottom:28px;border-radius:0 8px 8px 0">
          <p style="margin:0 0 6px;font-size:11px;font-weight:600;color:#4f6ef7;text-transform:uppercase;letter-spacing:.08em">🧠 Big picture</p>
          <p style="margin:0;font-size:14px;line-height:1.7;color:#333">{rollup}</p>
        </div>"""

    top5_block = ""
    if top5:
        entries = ""
        for i, item in enumerate(top5, 1):
            icon = "🎙" if item.get("type") == "podcast" else "📄"
            note = item.get("editor_note", "")
            note_html = f'<p style="margin:6px 0 0;font-size:13px;line-height:1.6;color:#5a4a00">{note}</p>' if note else ""
            entries += f"""
          <div style="padding:14px 0;border-bottom:1px solid #f0e4b8">
            <p style="margin:0 0 4px;font-size:11px;color:#9a7a00;text-transform:uppercase;letter-spacing:.08em">{icon} {item['source']}</p>
            <h3 style="margin:0;font-size:15px;font-weight:600;color:#1a1a1a;line-height:1.3">
              <a href="{item['url']}" style="color:#1a1a1a;text-decoration:none">{i}. {item['title']}</a>
            </h3>{note_html}
          </div>"""
        top5_block = f"""
        <div style="background:#fffbf0;border:1px solid #f0e4b8;padding:18px 22px;margin-bottom:28px;border-radius:8px">
          <p style="margin:0 0 6px;font-size:11px;font-weight:700;color:#b88800;text-transform:uppercase;letter-spacing:.1em">⭐ Top 5 of the week</p>
          {entries}
        </div>"""

    twitter_block = ""
    if twitter_section:
        twitter_block = f"""
        <div style="margin-bottom:28px;padding:20px 24px;background:#f8f9ff;border-radius:8px;border:1px solid #e8ecff">
          <p style="margin:0 0 16px;font-size:11px;font-weight:700;color:#5a6ef7;text-transform:uppercase;letter-spacing:.1em">🐦 This Week on Twitter</p>
          <style>
            .tw h2{{font-size:15px;font-weight:700;color:#1a1a1a;margin:20px 0 8px;padding-bottom:4px;border-bottom:1px solid #dde1f5}}
            .tw h2:first-child{{margin-top:0}}
            .tw blockquote{{margin:8px 0;padding:10px 14px;background:#fff;border-left:3px solid #5a6ef7;border-radius:0 6px 6px 0;font-size:13px;line-height:1.6;color:#222}}
            .tw blockquote em{{font-style:normal;font-size:12px;color:#999}}
            .tw p{{margin:6px 0;font-size:13px;color:#555}}
          </style>
          <div class="tw">{twitter_section}</div>
        </div>"""

    hashtag_block = ""
    if hashtag_section:
        hashtag_block = f"""
        <div style="margin-bottom:28px;padding:16px 20px;background:#f8fff8;border-radius:8px;border:1px solid #d4edda">
          <p style="margin:0 0 12px;font-size:11px;font-weight:700;color:#2d6a4f;text-transform:uppercase;letter-spacing:.1em">🔥 Trending in RevOps / GTM / SaaS</p>
          {hashtag_section}
        </div>"""

    return f"""<!DOCTYPE html><html><body style="margin:0;padding:0;background:#f4f4f4;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif">
    <div style="max-width:600px;margin:32px auto;background:#fff;border-radius:12px;overflow:hidden;box-shadow:0 2px 12px rgba(0,0,0,.08)">
      <div style="background:#1a1a1a;padding:28px 32px">
        <p style="margin:0;font-size:11px;color:#888;text-transform:uppercase;letter-spacing:.1em">Weekly Digest</p>
        <h1 style="margin:4px 0 0;font-size:24px;font-weight:700;color:#fff">{today}</h1>
        <p style="margin:6px 0 0;font-size:13px;color:#aaa">{len(items)} items · AI-summarized</p>
      </div>
      <div style="padding:32px">{rollup_section}{top5_block}{twitter_block}{hashtag_block}{sections}
        <p style="margin:0;font-size:11px;color:#bbb;text-align:center">Your weekly digest</p>
      </div>
    </div></body></html>"""

def render_text(items: list[dict], rollup: str, twitter_section: str = "", hashtag_section: str = "", top5: list[dict] | None = None) -> str:
    today = datetime.now().strftime("%A, %B %-d")
    lines = [f"WEEKLY DIGEST — {today}", "=" * 50, ""]
    if rollup:
        lines += ["BIG PICTURE", rollup, "", "-" * 50, ""]
    if top5:
        lines += ["⭐ TOP 5 OF THE WEEK", ""]
        for i, item in enumerate(top5, 1):
            lines += [f"{i}. {item['title']} ({item['source']})"]
            if item.get("editor_note"):
                lines += [f"   {item['editor_note']}"]
            lines += [f"   {item['url']}", ""]
        lines += ["-" * 50, ""]
    if twitter_section:
        clean = re.sub(r"<[^>]+>", " ", twitter_section)
        clean = re.sub(r"\s{2,}", " ", clean).strip()
        lines += ["THIS WEEK ON TWITTER", clean, "", "-" * 50, ""]
    if hashtag_section:
        clean = re.sub(r"<[^>]+>", " ", hashtag_section)
        clean = re.sub(r"\s{2,}", " ", clean).strip()
        lines += ["🔥 TRENDING IN REVOPS / GTM / SAAS", clean, "", "-" * 50, ""]
    for item in items:
        lines += [item["source"].upper(), item["title"], item["url"], "", item["summary"], "", "-" * 50, ""]
    return "\n".join(lines)

# ─────────────────────────────────────────────────────────────────────────────
# SEND EMAIL
# ─────────────────────────────────────────────────────────────────────────────

def send_email(subject: str, html: str, text: str):
    key = os.getenv("RESEND_API_KEY")
    if not key:
        log.warning("RESEND_API_KEY not set — skipping email")
        return
    try:
        import resend
        resend.api_key = key
        resend.Emails.send({
            "from":    os.getenv("EMAIL_FROM"),
            "to":      [os.getenv("EMAIL_TO")],
            "subject": subject,
            "html":    html,
            "text":    text,
        })
        log.info(f"Email sent to {os.getenv('EMAIL_TO')}")
    except Exception as e:
        log.error(f"Email failed: {e}")

# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def run(dry_run=False):
    global client
    client = Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))

    cfg = load_config()
    s = cfg["settings"]
    sources = cfg["sources"]

    cutoff = datetime.now(timezone.utc) - timedelta(hours=s["lookback_hours"])
    conn = init_db()
    article_prompt, podcast_prompt, rollup_prompt = build_prompts(s["persona"])

    # 1. Fetch
    raw_items = []
    for source in sources:
        try:
            if source["type"] == "podcast":
                raw_items += fetch_podcast_items(source, cutoff, conn, s["max_items_per_source"], s["whisper_model"])
            elif source["type"] == "reddit":
                raw_items += fetch_reddit_items(source, cutoff, conn, s["max_items_per_source"])
            elif source["type"] == "sitemap":
                raw_items += fetch_sitemap_items(source, cutoff, conn, s["max_items_per_source"])
            else:
                raw_items += fetch_rss_items(source, cutoff, conn, s["max_items_per_source"])
        except Exception as e:
            log.error(f"Source '{source['name']}' failed: {e}")

    log.info(f"Fetched {len(raw_items)} new items")

    # 2. Twitter + hashtag sections (run regardless of RSS)
    since = (datetime.now() - timedelta(days=s.get("twitter_lookback_days", 7))).strftime("%Y-%m-%d")
    log.info(f"Fetching twitter section since {since}")
    twitter_section = gather_twitter_section(since)

    since_week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    log.info("Fetching trending hashtag tweets...")
    hashtag_section = gather_hashtag_section(since_week_ago)

    if not raw_items and not twitter_section and not hashtag_section:
        log.info("Nothing new — skipping email")
        return

    # 3. Summarize RSS items
    results, summaries_only = [], []
    for item in raw_items:
        summary = summarize(item, article_prompt, podcast_prompt, s["model"])
        if summary:
            item["summary"] = summary
            results.append(item)
            summaries_only.append(summary)
            mark_seen(conn, item["url"])
    conn.commit()  # single commit for all mark_seen calls

    # 4. Rollup + Top 5 picker (both reuse existing summaries — no extra fetch/summarize cost)
    rollup = generate_rollup(summaries_only, rollup_prompt, s["model"])
    top5 = generate_top5(results, s["persona"], s["model"])
    log.info(f"Top 5 picker selected {len(top5)} items")

    # 5. Render + send
    today = datetime.now().strftime("%b %-d, %Y")
    subject = f"Weekly RSS + Twitter Digest - {today}"
    html = render_html(results, rollup, twitter_section, hashtag_section, top5)
    text = render_text(results, rollup, twitter_section, hashtag_section, top5)

    if dry_run:
        print(text)
        return

    send_email(subject, html, text)

    # 6. Save local copy
    out = Path("logs") / f"digest-{datetime.now().strftime('%Y%m%d')}.txt"
    out.write_text(text)
    log.info(f"Saved to {out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run(dry_run=args.dry_run)
