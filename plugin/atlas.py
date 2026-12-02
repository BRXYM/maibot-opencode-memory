"""Read-only projection of the complete conversation network for the admin WebUI."""

from collections import defaultdict
from uuid import uuid4

from .memory import key
from .person_identity import account_node
from . import audio_library, graph_editor, qq_identity, quiz, speech_learning
from .personality_graph import normalized
from .viewer import acquaintance_details, impression_details


async def network(store, private_streams=()):
    events = await store.rows("""SELECT key,title,scope,first_seq,at,end_at,summary,purpose,change,style_examples
        FROM conversation_event ORDER BY at,first_seq;""")
    turns = await store.rows("""SELECT key,event,scope,first_seq,seqs,preview,at FROM dialog_turn
        ORDER BY at,first_seq;""")
    messages = await store.rows("""SELECT uid,seq,scope,mid,at,quote_mid,reply_to,platform,user_id,user_nickname,who
        FROM utterance ORDER BY seq;""")
    # The first round and its event intentionally share a storage key in two distinct tables.
    for e in events:
        e["key"] = "event:" + e["key"]
    for t in turns:
        t["record"] = t["key"]
        t["key"] = "turn:" + t["record"]
        t["event"] = "event:" + t["event"]
    # A message id is meaningful in its original chat. A user identity spans chats on the same platform.
    event_ids = {e["key"] for e in events}
    owner = {
        (t["scope"], seq): t
        for t in turns
        if t["event"] in event_ids
        for seq in t["seqs"]
    }
    by_mid = {
        (m["scope"], m["mid"]): owner[(m["scope"], m["seq"])]
        for m in messages
        if (m["scope"], m["seq"]) in owner
    }
    people, edges = {}, {}
    quoted_by = defaultdict(set)

    def link(a, b, kind, at=None, until=None, time_name=None):
        if a == b:
            return
        entry = edges.setdefault((a, b, kind), dict(type="link", a=a, b=b, kind=kind))
        dates = [t for t in (entry.get("at"), entry.get("until"), at, until) if t]
        if dates:
            entry.update(
                at=min(dates),
                until=max(dates),
                time_name=time_name or entry.get("time_name", "关联时间"),
            )

    for m in messages:
        turn = owner.get((m["scope"], m["seq"]))
        if not turn:
            continue
        if m.get("at"):
            turn["start_at"] = min(turn.get("start_at", m["at"]), m["at"])
            turn["end_at"] = max(turn.get("end_at", m["at"]), m["at"])
        if m.get("quote_mid"):
            quoted_by[m["scope"], m["quote_mid"]].add((turn["event"], turn["key"]))
        if m["who"] == "user" and m.get("user_id"):
            person = account_node(m.get("platform"), m["user_id"])
            people[person] = dict(
                type="person",
                id=person,
                label=str(m["user_id"])
                if m.get("platform") == "qq"
                and qq_identity.ACCOUNT.fullmatch(str(m["user_id"]))
                else m.get("user_nickname") or m["user_id"],
            )
            link(turn["event"], person, "参与发言", m.get("at"), time_name="发言时间")
        for ref, kind in (
            (m.get("quote_mid"), "引用"),
            (m.get("reply_to"), "回复目标"),
        ):
            dest = by_mid.get((m["scope"], ref)) if ref else None
            if (
                dest
                and dest["key"] != turn["key"]
                and (kind == "引用" or ref != m.get("quote_mid"))
            ):
                link(turn["key"], dest["key"], kind, m.get("at"), time_name="回复时间")

    # Bot-only rounds still have a known conversation counterpart if the host registers the private stream.
    peers = {
        s["session_id"]: s
        for s in private_streams
        if s.get("session_id")
        and s.get("user_id")
        and not s.get("group_id")
        and not s.get("is_group_session")
    }
    for e in events:
        peer = peers.get(e["scope"])
        if peer:
            uid = str(peer["user_id"])
            pid = account_node(peer.get("platform"), uid)
            people.setdefault(
                pid,
                dict(
                    type="person",
                    id=pid,
                    label=uid
                    if qq_identity.ACCOUNT.fullmatch(uid)
                    else peer.get("user_nickname") or uid,
                ),
            )
            if (e["key"], pid, "参与发言") not in edges:
                link(
                    e["key"], pid, "私聊对象", e.get("at"), e.get("end_at"), "事件时段"
                )

    times = {(m["scope"], m["seq"]): m.get("at") for m in messages}
    contributions = await store.rows("""SELECT in.tid AS tid,in.label AS label,eid,descriptor
        FROM facet_evidence ORDER BY eid;""")
    event_map = {e["key"]: e for e in events}
    authors = {
        (m["scope"], m["seq"]): account_node(m.get("platform"), m["user_id"])
        for m in messages
        if m["who"] == "user" and m.get("user_id")
    }
    facets = {}
    shared = await speech_learning.project(store)
    shared_ids = {
        speech_learning.normalized(n["label"]): n["id"] for n in shared.values()
    }
    if shared:
        root = "facet:learned-speech"
        facets[root] = dict(type="facet", id=root, label="麦麦的说话风格")
        for card in shared.values():
            sid = card["id"]
            facets[sid] = card
            for lesson in card["lessons"]:
                link(root, sid, "习得表达", lesson["used_at"])
                for field, reason in (
                    ("teacher", "表达示范"),
                    ("practice", "实际用法"),
                ):
                    turn = owner.get((lesson["scope"], lesson.get(field)))
                    if turn:
                        link(
                            sid,
                            turn["key"],
                            reason,
                            times.get((lesson["scope"], lesson[field])),
                        )
                        link(sid, turn["event"], "学习场合", lesson["used_at"])

    for row in contributions:
        e = event_map.get("event:" + row["eid"])
        change = (e or {}).get("change") or {}
        if not change.get("trait"):
            continue
        if row["descriptor"] != key(
            change.get("kind", "tendency"), normalized(change["trait"])
        ):
            continue
        fid = "facet:" + row["tid"]
        facets.setdefault(fid, dict(type="facet", id=fid, label=row["label"]))
        link(
            fid,
            e["key"],
            change["direction"],
            e.get("at"),
            e.get("end_at"),
            "依据事件时段",
        )
        link(
            "summary:" + e["key"],
            fid,
            "形成人格描述",
            times.get((e["scope"], change.get("seq"))),
            time_name="依据消息时间",
        )
        if change.get("kind") == "style":
            for example in e.get("style_examples") or []:
                sid = shared_ids.get(
                    speech_learning.normalized(example["phrase"])
                ) or "style:" + key(e["scope"], example["phrase"])
                node = facets.setdefault(
                    sid,
                    dict(
                        type="facet",
                        id=sid,
                        label=example["phrase"],
                        style=True,
                        lessons=[],
                    ),
                )
                node["lessons"] = [
                    l
                    for l in node["lessons"]
                    if (l["scope"], l["practice"]) != (e["scope"], example["practice"])
                ]
                node["lessons"].append(
                    dict(
                        **example,
                        scope=e["scope"],
                        trait=change["trait"],
                        effect=change["effect"],
                        event=e["key"],
                    )
                )
                link(fid, sid, "风格示例", example["used_at"])
                link(
                    sid, e["key"], "学习场合", example["taught_at"], example["used_at"]
                )
                for field, reason in (
                    ("teacher", "表达示范"),
                    ("practice", "实际用法"),
                ):
                    turn = owner.get((e["scope"], example[field]))
                    if turn:
                        link(
                            sid,
                            turn["key"],
                            reason,
                            times.get((e["scope"], example[field])),
                        )
        user = authors.get((e["scope"], change.get("seq")))
        if user in people:
            link(
                fid,
                user,
                "来自该用户的反馈",
                times.get((e["scope"], change.get("seq"))),
                time_name="反馈时间",
            )
        for field, kind in (("seq", "用户依据"), ("practice", "麦麦实践")):
            source = owner.get((e["scope"], change.get(field)))
            if source:
                link(
                    fid,
                    source["key"],
                    kind,
                    times.get((e["scope"], change.get(field))),
                    time_name="依据消息时间",
                )

    for r in await store.rows("SELECT scope,source,target FROM history_link;"):
        source = owner.get((r["scope"], r["source"]))
        dest = owner.get((r["scope"], r["target"]))
        if source and dest and source["event"] != dest["event"]:
            at = times.get((r["scope"], r["source"]))
            link(source["key"], dest["key"], "重提旧事", at, time_name="重提时间")
            link(source["event"], dest["event"], "重提旧事", at, time_name="重提时间")
    jobs = await store.rows(
        "SELECT key,scope,trigger,delivery_scope,mid,song,delivery,receiver FROM sing_job WHERE parent='';"
    )
    subjects = {}
    for j in jobs:
        if not j.get("song"):
            continue
        trigger = by_mid.get((j.get("scope"), j.get("trigger")))
        sent = (
            by_mid.get((j.get("delivery_scope"), j.get("mid")))
            if j["delivery"] == "sent"
            else None
        )
        for t in (trigger, sent):
            if t:
                sid = "song:" + key(j["song"])
                subjects[sid] = dict(type="subject", id=sid, label=j["song"])
                link(t["event"], sid, "相关曲目")
        if trigger and sent:
            link(trigger["key"], sent["key"], "歌曲投递")
        if j["delivery"] == "sent" and j.get("mid"):
            for ev, turn_id in quoted_by.get((j.get("delivery_scope"), j["mid"]), ()):
                sid = "song:" + key(j["song"])
                subjects[sid] = dict(type="subject", id=sid, label=j["song"])
                link(ev, sid, "引用的歌曲")
                if trigger:
                    link(turn_id, trigger["key"], "引用点歌结果")
        if trigger and j.get("receiver") and j["delivery"] == "sent":
            pid = account_node("qq", j["receiver"])
            people.setdefault(pid, dict(type="person", id=pid, label=j["receiver"]))
            if (trigger["event"], pid, "参与发言") not in edges:
                link(
                    trigger["event"],
                    pid,
                    "歌曲投递对象",
                    trigger.get("start_at"),
                    trigger.get("end_at"),
                    "关联点歌时段",
                )
    information = await store.rows(
        "SELECT key,scope,s,p,v,kind,q,alias,subject_id,value_id,question_id,subject_person,value_person FROM knowledge_fact WHERE distilled=true;"
    )
    information.extend(await quiz.cards(store))
    active_facts = {f["key"] for f in information}
    times_by_turn = {
        t["key"]: sorted(
            t["seqs"], key=lambda seq: (times.get((t["scope"], seq)) or "", seq)
        )
        for t in turns
    }
    origins = await store.rows(
        "SELECT scope,seq,uid,fact,at,role FROM knowledge_source ORDER BY seq;"
    )
    answer_knowledge = defaultdict(set)
    for r in origins:
        if r["fact"] in active_facts:
            answer_knowledge[r["scope"], r["seq"]].add(r["fact"])
    origins.extend(
        await store.rows(
            "SELECT scope,seq,uid,card AS fact,at,role FROM quiz_origin ORDER BY seq;"
        )
    )
    for source in origins:
        if source["fact"] not in active_facts:
            continue
        turn = owner.get((source["scope"], source["seq"]))
        if turn:
            fact = "fact:" + source["fact"]
            if source.get("role") in ("答案", "题面和答案"):
                for other in answer_knowledge[source["scope"], source["seq"]]:
                    link(
                        fact,
                        "fact:" + other,
                        "答案关联知识",
                        source["at"],
                        time_name="回答时间",
                    )
            link(fact, turn["key"], "信息原文", source["at"], time_name="原话时间")
            e = edges[(fact, turn["key"], "信息原文")]
            e.setdefault("sources", []).append(
                dict(
                    uid=source["uid"],
                    role=source.get("role"),
                    seq=source["seq"],
                    at=source["at"],
                    offset=24 * (times_by_turn[turn["key"]].index(source["seq"]) // 24),
                )
            )
            link(fact, turn["event"], "信息出处", source["at"])
    # Attach reviewed references to the real round which supplied their source.
    reviewed = await store.rows("SELECT key,scope,mid,at,refs FROM grounded_review;")
    evidence_turn = {
        "utterance:" + m["uid"]: t["key"]
        for m in messages
        if m.get("uid") and (t := owner.get((m["scope"], m["seq"])))
    }
    for r in reviewed:
        if t := by_mid.get((r["scope"], r["mid"])):
            evidence_turn["review:" + r["key"]] = t["key"]
    for j in jobs:
        if t := by_mid.get((j.get("scope"), j.get("trigger"))):
            if j.get("key"):
                evidence_turn["sing_job:" + j["key"]] = t["key"]
    for review in reviewed:
        source = by_mid.get((review["scope"], review["mid"]))
        if source:
            for target in review["refs"]:
                target = evidence_turn.get(target, target)
                if target.startswith(
                    ("event:", "turn:", "fact:", "question:", "summary:", "facet:")
                ):
                    link(source["key"], target, "本轮记忆依据", review["at"])
    names = {}
    accounts = {s["account_id"] for s in peers.values() if s.get("account_id")}
    identities = await store.rows("SELECT qq FROM qq_identity;")
    qqs = {r["qq"] for r in identities}
    relationships = await acquaintance_details(store, accounts, qqs)
    impressions = await impression_details(store, peers.values(), qqs)
    for r in identities:
        qq = r["qq"]
        pid = account_node("qq", qq)
        people[pid] = dict(type="person", id=pid, label=qq, qq=qq)
        if qq in relationships:
            people[pid]["acquaintances"] = relationships[qq]
        if qq in impressions:
            people[pid]["impressions"] = impressions[qq]
    observations = {}
    for m in messages:
        if (
            m.get("platform") == "qq"
            and m["who"] == "user"
            and m.get("user_nickname")
            and m.get("at")
        ):
            dates = observations.setdefault(
                (str(m["user_id"]), m["user_nickname"]), [m["at"], m["at"]]
            )
            dates[0] = min(dates[0], m["at"])
            dates[1] = max(dates[1], m["at"])
    for r in await store.rows(
        "SELECT in.qq AS qq,in.nickname AS current_name,out.label AS label,role,at,scope,declaration_mid FROM qq_named;"
    ):
        pid = account_node("qq", r["qq"])
        label = r["label"]
        nid = "word:qq-name:" + key(label)
        names[nid] = dict(type="account_name", id=nid, label=label)
        if r["role"] == "confirmed_alias":
            link(pid, nid, "长期别名", r.get("at"), time_name="别名确认时间")
            if origin := by_mid.get((r["scope"], r["declaration_mid"])):
                link(nid, origin["key"], "别名确认原话", r.get("at"), time_name="确认时间")
            continue
        role = (
            "好友备注"
            if r["role"] == "remark"
            else ("当前昵称" if label == r.get("current_name") else "曾用昵称")
        )
        dates = (
            observations.get((r["qq"], label), (None, None))
            if r["role"] == "nickname"
            else (None, None)
        )
        link(pid, nid, role, *dates, time_name="昵称出现时间")
    assets, recordings = await audio_library.graph(store)
    for r in recordings:
        turn = by_mid.get((r["scope"], r["trigger"]))
        if turn:
            link(turn["key"], "audio:" + r["recording"], "点歌原话", turn.get("at"))
    return (
        [dict(type="event", **e) for e in events]
        + [
            dict(
                type="turn",
                id=t["key"],
                record=t["record"],
                event=t["event"],
                scope=t["scope"],
                at=t.get("start_at", t.get("at")),
                end_at=t.get("end_at"),
                preview=t.get("preview", ""),
                n=len(t["seqs"]),
            )
            for t in turns
            if t["event"] in event_ids
        ]
        + [dict(type="fact", **f) for f in information]
        + list(facets.values())
        + list(people.values())
        + list(names.values())
        + assets
        + list(subjects.values())
        + list(edges.values())
        + await graph_editor.records(store)
    )


class Atlas:
    def __init__(self, store):
        self.store = store
        self.snapshots = {}

    @staticmethod
    def row_key(r):
        if r["type"] == "link":
            return ["link", r["a"], r["b"], r["kind"]]
        return [r["type"], r.get("id") or r["key"]]

    def cache(self, items):
        token = uuid4().hex
        if len(self.snapshots) >= 8:
            self.snapshots.pop(next(iter(self.snapshots)))
        self.snapshots[token] = items
        return token

    async def delta(self, snapshot, streams):
        old = self.snapshots.get(snapshot)
        rows = await network(self.store, streams)
        if old is not None:
            previous = {tuple(self.row_key(r)): r for r in old}
            fresh = {tuple(self.row_key(r)): r for r in rows}
            updates = [r for k, r in fresh.items() if previous.get(k) != r]
            removed = list(previous.keys() - fresh.keys())
            if not updates and not removed:
                return dict(snapshot=snapshot, updates=[], removed=[])
            if len(updates) + len(removed) <= 64:
                return dict(snapshot=self.cache(rows), updates=updates, removed=removed)
        return dict(snapshot=self.cache(rows), reset=True)

    async def page(self, snapshot="", offset=0, private_streams=()):
        if not snapshot:
            snapshot = self.cache(await network(self.store, private_streams))
        if snapshot not in self.snapshots:
            raise ValueError("视图快照已过期，请刷新")
        items = self.snapshots[snapshot]
        # Paginate the wire payload, never truncate the visible network by user or event count.
        end = min(len(items), offset + 80)
        return dict(
            snapshot=snapshot,
            items=items[offset:end],
            next=end if end < len(items) else None,
        )
