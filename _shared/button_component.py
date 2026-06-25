# -*- coding: utf-8 -*-
"""共享原生按钮组件 — 供「关键词回复」「今日老婆」等插件统一使用。

设计目标 (用户需求: 两者按钮实现逻辑统一、样式一致且功能正常):
- 统一的按钮数据清洗 / 校验 (sanitize_button / sanitize_buttons / validate_buttons)
- 统一的样式描述 (STYLE_LABELS): 用「蓝框蓝字」等可读文案替代「样式0/样式1」
- 统一的回调按钮 (type=1) 收发逻辑: 通过 callback_reply 字段配置点击后自动回复,
  并提供一个跨插件共享的回调提供者注册表, 使所有插件的回调按钮都能由
  「关键词回复」里那个唯一的 INTERACTION_CREATE handler 统一应答 + 回复。

本模块为纯 Python (不依赖框架 core.*), 可被插件以固定 sys.modules 名加载,
从而保证多个插件拿到的是同一个模块实例 (回调注册表得以共享)。
"""

import re

# ─── 按钮规格 (与框架 build_keyboard 一致) ───
BTN_TYPES = (0, 1, 2)            # 0=跳转链接 1=回调 2=填充输入
BTN_STYLES = (0, 1, 2, 3, 4)
BTN_MAX_ROWS = 5
BTN_MAX_COLS = 5

# 按钮样式的可读描述 (替代「样式0/样式1」这类无意义标签)
STYLE_LABELS = {
    0: '灰框灰字',
    1: '蓝框蓝字',
    2: '黑框黑字',
    3: '黑框红字',
    4: '蓝底白字',
}


def style_label(style):
    """返回样式的可读描述, 如 1 -> '蓝框蓝字'; 未知样式回退到编号。"""
    try:
        s = int(style)
    except (TypeError, ValueError):
        return str(style)
    return STYLE_LABELS.get(s, f'样式{s}')


def style_choices():
    """返回 [(value, '蓝框蓝字'), ...] 供面板下拉渲染。"""
    return [(s, STYLE_LABELS[s]) for s in BTN_STYLES]


_GID_SPLIT = re.compile(r'[,，、;；\s]+')


def sanitize_group_ids(value):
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


def sanitize_button(b):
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
    if btype not in BTN_TYPES:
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
    if style in BTN_STYLES:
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


def sanitize_buttons(value):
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
            sb = sanitize_button(b)
            if sb is not None:
                btns.append(sb)
            if len(btns) >= BTN_MAX_COLS:
                break
        if btns:
            rows.append(btns)
        if len(rows) >= BTN_MAX_ROWS:
            break
    return rows


def buttons_for_send(buttons):
    """剥离插件级字段 (callback_reply), 返回纯框架按钮供下发。"""
    if not buttons:
        return None
    out = []
    for row in buttons:
        new_row = [{k: v for k, v in b.items() if k != 'callback_reply'} for b in row]
        if new_row:
            out.append(new_row)
    return out or None


def validate_buttons(raw):
    """校验面板提交的原始 buttons, 返回错误提示字符串; 合法返回 None。"""
    if raw in (None, '', []):
        return None
    if not isinstance(raw, list):
        return '按钮配置格式应为二维数组(行/列)'
    rows = raw
    if rows and isinstance(rows[0], dict):
        rows = [rows]
    if len(rows) > BTN_MAX_ROWS:
        return f'按钮最多 {BTN_MAX_ROWS} 行'
    for ri, row in enumerate(rows, 1):
        if not isinstance(row, list):
            return f'第 {ri} 行按钮格式错误'
        if len(row) > BTN_MAX_COLS:
            return f'第 {ri} 行按钮超过 {BTN_MAX_COLS} 个'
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
                if bt not in BTN_TYPES:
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
                if st not in BTN_STYLES:
                    return f'第 {ri} 行第 {ci} 个按钮: 样式须为 0-4'
            if b.get('limit') not in (None, ''):
                try:
                    if int(b['limit']) < 0:
                        return f'第 {ri} 行第 {ci} 个按钮: 点击上限不能为负'
                except (TypeError, ValueError):
                    return f'第 {ri} 行第 {ci} 个按钮: 点击上限须为整数'
    return None


def find_callback_reply(buttons, data):
    """在给定二维按钮数组中查找匹配 data 的回调按钮 (type=1), 返回其 callback_reply。"""
    if not data or not buttons:
        return None
    sdata = str(data)
    for row in buttons:
        for b in row:
            if not isinstance(b, dict):
                continue
            if b.get('type') == 1 and str(b.get('data', '')) == sdata:
                cr = b.get('callback_reply')
                if cr:
                    return cr
    return None


# ─── 跨插件共享的回调提供者注册表 ───
# 各插件在 on_load 时注册一个 provider(event, data) -> 已渲染的回复文本 (或 None);
# 「关键词回复」里那个唯一的 INTERACTION_CREATE handler 在应答交互后, 依次询问
# 所有 provider, 命中即回复。这样「今日老婆」等插件的回调按钮无需各自再注册
# INTERACTION_CREATE handler, 回调逻辑完全统一。
_CALLBACK_PROVIDERS = {}


def register_callback_provider(key, fn):
    """注册/覆盖一个回调回复提供者 (按 key 幂等, 便于插件热重载重复调用)。"""
    _CALLBACK_PROVIDERS[key] = fn


def unregister_callback_provider(key):
    _CALLBACK_PROVIDERS.pop(key, None)


def resolve_callback_reply(event, data):
    """遍历所有 provider, 返回第一个非空的已渲染回复文本; 无则 None。

    任何 provider 抛错都被吞掉, 不影响其它 provider 与交互应答。
    """
    if not data:
        return None
    for fn in list(_CALLBACK_PROVIDERS.values()):
        try:
            text = fn(event, data)
        except Exception:
            text = None
        if text:
            return text
    return None
