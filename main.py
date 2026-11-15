"""卫戍协议助手：森空岛扫码绑定 / 战绩查询 / 新对局自动播报。"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import qrcode

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools, register

try:
    from .renderer import WeizhuRenderer
    from .skland import SklandAuthError, SklandClient, SklandError, qr_finish, qr_poll, qr_start
except ImportError:  # 兼容以非包方式加载
    from renderer import WeizhuRenderer
    from skland import SklandAuthError, SklandClient, SklandError, qr_finish, qr_poll, qr_start


def _game_ts(record) -> int:
    try:
        return int(record.get("gameEndTs") or 0)
    except Exception:  # noqa: BLE001
        return 0


@register(
    "astrbot_plugin_weizhu",
    "Hakuin123",
    "卫戍协议助手：森空岛扫码绑定，查询战绩并自动播报新对局",
    "v1.0.0",
)
class WeizhuPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.proxy = str(config.get("proxy", "") or "").strip()
        try:
            self.poll_interval = max(120, int(config.get("poll_interval_seconds", 300) or 300))
        except (TypeError, ValueError):
            self.poll_interval = 300
        try:
            self.max_push = max(1, int(config.get("max_push_per_round", 3) or 3))
        except (TypeError, ValueError):
            self.max_push = 3
        try:
            self.qr_timeout = max(30, int(config.get("qr_timeout_seconds", 100) or 100))
        except (TypeError, ValueError):
            self.qr_timeout = 100
        self.push_default = bool(config.get("push_enabled_default", True))
        raw_admins = config.get("admin_ids", "1423687955")
        if isinstance(raw_admins, (list, tuple)):
            self.admin_ids = [str(x).strip() for x in raw_admins if str(x).strip()]
        else:
            self.admin_ids = [
                x.strip()
                for x in str(raw_admins or "").replace("，", ",").split(",")
                if x.strip()
            ]

        self.data_dir: Path = StarTools.get_data_dir("astrbot_plugin_weizhu")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cards_dir = self.data_dir / "cards"
        self.cards_dir.mkdir(exist_ok=True)
        self.qr_dir = self.data_dir / "qr"
        self.qr_dir.mkdir(exist_ok=True)
        self.bindings_file = self.data_dir / "bindings.json"

        self.client = SklandClient(proxy=self.proxy)
        self.renderer = WeizhuRenderer(str(self.data_dir), proxy=self.proxy)
        self._player_cache: dict[str, tuple[float, dict]] = {}
        self._poller: asyncio.Task | None = None
        self._polling = False
        self._resource_cache: dict[str, dict] = {}
        self._resource_ts: dict[str, float] = {}
        self.bindings: dict[str, dict] = self._load_bindings()
        self._pushed_scenes: dict[str, float] = {}
        self._load_pushed_scenes()

    # ================= 生命周期 =================
    async def initialize(self):
        logger.info(
            f"[卫戍] 插件初始化完成，绑定数 {len(self.bindings)}，"
            f"轮询间隔 {self.poll_interval}s，代理 {self.proxy or '无'}"
        )
        self._poller = asyncio.create_task(self._poll_loop())

    async def terminate(self):
        if self._poller is not None:
            self._poller.cancel()
            try:
                await self._poller
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._poller = None
        await self.client.close()

    # ================= 存储 =================
    def _load_bindings(self) -> dict:
        try:
            data = json.loads(self.bindings_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _save_bindings(self):
        try:
            tmp = self.bindings_file.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self.bindings, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(tmp, self.bindings_file)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[卫戍] 保存绑定失败: {exc}")

    def _load_pushed_scenes(self):
        path = self.data_dir / "pushed_scenes.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                now = time.time()
                self._pushed_scenes = {
                    str(k): float(v) for k, v in data.items() if now - float(v) < 172800
                }
        except Exception:  # noqa: BLE001
            self._pushed_scenes = {}

    def _save_pushed_scenes(self):
        try:
            path = self.data_dir / "pushed_scenes.json"
            path.write_text(
                json.dumps(self._pushed_scenes, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:  # noqa: BLE001
            pass

    # ================= 数据获取 =================
    async def _get_resource(self, cred: str, uid: str, force: bool = False) -> dict:
        resource = await self.client.get_garrison_resource(cred, uid)
        season = (resource.get("versionInfo") or {}).get("seasonId") or "unknown"
        self._resource_cache[season] = resource
        self._resource_ts[season] = time.time()
        return resource

    async def _get_resource_cached(self, cred: str, uid: str) -> dict:
        resource = await self.client.get_garrison_resource(cred, uid)
        season = (resource.get("versionInfo") or {}).get("seasonId") or "unknown"
        self._resource_cache[season] = resource
        self._resource_ts[season] = time.time()
        return resource

    async def _get_active_season(self, cred: str, uid: str) -> str:
        resource = await self._get_resource_cached(cred, uid)
        return (resource.get("versionInfo") or {}).get("seasonId") or ""

    # ================= 轮询推送 =================
    async def _poll_loop(self):
        await asyncio.sleep(15)
        while True:
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[卫戍] 轮询异常: {exc}")
            await asyncio.sleep(self.poll_interval)

    async def _poll_once(self):
        if self._polling:
            return
        self._polling = True
        try:
            collected = []
            for sender_id, binding in list(self.bindings.items()):
                if not binding.get("cred"):
                    continue
                if not binding.get("push_enabled", self.push_default):
                    continue
                try:
                    item = await self._collect_binding_new(sender_id, binding)
                    if item:
                        collected.append(item)
                except SklandAuthError as exc:
                    logger.warning(f"[卫戍] {sender_id} 凭证失效: {exc}")
                    await self._notify_invalid(binding)
                except SklandError as exc:
                    logger.warning(f"[卫戍] {sender_id} 拉取失败: {exc}")
                except Exception as exc:  # noqa: BLE001
                    logger.exception(f"[卫戍] {sender_id} 轮询异常: {exc}")
                await asyncio.sleep(1.2)

            if not collected:
                return

            # 按对局 ID(sceneId) 分组：同一局的多名玩家合并播报
            groups: dict[str, list] = {}
            for sender_id, binding, new_records, resource in collected:
                for record in new_records:
                    scene = str(record.get("sceneId") or "")
                    key = scene or f"{sender_id}-{record.get('id')}"
                    groups.setdefault(key, []).append(
                        (sender_id, binding, record, resource)
                    )

            pushed = 0
            for key, items in groups.items():
                if pushed >= self.max_push:
                    break
                if key in self._pushed_scenes:
                    logger.info(f"[卫戍] 对局 {key} 已播报过，跳过")
                    continue
                try:
                    await self._push_match_group(key, items)
                    self._pushed_scenes[key] = time.time()
                    pushed += 1
                except Exception as exc:  # noqa: BLE001
                    logger.error(f"[卫戍] 播报对局失败 scene={key}: {exc}")
                await asyncio.sleep(1.5)
            self._save_pushed_scenes()
        finally:
            self._polling = False

    async def _collect_binding_new(self, sender_id: str, binding: dict):
        """拉取该用户战绩，返回 (sender_id, binding, new_records, resource) 或 None。"""
        cred = binding["cred"]
        uid = binding.get("uid") or ""
        if not uid:
            return None
        resource = await self._get_resource_cached(cred, uid)
        season = (resource.get("versionInfo") or {}).get("seasonId") or ""
        if not season:
            return None
        records = await self.client.get_garrison_history(cred, uid, season)
        records = [r for r in records if _game_ts(r) > 0]
        if not records:
            return None
        max_ts = max(_game_ts(r) for r in records)

        # 第一次绑定/赛季切换：只记基线，不补发历史
        if binding.get("season_id") != season or not binding.get("last_ts"):
            binding["season_id"] = season
            binding["last_ts"] = max_ts
            binding["last_id"] = self._latest_id(records)
            self._save_bindings()
            logger.info(f"[卫戍] {sender_id} 基线更新: season={season} ts={max_ts}")
            return None

        last_ts = int(binding.get("last_ts") or 0)
        new_records = [r for r in records if _game_ts(r) > last_ts]
        if not new_records:
            return None
        new_records.sort(key=_game_ts)
        binding["last_ts"] = max_ts
        binding["last_id"] = self._latest_id(records)
        binding["last_push_at"] = int(time.time())
        self._save_bindings()
        logger.info(f"[卫戍] {sender_id} 发现 {len(new_records)} 条新对局")
        return sender_id, binding, new_records[: self.max_push], resource

    async def _push_match_group(self, key: str, items: list):
        """播报一组同局对局：1 人正常单局卡，多人合成组队战报大图。"""
        sender_id, binding, record, resource = items[0]
        umo = binding.get("umo") or ""
        if not umo:
            return

        if len(items) == 1:
            player = await self._get_player(binding)
            self.renderer.player_avatar_url = player.get("avatar_url") or ""
            path = self.cards_dir / f"match_{sender_id}_{_game_ts(record)}.png"
            await self.renderer.render_match_card(player, record, str(path), resource)
            await self.context.send_message(
                umo, MessageChain().message("🆕 卫戍协议 · 新对局完成")
            )
            await self.context.send_message(umo, MessageChain().file_image(str(path)))
            logger.info(f"[卫戍] 播报单人对局 scene={key} -> {umo}")
            return

        players_records = []
        for sid, b, rec, _res in items:
            players_records.append((await self._get_player(b), rec))
        path = self.cards_dir / f"multi_{str(key)[:12]}.png"
        await self.renderer.render_multi_match_card(players_records, str(path), resource)
        await self.context.send_message(
            umo,
            MessageChain().message(f"🆕 卫戍协议 · 组队战报（{len(items)} 人同局）"),
        )
        await self.context.send_message(umo, MessageChain().file_image(str(path)))
        logger.info(f"[卫戍] 播报组队战报 scene={key} 玩家数={len(items)} -> {umo}")

    @staticmethod
    def _latest_id(records) -> str:
        try:
            latest = max(records, key=_game_ts)
            return str(latest.get("id") or "")
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _player_from_binding(binding: dict) -> dict:
        return {
            "uid": binding.get("uid") or "",
            "nickname": binding.get("nickname") or "博士",
            "channel": binding.get("channel") or "官服",
        }

    async def _notify_invalid(self, binding: dict):
        if binding.get("invalid_notified"):
            return
        binding["invalid_notified"] = True
        binding["push_enabled"] = False
        self._save_bindings()
        umo = binding.get("umo")
        if umo:
            try:
                await self.context.send_message(
                    umo,
                    MessageChain().message(
                        "⚠️ 卫戍协议绑定已失效（森空岛凭证过期），请重新发送 /卫戍 绑定"
                    ),
                )
            except Exception:  # noqa: BLE001
                pass

    async def _get_player(self, binding: dict) -> dict:
        """玩家信息（含游戏内头像 URL），10 分钟内复用。"""
        player = self._player_from_binding(binding)
        uid = player.get("uid") or ""
        cached = self._player_cache.get(uid)
        if cached and time.time() - cached[0] < 600:
            player.update(cached[1])
            return player
        try:
            info = await self.client.get_player_info(binding["cred"], uid)
            status = (info or {}).get("status") or {}
            avatar = status.get("avatar") or {}
            secretary = status.get("secretary") or {}
            patch = {
                "avatar_url": avatar.get("url") or "",
                "avatar_id": avatar.get("id") or "",
                "secretary_char": secretary.get("charId") or "",
            }
            self._player_cache[uid] = (time.time(), patch)
            player.update(patch)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[卫戍] 获取游戏内头像失败: {exc}")
        return player

    # ================= 扫码绑定 =================
    def _render_qr(self, url: str, sender_id: str) -> Path:
        qr = qrcode.QRCode(box_size=8, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        path = self.qr_dir / f"bind_{sender_id}.png"
        img.save(str(path))
        return path

    async def _wait_scan(self, sender_id: str, umo: str, scan_id: str):
        deadline = time.time() + self.qr_timeout
        while time.time() < deadline:
            try:
                scan_code = await qr_poll(scan_id, self.proxy)
                if scan_code:
                    info = await qr_finish(scan_code, self.proxy)
                    cred = info.get("cred") or ""
                    if not cred:
                        raise SklandError("未获得 cred")
                    ark = await self.client.get_arknights_binding(cred)
                    season = await self._get_active_season(cred, ark["uid"])
                    resource = self._resource_cache.get(season) or {}
                    history = await self.client.get_garrison_history(cred, ark["uid"], season)
                    history = [r for r in history if _game_ts(r) > 0]
                    avatar_url = ""
                    try:
                        pinfo = await self.client.get_player_info(cred, ark["uid"])
                        avatar_url = (((pinfo or {}).get("status") or {}).get("avatar") or {}).get("url") or ""
                    except Exception:  # noqa: BLE001
                        pass
                    self.bindings[sender_id] = {
                        "cred": cred,
                        "avatar_url": avatar_url,
                        "token": info.get("token") or "",
                        "uid": ark["uid"],
                        "nickname": ark["nickname"],
                        "channel": ark["channel"],
                        "umo": umo,
                        "push_enabled": self.push_default,
                        "season_id": season,
                        "last_ts": max((_game_ts(r) for r in history), default=0),
                        "last_id": self._latest_id(history) if history else "",
                        "created_at": int(time.time()),
                        "invalid_notified": False,
                    }
                    self._save_bindings()
                    await self.context.send_message(
                        umo,
                        MessageChain().message(
                            f"✅ 卫戍协议绑定成功\n"
                            f"账号: {ark['nickname']}（{ark['channel']}）\n"
                            f"UID: {ark['uid']}\n"
                            f"新对局播报: {'开启' if self.push_default else '关闭'}"
                        ),
                    )
                    logger.info(f"[卫戍] {sender_id} 绑定成功 uid={ark['uid']}")
                    return
            except SklandAuthError as exc:
                logger.warning(f"[卫戍] 扫码换取凭证失败: {exc}")
                await self.context.send_message(
                    umo, MessageChain().message("⚠️ 扫码登录失败，请重新 /卫戍 绑定")
                )
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[卫戍] 轮询扫码状态异常: {exc}")
            await asyncio.sleep(2.0)
        await self.context.send_message(
            umo, MessageChain().message("⌛ 二维码已过期，请重新发送 /卫戍 绑定")
        )

    # ================= 指令 =================
    @filter.command_group("卫戍")
    def weizhu(self):
        """卫戍协议助手"""

    @weizhu.command("帮助", alias={"help"})
    async def cmd_help(self, event: AstrMessageEvent):
        yield event.plain_result(
            "卫戍协议助手\n"
            "/卫戍 绑定 —— 扫码绑定森空岛账号（自动播报新对局）\n"
            "/卫戍 查询 —— 本赛季战绩统计卡\n"
            "/卫戍 战绩 [N] —— 最近 N 局列表（默认 10）\n"
            "/卫戍 对局 [N] —— 第 N 近的一局详情（默认 1）\n"
            "/卫戍 推送 开/关 —— 新对局自动播报开关\n"
            "/卫戍 状态 —— 查看绑定信息\n"
            "/卫戍 解绑 —— 解除绑定"
        )


    @weizhu.command("绑定", alias={"bind"})
    async def cmd_bind(self, event: AstrMessageEvent):
        sender_id = event.get_sender_id()
        umo = event.unified_msg_origin
        if sender_id in self.bindings and self.bindings[sender_id].get("cred"):
            yield event.plain_result("你已经绑定过森空岛账号了。要换号请先 /卫戍 解绑")
            return
        try:
            start = await qr_start(self.proxy)
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"生成二维码失败: {exc}")
            return
        qr_path = self._render_qr(start["url"], sender_id)
        yield event.plain_result(
            "请用【森空岛 App】扫码登录（在 App 内扫一扫）\n"
            f"二维码 {self.qr_timeout} 秒内有效，扫码后自动完成绑定"
        )
        yield event.image_result(str(qr_path))
        asyncio.create_task(self._wait_scan(sender_id, umo, start["scan_id"]))

    @weizhu.command("解绑", alias={"unbind"})
    async def cmd_unbind(self, event: AstrMessageEvent):
        sender_id = event.get_sender_id()
        if sender_id in self.bindings:
            self.bindings.pop(sender_id, None)
            self._save_bindings()
            yield event.plain_result("✅ 已解绑卫戍协议账号")
        else:
            yield event.plain_result("你还没有绑定")

    @weizhu.command("状态", alias={"info"})
    async def cmd_status(self, event: AstrMessageEvent):
        sender_id = event.get_sender_id()
        binding = self.bindings.get(sender_id)
        if not binding:
            yield event.plain_result("你还没有绑定，发送 /卫戍 绑定 扫码绑定")
            return
        last = binding.get("last_push_at")
        last_txt = (
            time.strftime("%m-%d %H:%M", time.localtime(last)) if last else "暂无"
        )
        yield event.plain_result(
            f"卫戍协议绑定信息\n"
            f"账号: {binding.get('nickname')}（{binding.get('channel')}）\n"
            f"UID: {binding.get('uid')}\n"
            f"新对局播报: {'开启' if binding.get('push_enabled') else '关闭'}\n"
            f"当前赛季: {binding.get('season_id')}\n"
            f"上次播报: {last_txt}\n"
            f"轮询间隔: {self.poll_interval}s"
        )

    @weizhu.command("推送", alias={"push"})
    async def cmd_push(self, event: AstrMessageEvent, action: str = ""):
        sender_id = event.get_sender_id()
        binding = self.bindings.get(sender_id)
        if not binding:
            yield event.plain_result("你还没有绑定，发送 /卫戍 绑定")
            return
        action = (action or "").strip().lower()
        if action in ("开", "开启", "on", "1", "true"):
            binding["push_enabled"] = True
            binding["invalid_notified"] = False
            self._save_bindings()
            yield event.plain_result("✅ 已开启新对局自动播报")
        elif action in ("关", "关闭", "off", "0", "false"):
            binding["push_enabled"] = False
            self._save_bindings()
            yield event.plain_result("✅ 已关闭新对局自动播报")
        else:
            yield event.plain_result(
                f"当前播报状态: {'开启' if binding.get('push_enabled') else '关闭'}\n"
                "用法: /卫戍 推送 开 或 /卫戍 推送 关"
            )

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        sender_id = str(event.get_sender_id() or "")
        if sender_id and sender_id in self.admin_ids:
            return True
        message_obj = getattr(event, "message_obj", None)
        sender = getattr(message_obj, "sender", None) if message_obj else None
        role = str(getattr(sender, "role", "") or "").lower()
        return role in {"admin", "owner"}

    def _bound_user_list_text(self) -> str:
        if not self.bindings:
            return "（还没有人绑定）"
        lines = []
        for sender_id, b in self.bindings.items():
            lines.append(
                f"• {b.get('nickname') or '未知'}  UID:{b.get('uid') or '?'}  (微信:{sender_id})"
            )
        return "\n".join(lines)

    def _resolve_bound_user(self, target: str):
        """按 昵称/森空岛UID/微信ID 找到已绑定用户，返回 (sender_id, binding)。"""
        target = (target or "").strip()
        if not target:
            return None, None
        for sid, b in self.bindings.items():
            if target in (str(sid), str(b.get("uid") or ""), str(b.get("nickname") or "")):
                return sid, b
        for sid, b in self.bindings.items():
            nick = str(b.get("nickname") or "")
            uid = str(b.get("uid") or "")
            if target in nick or (nick.split("#")[0] == target) or (uid and target in uid):
                return sid, b
        return None, None

    async def _fetch_target_data(self, binding: dict):
        """拉取指定绑定用户的数据，返回 (player, resource, records)。"""
        cred = binding.get("cred") or ""
        uid = str(binding.get("uid") or "")
        player = {
            "uid": uid,
            "nickname": binding.get("nickname") or f"UID {uid}",
            "channel": binding.get("channel") or "官服",
            "avatar_url": binding.get("avatar_url") or "",
        }
        try:
            info = await self.client.get_player_info(cred, uid)
            status = (info or {}).get("status") or {}
            avatar = status.get("avatar") or {}
            player["avatar_url"] = avatar.get("url") or player["avatar_url"]
            if status.get("name"):
                player["nickname"] = str(status.get("name"))
        except Exception:  # noqa: BLE001
            pass
        resource, records = await self._load_user_data(binding)
        return player, resource, records

    def _require_binding(self, event: AstrMessageEvent) -> dict | None:
        return self.bindings.get(event.get_sender_id())

    async def _load_user_data(self, binding: dict):
        cred = binding["cred"]
        uid = binding.get("uid") or ""
        resource = await self._get_resource_cached(cred, uid)
        season = (resource.get("versionInfo") or {}).get("seasonId") or ""
        records = await self.client.get_garrison_history(cred, uid, season)
        records = [r for r in records if _game_ts(r) > 0]
        records.sort(key=_game_ts, reverse=True)
        return resource, records

    @weizhu.command("查询", alias={"统计", "stats"})
    async def cmd_query(self, event: AstrMessageEvent):
        binding = self._require_binding(event)
        if not binding:
            yield event.plain_result("你还没有绑定，发送 /卫戍 绑定 扫码绑定")
            return
        yield event.plain_result("正在拉取本赛季数据…")
        try:
            resource, records = await self._load_user_data(binding)
        except SklandAuthError:
            yield event.plain_result("森空岛凭证已失效，请重新 /卫戍 绑定")
            return
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"拉取失败: {exc}")
            return
        if not records:
            yield event.plain_result("本赛季还没有卫戍协议战绩")
            return
        out = self.cards_dir / f"stats_{event.get_sender_id()}.png"
        player = await self._get_player(binding)
        self.renderer.player_avatar_url = player.get("avatar_url") or ""
        try:
            await self.renderer.render_stats_card(
                player, records, str(out), resource
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"[卫戍] 统计卡渲染失败: {exc}")
            yield event.plain_result(f"渲染失败: {exc}")
            return
        yield event.image_result(str(out))

    @weizhu.command("战绩", alias={"history"})
    async def cmd_history(self, event: AstrMessageEvent, limit: str = "10"):
        binding = self._require_binding(event)
        if not binding:
            yield event.plain_result("你还没有绑定，发送 /卫戍 绑定 扫码绑定")
            return
        try:
            n = max(1, min(20, int(str(limit).strip() or 10)))
        except Exception:  # noqa: BLE001
            n = 10
        try:
            resource, records = await self._load_user_data(binding)
        except SklandAuthError:
            yield event.plain_result("森空岛凭证已失效，请重新 /卫戍 绑定")
            return
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"拉取失败: {exc}")
            return
        if not records:
            yield event.plain_result("本赛季还没有卫戍协议战绩")
            return
        if n == 1:
            out = self.cards_dir / f"match_{event.get_sender_id()}_1.png"
            player = await self._get_player(binding)
            self.renderer.player_avatar_url = player.get("avatar_url") or ""
            await self.renderer.render_match_card(
                player, records[0], str(out), resource
            )
            yield event.image_result(str(out))
            yield event.plain_result(
                "💡 这是最近一局的详情卡；看最近 N 局列表用 /卫戍 战绩 N"
            )
            return
        out = self.cards_dir / f"list_{event.get_sender_id()}.png"
        player = await self._get_player(binding)
        self.renderer.player_avatar_url = player.get("avatar_url") or ""
        await self.renderer.render_list_card(
            player, records, str(out), n, resource
        )
        yield event.image_result(str(out))
        yield event.plain_result(
            "💡 查看单局干员/盟约详情：/卫戍 对局 <序号>（1 = 最近一局）"
        )

    @weizhu.command("对局", alias={"match", "detail"})
    async def cmd_match(self, event: AstrMessageEvent, index: str = "1"):
        binding = self._require_binding(event)
        if not binding:
            yield event.plain_result("你还没有绑定，发送 /卫戍 绑定 扫码绑定")
            return
        try:
            idx = max(1, int(str(index).strip() or 1))
        except Exception:  # noqa: BLE001
            idx = 1
        try:
            resource, records = await self._load_user_data(binding)
        except SklandAuthError:
            yield event.plain_result("森空岛凭证已失效，请重新 /卫戍 绑定")
            return
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"拉取失败: {exc}")
            return
        if not records:
            yield event.plain_result("本赛季还没有卫戍协议战绩")
            return
        if idx > len(records):
            yield event.plain_result(f"只有 {len(records)} 局战绩")
            return
        record = records[idx - 1]
        out = self.cards_dir / f"match_{event.get_sender_id()}_{idx}.png"
        player = await self._get_player(binding)
        self.renderer.player_avatar_url = player.get("avatar_url") or ""
        await self.renderer.render_match_card(
            player, record, str(out), resource
        )
        yield event.image_result(str(out))

    @weizhu.command("查", alias={"查战绩", "看战绩"})
    async def cmd_admin_lookup(
        self, event: AstrMessageEvent, target: str = "", limit: str = "20"
    ):
        """[管理员] 查询指定用户的最近战绩（含通过次数）

        用法: /卫戍 查 <昵称/UID/微信ID> [场数，默认20]
        """
        if not self._is_admin(event):
            yield event.plain_result("⚠️ 仅管理员可用")
            return
        if not target:
            yield event.plain_result(
                "用法: /卫戍 查 <昵称/UID/微信ID> [场数]\n"
                "已绑定用户：\n" + self._bound_user_list_text()
            )
            return
        sender_id, binding = self._resolve_bound_user(target)
        if not binding:
            yield event.plain_result(
                f"❌ 没找到用户: {target}\n已绑定用户：\n" + self._bound_user_list_text()
            )
            return
        try:
            n = max(1, min(50, int(str(limit).strip() or 20)))
        except Exception:  # noqa: BLE001
            n = 20
        yield event.plain_result(f"正在查 {binding.get('nickname')} 的战绩…")
        try:
            player, resource, records = await self._fetch_target_data(binding)
        except SklandAuthError:
            yield event.plain_result(
                f"❌ {binding.get('nickname')} 的森空岛凭证已失效，需要他重新 /卫戍 绑定"
            )
            return
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"拉取失败: {exc}")
            return
        if not records:
            yield event.plain_result(f"{binding.get('nickname')} 本赛季还没有卫戍协议战绩")
            return
        rows = records[:n]
        passed = sum(1 for r in rows if self.renderer.is_success(r))
        self.renderer.player_avatar_url = player.get("avatar_url") or ""
        out = self.cards_dir / f"admin_list_{sender_id or 'x'}.png"
        await self.renderer.render_list_card(player, records, str(out), n, resource)
        yield event.image_result(str(out))
        yield event.plain_result(
            f"👤 {player.get('nickname')}（UID {player.get('uid')}）\n"
            f"最近 {len(rows)} 场：通过 {passed} 次 / 失败 {len(rows) - passed} 次"
            f"（通过率 {passed / len(rows) * 100:.0f}%）"
        )

    @weizhu.command("查统计", alias={"看统计", "统计别人"})
    async def cmd_admin_stats(self, event: AstrMessageEvent, target: str = ""):
        """[管理员] 查询指定用户的赛季统计数据

        用法: /卫戍 查统计 <昵称/UID/微信ID>
        """
        if not self._is_admin(event):
            yield event.plain_result("⚠️ 仅管理员可用")
            return
        if not target:
            yield event.plain_result(
                "用法: /卫戍 查统计 <昵称/UID/微信ID>\n"
                "已绑定用户：\n" + self._bound_user_list_text()
            )
            return
        sender_id, binding = self._resolve_bound_user(target)
        if not binding:
            yield event.plain_result(
                f"❌ 没找到用户: {target}\n已绑定用户：\n" + self._bound_user_list_text()
            )
            return
        yield event.plain_result(f"正在统计 {binding.get('nickname')} 的数据…")
        try:
            player, resource, records = await self._fetch_target_data(binding)
        except SklandAuthError:
            yield event.plain_result(
                f"❌ {binding.get('nickname')} 的森空岛凭证已失效，需要他重新 /卫戍 绑定"
            )
            return
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"拉取失败: {exc}")
            return
        if not records:
            yield event.plain_result(f"{binding.get('nickname')} 本赛季还没有卫戍协议战绩")
            return
        self.renderer.player_avatar_url = player.get("avatar_url") or ""
        out = self.cards_dir / f"admin_stats_{sender_id or 'x'}.png"
        await self.renderer.render_stats_card(player, records, str(out), resource)
        yield event.image_result(str(out))
        total = len(records)
        passed = sum(1 for r in records if self.renderer.is_success(r))
        yield event.plain_result(
            f"📊 {player.get('nickname')}：总场次 {total}，通过 {passed} 次，"
            f"通过率 {passed / total * 100:.1f}%"
        )

    @weizhu.command("用户", alias={"绑定用户", "用户列表"})
    async def cmd_admin_users(self, event: AstrMessageEvent):
        """[管理员] 查看已绑定的卫戍用户"""
        if not self._is_admin(event):
            yield event.plain_result("⚠️ 仅管理员可用")
            return
        yield event.plain_result("已绑定的卫戍用户：\n" + self._bound_user_list_text())

    async def cmd_help2(self, event: AstrMessageEvent):
        yield event.plain_result(
            "卫戍协议助手\n"
            "/卫戍 绑定 / 解绑 / 状态 / 推送 开|关\n"
            "/卫戍 查询 / 战绩 [N] / 对局 [N]"
        )
