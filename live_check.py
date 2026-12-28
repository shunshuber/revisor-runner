# live_check.py — runs the real bot (run.py) and drives it through Telegram as a real user session
# checks: /start captcha (exact wording), wrong pick rotates, correct pick is silent + deletes card + opens menu,
# new /start re-gates, menu buttons work, order wizard step 1 validates and cancels.
import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from telethon import TelegramClient, events

ROOT = Path.cwd()  # private revisor checkout (run the script with cwd = revisor dir)


def load_env() -> dict:
    env = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def plain(text: str | None) -> str:
    return text or ""


async def main() -> None:
    env = load_env()
    token = env["BOT_TOKEN"]
    api_id = int(env["TG_API_ID"])
    api_hash = env["TG_API_HASH"]
    admin_id = int(env["ADMIN_IDS"].split(",")[0])

    attach = os.environ.get("ATTACH_ONLY", "") == "1"
    log_path = Path(tempfile.gettempdir()) / "revisor_bot.log"
    log = open(log_path, "w", encoding="utf-8")
    bot = None
    if attach:
        print("E2E attach mode: using the already running production bot", flush=True)
    else:
        bot = subprocess.Popen([sys.executable, "-u", "run.py"], stdout=log, stderr=subprocess.STDOUT, cwd=str(ROOT))
    ok = False
    try:
        # 1. wait for the bot process to come up
        await asyncio.sleep(3 if attach else 8)
        if bot is not None and bot.poll() is not None:
            raise RuntimeError("bot exited early:\n" + log_path.read_text(encoding="utf-8", errors="ignore")[-2000:])

        # 2. connect as the user via a copy of a pool session (do not touch the repo copy)
        src = ROOT / "sessions" / "5020068883.session"
        tmp_session = Path(tempfile.mkdtemp(prefix="e2e_sess_")) / "user"
        shutil.copy(src, tmp_session.with_suffix(".session"))
        client = TelegramClient(str(tmp_session), api_id, api_hash, connection_retries=3, timeout=20)
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("user session not authorized")
        me = await client.get_me()
        print("E2E user:", me.id, me.username, flush=True)

        # bot username via Bot API getMe
        import json
        import urllib.request
        gm = json.load(urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=20))
        bot_username = gm["result"]["username"]
        bot_id = gm["result"]["id"]
        entity = await client.get_entity(bot_username)
        print("E2E bot:", bot_username, bot_id, flush=True)

        inbox: asyncio.Queue = asyncio.Queue()

        async def on_msg(event):
            await inbox.put(event.message)

        client.add_event_handler(on_msg, events.NewMessage(incoming=True, from_users=entity))

        async def next_msg(timeout=25, what=""):
            try:
                m = await asyncio.wait_for(inbox.get(), timeout=timeout)
            except asyncio.TimeoutError:
                raise RuntimeError(f"no bot message within {timeout}s ({what}); log tail:\n"
                                   + log_path.read_text(encoding="utf-8", errors="ignore")[-1500:])
            print(f"E2E got: {m.id} {plain(m.text)[:60]!r}", flush=True)
            return m

        def flat(m):
            out = []
            for row in (m.buttons or []):
                if isinstance(row, (list, tuple)):
                    out.extend(row)
                else:
                    out.append(row)
            return out

        async def click(m, data_substr=None, label=None):
            for b in flat(m):
                data = b.data.decode() if isinstance(b.data, bytes) else (b.data or "")
                if data_substr is not None and data_substr in data:
                    res = await b.click()
                    print(f"E2E click {b.text!r} -> {res!r}", flush=True)
                    return b, res
                if label is not None and b.text == label:
                    res = await b.click()
                    print(f"E2E click {b.text!r} -> {res!r}", flush=True)
                    return b, res
            raise RuntimeError(f"button not found among {[(b.text, b.data) for b in flat(m)]}")

        def buttons(m):
            return [(b.text, b.data.decode() if isinstance(b.data, bytes) else (b.data or ""))
                    for b in flat(m)]

        def answer_of(text: str) -> int:
            mm = re.search(r"(\d+)\s*([+−-])\s*(\d+)", text)
            if not mm:
                raise RuntimeError("no math prompt in " + repr(text))
            a, op, b = int(mm.group(1)), mm.group(2), int(mm.group(3))
            return a + b if op == "+" else a - b

        # 3. first /start -> captcha only
        await client.send_message(entity, "/start")
        cap = await next_msg(what="captcha after /start")
        txt = plain(cap.text)
        assert txt.startswith("Сначала решите капчу: "), f"bad captcha text: {txt!r}"
        ent_types = [type(e).__name__ for e in (cap.entities or [])]
        print("E2E captcha entities:", ent_types, flush=True)
        btns = buttons(cap)
        print("E2E captcha buttons:", btns, flush=True)
        ans = str(answer_of(txt))
        assert any(d and d.endswith(":" + ans) for _, d in btns), (ans, btns)
        # no menu/captcha other message arrived
        await asyncio.sleep(2)
        assert inbox.empty(), "extra message arrived before solving captcha"

        # 4. wrong answer -> card edited in place (new message with new prompt), no menu
        wrong = next(d for _, d in btns if not d.endswith(":" + ans))
        before_wrong = inbox.qsize()
        await click(cap, data_substr=wrong)
        await asyncio.sleep(4)
        assert inbox.qsize() == before_wrong, "wrong pick produced a new message instead of editing the card"
        cap2 = await client.get_messages(entity, ids=cap.id)
        txt2 = plain(cap2.text)
        assert txt2.startswith("Сначала решите капчу: "), f"bad rotated captcha: {txt2!r}"
        assert cap2.id == cap.id, (cap2.id, cap.id)
        old_token = btns[0][1].split(":")[1]
        btns_rot = buttons(cap2)
        assert btns_rot and btns_rot[0][1].split(":")[1] != old_token, "captcha token did not rotate on wrong pick"
        print("E2E rotated captcha:", repr(txt2), btns_rot, flush=True)

        # 5. correct answer -> silent, card deleted, menu arrives
        ans2 = str(answer_of(txt2))
        btns2 = buttons(cap2)
        good = next(d for _, d in btns2 if d.endswith(":" + ans2))
        _, res = await click(cap2, data_substr=good)
        answer_text = getattr(res, "message", res)
        print("E2E correct click answer:", repr(answer_text), flush=True)
        assert (answer_text or "").strip() == "", f"bot answered the correct pick with text: {res!r}"
        home = await next_msg(what="menu after solving captcha")
        home_txt = plain(home.text)
        print("E2E home:", repr(home_txt), flush=True)
        assert "Добро пожаловать!" in home_txt and "Сначала решите капчу" not in home_txt
        for gone in ("Жалобы", "Symbiote", "Ревизор"):
            assert gone not in home_txt, f"stale text {gone!r} in home: {home_txt!r}"
        menu_labels = [t for t, _ in buttons(home)]
        print("E2E menu buttons:", buttons(home), flush=True)
        assert menu_labels == ["Начать отправку", "Профиль", "Магазин", "Реферальная система", "Вопросы / Поддержка"], menu_labels
        ent_types = [type(e).__name__ for e in (home.entities or [])]
        print("E2E home entities:", ent_types, flush=True)
        assert "MessageEntityCustomEmoji" in ent_types and "MessageEntityBlockquote" in ent_types, ent_types
        await asyncio.sleep(2)
        gone = await client.get_messages(entity, ids=cap.id)
        print("E2E captcha message after solve:", repr(gone)[:120], flush=True)
        assert gone is None or getattr(gone, "text", "") == "" and getattr(gone, "media", None) is None, \
            f"captcha message still there: {gone!r}"

        # 6. menu works: Магазин -> Профиль -> Реферальная система -> Вопросы / Поддержка -> В меню
        await click(home, label="Магазин")
        await asyncio.sleep(3)
        upd = await client.get_messages(entity, ids=home.id)
        print("E2E shop card:", repr(plain(upd.text))[:200], flush=True)
        assert "Магазин" in plain(upd.text) and "150" in plain(upd.text)
        await click(upd, label="В меню")
        await asyncio.sleep(3)
        upd = await client.get_messages(entity, ids=home.id)
        assert "Добро пожаловать!" in plain(upd.text)
        await click(upd, label="Профиль")
        await asyncio.sleep(3)
        upd = await client.get_messages(entity, ids=home.id)
        print("E2E profile card:", repr(plain(upd.text))[:200], flush=True)
        assert "Профиль" in plain(upd.text) and "ID:" in plain(upd.text) and str(me.id) in plain(upd.text)
        await click(upd, label="В меню")
        await asyncio.sleep(3)
        upd = await client.get_messages(entity, ids=home.id)
        await click(upd, label="Реферальная система")
        await asyncio.sleep(3)
        upd = await client.get_messages(entity, ids=home.id)
        print("E2E ref card:", repr(plain(upd.text))[:200], flush=True)
        assert "Реферальная система" in plain(upd.text) and f"start=ref_{me.id}" in plain(upd.text)
        ref_btns = buttons(upd)
        assert any(t == "Поделиться" and not d for t, d in ref_btns), ref_btns
        await click(upd, label="В меню")
        await asyncio.sleep(3)
        upd = await client.get_messages(entity, ids=home.id)
        await click(upd, label="Вопросы / Поддержка")
        await asyncio.sleep(3)
        upd = await client.get_messages(entity, ids=home.id)
        assert "Вопросы / Поддержка" in plain(upd.text)
        await click(upd, label="В меню")
        await asyncio.sleep(3)
        upd = await client.get_messages(entity, ids=home.id)
        assert "Добро пожаловать!" in plain(upd.text)

        # 7. wizard start -> invalid link error -> cancel
        await click(upd, label="Начать отправку")
        await asyncio.sleep(3)
        upd = await client.get_messages(entity, ids=home.id)
        print("E2E step1:", repr(plain(upd.text))[:200], flush=True)
        assert "ШАГ 1 ИЗ 4" in plain(upd.text)
        await client.send_message(entity, "https://example.com/nope")
        await asyncio.sleep(4)
        upd = await client.get_messages(entity, ids=home.id)
        print("E2E step1 error:", repr(plain(upd.text))[:200], flush=True)
        assert "Не распознал ссылку" in plain(upd.text)
        await click(upd, label="Отмена")
        await asyncio.sleep(3)
        upd = await client.get_messages(entity, ids=home.id)
        assert "Добро пожаловать!" in plain(upd.text) and "ШАГ 1 ИЗ 4" not in plain(upd.text)

        # 8. second /start -> captcha again, and old menu buttons are blocked until solved
        await client.send_message(entity, "/start")
        cap3 = await next_msg(what="captcha after second /start")
        assert plain(cap3.text).startswith("Сначала решите капчу: ")
        before = inbox.qsize()
        await click(upd, label="Магазин")
        await asyncio.sleep(3)
        still = await client.get_messages(entity, ids=home.id)
        assert "Магазин" not in plain(still.text), "menu answered before captcha was solved"
        assert inbox.empty(), "unexpected message after blocked menu click"
        # no fresh captcha duplicated (1 per start): nothing newer than the captcha card is a captcha
        msgs = await client.get_messages(entity, limit=10)
        extra = [m for m in msgs if m.id > cap3.id and plain(m.text).startswith("Сначала решите капчу: ")]
        assert not extra, [plain(m.text) for m in msgs]
        # solve it
        ans3 = str(answer_of(plain(cap3.text)))
        d3 = next(d for _, d in buttons(cap3) if d.endswith(":" + ans3))
        _, res3 = await click(cap3, data_substr=d3)
        assert (getattr(res3, "message", None) or "").strip() == "", repr(res3)
        home3 = await next_msg(what="menu after second captcha")
        assert "Добро пожаловать!" in plain(home3.text)

        # 9. admin panel still gated by IsAdmin: /admin from a non-admin does not show admin panel
        await client.send_message(entity, "/admin")
        await asyncio.sleep(3)
        recent = await client.get_messages(entity, limit=3)
        for m in recent:
            assert "админ-панель" not in plain(m.text), "admin panel leaked to non-admin"

        # 10. hygiene: wipe the test chat (both sides) so no test cards stay in the account
        try:
            all_msgs = await client.get_messages(entity, limit=100)
            if all_msgs:
                await client.delete_messages(entity, [m.id for m in all_msgs])
        except Exception as e:
            print("E2E cleanup warning:", repr(e), flush=True)
        await client.disconnect()
        ok = True
        print("LIVE OK", flush=True)
    finally:
        if bot is not None:
            try:
                bot.terminate()
                try:
                    bot.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    bot.kill()
            except Exception:
                pass
        log.close()
        if bot is not None:
            tail = log_path.read_text(encoding="utf-8", errors="ignore")[-1800:]
            print("---- bot log tail ----\n" + tail, flush=True)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
