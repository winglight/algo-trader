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
| `stream` | Boolean | 否 | 是否流式返回 (默认为 False)。如果为 True，将返回 `application/x-ndjson` 格式的流式数据。 |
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

当 `stream=True` 时，接口返回 Content-Type 为 `application/x-ndjson` 的流式数据。
每一行是一个独立的 JSON 对象。

| 字段名 | 类型 | 说明 |
| :--- | :--- | :--- |
| `content` | String | 增量文本内容 (Delta) |
| `error` | String | 如果发生错误，会返回包含 error 字段的 JSON |
| `type` | String | 控制事件类型，例如 `heartbeat` |
| `event` | String | 扩展事件类型，例如 `full_content_chunk` |
| `contentEncoding` | String | 完整内容分块编码方式；当前大对象场景使用 `gzip+base64` |
| `chunkIndex` | Integer | 完整内容分块序号，从 `0` 开始 |
| `chunkCount` | Integer | 完整内容总分块数 |
| `contentChunk` | String | 完整内容的压缩分块数据 |
| `replace` | Boolean | 为 `true` 时表示客户端应以解压后的完整内容覆盖已按 delta 拼接的内容 |

示例数据流:
```json
{"content": "你好"}
{"content": "，"}
{"content": "我是"}
{"content": "AI"}
```

大对象返回说明:

- 对于较大的最终结果，服务端会在正常 delta 事件之外，额外发送 `event=full_content_chunk` 的完整内容分块事件。
- 客户端需要按照 `chunkIndex` 顺序拼接 `contentChunk`，然后执行 `base64 decode -> gzip decompress -> utf-8 decode`，得到完整正文。
- 当事件中 `replace=true` 时，客户端应使用这份完整正文覆盖之前按 delta 拼接得到的结果，以保证最终内容完整一致。
- 心跳事件 `{"type":"heartbeat", ...}` 仅用于保活，应忽略。

### 2.2 服务健康检查

**Endpoint**: `/healthz`

**Request Method**: `GET`

**Response (JSON)**:

```json
{
  "status": "ok"
}
```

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
import base64
import gzip
import json
import mimetypes
import os
import requests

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


def decode_full_content_chunks(chunks):
    encoded = "".join(chunks[index] for index in sorted(chunks.keys()))
    compressed = base64.b64decode(encoded)
    return gzip.decompress(compressed).decode("utf-8")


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

    delta_parts = []
    full_content_chunks = {}
    full_content_chunk_count = None
    final_content = None

    print(f"正在发送请求 (流式): {text}...")
    try:
        with requests.post(API_URL, json=payload, stream=True, timeout=300) as response:
            response.raise_for_status()

            print("-" * 30)
            print("AI 回复:")
            for line in response.iter_lines():
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if data.get("type") == "heartbeat":
                    continue

                if "error" in data:
                    print(f"\n[ERROR] {data['error']}")
                    return None

                event_name = data.get("event")
                if event_name == "full_content_chunk":
                    if data.get("contentEncoding") != "gzip+base64":
                        raise RuntimeError(f"不支持的完整内容编码: {data.get('contentEncoding')}")
                    chunk_index = int(data.get("chunkIndex", 0))
                    full_content_chunk_count = int(data.get("chunkCount", 1))
                    full_content_chunks[chunk_index] = str(data.get("contentChunk") or "")
                    if len(full_content_chunks) == full_content_chunk_count:
                        final_content = decode_full_content_chunks(full_content_chunks)
                    continue

                delta = data.get("content")
                if isinstance(delta, str) and delta:
                    delta_parts.append(delta)
                    print(delta, end="", flush=True)

            if final_content is None:
                final_content = "".join(delta_parts)

            print("\n" + "-" * 30)
            return final_content

    except Exception as e:
        print(f"请求失败: {e}")
        return None


if __name__ == "__main__":
    result = chat_stream("请根据文件内容进行总结", "sample.json")
    if result:
        print("\n最终完整内容长度:", len(result))
```

## 5. 注意事项

1. **超时设置**: 网页生成回答可能需要较长时间，建议将 API 调用的超时时间设置长一些（如 60-120秒）。
2. **浏览器状态**: 确保浏览器已打开目标网页，且插件图标显示为"已连接"状态。
3. **输入框焦点**: 插件会尝试自动定位输入框，但如果网页结构更新可能会失效。
4. **图片上传**: 图片上传依赖于网页的文件上传控件，不同网页的实现可能不同。
