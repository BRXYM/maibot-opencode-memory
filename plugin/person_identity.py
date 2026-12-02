"""Bind information terms to the same platform accounts used by the atlas."""

from collections import defaultdict
import re
import unicodedata
from .memory import key


def account_node(platform, uid):
    return "user:" + key(str(platform or "qq"), str(uid))


def label_key(text):
    return unicodedata.normalize("NFKC", str(text or "")).strip().casefold()


def bindings(terms, authors, streams):
    aliases = defaultdict(set)
    short = defaultdict(set)
    participants = defaultdict(set)
    peers = {}

    def register(scope, platform, uid, *names):
        if not uid:
            return None
        node = account_node(platform, uid)
        participants[scope].add(node)
        for name in (str(uid), *names):
            label = label_key(name)
            if not label:
                continue
            aliases[label].add(node)
            base = label.rstrip("!！啊呀")
            if len(base) >= 2 and base != label:
                short[base].add(node)
        return node

    for a in authors:
        register(a["scope"], a.get("platform"), a["user_id"], a.get("user_nickname"))
    for chat in streams:
        if (
            chat.get("group_id")
            or chat.get("is_group_session")
            or not chat.get("session_id")
            or not chat.get("user_id")
        ):
            continue
        scope = chat["session_id"]
        peers[scope] = register(
            scope,
            chat.get("platform"),
            chat["user_id"],
            chat.get("user_nickname"),
            chat.get("user_cardname"),
        )
    for t in terms:
        scope, label = t["scope"], label_key(t["label"])
        if label in {"用户", "提问者", "当前用户", "私聊对象"}:
            person = peers.get(scope)
        else:
            qq = re.fullmatch(r"(?:qq(?:号)?\s*[:：]?\s*|@)(\d{5,12})", label)
            name = qq[1] if qq else label
            options = aliases.get(name) or short.get(name, set())
            local = options & participants[scope]
            valid = local or options
            person = next(iter(valid)) if len(valid) == 1 else None
        if person != t.get("person_node"):
            yield dict(key=t["key"], person=person)


# A speaker is provenance. An account endpoint needs an explicit first-person declaration.
ROLES = r"好朋友|好兄弟|好姐妹|大学同学|高中同学|小学同学|朋友|好友|闺蜜|同事|同学|同桌|室友|队友|搭档|伴侣|对象|爱人|丈夫|妻子|男朋友|女朋友|老师|学生|师父|师傅|徒弟|亲人|家人|父亲|母亲|爸爸|妈妈|哥哥|姐姐|弟弟|妹妹|大哥|老妹|兄弟|姐妹|儿子|女儿|表哥|表姐|表弟|表妹"


NAME = r"([@\w·-]{1,28})"
ROLE = "(" + ROLES + ")"


def declaration(body, speaker):
    """Canonical direction is X / role / Y, i.e. Y is X's stated relative or associate."""
    text = unicodedata.normalize("NFKC", body).strip().strip("。！! ").strip()
    if any(
        w in text
        for w in (
            "如果",
            "假如",
            "不是",
            "并非",
            "听说",
            "假装",
            "吗",
            "是否",
            "可能",
            "据说",
        )
    ):
        return None
    m = re.fullmatch(NAME + r"(?:就)?是我(?:的)?" + ROLE + r"[呀啊呢]?", text)
    if m:
        other, role = m.groups()
        triple = (speaker, role, other)
    else:
        m = re.fullmatch(r"我(?:的)?" + ROLE + r"(?:是|叫)" + NAME, text)
        if m:
            role, other = m.groups()
            triple = (speaker, role, other)
        else:
            m = re.fullmatch(r"我(?:和|跟)" + NAME + r"是" + ROLE, text)
            if m:
                other, role = m.groups()
                triple = (speaker, role, other)
            else:
                m = re.fullmatch(r"我(?:就)?是" + NAME + r"(?:的)" + ROLE, text)
                if not m:
                    return None
                other, role = m.groups()
                triple = (other, role, speaker)
    if other in ("他", "她", "我", "你", "它", "这", "那", "谁", "别人", "自己"):
        return None
    return triple


async def reconcile(store, streams):
    authors = await store.rows(
        "SELECT scope,platform,user_id,user_nickname FROM utterance WHERE who='user' GROUP BY scope,platform,user_id,user_nickname;"
    )
    terms = await store.rows("SELECT key,scope,label FROM knowledge_term;")
    nodes = {r["key"]: r["person"] for r in bindings(terms, authors, streams)}
    facts = await store.rows(
        "SELECT key,scope,s,p,v,subject_id,value_id,question_id,subject_person,value_person,distilled FROM knowledge_fact;"
    )
    sources = await store.rows("""SELECT fact,type::record('utterance',uid).{who,user_id,platform,body} AS msg
        FROM knowledge_source;""")
    byfact = defaultdict(list)
    for r in sources:
        if r.get("msg") and r["msg"].get("who") == "user":
            byfact[r["fact"]].append(r["msg"])
    in_use = {
        f.get(k) for f in facts for k in ("subject_id", "value_id", "question_id")
    }
    unused = [t["key"] for t in terms if t["key"] not in in_use]
    changes = []
    for f in facts:
        if not f.get("distilled"):
            continue
        a, b = nodes.get(f["subject_id"]), nodes.get(f["value_id"])
        linked_a = linked_b = None
        for msg in byfact[f["key"]]:
            speaker = account_node(msg["platform"], msg["user_id"])
            triple = declaration(msg["body"], "__speaker__")
            if not triple:
                continue
            left, role, right = triple
            if f["p"] != role:
                continue
            if (
                a == speaker
                if left == "__speaker__"
                else label_key(left) == label_key(f["s"])
            ) and (
                b == speaker
                if right == "__speaker__"
                else label_key(right) == label_key(f["v"])
            ):
                linked_a, linked_b = a, b
                break
        if (linked_a, linked_b) != (f.get("subject_person"), f.get("value_person")):
            changes.append(dict(key=f["key"], a=linked_a, b=linked_b))
    if changes or unused:
        await store.db.query(
            """BEGIN TRANSACTION;
            FOR $id IN $unused { DELETE type::record('knowledge_term',$id); };
            FOR $t IN $changes { UPDATE type::record('knowledge_fact',$t.key) SET subject_person=$t.a,value_person=$t.b; };
            COMMIT TRANSACTION;""",
            dict(changes=changes, unused=unused),
        )
    return len(changes)
