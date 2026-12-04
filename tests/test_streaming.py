"""Session の逐次表示（on_token）と計測の検証。

フェイクのストリーミングモデルで、最終周のテキスト差分だけが
on_token へ流れること、道具呼び出しを含む周のテキストは流れない
こと、「次のアクション」のマーカーが逐次表示・記録のどちらにも
漏れないこと、計測（last_turn_timing）が残ることを確認する。
"""
from kuma_agent.config import Config
from kuma_agent.llm import Message
from kuma_agent.session import Session, _NextActionGate


class _StreamModel:
    """1 周目は道具（前置き文つき）、2 周目は本文＋マーカーを返す。"""

    def __init__(self):
        self.rounds = 0

    def chat(self, system_prompt, messages, tools):
        raise AssertionError("chat ではなく chat_stream が呼ばれるはず")

    def chat_stream(self, system_prompt, messages, tools, on_text):
        self.rounds += 1
        if self.rounds == 1:
            on_text("調べますね")  # 道具の周の前置き文（流れてはいけない）
            return Message("assistant", "調べますね", tool_calls=[
                {"id": "c1", "name": "now", "args": {}}])
        for delta in ("今は ", "12時", "です\n[[next: ", "時計を確認する]]"):
            on_text(delta)
        return Message("assistant", "今は 12時です\n[[next: 時計を確認する]]")


def test_session_streams_only_final_round_without_marker(tmp_path):
    cfg = Config(data_dir=tmp_path)
    session = Session(cfg, _StreamModel())
    shown: list[str] = []
    session.on_token = shown.append
    out = session.say("今何時？")
    assert out == "今は 12時です"
    # 道具の周の前置き文は流れず、最終周の本文だけが差分で届く
    assert "".join(shown) == "今は 12時です\n"
    assert "調べますね" not in "".join(shown)
    assert "[[next:" not in "".join(shown)
    # 提案は従来どおり保存され、本文・記録には残らない
    proposals = session.memory.load_proposals()
    assert proposals
    assert list(proposals.values())[0]["text"] == "時計を確認する"
    # 計測: 最初の差分・最初の表示・全体が残る
    timing = session.last_turn_timing
    assert timing["first_token_ms"] is not None
    assert timing["first_display_ms"] is not None
    assert timing["first_display_ms"] <= timing["total_ms"]


class _PlainModel:
    """chat_stream を持たないスタブ（従来動作のフォールバック確認）。"""

    def chat(self, system_prompt, messages, tools):
        return Message("assistant", "全文の返事です")


def test_session_fallback_streams_full_text_once(tmp_path):
    cfg = Config(data_dir=tmp_path)
    session = Session(cfg, _PlainModel())
    shown: list[str] = []
    session.on_token = shown.append
    out = session.say("やあ")
    assert out == "全文の返事です"
    assert shown == ["全文の返事です"]
    assert session.last_turn_timing["first_token_ms"] is not None


def test_gate_holds_partial_marker_prefix():
    gate = _NextActionGate()
    assert gate.feed("本文[[") == "本文"
    assert gate.feed("ne") == ""
    assert gate.feed("xt: 提案]]") == ""
    assert gate.feed("続き") == ""  # マーカー開始以降はすべて保持


def test_gate_passes_brackets_that_are_not_marker():
    gate = _NextActionGate()
    assert gate.feed("配列は [0] と [[1]] です") == "配列は [0] と [[1]] です"


def test_gate_marker_at_start():
    gate = _NextActionGate()
    assert gate.feed("[[next: 提案]]") == ""
