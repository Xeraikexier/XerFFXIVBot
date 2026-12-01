"""房屋计时状态：自动识别官方公告的暂停/恢复，给每日播报提供一行状态。

自动查询石之家、绑定 uuid、@ 提醒等功能因为网关的 JS 挑战无法稳定运行，
暂时下线；这里只保留计时状态的维护与展示。
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from .ffxiv import CHINA_TZ, NEWS_CATEGORY_CODES, NEWS_DETAIL_URL, NEWS_LIST_URL
from .http import create_http_client

KV_STATE = "house_timer_state"
KV_SYNC = "house_sync_at"

DISABLED_TEXT = (
    "⏸️ 房屋自动查询功能已暂停（石之家网关有反爬校验）。"
    "计时状态仍会随官方公告自动更新，并在每日播报里显示。"
)


class HouseService:
    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    # ------------------------------------------------------------------ 配置

    @property
    def config(self) -> Any:
        return self.plugin.config

    def section(self) -> dict[str, Any]:
        value = self.config.get("house_push")
        return value if isinstance(value, dict) else {}

    def enabled(self) -> bool:
        return bool(self.section().get("enabled", True))

    # -------------------------------------------------------------------- KV

    async def _get(self, key: str, default: Any) -> Any:
        try:
            return await self.plugin.get_kv_data(key, default)
        except Exception:
            logger.warning("读取房屋 KV 失败：%s", key, exc_info=True)
            return default

    async def _put(self, key: str, value: Any) -> None:
        try:
            await self.plugin.put_kv_data(key, value)
        except Exception:
            logger.warning("写入房屋 KV 失败：%s", key, exc_info=True)

    async def timer_state(self) -> dict[str, Any]:
        value = await self._get(KV_STATE, {})
        return value if isinstance(value, dict) else {}

    @staticmethod
    def is_paused(state: dict[str, Any] | None = None) -> bool:
        state = state if state is not None else {}
        return str(state.get("status") or "running") == "paused"

    # ---------------------------------------------------------------- 命令

    async def handle(self, event: AstrMessageEvent, action: str, argument: str) -> str:
        action = action.casefold()
        if action == "timer":
            return await self._timer_command(event, argument)
        if action == "status":
            return await self._status()
        return DISABLED_TEXT

    async def _status(self) -> str:
        state = await self.timer_state()
        intervals = state.get("intervals") or []
        return "\n".join(
            [
                "🏠 房屋计时状态",
                f"当前：{'已暂停' if self.is_paused(state) else '运行中'}",
                f"暂停记录：{len(intervals)} 段",
                "自动查询：已暂停",
            ],
        )

    async def _timer_command(self, event: AstrMessageEvent, argument: str) -> str:
        if not event.get_group_id() or not event.is_admin():
            return "❌ 计时状态调整仅允许群管理员在群聊中操作。"
        action = argument.strip().casefold()
        state = await self.timer_state()
        today = datetime.now(CHINA_TZ).date().isoformat()

        if action == "pause":
            if self.is_paused(state):
                return "ℹ️ 计时已经是暂停状态。"
            intervals = list(state.get("intervals") or [])
            intervals.append({"start": today, "end": ""})
            await self._put(
                KV_STATE,
                {"status": "paused", "intervals": intervals, "updated_at": today},
            )
            return "✅ 已标记为暂停，每日播报里会显示。"
        if action == "resume":
            if not self.is_paused(state):
                return "ℹ️ 计时本来就在运行。"
            intervals = list(state.get("intervals") or [])
            if intervals and not intervals[-1].get("end"):
                intervals[-1]["end"] = today
            await self._put(
                KV_STATE,
                {"status": "running", "intervals": intervals, "updated_at": today},
            )
            return "✅ 已恢复计时。"
        if action == "status":
            return await self._status()
        return "用法：/ff14 house timer pause|resume|status"

    # ------------------------------------------------------------ 公告同步

    async def _recent_news(self) -> list[dict[str, Any]]:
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
        return [
            {
                "id": raw.get("Id"),
                "title": str(raw.get("Title") or ""),
                "date": str(raw.get("PublishDate") or ""),
            }
            for raw in rows
            if isinstance(raw, dict) and raw.get("Id") is not None
        ]

    async def _news_detail(self, news_id: Any) -> str:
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

    async def sync_announcement_state(self) -> None:
        """读最近公告，自动切换计时暂停/恢复状态（不 @ 任何人）。"""

        if not self.enabled():
            return
        if not bool(self.section().get("auto_timer", True)):
            return
        try:
            items = await self._recent_news()
        except Exception:
            logger.warning("房屋公告拉取失败", exc_info=True)
            return
        target = next(
            (
                item
                for item in items
                if "房屋" in item["title"] and "拆除" in item["title"]
            ),
            None,
        )
        if target is None:
            return

        state = await self.timer_state()
        if str(state.get("announcement_id")) == str(target["id"]):
            await self._maybe_resume(state)
            return

        title = target["title"]
        today = datetime.now(CHINA_TZ).date()
        if any(word in title for word in ("暂停", "停止", "关闭")):
            if not self.is_paused(state):
                intervals = list(state.get("intervals") or [])
                intervals.append(
                    {"start": self._publish_date(target["date"]) or today.isoformat(), "end": ""},
                )
                await self._put(
                    KV_STATE,
                    {
                        "status": "paused",
                        "intervals": intervals,
                        "announcement_id": target["id"],
                        "updated_at": today.isoformat(),
                    },
                )
                logger.info("房屋计时：根据公告切换为暂停（%s）", target["title"])
            return
        if any(word in title for word in ("重新开放", "恢复", "开启")):
            detail = await self._news_detail(target["id"])
            start, _ = self.plugin.ffxiv.parse_maintenance_time(
                detail or title,
                datetime.now(CHINA_TZ),
            )
            if start and start > datetime.now(CHINA_TZ):
                state["announcement_id"] = target["id"]
                state["pending_resume_at"] = start.isoformat()
                await self._put(KV_STATE, state)
                return
            await self._apply_resume(state, target["id"], today)

    async def _maybe_resume(self, state: dict[str, Any]) -> None:
        pending = str(state.get("pending_resume_at") or "")
        if not pending:
            return
        try:
            resume_at = datetime.fromisoformat(pending)
        except ValueError:
            return
        if datetime.now(CHINA_TZ) >= resume_at:
            await self._apply_resume(state, state.get("announcement_id"), resume_at.date())

    async def _apply_resume(
        self,
        state: dict[str, Any],
        announcement_id: Any,
        resume_date: date,
    ) -> None:
        intervals = list(state.get("intervals") or [])
        if intervals and not intervals[-1].get("end"):
            intervals[-1]["end"] = resume_date.isoformat()
        await self._put(
            KV_STATE,
            {
                "status": "running",
                "intervals": intervals,
                "announcement_id": announcement_id,
                "updated_at": datetime.now(CHINA_TZ).date().isoformat(),
            },
        )
        logger.info("房屋计时：根据公告恢复运行")

    @staticmethod
    def _publish_date(value: Any) -> str:
        text = str(value or "").strip().replace("/", "-")[:10]
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            return ""

    # ---------------------------------------------------------------- 播报

    async def broadcast_line(self) -> str:
        """给每日播报提供一行计时状态。"""

        state = await self.timer_state()
        if not self.is_paused(state):
            return ""
        return "房屋自动拆除计时仍处于暂停状态。"

    async def tick(self) -> None:
        """每小时最多同步一次公告，避免每分钟都去打接口。"""

        now = datetime.now(CHINA_TZ)
        last = str(await self._get(KV_SYNC, "") or "")
        if last:
            try:
                last_at = datetime.fromisoformat(last)
            except ValueError:
                last_at = None
            if last_at and (now - last_at).total_seconds() < 3600:
                return
        await self._put(KV_SYNC, now.isoformat(timespec="seconds"))
        await self.sync_announcement_state()
