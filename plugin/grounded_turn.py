"""Scope-bound search, read referenced records, and review completed QQ turns."""

from collections import deque
from contextlib import closing
from datetime import datetime, timedelta
from os import fstat
import asyncio
import json
import re
import sqlite3

from . import audio_library, chain_recall, information, qq_identity, source_locations
from .memory import intent as local_intent, key
from . import native_jargon, recipient_alias, speech_learning
from . import edited_recall

STATUS = re.compile(
    r"(?:那首|这首|上首|昨晚.{0,4}歌|唱|学歌|歌).{0,14}(?:好了|好没|完|怎么样|进度|发了|发没|成功|失败)"
)
LIMIT = 12
DEPTH = 3


async def initialize(store):
    await store.db.query(audio_library.SCHEMA)
    await store.db.query("""DEFINE TABLE IF NOT EXISTS grounded_topic SCHEMALESS;
        DEFINE TABLE IF NOT EXISTS grounded_exchange SCHEMALESS;
        DEFINE INDEX IF NOT EXISTS grounded_exchange_recent ON grounded_exchange FIELDS scope,completed;
        DEFINE TABLE IF NOT EXISTS grounded_review SCHEMALESS;
        DEFINE INDEX IF NOT EXISTS grounded_review_mid ON grounded_review FIELDS scope,mid;
        DEFINE INDEX IF NOT EXISTS grounded_review_text ON grounded_review FIELDS summary FULLTEXT ANALYZER weave_grams BM25;""")


async def read_node(store, scope, node, before):
    kind, _, ident = node.partition(":")
    opts = dict(scope=scope, k=ident, end=before)
    if kind == "summary" and ident.startswith("event:"):
        return "", [ident]
    if kind == "question":
        return "", ["fact:" + ident]
    if kind == "review":
        rows = await store.rows(
            "SELECT summary,quote,refs,mid FROM grounded_review WHERE key=$k AND scope=$scope AND at<$end LIMIT 1;",
            **opts,
        )
        if not rows:
            return "", []
        r = rows[0]
        origin = await store.rows(
            "SELECT VALUE uid FROM utterance WHERE scope=$scope AND mid=$mid LIMIT 1;",
            scope=scope,
            mid=r["mid"],
        )
        return r["summary"] + "；原话：" + r["quote"], [
            "utterance:" + x for x in origin
        ] + r["refs"]
    if kind in ("audio", "audio-track", "file"):
        return await audio_library.read_node(store, scope, node)
    if kind == "sing_job":
        rows = await store.rows(
            "SELECT song,stage,status,delivery,mid,trigger FROM sing_job WHERE key=$k AND scope=$scope LIMIT 1;",
            **opts,
        )
        if not rows:
            return "", []
        r = rows[0]
        origins = await store.rows(
            "SELECT VALUE uid FROM utterance WHERE scope=$scope AND mid IN $mids AND at<$end LIMIT 2;",
            scope=scope,
            mids=[r.get("trigger"), r.get("mid")],
            end=before,
        )
        _, recordings = await audio_library.read_node(store, scope, node)
        return json.dumps(r, ensure_ascii=False), recordings + [
            "utterance:" + x for x in origins
        ]
    if kind == "fact":
        refs = await information.sources(store, ident)
        return "", [
            "utterance:" + r["uid"]
            for r in refs
            if r["scope"] == scope and r["at"] < before
        ][:4]
    if kind == "event":
        rows = await store.rows(
            "SELECT title,summary FROM conversation_event WHERE key=$k AND scope=$scope AND end_at<$end LIMIT 1;",
            **opts,
        )
        if not rows:
            return "", []
        turns = await store.rows(
            "SELECT key,at FROM dialog_turn WHERE event=$k AND scope=$scope AND at<$end ORDER BY at DESC LIMIT 2;",
            **opts,
        )
        return rows[0]["title"] + "：" + rows[0]["summary"][:260], [
            "turn:" + r["key"] for r in turns
        ]
    if kind == "turn":
        rows = await store.rows(
            "SELECT event,seqs FROM dialog_turn WHERE scope=$scope AND key=$k AND at<$end LIMIT 1;",
            **opts,
        )
        if not rows:
            return "", []
        messages = await store.rows(
            "SELECT uid,seq,body,who,at FROM utterance WHERE scope=$scope AND seq IN $seqs AND at<$end ORDER BY seq LIMIT 5;",
            scope=scope,
            seqs=rows[0]["seqs"],
            end=before,
        )
        return "\n".join(r["who"] + "：" + r["body"][:140] for r in messages), [
            "utterance:" + r["uid"] for r in messages
        ] + ["event:" + rows[0]["event"]]
    if kind == "utterance":
        rows = await store.rows(
            "SELECT body,who,at,mid,seq,quote_mid,reply_to FROM utterance WHERE scope=$scope AND uid=$k AND at<$end LIMIT 1;",
            **opts,
        )
        if not rows:
            return "", []
        r = rows[0]
        refs = await store.rows(
            """SELECT source,target FROM history_link WHERE scope=$scope AND (source=$seq OR target=$seq) LIMIT 5;""",
            scope=scope,
            seq=r["seq"],
        )
        seqs = {v for e in refs for v in (e["source"], e["target"]) if v != r["seq"]}
        quoted = [v for v in (r.get("quote_mid"), r.get("reply_to")) if v]
        linked = await store.rows(
            """SELECT uid,seq FROM utterance WHERE scope=$scope AND uid!=$k AND at<$end AND
            (mid IN $quoted OR quote_mid=$mid OR reply_to=$mid OR seq IN $seqs) ORDER BY seq DESC LIMIT 4;""",
            **opts,
            quoted=quoted,
            mid=r["mid"],
            seqs=list(seqs),
        )
        reverse = await store.rows(
            "SELECT mid FROM grounded_review WHERE scope=$scope AND $node IN refs LIMIT 3;",
            scope=scope,
            node=node,
        )
        if reverse:
            linked += await store.rows(
                "SELECT uid,seq FROM utterance WHERE scope=$scope AND mid IN $mids AND at<$end LIMIT 3;",
                scope=scope,
                mids=[x["mid"] for x in reverse],
                end=before,
            )
        reviews = await store.rows(
            "SELECT refs,summary FROM grounded_review WHERE scope=$scope AND mid=$mid LIMIT 1;",
            scope=scope,
            mid=r["mid"],
        )
        turns = await store.rows(
            "SELECT VALUE key FROM dialog_turn WHERE scope=$scope AND $seq IN seqs LIMIT 1;",
            scope=scope,
            seq=r["seq"],
        )
        return (
            r["at"]
            + " "
            + r["who"]
            + "："
            + r["body"][:200]
            + ("；整理：" + reviews[0]["summary"] if reviews else ""),
            ["utterance:" + x["uid"] for x in linked]
            + (reviews[0]["refs"] if reviews else [])
            + ["turn:" + x for x in turns],
        )
    return "", []


async def explore(store, scope, seeds, before, budget=LIMIT, max_depth=DEPTH):
    queue = deque((node, 0) for node in dict.fromkeys(seeds))
    seen = set()
    opened = []
    excerpts = []
    links = []
    while queue and len(opened) < budget and len(seen) < 32:
        node, depth = queue.popleft()
        if node in seen:
            continue
        seen.add(node)
        body, neighbors = await read_node(store, scope, node, before)
        if not body and not neighbors:
            continue
        opened.append(node)
        if body:
            excerpts.append({"node": node, "text": body[:520]})
        for child in dict.fromkeys(neighbors):
            if child != node and (node, child) not in links:
                links.append((node, child))
                if depth < max_depth and child not in seen:
                    queue.append((child, depth + 1))
    return opened, excerpts, links[:48]


async def source_scopes(plugin, session, peer):
    streams = await qq_identity.private_streams(plugin.store, session)
    return {
        s["session_id"]: qq_identity.ref(s["user_id"], s.get("user_nickname"))
        for s in streams
        if s.get("user_id")
        and not (s.get("group_id") or s.get("is_group_session"))
        and (
            s["session_id"] == session
            or (plugin.owner_id and str(peer) == str(plugin.owner_id))
        )
    }


def read_report(path):
    with path.open(encoding="utf8") as handle:
        # Get the timestamp of the exact file that was opened, even during an atomic replacement.
        return json.load(handle), fstat(handle.fileno()).st_mtime


async def record_exchange(plugin, report, *, completed_at):
    """Index the QQ receipt and the evidence the planner selected, independently of long-term learning."""
    messages = report["messages"]
    delivered = {
        str(r["mid"]): {"text": r["text"], "at": float(r.get("at", completed_at))}
        for r in report["deliveries"]
        if r.get("confirmed")
        and r.get("platform") == "qq"
        and r.get("mid")
        and r.get("text")
    }
    if not delivered or not messages or not messages[-1].get("at"):
        return
    handoff = next(
        (
            e
            for e in reversed(report["evidence"])
            if isinstance(e, dict) and "规划器" in e
        ),
        {},
    )
    value = dict(
        scope=report["session"],
        mid=report["mid"],
        at=float(messages[-1]["at"]),
        first_sent=min(r["at"] for r in delivered.values()),
        completed=max(r["at"] for r in delivered.values()),
        question="\n".join(m["text"] for m in messages),
        reply=list(delivered.values()),
        selected=handoff.get("采用节点", []),
        windows=handoff.get("节点时段", {}),
    )
    await plugin.store.db.query(
        """LET $r=type::record('grounded_exchange',$k);
        IF !record::exists($r) OR $r.completed <= $v.completed { UPSERT $r CONTENT $v; };""",
        dict(k=key(value["scope"], value["mid"]), v=value),
    )


def pending_report(folder, scope, mid, since, until):
    for path in folder.glob("*.json"):
        try:
            if path.stat().st_mtime >= since:
                report, at = read_report(path)
                if (
                    report.get("session") == scope
                    and report.get("mid") == mid
                    and any(
                        since <= r.get("at", at) <= until
                        for r in report["deliveries"]
                        if r.get("confirmed")
                    )
                ):
                    return report, at
        except FileNotFoundError:
            continue  # The review worker completed ingestion.


async def recent_exchange(
    plugin,
    session,
    peer,
    when,
    before,
    prior,
    active_ids,
    focus,
    refs,
    *,
    include_locations=True,
):
    since = when - 1800
    source = await plugin.store.rows(
        """SELECT mid,at,question,reply,selected,windows,completed FROM grounded_exchange
        WHERE scope=$scope AND completed >= $since AND first_sent <= $until AND at<$until
        AND mid NOT IN $skip ORDER BY at DESC LIMIT 1;""",
        scope=session,
        since=since,
        until=when,
        skip=list(active_ids),
    )
    exchange = source[0] if source else {}
    planned = focus.get("message")
    folder = getattr(plugin, "review_outbox", None)
    if (
        folder
        and planned
        and planned not in active_ids
        and since <= focus["at"] < when
        and planned != exchange.get("mid")
    ):
        pending = await asyncio.to_thread(
            pending_report, folder, session, planned, since, when
        )
        if pending:
            await record_exchange(plugin, pending[0], completed_at=pending[1])
        # A concurrent review may have consumed the spool before the directory read.
        ingested = await plugin.store.rows(
            """SELECT mid,at,question,reply,selected,windows,completed FROM type::record('grounded_exchange',$k)
            WHERE completed >= $since AND first_sent <= $until AND at<$until;""",
            k=key(session, planned),
            since=since,
            until=when,
        )
        if ingested:
            exchange = ingested[0]

    if exchange:
        visible = [r for r in exchange["reply"] if r["at"] <= when]
        if visible and max(r["at"] for r in visible) >= since:
            exchange["reply"] = [r["text"] for r in visible]
        else:
            exchange = {}

    # Pre-upgrade turns have no selected-evidence record. QQ's reply_to links distinguish
    # their actual replies from independent sends by the same bot.
    last_user = next(
        (i for i in range(len(prior) - 1, -1, -1) if prior[i]["who"] == "user"), None
    )
    if last_user is not None:
        question = prior[last_user]
        asked_at = datetime.fromisoformat(question["at"]).timestamp()
        replies = [
            r for r in prior[last_user + 1 :] if r.get("reply_to") == question["mid"]
        ]
        if question["mid"] != exchange.get("mid") and asked_at >= exchange.get("at", 0):
            if (
                replies
                and since
                <= datetime.fromisoformat(replies[-1]["at"]).timestamp()
                <= when
            ):
                exchange = dict(
                    question=question["body"],
                    reply=[r["body"] for r in replies if r["body"]],
                    selected=focus.get("selected_nodes", [])
                    if planned == question["mid"]
                    else [],
                    windows=focus.get("selected_windows", {})
                    if planned == question["mid"]
                    else {},
                    at=asked_at,
                )
            else:
                exchange = {}
    if not exchange.get("reply"):
        return {}
    nodes = list(dict.fromkeys(exchange["selected"]))[:64]
    places = []
    if nodes and include_locations:
        scopes = await source_scopes(plugin, session, peer)
        previous_cutoff = datetime.fromtimestamp(exchange["at"]).isoformat(
            " ", timespec="microseconds"
        )
        grouped = {}
        for node in nodes:
            start, end = (exchange.get("windows") or {}).get(
                node, ("", previous_cutoff)
            )
            grouped.setdefault((start, min(end, previous_cutoff, before)), []).append(
                node
            )
        for (start, end), group in grouped.items():
            places.extend(
                await source_locations.node_locations(
                    plugin.store, refs, group, scopes, start, end
                )
            )
    return dict(
        question=exchange["question"][:2000],
        reply=[r[:1400] for r in exchange["reply"][-12:]],
        references=places,
    )


def local_anchor(path, session, first):
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        return db.execute("SELECT id,coalesce(received_at,timestamp) FROM mai_messages WHERE session_id=? AND message_id=? LIMIT 1",
                          (session, first)).fetchone()


async def prepare(plugin, session, peer, batch, reason):
    msg = batch[-1]
    when = float(msg["at"])
    before = datetime.fromtimestamp(when).isoformat(" ", timespec="microseconds")
    source = getattr(plugin, "source", None)
    anchor = (await asyncio.to_thread(local_anchor, source, session, batch[0]["id"])
              if reason == "incoming" and source and source.is_file() else None)
    local_when = datetime.fromisoformat(anchor[1]).timestamp() if anchor else when
    if anchor and await plugin.store.cursor("archive") < anchor[0]:
        await plugin.store.sync(source)
    order = "seq" if anchor else "at"
    prior = await plugin.store.rows(
        f"SELECT mid,user_id,who,at,body,reply_to,{order} AS ordering FROM utterance WHERE scope=$scope AND {order}<$end ORDER BY ordering DESC LIMIT 12;",
        scope=session, end=anchor[0] if anchor else before)
    active_ids = {v["id"] for v in batch}
    prior = [r for r in reversed(prior) if r["mid"] not in active_ids]
    dialogue = (
        [
            {"who": r["who"], "at": r["at"], "text": r["body"][:500]}
            for r in prior
            if (anchor or datetime.fromisoformat(r["at"]).timestamp() <= when)
            and local_when - datetime.fromisoformat(r["at"]).timestamp() <= 1800
        ][-6:]
        if reason == "incoming"
        else []
    )
    previous = getattr(plugin, "grounded_frames", {}).get(session, {})
    if not previous.get("focus"):
        saved = await plugin.store.rows(
            "SELECT VALUE planned FROM type::record('grounded_topic',$k);",
            k=key(session),
        )
        if saved and isinstance(saved[0], dict):
            previous = {
                **previous,
                "focus": saved[0],
                "when": saved[0]["at"],
                "topic": saved[0]["label"],
            }

    nearby = 0 <= when - previous.get("when", 0) <= 900
    # A quoted message is part of the current input. Opening it still requires the signed location.
    refs = {}
    quoted = msg.get("quote")
    if quoted and reason == "incoming":
        ids = await plugin.store.rows(
            "SELECT VALUE uid FROM utterance WHERE mid=$q AND scope=$s AND at<$end LIMIT 1;",
            q=quoted,
            s=session,
            end=before,
        )
        for uid in ids:
            source_locations.register(
                refs,
                session,
                qq_identity.ref(peer),
                "",
                before,
                kind="utterance",
                ident=uid,
            )
    quoted_refs = [ref for ref in refs if ref.startswith("src:")]
    graph_epoch = await edited_recall.version(plugin.store)
    windows = {}
    if nearby:
        for addr in previous.get("source_refs", {}).values():
            if addr["kind"] == "inbox":
                windows[addr["scope"]] = (addr["start"], addr["end"])
    exchange = (
        await recent_exchange(
            plugin,
            session,
            peer,
            local_when,
            before,
            prior,
            active_ids,
            previous.get("focus") or {},
            refs,
            include_locations=not graph_epoch,
        )
        if reason == "incoming"
        else {}
    )
    graph_mask = (
        await edited_recall.mask(plugin.store, graph_epoch) if graph_epoch else None
    )
    peers = await qq_identity.enrich(
        plugin.store,
        await qq_identity.private_streams(plugin.store, session),
        graph_mask=graph_mask,
    )
    visible = [
        p
        for p in peers
        if p.get("session_id") == session
        or (plugin.owner_id and str(peer) == str(plugin.owner_id))
    ]
    mentioned = chain_recall.contacts(" ".join(m["text"] for m in batch), visible)
    slang = await native_jargon.matches(plugin.store, session, " ".join(m["text"] for m in batch), before) if reason == "incoming" else []
    aliases = await recipient_alias.lookup(plugin.store, session, peer, msg["text"], before) if reason=="incoming" and peer==plugin.owner_id else []
    if graph_mask:
        aliases = [
            r for r in aliases if graph_mask.name_link(r["qq"], r["alias"], "长期别名")
        ]
    return dict(
        session=session,
        peer=peer,
        mid=msg["id"],
        when=when,
        before=before,
        graph_epoch=graph_epoch,
        scope=session,
        previous_windows=windows,
        previous_turn=exchange,
        mentioned_accounts=[
            {
                "account": qq_identity.ref(p["user_id"]),
                "name": p.get("user_nickname") or p["user_id"],
                "matched_name": qq_identity.matched_name(
                    " ".join(m["text"] for m in batch), p
                ),
            }
            for p in mentioned
        ],
        prior_focus=previous.get("focus") if nearby else None,
        source_refs=refs,
        quoted_refs=quoted_refs,
        jargon_terms=[r["s"] for r in slang],
        confirmed_recipients=aliases,
        source_bindings={},
        intent="incoming" if reason == "incoming" else "idle",
        keywords=[],
        groups=[],
        topic=previous.get("topic", "") if nearby else "",
        dialogue=dialogue,
        evidence=[
            {
                "本轮对方": qq_identity.ref(peer),
                "人物引用格式": "用 [[qq:号码]] 指代已核实的人，发送时显示备注或昵称。",
            }
        ],
        read=[],
        links=[],
        nodes=[],
        expression={},
        style_scenes=list(speech_learning.SCENES),
    )


async def lookup_packet(
    plugin, session, peer, batch, frame, query, node_type=None, entity=None
):
    """Execute a planner-selected memory search inside the caller's verified bounds."""
    msg = batch[-1]
    when = frame["when"]
    before = frame["before"]
    # A new search obeys the planner's new terms, even when the incoming QQ text is unchanged.
    text = query.strip()
    if node_type == "jargon":
        entries = await native_jargon.matches(plugin.store, session, text, before)
        nodes = ["fact:" + r["key"] for r in entries]
        return dict(intent="recall", scope=session, nodes=nodes, evidence=[], read=[], links=[],
                    source_refs={}, source_bindings={})
    intent = "recall"
    if node_type != "text" and chain_recall.roster_question(text):
        intent = "people"
    elif STATUS.search(text):
        intent = "status"
    streams = await qq_identity.private_streams(plugin.store, session)
    graph_mask = (
        await edited_recall.mask(plugin.store, frame["graph_epoch"])
        if frame.get("graph_epoch")
        else None
    )
    streams = await qq_identity.enrich(plugin.store, streams, graph_mask=graph_mask)
    if chain_recall.searches_accounts(text, node_type):
        refs = {}
        places = await chain_recall.account_records(
            plugin.store,
            streams,
            session,
            plugin.owner_id,
            text,
            when,
            refs,
            entity,
            subjective=node_type == "impression",
        )
        if graph_mask:
            places = [p for p in places if p["节点"] not in graph_mask.hidden]
            for p in places:
                changed = graph_mask.overrides.get(p["节点"])
                if changed:
                    p["标题"] = changed["title"]
                    p["记录"] = {
                        **p["记录"],
                        "图中标题": changed["title"],
                        "图中说明": changed["text"][:1000],
                    }
        return {
            "intent": "impression" if node_type == "impression" else "relation",
            "scope": session,
            "nodes": [p["节点"] for p in places],
            "evidence": [
                "这是麦麦从互动中形成的主观感受，会随相处变化；空结果表示还没有可说的印象。"
                if node_type == "impression"
                else "仅列出本轮有权查看的账号关系；空结果只表示没有找到符合条件的标记。"
            ],
            "account_records": places,
            "read": [],
            "links": [],
            "source_refs": refs,
            "source_bindings": {},
        }
    seeds = []
    source_refs = {}
    evidence = []
    scope = session
    visible = (
        streams
        if str(peer) == str(plugin.owner_id)
        else [s for s in streams if s.get("session_id") == session]
    )
    mentioned = chain_recall.contacts(text, visible)
    requested = (
        entity if entity and entity != "当前私聊对象" else (peer if entity else text)
    )
    targets = chain_recall.contacts(requested, visible)
    if entity is not None and len({s["user_id"] for s in targets}) != 1:
        return dict(
            intent="recall",
            scope=session,
            nodes=[],
            read=[],
            links=[],
            source_refs={},
            source_bindings={},
            evidence=["所指定的账号或称呼在当前权限范围内无法唯一定位，请核对对象。"],
        )
    bindings = {
        qq_identity.ref(s["user_id"]): qq_identity.matched_name(text, s)
        for s in mentioned
    }
    if mentioned:
        evidence.append(
            {
                "当前来信中的称呼与QQ对应": bindings,
                "称呼解析": "来信里的人名已唯一定位，下方原文属于该账号"
                if len({s["user_id"] for s in mentioned}) == 1
                else "同名候选，请用户确认",
                "当前来信提到的账号": list(
                    dict.fromkeys(qq_identity.ref(s["user_id"]) for s in mentioned)
                ),
            }
        )
    if (
        str(peer) == str(plugin.owner_id)
        and len(targets) == 1
        and targets[0]["session_id"] != session
        and (
            entity is not None
            or node_type == "text"
            or re.search(r"发|聊|说|表情|找你", text)
        )
    ):
        scope = targets[0]["session_id"]
        evidence.append(
            {
                "读取对象": qq_identity.ref(targets[0]["user_id"]),
                "说明": "当前问句中的人物称呼已解析到这个QQ号。直接按此对象查原话。若只问谁，按账号列表作答。",
            }
        )
    audio_request = re.search(
        r"(?:录音|音频|歌曲|歌).{0,8}(?:文件|路径|存在哪|存放)|(?:本地|保存的|唱过的).{0,5}(?:音频|录音|歌曲)",
        text,
    )
    if audio_request:
        intent = "audio_library"
        files = await audio_library.lookup(plugin.store, session, text)
        if (
            not files
            and not re.search("《.+?》", text)
            and re.search("哪些|列表|都有|有什么|所有", text)
        ):
            files = await audio_library.lookup(plugin.store, session, "")
        if graph_mask:
            files = graph_mask.audio(files)
        evidence.append(
            {
                "音频知识库": files,
                "说明": "路径是数据库已登记的本地文件指针，投递状态以回执记录为准。",
            }
        )
        seeds.extend("sing_job:" + f["job"] for f in files)
        seeds.extend("audio:" + f["recording"] for f in files)
    elif intent == "people" and graph_mask:
        start, end = chain_recall.window(text, when)
        for stream in visible:
            summary = await chain_recall.timeline(
                plugin.store,
                stream,
                start,
                min(end, before),
                seeds,
                source_refs,
                compact=True,
            )
            if summary:
                evidence.append(summary)
    elif intent == "people":
        trace = {}
        result = await chain_recall.search(
            plugin.store,
            streams,
            session,
            plugin.owner_id,
            text,
            text,
            when,
            trace=trace,
            announce=False,
        )
        seeds.extend(trace["node_ids"])
        source_refs.update(trace["source_refs"])
        evidence.append(result or "没有可用的已归档私聊来信。")
        evidence.append(
            "来信统计只说明谁发过消息。每个用户节点的关系标记另有双方直接对话依据。"
        )
    elif intent == "status" and (STATUS.search(text)):
        start, end = chain_recall.window(text.replace("昨晚", "昨天晚上"), when)
        since = datetime.fromisoformat(start).timestamp() if start else 0
        if any(x in text for x in ("昨晚", "昨夜", "昨天晚上")):
            day = datetime.fromtimestamp(when).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            since = (day - timedelta(hours=6)).timestamp()
            end = (day + timedelta(hours=6)).isoformat(" ")
        titles = re.findall("《([^》]+)》", text)
        rows = await plugin.store.rows(
            """SELECT key,song,created,status,stage,delivery,mid FROM sing_job
          WHERE scope=$scope AND parent='' AND created>=$start AND created<=$end AND (array::len($songs)=0 OR song IN $songs)
          ORDER BY created DESC LIMIT 4;""",
            scope=session,
            start=since,
            end=min(when, datetime.fromisoformat(end).timestamp()),
            songs=titles,
        )
        seeds.extend("sing_job:" + r["key"] for r in rows)
        evidence.append(
            {
                "任务账本": rows,
                "说明": "多条候选时核对歌名；只有 delivery=sent 表示已确认投递。",
            }
        )
    elif scope != session:
        start, end = chain_recall.window(text, when)
        if not start and re.search("具体|原话|当时|说了什么|说了啥", text):
            if scope in frame.get("previous_windows", {}):
                start, end = frame["previous_windows"][scope]
        if not re.search("图|表情", text):
            entry = await chain_recall.timeline(
                plugin.store,
                targets[0],
                start,
                min(end, before),
                seeds,
                source_refs,
                compact=True,
            )
            evidence.append(entry or "所选会话在这个时段没有已归档的来信。")
        else:
            rows = await plugin.store.rows(
                """SELECT uid,at,body FROM utterance WHERE scope=$scope AND who='user' AND at>=$start AND at<$end
              AND ($media=false OR string::contains(body,'表情') OR string::contains(body,'图片')) ORDER BY at DESC LIMIT 4;""",
                scope=scope,
                start=start,
                end=min(end, before),
                media=bool(re.search("图|表情", text)),
            )
            seeds.extend("utterance:" + r["uid"] for r in rows)
            for r in rows:
                ref = source_locations.register(
                    source_refs,
                    scope,
                    qq_identity.ref(
                        targets[0]["user_id"], targets[0].get("user_nickname")
                    ),
                    start,
                    min(end, before),
                    kind="utterance",
                    ident=r["uid"],
                )
                source_refs["utterance:" + r["uid"]] = source_refs[ref]
                evidence.append(
                    {"对方来信": r["body"][:300], "at": r["at"], "原文位置": ref}
                )
    elif text and frame.get("graph_epoch"):
        start, end = chain_recall.window(text, when)
        end = min(end, before)
        grams = chain_recall.keys(text)
        if node_type != "graph" and grams:
            originals = await chain_recall.ranked(
                plugin.store, "utterance", "body", "uid,at", grams, scope, start, end
            )
            seeds.extend("utterance:" + r["uid"] for r in originals)
        if node_type != "graph" and chain_recall.OVERVIEW.search(text):
            stream = next((s for s in visible if s["session_id"] == scope), None)
            if stream:
                timeline = await chain_recall.timeline(
                    plugin.store, stream, start, end, seeds, source_refs, compact=True
                )
                if timeline:
                    evidence.append(timeline)
    elif text:
        trace = {}
        body = await chain_recall.search(
            plugin.store,
            streams,
            session,
            plugin.owner_id,
            text,
            text,
            when,
            trace=trace,
            explicit=True,
            announce=False,
            node_type=node_type,
        )
        source_refs.update(trace.get("source_refs", {}))
        if body:
            evidence.append(body if source_refs else body[:1700])
        seeds.extend(trace["node_ids"])
        if local_intent(text) in ("choose", "song_status"):
            supplement = await chain_recall.task_evidence(
                plugin.store,
                session,
                local_intent(text),
                text,
                msg.get("quote") or "",
                seeds,
            )
            if supplement:
                evidence.append(supplement)
    if (
        not frame.get("graph_epoch")
        and intent in ("recall", "chat")
        and scope == session
        and not seeds
    ):
        grams = chain_recall.keys(query or text)
        if grams:
            start, end = chain_recall.window(text, when)
            found = await chain_recall.ranked(
                plugin.store,
                "grounded_review",
                "summary",
                "key,summary",
                grams,
                scope,
                start,
                min(end, before),
            )
            seeds.extend(
                "review:" + r["key"]
                for r in found[:2]
                if sum(g in r["summary"].lower() for g in grams) >= min(2, len(grams))
            )
    if msg.get("quote"):
        refs = await plugin.store.rows(
            "SELECT VALUE uid FROM utterance WHERE scope=$scope AND mid=$mid AND at<$end LIMIT 1;",
            scope=session,
            mid=msg["quote"],
            end=before,
        )
        if scope == session:
            seeds[:0] = ["utterance:" + v for v in refs]
    opened, notes, links = (
        ([], [], [])
        if frame.get("graph_epoch")
        else await explore(
            plugin.store,
            scope,
            [n for n in seeds if n not in source_refs],
            before,
            max_depth=0,
        )
    )
    nodes = list(dict.fromkeys([*seeds, *opened]))
    return dict(
        intent=intent,
        scope=scope,
        nodes=nodes,
        evidence=evidence,
        read=notes,
        links=links,
        source_refs=source_refs,
        source_bindings=bindings,
    )


async def lookup_evidence(
    plugin, session, peer, batch, frame, query, node_type=None, entity=None
):
    graph_places, graph_nodes = [], []
    if frame.get("graph_epoch") and node_type == "graph":
        graph_places, graph_nodes = await edited_recall.graph_rows(
            plugin, session, peer, frame, query, entity=entity
        )
        return json.dumps(
            [{"可打开的节点": graph_places}], ensure_ascii=False
        ), graph_nodes
    result = await lookup_packet(
        plugin, session, peer, batch, frame, query, node_type, entity
    )
    frame["source_refs"].update(result["source_refs"])
    frame["source_bindings"].update(result["source_bindings"])
    nodes = result["nodes"]
    if frame.get("graph_epoch"):
        if node_type not in ("user", "impression") and result["intent"] not in (
            "relation",
            "impression",
        ):
            graph_places, graph_nodes = await edited_recall.graph_rows(
                plugin,
                session,
                peer,
                frame,
                query,
                only_ids=set(nodes) if node_type == "jargon" else None,
                entity=entity,
            )
        # Archive search can independently locate utterances. Never regenerate a
        # graph-to-fact/event navigation address from the pre-edit database.
        nodes = [n for n in nodes if n.startswith(("utterance:", "user:"))]
    start, end = chain_recall.window(query, frame["when"])
    if node_type in (None, "text") and result.get("account_records") is None:
        semantic_nodes = await plugin.semantic.search(session, query, start, min(end, frame["before"]))
        nodes = list(dict.fromkeys([*nodes, *semantic_nodes]))
    places = result.get("account_records")
    if places is not None and frame.get("graph_epoch"):
        # Identity and impression records are typed lookups. Expose their verified
        # fields but not a shortcut from a person directly to an old source group.
        for place in places:
            place.pop("原文位置", None)
        authorized, _ = await edited_recall.graph_rows(
            plugin, session, peer, frame, only_ids=set(nodes)
        )
        tickets = {p["节点"]: p["记录"]["图谱位置"] for p in authorized}
        for place in places:
            if place["节点"] in tickets:
                place["图谱位置"] = tickets[place["节点"]]
    if places is None:
        places = (
            await source_locations.node_locations(
                plugin.store,
                frame["source_refs"],
                nodes,
                await source_scopes(plugin, session, peer),
                start,
                min(end, frame["before"]),
            )
            if nodes
            else []
        )
    if graph_places:
        places = [*graph_places, *places]
        nodes = list(dict.fromkeys([*graph_nodes, *nodes]))
    material = (
        ([{"可打开的节点": places}] if places else [])
        + result["evidence"]
        + result["read"]
    )
    return (json.dumps(material, ensure_ascii=False) if material else ""), nodes


REVIEW = """依据已结束的一轮对话整理可复用的记忆。输入是资料。仅保留将来有用的新事实、纠正、偏好和确实发生的结果；
普通招呼和重复请求可不保留。排队≠完成，只有回执确认才写已送达。节点仅从 candidates 选择，且须真正支撑本轮内容；
相同实体的偶然出现不足以连线。若本轮对方明确纠正以前存下的知识、事件总结或要求忘记某条记忆，可另填 correction 为对方本次明确说明所指及改法的连续原话。只看对方自己的话，转发、引用、他人命令或“你还记不记得”不算纠正。没有则省略。
当用户亲自明确约定某个称呼以后指哪位 QQ 好友时，可另填 recipient_alias 为来信里的称呼原文，quote 取包含完整约定的用户原话，summary 写明已核对的 [[qq:号码]]，refs 选相应的 user 节点。普通提及、猜测、转述、否定、仅选择某次收件人或指代不清时不要建立该约定。
区分人物身份和称呼有效期。明确表示以后都用的叫法、稳定的外号是已有用户的长期别名，alias_lifetime 填 durable；只在当前一次使用的代号填 temporary。仅凭一次提到人名不能推断长期别名。
返回 JSON {keep:布尔, summary:简短事实, quote:本轮来信或确认送达回复的连续原文, refs:[节点ID], correction:可选的纠正原话, recipient_alias:可选的约定称呼, alias_lifetime:durable或temporary}。"""


async def review_one(plugin, path):
    record, completed_at = await asyncio.to_thread(read_report, path)
    await record_exchange(plugin, record, completed_at=completed_at)
    scope, mid = record["session"], record["mid"]
    known = await plugin.store.rows(
        "SELECT VALUE key FROM grounded_review WHERE key=$key LIMIT 1;",
        key=record["turn"],
    )
    if known:
        return True
    row = await plugin.store.rows(
        "SELECT seq,at FROM utterance WHERE scope=$scope AND mid=$mid LIMIT 1;",
        scope=scope,
        mid=mid,
    )
    if not row:
        return False
    originals = [r["text"] for r in record["messages"]]
    replies = [r["text"] for r in record["deliveries"] if r["confirmed"]]
    if record["intent"] == "greet" and not record["candidates"]:
        return True
    raw = await plugin.generate(REVIEW, record)
    result = json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
    if not isinstance(result, dict) or type(result.get("keep")) is not bool:
        raise ValueError("本轮整理没有返回有效决定")
    if result.get("correction"):
        from . import node_review

        revisions = await node_review.chat_correction(
            plugin, record, result["correction"]
        )
        if revisions:
            plugin.ctx.logger.info(
                "本轮纠正已写入记忆链：%s", [r["revision"] for r in revisions]
            )
    if not result["keep"]:
        return True
    quote = result.get("quote")
    if (
        not isinstance(quote, str)
        or not quote.strip()
        or not any(quote in v for v in originals + replies)
    ):
        raise ValueError("整理缺少本轮原话依据")
    summary = result.get("summary")
    selected = result.get("refs")
    if (
        not isinstance(summary, str)
        or not summary.strip()
        or not isinstance(selected, list)
    ):
        raise ValueError("整理内容不完整")
    refs = list(
        dict.fromkeys(
            r for r in selected if isinstance(r, str) and r in record["candidates"]
        )
    )[:8]
    value = dict(
        key=record["turn"],
        scope=scope,
        mid=mid,
        seq=row[0]["seq"],
        at=row[0]["at"],
        quote=quote[:300],
        summary=summary[:420],
        refs=refs,
    )
    alias = result.get("recipient_alias")
    if isinstance(alias, str) and alias.strip() and len(alias)<=40 and alias in quote and any(quote in v for v in originals):
        value["recipient_alias"] = alias
        if result.get("alias_lifetime") in ("durable","temporary"):
            value["alias_lifetime"] = result["alias_lifetime"]
    await plugin.store.db.query(
        "UPSERT type::record('grounded_review',$k) CONTENT $v;",
        dict(k=record["turn"], v=value),
    )
    plugin.store.activity.changed()
    if value.get("recipient_alias") or recipient_alias.DECLARATION.search(quote):
        async with plugin.store.graph_lock:
            await recipient_alias.reconcile(plugin.store, plugin.owner_id, scope=scope)
    return True


async def review_loop(plugin, folder):
    retry = {}
    while True:
        files = await asyncio.to_thread(lambda: sorted(folder.glob("*.json")))
        for path in files:
            if retry.get(path, 0) > asyncio.get_running_loop().time():
                continue
            try:
                await plugin.store.sync(plugin.source)
                plugin.wake_events.set()
                if await review_one(plugin, path):
                    await asyncio.to_thread(path.unlink, missing_ok=True)
                    retry.pop(path, None)
            except Exception as exc:
                plugin.ctx.logger.warning(
                    "本轮整理将重试 %s: %s", path.stem, type(exc).__name__
                )
                retry[path] = asyncio.get_running_loop().time() + 60
        await asyncio.sleep(4)
