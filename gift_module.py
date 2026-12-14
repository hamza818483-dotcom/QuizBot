# ============================================================
# GIFT GAME — join + confirm = winner, auto gift in inbox
# Flow: user /gift (or t.me/<bot>?start=gift)
#   1) Button diye join-bot link (KeyCraftShopBot) start kore
#   2) Oi bot j channel-e join korte bole, join kore oi bot-e Confirm kore
#   3) Ekhane fire "✅ Confirm korechi" button chaple = WINNER
#   4) Gift (admin-er choose/set kora link ba text/code) auto inbox-e jay
# Admin: /giftadmin panel theke gift choose/set kore (Link / Text-Code),
#        join link, verify channel, on/off, winner list.
# Gift set na thakle winner "pending" thake; admin gift set korlei
# pending winner-der kache auto pathiye dewa hoy.
# Config + winner record: existing bot_settings table (key/value JSON),
# notun table lage na. Ek user ekbar-i gift pabe (duplicate claim block).
# Verify channel set thakle (admin panel) getChatMember diye sotti join
# koreche kina check hoy — bot-ke oi channel-e admin thakte hobe.
# ============================================================
import html as _html
import json
import time

from core import (
    logger, sb, sb_exec, tg_post, send_msg, edit_msg,
    db_is_owner_or_admin, OWNER_ID,
)

_DEFAULT_JOIN_URL = "https://t.me/KeyCraftShopBot?start=REF-2CD05BCF"
_CFG_KEY = "gift_config"
_WINNER_PREFIX = "gift_winner_"

# admin uid -> pending input field ("gift_link"/"gift_text"/"join_url"/"verify_channel"/"gift_title")
_GIFT_ADMIN_PENDING = {}


def _default_cfg() -> dict:
    return {
        "enabled": True,
        "join_url": _DEFAULT_JOIN_URL,
        "gift_type": "link",        # "link" | "text"
        "gift_title": "🎁 তোমার Gift",
        "gift_content": "",         # placeholder — admin /giftadmin theke set korbe
        "verify_channel": "",       # "@channel" ba "-100..." ; khali = honor confirm
    }


async def _cfg_get() -> dict:
    cfg = _default_cfg()
    try:
        r = await sb_exec(lambda: sb.table("bot_settings").select("value").eq("key", _CFG_KEY).execute())
        if r.data:
            saved = json.loads(r.data[0]["value"])
            if isinstance(saved, dict):
                cfg.update(saved)
    except Exception as e:
        logger.warning(f"[Gift] cfg_get failed: {e}")
    return cfg


async def _cfg_set(cfg: dict) -> bool:
    try:
        await sb_exec(lambda: sb.table("bot_settings").upsert(
            {"key": _CFG_KEY, "value": json.dumps(cfg, ensure_ascii=False)}).execute())
        return True
    except Exception as e:
        logger.error(f"[Gift] cfg_set failed: {e}")
        return False


async def _winner_get(uid: int):
    try:
        r = await sb_exec(lambda: sb.table("bot_settings").select("value")
                          .eq("key", f"{_WINNER_PREFIX}{uid}").execute())
        if r.data:
            return json.loads(r.data[0]["value"])
    except Exception as e:
        logger.warning(f"[Gift] winner_get failed: {e}")
    return None


async def _winner_set(rec: dict) -> bool:
    try:
        await sb_exec(lambda: sb.table("bot_settings").upsert(
            {"key": f"{_WINNER_PREFIX}{rec['uid']}",
             "value": json.dumps(rec, ensure_ascii=False)}).execute())
        return True
    except Exception as e:
        logger.error(f"[Gift] winner_set failed: {e}")
        return False


async def _all_winners() -> list:
    out = []
    try:
        r = await sb_exec(lambda: sb.table("bot_settings").select("key,value")
                          .like("key", f"{_WINNER_PREFIX}%").execute())
        for row in (r.data or []):
            try:
                out.append(json.loads(row["value"]))
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"[Gift] all_winners failed: {e}")
    out.sort(key=lambda w: w.get("ts", 0))
    return out


async def _deliver_gift(uid: int, cfg: dict) -> bool:
    """Winner-er inbox-e gift pathay. Success hole True."""
    content = (cfg.get("gift_content") or "").strip()
    if not content:
        return False
    title = _html.escape(cfg.get("gift_title") or "🎁 তোমার Gift")
    if cfg.get("gift_type") == "link" and content.startswith(("http://", "https://", "t.me/")):
        url = content if content.startswith("http") else f"https://{content}"
        text = (f"🏆 <b>অভিনন্দন! তুমি Winner!</b>\n\n{title}\n\n"
                f"👇 নিচের button-এ click করে gift নাও:\n{url}")
        kb = {"inline_keyboard": [[{"text": "🎁 Gift নাও", "url": url}]]}
        r = await send_msg(uid, text, reply_markup=kb)
    else:
        text = (f"🏆 <b>অভিনন্দন! তুমি Winner!</b>\n\n{title}\n\n"
                f"<code>{_html.escape(content)}</code>")
        r = await send_msg(uid, text)
    return bool(r and r.get("ok"))


async def _deliver_pending(cfg: dict) -> int:
    """Gift set howar por pending winner sobaike auto pathay. Count return."""
    sent = 0
    for w in await _all_winners():
        if w.get("status") == "pending":
            if await _deliver_gift(int(w["uid"]), cfg):
                w["status"] = "delivered"
                w["delivered_ts"] = int(time.time())
                await _winner_set(w)
                sent += 1
    return sent


# ── USER FLOW ────────────────────────────────────────────────
async def handle_gift(msg: dict):
    chat_id = msg["chat"]["id"]
    uid = msg["from"]["id"]
    if msg["chat"].get("type") != "private":
        await send_msg(chat_id, "🎁 Gift game খেলতে আমাকে inbox-এ <code>/gift</code> লিখো।")
        return
    cfg = await _cfg_get()
    if not cfg.get("enabled", True):
        await send_msg(chat_id, "🎁 Gift game এখন বন্ধ আছে। পরে আবার চেষ্টা করো।")
        return
    winner = await _winner_get(uid)
    if winner and winner.get("status") == "delivered":
        await send_msg(chat_id, "🏆 তুমি আগেই Winner হয়ে gift পেয়ে গেছো! এক user একবারই gift পাবে।")
        return
    if winner and winner.get("status") == "pending":
        await send_msg(chat_id, "🏆 তুমি Winner! 🎁 Gift ready হলেই এই inbox-এ auto পাঠিয়ে দেওয়া হবে। একটু অপেক্ষা করো।")
        return
    text = (
        "🎁 <b>Gift Game</b>\n\n"
        "Winner হতে ৩টা step:\n\n"
        "1️⃣ নিচের <b>🚀 Start করো</b> button-এ click করে bot-টা start করো\n"
        "2️⃣ ওই bot যে <b>Channel-এ join</b> করতে বলবে, join করে ওই bot-এ ফিরে <b>Confirm</b> করো\n"
        "3️⃣ এখানে ফিরে এসে <b>✅ Confirm করেছি</b> button চাপো\n\n"
        "🏆 Confirm হলেই তুমি <b>Winner</b> — gift auto তোমার inbox-এ চলে আসবে!"
    )
    kb = {"inline_keyboard": [
        [{"text": "🚀 Start করো", "url": cfg.get("join_url") or _DEFAULT_JOIN_URL}],
        [{"text": "✅ Confirm করেছি", "callback_data": "gift_confirm"}],
    ]}
    await send_msg(chat_id, text, reply_markup=kb)


async def _verify_channel_member(cfg: dict, uid: int):
    """verify_channel set thakle membership check. Return True/False/None(skip)."""
    ch = (cfg.get("verify_channel") or "").strip()
    if not ch:
        return None
    chat_ref = int(ch) if ch.lstrip("-").isdigit() else ch
    try:
        r = await tg_post("getChatMember", {"chat_id": chat_ref, "user_id": uid})
        if not r.get("ok"):
            logger.warning(f"[Gift] getChatMember failed: {r.get('description')}")
            return None  # bot admin na / channel vul — user-ke atkabo na, log thakbe
        m = r.get("result") or {}
        status = m.get("status")
        if status in ("member", "administrator", "creator"):
            return True
        if status == "restricted":
            return bool(m.get("is_member"))
        return False
    except Exception as e:
        logger.warning(f"[Gift] verify error: {e}")
        return None


async def _gift_confirm(query: dict):
    chat_id = query["message"]["chat"]["id"]
    uid = query["from"]["id"]
    uname = query["from"].get("first_name", "User")
    username = query["from"].get("username", "")
    cfg = await _cfg_get()
    if not cfg.get("enabled", True):
        await send_msg(chat_id, "🎁 Gift game এখন বন্ধ আছে।")
        return
    existing = await _winner_get(uid)
    if existing and existing.get("status") == "delivered":
        await send_msg(chat_id, "🏆 তুমি আগেই Winner হয়ে gift পেয়ে গেছো!")
        return
    if existing and existing.get("status") == "pending":
        # gift ekhn set thakle ekhni deliver try
        if await _deliver_gift(uid, cfg):
            existing["status"] = "delivered"
            existing["delivered_ts"] = int(time.time())
            await _winner_set(existing)
        else:
            await send_msg(chat_id, "🏆 তুমি Winner! Gift ready হলেই inbox-এ auto আসবে।")
        return

    member = await _verify_channel_member(cfg, uid)
    if member is False:
        kb = {"inline_keyboard": [
            [{"text": "🚀 Start করো", "url": cfg.get("join_url") or _DEFAULT_JOIN_URL}],
            [{"text": "✅ Confirm করেছি", "callback_data": "gift_confirm"}],
        ]}
        await send_msg(chat_id,
                       "❌ এখনো Channel-এ join দেখা যাচ্ছে না।\n\n"
                       "আগে bot start করে Channel-এ join + Confirm করো, তারপর আবার button চাপো।",
                       reply_markup=kb)
        return

    rec = {"uid": uid, "name": uname, "username": username,
           "ts": int(time.time()), "status": "pending",
           "verified": member is True}
    await _winner_set(rec)
    try:
        await send_msg(OWNER_ID,
                       f"🏆 <b>Gift Winner!</b>\n👤 {_html.escape(uname)}"
                       f"{(' @' + username) if username else ''} (<code>{uid}</code>)")
    except Exception:
        pass
    if await _deliver_gift(uid, cfg):
        rec["status"] = "delivered"
        rec["delivered_ts"] = int(time.time())
        await _winner_set(rec)
    else:
        await send_msg(chat_id,
                       "🏆 <b>অভিনন্দন! তুমি Winner!</b>\n\n"
                       "🎁 Gift ready হলেই এই inbox-এ auto পাঠিয়ে দেওয়া হবে।")


# ── ADMIN PANEL — gift choose/set ────────────────────────────
def _admin_panel_text(cfg: dict, winners: list) -> str:
    gift = (cfg.get("gift_content") or "").strip()
    pending = sum(1 for w in winners if w.get("status") == "pending")
    delivered = sum(1 for w in winners if w.get("status") == "delivered")
    return (
        "🎁 <b>Gift Game — Admin Panel</b>\n\n"
        f"🔛 Status: <b>{'ON' if cfg.get('enabled', True) else 'OFF'}</b>\n"
        f"🚀 Join link: {cfg.get('join_url') or _DEFAULT_JOIN_URL}\n"
        f"🎁 Gift type: <b>{'Link' if cfg.get('gift_type') == 'link' else 'Text/Code'}</b>\n"
        f"🎁 Gift: {('<code>' + _html.escape(gift[:120]) + '</code>') if gift else '⚠️ এখনো set করা হয়নি (placeholder)'}\n"
        f"✅ Verify channel: {cfg.get('verify_channel') or '— (set নেই, honor confirm)'}\n"
        f"🏆 Winner: {len(winners)} জন (delivered {delivered}, pending {pending})\n\n"
        "👇 Gift choose/set করো:"
    )


def _admin_panel_kb(cfg: dict) -> dict:
    return {"inline_keyboard": [
        [{"text": "🔗 Gift = Link set করো", "callback_data": "giftadm_set_link"}],
        [{"text": "📝 Gift = Text/Code set করো", "callback_data": "giftadm_set_text"}],
        [{"text": "✏️ Gift title set", "callback_data": "giftadm_set_title"},
         {"text": "🚀 Join link change", "callback_data": "giftadm_set_join"}],
        [{"text": "✅ Verify channel set", "callback_data": "giftadm_set_channel"}],
        [{"text": "🏆 Winner list", "callback_data": "giftadm_winners"},
         {"text": ("🔴 Game OFF করো" if cfg.get("enabled", True) else "🟢 Game ON করো"),
          "callback_data": "giftadm_toggle"}],
    ]}


async def handle_gift_admin(msg: dict):
    chat_id = msg["chat"]["id"]
    uid = msg["from"]["id"]
    if not await db_is_owner_or_admin(uid):
        await send_msg(chat_id, "❌ Admin only!")
        return
    # /setgift <content> direct shortcut
    text = (msg.get("text") or "").strip()
    if text.startswith("/setgift"):
        content = text[len("/setgift"):].strip()
        if content:
            cfg = await _cfg_get()
            cfg["gift_content"] = content
            cfg["gift_type"] = "link" if content.startswith(("http://", "https://", "t.me/")) else "text"
            await _cfg_set(cfg)
            sent = await _deliver_pending(cfg)
            await send_msg(chat_id, f"✅ Gift set হয়েছে ({cfg['gift_type']})। Pending winner {sent} জনকে auto পাঠানো হয়েছে।")
            return
    cfg = await _cfg_get()
    winners = await _all_winners()
    await send_msg(chat_id, _admin_panel_text(cfg, winners), reply_markup=_admin_panel_kb(cfg))


_PROMPTS = {
    "gift_link": "🔗 Gift-এর <b>link</b> পাঠাও (https://...):",
    "gift_text": "📝 Gift-এর <b>text/code</b> পাঠাও:",
    "gift_title": "✏️ Gift-এর <b>title</b> পাঠাও (যেমন: 🎁 Premium PDF):",
    "join_url": "🚀 নতুন <b>join link</b> পাঠাও:",
    "verify_channel": "✅ Verify <b>channel</b> পাঠাও (@username বা -100... id)।\nBot-কে ওই channel-এ admin রাখতে হবে। বন্ধ করতে <code>off</code> লিখো:",
}


async def _gift_admin_callback(query: dict, data: str):
    chat_id = query["message"]["chat"]["id"]
    msg_id = query["message"]["message_id"]
    uid = query["from"]["id"]
    if not await db_is_owner_or_admin(uid):
        await send_msg(chat_id, "❌ Admin only!")
        return
    cfg = await _cfg_get()
    if data == "giftadm_toggle":
        cfg["enabled"] = not cfg.get("enabled", True)
        await _cfg_set(cfg)
        winners = await _all_winners()
        await edit_msg(chat_id, msg_id, _admin_panel_text(cfg, winners),
                       reply_markup=_admin_panel_kb(cfg))
        return
    if data == "giftadm_winners":
        winners = await _all_winners()
        if not winners:
            await send_msg(chat_id, "🏆 এখনো কোনো winner নেই।")
            return
        lines = ["🏆 <b>Winner list</b>\n"]
        for i, w in enumerate(winners[-50:], 1):
            lines.append(
                f"{i}. {_html.escape(str(w.get('name', '')))}"
                f"{(' @' + w['username']) if w.get('username') else ''} "
                f"(<code>{w.get('uid')}</code>) — {w.get('status')}")
        await send_msg(chat_id, "\n".join(lines))
        return
    field_map = {
        "giftadm_set_link": "gift_link",
        "giftadm_set_text": "gift_text",
        "giftadm_set_title": "gift_title",
        "giftadm_set_join": "join_url",
        "giftadm_set_channel": "verify_channel",
    }
    field = field_map.get(data)
    if field:
        _GIFT_ADMIN_PENDING[uid] = field
        await send_msg(chat_id, _PROMPTS[field] + "\n\nবাতিল করতে /cancel")


async def handle_gift_pending_text(msg: dict) -> bool:
    """Admin panel theke choose korar por porer text message capture kore."""
    uid = msg["from"]["id"]
    field = _GIFT_ADMIN_PENDING.get(uid)
    if not field or msg["chat"].get("type") != "private":
        return False
    text = (msg.get("text") or "").strip()
    if not text:
        return False
    chat_id = msg["chat"]["id"]
    if text == "/cancel":
        _GIFT_ADMIN_PENDING.pop(uid, None)
        await send_msg(chat_id, "❌ বাতিল করা হয়েছে।")
        return True
    if text.startswith("/"):
        return False  # onno command — pending rekhe command choluk
    if not await db_is_owner_or_admin(uid):
        _GIFT_ADMIN_PENDING.pop(uid, None)
        return False
    _GIFT_ADMIN_PENDING.pop(uid, None)
    cfg = await _cfg_get()
    if field == "gift_link":
        cfg["gift_type"] = "link"
        cfg["gift_content"] = text
    elif field == "gift_text":
        cfg["gift_type"] = "text"
        cfg["gift_content"] = text
    elif field == "gift_title":
        cfg["gift_title"] = text
    elif field == "join_url":
        cfg["join_url"] = text
    elif field == "verify_channel":
        cfg["verify_channel"] = "" if text.lower() == "off" else text
    ok = await _cfg_set(cfg)
    if not ok:
        await send_msg(chat_id, "❌ Save হয়নি, আবার চেষ্টা করো।")
        return True
    extra = ""
    if field in ("gift_link", "gift_text"):
        sent = await _deliver_pending(cfg)
        if sent:
            extra = f"\n🎁 Pending winner {sent} জনকে gift auto পাঠানো হয়েছে।"
    winners = await _all_winners()
    await send_msg(chat_id, "✅ Save হয়েছে!" + extra + "\n\n" + _admin_panel_text(cfg, winners),
                   reply_markup=_admin_panel_kb(cfg))
    return True


async def handle_gift_callback(query: dict) -> bool:
    data = query.get("data", "")
    if data == "gift_confirm":
        await _gift_confirm(query)
        return True
    if data.startswith("giftadm_"):
        await _gift_admin_callback(query, data)
        return True
    return False
