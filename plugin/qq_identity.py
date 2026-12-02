"""QQ account identity in memory and display names at the QQ output boundary."""

from datetime import datetime
import asyncio
import re

ACCOUNT = re.compile(r"[1-9]\d{4,19}")
TOKEN = re.compile(r"\[\[qq:([1-9]\d{4,19})\]\]")


def ref(uid, fallback=""):
    uid = str(uid or "")
    return "[[qq:" + uid + "]]" if ACCOUNT.fullmatch(uid) else (fallback or uid)


async def initialize(store):
    await store.db.query("""DEFINE TABLE IF NOT EXISTS qq_identity SCHEMALESS;
        DEFINE TABLE IF NOT EXISTS qq_contact_display SCHEMALESS;
        DEFINE TABLE IF NOT EXISTS qq_private_peer SCHEMALESS;
        DEFINE TABLE IF NOT EXISTS qq_name SCHEMALESS;
        DEFINE TABLE IF NOT EXISTS qq_named TYPE RELATION IN qq_identity OUT qq_name SCHEMALESS;
        DEFINE INDEX IF NOT EXISTS qq_named_user ON qq_named FIELDS in;""")
    # Run once on an existing store; new utterances use the same transactional merge.
    cursor = await store.cursor("qq_identity")
    while True:
        rows = await store.rows(
            "SELECT seq,at,platform,user_id,user_nickname,who FROM utterance WHERE seq>$n ORDER BY seq LIMIT 500;",
            n=cursor,
        )
        if not rows:
            break
        cursor = rows[-1]["seq"]
        await store.db.query(
            "BEGIN TRANSACTION;"
            + MERGE
            + " UPSERT checkpoint:qq_identity SET seq=$last; COMMIT TRANSACTION;",
            dict(accounts=batch(rows), last=cursor),
        )

    if not await store.cursor("qq_names_v1"):
        await store.db.query(
            "BEGIN TRANSACTION; FOR $p IN (SELECT qq,aliases FROM qq_identity) {"
            + NAME_LINKS
            + "}; FOR $r IN (SELECT * FROM qq_contact_display) {"
            + DISPLAY_LINKS
            + "}; UPSERT checkpoint:qq_names_v1 SET seq=1; COMMIT TRANSACTION;"
        )


NAME_LINKS = """
    FOR $n IN $p.aliases {
        LET $word=type::record('qq_name',$n);
        LET $user=type::record('qq_identity',$p.qq);
        LET $edge=type::record('qq_named',['nickname',$p.qq,$n]);
        IF !record::exists($edge) {
            UPSERT $word SET label=$n;
            RELATE $user->qq_named->$word SET id=$edge,role='nickname';
        };
    };
"""

DISPLAY_LINKS = (
    """
    LET $user=type::record('qq_identity',$r.qq);
    UPSERT $user SET qq=$r.qq;
    IF $r.nickname != '' {
        LET $p={qq:$r.qq,aliases:[$r.nickname]};
"""
    + NAME_LINKS
    + """
    };
    LET $edge=type::record('qq_named',['remark',$r.account,$r.qq]);
    IF $r.remark = '' { DELETE $edge; } ELSE {
        LET $word=type::record('qq_name',$r.remark);
        IF $edge.out != $word {
            DELETE $edge;
            UPSERT $word SET label=$r.remark;
            RELATE $user->qq_named->$word SET id=$edge,role='remark',account=$r.account;
        };
    };
"""
)


def batch(rows):
    people = {}
    for row in rows:
        uid = str(row.get("user_id") or "")
        if (
            row.get("platform") != "qq"
            or row.get("who") != "user"
            or not ACCOUNT.fullmatch(uid)
        ):
            continue
        person = people.setdefault(
            uid, dict(qq=uid, nickname="", aliases=[], seq=0, at="")
        )
        name = row.get("user_nickname") or ""
        if name:
            if (row.get("at") or "") >= person["at"]:
                person["nickname"] = name
                person["at"] = row.get("at") or ""
            if name not in person["aliases"]:
                person["aliases"].append(name)
        person["seq"] = row["seq"]
    return list(people.values())


MERGE = (
    """ FOR $p IN $accounts {
    UPSERT type::record('qq_identity',$p.qq) SET qq=$p.qq,
      aliases=array::distinct(array::concat(aliases ?? [],$p.aliases)),
      nickname=IF $p.nickname!='' AND $p.at>=(seen_at ?? '') THEN $p.nickname ELSE nickname END,
      seen_at=IF $p.at>(seen_at ?? '') THEN $p.at ELSE seen_at END,
      seq=math::max([seq ?? 0,$p.seq]);
"""
    + NAME_LINKS
    + "}; "
)


def matched_name(text, stream):
    names = [
        stream.get("user_nickname") or "",
        stream.get("user_cardname") or "",
        *stream.get("aliases", []),
    ]
    hits = [
        prefix
        for n in names
        for i in range(2, len(n) + 1)
        if (prefix := n[:i]).casefold() in text.casefold()
    ]
    return max(hits, key=len, default="")


async def sync_peers(store, streams):
    peers = []
    for s in streams:
        if (
            not s.get("session_id")
            or not s.get("user_id")
            or s.get("group_id")
            or s.get("is_group_session")
        ):
            continue
        peers.append(
            {
                k: str(s.get(k) or "")
                for k in (
                    "session_id",
                    "user_id",
                    "account_id",
                    "user_nickname",
                    "user_cardname",
                )
            }
        )
    if peers:
        await store.db.query(
            "FOR $s IN $rows {UPSERT type::record('qq_private_peer',$s.session_id) CONTENT $s;};",
            {"rows": peers},
        )


async def private_streams(store, session):
    # The active account is a routing boundary; contacts and conversation proofs come from SurrealDB.
    return await store.rows(
        """LET $me=type::record('qq_private_peer',$scope);
        SELECT * OMIT id FROM qq_private_peer WHERE account_id=$me.account_id;""",
        scope=session,
    )


async def enrich(store, streams, *, graph_mask=None):
    ids = [str(s["user_id"]) for s in streams if s.get("user_id")]
    rows = await store.rows(
        "SELECT in.qq AS qq,in.nickname AS nickname,out.label AS label,account,role FROM qq_named WHERE in.qq IN $ids;",
        ids=ids,
    )
    aliases = {}
    for r in rows:
        if graph_mask:
            role = {"confirmed_alias": "长期别名", "remark": "好友备注"}.get(
                r.get("role"),
                "当前昵称" if r["label"] == r.get("nickname") else "曾用昵称",
            )
            if not graph_mask.name_link(r["qq"], r["label"], role):
                continue
        aliases.setdefault((r["qq"], r.get("account") or ""), []).append(r["label"])
    result = []
    for stream in streams:
        qq = str(stream.get("user_id"))
        account = str(stream.get("account_id") or "")
        names = aliases.get((qq, ""), []) + (
            aliases.get((qq, account), []) if account else []
        )
        result.append({**stream, "aliases": list(dict.fromkeys(names))})
    return result


async def display_names(plugin, account, ids):
    rows = await plugin.store.rows(
        "SELECT qq,nickname FROM qq_identity WHERE qq IN $ids;", ids=list(ids)
    )
    labels = {r["qq"]: r.get("nickname") for r in rows}
    cached = await plugin.store.rows(
        "SELECT qq,remark,nickname FROM qq_contact_display WHERE account=$account AND qq IN $ids;",
        account=account,
        ids=list(ids),
    )
    for r in cached:
        labels[r["qq"]] = r.get("remark") or r.get("nickname") or labels.get(r["qq"])
    try:
        friends = await asyncio.wait_for(
            plugin.ctx.api.call("adapter.snowluma.account.get_friend_list"), 2
        )
    except Exception as exc:
        plugin.ctx.logger.warning("QQ 显示名沿用记忆链缓存：%s", type(exc).__name__)
        return labels
    if not isinstance(friends, list):
        return labels
    contacts = {str(f.get("user_id")): f for f in friends if isinstance(f, dict)}
    records = []
    for uid in ids:
        f = contacts.get(uid)
        if f is None:
            continue
        remark = str(f.get("remark") or "")
        nickname = str(f.get("nickname") or "")
        labels[uid] = remark or nickname or labels.get(uid)
        records.append(dict(account=account, qq=uid, remark=remark, nickname=nickname))
    if records:
        await plugin.store.db.query(
            "BEGIN TRANSACTION; FOR $r IN $rows { UPSERT type::record('qq_contact_display',[$r.account,$r.qq]) CONTENT $r; "
            + DISPLAY_LINKS
            + " }; COMMIT TRANSACTION;",
            {"rows": records},
        )
    return labels


# Preserve verbatim excerpts, URLs and code; only replace known, standalone account numbers.
TEXT_REF = re.compile(
    r"```[\s\S]*?```|`[^`\n]*`|https?://[^\s]+|「[^」]*」|“[^”]*”|\[\[qq:([1-9]\d{4,19})\]\]|(?<![a-zA-Z0-9_./-])([1-9]\d{4,19})(?![a-zA-Z0-9_./-])"
)


def refs_in(text, literal_numbers):
    return {
        m[1] or m[2]
        for m in TEXT_REF.finditer(text)
        if m[1] or (m[2] and not literal_numbers)
    }


def render(text, labels, literal_numbers=False):
    def replace(m):
        if m[1]:
            return labels.get(m[1]) or "这位好友"
        if m[2] and not literal_numbers:
            return labels.get(m[2]) or m[0]
        return m[0]

    return TEXT_REF.sub(replace, text)


async def observe(store, message):
    if message.get("platform") != "qq":
        return
    info = message.get("message_info") or {}
    user = info.get("user_info") or {}
    uid = str(user.get("user_id") or "")
    name = user.get("user_nickname")
    if not ACCOUNT.fullmatch(uid) or uid == str(message.get("account_id")) or not name:
        return
    stamp = datetime.fromtimestamp(float(message["timestamp"])).isoformat(
        " ", timespec="microseconds"
    )
    await store.db.query(
        MERGE,
        {"accounts": [dict(qq=uid, nickname=name, aliases=[name], seq=0, at=stamp)]},
    )
