# astrbot_plugin_toolbox（按需工具箱与加速套件）

集成三大 AstrBot 对话加速与治理能力于一体：

1. **本机已启用插件与 MCP 自动检测 + 独立可视化面板**：自动扫描本机已启用的插件与 MCP 服务（自动过滤未启用项），在 AstrBot WebUI「扩展功能 → 工具箱与加速面板」以多列紧凑网格展示，支持按**整组插件/MCP**或展开到**单个工具**勾选常驻桌面或收入抽屉，实时预览单轮节省 Token。
2. **按需工具箱 + Schema 元校验缓存加速**：低频工具收进抽屉，模型需要时通过 `toolbox_search`（支持按关键词、分类、插件/MCP 名检索）+ `toolbox_call`（内置参数类型容错）当轮直接调用；内置线程安全 `jsonschema` 元校验缓存，消除每轮重建 `ToolSet` 的数秒重复校验。
3. **自动无感开新窗（会话防膨胀）**：在会话历史事件过多、体积过大或存活过久时，空闲后自动无感切新窗并携带最近几轮干净对话（支持硬上限防卡死）；面板提供**分适配器分类胶囊**、按适配器分组折叠的多列窗口卡片监测与一键手动切窗。

v2.2.0 在这些能力上继续补齐了四件事：抽屉工具可以按使用热度自动临时置顶，换窗时可以把旧对话压成摘要一起带走，面板新增按日累计的省 Token 账单，并提供先观察再真正裁剪的试运行模式。相关开关默认关闭（账单只做展示，不影响工具集），不调整配置时行为与 v2.1 保持一致。

## 安装与升级

- **方式一（推荐 · GitHub 链接安装）**：在 AstrBot 后台「插件管理 → 安装插件」粘贴仓库地址：`https://github.com/qht158/astrbot_plugin_toolbox`
- **方式二（上传压缩包安装）**：前往 [Releases](https://github.com/qht158/astrbot_plugin_toolbox/releases) 下载最新版 `astrbot_plugin_toolbox-v*.zip`，在 AstrBot 后台「上传压缩包安装」即可。
- **从 v1.x / 独立开新窗升级**：原有 `always_visible_patterns` 配置自动保留；若此前单独安装过 `astrbot_plugin_auto_new_window`，升级后在后台停用旧独立插件即可，避免重复切窗。

## 功能亮点

- **零配置起步**：启动或装卸插件时自动扫描本机已启用插件与 MCP 服务，同步刷新原生插件配置页多选选项与独立可视化面板。
- **两级灵活优先级**：`会话临时 /tools pin` > `单工具隐藏规则` > `单工具常驻规则` > `整组插件/MCP 隐藏` > `整组插件/MCP 常驻` > `默认收入抽屉`；框架关键工具（`send_message_to_user`、`astrbot_file_read_tool`）与工具箱入口工具始终常驻，不受任何规则影响。
- **保持前缀缓存稳定**：系统提示注入的是固定文案（无时间戳、无动态计数），常驻工具集稳定不变，不破坏大模型的 Prompt Cache；`toolbox_search` 默认只返回精简版参数 schema，需要完整定义时由模型显式索取。
- **抽屉热度自适应置顶**：记录抽屉工具在统计窗口内被检索命中和实际调用的次数，达到阈值后自动临时置顶一段时间（默认 120 分钟，`0` 表示不过期），热门工具不必每次手动 `/tools pin`；面板的「抽屉热度排行」可以查看每个工具的调用/检索次数与自动置顶状态。
- **换窗摘要继承**：开启后，换窗时先将被换下的旧对话压缩为一段摘要，以清晰上下文消息与最近几轮干净原文一起带入新窗口；摘要可以使用当前对话模型，也可以指定单独的模型 ID，字数上限可调（默认 300 字，超出截断），异常或超时安全跳过不阻断换窗。
- **累计省 Token 账单**：面板按今日 / 近 7 天 / 累计展示节省的 Token、精简轮次、抽屉检索与调用次数、检索注入 Token 以及每日趋势，省了多少一眼可见。
- **试运行模式（dry_run）**：打开后只统计如果启用会隐藏哪些工具、能省多少，不真正隐藏工具；面板显示「试运行」标记，适合新装插件或调整规则前先观察效果。
- **向后兼容**：完整保留 v1.x 配置字段与 `/tools`、`/autonew` 聊天指令；未提供 WebUI 插件路由的旧版 AstrBot 自动平滑降级。

## 面板说明

在 AstrBot WebUI 打开「扩展功能 → 工具箱与加速面板」，页面分为三个页签：

- **插件与工具选择**：按插件或 MCP 整组设置「常驻 / 默认 / 抽屉」，也可展开后逐个工具切换；右侧实时估算每轮可节省的 Token。开启试运行后只展示预估结果，不会真的改动工具集。
- **自动无感开新窗**：按适配器分组查看活跃会话窗口，显示消息数、占用体积与换窗状态；支持按状态筛选、搜索和单个会话一键切窗。不在生效范围内的会话会标记为「不在作用域」，私聊/群聊标记由后端下发，暂无实时事件时标注「推断」。面板里也可以开启「换窗摘要继承」并设置摘要模型与字数上限。
- **全局设置与观测**：调整工具箱与自动换窗参数，查看累计省 Token 账单、抽屉热度排行、试运行开关、自动置顶阈值，以及当前会话的瘦身统计与抽屉调用情况。

在面板里保存设置、切换置顶或全量/精简模式后，看板统计和 `/tools list` 会按最新配置重算，不需要重启 AstrBot。中文会话体积按 UTF-8 实际字节数统计。内置 T2I 模板会对 Markdown 渲染结果再做一次清洗，去掉脚本、事件属性和危险链接。

换窗记录会落盘到插件数据目录，重启后仍可在面板和 `/autonew status` 看到上次切窗与累计次数。面板写操作（保存设置、保存工具选择、手动切窗、会话操作）会校验写权限，无权限时会明确报错而不会静默失败。

## 配置项说明

| 配置项 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `enabled` | `true` | 是否启用按需工具箱；关闭后所有工具恢复常驻。 |
| `scope_mode` | `all` | 工具箱生效范围：`all` / `private_only` / `whitelist`。 |
| `whitelist_umos` | 空 | 范围选 `whitelist` 时的会话白名单，支持逗号、顿号、分号与换行分隔。 |
| `always_visible_sources` | `[]` | 整组常驻的插件或 MCP 来源，由自动扫描填充选项。 |
| `always_hidden_sources` | `[]` | 整组收进抽屉的插件或 MCP 来源。 |
| `min_tools_to_activate` | `30` | 本轮工具总数不超过该值时不启用收纳；设为 `0` 表示只要有工具就收纳。 |
| `skip_redundant_tool_validation` | `true` | 启用 JSON Schema 元校验缓存，减少每轮重复校验；卸载时自动还原。 |
| `always_visible_patterns` | `send_message_to_user, astr_kb_search, web_search*, fetch_url*, reminder*, schedule*` | 单工具常驻匹配规则，支持 `*` 通配符，优先级高于整组来源规则。 |
| `always_hidden_patterns` | 空 | 单工具强制收进抽屉的匹配规则，低于临时置顶、高于常驻规则。 |
| `default_pin_ttl_minutes` | `60` | `/tools pin` 默认置顶分钟数，`0` 表示不自动过期。 |
| `max_search_results` | `10` | `toolbox_search` 单次最多返回的工具数（3~30）。 |
| `inject_prompt_hint` | `true` | 在系统提示词中注入固定的抽屉使用说明，不含动态计数。 |
| `log_details` | `true` | 输出每次瘦身的简要统计日志（会话标识已脱敏）。 |
| `dry_run` | `false` | 试运行模式：只统计和展示瘦身效果，不真正隐藏工具。 |
| `auto_pin_hot_tools` | `false` | 是否开启抽屉工具热度自适应置顶。 |
| `auto_pin_threshold` | `3` | 统计窗口内命中达到多少次后自动置顶。 |
| `auto_pin_window_days` | `7` | 热度统计窗口天数。 |
| `auto_pin_ttl_minutes` | `120` | 自动置顶保留分钟数，`0` 表示不过期。 |
| `panel_admin_users` | 空 | 面板写操作管理员白名单（逗号/换行分隔）；留空时沿用面板默认登录态。 |
| `auto_new_window.enabled` | `true` | 是否启用自动无感开新窗。 |
| `auto_new_window.scope_mode` | `inherit` | 换窗生效范围：`inherit` / `all` / `private_only` / `whitelist`。 |
| `auto_new_window.whitelist_umos` | 空 | 换窗独立白名单，仅在范围为 `whitelist` 时生效。 |
| `auto_new_window.max_events` | `600` | 软阈值：单窗口最大真实消息数（不含框架内部事件）。 |
| `auto_new_window.max_size_mb` | `4.0` | 软阈值：单窗口最大消息体积（MB）。 |
| `auto_new_window.max_age_days` | `7.0` | 软阈值：单窗口最大存活天数。 |
| `auto_new_window.min_idle_minutes` | `30.0` | 软阈值触发前要求的最小空闲分钟数。 |
| `auto_new_window.enable_hard_limit` | `true` | 是否启用硬上限强制换窗（无需等待空闲）。 |
| `auto_new_window.hard_multiplier` | `2.0` | 硬上限相对软上限的倍数（建议 1.5~3.0）。 |
| `auto_new_window.carry_recent_turns` | `4` | 换窗时携带最近几轮干净对话。 |
| `auto_new_window.max_chars_per_carried_msg` | `1200` | 单条携带消息的最大字符数。 |
| `auto_new_window.notify_user` | `false` | 换窗时是否在会话中发送一条提示。 |
| `auto_new_window.debug_log` | `false` | 输出详细的换窗判定日志（会话标识已脱敏）。 |
| `auto_new_window.allow_empty_rollover` | `false` | 提取不到干净对话时是否仍切到空窗口；默认关闭以避免上下文全丢。 |
| `auto_new_window.summary_enabled` | `false` | 换窗摘要继承开关：切窗时把旧对话压缩为摘要带入新窗。 |
| `auto_new_window.summary_provider_id` | 空 | 生成摘要使用的模型 ID，留空使用当前对话模型。 |
| `auto_new_window.summary_max_chars` | `300` | 生成摘要的字数上限，超出截断。 |

## 常见问题排查

- **面板打不开或数据不更新**：先确认 AstrBot 版本支持插件页面，再点页面上的刷新或重新扫描。也可以在聊天中发送 `/tools status` 和 `/tools scan` 核对当前状态。
- **工具没有按预期收进抽屉**：检查 `min_tools_to_activate`（工具总数不超过该值时不收纳，设为 `0` 表示只要有工具就收纳）、常驻规则、是否开启了试运行模式或当前会话的全量模式，以及是否有临时置顶或自动置顶。`/tools list` 会按当前配置重新计算隐藏清单。
- **白名单配置后不生效**：白名单支持逗号、顿号、分号、中文逗号和换行分隔；确认填写的 UMO 与会话日志或 `/tools status` 中显示的一致，并注意工具箱与自动换窗可以分别选择生效范围。
- **自动开新窗没有触发**：确认软/硬阈值、空闲等待时间与生效范围；达到阈值但会话还在回复时，看板会显示等待空闲。数据库只读统计需要当前进程对 AstrBot 数据目录有读取权限。统计只计算真实对话消息，不含框架内部事件；提取不到可携带的干净对话时会放弃换窗并在日志中说明。
- **摘要继承没有生效**：确认 `auto_new_window.summary_enabled` 已开启；开启后每次换窗会额外调用一次摘要模型，留空模型 ID 时复用当前对话模型，摘要字数上限默认 300 字。
- **账单或热度排行是空的**：账单在发生精简请求后按天累计，热度数据在抽屉工具被检索或调用后才产生；刚升级或刚启用时显示为空属于正常现象。
- **工具搜索结果提示未识别分类**：按返回的可用分类名称重试，或先发 `/tools list` 查看当前工具的分类。
- **聊天指令不生效**：`/tools on`、`/tools off` 和 `/autonew on`、`/autonew off` 需要管理员权限；普通会话可用 `/tools status` 确认插件是否已开启。

## 聊天指令速查

| 指令 | 说明 |
| :--- | :--- |
| `/tools status` | 查看当前会话瘦身统计、元校验缓存命中与自动开新窗状态 |
| `/tools scan` | 立即重新扫描并列出本机已启用插件与 MCP 来源 |
| `/tools list [分类]` | 查看抽屉里的隐藏工具分类或清单 |
| `/tools pin <分类/plugin:名/工具规则> [分钟]` | 临时钉回桌面（默认 60 分钟，0 为永久；群聊仅管理员） |
| `/tools unpin <目标\|all>` | 取消置顶 |
| `/tools full` / `/tools slim` | 当前会话切全量 / 切回按需精简（群聊仅管理员） |
| `/tools on` / `/tools off` | 全局开启 / 关闭工具箱（管理员） |
| `/autonew [status\|now\|on\|off]` | 查看窗口状态 / 立即无感切窗 / 开关自动换窗（管理员） |

## 更新日志

详见 [CHANGELOG.md](./CHANGELOG.md)。

## 运行测试

```bash
python -m pytest -p no:cacheprovider
python -m unittest discover -s tests -v
```

运行与 AstrBot 集成相关的用例前，需要把 AstrBot 的 `backend/app` 目录加入 `PYTHONPATH`，这样插件后端接口测试会自动执行而不会跳过。
