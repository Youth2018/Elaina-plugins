# -*- coding: utf-8 -*-
"""今日人品 插件测试用例 (v1.0.0)

覆盖全部核心逻辑:
1. calc_score: 纯随机算法 (linear/gaussian/random) 的确定性、范围、跨天/跨用户变化
2. _gen_seed: 种子稳定性与差异性
3. pick_level: 分数命中等级 / 边界 / 未命中回退
4. render_vars: 系统变量替换 (已知/未知/异常容错)
5. validate_config: 各字段合法性校验 (算法/模式/超时/宽度/等级/按钮)
6. ConfigStore: 默认值合并 / 热重载 / 面板保存往返 / 非法配置拒绝
7. 图片获取 _fetch_image_url: 正常 / 非 200 / 网络异常 / 缺 url -> 错误处理
8. jrrp handler: 正常图文输出 / 图片失败降级为纯文本+提示 / 异常友好提示 / 按钮
9. 回调提供者 _jrrp_callback_provider: callback_reply 命中与变量替换
10. Web API: GET config / POST 校验 / preview

运行: ``pytest test_今日人品.py -v``
"""

import asyncio
import importlib.util
import json
import os
import re
import sys
import tempfile
import types
from datetime import datetime

import pytest
import yaml

_TMP = tempfile.mkdtemp(prefix='jrrp_test_')


# ============ 框架 stub (必须在导入插件之前完成) ============

class _FakeCtx:
    def __init__(self, base):
        self.base = base

    def get_data_path(self, filename):
        return os.path.join(self.base, filename)

    def ensure_config(self, default, filename, comments=None):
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


# ---- 可控的 fake aiohttp (ClientSession + web.json_response) ----

class _FakeImageState:
    """控制 _fetch_image_url 的网络行为。"""
    mode = 'ok'          # ok / status / exception / no_url / bad_json
    status = 200
    payload = {'url': 'https://img.example/abc.png', 'type': 'png'}


_IMG = _FakeImageState()


class _FakeResp:
    def __init__(self):
        self.status = _IMG.status if _IMG.mode == 'status' else 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, content_type=None):
        if _IMG.mode == 'no_url':
            return {'type': 'png'}
        if _IMG.mode == 'bad_json':
            raise ValueError('bad json')
        return _IMG.payload


class _FakeSession:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def get(self, url):
        if _IMG.mode == 'exception':
            raise RuntimeError('network down')
        return _FakeResp()


class _FakeTimeout:
    def __init__(self, *a, **k):
        pass


def _install_stubs():
    ctx_obj = _FakeCtx(_TMP)

    m_ctx = types.ModuleType('core.plugin.context')
    m_ctx.ctx = ctx_obj

    m_log = types.ModuleType('core.base.logger')
    m_log.PLUGIN = 'PLUGIN'
    import logging
    m_log.get_logger = lambda *a, **k: logging.getLogger('jrrp_test')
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

    # fake aiohttp (web.json_response + ClientSession + ClientTimeout)
    m_aiohttp = types.ModuleType('aiohttp')
    m_web_sub = types.ModuleType('aiohttp.web')

    class _Resp:
        def __init__(self, payload):
            self.payload = payload
            self.text = json.dumps(payload, ensure_ascii=False)

    m_web_sub.json_response = lambda payload: _Resp(payload)
    m_aiohttp.web = m_web_sub
    m_aiohttp.ClientSession = _FakeSession
    m_aiohttp.ClientTimeout = _FakeTimeout

    for name in ('core', 'core.plugin', 'core.base', 'core.bot'):
        if name not in sys.modules:
            pkg = types.ModuleType(name)
            pkg.__path__ = []
            sys.modules[name] = pkg

    sys.modules['core.plugin.context'] = m_ctx
    sys.modules['core.base.logger'] = m_log
    sys.modules['core.plugin.decorators'] = m_dec
    sys.modules['core.plugin.web_pages'] = m_web
    sys.modules['aiohttp'] = m_aiohttp
    sys.modules['aiohttp.web'] = m_web_sub
    return ctx_obj


_CTX = _install_stubs()

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location('jrrp_plugin', os.path.join(_HERE, '今日人品.py'))
jrrp = importlib.util.module_from_spec(_spec)
sys.modules['jrrp_plugin'] = jrrp
_spec.loader.exec_module(jrrp)


# ============ 工具 ============

def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _Reply:
    def __init__(self):
        self.calls = []

    async def __call__(self, content, **kw):
        self.calls.append((content, kw))

    @property
    def last(self):
        return self.calls[-1] if self.calls else (None, {})


class _FakeSender:
    async def get_image_size(self, url):
        return (800, 600)


def make_event(user_id='U1', group_id='G1', appid='APP', username='张三'):
    ev = types.SimpleNamespace(
        user_id=user_id, group_id=group_id, appid=appid,
        username=username, content='今日人品',
    )
    ev.reply = _Reply()
    ev.sender = _FakeSender()
    return ev


class _FakeRequest:
    def __init__(self, payload=None, query=None):
        self._payload = payload
        self.query = query or {}

    async def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


@pytest.fixture(autouse=True)
def _reset_state():
    # 每个用例前重置图片 fake 与配置文件
    _IMG.mode = 'ok'
    _IMG.status = 200
    _IMG.payload = {'url': 'https://img.example/abc.png', 'type': 'png'}
    p = _CTX.get_data_path(jrrp._CONFIG_FILE)
    if os.path.exists(p):
        os.remove(p)
    run(jrrp.store.init())
    yield


def route(method, suffix):
    routes = sys.modules['core.plugin.web_pages']._routes
    for (m, path), fn in routes.items():
        if m == method and path.endswith(suffix):
            return fn
    raise KeyError(f'{method} {suffix} not registered')


TODAY = datetime.now().strftime('%Y-%m-%d')


# ============ calc_score / _gen_seed ============

def test_seed_deterministic():
    assert jrrp._gen_seed('U1', TODAY) == jrrp._gen_seed('U1', TODAY)


def test_seed_varies_by_user():
    assert jrrp._gen_seed('U1', TODAY) != jrrp._gen_seed('U2', TODAY)


def test_seed_varies_by_date():
    assert jrrp._gen_seed('U1', '2024-01-01') != jrrp._gen_seed('U1', '2024-01-02')


def test_linear_deterministic_same_day():
    a = jrrp.calc_score('U1', TODAY, 'linear')
    b = jrrp.calc_score('U1', TODAY, 'linear')
    assert a == b


def test_linear_range():
    for uid in (f'user{i}' for i in range(500)):
        s = jrrp.calc_score(uid, TODAY, 'linear')
        assert 0 <= s <= 100


def test_gaussian_deterministic_same_day():
    a = jrrp.calc_score('U9', TODAY, 'gaussian')
    b = jrrp.calc_score('U9', TODAY, 'gaussian')
    assert a == b


def test_gaussian_range():
    for uid in (f'g{i}' for i in range(500)):
        s = jrrp.calc_score(uid, TODAY, 'gaussian')
        assert 0 <= s <= 100


def test_random_range():
    for _ in range(500):
        s = jrrp.calc_score('U1', TODAY, 'random')
        assert 0 <= s <= 100


def test_linear_varies_across_days():
    scores = {jrrp.calc_score('U1', f'2024-02-{d:02d}', 'linear') for d in range(1, 29)}
    assert len(scores) > 1  # 跨天有变化


def test_no_external_api_for_score():
    # calc_score 不应触发任何网络 (将 aiohttp 置为异常仍可计算)
    _IMG.mode = 'exception'
    assert 0 <= jrrp.calc_score('U1', TODAY, 'linear') <= 100


# ============ pick_level ============

def test_pick_level_hit():
    lv = jrrp.pick_level(95, jrrp.DEFAULT_LEVELS)
    assert lv['label'] == '大吉'


def test_pick_level_boundary_low():
    assert jrrp.pick_level(0, jrrp.DEFAULT_LEVELS)['label'] == '大凶'


def test_pick_level_boundary_high():
    assert jrrp.pick_level(100, jrrp.DEFAULT_LEVELS)['label'] == '欧皇附体'


def test_pick_level_no_match():
    lv = jrrp.pick_level(50, [{'min': 0, 'max': 10, 'label': 'x', 'message': 'y'}])
    assert lv['label'] == '未知'


# ============ render_vars ============

def test_render_known_vars():
    out = jrrp.render_vars('你好{username}, {score}分', {'username': '张三', 'score': 88})
    assert out == '你好张三, 88分'


def test_render_unknown_var_kept():
    out = jrrp.render_vars('{score}{unknown}', {'score': 5})
    assert out == '5{unknown}'


def test_render_no_placeholder():
    assert jrrp.render_vars('纯文本', {'x': 1}) == '纯文本'


def test_render_empty():
    assert jrrp.render_vars('', {}) == ''
    assert jrrp.render_vars(None, {}) == ''


# ============ validate_config ============

def test_validate_ok():
    jrrp.validate_config({
        'title': 't', 'template': 'x{score}', 'algorithm': 'linear',
        'image_mode': 'auto', 'image_timeout': 5, 'image_width': 360,
        'enable_image': True, 'levels': jrrp.DEFAULT_LEVELS, 'buttons': [],
    })


def test_validate_empty_template():
    with pytest.raises(ValueError):
        jrrp.validate_config({'template': '   '})


def test_validate_bad_algorithm():
    with pytest.raises(ValueError):
        jrrp.validate_config({'algorithm': 'foo'})


def test_validate_bad_mode():
    with pytest.raises(ValueError):
        jrrp.validate_config({'image_mode': 'square'})


def test_validate_timeout_range():
    with pytest.raises(ValueError):
        jrrp.validate_config({'image_timeout': 0})
    with pytest.raises(ValueError):
        jrrp.validate_config({'image_timeout': 99})


def test_validate_width_range():
    with pytest.raises(ValueError):
        jrrp.validate_config({'image_width': -1})
    with pytest.raises(ValueError):
        jrrp.validate_config({'image_width': 9999})


def test_validate_enable_image_bool():
    with pytest.raises(ValueError):
        jrrp.validate_config({'enable_image': 'yes'})


def test_validate_levels_empty():
    with pytest.raises(ValueError):
        jrrp.validate_config({'levels': []})


def test_validate_levels_min_gt_max():
    with pytest.raises(ValueError):
        jrrp.validate_config({'levels': [{'min': 80, 'max': 10, 'label': 'x'}]})


def test_validate_levels_out_of_range():
    with pytest.raises(ValueError):
        jrrp.validate_config({'levels': [{'min': 0, 'max': 200, 'label': 'x'}]})


def test_validate_levels_empty_label():
    with pytest.raises(ValueError):
        jrrp.validate_config({'levels': [{'min': 0, 'max': 10, 'label': '  '}]})


def test_validate_buttons_not_list():
    with pytest.raises(ValueError):
        jrrp.validate_config({'buttons': 'x'})


# ============ ConfigStore ============

def test_config_defaults():
    cfg = jrrp.store.get()
    assert cfg['algorithm'] == 'linear'
    assert cfg['enable_image'] is True
    assert isinstance(cfg['levels'], list) and cfg['levels']


def test_config_save_roundtrip():
    run(jrrp.store.save({'title': '测试运势', 'template': '{score}', 'algorithm': 'gaussian'}))
    run(jrrp.store.init())
    cfg = jrrp.store.get()
    assert cfg['title'] == '测试运势'
    assert cfg['algorithm'] == 'gaussian'


def test_config_save_rejects_invalid():
    with pytest.raises(ValueError):
        run(jrrp.store.save({'algorithm': 'invalid'}))


def test_config_hot_reload():
    # 直接改写底层 yaml, maybe_reload(force) 应读到新值
    p = _CTX.get_data_path(jrrp._CONFIG_FILE)
    data = jrrp.store.get()
    data['title'] = '热重载标题'
    with open(p, 'w', encoding='utf-8') as f:
        yaml.safe_dump(data, f, allow_unicode=True)
    run(jrrp.store.maybe_reload(force=True))
    assert jrrp.store.get()['title'] == '热重载标题'


# ============ _fetch_image_url 错误处理 ============

def test_image_ok():
    url = run(jrrp._fetch_image_url(jrrp.store.get()))
    assert url == 'https://img.example/abc.png'


def test_image_status_error():
    _IMG.mode = 'status'
    _IMG.status = 500
    assert run(jrrp._fetch_image_url(jrrp.store.get())) is None


def test_image_network_exception():
    _IMG.mode = 'exception'
    assert run(jrrp._fetch_image_url(jrrp.store.get())) is None


def test_image_missing_url():
    _IMG.mode = 'no_url'
    assert run(jrrp._fetch_image_url(jrrp.store.get())) is None


def test_image_bad_json():
    _IMG.mode = 'bad_json'
    assert run(jrrp._fetch_image_url(jrrp.store.get())) is None


def test_image_empty_api_falls_back_to_default():
    # 留空 image_api 时回退到默认接口 (健壮性), 仍能取到图片
    cfg = jrrp.store.get()
    cfg['image_api'] = ''
    assert run(jrrp._fetch_image_url(cfg)) == 'https://img.example/abc.png'


# ============ jrrp handler ============

def test_handler_outputs_markdown_with_image():
    ev = make_event()
    run(jrrp.jrrp(ev, None))
    content, kw = ev.reply.last
    assert kw.get('msg_type') == 2
    assert '![' in content and 'img.example' in content
    # 新格式: HTML 代码块 (含星级) 而非旧的「人品值」文案
    assert '```html' in content
    assert ('★' in content or '☆' in content)
    # 图片在代码块之后, 含宽与高两个尺寸 (修复手机不渲染)
    m = re.search(r'!\[今日运势 #(\d+)px #(\d+)px\]', content)
    assert m and int(m.group(1)) > 0 and int(m.group(2)) > 0


def test_handler_image_failed_degrades_to_text():
    _IMG.mode = 'exception'
    ev = make_event()
    run(jrrp.jrrp(ev, None))
    content, kw = ev.reply.last
    assert '![' not in content  # 无图片
    assert '加载失败' in content  # 追加失败提示
    assert '```html' in content   # 运势代码块仍展示


def test_handler_image_disabled_no_image_no_failtext():
    run(jrrp.store.save(dict(jrrp.store.get(), enable_image=False)))
    ev = make_event()
    run(jrrp.jrrp(ev, None))
    content, _ = ev.reply.last
    assert '![' not in content
    assert '加载失败' not in content


def test_handler_includes_buttons():
    cfg = jrrp.store.get()
    cfg['buttons'] = [[{'text': '再来', 'type': 2, 'data': '今日人品', 'style': 1}]]
    run(jrrp.store.save(cfg))
    ev = make_event()
    run(jrrp.jrrp(ev, None))
    _, kw = ev.reply.last
    assert kw.get('buttons')
    assert kw['buttons'][0][0]['text'] == '再来'


def test_handler_deterministic_score_in_output():
    ev1 = make_event(user_id='SAME')
    ev2 = make_event(user_id='SAME')
    run(jrrp.jrrp(ev1, None))
    run(jrrp.jrrp(ev2, None))
    # 同一用户同一天: 命中等级与语录块稳定不变
    cfg = jrrp.store.get()
    score = jrrp.calc_score('SAME', TODAY, cfg.get('algorithm', 'linear'))
    label = jrrp.pick_level(score, cfg['levels'])['label']
    assert label in ev1.reply.last[0]
    assert ev1.reply.last[0] == ev2.reply.last[0]


# ============ 运势语录 / 星级 / HTML 代码块 ============

def test_render_stars_basic():
    assert jrrp.render_stars(4) == '★★★★☆☆☆'
    assert jrrp.render_stars(0) == '☆☆☆☆☆☆☆'
    assert jrrp.render_stars(7) == '★★★★★★★'


def test_render_stars_clamps():
    assert jrrp.render_stars(99) == '★★★★★★★'
    assert jrrp.render_stars(-3) == '☆☆☆☆☆☆☆'
    assert jrrp.render_stars('x') == '☆☆☆☆☆☆☆'


def test_quotes_cover_all_default_levels():
    quotes = jrrp._load_quotes()
    for lv in jrrp.DEFAULT_LEVELS:
        assert quotes.get(lv['label']), f"缺少 {lv['label']} 的语录"


def test_pick_quote_deterministic():
    seed = jrrp._gen_seed('U1', TODAY)
    a = jrrp.pick_quote('中吉', seed)
    b = jrrp.pick_quote('中吉', seed)
    assert a == b
    assert a and a['sign'] and a['text']


def test_pick_quote_unknown_level_falls_back():
    q = jrrp.pick_quote('不存在的等级', 3)
    assert q is not None and q['text']


def test_build_fortune_block_format():
    blk = jrrp.build_fortune_block('中吉', '才艺', 4, '短签一句', '长段落文案')
    assert blk.startswith('```html\n<中吉+才艺 ★★★★☆☆☆>\n')
    assert blk.endswith('\n```')
    assert '短签一句\n\n长段落文案' in blk


def test_handler_outputs_html_block_with_header():
    ev = make_event(user_id='U1')
    run(jrrp.jrrp(ev, None))
    content = ev.reply.last[0]
    cfg = jrrp.store.get()
    score = jrrp.calc_score('U1', TODAY, cfg.get('algorithm', 'linear'))
    label = jrrp.pick_level(score, cfg['levels'])['label']
    m = re.search(r'```html\n<(.+?) ([★☆]{7})>', content)
    assert m, content
    assert m.group(1).startswith(label + '+')


def test_handler_exception_friendly():
    ev = make_event()

    async def boom(url):
        raise RuntimeError('x')
    # 让 get_image_size 抛错不应影响主流程 (图片尺寸失败仅降级), 这里改测模板渲染异常路径
    # 通过破坏 store 触发主异常分支
    orig = jrrp.store.get
    jrrp.store.get = lambda: (_ for _ in ()).throw(RuntimeError('cfg boom'))
    try:
        run(jrrp.jrrp(ev, None))
    finally:
        jrrp.store.get = orig
    content, kw = ev.reply.last
    assert '暂时不可用' in content


# ============ 回调提供者 ============

def test_callback_provider_match():
    cfg = jrrp.store.get()
    cfg['buttons'] = [[{'text': 'cb', 'type': 1, 'data': 'CB_DATA', 'callback_reply': '你的人品 {score}'}]]
    run(jrrp.store.save(cfg))
    ev = make_event(user_id='U1')
    out = jrrp._jrrp_callback_provider(ev, 'CB_DATA')
    assert out is not None
    assert '你的人品' in out
    assert str(jrrp.calc_score('U1', TODAY, cfg.get('algorithm', 'linear'))) in out


def test_callback_provider_no_match():
    assert jrrp._jrrp_callback_provider(make_event(), 'NOPE') is None


# ============ Web API ============

def test_api_get_config():
    resp = run(route('GET', '/config')(_FakeRequest()))
    assert resp.payload['ok'] is True
    assert 'data' in resp.payload
    assert 'score' not in resp.payload  # config 不含分数
    assert isinstance(resp.payload['vars'], list)
    assert 'styles' in resp.payload


def test_api_save_config_ok():
    resp = run(route('POST', '/config')(_FakeRequest({'title': 'API标题', 'template': '{score}'})))
    assert resp.payload['ok'] is True
    assert jrrp.store.get()['title'] == 'API标题'


def test_api_save_config_invalid():
    resp = run(route('POST', '/config')(_FakeRequest({'algorithm': 'bad'})))
    assert resp.payload['ok'] is False
    assert resp.payload['message']


def test_api_save_config_bad_json():
    resp = run(route('POST', '/config')(_FakeRequest(ValueError('not json'))))
    assert resp.payload['ok'] is False


def test_api_preview_ok():
    resp = run(route('GET', '/preview')(_FakeRequest(query={'uid': 'previewX'})))
    assert resp.payload['ok'] is True
    assert 0 <= resp.payload['score'] <= 100
    assert resp.payload['image_url'] == 'https://img.example/abc.png'


def test_api_preview_image_failed():
    _IMG.mode = 'exception'
    resp = run(route('GET', '/preview')(_FakeRequest(query={})))
    assert resp.payload['ok'] is True
    assert resp.payload['image_url'] is None
    assert resp.payload['image_failed'] is True
