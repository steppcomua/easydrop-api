from dataclasses import dataclass
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit

from scripts.probe_checkout import ORIGIN

from .crm_browser import CRMError, crm_session
from .statuses import CRMState, DeliveryStatus, normalize_delivery_status


TABS = (CRMState.NEW, CRMState.ACCEPTED, CRMState.RETURNED, CRMState.DECLINED)


@dataclass(frozen=True)
class CRMObservation:
    crm_order_id: str
    model_name: str | None
    size: str | None
    quantity: int
    crm_status: CRMState
    delivery_status: DeliveryStatus | None
    delivery_status_raw: str | None
    tracking_number: str | None


@dataclass(frozen=True)
class CRMScan:
    rows: dict[str, CRMObservation]
    tracking_marker: str | None
    first_pages_hash: str
    full_scan: bool
    missing_ids: frozenset[str] = frozenset()


def read_order_rows(page, tab: CRMState, *, ids: set[str] | None = None, marker: str | None = None) -> list[CRMObservation]:
    rows = page.locator(".divTableBody > .rt-row.cart-order").evaluate_all(
        r"""(rows, {ids, marker}) => {
            const wanted = ids === null ? null : new Set(ids);
            const text = el => (el?.textContent || "").trim().replace(/\s+/g, " ") || null;
            return rows.flatMap(row => {
                const id = text(row.querySelector(":scope > .pk_col"));
                if (!id || !/^\d+$/.test(id) || (wanted && !wanted.has(id))) return [];
                if (marker && !row.textContent.includes(marker)) {
                    const detail = row.nextElementSibling;
                    if (!detail?.classList.contains("description-" + id) || !detail.textContent.includes(marker)) return [];
                }
                const model = row.querySelector(":scope > .model_col");
                const size = text(row.querySelector(":scope > .size_col"));
                const raw = text(row.querySelector(":scope > .delivery_status_col"));
                const numbers = new Set();
                for (const copy of row.querySelectorAll(':scope > .divTableCell .btn-copy[onclick^="copyText("]')) {
                    const match = copy.getAttribute("onclick").match(/\b\d{14}\b/);
                    if (match) numbers.add(match[0]);
                }
                return [{id, model: text(model?.querySelector("a")) || text(model), size, raw,
                         tracking: numbers.size === 1 ? [...numbers][0] : null}];
            });
        }""", {"ids": list(ids) if ids is not None else None, "marker": marker},
    )
    return [CRMObservation(
        crm_order_id=row["id"], model_name=row["model"], size=row["size"], quantity=1,
        crm_status=tab, delivery_status=normalize_delivery_status(row["raw"]),
        delivery_status_raw=row["raw"], tracking_number=row["tracking"],
    ) for row in rows]


def open_crm_tab(page, tab: CRMState) -> None:
    path = f"/pcorders/{tab}/"
    page.goto(ORIGIN + path, wait_until="domcontentloaded")
    page.wait_for_url(re.compile("^" + re.escape(ORIGIN + path) + r"(?:\?.*)?$"))
    page.locator(".divTableBody").first.wait_for(state="attached")


def next_page_button(page):
    return page.locator(".paginate_button.next:not(.disabled) > a").filter(visible=True).first


def next_crm_pages(page, tab: CRMState):
    path = f"/pcorders/{tab}/"
    seen_pages = set()
    while (button := next_page_button(page)).count():
        action = button.get_attribute("onclick") or ""
        if not re.fullmatch(r"applyFilters\('\d+'\)", action) or action in seen_pages:
            raise CRMError("unexpected_order_pagination")
        seen_pages.add(action)
        key = page.locator(".divTableBody > .rt-row.cart-order").evaluate_all("rows => rows.map(row => row.id).join('|')")
        button.click()
        page.wait_for_function(
            """old => document.querySelector('.divTableBody') &&
                      [...document.querySelectorAll('.divTableBody > .rt-row.cart-order')]
                        .map(row => row.id).join('|') !== old""",
            arg=key,
        )
        if urlsplit(page.url).path != path or not page.url.startswith(ORIGIN + "/"):
            raise CRMError("unexpected_order_pagination")
        yield page


def iter_crm_tab(page, tab: CRMState):
    open_crm_tab(page, tab)
    yield page
    yield from next_crm_pages(page, tab)


def order_list_markers(page) -> dict:
    return page.evaluate(r"""() => {
        const marker = [...document.querySelectorAll(".mt-10")].map(el => el.textContent)
            .map(text => text.match(/Останнє оновлення ТТН:\s*(\d{2}\.\d{2}\.\d{4})\s+(\d{2}:\d{2})/))
            .find(Boolean);
        const range = document.body.innerText.match(/Показані результати\s+(\d+)\s*-\s*(\d+)\s+з\s+(\d+)/);
        const visibleRows = [...document.querySelectorAll(".divTableBody > .rt-row.cart-order")];
        const rowIds = visibleRows.map(row => row.querySelector(":scope > .pk_col")?.textContent.trim() || "");
        const rows = visibleRows.map(row => [
            row.id, row.querySelector(".delivery_status_col")?.textContent.trim() || "",
            row.querySelector(':scope > .divTableCell .btn-copy[onclick^="copyText("]')?.getAttribute("onclick") || "",
            row.querySelector(".model_col")?.textContent.trim() || "",
            row.querySelector(".size_col")?.textContent.trim() || "",
        ]);
        return {tracking: marker ? marker[1] + " " + marker[2] : null,
                range: range ? range.slice(1).map(Number) : null, row_ids: rowIds, rows};
    }""")


def complete_order_list(pages: list[dict]) -> bool:
    first_range = pages[0]["range"]
    if first_range is None:
        return False
    total = first_range[2]
    if total == 0:
        return len(pages) == 1 and first_range == [0, 0, 0] and not pages[0]["row_ids"]
    seen = set()
    for page in pages:
        extent, page_ids = page["range"], page["row_ids"]
        if (extent != [len(seen) + 1, len(seen) + len(page_ids), total] or not page_ids
                or not all(re.fullmatch(r"[0-9]+", crm_id) for crm_id in page_ids)):
            return False
        seen.update(page_ids)
        if len(seen) != extent[1]:
            return False
    return len(seen) == total


def needs_full_scan(previous: dict | None, tracking_marker: str | None, first_pages_hash: str, required: bool) -> bool:
    return (required or not previous or not tracking_marker or tracking_marker != previous["tracking_marker"]
            or first_pages_hash != previous["first_pages_hash"])


def read_only_crm_request(route) -> None:
    request = route.request
    url = urlsplit(request.url)
    login = f"{url.scheme}://{url.netloc}" == ORIGIN and url.path.rstrip("/") == "/login"
    if request.method in {"GET", "HEAD", "OPTIONS"} or (login and request.method == "POST"):
        route.continue_()
    else:
        route.abort()


def inspect_crm_orders(account: dict, ids: set[str], previous: dict | None = None, *, require_full: bool = False) -> CRMScan:
    rows: dict[str, CRMObservation] = {}
    conflicts = set()
    first_pages = {}
    paginated = set()
    complete = False

    def collect(page, tab: CRMState) -> None:
        for row in read_order_rows(page, tab, ids=ids):
            previous_row = rows.get(row.crm_order_id)
            if previous_row is not None and previous_row != row:
                conflicts.add(row.crm_order_id)
            rows[row.crm_order_id] = row

    with crm_session(account, read_only_crm_request, desktop=True) as page:
        for tab in TABS:
            open_crm_tab(page, tab)
            first_pages[tab] = order_list_markers(page)
            collect(page, tab)
            if next_page_button(page).count():
                paginated.add(tab)
        tracking_marker = first_pages["accepted"]["tracking"]
        fingerprint = {tab: (data["range"], data["rows"], tab in paginated) for tab, data in first_pages.items()}
        first_pages_hash = sha256(json.dumps(fingerprint, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if needs_full_scan(previous, tracking_marker, first_pages_hash, require_full):
            complete = True
            for tab, first in first_pages.items():
                pages = [first]
                if tab in paginated:
                    open_crm_tab(page, tab)
                    reopened = order_list_markers(page)
                    if (first["range"], first["row_ids"]) != (reopened["range"], reopened["row_ids"]):
                        complete = False
                    pages = [reopened]
                    collect(page, tab)
                    for view in next_crm_pages(page, tab):
                        pages.append(order_list_markers(view))
                        collect(view, tab)
                if not complete_order_list(pages):
                    complete = False
    missing = frozenset(ids - rows.keys()) if complete else frozenset()
    return CRMScan({key: row for key, row in rows.items() if key not in conflicts},
                   tracking_marker, first_pages_hash, complete, missing)
