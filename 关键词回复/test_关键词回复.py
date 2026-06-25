# -*- coding: utf-8 -*-
"""关键词回复 插件测试用例

覆盖本次优化的两项新功能 + 向后兼容：
1. 群聊定向 (group_ids): 空=全部群生效, 非空=仅指定群触发 (私聊不触发)
2. 自定义按钮 (buttons): 二维数组归一化/校验/下发剥离插件字段/回调查找
3. 数据清洗 (_sanitize_group_ids / _sanitize_buttons / _sanitize_button)
4. 面板校验 (_validate_buttons) 的错误提示
5. 向后兼容: 无 group_ids/buttons 的旧规则照常匹配
6. 持久化 + mtime 热重载: group_ids/buttons 经 YAML 存读保持一致
7. Web API: /rule 拒绝非法按钮, /test 支持 group_id 并返回 buttons

设计说明：插件依赖 ElainaBot 框架的 core.* 模块。为脱离框架独立运行，
本文件在导入插件前向 sys.modules 注入一组轻量 stub，并用临时目录承载 YAML。
运行：``pytest test_关键词回复.py -v``
"""

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import types

import pytest
import yaml

_TMP = tempfile.mkdtemp(prefix='kwr_test_')


# ============ 框架 stub（必须在导入插件之前完成） ============

class _FakeCtx:
    """以临时目录中的真实 YAML 文件模拟 ctx 的数据读写。"""

    def __init__(self, base):
        self.base = base

    def get_data_path(self, filename):
        return os.path.join(self.base, filename)

    def data_exists(self, filename):
        return os.path.exists(self.get_data_path(filename))

    async def save_data_async(self, filename, content):
        with open(self.get_data_path(filename), 'w', encoding='utf-8') as f:
            f.write(content if isinstance(content, str) else str(content))

    async def read_config_async(self, filename):
        p = self.get_data_path(filename)
        if not os.path.exists(p):
            return {}
        with open(p, 'r', encoding='utf-8') as f:
            return yaml.safe_load(f) or {}


def _install_stubs():
    ctx_obj = _FakeCtx(_TMP)

    m_ctx = types.ModuleType('core.plugin.context')
    m_ctx.ctx = ctx_obj

    m_log = types.ModuleType('core.base.logger')
    m_log.PLUGIN = 'PLUGIN'
    import logging

    m_log.get_logger = lambda *a, **k: logging.getLogger('kwr_test')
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

    def _register_route(method, path, handler=None, *, auth=True):
        def _add(fn):
            m_web._routes[(method.upper(), path)] = fn
            return fn
        return _add(handler) if handler is not None else _add

    m_web.register_page = _register_page
    m_web.unregister_page = _unregister_page
    m_web.register_route = _register_route

    for name in ('core', 'core.plugin', 'core.base'):
        if name not in sys.modules:
            pkg = types.ModuleType(name)
            pkg.__path__ = []
            sys.modules[name] = pkg

    sys.modules['core.plugin.context'] = m_ctx
    sys.modules['core.base.logger'] = m_log
    sys.modules['core.plugin.decorators'] = m_dec
    sys.modules['core.plugin.web_pages'] = m_web
    return ctx_obj


_CTX = _install_stubs()

# 以文件路径加载插件模块 (名称含中文/不是合法标识符)
_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location('kwr_plugin', os.path.join(_HERE, '关键词回复.py'))
kwr = importlib.util.module_from_spec(_spec)
sys.modules['kwr_plugin'] = kwr
_spec.loader.exec_module(kwr)


# ============ 工具 ============

def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def make_event(**kw):
    defaults = dict(
        user_id='U1', username='张三', group_id='', content='', raw_content='',
        is_group=False, is_direct=True, is_bot=False, is_lifecycle=False,
        is_interaction=False, chat_type='direct', message_id='M1',
    )
    defaults.update(kw)
    return types.SimpleNamespace(**defaults)


def group_event(group_id, content='hi'):
    return make_event(group_id=group_id, content=content, is_group=True,
                      is_direct=False, chat_type='group')


class _FakeRequest:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


def call_api(route_fn, payload):
    resp = run(route_fn(_FakeRequest(payload)))
    return resp.status, json.loads(resp.text)


@pytest.fixture(autouse=True)
def _fresh_store():
    """每个用例用干净的内存 store (不依赖磁盘上的默认 YAML)。"""
    kwr.store._rules = []
    kwr.store._config = dict(kwr.DEFAULT_CONFIG)
    kwr.store._loaded = True
    yield


# ==================== 1. _sanitize_group_ids ====================

class TestSanitizeGroupIds:
    def test_empty(self):
        assert kwr._sanitize_group_ids(None) == []
        assert kwr._sanitize_group_ids('') == []
        assert kwr._sanitize_group_ids([]) == []

    def test_string_separators(self):
        assert kwr._sanitize_group_ids('G1, G2  G3,，G4、G5') == ['G1', 'G2', 'G3', 'G4', 'G5']

    def test_list_and_dedup(self):
        assert kwr._sanitize_group_ids(['G1', 'G1', 'G2', '']) == ['G1', 'G2']

    def test_numeric_coerced_to_str(self):
        assert kwr._sanitize_group_ids([123, 456]) == ['123', '456']


# ==================== 2. _sanitize_button / _sanitize_buttons ====================

class TestSanitizeButton:
    def test_link_button_forces_type0(self):
        b = kwr._sanitize_button({'text': '官网', 'link': 'https://x.com', 'type': 1})
        assert b['link'] == 'https://x.com'
        assert 'type' not in b or b.get('type') != 1  # link 走 type=0, 不写 data

    def test_callback_button_keeps_data_and_reply(self):
        b = kwr._sanitize_button({'text': '点我', 'type': 1, 'data': 'cb',
                                  'callback_reply': '已点击'})
        assert b['type'] == 1 and b['data'] == 'cb'
        assert b['callback_reply'] == '已点击'

    def test_callback_reply_dropped_for_non_callback(self):
        b = kwr._sanitize_button({'text': '输入', 'type': 2, 'data': '/help',
                                  'callback_reply': 'x'})
        assert 'callback_reply' not in b

    def test_empty_text_rejected(self):
        assert kwr._sanitize_button({'text': '  ', 'type': 1, 'data': 'a'}) is None

    def test_invalid_type_falls_back(self):
        b = kwr._sanitize_button({'text': 't', 'type': 9, 'data': 'a'})
        assert b['type'] == 2

    def test_data_defaults_to_text(self):
        b = kwr._sanitize_button({'text': '菜单', 'type': 1})
        assert b['data'] == '菜单'


class TestSanitizeButtons:
    def test_none_empty(self):
        assert kwr._sanitize_buttons(None) == []
        assert kwr._sanitize_buttons([]) == []

    def test_1d_wrapped_to_single_row(self):
        rows = kwr._sanitize_buttons([{'text': 'a', 'type': 1, 'data': 'a'}])
        assert len(rows) == 1 and len(rows[0]) == 1

    def test_caps_rows_and_cols(self):
        big = [[{'text': f'r{r}c{c}', 'type': 1, 'data': f'{r}{c}'} for c in range(8)]
               for r in range(8)]
        rows = kwr._sanitize_buttons(big)
        assert len(rows) <= kwr._BTN_MAX_ROWS
        assert all(len(row) <= kwr._BTN_MAX_COLS for row in rows)


# ==================== 3. _buttons_for_send ====================

class TestButtonsForSend:
    def test_strips_callback_reply(self):
        btns = [[{'text': 't', 'type': 1, 'data': 'd', 'callback_reply': '回'}]]
        out = kwr._buttons_for_send(btns)
        assert 'callback_reply' not in out[0][0]
        assert out[0][0]['data'] == 'd'

    def test_none_when_empty(self):
        assert kwr._buttons_for_send([]) is None
        assert kwr._buttons_for_send(None) is None


# ==================== 4. _validate_buttons ====================

class TestValidateButtons:
    def test_valid_returns_none(self):
        assert kwr._validate_buttons([[{'text': 't', 'type': 1, 'data': 'd'}]]) is None

    def test_empty_returns_none(self):
        assert kwr._validate_buttons(None) is None
        assert kwr._validate_buttons([]) is None

    def test_empty_text_error(self):
        assert kwr._validate_buttons([[{'text': '', 'type': 1, 'data': 'd'}]]) is not None

    def test_link_type_requires_url(self):
        assert kwr._validate_buttons([[{'text': 't', 'type': 0}]]) is not None

    def test_too_many_rows(self):
        rows = [[{'text': 't', 'type': 1, 'data': 'd'}] for _ in range(kwr._BTN_MAX_ROWS + 1)]
        assert kwr._validate_buttons(rows) is not None

    def test_bad_style(self):
        assert kwr._validate_buttons([[{'text': 't', 'type': 1, 'data': 'd', 'style': 9}]]) is not None


# ==================== 5. 群聊定向 _group_allowed / _find_match ====================

class TestGroupTargeting:
    def test_empty_group_ids_all_groups(self):
        rule = {'group_ids': []}
        assert kwr._group_allowed(rule, group_event('GA')) is True
        assert kwr._group_allowed(rule, group_event('GB')) is True

    def test_specified_only_matches_listed(self):
        rule = {'group_ids': ['GA']}
        assert kwr._group_allowed(rule, group_event('GA')) is True
        assert kwr._group_allowed(rule, group_event('GB')) is False

    def test_specified_blocks_direct(self):
        rule = {'group_ids': ['GA']}
        assert kwr._group_allowed(rule, make_event(content='x')) is False

    def test_find_match_respects_group_targeting(self):
        run(kwr.store.add_rule({'name': 'r', 'keyword': '你好', 'match_mode': 'exact',
                                'reply': 'hi', 'scope': 'all', 'group_ids': ['GA']}))
        hit, _ = kwr._find_match('你好', group_event('GA', '你好'))
        assert hit is not None
        miss, _ = kwr._find_match('你好', group_event('GB', '你好'))
        assert miss is None


# ==================== 6. 向后兼容 ====================

class TestBackwardCompat:
    def test_rule_without_new_fields_matches(self):
        # 旧规则: 不含 group_ids / buttons
        run(kwr.store.add_rule({'name': 'old', 'keyword': '帮助', 'match_mode': 'fuzzy',
                                'reply': '帮助内容', 'scope': 'all'}))
        rule = kwr.store.get_rules()[0]
        assert rule['group_ids'] == []      # 补全为空 = 所有群
        assert rule['buttons'] == []
        hit, _ = kwr._find_match('请问帮助', group_event('GANY', '请问帮助'))
        assert hit is not None
        hit2, _ = kwr._find_match('帮助', make_event(content='帮助'))  # 私聊也命中
        assert hit2 is not None


# ==================== 7. 回调查找 _find_callback_reply ====================

class TestCallbackReply:
    def test_find_callback_reply(self):
        run(kwr.store.add_rule({
            'name': 'm', 'keyword': '菜单', 'match_mode': 'exact', 'reply': 'r', 'scope': 'all',
            'buttons': [[{'text': '点我', 'type': 1, 'data': 'cb_x', 'callback_reply': '你点了!'}]],
        }))
        assert kwr._find_callback_reply('cb_x') == '你点了!'
        assert kwr._find_callback_reply('nope') is None

    def test_disabled_rule_ignored(self):
        run(kwr.store.add_rule({
            'name': 'm', 'keyword': '菜单', 'match_mode': 'exact', 'reply': 'r', 'scope': 'all',
            'enabled': False,
            'buttons': [[{'text': '点我', 'type': 1, 'data': 'cb_y', 'callback_reply': 'z'}]],
        }))
        assert kwr._find_callback_reply('cb_y') is None


# ==================== 8. 持久化 + 热重载 ====================

class TestPersistence:
    def test_roundtrip_group_ids_and_buttons(self):
        run(kwr.store.add_rule({
            'name': 'p', 'keyword': 'k', 'match_mode': 'exact', 'reply': 'r', 'scope': 'all',
            'group_ids': ['G1', 'G2'],
            'buttons': [[{'text': '官网', 'link': 'https://x.com', 'style': 1},
                         {'text': '回调', 'type': 1, 'data': 'd', 'callback_reply': '答'}]],
        }))
        # 强制从磁盘重新加载, 模拟重启
        run(kwr.store.maybe_reload(force=True))
        rules = [r for r in kwr.store.get_rules() if r['name'] == 'p']
        assert rules, 'reloaded rule missing'
        r = rules[0]
        assert r['group_ids'] == ['G1', 'G2']
        assert r['buttons'][0][0]['link'] == 'https://x.com'
        assert r['buttons'][0][1]['callback_reply'] == '答'


# ==================== 9. Web API ====================

class TestWebAPI:
    def test_save_rule_rejects_bad_buttons(self):
        status, body = call_api(kwr.api_save_rule, {
            'name': 'x', 'keyword': 'k', 'match_mode': 'exact', 'reply': 'r',
            'buttons': [[{'text': '', 'type': 1, 'data': 'd'}]],  # 空文字 -> 非法
        })
        assert status == 400 and body['success'] is False

    def test_save_rule_accepts_valid(self):
        status, body = call_api(kwr.api_save_rule, {
            'name': 'x', 'keyword': 'k', 'match_mode': 'exact', 'reply': 'r',
            'group_ids': ['GA'],
            'buttons': [[{'text': '官网', 'link': 'https://x.com'}]],
        })
        assert status == 200 and body['success'] is True
        assert body['rule']['group_ids'] == ['GA']

    def test_test_api_group_targeting_and_buttons(self):
        run(kwr.store.add_rule({
            'name': 't', 'keyword': '菜单', 'match_mode': 'exact', 'reply': 'r', 'scope': 'all',
            'group_ids': ['GA'],
            'buttons': [[{'text': '点我', 'type': 1, 'data': 'd'}]],
        }))
        # 指定命中群
        _, body = call_api(kwr.api_test, {'content': '菜单', 'is_group': True, 'group_id': 'GA'})
        assert body['matched'] is not None
        assert body['buttons'] and body['buttons'][0][0]['text'] == '点我'
        # 非命中群
        _, body2 = call_api(kwr.api_test, {'content': '菜单', 'is_group': True, 'group_id': 'GB'})
        assert body2['matched'] is None


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-v']))
