"""Exercise published URLs and the pinned UI in a real, network-intercepted browser."""

from __future__ import annotations

import re
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import Page, Route, sync_playwright

if __package__:
    from .publication import MOUNT, PREFIX
else:
    from publication import MOUNT, PREFIX


class PagesHandler(SimpleHTTPRequestHandler):
    def do_GET(self) -> None:
        if not self.path.startswith(MOUNT):
            self.send_error(404)
            return
        self.path = "/" + self.path.removeprefix(MOUNT)
        super().do_GET()

    def log_message(self, format: str, *args: object) -> None:
        pass


def check_diagrams(page: Page, count: int) -> None:
    # Zensical renders into a closed shadow root. A light DOM query cannot
    # distinguish a finished diagram from an empty/error placeholder.
    page.wait_for_function(
        """n => {
        const diagrams = [...document.querySelectorAll("div.mermaid")];
        return diagrams.length === n && diagrams.every(d => d.offsetWidth && d.offsetHeight);
    }""",
        arg=count,
    )
    session = page.context.new_cdp_session(page)
    try:
        root = session.send("DOM.getDocument", {"depth": 0})["root"]
        nodes = session.send("DOM.querySelectorAll", {"nodeId": root["nodeId"], "selector": "div.mermaid"})
        for node_id in nodes["nodeIds"]:
            node = session.send("DOM.describeNode", {"nodeId": node_id, "pierce": True, "depth": 3})["node"]
            svg = [
                child for shadow in node["shadowRoots"] for child in shadow["children"] if child["nodeName"] == "svg"
            ]
            if len(svg) != 1 or "error" in svg[0]["attributes"]:
                raise ValueError(f"Mermaid failed at {page.url}")
    finally:
        session.detach()


def check_controls(page: Page, origin: str) -> None:
    for route in ("", "getting-started/", "definitions/workflows/permissions/"):
        page.goto(origin + MOUNT + route)
        for locale in ("zh-CN", "en"):
            page.locator(".md-select button").hover()
            page.locator(f'.md-select a[hreflang="{locale}"]').click()
            page.wait_for_url(origin + MOUNT + PREFIX[locale] + route)
    page.goto(origin + MOUNT + PREFIX["zh-CN"])
    toggle = page.locator('label[for^="__palette"]:visible')
    for scheme in ("default", "slate"):
        toggle.click()
        page.locator(f'body[data-md-color-scheme="{scheme}"]').wait_for()
    page.locator(".md-search__button").click()
    for term in ("工作流", "权限", "候选"):
        page.get_by_role("combobox").fill(term)
        matches = page.get_by_role("option").filter(has=page.locator("mark").filter(has_text=term))
        matches.first.wait_for()
        if not matches.first.evaluate("el => el.href").startswith(origin + MOUNT + PREFIX["zh-CN"]):
            raise ValueError(f"Wrong search locale for {term}")
        # Require an actual interior hit in contiguous Chinese text.
        if not any(re.search(rf"[一-龥]{term}[一-龥]", text) for text in matches.all_text_contents()):
            raise ValueError(f"No interior Chinese search match for {term}")
        print(f"Chinese interior search passed for {term}")


def check_browser(site: Path, diagrams: dict[str, int]) -> None:
    errors: list[str] = []
    handler = partial(PagesHandler, directory=str(site.resolve()))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server, sync_playwright() as playwright:
        origin = f"http://127.0.0.1:{server.server_port}"

        def intercept(route: Route) -> None:
            if route.request.url.startswith(origin + "/"):
                route.continue_()
            else:
                errors.append(f"External request {route.request.url}")
                route.abort()

        browser = playwright.chromium.launch()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            context = browser.new_context(
                color_scheme="dark", service_workers="block", viewport={"width": 1440, "height": 960}
            )
            context.route("**/*", intercept)
            context.on("response", lambda r: errors.append(f"HTTP {r.status} {r.url}") if r.status >= 400 else None)
            page = context.new_page()
            page.set_default_timeout(10000)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            for url, count in diagrams.items():
                page.goto(origin + url)
                if count:
                    check_diagrams(page, count)
                route = url.removeprefix(MOUNT).removeprefix(PREFIX["zh-CN"])
                menu = page.locator(".md-select__link").evaluate_all("els => els.map(el => el.href)")
                if menu != [origin + MOUNT + prefix + route for prefix in PREFIX.values()]:
                    raise ValueError(f"Wrong live language switcher at {url}")
                if page.evaluate("getComputedStyle(document.body).backgroundColor") != "rgb(13, 15, 18)":
                    raise ValueError(f"Unexpected dark background at {url}")
                if errors:
                    raise ValueError(errors)
            check_controls(page, origin)
            context.close()
            if errors:
                raise ValueError(errors)
            print(
                f"Chromium {browser.version}: {len(diagrams)} pages, {sum(diagrams.values())} SVGs, "
                "6 language switches, both palettes, no external requests, HTTP or JS errors"
            )
        finally:
            server.shutdown()
            thread.join()
            browser.close()
