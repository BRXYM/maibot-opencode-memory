"""Bounded read-only views over the plugin's existing SurrealKV connection."""

from collections import defaultdict
from . import impression_store
from .person_identity import account_node

PAGE = 24
EVENT_PAGE = 8


async def acquaintance_details(store, accounts, peers):
    by_peer = defaultdict(list)
    if accounts and peers:
        rows = await store.rows(
            """SELECT account,peer,first_at,last_at,latest_proof.scope AS scope,
            latest_proof.incoming.uid AS incoming,latest_proof.reply.uid AS reply
            FROM qq_acquainted WHERE account IN $accounts AND peer IN $peers ORDER BY peer,account;""",
            accounts=list(accounts),
            peers=list(peers),
        )
        for row in rows:
            by_peer[row["peer"]].append(row)
    return by_peer


async def impression_details(store, streams, peers):
    scopes = defaultdict(set)
    for s in streams:
        if s.get("account_id") and s.get("session_id") and s.get("user_id") in peers:
            scopes[s["account_id"]].add(s["session_id"])
    by_peer = defaultdict(list)
    for account, visible in scopes.items():
        for row in await impression_store.lookup(store, account, visible, peers=peers):
            by_peer[row["peer"]].append(row)
    return by_peer


class GraphViewer:
    def __init__(self, store):
        self.store = store

    async def catalog(self, scope="", search="", offset=0, owner_id=""):
        scopes = await self.store.rows(
            "SELECT scope,count() AS n FROM utterance GROUP BY scope ORDER BY n DESC;"
        )
        if scope and scope not in {s["scope"] for s in scopes}:
            raise ValueError("会话不存在")
        for s in scopes:
            labels = await self.store.rows(
                "SELECT user_nickname,user_id,seq FROM utterance WHERE scope=$scope AND who='user' ORDER BY seq DESC LIMIT 1;",
                scope=s["scope"],
            )
            s["label"] = (labels[0].get("user_nickname") if labels else "") or s[
                "scope"
            ][:10]
            s["owner"] = bool(
                labels and owner_id and str(labels[0].get("user_id")) == owner_id
            )
        if not scope and scopes:
            scope = next(
                (s["scope"] for s in scopes if not s["owner"]), scopes[0]["scope"]
            )
        return dict(scopes=scopes, scope=scope, counts=await self.store.counts())

    async def archive(self, scope, search="", offset=0):
        records = await self.store.rows(
            """
            SELECT uid,seq,mid,at,who,user_nickname,string::slice(body,0,150) AS preview FROM utterance
            WHERE scope=$scope AND string::contains(string::lowercase(body),string::lowercase($search))
            ORDER BY seq DESC LIMIT $limit START $offset;""",
            scope=scope,
            search=search[:100],
            limit=PAGE + 1,
            offset=max(offset, 0),
        )
        return dict(records=records[:PAGE], more=len(records) > PAGE)

    async def events(self, scope, search="", offset=0, filter_by=""):
        rows = await self.store.rows(
            """SELECT key,title,first_seq,at,end_at,purpose,change.direction AS delta FROM conversation_event
            WHERE scope=$scope AND ($filter='' OR purpose=$filter OR ($filter='change' AND change.trait IS NOT NONE)) AND (string::contains(title,$search) OR string::contains(summary,$search))
            ORDER BY first_seq DESC LIMIT 25 START $offset;""",
            scope=scope,
            search=search[:100],
            offset=max(0, offset),
            filter=filter_by,
        )
        stats = await self.store.rows(
            "SELECT count() AS n FROM conversation_event WHERE scope=$scope GROUP ALL;",
            scope=scope,
        )
        turns = await self.store.rows(
            "SELECT count() AS n FROM dialog_turn WHERE scope=$scope GROUP ALL;",
            scope=scope,
        )
        return dict(
            events=rows[:24],
            more=len(rows) > 24,
            total=stats[0]["n"] if stats else 0,
            turns=turns[0]["n"] if turns else 0,
        )

    async def event_tree(self, scope, event, offset=0):
        event_rows = await self.store.rows(
            """SELECT title,summary,change,purpose,at,end_at FROM
            type::record('conversation_event',$event) WHERE scope=$scope;""",
            event=event,
            scope=scope,
        )
        if not event_rows:
            return {}
        rows = await self.store.rows(
            """SELECT key,preview,at,first_seq,array::len(seqs) AS n FROM dialog_turn
            WHERE event=$event AND scope=$scope ORDER BY at,first_seq LIMIT 9 START $offset;""",
            event=event,
            scope=scope,
            offset=max(offset, 0),
        )
        count = await self.store.rows(
            "SELECT count() AS n FROM dialog_turn WHERE event=$event AND scope=$scope GROUP ALL;",
            event=event,
            scope=scope,
        )
        people = {}
        if offset == 0:
            authors = await self.store.rows(
                """SELECT platform,user_id,user_nickname,seq FROM utterance WHERE scope=$scope AND who='user'
                AND seq IN array::flatten((SELECT VALUE seqs FROM dialog_turn WHERE scope=$scope AND event=$event))
                ORDER BY seq;""",
                scope=scope,
                event=event,
            )
            people.update(
                (
                    r["user_id"],
                    {
                        "id": r["user_id"],
                        "node": account_node(r.get("platform"), r["user_id"]),
                        "name": r.get("user_nickname") or r["user_id"],
                    },
                )
                for r in authors
                if r.get("user_id")
            )
            streams = await self.store.rows(
                "SELECT session_id,account_id,user_id,user_nickname FROM type::record('qq_private_peer',$scope);",
                scope=scope,
            )
            if streams:
                stream = streams[0]
                uid = stream["user_id"]
                if not people:
                    people[uid] = {
                        "id": uid,
                        "node": account_node("qq", uid),
                        "name": stream.get("user_nickname") or uid,
                        "role": "私聊对象",
                    }
                for peer, relations in (
                    await acquaintance_details(
                        self.store, [stream["account_id"]], people
                    )
                ).items():
                    people[peer]["acquaintances"] = relations
                for peer, impressions in (
                    await impression_details(self.store, streams, people)
                ).items():
                    people[peer]["impressions"] = impressions
        return {
            **event_rows[0],
            "people": list(people.values()),
            "turns": rows[:8],
            "more": len(rows) > 8,
            "count": count[0]["n"] if count else 0,
        }

    async def turn_originals(self, scope, turn, offset=0):
        refs = await self.store.rows(
            "SELECT VALUE seqs FROM type::record('dialog_turn',$turn) WHERE scope=$scope;",
            turn=turn,
            scope=scope,
        )
        if not refs:
            return dict(records=[], more=False)
        rows = await self.store.rows(
            """SELECT uid,seq,at,user_nickname,who,string::slice(body,0,180) AS preview FROM utterance
            WHERE scope=$scope AND seq IN $seqs ORDER BY at,seq LIMIT 24 START $offset;""",
            scope=scope,
            seqs=refs[0],
            offset=offset,
        )
        return dict(records=rows, more=len(refs[0]) > offset + 24)

    async def coverage(self):
        from collections import Counter

        scopes = await self.store.rows(
            "SELECT scope,count() AS n FROM utterance GROUP BY scope;"
        )
        for s in scopes:
            args = {"scope": s["scope"]}
            actual = set(
                await self.store.rows(
                    "SELECT VALUE seq FROM utterance WHERE scope=$scope;", **args
                )
            )
            chunks = await self.store.rows(
                "SELECT VALUE seqs FROM dialog_turn WHERE scope=$scope;", **args
            )
            seen = Counter(seq for chunk in chunks for seq in chunk)
            events = await self.store.rows(
                "SELECT purpose,change,end_seq,reviewed_seq,review_version,style_review_seq FROM conversation_event WHERE scope=$scope;",
                **args,
            )
            s.update(
                assigned=len(seen),
                missing=len(actual - seen.keys()),
                extra=len(seen.keys() - actual),
                duplicates=sum(v - 1 for v in seen.values()),
                turns=len(chunks),
                events=len(events),
                style_reviewed=sum(
                    e.get("style_review_seq") == e["end_seq"] for e in events
                ),
                reviewed=sum(
                    e.get("reviewed_seq") == e["end_seq"]
                    and e.get("review_version") == 2
                    for e in events
                ),
                changes=sum(bool(e.get("change")) for e in events),
                testing=sum(e.get("purpose") == "testing" for e in events),
            )
        return {"scopes": scopes}

    async def message(self, scope, uid, start=0):
        records = await self.store.rows(
            """
            SELECT uid,mid,at,who,user_nickname,reply_to,quote_mid,string::len(body) AS size,
                string::slice(body,$start,4000) AS body FROM utterance
            WHERE scope=$scope AND uid=$uid LIMIT 1;""",
            scope=scope,
            uid=uid,
            start=max(0, start),
        )
        return records[0] if records else {}
