# 更新日志

本文件记录项目的重要变更，版本号与 `metadata.yaml` 保持一致。

## Xver 1.7.9 - 2026-11-28

### Added

- 故事改为按季连载：`episodes_per_season` 默认 10 集（约一万字），第 1 集开新季并回顾上一季，最后一集收束主线并留下下一季引子。
- `status` 显示当前季与季内进度。

## Xver 1.7.8 - 2026-11-28

### Changed

- 故事主角固定为拉拉菲尔族男性，名字按男性命名规则生成（名与姓同位押韵、用字古朴），正文代词统一用“他”。

## Xver 1.7.7 - 2026-11-28

### Added

- 新增 `/ff14 story test text next`：只发文本预览，但会推进系列进度，方便连续浏览后续章节而不合成语音。

## Xver 1.7.6 - 2026-11-28

### Added

- `story_push.override_prompt`：最高优先级补充。填写的纯文本会原样拼在提示词末尾，并注明“与前文冲突时以此为准”。

## Xver 1.7.5 - 2026-11-28

### Changed

- 故事生成改为纯文本：模型一次输出「问候 + 前情 → 正文 → 晚安」，末尾单独一行「摘要：」；代码再切成固定条数，彻底避开 JSON 结构重复导致的开场念两遍。
- 修复条数翻倍：之前会在已切好的分段外再拼一次开场和结尾，导致 5 段变 7 条。
- 新增 `extra_style`（自由写作偏好，可写描写或情节要求）与 `focus_strength`（light/medium/heavy 控制占篇幅比例）。
- 新增 `punctuation_tuning`：整理标点、长句补逗号，改善 CosyVoice 的停顿节奏。

## Xver 1.7.4 - 2026-11-28

### Fixed

- 句级去重：同一句话重复出现只保留第一次，解决开场重复、结尾句多念一遍导致的条数增加。
- 条数改为强制固定：不再因为单条超长自动多切，超过上限只记日志提示。
- 生成时记录每集分段数与各段长度，便于排查。

## Xver 1.7.3 - 2026-11-28

### Changed

- `/ff14 story fb` 不再要求本群已开启睡前故事，测试阶段也能提交反馈。
- 新增 `/ff14 story fb list` 查看待用反馈、`fb clear` 清空。

## Xver 1.7.2 - 2026-11-28

### Fixed

- 模型偶尔把开场白、结尾句又抄进正文，导致条数变多、开场重复；现在会自动去掉首尾重复内容。
- 提示词增加约束：`opening`、`segments`、`closing` 三部分不得互相重复。

## Xver 1.7.1 - 2026-11-28

### Added

- 故事 TTS 支持调节语速与音量：`story_push.rate`（默认 1.0，可设 1.1 让同样字数更短）、`story_push.volume`（默认 50）。
- 若当前 dashscope 版本不支持这两个参数，会自动退回默认参数，不影响合成。

## Xver 1.7.0 - 2026-11-28

### Changed

- 睡前故事固定为每集 5 条语音：开场、正文、结尾串成一个句子流后用动态规划切成 5 段，长度尽量均等。
- 新增 `segments_per_episode`（默认 5）与 `max_segment_chars`（默认 330，约 55 秒）；超长会自动多切，避免超过 QQ 语音上限。

## Xver 1.6.2 - 2026-11-28

### Fixed

- 故事分段改成按总字数均分（句边界对齐），不会再出现一条 50 秒、一条十几秒的锯齿；正文段数按总长度自动定为 2～4 段。

## Xver 1.6.1 - 2026-11-28

### Changed

- 故事分段加长：单段目标字数默认从 230 提到 380，正文控制在 3～4 段，单条语音约 40～55 秒，减少刷屏条数。
- 合并转发保留为可选开关（实测部分客户端不会折叠成聊天记录）。

## Xver 1.6.0 - 2026-11-28

### Added

- 睡前故事支持合并转发：`story_push.merge_forward` 开启后，整集语音包成一条聊天记录；失败自动退回逐条发送。
- 新增 `/ff14 story test merge` 用于验证合并转发里的语音能否播放。

## Xver 1.5.2 - 2026-11-28

### Fixed

- 每日播报的收尾改成按“今天是周几”给节奏：周五才说“周末就在眼前”，周六说“正在周末里”，周日温和收尾，周一至周四轻快打气。

## Xver 1.5.1 - 2026-11-28

### Changed

- 故事提示词：开头结尾要求热情、有期待感，明确禁止说教与叮嘱（“早点睡”“该休息了”这类）。
- 每日播报与故事都加了儿化音约束，并增加一层轻量替换（一会儿→一会、玩儿→玩等）。

## Xver 1.5.0 - 2026-11-28

### Removed

- 下线房屋自动查询：石之家网关有 JS 反爬挑战，`bind` / 每日检查 / `@` 提醒 / 恢复广播全部移除。
- 配置项 `house_push.cookie`、`user_agent`、`hour`、`minute`、`max_bindings` 一并移除。

### Changed

- 保留 `/ff14 house status` 与 `/ff14 house timer pause|resume|status`；计时状态每小时随官方公告自动更新，并显示在每日播报里。

## Xver 1.4.3 - 2026-11-28

### Changed

- 房屋查询补齐浏览器请求头（sec-ch-ua / sec-fetch-* / Priority），并尝试 HTTP/2。
- 新增 `house_push.user_agent`，可把浏览器 F12 里的 UA 原样填入，排除 UA 绑定导致的鉴权失败。

## Xver 1.4.2 - 2026-11-28

### Changed

- `/ff14 house debug` 增加“带 uuid / 不带 uuid”两种参数组合的对照结果，便于定位鉴权问题。

## Xver 1.4.1 - 2026-11-28

### Fixed

- 房屋查询改为直连，不再套用插件的 `proxy_url`（走代理可能被石之家判成异常登录）。
- Cookie 归一化：去掉 `Cookie:` 前缀、首尾引号，把换行按分号拼回一行。
- 新增 `/ff14 house debug <uuid>` 诊断命令。

## Xver 1.4.0 - 2026-11-28

### Added

- 故事反馈：`/ff14 story fb <内容>` 收集群友意见，下一集生成时注入提示词，用后清空。
- 故事测试拆分：`test`（完整）、`test text`（只生成预览、不写进度）、`test voice`（只试音色）、`test reset`（清空系列）。

## Xver 1.3.1 - 2026-11-28

### Added

- 房屋计时公告识别：每天检查前读取最新公告，标题命中「房屋 / 拆除 / 暂停」或「重新开放」时自动切换状态；恢复公告里的具体时间会解析出来，未到点先挂起。
- 睡前故事接入 AstrBot 知识库：`story_push.kb_names` 填知识库名称，生成前检索相关段落注入提示词。

## Xver 1.3.0 - 2026-11-28

### Added

- 房屋拆除提醒：`/ff14 house bind|unbind|list|on|off|status|test`，按石之家“最近登录时间”计算 45 天倒计时，第 15/30/35/40 天各提醒一次，41～44 天每天提醒。
- 计时暂停：`/ff14 house timer pause|resume|status`，暂停期间不提醒，恢复时给所有绑定用户发一次提醒；暂停状态会写进每日播报。
- 睡前故事：`/ff14 story on|off|status|test`，每天 23:00 由模型续写一集，CosyVoice 合成语音后分段发送。
- 故事主角按拉拉菲尔命名规则生成，风格按集数轮换，系列进度存 KV。
- 新增 `docs/ROADMAP.md` 记录已确认的产品口径。

## Xver 1.2.2 - 2026-11-27

### Fixed

- 跨天维护（如 48 小时）只显示“13:00 到 13:00”，看不出结束日期；现在会写成“明天 13:00 起，持续到 12 月 3 日 13:00（约 48 小时）”。
- 维护进行中的播报固定写“明天结束”，实际结束可能在后天；现在按真实日期播报。
- 每日播报的维护/直播判断改用模拟时间，指定日期测试时结果才准确。

## Xver 1.2.1 - 2026-11-27

### Fixed

- `/ff14 events` 误把「中奖名单」「公示」「补偿」这类公告当成活动；这些关键词现在直接排除。
- 时间待确认的旧公告会永久留在列表里；现在只保留最近 14 天内发布的待确认条目。

## Xver 1.2.0 - 2026-11-27

### Removed

- 删除 `/ff14 subscribe` 与 `/ff14 unsubscribe`，以及依赖它们的后台提醒系统（`reminder_types`、`reminder_targets`、`services/reminders.py`）。
- 调度器只保留新闻转发与每日播报两个任务。

### Fixed

- 帮助文本里「本周地图图」的重复字。

## Xver 1.1.2 - 2026-11-27

### Added

- `/ff14 daily test <日期>` 支持指定日期测试，例如 `20270218`、`2027-02-18`；会按该日期前一天的 22:30 模拟生成，倒计时和战场图都按模拟时间计算。

## Xver 1.1.1 - 2026-11-27

### Fixed

- 活动库为空导致每日播报没有活动倒计时：新增 `sync_activities()`，启动测试和每天播报前会自动扫描最近公告补录，最多一次补 5 个。
- 新增 `/ff14 daily sync` 手动补录命令。

## Xver 1.1.0 - 2026-11-27

### Added

- 每日播报：每天 22:30 每个群一条，由「人设开场 + 关键提醒 + 每日信息 + 版本倒计时」四段组成。
- `/ff14 daily on|off|status|list|del|test`：群级开关、活动库管理、四种测试场景。
- 活动自动识别：新闻推送后由模型判断是否为限时活动，生成 emoji 和简称，按 `0001` 起编号入库。
- 版本倒计时配置化：`versions` 列表，8.0 之后的小版本直接追加一行。
- 新增 `services/daily.py`。

### Changed

- 移除旧的「日常刷新提醒」（`reminder_types.daily_refresh`），由每日播报取代；历史配置中的残留值会被忽略。

## Xver 1.0.0 - 2026-11-27

个人版起点。插件标识由 `astrbot_plugin_fflogs` 改为 `astrbot_plugin_xer_ffxivbot`，仓库名为 `XerFFXIVBot`。

### Added

- `/ff14 news on|off|status|test`：官网新闻转发，支持国服与日服 Lodestone 双来源。
- 日文公告自动翻译（复用 AstrBot 当前会话的对话模型），带术语表；翻译失败回退原文。
- 新闻封面：国服取接口封面，日服从条目详情页取标题图，按「标题 → 图片 → 正文」顺序发送。
- `news_push.max_age_hours`：只推最近 N 小时内发布的新闻，避免列表边缘的旧公告被补推。
- `news_push.jp_proxy_url`：日服单独走代理（CloudFront 对机房 IP 返回 403 时使用）。

### Changed

- `services/pvp.py`：按国服实际轮换更新版本号、参考时间与地图顺序。
- 插件名与数据目录统一为 `astrbot_plugin_xer_ffxivbot`；升级时需把旧 `data/plugin_data/astrbot_plugin_fflogs` 迁移过来。

## 2.0.0 - 2026-09-09

### Added

- 新增 `/ff14` 统一路由、`/ff14 help`、`/ff14 wiki`、`/ff14 patch`、`/ff14 ocean`、`/ff14 fashion`、`/ff14 pvp`、`/ff14 events`、`/ff14 calendar`、`/ff14 subscribe` 和 `/ff14 unsubscribe`。
- 新增 `search_ff14_wiki` LLM Tool；返回结构化短结果和原文链接，不主动发送群消息。
- 新增 HuijiWiki 主/备用端点、重定向解析、短摘要缓存、403/429 退避和缓存降级。
- 新增国服 Quest.csv 运行时缓存、ET 时间窗口、海钓航班、版本化 PvP 轮换、时尚评鉴、活动筛选和 HTML 日历/PvP 图片。
- 新增基于 AstrBot KV 的候选词条、订阅和提醒去重记录，以及每分钟检查的统一调度器。

### Changed

- 展示名改为“FF14 助手”，版本为 `2.0.0`，AstrBot 要求调整为 `>=4.17,<5`。
- `_conf_schema.json` 改为嵌套配置和多选项；新增功能、日历、活动、提醒和提醒目标配置，FFLogs Client Secret 标记为敏感字段。
- Wiki、Quest.csv、缓存和生成图片全部使用 AstrBot 插件数据目录，不写入插件源码目录。
- 更新 README、内置帮助和数据来源说明；许可证说明统一为 GPL-3.0。

### Compatibility

- 保留 `/fflogs`、`/ff14 <物品>`、`/ff14status`、`/ff14news`、`/ff14maint` 和 `/ff14helps`。
- 保留原有 FFLogs 查询方式、作者字段、仓库名和插件 ID `astrbot_plugin_fflogs`。
- 独立 `collect`、`achievement`、`msq`、`gather`、`fish` 入口合并到 `/ff14 wiki`，不再注册；不新增 `/ff14 todo`。
- 2.0.0 的提醒类型默认空列表，升级不会意外推送；订阅目标仍需通过 `/ff14 subscribe` 绑定。

## v1.6.0 - 2026-07-30

### 新增

- 为 FFLogs 排名解析、维护时间解析、配置边界和服务器状态格式化添加测试。
- 添加 GitHub Actions，自动执行编译、Ruff 和 Pytest 检查。
- 在插件元数据中声明展示名称、简短描述和 AstrBot 版本范围。

### 变更

- 按 AstrBot 4.26.8 开发规范移除已废弃的 `@register` 装饰器，并使用 `AstrBotConfig`。
- 将 AstrBot handler、FFLogs 服务和 FF14 国服服务拆分，降低入口文件复杂度。
- 将维护公告详情改为限制并发查询，并统一使用中国标准时间解析公告。
- 更新 README，将版本记录迁移到本文件。

### 修复

- 修复 Ruff 报告的单行复合语句问题及其余格式问题。
- 检查 FFLogs GraphQL 错误并在令牌失效后自动刷新重试。
- 避免把上游异常或代理信息直接返回给聊天用户。
- 修正插件描述中的“物价查板”错字及过时的功能范围说明。

## v1.5.0 - 2026-06-04

### 新增

- 新增 `/ff14status` 国服服务器状态查询。
- 新增 `/ff14news` 国服官网新闻查询。
- 新增 `/ff14maint` 国服维护公告查询。
- 新增代理、新闻条数和维护公告显示范围配置。

### 变更

- 将停止维护的 Cafemaker 接口替换为 XIVAPI v2。

### 修复

- 更新 FFLogs 7.x zone 和 encounter ID，恢复旧绝本、绝伊甸及后续绝境战查询。
- 区分普通难度与零式难度，避免把普通难度记录误认为零式记录。

## v1.4.0

### 新增

- 新增 Universalis 国服四大区物价查询。
- 新增 `search_fflogs` LLM Tool，支持自然语言触发 FFLogs 查询。

### 变更

- 将 FFLogs 查询逻辑与命令 handler 解耦。
- 并发请求四个国服大区的物价数据。
