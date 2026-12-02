"""Persist the QQ accounts that have a verifiable two-way private exchange."""

from collections import defaultdict

from . import person_identity, qq_identity

RELATION = "认识"
ALIASES = ("认识", "实际聊过", "聊过天", "聊天对象", "聊过的人", "交谈过", "打过交道")

SCHEMA = """
DEFINE TABLE IF NOT EXISTS qq_bot_account SCHEMALESS;
DEFINE TABLE IF NOT EXISTS qq_acquainted TYPE RELATION IN qq_bot_account OUT qq_identity SCHEMALESS;
DEFINE INDEX IF NOT EXISTS acquainted_peer ON qq_acquainted FIELDS account,peer UNIQUE;
DEFINE TABLE IF NOT EXISTS qq_dialogue_proof SCHEMALESS;
DEFINE INDEX IF NOT EXISTS proof_scope_time ON qq_dialogue_proof FIELDS account,peer,scope,reply_at;
DEFINE TABLE IF NOT EXISTS qq_acquaintance_cursor SCHEMALESS;
"""
FIELDS = "uid,seq,mid,at,who,user_id,reply_to,quote_mid"


def _mid(value):
    return str(value) if value is not None else ""


def _ref(row):
    # quote_mid is extracted from a top-level structured reply component during ingestion.
    return _mid(row.get("reply_to")) or _mid(row.get("quote_mid"))


async def _pairs(store, scope, account, peer, batch, cursor):
    common = {"scope": scope, "account": account, "peer": peer, "cursor": cursor}
    incoming = {
        r["uid"]: r
        for r in batch
        if r["who"] == "user" and str(r["user_id"]) == peer and _mid(r["mid"])
    }
    outgoing = {
        r["uid"]: r
        for r in batch
        if r["who"] == "bot"
        and str(r["user_id"]) == account
        and _ref(r)
        and _mid(r["mid"])
    }

    # A reply and its incoming message need not enter the archive in the same batch,
    # or even in arrival order. Reconcile either side against previously indexed data.
    if cursor and incoming:
        new_mids = {_mid(r["mid"]) for r in incoming.values()}
        prior_replies = await store.rows(
            f"""SELECT {FIELDS} FROM utterance WHERE scope=$scope AND account_id=$account AND platform='qq'
                AND who='bot' AND user_id=$account AND is_notify!=true AND seq<=$cursor
                AND (type::string(reply_to) IN $ids OR type::string(quote_mid) IN $ids)
                AND !record::exists(type::record('qq_dialogue_proof',[$scope,uid]));""",
            **common,
            ids=list(new_mids),
        )
        outgoing.update(
            (r["uid"], r)
            for r in prior_replies
            if _mid(r["mid"]) and _ref(r) in new_mids
        )
    if not outgoing:
        return []
    if cursor:
        refs = list({_ref(r) for r in outgoing.values()})
        prior_incoming = await store.rows(
            f"""SELECT {FIELDS} FROM utterance WHERE scope=$scope AND account_id=$account AND platform='qq'
                AND who='user' AND user_id=$peer AND is_notify!=true AND seq<=$cursor AND type::string(mid) IN $ids;""",
            **common,
            ids=refs,
        )
        incoming.update((r["uid"], r) for r in prior_incoming)
    by_mid = defaultdict(list)
    for r in incoming.values():
        by_mid[_mid(r["mid"])].append(r)
    proofs = []
    for reply in outgoing.values():
        original = max(
            (
                r
                for r in by_mid.get(_ref(reply), ())
                if r.get("at") and r["at"] <= reply["at"]
            ),
            key=lambda r: (r["at"], r["seq"]),
            default=None,
        )
        if original:
            proofs.append(
                {
                    "incoming": original["uid"],
                    "reply": reply["uid"],
                    "incoming_mid": _mid(original["mid"]),
                    "reply_mid": _mid(reply["mid"]),
                    "incoming_at": original["at"],
                    "reply_at": reply["at"],
                }
            )
    return proofs


WRITE = """
BEGIN TRANSACTION;
LET $bot=type::record('qq_bot_account',$account);
LET $user=type::record('qq_identity',$peer);
LET $edge=type::record('qq_acquainted',[$account,$peer]);
FOR $p IN $proofs {
    LET $link=type::record('qq_dialogue_proof',[$scope,$p.reply]);
    UPSERT $link SET account=$account,peer=$peer,scope=$scope,relation=$edge,
        incoming=type::record('utterance',$p.incoming),reply=type::record('utterance',$p.reply),
        incoming_mid=$p.incoming_mid,reply_mid=$p.reply_mid,incoming_at=$p.incoming_at,reply_at=$p.reply_at;
    IF !record::exists($edge) {
        UPSERT $bot SET qq=$account;
        UPSERT $user SET qq=$peer;
        RELATE $bot->qq_acquainted->$user SET id=$edge,account=$account,peer=$peer,label=$label,
            first_at=$p.reply_at,last_at=$p.reply_at,first_proof=$link,latest_proof=$link;
    } ELSE {
        IF $p.reply_at<$edge.first_at { UPDATE $edge SET first_at=$p.reply_at,first_proof=$link; };
        IF $p.reply_at>$edge.last_at { UPDATE $edge SET last_at=$p.reply_at,latest_proof=$link; };
    };
};
UPSERT type::record('qq_acquaintance_cursor',[$scope,$account,$peer]) SET seq=$last;
COMMIT TRANSACTION;
"""


async def sync(store):
    """Backfill/register newly eligible scopes and reconcile new messages. Called outside Memory.sync."""
    async with store.lock:
        if not getattr(store, "_acquaintance_schema", False):
            await store.db.query(SCHEMA)
            store._acquaintance_schema = True
        states = await store.rows("""
            SELECT session_id AS scope,account_id AS account,user_id AS peer,
                   type::record('qq_acquaintance_cursor',[session_id,account_id,user_id]).seq AS cursor,
                   (SELECT VALUE seq FROM utterance WHERE scope=$parent.session_id ORDER BY seq DESC LIMIT 1)[0] AS latest
            FROM qq_private_peer;""")
        total = 0
        for s in states:
            scope, account, peer = s["scope"], s["account"], s["peer"]
            if (
                not (
                    qq_identity.ACCOUNT.fullmatch(account)
                    and qq_identity.ACCOUNT.fullmatch(peer)
                )
                or peer == account
            ):
                continue
            cursor, latest = s.get("cursor") or 0, s.get("latest") or 0
            while cursor < latest:
                batch = await store.rows(
                    f"""SELECT {FIELDS} FROM utterance WHERE scope=$scope AND account_id=$account AND platform='qq'
                        AND is_notify!=true AND seq>$cursor AND seq<=$latest ORDER BY seq LIMIT 250;""",
                    scope=scope,
                    account=account,
                    cursor=cursor,
                    latest=latest,
                )
                proofs = (
                    await _pairs(store, scope, account, peer, batch, cursor)
                    if batch
                    else []
                )
                last = batch[-1]["seq"] if len(batch) == 250 else latest
                await store.db.query(
                    WRITE,
                    {
                        "scope": scope,
                        "account": account,
                        "peer": peer,
                        "label": RELATION,
                        "last": last,
                        "proofs": proofs,
                    },
                )
                cursor = last
                total += len(proofs)
        if total:
            store.activity.changed()
        return total


async def lookup(store, account, scopes, start="", end=""):
    """Return only proven links visible to this account in the supplied scopes and time window."""
    if not scopes or not account or (end and start >= end):
        return []
    # The range applies to BOTH source messages. Scope and peer come from the authenticated
    # QQ stream registry; display names and words inside a forwarded transcript have no role.
    where = """account=$account AND scope=$parent.session_id AND peer=$parent.user_id
               AND incoming_at>=$start AND ($end='' OR reply_at<$end)"""
    rows = await store.rows(
        f"""SELECT session_id,user_id,
              (SELECT record::id(incoming) AS incoming,record::id(reply) AS reply,
                      incoming_mid,reply_mid,incoming_at,reply_at,scope
               FROM qq_dialogue_proof WHERE {where} ORDER BY reply_at,reply LIMIT 1)[0] AS proof,
              (SELECT VALUE reply_at FROM qq_dialogue_proof WHERE {where} ORDER BY reply_at DESC LIMIT 1)[0] AS last_at
            FROM qq_private_peer WHERE account_id=$account AND session_id IN $allowed
              AND type::record('qq_acquainted',[$account,user_id]).label=$label ORDER BY user_id,session_id;""",
        account=str(account),
        allowed=list(scopes),
        start=start,
        end=end,
        label=RELATION,
    )
    result = {}
    for row in rows:
        if not (proof := row.get("proof")):
            continue
        uid = row["user_id"]
        item = result.setdefault(
            uid,
            {
                "account": str(account),
                "peer": uid,
                "node": person_identity.account_node("qq", uid),
                "relation": RELATION,
                "first_at": proof["reply_at"],
                "last_at": row["last_at"],
                "proofs": [],
            },
        )
        item["proofs"].append(proof)
        item["first_at"] = min(item["first_at"], proof["reply_at"])
        item["last_at"] = max(item["last_at"], row["last_at"])
    return list(result.values())
