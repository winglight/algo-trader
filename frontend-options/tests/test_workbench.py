"""Browser verification of the first Local workbench slice, isolated API input."""
import json
import os
from pathlib import Path

from playwright.sync_api import sync_playwright


def test_visible_workbench_import_details_and_navigation():
    workspace = Path(__file__).resolve().parents[3]
    selection = json.loads((workspace / "ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json").read_text())["selection"]
    target = dict(broker="IBKR", environment="PAPER", account_id="DU-FIXTURE", profile_id="fixture", expected_generation=1)
    calls, errors = [], []
    reviewed = False
    accepted = False
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.getenv("CHROMIUM_EXECUTABLE", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))
        page = browser.new_page(viewport={"width": 1440, "height": 950})
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.add_init_script("localStorage.setItem('algoTrader.accessToken','isolated-ui-user');")
        def route(request_route):
            nonlocal reviewed, accepted
            request = request_route.request
            calls.append((request.method, request.url, request.post_data_json))
            assert request.headers["authorization"] == "Bearer isolated-ui-user"
            path = request.url.split("/options-api/v1", 1)[1].split("?", 1)[0]
            if path == "/events":
                if request.headers.get("accept") == "text/event-stream":
                    request_route.fulfill(content_type="text/event-stream", body=": keepalive\n\n")
                    return
                payload = dict(items=[], next_cursor=0, projection_revision=0)
            elif path == "/imports" and request.method == "POST":
                assert request.headers["idempotency-key"] and request.post_data_json["context"] is None
                payload = dict(import_id="received", status="RECEIVED")
            elif path == "/execution-context":
                payload = dict(execution_target=target)
            elif path == "/imports/received/review":
                assert request.post_data_json == dict(context=target, expected_version=1)
                reviewed = True
                payload = dict(status="REVIEW_PENDING")
            elif path == "/imports/received/accept":
                assert request.post_data_json["item_ids"] == [selection["selection_id"]]
                assert request.post_data_json["review_hash"] == "b"*64
                accepted = True
                payload = dict(results=[dict(basket_id="basket-fixture", status="ACCEPTED_AS_DRAFT")])
            elif path == "/imports":
                payload = dict(items=[dict(import_id="received", status="REVIEWED", resource_version=2,
                    created_at="2026-10-08T12:00:00Z")], next_cursor=None)
            elif path == "/imports/received":
                payload = dict(import_id="received", resource_version=2 if reviewed else 1, context=target if reviewed else None, status="ACCEPTED" if accepted else "REVIEWED" if reviewed else "RECEIVED", bundle=dict(iss="Fixture Studio", environment="PAPER",
                    payload_hash="a"*64, exp=1791547200, selections=[selection]), reasons=[], review=dict(review_version=2, review_hash="b"*64,
                    expires_at="2099-10-09T12:00:00Z", items=[dict(selection_id=selection["selection_id"], status="REVIEWED", reason_codes=[], bindings=[])]) if reviewed else None)
            elif path == "/baskets":
                payload = dict(items=[dict(basket_id="basket-fixture", underlying="SPY", status="DRAFT", resource_version=1,
                    execution_target=target, created_at="2026-10-08T12:00:00Z")], next_cursor=None)
            elif path == "/baskets/basket-fixture":
                payload = dict(basket_id="basket-fixture", status="DRAFT", execution_target=target, plan=None,
                    origin=dict(selection=selection))
            elif path == "/rounds":
                payload = dict(items=[], next_cursor=None)
            else:
                raise AssertionError("Unexpected hidden/detail request: " + path)
            request_route.fulfill(content_type="application/json", body=json.dumps(payload))
        page.route("**/options-api/v1/**", route)
        page.goto(os.getenv("ATI_OPTIONS_UI_TEST_URL", "http://127.0.0.1:24175") + "/options/inbox")
        page.get_by_role("button", name="查看", exact=True).wait_for()
        assert not any("/imports/received" in call[1] or "/baskets" in call[1] or "/rounds" in call[1] for call in calls)
        page.get_by_role("button", name="查看", exact=True).click()
        page.get_by_role("heading", name="方案来源与复核").wait_for()
        assert page.locator("#detail").inner_text().find(selection["legs"][0]["contract"]["strike"]) >= 0
        assert "a"*64 in page.locator("#detail").inner_text()
        page.get_by_role("button", name="读取当前已连接账户").click()
        page.get_by_role("button", name="复核此账户").click()
        page.get_by_role("button", name="接受选中方案").click()
        page.get_by_role("link", name="打开交易草案 basket-fixture").wait_for()
        page.get_by_role("link", name="交易组合", exact=True).click()
        page.get_by_role("button", name="查看", exact=True).wait_for()
        assert not any("/baskets/basket-fixture" in call[1] or "/rounds" in call[1] for call in calls)
        page.get_by_role("button", name="查看", exact=True).click()
        page.locator("#detail .context").wait_for()
        assert "DU-FIXTURE" in page.locator("#detail").inner_text()
        page.get_by_role("link", name="交易轮次", exact=True).click()
        page.get_by_role("heading", name="暂无交易轮次").wait_for()
        page.get_by_role("link", name="接收箱", exact=True).click()
        page.locator("#upload").set_input_files(dict(name="signed-options.json", mimeType="application/json", buffer=b'{"jws":"isolated-fixture"}'))
        page.get_by_role("heading", name="方案来源与复核").wait_for()
        assert len([call for call in calls if call[0] == "POST"]) == 3
        assert not errors, errors
        output = Path(__file__).resolve().parents[1] / "test-results"
        output.mkdir(exist_ok=True)
        page.screenshot(path=str(output / "workbench-desktop.png"), full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(output / "workbench-mobile.png"), full_page=True)
        browser.close()
