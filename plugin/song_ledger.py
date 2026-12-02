"""Ingest verified job receipts and audio file pointers into SurrealDB."""

import asyncio
import re
from datetime import datetime, timedelta
import json
from pathlib import Path
from . import audio_library
from .memory import key


def read_json(p):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def scan(folder, archived=()):
    jobs = []
    for req in Path(folder).glob("*/request.json"):
        try:
            r = read_json(req)
            root = req.parent
            result = (
                read_json(root / "result.json")
                if (root / "result.json").is_file()
                else {}
            )
            delivery = (
                read_json(root / "delivery.json")
                if (root / "delivery.json").is_file()
                else {}
            )
            route = r.get("route") or {}
            sender = r.get("requested_by") or route
            status = result.get("status") or "unknown"
            confirmed = (
                delivery.get("sent") is True
                and bool(delivery.get("message_id"))
                and bool(route.get("target"))
                and str(delivery.get("target")) == str(route["target"])
            )
            jobs.append(
                dict(
                    key=root.name,
                    track=key(str(r.get("song") or "未命名").strip()),
                    audio=audio_library.pointer(root, result),
                    parent=str(r.get("parent_job") or ""),
                    song=str(r.get("song") or "未命名"),
                    scope=sender.get("session_id") or "",
                    delivery_scope=route.get("session_id") or "",
                    receiver=str(delivery.get("target")) if confirmed else "",
                    trigger=str(
                        r.get("trigger_message_id") or r.get("topic_message_id") or ""
                    ),
                    request=str(r.get("original_request") or r.get("request") or "")[
                        :340
                    ],
                    created=r.get("created_at") or 0,
                    status=status,
                    stage=result.get("stage") or "",
                    delivery="sent"
                    if confirmed
                    else ("failed" if delivery.get("sent") is False else "unconfirmed"),
                    mid=str(delivery["message_id"]) if confirmed else "",
                )
            )
        except (OSError, ValueError, TypeError, KeyError):
            continue
    # A removed job directory can still have a historical recording. Preserve
    # its outcome and refresh the scoped file pointer from the current suite.
    seen = {r["key"] for r in jobs}
    for job in archived:
        audio = job.get("audio")
        if not audio or job["key"] in seen:
            continue
        relative = audio.get("relative") or audio["filename"]
        old = dict(
            status="success",
            audio_path=relative,
            audio_sha256=audio["recording"],
            seconds=audio.get("seconds"),
        )
        updated = audio_library.pointer(Path(folder) / job["key"], old)
        if updated != audio:
            jobs.append({**job, "audio": updated})
    return jobs


async def sync_jobs(store, folder):
    saved = {r["key"]: r for r in await store.rows("SELECT * OMIT id FROM sing_job;")}
    rows = await asyncio.to_thread(scan, folder, saved.values())
    for job in rows:
        if job["trigger"] or not job["scope"] or not job["created"]:
            continue
        at = datetime.fromtimestamp(float(job["created"]))
        candidates = await store.rows(
            """SELECT mid,body FROM utterance WHERE scope=$scope AND who='user'
            AND at>=$earliest AND at<=$latest AND string::contains(body,$song);""",
            scope=job["scope"],
            song=job["song"],
            earliest=(at - timedelta(seconds=90)).isoformat(sep=" "),
            latest=at.isoformat(sep=" "),
        )
        exact = [r for r in candidates if r["body"] == job["request"]]
        matches = (
            exact
            if exact
            else [r for r in candidates if re.search(r"唱|点.{0,2}歌|翻唱", r["body"])]
        )
        if len(matches) == 1:
            job["trigger"] = matches[0]["mid"]
            job["link_basis"] = (
                "同会话中点歌原话唯一匹配"
                if exact
                else "同会话歌名与建单前90秒唯一点歌匹配"
            )
    for job in rows:
        audio = job.get("audio")
        if audio is None:
            job.pop("audio", None)
        previous = (saved.get(job["key"]) or {}).get("audio")
        if (
            audio
            and previous
            and audio["file"] == previous["file"]
            and audio["recording"].startswith("job-")
        ):
            audio["recording"] = previous["recording"]
    rows = [r for r in rows if saved.get(r["key"]) != r]
    if rows:
        await store.db.query(
            """BEGIN TRANSACTION;
            FOR $r IN $rows {UPSERT type::record('sing_job',$r.key) CONTENT $r;
            """
            + audio_library.UPSERT
            + """};
            """
            + audio_library.PRUNE
            + """COMMIT TRANSACTION;""",
            {"rows": rows},
        )
    return bool(rows)


async def for_event(store, scope, event):
    seqs = await store.rows(
        "SELECT VALUE seqs FROM dialog_turn WHERE scope=$scope AND event=$event;",
        scope=scope,
        event=event,
    )
    ids = [i for a in seqs for i in a]
    if not ids:
        return []
    messages = await store.rows(
        "SELECT mid,quote_mid FROM utterance WHERE scope=$scope AND seq IN $seqs;",
        scope=scope,
        seqs=ids,
    )
    mids = list({m["mid"] for m in messages})
    refs = list(
        {m.get("quote_mid") for m in messages if m.get("quote_mid")} | set(mids)
    )
    return await store.rows(
        """SELECT song,status,stage,delivery,created,link_basis FROM sing_job WHERE parent=''
        AND ((scope=$scope AND trigger IN $mids) OR (delivery_scope=$scope AND mid IN $refs))
        ORDER BY created;""",
        scope=scope,
        mids=mids,
        refs=refs,
    )


async def overview(store):
    from collections import Counter

    scopes = await store.rows(
        "SELECT scope,count() AS n FROM utterance GROUP BY scope ORDER BY n DESC;"
    )
    for s in scopes:
        people = await store.rows(
            "SELECT user_nickname,seq FROM utterance WHERE scope=$scope AND who='user' ORDER BY seq DESC LIMIT 1;",
            scope=s["scope"],
        )
        s["name"] = people[0].get("user_nickname") if people else "会话"
        summary = await store.rows(
            "SELECT change.direction AS delta FROM conversation_event WHERE scope=$scope;",
            scope=s["scope"],
        )
        s["changes"] = sum(bool(r.get("delta")) for r in summary)
        s["total"] = len(summary)
        s["events"] = await store.rows(
            "SELECT key,title,first_seq,purpose,change.direction AS delta FROM conversation_event WHERE scope=$scope ORDER BY first_seq DESC LIMIT $limit;",
            scope=s["scope"],
            limit=max(1, 800 // max(1, len(scopes))),
        )
        nums = await store.rows(
            "SELECT count() AS n FROM dialog_turn WHERE scope=$scope GROUP ALL;",
            scope=s["scope"],
        )
        s["turns"] = nums[0]["n"] if nums else 0
    statuses = await store.rows("SELECT status,delivery,parent,scope FROM sing_job;")
    main = [j for j in statuses if not j["parent"]]
    return dict(
        scopes=scopes,
        songs=dict(
            total=len(main),
            statuses=dict(Counter(j["status"] for j in main)),
            sent=sum(j["delivery"] == "sent" for j in main),
            unscoped=sum(not j["scope"] for j in main),
            parts=len(statuses) - len(main),
        ),
    )
