"""Turn-local addresses for reading archived QQ messages without guessing a chat."""

import json
from collections import defaultdict
from datetime import datetime

import msgpack

from . import acquaintance, impression_store, person_identity, qq_identity
from .memory import key

PAGE = 6
CHARS = 750


FACT_SOURCES = {
    "quiz": ("quiz_origin", "card"),
    "fact": ("knowledge_source", "fact"),
}
ARCHIVES = {
    "event": ("conversation_event", "key", "title", "at<$end AND end_at>=$start"),
    "turn": (
        "dialog_turn",
        "key",
        "preview",
        (
            "array::len((SELECT VALUE seq FROM utterance WHERE scope=$parent.scope "
            "AND seq IN $parent.seqs AND at>=$start AND at<$end LIMIT 1))>0"
        ),
    ),
    "utterance": (
        "utterance",
        "uid",
        "string::slice(body,0,60)",
        "at>=$start AND at<$end",
    ),
}
AUDIO_KEYS = {
    "sing_job": "key",
    "song": "track",
    "audio-track": "track",
    "audio": "out.key",
    "file": "file.key",
}

# Historical edges carry a message id, archive sequence, scope, time and sometimes a literal quote.
# Recheck those against the original. An edge surviving a partial reindex need not point to valid evidence.
VERIFIED = (
    "msg.uid=uid AND msg.seq=seq AND msg.scope=scope AND msg.at=at "
    "AND msg.who IN ['bot','user'] AND string::len(msg.body)>0 "
    "AND (quote=NONE OR quote='' OR string::contains(msg.body,quote))"
)
ORIGINAL_FIELDS = "type::record('utterance',uid).{scope,seq,uid,at,who,user_id,user_nickname,body} AS msg"


async def _knowledge_nodes(store, label, ids, scopes, start, end):
    table, field = FACT_SOURCES[label]
    params = {"ids": list(ids), "scopes": list(scopes), "start": start, "end": end}
    edges = await store.rows(
        f"""SELECT scope,ident,count() AS total,count(available) AS verified,count(answer) AS answers FROM (
            SELECT scope,ident,({VERIFIED} AND at>=$start AND at<$end) AS available,
                (role IN ['题面和答案','答案','纠正答案'] AND {VERIFIED} AND at>=$start AND at<$end) AS answer
            FROM (SELECT scope,{field} AS ident,uid,seq,at,quote,role,{ORIGINAL_FIELDS}
                  FROM {table} WHERE scope IN $scopes AND {field} IN $ids)
        ) GROUP BY scope,ident;""",
        **params,
    )
    available = {(r["scope"], r["ident"]): r for r in edges if r["verified"]}
    if not available:
        return []
    catalog = "quiz_card" if label == "quiz" else "knowledge_fact"
    status = "" if label == "quiz" else " AND distilled=true"
    rows = await store.rows(
        f"SELECT key AS ident,scope,s,p,v,q FROM {catalog} WHERE scope IN $scopes AND key IN $ids{status};",
        **params,
    )
    results = []
    for r in rows:
        source = available.get((r["scope"], r["ident"]))
        if not source:
            continue
        complete = source["total"] == source["verified"] and (
            label != "quiz" or source["answers"] > 0
        )
        r["title"] = (
            (r.get("q") or r.get("s") or "") if complete else "时段内的知识出处"
        )
        if complete and r.get("v"):
            r["record"] = (
                {"问题": r.get("q") or r.get("s"), "答案": r["v"]}
                if label == "quiz"
                else {"主体": r.get("s"), "关系": r.get("p"), "值": r["v"]}
            )
        results.append(r)
    return results


async def _audio_origins(store, label, ids, scopes, start, end):
    # A recording/file can be shared by many jobs. Only a link to an actual archived request
    # or confirmed delivery is a conversation source. The file path alone is not one.
    params = {
        "ids": list(ids),
        "scopes": list(scopes),
        "until": datetime.fromisoformat(end).timestamp(),
    }
    field = AUDIO_KEYS[label]
    if label in ("sing_job", "audio-track", "song"):
        rows = await store.rows(
            f"SELECT {field} AS ident,scope,trigger,delivery,delivery_scope,mid,song FROM sing_job "
            f"WHERE scope IN $scopes AND {field} IN $ids AND created<$until;",
            **params,
        )
    else:
        rows = await store.rows(
            f"SELECT {field} AS ident,in.scope AS scope,in.trigger AS trigger,in.delivery AS delivery,"
            "in.delivery_scope AS delivery_scope,in.mid AS mid,in.song AS song FROM generated_audio "
            f"WHERE in.scope IN $scopes AND {field} IN $ids AND in.created<$until;",
            **params,
        )
    links = defaultdict(list)
    for row in rows:
        if row.get("trigger"):
            links[row["scope"], row["trigger"], "user"].append(
                (row, "建单关联的点歌消息")
            )
        if (
            row.get("delivery") == "sent"
            and row.get("delivery_scope") in scopes
            and row.get("mid")
        ):
            links[row["delivery_scope"], row["mid"], "bot"].append(
                (row, "已确认投递的消息")
            )
    if not links:
        return []
    messages = await store.rows(
        "SELECT mid,scope,who,uid,seq FROM utterance WHERE scope IN $scopes AND mid IN $mids "
        "AND at>=$start AND at<$end ORDER BY seq DESC;",
        scopes=list(scopes),
        mids=list({mid for _, mid, _ in links}),
        start=start,
        end=end,
    )
    results = {}
    for m in messages:
        for row, role in links.get((m["scope"], m["mid"], m["who"]), ()):
            result = results.setdefault(
                (row["ident"], m["scope"]),
                {
                    "ident": row["ident"],
                    "scope": m["scope"],
                    "title": row["song"],
                    "members": {},
                },
            )
            result["members"][m["uid"]] = role
    return list(results.values())


async def account_locations(store, refs, account, scopes, start, end, nodes=None):
    """Only a verified account relation can issue a pointer to its two supporting messages."""
    places = []
    for row in await acquaintance.lookup(store, account, scopes, start, end):
        if nodes is not None and row["node"] not in nodes:
            continue
        proof = row["proofs"][0]
        scope = proof["scope"]
        ref = register(
            refs, scope, scopes[scope], start, end, kind="exchange", ident=row["node"]
        )
        refs[ref]["members"] = {
            proof["incoming"]: "该账号的直接来信",
            proof["reply"]: "麦麦回复这条来信",
        }
        refs[row["node"]] = refs[ref]
        places.append(
            {
                "节点": row["node"],
                "标题": scopes[scope],
                "原文位置": ref,
                "记录": {
                    "主体": "麦麦",
                    "关系": row["relation"],
                    "客体": qq_identity.ref(row["peer"]),
                    "依据": "这个 QQ 账号在私聊里发过消息，麦麦实际回复过它",
                    "首次核实时间": row["first_at"],
                    "最近核实时间": row["last_at"],
                },
            }
        )
    return places


async def impression_locations(store, refs, account, scopes, end):
    places = []
    for item in await impression_store.lookup(store, account, scopes, end=end):
        node = person_identity.account_node("qq", item["peer"])
        groups = defaultdict(dict)
        for proof in item["proofs"]:
            members = groups[proof["scope"]]
            members[proof["incoming"]] = "这次互动中对方的来信"
            members[proof["reply"]] = "麦麦当时的回应"
        for scope, members in groups.items():
            title = item["label"]
            ref = register(
                refs,
                scope,
                scopes[scope],
                "",
                end,
                kind="exchange",
                ident=node,
                role="印象：" + title,
            )
            refs[ref].update(title=title, members=members)
            places.append(
                {
                    "节点": node,
                    "标题": title,
                    "原文位置": ref,
                    "记录": {
                        "我的主观印象": title,
                        "对象": qq_identity.ref(item["peer"]),
                        "感受的来由": item["reason"],
                        "记录时间": item["at"],
                    },
                }
            )
    return places


async def node_locations(store, refs, nodes, scopes, start, end):
    """Issue addresses for graph hits only within the supplied chat scopes and time window."""
    if not nodes or not scopes or end <= start:
        return []
    groups = defaultdict(set)
    aliases = defaultdict(list)
    for node in dict.fromkeys(nodes):
        kind, _, ident = node.removeprefix("summary:").partition(":")
        if kind == "question":
            kind = "fact"
        if kind not in (ARCHIVES.keys() | AUDIO_KEYS.keys() | {"fact"}) or not ident:
            continue
        label = "quiz" if kind == "fact" and ident.startswith("quiz-") else kind
        groups[label].add(ident)
        aliases[label, ident].append(node)

    found = defaultdict(list)
    for label, ids in groups.items():
        if label in FACT_SOURCES:
            rows = await _knowledge_nodes(store, label, ids, scopes, start, end)
        elif label in AUDIO_KEYS:
            rows = await _audio_origins(store, label, ids, scopes, start, end)
        else:
            table, field, title, condition = ARCHIVES[label]
            rows = await store.rows(
                f"SELECT {field} AS ident,scope,{title} AS title,at,end_at FROM {table} "
                f"WHERE scope IN $scopes AND {field} IN $ids AND {condition};",
                scopes=list(scopes),
                ids=list(ids),
                start=start,
                end=end,
            )
        for r in rows:
            scope, ident = r["scope"], r["ident"]
            title = r.get("title") or ""
            if label == "event" and (r["at"] < start or r["end_at"] >= end):
                title = "该时段的事件原文"
            if label == "turn" and (r.get("at") or "") < start:
                title = "该时段的对话轮"
            kind = "fact" if label in FACT_SOURCES else label
            if label in AUDIO_KEYS:
                kind = "song_sources"
            ref = register(
                refs,
                scope,
                scopes[scope],
                start,
                end,
                kind=kind,
                ident=(label + ":" + ident) if kind == "song_sources" else ident,
            )
            refs[ref]["title"] = title
            if kind == "song_sources":
                refs[ref]["members"] = r["members"]
            for alias in aliases[label, ident]:
                refs.setdefault(alias, refs[ref])
                item = {
                    "节点": alias,
                    "标题": title,
                    "会话": scopes[scope],
                    "原文位置": ref,
                }
                if r.get("record"):
                    item["记录"] = r["record"]
                found[alias].append(item)
    seen = set()
    output = []
    for node in nodes:
        for item in found[node]:
            if item["原文位置"] not in seen:
                seen.add(item["原文位置"])
                output.append(item)
    accounts = {node for node in nodes if node.startswith("user:")}
    if accounts:
        peers = await store.rows(
            "SELECT account_id,session_id FROM qq_private_peer WHERE session_id IN $ids;",
            ids=list(scopes),
        )
        by_bot = defaultdict(dict)
        for peer in peers:
            by_bot[peer["account_id"]][peer["session_id"]] = scopes[peer["session_id"]]
        for account, allowed in by_bot.items():
            output.extend(
                await account_locations(
                    store, refs, account, allowed, start, end, accounts
                )
            )
    return output


def register(
    refs,
    scope,
    name,
    start,
    end,
    *,
    kind="inbox",
    ident="",
    after=0,
    offset=0,
    keyword="",
    role="",
):
    address = {
        "scope": scope,
        "name": name,
        "start": start,
        "end": end,
        "kind": kind,
        "ident": ident,
        "after": after,
        "offset": offset,
        "keyword": keyword,
    }
    ref = "src:" + key(scope, start, end, kind, ident, after, offset, keyword)[:20]
    if role:
        address["role"] = role
        ref = "src:" + key(ref, role)[:20]
    refs[ref] = address
    return ref


async def _memberships(store, refs, scope, name, start, end, page):
    """Trace original messages back to their scoped cards; keep each card's role separate."""
    originals = {r["uid"]: r for r in page if r.get("body")}
    if not originals:
        return {}
    # Read both origin tables in one request. Only identities and roles cross this join;
    # speakers and quoted text always come from the archived message being opened.
    selects = [
        f"SELECT {field} AS fid,uid,seq,at,role,quote FROM {table} "
        "WHERE scope=$scope AND seq IN $seqs AND uid IN $uids AND at>=$start AND at<$end"
        for table, field in FACT_SOURCES.values()
    ]
    edges = await store.rows(
        f"RETURN array::concat(({selects[0]}),({selects[1]}));",
        scope=scope,
        start=start,
        end=end,
        uids=list(originals),
        seqs=[r["seq"] for r in originals.values()],
    )
    roles = defaultdict(lambda: defaultdict(set))
    for edge in edges:
        msg = originals[edge["uid"]]
        if (
            edge["seq"] != msg["seq"]
            or edge["at"] != msg["at"]
            or (edge.get("quote") or "") not in msg["body"]
        ):
            continue
        roles[edge["uid"]]["fact:" + edge["fid"]].add(
            edge.get("role") or "知识条目的依据"
        )
    nodes = list(dict.fromkeys(node for entries in roles.values() for node in entries))
    cards = {
        item["节点"]: item
        for item in await node_locations(store, refs, nodes, {scope: name}, start, end)
    }
    return {
        uid: [
            {
                "节点": node,
                "标题": cards[node]["标题"],
                "原文位置": cards[node]["原文位置"],
                "来源关系": sorted(card_roles),
            }
            for node, card_roles in entries.items()
            if node in cards
        ]
        for uid, entries in roles.items()
    }


async def _forwarded_uids(store, scope, page):
    possible = [
        r["uid"]
        for r in page
        if (r.get("body") or "").lstrip().startswith("【合并转发消息")
    ]
    if not possible:
        return set()
    rows = await store.rows(
        "SELECT uid,raw FROM utterance WHERE scope=$scope AND uid IN $ids;",
        scope=scope,
        ids=possible,
    )
    forwarded = set()
    for r in rows:
        parts = r.get("raw")
        if isinstance(parts, bytes):
            try:
                parts = msgpack.unpackb(parts, raw=False, strict_map_key=False)
            except (TypeError, ValueError):
                continue
        if isinstance(parts, list) and any(
            isinstance(p, dict) and p.get("type") == "forward" for p in parts
        ):
            forwarded.add(r["uid"])
    return forwarded


async def open_source(store, refs, address, *, archive_only=False):
    scope, name, start, end = (address[k] for k in ("scope", "name", "start", "end"))
    kind, ident = address["kind"], address["ident"]
    if archive_only and kind not in ("inbox", "turn", "utterance", "origin"):
        return {"状态": "请重新搜索记忆图节点，沿当前有效连线打开原话"}, []
    params = {
        "scope": scope,
        "start": start,
        "end": end,
        "k": ident,
        "after": address["after"],
        "limit": PAGE + 1,
        "needle": address["keyword"].casefold(),
    }
    conditions = {
        "inbox": "who='user'",
        "utterance": "uid=$k",
        "origin": "uid=$k",
        "song_sources": "uid IN $uids",
        "exchange": "uid IN $uids",
        "event": "seq IN array::flatten((SELECT VALUE seqs FROM dialog_turn WHERE scope=$scope AND event=$k))",
        "turn": "seq IN array::flatten((SELECT VALUE seqs FROM dialog_turn WHERE scope=$scope AND key=$k))",
    }
    if kind == "fact":
        table, field = FACT_SOURCES["quiz" if ident.startswith("quiz-") else "fact"]
        rows = await store.rows(
            f"""SELECT uid,seq,at,msg.who AS who,msg.user_id AS user_id,msg.user_nickname AS user_nickname,
                msg.body AS body,role,quote FROM (
                SELECT uid,seq,scope,at,role,quote,{ORIGINAL_FIELDS}
                FROM {table} WHERE {field}=$k AND scope=$scope AND at>=$start AND at<$end AND ($after=0 OR seq<$after)
            ) WHERE {VERIFIED}
              AND ($needle='' OR string::contains(string::lowercase(msg.body),$needle) OR string::contains(string::lowercase(msg.user_nickname ?? ''),$needle))
              ORDER BY seq DESC LIMIT $limit;""",
            **params,
        )
    else:
        if kind in ("exchange", "song_sources"):
            params["uids"] = list(address["members"])
        rows = await store.rows(
            "SELECT uid,seq,at,who,user_id,user_nickname,body,mid,quote_mid,reply_to FROM utterance WHERE scope=$scope "
            "AND at>=$start AND at<$end AND ($after=0 OR seq<$after) AND ($needle='' OR string::contains(string::lowercase(body),$needle) OR string::contains(string::lowercase(user_nickname ?? ''),$needle)) AND "
            + conditions[kind]
            + " ORDER BY seq DESC LIMIT $limit;",
            **params,
        )
    if not rows:
        return {
            "状态": "没有可读取的原文",
            "会话": name,
            "时段": [start, end],
            "筛选词": address["keyword"],
            "下一步": "此条件没有命中；可去掉 keyword 打开原位置，或重新搜索其他时段。",
        }, []
    messages = []
    nodes = []
    page = rows[:PAGE]
    forwarded = await _forwarded_uids(store, scope, page)
    narrow = archive_only or kind in ("origin", "fact", "song_sources", "exchange")
    memberships = (
        {}
        if archive_only or kind in ("fact", "song_sources", "exchange")
        else await _memberships(store, refs, scope, name, start, end, page)
    )
    turns = (
        []
        if narrow
        else await store.rows(
            "SELECT key,seqs FROM dialog_turn WHERE scope=$scope AND array::len(array::intersect(seqs,$seqs))>0;",
            scope=scope,
            seqs=[r["seq"] for r in page],
        )
    )
    turn_by_seq = {n: t["key"] for t in turns for n in t["seqs"]}
    for row in reversed(page):
        uid = row["uid"]
        node = "utterance:" + uid
        leaf_kind = "origin" if narrow else "utterance"
        role = address.get("role", "")
        if kind in ("exchange", "song_sources"):
            role = address["members"][uid]
        elif kind == "fact":
            role = row.get("role") or "知识条目的依据"
        ref = register(
            refs, scope, name, start, end, kind=leaf_kind, ident=uid, role=role
        )
        offset = address["offset"] if kind in ("utterance", "origin") else 0
        body = row["body"] or ""
        item = {
            "归档身份": row["who"],
            "发言者": qq_identity.ref(
                row.get("user_id"), row.get("user_nickname") or "未知发言者"
            )
            if row["who"] == "user"
            else "麦麦",
            "时间": row["at"],
            "原话": body[offset : offset + CHARS],
            "原文位置": ref,
        }
        if uid in forwarded:
            item.update(
                消息类型="合并转发",
                说明="归档发件人是转发者；正文中的署名只标识转发材料内部的发言。",
            )
        qq = str(row.get("user_id") or "")
        if qq_identity.ACCOUNT.fullmatch(qq):
            item["发言者QQ"] = qq_identity.ref(qq)
        turn = turn_by_seq.get(row["seq"])
        if role:
            item["来源关系"] = role
        if cards := memberships.get(uid):
            item["所属条目"] = cards
            card_roles = {r for c in cards for r in c["来源关系"]}
            if len(card_roles) == 1:
                item["来源关系"] = next(iter(card_roles))
            elif role in card_roles:
                item.pop("来源关系", None)
        if kind == "fact" and row.get("quote"):
            item["依据摘录"] = row["quote"]
        if turn:
            nodes.append("turn:" + turn)
            if kind != "turn":
                item["同轮上下文"] = register(
                    refs, scope, name, start, end, kind="turn", ident=turn
                )
        if not body:
            item["说明"] = "归档中没有文字正文"
        if offset + CHARS < len(body):
            item["续读长消息"] = register(
                refs,
                scope,
                name,
                start,
                end,
                kind=leaf_kind,
                ident=uid,
                offset=offset + CHARS,
                role=role,
            )
        quote = row.get("quote_mid") or row.get("reply_to")
        if quote and not narrow:
            related = await store.rows(
                "SELECT VALUE uid FROM utterance WHERE scope=$scope AND mid=$mid AND at>=$start AND at<$end LIMIT 1;",
                scope=scope,
                mid=quote,
                start=start,
                end=end,
            )
            if related:
                item["被引用原话"] = register(
                    refs, scope, name, start, end, kind="utterance", ident=related[0]
                )
        messages.append(item)
        nodes.append(node)
    output = {"状态": "已读取", "会话": name, "时段": [start, end], "消息": messages}
    if kind == "fact":
        output.update(
            来源节点="fact:" + ident,
            标题=address.get("title", ""),
            说明="来源关系指该发言在聊天记录中的作用。聊天记录本身只能证明谁在何时说了什么。",
        )
        nodes.append("fact:" + ident)
    elif kind in ("exchange", "song_sources"):
        output.update(来源节点=ident, 标题=address.get("title", ""))
        nodes.append(ident)
    if len(rows) > PAGE:
        output["下一页"] = register(
            refs,
            scope,
            name,
            start,
            end,
            kind=kind,
            ident=ident,
            after=rows[PAGE - 1]["seq"],
            keyword=address["keyword"],
            role=address.get("role", ""),
        )
        if "title" in address:
            refs[output["下一页"]]["title"] = address["title"]
        if kind in ("exchange", "song_sources"):
            refs[output["下一页"]]["members"] = address["members"]
    return output, list(dict.fromkeys(nodes))


def result(payload, ref, frame, nodes):
    content = json.dumps(payload, ensure_ascii=False)
    return {
        "content": content,
        "memory_lookup": {
            "mode": "打开归档原文",
            "query": ref,
            "message_id": frame["mid"],
            "node_ids": nodes,
            "evidence": content,
        },
    }
