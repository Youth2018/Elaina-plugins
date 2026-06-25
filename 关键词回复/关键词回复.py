"""关键词自动回复插件 — 扩展页面可视化管理

架构 (照搬入群欢迎插件模式):
  - register_page(key, label, icon, html_file) 注册侧边栏扩展页面
  - register_route(METHOD, '/api/ext/keyword_reply/xxx') 注册 API 路由
  - panel.html 由框架 iframe 嵌入, URL 带 ?token=xxx 鉴权
  - data/config.yaml 持久化, 面板写入后全量回写; mtime 热重载兼容手动编辑

功能:
  - 三种匹配模式: exact / fuzzy / regex
  - 规则优先级 (越大越先), 多条命中仅回复最高优先级一条
  - 规则级启用/禁用, 作用域 (all/group/direct)
  - 群聊定向: 每条规则可配置 group_ids, 留空=所有群生效, 填写=仅指定群触发
  - 自定义按钮: 每条规则可挂载框架原生按钮 (链接/回调/输入指令, 全部属性),
    随回复一起发送; 回调按钮 (type=1) 点击走 INTERACTION_CREATE, 按框架约定应答
  - 全局开关 + 全局 Markdown, 规则级 use_markdown 三态覆盖
  - 变量替换: 标准变量集 + 正则分组 {match_0}~{match_9}
  - 全量消息触发 (ignore_at_check=True, 无需 @)
  - 面板: 增删改/上下移排序/测试匹配/群定向/按钮编辑器

依赖: ElainaBot v2 (core.plugin.* / core.base.*)
"""

import asyncio
import json
import os
import re
import uuid
from datetime import datetime

import yaml
from aiohttp import web

import core.plugin.context as _ctx_mod
from core.base.logger import get_logger, PLUGIN, report_error
from core.plugin.decorators import handler, on_load, on_unload
from core.plugin.web_pages import register_page, register_route, unregister_page

__plugin_meta__ = {
    'name': '关键词自动回复',
    'author': 'Astudlox',
    'description': '扩展页面管理关键词规则, 支持完全/模糊/正则匹配、优先级、Markdown、变量替换',
    'version': '3.1.0',
    'license': 'MIT',
}

log = get_logger(PLUGIN, '关键词自动回复')
ctx = _ctx_mod.ctx

# ==================== 常量 ====================

MATCH_MODES = ('exact', 'fuzzy', 'regex')
SCOPES = ('all', 'group', 'direct')
RULE_FIELDS = (
    'id', 'name', 'keyword', 'match_mode', 'reply', 'priority',
    'enabled', 'use_markdown', 'case_sensitive', 'scope',
    'group_ids', 'buttons',
    'created_at', 'updated_at',
)
_MSG_TYPE_TEXT = 0
_MSG_TYPE_MARKDOWN = 2

# 按钮: 框架原生 list[list[dict]] (行 x 列), 字段见 build_keyboard
_BTN_TYPES = (0, 1, 2)          # 0=跳转链接 1=回调 2=输入指令
_BTN_STYLES = (0, 1, 2, 3, 4)   # 0灰框 1蓝框 2黑框 3黑框红字 4蓝底白字
_BTN_MAX_ROWS = 5
_BTN_MAX_COLS = 5
# callback_reply 为插件级扩展字段: 回调按钮被点击后自动回复的内容
# (build_keyboard 仅读取已知键, 该字段不会进入下发 payload)
_BTN_PASS_KEYS = (
    'text', 'type', 'data', 'link', 'show', 'style',
    'reply', 'enter', 'limit', 'tips', 'permission', 'role', 'list', 'admin',
)

DEFAULT_CONFIG = {
    'global_enabled': True,
    'markdown_enabled': False,
    'default_match_mode': 'fuzzy',
}

_PAGE_KEY = 'keyword-autoreply'
_API = '/api/ext/keyword_reply'

DEFAULT_CONFIG_YAML = """# ==================== 关键词自动回复配置 ====================
# 可在框架「扩展页面 → 关键词自动回复」面板可视化编辑, 也可直接编辑本文件
# 直接编辑时, 保存后插件通过 mtime 检查自动热重载

global_enabled: true
markdown_enabled: false
default_match_mode: fuzzy

# 字段: name/keyword/match_mode/reply/priority/enabled/use_markdown/case_sensitive/scope
# 变量: {user_id} {username} {group_id} {content} {time} {date} {datetime} {match_0}~{match_9}
rules:
  - name: 欢迎语
    keyword: 你好
    match_mode: exact
    reply: 你好, {username}! 有什么可以帮你的吗?
    priority: 10
    enabled: true
    use_markdown: null
    case_sensitive: false
    scope: all

  - name: 天气查询
    keyword: 天气\\s*(.+)
    match_mode: regex
    reply: 你想查 {match_1} 的天气吗? 此功能开发中...
    priority: 5
    enabled: true
    use_markdown: null
    case_sensitive: false
    scope: all

  - name: 群规提醒
    keyword: 群规
    match_mode: fuzzy
    reply: |
      📜 **群规提醒**
      1. 友善交流
      2. 禁止刷屏
      3. 禁止广告
    priority: 1
    enabled: true
    use_markdown: true
    case_sensitive: false
    scope: group
    # group_ids 为空 = 所有群聊生效
    group_ids: []

  # 群聊定向 + 自定义按钮示例:
  #   group_ids 填写后该规则仅在所列群聊触发 (私聊不受影响, 见 scope)
  #   buttons 为框架原生二维数组 (行 x 列), 随回复一起发送
  - name: 帮助菜单
    keyword: 菜单
    match_mode: exact
    reply: 请选择下面的操作 👇
    priority: 20
    enabled: false
    use_markdown: null
    case_sensitive: false
    scope: all
    group_ids: []          # 例: ['群openid_A', '群openid_B'] 仅这两个群生效
    buttons:
      - - text: 官网
          link: https://example.com      # 跳转链接 (type=0)
          style: 1
        - text: 点我回调
          type: 1                         # 回调按钮 -> INTERACTION_CREATE
          data: kw_cb_help
          callback_reply: 你点击了「点我回调」按钮! # 点击后自动回复 (插件级)
          style: 4
      - - text: /帮助
          type: 2                         # 输入指令 (填充到输入框)
          data: /帮助
"""

_ICON = (
    '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
    '<polyline points="9 17 4 12 9 7"/><path d="M20 18v-2a4 4 0 0 0-4-4H4"/>'
    '</svg>'
)


# ==================== 群定向 / 按钮 清洗 ====================

_GID_SPLIT = re.compile(r'[,，、;；\s]+')


def _sanitize_group_ids(value):
    """归一化为去重、保序的字符串群ID列表。

    支持传入: list/tuple、逗号或空白分隔的字符串、单值。
    空 -> [] (表示对所有群聊生效)。
    """
    if value is None or value == '':
        return []
    if isinstance(value, str):
        parts = _GID_SPLIT.split(value)
    elif isinstance(value, (list, tuple)):
        parts = []
        for v in value:
            if isinstance(v, (list, tuple)):
                parts.extend(str(x) for x in v)
            elif v is not None:
                parts.append(str(v))
    else:
        parts = [str(value)]
    out, seen = [], set()
    for p in parts:
        s = str(p).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _sanitize_button(b):
    """清洗单个按钮 dict, 返回框架可用 dict; 无效返回 None。"""
    if not isinstance(b, dict):
        return None
    text = str(b.get('text', '')).strip()
    if not text:
        return None
    out = {'text': text[:80]}

    link = b.get('link')
    try:
        btype = int(b.get('type', 2))
    except (TypeError, ValueError):
        btype = 2
    if btype not in _BTN_TYPES:
        btype = 2

    if link not in (None, ''):
        # 链接按钮: 框架据 link 强制 type=0
        out['link'] = str(link)
        btype = 0
    else:
        out['type'] = btype
        data = b.get('data')
        data = '' if data is None else str(data)
        if not data and btype in (1, 2):
            # 回调/输入按钮缺省 data 时回退到文字, 保证点击可被识别
            data = text
        if data:
            out['data'] = data

    try:
        style = int(b.get('style', 1))
    except (TypeError, ValueError):
        style = 1
    if style in _BTN_STYLES:
        out['style'] = style

    for f in ('show', 'tips'):
        v = b.get(f)
        if v not in (None, ''):
            out[f] = str(v)[:120]

    if b.get('reply'):
        out['reply'] = True
    if b.get('enter'):
        out['enter'] = True

    if b.get('limit') not in (None, ''):
        try:
            lim = int(b['limit'])
            if lim >= 0:
                out['limit'] = lim
        except (TypeError, ValueError):
            pass

    # 权限: permission > role > list > admin
    perm = b.get('permission')
    role = b.get('role')
    ulist = b.get('list')
    if isinstance(perm, dict):
        out['permission'] = perm
    elif role:
        out['role'] = [str(x) for x in role] if isinstance(role, (list, tuple)) else [str(role)]
    elif ulist:
        if isinstance(ulist, str):
            ulist = [x for x in _GID_SPLIT.split(ulist) if x]
        out['list'] = [str(x) for x in ulist]
    elif b.get('admin'):
        out['admin'] = True

    # 插件级扩展: 回调按钮点击后自动回复 (仅 type=1 保留)
    cr = b.get('callback_reply')
    if btype == 1 and cr not in (None, ''):
        out['callback_reply'] = str(cr)

    return out


def _sanitize_buttons(value):
    """归一化为二维按钮数组 list[list[dict]] (行 x 列)。"""
    if not value:
        return []
    rows_in = value
    # 容错: 传入一维按钮数组 -> 视为单行
    if isinstance(rows_in, (list, tuple)) and rows_in and isinstance(rows_in[0], dict):
        rows_in = [rows_in]
    if not isinstance(rows_in, (list, tuple)):
        return []
    rows = []
    for row in rows_in:
        if isinstance(row, dict):
            row = row.get('buttons') or row.get('btns') or [row]
        if not isinstance(row, (list, tuple)):
            continue
        btns = []
        for b in row:
            sb = _sanitize_button(b)
            if sb is not None:
                btns.append(sb)
            if len(btns) >= _BTN_MAX_COLS:
                break
        if btns:
            rows.append(btns)
        if len(rows) >= _BTN_MAX_ROWS:
            break
    return rows


def _buttons_for_send(buttons):
    """剥离插件级字段 (callback_reply), 返回纯框架按钮供下发。"""
    if not buttons:
        return None
    out = []
    for row in buttons:
        new_row = [{k: v for k, v in b.items() if k != 'callback_reply'} for b in row]
        if new_row:
            out.append(new_row)
    return out or None


def _validate_buttons(raw):
    """校验面板提交的原始 buttons, 返回错误提示字符串; 合法返回 None。"""
    if raw in (None, '', []):
        return None
    if not isinstance(raw, list):
        return '按钮配置格式应为二维数组(行/列)'
    rows = raw
    if rows and isinstance(rows[0], dict):
        rows = [rows]
    if len(rows) > _BTN_MAX_ROWS:
        return f'按钮最多 {_BTN_MAX_ROWS} 行'
    for ri, row in enumerate(rows, 1):
        if not isinstance(row, list):
            return f'第 {ri} 行按钮格式错误'
        if len(row) > _BTN_MAX_COLS:
            return f'第 {ri} 行按钮超过 {_BTN_MAX_COLS} 个'
        for ci, b in enumerate(row, 1):
            if not isinstance(b, dict):
                return f'第 {ri} 行第 {ci} 个按钮格式错误'
            if not str(b.get('text', '')).strip():
                return f'第 {ri} 行第 {ci} 个按钮: 文字不能为空'
            has_link = b.get('link') not in (None, '')
            if 'type' in b and b.get('type') not in (None, ''):
                try:
                    bt = int(b['type'])
                except (TypeError, ValueError):
                    return f'第 {ri} 行第 {ci} 个按钮: 类型非法'
                if bt not in _BTN_TYPES:
                    return f'第 {ri} 行第 {ci} 个按钮: 类型须为 0/1/2'
                if bt == 0 and not has_link:
                    return f'第 {ri} 行第 {ci} 个按钮: 链接按钮需填写跳转 URL'
            if has_link and not str(b['link']).strip():
                return f'第 {ri} 行第 {ci} 个按钮: 跳转 URL 不能为空'
            if b.get('style') not in (None, ''):
                try:
                    st = int(b['style'])
                except (TypeError, ValueError):
                    return f'第 {ri} 行第 {ci} 个按钮: 样式非法'
                if st not in _BTN_STYLES:
                    return f'第 {ri} 行第 {ci} 个按钮: 样式须为 0-4'
            if b.get('limit') not in (None, ''):
                try:
                    if int(b['limit']) < 0:
                        return f'第 {ri} 行第 {ci} 个按钮: 点击上限不能为负'
                except (TypeError, ValueError):
                    return f'第 {ri} 行第 {ci} 个按钮: 点击上限须为整数'
    return None


# ==================== 存储层 (YAML + mtime 热重载) ====================

class RuleStore:
    """内存缓存 + YAML 持久化 + mtime 热重载"""

    def __init__(self):
        self._lock = asyncio.Lock()
        self._rules = []
        self._config = {}
        self._mtime = 0.0
        self._path = ''
        self._loaded = False

    async def init(self):
        self._path = ctx.get_data_path('关键词回复.yaml')
        if not ctx.data_exists('关键词回复.yaml'):
            await ctx.save_data_async('关键词回复.yaml', DEFAULT_CONFIG_YAML)
            log.info('已生成默认 关键词回复.yaml')
        await self.maybe_reload(force=True)

    async def maybe_reload(self, force=False):
        try:
            mt = os.path.getmtime(self._path)
        except OSError:
            return
        if not force and mt == self._mtime:
            return
        cfg = await ctx.read_config_async('关键词回复.yaml') or {}
        if not isinstance(cfg, dict):
            cfg = {}
        for k, v in DEFAULT_CONFIG.items():
            cfg.setdefault(k, v)
        raw_rules = cfg.get('rules') or []
        cleaned = [self._sanitize(r) for r in raw_rules if isinstance(r, dict)]
        # 兼容旧数据: 给无 id 的规则补 id
        for r in cleaned:
            if not r.get('id'):
                r['id'] = 'rule_' + uuid.uuid4().hex[:12]
        async with self._lock:
            self._config = cfg
            self._rules = cleaned
            self._mtime = mt
        self._loaded = True
        log.info(f'配置已加载: {len(cleaned)} 条规则')

    @property
    def loaded(self):
        return self._loaded

    def get_rules(self):
        return [dict(r) for r in self._rules]

    def get_config(self):
        return dict(self._config)

    async def _save_locked(self):
        data = {
            'global_enabled': self._config.get('global_enabled', True),
            'markdown_enabled': self._config.get('markdown_enabled', False),
            'default_match_mode': self._config.get('default_match_mode', 'fuzzy'),
            'rules': [{k: v for k, v in r.items() if k in RULE_FIELDS} for r in self._rules],
        }
        content = yaml.dump(data, allow_unicode=True, default_flow_style=False, sort_keys=False)
        await ctx.save_data_async('关键词回复.yaml', content)
        try:
            self._mtime = os.path.getmtime(self._path)
        except OSError:
            pass

    async def add_rule(self, data):
        rule = self._sanitize(data)
        rule['id'] = 'rule_' + uuid.uuid4().hex[:12]
        now = datetime.now().isoformat(timespec='seconds')
        rule['created_at'] = now
        rule['updated_at'] = now
        async with self._lock:
            self._rules.append(rule)
            await self._save_locked()
        return rule

    async def update_rule(self, rule_id, data):
        async with self._lock:
            for r in self._rules:
                if r.get('id') == rule_id:
                    sanitized = self._sanitize(data)
                    sanitized['id'] = rule_id
                    sanitized['created_at'] = r.get('created_at')
                    sanitized['updated_at'] = datetime.now().isoformat(timespec='seconds')
                    r.clear()
                    r.update(sanitized)
                    await self._save_locked()
                    return dict(r)
        return None

    async def delete_rule(self, rule_id):
        async with self._lock:
            before = len(self._rules)
            self._rules = [r for r in self._rules if r.get('id') != rule_id]
            if len(self._rules) != before:
                await self._save_locked()
                return True
        return False

    async def toggle_rule(self, rule_id, enabled):
        async with self._lock:
            for r in self._rules:
                if r.get('id') == rule_id:
                    r['enabled'] = bool(enabled)
                    r['updated_at'] = datetime.now().isoformat(timespec='seconds')
                    await self._save_locked()
                    return dict(r)
        return None

    async def reorder(self, ordered_ids):
        async with self._lock:
            id_to_rule = {r.get('id'): r for r in self._rules}
            n = len(ordered_ids)
            now = datetime.now().isoformat(timespec='seconds')
            for i, rid in enumerate(ordered_ids):
                r = id_to_rule.get(rid)
                if r is not None:
                    r['priority'] = n - i
                    r['updated_at'] = now
            await self._save_locked()
        return True

    async def update_config(self, partial):
        async with self._lock:
            for k in DEFAULT_CONFIG:
                if k in partial:
                    self._config[k] = partial[k]
            await self._save_locked()
        return dict(self._config)

    @staticmethod
    def _sanitize(data):
        d = {k: data.get(k) for k in RULE_FIELDS if k in data}
        d['name'] = str(d.get('name', '')).strip()[:60] or '未命名规则'
        d['keyword'] = str(d.get('keyword', ''))
        d['match_mode'] = d.get('match_mode') if d.get('match_mode') in MATCH_MODES else 'fuzzy'
        d['reply'] = str(d.get('reply', ''))
        try:
            d['priority'] = int(d.get('priority', 0))
        except (TypeError, ValueError):
            d['priority'] = 0
        d['enabled'] = bool(d.get('enabled', True))
        um = d.get('use_markdown')
        if um is None or um == '' or (isinstance(um, str) and um.lower() == 'null'):
            d['use_markdown'] = None
        else:
            d['use_markdown'] = bool(um)
        d['case_sensitive'] = bool(d.get('case_sensitive', False))
        d['scope'] = d.get('scope') if d.get('scope') in SCOPES else 'all'
        d['group_ids'] = _sanitize_group_ids(d.get('group_ids'))
        d['buttons'] = _sanitize_buttons(d.get('buttons'))
        return d


store = RuleStore()


# ==================== 匹配引擎 ====================

def _match_rule(rule, content):
    mode = rule.get('match_mode', 'fuzzy')
    kw = rule.get('keyword', '')
    if not kw:
        return None
    case = rule.get('case_sensitive', False)
    if mode == 'exact':
        if case:
            return True if content == kw else None
        return True if content.lower() == kw.lower() else None
    if mode == 'fuzzy':
        if case:
            return True if kw in content else None
        return True if kw.lower() in content.lower() else None
    if mode == 'regex':
        flags = 0 if case else re.IGNORECASE
        try:
            m = re.search(kw, content, flags | re.DOTALL)
            return m if m else None
        except re.error:
            return None
    return None


def _group_allowed(rule, event):
    """群定向校验: group_ids 为空 -> 所有群聊生效;
    非空 -> 仅当事件为群聊且 group_id 在列表内才放行 (私聊不触发)。"""
    gids = rule.get('group_ids') or []
    if not gids:
        return True
    if not getattr(event, 'is_group', False):
        return False
    return str(getattr(event, 'group_id', '') or '') in gids


def _find_match(content, event):
    candidates = []
    for idx, r in enumerate(store.get_rules()):
        if not r.get('enabled', True):
            continue
        scope = r.get('scope', 'all')
        if scope == 'group' and not getattr(event, 'is_group', False):
            continue
        if scope == 'direct' and not getattr(event, 'is_direct', False):
            continue
        if not _group_allowed(r, event):
            continue
        candidates.append((idx, r))
    candidates.sort(key=lambda x: (-int(x[1].get('priority', 0)), x[0]))
    for _, r in candidates:
        m = _match_rule(r, content)
        if m:
            return r, (m if isinstance(m, re.Match) else None)
    return None, None


# ==================== 变量替换 ====================

def _build_vars(event, match):
    now = datetime.now()
    values = {
        'user_id': getattr(event, 'user_id', '') or '',
        'username': getattr(event, 'username', '') or '未知',
        'group_id': getattr(event, 'group_id', '') or '',
        'chat_type': getattr(event, 'chat_type', 'unknown') or 'unknown',
        'content': getattr(event, 'content', '') or '',
        'raw_content': getattr(event, 'raw_content', '') or '',
        'time': now.strftime('%H:%M:%S'),
        'date': now.strftime('%Y-%m-%d'),
        'datetime': now.strftime('%Y-%m-%d %H:%M:%S'),
        'message_id': getattr(event, 'message_id', '') or '',
    }
    if match is not None:
        values['match_0'] = match.group(0)
        for i in range(1, 10):
            try:
                values['match_' + str(i)] = match.group(i) or ''
            except (IndexError, Exception):
                values['match_' + str(i)] = ''
    else:
        values['match_0'] = values['content']
        for i in range(1, 10):
            values['match_' + str(i)] = ''
    return values


def _render_reply(template, values):
    if not template:
        return ''
    result = template
    for k, v in values.items():
        result = result.replace('{' + k + '}', str(v))
    return result


# ==================== 发送 (Markdown 三态 + 按钮) ====================

async def _send_reply(event, content, use_markdown, buttons=None):
    kw = {}
    btns = _buttons_for_send(buttons)
    if btns:
        kw['buttons'] = btns
    if use_markdown is True:
        return await event.reply(content, msg_type=_MSG_TYPE_MARKDOWN, **kw)
    if use_markdown is False:
        return await event.reply(content, msg_type=_MSG_TYPE_TEXT, **kw)
    return await event.reply(content, **kw)


def _find_callback_reply(data):
    """在所有启用规则的按钮中查找匹配 data 的回调按钮, 返回其 callback_reply 模板。"""
    if not data:
        return None
    for r in store.get_rules():
        if not r.get('enabled', True):
            continue
        for row in r.get('buttons') or []:
            for b in row:
                if b.get('type') == 1 and str(b.get('data', '')) == str(data):
                    cr = b.get('callback_reply')
                    if cr:
                        return cr
    return None


# ==================== 全量消息分发 handler ====================

@handler(r'[\s\S]*', name='关键词自动回复', desc='根据关键词规则自动回复', priority=-9999, ignore_at_check=True)
async def autoreply_dispatcher(event, match):
    if getattr(event, 'is_bot', False):
        return
    if getattr(event, 'is_lifecycle', False):
        return
    # 交互回调由 autoreply_callback 处理, 此处不当作普通消息匹配
    if getattr(event, 'is_interaction', False):
        return
    content = getattr(event, 'content', '') or ''
    if not content.strip():
        return
    if not store.loaded:
        return
    await store.maybe_reload()
    config = store.get_config()
    if not config.get('global_enabled', True):
        return
    if not store.get_rules():
        return
    rule, m = _find_match(content, event)
    if not rule:
        return
    reply_text = _render_reply(rule.get('reply', ''), _build_vars(event, m))
    buttons = rule.get('buttons') or None
    if not reply_text and not buttons:
        return
    use_md = rule.get('use_markdown')
    if use_md is None:
        use_md = bool(config.get('markdown_enabled', False))
    try:
        await _send_reply(event, reply_text, use_md, buttons)
    except Exception as e:
        report_error(PLUGIN, '关键词自动回复', e, context={'rule': rule.get('name')})


@handler(r'[\s\S]*', name='关键词按钮回调', desc='处理关键词回复按钮的回调点击',
         priority=-9998, event_types=['INTERACTION_CREATE'])
async def autoreply_callback(event, match):
    """回调按钮 (type=1) 点击 -> INTERACTION_CREATE, 按框架约定应答并按需回复。"""
    if not store.loaded:
        return
    try:
        await store.maybe_reload()
        if not store.get_config().get('global_enabled', True):
            event.set_callback_code(0)
            return
        data = getattr(event, 'content', '') or ''
        reply_tpl = _find_callback_reply(data)
        # 按框架规定应答交互 (op12 ACK), 0 = 成功
        try:
            event.set_callback_code(0)
        except Exception:
            pass
        if reply_tpl:
            reply_text = _render_reply(reply_tpl, _build_vars(event, None))
            if reply_text:
                await event.reply(reply_text)
    except Exception as e:
        report_error(PLUGIN, '关键词按钮回调', e, context={'data': getattr(event, 'content', '')})


@handler(r'^重载关键词$', name='重载关键词规则', desc='手动重载关键词配置', priority=100)
async def reload_cmd(event, match):
    try:
        await store.maybe_reload(force=True)
        rules = store.get_rules()
        count = len(rules)
        enabled = sum(1 for r in rules if r.get('enabled', True))
        await event.reply(f'✅ 关键词规则已重载\n共 {count} 条规则, {enabled} 条启用')
    except Exception as e:
        await event.reply(f'❌ 重载失败: {e}')
        report_error(PLUGIN, '关键词自动回复', e)


# ==================== Web 面板 API ====================

def _json(data, status=200):
    return web.json_response(data, status=status, dumps=lambda o: json.dumps(o, ensure_ascii=False, default=str))


async def _body(request):
    try:
        return await request.json()
    except Exception:
        return {}


@register_route('GET', f'{_API}/state')
async def api_state(request):
    """返回规则列表 + 全局配置"""
    return _json({'success': True, 'rules': store.get_rules(), 'config': store.get_config()})


@register_route('POST', f'{_API}/rule')
async def api_save_rule(request):
    """新增或更新规则 (body 带 id 则更新)"""
    body = await _body(request)
    if body.get('match_mode') == 'regex':
        try:
            re.compile(str(body.get('keyword', '')))
        except re.error:
            return _json({'success': False, 'message': '正则表达式无效'}, status=400)
    if not str(body.get('keyword', '')).strip():
        return _json({'success': False, 'message': '关键词不能为空'}, status=400)
    btn_err = _validate_buttons(body.get('buttons'))
    if btn_err:
        return _json({'success': False, 'message': btn_err}, status=400)
    rule_id = body.get('id')
    if rule_id:
        updated = await store.update_rule(rule_id, body)
        if not updated:
            return _json({'success': False, 'message': '规则不存在'}, status=404)
        return _json({'success': True, 'rule': updated})
    rule = await store.add_rule(body)
    return _json({'success': True, 'rule': rule})


@register_route('POST', f'{_API}/delete')
async def api_delete(request):
    body = await _body(request)
    rid = body.get('id')
    if not rid:
        return _json({'success': False, 'message': '缺少 id'}, status=400)
    ok = await store.delete_rule(rid)
    return _json({'success': ok})


@register_route('POST', f'{_API}/toggle')
async def api_toggle(request):
    body = await _body(request)
    rid = body.get('id')
    enabled = bool(body.get('enabled', True))
    rule = await store.toggle_rule(rid, enabled)
    if not rule:
        return _json({'success': False, 'message': '规则不存在'}, status=404)
    return _json({'success': True, 'rule': rule})


@register_route('POST', f'{_API}/reorder')
async def api_reorder(request):
    """body: {ids: [按显示顺序的 id 列表]}, 首位 = 最高优先级"""
    body = await _body(request)
    ids = body.get('ids', [])
    if not isinstance(ids, list):
        return _json({'success': False, 'message': 'ids 必须为数组'}, status=400)
    await store.reorder(ids)
    return _json({'success': True, 'rules': store.get_rules()})


@register_route('POST', f'{_API}/config')
async def api_config(request):
    body = await _body(request)
    cfg = await store.update_config(body)
    return _json({'success': True, 'config': cfg})


@register_route('POST', f'{_API}/test')
async def api_test(request):
    """测试匹配: body {content, is_group} → 命中规则 + 渲染后回复"""
    import types
    body = await _body(request)
    content = str(body.get('content', ''))
    if not content:
        return _json({'success': True, 'matched': None, 'reply': ''})
    is_group = body.get('is_group', True)
    # 可指定测试群ID, 验证群定向规则是否命中 (留空用默认占位群ID)
    test_gid = str(body.get('group_id', '') or '').strip()
    group_id = (test_gid or 'test_group_openid') if is_group else ''
    fake = types.SimpleNamespace(
        user_id='test_user_openid', username='测试用户',
        group_id=group_id,
        is_group=bool(is_group), is_direct=not bool(is_group),
        chat_type='group' if is_group else 'direct',
        content=content, raw_content=content, message_id='test_message_id',
    )
    rule, m = _find_match(content, fake)
    if not rule:
        return _json({'success': True, 'matched': None, 'reply': ''})
    reply_text = _render_reply(rule.get('reply', ''), _build_vars(fake, m))
    return _json({'success': True, 'matched': rule, 'reply': reply_text,
                  'buttons': rule.get('buttons') or []})


# ==================== 生命周期 ====================

@on_load
async def _on_load():
    await store.init()
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'panel.html')
    register_page(
        key=_PAGE_KEY,
        label='关键词自动回复',
        source='plugin',
        source_name='关键词自动回复',
        html_file=html_path,
        icon=_ICON,
    )
    log.info('关键词自动回复插件已加载 (面板: 关键词自动回复)')


@on_unload
def _on_unload():
    unregister_page(_PAGE_KEY)
    log.info('关键词自动回复插件已卸载')
