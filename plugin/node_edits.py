"""Evidence-bound edits of derived memory. Original QQ messages and turn IDs are stable."""

import json
from datetime import datetime

from .memory import key


async def initialize(store):
    from . import graph_editor
    await graph_editor.initialize(store)
    await store.db.query("""
        DEFINE TABLE IF NOT EXISTS node_revision SCHEMALESS;
        DEFINE TABLE IF NOT EXISTS edited_node SCHEMALESS;
        DEFINE TABLE IF NOT EXISTS dream_node_check SCHEMALESS;
    """)


def _address(node):
    if not isinstance(node, str):
        raise ValueError("节点地址无效")
    prefix, _, ident = node.removeprefix("summary:").partition(":")
    if not ident or len(ident) > 180 or prefix not in ("fact", "question", "event"):
        raise ValueError("可编辑知识、题卡和事件。原话、对话轮与账号身份保留为依据。")
    if prefix == "question" and not ident.startswith("quiz-"):
        raise ValueError("题卡地址无效")
    return (
        "conversation_event"
        if prefix == "event"
        else "quiz_card"
        if ident.startswith("quiz-")
        else "knowledge_fact"
    ), ident


def _text(value, limit):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= limit:
        raise ValueError(f"修改内容须为1至{limit}字的文本")
    return value.strip()


def version_of(data):
    return key(json.dumps(data, sort_keys=True, ensure_ascii=False, default=str))


async def inspect(store, scope, node):
    table, ident = _address(node)
    rows = await store.rows(
        "SELECT * OMIT id FROM type::record($table,$k) WHERE scope=$scope;",
        table=table,
        k=ident,
        scope=scope,
    )
    if not rows or (table == "knowledge_fact" and rows[0].get("distilled") is not True):
        raise ValueError("当前会话没有这个有效节点")
    data = rows[0]
    version = version_of(data)
    return {"node": node, "scope": scope, "version": version, "data": data}


async def turns(store, scope, eid):
    return await store.rows(
        "SELECT key,first_seq,at,seqs,preview FROM dialog_turn WHERE scope=$scope AND event=$eid ORDER BY first_seq;",
        scope=scope,
        eid=eid,
    )


async def _proofs(store, scope, seqs):
    if (
        not isinstance(seqs, list)
        or not 1 <= len(seqs) <= 16
        or any(type(s) != int for s in seqs)
    ):
        raise ValueError("变更需要同一会话的原话序号")
    rows = await store.rows(
        "SELECT uid,scope,seq,at,who,body FROM utterance WHERE scope=$scope AND seq IN $ids AND is_notify!=true;",
        scope=scope,
        ids=seqs,
    )
    if set(seqs) != {r["seq"] for r in rows}:
        raise ValueError("依据不存在或不属于当前会话")
    return rows


async def apply(
    store,
    scope,
    node,
    version,
    operation,
    change,
    reason,
    evidence,
    *,
    actor,
    request,
    correction_quote=None,
):
    table, ident = _address(node)
    if operation not in ("update", "delete") or not isinstance(change, dict):
        raise ValueError("无效的节点操作")
    reason = _text(reason, 320)
    request = _text(request, 160)
    receipt = (
        key(scope, actor, request)
        if actor.startswith("chat:")
        else key(scope, node, actor, request)
    )
    async with store.graph_lock:
        saved = await store.rows(
            "SELECT VALUE result FROM type::record('node_revision',$r);", r=receipt
        )
        if saved:
            return saved[0]
        snapshot = await inspect(store, scope, node)
        if version != snapshot["version"]:
            raise ValueError("节点已变更，请重新读取")
        before = snapshot["data"]
        proofs = await _proofs(store, scope, evidence)
        if actor.startswith("chat:"):
            if (
                len(proofs) != 1
                or not correction_quote
                or correction_quote not in proofs[0]["body"]
            ):
                raise ValueError("本轮纠正缺少对方本人的明确原话")
            proofs[0]["body"] = correction_quote
        # Verify the copy used to prepare the operation again inside the write transaction.
        sql = """LET $target=type::record($table,$k);
            IF (SELECT * OMIT id FROM ONLY $target) != $before { THROW 'node changed'; };
            IF $chat_seq>0 AND (type::record('edited_node',$guard).last_chat_seq ?? 0)>$chat_seq {
                THROW 'a newer correction exists'; };
        """
        params = dict(
            table=table,
            k=ident,
            scope=scope,
            before=before,
            guard=key(scope, node),
            chat_seq=max(evidence) if actor.startswith("chat:") else 0,
        )
        if table == "conversation_event":
            query, args, affected = await _events(
                store, scope, before, operation, change
            )
        else:
            query, args, affected = await _fact(
                store, scope, table, before, operation, change, proofs
            )
        result = dict(
            node=node, operation=operation, affected=affected, revision=receipt
        )
        log = dict(
            scope=scope,
            node=node,
            actor=actor,
            operation=operation,
            reason=reason,
            evidence=evidence,
            change=change,
            at=datetime.now().isoformat(" ", timespec="microseconds"),
            result=result,
        )
        await store.db.query(
            "BEGIN TRANSACTION;"
            + sql
            + query
            + """IF $chat_seq>0 { UPSERT type::record('edited_node',$guard) SET last_chat_seq=$chat_seq; };
            CREATE type::record('node_revision',$revision) CONTENT $log; COMMIT TRANSACTION;""",
            {
                **params,
                **args,
                "revision": receipt,
                "log": {
                    **log,
                    "before": before,
                    "old_sources": args.get("old_sources", []),
                    "other": args.get("other"),
                    "moves": args.get("moves", []),
                },
            },
        )
        store.activity.changed()
        return result


async def _fact(store, scope, table, before, operation, change, proofs):
    from . import information

    ident = before["key"]
    quiz = table == "quiz_card"
    origins, field = ("quiz_origin", "card") if quiz else ("knowledge_source", "fact")
    old_sources = await store.rows(
        f"SELECT * OMIT id FROM {origins} WHERE scope=$scope AND {field}=$id;",
        scope=scope,
        id=ident,
    )
    sql = f"""UPSERT type::record('edited_node',$k) SET protected=true;
        DELETE {origins} WHERE scope=$scope AND {field}=$k;
    """
    args = {"old_sources": old_sources}
    if quiz:
        sql += (
            "UPSERT type::record('edited_node',[$scope,$first_seq]) SET protected=true;"
        )
        args["first_seq"] = before["first_seq"]
    if operation == "delete":
        if change:
            raise ValueError("撤回知识节点不需要填写替换内容")
        sql += "DELETE $target; UPDATE grounded_review SET refs=refs.filter(|$n| $n NOT IN $obsolete) WHERE scope=$scope AND array::len(array::intersect(refs,$obsolete))>0;"
        args["obsolete"] = ["fact:" + ident, "question:" + ident]
        affected = []
    else:
        allowed = {"q", "v"} if quiz else {"s", "p", "v", "q"}
        if not change or change.keys() - allowed:
            raise ValueError("知识修改字段无效")
        updated = {
            **before,
            **{
                k: _text(v, 540 if k == "v" and quiz else 100)
                for k, v in change.items()
            },
        }
        if "v" in change and not any(
            information.norm(updated["v"]) in information.norm(row["body"])
            for row in proofs
        ):
            raise ValueError("修正后的答案须能在引用原话中找到")
        if quiz:
            updated["s"] = updated["q"]
        else:
            for name, f in (
                ("subject_id", "s"),
                ("value_id", "v"),
                ("question_id", "q"),
            ):
                updated[name] = key(scope, information.norm(updated[f]))
            updated.pop("subject_person", None)
            updated.pop("value_person", None)
            updated["alias"] = ""
            canonical = key(
                scope,
                information.norm(updated["s"]),
                information.norm(updated["p"]),
                information.norm(updated["v"]),
                updated["kind"],
            )
            args.update(canonical=canonical, terms=information.terms_for([updated]))
            sql += """IF $canonical!=$k AND record::exists(type::record('knowledge_fact',$canonical)) {
                       THROW 'target fact already exists'; };
                    UPSERT type::record('edited_node',$canonical) SET protected=true;
                    FOR $t IN $terms { UPSERT type::record('knowledge_term',$t.key) MERGE $t; };"""
        refs = [
            dict(
                key=key(ident, row["seq"]),
                scope=scope,
                seq=row["seq"],
                at=row["at"],
                uid=row["uid"],
                quote=row["body"][:220],
                **{field: ident},
                **({"role": "纠正答案"} if quiz else {}),
            )
            for row in proofs
        ]
        if quiz:
            refs = [
                r
                for r in old_sources
                if r.get("role") in ("题面", "最初问法")
                and r["seq"] not in {p["seq"] for p in proofs}
            ] + refs
        args.update(updated=updated, refs=refs)
        sql += f"UPSERT $target CONTENT $updated; FOR $r IN $refs {{ UPSERT type::record('{origins}',$r.key) CONTENT $r; }};"
        affected = ["fact:" + ident]
    return sql, args, affected


async def _events(store, scope, before, operation, change):
    eid = before["key"]
    chain = await turns(store, scope, eid)
    if not chain:
        raise ValueError("事件没有可重新归属的对话轮")
    other = None
    if operation == "delete":
        if set(change) != {"move_to", "version", "title", "summary"}:
            raise ValueError("删除事件需提供相邻承接事件、版本及合并后的标题摘要")
        other = await inspect(store, scope, change["move_to"])
        dest = other["data"]
        if (
            _address(change["move_to"])[0] != "conversation_event"
            or dest["key"] == eid
            or other["version"] != change["version"]
        ):
            raise ValueError("承接事件无效或已改变")
        lo, hi = sorted([dest["first_seq"], before["first_seq"]])
        between = await store.rows(
            "SELECT VALUE key FROM conversation_event WHERE scope=$scope AND first_seq>$lo AND first_seq<$hi LIMIT 1;",
            scope=scope,
            lo=lo,
            hi=hi,
        )
        if between:
            raise ValueError("只能合并同一会话相邻的事件")
        chain = sorted(
            chain + await turns(store, scope, dest["key"]), key=lambda t: t["first_seq"]
        )
        parts = [dict(start=1, title=change["title"], summary=change["summary"])]
        first_key = dest["key"]
    else:
        first_key = eid
        if set(change) == {"segments"}:
            parts = change["segments"]
        else:
            if not change or change.keys() - {"title", "summary"}:
                raise ValueError("无效的事件修改字段")
            parts = [
                dict(
                    start=1,
                    title=change.get("title", before["title"]),
                    summary=change.get("summary", before["summary"]),
                )
            ]
    if (
        not isinstance(parts, list)
        or not parts
        or any(not isinstance(x, dict) for x in parts)
    ):
        raise ValueError("缺少事件分段")
    starts = [p.get("start") for p in parts]
    if (
        any(type(i) != int or not 1 <= i <= len(chain) for i in starts)
        or starts[0] != 1
        or starts != sorted(set(starts))
    ):
        raise ValueError("分段必须覆盖从第一轮开始的连续轮次")
    msgs = await store.rows(
        "SELECT seq,at FROM utterance WHERE scope=$scope AND seq IN $ids;",
        scope=scope,
        ids=[seq for t in chain for seq in t["seqs"]],
    )
    dates = {r["seq"]: r["at"] for r in msgs}
    events = []
    moves = []
    for idx, p in enumerate(parts):
        group = chain[p["start"] - 1 : (starts + [len(chain) + 1])[idx + 1] - 1]
        seqs = [seq for t in group for seq in t["seqs"]]
        ident = first_key if idx == 0 else key(scope, group[0]["first_seq"])
        start, end = min(seqs), max(seqs)
        purpose = p.get(
            "purpose", before.get("purpose", "unclear") if other is None else "unclear"
        )
        if purpose not in ("testing", "social", "unclear"):
            raise ValueError("事件类型无效")
        events.append(
            dict(
                key=ident,
                scope=scope,
                first_seq=start,
                end_seq=end,
                at=dates[start],
                end_at=dates[end],
                purpose=purpose,
                title=_text(p.get("title"), 70),
                summary=_text(p.get("summary"), 540),
                link_cursor=start - 1,
            )
        )
        moves.append(
            dict(event=ident, turns=[t["key"] for t in group], start=start, end=end)
        )
    oldkeys = [eid] + ([other["data"]["key"]] if other else [])
    if len(parts) == 1 and not other:
        return (
            "UPDATE $target SET title=$title,summary=$summary;",
            dict(title=events[0]["title"], summary=events[0]["summary"]),
            ["event:" + eid],
        )
    oldevents = [before] + ([other["data"]] if other else [])
    for e in events:
        for original in oldevents:
            change = original.get("change")
            if (
                isinstance(change, dict)
                and e["first_seq"] <= (change.get("seq") or -1) <= e["end_seq"]
            ):
                e["change"] = change
    sql = """IF $merge AND (SELECT * OMIT id FROM ONLY type::record('conversation_event',$dest))!=$other { THROW 'destination changed'; };
        FOR $e IN $events {
            IF $e.key NOT IN $oldkeys AND record::exists(type::record('conversation_event',$e.key)) { THROW 'conflicting event'; };
            UPSERT type::record('conversation_event',$e.key) CONTENT $e;
        };
        FOR $m IN $moves {
            UPDATE dialog_turn SET event=$m.event WHERE scope=$scope AND key IN $m.turns;
            UPDATE quiz_card SET event=$m.event WHERE scope=$scope AND event IN $oldkeys AND first_seq>=$m.start AND first_seq<=$m.end;
        };
        LET $processed=type::record('quiz_progress',$k).seq;
        FOR $e IN $events {
            IF $merge { DELETE type::record('quiz_progress',$e.key); }
            ELSE IF $processed!=NONE AND $processed>=$e.first_seq { UPSERT type::record('quiz_progress',$e.key)
                SET scope=$scope,event=$e.key,seq=math::min([$e.end_seq,$processed]); };
        };
        UPDATE type::record('event_progress',$cursor) SET event=$tail WHERE event IN $oldkeys;
        IF $merge {
            UPDATE grounded_review SET refs=array::distinct(refs.map(|$n| IF $n=$old_node { $new_node } ELSE IF $n=$old_summary { $new_summary } ELSE { $n }))
                WHERE scope=$scope AND array::len(array::intersect(refs,[$old_node,$old_summary]))>0;
            DELETE type::record('quiz_progress',$k);
            DELETE $target;
        };
    """
    return (
        sql,
        dict(
            events=events,
            moves=moves,
            oldkeys=oldkeys,
            cursor=key(scope),
            tail=events[-1]["key"],
            old_node="event:" + eid,
            new_node="event:" + first_key,
            old_summary="summary:event:" + eid,
            new_summary="summary:event:" + first_key,
            merge=bool(other),
            dest=first_key,
            other=other["data"] if other else {},
        ),
        ["event:" + e["key"] for e in events],
    )
