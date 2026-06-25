# 关键词自动回复插件 — 使用说明

> ElainaBot v2 扩展页面插件。通过 Web 面板可视化管理关键词规则，支持完全/模糊/正则匹配、优先级、Markdown、变量替换。
> 本次更新新增两项能力：**群聊定向** 与 **自定义按钮发送**，均向后兼容，旧规则无需改动即可继续工作。

## 目录结构

```
关键词回复/
├── 关键词回复.py          # 插件主体 (handler + RuleStore + Web API)
├── panel.html             # 扩展页面 UI (规则管理 / 测试 / 按钮编辑器)
├── test_关键词回复.py     # 单元/集成测试 (32 用例)
└── data/关键词回复.yaml   # 配置与规则持久化 (首次加载自动生成)
```

## 快速开始

1. 将本目录放入框架 `plugins/` 下，框架会自动加载（大型/简单插件均支持热重载）。
2. 打开 Web 面板，左侧「扩展页面 → 关键词自动回复」。
3. 新建规则，填写关键词、匹配模式、回复内容，按需配置**群聊定向**与**自定义按钮**，保存即生效（无需重启）。

---

## 一、群聊定向 (group_ids)

为每条规则新增 `group_ids` 配置项，用于限定规则**只在指定群聊**生效。

| 配置 | 行为 |
|---|---|
| `group_ids` 留空 `[]` | 规则在**所有群聊**生效（默认，与旧版行为一致） |
| `group_ids` 填写具体群ID | 规则**仅在这些群聊**触发；其他群聊与私聊均不触发 |

- 群ID 为 QQ 群的 **OpenID**（事件中的 `{group_id}`），非群号。
- 面板「群聊定向」文本框支持每行一个，也可用 `逗号 / 空格 / 顿号 / 分号 / 换行` 分隔，自动去重。
- 与 `scope` 协同：`scope` 控制场景（all/group/direct），`group_ids` 在群聊场景内进一步收窄到指定群。
- 匹配逻辑（`_group_allowed`）：`group_ids` 非空时，仅当事件为群聊且 `group_id` 命中列表才放行（私聊一律不触发）。

**示例**：仅在两个群生效的公告规则

```yaml
- name: 群公告
  keyword: 公告
  match_mode: fuzzy
  reply: 本群公告...
  scope: group
  group_ids:
    - "ABCDEF0123456789"
    - "9876543210FEDCBA"
```

---

## 二、自定义按钮 (buttons)

为每条规则挂载框架**原生按钮**，随回复内容一起发送。按钮为二维数组（行 × 列），最多 **5 行 × 5 列**。

### 按钮类型

| type | 含义 | 必填字段 | 说明 |
|---|---|---|---|
| `0` | 跳转链接 | `link` | 点击打开链接，`link` 需为 `http(s)://` URL |
| `1` | 回调按钮 | `data` | 点击触发框架交互回调 (`INTERACTION_CREATE`)，插件自动应答 |
| `2` | 填充输入 | `data` | 点击把 `data` 填入用户输入框 |

### 按钮属性（透传框架原生字段）

`text`（按钮文字，必填）、`type`、`data` / `link`、`style`（0灰框灰字 1蓝框蓝字 2黑框黑字 3黑框红字 4蓝底白字）、
`show`、`reply`、`enter`、`limit`、`tips`、`permission`、`role`、`list`、`admin`。
未识别字段会被丢弃，确保下发 payload 干净。

### 回调按钮自动响应 (callback_reply)

`callback_reply` 是**插件级扩展字段**（不会进入下发 payload）。为 `type=1` 回调按钮填写后，
用户点击该按钮时，插件在按框架约定 `set_callback_code(0)` 应答的同时，自动回复 `callback_reply` 文本。

回调流程：

```
用户点击 type=1 按钮
   → 平台下发 INTERACTION_CREATE (event.content = 按钮 data)
   → autoreply_callback handler 命中
   → event.set_callback_code(0)  # 框架约定应答
   → 若该 data 配了 callback_reply → 自动回复该文本 (支持变量替换)
```

**示例**：菜单规则带链接 + 回调按钮

```yaml
- name: 菜单
  keyword: 菜单
  match_mode: exact
  reply: 请选择：
  buttons:
    - - text: 官网
        link: https://example.com
      - text: 帮助
        type: 1
        data: cb_help
        callback_reply: 这是帮助内容...
```

---

## 三、变量替换

回复内容与 `callback_reply` 支持变量替换：

- 标准变量：`{username}`、`{user_id}`、`{group_id}`、`{content}` 等
- 正则分组：`match_mode: regex` 时 `{match_0}`~`{match_9}` 对应捕获组

---

## 四、数据校验与兼容性

- **新字段全部可选**：`group_ids` 默认 `[]`，`buttons` 默认 `[]`。旧规则（无这两个字段）加载后自动补默认值，行为不变。
- **保存校验**（面板提交 / API `POST /rule`）：
  - 链接按钮缺 URL、回调/输入按钮缺 `data`、空按钮文字、超出 5×5、非法 `type`/`style` 等均返回**明确的中文错误**（含行列定位）。
  - 群ID 自动归一化（去重、去空、转字符串）。
- **实时生效**：配置写入 `data/关键词回复.yaml` 后基于 mtime 热重载，保存即生效。

---

## 五、Web API

所有路由前缀 `/api/ext/keyword_reply`，复用框架登录鉴权（`Authorization: Bearer <session_token>` 或 `?token=`）。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/state` | 获取全局配置 + 全部规则 |
| POST | `/rule` | 新增/更新规则（含 `group_ids` / `buttons` 校验） |
| POST | `/delete` | 删除规则 |
| POST | `/toggle` | 启用/禁用规则 |
| POST | `/reorder` | 调整规则优先级顺序 |
| POST | `/config` | 更新全局配置 |
| POST | `/test` | 测试匹配，body 支持 `{content, is_group, group_id}`，返回命中规则、渲染后回复与按钮 |

---

## 六、测试

```bash
cd 关键词回复
pip install pyyaml aiohttp pytest
python -m pytest test_关键词回复.py -v
```

覆盖：群ID 归一化与定向匹配、按钮各类型校验/清洗、`callback_reply` 查找、回复随按钮发送、
Web API 校验（含非法按钮拒绝）、向后兼容（无新字段的旧规则正常匹配）、持久化往返。共 **32 个用例**。
