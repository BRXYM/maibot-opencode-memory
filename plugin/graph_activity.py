"""Ephemeral activity for the admin graph; stores only graph IDs."""

import asyncio
import time
from collections import deque
from uuid import uuid4


class GraphActivity:
    def __init__(self):
        self.epoch = uuid4().hex
        self.revision = 0
        self.cursor = 0
        self.events = deque(maxlen=48)
        self.dirty = asyncio.Event()

    async def publish(self, notify, logger):
        while True:
            await self.dirty.wait()
            await asyncio.sleep(0.12)
            self.dirty.clear()
            try:
                await notify("webui.notify")
            except Exception as error:
                logger.warning("记忆图更新通知待重试：%s", type(error).__name__)
                self.dirty.set()
                await asyncio.sleep(3)

    def changed(self):
        self.revision += 1
        self.dirty.set()

    def hit(self, nodes, source="recall"):
        ids = list(dict.fromkeys(nodes))[:48]
        if ids or source == "recall_miss":
            self.cursor += 1
            self.events.append(
                dict(seq=self.cursor, nodes=ids, source=source, at=time.time())
            )
            self.dirty.set()

    def read(self, after, epoch):
        return dict(
            epoch=self.epoch,
            revision=self.revision,
            cursor=self.cursor,
            events=[e for e in self.events if e["seq"] > after]
            if epoch == self.epoch and after >= 0
            else [],
        )


async def publish_lookup(store, nodes):
    """Project archived source IDs onto the actual vertices of the admin graph."""
    from .person_identity import account_node

    visible = []
    uids = [n.removeprefix("utterance:") for n in nodes if n.startswith("utterance:")]
    if uids:
        rows = await store.rows(
            "SELECT scope,seq,who,user_id,platform FROM utterance WHERE uid IN $uids;",
            uids=uids,
        )
        by_scope = {}
        for row in rows:
            by_scope.setdefault(row["scope"], []).append(row["seq"])
            if row["who"] == "user" and row.get("user_id"):
                visible.append(
                    account_node(row.get("platform") or "qq", row["user_id"])
                )
        for scope, seqs in by_scope.items():
            turns = await store.rows(
                "SELECT key,event FROM dialog_turn WHERE scope=$scope AND array::len(array::intersect(seqs,$seqs))>0;",
                scope=scope,
                seqs=seqs,
            )
            for turn in turns:
                visible.extend(("turn:" + turn["key"], "event:" + turn["event"]))
    store.activity.hit([*visible, *nodes], source="recall" if nodes else "recall_miss")
