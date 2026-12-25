"""Persist /auto CSVs in D1 so Helio can list/download them without Telegram.

Telegram delivery is unchanged; this is a best-effort mirror. Content is
base64-chunked (200KB rows) so large CSVs (1MB+) fit D1 row limits.
"""
import base64, hashlib, time, uuid
from core import logger, d1_run, d1_select

_ready = False

async def _ensure():
    global _ready
    if _ready: return
    await d1_run("CREATE TABLE IF NOT EXISTS auto_csv_files (id TEXT PRIMARY KEY, filename TEXT, topic TEXT, mcq_count INTEGER, size INTEGER, sha256 TEXT, created_at INTEGER)")
    await d1_run("CREATE TABLE IF NOT EXISTS auto_csv_chunks (file_id TEXT, idx INTEGER, data TEXT, PRIMARY KEY(file_id, idx))")
    _ready = True

async def save_auto_csv(filename: str, topic: str, mcq_count: int, csv_bytes: bytes) -> str:
    await _ensure()
    fid = uuid.uuid4().hex[:16]
    b64 = base64.b64encode(csv_bytes).decode()
    await d1_run("INSERT INTO auto_csv_files VALUES (?,?,?,?,?,?,?)",
                 [fid, filename, topic, mcq_count, len(csv_bytes),
                  hashlib.sha256(csv_bytes).hexdigest(), int(time.time())])
    for i in range(0, len(b64), 200000):
        await d1_run("INSERT INTO auto_csv_chunks VALUES (?,?,?)", [fid, i // 200000, b64[i:i+200000]])
    logger.info(f"[auto-csv] saved {filename} id={fid} mcq={mcq_count} bytes={len(csv_bytes)}")
    return fid

async def list_auto_csv(limit: int = 100) -> list:
    await _ensure()
    return await d1_select(
        "SELECT id, filename, topic, mcq_count, size, sha256, created_at FROM auto_csv_files ORDER BY created_at DESC LIMIT ?",
        [max(1, min(limit, 500))]) or []

async def get_auto_csv(fid: str):
    await _ensure()
    rows = await d1_select("SELECT filename FROM auto_csv_files WHERE id=?", [fid])
    if not rows: return None, None
    chunks = await d1_select("SELECT data FROM auto_csv_chunks WHERE file_id=? ORDER BY idx", [fid]) or []
    return rows[0]["filename"], base64.b64decode("".join(c["data"] for c in chunks))
