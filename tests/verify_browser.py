"""Standalone offline UI regression. Run with Python Playwright and Edge."""
from pathlib import Path
import sys
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from webapp import app


def main():
    client = app.test_client()

    def respond(route):
        request = route.request
        url = urlsplit(request.url)
        if url.hostname != "localhost":
            return route.abort()
        response = client.open(url.path, method=request.method, data=request.post_data,
                               content_type=request.headers.get("content-type"))
        route.fulfill(status=response.status_code, body=response.data, content_type=response.content_type)

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(channel="msedge")
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", respond)
        page.goto("http://localhost/")
        page.set_input_files("#fileInput", {"name": "=input.csv", "mimeType": "text/csv",
                            "buffer": b"0.1,0.2\n0.2,0.5\n0.3,1\n0.4,0.5\n0.5,0.2\n"})
        page.select_option("#model", "gaussian")
        page.fill("#peakCount", "1")
        page.click("#fitActiveButton")
        expect(page.locator("#fileList")).to_contain_text("已拟合")
        expect(page.locator("#rSquared")).not_to_have_text("—")
        page.select_option("#axisMode", "ln")
        expect(page.locator("#rSquared")).to_have_text("—")
        expect(page.locator("#chartLegend")).to_contain_text("原始")
        with page.expect_download() as download:
            page.click("#exportButton")
        csv = download.value.path().read_text(encoding="utf-8-sig")
        assert "'=input.csv" in csv and "参数已变" in csv and "total" not in csv
        page.select_option("#axisMode", "linear")
        expect(page.locator("#rSquared")).not_to_have_text("—")
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
    print("Browser regression passed")
