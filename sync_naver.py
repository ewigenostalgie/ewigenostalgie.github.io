"""Mirror public Naver Blog posts, and remove confirmed non-public copies.

Requires feedparser, requests, beautifulsoup4, markdownify.
Run from repository root: python sync_naver.py
Offline removal of owner-blocked posts only: python sync_naver.py --purge-only
"""
import argparse
import hashlib
import html
import os
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from pathlib import Path

import feedparser
import requests
from bs4 import BeautifulSoup
from markdownify import markdownify as md

BLOG_ID = "ewigenostalgie"
RSS_URL = f"https://rss.blog.naver.com/{BLOG_ID}.xml"
POSTS_DIR = "_posts"
FULL_SYNC = True
DELETE_UNAVAILABLE = True
MAX_WORKERS = 3

# Owner-confirmed private posts. Never publish them, even if a stale RSS
# entry or cached Naver page still exists. SHA-256 hides the plain ID list
# from casual inspection; it is not an access-control mechanism.
# To add a new known-private ID, insert its SHA-256 (ASCII ID, no newline).
# To intentionally republish a blocked post, remove its hash first.
BLOCKED_POST_HASHES = {
    "8e056f15c990f05e10de313969ae0b21a288347bd056e27efb7b4fe5682d1515",
    "e24ba1e31c6c547fc121c3cc66b74ebd3d37885919e8f310004270a90ed7b001",
    "f69200ff3d358ffea27823b50e71846abf61b735eb1febcb049299d608f2e69b",
    "2d0c9593d5f592a9781395d271acc1d8bfea95b914d40f0fda7bff46a353c35c",
    "19e5f1b337d58d40e788fc5c4ab5fee6513fd9b48f5b4d4f01aad3a028d2ba26",
    "c9e098433c927314017a8247323c4a866c926efda0c4137b019762f3b4a953fc",
    "17452c5826040fc3f347eb3994357a939164c81b2fd8e83d4da8ef85ef980073",
}

HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": f"https://blog.naver.com/{BLOG_ID}",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

UNAVAILABLE_MESSAGES = {
    "ì­ì ëìê±°ë ì¡´ì¬íì§ ìë ê²ìë¬¼ìëë¤",
    "ì­ì ëìê±°ë ì¡´ì¬íì§ ìë ê²ìê¸ìëë¤",
    "ì­ì ëìê±°ë ì¡´ì¬íì§ ìë ê¸ìëë¤",
    "ì¡´ì¬íì§ ìë ê²ìë¬¼ìëë¤", "ì¡´ì¬íì§ ìë ê²ìê¸ìëë¤",
    "ì¡´ì¬íì§ ìë ê¸ìëë¤", "ì­ì ë ê²ìë¬¼ìëë¤", "ì­ì ë ê²ìê¸ìëë¤",
    "ì­ì ë ê¸ìëë¤", "ë¹ê³µê° ê²ìë¬¼ìëë¤", "ë¹ê³µê° ê²ìê¸ìëë¤",
    "ë¹ê³µê° ê²ìë¬¼", "ë¹ê³µê° ê²ìê¸", "ë¹ê³µê° ê¸ìëë¤", "ë¹ê³µê°ìëë¤",
    "ì´ ê¸ì ë¹ê³µê°ìëë¤", "ì´ ê²ìê¸ì ë¹ê³µê°ìëë¤",
    "ì´ììê²ë§ ê³µê°ë ê²ìê¸ìëë¤", "ìë¡ì´ììê²ë§ ê³µê°ë ê²ìê¸ìëë¤",
    "ì´ìê³µê° ê²ìê¸ìëë¤", "ìë¡ì´ìê³µê° ê²ìê¸ìëë¤",
    "ì´ìë§ ë³¼ ì ìë ê¸ìëë¤", "ìë¡ì´ìë§ ë³¼ ì ìë ê¸ìëë¤",
    "ìì±ìë§ ë³¼ ì ìë ê¸ìëë¤", "ìì±ìë§ ë³¼ ì ìë ê²ìê¸ìëë¤",
    "ì­ì ëìê±°ë ë¹ê³µê°ë ê²ìê¸ìëë¤", "ì­ì ëìê±°ë ë¹ê³µê°ë ê²ìë¬¼ìëë¤",
    "ê²ìë¬¼ì´ ì­ì ëìê±°ë ë¹ê³µê° ìíìëë¤",
    "ê²ìê¸ì´ ì­ì ëìê±°ë ë¹ê³µê° ìíìëë¤",
}


def clean_text(value):
    return re.sub(r"\s+", " ", unicodedata.normalize(
        "NFKC", html.unescape(str(value or "")))).strip()


def normalized_notice(value):
    return re.sub(r"[\s.!?ãâ¦]+", "", clean_text(value))


NOTICE_KEYS = frozenset(normalized_notice(x) for x in UNAVAILABLE_MESSAGES)


def is_notice(value):
    return normalized_notice(value) in NOTICE_KEYS


def is_unavailable(soup, response_text):
    # Only use this page-level test if no real article body was found.
    for _, alert in re.findall(r"""alert\s*\(\s*(['"])(.*?)\1\s*\)""",
                                response_text, flags=re.S):
        key = normalized_notice(alert.replace(r"\n", " "))
        if any(notice in key for notice in NOTICE_KEYS):
            return True
    return any(is_notice(part) for part in soup.stripped_strings)


def owner_blocked(log_no):
    return hashlib.sha256(str(log_no).encode("ascii")).hexdigest() in BLOCKED_POST_HASHES


def slugify(value):
    value = re.sub(r"[^\w\sê°-í£ã±-ãã-ã£-]", "", clean_text(value))
    return re.sub(r"\s+", "-", value.strip())[:80] or "post"


def escape_yaml(value):
    return clean_text(value).replace("\\", "\\\\").replace('"', "'")


def extract_blog_info(url):
    match = re.search(r"(?:https?://)?(?:m\.)?blog\.naver\.com/([^/?#]+)/(\d+)", str(url))
    return match.groups() if match else (BLOG_ID, None)


def post_view_url(blog_id, log_no):
    return ("https://blog.naver.com/PostView.naver"
            f"?blogId={blog_id}&logNo={log_no}&redirect=Dlog"
            "&widgetTypeCall=true&directAccess=false")


def fetch_naver_body(log_no):
    """Check both Naver interfaces; explicit privacy wins over cached bodies.

    A timeout, login wall, 403/429, or unknown HTML does not prove deletion.
    Both endpoints returning 404/410 also counts as unavailable.
    """
    if owner_blocked(log_no):
        return "deleted", ""
    urls = [post_view_url(BLOG_ID, log_no), f"https://m.blog.naver.com/{BLOG_ID}/{log_no}"]
    public_body = ""
    missing_count = 0
    for url in urls:
        try:
            res = requests.get(url, headers=HEADERS, timeout=20)
            if res.status_code in (404, 410):
                missing_count += 1
                continue
            res.raise_for_status()
            soup = BeautifulSoup(res.text, "html.parser")
            endpoint_body = ""
            for selector in ("div.se-main-container", "div#postViewArea",
                             "div.post_ct", "div.se_component_wrap"):
                body = soup.select_one(selector)
                if body is None:
                    continue
                for tag in body(["script", "style", "noscript"]):
                    tag.decompose()
                if is_notice(body.get_text(" ", strip=True)):
                    return "deleted", ""
                body_md = re.sub(r"\n{3,}", "\n\n", md(str(body), heading_style="ATX")).strip()
                if body_md:
                    endpoint_body = body_md
                    break
            if endpoint_body:
                if not public_body:
                    public_body = endpoint_body
            elif is_unavailable(soup, res.text):
                return "deleted", ""
        except requests.RequestException as exc:
            print(f"Fetch failed ({log_no}): {type(exc).__name__}")
    if missing_count == len(urls):
        return "deleted", ""
    if public_body:
        return "public", public_body
    return "unknown", ""


def existing_posts():
    posts = {}
    for path in sorted(Path(POSTS_DIR).glob("*.md")):
        content = path.read_text(encoding="utf-8")
        header = content.split("\n---\n", 1)[0]
        url = re.search(r'''^original_url:\s*["']?(https?://(?:m\.)?blog\.naver\.com/[^\s"']+)''',
                        header, re.M)
        blog_id, log_no = extract_blog_info(url.group(1)) if url else (BLOG_ID, None)
        if blog_id != BLOG_ID:
            continue
        # Older archived duplicates may lack the explicit log_no field.
        # Fall back to the front matter ID or the numbered filename.
        if not log_no:
            match = (re.search(r'''^log_no:\s*["']?(\d+)''', header, re.M)
                     or re.search(r"-(\d{10,})\.md$", path.name))
            log_no = match.group(1) if match else None
        if log_no:
            posts.setdefault(log_no, []).append((path, content))
    return posts


def remove_unavailable_post(log_no, posts):
    removed = 0
    for path, _ in posts.get(log_no, []):
        if not DELETE_UNAVAILABLE:
            print("[DRY RUN] Would remove a non-public archive file.")
        elif path.exists():
            path.unlink()
            removed += 1
    return removed


def replace_body(content, body):
    parts = content.split("\n---\n", 2)
    if len(parts) != 3 or not parts[0].startswith("---\n") or not parts[1].strip().startswith("ìë¬¸:"):
        return None
    return "\n---\n".join(parts[:2]) + "\n---\n\n" + body + "\n"


def write_if_changed(path, content, previous=None):
    if content == previous:
        return False
    path.write_text(content, encoding="utf-8")
    print(f"Updated: {path.name}")
    return True


def new_post(entry, log_no, body):
    if owner_blocked(log_no):
        return False
    title = entry.get("title", "Untitled")
    try:
        dt = parsedate_to_datetime(entry.get("published", ""))
        if dt is None:
            raise ValueError("missing date")
    except (ValueError, TypeError, OverflowError):
        print(f"Missing/invalid publication date: {log_no}")
        return False
    filename = f"{dt:%Y-%m-%d}-{slugify(title)}-{log_no}.md"
    original_url = f"https://blog.naver.com/{BLOG_ID}/{log_no}"
    content = f'''---
title: "{escape_yaml(title)}"
date: {dt:%Y-%m-%d %H:%M:%S %z}
original_url: "{original_url}"
source: "Naver Blog"
log_no: "{log_no}"
---

ìë¬¸: {original_url}

---

{body}
'''
    return write_if_changed(Path(POSTS_DIR) / filename, content)


def main(purge_only=False):
    Path(POSTS_DIR).mkdir(parents=True, exist_ok=True)
    posts = existing_posts()
    # Remove owner-confirmed private posts BEFORE any network request.
    # This also removes all legacy filename duplicates with the same Naver ID.
    forced_posts = forced_files = 0
    for log_no in list(posts):
        if owner_blocked(log_no):
            count = remove_unavailable_post(log_no, posts)
            forced_posts += bool(count)
            forced_files += count
            del posts[log_no]
    print(f"Owner-blocked posts removed: {forced_posts}; files removed: {forced_files}")
    if purge_only:
        return

    try:
        feed = feedparser.parse(RSS_URL)
        recent = {}
        for entry in feed.entries:
            blog_id, log_no = extract_blog_info(entry.get("link", ""))
            if blog_id == BLOG_ID and log_no and not owner_blocked(log_no):
                recent[log_no] = entry
    except Exception as exc:
        print(f"RSS fetch failed: {type(exc).__name__}; checking archived posts anyway.")
        recent = {}

    full = FULL_SYNC or os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    targets = list(recent) + [log_no for log_no, files in posts.items()
                             if log_no not in recent and (full or len(files) > 1)]
    print(f"Mode: {'full archive' if full else 'recent RSS'}; targets: {len(targets)}")
    fetched = updated = failed = confirmed_unavailable = duplicates_removed = 0
    deleted_posts, deleted_files = forced_posts, forced_files

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        for log_no, (status, body) in zip(targets, executor.map(fetch_naver_body, targets)):
            if status == "deleted":
                confirmed_unavailable += 1
                removed = remove_unavailable_post(log_no, posts)
                deleted_posts += bool(removed)
                deleted_files += removed
                continue
            if status != "public" or not body:
                failed += 1
                print(f"WARNING: Unable to verify {log_no}; existing content preserved.")
                continue
            fetched += 1
            if log_no not in posts:
                if log_no in recent:
                    updated += int(new_post(recent[log_no], log_no, body))
                continue
            files = posts[log_no]
            path, previous = min(files, key=lambda x: (
                not x[0].name.endswith(f"-{log_no}.md"), x[0].name))
            content = replace_body(previous, body)
            if content is None:
                failed += 1
                print(f"WARNING: Unrecognized archive format ({log_no}); preserved.")
                continue
            if log_no in recent and recent[log_no].get("title"):
                title = escape_yaml(recent[log_no]["title"])
                header, rest = content.split("\n---\n", 1)
                header = re.sub(r"(?m)^title:.*$", lambda _: f'title: "{title}"', header, count=1)
                content = header + "\n---\n" + rest
            updated += int(write_if_changed(path, content, previous))
            for duplicate, _ in files:
                if duplicate != path:
                    duplicate.unlink(missing_ok=True)
                    duplicates_removed += 1

    print("\nSYNC REPORT")
    print(f"Checked posts: {len(targets)}")
    print(f"Public posts: {fetched}")
    print(f"Updated/new posts: {updated}")
    print(f"Unavailable posts: {confirmed_unavailable}")
    print(f"Deleted posts: {deleted_posts}")
    print(f"Deleted files: {deleted_files}")
    print(f"Duplicates removed: {duplicates_removed}")
    print(f"Failures: {failed}")
    if failed:
        print("WARNING: Unverified posts need review; network failure is not proof of deletion.")
    # Allow the workflow to commit confirmed removals even if Naver is down.
    if not (fetched or confirmed_unavailable or deleted_files):
        if targets or not recent:
            raise SystemExit("No posts could be verified; retry required.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--purge-only", action="store_true",
                        help="Remove owner-blocked archive copies without contacting Naver.")
    main(parser.parse_args().purge_only)