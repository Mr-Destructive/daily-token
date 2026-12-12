"""Serve a built site under /daily-token/ and check that every internal link returns 200.

  python backend/check_links.py docs

Crawls from /daily-token/ and /daily-token/archive/index.html, following every
href/src that stays on the site. Exits 1 if any internal link fails. This runs
in CI before anything is published.
"""
from __future__ import annotations

import functools
import http.server
import os
import re
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urldefrag, urljoin, urlparse

PREFIX = "/daily-token/"


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name in ("href", "src") and value:
                self.links.append(value)


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def check(site: Path) -> tuple[int, list[str]]:
    with tempfile.TemporaryDirectory() as root:
        os.symlink(site.resolve(), Path(root) / PREFIX.strip("/"))
        handler = functools.partial(_Quiet, directory=root)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        origin = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            return _crawl(origin)
        finally:
            server.shutdown()
            server.server_close()


def _crawl(origin: str) -> tuple[int, list[str]]:
    todo = [origin + PREFIX, origin + PREFIX + "archive/index.html", origin + PREFIX + "404.html"]
    seen: set[str] = set()
    failures: list[str] = []
    referrer: dict[str, str] = {}
    while todo:
        url = todo.pop()
        if url in seen:
            continue
        seen.add(url)
        try:
            with urllib.request.urlopen(quote(url, safe=":/?=&%#~+"), timeout=10) as resp:
                ctype = resp.headers.get("content-type", "")
                body = resp.read() if "html" in ctype else b""
        except urllib.error.HTTPError as err:
            failures.append(f"{err.code} {url[len(origin):]} (linked from {referrer.get(url, '-')})")
            continue
        except Exception as err:
            failures.append(f"ERR {url[len(origin):]} {err}")
            continue
        if not body:
            continue
        parser = _Links()
        parser.feed(body.decode("utf-8", "replace"))
        for link in parser.links:
            if link.startswith(("mailto:", "javascript:", "data:", "#")):
                continue
            target = urldefrag(urljoin(url, link))[0]
            parsed = urlparse(target)
            if target.startswith(origin):
                if not parsed.path.startswith(PREFIX):
                    failures.append(f"escapes {PREFIX}: {link} in {url[len(origin):]}")
                    continue
                if target not in seen:
                    referrer.setdefault(target, url[len(origin):])
                    todo.append(target)
            elif re.match(r"https?://dev\.meetgor\.com/daily-token/", target):
                # Absolute links to our own site (404 page, feed) map onto the local copy.
                local = origin + PREFIX + target.split("/daily-token/", 1)[1]
                if local not in seen:
                    referrer.setdefault(local, url[len(origin):])
                    todo.append(local)
    return len(seen), failures


if __name__ == "__main__":
    site = Path(sys.argv[1] if len(sys.argv) > 1 else "docs")
    count, failures = check(site)
    for f in failures[:200]:
        print("BROKEN", f)
    print(f"Checked {count} internal URLs under {PREFIX}: {len(failures)} broken")
    sys.exit(1 if failures else 0)
