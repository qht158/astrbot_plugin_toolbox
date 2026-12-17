# astrbot_plugin_toolbox

**按需工具箱** — 让 AstrBot 每轮仅挂载核心常驻工具，低频工具自动收纳进「抽屉」，模型需要时按需检索调用，大幅降低 Token 消耗与首字延迟。

---

## 🎯 解决什么问题

AstrBot 默认会把**所有已注册工具**（动辄数十至数百个）全量塞进每轮模型请求的 `tools` 字段，导致：

- **输入 Token 激增**：单轮工具定义常占 15k–25k tokens，甚至更高
- **首字延迟升高**：模型需先解析海量 schema 再推理
- **前缀缓存失效**：工具列表每轮微变导致缓存命中率低

本插件采用 **「常驻桌面 + 抽屉按需」** 双层架构：

| 层级 | 含义 | 典型工具数 |
|------|------|------------|
| **桌面** | 始终挂载、模型零成本可见 | 常用核心高频工具 + `toolbox_search` / `toolbox_call` |
| **抽屉** | 平时隐藏，模型调用 `toolbox_search` 检索、`toolbox_call` 执行 | 其余低频扩展工具 |

> **前缀缓存友好**：桌面工具列表固定不变，系统提示词仅注入一段**无时间戳的固定索引说明**，稳定复用 KV 缓存。

---

## ⚙️ 配置项说明表

| 键 | 类型 | 默认值 | 说明 |
|----|------|--------|------|
| `enabled` | `bool` | `true` | 总开关，关闭后恢复全量挂载 |
| `scope_mode` | `string` | `"all"` | 生效范围：`all` / `private_only` / `whitelist` |
| `whitelist_umos` | `text` | `""` | 白名单 UMO（逗号/换行分隔），仅 `whitelist` 模式生效 |
| `min_tools_to_activate` | `int` | `30` | 当前请求工具总数 ≤ 此值时不触发收纳（保护轻量场景） |
| `always_visible_patterns` | `text` | 见下方 | 常驻桌面工具通配符规则，**优先级低于强制隐藏与临时置顶** |
| `always_hidden_patterns` | `text` | `""` | 强制收入抽屉的通配符规则，**优先级高于常驻、低于 `/tools pin`** |
| `default_pin_ttl_minutes` | `int` | `60` | `/tools pin` 临时置顶时长，`0`=永不过期 |
| `max_search_results` | `int` | `10` | `toolbox_search` 单次最多返回匹配数 |
| `skip_redundant_tool_validation` | `bool` | `true` | 缓存已通过元校验的工具 Schema，避免重建 `ToolSet` 时重复校验大量工具（v1.1.0 新增，卸载自动还原） |
| `inject_prompt_hint` | `bool` | `true` | 是否在系统提示词注入固定索引说明（不影响前缀缓存） |
| `log_details` | `bool` | `true` | 是否输出每轮瘦身/抽屉调用的简明统计日志 |

### `always_visible_patterns` 默认值（通用核心工具常驻）

```text
send_message_to_user,
astr_kb_search,
web_search*,
fetch_url*,
reminder*,
schedule*
```

> 按需自定义：在 WebUI 插件配置中直接增删通配符（例如追加你常用插件的工具前缀 `my_plugin_*`），无需改代码。

---

## 💬 聊天指令用法表（前缀 `/tools`）

| 指令 | 说明 | 示例 |
|------|------|------|
| `/tools status` | 显示当前会话：模式、元校验缓存统计、桌面/抽屉工具数与钉住项 | `/tools status` |
| `/tools list [分类]` | 列出抽屉工具索引，或查看指定分类下的隐藏工具 | `/tools list 代码` |
| `/tools pin <分类或工具名> [分钟]` | 临时置顶工具/分类到桌面，默认 60 分钟，`0`=永久 | `/tools pin 代码 120` |
| `/tools unpin <工具名\|分类\|all>` | 取消置顶，恢复进抽屉 | `/tools unpin 代码` |
| `/tools full` | 当前会话切换为**全量挂载**模式（不收纳） | `/tools full` |
| `/tools slim` | 当前会话切回**按需精简**模式 | `/tools slim` |
| `/tools on \| off` | 全局开启/关闭按需工具箱（仅管理员） | `/tools off` |

---

## 📂 内置中文分类速查（供 `/tools list` / `/tools pin` / `toolbox_search` 使用）

| 分类键 | 中文名称 | 匹配工具前缀示例 | 典型场景 |
|--------|----------|------------------|----------|
| `assistant_ext` | **日常与互动** | `reminder*`, `schedule*`, `calendar*`, `agenda*`, `diary*`, `*sticker*` | 日程提醒、待办日历、互动表情 |
| `memory` | **记忆与笔记** | `memory*`, `*note*`, `*memo*`, `*_kb_*` | 记忆存取、笔记检索、知识库查询 |
| `device_ctrl` | **设备与屏幕控制** | `pc_*`, `phone_*`, `desktop_*`, `screen_*`, `adb_*`, `*screenshot*` | 桌面/手机控制、截屏自动化 |
| `code_ops` | **代码与运维** | `file_*`, `git_*`, `code_*`, `shell*`, `bash*`, `exec*`, `astrbot_*`, `python*` | 文件读写、Git 操作、终端脚本 |
| `game` | **游戏与娱乐** | `game_*`, `*steam*` | 游戏查询、对局辅助、娱乐互动 |
| `media_read` | **影音与阅读** | `*manga*`, `*comic*`, `*video*`, `*media*` | 视频检索、漫画与媒体阅读 |
| `music_audio` | **音乐与音频** | `music_*`, `*song*`, `*audio*`, `*voice*` | 点歌播放、音频与语音工具 |
| `social_forum` | **社交与社区** | `social_*`, `forum_*`, `*feed*`, `*thread*`, `*post*` | 社区帖子、动态发布与互动 |
| `profile` | **资料与形象** | `profile_*`, `avatar_*`, `identity_*` | 资料管理、头像与形象设置 |
| `agent_collab` | **多智能体与外部扩展** | `agent_*`, `collab_*`, `delegate_*`, `mcp__*` | 多助手协同、外部 MCP 工具 |
| `other` | **其他工具** | 未命中上述规则的其余工具 | 通用兜底分类 |

---

## 🔧 安装与启用

1. 从 [Releases](https://github.com/qht158/astrbot_plugin_toolbox/releases) 下载 `astrbot_plugin_toolbox-v*.zip`，在 AstrBot 后台「插件管理 → 上传压缩包安装」；或直接贴入本仓库地址安装
2. 重载插件或重启 AstrBot
3. 在 WebUI → 插件配置 → `astrbot_plugin_toolbox` 按自己安装的插件调整 `always_visible_patterns`
4. 发送 `/tools status` 验证生效

---

## 📐 工作原理速览

```mermaid
flowchart TD
    A[模型请求到达] --> B{工具总数 > min_tools_to_activate?}
    B -- 否 --> C[全量挂载，不收纳]
    B -- 是 --> D[按 always_visible_patterns 筛选桌面工具]
    D --> E[按 always_hidden_patterns 强制入抽屉]
    E --> F[其余工具收入抽屉]
    F --> G[注入固定索引说明到系统提示词]
    G --> H[仅桌面工具挂载给模型]
    H --> I[模型需用抽屉工具时]
    I --> J[调用 toolbox_search 检索]
    J --> K[调用 toolbox_call 执行]
    K --> L[结果作为工具调用返回]
```

- **前缀缓存关键点**：索引说明字符串固定、无时间戳、无动态内容，便于复用 KV 缓存
- **抽屉工具执行**：通过 `toolbox_call` 转发给原 `FunctionToolExecutor`，完整保留原工具参数校验与返回结构

---

## ⚠️ 兼容性与注意事项

- **AstrBot v4.x**：基于 `on_llm_request` 钩子与 `ToolSet` 机制运行
- **轻量会话保护**：`min_tools_to_activate` 可防止工具总数较少时被过度收纳
- **第三方与 MCP 工具**：自动纳入分类，按通配符规则归类，未命中则归入 `other`
- **优先级顺序**：`/tools pin` 临时置顶 > `always_hidden_patterns` > `always_visible_patterns`

---

## 📝 更新日志

| 版本 | 变更 |
|------|------|
| `1.1.0` | 新增 `skip_redundant_tool_validation`：缓存已通过 Draft202012 元校验的工具 Schema，消除 `ToolSet(tools=[...])` 重复校验大量工具造成的秒级卡顿；线程安全、幂等安装，插件卸载（`terminate`）自动还原 `jsonschema.validate` |
| `1.0.0` | 首个可用版本：常驻/抽屉双层、通配符规则、指令面板、前缀缓存友好索引 |

---

## 许可

MIT
