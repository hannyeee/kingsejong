from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import quote
from zipfile import ZipFile, ZipInfo

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
import requests

from crawl import collect as collector


def make_font(style, family="Test Hangul", *, variable=False):
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder([".notdef", "ga"])
    builder.setupCharacterMap({0xAC00: "ga"})
    builder.setupGlyf({name: TTGlyphPen(None).glyph() for name in (".notdef", "ga")})
    builder.setupHorizontalMetrics({name: (500, 0) for name in (".notdef", "ga")})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": family, "styleName": style})
    if variable:
        builder.setupFvar([("wght", 100, 400, 900, "Weight")], [])
    builder.setupOS2()
    builder.setupPost()
    builder.setupHead(created=3800000000, modified=3800000000)
    builder.font.recalcTimestamp = False
    buffer = BytesIO()
    builder.save(buffer)
    return buffer.getvalue()


def snapshot(output):
    return {
        path.relative_to(output).as_posix(): path.read_bytes()
        for path in output.rglob("*")
        if path.is_file() and path.name != ".crawl.lock"
    }


def make_zip(entries):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for path, payload in entries.items():
            archive.writestr(path, payload)
    return buffer.getvalue()


class CollectorTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.regular = collector.Source(
            family="테스트 한글",
            noonnu_name="테스트 한글",
            noonnu_url=f"{collector.NOONNU}/font_page/1",
            publisher_url="https://fonts.example/",
            download_url="https://fonts.example/regular.ttf",
            license="Test license",
            license_url="https://fonts.example/license",
            manufacturer="테스트 제작사",
            expected_font_family="Test Hangul",
        )
        self.bold = replace(self.regular, download_url="https://fonts.example/bold.ttf")
        self.alias = replace(self.regular, download_url="https://fonts.example/copy.ttf")
        self.regular_bytes = make_font("Regular")
        self.bold_bytes = make_font("Bold")
        self.robots_url = f"{collector.NOONNU}/robots.txt"
        self.responses = {
            self.robots_url: (b"User-agent: *\nDisallow: /font_page/2\n", "text/plain"),
            self.regular.noonnu_url: (
                '<meta charset="utf-8"><h1>테스트 한글</h1><div><span>제작</span>테스트 제작사</div>'.encode(),
                "text/html",
            ),
            self.regular.download_url: (self.regular_bytes, "font/ttf"),
            self.bold.download_url: (self.bold_bytes, "font/ttf"),
            self.alias.download_url: (self.regular_bytes, "font/ttf"),
            self.regular.license_url: (b"Fixed license text", "text/plain"),
        }

    def fake_response(self, session, url, **kwargs):
        self.requests.append(url)
        self.assertIn(url, self.responses, f"Unexpected HTTP request: {url}")
        raw, content_type = self.responses[url]
        response = requests.Response()
        response.url = url
        response.status_code = 200
        response.headers["Content-Type"] = content_type
        response.raw = BytesIO(raw)
        return response

    def run_download(self, output, *sources):
        manifest = self.root / "sources.json"
        manifest.write_text(json.dumps([asdict(source) for source in sources]), encoding="utf-8")
        return self.run_command(output, "download", str(manifest))

    def run_command(self, output, *command):
        self.requests = []
        errors = StringIO()
        args = ["collect.py", "--output", str(output), *command]
        with (
            patch.object(sys, "argv", args),
            patch.object(requests.Session, "get", autospec=True, side_effect=self.fake_response),
            patch.object(collector.time, "sleep"),
            patch.object(collector, "datetime") as clock,
            redirect_stdout(StringIO()),
            redirect_stderr(errors),
        ):
            clock.now.return_value = datetime(2026, 12, 4, tzinfo=timezone.utc)
            code = collector.main()
        return code, errors.getvalue()

    def test_same_input_produces_identical_output_on_three_clean_runs(self):
        expected = {}
        for run in range(3):
            with self.subTest(run=run):
                output = self.root / f"run-{run}"
                self.assertEqual(self.run_download(output, self.regular, self.bold, self.alias), (0, ""))
                actual = snapshot(output)
                if run == 0:
                    expected = actual
                    _, rows = collector.read_catalog(output / "sources.csv")
                    self.assertEqual([(row["family"], row["style"]) for row in rows], [
                        (self.regular.family, "Regular"), (self.regular.family, "Bold"),
                    ])
                    expected_paths = {"sources.csv", "crawl_state.json"}
                    for row, raw in zip(rows, (self.regular_bytes, self.bold_bytes), strict=True):
                        digest = sha256(raw).hexdigest()
                        event_path = f"registrations/{digest}.json"
                        self.assertEqual(row["sha256"], digest)
                        self.assertEqual(row["manufacturer"], self.regular.manufacturer)
                        self.assertEqual(row["collected_at"], "2026-12-04T00:00:00+00:00")
                        self.assertEqual(row["status"], "success")
                        self.assertEqual(actual[row["file"]], raw)
                        self.assertIn(b"Fixed license text", actual[row["license_file"]])
                        self.assertEqual(json.loads(actual[event_path]), {
                            "version": 1, "file": row["file"], "sha256": digest,
                        })
                        expected_paths.update((row["file"], row["license_file"], event_path))
                    self.assertEqual(actual.keys(), expected_paths)
                else:
                    self.assertEqual(actual, expected)

    def test_naver_catalog_match_is_repeatable(self):
        font_url = "https://ssl.pstatic.net/test/font.ttf"
        search_url = f"{collector.NOONNU}/search/{quote('네이버')}/public_fonts?page=1"
        self.responses.update({
            search_url: (
                ('<meta charset="utf-8"><a href="/font_page/1"><img alt="테스트 한글">네이버</a>'
                 '<a href="/font_page/3"><img alt="미등록 서체">네이버</a>').encode(),
                "text/html",
            ),
            self.regular.noonnu_url: (
                '<meta charset="utf-8"><h1>테스트 한글</h1><div><span>제작</span>네이버</div>'.encode(),
                "text/html",
            ),
            collector.NAVER_CATALOG: (json.dumps({"all": [{
                "name": self.regular.noonnu_name, "name_eng": "Test Hangul", "url": font_url,
            }]}).encode(), "application/json"),
            collector.NAVER_LICENSE: (b"Fixed Naver license text", "text/plain"),
            collector.NAVER_LIST: (
                '<meta charset="utf-8"><p>유의사항 배포 조건은 예고 없이 변동될 수 있습니다.</p>'.encode(),
                "text/html",
            ),
            font_url: (self.regular_bytes, "font/ttf"),
        })

        first, second = self.root / "naver-first", self.root / "naver-second"
        self.assertEqual(self.run_command(first, "collect-naver"), (0, ""))
        self.assertEqual(self.run_command(second, "collect-naver"), (0, ""))
        self.assertEqual(snapshot(first), snapshot(second))
        _, rows = collector.read_catalog(first / "sources.csv")
        self.assertEqual([row["source_url"] for row in rows], [font_url])
        license_text = (first / rows[0]["license_file"]).read_text(encoding="utf-8")
        self.assertIn("유의사항 배포 조건은", license_text)
        self.assertIn("Fixed Naver license text", license_text)

    def test_existing_catalog_skips_known_url_and_hash_and_adds_new_style(self):
        output = self.root / "incremental"
        self.assertEqual(self.run_download(output, self.regular), (0, ""))
        original = snapshot(output)

        self.assertEqual(self.run_download(output, self.regular), (0, ""))
        self.assertEqual(self.requests, [])
        self.assertEqual(snapshot(output), original)

        self.assertEqual(self.run_download(output, self.regular, self.alias), (0, ""))
        self.assertIn(self.alias.download_url, self.requests)
        self.assertNotIn(self.regular.download_url, self.requests)
        after_alias = snapshot(output)
        self.assertEqual({k: v for k, v in after_alias.items() if k != "crawl_state.json"},
                         {k: v for k, v in original.items() if k != "crawl_state.json"})
        self.assertEqual(self.run_download(output, self.alias), (0, ""))
        self.assertEqual(self.requests, [])
        self.assertEqual(snapshot(output), after_alias)

        self.assertEqual(self.run_download(output, self.regular, self.bold), (0, ""))
        self.assertIn(self.bold.download_url, self.requests)
        self.assertNotIn(self.regular.download_url, self.requests)
        _, rows = collector.read_catalog(output / "sources.csv")
        self.assertEqual([row["source_url"] for row in rows], [
            self.regular.download_url, self.bold.download_url,
        ])

    def test_baseline_deduplicates_without_publishing_existing_fonts(self):
        existing = self.root / "baseline"
        self.assertEqual(self.run_download(existing, self.regular), (0, ""))
        manifest = self.root / "sources.json"
        manifest.write_text(json.dumps([asdict(self.regular), asdict(self.bold)]), encoding="utf-8")
        output = self.root / "inbox"
        self.assertEqual(self.run_command(
            output, "download", str(manifest), "--baseline", str(existing / "sources.csv"),
        ), (0, ""))
        _, rows = collector.read_catalog(output / "sources.csv")
        self.assertEqual([row["style"] for row in rows], ["Bold"])
        events = list((output / "registrations").glob("*.json"))
        self.assertEqual([event.stem for event in events], [sha256(self.bold_bytes).hexdigest()])

    def test_robots_block_returns_failure_and_collects_other_source(self):
        output = self.root / "robots"
        blocked = replace(self.bold, noonnu_url=f"{collector.NOONNU}/font_page/2")
        code, errors = self.run_download(output, blocked, self.regular)
        self.assertEqual(code, 1)
        self.assertIn(f"robots.txt disallows {blocked.noonnu_url}", errors)
        self.assertEqual(self.requests.count(self.robots_url), 1)
        self.assertNotIn(blocked.noonnu_url, self.requests)
        self.assertNotIn(blocked.download_url, self.requests)
        _, rows = collector.read_catalog(output / "sources.csv")
        self.assertEqual([row["source_url"] for row in rows], [self.regular.download_url])

    def test_zip_registers_each_style_once(self):
        source = replace(self.regular, download_url="https://fonts.example/fonts.zip")
        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            archive.writestr("regular.ttf", self.regular_bytes)
            archive.writestr("nested/bold.ttf", self.bold_bytes)
            archive.writestr("README.txt", "Font archive")
        self.responses[source.download_url] = (buffer.getvalue(), "application/zip")
        output = self.root / "zip"
        self.assertEqual(self.run_download(output, source), (0, ""))
        _, rows = collector.read_catalog(output / "sources.csv")
        self.assertEqual([row["style"] for row in rows], ["Bold", "Regular"])
        before = snapshot(output)
        self.assertEqual(self.run_download(output, source), (0, ""))
        self.assertEqual(self.requests, [])
        self.assertEqual(snapshot(output), before)

    def test_nested_zip_uses_the_nearest_license_and_ignores_metadata_files(self):
        source = replace(self.regular, download_url="https://fonts.example/nested.zip")
        inner = make_zip({"deep/TTF/bold.ttf": self.bold_bytes})
        outer = make_zip({
            "release/OFL.txt": b"Release license",
            "release/fonts.zip": inner,
            "release/regular/font.ttf": self.regular_bytes,
            "release/regular/LICENSE.txt": b"Regular license",
            "release/__MACOSX/._font.ttf": b"Apple metadata",
            "release/regular/._extra.ttf": b"Apple metadata",
            "../unrelated.ttf": b"Unsafe path",
        })
        self.responses[source.download_url] = (outer, "application/zip")
        output = self.root / "nested"
        self.assertEqual(self.run_download(output, source), (0, ""))
        _, rows = collector.read_catalog(output / "sources.csv")
        self.assertEqual({row["style"] for row in rows}, {"Bold", "Regular"})
        for row in rows:
            license_path = output / row["license_file"]
            expected = b"Release license" if row["style"] == "Bold" else b"Regular license"
            self.assertEqual([path.read_bytes() for path in license_path.parent.glob("licenses/*")], [expected])
            self.assertIn("Archive license files", license_path.read_text(encoding="utf-8"))
            self.assertTrue((output / "registrations" / f"{row['sha256']}.json").is_file())

    def test_legacy_korean_archive_names_are_decoded(self):
        name = "배포판/라이선스.txt"
        entry = ZipInfo(name.encode("cp949").decode("cp437"))
        self.assertEqual(collector.archive_member_path(entry).as_posix(), name)

    def test_broken_archive_member_does_not_stop_later_fonts(self):
        source = replace(self.regular, download_url="https://fonts.example/partial.zip")
        self.responses[source.download_url] = (make_zip({
            "a-broken.ttf": b"Broken font",
            "b-broken.zip": b"Broken ZIP",
            "c-regular.ttf": self.regular_bytes,
        }), "application/zip")
        output = self.root / "partial"
        code, errors = self.run_download(output, source)
        self.assertEqual(code, 1)
        self.assertIn("a-broken.ttf", errors)
        self.assertIn("b-broken.zip", errors)
        _, rows = collector.read_catalog(output / "sources.csv")
        self.assertEqual([row["style"] for row in rows], ["Regular"])
        state = json.loads((output / "crawl_state.json").read_bytes())
        self.assertEqual(state[source.download_url]["status"], "failed")

    def test_zip_uses_ttf_first_and_resumes_after_hitting_the_limit(self):
        source = replace(self.regular, download_url="https://fonts.example/limited.zip")
        self.responses[source.download_url] = (make_zip({
            "a-other-format.otf": self.bold_bytes,
            "b-regular.ttf": self.regular_bytes,
            "c-bold.ttf": self.bold_bytes,
        }), "application/zip")
        output = self.root / "limited"
        self.requests = []
        with (
            requests.Session() as session,
            patch.object(requests.Session, "get", autospec=True, side_effect=self.fake_response),
            patch.object(collector.time, "sleep"),
            redirect_stdout(StringIO()),
        ):
            web = collector.Web(session)
            self.assertEqual(collector.collect(web, [source], output, 1), 0)
            _, rows = collector.read_catalog(output / "sources.csv")
            self.assertEqual([row["style"] for row in rows], ["Regular"])
            state = json.loads((output / "crawl_state.json").read_bytes())
            self.assertEqual(state[source.download_url]["status"], "pending")
            self.assertEqual(collector.collect(web, [], output, 1), 0)
            _, rows = collector.read_catalog(output / "sources.csv")
            self.assertEqual([row["style"] for row in rows], ["Regular", "Bold"])

    def test_zip_accepts_variable_family_suffix_only_for_a_variable_font(self):
        source = replace(self.regular, download_url="https://fonts.example/variable.zip")
        for variable in (True, False):
            with self.subTest(variable=variable):
                buffer = BytesIO()
                with ZipFile(buffer, "w") as archive:
                    archive.writestr("regular.ttf", self.regular_bytes)
                    archive.writestr("variable.ttf", make_font(
                        "Regular", "Test Hangul Variable", variable=variable,
                    ))
                self.responses[source.download_url] = (buffer.getvalue(), "application/zip")
                output = self.root / f"variable-{variable}"
                code, errors = self.run_download(output, source)
                _, rows = collector.read_catalog(output / "sources.csv")
                if variable:
                    self.assertEqual((code, errors), (0, ""))
                    self.assertEqual([row["font_family"] for row in rows], [
                        "Test Hangul", "Test Hangul Variable",
                    ])
                else:
                    self.assertEqual(code, 1)
                    self.assertIn("Font family does not match", errors)
                    self.assertEqual([row["font_family"] for row in rows], ["Test Hangul"])

    def test_pending_source_moves_to_manual_review_after_three_failures(self):
        output = self.root / "retry"
        blocked = replace(self.regular, noonnu_url=f"{collector.NOONNU}/font_page/2")
        for attempt in range(1, 4):
            # The saved queue supplies the source even when omitted from later manifests.
            sources = (blocked, blocked) if attempt == 1 else ()
            self.assertEqual(self.run_download(output, *sources)[0], 1)
            state = json.loads((output / "crawl_state.json").read_bytes())[blocked.download_url]
            self.assertEqual(state["failures"], attempt)
            self.assertEqual(state["status"], "failed" if attempt < 3 else "manual_review")
        self.assertEqual(self.run_download(output, blocked), (0, ""))
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
