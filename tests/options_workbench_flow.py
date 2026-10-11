"""Optional formal UI driver for the original Local/Guardian trading scenario.

API requests reach that scenario's actual ASGI app and MariaDB. Retained SSE
frames use follow=false to bound ASGI reads; this does not test live streaming.
"""
import json
import os
from urllib.parse import parse_qsl, urlencode, urlsplit

from playwright.async_api import async_playwright, expect


async def start_confirmed_plan(client, basket_id, start_request):
    responses, errors = [], []
    prefix = '/options-api/v1'
    start_path = prefix + '/baskets/' + basket_id + '/start'
    authorization = client.headers['authorization']
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True,
            executable_path=os.environ.get('CHROMIUM_EXECUTABLE', '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'))
        try:
            page = await browser.new_page(viewport={'width': 1440, 'height': 950})
            await page.add_init_script("localStorage.setItem('algoTrader.accessToken', " + json.dumps(authorization.removeprefix('Bearer ')) + ");")
            page.on('pageerror', lambda error: errors.append(str(error)))

            async def gateway(route):
                request = route.request
                parsed = urlsplit(request.url)
                assert parsed.path.startswith(prefix)
                assert request.headers['authorization'] == authorization
                query = dict(parse_qsl(parsed.query))
                if request.headers.get('accept') == 'text/event-stream':
                    query['follow'] = 'false'
                path = parsed.path + ('?' + urlencode(query) if query else '')
                headers = {key: value for key, value in request.headers.items()
                    if key in {'authorization', 'accept', 'content-type', 'idempotency-key', 'last-event-id'}}
                try:
                    response = await client.request(request.method, path, content=request.post_data_buffer, headers=headers)
                except Exception as error:
                    errors.append(f'{request.method} {path}: {error!r}')
                    await route.fulfill(status=500, json={'detail': {'message': errors[-1]}})
                    return
                responses.append((request, response))
                await route.fulfill(status=response.status_code, body=response.content,
                    content_type=response.headers.get('content-type', 'application/json'))

            await page.route('**/options-api/**', gateway)
            await page.goto(os.environ['ATI_OPTIONS_UI_TEST_URL'].rstrip('/') + '/options/baskets/' + basket_id)
            await expect(page.get_by_role('button', name='开始本次交易', exact=True)).to_be_enabled()
            assert not any(request.method == 'POST' for request, _ in responses)
            await page.get_by_role('button', name='开始本次交易', exact=True).click()
            await expect(page.get_by_role('heading', name='本轮冻结计划', exact=True)).to_be_visible()
            starts = [(request, response) for request, response in responses if request.method == 'POST' and urlsplit(request.url).path == start_path]
            assert len(starts) == 1
            request, response = starts[0]
            assert request.post_data_json == start_request
            assert response.status_code == 202, response.text
            round_id = response.json()['round_id']
            assert urlsplit(page.url).path == '/options/rounds/' + round_id
            assert any(urlsplit(request.url).path == prefix + '/rounds/' + round_id and result.status_code == 200
                for request, result in responses)
            assert not errors, errors
            return response, request.headers['idempotency-key']
        finally:
            await page.unroute_all(behavior='wait')
            await browser.close()
            assert not errors, errors
