# ============================================================
# ATLAS — Telegram Storage (LMS "Telegram" mood backend)
#
# File R2-r bodole user-er set kora Telegram channel/group-e jay
# userbot (Telethon, SESSION_STRING) diye — bot-token Pyrogram
# client (core.py) ekhane use hoy NA (50MB bot limit). Student
# website theke signed URL diye stream kore (Range support shoho,
# pdf.js range request-er jonno) — endpoint gulo app.py-te
# /api/tg-storage/* .
#
# Credentials: SESSION_STRING / API_ID / API_HASH env theke
# (poll_extract.py-r userbot-er eki session). API_ID/API_HASH env-e
# na thakle poll_extract-er constant fallback ney (existing userbot
# jemon chole). Kono secret value ekhane log/print hoy na.
# ============================================================

import asyncio
import logging
import os
import time

logger = logging.getLogger("atlas.tg_storage")

_CHUNK_SIZE = 512 * 1024          # iter_download chunk (Telegram max request size)
_FLOOD_WAIT_MAX_SLEEP = 60        # er beshi FloodWait hole wait na kore error
_META_CACHE_TTL = 300             # second — document/file_reference cache
_UPLOAD_LOCK = asyncio.Lock()     # serial upload (flood/bandwidth safety)
_CONNECT_LOCK = asyncio.Lock()

_client = None                    # Telethon singleton (lazy connect)
_meta_cache = {}                  # (chat_id, message_id) -> (expires_at, meta dict)


class TgStorageError(Exception):
    """Clear, user-facing storage error. `status` = suggested HTTP status."""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def _credentials():
    """(session_str, api_id, api_hash) — env first, poll_extract fallback
    for API_ID/API_HASH only (SESSION_STRING env-only, poll_extract-eo tai)."""
    session = os.environ.get("SESSION_STRING", "") or ""
    api_id_raw = os.environ.get("API_ID", "") or ""
    api_hash = os.environ.get("API_HASH", "") or ""
    if not api_id_raw or not api_hash:
        try:
            from poll_extract import API_ID as _pe_id, API_HASH as _pe_hash
            api_id_raw = api_id_raw or str(_pe_id)
            api_hash = api_hash or _pe_hash
        except Exception:
            pass
    try:
        api_id = int(api_id_raw) if api_id_raw else 0
    except (TypeError, ValueError):
        api_id = 0
    return session, api_id, api_hash


def config_status():
    """Booleans only — kokhono secret value return kore na."""
    session, api_id, api_hash = _credentials()
    return {
        "session_configured": bool(session),
        "api_id_configured": bool(api_id),
        "api_hash_configured": bool(api_hash),
    }


def session_configured():
    return config_status()["session_configured"]


async def get_client():
    """Lazy singleton Telethon userbot client (connect + authorized check).
    Disconnect hoye gele porer call-e auto-reconnect kore."""
    global _client
    if _client is not None and _client.is_connected():
        return _client
    async with _CONNECT_LOCK:
        if _client is not None and _client.is_connected():
            return _client
        session, api_id, api_hash = _credentials()
        if not session:
            raise TgStorageError(
                "SESSION_STRING env set nei — HF Space secrets-e userbot session add korte hobe.",
                status=503,
            )
        if not api_id or not api_hash:
            raise TgStorageError(
                "API_ID / API_HASH env set nei — userbot connect kora jacche na.",
                status=503,
            )
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        client = TelegramClient(StringSession(session), api_id, api_hash)
        try:
            await client.connect()
        except Exception as e:
            raise TgStorageError(f"Telegram userbot connect fail: {type(e).__name__}: {e}")
        if not await client.is_user_authorized():
            try:
                await client.disconnect()
            except Exception:
                pass
            raise TgStorageError(
                "SESSION_STRING authorized na (session expire/revoke hoyeche?) — "
                "notun session string generate kore env update korte hobe.",
                status=503,
            )
        _client = client
        logger.info("[TG-Storage] userbot connected + authorized")
        return _client


async def health():
    """Session ache kina + connected/authorized kina (secret na dekhiye).
    Session thakle connect try kore (singleton, tai porer call cheap)."""
    status = config_status()
    result = {**status, "connected": False, "authorized": False}
    if not status["session_configured"]:
        result["error"] = "SESSION_STRING env set nei"
        return result
    try:
        client = await asyncio.wait_for(get_client(), timeout=25)
        result["connected"] = bool(client.is_connected())
        result["authorized"] = bool(await client.is_user_authorized())
    except TgStorageError as e:
        result["error"] = str(e)
    except asyncio.TimeoutError:
        result["error"] = "userbot connect timeout (25s)"
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
    result["ok"] = bool(result["connected"] and result["authorized"])
    return result


def _parse_chat_id(chat_id):
    """Numeric chat_id -> int (channel -100..., group -...), na hole
    string as-is (@username / t.me link Telethon nije resolve kore)."""
    if isinstance(chat_id, int):
        return chat_id
    s = str(chat_id).strip()
    try:
        return int(s)
    except ValueError:
        return s


async def _resolve_entity(client, chat_id):
    """chat_id -> Telethon entity. Fresh session-e numeric channel id
    cache-e na thakle dialog list ghure cache warm kore retry kore."""
    target = _parse_chat_id(chat_id)
    try:
        return await client.get_entity(target)
    except (ValueError, TypeError):
        pass
    # Entity cache miss — userbot-er dialog gulo load kore abar try.
    try:
        async for _ in client.iter_dialogs(limit=200):
            pass
        return await client.get_entity(target)
    except Exception:
        raise TgStorageError(
            f"Chat khuje paowa gelo na (chat_id={chat_id}). Userbot account oi "
            "channel/group-er member/admin kina, ar chat_id thik ache kina check koro.",
            status=404,
        )


async def _with_flood_retry(coro_factory, what):
    """FloodWait <= 60s hole ghumiye ekbar retry, beshi hole clear error."""
    from telethon.errors import FloodWaitError

    try:
        return await coro_factory()
    except FloodWaitError as e:
        wait = int(getattr(e, "seconds", 0) or 0)
        if wait > _FLOOD_WAIT_MAX_SLEEP:
            raise TgStorageError(
                f"Telegram FloodWait: {what}-er jonno {wait}s wait korte hobe. "
                "Ektu pore abar try koro.",
                status=429,
            )
        logger.warning(f"[TG-Storage] FloodWait {wait}s on {what} — waiting + retry once")
        await asyncio.sleep(wait + 1)
        try:
            return await coro_factory()
        except FloodWaitError as e2:
            raise TgStorageError(
                f"Telegram FloodWait abar: {what}-er jonno "
                f"{int(getattr(e2, 'seconds', 0) or 0)}s wait korte hobe.",
                status=429,
            )


async def upload(chat_id, file_path, filename, caption=None, progress_callback=None, topic_id=None):
    """Local file userbot diye channel/group-e document hishebe upload.
    Return: {chat_id, message_id, size, file_name}. Serial (lock)."""
    if not os.path.isfile(file_path):
        raise TgStorageError(f"Upload file khuje paowa gelo na: {file_path}", status=400)
    size = os.path.getsize(file_path)
    # Forum group-er topic ID (optional): dile PDF oi topic-ei uthbe
    # (Telethon-e reply_to=topic_id), khali/None hole general.
    if topic_id is not None and str(topic_id).strip() != "":
        if not str(topic_id).strip().isdigit() or int(topic_id) <= 0:
            raise TgStorageError("Topic ID shudhu positive number hobe.", status=400)
        topic_id = int(topic_id)
    else:
        topic_id = None
    client = await get_client()
    entity = await _resolve_entity(client, chat_id)

    async def _do_upload():
        uploaded = await client.upload_file(
            file_path, file_name=filename, progress_callback=progress_callback
        )
        return await client.send_file(
            entity,
            uploaded,
            caption=caption or filename,
            force_document=True,
            **({"reply_to": topic_id} if topic_id else {}),
        )

    async with _UPLOAD_LOCK:
        try:
            msg = await _with_flood_retry(_do_upload, "upload")
        except TgStorageError:
            raise
        except Exception as e:
            raise TgStorageError(f"Telegram upload fail: {type(e).__name__}: {e}")
    if msg is None or getattr(msg, "id", None) is None:
        raise TgStorageError("Telegram upload-er por message id paowa gelo na.")
    logger.info(
        f"[TG-Storage] uploaded chat_id={chat_id} topic_id={topic_id} "
        f"message_id={msg.id} size={size} name={filename!r}"
    )
    return {
        "chat_id": _parse_chat_id(chat_id),
        "topic_id": topic_id,
        "message_id": int(msg.id),
        "size": size,
        "file_name": filename,
    }


async def _fetch_meta(client, chat_id, message_id):
    """Message theke document metadata (size/name/mime) + document object."""
    entity = await _resolve_entity(client, chat_id)
    msg = await _with_flood_retry(
        lambda: client.get_messages(entity, ids=int(message_id)), "message fetch"
    )
    if msg is None:
        raise TgStorageError(
            f"Message khuje paowa gelo na (chat_id={chat_id}, message_id={message_id}). "
            "File delete hoye geche kina check koro.",
            status=404,
        )
    document = getattr(msg, "document", None)
    file_info = getattr(msg, "file", None)
    if document is None or file_info is None or not getattr(file_info, "size", None):
        raise TgStorageError(
            f"Message-e document file nai (chat_id={chat_id}, message_id={message_id}).",
            status=404,
        )
    return {
        "chat_id": _parse_chat_id(chat_id),
        "message_id": int(message_id),
        "size": int(file_info.size),
        "name": getattr(file_info, "name", None) or f"file-{message_id}.pdf",
        "mime_type": getattr(file_info, "mime_type", None) or "application/pdf",
        "_document": document,
    }


async def get_file_meta(chat_id, message_id, use_cache=True):
    """{chat_id, message_id, size, name, mime_type} — 5 min cache
    (pdf.js prottek range request-e metadata lage)."""
    key = (str(chat_id), int(message_id))
    if use_cache:
        cached = _meta_cache.get(key)
        if cached and cached[0] > time.time():
            return {k: v for k, v in cached[1].items() if not k.startswith("_")}
    client = await get_client()
    meta = await _fetch_meta(client, chat_id, message_id)
    _meta_cache[key] = (time.time() + _META_CACHE_TTL, meta)
    return {k: v for k, v in meta.items() if not k.startswith("_")}


async def _get_document(chat_id, message_id, force_fresh=False):
    key = (str(chat_id), int(message_id))
    if not force_fresh:
        cached = _meta_cache.get(key)
        if cached and cached[0] > time.time():
            return cached[1]["_document"], cached[1]["size"]
    client = await get_client()
    meta = await _fetch_meta(client, chat_id, message_id)
    _meta_cache[key] = (time.time() + _META_CACHE_TTL, meta)
    return meta["_document"], meta["size"]


async def stream(chat_id, message_id, offset=0, limit=None):
    """Async generator: file-er [offset, offset+limit) byte range chunk
    chunk kore yield kore (limit=None hole EOF porjonto).

    Telethon iter_download-er `limit` chunk-count, byte na — tai ekhane
    nije byte count kore exact range-e theme jai (Range response-er
    Content-Length-er sathe milte hobe). FloodWait / file-reference
    expire hole current offset theke resume kore."""
    from telethon.errors import FileReferenceExpiredError, FloodWaitError

    client = await get_client()
    document, _size = await _get_document(chat_id, message_id)
    remaining = limit
    pos = int(offset)
    refetched = False
    while remaining is None or remaining > 0:
        try:
            async for chunk in client.iter_download(
                document, offset=pos, chunk_size=_CHUNK_SIZE
            ):
                if not chunk:
                    continue
                if remaining is not None and len(chunk) > remaining:
                    chunk = chunk[:remaining]
                pos += len(chunk)
                if remaining is not None:
                    remaining -= len(chunk)
                yield chunk
                if remaining is not None and remaining <= 0:
                    return
            return  # EOF
        except FloodWaitError as e:
            wait = int(getattr(e, "seconds", 0) or 0)
            if wait > _FLOOD_WAIT_MAX_SLEEP:
                raise TgStorageError(
                    f"Telegram FloodWait: download-er jonno {wait}s wait korte hobe.",
                    status=429,
                )
            logger.warning(f"[TG-Storage] FloodWait {wait}s mid-stream at offset {pos} — resume")
            await asyncio.sleep(wait + 1)
            continue
        except FileReferenceExpiredError:
            if refetched:
                raise TgStorageError("Telegram file reference expire hoye geche, abar try koro.")
            refetched = True
            logger.warning("[TG-Storage] file reference expired mid-stream — refetch + resume")
            document, _size = await _get_document(chat_id, message_id, force_fresh=True)
            continue


async def list_group_topics(invite):
    """Invite link/hash -> group info + forum topic list (userbot).
    Member na thakle invite diye join kore (owner-er nijer account)."""
    import re as _re
    s = str(invite or "").strip()
    m = _re.search(r"(?:t\.me/\+|joinchat/)([A-Za-z0-9_-]+)", s)
    hash_ = m.group(1) if m else s.lstrip("+")
    if not _re.fullmatch(r"[A-Za-z0-9_-]{8,64}", hash_ or ""):
        raise TgStorageError("Invite link/hash thik nai.", status=400)
    from telethon.tl.functions.messages import (
        CheckChatInviteRequest, ImportChatInviteRequest, GetForumTopicsRequest)
    from telethon.tl.types import ChatInviteAlready, ForumTopic, ForumTopicDeleted
    client = await get_client()
    info = await _with_flood_retry(
        lambda: client(CheckChatInviteRequest(hash_)), "invite check")
    joined_now = False
    if isinstance(info, ChatInviteAlready):
        chat = info.chat
    else:
        title = getattr(info, "title", None)
        upd = await _with_flood_retry(
            lambda: client(ImportChatInviteRequest(hash_)), "invite join")
        joined_now = True
        chats = getattr(upd, "chats", []) or []
        chat = chats[0] if chats else None
        if chat is None:
            raise TgStorageError(f"Join holo kintu chat paowa gelo na ({title}).")
    entity = await client.get_entity(chat)
    topics = []
    offset_date = 0
    offset_id = 0
    offset_topic = 0
    for _ in range(20):
        res = await _with_flood_retry(lambda: client(GetForumTopicsRequest(
            peer=entity, offset_date=offset_date, offset_id=offset_id,
            offset_topic=offset_topic, limit=100)), "forum topics")
        batch = [t for t in (res.topics or []) if isinstance(t, ForumTopic)]
        for t in batch:
            topics.append({"id": t.id, "title": t.title,
                           "closed": bool(getattr(t, "closed", False)),
                           "pinned": bool(getattr(t, "pinned", False))})
        if len(res.topics or []) < 100 or not batch:
            break
        last = batch[-1]
        offset_topic = last.id
        offset_id = getattr(last, "top_message", 0) or 0
    return {
        "ok": True,
        "chat_id": int("-100" + str(entity.id)) if getattr(entity, "megagroup", False) or getattr(entity, "broadcast", False) else -int(entity.id),
        "title": getattr(entity, "title", None),
        "username": getattr(entity, "username", None),
        "forum": bool(getattr(entity, "forum", False)),
        "joined_now": joined_now,
        "topic_count": len(topics),
        "topics": topics,
    }


async def create_group_topic(invite, title):
    """Invite + title -> forum topic create (userbot), existing thakle setai."""
    title = str(title or "").strip()[:128]
    if not title:
        raise TgStorageError("Topic title lagbe.", status=400)
    existing = await list_group_topics(invite)
    for t in existing.get("topics", []):
        if t.get("title") == title and not t.get("closed"):
            return {"ok": True, "chat_id": existing["chat_id"], "topic": t, "created": False}
    import re as _re
    s = str(invite or "").strip()
    m = _re.search(r"(?:t\.me/\+|joinchat/)([A-Za-z0-9_-]+)", s)
    hash_ = m.group(1) if m else s.lstrip("+")
    from telethon.tl.functions.messages import CheckChatInviteRequest, CreateForumTopicRequest
    from telethon.tl.types import ChatInviteAlready
    import random as _random
    client = await get_client()
    info = await _with_flood_retry(lambda: client(CheckChatInviteRequest(hash_)), "invite check")
    if not isinstance(info, ChatInviteAlready):
        raise TgStorageError("Userbot group-e member na.", status=403)
    entity = await client.get_entity(info.chat)
    upd = await _with_flood_retry(lambda: client(CreateForumTopicRequest(
        peer=entity, title=title, random_id=_random.randint(1, 2**62))), "create forum topic")
    topic_id = None
    for u in getattr(upd, "updates", []) or []:
        msg = getattr(u, "message", None)
        if msg is not None and getattr(msg, "id", None):
            topic_id = msg.id
            break
    if topic_id is None:
        after = await list_group_topics(invite)
        for t in after.get("topics", []):
            if t.get("title") == title:
                topic_id = t["id"]; break
    return {"ok": True, "chat_id": existing["chat_id"],
            "topic": {"id": topic_id, "title": title, "closed": False, "pinned": False},
            "created": True}


async def list_topic_messages(chat_id, topic_id=None, limit=100):
    """Chat/topic-er recent message list (id, sender, text head, pinned)."""
    client = await get_client()
    entity = await _resolve_entity(client, chat_id)
    kwargs = {"limit": max(1, min(int(limit or 100), 200))}
    if topic_id:
        kwargs["reply_to"] = int(topic_id)
    out = []
    async for msg in client.iter_messages(entity, **kwargs):
        text = (getattr(msg, "message", None) or "")
        # Full text + entity URLs: link-audit/verification needs the exact
        # Poll/Quiz deep-link IDs, which text_head alone cannot prove.
        urls = []
        for ent in (getattr(msg, "entities", None) or []):
            url = getattr(ent, "url", None)
            if url:
                urls.append(str(url))
        out.append({
            "id": int(msg.id),
            "date": msg.date.isoformat() if getattr(msg, "date", None) else None,
            "sender_id": getattr(msg, "sender_id", None),
            "pinned": bool(getattr(msg, "pinned", False)),
            "reply_to": getattr(getattr(msg, "reply_to", None), "reply_to_top_id", None) or getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None),
            "text_head": text[:300],
            "text": text,
            "urls": urls,
            "text_len": len(text),
        })
    return {"ok": True, "chat_id": _parse_chat_id(chat_id), "topic_id": topic_id,
            "count": len(out), "messages": out}


async def delete_chat_messages(chat_id, message_ids):
    """Userbot diye message delete (admin hole onner message-o)."""
    ids = [int(i) for i in (message_ids or []) if str(i).strip().isdigit()]
    if not ids:
        raise TgStorageError("message_ids lagbe.", status=400)
    client = await get_client()
    entity = await _resolve_entity(client, chat_id)
    await _with_flood_retry(
        lambda: client.delete_messages(entity, ids, revoke=True), "delete messages")
    return {"ok": True, "chat_id": _parse_chat_id(chat_id), "deleted": ids}
