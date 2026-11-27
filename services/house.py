"""房屋自动拆除提醒：绑定石之家 uuid，按最近登录日期做倒计时。"""

from __future__ import annotations

import asyncio
import re
import uuid as uuid_lib
from datetime import date, datetime
from typing import Any

import httpx
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain

from .ffxiv import CHINA_TZ, NEWS_CATEGORY_CODES, NEWS_DETAIL_URL, NEWS_LIST_URL
from .http import create_http_client

USERINFO_URL = "https://apiff14risingstones.web.sdo.com/api/home/userInfo/getUserInfo"
REFERER = "https://ff14risingstones.web.sdo.com/"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

KV_BINDINGS = "house_bindings"
KV_STATE = "house_timer_state"
KV_ADMIN_NOTICE = "house_admin_notice"

THRESHOLDS = (15, 30, 35, 40)
DAILY_AFTER = 40
DEMOLISH_DAYS = 45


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

    def cookie(self) -> str:
        value = str(self.section().get("cookie") or "")
        value = value.strip().strip('"').strip("'")
        if value.lower().startswith("cookie:"):
            value = value.split(":", 1)[1].strip()
        # DevTools 的 Cookies 表格复制出来常带换行，按分号边界拼回一行。
        pieces = [part.strip() for part in value.replace("\r\n", "\n").split("\n") if part.strip()]
        merged = ""
        for piece in pieces:
            if not merged:
                merged = piece
            elif merged.endswith(";"):
                merged += " " + piece
            else:
                merged += piece
        return merged.rstrip(";").strip()

    def max_bindings(self) -> int:
        try:
            value = int(self.section().get("max_bindings", 3))
        except (TypeError, ValueError):
            value = 3
        return min(max(value, 1), 10)

    def send_time(self) -> tuple[int, int]:
        hour = int(self.section().get("hour", 22) or 22)
        minute = int(self.section().get("minute", 40) or 40)
        return min(max(hour, 0), 23), min(max(minute, 0), 59)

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

    async def bindings(self) -> list[dict[str, Any]]:
        value = await self._get(KV_BINDINGS, [])
        return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []

    async def timer_state(self) -> dict[str, Any]:
        value = await self._get(KV_STATE, {})
        return value if isinstance(value, dict) else {}

    def is_paused(self, state: dict[str, Any] | None = None) -> bool:
        state = state if state is not None else {}
        return str(state.get("status") or "running") == "paused"

    # ---------------------------------------------------------------- 命令

    async def handle(self, event: AstrMessageEvent, action: str, argument: str) -> str:
        action = action.casefold()
        if action == "timer":
            return await self._timer_command(event, argument)
        if action == "on":
            return await self._toggle(event, True)
        if action == "off":
            return await self._toggle(event, False)
        if action == "list":
            return await self._list(event)
        if action == "bind":
            return await self._bind(event, argument)
        if action == "unbind":
            return await self._unbind(event, argument)
        if action == "test":
            return await self._test(event, argument)
        if action == "debug":
            return await self._debug(event, argument)
        if action == "status":
            return await self._status(event)
        return (
            "用法：/ff14 house bind <uuid>｜unbind <uuid>｜list｜on｜off｜status"
            "｜test <uuid>｜debug [uuid]｜timer pause|resume|status"
        )

    async def _toggle(self, event: AstrMessageEvent, enable: bool) -> str:
        if event.get_group_id() and not event.is_admin():
            return "❌ 本群开关房屋提醒仅允许群管理员操作。"
        origin = event.unified_msg_origin
        rows = await self.bindings()
        changed = False
        for row in rows:
            if row.get("origin") == origin:
                row["enabled"] = enable
                changed = True
        if not changed:
            return "ℹ️ 本群还没有绑定任何角色。"
        await self._put(KV_BINDINGS, rows)
        return f"✅ 已{'开启' if enable else '关闭'}本群的房屋提醒。"

    async def _bind(self, event: AstrMessageEvent, argument: str) -> str:
        target = argument.strip()
        if not target.isdigit():
            return "用法：/ff14 house bind <石之家 uuid>，uid 在个人主页地址里。"
        if not self.cookie():
            return "⚙️ 插件后台还没填石之家 Cookie，请联系管理员。"

        origin = event.unified_msg_origin
        qq = event.get_sender_id()
        rows = await self.bindings()
        mine = [row for row in rows if row.get("qq") == qq]
        if len(mine) >= self.max_bindings():
            return f"❌ 每人最多绑定 {self.max_bindings()} 个角色。"
        if any(row.get("qq") == qq and row.get("uuid") == target for row in rows):
            return "✅ 这个角色已经绑定过了。"

        info = await self.fetch_userinfo(target)
        if info is None:
            return "❌ 查不到这个 uuid，请确认地址里的 uuid 是否正确。"
        if info.get("error"):
            return f"❌ 查询失败：{info['error']}"

        rows.append(
            {
                "qq": qq,
                "uuid": target,
                "name": info.get("character_name") or "未知角色",
                "origin": origin,
                "enabled": True,
                "notified": {},
                "bound_at": datetime.now(CHINA_TZ).isoformat(timespec="seconds"),
            },
        )
        await self._put(KV_BINDINGS, rows)
        return (
            f"✅ 已绑定「{info.get('character_name') or target}」"
            f"（{target}），每天 {self.send_time()[0]:02d}:{self.send_time()[1]:02d} 检查。"
        )

    async def _unbind(self, event: AstrMessageEvent, argument: str) -> str:
        target = argument.strip()
        if not target:
            return "用法：/ff14 house unbind <uuid>"
        qq = event.get_sender_id()
        rows = await self.bindings()
        remaining = [
            row for row in rows if not (row.get("qq") == qq and row.get("uuid") == target)
        ]
        if len(remaining) == len(rows):
            return "ℹ️ 没有找到这条绑定。"
        await self._put(KV_BINDINGS, remaining)
        return f"✅ 已解绑 {target}，相关记录也删除了。"

    async def _list(self, event: AstrMessageEvent) -> str:
        qq = event.get_sender_id()
        rows = [row for row in await self.bindings() if row.get("qq") == qq]
        if not rows:
            return "📭 你还没有绑定角色，用 /ff14 house bind <uuid> 绑定。"
        lines = ["🏠 你的房屋提醒绑定"]
        for row in rows:
            state = "开启" if row.get("enabled", True) else "关闭"
            lines.append(
                f"· {row.get('name')}（{row.get('uuid')}）· {state}",
            )
        return "\n".join(lines)

    async def _status(self, event: AstrMessageEvent) -> str:
        rows = await self.bindings()
        state = await self.timer_state()
        hour, minute = self.send_time()
        return "\n".join(
            [
                "🏠 房屋提醒状态",
                f"本群绑定：{len([r for r in rows if r.get('origin') == event.unified_msg_origin])} 个",
                f"全局绑定：{len(rows)} 个",
                f"检查时间：每天 {hour:02d}:{minute:02d}",
                f"计时状态：{'已暂停' if self.is_paused(state) else '运行中'}",
                f"Cookie：{'已配置' if self.cookie() else '未配置'}",
            ],
        )

    async def _test(self, event: AstrMessageEvent, argument: str) -> str:
        if event.get_group_id() and not event.is_admin():
            return "❌ 测试仅允许群管理员操作。"
        target = argument.strip()
        if not target.isdigit():
            return "用法：/ff14 house test <uuid>"
        info = await self.fetch_userinfo(target)
        if info is None:
            return "❌ 查询失败，检查 uuid 或 Cookie。"
        if info.get("error"):
            return f"❌ 查询失败：{info['error']}"
        last = self._parse_date(info.get("last_login_time"))
        if not last:
            return "❌ 没有读到最近登录时间，可能对方关闭了公开。"
        days = self.compute_days(last, datetime.now(CHINA_TZ).date(), await self.timer_state())
        return (
            f"🧪 {info.get('character_name')}（{target}）\n"
            f"最近登录：{last.isoformat()}（{days} 天前，已扣除暂停）\n"
            f"当前提醒档位：{self._threshold_text(days)}"
        )

    async def _debug(self, event: AstrMessageEvent, argument: str) -> str:
        if event.get_group_id() and not event.is_admin():
            return "❌ 诊断仅允许群管理员操作。"
        cookie = self.cookie()
        names = [
            part.split("=", 1)[0].strip()
            for part in cookie.split(";")
            if "=" in part
        ]
        lines = [
            "🔍 房屋查询诊断",
            f"Cookie 长度：{len(cookie)}",
            f"字段：{', '.join(names) if names else '（空）'}",
            f"userinfo：{'有' if 'userinfo' in names else '缺'}",
            f"ff14risingstones：{'有' if 'ff14risingstones' in names else '缺'}",
        ]
        target = argument.strip()
        if target.isdigit():
            lines.append(f"变体 1（带 uuid）：{await self._probe(target, False)}")
            lines.append(f"变体 2（不带 uuid）：{await self._probe(target, True)}")
        return "\n".join(lines)

    async def _probe(self, uid: str, omit_uuid: bool) -> str:
        """诊断用：用不同参数组合试一次，返回 code + msg。"""

        headers = self._headers()
        params = {"tempsuid": str(uuid_lib.uuid4())}
        if not omit_uuid:
            params["uuid"] = uid
        try:
            client = self._client()
            async with client:
                response = await client.get(USERINFO_URL, params=params, headers=headers)
                payload = response.json()
        except Exception as exc:
            return f"请求异常 {type(exc).__name__}"
        code = payload.get("code")
        msg = payload.get("msg") or ""
        if str(code) == "10000":
            data = payload.get("data") or {}
            return f"成功（{data.get('character_name') or '无名字'}）"
        return f"{code} {msg}"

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
            return "✅ 已标记为暂停，期间不再提醒，每日播报里会显示。"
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
            await self._broadcast_resume()
            return "✅ 已恢复计时，并通知所有绑定用户进一次房屋。"
        if action == "status":
            intervals = state.get("intervals") or []
            return (
                f"🏠 计时状态：{'已暂停' if self.is_paused(state) else '运行中'}\n"
                f"暂停记录：{len(intervals)} 段"
            )
        return "用法：/ff14 house timer pause|resume|status"

    async def _broadcast_resume(self) -> None:
        rows = await self.bindings()
        for row in rows:
            origin = row.get("origin")
            qq = row.get("qq")
            if not origin or not qq:
                continue
            try:
                from astrbot.api import message_components as Comp

                chain = MessageChain(
                    [
                        Comp.At(qq=qq),
                        Comp.Plain(" 房屋自动拆除计时已恢复，记得进一次房屋。"),
                    ],
                )
                await self.plugin.context.send_message(origin, chain)
                await asyncio.sleep(2)
            except Exception:
                logger.warning("恢复提醒发送失败：%s", origin, exc_info=True)

    # ---------------------------------------------------------------- 计算

    @staticmethod
    def _parse_date(value: Any) -> date | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None

    @staticmethod
    def compute_days(last_login: date, today: date, state: dict[str, Any]) -> int:
        days = (today - last_login).days
        for interval in state.get("intervals") or []:
            try:
                start = date.fromisoformat(str(interval.get("start"))[:10])
                end_text = str(interval.get("end") or "")[:10]
                end = date.fromisoformat(end_text) if end_text else today
            except ValueError:
                continue
            overlap_start = max(start, last_login)
            overlap_end = min(end, today)
            if overlap_end > overlap_start:
                days -= (overlap_end - overlap_start).days
        return max(days, 0)

    @staticmethod
    def _threshold_text(days: int) -> str:
        if days >= DEMOLISH_DAYS:
            return "已超过 45 天"
        if days > DAILY_AFTER:
            return "每日提醒"
        if days in THRESHOLDS:
            return f"第 {days} 天提醒"
        return "未到提醒节点"

    # ---------------------------------------------------------------- 抓取

    def user_agent(self) -> str:
        value = str(self.section().get("user_agent") or "").strip()
        return value or UA

    def _headers(self) -> dict[str, str]:
        agent = self.user_agent()
        return {
            "User-Agent": agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Origin": REFERER.rstrip("/"),
            "Referer": REFERER,
            "sec-ch-ua": '"Chromium";v="126", "Google Chrome";v="126", "Not.A/Brand";v="99"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-site",
            "Priority": "u=1, i",
            "Cookie": self.cookie(),
        }

    async def fetch_userinfo(self, uid: str) -> dict[str, Any] | None:
        cookie = self.cookie()
        if not cookie:
            return {"error": "未配置 Cookie"}
        params = {"uuid": uid, "tempsuid": str(uuid_lib.uuid4())}
        try:
            # 石之家是国服站点，必须直连；走插件的 proxy_url（通常是出国代理）会被判成异常登录。
            client = self._client()
            async with client:
                response = await client.get(USERINFO_URL, params=params, headers=self._headers())
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            logger.warning("房屋查询失败：%s", exc, exc_info=True)
            return {"error": f"{type(exc).__name__}"}
        if str(payload.get("code")) != "10000":
            return {"error": str(payload.get("msg") or "接口返回异常")}
        data = payload.get("data")
        return data if isinstance(data, dict) else {"error": "返回数据为空"}

    def _client(self) -> httpx.AsyncClient:
        try:
            return httpx.AsyncClient(
                timeout=20.0,
                follow_redirects=True,
                trust_env=False,
                http2=True,
                headers={"User-Agent": self.user_agent()},
            )
        except ImportError:
            return httpx.AsyncClient(
                timeout=20.0,
                follow_redirects=True,
                trust_env=False,
                headers={"User-Agent": self.user_agent()},
            )

    # ---------------------------------------------------------------- 定时

    async def tick(self) -> None:
        if not self.enabled():
            return
        hour, minute = self.send_time()
        now = datetime.now(CHINA_TZ)
        if now.hour != hour or now.minute != minute:
            return
        try:
            await self.sync_announcement_state()
        except Exception:
            logger.warning("房屋计时公告同步失败", exc_info=True)
        rows = await self.bindings()
        if not rows:
            return
        state = await self.timer_state()
        if self.is_paused(state):
            return

        today = now.date()
        for row in rows:
            if not row.get("enabled", True):
                continue
            uid = str(row.get("uuid") or "")
            if not uid:
                continue
            try:
                await self._check_one(row, today, state)
            except Exception:
                logger.warning("房屋检查失败：%s", uid, exc_info=True)
            await asyncio.sleep(2)

    async def _check_one(
        self,
        row: dict[str, Any],
        today: date,
        state: dict[str, Any],
    ) -> None:
        info = await self.fetch_userinfo(str(row.get("uuid")))
        if info is None:
            return
        if info.get("error"):
            if "Cookie" in str(info["error"]) or "登录" in str(info["error"]):
                await self._notify_admin(row)
            return
        last = self._parse_date(info.get("last_login_time"))
        if not last:
            return
        days = self.compute_days(last, today, state)
        if days >= DEMOLISH_DAYS:
            return

        notified = row.setdefault("notified", {})
        remind = False
        if days in THRESHOLDS:
            key = f"d{days}"
            if notified.get(key) != last.isoformat():
                notified[key] = last.isoformat()
                remind = True
        elif DAILY_AFTER < days < DEMOLISH_DAYS:
            key = "daily"
            if notified.get(key) != today.isoformat():
                notified[key] = today.isoformat()
                remind = True
        if not remind:
            return

        await self._send_reminder(row, days)
        rows = await self.bindings()
        for item in rows:
            if item.get("qq") == row.get("qq") and item.get("uuid") == row.get("uuid"):
                item["notified"] = notified
        await self._put(KV_BINDINGS, rows)

    async def _send_reminder(self, row: dict[str, Any], days: int) -> None:
        origin = str(row.get("origin") or "")
        qq = str(row.get("qq") or "")
        if not origin or not qq:
            return
        left = DEMOLISH_DAYS - days
        from astrbot.api import message_components as Comp

        text = (
            f" 房屋提醒：距上次登录已 {days} 天，"
            f"再过 {left} 天未登录房屋会被回收。"
        )
        try:
            chain = MessageChain([Comp.At(qq=qq), Comp.Plain(text)])
            await self.plugin.context.send_message(origin, chain)
            await asyncio.sleep(2)
        except Exception:
            logger.warning("房屋提醒发送失败：%s", origin, exc_info=True)

    async def _notify_admin(self, row: dict[str, Any]) -> None:
        today = datetime.now(CHINA_TZ).date().isoformat()
        if await self._get(KV_ADMIN_NOTICE, "") == today:
            return
        await self._put(KV_ADMIN_NOTICE, today)
        origin = str(row.get("origin") or "")
        if not origin:
            return
        admins = self._admin_ids()
        from astrbot.api import message_components as Comp

        chain = MessageChain()
        for admin in admins[:3]:
            chain.chain.append(Comp.At(qq=admin))
        chain.chain.append(
            Comp.Plain(" 石之家 Cookie 可能失效了，房屋提醒暂时查不到数据，请重新粘贴。"),
        )
        try:
            await self.plugin.context.send_message(origin, chain)
        except Exception:
            logger.warning("管理员提醒发送失败", exc_info=True)

    def _admin_ids(self) -> list[str]:
        try:
            config = self.plugin.context.get_config()
            value = config.get("admins_id") or []
            return [str(item) for item in value if item]
        except Exception:
            return []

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
        text = re.sub(r"<[^>]+>", "", content).replace("&nbsp;", " ")
        return re.sub(r"\s+", " ", text).strip()

    async def sync_announcement_state(self) -> None:
        """读最近公告，自动切换计时暂停/恢复状态。"""

        if not bool(self.section().get("auto_timer", True)):
            return
        items = await self._recent_news()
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
                logger.info("房屋计时：公告显示 %s 恢复，先挂起", start)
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
        await self._broadcast_resume()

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
