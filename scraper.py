#!/usr/bin/env python3
"""
    Converted Overdrive Audiobook Scraper using Playwright's Synchronous API.
"""
from dataclasses import dataclass
from typing import Any, Optional, Tuple
import os
import io
import re
import time
import sys
import json
import base64
import pathlib
from urllib.parse import urlparse, quote_plus, parse_qs, unquote
import convert_metadata
from convert_metadata import to_hms
from atomicwrites import atomic_write
from playwright.sync_api import sync_playwright
import overdrive_download

def normalize_sublibrary_name(library: str) -> str:
    "Make a token like the api's subsite name from the user-friendly name"
    return "".join(library.split()).lower()

# return the length of the longest prefix of s1 that is found anywhere in s2
def matching_length(s1: str, s2: str) -> int:
    """
        matching_length:
            Returns the length of the longest prefix of s1 that is found anywhere in s2
    """
    return max(len(s1[:i]) for i in range(len(s1) + 1) if s1[:i] in normalize_sublibrary_name(s2))

# Find which single item in a list matches as much of the target string as possible
def find_biggest_match_index(target: str, candidates: list[str]) -> int|None:
    if not candidates:
        return None
    if len(candidates) == 1:
        return 0
    rankings = sorted(((matching_length(target, candidate), idx, candidate) for idx, candidate in enumerate(candidates)), reverse=True)
    if rankings[0][0] == rankings[1][0]:
        print(f"WARNING: Found more than 1 equally good candidates for '{target}': {rankings[:2]}")
        return None
    print(f"Found best candidate for '{target}': {rankings[0][2]} at index {rankings[0][1]}")
    return rankings[0][1]

@dataclass
class Cookies:
    cookies: Any  # an opaque type; we don't care what it is except it's JSON storable.
    version: int = 1

    def __post_init__(self):
        if not self.cookies:
            self.version = 0

    def __bool__(self):
        return self.version == 1 and bool(self.cookies)

    def write_to_file(self, filename):
        if self:
            with atomic_write(filename, overwrite=True) as f:
                f.write(json.dumps([self.version, self.cookies]))

    @classmethod
    def read_loaded(cls, loaded):
        if len(loaded) != 2:
            return cls([])
        version, cookies = loaded
        return cls(cookies, version)

    def insert_into_context(self, context):
        if self:
            context.add_cookies(self.cookies)

def parse_due_text_to_days(text: str) -> float:
    """
    Parses a string like 'Expires in 6 days' or 'DUE IN 4 DAYS' or 'Expires in 12 hours'
    into a float number of days for sorting. Returns a large number (e.g., 999.0) if not found/unparseable.
    """
    if not text:
        return 999.0

    text_lower = text.lower()

    # Try to find numbers and units
    import re
    # Match numbers (including decimals or integers) followed by units
    match = re.search(r'(\d+(?:\.\d+)?)\s*(day|hour|minute|sec|wk|week)', text_lower)
    if match:
        val = float(match.group(1))
        unit = match.group(2)
        if 'hour' in unit:
            return val / 24.0
        elif 'minute' in unit:
            return val / 1440.0
        elif 'sec' in unit:
            return val / 86400.0
        elif 'week' in unit or 'wk' in unit:
            return val * 7.0
        else: # day/days
            return val

    # Fallback if there's a digit but no matched unit
    match_digit = re.search(r'(\d+)', text_lower)
    if match_digit:
        return float(match_digit.group(1))

    return 999.0

class Scraper:
    """Automated Overdrive audiobook downloader."""

    def __init__(self, config, cookies: Cookies, headless=True):
        """
        Initializes the scraper with user configuration and boots the Playwright context.
        """

        self.config = config

        # Fix URL construction - use the full library URL provided in config
        self.base_url = config["library"]
        if not self.base_url.startswith("https://"):
            self.base_url = "https://" + self.base_url

        self.playwright = sync_playwright().start()

        browser_args = ["--no-sandbox", "--disable-dev-shm-usage", "--mute-audio"]
        self.browser = self.playwright.chromium.launch(
            headless=headless,
            args=browser_args
        )

        self.context = self.browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            viewport={"width": 1920, "height": 1080}
        )

        if cookies:
            print("Injecting cookies...")
            cookies.insert_into_context(self.context)

        self.page = self.context.new_page()

    def close(self):
        """Clean teardown to free system resources."""
        if hasattr(self, 'context'):
            try:
                self.context.close()
            except Exception:
                pass
        if hasattr(self, 'browser'):
            try:
                self.browser.close()
            except Exception:
                pass
        if hasattr(self, 'playwright'):
            try:
                self.playwright.stop()
            except Exception:
                pass

    def __del__(self):
        self.close()

    def get_cookies(self) -> Cookies:
        """
        Returns the current browser session cookies.
        """
        return Cookies(self.context.cookies())

    def download_mp3_part(self, url: str, part_num: int, download_path: pathlib.Path, referer: Optional[str] = None) -> int:
        """
        Downloads an MP3 part from the given URL and saves it.
        """
        fn = f"part{part_num:02d}.mp3"
        download_path.mkdir(parents=True, exist_ok=True)
        full_path = os.path.join(download_path, fn)

        print(f"Requesting part {part_num}: ", end="", flush=True)

        headers = {"Referer": referer or self.page.url} if (referer or (self.page and self.page.url)) else {}
        max_retries = 4
        delay = 2
        response = None
        for attempt in range(1, max_retries + 1):
            try:
                response = self.context.request.get(url, headers=headers)
                if response.ok:
                    break
                else:
                    if attempt == 1:
                        print(f"failed status {response.status} (has_cmpt={'cmpt=' in url}, {url.split('?')[0]})")
                    print(f"  [Retry {attempt}/{max_retries}] requesting part {part_num}: ", end="", flush=True)
            except Exception as e:
                if attempt == 1:
                    print(f"connection error: {e}")
                print(f"  [Retry {attempt}/{max_retries}] requesting part {part_num}: ", end="", flush=True)

            if attempt < max_retries:
                time.sleep(delay)
                delay *= 2

        if response and response.ok:
            body = response.body()
            if len(body) == 0:
                print(f"download found 0 bytes for part {part_num}.")
                return 0
            dur = convert_metadata.get_mp3_duration(io.BytesIO(body))
            if not dur:
                print(f"download found no duration for part {part_num}.")
                return 0
            with atomic_write(full_path, mode="wb", overwrite=True) as f:
                f.write(body)
            print(f"downloaded part {part_num} ({to_hms(dur)}s)")
            return dur
        else:
            final_status = response.status if response else "No Response / Exception"
            print(f"Failed to request mp3 part with status code {final_status}")
            return 0

    def _login(self) -> Cookies:
        """
        Executes sublibrary login flow.
        """
        print("Navigating to sign-in page...")
        self.page.goto(f"{self.base_url}/account/ozone/sign-in")

        banner = self.page.locator('.cookie-banner-close-button').first
        try:
            if banner.is_visible():
                banner.click()
        except Exception:
            pass

        sublibrary_input = self.page.locator('#signin-options')
        if sublibrary_input.count() == 1 and sublibrary_input.is_visible():
            interactive = not self.config.get('sublibrary')
            sublibrary_input.click()
            autocomplete_list = self.page.locator('.ui-autocomplete')

            sub_elements = autocomplete_list.locator('li')
            sub_elements.first.wait_for(state="visible", timeout=5000)

            sub_texts = sub_elements.all_text_contents()
            idx = None if interactive else find_biggest_match_index(self.config['sublibrary'], sub_texts)

            for index, text in enumerate(sub_texts):
                selector = " "
                if idx is None:
                    selector = f'{index:>2}'
                elif index == idx:
                    selector = '->'
                print(f" {selector:>2}: {text}")

            if interactive:
                sub_index = int(input("Select sublibrary: "))
                sub_elements.nth(sub_index).click()
            else:
                if idx is None:
                    print(f"ERROR: Sublibrary {self.config['sublibrary']} not found in library {self.config['library']}")
                    sys.exit(2)
                else:
                    sub_elements.nth(idx).click()
                    self.page.wait_for_timeout(250)

        username_input = self.page.locator('#username')
        password_input = self.page.locator('#password')
        signin_button = self.page.locator('.signin-button')

        username_input.fill(self.config['user'])
        password_input.fill(self.config['pass'])

        with self.page.expect_navigation(timeout=15000):
            signin_button.click()

        return self.get_cookies()

    def ensure_login(self) -> Cookies:
        """
        Ensures the user is logged in.
        """
        self.page.goto(f"{self.base_url}/account/loans")
        try:
            loans_title_locator = self.page.locator('.account-title').first
            loans_title_locator.wait_for(state="visible", timeout=5000)
            content = loans_title_locator.text_content()
            if content and "Loans" in content:
                print("Session is active and valid.")
                return self.get_cookies()
        except Exception:
            print("Session expired. Performing login...")

        return self._login()

    def get_loans(self) -> list[dict[str, Any]]:
        """
            Retrieves all current audiobook loans for the user, traversing all pagination pages.
        """
        print("Finding books...")
        if not self.page:
            raise Exception("Browser page not initialized")

        from urllib.parse import urljoin, urlparse, parse_qs

        visited_urls = set()
        pages_to_visit = [f"{self.base_url}/account/loans"]
        books = []
        seen_book_ids = set()
        global_book_index = 0

        while pages_to_visit:
            current_url = pages_to_visit.pop(0)
            if current_url in visited_urls:
                continue
            visited_urls.add(current_url)

            print(f"Loading loans page: {current_url}")
            try:
                self.page.goto(current_url)
            except Exception as e:
                print(f"Failed to navigate to {current_url}: {e}")
                continue

            # Ensure the page actually loaded by checking that an h1 of the class account-title is present
            account_title_locator = self.page.locator('h1.account-title').first
            try:
                account_title_locator.wait_for(state="visible", timeout=15000)
            except Exception as e:
                print(f"Failed to load loans page (h1.account-title not visible) at {current_url}: {e}")
                continue

            # It's completely fine if there are no loans; in that case, the loan blocks won't be present.
            loan_blocks_locator = self.page.locator('.title-contents')
            try:
                loan_blocks_locator.first.wait_for(state="visible", timeout=2000)
            except Exception:
                # Fallback to .Loans-TitleContainerRight if .title-contents isn't found
                loan_blocks_locator = self.page.locator('.Loans-TitleContainerRight')
                try:
                    loan_blocks_locator.first.wait_for(state="visible", timeout=1000)
                except Exception:
                    pass

            loan_blocks = loan_blocks_locator.all()
            print(f"Found {len(loan_blocks)} loan block(s) on page {current_url}")

            for block in loan_blocks:
                title_element = block.locator('.title-name')
                author_element = block.locator('.title-author')
                listen_link_locator = block.get_by_role("link", name="Listen", exact=False).first

                listen_link = None
                book_id = None

                # Short fallback wait per card if not immediately visible (supports delayed rendering)
                if not listen_link_locator.is_visible():
                    try:
                        listen_link_locator.wait_for(state="visible", timeout=500)
                    except Exception:
                        pass

                if listen_link_locator.is_visible():
                    listen_link = listen_link_locator.get_attribute('href')
                    if listen_link:
                        book_id = listen_link.split('/')[-1]
                else:
                    print(f"Book card at index {global_book_index} has no listen link or isn't visible")

                if not book_id:
                    title_text = title_element.text_content() or "Unknown Title"
                    print(f"Book card at index {global_book_index} has no listen link: {title_text.strip()}")
                    continue

                if book_id in seen_book_ids:
                    print(f"Skipping duplicate book ID {book_id} (already collected)")
                    continue
                seen_book_ids.add(book_id)

                # Capture expiration / due info
                due_text = ""
                try:
                    due_locator = block.locator('.unavailable-title')
                    if due_locator.count() > 0:
                        due_text = (due_locator.first.text_content() or "").strip()
                    if not due_text:
                        red_locator = block.locator('.red')
                        if red_locator.count() > 0:
                            due_text = (red_locator.first.text_content() or "").strip()
                except Exception:
                    pass

                due_text = " ".join(due_text.split())

                books.append({
                    "index": global_book_index,
                    "title": (title_element.text_content() or "").strip(),
                    "author": (author_element.text_content() or "").strip(),
                    "link": listen_link,
                    "id": book_id,
                    "due_text": due_text,
                    "due_days": parse_due_text_to_days(due_text)
                })
                global_book_index += 1

            # Discover other pagination links on this page
            try:
                pagination_locators = self.page.locator('a[href*="page="], a.Pagination-item').all()
                for loc in pagination_locators:
                    href = loc.get_attribute('href')
                    if href:
                        full_page_url = urljoin(self.page.url, href)
                        try:
                            parsed_url = urlparse(full_page_url)
                            # Ensure it is on the same base domain
                            base_parsed = urlparse(self.base_url)
                            if parsed_url.netloc != base_parsed.netloc:
                                continue

                            # Ensure the path is strictly /account/loans
                            path = parsed_url.path.rstrip('/')
                            if path != "/account/loans":
                                continue

                            # Parse and filter query parameters
                            query_params = parse_qs(parsed_url.query)
                            if 'page' in query_params:
                                page_str = query_params['page'][0]
                                if page_str.isdigit():
                                    page_num = int(page_str)
                                    # page 1 is equivalent to the main loans page, which we already start with
                                    if page_num > 1:
                                        normalized_url = f"{self.base_url}/account/loans?page={page_num}"
                                        if normalized_url not in visited_urls and normalized_url not in pages_to_visit:
                                            pages_to_visit.append(normalized_url)
                        except Exception as parse_err:
                            print(f"Error parsing pagination URL {full_page_url}: {parse_err}")
            except Exception as e:
                print(f"Error scanning pagination links: {e}")

        return books

    def get_book(self, bookinfo: dict, download_path: pathlib.Path, config: dict) -> list[Tuple[str, str, str]]:
        """
            Downloads selected audiobook using OverDrive's window.bData manifest.
        """
        overdrive_download.download_thunder_metadata(self.context, bookinfo["id"], download_path / 'info.json')
        selected_title_link = bookinfo["link"]
        if not selected_title_link.startswith("http"):
            selected_title_link = f"{self.base_url}{selected_title_link}"

        captured_manifest: Optional[dict] = None
        captured_mp3_urls: dict[int, str] = {}

        def _extract_part_num_from_url(url: str) -> Optional[int]:
            try:
                qs = parse_qs(urlparse(url).query)
                if "cmpt" in qs and qs["cmpt"]:
                    b64_part = unquote(qs["cmpt"][0]).split("--", 1)[0]
                    padding = "=" * (-len(b64_part) % 4)
                    payload = json.loads(base64.b64decode(b64_part + padding).decode("utf-8"))
                    if isinstance(payload, dict) and "spine" in payload:
                        return int(payload["spine"]) + 1
            except Exception:
                pass
            m = re.search(r"Part(\d+)\.mp3", url, re.IGNORECASE)
            return int(m.group(1)) if m else None

        def _on_manifest_response(response):
            nonlocal captured_manifest
            try:
                ct = response.headers.get("content-type", "").lower()
                url = response.url
                if ".mp3" in url.lower() and "silence.mp3" not in url.lower() and "cmpt=" in url:
                    req = response.request
                    orig_url = req.url
                    while req.redirected_from is not None:
                        req = req.redirected_from
                        orig_url = req.url
                    pnum = _extract_part_num_from_url(orig_url)
                    if pnum is not None and pnum not in captured_mp3_urls:
                        captured_mp3_urls[pnum] = orig_url
                if captured_manifest is None:
                    if response.status == 200 and "text/html" in ct and "listen.overdrive.com" in url.lower():
                        parsed = _extract_bdata_from_html(response.text())
                        if parsed is not None:
                            captured_manifest = parsed
                    elif "json" in ct or "openbook" in url.lower() or "manifest" in url.lower():
                        data = response.json()
                        if isinstance(data, dict) and "spine" in data:
                            captured_manifest = data
            except Exception:
                pass

        self.page.on("response", _on_manifest_response)
        try:
            self.page.goto(selected_title_link)
            self.page.locator('.playback-toggle').first.wait_for(state="visible", timeout=15000)

            book_info = captured_manifest
            if not book_info:
                book_info = _find_bdata_in_page(self.page)

            if not book_info or "spine" not in book_info:
                raise Exception(f"Failed to load audiobook manifest (BIF.map / window.bData) at {self.page.url}")

            parsed_url = urlparse(self.page.url)
            prefix = f"{parsed_url.scheme}://{parsed_url.netloc}"

            spine = book_info["spine"]
            total_duration = sum(int(p.get("audio-duration", 0)) for p in spine)
            print(f"Final book should be ~{to_hms(total_duration)} in length ({len(spine)} parts).")

            chapter_markers = _extract_chapters_from_bdata(book_info, bookinfo.get("title", ""))
            if config.get('get-metadata'):
                fn = download_path / "chs.json"
                if not fn.is_file():
                    download_path.mkdir(parents=True, exist_ok=True)
                    with open(fn, 'w', encoding='utf-8') as f:
                        json.dump(chapter_markers, f, indent=2)
                return chapter_markers

            print("Getting files")
            for part_num, part in enumerate(spine, start=1):
                part_path = download_path / f"part{part_num:02d}.mp3"
                if part_path.is_file():
                    try:
                        existing_dur = convert_metadata.get_mp3_duration(part_path)
                        if existing_dur > 0:
                            print(f"Skipping existing Part {part_num} ({to_hms(existing_dur)}s)")
                            continue
                    except Exception:
                        pass
                    print(f"Found corrupt existing Part {part_num}, removing file from disk.")
                    try:
                        os.remove(part_path)
                    except Exception as clean_err:
                        print(f"Could not remove corrupt Part {part_num} file: {clean_err}")

                if part_num not in captured_mp3_urls:
                    if part_num == 1 and part.get("_comp_l") and "cmpt=" in part["_comp_l"]:
                        captured_mp3_urls[1] = f"{prefix}/{part['_comp_l'].lstrip('/')}"
                    else:
                        sought = self.page.evaluate(
                            """(idx) => {
                                const spool = window.BIF && window.BIF.objects && window.BIF.objects.spool;
                                if (spool && spool.components && spool.components[idx]) {
                                    spool.seek(spool.components[idx], 0);
                                    return true;
                                }
                                return false;
                            }""",
                            part_num - 1,
                        )
                        if sought:
                            deadline = time.time() + 10.0
                            while part_num not in captured_mp3_urls and time.time() < deadline:
                                self.page.wait_for_timeout(150)

                part_url = captured_mp3_urls.get(part_num) or f"{prefix}/{part['path'].lstrip('/')}"
                if not self.download_mp3_part(part_url, part_num, download_path):
                    raise Exception(f"Download failed for part {part_num}")
        finally:
            self.page.remove_listener("response", _on_manifest_response)

        print("Downloaded complete audio")

        cover_image_url = _get_highres_cover_url(download_path / 'info.json')
        if not cover_image_url and book_info.get("-odread-furbish-uri"):
            cover_image_url = f"{prefix}/{book_info['-odread-furbish-uri'].lstrip('/')}"

        cover_path = os.path.abspath(download_path / "cover.jpg")
        if cover_image_url:
            print(f"Downloading cover image: {cover_image_url}")
            overdrive_download.download_cover(self.context, cover_image_url, cover_path, config.get("abort_on_warning", False))
        else:
            print("Warning: No candidate cover image URL (.jpg) was found.")

        return chapter_markers


def _extract_bdata_from_html(html: str) -> Optional[dict]:
    """Extracts window.bData JSON object from raw HTML."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"(?:window\.)?bData\s*=\s*\{", html):
        try:
            data, _ = decoder.raw_decode(html, match.end() - 1)
            if isinstance(data, dict) and "spine" in data:
                return data
        except Exception:
            pass
    return None


def _find_bdata_in_page(page) -> Optional[dict]:
    """Searches all frames for decoded BIF.map / window.bData via JS evaluation or inline script JSON."""
    js_extract = """() => {
        if (typeof window === 'undefined') return null;
        if (window.BIF && window.BIF.map && window.BIF.map.spine) {
            const map = window.BIF.map;
            const comps = (window.BIF.objects && (
                (window.BIF.objects.spool && window.BIF.objects.spool.components) ||
                (window.BIF.objects.compass && window.BIF.objects.compass.spool && window.BIF.objects.compass.spool.components)
            )) || [];
            const spine = map.spine.map((item, i) => ({
                ...item,
                "audio-duration": item["audio-duration"] ?? (comps[i] && comps[i].durationMilliseconds ? comps[i].durationMilliseconds / 1000 : 0),
                "_comp_l": (comps[i] && typeof comps[i]._l === "function") ? comps[i]._l() : null,
            }));
            return {
                spine,
                nav: map.nav || {},
                cover: map.cover || {},
            };
        }
        return (window.bData && window.bData.spine) ? window.bData : null;
    }"""
    for frame in page.frames:
        try:
            data = frame.evaluate(js_extract)
            if isinstance(data, dict) and "spine" in data:
                return data
        except Exception:
            pass

    for frame in page.frames:
        try:
            data = _extract_bdata_from_html(frame.content())
            if data is not None:
                return data
        except Exception:
            pass
    return None


def _extract_chapters_from_bdata(book_info: dict, book_title: str) -> list[Tuple[str, str, str]]:
    """Extracts (title, start_hms, end_hms) chapter markers from OverDrive's window.bData."""
    spine = book_info.get("spine", [])
    cumulative_starts: list[float] = []
    running = 0.0
    for part in spine:
        cumulative_starts.append(running)
        running += float(part.get("audio-duration", 0))

    raw_chapters: list[Tuple[str, float]] = []
    toc = book_info.get("nav", {}).get("toc", [])
    for idx, chapter in enumerate(toc):
        path = chapter.get("path", "")
        part_match = re.search(r"Part(\d+)", path, re.IGNORECASE)
        if not part_match:
            continue
        part_idx = int(part_match.group(1)) - 1
        if not (0 <= part_idx < len(cumulative_starts)):
            continue
        timepoint = 0.0
        if "#" in path:
            try:
                timepoint = float(path.split("#", 1)[1])
            except ValueError:
                timepoint = 0.0
        title = (chapter.get("title") or f"Chapter {idx + 1}").strip()
        raw_chapters.append((title, cumulative_starts[part_idx] + timepoint))

    if not raw_chapters:
        return [(book_title or "Chapter 1", "00:00:00", to_hms(int(running)))]

    markers: list[Tuple[str, str, str]] = []
    for i, (title, start_sec) in enumerate(raw_chapters):
        end_sec = raw_chapters[i + 1][1] if i + 1 < len(raw_chapters) else running
        markers.append((title, to_hms(int(start_sec)), to_hms(int(end_sec))))
    return markers


def _get_highres_cover_url(info_json_path: pathlib.Path) -> Optional[str]:
    """Builds a high-resolution Libby CDN cover URL from Thunder API info.json."""
    if not info_json_path.exists():
        return None
    print(f"Reading Thunder API metadata from {info_json_path} to locate high-res cover image...")
    try:
        with open(info_json_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        covers = meta.get("covers", {})
        orig_href = next(
            (covers[key]["href"] for key in ("cover510Wide", "cover300Wide", "cover150Wide")
             if key in covers and covers[key].get("href")),
            None,
        )
        if not orig_href:
            return None
        path = urlparse(orig_href).path
        for old_tag, old_upper, old_lower in (
            ("ImageType-150", "IMG150.JPG", "img150.jpg"),
            ("ImageType-400", "IMG400.JPG", "img400.jpg"),
        ):
            if old_tag in path:
                path = path.replace(old_tag, "ImageType-100").replace(old_upper, "IMG100.JPG").replace(old_lower, "img100.jpg")
        cover_url = f"https://ic.od-cdn.com/resize?type=auto&width=1400&quality=95&force=true&height=1400&url={quote_plus(path)}"
        print(f"Constructed Libby CDN high-res cover URL: {cover_url}")
        return cover_url
    except Exception as e:
        print(f"Warning: Failed to extract cover from Thunder metadata JSON: {e}")
        return None

