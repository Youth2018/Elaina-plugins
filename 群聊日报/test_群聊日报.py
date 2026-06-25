# -*- coding: utf-8 -*-
"""群聊日报 插件测试用例

覆盖：
1. 配置数据合法性校验（时间 / 角色 / 周期起点）
2. 角色权限识别与验证（member_role 关联、master 始终放行）
3. 配置持久化 + mtime 热重载（重启自动加载、变更即时生效）
4. Web 面板 API 路由（GET /state、POST /config，含错误提示）
5. 定时推送（到点判定 _compute_due、主动推送 _do_scheduled_push）

设计说明：插件依赖 ElainaBot 框架的 core.* 模块。为使测试脱离框架独立运行，
本文件在导入插件前向 sys.modules 注入一组轻量 stub（仅实现插件用到的接口），
并用临时目录承载 YAML/SQLite 数据。运行：``pytest test_群聊日报.py -v``
"""

import asyncio
import importlib
import json
import os
import sys
import tempfile
import types

import pytest

# ============ 构造框架 stub（必须在导入 main 之前完成） ============

_TMP = tempfile.mkdtemp(prefix='gdr_test_')


class _FakeCtx:
    """以临时目录中的 JSON 文件模拟 ctx 的 YAML 读写（避免 yaml 依赖）。"""

    def __init__(self, base):
        self.base = base
        self.name = '群聊日报'

    def get_data_path(self, filename):
        return os.path.join(self.base, filename)

    def _read(self, path):
        if not os.path.exists(path):
            return {}
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)

    def _write(self, path, data):
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)

    def ensure_config(self, defaults, filename='config.yaml', comments=None):
        p = self.get_data_path(filename)
        if not os.path.exists(p):
            self._write(p, dict(defaults))

    def read_config(self, filename='config.yaml'):
        return self._read(self.get_data_path(filename))

    def save_config(self, data, filename='config.yaml', comments=None):
        self._write(self.get_data_path(filename), data)

    async def read_config_async(self, filename='config.yaml'):
        return self._read(self.get_data_path(filename))

    async def save_config_async(self, data, filename='config.yaml', comments=None):
        self._write(self.get_data_path(filename), data)


class _FakeCfg:
    def __init__(self):
        self._bots = {'app1': {'owner_ids': ['OWNER_UID']}}

    def get_bot_config(self, appid):
        return self._bots.get(appid, {})

    def get_bot_setting(self, appid, key, default=None):
        return default


class _FakeSender:
    def __init__(self):
        self.calls = []

    async def send_to_group(self, group_id, content=None, **kwargs):
        self.calls.append({'group_id': group_id, 'content': content, 'kwargs': kwargs})
        return {'ok': True}


class _FakeBot:
    def __init__(self):
        self.sender = _FakeSender()


class _FakeBotManager:
    def __init__(self):
        self._bots = {}

    def get_bot(self, appid):
        return self._bots.get(appid)

    def get_full_access_groups(self):
        return set()


def _install_stubs():
    ctx_obj = _FakeCtx(_TMP)

    m_ctx = types.ModuleType('core.plugin.context')
    m_ctx.ctx = ctx_obj

    m_cfg = types.ModuleType('core.base.config')
    m_cfg.cfg = _FakeCfg()

    m_log = types.ModuleType('core.base.logger')
    m_log.PLUGIN = 'PLUGIN'
    import logging

    def _get_logger(*a, **k):
        return logging.getLogger('gdr_test')

    def _report_error(*a, **k):
        return None

    m_log.get_logger = _get_logger
    m_log.report_error = _report_error

    m_mgr = types.ModuleType('core.bot.manager')
    m_mgr._bot_manager_ref = _FakeBotManager()

    m_dec = types.ModuleType('core.plugin.decorators')

    def _handler(*a, **k):
        def deco(fn):
            return fn
        return deco

    def _interceptor(*a, **k):
        def deco(fn):
            return fn
        return deco

    def _on_load(fn):
        return fn

    def _on_unload(fn):
        return fn

    m_dec.handler = _handler
    m_dec.interceptor = _interceptor
    m_dec.on_load = _on_load
    m_dec.on_unload = _on_unload

    m_web = types.ModuleType('core.plugin.web_pages')
    m_web._pages = {}
    m_web._routes = {}

    def _register_page(**kwargs):
        m_web._pages[kwargs.get('key')] = kwargs

    def _unregister_page(key):
        m_web._pages.pop(key, None)

    def _register_route(method, path, handler=None, *, auth=True):
        def _add(fn):
            m_web._routes[(method.upper(), path)] = fn
            return fn
        return _add(handler) if handler is not None else _add

    m_web.register_page = _register_page
    m_web.unregister_page = _unregister_page
    m_web.register_route = _register_route

    # 构造父包，避免 import core.plugin.context 失败
    for name in ('core', 'core.plugin', 'core.base', 'core.bot'):
        if name not in sys.modules:
            pkg = types.ModuleType(name)
            pkg.__path__ = []
            sys.modules[name] = pkg

    sys.modules['core.plugin.context'] = m_ctx
    sys.modules['core.base.config'] = m_cfg
    sys.modules['core.base.logger'] = m_log
    sys.modules['core.bot.manager'] = m_mgr
    sys.modules['core.plugin.decorators'] = m_dec
    sys.modules['core.plugin.web_pages'] = m_web

    return ctx_obj, m_cfg, m_mgr._bot_manager_ref, m_web


_CTX, _CFG, _MGR, _WEB = _install_stubs()

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
main = importlib.import_module('main')


# ============ 测试辅助 ============

class _Event:
    def __init__(self, member_role='', user_id='U1', appid='app1', group_id='G1', content='日报'):
        self.member_role = member_role
        self.user_id = user_id
        self.appid = appid
        self.group_id = group_id
        self.content = content
        self.replies = []

    async def reply(self, text, msg_type=0, **kwargs):
        self.replies.append({'text': text, 'msg_type': msg_type})
        return {'ok': True}


class _Request:
    def __init__(self, body=None, raise_json=False):
        self._body = body
        self._raise = raise_json

    async def json(self):
        if self._raise:
            raise ValueError('not json')
        return self._body


def _resp_json(resp):
    """解析 aiohttp web.Response(json_response) 的 body 为 dict。"""
    body = resp.body
    if isinstance(body, (bytes, bytearray)):
        body = body.decode('utf-8')
    return json.loads(body)


async def _new_store():
    """构造一个使用独立配置文件的全新 ConfigStore（异步上下文中使用）。"""
    s = main.ConfigStore()
    await s.init()
    return s


def _fresh_store():
    """同步上下文中构造全新 ConfigStore。"""
    return asyncio.run(_new_store())


# ============ 1. 配置合法性校验 ============

class TestValidation:
    def test_normalize_time_ok(self):
        assert main._normalize_time('9:5'.replace('5', '05')) == '09:05'
        assert main._normalize_time('09:30') == '09:30'
        assert main._normalize_time('23:59') == '23:59'
        assert main._normalize_time('00:00') == '00:00'
        assert main._normalize_time('7:08') == '07:08'

    @pytest.mark.parametrize('bad', ['24:00', '12:60', 'aa:bb', '9', '12-30', '', '25:10'])
    def test_normalize_time_bad(self, bad):
        with pytest.raises(ValueError):
            main._normalize_time(bad)

    def test_normalize_time_non_str(self):
        with pytest.raises(ValueError):
            main._normalize_time(930)

    def test_validate_push_times_dedup_sorted(self):
        assert main._validate_push_times(['09:00', '08:00', '09:00']) == ['08:00', '09:00']

    def test_validate_push_times_type(self):
        with pytest.raises(ValueError):
            main._validate_push_times('09:00')

    def test_validate_push_times_propagates_bad(self):
        with pytest.raises(ValueError):
            main._validate_push_times(['09:00', '99:99'])

    def test_validate_roles_ok(self):
        # 始终按 owner/admin/member 固定顺序输出
        assert main._validate_roles(['member', 'owner']) == ['owner', 'member']
        assert main._validate_roles(['ADMIN']) == ['admin']

    def test_validate_roles_empty(self):
        with pytest.raises(ValueError):
            main._validate_roles([])

    def test_validate_roles_unknown(self):
        with pytest.raises(ValueError):
            main._validate_roles(['owner', 'superuser'])

    def test_validate_roles_type(self):
        with pytest.raises(ValueError):
            main._validate_roles('owner')

    def test_validate_hour_ok(self):
        assert main._validate_hour(0) == 0
        assert main._validate_hour('4') == 4
        assert main._validate_hour(23) == 23

    @pytest.mark.parametrize('bad', [-1, 24, 99, 'x', None])
    def test_validate_hour_bad(self, bad):
        with pytest.raises(ValueError):
            main._validate_hour(bad)

    def test_sanitize_push_times_lenient(self):
        # 加载时宽容：丢弃非法项，不抛异常
        assert main._sanitize_push_times(['09:00', 'bad', '08:00']) == ['08:00', '09:00']
        assert main._sanitize_push_times('nope') == []

    def test_sanitize_roles_fallback(self):
        # 非法/为空时回退到全部角色
        assert main._sanitize_roles([]) == list(main.ROLE_KEYS)
        assert main._sanitize_roles(['weird']) == list(main.ROLE_KEYS)
        assert main._sanitize_roles(['member']) == ['member']


# ============ 2. 角色识别与权限验证 ============

class TestRolesAndPermission:
    @pytest.mark.parametrize('raw,expected', [
        ('owner', 'owner'), ('creator', 'owner'), ('群主', 'owner'), ('4', 'owner'),
        ('admin', 'admin'), ('administrator', 'admin'), ('管理员', 'admin'), ('2', 'admin'),
        ('member', 'member'), ('', 'member'), ('random', 'member'), (None, 'member'),
    ])
    def test_resolve_role(self, raw, expected):
        assert main._resolve_role(_Event(member_role=raw)) == expected

    def test_is_master_true(self):
        assert main._is_master(_Event(user_id='OWNER_UID', appid='app1')) is True

    def test_is_master_false(self):
        assert main._is_master(_Event(user_id='RANDOM', appid='app1')) is False

    def test_permission_allowed_role(self):
        cfg = {'allowed_roles': ['admin', 'member']}
        ok, role = main._check_permission(_Event(member_role='admin', user_id='X'), cfg)
        assert ok is True and role == 'admin'

    def test_permission_denied_role(self):
        cfg = {'allowed_roles': ['owner']}
        ok, role = main._check_permission(_Event(member_role='member', user_id='X'), cfg)
        assert ok is False and role == 'member'

    def test_permission_master_always_allowed(self):
        cfg = {'allowed_roles': ['owner']}  # member 不在允许列表
        ev = _Event(member_role='member', user_id='OWNER_UID', appid='app1')
        ok, role = main._check_permission(ev, cfg)
        assert ok is True  # master 始终放行

    def test_ensure_allowed_denied_replies(self):
        async def run():
            s = await _new_store()
            await s.update({'allowed_roles': ['owner']})
            main.store = s  # 让 _ensure_allowed 使用该 store
            ev = _Event(member_role='member', user_id='X')
            allowed, _ = await main._ensure_allowed(ev)
            return allowed, ev.replies

        allowed, replies = asyncio.run(run())
        assert allowed is False
        assert replies and '无权发起' in replies[0]['text']


# ============ 3. 持久化 + mtime 热重载 ============

class TestConfigStore:
    def test_defaults_loaded(self):
        # 重置共享配置文件，确保读到的是默认值
        cfg_path = _CTX.get_data_path(main._CONFIG_FILE)
        if os.path.exists(cfg_path):
            os.remove(cfg_path)
        s = _fresh_store()
        snap = s.snapshot()
        assert snap['push_enabled'] is False
        assert snap['allowed_roles'] == list(main.ROLE_KEYS)
        assert snap['cycle_start_hour'] == 4

    def test_update_persists_and_reloads(self):
        async def run():
            s = await _new_store()
            await s.update({
                'push_enabled': True,
                'push_times': ['09:30', '08:00'],
                'allowed_roles': ['owner', 'admin'],
                'cycle_start_hour': 6,
            })
            # 新建 store 指向同一文件 → 模拟"重启后自动加载"
            s2 = main.ConfigStore()
            await s2.init()
            return s2.snapshot()

        snap = asyncio.run(run())
        assert snap['push_enabled'] is True
        assert snap['push_times'] == ['08:00', '09:30']
        assert snap['allowed_roles'] == ['owner', 'admin']
        assert snap['cycle_start_hour'] == 6

    def test_update_validation_rejects(self):
        async def run():
            s = await _new_store()
            with pytest.raises(ValueError):
                await s.update({'cycle_start_hour': 99})
            with pytest.raises(ValueError):
                await s.update({'allowed_roles': []})
            with pytest.raises(ValueError):
                await s.update({'push_times': ['99:99']})
        asyncio.run(run())

    def test_hot_reload_on_external_change(self):
        async def run():
            s = await _new_store()
            path = _CTX.get_data_path(main._CONFIG_FILE)
            data = _CTX._read(path)
            data['cycle_start_hour'] = 11
            data['allowed_roles'] = ['admin']
            _CTX._write(path, data)
            # 强制改 mtime 以确保被检测到
            future = os.path.getmtime(path) + 100
            os.utime(path, (future, future))
            await s.maybe_reload()
            return s.snapshot()

        snap = asyncio.run(run())
        assert snap['cycle_start_hour'] == 11
        assert snap['allowed_roles'] == ['admin']


# ============ 4. Web 面板 API 路由 ============

class TestWebRoutes:
    def test_state_route(self):
        async def run():
            s = await _new_store()
            await s.update({'push_enabled': True, 'push_times': ['07:00']})
            main.store = s
            resp = await main._route_state(_Request())
            return _resp_json(resp)

        data = asyncio.run(run())
        assert data['success'] is True
        assert data['config']['push_enabled'] is True
        assert data['config']['push_times'] == ['07:00']
        assert [r['key'] for r in data['roles']] == list(main.ROLE_KEYS)
        # 仅暴露面板需要的字段，不含 stop_words
        assert 'stop_words' not in data['config']

    def test_config_route_ok(self):
        async def run():
            s = await _new_store()
            main.store = s
            body = {'push_enabled': True, 'push_times': ['10:00', '09:00'],
                    'allowed_roles': ['owner'], 'cycle_start_hour': 5}
            resp = await main._route_config(_Request(body=body))
            return _resp_json(resp), s.snapshot()

        data, snap = asyncio.run(run())
        assert data['success'] is True
        assert data['config']['push_times'] == ['09:00', '10:00']
        assert snap['allowed_roles'] == ['owner']
        assert snap['cycle_start_hour'] == 5

    def test_config_route_invalid_json(self):
        async def run():
            main.store = await _new_store()
            resp = await main._route_config(_Request(raise_json=True))
            return resp.status, _resp_json(resp)

        status, data = asyncio.run(run())
        assert status == 400 and data['success'] is False

    def test_config_route_validation_error(self):
        async def run():
            main.store = await _new_store()
            resp = await main._route_config(_Request(body={'cycle_start_hour': 50}))
            return resp.status, _resp_json(resp)

        status, data = asyncio.run(run())
        assert status == 400
        assert data['success'] is False
        assert '0~23' in data['message'] or '0' in data['message']

    def test_config_route_empty_roles_error(self):
        async def run():
            main.store = await _new_store()
            resp = await main._route_config(_Request(body={'allowed_roles': []}))
            return resp.status, _resp_json(resp)

        status, data = asyncio.run(run())
        assert status == 400 and data['success'] is False

    def test_config_route_no_fields(self):
        async def run():
            main.store = await _new_store()
            resp = await main._route_config(_Request(body={'unrelated': 1}))
            return resp.status, _resp_json(resp)

        status, data = asyncio.run(run())
        assert status == 400 and data['success'] is False


# ============ 5. 定时推送 ============

class TestScheduler:
    def test_compute_due_hit(self):
        from datetime import datetime
        now = datetime(2026, 6, 24, 9, 30, 5)
        due = main._compute_due(now, ['09:30', '10:00'], set())
        assert ('2026-06-24', '09:30') in due
        assert ('2026-06-24', '10:00') not in due

    def test_compute_due_no_repeat(self):
        from datetime import datetime
        now = datetime(2026, 6, 24, 9, 30, 0)
        fired = {('2026-06-24', '09:30')}
        assert main._compute_due(now, ['09:30'], fired) == []

    def test_compute_due_miss(self):
        from datetime import datetime
        now = datetime(2026, 6, 24, 9, 31, 0)
        assert main._compute_due(now, ['09:30'], set()) == []

    def test_do_scheduled_push_sends_active_groups(self):
        from datetime import datetime

        async def run():
            # 准备 DB：在当前周期内为 G_ACTIVE 写入消息
            cfg_data = main.store.snapshot() if main.store._loaded else dict(main.DEFAULT_CONFIG)
            cfg_data = dict(main.DEFAULT_CONFIG)
            start_dt, end_dt = main._get_cycle_range(cycle_hour=int(cfg_data['cycle_start_hour']))
            ts = int((start_dt.timestamp() + end_dt.timestamp()) / 2)
            await asyncio.to_thread(main._db)
            await asyncio.to_thread(main._append_message, 'G_ACTIVE', {
                'user_id': 'U1', 'nickname': 'A', 'content': '你好世界',
                'raw_content': '你好世界', 'msg_type': 'text',
                'event_type': 'GROUP_MESSAGE_CREATE', 'timestamp': ts, 'message_id': 'm1',
            })
            await asyncio.to_thread(main._append_message, 'G_ACTIVE', {
                'user_id': 'U2', 'nickname': 'B', 'content': '今天天气不错',
                'raw_content': '今天天气不错', 'msg_type': 'text',
                'event_type': 'GROUP_MESSAGE_CREATE', 'timestamp': ts + 1, 'message_id': 'm2',
            })
            # 注入 fake bot
            bot = _FakeBot()
            _MGR._bots = {'app1': bot}
            await main._do_scheduled_push(cfg_data)
            return bot.sender.calls

        calls = asyncio.run(run())
        assert any(c['group_id'] == 'G_ACTIVE' for c in calls)
        # 主动推送使用 markdown(msg_type=2) 且跳过后缀
        active = [c for c in calls if c['group_id'] == 'G_ACTIVE'][0]
        assert active['kwargs'].get('msg_type') == 2
        assert active['kwargs'].get('skip_suffix') is True

    def test_do_scheduled_push_no_bots(self):
        async def run():
            _MGR._bots = {}
            # 不应抛异常
            await main._do_scheduled_push(dict(main.DEFAULT_CONFIG))
            return True

        assert asyncio.run(run()) is True


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-v']))
