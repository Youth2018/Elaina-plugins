"""今日老婆插件 — 从群成员中随机抽取一位作为今日老婆"""

import os
import json
import random
import asyncio
from datetime import datetime, timedelta

import core.plugin.context as _ctx_mod
from core.plugin.decorators import handler, on_load, on_unload
from core.plugin.web_pages import register_page, register_route, unregister_page
from core.base.logger import get_logger, PLUGIN, report_error

__plugin_meta__ = {
    'name': '今日老婆',
    'author': 'Astudlox',
    'description': '从群成员中随机抽取今日老婆, 支持自定义文本、按钮和 Web 管理',
    'version': '1.0.0',
    'license': 'MIT',
}

log = get_logger(PLUGIN, '今日老婆')
ctx = _ctx_mod.ctx

# ─── 常量 ───
_PAGE_KEY = 'today-wife'
_API = '/api/ext/todaywife'
_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg>'

DEFAULT_CONFIG = {
    'custom_text': '今天你的老婆是',
    'cooldown_hours': 24,
    'exclude_self': True,
    'buttons': [],
    'fallback_no_pool': '群里还没有其他人被选为老婆的资格呢~',
    'fallback_only_self': '这个群里只有你一个人，老婆只能是你自己了~',
}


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
            self._cfg = merged
            self._mtime = mt

    def get(self):
        return dict(self._cfg)

    async def save(self, data):
        async with self._lock:
            # 合入默认值防止缺项
            merged = dict(DEFAULT_CONFIG)
            merged.update(data)
            await ctx.save_config_async(merged, '今日老婆.yaml')
            self._cfg = merged
            try:
                self._mtime = os.path.getmtime(self._path)
            except OSError:
                pass


store = ConfigStore()


# ─── 每日冷却 ───
class CooldownStore:
    """Per-user per-group 冷却, 存储在 cooldown.json (ISO 时间戳)"""

    def __init__(self):
        self._path = ''
        self._data = {}  # {group_id: {user_id: iso_timestamp}}

    async def init(self):
        self._path = ctx.get_data_path('cooldown.json')
        if ctx.data_exists('cooldown.json'):
            content = await ctx.read_data_async('cooldown.json')
            try:
                self._data = json.loads(content)
            except Exception:
                self._data = {}

    def check(self, user_id, group_id, cooldown_hours=24):
        """返回 True 表示仍在冷却期内"""
        raw = self._data.get(group_id, {}).get(user_id)
        if not raw:
            return False
        try:
            last = datetime.fromisoformat(raw)
        except ValueError:
            return False
        return datetime.now() - last < timedelta(hours=max(1, int(cooldown_hours or 24)))

    async def mark(self, user_id, group_id):
        if group_id not in self._data:
            self._data[group_id] = {}
        self._data[group_id][user_id] = datetime.now().isoformat(timespec='seconds')
        await ctx.save_data_async('cooldown.json', json.dumps(self._data, ensure_ascii=False))

    async def reset(self):
        self._data = {}
        await ctx.save_data_async('cooldown.json', '{}')

    async def reset_group(self, group_id):
        self._data.pop(group_id, None)
        await ctx.save_data_async('cooldown.json', json.dumps(self._data, ensure_ascii=False))


cooldown = CooldownStore()


# ─── 群成员查询 ───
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


# ─── 主 handler ───
@handler(r'^今日老婆$', name='今日老婆', desc='从群成员中随机抽取今日老婆',
         group_only=True)
async def today_wife(event, match):
    await store.maybe_reload()
    config = store.get()
    hours = int(config.get('cooldown_hours', 24) or 24)

    if cooldown.check(event.user_id, event.group_id, hours):
        await event.reply(f'你已经抽过今日老婆了，{hours}小时后再来吧~', msg_type=0)
        return

    # 候选池: 发言/调用过 bot 的群成员 (已排除机器人自身与空 id)
    members = await asyncio.to_thread(_get_group_members, event.appid, event.group_id)
    members = [uid for uid in members if uid]

    # 排除调用者 (若配置)
    exclude_self = config.get('exclude_self', True)
    candidates = [uid for uid in members if uid != event.user_id] if exclude_self else members

    # 池为空: 区分"群里没记录到其他人"与"只有调用者自己"
    if not candidates:
        if exclude_self and event.user_id in members:
            msg = config.get('fallback_only_self', DEFAULT_CONFIG['fallback_only_self'])
        else:
            msg = config.get('fallback_no_pool', DEFAULT_CONFIG['fallback_no_pool'])
        await event.reply(msg, msg_type=0)
        return

    # 随机抽取
    wife_id = random.choice(candidates)

    # 构造头像 URL
    avatar_me = f'https://q.qlogo.cn/qqapp/{event.appid}/{event.user_id}/640'
    avatar_wife = f'https://q.qlogo.cn/qqapp/{event.appid}/{wife_id}/640'

    # 构造 Markdown 消息
    custom_text = config.get('custom_text', '今天你的老婆是')

    md_content = (
        f'![你 #50px #50px]({avatar_me})\n'
        f'<@{event.user_id}>\n\n'
        f'{custom_text}\n\n'
        f'![老婆 #50px #50px]({avatar_wife})\n'
        f'<@{wife_id}>'
    )

    # 消息按钮
    buttons = config.get('buttons', [])

    await event.reply(md_content, msg_type=2,
                      buttons=buttons if buttons else None)

    # 记录冷却
    await cooldown.mark(event.user_id, event.group_id)


# ─── 管理命令 ───
@handler(r'^老婆重置$', name='老婆重置', desc='重置今日老婆冷却',
         owner_only=True, group_only=True)
async def reset_cooldown_cmd(event, match):
    await cooldown.reset_group(event.group_id)
    await event.reply('✅ 本群今日老婆冷却已重置', msg_type=0)


@handler(r'^老婆全局重置$', name='老婆全局重置', desc='重置所有群冷却',
         owner_only=True)
async def reset_all_cooldown(event, match):
    await cooldown.reset()
    await event.reply('✅ 所有群今日老婆冷却已重置', msg_type=0)


# ─── 生命周期 ───
@on_load
async def init():
    await store.init()
    await cooldown.init()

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
    unregister_page(_PAGE_KEY)
    log.info('今日老婆插件已卸载')


# ─── Web API ───
@register_route('GET', f'{_API}/config')
async def api_get_config(request):
    await store.maybe_reload()
    from aiohttp import web
    return web.json_response({'ok': True, 'data': store.get()})


@register_route('POST', f'{_API}/config', auth=True)
async def api_save_config(request):
    try:
        body = await request.json()
        await store.save(body)
        from aiohttp import web
        return web.json_response({'ok': True})
    except Exception as e:
        from aiohttp import web
        return web.json_response({'ok': False, 'message': str(e)})


@register_route('POST', f'{_API}/reset_cooldown', auth=True)
async def api_reset_cooldown(request):
    try:
        await cooldown.reset()
        from aiohttp import web
        return web.json_response({'ok': True})
    except Exception as e:
        from aiohttp import web
        return web.json_response({'ok': False, 'message': str(e)})


@register_route('POST', f'{_API}/reset_group_cooldown', auth=True)
async def api_reset_group_cooldown(request):
    try:
        body = await request.json()
        group_id = body.get('group_id', '')
        if group_id:
            await cooldown.reset_group(group_id)
        from aiohttp import web
        return web.json_response({'ok': True})
    except Exception as e:
        from aiohttp import web
        return web.json_response({'ok': False, 'message': str(e)})
