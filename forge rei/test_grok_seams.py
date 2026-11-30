"""Run with python3 test_grok_seams.py. Chat routing with fake I/O."""
import os
from unittest import mock

import agent_gateway as gw
import agents_history
import agents_hub
import dash_live
import daycare_llm
import grok_actions
import telegram_agent
import telegram_io


def test_gateway_modes():
    ctx = {"finished": mock.Mock(**{"wait.return_value": True})}
    answer = {"reply": "gateway answer"}

    def submit(req):
        req["ctx"] = ctx

    with mock.patch.dict(os.environ, {"FORGE_CHAT_GATEWAY": "1"}), \
            mock.patch.object(dash_live, "enabled", return_value=True), \
            mock.patch.object(gw, "_chat_req", wraps=gw._chat_req) as request, \
            mock.patch.object(gw, "submit", submit), \
            mock.patch.object(gw, "_chat_result", return_value=answer), \
            mock.patch.dict(agents_hub.LANE_OF, {"daycare_replies": "solomon"}):
        os.environ.pop("FORGE_DAYCARE_LLM", None)
        assert gw.chat_local("solomon", "hi", "dash") is answer
        for mode in ("shadow", "grok"):
            os.environ["FORGE_DAYCARE_LLM"] = mode
            request.reset_mock()
            assert gw.chat_local("solomon", "hi", "dash") is None
            assert gw.chat_local("daycare_replies", "hi", "dash") is None
            request.assert_not_called()
            assert gw.chat_local("marcus", "hi", "dash") is answer
    print("ok gateway: Claude default, Solomon and mapped lane bypass in shadow/grok, Marcus stays")


def test_telegram_turn(sender, grok_error=None):
    owner = sender == "123"
    env = {"FORGE_CHAT_GATEWAY": "1", "FORGE_DAYCARE_LLM": "grok", "FORGE_GATEWAY_OWNER_IDS": "123"}
    history = [{"role": "user", "text": "Earlier message"}]
    card = {"summary": "Owner tap"}
    with mock.patch.dict(os.environ, env), \
            mock.patch.object(gw, "submit", side_effect=AssertionError("gateway job started")) as submit, \
            mock.patch.object(telegram_io, "_CHAT_LOCKS", {}), \
            mock.patch.object(telegram_io, "_AGENT_SESS", {}), \
            mock.patch.object(telegram_io, "_api"), \
            mock.patch.object(telegram_io, "_send_to") as send, \
            mock.patch.object(telegram_io, "_send_cards") as send_cards, \
            mock.patch.object(agents_history, "recent_for_context", return_value=history), \
            mock.patch.object(agents_history, "record") as record, \
            mock.patch.object(agents_hub, "_director_system", return_value="Solomon system") as system, \
            mock.patch("grok_context.context_block", return_value=""), \
            mock.patch.object(grok_actions, "owner_chat", wraps=grok_actions.owner_chat) as seam, \
            mock.patch.object(daycare_llm, "_grok_ask", return_value="Grok answer", side_effect=grok_error) as ask, \
            mock.patch.object(daycare_llm, "_fallback") as fallback, \
            mock.patch.object(telegram_agent, "chat", return_value={"reply": "Claude answer", "cards": [card]}) as old:
        telegram_io._partner_turn("chat", "solomon", "hi", from_id=sender)

    submit.assert_not_called()
    if owner:
        seam.assert_called_once()
        system_fn, message, old_path, history_text = seam.call_args.args
        assert callable(system_fn) and callable(old_path)
        assert message == "hi" and history_text == "OPERATOR: Earlier message\n"
        system.assert_not_called()                  # owner chat runs on the short pack; the long prompt is only the fallback
        ask.assert_called_once()
    else:
        seam.assert_not_called()
        system.assert_not_called()
        ask.assert_not_called()

    if owner and grok_error is None:
        reply, cards = "Grok answer", []
        old.assert_not_called()
    else:
        reply, cards = "Claude answer", [card]
        old.assert_called_once_with("solomon", "hi", history, "chat")
    if grok_error is not None:
        fallback.assert_called_once_with("TimeoutError: slow", "owner")
    else:
        fallback.assert_not_called()
    send.assert_called_once_with("chat", f"<b>Solomon</b>\n{reply}", token=None)
    send_cards.assert_called_once_with("chat", cards, None)
    record.assert_called_once_with("solomon", "hi", reply, via="telegram")
    print(f"ok Telegram: {reply} for {'owner' if owner else 'teammate'}")


def test_history_taints():
    import grok_actions as ga
    from unittest import mock
    with mock.patch("grok_context.context_block", return_value=""):
        assert ga._prompt(lambda: "SYS", "hi", "", None)[2] is False
        assert ga._prompt(lambda: "SYS", "hi", "EARLIER: x\n", None)[2] is True, "any thread history = writes become taps"
    print("ok taint: thread history makes writes taps")


if __name__ == "__main__":
    test_gateway_modes()
    test_history_taints()
    test_telegram_turn("123")
    test_telegram_turn("123", TimeoutError("slow"))
    test_telegram_turn("456")
