# -*- coding: utf-8 -*-
"""今日老婆 插件测试用例

覆盖按 README v1.0.0 设计 + 本次优化：
1. ConfigStore: 默认值合并 / mtime 热重载 / 面板保存
2. CooldownStore: ISO 时间戳冷却 check/mark / 过期边界 / 重置(全局+单群)
3. _get_group_members: 解析 groups_users / 排除机器人(is_bot) / 损坏 JSON 容错
4. today_wife handler: 随机抽取 / 排除自己 / 冷却拦截 / 机器人不被抽中
5. fallback 文案: 真正空池 vs 仅自己 的区分
6. 管理指令: 老婆重置(单群) / 老婆全局重置
7. Web API: GET/POST config 往返 / reset / reset_group / 非法 body 容错

设计说明：插件依赖 ElainaBot 框架的 core.* 模块。为脱离框架独立运行，
本文件在导入插件前向 sys.modules 注入一组轻量 stub，并用临时目录承载数据文件。
运行：``pytest test_今日老婆.py -v``
"""

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta

import pytest
import yaml

_TMP = tempfile.mkdtemp(prefix='wife_test_')


# ============ 框架 stub（必须在导入插件之前完成） ============

class _FakeCtx:
    """以临时目录中的真实文件模拟 ctx 的数据/配置读写。"""

    def __init__(self, base):
        self.base = base

    def get_data_path(self, filename):
        return os.path.join(self.base, filename)

    def data_exists(self, filename):
        return os.path.exists(self.get_data_path(filename))

    def ensure_config(self, default, filename):
        p = self.get_data_path(filename)
        if not os.path.exists(p):
            with open(p, 'w', encoding='utf-8') as f:
                yaml.safe_dump(default, f, allow_unicode=True)
            return dict(default)
        with open(p, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f) or {}
        merged = dict(default)
        merged.update(data)
        return merged

    async def read_config_async(self, filename):
        p = self.get_data_path(filename)
        if not os.path.exists(p):
            return {}
        with open(p, 'r', encoding='utf-8') as f:
            return yaml.safe_load(f) or {}

    async def save_config_async(self, data, filename):
        with open(self.get_data_path(filename), 'w', encoding='utf-8') as f:
            yaml.safe_dump(data, f, allow_unicode=True)

    async def read_data_async(self, filename):
        p = self.get_data_path(filename)
        if not os.path.exists(p):
            return ''
        with open(p, 'r', encoding='utf-8') as f:
            return f.read()

    async def save_data_async(self, filename, content):
        with open(self.get_data_path(filename), 'w', encoding='utf-8') as f:
            f.write(content if isinstance(content, str) else str(content))


class _FakeLogService:
    """模拟 bot.log_service.query_data，返回预置的 groups_users 行。"""

    def __init__(self):
        self.rows_by_group = {}  # {group_id: users_json_str}

    def query_data(self, sql, params=()):
        gid = params[0] if params else ''
        if gid in self.rows_by_group:
            return [{'users': self.rows_by_group[gid]}]
        return []


class _FakeBot:
    def __init__(self, log_service):
        self.log_service = log_service


class _FakeBotManager:
    def __init__(self):
        self._bot = None

    def get_bot(self, appid):
        return self._bot


_FAKE_LOG = _FakeLogService()
_FAKE_MGR = _FakeBotManager()
_FAKE_MGR._bot = _FakeBot(_FAKE_LOG)


def _install_stubs():
    ctx_obj = _FakeCtx(_TMP)

    m_ctx = types.ModuleType('core.plugin.context')
    m_ctx.ctx = ctx_obj

    m_log = types.ModuleType('core.base.logger')
    m_log.PLUGIN = 'PLUGIN'
    import logging
    m_log.get_logger = lambda *a, **k: logging.getLogger('wife_test')
    m_log.report_error = lambda *a, **k: None

    m_dec = types.ModuleType('core.plugin.decorators')

    def _handler(*a, **k):
        def deco(fn):
            return fn
        return deco

    m_dec.handler = _handler
    m_dec.on_load = lambda fn: fn
    m_dec.on_unload = lambda fn: fn

    m_web = types.ModuleType('core.plugin.web_pages')
    m_web._pages, m_web._routes = {}, {}

    def _register_page(**kwargs):
        m_web._pages[kwargs.get('key')] = kwargs

    def _unregister_page(key):
        m_web._pages.pop(key, None)

    def _register_route(method, path, handler=None, *, auth=False):
        def _add(fn):
            m_web._routes[(method.upper(), path)] = fn
            return fn
        return _add(handler) if handler is not None else _add

    m_web.register_page = _register_page
    m_web.unregister_page = _unregister_page
    m_web.register_route = _register_route

    # core.bot.manager 提供 _bot_manager_ref
    m_mgr = types.ModuleType('core.bot.manager')
    m_mgr._bot_manager_ref = _FAKE_MGR

    for name in ('core', 'core.plugin', 'core.base', 'core.bot'):
        if name not in sys.modules:
            pkg = types.ModuleType(name)
            pkg.__path__ = []
            sys.modules[name] = pkg

    sys.modules['core.plugin.context'] = m_ctx
    sys.modules['core.base.logger'] = m_log
    sys.modules['core.plugin.decorators'] = m_dec
    sys.modules['core.plugin.web_pages'] = m_web
    sys.modules['core.bot.manager'] = m_mgr
    return ctx_obj


_CTX = _install_stubs()

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location('wife_plugin', os.path.join(_HERE, '今日老婆.py'))
wife = importlib.util.module_from_spec(_spec)
sys.modules['wife_plugin'] = wife
_spec.loader.exec_module(wife)


# ============ 工具 ============

def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class _Reply:
    def __init__(self):
        self.calls = []  # [(content, kwargs)]

    async def __call__(self, content, **kw):
        self.calls.append((content, kw))

    @property
    def last(self):
        return self.calls[-1] if self.calls else (None, {})


def make_event(user_id='U1', group_id='G1', appid='APP'):
    ev = types.SimpleNamespace(
        user_id=user_id, group_id=group_id, appid=appid,
        username='张三', content='今日老婆',
    )
    ev.reply = _Reply()
    return ev


def set_group_members(group_id, entries):
    """entries: list[dict|str] -> 写入 fake groups_users。"""
    _FAKE_LOG.rows_by_group[group_id] = json.dumps(entries, ensure_ascii=False)


class _FakeRequest:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def call_api(route_fn, payload=None):
    resp = run(route_fn(_FakeRequest(payload)))
    return json.loads(resp.text)


@pytest.fixture(autouse=True)
def _fresh_state():
    """每个用例重置内存 store / cooldown / 候选池，并清掉磁盘上的残留文件。

    handler 会调用 maybe_reload() 从磁盘热重载, 若上一个用例 save 过 YAML,
    残留文件会污染后续用例; 删除后 maybe_reload 因 OSError 跳过, 保持内存配置。
    """
    for fn in ('今日老婆.yaml', 'cooldown.json'):
        p = _CTX.get_data_path(fn)
        if os.path.exists(p):
            os.remove(p)
    wife.store._cfg = dict(wife.DEFAULT_CONFIG)
    wife.store._mtime = 0.0
    wife.store._path = _CTX.get_data_path('今日老婆.yaml')
    wife.cooldown._data = {}
    wife.cooldown._path = _CTX.get_data_path('cooldown.json')
    _FAKE_LOG.rows_by_group = {}
    yield


# ==================== 1. ConfigStore ====================

class TestConfigStore:
    def test_init_creates_defaults(self):
        run(wife.store.init())
        cfg = wife.store.get()
        assert cfg['custom_text'] == '今天你的老婆是'
        assert cfg['cooldown_hours'] == 24
        assert cfg['exclude_self'] is True

    def test_save_merges_defaults(self):
        run(wife.store.save({'custom_text': '你的本命是'}))
        cfg = wife.store.get()
        assert cfg['custom_text'] == '你的本命是'
        # 缺失字段被默认值补齐
        assert cfg['cooldown_hours'] == 24
        assert 'fallback_no_pool' in cfg

    def test_maybe_reload_picks_up_external_change(self):
        run(wife.store.init())
        path = _CTX.get_data_path('今日老婆.yaml')
        # 外部修改 + 推进 mtime
        with open(path, 'w', encoding='utf-8') as f:
            yaml.safe_dump({'cooldown_hours': 6}, f, allow_unicode=True)
        os.utime(path, (wife.store._mtime + 10, wife.store._mtime + 10))
        run(wife.store.maybe_reload())
        assert wife.store.get()['cooldown_hours'] == 6

    def test_get_returns_copy(self):
        run(wife.store.init())
        c = wife.store.get()
        c['custom_text'] = 'mutated'
        assert wife.store.get()['custom_text'] != 'mutated'


# ==================== 2. CooldownStore ====================

class TestCooldownStore:
    def test_check_no_record(self):
        assert wife.cooldown.check('U1', 'G1', 24) is False

    def test_mark_then_in_cooldown(self):
        run(wife.cooldown.mark('U1', 'G1'))
        assert wife.cooldown.check('U1', 'G1', 24) is True

    def test_expired_boundary(self):
        # 25 小时前 -> 24 小时冷却已过期
        past = (datetime.now() - timedelta(hours=25)).isoformat(timespec='seconds')
        wife.cooldown._data = {'G1': {'U1': past}}
        assert wife.cooldown.check('U1', 'G1', 24) is False

    def test_within_window(self):
        past = (datetime.now() - timedelta(hours=1)).isoformat(timespec='seconds')
        wife.cooldown._data = {'G1': {'U1': past}}
        assert wife.cooldown.check('U1', 'G1', 24) is True

    def test_custom_hours(self):
        past = (datetime.now() - timedelta(hours=2)).isoformat(timespec='seconds')
        wife.cooldown._data = {'G1': {'U1': past}}
        assert wife.cooldown.check('U1', 'G1', 1) is False   # 1h 冷却已过
        assert wife.cooldown.check('U1', 'G1', 6) is True    # 6h 冷却内

    def test_corrupt_timestamp(self):
        wife.cooldown._data = {'G1': {'U1': 'not-a-time'}}
        assert wife.cooldown.check('U1', 'G1', 24) is False

    def test_reset_group(self):
        run(wife.cooldown.mark('U1', 'G1'))
        run(wife.cooldown.mark('U2', 'G2'))
        run(wife.cooldown.reset_group('G1'))
        assert wife.cooldown.check('U1', 'G1', 24) is False
        assert wife.cooldown.check('U2', 'G2', 24) is True

    def test_reset_all(self):
        run(wife.cooldown.mark('U1', 'G1'))
        run(wife.cooldown.mark('U2', 'G2'))
        run(wife.cooldown.reset())
        assert wife.cooldown.check('U1', 'G1', 24) is False
        assert wife.cooldown.check('U2', 'G2', 24) is False

    def test_persistence_roundtrip(self):
        run(wife.cooldown.mark('U1', 'G1'))
        # 重新加载
        wife.cooldown._data = {}
        run(wife.cooldown.init())
        assert wife.cooldown.check('U1', 'G1', 24) is True


# ==================== 3. _get_group_members ====================

class TestGetGroupMembers:
    def test_empty_group(self):
        assert wife._get_group_members('APP', 'G_none') == []

    def test_parse_dict_entries(self):
        set_group_members('G1', [
            {'userid': 'U1', 'value': 1, 'last_active': '2026-06-21'},
            {'userid': 'U2', 'value': 1, 'last_active': '2026-06-21'},
        ])
        assert wife._get_group_members('APP', 'G1') == ['U1', 'U2']

    def test_excludes_bot(self):
        set_group_members('G1', [
            {'userid': 'U1'},
            {'userid': 'BOT', 'is_bot': True},
            {'userid': 'U2'},
        ])
        members = wife._get_group_members('APP', 'G1')
        assert 'BOT' not in members
        assert members == ['U1', 'U2']

    def test_skips_empty_userid(self):
        set_group_members('G1', [{'userid': ''}, {'userid': 'U1'}])
        assert wife._get_group_members('APP', 'G1') == ['U1']

    def test_plain_string_entries(self):
        set_group_members('G1', ['U1', 'U2'])
        assert wife._get_group_members('APP', 'G1') == ['U1', 'U2']

    def test_corrupt_json(self):
        _FAKE_LOG.rows_by_group['G1'] = '{not json'
        assert wife._get_group_members('APP', 'G1') == []

    def test_no_bot_manager(self):
        import core.bot.manager as m
        old = m._bot_manager_ref
        m._bot_manager_ref = None
        try:
            assert wife._get_group_members('APP', 'G1') == []
        finally:
            m._bot_manager_ref = old


# ==================== 4. today_wife handler ====================

class TestTodayWife:
    def test_picks_someone(self):
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}, {'userid': 'U3'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        content, kw = ev.reply.last
        assert kw.get('msg_type') == 2          # Markdown
        assert '<@U1>' in content               # 调用者
        # 抽中的不是自己
        assert any(f'<@{u}>' in content for u in ('U2', 'U3'))
        assert '<@U1>' in content and content.count('<@') == 2

    def test_bot_never_picked(self):
        # 群里只有调用者 + 机器人 -> 机器人被排除 -> 仅自己
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'BOT', 'is_bot': True}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        content, kw = ev.reply.last
        assert content == wife.DEFAULT_CONFIG['fallback_only_self']
        assert kw.get('msg_type') == 0

    def test_exclude_self_removes_caller(self):
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        content, _ = ev.reply.last
        # 老婆只能是 U2
        assert '<@U2>' in content

    def test_include_self_allows_caller(self):
        run(wife.store.save({'exclude_self': False}))
        set_group_members('G1', [{'userid': 'U1'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        content, kw = ev.reply.last
        assert kw.get('msg_type') == 2
        assert '<@U1>' in content

    def test_fallback_no_pool_when_empty(self):
        set_group_members('G1', [])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        content, _ = ev.reply.last
        assert content == wife.DEFAULT_CONFIG['fallback_no_pool']

    def test_fallback_only_self_when_only_caller(self):
        set_group_members('G1', [{'userid': 'U1'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        content, _ = ev.reply.last
        assert content == wife.DEFAULT_CONFIG['fallback_only_self']

    def test_cooldown_blocks_second_call(self):
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        first = ev.reply.last[0]
        assert first != ''  # 抽中
        # 第二次应被冷却拦截
        ev2 = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev2, None))
        content, kw = ev2.reply.last
        assert '抽过今日老婆' in content
        assert kw.get('msg_type') == 0

    def test_cooldown_marked_only_on_success(self):
        # 仅自己 -> 不应记录冷却 (可重试)
        set_group_members('G1', [{'userid': 'U1'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        assert wife.cooldown.check('U1', 'G1', 24) is False

    def test_custom_text_applied(self):
        run(wife.store.save({'custom_text': '本命老婆'}))
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        content, _ = ev.reply.last
        assert '本命老婆' in content

    def test_avatar_px_format(self):
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        content, _ = ev.reply.last
        assert '#50px #50px' in content

    def test_buttons_passed(self):
        btns = [[{'text': '再来一次', 'type': 2, 'data': '今日老婆'}]]
        run(wife.store.save({'buttons': btns}))
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        _, kw = ev.reply.last
        assert kw.get('buttons') == btns


# ==================== 5. 管理指令 ====================

class TestAdminCommands:
    def test_reset_group_cmd(self):
        run(wife.cooldown.mark('U1', 'G1'))
        ev = make_event(user_id='OWNER', group_id='G1')
        run(wife.reset_cooldown_cmd(ev, None))
        assert wife.cooldown.check('U1', 'G1', 24) is False
        assert '✅' in ev.reply.last[0]

    def test_reset_all_cmd(self):
        run(wife.cooldown.mark('U1', 'G1'))
        run(wife.cooldown.mark('U2', 'G2'))
        ev = make_event(user_id='OWNER', group_id='G1')
        run(wife.reset_all_cooldown(ev, None))
        assert wife.cooldown.check('U1', 'G1', 24) is False
        assert wife.cooldown.check('U2', 'G2', 24) is False


# ==================== 6. Web API ====================

class TestWebAPI:
    def _route(self, method, path):
        return sys.modules['core.plugin.web_pages']._routes[(method, wife._API + path)]

    def test_get_config(self):
        run(wife.store.init())
        data = call_api(self._route('GET', '/config'))
        assert data['ok'] is True
        assert data['data']['custom_text'] == '今天你的老婆是'

    def test_post_config_roundtrip(self):
        out = call_api(self._route('POST', '/config'), {'custom_text': '抽到的老婆是', 'cooldown_hours': 12})
        assert out['ok'] is True
        # GET 读回
        data = call_api(self._route('GET', '/config'))
        assert data['data']['custom_text'] == '抽到的老婆是'
        assert data['data']['cooldown_hours'] == 12

    def test_post_config_bad_body(self):
        out = call_api(self._route('POST', '/config'), ValueError('bad json'))
        assert out['ok'] is False
        assert 'message' in out

    def test_reset_cooldown(self):
        run(wife.cooldown.mark('U1', 'G1'))
        out = call_api(self._route('POST', '/reset_cooldown'), {})
        assert out['ok'] is True
        assert wife.cooldown.check('U1', 'G1', 24) is False

    def test_reset_group_cooldown(self):
        run(wife.cooldown.mark('U1', 'G1'))
        run(wife.cooldown.mark('U2', 'G2'))
        out = call_api(self._route('POST', '/reset_group_cooldown'), {'group_id': 'G1'})
        assert out['ok'] is True
        assert wife.cooldown.check('U1', 'G1', 24) is False
        assert wife.cooldown.check('U2', 'G2', 24) is True

    def test_reset_group_cooldown_missing_id(self):
        out = call_api(self._route('POST', '/reset_group_cooldown'), {})
        assert out['ok'] is True  # 无 group_id 时静默成功(不报错)
