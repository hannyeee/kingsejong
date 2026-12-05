from __future__ import annotations

import argparse
import csv
from itertools import chain
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path, PurePosixPath
import re
from stat import S_ISLNK
from struct import error as StructError
import sys
import time
import unicodedata
from urllib.parse import quote, urlsplit
from urllib.robotparser import RobotFileParser
from uuid import uuid4
from zipfile import BadZipFile, ZipFile, ZipInfo, is_zipfile
from zlib import error as ZlibError

from bs4 import BeautifulSoup
from filelock import FileLock
from fontTools.ttLib import TTFont, TTLibError
import requests


NOONNU = "https://noonnu.cc"
NAVER_LIST = "https://clova.ai/handwriting/list.html"
NAVER_CATALOG = "https://clova.ai/static/font.json"
NAVER_LICENSE = "https://help.naver.com/service/30016/contents/18088"
USER_AGENT = "KingsejongFontCollector/1.0"
DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "data" / "fonts"
FIELDS = (
    "family", "style", "noonnu_url", "source_url", "license_url", "font_family",
    "font_subfamily", "hangul_syllables", "license", "file", "license_file",
    "sha256", "publisher_url",
    "manufacturer", "collected_at", "status",
)
MAX_FONT_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_BYTES = 2 * MAX_FONT_BYTES
MAX_ARCHIVE_MEMBERS = 4096
MAX_ARCHIVE_DEPTH = 3
FONT_SUFFIXES = {".ttf", ".otf"}
LICENSE_SUFFIXES = {"", ".txt", ".md", ".html", ".htm", ".pdf", ".rtf", ".png", ".jpg", ".jpeg"}
LICENSE_MARKERS = (
    "license", "licence", "ofl", "copyright", "readme",
    "라이선스", "라이센스", "사용범위", "사용권", "저작권", "이용약관",
)


@dataclass(frozen=True)
class Source:
    family: str
    noonnu_name: str
    noonnu_url: str
    publisher_url: str
    download_url: str
    license: str
    license_url: str
    manufacturer: str = ""
    expected_font_family: str = ""


@dataclass(frozen=True)
class PackageFile:
    path: PurePosixPath | None
    data: bytes


def key(name: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", name).casefold() if c.isalnum())


def approved_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError(f"Expected an HTTPS publisher URL: {url}")
    if (parts.hostname == "noonnu.cc" or parts.hostname.endswith(".noonnu.cc")
            or "projectnoonnu" in parts.path.casefold()):
        raise ValueError(f"Use the publisher's original file or terms: {url}")


class Web:
    def __init__(self, session: requests.Session):
        self.session = session
        self.session.headers["User-Agent"] = USER_AGENT
        self.robots = RobotFileParser()
        self.robots_loaded = False
        self.next_noonnu_request = 0.0

    def get(self, url: str, max_bytes: int = 3 * 1024 * 1024, *, noonnu: bool = False):
        if not noonnu:
            approved_url(url)
        with self.session.get(url, timeout=(8, 25), stream=True, allow_redirects=not noonnu) as response:
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError(f"Unexpected HTTP {response.status_code}: {url}")
            if not noonnu:
                approved_url(response.url)
            chunks = bytearray()
            for chunk in response.iter_content(65536):
                chunks.extend(chunk)
                if len(chunks) > max_bytes:
                    raise ValueError(f"Download exceeds {max_bytes} bytes: {url}")
            return bytes(chunks), response.headers.get("Content-Type", "")

    def noonnu(self, url: str):
        if not self.robots_loaded:
            data, _ = self.get(f"{NOONNU}/robots.txt", noonnu=True)
            self.robots.parse(data.decode("utf-8").splitlines())
            self.robots_loaded = True
        if not self.robots.can_fetch(USER_AGENT, url):
            raise ValueError(f"Noonnu robots.txt disallows {url}")
        time.sleep(max(0, self.next_noonnu_request - time.monotonic()))
        self.next_noonnu_request = time.monotonic() + 2
        return BeautifulSoup(self.get(url, noonnu=True)[0], "html.parser")

    def discover(self, query: str, page: int):
        url = f"{NOONNU}/search/{quote(query, safe='')}/public_fonts?page={page}"
        candidates = {}
        for link in self.noonnu(url).select('a[href^="/font_page/"]'):
            preview = link.select_one("img[alt]")
            if preview and re.fullmatch(r"/font_page/\d+", link["href"]):
                candidates[NOONNU + link["href"]] = (preview["alt"], link.get_text(" ", strip=True))
        return candidates

    def verify(self, source: Source) -> None:
        if not re.fullmatch(r"https://noonnu\.cc/font_page/\d+", source.noonnu_url):
            raise ValueError("noonnu_url must be an individual /font_page/<id> URL")
        page = self.noonnu(source.noonnu_url)
        title = page.find("h1")
        if not title or key(title.get_text(" ", strip=True)) != key(source.noonnu_name):
            raise ValueError(f"Noonnu font name does not match {source.noonnu_name}")
        if source.manufacturer:
            label = page.find(string=lambda s: s and s.strip() == "제작")
            if not label or key(label.parent.parent.get_text(" ", strip=True)) != key(
                "제작" + source.manufacturer
            ):
                raise ValueError(f"Noonnu creator does not match {source.manufacturer}")

    def license_text(self, url: str) -> str:
        raw, content_type = self.get(url)
        if "html" in content_type.lower():
            page = BeautifulSoup(raw, "html.parser")
            article = page.select_one(".se-main-container, main, article")
            if not article:
                raise ValueError("Could not locate license text; provide the official license text URL")
            result = article.get_text("\n", strip=True)
        else:
            result = raw.decode("utf-8-sig").strip()
        if not result:
            raise ValueError(f"Empty license: {url}")
        return result


def read_catalog(path: Path):
    if not path.exists():
        return list(FIELDS), []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = list(dict.fromkeys([*(reader.fieldnames or []), *FIELDS]))
        return fields, list(reader)


def write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def save_catalog(path: Path, fields, rows) -> None:
    buf = StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    write_atomic(path, buf.getvalue().encode("utf-8-sig"))


def publish_registration(output: Path, row) -> bool:
    digest, filename = row.get("sha256"), row.get("file")
    if not digest or not filename or not re.fullmatch(r"[a-f0-9]{64}", digest):
        return False
    inbox = output / "registrations"
    inbox.mkdir(parents=True, exist_ok=True)
    event = inbox / f"{digest}.json"
    if event.exists():
        return False
    payload = dict(version=1, file=filename, sha256=digest)
    write_atomic(event, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    return True


def describe_font(raw: bytes):
    extension = {b"\x00\x01\x00\x00": ".ttf", b"true": ".ttf", b"OTTO": ".otf"}.get(raw[:4])
    if extension is None:
        raise ValueError("Expected a direct TTF or OTF file")
    with TTFont(BytesIO(raw)) as font:
        names = font["name"]
        family = names.getBestFamilyName()
        style = names.getBestSubFamilyName()
        hangul = sum(0xAC00 <= code <= 0xD7A3 for code in (font.getBestCmap() or {}))
        variable = "fvar" in font
    if not family or not style or not hangul:
        raise ValueError("Font must have a family, a style and Hangul glyphs")
    return family, style, hangul, extension, variable


def archive_member_path(entry: ZipInfo) -> PurePosixPath | None:
    name = entry.orig_filename
    if not entry.flag_bits & 0x800:
        try:
            decoded = name.encode("cp437").decode("cp949")
        except UnicodeError:
            pass
        else:
            if re.search(r"[\uac00-\ud7a3]", decoded):
                name = decoded
    name = unicodedata.normalize("NFC", name.replace("\\", "/"))
    path = PurePosixPath(name)
    if (name.endswith("/") or S_ISLNK(entry.external_attr >> 16)
            or path.is_absolute() or not path.parts or re.search(r"[\x00-\x1f\x7f:]", name)
            or any(part.startswith(".") or part.casefold() == "__macosx" for part in path.parts)):
        return None
    return path


def read_package(raw: bytes):
    stream = BytesIO(raw)
    if not is_zipfile(stream) and not raw.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return [PackageFile(None, raw)], [], []

    fonts: list[PackageFile] = []
    licenses: list[PackageFile] = []
    errors: list[str] = []
    member_count = expanded_bytes = 0

    def scan(contents: BytesIO, prefix: PurePosixPath, depth: int) -> None:
        nonlocal member_count, expanded_bytes
        with ZipFile(contents) as archive:
            entries = archive.infolist()
            member_count += len(entries)
            if member_count > MAX_ARCHIVE_MEMBERS:
                raise ValueError("ZIP package exceeds the member count limit")

            for entry in entries:
                relative = archive_member_path(entry)
                if relative is None:
                    continue
                path = prefix / relative
                suffix = path.suffix.lower()
                is_license = suffix in LICENSE_SUFFIXES and any(
                    marker in key(path.stem) for marker in LICENSE_MARKERS
                )
                if suffix not in FONT_SUFFIXES and suffix != ".zip" and not is_license:
                    continue
                if suffix == ".zip" and depth >= MAX_ARCHIVE_DEPTH:
                    errors.append(f"{path}: ZIP nesting exceeds the depth limit")
                    continue

                expanded_bytes += entry.file_size
                if entry.file_size > MAX_FONT_BYTES or expanded_bytes > MAX_ARCHIVE_BYTES:
                    raise ValueError(f"{path}: ZIP package exceeds the uncompressed size limit")
                try:
                    with archive.open(entry) as member:
                        data = member.read(entry.file_size + 1)
                    if len(data) != entry.file_size:
                        raise BadZipFile("Member size does not match ZIP metadata")
                    if suffix == ".zip":
                        scan(BytesIO(data), path, depth + 1)
                    elif is_license:
                        licenses.append(PackageFile(path, data))
                    else:
                        fonts.append(PackageFile(path, data))
                except (BadZipFile, NotImplementedError, RuntimeError, OSError, EOFError, ZlibError) as error:
                    errors.append(f"{path}: {error}")

    scan(stream, PurePosixPath(), 0)
    if not fonts:
        raise ValueError("\n".join(["ZIP contains no readable TTF/OTF fonts", *errors]))
    fonts.sort(key=lambda member: (member.path.suffix.lower() != ".ttf", member.path.as_posix()))
    return fonts, licenses, errors


def save_license(folder: Path, official_text: str, path: PurePosixPath | None, licenses: list[PackageFile]):
    references = []
    for parent in path.parents if path is not None else ():
        nearby = [member for member in licenses if member.path.parent == parent]
        if not nearby:
            continue
        asset_dir = folder / "licenses"
        asset_dir.mkdir(exist_ok=True)
        for member in sorted(nearby, key=lambda item: item.path.as_posix()):
            asset_name = sha256(member.data).hexdigest() + member.path.suffix.lower()
            write_atomic(asset_dir / asset_name, member.data)
            references.append(f"{member.path.as_posix()} -> licenses/{asset_name}")
        break
    if references:
        official_text += "\n\nArchive license files\n" + "\n".join(references)
    license_file = folder / "LICENSE.txt"
    write_atomic(license_file, (official_text + "\n").encode("utf-8"))
    return license_file


def collect(web: Web, sources, output: Path, limit: int, *, naver: bool = False, baseline=()) -> int:
    output.mkdir(parents=True, exist_ok=True)
    with FileLock(str(output / ".crawl.lock"), timeout=5):
        catalog = output / "sources.csv"
        fields, rows = read_catalog(catalog)
        state_path = output / "crawl_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        for row in rows:
            publish_registration(output, row)
        signatures = {
            (key(row["font_family"]), key(row["font_subfamily"])) for row in chain(rows, baseline)
            if row.get("font_family") and row.get("font_subfamily")
        }
        hashes = {row.get("sha256") for row in chain(rows, baseline)}
        existing_urls = {row["source_url"] for row in rows}
        existing_pages = {row["noonnu_url"] for row in rows}
        license_cache = {}
        added = failed = 0
        attempted = set()
        pending = [
            Source(**entry["source"]) for entry in state.values()
            if entry["status"] in {"failed", "pending"} and entry["naver"] == naver
        ]
        for source in chain(pending, sources):
            if added >= limit:
                break
            url = requests.utils.requote_uri(source.download_url)
            previous = state.get(url, {})
            if url in attempted or previous.get("status") in {"success", "manual_review"}:
                continue
            if not previous and (url in existing_urls or naver and source.noonnu_url in existing_pages):
                continue
            attempted.add(url)
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            record = dict(source=source.__dict__, naver=naver, attempted_at=now)
            # Persist the pending URL before writing rows so interrupted ZIPs can resume.
            state[url] = dict(record, status="failed", failures=previous.get("failures", 0))
            write_atomic(state_path, json.dumps(state, ensure_ascii=False).encode("utf-8"))
            try:
                for source_url in (source.publisher_url, source.license_url, url):
                    approved_url(source_url)
                web.verify(source)
                package, _ = web.get(url, MAX_FONT_BYTES)
                fonts, licenses, errors = read_package(package)
                pending_fonts = False
                for member in fonts:
                    raw = member.data
                    digest = sha256(raw).hexdigest()
                    try:
                        family, style, count, extension, variable = describe_font(raw)
                        if source.expected_font_family:
                            valid_names = {key(source.expected_font_family), key(source.family)}
                            if member.path is not None and variable:
                                valid_names.add(key(source.expected_font_family + " Variable"))
                            if key(family) not in valid_names:
                                raise ValueError(f"Font family does not match {source.family}: {family}")
                    except (TTLibError, ValueError, KeyError, OSError, IndexError, StructError) as error:
                        if member.path is None:
                            raise ValueError(str(error)) from error
                        errors.append(f"{member.path}: {error}")
                        continue
                    signature = (key(family), key(style))
                    if digest in hashes or signature in signatures:
                        print(f"Skip duplicate: {family} [{style}]")
                        continue
                    if added >= limit:
                        pending_fonts = True
                        break
                    if source.license_url not in license_cache:
                        terms = web.license_text(source.license_url)
                        if naver:
                            notes, _ = web.get(NAVER_LIST)
                            page = BeautifulSoup(notes, "html.parser").get_text(" ", strip=True)
                            section = re.search(r"유의사항\s+(.*?)예고 없이 변동될 수 있습니다\.", page)
                            if not section:
                                raise ValueError("Naver distribution terms could not be found")
                            terms = NAVER_LIST + "\n" + section.group(0) + "\n\n" + terms
                        license_cache[source.license_url] = terms
                    # A content-derived path is safe across platforms and retries.
                    folder = output / "collected" / digest
                    folder.mkdir(parents=True, exist_ok=True)
                    font_file = folder / ("font" + extension)
                    write_atomic(font_file, raw)
                    license_file = save_license(
                        folder, source.license_url + "\n\n" + license_cache[source.license_url],
                        member.path, licenses,
                    )
                    row = dict(
                        family=source.family, style=style, noonnu_url=source.noonnu_url,
                        source_url=url, license_url=source.license_url, font_family=family,
                        font_subfamily=style, hangul_syllables=count, license=source.license,
                        file=font_file.relative_to(output).as_posix(),
                        license_file=license_file.relative_to(output).as_posix(),
                        sha256=digest, publisher_url=source.publisher_url,
                        manufacturer=source.manufacturer, collected_at=now, status="success",
                    )
                    save_catalog(catalog, fields, [*rows, row])
                    rows.append(row)
                    hashes.add(digest)
                    signatures.add(signature)
                    existing_urls.add(url)
                    existing_pages.add(source.noonnu_url)
                    added += 1
                    publish_registration(output, row)
                    print(f"Added: {source.family} [{style}]")
                if errors:
                    raise ValueError("\n".join(errors))
                state[url] = dict(record, status="pending" if pending_fonts else "success", failures=0)
            except (requests.RequestException, TTLibError, ValueError, KeyError, OSError, BadZipFile, RuntimeError) as error:
                failed += 1
                failures = previous.get("failures", 0) + 1
                status = "manual_review" if failures >= 3 else "failed"
                state[url] = dict(record, status=status, failures=failures, error=str(error))
                print(f"{source.family}: {error}", file=sys.stderr)
            write_atomic(state_path, json.dumps(state, ensure_ascii=False).encode("utf-8"))
        print(f"Added {added}. Total: {len({r['family'] for r in rows})} families, {len(rows)} files.")
        return int(failed > 0)


def naver_sources(web: Web, page: int):
    official = {key(f["name"]): f for f in json.loads(web.get(NAVER_CATALOG)[0])["all"]}
    for url, (display_name, creator) in web.discover("네이버", page).items():
        font = official.get(key(display_name))
        if creator != "네이버" or not font or urlsplit(font["url"]).hostname != "ssl.pstatic.net":
            continue
        yield Source(
            family=f"나눔손글씨 {font['name']}", noonnu_name=display_name, noonnu_url=url,
            publisher_url=NAVER_LIST, download_url=font["url"],
            license="SIL Open Font License 1.1", license_url=NAVER_LICENSE, manufacturer="네이버",
            expected_font_family=font["name_eng"],
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Discover and collect Korean fonts from official publishers.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    commands = parser.add_subparsers(dest="command", required=True)
    discover = commands.add_parser("discover", help="Print candidates from one Noonnu search page")
    discover.add_argument("query")
    discover.add_argument("--page", type=int, default=1)
    download = commands.add_parser("download", help="Download a JSON list of reviewed official URLs")
    download.add_argument("manifest", type=Path)
    download.add_argument("--baseline", type=Path, help="Also deduplicate against an existing catalog")
    naver = commands.add_parser("collect-naver", help="Match one Noonnu page against Naver's official catalog")
    naver.add_argument("--page", type=int, default=1)
    naver.add_argument("--limit", type=int, default=5)
    commands.add_parser("enqueue", help="Publish missing registrations from the local catalog")
    reset = commands.add_parser("retry-manual", help="Return a reviewed URL to the retry queue")
    reset.add_argument("url")
    args = parser.parse_args()
    if getattr(args, "page", 1) < 1 or getattr(args, "limit", 1) < 1:
        parser.error("--page and --limit must be positive")
    if args.command == "retry-manual":
        path = args.output / "crawl_state.json"
        url = requests.utils.requote_uri(args.url)
        try:
            with FileLock(str(args.output / ".crawl.lock"), timeout=5):
                state = json.loads(path.read_text(encoding="utf-8"))
                if state.get(url, {}).get("status") != "manual_review":
                    raise ValueError("URL is not awaiting manual review")
                state[url].update(status="failed", failures=0)
                state[url].pop("error", None)
                write_atomic(path, json.dumps(state, ensure_ascii=False).encode("utf-8"))
            return 0
        except (OSError, ValueError) as error:
            print(error, file=sys.stderr)
            return 1
    if args.command == "enqueue":
        try:
            args.output.mkdir(parents=True, exist_ok=True)
            with FileLock(str(args.output / ".crawl.lock"), timeout=5):
                _, rows = read_catalog(args.output / "sources.csv")
                total = sum(publish_registration(args.output, row) for row in rows)
            print(f"Published {total} registrations.")
            return 0
        except (OSError, ValueError) as error:
            print(error, file=sys.stderr)
            return 1
    with requests.Session() as session:
        web = Web(session)
        try:
            if args.command == "discover":
                for url, (name, maker) in web.discover(args.query, args.page).items():
                    print(f"{name}\t{maker}\t{url}")
                return 0
            if args.command == "collect-naver":
                return collect(web, naver_sources(web, args.page), args.output, args.limit, naver=True)
            data = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
            if not isinstance(data, list):
                raise ValueError("Manifest must be a JSON array")
            sources = [Source(**entry) for entry in data]
            baseline = []
            if args.baseline is not None:
                with args.baseline.open(encoding="utf-8-sig", newline="") as stream:
                    reader = csv.DictReader(stream)
                    if not {"sha256", "font_family", "font_subfamily"}.issubset(reader.fieldnames or ()):
                        raise ValueError("Baseline catalog is missing deduplication columns")
                    baseline = list(reader)
            return collect(web, sources, args.output, sys.maxsize, baseline=baseline)
        except (requests.RequestException, OSError, TypeError, ValueError, KeyError) as error:
            print(error, file=sys.stderr)
            return 1


if __name__ == "__main__":
    sys.exit(main())
