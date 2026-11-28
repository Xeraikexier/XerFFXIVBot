"""睡前故事：每天让模型续写一集，转成语音发到群里。"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid as uuid_lib
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain

from .ffxiv import CHINA_TZ
from .http import create_http_client

KV_SUBS = "story_subscriptions"
KV_STATE = "story_state"
KV_LAST = "story_last_date"
KV_FEEDBACK = "story_feedback"

DEFAULT_MODEL = "cosyvoice-v3.5-plus"
DEFAULT_VOICES = {
    "A": "cosyvoice-v3.5-plus-bailian-f82afc475d0f43058a85918762e3b037",
    "B": "cosyvoice-v3.5-plus-bailian-48baae2ba0bc41bab336418162e084e2",
    "C": "cosyvoice-v3.5-plus-bailian-79ad434a9ab3420d8cdb8170b1af85c1",
}

STYLES = (
    "轻松的冒险",
    "温馨的日常",
    "带一点悬念的探索",
    "有笑点的奇遇",
    "安静的旅行见闻",
    "小小的谜题与解谜",
)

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


def _tune_punctuation(text: str) -> str:
    """整理标点，让 TTS 的停顿自然一些（CosyVoice 主要靠标点断句）。"""

    value = text
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"[，,]{2,}", "，", value)
    value = re.sub(r"[。.]{2,}", "。", value)
    value = re.sub(r"[！!]{2,}", "！", value)
    value = re.sub(r"[？?]{2,}", "？", value)
    value = value.replace("；", "。").replace(";", "。").replace("——", "，")

    def add_break(match: re.Match[str]) -> str:
        sentence = match.group(0)
        if len(sentence) <= 45 or "，" in sentence:
            return sentence
        for index in range(len(sentence) // 2, 10, -1):
            if sentence[index] in "的了着过":
                return sentence[: index + 1] + "，" + sentence[index + 1 :]
        return sentence

    value = re.sub(r"[^。！？\n]+", add_break, value)
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    return "\n".join(lines)

PROMPT = """【叙述者人设】
{persona}

你是群里的讲故事的人。这个人设**只用于开场打招呼和结尾道晚安**，
不要把它代入故事：故事里没有你，也不要让主角使用你的职业、身份或口头禅。

【故事本体】
一集连续的睡前故事，第三人称叙述，主角是下面这位男性拉拉菲尔冒险者，不是你。

【硬性要求】
1. 直接输出故事正文，不要 JSON、不要标题、不要列表、不要 Markdown。
2. 开头用你（叙述者）的口吻向群里的各位打招呼，再用一两句话回顾上一回讲到哪；如果【最近三集】显示没有前情，就直接开场，绝对不要编造。
3. 进入故事后改用第三人称讲述，不要出现“我”作为主角，也不要把叙述者写进故事。
4. 中间要把这一集讲完整：有起因、经过和收束，不能写到一半停住。
5. 结尾回到叙述者口吻，自然收尾并祝大家晚安好梦。
6. 全文 900～1100 字，段落之间换行；不要出现“第一集”“上集回顾”之类字样。
7. 不要用儿化音；不要说教或催人睡觉（结尾的晚安祝福除外）。
8. 最后单独一行写「摘要：」，后面接不超过 120 字的剧情摘要，方便下一集接上。
9. 主角是一位拉拉菲尔族**男性**冒险者，全名 {name}，正文里只用简称“{short_name}”，代词一律用“他”。
   名字要符合拉拉菲尔族男性命名习惯（名与姓同位押韵），用字古朴，不要出现现代人名用字。
10. 睡前故事，避免恐怖、血腥和过度紧张的内容。
11. 每一集都要有实际推进：发生一件事、做一个决定、或解决一个麻烦；不要用捡东西、采药、赶路这类日常桥段凑字数，同类桥段不得与最近三集重复。

【系列圣经】
{bible}
【最近三集】
{recent}
【本季进度】第 {season} 季 · 第 {ep_in_season}/{season_total} 集
【本集收尾要求】{season_hint}
【本次风格】{style}
【听众反馈】{feedback}
【写作偏好】{extra}
【偏好强度】{strength}
【世界观参考】{lore}
{override_block}"""

MEMORY_PROMPT = """你在维护一部长篇连载故事的设定档案。下面是已有的档案和刚写完的一集正文。

只输出 JSON，不要解释，不要代码块：
{{"summary": "本集剧情，不超过 120 字",
"characters": [{{"name": "角色名", "note": "一句话身份或关系"}}],
"places": ["本集出现的重要地点"],
"threads": ["尚未解决的线索或伏笔"],
"resolved": ["本集已经回收的线索"],
"goal": "主角当前的主线目标，不超过 40 字"}}

规则：
- characters 只收本集出现且值得记住的角色，最多 8 个，包括主角；已在档案里的沿用原名，不要改名。
- places 最多 6 个；threads 最多 6 条，已经解释清楚的移出 threads、放进 resolved。
- 不要编造档案里没有、正文里也没出现的内容。

【已有档案】
{bible}

【本集正文】
{text}
"""


class StoryService:
    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    # ------------------------------------------------------------------ 配置

    @property
    def config(self) -> Any:
        return self.plugin.config

    def section(self) -> dict[str, Any]:
        value = self.config.get("story_push")
        return value if isinstance(value, dict) else {}

    def enabled(self) -> bool:
        return bool(self.section().get("enabled", True))

    def api_key(self) -> str:
        return str(self.section().get("api_key") or "").strip()

    def model(self) -> str:
        return str(self.section().get("model") or DEFAULT_MODEL).strip()

    def voices(self) -> dict[str, str]:
        result = dict(DEFAULT_VOICES)
        for label in ("A", "B", "C"):
            value = str(self.section().get(f"voice_{label.lower()}") or "").strip()
            if value:
                result[label] = value
        return result

    def voice(self) -> str:
        label = str(self.section().get("default_voice") or "A").strip().upper()
        return self.voices().get(label, DEFAULT_VOICES["A"])

    def send_time(self) -> tuple[int, int]:
        hour = int(self.section().get("hour", 23) or 23)
        minute = int(self.section().get("minute", 0) or 0)
        return min(max(hour, 0), 23), min(max(minute, 0), 59)

    def episodes_per_season(self) -> int:
        try:
            value = int(self.section().get("episodes_per_season", 10))
        except (TypeError, ValueError):
            value = 10
        return min(max(value, 3), 60)

    @staticmethod
    def _season_hint(ep_in_season: int, season_total: int, season: int) -> str:
        if season_total <= 1:
            return "这一集就是全部：把故事完整收束，给一个完整的结局。"
        if ep_in_season == 1 and season <= 1:
            return (
                "这是整个系列的第一集：没有任何前情，打招呼后直接开场，"
                "不要编造上一季、上一回或过去发生过什么。"
            )
        if ep_in_season == 1:
            return (
                "本季第一集：先用一两句话回顾上一季的结尾，再开启这一季的新线索，"
                "结尾留一个小悬念。"
            )
        if ep_in_season == season_total:
            return (
                "这是本季最后一集：收束本季的主要线索，给一个阶段性的结局，"
                "最后留一句下一季的引子，让大家有期待。"
            )
        return "按日常节奏推进剧情，结尾留一个小悬念即可。"

    @staticmethod
    def _recent_text(recent: list[Any]) -> str:
        lines = []
        for row in recent[-3:]:
            if not isinstance(row, dict):
                continue
            lines.append(f"- 第 {row.get('episode')} 集：{row.get('summary')}")
        return "\n".join(lines) or "（这是第一集，没有前情。）"

    @staticmethod
    def _bible_text(bible: dict[str, Any], name: str = "", short_name: str = "") -> str:
        lines: list[str] = []
        if name:
            lines.append(f"主角：{name}（故事里叫“{short_name or name}”，男性拉拉菲尔族）")
        goal = str(bible.get("goal") or "").strip()
        if goal:
            lines.append(f"主线目标：{goal}")
        characters = [c for c in bible.get("characters") or [] if isinstance(c, dict)]
        if characters:
            lines.append(
                "角色："
                + "；".join(
                    f"{c.get('name')}（{c.get('note') or '相关人物'}）" for c in characters[:8]
                ),
            )
        places = [str(item) for item in bible.get("places") or [] if item]
        if places:
            lines.append("地点：" + "、".join(places[:6]))
        threads = [str(item) for item in bible.get("threads") or [] if item]
        if threads:
            lines.append("未解线索：" + "；".join(threads[:6]))
        return "\n".join(lines) or "（暂无档案，这是第一集。）"

    async def _remember(
        self,
        umo: str,
        text: str,
        bible: dict[str, Any],
        recent: list[Any],
        recap: str,
        episode: int,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """生成后更新系列档案：角色、地点、伏笔、主线目标。"""

        history = [row for row in recent if isinstance(row, dict)][-2:]
        history.append({"episode": episode, "summary": recap[:160]})
        history = history[-3:]

        prompt = MEMORY_PROMPT.format(
            bible=self._bible_text(bible),
            text=text[:2500],
        )
        raw = await self._ask_model(umo, prompt)
        data = self._parse_json(raw)
        if not data:
            return bible, history

        merged = dict(bible)
        characters = [c for c in merged.get("characters") or [] if isinstance(c, dict)]
        known = {str(c.get("name")) for c in characters}
        for row in data.get("characters") or []:
            if not isinstance(row, dict):
                continue
            char_name = str(row.get("name") or "").strip()
            if not char_name or char_name in known:
                continue
            characters.append({"name": char_name, "note": str(row.get("note") or "")[:40]})
            known.add(char_name)
        merged["characters"] = characters[:8]

        places = [str(item) for item in merged.get("places") or [] if item]
        for item in data.get("places") or []:
            item = str(item).strip()
            if item and item not in places:
                places.append(item)
        merged["places"] = places[:6]

        threads = [str(item) for item in merged.get("threads") or [] if item]
        resolved = {str(item) for item in data.get("resolved") or []}
        threads = [item for item in threads if item not in resolved]
        for item in data.get("threads") or []:
            item = str(item).strip()
            if item and item not in threads:
                threads.append(item)
        merged["threads"] = threads[:6]

        goal = str(data.get("goal") or "").strip()
        if goal:
            merged["goal"] = goal[:60]
        return merged, history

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

    def override_block(self) -> str:
        """三份「最高优先级补充」，各自独立开关，按顺序拼到提示词最后。"""

        section = self.section()
        blocks: list[str] = []
        for index in range(1, 4):
            enabled = bool(section.get(f"override_{index}_enabled", True))
            if not enabled:
                continue
            text = str(section.get(f"override_{index}") or "").strip()
            if index == 1 and not text:
                # 兼容旧配置项 override_prompt
                text = str(section.get("override_prompt") or "").strip()
            if not text:
                continue
            blocks.append(
                f"##最高优先级补充（{index}）\n{text}",
            )
        if not blocks:
            return ""
        return (
            "\n"
            + "\n\n".join(blocks)
            + "\n（以上内容优先级最高；若与前文任何要求冲突，以此为准。）\n"
        )

    def punctuation_tuning(self) -> bool:
        return bool(self.section().get("punctuation_tuning", True))

    def _strength_text(self) -> str:
        value = str(self.section().get("focus_strength") or "medium").casefold()
        mapping = {
            "light": "轻：点到为止，约占全文 15%，不能影响主线推进。",
            "medium": "中：适度体现，约占全文 30%，故事推进和结尾必须完整。",
            "heavy": "重：明显体现，约占全文 45%，但不能牺牲主线与结尾。",
        }
        return mapping.get(value, mapping["medium"])

    @staticmethod
    def _split_summary(text: str) -> tuple[str, str]:
        """取出末尾的「摘要：」行，返回正文和摘要。"""

        if not text:
            return "", ""
        lines = text.splitlines()
        for index in range(len(lines) - 1, -1, -1):
            line = lines[index].strip()
            if line.startswith("摘要：") or line.startswith("摘要:"):
                summary = line.split("：", 1)[-1] if "：" in line else line.split(":", 1)[-1]
                body = "\n".join(lines[:index]).strip()
                return body, summary.strip()
        return text.strip(), ""

    def segment_count(self) -> int:
        try:
            value = int(self.section().get("segments_per_episode", 5))
        except (TypeError, ValueError):
            value = 5
        return min(max(value, 1), 8)

    def max_segment_chars(self) -> int:
        try:
            value = int(self.section().get("max_segment_chars", 330))
        except (TypeError, ValueError):
            value = 330
        return min(max(value, 120), 500)

    def rate(self) -> float:
        try:
            value = float(self.section().get("rate", 1.0))
        except (TypeError, ValueError):
            value = 1.0
        return min(max(value, 0.5), 2.0)

    def volume(self) -> int:
        try:
            value = int(self.section().get("volume", 50))
        except (TypeError, ValueError):
            value = 50
        return min(max(value, 0), 100)

    def cache_days(self) -> int:
        try:
            value = int(self.section().get("cache_days", 7))
        except (TypeError, ValueError):
            value = 7
        return min(max(value, 1), 30)

    def kb_names(self) -> list[str]:
        value = self.section().get("kb_names")
        if not isinstance(value, list):
            return []
        return [str(item) for item in value if str(item).strip()]

    # -------------------------------------------------------------------- KV

    async def _get(self, key: str, default: Any) -> Any:
        try:
            return await self.plugin.get_kv_data(key, default)
        except Exception:
            logger.warning("读取故事 KV 失败：%s", key, exc_info=True)
            return default

    async def _put(self, key: str, value: Any) -> None:
        try:
            await self.plugin.put_kv_data(key, value)
        except Exception:
            logger.warning("写入故事 KV 失败：%s", key, exc_info=True)

    async def subscriptions(self) -> list[str]:
        value = await self._get(KV_SUBS, [])
        return [str(item) for item in value if isinstance(item, str) and item] if isinstance(value, list) else []

    async def state(self) -> dict[str, Any]:
        value = await self._get(KV_STATE, {})
        return value if isinstance(value, dict) else {}

    # ---------------------------------------------------------------- 命令

    async def handle(self, event: AstrMessageEvent, action: str, argument: str) -> str:
        action = action.casefold()
        if action == "on":
            return await self._enable(event)
        if action == "off":
            return await self._disable(event)
        if action == "status":
            return await self._status(event)
        if action == "test":
            return await self._test(event, argument)
        if action == "fb":
            return await self._feedback(event, argument)
        return (
            "用法：/ff14 story on|off|status|fb <内容>"
            "｜test [text|text next|voice|merge|reset]"
        )

    async def _feedback(self, event: AstrMessageEvent, argument: str) -> str:
        text = argument.strip()
        lowered = text.casefold()
        if lowered in ("list", "列表"):
            return "📝 当前待用反馈：\n" + (await self.feedback_text() or "（暂无）")
        if lowered in ("clear", "清空"):
            await self._put(KV_FEEDBACK, [])
            return "🧹 已清空待用反馈。"
        if not text:
            return "用法：/ff14 story fb <想让下一集怎么改>｜fb list｜fb clear"
        # 测试阶段也允许提反馈，不再要求本群已开启睡前故事。
        text = text[:100]
        rows = await self._get(KV_FEEDBACK, [])
        rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
        qq = event.get_sender_id()
        rows = [row for row in rows if row.get("qq") != qq]
        rows.append(
            {
                "qq": qq,
                "text": text,
                "at": datetime.now(CHINA_TZ).isoformat(timespec="seconds"),
            },
        )
        await self._put(KV_FEEDBACK, rows[-10:])
        return "✅ 收到，下一集写作时会参考这条反馈。"

    async def feedback_text(self) -> str:
        rows = await self._get(KV_FEEDBACK, [])
        if not isinstance(rows, list):
            return ""
        lines = [
            f"- {row.get('text')}"
            for row in rows
            if isinstance(row, dict) and row.get("text")
        ]
        return "\n".join(lines[:8])

    async def _enable(self, event: AstrMessageEvent) -> str:
        if event.get_group_id() and not event.is_admin():
            return "❌ 本群开关睡前故事仅允许群管理员操作。"
        origin = event.unified_msg_origin
        subs = await self.subscriptions()
        if origin in subs:
            return "✅ 本群已经开启睡前故事。"
        subs.append(origin)
        await self._put(KV_SUBS, subs)
        hour, minute = self.send_time()
        return f"✅ 已开启睡前故事，每天 {hour:02d}:{minute:02d} 讲一集。"

    async def _disable(self, event: AstrMessageEvent) -> str:
        if event.get_group_id() and not event.is_admin():
            return "❌ 本群开关睡前故事仅允许群管理员操作。"
        origin = event.unified_msg_origin
        subs = await self.subscriptions()
        if origin not in subs:
            return "ℹ️ 本群没有开启睡前故事。"
        await self._put(KV_SUBS, [item for item in subs if item != origin])
        return "✅ 已关闭本群的睡前故事。"

    async def _status(self, event: AstrMessageEvent) -> str:
        subs = await self.subscriptions()
        state = await self.state()
        hour, minute = self.send_time()
        return "\n".join(
            [
                "🌙 睡前故事状态",
                f"本群：{'已开启' if event.unified_msg_origin in subs else '未开启'}",
                f"时间：每天 {hour:02d}:{minute:02d}",
                f"系列：{state.get('series') or '未开始'}",
                f"集数：{state.get('episode') or 0}",
                f"本季：第 {state.get('season') or 1} 季 · 第 {state.get('episode_in_season') or 0}/{self.episodes_per_season()} 集",
                f"主角：{state.get('name') or '未设定'}",
                f"TTS：{'已配置' if self.api_key() else '未配置 API Key'}",
            ],
        )

    async def _test(self, event: AstrMessageEvent, argument: str) -> str:
        if event.get_group_id() and not event.is_admin():
            return "❌ 测试仅允许群管理员操作。"
        mode = (argument or "").strip().casefold()
        umo = event.unified_msg_origin

        if mode == "reset":
            await self._put(KV_STATE, {})
            await self._put(KV_LAST, "")
            return "🧹 已清空故事系列进度，下一集会重新开始。"

        if mode == "voice":
            sample = "这是一段测试语音，用来确认音色和播放是否正常。"
            audio = await self.synthesize(sample)
            if not audio:
                return "❌ 语音合成失败，检查 API Key、音色 ID 和 dashscope 依赖。"
            from astrbot.api import message_components as Comp

            await event.send(MessageChain([Comp.Record(file=audio, url=audio)]))
            return "🧪 测试语音已发送。"

        advance = any(word in mode for word in ("next", "write", "推进"))
        clean_mode = (
            mode.replace("next", "")
            .replace("write", "")
            .replace("推进", "")
            .strip()
        )
        text_only = clean_mode in ("text", "preview", "预览", "文本")
        dry_run = text_only and not advance
        try:
            story = await self.compose(
                umo,
                dry_run=dry_run or clean_mode in ("merge", "合并"),
            )
        except Exception:
            logger.warning("睡前故事测试失败", exc_info=True)
            return "❌ 生成失败，看下插件日志。"

        if clean_mode in ("merge", "合并"):
            ok = await self._deliver_merged(umo, story)
            if ok:
                return "🧪 合并转发已发送，点开看看语音能不能播。"
            return "❌ 合并转发失败，看下插件日志（可能是平台不支持语音节点）。"

        if text_only:
            body = "\n\n".join(story["segments"])
            await event.send(MessageChain().message(f"🧪 第 {story['episode']} 集预览：\n\n{body}"))
            if advance:
                return f"🧪 第 {story['episode']} 集预览已发送，进度已推进到第 {story['episode']} 集。"
            return "🧪 文本预览已发送（未写进度、未合成语音）。"

        try:
            await self.deliver(umo, story)
        except Exception:
            logger.warning("睡前故事发送失败", exc_info=True)
            return "❌ 语音发送失败，看下插件日志。"
        return f"🧪 第 {story['episode']} 集已发送（已写入进度）。"

    # ---------------------------------------------------------------- 生成

    async def compose(self, umo: str, dry_run: bool = False) -> dict[str, Any]:
        state = await self.state()
        episode = int(state.get("episode") or 0) + 1
        season = int(state.get("season") or 1)
        season_total = self.episodes_per_season()
        ep_in_season = int(state.get("episode_in_season") or 0) + 1
        if ep_in_season > season_total:
            season += 1
            ep_in_season = 1
        season_hint = self._season_hint(ep_in_season, season_total, season)
        name = str(state.get("name") or "")
        short_name = str(state.get("short_name") or "")
        if not name:
            name, short_name = self._make_lalafell_name()
        style = STYLES[(episode - 1) % len(STYLES)]
        lore = await self._kb_context(style)
        feedback = await self.feedback_text()
        persona = await self._persona_prompt(umo)
        bible = state.get("bible") if isinstance(state.get("bible"), dict) else {}
        recent = state.get("recent") if isinstance(state.get("recent"), list) else []
        prompt = PROMPT.format(
            persona=persona,
            name=name,
            short_name=short_name,
            bible=self._bible_text(bible, name, short_name),
            recent=self._recent_text(recent),
            season=season,
            ep_in_season=ep_in_season,
            season_total=season_total,
            season_hint=season_hint,
            style=style,
            feedback=feedback or "（暂时没有）",
            extra=str(self.section().get("extra_style") or "").strip() or "（没有额外偏好）",
            strength=self._strength_text(),
            lore=lore or "（本次没有额外资料，按最终幻想14世界观常识来写。）",
            override_block=self.override_block(),
        )
        raw = await self._ask_model(umo, prompt)
        text, summary = self._split_summary(raw)
        text = _tidy(text.strip())
        if not text:
            raise ValueError("模型没有返回故事内容")
        if self.punctuation_tuning():
            text = _tune_punctuation(text)

        sentences = self._sentences(text)
        if not sentences:
            raise ValueError("故事内容为空")
        chunks = self._fixed_segments(sentences, self.segment_count(), self.max_segment_chars())
        recap = summary.strip() or chunks[-1][:120]
        if not dry_run:
            bible, recent = await self._remember(umo, text, bible, recent, recap, episode)
        logger.info(
            "睡前故事：第 %d 集，共 %d 段，长度 %s",
            episode,
            len(chunks),
            [len(chunk) for chunk in chunks],
        )

        if not dry_run:
            await self._put(
                KV_STATE,
                {
                    "name": name,
                    "short_name": short_name,
                    "episode": episode,
                    "season": season,
                    "episode_in_season": ep_in_season,
                    "recap": recap,
                    "bible": bible,
                    "recent": recent,
                    "series": state.get("series") or "拉拉菲尔的旅途",
                    "style": style,
                    "updated_at": datetime.now(CHINA_TZ).isoformat(timespec="seconds"),
                },
            )
            if feedback:
                await self._put(KV_FEEDBACK, [])
        return {
            "episode": episode,
            "segments": chunks,
        }

    @staticmethod
    def _make_lalafell_name() -> tuple[str, str]:
        """生成拉拉菲尔男性名字：姓与名押韵同位，故事里只用名前两个字。"""

        syllables = [
            "塔", "露", "姆", "帕", "波", "吉", "诺", "梅",
            "菲", "拉", "泰", "勒", "阿", "代", "库", "里",
        ]
        seed = int(time.time() * 1000) % 100000

        def pick(offset: int, step: int) -> str:
            return syllables[(seed // step + offset) % len(syllables)]

        tail = pick(0, 1) + pick(3, 3)
        given = pick(1, 5) + pick(4, 7) + tail
        family = pick(2, 11) + pick(5, 13) + tail
        return f"{given}·{family}", given[:2]

    @staticmethod
    def _sentences(text: str) -> list[str]:
        result: list[str] = []
        for block in text.split("\n"):
            block = block.strip()
            if not block:
                continue
            for sentence in re.findall(r"[^。！？!?…]*[。！？!?…]+|[^。！？!?…]+$", block):
                sentence = sentence.strip()
                if sentence:
                    result.append(sentence)
        return result

    @classmethod
    def _fixed_segments(
        cls,
        sentences: list[str],
        count: int,
        max_chars: int,
    ) -> list[str]:
        """把句子流切成固定条数，长度尽量接近。"""

        if not sentences:
            return []
        if len(sentences) <= count:
            return sentences

        chunks = cls._partition(sentences, count)
        longest = max((len(chunk) for chunk in chunks), default=0)
        if longest > max_chars:
            logger.warning(
                "睡前故事：单条最长 %d 字，超过上限 %d；仍按 %d 条发送",
                longest,
                max_chars,
                count,
            )
        return chunks

    @staticmethod
    def _partition(sentences: list[str], count: int) -> list[str]:
        """动态规划：分成 count 段，让最长的一段尽量短。"""

        n = len(sentences)
        if count >= n:
            return list(sentences)
        prefix = [0]
        for sentence in sentences:
            prefix.append(prefix[-1] + len(sentence))

        inf = float("inf")
        dp = [[inf] * (count + 1) for _ in range(n + 1)]
        cut = [[0] * (count + 1) for _ in range(n + 1)]
        dp[0][0] = 0
        for part in range(1, count + 1):
            for end in range(1, n + 1):
                for start in range(part - 1, end):
                    if dp[start][part - 1] == inf:
                        continue
                    cost = max(dp[start][part - 1], prefix[end] - prefix[start])
                    if cost < dp[end][part]:
                        dp[end][part] = cost
                        cut[end][part] = start

        chunks: list[str] = []
        end = n
        for part in range(count, 0, -1):
            start = cut[end][part]
            chunks.append("".join(sentences[start:end]))
            end = start
        return list(reversed(chunks))

    # ---------------------------------------------------------------- 合成

    async def synthesize(self, text: str) -> str | None:
        key = self.api_key()
        if not key:
            logger.warning("睡前故事：未配置 TTS API Key")
            return None
        try:
            import dashscope
            from dashscope.audio.http_tts.http_speech_synthesizer import (
                HttpSpeechSynthesizer,
            )
        except ImportError:
            logger.warning("睡前故事：缺少 dashscope 依赖")
            return None

        dashscope.api_key = key
        model = self.model()
        voice = self.voice()
        rate = self.rate()
        volume = self.volume()
        loop = asyncio.get_running_loop()

        base = {
            "model": model,
            "text": text,
            "voice": voice,
            "format": "wav",
            "sample_rate": 24000,
        }

        def call():
            try:
                return HttpSpeechSynthesizer.call(**base, rate=rate, volume=volume)
            except TypeError:
                # 部分 SDK 版本不接受 rate/volume，退回基础参数。
                return HttpSpeechSynthesizer.call(**base)

        try:
            result = await loop.run_in_executor(None, call)
        except Exception:
            logger.warning("睡前故事：TTS 调用失败", exc_info=True)
            return None
        audio_url = getattr(result, "audio_url", "") if result else ""
        if not audio_url:
            logger.warning("睡前故事：TTS 没有返回音频地址")
            return None

        try:
            async with create_http_client(self.config, timeout=30.0) as client:
                response = await client.get(audio_url)
                response.raise_for_status()
                content = response.content
        except Exception:
            logger.warning("睡前故事：音频下载失败", exc_info=True)
            return None
        if not content:
            return None

        target_dir = Path(self.plugin.data_dir) / "story_cache"
        await asyncio.to_thread(target_dir.mkdir, parents=True, exist_ok=True)
        path = target_dir / f"{uuid_lib.uuid4().hex}.wav"
        await asyncio.to_thread(path.write_bytes, content)
        return str(path)

    async def deliver(
        self,
        umo: str,
        story: dict[str, Any],
        merge: bool = False,
    ) -> None:
        from astrbot.api import message_components as Comp

        if merge or bool(self.section().get("merge_forward", False)):
            if await self._deliver_merged(umo, story):
                return
            logger.warning("睡前故事：合并转发失败，退回逐条发送")

        for index, text in enumerate(story["segments"], start=1):
            audio = await self.synthesize(text)
            try:
                if audio:
                    chain = MessageChain([Comp.Record(file=audio, url=audio)])
                else:
                    chain = MessageChain().message(text)
                    logger.warning("睡前故事：第 %d 段降级为文字", index)
                await self.plugin.context.send_message(umo, chain)
            except Exception:
                logger.warning("睡前故事：第 %d 段发送失败", index, exc_info=True)
            await asyncio.sleep(3)

    async def _deliver_merged(self, umo: str, story: dict[str, Any]) -> bool:
        """把每段语音塞进一条合并转发，减少刷屏。"""

        from astrbot.api import message_components as Comp

        audios = []
        for text in story["segments"]:
            audio = await self.synthesize(text)
            if not audio:
                return False
            audios.append(audio)

        nodes = Comp.Nodes(
            [
                Comp.Node(
                    uin="10000",
                    name="睡前故事",
                    content=[Comp.Record(file=path, url=path)],
                )
                for path in audios
            ],
        )
        try:
            await self.plugin.context.send_message(umo, MessageChain([nodes]))
        except Exception:
            logger.warning("睡前故事：合并转发发送失败", exc_info=True)
            return False
        return True

    # ---------------------------------------------------------------- 定时

    async def tick(self) -> None:
        if not self.enabled():
            return
        hour, minute = self.send_time()
        now = datetime.now(CHINA_TZ)
        if now.hour != hour or now.minute != minute:
            return
        today_key = now.date().isoformat()
        if await self._get(KV_LAST, "") == today_key:
            return
        await self._put(KV_LAST, today_key)

        subs = await self.subscriptions()
        if not subs:
            return
        try:
            story = await self.compose(subs[0])
        except Exception:
            logger.warning("睡前故事：生成失败，今天跳过", exc_info=True)
            return
        for origin in subs:
            try:
                await self.deliver(origin, story)
            except Exception:
                logger.warning("睡前故事发送失败：%s", origin, exc_info=True)
        await self.cleanup()

    async def cleanup(self) -> None:
        directory = Path(self.plugin.data_dir) / "story_cache"
        if not directory.exists():
            return
        cutoff = time.time() - self.cache_days() * 86400

        def remove_old() -> None:
            for path in directory.glob("*.wav"):
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink()
                except OSError:
                    continue

        await asyncio.to_thread(remove_old)

    # ---------------------------------------------------------------- 模型

    async def _kb_context(self, style: str) -> str:
        """按风格检索知识库，给生成提供世界观素材。"""

        names = self.kb_names()
        if not names:
            return ""
        manager = getattr(self.plugin.context, "kb_manager", None)
        if manager is None:
            return ""
        try:
            result = await manager.retrieve(
                query=f"艾欧泽亚 世界观 {style} 地点 种族 冒险者",
                kb_names=names,
                top_m_final=5,
            )
        except Exception:
            logger.warning("睡前故事：知识库检索失败", exc_info=True)
            return ""
        if not isinstance(result, dict):
            return ""
        return str(result.get("context_text") or "").strip()

    async def _persona_prompt(self, umo: str) -> str:
        try:
            manager = getattr(self.plugin.context, "persona_manager", None)
            if manager is None:
                return "你是一个温柔的讲故事的人。"
            persona = await manager.get_default_persona_v3(umo)
            if isinstance(persona, dict):
                return str(persona.get("prompt") or "") or "你是一个温柔的讲故事的人。"
            return str(getattr(persona, "prompt", "") or "") or "你是一个温柔的讲故事的人。"
        except Exception:
            return "你是一个温柔的讲故事的人。"

    async def _ask_model(self, umo: str, prompt: str) -> str:
        provider = None
        try:
            provider = await self.plugin.context.get_using_provider_async(umo)
        except Exception:
            provider = None
        if provider is None:
            return ""
        try:
            response = await provider.text_chat(
                prompt=prompt,
                system_prompt="你是一个擅长写睡前故事的作者，只输出要求的 JSON。",
            )
        except Exception:
            logger.warning("睡前故事：模型调用失败", exc_info=True)
            return ""
        return str(getattr(response, "completion_text", "") or "").strip()
