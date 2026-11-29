import os
import unittest
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from playwright.sync_api import sync_playwright

from app.contracts import FulfillmentPart, PreviewItem
from app.crm_checkout import ORIGIN, CheckoutError, ReviewGuard, confirm_order, matching_receipts
from app.statuses import CRMState


CONFIRM_PAGE = """
<form method="post" action="/order-data">
  <input id="id_comment" name="comment">
  <button type="submit">Підтвердити</button>
</form>
"""


class BrowserFixture:
    """Fulfills every request in memory, including the confirmation POST."""

    def __init__(self, guard, marker, expected_rows):
        self.guard = guard
        self.marker = marker
        self.expected_rows = expected_rows
        self.checkpoints = []
        self.posts = []
        self.receipt_available = False

    def handle(self, route):
        # Apply the production navigation guard but never pass a request to the network.
        fixture = self

        class OfflineRoute:
            request = route.request

            def abort(self):
                route.abort()

            def continue_(self):
                fixture.respond(route)

        self.guard(OfflineRoute())

    def respond(self, route):
        request = route.request
        url = urlsplit(request.url)
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            route.abort()
        elif request.method == "GET" and url.path == "/order-data":
            route.fulfill(body=CONFIRM_PAGE, content_type="text/html; charset=utf-8")
        elif request.method == "POST" and url.path == "/order-data":
            data = parse_qs(request.post_data or "")
            self.posts.append((data.get("comment"), self.checkpoints[:]))
            route.fulfill(body="<p>Target accepted the test submission.</p>", content_type="text/html")
        elif request.method == "GET" and url.path in {"/pcorders/new/", "/pcorders/accepted/"}:
            body = '<div class="divTableBody">'
            if (self.posts or self.receipt_available) and url.path.endswith("/new/"):
                # This row has the same sizes available but belongs to a different order.
                body += self.row(9, "38", "unrelated")
                for number, size in self.expected_rows:
                    body += self.row(number, size, self.marker)
            route.fulfill(body=body + "</div>", content_type="text/html; charset=utf-8")
        else:
            route.abort()

    @staticmethod
    def row(number, size, note):
        return (
            f'<div id="rt-row-{number}" class="rt-row cart-order">'
            f'<div class="pk_col">{number}</div><div class="size_col">{size}</div></div>'
            f'<div class="description description-{number}" hidden><span>{note}</span></div>'
        )


class CheckoutConfirmationTest(unittest.TestCase):
    def exercise(self, expected_rows, success, *, read_only=False):
        part = FulfillmentPart(id=uuid4(), status="pending", supplier_id=23274, supplier_name="Test fixture", items=[
            PreviewItem(model_id="demo", size=size, quantity=1, article="TEST", product_id=1, size_id=i)
            for i, size in enumerate(("38", "40"), 1)
        ])
        guard = ReviewGuard()
        marker = f"order-part:{part.id}"
        fixture = BrowserFixture(guard, marker, expected_rows)
        fixture.receipt_available = read_only

        def checkpoint(checked_part, status):
            self.assertEqual(checked_part, part)
            fixture.checkpoints.append(status)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=os.environ.get("CHECKOUT_BROWSER_CHANNEL") or None)
            try:
                context = browser.new_context(service_workers="block")
                context.route("**/*", fixture.handle)
                page = context.new_page()
                if read_only:
                    rows = matching_receipts(page, [part], (CRMState.NEW, CRMState.ACCEPTED))[part.id]
                    self.assertEqual([(row.crm_order_id, row.size) for row in rows], [("10", "38"), ("11", "40")])
                else:
                    page.goto(ORIGIN + "/order-data?type=warehouse")
                    guard.review_query = [("type", "warehouse")]
                    button = page.get_by_role("button", name="Підтвердити", exact=True)
                    if success:
                        rows = confirm_order(page, button, guard, part, checkpoint)
                        self.assertEqual([(row.crm_order_id, row.size) for row in rows], [("10", "38"), ("11", "40")])
                    else:
                        with self.assertRaisesRegex(CheckoutError, "confirmation_unverified"):
                            confirm_order(page, button, guard, part, checkpoint)
            finally:
                browser.close()
        self.assertEqual(fixture.posts, [] if read_only else [([marker], ["submitting"])])

    def test_finds_two_marked_rows_in_their_details(self):
        self.exercise([(10, "38"), (11, "40")], success=True)

    def test_incomplete_receipt_does_not_submit_a_second_time(self):
        self.exercise([(10, "38")], success=False)

    def test_manual_reconciliation_reads_receipt_without_submitting(self):
        self.exercise([(10, "38"), (11, "40")], success=True, read_only=True)


if __name__ == "__main__":
    unittest.main()
