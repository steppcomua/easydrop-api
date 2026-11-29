"""Browser checkout with exact delivery references and an explicit submission boundary."""

from collections import Counter
from decimal import Decimal
import re
from urllib.parse import parse_qsl, urljoin, urlsplit
from uuid import UUID

from playwright.sync_api import Error as BrowserError, Page, expect

from scripts.probe_checkout import CART, ORIGIN, Item, Supplier, cart_snapshot, locate_item, open_page, verified_cart

from .config import settings
from .contracts import AddressDelivery, FulfillmentPart, OrderRequest, PreviewPart
from .crm_browser import CRMError as CheckoutError, crm_session
from .crm_sync import CRMObservation, TABS, iter_crm_tab, read_only_crm_request, read_order_rows
from .order_plan import preview_order
from .statuses import CRMState


class ReviewGuard:
    def __init__(self):
        self.review_query: list[tuple[str, str]] | None = None
        self.payment_value: str | None = None
        self.allow_submit = False
        self.submitted = False
        self.receipt_navigation = False

    def __call__(self, route):
        request = route.request
        url = urlsplit(request.url)
        crm = url.scheme == "https" and url.netloc == urlsplit(ORIGIN).netloc
        order_form = crm and url.path.rstrip("/") == "/order-data"
        write = request.method not in {"GET", "HEAD", "OPTIONS"}
        if order_form and write:
            if self.allow_submit and not self.submitted and request.method == "POST" and request.is_navigation_request():
                self.submitted = True
                route.continue_()
            else:
                route.abort()
            return
        if write and (not crm or self.review_query is not None):
            route.abort()
            return
        if self.review_query is not None and request.is_navigation_request():
            if (crm and request.method == "GET" and self.receipt_navigation
                    and url.path in {"/pcorders/new/", "/pcorders/accepted/", "/mobileorders/new/", "/mobileorders/accepted/"}):
                route.continue_()
                return
            query = parse_qsl(url.query, keep_blank_values=True)
            mode = [value for key, value in query if key == "payment-type"]
            address = sorted((key, value) for key, value in query if key != "payment-type")
            if not (order_form and request.method == "GET" and self.payment_value is not None
                    and mode == [self.payment_value] and address == self.review_query):
                route.abort()
                return
        route.continue_()


def live_stock(page: Page, order) -> dict:
    stock = {}
    for line in order.lines:
        for candidate in line.candidates:
            item = Item(candidate.article, candidate.product_id, candidate.size_label, candidate.size_id)
            try:
                _, size = locate_item(page, Supplier(candidate.supplier_id, candidate.supplier_name, ()), item)
            except LookupError:
                stock[candidate.stock_key] = 0
                continue
            available = "available-True" in (size.get_attribute("class") or "").split()
            quantity = size.locator(".s-qty").input_value().strip()
            if not quantity.isdecimal() or available != (int(quantity) > 0):
                raise CheckoutError("ambiguous_stock")
            stock[candidate.stock_key] = int(quantity)
    return stock


def search_reference(page: Page, field: str, reference, hint: str | None) -> None:
    page.locator(f"#select2-id_{field}-container").locator("..").click()
    page.locator(".select2-search__field").filter(visible=True).fill(hint or str(reference))
    options = page.locator(".select2-results__option[aria-selected]")
    try:
        expect(options.first).to_be_visible(timeout=6500)
    except AssertionError as exc:
        raise CheckoutError(f"{field}_reference_not_found") from exc
    refs = options.evaluate_all("""items => {
        const $ = window.jQuery;
        const utils = $.fn.select2.amd?.require('select2/utils');
        return items.map(el => String((utils?.GetData(el, 'data') ?? $(el).data('data'))?.id ?? ''));
    }""")
    if str(reference) in refs:
        option = options.nth(refs.index(str(reference)))
    elif hint:
        option = options.filter(has_text=re.compile(r"(?<!\w)" + re.escape(hint) + r"(?!\w)", re.I))
        if option.count() != 1:
            raise CheckoutError(f"{field}_reference_not_found")
    else:
        raise CheckoutError(f"{field}_reference_not_found")
    option.click()
    try:
        expect(page.locator(f"#id_{field}")).to_have_value(str(reference))
    except AssertionError as exc:
        raise CheckoutError(f"{field}_reference_mismatch") from exc


def fill_delivery(page: Page, delivery) -> None:
    checkout = page.get_by_role("link", name="Оформити замовлення", exact=True)
    if checkout.get_attribute("href") != "/select-address?type=warehouse":
        raise CheckoutError("unexpected_checkout_link")
    checkout.click()
    page.wait_for_url(ORIGIN + "/select-address?type=warehouse")
    if delivery.type != "branch":
        label, mode = ("Доставка на поштомат", "postbox") if delivery.type == "locker" else ("Доставка на адресу", "address")
        tab = page.get_by_text(label, exact=True)
        url = urljoin(page.url, tab.get_attribute("href") or "")
        if not url.startswith(f"{ORIGIN}/select-address?type={mode}"):
            raise CheckoutError("unexpected_delivery_tab")
        tab.click()
        page.wait_for_url(url)

    fields = {"person_first_name": delivery.given_name, "person_last_name": delivery.family_name,
              "person_phone": delivery.phone}
    if isinstance(delivery, AddressDelivery):
        fields |= {"person_middle_name": delivery.patronymic, "person_building": delivery.house}
    for name, value in fields.items():
        page.locator(f"#id_{name}").fill(value)
    search_reference(page, "settlement", delivery.settlement_ref, delivery.settlement_hint)
    if isinstance(delivery, AddressDelivery):
        if delivery.street_ref:
            search_reference(page, "settlement_street", delivery.street_ref, delivery.street_hint)
        page.locator("#is_private").set_checked(delivery.private_house)
        if delivery.apartment:
            page.locator("#id_person_apartment").fill(delivery.apartment)
    else:
        search_reference(page, "warehouse", delivery.warehouse_ref, delivery.warehouse_hint)
    page.locator("#order-address-form-submit").filter(visible=True).click()
    page.wait_for_url(re.compile(r"^https://easydrop\.one/order-data\?"))


def money_input(page: Page, selector: str, minor: int) -> None:
    field = page.locator(selector).filter(visible=True)
    value = f"{Decimal(minor) / 100:f}"
    field.fill(value)
    field.blur()
    expect(field).to_have_value(value)


def fill_payment(page: Page, part: PreviewPart, method: str, guard: ReviewGuard):
    guard.review_query = sorted((key, value) for key, value in parse_qsl(urlsplit(page.url).query, keep_blank_values=True)
                                if key != "payment-type")
    payment = page.locator('select[name="payment_type"]').filter(visible=True)
    caption = "Накладений" if method == "cod" else "Передплата"
    options = dict(payment.locator("option").evaluate_all("nodes => nodes.map(o => [o.text.trim(), o.value])"))
    if caption not in options:
        raise CheckoutError("payment_method_unavailable")
    value = options[caption]
    if payment.input_value() != value:
        guard.payment_value = value
        try:
            with page.expect_navigation(
                wait_until="domcontentloaded",
                url=lambda url: dict(parse_qsl(urlsplit(url).query)).get("payment-type") == value,
            ):
                payment.select_option(value=value)
        finally:
            guard.payment_value = None
    expect(payment).to_have_value(value)
    if method == "cod":
        money_input(page, "#id_partial_prepayment", part.prepaid_minor)
        money_input(page, "#id_cost", part.cod_minor)
    else:
        money_input(page, 'input[name="sell"]', part.sale_total_minor)
    confirm = page.get_by_role("button", name="Підтвердити", exact=True)
    expect(confirm).to_be_visible()
    if page.locator("input:invalid:visible").count():
        raise CheckoutError("invalid_checkout_fields")
    return confirm


def matching_receipts(page: Page, parts: list[FulfillmentPart], tabs: tuple[CRMState, ...]) -> dict[UUID, list[CRMObservation]]:
    rows: dict[UUID, dict[str, CRMObservation]] = {part.id: {} for part in parts}
    for tab in tabs:
        for view in iter_crm_tab(page, tab):
            for part in parts:
                matches = read_order_rows(view, tab, marker=f"order-part:{part.id}")
                rows[part.id].update((row.crm_order_id, row) for row in matches)
    receipts = {}
    for part in parts:
        planned = Counter()
        for item in part.items:
            planned[item.size.casefold()] += item.quantity
        confirmed = Counter()
        for row in rows[part.id].values():
            confirmed[(row.size or "").casefold()] += row.quantity
        if planned and confirmed == planned:
            receipts[part.id] = list(rows[part.id].values())
    return receipts


def inspect_submitted_parts(account: dict, parts: list[FulfillmentPart]) -> dict[UUID, list[CRMObservation]]:
    with crm_session(account, read_only_crm_request, desktop=True) as page:
        return matching_receipts(page, parts, TABS)


def confirm_order(page: Page, button, guard: ReviewGuard, part: FulfillmentPart, checkpoint) -> list[CRMObservation]:
    target = button.evaluate("el => el.form ? [el.form.method, el.form.action] : null")
    if not target or target[0] != "post":
        raise CheckoutError("unrecognized_confirmation_form")
    url = urlsplit(target[1])
    if f"{url.scheme}://{url.netloc}" != ORIGIN or url.path.rstrip("/") != "/order-data":
        raise CheckoutError("unrecognized_confirmation_form")
    marker = f"order-part:{part.id}"
    page.locator("#id_comment").fill(marker)
    checkpoint(part, "submitting")
    guard.allow_submit = True
    guard.submitted = False
    guard.receipt_navigation = True
    try:
        button.click()
    except BrowserError:
        if not guard.submitted:
            raise CheckoutError("confirmation_unverified") from None
    if not guard.submitted:
        raise CheckoutError("confirmation_unverified")

    # Only rows carrying the marker may be linked to this checkout.
    page.set_viewport_size({"width": 1840, "height": 1020})
    for attempt in range(3):
        match = matching_receipts(page, [part], (CRMState.NEW, CRMState.ACCEPTED))
        if part.id in match:
            return match[part.id]
        if attempt < 2:
            page.wait_for_timeout(750)
    raise CheckoutError("confirmation_unverified")


def run_checkout(payload: OrderRequest, order: dict, account: dict, save_plan, checkpoint) -> None:
    cfg = settings()
    if not payload.dry_run and not cfg.checkout_allow_live:
        raise CheckoutError("live_disabled")
    draft = payload.to_draft(order["store_id"], order["crm_account_id"])
    guard = ReviewGuard()
    with crm_session(account, guard) as page:
        open_page(page, CART)
        if cart_snapshot(page):
            raise CheckoutError("cart_in_use")
        result = preview_order(payload, order["store_id"], order["crm_account_id"], live_stock(page, draft))
        parts = save_plan(result)
        for part in parts:
            supplier = Supplier(part.supplier_id, part.supplier_name, tuple(
                Item(item.article, item.product_id, item.size, item.size_id, item.quantity) for item in part.items
            ))
            confirmed = False
            with verified_cart(page, supplier, cleanup=lambda: confirmed or not guard.allow_submit) as owned:
                if cart_snapshot(page) != owned:
                    raise CheckoutError("cart_changed")
                try:
                    fill_delivery(page, payload.delivery)
                except (BrowserError, AssertionError) as exc:
                    raise CheckoutError("delivery_form_mismatch") from exc
                try:
                    try:
                        button = fill_payment(page, part, payload.payment.method, guard)
                    except (BrowserError, AssertionError) as exc:
                        raise CheckoutError("payment_form_mismatch") from exc
                    if payload.dry_run:
                        if cfg.checkout_review_seconds:
                            page.wait_for_timeout(cfg.checkout_review_seconds * 1000)
                    else:
                        rows = confirm_order(page, button, guard, part, checkpoint)
                        checkpoint(part, "placed", rows)
                        confirmed = True
                finally:
                    guard.review_query = None
            if payload.dry_run:
                checkpoint(part, "preview_completed")
            guard.allow_submit = False
            guard.receipt_navigation = False
