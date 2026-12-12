"""Site rendering and navigation: every link works under /daily-token/, prev/next skip gaps."""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import check_links  # noqa: E402
import render  # noqa: E402


def v2(day, n=6):
    return {"format": 2, "date": day, "brief": f"{n} stories from 3 sources.", "stories": [
        {"headline": f"Story {i} on {day}", "summary": "Something happened.", "url": f"https://example.com/{day}/{i}",
         "sources": ["TechCrunch"], "hn_url": "https://news.ycombinator.com/item?id=1", "hn_points": 10,
         "hn_comments": 2, "section": ["releases", "policy", "practice"][i % 3], "written_by": "rules", "kicker": ""}
        for i in range(n)]}


def legacy(day, n=3):
    return {"metadata": {"generated": day + "T08:00:00"}, "pages": {
        "1": {"title": "Breaking Vectors", "stories": [{"generated_headline": f"Old story {i}", "summary": "Old.",
                                                     "url": f"https://old.example/{i}", "source": "HackerNews",
                                                     "significance_score": 50 + i} for i in range(n)]},
        "2": {"title": "Empty", "stories": []}}}


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.site = Path(self.tmp.name) / "docs"
        editions = {"2026-11-30": legacy("2026-11-30"), "2026-12-01": legacy("2026-12-01", 0),
                    "2026-12-03": v2("2026-12-03"), "2026-12-04": v2("2026-12-04")}
        for day, data in editions.items():
            d = self.site / "archive" / day[:4] / day[5:7] / day[8:]
            d.mkdir(parents=True)
            name = "edition.json" if "format" in data else "newspaper.json"
            (d / name).write_text(json.dumps(data))
        (self.site / "archive" / "2026" / "12" / "05").mkdir(parents=True)  # empty dir: ignored
        render.build_site(self.site)

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, rel):
        return (self.site / rel).read_text()

    def test_all_internal_links_resolve_under_subpath(self):
        count, failures = check_links.check(self.site)
        self.assertEqual(failures, [])
        self.assertGreaterEqual(count, 8)

    def test_prev_next_skip_missing_day(self):
        page = self.read("archive/2026/12/01/newspaper.html")
        self.assertIn('href="../../../../archive/2026/11/30/newspaper.html" rel="prev"', page)
        self.assertIn('href="../../../../archive/2026/12/03/newspaper.html" rel="next"', page)
        self.assertIn("No stories were published", page)

    def test_latest_is_home_and_has_no_next(self):
        home = self.read("index.html")
        self.assertIn("Story 0 on 2026-12-04", home)
        self.assertIn('href="archive/2026/12/03/newspaper.html" rel="prev"', home)
        self.assertNotIn('rel="next"', home)
        self.assertIn('href="archive/2026/12/04/newspaper.html"', home)  # permalink

    def test_archive_lists_every_edition_newest_first(self):
        days = re.findall(r'href="\.\./archive/(\d{4}/\d{2}/\d{2})/newspaper\.html"', self.read("archive/index.html"))
        self.assertEqual(days, ["2026/12/04", "2026/12/03", "2026/12/01", "2026/11/30"])

    def test_every_edition_links_home_and_archive(self):
        for day in ("2026/11/30", "2026/12/01", "2026/12/03", "2026/12/04"):
            page = self.read(f"archive/{day}/newspaper.html")
            self.assertIn('href="../../../../index.html"', page)
            self.assertIn('href="../../../../archive/index.html"', page)

    def test_rerender_is_stable(self):
        self.assertEqual(render.build_site(self.site)["files_changed"], 0)

    def test_html_is_escaped(self):
        d = self.site / "archive" / "2026" / "12" / "06"
        d.mkdir(parents=True)
        bad = v2("2026-12-06", 1)
        bad["stories"][0].update(headline="<script>alert(1)</script>", url="javascript:alert(1)")
        (d / "edition.json").write_text(json.dumps(bad))
        render.build_site(self.site)
        page = self.read("archive/2026/12/06/newspaper.html")
        self.assertNotIn("<script>alert", page)
        self.assertNotIn('href="javascript:', page)


if __name__ == "__main__":
    unittest.main()
