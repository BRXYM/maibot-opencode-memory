"""Run against a disposable embedded DB. Optional BGE_CACHE reuses downloaded weights."""
import asyncio
import os
from pathlib import Path
import tempfile

from surrealdb import AsyncSurreal
from plugin.semantic_index import SemanticIndex


class Store:
    async def rows(self, query, **params):
        return (await self.db.query(query, params))[-1]


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        store = Store()
        store.db = AsyncSurreal("memory")
        await store.db.connect()
        await store.db.use("test", "memory")
        try:
            await store.db.query("""
                DEFINE TABLE checkpoint SCHEMALESS;
                DEFINE TABLE semantic_utterance SCHEMALESS;
                CREATE utterance:demo SET uid='demo',seq=1,scope='one',
                    at='2020-01-01',body='蓝色的小鲸鱼在海里游泳';
            """)
            index = SemanticIndex(store, tmp)
            if os.getenv("BGE_CACHE"):
                index.cache = Path(os.environ["BGE_CACHE"])
            assert await index.index_batch()
            assert not await index.index_batch()
            assert await index.search("one", "蓝色的小鲸鱼在海里游泳", "", "2030") == ["utterance:demo"]
            reopened = SemanticIndex(store, tmp)
            reopened.cache = index.cache
            assert await reopened.search("one", "蓝色的小鲸鱼在海里游泳", "", "2030") == ["utterance:demo"]
            assert not await index.search("other", "蓝色的小鲸鱼在海里游泳", "", "2030")
        finally:
            await store.db.close()
    print("Semantic retrieval and chat isolation passed.")


if __name__ == "__main__":
    asyncio.run(main())
