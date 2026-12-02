
import os
import re
import html
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from email.utils import parsedate_to_datetime

import feedparser
import requests
from bs4 import BeautifulSoup
from markdownify import markdownify as md


RSS_URL = "https://rss.blog.naver.com/ewigenostalgie.xml"
BLOG_ID = "ewigenostalgie"
POSTS_DIR = "_posts"

MAX_WORKERS = 3

# True: every sync checks all archived posts.
# False: only recent RSS entries are checked.
FULL_SYNC = True

# True: actually delete unavailable posts.
# False: only report posts that would be deleted.
DELETE_UNAVAILABLE = True

HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": f"https://blog.naver.com/{BLOG_ID}",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

UNAVAILABLE_MESSAGES = {
    "삭제되었거나 존재하지 않는 게시물입니다",
    "삭제되었거나 존재하지 않는 게시글입니다",
    "존재하지 않는 게시물입니다",
    "존재하지 않는 게시글입니다",
    "삭제된 게시물입니다",
    "삭제된 게시글입니다",
    "비공개 게시물입니다",
    "비공개 게시글입니다",
    "비공개 게시물",
    "비공개 게시글",
    "이웃에게만 공개된 게시글입니다",
    "서로이웃에게만 공개된 게시글입니다",
}


def clean_text(text):
    if not text:
        return ""

    text = html.unescape(str(text))
    text = unicodedata.normalize("NFKC", text)

    return re.sub(r"\s+", " ", text).strip()


def slugify(text):
    text = clean_text(text)

    text = re.sub(
        r"[^\w\s가-힣ㄱ-ㅎㅏ-ㅣ-]",
        "",
        text,
        flags=re.UNICODE,
    )

    text = re.sub(r"\s+", "-", text.strip())

    return text[:80] or "post"


def escape_yaml(text):
    return clean_text(text).replace(
        "\\", "\\\\"
    ).replace('"', "'")


def extract_blog_info(url):
    match = re.search(
        r"(?:https?://)?(?:m\.)?blog\.naver\.com/([^/?#]+)/(\d+)",
        url,
    )

    if not match:
        return BLOG_ID, None

    return match.group(1), match.group(2)


def post_view_url(blog_id, log_no):
    return (
        "https://blog.naver.com/PostView.naver"
        f"?blogId={blog_id}"
        f"&logNo={log_no}"
        "&redirect=Dlog"
        "&widgetTypeCall=true"
        "&directAccess=false"
    )


def is_unavailable(soup, response_text):
    """Check explicit Naver deletion or privacy messages."""

    alerts = re.findall(
        r"""alert\s*\(\s*['"]([^'"]+)['"]\s*\)""",
        response_text,
    )

    messages = alerts + list(soup.stripped_strings)

    normalized_messages = {
        clean_text(message).rstrip(".! ")
        for message in messages
    }

    return bool(
        normalized_messages & UNAVAILABLE_MESSAGES
    )


def fetch_naver_body(link):
    """
    Return (status, body).

    public:
        The original post is publicly accessible.

    deleted:
        The post is explicitly unavailable on both endpoints.

    unknown:
        Temporary error, blocked request, or uncertain status.
    """

    blog_id, log_no = extract_blog_info(link)

    if not log_no:
        return "unknown", ""

    urls = [
        post_view_url(blog_id, log_no),
        f"https://m.blog.naver.com/{blog_id}/{log_no}",
    ]

    unavailable_count = 0

    for url in urls:
        try:
            res = requests.get(
                url,
                headers=HEADERS,
                timeout=20,
            )

            res.raise_for_status()

            soup = BeautifulSoup(
                res.text,
                "html.parser",
            )

            # First check whether a public body exists.
            for selector in [
                "div.se-main-container",
                "div#postViewArea",
                "div.post_ct",
                "div.se_component_wrap",
            ]:
                body = soup.select_one(selector)

                if body is None:
                    continue

                for tag in body(
                    ["script", "style", "noscript"]
                ):
                    tag.decompose()

                body_md = md(
                    str(body),
                    heading_style="ATX",
                )

                body_md = re.sub(
                    r"\n{3,}",
                    "\n\n",
                    body_md,
                ).strip()

                if body_md:
                    return "public", body_md

            # No body found: look for explicit unavailability.
            if is_unavailable(soup, res.text):
                unavailable_count += 1

        except Exception as exc:
            print(
                f"Fetch failed ({log_no}): "
                f"{type(exc).__name__}"
            )

    # Both PC and mobile must confirm unavailability.
    if unavailable_count == len(urls):
        return "deleted", ""

    # Never delete a post merely because fetching failed.
    return "unknown", ""


def existing_posts():
    """Read Naver IDs from existing Markdown files."""

    posts = {}

    for path in sorted(Path(POSTS_DIR).glob("*.md")):
        content = path.read_text(encoding="utf-8")

        header = content.split("\n---\n", 1)[0]

        match = re.search(
            r'^original_url:\s*["\']?'
            r'(https?://(?:m\.)?blog\.naver\.com/[^\s"\']+)',
            header,
            re.M,
        )

        if not match:
            continue

        blog_id, log_no = extract_blog_info(
            match.group(1)
        )

        if blog_id == BLOG_ID and log_no:
            posts.setdefault(log_no, []).append(
                (path, content)
            )

    return posts


def replace_body(content, body):
    """Preserve metadata and existing page URL."""

    parts = content.split("\n---\n", 2)

    if len(parts) != 3:
        return None

    if not parts[0].startswith("---\n"):
        return None

    if not parts[1].strip().startswith("원문:"):
        return None

    return (
        "\n---\n".join(parts[:2])
        + "\n---\n\n"
        + body
        + "\n"
    )


def write_if_changed(path, content, previous=None):
    if content == previous:
        return False

    path.write_text(
        content,
        encoding="utf-8",
    )

    print(f"Updated: {path}")

    return True


def new_post(entry, log_no, body):
    title = entry.get("title", "Untitled")
    published = entry.get("published", "")

    if not published:
        print(
            f"Missing publication date; skipped: {log_no}"
        )
        return False

    try:
        dt = parsedate_to_datetime(published)

    except (ValueError, TypeError, OverflowError):
        print(
            f"Invalid publication date; skipped: {log_no}"
        )
        return False

    date_str = dt.strftime("%Y-%m-%d")
    datetime_str = dt.strftime("%Y-%m-%d %H:%M:%S %z")

    filename = (
        f"{date_str}-{slugify(title)}-{log_no}.md"
    )

    filepath = Path(POSTS_DIR) / filename

    original_url = (
        f"https://blog.naver.com/{BLOG_ID}/{log_no}"
    )

    content = f"""---
title: "{escape_yaml(title)}"
date: {datetime_str}
original_url: "{original_url}"
source: "Naver Blog"
log_no: "{log_no}"
---

원문: {original_url}

---

{body}
"""

    return write_if_changed(filepath, content)


def remove_unavailable_post(log_no, posts):
    """Remove every local copy of an unavailable post."""

    removed = 0

    for path, _ in posts.get(log_no, []):

        if not DELETE_UNAVAILABLE:
            print(f"[DRY RUN] Would delete: {path}")
            continue

        if path.exists():
            path.unlink()
            removed += 1

            print(
                f"DELETED: {path.name} "
                f"(Naver ID: {log_no})"
            )

    return removed


def main():
    Path(POSTS_DIR).mkdir(
        parents=True,
        exist_ok=True,
    )

    posts = existing_posts()
    feed = feedparser.parse(RSS_URL)

    recent = {}

    for entry in feed.entries:
        blog_id, log_no = extract_blog_info(
            entry.get("link", "")
        )

        if blog_id == BLOG_ID and log_no:
            recent[log_no] = entry

    if not recent:
        print(
            "WARNING: RSS returned no usable entries."
        )

    full = (
        FULL_SYNC
        or os.environ.get("GITHUB_EVENT_NAME")
        == "workflow_dispatch"
    )

    targets = list(recent)

    if full:
        targets += [
            log_no
            for log_no in posts
            if log_no not in recent
        ]

    else:
        targets += [
            log_no
            for log_no, files in posts.items()
            if len(files) > 1
            and log_no not in recent
        ]

    print("=" * 60)
    print("NAVER BLOG MIRROR SYNC")
    print("=" * 60)

    print(
        f"Mode: "
        f"{'full archive' if full else 'recent RSS'}"
    )

    print(f"Existing posts: {len(posts)}")
    print(f"RSS entries: {len(recent)}")
    print(f"Targets: {len(targets)}")
    print(f"Deletion enabled: {DELETE_UNAVAILABLE}")

    updated = 0
    failed = 0
    fetched = 0
    deleted_posts = 0
    deleted_files = 0
    duplicates_removed = 0
    confirmed_unavailable = 0

    def fetch(log_no):
        return fetch_naver_body(
            f"https://blog.naver.com/{BLOG_ID}/{log_no}"
        )

    with ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        for log_no, result in zip(
            targets,
            executor.map(fetch, targets),
        ):

            status, body = result

            # CASE 1:
            # Original post was deleted or made private.
            if status == "deleted":
                confirmed_unavailable += 1

                removed = remove_unavailable_post(
                    log_no,
                    posts,
                )

                if removed:
                    deleted_posts += 1
                    deleted_files += removed

                continue

            # CASE 2:
            # Uncertain status or temporary network error.
            if status == "unknown" or not body:
                failed += 1

                print(
                    f"WARNING: Unable to verify {log_no}; "
                    "existing content preserved."
                )

                continue

            # CASE 3:
            # Original post is publicly accessible.
            fetched += 1

            if log_no in posts:
                files = posts[log_no]

                # Prefer the numbered filename.
                path, previous = min(
                    files,
                    key=lambda item: (
                        not item[0].name.endswith(
                            f"-{log_no}.md"
                        ),
                        item[0].name,
                    ),
                )

                content = replace_body(
                    previous,
                    body,
                )

                if content is None:
                    failed += 1

                    print(
                        "WARNING: Unrecognized archive "
                        f"format; kept {path}"
                    )

                    continue

                # Update title when available from RSS.
                if (
                    log_no in recent
                    and recent[log_no].get("title")
                ):
                    title = escape_yaml(
                        recent[log_no]["title"]
                    )

                    header, rest = content.split(
                        "\n---\n",
                        1,
                    )

                    header = re.sub(
                        r"(?m)^title:.*$",
                        lambda _: f'title: "{title}"',
                        header,
                        count=1,
                    )

                    content = (
                        header + "\n---\n" + rest
                    )

                updated += int(
                    write_if_changed(
                        path,
                        content,
                        previous,
                    )
                )

                # Remove duplicate files only after
                # the canonical file has been refreshed.
                for duplicate, _ in files:
                    if duplicate != path:
                        duplicate.unlink(
                            missing_ok=True
                        )

                        duplicates_removed += 1

                        print(
                            f"Removed duplicate: {duplicate}"
                            f" (kept {path.name})"
                        )

            elif log_no in recent:
                updated += int(
                    new_post(
                        recent[log_no],
                        log_no,
                        body,
                    )
                )

    print()
    print("=" * 60)
    print("SYNC REPORT")
    print("=" * 60)

    print(f"Checked posts:       {len(targets)}")
    print(f"Public posts:        {fetched}")
    print(f"Updated/new posts:   {updated}")
    print(f"Unavailable posts:   {confirmed_unavailable}")
    print(f"Deleted posts:       {deleted_posts}")
    print(f"Deleted files:       {deleted_files}")
    print(f"Duplicates removed:  {duplicates_removed}")
    print(f"Failures:            {failed}")

    print("=" * 60)

    # A run containing only confirmed deletions
    # is still considered successful.
    if not targets:
        raise SystemExit(
            "No targets found; retry required."
        )

    if not fetched and not confirmed_unavailable:
        raise SystemExit(
            "No posts could be verified; retry required."
        )


if __name__ == "__main__":
    main()
