# astrbot_plugin_toolbox（按需工具箱与加速套件）

集成三大 AstrBot 对话加速与治理能力于一体：

1. **本机已启用插件与 MCP 自动检测 + 独立可视化面板**：自动扫描本机已启用的插件与 MCP 服务（自动过滤未启用项），在 AstrBot WebUI「扩展功能 → 工具箱与加速面板」以多列紧凑网格展示，支持按**整组插件/MCP**或展开到**单个工具**勾选常驻桌面或收入抽屉，实时预览单轮节省 Token。
2. **按需工具箱 + Schema 元校验缓存加速**：低频工具收进抽屉，模型需要时通过 `toolbox_search`（支持按关键词、分类、插件/MCP 名检索）+ `toolbox_call`（内置参数类型容错）当轮直接调用；内置线程安全 `jsonschema` 元校验缓存，消除每轮重建 `ToolSet` 的数秒重复校验。
3. **自动无感开新窗（会话防膨胀）**：在会话历史事件过多、体积过大或存活过久时，空闲后自动无感切新窗并携带最近几轮干净对话（支持硬上限防卡死）；面板提供**分适配器分类胶囊**、按适配器分组折叠的多列窗口卡片监测与一键手动切窗。

## 安装与升级

- **方式一（推荐 · GitHub 链接安装）**：在 AstrBot 后台「插件管理 → 安装插件」粘贴仓库地址：`https://github.com/qht158/astrbot_plugin_toolbox`
- **方式二（上传压缩包安装）**：前往 [Releases](https://github.com/qht158/astrbot_plugin_toolbox/releases) 下载最新版 `astrbot_plugin_toolbox-v*.zip`，在 AstrBot 后台「上传压缩包安装」即可。
- **从 v1.x / 独立开新窗升级**：原有 `always_visible_patterns` 配置自动保留；若此前单独安装过 `astrbot_plugin_auto_new_window`，升级后在后台停用旧独立插件即可，避免重复切窗。

## 功能亮点

- **零配置起步**：启动或装卸插件时自动扫描本机已启用插件与 MCP 服务，同步刷新原生插件配置页多选选项与独立可视化面板。
- **两级灵活优先级**：`会话临时 /tools pin` > `单工具隐藏规则` > `单工具常驻规则` > `整组插件/MCP 隐藏` > `整组插件/MCP 常驻` > `默认收入抽屉`。
- **保持前缀缓存稳定**：系统提示注入确定性无时间戳摘要，常驻工具集稳定不变，不破坏大模型的 Prompt Cache。
- **向后兼容**：完整保留 v1.x 配置字段与 `/tools`、`/autonew` 聊天指令；未提供 WebUI 插件路由的旧版 AstrBot 自动平滑降级。

## 聊天指令速查

| 指令 | 说明 |
| :--- | :--- |
| `/tools status` | 查看当前会话瘦身统计、元校验缓存命中与自动开新窗状态 |
| `/tools scan` | 立即重新扫描并列出本机已启用插件与 MCP 来源 |
| `/tools list [分类]` | 查看抽屉里的隐藏工具分类或清单 |
| `/tools pin <分类/plugin:名/工具规则> [分钟]` | 临时钉回桌面（默认 60 分钟，0 为永久） |
| `/tools unpin <目标\|all>` | 取消置顶 |
| `/tools full` / `/tools slim` | 当前会话切全量 / 切回按需精简 |
| `/tools on` / `/tools off` | 全局开启 / 关闭工具箱（管理员） |
| `/autonew [status\|now\|on\|off]` | 查看窗口状态 / 立即无感切窗 / 开关自动换窗（管理员） |

## 更新日志

详见 [CHANGELOG.md](./CHANGELOG.md)。

## 运行测试

```bash
python -m unittest discover -s tests -v
```
