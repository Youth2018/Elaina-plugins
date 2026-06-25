"""今日人品插件 — 纯随机生成每日运势 (jrrp)，附随机图片与可视化管理

参考 koishi-plugin-best-jrrp 的实现思路:
- 纯随机算法 (无外部 API 依赖) 计算人品值:
  * linear   — 线性同余 (LCG), 以 用户ID+日期 为种子, 当天稳定、跨天变化 (默认)
  * gaussian — 正态分布 (Box-Muller), 同样按 用户ID+日期 取种子
  * random   — Python random 真随机, 每次调用结果不同
- 人品值映射到运势等级 (大吉/中吉/...) + 等级文案, 等级区间可在面板自定义。
- 输出为带样式的 Markdown 图文块: 运势文本 + 其下随机展示一张图片
  (图片取自 https://api.furry.ist/ 随机福瑞图片 API, format=json 取真实链接)。
- 图片加载失败时降级为纯文本 + 提示文案 (不影响运势展示)。
- 接入共享按钮组件 (与 关键词回复/今日老婆 统一样式/校验/回调), 提供 Web 面板配置。
"""

import os
import re
import sys
import json
import math
import struct
import random
import asyncio
import importlib.util as _ilu
from datetime import datetime
from types import SimpleNamespace

import core.plugin.context as _ctx_mod
from core.plugin.decorators import handler, on_load, on_unload
from core.plugin.web_pages import register_page, register_route, unregister_page
from core.base.logger import get_logger, PLUGIN, report_error


# ─── 共享按钮组件 (与「关键词回复」「今日老婆」统一按钮逻辑/样式/回调) ───
# 以固定 sys.modules 名按文件路径加载, 保证与其它插件拿到同一模块实例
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
    'name': '今日人品',
    'author': 'Astudlox',
    'description': '纯随机生成每日运势 (jrrp), 附随机图片、运势等级与 Web 管理',
    'version': '1.0.0',
    'license': 'MIT',
}

log = get_logger(PLUGIN, '今日人品')
ctx = _ctx_mod.ctx

# ─── 常量 ───
_PAGE_KEY = 'today-jrrp'
_API = '/api/ext/jrrp'
_CONFIG_FILE = '今日人品.yaml'
_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2l2.4 7.4H22l-6 4.6 2.3 7.4-6.3-4.6L5.7 21 8 14 2 9.4h7.6z"/></svg>'

ALGORITHMS = ('linear', 'gaussian', 'random')
IMAGE_MODES = ('auto', 'box', 'large')

DEFAULT_LEVELS = [
    {'min': 100, 'max': 100, 'label': '欧皇附体', 'message': '人品溢出天际，今天宜买彩票、表白、开新坑！'},
    {'min': 90, 'max': 99, 'label': '大吉', 'message': '诸事皆宜，好运连连，放手去做吧~'},
    {'min': 70, 'max': 89, 'label': '中吉', 'message': '今天是个好日子，把握机会努力一把！'},
    {'min': 50, 'max': 69, 'label': '小吉', 'message': '平稳顺遂的一天，保持好心情就好。'},
    {'min': 30, 'max': 49, 'label': '末吉', 'message': '运势平平，按部就班、谨慎行事为妙。'},
    {'min': 10, 'max': 29, 'label': '凶', 'message': '今天宜低调，避免冲动消费与争执。'},
    {'min': 0, 'max': 9, 'label': '大凶', 'message': '诸事不顺，喝杯热水冷静一下，明天会更好。'},
]

DEFAULT_CONFIG = {
    'title': '今日人品',
    'template': '{fortune_block}',
    'algorithm': 'linear',
    'levels': DEFAULT_LEVELS,
    'enable_image': True,
    'image_api': 'https://api.furry.ist/furry-img/',
    'image_mode': 'auto',
    'image_timeout': 5,
    'image_width': 360,
    'image_fail_text': '（今日运势图加载失败，仅展示运势~）',
    'buttons': [],
}

# 支持的系统变量 (用于 Web 面板说明与变量替换)
SUPPORTED_VARS = (
    'user_id', 'username', 'user_at', 'at', 'score', 'level', 'message',
    'category', 'stars', 'sign', 'fortune_text', 'fortune_block', 'title', 'date',
)

# ─── 运势语录库 (HTML 代码块格式: <等级+类别 ★★★★☆☆☆> + 短签 + 长签文) ───
# 参考 best-jrrp 思路并收集公开「今日运势」语录, 随插件打包为 今日人品_语录.json,
# 按运势等级 (level.label) 分组; 选取以「用户ID+日期」种子稳定。
_QUOTES_FILE = '今日人品_语录.json'
_MAX_STARS = 7
_quotes_cache = None


def _load_quotes():
    """加载并缓存语录库 {等级: [{category, stars, sign, text}, ...]}。

    文件缺失/损坏时返回空 dict, 由调用方降级到等级文案 (不影响主流程)。
    """
    global _quotes_cache
    if _quotes_cache is not None:
        return _quotes_cache
    data = {}
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), _QUOTES_FILE)
    try:
        with open(path, 'r', encoding='utf-8') as f:
            raw = json.load(f)
        for label, items in (raw or {}).items():
            if str(label).startswith('_') or not isinstance(items, list):
                continue
            entries = []
            for e in items:
                if not isinstance(e, dict):
                    continue
                try:
                    st = int(e.get('stars', 0))
                except (TypeError, ValueError):
                    st = 0
                entries.append({
                    'category': str(e.get('category', '')),
                    'stars': max(0, min(_MAX_STARS, st)),
                    'sign': str(e.get('sign', '')),
                    'text': str(e.get('text', '')),
                })
            if entries:
                data[str(label)] = entries
    except Exception as e:
        log.warning(f'[今日人品]加载语录库失败, 降级为等级文案: {e}')
    _quotes_cache = data
    return data


def render_stars(n):
    """渲染星级: n 个实心 ★ 补足到 7 个空心 ☆ (越界自动夹取到 0~7)。"""
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = 0
    n = max(0, min(_MAX_STARS, n))
    return '★' * n + '☆' * (_MAX_STARS - n)


def pick_quote(level_label, seed):
    """按种子稳定地为某运势等级挑选一条语录; 该等级无语录时回退到全库, 仍无则 None。"""
    quotes = _load_quotes()
    pool = quotes.get(level_label)
    if not pool:
        pool = [e for lst in quotes.values() for e in lst] or None
    if not pool:
        return None
    try:
        idx = int(seed) % len(pool)
    except (TypeError, ValueError):
        idx = 0
    return dict(pool[idx])


def build_fortune_block(level_label, category, stars, sign, text):
    """组装 HTML 代码块运势文案:

    ```html
    <等级+类别 ★★★★☆☆☆>
    短签 (一句话)

    长签文 (一段)
    ```
    """
    head = f'{level_label}+{category}' if category else str(level_label)
    return f'```html\n<{head} {render_stars(stars)}>\n{sign}\n\n{text}\n```'


# ─── 配置校验 ───
def _validate_levels(levels):
    if not isinstance(levels, list) or not levels:
        raise ValueError('运势等级必须为非空数组')
    for i, lv in enumerate(levels, 1):
        if not isinstance(lv, dict):
            raise ValueError(f'第 {i} 个运势等级格式错误')
        try:
            lo = int(lv.get('min'))
            hi = int(lv.get('max'))
        except (TypeError, ValueError):
            raise ValueError(f'第 {i} 个运势等级的分数区间必须为整数')
        if not (0 <= lo <= 100) or not (0 <= hi <= 100):
            raise ValueError(f'第 {i} 个运势等级的分数需在 0~100 之间')
        if lo > hi:
            raise ValueError(f'第 {i} 个运势等级的最小值不能大于最大值')
        if not str(lv.get('label', '')).strip():
            raise ValueError(f'第 {i} 个运势等级的名称不能为空')


def validate_config(data):
    """校验 Web 面板提交的配置, 非法时抛出带中文提示的 ValueError。"""
    if not isinstance(data, dict):
        raise ValueError('配置格式不正确')
    for k in ('title', 'template', 'image_api', 'image_fail_text'):
        if k in data and not isinstance(data[k], str):
            raise ValueError(f'{k} 必须为文本')
    if 'template' in data and not str(data['template']).strip():
        raise ValueError('消息模板不能为空')
    if 'algorithm' in data and data['algorithm'] not in ALGORITHMS:
        raise ValueError('算法须为 linear / gaussian / random')
    if 'image_mode' in data and data['image_mode'] not in IMAGE_MODES:
        raise ValueError('图片模式须为 auto / box / large')
    if 'enable_image' in data and not isinstance(data['enable_image'], bool):
        raise ValueError('启用图片必须为布尔值')
    if 'image_timeout' in data:
        try:
            t = int(data['image_timeout'])
        except (TypeError, ValueError):
            raise ValueError('图片超时必须为整数秒')
        if t < 1 or t > 30:
            raise ValueError('图片超时需在 1~30 秒之间')
    if 'image_width' in data:
        try:
            w = int(data['image_width'])
        except (TypeError, ValueError):
            raise ValueError('图片宽度必须为整数')
        if w < 0 or w > 2000:
            raise ValueError('图片宽度需在 0~2000 之间 (0 表示按原图)')
    if 'levels' in data:
        _validate_levels(data['levels'])
    if 'buttons' in data:
        if not isinstance(data['buttons'], list):
            raise ValueError('按钮配置必须为数组')
        err = btn.validate_buttons(data['buttons'])
        if err:
            raise ValueError(err)


def _normalize_config(data):
    """归一化配置类型 (数值字段转 int)。"""
    out = dict(data)
    for k in ('image_timeout', 'image_width'):
        if k in out:
            try:
                out[k] = int(out[k])
            except (TypeError, ValueError):
                out[k] = DEFAULT_CONFIG[k]
    if 'levels' in out and isinstance(out['levels'], list):
        norm = []
        for lv in out['levels']:
            if not isinstance(lv, dict):
                continue
            try:
                norm.append({
                    'min': int(lv.get('min', 0)),
                    'max': int(lv.get('max', 0)),
                    'label': str(lv.get('label', '')),
                    'message': str(lv.get('message', '')),
                })
            except (TypeError, ValueError):
                continue
        out['levels'] = norm or list(DEFAULT_LEVELS)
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
        self._path = ctx.get_data_path(_CONFIG_FILE)
        self._cfg = _normalize_config(ctx.ensure_config(DEFAULT_CONFIG, _CONFIG_FILE))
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
        cfg_data = await ctx.read_config_async(_CONFIG_FILE) or {}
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
            merged = dict(DEFAULT_CONFIG)
            merged.update(data)
            merged = _normalize_config(merged)
            await ctx.save_config_async(merged, _CONFIG_FILE)
            self._cfg = merged
            try:
                self._mtime = os.path.getmtime(self._path)
            except OSError:
                pass


store = ConfigStore()


# ─── 纯随机人品计算 ───
def _gen_seed(user_id, date_str):
    """由 用户ID+日期 生成 32 位整型种子 (与 best-jrrp 的字符串哈希一致)。

    当天稳定、跨天变化: 同一用户同一天调用结果相同, 次日自动变化。
    """
    s = f'{user_id}{date_str}'
    h = 0
    for ch in s:
        h = ((h << 5) - h) + ord(ch)
        h &= 0xFFFFFFFF  # 保持 32 位无符号
    if h >= 0x80000000:  # 模拟 JS 的 |0 有符号转换
        h -= 0x100000000
    return abs(h)


def calc_score(user_id, date_str, algorithm='linear'):
    """纯随机生成 0~100 的人品值 (无任何外部 API 依赖)。

    - linear  : 线性同余 (LCG), 基于 用户ID+日期 种子, 当天稳定。
    - gaussian: 正态分布 (Box-Muller), 同样基于种子, 当天稳定, 分数更集中于中段。
    - random  : Python random 真随机, 每次调用结果不同。
    """
    if algorithm == 'random':
        return random.randint(0, 100)
    seed = _gen_seed(user_id, date_str)
    if algorithm == 'gaussian':
        u1 = abs(math.sin(seed) * 10000 % 1) or 0.0001
        u2 = abs(math.sin(seed + 127) * 10000 % 1) or 0.0001
        z = math.sqrt(-2 * math.log(u1)) * math.cos(2 * math.pi * u2)
        return max(0, min(100, round(z * 15 + 50)))
    # linear (默认)
    return int(((1664525 * seed + 1013904223) % (2 ** 32)) / (2 ** 32) * 101)


def pick_level(score, levels):
    """根据分数命中运势等级, 返回 {label, message}; 无匹配回退到兜底等级。"""
    for lv in (levels or []):
        try:
            lo, hi = int(lv.get('min')), int(lv.get('max'))
        except (TypeError, ValueError):
            continue
        if lo <= score <= hi:
            return {'label': str(lv.get('label', '')), 'message': str(lv.get('message', ''))}
    return {'label': '未知', 'message': ''}


# ─── 系统变量替换 ───
_VAR_RE = re.compile(r'\{(\w+)\}')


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


def _build_vars(event, score, level, config, date_str):
    uid = getattr(event, 'user_id', '') or ''
    label = level.get('label', '')
    quote = pick_quote(label, _gen_seed(uid, date_str)) or {}
    category = quote.get('category', '')
    stars = quote.get('stars', 0)
    # 语录缺失时降级到等级文案, 保证 fortune_block 始终有内容
    sign = quote.get('sign', '') or level.get('message', '')
    fortune_text = quote.get('text', '') or level.get('message', '')
    return {
        'user_id': uid,
        'username': getattr(event, 'username', '') or '',
        'user_at': f'<@{uid}>' if uid else '',
        'at': f'<@{uid}>' if uid else '',
        'score': score,
        'level': label,
        'message': level.get('message', ''),
        'category': category,
        'stars': render_stars(stars),
        'sign': sign,
        'fortune_text': fortune_text,
        'fortune_block': build_fortune_block(label, category, stars, sign, fortune_text),
        'title': config.get('title', DEFAULT_CONFIG['title']),
        'date': date_str,
    }


# ─── 随机图片 (furry.ist 图片 API) ───
async def _fetch_image_url(config):
    """通过 furry.ist 图片 API (format=json) 获取一张随机图片的真实链接。

    失败 (网络异常/超时/非 200/响应缺 url) 返回 None, 由调用方降级处理。
    """
    api = (config.get('image_api') or DEFAULT_CONFIG['image_api']).strip()
    if not api:
        return None
    mode = (config.get('image_mode') or 'auto').strip()
    try:
        timeout = float(config.get('image_timeout', 5) or 5)
    except (TypeError, ValueError):
        timeout = 5.0
    sep = '&' if '?' in api else '?'
    url = f'{api}{sep}format=json'
    if mode and mode != 'auto':
        url += f'&mode={mode}'
    try:
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as sess:
            async with sess.get(url) as resp:
                if resp.status != 200:
                    log.warning(f'[今日人品]图片 API 返回状态码 {resp.status}')
                    return None
                data = await resp.json(content_type=None)
        if isinstance(data, dict) and data.get('url'):
            return str(data['url'])
    except Exception as e:
        log.warning(f'[今日人品]获取随机图片失败: {e}')
    return None


def _parse_image_size(data):
    """从图片字节头解析 (宽, 高); 失败返回 None。

    纯 Python 实现, 不依赖 Pillow, 支持 WebP/PNG/JPEG/GIF (图片 API 返回 webp)。
    """
    if not data or len(data) < 16:
        return None
    try:
        # PNG
        if data[:8] == b'\x89PNG\r\n\x1a\n' and data[12:16] == b'IHDR':
            w, h = struct.unpack('>II', data[16:24])
            return int(w), int(h)
        # GIF
        if data[:6] in (b'GIF87a', b'GIF89a'):
            w, h = struct.unpack('<HH', data[6:10])
            return int(w), int(h)
        # WebP (RIFF....WEBP)
        if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
            fmt = data[12:16]
            if fmt == b'VP8 ':  # 有损
                w = struct.unpack('<H', data[26:28])[0] & 0x3FFF
                h = struct.unpack('<H', data[28:30])[0] & 0x3FFF
                return int(w), int(h)
            if fmt == b'VP8L':  # 无损
                b0, b1, b2, b3 = data[21], data[22], data[23], data[24]
                w = ((b1 & 0x3F) << 8 | b0) + 1
                h = ((b3 & 0x0F) << 10 | b2 << 2 | (b1 & 0xC0) >> 6) + 1
                return int(w), int(h)
            if fmt == b'VP8X':  # 扩展
                w = (data[24] | data[25] << 8 | data[26] << 16) + 1
                h = (data[27] | data[28] << 8 | data[29] << 16) + 1
                return int(w), int(h)
            return None
        # JPEG
        if data[:2] == b'\xff\xd8':
            i, n = 2, len(data)
            while i + 9 < n:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                              0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h = struct.unpack('>H', data[i + 5:i + 7])[0]
                    w = struct.unpack('>H', data[i + 7:i + 9])[0]
                    return int(w), int(h)
                seg = struct.unpack('>H', data[i + 2:i + 4])[0]
                i += 2 + seg
            return None
    except Exception:
        return None
    return None


def _coerce_size(size):
    """兼容框架 get_image_size 的返回形态 (dict / tuple / list), 取出 (宽, 高)。"""
    if not size:
        return None
    if isinstance(size, dict):
        w, h = size.get('width'), size.get('height')
    elif isinstance(size, (tuple, list)) and len(size) >= 2:
        w, h = size[0], size[1]
    else:
        return None
    try:
        w, h = int(w), int(h)
    except (TypeError, ValueError):
        return None
    return (w, h) if w > 0 and h > 0 else None


async def _probe_image_size(event, url, timeout):
    """探测图片真实尺寸 (宽, 高); 失败返回 None。

    优先自行下载图片头部并纯 Python 解析 (不依赖框架是否安装 Pillow);
    再回退到框架 event.sender.get_image_size (兼容其 dict 返回形态)。
    """
    try:
        import aiohttp
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout)
        ) as sess:
            async with sess.get(url, headers={'Range': 'bytes=0-65535'}) as resp:
                if resp.status in (200, 206):
                    data = await resp.content.read()
                    size = _parse_image_size(data)
                    if size:
                        return size
    except Exception as e:
        log.warning(f'[今日人品]解析图片头部尺寸失败: {e}')
    try:
        getter = getattr(getattr(event, 'sender', None), 'get_image_size', None)
        if getter:
            raw = await asyncio.wait_for(getter(url), timeout=timeout)
            return _coerce_size(raw)
    except Exception as e:
        log.warning(f'[今日人品]框架获取图片尺寸失败: {e}')
    return None


async def _render_image_md(event, config):
    """返回 (图片 markdown 或 '', failed)。

    failed=True 表示「配置开启了图片但未能取得图片」, 主流程据此追加提示文案。
    """
    if not config.get('enable_image', True):
        return '', False
    url = await _fetch_image_url(config)
    if not url:
        return '', True
    try:
        timeout = float(config.get('image_timeout', 5) or 5)
    except (TypeError, ValueError):
        timeout = 5.0
    # 探测真实尺寸以按比例渲染 markdown 图片; 失败才用兜底正方形 (不视为失败)
    size = await _probe_image_size(event, url, timeout)
    if size:
        w, h = size
    else:
        w = h = max_w_default = int(config.get('image_width') or DEFAULT_CONFIG['image_width'])
        log.warning('[今日人品]无法探测图片真实尺寸, 使用兜底正方形尺寸')
    # 按配置上限等比缩放, 避免图片过大撑爆消息
    try:
        max_w = int(config.get('image_width') or 0)
    except (TypeError, ValueError):
        max_w = DEFAULT_CONFIG['image_width']
    if max_w > 0 and w > max_w:
        h = max(1, round(h * max_w / w))
        w = max_w
    return f'![今日运势 #{w}px #{h}px]({url})', False


# ─── 按钮 / 回调 ───
def _buttons(config):
    """清洗配置按钮并剥离插件级字段, 返回供框架下发的纯按钮 (与其它插件统一)。"""
    return btn.buttons_for_send(btn.sanitize_buttons(config.get('buttons') or []))


def _jrrp_callback_provider(event, data):
    """共享回调注册表的提供者: 今日人品配置按钮 (type=1) 点击后的自动回复。

    回调由「关键词回复」插件中唯一的 INTERACTION_CREATE handler 统一应答后调用,
    这里仅负责根据 callback_reply 返回已渲染文本。
    """
    config = store.get()
    tpl = btn.find_callback_reply(btn.sanitize_buttons(config.get('buttons') or []), data)
    if tpl:
        date_str = datetime.now().strftime('%Y-%m-%d')
        score = calc_score(getattr(event, 'user_id', ''), date_str, config.get('algorithm', 'linear'))
        level = pick_level(score, config.get('levels') or DEFAULT_LEVELS)
        return render_vars(tpl, _build_vars(event, score, level, config, date_str))
    return None


# ─── 主 handler ───
@handler(r'^(今日人品|jrrp|今日运势)$', name='今日人品', desc='纯随机生成每日运势 (附随机图片)')
async def jrrp(event, match):
    try:
        await store.maybe_reload()
        config = store.get()
        date_str = datetime.now().strftime('%Y-%m-%d')
        score = calc_score(event.user_id, date_str, config.get('algorithm', 'linear'))
        level = pick_level(score, config.get('levels') or DEFAULT_LEVELS)
        variables = _build_vars(event, score, level, config, date_str)

        body = render_vars(config.get('template') or DEFAULT_CONFIG['template'], variables)
        image_md, failed = await _render_image_md(event, config)
        if failed:
            fail_text = render_vars(config.get('image_fail_text') or '', variables)
            if fail_text:
                body = f'{body}\n\n{fail_text}'
        content = f'{body}\n\n{image_md}' if image_md else body

        await event.reply(content, msg_type=2, buttons=_buttons(config))
    except Exception as e:
        log.error(f'[今日人品]处理失败: {e}')
        try:
            report_error(PLUGIN, '今日人品', e)
        except Exception:
            pass
        try:
            await event.reply('今日人品暂时不可用，请稍后再试~', msg_type=0)
        except Exception:
            pass


# ─── 生命周期 ───
@on_load
async def init():
    await store.init()
    # 注册共享回调提供者 (热重载重复调用安全); 回调由关键词回复插件统一应答
    btn.register_callback_provider('今日人品', _jrrp_callback_provider)

    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'jrrp_panel.html')
    register_page(
        key=_PAGE_KEY,
        label='今日人品',
        source='plugin',
        source_name='今日人品',
        html_file=html_path,
        icon=_ICON,
    )
    log.info('今日人品插件已加载')


@on_unload
def cleanup():
    btn.unregister_callback_provider('今日人品')
    unregister_page(_PAGE_KEY)
    log.info('今日人品插件已卸载')


# ─── Web API ───
@register_route('GET', f'{_API}/config', auth=False)
async def api_get_config(request):
    await store.maybe_reload()
    from aiohttp import web
    return web.json_response({
        'ok': True,
        'data': store.get(),
        'vars': list(SUPPORTED_VARS),
        'algorithms': list(ALGORITHMS),
        'image_modes': list(IMAGE_MODES),
        'styles': btn.style_choices(),
    })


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
        log.error(f'[今日人品]保存配置失败: {e}')
        return web.json_response({'ok': False, 'message': '保存失败，请稍后再试'})


@register_route('GET', f'{_API}/preview', auth=False)
async def api_preview(request):
    """面板预览: 用一个示例 user_id 计算一条样例运势 (含随机图片链接)。"""
    from aiohttp import web
    await store.maybe_reload()
    config = store.get()
    date_str = datetime.now().strftime('%Y-%m-%d')
    sample_uid = request.query.get('uid') or 'preview_user'
    score = calc_score(sample_uid, date_str, config.get('algorithm', 'linear'))
    level = pick_level(score, config.get('levels') or DEFAULT_LEVELS)
    sample_ev = SimpleNamespace(user_id=sample_uid, username='示例用户')
    variables = _build_vars(sample_ev, score, level, config, date_str)
    text = render_vars(config.get('template') or DEFAULT_CONFIG['template'], variables)
    image_url = await _fetch_image_url(config) if config.get('enable_image', True) else None
    return web.json_response({
        'ok': True, 'score': score, 'level': level.get('label', ''),
        'text': text, 'image_url': image_url,
        'image_failed': bool(config.get('enable_image', True) and not image_url),
    })
