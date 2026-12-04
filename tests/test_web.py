import json
import threading
import urllib.request
from pathlib import Path

import pytest

from kuma_agent.config import Config
from kuma_agent.llm import Message
from kuma_agent.session import Session
from kuma_agent.web import COCOA, CREAM, HONEY, build_server, render_page


class _EchoModel:
    """受け取った発話をそのまま返す偽モデル。"""

    def chat(self, system_prompt, messages, tools):
        return Message("assistant", f"返答: {messages[-1].content}")


@pytest.fixture()
def server(tmp_path: Path):
    session = Session(Config(data_dir=tmp_path), _EchoModel())
    httpd = build_server(session, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _get(url: str) -> tuple[int, str]:
    with urllib.request.urlopen(url, timeout=10) as resp:
        return resp.status, resp.read().decode("utf-8")


def _post_json(url: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_index_serves_chat_page_with_brand_colors(server: str):
    status, body = _get(server + "/")
    assert status == 200
    assert HONEY in body and COCOA in body and CREAM in body
    assert "クマ" in body


def test_render_page_contains_avatar_and_provider():
    page = render_page("gemini", avatar_svg="<svg>avatar</svg>")
    assert "<svg>avatar</svg>" in page
    assert "gemini" in page


def test_render_page_has_theme_switcher():
    page = render_page("muse")
    assert 'id="themeBtn"' in page  # アイコンのボタンで切り替える
    assert 'id="themeSelect"' not in page  # 文字の選択欄は使わない
    assert 'data-theme="dark"' in page  # 夜テーマの配色定義
    assert 'data-theme="pixel"' in page  # 8ビットテーマの配色定義
    assert '"pixel"' in page  # 巡回するテーマに8ビットが入っている
    assert "kuma-theme" in page  # 選択を覚える保存キー


def test_render_page_has_status_panel():
    page = render_page("muse")
    assert 'id="avatarBtn"' in page
    assert 'id="statusPanel"' in page
    assert "いまの状況" in page


def test_render_page_has_tab_bar():
    page = render_page("muse")
    assert 'id="tabBar"' in page
    for tab in ("chat", "feed", "ideas", "goals", "explore", "admin"):
        assert f'data-tab="{tab}"' in page
    # タブの文字は span に分けてあり、スマホ幅では隠してアイコンだけ出す
    assert 'class="tabLabel"' in page
    assert "#tabBar button .tabLabel { display: none; }" in page
    assert 'id="feedPanel"' in page
    assert 'id="ideasPanel"' in page
    assert 'id="goalsPanel"' in page
    assert 'id="adminMenu"' in page


def test_render_page_uses_icon_buttons():
    page = render_page("muse")
    # 文字のボタンではなくアイコンのボタンにする（意味は title で伝える）
    assert '<button id="send" type="submit" class="iconBtn go"' in page
    assert '<button id="tenantAdminBtn" type="button" class="iconBtn"' in page
    assert '>送信</button>' not in page
    assert '>テナント管理</button>' not in page
    # スマホではタブバーを下部に固定し、角は控えめにする
    assert "@media (max-width: 720px)" in page
    assert "position: fixed; left: 0; right: 0; bottom: 0" in page
    assert "border-radius: 999px" not in page


def test_status_endpoint_includes_task_counts(server: str):
    status, body = _get(server + "/api/status")
    assert status == 200
    data = json.loads(body)
    assert data["tasks"] == {"total": 0, "open": 0}


def test_chat_endpoint_replies_with_fake_model(server: str):
    status, data = _post_json(server + "/api/chat", {"message": "こんにちは"})
    assert status == 200
    # 応答に加えて、リアクションの宛先（記録での位置）も返る
    assert data == {"reply": "返答: こんにちは", "user_rid": 0, "rid": 1}


class _StreamEchoModel:
    """chat_stream で差分を複数回に分けて返す偽モデル。"""

    def chat(self, system_prompt, messages, tools):
        return Message("assistant", f"返答: {messages[-1].content}")

    def chat_stream(self, system_prompt, messages, tools, on_text):
        text = f"返答: {messages[-1].content}"
        mid = max(1, len(text) // 2)
        on_text(text[:mid])
        on_text(text[mid:])
        return Message("assistant", text)


@pytest.fixture()
def stream_server(tmp_path: Path):
    session = Session(Config(data_dir=tmp_path), _StreamEchoModel())
    httpd = build_server(session, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _post_raw(url: str, payload: dict) -> tuple[int, str, str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, resp.headers.get_content_type(), \
            resp.read().decode("utf-8")


def test_chat_stream_endpoint_sends_tokens_before_done(stream_server: str):
    status, content_type, body = _post_raw(
        stream_server + "/api/chat/stream", {"message": "こんにちは"})
    assert status == 200
    assert content_type == "text/event-stream"
    # 差分イベントが完了イベントより前に届く（画面は完了イベントを
    # 待たずに表示を始められる）
    token_at = body.index("event: token")
    done_at = body.index("event: done")
    assert token_at < done_at
    events = [block for block in body.split("\n\n") if block.strip()]
    tokens = [json.loads(b.split("data: ", 1)[1])["text"]
              for b in events if b.startswith("event: token")]
    assert len(tokens) >= 2
    assert "".join(tokens) == "返答: こんにちは"
    done = json.loads(events[-1].split("data: ", 1)[1])
    # 完了イベントは従来経路と同じ payload（rid・user_rid つき）
    assert done["reply"] == "返答: こんにちは"
    assert done["user_rid"] == 0
    assert done["rid"] == 1
    # 計測（段0）も完了イベントに載る
    assert done["timing"]["first_token_ms"] is not None
    assert done["timing"]["total_ms"] >= done["timing"]["first_token_ms"]


class _FailingModel:
    def chat(self, system_prompt, messages, tools):
        raise RuntimeError("モデルが落ちた")


@pytest.fixture()
def failing_server(tmp_path: Path):
    session = Session(Config(data_dir=tmp_path), _FailingModel())
    httpd = build_server(session, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_chat_stream_endpoint_sends_error_event(failing_server: str):
    # 生成の失敗は error イベントで届き、done は来ない（画面は
    # 生成が始まった後の失敗として扱い、同じ発話を送り直さない）
    status, content_type, body = _post_raw(
        failing_server + "/api/chat/stream", {"message": "やあ"})
    assert status == 200
    assert content_type == "text/event-stream"
    assert "event: error" in body
    assert "応答の生成に失敗しました" in body
    assert "event: done" not in body


def test_chat_stream_endpoint_fallback_model_still_streams(server: str):
    # chat_stream を持たない頭脳でも、全文が token として流れ、
    # done で確定する（従来動作と同等の結果になる）
    status, content_type, body = _post_raw(
        server + "/api/chat/stream", {"message": "やあ"})
    assert status == 200
    assert content_type == "text/event-stream"
    assert "event: token" in body
    done = json.loads(body.split("\n\n")[-2].split("data: ", 1)[1])
    assert done["reply"] == "返答: やあ"


def test_history_endpoint_returns_conversation(server: str):
    _post_json(server + "/api/chat", {"message": "やあ"})
    status, body = _get(server + "/api/history")
    assert status == 200
    messages = json.loads(body)["messages"]
    assert {"role": "user", "content": "やあ", "rid": 0} in messages
    assert {"role": "assistant", "content": "返答: やあ", "rid": 1} in messages


def test_render_page_streaming_js_escapes_newlines():
    # ページの JS で改行リテラル（\n）が、Python テンプレートの
    # エスケープ漏れで実改行に化けていないこと（化けると script
    # 全体が構文エラーになり、画面の送信が動かなくなる）
    page = render_page("muse")
    assert "raw.split('\\n')" in page
    assert "buf.indexOf('\\n\\n')" in page
    assert "/api/chat/stream" in page


def test_page_supports_drag_and_drop():
    from kuma_agent.web import render_page

    page = render_page("muse")
    assert "dragover" in page and "drop" in page
    assert "dataTransfer" in page and "dropHint" in page
