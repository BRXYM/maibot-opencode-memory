"""Resolve the owner's explicit naming conventions against original messages and QQ nodes."""

from collections import defaultdict
import re
import unicodedata
import msgpack

from . import qq_identity
from .memory import key
from .person_identity import account_node


def normalized(text):
    return unicodedata.normalize("NFKC", text).strip().casefold()


# Old reviews have no structured alias field. Only back-read explicit naming directives.
DECLARATION = re.compile(
    r"(?:以后|今后|下次)(?:我|我们)?(?:说到|提到|说|提|叫|喊)\s*[「“\"]?"
    r"([^，,。；;！？?「」“”\"\s]{1,32}?)[」”\"]?\s*[，,]?\s*(?:默认(?:就)?|就)(?:指|是|当|代表)"
)


TEMPORARY = re.compile(
    r"临时|暂时|这次先|这次就叫|这次叫|这次称|仅限这次|仅限本次|本次叫|这轮叫|今天先叫|今天叫"
)
DURABLE = re.compile(r"以后|今后|往后|一直|长期|平时|通常|一般都|默认|外号|绰号|常叫")


async def lookup(store, scope, owner, text, before):
    rows = await store.rows(
        """SELECT mid,seq,at,quote,summary,refs,recipient_alias,alias_lifetime FROM grounded_review
        WHERE scope=$scope AND at<$before AND (recipient_alias!=NONE OR string::contains(summary,'[[qq:'))
        ORDER BY seq DESC;""",
        scope=scope,
        before=before,
    )
    found = defaultdict(dict)
    for row in rows:
        quote = row.get("quote") or ""
        alias = row.get("recipient_alias") or ""
        if not alias:
            match = DECLARATION.search(quote)
            if not match:
                continue
            alias = match[1]
        if (
            not isinstance(alias, str)
            or not alias.strip()
            or len(alias) > 40
            or alias not in quote
        ):
            continue
        name = normalized(alias)
        if (text is not None and name not in normalized(text)) or re.search(
            r"[?？]|别再|不要再|不再", quote
        ):
            continue
        if (
            row.get("alias_lifetime") == "temporary"
            or TEMPORARY.search(quote)
            or not (row.get("alias_lifetime") == "durable" or DURABLE.search(quote))
        ):
            continue
        explicit = set(re.findall(r"(?<!\d)[1-9]\d{4,19}(?!\d)", quote))
        mentioned = set(qq_identity.TOKEN.findall(row.get("summary") or ""))
        if explicit and (len(explicit) != 1 or mentioned - explicit):
            continue
        ids = explicit or {
            uid
            for uid in mentioned
            if account_node("qq", uid) in (row.get("refs") or [])
        }
        if owner in ids:
            continue
        if len(ids) != 1:
            continue
        (uid,) = ids
        original = await store.rows(
            """SELECT body,raw FROM type::record('utterance',$k)
            WHERE scope=$scope AND who='user' AND user_id=$owner AND is_notify=false;""",
            k=key(scope, row["mid"], row["seq"]),
            scope=scope,
            owner=owner,
        )
        if not original:
            continue
        try:
            parts = msgpack.unpackb(original[0]["raw"], raw=False, strict_map_key=False)
        except (ValueError, TypeError, KeyError):
            continue
        if not isinstance(parts, list) or not any(
            isinstance(p, dict)
            and p.get("type") == "text"
            and isinstance(p.get("data"), str)
            and quote in p["data"]
            for p in parts
        ):
            continue
        found[name].setdefault(
            uid,
            dict(
                alias=alias,
                qq=uid,
                declaration_mid=row["mid"],
                quote=quote,
                at=row.get("at"),
                seq=row["seq"],
            ),
        )
    return [
        next(iter(by_uid.values())) for by_uid in found.values() if len(by_uid) == 1
    ]


async def reconcile(store, owner, *, scope=None):
    """Project verified durable conventions onto the existing account's name network."""
    if not owner:
        return 0
    peers = await store.rows(
        """SELECT session_id,account_id FROM qq_private_peer
        WHERE user_id=$owner AND ($scope=NONE OR session_id=$scope);""",
        owner=owner,
        scope=scope,
    )
    changed = 0
    for peer in peers:
        session, account = peer["session_id"], peer["account_id"]
        if not account:
            continue
        matches = await lookup(store, session, owner, None, "9999")
        known = (
            set(
                await store.rows(
                    "SELECT VALUE qq FROM qq_identity WHERE qq IN $candidates;",
                    candidates=[r["qq"] for r in matches],
                )
            )
            if matches
            else set()
        )
        desired = {
            key(account, session, normalized(r["alias"]), r["qq"]): r
            for r in matches
            if r["qq"] in known
        }
        old = await store.rows(
            """SELECT binding,declaration_mid FROM qq_named WHERE role='confirmed_alias'
            AND account=$account AND scope=$scope;""",
            account=account,
            scope=session,
        )
        indexed = {r["binding"]: r["declaration_mid"] for r in old}
        removed = sorted(indexed.keys() - desired.keys())
        writes = [
            dict(binding=k, **r)
            for k, r in desired.items()
            if indexed.get(k) != r["declaration_mid"]
        ]
        if not removed and not writes:
            continue
        await store.db.query(
            """BEGIN TRANSACTION;
            FOR $k IN $removed { DELETE type::record('qq_named',['confirmed_alias',$k]); };
            FOR $r IN $writes {
                LET $user=type::record('qq_identity',$r.qq);
                IF record::exists($user) {
                    LET $word=type::record('qq_name',$r.alias);
                    UPSERT $word SET label=$r.alias;
                    LET $edge=type::record('qq_named',['confirmed_alias',$r.binding]);
                    DELETE $edge;
                    RELATE $user->qq_named->$word SET id=$edge,role='confirmed_alias',binding=$r.binding,
                        account=$account,scope=$scope,confirmed_by=$owner,declaration_mid=$r.declaration_mid,
                        seq=$r.seq,at=$r.at,quote=$r.quote;
                };
            }; COMMIT TRANSACTION;""",
            dict(
                removed=removed,
                writes=writes,
                account=account,
                scope=session,
                owner=owner,
            ),
        )
        changed += len(writes) + len(removed)
    if changed:
        store.activity.changed()
    return changed
