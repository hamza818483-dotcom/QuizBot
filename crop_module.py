# /crop — reply to a PDF: every page is cropped by a fixed margin
# (top/bottom/left/right, in % of page size) and the cropped PDF is returned.
# Usage: /crop            -> default margins (header/footer/side borders removed)
#        /crop T B L R    -> custom margins in %, e.g. /crop 14 14.4 12.3 12.1
import asyncio
import logging
import os
import time

import fitz  # PyMuPDF

from core import send_msg, send_document, download_tg_file, download_large_file_to_disk, edit_msg, RELAY_GROUP_CHAT_ID, tg_post

logger = logging.getLogger("quizbot.crop")

# Default % margins (top, bottom, left, right) measured from the sample page.
DEFAULT_MARGINS = (14.0, 14.4, 12.3, 12.1)

# RAM-safety: files above this go straight to disk (pyrogram download +
# PyMuPDF opens the path, never loading the whole thing into RAM) -- same
# OOM class /cut and /dwm already guard against on Render's 512MB RAM.
DISK_PATH_THRESHOLD = 35 * 1024 * 1024  # ~35MB


def crop_pdf_bytes(data, t: float, b: float, l: float, r: float) -> bytes:
    """data: bytes, or a disk path (str) for large files."""
    if isinstance(data, (bytes, bytearray)):
        doc = fitz.open(stream=data, filetype="pdf")
    else:
        doc = fitz.open(data)
    try:
        for page in doc:
            pr = page.rect  # rotation-aware visible rect
            w, h = pr.width, pr.height
            rect = fitz.Rect(
                pr.x0 + w * l / 100, pr.y0 + h * t / 100,
                pr.x1 - w * r / 100, pr.y1 - h * b / 100,
            )
            rect = (rect * page.derotation_matrix).normalize()
            page.set_cropbox(rect)
        return doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()


def _parse_margins(text: str):
    parts = text.split()[1:]
    if not parts:
        return DEFAULT_MARGINS
    if len(parts) != 4:
        raise ValueError("4টা সংখ্যা দাও: top bottom left right")
    vals = tuple(float(x.rstrip("%")) for x in parts)
    if any(v < 0 for v in vals) or vals[0] + vals[1] >= 90 or vals[2] + vals[3] >= 90:
        raise ValueError("মান ভুল — অনেক বেশি crop")
    return vals


async def handle_crop_command(msg: dict):
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    reply = msg.get("reply_to_message")
    doc = (reply or {}).get("document")
    if not doc:
        await send_msg(chat_id,
            "❌ PDF-এ reply করে /crop দাও\n\n"
            "<code>/crop</code> → default margin\n"
            "<code>/crop T B L R</code> → % এ margin (উপর নিচে বাম ডান)")
        return
    try:
        t, b, l, r = _parse_margins(text)
    except ValueError as e:
        await send_msg(chat_id, f"❌ {e}")
        return
    # Lazy import: _dlcancel_kb/_wrap_dl_progress_cb/_DownloadCancelled live
    # in app.py, which lazily imports this module back -- importing them at
    # module level here would re-trigger app.py's full execution at import
    # time, so pull them in only when actually needed (same pattern app.py
    # already uses to import handle_crop_command from this file).
    from app import _dlcancel_kb, _wrap_dl_progress_cb, _DownloadCancelled

    file_name = doc.get("file_name", "file.pdf")
    file_size = doc.get("file_size", 0)
    size_kb = round(file_size / 1024, 1) if file_size else "?"

    status_r = await send_msg(chat_id, f"⏳ PDF download হচ্ছে...\n📄 {file_name}\n📦 {size_kb} KB")
    status_msg_id = status_r.get("result", {}).get("message_id")
    if status_msg_id:
        await edit_msg(chat_id, status_msg_id,
            f"⏳ PDF download হচ্ছে...\n📄 {file_name}\n📦 {size_kb} KB\n[░░░░░░░░░░ 0%]",
            reply_markup=_dlcancel_kb(chat_id, status_msg_id))

    use_disk = file_size and file_size > DISK_PATH_THRESHOLD
    disk_path = None
    _last_pct = {"v": -1}

    def _bar(pct):
        filled = pct // 10
        return "█" * filled + "░" * (10 - filled)

    async def _progress_inner(current, total):
        if not total:
            return
        pct = int(current * 100 / total)
        if pct != _last_pct["v"] and pct % 5 == 0 and status_msg_id:
            _last_pct["v"] = pct
            try:
                await edit_msg(chat_id, status_msg_id,
                    f"⏳ PDF download হচ্ছে...\n📄 {file_name}\n📦 {size_kb} KB\n[{_bar(pct)} {pct}%]",
                    reply_markup=_dlcancel_kb(chat_id, status_msg_id))
            except Exception:
                pass

    _progress = _wrap_dl_progress_cb(chat_id, status_msg_id, _progress_inner) if status_msg_id else _progress_inner

    try:
        if use_disk:
            disk_path = f"/tmp/cropsrc_{chat_id}_{int(time.time()*1000)}.pdf"
            result_path = await download_large_file_to_disk(
                chat_id, reply["message_id"], disk_path, progress_cb=_progress)
            if not result_path:
                # disk path unavailable -- fall back to in-memory (works for
                # anything the Bot API itself allows, i.e. <=50MB; above
                # that download_tg_file fails honestly on its own).
                logger.warning("[Crop] disk download unavailable, falling back to in-memory")
                data = await download_tg_file(
                    doc["file_id"], progress_cb=_progress, chat_id=chat_id, message_id=reply["message_id"])
                disk_path = None
            else:
                data = disk_path
        else:
            data = await download_tg_file(
                doc["file_id"], progress_cb=_progress, chat_id=chat_id, message_id=reply["message_id"])

        if status_msg_id:
            await edit_msg(chat_id, status_msg_id, f"✅ Download সম্পূর্ণ!\n⏳ Crop হচ্ছে...")

        out = await asyncio.to_thread(crop_pdf_bytes, data, t, b, l, r)
        name = (doc.get("file_name") or "file.pdf")
        if name.lower().endswith(".pdf"):
            name = name[:-4]
        out_name = f"{name}_cropped.pdf"
        caption = f"✅ Cropped\nT {t}% · B {b}% · L {l}% · R {r}%"

        # Telegram's bot-upload cap is 50MB -- a direct DM send_document
        # above that would otherwise fall through to send_document's own
        # userbot fallback, which uploads straight to chat_id. For a
        # private DM the userbot account generally does NOT share a chat
        # with the user, so that upload lands nowhere the user can see.
        # Route through RELAY_GROUP_CHAT_ID (bot+userbot both members
        # there) instead, then forward that same message into the user's
        # DM -- same pattern /cut and /dwm already use.
        out_size = len(out)
        TG_BOT_UPLOAD_LIMIT = 50 * 1024 * 1024  # 50MB
        if out_size > TG_BOT_UPLOAD_LIMIT and RELAY_GROUP_CHAT_ID and chat_id != RELAY_GROUP_CHAT_ID:
            if status_msg_id:
                await edit_msg(chat_id, status_msg_id, "⏳ ফাইল 50MB+ — relay group দিয়ে পাঠানো হচ্ছে...")
            relay_res = await send_document(RELAY_GROUP_CHAT_ID, out, out_name, caption=caption, mime_type="application/pdf")
            if not relay_res.get("ok"):
                err = relay_res.get("error") or relay_res.get("description") or "unknown error"
                logger.error(f"[Crop] relay group send_document failed: {err}")
                if status_msg_id:
                    await edit_msg(chat_id, status_msg_id, f"❌ Relay group এ পাঠাতে ব্যর্থ: {err}")
                return
            relay_msg_id = relay_res.get("result", {}).get("message_id")
            fwd_res = await tg_post("forwardMessage", {
                "chat_id": chat_id,
                "from_chat_id": RELAY_GROUP_CHAT_ID,
                "message_id": relay_msg_id,
            })
            if not fwd_res.get("ok"):
                err = fwd_res.get("error") or fwd_res.get("description") or "unknown error"
                logger.error(f"[Crop] forwardMessage to DM failed: {err}")
                if status_msg_id:
                    await edit_msg(chat_id, status_msg_id, f"❌ DM এ forward করতে ব্যর্থ: {err}\n(Group এ ফাইলটা আছে)")
                return
            if status_msg_id:
                await edit_msg(chat_id, status_msg_id, "✅ সম্পন্ন! (50MB+ হওয়ায় relay group হয়ে পাঠানো হয়েছে)")
        elif out_size > TG_BOT_UPLOAD_LIMIT and not RELAY_GROUP_CHAT_ID:
            logger.error("[Crop] output >50MB but RELAY_GROUP_CHAT_ID/CHAT_ID env var not set")
            if status_msg_id:
                await edit_msg(chat_id, status_msg_id, "❌ ফাইল 50MB+ কিন্তু relay group configure করা নেই (CHAT_ID env var)।")
            return
        else:
            await send_document(
                chat_id, out, out_name, caption=caption, mime_type="application/pdf")
    except _DownloadCancelled:
        if status_msg_id:
            await edit_msg(chat_id, status_msg_id, "🛑 বাতিল করা হয়েছে।")
    except Exception as e:
        logger.exception("crop failed")
        await send_msg(chat_id, f"❌ Crop ব্যর্থ: {e}")
    finally:
        if disk_path:
            try:
                os.remove(disk_path)
            except Exception:
                pass
