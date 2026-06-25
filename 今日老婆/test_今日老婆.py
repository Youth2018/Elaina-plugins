# -*- coding: utf-8 -*-
"""今日老婆 插件测试用例 (v1.1.0)

覆盖本次优化的全部新逻辑：
1. ConfigStore: 默认值合并 / mtime 热重载 / 面板保存 / 配置校验
2. validate_config: 冷却时间/文本/布尔/数组 的合法性校验
3. render_vars + _fmt_remaining: 系统变量替换 (已知/未知/异常) 与剩余时间格式化
4. StateStore: 全局窗口 active/expire 边界 / remaining / picks / 全员重置 / 持久化
5. _get_group_members(+缓存): 解析 groups_users / 排除机器人 / 损坏 JSON 容错
6. today_wife handler:
   - 随机抽取 / 排除自己 / 机器人不被抽中 / fallback 文案
   - 冷却内重复触发 -> 返回当天同一个老婆 + 自定义提示 (含剩余时间)
   - 窗口过期 -> 全员重置可抽新老婆
   - cooldown_hours=0 -> 无冷却, 每次都抽新
   - 异常处理 -> 友好提示
7. 多用户并发: 同群共用窗口, 各自锁定老婆
8. 管理指令: 老婆重置(单群) / 老婆全局重置
9. Web API: GET(含 vars) / POST 校验 / reset / reset_group

运行：``pytest test_今日老婆.py -v``
"""

import asyncio
import importlib.util
import json
import os
import re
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

    # 轻量 aiohttp.web stub (json_response)
    m_aiohttp = types.ModuleType('aiohttp')
    m_web_sub = types.ModuleType('aiohttp.web')

    class _Resp:
        def __init__(self, payload):
            self.text = json.dumps(payload, ensure_ascii=False)

    m_web_sub.json_response = lambda payload: _Resp(payload)
    m_aiohttp.web = m_web_sub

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
    sys.modules['aiohttp'] = m_aiohttp
    sys.modules['aiohttp.web'] = m_web_sub
    return ctx_obj


_CTX = _install_stubs()

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location('wife_plugin', os.path.join(_HERE, '今日老婆.py'))
wife = importlib.util.module_from_spec(_spec)
sys.modules['wife_plugin'] = wife
_spec.loader.exec_module(wife)


# ============ 工具 ============

def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _Reply:
    def __init__(self):
        self.calls = []  # [(content, kwargs)]

    async def __call__(self, content, **kw):
        self.calls.append((content, kw))

    @property
    def last(self):
        return self.calls[-1] if self.calls else (None, {})


def make_event(user_id='U1', group_id='G1', appid='APP', username='张三'):
    ev = types.SimpleNamespace(
        user_id=user_id, group_id=group_id, appid=appid,
        username=username, content='今日老婆',
    )
    ev.reply = _Reply()
    return ev


def set_group_members(group_id, entries):
    """entries: list[dict|str] -> 写入 fake groups_users。"""
    _FAKE_LOG.rows_by_group[group_id] = json.dumps(entries, ensure_ascii=False)


def mentions(content):
    """提取 markdown 中的 <@id>; 顺序: [调用者, 老婆]。"""
    return re.findall(r'<@([^>]+)>', content or '')


def wife_in(content):
    ats = mentions(content)
    return ats[1] if len(ats) >= 2 else None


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
    """每个用例重置内存 store / state / 候选池, 关闭成员缓存, 并清掉磁盘残留文件。"""
    for fn in ('今日老婆.yaml', wife._STATE_FILE, 'cooldown.json'):
        p = _CTX.get_data_path(fn)
        if os.path.exists(p):
            os.remove(p)
    wife.store._cfg = dict(wife.DEFAULT_CONFIG)
    wife.store._mtime = 0.0
    wife.store._path = _CTX.get_data_path('今日老婆.yaml')
    wife.state._data = {}
    wife.state._glocks = {}
    wife.state._path = _CTX.get_data_path(wife._STATE_FILE)
    wife._MEMBERS_CACHE.clear()
    wife._MEMBERS_TTL = 0.0   # 测试期间关闭缓存, 保证成员变更即时可见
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
        assert 'already_drawn_text' in cfg

    def test_save_merges_defaults(self):
        run(wife.store.save({'custom_text': '你的本命是'}))
        cfg = wife.store.get()
        assert cfg['custom_text'] == '你的本命是'
        assert cfg['cooldown_hours'] == 24
        assert 'fallback_no_pool' in cfg

    def test_save_coerces_cooldown_to_int(self):
        run(wife.store.save({'cooldown_hours': '6'}))
        assert wife.store.get()['cooldown_hours'] == 6

    def test_maybe_reload_picks_up_external_change(self):
        run(wife.store.init())
        path = _CTX.get_data_path('今日老婆.yaml')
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


# ==================== 2. validate_config ====================

class TestValidateConfig:
    def test_valid_passes(self):
        wife.validate_config({'cooldown_hours': 24, 'custom_text': 'x', 'exclude_self': True, 'buttons': []})

    def test_bad_cooldown_type(self):
        with pytest.raises(ValueError):
            wife.validate_config({'cooldown_hours': 'abc'})

    def test_cooldown_out_of_range(self):
        with pytest.raises(ValueError):
            wife.validate_config({'cooldown_hours': -1})
        with pytest.raises(ValueError):
            wife.validate_config({'cooldown_hours': 99999})

    def test_cooldown_zero_ok(self):
        wife.validate_config({'cooldown_hours': 0})  # 0 = 无冷却, 合法

    def test_text_must_be_str(self):
        with pytest.raises(ValueError):
            wife.validate_config({'custom_text': 123})
        with pytest.raises(ValueError):
            wife.validate_config({'already_drawn_text': []})

    def test_exclude_self_must_be_bool(self):
        with pytest.raises(ValueError):
            wife.validate_config({'exclude_self': 'yes'})

    def test_buttons_must_be_list(self):
        with pytest.raises(ValueError):
            wife.validate_config({'buttons': {}})

    def test_save_rejects_invalid(self):
        out = call_api(_route('POST', '/config'), {'cooldown_hours': 'bad'})
        assert out['ok'] is False
        assert '冷却时间' in out['message']


# ==================== 3. 变量替换 ====================

class TestRenderVars:
    def test_replace_known(self):
        out = wife.render_vars('hi {user_id}', {'user_id': 'U9'})
        assert out == 'hi U9'

    def test_unknown_kept(self):
        out = wife.render_vars('hi {nope}', {'user_id': 'U9'})
        assert out == 'hi {nope}'

    def test_no_braces_passthrough(self):
        assert wife.render_vars('plain', {'user_id': 'U9'}) == 'plain'

    def test_empty_text(self):
        assert wife.render_vars('', {}) == ''
        assert wife.render_vars(None, {}) == ''

    def test_multiple_vars(self):
        out = wife.render_vars('{user_at} -> {wife_at}', {'user_at': '<@A>', 'wife_at': '<@B>'})
        assert out == '<@A> -> <@B>'

    def test_fmt_remaining(self):
        assert wife._fmt_remaining(timedelta(hours=23, minutes=59)) == '23小时59分钟'
        assert wife._fmt_remaining(timedelta(minutes=5)) == '5分钟'
        assert wife._fmt_remaining(timedelta(0)) == '0分钟'
        assert wife._fmt_remaining(timedelta(seconds=-100)) == '0分钟'
        assert wife._fmt_remaining(timedelta(hours=2)) == '2小时'

    def test_build_vars(self):
        ev = make_event(user_id='U1', username='小明')
        v = wife._build_vars(ev, 'W2', 24, timedelta(hours=1))
        assert v['user_id'] == 'U1'
        assert v['wife_id'] == 'W2'
        assert v['username'] == '小明'
        assert v['user_at'] == '<@U1>'
        assert v['wife_at'] == '<@W2>'
        assert v['remaining'] == '1小时'


# ==================== 4. StateStore ====================

class TestStateStore:
    def test_inactive_no_window(self):
        assert wife.state.is_active('G1', 24) is False
        assert wife.state.remaining('G1', 24) == timedelta(0)
        assert wife.state.get_pick('G1', 'U1') is None

    def test_start_and_active(self):
        wife.state.start_window('G1')
        run(wife.state.record_pick('G1', 'U1', 'W1'))
        assert wife.state.is_active('G1', 24) is True
        assert wife.state.get_pick('G1', 'U1') == 'W1'
        assert wife.state.remaining('G1', 24).total_seconds() > 0

    def test_expire_boundary(self):
        # window_start 恰好 24 小时前 -> 已过期 (使用 < 比较)
        past = (datetime.now() - timedelta(hours=24)).isoformat(timespec='seconds')
        wife.state._data = {'G1': {'window_start': past, 'picks': {'U1': 'W1'}}}
        assert wife.state.is_active('G1', 24) is False
        assert wife.state.remaining('G1', 24) == timedelta(0)

    def test_within_window(self):
        past = (datetime.now() - timedelta(hours=1)).isoformat(timespec='seconds')
        wife.state._data = {'G1': {'window_start': past, 'picks': {'U1': 'W1'}}}
        assert wife.state.is_active('G1', 24) is True

    def test_hours_zero_never_active(self):
        wife.state.start_window('G1')
        run(wife.state.record_pick('G1', 'U1', 'W1'))
        assert wife.state.is_active('G1', 0) is False
        assert wife.state.remaining('G1', 0) == timedelta(0)

    def test_corrupt_window_start(self):
        wife.state._data = {'G1': {'window_start': 'bad', 'picks': {}}}
        assert wife.state.is_active('G1', 24) is False

    def test_start_window_resets_picks(self):
        wife.state.start_window('G1')
        run(wife.state.record_pick('G1', 'U1', 'W1'))
        run(wife.state.record_pick('G1', 'U2', 'W2'))
        assert wife.state.get_pick('G1', 'U2') == 'W2'
        wife.state.start_window('G1')  # 新窗口 -> 清空
        assert wife.state.get_pick('G1', 'U1') is None
        assert wife.state.get_pick('G1', 'U2') is None

    def test_reset_group(self):
        run(wife.state.record_pick('G1', 'U1', 'W1'))
        run(wife.state.record_pick('G2', 'U2', 'W2'))
        run(wife.state.reset_group('G1'))
        assert wife.state.get_pick('G1', 'U1') is None
        assert wife.state.get_pick('G2', 'U2') == 'W2'

    def test_reset_all(self):
        run(wife.state.record_pick('G1', 'U1', 'W1'))
        run(wife.state.record_pick('G2', 'U2', 'W2'))
        run(wife.state.reset_all())
        assert wife.state.get_pick('G1', 'U1') is None
        assert wife.state.get_pick('G2', 'U2') is None

    def test_persistence_roundtrip(self):
        wife.state.start_window('G1')
        run(wife.state.record_pick('G1', 'U1', 'W1'))
        wife.state._data = {}
        run(wife.state.init())
        assert wife.state.get_pick('G1', 'U1') == 'W1'
        assert wife.state.is_active('G1', 24) is True


# ==================== 5. _get_group_members (+缓存) ====================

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

    def test_cache_hit_and_ttl(self):
        wife._MEMBERS_TTL = 100.0
        wife._MEMBERS_CACHE.clear()
        set_group_members('G1', [{'userid': 'U1'}])
        first = wife._get_group_members_cached('APP', 'G1')
        assert first == ['U1']
        # 改底层数据, 但缓存未过期 -> 仍返回旧结果
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}])
        cached = wife._get_group_members_cached('APP', 'G1')
        assert cached == ['U1']
        # TTL=0 -> 关闭缓存, 直接走底层
        wife._MEMBERS_TTL = 0.0
        assert wife._get_group_members_cached('APP', 'G1') == ['U1', 'U2']


# ==================== 6. today_wife handler ====================

class TestTodayWife:
    def test_picks_someone(self):
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}, {'userid': 'U3'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        content, kw = ev.reply.last
        assert kw.get('msg_type') == 2
        ats = mentions(content)
        assert ats[0] == 'U1'
        assert ats[1] in ('U2', 'U3')
        assert len(ats) == 2

    def test_bot_never_picked(self):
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
        assert wife_in(ev.reply.last[0]) == 'U2'

    def test_include_self_allows_caller(self):
        run(wife.store.save({'exclude_self': False}))
        set_group_members('G1', [{'userid': 'U1'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        content, kw = ev.reply.last
        assert kw.get('msg_type') == 2
        assert wife_in(content) == 'U1'

    def test_fallback_no_pool_when_empty(self):
        set_group_members('G1', [])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        assert ev.reply.last[0] == wife.DEFAULT_CONFIG['fallback_no_pool']

    def test_fallback_only_self_when_only_caller(self):
        set_group_members('G1', [{'userid': 'U1'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        assert ev.reply.last[0] == wife.DEFAULT_CONFIG['fallback_only_self']

    def test_second_call_returns_same_wife(self):
        # 冷却内重复触发 -> 返回当天同一个老婆 + 自定义提示
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}, {'userid': 'U3'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        first_wife = wife_in(ev.reply.last[0])
        assert first_wife in ('U2', 'U3')

        ev2 = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev2, None))
        content, kw = ev2.reply.last
        assert kw.get('msg_type') == 2
        assert wife_in(content) == first_wife          # 同一个老婆
        assert '可再抽取' in content                    # already_drawn_text 已渲染
        assert '{remaining}' not in content             # 变量被替换

    def test_no_pool_not_recorded(self):
        # 仅自己 -> 不记录, 不开窗口 (可重试)
        set_group_members('G1', [{'userid': 'U1'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        assert wife.state.is_active('G1', 24) is False
        assert wife.state.get_pick('G1', 'U1') is None

    def test_window_expire_allows_new_draw(self):
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        assert wife.state.get_pick('G1', 'U1') == 'U2'
        # 人为把窗口拉到 25 小时前 -> 过期
        expired = (datetime.now() - timedelta(hours=25)).isoformat(timespec='seconds')
        wife.state._data['G1']['window_start'] = expired
        assert wife.state.is_active('G1', 24) is False
        # 再抽 -> 开启新窗口 (清空旧 picks) 并记录新结果
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U3'}])
        ev2 = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev2, None))
        assert wife.state.is_active('G1', 24) is True
        assert wife.state._data['G1']['window_start'] != expired
        assert wife_in(ev2.reply.last[0]) == 'U3'

    def test_cooldown_zero_always_new(self):
        run(wife.store.save({'cooldown_hours': 0}))
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}, {'userid': 'U3'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        # 无冷却 -> 不记录状态
        assert wife.state.get_pick('G1', 'U1') is None
        assert wife.state.is_active('G1', 0) is False
        # 再次调用仍是抽取流程 (msg_type=2, 不是 already_drawn)
        ev2 = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev2, None))
        assert ev2.reply.last[1].get('msg_type') == 2
        assert '可再抽取' not in ev2.reply.last[0]

    def test_custom_text_with_vars(self):
        run(wife.store.save({'custom_text': '{username} 今天的老婆是'}))
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}])
        ev = make_event(user_id='U1', group_id='G1', username='小红')
        run(wife.today_wife(ev, None))
        content, _ = ev.reply.last
        assert '小红 今天的老婆是' in content

    def test_avatar_px_format(self):
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        assert '#50px #50px' in ev.reply.last[0]

    def test_buttons_passed(self):
        btns = [[{'text': '再来一次', 'type': 2, 'data': '今日老婆'}]]
        run(wife.store.save({'buttons': btns}))
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        # 共享组件会归一化按钮 (补默认样式 style=1), 与「关键词回复」逻辑/样式统一
        assert ev.reply.last[1].get('buttons') == [[{'text': '再来一次', 'type': 2, 'data': '今日老婆', 'style': 1}]]

    def test_callback_button_strips_reply_when_sent(self):
        # type=1 回调按钮的 callback_reply 是插件级字段, 下发给框架时必须剥离
        btns = [[{'text': '点我', 'type': 1, 'data': 'cb_wife', 'callback_reply': '你点击了~'}]]
        run(wife.store.save({'buttons': btns}))
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}])
        ev = make_event(user_id='U1', group_id='G1')
        run(wife.today_wife(ev, None))
        sent = ev.reply.last[1].get('buttons')
        assert sent == [[{'text': '点我', 'type': 1, 'data': 'cb_wife', 'style': 1}]]
        assert 'callback_reply' not in sent[0][0]

    def test_callback_provider_resolves_reply(self):
        # 注册的回调提供者应能根据 data 命中按钮并返回渲染后的 callback_reply
        btns = [[{'text': '点我', 'type': 1, 'data': 'cb_wife', 'callback_reply': '你好 {user_at}'}]]
        run(wife.store.save({'buttons': btns}))
        ev = make_event(user_id='U9', group_id='G1')
        assert wife._wife_callback_provider(ev, 'cb_wife') == '你好 <@U9>'
        assert wife._wife_callback_provider(ev, 'no_such') is None

    def test_error_handling_friendly_message(self):
        set_group_members('G1', [{'userid': 'U1'}, {'userid': 'U2'}])
        orig = wife._get_group_members_cached
        wife._get_group_members_cached = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom'))
        try:
            ev = make_event(user_id='U1', group_id='G1')
            run(wife.today_wife(ev, None))
            content, kw = ev.reply.last
            assert '暂时不可用' in content
            assert kw.get('msg_type') == 0
        finally:
            wife._get_group_members_cached = orig


# ==================== 7. 多用户并发 ====================

class TestConcurrency:
    def test_shared_window_multi_user(self):
        # 同群 5 人, U1/U2 几乎同时抽取 -> 共用一个窗口, 各自锁定老婆
        set_group_members('G1', [{'userid': f'U{i}'} for i in range(1, 6)])

        async def both():
            ev1 = make_event(user_id='U1', group_id='G1')
            ev2 = make_event(user_id='U2', group_id='G1')
            await asyncio.gather(wife.today_wife(ev1, None), wife.today_wife(ev2, None))
            return ev1, ev2

        ev1, ev2 = run(both())
        # 两人都抽到 (msg_type=2)
        assert ev1.reply.last[1].get('msg_type') == 2
        assert ev2.reply.last[1].get('msg_type') == 2
        # 共用同一个窗口
        picks = wife.state._data['G1']['picks']
        assert 'U1' in picks and 'U2' in picks
        # 各自的老婆被记录, 且与消息内容一致
        assert wife_in(ev1.reply.last[0]) == picks['U1']
        assert wife_in(ev2.reply.last[0]) == picks['U2']

    def test_concurrent_same_user_single_pick(self):
        # 同一用户并发触发两次 -> 锁串行, 只锁定一个老婆, 第二次返回同一个
        set_group_members('G1', [{'userid': f'U{i}'} for i in range(1, 6)])

        async def twice():
            ev1 = make_event(user_id='U1', group_id='G1')
            ev2 = make_event(user_id='U1', group_id='G1')
            await asyncio.gather(wife.today_wife(ev1, None), wife.today_wife(ev2, None))
            return ev1, ev2

        ev1, ev2 = run(twice())
        w1, w2 = wife_in(ev1.reply.last[0]), wife_in(ev2.reply.last[0])
        assert w1 == w2  # 同一个老婆
        assert wife.state._data['G1']['picks']['U1'] == w1


# ==================== 8. 管理指令 ====================

class TestAdminCommands:
    def test_reset_group_cmd(self):
        run(wife.state.record_pick('G1', 'U1', 'W1'))
        ev = make_event(user_id='OWNER', group_id='G1')
        run(wife.reset_cooldown_cmd(ev, None))
        assert wife.state.get_pick('G1', 'U1') is None
        assert '✅' in ev.reply.last[0]

    def test_reset_all_cmd(self):
        run(wife.state.record_pick('G1', 'U1', 'W1'))
        run(wife.state.record_pick('G2', 'U2', 'W2'))
        ev = make_event(user_id='OWNER', group_id='G1')
        run(wife.reset_all_cooldown(ev, None))
        assert wife.state.get_pick('G1', 'U1') is None
        assert wife.state.get_pick('G2', 'U2') is None


# ==================== 9. Web API ====================

def _route(method, path):
    return sys.modules['core.plugin.web_pages']._routes[(method, wife._API + path)]


class TestWebAPI:
    def test_get_config_includes_vars(self):
        run(wife.store.init())
        data = call_api(_route('GET', '/config'))
        assert data['ok'] is True
        assert data['data']['custom_text'] == '今天你的老婆是'
        assert 'user_id' in data['vars']
        assert 'remaining' in data['vars']

    def test_post_config_roundtrip(self):
        out = call_api(_route('POST', '/config'),
                       {'custom_text': '抽到的老婆是', 'cooldown_hours': 12,
                        'already_drawn_text': '已抽, {remaining}后再来'})
        assert out['ok'] is True
        data = call_api(_route('GET', '/config'))
        assert data['data']['custom_text'] == '抽到的老婆是'
        assert data['data']['cooldown_hours'] == 12
        assert data['data']['already_drawn_text'] == '已抽, {remaining}后再来'

    def test_post_config_bad_body(self):
        out = call_api(_route('POST', '/config'), ValueError('bad json'))
        assert out['ok'] is False
        assert 'message' in out

    def test_post_config_invalid_cooldown(self):
        out = call_api(_route('POST', '/config'), {'cooldown_hours': -5})
        assert out['ok'] is False
        assert '冷却时间' in out['message']

    def test_reset_cooldown(self):
        run(wife.state.record_pick('G1', 'U1', 'W1'))
        out = call_api(_route('POST', '/reset_cooldown'), {})
        assert out['ok'] is True
        assert wife.state.get_pick('G1', 'U1') is None

    def test_reset_group_cooldown(self):
        run(wife.state.record_pick('G1', 'U1', 'W1'))
        run(wife.state.record_pick('G2', 'U2', 'W2'))
        out = call_api(_route('POST', '/reset_group_cooldown'), {'group_id': 'G1'})
        assert out['ok'] is True
        assert wife.state.get_pick('G1', 'U1') is None
        assert wife.state.get_pick('G2', 'U2') == 'W2'

    def test_reset_group_cooldown_missing_id(self):
        out = call_api(_route('POST', '/reset_group_cooldown'), {})
        assert out['ok'] is True
