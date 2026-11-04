"""Host-side inference bridge for installed Codex/Claude CLIs (no trading tools).

Run on the machine where the chosen CLI is installed and signed in. The HTTP
contract is OpenAI chat-completions; the shared secret must be provided via env.
Claude flags: https://code.claude.com/docs/en/cli-reference
Codex flags are checked against `codex exec --help` / `codex features list`.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import shutil
import signal
import tempfile
from typing import Literal

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

MAX_OUTPUT = 2 * 1024 * 1024
CODEX_INFERENCE_DISABLED_FEATURES = (
    'shell_tool', 'unified_exec', 'apps', 'plugins', 'hooks',
    'browser_use', 'browser_use_external', 'browser_use_full_cdp_access',
    'computer_use', 'in_app_browser', 'image_generation', 'view_image',
    'multi_agent', 'multi_agent_v2',
)


class AgentFailure(RuntimeError):
    pass


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    role: Literal['system', 'user', 'assistant']
    content: str = Field(max_length=256_000)


class AgentChat(BaseModel):
    model_config = ConfigDict(extra='forbid')
    model: Literal['codex', 'claude']
    messages: list[ChatMessage] = Field(min_length=1, max_length=32)
    stream: Literal[False] = False


def agent_command(agent: str) -> list[str]:
    if agent not in {'codex', 'claude'}:
        raise AgentFailure('LOCAL_AGENT_UNSUPPORTED')
    executable = shutil.which(agent)
    if not executable:
        raise AgentFailure(f'LOCAL_AGENT_NOT_INSTALLED: {agent}')
    if agent == 'codex':
        return [executable, 'exec', '--ignore-user-config', '--ignore-rules',
                '--ephemeral', '--skip-git-repo-check', '--sandbox', 'read-only',
                # Isolating MCP/tools must not discard the host's network
                # route. --ignore-user-config also drops this CLI preference.
                '--enable', 'respect_system_proxy',
                '-c', 'web_search="disabled"',
                *(argument for feature in CODEX_INFERENCE_DISABLED_FEATURES
                  for argument in ('--disable', feature)), '--json', '-']
    if agent == 'claude':
        return [executable, '--print', '--output-format', 'json', '--tools', '',
                '--strict-mcp-config', '--setting-sources', '',
                '--disable-slash-commands', '--no-session-persistence']
    raise AgentFailure('LOCAL_AGENT_UNSUPPORTED')


def agent_text(agent: str, stdout: bytes) -> str:
    try:
        if agent == 'claude':
            value = json.loads(stdout)
            if value.get('is_error'):
                raise AgentFailure('LOCAL_AGENT_REQUEST_FAILED: claude')
            result = value.get('result')
        else:
            result = None
            for line in stdout.splitlines():
                event = json.loads(line)
                if event.get('type') in {'error', 'turn.failed'}:
                    raise AgentFailure('LOCAL_AGENT_REQUEST_FAILED: codex')
                item = event.get('item', {})
                if event.get('type') == 'item.completed' and item.get('type') == 'agent_message':
                    result = item.get('text')
        if not isinstance(result, str) or not result.strip():
            raise AgentFailure('LOCAL_AGENT_EMPTY_RESPONSE')
        return result
    except (ValueError, TypeError, AttributeError) as exc:
        raise AgentFailure('LOCAL_AGENT_INVALID_RESPONSE') from exc


async def _bounded(stream):
    chunks, size = [], 0
    while chunk := await stream.read(65536):
        size += len(chunk)
        if size > MAX_OUTPUT:
            raise AgentFailure('LOCAL_AGENT_OUTPUT_TOO_LARGE')
        chunks.append(chunk)
    return b''.join(chunks)


async def run_agent(agent: str, messages: list[ChatMessage], timeout: float = 120) -> str:
    command = agent_command(agent)
    prompt = ('Respond only to the supplied messages. Return the requested JSON object. '
              'Do not use tools, inspect files, or take actions.\n' +
              json.dumps([message.model_dump() for message in messages], ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix='ati-agent-inference-') as directory:
        process = await asyncio.create_subprocess_exec(*command, cwd=directory,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=True)
        async def exchange():
            process.stdin.write(prompt.encode())
            await process.stdin.drain()
            process.stdin.close()
            stdout, _ = await asyncio.gather(_bounded(process.stdout), _bounded(process.stderr))
            await process.wait()
            if process.returncode:
                # CLI stderr can include credentials or supplied evidence; never
                # forward it through the provider API or service logs.
                raise AgentFailure(f'LOCAL_AGENT_EXIT_FAILED: {agent} (exit {process.returncode})')
            return agent_text(agent, stdout)
        try:
            return await asyncio.wait_for(exchange(), timeout)
        except asyncio.TimeoutError as exc:
            raise AgentFailure(f'LOCAL_AGENT_TIMEOUT: {agent}') from exc
        finally:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.wait()


def create_app(*, secret: str | None = None, runner=run_agent) -> FastAPI:
    token = secret if secret is not None else os.environ.get('ATI_LOCAL_AGENT_BRIDGE_TOKEN', '')
    if len(token) < 24:
        raise RuntimeError('Set ATI_LOCAL_AGENT_BRIDGE_TOKEN to a secret of at least 24 characters')
    app = FastAPI(title='ATI Algotrading System · Local Agent bridge')
    slot = asyncio.Semaphore(1)

    @app.get('/healthz')
    async def health():
        return {'status': 'ok', 'agents': {agent: bool(shutil.which(agent)) for agent in ('codex', 'claude')}}

    @app.post('/v1/chat/completions')
    async def chat(payload: AgentChat, authorization: str = Header(default='')):
        if not hmac.compare_digest(authorization, 'Bearer ' + token):
            raise HTTPException(401, detail='LOCAL_AGENT_BRIDGE_UNAUTHORIZED')
        if sum(len(message.content) for message in payload.messages) > 256_000:
            raise HTTPException(413, detail='LOCAL_AGENT_INPUT_TOO_LARGE')
        async with slot:
            try:
                content = await runner(payload.model, payload.messages)
            except AgentFailure as exc:
                raise HTTPException(503, detail=str(exc)) from exc
        return {'model': payload.model, 'choices': [{'message': {'role': 'assistant', 'content': content}}]}
    return app


if __name__ == '__main__':
    import argparse
    import uvicorn
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=9010)
    args = parser.parse_args()
    uvicorn.run(create_app(), host=args.host, port=args.port, access_log=False)
