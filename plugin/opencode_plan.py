"""Validated evidence handoff for interchangeable, read-only memory planners."""

import asyncio
from datetime import datetime
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
from contextlib import AsyncExitStack, nullcontext
from uuid import uuid4
import tomllib
from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.exceptions import Unresolvable

from . import (
    audio_library,
    chain_recall,
    edited_recall,
    grounded_turn,
    qq_identity,
    source_locations,
)
from .graph_activity import publish_lookup


ENGINES = {"opencode": "OpenCode", "dsh": "DeepSeek Harness"}
MAX_CALLS = 14
MAX_RESULT_CHARS = 6000


class PlanningFailure(RuntimeError):
    """An incomplete planning run with its observable progress preserved."""

    def __init__(self, handoff):
        super().__init__(handoff["说明"])
        self.handoff = handoff


def material(value):
    """Decode our own evidence envelope once, preserving quoted prose unchanged."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


async def append_trace(path, event, **fields):
    if path is None:
        return
    record = {
        "at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "event": event,
        **fields,
    }

    def write():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf8") as stream:
            stream.write(as_text(record) + "\n")

    await asyncio.to_thread(write)


# Keys are route labels; values only expose already registered host tools. The host enforces permissions.
ACTION_TOOLS = {
    "sing": ["generate_feiyu_song"],
    "voice": ["send_feiyu_voice"],
    "play_audio": ["send_qq_audio"],
    "image": ["generate_qq_image"],
    "sticker": ["send_qq_sticker"],
    "pixiv": ["find_pixiv_images"],
    "forward": [
        "send_quoted_qq_message",
        "forward_quoted_qq_voice",
        "choose_qq_recipient",
    ],
    "contact": ["proactive_qq_contacts", "proactive_qq_message", "choose_qq_recipient"],
    "discover": ["tool_search"],
}


ROUTING_FIELDS = frozenset(
    {
        "session",
        "scope",
        "stream_id",
        "session_id",
        "chat_id",
        "group_id",
        "user_id",
        "account_id",
        "platform",
        "route",
        "target_id",
        "target_qq",
        "tool_call_id",
        "context",
        "requested_by",
    }
)


def protected_field(value):
    if isinstance(value, list):
        return any(protected_field(item) for item in value)
    if isinstance(value, dict):
        return any(
            k in ROUTING_FIELDS or k.startswith("_") or protected_field(v)
            for k, v in value.items()
        )
    return False


def parse_action(args, catalog):
    name = args.get("action_name")
    if not isinstance(name, str) or name not in catalog:
        raise ValueError("请选择本轮可执行工具列表中的 action_name")
    raw = args.get("action_args_json", "{}")
    if not isinstance(raw, str) or len(raw) > 16000:
        raise ValueError("工具参数须为 JSON 对象字符串")
    try:
        values = json.loads(raw)
    except ValueError:
        raise ValueError("工具参数 JSON 无法解析") from None
    schema = catalog[name]["parameters_schema"]
    if (
        not isinstance(values, dict)
        or protected_field(values)
    ):
        raise ValueError("仅可使用工具明确列出的业务参数，不能设置身份或路由")
    try:
        problem = next(
            Draft202012Validator(schema, registry=Registry()).iter_errors(values), None
        )
    except Unresolvable:
        raise ValueError("工具参数模式的引用不可用") from None
    if problem is not None:
        raise ValueError(
            f"参数未通过 {problem.validator} 校验，位置 {list(problem.path)}"
        )
    return {"name": name, "args": values}


def connection(root):
    config = tomllib.loads((root / "config/model_config.toml").read_text("utf-8-sig"))
    catalog = tomllib.loads((root / "host/model_catalog.toml").read_text("utf-8-sig"))
    names = config["model_task_config"]["fast_model"]["model_list"]
    model = next(
        (m for m in catalog["models"] if names and m["name"] == names[0]), None
    )
    provider = next(
        (
            p
            for p in catalog["api_providers"]
            if model and p["name"] == model["api_provider"]
        ),
        None,
    )
    if not provider or provider["client_type"] != "openai_responses":
        raise ValueError("当前规划模型未配置 Responses 协议")
    return dict(
        model=model["model_identifier"],
        base=provider["base_url"],
        key=provider["api_key"],
    )


def bounded(text, limit=MAX_RESULT_CHARS):
    if len(text) <= limit:
        return text
    return text[:limit] + "…（当前页已截断，可缩小查询范围或打开指定出处）"


def as_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def source_perspective(item, peer):
    uid = item.get("发言者QQ")
    if item.get("归档身份") == "bot":
        role, subject = "麦麦自己", "我"
    elif item.get("归档身份") == "user" and uid == qq_identity.ref(peer):
        role, subject = "正在接收本轮回复的对方", "你"
    elif item.get("归档身份") == "user" and uid and qq_identity.TOKEN.fullmatch(uid):
        role, subject = "另一位QQ私聊对象 " + uid, uid
    else:
        role, subject = "历史私聊中的用户，账号未核实", "当时一位用户"
    verb = {
        "题面": "问过",
        "最初问法": "问过",
        "答案": "答过",
        "纠正答案": "纠正过",
        "解释": "解释过",
        "补充": "补充过",
    }.get(item.get("来源关系"), "说过")
    if item.get("消息类型") == "合并转发":
        verb = "转发过"
    body = item["原话"]
    excerpt = item.get("依据摘录")
    if not excerpt or excerpt not in body:
        excerpt = body
    return {
        "称呼": subject,
        "归档动作": verb,
        "发言者相对于当前回复": role,
        "可直接转述": subject
        + verb
        + "「"
        + excerpt[:70]
        + ("…" if len(excerpt) > 70 else "")
        + "」",
    }


def current_song_jobs(root, session, observations):
    """Read only the jobs submitted in this session, independently of historical search windows."""
    rows = []
    for obs in observations:
        if obs.get("tool") != "generate_feiyu_song":
            continue
        key = (obs.get("receipt") or {}).get("job_id", "")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key):
            continue
        folder = root / key
        try:
            request = json.loads((folder / "request.json").read_text(encoding="utf-8-sig"))
            if (request.get("requested_by") or request.get("route") or {}).get("session_id") != session:
                continue
            report = json.loads((folder / "result.json").read_text(encoding="utf-8-sig"))
            rows.append({"job_id": key, "song": request.get("song"), "status": report.get("status"),
                         "stage": report.get("stage"), "error": str(report.get("error") or "")[:300]})
        except (OSError, ValueError):
            rows.append({"job_id": key, "status": "unknown"})
    return rows


async def plan(
    plugin,
    session,
    peer,
    batch,
    packet,
    frame,
    *,
    engine="opencode",
    direct_entry=False,
):
    label = ENGINES[engine]
    worker = Path(__file__).parent / (engine + "-planner") / "worker.mjs"
    if not worker.is_file():
        raise ValueError(label + " 工作进程未安装")
    if (
        frame["session"] != session
        or frame["peer"] != peer
        or frame["mid"] != batch[-1]["id"]
    ):
        raise ValueError("只读规划请求不属于当前消息")
    return await _run(plugin, session, peer, batch, packet, frame, engine, label, worker, None, direct_entry)


async def _run(
    plugin,
    session,
    peer,
    batch,
    packet,
    frame,
    engine,
    label,
    worker,
    runtime_dir,
    direct_entry,
):
    settings = await asyncio.to_thread(connection, plugin.source.parent.parent)
    proc = await asyncio.create_subprocess_exec(
        shutil.which("node") or "node",
        str(worker),
        env={**os.environ, "MAI_DSH_RUN_DIR": runtime_dir} if runtime_dir else None,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=262144,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    text = " ".join(m["text"] for m in batch)
    store = plugin.store
    folder = getattr(store, "folder", None)
    trace = (
        (
            Path(folder)
            / "planner-traces"
            / source_locations.key(session)[:16]
            / (
                source_locations.key(batch[-1].get("id", ""))[:16]
                + "-"
                + uuid4().hex
                + ".jsonl"
            )
        )
        if folder
        else None
    )
    if trace:
        frame["planner_trace"] = str(trace)
    issued = {}
    selectable = set()
    evidence_nodes = {}
    evidence_windows = {}
    matching_requests = {}
    actions = []
    lookups = []
    lookup_nodes = []
    streams = None
    selected = []
    decision = None
    originals = set()
    relation_records = {}
    basis = ""
    subjects = []
    detail = "quotes"
    previous_exchange = packet.get("previous_turn") or {}
    allowed_scopes = None
    routes = []
    completed_reads = 0
    action_calls = []
    observations = packet.get("observations", [])
    attempted = {
        o["tool"]
        for o in observations
        if isinstance(o, dict) and isinstance(o.get("tool"), str)
    }
    observation_input = []
    for i, observation in enumerate(observations[-8:], 1):
        rid = "R" + str(i)
        issued[rid] = bounded(as_text(observation))
        selectable.add(rid)
        observation_input.append({"编号": rid, "执行回执": observation})
    live_jobs = await asyncio.to_thread(current_song_jobs, plugin.jobs, session, observations) if observations and hasattr(plugin, "jobs") else []
    if live_jobs:
        observation_input.append({"本轮任务最新状态": live_jobs})
    catalog = {
        i["name"]: i
        for i in packet.get("action_catalog", [])
        if isinstance(i, dict)
        and isinstance(i.get("name"), str)
        and i["name"] not in attempted
        and isinstance(i.get("parameters_schema"), dict)
        and not ROUTING_FIELDS.intersection(i["parameters_schema"].get("required", []))
    }
    topic = ""
    continuing = False
    style = ""
    songs = []
    purpose = ""
    attempted_purpose = ""
    last_rejection = ""
    worker_end = {}
    worker_error = ""

    async def write(data):
        if "question" in data:
            await append_trace(
                trace,
                "input",
                engine=label,
                model=settings.get("model"),
                session=session,
                message_id=batch[-1].get("id"),
                question=data["question"],
            )
        else:
            await append_trace(trace, "tool_result", **data)
        proc.stdin.write((as_text(data) + "\n").encode())
        await proc.stdin.drain()

    async def failed(code, explanation):
        progress = {
            "规划器": label,
            "状态": "unavailable",
            "原因": code,
            "说明": explanation,
            "步骤": list(actions),
            "读取明细": list(lookups),
            "实际读取数": completed_reads,
            "已查证资料": [],
            "采用节点": [],
            "已读取资料": [
                {"编号": i, "内容": material(issued[i]), "待确认是否回答本轮问题": True}
                for i in sorted(selectable)
                if not i.startswith("R")
                and not (
                    "." not in i and any(s.startswith(i + ".") for s in selectable)
                )
            ],
            "最后校验结果": last_rejection,
            "待核对的答复目的": attempted_purpose,
            "工作进程结束": worker_end,
            "工具调用": [],
            "工具组": [],
        }
        if trace:
            progress["审计记录"] = str(trace)
        frame["planner_failure"] = progress
        await append_trace(trace, "incomplete", handoff=progress)
        return progress

    def add_nodes(nodes):
        lookup_nodes.extend(nodes)
        packet["nodes"] = list(dict.fromkeys([*packet["nodes"], *nodes]))[:96]
        frame["nodes"] = packet["nodes"]

    def remember_window(evidence_id, nodes, ref):
        address = frame["source_refs"].get(ref)
        if address:
            windows = evidence_windows.setdefault(evidence_id, {})
            for node in nodes:
                windows.setdefault(
                    node, [address["start"], min(address["end"], frame["before"])]
                )

    def subject_evidence(items):
        checked = []
        for item in items:
            ids = list(dict.fromkeys(item["ids"]))
            ordered = sorted(
                dict.fromkeys(ids), key=lambda i: json.loads(issued[i])["时间"]
            )
            seen = set()
            proofs = []
            for idx in ordered:
                proof = json.loads(issued[idx])
                key = (
                    proof.get("来源节点"),
                    proof["称呼"],
                    proof.get("来源关系"),
                    proof["原话"],
                )
                if key in seen:
                    continue
                seen.add(key)
                proofs.append(proof)
            checked.append({"对象": item["name"].strip(), "原话依据": proofs})
        return checked

    def number_records(name, result, evidence_id):
        """Expose separately citable rows even when one search returns several subjects."""
        if not result:
            return ""
        payload = json.loads(result)
        places, content = [], []
        if name == "lookup_audio":
            rows = payload["音频知识库"]
        elif name == "lookup_song_jobs":
            rows = payload["任务回执"]
        else:
            for section in payload:
                if isinstance(section, dict) and "可打开的节点" in section:
                    places.extend(section["可打开的节点"])
                else:
                    content.append(section)
            rows = [
                row
                for row in places
                if row.get("记录") and row.get("节点") in lookup_nodes
            ]
        if not rows:
            links = []
            for place in places:
                if len(as_text([*links, place])) > MAX_RESULT_CHARS // 2:
                    break
                links.append(place)
            visible = (
                bounded(as_text(content), MAX_RESULT_CHARS - len(as_text(links)) - 100)
                if content
                else ""
            )
            only_fact_links = bool(places) and all(
                row["节点"].startswith(("fact:", "question:")) for row in places
            )
            if lookup_nodes and visible and not only_fact_links:
                issued[evidence_id] = visible
                selectable.add(evidence_id)
                for link in links:
                    remember_window(evidence_id, [link["节点"]], link["原文位置"])
            return as_text({"可打开的节点": links, "查询结果": material(visible)})

        visible_rows = []
        for row in rows:
            sub_id = evidence_id + "." + str(len(visible_rows) + 1)
            entry = {"编号": sub_id, **row}
            if len(as_text([*visible_rows, entry])) > MAX_RESULT_CHARS - 150:
                continue
            if name == "lookup_audio":
                nodes = [
                    "audio:" + row["recording"],
                    "file:" + row["file_key"],
                    "sing_job:" + row["job"],
                ]
            elif name == "lookup_song_jobs":
                nodes = ["sing_job:" + str(row["key"])]
            else:
                nodes = [row["节点"]]
                if row.get("原文位置") and "我的主观印象" in row.get("记录", {}):
                    location = frame["source_refs"].get(row["原文位置"], {})
                    nodes.extend(
                        "utterance:" + uid for uid in location.get("members", {})
                    )
            issued[sub_id] = as_text(edited_recall.handoff_row(row))
            evidence_nodes[sub_id] = nodes
            if row.get("节点", "").startswith("user:") and row.get("记录", {}).get(
                "关系"
            ):
                relation_records[sub_id] = {
                    row["节点"]: {k: row["记录"][k] for k in ("主体", "关系", "客体")}
                }
            if row.get("原文位置"):
                remember_window(sub_id, nodes, row["原文位置"])
            selectable.add(sub_id)
            visible_rows.append(entry)
        if len(rows) == len(visible_rows) == 1:
            only_id = visible_rows[0]["编号"]
            issued[evidence_id] = issued[only_id]
            evidence_nodes[evidence_id] = evidence_nodes[only_id]
            evidence_windows[evidence_id] = evidence_windows.get(only_id, {})
            selectable.add(evidence_id)
            if only_id in relation_records:
                relation_records[evidence_id] = relation_records[only_id]
        page = {"命中记录": visible_rows}
        all_relations = all(row["编号"] in relation_records for row in visible_rows)
        all_impressions = all(
            "我的主观印象" in row.get("记录", {}) for row in visible_rows
        )
        if len(rows) == len(visible_rows) > 1 and (all_relations or all_impressions):
            issued[evidence_id] = as_text([row["记录"] for row in visible_rows])
            evidence_nodes[evidence_id] = list(
                dict.fromkeys(
                    node for row in visible_rows for node in evidence_nodes[row["编号"]]
                )
            )
            evidence_windows[evidence_id] = {
                node: window
                for row in visible_rows
                for node, window in evidence_windows[row["编号"]].items()
            }
            selectable.add(evidence_id)
            if all_relations:
                relation_records[evidence_id] = {
                    node: record
                    for row in visible_rows
                    for node, record in relation_records[row["编号"]].items()
                }
                page["完整的本次关系查询结果编号"] = evidence_id
            else:
                page["本次全部主观印象的记录编号"] = evidence_id
        if len(rows) != len(visible_rows):
            page["省略记录数"] = len(rows) - len(visible_rows)
        links = []
        for place in places:
            if place.get("记录"):
                continue
            if (
                len(as_text({**page, "可继续打开的节点": [*links, place]}))
                > MAX_RESULT_CHARS - 150
            ):
                break
            links.append(place)
        if links:
            page["可继续打开的节点"] = links
        budget = MAX_RESULT_CHARS - len(as_text(page)) - 100
        if budget > 100 and content:
            page["其他查询线索"] = material(bounded(as_text(content), budget))
        return as_text(page)

    async def read_originals(args, evidence_id):
        nonlocal completed_reads, allowed_scopes
        ref = args.get("ref")
        also = args.get("also", [])
        if not isinstance(ref, str) or not ref.strip():
            return as_text(
                {
                    "状态": "参数无效",
                    "字段": "ref",
                    "说明": "open_original 缺少已签发的 src: 原文位置，本次未访问数据库。",
                }
            )
        if not isinstance(also, list) or len(also) > 7:
            return as_text(
                {
                    "状态": "参数无效",
                    "字段": "also",
                    "说明": "附加原文位置应为最多七项的数组，本次未访问数据库。",
                }
            )
        if not all(isinstance(item, str) for item in also):
            return as_text(
                {
                    "状态": "参数无效",
                    "字段": "also",
                    "说明": "每个附加原文位置必须是字符串，本次未访问数据库。",
                }
            )
        refs = list(dict.fromkeys([ref, *also]))
        keyword = str(args.get("keyword") or "").strip()[:100]
        pages = []
        proofs = []
        for source_ref in refs:
            address = (
                frame["source_refs"].get(source_ref)
                if source_ref.startswith("src:")
                else None
            )
            if address and address["scope"] != session and allowed_scopes is None:
                allowed_scopes = (
                    await grounded_turn.source_scopes(plugin, session, peer)
                    if plugin.owner_id and str(peer) == str(plugin.owner_id)
                    else {}
                )
            if not address or (
                address["scope"] != session and address["scope"] not in allowed_scopes
            ):
                pages.append({"打开位置": source_ref, "状态": "未命中或无访问权限"})
                continue
            address = {**address, "end": min(address["end"], frame["before"])}
            if keyword and keyword != address.get("keyword"):
                address.update(keyword=keyword, after=0)
            if frame.get("graph_epoch"):
                page, nodes = await source_locations.open_source(
                    store, frame["source_refs"], address, archive_only=True
                )
            else:
                page, nodes = await source_locations.open_source(
                    store, frame["source_refs"], address
                )
            add_nodes(nodes)
            completed_reads += 1
            # The reader issues a separate signed leaf for each confirmed utterance.
            context = {k: page[k] for k in ("会话", "来源节点", "标题") if k in page}
            entries = []
            omitted = []
            page_limit = max(1400, MAX_RESULT_CHARS // len(refs))
            for item in page.get("消息", []):
                leaf = frame["source_refs"].get(item.get("原文位置"))
                if not (
                    leaf
                    and leaf.get("scope") == address["scope"]
                    and item.get("原话")
                    and item.get("发言者")
                    and item.get("时间")
                ):
                    continue
                sub_id = evidence_id + "." + str(len(proofs) + 1)
                perspective = source_perspective(item, peer)
                proof = {
                    **context,
                    "会话类型": "QQ私聊",
                    **perspective,
                    **{
                        k: item[k]
                        for k in (
                            "发言者",
                            "发言者QQ",
                            "时间",
                            "原话",
                            "原文位置",
                            "来源关系",
                            "消息类型",
                        )
                        if k in item
                    },
                }
                entry = {
                    "编号": sub_id,
                    **{k: v for k, v in item.items() if k != "依据摘录"},
                    **perspective,
                }
                if len(as_text([*entries, entry])) > page_limit and entries:
                    omitted.append(item["原文位置"])
                    continue
                issued[sub_id] = as_text(proof)
                selectable.add(sub_id)
                originals.add(sub_id)
                evidence_nodes[sub_id] = [
                    n
                    for n in nodes
                    if n == context.get("来源节点")
                    or n.startswith(("fact:", "question:"))
                    or n == "utterance:" + str(leaf.get("ident", ""))
                ]
                proofs.append(proof)
                entries.append(entry)
                remember_window(sub_id, evidence_nodes[sub_id], source_ref)
                remember_window(evidence_id, evidence_nodes[sub_id], source_ref)
                evidence_nodes.setdefault(evidence_id, []).extend(
                    evidence_nodes[sub_id]
                )
            pages.append(
                {**page, "会话类型": "QQ私聊", "打开位置": source_ref, "消息": entries}
            )
            if omitted:
                pages[-1]["本页未展示的原文位置"] = omitted
        if not proofs:
            return ""
        selectable.add(evidence_id)
        originals.add(evidence_id)
        issued[evidence_id] = as_text(proofs)
        # Keep each source address and quote intact across batched reads.
        return as_text(pages)

    async def read(name, args):
        nonlocal streams, completed_reads
        if name == "read_graph_node":
            ref, offset, text_offset = (
                args.get("ref"),
                args.get("offset", 0),
                args.get("text_offset", 0),
            )
            if (
                not isinstance(ref, str)
                or not ref.startswith("graph:")
                or any(type(i) is not int or i < 0 for i in (offset, text_offset))
            ):
                return ""
            if not frame.get("graph_epoch"):
                return ""
            places, nodes = await edited_recall.graph_rows(
                plugin,
                session,
                peer,
                frame,
                ref=ref,
                offset=offset,
                text_offset=text_offset,
            )
            add_nodes(nodes)
            completed_reads += 1
            return as_text([{"可打开的节点": places}])
        if name == "lookup_audio":
            if not direct_entry and packet["intent"] not in ("status", "audio_library"):
                return ""
            files = await audio_library.lookup(
                store, session, str(args.get("song", ""))[:180]
            )
            if frame.get("graph_epoch"):
                files = (await edited_recall.mask(store, frame["graph_epoch"])).audio(
                    files
                )
            add_nodes(
                [
                    node
                    for r in files
                    for node in (
                        "audio:" + r["recording"],
                        "file:" + r["file_key"],
                        "sing_job:" + r["job"],
                    )
                ]
            )
            completed_reads += 1
            paths = list(
                dict.fromkeys(
                    [
                        *packet.get("verified_audio_paths", []),
                        *[
                            r["path"]
                            for r in files
                            if r.get("present")
                            and r.get("integrity") == "verified"
                            and isinstance(r.get("path"), str)
                        ],
                    ]
                )
            )
            packet["verified_audio_paths"] = paths
            frame["verified_audio_paths"] = paths
            return as_text({"音频知识库": files}) if files else ""
        if name == "lookup_song_jobs" and direct_entry:
            title = str(args.get("song") or "").strip()[:160]
            start, end = chain_recall.window(
                str(args.get("period") or text), frame["when"]
            )
            rows = await store.rows(
                """SELECT key,song,status,stage,delivery,mid,created FROM sing_job
                WHERE scope=$scope AND parent='' AND created>=$since AND created<=$until
                AND ($title='' OR string::contains(string::lowercase(song),$title)) ORDER BY created DESC LIMIT 12;""",
                scope=session,
                title=title.casefold(),
                since=datetime.fromisoformat(start).timestamp() if start else 0,
                until=min(frame["when"], datetime.fromisoformat(end).timestamp()),
            )
            add_nodes(["sing_job:" + str(r["key"]) for r in rows])
            completed_reads += 1
            if live_jobs:
                live_jobs[:] = await asyncio.to_thread(current_song_jobs, plugin.jobs, session, observations)
                return as_text({"任务回执": [{**job, "key": job["job_id"], "来源": "本轮实时任务"} for job in live_jobs] + [r for r in rows if r["key"] not in {j["job_id"] for j in live_jobs}]})
            return as_text({"任务回执": rows}) if rows else ""
        query = args.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > 220:
            return as_text(
                {
                    "状态": "参数无效",
                    "字段": "query",
                    "说明": "search_memory 须提供 1 到 220 字的 query；本次未访问数据库。",
                }
            )
        query = query.strip()
        node_type = args.get("node_type")
        if node_type not in (None, "user", "text", "impression", "jargon", "graph"):
            return ""
        entity = args.get("entity")
        if entity is not None and (
            not isinstance(entity, str) or not entity.strip() or len(entity) > 100
        ):
            return ""
        if direct_entry or chain_recall.searches_accounts(query, node_type):
            result, nodes = await grounded_turn.lookup_evidence(
                plugin, session, peer, batch, frame, query, node_type, entity
            )
            add_nodes(nodes)
            completed_reads += 1
            return result
        if packet["intent"] in ("status", "audio_library") and not issued:
            fields = ("任务账本", "音频知识库")
            records = [
                e
                for e in packet["evidence"]
                if isinstance(e, dict) and any(e.get(k) for k in fields)
            ]
            if records:
                return as_text(records)
        if streams is None:
            streams = await qq_identity.enrich(
                store, await qq_identity.private_streams(store, session)
            )
        trace = {}
        result = await chain_recall.search(
            store,
            streams,
            session,
            plugin.owner_id,
            text,
            query,
            frame["when"],
            trace=trace,
            explicit=True,
            announce=False,
        )
        frame["source_refs"].update(trace["source_refs"])
        add_nodes(trace["node_ids"])
        return result

    try:
        await write(
            {
                **settings,
                "directEntry": direct_entry,
                "question": {
                    "当轮已签发原文位置": [
                        {"位置": ref, "账号": a["name"], "时段": [a["start"], a["end"]]}
                        for ref, a in frame["source_refs"].items()
                        if ref.startswith("src:")
                    ][:8],
                    "已确认称呼": frame.get("source_bindings", {}),
                    "本次来信明确提到的账号": packet.get("mentioned_accounts", []),
                    "来信": text,
                    **(
                        {"记忆图版本": frame["graph_epoch"]}
                        if frame.get("graph_epoch")
                        else {}
                    ),
                    **(
                        {"本会话已查证的收件人称呼约定": packet["confirmed_recipients"]}
                        if packet.get("confirmed_recipients")
                        else {}
                    ),
                    **(
                        {
                            "本条来信匹配已送达的好友候选名单": packet[
                                "active_recipient_choice"
                            ]
                        }
                        if packet.get("active_recipient_choice")
                        else {}
                    ),
                    **(
                        {"本句命中的会话黑话": packet["jargon_terms"]}
                        if packet.get("jargon_terms")
                        else {}
                    ),
                    **(
                        {
                            "上一轮已送达的问答及记忆入口": previous_exchange,
                            "对话": packet.get("dialogue", [])[-6:],
                            **(
                                {
                                    "来信引用位置": frame.get("quoted_refs", []),
                                    "可选对象印象": packet.get(
                                        "impression_candidates", []
                                    ),
                                }
                                if engine == "opencode"
                                else {}
                            ),
                            "可用动作": ACTION_TOOLS,
                            "可执行工具": list(catalog.values()),
                            "本轮实际工具观测": observation_input,
                            "可选语气场景": packet.get("style_scenes", []),
                        }
                        if direct_entry
                        else {"意图": packet["intent"], "关键词": packet["keywords"]}
                    ),
                },
            }
        )
        requests = 0
        while requests < MAX_CALLS:
            raw = await proc.stdout.readline()
            if not raw:
                break
            msg = json.loads(raw)
            if isinstance(msg.get("audit"), dict):
                if engine == "opencode" and direct_entry and msg["audit"].get("event") == "context_selected":
                    choice = msg["audit"]
                    frame["selected_dialogue"] = choice["dialogue"]
                    frame["selected_impressions"] = choice["labels"]
                    if not choice["previous_sources"]:
                        frame["previous_windows"] = {}
                    await append_trace(trace, "context_selected", dialogue=choice["dialogue"],
                                       impressions=choice["labels"], previous_sources=choice["previous_sources"])
                    continue
                allowed = {
                    k: msg["audit"][k]
                    for k in ("event", "system", "tools", "step", "phase", "names")
                    if k in msg["audit"]
                }
                await append_trace(trace, "runtime", data=allowed)
                continue
            await append_trace(trace, "worker_output", data=msg)
            if msg.get("error"):
                worker_error = str(msg["error"])[:100]
                raise RuntimeError(label + " " + str(msg["error"])[:100])
            if msg.get("done"):
                worker_end = {
                    k: msg[k] for k in ("done", "steps", "submitted") if k in msg
                }
                break
            requests += 1
            name, args = msg["name"], msg["args"]
            if (
                "graph_epoch" in frame
                and await edited_recall.version(store) != frame["graph_epoch"]
            ):
                # Discard cached pages, evidence IDs and proposed actions from this snapshot.
                selectable.clear()
                handoff = await failed(
                    "graph_changed",
                    "记忆图已在本轮查询期间被编辑，旧查询结果已失效，请重新查询。",
                )
                raise PlanningFailure(handoff)
            if not isinstance(name, str) or not isinstance(args, dict):
                await write(
                    {
                        "id": msg["id"],
                        "result": {"error": "请选择可用工具，并传入该工具的参数对象。"},
                    }
                )
                continue
            if name == "finish_evidence":
                if live_jobs:
                    latest = await asyncio.to_thread(current_song_jobs, plugin.jobs, session, observations)
                    if latest != live_jobs:
                        live_jobs[:] = latest
                        return as_text({"error": "任务状态已变化，请按最新状态重新决定回复、操作或静默结束。", "最新状态": latest})
                attempted_purpose = (
                    args.get("purpose", "")
                    if isinstance(args.get("purpose", ""), str)
                    else ""
                )
                attempted_purpose = attempted_purpose.strip()[:240]
                ids, status = args.get("ids", []), args.get("status")
                valid = (
                    isinstance(ids, list)
                    and len(ids) <= 128
                    and all(isinstance(i, str) and i in selectable for i in ids)
                )
                requested_basis = args.get("basis")
                if (
                    requested_basis == "record"
                    and valid
                    and ids
                    and all(i in relation_records for i in ids)
                ):
                    requested_basis = "relation"
                if (
                    requested_basis == "relation"
                    and valid
                    and ids
                    and not all(i in relation_records for i in ids)
                ):
                    requested_basis = (
                        "original" if all(i in originals for i in ids) else "record"
                    )
                requested_detail = args.get("detail") or ""
                terminal = status in ("answer", "clarify", "insufficient") or (
                    direct_entry and status in ("direct_reply", "action", "end_turn")
                )
                proposed = args.get("groups", [])
                proposal = None
                checked_subjects = []
                guidance = ""
                choice = packet.get("active_recipient_choice") if not observations else None
                if choice and "choose_qq_recipient" in catalog and (status != "action" or args.get("action_name") != "choose_qq_recipient"):
                    guidance = "本条来信已与尚在等待的具体名单匹配，应调用 choose_qq_recipient 恢复这笔任务。"
                elif direct_entry and completed_reads == 0 and not choice and not (
                    status == "action" and args.get("action_name") in ("send_quoted_qq_message","forward_quoted_qq_voice")
                    and packet.get("confirmed_recipients")
                ):
                    guidance = "本轮必须先实际查一次记忆库，然后决定回复或动作；先调用 search_memory。"
                elif (
                    direct_entry
                    and previous_exchange.get("reply")
                    and type(args.get("continue_topic")) is not bool
                ):
                    guidance = "请说明 continue_topic：延续上一轮所说对象或向它追问新属性为 true，独立的新话题为 false。"
                elif not valid:
                    guidance = "只能提交本轮查到的证据编号。空结果、检索提示、记忆入口和以前的编号都不是证据。"
                elif status == "answer" and requested_basis not in (
                    "record",
                    "original",
                    "relation",
                ):
                    guidance = "说明依据类型 basis。账号之间已核实的认识关系用 relation，统计和回执用 record，当时的发言用 original。"
                elif (
                    status == "answer"
                    and requested_basis == "relation"
                    and not (ids and all(i in relation_records for i in ids))
                ):
                    guidance = "用 search_memory 的 node_type=user 查到关系后，提交这些用户节点上的关系编号。转发姓名或聊天正文不能证明谁认识谁。"
                elif (
                    status == "answer"
                    and requested_basis == "original"
                    and not (ids and all(i in originals for i in ids))
                ):
                    guidance = "依据是当时的交谈，请打开相关位置，再提交已读原话的编号（如 E2.1）。只选与所问对象有关的消息。无法核实时选 insufficient。"
                elif status != "action" and "subjects" in args:
                    items = args.get("subjects")
                    if requested_detail not in ("", "quotes", "speakers"):
                        guidance = "请按本轮需要选择 detail：要发言者及其分工用 speakers，要看说话内容用 quotes。"
                    elif not (
                        isinstance(items, list)
                        and 0 < len(items) <= 64
                        and all(
                            isinstance(v, dict)
                            and isinstance(v.get("name"), str)
                            and 0 < len(v["name"].strip()) <= 160
                            and isinstance(v.get("ids"), list)
                            and len(v["ids"]) <= 128
                            and all(isinstance(i, str) and i in ids for i in v["ids"])
                            for v in items
                        )
                    ):
                        guidance = "subjects 为可选的证据分组，其 ids 应取自已提交的 ids。仅需背景信息时可省略 subjects。"
                    else:
                        groups = [
                            {
                                "name": v["name"],
                                "ids": [
                                    i for i in v["ids"] if i in originals and "." in i
                                ],
                            }
                            for v in items
                        ]
                        checked_subjects = subject_evidence(
                            [v for v in groups if v["ids"]]
                        )
                elif status == "action":
                    try:
                        proposal = parse_action(args, catalog)
                        if proposal["name"] in ("send_quoted_qq_message", "forward_quoted_qq_voice"):
                            fields = catalog[proposal["name"]]["parameters_schema"].get("properties", {})
                            if "request_mid" in fields:
                                proposal["args"]["request_mid"] = batch[-1]["id"]
                            matches = {r["qq"] for r in packet.get("confirmed_recipients", [])}
                            recipient = proposal["args"].get("confirmed_recipient")
                            if recipient and recipient not in matches:
                                raise ValueError("收件人必须来自本轮已查证的称呼约定；无法唯一核实则留空走好友选择。")
                            if len(matches)==1 and "confirmed_recipient" in fields:
                                proposal["args"]["confirmed_recipient"] = next(iter(matches))
                        if choice and proposal["name"]=="choose_qq_recipient":
                            fields = catalog[proposal["name"]]["parameters_schema"].get("properties",{})
                            proposal["args"].update({k:choice[k] for k in ("menu_id","answer_mid") if k in fields})
                        if proposal["name"] == "send_qq_audio" and proposal["args"].get(
                            "audio_path"
                        ) not in packet.get("verified_audio_paths", []):
                            raise ValueError(
                                "请用 lookup_audio 查到当前私聊已校验的本地录音后，按原路径提交"
                            )
                    except ValueError as exc:
                        guidance = str(exc)
                route_valid = (
                    isinstance(proposed, list)
                    and all(isinstance(g, str) and g in ACTION_TOOLS for g in proposed)
                    and (status == "action" or not proposed)
                )
                completed = (
                    valid
                    and terminal
                    and route_valid
                    and not guidance
                    and (status != "answer" or bool(ids))
                )
                if completed:
                    selected = list(dict.fromkeys(ids))
                    subjects = checked_subjects
                    detail = requested_detail
                    decision = status
                    basis = requested_basis if status == "answer" else ""
                    purpose = attempted_purpose
                    if direct_entry:
                        routes = list(
                            dict.fromkeys(
                                t for group in proposed for t in ACTION_TOOLS[group]
                            )
                        )
                        if proposal is not None:
                            routes = list(
                                dict.fromkeys(
                                    [
                                        proposal["name"],
                                        *[tool for tool in routes if tool in catalog],
                                    ]
                                )
                            )
                            action_calls = [proposal]
                        topic = (
                            args.get("topic", "")
                            if isinstance(args.get("topic"), str)
                            else ""
                        )
                        continuing = args.get("continue_topic") is True
                        style = (
                            args.get("style_scene")
                            if args.get("style_scene") in packet.get("style_scenes", [])
                            else ""
                        )
                        titles = args.get("songs", [])
                        if isinstance(titles, list):
                            songs = list(
                                dict.fromkeys(
                                    t[:120]
                                    for t in titles
                                    if isinstance(t, str) and t.strip()
                                )
                            )[:4]
                    actions.append(name)
                    await write({"id": msg["id"], "result": {"accepted": True}})
                    break
                output = {
                    "accepted": False,
                    "error": guidance
                    or "需要原话时，请用 open_original 打开对应位置，然后提交包含该原话的证据编号；确实不足时选择 insufficient。",
                }
                last_rejection = output["error"]
            elif name in (
                "search_memory",
                "read_graph_node",
                "open_original",
                "lookup_audio",
            ) or (direct_entry and name == "lookup_song_jobs"):
                if name == "lookup_audio" and "song" not in args:
                    # An omitted title continues an unambiguous same-turn job lookup.
                    titles = {json.loads(query).get("song") for tool, query in matching_requests if tool == "lookup_song_jobs"}
                    if len(titles) == 1 and (title := next(iter(titles))):
                        args = {**args, "song": title}
                signature = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
                cached_result = matching_requests.get(signature)
                previous_reads = completed_reads
                lookup_nodes.clear()
                cached = cached_result is not None
                if cached:
                    evidence_id, result, hit_nodes = cached_result
                else:
                    evidence_id = "E" + str(len(matching_requests) + 1)
                    if name == "open_original":
                        result = await read_originals(args, evidence_id)
                    else:
                        result = await read(name, args)
                        if direct_entry or (
                            name == "search_memory"
                            and chain_recall.searches_accounts(
                                str(args.get("query") or text), args.get("node_type")
                            )
                        ):
                            result = number_records(name, result, evidence_id)
                        else:
                            result = bounded(result)
                            if result and lookup_nodes:
                                issued[evidence_id] = result
                                selectable.add(evidence_id)
                    hit_nodes = list(dict.fromkeys(lookup_nodes))
                    evidence_nodes.setdefault(evidence_id, hit_nodes)
                    matching_requests[signature] = (evidence_id, result, hit_nodes)
                    if completed_reads > previous_reads and direct_entry:
                        try:
                            await publish_lookup(
                                store, list(dict.fromkeys(lookup_nodes))
                            )
                        except Exception:
                            plugin.ctx.logger.warning(
                                "检索结果已保留，记忆图通知失败", exc_info=True
                            )

                if direct_entry:
                    lookups.append(
                        {
                            "工具": name,
                            "条件": args,
                            "证据编号": evidence_id,
                            "数据库读取": completed_reads > previous_reads,
                            "复用": cached,
                            "节点": hit_nodes[:96],
                        }
                    )
                output = {
                    "id": evidence_id if evidence_id in selectable else None,
                    "result": material(result)
                    if result
                    else "未命中或超出本轮授权，请换条件。",
                }
                if evidence_id not in selectable and any(
                    i.startswith(evidence_id + ".") for i in selectable
                ):
                    output["下一步"] = (
                        "这页有多项记录；提交与本次问题相关的具体编号，例如 "
                        + evidence_id
                        + ".1。"
                    )
                if name == "open_original" and not args.get("ref"):
                    output["下一步"] = "请使用刚签发的 src: 原文位置填入 ref。"
                if evidence_id in originals:
                    output["下一步"] = (
                        "逐项对照所问范围；若有未核对项，继续打开对应位置或换条件查找。"
                    )
                actions.append(name)
            else:
                raise ValueError("未知规划工具")
            await write({"id": msg["id"], "result": output})

        if not decision:
            code = (
                "submission_rejected"
                if last_rejection
                else (
                    "tool_budget_exhausted"
                    if requests >= MAX_CALLS
                    else "missing_submission"
                )
            )
            handoff = await failed(
                code,
                "本轮读取已结束，规划器尚未完成结果提交。已有资料需要继续按当前问题核对。",
            )
            raise PlanningFailure(handoff)
        for lookup in lookups:
            lookup["采用编号"] = [
                i for i in selected if i.split(".")[0] == lookup["证据编号"]
            ]
            lookup["已采用"] = bool(lookup["采用编号"])
        handoff = {
            "规划器": label,
            "步骤": actions,
            "状态": decision,
            "已查证资料": [material(issued[i]) for i in selected],
            "本轮答复目的": purpose,
            "采用节点": list(
                dict.fromkeys(n for i in selected for n in evidence_nodes.get(i, ()))
            ),
            "节点时段": {
                n: bounds
                for i in reversed(selected)
                for n, bounds in evidence_windows.get(i, {}).items()
            },
            "依据类型": basis,
            **(
                {
                    "已核实关系": list(
                        {
                            node: record
                            for i in selected
                            for node, record in relation_records[i].items()
                        }.values()
                    )
                }
                if basis == "relation"
                else {}
            ),
            **(
                {"核对对象": subjects, "采用编号": selected, "出处呈现": detail}
                if subjects
                else {}
            ),
            **(
                {
                    "工具组": routes,
                    "工具调用": action_calls,
                    "实际读取数": completed_reads,
                    "读取明细": lookups,
                    "话题": topic[:120],
                    "接续话题": continuing,
                    "语气场景": style,
                    "曲名": songs,
                }
                if direct_entry
                else {}
            ),
        }
        if trace:
            handoff["审计记录"] = str(trace)
        await append_trace(trace, "handoff", handoff=handoff)
        return handoff
    except PlanningFailure:
        raise
    except asyncio.CancelledError:
        await failed("cancelled", "本轮规划因时限或新来信而中断，尚未完成结果提交。")
        raise
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        # Deliberately retain safe validation text instead of provider responses or credentials.
        message = str(exc)
        reason = (
            message
            if message.startswith(("请选择", "请说明", "仅可", "参数", "未知规划工具"))
            else type(exc).__name__
        )
        if worker_error:
            reason = (
                worker_error
                if worker_error.replace("_", "").replace("-", "").isalnum()
                else "worker_error"
            )
        handoff = await failed(
            "worker_error" if worker_error else "planner_error",
            "本轮规划未完成：" + reason[:180],
        )
        raise PlanningFailure(handoff) from exc
    finally:
        if proc.stdin:
            proc.stdin.close()
        if engine == "dsh" and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except TimeoutError:
                pass
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()
