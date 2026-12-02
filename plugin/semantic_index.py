"""Local semantic index over archived utterances. Only evidence IDs leave the index."""
import asyncio
import logging
from pathlib import Path

MODEL = "BAAI/bge-small-zh-v1.5"
log = logging.getLogger(__name__)


class SemanticIndex:
    def __init__(self, store, folder):
        self.store = store
        self.cache = Path(folder) / "embedding-models"
        self.model = None
        self.lock = asyncio.Lock()

    def _embed(self, texts):
        from fastembed import TextEmbedding

        if self.model is None:
            self.model = TextEmbedding(model_name=MODEL, cache_dir=str(self.cache), threads=2)
        return [v.tolist() for v in self.model.embed(texts, batch_size=16)]

    async def embed(self, texts):
        async with self.lock:
            return await asyncio.to_thread(self._embed, texts)

    async def index_batch(self):
        marks = await self.store.rows("SELECT seq FROM checkpoint:semantic;")
        after = marks[0]["seq"] if marks else 0
        rows = await self.store.rows("SELECT uid,seq,scope,at,body,is_notify FROM utterance WHERE seq>$after ORDER BY seq LIMIT 32;", after=after)
        if not rows:
            return False
        records = [r for r in rows if r["body"].strip() and not r.get("is_notify")]
        if records:
            vectors = await self.embed([r["body"][:2000] for r in records])
            items = [dict(uid=r["uid"], scope=r["scope"], at=r["at"], vec=v) for r,v in zip(records,vectors,strict=True)]
        else:
            items = []
        await self.store.db.query("""
            BEGIN TRANSACTION;
            FOR $r IN $items { UPSERT type::record('semantic_utterance',$r.uid) CONTENT $r; };
            UPSERT checkpoint:semantic SET seq=$last;
            COMMIT TRANSACTION;
        """, {"items":items, "last":rows[-1]["seq"]})
        return True

    async def run(self):
        await self.store.db.query("DEFINE TABLE IF NOT EXISTS semantic_utterance SCHEMALESS; DEFINE INDEX IF NOT EXISTS semantic_scope ON semantic_utterance FIELDS scope;")
        while True:
            try:
                busy = await self.index_batch()
                await asyncio.sleep(0.1 if busy else 10)
            except Exception:
                log.exception("Semantic indexing paused, retrying in 60 seconds")
                await asyncio.sleep(60)

    async def search(self, scope, query, start, end):
        if self.model is None and not await self.store.rows("SELECT VALUE uid FROM semantic_utterance WHERE scope=$scope LIMIT 1;", scope=scope):
            return []
        vector, = await self.embed([query])
        rows = await self.store.rows("""
            SELECT uid,vector::similarity::cosine(vec,$q) AS score FROM semantic_utterance
            WHERE scope=$scope AND at>=$start AND at<$end ORDER BY score DESC LIMIT 4;
        """, scope=scope, start=start, end=end, q=vector)
        return ["utterance:"+r["uid"] for r in rows if r["score"] >= 0.68]
