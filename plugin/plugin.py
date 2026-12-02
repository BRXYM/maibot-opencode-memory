"""MaiBot hooks for private, source-backed event memory."""

import asyncio
from datetime import datetime, timezone
import json
import os
import re
import time
import tomllib
from pathlib import Path
import uuid
from typing import Literal

from maibot_sdk import (
    API,
    ConfigWidget,
    ConfigWidgetState,
    Field,
    HookHandler,
    MaiBotPlugin,
    Tool,
    PluginConfigBase,
)
from maibot_sdk.types import HookMode, HookOrder, ToolParameterInfo, ToolParamType

from .memory import Memory, intent
from .viewer import GraphViewer
from .view_settings import ViewSettings
from . import (
    acquaintance,
    impression_learning,
    impression_store,
    qq_identity,
    recipient_alias,
    source_locations,
)
from . import opencode_plan
from . import grounded_turn
from . import edited_recall
from . import chain_recall
from . import conversation_events
from . import information
from . import native_jargon
from . import node_edits
from . import dream_memory
from . import history_links
from . import style_lesson
from . import event_reflection
from . import personality_graph
from .atlas import Atlas
from . import song_ledger
from .live_topics import scoped_planner_items, scoped_reply_items


class Settings(PluginConfigBase):
    enabled: bool = Field(default=True, description="启用记忆插件")
    config_version: str = Field(default="1.0.0")


class DreamSettings(PluginConfigBase):
    enabled: bool = Field(default=True, description="启用记忆链自己的梦境整理")
    hour: int = Field(
        default=3, ge=0, le=23, description="梦境整理时间（北京时间，整点）"
    )
    journal: bool = Field(default=True, description="整理后写独立的梦境札记")


class PlanningSettings(PluginConfigBase):
    engine: Literal["opencode"] = Field(
        default="opencode", description="只读取证规划器；QQ 回复始终由麦麦生成"
    )


class Config(PluginConfigBase):
    memory_planning: PlanningSettings = Field(default_factory=PlanningSettings)
    dream_memory: DreamSettings = Field(default_factory=DreamSettings)

    plugin: Settings = Field(default_factory=Settings)


class MemoryWeave(MaiBotPlugin):
    config_model = Config
    config_widgets = [
        ConfigWidget(id="memory_state", kind="status", label="记忆库状态")
    ]

    async def get_config_widget_state(self):
        counts = await self.store.counts()
        description = (
            f"原消息 {counts['utterance']} 条，事件 {counts['conversation_event']} 个，对话轮 {counts['dialog_turn']} 轮，"
            f"跨事件连接 {counts['history_link']} 条，人格依据 {counts['facet_evidence']} 条。"
        )
        description += (
            " · 查证规划器 " + opencode_plan.ENGINES[self.config.memory_planning.engine]
        )
        reviewed = await self.store.rows(
            "SELECT account,peer FROM qq_impression_progress WHERE evaluated=true GROUP BY account,peer;"
        )
        description += f" · 已回顾 {len(reviewed)} 位聊天对象的印象"
        return {"memory_state": ConfigWidgetState(text=description, tone="neutral")}

    async def on_load(self):
        self.store = await Memory(self.ctx.paths.data_dir).open()
        from .semantic_index import SemanticIndex
        self.semantic = SemanticIndex(self.store, self.ctx.paths.data_dir)
        self.viewer = GraphViewer(self.store)
        self.view_settings = ViewSettings(self.ctx.paths.data_dir)
        self.atlas = Atlas(self.store)
        await conversation_events.initialize(self.store)
        self.jargon_poll = 0
        await chain_recall.initialize(self.store)
        self.poke_turns = {}
        root = Path(
            os.environ.get("MAIBOT_INSTANCE_DIR") or Path(__file__).resolve().parents[2]
        )
        self.source = root / "data" / "MaiBot.db"
        settings = root / "plugins" / "feiyu-media" / "config.toml"
        await qq_identity.sync_peers(
            self.store, await self.ctx.chat.get_private_streams(platform="qq")
        )
        await acquaintance.sync(self.store)
        self.owner_id = (
            tomllib.loads(settings.read_text(encoding="utf-8-sig"))
            .get("social", {})
            .get("owner_qq", "")
            if settings.is_file()
            else ""
        )
        self.jobs = root / "feiyu-tools" / "audio" / "singing-jobs"
        await self.store.db.query("DEFINE TABLE IF NOT EXISTS sing_job SCHEMALESS;")
        await grounded_turn.initialize(self.store)
        await recipient_alias.reconcile(self.store, self.owner_id)
        await song_ledger.sync_jobs(self.store, self.jobs)
        self.job_poll = time.monotonic()
        self.cache = {}
        self.deferred_recall = {}
        self.push_task = asyncio.create_task(
            self.store.activity.publish(self.ctx.call_capability, self.ctx.logger)
        )
        self.store.activity.changed()
        self.ledger_lock = asyncio.Lock()
        self.grounded_frames = {}
        self.wake_events = asyncio.Event()
        self.review_outbox = root / "data/memory-weave-outbox"
        self.review_task = asyncio.create_task(
            grounded_turn.review_loop(self, self.review_outbox),
            name="memory-weave-writeback",
        )
        self.task = asyncio.create_task(self.maintain(), name="memory-weave")
        self.events_task = asyncio.create_task(
            self.organize_events(), name="memory-weave-events"
        )
        await dream_memory.initialize(self.store)
        self.dream = dream_memory.MemoryDream(
            self.store,
            self.generate,
            lambda: self.config.dream_memory,
            self.ctx.logger,
            self.ctx.chat.get_private_streams,
            persona=self.impression_persona,
            owner_id=self.owner_id,
        )
        self.impression_task = asyncio.create_task(
            self.learn_initial_impressions(), name="memory-weave-initial-impressions"
        )
        self.information_task = asyncio.create_task(
            information.maintain(
                self.store,
                self.generate,
                self.ctx.logger,
                self.ctx.chat.get_private_streams,
                self.dream,
            ),
            name="memory-weave-information",
        )
        self.ctx.logger.info(
            "SurrealDB 记忆库已打开，开始同步本实例消息：%s", await self.store.counts()
        )

        self.semantic_task = asyncio.create_task(self.semantic.run())

    async def on_unload(self):
        self.semantic_task.cancel()
        await asyncio.gather(self.semantic_task, return_exceptions=True)
        self.impression_task.cancel()
        await asyncio.gather(self.impression_task, return_exceptions=True)
        self.review_task.cancel()
        await asyncio.gather(self.review_task, return_exceptions=True)
        self.information_task.cancel()
        await asyncio.gather(self.information_task, return_exceptions=True)
        self.events_task.cancel()
        await asyncio.gather(self.events_task, return_exceptions=True)
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.push_task.cancel()
        await asyncio.gather(self.push_task, return_exceptions=True)
        await self.store.close()

    @Tool(
        "recall_memory_weave_dream",
        platforms="qq",
        chat_scope="private",
        description="用户问麦麦梦见了什么时，回忆记忆链插件独立保存的最近梦境札记。",
        parameters=[],
    )
    async def recall_own_dream(self, **kwargs):
        journals = await self.store.rows(
            "SELECT story,started FROM memory_dream WHERE state='已完成' AND story!=NONE AND story!='' ORDER BY started DESC LIMIT 1;"
        )
        latest = journals[0] if journals else {}
        return {
            "content": ("梦境札记（想象）：" + latest["story"])
            if latest.get("story")
            else "暂时没有已写好的梦境札记。"
        }

    @API(
        "run_memory_dream",
        description="手动排入独立梦境，记录本轮处理和可观察的模型输入输出",
        version="1",
        public=False,
    )
    async def run_memory_dream(self, request_id="", scope="", node=""):
        return await self.dream.request_run(request_id, scope, node)

    @API(
        "latest_memory_dream",
        description="查看记忆链最近一次独立梦境及整理回执",
        version="1",
        public=False,
    )
    async def latest_memory_dream(self):
        return {
            "dream": await self.dream.latest(),
            "hour": self.config.dream_memory.hour,
            "enabled": self.config.dream_memory.enabled,
        }

    @API(
        "inspect_memory_node",
        description="读取可编辑节点与当前版本",
        version="1",
        public=False,
    )
    async def inspect_memory_node(self, scope, node):
        return await node_edits.inspect(self.store, scope, node)

    @API(
        "memory_node_revisions",
        description="查阅节点的修改与撤回记录",
        version="1",
        public=False,
    )
    async def memory_node_revisions(self, scope, node):
        return {
            "revisions": await self.store.rows(
                "SELECT actor,operation,reason,evidence,at,change,result FROM node_revision WHERE scope=$scope AND node=$node ORDER BY at DESC LIMIT 50;",
                scope=scope,
                node=node,
            )
        }

    @API("edit_atlas_graph", description="管理员编辑总览图的节点与单条连线", version="1", public=False)
    async def edit_atlas_graph(self, snapshot, request, operation, payload):
        from . import graph_editor
        return await graph_editor.apply(self.store, self.atlas, snapshot, request, operation, json.loads(payload))

    @API(
        "edit_memory_node",
        description="按原话依据更新知识或重整事件",
        version="1",
        public=False,
    )
    async def edit_memory_node(
        self, scope, node, version, reason, evidence, changes, request_id
    ):
        return await node_edits.apply(
            self.store,
            scope,
            node,
            version,
            "update",
            json.loads(changes),
            reason,
            json.loads(evidence),
            actor="admin",
            request=request_id,
        )

    @API(
        "delete_memory_node",
        description="撤回知识节点或合并事件",
        version="1",
        public=False,
    )
    async def delete_memory_node(
        self, scope, node, version, reason, evidence, request_id, changes="{}"
    ):
        return await node_edits.apply(
            self.store,
            scope,
            node,
            version,
            "delete",
            json.loads(changes),
            reason,
            json.loads(evidence),
            actor="admin",
            request=request_id,
        )

    @API(
        "graph_activity",
        description="获取管理员图谱的更新版本和检索命中节点",
        version="1",
        public=False,
    )
    async def graph_activity(self, after=-1, epoch=""):
        return self.store.activity.read(after, epoch)

    @API(
        "information_search",
        description="搜索有来源的信息记忆",
        version="1",
        public=False,
    )
    async def information_search(self, query="", announce=False):
        if information.quiz.category_query(query):
            facts = await information.quiz.cards(self.store)
        else:
            facts = await information.search(self.store, query, generate=self.generate)
        if announce:
            self.store.activity.hit(("fact:" + f["key"] for f in facts), source="page")
        return {"facts": facts}

    @API(
        "information_sources",
        description="查看答案依据的原消息",
        version="1",
        public=False,
    )
    async def information_sources(self, fact=""):
        return {"sources": await information.sources(self.store, fact)}

    @API(
        "information_status", description="信息记忆归档进度", version="1", public=False
    )
    async def information_status(self):
        return await information.coverage(self.store)

    @API("view_catalog", description="读取记忆库目录", version="1", public=False)
    async def view_catalog(self, scope="", search="", offset=0):
        return await self.viewer.catalog(scope, search, offset, self.owner_id)

    @API(
        "read_view_settings", description="读取本机视图设置", version="1", public=False
    )
    async def read_view_settings(self, offset=0):
        return await asyncio.to_thread(self.view_settings.page, offset)

    @API(
        "save_view_settings", description="保存本机视图设置", version="1", public=False
    )
    async def save_view_settings(self, changes):
        return await self.view_settings.save(changes)

    @API(
        "reset_view_settings",
        description="恢复本机记忆视图的默认设置",
        version="1",
        public=False,
    )
    async def reset_view_settings(self):
        return await self.view_settings.reset()

    @API(
        "session_events",
        description="查询自动识别的话题事件",
        version="1",
        public=False,
    )
    async def session_events(self, scope="", search="", offset=0, filter_by=""):
        return await self.viewer.events(scope, search, offset, filter_by)

    @API(
        "event_tree",
        description="读取事件对话轮、总结及人格变化",
        version="1",
        public=False,
    )
    async def event_tree(self, scope="", event="", offset=0):
        result = await self.viewer.event_tree(scope, event, offset)
        if result:
            result["jobs"] = await song_ledger.for_event(self.store, scope, event)
        return result

    @API(
        "event_atlas",
        description="分批读取跨会话事件网络快照",
        version="1",
        public=False,
    )
    async def event_atlas(self, snapshot="", offset=0):
        streams = (
            [] if snapshot else await self.ctx.chat.get_private_streams(platform="qq")
        )
        return await self.atlas.page(snapshot, offset, streams)

    @API("atlas_changes", description="获取总览快照的增量", version="1", public=False)
    async def atlas_changes(self, snapshot=""):
        return await self.atlas.delta(
            snapshot, await self.ctx.chat.get_private_streams(platform="qq")
        )

    @API(
        "whole_graph",
        description="查看所有会话事件与学唱状态概况",
        version="1",
        public=False,
    )
    async def whole_graph(self):
        return await song_ledger.overview(self.store)

    @API(
        "song_history",
        description="按实际生成结果与发送回执查询任务",
        version="1",
        public=False,
    )
    async def song_history(self, scope="", search="", filter_by="", offset=0):
        fields = await self.store.rows(
            """SELECT key,song,scope,created,status,stage,delivery,parent FROM sing_job
            WHERE ($scope='' OR scope=$scope) AND string::contains(song,$search) AND
            (($filter='parts' AND parent!='') OR (parent='' AND ($filter='' OR status=$filter OR delivery=$filter)))
            ORDER BY created DESC,key LIMIT 25 START $offset;""",
            scope=scope,
            search=search[:100],
            filter=filter_by,
            offset=offset,
        )
        return {"records": fields[:24], "more": len(fields) > 24}

    @API("turn_records", description="读取一轮对话原文", version="1", public=False)
    async def turn_records(self, scope="", turn="", offset=0):
        return await self.viewer.turn_originals(scope, turn, offset)

    @API(
        "event_coverage",
        description="核对每个会话的逐条归档覆盖",
        version="1",
        public=False,
    )
    async def event_coverage(self):
        return await self.viewer.coverage()

    @API("view_archive", description="分页检索记忆库原文", version="1", public=False)
    async def view_archive(self, scope="", search="", offset=0):
        return await self.viewer.archive(scope, search, offset)

    @API("view_message", description="读取本会话的一条原文", version="1", public=False)
    async def view_message(self, scope="", uid="", start=0):
        return await self.viewer.message(scope, uid, start)

    async def on_config_update(self, scope, config_data, version):
        pass

    async def current_focus(self, session):
        frame = self.grounded_frames.get(session)
        return frame.get("focus") if frame else None

    @API("verify_recipient_convention", description="核对当前转发指令使用的私聊称呼约定", version="1", public=True)
    async def verify_recipient_convention(self, session, request_mid, alias, recipient):
        from .recipient_alias import normalized
        frame = self.grounded_frames.get(session, {})
        return {"verified": bool(self.owner_id and frame.get("peer") == self.owner_id and frame.get("mid")==request_mid
                    and any(normalized(r["alias"]) == normalized(alias) and r["qq"]==recipient
                            for r in frame.get("confirmed_recipients", [])))}

    @API(
        "prepare_grounded_turn",
        description="按真实来信定位、检索并读取关联依据",
        version="1",
        public=False,
    )
    async def prepare_grounded_turn(
        self, session, peer, batch, reason, action_catalog=None, observations=None
    ):
        streams = await self.ctx.chat.get_private_streams(platform="qq")
        chat = next(
            (
                s
                for s in streams
                if s.get("session_id") == session
                and str(s.get("user_id")) == peer
                and not s.get("group_id")
            ),
            None,
        )
        if not batch or chat is None:
            raise ValueError("无法核实当前 QQ 私聊")
        await qq_identity.sync_peers(self.store, [chat])
        previous = self.grounded_frames.get(session, {})
        packet = await grounded_turn.prepare(self, session, peer, batch, reason)
        if reason=="incoming" and peer==self.owner_id and not observations and getattr(self.ctx, "api", None):
            try:
                choice = await self.ctx.api.call("local.feiyu-media.pending_recipient_choice", session=session,
                                                 answer_mid=batch[-1]["id"])
                if isinstance(choice, dict) and choice.get("answer_mid")==batch[-1]["id"]:
                    packet["active_recipient_choice"] = choice
            except Exception as exc:
                self.ctx.logger.debug("联系人待选状态不可用：%s", type(exc).__name__)
        if session not in self.grounded_frames and len(self.grounded_frames) >= 128:
            self.grounded_frames.pop(next(iter(self.grounded_frames)))
        packet["peer"] = peer
        sources = packet.pop("source_refs")
        self.grounded_frames[session] = {
            **packet,
            "previous_focus": packet.pop("prior_focus", None),
            "followed": {},
            "source_refs": sources,
        }
        self.grounded_frames[session]["display_accounts"] = {
            str(s["user_id"])
            for s in streams
            if s.get("user_id")
            and not s.get("group_id")
            and (peer == str(self.owner_id) or peer == str(s["user_id"]))
        }
        self.grounded_frames[session]["literal_numbers"] = bool(
            re.search(
                r"QQ号|号码|账号.{0,5}(多少|什么)|给我.{0,6}QQ", batch[-1]["text"], re.I
            )
        )
        frame = self.grounded_frames[session]
        if observations:
            if previous.get("mid") != packet["mid"] or previous.get("peer") != peer:
                raise ValueError("工具回执和本轮来信不匹配")
            if previous.get("graph_epoch") == frame.get("graph_epoch"):
                sources.update(previous.get("source_refs", {}))
                frame["source_bindings"].update(previous.get("source_bindings", {}))
                packet["nodes"] = list(previous.get("nodes", []))
                packet["prior_evidence"] = previous.get("last_evidence", [])
        packet["observations"] = observations or []
        packet["action_catalog"] = action_catalog or []
        if reason != "incoming":
            return packet
        engine = self.config.memory_planning.engine
        impressions = []
        if chat.get("account_id"):
            impressions = await impression_store.lookup(
                self.store, chat["account_id"], [session], peers=[peer], end=packet["before"]
            )
        labels = [r["label"] for r in impressions]
        if engine == "opencode":
            packet["impression_candidates"] = labels
        try:
            handoff = await asyncio.wait_for(
                opencode_plan.plan(
                    self,
                    session,
                    peer,
                    batch,
                    packet,
                    frame,
                    engine=engine,
                    direct_entry=True,
                ),
                32,  # The host RPC allows 40s, including context assembly and presentation.
            )
        except opencode_plan.PlanningFailure as exc:
            handoff = exc.handoff
            self.ctx.logger.warning(
                "本轮规划未完成 %s：%s", opencode_plan.ENGINES[engine], handoff["原因"]
            )
        except (TimeoutError, OSError, RuntimeError, ValueError, KeyError, ExceptionGroup) as exc:
            self.ctx.logger.warning(
                "本轮规划未完成 %s：%s",
                opencode_plan.ENGINES[engine],
                type(exc).__name__,
            )
            handoff = frame.get("planner_failure") or {
                "规划器": opencode_plan.ENGINES[engine],
                "状态": "unavailable",
                "步骤": [],
                "原因": type(exc).__name__,
                "说明": "本轮记忆查证未完成。已读资料如有列出仍可说明查到的部分；未知部分保持未知。",
                "已读取资料": [],
                "已查证资料": [],
            }
        if self.grounded_frames.get(session) is not frame:
            raise RuntimeError("来信已更新，丢弃过期规划")
        state = handoff["状态"]
        groups = list(handoff.get("工具组", [])) if state == "action" else []
        action_calls = handoff.get("工具调用", []) if state == "action" else []
        if state == "action" and not action_calls:
            raise ValueError("规划器的动作缺少可执行的工具调用")
        packet["action_calls"] = action_calls
        packet["groups"] = groups
        packet["planner_engine"] = opencode_plan.ENGINES[engine]
        packet["planner_steps"] = handoff.get("步骤", [])
        packet["intent"] = state
        packet["reply_handoff"] = state in ("answer", "clarify", "insufficient", "direct_reply")
        packet["evidence"].append(handoff)
        continuing = handoff.get("接续话题") is True
        if engine == "opencode":
            # Only the exact excerpts chosen for this message reach the QQ writer.
            packet["dialogue"] = frame.get("selected_dialogue", [])
            packet.pop("previous_turn", None)
            labels = frame.get("selected_impressions", [])
        previous = frame.pop("previous_focus", {}) or {}
        subject = str(handoff.get("话题") or "").strip()[:100]
        label = (
            subject
            or (previous.get("label") if continuing else "")
            or batch[-1]["text"][:100]
        )
        scene = handoff.get("语气场景")
        if scene in packet["style_scenes"]:
            phrases = await grounded_turn.speech_learning.choose(
                self.store, scene, packet["dialogue"], packet["mid"]
            )
            if phrases:
                packet["expression"] = {"scene": scene, "phrases": phrases}
        if labels:
            packet["expression"]["我对这位聊天对象的印象"] = labels
            packet["expression"]["用法"] = "仅用于把握本轮相处的语气。"
        if engine != "opencode" and not continuing and state != "unavailable":
            packet["dialogue"] = []
        packet["topic"] = label
        songs = [s for s in handoff.get("曲名", []) if isinstance(s, str)]
        ids = [m["id"] for m in batch]
        if continuing:
            ids = list(dict.fromkeys([*previous.get("ids", []), *ids]))[-32:]
        switch = bool(
            subject
            and not continuing
            and state != "unavailable"
            and subject != previous.get("label")
        )
        focus = dict(
            message=packet["mid"],
            selected_nodes=handoff.get("采用节点", []),
            selected_windows=handoff.get("节点时段", {}),
            at=packet["when"],
            since=previous.get("since", packet["when"])
            if continuing
            else packet["when"],
            label=label,
            ids=ids,
            switched=switch,
            audio="request"
            if "generate_feiyu_song" in groups
            else (
                "progress"
                if "lookup_song_jobs" in handoff.get("步骤", [])
                else (
                    "history" if "lookup_audio" in handoff.get("步骤", []) else "none"
                )
            ),
            songs=songs,
            explicit_songs=[
                s.casefold()
                for s in songs
                if s.casefold() in batch[-1]["text"].casefold()
            ],
            recap=[],
            notice=batch[-1].get("notice", False),
            poke=bool(batch[-1].get("notice") and "戳一戳" in batch[-1]["text"]),
        )
        frame.update(
            intent=state,
            groups=groups,
            topic=label,
            focus=focus,
            nodes=packet["nodes"],
            last_evidence=handoff.get("已查证资料", [])[:6],
        )
        if focus["poke"]:
            self.poke_turns[session] = packet["mid"]
        else:
            self.poke_turns.pop(session, None)
        if not observations and state != "unavailable":
            from .memory import key

            await self.store.db.query(
                """BEGIN TRANSACTION;
                LET $node=type::record('grounded_topic',$session_key);
                IF !record::exists($node) OR $node.planned.at=NONE OR $node.planned.at <= $at {
                    UPSERT $node SET planned=$focus;
                    IF $switch { UPSERT type::record('live_mark',$mark) CONTENT $data; };
                };
                COMMIT TRANSACTION;""",
                dict(
                    session_key=key(session),
                    at=packet["when"],
                    focus=focus,
                    switch=switch,
                    mark=key(session, packet["mid"]),
                    data=dict(scope=session, mid=packet["mid"], label=label),
                ),
            )
        self.ctx.logger.info(
            "来信直达 %s · %s · %s",
            opencode_plan.ENGINES[engine],
            state,
            handoff.get("步骤", []),
        )
        for field in (
            "impression_candidates",
            "quoted_refs",
            "style_scenes",
            "previous_windows",
            "action_catalog",
            "observations",
            "prior_evidence",
        ):
            packet.pop(field, None)
        return packet

    @HookHandler(
        "chat.receive.after_process",
        name="weave_qq_identity",
        mode=HookMode.BLOCKING,
        order=HookOrder.NORMAL,
        timeout_ms=2000,
    )
    async def observe_qq_identity(self, message, **kwargs):
        await qq_identity.observe(self.store, message)
        return {"action": "continue"}

    @HookHandler(
        "send_service.before_send",
        name="weave_qq_display_names",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        timeout_ms=4000,
    )
    async def qq_display_names(self, message, **kwargs):
        raw = message.get("raw_message")
        if message.get("platform") != "qq" or not isinstance(raw, list):
            return {"action": "continue"}
        parts = [
            p for p in raw if p.get("type") == "text" and isinstance(p.get("data"), str)
        ]
        frame = self.grounded_frames.get(message.get("session_id"), {})
        literal = frame.get("literal_numbers", False)
        ids = {uid for p in parts for uid in qq_identity.refs_in(p["data"], literal)}
        if not ids:
            return {"action": "continue"}
        permitted = ids & frame.get("display_accounts", set())
        labels = (
            await qq_identity.display_names(
                self, str(message.get("account_id") or ""), permitted
            )
            if permitted
            else {}
        )
        rendered = {
            **message,
            "raw_message": [
                {**p, "data": qq_identity.render(p["data"], labels, literal)}
                if p.get("type") == "text" and isinstance(p.get("data"), str)
                else p
                for p in raw
            ],
        }
        if isinstance(message.get("processed_plain_text"), str):
            rendered["processed_plain_text"] = qq_identity.render(
                message["processed_plain_text"], labels, literal
            )
        return {
            "action": "continue",
            "modified_kwargs": {**kwargs, "message": rendered},
        }

    @Tool(
        "read_memory_links",
        platforms="qq",
        chat_scope="private",
        visibility="visible",
        description="用搜索结果里的 src: 原文位置或节点 ID 打开指定会话原话。需要更多时打开下一页、被引用原话，或用 search_memory_chain 改条件；证据够用时直接回答。",
        parameters=[
            ToolParameterInfo(
                name="node_id",
                param_type=ToolParamType.STRING,
                description="当前证据中的节点 ID",
            ),
            ToolParameterInfo(
                name="keyword",
                param_type=ToolParamType.STRING,
                required=False,
                description="可选，按原话或发言者筛选。读某人具体说过什么时直接打开其位置即可，无需填写。",
            ),
        ],
    )
    async def read_memory_links(
        self, node_id="", stream_id="", chat_id="", user_id="", keyword="", **kwargs
    ):
        frame = self.grounded_frames.get(stream_id)
        if (
            not frame
            or chat_id != stream_id
            or str(user_id) != frame["peer"]
            or kwargs.get("group_id")
        ):
            return {"success": False, "content": "无法定位当前私聊证据"}
        saved = frame["followed"]
        refs = frame.get("source_refs", {})
        address = refs.get(node_id)
        if "graph_epoch" in frame:
            if frame["graph_epoch"] != await edited_recall.version(self.store):
                return {"success": False, "content": "记忆图已更新，请重新发起检索。"}
            if frame["graph_epoch"] and not address:
                ticket = (
                    node_id
                    if node_id.startswith("graph:")
                    else next(
                        (
                            ref
                            for ref, ident in frame.get("graph_refs", {}).items()
                            if ident == node_id
                        ),
                        "",
                    )
                )
                places, nodes = await edited_recall.graph_rows(
                    self, stream_id, str(user_id), frame, ref=ticket
                )
                if nodes:
                    self.store.activity.hit(nodes)
                return {
                    "content": json.dumps(places, ensure_ascii=False)
                    if nodes
                    else "节点未由本轮搜索签发或没有访问权限。",
                    "memory_lookup": {"node_ids": nodes, "message_id": frame["mid"]},
                }
        if (
            address
            and address["scope"] != stream_id
            and str(user_id) != str(self.owner_id)
        ):
            return {"success": False, "content": "本轮没有读取这个会话的权限。"}
        if (
            not address
            and frame["scope"] == stream_id
            and node_id
            in (set(frame["nodes"]) | {v for pair in frame["links"] for v in pair})
        ):
            kind, _, ident = node_id.removeprefix("summary:").partition(":")
            if kind in ("event", "turn", "utterance"):
                ref = source_locations.register(
                    refs,
                    stream_id,
                    "本会话",
                    "",
                    frame["before"],
                    kind=kind,
                    ident=ident,
                )
                address = refs[ref]
        if keyword:
            if not address or not isinstance(keyword, str) or len(keyword) > 100:
                return {
                    "success": False,
                    "content": "关键词筛选需要本轮签发的原文位置及不超过 100 字的关键词。",
                }
            if keyword.strip() != address["keyword"]:
                address = {**address, "keyword": keyword.strip(), "after": 0}
        cache_key = (node_id, keyword)
        if cache_key in saved:
            return {
                "content": "同一位置本轮已经读过；请使用下面的原话作答，或换下一页、引用、搜索条件。\n"
                + saved[cache_key]
            }
        if address:
            payload, nodes = await source_locations.open_source(
                self.store, refs, address, archive_only=bool(frame.get("graph_epoch"))
            )
            named = frame.get("source_bindings", {}).get(address["name"])
            if named:
                payload = {
                    "查询对象": {
                        "用户说的称呼": named,
                        "唯一账号": address["name"],
                        "指代已核实": True,
                    },
                    **payload,
                }
            result = source_locations.result(payload, node_id, frame, nodes)
            if nodes:
                self.store.activity.hit(nodes)
                saved[cache_key] = result["content"]
            return result
        if node_id.startswith("src:"):
            return {
                "success": False,
                "content": "这个原文位置未由当前会话的本轮搜索签发。请重新搜索。",
            }
        allowed = set(frame["nodes"]) | {n for pair in frame["links"] for n in pair}
        if node_id not in allowed:
            return {
                "success": False,
                "content": "请选择本轮检索实际返回的节点或 src: 原文位置",
            }
        nodes, notes, links = await grounded_turn.explore(
            self.store,
            frame["scope"],
            [node_id],
            frame["before"],
            budget=6,
            max_depth=0,
        )
        if not nodes or not (notes or links):
            return {
                "success": False,
                "content": "此节点在本次查询范围内没有可读内容。请改用搜索结果里的原文位置，或换搜索条件。",
            }
        if nodes:
            self.store.activity.hit(nodes)
        frame["nodes"] = list(dict.fromkeys([*frame["nodes"], *nodes]))[-64:]
        frame["links"] = (frame["links"] + links)[-80:]
        result = json.dumps({"依据": notes, "引用": links}, ensure_ascii=False)
        frame["followed"][node_id] = result
        return {
            "content": result,
            "memory_lookup": {
                "mode": "沿引用核对",
                "query": node_id,
                "node_ids": nodes,
                "message_id": frame["mid"],
                "evidence": result,
            },
        }

    @API(
        "topic_focus",
        description="供学唱插件复用本轮话题判断",
        version="1",
        public=True,
    )
    async def shared_focus(self, session=""):
        focus = await self.current_focus(session)
        if not focus:
            return {"managed": True, "focus": None}
        return {
            "managed": True,
            "focus": {
                k: v
                for k, v in focus.items()
                if k not in ("boundary", "reply_boundary", "voice_choice")
            },
        }

    @HookHandler(
        "maisaka.planner.before_request",
        name="weave_focus_plan",
        mode=HookMode.BLOCKING,
        order=HookOrder.NORMAL,
        timeout_ms=6500,
    )
    async def focus_plan(self, **kw):
        session = kw.get("session_id")
        focus = await self.current_focus(session)
        self.poke_turns.pop(session, None)
        if not focus:
            return {"action": "continue"}
        items = kw.get("items", [])
        scoped = scoped_planner_items(items, focus)
        if scoped is not items and focus.get("poke"):
            self.poke_turns[session] = focus["message"]
        note = {
            "item_type": "UserMessageItem",
            "meta": {
                "item_id": uuid.uuid4().hex,
                "logical_turn_id": None,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
            "parts": [{"type": "text", "text": "当前私聊话题：" + focus["label"]}],
        }
        return {
            "action": "continue",
            "modified_kwargs": {**kw, "items": [*scoped, note]},
        }

    @HookHandler(
        "maisaka.planner.after_response",
        name="weave_focus_target",
        mode=HookMode.BLOCKING,
        order=HookOrder.NORMAL,
        timeout_ms=1000,
    )
    async def focus_target(self, **kw):
        session = kw.get("session_id")
        items = kw.get("output_items", [])
        frame = getattr(self, "grounded_frames", {}).get(session, {})
        rerouted = False
        if frame.get("intent") == "people":
            updated = []
            for item in items:
                call = item.get("tool_call") or {}
                if call.get("func_name") == "proactive_qq_contacts":
                    item = {
                        **item,
                        "tool_call": {
                            **call,
                            "func_name": "search_memory_chain",
                            "args": {"query": "认识哪些人"},
                        },
                    }
                    rerouted = True
                updated.append(item)
            items = updated
        calls = [i.get("tool_call") or {} for i in items]
        searches = tuple(
            json.dumps(c.get("args"), sort_keys=True, ensure_ascii=False)
            for c in calls
            if c.get("func_name") == "search_memory_chain"
        )
        mixed = (
            session and searches and any(c.get("func_name") == "reply" for c in calls)
        )
        # Give the next planner pass the tool result before it commits to an answer.
        # A repeated identical plan already had one pass to inspect that result.
        defer = mixed and self.deferred_recall.get(session) != searches
        if defer:
            if len(self.deferred_recall) >= 128:
                self.deferred_recall.pop(next(iter(self.deferred_recall)))
            self.deferred_recall[session] = searches
            self.ctx.logger.info("记忆链：同轮请求了查库和回复，等待查询结果后再作答")
        else:
            self.deferred_recall.pop(session, None)
        poke = self.poke_turns.get(session)
        if not poke and not defer and not rerouted:
            return {"action": "continue"}
        out = []
        for item, call in zip(items, calls):
            if defer and call.get("func_name") == "reply":
                continue
            if (
                poke
                and call.get("func_name") == "reply"
                and call.get("args", {}).get("msg_id")
            ):
                item = {
                    **item,
                    "tool_call": {**call, "args": {**call["args"], "msg_id": ""}},
                }
            out.append(item)
        return {"action": "continue", "modified_kwargs": {**kw, "output_items": out}}

    @HookHandler(
        "maisaka.replyer.before_model_request",
        name="weave_focus_reply",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        timeout_ms=6500,
    )
    async def focus_reply(self, **kw):
        focus = await self.current_focus(kw.get("session_id"))
        items = kw.get("items", [])
        trimmed = scoped_reply_items(items, focus)
        audit = {}
        hint = await self.hint(
            kw.get("session_id"), str(kw.get("reply_message_id") or ""), audit
        )
        choice = (focus or {}).get("voice_choice")
        if (
            choice
            and choice.get("phrases")
            and (
                not kw.get("reply_message_id")
                or str(kw["reply_message_id"]) == focus["message"]
            )
        ):
            phrases = choice["phrases"]
            if (
                style_lesson.STYLE_LABEL in hint
                or "与当前聊天对象学过的情境表达：" in hint
            ):
                phrases = [p for p in phrases if p not in hint]
            if phrases:
                hint += "\n" + self.voice_hint({**choice, "phrases": phrases})
        if hint:
            for index in range(len(trimmed) - 1, -1, -1):
                item = trimmed[index]
                if item.get("item_type") == "UserMessageItem":
                    trimmed = list(trimmed)
                    trimmed[index] = {
                        **item,
                        "parts": [
                            {"type": "text", "text": hint + "\n"},
                            *item.get("parts", []),
                        ],
                    }
                    break
        if trimmed == items:
            return {"action": "continue", "custom_result": audit}
        return {
            "action": "continue",
            "custom_result": audit,
            "modified_kwargs": {**kw, "items": trimmed},
        }

    @staticmethod
    def voice_hint(choice):
        return f"麦麦自己的表达习惯：本轮是{choice['scene']}，以下是可选说法：{'、'.join(choice['phrases'])}。自然就用其中一句，也可全部略过。跟着眼前的话接，不介绍口癖、来源或角色；对方认真时收住。"

    async def generate(self, system, data):
        res = await self.ctx.llm.generate(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
            ],
            task_name="memory",
            temperature=0,
            max_tokens=2300,
        )
        if not res.get("success"):
            raise RuntimeError("memory model unavailable")
        return res["response"]

    async def impression_persona(self):
        profile = await self.ctx.personality.get_current()
        return profile.get("personality", "")

    async def learn_initial_impressions(self):
        while True:
            advanced = False
            if self.config.dream_memory.enabled:
                try:
                    advanced = await impression_learning.advance(
                        self.store,
                        self.generate,
                        persona=self.impression_persona,
                        unreviewed_only=True,
                    )
                except Exception as exc:
                    self.ctx.logger.warning(
                        "首次人物印象整理待重试：%s", str(exc)[:160]
                    )
            await asyncio.sleep(1 if advanced else 60)

    @HookHandler("jargon.extract.before_persist", name="remember_jargon_origins", mode=HookMode.OBSERVE,
                 order=HookOrder.NORMAL, timeout_ms=3000)
    async def remember_jargon_origins(self, session_id, entries, **kwargs):
        if await self.store.rows("SELECT VALUE session_id FROM type::record('qq_private_peer',$scope);", scope=session_id):
            await native_jargon.capture(self.store, session_id, entries)

    async def maintain(self):
        while True:
            try:
                n = await self.store.sync(self.source)
                if not n and time.monotonic() >= self.jargon_poll:
                    self.jargon_poll = time.monotonic() + 60
                    try:
                        async with self.store.graph_lock:
                            changed = await native_jargon.sync(self.store, self.source)
                        if changed:
                            self.store.activity.changed()
                            self.ctx.logger.info("原生黑话同步到记忆链：%d 条词义有变更", changed)
                    except Exception:
                        self.ctx.logger.warning("原生黑话同步待重试", exc_info=True)
                if time.monotonic() - self.job_poll >= 60:
                    await qq_identity.sync_peers(
                        self.store,
                        await self.ctx.chat.get_private_streams(platform="qq"),
                    )
                    async with self.ledger_lock:
                        if await song_ledger.sync_jobs(self.store, self.jobs):
                            self.store.activity.changed()
                    self.job_poll = time.monotonic()
                await acquaintance.sync(self.store)
                if n:
                    self.store.activity.changed()
                    await asyncio.sleep(0.1)
                    continue
                await asyncio.sleep(12)
            except Exception as exc:
                self.ctx.logger.warning("记忆同步暂停，将重试：%s", type(exc).__name__)
                await asyncio.sleep(90)

    async def organize_events(self):
        while True:
            try:
                scopes = await self.store.rows(
                    "SELECT scope,count() AS n FROM utterance GROUP BY scope ORDER BY n DESC;"
                )

                async def organize(scope):
                    try:
                        indexed = await conversation_events.advance(
                            self.store, scope, self.generate, self.owner_id
                        )
                        if indexed:
                            return True
                        try:
                            async with self.store.graph_lock:
                                if await history_links.review(
                                    self.store, scope, self.generate
                                ):
                                    return True
                        except Exception as exc:
                            self.ctx.logger.warning(
                                "历史原话连线待重试：%s", type(exc).__name__
                            )
                        if await event_reflection.review(
                            self.store, scope, self.generate
                        ):
                            return True
                        return await style_lesson.review_styles(
                            self.store, scope, self.generate
                        )
                    except Exception as exc:
                        self.ctx.logger.warning(
                            "会话事件整理待重试 %s: %s",
                            type(exc).__name__,
                            str(exc)[:140],
                        )
                        return False

                progress = False
                for i in range(0, len(scopes), 2):
                    results = await asyncio.gather(
                        *(organize(s["scope"]) for s in scopes[i : i + 2])
                    )
                    progress = progress or any(results)
                async with self.store.graph_lock:
                    await style_lesson.index_phrases(self.store)
                    facets = await personality_graph.reconcile(
                        self.store, self.generate
                    )
                if facets or progress:
                    self.store.activity.changed()
                try:
                    await asyncio.wait_for(
                        self.wake_events.wait(), timeout=1 if progress else 25
                    )
                except TimeoutError:
                    pass
                self.wake_events.clear()
            except Exception as exc:
                self.ctx.logger.warning("会话索引读取失败：%s", type(exc).__name__)
                await asyncio.sleep(30)

    async def memory_context(self, session, target_mid=""):
        if not session:
            return None
        streams = await self.ctx.chat.get_private_streams(platform="qq")
        peer = next(
            (
                str(s["user_id"])
                for s in streams
                if s.get("session_id") == session and not s.get("group_id")
            ),
            None,
        )
        if not peer:
            return None
        rows = await self.ctx.message.get_recent(session, limit=10)
        incoming = [
            r
            for r in rows
            if str(
                r.get("message_info", {}).get("user_info", {}).get("user_id")
                or r.get("user_id")
            )
            == peer
        ]
        if not incoming:
            return None
        row = next(
            (
                r
                for r in incoming
                if target_mid and str(r.get("message_id")) == target_mid
            ),
            None,
        ) or max(incoming, key=lambda r: float(r.get("timestamp") or 0))
        text = str(row.get("processed_plain_text") or "")
        if (
            row.get("is_notify")
            or not 0 <= time.time() - float(row.get("timestamp") or 0) <= 300
        ):
            return None
        return streams, row, text

    @Tool(
        "search_memory_chain",
        platforms="qq",
        chat_scope="private",
        visibility="visible",
        description="对方要麦麦回忆、从库里挑例子或核对旧事时，先看本轮已有的记忆依据。依据不足就单独调用本工具，等结果回来再回复。query 填题面、类别或事件线索。",
        parameters=[
            ToolParameterInfo(
                name="query",
                param_type=ToolParamType.STRING,
                description="要找的人物、日期、旧梗或事件关键词",
            ),
            ToolParameterInfo(
                name="source_seq",
                param_type=ToolParamType.INTEGER,
                required=False,
                description="需要原话和细节时填上次结果的依据编号，读取本私聊对应的一轮聊天",
            ),
        ],
    )
    async def search_memory_chain(
        self, query="", stream_id="", chat_id="", user_id="", source_seq=0, **kwargs
    ):
        if not stream_id or stream_id != chat_id or kwargs.get("group_id"):
            return {"content": "当前私聊不可用。"}
        frame = self.grounded_frames.get(stream_id)
        context = await self.memory_context(stream_id, frame["mid"] if frame else "")
        if context and frame and str(context[1].get("message_id")) != frame["mid"]:
            return {"content": "本轮来信已更新，请重新定位后再查询。"}
        if not context:
            return {"content": "当前没有可定位的来信。"}
        streams, row, actual = context
        streams = await qq_identity.enrich(
            self.store, await qq_identity.private_streams(self.store, stream_id)
        )
        if not any(
            s.get("session_id") == stream_id
            and user_id
            and str(s.get("user_id")) == str(user_id)
            for s in streams
        ):
            return {"content": "当前私聊对象未匹配。"}
        trace = {}
        epoch = await edited_recall.version(self.store)
        if epoch or frame and frame.get("graph_epoch"):
            if (
                not frame
                or str(user_id) != frame["peer"]
                or epoch != frame.get("graph_epoch")
            ):
                return {
                    "success": False,
                    "content": "会话或记忆图已更新，请重新发起检索。",
                }
            if source_seq:
                rows = await self.store.rows(
                    "SELECT uid FROM utterance WHERE scope=$s AND seq=$n AND at<$end;",
                    s=stream_id,
                    n=source_seq,
                    end=frame["before"],
                )
                places = await source_locations.node_locations(
                    self.store,
                    frame["source_refs"],
                    ["utterance:" + r["uid"] for r in rows],
                    {stream_id: qq_identity.ref(user_id)},
                    "",
                    frame["before"],
                )
                result, nodes = (
                    json.dumps(places, ensure_ascii=False),
                    [p["节点"] for p in places],
                )
            else:
                result, nodes = await grounded_turn.lookup_evidence(
                    self,
                    stream_id,
                    str(user_id),
                    [{"text": actual}],
                    frame,
                    query or actual,
                )
            self.store.activity.hit(nodes)
            return {
                "content": result,
                "memory_lookup": {
                    "query": query or actual,
                    "message_id": frame["mid"],
                    "node_ids": nodes,
                },
            }
        result = await chain_recall.search(
            self.store,
            streams,
            stream_id,
            self.owner_id,
            actual,
            query or actual,
            float(row["timestamp"]),
            explicit=True,
            source_seq=source_seq,
            generate=self.generate,
            trace=trace,
        )
        frame = self.grounded_frames.get(stream_id)
        if frame and str(row.get("message_id")) == frame["mid"]:
            frame["source_refs"].update(trace.get("source_refs", {}))
            frame["nodes"] = list(dict.fromkeys([*frame["nodes"], *trace["node_ids"]]))[
                -64:
            ]
        self.ctx.logger.info("记忆链工具查询：命中 %d 个图节点", trace["nodes"])
        return {
            "memory_lookup": {
                "query": query or actual,
                "mode": "工具查询",
                "evidence": result,
                "message_id": row.get("message_id"),
                "node_ids": trace["node_ids"],
            },
            "content": result
            or "这次查询暂未找到匹配依据。可以换类别或题干重查；若仍落空，只能说这次没查到。",
        }

    async def hint(self, session, target_mid="", audit=None):
        context = await self.memory_context(session, target_mid)
        if not context:
            return ""
        streams, row, text = context
        key = (session, str(row.get("message_id") or row["timestamp"]), text)
        if key in self.cache:
            hint, receipt = self.cache[key]
            if audit is not None:
                audit["memory_lookup"] = {**receipt, "mode": "复用本轮检索"}
            return hint
        trace = {}
        chain = await chain_recall.search(
            self.store,
            streams,
            session,
            self.owner_id,
            text,
            text,
            float(row["timestamp"]),
            trace=trace,
        )
        parts = [chain] if chain else []
        purpose = intent(text)
        if not purpose and not chain.startswith(
            chain_recall.LABEL + " " + style_lesson.STYLE_LABEL
        ):
            changes = await self.store.rows(
                """SELECT key,end_seq,change.trait AS trait,change.effect AS effect FROM conversation_event
                WHERE scope=$scope AND change.kind='style' AND array::len(change.cues[WHERE string::contains($text,$this)])>0
                ORDER BY end_seq DESC LIMIT 1;""",
                scope=session,
                text=text,
            )
            if changes:
                trace["node_ids"].append("event:" + changes[0].pop("key"))
                parts.append(
                    "与当前聊天对象学过的情境表达："
                    + json.dumps(changes[0], ensure_ascii=False)
                )
        if (
            (purpose in ("quote", "recall") or not purpose)
            and "信息层未查到" not in chain
            and "信息记忆。" not in chain
        ):
            callback = await history_links.recall(
                self.store, session, text, trace["node_ids"]
            )
            if callback:
                parts.append(callback)
        if purpose and (
            purpose in ("choose", "song_status")
            or text.startswith("[回复")
            or not parts
        ):
            quoted = ""
            if text.startswith("[回复"):
                raw = row.get("raw_message") or []
                for part in raw if isinstance(raw, list) else []:
                    if isinstance(part, dict) and part.get("type") == "reply":
                        value = part.get("data")
                        if isinstance(value, dict):
                            value = value.get("target_message_id") or value.get("id")
                        if isinstance(value, (int, str)):
                            quoted = str(value)
                            break
                if not quoted:
                    saved = await self.store.rows(
                        "SELECT VALUE quote_mid FROM utterance WHERE scope=$scope AND mid=$mid LIMIT 1;",
                        scope=session,
                        mid=key[1],
                    )
                    quoted = str(
                        (saved[0] if saved else "") or row.get("reply_to") or ""
                    )
            supplement = await chain_recall.task_evidence(
                self.store, session, purpose, text, quoted, trace["node_ids"]
            )
            if supplement:
                if quoted:
                    parts.insert(0, supplement)
                else:
                    parts.append(supplement)
        if len(self.cache) >= 128:
            self.cache.pop(next(iter(self.cache)))
        hint = "\n".join(parts)
        if not parts and (purpose == "recall" or "记忆库" in text):
            hint = (
                chain_recall.LABEL
                + " 本轮自动检索暂未找到匹配依据。只能判断本次查询的结果；常识答案须与查到的记忆区分。"
            )
        self.ctx.logger.info(
            "记忆链主动检索 %s；命中 %d 个图节点；上下文 %d 字",
            "有依据" if parts else "未命中",
            trace["nodes"],
            len(hint),
        )
        receipt = {
            "query": text,
            "message_id": key[1],
            "mode": "自动检索",
            "evidence": "\n".join(parts),
            "node_ids": list(dict.fromkeys(trace["node_ids"])),
        }
        self.cache[key] = (hint, receipt)
        if audit is not None:
            audit["memory_lookup"] = receipt
        return hint

    @HookHandler(
        "maisaka.planner.before_request",
        name="memory_weave_plan",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        timeout_ms=4000,
    )
    async def plan(self, **kw):
        audit = {}
        hint = await self.hint(kw.get("session_id"), audit=audit)
        if not hint:
            return {"action": "continue", "custom_result": audit}
        item = {
            "item_type": "UserMessageItem",
            "meta": {
                "item_id": uuid.uuid4().hex,
                "logical_turn_id": None,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
            "parts": [{"type": "text", "text": hint}],
        }
        return {
            "action": "continue",
            "custom_result": audit,
            "modified_kwargs": {**kw, "items": [*kw["items"], item]},
        }


def create_plugin():
    return MemoryWeave()
