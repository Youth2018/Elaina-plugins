"""群聊日报 v2.5.0 — 全量群消息统计 + Markdown 日报 + Web 管理面板

- @interceptor 记录群聊消息到 SQLite (data/messages.db)
- 指令: 日报 / 日报 YYYY-MM-DD / 日报诊断
- 统计周期默认 04:00 ~ 次日 04:00
- Web 面板: 定时推送时间设置 + 发起角色配置 (群主/管理员/普通群员)
- 配置持久化 (data/群聊日报.yaml) + mtime 热重载 (无需重启即时生效)
- 角色权限校验与事件 member_role 字段关联
"""

import asyncio
import os
import re
import sqlite3
import threading
import time
import traceback
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from aiohttp import web

import core.plugin.context as _ctx_mod
from core.base.config import cfg
from core.base.logger import PLUGIN, get_logger, report_error
from core.bot.manager import _bot_manager_ref
from core.plugin.decorators import handler, interceptor, on_load, on_unload
from core.plugin.web_pages import register_page, register_route, unregister_page

__plugin_meta__ = {
    'name': '群聊日报',
    'author': 'Astudlox',
    'description': '群聊消息全量统计, 生成 Markdown 日报 (话唠/在线感/回声/高频词/动向/节奏), 含 Web 面板/定时推送/角色权限',
    'version': '2.5.0',
    'license': 'MIT',
}

log = get_logger(PLUGIN, '群聊日报')
ctx = _ctx_mod.ctx

_CONFIG_FILE = '群聊日报.yaml'
_DB_RETENTION_DAYS = 30
_SLOT_MINUTES = 30

# Web 面板 / 路由 / 角色常量
_PAGE_KEY = 'group-daily-report'
_API = '/api/ext/group_daily_report'
_ICON = (
    '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>'
    '<polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/>'
    '<line x1="8" y1="17" x2="16" y2="17"/></svg>'
)
ROLE_KEYS = ('owner', 'admin', 'member')
ROLE_LABELS = {'owner': '群主', 'admin': '管理员', 'member': '普通群员'}
_TIME_RE = re.compile(r'^([01]?\d|2[0-3]):([0-5]\d)$')

DEFAULT_CONFIG = {
    'cycle_start_hour': 4,
    'min_word_freq': 3,
    'max_top_words': 10,
    'echo_min_users': 2,
    'echo_min_count': 2,
    'inactive_days': 7,
    'push_enabled': False,
    'push_times': [],
    'allowed_roles': ['owner', 'admin', 'member'],
    'stop_words': [
        '的', '了', '是', '在', '我', '有', '和', '就', '不', '人', '都', '一', '一个',
        '上', '也', '很', '到', '说', '要', '去', '你', '会', '着', '没有', '看', '好',
        '自己', '这', '那', '吗', '吧', '啊', '呢', '哦', '嗯', '哈', '呀', '么', '什么',
        '怎么', '为什么', '可以', '这个', '那个', '还是', '但是', '如果', '因为', '所以',
        '然后', '已经', '真的', '感觉', '知道', '觉得', '没有', '不是', '就是', '还是',
        '哈哈', '哈哈哈', '哈哈哈哈', 'www', 'awsl', 'orz', 'emoji', '图片',
    ],
}

# ==================== SQLite 存储 ====================

_conn_lock = threading.Lock()
_conn: sqlite3.Connection | None = None


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        path = ctx.get_data_path('messages.db')
        _conn = sqlite3.connect(path, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute('PRAGMA journal_mode=WAL')
        _conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id    TEXT,
                user_id     TEXT,
                nickname    TEXT,
                content     TEXT,
                raw_content TEXT,
                msg_type    TEXT,
                event_type  TEXT,
                timestamp   INTEGER,
                message_id  TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_group_ts ON messages(group_id, timestamp);
            """
        )
        _conn.commit()
    return _conn


def _append_message(group_id: str, msg_record: dict):
    with _conn_lock:
        _db().execute(
            'INSERT INTO messages (group_id, user_id, nickname, content, raw_content, '
            'msg_type, event_type, timestamp, message_id) VALUES (?,?,?,?,?,?,?,?,?)',
            (
                group_id,
                msg_record.get('user_id', ''),
                msg_record.get('nickname', ''),
                msg_record.get('content', ''),
                msg_record.get('raw_content', ''),
                msg_record.get('msg_type', 'text'),
                msg_record.get('event_type', ''),
                int(msg_record.get('timestamp', 0) or 0),
                msg_record.get('message_id', ''),
            ),
        )
        _db().commit()


def _load_messages_range(group_id: str, start_ts: int, end_ts: int) -> list:
    with _conn_lock:
        rows = _db().execute(
            'SELECT user_id, nickname, content, raw_content, msg_type, event_type, '
            'timestamp, message_id FROM messages '
            'WHERE group_id=? AND timestamp>=? AND timestamp<? ORDER BY timestamp ASC',
            (group_id, int(start_ts), int(end_ts)),
        ).fetchall()
    return [dict(r) for r in rows]


def _count_group_total(group_id: str) -> int:
    with _conn_lock:
        return _db().execute(
            'SELECT COUNT(*) AS c FROM messages WHERE group_id=?', (group_id,)
        ).fetchone()['c']


def _active_groups_in_range(start_ts: int, end_ts: int) -> list[str]:
    """返回 [start, end) 内有消息记录的去重群号 (用于定时推送)。"""
    with _conn_lock:
        rows = _db().execute(
            "SELECT DISTINCT group_id FROM messages "
            "WHERE timestamp>=? AND timestamp<? AND group_id IS NOT NULL AND group_id != ''",
            (int(start_ts), int(end_ts)),
        ).fetchall()
    return [r['group_id'] for r in rows if r['group_id']]


def _prune_old(days: int = _DB_RETENTION_DAYS):
    cutoff = int(time.time()) - days * 86400
    try:
        with _conn_lock:
            _db().execute('DELETE FROM messages WHERE timestamp < ?', (cutoff,))
            _db().commit()
    except Exception as e:
        log.debug(f'清理旧消息失败: {e}')


def _close_db():
    global _conn
    with _conn_lock:
        if _conn is not None:
            try:
                _conn.close()
            except Exception:
                pass
            _conn = None


# ==================== 配置校验 / 角色 ====================

def _normalize_time(value) -> str:
    """校验并规范化 HH:MM (00:00~23:59)，非法抛 ValueError。"""
    if not isinstance(value, str):
        raise ValueError(f'时间必须是字符串: {value!r}')
    m = _TIME_RE.match(value.strip())
    if not m:
        raise ValueError(f'时间格式非法: {value!r} (应为 HH:MM, 00:00~23:59)')
    return f'{int(m.group(1)):02d}:{m.group(2)}'


def _validate_push_times(times) -> list[str]:
    """严格校验推送时间列表 (用于面板提交)，去重并排序。"""
    if not isinstance(times, list):
        raise ValueError('推送时间必须是数组')
    out: list[str] = []
    for t in times:
        ct = _normalize_time(t)
        if ct not in out:
            out.append(ct)
    return sorted(out)


def _validate_roles(roles) -> list[str]:
    """严格校验角色列表 (用于面板提交)，至少一个，去重。"""
    if not isinstance(roles, list):
        raise ValueError('发起角色必须是数组')
    out: list[str] = []
    for r in roles:
        rr = str(r).strip().lower()
        if rr not in ROLE_KEYS:
            raise ValueError(f'未知角色: {r!r} (允许: owner/admin/member)')
        if rr not in out:
            out.append(rr)
    if not out:
        raise ValueError('至少需要选择一个可发起日报的角色')
    return [k for k in ROLE_KEYS if k in out]


def _validate_hour(value) -> int:
    try:
        h = int(value)
    except (ValueError, TypeError):
        raise ValueError('统计周期起点必须是 0~23 的整数')
    if not 0 <= h <= 23:
        raise ValueError('统计周期起点必须在 0~23 之间')
    return h


def _sanitize_push_times(times) -> list[str]:
    """宽容解析 (用于加载)，丢弃非法项。"""
    out: list[str] = []
    if isinstance(times, list):
        for t in times:
            try:
                ct = _normalize_time(t)
            except (ValueError, TypeError):
                continue
            if ct not in out:
                out.append(ct)
    return sorted(out)


def _sanitize_roles(roles) -> list[str]:
    """宽容解析 (用于加载)，非法/为空时回退到全部角色。"""
    out: list[str] = []
    if isinstance(roles, list):
        for r in roles:
            rr = str(r).strip().lower()
            if rr in ROLE_KEYS and rr not in out:
                out.append(rr)
    if not out:
        return list(ROLE_KEYS)
    return [k for k in ROLE_KEYS if k in out]


def _resolve_role(event) -> str:
    """把事件 member_role 字段归一化为 owner/admin/member。

    QQ 群机器人 author.member_role 可能为空或多种形式 (字符串/频道角色 ID)，
    统一映射，未知一律按普通群员处理。
    """
    raw = str(getattr(event, 'member_role', '') or '').strip().lower()
    if raw in ('owner', 'creator', 'master', 'group_owner', '群主', '4'):
        return 'owner'
    if raw in ('admin', 'administrator', 'manager', 'admins', '管理员', '2', '5'):
        return 'admin'
    return 'member'


def _is_master(event) -> bool:
    """事件用户是否为机器人 owner (owner_ids 中)，master 始终可发起。"""
    try:
        bot_cfg = cfg.get_bot_config(getattr(event, 'appid', '') or '') or {}
        owner_ids = bot_cfg.get('owner_ids') or []
        uid = getattr(event, 'user_id', '') or ''
        return bool(uid) and uid in owner_ids
    except Exception:
        return False


def _check_permission(event, config: dict) -> tuple[bool, str]:
    """返回 (是否允许, 归一化角色)。master 始终允许。"""
    role = _resolve_role(event)
    if _is_master(event):
        return True, role
    allowed = config.get('allowed_roles') or list(ROLE_KEYS)
    return role in allowed, role


# ==================== 配置存储 (mtime 热重载) ====================

class ConfigStore:
    """YAML 配置 + 内存缓存 + 基于 mtime 的热重载 (框架仅监视 .py)。"""

    def __init__(self):
        self._config: dict = dict(DEFAULT_CONFIG)
        self._mtime: float = 0.0
        self._path: str = ''
        self._loaded: bool = False
        self._lock = asyncio.Lock()

    def _sanitize(self, data) -> dict:
        merged = dict(DEFAULT_CONFIG)
        if isinstance(data, dict):
            merged.update(data)
        if not isinstance(merged.get('stop_words'), list):
            merged['stop_words'] = list(DEFAULT_CONFIG['stop_words'])
        merged['push_enabled'] = bool(merged.get('push_enabled', False))
        merged['push_times'] = _sanitize_push_times(merged.get('push_times'))
        merged['allowed_roles'] = _sanitize_roles(merged.get('allowed_roles'))
        for k in ('cycle_start_hour', 'min_word_freq', 'max_top_words',
                  'echo_min_users', 'echo_min_count', 'inactive_days'):
            try:
                merged[k] = int(merged.get(k, DEFAULT_CONFIG[k]))
            except (ValueError, TypeError):
                merged[k] = DEFAULT_CONFIG[k]
        merged['cycle_start_hour'] = min(23, max(0, merged['cycle_start_hour']))
        return merged

    async def init(self):
        self._path = ctx.get_data_path(_CONFIG_FILE)
        ctx.ensure_config(DEFAULT_CONFIG, _CONFIG_FILE)
        await self.maybe_reload(force=True)

    def _current_mtime(self) -> float:
        try:
            return os.path.getmtime(self._path) if self._path else 0.0
        except OSError:
            return 0.0

    async def maybe_reload(self, force: bool = False):
        mt = self._current_mtime()
        if not force and self._loaded and mt == self._mtime:
            return
        data = await ctx.read_config_async(_CONFIG_FILE) or {}
        sanitized = self._sanitize(data)
        async with self._lock:
            self._config = sanitized
            self._mtime = mt
            self._loaded = True

    def snapshot(self) -> dict:
        return dict(self._config)

    async def update(self, patch: dict) -> dict:
        """校验并持久化补丁配置，成功后即时生效。非法抛 ValueError。"""
        new_cfg = dict(self._config)
        if 'push_enabled' in patch:
            new_cfg['push_enabled'] = bool(patch['push_enabled'])
        if 'push_times' in patch:
            new_cfg['push_times'] = _validate_push_times(patch['push_times'])
        if 'allowed_roles' in patch:
            new_cfg['allowed_roles'] = _validate_roles(patch['allowed_roles'])
        if 'cycle_start_hour' in patch:
            new_cfg['cycle_start_hour'] = _validate_hour(patch['cycle_start_hour'])
        async with self._lock:
            await ctx.save_config_async(new_cfg, _CONFIG_FILE)
            self._config = new_cfg
            self._mtime = self._current_mtime()
            self._loaded = True
            return dict(new_cfg)


store = ConfigStore()


# ==================== 配置 / 工具 ====================

def _safe_config() -> dict:
    if store._loaded:
        return store.snapshot()
    data = ctx.read_config(_CONFIG_FILE) or {}
    return store._sanitize(data)


def _parse_timestamp(raw) -> int:
    if raw is None or raw == '':
        return int(time.time())
    if isinstance(raw, (int, float)):
        return int(raw)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return int(time.time())
        try:
            if s.isdigit() or (s.replace('.', '', 1).isdigit() and s.count('.') <= 1):
                return int(float(s))
        except ValueError:
            pass
        for fmt in ('%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S.%f'):
            try:
                return int(datetime.strptime(s[:26], fmt).timestamp())
            except ValueError:
                continue
        try:
            return int(datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp())
        except ValueError:
            pass
    return int(time.time())


def _get_cycle_range(ref: datetime | None = None, cycle_hour: int = 4) -> tuple[datetime, datetime]:
    """返回 [start, end) 统计周期。ref 为周期内的任意时刻或指定日期中午。"""
    now = ref or datetime.now()
    start = now.replace(hour=cycle_hour, minute=0, second=0, microsecond=0)
    if now < start:
        start -= timedelta(days=1)
    end = start + timedelta(days=1)
    return start, end


def _get_cycle_for_date(date_str: str, cycle_hour: int = 4) -> tuple[datetime, datetime]:
    day = datetime.strptime(date_str, '%Y-%m-%d')
    start = day.replace(hour=cycle_hour, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


def _get_cycle_messages(group_id: str, start_dt: datetime, end_dt: datetime) -> list:
    return _load_messages_range(group_id, int(start_dt.timestamp()), int(end_dt.timestamp()))


_FACE_RE = re.compile(r'<faceType=\d+', re.I)
_EMOJI_PATTERNS = (
    re.compile(r'[\U0001F300-\U0001FAFF]'),
    re.compile(r'[\U00002600-\U000027BF]'),
    re.compile(r'[\U0001F600-\U0001F64F]'),
)
_KAO_RE = re.compile(r'^[^\u4e00-\u9fffA-Za-z0-9\s]{1,12}$')
_CN_WORD_RE = re.compile(r'[\u4e00-\u9fff]{2,}')


def _detect_message_type(content: str, raw_content: str, attachments, image_url: str) -> str:
    raw = raw_content or ''
    if _FACE_RE.search(raw):
        return 'emoji'
    if image_url:
        return 'image'
    for att in attachments or []:
        ct = (att.get('content_type') or att.get('type') or '') if isinstance(att, dict) else ''
        if str(ct).lower().startswith('image'):
            return 'image'
    text = (content or '').strip()
    if not text:
        return 'other'
    if _KAO_RE.match(text):
        return 'emoji'
    for pat in _EMOJI_PATTERNS:
        if pat.search(text):
            return 'emoji'
    return 'text'


def _esc_attr(text: str) -> str:
    return str(text).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')


def _slot_label(dt: datetime) -> str:
    minute = (dt.minute // _SLOT_MINUTES) * _SLOT_MINUTES
    slot_start = dt.replace(minute=minute, second=0, microsecond=0)
    slot_end = slot_start + timedelta(minutes=_SLOT_MINUTES - 1)
    return f'{slot_start.strftime("%H:%M")}-{slot_end.strftime("%H:%M")}'


def _format_hours(hours: float) -> str:
    if abs(hours - round(hours)) < 0.05:
        return str(int(round(hours)))
    return f'{hours:.1f}'


def _nick(messages: list, user_id: str) -> str:
    for m in messages:
        if m.get('user_id') == user_id and m.get('nickname'):
            return m['nickname']
    return user_id[:8] + '****'


# ==================== 统计引擎 ====================

class StatsEngine:
    def __init__(self, group_id: str, start_dt: datetime, end_dt: datetime, config: dict | None = None):
        self.group_id = group_id
        self.start_dt = start_dt
        self.end_dt = end_dt
        self.config = config or _safe_config()
        self.cycle_label = (
            f'{start_dt.strftime("%Y-%m-%d %H:%M")} ~ {end_dt.strftime("%Y-%m-%d %H:%M")}'
        )
        self.messages = _get_cycle_messages(group_id, start_dt, end_dt)
        self.has_full = any(m.get('event_type') == 'GROUP_MESSAGE_CREATE' for m in self.messages)
        self.has_at = any(m.get('event_type') == 'GROUP_AT_MESSAGE_CREATE' for m in self.messages)
        log.info(f'[{group_id}] 周期 {self.cycle_label} 命中 {len(self.messages)} 条')

    @property
    def is_empty(self) -> bool:
        return not self.messages

    def source_label(self) -> str:
        if self.has_full:
            return '含全量消息'
        if self.has_at:
            return '仅@机器人消息'
        return '暂无有效来源标记'

    def overview(self) -> dict:
        users = {m['user_id'] for m in self.messages if m.get('user_id')}
        return {
            'total': len(self.messages),
            'users': len(users),
        }

    def characters(self) -> dict:
        user_counts = Counter(m['user_id'] for m in self.messages if m.get('user_id'))
        if not user_counts:
            return {}

        talker_id, talker_count = user_counts.most_common(1)[0]

        slots_by_user: dict[str, set[str]] = defaultdict(set)
        timestamps_by_user: dict[str, list[int]] = defaultdict(list)
        for m in self.messages:
            uid = m.get('user_id')
            ts = m.get('timestamp')
            if not uid or not ts:
                continue
            dt = datetime.fromtimestamp(int(ts))
            minute = (dt.minute // _SLOT_MINUTES) * _SLOT_MINUTES
            bucket = dt.replace(minute=minute, second=0, microsecond=0)
            slots_by_user[uid].add(bucket.isoformat())
            timestamps_by_user[uid].append(int(ts))

        online_id = max(
            slots_by_user.keys(),
            key=lambda u: (len(slots_by_user[u]), user_counts[u]),
        )
        online_slots = len(slots_by_user[online_id])
        online_hours = online_slots * (_SLOT_MINUTES / 60)
        ts_list = sorted(timestamps_by_user.get(online_id, []))
        if ts_list:
            span_start = datetime.fromtimestamp(ts_list[0]).strftime('%H:%M')
            span_end = datetime.fromtimestamp(ts_list[-1]).strftime('%H:%M')
            span_label = f'{span_start} - {span_end}'
        else:
            span_label = '--:-- - --:--'

        return {
            'talker': {
                'user_id': talker_id,
                'count': talker_count,
                'nickname': _nick(self.messages, talker_id),
            },
            'online': {
                'user_id': online_id,
                'slots': online_slots,
                'hours': online_hours,
                'span': span_label,
                'nickname': _nick(self.messages, online_id),
            },
        }

    def echoes(self) -> list[dict]:
        cfg = self.config
        min_users = int(cfg.get('echo_min_users', 2))
        min_count = int(cfg.get('echo_min_count', 2))
        content_users: dict[str, set[str]] = defaultdict(set)
        content_count: Counter = Counter()
        for m in self.messages:
            text = (m.get('content') or '').strip()
            uid = m.get('user_id')
            if not text or not uid or len(text) < 2:
                continue
            if m.get('msg_type') in ('image', 'other'):
                continue
            content_users[text].add(uid)
            content_count[text] += 1

        results = []
        for text, users in content_users.items():
            cnt = content_count[text]
            if len(users) >= min_users and cnt >= min_count:
                results.append({'text': text, 'users': len(users), 'count': cnt})
        results.sort(key=lambda x: (-x['count'], -x['users']))
        return results[:8]

    def top_words(self) -> list[tuple[str, int]]:
        cfg = self.config
        stop = set(cfg.get('stop_words') or [])
        min_freq = int(cfg.get('min_word_freq', 3))
        max_n = int(cfg.get('max_top_words', 10))
        counter: Counter = Counter()
        for m in self.messages:
            if m.get('msg_type') != 'text':
                continue
            text = (m.get('content') or '').strip()
            if not text:
                continue
            for word in _CN_WORD_RE.findall(text):
                if word in stop or len(word) < 2:
                    continue
                counter[word] += 1
        return [(w, c) for w, c in counter.most_common(max_n) if c >= min_freq]

    def member_moves(self) -> dict:
        """周期内发言的用户 vs 之前 inactive_days 天未发言的用户。"""
        inactive_days = int(self.config.get('inactive_days', 7))
        lookback_start = self.start_dt - timedelta(days=inactive_days)
        prior = _load_messages_range(
            self.group_id,
            int(lookback_start.timestamp()),
            int(self.start_dt.timestamp()),
        )
        prior_users = {m['user_id'] for m in prior if m.get('user_id')}
        current_users = {m['user_id'] for m in self.messages if m.get('user_id')}
        resurfaced = [u for u in current_users if u not in prior_users]
        return {'resurfaced': resurfaced, 'total_speakers': len(current_users)}

    def rhythm(self) -> dict:
        slot_counts: Counter = Counter()
        for m in self.messages:
            ts = m.get('timestamp')
            if not ts:
                continue
            dt = datetime.fromtimestamp(int(ts))
            slot_counts[_slot_label(dt)] += 1
        if not slot_counts:
            return {'peak_slot': '', 'peak_count': 0, 'slots': []}
        peak_slot, peak_count = slot_counts.most_common(1)[0]
        top_slots = slot_counts.most_common(5)
        return {'peak_slot': peak_slot, 'peak_count': peak_count, 'slots': top_slots}


# ==================== 报告生成 ====================

class ReportGenerator:
    def __init__(self, engine: StatsEngine, appid: str, trigger_user_id: str = ''):
        self.engine = engine
        self.appid = appid or ''
        self.trigger_user_id = trigger_user_id

    def _avatar(self, user_id: str, size: int = 20) -> str:
        return f'![头像 #{size}px #{size}px](https://q.qlogo.cn/qqapp/{self.appid}/{user_id}/640)'

    def _at(self, user_id: str) -> str:
        return f'<@{user_id}>'

    def generate(self) -> str:
        eng = self.engine
        if eng.is_empty:
            return (
                f'> 统计范围: {eng.cycle_label} ({eng.source_label()})\n\n'
                '本周期内暂无足够消息数据, 无法生成日报。\n\n'
                '提示: 请确认群已通过「全量申请」授权, 且机器人已运行一段时间以采集消息。'
            )

        ov = eng.overview()
        chars = eng.characters()
        echoes = eng.echoes()
        words = eng.top_words()
        moves = eng.member_moves()
        rhythm = eng.rhythm()

        lines = [
            '### 🌙 群聊日报',
            '',
            f'> 统计范围: {eng.cycle_label} ({eng.source_label()})',
            f'> 今天群里一共冒出了 **{ov["total"]}** 条消息, 共有 **{ov["users"]}** 位成员发言。',
            '',
            '### 📊 概览',
            '```概览',
            f'消息总数: {ov["total"]}',
            f'发言人数: {ov["users"]}',
            '```',
            '',
            '### 🏆 今日人物',
        ]

        if chars:
            talker = chars['talker']
            online = chars['online']
            lines.extend([
                f'今日话唠 {self._avatar(talker["user_id"])}',
                f'> {self._at(talker["user_id"])} 发了 **{talker["count"]}** 条消息',
                '> 今天这位明显没打算让群冷下来。',
                '',
                f'在线感最强 {self._avatar(online["user_id"])}',
                f'> {self._at(online["user_id"])} 约 **{_format_hours(online["hours"])}** 小时'
                f'（**{online["slots"]}** 个活跃片段, {online["span"]}）',
                '> 存在感拉满, 群里的时间线因你而延长。',
            ])
        else:
            lines.append('> 本周期数据不足以评选今日人物。')

        lines.extend(['', '### 🔁 群聊回声'])
        if echoes:
            for item in echoes[:5]:
                text = _esc_attr(item['text'][:20])
                lines.extend([
                    f'> <qqbot-cmd-input text="{text}" show="{text}"/>',
                    f'``` {item["users"]} 人复读, {item["count"]} 次出现 ```',
                ])
        else:
            lines.append('> 本周期暂无明显的复读现象。')

        lines.extend(['', '### 🧩 高频词'])
        if words:
            for word, count in words:
                w = _esc_attr(word)
                lines.extend([
                    f'> <qqbot-cmd-input text="{w}" show="{w}"/> ```{count}```',
                ])
        else:
            lines.append('> 本周期暂无达到阈值的高频词。')

        lines.extend(['', '### 👥 群友动向'])
        resurfaced = moves.get('resurfaced') or []
        if resurfaced:
            show = resurfaced[:8]
            at_list = '、'.join(self._at(u) for u in show)
            suffix = f'等 **{len(resurfaced)}** 人' if len(resurfaced) > len(show) else ''
            lines.append(f'> 潜水党冒泡: {at_list}{suffix}')
        else:
            lines.append('> 本周期暂无明显的潜水党冒泡。')

        lines.extend(['', '### ⏰ 节奏'])
        if rhythm.get('peak_slot'):
            lines.extend([
                '```时间',
                f'最热时间点: {rhythm["peak_slot"]} ({rhythm["peak_count"]} 条)',
                '```',
            ])
            if rhythm.get('slots'):
                slot_lines = ', '.join(f'{s}({c})' for s, c in rhythm['slots'][:5])
                lines.append(f'> 活跃时段: {slot_lines}')
        else:
            lines.append('> 本周期暂无足够的时段数据。')

        if self.trigger_user_id:
            lines.extend([
                '',
                f'> 本次日报统计发起者{self._at(self.trigger_user_id)}',
            ])

        return '\n'.join(lines)


# ==================== 定时推送调度器 ====================

_scheduler_task: asyncio.Task | None = None
_fired: set[tuple[str, str]] = set()  # 已触发的 (日期, HH:MM)，防止同一分钟重复推送


def _compute_due(now: datetime, push_times: list[str], fired: set) -> list[tuple[str, str]]:
    """返回当前应触发但尚未触发的 (日期, HH:MM) 列表。"""
    cur = now.strftime('%H:%M')
    day = now.strftime('%Y-%m-%d')
    return [(day, t) for t in push_times if t == cur and (day, t) not in fired]


async def _do_scheduled_push(cfg_data: dict):
    """对当前周期内有消息的群逐个生成并主动推送日报。"""
    cycle_hour = int(cfg_data.get('cycle_start_hour', 4))
    start_dt, end_dt = _get_cycle_range(cycle_hour=cycle_hour)
    group_ids = await asyncio.to_thread(
        _active_groups_in_range, int(start_dt.timestamp()), int(end_dt.timestamp())
    )
    if not group_ids:
        log.info('定时日报: 当前周期无活跃群, 跳过')
        return
    bots = list(getattr(_bot_manager_ref, '_bots', {}).items())
    if not bots:
        log.warning('定时日报: 无可用机器人实例, 跳过')
        return
    appid, bot = bots[0]
    sender = getattr(bot, 'sender', None)
    if sender is None:
        log.warning('定时日报: 机器人无 sender, 跳过')
        return
    def _build_report(gid: str):
        engine = StatsEngine(gid, start_dt, end_dt, cfg_data)
        if engine.is_empty:
            return None
        return ReportGenerator(engine, appid).generate()

    sent = 0
    for gid in group_ids:
        try:
            report = await asyncio.to_thread(_build_report, gid)
            if not report:
                continue
            await sender.send_to_group(gid, report, msg_type=2, skip_suffix=True)
            sent += 1
            log.info(f'定时日报已推送: {gid}')
        except Exception as e:
            report_error(PLUGIN, '群聊日报', e, context={'scope': 'scheduled_push', 'group_id': gid})
    log.info(f'定时日报完成: 推送 {sent}/{len(group_ids)} 群')


async def _scheduler_loop():
    """每 20s 检查一次配置的推送时间点，命中则推送。配置热重载。"""
    log.info('群聊日报定时调度器已启动')
    try:
        while True:
            await asyncio.sleep(20)
            try:
                await store.maybe_reload()
                cfg_data = store.snapshot()
                if not cfg_data.get('push_enabled'):
                    continue
                times = cfg_data.get('push_times') or []
                if not times:
                    continue
                now = datetime.now()
                today = now.strftime('%Y-%m-%d')
                _fired.difference_update({x for x in _fired if x[0] != today})
                due = _compute_due(now, times, _fired)
                for entry in due:
                    _fired.add(entry)
                    await _do_scheduled_push(cfg_data)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                report_error(PLUGIN, '群聊日报', e, context={'scope': 'scheduler'})
    except asyncio.CancelledError:
        log.info('群聊日报定时调度器已停止')
        raise


# ==================== Web 管理面板 ====================

def _public_config(c: dict) -> dict:
    """仅返回面板需要的配置项 (不含 stop_words 等内部项)。"""
    return {
        'push_enabled': c.get('push_enabled', False),
        'push_times': c.get('push_times', []),
        'allowed_roles': c.get('allowed_roles', list(ROLE_KEYS)),
        'cycle_start_hour': c.get('cycle_start_hour', 4),
    }


@register_route('GET', f'{_API}/state')
async def _route_state(request):
    await store.maybe_reload()
    c = store.snapshot()
    return web.json_response({
        'success': True,
        'config': _public_config(c),
        'roles': [{'key': k, 'label': ROLE_LABELS[k]} for k in ROLE_KEYS],
        'scheduler_running': bool(_scheduler_task is not None and not _scheduler_task.done()),
    })


@register_route('POST', f'{_API}/config')
async def _route_config(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({'success': False, 'message': '请求体不是合法 JSON'}, status=400)
    if not isinstance(body, dict):
        return web.json_response({'success': False, 'message': '请求体必须是对象'}, status=400)
    patch = {k: body[k] for k in ('push_enabled', 'push_times', 'allowed_roles', 'cycle_start_hour') if k in body}
    if not patch:
        return web.json_response({'success': False, 'message': '没有可更新的配置项'}, status=400)
    try:
        new_cfg = await store.update(patch)
    except ValueError as e:
        return web.json_response({'success': False, 'message': str(e)}, status=400)
    except Exception as e:
        report_error(PLUGIN, '群聊日报', e, context={'scope': 'route_config'})
        return web.json_response({'success': False, 'message': f'保存失败: {e}'}, status=500)
    return web.json_response({
        'success': True,
        'message': '配置已保存并即时生效',
        'config': _public_config(new_cfg),
    })


# ==================== 生命周期 ====================

@on_load
async def _init_plugin():
    global _scheduler_task
    ctx.ensure_config(DEFAULT_CONFIG, _CONFIG_FILE)
    await store.init()
    await asyncio.to_thread(_db)
    await asyncio.to_thread(_prune_old)

    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '群聊日报.html')
    try:
        register_page(
            key=_PAGE_KEY,
            label='群聊日报',
            source='plugin',
            source_name='群聊日报',
            html_file=html_path,
            icon=_ICON,
        )
    except Exception as e:
        log.warning(f'注册 Web 面板失败: {e}')

    if _scheduler_task is None or _scheduler_task.done():
        _scheduler_task = asyncio.create_task(_scheduler_loop())
    log.info('群聊日报已加载: SQLite 就绪 / Web 面板已注册 / 定时调度器已启动')


@on_unload
def _cleanup_plugin():
    global _scheduler_task
    if _scheduler_task is not None:
        _scheduler_task.cancel()
        _scheduler_task = None
    try:
        unregister_page(_PAGE_KEY)
    except Exception:
        pass
    _close_db()
    log.info('群聊日报已卸载, 资源已清理')


# ==================== 拦截器 ====================

@interceptor(priority=50)
async def _record_group_message(event):
    try:
        if getattr(event, 'is_lifecycle', False) or getattr(event, 'is_bot', False):
            return False
        if not getattr(event, 'is_group', False):
            return False
        group_id = getattr(event, 'group_id', '') or ''
        if not group_id:
            return False

        ts_int = _parse_timestamp(getattr(event, 'timestamp', None))
        content = getattr(event, 'content', '') or ''
        raw_content = getattr(event, 'raw_content', '') or ''
        attachments = getattr(event, 'attachments', []) or []
        image_url = getattr(event, 'image_url', '') or ''
        msg_type = _detect_message_type(content, raw_content, attachments, image_url)
        event_type = getattr(event, 'event_type', '') or ''

        record = {
            'user_id': getattr(event, 'user_id', '') or '',
            'nickname': getattr(event, 'username', '') or '',
            'content': content,
            'raw_content': raw_content,
            'msg_type': msg_type,
            'event_type': event_type,
            'timestamp': ts_int,
            'message_id': getattr(event, 'message_id', '') or '',
        }
        await asyncio.to_thread(_append_message, group_id, record)
    except Exception as e:
        log.debug(f'记录群消息失败: {e}')
    return False


# ==================== 指令 ====================

async def _ensure_allowed(event) -> tuple[bool, dict]:
    """热重载配置并校验发起角色权限。无权时回复提示并返回 (False, config)。"""
    await store.maybe_reload()
    config = store.snapshot()
    allowed, role = _check_permission(event, config)
    if not allowed:
        allowed_labels = '、'.join(ROLE_LABELS[r] for r in config.get('allowed_roles', []))
        await event.reply(
            f'⛔ 你当前的身份（{ROLE_LABELS.get(role, role)}）无权发起日报。\n'
            f'当前允许发起的角色：{allowed_labels}',
            msg_type=0,
        )
    return allowed, config


async def _send_report(event, start_dt: datetime, end_dt: datetime):
    config = _safe_config()
    engine = StatsEngine(event.group_id, start_dt, end_dt, config)
    report = ReportGenerator(engine, event.appid, event.user_id).generate()
    result = await event.reply(report, msg_type=2)
    if result is None:
        await event.reply(
            '日报生成完成, 但 Markdown 发送失败。请检查机器人 Markdown 权限或尝试调短报告。',
            msg_type=0,
        )


@handler(
    r'^日报$',
    name='群聊日报',
    desc='生成当前统计周期的群聊日报',
    group_only=True,
    ignore_at_check=True,
)
async def cmd_daily_report(event, match):
    try:
        allowed, cfg_data = await _ensure_allowed(event)
        if not allowed:
            return
        await event.reply('正在统计群聊日报, 请稍候...')
        start_dt, end_dt = _get_cycle_range(cycle_hour=int(cfg_data.get('cycle_start_hour', 4)))
        await _send_report(event, start_dt, end_dt)
    except Exception as e:
        report_error(PLUGIN, '群聊日报', e, context={
            'user_id': event.user_id,
            'group_id': event.group_id,
        })
        await event.reply(f'日报生成失败:\n{traceback.format_exc()[-500:]}', msg_type=0)


@handler(
    r'^日报\s+(\d{4}-\d{2}-\d{2})$',
    name='群聊日报(指定日期)',
    desc='生成指定日期统计周期的群聊日报',
    group_only=True,
    ignore_at_check=True,
)
async def cmd_daily_report_date(event, match):
    try:
        date_str = match.group(1)
        datetime.strptime(date_str, '%Y-%m-%d')
        allowed, cfg_data = await _ensure_allowed(event)
        if not allowed:
            return
        await event.reply(f'正在统计 {date_str} 的群聊日报, 请稍候...')
        start_dt, end_dt = _get_cycle_for_date(date_str, int(cfg_data.get('cycle_start_hour', 4)))
        await _send_report(event, start_dt, end_dt)
    except ValueError:
        await event.reply('日期格式错误, 请使用: 日报 YYYY-MM-DD', msg_type=0)
    except Exception as e:
        report_error(PLUGIN, '群聊日报', e, context={
            'user_id': event.user_id,
            'group_id': event.group_id,
            'content': event.content,
        })
        await event.reply(f'日报生成失败:\n{traceback.format_exc()[-500:]}', msg_type=0)


@handler(
    r'^日报诊断$',
    name='群聊日报诊断',
    desc='检查日报插件配置与数据采集状态',
    group_only=True,
    ignore_at_check=True,
)
async def cmd_daily_diagnose(event, match):
    try:
        group_id = event.group_id
        appid = event.appid
        await store.maybe_reload()
        config = store.snapshot()
        cycle_hour = int(config.get('cycle_start_hour', 4))
        my_role = _resolve_role(event)
        is_master = _is_master(event)
        can_trigger = is_master or my_role in (config.get('allowed_roles') or list(ROLE_KEYS))
        allowed_labels = '、'.join(ROLE_LABELS[r] for r in config.get('allowed_roles', []))
        push_enabled = config.get('push_enabled', False)
        push_times = config.get('push_times', [])
        push_times_label = '、'.join(push_times) if push_times else '未设置'

        non_at = cfg.get_bot_setting(appid, 'non_at_message.enabled', False)
        use_md = cfg.get_bot_setting(appid, 'message.use_markdown', True)
        full_groups = _bot_manager_ref.get_full_access_groups() or set()
        is_full = group_id in full_groups

        today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        today_end = today_start + timedelta(days=1)
        today_msgs = await asyncio.to_thread(
            _load_messages_range, group_id, int(today_start.timestamp()), int(today_end.timestamp())
        )
        at_count = sum(1 for m in today_msgs if m.get('event_type') == 'GROUP_AT_MESSAGE_CREATE')
        full_count = sum(1 for m in today_msgs if m.get('event_type') == 'GROUP_MESSAGE_CREATE')
        group_total = await asyncio.to_thread(_count_group_total, group_id)

        cycle_start, cycle_end = _get_cycle_range(cycle_hour=cycle_hour)
        cycle_msgs = await asyncio.to_thread(
            _load_messages_range,
            group_id,
            int(cycle_start.timestamp()),
            int(cycle_end.timestamp()),
        )
        today = datetime.now().strftime('%Y-%m-%d')
        db_path = ctx.get_data_path('messages.db')
        db_exists = os.path.isfile(db_path)

        text = (
            '**群聊日报诊断**\n\n'
            '**1. 框架配置**\n'
            f'- non_at_message.enabled: **{non_at}**\n'
            f'- message.use_markdown: **{use_md}**\n'
            f'- 本群全量授权: **{"是" if is_full else "否"}**\n'
            f'- 统计周期起点: **{cycle_hour:02d}:00**\n\n'
            '**2. 面板配置 (热生效)**\n'
            f'- 允许发起角色: **{allowed_labels}**\n'
            f'- 你的身份: **{ROLE_LABELS.get(my_role, my_role)}**'
            f'{"（机器人 owner）" if is_master else ""} → '
            f'**{"可发起" if can_trigger else "无权发起"}**\n'
            f'- 定时推送: **{"开启" if push_enabled else "关闭"}** (时间点: {push_times_label})\n\n'
            '**3. 数据采集**\n'
            f'- messages.db: **{"存在" if db_exists else "缺失"}**\n'
            f'- 本群累计入库: **{group_total}** 条\n'
            f'- 今日({today})记录: **{len(today_msgs)}** 条 (@消息 {at_count} / 全量消息 {full_count})\n'
            f'- 当前周期记录: **{len(cycle_msgs)}** 条\n\n'
            '**4. 说明**\n'
            '- 拦截器能记录所有到达框架的群消息, 不依赖 non_at_message\n'
            '- 未@消息需群主通过「全量申请」完成平台授权后才会下发\n'
            '- 日报发送使用 msg_type=2 强制 Markdown'
        )
        await event.reply(text, msg_type=2 if use_md else 0)
    except Exception as e:
        report_error(PLUGIN, '群聊日报', e, context={
            'user_id': event.user_id,
            'group_id': event.group_id,
        })
        await event.reply(f'诊断失败:\n{traceback.format_exc()[-500:]}', msg_type=0)
