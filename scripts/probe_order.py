"""Allocate a JSON order and verify the resulting EasyDrop carts without checkout."""

from argparse import ArgumentParser
from pathlib import Path
import re

from playwright.sync_api import Page, expect

from allocation import Allocation, Candidate, Order, StockKey, allocate, load_order
from probe_checkout import CART, EMPTY_CART, Item, Supplier, locate_item, open_page, signed_in_browser, verified_cart


def candidate_item(candidate: Candidate, quantity: int = 1) -> Item:
    return Item(candidate.article, candidate.product_id, candidate.size_label, candidate.size_id, quantity)


def read_stock(page: Page, order: Order) -> dict[StockKey, int]:
    stock = {}
    for line in order.lines:
        for candidate in line.candidates:
            supplier = Supplier(candidate.supplier_id, candidate.supplier_name, ())
            _, size = locate_item(page, supplier, candidate_item(candidate))
            available = "available-True" in (size.get_attribute("class") or "").split()
            raw_quantity = size.locator(".s-qty").input_value().strip()
            if not raw_quantity.isdecimal() or available != (int(raw_quantity) > 0):
                raise RuntimeError(f"Stock is ambiguous for {supplier.name}, {candidate.article}, size {line.size}.")
            stock[candidate.stock_key] = int(raw_quantity)
            print(f"Stock: {supplier.name}, {line.size}, {raw_quantity}.")
    return stock


def verify_allocation(page: Page, plan: list[Allocation]) -> None:
    batches: dict[tuple[int, str], list[Item]] = {}
    for part in plan:
        candidate = part.candidate
        key = (candidate.supplier_id, candidate.supplier_name)
        batches.setdefault(key, []).append(candidate_item(candidate, part.quantity))
        print(f"Plan: {part.line.model_id}, {part.line.size} × {part.quantity} → {candidate.supplier_name}.")

    for (supplier_id, supplier_name), items in batches.items():
        with verified_cart(page, Supplier(supplier_id, supplier_name, tuple(items))):
            print(f"Showing the checked cart for {supplier_name} before removing the test rows.")
            page.wait_for_timeout(2500)


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("orders", nargs="+", type=Path, help="JSON draft orders to preview in sequence.")
    args = parser.parse_args()
    orders = [load_order(path) for path in args.orders]
    if len({order.crm_account_id for order in orders}) != 1:
        parser.error("Run a separate browser session for each EasyDrop account.")

    with signed_in_browser() as page:
        block_checkout = re.compile(r"^https://easydrop\.one/(?:select-address|order-data)(?:[/?]|$)")
        page.route(block_checkout, lambda route: route.abort())
        for order in orders:
            print(f"Draft {order.external_order_id}, store {order.store_id}, account {order.crm_account_id}.")
            open_page(page, CART)
            expect(page.get_by_text(EMPTY_CART, exact=True)).to_be_visible()
            stock = read_stock(page, order)
            verify_allocation(page, allocate(order, stock))
        print("All carts verified and restored to empty. No order was submitted.")


if __name__ == "__main__":
    main()
