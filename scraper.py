import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Dict, List, Optional, Set
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag

BASE_URL = "https://www.photopoint.ee/graafikalauad"
SHOP_ROOT = "https://www.photopoint.ee"
DB_PATH = Path("products.db")
JSON_PATH = Path("products.json")
MAX_PAGES = 20
REQUEST_DELAY_SECONDS = 0.35

PRODUCT_URL_RE = re.compile(r"/lisaseadmed/\d+-", re.IGNORECASE)
PRICE_RE = re.compile(r"(\d{1,3}(?:[\s\u00a0]\d{3})*(?:,\d{2})?|\d+,\d{2}|\d+)\s*€")
IMAGE_URL_RE = re.compile(r"\.(?:jpg|jpeg|png|webp)(?:[?#].*)?$", re.IGNORECASE)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:85.0) Gecko/20100101 Firefox/85.0",
    "Accept-Language": "et-EE,et;q=0.9,en;q=0.8",
}


def make_page_url(page: int) -> str:
    if page <= 1:
        return BASE_URL
    return f"{BASE_URL}?p={page}"


def get_html(session: requests.Session, url: str) -> str:
    response = session.get(url, headers=HEADERS, timeout=25)
    response.raise_for_status()
    return response.text


def clean_text(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


def parse_price_to_float(price_text: str) -> float:
    cleaned = price_text.replace("\xa0", " ").replace(" ", "").replace(",", ".")
    return float(cleaned)


def is_hidden(tag: Tag) -> bool:
    for current in [tag, *list(tag.parents)]:
        if not isinstance(current, Tag):
            continue
        if current.has_attr("hidden"):
            return True
        if str(current.get("aria-hidden", "")).lower() == "true":
            return True
        style = str(current.get("style", "")).replace(" ", "").lower()
        if "display:none" in style or "visibility:hidden" in style:
            return True
    return False


def normalize_url(value: str, base_url: str = SHOP_ROOT) -> str:
    value = value.strip()
    if not value or value.startswith("data:"):
        return ""
    if value.startswith("//"):
        value = "https:" + value
    return urljoin(base_url, value)


def image_url_from_value(value: Optional[str], base_url: str = SHOP_ROOT) -> str:
    if not value:
        return ""

    candidates = []
    for part in str(value).split(","):
        first_piece = part.strip().split()[0] if part.strip() else ""
        if first_piece:
            candidates.append(first_piece)

    for candidate in reversed(candidates):
        url = normalize_url(candidate, base_url)
        if url and IMAGE_URL_RE.search(url):
            return url
    return ""


def image_from_tag(tag: Tag, base_url: str = SHOP_ROOT) -> str:
    attrs_in_priority_order = [
        "data-src",
        "data-original",
        "data-lazy-src",
        "data-lazy",
        "data-image",
        "data-full",
        "data-large",
        "data-zoom-image",
        "src",
        "href",
        "data-srcset",
        "srcset",
    ]

    for attr in attrs_in_priority_order:
        url = image_url_from_value(tag.get(attr), base_url)
        if url:
            return url
    return ""


def first_image_from_container(container: Tag, base_url: str = SHOP_ROOT) -> str:
    if is_hidden(container):
        return ""

    for element in container.find_all(["img", "source"], recursive=True):
        if isinstance(element, Tag) and not is_hidden(element):
            url = image_from_tag(element, base_url)
            if url:
                return url

    for element in container.find_all("a", href=True, recursive=True):
        if isinstance(element, Tag) and not is_hidden(element):
            url = image_from_tag(element, base_url)
            if url:
                return url

    return ""


def image_near_anchor(anchor: Tag, base_url: str = SHOP_ROOT) -> str:
    url = first_image_from_container(anchor, base_url)
    if url:
        return url

    for sibling in [anchor.find_previous_sibling(), anchor.find_next_sibling()]:
        if isinstance(sibling, Tag):
            url = first_image_from_container(sibling, base_url)
            if url:
                return url

    parent = anchor.parent
    depth = 0
    while isinstance(parent, Tag) and depth < 6:
        url = first_image_from_container(parent, base_url)
        if url:
            return url

        previous_sibling = parent.find_previous_sibling()
        if isinstance(previous_sibling, Tag):
            url = first_image_from_container(previous_sibling, base_url)
            if url:
                return url

        next_sibling = parent.find_next_sibling()
        if isinstance(next_sibling, Tag):
            url = first_image_from_container(next_sibling, base_url)
            if url:
                return url

        parent = parent.parent
        depth += 1

    return ""


def build_product_image_lookup(soup: BeautifulSoup) -> Dict[str, str]:
    images_by_product_url: Dict[str, str] = {}

    for anchor in soup.find_all("a", href=True):
        if is_hidden(anchor):
            continue

        href = anchor.get("href", "")
        if not PRODUCT_URL_RE.search(href):
            continue

        product_url = urljoin(SHOP_ROOT, href)
        image_url = image_near_anchor(anchor)
        if image_url and product_url not in images_by_product_url:
            images_by_product_url[product_url] = image_url

    return images_by_product_url


def find_card(anchor: Tag) -> Optional[Tag]:
    fallback_card = None

    for parent in anchor.parents:
        if not isinstance(parent, Tag) or parent.name not in {"article", "li", "div"}:
            continue
        if is_hidden(parent):
            continue

        text = clean_text(parent.get_text(" ", strip=True))
        if not PRICE_RE.search(text):
            continue

        product_links = []
        for link in parent.find_all("a", href=True):
            href = link.get("href", "")
            link_text = clean_text(link.get_text(" ", strip=True))
            if PRODUCT_URL_RE.search(href) and link_text:
                product_links.append(urljoin(SHOP_ROOT, href))

        if 1 <= len(set(product_links)) <= 2:
            fallback_card = parent
            if first_image_from_container(parent):
                return parent

    if fallback_card is not None:
        return fallback_card

    if isinstance(anchor.parent, Tag) and not is_hidden(anchor.parent):
        return anchor.parent
    return None


def price_from_card(card: Tag, title: str) -> Optional[float]:
    text = clean_text(card.get_text(" ", strip=True))
    if title in text:
        text = text.split(title, 1)[1]

    match = PRICE_RE.search(text)
    if not match:
        return None
    return parse_price_to_float(match.group(1))


def picture_from_card(card: Tag) -> str:
    return first_image_from_container(card)


def extract_products(soup: BeautifulSoup) -> List[Dict[str, object]]:
    products: List[Dict[str, object]] = []
    seen_urls: Set[str] = set()
    image_lookup = build_product_image_lookup(soup)

    for anchor in soup.find_all("a", href=True):
        if is_hidden(anchor):
            continue

        href = anchor.get("href", "")
        if not PRODUCT_URL_RE.search(href):
            continue

        title = clean_text(anchor.get_text(" ", strip=True)).strip('"')
        if not title:
            continue

        product_url = urljoin(SHOP_ROOT, href)
        if product_url in seen_urls:
            continue

        card = find_card(anchor)
        if not card:
            continue

        price = price_from_card(card, title)
        if price is None:
            continue

        picture_href = image_lookup.get(product_url) or image_near_anchor(anchor) or picture_from_card(card)

        products.append(
            {
                "Title": title,
                "Price": price,
                "Picture href": picture_href,
                "Product href": product_url,
            }
        )
        seen_urls.add(product_url)

    return products


def find_next_page_url(soup: BeautifulSoup, current_url: str, current_page: int, page_has_products: bool) -> Optional[str]:
    selectors = [
        'a[rel="next"]',
        "li.next a",
        "a.next",
        ".next a",
        "a.pagination-next",
        ".pagination a[rel='next']",
    ]

    for selector in selectors:
        link = soup.select_one(selector)
        if link and link.get("href"):
            return urljoin(current_url, link["href"])

    for link in soup.find_all("a", href=True):
        if is_hidden(link):
            continue
        class_text = " ".join(link.get("class", [])).lower()
        rel_text = " ".join(link.get("rel", [])).lower() if link.get("rel") else ""
        label_text = str(link.get("aria-label", "")).lower()
        visible_text = clean_text(link.get_text(" ", strip=True)).lower()
        combined = f"{class_text} {rel_text} {label_text} {visible_text}"
        if any(word in combined for word in ["next", "järgmine", "edasi", "›", "»"]):
            return urljoin(current_url, link["href"])

    if page_has_products and current_page < MAX_PAGES:
        return make_page_url(current_page + 1)

    return None


def scrape_recursively(
    session: requests.Session,
    url: str = BASE_URL,
    current_page: int = 1,
    products: Optional[List[Dict[str, object]]] = None,
    seen_product_urls: Optional[Set[str]] = None,
    visited_page_urls: Optional[Set[str]] = None,
) -> List[Dict[str, object]]:
    if products is None:
        products = []
    if seen_product_urls is None:
        seen_product_urls = set()
    if visited_page_urls is None:
        visited_page_urls = set()

    if current_page > MAX_PAGES:
        return products

    normalized_url = url.rstrip("/")
    if normalized_url in visited_page_urls:
        return products
    visited_page_urls.add(normalized_url)

    print(f"Loen lehte {current_page}: {url}", flush=True)

    html = get_html(session, url)
    soup = BeautifulSoup(html, "html.parser")
    page_products = extract_products(soup)

    new_products = []
    for product in page_products:
        product_url = str(product["Product href"])
        if product_url not in seen_product_urls:
            new_products.append(product)
            seen_product_urls.add(product_url)

    print(
        f"Leht {current_page}: {len(new_products)} uut toodet, pildiga {sum(1 for p in new_products if p['Picture href'])}",
        flush=True,
    )

    if not new_products and current_page > 1:
        return products

    products.extend(new_products)

    next_url = find_next_page_url(soup, url, current_page, bool(page_products))
    if not next_url:
        return products

    time.sleep(REQUEST_DELAY_SECONDS)
    return scrape_recursively(
        session=session,
        url=next_url,
        current_page=current_page + 1,
        products=products,
        seen_product_urls=seen_product_urls,
        visited_page_urls=visited_page_urls,
    )


def save_json(products: List[Dict[str, object]]) -> None:
    public_products = [
        {
            "Title": product["Title"],
            "Price": product["Price"],
            "Picture href": product["Picture href"],
        }
        for product in products
    ]
    JSON_PATH.write_text(json.dumps(public_products, ensure_ascii=False, indent=2), encoding="utf-8")


def init_database() -> None:
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                price REAL NOT NULL,
                picture_href TEXT,
                product_href TEXT NOT NULL UNIQUE
            )
            """
        )
        connection.commit()


def save_database(products: List[Dict[str, object]]) -> None:
    init_database()
    rows = [
        (
            str(product["Title"]),
            float(product["Price"]),
            str(product["Picture href"]),
            str(product["Product href"]),
        )
        for product in products
    ]

    with sqlite3.connect(DB_PATH) as connection:
        connection.execute("DELETE FROM products")
        connection.executemany(
            """
            INSERT INTO products (title, price, picture_href, product_href)
            VALUES (?, ?, ?, ?)
            """,
            rows,
        )
        connection.commit()


def main() -> None:
    with requests.Session() as session:
        products = scrape_recursively(session)

    save_json(products)
    save_database(products)

    image_count = sum(1 for product in products if product["Picture href"])
    if len(products) < 150:
        print(f"Hoiatus: salvestati {len(products)} toodet. Kontrolli, kas poe HTML või kategooria on muutunud.")
    else:
        print(f"Salvestatud {len(products)} toodet andmebaasi {DB_PATH} ja faili {JSON_PATH}.")
    print(f"Pildi URL leiti {image_count}/{len(products)} tootel.")


if __name__ == "__main__":
    main()
