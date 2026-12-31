# ============================================================
# ATLAS BOT — D1 Quiz System (quiz.py)
# Fully independent quiz engine backed by Cloudflare D1.
# Created via /q (CSV upload) → shareable quiz link → multi-question
# Telegram poll-based quiz with leaderboard, history, mistake practice.
#
# This system is TOTALLY SEPARATE from the legacy image/text/pdf →
# MCQ → "Quiz Solve" poll system that lives in app.py (QUIZ_STATE).
# Do not merge them.
# ============================================================

import asyncio
import json
import time
import random
from datetime import datetime
import pytz

from core import (
    logger, sb, sb_exec, OWNER_ID,
    d1_set, d1_get, d1_del, d1_query, d1_select, d1_run,
    tg_post, send_msg, send_rich_msg, edit_msg, send_photo_by_id, send_poll,
    download_tg_file, db_get_settings, notify_owner,
)

_quiz_preview_table_ready = False

async def _ensure_quiz_preview_table():
    """quiz_preview table was referenced but never created via migration —
    caused 'no such table: quiz_preview' D1 errors on every /pre call and
    quiz-start preview lookup. Created lazily on first use, then cached."""
    global _quiz_preview_table_ready
    if _quiz_preview_table_ready:
        return
    try:
        await d1_run("CREATE TABLE IF NOT EXISTS quiz_preview (id INTEGER PRIMARY KEY, file_id TEXT)")
        _quiz_preview_table_ready = True
    except Exception as e:
        logger.warning(f"[D1] _ensure_quiz_preview_table failed: {e}")

# ============================================================
# D1 QUIZ SESSION STATE (in-memory for active D1 quiz play)
# Separate from legacy QUIZ_STATE (image/csv poll quiz) in app.py
# ============================================================
MATRIX_SENDER = None  # set by app.py: async (chat,i,total,q,opts,first_msg_id)->(ok,opt_matrix,msg_id)
EXPLANATION_REGISTRAR = None  # set by app.py: async (poll_id,chat,i,total,exp,reply_id)
QUIZ_SESSIONS = {}  # uid -> quiz session dict
QUIZ_TIMERS = {}    # uid -> asyncio.Task


def _parse_csv_bytes_local(csv_bytes: bytes) -> list:
    """Lazy import to avoid circular dependency with app.py's CSV parser."""
    from app import _parse_csv_bytes
    return _parse_csv_bytes(csv_bytes)


def _gen_session_id_local() -> str:
    from pdf_handler import gen_session_id
    return gen_session_id()

# ============================================================
# QUIZ CREATE / LIST / DELETE
# ============================================================
async def _retry(coro_fn, attempts=3, delay=1.5, label="op"):
    """Runs an async operation with retries (exponential-ish backoff). Raises
    the last exception if all attempts fail. Used to make /q link creation
    resilient to transient network/D1/Telegram-API hiccups instead of
    failing the whole command on a single blip."""
    last_exc = None
    for i in range(attempts):
        try:
            return await coro_fn()
        except Exception as e:
            last_exc = e
            logger.warning(f"[Q-Retry] {label} attempt {i+1}/{attempts} failed: {e}")
            if i < attempts - 1:
                await asyncio.sleep(delay * (i + 1))
    raise last_exc


async def handle_quiz_create(msg: dict):
    """CSV reply করে /q Name\nDescription\nTimer\nShuffle"""
    chat_id = msg["chat"]["id"]
    uid = msg["from"]["id"]
    text = msg.get("text", "")
    reply = msg.get("reply_to_message")

    if not reply or not reply.get("document"):
        await send_msg(chat_id,
            "❌ CSV ফাইলে reply করে <code>/q</code> দাও!\n\n"
            "📝 Format:\n<code>/q Quiz Name\nDescription (একাধিক লাইন/blank line সহ হতে পারে)\nTimer(sec)\nShuffle(Yes/No)</code>\n\n"
            "নিয়ম:\n"
            "1️⃣ প্রথম লাইন: Quiz Name\n"
            "2️⃣ শেষের আগের সবগুলো লাইন (blank line/একাধিক লাইন সহ): Description\n"
            "3️⃣ শেষের দিকের একটা লাইন যেটা শুধু সংখ্যা: Timer (সেকেন্ড)\n"
            "4️⃣ Timer-এর পরের লাইনে Yes/No থাকলে সেটা: Shuffle (না দিলে default No)"
        )
        return

    raw = text.split("/q", 1)[1].strip("\n") if "/q" in text else ""
    all_lines = raw.split("\n")
    # Drop only leading/trailing fully-blank lines (typing artifacts), but
    # KEEP blank lines that fall inside the block (needed for a multi-line
    # description with paragraph breaks, e.g. join-link / website / helpline
    # each separated by an empty line for readability).
    while all_lines and not all_lines[0].strip():
        all_lines.pop(0)
    while all_lines and not all_lines[-1].strip():
        all_lines.pop()

    if len(all_lines) < 3:
        await send_msg(chat_id,
            "❌ কমপক্ষে ৩টা লাইন লাগবে:\n"
            "1️⃣ Name\n2️⃣ Description\n3️⃣ Timer(sec)\n4️⃣ Shuffle(Yes/No) — optional, না দিলে default No")
        return

    name = all_lines[0].strip()

    # Timer detection: walk backward from the end looking for the LAST line
    # that is purely numeric (a phone number inside the description like
    # "wa.me/8801999681290" is not purely numeric due to the URL text around
    # it, so this correctly skips past it). Shuffle, if present, is the one
    # line right after the timer line.
    timer = 15
    timer_idx = None
    shuffle = False
    for i in range(len(all_lines) - 1, 0, -1):
        candidate = all_lines[i].strip()
        if candidate.isdigit():
            timer = int(candidate)
            timer_idx = i
            break
        # A Yes/No line found before any numeric line means the layout is
        # Name/Description/Timer/Shuffle and this IS the shuffle line —
        # keep looking further back for the actual timer.
        if candidate.lower() in ("yes", "no"):
            shuffle = candidate.lower() == "yes"
            continue

    if timer_idx is None:
        # No purely-numeric line found anywhere — fall back to the old
        # behavior (assume line 3 layout) so this never hard-fails.
        timer_idx = min(2, len(all_lines) - 1)
        timer = int(all_lines[timer_idx].strip()) if all_lines[timer_idx].strip().isdigit() else 15

    # Everything between Name (line 0) and the Timer line is Description —
    # this preserves internal blank lines and multiple lines exactly as typed.
    desc = "\n".join(all_lines[1:timer_idx]).strip("\n")

    # Shuffle: the line immediately after Timer, if it says Yes/No.
    if timer_idx + 1 < len(all_lines):
        after = all_lines[timer_idx + 1].strip().lower()
        if after in ("yes", "no"):
            shuffle = after == "yes"

    loading = await send_msg(chat_id, "⏳ CSV পড়া হচ্ছে...")

    quiz_id = "qz_" + _gen_session_id_local()[:8]

    try:
        # Step 1: download CSV — retried, since Telegram file-download can
        # transiently fail on a slow/large file.
        async def _dl():
            return await download_tg_file(reply["document"]["file_id"])
        csv_bytes = await _retry(_dl, attempts=3, label="csv-download")

        mcqs = _parse_csv_bytes_local(csv_bytes)
        if not mcqs:
            await send_msg(chat_id, "❌ CSV-তে কোনো MCQ পাওয়া যায়নি!")
            return

        settings = await db_get_settings()
        tag = settings.get("tag", "")
        exp = settings.get("exp_footer", "")

        questions = []
        for mcq in mcqs:
            ans_map = {"A": 0, "B": 1, "C": 2, "D": 3}
            questions.append({
                "question": mcq["question"],
                "options": mcq["options"],
                "answer_index": ans_map.get(mcq.get("answer", "A"), 0),
                "explanation": mcq.get("explanation", "")
            })

        # Step 2: save to D1 — retried. This is the critical step; once this
        # succeeds the quiz genuinely exists and a link MUST be produced no
        # matter what happens after (see step 3 fallback below).
        async def _save():
            await d1_run(
                "INSERT OR REPLACE INTO quizzes (id, name, description, timer, shuffle, csv_data, tag, exp_footer, created_by) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
                [quiz_id, name, desc, timer, 1 if shuffle else 0, json.dumps(questions), tag, exp, uid]
            )
        await _retry(_save, attempts=4, delay=2, label="d1-save")

        # Step 3: fetch bot username for the deep-link — retried, and if
        # ALL retries fail, falls back to a known hardcoded username instead
        # of aborting. The quiz already exists in D1 at this point (step 2
        # succeeded), so the link MUST still be produced — a getMe hiccup
        # must never leave the user with a quiz that has no way to be shared.
        _FALLBACK_BOT_USERNAME = "atlasQuizProBot"
        try:
            async def _getme():
                return await tg_post("getMe", {})
            bot_info = await _retry(_getme, attempts=3, label="getMe")
            bot_username = bot_info.get("result", {}).get("username") or _FALLBACK_BOT_USERNAME
        except Exception as e:
            logger.error(f"[Q] getMe failed after retries, using fallback username: {e}")
            bot_username = _FALLBACK_BOT_USERNAME

        link = f"https://t.me/{bot_username}?start={quiz_id}"
        web_link = f"https://hamza818483-dotcom.github.io/QuizBot/exam.html?id={quiz_id}"

        # Step 4: send the confirmation — retried too, since the quiz+link
        # are already valid/usable even if this particular message send
        # fails; retry ensures the user actually SEES the link.
        async def _notify():
            await send_msg(chat_id,
                f"✅ <b>Quiz Created!</b>\n\n"
                f"📝 Name: {name}\n\n"
                f"📄 Description: {desc}\n\n"
                f"⏱️ Timer: {timer}s\n\n"
                f"🔀 Shuffle: {'Yes' if shuffle else 'No'}\n\n"
                f"📊 Questions: {len(questions)}\n\n"
                f"🌐 Web Quiz:\n{web_link}\n\n"
                f"🤖 Bot Quiz:\n{link}\n\n"
                f"👆 যে কেউ এই লিংকে ক্লিক করে কুইজ solve করতে পারবে!"
            )
        try:
            await _retry(_notify, attempts=3, label="notify-send")
        except Exception as e:
            # Even if every retry to SEND the message fails, the quiz+link
            # are valid — log this loudly (owner can relay the link
            # manually) rather than silently losing it.
            logger.error(f"[Q] Quiz {quiz_id} created successfully but ALL notify attempts failed: {e}. Link: {link}")
            try:
                await notify_owner(f"⚠️ Quiz {quiz_id} created but user notify failed.\nLink: {link}\nWeb: {web_link}")
            except Exception:
                pass

    except Exception as e:
        logger.error(f"[Q] Error: {e}")
        try:
            await send_msg(chat_id, f"❌ Error (retries exhausted): {e}")
        except Exception:
            pass


async def handle_qlist(msg: dict):
    chat_id = msg["chat"]["id"]
    quizzes = await d1_select("SELECT id, name FROM quizzes ORDER BY created_at ASC")
    if not quizzes:
        await send_msg(chat_id, "❌ কোনো quiz নেই!")
        return
    bot_info = await tg_post("getMe", {})
    bot_username = bot_info.get("result", {}).get("username", "atlasQuizProBot")
    md = "# 📋 All Quizzes\n\n| Quiz | Link |\n| --- | --- |\n"
    fallback = "📋 <b>All Quizzes</b>\n\n"
    for q in quizzes:
        link = f"https://t.me/{bot_username}?start={q['id']}"
        md += f"| {q['name']} | [{q['id']}]({link}) |\n"
        fallback += f"📝 {q['name']}\n🔗 {link}\n\n"
    await send_rich_msg(chat_id, md, fallback_text=fallback)


async def handle_qdel(msg: dict):
    chat_id = msg["chat"]["id"]
    text = msg.get("text", "").strip()
    qid = text.replace("/qdel", "").strip()
    if not qid:
        await send_msg(chat_id, "❌ Usage: /qdel qz_xxx")
        return
    await d1_run("DELETE FROM quizzes WHERE id=?1", [qid])
    await d1_run("DELETE FROM quiz_results WHERE quiz_id=?1", [qid])
    await d1_run("DELETE FROM quiz_leaderboard WHERE quiz_id=?1", [qid])
    await send_msg(chat_id, f"✅ Quiz deleted: {qid}")


async def handle_d1_pre(msg: dict):
    """Quiz Preview Image set/remove"""
    await _ensure_quiz_preview_table()
    chat_id = msg["chat"]["id"]
    text = msg.get("text", "").replace("/pre", "").strip()
    reply = msg.get("reply_to_message")
    if text == "remove":
        await d1_run("DELETE FROM quiz_preview WHERE id=1")
        await send_msg(chat_id, "✅ Preview Image removed!")
    elif reply and reply.get("photo"):
        file_id = reply["photo"][-1]["file_id"]
        await d1_run("INSERT OR REPLACE INTO quiz_preview (id, file_id) VALUES (1, ?1)", [file_id])
        await send_msg(chat_id, "✅ Quiz Preview Image set!")
    else:
        rows = await d1_select("SELECT file_id FROM quiz_preview WHERE id=1")
        if rows and rows[0].get("file_id"):
            await send_msg(chat_id, "🖼️ Preview is set.\n/pre remove to delete")
        else:
            await send_msg(chat_id, "❌ No preview!\nReply to image with /pre")


async def handle_d1_info(msg: dict):
    """D1 quiz system stats"""
    chat_id = msg["chat"]["id"]
    users = await d1_select("SELECT COUNT(*) as c FROM bot_users")
    quizzes = await d1_select("SELECT COUNT(*) as c FROM quizzes")
    attempts = await d1_select("SELECT COUNT(*) as c FROM quiz_results")
    top = await d1_select("SELECT user_name, COUNT(*) as c FROM quiz_results GROUP BY user_id ORDER BY c DESC LIMIT 3")

    txt = "📊 <b>D1 Quiz Stats</b>\n\n"
    txt += f"👥 Total Users: {users[0]['c'] if users else 0}\n"
    txt += f"📝 Total Quizzes: {quizzes[0]['c'] if quizzes else 0}\n"
    txt += f"🎯 Total Attempts: {attempts[0]['c'] if attempts else 0}\n"
    medals = ["🥇", "🥈", "🥉"]
    if top:
        txt += "\n🔝 Top Quiz Solvers:\n"
        for i, r in enumerate(top):
            txt += f"{medals[i] if i < 3 else ''} {r['user_name']} — {r['c']} quizzes\n"
    await send_msg(chat_id, txt)


async def handle_d1_send(msg: dict):
    """Broadcast message to all quiz bot users"""
    chat_id = msg["chat"]["id"]
    uid = msg["from"]["id"]
    reply = msg.get("reply_to_message")
    if not reply:
        await send_msg(chat_id, "❌ Reply to a message with /send")
        return
    reply_msg_id = reply["message_id"]
    users = await d1_select("SELECT user_id FROM bot_users")
    channels = await d1_select("SELECT chat_id FROM channels")
    total_users = len(users)
    total_chs = len(channels)

    kb = {"inline_keyboard": [
        [{"text": f"👥 All Users ({total_users})", "callback_data": f"d1send_users_{uid}"}],
        [{"text": f"📢 All Channels ({total_chs})", "callback_data": f"d1send_chns_{uid}"}],
        [{"text": f"👥+📢 Both ({total_users + total_chs})", "callback_data": f"d1send_both_{uid}"}]
    ]}

    await sb_exec(lambda: sb.table("quiz_sessions").upsert({
        "key": f"d1_send_{uid}",
        "data": json.dumps({"msg_id": reply_msg_id, "chat_id": chat_id}),
        "updated_at": int(time.time())
    }).execute())

    await send_msg(chat_id,
        f"📤 Send This Message To:\n\n"
        f"👥 Total Users: {total_users}\n📢 Total Channels: {total_chs}",
        reply_markup=kb
    )


async def handle_d1_send_cb(query: dict):
    """Broadcast callback handler"""
    data = query["data"]
    chat_id = query["message"]["chat"]["id"]
    uid = query["from"]["id"]

    parts = data.split("_")
    target = parts[1]  # users/chns/both
    orig_uid = int(parts[2])
    if uid != orig_uid:
        return

    row = await sb_exec(lambda: sb.table("quiz_sessions").select("data").eq("key", f"d1_send_{uid}").execute())
    if not row.data:
        return
    info = json.loads(row.data[0]["data"])
    msg_id = info["msg_id"]
    from_chat_id = info["chat_id"]

    sent = 0
    if target in ("users", "both"):
        users = await d1_select("SELECT user_id FROM bot_users")
        for u in users:
            try:
                await tg_post("forwardMessage", {
                    "chat_id": u["user_id"], "from_chat_id": from_chat_id, "message_id": msg_id
                })
                sent += 1
                await asyncio.sleep(0.05)
            except:
                pass
    if target in ("chns", "both"):
        channels = await d1_select("SELECT chat_id FROM channels")
        for ch in channels:
            try:
                await tg_post("forwardMessage", {
                    "chat_id": ch["chat_id"], "from_chat_id": from_chat_id, "message_id": msg_id
                })
                sent += 1
                await asyncio.sleep(0.05)
            except:
                pass

    await sb_exec(lambda: sb.table("quiz_sessions").delete().eq("key", f"d1_send_{uid}").execute())
    await send_msg(chat_id, f"✅ Sent to {sent} recipients!")


async def start_d1_quiz(chat_id: int, quiz_id: str, user: dict, mistake_qs=None, mistake_type=None, fresh: bool = False):
    """Start a quiz from D1 database"""
    uid = user["id"]
    uname = user.get("first_name", "Student")
    _t0 = time.monotonic()
    _loading_id = None
    if fresh and not mistake_qs:
        _lr = await send_msg(chat_id, "⏳ Quiz Solve শুরু হচ্ছে…")
        _loading_id = (_lr.get("result") or {}).get("message_id") if _lr.get("ok") else None
        logger.info(f"[StartLatency] d1quiz first-visible {(time.monotonic()-_t0)*1000:.0f}ms quiz={str(quiz_id)[:8]}")

    # Amir 2027-01-01: fresh link start ignores old DM progress (Q1);
    # only explicit resume button continues where it stopped.
    if fresh and not mistake_qs:
        if uid in QUIZ_TIMERS:
            QUIZ_TIMERS[uid].cancel(); del QUIZ_TIMERS[uid]
        QUIZ_SESSIONS.pop(uid, None)
        await _clear_persisted_quiz_session(uid)
    if not mistake_qs and not fresh:
        _live = QUIZ_SESSIONS.get(uid)
        if (_live and _live.get("quiz_id") == quiz_id
                and 0 < int(_live.get("cur") or 0) < int(_live.get("tot") or 0)):
            if uid in QUIZ_TIMERS:
                QUIZ_TIMERS[uid].cancel(); del QUIZ_TIMERS[uid]
            _live["_stopped"] = False
            _live["_sending_for"] = None
            _live["_advancing"] = None
            _live["chat_id"] = chat_id
            QUIZ_SESSIONS[uid] = _live
            _rr = await send_msg(chat_id, f"▶️ যেখানে থেমেছিলে সেখান থেকেই চলবে — {_live['cur'] + 1}/{_live['tot']} নম্বর প্রশ্ন থেকে।")
            _live["first_msg_id"] = (_rr.get("result") or {}).get("message_id") if _rr.get("ok") else None
            await send_quiz_question(chat_id, _live, force=True)
            return
        # No live session (bot restarted / stopped long ago): persisted
        # snapshot for THIS quiz resumes at its saved cur, score kept.
        try:
            await _ensure_quiz_sessions_live_table()
            _rows = await d1_select(
                "SELECT * FROM quiz_sessions_live WHERE uid=?1 AND quiz_id=?2",
                [uid, quiz_id])
        except Exception:
            _rows = None
        if _rows:
            _row = _rows[0]
            _cur, _tot = int(_row.get("cur") or 0), int(_row.get("tot") or 0)
            if 0 < _cur < _tot:
                _qrows = await d1_select("SELECT * FROM quizzes WHERE id=?1", [quiz_id])
                if _qrows:
                    _qz = _qrows[0]
                    _questions = json.loads(_qz["csv_data"])
                    if len(_questions) == _tot and not _qz.get("shuffle"):
                        _settings = await db_get_settings()
                        _session = {
                            "quiz_id": quiz_id, "name": _qz.get("name", "Quiz"),
                            "desc": _qz.get("description", ""),
                            "questions": _questions, "cur": _cur, "tot": _tot,
                            "right": _row.get("right_count") or 0,
                            "wrong": _row.get("wrong_count") or 0,
                            "skip": _row.get("skip_count") or 0,
                            "timer": _row.get("timer") or 15,
                            "tag": _settings.get("tag", ""),
                            "exp": _settings.get("exp_footer", ""),
                            "chat_id": chat_id, "uname": uname, "uid": uid,
                            "pid": None, "cor": None,
                            "q_results": [{"index": i, "type": None} for i in range(_cur)],
                            "is_mistake": False,
                        }
                        QUIZ_SESSIONS[uid] = _session
                        _rr = await send_msg(chat_id, f"▶️ যেখানে থেমেছিলে সেখান থেকেই চলবে — {_cur + 1}/{_tot} নম্বর প্রশ্ন থেকে।")
                        _session["first_msg_id"] = (_rr.get("result") or {}).get("message_id") if _rr.get("ok") else None
                        await send_quiz_question(chat_id, _session, force=True)
                        return

    if mistake_qs:
        questions = mistake_qs
        quiz = {"timer": 15, "tag": "", "exp_footer": "", "name": "Practice", "description": ""}
        row = await sb_exec(lambda: sb.table("quiz_sessions").select("data").eq("key", f"d1_otag_{uid}").execute())
        if row.data:
            orig = json.loads(row.data[0]["data"])
            quiz["timer"] = orig.get("timer", 15)
            quiz["tag"] = orig.get("tag", "")
            quiz["exp_footer"] = orig.get("exp", "")
            quiz["name"] = orig.get("name", "Practice")
    else:
        rows = await d1_select("SELECT * FROM quizzes WHERE id=?1", [quiz_id])
        if not rows:
            # Supabase backup থেকে restore
            try:
                import httpx as _hx, os as _os
                _sb_url = _os.environ.get("SUPABASE_URL","")
                _sb_key = _os.environ.get("SUPABASE_KEY","")
                if _sb_url and _sb_key:
                    async with _hx.AsyncClient(timeout=10) as _c:
                        _r = await _c.get(f"{_sb_url}/rest/v1/quiz_backups",
                            headers={"apikey":_sb_key,"Authorization":f"Bearer {_sb_key}"},
                            params={"quiz_id":f"eq.{quiz_id}","select":"*"})
                    _b = _r.json()
                    if _b and _b[0]:
                        _bk = _b[0]
                        await d1_run(
                            "INSERT OR REPLACE INTO quizzes (id,name,description,timer,shuffle,csv_data,tag,exp_footer,created_by) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9)",
                            [quiz_id,_bk["name"],"",30,0,json.dumps(_bk["questions"]),"","",0]
                        )
                        rows = await d1_select("SELECT * FROM quizzes WHERE id=?1",[quiz_id])
            except Exception as _e:
                logger.warning(f"[quiz] Supabase restore: {_e}")
        if not rows:
            await send_msg(chat_id, "❌ কুইজ পাওয়া যায়নি! Link টা সঠিক কিনা দেখো।")
            return
        quiz = rows[0]
        questions = json.loads(quiz["csv_data"])
        if quiz.get("shuffle"):
            import copy
            questions = copy.deepcopy(questions)
            random.shuffle(questions)
            for q in questions:
                correct_opt = q["options"][q["answer_index"]]
                random.shuffle(q["options"])
                q["answer_index"] = q["options"].index(correct_opt)

        await sb_exec(lambda: sb.table("quiz_sessions").upsert({
            "key": f"d1_otag_{uid}",
            "data": json.dumps({
                "timer": quiz.get("timer", 15), "tag": quiz.get("tag", ""),
                "exp": quiz.get("exp_footer", ""), "name": quiz.get("name", "")
            }),
            "updated_at": int(time.time())
        }).execute())

    # tag/exp_footer live global settings theke prottekbar play korar somoy nea
    # hoy - quiz creation-er somoy stored value ke priority na diye, karon
    # /tagQ ba /expQ diye admin je kono somoy global tag/footer change korte
    # pare, ar purono (age-e create kora) quiz-gulo-o sathe sathe notun
    # tag/footer pawa uchit, sudhu notun quiz-e na (etai chilo asol bug: shob
    # jaygay apply hoto na karon purono quiz nijer frozen tag/footer babohar
    # korto).
    _live_settings = await db_get_settings()
    _live_tag = _live_settings.get("tag", "")
    _live_exp = _live_settings.get("exp_footer", "")

    session = {
        "quiz_id": (quiz_id + "mp") if mistake_qs else quiz_id,
        "name": quiz.get("name", "Quiz") + (" — Practice" if mistake_qs else ""),
        "desc": quiz.get("description", ""),
        "questions": questions,
        "cur": 0,
        "tot": len(questions),
        "right": 0,
        "wrong": 0,
        "skip": 0,
        "timer": quiz.get("timer", 15) if isinstance(quiz.get("timer"), int) else int(quiz.get("timer", 15)),
        "tag": _live_tag,
        "exp": _live_exp,
        "chat_id": chat_id,
        "uname": uname,
        "uid": uid,
        "pid": None,
        "cor": None,
        "q_results": [],
        "is_mistake": bool(mistake_qs)
    }

    QUIZ_SESSIONS[uid] = session

    if mistake_qs:
        intro = f"📝 {session['name']}\n"
        if mistake_type == "wrong":
            intro += f"❌ Wrong Questions: {len(questions)}\n"
        else:
            intro += f"❌ Wrong+Skip: {len(questions)}\n"
        intro += "🔄 Practice"
        r_first = await send_msg(chat_id, intro)
    else:
        await _ensure_quiz_preview_table()
        preview = await d1_select("SELECT file_id FROM quiz_preview WHERE id=1")
        _SEP = "─" * 20
        info_text = (
            f"📝 {session['name']}\n"
            f"{_SEP}\n"
            f"📄 {session['desc']}\n"
            f"{_SEP}\n"
            f"⏱️ Timer: {session['timer']}s\n"
            f"{_SEP}\n"
            f"📊 Questions: {session['tot']}"
        )
        if _loading_id:
            await edit_msg(chat_id, _loading_id, info_text)
            r_first = {"ok": True, "result": {"message_id": _loading_id}}
        elif preview and preview[0].get("file_id"):
            r_first = await send_photo_by_id(chat_id, preview[0]["file_id"], info_text)
        else:
            r_first = await send_msg(chat_id, info_text)

    # Quiz poll gulo ei prothom (intro/info) message-ke reply hisebe dhore
    # rakhbe - countdown "3...2...1..." messages er sathe kono somporko nei,
    # segulo shudhu visual countdown, reply target hisebe use kora uchit na
    # (age last "1..." message-e reply hoto, jeta bhul chilo).
    if r_first and r_first.get("ok"):
        session["first_msg_id"] = r_first.get("result", {}).get("message_id")
        QUIZ_SESSIONS[uid] = session

    await send_quiz_question(chat_id, session)


_quiz_sessions_table_ready = False


async def _ensure_quiz_sessions_live_table():
    """quiz_sessions_live: lightweight persisted snapshot of an in-progress
    quiz (QUIZ_SESSIONS entry), written after every question is sent so a
    mid-quiz bot restart can resume the user exactly where they left off
    instead of silently losing their session. Created lazily on first use."""
    global _quiz_sessions_table_ready
    if _quiz_sessions_table_ready:
        return
    try:
        await d1_run(
            "CREATE TABLE IF NOT EXISTS quiz_sessions_live "
            "(uid INTEGER PRIMARY KEY, chat_id INTEGER, quiz_id TEXT, cur INTEGER, "
            "tot INTEGER, right_count INTEGER, wrong_count INTEGER, skip_count INTEGER, "
            "pid TEXT, cor INTEGER, timer INTEGER, updated_at INTEGER)"
        )
        _quiz_sessions_table_ready = True
    except Exception as e:
        logger.warning(f"[Quiz] _ensure_quiz_sessions_live_table failed: {e}")


async def _persist_quiz_session(session: dict):
    """Best-effort snapshot save — never blocks/raises into the main quiz
    flow if it fails (D1 or Supabase hiccup here must not interrupt a live
    quiz the user is actively answering). Dual-write to D1 + Supabase so a
    D1 outage happening at the exact moment of a bot restart doesn't also
    wipe the resume snapshot — same pattern as the quizzes table itself."""
    payload = {
        "uid": session["uid"], "chat_id": session["chat_id"], "quiz_id": session["quiz_id"],
        "cur": session["cur"], "tot": session["tot"], "right_count": session["right"],
        "wrong_count": session["wrong"], "skip_count": session["skip"],
        "pid": session.get("pid"), "cor": session.get("cor"), "timer": session["timer"],
        "updated_at": int(time.time()),
    }
    try:
        await _ensure_quiz_sessions_live_table()
        await d1_run(
            "INSERT OR REPLACE INTO quiz_sessions_live "
            "(uid, chat_id, quiz_id, cur, tot, right_count, wrong_count, skip_count, pid, cor, timer, updated_at) "
            "VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12)",
            [payload["uid"], payload["chat_id"], payload["quiz_id"], payload["cur"],
             payload["tot"], payload["right_count"], payload["wrong_count"], payload["skip_count"],
             payload["pid"], payload["cor"], payload["timer"], payload["updated_at"]]
        )
    except Exception as e:
        logger.warning(f"[Quiz] D1 session persist failed: {e}")
    try:
        await sb_exec(lambda: sb.table("quiz_sessions_live_backup").upsert(payload).execute())
    except Exception as e:
        logger.warning(f"[Quiz] Supabase session persist failed (non-fatal, quiz continues in-memory): {e}")


async def _clear_persisted_quiz_session(uid: int):
    """Called when a quiz finishes normally — the persisted snapshot is no
    longer needed and must not trigger a resume on the next restart."""
    try:
        await d1_run("DELETE FROM quiz_sessions_live WHERE uid=?1", [uid])
    except Exception as e:
        logger.warning(f"[Quiz] D1 session clear failed (non-fatal): {e}")
    try:
        await sb_exec(lambda: sb.table("quiz_sessions_live_backup").delete().eq("uid", uid).execute())
    except Exception as e:
        logger.warning(f"[Quiz] Supabase session clear failed (non-fatal): {e}")


async def resume_live_quiz_sessions():
    """Called once on bot startup. Finds any quiz_sessions_live rows left
    over from a mid-quiz bot restart/crash and resumes each one: reloads the
    quiz's question list (via start_d1_quiz's own D1->Supabase fallback
    logic is not reused here directly since we already know cur/score — we
    just need the questions array), rebuilds the in-memory QUIZ_SESSIONS
    entry with the saved progress, tells the user what happened, and sends
    a FRESH poll for the question they were on (the old poll_id from before
    the restart is dead — Telegram won't deliver answers for it anymore, so
    a new poll must be sent for the same question index rather than trying
    to somehow un-expire the old one)."""
    try:
        await _ensure_quiz_sessions_live_table()
        rows = await d1_select("SELECT * FROM quiz_sessions_live")
    except Exception as e:
        logger.warning(f"[Quiz] resume_live_quiz_sessions: D1 read failed, trying Supabase: {e}")
        rows = None

    if not rows:
        # D1 unreachable or empty — check Supabase backup too. If D1 was
        # simply empty (no crash happened) this correctly finds nothing
        # either and does nothing further.
        try:
            _sbr = await sb_exec(lambda: sb.table("quiz_sessions_live_backup").select("uid,chat_id,quiz_id,cur,tot,right_count,wrong_count,skip_count,timer").limit(500).execute())
            if _sbr and _sbr.data:
                rows = [
                    {"uid": r["uid"], "chat_id": r["chat_id"], "quiz_id": r["quiz_id"],
                     "cur": r["cur"], "tot": r["tot"], "right_count": r["right_count"],
                     "wrong_count": r["wrong_count"], "skip_count": r["skip_count"],
                     "timer": r.get("timer") or 15}
                    for r in _sbr.data
                ]
        except Exception as e2:
            logger.warning(f"[Quiz] resume_live_quiz_sessions: Supabase read also failed: {e2}")

    if not rows:
        return
    logger.info(f"[Quiz] Found {len(rows)} in-progress quiz session(s) from before restart — resuming")
    for row in rows:
        try:
            uid = row["uid"]
            chat_id = row["chat_id"]
            quiz_id = row["quiz_id"]
            base_quiz_id = quiz_id[:-2] if quiz_id.endswith("mp") else quiz_id

            qrows = await d1_select("SELECT * FROM quizzes WHERE id=?1", [base_quiz_id])
            if not qrows:
                logger.warning(f"[Quiz] Resume: quiz {base_quiz_id} not found anywhere (D1+Supabase) — dropping stale session for uid={uid}")
                await d1_run("DELETE FROM quiz_sessions_live WHERE uid=?1", [uid])
                continue
            qz = qrows[0]
            questions = json.loads(qz["csv_data"])

            session = {
                "quiz_id": quiz_id,
                "name": qz.get("name", "Quiz"),
                "desc": qz.get("description", ""),
                "questions": questions,
                "cur": row["cur"],
                "tot": row["tot"],
                "right": row["right_count"],
                "wrong": row["wrong_count"],
                "skip": row["skip_count"],
                "timer": row["timer"] or 15,
                "tag": qz.get("tag", ""),
                "exp": qz.get("exp_footer", ""),
                "chat_id": chat_id,
                "uname": "Student",
                "uid": uid,
                "pid": None,
                "cor": None,
                "q_results": [{"index": i, "type": None} for i in range(row["cur"])],
                "is_mistake": quiz_id.endswith("mp"),
            }
            QUIZ_SESSIONS[uid] = session

            if session["cur"] >= session["tot"]:
                # Was already on the last question when restart happened —
                # just finish it out cleanly instead of resuming a poll.
                await finish_d1_quiz(session)
                continue

            await send_msg(chat_id, "🔄 Bot restart হয়েছিল — তোমার আগের কুইজ যেখানে ছিল সেখান থেকেই আবার শুরু হচ্ছে...")
            await send_quiz_question(chat_id, session, force=True)
        except Exception as e:
            logger.error(f"[Quiz] Failed to resume session for row {row}: {e}")


async def send_quiz_question(chat_id: int, session: dict, force: bool = False):
    """Send the current quiz question as a poll.
    force=True (used by the real user-answer path) always proceeds, even if
    the timeout path had already claimed the guard for this question - a
    genuine answer must never be silently dropped just because a timeout
    task raced it. force=False (timeout path) still respects the guard so
    two auto-timeouts can't double-send."""
    logger.info(f"[Quiz][TRACE] send_quiz_question ENTER uid={session.get('uid')} cur={session.get('cur')} force={force}")
    if session["cur"] >= session["tot"]:
        await finish_d1_quiz(session)
        return

    # ── Race guard: prevent duplicate sendPoll if two auto/timeout paths
    # both try to advance to the same question at once. The real answer
    # path (force=True) always bypasses this so it can never get stuck. ──
    uid = session["uid"]
    guard_key = (uid, session["cur"])
    live = QUIZ_SESSIONS.get(uid)
    if not force and live is not None and live.get("_sending_for") == guard_key:
        return
    if live is not None:
        live["_sending_for"] = guard_key
        QUIZ_SESSIONS[uid] = live
    session["_sending_for"] = guard_key

    q = session["questions"][session["cur"]]
    session["q_results"].append({"index": session["cur"], "type": None})

    tag_part = f"{session['tag']}\n\n" if session["tag"] else ""
    q_text = f"{tag_part}({session['cur'] + 1}/{session['tot']}) {q.get('question', '?')}"[:300]
    exp = q.get("explanation", "")
    if session["exp"]:
        exp = f"{exp}\n{session['exp']}"
    exp = exp[:200]

    opts = list(q.get("options", []))[:5]
    ans_idx = min(q.get("answer_index", 0), len(opts) - 1) if opts else 0
    _matrix_msg_id = None
    if MATRIX_SENDER:
        try:
            _rich_ok, _opt_matrix, _matrix_msg_id = await MATRIX_SENDER(
                chat_id, session["cur"], session["tot"], q.get("question", ""), opts,
                first_msg_id=session.get("first_msg_id"))
            if _rich_ok:
                q_text = f"({session['cur'] + 1}/{session['tot']}) উপরের প্রশ্নের সঠিক উত্তর কোনটি?"
                if _opt_matrix:
                    opts = [chr(65 + j) for j in range(len(opts))]
            else:
                _matrix_msg_id = None
        except Exception as _me:
            logger.warning(f"[Quiz] matrix sender failed: {_me}")
            _matrix_msg_id = None

    try:
        poll_r = await send_poll(
            chat_id, q_text, [o[:100] for o in opts], ans_idx,
            explanation=exp, is_anonymous=False, open_period=session["timer"] + 5,
            reply_to_message_id=(_matrix_msg_id or session.get("first_msg_id"))
        )
    except Exception as e:
        # sendPoll ke exception dhoreche (network blip etc) - guard clear kore
        # dite hobe, nahole retry-o eki guard e atke thakbe (permanent stall)
        logger.error(f"[Quiz] send_poll raised q{session['cur']+1}/{session['tot']}: {e}")
        live = QUIZ_SESSIONS.get(uid)
        if live is not None:
            live["_sending_for"] = None
            QUIZ_SESSIONS[uid] = live
        session["_sending_for"] = None
        poll_r = {"ok": False, "description": str(e)}

    if poll_r.get("ok"):
        logger.info(f"[Quiz][TRACE] send_poll OK uid={session.get('uid')} cur={session.get('cur')}")
        poll_id = poll_r["result"].get("poll", {}).get("id", "")
        if EXPLANATION_REGISTRAR:
            try:
                asyncio.create_task(EXPLANATION_REGISTRAR(
                    poll_id, chat_id, session["cur"], session["tot"],
                    q.get("explanation", ""),
                    (poll_r.get("result") or {}).get("message_id")))
            except Exception:
                pass
        session["_prev_pid"] = session.get("pid")
        session["pid"] = poll_id
        session["cor"] = ans_idx
        session["_sending_for"] = None
        QUIZ_SESSIONS[session["uid"]] = session
        asyncio.create_task(_persist_quiz_session(session))

        # Timer: auto-skip after timer expires. NOTE: must wait LONGER than the
        # poll's own open_period (timer+5) so this never fires while the poll
        # can still legitimately receive an answer -- firing earlier (history:
        # commit 0276fda, timer+2 vs open_period timer+5) caused a race where a
        # real, on-time answer arrived just after the session had already moved
        # on via timeout, producing a pid mismatch and a permanently stalled
        # quiz. Keep a full 1s safety margin past open_period (timer+6).
        async def _quiz_timeout():
            await asyncio.sleep(session["timer"] + 6)
            s = QUIZ_SESSIONS.get(session["uid"])
            if not s or s.get("_stopped") or s["pid"] != poll_id or s["cur"] != session["cur"]:
                return
            # Auto-advance — skip হিসেবে count করো
            for qr in s["q_results"]:
                if qr["index"] == s["cur"] and qr["type"] is None:
                    qr["type"] = "skip"
                    break
            s["skip"] += 1
            s["cur"] += 1
            QUIZ_SESSIONS[s["uid"]] = s
            if s["cur"] >= s["tot"]:
                await finish_d1_quiz(s)
            else:
                await send_quiz_question(chat_id, s)
        if session["uid"] in QUIZ_TIMERS:
            QUIZ_TIMERS[session["uid"]].cancel()
        QUIZ_TIMERS[session["uid"]] = asyncio.create_task(_quiz_timeout())
    else:
        # sendPoll fail hole quiz silently atke thakto (auto-next asto na) -
        # ei question skip kore porerta te auto-advance koro
        logger.error(f"[Quiz] sendPoll failed q{session['cur']+1}/{session['tot']}: "
                     f"{poll_r.get('description') or poll_r.get('error')}")
        for qr in session["q_results"]:
            if qr["index"] == session["cur"]:
                qr["type"] = "skip"
                break
        session["skip"] += 1
        session["cur"] += 1
        session["_sending_for"] = None
        QUIZ_SESSIONS[session["uid"]] = session
        if session["cur"] >= session["tot"]:
            await finish_d1_quiz(session)
        else:
            await asyncio.sleep(0.5)
            await send_quiz_question(chat_id, session)


async def handle_quiz_poll_answer(pa: dict):
    """Handle poll answer for D1 quiz system"""
    logger.info(f"[Quiz][TRACE] handle_quiz_poll_answer CALLED raw={pa}")
    uid = pa.get("user", {}).get("id")
    logger.info(f"[Quiz][TRACE] handle_quiz_poll_answer ENTER uid={uid} poll_id={pa.get('poll_id')} option_ids={pa.get('option_ids')}")
    logger.info(f"[Quiz] poll_answer received uid={uid} poll_id={pa.get('poll_id')} in_sessions={uid in QUIZ_SESSIONS if uid else False}")
    if not uid or uid not in QUIZ_SESSIONS:
        logger.info(f"[Quiz][TRACE] EXIT early - uid not in QUIZ_SESSIONS uid={uid}")
        return

    session = QUIZ_SESSIONS[uid]
    if session.get("_stopped"):
        logger.info(f"[Quiz] poll_answer ignored, quiz stopped uid={uid}")
        return

    poll_id = pa.get("poll_id", "")
    if session.get("pid") != poll_id:
        # Usually a late/stale answer for an already-passed question. But if
        # this pid was actually the CURRENT question's pid a moment ago (i.e.
        # session["pid"] genuinely lagged/never got set due to a race), the
        # user's real answer would otherwise be dropped with no recovery —
        # unlike the legacy qs_get quiz path, which already force-advances
        # on stall. Mirror that: snapshot state, wait briefly, and only if
        # NOTHING else has advanced the session in the meantime, treat this
        # as the real answer and force-advance so the quiz never gets stuck.
        logger.info(f"[Quiz] pid mismatch uid={uid} got={poll_id} expected={session.get('pid')} cur={session.get('cur')}")
        _snap_cur = session.get("cur")
        _snap_pid = session.get("pid")
        _opt_ids = pa.get("option_ids", [])

        async def _stall_recovery():
            await asyncio.sleep(0.5)
            s2 = QUIZ_SESSIONS.get(uid)
            if not s2 or s2.get("_stopped") or s2.get("cur") != _snap_cur or s2.get("pid") != _snap_pid:
                return  # already advanced normally, or quiz was stopped meanwhile
            logger.warning(f"[Quiz] Force-recovering stalled D1 quiz uid={uid} cur={_snap_cur}")
            q_result = None
            for qr in s2["q_results"]:
                if qr["index"] == s2["cur"]:
                    q_result = qr
                    break
            if q_result:
                if not _opt_ids:
                    q_result["type"] = "skip"
                elif _opt_ids[0] == s2["cor"]:
                    q_result["type"] = "right"
                else:
                    q_result["type"] = "wrong"
            if not _opt_ids:
                s2["skip"] += 1
            elif _opt_ids[0] == s2["cor"]:
                s2["right"] += 1
            else:
                s2["wrong"] += 1
            s2["cur"] += 1
            s2["_sending_for"] = None
            s2["_advancing"] = None
            if uid in QUIZ_TIMERS:
                QUIZ_TIMERS[uid].cancel()
            QUIZ_SESSIONS[uid] = s2
            if s2["cur"] >= s2["tot"]:
                await finish_d1_quiz(s2)
            else:
                await send_quiz_question(s2["chat_id"], s2, force=True)

        asyncio.create_task(_stall_recovery())
        return

    # Claim this advance so a concurrent _stall_recovery task for the same
    # (uid, cur) from a *previous* mismatch can't also advance in parallel.
    advance_key = ("answer_advance", uid, session["cur"])
    if session.get("_advancing") not in (None, advance_key) and session.get("_advancing")[2] == session["cur"]:
        logger.info(f"[Quiz][TRACE] answer dropped - advance already claimed uid={uid} cur={session['cur']}")
        return
    session["_advancing"] = advance_key
    QUIZ_SESSIONS[uid] = session

    option_ids = pa.get("option_ids", [])
    q_result = None
    for qr in session["q_results"]:
        if qr["index"] == session["cur"]:
            q_result = qr
            break

    if q_result:
        if not option_ids:
            q_result["type"] = "skip"
        elif option_ids[0] == session["cor"]:
            q_result["type"] = "right"
        else:
            q_result["type"] = "wrong"

    if not option_ids:
        session["skip"] += 1
    elif option_ids[0] == session["cor"]:
        session["right"] += 1
    else:
        session["wrong"] += 1

    session["cur"] += 1
    # user answer ashle leftover kono guard thakle clear kore dao,
    # nahole eibar-er advance stale guard e atke jete pare
    session["_sending_for"] = None
    session["_advancing"] = None

    if uid in QUIZ_TIMERS:
        QUIZ_TIMERS[uid].cancel()

    logger.info(f"[Quiz][TRACE] about to advance uid={uid} new_cur={session['cur']}/{session['tot']}")
    try:
        if session["cur"] >= session["tot"]:
            await finish_d1_quiz(session)
        else:
            await send_quiz_question(session["chat_id"], session, force=True)
        logger.info(f"[Quiz][TRACE] advance call completed uid={uid}")
    except Exception as e:
        logger.error(f"[Quiz] advance failed q{session['cur']}/{session['tot']}: {e}")
        try:
            await asyncio.sleep(0.7)
            if session["cur"] >= session["tot"]:
                await finish_d1_quiz(session)
            else:
                await send_quiz_question(session["chat_id"], session, force=True)
        except Exception as e2:
            logger.error(f"[Quiz] retry also failed q{session['cur']}/{session['tot']}: {e2}")
            session["skip"] += 1
            session["cur"] += 1
            QUIZ_SESSIONS[uid] = session
            if session["cur"] >= session["tot"]:
                await finish_d1_quiz(session)
            else:
                await asyncio.sleep(0.5)
                await send_quiz_question(session["chat_id"], session, force=True)


async def handle_quiz_next(uid: int):
    """Handle Next button click — skip question"""
    session = QUIZ_SESSIONS.get(uid)
    if not session:
        return

    # টাইমআউট মেসেজ (⏱️ সময় শেষ! + Next button) মুছে ফেলো
    if session.get("timeout_msg_id"):
        await tg_post("deleteMessage", {
            "chat_id": session["chat_id"],
            "message_id": session["timeout_msg_id"]
        })
        session["timeout_msg_id"] = None

    q_result = None
    for qr in session["q_results"]:
        if qr["index"] == session["cur"]:
            q_result = qr
            break
    if q_result:
        q_result["type"] = "skip"

    session["skip"] += 1
    session["cur"] += 1

    if uid in QUIZ_TIMERS:
        QUIZ_TIMERS[uid].cancel()

    try:
        if session["cur"] >= session["tot"]:
            await finish_d1_quiz(session)
        else:
            await send_quiz_question(session["chat_id"], session, force=True)
    except Exception as e:
        logger.error(f"[Quiz] advance failed q{session['cur']}/{session['tot']}: {e}")
        try:
            await asyncio.sleep(0.7)
            if session["cur"] >= session["tot"]:
                await finish_d1_quiz(session)
            else:
                await send_quiz_question(session["chat_id"], session, force=True)
        except Exception as e2:
            logger.error(f"[Quiz] retry also failed q{session['cur']}/{session['tot']}: {e2}")
            session["skip"] += 1
            session["cur"] += 1
            QUIZ_SESSIONS[uid] = session
            if session["cur"] >= session["tot"]:
                await finish_d1_quiz(session)
            else:
                await asyncio.sleep(0.5)
                await send_quiz_question(session["chat_id"], session, force=True)


async def stop_quiz_for_user(uid: int) -> bool:
    """/stopquiz (or bare 'stopquiz' text) — pause a running D1 quiz for this
    user and show a Resume button. Returns True if a quiz was actually
    running and got paused, False if there was nothing to stop."""
    session = QUIZ_SESSIONS.get(uid)
    if not session or session.get("_stopped"):
        return False

    if uid in QUIZ_TIMERS:
        QUIZ_TIMERS[uid].cancel()
        del QUIZ_TIMERS[uid]

    # চলতি poll_id ছোড়া রাখলে stopped অবস্থাতেও কেউ উত্তর দিলে সেটা যেন
    # গোনা না হয় — pid clear করে দাও, handle_quiz_poll_answer তখন mismatch
    # পেয়ে সাইলেন্টলি ignore করবে (কোনো force-advance হবে না কারণ session
    # আর QUIZ_SESSIONS-এ live guard মেলাবে না)।
    session["_stopped"] = True
    session["_sending_for"] = None
    session["_advancing"] = None
    QUIZ_SESSIONS[uid] = session
    asyncio.create_task(_persist_quiz_session(session))

    await tg_post("sendMessage", {
        "chat_id": session["chat_id"],
        "text": f"⏸️ Quiz থামানো হয়েছে। আবার শুরু করলে {session['cur'] + 1}/{session['tot']} নম্বর প্রশ্ন থেকে চলবে।",
        "reply_markup": {
            "inline_keyboard": [[
                {"text": "▶️ Resume Quiz", "callback_data": f"quizresume_{uid}"}
            ]]
        }
    })
    return True


async def resume_quiz_for_user(uid: int, chat_id: int):
    """Resume a previously /stopquiz-paused D1 quiz from where it left off."""
    session = QUIZ_SESSIONS.get(uid)
    if not session or not session.get("_stopped"):
        return False
    session["_stopped"] = False
    QUIZ_SESSIONS[uid] = session
    await send_quiz_question(chat_id, session, force=True)
    return True


async def finish_d1_quiz(session: dict):
    """Quiz finish — show results, save to D1"""
    uid = session["uid"]
    chat_id = session["chat_id"]
    QUIZ_SESSIONS.pop(uid, None)
    QUIZ_TIMERS.pop(uid, None)
    asyncio.create_task(_clear_persisted_quiz_session(uid))

    tot = session["tot"]
    right = session["right"]
    wrong = session["wrong"]
    skip = session["skip"]
    name = session["name"]
    uname = session["uname"]
    quiz_id = session["quiz_id"]
    score = f"{right}/{tot}"
    pct = round(right / tot * 100) if tot else 0

    # Save result to D1
    try:
        cnt = await d1_select(
            "SELECT COUNT(*) as cnt FROM quiz_results WHERE user_id=?1 AND quiz_id=?2",
            [uid, quiz_id]
        )
        attempt = (cnt[0]["cnt"] if cnt else 0) + 1

        # RELIABILITY: this INSERT is the one thing that makes "Practice
        # (Wrong only/Wrong+Skip)" work later — a single transient network
        # hiccup here used to permanently break mistake-practice for this
        # attempt with zero visibility. Retry a couple of times before
        # giving up, since the summary message gets sent either way.
        _ok = False
        result_id = None
        for _attempt_n in range(3):
            _ok, result_id = await d1_run(
                "INSERT INTO quiz_results (user_id, user_name, quiz_id, right_count, wrong_count, skip_count, total, score, attempt) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
                [uid, uname, quiz_id, right, wrong, skip, tot, score, attempt],
                return_id=True
            )
            if _ok:
                break
            logger.warning(f"[Quiz] quiz_results insert attempt {_attempt_n+1}/3 failed, retrying...")
            await asyncio.sleep(0.6 * (_attempt_n + 1))
        if not _ok:
            # D1 unreachable after 3 retries — fall back to Supabase directly
            # so the result/score is not lost even if D1 (Cloudflare) is
            # fully down. Same table shape as quiz_results, via the sb client.
            try:
                await sb_exec(lambda: sb.table("quiz_results_backup").insert({
                    "user_id": uid, "user_name": uname, "quiz_id": quiz_id,
                    "right_count": right, "wrong_count": wrong, "skip_count": skip,
                    "total": tot, "score": score, "attempt": attempt,
                    "created_at": int(time.time()),
                }).execute())
                logger.warning(f"[Quiz] quiz_results D1 failed for user={uid} quiz={quiz_id} — saved to Supabase backup instead")
            except Exception as _be:
                logger.error(f"[Quiz] quiz_results insert FAILED after 3 D1 attempts AND Supabase backup for user={uid} quiz={quiz_id}: {_be} — mistake-practice will show 'No previous attempt found' for this run")

        # Fallback: if meta.last_row_id unavailable, look it up via a fresh SELECT
        if not result_id:
            rid_rows = await d1_select(
                "SELECT id FROM quiz_results WHERE user_id=?1 AND quiz_id=?2 AND attempt=?3 ORDER BY id DESC LIMIT 1",
                [uid, quiz_id, attempt]
            )
            result_id = rid_rows[0]["id"] if rid_rows else None

        # Save per-question results — this is what "Practice (Wrong only /
        # Wrong+Skip)" reads back later, so a silently-failed row here means
        # the button shows the correct count (from session, in-memory) but
        # the practice quiz itself comes up short. Retry any row that fails,
        # then verify the final count matches what should have been saved;
        # log loudly if some are still missing so it's visible in logs.
        if result_id:
            expected = [qr for qr in session.get("q_results", []) if qr.get("type")]
            failed = []
            for qr in expected:
                ok_ins, _ = await d1_run(
                    "INSERT INTO quiz_question_results (result_id, question_index, result_type, quiz_id, user_id) VALUES (?1, ?2, ?3, ?4, ?5)",
                    [result_id, qr["index"], qr["type"], quiz_id, uid],
                    return_id=True
                )
                if not ok_ins:
                    failed.append(qr)
            for qr in failed[:]:
                ok_ins, _ = await d1_run(
                    "INSERT INTO quiz_question_results (result_id, question_index, result_type, quiz_id, user_id) VALUES (?1, ?2, ?3, ?4, ?5)",
                    [result_id, qr["index"], qr["type"], quiz_id, uid],
                    return_id=True
                )
                if ok_ins:
                    failed.remove(qr)
            if failed:
                logger.error(
                    f"[Quiz] {len(failed)}/{len(expected)} quiz_question_results rows FAILED to save "
                    f"for result_id={result_id} user={uid} quiz={quiz_id} — mistake-practice button "
                    f"count will be higher than actual replayable questions for this attempt"
                )

        # Update leaderboard
        existing = await d1_select(
            "SELECT right_count FROM quiz_leaderboard WHERE quiz_id=?1 AND user_id=?2",
            [quiz_id, uid]
        )
        if existing:
            if right > existing[0]["right_count"]:
                await d1_run(
                    "UPDATE quiz_leaderboard SET user_name=?1, score=?2, right_count=?3, total=?4, updated_at=?5 WHERE quiz_id=?6 AND user_id=?7",
                    [uname, score, right, tot, int(time.time()), quiz_id, uid]
                )
        else:
            await d1_run(
                "INSERT INTO quiz_leaderboard (quiz_id, user_id, user_name, score, right_count, total, updated_at) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
                [quiz_id, uid, uname, score, right, tot, int(time.time())]
            )
    except Exception as e:
        logger.error(f"[Quiz] Save result error: {e}")

    # Motivation
    if pct >= 90:
        mot = "🏆 অসাধারণ! তুমি সেরা!"
    elif pct >= 70:
        mot = "🎉 চমৎকার! আরও প্র্যাকটিস করো!"
    elif pct >= 50:
        mot = "👍 মোটামুটি ভালো! আরও পড়ো!"
    else:
        mot = "📚 পড়া হয়নি! আবার চেষ্টা করো!"

    original_qid = quiz_id.replace("mp", "") if session.get("is_mistake") else quiz_id
    bot_info = await tg_post("getMe", {})
    bot_username = bot_info.get("result", {}).get("username", "atlasQuizProBot")
    link = f"https://t.me/{bot_username}?start={original_qid}"

    txt = (
        f"🌟 {name} কুইজে অংশগ্রহণের জন্য অভিনন্দন, {uname}!\n\n"
        f"📊 তোমার রেজাল্ট:\n"
        f"✅ Right: {right}\n❌ Wrong: {wrong}\n😐 Skipped: {skip}\n\n"
        f"⚡ Final: {score} ({pct}%)\n\n{mot}"
    )

    if session.get("is_mistake"):
        kb = {"inline_keyboard": [[{"text": "📌 আবার প্রাক্টিস করো", "url": link}]]}
    else:
        kb_rows = [
            [{"text": "📌 আবার প্রাক্টিস করো", "url": link}],
            [{"text": "👥 Leaderboard", "callback_data": f"qzlb_{quiz_id}"},
             {"text": "📈 History", "callback_data": f"qzhist_{quiz_id}"}],
        ]
        if wrong > 0:
            kb_rows.append([{"text": f"🔴 Practice (Wrong only) ({wrong})", "callback_data": f"qzmp1_{quiz_id}"}])
        if (wrong + skip) > 0:
            kb_rows.append([{"text": f"🟡 Practice (Wrong+Skip) ({wrong + skip})", "callback_data": f"qzmp2_{quiz_id}"}])
        kb = {"inline_keyboard": kb_rows}

    await send_msg(chat_id, txt, reply_markup=kb, reply_to_message_id=session.get("first_msg_id"))


async def handle_d1_leaderboard(chat_id: int, quiz_id: str, uid: int):
    lb = await d1_select(
        "SELECT user_name, score, right_count, total, user_id FROM quiz_leaderboard WHERE quiz_id=?1 ORDER BY right_count DESC",
        [quiz_id]
    )
    if not lb:
        await send_msg(chat_id, "🏆 এখনো কেউ quiz solve করেনি!")
        return

    your_pos = -1
    for i, r in enumerate(lb):
        if r["user_id"] == uid:
            your_pos = i + 1

    txt = ""
    if your_pos > 0:
        txt += f"📊 Your Position: #{your_pos}\n\n"
    txt += "🏆 <b>Leaderboard</b>\n\n"
    medals = ["🥇", "🥈", "🥉"]
    for i, r in enumerate(lb):
        medal = medals[i] if i < 3 else f"{i+1}."
        is_you = r["user_id"] == uid
        p = round(r["right_count"] / r["total"] * 100) if r["total"] else 0
        txt += f"{'<b>' if is_you else ''}{medal} {r['user_name']} — {r['score']} ({p}%)"
        if is_you:
            txt += " 👈 You"
        txt += f"{'</b>' if is_you else ''}\n"
    await send_msg(chat_id, txt)


async def handle_d1_history(chat_id: int, quiz_id: str, uid: int):
    hist = await d1_select(
        "SELECT score, attempt, created_at FROM quiz_results WHERE user_id=?1 AND quiz_id=?2 ORDER BY attempt",
        [uid, quiz_id]
    )
    txt = "📈 <b>Progress</b>\n\n"
    if hist:
        for r in hist:
            txt += f"🟢 Attempt {r['attempt']}: {r['score']}"
            if r.get("created_at"):
                from datetime import datetime as dt
                txt += f" | 📅 {dt.fromtimestamp(r['created_at']).strftime('%Y-%m-%d')}"
            txt += "\n"
    else:
        txt += "এখনো কোনো history নেই!"
    await send_msg(chat_id, txt)


async def handle_d1_mistake(chat_id: int, quiz_id: str, uid: int, user: dict, mtype: str):
    """Mistake practice — replay wrong/skipped questions"""
    try:
        last = await d1_select(
            "SELECT id FROM quiz_results WHERE user_id=?1 AND quiz_id=?2 ORDER BY id DESC LIMIT 1",
            [uid, quiz_id]
        )
        if not last:
            await send_msg(chat_id, "❌ No previous attempt found!")
            return

        result_id = last[0]["id"]
        if mtype == "wrong":
            wrong_qs = await d1_select(
                "SELECT question_index FROM quiz_question_results WHERE result_id=?1 AND result_type='wrong'",
                [result_id]
            )
        else:
            wrong_qs = await d1_select(
                "SELECT question_index FROM quiz_question_results WHERE result_id=?1 AND result_type IN ('wrong', 'skip')",
                [result_id]
            )

        if not wrong_qs:
            if mtype == "wrong":
                await send_msg(chat_id, "🎉 সব সঠিক ছিল! Practice-এর প্রয়োজন নেই!")
            else:
                await send_msg(chat_id, "🎉 সব সঠিক ছিল, skip-ও নেই!")
            return

        quiz_rows = await d1_select("SELECT * FROM quizzes WHERE id=?1", [quiz_id])
        if not quiz_rows:
            await send_msg(chat_id, "❌ Quiz not found!")
            return

        all_questions = json.loads(quiz_rows[0]["csv_data"])
        practice = [all_questions[r["question_index"]] for r in wrong_qs
                     if r["question_index"] < len(all_questions)]
        if not practice:
            await send_msg(chat_id, "❌ Questions not found!")
            return

        if len(practice) < len(wrong_qs):
            logger.warning(
                f"[Mistake] Only {len(practice)}/{len(wrong_qs)} question_index rows resolved "
                f"for result_id={result_id} quiz={quiz_id} user={uid} — some saved rows had an "
                f"out-of-range question_index (stale csv_data?), practice will run short."
            )

        await start_d1_quiz(chat_id, quiz_id, user, mistake_qs=practice, mistake_type=mtype)
    except Exception as e:
        logger.error(f"[Mistake] Error: {e}")
        await send_msg(chat_id, f"❌ Error: {e}")

async def create_quiz_from_mcqs(mcqs: list, name: str, uid: int) -> str:
    """MCQ list → D1 quiz save → quiz_id return"""
    from pdf_handler import gen_session_id
    ANS_MAP = {"A": 0, "B": 1, "C": 2, "D": 3, "E": 4}
    questions = []
    for q in mcqs:
        questions.append({
            "question": q.get("question", ""),
            "options": q.get("options", []),
            "answer_index": ANS_MAP.get(q.get("answer", "A"), 0),
            "explanation": q.get("explanation", ""),
        })
    quiz_id = "qz_" + gen_session_id()[:8]
    await d1_run(
        "INSERT OR REPLACE INTO quizzes (id,name,description,timer,shuffle,csv_data,tag,exp_footer,created_by) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9)",
        [quiz_id, name, f"{len(questions)} প্রশ্ন", 30, 0, json.dumps(questions), "", "", uid]
    )
    return quiz_id
