"""今日老婆插件 — 从群成员中随机抽取一位作为今日老婆

本版本特性:
- 全局共享冷却窗口: 同一群所有用户共用一个计时器 (window_start), 窗口到期后
  下一次成功抽取会自动开启新窗口并清空全员记录 (全员重置)。
- 每用户当日记录: 窗口内每位用户锁定各自抽到的老婆; 冷却内重复触发直接
  返回当天已抽的老婆 + 自定义提示文案 (支持剩余时间)。
- 系统变量替换: 配置文本支持 {user_id}/{wife_id}/{username}/{cooldown_hours}/
  {remaining}/{user_at}/{wife_at} 等占位符, 未知占位符原样保留、替换失败不报错。
- 候选池来源框架 data.db 的 groups_users (发言/调用过 bot 的用户), 自动排除机器人自身。
"""

import os
import re
import sys
import time
import json
import random
import asyncio
import importlib.util as _ilu
from datetime import datetime, timedelta

import core.plugin.context as _ctx_mod
from core.plugin.decorators import handler, on_load, on_unload
from core.plugin.web_pages import register_page, register_route, unregister_page
from core.base.logger import get_logger, PLUGIN, report_error


# ─── 共享按钮组件 (与「关键词回复」插件统一按钮逻辑/样式/回调) ───
# 以固定 sys.modules 名按文件路径加载, 保证与关键词回复插件拿到同一模块实例
# (回调提供者注册表跨插件共享); 兼容部署与仓库/测试两种目录布局。
def _load_button_component():
    name = 'elaina_button_component'
    mod = sys.modules.get(name)
    if mod is not None:
        return mod
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        '_shared', 'button_component.py',
    )
    spec = _ilu.spec_from_file_location(name, path)
    mod = _ilu.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


btn = _load_button_component()

__plugin_meta__ = {
    'name': '今日老婆',
    'author': 'Astudlox',
    'description': '从群成员中随机抽取今日老婆, 支持系统变量、全局冷却、自定义文本/按钮和 Web 管理',
    'version': '1.1.0',
    'license': 'MIT',
}

log = get_logger(PLUGIN, '今日老婆')
ctx = _ctx_mod.ctx

# ─── 常量 ───
_PAGE_KEY = 'today-wife'
_API = '/api/ext/todaywife'
_STATE_FILE = '今日老婆_state.json'
_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg>'

DEFAULT_CONFIG = {
    'custom_text': '今天你的老婆是',
    'already_drawn_text': '这是你今天已抽取的老婆，{remaining}后可再抽取哦~',
    'cooldown_hours': 24,
    'exclude_self': True,
    'buttons': [],
    'fallback_no_pool': '群里还没有其他人被选为老婆的资格呢~',
    'fallback_only_self': '这个群里只有你一个人，老婆只能是你自己了~',
}

# 支持的系统变量 (用于 Web 面板说明与变量替换)
SUPPORTED_VARS = ('user_id', 'wife_id', 'username', 'cooldown_hours', 'remaining', 'user_at', 'wife_at')


# ─── 配置校验 ───
def validate_config(data):
    """校验 Web 面板提交的配置, 非法时抛出带中文提示的 ValueError。"""
    if not isinstance(data, dict):
        raise ValueError('配置格式不正确')
    if 'cooldown_hours' in data:
        try:
            h = int(data['cooldown_hours'])
        except (ValueError, TypeError):
            raise ValueError('冷却时间必须为整数小时')
        if h < 0 or h > 8760:
            raise ValueError('冷却时间需在 0~8760 小时之间')
    for k in ('custom_text', 'already_drawn_text', 'fallback_no_pool', 'fallback_only_self'):
        if k in data and not isinstance(data[k], str):
            raise ValueError(f'{k} 必须为文本')
    if 'exclude_self' in data and not isinstance(data['exclude_self'], bool):
        raise ValueError('排除自己必须为布尔值')
    if 'buttons' in data:
        if not isinstance(data['buttons'], list):
            raise ValueError('按钮配置必须为数组')
        err = btn.validate_buttons(data['buttons'])
        if err:
            raise ValueError(err)


def _normalize_config(data):
    """归一化配置类型 (如 cooldown_hours 转 int)。"""
    out = dict(data)
    if 'cooldown_hours' in out:
        try:
            out['cooldown_hours'] = int(out['cooldown_hours'])
        except (ValueError, TypeError):
            out['cooldown_hours'] = DEFAULT_CONFIG['cooldown_hours']
    return out


# ─── 配置热重载 ───
class ConfigStore:
    """mtime 轮询实现 YAML 配置热重载"""

    def __init__(self):
        self._cfg = {}
        self._mtime = 0.0
        self._path = ''
        self._lock = asyncio.Lock()

    async def init(self):
        self._path = ctx.get_data_path('今日老婆.yaml')
        self._cfg = ctx.ensure_config(DEFAULT_CONFIG, '今日老婆.yaml')
        try:
            self._mtime = os.path.getmtime(self._path)
        except OSError:
            self._mtime = 0

    async def maybe_reload(self, force=False):
        try:
            mt = os.path.getmtime(self._path)
        except OSError:
            return
        if not force and mt == self._mtime:
            return
        cfg_data = await ctx.read_config_async('今日老婆.yaml') or {}
        merged = dict(DEFAULT_CONFIG)
        merged.update(cfg_data)
        async with self._lock:
            self._cfg = _normalize_config(merged)
            self._mtime = mt

    def get(self):
        return dict(self._cfg)

    async def save(self, data):
        # 先校验, 非法直接抛出 (由 API 捕获返回友好提示)
        validate_config(data)
        async with self._lock:
            # 合入默认值防止缺项
            merged = dict(DEFAULT_CONFIG)
            merged.update(data)
            merged = _normalize_config(merged)
            await ctx.save_config_async(merged, '今日老婆.yaml')
            self._cfg = merged
            try:
                self._mtime = os.path.getmtime(self._path)
            except OSError:
                pass


store = ConfigStore()


# ─── 全局冷却窗口 + 每用户当日抽取记录 ───
class StateStore:
    """全局共享冷却窗口 + 每用户当日抽取记录。

    数据结构 (持久化到 今日老婆_state.json)::

        {group_id: {"window_start": iso_str, "picks": {user_id: wife_id}}}

    - 同一群内所有用户共用一个 window_start 计时器 (全局公用冷却)。
    - 窗口内每位用户记录各自抽到的老婆 (picks)。
    - 窗口到期后, 下一次成功抽取会开启新窗口并清空 picks -> 全员重置。
    - 内存写穿: 读全部走内存, 仅写操作落盘, 高并发下无重复 DB 访问。
    """

    def __init__(self):
        self._path = ''
        self._data = {}
        self._save_lock = asyncio.Lock()
        self._glocks = {}  # {group_id: asyncio.Lock} 保证同群读改写串行

    async def init(self):
        self._path = ctx.get_data_path(_STATE_FILE)
        self._data = {}
        if ctx.data_exists(_STATE_FILE):
            try:
                content = await ctx.read_data_async(_STATE_FILE)
                self._data = json.loads(content) if content else {}
            except Exception:
                self._data = {}
        if not isinstance(self._data, dict):
            self._data = {}

    def glock(self, group_id):
        lk = self._glocks.get(group_id)
        if lk is None:
            lk = self._glocks[group_id] = asyncio.Lock()
        return lk

    def _group(self, group_id):
        g = self._data.get(group_id)
        return g if isinstance(g, dict) else None

    def _window_start(self, group_id):
        g = self._group(group_id)
        if not g or not g.get('window_start'):
            return None
        try:
            return datetime.fromisoformat(g['window_start'])
        except (ValueError, TypeError):
            return None

    def is_active(self, group_id, hours):
        """窗口是否仍在冷却期内 (hours<=0 视为无冷却)。"""
        if hours <= 0:
            return False
        start = self._window_start(group_id)
        if start is None:
            return False
        return datetime.now() < start + timedelta(hours=hours)

    def remaining(self, group_id, hours):
        """距下次可抽取的剩余 timedelta (>=0)。"""
        if hours <= 0:
            return timedelta(0)
        start = self._window_start(group_id)
        if start is None:
            return timedelta(0)
        rem = start + timedelta(hours=hours) - datetime.now()
        return rem if rem.total_seconds() > 0 else timedelta(0)

    def get_pick(self, group_id, user_id):
        g = self._group(group_id)
        if not g:
            return None
        picks = g.get('picks')
        return picks.get(user_id) if isinstance(picks, dict) else None

    def start_window(self, group_id):
        """开启新窗口 (清空全员 picks); 仅改内存, 由 record_pick 落盘。"""
        self._data[group_id] = {
            'window_start': datetime.now().isoformat(timespec='seconds'),
            'picks': {},
        }

    async def record_pick(self, group_id, user_id, wife_id):
        g = self._group(group_id)
        if not g:
            self.start_window(group_id)
            g = self._data[group_id]
        if not isinstance(g.get('picks'), dict):
            g['picks'] = {}
        g['picks'][user_id] = wife_id
        await self._persist()

    async def reset_group(self, group_id):
        self._data.pop(group_id, None)
        await self._persist()

    async def reset_all(self):
        self._data = {}
        await self._persist()

    async def _persist(self):
        async with self._save_lock:
            try:
                await ctx.save_data_async(_STATE_FILE, json.dumps(self._data, ensure_ascii=False))
            except Exception as e:
                log.error(f'[今日老婆]状态持久化失败: {e}')


state = StateStore()


# ─── 系统变量替换 ───
_VAR_RE = re.compile(r'\{(\w+)\}')


def _fmt_remaining(td):
    """把 timedelta 格式化为 '23小时59分钟' 形式。"""
    total = int(td.total_seconds()) if td else 0
    if total <= 0:
        return '0分钟'
    h, rem = divmod(total, 3600)
    m = rem // 60
    parts = []
    if h:
        parts.append(f'{h}小时')
    if m or not h:
        parts.append(f'{m}分钟')
    return ''.join(parts)


def render_vars(text, variables):
    """替换 text 中的 {var} 占位符。

    - 仅替换 variables 中存在的键, 未知占位符原样保留。
    - 任何异常都吞掉并返回原文, 保证不会因变量替换导致主流程失败。
    """
    if not text or '{' not in text:
        return text or ''
    try:
        return _VAR_RE.sub(lambda m: str(variables[m.group(1)]) if m.group(1) in variables else m.group(0), text)
    except Exception:
        return text


def _build_vars(event, wife_id, hours, remaining):
    return {
        'user_id': getattr(event, 'user_id', '') or '',
        'wife_id': wife_id or '',
        'username': getattr(event, 'username', '') or '',
        'cooldown_hours': hours,
        'remaining': _fmt_remaining(remaining),
        'user_at': f'<@{getattr(event, "user_id", "")}>',
        'wife_at': f'<@{wife_id}>' if wife_id else '',
    }


def _render_cfg_text(config, key, event, wife_id, hours, remaining):
    raw = config.get(key, DEFAULT_CONFIG.get(key, ''))
    return render_vars(raw, _build_vars(event, wife_id, hours, remaining))


# ─── 群成员查询 (带 TTL 缓存) ───
_MEMBERS_CACHE = {}   # {(appid, group_id): (expire_monotonic, [uids])}
_MEMBERS_TTL = 30.0   # 秒; 设为 <=0 可关闭缓存 (测试用)


def _get_group_members(appid, group_id):
    """从框架 data.db 获取群成员 user_id 列表 (发言/调用过 bot 的用户)

    框架会把机器人自身也写进 groups_users (条目带 is_bot=True),
    抽取时必须排除, 否则机器人可能被抽成今日老婆。
    """
    from core.bot.manager import _bot_manager_ref
    if not _bot_manager_ref:
        return []
    bot = _bot_manager_ref.get_bot(appid)
    if not bot:
        return []
    ls = bot.log_service
    rows = ls.query_data('SELECT users FROM groups_users WHERE group_id=?', (group_id,))
    if not rows:
        return []
    try:
        raw_list = json.loads(rows[0].get('users', '[]'))
    except (json.JSONDecodeError, TypeError):
        return []
    user_ids = []
    for item in raw_list:
        if isinstance(item, dict):
            if item.get('is_bot'):
                continue
            uid = item.get('userid', '')
            if uid:
                user_ids.append(uid)
        elif item:
            user_ids.append(str(item))
    return user_ids


def _get_group_members_cached(appid, group_id):
    """带短 TTL 缓存的群成员查询, 降低高并发下对 data.db 的重复访问。"""
    if _MEMBERS_TTL <= 0:
        return _get_group_members(appid, group_id)
    key = (appid, group_id)
    now = time.monotonic()
    hit = _MEMBERS_CACHE.get(key)
    if hit and now < hit[0]:
        return list(hit[1])
    uids = _get_group_members(appid, group_id)
    _MEMBERS_CACHE[key] = (now + _MEMBERS_TTL, uids)
    return list(uids)


# ─── 消息构造 ───
def _build_md(event, wife_id, text):
    avatar_me = f'https://q.qlogo.cn/qqapp/{event.appid}/{event.user_id}/640'
    avatar_wife = f'https://q.qlogo.cn/qqapp/{event.appid}/{wife_id}/640'
    return (
        f'![你 #50px #50px]({avatar_me})\n'
        f'<@{event.user_id}>\n\n'
        f'{text}\n\n'
        f'![老婆 #50px #50px]({avatar_wife})\n'
        f'<@{wife_id}>'
    )


def _cfg_hours(config):
    try:
        h = int(config.get('cooldown_hours', 24))
    except (ValueError, TypeError):
        h = 24
    return max(0, h)


def _buttons(config):
    """清洗配置按钮并剥离插件级字段, 返回供框架下发的纯按钮 (与关键词回复统一)。"""
    return btn.buttons_for_send(btn.sanitize_buttons(config.get('buttons') or []))


def _wife_callback_provider(event, data):
    """共享回调注册表的提供者: 今日老婆配置按钮 (type=1) 点击后的自动回复。

    回调由关键词回复插件中唯一的 INTERACTION_CREATE handler 统一应答后调用,
    这里仅负责根据 callback_reply 返回已渲染文本。
    """
    config = store.get()
    tpl = btn.find_callback_reply(btn.sanitize_buttons(config.get('buttons') or []), data)
    if tpl:
        hours = _cfg_hours(config)
        return render_vars(tpl, _build_vars(event, '', hours, timedelta(0)))
    return None


# ─── 主 handler ───
@handler(r'^今日老婆$', name='今日老婆', desc='从群成员中随机抽取今日老婆',
         group_only=True)
async def today_wife(event, match):
    try:
        await store.maybe_reload()
        config = store.get()
        hours = _cfg_hours(config)
        gid = event.group_id
        uid = event.user_id

        async with state.glock(gid):
            # 1) 冷却生效且本人已抽 -> 直接返回当天老婆 + 自定义提示 (含剩余时间)
            if hours > 0 and state.is_active(gid, hours):
                existing = state.get_pick(gid, uid)
                if existing:
                    rem = state.remaining(gid, hours)
                    text = _render_cfg_text(config, 'already_drawn_text', event, existing, hours, rem)
                    await event.reply(_build_md(event, existing, text), msg_type=2,
                                      buttons=_buttons(config))
                    return

            # 2) 抽新老婆 — 候选池: 发言/调用过 bot 的群成员 (已排除机器人与空 id)
            members = await asyncio.to_thread(_get_group_members_cached, event.appid, gid)
            members = [u for u in members if u]
            exclude_self = bool(config.get('exclude_self', True))
            candidates = [u for u in members if u != uid] if exclude_self else list(members)

            # 池为空: 区分"群里没记录到其他人"与"只有调用者自己"
            if not candidates:
                if exclude_self and uid in members:
                    msg = config.get('fallback_only_self', DEFAULT_CONFIG['fallback_only_self'])
                else:
                    msg = config.get('fallback_no_pool', DEFAULT_CONFIG['fallback_no_pool'])
                await event.reply(render_vars(msg, _build_vars(event, '', hours, timedelta(0))), msg_type=0)
                return

            wife_id = random.choice(candidates)

            # 记录抽取: 窗口过期则开启新窗口 (全员重置), 然后落盘本次记录
            if hours > 0:
                if not state.is_active(gid, hours):
                    state.start_window(gid)
                await state.record_pick(gid, uid, wife_id)

            text = _render_cfg_text(config, 'custom_text', event, wife_id, hours,
                                    state.remaining(gid, hours))
            await event.reply(_build_md(event, wife_id, text), msg_type=2,
                              buttons=_buttons(config))
    except Exception as e:
        log.error(f'[今日老婆]处理失败: {e}')
        try:
            report_error(e, '今日老婆抽取失败')
        except Exception:
            pass
        try:
            await event.reply('今日老婆暂时不可用，请稍后再试~', msg_type=0)
        except Exception:
            pass


# ─── 管理命令 ───
@handler(r'^老婆重置$', name='老婆重置', desc='重置本群今日老婆 (全员可重新抽取)',
         owner_only=True, group_only=True)
async def reset_cooldown_cmd(event, match):
    await state.reset_group(event.group_id)
    await event.reply('✅ 本群今日老婆已重置，所有人可重新抽取', msg_type=0)


@handler(r'^老婆全局重置$', name='老婆全局重置', desc='重置所有群今日老婆',
         owner_only=True)
async def reset_all_cooldown(event, match):
    await state.reset_all()
    await event.reply('✅ 所有群今日老婆已重置', msg_type=0)


# ─── 生命周期 ───
@on_load
async def init():
    await store.init()
    await state.init()
    # 注册共享回调提供者 (热重载重复调用安全); 回调由关键词回复插件统一应答
    btn.register_callback_provider('今日老婆', _wife_callback_provider)

    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'wife_panel.html')
    register_page(
        key=_PAGE_KEY,
        label='今日老婆',
        source='plugin',
        source_name='今日老婆',
        html_file=html_path,
        icon=_ICON,
    )
    log.info('今日老婆插件已加载')


@on_unload
def cleanup():
    btn.unregister_callback_provider('今日老婆')
    unregister_page(_PAGE_KEY)
    log.info('今日老婆插件已卸载')


# ─── Web API ───
@register_route('GET', f'{_API}/config')
async def api_get_config(request):
    await store.maybe_reload()
    from aiohttp import web
    return web.json_response({'ok': True, 'data': store.get(), 'vars': list(SUPPORTED_VARS)})


@register_route('POST', f'{_API}/config', auth=True)
async def api_save_config(request):
    from aiohttp import web
    try:
        body = await request.json()
        await store.save(body)
        return web.json_response({'ok': True})
    except ValueError as e:
        return web.json_response({'ok': False, 'message': str(e)})
    except Exception as e:
        log.error(f'[今日老婆]保存配置失败: {e}')
        return web.json_response({'ok': False, 'message': '保存失败，请稍后再试'})


@register_route('POST', f'{_API}/reset_cooldown', auth=True)
async def api_reset_cooldown(request):
    from aiohttp import web
    try:
        await state.reset_all()
        return web.json_response({'ok': True})
    except Exception as e:
        log.error(f'[今日老婆]全局重置失败: {e}')
        return web.json_response({'ok': False, 'message': '重置失败，请稍后再试'})


@register_route('POST', f'{_API}/reset_group_cooldown', auth=True)
async def api_reset_group_cooldown(request):
    from aiohttp import web
    try:
        body = await request.json()
        group_id = body.get('group_id', '')
        if group_id:
            await state.reset_group(group_id)
        return web.json_response({'ok': True})
    except Exception as e:
        log.error(f'[今日老婆]单群重置失败: {e}')
        return web.json_response({'ok': False, 'message': '重置失败，请稍后再试'})
