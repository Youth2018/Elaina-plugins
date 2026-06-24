"""群聊日报 v2.4.0 — 全量群消息统计 + Markdown 日报

- @interceptor 记录群聊消息到 SQLite (data/messages.db)
- 指令: 日报 / 日报 YYYY-MM-DD / 日报诊断
- 统计周期默认 04:00 ~ 次日 04:00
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

import core.plugin.context as _ctx_mod
from core.base.config import cfg
from core.base.logger import PLUGIN, get_logger, report_error
from core.bot.manager import _bot_manager_ref
from core.plugin.decorators import handler, interceptor, on_load, on_unload

__plugin_meta__ = {
    'name': '群聊日报',
    'author': 'Astudlox',
    'description': '群聊消息全量统计, 生成 Markdown 日报 (话唠/在线感/回声/高频词/动向/节奏)',
    'version': '2.4.0',
    'license': 'MIT',
}

log = get_logger(PLUGIN, '群聊日报')
ctx = _ctx_mod.ctx

_CONFIG_FILE = '群聊日报.yaml'
_DB_RETENTION_DAYS = 30
_SLOT_MINUTES = 30

DEFAULT_CONFIG = {
    'cycle_start_hour': 4,
    'min_word_freq': 3,
    'max_top_words': 10,
    'echo_min_users': 2,
    'echo_min_count': 2,
    'inactive_days': 7,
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


# ==================== 配置 / 工具 ====================

def _safe_config() -> dict:
    data = ctx.read_config(_CONFIG_FILE) or {}
    merged = dict(DEFAULT_CONFIG)
    merged.update(data)
    if not isinstance(merged.get('stop_words'), list):
        merged['stop_words'] = list(DEFAULT_CONFIG['stop_words'])
    return merged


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


# ==================== 生命周期 ====================

@on_load
async def _init_plugin():
    ctx.ensure_config(DEFAULT_CONFIG, _CONFIG_FILE)
    await asyncio.to_thread(_db)
    await asyncio.to_thread(_prune_old)
    log.info('群聊日报已加载, SQLite 就绪')


@on_unload
def _cleanup_plugin():
    _close_db()
    log.info('群聊日报已卸载, SQLite 连接已关闭')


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
        await event.reply('正在统计群聊日报, 请稍候...')
        cfg_data = _safe_config()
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
        await event.reply(f'正在统计 {date_str} 的群聊日报, 请稍候...')
        cfg_data = _safe_config()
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
        config = _safe_config()
        cycle_hour = int(config.get('cycle_start_hour', 4))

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
            '**2. 数据采集**\n'
            f'- messages.db: **{"存在" if db_exists else "缺失"}**\n'
            f'- 本群累计入库: **{group_total}** 条\n'
            f'- 今日({today})记录: **{len(today_msgs)}** 条 (@消息 {at_count} / 全量消息 {full_count})\n'
            f'- 当前周期记录: **{len(cycle_msgs)}** 条\n\n'
            '**3. 说明**\n'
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
