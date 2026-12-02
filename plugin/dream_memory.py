"""Independent dream scheduling, evidence checking and private dream journal."""

import asyncio
import json
import re
from time import perf_counter
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from .memory import decode
from . import dream_replay, impression_learning, node_review

RULES = Path(__file__).with_name("dream_rules.md").read_text(encoding="utf-8-sig")
ZONE = ZoneInfo("Asia/Shanghai")


def due_day(now, hour):
    local = now.astimezone(ZONE)
    return (local.date() - timedelta(days=int(local.hour < hour))).isoformat()


async def initialize(store):
    await dream_replay.initialize(store)
    await store.db.query("""DEFINE TABLE IF NOT EXISTS memory_dream SCHEMALESS;
        DEFINE TABLE IF NOT EXISTS dream_evidence_review SCHEMALESS;""")


async def check_evidence(store):
    facts = await store.rows(
        "SELECT key,scope,basis FROM knowledge_fact WHERE distilled=true;"
    )
    proofs = await store.rows(
        "SELECT key,fact,scope,seq,uid,quote FROM knowledge_source;"
    )
    originals = await store.rows("SELECT uid,scope,seq,at,body FROM utterance;")
    messages = {(m["scope"], m["seq"]): m for m in originals}
    events = {
        (e["scope"], e["key"])
        for e in await store.rows("SELECT scope,key FROM conversation_event;")
    }
    turns = {
        (t["scope"], s)
        for t in await store.rows("SELECT scope,event,seqs FROM dialog_turn;")
        if (t["scope"], t["event"]) in events
        for s in t["seqs"]
    }
    fact_scope = {f["key"]: f["scope"] for f in facts}
    supported = set()
    valid = 0
    fixed = []
    invalid = []
    pending = 0
    for ref in proofs:
        if ref["fact"] not in fact_scope:
            continue
        loc = (ref["scope"], ref["seq"])
        msg = messages.get(loc)
        if (
            not msg
            or fact_scope[ref["fact"]] != ref["scope"]
            or not ref["quote"]
            or ref["quote"] not in msg["body"]
        ):
            invalid.append(ref)
            continue
        supported.add(ref["fact"])
        valid += 1
        if ref["uid"] != msg["uid"]:
            fixed.append(dict(key=ref["key"], uid=msg["uid"], at=msg["at"]))
        if loc not in turns:
            pending += 1
    hidden = sorted(fact_scope.keys() - supported)
    if fixed or invalid or hidden:
        await store.db.query(
            """BEGIN TRANSACTION;
          FOR $r IN $fixed { UPDATE type::record('knowledge_source',$r.key) SET uid=$r.uid,at=$r.at; };
          FOR $r IN $invalid { UPSERT type::record('dream_evidence_review',$r.key) CONTENT $r;
            DELETE type::record('knowledge_source',$r.key); };
          FOR $k IN $hidden { UPDATE type::record('knowledge_fact',$k) SET distilled=false; };
          COMMIT TRANSACTION;""",
            dict(fixed=fixed, invalid=invalid, hidden=hidden),
        )
    return dict(
        facts=len(facts),
        sources=valid,
        repaired=len(fixed),
        quarantined=len(invalid),
        unsupported=len(hidden),
        awaiting_turn=pending,
    )


class MemoryDream:
    def __init__(
        self, store, generate, settings, logger, get_streams=None, *, persona="", owner_id=""
    ):
        self.get_streams = get_streams
        self.persona = persona
        self.owner_id = owner_id
        self.store, self.generate, self.settings, self.logger = (
            store,
            generate,
            settings,
            logger,
        )

    async def request_run(self, request_id, scope="", node=""):
        if not self.settings().enabled:
            raise ValueError("独立梦境已关闭")
        if not re.fullmatch(r"[0-9a-f]{32}", request_id):
            raise ValueError("无效的运行编号")
        run_id = "manual-" + request_id
        target = None
        if scope or node:
            if not scope or not node.startswith("event:"):
                raise ValueError("定向复审需要真实会话和事件节点")
            requested = await node_review.node_edits.inspect(self.store, scope, node)
            target = dict(scope=scope, node=node, version=requested["version"])
        stamp = datetime.now(ZONE)
        # The worker remains the only writer of knowledge. Repeating a request keeps its original run.
        targets = await self.store.rows(
            "SELECT scope,math::max(seq) AS upto,count() AS messages FROM utterance GROUP BY scope;"
        )
        await self.store.db.query(
            """BEGIN TRANSACTION;
            IF !record::exists(type::record('memory_dream',$k)) {
                CREATE type::record('memory_dream',$k) CONTENT $record;
            };
            COMMIT TRANSACTION;""",
            dict(
                k=run_id,
                record=dict(
                    run_id=run_id,
                    day=stamp.date().isoformat(),
                    state="整理中",
                    started=stamp.isoformat(timespec="microseconds"),
                    targets=targets,
                    review_target=target,
                ),
            ),
        )
        return {"run_id": run_id}

    async def trace(self, run_id, event, **fields):
        if not run_id.startswith("manual-"):
            return
        path = self.store.folder / "dream-traces" / (run_id + ".jsonl")
        row = dict(
            time=datetime.now(ZONE).isoformat(timespec="milliseconds"),
            run_id=run_id,
            event=event,
            **fields,
        )

        def append():
            path.parent.mkdir(exist_ok=True)
            with path.open("a", encoding="utf8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")

        await asyncio.to_thread(append)

    async def latest(self):
        records = await self.store.rows("""SELECT run_id,day,state,started,finished,audit,replay,graph_audit,node_audit,story FROM memory_dream
            ORDER BY started DESC LIMIT 1;""")
        return records[0] if records else {}

    async def tick(self, now):
        from . import information

        cfg = self.settings()
        if not cfg.enabled:
            return False
        # Older audit receipts counted fact keys without the atlas projection's prefix.
        # Recheck with the corrected endpoint mapping and keep a dated amendment.
        outdated = await self.store.rows(
            "SELECT * FROM memory_dream WHERE state='已完成' AND graph_audit IS NOT NONE AND graph_audit.version IS NONE ORDER BY started LIMIT 1;"
        )
        if outdated:
            old = outdated[0]
            rid = old.get("run_id") or old["day"]
            async with self.store.graph_lock:
                streams = (
                    await self.get_streams(platform="qq") if self.get_streams else []
                )
                replay, graph = await dream_replay.finalize(
                    self.store, rid, old, streams
                )
            await self.store.db.query(
                "UPDATE type::record('memory_dream',$rid) SET replay=$r,graph_audit=$g,rechecked=$at;",
                dict(rid=rid, r=replay, g=graph, at=now.astimezone(ZONE).isoformat()),
            )
            await self.trace(rid, "graph_rechecked", replay=replay, graph=graph)
            return True
        day = due_day(now, cfg.hour)
        previous = await self.store.rows(
            "SELECT * FROM memory_dream WHERE state!='已完成' ORDER BY started LIMIT 1;"
        )
        record = (
            previous
            or await self.store.rows(
                "SELECT * FROM type::record('memory_dream',$day);", day=day
            )
            or [{}]
        )[0]
        if record.get("state") == "已完成":
            return False
        stamp = now.astimezone(ZONE).isoformat(timespec="seconds")
        if not record:
            targets = await self.store.rows(
                "SELECT scope,math::max(seq) AS upto FROM utterance GROUP BY scope;"
            )
            record = dict(day=day, state="整理中", started=stamp, targets=targets)
            await self.store.db.query(
                "CREATE type::record('memory_dream',$day) CONTENT $r;",
                dict(day=day, r=record),
            )
            self.logger.info("记忆链梦境开始：%s", day)
        day = record.get("run_id") or record["day"]
        observed = bool(record.get("run_id"))

        async def generate(system, data):
            if not observed:
                return await self.generate(system, data)
            await self.trace(
                day,
                "model_request",
                task="memory",
                temperature=0,
                max_tokens=2300,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
                ],
            )
            started = perf_counter()
            try:
                response = await self.generate(system, data)
                # Keep only the task's public structured output fields.
                try:
                    value = decode(response)
                except ValueError:
                    # The learner handles its own output format and retry. Tracing must
                    # not reject a response that the learner itself can interpret.
                    value = {}
                fields = {
                    k: value[k]
                    for k in (
                        "story",
                        "facts",
                        "entries",
                        "patterns",
                        "pairs",
                        "styles",
                        "groups",
                        "set",
                        "remove",
                        "edits",
                        "segments",
                    )
                    if k in value
                }
                await self.trace(
                    day,
                    "model_result",
                    seconds=round(perf_counter() - started, 4),
                    output=fields,
                    response=response,
                )
                return response
            except Exception as e:
                await self.trace(
                    day,
                    "model_error",
                    seconds=round(perf_counter() - started, 4),
                    error=type(e).__name__,
                )
                raise

        if record["state"] == "整理中":
            target = record.get("review_target")
            if target:
                scope, node = target["scope"], target["node"]
                try:
                    actor = "dream:" + day
                    saved = await self.store.rows(
                        "SELECT VALUE result FROM type::record('node_revision',$r);",
                        r=node_review.key(scope, node, actor, day),
                    )
                    if saved:
                        edits = saved
                    else:
                        snap = await node_review.node_edits.inspect(
                            self.store, scope, node
                        )
                        if snap["version"] != target["version"]:
                            raise ValueError("事件在提交复审后已改变")
                        item = {
                            **snap["data"],
                            "node": node,
                            "version": snap["version"],
                        }
                        edits = await node_review.review_event(
                            self.store, scope, item, generate, actor, day
                        )
                    rejected = []
                except ValueError as exc:
                    edits = []
                    rejected = [{"node": node, "reason": str(exc)[:200]}]
                await self.trace(
                    day,
                    "node_review",
                    scope=scope,
                    checked=[node],
                    edits=edits,
                    rejected=rejected,
                )
                await self.store.db.query(
                    "UPDATE type::record('memory_dream',$rid) SET state='已完成',finished=$at,node_audit=$audit;",
                    dict(
                        rid=day,
                        at=datetime.now(ZONE).isoformat(timespec="milliseconds"),
                        audit=dict(node=node, edits=edits, rejected=rejected),
                    ),
                )
                await self.trace(day, "complete", edits=edits, rejected=rejected)
                return True
            review = await node_review.dream_step(
                self.store, day, record["targets"], generate
            )
            if review:
                await self.trace(day, "node_review", **review)
                return True
            if await impression_learning.advance(
                self.store, generate, record["targets"], self.persona
            ):
                await self.trace(day, "impressions_reviewed")
                return True
            # One bounded pass per scope. The sole knowledge writer calls this method.
            progress = False
            await self.trace(day, "scan", targets=record["targets"])
            for target in record["targets"]:
                scope = target["scope"]
                started = perf_counter()
                distilled = await information.distill(self.store, scope, generate)
                advanced = (
                    False
                    if distilled
                    else await information.advance(
                        self.store, scope, generate, ceiling=target["upto"]
                    )
                )
                await self.trace(
                    day,
                    "scope_checked",
                    scope=scope,
                    upto=target["upto"],
                    distilled=distilled,
                    advanced=advanced,
                    seconds=round(perf_counter() - started, 4),
                )
                progress = progress or distilled or advanced
            if progress:
                return True
            replayed = False
            for target in record["targets"]:
                if await dream_replay.scan_batch(
                    self.store, record, day, target["scope"], target["upto"], generate
                ):
                    replayed = True
                    await self.trace(
                        day, "replay_batch", scope=target["scope"], upto=target["upto"]
                    )
            if replayed:
                return True
            started = perf_counter()
            audit = await check_evidence(self.store)
            from . import style_lesson, personality_graph, person_identity, recipient_alias

            streams = await self.get_streams(platform="qq") if self.get_streams else []
            async with self.store.graph_lock:
                await style_lesson.index_phrases(self.store)
                await personality_graph.reconcile(self.store, generate)
                await person_identity.reconcile(self.store, streams)
                alias_changes = await recipient_alias.reconcile(self.store, self.owner_id)
                replay, graph = await dream_replay.finalize(
                    self.store, day, record, streams
                )
            await self.trace(day, "style_and_links", replay=replay, graph=graph, account_alias_changes=alias_changes)

            await self.trace(
                day,
                "evidence_audit",
                seconds=round(perf_counter() - started, 4),
                result=audit,
            )
            await self.store.db.query(
                "UPDATE type::record('memory_dream',$day) SET state='整理完毕',audit=$audit,replay=$replay,graph_audit=$graph;",
                dict(day=day, audit=audit, replay=replay, graph=graph),
            )
            record.update(state="整理完毕", audit=audit)
        story = ""
        if cfg.journal:
            # Never pass message bodies, account names or individual conclusions to the journal model.
            answer = decode(
                await generate(
                    "写一则第一人称微型梦境。根据整理工作的感受自由想象，60至120个中文字，不提用户或任何具体聊天。不声称梦中的事发生过。返回 JSON 对象，story 字段为梦的正文。",
                    record["audit"],
                )
            )
            if not isinstance(answer.get("story"), str) or not answer["story"].strip():
                raise ValueError("梦境札记缺少正文")
            story = answer["story"].strip()[:400]
        await self.store.db.query(
            "UPDATE type::record('memory_dream',$day) SET state='已完成',finished=$at,story=$story;",
            dict(
                day=day,
                at=datetime.now(ZONE).isoformat(timespec="milliseconds"),
                story=story,
            ),
        )
        await self.trace(day, "complete", audit=record["audit"], story=story)
        self.logger.info(
            "记忆链梦境完成：%s，核对 %d 条知识、%d 处依据",
            day,
            record["audit"]["facts"],
            record["audit"]["sources"],
        )
        return True
