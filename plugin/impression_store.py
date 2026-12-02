"""Versioned first-person impressions attached to an established QQ relationship."""

from datetime import datetime
from zoneinfo import ZoneInfo
import re
import unicodedata

import msgpack

from . import qq_identity

ZONE = ZoneInfo("Asia/Shanghai")
MAX_LABEL = 40
MAX_REASON = 300
MAX_PROOFS = 4
MAX_LABELS = 8

SCHEMA = """
DEFINE TABLE IF NOT EXISTS qq_impression TYPE RELATION IN qq_bot_account OUT qq_identity SCHEMALESS;
DEFINE TABLE IF NOT EXISTS qq_impression_revision SCHEMALESS;
DEFINE INDEX IF NOT EXISTS impression_history ON qq_impression_revision FIELDS account,peer,at;
DEFINE TABLE IF NOT EXISTS qq_impression_progress SCHEMALESS;
"""


class StaleImpressions(ValueError):
    """A newer review has already committed for this account and peer."""


async def initialize(store):
    await store.db.query(SCHEMA)


def _stamp(text):
    value = datetime.fromisoformat(text)
    if value.tzinfo is not None:
        value = value.astimezone(ZONE).replace(tzinfo=None)
    return value.isoformat(" ", timespec="microseconds")


def evidence_text(body):
    text = body.strip() if isinstance(body, str) else ""
    if text.startswith(("【合并转发消息", "[合并转发消息", "[聊天记录]")):
        return ""
    if re.fullmatch(
        r"(?:\s*[\[【](?:图片|表情包?|语音|视频|文件|动画表情|戳一戳)(?:[:：][^\]】]*)?[\]】]\s*)+",
        text,
    ):
        return ""
    return text


def authored_text(body, raw):
    """Use only the author's own text segments, without imported/quoted speakers."""
    if isinstance(raw, bytes) and raw:
        try:
            raw = msgpack.unpackb(raw, raw=False, strict_map_key=False)
        except (ValueError, TypeError):
            return ""
    if not isinstance(raw, list) or not raw:
        return evidence_text(body)
    own = []
    for segment in raw:
        if not isinstance(segment, dict) or segment.get("type") != "text":
            continue
        text = segment.get("data")
        if isinstance(text, str) and evidence_text(text):
            own.append(text.strip())
    return evidence_text(" ".join(own))


def _label_key(label):
    return unicodedata.normalize("NFKC", label).casefold()


def _text(row, field, limit):
    v = row.get(field)
    if not isinstance(v, str) or not 0 < len(v.strip()) <= limit:
        raise ValueError(f"无效的印象{field}")
    return v.strip()


def _proof_keys(value):
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_PROOFS:
        raise ValueError("每项印象须有可核对的直接私聊对话")
    pairs = set()
    for proof in value:
        if not isinstance(proof, dict):
            raise ValueError("印象依据的位置无效")
        pairs.add((_text(proof, "scope", 160), _text(proof, "reply", 160)))
    return sorted(pairs)


async def state(store, account, peer):
    """Internal complete state for the learner; chat callers use scope-bound lookup."""
    rows = await store.rows(
        """SELECT version,at,latest.items AS items FROM type::record('qq_impression',[$account,$peer]);""",
        account=account,
        peer=peer,
    )
    return rows[0] if rows else {"version": 0, "at": "", "items": []}


async def _proofs(store, account, peer, positions, at):
    if not positions:
        return {}
    rows = await store.rows(
        """SELECT scope,peer,account,
           incoming.{uid,mid,scope,platform,account_id,user_id,who,is_notify,at,body,raw} AS msg,
           reply.{uid,mid,scope,platform,account_id,user_id,who,is_notify,at,body,raw,reply_to,quote_mid} AS ans
           FROM qq_dialogue_proof WHERE account=$account AND peer=$peer AND scope IN $scopes
           AND record::id(reply) IN $replies AND reply_at<=$at
           AND type::record('qq_private_peer',scope).account_id=$account
           AND type::record('qq_private_peer',scope).user_id=$peer
           AND record::exists(type::record('qq_acquainted',[$account,$peer]));""",
        account=account,
        peer=peer,
        scopes=list({s for s, _ in positions}),
        replies=list({u for _, u in positions}),
        at=at,
    )
    valid = {}
    for row in rows:
        msg, ans, scope = row["msg"], row["ans"], row["scope"]
        if not msg or not ans:
            continue
        if any(
            m.get("account_id") != account
            or m.get("scope") != scope
            or m.get("platform") != "qq"
            or m.get("is_notify")
            or not authored_text(m.get("body"), m.get("raw"))
            for m in (msg, ans)
        ):
            continue
        link = ans.get("reply_to")
        if link is None or link == "":
            link = ans.get("quote_mid")
        if (
            msg.get("who") != "user"
            or msg.get("user_id") != peer
            or ans.get("who") != "bot"
            or ans.get("user_id") != account
            or link is None
            or msg.get("mid") is None
            or str(link) != str(msg["mid"])
            or not msg.get("at")
            or not ans.get("at")
            or not _stamp(msg["at"]) <= _stamp(ans["at"]) <= at
        ):
            continue
        valid[(scope, ans["uid"])] = {
            "scope": scope,
            "incoming": msg["uid"],
            "reply": ans["uid"],
            "incoming_at": msg["at"],
            "reply_at": ans["at"],
        }
    if not positions.issubset(valid):
        raise ValueError("印象所引位置无法核实为该账号与麦麦的直接文字对话")
    return valid


WRITE = """
BEGIN TRANSACTION;
LET $edge=type::record('qq_impression',[$account,$peer]);
LET $cursor=type::record('qq_impression_progress',[$account,$peer,$scope]);
IF ($edge.version ?? 0)!=$expected OR ($advance AND ($cursor.seq ?? 0)!=$from) { THROW 'stale-impression'; };
IF $changed {
    LET $revision=type::record('qq_impression_revision',[$account,$peer,$next]);
    CREATE $revision SET account=$account,peer=$peer,version=$next,at=$at,items=$items,retired=$retired;
    IF !record::exists($edge) {
        LET $bot=type::record('qq_bot_account',$account);
        LET $user=type::record('qq_identity',$peer);
        RELATE $bot->qq_impression->$user SET id=$edge,account=$account,peer=$peer,version=$next,at=$at,latest=$revision;
    } ELSE { UPDATE $edge SET version=$next,at=$at,latest=$revision; };
};
IF $advance { UPSERT $cursor SET account=$account,peer=$peer,scope=$scope,seq=$to,
    evaluated=(evaluated ?? false) OR $evaluated; };
COMMIT TRANSACTION;
"""


async def apply(
    store,
    account,
    peer,
    expected_version,
    items,
    *,
    at,
    retired=None,
    progress=None,
    evaluated=True,
):
    """Atomically replace a reviewed set, retire old labels, and optionally advance its evidence cursor."""
    if not (
        qq_identity.ACCOUNT.fullmatch(account)
        and qq_identity.ACCOUNT.fullmatch(peer)
        and account != peer
    ):
        raise ValueError("印象须绑定当前机器人与真实 QQ 账号")
    if (
        not isinstance(items, list)
        or len(items) > MAX_LABELS
        or not isinstance(retired or {}, dict)
    ):
        raise ValueError("无效的印象集合")
    at = _stamp(at)
    scope, from_seq, to_seq = progress if progress is not None else ("", 0, 0)
    if progress is not None and (
        not scope
        or type(from_seq) != int
        or type(to_seq) != int
        or not 0 <= from_seq < to_seq
    ):
        raise ValueError("无效的印象学习进度")
    async with store.lock:
        current = await state(store, account, peer)
        if current["version"] != expected_version or (
            current["at"] and current["at"] > at
        ):
            raise StaleImpressions("请重新读取当前印象")
        old = {_label_key(r["label"]): r for r in current["items"]}
        active = {}
        removals = {}
        positions = set()

        def material(row, label):
            reason = _text(row, "reason", MAX_REASON)
            keys = _proof_keys(row.get("proofs"))
            positions.update(keys)
            return {"label": label, "reason": reason, "keys": keys}

        for row in items:
            label = _text(row, "label", MAX_LABEL)
            key = _label_key(label)
            if key in active:
                raise ValueError("不能重复设置同一印象")
            active[key] = material(row, label)
        for label, row in (retired or {}).items():
            key = _label_key(label)
            if key in removals or key not in old:
                raise ValueError("待撤回的印象已改变")
            removals[key] = material(row, old[key]["label"])
        if old.keys() - active.keys() != removals.keys():
            raise ValueError("撤回每一项旧印象都需要对应的新依据")
        evidence = await _proofs(store, account, peer, positions, at)

        def resolve(materials, preserve):
            records = []
            for k, row in sorted(materials.items()):
                record = {
                    "account": account,
                    "peer": peer,
                    "label": row["label"],
                    "reason": row["reason"],
                    "at": at,
                    "proofs": [evidence[p] for p in row["keys"]],
                }
                prev = old.get(k)
                if preserve and prev and record | {"at": prev["at"]} == prev:
                    record = prev
                records.append(record)
            return records

        updated = resolve(active, True)
        changed = updated != current["items"]
        if not changed and not progress:
            return {"version": expected_version, "changed": False}
        if progress:
            cursors = await store.rows(
                """SELECT account_id,user_id,type::record('qq_impression_progress',[$account,$peer,$scope]).seq AS seq
                   FROM type::record('qq_private_peer',$scope);""",
                account=account,
                peer=peer,
                scope=scope,
            )
            if (
                not cursors
                or cursors[0].get("account_id") != account
                or cursors[0].get("user_id") != peer
            ):
                raise ValueError("进度不属于当前私聊对象")
            if (cursors[0].get("seq") or 0) != from_seq:
                raise StaleImpressions("这段对话的印象整理进度已改变")
        version = expected_version + int(changed)
        await store.db.query(
            WRITE,
            {
                "account": account,
                "peer": peer,
                "at": at,
                "expected": expected_version,
                "next": version,
                "changed": changed,
                "items": updated,
                "retired": resolve(removals, False),
                "advance": progress is not None,
                "scope": scope,
                "from": from_seq,
                "to": to_seq,
                "evaluated": evaluated,
            },
        )
        if changed:
            store.activity.changed()
        return {"version": version, "changed": changed}


async def lookup(store, account, scopes, *, end="", peers=None):
    """Return the impressions in effect at the given time whose evidence is visible to this caller."""
    if not account or not scopes or (peers is not None and not peers):
        return []
    allowed = await store.rows(
        """SELECT session_id,user_id FROM qq_private_peer WHERE account_id=$account AND session_id IN $scopes;""",
        account=account,
        scopes=list(scopes),
    )
    visible = {r["session_id"]: r["user_id"] for r in allowed}
    targets = set(visible.values())
    if peers is not None:
        targets.intersection_update(peers)
    if not targets:
        return []
    items = (
        """(SELECT VALUE items FROM qq_impression_revision WHERE peer=$parent.peer AND account=$account
            AND at<$end ORDER BY version DESC LIMIT 1)[0]"""
        if end
        else "latest.items"
    )
    rows = await store.rows(
        f"SELECT peer,{items} AS items FROM qq_impression WHERE account=$account AND peer IN $peers ORDER BY peer;",
        account=account,
        peers=list(targets),
        end=_stamp(end) if end else "",
    )
    return [
        item
        for row in rows
        for item in (row.get("items") or [])
        if item["proofs"]
        and all(visible.get(p["scope"]) == row["peer"] for p in item["proofs"])
    ]
