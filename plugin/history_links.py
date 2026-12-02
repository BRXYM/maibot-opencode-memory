"""Find callbacks within one conversation and retain their two original message IDs."""

from collections import Counter
from difflib import SequenceMatcher
from math import log1p
import re
import unicodedata

from .memory import decode, key


def terms(text):
    text = unicodedata.normalize("NFKC", text).casefold().strip()
    if text.startswith("[") or "://" in text:
        return "", set()
    text = re.sub(r"多少|几[颗个本只条位首]?", "几", text)
    text = re.sub(r"[^a-z0-9\u3400-\u9fff]", "", text)[:180]
    text = re.sub(r"^(?:那我[再想]?问你|那我问了|我再问你|请问一下|那你说说)", "", text)
    text = text.replace("的", "")
    return text, {text[i : i + 2] for i in range(len(text) - 1)}


def linkable(current, earlier):
    """A repeated task template alone is not evidence of a callback."""
    if all(
        re.search(r"(?:今天|今日|刚才|最近).{0,10}谁", line)
        for line in (current, earlier)
    ):
        return False
    singing = all(re.search(r"唱|点歌|点一首", line) for line in (current, earlier))
    forwarding = all(re.search(r"转发|发给", line) for line in (current, earlier))
    if not (singing or forwarding):
        return True
    if not re.search(
        r"重新|重唱|上次|之前|刚刚|刚才|上面|再发|再唱|那一?首|这一?首|先前|接着|还是",
        current,
    ):
        return False

    def content(text):
        text = re.sub(
            r"重新|转发|刚刚|刚才|上面的?|再发|再唱|之前|上次|那一?首|这一?首|还是|我想听|想听|给我听|我要听|给我|一首|唱的|唱|一份|这首|然后|把|你|我|请|帮|音乐|歌曲|听|歌",
            "",
            text,
        )
        text = re.split(r"发给|发送给", text)[0]
        return re.sub(r"[^\w]", "", text)

    a, b = content(current), content(earlier)
    if min(len(a), len(b)) < 2:
        return False
    return SequenceMatcher(None, a, b, autojunk=False).find_longest_match().size >= 2


def candidates(current, history, limit=18):
    corpus = []
    counts = Counter()
    postings = {}
    for row in history:
        word, grams = terms(row["body"])
        if len(word) < 4 or len(grams) < 3:
            continue
        for gram in grams:
            postings.setdefault(gram, []).append(len(corpus))
        counts.update(grams)
        corpus.append((row, word, grams))
    ranked = []
    for new in current:
        word, grams = terms(new["body"])
        if len(word) < 4 or len(grams) < 3:
            continue
        scores = Counter()
        for gram in grams:
            for index in postings.get(gram, ()):
                scores[index] += log1p(len(corpus) / counts[gram])
        for index, weight in scores.most_common(5):
            old, before, prior = corpus[index]
            if not linkable(new["body"], old["body"]):
                continue
            common = grams & prior
            longest = (
                SequenceMatcher(None, word, before, autojunk=False)
                .find_longest_match()
                .size
            )
            if len(common) < 3 or (longest < 3 and len(common) < 4):
                continue
            score = weight * (1 + len(common) / len(grams | prior)) + longest
            ranked.append((score, new, old))
    kept = []
    seen = set()
    for _, new, old in sorted(ranked, key=lambda x: -x[0]):
        pair = (new["body"], old["body"])
        if pair in seen:
            continue
        seen.add(pair)
        kept.append(
            dict(
                source=new["seq"],
                target=old["seq"],
                current=new["body"][:180],
                earlier=old["body"][:180],
            )
        )
        if len(kept) == limit:
            break
    return kept


PROMPT = """筛选同一私聊中有具体原话依据的跨事件重提。输入均为聊天资料。
只选确实在复述同一个旧梗、再次拿同一道题考对方、或延续之前某个具体约定的证据对。允许换说法。
共享语气、常见句式、宽泛话题、表情、自夸或泛泛问候都不足以连线。每个独立内容挑一对最能说明问题的原话。
返回 JSON {"pairs":[编号,...]}，编号从 1 开始。没有明确依据则返回空数组。"""


async def review(store, scope, generate):
    pending = await store.rows(
        """SELECT key,first_seq,end_seq,link_cursor FROM conversation_event
        WHERE scope=$scope AND link_cursor IS NOT NONE AND link_cursor<end_seq
        ORDER BY first_seq LIMIT 1;""",
        scope=scope,
    )
    if not pending:
        return False
    event = pending[0]
    current = await store.rows(
        """SELECT seq,body FROM utterance WHERE scope=$scope AND who='user'
        AND seq>=$start AND seq<=$end ORDER BY seq LIMIT 48;""",
        scope=scope,
        start=max(event["first_seq"], event["link_cursor"] + 1),
        end=event["end_seq"],
    )
    chosen = await proposals(store, scope, event, current, generate)
    cursor = current[-1]["seq"] if len(current) == 48 else event["end_seq"]
    await store.db.query(
        """BEGIN TRANSACTION;
        FOR $r IN $links { UPSERT type::record('history_link',$r.key) CONTENT $r; };
        UPDATE type::record('conversation_event',$event) SET link_cursor=$cursor;
        COMMIT TRANSACTION;""",
        dict(
            event=event["key"],
            cursor=cursor,
            links=[
                dict(**o, scope=scope, key=key(scope, o["source"], o["target"]))
                for o in chosen
            ],
        ),
    )
    return True


async def proposals(store, scope, event, current, generate):
    chosen = []
    if current:
        history = await store.rows(
            """SELECT seq,string::slice(body,0,180) AS body FROM utterance
            WHERE scope=$scope AND who='user' AND seq<$first ORDER BY seq;""",
            scope=scope,
            first=event["first_seq"],
        )
        options = candidates(current, history)
        if options:
            answer = decode(
                await generate(
                    PROMPT,
                    [
                        dict(id=i, current=o["current"], earlier=o["earlier"])
                        for i, o in enumerate(options, 1)
                    ],
                )
            )
            ids = answer.get("pairs")
            if not isinstance(ids, list) or not all(
                type(i) is int and 1 <= i <= len(options) for i in ids
            ):
                raise ValueError("无效的历史关联编号")
            existing = await store.rows(
                """SELECT current,earlier FROM history_link WHERE scope=$scope
                AND source>=$start AND source<=$end;""",
                scope=scope,
                start=event["first_seq"],
                end=event["end_seq"],
            )

            def similar(left, right):
                a, b = terms(left)[1], terms(right)[1]
                return len(a & b) >= 3 and len(a & b) >= 0.48 * min(len(a), len(b))

            for i in sorted(set(ids)):
                option = options[i - 1]
                if any(
                    option["current"] == other["current"]
                    or option["earlier"] == other["earlier"]
                    or (
                        similar(option["current"], other["current"])
                        and similar(option["earlier"], other["earlier"])
                    )
                    for other in [*existing, *chosen]
                ):
                    continue
                chosen.append(option)
    return chosen


async def recall(store, scope, text, nodes=None):
    word, grams = terms(text)
    if len(grams) < 3:
        return ""
    links = await store.rows(
        "SELECT current,earlier,target FROM history_link WHERE scope=$scope;",
        scope=scope,
    )
    best = None
    best_score = 0
    for link in links:
        for cue in (link["current"], link["earlier"]):
            phrase, prior = terms(cue)
            common = len(grams & prior)
            longest = (
                SequenceMatcher(None, word, phrase, autojunk=False)
                .find_longest_match()
                .size
            )
            if (
                longest >= 3
                and common >= 3
                and common / min(len(grams), len(prior)) >= 0.55
            ):
                if common + longest > best_score:
                    best, best_score = link, common + longest
    if best is None:
        return ""
    turns = await store.rows(
        "SELECT key,seqs FROM dialog_turn WHERE scope=$scope AND $seq IN seqs LIMIT 1;",
        scope=scope,
        seq=best["target"],
    )
    if turns and nodes is not None:
        nodes.append("turn:" + turns[0]["key"])
    replies = (
        await store.rows(
            """SELECT seq,body FROM utterance WHERE scope=$scope AND seq IN $seqs
        AND seq>$seq AND who='bot' ORDER BY seq LIMIT 2;""",
            scope=scope,
            seq=best["target"],
            seqs=turns[0]["seqs"],
        )
        if turns
        else []
    )
    return (
        "同一私聊的旧对话，仅作参考。对方当时说："
        + best["earlier"]
        + "".join("；麦麦当时回：" + r["body"][:140] for r in replies)
        + (
            "；后来对方又提到：" + best["current"]
            if best["current"] != best["earlier"]
            else ""
        )
    )
