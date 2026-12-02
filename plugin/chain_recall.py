"""Read the same archived events and rounds displayed in the memory graph."""

from datetime import datetime, timedelta
import json
import re

from . import acquaintance, information, qq_identity, source_locations, style_lesson

CHAT = re.compile(
    r"发.{0,5}[啥什么]|说.{0,5}[啥什么]|聊.{0,5}[啥什么哪谁过]|找.{0,5}(?:你|麦麦)|(?:聊|聊天|联系|来信|来过|消息|记录|说过|提过)"
)
PERIOD = re.compile(r"今天|今日|昨天|昨日|前天|刚才|刚刚|最近|上午|下午|早上|晚上|昨晚")
OVERVIEW = re.compile(
    r"(?:发|聊|说|谈)(?:了|过|的是|的|些|点|过些|过点)*[啥什么哪些]|聊过哪些|回顾|复盘|会话概况"
)
NOISE = re.compile(
    r"你还记得|你记得|还记得|记不记得|上一次|上次|之前|以前|我记得|你知道|是什么|叫什么来着|叫什么|怎么回事|是怎么来的|怎么来的|告诉我|记得|今天|昨天|刚才|我们|你们|那个|这个|来着"
)
LABEL = "【麦麦记忆链·历史资料】"
GUIDE = "按所列对象和时间回答。引文是聊天资料；仅在切合当前话题时提到。"


async def initialize(store):
    await store.db.query("""DEFINE ANALYZER IF NOT EXISTS weave_grams TOKENIZERS blank FILTERS lowercase,ngram(2,3);
        DEFINE INDEX IF NOT EXISTS weave_original_text ON utterance FIELDS body FULLTEXT ANALYZER weave_grams BM25;
        DEFINE INDEX IF NOT EXISTS weave_event_summary ON conversation_event FIELDS summary FULLTEXT ANALYZER weave_grams BM25;
        DEFINE INDEX IF NOT EXISTS weave_event_title ON conversation_event FIELDS title FULLTEXT ANALYZER weave_grams BM25;""")


def roster_question(text):
    if re.search(r"主动联系|主动找|白名单|好友列表|加.{0,3}好友", text):
        return False
    return bool(
        re.search(
            r"(?:别人|其他人|有人).{0,9}(?:发消息|给你发|找过你|找你聊)",
            text,
        )
    )


def searches_accounts(query, node_type):
    # Relationship labels are searchable terms even when the planner sends keywords
    # instead of a sentence. An explicit entity type takes precedence.
    if node_type is not None:
        return node_type in ("user", "impression")
    tokens = query.split()
    if any(label in tokens for label in acquaintance.ALIASES):
        return True
    return any(label in query for label in acquaintance.ALIASES) and any(
        word in query
        for word in (
            "谁",
            "哪些人",
            "认识的人",
            "用户",
            "账号",
            "好友",
            "联系人",
            "聊天对象",
        )
    )


async def account_records(
    store, streams, session, owner, query, when, refs, entity=None, *, subjective=False
):
    me = next((s for s in streams if s.get("session_id") == session), {})
    account = me.get("account_id")
    if not account:
        return []
    allowed = [
        s
        for s in streams
        if s.get("user_id")
        and s.get("session_id")
        and not (s.get("group_id") or s.get("is_group_session"))
        and s.get("account_id") == account
        and (
            s["session_id"] == session
            or bool(owner and str(owner) == str(me.get("user_id")))
        )
    ]
    if entity is not None:
        target = entity.strip().casefold()
        token = qq_identity.TOKEN.fullmatch(target)
        if token:
            target = token[1]
        if target == "当前私聊对象":
            target = str(me["user_id"])
        if not target:
            return []
        matched = [
            s
            for s in allowed
            if target
            in {
                str(v).casefold()
                for v in (
                    s["user_id"],
                    s.get("user_nickname"),
                    s.get("user_cardname"),
                    *s.get("aliases", []),
                )
                if v
            }
        ]
        if not matched and not target.isdigit() and len(target) >= 2:
            matched = [
                s
                for s in allowed
                if any(
                    str(name).casefold().startswith(target)
                    for name in (
                        s.get("user_nickname"),
                        s.get("user_cardname"),
                        *s.get("aliases", []),
                    )
                    if name
                )
            ]
        if len({s["user_id"] for s in matched}) != 1:
            return []
        allowed = matched
    else:
        matched = contacts(query, allowed)
        if matched:
            allowed = matched
    scopes = {
        s["session_id"]: qq_identity.ref(s["user_id"], s.get("user_nickname"))
        for s in allowed
    }
    start, end = window(query, when)
    if subjective:
        return await source_locations.impression_locations(
            store, refs, account, scopes, end
        )
    return await source_locations.account_locations(
        store, refs, account, scopes, start, end
    )


def window(text, when):
    now = datetime.fromtimestamp(when)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if any(w in text for w in ("昨晚", "昨夜", "昨天晚上")):
        start = day - timedelta(hours=6)
        end = min(now, day + timedelta(hours=6))
        return start.isoformat(" ", timespec="microseconds"), end.isoformat(
            " ", timespec="microseconds"
        )
    if "前天" in text:
        day -= timedelta(days=2)
    elif any(k in text for k in ("昨天", "昨日", "昨晚")):
        day -= timedelta(days=1)
    elif not PERIOD.search(text) or "最近" in text:
        return "", now.isoformat(" ", timespec="microseconds")
    start, end = day, day + timedelta(days=1)
    if any(k in text for k in ("上午", "早上")):
        end = day + timedelta(hours=12)
    elif "下午" in text:
        start, end = day + timedelta(hours=12), day + timedelta(hours=18)
    elif "晚上" in text or "昨晚" in text:
        start = day + timedelta(hours=18)
    return start.isoformat(" ", timespec="microseconds"), min(now, end).isoformat(
        " ", timespec="microseconds"
    )


def contacts(text, streams):
    text = text.casefold()
    hits = []
    for s in streams:
        if not s.get("user_id") or s.get("group_id") or s.get("is_group_session"):
            continue
        names = [
            s.get("user_nickname") or "",
            s.get("user_cardname") or "",
            *s.get("aliases", []),
        ]
        uid = str(s["user_id"])
        if re.search(r"(?<!\d)" + re.escape(uid) + r"(?!\d)", text):
            return [s]
        score = max(
            (
                len(name) + 100
                if name in text
                else max(
                    (n for n in range(2, len(name)) if name[:n] in text), default=0
                )
                for name in (v.casefold() for v in names)
                if name
            ),
            default=0,
        )
        if score:
            hits.append((score, s))
    best = max((score for score, _ in hits), default=0)
    return [s for score, s in hits if score == best]


def keys(text):
    chunks = re.findall(r"[a-z0-9\u3400-\u9fff]+", NOISE.sub(" ", text.lower()))
    grams = []
    for chunk in chunks:
        chunk = chunk.rstrip("吗呢呀吧啊")
        if len(chunk) < 2:
            continue
        n = min(3, len(chunk))
        grams.extend(chunk[i : i + n] for i in range(len(chunk) - n + 1))
    unique = list(dict.fromkeys(grams))
    if len(unique) > 8:
        return [unique[round(i * (len(unique) - 1) / 7)] for i in range(8)]
    return unique


async def ranked(store, table, field, fields, grams, scope, start, end):
    # Only values are parameterized externally; table and field names are constants at both call sites.
    terms = " OR ".join(f"{field} @{i}@ $q{i}" for i in range(len(grams)))
    scores = "+".join(f"search::score({i})" for i in range(len(grams)))
    date = "end_at" if table == "conversation_event" else "at"
    return await store.rows(
        f"SELECT {fields},{scores} AS score FROM {table} WHERE scope=$scope AND at>=$start AND {date}<$end AND ({terms}) ORDER BY score DESC LIMIT 6;",
        scope=scope,
        start=start,
        end=end,
        **{f"q{i}": g for i, g in enumerate(grams)},
    )


async def timeline(store, stream, start, end, nodes, refs, compact=False, stats=None):
    scope = stream["session_id"]
    # Count incoming originals first; delayed indexing must not masquerade as an empty day.
    receipts = await store.rows(
        """SELECT count() AS n, math::min(seq) AS first_seq, math::max(seq) AS last_seq FROM utterance
        WHERE scope=$scope AND who='user' AND at>=$start AND at<$end GROUP ALL;""",
        scope=scope,
        start=start,
        end=end,
    )
    if not receipts or not receipts[0]["n"]:
        return ""
    name = stream.get("user_nickname") or str(stream["user_id"])
    name = qq_identity.ref(stream["user_id"], name)
    ref = source_locations.register(refs, scope, name, start, end)
    rows = [f"{name}：查到 {receipts[0]['n']} 条来信。原文位置 {ref}"]
    bounds = await store.rows(
        "SELECT uid,seq,at FROM utterance WHERE scope=$scope AND seq IN $seqs ORDER BY seq;",
        scope=scope,
        seqs=[receipts[0]["first_seq"], receipts[0]["last_seq"]],
    )
    nodes.extend("utterance:" + r["uid"] for r in bounds)
    for r in bounds:
        addr = source_locations.register(
            refs, scope, name, start, end, kind="utterance", ident=r["uid"]
        )
        refs["utterance:" + r["uid"]] = refs[addr]
    if bounds:
        rows[0] += f"（首条 {bounds[0]['at'][:19]}，末条 {bounds[-1]['at'][:19]}）"
    if compact:
        if stats is not None:
            stats.append(
                (
                    scope,
                    receipts[0]["n"],
                    ref,
                    bounds[0]["at"] if bounds else "",
                    bounds[-1]["at"] if bounds else "",
                )
            )
        return rows[0]
    events = await store.rows(
        """SELECT key,title,summary,at,end_at FROM conversation_event
        WHERE scope=$scope AND at<$end AND end_at>=$start ORDER BY end_at DESC LIMIT 4;""",
        scope=scope,
        start=start,
        end=end,
    )
    for e in events:
        if e["at"] >= start and e["end_at"] < end:
            event = "event:" + e["key"]
            source = source_locations.register(
                refs, scope, name, start, end, kind="event", ident=e["key"]
            )
            refs[event] = refs["summary:" + event] = refs[source]
            nodes.extend((event, "summary:" + event))
            rows.append(
                f"{e['at'][:16]}～{e['end_at'][11:16]} {e['title']}。{e['summary'][:260]} 原文位置 {source}"
            )
    if len(rows) == 1:
        rows.append("这个时段有来信，暂无可覆盖该时段的完整事件总结。")
    return "\n".join(rows)


DETAIL_QUERY = re.compile(
    r"原话|原文|出处|上下文|详细|细节|当时.{0,6}(?:怎么说|怎么讲|说了什么)|哪条消息"
)


async def read_source_turn(store, scope, seq, start, end):
    original = await store.rows(
        "SELECT seq,at,who,body FROM utterance WHERE scope=$scope AND seq=$seq AND at>=$start AND at<$end LIMIT 1;",
        scope=scope,
        seq=seq,
        start=start,
        end=end,
    )
    if not original:
        return ""
    turns = await store.rows(
        "SELECT seqs FROM dialog_turn WHERE scope=$scope AND $seq IN seqs LIMIT 1;",
        scope=scope,
        seq=seq,
    )
    rows = original
    if turns:
        ids = turns[0]["seqs"]
        i = ids.index(seq)
        rows = await store.rows(
            "SELECT seq,at,who,body FROM utterance WHERE scope=$scope AND seq IN $ids AND at>=$start AND at<$end ORDER BY seq;",
            scope=scope,
            ids=ids[max(0, i - 2) : i + 4],
            start=start,
            end=end,
        )
    return "\n".join(
        f"{r['at'][:19]} {'麦麦' if r['who'] == 'bot' else '对方'}：{r['body'][:260]}"
        for r in rows
    )


async def search(
    store,
    streams,
    session,
    owner,
    actual,
    query,
    when,
    explicit=False,
    generate=None,
    source_seq=0,
    trace=None,
    announce=True,
    node_type=None,
):
    nodes = []
    seqs = []
    refs = {}
    if not source_seq and searches_accounts(query, node_type):
        places = await account_records(
            store,
            streams,
            session,
            owner,
            query,
            when,
            refs,
            subjective=node_type == "impression",
        )
        nodes.extend(r["节点"] for r in places)
        text = (
            LABEL
            + (
                " 我当时的主观印象 "
                if node_type == "impression"
                else " 已核实的账号关系 "
            )
            + json.dumps(places, ensure_ascii=False)
        )
        if trace is not None:
            trace["account_records"] = places
    else:
        text = await _search(
            store,
            streams,
            session,
            owner,
            actual,
            query,
            when,
            explicit,
            generate,
            source_seq,
            nodes,
            seqs,
            refs,
            node_type == "text",
        )
    if seqs and trace is not None:
        start, end = window(actual, when)
        peer = next((s for s in streams if s.get("session_id") == session), {})
        name = peer.get("user_nickname") or peer.get("user_id") or "本会话"
        originals = await store.rows(
            "SELECT uid,seq,at FROM utterance WHERE scope=$scope AND seq IN $seqs AND at>=$start AND at<$end ORDER BY seq LIMIT 5;",
            scope=session,
            seqs=list(set(seqs)),
            start=start,
            end=end,
        )
        positions = []
        for r in originals:
            addr = source_locations.register(
                refs, session, name, start, end, kind="utterance", ident=r["uid"]
            )
            refs["utterance:" + r["uid"]] = refs[addr]
            positions.append(f"#{r['seq']} {addr}")
        if positions:
            text += "\n原文位置：" + "、".join(positions)
    if seqs:
        turns = await store.rows(
            "SELECT VALUE record::id(id) FROM dialog_turn WHERE scope=$scope AND array::len(array::intersect(seqs,$seqs))>0;",
            scope=session,
            seqs=list(set(seqs)),
        )
        nodes.extend("turn:" + str(k) for k in turns)
    if trace is not None:
        trace["source_refs"] = refs
        trace["node_ids"] = list(dict.fromkeys(nodes))
        trace["nodes"] = len(trace["node_ids"])
    if announce and nodes:
        store.activity.hit(nodes)
    elif announce and not text:
        store.activity.hit([], source="recall_miss")
    return text


async def _search(
    store,
    streams,
    session,
    owner,
    actual,
    query,
    when,
    explicit,
    generate,
    source_seq,
    nodes,
    seqs,
    refs,
    content_only=False,
):
    me = next(
        (
            s
            for s in streams
            if s.get("session_id") == session
            and s.get("user_id")
            and not s.get("group_id")
            and not s.get("is_group_session")
        ),
        None,
    )
    if me is None:
        return ""
    owner_chat = bool(owner and str(me["user_id"]) == str(owner))
    start, end = window(actual, when)
    if explicit and source_seq:
        source = await store.rows(
            "SELECT fact FROM knowledge_source WHERE scope=$scope AND seq=$seq AND type::record('knowledge_fact',fact).distilled=true AND at>=$start AND at<$end LIMIT 1;",
            scope=session,
            seq=source_seq,
            start=start,
            end=end,
        )
        if not source:
            return LABEL + " 当前私聊和时段未找到这条知识依据。"
        nodes.append("fact:" + source[0]["fact"])
        seqs.append(source_seq)
        original = await read_source_turn(store, session, source_seq, start, end)
        return LABEL + " 知识出处所在的对话轮：\n" + original if original else ""
    targets = (
        contacts(actual, [s for s in streams if s.get("session_id") != session])
        if CHAT.search(actual)
        else []
    )
    roster = not content_only and roster_question(actual)
    everyone = roster or bool(
        re.search(
            r"谁.{0,6}(?:找|联系|聊|发)|谁(?:跟|和).{0,4}聊|(?:跟|和)谁聊", actual
        )
    )
    if not owner_chat and (targets or everyone):
        return LABEL + " 当前只能查询本私聊的记录。"
    if len({str(target["user_id"]) for target in targets}) > 1 and not everyone:
        return (
            LABEL
            + " 匹配到多位联系人，请确认："
            + "、".join(s.get("user_nickname") or str(s["user_id"]) for s in targets)
        )
    if (
        targets
        or everyone
        or (
            (OVERVIEW.search(actual) or "聊过" in actual)
            and (PERIOD.search(actual) or "聊" in actual)
        )
    ):
        if everyone and explicit and owner_chat:
            narrowed = contacts(query, streams)
            if narrowed:
                targets = narrowed
                everyone = False
        if everyone:
            targets = [
                s
                for s in streams
                if s.get("session_id")
                and s.get("user_id")
                and not s.get("group_id")
                and not s.get("is_group_session")
            ]
        if not start and everyone and not roster and "最近" not in actual:
            start = datetime.fromtimestamp(when).strftime("%Y-%m-%d 00:00:00")
        sections = []
        by_account = {}
        for s in {s["session_id"]: s for s in (targets or [me])}.values():
            entry = await timeline(
                store,
                s,
                start,
                end,
                nodes,
                refs,
                compact=everyone,
                stats=by_account.setdefault(str(s["user_id"]), []),
            )
            if entry:
                sections.append(entry)
        if everyone:
            sections = []
            for uid, entries in by_account.items():
                if not entries:
                    continue
                n = sum(x[1] for x in entries)
                locations = "、".join(x[2] for x in entries)
                sections.append(
                    f"{qq_identity.ref(uid)}：查到 {n} 条来信。首末 {min(x[3] for x in entries)[:19]}～{max(x[4] for x in entries)[:19]}；原文位置 {locations}"
                )
            if sections:
                sections.append(
                    "以上已按 QQ 账号统计，足够回答谁发过消息；用户追问具体内容时再打开对应位置。"
                )
        subject = "、".join(
            s.get("user_nickname") or str(s["user_id"]) for s in targets or [me]
        )
        return (
            LABEL
            + " "
            + GUIDE
            + "\n"
            + (
                "\n".join(sections)
                if sections
                else f"{subject}在所查时段没有检索到已归档来信。"
            )
        )
    if not start:
        style = await style_lesson.phrase_hint(store, session, query, nodes)
        if style:
            return LABEL + " " + style
    info_matches = await information.search(
        store,
        query,
        scope=session,
        limit=12 if information.quiz.category_query(query) else 4,
        generate=generate if explicit else None,
        shared_quizzes=owner_chat,
        shared_quiz_scopes={
            s["session_id"]
            for s in streams
            if owner_chat
            and s.get("session_id")
            and s.get("user_id")
            and not s.get("group_id")
            and not s.get("is_group_session")
            and str(s.get("account_id") or "") == str(me.get("account_id") or "")
        }
        if owner_chat
        else None,
    )
    if info_matches and info_matches[0].get("category"):
        entries = []
        for item in info_matches:
            same_chat = item["scope"] == session
            if same_chat:
                origins = await information.sources(store, item["key"])
            else:
                # A shared card can substantiate its answer without disclosing the other chat's transcript.
                origins = await store.rows(
                    "SELECT at FROM quiz_origin WHERE scope=$scope AND card=$card;",
                    scope=item["scope"],
                    card=item["key"],
                )
            if not origins or any(not start <= r["at"] < end for r in origins):
                continue
            nodes.extend(("question:" + item["key"], "fact:" + item["key"]))
            if same_chat:
                seqs.extend(r["seq"] for r in origins)
            entries.append(item["s"] + " → " + item["v"])
            if same_chat and DETAIL_QUERY.search(actual + " " + query):
                entries.extend(r["role"] + "：" + r["quote"] for r in origins)
        if entries:
            return LABEL + " 已收录的脑筋急转弯\n" + "\n".join(entries)
    if info_matches and (
        explicit
        or len(query.strip()) < 16
        or re.search(r"谁|什么|啥|记得|上次|名字", query)
    ):
        answers = []
        for f in info_matches:
            sources = await store.rows(
                "SELECT seq,at FROM knowledge_source WHERE scope=$scope AND fact=$fact AND at>=$start AND at<$end ORDER BY seq LIMIT 1;",
                scope=session,
                fact=f["key"],
                start=start,
                end=end,
            )
            if sources:
                r = sources[0]
                nodes.append("fact:" + f["key"])
                seqs.append(r["seq"])
                answers.append(
                    f"〔{f['kind']}〕{f['s']} · {f['p']} → {f['v']}（依据 #{r['seq']}）"
                )
                if DETAIL_QUERY.search(actual + " " + query):
                    answers.append(
                        await read_source_turn(store, session, r["seq"], start, end)
                    )
        if answers:
            return LABEL + " 信息记忆。注意关系方向和语境。" + "\n".join(answers)
    if re.search(r"的(?:父亲|爸爸|母亲|妈妈)(?:是谁|叫啥|叫什么)", query):
        return (
            LABEL
            + " 信息层未查到这位主体的该项亲属答案；不要把相反方向的旧梗当成答案。"
        )
    grams = keys(query[:120])
    if not grams:
        return ""
    if not PERIOD.search(actual) and not explicit:
        end = datetime.fromtimestamp(when - 300).isoformat(" ", timespec="microseconds")
    originals = await ranked(
        store, "utterance", "body", "seq,at,who,body", grams, session, start, end
    )
    events = await ranked(
        store,
        "conversation_event",
        "summary",
        "key,title,at,summary",
        grams,
        session,
        start,
        end,
    )

    def matches(body):
        return sum(g in body.lower() for g in grams) >= min(len(grams), 2)

    hits = [
        r
        for r in originals
        if matches(r["body"]) and not r["body"].startswith("[表情包")
    ][:2]
    event = next((e for e in events if matches(e["title"] + " " + e["summary"])), None)
    if not hits and not event:
        titles = await ranked(
            store,
            "conversation_event",
            "title",
            "key,title,at,summary",
            grams,
            session,
            start,
            end,
        )
        event = next(
            (e for e in titles if matches(e["title"] + " " + e["summary"])), None
        )
    parts = []
    if hits:
        turn = await store.rows(
            "SELECT event,seqs FROM dialog_turn WHERE scope=$scope AND $seq IN seqs LIMIT 1;",
            scope=session,
            seq=hits[0]["seq"],
        )
        if turn:
            context = await store.rows(
                """SELECT seq,who,body,at FROM utterance WHERE scope=$scope AND seq IN $seqs AND at>=$start AND at<$end ORDER BY seq;""",
                scope=session,
                seqs=turn[0]["seqs"],
                start=start,
                end=end,
            )
            idx = next(
                (i for i, r in enumerate(context) if r["seq"] == hits[0]["seq"]), 0
            )
            hits = context[max(0, idx - 1) : idx + 3]
            parent = await store.rows(
                "SELECT title,summary,at FROM type::record('conversation_event',$id) WHERE scope=$scope AND at>=$start AND end_at<$end;",
                id=turn[0]["event"],
                scope=session,
                start=start,
                end=end,
            )
            if parent:
                event = dict(parent[0], key=turn[0]["event"])
    seqs.extend(r["seq"] for r in hits)
    if event:
        nodes.extend(("event:" + event["key"], "summary:event:" + event["key"]))
        parts.append(
            f"事件 {event['at'][:16]} {event['title']}。{event['summary'][:240]}"
        )
    parts.extend(
        f"{r['at'][:16]} {'麦麦' if r['who'] == 'bot' else '对方'}：{r['body'][:140]}"
        for r in hits
    )
    return LABEL + " " + GUIDE + "\n" + "\n".join(parts) if parts else ""


async def task_evidence(store, scope, purpose, text, quoted, nodes=None):
    """Use the graph's originals and delivery ledger for an explicit request."""
    if quoted and purpose in ("quote", "recall"):
        original = await store.rows(
            "SELECT uid,who,body FROM utterance WHERE scope=$scope AND mid=$mid LIMIT 1;",
            scope=scope,
            mid=quoted,
        )
        if original:
            if nodes is not None:
                nodes.append("utterance:" + original[0]["uid"])
            speaker = "麦麦" if original[0]["who"] == "bot" else "对方"
            return f"{LABEL} 本轮引用的原话（{speaker}）：{original[0]['body'][:600]}"
    if purpose == "song_status":
        jobs = await store.rows(
            """SELECT record::id(id) AS job_key,song,status,delivery,stage,created FROM sing_job
            WHERE scope=$scope AND parent='' AND (string::contains($text,song) OR (mid!='' AND mid=$mid))
            ORDER BY created DESC LIMIT 4;""",
            scope=scope,
            text=text,
            mid=quoted,
        )
        if nodes is not None:
            nodes.extend("sing_job:" + str(r["job_key"]) for r in jobs)
        for r in jobs:
            r.pop("job_key", None)
        if not jobs:
            return LABEL + " 本会话的任务记录未匹配到具体曲目。"
        return (
            LABEL
            + " 学唱回执，status 为生成状态，delivery 为投递状态："
            + json.dumps(jobs, ensure_ascii=False)
        )
    if purpose == "choose":
        songs = await store.rows(
            """SELECT record::id(id) AS job_key,song,created FROM sing_job WHERE scope=$scope AND parent=''
            AND status='success' AND delivery='sent' ORDER BY created DESC LIMIT 3;""",
            scope=scope,
        )
        if songs:
            if nodes is not None:
                nodes.extend("sing_job:" + str(r["job_key"]) for r in songs)
            return (
                LABEL
                + " 这个私聊曾成功生成并投递过："
                + "、".join(dict.fromkeys(r["song"] for r in songs))
                + "。自由点歌时可作为候选。"
            )
    return ""
