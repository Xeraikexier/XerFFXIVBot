from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import re
import shutil
import time
from functools import wraps
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

from .services import FFLogsConfigurationError, FFLogsService, FFXIVService
from .services.calendar import (
    CALENDAR_TEMPLATE,
    build_calendar_data,
    format_calendar_text,
)
from .services.config import feature_enabled
from .services.daily import DailyService
from .services.fashion import FashionService
from .services.house import HouseService
from .services.news_push import NewsPushService
from .services.ocean import OceanService
from .services.pvp import PvpService
from .services.quest import QuestGraphService
from .services.schedule import format_countdown, normalize_now
from .services.images import is_valid_image
from .services.storage import get_plugin_data_dir
from .services.story import StoryService
from .services.wiki import WikiResult, WikiService


def _log_action(plugin_label: str):
    """每条指令执行完补一条后台日志，方便追溯。"""

    def decorator(func):
        @wraps(func)
        async def wrapper(self, event, *args, **kwargs):
            started = time.monotonic()
            input_text = str(getattr(event, "message_str", "") or "")[:80]
            sender = str(event.get_sender_id()) if hasattr(event, "get_sender_id") else ""
            group = str(event.get_group_id()) if hasattr(event, "get_group_id") else ""
            count = 0
            failed = ""
            try:
                raw = func(self, event, *args, **kwargs)
                if inspect.isasyncgen(raw):
                    async for item in raw:
                        count += 1
                        yield item
                elif inspect.isawaitable(raw):
                    value = await raw
                    if value is not None:
                        count += 1
                        yield value
                elif raw is not None:
                    count += 1
                    yield raw
            except Exception as exc:
                failed = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                logger.info(
                    "指令执行[%s] 用户=%s 群=%s 输入=%s 回复=%d条 耗时=%.2fs%s",
                    plugin_label,
                    sender or "-",
                    group or "-",
                    input_text or "-",
                    count,
                    time.monotonic() - started,
                    f" 出错={failed}" if failed else "",
                )

        return wrapper

    return decorator



PVP_TEMPLATE = """
<style>
body{margin:0;background:#111827;color:#eef3fb;font-family:Arial,"Noto Sans SC",sans-serif}
.card{width:980px;padding:28px;background:#17233a;border-radius:20px}
h1{margin:0 0 8px;color:#ffd479}.sub{color:#aebbd0;margin-bottom:18px}
.maps{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}
.map{border:1px solid #3b5275;border-radius:13px;overflow:hidden;background:#20324f}
.map img{display:block;width:100%;height:120px;object-fit:cover}.map div{padding:10px;font-size:17px}
</style>
<div class="card">
  <h1>⚔️ FF14 PvP 周历</h1>
  <div class="sub">当前纷争前线：{{ current_frontline }} · 23:00换图倒计时：{{ frontline_countdown }} · 当前水晶冲突：{{ current_cc }}</div>
  <div class="maps">
  {% for entry in maps %}<div class="map"><img src="{{ entry.image_url }}"><div>{{ entry.date }}　{{ entry.name }}</div></div>{% endfor %}
  </div>
  <div class="sub" style="margin-top:18px">后续水晶冲突：{% for entry in cc_upcoming %}{{ entry.date }} {{ entry.name }}{% if not loop.last %} · {% endif %}{% endfor %}</div>
</div>
"""

PRICE_TEMPLATE = """
<style>
body{margin:0;background:#0f1725;color:#eef3fb;font-family:Arial,"Noto Sans SC",sans-serif}
.card{width:720px;padding:24px 28px;box-sizing:border-box;background:linear-gradient(135deg,#17243a,#101827);border-radius:22px}
.head{display:flex;align-items:center;gap:18px}
.icon{width:82px;height:82px;object-fit:contain;background:#0c1422;border:1px solid #314766;border-radius:14px;padding:6px;box-sizing:border-box}
.title{font-size:28px;font-weight:700;color:#ffd479;line-height:1.25}
.sub{color:#aab8ca;font-size:14px;margin:14px 0 16px}
.rows{display:flex;flex-direction:column;gap:9px}
.thead,.row{display:grid;grid-template-columns:32px 1.6fr 1.15fr .65fr 1.2fr;gap:10px;align-items:center}
.thead{color:#8da2bd;font-size:13px;padding:0 12px 2px}
.thead div:nth-child(n+3),.row div:nth-child(n+3){text-align:right}
.row{padding:8px 12px;background:#1c2b43;border:1px solid #314766;border-radius:11px;font-size:16px}
.idx{color:#8da2bd;font-size:14px}.world{color:#eaf2ff;font-weight:700}.price{color:#fff;font-weight:700}
.quantity{color:#cfdaeb}.total{color:#ffe2a6;font-weight:700}
.hq{display:inline-block;margin-left:6px;padding:1px 6px;border-radius:5px;background:#a77a2b;color:#fff;font-size:12px;font-weight:700;vertical-align:middle}
</style>
<div class="card">
  <div class="head">
    {% if icon_url %}<img class="icon" src="{{ icon_url }}">{% endif %}
    <div class="title">{{ item_name }}</div>
  </div>
  <div class="sub">{{ subtitle }}</div>
  <div class="thead"><div></div><div>服务器</div><div>单价</div><div>数量</div><div>总价</div></div>
  <div class="rows">
  {% for row in rows %}
    <div class="row"><div class="idx">{{ loop.index }}</div><div class="world">{{ row.world }}</div><div class="price">{{ row.price }} 金币{% if row.hq %}<span class="hq">HQ</span>{% endif %}</div><div class="quantity">{{ row.quantity }}</div><div class="total">{{ row.total }} 金币</div></div>
  {% endfor %}
  </div>
</div>
"""


class FF14LogsPlugin(Star):
    """FF14 助手：FFLogs、国服资料、轮换、活动和订阅提醒。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.data_dir = get_plugin_data_dir()
        self.fflogs = FFLogsService(config)
        self.ffxiv = FFXIVService(config)
        self.wiki = WikiService(config, self.data_dir)
        self.quest_graph = QuestGraphService(config, self.data_dir)
        self.pvp = PvpService(config)
        self.ocean = OceanService(config)
        self.fashion = FashionService(config, self.data_dir)
        self.news = NewsPushService(self)
        self.daily = DailyService(self)
        self.house = HouseService(self)
        self.story = StoryService(self)
        self._scheduler_task: asyncio.Task[None] | None = None
        self._generation = f"{id(self)}-{time.time_ns()}"
        # 重载时先掐掉上一个实例挂在这个 Context 上的循环，避免双发。
        previous = getattr(context, "_xer_ffxiv_loop", None)
        if isinstance(previous, asyncio.Task) and not previous.done():
            previous.cancel()
            logger.info("已取消上一个 XerFFXIVBot 后台任务")
        self._event_cache: list[Any] = []
        self._event_cache_at: datetime | None = None
        self._fashion_cache: Any = None
        self._fashion_cache_at: datetime | None = None

    async def initialize(self) -> None:
        """Start the one-minute background loop after the plugin is activated."""

        if self._scheduler_task is None or self._scheduler_task.done():
            self._scheduler_task = asyncio.create_task(self._scheduler_loop())
            setattr(self.context, "_xer_ffxiv_loop", self._scheduler_task)

    async def terminate(self) -> None:
        """Cancel the scheduler when AstrBot reloads or unloads the plugin."""

        task = self._scheduler_task
        self._scheduler_task = None
        if getattr(self.context, "_xer_ffxiv_loop", None) is task:
            setattr(self.context, "_xer_ffxiv_loop", None)
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run_query(
        self,
        operation: str,
        query: Callable[[], Awaitable[str]],
        failure_message: str,
    ) -> str:
        try:
            return await query()
        except FFLogsConfigurationError as exc:
            return f"❌ {exc}"
        except Exception:
            logger.error("%s失败", operation, exc_info=True)
            return failure_message

    @staticmethod
    def _command_rest(event: AstrMessageEvent, command: str) -> str:
        message = getattr(event, "get_message_str", lambda: "")()
        if not isinstance(message, str):
            message = str(getattr(event, "message_str", ""))
        match = re.match(rf"^\s*/?{re.escape(command)}(?:\s+(.*))?\s*$", message, re.I)
        return match.group(1).strip() if match and match.group(1) else ""

    def _feature_error(self, feature: str, label: str) -> str | None:
        if feature_enabled(self.config, feature):
            return None
        return f"⏸️ {label}功能已在插件后台关闭。"

    async def _query_fflogs(self, character_name: str, server_name: str) -> str:
        error = self._feature_error("logs", "FFLogs")
        if error:
            return error
        return await self._run_query(
            "查询 FFLogs",
            lambda: self.fflogs.query(character_name, server_name),
            "❌ FFLogs 查询失败，请稍后重试或检查插件日志。",
        )

    @filter.command("fflogs")
    @_log_action("FF14")
    async def cmd_fflogs(
        self,
        event: AstrMessageEvent,
        character_name: str,
        server_name: str,
    ):
        """查询 FF14 战绩。用法：/fflogs 角色名 服务器名"""

        yield event.plain_result(f"🔍 正在检索 {character_name}@{server_name} 的全版本档案...")
        yield event.plain_result(await self._query_fflogs(character_name, server_name))

    @filter.llm_tool(name="search_fflogs")
    async def tool_fflogs(
        self,
        event: AstrMessageEvent,
        character_name: str,
        server_name: str,
    ):
        """查询 FF14 玩家的 FFLogs 战绩。

        Args:
            character_name(string): 玩家角色名，例如“冰冷”
            server_name(string): 玩家所在服务器名，例如“白银乡”
        """

        await event.send(event.plain_result(f"🔍 正在检索 {character_name}@{server_name} 的战绩..."))
        result = await self._query_fflogs(character_name, server_name)
        await event.send(event.plain_result(result))
        return "查询已经完成，结果已直接发送给用户。"

    @filter.llm_tool(name="search_ff14_wiki")
    async def tool_ff14_wiki(
        self,
        event: AstrMessageEvent,
        query: str,
        limit: int = 5,
    ) -> str:
        """搜索 FF14 Wiki 并返回结构化短结果，不主动发送消息。

        Args:
            query(string): 要查询的物品、装备、收藏、成就、任务、采集物或鱼名。
            limit(int): 最多返回的候选数量，范围为 1 到 5。
        """

        del event
        error = self._feature_error("wiki_llm_tool", "Wiki LLM Tool")
        if error:
            return error
        results = await self.wiki.search_ff14_wiki(query, limit)
        return json.dumps([result.to_dict() for result in results], ensure_ascii=False)

    @filter.command("ff14helps")
    @_log_action("FF14")
    async def cmd_ff14_help(self, event: AstrMessageEvent):
        """显示 FF14 助手帮助；也可使用 /ff14 help。"""

        yield event.plain_result(self.help_text())

    @staticmethod
    def help_text() -> str:
        return """🛡️ FF14 助手

/ff14 help　显示帮助
/ff14 logs <角色> <服务器>　查询 FFLogs（兼容 /fflogs）
/ff14 price <物品> [hq]　查询国服最低价，可只看 HQ（兼容 /ff14 <物品>）
/ff14 status　国服服务器状态（兼容 /ff14status）
/ff14 news　最新国服公告（兼容 /ff14news）
/ff14 news on|off|status|test　新闻转发开关 / 状态 / 测试
/ff14 daily on|off|status|list|del|sync|test　每日播报开关 / 活动库 / 测试
/ff14 house status|timer　房屋计时状态（自动查询已暂停）
/ff14 story on|off|status|fb|test　睡前故事（test text|text next|voice|merge|reset）
/ff14 maint　维护公告（兼容 /ff14maint）
/ff14 wiki <关键词>　统一查询 Wiki；回复 /ff14 wiki #编号 选择候选
/ff14 patch [版本]　最近 5 个更新笔记；带版本号出长图
/ff14 ocean [路线/成就鱼]　查询未来3班海钓航班
/ff14 fashion　查询本周时尚评鉴和80分方案
/ff14 pvp　查询PvP轮换和本周地图
/ff14 events　查询当前及未来30天限时活动
/ff14 calendar　生成综合日历图
"""

    @filter.command("ff14")
    @_log_action("FF14")
    async def cmd_ff14(self, event: AstrMessageEvent):
        """FF14 助手统一入口。用法：/ff14 help|logs|price|status|news|daily|maint|wiki|patch|ocean|fashion|pvp|events|calendar"""

        rest = self._command_rest(event, "ff14")
        if not rest:
            yield event.plain_result(self.help_text())
            return
        command, _, argument = rest.partition(" ")
        command = command.casefold()
        argument = argument.strip()

        if command in {"help", "helps"}:
            yield event.plain_result(self.help_text())
        elif command == "logs":
            pieces = argument.split()
            if len(pieces) < 2:
                yield event.plain_result("用法：/ff14 logs <角色名> <服务器名>")
                return
            yield event.plain_result(f"🔍 正在检索 {pieces[0]}@{pieces[1]} 的全版本档案...")
            yield event.plain_result(await self._query_fflogs(pieces[0], pieces[1]))
        elif command == "price":
            text, image = await self._price_result(argument)
            if image:
                yield event.image_result(image)
            else:
                yield event.plain_result(text)
        elif command in {"status", "server"}:
            yield event.plain_result(await self._status_result())
        elif command == "news":
            action = argument.strip().casefold()
            if action in {"on", "off", "status", "test"}:
                yield event.plain_result(await self.news.handle(event, action))
            else:
                yield event.plain_result(await self._news_result())
        elif command in {"maint", "maintenance"}:
            yield event.plain_result(await self._maintenance_result())
        elif command == "wiki":
            yield event.plain_result(await self._wiki_result(event, argument))
        elif command == "patch":
            patch_text, patch_image, patch_link = await self._patch_result(argument)
            if patch_image:
                from astrbot.api import message_components as Comp

                try:
                    yield event.chain_result(
                        [
                            Comp.Plain(patch_text),
                            Comp.Image.fromFileSystem(patch_image),
                            Comp.Plain(f"\n{patch_link}"),
                        ],
                    )
                except Exception:
                    logger.warning("更新笔记图文合并发送失败，改为分开发送", exc_info=True)
                    yield event.plain_result(patch_text)
                    yield event.image_result(patch_image)
                    yield event.plain_result(patch_link)
            else:
                yield event.plain_result(
                    f"{patch_text}\n\n{patch_link}" if patch_link else patch_text,
                )
        elif command == "ocean":
            yield event.plain_result(await self._ocean_result(argument))
        elif command == "fashion":
            result, image = await self._fashion_result()
            yield event.plain_result(result)
            if image:
                yield event.image_result(image)
        elif command == "pvp":
            result, image = await self._pvp_result()
            yield event.plain_result(result)
            if image:
                yield event.image_result(image)
        elif command == "events":
            yield event.plain_result(await self._events_result())
        elif command == "calendar":
            result, image = await self._calendar_result()
            if image:
                yield event.image_result(image)
            else:
                yield event.plain_result(result)
        elif command == "daily":
            piece, _, extra = argument.partition(" ")
            yield event.plain_result(
                await self.daily.handle(event, piece.strip(), extra.strip())
            )
        elif command == "house":
            piece, _, extra = argument.partition(" ")
            yield event.plain_result(
                await self.house.handle(event, piece.strip(), extra.strip())
            )
        elif command == "story":
            piece, _, extra = argument.partition(" ")
            yield event.plain_result(
                await self.story.handle(event, piece.strip(), extra.strip())
            )
        else:
            # v1 compatibility: /ff14 <物品名> means price lookup.
            text, image = await self._price_result(rest)
            if image:
                yield event.image_result(image)
            else:
                yield event.plain_result(text)

    @filter.command("ff14status")
    @_log_action("FF14")
    async def cmd_ff14_status(self, event: AstrMessageEvent):
        """查询 FF14 国服服务器状态。用法：/ff14status"""

        yield event.plain_result("🔍 正在获取国服服务器状态...")
        yield event.plain_result(await self._status_result())

    @filter.command("ff14news")
    @_log_action("FF14")
    async def cmd_ff14_news(self, event: AstrMessageEvent):
        """查询 FF14 国服官网最新新闻。用法：/ff14news"""

        yield event.plain_result("🔍 正在获取官方最新情报...")
        yield event.plain_result(await self._news_result())

    @filter.command("ff14maint")
    @_log_action("FF14")
    async def cmd_ff14_maintenance(self, event: AstrMessageEvent):
        """查询 FF14 国服维护公告。用法：/ff14maint"""

        yield event.plain_result("🔍 正在获取维护公告...")
        yield event.plain_result(await self._maintenance_result())

    @staticmethod
    def _parse_price_argument(argument: str) -> tuple[str, bool]:
        text = (argument or "").strip()
        pieces = text.rsplit(None, 1)
        if len(pieces) == 2 and pieces[1].casefold() == "hq":
            return pieces[0].strip(), True
        return text, False

    async def _price_result(self, item_name: str) -> tuple[str, str]:
        error = self._feature_error("price", "物价")
        if error:
            return error, ""
        item_name, hq_only = self._parse_price_argument(item_name)
        if not item_name:
            return "用法：/ff14 price <物品名> [hq]", ""
        try:
            quote = await self.ffxiv.get_price_quote(item_name, hq_only=hq_only)
        except Exception:
            logger.error("查询物价失败", exc_info=True)
            return "❌ 物价查询失败，请稍后重试或检查插件日志。", ""
        if quote is None:
            return f"❌ 未找到物品: {item_name}，请检查名称。", ""
        text = self.ffxiv.format_price_text(quote)
        if not quote.listings:
            return text, ""
        image = await self._render_image(
            PRICE_TEMPLATE,
            self.ffxiv.price_card_data(quote),
            "price",
        )
        if image and not image.startswith(("http://", "https://")):
            image = await self._trim_price_card(image)
        return text, image

    async def _trim_price_card(self, image_path: str) -> str:
        """裁掉渲染器固定视口带来的多余空白，只保留圆角卡片。"""

        def crop() -> str:
            from PIL import Image, ImageChops

            target = self.data_dir / "generated" / "price-card.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            with Image.open(image_path) as source:
                rgb = source.convert("RGB")
                background = Image.new("RGB", rgb.size, rgb.getpixel((0, 0)))
                bbox = ImageChops.difference(rgb, background).getbbox()
                if bbox:
                    rgb = rgb.crop(bbox)
                rgb.save(target, "PNG")
            return str(target)

        try:
            return await asyncio.to_thread(crop)
        except Exception:
            logger.warning("裁切价格卡片失败，使用原图", exc_info=True)
            return image_path

    async def _status_result(self) -> str:
        error = self._feature_error("status", "服务器状态")
        if error:
            return error
        return await self._run_query(
            "查询服务器状态",
            self.ffxiv.query_server_status,
            "❌ 获取服务器状态失败，请稍后重试。",
        )

    async def _news_result(self) -> str:
        error = self._feature_error("news", "官方新闻")
        if error:
            return error
        return await self._run_query(
            "查询官方新闻",
            self.ffxiv.query_news,
            "❌ 获取官方新闻失败，请稍后重试。",
        )

    async def _maintenance_result(self) -> str:
        error = self._feature_error("maint", "维护公告")
        if error:
            return error
        return await self._run_query(
            "查询维护公告",
            self.ffxiv.query_maintenance,
            "❌ 获取维护公告失败，请稍后重试。",
        )

    async def _wiki_result(self, event: AstrMessageEvent, query: str) -> str:
        error = self._feature_error("wiki", "Wiki")
        if error:
            return error
        query = query.strip()
        if not query:
            return "用法：/ff14 wiki <关键词>"
        if query.startswith("#"):
            try:
                index = int(query[1:])
            except ValueError:
                return "❌ 候选编号必须是数字，例如 /ff14 wiki #1。"
            candidates = await self.get_kv_data(
                f"wiki_candidates:{event.unified_msg_origin}",
                {},
            )
            if not isinstance(candidates, dict):
                return "❌ 没有找到5分钟内的候选词条，请重新搜索。"
            try:
                expired = datetime.now().timestamp() > float(candidates.get("expires_at", 0))
            except (TypeError, ValueError):
                expired = True
            if expired:
                return "❌ 上一次 Wiki 候选已过期，请重新搜索。"
            raw_results = candidates.get("results", [])
            if not isinstance(raw_results, list) or not 1 <= index <= len(raw_results):
                return "❌ 候选编号不存在，请使用列表中的编号。"
            raw = raw_results[index - 1]
            if not isinstance(raw, dict):
                return "❌ 候选词条数据无效，请重新搜索。"
            raw_time_windows = raw.get("time_windows", [])
            if not isinstance(raw_time_windows, (list, tuple)):
                raw_time_windows = []
            raw_details = raw.get("details", {})
            if not isinstance(raw_details, dict):
                raw_details = {}
            selected = WikiResult(
                title=str(raw.get("title", "")),
                page_type=str(raw.get("type", raw.get("page_type", "普通"))),
                summary=str(raw.get("summary", "")),
                acquisition=str(raw.get("acquisition", "")),
                unlock_info=str(raw.get("unlock_info", "")),
                quest_progress=str(raw.get("quest_progress", "")),
                time_windows=tuple(str(value) for value in raw_time_windows),
                details={
                    str(key): str(value)
                    for key, value in raw_details.items()
                },
                source_url=str(raw.get("url", raw.get("source_url", ""))),
            )
            return self.wiki.format_results(selected.title, [selected])

        results = await self.wiki.search_ff14_wiki(query, 5)
        exact = next(
            (result for result in results if result.title.casefold() == query.casefold()),
            None,
        )
        if exact:
            if exact.page_type == "任务":
                progress = await self.quest_graph.progress_for(exact.title)
                if progress:
                    exact = WikiResult(**{**exact.__dict__, "quest_progress": progress})
            return self.wiki.format_results(query, [exact])
        await self.put_kv_data(
            f"wiki_candidates:{event.unified_msg_origin}",
            {
                "expires_at": (datetime.now() + timedelta(minutes=5)).timestamp(),
                "results": [result.to_dict() for result in results[:5]],
            },
        )
        return self.wiki.format_results(query, results[:5])

    async def _patch_result(self, version: str) -> tuple[str, str, str]:
        """返回 (标题行, 图片路径, 链接)，链接放在图片之后发送。"""

        error = self._feature_error("patch", "版本更新")
        if error:
            return error, "", ""
        requested = version.strip()
        if not requested:
            text = await self._run_query(
                "查询版本更新",
                lambda: self.ffxiv.query_patch(""),
                "❌ 获取版本更新失败，请稍后重试。",
            )
            return text, "", ""
        try:
            note = await self.ffxiv.get_version_note(requested)
        except Exception:
            logger.error("查询版本更新失败", exc_info=True)
            return "❌ 获取版本更新失败，请稍后重试。", "", ""
        if not note:
            return f"❌ 没有找到国服版本“{requested}”的更新笔记。", "", ""
        image = await self._render_note_image(note)
        header = f"📌 {note['title']}"
        if note.get("publish"):
            header += f"\n🕐 {note['publish']}"
        return header, image, f"🔗 {note['url']}"

    async def _render_note_image(self, note: dict[str, Any]) -> str:
        """把更新笔记正文整页截图，失败就返回空字符串（退化为文字+链接）。"""

        content = str(note.get("content") or "")
        if not content:
            return ""
        template = FFXIVService.render_note_html(content)
        try:
            return await self._render_image(template, {}, f"note-{note.get('id')}")
        except Exception:
            logger.warning("更新笔记渲染失败", exc_info=True)
            return ""

    async def _ocean_result(self, query: str) -> str:
        error = self._feature_error("ocean", "海钓")
        if error:
            return error
        return self.ocean.format_voyages(query)

    async def _fashion_result(self) -> tuple[str, str]:
        error = self._feature_error("fashion", "时尚评鉴")
        if error:
            return error, ""
        report = await self.fashion.query()
        image = report.image_url if report.confirmed and report.image_url.startswith("http") else ""
        return self.fashion.format_report(report), image

    async def _pvp_result(self) -> tuple[str, str]:
        error = self._feature_error("pvp", "PvP")
        if error:
            return error, ""
        status = self.pvp.format_status()
        now = normalize_now()
        current = self.pvp.current_frontline()
        cc = self.pvp.current_cc()
        maps = [
            {
                "date": entry.start_at.strftime("%m-%d"),
                "name": entry.name,
                "image_url": entry.image_url,
            }
            for entry in self.pvp.weekly_frontline()
        ]
        cc_upcoming = [
            {
                "date": entry.start_at.strftime("%m-%d %H:%M"),
                "name": entry.name,
            }
            for entry in self.pvp.upcoming_cc(now, 4)[1:]
        ]
        image = await self._render_image(
            PVP_TEMPLATE,
            {
                "current_frontline": current.name,
                "frontline_countdown": format_countdown(current.end_at - now),
                "current_cc": cc.name,
                "maps": maps,
                "cc_upcoming": cc_upcoming,
            },
            "pvp-weekly",
        )
        return status, image

    async def _events_result(self) -> str:
        error = self._feature_error("events", "活动")
        if error:
            return error
        return await self._run_query(
            "查询限时活动",
            self.ffxiv.query_events,
            "❌ 获取限时活动失败，请稍后重试。",
        )

    async def _calendar_result(self) -> tuple[str, str]:
        error = self._feature_error("calendar", "综合日历")
        if error:
            return error, ""
        events = []
        if feature_enabled(self.config, "events"):
            try:
                events = [
                    {
                        "title": event.title,
                        "date_text": event.date_text,
                        "url": event.url,
                    }
                    for event in await self.ffxiv.get_event_items()
                ]
            except Exception:
                logger.warning("日历读取活动失败", exc_info=True)
        data = build_calendar_data(self.config, self.pvp, events)
        image = await self._render_image(CALENDAR_TEMPLATE, data, "calendar")
        return format_calendar_text(data), image

    async def _render_image(self, template: str, data: dict[str, Any], name: str) -> str:
        try:
            rendered = await self.html_render(
                template,
                data,
                return_url=False,
                options={"type": "png", "full_page": True},
            )
        except Exception:
            logger.warning("渲染 %s 图片失败", name, exc_info=True)
            return ""
        if not rendered:
            return ""
        rendered_text = str(rendered)
        if rendered_text.startswith(("http://", "https://")):
            return rendered_text
        source = Path(rendered_text)
        if not await asyncio.to_thread(source.exists):
            return rendered_text
        if not await asyncio.to_thread(is_valid_image, source):
            logger.warning("渲染 %s 图片不是有效文件：%s", name, source)
            return ""
        target_dir = self.data_dir / "generated"
        await asyncio.to_thread(target_dir.mkdir, parents=True, exist_ok=True)
        target = target_dir / f"{name}.png"
        try:
            source_resolved, target_resolved = await asyncio.gather(
                asyncio.to_thread(source.resolve),
                asyncio.to_thread(target.resolve),
            )
            if source_resolved != target_resolved:
                await asyncio.to_thread(shutil.copy2, source, target)
            return str(target)
        except OSError:
            return rendered_text

    async def _is_active_owner(self) -> bool:
        value = await self.get_kv_data("loop_gen", "")
        return not value or value == self._generation

    async def _scheduler_loop(self) -> None:
        # 新循环启动即接管代号，旧实例的循环会在下一轮发现代号变了并退出。
        await self.put_kv_data("loop_gen", self._generation)
        logger.info("FF14 后台循环启动：%s", self._generation)
        while True:
            if not await self._is_active_owner():
                logger.info("检测到新实例接管，旧循环退出：%s", self._generation)
                return
            try:
                await self.news.tick()
                await self.daily.tick()
                await self.house.tick()
                await self.story.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("FF14 助手调度器异常", exc_info=True)
            await asyncio.sleep(60)



