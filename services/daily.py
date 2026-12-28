"""每日播报：A 段人设开场 + B 段关键提醒 + C 段每日信息 + D 段版本倒计时。

设计原则：
- 事实（维护、活动、直播、版本）全部由代码计算，模型只负责 A 段的语气；
- 活动首次被识别时由模型生成 emoji 和简称，之后固定复用；
- 所有状态存 KV，重启不丢；活动编号从 0001 起只增不改。
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain

from .ffxiv import CHINA_TZ, NEWS_CATEGORY_CODES, NEWS_DETAIL_URL, NEWS_LIST_URL
from .http import create_http_client

KV_SUBS = "daily_subscriptions"
KV_LAST_DATE = "daily_last_date"
KV_ACTIVITIES = "daily_activities"
KV_HIDDEN = "daily_hidden"
KV_VERSIONS = "daily_versions"
KV_ACT_SYNC = "daily_activity_sync"

FRONTLINE_STYLE = {
    "naadam": ("🍀", "草原"),
    "secure": ("🕳️", "阵地"),
    "seize": ("🔻", "尘封"),
    "shatter": ("🧊", "碎冰"),
    "triumph": ("🏔️", "沃山"),
}

WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

STYLE_SEEDS = (
    "日常问候：晚上好呀各位，今天的冒险还顺利吗？",
    "好奇搭话：晚上好，大家今天都遇到什么有意思的事了吗？",
    "凑热闹：晚上好呀，趁着这会儿人齐，我来和各位说一声。",
    "刚忙完：晚上好，我刚把手上的事收拾完，赶紧过来和大伙报个到。",
    "群聊感：晚上好呀，群里这会儿挺热闹，正好和大家聊两句。",
    "轻松点：晚上好，今天差不多该收尾了，来和各位同步点事。",
)

DEFAULT_VERSIONS = [
    {"name": "8.0", "title": "银海之天舟", "date": "2027-02-19"},
]

# 模型爱用儿化音，做一层轻量替换，提示词里也会约束。
ERHUA_REPLACEMENTS = (
    ("一会儿", "一会"),
    ("玩儿", "玩"),
    ("这儿", "这里"),
    ("那儿", "那里"),
    ("哪儿", "哪里"),
    ("点儿", "点"),
    ("事儿", "事"),
    ("味儿", "味道"),
    ("劲儿", "劲头"),
    ("块儿", "块"),
    ("活儿", "活"),
)


def _tidy(text: str) -> str:
    value = text
    for old, new in ERHUA_REPLACEMENTS:
        value = value.replace(old, new)
    return value

A_PROMPT = """{persona}

你现在的身份是群聊里的播报员，群里的成员都是和你一起在游戏里的伙伴。
你要用上面这个人设的口吻，面向群里的所有人说话，帮大家同步信息。

写作要求：
1. 只写开场寒暄，共 3 行。
2. 第 1 行是问候，必须有明确主语，用“各位”“大家”“大伙儿”这类称呼。
3. 第 2 行固定写日期，格式：明天是 X 月 X 日，星期 X。单独成行。
4. 第 3 行是收尾，要按【今天与明天】给出的节奏来写，不要自己臆断。
5. 使用完整句子和标准标点，不要出现半句就结束。
6. 禁止说教：不要出现“早点睡”“别熬夜”“记得休息”这类劝说。
7. 不要用儿化音（如“一会儿”“玩儿”“这儿”“点儿”），用规范表达。
8. 禁止编造事实：不要提维护、活动、直播、版本更新，那些由系统另行提供。
9. 不要输出标题、emoji、列表符号，也不要解释你在做什么。

【今天】{today_text}
【明天】{tomorrow_text}
【今天与明天】{mood}
【本次风格参考】{seed}
"""

ACTIVITY_PROMPT = """你是 FF14 公告分类助手。判断下面这条国服公告是不是一个“限时活动”。
只输出 JSON，不要解释，不要代码块。

格式：
{{"is_event": true/false, "short": "不超过 6 字的简称", "emoji": "一个 emoji", "start": "YYYY-MM-DD HH:MM", "end": "YYYY-MM-DD HH:MM"}}

规则：
- 带明确结束时间的限时活动就算，周边贩售、封号名单、纯维护公告都不算。
- start 必须是正文明确写出的“活动开始时间”，不能用公告发布日期代替；没写就填 ""。
- end 同样只认正文明确写出的结束时间，拿不到填 ""，两个都拿不到则 is_event 为 false。
- 简称要能一眼看出是什么活动，比如“FF16联动”“月卡优惠”“莫古收集”。

标题：{title}
摘要：{summary}
正文：{content}
"""

LIVE_TITLE_KEYWORDS = ("直播", "转播", "生放送", "制作人来信", "live")
LIVE_UNCERTAIN_KEYWORDS = ("回顾", "中奖", "文字版", "征集", "门票", "抽选", "公布", "结束", "变更")
LIVE_CLASSIFY_PROMPT = """你是 FF14 国服公告分类助手。判断下面这条国服公告是不是一个“即将举行的官方直播/转播排期公告”。
只输出 JSON，不要解释，不要代码块。

格式：
{{"is_live": true/false, "times": ["YYYY-MM-DD HH:MM"]}}

规则：
- 只有明确预告未来直播/转播的公告才算；开奖名单、直播回顾、Q&A文字版、问题征集、门票抽选/抽选结束、纯活动公告都不算。
- 直播时间只认正文明确写出的北京时间；没有就填 []，不要拿发布日期或过去直播时间代替。
- 时间变更公告只有在给出了新的开播时间时才算，并填写新时间。

标题：{title}
摘要：{summary}
正文：{content}
"""


class DailyService:
    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    # ------------------------------------------------------------------ 配置

    @property
    def config(self) -> Any:
        return self.plugin.config

    def section(self) -> dict[str, Any]:
        value = self.config.get("daily_push")
        return value if isinstance(value, dict) else {}

    def _send_time(self) -> tuple[int, int]:
        hour = int(self.section().get("hour", 22) or 22)
        minute = int(self.section().get("minute", 30) or 30)
        return min(max(hour, 0), 23), min(max(minute, 0), 59)

    def versions(self) -> list[dict[str, str]]:
        value = self.section().get("versions")
        rows = value if isinstance(value, list) and value else DEFAULT_VERSIONS
        result = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            release = str(row.get("date") or "").strip()
            if not name or not release:
                continue
            result.append(
                {
                    "name": name,
                    "title": str(row.get("title") or "").strip(),
                    "date": release,
                }
            )
        return result or DEFAULT_VERSIONS

    # -------------------------------------------------------------------- KV

    async def _get(self, key: str, default: Any) -> Any:
        try:
            return await self.plugin.get_kv_data(key, default)
        except Exception:
            logger.warning("读取每日播报 KV 失败：%s", key, exc_info=True)
            return default

    async def _put(self, key: str, value: Any) -> None:
        try:
            await self.plugin.put_kv_data(key, value)
        except Exception:
            logger.warning("写入每日播报 KV 失败：%s", key, exc_info=True)

    async def subscriptions(self) -> list[str]:
        value = await self._get(KV_SUBS, [])
        return [str(item) for item in value if isinstance(item, str) and item] if isinstance(value, list) else []

    async def activities(self) -> list[dict[str, Any]]:
        value = await self._get(KV_ACTIVITIES, [])
        return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []

    async def hidden_ids(self) -> set[str]:
        value = await self._get(KV_HIDDEN, [])
        return {str(item) for item in value} if isinstance(value, list) else set()

    # ---------------------------------------------------------------- 命令

    async def handle(self, event: AstrMessageEvent, action: str, argument: str) -> str:
        if not event.get_group_id():
            return "❌ 每日播报只在群聊里使用。"
        if not event.is_admin():
            return "❌ 每日播报的开关和测试仅允许群管理员操作。"

        action = action.casefold()
        if action == "on":
            return await self._enable(event)
        if action == "off":
            return await self._disable(event)
        if action == "status":
            return await self._status(event)
        if action == "list":
            return await self._list()
        if action == "del":
            return await self._delete(argument)
        if action == "sync":
            added = await self.sync_activities(force=True)
            return f"✅ 活动同步完成，新增 {added} 个。"
        if action == "test":
            return await self._test(event, argument)
        return "用法：/ff14 daily on|off|status|list|del <编号>|test <today|weekend|week|all|日期>|sync"

    async def _enable(self, event: AstrMessageEvent) -> str:
        origin = event.unified_msg_origin
        subs = await self.subscriptions()
        if origin in subs:
            return "✅ 本群已经开启每日播报。"
        subs.append(origin)
        await self._put(KV_SUBS, subs)
        hour, minute = self._send_time()
        return f"✅ 已开启每日播报，每天 {hour:02d}:{minute:02d} 推送到本群。"

    async def _disable(self, event: AstrMessageEvent) -> str:
        origin = event.unified_msg_origin
        subs = await self.subscriptions()
        if origin not in subs:
            return "ℹ️ 本群没有开启每日播报。"
        await self._put(KV_SUBS, [item for item in subs if item != origin])
        return "✅ 已关闭本群的每日播报。"

    async def _status(self, event: AstrMessageEvent) -> str:
        subs = await self.subscriptions()
        hour, minute = self._send_time()
        rows = await self.activities()
        hidden = await self.hidden_ids()
        active = [row for row in rows if str(row.get("id")) not in hidden]
        last = await self._get(KV_LAST_DATE, "")
        lines = [
            "📅 每日播报状态",
            f"本群：{'已开启' if event.unified_msg_origin in subs else '未开启'}",
            f"推送时间：每天 {hour:02d}:{minute:02d}",
            f"订阅群数：{len(subs)}",
            f"活动库：{len(active)} 个在播（共 {len(rows)} 条记录）",
            f"上次播报：{last or '尚未播报'}",
        ]
        return "\n".join(lines)

    async def _list(self) -> str:
        rows = await self.activities()
        hidden = await self.hidden_ids()
        if not rows:
            return "📭 活动库还是空的，等下次识别到活动就有了。"
        lines = ["📋 活动库（/ff14 daily del <编号> 可停止播报）"]
        for row in rows:
            mark = "（已停止）" if str(row.get("id")) in hidden else ""
            end = str(row.get("end") or "时间待定")
            lines.append(
                f"{row.get('id')} {row.get('emoji', '')}{row.get('short') or row.get('name')} · {end}{mark}",
            )
        return "\n".join(lines)

    async def _delete(self, argument: str) -> str:
        target = argument.strip()
        if not target:
            return "用法：/ff14 daily del <编号>，比如 /ff14 daily del 0003"
        if target.isdigit():
            target = target.zfill(4)
        rows = await self.activities()
        match = next((row for row in rows if str(row.get("id")) == target), None)
        if not match:
            return f"❌ 没有找到编号 {target} 的活动。"
        hidden = await self.hidden_ids()
        hidden.add(target)
        await self._put(KV_HIDDEN, sorted(hidden))
        name = match.get("short") or match.get("name")
        return f"✅ 已停止播报 {target}「{name}」，之后不会再出现在列表里。"

    # ---------------------------------------------------------------- 测试

    async def _test(self, event: AstrMessageEvent, argument: str) -> str:
        mode = (argument or "today").strip()
        today = datetime.now(CHINA_TZ).date()
        force_all = False
        simulated_now: datetime | None = None

        explicit = self._parse_target_date(mode)
        if explicit is not None:
            target = explicit
            simulated_now = datetime.combine(
                target - timedelta(days=1),
                time(22, 30),
                tzinfo=CHINA_TZ,
            )
        elif mode.casefold() in ("weekend", "周六", "周末"):
            target = self._next_weekday(today, 5)
        elif mode.casefold() in ("week", "monday", "周一"):
            target = self._next_weekday(today, 0)
        elif mode.casefold() in ("all", "全部"):
            target = self._next_weekday(today, 5)
            force_all = True
        elif mode.casefold() in ("today", "今日", ""):
            target = today + timedelta(days=1)
        else:
            return (
                "❌ 没看懂这个测试条件。可以用：today / weekend / week / all，"
                "或者直接写日期，比如 20270218 或 2027-02-18。"
            )

        try:
            await self.sync_activities(force=True)
        except Exception:
            logger.warning("每日播报：测试前同步活动失败", exc_info=True)

        text = await self.compose(
            target,
            event.unified_msg_origin,
            force_all=force_all,
            now=simulated_now,
        )
        await event.send(MessageChain().message(text))
        return f"🧪 已按 {target.isoformat()} 生成测试播报（不会写入播报记录）。"

    @staticmethod
    def _parse_target_date(value: str) -> date | None:
        text = (value or "").strip()
        if not text:
            return None
        for fmt in ("%Y%m%d", "%Y-%m-%d", "%Y/%m/%d"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                continue
        return None

    @staticmethod
    def _next_weekday(today: date, weekday: int) -> date:
        delta = (weekday - today.weekday()) % 7 or 7
        return today + timedelta(days=delta)

    # ---------------------------------------------------------------- 定时

    async def tick(self) -> None:
        now = datetime.now(CHINA_TZ)
        hour, minute = self._send_time()
        if now.hour != hour or now.minute != minute:
            return
        today_key = now.date().isoformat()
        if await self._get(KV_LAST_DATE, "") == today_key:
            return
        await self._put(KV_LAST_DATE, today_key)

        subs = await self.subscriptions()
        if not subs:
            return
        try:
            await self.sync_activities()
        except Exception:
            logger.warning("每日播报：同步活动失败", exc_info=True)
        target = now.date() + timedelta(days=1)
        for origin in subs:
            try:
                text = await self.compose(target, origin)
                await self.plugin.context.send_message(origin, MessageChain().message(text))
            except Exception:
                logger.warning("每日播报发送失败：%s", origin, exc_info=True)

    # ---------------------------------------------------------------- 组装

    async def compose(
        self,
        tomorrow: date,
        umo: str,
        force_all: bool = False,
        now: datetime | None = None,
    ) -> str:
        current = now or datetime.now(CHINA_TZ)
        weekend = tomorrow.weekday() >= 5
        facts = await self._collect_facts(tomorrow, force_all, current)
        opening = await self._opening(tomorrow, weekend, umo)

        blocks = [
            "⏰️博洛的每日播报⏰️",
            "",
            opening,
            "",
        ]
        if facts["key"]:
            blocks.append("📌 明日关键 📌")
            blocks.extend(f"· {line}" for line in facts["key"])
            blocks.append("")

        blocks.append("⚔️ 明日纷争前线 ⚔️")
        blocks.append(f"【{facts['frontline']}】")
        blocks.append("")

        acts = facts.get("activities") or {}
        if acts.get("upcoming"):
            blocks.append("🕒 活动预告 🕒")
            blocks.extend(acts["upcoming"])
            blocks.append("")
        if acts.get("ongoing"):
            blocks.append("🎉 活动倒计时 🎉")
            blocks.extend(acts["ongoing"])
            blocks.append("")

        if facts["version"]:
            blocks.append(facts["version"])
        return "\n".join(blocks).strip()

    async def _collect_facts(
        self,
        tomorrow: date,
        force_all: bool,
        now: datetime,
    ) -> dict[str, Any]:
        key: list[str] = []
        try:
            key.extend(await self._maintenance_lines(tomorrow, now))
        except Exception:
            logger.warning("每日播报：维护信息获取失败", exc_info=True)
        try:
            key.extend(await self._live_lines(tomorrow, now))
        except Exception:
            logger.warning("每日播报：直播信息获取失败", exc_info=True)
        key.extend(await self._ending_lines(tomorrow, now))
        house = getattr(self.plugin, "house", None)
        if house is not None:
            try:
                pause_line = await house.broadcast_line()
            except Exception:
                pause_line = ""
            if pause_line:
                key.append(pause_line)
        if tomorrow.weekday() == 0:
            key.append("本周的周常要结束了哦，没做完的明天记得做！")

        activities = await self._activity_lines(now)
        if force_all:
            key = [
                "明天 14:00 到 18:00 全区维护，记得先把自动更新挂上。",
                "明天 19:30 有官方直播，直播间：https://live.bilibili.com/5225/",
                "「示例活动」明天最后一天啦，没做的一定要做。",
            ]
            activities = {
                "ongoing": [
                    "【🎉示例活动·测试用活动🎉】 26年12月1日23时结束 · 倒计时2天",
                ],
                "upcoming": [
                    "【🎄示例预告·测试用活动🎄】 26年12月20日16时开始 · 还有9天",
                ],
            }

        return {
            "key": list(dict.fromkeys(key)),
            "frontline": self._frontline_label(tomorrow),
            "activities": activities,
            "version": self._version_line(tomorrow),
        }

    # ---------------------------------------------------------------- A 段

    async def _opening(self, tomorrow: date, weekend: bool, umo: str) -> str:
        today = datetime.now(CHINA_TZ).date()
        seed = STYLE_SEEDS[(tomorrow.toordinal() + today.toordinal()) % len(STYLE_SEEDS)]
        persona = await self._persona_prompt(umo)
        prompt = A_PROMPT.format(
            persona=persona,
            today_text=f"{today.month} 月 {today.day} 日，{WEEKDAYS[today.weekday()]}",
            tomorrow_text=f"{tomorrow.month} 月 {tomorrow.day} 日，{WEEKDAYS[tomorrow.weekday()]}",
            mood=self._mood_text(today, tomorrow),
            seed=seed,
        )
        text = await self._ask_model(umo, prompt)
        lines = [_tidy(line.strip()) for line in (text or "").splitlines() if line.strip()]
        if len(lines) >= 3:
            return "\n".join(lines[:3])
        return self._fallback_opening(tomorrow, weekend)

    @staticmethod
    def _mood_text(today: date, tomorrow: date) -> str:
        """按“今天处在哪一天”给收尾定节奏，避免周六还说周末就在眼前。"""

        weekday = today.weekday()  # 0=周一
        if weekday == 4:
            return "今天是周五，明天就进周末了，可以表达“周末就在眼前”“再撑一下就到周末”。"
        if weekday == 5:
            return (
                "今天是周六，已经在周末里了，"
                "不要说“周末就在眼前”；可以说周末正当时、明天还能再松快一天。"
            )
        if weekday == 6:
            return (
                "今天是周日，明天要回到工作或学习，"
                "语气可以温和地收个尾，但不要说教、不要催人早睡。"
            )
        return "今天是工作日，可以给一句轻快的打气，别用力过猛。"

    def _fallback_opening(self, tomorrow: date, weekend: bool) -> str:
        close = "明天不用赶时间，慢慢来就好。" if weekend else "明天也按自己的节奏来就好。"
        return (
            f"晚上好呀各位，今天的冒险还顺利吗？\n"
            f"明天是 {tomorrow.month} 月 {tomorrow.day} 日，{WEEKDAYS[tomorrow.weekday()]}。\n"
            f"{close}"
        )

    async def _persona_prompt(self, umo: str) -> str:
        try:
            manager = getattr(self.plugin.context, "persona_manager", None)
            if manager is None:
                return "你是一个友善的群聊助手。"
            persona = await manager.get_default_persona_v3(umo)
            if isinstance(persona, dict):
                return str(persona.get("prompt") or "") or "你是一个友善的群聊助手。"
            return str(getattr(persona, "prompt", "") or "") or "你是一个友善的群聊助手。"
        except Exception:
            logger.warning("每日播报：读取人设失败，使用中性提示词", exc_info=True)
            return "你是一个友善的群聊助手。"

    # ---------------------------------------------------------------- B 段

    async def _recent_cn_news(self) -> list[dict[str, Any]]:
        async with create_http_client(self.config, timeout=20.0) as client:
            response = await client.get(
                NEWS_LIST_URL,
                params={
                    "gameCode": "ff",
                    "CategoryCode": NEWS_CATEGORY_CODES,
                    "pageIndex": 0,
                    "pageSize": 30,
                },
            )
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("Data") or []
        items = []
        for raw in rows:
            if not isinstance(raw, dict) or raw.get("Id") is None:
                continue
            items.append(
                {
                    "id": raw.get("Id"),
                    "title": str(raw.get("Title") or ""),
                    "summary": str(raw.get("Summary") or ""),
                    "date": str(raw.get("PublishDate") or ""),
                },
            )
        return items

    async def _detail_text(self, news_id: Any) -> str:
        try:
            async with create_http_client(self.config, timeout=20.0) as client:
                response = await client.get(
                    NEWS_DETAIL_URL,
                    params={"gameCode": "ff", "id": int(news_id)},
                )
                response.raise_for_status()
                payload = response.json()
        except Exception:
            return ""
        content = str((payload.get("Data") or {}).get("Content") or "")
        content = re.sub(
            r"<(style|script)[^>]*>.*?</\1>",
            " ",
            content,
            flags=re.IGNORECASE | re.DOTALL,
        )
        text = re.sub(r"<[^>]+>", "", content).replace("&nbsp;", " ")
        return re.sub(r"\s+", " ", text).strip()

    async def _maintenance_lines(
        self,
        tomorrow: date,
        now: datetime | None = None,
    ) -> list[str]:
        current = now or datetime.now(CHINA_TZ)
        items = await self._recent_cn_news()
        lines = []
        for item in items[:12]:
            if "维护" not in item["title"]:
                continue
            detail = await self._detail_text(item["id"])
            start, end = self.plugin.ffxiv.parse_maintenance_time(
                f"{item['title']} {detail}",
                current,
            )
            if not start or not end or end < current:
                continue
            if start.date() == tomorrow:
                lines.append(self._format_maintenance_start(start, end))
                break
            if start <= current < end:
                lines.append(self._format_maintenance_ongoing(end))
                break
        return lines

    @staticmethod
    def _format_maintenance_start(start: datetime, end: datetime) -> str:
        if end.date() == start.date():
            return f"明天 {start:%H:%M} 到 {end:%H:%M} 全区维护，记得先把自动更新挂上。"
        hours = max(int((end - start).total_seconds() // 3600), 1)
        return (
            f"明天 {start:%H:%M} 起全区维护，持续到 {end.month} 月 {end.day} 日 "
            f"{end:%H:%M}（约 {hours} 小时），记得先把自动更新挂上。"
        )

    @staticmethod
    def _format_maintenance_ongoing(end: datetime) -> str:
        return (
            f"服务器还在维护中，预计 {end.month} 月 {end.day} 日 {end:%H:%M} 结束。"
        )

    async def _live_lines(self, tomorrow: date, now: datetime | None = None) -> list[str]:
        current = now or datetime.now(CHINA_TZ)
        items = await self._recent_cn_news()
        candidates = items[:30]
        semaphore = asyncio.Semaphore(6)

        async def get_detail(item_id: Any) -> str:
            async with semaphore:
                return await self._detail_text(item_id)

        details = await asyncio.gather(
            *(get_detail(item["id"]) for item in candidates),
        )
        lines: list[str] = []
        seen: set[str] = set()
        for item, detail in zip(candidates, details, strict=True):
            title = item["title"]
            folded_title = title.casefold()
            title_hit = any(word in folded_title for word in LIVE_TITLE_KEYWORDS)
            live_link = self._find_live_url(detail)
            if not title_hit and not live_link:
                continue
            starts = self._broadcast_times(
                f"{title} {item['summary']} {detail}",
                current,
            )
            if not starts:
                start, _ = self.plugin.ffxiv.parse_maintenance_time(
                    f"{title} {item['summary']}",
                    current,
                )
                if start:
                    starts = [start]
            strong_title = any(
                word in folded_title
                for word in ("直播", "转播", "生放送", "制作人来信")
            )
            uncertain = (
                not strong_title
                or not starts
                or any(word in title for word in LIVE_UNCERTAIN_KEYWORDS)
            )
            if uncertain:
                verdict = await self._classify_live(
                    title,
                    item["summary"],
                    detail,
                )
                if isinstance(verdict.get("is_live"), bool) and not verdict["is_live"]:
                    continue
                if not starts:
                    for value in verdict.get("times") or []:
                        start = self._parse_time(value)
                        if start:
                            starts.append(start)
                    starts = sorted(set(starts))
            live_url = live_link or "https://live.bilibili.com/5225/"
            for start in starts:
                if start.date() != tomorrow:
                    continue
                line = f"明天 {start:%H:%M} 有官方直播，直播间：{live_url}"
                if line not in seen:
                    seen.add(line)
                    lines.append(line)
        return lines

    async def _classify_live(
        self,
        title: str,
        summary: str,
        content: str,
    ) -> dict[str, Any]:
        prompt = LIVE_CLASSIFY_PROMPT.format(
            title=title,
            summary=summary,
            content=content[:1200],
        )
        text = await self._ask_model("", prompt)
        return self._parse_json(text) or {}

    @staticmethod
    def _broadcast_times(text: str, now: datetime) -> list[datetime]:
        """从新闻正文里解析「2027年1月8日 18:00」这类直播时间。"""

        pattern = re.compile(
            r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日"
            r"[^\d\n]{0,24}?(\d{1,2})\s*[:：]\s*(\d{2})",
        )
        found: set[datetime] = set()
        for match in pattern.finditer(text):
            year_text, month_text, day_text, hour_text, minute_text = match.groups()
            try:
                year = int(year_text) if year_text else now.year
                month = int(month_text)
                day = int(day_text)
                hour = int(hour_text)
                minute = int(minute_text)
                start = datetime(year, month, day, hour, minute, tzinfo=CHINA_TZ)
            except ValueError:
                continue
            if not year_text:
                if start < now - timedelta(days=180):
                    try:
                        start = start.replace(year=now.year + 1)
                    except ValueError:
                        continue
                elif start > now + timedelta(days=180):
                    try:
                        start = start.replace(year=now.year - 1)
                    except ValueError:
                        continue
            found.add(start)
        return sorted(found)

    @staticmethod
    def _find_live_url(detail: str) -> str:
        match = re.search(r"https?://live\.bilibili\.com/\d+", detail or "")
        return match.group(0).rstrip("/") + "/" if match else ""

    @classmethod
    def _broadcast_url(cls, detail: str) -> str:
        return cls._find_live_url(detail) or "https://live.bilibili.com/5225/"

    async def _ending_lines(self, tomorrow: date, now: datetime | None = None) -> list[str]:
        current = now or datetime.now(CHINA_TZ)
        rows = await self.activities()
        hidden = await self.hidden_ids()
        lines = []
        for row in rows:
            if str(row.get("id")) in hidden:
                continue
            start = self._parse_time(row.get("start"))
            end = self._parse_time(row.get("end"))
            if not end or end <= current:
                continue
            # 要求结束时间 >= 明天 21:30，保证对方还剩下一个完整白天
            threshold = datetime.combine(tomorrow, time(21, 30), tzinfo=CHINA_TZ)
            if end < threshold or end.date() > tomorrow + timedelta(days=1):
                continue
            name = row.get("short") or row.get("name")
            if end.date() == tomorrow:
                lines.append(f"「{name}」明天最后一天啦，没做的一定要做。")
            elif start and start > current:
                # 明天才开始的活动还谈不上“马上要结束”，只放到活动预告里。
                continue
            else:
                lines.append(f"「{name}」马上要结束啦，今晚抽空做完！")
        return lines

    # ---------------------------------------------------------------- C 段

    def _frontline_label(self, tomorrow: date) -> str:
        target = datetime.combine(tomorrow, time(12, 0), tzinfo=CHINA_TZ)
        entry = self.plugin.pvp.current_frontline(target)
        emoji, short = FRONTLINE_STYLE.get(entry.map_id, ("⚔️", "纷争"))
        return f"{emoji}{short}·{entry.name}"

    async def _activity_lines(self, now: datetime | None = None) -> dict[str, list[str]]:
        rows = await self.activities()
        hidden = await self.hidden_ids()
        current = now or datetime.now(CHINA_TZ)
        ongoing: list[tuple[datetime, str]] = []
        upcoming: list[tuple[datetime, str]] = []
        for row in rows:
            if str(row.get("id")) in hidden:
                continue
            end = self._parse_time(row.get("end"))
            if not end or end <= current:
                continue
            start = self._parse_time(row.get("start"))
            emoji = str(row.get("emoji") or "🎉")
            short = str(row.get("short") or row.get("name") or "活动")
            name = str(row.get("name") or short)
            head = f"【{emoji}{short}·{name}{emoji}】"
            # 预告：开始时间还没到，不能按“结束倒计时”算。
            if start and start > current:
                upcoming.append(
                    (
                        start,
                        f"{head} {start:%y年%m月%d日%H}时开始 · 还有{self._days_until(start, current)}天",
                    )
                )
                continue
            ongoing.append(
                (
                    end,
                    f"{head} {end:%y年%m月%d日%H}时结束 · {self._countdown(end, current)}",
                )
            )
        ongoing.sort(key=lambda pair: pair[0])
        upcoming.sort(key=lambda pair: pair[0])
        return {
            "ongoing": [line for _, line in ongoing],
            "upcoming": [line for _, line in upcoming],
        }

    @staticmethod
    def _days_until(target: datetime, now: datetime) -> int:
        return max(int((target - now).total_seconds() // 86400), 1)

    @staticmethod
    def _countdown(end: datetime, now: datetime) -> str:
        seconds = (end - now).total_seconds()
        if seconds < 24 * 3600:
            return f"最后 {max(int(seconds // 3600), 1)} 小时"
        return f"倒计时{int(seconds // 86400)}天"

    # ---------------------------------------------------------------- D 段

    def _version_line(self, tomorrow: date) -> str:
        for row in self.versions():
            try:
                release = date.fromisoformat(row["date"])
            except ValueError:
                continue
            days = (release - tomorrow).days
            if days <= 0:
                continue
            title = f"【{row['title']}】" if row["title"] else ""
            return f"❄️{row['name']}版本{title}还有 {days} 天❄️"
        return ""

    # ------------------------------------------------------------ 活动识别

    async def sync_activities(self, force: bool = False) -> int:
        """扫描最近的国服公告，把还没入库的活动补进来。"""

        today_key = datetime.now(CHINA_TZ).date().isoformat()
        if not force and await self._get(KV_ACT_SYNC, "") == today_key:
            return 0
        await self._put(KV_ACT_SYNC, today_key)

        rows = await self.activities()
        known = {str(row.get("name") or "") for row in rows}
        added = 0
        try:
            news = await self._recent_cn_news()
        except Exception:
            logger.warning("活动同步：拉取新闻失败", exc_info=True)
            return 0

        for raw in news[:20]:
            title = raw["title"]
            if not title or title in known:
                continue
            merged = f"{title} {raw['summary']}"
            if not any(
                word in merged
                for word in ("活动", "联动", "收集", "庆典", "祭", "优惠", "折扣", "限时")
            ):
                continue
            before = len(await self.activities())
            await self.register_from_news(
                SimpleNamespace(
                    source="cn",
                    title=title,
                    summary=raw["summary"],
                    item_id=f"cn:{raw['id']}",
                    url=f"https://ff.web.sdo.com/web8/index.html#/newstab/newscont/{raw['id']}",
                ),
            )
            if len(await self.activities()) > before:
                added += 1
                known.add(title)
            if added >= 5:
                break
        if added:
            logger.info("活动同步：新增 %d 个活动", added)
        return added

    async def register_from_news(self, item: Any) -> None:
        """新闻推送成功后调用：判断是不是活动，是就入库。"""

        if getattr(item, "source", "") != "cn":
            return
        title = str(getattr(item, "title", "") or "")
        summary = str(getattr(item, "summary", "") or "")
        merged = f"{title} {summary}"
        if not any(
            word in merged
            for word in ("活动", "联动", "收集", "庆典", "祭", "优惠", "折扣", "限时")
        ):
            return

        rows = await self.activities()
        if any(str(row.get("name")) == title for row in rows):
            return

        news_id = str(getattr(item, "item_id", "")).split(":", 1)[-1]
        content = await self._detail_text(news_id)
        prompt = ACTIVITY_PROMPT.format(
            title=title,
            summary=summary,
            content=content[:1200],
        )
        text = await self._ask_model("", prompt)
        data = self._parse_json(text)
        if not data or not data.get("is_event"):
            return
        end = self._parse_time(data.get("end"))
        if not end:
            return
        start = self._parse_time(data.get("start"))
        next_id = f"{len(rows) + 1:04d}"
        rows.append(
            {
                "id": next_id,
                "name": title,
                "short": str(data.get("short") or title[:6]),
                "emoji": str(data.get("emoji") or "🎉"),
                "start": start.isoformat() if start else "",
                "end": end.isoformat(),
                "url": str(getattr(item, "url", "") or ""),
                "added_at": datetime.now(CHINA_TZ).isoformat(timespec="seconds"),
            },
        )
        await self._put(KV_ACTIVITIES, rows)
        logger.info("每日播报：登记活动 %s %s", next_id, title)

    @staticmethod
    def _parse_json(text: str) -> dict[str, Any] | None:
        if not text:
            return None
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _parse_time(value: Any) -> datetime | None:
        text = str(value or "").strip()
        if not text:
            return None
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, fmt)
            except ValueError:
                continue
            return parsed.replace(tzinfo=CHINA_TZ)
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=CHINA_TZ)

    # ---------------------------------------------------------------- 模型

    async def _ask_model(self, umo: str, prompt: str) -> str:
        provider = None
        try:
            if umo:
                provider = await self.plugin.context.get_using_provider_async(umo)
        except Exception:
            provider = None
        if provider is None:
            try:
                provider = await self.plugin.context.get_using_provider_async(None)
            except Exception:
                provider = None
        if provider is None:
            return ""
        try:
            response = await provider.text_chat(
                prompt=prompt,
                system_prompt="你是一个严谨的播报助手，只输出要求的内容。",
            )
        except Exception:
            logger.warning("每日播报：模型调用失败", exc_info=True)
            return ""
        return str(getattr(response, "completion_text", "") or "").strip()
