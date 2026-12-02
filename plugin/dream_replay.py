"""Replay a bounded transcript window without rewinding any live indexing cursor."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta
import re
from . import history_links, speech_learning, atlas
from .memory import key


async def initialize(store):
    await store.db.query("""DEFINE TABLE IF NOT EXISTS dream_replay_batch SCHEMALESS;
      DEFINE INDEX IF NOT EXISTS by_dream_batch ON dream_replay_batch FIELDS run,scope,last_seq;
      DEFINE TABLE IF NOT EXISTS dream_link_review SCHEMALESS;""")


def bounds(record):
    # Message timestamps are local calendar strings in the host archive.
    end = datetime.fromisoformat(record["started"]).replace(tzinfo=None)
    start = (end - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.isoformat(" "), end.isoformat(" ", timespec="microseconds")


def fragment_hints(current, history):
    """Give the learner repeated concrete wording, not fabricated sayings."""
    examples = defaultdict(set)
    for row in history:
        for clause in re.split(r"[，。！？，、!?\s]+", row["body"][:200]):
            if len(clause) >= 3:
                for size in (4, 6):
                    for i in range(len(clause) - size + 1):
                        examples[clause[i : i + size]].add(row["seq"])
    options = {}
    for row in current:
        if row["who"] != "bot" or row["body"].startswith("["):
            continue
        for size in (6, 4):
            for i in range(min(200, len(row["body"])) - size + 1):
                phrase = row["body"][i : i + size]
                if not speech_learning.distinctive(phrase) or re.search(
                    r"[\s，。？！]", phrase
                ):
                    continue
                other = examples.get(phrase, set()) - {row["seq"]}
                if other:
                    options[phrase] = (len(other), len(phrase))
    return sorted(options, key=options.get, reverse=True)[:20]


async def scan_batch(store, record, run, scope, upto, generate):
    start, end = bounds(record)
    prior = await store.rows(
        "SELECT VALUE last_seq FROM dream_replay_batch WHERE run=$run AND scope=$scope ORDER BY last_seq DESC LIMIT 1;",
        run=run,
        scope=scope,
    )
    after = prior[0] if prior else 0
    rows = await store.rows(
        """SELECT seq,scope,uid,who,at,body,is_notify FROM utterance WHERE scope=$scope AND seq>$after AND seq<=$upto AND at>=$start AND at<=$end ORDER BY seq LIMIT 48;""",
        scope=scope,
        after=after,
        upto=upto,
        start=start,
        end=end,
    )
    if not rows:
        return False
    high = rows[-1]["seq"]
    history = await store.rows(
        "SELECT seq,body FROM utterance WHERE scope=$scope AND who='bot' AND seq<=$high AND at>=$start ORDER BY seq;",
        scope=scope,
        high=high,
        start=start,
    )
    patterns, witness = await speech_learning.discover(
        store, scope, generate, rows, rows[0]["seq"] - 1, fragment_hints(rows, history)
    )
    events = await store.rows(
        "SELECT first_seq,end_seq FROM conversation_event WHERE scope=$scope AND first_seq<=$last AND end_seq>=$first ORDER BY first_seq;",
        scope=scope,
        first=rows[0]["seq"],
        last=high,
    )
    async with store.graph_lock:
        links = []
        for e in events:
            user = [
                r
                for r in rows
                if r["who"] == "user"
                and not r["is_notify"]
                and e["first_seq"] <= r["seq"] <= e["end_seq"]
            ]
            if user:
                for o in await history_links.proposals(store, scope, e, user, generate):
                    links.append(
                        dict(**o, scope=scope, key=key(scope, o["source"], o["target"]))
                    )
        known = set(await store.rows("SELECT VALUE key FROM speech_pattern;"))
        seen = set(
            await store.rows(
                "SELECT VALUE key FROM speech_witness WHERE scope=$scope;", scope=scope
            )
        )
        batch = dict(
            run=run,
            scope=scope,
            last_seq=high,
            messages=len(rows),
            today=sum(str(r["at"])[:10] == end[:10] for r in rows),
            patterns=[p["phrase"] for p in patterns],
            new_patterns=[p["phrase"] for p in patterns if p["key"] not in known],
            new_proofs=list({w["key"] for w in witness if w["key"] not in seen}),
            links=[
                dict(scope=scope, source=l["source"], target=l["target"]) for l in links
            ],
        )
        await store.db.query(
            "BEGIN TRANSACTION;"
            + speech_learning.SAVE_STATEMENTS
            + """
         FOR $l IN $links {UPSERT type::record('history_link',$l.key) CONTENT $l;};
         CREATE type::record('dream_replay_batch',$id) CONTENT $batch;
         COMMIT TRANSACTION;""",
            dict(
                patterns=patterns,
                proof=witness,
                links=links,
                id=key(run, scope, high),
                batch=batch,
            ),
        )
    return True


async def graph_audit(store, streams):
    records = await store.rows("SELECT scope,seq,body FROM utterance;")
    originals = {(r["scope"], r["seq"]): r["body"] for r in records}
    owners = {
        (t["scope"], seq): t["event"]
        for t in await store.rows("SELECT event,scope,seqs FROM dialog_turn;")
        for seq in t["seqs"]
    }
    invalid = []
    pending = 0
    for l in await store.rows(
        "SELECT key,scope,source,target,current,earlier FROM history_link;"
    ):
        a = (l["scope"], l["source"])
        b = (l["scope"], l["target"])
        if (
            not history_links.linkable(l["current"], l["earlier"])
            or a not in originals
            or b not in originals
            or a[1] <= b[1]
            or not all(
                l[k] and l[k] in originals[ref]
                for k, ref in [("current", a), ("earlier", b)]
            )
            or (a in owners and b in owners and owners[a] == owners[b])
        ):
            invalid.append(l)
        elif a not in owners or b not in owners:
            pending += 1
    if invalid:
        await store.db.query(
            """BEGIN TRANSACTION; FOR $l IN $invalid {UPSERT type::record('dream_link_review',$l.key) CONTENT $l;DELETE type::record('history_link',$l.key);};COMMIT TRANSACTION;""",
            {"invalid": invalid},
        )
    graph = await atlas.network(store, streams)
    ids = set()
    for r in graph:
        # The atlas response contains both native records and persistent editor
        # instructions. Only native vertices can be endpoints of these raw edges.
        if r["type"] in ("link", "graph_edit", "graph_edit_meta"):
            continue
        if r["type"] == "fact":
            ids.add("fact:" + r["key"])
        elif r["type"] == "event":
            ids.update((r["key"], "summary:" + r["key"]))
        else:
            ids.add(r["id"])
    edges = [r for r in graph if r["type"] == "link"]
    audit = dict(
        version=2,
        links_checked=len(edges),
        by_type=dict(Counter(r["kind"] for r in edges)),
        dangling=sum(r["a"] not in ids or r["b"] not in ids for r in edges),
        quarantined=len(invalid),
        awaiting_turn=pending,
    )
    from .graph_editor import revision

    edit_version = revision(graph)
    if edit_version:
        from . import edited_recall

        projected = await edited_recall.index(store, edit_version, refresh=True)
        visible = Counter(label for neighbors in projected.adj.values()
                          for _, direction, label in neighbors if direction == "→")
        audit["edited_view"] = dict(version=edit_version, nodes=len(projected.nodes),
                                    links=sum(visible.values()), by_type=dict(visible))
    return audit


async def finalize(store, run, record, streams):
    await speech_learning.refine_scenes(store)
    graph = await graph_audit(store, streams)
    replay = await report(store, run, record)
    saved = {
        (r["scope"], r["source"], r["target"])
        for r in await store.rows("SELECT scope,source,target FROM history_link;")
    }
    added = replay["new_callbacks"]
    replay["new_callbacks"] = [
        r for r in added if (r["scope"], r["source"], r["target"]) in saved
    ]
    replay["rejected_callbacks"] = len(added) - len(replay["new_callbacks"])
    return replay, graph


async def report(store, run, record):
    batches = await store.rows(
        "SELECT messages,today,patterns,new_patterns,new_proofs,links FROM dream_replay_batch WHERE run=$run;",
        run=run,
    )
    phrases = sorted({p for b in batches for p in b["patterns"]})
    styles = await store.rows(
        "SELECT phrase,scenes FROM speech_pattern WHERE phrase IN $phrases;",
        phrases=phrases,
    )
    return dict(
        start=bounds(record)[0],
        end=bounds(record)[1],
        messages=sum(b["messages"] for b in batches),
        today=sum(b["today"] for b in batches),
        styles=styles,
        new_styles=sorted({p for b in batches for p in b["new_patterns"]}),
        new_proofs=len({p for b in batches for p in b["new_proofs"]}),
        new_callbacks=[l for b in batches for l in b["links"]],
    )
