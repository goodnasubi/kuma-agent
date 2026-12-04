"""LLM ストリーミング（chat_stream）の検証。

各プロバイダの SSE フィクスチャ（疑似ストリーム）を MockTransport
で流し、テキスト差分が複数回に分かれて on_text へ届くことと、
最終 Message（全文・tool_calls・usage）が非ストリーミング時と
一致することを確認する。
"""
import json

import httpx

from kuma_agent.llm import (
    AnthropicClient,
    GeminiClient,
    Message,
    MetaModelClient,
    stream_chat,
)


def _sse_response(chunks: list[dict], done: bool = True) -> httpx.Response:
    lines = []
    for chunk in chunks:
        lines.append("data: " + json.dumps(chunk, ensure_ascii=False))
    if done:
        lines.append("data: [DONE]")
    body = "\n\n".join(lines) + "\n\n"
    return httpx.Response(200, content=body.encode("utf-8"),
                          headers={"content-type": "text/event-stream"})


def _events_response(events: list[tuple[str, dict]]) -> httpx.Response:
    """Anthropic 形式（event: 行つき）の SSE フィクスチャ。"""
    lines = []
    for name, data in events:
        lines.append(f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}")
    body = "\n\n".join(lines) + "\n\n"
    return httpx.Response(200, content=body.encode("utf-8"),
                          headers={"content-type": "text/event-stream"})


# ---------------------------------------------------------------- muse

def test_muse_stream_text_deltas_and_usage():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return _sse_response([
            {"choices": [{"delta": {"role": "assistant", "content": "や"}}]},
            {"choices": [{"delta": {"content": "あ"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                       "total_tokens": 12}},
        ])

    client = MetaModelClient("test-key", transport=httpx.MockTransport(handler))
    deltas: list[str] = []
    reply = client.chat_stream("sys", [Message("user", "こんにちは")], [],
                               deltas.append)
    assert deltas == ["や", "あ"]  # 差分が複数回に分かれて届く
    assert reply.content == "やあ"
    assert reply.tool_calls == []
    assert reply.usage is not None
    assert reply.usage.input_tokens == 10
    assert reply.usage.output_tokens == 2
    assert reply.usage.total_tokens == 12
    assert seen["stream"] is True
    assert seen["stream_options"] == {"include_usage": True}


def test_muse_stream_tool_call_assembly():
    def handler(request: httpx.Request) -> httpx.Response:
        return _sse_response([
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "call_1", "type": "function",
                 "function": {"name": "now", "arguments": ""}}]}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": "{\"x\":"}}]}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": " 1}"}}]},
                "finish_reason": "tool_calls"}]},
        ])

    client = MetaModelClient("test-key", transport=httpx.MockTransport(handler))
    deltas: list[str] = []
    tools = [{"name": "now", "description": "時刻",
              "parameters": {"type": "object", "properties": {}}}]
    reply = client.chat_stream("sys", [Message("user", "今何時？")], tools,
                               deltas.append)
    # 道具呼び出しは差分に混ざらない（テキスト差分は届かない）
    assert deltas == []
    assert reply.tool_calls == [{"id": "call_1", "name": "now",
                                 "args": {"x": 1}}]


def test_muse_stream_matches_nonstream():
    body = {"choices": [{"message": {"role": "assistant", "content": "同じ",
                                     "tool_calls": []}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1,
                      "total_tokens": 4}}

    def plain(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    def streamed(request: httpx.Request) -> httpx.Response:
        return _sse_response([
            {"choices": [{"delta": {"content": "同"}}]},
            {"choices": [{"delta": {"content": "じ"}}],
             "usage": body["usage"]},
        ])

    messages = [Message("user", "hi")]
    a = MetaModelClient("k", transport=httpx.MockTransport(plain)).chat(
        "sys", messages, [])
    b = MetaModelClient("k", transport=httpx.MockTransport(streamed)
                        ).chat_stream("sys", messages, [], lambda d: None)
    assert (a.content, a.tool_calls, a.usage) == (b.content, b.tool_calls, b.usage)


# ---------------------------------------------------------------- claude

def test_claude_stream_text_deltas_and_usage():
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["stream"] is True
        return _events_response([
            ("message_start", {"type": "message_start", "message": {
                "usage": {"input_tokens": 20, "output_tokens": 1}}}),
            ("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "text",
                                                       "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta",
                                               "text": "こん"}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta",
                                               "text": "にちは"}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta",
                               "delta": {"stop_reason": "end_turn"},
                               "usage": {"output_tokens": 5}}),
            ("message_stop", {"type": "message_stop"}),
        ])

    client = AnthropicClient("test-key", transport=httpx.MockTransport(handler))
    deltas: list[str] = []
    reply = client.chat_stream("sys", [Message("user", "hi")], [],
                               deltas.append)
    assert deltas == ["こん", "にちは"]
    assert reply.content == "こんにちは"
    assert reply.tool_calls == []
    assert reply.usage is not None
    assert reply.usage.input_tokens == 20
    assert reply.usage.output_tokens == 5
    assert reply.usage.total_tokens == 25


def test_claude_stream_tool_use_assembly():
    def handler(request: httpx.Request) -> httpx.Response:
        return _events_response([
            ("message_start", {"type": "message_start", "message": {
                "usage": {"input_tokens": 9, "output_tokens": 1}}}),
            ("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {
                                         "type": "tool_use", "id": "toolu_1",
                                         "name": "now", "input": {}}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "input_json_delta",
                                               "partial_json": "{\"x\":"}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "input_json_delta",
                                               "partial_json": " 2}"}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta",
                               "delta": {"stop_reason": "tool_use"},
                               "usage": {"output_tokens": 7}}),
            ("message_stop", {"type": "message_stop"}),
        ])

    client = AnthropicClient("test-key", transport=httpx.MockTransport(handler))
    deltas: list[str] = []
    tools = [{"name": "now", "description": "時刻",
              "parameters": {"type": "object", "properties": {}}}]
    reply = client.chat_stream("sys", [Message("user", "今何時？")], tools,
                               deltas.append)
    assert deltas == []
    assert reply.tool_calls == [{"id": "toolu_1", "name": "now",
                                 "args": {"x": 2}}]


# ---------------------------------------------------------------- gemini

def test_gemini_stream_text_deltas_and_usage():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return _sse_response([
            {"candidates": [{"content": {"parts": [{"text": "や"}]}}]},
            {"candidates": [{"content": {"parts": [{"text": "あ"}]}}],
             "usageMetadata": {"promptTokenCount": 7,
                               "candidatesTokenCount": 2,
                               "totalTokenCount": 9}},
        ], done=False)

    client = GeminiClient("test-key", transport=httpx.MockTransport(handler))
    deltas: list[str] = []
    reply = client.chat_stream("sys", [Message("user", "こんにちは")], [],
                               deltas.append)
    assert deltas == ["や", "あ"]
    assert reply.content == "やあ"
    assert reply.tool_calls == []
    assert reply.usage is not None
    assert reply.usage.total_tokens == 9
    assert "streamGenerateContent" in seen["url"]
    assert "alt=sse" in seen["url"]


def test_gemini_stream_function_call():
    def handler(request: httpx.Request) -> httpx.Response:
        return _sse_response([
            {"candidates": [{"content": {"parts": [
                {"functionCall": {"name": "now", "args": {"x": 1}}}]}}]},
        ], done=False)

    client = GeminiClient("test-key", transport=httpx.MockTransport(handler))
    deltas: list[str] = []
    tools = [{"name": "now", "description": "時刻",
              "parameters": {"type": "object", "properties": {}}}]
    reply = client.chat_stream("sys", [Message("user", "今何時？")], tools,
                               deltas.append)
    assert deltas == []
    assert reply.tool_calls == [{"id": "gemini-0", "name": "now",
                                 "args": {"x": 1}}]


def test_gemini_stream_tool_id_uses_part_index():
    # テキスト part の後に来る functionCall の id は、非ストリーミング
    # 時と同じく part の通し番号（gemini-1）になる
    def handler(request: httpx.Request) -> httpx.Response:
        return _sse_response([
            {"candidates": [{"content": {"parts": [
                {"text": "調べます"},
                {"functionCall": {"name": "now", "args": {}}}]}}]},
        ], done=False)

    client = GeminiClient("test-key", transport=httpx.MockTransport(handler))
    reply = client.chat_stream("sys", [Message("user", "今何時？")], [],
                               lambda d: None)
    assert reply.tool_calls == [{"id": "gemini-1", "name": "now", "args": {}}]


# ---------------------------------------------------------------- fallback

class _PlainModel:
    """chat_stream を持たないスタブ（CLI 系・テスト用と同じ立場）。"""

    def chat(self, system_prompt, messages, tools):
        return Message("assistant", "全文です")


def test_stream_chat_fallback_calls_on_text_once():
    deltas: list[str] = []
    reply = stream_chat(_PlainModel(), "sys", [Message("user", "hi")], [],
                        deltas.append)
    assert reply.content == "全文です"
    assert deltas == ["全文です"]
