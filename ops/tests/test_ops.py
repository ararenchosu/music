"""ops（総合運営BOT）のローカルテスト。Discord には接続しない。

実行: python -m pytest ops/tests -q   または   python ops/tests/test_ops.py
"""
import asyncio, os, sys, time, tempfile, pathlib
OPS_DIR = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OPS_DIR)); os.chdir(OPS_DIR)
os.environ.setdefault("OPS_PUBLIC_URL", "https://example.test")
import discord

ok = []
def check(name, cond):
    assert cond, name
    ok.append(name)

# ---------- 1. 純粋ロジック ----------
from services.timeutil import parse_duration, parse_datetime_jst, parse_hhmm, next_daily_at, next_weekly_at, discord_ts, weekday_of_day
check("dur 10m", parse_duration("10分") == 600)
check("dur 2h", parse_duration("2時間") == 7200)
check("dur 1d", parse_duration("1d") == 86400)
check("dur reject 9s", parse_duration("9秒") is None)
check("dur reject 31d", parse_duration("31日") is None)
check("dur reject junk", parse_duration("abc") is None)
t = parse_datetime_jst("2026-12-01 20:00")
check("dt jst", discord_ts(t, "F").startswith("<t:"))
check("dt year omitted past->next", parse_datetime_jst("01-01 00:00", now=time.time()) > time.time())
check("dt invalid", parse_datetime_jst("2026-13-40 99:99") is None)
check("hhmm ok", parse_hhmm("09:30") == (9, 30))
check("hhmm bad", parse_hhmm("25:00") is None)
now = time.time()
check("daily future", next_daily_at(9, 0, now) > now)
check("weekly future", next_weekly_at(0, 9, 0, now) > now)
check("weekday of 2026-11-30 is Mon(0)", weekday_of_day("2026-11-30") == 0)

from services.text import SpamDetector, NGFilter
sd = SpamDetector(count=3, seconds=5)
r = [sd.check(1, 2, f"hi{i}", 100.0 + i * 0.1) for i in range(3)]
check("spam burst detected", r[-1] == "連投")
sd2 = SpamDetector(count=50, seconds=5, repeat_count=3)
r2 = [sd2.check(1, 3, "same", 100.0 + i) for i in range(3)]
check("spam repeat detected", r2[-1] == "同じ内容の繰り返し")
check("spam normal ok", SpamDetector(5, 5).check(1, 4, "hello", 1.0) is None)
check("ng literal", NGFilter(["バカ"]).find("これはバカです") is not None)
check("ng case-insensitive", NGFilter(["spam"]).find("SPAM!") is not None)
check("ng regex", NGFilter([r"\d{4}-\d{4}"], regex=True).find("code 1234-5678") is not None)
check("ng bad regex falls back to literal", NGFilter(["(unclosed"]).find("x (unclosed y") is not None)

from services.levels import level_of, xp_for_level
check("level 0 at 0xp", level_of(0) == 0)
check("level 1 at 100", level_of(100) == 1)
check("level 2 at 400", level_of(400) == 2)
check("xp for level 3 == 900", xp_for_level(3) == 900)

from services.tally import tally_choices, best_indexes
check("tally dedupe", tally_choices(3, {1: [0, 0, 1], 2: [1]}) == [1, 2, 0])
check("best tie", best_indexes([2, 2, 1]) == [0, 1])
check("best none", best_indexes([0, 0]) == [])

from services.feeds import feed_url, parse_feed
check("yt url", feed_url("youtube", "UC" + "a"*22) == "https://www.youtube.com/feeds/videos.xml?channel_id=UC" + "a"*22)
check("yt bad id", feed_url("youtube", "notachannel") is None)
check("gh releases url", feed_url("github_releases", "owner/repo") == "https://github.com/owner/repo/releases.atom")
check("gh bad", feed_url("github_releases", "../etc") is None)
check("rss ssrf localhost blocked", feed_url("rss", "http://localhost/x") is None)
check("rss private ip blocked", feed_url("rss", "http://10.0.0.5/feed") is None)
check("rss file scheme blocked", feed_url("rss", "file:///etc/passwd") is None)
check("rss https ok", feed_url("rss", "https://example.com/feed.xml") == "https://example.com/feed.xml")
rss = """<?xml version="1.0"?><rss version="2.0"><channel><title>Blog</title>
<item><title>A</title><link>https://x/a</link><guid>g-a</guid></item>
<item><title>B</title><link>https://x/b</link></item></channel></rss>"""
title, items = parse_feed(rss)
check("rss title", title == "Blog")
check("rss items", [i.id for i in items] == ["g-a", "https://x/b"])
atom = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>Rel</title>
<entry><id>tag:1</id><title>v1.0</title><link href="https://gh/r/1"/></entry></feed>"""
t2, it2 = parse_feed(atom)
check("atom parse", t2 == "Rel" and it2[0].id == "tag:1" and it2[0].link == "https://gh/r/1")
try:
    parse_feed("<html></html>"); check("non-feed rejected", False)
except ValueError:
    check("non-feed rejected", True)

from services.heatmap import render_heatmap
png = render_heatmap([[0]*24 for _ in range(7)], "empty")
check("heatmap png", png[:8] == b"\x89PNG\r\n\x1a\n")

from roles import exclusive_partners
check("exclusive partners", sorted(exclusive_partners([[1,2,3],[4,5]], 1)) == [2,3])
check("exclusive none", exclusive_partners([[1,2]], 9) == [])

# ---------- 2. Store ----------
from store import Store, JOB_PENDING
from config import COMMAND_FEATURES
tmp = pathlib.Path(tempfile.mkdtemp())
s = Store(tmp / "t.db")
c = s.get_config(1)
check("config defaults", c["features"]["roles"] is True and c["features"]["moderation"] is False)
c["welcome"]["channel_id"] = 99; s.set_config(1, c); s.close(); s = Store(tmp / "t.db")
check("config persisted", s.get_config(1)["welcome"]["channel_id"] == 99)
s._db.execute("UPDATE guild_config SET data=? WHERE guild_id=1", ('{"welcome":{"channel_id":5}}',)); s._db.commit(); s._cache.clear()
check("config partial merge keeps defaults", s.get_config(1)["welcome"]["nag_hours"] == 24)

# jobs
jid = s.add_job("reminder", 1, time.time()+100, {"user_id": 7}, 0)
check("job pending", any(r["id"] == jid for r in s.pending_jobs()))
check("cancel job", s.cancel_job(jid, 1) is True and s.cancel_job(jid, 1) is False)
check("cancel wrong guild", s.cancel_job(s.add_job("x", 2, time.time(), {}), 9) is False)
rem = s.add_job("reminder", 1, time.time()+5, {"user_id": 42, "channel_id": 1, "message": "m"})
check("user reminders", any(r["id"] == rem for r in s.user_reminders(1, 42)))

# moderation
s.add_mod_action(1, 50, 9, "warn", "a"); s.add_mod_action(1, 50, 9, "warn", "b"); s.add_mod_action(1, 50, 9, "timeout", "t")
check("warn count 2", s.active_warning_count(1, 50) == 2)
wid = [r["id"] for r in s.user_history(1, 50) if r["action"] == "warn"][0]
check("revoke warning", s.revoke_warning(1, wid) and s.active_warning_count(1, 50) == 1)

# tickets
s.create_ticket(1, 777, 50, "質問", "件名")
s.update_ticket(777, status="working", assignee_id=9)
tk = s.get_ticket_by_thread(777)
check("ticket updated", tk["status"] == "working" and tk["assignee_id"] == 9)
check("ticket in open list", len(s.open_tickets(1)) == 1)

# events
eid = s.create_event(1, 2, "飲み会", "", time.time()+3600, 9)
check("rsvp on", s.toggle_rsvp(eid, 50) is True and s.rsvp_count(eid) == 1)
check("rsvp off", s.toggle_rsvp(eid, 50) is False and s.rsvp_count(eid) == 0)

# schedule poll
pid = s.create_sched_poll(1, 2, "日程", ["12-05 20:00", "12-06 20:00"], time.time()+600, 9)
check("sched candidates", len(s.sched_candidates(pid)) == 2)
s.toggle_sched_vote(pid, 0, 50); s.toggle_sched_vote(pid, 0, 51); s.toggle_sched_vote(pid, 1, 50)
check("sched counts", s.sched_vote_counts(pid) == {0: 2, 1: 1})

# polls
poll = s.create_poll(1, 2, "好きな色", ["赤", "青"], False, True, None, 9)
s.set_poll_vote(poll, 50, [0]); s.set_poll_vote(poll, 50, [1])  # 変更できる
check("poll vote replaced", s.poll_votes(poll) == {50: [1]})

# feeds
s.ensure_feed("https://ex/feed", "rss"); s.add_feed_sub(1, "https://ex/feed", 2, "label")
check("feed due", any(r["url"] == "https://ex/feed" for r in s.due_feeds(time.time())))
s.update_feed("https://ex/feed", etag="e", last_modified="", next_check=time.time()+600, seen=["a","b"])
check("feed not due after update", not any(r["url"] == "https://ex/feed" for r in s.due_feeds(time.time())))
check("feed seen", s.feed_seen(s.get_feed("https://ex/feed")) == ["a","b"])

# stats
s.add_counts([(1,"2026-11-30",50,5),(1,"2026-11-30",51,2)], [(1,"2026-11-30",21,7)], [(1,"2026-11-30",50,3600)])
s.add_counts([(1,"2026-11-30",50,3)], [], [])
check("messages since", s.messages_since(1, "2026-11-01") == 10)
check("top users", s.top_message_users(1, "2026-11-01")[0] == (50, 8))
check("voice top", s.top_voice_users(1, "2026-11-01")[0] == (50, 3600))
grid = s.hour_grid(1, "2026-11-01")
check("hour grid weekday/hour (2026-11-30 Mon 21h)", grid[0][21] == 7)

# levels
b, a = s.add_xp(1, 50, 120)
check("xp add", (b, a) == (0, 120) and s.get_xp(1, 50) == 120)
check("ranking", s.level_ranking(1, 5)[0] == (50, 120))

# webhooks
s.add_webhook("tok123", 1, 2, "CI")
check("webhook get", s.get_webhook("tok123")["channel_id"] == 2)
check("webhook remove other guild fails", s.remove_webhook("tok123", 9) is False)
check("webhook remove", s.remove_webhook("tok123", 1) is True)
s.close()
print(f"ロジック・DB: {len(ok)} 件 OK")

# ---------- 3. スケジューラ（繰り返し・取消・過去分） ----------
from scheduler import JobScheduler

async def sched_tests():
    st = Store(pathlib.Path(tempfile.mkdtemp()) / "s.db")
    sc = JobScheduler(st)
    runs = []
    async def h(job): runs.append(job["message"])
    sc.register("reminder", h)
    sc.start()
    sc.add("reminder", 1, time.time()+0.2, {"message": "一回"}, 0)
    cid = sc.add("reminder", 1, time.time()+0.2, {"message": "取消される"}, 0)
    sc.cancel(cid, 1)
    rid = sc.add("reminder", 1, time.time()+0.2, {"message": "繰り返し"}, 1)  # 1秒間隔
    await asyncio.sleep(2.6)
    check("one-shot ran once", runs.count("一回") == 1)
    check("cancelled did not run", "取消される" not in runs)
    check("recurring ran multiple times", runs.count("繰り返し") >= 2)
    row = st.get_job(rid)
    check("recurring still pending & due in future", row["status"] == JOB_PENDING and row["due_at"] > time.time() - 1)
    # 過去分は一度だけ実行され、次回は未来になる
    past = sc.add("reminder", 1, time.time()-3600, {"message": "過去"}, 3600)
    await asyncio.sleep(0.3)
    check("past recurring ran once", runs.count("過去") == 1)
    check("past recurring next due in future", st.get_job(past)["due_at"] > time.time())
    sc.stop(); st.close()
    print("スケジューラ OK")
asyncio.run(sched_tests())
check("scheduler", True)

# ---------- 4. Webhook（HTTPで実際に叩く） ----------
import aiohttp
from web import start_web_server

class FakeChannel(discord.abc.Messageable):
    def __init__(self): self.sent = []
    async def _get_channel(self): return self
    async def send(self, content=None, **kw):
        self.sent.append((content, kw.get("allowed_mentions")))

class FakeBotWeb:
    def __init__(self, store, ch):
        self.store = store; self.ch = ch; self.guilds = []
        import datetime as _dt; self.started_at = _dt.datetime.now(_dt.timezone.utc)
        class _S: queued = 0
        self.scheduler = _S()
    def get_channel(self, _): return self.ch
    def web_base_url(self): return None

async def web_tests():
    os.environ["OPS_WEB_PORT"] = "18765"; os.environ["OPS_DASHBOARD_TOKEN"] = "dash-secret"
    st = Store(pathlib.Path(tempfile.mkdtemp()) / "w.db")
    st.add_webhook("good-token", 1, 2, "CI")
    ch = FakeChannel()
    fb = FakeBotWeb(st, ch)
    runner = await start_web_server(fb)
    async with aiohttp.ClientSession() as cs:
        async with cs.post("http://127.0.0.1:18765/hook/good-token", json={"content": "deploy done @everyone"}) as r:
            check("hook 204", r.status == 204)
        async with cs.post("http://127.0.0.1:18765/hook/nope", json={"content": "x"}) as r:
            check("hook unknown 404", r.status == 404)
        async with cs.post("http://127.0.0.1:18765/hook/good-token", json={"content": ""}) as r:
            check("hook empty 400", r.status == 400)
        async with cs.post("http://127.0.0.1:18765/hook/good-token", data="notjson") as r:
            check("hook bad json 400", r.status == 400)
        async with cs.get("http://127.0.0.1:18765/healthz") as r:
            check("healthz", r.status == 200)
        async with cs.get("http://127.0.0.1:18765/dashboard?token=wrong") as r:
            check("dashboard wrong token 404", r.status == 404)
        async with cs.get("http://127.0.0.1:18765/dashboard?token=dash-secret") as r:
            check("dashboard ok", r.status == 200 and "運営ダッシュボード" in await r.text())
    check("hook delivered once", len(ch.sent) == 1 and ch.sent[0][1].everyone is False)
    await runner.cleanup(); st.close()
    print("Webhook・ダッシュボード OK")
asyncio.run(web_tests())

# ---------- 5. フィード取得（ローカルHTTPから取得→新着のみ投稿） ----------
from cogs.feeds import FeedsCog
from aiohttp import web as aweb

FEED_V1 = """<?xml version="1.0"?><rss><channel><title>T</title><item><title>old1</title><link>https://a/1</link><guid>1</guid></item></channel></rss>"""
FEED_V2 = """<?xml version="1.0"?><rss><channel><title>T</title><item><title>new2</title><link>https://a/2</link><guid>2</guid></item><item><title>old1</title><link>https://a/1</link><guid>1</guid></item></channel></rss>"""
state = {"body": FEED_V1}

async def feed_tests():
    async def serve(_): return aweb.Response(text=state["body"], content_type="application/xml")
    app = aweb.Application(); app.router.add_get("/feed.xml", serve)
    runner = aweb.AppRunner(app); await runner.setup()
    await aweb.TCPSite(runner, "127.0.0.1", 18766).start()
    st = Store(pathlib.Path(tempfile.mkdtemp()) / "f.db")
    url = "http://127.0.0.1:18766/feed.xml"
    st.ensure_feed(url, "rss"); st.add_feed_sub(1, url, 2, "テスト")
    ch = FakeChannel()
    class FB(FakeBotWeb):
        def __init__(self): super().__init__(st, ch)
    fb = FB()
    cog = FeedsCog.__new__(FeedsCog)
    cog.bot = fb
    import asyncio as _a
    cog._session = aiohttp.ClientSession(); cog._sem = _a.Semaphore(4)
    # 1回目: 既存分は投稿しない
    await cog._check_feed(st.get_feed(url))
    check("feed first fetch posts nothing", ch.sent == [])
    # 新着が来たら、その分だけ投稿する
    st.update_feed(url, etag="", last_modified="", next_check=time.time()-1, seen=st.feed_seen(st.get_feed(url)))  # 期限切れ（初回ではない）
    state["body"] = FEED_V2
    await cog._check_feed(st.get_feed(url))
    check("feed new item posted once", len(ch.sent) == 1)
    await cog._session.close(); await runner.cleanup(); st.close()
    print("フィード取得 OK")
asyncio.run(feed_tests())

# ---------- 6. Bot本体: コマンド登録・Discord制限の検証 ----------
from core import OpsBot, COGS
from roles import RoleToggleButton
from cogs.welcome import AgreeButton
from cogs.tickets import TicketOpenButton, TicketCloseButton
from cogs.polls import PollSelect
from cogs.events import EventJoinButton, SchedVoteButton

async def bot_tests():
    bot = OpsBot()
    bot.add_dynamic_items(RoleToggleButton, AgreeButton, TicketOpenButton, TicketCloseButton,
                          PollSelect, EventJoinButton, SchedVoteButton)
    for cog in COGS:
        await bot.load_extension(cog)
    top = bot.tree.get_commands()
    names = sorted(c.name for c in top)
    print("トップレベルコマンド:", len(top), names)
    check("commands count <=100", len(top) <= 100)
    def walk(cmd, depth=0):
        assert len(cmd.description) <= 100, (cmd.name, len(cmd.description))
        for p in getattr(cmd, "parameters", []):
            assert len(p.description) <= 100, (cmd.name, p.name)
        for sub in getattr(cmd, "commands", None) or []:
            walk(sub, depth + 1)
    for c in top:
        walk(c)
    check("descriptions within limits", True)
    # 機能マップの全コマンドが実在すること
    subs = {c.name: [x.name for x in getattr(c, "commands", None) or []] for c in top}
    all_names = set(names) | {x for v in subs.values() for x in v}
    for key in COMMAND_FEATURES:
        check(f"feature map has command {key}", key in all_names)
    for expected in ["設定", "ロール", "リマインド", "警告", "履歴", "モデ", "チケット",
                     "イベント", "日程調整", "投票", "通知", "連携", "統計", "レベル", "ルール", "setup", "ヘルプ"]:
        check(f"has {expected}", expected in names)
    # 機能OFFでのコマンド実行拒否
    fc = bot.get_cog("FeedsCog")
    if fc is not None:
        await fc.cog_unload()
    bot.scheduler.stop()
    bot.store.close()
    print("Bot登録 OK")
asyncio.run(bot_tests())

print("\n全テスト通過")

