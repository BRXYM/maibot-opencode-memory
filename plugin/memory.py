"""Local SurrealKV store, read-only history ingestion and evidence-scoped recall."""

import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import msgpack
import sqlite3

from surrealdb import AsyncSurreal
from .graph_activity import GraphActivity
from . import impression_store, qq_identity


def decode(text):
    clean = (
        text.strip()
        .removeprefix(chr(96) * 3 + "json")
        .removeprefix(chr(96) * 3)
        .removesuffix(chr(96) * 3)
    )
    value = json.loads(clean)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def key(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def source_rows(path, after, limit):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """SELECT id AS seq,session_id AS scope,message_id AS mid,account_id,user_id,
                      user_nickname,platform,timestamp AS at,reply_to,is_notify,
                      processed_plain_text AS body,raw_content AS raw
               FROM mai_messages WHERE id > ? ORDER BY id LIMIT ?""",
            (after, limit),
        )
        result = []
        for r in rows:
            entry = dict(r)
            entry["quote_mid"] = ""
            if isinstance(r["raw"], bytes):
                try:
                    parts = msgpack.unpackb(r["raw"], raw=False, strict_map_key=False)
                except (ValueError, TypeError):
                    parts = []
                for part in parts if isinstance(parts, list) else []:
                    if isinstance(part, dict) and part.get("type") == "reply":
                        ref = part.get("data")
                        if isinstance(ref, dict):
                            ref = ref.get("target_message_id") or ref.get("id")
                        if isinstance(ref, (str, int)):
                            entry["quote_mid"] = str(ref)
                        break
            result.append(entry)
        return result


def intent(text):
    text = text.strip()
    if not text or "发起了戳一戳" in text:
        return ""
    if re.search(r"(拿手|有把握|擅长|最会|自己挑|你挑|随便|自选)", text) and re.search(
        r"歌|唱|曲", text
    ):
        return "choose"
    if re.search(
        r"(唱|歌|翻唱|语音).{0,18}(成功|失败|发出去|发过来|中断|没发|唱完|做好)", text
    ):
        return "song_status"
    if re.search(r"原话|原文|我说过什么|我当时怎么说", text):
        return "quote"
    if re.search(
        r"上次|以前|之前|那[一二三]?版|记得|你为什么|你觉得自己|自我评价", text
    ):
        return "recall"
    return ""


class Memory:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.db = None
        self.lock = asyncio.Lock()
        self.graph_lock = asyncio.Lock()
        self.activity = GraphActivity()

    async def open(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        self.db = AsyncSurreal(
            "surrealkv://" + (self.folder / "graph").resolve().as_posix()
        )
        await self.db.connect()
        await self.db.use("maibot", "memory")
        await self.db.query("""
            DEFINE TABLE IF NOT EXISTS checkpoint SCHEMALESS;
            DEFINE TABLE IF NOT EXISTS utterance SCHEMALESS;
            DEFINE INDEX IF NOT EXISTS by_scope_time ON utterance FIELDS scope,seq;
            DEFINE INDEX IF NOT EXISTS by_scope_mid ON utterance FIELDS scope,mid;
        """)
        await qq_identity.initialize(self)
        await impression_store.initialize(self)
        return self

    async def close(self):
        if self.db:
            await self.db.close()

    async def rows(self, query, **params):
        return (await self.db.query(query, params))[-1]

    async def cursor(self, name):
        values = await self.rows(
            'SELECT VALUE seq FROM type::record("checkpoint",$name);', name=name
        )
        return int(values[0]) if values else 0

    async def sync(self, source, batch=100):
        async with self.lock:
            at = await self.cursor("archive")
            rows = await asyncio.to_thread(source_rows, Path(source), at, batch)
            if not rows:
                return 0
            for row in rows:
                row["uid"] = key(row["scope"], row["mid"], row["seq"])
                row["who"] = (
                    "bot"
                    if row["account_id"] and row["user_id"] == row["account_id"]
                    else "user"
                )
                row["body"] = row["body"] or ""
                row["is_notify"] = bool(row["is_notify"])
            await self.db.query(
                """
                BEGIN TRANSACTION;
                FOR $r IN $rows {
                    UPSERT type::record('utterance',$r.uid) CONTENT $r;
                };
                """
                + qq_identity.MERGE
                + """
                UPSERT checkpoint:qq_identity SET seq=$last;
                UPSERT checkpoint:archive SET seq=$last;
                COMMIT TRANSACTION;
            """,
                {
                    "rows": rows,
                    "accounts": qq_identity.batch(rows),
                    "last": rows[-1]["seq"],
                },
            )
            return len(rows)

    async def counts(self):
        return {
            table: (
                await self.rows(f"SELECT count() AS n FROM {table} GROUP ALL;")
                or [{"n": 0}]
            )[0]["n"]
            for table in (
                "utterance",
                "conversation_event",
                "dialog_turn",
                "history_link",
                "facet_evidence",
            )
        }
