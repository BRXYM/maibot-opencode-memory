"""SurrealDB audio knowledge: songs, recordings, and their local file locations."""

from functools import lru_cache
from pathlib import Path, PureWindowsPath
import hashlib
import re

from .memory import key

SCHEMA = """
DEFINE TABLE IF NOT EXISTS audio_track SCHEMALESS;
DEFINE TABLE IF NOT EXISTS audio_recording SCHEMALESS;
DEFINE TABLE IF NOT EXISTS local_file SCHEMALESS;
DEFINE TABLE IF NOT EXISTS track_recording TYPE RELATION IN audio_track OUT audio_recording SCHEMALESS;
DEFINE TABLE IF NOT EXISTS recording_file TYPE RELATION IN audio_recording OUT local_file SCHEMALESS;
DEFINE TABLE IF NOT EXISTS generated_audio TYPE RELATION IN sing_job OUT audio_recording SCHEMALESS;
"""

FORMATS = {".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".opus"}


@lru_cache(maxsize=512)
def _digest(path, size, modified_ns, inode):
    """The stat fields invalidate the digest cache when an artifact is replaced."""
    with path.open("rb") as audio:
        return hashlib.file_digest(audio, "sha256").hexdigest()


def pointer(root, result):
    raw = result.get("audio_path")
    if not isinstance(raw, str) or not raw or result.get("status") != "success":
        return None
    root = root.resolve()
    # Old manifests may still name the previous Windows drive after moving the suite.
    recorded = PureWindowsPath(raw)
    if recorded.is_absolute() or Path(raw).is_absolute():
        # Resolve only below the current job; old absolute paths are provenance,
        # not permission to access an unrelated filesystem or network location.
        index = next(
            (
                i
                for i in reversed(range(len(recorded.parts)))
                if recorded.parts[i].casefold() == root.name.casefold()
            ),
            None,
        )
        if index is None:
            return None
        relative_parts = recorded.parts[index + 1 :]
    else:
        relative_parts = recorded.parts
    path = (root / Path(*relative_parts)).resolve()
    if not path.is_relative_to(root) or path.suffix.casefold() not in FORMATS:
        return None
    relative = path.relative_to(root).as_posix()
    declared = str(result.get("audio_sha256") or "").lower()
    if not re.fullmatch("[0-9a-f]{64}", declared):
        declared = ""
    present = path.is_file()
    observed = ""
    if present:
        stat = path.stat()
        observed = _digest(path, stat.st_size, stat.st_mtime_ns, stat.st_ino)
    recording = declared or observed or "job-" + key(root.name, relative)
    audio = dict(
        recording=recording,
        file=key(root.name, relative),
        path=str(path),
        relative=relative,
        filename=path.name,
        present=present,
        integrity=(
            "missing"
            if not present
            else "mismatch"
            if declared and declared != observed
            else "verified"
        ),
        format=path.suffix[1:].lower(),
    )
    if result.get("seconds") is not None:
        audio["seconds"] = result["seconds"]
    return audio


UPSERT = """
LET $j=type::record('sing_job',$r.key);
DELETE type::record('generated_audio',$r.key);
IF $r.audio != NONE AND $r.audio != NULL {
    LET $a=type::record('audio_recording',$r.audio.recording);
    LET $t=type::record('audio_track',$r.track);
    LET $f=type::record('local_file',$r.audio.file);
    UPSERT $t SET title=$r.song;
    UPSERT $a SET key=$r.audio.recording,seconds=$r.audio.seconds,format=$r.audio.format;
    UPSERT $f SET key=$r.audio.file,path=$r.audio.path,filename=$r.audio.filename,
        present=$r.audio.present,integrity=$r.audio.integrity;
    LET $tr=type::record('track_recording',[$r.track,$r.audio.recording]);
    IF !record::exists($tr) { RELATE $t->track_recording->$a SET id=$tr; };
    LET $rf=type::record('recording_file',[$r.audio.recording,$r.audio.file]);
    IF !record::exists($rf) { RELATE $a->recording_file->$f SET id=$rf; };
    RELATE $j->generated_audio->$a SET id=type::record('generated_audio',$r.key),track=$t,file=$f;
};
"""

# An updated job can change title, version, or output path. Remove an old
# relationship only when no other job still supports that exact pair.
PRUNE = """
FOR $e IN (SELECT id,in,out FROM track_recording) {
    IF array::len((SELECT VALUE id FROM generated_audio WHERE track=$e.in AND out=$e.out LIMIT 1))=0 {
        DELETE $e.id;
    };
};
FOR $e IN (SELECT id,in,out FROM recording_file) {
    IF array::len((SELECT VALUE id FROM generated_audio WHERE out=$e.in AND file=$e.out LIMIT 1))=0 {
        DELETE $e.id;
    };
};
"""


async def lookup(store, scope, query):
    if not scope:
        return []
    return await store.rows(
        """SELECT in.key AS job,in.track AS track,track.title AS song,in.created AS created,in.delivery AS delivery,
        file.key AS file_key,file.path AS path,file.present AS present,file.integrity AS integrity,
        out.key AS recording,out.seconds AS seconds FROM generated_audio
        WHERE in.scope=$scope AND in.parent='' AND ($term='' OR string::contains($term,track.title) OR string::contains(track.title,$term))
        ORDER BY created DESC LIMIT 10;""",
        scope=scope,
        term=query,
    )


async def graph(store):
    rows = await store.rows("""SELECT in.key AS job,track.title AS song,in.track AS track,
        in.scope AS scope,in.trigger AS trigger,in.delivery AS delivery,file.key AS file,file.filename AS filename,
        file.path AS path,file.integrity AS integrity,out.key AS recording,
        out.seconds AS seconds,out.format AS format FROM generated_audio ORDER BY job;""")
    words = {}
    relations = {}

    def word(node, label, meta, text):
        words[node] = dict(
            type="knowledge_word", id=node, label=label, meta=meta, text=text
        )

    def relation(a, b, label):
        node = "asset-edge:" + key(a, b, label)
        relations[node] = dict(type="knowledge_edge", id=node, a=a, b=b, label=label)

    deliveries = {}
    for r in rows:
        deliveries.setdefault(r["recording"], set()).add(r.get("delivery"))
    for r in rows:
        song = "audio-track:" + r["track"]
        recording = "audio:" + r["recording"]
        file = "file:" + r["file"]
        word(song, r["song"], "曲目", r["song"])
        seconds = r.get("seconds")
        minutes, remainder = (
            divmod(round(seconds * 100), 6000)
            if isinstance(seconds, (float, int)) and seconds >= 0
            else (None, None)
        )
        duration = (
            f"{minutes}:{remainder // 100:02}.{remainder % 100:02}"
            if minutes is not None
            else "时长未知"
        )
        states = deliveries[r["recording"]]
        status = (
            "有发送成功回执"
            if "sent" in states
            else ("发送失败" if states == {"failed"} else "暂无成功回执")
        )
        word(
            recording,
            f"{r['song']} · {duration}",
            "音频录音",
            f"{r['format'].upper()} · {duration} · {status}",
        )
        state = {
            "missing": "（最近归档时文件缺失）",
            "mismatch": "（文件内容与生成回执不符）",
        }.get(r["integrity"], "")
        word(file, r["filename"], "本地文件", r["path"] + state)
        words[file].update(path=r["path"], integrity=r["integrity"])
        relation(song, recording, "曲目录音")
        relation(recording, file, "存储位置")
    return [*words.values(), *relations.values()], rows


async def read_node(store, scope, node):
    """Open only audio relationships supported by jobs in the requesting private session."""
    kind, _, ident = node.partition(":")
    selectors = {
        "audio-track": "in.track=$id",
        "audio": "out.key=$id",
        "file": "file.key=$id",
        "sing_job": "in.key=$id",
    }
    if not scope or not ident or kind not in selectors:
        return "", []
    rows = await store.rows(
        """SELECT in.key AS job, in.track AS track, track.title AS song, file.key AS file_key,
        file.path AS path, file.present AS present, file.integrity AS integrity, out.key AS recording,
        out.seconds AS seconds, out.format AS format, in.created AS created, in.delivery AS delivery
        FROM generated_audio WHERE in.scope=$scope AND """
        + selectors[kind]
        + " ORDER BY created DESC LIMIT 12;",
        scope=scope,
        id=ident,
    )
    if not rows:
        return "", []
    links = []
    evidence = []
    for r in rows:
        if kind == "sing_job":
            links.append("audio:" + r["recording"])
            evidence.append(
                r["song"] + " · " + r["format"].upper() + " · " + r["delivery"]
            )
        elif kind == "audio-track":
            links.append("audio:" + r["recording"])
            evidence.append(
                r["song"]
                + " · "
                + r["format"].upper()
                + " · 版本 "
                + r["recording"][:12]
            )
        elif kind == "audio":
            links.extend(
                [
                    "audio-track:" + r["track"],
                    "file:" + r["file_key"],
                    "sing_job:" + r["job"],
                ]
            )
            seconds = r.get("seconds", "未知")
            evidence.append(
                f"{r['song']} · {r['format'].upper()} · {seconds} 秒 · 投递 {r['delivery']}"
            )
        else:
            links.append("audio:" + r["recording"])
            evidence.append(f"{r['path']} · 最近归档校验 {r['integrity']}")
    return "\n".join(dict.fromkeys(evidence)), list(dict.fromkeys(links))
