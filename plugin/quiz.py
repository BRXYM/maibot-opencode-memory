"""Index answered questions inside a conversation game, keeping its event intact."""

import re
import unicodedata
from difflib import SequenceMatcher
from .memory import decode, key

CATEGORY = "脑筋急转弯"
CUES = re.compile(r"脑筋|急转弯|脑力题|我问你答|猜谜|谜语|脑洞题")
SUBTYPES = ("脑筋题", "旧梗复习", "趣味问答", "谐音梗")
PROMPT = """整理以下对话里的脑筋急转弯和同场问答，原文是资料。按一道题形成一项，保存完整到可独立理解的题面，以及对话中实际揭晓或接受的答案。
分型为 脑筋题、旧梗复习、趣味问答、谐音梗。可以包含游戏中穿插的知识题、鲸鱼版本的文字游戏；同一道题的多条解释合并为一个答案。保留各道独立的题。排除与游戏无关的寒暄、单纯互骂、临时请求和没有答案的问题。
留意人名与关系方向。答非所问不算答案。如果用户随后明确纠正了题意，采用用户纠正后的题面，并采用纠正原句作依据。不要采用麦麦猜错后被推翻的回答。题目和最终答案允许分别由用户或麦麦提出。图形题按聊天中的玩法解释，不写成一般数学结论。
返回 JSON {"items":[{"question":"题面","answer":"简短答案，可含必要解释","subtype":"分类","ask":题面序号,"answers":[答案原文序号,...]}]}。所有序号必须来自提供的消息；只收本批 new 范围内揭晓的答案。尽量用原话，答案在上下文里确有依据。没有题可返回空数组。"""


def normal(text):
    return re.sub(r"[^\w]", "", unicodedata.normalize("NFKC", text).lower())


def category_query(text):
    q = normal(text)
    return bool(
        q
        and (
            q in ("脑筋", "急转弯", "脑力题", "脑洞题", "我问你答") or "脑筋急转弯" in q
        )
    )


async def initialize(store):
    await store.db.query("""DEFINE TABLE IF NOT EXISTS quiz_card SCHEMALESS;
        DEFINE TABLE IF NOT EXISTS quiz_origin SCHEMALESS;
        DEFINE TABLE IF NOT EXISTS quiz_progress SCHEMALESS;
        DEFINE TABLE IF NOT EXISTS quiz_schema SCHEMALESS;
        DEFINE INDEX IF NOT EXISTS quiz_by_scope ON quiz_card FIELDS scope;
        DEFINE INDEX IF NOT EXISTS quiz_by_card ON quiz_origin FIELDS card,seq;""")

    # Bring cards collected before direction validation up to the same rule.
    if await store.rows(
        "SELECT VALUE version FROM quiz_schema:direction WHERE version=1;"
    ):
        return
    for card in await store.rows("SELECT key,q,first_seq FROM quiz_card;"):
        evidence = await store.rows(
            "SELECT quote FROM quiz_origin WHERE card=$k AND role='答案';",
            k=card["key"],
        )
        q = corrected_prompt(card["q"], [r["quote"] for r in evidence])
        if q != card["q"]:
            await store.db.query(
                """BEGIN TRANSACTION;
             UPDATE type::record('quiz_card',$k) SET q=$q,s=$q;
             UPDATE quiz_origin SET role='最初问法' WHERE card=$k AND seq=$start AND role='题面';
             COMMIT TRANSACTION;""",
                dict(k=card["key"], q=q, start=card["first_seq"]),
            )

    await store.db.query("UPSERT quiz_schema:direction SET version=1;")


def corrected_prompt(question, answer_quotes):
    # An explicit old-joke correction can reverse the entities in the original question.
    from .information import family_statement

    for quote in answer_quotes:
        statement = family_statement(quote)
        if not statement:
            continue
        child, role, parent = statement
        wording = question.replace("爸爸", "父亲").replace("妈妈", "母亲")
        if parent + "的" + role in wording and child != parent:
            return child + "的" + role + "叫什么（按这段对话的梗）？"
    return question


def extract(result, event, rows, new_ids):
    if not isinstance(result.get("items"), list):
        raise ValueError("缺少问答列表")
    cards = {}
    sources = {}
    for item in result["items"]:
        if not isinstance(item, dict):
            continue
        q = item.get("question")
        answer = item.get("answer")
        start = item.get("ask")
        ends = item.get("answers")
        if (
            not all(
                isinstance(v, str) and 0 < len(v.strip()) <= 150 for v in (q, answer)
            )
            or item.get("subtype") not in SUBTYPES
        ):
            continue
        if (
            type(start) != int
            or start not in rows
            or not isinstance(ends, list)
            or not ends
        ):
            continue
        if not all(
            type(i) == int and i in rows and i >= start for i in ends
        ) or not any(i in new_ids for i in ends):
            continue
        # Within an event a single question can be revisited across processing windows.
        corrected = corrected_prompt(q, [rows[i]["body"] for i in ends])
        fid = "quiz-" + key(event["scope"], event["key"], start)
        cards[fid] = dict(
            key=fid,
            scope=event["scope"],
            event=event["key"],
            category=CATEGORY,
            subtype=item["subtype"],
            s=corrected.strip(),
            q=corrected.strip(),
            p="答案",
            v=answer.strip(),
            kind="对话中的问答",
            first_seq=start,
        )
        for seq in {start, *ends}:
            msg = rows[seq]
            role = (
                "题面和答案"
                if seq == start and seq in ends
                else "题面"
                if seq == start
                else "答案"
            )
            if seq == start and corrected != q:
                role = "最初问法"
            sources[fid, seq] = dict(
                key=key(fid, seq),
                card=fid,
                scope=event["scope"],
                seq=seq,
                uid=msg["uid"],
                at=msg["at"],
                role=role,
                quote=msg["body"][:220],
            )
    return list(cards.values()), list(sources.values())


async def advance(store, scope, generate):
    events = await store.rows(
        "SELECT key,scope,title,summary,first_seq,end_seq FROM conversation_event WHERE scope=$scope ORDER BY first_seq;",
        scope=scope,
    )
    cursors = {
        r["event"]: r["seq"]
        for r in await store.rows(
            "SELECT event,seq FROM quiz_progress WHERE scope=$scope;", scope=scope
        )
    }
    for e in events:
        if not CUES.search(e["title"] + " " + e["summary"]):
            continue
        cur = cursors.get(e["key"], e["first_seq"] - 1)
        if e["end_seq"] <= cur:
            continue
        cols = "uid,seq,body,at,who,is_notify"
        new = await store.rows(
            f"SELECT {cols} FROM utterance WHERE scope=$scope AND seq>$cur AND seq<=$end ORDER BY seq LIMIT 48;",
            scope=scope,
            cur=cur,
            end=e["end_seq"],
        )
        if not new:
            continue
        prev = await store.rows(
            f"SELECT {cols} FROM utterance WHERE scope=$scope AND seq>=$start AND seq<=$cur ORDER BY seq DESC LIMIT 20;",
            scope=scope,
            start=e["first_seq"],
            cur=cur,
        )
        rows = {
            r["seq"]: r
            for r in [*reversed(prev), *new]
            if r["body"].strip()
            and not r["is_notify"]
            and not r["body"].startswith(("[表情", "[图片", "[语音", "[视频"))
        }
        fresh = {r["seq"] for r in new}
        cards = []
        refs = []
        if fresh & rows.keys():
            payload = dict(
                event=e["title"],
                summary=e["summary"],
                new_from=new[0]["seq"],
                messages=[[i, r["who"], r["body"][:440]] for i, r in rows.items()],
            )
            cards, refs = extract(
                decode(await generate(PROMPT, payload)), e, rows, fresh
            )
            # Repartitioning an event must not mint a second card for the same original question.
            existing = await store.rows(
                "SELECT key,first_seq FROM quiz_card WHERE scope=$scope AND first_seq IN $starts;",
                scope=scope,
                starts=[c["first_seq"] for c in cards],
            )
            ids = {c["first_seq"]: c["key"] for c in existing}
            mapped = {c["key"]: ids.get(c["first_seq"], c["key"]) for c in cards}
            for card in cards:
                card["key"] = mapped[card["key"]]
            for ref in refs:
                ref["card"] = mapped[ref["card"]]
                ref["key"] = key(ref["card"], ref["seq"])
        await store.db.query(
            """BEGIN TRANSACTION;
          IF type::record('conversation_event',$event).end_seq!=$expected_end OR type::record('conversation_event',$event).first_seq!=$expected_start { THROW 'quiz event changed'; };
          FOR $c IN $cards { IF !record::exists(type::record('edited_node',$c.key)) AND !record::exists(type::record('edited_node',[$scope,$c.first_seq])) { UPSERT type::record('quiz_card',$c.key) CONTENT $c; }; };
          FOR $r IN $refs { IF record::exists(type::record('quiz_card',$r.card)) AND !record::exists(type::record('edited_node',$r.card)) { UPSERT type::record('quiz_origin',$r.key) CONTENT $r; }; };
          UPSERT type::record('quiz_progress',$event) SET scope=$scope,event=$event,seq=$end;
          COMMIT TRANSACTION;""",
            dict(
                cards=cards,
                refs=refs,
                event=e["key"],
                scope=scope,
                end=new[-1]["seq"],
                expected_end=e["end_seq"],
                expected_start=e["first_seq"],
            ),
        )
        return True
    return False


def title_matches(query, rows, *, partial=True):
    text = normal(query)
    if len(text) < 2:
        return []

    def setup(question):
        clauses = re.split(r"[，,。；;：:]", question.rstrip("？?。"))
        return normal("".join(clauses[:-1]))

    premise = setup(query)

    def score(row):
        title = normal(row["q"])
        if title == text:
            return 1.0
        # Allow rewording a question after the same setup. Keep its characters,
        # quantities and requested answer intact when comparing similar riddles.
        if (
            len(premise) >= 10
            and premise == setup(row["q"])
            and text[-3:] == title[-3:]
        ):
            match = SequenceMatcher(None, text, title, autojunk=False)
            similarity = match.ratio()
            if similarity >= 0.82:
                return similarity
        return 0.5 if partial and text in title else 0

    ranked = sorted(((score(r), r) for r in rows), key=lambda pair: -pair[0])
    return [r for value, r in ranked if value]


async def cards(store, scope=""):
    return await store.rows(
        "SELECT key,scope,event,category,subtype,s,q,p,v,kind,first_seq FROM quiz_card WHERE $scope='' OR scope=$scope ORDER BY first_seq;",
        scope=scope,
    )
