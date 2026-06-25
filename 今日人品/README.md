# 今日人品 (jrrp)

纯随机生成每日运势插件，参考 [koishi-plugin-best-jrrp](https://github.com/Koishi-Plugin/best-jrrp) 的实现思路。运势值由**纯随机函数**计算（不依赖任何外部 API），输出为带样式的 Markdown 图文块，运势文本下方随机展示一张图片，并支持自定义按钮与 Web 管理面板。

## 功能

- **纯随机运势计算**：0~100 人品值，无外部 API 依赖
  - `linear`（默认，线性同余 LCG）：以「用户ID + 日期」为种子，**当天稳定、跨天变化**
  - `gaussian`（正态分布 Box-Muller）：同样按种子稳定，分数更集中于中段
  - `random`（Python `random`）：每次调用都随机
- **运势等级**：人品值命中区间映射到运势名称与文案（大吉 / 中吉 / 凶 …），区间与文案可在面板自定义
- **随机图片**：运势文本下方展示一张随机图片，取自 [furry.ist 随机图片 API](https://api.furry.ist/apiIntro/image-api/)（`?format=json` 获取真实链接），支持方向（auto/box/large）、超时、最大宽度
- **图片错误处理**：网络异常 / 超时 / 非 200 / 响应缺 `url` 时自动降级为纯文本 + 可配置失败提示，不影响运势展示
- **自定义按钮**：与「关键词回复」「今日老婆」共用同一套[共享按钮组件](../_shared/button_component.py)（样式 / 校验 / 回调统一）。回调按钮（type=1）由「关键词回复」插件的统一 `INTERACTION_CREATE` 处理器应答，支持 `callback_reply` 自动回复
- **Web 管理面板**：浏览器配置标题 / 模板 / 算法 / 运势等级 / 图片设置 / 按钮，含实时消息预览
- **配置热重载**：保存即生效（mtime 轮询），无需重启；持久化到 `data/今日人品.yaml`

## 指令

| 指令 | 说明 |
|------|------|
| `今日人品` / `jrrp` / `今日运势` | 生成今日运势（图文 + 按钮） |

## 系统变量

可用于标题 / 消息模板 / 失败提示 / 按钮 `callback_reply`：

| 变量 | 含义 |
|------|------|
| `{at}` / `{user_at}` | @调用者 |
| `{user_id}` | 调用者 openid |
| `{username}` | 调用者昵称 |
| `{score}` | 人品值 (0~100) |
| `{level}` | 运势名称 |
| `{message}` | 运势文案 |
| `{title}` | 标题 |
| `{date}` | 日期 (YYYY-MM-DD) |

未知占位符原样保留，替换失败不报错。

## Web API

| 方法 | 路径 | 鉴权 | 说明 |
|------|------|------|------|
| GET | `/api/ext/jrrp/config` | 否 | 读取配置 + 变量/算法/样式选项 |
| POST | `/api/ext/jrrp/config` | 是 | 保存配置（含合法性校验） |
| GET | `/api/ext/jrrp/preview` | 否 | 用示例用户预览一条运势 |

## 配置项 (`data/今日人品.yaml`)

| 字段 | 默认 | 说明 |
|------|------|------|
| `title` | 今日人品 | 标题 |
| `template` | （见默认） | 消息模板，支持系统变量与 Markdown |
| `algorithm` | linear | linear / gaussian / random |
| `levels` | 7 档 | 运势等级 `[{min,max,label,message}]` |
| `enable_image` | true | 是否附带随机图片 |
| `image_api` | https://api.furry.ist/furry-img/ | 随机图片接口 |
| `image_mode` | auto | auto / box / large |
| `image_timeout` | 5 | 图片请求超时（秒，1~30） |
| `image_width` | 360 | 图片最大宽度 px（0=原图） |
| `image_fail_text` | （见默认） | 图片失败提示文案 |
| `buttons` | [] | 自定义按钮（二维数组） |

## 测试

```bash
pytest test_今日人品.py -v
```

覆盖：随机算法确定性/范围/跨天变化、等级映射、变量替换、配置校验、热重载、图片错误处理、handler 图文/降级/按钮、回调提供者、Web API。共 54 个用例。

> 注意：`test_今日人品.py` 仅放仓库，**不要**部署到框架 `plugins/今日人品/` 目录 —— 框架会把插件目录下所有非 `_` 开头的 `.py` 当插件加载，测试文件含 `pytest` 导入会报错。
