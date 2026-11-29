"""Inspect two EasyDrop checkout flows without submitting an order."""

from argparse import ArgumentParser
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from getpass import getpass
import os
import re
from urllib.parse import urlencode, urlsplit

from playwright.sync_api import Locator, Page, Route, expect, sync_playwright


ORIGIN = "https://easydrop.one"
CART = "/cart"
EMPTY_CART = "В кошику немає товарів"
REMOVE = "Видалити з кошику"


@dataclass(frozen=True)
class Item:
    article: str
    product: int
    size: str
    size_id: int
    quantity: int = 1
    check_limit: bool = False


@dataclass(frozen=True)
class Supplier:
    id: int
    name: str
    items: tuple[Item, ...]


SUPPLIERS = (
    Supplier(18225, "General_stores", (
        Item("B011", 260633, "35/38", 1839912, quantity=2),
        Item("B011", 260633, "39/41", 1839913, check_limit=True),
    )),
    Supplier(55, "LUXURY DROP", (Item("mb010", 253289, "39-41", 1782969),)),
)


def open_page(page: Page, path: str) -> None:
    page.goto(ORIGIN + path, wait_until="domcontentloaded")
    if urlsplit(page.url).netloc != "easydrop.one":
        raise RuntimeError("Unexpected navigation away from EasyDrop.")


def guard_order_submission(route: Route) -> None:
    request = route.request
    if urlsplit(request.url).path.rstrip("/") == "/order-data" and request.method != "GET":
        route.abort()
        return
    route.continue_()


def cart_cards(page: Page):
    return page.locator(".cart-items .item-container")


def cart_snapshot(page: Page) -> dict[str, tuple[int, str]]:
    rows = cart_cards(page).evaluate_all(
        r"""(cards) => cards.map(card => {
            const remove = [...card.querySelectorAll('a')].find(a => a.innerText.trim() === 'Видалити з кошику');
            const key = remove?.getAttribute('onclick')?.match(/^removeFromCart\('(\d+)'\)$/)?.[1];
            const product = card.id.match(/^itm-(\d+)$/)?.[1];
            const size = [...card.querySelectorAll('tr')]
                .find(row => row.cells[0]?.innerText.trim().replace(/:$/, '') === 'Розмір')
                ?.cells[1]?.innerText.trim();
            return {key, product, size};
        })"""
    )
    entries = {}
    for row in rows:
        if not all(row.get(field) for field in ("key", "product", "size")) or row["key"] in entries:
            raise RuntimeError("Could not identify each cart row by its own ID, product and size.")
        entries[row["key"]] = (int(row["product"]), row["size"])
    return entries


def locate_item(page: Page, supplier: Supplier, item: Item) -> tuple[Locator, Locator]:
    article = item.article.strip().lstrip("#").strip()
    if not article:
        raise ValueError("An article is required for catalogue search.")
    supplier_path = f"/catalog/{supplier.id}/"
    open_page(page, supplier_path + "?" + urlencode({"item-text": article, "tags": ""}))
    if urlsplit(page.url).path != supplier_path:
        raise RuntimeError(f"EasyDrop redirected away from {supplier.name}'s catalogue.")

    prefix = f"/catalog-view/{supplier.id}/"
    category_links = page.locator(f'a[href^="{prefix}"]').filter(visible=True)
    paths = category_links.evaluate_all("links => links.map(link => link.getAttribute('href'))")
    for path in dict.fromkeys(paths):
        category_path = urlsplit(path).path
        if not re.fullmatch(rf"{re.escape(prefix)}[0-9]+/", category_path):
            continue
        open_page(page, path)
        if urlsplit(page.url).path != category_path:
            raise RuntimeError(f"EasyDrop redirected away from a search result for {supplier.name}.")
        card = page.locator(f'.item-container[id="itm-{item.product}"]')
        if not card.count():
            continue
        code_row = card.locator("tr").filter(has_text="Код/Арт.")
        observed_article = code_row.inner_text().removeprefix("Код/Арт.").strip().lstrip("#").strip()
        if observed_article.casefold() != article.casefold():
            raise RuntimeError(f"Product {item.product} has an unexpected article: {observed_article}.")
        size = card.locator("a.size-option").filter(
            has=page.locator(f'input.s-pk[value="{item.size_id}"]')
        )
        expect(size.locator(".size-val")).to_have_text(item.size)
        print(f"Found {supplier.name}: {article}, product {item.product}, {item.size} (size {item.size_id}).")
        return card, size

    raise LookupError(f"Article {article} with product ID {item.product} was not found at {supplier.name}.")


def add_item(page: Page, supplier: Supplier, item: Item) -> None:
    card, size = locate_item(page, supplier, item)
    if "available-True" not in (size.get_attribute("class") or "").split():
        raise RuntimeError(f"{supplier.name} shows {item.size} as unavailable.")
    capacity = int(size.locator(".s-qty").input_value())
    if capacity < item.quantity:
        raise RuntimeError(f"{supplier.name} shows insufficient stock for {item.size}.")
    print(f"{supplier.name}, {item.size}: shown stock {capacity}, adding {item.quantity}.")

    page.wait_for_function("() => typeof window.setSize === 'function' && typeof window.jQuery === 'function'")
    selected = card.locator('input[id^="selected-size-"]')
    size.locator(".size-val").click()
    if selected.input_value() != str(item.size_id):
        # The size label sometimes receives the click without activating its parent control.
        expect(size).to_be_visible()
        size.dispatch_event("click")
    expect(selected).to_have_value(str(item.size_id))
    plus = card.locator("a.btn-plus")
    minus = card.locator("a.btn-minus")
    quantity = card.locator(".order-qty")
    expect(quantity).to_have_text("1")
    if item.check_limit and capacity <= 10:
        for _ in range(capacity):
            plus.click()
        expect(quantity).to_have_text(str(capacity))
        for _ in range(capacity - 1):
            minus.click()
        print(f"Quantity stayed at {capacity} after one extra increment.")

    for _ in range(item.quantity - 1):
        plus.click()
    expect(quantity).to_have_text(str(item.quantity))
    card.locator("a.btn-item.btn-add").click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_text("Товар успішно доданий до кошика!", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="В кошик", exact=True).click()
    page.wait_for_url(ORIGIN + CART, wait_until="domcontentloaded")


def select_delivery_option(page: Page, field: str, search: str, option: re.Pattern) -> None:
    page.locator(f"#select2-id_{field}-container").locator("..").click()
    page.locator(".select2-search__field").filter(visible=True).fill(search)
    page.locator(".select2-results__option").get_by_text(option).click()


def inspect_checkout(page: Page) -> None:
    checkout = page.get_by_role("link", name="Оформити замовлення", exact=True)
    if checkout.get_attribute("href") != "/select-address?type=warehouse":
        raise RuntimeError("Unexpected checkout entry point.")
    checkout.click()
    page.wait_for_url(ORIGIN + "/select-address?type=warehouse", wait_until="domcontentloaded")

    page.locator("#id_person_first_name").fill("Тест")
    page.locator("#id_person_last_name").fill("Перевірка")
    page.locator("#id_person_phone").fill("380000000000")
    select_delivery_option(page, "settlement", "Київ", re.compile(r"^м\. Київ\s+\(Київська обл\.\)$"))
    select_delivery_option(page, "warehouse", "1", re.compile(r"^Відділення №1:"))
    page.locator("#order-address-form-submit").filter(visible=True).click()
    page.wait_for_url(re.compile(r"^https://easydrop\.one/order-data\?"), wait_until="domcontentloaded")
    expect(page.get_by_role("button", name="Підтвердити", exact=True)).to_be_visible()
    payments = page.locator('select[name="payment_type"] option').all_text_contents()
    print("Checkout review reached. Payment types:", ", ".join(payment.strip() for payment in payments))


def remove_owned_rows(page: Page, owned: dict[str, tuple[int, str]]) -> None:
    open_page(page, CART)
    for key, expected in owned.items():
        present = cart_snapshot(page)
        if key not in present:
            continue
        if present[key] != expected:
            raise RuntimeError("A cart row changed. It was left in the cart for inspection.")
        remove = cart_cards(page).locator(f'a[onclick="removeFromCart(\'{key}\')"]')
        remove.click()
        expect(remove).to_have_count(0)
        open_page(page, CART)

    if cart_snapshot(page):
        raise RuntimeError("Unrecognized rows remain in the cart. They were left untouched.")
    expect(page.get_by_text(EMPTY_CART, exact=True)).to_be_visible()
    print("Verified empty cart.")


@contextmanager
def verified_cart(page: Page, supplier: Supplier, *, cleanup=None):
    open_page(page, CART)
    expect(page.get_by_text(EMPTY_CART, exact=True)).to_be_visible()
    owned = {}
    try:
        for item in supplier.items:
            if cart_snapshot(page) != owned:
                raise RuntimeError("The cart changed before adding the next item.")
            expected_row = (item.product, item.size)
            try:
                add_item(page, supplier, item)
            finally:
                open_page(page, CART)
                snapshot = cart_snapshot(page)
                added = {key: row for key, row in snapshot.items() if key not in owned}
                matching = {key: row for key, row in added.items() if row == expected_row}
                if len(matching) <= item.quantity:
                    owned.update(matching)
            if snapshot != owned or Counter(added.values()) != Counter({expected_row: item.quantity}):
                raise RuntimeError("Cart rows differ from the requested items.")

        print(f"Verified {len(owned)} cart rows for {supplier.name}.")
        yield owned
    finally:
        if cleanup is None or cleanup():
            remove_owned_rows(page, owned)


def probe_supplier(page: Page, supplier: Supplier, other: Supplier) -> None:
    with verified_cart(page, supplier) as owned:
        open_page(page, f"/catalog/{other.id}/?item-text=&tags=")
        path = urlsplit(page.url).path
        if path != f"/catalog/{supplier.id}/":
            raise RuntimeError(f"Supplier switching behaves differently than expected: {path}.")
        print(f"The filled cart kept the catalogue on {supplier.name}.")

        open_page(page, CART)
        if cart_snapshot(page) != owned:
            raise RuntimeError("The cart changed before opening checkout.")
        inspect_checkout(page)


@contextmanager
def signed_in_browser():
    email = os.environ.get("EASYDROP_EMAIL") or input("EasyDrop email: ").strip()
    password = os.environ.get("EASYDROP_PASSWORD") or getpass("EasyDrop password: ")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=False, slow_mo=300)
        context = browser.new_context(service_workers="block")
        context.route("https://easydrop.one/order-data**", guard_order_submission)
        page = context.new_page()
        page.set_default_timeout(8_000)
        page.set_default_navigation_timeout(12_000)
        try:
            open_page(page, "/login")
            if page.url != ORIGIN + "/login":
                raise RuntimeError("Unexpected login page.")
            page.get_by_label("Ел. пошта*").fill(email)
            page.get_by_label("Пароль*").fill(password)
            page.get_by_role("button", name="Увійти", exact=True).click()
            page.get_by_role("link", name=re.compile("Каталог товарів")).wait_for()
            yield page
        finally:
            browser.close()


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--lookup-only", action="store_true", help="Find and verify products without filling the cart.")
    args = parser.parse_args()
    with signed_in_browser() as page:
        if args.lookup_only:
            for supplier in SUPPLIERS:
                for item in supplier.items:
                    locate_item(page, supplier, item)
            print("Lookup complete. No cart changes or order submission.")
        else:
            for supplier, other in (SUPPLIERS, SUPPLIERS[::-1]):
                probe_supplier(page, supplier, other)
            print("Probe complete. No order was submitted.")


if __name__ == "__main__":
    main()
