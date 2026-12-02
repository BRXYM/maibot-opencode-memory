"""Project MaiBot's confirmed slang senses and scoped QQ examples onto the knowledge graph."""

import asyncio
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

import msgpack

from . import information
from .memory import key


def literal(term, text):
    # ASCII abbreviations like SD must not match the middle of an unrelated word.
    left = r"(?<![a-zA-Z0-9_])" if term[0].isascii() and term[0].isalnum() else ""
    right = r"(?![a-zA-Z0-9_])" if term[-1].isascii() and term[-1].isalnum() else ""
    return re.search(left + re.escape(term) + right, text, re.I)


def evidence_ids(groups):
    return sorted(
        {
            str(ref["message_id"])
            for group in groups
            if isinstance(group, list)
            for ref in group
            if isinstance(ref, dict)
            and ref.get("platform") == "qq"
            and ref.get("message_id")
        }
    )


def confirmed(path):
    with closing(
        sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        high = db.execute("SELECT coalesce(max(id),0) FROM mai_messages").fetchone()[0]
        return high, [
            dict(row)
            for row in db.execute(
                "SELECT id,content,meaning,session_id_dict,evidence_messages,updated_timestamp FROM jargons "
                "WHERE is_jargon=1 AND trim(meaning)!='' AND trim(content)!='' ORDER BY id"
            )
        ]


async def capture(store, scope, entries):
    refs = []
    for entry in entries:
        term = entry["content"].strip()
        for mid in evidence_ids(entry.get("evidence_messages", [])):
            refs.append(
                dict(key=key(scope, term, mid), scope=scope, term=term, mid=mid)
            )
    if refs:
        await store.db.query(
            "FOR $r IN $refs { UPSERT type::record('jargon_hint',$r.key) CONTENT $r; };",
            {"refs": refs},
        )


def quote_for(row, term):
    try:
        parts = msgpack.unpackb(row["raw"], raw=False, strict_map_key=False)
    except (ValueError, TypeError):
        return ""
    for part in parts if isinstance(parts, list) else []:
        if (
            not isinstance(part, dict)
            or part.get("type") != "text"
            or not isinstance(part.get("data"), str)
        ):
            continue
        if match := literal(term, part["data"]):
            quote = part["data"][max(0, match.start() - 60) : match.end() + 90].strip()
            return quote if quote in row["body"] else match.group()
    return ""


async def sync(store, path):
    source_high, records = await asyncio.to_thread(confirmed, path)
    if await store.cursor("archive") < source_high:
        return 0
    scopes = set(await store.rows("SELECT VALUE session_id FROM qq_private_peer;"))
    known = {
        f["key"]: f
        for f in await store.rows(
            "SELECT key,signature FROM knowledge_fact WHERE basis='native_jargon';"
        )
    }
    desired = set()
    changes = 0
    for row in records:
        term, meaning = row["content"].strip(), row["meaning"].strip()
        for scope in sorted(scopes.intersection(json.loads(row["session_id_dict"]))):
            fid = key("native_jargon", scope, row["id"])
            desired.add(fid)
            groups = json.loads(row["evidence_messages"] or "[]")
            hints = await store.rows(
                "SELECT VALUE mid FROM jargon_hint WHERE scope=$scope AND term=$term;",
                scope=scope,
                term=term,
            )
            mids = sorted(set(hints + evidence_ids(groups)))
            if set(mids).difference(hints):
                await capture(
                    store, scope, [{"content": term, "evidence_messages": groups}]
                )
            signature = key(term, meaning, row["updated_timestamp"], mids)
            if known.get(fid, {}).get("signature") == signature:
                continue
            if await store.rows(
                "SELECT VALUE protected FROM type::record('edited_node',$k);", k=fid
            ):
                continue
            # Wait for archive catch-up before acknowledging an import. Existing evidence
            # remains usable while a newly arrived source message is being ingested.
            rows = await store.rows(
                """SELECT uid,seq,mid,at,raw,body FROM utterance
                WHERE scope=$scope AND platform='qq' AND who='user' AND is_notify=false
                AND at<=$until AND string::contains(string::lowercase(body),$term)
                ORDER BY seq DESC;""",
                scope=scope,
                until=row["updated_timestamp"],
                term=term.lower(),
            )
            refs = []
            for r in rows:
                quote = quote_for(r, term)
                if quote and quote in r["body"]:
                    refs.append(
                        dict(
                            key=key(fid, r["seq"]),
                            fact=fid,
                            scope=scope,
                            seq=r["seq"],
                            uid=r["uid"],
                            at=r["at"],
                            quote=quote,
                            role="原生提取用例" if r["mid"] in mids else "归档用例",
                        )
                    )
            if not refs:
                # A rename can invalidate every old example. Reconsider on a later sync.
                desired.discard(fid)
                continue
            refs.sort(key=lambda r: (r["role"] != "原生提取用例", r["seq"]))
            question = term + "在这段对话里是什么意思"
            fact = dict(
                key=fid,
                scope=scope,
                s=term,
                p="语境释义",
                v=meaning,
                kind="会话黑话",
                basis="native_jargon",
                q=question,
                alias=term + "是什么意思",
                subject_id=key(scope, information.norm(term)),
                value_id=key(scope, information.norm(meaning)),
                question_id=key(scope, information.norm(question)),
                distilled=True,
                native_id=row["id"],
                learned_at=row["updated_timestamp"],
                signature=signature,
            )
            await store.db.query(
                """BEGIN TRANSACTION;
                IF !record::exists(type::record('edited_node',$k)) {
                    UPSERT type::record('knowledge_fact',$k) CONTENT $f;
                    FOR $t IN $terms { UPSERT type::record('knowledge_term',$t.key) MERGE $t; };
                    DELETE knowledge_source WHERE fact=$k;
                    FOR $r IN $refs { UPSERT type::record('knowledge_source',$r.key) CONTENT $r; };
                }; COMMIT TRANSACTION;""",
                dict(
                    k=fid, f=fact, terms=information.terms_for([fact]), refs=refs[:32]
                ),
            )
            changes += 1
    for fid in known.keys() - desired:
        if await store.rows(
            "SELECT VALUE protected FROM type::record('edited_node',$k);", k=fid
        ):
            continue
        await store.db.query(
            """BEGIN TRANSACTION; IF !record::exists(type::record('edited_node',$k)) {
            DELETE type::record('knowledge_fact',$k); DELETE knowledge_source WHERE fact=$k;
        }; COMMIT TRANSACTION;""",
            {"k": fid},
        )
        changes += 1
    return changes


async def matches(store, scope, text, before):
    rows = await store.rows(
        """SELECT key,s,learned_at FROM knowledge_fact WHERE scope=$scope
        AND basis='native_jargon' AND distilled=true AND learned_at<=$before;""",
        scope=scope,
        before=before,
    )
    found = [r for r in rows if literal(r["s"], text)]
    return sorted(found, key=lambda r: (-len(r["s"]), r["s"]))[:10]
