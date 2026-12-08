"""Grok Slack lane: an app's message is never the owner's; the lane (FORGE_GROK_SLACK_APP_ID) runs reads in
the channel's business + the brain, propose cards and brain_note only; scope, PII, reply shape, rate cap,
dedupe; and brain_io's word search. No network: slack_io._api and dash_live.run_tool are faked, state in temp dirs.
Run: FORGE_MARCUS=0 python3 -m unittest test_grok_slack_lane"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["FORGE_UNDER_TEST"] = "1"
if "slack_io" not in sys.modules:
    os.environ["FORGE_SLACK_CONFIG_DIR"] = tempfile.mkdtemp(prefix="slack_cfg_")

import brain_io  # noqa: E402
import dash_live  # noqa: E402
import grok_actions as ga  # noqa: E402
import slack_inbound  # noqa: E402
import slack_io  # noqa: E402
import telegram_agent  # noqa: E402
import telegram_io as tg  # noqa: E402

REAL_RUN_TOOL = dash_live.run_tool
OWNER, GROK = "UOWNER1", "A08GROK01"
HQ, DAYCARE, WHOLESALE, AMT = "CHQ001", "CDAY01", "CWHO01", "CAMT01"
LOGS, DLOGS = "CLOG01", "CLOG02"
GETS = {"/api/scout/summary", "/api/daycare/board", "/api/brain/search", "/api/brain/note",
        "/api/brain/recent", "/api/knowledge", "/api/owner-actions"}


def blk(obj):
    return "```action " + json.dumps(obj) + "```"


def bot(text, channel=WHOLESALE, ts="10.1", **kw):
    """A Grok post as Slack delivers it: the owner's user id, app_id, no bot_id, no client_msg_id."""
    ev = {"type": "message", "user": OWNER, "channel": channel, "text": text, "ts": ts,
          "app_id": GROK, "channel_type": "group"}
    ev.update(kw)
    return ev


class LaneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        (tmp / "vault").mkdir()
        self.api, self.chats, self.tools = [], [], []
        self.read_out = {"ok": True, "n": 3}
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("SLACK_") and k not in ("FORGE_CHAT_TRANSPORT", "FORGE_GROK_SLACK_APP_ID")}
        env.update({"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_ALLOWED_USER_IDS": OWNER,
                    "SLACK_CHANNEL_DAYCARE_AMT": AMT})
        self.patches = [
            mock.patch.object(slack_io, "STATE", tmp),
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(slack_io, "_api", self._fake_api),
            mock.patch.object(telegram_agent, "chat", self._fake_chat),
            mock.patch.object(telegram_agent, "catalog", lambda: {"GET": GETS, "POST": {"/api/hub/task"}}),
            mock.patch.object(dash_live, "run_tool", self._fake_tool),
            mock.patch.object(dash_live, "DAY_STATE", tmp / "counts.json"),
            mock.patch.object(ga, "CONF_LOG", tmp / "conf.jsonl"),
            mock.patch.object(brain_io, "VAULT", tmp / "vault"),
            mock.patch.dict(sys.modules, {"agents_history": mock.MagicMock(recent_for_context=lambda a: [])}),
        ]
        for p in self.patches:
            p.start()
        tg._AGENT_SESS.clear()
        slack_io._ENVELOPES.clear()
        slack_inbound._LANE_RUNS.clear()
        slack_io.bind("hq", HQ)
        slack_io.bind("daycare", DAYCARE)
        slack_io.bind("wholesale", WHOLESALE)
        self.api.clear()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        tg._AGENT_SESS.clear()
        self.tmp.cleanup()

    def _fake_api(self, method, token, **params):
        self.api.append((method, params))
        return {"ok": True, "channel": params.get("channel"), "ts": f"1.{len(self.api)}"}

    def _fake_chat(self, agent_id, text, history, chat_id, key=None, call=None):
        self.chats.append((agent_id, text, chat_id))
        return {"reply": "Two tours today.", "cards": []}

    def _fake_tool(self, name, inp, agent):
        self.tools.append((name, inp, agent, bool((dash_live._TL.c or {}).get("tainted"))))
        return {"queued": True} if name == "api_post" else json.loads(json.dumps(self.read_out))

    def lane_on(self):
        return mock.patch.dict(os.environ, {"FORGE_GROK_SLACK_APP_ID": GROK})

    def posts(self):
        return [(p["channel"], p.get("thread_ts"), p.get("text") or "") for m, p in self.api if m == "chat.postMessage"]

    # PART 1: owner vs app --------------------------------------------------------------------------
    def test_owner_typed_message_still_handled(self):
        slack_inbound.handle_message_event({"type": "message", "user": OWNER, "channel": DAYCARE, "ts": "1.1",
                                            "text": "how many tours?", "client_msg_id": "cm-1",
                                            "channel_type": "group"})
        self.assertEqual(self.chats, [("solomon", "how many tours?", f"slack:{DAYCARE}")])

    def test_agent_chat_off_silences_free_text_only(self):
        ev = {"type": "message", "user": OWNER, "channel": DAYCARE, "ts": "1.2", "text": "director status",
              "client_msg_id": "cm-2", "channel_type": "group"}
        with mock.patch.dict(os.environ, {"FORGE_SLACK_AGENT_CHAT": "0"}):
            slack_inbound.handle_message_event(ev)
        self.assertEqual(self.chats, [])

    def test_app_message_never_owner(self):
        import ace
        with mock.patch.object(ace, "set_mode", side_effect=AssertionError("ace must not change")):
            for env in ({}, {"FORGE_GROK_SLACK_APP_ID": GROK}):
                with mock.patch.dict(os.environ, env):
                    for ev in (bot("/forge ace full", ts="2.1"), bot("solomon, text the Smiths", channel=DAYCARE, ts="2.2"),
                               bot("/forge ace full", ts="2.3", client_msg_id="cm-9"),      # app_id wins
                               bot("hi", channel="DOWNER1", ts="2.4", channel_type="im"),
                               dict(bot("hi", ts="2.5"), app_id=None, bot_profile={"id": "B1"})):
                        slack_inbound.handle_message_event(ev)
        self.assertEqual((self.chats, self.tools, self.posts()), ([], [], []))

    def test_owner_text_without_client_msg_id_ignored(self):
        slack_inbound.handle_message_event({"type": "message", "user": OWNER, "channel": DAYCARE, "ts": "1.2",
                                            "text": "/forge ace full", "channel_type": "group"})
        self.assertEqual((self.chats, self.posts()), ([], []))

    # PART 2: the lane ------------------------------------------------------------------------------
    def test_lane_off_when_env_unset(self):
        slack_inbound.handle_message_event(bot(blk({"do": "api_get", "args": {"path": "/api/scout/summary"}})))
        self.assertEqual((self.tools, self.api), ([], []))

    def test_other_app_and_no_block_are_silent(self):
        with self.lane_on():
            slack_inbound.handle_message_event(bot(blk({"do": "api_get", "args": {"path": "/api/scout/summary"}}),
                                                   app_id="A0OTHER"))
            slack_inbound.handle_message_event(bot("just chatting, no block", ts="3.3"))
            slack_inbound.handle_message_event(bot(blk({"do": "api_get", "args": {"path": "/api/scout/summary"}}),
                                                   ts="3.4", user="USTRANGE"))
        self.assertEqual((self.tools, self.api), ([], []))

    def test_read_runs_as_the_channels_agent_reply_not_threaded(self):
        with self.lane_on():
            slack_inbound.handle_message_event(bot("checking " + blk({"do": "api_get", "args": {"path": "/api/scout/summary"}})))
        self.assertEqual([(n, i["path"], a, t) for n, i, a, t in self.tools],
                         [("api_get", "/api/scout/summary", "marcus", True)])      # tainted lane collector
        (channel, thread, text), = self.posts()
        self.assertEqual((channel, thread), (WHOLESALE, None))                      # a channel message
        self.assertTrue(text.startswith("FORGE lane (wholesale)"), text)
        self.assertIn('"n":3', text)
        self.assertIsNone(dash_live._TL.c)                                          # collector closed

    def test_reply_in_thread_only_when_grok_was_in_one(self):
        with self.lane_on():
            slack_inbound.handle_message_event(bot(blk({"do": "api_get", "args": {"path": "/api/scout/summary"}}),
                                                   thread_ts="9.9"))
        self.assertEqual(self.posts()[0][:2], (WHOLESALE, "9.9"))

    def test_reply_is_compact_and_never_mentions(self):
        self.read_out = {"rows": ["manager <@U123> ping @channel " + "x" * 70] * 300}     # ~9000 chars a read
        with self.lane_on():
            slack_inbound.handle_message_event(bot(" ".join(blk({"do": "api_get", "args": {"path": "/api/scout/summary"}})
                                                            for _ in range(3))))
        (_, _, text), = self.posts()
        self.assertLessEqual(len(text), slack_inbound.LANE_REPLY_CAP + 200)
        self.assertNotIn("@", text)
        self.assertFalse(text.lower().lstrip().startswith(("manager", "director")))
        self.assertEqual(len(self.tools), 3)                                        # MAX_ACTIONS

    def test_write_verbs_refused_propose_is_one_card(self):
        acts = [{"do": d, "args": {"contact": "c1", "tag": "t", "text": "hi", "name": "replies"}, "confidence": 100}
                for d in ("tag_add", "post_slack", "draft_reply")]
        with self.lane_on():
            slack_inbound.handle_message_event(bot("".join(blk(a) for a in acts)))
            slack_inbound.handle_message_event(bot(blk({"do": "run_workflow", "args": {"name": "replies"}, "confidence": 100})
                                                   + blk({"do": "api_post", "args": {"path": "/api/hub/task"}})
                                                   + blk({"do": "bus_note", "args": {"text": "x"}}), ts="10.2"))
            self.assertEqual(self.tools, [])                                        # nothing dispatched
            slack_inbound.handle_message_event(bot(blk({"do": "propose", "args": {"kind": "reply", "text": "Call Arthur at 3"}}),
                                                   ts="10.3"))
        (name, inp, agent, tainted), = self.tools
        self.assertEqual((name, inp["path"], agent, tainted), ("api_post", "/api/hub/task", "marcus", True))
        self.assertEqual(inp["body"]["agentId"], "marcus")
        texts = [t for _, _, t in self.posts()]
        self.assertTrue(all("cannot run from a lane bot" in t or "not an allowed action" in t for t in texts[:2]), texts)
        self.assertIn("Needs you: 1 tap", texts[2])

    def test_cross_business_reads_refused(self):
        with self.lane_on():
            for i, (ch, path, q) in enumerate(((WHOLESALE, "/api/daycare/board", None),
                                               (DAYCARE, "/api/scout/summary", None),
                                               (WHOLESALE, "/api/owner-actions", None),
                                               (WHOLESALE, "/api/brain/note?path=Businesses/Daycare.md", None),
                                               (WHOLESALE, "/api/brain/note", {"path": "People/Owner.md"}),
                                               (DAYCARE, "/api/brain/note?path=Projects/../People/x.md", None),
                                               (DAYCARE, "/api/brain/note?path=.env", None))):
                args = {"path": path} | ({"query": q} if q else {})
                slack_inbound.handle_message_event(bot(blk({"do": "api_get", "args": args}), channel=ch, ts=f"20.{i}"))
            slack_inbound.handle_message_event(bot(blk({"do": "find_people", "args": {"q": "Smith"}}), ts="20.9"))
        self.assertEqual(self.tools, [])
        self.assertEqual(len(self.posts()), 8)
        self.assertTrue(all("refused" in t for _, _, t in self.posts()), self.posts())

    def test_hq_dm_and_amt_channels_get_no_lane(self):
        with self.lane_on():
            for i, ch in enumerate((HQ, AMT, "CRANDOM1")):
                slack_inbound.handle_message_event(bot(blk({"do": "api_get", "args": {"path": "/api/brain/recent"}}),
                                                       channel=ch, ts=f"30.{i}"))
        self.assertEqual((self.tools, self.posts()), ([], []))

    # log channels -----------------------------------------------------------------------------------
    def logs_on(self):
        return mock.patch.dict(os.environ, {"FORGE_GROK_SLACK_APP_ID": GROK, "SLACK_CHANNEL_LOGS": LOGS,
                                            "SLACK_CHANNEL_LOGS_WHOLESALE": LOGS,
                                            "SLACK_CHANNEL_LOGS_DAYCARE": DLOGS})

    def test_each_log_channel_serves_only_its_business(self):
        with self.logs_on():
            slack_inbound.handle_message_event(bot(blk({"do": "api_get", "args": {"path": "/api/daycare/board"}}),
                                                   channel=DLOGS, ts="40.1"))
            slack_inbound.handle_message_event(bot(blk({"do": "api_get", "args": {"path": "/api/scout/summary"}}),
                                                   channel=LOGS, ts="40.2"))
        self.assertEqual([t[2] for t in self.tools], ["solomon", "marcus"])
        self.assertEqual([p[:2] for p in self.posts()], [(DLOGS, None), (LOGS, None)])
        self.assertIn("api_get /api/daycare/board\n```{", self.posts()[0][2])        # data sits in a code block

    def test_message_text_never_picks_the_business(self):
        with self.logs_on():
            slack_inbound.handle_message_event(bot(blk({"do": "api_get", "biz": "daycare",
                                                        "args": {"path": "/api/daycare/board"}}), channel=LOGS))
        self.assertEqual(self.tools, [])
        self.assertEqual(self.posts()[0][0], LOGS)
        self.assertIn("refused", self.posts()[0][2])

    def test_business_channel_request_is_answered_in_its_own_log(self):
        with self.logs_on():
            slack_inbound.handle_message_event(bot(blk({"do": "api_get", "args": {"path": "/api/daycare/board"}}),
                                                   channel=DAYCARE, thread_ts="9.9"))
        self.assertEqual([p[:2] for p in self.posts()], [(DLOGS, None)])

    def test_one_log_channel_for_two_businesses_runs_nothing(self):
        with self.logs_on(), mock.patch.dict(os.environ, {"SLACK_CHANNEL_LOGS_DAYCARE": LOGS}):
            slack_inbound.handle_message_event(bot(blk({"do": "api_get", "args": {"path": "/api/brain/recent"}}),
                                                   channel=LOGS))
        self.assertEqual((self.tools, self.posts()), ([], []))

    def test_health_alerts_go_to_logs_other_alerts_stay(self):
        with mock.patch.dict(os.environ, {"SLACK_CHANNEL_LOGS": LOGS, "FORGE_CHAT_TRANSPORT": "slack"}):
            for key, biz in (("watchdog:replies", "daycare"), ("watchdog-ok:ai:1", None),
                             ("sync_stale:mac:1", None), ("backlog:daycare:1", "daycare")):
                self.assertTrue(slack_io.send("x", business=biz, dedupe_key=key + self.id()))
        self.assertEqual([p[0] for p in self.posts()], [LOGS, LOGS, LOGS, DAYCARE])

    def test_health_alerts_unchanged_without_logs_channel(self):
        with mock.patch.dict(os.environ, {"FORGE_CHAT_TRANSPORT": "slack"}):
            self.assertTrue(slack_io.send("x", dedupe_key="watchdog:z" + self.id()))
        self.assertEqual([p[0] for p in self.posts()], [HQ])

    def test_brain_reads_filtered_and_scrubbed(self):
        self.read_out = {"mode": "text", "results": [
            {"path": "Projects/wholesale-buyers.md", "snippet": "call 215-555-0101 or a@b.co"},
            {"path": "People/Owner.md", "snippet": "private"},
            {"path": "Businesses/Daycare.md", "snippet": "tours"},
            {"path": "Rules/model-routing.md", "snippet": "the ATOB daycare tours"}]}
        with self.lane_on():
            slack_inbound.handle_message_event(bot(blk({"do": "api_get", "args": {"path": "/api/brain/search?q=buyers"}})))
        text = self.posts()[0][2]
        self.assertIn("wholesale-buyers", text)
        for gone in ("People", "Daycare", "model-routing", "215-555", "a(at)b.co", "a@b.co"):
            self.assertNotIn(gone, text)
        self.assertIn("[redacted]", text)

    def test_brain_note_fixed_path_and_pii_refused(self):
        with self.lane_on():
            slack_inbound.handle_message_event(bot(blk({"do": "brain_note", "args": {
                "text": "Sellers in 19121 answer best after 6pm", "path": "Skills/marcus-playbook.md"}})))
            for i, bad in enumerate(("call me at 215-555-0101", "mail x@y.com", "key sk-abcdefghijklmnop1234", "x" * 501)):
                slack_inbound.handle_message_event(bot(blk({"do": "brain_note", "args": {"text": bad}}), ts=f"40.{i}"))
        files = [str(p.relative_to(brain_io.VAULT)) for p in brain_io.VAULT.rglob("*.md")]
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0], r"^Log/Grok/\d{4}-\d{2}\.md$")
        body = (brain_io.VAULT / files[0]).read_text()
        self.assertIn("[wholesale] Sellers in 19121 answer best after 6pm", body)
        for bad in ("215-555", "x@y.com", "sk-abc", "x" * 501):
            self.assertNotIn(bad, body)
        self.assertFalse((brain_io.VAULT / "Skills").exists())
        texts = [t for _, _, t in self.posts()]
        self.assertIn("Done: saved a note", texts[0])
        self.assertTrue(all("brain_note:" in t and "Not done" in t for t in texts[1:]), texts)

    def test_brain_note_daily_cap_and_log_lines_stay_in_their_business(self):
        with self.lane_on(), mock.patch.object(ga, "BRAIN_NOTE_DAY", 2):
            for i in range(3):
                slack_inbound.handle_message_event(bot(blk({"do": "brain_note", "args": {"text": f"fact {i}"}}), ts=f"50.{i}"))
            slack_inbound.handle_message_event(bot(blk({"do": "brain_note", "args": {"text": "tour fact"}}),
                                                   channel=DAYCARE, ts="50.9"))
        self.assertIn("cap", self.posts()[2][2])
        rel = next(brain_io.VAULT.rglob("*.md")).relative_to(brain_io.VAULT)
        self.read_out = brain_io.read_note(str(rel))
        with self.lane_on():
            slack_inbound.handle_message_event(bot(blk({"do": "api_get", "args": {"path": f"/api/brain/note?path={rel}"}}),
                                                   channel=DAYCARE, ts="51.1"))
        text = self.posts()[-1][2]
        self.assertIn("tour fact", text)
        self.assertNotIn("fact 0", text)                                            # the wholesale line

    def test_lane_read_never_taints_the_agent_on_disk(self):
        seen = []
        with self.lane_on(), mock.patch.object(dash_live, "run_tool", REAL_RUN_TOOL), \
                mock.patch.object(dash_live, "TAINT_STATE", Path(self.tmp.name) / "taint.json"), \
                mock.patch.object(telegram_agent, "_http", lambda m, p, query=None, body=None: seen.append((m, p)) or {"x": 1}):
            slack_inbound.handle_message_event(bot(blk({"do": "api_get", "args": {"path": "/api/scout/summary"}})))
            self.assertFalse(dash_live._recently_tainted("marcus"))
        self.assertEqual(seen, [("GET", "/api/scout/summary")])
        self.assertIn('"x":1', self.posts()[0][2])

    def test_owner_chat_cannot_brain_note(self):
        out = ga.run([{"do": "brain_note", "args": {"text": "x"}, "confidence": 100}], source="owner_chat")
        self.assertIn("Not done", out[0])
        self.assertEqual(list(brain_io.VAULT.rglob("*.md")), [])

    def test_dedupe_and_rate_cap(self):
        msg = blk({"do": "api_get", "args": {"path": "/api/scout/summary"}})
        with self.lane_on():
            slack_inbound.handle_message_event(bot(msg, ts="60.0"))
            slack_inbound.handle_message_event(bot(msg, ts="60.0"))                # Slack retry: same ts
            self.assertEqual(len(self.tools), 1)
            for i in range(1, slack_inbound.LANE_MAX + 5):
                slack_inbound.handle_message_event(bot(msg, ts=f"61.{i}"))
            slack_inbound.handle_message_event(bot(msg, channel=DAYCARE, ts="62.0"))   # other channel: own cap
        self.assertEqual(len([t for t in self.tools if t[2] == "marcus"]), slack_inbound.LANE_MAX)
        self.assertEqual(len([t for t in self.tools if t[2] == "solomon"]), 0)    # daycare: scout route refused
        self.assertEqual(len(self.posts()), slack_inbound.LANE_MAX + 1)


class PinAndClosedRouteTests(unittest.TestCase):
    def setUp(self):
        global grok_actions
        import grok_actions

    def test_pins_removed_from_any_lane_read(self):
        res = {"messages": [{"body": "Your app is ready.\nPIN: 482913\nKeep your PIN private."},
                            {"body": "your pin is 1234"}], "pin": "999999", "count": 2}
        out = str(grok_actions._lane_clean("/api/daycare/ghl/thread?id=x", res, "daycare"))
        for secret in ("482913", "1234", "999999"):
            self.assertNotIn(secret, out)
        self.assertIn("Keep your PIN private", out)

    def test_only_listed_routes_are_open(self):
        import pathlib
        import telegram_agent
        src = (pathlib.Path(__file__).resolve().parent / "connector.py").read_text()
        closed = ("/api/daycare/payroll", "/api/daycare/staff", "/api/daycare/reports", "/api/daycare/children",
                  "/api/daycare/mail/thread", "/api/daycare/settings")
        listed = [(biz, p) for biz, paths in grok_actions.LANE_READS.items() for p in paths]
        gets = {p for _, p in listed} | set(closed)
        with mock.patch.object(telegram_agent, "catalog", lambda: {"GET": gets, "POST": set()}):
            for path in closed:
                self.assertTrue(grok_actions._lane_scope("api_get", {"path": path}, "daycare"), path)
            for path in closed:
                self.assertTrue(grok_actions._lane_scope("route_help", {"path": path}, "daycare"), path)
            for biz, path in listed:
                self.assertIn(f'"{path}"', src, f"{path} is not a route in connector.py")
                self.assertEqual("", grok_actions._lane_scope("api_get", {"path": path}, biz), path)

    def test_pay_fields_removed(self):
        out = str(grok_actions._lane_clean("/api/daycare/overview", {"staff": [{"hourly_rate": 21.5}]}, "daycare"))
        self.assertNotIn("21.5", out)

    def test_every_documented_read_is_open(self):
        import pathlib
        import re
        doc = (pathlib.Path(__file__).resolve().parent.parent / "forge-slack" / "GROK_LANE.md").read_text()
        for act in grok_actions.parse(doc)[1]:
            if act["do"] == "api_get":
                path = act["args"]["path"].split("?")[0]
                self.assertTrue(path in grok_actions.LANE_SHARED
                                or any(path in v for v in grok_actions.LANE_READS.values()), path)


class WordSearchTests(unittest.TestCase):
    def test_words_ranked_all_first_title_higher(self):
        with tempfile.TemporaryDirectory() as d:
            v = Path(d)
            (v / "Daycare").mkdir()
            (v / "Daycare" / "parent-reply-rules.md").write_text("How we answer a daycare family.")
            (v / "Daycare" / "tours.md").write_text("A parent asked; the daycare reply went out.")
            (v / "misc.md").write_text("reply guy")
            (v / "other.md").write_text("nothing here")
            with mock.patch.object(brain_io, "VAULT", v), \
                    mock.patch.object(brain_io, "_proxy_search", side_effect=OSError("brain down")):
                res = brain_io.search("daycare parent reply")
        self.assertEqual(res["mode"], "text")
        self.assertEqual([r["title"] for r in res["results"]], ["parent-reply-rules", "tours", "misc"])
        self.assertEqual(res["results"][0]["score"], 1.0)


class GrokTeamOnAgentsPage(unittest.TestCase):
    def test_team_and_last_heard(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        import agents_hub
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(agents_hub, "LANE_LAST", Path(tmp) / "last.json"):
            self.assertIsNone(agents_hub.grok_team("dropship"))
            self.assertIsNone(agents_hub.grok_team("wholesale")["lastLaneAt"])
            agents_hub.note_lane("wholesale")
            self.assertTrue(agents_hub.grok_team("wholesale")["lastLaneAt"])
            self.assertIsNone(agents_hub.grok_team("daycare")["lastLaneAt"])
            self.assertEqual(agents_hub.grok_team("daycare")["bots"][0], "ATOB Director")


if __name__ == "__main__":
    unittest.main()
