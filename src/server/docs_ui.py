"""Utilities for configuring API documentation user interfaces."""

from __future__ import annotations

import textwrap

from fastapi import FastAPI
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import HTMLResponse

__all__ = [
    "configure_docs_ui",
    "configure_redoc_docs",
    "DEFAULT_REDOC_JS_URL",
    "DEFAULT_SWAGGER_UI_CSS_URL",
    "DEFAULT_SWAGGER_UI_JS_URL",
]

DEFAULT_REDOC_JS_URL = "https://cdn.redoc.ly/redoc/latest/bundles/redoc.standalone.js"
DEFAULT_SWAGGER_UI_JS_URL = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"
DEFAULT_SWAGGER_UI_CSS_URL = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css"


def configure_docs_ui(
    app: FastAPI,
    *,
    docs_url: str | None,
    openapi_url: str,
    title: str | None = None,
    swagger_js_url: str = DEFAULT_SWAGGER_UI_JS_URL,
    swagger_css_url: str = DEFAULT_SWAGGER_UI_CSS_URL,
) -> None:
    """Mount an enhanced Swagger UI with auth helpers and WebSocket tooling."""

    if not docs_url:
        return

    page_title = f"{title} API explorer" if title else "API explorer"

    swagger_response = get_swagger_ui_html(
        openapi_url=openapi_url,
        title=page_title,
        swagger_js_url=swagger_js_url,
        swagger_css_url=swagger_css_url,
        swagger_ui_parameters={"persistAuthorization": True},
    )

    content = swagger_response.body.decode("utf-8")
    enhancement = textwrap.dedent(
        """
        <style>
          .swagger-ui .topbar .algo-auth-tools {
            display: flex;
            align-items: center;
            gap: 0.5rem;
            margin-left: 1rem;
          }

          .swagger-ui .topbar .algo-auth-tools input {
            min-width: 16rem;
            padding: 0.3rem 0.5rem;
          }

          .swagger-ui .topbar .algo-auth-tools .auth-status {
            font-size: 0.75rem;
            color: #f3f4f6;
          }

          .swagger-ui .ws-panel {
            margin: 2rem 0;
            padding: 1rem;
            border: 1px solid #dde3ea;
            border-radius: 6px;
            background: #f8fafc;
          }

          .swagger-ui .ws-panel h2 {
            margin-top: 0;
          }

          .swagger-ui .ws-panel textarea {
            width: 100%;
            min-height: 6rem;
            font-family: monospace;
            resize: vertical;
          }

          .swagger-ui .ws-panel pre {
            background: #0f172a;
            color: #e2e8f0;
            padding: 0.75rem;
            border-radius: 4px;
            max-height: 16rem;
            overflow: auto;
          }

          .swagger-ui .ws-panel .ws-actions {
            display: flex;
            flex-wrap: wrap;
            gap: 0.5rem;
            margin-top: 0.5rem;
          }

          .swagger-ui .ws-panel input[type="text"] {
            width: 100%;
            padding: 0.3rem 0.5rem;
            margin-bottom: 0.75rem;
          }
        </style>
        <script>
          (function () {
            const STORAGE_KEY = "algo-trader-docs-auth-token";
            const FETCH_FLAG = "algoTraderDocsFetchWrapped";
            const TOKEN_STATE_KEY = "algoTraderDocsAuthToken";

            function loadToken() {
              try {
                return sessionStorage.getItem(STORAGE_KEY) || "";
              } catch (err) {
                console.warn("Unable to access sessionStorage", err);
                return "";
              }
            }

            function storeToken(token) {
              try {
                if (token) {
                  sessionStorage.setItem(STORAGE_KEY, token);
                } else {
                  sessionStorage.removeItem(STORAGE_KEY);
                }
              } catch (err) {
                console.warn("Unable to persist auth token", err);
              }
              window[TOKEN_STATE_KEY] = token || "";
            }

            function wrapFetch() {
              if (window[FETCH_FLAG]) {
                return;
              }
              const originalFetch = window.fetch.bind(window);
              window.fetch = function (input, init) {
                const token = window[TOKEN_STATE_KEY];
                if (!token) {
                  return originalFetch(input, init);
                }

                const authHeader = `Bearer ${token}`;
                if (input instanceof Request) {
                  const headers = new Headers(init && init.headers ? init.headers : input.headers);
                  if (!headers.has("Authorization")) {
                    headers.set("Authorization", authHeader);
                  }
                  const request = new Request(input, Object.assign({}, init || {}, { headers }));
                  return originalFetch(request);
                }

                const finalInit = Object.assign({}, init || {});
                const headers = new Headers(finalInit.headers || {});
                if (!headers.has("Authorization")) {
                  headers.set("Authorization", authHeader);
                }
                finalInit.headers = headers;
                return originalFetch(input, finalInit);
              };
              window[FETCH_FLAG] = true;
            }

            function whenElement(selector, callback, timeoutMs) {
              const existing = document.querySelector(selector);
              if (existing) {
                callback(existing);
                return;
              }

              const observer = new MutationObserver((mutations, obs) => {
                const target = document.querySelector(selector);
                if (target) {
                  obs.disconnect();
                  callback(target);
                }
              });

              observer.observe(document.body, { childList: true, subtree: true });

              if (timeoutMs) {
                setTimeout(() => observer.disconnect(), timeoutMs);
              }
            }

            function setupAuthTools() {
              whenElement(
                ".swagger-ui .topbar",
                (topbar) => {
                  if (!topbar || topbar.querySelector(".algo-auth-tools")) {
                    return;
                  }

                  const tools = document.createElement("div");
                  tools.className = "algo-auth-tools";
                  tools.innerHTML = `
                    <input type="text" placeholder="Bearer token" data-testid="docs-auth-token-input" />
                    <button type="button" class="btn" data-testid="docs-auth-apply">Apply token</button>
                    <button type="button" class="btn" data-testid="docs-auth-clear">Clear</button>
                    <span class="auth-status" data-testid="docs-auth-status"></span>
                  `;
                  topbar.appendChild(tools);

                  const input = tools.querySelector("input");
                  const applyBtn = tools.querySelector('[data-testid="docs-auth-apply"]');
                  const clearBtn = tools.querySelector('[data-testid="docs-auth-clear"]');
                  const status = tools.querySelector('[data-testid="docs-auth-status"]');

                  function updateStatus(token) {
                    if (status) {
                      status.textContent = token ? "Authorization header enabled" : "Authorization header disabled";
                    }
                  }

                  function applyToken(token) {
                    storeToken(token);
                    updateStatus(token);
                  }

                  if (input) {
                    input.value = loadToken();
                  }
                  applyToken(loadToken());

                  applyBtn?.addEventListener("click", () => {
                    applyToken(input ? input.value.trim() : "");
                  });
                  clearBtn?.addEventListener("click", () => {
                    if (input) {
                      input.value = "";
                    }
                    applyToken("");
                  });
                },
                15000
              );
            }

            function normaliseWebSocketUrl(raw) {
              if (!raw) {
                return "";
              }
              const trimmed = raw.trim();
              if (!trimmed) {
                return "";
              }
              if (/^wss?:\\/\\//i.test(trimmed)) {
                return trimmed;
              }
              const scheme = window.location.protocol === "https:" ? "wss" : "ws";
              const prefix = trimmed.startsWith("/") ? trimmed : `/${trimmed}`;
              return `${scheme}://${window.location.host}${prefix}`;
            }

            function setupWebSocketPanel() {
              whenElement(
                ".swagger-ui",
                (container) => {
                  if (!container || container.querySelector(".ws-panel")) {
                    return;
                  }

                  const panel = document.createElement("section");
                  panel.className = "ws-panel";
                  panel.innerHTML = `
                    <h2>WebSocket testing</h2>
                    <p>Test WebSocket endpoints without leaving the docs.</p>
                    <label>
                      Endpoint URL
                      <input type="text" data-testid="docs-ws-url-input" placeholder="/ws/events" />
                    </label>
                    <div class="ws-actions">
                      <button type="button" class="btn" data-testid="docs-ws-connect">Connect</button>
                      <button type="button" class="btn" data-testid="docs-ws-disconnect" disabled>Disconnect</button>
                      <button type="button" class="btn" data-testid="docs-ws-clear">Clear log</button>
                    </div>
                    <label>
                      Message payload
                      <textarea data-testid="docs-ws-payload" placeholder='{"action": "ping"}'></textarea>
                    </label>
                    <div class="ws-actions">
                      <button type="button" class="btn" data-testid="docs-ws-send" disabled>Send message</button>
                    </div>
                    <pre data-testid="docs-ws-log" aria-live="polite"></pre>
                  `;
                  container.appendChild(panel);

                  const urlInput = panel.querySelector('[data-testid="docs-ws-url-input"]');
                  const connectBtn = panel.querySelector('[data-testid="docs-ws-connect"]');
                  const disconnectBtn = panel.querySelector('[data-testid="docs-ws-disconnect"]');
                  const clearBtn = panel.querySelector('[data-testid="docs-ws-clear"]');
                  const sendBtn = panel.querySelector('[data-testid="docs-ws-send"]');
                  const payloadInput = panel.querySelector('[data-testid="docs-ws-payload"]');
                  const logArea = panel.querySelector('[data-testid="docs-ws-log"]');

                  const defaultPath = "/ws/events";
                  if (urlInput && !urlInput.value) {
                    urlInput.value = defaultPath;
                  }

                  let socket = null;

                  function appendLog(message) {
                    if (!logArea) {
                      return;
                    }
                    const now = new Date().toISOString();
                    logArea.textContent += `[${now}] ${message}\n`;
                    logArea.scrollTop = logArea.scrollHeight;
                  }

                  function updateButtons(connected) {
                    if (connectBtn) {
                      connectBtn.disabled = connected;
                    }
                    if (disconnectBtn) {
                      disconnectBtn.disabled = !connected;
                    }
                    if (sendBtn) {
                      sendBtn.disabled = !connected;
                    }
                  }

                  connectBtn?.addEventListener("click", () => {
                    if (socket) {
                      appendLog("Already connected");
                      return;
                    }
                    const rawValue = urlInput ? urlInput.value : defaultPath;
                    let target = normaliseWebSocketUrl(rawValue || defaultPath);
                    const token = window[TOKEN_STATE_KEY];
                    if (token && !/[?&]token=/.test(target)) {
                      const separator = target.includes("?") ? "&" : "?";
                      target = `${target}${separator}token=${encodeURIComponent(token)}`;
                    }
                    appendLog(`Connecting to ${target}`);
                    try {
                      socket = new WebSocket(target);
                    } catch (err) {
                      appendLog(`Failed to create WebSocket: ${err}`);
                      socket = null;
                      return;
                    }

                    socket.onopen = () => {
                      appendLog("Connection opened");
                      updateButtons(true);
                    };
                    socket.onclose = (event) => {
                      appendLog(`Connection closed (code=${event.code}, reason=${event.reason || ""})`);
                      socket = null;
                      updateButtons(false);
                    };
                    socket.onerror = (event) => {
                      const description = event && event.message ? event.message : "unexpected error";
                      appendLog(`Error: ${description}`);
                    };
                    socket.onmessage = (event) => {
                      appendLog(`Message: ${event.data}`);
                    };
                  });

                  disconnectBtn?.addEventListener("click", () => {
                    if (!socket) {
                      appendLog("No active connection");
                      return;
                    }
                    socket.close(1000, "closed via docs panel");
                  });

                  clearBtn?.addEventListener("click", () => {
                    if (logArea) {
                      logArea.textContent = "";
                    }
                  });

                  sendBtn?.addEventListener("click", () => {
                    if (!socket) {
                      appendLog("Cannot send message without a connection");
                      return;
                    }
                    const payload = payloadInput ? payloadInput.value.trim() : "";
                    if (!payload) {
                      appendLog("Enter a message payload first");
                      return;
                    }
                    socket.send(payload);
                    appendLog(`Sent: ${payload}`);
                  });
                },
                15000
              );
            }

            function init() {
              wrapFetch();
              storeToken(loadToken());
              setupAuthTools();
              setupWebSocketPanel();
            }

            if (document.readyState === "loading") {
              document.addEventListener("DOMContentLoaded", init);
            } else {
              init();
            }
          })();
        </script>
        """
    )

    enhanced_content = content.replace("</body>", f"{enhancement}</body>")

    async def swagger_handler() -> HTMLResponse:
        headers = dict(swagger_response.headers)
        headers.pop("content-length", None)
        return HTMLResponse(
            content=enhanced_content,
            status_code=swagger_response.status_code,
            headers=headers,
            media_type=swagger_response.media_type,
        )

    app.add_api_route(
        docs_url,
        swagger_handler,
        methods=["GET"],
        include_in_schema=False,
        name="swagger_docs",
    )


def configure_redoc_docs(
    app: FastAPI,
    *,
    docs_url: str | None,
    openapi_url: str,
    title: str | None = None,
    redoc_js_url: str = DEFAULT_REDOC_JS_URL,
) -> None:
    """Retained for services that still rely on the Redocly renderer."""

    if not docs_url:
        return

    page_title = f"{title} API documentation" if title else "API documentation"

    async def redoc_handler() -> HTMLResponse:
        return get_redoc_html(
            openapi_url=openapi_url,
            title=page_title,
            redoc_js_url=redoc_js_url,
        )

    app.add_api_route(
        docs_url,
        redoc_handler,
        methods=["GET"],
        include_in_schema=False,
        name="redoc_docs",
    )
