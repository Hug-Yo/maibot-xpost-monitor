# X 发帖监控（github.Hug-Yo.xpost-monitor）

GitHub 仓库：<https://github.com/Hug-Yo/maibot-xpost-monitor>

定时监控指定 X（Twitter）用户的最新原创帖，发现新帖后优先推送截图卡片到配置的群聊。

- 截图包含帖子本身和最多 5 条帖子下的回复；
- 截图连续失败 3 次后回退为文本推送；
- 普通帖子只推送一次；提及 `@grok` 的帖子会继续跟踪 Grok 回复，2 小时内出现
  Grok 回复时再次推送，超时没有回复则丢弃跟踪；
- 提供多种截图风格预设；
- 连续多次代理/网络失败后，向告警群发送一次存活告警；
- 使用 MaiBot planner 模型任务对帖子和回复进行 AI 锐评；
- 管理员可引用推送图片并回复 `/修正 <指示>`，重新生成 AI 锐评并撤回旧图；
- 只读监控，不参与发帖、点赞、转发；
- 不需要 X 账号 Cookie；
- 支持白名单 / 黑名单，默认白名单模式，白名单为空时不向任何群推送；
- 首次运行默认只记录帖子基线，不把历史帖子刷进群里。

## 推送方式

1. 默认 `monitor.render_card = true`：通过 MaiBot 主程序的 `ctx.render.html2png`
   把帖子与回复渲染成一张 PNG 卡片并发送；
2. 卡片中包含帖子正文、作者、时间、互动数据、原帖链接、可选的帖子图片，
   以及最多 `monitor.max_replies`（上限 5）条回复；
3. 渲染异常或返回空图片时最多尝试 3 次；3 次都失败后回退为文本消息
   （正文 + 互动数据 + 原帖链接；`@grok` 帖子还会附带已找到的 Grok 回复）；
4. 关闭 `monitor.render_card` 后始终使用文本推送。

插件不自行启动浏览器，截图完全复用主程序的浏览器渲染能力。主程序渲染服务会复用
缓存的浏览器实例、在每次渲染后关闭页面上下文，并按配置定期重建浏览器，因此不会
因为插件反复渲染而遗留浏览器进程。

## 推送文案区分

- 任意新帖首次推送：截图顶部显示 `{user_name}更新了新帖子`（文本推送也以该行开头）。
- `@grok` 帖子在首次检测时还没有 Grok 回复：进入等待队列；后续由 Grok 回复触发二次推送时，截图顶部显示 `grok回复了{user_name}的帖子`。
- `@grok` 帖子在首次检测时已经有 Grok 回复：仍按新帖推送，显示 `{user_name}更新了新帖子`，并且不进入等待队列。
- 这里的 `{user_name}` 使用被监控账号的 `screen_name`。

## @grok 帖子跟踪

- **普通帖子**：推送一次后记录在基线里，不会再次推送。
- **提及 `@grok` 的帖子**：
  - 首次推送时如果截图/文本中已经包含 Grok 的回复，视为已通知，不再重复推送；
  - 首次推送时还没有 Grok 回复，则加入等待队列，每轮轮询检查帖子回复；
  - 2 小时内出现新的 Grok 回复时，重新读取帖子并再次推送；
  - 超过 2 小时仍未出现 Grok 回复，丢弃等待项；
  - 等待队列保存在 `data/plugins/github.Hug-Yo.xpost-monitor/state.json` 的 `grok_pending`
    字段中，插件重载后继续跟踪。
- 判断依据：帖子的 `mentions` 中包含 `grok`，或正文包含 `@grok`。
- 回复判断依据：回复作者的用户名为 `grok`。截图中的回复会优先展示 Grok 的回复，
  再用其他回复补足到最多 5 条。

## 数据来源

插件使用 X 网页端自身的匿名访客接口：

1. `POST https://api.x.com/1.1/guest/activate.json` 获取 guest token；
2. `GET https://api.x.com/graphql/<queryId>/UserOriginalsTimeline` 读取用户最新原创帖；
3. `GET https://api.x.com/graphql/<queryId>/TweetDetail` 读取主帖详情和回复。

新版 x-web 的 `queryId` 会随 X 前端部署轮换。请求遇到 `Query not found` 时：

- `UserOriginalsTimeline` 会从 `x.com/<用户名>` 页面引用的 JS 文件中重新提取；
- `TweetDetail` 会从 `x.com/<用户名>/status/<帖子ID>` 页面引用的 JS 文件中重新提取。

提取结果缓存到 `data/plugins/github.Hug-Yo.xpost-monitor/x_query_ids.json`。

### 未登录访问范围

经实测，2026-12 的 X 未登录状态可以读取指定用户的**最新 5 条原创帖**
（不含回复），并能通过 `TweetDetail` 读取帖子下的部分回复，无需 Cookie。

- 时间线接口不返回更多历史帖子。若两次轮询之间用户连续发帖超过 5 条，
  超出部分可能无法看到；可以把轮询间隔调短，或后续增加可选 Cookie 支持。
- `TweetDetail` 在未登录状态下返回的回复可能不是全部回复；插件会按 X 返回顺序
  读取并使用，截图最多展示 5 条。
- 读取回复失败时，截图仍会渲染帖子本身，并在回复区域显示“回复加载失败”。

## 目录结构

```
maibot-xpost-monitor/
  _manifest.json      插件清单（manifest v2）
  plugin.py           配置、轮询、截图卡片、Grok 跟踪、渲染重试、名单、推送、命令
  xclient.py          X 访客令牌、时间线/帖子详情/回复、queryId 自动发现、媒体下载
  assets/fonts/       内置思源黑体可变字体（Source Han Sans SC WOFF2，免 Linux 装字体）
  __init__.py         插件入口导出
  config.example.toml 示例配置；复制为 config.toml 后按需修改
  requirements.txt    额外 Python 依赖
  README.md
  LICENSE
```

## 安装

1. 将本仓库放到 MaiBot 的 `plugins/` 下（目录名建议与插件 ID 对应）。
2. 确认已安装依赖：`httpx>=0.27.0`（MaiBot 运行环境通常已经自带）。
3. 确认主程序的浏览器渲染能力可用（`render` 相关配置未禁用）。
4. 重新加载插件或重启 MaiBot。插件 ID 为 `github.Hug-Yo.xpost-monitor`。

插件不会修改 MaiBot 主程序，也不依赖 `src.*` 内部模块。

## 配置

将 `config.example.toml` 复制为 `config.toml` 后按需修改；`config.toml` 不应提交到 Git。插件默认值如下：

```toml
[plugin]
enabled = true
config_version = "1.6.0"
admin_users = []

[monitor]
screen_name = "example"
poll_interval_seconds = 600
proxy_url = ""
request_timeout = 20.0
initial_push = false
test_push_on_load = false
test_post_id = ""
render_card = true
max_replies = 5
card_style = "light"
include_media = true
max_media = 2
max_text_chars = 1000
proxy_alert_enabled = true
proxy_alert_threshold = 3
proxy_alert_group = ""
ai_review_enabled = true
ai_review_model_name = ""
ai_review_reason_max_chars = 120
ai_review_timeout_seconds = 60

[push]
mode = "whitelist"
whitelist = []
blacklist = []
platform = "qq"
```

| 配置项 | 说明 |
| --- | --- |
| `monitor.screen_name` | 要监控的 X 用户名，不需要 `@`；默认 `example` 仅为占位符 |
| `monitor.poll_interval_seconds` | 轮询间隔（秒），最小 60，默认 600（10 分钟） |
| `monitor.proxy_url` | 访问 X 使用的 HTTP 代理；留空表示直连 |
| `monitor.request_timeout` | 单次请求超时（秒） |
| `monitor.initial_push` | 首次运行 / 切换监控用户时是否立即推送当前最新帖 |
| `monitor.test_push_on_load` | 插件加载后立即推送一次测试帖，仅用于调试 |
| `monitor.test_post_id` | 调试用：测试推送改用指定帖子 ID；留空使用最新帖 |
| `monitor.render_card` | 优先发送截图；关闭后始终文本推送 |
| `monitor.max_replies` | 截图最多包含的回复数，范围 0～5 |
| `monitor.card_style` | 截图风格：`light` / `dark` / `dim` / `paper` / `sakura` / `ocean` |
| `monitor.include_media` | 截图中是否包含帖子图片 |
| `monitor.max_media` | 截图中最多包含几张帖子图片 |
| `monitor.max_text_chars` | 截图/文本中正文最大字符数 |
| `monitor.proxy_alert_enabled` | 是否启用连续代理/网络失败存活告警 |
| `monitor.proxy_alert_threshold` | 连续多少次代理/网络错误后发送告警，0 表示禁用，默认 3 |
| `monitor.proxy_alert_group` | 存活告警推送的群号，默认为空（不发送告警） |
| `monitor.ai_review_enabled` | 是否在推送时生成 AI 锐评 |
| `monitor.ai_review_model_name` | AI 锐评模型；留空使用 planner 任务选择策略；建议填写 planner 中的火山模型名以固定模型 |
| `monitor.ai_review_reason_max_chars` | 锐评理由最大字数，默认 120 |
| `monitor.ai_review_timeout_seconds` | 等待 AI 锐评的超时时间（秒），默认 60 |
| `plugin.admin_users` | 可使用 `/修正` 命令的管理员列表，默认为空，需手动配置，支持 QQ 号或 `platform:id` |
| `push.mode` | `whitelist` 或 `blacklist` |
| `push.whitelist` | 白名单群号列表（`whitelist` 模式生效） |
| `push.blacklist` | 黑名单群号列表（`blacklist` 模式生效） |
| `push.platform` | 群聊平台，默认 `qq` |

### 截图风格

`monitor.card_style` 提供以下配色预设：

| 风格 | 说明 |
| --- | --- |
| `light` | X 官方默认浅色模式（纯白底、X 蓝高亮） |
| `dark` | X 官方 Lights Out 纯黑模式（纯黑底、深灰分割线、X 蓝高亮） |
| `dim` | X 官方 Dim 暗蓝模式（`#15202b` 暗蓝底、浅灰文字、X 蓝高亮） |
| `paper` | 米色纸张质感、棕色强调色、衬线字体 |
| `sakura` | 淡粉底、粉色强调色 |
| `ocean` | 淡蓝底、海蓝强调色 |

### 名单规则

- **白名单模式（默认）**：只推送给 `push.whitelist` 里的群。白名单为空时，
  即使检测到新帖也不会推送。
- **黑名单模式**：通过 `chat.get_group_streams` 读取该平台的所有群聊，
  除 `push.blacklist` 里的群外全部推送。使用前请确认不会在大量群聊中刷屏。

`/xpost test` 也会检查当前群是否通过名单规则，名单为空时同样拒绝发送。

## AI 锐评

- 推送时调用 MaiBot 的 `planner` 模型任务生成锐评；
- 建议在 `monitor.ai_review_model_name` 填写 planner 任务中配置的模型名（例如火山模型）以固定模型；留空时使用 planner 任务自身的模型选择策略；
- 提示词结构包含：
  - 用户昵称（`名称 (@screen_name)`）；
  - X 简介（`profile_bio`）；
  - 最近 5 条帖子内容（仅作为风格与历史上下文）；
  - 本次待锐评的最新帖子；
  - 该帖子下方的回复；
- 被锐评的主体明确限定为本次推送的帖子，近 5 条帖子和回复只作上下文；
- 评价等级从低到高为：`拉完了`、`NPC`、`人上人`、`顶级`、`夯`，
  帖子内容和回复越逆天、越抽象、越有节目效果，等级越高；
- 等级标签使用对应底色：`拉完了` 蓝紫、`NPC` 绿色、`人上人` 黄色、`顶级` 橙色、`夯` 红色；
- 模型需返回四维评分 JSON：`{"scores":{"absurdity":...,"chemistry":...,"persona":...,"punch":...},"level":"...","tags":[...],"reason":"..."}`（同时兼容旧版 `{"level":"...","reason":"..."}` 输出）；
- 插件会在本地按四维加权（抽象整活 35%、评论效果 25%、人设张力 20%、爆点含金 20%）计算 0～100 综合分并自动校准等级（`0~24 拉完了`、`25~49 NPC`、`50~71 人上人`、`72~87 顶级`、`88~100 夯`），防止模型评分漂移扎堆；管理员 `/修正` 指示会优先被遵循；
- 理由超过 `ai_review_reason_max_chars` 会被截断；若首次解析失败会自动纠偏重试一次；
- 截图卡片中以 X Community Notes / Grok 洞察风格展示“AI 锐评”区域（含等级、综合分、短标签、四维进度条和理由，位于回复区之后、页脚之前）；文本回退也会带上等级、分数、标签和理由；
- 如果 planner 调用失败或输出无法解析，本次推送仍会继续，图片显示
  “AI 锐评暂不可用”。

## 管理员引用修正

- 管理员（在 `plugin.admin_users` 中配置）可以引用插件刚推送的图片，回复：

  ```
  /修正 这个帖子的意思是……
  ```

  插件会根据这条指示重新理解原帖子，重新生成 AI 锐评和图片；
- 支持别名 `/重新锐评`、`/xfix`；
- 修正时插件会：
  1. 根据被引用消息 ID 找到原推送记录；
  2. 重新读取原帖子和最新回复；
  3. 把管理员指示加入 AI 锐评提示词并优先遵循；
  4. 发送修正后的新图片；
  5. 调用适配器 `delete_msg` API 撤回旧图片；
- 只允许在原推送的同一个群聊/聊天流中引用修正；
- 只能修正本插件推送的图片消息，不支持文本回退或其他来源图片；
- 图片消息 ID 映射保存 7 天，最多保留 200 条；过期后无法再引用修正；
- 如果旧图片撤回失败，会保留旧图片并发送一条提示文本；新图片仍会正常发送；
- 新图片会生成新的消息 ID 映射，可以继续引用修正；
- 修正不会改变帖子基线、Grok 等待队列或其他推送记录。

## 代理/网络异常存活告警

- 当连续 `monitor.proxy_alert_threshold` 次轮询因代理/网络问题失败时，向
  `monitor.proxy_alert_group`（需在配置中填写群号）发送一次文本告警，用来确认插件仍在运行；
- 告警群不受推送白名单/黑名单限制；
- 同一轮故障只发送一次，后续失败不会反复推送；成功轮询一次后计数和“已发送”标记重置；
- `httpx` 网络错误以及 HTTP 502/503/504 会按代理/网络类错误处理；
- 告警内容包含连续失败次数、监控用户、代理地址、最近错误和时间；
- 可通过 `proxy_alert_enabled = false` 或把阈值设为 0 关闭。

## 命令

- `/xpost` 或 `/xpost 状态`：查看当前用户名、轮询间隔、截图模式、风格、名单、
  等待 Grok 回复的帖子数和最近检查结果。
- `/xpost test` 或 `/xpost 测试`：在当前群推送一次测试帖（仅当前群满足名单规则时可用）。
  如果配置了 `test_post_id`，测试帖就是该 ID 对应的帖子；否则为最新帖。
- `/修正 这个帖子的意思是……`：管理员引用插件推送的图片后回复该命令，按指示重新评价并重新推送。
  也支持 `/重新锐评`、`/xfix`。

## 测试推送

方法一（推荐，不影响基线）：

1. 临时把 `monitor.test_push_on_load` 设为 `true`；
2. 如需测试带回复的帖子，把 `monitor.test_post_id` 填成目标帖子 ID；
3. 保存配置或重新加载插件，确认目标群收到图片；
4. 确认后把 `test_push_on_load` 改回 `false`、`test_post_id` 清空。

方法二：在允许推送的群里发送 `/xpost test`。

方法三：把 `monitor.initial_push` 设为 `true`，删除
`data/plugins/github.Hug-Yo.xpost-monitor/state.json` 后重新加载插件，插件会在首次运行
时推送最新一条帖子。

## 已知限制与故障排查

- X 匿名时间线接口只能返回最新 5 条原创帖，不含回复、引用转发的时间线；
- 回复来自 `TweetDetail` 的未登录会话时间线，可能只包含 X 返回的一部分回复；
- 截图渲染依赖主程序浏览器能力；不可用或连续失败 3 次时会回退文本；
- 代理不可用时，插件会记录错误并按指数退避重试，不会退出；
- X 返回 429 时会退避，避免频繁请求；
- `queryId` 失效时会自动从 x.com 前端 JS 重新提取；若页面结构变化导致提取失败，
  日志里会出现明确错误；
- 帖子图片只在截图中使用，默认最多 2 张；文本回退不附带图片；
- 状态（包括 Grok 等待队列）保存在 `data/plugins/github.Hug-Yo.xpost-monitor/state.json`，
  删除后插件会重新建立基线。

## 浏览器资源

插件不直接调用 Playwright，不创建自己的浏览器实例。截图统一走主程序的
`ctx.render.html2png` 能力，由主程序渲染服务负责：

- 复用同一个缓存浏览器；
- 每次渲染结束后关闭 page/context；
- 按主程序配置定期重建浏览器。

## 参考

- MaiBot 插件开发指南：<https://github.com/Mai-with-u/maibot-plugin-sdk/blob/main/docs/guide.md>
- X 网页 GraphQL 接口与 queryId 轮换思路参考了
  [twscrape](https://github.com/vladkens/twscrape) 的 `scripts/update-gql-ops.py`。

## 许可证

- 插件代码：MIT
- 内置字体（`assets/fonts/SourceHanSansSC-VF.woff2`，思源黑体 Source Han Sans SC）：SIL Open Font License 1.1 (OFL-1.1)
