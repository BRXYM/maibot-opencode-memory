"""Apply a planner-selected boundary to legacy hook payloads."""

import re
from datetime import datetime


def scoped_planner_items(items, focus):
    boundary = (focus or {}).get("boundary")
    if not boundary:
        return items
    marker = 'msg_id="' + boundary["id"] + '"'
    stamp = datetime.fromtimestamp(boundary["at"]).strftime("%H:%M:%S")
    index = None
    for i, item in enumerate(items):
        for part in item.get("parts", []):
            text = part.get("text", "")
            header, _, body = text.partition("\n")
            if header.startswith("<message ") and (
                marker in header
                or (
                    boundary["id"].startswith("qq-notice-")
                    and f'time="{stamp}"' in header
                    and body.startswith(boundary["text"])
                )
            ):
                index = i
    if index is None:
        return items
    return [
        item
        for i, item in enumerate(items)
        if item["item_type"] == "SystemMessageItem"
        or (
            i >= index
            and not any(
                p.get("text", "").startswith(
                    ("【启发式记忆-内部参考】", "【人物画像-内部参考】", "[上下文恢复]")
                )
                for p in item.get("parts", [])
            )
        )
    ]


def scoped_reply_items(items, focus):
    boundary = (focus or {}).get("reply_boundary") or (focus or {}).get("boundary")
    if not boundary:
        return items
    if focus.get("poke"):
        # Notices are omitted from the host's flattened reply history. Build this turn from the event itself.
        systems = [i for i in items if i["item_type"] == "SystemMessageItem"]
        user = next(
            (i for i in reversed(items) if i["item_type"] == "UserMessageItem"), None
        )
        if user:
            return [
                *systems,
                {
                    **user,
                    "parts": [
                        {
                            "type": "text",
                            "text": "当前是一条独立的 QQ 私聊互动："
                            + boundary["text"]
                            + "。按自己的口吻自然接一下。",
                        }
                    ],
                },
            ]
        return items
    # In the flattened reply prompt, images are interleaved with the transcript. Remove them with their old rows.
    stamp = datetime.fromtimestamp(boundary["at"]).strftime("[%H:%M:%S]")
    result = []
    for item in items:
        parts = item.get("parts", [])
        if item["item_type"] != "UserMessageItem":
            result.append(item)
            continue
        banner = next(
            (
                (i, m.end())
                for i, p in enumerate(parts)
                if (
                    m := re.search(
                        r"这是你们之前聊的内容[:：][^\n]*\n(?:当前时间[:：][^\n]*\n)?",
                        p.get("text", ""),
                    )
                )
            ),
            None,
        )
        anchor = next(
            (
                (i, m.start())
                for i, p in enumerate(parts)
                for m in re.finditer(
                    r"^" + re.escape(stamp) + r"[^\n]*", p.get("text", ""), re.M
                )
                if boundary["text"][:24] in m.group()
            ),
            None,
        )
        if banner and anchor and banner < anchor:
            a, end = banner
            b, start = anchor
            result.append(
                {
                    **item,
                    "parts": [
                        *parts[:a],
                        {**parts[a], "text": parts[a]["text"][:end]},
                        {**parts[b], "text": parts[b]["text"][start:]},
                        *parts[b + 1 :],
                    ],
                }
            )
        else:
            result.append(item)
    return result
