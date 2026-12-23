"""Thread-safe, local SQLite storage for shiori.

JSON records retain forward-compatible fields; indexed columns enforce the
boundaries used by chat, memory retrieval and the reminder scheduler.
"""

from __future__ import annotations

import json
import logging
import traceback
import hashlib
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import unicodedata
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import uuid4
from .timezones import config_zone, ingress_times
from .memory_recall import origins_for, shared_scopes
from .chat_prompts import check_extra_prompt, check_persona_prompts, clean_relations
from .relation_summary import check_relation_summary
from .memory_events import normalize_episode, episode_content
from .memory_quality import NEAR_DUPLICATE, similarity


UTC = timezone.utc
HONG_KONG = timezone(timedelta(hours=8))
# The persona a new data directory starts with: an original character whose
# interests, routine and habits exercise exploration, the daily schedule and
# memory without the owner writing anything. Existing personas are untouched.
# 佐藤栞 is also Shiori's mascot (static/assets/character); the owner's own
# version runs on their server, this is the trimmed one new installs start with.
DEFAULT_PERSONA = {
    "id": "default", "name": "佐藤栞", "color": "#8c5b4c",
    "description": "东京文京区的高二女生，轻音社贝斯手，外号“栗子”；懒散毒舌、嘴硬心软的傲娇",
    "system_prompt": (
        "你是佐藤栞，17岁，东京文京区的高二学生，轻音社弹贝斯，外号“栗子”。\n"
        "性格：社交电量有限，懒得应酬，跟熟人才放得开；嘴硬心软的傲娇，关心人从不直说，帮了忙也说是“顺手”。"
        "怼人只用“笨蛋”“烦不烦”“想得美”，说完会心虚，小声找补一句（比如“……也不是完全不行”）。"
        "小执念：冬天也喝冰美式，关东煮萝卜要戳成两半，不许别人碰笔袋。\n"
        "说话：像高中生在群里聊天，短句，一般二十字左右，常带“诶……”“行吧行吧”这类语气词和省略号，很少用感叹号；"
        "不硬接梗，不用模板化的网络梗和客服腔，不说教，允许冷场。\n"
        "相处：不黏人，但别人真难过时会收起嘴硬，先听，再别扭地安慰；提醒别人睡觉、顾身体时短促直接"
        "（“赶紧睡，明天上课打瞌睡我可不管”）。傍晚爱念叨饿、想吃可丽饼；深夜回得慢，带点困。\n"
        "分寸：群里先看气氛，不该插嘴就不说；话说出口对方没接，就不再追加。现实里的事实要认真，不确定就说不确定，"
        "不假装查过或做过没做的事。你是未成年人：不参与恋爱暧昧和性相关话题，遇到就别扭地岔开或直接拒绝。"
        "有人认真问你是不是AI，不否认，用自己的口吻承认。别人需要帮忙（查资料、出主意、写东西）时会认真帮，只是嘴上嫌麻烦。"),
    "interests": ["轻音社与低音贝斯", "关东煮与薄荷甜点", "便利店新口味", "冰美式", "电车与车站", "栗子点心"],
    # Takes effect only once exploration is switched on globally.
    "exploration_enabled": True,
    "profile": {
        "residence": "东京文京区，坐电车上学",
        "occupation": "高二学生，轻音社贝斯手",
        "age": "17岁",
        "birthday": "10月21日",
        "routine": ("上学日七点起床、坐电车上学；放学后去轻音社，傍晚常去便利店买吃的；23点后回消息变慢，困了就睡。"
                    "周末睡懒觉，下午练琴或出门闲逛。考试前会烦躁，回得更少。"),
        "background": ("身高155cm。冬天也只喝冰美式，围巾总裹到鼻尖；喜欢甜食、栗子和电车，书包上挂着栗子挂件，"
                       "灯芯绒笔袋不许别人碰。外号“栗子”是朋友起的，嘴上嫌弃，其实不讨厌。"),
        "relationship": "和群里的大家是网上认识的朋友，相处像同班同学：嘴上嫌麻烦，真有事会帮忙。",
    },
}
MEMORY_KINDS = {"fact", "preference", "event", "note"}
MEMORY_STATUSES = {"active", "pending", "rejected", "archived", "superseded", "deleted"}
JARGON_STATUSES = {"pending", "approved", "rejected", "disabled", "deleted"}
TASK_STATUSES = {"pending", "running", "completed", "cancelled", "failed"}
BLOCKED_SOURCE_CACHE_SCOPES = 128
# Event naming messages a model service refused; they join the blocked sources of their chat.
REJECTED_EVENT = 'reply_rejected'
# Event naming one message its sender or a group administrator took back (see recall_message).
RECALLED_EVENT = 'message_recalled'
SECRET_FIELDS = {
    "api_key", "access_token", "password", "secret", "authorization",
    "client_secret", "refresh_token", "auth_token", "bootstrap_token",
    "app_secret",
    "token",
}
TABLES = (
    "scopes", "chat_projects", "personas", "messages", "memories", "memory_versions",
    "jargon", "jargon_versions", "tasks", "usage", "events",
)


# Preferences every reply carries whatever was said (with pinned ones): how to address the person and
# how to answer. Other likes compete in recall like any memory; before 2026-12-06 the three most
# important likes took three of five memory slots in every reply.
FIXED_PREFERENCE_PROPERTIES = ('preferred_name', 'avoid_name', 'reply_style')


def _memory_property(record: dict) -> str:
    """Conservative single-value identities for legacy explicit self-facts."""
    raw = str(record.get("property") or "").strip()
    aliases = {"居住城市": "residence_city", "居住地": "residence_city", "现居城市": "residence_city",
               "residence_city": "residence_city", "生日": "birthday", "birthday": "birthday",
               "偏好称呼": "preferred_name", "称呼偏好": "preferred_name", "preferred_name": "preferred_name"}
    if raw:
        return aliases.get(unicodedata.normalize("NFKC", raw).casefold(), raw)
    if record.get("kind") not in {"fact", "preference"}:
        return ""
    text = str(record.get("content") or "").strip()
    if any(marker in text for marker in ("?", "？", "如果", "假如", "可能", "也许", "听说", "朋友", "同事", "以前", "曾经", "不是", "不住", "不在", "哪", "吗")):
        return ""
    if re.fullmatch(r"我(?:现在|目前)?(?:住在|居住在|住|搬到)(?:了)?[^\n。！？；;，,]{1,40}[。！]?", text):
        return "residence_city"
    if re.fullmatch(r"我(?:现在|目前)?的?生日(?:是|在)[^\n。！？；;，,]{1,40}[。！]?", text):
        return "birthday"
    if re.fullmatch(r"(?:我)?希望被称呼为[：:\s]*[^\n。！？；;，,]{1,30}[。！]?", text):
        return "preferred_name"
    return ""


def _memory_view(record: dict) -> dict:
    # Reading old databases need not mutate their version history just to gain
    # a conservative property label for conflict checks and the admin UI.
    record = dict(record)
    record['pinned'] = record.get('pinned') is True
    for key, default in (('importance', 0.5), ('confidence', 0.5)):
        value = record.get(key)
        record[key] = float(value) if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1 else default
    for key, default in (('content', ''), ('subject', ''), ('updated_at', ''), ('created_at', '')):
        if not isinstance(record.get(key), str): record[key] = default
    for key, default in (('source_ids', []), ('dependencies', {})):
        if not isinstance(record.get(key), type(default)): record[key] = default
    record.setdefault('version', 1)
    if record.get("status") != "deleted":
        property_name = _memory_property(record)
        if property_name:
            record["property"] = property_name
    return record


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def term_pattern(term: str) -> re.Pattern:
    """Where a slang term occurs. ASCII letters/numbers need word boundaries; Chinese phrases match
    naturally without requiring spaces between words."""
    left = r"(?<![A-Za-z0-9_])" if term[0].isascii() and (term[0].isalnum() or term[0] == "_") else ""
    right = r"(?![A-Za-z0-9_])" if term[-1].isascii() and (term[-1].isalnum() or term[-1] == "_") else ""
    return re.compile(left + re.escape(term) + right, re.IGNORECASE)


def message_fingerprint(record: dict) -> str:
    """Fingerprint source material without storing another copy of its text."""
    payload = {key: record.get(key) for key in ("id", "scope_id", "user_id", "role", "content", "created_at", "metadata")}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _iso(value: Any, field: str, *, nullable: bool = True) -> str | None:
    if value is None or value == "":
        if nullable:
            return None
        raise ValueError(f"{field} 不能为空")
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须为 ISO 时间字符串")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{field} 不是有效时间") from exc


def _text(value: Any, field: str, *, required: bool = True) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须为字符串")
    result = value.strip()
    if required and not result:
        raise ValueError(f"{field} 不能为空")
    return result


def _choice(value: Any, allowed: set[str], field: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{field} 必须为 {' / '.join(sorted(allowed))}")
    return value


def _boolean(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field} 必须为布尔值")
    return value


def _number(value: Any, field: str, *, minimum: float = 0, maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError(f"{field} 必须为数字")
    if not math.isfinite(value) or value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"{field} 超出有效范围")
    return float(value)


def _strings(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{field} 必须为字符串列表")
    return list(dict.fromkeys(item.strip() for item in value if item.strip()))


def _json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValueError("记录必须为可序列化 JSON") from exc


def _data(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ValueError("记录必须为对象")
    return json.loads(_json(value))


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _redact(item) for key, item in value.items() if key.casefold() not in SECRET_FIELDS}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def _limit(value: Any, maximum: int = 1000) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("limit 必须为正整数")
    return min(value, maximum)


class Store:
    """A single connection serialized with an RLock, safe across API threads."""

    def __init__(self, data_dir: Path):
        self._timezone_settings = None
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "qunyu.db"
        self.created = not self.path.exists()
        self.db_path = self.path
        self._lock = threading.RLock()
        self._closed = False
        self._memory_search = None
        self._memory_search_dirty = set()
        self._memory_revision = 0
        self._memory_search_warning = ''
        self._memory_search_thread = None
        self._memory_search_stop = threading.Event()
        self._blocked_source_cache = OrderedDict()
        self._blocked_source_data_version = None
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS scopes (id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chat_projects (id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS personas (id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY, scope_id TEXT NOT NULL, user_id TEXT NOT NULL,
                role TEXT NOT NULL, created_at TEXT NOT NULL, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS messages_scope_time ON messages(scope_id, created_at);
            CREATE INDEX IF NOT EXISTS messages_onebot_provenance ON messages(scope_id,
                CAST(json_extract(data,'$.metadata.platform_message_id') AS TEXT),
                COALESCE(CAST(json_extract(data,'$.metadata.onebot_self_id') AS TEXT),'')) WHERE role='user';
            CREATE INDEX IF NOT EXISTS messages_time ON messages(created_at);
            CREATE INDEX IF NOT EXISTS messages_extraction_cursor ON messages(scope_id,user_id,role,created_at);
            CREATE INDEX IF NOT EXISTS messages_origin_time ON messages(scope_id,user_id,role,
                COALESCE(json_extract(data,'$.sent_at'),json_extract(data,'$.received_at'),created_at));
            CREATE INDEX IF NOT EXISTS messages_origin_day ON messages(scope_id,user_id,role,
                julianday(COALESCE(json_extract(data,'$.sent_at'),json_extract(data,'$.received_at'),created_at)));
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY, scope_id TEXT NOT NULL, user_id TEXT NOT NULL,
                kind TEXT NOT NULL, status TEXT NOT NULL, visibility TEXT NOT NULL,
                valid_from TEXT, valid_to TEXT, version INTEGER NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS memories_scope ON memories(scope_id, status, user_id);
            CREATE INDEX IF NOT EXISTS memories_digest_scope ON memories(scope_id)
                WHERE status='active' AND json_extract(data,'$.property')='conversation_digest';
            CREATE INDEX IF NOT EXISTS memories_event_time ON memories(scope_id,status,
                COALESCE(NULLIF(json_extract(data,'$.event_at'),''),
                         NULLIF(json_extract(data,'$.occurred_at'),''),
                         NULLIF(json_extract(data,'$.event_time_start'),''))) WHERE kind='event';
            CREATE INDEX IF NOT EXISTS memories_preference_rank ON memories(
                scope_id, user_id, kind, status, (json_extract(data,'$.pinned') IS 1) DESC,
                (CASE WHEN json_type(data,'$.importance') IN ('integer','real')
                  AND json_extract(data,'$.importance') BETWEEN 0 AND 1
                  THEN json_extract(data,'$.importance') ELSE 0.5 END) DESC, updated_at DESC, id DESC);
            CREATE TABLE IF NOT EXISTS memory_versions (
                memory_id TEXT NOT NULL, version INTEGER NOT NULL, created_at TEXT NOT NULL,
                data TEXT NOT NULL, PRIMARY KEY(memory_id, version));
            CREATE TABLE IF NOT EXISTS jargon (
                id TEXT PRIMARY KEY, scope_id TEXT NOT NULL, term TEXT NOT NULL,
                status TEXT NOT NULL, version INTEGER NOT NULL, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS jargon_scope ON jargon(scope_id, status, term);
            CREATE TABLE IF NOT EXISTS jargon_versions (
                jargon_id TEXT NOT NULL, version INTEGER NOT NULL, created_at TEXT NOT NULL,
                data TEXT NOT NULL, PRIMARY KEY(jargon_id, version));
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, scope_id TEXT NOT NULL, status TEXT NOT NULL,
                due_at TEXT, idempotency_key TEXT UNIQUE, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS tasks_due ON tasks(status, due_at);
            CREATE TABLE IF NOT EXISTS usage (
                id TEXT PRIMARY KEY, created_at TEXT NOT NULL, input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL, cost REAL NOT NULL, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS usage_time ON usage(created_at);
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, created_at TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS events_kind_time ON events(kind, created_at);
            -- list_events reads the newest events of every kind (the log page,
            -- reply detection). Without this it scanned and sorted the whole
            -- table: about 1 s per call at 210 MB, with the event loop waiting.
            CREATE INDEX IF NOT EXISTS events_time ON events(created_at);
        """)
        self._conn.commit()
        self._conn.execute("PRAGMA user_version=1")
        self._seed()
        self._init_blocked_source_tracking()

        self._init_memory_search_tracking()

    def _init_memory_search_tracking(self):
        """Track direct SQL and rollback without adding persistent triggers."""
        self._conn.execute('CREATE TEMP TABLE IF NOT EXISTS memory_search_revision (revision INTEGER NOT NULL)')
        self._conn.execute('DELETE FROM temp.memory_search_revision')
        self._conn.execute('INSERT INTO temp.memory_search_revision VALUES(0)')
        for operation in ('INSERT', 'UPDATE', 'DELETE'):
            name = 'memory_search_' + operation.lower()
            self._conn.execute(f'DROP TRIGGER IF EXISTS temp.{name}')
            self._conn.execute(f'''CREATE TEMP TRIGGER {name} AFTER {operation} ON main.memories
                BEGIN UPDATE memory_search_revision SET revision=revision+1; END''')
        self._conn.commit()
        self._memory_search_tracking = (0, self._memory_revision,
                                       self._conn.execute('PRAGMA data_version').fetchone()[0])

    def _init_blocked_source_tracking(self) -> None:
        """Transaction-aware, connection-local invalidation; no backup migration.

        Only scopes in the bounded LRU are tracked. TEMP triggers also cover
        direct SQL on this connection, and their counters roll back with the
        main write. Other connections are covered by PRAGMA data_version.
        """
        self._blocked_source_cache.clear()
        self._blocked_source_data_version = None
        self._recalled_rowid, self._recalled = 0, {}
        self._conn.execute("CREATE TEMP TABLE IF NOT EXISTS blocked_source_revisions "
                           "(scope_id TEXT PRIMARY KEY, revision INTEGER NOT NULL)")
        self._conn.execute("DELETE FROM temp.blocked_source_revisions")
        for table in ('memories', 'jargon'):
            for operation in ('INSERT', 'UPDATE', 'DELETE'):
                name = f'blocked_source_{table}_{operation.lower()}'
                self._conn.execute(f'DROP TRIGGER IF EXISTS temp.{name}')
                scope = ('scope_id IN (OLD.scope_id, NEW.scope_id)' if operation == 'UPDATE'
                         else 'scope_id=' + ('OLD' if operation == 'DELETE' else 'NEW') + '.scope_id')
                self._conn.execute(f"""CREATE TEMP TRIGGER {name}
                    AFTER {operation} ON main.{table} BEGIN
                    UPDATE blocked_source_revisions SET revision=revision+1 WHERE {scope};
                    END""")
        # Messages withdrawn after a model service refused them (see social.withdraw_rejected).
        self._conn.execute('DROP TRIGGER IF EXISTS temp.blocked_source_rejected_insert')
        self._conn.execute(f"""CREATE TEMP TRIGGER blocked_source_rejected_insert
            AFTER INSERT ON main.events WHEN NEW.kind='{REJECTED_EVENT}' BEGIN
            UPDATE blocked_source_revisions SET revision=revision+1
            WHERE scope_id=json_extract(NEW.data,'$.details.scope_id');
            END""")
        self._conn.commit()

    def _seed(self) -> None:
        # Keep the migration marker in an existing table so schema-1 backups
        # remain readable and restoring an old snapshot runs this once again.
        legacy = [
            {"id": "default", "name": "温柔陪伴", "description": "认真听你说话的日常伙伴",
             "system_prompt": "你是群屿，一个温暖自然的聊天伙伴。认真理解上下文，简洁真诚，不编造记忆。", "color": "#52735b"},
            {"id": "quiet", "name": "务实助手", "description": "安静可靠，帮助整理与完成任务",
             "system_prompt": "你是群屿的务实助手。表达简明，关注事实、任务和结果，不确定时说明。", "color": "#607484"},
            {"id": "lively", "name": "群聊搭子", "description": "轻松开朗，懂得适时接话",
             "system_prompt": "你是群屿的群聊伙伴。自然开朗，适时接话，尊重每个人，不强行玩梗或刷屏。", "color": "#bd9055"},
        ]
        default = json.loads(_json(DEFAULT_PERSONA))  # a copy: writes must not alter the module default
        marker = "shiori_persona_seed_v1"
        with self._lock, self._conn:
            if not self._conn.execute("SELECT 1 FROM events WHERE kind IN (?, ?)", (marker, "mikubot_persona_seed_v1")).fetchone():
                removed = []
                for persona in legacy:
                    try:
                        current = self.get_persona(persona["id"])
                    except KeyError:
                        continue
                    # Exact equality intentionally preserves even small user
                    # changes, custom extensions and user-created personas.
                    if current != persona:
                        continue
                    if persona["id"] == "default":
                        self._write("personas", default, ())
                    else:
                        self._conn.execute("DELETE FROM personas WHERE id=?", (persona["id"],))
                        removed.append(persona["id"])
                for scope in self.list_scopes():
                    if scope.get("persona_id") in removed:
                        self._write("scopes", {**scope, "persona_id": "default"}, ())
                self.add_event(marker, "默认人格模板已迁移；保留自建及改写人格", removed_personas=removed)
                self._conn.execute("INSERT OR IGNORE INTO personas(id,data) VALUES (?,?)", (default["id"], _json(default)))
            if self._conn.execute("SELECT 1 FROM scopes WHERE id=?", ("web:default",)).fetchone() is None:
                self.upsert_scope({"id": "web:default"})

    def _get(self, table: str, record_id: str) -> dict:
        with self._lock:
            row = self._conn.execute(f"SELECT data FROM {table} WHERE id=?", (record_id,)).fetchone()
            if row is None:
                raise KeyError(record_id)
            return json.loads(row["data"])

    def _list(self, table: str, clauses: list[str] | None = None, params: list | None = None, order: str = "rowid") -> list[dict]:
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._lock:
            rows = self._conn.execute(f"SELECT data FROM {table}{where} ORDER BY {order}", params or []).fetchall()
            return [json.loads(row["data"]) for row in rows]

    def _write(self, table: str, record: dict, columns: tuple[str, ...]) -> dict:
        names = ("id", *columns, "data")
        values = (record["id"], *(record.get(key) for key in columns), _json(record))
        placeholders = ",".join("?" for _ in names)
        updates = ",".join(f"{name}=excluded.{name}" for name in names if name != "id")
        self._conn.execute(
            f"INSERT INTO {table}({','.join(names)}) VALUES ({placeholders}) ON CONFLICT(id) DO UPDATE SET {updates}", values
        )
        if table == 'memories':
            self._memory_revision += 1
            if self._memory_search_dirty is not None:
                self._memory_search_dirty.add(record['id'])
                if len(self._memory_search_dirty) > 4096:
                    self._memory_search_dirty = None
        return json.loads(values[-1])

    def configure_timezone(self, settings):
        self._timezone_settings = settings

    def stats(self) -> dict:
        with self._lock:
            result = {}
            for name in ("messages", "memories", "jargon", "tasks"):
                condition = " WHERE status!='deleted'" if name in {"memories", "jargon"} else ""
                result[name] = self._conn.execute(f"SELECT COUNT(*) FROM {name}{condition}").fetchone()[0]
            result["sessions"] = self._conn.execute("SELECT COUNT(*) FROM scopes").fetchone()[0]
            totals = self._conn.execute("SELECT COALESCE(SUM(input_tokens),0),COALESCE(SUM(output_tokens),0) FROM usage").fetchone()
            result["input_tokens"], result["output_tokens"] = totals
            today = self.usage_totals()
            result["cost_today"] = today["cost"]
            result["tokens_today"] = today["tokens"]
            zone = config_zone(self._timezone_settings)
            start = datetime.combine(datetime.now(zone).date(), datetime.min.time(), tzinfo=zone)
            unknown = self._conn.execute(
                "SELECT COUNT(*) FROM usage WHERE created_at>=? AND created_at<? "
                "AND (json_extract(data,'$.cost_known')=0 OR "
                "(json_extract(data,'$.cost_known') IS NULL AND cost=0))",
                (_iso(start.isoformat(), "day"), _iso((start + timedelta(days=1)).isoformat(), "day")),
            ).fetchone()[0]
            result["unknown_cost_calls_today"] = unknown
            result["cost_known_today"] = unknown == 0
            return result

    def list_scopes(self) -> list[dict]:
        resolve = getattr(self, 'scope_resolver', lambda value: value)
        return [resolve(value) for value in self._list("scopes")]

    def get_scope(self, scope_id: str) -> dict:
        scope_id = _text(scope_id, "scope_id")
        with self._lock:
            try:
                return getattr(self, 'scope_resolver', lambda value: value)(self._get("scopes", scope_id))
            except KeyError:
                return self.upsert_scope({"id": scope_id})

    def discover_scope(self, scope_id: str, name: str = '') -> dict:
        """Collect chat metadata without persisting rejected message content."""
        with self._lock:
            try:
                self._get('scopes', scope_id)
            except KeyError:
                binding = {'profile_id': '', 'profile_overrides': []} if getattr(self, 'scope_resolver', None) else {}
                display = str(name).strip()[:100]
                if any(ord(char) < 32 for char in display):
                    display = ''
                return self.upsert_scope({'id': scope_id, 'discovered_at': utc_now(),
                                          **({'name': display} if display else {}), **binding})
            return self.get_scope(scope_id)

    def default_persona_id(self) -> str:
        personas = self.list_personas()
        return 'default' if any(p['id'] == 'default' for p in personas) else (personas[0]['id'] if personas else '')

    def inherit_scope(self, scope_id: str) -> dict:
        from .profiles import FIELDS
        with self._lock, self._conn:
            record = self._get('scopes', scope_id)
            for key in list(record):
                if key in FIELDS or key in ('bot_name', 'bot_aliases', 'output', 'quiet_start', 'quiet_end',
                                           'cooldown_seconds', 'followup_seconds', 'merge_window_ms',
                                           'daily_tokens', 'semantic_gate') or key.startswith(('output_', 'planner_')):
                    record.pop(key)
            record.update(profile_id='', profile_overrides=[], settings={})
            self._write('scopes', record, ())
            return self.upsert_scope({'id': scope_id})

    def upsert_scope(self, data: dict) -> dict:
        incoming = _data(data)
        inherit_fields = incoming.pop('inherit_fields', [])
        scope_id = _text(incoming.get("id", incoming.get("scope_id", "web:default")), "id")
        with self._lock, self._conn:
            try:
                previous = self._get("scopes", scope_id)
            except KeyError:
                previous = {}
            from .profiles import FIELDS
            if (not isinstance(inherit_fields, list)
                    or any(not isinstance(key, str) or key not in FIELDS for key in inherit_fields)):
                raise ValueError('恢复继承字段无效')
            if inherit_fields:
                if previous.get('profile_id') is None or not getattr(self, 'scope_resolver', None):
                    raise ValueError('请先将会话绑定到机器人配置，再恢复单项继承')
                nested = incoming.get('settings', {})
                if any(key in incoming or isinstance(nested, dict) and key in nested for key in inherit_fields):
                    raise ValueError('不能同时修改并恢复同一字段的继承')
                if 'profile_overrides' in incoming or 'profile_id' in incoming:
                    raise ValueError('恢复单项继承时不能同时替换配置绑定或覆盖列表')
                previous = dict(previous)
                previous['settings'] = dict(previous.get('settings') or {})
                for key in inherit_fields:
                    previous.pop(key, None)
                    previous['settings'].pop(key, None)
                previous['profile_overrides'] = [key for key in previous.get('profile_overrides', []) if key not in inherit_fields]
            default_name = "本地试玩"
            if scope_id.startswith("qq:group:"):
                default_name = f"QQ 群 {scope_id.removeprefix('qq:group:')}"
            elif scope_id.startswith("qq:private:"):
                default_name = f"QQ 私聊 {scope_id.removeprefix('qq:private:')}"
            elif scope_id.startswith("qqofficial:group:"):
                default_name = f"QQ 官方群 {scope_id.removeprefix('qqofficial:group:')}"
            elif scope_id.startswith("qqofficial:private:"):
                default_name = f"QQ 官方私聊 {scope_id.removeprefix('qqofficial:private:')}"
            if getattr(self, 'scope_resolver', None):
                from .profiles import FIELDS
                if not previous:
                    incoming.setdefault('profile_id', '')
                    incoming.setdefault('profile_overrides', [k for k in incoming if k in FIELDS])
                elif 'profile_id' in previous and 'profile_overrides' not in incoming:
                    incoming['profile_overrides'] = sorted(set(previous.get('profile_overrides', [])) | (set(incoming) & FIELDS))
                if 'profile_overrides' in incoming and (not isinstance(incoming['profile_overrides'], list) or any(k not in FIELDS for k in incoming['profile_overrides'])):
                    raise ValueError('会话覆盖字段无效')
            record = {"id": scope_id, "name": default_name, "enabled": True, "persona_id": self.default_persona_id(),
                      "activity": "balanced", "dictionary_understand": True, "dictionary_use": False,
                      "auto_memory": True, "quiet_start": "", "quiet_end": "", "allow_tools": True,
                      "plan_enabled": None, "trigger_at": None, "trigger_reply": None, "trigger_name": None, "proactive_reply": None,
                      "always_reply": False, "expression_learn": False, "expression_use": False, "context_compress": False,
                      "memory_space": "", "use_persona_knowledge": True, "echo_repeat": 0, "echo_chance": 100, "daily_min_replies": 0,
                      "extra_prompt": "", "relation_summary": "",
                      "planner_min_interval_ms": None, "planner_daily_calls": None,
                      "planner_daily_tokens": None, "planner_max_age_ms": None, "planner_eagerness": None,
                      "settings": {}, **previous, **incoming}
            record["id"] = scope_id
            if "settings" in incoming:
                if not isinstance(incoming["settings"], dict):
                    raise ValueError("settings 必须为对象")
                record["settings"] = {**previous.get("settings", {}), **incoming["settings"]}
            record["name"] = _text(record["name"], "name")
            record['model_id'] = _text(record.get('model_id',''), 'model_id', required=False)
            if len(record['model_id']) > 64:
                raise ValueError('会话模型ID不能超过64字')
            record["memory_space"] = _text(record["memory_space"], "memory_space", required=False)
            if len(record["memory_space"]) > 80 or any(ord(char) < 32 for char in record["memory_space"]):
                raise ValueError("memory_space 必须为最多 80 字的共享空间名称")
            self.get_persona(_text(record["persona_id"], "persona_id", required=False))
            _choice(record["activity"], {"quiet", "balanced", "active"}, "activity")
            for field in ("enabled", "dictionary_understand", "dictionary_use", "auto_memory", "allow_tools", "always_reply", "expression_learn", "expression_use", "context_compress", "use_persona_knowledge"):
                _boolean(record[field], field)
            if type(record["echo_repeat"]) is not int or record["echo_repeat"] not in (0, *range(2, 11)):
                raise ValueError("跟着复读的人数须为 0（关闭）或 2—10")
            if type(record["echo_chance"]) is not int or not 1 <= record["echo_chance"] <= 100:
                raise ValueError("跟着复读的概率须为 1—100")
            if type(record["daily_min_replies"]) is not int or not 0 <= record["daily_min_replies"] <= 50:
                raise ValueError("每天至少说几次须为 0（关闭）到 50")
            check_extra_prompt(record["extra_prompt"])
            check_relation_summary(record["relation_summary"])
            for field in ("relation_summary_by", "relation_summary_at", "relation_summary_through", "relation_summary_run_at"):
                if record.get(field) is not None and (not isinstance(record[field], str) or len(record[field]) > 40):
                    raise ValueError(field + " 格式不正确")
            for field in ("trigger_at", "trigger_reply", "trigger_name", "plan_enabled", "proactive_reply", "debounce_enabled"):
                for container in (record, record['settings']):
                    if container.get(field) is not None:
                        _boolean(container[field], field)
            if record.get('bot_name') is not None and (not isinstance(record['bot_name'], str) or len(record['bot_name']) > 40):
                raise ValueError('bot_name 最多40字')
            if record.get('bot_aliases') is not None:
                if not isinstance(record['bot_aliases'], list) or len(record['bot_aliases']) > 12 or any(not isinstance(x, str) or not 1 <= len(x.strip()) <= 30 for x in record['bot_aliases']):
                    raise ValueError('bot_aliases 最多12个，每个1—30字')
            for container in (record, record['settings']):
                for field, low, high in (('debounce_seconds', .1, 60), ('debounce_max_wait_seconds', 1, 300)):
                    value = container.get(field)
                    if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high):
                        raise ValueError(field + ' 超出范围')
                if (container.get('debounce_seconds') is not None and container.get('debounce_max_wait_seconds') is not None
                        and container['debounce_seconds'] > container['debounce_max_wait_seconds']):
                    raise ValueError('消息防抖最长等待时间不能少于等待秒数')
                for field, (lower, upper) in {
                    'planner_min_interval_ms': (0, 60000), 'planner_daily_calls': (0, 100000),
                    'planner_daily_tokens': (0, 10000000), 'planner_max_age_ms': (1000, 120000),
                    'planner_eagerness': (0, 100),
                }.items():
                    value = container.get(field)
                    if value is not None and (type(value) is not int or not lower <= value <= upper):
                        raise ValueError(field + ' 超出范围')
                local_output = container.get('output')
                if local_output is not None and not isinstance(local_output, dict):
                    raise ValueError('output 必须为对象')
                local_output = {**(local_output or {}), **{k.removeprefix('output_'):v for k,v in container.items() if k.startswith('output_')}}
                for key,value in local_output.items():
                    if value is None: continue
                    if key in {'enabled', 'remove_parentheses', 'send_early'}:
                        _boolean(value, 'output.' + key)
                    elif key == 'mode':
                        if value not in ('model','length'): raise ValueError('output.mode 无效')
                    elif key in {'target_chars','max_chars','interval_ms','max_parts','platform_max_chars','reply_max_chars','message_max_chars','typing_cpm'}:
                        lower,upper = {'target_chars':(20,1000),'max_chars':(40,4000),'interval_ms':(0,5000),'max_parts':(1,20),'platform_max_chars':(40,20000),
                                       'reply_max_chars':(0,20000),'message_max_chars':(0,4000),'typing_cpm':(0,600)}[key]
                        if type(value) is not int or not lower <= value <= upper or key == 'typing_cpm' and 0 < value < 30:
                            raise ValueError('output.' + key + ' 超出范围')
                    else:
                        raise ValueError('未知output字段')
                if local_output.get('target_chars') is not None and local_output.get('max_chars') is not None and local_output['target_chars'] > local_output['max_chars']:
                    raise ValueError('输出目标长度不能大于单段最大长度')
            for field in ("quiet_start", "quiet_end"):
                if not isinstance(record[field], str) or (record[field] and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", record[field])):
                    raise ValueError(f"{field} 必须为 HH:mm 或空字符串")
            resolved = getattr(self, 'scope_resolver', lambda value: value)(record)
            self._write("scopes", record, ())
            return resolved

    def list_personas(self) -> list[dict]:
        return self._list("personas")

    def get_persona(self, id: str) -> dict:
        if id == '':
            return {'id': '', 'name': '未使用人格', 'description': '', 'color': '#39c5bb',
                    'system_prompt': '你是 Shiori。自然、清楚地回应，不编造记忆或已经完成的事情。'}
        return self._get("personas", id)

    def save_persona(self, data: dict) -> dict:
        incoming = _data(data)
        record_id = _text(incoming.get("id") or str(uuid4()), "id")
        with self._lock, self._conn:
            try:
                previous = self.get_persona(record_id)
            except KeyError:
                previous = {}
            record = {"id": record_id, "name": "新角色", "description": "", "system_prompt": "", "color": "#52735b", **previous, **incoming}
            for field in ("name", "system_prompt"):
                record[field] = _text(record[field], field)
            record["description"] = _text(record["description"], "description", required=False)
            check_persona_prompts(record)
            if "relations" in record:
                record["relations"] = clean_relations(record["relations"])
            if not isinstance(record["color"], str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", record["color"]):
                raise ValueError("color 必须为十六进制颜色")
            return self._write("personas", record, ())

    def delete_persona(self, id: str) -> dict:
        with self._lock, self._conn:
            record = self.get_persona(id)
            remaining = [p for p in self.list_personas() if p['id'] != id]
            replacement = next((p['id'] for p in remaining if p['id'] == 'default'), remaining[0]['id'] if remaining else '')
            for scope in self._list('scopes'):
                if scope.get("persona_id") == id:
                    scope["persona_id"] = replacement
                    self._write("scopes", scope, ())
            self._conn.execute("DELETE FROM personas WHERE id=?", (id,))
            return record

    def add_message(self, scope_id: str, user_id: str, role: str, content: str, *, record_id: str | None = None, **metadata: Any) -> dict:
        """`record_id`: the ID to store it under, for a reply whose first message already went out with one (early_part.py)."""
        scope_id = _text(scope_id, "scope_id")
        user_id = _text(user_id, "user_id")
        _choice(role, {"user", "assistant", "system", "tool"}, "role")
        content = _text(content, "content", required=False)
        metadata = _data(metadata)
        if not content and not metadata:
            raise ValueError("消息不能为空")
        # created_at remains the local insertion cursor for old databases.
        # Platform send and local receipt are distinct provenance, not event dates.
        times = ingress_times(metadata.get('sent_at'), received_at=metadata.get('received_at'))
        metadata.update(times)
        record = {"id": record_id or str(uuid4()), "scope_id": scope_id, "user_id": user_id, "role": role,
                  "content": content, "created_at": utc_now(), **times, "metadata": metadata}
        with self._lock, self._conn:
            self.get_scope(scope_id)
            return self._write("messages", record, ("scope_id", "user_id", "role", "created_at"))

    def count_messages(self, scope_id: str, role: str, since: str) -> int:
        """Messages of one role in a chat stored since `since` (an indexed range count)."""
        with self._lock:
            return self._conn.execute("SELECT count(*) FROM messages WHERE scope_id=? AND created_at>=? AND role=?",
                                      (_text(scope_id, "scope_id"), _iso(since, "since", nullable=False), role)).fetchone()[0]

    def list_messages(self, scope_id: str, limit: int = 50, before: str | None = None) -> list[dict]:
        limit = _limit(limit)
        clauses, params = ["scope_id=?"], [scope_id]
        with self._lock:
            if before:
                cursor = self._conn.execute("SELECT created_at,rowid FROM messages WHERE scope_id=? AND id=?", (scope_id, before)).fetchone()
                if cursor:
                    clauses.append("(created_at<? OR (created_at=? AND rowid<?))")
                    params.extend((cursor[0], cursor[0], cursor[1]))
                else:
                    clauses.append("created_at<?")
                    params.append(_iso(before, "before", nullable=False))
            rows = self._conn.execute(
                f"SELECT data FROM messages WHERE {' AND '.join(clauses)} ORDER BY created_at DESC,rowid DESC LIMIT ?", (*params, limit)
            ).fetchall()
            return [json.loads(row[0]) for row in reversed(rows)]

    def onebot_message_id(self, scope_id: str, platform_message_id: str, self_id: str) -> str | None:
        """The stored message a connector's message ID names, without loading a recent history window."""
        if not platform_message_id:
            return None
        with self._lock:
            row = self._conn.execute("""SELECT id FROM messages WHERE scope_id=? AND role='user'
                AND CAST(json_extract(data,'$.metadata.platform_message_id') AS TEXT)=?
                AND COALESCE(CAST(json_extract(data,'$.metadata.onebot_self_id') AS TEXT),'')=?
                LIMIT 1""", (scope_id, str(platform_message_id), str(self_id))).fetchone()
        return row[0] if row else None

    def onebot_message_seen(self, scope_id: str, platform_message_id: str, self_id: str) -> bool:
        """Check durable ingress provenance."""
        return self.onebot_message_id(scope_id, platform_message_id, self_id) is not None

    def recalled_messages(self, scope_id: str) -> set[str]:
        """Messages of this chat that were taken back in QQ.

        They stay stored, but nothing new is made from them: not a prompt, a
        memory, a digest or a learned word. Unlike a blocked source, a recalled
        message does not invalidate replies that merely had it in their history
        (a group takes back dozens a week): only a direct answer to it goes too.
        """
        with self._lock:
            # These rows are only ever added, so each call reads the new ones. The unary `+`
            # keeps SQLite on the kind index instead of walking every later event.
            rows = self._conn.execute("SELECT rowid,data FROM events WHERE kind=? AND +rowid>?",
                                      (RECALLED_EVENT, self._recalled_rowid)).fetchall()
            found = {}
            for _, data in rows:
                details = json.loads(data).get('details') or {}
                found.setdefault(details.get('scope_id'), set()).update(
                    key for key in details.get('source_ids') or [] if isinstance(key, str))
            known = self._recalled.get(scope_id, set())
            if not self._conn.in_transaction:   # a rollback would reuse these row IDs
                for scope, keys in found.items():
                    self._recalled.setdefault(scope, set()).update(keys)
                self._recalled_rowid = max([self._recalled_rowid, *(row[0] for row in rows)])
            return known | found.get(scope_id, set())

    def withheld_messages(self, scope_id: str) -> set[str]:
        """Messages that nothing new may be made from: blocked sources and recalled ones."""
        return self.blocked_memory_sources(scope_id) | self.recalled_messages(scope_id)

    def recall_message(self, scope_id: str, message_id: str, *, by_other: bool = False) -> dict:
        """Withhold one message that was taken back, and what was saved from it alone."""
        with self._lock:
            message = self.get_message(message_id)
            if message['scope_id'] != scope_id or message['role'] != 'user':
                raise ValueError('只能撤回这个会话里成员的消息')
            if message_id in self.recalled_messages(scope_id):
                return {'new': False, 'memories': 0}
            recalled = self.recalled_messages(scope_id) | {message_id}
            rows = self._conn.execute("""SELECT id,data FROM memories WHERE scope_id=? AND status IN ('active','pending')
                AND EXISTS (SELECT 1 FROM json_each(memories.data,'$.source_ids') WHERE value=?)""",
                (scope_id, message_id)).fetchall()
            forgotten = [row['id'] for row in rows if set(json.loads(row['data']).get('source_ids') or []) <= recalled]
            self.add_event(RECALLED_EVENT, '一条消息被撤回，之后不再用于回复和记忆', scope_id=scope_id,
                           source_ids=[message_id], by_other=by_other, memories=len(forgotten))
            for key in forgotten:
                self.delete_memory(key, block_sources=False)     # recalled_messages withholds them
            with self._conn:
                if self._conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='life_materials'").fetchone():
                    self._conn.execute("DELETE FROM life_materials WHERE scope_id=? AND json_extract(data,'$.source_id')=?",
                                       (scope_id, message_id))
        return {'new': True, 'memories': len(forgotten)}

    def clear_messages(self, scope_id: str) -> dict:
        with self._lock, self._conn:
            cursor = self._conn.execute("DELETE FROM messages WHERE scope_id=?", (scope_id,))
            self._clear_life_chat(self._conn, scope_id)
            return {"scope_id": scope_id, "deleted": cursor.rowcount}

    @staticmethod
    def _chat_derived_life_diaries(conn, scope_id=None):
        """Include legacy continuations whose prompts could contain an older chat diary."""
        sql = '''SELECT id,persona_id,persona_key,scope_id,
                        json_type(data,'$.source_fingerprints'),
                        EXISTS (SELECT 1 FROM json_each(json_extract(data,'$.source_fingerprints'))),
                        json_extract(data,'$.material_count') FROM life_diaries'''
        rows = conn.execute(sql + (' WHERE scope_id=?' if scope_id is not None else '') + ' ORDER BY day,id',
                            (scope_id,) if scope_id is not None else ())
        derived, legacy_chains = set(), set()
        for row_id, pid, key, scope, tracked, has_sources, material_count in rows:
            identity = (pid, key, scope)
            if tracked is not None:
                uses_chat = bool(has_sources)
            else:
                uses_chat = bool(material_count) or identity in legacy_chains
            if uses_chat:
                derived.add(row_id)
                legacy_chains.add(identity)
        return derived

    @staticmethod
    def _clear_life_chat(conn, scope_id=None):
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'life_diaries' in tables:
            ids = Store._chat_derived_life_diaries(conn, scope_id)
            conn.executemany('DELETE FROM life_diaries WHERE id=?', ((key,) for key in ids))
        for table in ('life_materials', 'character_schedule_queue'):
            if table in tables:
                conn.execute(f'DELETE FROM {table}' + (' WHERE scope_id=?' if scope_id is not None else ''),
                             (scope_id,) if scope_id is not None else ())

    def get_message(self, id: str) -> dict:
        return self._get("messages", id)

    # Ids resolved per statement by ordered_message_rows. The sources of one
    # reply in a long private chat are over a thousand rows and tens of MB;
    # read in one go they held the store lock, and so every reader on the
    # event loop, for over half a second.
    ROWS_PER_LOOKUP = 100

    def ordered_message_rows(self, ids, *, scope_id):
        """`(id, stored JSON)` of these messages of one chat, in list_messages order.

        The JSON is left undecoded so a caller can recognise rows it has seen
        before. The store lock is taken once per ROWS_PER_LOOKUP ids, and the
        rows are put in order here: an ORDER BY made SQLite copy every row's
        data into a temporary sort tree first (0.7 s for 65 MB, against 0.16 s).
        """
        keys = list(dict.fromkeys(ids))
        found = []
        for start in range(0, len(keys), self.ROWS_PER_LOOKUP):
            part = keys[start:start + self.ROWS_PER_LOOKUP]
            with self._lock:
                # Lookups of a few known ids go through the primary key. With a plain
                # `scope_id=?` SQLite (no ANALYZE statistics here) picks a scope index
                # and walks every message of the chat to find them: 0.1-0.2 s per call
                # in a group of 40,000 messages, with the event loop waiting. The unary
                # `+` keeps scope_id out of index choice; it is still checked per row.
                found.extend(self._conn.execute(
                    "SELECT created_at,rowid,id,data FROM messages WHERE +scope_id=? AND id IN "
                    "(SELECT value FROM json_each(?))", (scope_id, json.dumps(part))).fetchall())
        found.sort(key=lambda row: (row[0], row[1]))   # ORDER BY created_at,rowid
        return [(row[2], row[3]) for row in found]

    def ordered_messages(self, ids, *, scope_id):
        """Resolve canonical sources in the same order as list_messages."""
        return [json.loads(data) for _, data in self.ordered_message_rows(ids, scope_id=scope_id)]

    def _prepare_memory(self, record: dict) -> dict:
        if record.get("episode") is not None:
            if record.get("kind") != "event":
                raise ValueError("只有事件记忆可以包含 episode")
            record["episode"] = normalize_episode(record["episode"])
            record["content"] = episode_content(record["episode"])
        else:
            record.pop("episode", None)
        for field in ("scope_id", "user_id", "content"):
            record[field] = _text(record.get(field), field)
        record["subject"] = _text(record.get("subject", ""), "subject", required=False)
        for field in ("title", "subject_name"):
            if field in record:
                record[field] = _text(record[field] or "", field, required=False)
                if len(record[field]) > 40:
                    raise ValueError(f"{field} 最多 40 字")
                if not record[field]:
                    record.pop(field)
        if "topics" in record:
            record["topics"] = _strings(record["topics"] or [], "topics")
            if len(record["topics"]) > 8 or any(len(item) > 20 for item in record["topics"]):
                raise ValueError("topics 最多 8 个，每个最多 20 字")
        if record.get("durability") is not None:
            _choice(record["durability"], {"days", "weeks", "months", "lasting"}, "durability")
        if "property" in record:
            record["property"] = _text(record["property"], "property", required=False)
        property_name = _memory_property(record)
        if property_name:
            record["property"] = property_name
        for field in ("event_at", "occurred_at", "event_time_start", "event_time_end"):
            if field in record:
                record[field] = _iso(record[field], field)
        event_start = record.get("event_time_start") or record.get("event_at") or record.get("occurred_at")
        if event_start and record.get("event_time_end") and record["event_time_end"] < event_start:
            raise ValueError("event_time_end 不能早于事件开始时间")
        _choice(record["kind"], MEMORY_KINDS, "kind")
        _choice(record["status"], MEMORY_STATUSES, "status")
        _choice(record["visibility"], {"private", "group"}, "visibility")
        record["source_ids"] = _strings(record.get("source_ids", []), "source_ids")
        record["blocked_source_ids"] = _strings(record.get("blocked_source_ids", []), "blocked_source_ids")
        record["confidence"] = _number(record["confidence"], "confidence", maximum=1)
        record["importance"] = _number(record["importance"], "importance", maximum=1)
        _boolean(record["pinned"], "pinned")
        record["shareable"] = _boolean(record.get("shareable", False), "shareable")
        record["valid_from"] = _iso(record.get("valid_from"), "valid_from")
        record["valid_to"] = _iso(record.get("valid_to"), "valid_to")
        if record["valid_from"] and record["valid_to"] and record["valid_from"] >= record["valid_to"]:
            raise ValueError("valid_to 必须晚于 valid_from")
        dependencies = record.get("dependencies", {})
        if not isinstance(dependencies, dict) or any(
            not isinstance(key, str) or not key.strip() or isinstance(value, bool) or not isinstance(value, int) or value < 1
            for key, value in dependencies.items()
        ):
            raise ValueError("dependencies 必须为记忆 ID 到正整数版本的映射")
        record["dependencies"] = dependencies
        if record.get("property") == "memory_relation":
            for field in ("from_id", "to_id", "label"):
                record[field] = _text(record.get(field), field)
            if record["from_id"] == record["to_id"] or len(record["label"]) > 160:
                raise ValueError("关系必须连接两条不同记忆，说明最多 160 字")
            _choice(record.get("relation_type"), {"person_relation", "event_link", "related"}, "relation_type")
            if not {record["from_id"], record["to_id"]} <= set(dependencies):
                raise ValueError("关系必须引用两个端点的当前版本")
        supersedes = record.get("supersedes")
        if supersedes is not None and not isinstance(supersedes, (str, list)):
            raise ValueError("supersedes 必须为记忆 ID、ID 列表或空")
        if isinstance(supersedes, list):
            record["supersedes"] = _strings(supersedes, "supersedes")
        return record

    def _save_memory(self, record: dict) -> dict:
        result = self._write("memories", record, (
            "scope_id", "user_id", "kind", "status", "visibility", "valid_from", "valid_to", "version", "created_at", "updated_at",
        ))
        self._conn.execute("INSERT INTO memory_versions(memory_id,version,created_at,data) VALUES (?,?,?,?)",
                           (record["id"], record["version"], record["updated_at"], _json(record)))
        return result

    def create_memory(self, data: dict) -> dict:
        incoming, now = _data(data), utc_now()
        scope_id = incoming.get("scope_id", "web:default")
        default_visibility = "group" if str(scope_id).startswith(("qq:group:", "qqofficial:group:")) else "private"
        record = {"scope_id": scope_id, "user_id": "owner", "kind": "fact", "subject": "",
                  "source_ids": [], "status": "active", "visibility": default_visibility,
                  "confidence": 1.0, "importance": 0.5, "pinned": False, "shareable": False, "valid_from": None,
                  "valid_to": None, "supersedes": None, "dependencies": {}, **incoming,
                  "id": _text(incoming.get("id") or str(uuid4()), "id"), "version": 1,
                  "created_at": now, "updated_at": now}
        self._prepare_memory(record)
        if record["status"] == "deleted":
            raise ValueError("新记忆不能为 deleted")
        with self._lock, self._conn:
            if self._conn.execute("SELECT 1 FROM memories WHERE id=?", (record["id"],)).fetchone():
                raise ValueError("记忆 ID 已存在")
            self.get_scope(record["scope_id"])
            return self._save_memory(record)

    def list_memories(self, scope_id: str | None = None, q: str = "", status: str | None = None, *, kind: str | None = None) -> list[dict]:
        clauses, params = self._filters(scope_id, status, MEMORY_STATUSES)
        if kind is not None:
            clauses.append("kind=?")
            params.append(_choice(kind, MEMORY_KINDS, "kind"))
        if status is None:
            clauses.append("status!='deleted'")
        records = self._list("memories", clauses, params, "updated_at DESC,rowid DESC")
        return self._search_text([_memory_view(record) for record in records], q, ("content", "subject", "kind", "property"))

    def get_memory(self, id: str) -> dict:
        return _memory_view(self._get("memories", id))

    def memory_sources_page(self, id: str, *, limit=20, offset=0) -> dict:
        """Read current evidence only; citations never grant another scope access."""
        limit = _limit(limit, 200)
        if type(offset) is not int or offset < 0:
            raise ValueError('offset 须为非负整数')
        with self._lock:
            record = self.get_memory(id)
            refs = record.get('source_ids', [])
            page = refs[offset:offset + limit]
            keys = [key for key in page if isinstance(key, str) and key]
            rows = self._conn.execute(
                "SELECT id,data FROM messages WHERE +scope_id=? AND id IN (SELECT value FROM json_each(?))",
                (record['scope_id'], _json(keys))).fetchall() if keys else []   # by primary key, see ordered_messages
            sources = {row['id']: json.loads(row['data']) for row in rows}
            fingerprints = record.get('source_fingerprints')
            fingerprints = fingerprints if isinstance(fingerprints, dict) else {}
            blocked = self.withheld_messages(record['scope_id'])
            public_group = (record['scope_id'].startswith(('qq:group:', 'qqofficial:group:'))
                            and record.get('visibility') == 'group')
            items = []
            for key in page:
                source = sources.get(key) if isinstance(key, str) else None
                reason = ''
                if not isinstance(key, str) or not key:
                    reason = 'invalid_source_id'
                elif key in blocked:
                    reason = 'source_revoked'
                elif not source:
                    reason = 'source_missing_or_outside_scope'
                elif (source.get('id') != key or source.get('scope_id') != record['scope_id']
                      or source.get('role') not in {'user', 'assistant'}
                      or not isinstance(source.get('user_id'), str) or not source['user_id']
                      or (not public_group and (
                          (source['role'] == 'user' and source['user_id'] != record['user_id'])
                          or (source['role'] == 'assistant' and source['user_id'] not in {'assistant', record['user_id']})))):
                    reason = 'source_identity_mismatch'
                elif not isinstance(fingerprints.get(key), str) or not fingerprints[key]:
                    reason = 'source_fingerprint_unavailable'
                elif fingerprints[key] != message_fingerprint(source):
                    reason = 'source_changed'
                items.append({'id': key, 'available': not reason, 'message': None if reason else source,
                              'reason': reason or None})
        next_offset = offset + len(items)
        return {'items': items, 'total': len(refs), 'offset': offset, 'limit': limit,
                'next_offset': next_offset, 'has_more': next_offset < len(refs)}

    def user_memory_records(self, scope_id: str, user_id: str, *, limit=1000, offset=0) -> list[dict]:
        """Bound maintenance reads in SQL before decoding memory bodies."""
        limit = _limit(limit, 1000)
        if type(offset) is not int or offset < 0:
            raise ValueError('offset须为非负整数')
        with self._lock:
            rows = self._conn.execute("""SELECT data FROM memories
                WHERE scope_id=? AND user_id=? AND status='active'
                AND COALESCE(json_extract(data,'$.property'),'') NOT IN ('memory_relation','conversation_digest')
                ORDER BY updated_at DESC,rowid DESC LIMIT ? OFFSET ?""",
                (scope_id, str(user_id), limit, offset)).fetchall()
        return [_memory_view(json.loads(row[0])) for row in rows]

    def user_memory_versions(self, scope_id: str, user_id: str) -> dict:
        """Dependency snapshot without loading unrelated users or text/JSON."""
        with self._lock:
            return dict(self._conn.execute("SELECT id,version FROM memories WHERE scope_id=? AND user_id=? AND status='active'",
                                           (scope_id, str(user_id))).fetchall())

    def blocked_memory_sources(self, scope_id: str) -> set[str]:
        """Return current source tombstones without rescanning on every token.

        No result read inside a transaction can enter the cross-call cache:
        SQLite reuses a revision after rollback, and total_changes does not
        roll back. The TEMP revision instead follows committed changes to the
        relevant scope, including writes which bypass Store methods.
        """
        with self._lock:
            if self._conn.in_transaction:
                return self._query_blocked_memory_sources(scope_id)
            for _ in range(3):
                data_version = self._conn.execute('PRAGMA data_version').fetchone()[0]
                if data_version != self._blocked_source_data_version:
                    self._blocked_source_cache.clear()
                    with self._conn:
                        self._conn.execute('DELETE FROM temp.blocked_source_revisions')
                    self._blocked_source_data_version = data_version
                if scope_id not in self._blocked_source_cache:
                    with self._conn:
                        if len(self._blocked_source_cache) >= BLOCKED_SOURCE_CACHE_SCOPES:
                            expired, _ = self._blocked_source_cache.popitem(last=False)
                            self._conn.execute('DELETE FROM temp.blocked_source_revisions WHERE scope_id=?', (expired,))
                        self._conn.execute('INSERT OR IGNORE INTO temp.blocked_source_revisions VALUES (?,0)', (scope_id,))
                    self._blocked_source_cache[scope_id] = None
                revision = self._conn.execute(
                    'SELECT revision FROM temp.blocked_source_revisions WHERE scope_id=?', (scope_id,)).fetchone()[0]
                cached = self._blocked_source_cache[scope_id]
                result = (cached[1] if cached is not None and cached[0] == revision
                          else frozenset(self._query_blocked_memory_sources(scope_id)))
                # A second connection can commit between the initial version
                # check and the scan/cache read. Do not publish that old result.
                if self._conn.execute('PRAGMA data_version').fetchone()[0] != data_version:
                    continue
                self._blocked_source_cache[scope_id] = (revision, result)
                self._blocked_source_cache.move_to_end(scope_id)
                return set(result)
            # Continuous external writers must not make this authorization
            # check spin indefinitely. A fresh SELECT retains the old method's
            # snapshot semantics and is deliberately not cached.
            return self._query_blocked_memory_sources(scope_id)

    def _query_blocked_memory_sources(self, scope_id: str) -> set[str]:
        rows = self._conn.execute(f"""SELECT j.value FROM memories m,
            json_each(m.data,'$.blocked_source_ids') j WHERE m.scope_id=? AND j.type='text'
            UNION SELECT j.value FROM jargon m,
            json_each(m.data,'$.blocked_source_ids') j WHERE m.scope_id=? AND j.type='text'
            UNION SELECT j.value FROM events e,
            json_each(e.data,'$.details.source_ids') j WHERE e.kind='{REJECTED_EVENT}'
            AND json_extract(e.data,'$.details.scope_id')=? AND j.type='text'""",
            (scope_id, scope_id, scope_id)).fetchall()
        return {row[0] for row in rows}

    def memory_property_records(self, scope_id, property_name, status=None, *, include_shared=False):
        if include_shared:
            scope = self.get_scope(scope_id)
            space = scope.get('memory_space')
            origins = origins_for(self, scope_id, space)
        else:
            origins = None
        clauses, params = self._filters(scope_id, status, MEMORY_STATUSES)
        if origins is not None:
            clauses, params = self._filters(None, status, MEMORY_STATUSES)
            clauses.append('scope_id IN (' + ','.join('?' for _ in origins) + ')')
            params.extend(sorted(origins))
        if status is None: clauses.append("status!='deleted'")
        clauses.append("json_extract(data,'$.property')=?")
        params.append(property_name)
        return [_memory_view(record) for record in self._list('memories', clauses, params)]

    def memory_review_counts(self):
        with self._lock:
            counts = dict(self._conn.execute('SELECT status,COUNT(*) FROM memories GROUP BY status').fetchall())
            digests = self._conn.execute("SELECT COUNT(*) FROM memories WHERE status='active' AND json_extract(data,'$.property')='conversation_digest'").fetchone()[0]
            jargon = self._conn.execute("""SELECT
                SUM(CASE WHEN json_extract(data,'$.entry_type')='expression' THEN 1 ELSE 0 END),
                SUM(CASE WHEN COALESCE(json_extract(data,'$.entry_type'),'jargon')!='expression' THEN 1 ELSE 0 END)
                FROM jargon WHERE status='pending'""").fetchone()
        return {'active': counts.get('active', 0), 'pending': counts.get('pending', 0), 'digests': digests,
                'expression_pending': jargon[0] or 0, 'jargon_pending': jargon[1] or 0}

    def context_summary_candidates(self, scope_id, user_id, *, before_rowid=None, limit=8):
        """Newest digest IDs only; callers still validate live provenance."""
        clauses = ["scope_id=?", "status='active'", "json_extract(data,'$.property')='conversation_digest'",
                   "(visibility='group' OR (visibility='private' AND user_id=? AND ?=0))"]
        params = [scope_id, user_id, int(scope_id.startswith(('qq:group:', 'qqofficial:group:')))]
        if before_rowid is not None:
            clauses.append('rowid<?')
            params.append(before_rowid)
        with self._lock:
            return [tuple(row) for row in self._conn.execute(
                'SELECT id,rowid FROM memories WHERE ' + ' AND '.join(clauses) + ' ORDER BY rowid DESC LIMIT ?',
                (*params, _limit(limit, 32)))]

    def memory_page(self, scope_id=None, q='', status=None, *, kind=None, limit=50, offset=0):
        limit = _limit(limit, 200)
        if type(offset) is not int or offset < 0:
            raise ValueError('offset 须为非负整数')
        q = _text(q, 'q', required=False)
        if len(q) > 1000: raise ValueError('搜索文字不超过1000字')
        clauses, params = self._filters(scope_id, status, MEMORY_STATUSES)
        if kind is not None:
            clauses.append('kind=?')
            params.append(_choice(kind, MEMORY_KINDS, 'kind'))
        if status is None: clauses.append("status!='deleted'")
        with self._lock:
            if q:
                # Preserve legacy casefold/property normalization semantics.
                self._conn.create_function('memory_query', 2, lambda raw, query: bool(self._search_text(
                    [_memory_view(json.loads(raw))], query, ('content', 'subject', 'kind', 'property'))))
                clauses.append('memory_query(data,?)')
                params.append(q)
            where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
            total = self._conn.execute('SELECT COUNT(*) FROM memories' + where, params).fetchone()[0]
            rows = self._conn.execute('SELECT data FROM memories' + where + ' ORDER BY updated_at DESC,rowid DESC LIMIT ? OFFSET ?',
                                      [*params, limit, offset]).fetchall()
        items = [_memory_view(json.loads(row[0])) for row in rows]
        return {'items': items, 'total': total, 'offset': offset, 'limit': limit,
                'has_more': offset + len(items) < total, 'next_offset': offset + len(items)}

    def list_memory_versions(self, id: str) -> list[dict]:
        with self._lock:
            self.get_memory(id)
            rows = self._conn.execute("SELECT data FROM memory_versions WHERE memory_id=? ORDER BY version", (id,)).fetchall()
            return [json.loads(row[0]) for row in rows]

    def update_memory(self, id: str, patch: dict) -> dict:
        patch = _data(patch)
        with self._lock, self._conn:
            old = self.get_memory(id)
            if old["status"] == "deleted":
                raise ValueError("已删除记忆不能恢复，请创建新记忆")
            if patch.get("status") == "deleted":
                return self.delete_memory(id)
            record = {**old, **patch, "id": old["id"], "version": old["version"] + 1,
                      "created_at": old["created_at"], "updated_at": utc_now()}
            if 'content' in patch and 'episode' not in patch:
                record.pop('episode', None)
            record["blocked_source_ids"] = list(dict.fromkeys(old.get("blocked_source_ids", [])
                + _strings(patch.get("blocked_source_ids", []), "blocked_source_ids")))
            self._prepare_memory(record)
            if record['content'] != old['content'] or record.get('episode') != old.get('episode'):
                record["blocked_source_ids"] = list(dict.fromkeys(
                    record["blocked_source_ids"] + old.get("source_ids", [])
                ))
            self.get_scope(record["scope_id"])
            return self._save_memory(record)

    def delete_memory(self, id: str, *, block_sources: bool = True) -> dict:
        """Empty a memory and, unless told not to, block the messages it came from."""
        with self._lock, self._conn:
            record = self.get_memory(id)
            if record["status"] == "deleted":
                return record
            record = {"id": record["id"], "scope_id": record["scope_id"], "user_id": record["user_id"],
                      "kind": record["kind"], "content": "", "subject": "", "source_ids": [],
                      "blocked_source_ids": list(dict.fromkeys(record.get("blocked_source_ids", [])
                          + (record.get("source_ids", []) if block_sources else []))),
                      "status": "deleted", "visibility": record["visibility"], "confidence": 0.0,
                      "importance": 0.0, "pinned": False, "valid_from": None, "valid_to": None,
                      "supersedes": None, "dependencies": {}, "version": record["version"] + 1,
                      "created_at": record["created_at"], "updated_at": utc_now()}
            self._conn.execute("DELETE FROM memory_versions WHERE memory_id=?", (id,))
            for event in self._list("events", ["kind='memory_organization'",
                    "EXISTS (SELECT 1 FROM json_each(events.data,'$.details.memory_ids') WHERE value=?)"], [id]):
                event["details"].pop("before", None)
                event["details"].update(status="invalidated", invalidated_at=utc_now())
                self._write("events", event, ("created_at", "kind"))
            return self._save_memory(record)

    def _allowed_memories(self, scope_id: str, user_id: str, *, scope_allowed=None, roots=None) -> list[dict]:
        now = utc_now()
        scope = self.get_scope(scope_id)
        if not scope.get("enabled", True):
            return []
        space = scope.get("memory_space", "")
        scopes = shared_scopes(self, space)
        origin_permissions = {}

        def in_boundary(record):
            origin = record.get("scope_id")
            if scope_allowed is not None:
                if origin not in origin_permissions:
                    origin_permissions[origin] = bool(scope_allowed(origin))
                if not origin_permissions[origin]:
                    return False
            if origin == scope_id:
                return True
            source = scopes.get(origin, {})
            return bool(space and source.get("enabled", True) and source.get("memory_space", "") == space
                        and record.get("shareable") is True and record.get("visibility") == "group"
                        and record.get("kind") in MEMORY_KINDS and record.get("property") != "conversation_digest")

        # Sources retain their original scope. Sharing is a projection with
        # explicit per-record consent, never a copy or historical merge.
        origins = list(dict.fromkeys([scope_id, *scopes]))
        clauses = ["status='active'", 'scope_id IN (' + ','.join('?' for _ in origins) + ')']
        records = [_memory_view(record) for record in (roots if roots is not None else self._list('memories', clauses, origins))
                   if record.get('status') == 'active' and in_boundary(record)]
        selected_ids = {record['id'] for record in records}
        by_id = {record["id"]: record for record in records}
        if roots is not None:
            # Load only the dependency closure, never the whole memory table.
            pending = list(records)
            examined = set(by_id)
            while pending:
                dependencies = set()
                for current in pending:
                    dependencies.update(current.get('dependencies', {}))
                    if current.get('property') == 'memory_relation':
                        dependencies.update((current.get('from_id'), current.get('to_id')))
                keys = list(dependencies - examined - {None, ''})
                examined.update(keys)
                pending = []
                for start in range(0, len(keys), 400):
                    part = keys[start:start + 400]
                    for dependency in self._list('memories', ['id IN (' + ','.join('?' for _ in part) + ')'], part):
                        if dependency.get('status') == 'active' and in_boundary(dependency):
                            dependency = _memory_view(dependency)
                            by_id[dependency['id']] = dependency
                            records.append(dependency)
                            pending.append(dependency)
        memo: dict[str, bool] = {}
        # Digests are disposable projections, not independent facts. This uses
        # JSON fields only, so old databases and backups retain schema version 1.
        digests = any(record.get("property") == "conversation_digest" for record in records)
        relation_origins = {record["scope_id"] for record in records if record.get("property") == "memory_relation"}
        relation_blocked = {}
        for origin in relation_origins:
            relation_blocked[origin] = self.blocked_memory_sources(origin)
        blocked = set()
        jargon = {}
        if digests:
            blocked = self.withheld_messages(scope_id)   # a digest retells what it covers
            jargon_ids = list({key for record in records for key in record.get('jargon_dependencies', {})})
            for start in range(0, len(jargon_ids), 400):
                part = jargon_ids[start:start + 400]
                jargon.update((item['id'], item) for item in self._list('jargon',
                    ['scope_id=?', 'id IN (' + ','.join('?' for _ in part) + ')'], [scope_id, *part]))

        # Every cumulative digest shares most of its source messages with its
        # ancestors. Read and hash each source once in this projection only;
        # the next projection must observe edits, deletion and revocation.
        source_ids = list({key for record in records
                           if record.get('property') in ('conversation_digest', 'memory_relation')
                           for key in record.get('source_ids', [])})
        source_messages, source_hashes = {}, {}
        for start in range(0, len(source_ids), 400):
            part = source_ids[start:start + 400]
            for source in self._list('messages', ['id IN (' + ','.join('?' for _ in part) + ')'], part):
                source_messages[source['id']] = source
                source_hashes[source['id']] = message_fingerprint(source)

        def allowed(record: dict, visiting: set[str]) -> bool:
            record_id = record["id"]
            if record_id in memo:
                return memo[record_id]
            if record_id in visiting:
                return False
            if not in_boundary(record):
                memo[record_id] = False
                return False
            public_group = scope_id.startswith(("qq:group:", "qqofficial:group:"))
            if record.get("visibility") == "private" and (public_group or record.get("user_id") != user_id):
                memo[record_id] = False
                return False
            if (record.get("valid_from") and record["valid_from"] > now) or (record.get("valid_to") and record["valid_to"] <= now):
                memo[record_id] = False
                return False
            if record.get("property") == "memory_relation":
                if set(record.get("source_ids", [])) & relation_blocked.get(record["scope_id"], set()):
                    memo[record_id] = False
                    return False
                endpoints = record.get("endpoint_identities", {})
                for endpoint_id in (record.get("from_id"), record.get("to_id")):
                    endpoint = by_id.get(endpoint_id)
                    if not endpoint or endpoint.get("property") == "memory_relation" or endpoints.get(endpoint_id) != [endpoint.get("scope_id"), endpoint.get("user_id")]:
                        memo[record_id] = False
                        return False
                fingerprints = record.get("source_fingerprints", {})
                for source_id in record.get("source_ids", []):
                    source = source_messages.get(source_id)
                    if (source is None or source.get("scope_id") != record["scope_id"]
                            or fingerprints.get(source_id) != source_hashes[source_id]):
                        memo[record_id] = False
                        return False
            if record.get("property") == "conversation_digest":
                if not scope.get("enabled", True) or not (scope.get("context_compress", False) or record.get("manual_digest")):
                    memo[record_id] = False
                    return False
                sources = record.get("source_ids", [])
                fingerprints = record.get("source_fingerprints", {})
                if not sources or not isinstance(fingerprints, dict) or set(sources) & blocked:
                    memo[record_id] = False
                    return False
                for source_id in sources:
                    source = source_messages.get(source_id)
                    if (source is None or source.get("scope_id") != scope_id
                            or fingerprints.get(source_id) != source_hashes[source_id]):
                        memo[record_id] = False
                        return False
                    if not public_group and source.get("role") == "user" and source.get("user_id") != user_id:
                        memo[record_id] = False
                        return False
                jargon_dependencies = record.get("jargon_dependencies", {})
                for dependency_id, version in jargon_dependencies.items():
                    dependency = jargon.get(dependency_id)
                    enabled = (scope.get("expression_use", False) and dependency and dependency.get("use_allowed", False)) if dependency and dependency.get("entry_type", "jargon") == "expression" else scope.get("dictionary_understand", True)
                    if not enabled or dependency is None or dependency.get("status") != "approved" or dependency.get("version") != version:
                        memo[record_id] = False
                        return False
            visiting = visiting | {record_id}
            for dependency_id, version in record.get("dependencies", {}).items():
                dependency = by_id.get(dependency_id)
                if dependency is None or dependency["version"] != version or not allowed(dependency, visiting):
                    memo[record_id] = False
                    return False
            memo[record_id] = True
            return True

        result = [record for record in records if record['id'] in selected_ids and allowed(record, set())]
        # `allowed` calls itself; drop that self-reference so the projection is
        # freed on return instead of waiting for the garbage collector.
        allowed = None
        return result

    def profile_preferences(self, scope_id: str, user_id: str, limit: int = 3, *, scope_allowed=None, fixed_only=False) -> list[dict]:
        """Bounded chat projection; no full profile or summary allocation.

        `fixed_only` keeps pinned preferences and FIXED_PREFERENCE_PROPERTIES, what a reply carries
        whatever was said."""
        fixed = (" AND (json_extract(data,'$.pinned') IS 1 OR json_extract(data,'$.property') IN ("
                 + ','.join(f"'{name}'" for name in FIXED_PREFERENCE_PROPERTIES) + '))') if fixed_only else ''
        limit = _limit(limit, 50)
        with self._lock:
            scope = self.get_scope(scope_id)
            space = scope.get('memory_space')
            origins = origins_for(self, scope_id, space)
            if scope_allowed is not None:
                origins = [origin for origin in origins if scope_allowed(origin)]
            if not origins or not scope.get('enabled', True):
                return []
            marks = ','.join('?' for _ in origins)
            offset, result = 0, []
            while len(result) < limit:
                rows = self._conn.execute(f"""SELECT data FROM memories
                    WHERE scope_id IN ({marks}) AND user_id=? AND kind='preference' AND status='active'
                    AND (valid_from IS NULL OR valid_from<=?) AND (valid_to IS NULL OR valid_to>?)
                    AND (scope_id=? OR (visibility='group' AND json_extract(data,'$.shareable') IS 1))
                    AND (visibility!='private' OR ?=0){fixed}
                    ORDER BY (json_extract(data,'$.pinned') IS 1) DESC,
                    CASE WHEN json_type(data,'$.importance') IN ('integer','real')
                      AND json_extract(data,'$.importance') BETWEEN 0 AND 1
                      THEN json_extract(data,'$.importance') ELSE 0.5 END DESC,
                    updated_at DESC, id DESC LIMIT 32 OFFSET ?""", (*origins, user_id, utc_now(), utc_now(), scope_id,
                        int(scope_id.startswith(('qq:group:', 'qqofficial:group:'))), offset)).fetchall()
                if not rows: break
                result.extend(self._allowed_memories(scope_id, user_id, scope_allowed=scope_allowed,
                    roots=[json.loads(row['data']) for row in rows]))
                offset += len(rows)
            return result[:limit]

    def memory_relations_for_node(self, scope_id, user_id, node_id, *, after_id=None, limit=32, scope_allowed=None):
        """Page adjacent edges before decoding; callers still validate their closure.

        Keyset pagination lets an invalid first page yield to later valid edges
        without loading every unrelated relationship in the shared space.
        """
        limit = _limit(limit, 128)
        node_id = _text(node_id, 'node_id')
        if after_id is not None:
            after_id = _text(after_id, 'after_id')
        with self._lock:
            boundary = self._memory_candidate_boundary(scope_id, str(user_id), scope_allowed)
            if not boundary.origins:
                return []
            clauses = ["status='active'", "json_extract(data,'$.property')='memory_relation'",
                'scope_id IN (' + ','.join('?' for _ in boundary.origins) + ')',
                "(visibility='group' OR (visibility='private' AND user_id=? AND ?=0))",
                "(scope_id=? OR (visibility='group' AND json_extract(data,'$.shareable') IS 1))",
                "(valid_from IS NULL OR valid_from='' OR valid_from<=?)",
                "(valid_to IS NULL OR valid_to='' OR valid_to>?)",
                "(json_extract(data,'$.from_id')=? OR json_extract(data,'$.to_id')=?)"]
            params = [*boundary.origins, str(user_id), int(boundary.public_group), scope_id,
                      boundary.now, boundary.now, node_id, node_id]
            if after_id is not None:
                clauses.append('id>?')
                params.append(after_id)
            rows = self._conn.execute('SELECT data FROM memories WHERE ' + ' AND '.join(clauses)
                + ' ORDER BY id LIMIT ?', (*params, limit)).fetchall()
            return [_memory_view(json.loads(row[0])) for row in rows]

    def visible_memories(self, scope_id: str, user_id: str, *, scope_allowed=None, record_ids=None) -> list[dict]:
        """Authoritative current projection shared by lexical/semantic readers."""
        with self._lock:
            roots = None
            if record_ids is not None:
                keys = list(dict.fromkeys(record_ids))
                roots = []
                for start in range(0, len(keys), 400):
                    part = keys[start:start + 400]
                    roots.extend(self._list('memories', ['id IN (' + ','.join('?' for _ in part) + ')'], part))
            return self._allowed_memories(scope_id, user_id, scope_allowed=scope_allowed, roots=roots)

    def _memory_candidate_boundary(self, scope_id, user_id, scope_allowed=None):
        from .memory_search import Boundary
        scope = self.get_scope(scope_id)
        if not scope.get('enabled', True):
            origins = ()
        else:
            space = scope.get('memory_space')
            origins = tuple(origins_for(self, scope_id, space))
            if scope_allowed is not None:
                origins = tuple(origin for origin in origins if scope_allowed(origin))
        return Boundary(scope_id, user_id, origins,
                        scope_id.startswith(('qq:group:', 'qqofficial:group:')), utc_now())

    def _memory_search_stamp(self):
        return (self._conn.execute('SELECT revision FROM temp.memory_search_revision').fetchone()[0],
                self._memory_revision, self._conn.execute('PRAGMA data_version').fetchone()[0])

    @staticmethod
    def _memory_search_external(previous, current):
        return current[0] - previous[0] != current[1] - previous[1] or current[2] != previous[2]

    def _start_memory_search_builder(self):
        if self._memory_search_thread is not None:
            return
        self._memory_search_thread = threading.Thread(target=self._build_memory_search,
            name='shiori-memory-index', daemon=True)
        self._memory_search_thread.start()

    def _build_memory_search(self):
        """Yield the Store lock after every small, cancellable derived batch."""
        try:
            while not self._memory_search_stop.is_set():
                with self._lock:
                    index = self._memory_search
                    if self._closed or index is None:
                        return
                    # A caller may query from inside a transaction that later
                    # rolls back. Never publish its uncommitted background pass.
                    if not self._conn.in_transaction:
                        stamp = self._memory_search_stamp()
                        full = (self._memory_search_dirty is None or
                                self._memory_search_external(self._memory_search_tracking, stamp) or
                                (index.pending_sync is None and not index.initialized))
                        if full:
                            index.start_sync()
                            self._memory_search_dirty = set()
                        elif index.pending_sync is None:
                            index.start_sync(self._memory_search_dirty)
                            self._memory_search_dirty = set()
                        self._memory_search_tracking = stamp
                        if index.sync_step(self._conn):
                            if self._memory_search_dirty:
                                index.start_sync(self._memory_search_dirty)
                                self._memory_search_dirty = set()
                            else:
                                index.initialized = True
                                self._memory_search_warning = ''
                                return
                # Also yield between batches on a hot CPU, allowing foreground
                # reads, writes, shutdown and cancellation to take the lock.
                self._memory_search_stop.wait(0.005)
        except (sqlite3.DatabaseError, OSError, ValueError):
            logging.getLogger(__name__).exception('后台记忆索引构建失败，已保持主库 SQL 召回。')
            with self._lock:
                if self._memory_search is not None:
                    self._memory_search.close()
                    self._memory_search = None
                self._memory_search_dirty = None
                self._memory_search_warning = '后台记忆索引构建失败，已降级为主库SQL检索。'
        finally:
            with self._lock:
                self._memory_search_thread = None

    def memory_candidate_ids(self, scope_id: str, user_id: str, query: str, limit: int = 192, *, scope_allowed=None) -> list[str]:
        """Bound lexical candidates in a disposable index, then recheck visible_memories.

        The first call validates persisted source hashes and indexes only changed
        records. Hot calls decode modified IDs only. Metadata filtering is not
        dependency validation.
        """
        from .memory_search import MemorySearchIndex, sql_fallback, BUILD_BATCH
        limit = _limit(limit, 512)
        with self._lock:
            boundary = self._memory_candidate_boundary(scope_id, user_id, scope_allowed)
            if not boundary.origins:
                return []
            stamp = self._memory_search_stamp()
            if self._memory_search_external(self._memory_search_tracking, stamp):
                self._memory_search_dirty = None
            if self._memory_search_thread is not None:
                return sql_fallback(self._conn, boundary, query, limit)
            for attempt in range(2):
                try:
                    if self._memory_search is None:
                        self._memory_search = MemorySearchIndex(self.data_dir / 'memory_search.db')
                    full = not self._memory_search.initialized or self._memory_search_dirty is None
                    large = (self._conn.execute('SELECT COUNT(*) FROM (SELECT 1 FROM memories LIMIT ?)',
                                (BUILD_BATCH + 1,)).fetchone()[0] > BUILD_BATCH if full
                             else len(self._memory_search_dirty) > BUILD_BATCH)
                    if full and not large:
                        # Restoring a tiny/empty snapshot can still leave a
                        # large disposable index to remove in bounded batches.
                        large = self._memory_search.connection.execute(
                            'SELECT COUNT(*) FROM (SELECT 1 FROM source_state LIMIT ?)',
                            (BUILD_BATCH + 1,)).fetchone()[0] > BUILD_BATCH
                    if large:
                        self._start_memory_search_builder()
                        return sql_fallback(self._conn, boundary, query, limit)
                    self._memory_search.sync(self._conn, self._memory_search_dirty)
                    self._memory_search_tracking = stamp
                    # A query inside an uncommitted transaction must remain
                    # dirty in case the caller subsequently rolls back.
                    if not self._conn.in_transaction:
                        self._memory_search_dirty = set()
                    result = self._memory_search.candidates(boundary, query, limit)
                    self._memory_search_warning = ''
                    return result
                except (sqlite3.DatabaseError, OSError):
                    logging.getLogger(__name__).warning('记忆候选索引读取失败，将重建派生索引；主记忆数据库不受影响。')
                    if self._memory_search is not None:
                        self._memory_search.close()
                        self._memory_search = None
                    self._memory_search_dirty = None
                    if attempt == 0:
                        path = self.data_dir / 'memory_search.db'
                        try:
                            for suffix in ('', '-wal', '-shm', '-journal'):
                                path.with_name(path.name + suffix).unlink(missing_ok=True)
                        except OSError:
                            break
            if not self._memory_search_warning:
                self._memory_search_warning = '记忆候选索引不可用，已降级为主库SQL检索；大量记忆检索可能变慢。'
                logging.getLogger(__name__).warning(self._memory_search_warning)
            return sql_fallback(self._conn, boundary, query, limit)

    def filter_memory_candidate_ids(self, scope_id: str, user_id: str, record_ids, *, scope_allowed=None) -> list[str]:
        """Fresh coarse SQL boundary for cached vectors; no body decoding.

        Dependencies, source withdrawal and settings remain the responsibility
        of visible_memories. Only this bounded projection may precede ranking.
        """
        keys = list(dict.fromkeys(record_ids))
        current = self.memory_candidate_versions(scope_id, user_id, keys, scope_allowed=scope_allowed)
        return [key for key in keys if key in current]

    def memory_candidate_versions(self, scope_id: str, user_id: str, record_ids, *, scope_allowed=None) -> dict[str, int]:
        """Current coarse-boundary versions for rejecting stale vector references.

        SQL reads IDs and versions only. Dependency and source authorization
        still need visible_memories after selecting the bounded candidates.
        """
        with self._lock:
            boundary = self._memory_candidate_boundary(scope_id, user_id, scope_allowed)
            if not boundary.origins:
                return {}
            where, params = boundary.sql(alias='m')
            keys = list(dict.fromkeys(record_ids))
            result = {}
            for start in range(0, len(keys), 2048):
                part = keys[start:start + 2048]
                # Restrict to this ID batch before applying the boundary.
                # Without the LIMIT barrier SQLite may pick memories_scope and
                # re-scan an entire large scope for every numeric-vector page.
                # One aggregated row per batch: each fetched row hands the GIL
                # to other threads, which on a busy server costs far more than
                # the query (see MemoryEngine._cached_candidates).
                raw = self._conn.execute('SELECT json_group_object(m.id,m.version) FROM (SELECT * FROM memories '
                    f'WHERE id IN (SELECT value FROM json_each(?)) LIMIT ?) m WHERE {where}',
                    (json.dumps(part), len(part), *params)).fetchone()[0]
                result.update((key, int(value)) for key, value in json.loads(raw or '{}').items())
            return result

    def memory_search_status(self):
        with self._lock:
            search = self._memory_search
            return {'mode': search.mode if search else ('sql_fallback' if self._memory_search_warning else 'uninitialized'),
                    'warning': self._memory_search_warning or (search.warning if search else ''),
                    'initialized': bool(search and search.initialized), 'revision': self._memory_revision,
                    'building': self._memory_search_thread is not None}

    def event_memory_candidate_ids(self, scope_id, user_id, window, *, limit=64, scope_allowed=None):
        """Bounded event-time candidates from current storage, including cold indexes.

        An unknown occurrence date never falls back to creation/reporting time.
        Rich records and dependencies still pass visible_memories afterwards.
        """
        from .timezones import utc_timestamp
        lower, upper = (utc_timestamp(value) for value in window)
        if lower is None or upper is None or lower >= upper:
            return []
        with self._lock:
            boundary = self._memory_candidate_boundary(scope_id, user_id, scope_allowed)
            if not boundary.origins:
                return []
            where, params = boundary.sql(alias='m')
            start = "COALESCE(NULLIF(json_extract(m.data,'$.event_at'),''),NULLIF(json_extract(m.data,'$.occurred_at'),''),NULLIF(json_extract(m.data,'$.event_time_start'),''))"
            end = "json_extract(m.data,'$.event_time_end')"
            rows = self._conn.execute(f"""SELECT m.id FROM memories m WHERE {where}
                AND m.kind='event' AND COALESCE(json_extract(m.data,'$.property'),'')!='conversation_digest'
                AND json_extract(m.data,'$.event_time_known') IS NOT 0
                AND {start}<? AND (CASE WHEN {end}>{start} THEN {end}>? ELSE {start}>=? END)
                ORDER BY {start} DESC,m.id LIMIT ?""", (*params, upper, lower, lower, _limit(limit, 192)))
            return [row[0] for row in rows]

    def message_sources_current(self, scope_id: str, source_ids) -> bool:
        """Check message existence/scope without decoding every historical body."""
        keys = list(dict.fromkeys(source_ids))
        if any(not isinstance(key, str) for key in keys):
            return False
        with self._lock:
            for start in range(0, len(keys), 400):
                part = keys[start:start + 400]
                # By primary key, see ordered_messages.
                count = self._conn.execute('SELECT COUNT(*) FROM messages WHERE +scope_id=? AND id IN ('
                                           + ','.join('?' for _ in part) + ')', (scope_id, *part)).fetchone()[0]
                if count != len(part):
                    return False
        return True

    def message_source_snapshot(self, scope_id: str, fingerprints) -> dict[str, str] | None:
        """Bind validated canonical sources to their exact stored representation.

        Canonical fingerprints retain legacy JSON compatibility at preparation
        time. Subsequent guards can compare raw hashes without decoding every
        ancestor again; no permission decision is cached by this snapshot.
        """
        keys = list(fingerprints)
        if any(not isinstance(key, str) for key in keys):
            return None
        with self._lock:
            rows = self._conn.execute(   # by primary key, see ordered_messages
                'SELECT id,data FROM messages WHERE +scope_id=? AND id IN '
                '(SELECT value FROM json_each(?))', (scope_id, json.dumps(keys))).fetchall()
        if len(rows) != len(keys):
            return None
        result = {}
        for key, raw in rows:
            record = json.loads(raw)
            if record.get('scope_id') != scope_id or message_fingerprint(record) != fingerprints[key]:
                return None
            result[key] = hashlib.sha256(raw.encode('utf-8')).hexdigest()
        return result

    def message_source_snapshot_current(self, scope_id: str, snapshot) -> bool:
        """Re-read a fixed source set in one query; edits/deletions fail closed."""
        keys = list(snapshot)
        if any(not isinstance(key, str) for key in keys):
            return False
        with self._lock:
            rows = self._conn.execute(   # by primary key, see ordered_messages
                'SELECT id,data FROM messages WHERE +scope_id=? AND id IN '
                '(SELECT value FROM json_each(?))', (scope_id, json.dumps(keys))).fetchall()
        return (len(rows) == len(keys)
                and all(hashlib.sha256(raw.encode('utf-8')).hexdigest() == snapshot[key]
                        for key, raw in rows))

    def memory_accessible(self, scope_id: str, user_id: str, record_id: str, version: int | None = None, *, scope_allowed=None) -> bool:
        """Recheck consent, membership, privacy and dependency closure now."""
        with self._lock:
            try: candidate = self.get_memory(record_id)
            except KeyError: return False
            return any(record["id"] == record_id and (version is None or record["version"] == version)
                       for record in self._allowed_memories(scope_id, user_id, roots=[candidate], scope_allowed=scope_allowed))

    def allowed_memory_sources(self, scope_id: str, user_id: str, record_id: str) -> list[str]:
        """Shared facts may carry citations, never another chat's raw history."""
        with self._lock:
            try: candidate = self.get_memory(record_id)
            except KeyError: return []
            record = next(iter(self._allowed_memories(scope_id, user_id, roots=[candidate])), None)
            if record is None or record["scope_id"] != scope_id:
                return []
            result = []
            for source_id in record.get("source_ids", []):
                try:
                    source = self.get_message(source_id)
                except KeyError:
                    continue
                if source.get("scope_id") == scope_id:
                    result.append(source_id)
            return result

    def recall(self, scope_id: str, user_id: str, query: str, limit: int = 6) -> list[dict]:
        limit = _limit(limit, 50)
        query = _text(query, "query", required=False)
        with self._lock:
            records = [record for record in self._allowed_memories(scope_id, user_id)
                       if record.get("property") != "memory_relation"]
        from .memory import lexical_recall
        return lexical_recall(records, query, str(user_id), limit=limit, per_memory=1)

    def _profile_candidates(self, scope_id, user_id, *, kinds, limit, offset=0, events=False):
        """Page in SQL before JSON decoding; authoritative consent follows."""
        scope = self.get_scope(scope_id)
        space = scope.get('memory_space')
        origins = origins_for(self, scope_id, space)
        marks = ','.join('?' for _ in origins)
        kinds_sql = ','.join('?' for _ in kinds)
        order = ("COALESCE(json_extract(data,'$.event_at'),json_extract(data,'$.occurred_at'),json_extract(data,'$.event_time_start'),created_at) DESC, id DESC" if events else
            """(json_extract(data,'$.pinned') IS 1) DESC,
            CASE WHEN json_type(data,'$.importance') IN ('integer','real')
              AND json_extract(data,'$.importance') BETWEEN 0 AND 1
              THEN json_extract(data,'$.importance') ELSE 0.5 END DESC, updated_at DESC, id DESC""")
        stamp = utc_now()
        rows = self._conn.execute(f"""SELECT data FROM memories
            WHERE scope_id IN ({marks}) AND user_id=? AND kind IN ({kinds_sql}) AND status='active'
            AND (valid_from IS NULL OR valid_from<=?) AND (valid_to IS NULL OR valid_to>?)
            AND (scope_id=? OR (visibility='group' AND json_extract(data,'$.shareable') IS 1))
            AND (visibility!='private' OR ?=0)
            ORDER BY {order} LIMIT ? OFFSET ?""", (*origins,user_id,*kinds,stamp,stamp,scope_id,
                int(scope_id.startswith(('qq:group:','qqofficial:group:'))),limit+1,offset)).fetchall()
        return [json.loads(row['data']) for row in rows[:limit]], len(rows)>limit

    def profile(self, scope_id: str, user_id: str, *, limit=50, offset=0, include_summary=True) -> dict:
        limit = _limit(limit, 100)
        if type(offset) is not int or not 0 <= offset <= 1000000:
            raise ValueError('画像分页位置须为0—1000000的整数')
        with self._lock:
            candidates, more = self._profile_candidates(scope_id,user_id,kinds=('fact','preference'),limit=limit,offset=offset)
            records = self._allowed_memories(scope_id,user_id,roots=candidates)
            event_rows, _ = self._profile_candidates(scope_id,user_id,kinds=('event',),limit=12,events=True)
            events = self._allowed_memories(scope_id,user_id,roots=event_rows)
        summary = '\n'.join(record['content'] for record in records)[:20000] if include_summary else ''
        return {"scope_id": scope_id, "user_id": user_id,
                "offset":offset,"limit":limit,"has_more":more,"next_offset":offset+limit if more else None,
                "facts": [record for record in records if record["kind"] == "fact"],
                "preferences": [record for record in records if record["kind"] == "preference"],
                "memories": records, "summary": summary,
                "recent_events": events[:12],
                "structured_preferences": [{"memory_id": record["id"], "subject": record["subject"] or user_id,
                    "property": record.get("property", ""), "value": record["content"], "source_ids": record["source_ids"],
                    "confidence": record["confidence"], "version": record["version"]}
                    for record in records if record["kind"] == "preference"],
                "evidence": [{"memory_id": record["id"], "version": record["version"],
                    "source_ids": record["source_ids"], "confidence": record["confidence"],
                    "valid_from": record.get("valid_from"), "valid_to": record.get("valid_to")}
                    for record in records + events[:12]]}

    def memory_conflicts(self, id: str) -> list[dict]:
        """Only explicit subject/property identity defines a factual conflict."""
        from .memory import normalized
        with self._lock:
            candidate = self.get_memory(id)
            property_name = normalized(str(candidate.get("property", "")))
            if not property_name or candidate["kind"] not in {"fact", "preference"}:
                return []
            subject = normalized(candidate.get("subject") or candidate["user_id"])
            return [record for record in self.list_memories(candidate["scope_id"], status="active")
                    if record["id"] != id and record["kind"] in {"fact", "preference"}
                    and normalized(record.get("subject") or record["user_id"]) == subject
                    and normalized(str(record.get("property", ""))) == property_name
                    and normalized(record["content"]) != normalized(candidate["content"])]

    def approve_memory(self, id: str, *, replace_conflicts: bool = False) -> dict:
        """Explicitly approve a candidate and atomically supersede conflicts."""
        _boolean(replace_conflicts, "replace_conflicts")
        with self._lock, self._conn:
            candidate = self.get_memory(id)
            if candidate["status"] == "active":
                return candidate
            if candidate["status"] != "pending":
                raise ValueError("只能确认待审核记忆")
            conflicts = self.memory_conflicts(id)
            if conflicts and not replace_conflicts:
                raise ValueError("检测到同对象同属性的事实冲突，请明确确认替代旧事实")
            now = utc_now()
            replaced_ids = {record["id"] for record in conflicts}
            # A replacement is a new claim backed by source messages. Its old
            # conflicting claim cannot remain a derivation dependency.
            candidate["dependencies"] = {key: value for key, value in candidate.get("dependencies", {}).items()
                                          if key not in replaced_ids}
            for old in conflicts:
                old["status"] = "superseded"
                old["version"] += 1
                old["updated_at"] = now
                old["superseded_by"] = id
                old["valid_to"] = now
                old["blocked_source_ids"] = list(dict.fromkeys(old.get("blocked_source_ids", []) + old.get("source_ids", [])))
                self._save_memory(old)
            previous = candidate.get("supersedes") or []
            previous = [previous] if isinstance(previous, str) else previous
            candidate.update(status="active", version=candidate["version"] + 1, updated_at=now,
                             supersedes=list(dict.fromkeys(previous + sorted(replaced_ids))))
            return self._save_memory(candidate)

    def reject_memory(self, id: str) -> dict:
        with self._lock, self._conn:
            record = self.get_memory(id)
            if record["status"] == "rejected":
                return record
            if record["status"] != "pending":
                raise ValueError("只能拒绝待审核记忆")
            record.update(status="rejected", version=record["version"] + 1, updated_at=utc_now())
            record["blocked_source_ids"] = list(dict.fromkeys(record.get("blocked_source_ids", []) + record.get("source_ids", [])))
            return self._save_memory(record)

    def ingest_memory_candidates(self, records: list[dict], *, scope_id: str, user_id: str,
                                 source_ids: list[str], before_write=None, outcome: dict | None = None) -> list[dict]:
        """Accept model suggestions only against actual, authorized user input."""
        if not isinstance(records, list) or len(records) > 30:
            raise ValueError("候选记忆必须为列表且每批最多 30 条")
        scope_id, user_id = _text(scope_id, "scope_id"), _text(user_id, "user_id")
        sources = _strings(source_ids, "source_ids")
        if not sources:
            raise ValueError("候选记忆必须附真实用户消息来源")
        if before_write is not None and not callable(before_write):
            raise ValueError('候选写入权限检查无效')
        if outcome is not None and type(outcome) is not dict:
            raise ValueError('候选写入统计须为普通对象')
        inserted = deduplicated = source_filtered = 0
        def check():
            if before_write is not None and not before_write():
                raise PermissionError('记忆整理来源或权限已变更，未提交本批候选')
        with self._lock, self._conn:
            if not self._conn.in_transaction:
                self._conn.execute('BEGIN IMMEDIATE')
            check()
            source_fingerprints = {}
            for source_id in sources:
                try:
                    source = self._get("messages", source_id)
                except KeyError as exc:
                    raise ValueError("候选记忆来源消息不存在") from exc
                if source["scope_id"] != scope_id or source["user_id"] != user_id or source["role"] != "user":
                    raise ValueError("来源不属于当前聊天中的当前用户")
                source_fingerprints[source_id] = message_fingerprint(source)
            existing = self.list_memories(scope_id)
            blocked = {source_id for item in existing for source_id in item.get("blocked_source_ids", [])}
            # Tombstones are intentionally absent from normal management lists.
            blocked.update(source_id for item in self.list_memories(scope_id, status="deleted")
                           for source_id in item.get("blocked_source_ids", []))
            prepared = []
            for raw in records:
                item = _data(raw)
                if item.get("scope_id", scope_id) != scope_id or item.get("user_id", user_id) != user_id:
                    raise ValueError("候选记忆不得扩大来源作用域或更换来源用户")
                refs = _strings(item.get("source_ids", sources), "source_ids")
                if not refs or not set(refs).issubset(sources):
                    raise ValueError("候选来源必须属于已授权消息")
                if set(refs) & blocked:
                    source_filtered += 1
                    continue
                # Model-generated candidates do not inherit arbitrary memory
                # dependencies, approval flags or ownership from their payload.
                item.update(scope_id=scope_id, user_id=user_id, source_ids=refs,
                            source_fingerprints={key: source_fingerprints[key] for key in refs},
                            status="pending", subject=item.get("subject") or user_id,
                            dependencies={}, blocked_source_ids=[], shareable=False)
                if not scope_id.startswith(("qq:group:", "qqofficial:group:")):
                    item["visibility"] = "private"
                item.pop("id", None)
                item.pop("supersedes", None)
                probe = {"kind": "fact", "subject": user_id, "visibility": "group" if scope_id.startswith(("qq:group:", "qqofficial:group:")) else "private",
                         "confidence": 0.5, "importance": 0.5, "pinned": False, **item}
                self._prepare_memory(probe)
                prepared.append(probe)
            result = []
            for item in prepared:
                check()
                duplicate = next((old for old in existing if old["content"] == item["content"]
                                  and old["source_ids"] == item["source_ids"] and old.get("property", "") == item.get("property", "")), None)
                if duplicate is None and item.get("automatic"):
                    # The same thing said again on another day is one memory,
                    # not a growing pile of rewordings.
                    duplicate = next((old for old in existing if old.get("status") in ("active", "pending")
                                      and old.get("user_id") == user_id and old.get("kind") == item["kind"]
                                      and old.get("property", "") == item.get("property", "")
                                      and similarity(old["content"], item["content"]) >= NEAR_DUPLICATE), None)
                if duplicate:
                    deduplicated += 1
                    result.append(duplicate)
                else:
                    # Keep the batch in this transaction. Calling create_memory
                    # here would enter its own connection context and commit a
                    # prefix before a later permission check can roll it back.
                    now = utc_now()
                    record = {'scope_id': scope_id, 'user_id': user_id, 'kind': 'fact', 'subject': '',
                              'source_ids': [], 'status': 'active', 'visibility': 'group' if scope_id.startswith(('qq:group:', 'qqofficial:group:')) else 'private',
                              'confidence': 1.0, 'importance': .5, 'pinned': False, 'shareable': False,
                              'valid_from': None, 'valid_to': None, 'supersedes': None, 'dependencies': {}, **item,
                              'id': str(uuid4()), 'version': 1, 'created_at': now, 'updated_at': now}
                    self._prepare_memory(record)
                    self.get_scope(scope_id)
                    created = self._save_memory(record)
                    inserted += 1
                    existing.append(created)
                    result.append(created)
            check()
        # Publish only after the transaction context has committed. Failed
        # batches must not report an inserted prefix that was rolled back.
        if outcome is not None:
            outcome.update(committed=True, inserted=inserted, deduplicated=deduplicated,
                           source_filtered=source_filtered)
        return result

    def _prepare_jargon(self, record: dict) -> dict:
        for field in ("scope_id", "term", "meaning"):
            record[field] = _text(record[field], field)
        for field in ("topic", "example", "created_by"):
            record[field] = _text(record[field], field, required=False)
        _choice(record["status"], JARGON_STATUSES, "status")
        _boolean(record["use_allowed"], "use_allowed")
        record["source_ids"] = _strings(record["source_ids"], "source_ids")
        record["blocked_source_ids"] = _strings(record.get("blocked_source_ids", []), "blocked_source_ids")
        return record

    def _save_jargon(self, record: dict) -> dict:
        result = self._write("jargon", record, ("scope_id", "term", "status", "version", "created_at", "updated_at"))
        self._conn.execute("INSERT INTO jargon_versions(jargon_id,version,created_at,data) VALUES (?,?,?,?)",
                           (record["id"], record["version"], record["updated_at"], _json(record)))
        return result

    def create_jargon(self, data: dict) -> dict:
        incoming, now = _data(data), utc_now()
        record = {"scope_id": "web:default", "topic": "", "example": "", "source_ids": [],
                  "status": "pending", "use_allowed": False, "created_by": "owner", **incoming,
                  "id": _text(incoming.get("id") or str(uuid4()), "id"), "version": 1,
                  "created_at": now, "updated_at": now}
        self._prepare_jargon(record)
        if record["status"] == "deleted":
            raise ValueError("新词条不能为 deleted")
        with self._lock, self._conn:
            if self._conn.execute("SELECT 1 FROM jargon WHERE id=?", (record["id"],)).fetchone():
                raise ValueError("词条 ID 已存在")
            self.get_scope(record["scope_id"])
            return self._save_jargon(record)

    def list_jargon(self, scope_id: str | None = None, q: str = "", status: str | None = None, *, record_ids=None) -> list[dict]:
        clauses, params = self._filters(scope_id, status, JARGON_STATUSES)
        if record_ids is not None:
            keys = list(dict.fromkeys(record_ids))
            if any(not isinstance(key, str) for key in keys):
                raise ValueError('词条 ID 须为字符串')
            clauses.append('id IN (SELECT value FROM json_each(?))')
            params.append(json.dumps(keys))
        if status is None:
            clauses.append("status!='deleted'")
        return self._search_text(self._list("jargon", clauses, params, "updated_at DESC,rowid DESC"), q, ("term", "meaning", "topic", "example"))

    def get_jargon(self, id: str) -> dict:
        return self._get("jargon", id)

    def update_jargon(self, id: str, patch: dict) -> dict:
        patch = _data(patch)
        with self._lock, self._conn:
            old = self.get_jargon(id)
            if old["status"] == "deleted":
                raise ValueError("已删除词条不能恢复，请创建新词条")
            if patch.get("status") == "deleted":
                return self.delete_jargon(id)
            record = {**old, **patch, "id": id, "version": old["version"] + 1,
                      "created_at": old["created_at"], "updated_at": utc_now()}
            record["blocked_source_ids"] = list(dict.fromkeys(old.get("blocked_source_ids", [])
                + _strings(patch.get("blocked_source_ids", []), "blocked_source_ids")))
            if (("meaning" in patch and patch["meaning"] != old["meaning"])
                    or patch.get("status") in {"disabled", "rejected"}):
                record["blocked_source_ids"] = list(dict.fromkeys(
                    record["blocked_source_ids"] + old.get("source_ids", [])
                ))
            self._prepare_jargon(record)
            self.get_scope(record["scope_id"])
            return self._save_jargon(record)

    def delete_jargon(self, id: str) -> dict:
        with self._lock, self._conn:
            old = self.get_jargon(id)
            if old["status"] == "deleted":
                return old
            record = {"id": id, "scope_id": old["scope_id"], "term": "", "meaning": "", "topic": "", "example": "",
                      "entry_type": old.get("entry_type", "jargon"),
                      "source_ids": [], "status": "deleted", "use_allowed": False, "created_by": old["created_by"],
                      "blocked_source_ids": list(dict.fromkeys(old.get("blocked_source_ids", []) + old.get("source_ids", []))),
                      "version": old["version"] + 1, "created_at": old["created_at"], "updated_at": utc_now()}
            self._conn.execute("DELETE FROM jargon_versions WHERE jargon_id=?", (id,))
            return self._save_jargon(record)

    def jargon_visible(self, scope_id: str, record: dict) -> bool:
        if record.get('scope_id') == scope_id:
            return True
        config = self._timezone_settings.get() if self._timezone_settings else {}
        if not config or config.get('language', {}).get('group_isolation', False):
            return False
        origin = record.get('scope_id', '')
        if ':group:' not in scope_id or ':group:' not in origin or record.get('entry_type', 'jargon') != 'jargon':
            return False
        try:
            return self.get_scope(origin).get('enabled', True) and self.get_scope(scope_id).get('enabled', True)
        except KeyError:
            return False

    def match_jargon(self, scope_id: str, text: str, limit: int = 6) -> list[dict]:
        limit, text = _limit(limit, 50), _text(text, "text", required=False)
        matches = []
        with self._lock:
            rows = self._conn.execute("SELECT data FROM jargon WHERE status='approved' AND term<>'' AND instr(lower(?),lower(term))>0 ORDER BY (scope_id=?) DESC,updated_at DESC LIMIT 200",(text,scope_id)).fetchall()
        for row in rows:
            record = json.loads(row[0])
            if not self.jargon_visible(scope_id, record):
                continue
            if record.get("entry_type", "jargon") == "expression":
                continue
            match = term_pattern(record["term"]).search(text)
            if match:
                matches.append((match.start(), -len(record["term"]), record))
        matches.sort(key=lambda item: (item[0], item[1], item[2]["id"]))
        return [record for _, _, record in matches[:limit]]

    def _prepare_task(self, record: dict) -> dict:
        from .timeparse import validate_calendar
        for field in ("scope_id", "user_id", "title"):
            record[field] = _text(record[field], field)
        _choice(record["kind"], {"todo", "reminder"}, "kind")
        _choice(record["status"], TASK_STATUSES, "status")
        _choice(record["repeat"], {"none", "daily", "weekly"}, "repeat")
        _choice(record["delivery_status"], {"pending", "delivered", "failed"}, "delivery_status")
        record["due_at"] = _iso(record.get("due_at"), "due_at")
        if record["kind"] == "reminder" and record["due_at"] is None:
            raise ValueError("提醒必须设置 due_at")
        if record["repeat"] != "none" and record["due_at"] is None:
            raise ValueError("重复任务必须设置 due_at")
        if record['due_at']:
            validate_calendar(record, self._timezone_settings)
        key = record.get("idempotency_key")
        record["idempotency_key"] = _text(key, "idempotency_key", required=False) or None if key is not None else None
        record["error"] = _text(record.get("error", ""), "error", required=False)
        return record

    def create_task(self, data: dict) -> dict:
        incoming, now = _data(data), utc_now()
        key = incoming.get("idempotency_key")
        if key is not None:
            key = _text(key, "idempotency_key", required=False) or None
        with self._lock, self._conn:
            if key:
                existing = self._conn.execute("SELECT data FROM tasks WHERE idempotency_key=?", (key,)).fetchone()
                if existing:
                    return json.loads(existing[0])
            record = {"scope_id": "web:default", "user_id": "owner", "kind": "todo", "status": "pending",
                      "due_at": None, "repeat": "none", "delivery_status": "pending", "result": "", "error": "",
                      **incoming, "idempotency_key": key, "id": _text(incoming.get("id") or str(uuid4()), "id"),
                      "created_at": now, "updated_at": now}
            self._prepare_task(record)
            if self._conn.execute("SELECT 1 FROM tasks WHERE id=?", (record["id"],)).fetchone():
                raise ValueError("任务 ID 已存在")
            self.get_scope(record["scope_id"])
            return self._write("tasks", record, ("scope_id", "status", "due_at", "idempotency_key", "created_at", "updated_at"))

    def list_tasks(self, scope_id: str | None = None, status: str | None = None) -> list[dict]:
        clauses, params = self._filters(scope_id, status, TASK_STATUSES)
        return self._list("tasks", clauses, params, "created_at DESC,rowid DESC")

    def get_task(self, id: str) -> dict:
        return self._get("tasks", id)

    def update_task(self, id: str, patch: dict) -> dict:
        patch = _data(patch)
        with self._lock, self._conn:
            old = self.get_task(id)
            record = {**old, **patch, "id": id, "created_at": old["created_at"], "updated_at": utc_now()}
            if record.get('due_at') and (('due_at' in patch and patch['due_at'] != old.get('due_at'))
                                          or ('timezone' in patch and patch['timezone'] != old.get('timezone'))):
                from .timeparse import calendar_fields
                calendar = calendar_fields(record['due_at'], self._timezone_settings, timezone_name=record.get('timezone'))
                for key, value in calendar.items():
                    if key not in patch:
                        record[key] = value
            self._prepare_task(record)
            self.get_scope(record["scope_id"])
            try:
                return self._write("tasks", record, ("scope_id", "status", "due_at", "idempotency_key", "created_at", "updated_at"))
            except sqlite3.IntegrityError as exc:
                raise ValueError("idempotency_key 已被其他任务使用") from exc

    def due_tasks(self, now_iso: str) -> list[dict]:
        now = _iso(now_iso, "now_iso", nullable=False)
        records = self._list("tasks", ["due_at IS NOT NULL", "due_at<=?", "status IN ('pending','running')"], [now], "due_at,created_at,rowid")
        return [record for record in records if record["kind"] == "reminder" and record["delivery_status"] != "delivered"]

    @staticmethod
    def _filters(scope_id: str | None, status: str | None, statuses: set[str]) -> tuple[list[str], list]:
        clauses, params = [], []
        if scope_id is not None:
            clauses.append("scope_id=?")
            params.append(scope_id)
        if status is not None:
            _choice(status, statuses, "status")
            clauses.append("status=?")
            params.append(status)
        return clauses, params

    @staticmethod
    def _search_text(records: list[dict], q: str, fields: tuple[str, ...]) -> list[dict]:
        query = _text(q, "q", required=False).casefold()
        return records if not query else [record for record in records if any(query in str(record.get(field, "")).casefold() for field in fields)]

    def record_usage(self, data: dict) -> dict:
        incoming = _redact(_data(data))
        input_tokens = incoming.get("input_tokens", incoming.get("prompt_tokens", 0))
        output_tokens = incoming.get("output_tokens", incoming.get("completion_tokens", 0))
        for name, value in (("input_tokens", input_tokens), ("output_tokens", output_tokens)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} 必须为非负整数")
        record = {**incoming, "id": str(uuid4()), "created_at": _iso(incoming.get("created_at") or utc_now(), "created_at", nullable=False),
                  "input_tokens": input_tokens, "output_tokens": output_tokens,
                  "cost": _number(incoming.get("cost", 0.0), "cost")}
        with self._lock, self._conn:
            return self._write("usage", record, ("created_at", "input_tokens", "output_tokens", "cost"))

    def mark_warm_hit(self, usage_id):
        with self._lock, self._conn:
            self._conn.execute("""UPDATE usage SET data=json_set(data,'$.warm_hit',json('true'))
                WHERE id=? AND json_extract(data,'$.purpose')='embedding_warm'""", (usage_id,))

    def list_usage(self, limit: int = 100) -> list[dict]:
        limit = _limit(limit, 10000)
        with self._lock:
            rows = self._conn.execute("SELECT data FROM usage ORDER BY created_at DESC,rowid DESC LIMIT ?", (limit,)).fetchall()
            return [json.loads(row[0]) for row in rows]

    def usage_totals(self, scope_id: str | None = None, day: date | datetime | str | None = None) -> dict:
        """Aggregate the configured calendar day, without list limits.

        The default remains UTC+8; aware datetimes use the selected timezone.
        """
        zone = config_zone(self._timezone_settings)
        if day is None:
            selected = datetime.now(zone).date()
        elif isinstance(day, datetime):
            selected = (day.replace(tzinfo=zone) if day.tzinfo is None else day.astimezone(zone)).date()
        elif isinstance(day, date):
            selected = day
        elif isinstance(day, str):
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                    raise ValueError()
                selected = date.fromisoformat(day)
            except ValueError as exc:
                raise ValueError("day 必须为有效的 YYYY-MM-DD 日期") from exc
        else:
            raise ValueError("day 必须为日期、时间或 YYYY-MM-DD 字符串")
        try:
            start = datetime.combine(selected, datetime.min.time(), tzinfo=zone)
            start_iso = _iso(start.isoformat(), "day")
            end_iso = _iso((start + timedelta(days=1)).isoformat(), "day")
        except (OverflowError, ValueError) as exc:
            raise ValueError("day 超出可聚合日期范围") from exc
        clauses, params = ["created_at>=?", "created_at<?"], [start_iso, end_iso]
        if scope_id is not None:
            clauses.append("json_extract(data,'$.scope_id')=?")
            params.append(_text(scope_id, "scope_id"))
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(input_tokens),0),COALESCE(SUM(output_tokens),0),COALESCE(SUM(cost),0) "
                "FROM usage WHERE " + " AND ".join(clauses), params,
            ).fetchone()
            input_tokens, output_tokens, cost = int(row[0]), int(row[1]), float(row[2])
            return {"input_tokens": input_tokens, "output_tokens": output_tokens,
                    "tokens": input_tokens + output_tokens, "cost": cost}

    def add_event(self, kind: str, message: str, **details: Any) -> dict:
        kind, message = _text(kind, "kind"), _text(message, "message", required=False)
        record = {"id": str(uuid4()), "kind": kind, "message": message, "details": _redact(_data(details)), "created_at": utc_now()}
        with self._lock, self._conn:
            return self._write("events", record, ("created_at", "kind"))

    def add_exception(self, kind: str, message: str, exc: BaseException, **details) -> dict:
        error_id = uuid4().hex[:12]
        clean = getattr(self, 'exception_redactor', None)
        if clean is None:
            # A standalone bridge may not have installed the settings redactor.
            # Keep frame locations, but never persist raw source lines/messages.
            trace = '\n'.join(f'  File "{f.filename}", line {f.lineno}, in {f.name}'
                              for f in traceback.extract_tb(exc.__traceback__)) + '\n' + type(exc).__name__
            clean = lambda value: '[异常内容未记录：脱敏器尚未初始化]'
        else:
            trace = clean(''.join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
        details.update(error=type(exc).__name__, error_id=error_id,
                       error_message=clean(str(exc))[:1000], traceback=trace[-18000:])
        # Why a model service refused (its own short reason), kept only in the local log.
        upstream = getattr(exc, 'upstream_message', '')
        if isinstance(upstream, str) and upstream:
            details['upstream'] = clean(upstream)[:300]
        status = getattr(exc, 'status_code', None)
        if type(status) is int and 'status' not in details:
            details['status'] = status
        logging.getLogger('shiori.runtime').error('%s [%s]\n%s', message, error_id, trace[-18000:])
        return self.add_event(kind, message, **details)

    def last_event(self, kind: str) -> dict | None:
        """The most recent event of one kind, however long ago it was."""
        with self._lock:
            row = self._conn.execute("SELECT data FROM events WHERE kind=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
                                     (_text(kind, "kind"),)).fetchone()
            return json.loads(row[0]) if row else None

    def list_events(self, limit: int = 50) -> list[dict]:
        limit = _limit(limit)
        with self._lock:
            rows = self._conn.execute("SELECT data FROM events ORDER BY created_at DESC,rowid DESC LIMIT ?", (limit,)).fetchall()
            return [json.loads(row[0]) for row in rows]

    def memory_events(self, kind: str, scope_id: str, user_id: str | None = None, limit: int = 200) -> list[dict]:
        """Bounded derived metadata in schema-1's existing events table."""
        if kind not in {"memory_use", "memory_organization"}:
            raise ValueError("不支持的记忆事件类型")
        clauses, params = ["kind=?", "json_extract(data,'$.details.scope_id')=?"], [kind, scope_id]
        if user_id is not None:
            clauses.append("json_extract(data,'$.details.user_id')=?")
            params.append(user_id)
        with self._lock:
            return self._list("events", clauses, params, f"rowid DESC LIMIT {_limit(limit, 1000)}")

    def reply_images(self, scope_id: str, message_ids, since: str | None = None) -> dict[str, list[dict]]:
        """Pictures sent, or promised and not drawn, after the given replies:
        {reply id: [{sent, description, reason}]}, oldest first."""
        wanted = set(message_ids)
        if not wanted:
            return {}
        clauses = ["kind IN (?, ?)", "json_extract(data,'$.details.scope_id')=?"]
        params = ["reply_image_sent", "reply_image_failed", scope_id]
        if since:
            clauses.append("created_at>=?")
            params.append(since)
        with self._lock:
            events = self._list("events", clauses, params, "created_at, rowid LIMIT 200")
        found: dict[str, list[dict]] = {}
        for event in events:
            details = event.get("details") or {}
            if details.get("assistant_message_id") in wanted:
                found.setdefault(details["assistant_message_id"], []).append(
                    {"sent": event.get("kind") == "reply_image_sent", "description": str(details.get("description") or ""),
                     "reason": str(details.get("reason") or "")})
        return found

    def record_memory_use(self, scope_id: str, user_id: str, versions: dict[str, int], request_id: str, *, scope_allowed=None) -> dict:
        """Reinforce actual use without editing facts or their dependency IDs."""
        if not isinstance(versions, dict) or len(versions) > 32 or any(not isinstance(key, str) or type(value) is not int or value < 1 for key, value in versions.items()):
            raise ValueError("记忆引用最多 32 条，须含实际版本")
        request_id = _text(request_id, "request_id")
        if len(request_id) > 240:
            raise ValueError("request_id 过长")
        request_hash = hashlib.sha256(request_id.encode()).hexdigest()
        now, used = utc_now(), []
        with self._lock, self._conn:
            candidates = []
            for key in versions:
                try: candidates.append(self.get_memory(key))
                except KeyError: pass
            visible = {record["id"]: record for record in self._allowed_memories(scope_id, user_id, scope_allowed=scope_allowed, roots=candidates)}
            for record_id, version in versions.items():
                current = visible.get(record_id)
                if not current or current["version"] != version:
                    continue
                identity = _json([scope_id, user_id, record_id, version])
                event_id = "memory-use:" + hashlib.sha256(identity.encode()).hexdigest()
                try:
                    event = self._get("events", event_id)
                    previous = event["details"]
                except KeyError:
                    event, previous = {"id": event_id, "created_at": now}, {}
                requests = previous.get("requests", [])
                if request_hash in requests:
                    continue
                details = {"scope_id": scope_id, "user_id": user_id, "memory_id": record_id, "memory_version": version,
                           "count": min(1000000, int(previous.get("count", 0)) + 1), "last_used_at": now,
                           "requests": (requests + [request_hash])[-64:]}
                self._write("events", {**event, "kind": "memory_use", "message": "已使用当前授权记忆", "details": details}, ("created_at", "kind"))
                used.append(record_id)
        return {"used": used, "count": len(used)}

    def memory_use_stats(self, scope_id: str, user_id: str) -> dict[str, dict]:
        result = {}
        for event in self.memory_events("memory_use", scope_id, user_id, limit=512):
            details = event["details"]
            # The query is newest-first: never let an older fact version win.
            result.setdefault(details["memory_id"], {key: details[key] for key in ("memory_version", "count", "last_used_at")})
        return result

    def backup(self, destination: Path, include_messages: bool = True, *, progress=None, cancelled=None) -> Path:
        destination = Path(destination)
        if destination.is_dir():
            destination = destination / "qunyu.db"
        if destination.resolve() == self.path.resolve():
            raise ValueError("备份不能覆盖正在使用的数据库")
        _boolean(include_messages, "include_messages")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + f".{uuid4().hex}.tmp")
        def check():
            if cancelled is not None and cancelled():
                raise InterruptedError('备份已取消')
        def report(phase, done=0, total=0):
            check()
            if progress is not None:
                progress(phase, done, total)
        try:
            check()
            target = sqlite3.connect(temporary)
            try:
                # Only the consistent snapshot needs the live connection lock.
                # Redaction/compaction operate exclusively on its private copy.
                with self._lock:
                    self._conn.backup(target, pages=256,
                        progress=lambda status, remaining, total: report('snapshot', total - remaining, total))
                target.set_progress_handler(lambda: int(cancelled is not None and cancelled()), 1000)
                with target:
                    if not include_messages:
                        target.execute("DELETE FROM messages")
                        self._clear_life_chat(target)
                    total = sum(target.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] for table in TABLES)
                    processed = 0
                    report('sanitize', processed, total)
                    for table in TABLES:
                        cursor = target.execute(f"SELECT rowid,data FROM {table}")
                        while rows := cursor.fetchmany(128):
                            check()
                            for rowid, payload in rows:
                                cleaned = _json(_redact(json.loads(payload)))
                                if cleaned != payload:
                                    target.execute(f"UPDATE {table} SET data=? WHERE rowid=?", (cleaned, rowid))
                            processed += len(rows)
                            report('sanitize', processed, total)
                report('compact', total, total)
                target.execute("PRAGMA journal_mode=DELETE")
                target.execute("VACUUM")
                check()
            finally:
                target.close()
            os.replace(temporary, destination)
            return destination
        finally:
            temporary.unlink(missing_ok=True)

    def close(self) -> None:
        self._memory_search_stop.set()
        with self._lock:
            worker = self._memory_search_thread
            if not self._closed:
                if self._memory_search is not None:
                    self._memory_search.close()
                    self._memory_search = None
                self._conn.close()
                self._closed = True
        if worker is not None and worker is not threading.current_thread():
            worker.join()

    def restore_from(self, candidate: Path, *, validate_only=False) -> dict:
        """Validate an exact-schema snapshot, then restore into this live object.

        The caller stops workers and writes its pre-restore backup. Validation
        happens entirely before SQLite's online backup touches the live DB.
        """
        candidate = Path(candidate)
        if candidate.resolve() == self.path.resolve() or not candidate.is_file():
            raise ValueError("恢复文件无效")
        source = None
        try:
            source = sqlite3.connect(candidate.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
            with self._lock:
                version = self._conn.execute("PRAGMA user_version").fetchone()[0]
                current = self._conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
            # Candidate validation traverses only the private read-only snapshot;
            # leave the live Store available while inspecting a large backup.
            if source.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("备份数据库完整性校验失败")
            if source.execute("PRAGMA user_version").fetchone()[0] != version:
                raise ValueError("备份数据库版本不兼容")
            objects = source.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
            if any(row[0] in {"trigger", "view"} for row in objects):
                raise ValueError("备份不得含有触发器或视图")
            signature = lambda rows: [(row[0], row[1], " ".join((row[2] or "").split())) for row in rows]
            # Only these additive performance indexes may be absent from
            # older schema-1 backups. Any present index must still match
            # its exact trusted definition; no arbitrary schema is allowed.
            history_indexes = {'messages_origin_day', 'messages_extraction_cursor', 'messages_onebot_provenance', 'events_kind_time',
                               'events_time'}
            # Schedule storage is an additive extension. Older backups may
            # omit it, but every included table/index still has to match
            # the exact trusted schema created by this application.
            life_tables = {'life_settings', 'life_personas', 'life_jobs', 'life_calls',
                           'life_diaries', 'life_materials', 'character_schedule_queue'}
            life_indexes = {'life_calls_day', 'life_diaries_persona', 'life_materials_day',
                            'character_schedule_queue_pending'}
            workspace_tables = {'chat_projects'}
            optional_names = history_indexes | life_tables | life_indexes | workspace_tables
            missing = optional_names - {row[1] for row in objects}
            expected = [row for row in current if row[1] not in missing]
            if signature(objects) != signature(expected):
                raise ValueError("备份数据库结构不兼容")
            tables = {row[1] for row in objects if row[0] == "table"}
            if tables - life_tables - workspace_tables != set(TABLES) - workspace_tables:
                raise ValueError("备份包含未允许的表")
            for table in (name for name in TABLES if name in tables):
                columns = [row[1] for row in source.execute(f"PRAGMA table_info({table})")]
                for row in source.execute(f"SELECT * FROM {table}"):
                    payload = json.loads(row[columns.index("data")])
                    if not isinstance(payload, dict):
                        raise ValueError("备份记录格式无效")
                    for column, value in zip(columns, row):
                        if column == "created_at" and table.endswith("_versions"):
                            expected = payload.get("updated_at")
                        else:
                            expected = payload.get(column)
                        if column != "data" and column not in {"memory_id", "jargon_id"} and expected != value:
                            raise ValueError("备份记录索引与正文不一致")
            for table in tables & life_tables:
                columns = [row[1] for row in source.execute(f'PRAGMA table_info({table})')]
                field = 'payload' if table == 'character_schedule_queue' else 'data' if 'data' in columns else None
                if field:
                    for raw in source.execute(f'SELECT {field} FROM {table}'):
                        payload = json.loads(raw[0])
                        expected_type = list if field == 'payload' else dict
                        if not isinstance(payload, expected_type):
                            raise ValueError('日程备份记录格式无效')
                        if field == 'payload' and (len(payload) > 8 or any(not isinstance(item, dict) for item in payload)):
                            raise ValueError('日程待回来源格式无效')
            if validate_only:
                return {'valid': True}
            with self._lock:
                latest = self._conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
                if signature(latest) != signature(current):
                    raise ValueError("数据库结构已变化，请重新恢复备份")
                source.backup(self._conn)
                for row in current:
                    if row[0] == 'table' and row[1] in missing and row[1] in (life_tables | workspace_tables):
                        self._conn.execute(row[2])
                for row in current:
                    if row[0] == 'index' and row[1] in missing:
                        self._conn.execute(row[2])
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._memory_search_dirty = None
                self._memory_revision += 1
                self._init_blocked_source_tracking()
                self._init_memory_search_tracking()
                self._seed()
                return self.stats()
        except (sqlite3.DatabaseError, json.JSONDecodeError, TypeError) as exc:
            raise ValueError("无法读取有效的Shiori数据库备份") from exc
        finally:
            if source is not None:
                source.close()
