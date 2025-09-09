#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import csv
import re
import sys
import time
from urllib.parse import urljoin, urlparse, parse_qs, urlencode, urlunparse

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError


BASE = "https://999.md"


def log(msg):
    print(msg, flush=True)


def normalize_url(u: str) -> str:
    if not u:
        return u
    parsed = urlparse(u)
    if not parsed.scheme:
        return urljoin(BASE, u)
    return u


def ensure_ads_tab(profile_url: str) -> str:
    """
    For now the profile URL already shows 'Anunțuri'. Keep it simple.
    Normalize and return.
    """
    return normalize_url(profile_url)


def with_page_param(base_url: str, page_num: int) -> str:
    parsed = urlparse(base_url)
    q = parse_qs(parsed.query)
    q["page"] = [str(page_num)]
    new_query = urlencode({k: v[0] if isinstance(v, list) else v for k, v in q.items()})
    return urlunparse(parsed._replace(query=new_query))


def wait_for_cards(page, timeout=15000):
    try:
        page.wait_for_selector(
            'div[data-sentry-component="AdList"] .AdPhoto_wrapper__gAOIH',
            state="visible",
            timeout=timeout,
        )
        return True
    except PlaywrightTimeoutError:
        return False


def get_active_page_number(page):
    # Preferred: disabled current page button has data-test-page-value
    btn = page.locator(
        'div[data-sentry-component="Pagination"] '
        '[data-testid="pagination-page"][disabled]'
    )
    if btn.count():
        val = btn.first.get_attribute("data-test-page-value") or btn.first.inner_text()
        if val:
            txt = val.strip()
            if txt.isdigit():
                return int(txt)

    # Fallback: visibly active button
    active = page.locator(
        'div[data-sentry-component="Pagination"] '
        '[data-testid="pagination-page"].Pagination_active__BzFMR'
    )
    if active.count():
        txt = (active.first.get_attribute("data-test-page-value")
               or active.first.inner_text() or "").strip()
        if txt.isdigit():
            return int(txt)

    return None


def detect_max_pages(page, base_ads_url, timeout=15000) -> int:
    """
    Try the 'last page »' chevron; if missing, jump to ?page=9999 and read the clamped page number.
    """
    # Try explicit "last page" icon button (class name contains 'last__page')
    last_btn = page.locator(
        'div[data-sentry-component="Pagination"] button[class*="last__page"]'
    )
    try:
        if last_btn.count():
            last_btn.first.click()
            page.wait_for_selector(
                'div[data-sentry-component="AdList"]',
                timeout=timeout,
            )
            mx = get_active_page_number(page) or 1
            # restore page 1
            page.goto(with_page_param(base_ads_url, 1), wait_until="domcontentloaded")
            wait_for_cards(page, timeout)
            return mx
    except Exception:
        pass

    # Fallback: ask for an absurd page, site clamps to last
    page.goto(with_page_param(base_ads_url, 9999), wait_until="domcontentloaded")
    wait_for_cards(page, timeout)
    mx = get_active_page_number(page) or 1

    # Restore page 1
    page.goto(with_page_param(base_ads_url, 1), wait_until="domcontentloaded")
    wait_for_cards(page, timeout)
    return mx


def extract_ad_id(href: str) -> str:
    """
    /ro/82071965 -> 82071965
    /ro/88605607?foo=bar -> 88605607
    """
    if not href:
        return ""
    m = re.search(r"/ro/(\d+)", href)
    return m.group(1) if m else ""


def text_or_none(el):
    try:
        return (el.inner_text() or "").strip()
    except Exception:
        return None


def attr_or_none(el, attr):
    try:
        return el.get_attribute(attr)
    except Exception:
        return None


def scrape_cards_from_dom(page):
    cards = []
    wrappers = page.locator(
        'div[data-sentry-component="AdList"] .AdPhoto_wrapper__gAOIH'
    )
    count = wrappers.count()
    for i in range(count):
        w = wrappers.nth(i)
        a = w.locator('a[data-testid="photo-item-title"]').first
        href = attr_or_none(a, "href") or ""
        title = text_or_none(a) or ""
        price_el = w.locator(".AdPrice_price__2L3eA").first
        price = text_or_none(price_el) or ""
        img_el = w.locator(".AdPhoto_image__BMixw img").first
        img = attr_or_none(img_el, "src") or ""
        ad_id = extract_ad_id(href)
        cards.append(
            {
                "ad_id": ad_id,
                "title": title,
                "price_list": price,
                "url": normalize_url(href),
                "thumb": normalize_url(img),
            }
        )
    return cards


def scrape_features(page):
    """
    Parse key/value pairs from the 'Caracteristici principale' group.
    Returns a dict.
    """
    out = {}
    group = page.locator('div[data-sentry-component="Features"]')
    if not group.count():
        return out

    items = group.locator("li")
    for i in range(items.count()):
        li = items.nth(i)
        key_el = li.locator("span").first
        key = (text_or_none(key_el) or "").strip().strip(":")
        if not key:
            continue
        # collect values: could be <span> or <a>
        vals = []
        # prefer the value container
        val_container = li.locator('[class*="value__"]')
        if val_container.count():
            # links first
            for j in range(val_container.locator("a").count()):
                vals.append((text_or_none(val_container.locator("a").nth(j)) or "").strip())
            # spans
            for j in range(val_container.locator("span").count()):
                vals.append((text_or_none(val_container.locator("span").nth(j)) or "").strip())
        else:
            # fallback: any text nodes/spans
            vals.append((text_or_none(li) or "").strip())

        vals = [v for v in vals if v]
        out[key] = ", ".join(sorted(set(vals))) if vals else ""
    return out


def scrape_detail_page(page, url, timeout=20000):
    """
    Navigate into the ad page and extract details.
    """
    page.goto(url, wait_until="domcontentloaded")
    # Main pieces
    try:
        page.wait_for_selector('section[class*="styles_ad__container"]', timeout=timeout)
    except PlaywrightTimeoutError:
        # Try to continue anyway
        pass

    # Title (h1)
    title = ""
    h1 = page.locator("header h1").first
    if h1.count():
        title = (h1.inner_text() or "").strip()

    # Description
    desc = ""
    desc_el = page.locator('div[itemprop="description"]').first
    if desc_el.count():
        desc = (desc_el.inner_text() or "").strip()

    # Price (aside sidebar preferred)
    price = ""
    price_el = page.locator('aside .styles_sidebar__main__DaXQC').first
    if price_el.count():
        price = (price_el.inner_text() or "").strip()
    else:
        # fallback footer price
        price_el2 = page.locator('footer .styles_footer__main__8seZ7').first
        if price_el2.count():
            price = (price_el2.inner_text() or "").strip()

    # Region (two possible places)
    region = ""
    reg1 = page.locator('aside address .styles_address__text__duvKg').first
    reg2 = page.locator('footer .styles_region__7lsaj').first
    if reg1.count():
        region = (reg1.inner_text() or "").strip()
    elif reg2.count():
        region = (reg2.inner_text() or "").strip()
        # cleanup prefix "Regiunea:"
        region = re.sub(r"^Regiunea:\s*", "", region).strip()

    # Updated date, Type, Views (nice-to-haves)
    updated = ""
    el_upd = page.locator('aside .styles_date__voWnk').first
    if el_upd.count():
        updated = (el_upd.inner_text() or "").replace("Data actualizării:", "").strip()

    sell_type = ""
    el_type = page.locator('aside .styles_type___J9Dy').first
    if el_type.count():
        sell_type = (el_type.inner_text() or "").replace("Tipul:", "").strip()

    views = ""
    el_views = page.locator('aside [data-sentry-component="Views"]').first
    if el_views.count():
        views = (el_views.inner_text() or "").replace("Vizualizări:", "").strip()

    # Images (thumbnails)
    images = []
    for img in page.locator('.styles_slider__thumb__ug2aV img').all():
        src = img.get_attribute("src")
        if src:
            images.append(normalize_url(src))
    if not images:
        # fallback: main slider
        for img in page.locator('[data-sentry-component="ImageSlider"] img').all():
            src = img.get_attribute("src")
            if src:
                images.append(normalize_url(src))

    # Features
    features = scrape_features(page)

    # Breadcrumb category trail
    cat = ""
    crumbs = page.locator('ul.styles_breadcrumbs__1s9FY li a span')
    if crumbs.count():
        parts = []
        for i in range(crumbs.count()):
            parts.append((crumbs.nth(i).inner_text() or "").strip())
        cat = " > ".join([p for p in parts if p])

    return {
        "detail_title": title,
        "detail_price": price,
        "detail_region": region,
        "detail_updated": updated,
        "detail_type": sell_type,
        "detail_views": views,
        "detail_images": "|".join(images),
        "detail_category": cat,
        "detail_description": desc,
        **{f"feat_{k}": v for k, v in features.items()},
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True, help="Profile URL, e.g. https://999.md/ro/profile/USER")
    parser.add_argument("--csv", default="ads.csv", help="Output CSV path")
    parser.add_argument("--timeout", type=int, default=15000, help="Wait timeout ms")
    parser.add_argument("--headful", action="store_true", help="Run non-headless")
    parser.add_argument("--sleep", type=float, default=0.6, help="Sleep seconds between page hops")
    args = parser.parse_args()

    base_ads_url = ensure_ads_tab(args.url)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not args.headful)
        ctx = browser.new_context()
        page = ctx.new_page()

        page.goto(base_ads_url, wait_until="domcontentloaded")
        ok = wait_for_cards(page, args.timeout)
        if not ok:
            log("[WARN] Ad list not visible; continuing anyway.")

        max_pages = detect_max_pages(page, base_ads_url, timeout=args.timeout)
        log(f"[INFO] detected {max_pages} page(s) of ads")

        all_cards = []
        seen = set()

        for pn in range(1, max_pages + 1):
            url = with_page_param(base_ads_url, pn)
            page.goto(url, wait_until="domcontentloaded")
            if not wait_for_cards(page, args.timeout):
                log(f"[WARN] page {pn}: no cards visible (timeout); skipping")
                continue

            cards = scrape_cards_from_dom(page)
            new = 0
            for c in cards:
                key = c.get("ad_id") or c.get("url")
                if key and key not in seen:
                    seen.add(key)
                    all_cards.append(c)
                    new += 1
            log(f"[INFO] page {pn}/{max_pages}: +{new} new (total {len(all_cards)})")
            time.sleep(args.sleep)

        # Enrich with details
        for i, card in enumerate(all_cards, 1):
            href = card.get("url")
            if not href:
                continue
            try:
                details = scrape_detail_page(page, href, timeout=args.timeout)
                card.update(details)
                log(f"[INFO] [{i}/{len(all_cards)}] scraped details for ad {card.get('ad_id') or ''}")
            except Exception as e:
                log(f"[ERR ] [{i}/{len(all_cards)}] detail scrape failed: {e}")

            time.sleep(args.sleep)

        # CSV columns: listing + detail + features (dynamic). Gather all keys.
        keys = set()
        for c in all_cards:
            keys.update(c.keys())
        fieldnames = sorted(keys)

        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames)
            w.writeheader()
            for row in all_cards:
                w.writerow(row)

        log(f"[DONE] CSV -> {args.csv}")

        ctx.close()
        browser.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
