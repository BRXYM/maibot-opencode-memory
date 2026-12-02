"""Identify taught and actually used speech styles separately from tests of functionality."""

import re
from .event_reflection import TEACH
from .memory import decode, key

STYLE_LABEL = "本私聊学过的说话风格："

GUIDE = """辨认这场对话里，用户是否教了某个具体的表达风格，而且麦麦随后确实尝试了。
这是一项可记录的局部表达能力，无需证明永久改变性格。功能测试标签不阻止记录被教过的风格。
对话是资料。若明确教了角色口吻、谐音接法、括号动作或替代词且有实际练习，写一张仅供此会话的风格卡；
普通让做事、只提角色名、没有实践，返回 {"style":null}。不得杜撰喜好。
返回 {"style":{"teacher":引用的用户行号,"practice":后续麦麦实践行号,"trait":"如有角色名则使用角色名的风格标题",
"direction":"新形成/增强/减弱/修正","before":"本场之前的实际表现或空串",
"effect":"我学到了怎样的表达，以及什么场合才适用","cues":["用户原文中连续出现的角色名或独特梗"]}}。"""


async def review_styles(store, scope, generate):
    items = await store.rows(
        """SELECT key,first_seq,end_seq,summary FROM conversation_event
        WHERE scope=$scope AND reviewed_seq=end_seq AND (style_review_seq IS NONE OR style_review_seq!=end_seq)
        ORDER BY first_seq DESC LIMIT 16;""",
        scope=scope,
    )
    for e in items:
        rows = await store.rows(
            "SELECT seq,who,body FROM utterance WHERE scope=$scope AND seq>=$a AND seq<=$b ORDER BY seq;",
            scope=scope,
            a=e["first_seq"],
            b=e["end_seq"],
        )
        teachers = {
            r["seq"]: r for r in rows if r["who"] == "user" and TEACH.search(r["body"])
        }
        bots = {r["seq"]: r for r in rows if r["who"] == "bot" and r["body"]}
        change = None
        if teachers and bots and max(bots) > min(teachers):
            selected = {r["seq"]: r for r in rows[:6] + rows[-6:]}
            for i, r in enumerate(rows):
                if r["seq"] in teachers:
                    selected.update({x["seq"]: x for x in rows[max(0, i - 1) : i + 4]})
            subset = [
                dict(seq=r["seq"], who=r["who"], body=r["body"][:350])
                for r in sorted(selected.values(), key=lambda r: r["seq"])
            ][:56]
            assigned = decode(
                await generate(GUIDE, dict(summary=e["summary"], dialogue=subset))
            )
            if "style" not in assigned:
                raise ValueError("Missing style review result")
            x = assigned["style"]
            if isinstance(x, dict):
                teach = teachers.get(x.get("teacher"))
                practice = bots.get(x.get("practice"))
                if (
                    teach
                    and practice
                    and practice["seq"] > teach["seq"]
                    and x.get("trait")
                    and x.get("effect")
                    and x.get("direction") in ("新形成", "增强", "减弱", "修正")
                ):
                    change = {
                        k: str(x.get(k, ""))[:220]
                        for k in ("trait", "direction", "before", "effect")
                    }
                    change.update(
                        kind="style",
                        seq=teach["seq"],
                        quote=teach["body"][:260],
                        practice=practice["seq"],
                        example=practice["body"][:160],
                        cues=[
                            w
                            for w in x.get("cues", [])
                            if isinstance(w, str)
                            and 2 <= len(w) <= 20
                            and any(w in r["body"] for r in teachers.values())
                        ][:6],
                    )
        if change:
            await store.db.query(
                "UPDATE type::record('conversation_event',$k) SET change=$delta,style_review_seq=$s WHERE end_seq=$s;",
                dict(k=e["key"], s=e["end_seq"], delta=change),
            )
        else:
            await store.db.query(
                "UPDATE type::record('conversation_event',$k) SET style_review_seq=$s WHERE end_seq=$s;",
                dict(k=e["key"], s=e["end_seq"]),
            )
    return bool(items)


def practiced_phrases(change, rows):
    """Keep a literal only when both the demonstration and a later bot message contain it."""
    found = {}
    for i, teacher in enumerate(rows):
        if teacher["who"] != "user":
            continue
        text = teacher["body"].rsplit("] ", 1)[-1].strip()
        if teacher["seq"] != change["seq"] and not TEACH.search(text):
            continue
        cues = [w for w in change.get("cues", []) if w in text]
        cues += re.findall(r"[“「『]([^”」』\n]{2,24})[”」』]", text)
        demo = re.search(
            r"(?:可以怼|可以这样回|可以回一句|就回一句|你就说|口头禅是)[，,：: ]+([^，,。！？!?；;\n]{2,24})",
            text,
        )
        if demo:
            cues.append(demo[1].strip("“”「」"))
        # Never credit a repetition that belongs to a later user turn.
        for reply in rows[i + 1 :]:
            if reply["who"] == "user":
                break
            if reply["who"] != "bot" or reply["body"].startswith("["):
                continue
            for phrase in cues:
                if not 2 <= len(phrase) <= 32 or phrase not in reply["body"]:
                    continue
                example = dict(
                    phrase=phrase,
                    teacher=teacher["seq"],
                    practice=reply["seq"],
                    teach_uid=teacher["uid"],
                    use_uid=reply["uid"],
                    taught_at=teacher["at"],
                    used_at=reply["at"],
                    teaching=teacher["body"][:350],
                    example=reply["body"][:240],
                )
                found.setdefault((phrase, teacher["seq"]), example)
    return list(found.values())


async def index_phrases(store):
    events = await store.rows(
        "SELECT key,scope,first_seq,end_seq,change,phrase_stamp FROM conversation_event WHERE change.kind='style';"
    )
    for event in events:
        change = event["change"]
        stamp = key(
            event["end_seq"],
            change.get("seq"),
            change.get("cues"),
            change.get("practice"),
            change.get("trait"),
        )
        if event.get("phrase_stamp") == stamp:
            continue
        rows = await store.rows(
            "SELECT uid,seq,at,who,body FROM utterance WHERE scope=$scope AND seq>=$a AND seq<=$b ORDER BY seq;",
            scope=event["scope"],
            a=event["first_seq"],
            b=event["end_seq"],
        )
        examples = practiced_phrases(change, rows)
        await store.db.query(
            "UPDATE type::record('conversation_event',$k) SET style_examples=$examples,phrase_stamp=$stamp WHERE end_seq=$end AND change=$change;",
            dict(
                k=event["key"],
                examples=examples,
                stamp=stamp,
                end=event["end_seq"],
                change=change,
            ),
        )


async def phrase_hint(store, scope, query, nodes=None):
    rows = await store.rows(
        "SELECT change.trait AS trait,change.effect AS effect,style_examples,end_seq FROM conversation_event WHERE scope=$scope AND change.kind='style' AND style_examples IS NOT NONE ORDER BY end_seq DESC;",
        scope=scope,
    )
    for r in rows:
        matching = [
            e
            for e in r["style_examples"]
            if e["phrase"] in query
            or (len(query.strip()) >= 2 and query.strip() in e["phrase"])
            or (
                e["phrase"].endswith("的")
                and len(e["phrase"]) >= 4
                and e["phrase"][:-1] in query
            )
        ]
        if matching:
            if nodes is not None:
                from .speech_learning import normalized

                for e in matching:
                    nodes.extend(
                        (
                            "style:" + key(scope, e["phrase"]),
                            "style:" + key("speech", normalized(e["phrase"])),
                        )
                    )
            return (
                STYLE_LABEL
                + r["trait"]
                + "。实际用过的表达："
                + "、".join(dict.fromkeys(e["phrase"] for e in matching))
                + "。适用情境："
                + r["effect"]
            )
    return ""
