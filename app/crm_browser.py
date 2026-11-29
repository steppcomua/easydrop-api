from contextlib import contextmanager
import re

from playwright.sync_api import sync_playwright

from scripts.probe_checkout import ORIGIN, open_page

from .config import settings
from .connections import settings_cipher


class CRMError(Exception):
    pass


@contextmanager
def crm_session(account: dict, guard, *, desktop: bool = False):
    cfg = settings()
    if not account["active"] or not account["crm_username"] or not account["crm_password"]:
        raise CRMError("crm_credentials_unavailable")
    cipher = settings_cipher()
    proxy = None
    if account["proxy_url"]:
        proxy = {"server": account["proxy_url"]}
        if account["proxy_username"]:
            proxy["username"] = account["proxy_username"]
        if account["proxy_password"]:
            proxy["password"] = cipher.decrypt(account["proxy_password"]).decode("utf-8")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel=cfg.checkout_browser_channel, headless=cfg.checkout_headless,
            slow_mo=200 if not cfg.checkout_headless else 0, proxy=proxy,
        )
        try:
            context_options = {"viewport": {"width": 1840, "height": 1020}} if desktop else {}
            context = browser.new_context(service_workers="block", **context_options)
            context.route("**/*", guard)
            page = context.new_page()
            page.set_default_timeout(8500)
            page.set_default_navigation_timeout(15000)
            open_page(page, "/login")
            if page.url != ORIGIN + "/login":
                raise CRMError("unexpected_login_page")
            page.get_by_label("Ел. пошта*").fill(account["crm_username"])
            page.get_by_label("Пароль*").fill(cipher.decrypt(account["crm_password"]).decode("utf-8"))
            page.get_by_role("button", name="Увійти", exact=True).click()
            page.get_by_role("link", name=re.compile("Каталог товарів")).wait_for()
            yield page
        finally:
            browser.close()
