# AI Web to API - API 调用文档

本文档详细说明如何调用 AI Web to API 后端接口，包括文本对话、发送图片/文件以及会话管理。

## 1. 基础信息

- **API 地址**: `http://localhost:8000` (默认)
- **请求方式**: HTTP POST
- **接口路径**: `/chat`
- **Content-Type**: `application/json`

## 2. 接口定义

### 2.1 发送聊天请求

**Endpoint**: `/chat`

**Request Body (JSON)**:

| 字段名 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `messages` | List[Object] | 是 | 消息列表，通常只需要包含最新的一条消息即可（因为网页端会自动保持上下文） |
| `model` | String | 否 | 模型名称，默认为 "gpt-4" (目前仅作透传，具体取决于网页端选择的模型) |
| `stream` | Boolean | 否 | 是否流式返回 (默认为 False)。单 AI provider 请求始终返回普通 JSON；多 AI provider 请求在 stream=True 时返回 `application/x-ndjson` 格式的流式数据。 |
| `is_new_session` | Boolean | 否 | 是否开启新会话 (默认为 True)。如果为 True，插件会尝试点击网页上的 "New Chat" 按钮，开启一个新的对话上下文。 |

**Message Object**:

| 字段名 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `role` | String | 是 | 角色，通常为 "user" |
| `content` | String | 是 | 文本内容 |
| `image_data` | String | 否 | Base64 编码的图片数据 (Data URI 格式，例如 `data:image/png;base64,...`)，兼容旧版 |
| `image_url` | String | 否 | 图片 URL (备用字段，兼容旧版) |
| `attachments` | List[Object] | 否 | 通用附件列表（推荐） |

**Attachment Object**:

| 字段名 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `name` | String | 否 | 文件名 |
| `filename` | String | 否 | 文件名（与 name 等价） |
| `mime_type` | String | 否 | MIME 类型 |
| `data` | String | 否 | Data URI 格式数据 |
| `url` | String | 否 | 文件 URL（插件侧会拉取） |

**Response (JSON)**:

| 字段名 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | String | 请求 ID |
| `content` | String | AI 返回的文本内容 |
| `status` | String | 状态，成功为 "success" |

**Response (Stream)**:

当 `stream=True` 且请求包含多个 AI provider 时，接口返回 Content-Type 为 `application/x-ndjson` 的流式数据。单 AI provider 请求即使 `stream=True`，也返回上方普通 JSON 响应格式。
每一行是一个独立的 JSON 对象。

| 字段名 | 类型 | 说明 |
| :--- | :--- | :--- |
| `content` | String | 增量文本内容 (Delta) |
| `id` | String | 请求 ID。最终完成帧包含该字段 |
| `status` | String | 状态。最终完成帧成功为 "success" 或 "success_cached" |
| `done` | Boolean | 是否为最终完成帧 |
| `final` | Boolean | 是否为最终完整结果帧 |
| `error` | String | 如果发生错误，会返回包含 error 字段的 JSON |
| `error_code` | String | 错误码。限频/暂停使用时为 `AI_PROVIDER_RATE_LIMITED` |
| `retry_after` | Number | 建议等待秒数。限频/暂停使用时返回 |
| `recommended_wait_seconds` | Number | 推荐等待秒数。限频/暂停使用时返回，语义与 `retry_after` 一致 |

示例数据流:
```json
{"content": "你好"}
{"content": "，"}
{"content": "我是"}
{"content": "AI"}
{"id": "...", "content": "你好，我是AI", "status": "success", "done": true, "final": true}
```

### 2.2 服务健康检查

**Endpoint**: `/healthz`

**Request Method**: `GET`

**Response (JSON)**:

```json
{
  "status": "ok"
}
```

### 2.3 错误处理

调用方必须区分普通失败和 AI 网页端的可恢复限频错误。ChatGPT 超出使用频率或页面提示暂停使用时，后端会进入冷却期，避免继续向 ChatGPT 页面发送请求。

#### ChatGPT 使用频率限制

**HTTP Status**: `429 Too Many Requests`

**Headers**:

| Header | 说明 |
| :--- | :--- |
| `Retry-After` | 建议等待秒数，客户端在该时间前不应再次调用同一 provider |

**Response (JSON)**:

```json
{
  "detail": "ChatGPT usage limit reached. Please wait before sending another request.",
  "error_code": "AI_PROVIDER_RATE_LIMITED",
  "provider": "chatgpt",
  "retry_after": 900,
  "recommended_wait_seconds": 900,
  "retry_at": "2026-06-30T06:45:00Z"
}
```

客户端处理要求：

1. 收到 `429` 且 `error_code=AI_PROVIDER_RATE_LIMITED` 时，不要立即重试。
2. 按 `Retry-After`、`retry_after` 或 `recommended_wait_seconds` 设置冷却时间；冷却结束前应直接向用户显示“ChatGPT 使用频率已达上限，请稍后再试”。
3. 如果客户端有任务队列，应暂停同一 provider 的后续任务，避免反复触发网页端限制。
4. 冷却后可以重试一次；如果再次收到同样错误，继续按新的 `retry_after` 延长等待。

等待时间由后端推荐，从 15 分钟起步并按同一 provider 的连续限频次数指数增长：

| 连续限频次数 | 推荐等待时间 |
| :--- | :--- |
| 第 1 次 | 900 秒（15 分钟） |
| 第 2 次 | 1800 秒（30 分钟） |
| 第 3 次 | 3600 秒（60 分钟） |
| 后续 | 继续翻倍，最高 86400 秒（24 小时） |

只要该 provider 成功返回一次正常结果，后端会重置该 provider 的退避计数，下一次限频重新从 15 分钟开始。

流式请求如果已经开始返回 NDJSON，错误会以数据帧返回：

```json
{"provider":"chatgpt","error":"ChatGPT usage limit reached. Please wait before sending another request.","error_code":"AI_PROVIDER_RATE_LIMITED","retry_after":900,"recommended_wait_seconds":900,"done":true}
```

流式客户端同样必须停止消费/调度后续同 provider 请求，并按 `recommended_wait_seconds` 或 `retry_after` 退避。

#### AI 网页端无有效响应 / 服务暂停

当浏览器插件报告 `No valid response found for provider=...` 时，后端会将该 provider 标记为暂时不可用，返回 **503 Service Unavailable**。客户端应等待响应中的 `Retry-After`（当前为 30 秒）后再试：

```json
{
  "detail": "chatgpt is temporarily unavailable. Please wait before retrying.",
  "error_code": "AI_PROVIDER_TEMPORARILY_UNAVAILABLE",
  "provider": "chatgpt",
  "retry_after": 30,
  "recommended_wait_seconds": 30
}
```

如果同一 provider 连续 3 次仍无有效响应，后端会暂停它并返回：

```json
{
  "detail": "chatgpt service is suspended. Do not retry until the backend has been restarted.",
  "error_code": "AI_PROVIDER_SUSPENDED",
  "provider": "chatgpt",
  "retryable": false
}
```

收到 `AI_PROVIDER_SUSPENDED` 后，客户端不得再调度该 provider。该状态仅保存在后端内存中：后端重启会自动清除；任一正常 AI 响应也会清除暂时不可用计数。

## 3. 会话管理 (Session)

本系统通过浏览器插件控制网页端（如 ChatGPT）来实现 API 功能。

- **创建 Session**: 实际上是指在浏览器中打开目标 AI 网页（如 chatgpt.com），并确保插件已连接到后端。
- **保持 Session**: 网页端本身会保持会话上下文。API 调用时，插件会将最新的消息输入到当前的网页对话框中。因此，你不需要在 API 请求中携带完整的历史记录，只需要发送**最新的一条消息**，网页端会自动将其视为当前会话的延续。
- **开启新会话**: 可以通过在 API 请求中设置 `is_new_session: true` 来自动开启新会话。插件会尝试点击网页上的 "New Chat" 按钮。

## 4. Python 调用示例

以下是一个完整的 Python 示例，包含：
1. 发送普通文本消息
2. 发送带文件的消息（图片/语音/JSON 等）
3. 模拟连续对话

首先安装依赖:
```bash
pip install requests
```

### 4.1 完整 Demo 代码

```python
import requests
import base64
import json
import os
import mimetypes

# API 地址
API_URL = "http://localhost:8000/chat"

def file_to_data_uri(file_path):
    if not file_path or not os.path.exists(file_path):
        return None, None
    mime_type, _ = mimetypes.guess_type(file_path)
    if not mime_type:
        mime_type = "application/octet-stream"
    with open(file_path, "rb") as f:
        encoded = base64.b64encode(f.read()).decode("utf-8")
    return f"data:{mime_type};base64,{encoded}", mime_type

def send_chat(text, file_path=None):
    """
    发送聊天请求
    :param text: 文本提示词
    :param image_path: 图片路径 (可选)
    :return: AI 的回复
    """
    message = {
        "role": "user",
        "content": text
    }

    if file_path:
        data_uri, mime_type = file_to_data_uri(file_path)
        if data_uri:
            message["attachments"] = [{
                "name": os.path.basename(file_path),
                "mime_type": mime_type,
                "data": data_uri
            }]
            print(f"[INFO] 已加载文件: {file_path}")
        else:
            print(f"[WARN] 文件不存在: {file_path}")

    payload = {
        "messages": [message],
        "model": "gpt-4"
    }

    try:
        print(f"正在发送请求: {text[:20]}...")
        response = requests.post(API_URL, json=payload, timeout=120) # 设置较长超时以等待网页生成
        if response.status_code == 429:
            error_body = response.json()
            if error_body.get("error_code") == "AI_PROVIDER_RATE_LIMITED":
                retry_after = int(
                    error_body.get("recommended_wait_seconds")
                    or error_body.get("retry_after")
                    or response.headers.get("Retry-After", "900")
                )
                print(f"ChatGPT 使用频率已达上限，请 {retry_after} 秒后再试。")
                return None
        response.raise_for_status()
        
        result = response.json()
        content = result.get("content", "")
        print("-" * 30)
        print(f"AI 回复:\n{content}")
        print("-" * 30)
        return content

    except requests.exceptions.RequestException as e:
        print(f"请求失败: {e}")
        return None

if __name__ == "__main__":
    # 1. 简单的文本对话 (Session 1)
    print(">>> 测试文本对话")
    send_chat("你好，请做一个简单的自我介绍。")

    # 2. 连续对话 (Session 1 继续)
    # 因为是控制同一个网页 Tab，所以直接发送下一句即可，上下文由网页保持
    print("\n>>> 测试连续对话")
    send_chat("刚才我问了什么？")

    # 3. 发送文件 (图片/语音/JSON 等)
    print("\n>>> 测试文件分析")
    if os.path.exists("test_image.png"):
        send_chat("这张图片里有什么？请详细描述。", "test_image.png")
    elif os.path.exists("sample.json"):
        send_chat("请阅读这个 JSON 文件并总结主要字段。", "sample.json")
    else:
        print("未找到测试文件，跳过文件测试。")
```

### 4.2 流式调用示例

```python
import requests
import json
import base64
import mimetypes
import os

API_URL = "http://localhost:8000/chat"

def file_to_data_uri(file_path):
    if not file_path or not os.path.exists(file_path):
        return None, None
    mime_type, _ = mimetypes.guess_type(file_path)
    if not mime_type:
        mime_type = "application/octet-stream"
    with open(file_path, "rb") as f:
        encoded = base64.b64encode(f.read()).decode("utf-8")
    return f"data:{mime_type};base64,{encoded}", mime_type

def chat_stream(text, file_path=None):
    attachments = []
    if file_path:
        data_uri, mime_type = file_to_data_uri(file_path)
        if data_uri:
            attachments.append({
                "name": os.path.basename(file_path),
                "mime_type": mime_type,
                "data": data_uri
            })
    payload = {
        "messages": [{"role": "user", "content": text, "attachments": attachments}],
        "stream": True,
        "is_new_session": True
    }
    
    print(f"正在发送请求 (流式): {text}...")
    try:
        with requests.post(API_URL, json=payload, stream=True) as response:
            response.raise_for_status()
            
            print("-" * 30)
            print("AI 回复:")
            for line in response.iter_lines():
                if line:
                    try:
                        data = json.loads(line)
                        if "content" in data:
                            print(data["content"], end="", flush=True)
                        elif "error" in data:
                            print(f"\n[ERROR] {data['error']}")
                    except json.JSONDecodeError:
                        pass
            print("\n" + "-" * 30)
            
    except Exception as e:
        print(f"请求失败: {e}")

if __name__ == "__main__":
    chat_stream("请根据文件内容进行总结", "sample.json")
```

## 5. 注意事项

1. **超时设置**: 网页生成回答可能需要较长时间，建议将 API 调用的超时时间设置长一些（如 60-120秒）。
2. **浏览器状态**: 确保浏览器已打开目标网页，且插件图标显示为"已连接"状态。
3. **输入框焦点**: 插件会尝试自动定位输入框，但如果网页结构更新可能会失效。
4. **图片上传**: 图片上传依赖于网页的文件上传控件，不同网页的实现可能不同。
