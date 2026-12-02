"""Persistent administrator edits to the atlas, independent of immutable QQ evidence."""

import json
from datetime import datetime
from uuid import UUID

from .memory import key


async def initialize(store):
    await store.db.query("""DEFINE TABLE IF NOT EXISTS graph_edit SCHEMALESS;
        DEFINE TABLE IF NOT EXISTS graph_edit_receipt SCHEMALESS;""")


async def records(store):
    return await store.rows("SELECT * OMIT id FROM graph_edit ORDER BY key;")


def _text(value, limit, *, blank=False):
    if (
        not isinstance(value, str)
        or len(value) > limit
        or not blank
        and not value.strip()
    ):
        raise ValueError("字段为空或超过长度限制")
    return value.strip()


def node_ids(rows):
    """Include the presentation IDs derived from event chains and knowledge assertions."""
    ids, removed, subjects, events = set(), set(), set(), set()
    for r in rows:
        kind = r["type"]
        if kind == "graph_edit":
            if r.get("node") and r.get("removed"):
                removed.add(r["node"])
            elif r.get("added_kind"):
                ids.add(r["node"])
        elif kind == "event":
            events.add(r["key"])
            ids.update((r["key"], "summary:" + r["key"]))
        elif kind == "fact":
            ids.add("fact:" + r["key"])
            fields = [("value_id", "v")]
            if r.get("category"):
                ids.update(("category:" + r["category"], "question:" + r["key"]))
            else:
                fields += [("subject_id", "s"), ("question_id", "q")]
            for field, label in fields:
                tid = r.get(field) or json.dumps(
                    [r["scope"], r[label]], ensure_ascii=False, separators=(",", ":")
                )
                ids.add("word:" + tid)
        elif kind == "subject":
            subjects.add(r["id"])
        elif "id" in r:
            ids.add(r["id"])
    for r in rows:
        if r["type"] == "link" and r["a"] in events and r["b"] in subjects:
            ids.add(r["b"] + "@" + r["a"])
    return ids - removed


def revision(rows):
    return next((r["version"] for r in rows if r["type"] == "graph_edit_meta"), 0)


async def apply(store, atlas, snapshot, request, operation, data):
    if (
        not isinstance(data, dict)
        or len(request) != 36
        or str(UUID(request)) != request
    ):
        raise ValueError("编辑请求格式无效")
    digest = key(operation, json.dumps(data, sort_keys=True, ensure_ascii=False))
    async with store.graph_lock:
        saved = await store.rows(
            "SELECT * OMIT id FROM type::record('graph_edit_receipt',$r);", r=request
        )
        if saved:
            if saved[0]["digest"] != digest:
                raise ValueError("请求编号已被其他操作使用")
            return saved[0]["result"]
        rows = atlas.snapshots.get(snapshot)
        if rows is None:
            raise ValueError("图谱快照已过期，请刷新后重新编辑")
        ids, version = node_ids(rows), revision(rows)
        at = datetime.now().isoformat(" ", timespec="microseconds")
        changes = []

        def endpoint(value):
            if not isinstance(value, str) or value not in ids:
                raise ValueError("节点已不存在，请刷新")
            return value

        if operation in ("add", "edit", "delete"):
            node = (
                "manual:" + request
                if operation == "add"
                else endpoint(data.get("node"))
            )
            record = next(
                (
                    r.copy()
                    for r in rows
                    if r["type"] == "graph_edit" and r.get("node") == node
                ),
                {},
            )
            record.update(
                key=key("node", node),
                type="graph_edit",
                node=node,
                at=at,
                removed=operation == "delete",
            )
            if operation == "add":
                if data.get("kind") not in ("word", "relation", "facet", "event"):
                    raise ValueError("无效的节点类型")
                record["added_kind"] = data["kind"]
            if operation != "delete":
                record.update(
                    title=_text(data.get("title"), 160),
                    text=_text(data.get("text", ""), 4000, blank=True),
                )
            changes.append(record)
        elif operation in ("link", "unlink"):
            edges = data.get("edges")
            if not isinstance(edges, list) or not 1 <= len(edges) <= 64:
                raise ValueError("每次请选择 1 至 64 条连线")
            for edge in edges:
                if not isinstance(edge, list) or len(edge) != 4:
                    raise ValueError("连线格式无效")
                a, b = endpoint(edge[0]), endpoint(edge[1])
                group, label = _text(edge[2], 32), _text(edge[3], 160)
                if a == b or operation == "link" and group != "cross":
                    raise ValueError("请选择不同的起点和终点")
                changes.append(
                    dict(
                        key=key("edge", a, b, group, label),
                        type="graph_edit",
                        a=a,
                        b=b,
                        group=group,
                        label=label,
                        removed=operation == "unlink",
                        at=at,
                    )
                )
        else:
            raise ValueError("无效的编辑操作")
        result = dict(version=version + 1, count=len(changes))
        if operation == "add":
            result["node"] = node
        await store.db.query(
            """BEGIN TRANSACTION;
            IF (type::record('graph_edit','version').version ?? 0)!=$v { THROW '图谱已被编辑，请刷新后重试'; };
            FOR $r IN $changes { UPSERT type::record('graph_edit',$r.key) CONTENT $r; };
            UPSERT graph_edit:version CONTENT $meta;
            CREATE type::record('graph_edit_receipt',$request) SET digest=$digest,result=$result;
            COMMIT TRANSACTION;""",
            dict(
                v=version,
                changes=changes,
                request=request,
                digest=digest,
                result=result,
                meta=dict(type="graph_edit_meta", key="version", version=version + 1),
            ),
        )
        store.activity.changed()
        return result
