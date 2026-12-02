"""Search and follow the materialized, edited atlas. Original messages use a separate reader."""

import asyncio
from collections import defaultdict
import json
import os
from pathlib import Path
import shutil
import subprocess
import unicodedata

from . import atlas, chain_recall, qq_identity, source_locations
from .memory import key
from .person_identity import account_node


async def version(store):
    rows = await store.rows("SELECT VALUE version FROM graph_edit:version;")
    return rows[0] if rows else 0


class Mask:
    def __init__(self, rows):
        self.hidden = {r["node"] for r in rows if r.get("node") and r.get("removed")}
        self.cut = {
            (r["a"], r["b"], r["group"], r["label"])
            for r in rows
            if r.get("a") and r.get("removed")
        }
        self.overrides = {
            r["node"]: r for r in rows if r.get("node") and not r.get("removed")
        }

    def linked(self, a, b, group, label):
        return (
            a not in self.hidden
            and b not in self.hidden
            and (a, b, group, label) not in self.cut
        )

    def name_link(self, uid, name, role):
        return self.linked(
            account_node("qq", uid), "word:qq-name:" + key(name), "information", role
        )

    def audio(self, rows):
        def connected(row):
            if not all(
                isinstance(row.get(k), str) and row[k]
                for k in ("track", "recording", "file_key")
            ):
                return False
            track = "audio-track:" + row["track"]
            rec = "audio:" + row["recording"]
            file = "file:" + row["file_key"]
            for a, b, label in ((track, rec, "曲目录音"), (rec, file, "存储位置")):
                relation = "asset-edge:" + key(a, b, label)
                if not self.linked(
                    a, relation, "information", label
                ) or not self.linked(relation, b, "information", label):
                    return False
            return True

        return [row for row in rows if connected(row)]


async def mask(store, epoch):
    cached = getattr(store, "_recall_mask", None)
    if not cached or cached[0] != epoch:
        cached = (
            epoch,
            Mask(
                await store.rows(
                    "SELECT * OMIT id FROM graph_edit WHERE type='graph_edit';"
                )
            ),
        )
        store._recall_mask = cached
    return cached[1]


class Index:
    def __init__(self, data):
        self.nodes = {n["id"]: n for n in data["vertices"]}
        self.adj = defaultdict(list)
        for a, b, kind, label in data["edges"]:
            self.adj[a].append((b, "→", label))
            self.adj[b].append((a, "←", label))


async def index(store, epoch, *, refresh=False):
    if not hasattr(store, "_edited_index_lock"):
        store._edited_index_lock = asyncio.Lock()
    async with store._edited_index_lock:
        stamp = (epoch, store.activity.revision)
        cached = getattr(store, "_edited_index", None)
        if not refresh and cached and cached[0] == stamp:
            return cached[1]
        streams = await store.rows("SELECT * OMIT id FROM qq_private_peer;")
        rows = await atlas.network(store, streams)
        people = defaultdict(list)
        names = defaultdict(set)
        for s in streams:
            people[account_node("qq", s["user_id"])].append(s["session_id"])
        for row in await store.rows(
            "SELECT in.qq AS qq,out.label AS label,account FROM qq_named;"
        ):
            names["word:qq-name:" + key(row["label"])].update(
                s["session_id"]
                for s in streams
                if s["user_id"] == row["qq"]
                and (not row.get("account") or s["account_id"] == row["account"])
            )
        assets = defaultdict(set)
        for r in await store.rows(
            "SELECT in.scope AS scope,in.track AS track,out.key AS audio,file.key AS file FROM generated_audio;"
        ):
            for prefix, field in (
                ("audio-track", "track"),
                ("audio", "audio"),
                ("file", "file"),
            ):
                if r.get(field) and r.get("scope"):
                    assets[prefix + ":" + r[field]].add(r["scope"])
        payload = await asyncio.to_thread(
            json.dumps,
            dict(
                rows=rows,
                people=people,
                names={k: list(v) for k, v in names.items()},
                assets={k: list(v) for k, v in assets.items()},
            ),
            ensure_ascii=False,
            default=str,
        )
        proc = await asyncio.create_subprocess_exec(
            shutil.which("node") or "node",
            str(Path(__file__).with_name("opencode-planner") / "project-graph.mjs"),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(payload.encode()), 12)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode:
            raise RuntimeError(
                "记忆图索引构建失败：" + err.decode(errors="replace")[:200]
            )
        projected = await asyncio.to_thread(lambda: Index(json.loads(out)))
        store._edited_index = (stamp, projected)
        return projected


def fold(value):
    return "".join(
        ch for ch in unicodedata.normalize("NFKC", value).casefold() if ch.isalnum()
    )


def score(query, n):
    q, title, body = fold(query), fold(n["title"]), fold(n["body"])
    if query == n["id"] or q and q == title:
        return 150
    if not q:
        return 0
    if title and (q in title or len(title) > 1 and title in q):
        return 110
    if q in body:
        return 75
    grams = chain_recall.keys(query)
    return sum(6 if g in title else 2 if g in body else 0 for g in grams)


async def graph_rows(
    plugin,
    session,
    peer,
    frame,
    query="",
    *,
    ref=None,
    offset=0,
    text_offset=0,
    only_ids=None,
    entity=None,
):
    epoch = frame["graph_epoch"]
    if not epoch or epoch != await version(plugin.store):
        raise ValueError("记忆图已更新，请重新查询")
    graph = await index(plugin.store, epoch)
    peers = await qq_identity.private_streams(plugin.store, session)
    if not any(
        p["session_id"] == session and str(p["user_id"]) == str(peer) for p in peers
    ):
        return [], []
    scopes = {
        p["session_id"]: qq_identity.ref(p["user_id"])
        for p in peers
        if p["session_id"] == session or peer == plugin.owner_id
    }
    only_scope = None
    if entity:
        visible = await qq_identity.enrich(
            plugin.store,
            [p for p in peers if p["session_id"] in scopes],
            graph_mask=await mask(plugin.store, epoch),
        )
        people = chain_recall.contacts(
            peer if entity == "当前私聊对象" else entity, visible
        )
        if len(people) != 1:
            return [], []
        only_scope = people[0]["session_id"]

    def allowed(n):
        if n["public"]:
            return True
        return (
            bool(n["scopes"])
            and all(s in scopes for s in n["scopes"])
            and (not only_scope or only_scope in n["scopes"])
            and max(n["at"], n["until"]) < frame["before"]
        )

    refs = frame.setdefault("graph_refs", {})

    def issue(node):
        token = "graph:" + key(epoch, session, frame["mid"], node)[:24]
        refs[token] = node
        return token

    if ref is not None:
        n = graph.nodes.get(refs.get(ref))
        if not n or not allowed(n):
            return [], []
        matches = [n]
    else:
        ranked = [
            (s, n)
            for n in graph.nodes.values()
            if (only_ids is None or n["id"] in only_ids)
            and allowed(n)
            and (s := (1 if only_ids is not None and not query else score(query, n)))
        ]
        ranked.sort(key=lambda e: (-e[0], not e[1]["edited"], e[1]["id"]))
        matches = [n for _, n in ranked[:5]]
    places = []
    for n in matches:
        length = 1600 if ref else 480
        record = {
            "标题": n["title"][:180],
            "内容": n["body"][text_offset : text_offset + length],
            "来源": "管理员手工新增"
            if n["public"]
            else "管理员编辑"
            if n["edited"]
            else "记忆图节点",
            "图谱位置": issue(n["id"]),
        }
        if len(n["body"]) > text_offset + length:
            record["下一段正文起点"] = text_offset + length
        if ref is not None:
            neighbors = [
                (graph.nodes[to], direction, label)
                for to, direction, label in graph.adj.get(n["id"], [])
                if allowed(graph.nodes[to])
            ]
            record["连线"] = [
                {
                    "方向": d,
                    "关系": label,
                    "标题": v["title"][:120],
                    "图谱位置": issue(v["id"]),
                }
                for v, d, label in neighbors[offset : offset + 6]
            ]
            if len(neighbors) > offset + 6:
                record["下一批连线起点"] = offset + 6
        place = {"节点": n["id"], "标题": n["title"][:180], "记录": record}
        if n["kind"] == "turn" and n["scope"] in scopes:
            place["原文位置"] = source_locations.register(
                frame["source_refs"],
                n["scope"],
                scopes[n["scope"]],
                "",
                frame["before"],
                kind="turn",
                ident=n["id"].removeprefix("turn:"),
            )
        places.append(place)
    return places, [n["id"] for n in matches]


def handoff_row(row):
    """Keep navigation handles in tool results; the writer needs only the selected evidence."""
    data = row.get("记录", {})
    if "图谱位置" not in data:
        return row
    record = {
        k: v
        for k, v in data.items()
        if k not in ("图谱位置", "下一段正文起点", "下一批连线起点", "连线")
    }
    if "连线" in data:
        record["连线"] = [
            {k: v for k, v in link.items() if k != "图谱位置"} for link in data["连线"]
        ]
    return {**row, "记录": record}
