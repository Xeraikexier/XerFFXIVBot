"""Official news push: poll CN / JP news sources and forward new items.

The module is intentionally self-contained: it only reads the plugin config,
uses the plugin KV store, the shared httpx client factory and (optionally) the
AstrBot chat provider for Japanese -> Chinese translation.  Nothing in the
existing reminder pipeline is modified.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import shutil
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from astrbot.api import message_components as Comp
from astrbot.api.event import AstrMessageEvent, MessageChain

from .http import create_http_client
from .images import is_valid_image

logger = logging.getLogger(__name__)

# Kept local on purpose: the plugin has shipped several ffxiv.py layouts, and a
# self-contained module must not break when a constant there is renamed.
CHINA_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
NEWS_LIST_URL = "https://cqnews.web.sdo.com/api/news/newsList"
NEWS_DETAIL_URL = "https://cqnews.web.sdo.com/api/news/newsDetail"
NEWS_CATEGORY_CODES = "8324,8325,8326,8327,5309,5310,5311,5312,5313"
CN_NEWS_BASE_URL = "https://ff.web.sdo.com/web8/index.html#/newstab/newscont"
JP_NEWS_XML = "https://jp.finalfantasyxiv.com/lodestone/news/news.xml"
JP_TOPICS_XML = "https://jp.finalfantasyxiv.com/lodestone/news/topics.xml"
ATOM = "{http://www.w3.org/2005/Atom}"

# Lodestone/盛趣的接口对非浏览器 UA 比较敏感，统一带一个常见的浏览器标识。
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/xml,application/xml,application/xhtml+xml,text/html;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.8,en;q=0.6",
    "Referer": "https://jp.finalfantasyxiv.com/lodestone/news/",
    "Connection": "keep-alive",
}

DEFAULT_SECTION: dict[str, Any] = {
    "enabled": True,
    "sources": ["cn", "jp"],
    "interval_minutes": 5,
    "max_items": 3,
    "translate_jp": True,
    "include_images": True,
    "jp_proxy_url": "",
    "max_age_hours": 72,
}

SUMMARY_LIMIT = 320
SEEN_LIMIT = 4000
KV_SUBSCRIPTIONS = "news_subscriptions"
KV_SEEN = "news_seen"
KV_LAST_CHECK = "news_last_check"
KV_SENT_COUNT = "news_sent_count"

TRANSLATE_PROMPT = (
    "把下面的日文 FF14 公告翻译成简体中文。\n"
    "只输出译文：第一行是标题，空一行后是正文。不要解释，不要加引号。\n"
    "{glossary}"
    "原标题：{title}\n"
    "原正文：{body}"
)

# 国服官方译名，命中才注入提示词，避免每次都塞一大堆。
GLOSSARY: dict[str, str] = {
    "白銀のワンダラー": "银海之天舟",
    "黄金のレガシー": "金曦之遗辉",
    "漆黒のヴィランズ": "暗影之逆焰",
    "紅蓮のリベレーター": "红莲之狂潮",
    "蒼天のイシュガルド": "苍穹之禁城",
    "新生エオルゼア": "重生之境",
    "暁月のフィナーレ": "晓月之终途",
    "クリスタルコンフリクト": "水晶冲突",
    "紛争前線": "纷争前线",
    "ファンフェスティバル": "粉丝节",
    "モグステーション": "莫古力站",
    "プロデューサーレター": "制作人来信",
}


@dataclass(frozen=True)
class NewsItem:
    item_id: str
    source: str
    title: str
    url: str
    published: datetime | None
    summary: str
    image_url: str = ""


def _strip_html(text: str) -> str:
    value = text or ""
    # 公告正文里常夹着 <style> 块，先整段删掉，否则 CSS 会被当成正文。
    value = re.sub(r"<(style|script)[^>]*>.*?</\1>", " ", value, flags=re.IGNORECASE | re.DOTALL)
    value = re.sub(r"<br\s*/?>", "\n", value, flags=re.IGNORECASE)
    value = re.sub(r"</p\s*>", "\n", value, flags=re.IGNORECASE)
    value = re.sub(r"<[^>]+>", "", value)
    # 官方接口的内容有双重转义（&amp;ldquo; 这种），解两遍才干净。
    value = html.unescape(html.unescape(value))
    value = value.replace("\xa0", " ")
    value = re.sub(r"[ \t]+", " ", value)
    # 兜底：去掉残留的 CSS 行（含 { } 或 px; 的行）。
    lines = [
        line
        for line in value.splitlines()
        if not any(mark in line for mark in ("{", "}", "px;", "px }"))
    ]
    value = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", value).strip()


def _shorten(text: str, limit: int = SUMMARY_LIMIT) -> str:
    value = (text or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


class NewsPushService:
    """Poll official news sources and forward new entries to subscribed chats."""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self._running = False
        self.last_errors: dict[str, str] = {}

    # ---------------------------------------------------------------- config

    @property
    def config(self) -> Any:
        return self.plugin.config

    def section(self) -> dict[str, Any]:
        value = self.config.get("news_push")
        section = dict(DEFAULT_SECTION)
        if isinstance(value, dict):
            section.update({k: v for k, v in value.items() if v is not None})
        return section

    def _interval(self, section: dict[str, Any]) -> timedelta:
        try:
            minutes = int(section.get("interval_minutes", 5))
        except (TypeError, ValueError):
            minutes = 5
        return timedelta(minutes=min(max(minutes, 1), 120))

    def _max_items(self, section: dict[str, Any]) -> int:
        try:
            count = int(section.get("max_items", 3))
        except (TypeError, ValueError):
            count = 3
        return min(max(count, 1), 10)

    def _max_age(self, section: dict[str, Any]) -> timedelta:
        try:
            hours = int(section.get("max_age_hours", 72))
        except (TypeError, ValueError):
            hours = 72
        return timedelta(hours=min(max(hours, 1), 24 * 30))

    def _sources(self, section: dict[str, Any]) -> set[str]:
        value = section.get("sources")
        if not isinstance(value, list) or not value:
            return {"cn", "jp"}
        return {str(item) for item in value} & {"cn", "jp"}

    # ------------------------------------------------------------------- kv

    async def _get(self, key: str, default: Any) -> Any:
        try:
            return await self.plugin.get_kv_data(key, default)
        except Exception:
            logger.warning("读取新闻 KV 失败：%s", key, exc_info=True)
            return default

    async def _put(self, key: str, value: Any) -> None:
        try:
            await self.plugin.put_kv_data(key, value)
        except Exception:
            logger.warning("写入新闻 KV 失败：%s", key, exc_info=True)

    async def subscriptions(self) -> list[dict[str, Any]]:
        value = await self._get(KV_SUBSCRIPTIONS, [])
        return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []

    # -------------------------------------------------------------- command

    async def handle(self, event: AstrMessageEvent, action: str) -> str:
        section = self.section()
        if not bool(section.get("enabled", True)):
            return "⏸️ 新闻转发已在插件后台关闭，请先在插件配置里打开 news_push.enabled。"

        group_id = event.get_group_id()
        if group_id and not event.is_admin():
            return "❌ 群聊里的新闻开关、状态和测试仅允许管理员操作。"

        if action == "on":
            return await self._enable(event)
        if action == "off":
            return await self._disable(event)
        if action == "status":
            return await self._status(event)
        if action == "test":
            return await self._test(event)
        return "用法：/ff14 news on|off|status|test"

    async def _enable(self, event: AstrMessageEvent) -> str:
        origin = event.unified_msg_origin
        subscriptions = await self.subscriptions()
        if any(item.get("origin") == origin for item in subscriptions):
            return "✅ 本会话已经开启新闻转发，无需重复操作。"
        subscriptions.append(
            {
                "origin": origin,
                "group_id": event.get_group_id(),
                "enabled_at": datetime.now(CHINA_TZ).isoformat(timespec="seconds"),
            },
        )
        await self._put(KV_SUBSCRIPTIONS, subscriptions)
        interval = self._interval(self.section()).total_seconds() / 60
        return (
            "✅ 已开启新闻转发。\n"
            f"之后每 {interval:g} 分钟检查一次国服官网和日服 Lodestone，"
            "只推送开启之后的新公告；日文会自动翻译成中文。\n"
            "发送 /ff14 news test 可以先看看效果。"
        )

    async def _disable(self, event: AstrMessageEvent) -> str:
        origin = event.unified_msg_origin
        subscriptions = await self.subscriptions()
        remaining = [item for item in subscriptions if item.get("origin") != origin]
        if len(remaining) == len(subscriptions):
            return "ℹ️ 本会话没有开启新闻转发。"
        await self._put(KV_SUBSCRIPTIONS, remaining)
        return "✅ 已关闭本会话的新闻转发。"

    async def _status(self, event: AstrMessageEvent) -> str:
        section = self.section()
        subscriptions = await self.subscriptions()
        enabled_here = any(item.get("origin") == event.unified_msg_origin for item in subscriptions)
        last = await self._get(KV_LAST_CHECK, "")
        sent = await self._get(KV_SENT_COUNT, 0)
        sources = "、".join(
            {"cn": "国服官网", "jp": "日服 Lodestone"}[name]
            for name in sorted(self._sources(section))
        ) or "未选择"
        lines = [
            "📰 新闻转发状态",
            f"本会话：{'已开启' if enabled_here else '未开启'}",
            f"订阅会话数：{len(subscriptions)}",
            f"来源：{sources}",
            f"检查间隔：{self._interval(section).total_seconds() / 60:g} 分钟",
            f"上次检查：{last or '尚未检查'}",
            f"累计推送：{sent} 条",
            f"日文翻译：{'开' if section.get('translate_jp', True) else '关'}",
            f"附带封面：{'开' if section.get('include_images', True) else '关'}",
            f"日服代理：{section.get('jp_proxy_url') or self.config.get('proxy_url') or '未设置'}",
            f"只推最近：{self._max_age(section).total_seconds() / 3600:g} 小时内发布的内容",
        ]
        return "\n".join(lines)

    async def _test(self, event: AstrMessageEvent) -> str:
        section = self.section()
        sources = self._sources(section)
        notes: list[str] = []
        try:
            async with create_http_client(self.config, timeout=30.0) as client:
                cn_items = await self._fetch_cn(client, limit=5) if "cn" in sources else []
                jp_items = await self._fetch_jp() if "jp" in sources else []
                picked: list[NewsItem] = []
                if "cn" in sources and cn_items:
                    picked.append(cn_items[0])
                elif "cn" in sources:
                    notes.append("国服")
                if "jp" in sources and jp_items:
                    picked.append(jp_items[0])
                elif "jp" in sources:
                    notes.append("日服")
                sent = 0
                for item in picked:
                    try:
                        chain = await self._build_chain(
                            item,
                            event.unified_msg_origin,
                            section,
                            client,
                        )
                        await event.send(chain)
                        sent += 1
                    except Exception:
                        logger.warning("整理测试新闻失败：%s", item.item_id, exc_info=True)
                        notes.append(f"{item.source} 整理")
        except Exception:
            logger.warning("新闻测试拉取失败", exc_info=True)
            return "❌ 测试失败：请求新闻源时出错，请检查网络或插件日志。"

        if not picked or sent == 0:
            return "❌ 测试失败：没有成功发出任何一条，请稍后再试或检查网络。"

        header = f"🧪 测试已发送 {sent} 条（与正式推送格式一致，不会写入已推送记录）"
        text = header
        if notes:
            text += f"\n\n⚠️ {'、'.join(notes)} 本次没取到内容。"
            detail = "；".join(
                f"{name} {self.last_errors[key]}"
                for name, key in (("国服", "cn"), ("日服", "jp"))
                if self.last_errors.get(key)
            )
            text += f"\n原因：{detail}" if detail else "\n原因没拿到，只能翻插件日志了。"
        return text

    # ---------------------------------------------------------------- timer

    async def tick(self) -> None:
        """Called from the plugin's one-minute scheduler loop."""
        if self._running:
            return
        section = self.section()
        if not bool(section.get("enabled", True)):
            return
        subscriptions = await self.subscriptions()
        if not subscriptions:
            return

        now = datetime.now(CHINA_TZ)
        last_raw = await self._get(KV_LAST_CHECK, "")
        if isinstance(last_raw, str) and last_raw:
            try:
                last = datetime.fromisoformat(last_raw)
                if last.tzinfo is None:
                    last = last.replace(tzinfo=CHINA_TZ)
                if now - last < self._interval(section):
                    return
            except ValueError:
                pass

        self._running = True
        try:
            await self._poll_and_push(section, subscriptions)
            await self._put(KV_LAST_CHECK, now.isoformat(timespec="seconds"))
        except Exception:
            logger.warning("新闻转发本轮检查失败", exc_info=True)
        finally:
            self._running = False

    async def _poll_and_push(
        self,
        section: dict[str, Any],
        subscriptions: list[dict[str, Any]],
    ) -> None:
        sources = self._sources(section)
        items: list[NewsItem] = []
        async with create_http_client(self.config, timeout=20.0) as client:
            if "cn" in sources:
                try:
                    items.extend(await self._fetch_cn(client, limit=30))
                except Exception:
                    logger.warning("国服新闻获取失败，本轮跳过", exc_info=True)
        if "jp" in sources:
            # 日服 RSS 常被墙/超时，失败不能连累国服推送。
            try:
                items.extend(await self._fetch_jp())
            except Exception:
                logger.warning("日服新闻获取失败，本轮跳过", exc_info=True)

        seen_raw = await self._get(KV_SEEN, None)
        if not isinstance(seen_raw, list):
            await self._put(KV_SEEN, [item.item_id for item in items][-SEEN_LIMIT:])
            logger.info("新闻转发首次运行，已记录 %d 条基线，不推送历史。", len(items))
            return

        seen = {str(value) for value in seen_raw}
        fresh = [item for item in items if item.item_id not in seen]
        if not fresh:
            return
        # 官方列表会在第 N 条附近来回挤动，旧文章偶尔会重新进入视野；
        # 只认最近 max_age_hours 内发布的条目，避免把上个月的公告当新闻补推。
        cutoff = datetime.now(CHINA_TZ) - self._max_age(section)
        stale = [item for item in fresh if item.published and item.published < cutoff]
        if stale:
            logger.info("跳过 %d 条过期新闻（早于 %s）", len(stale), cutoff.isoformat())
        fresh = [
            item
            for item in fresh
            if item.published is None or item.published >= cutoff
        ]
        if not fresh:
            seen.update(item.item_id for item in stale)
            await self._put(KV_SEEN, list(seen)[-SEEN_LIMIT:])
            return
        fresh.sort(key=lambda item: item.published or datetime.now(CHINA_TZ))
        fresh = fresh[: self._max_items(section)]

        origins = [
            str(item.get("origin"))
            for item in subscriptions
            if isinstance(item.get("origin"), str) and item.get("origin")
        ]
        if not origins:
            return

        sent_any = False
        async with create_http_client(self.config, timeout=30.0) as client:
            for item in fresh:
                try:
                    chain = await self._build_chain(item, origins[0], section, client)
                except Exception:
                    logger.warning("整理新闻失败：%s", item.item_id, exc_info=True)
                    continue
                images = sum(1 for comp in chain.chain if isinstance(comp, Comp.Image))
                logger.info(
                    "新闻推送：准备 %s（段 %d，图 %d）标题=%s",
                    item.item_id,
                    len(chain.chain),
                    images,
                    item.title[:40],
                )
                delivered = False
                for origin in origins:
                    if await self._send(origin, chain):
                        delivered = True
                        logger.info("新闻推送：已发送 %s -> %s", item.item_id, origin)
                    else:
                        logger.warning("新闻推送：发送失败 %s -> %s", item.item_id, origin)
                if delivered:
                    sent_any = True
                    seen.add(item.item_id)
                    if item.source == "cn":
                        daily = getattr(self.plugin, "daily", None)
                        if daily is not None:
                            try:
                                await daily.register_from_news(item)
                            except Exception:
                                logger.warning(
                                    "活动登记失败：%s", item.item_id, exc_info=True
                                )

        if sent_any:
            seen.update(item.item_id for item in stale)
            await self._put(KV_SEEN, list(seen)[-SEEN_LIMIT:])
            try:
                count = int(await self._get(KV_SENT_COUNT, 0)) + len(fresh)
            except (TypeError, ValueError):
                count = len(fresh)
            await self._put(KV_SENT_COUNT, count)

    # -------------------------------------------------------------- sending

    async def _send(self, origin: str, chain: MessageChain) -> bool:
        try:
            result = await self.plugin.context.send_message(origin, chain)
        except Exception:
            logger.warning("新闻推送到 %s 失败", origin, exc_info=True)
            return False
        return result is not False

    async def _image_path(self, client: Any, url: str) -> str:
        suffix = Path(urlsplit(url).path).suffix.lower()
        if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
            suffix = ".jpg"
        name = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
        directory = Path(self.plugin.data_dir) / "news_images"
        target = directory / f"{name}{suffix}"
        try:
            if target.exists() and target.stat().st_size > 0:
                if is_valid_image(target):
                    return str(target)
                logger.warning("新闻配图缓存不是有效图片，重新下载：%s", target)
            response = await client.get(url, headers=HTTP_HEADERS)
            response.raise_for_status()
            content = response.content
            if not content or len(content) > 8 * 1024 * 1024:
                return ""
            await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(target.write_bytes, content)
            if not is_valid_image(target):
                logger.warning("新闻配图下载结果不是有效图片：%s", url)
                await asyncio.to_thread(target.unlink, missing_ok=True)
                return ""
            return str(target)
        except Exception:
            logger.warning("新闻配图缓存失败：%s", url, exc_info=True)
            return ""

    async def _jp_cover(self, item: NewsItem) -> str:
        """Fetch the JP detail page and cache its og:image locally.

        The RSS enclosure image is a shared placeholder, so the real thumbnail
        only exists on the detail page.  Only images that contain the entry id
        are used, which keeps generic site banners out of the forward.
        """

        news_id = item.item_id.rsplit(":", 1)[-1]
        try:
            client = self._jp_client()
        except Exception:
            logger.warning("日服封面客户端创建失败", exc_info=True)
            return ""
        try:
            async with client:
                response = await client.get(item.url, headers=HTTP_HEADERS)
                response.raise_for_status()
                match = re.search(
                    r"<meta[^>]+property=[\"']og:image[\"'][^>]+content=[\"']([^\"']+)[\"']",
                    response.text,
                    re.IGNORECASE,
                )
                image_url = match.group(1).strip() if match else ""
                if not image_url:
                    # Some pages carry the thumbnail only as a plain <img>.
                    found = re.search(
                        rf"https://img\.finalfantasyxiv\.com/t/{re.escape(news_id)}\.(?:jpg|jpeg|png|webp)[^\"'\s<]*",
                        response.text,
                        re.IGNORECASE,
                    )
                    image_url = found.group(0) if found else ""
                if not image_url:
                    return ""
                if image_url.startswith("//"):
                    image_url = "https:" + image_url
                elif image_url.startswith("/"):
                    image_url = "https://jp.finalfantasyxiv.com" + image_url
                if not image_url.startswith("http") or news_id not in image_url:
                    return ""
                return await self._image_path(client, image_url)
        except Exception:
            logger.warning("日服封面获取失败：%s", item.item_id, exc_info=True)
            return ""

    # ------------------------------------------------------------- render

    async def _prepare(
        self,
        item: NewsItem,
        umo: str,
        section: dict[str, Any],
        client: Any,
    ) -> tuple[str, str, str]:
        """Return (header, body, local image path) for one news item."""

        title = item.title
        summary = item.summary

        if item.source == "cn" and client is not None:
            detail = await self._cn_detail(client, item)
            if detail:
                summary = detail

        if item.source == "jp" and section.get("translate_jp", True):
            translated_title, translated_body = await self._translate(umo, title, summary)
            if translated_title:
                title = translated_title
            if translated_body:
                summary = translated_body
            else:
                summary = _shorten(summary)

        summary = _shorten(summary)
        flag = "🇨🇳 国服" if item.source == "cn" else "🌐 国际服"
        when = (
            item.published.astimezone(CHINA_TZ).strftime("%m-%d %H:%M")
            if item.published
            else ""
        )
        header = f"📰 【{flag}】{title}"
        if when:
            header += f"\n🕐 {when}" + (" · 北京时间" if item.source == "jp" else "")

        parts = []
        if summary:
            parts.append(summary)
        parts.append(f"🔗 {item.url}")
        body = "\n\n".join(parts)

        image_path = ""
        if section.get("include_images"):
            if item.image_url and client is not None:
                image_path = await self._image_path(client, item.image_url)
            elif item.source == "jp":
                image_path = await self._jp_cover(item)
        return header, body, image_path

    async def _build_chain(
        self,
        item: NewsItem,
        umo: str,
        section: dict[str, Any],
        client: Any,
    ) -> MessageChain:
        if item.source == "cn" and self._is_version_note(item.title):
            note_chain = await self._build_note_chain(item, client)
            if note_chain is not None:
                return note_chain

        header, body, image_path = await self._prepare(item, umo, section, client)
        chain = MessageChain()
        chain.chain.append(Comp.Plain(header))
        if image_path:
            try:
                chain.chain.append(Comp.Image.fromFileSystem(image_path))
            except Exception:
                logger.debug("新闻配图组件创建失败", exc_info=True)
        chain.chain.append(Comp.Plain("\n" + body))
        return chain

    @staticmethod
    def _is_version_note(title: str) -> bool:
        return "更新笔记" in title and bool(re.search(r"\d+\.\d+", title))

    async def _build_note_chain(
        self,
        item: NewsItem,
        client: Any,
    ) -> MessageChain | None:
        """更新笔记：标题 + 整页长图 + 链接；截图失败就只发标题和链接。"""

        news_id = item.item_id.split(":", 1)[-1]
        try:
            response = await client.get(
                NEWS_DETAIL_URL,
                params={"gameCode": "ff", "id": int(news_id)},
                headers=HTTP_HEADERS,
            )
            response.raise_for_status()
            payload = response.json()
            content = str((payload.get("Data") or {}).get("Content") or "")
        except Exception:
            logger.warning("更新笔记详情获取失败：%s", news_id, exc_info=True)
            content = ""

        when = item.published.astimezone(CHINA_TZ).strftime("%m-%d %H:%M") if item.published else ""
        header = f"📰 【🇨🇳 国服】{item.title}"
        if when:
            header += f"\n🕐 {when}"

        image_path = ""
        if content:
            try:
                from .ffxiv import FFXIVService

                template = FFXIVService.render_note_html(content)
                rendered = await self.plugin.html_render(
                    template,
                    {},
                    return_url=False,
                    options={"type": "png", "full_page": True},
                )
                image_path = await self._persist_note_image(rendered, news_id)
            except Exception:
                logger.warning("更新笔记截图失败：%s", news_id, exc_info=True)

        chain = MessageChain()
        chain.chain.append(Comp.Plain(header))
        if image_path:
            try:
                chain.chain.append(Comp.Image.fromFileSystem(image_path))
            except Exception:
                logger.debug("更新笔记图片组件创建失败", exc_info=True)
        chain.chain.append(Comp.Plain(f"\n🔗 {item.url}"))
        return chain

    async def _persist_note_image(self, rendered: Any, news_id: str) -> str:
        if not rendered:
            return ""
        source = str(rendered)
        if source.startswith(("http://", "https://")):
            return source
        path = Path(source)
        if not await asyncio.to_thread(path.exists):
            return ""
        if not await asyncio.to_thread(is_valid_image, path):
            logger.warning("更新笔记截图不是有效图片：%s", path)
            return ""
        target_dir = Path(self.plugin.data_dir) / "generated" / "notes"
        await asyncio.to_thread(target_dir.mkdir, parents=True, exist_ok=True)
        target = target_dir / f"{news_id}.png"
        await asyncio.to_thread(shutil.copy2, path, target)
        return str(target)

    # ------------------------------------------------------------- sources

    async def _fetch_cn(self, client: Any, limit: int = 20) -> list[NewsItem]:
        self.last_errors.pop("cn", None)
        try:
            response = await client.get(
                NEWS_LIST_URL,
                params={
                    "gameCode": "ff",
                    "CategoryCode": NEWS_CATEGORY_CODES,
                    "pageIndex": 0,
                    "pageSize": limit,
                },
                headers=HTTP_HEADERS,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            self.last_errors["cn"] = f"{type(exc).__name__}: {exc}"[:200]
            logger.warning("国服新闻列表获取失败", exc_info=True)
            return []
        if str(payload.get("Code")) != "0":
            logger.warning("国服新闻接口返回异常：%s", payload.get("Message"))
            return []
        items: list[NewsItem] = []
        for raw in payload.get("Data") or []:
            if not isinstance(raw, dict):
                continue
            news_id = raw.get("Id")
            if news_id is None:
                continue
            items.append(
                NewsItem(
                    item_id=f"cn:{news_id}",
                    source="cn",
                    title=html.unescape(str(raw.get("Title") or "未命名公告")).strip(),
                    url=self._cn_url(raw),
                    published=self._parse_cn_time(raw.get("PublishDate")),
                    summary=html.unescape(str(raw.get("Summary") or "")).strip(),
                    image_url=str(raw.get("HomeImagePath") or "").strip(),
                ),
            )
        # 接口按 SortIndex 排，置顶的维护公告会排在更新笔记前面，这里统一按发布时间倒序。
        items.sort(
            key=lambda item: item.published or datetime(1970, 1, 1, tzinfo=CHINA_TZ),
            reverse=True,
        )
        return items

    @staticmethod
    def _cn_url(raw: dict[str, Any]) -> str:
        out_link = str(raw.get("OutLink") or "").strip()
        if out_link:
            return out_link
        return f"{CN_NEWS_BASE_URL}/{raw.get('Id')}"

    @staticmethod
    def _parse_cn_time(value: Any) -> datetime | None:
        text = str(value or "").strip().replace("/", "-")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(text, fmt).replace(tzinfo=CHINA_TZ)
            except ValueError:
                continue
        return None

    async def _cn_detail(self, client: Any, item: NewsItem) -> str:
        news_id = item.item_id.split(":", 1)[-1]
        try:
            response = await client.get(
                NEWS_DETAIL_URL,
                params={"gameCode": "ff", "id": int(news_id)},
                headers=HTTP_HEADERS,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception:
            logger.debug("国服新闻详情获取失败：%s", news_id, exc_info=True)
            return ""
        if str(payload.get("Code")) != "0":
            return ""
        content = str((payload.get("Data") or {}).get("Content") or "")
        return _shorten(_strip_html(content)) or item.summary

    def _jp_client(self) -> httpx.AsyncClient:
        """Build a client for Lodestone, optionally through its own proxy.

        The JP site sits behind CloudFront and rejects datacenter IPs, so this
        source may need a different egress than the CN API.
        """

        proxy = str(self.section().get("jp_proxy_url") or "").strip()
        if not proxy:
            # Fall back to the plugin-wide proxy so a single setting is enough.
            proxy = str(self.config.get("proxy_url") or "").strip()
        common: dict[str, Any] = {
            "timeout": 30.0,
            "headers": HTTP_HEADERS,
            "follow_redirects": True,
        }
        if not proxy:
            return httpx.AsyncClient(**common)
        try:
            return httpx.AsyncClient(proxy=proxy, **common)
        except TypeError:
            # httpx < 0.26 spells the argument differently.
            return httpx.AsyncClient(proxies=proxy, **common)

    async def _fetch_jp(self) -> list[NewsItem]:
        self.last_errors.pop("jp", None)
        items: list[NewsItem] = []
        try:
            client = self._jp_client()
        except Exception as exc:
            self.last_errors["jp"] = f"proxy: {type(exc).__name__}: {exc}"[:200]
            logger.warning("日服 RSS 客户端创建失败", exc_info=True)
            return []
        async with client:
            for kind, url in (("news", JP_NEWS_XML), ("topics", JP_TOPICS_XML)):
                try:
                    response = await client.get(url, headers=HTTP_HEADERS)
                    response.raise_for_status()
                    root = ET.fromstring(response.content)
                except Exception as exc:
                    self.last_errors["jp"] = f"{kind}: {type(exc).__name__}: {exc}"[:200]
                    logger.warning("日服 %s RSS 获取失败", kind, exc_info=True)
                    continue
                for entry in root.findall(f"{ATOM}entry"):
                    link = ""
                    for node in entry.findall(f"{ATOM}link"):
                        if node.get("rel") == "alternate":
                            link = str(node.get("href") or "")
                            break
                    if not link:
                        continue
                    title = html.unescape(
                        (entry.findtext(f"{ATOM}title") or "").strip(),
                    )
                    if not title:
                        continue
                    content = entry.findtext(f"{ATOM}content") or ""
                    summary = _strip_html(content) or html.unescape(
                        entry.findtext(f"{ATOM}summary") or "",
                    )
                    items.append(
                        NewsItem(
                            item_id=f"jp:{kind}:{link.rsplit('/', 1)[-1]}",
                            source="jp",
                            title=title,
                            url=link,
                            published=self._parse_atom_time(entry.findtext(f"{ATOM}published")),
                            summary=summary,
                        ),
                    )
        items.sort(key=lambda item: item.published or datetime.now(CHINA_TZ), reverse=True)
        return items

    @staticmethod
    def _parse_atom_time(value: Any) -> datetime | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=CHINA_TZ)
        return parsed

    # ----------------------------------------------------------- translate

    def _glossary_hint(self, text: str) -> str:
        """Only inject terms that actually appear in this item."""

        mapping = dict(GLOSSARY)
        extra = self.section().get("glossary")
        if isinstance(extra, str):
            for line in extra.splitlines():
                if "=" not in line:
                    continue
                source, _, target = line.partition("=")
                source, target = source.strip(), target.strip()
                if source and target:
                    mapping[source] = target
        hits = [
            f"{source} → {target}"
            for source, target in mapping.items()
            if source in text
        ]
        if not hits:
            return ""
        return "以下专有名词必须使用给定的官方译名：\n" + "\n".join(hits[:20]) + "\n"

    async def _translate(self, umo: str, title: str, body: str) -> tuple[str, str]:
        prompt = TRANSLATE_PROMPT.format(
            glossary=self._glossary_hint(f"{title}\n{body}"),
            title=title,
            body=_shorten(body, 800),
        )
        try:
            text = await asyncio.wait_for(self._call_model(umo, prompt), timeout=45)
        except asyncio.TimeoutError:
            logger.warning("日文翻译超时，本轮回退原文。")
            return "", ""
        except Exception:
            logger.warning("日文翻译失败，本轮回退原文。", exc_info=True)
            return "", ""
        if not text:
            logger.warning("日文翻译跳过：模型没有返回内容")
            return "", ""
        if len(text) > 4000:
            logger.warning("日文翻译跳过：返回内容过长（%d 字）", len(text))
            return "", ""
        lines = [line.strip() for line in text.splitlines()]
        lines = [line for line in lines if line]
        if not lines:
            return "", ""
        if len(lines) == 1:
            return lines[0], ""
        return lines[0], "\n".join(lines[1:])

    async def _call_model(self, umo: str, prompt: str) -> str:
        provider = None
        try:
            provider = await self.plugin.context.get_using_provider_async(umo)
        except AttributeError:
            provider = None
        if provider is None:
            # Older AstrBot builds only expose the synchronous accessor.
            try:
                provider = self.plugin.context.get_using_provider(umo)
            except Exception:
                provider = None
        if provider is None:
            logger.warning("日文翻译跳过：当前会话没有可用的 LLM Provider")
            return ""
        response = await provider.text_chat(
            prompt=prompt,
            system_prompt="你是严谨的游戏公告翻译，只输出译文本身。",
        )
        return str(getattr(response, "completion_text", "") or "").strip()
