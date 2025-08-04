"""
Notion Image Downloader (general-purpose, open-source friendly)

Features
- Works on any public Notion page URL (no API keys).
- Uses Selenium to expand toggles and lazy-load content, then scrolls to load images.
- Downloads **all <img>** sources found on the page.
- Optional grouping by nearest heading (useful to keep structure): `--group headings`.
- Optional database support: follow links to child pages in database views and download their images too.
- Compatible with Chrome or Edge; supports headless mode and custom driver paths.

Install (one-time)
    pip install selenium webdriver-manager beautifulsoup4 requests

Quick examples
    python notion_image_downloader.py --url "https://www.notion.so/your-public-page" --output images
    python notion_image_downloader.py --url <URL> --group headings --heading-min-level 2
    python notion_image_downloader.py --url <URL> --follow-database-pages --max-db-pages 30

Notes
- This script scrapes public Notion pages. Do not use it on content you do not have
  permission to download. Respect the website's terms of service and robots policies.
- For very large/slow pages, consider increasing `--scroll-passes`, `--scroll-pause`, or `--extra-wait`.
- Database support is best-effort: it looks for links to child pages and visits them.

License
- MIT (recommended). Add a top-level LICENSE file in your repo.
"""

from __future__ import annotations

import argparse
import os
import re
import time
import urllib.parse
import mimetypes
import requests
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Iterable

from bs4 import BeautifulSoup

# Selenium
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.edge.options import Options as EdgeOptions
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.edge.service import Service as EdgeService

# --------------------------- Defaults ----------------------------------------
DEFAULT_OUTPUT_DIR = "images"               # root directory to write images
REQUEST_TIMEOUT: int = 60
SCROLL_PAUSE: float = 0.5
MAX_SCROLL_PASSES: int = 40
EXTRA_WAIT_AFTER_SCROLL: float = 5.0         # allow lazy-load to settle
USER_AGENT_DEFAULT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0 Safari/537.36"
)

# --------------------------- Helpers -----------------------------------------
def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def slugify(text: str, max_len: int = 80) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    text = text.lower()
    text = re.sub(r"[^a-z0-9\-_. ]+", "", text)
    text = text.replace(" ", "_")
    if not text:
        return "untitled"
    return text[:max_len]


def best_img_src(node) -> Optional[str]:
    """Choose the best available URL for an <img>."""
    src = node.get("src") or node.get("data-src")
    if not src:
        srcset = node.get("srcset")
        if srcset:
            # Choose first candidate
            first = srcset.split(",")[0].strip().split(" ")[0]
            src = first
    return src


def ext_from_url_or_headers(url: str, resp: requests.Response) -> str:
    # Try URL path
    parsed = urllib.parse.urlparse(url)
    ext = os.path.splitext(parsed.path)[1]
    if ext and len(ext) <= 5:
        return ext
    # Fallback: content-type
    ctype = resp.headers.get("Content-Type", "")
    if ctype:
        guess = mimetypes.guess_extension(ctype.split(";")[0].strip())
        if guess:
            return guess
    return ".jpg"


def nearest_heading_text(img_tag, min_level: int = 1) -> Optional[str]:
    """Find the nearest preceding heading text for an element.

    Works for regular <h1>-<h6> *and* Notion's accessibility headings
    (role="heading" with aria-level).
    """
    for prev in img_tag.previous_elements:
        if getattr(prev, "name", None):
            # Native headings
            if prev.name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                level = int(prev.name[1])
                if level >= min_level:
                    txt = prev.get_text(strip=True)
                    if txt:
                        return txt
            # Notion-style headings
            role = prev.get("role")
            aria_level = prev.get("aria-level")
            if role == "heading" and aria_level:
                try:
                    level = int(aria_level)
                except ValueError:
                    level = 7
                if level >= min_level:
                    txt = prev.get_text(strip=True)
                    if txt:
                        return txt
    return None


# --------------------------- Image collection --------------------------------
def collect_images_flat(html: str) -> List[str]:
    soup = BeautifulSoup(html, "html.parser")
    out: List[str] = []
    for img in soup.find_all("img"):
        src = best_img_src(img)
        if src:
            out.append(src)
    return out


def collect_images_grouped_by_heading(html: str, heading_min_level: int = 1) -> Dict[str, List[str]]:
    soup = BeautifulSoup(html, "html.parser")
    grouped: Dict[str, List[str]] = {}
    for img in soup.find_all("img"):
        src = best_img_src(img)
        if not src:
            continue
        heading = nearest_heading_text(img, heading_min_level) or "root"
        grouped.setdefault(heading, []).append(src)
    return grouped


# --------------------------- Base Downloader ---------------------------------
class ImageDownloader:
    def __init__(self, output_root: Path, base_url: str, user_agent: str = USER_AGENT_DEFAULT):
        self.output_root = output_root
        self.user_agent = user_agent
        self.base_url = base_url
        ensure_dir(self.output_root)
        self._http = requests.Session()
        self._http.headers.update({
            "User-Agent": self.user_agent,
            "Referer": "https://www.notion.so/",
        })
        self._seen: set[str] = set()

    def _abs_url(self, url: str) -> str:
        if url.startswith("http://") or url.startswith("https://"):
            return url
        return urllib.parse.urljoin(self.base_url, url)

    def _save_stream(self, url: str, out_path: Path) -> bool:
        r = self._http.get(url, timeout=REQUEST_TIMEOUT, stream=True)
        r.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 14):
                if chunk:
                    f.write(chunk)
        return True

    def download_flat(self, urls: Iterable[str], out_dir: Optional[Path] = None) -> int:
        out_dir = out_dir or self.output_root
        ensure_dir(out_dir)
        total = 0
        for i, raw in enumerate(urls, start=1):
            url = self._abs_url(raw)
            if url in self._seen:
                continue
            try:
                r = self._http.get(url, timeout=REQUEST_TIMEOUT, stream=True)
                r.raise_for_status()
                ext = ext_from_url_or_headers(url, r)
                out_path = out_dir / f"image{i}{ext}"
                with open(out_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1 << 14):
                        if chunk:
                            f.write(chunk)
                print(f"Saved: {out_path}")
                total += 1
                self._seen.add(url)
            except Exception as e:
                print(f"[WARN] Failed to download {url}: {e}")
        return total

    def download_grouped(self, mapping: Dict[str, List[str]]) -> int:
        total = 0
        for heading, urls in mapping.items():
            sub = slugify(heading) if heading else "root"
            out_dir = self.output_root / sub
            ensure_dir(out_dir)
            total += self.download_flat(urls, out_dir)
        return total


# --------------------------- Selenium Scraper --------------------------------
class SeleniumNotionScraper:
    """
    Uses Selenium to render a Notion page: expands toggles, scrolls slowly,
    and returns HTML. Can optionally follow database child-page links and collect
    their HTML too.
    """

    def __init__(
        self,
        notion_url: str,
        browser: str = "chrome",     # "chrome" or "edge"
        headless: bool = False,
        chrome_path: str = "",
        chrome_driver_path: str = "",
        edge_path: str = "",
        edge_driver_path: str = "",
        user_agent: str = USER_AGENT_DEFAULT,
        scroll_passes: int = MAX_SCROLL_PASSES,
        scroll_pause: float = SCROLL_PAUSE,
        extra_wait: float = EXTRA_WAIT_AFTER_SCROLL,
    ):
        self.base_url = notion_url
        self.browser = browser.lower()
        self.headless = headless
        self.chrome_path = chrome_path
        self.chrome_driver_path = chrome_driver_path
        self.edge_path = edge_path
        self.edge_driver_path = edge_driver_path
        self.user_agent = user_agent
        self.scroll_passes = scroll_passes
        self.scroll_pause = scroll_pause
        self.extra_wait = extra_wait
        self.driver = self._build_driver()

    # ---- Driver provisioning strategy ----
    def _build_driver(self):
        if self.browser == "edge":
            return self._build_edge_driver()
        return self._build_chrome_driver()

    def _build_chrome_driver(self):
        options = ChromeOptions()
        if self.headless:
            options.add_argument("--headless=new")
        options.add_argument("--disable-gpu")
        options.add_argument("--no-sandbox")
        options.add_argument("--window-size=1400,2400")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-blink-features=AutomationControlled")
        if self.user_agent:
            options.add_argument(f"user-agent={self.user_agent}")
        if self.chrome_path:
            options.binary_location = self.chrome_path

        # 1) Local path wins
        if self.chrome_driver_path and Path(self.chrome_driver_path).exists():
            service = ChromeService(executable_path=self.chrome_driver_path)
            return webdriver.Chrome(service=service, options=options)

        # 2) Selenium Manager
        try:
            service = ChromeService()
            return webdriver.Chrome(service=service, options=options)
        except WebDriverException as sm_err:
            print("[INFO] Selenium Manager failed to provision ChromeDriver:", sm_err)

        # 3) webdriver_manager fallback
        try:
            from webdriver_manager.chrome import ChromeDriverManager
            driver_path = ChromeDriverManager().install()
            service = ChromeService(executable_path=driver_path)
            return webdriver.Chrome(service=service, options=options)
        except Exception as wdm_err:
            raise RuntimeError(
                "Unable to provision ChromeDriver. Provide --chrome-driver-path or install Chrome."
            ) from wdm_err

    def _build_edge_driver(self):
        options = EdgeOptions()
        if self.headless:
            options.add_argument("--headless")
        options.add_argument("--disable-gpu")
        options.add_argument("--no-sandbox")
        options.add_argument("--window-size=1400,2400")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-blink-features=AutomationControlled")
        if self.user_agent:
            options.add_argument(f"user-agent={self.user_agent}")
        if self.edge_path:
            options.binary_location = self.edge_path

        if self.edge_driver_path and Path(self.edge_driver_path).exists():
            service = EdgeService(executable_path=self.edge_driver_path)
            return webdriver.Edge(service=service, options=options)

        try:
            service = EdgeService()
            return webdriver.Edge(service=service, options=options)
        except WebDriverException as sm_err:
            print("[INFO] Selenium Manager failed to provision EdgeDriver:", sm_err)

        try:
            from webdriver_manager.microsoft import EdgeChromiumDriverManager
            driver_path = EdgeChromiumDriverManager().install()
            service = EdgeService(executable_path=driver_path)
            return webdriver.Edge(service=service, options=options)
        except Exception as wdm_err:
            raise RuntimeError(
                "Unable to provision EdgeDriver. Pass --edge-driver-path to a local msedgedriver, "
                "or switch to Chrome with --browser chrome."
            ) from wdm_err

    # ---- Rendering helpers ----
    def _expand_all_toggles(self, timeout: int = 20):
        wait = WebDriverWait(self.driver, timeout)
        wait.until(EC.presence_of_element_located((By.TAG_NAME, "body")))

        for _ in range(5):
            clicked = False

            # aria-expanded="false"
            toggles = self.driver.find_elements(By.XPATH, "//*[@aria-expanded='false']")
            for el in toggles:
                try:
                    self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
                    time.sleep(0.1)
                    el.click()
                    time.sleep(0.1)
                    clicked = True
                except Exception:
                    pass

            # <details><summary>
            summaries = self.driver.find_elements(By.XPATH, "//details[not(@open)]/summary")
            for el in summaries:
                try:
                    self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
                    time.sleep(0.1)
                    el.click()
                    time.sleep(0.1)
                    clicked = True
                except Exception:
                    pass

            # Generic controls referencing "toggle"
            generic = self.driver.find_elements(
                By.XPATH,
                "//*[self::button or self::div or self::span]"
                "[contains(translate(@aria-label,'TOGGLE','toggle'),'toggle') or "
                " contains(translate(@title,'TOGGLE','toggle'),'toggle')]",
            )
            for el in generic:
                try:
                    aria = el.get_attribute("aria-expanded")
                    if aria and aria.lower() == "true":
                        continue
                    self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
                    time.sleep(0.1)
                    el.click()
                    time.sleep(0.1)
                    clicked = True
                except Exception:
                    pass

            if not clicked:
                break

    def _slow_full_scroll(self, passes: int, pause: float):
        last_height = self.driver.execute_script("return document.body.scrollHeight;")
        for _ in range(passes):
            self.driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(pause)
            new_height = self.driver.execute_script("return document.body.scrollHeight;")
            if new_height == last_height:
                break
            last_height = new_height
        self.driver.execute_script("window.scrollTo(0, 0);")

    def open_and_render(self, url: str) -> str:
        self.driver.get(url)
        WebDriverWait(self.driver, 30).until(EC.presence_of_element_located((By.TAG_NAME, "body")))
        self._expand_all_toggles()
        time.sleep(2)
        self._slow_full_scroll(self.scroll_passes, self.scroll_pause)
        time.sleep(self.extra_wait)  # settle lazy-loads
        return self.driver.page_source

    def get_page_title(self) -> str:
        try:
            # Prefer accessible H1
            h1 = self.driver.find_elements(By.XPATH, "//*[@role='heading' and @aria-level='1']")
            if h1:
                t = h1[0].text.strip()
                if t:
                    return t
        except Exception:
            pass
        try:
            return (self.driver.title or "").strip() or "page"
        except Exception:
            return "page"

    def find_database_child_links(self, same_origin_only: bool, link_pattern: Optional[str]) -> List[str]:
        anchors = self.driver.find_elements(By.TAG_NAME, "a")
        urls: List[str] = []
        origin = urllib.parse.urlparse(self.base_url).netloc
        pat = re.compile(link_pattern) if link_pattern else None
        for a in anchors:
            href = a.get_attribute("href")
            if not href:
                continue
            # Skip anchors to current page location
            if href.startswith("#"):
                continue
            if same_origin_only and urllib.parse.urlparse(href).netloc not in {"", origin}:
                continue
            if pat and not pat.search(href):
                continue
            urls.append(href)
        # Deduplicate but keep order
        seen = set()
        uniq = []
        for u in urls:
            if u not in seen:
                seen.add(u)
                uniq.append(u)
        return uniq

    def get_all_pages_html(
        self,
        follow_database_pages: bool,
        max_db_pages: int,
        same_origin_only: bool,
        link_pattern: Optional[str],
    ) -> List[Tuple[str, str]]:
        pages: List[Tuple[str, str]] = []

        # Root page
        root_html = self.open_and_render(self.base_url)
        root_title = self.get_page_title() or "root"
        pages.append((root_title, root_html))

        # Optionally follow child pages
        if follow_database_pages:
            links = self.find_database_child_links(same_origin_only, link_pattern)
            if links:
                print(f"Found {len(links)} candidate child links; visiting up to {max_db_pages}...")
            for href in links[:max_db_pages]:
                try:
                    html = self.open_and_render(href)
                    title = self.get_page_title() or href
                    pages.append((title, html))
                except Exception as e:
                    print(f"[WARN] Failed to open child page {href}: {e}")
        return pages

    def close(self):
        try:
            self.driver.quit()
        except Exception:
            pass


# --------------------------- CLI / Main --------------------------------------
def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Download images from a public Notion page. Optionally group by headings and follow database child pages.",
    )
    p.add_argument("--url", "-u", type=str, required=True, help="Public Notion page URL.")
    p.add_argument("--output", "-o", type=str, default=DEFAULT_OUTPUT_DIR, help="Output directory (default: images).")

    # Browser/driver options
    p.add_argument("--browser", type=str, default="chrome", choices=["chrome", "edge"], help="Browser to automate.")
    p.add_argument("--headless", action="store_true", help="Run browser headless.")
    p.add_argument("--chrome-path", type=str, default="", help="Path to chrome binary (optional).")
    p.add_argument("--chrome-driver-path", type=str, default="", help="Path to chromedriver (optional).")
    p.add_argument("--edge-path", type=str, default="", help="Path to msedge binary (optional).")
    p.add_argument("--edge-driver-path", type=str, default="", help="Path to msedgedriver (optional).")
    p.add_argument("--user-agent", type=str, default=USER_AGENT_DEFAULT, help="Custom user agent.")

    # Rendering / performance
    p.add_argument("--scroll-passes", type=int, default=MAX_SCROLL_PASSES, help="Full-page scroll passes (default: 40).")
    p.add_argument("--scroll-pause", type=float, default=SCROLL_PAUSE, help="Pause between scrolls in seconds (default: 0.5).")
    p.add_argument("--extra-wait", type=float, default=EXTRA_WAIT_AFTER_SCROLL, help="Extra wait after scrolling for lazy images (default: 5.0).")

    # Grouping options
    p.add_argument("--group", type=str, default="none", choices=["none", "headings"], help="Group images by nearest heading or flat.")
    p.add_argument("--heading-min-level", type=int, default=1, choices=[1, 2, 3, 4, 5, 6], help="Minimum heading level to group under (default: 1).")

    # Database options
    p.add_argument("--follow-database-pages", action="store_true", help="Attempt to follow database child-page links and download their images.")
    p.add_argument("--max-db-pages", type=int, default=50, help="Max number of child pages to visit (default: 50).")
    p.add_argument(
        "--db-same-origin-only", action="store_true", default=True,
        help="Restrict child-page links to the same origin (default: on)."
    )
    p.add_argument(
        "--db-link-pattern", type=str, default=r"/[0-9a-f]{32}",
        help="Regex that child-page links should match (default: '/[0-9a-f]{32}')."
    )

    return p.parse_args()


def main():
    args = parse_args()
    output_root = Path(args.output)
    ensure_dir(output_root)

    scraper = SeleniumNotionScraper(
        notion_url=args.url,
        browser=args.browser,
        headless=args.headless,
        chrome_path=args.chrome_path,
        chrome_driver_path=args.chrome_driver_path,
        edge_path=args.edge_path,
        edge_driver_path=args.edge_driver_path,
        user_agent=args.user_agent,
        scroll_passes=args.scroll_passes,
        scroll_pause=args.scroll_pause,
        extra_wait=args.extra_wait,
    )

    try:
        pages = scraper.get_all_pages_html(
            follow_database_pages=args.follow_database_pages,
            max_db_pages=args.max_db_pages,
            same_origin_only=args.db_same_origin_only,
            link_pattern=args.db_link_pattern,
        )

        downloader = ImageDownloader(output_root=output_root, base_url=args.url, user_agent=args.user_agent)
        grand_total = 0

        for title, html in pages:
            page_dir = output_root / slugify(title)
            ensure_dir(page_dir)

            if args.group == "headings":
                mapping = collect_images_grouped_by_heading(html, heading_min_level=args.heading_min_level)
                if not mapping:
                    print(f"No images found on '{title}'.")
                    continue
                total = downloader.download_grouped(mapping)
            else:
                urls = collect_images_flat(html)
                if not urls:
                    print(f"No images found on '{title}'.")
                    continue
                total = downloader.download_flat(urls, out_dir=page_dir)

            print(f"Page '{title}': saved {total} images.")
            grand_total += total

        print(f"\nDone. Saved {grand_total} images in '{output_root}'.")

    finally:
        scraper.close()


if __name__ == "__main__":
    main()
