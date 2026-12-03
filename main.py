import asyncio
import json
import os
import posixpath
import time
import uuid
from typing import Dict, List, Optional

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import File
from astrbot.api.star import Context, Star, StarTools

from .lib.cache import CacheManager
from .lib.client import OpenlistClient
from .lib.config import (
    AUTOBACKUP_GROUPS_WEBUI_MIGRATION_KEY,
    BOOLEAN_CONFIG_KEYS,
    CLEAR_EXTENSION_VALUES,
    EXTENSION_CONFIG_KEYS,
    GLOBAL_LEGACY_CONFIG_KEYS,
    LOCAL_TO_WEBUI_CONFIG_MAPPING,
    PLUGIN_DATA_DIR_NAME,
    WEBUI_CONFIG_MAPPING,
    GlobalConfigManager,
    UserConfigManager,
    _atomic_write_json,
)
from .lib.onebot_files import (
    OneBotTargetProxy,
    call_onebot_action,
    extract_self_id,
    get_bot_caller,
    maybe_int_id,
    sanitize_remote_filename,
    to_int_or_none,
)
from .services import (
    BackupService,
    BrowseService,
    ConfigCommandService,
    DownloadService,
    HelpService,
    PreviewService,
    RestoreService,
    UploadService,
)


class OpenlistPlugin(Star):
    LEGACY_ALLOWED_EXTENSIONS = {
        ".txt", ".pdf", ".doc", ".docx", ".zip", ".rar", ".jpg", ".png", ".gif", ".mp4", ".mp3"
    }
    NAV_STATE_TTL_SECONDS = 24 * 3600
    MAX_NAV_STATES = 500
    TEMP_DIR_NAMES = ("downloads", "links", "temp_preview", "upload_temp", "backup_temp")

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.user_config_managers = {}
        self.config = config
        self.data_dir = str(StarTools.get_data_dir(PLUGIN_DATA_DIR_NAME))
        os.makedirs(self.data_dir, exist_ok=True)
        self.global_config_manager = GlobalConfigManager(PLUGIN_DATA_DIR_NAME)
        self.cache_manager = CacheManager(PLUGIN_DATA_DIR_NAME)
        self.user_navigation_state = {}
        self.recent_upload_messages = {}
        self._background_tasks = set()
        self._cached_onebot_target = None
        self._last_seen_self_id: Optional[str] = None
        self.upload_service = UploadService(self)
        self.download_service = DownloadService(self)
        self.backup_service = BackupService(self)
        self.browse_service = BrowseService(self)
        self.config_command_service = ConfigCommandService(self)
        self.restore_service = RestoreService(self)
        self.preview_service = PreviewService(self)
        self.help_service = HelpService(self)
        self.autobackup_semaphore = asyncio.Semaphore(3)

    def _spawn_background_task(self, coro) -> asyncio.Task:
        """创建并跟踪后台任务，防止被 GC 提前回收并在插件卸载时安全清理。"""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def get_webui_config(self, key: str, default=None):
        """获取WebUI配置项"""
        if isinstance(self.config, dict):
            global_settings = self.config.get("global_settings")
            if isinstance(global_settings, dict) and key in global_settings:
                return global_settings.get(key, default)
            if key in self.config:
                return self.config.get(key, default)
        return default

    def set_global_config_value(self, local_key: str, value) -> bool:
        """直接修改全局配置并同步至 WebUI 配置（若支持持久化）与本地兜底配置。"""
        webui_key = LOCAL_TO_WEBUI_CONFIG_MAPPING.get(local_key, local_key)
        webui_value = value
        if local_key in EXTENSION_CONFIG_KEYS and isinstance(value, list):
            webui_value = ",".join(value)

        saved_to_webui = False
        if isinstance(self.config, dict):
            global_settings = self.config.get("global_settings")
            if not isinstance(global_settings, dict):
                global_settings = {}
                self.config["global_settings"] = global_settings
            global_settings[webui_key] = webui_value
            save_fn = getattr(self.config, "save_config", None)
            if callable(save_fn):
                try:
                    save_fn()
                    saved_to_webui = True
                except Exception as e:
                    logger.warning(f"同步保存 WebUI 配置失败，将使用本地配置持久化: {e}")

        if saved_to_webui:
            self.global_config_manager.clear_global_override(local_key)
        else:
            self.global_config_manager.set_global_override(local_key, value)

        if local_key in ("openlist_url", "username", "password", "token"):
            OpenlistClient.clear_token_cache()
        return True

    def _normalize_extension_list(self, value, key: str = "allowed_extensions") -> List[str]:
        if isinstance(value, str):
            if value.strip().lower() in CLEAR_EXTENSION_VALUES:
                return []
            extensions = [ext.strip().lower() for ext in value.split(",") if ext.strip()]
        elif isinstance(value, list):
            extensions = [str(ext).strip().lower() for ext in value if str(ext).strip()]
        else:
            return []
        if len(extensions) == 1 and extensions[0].lstrip(".") in CLEAR_EXTENSION_VALUES:
            return []
        extensions = [
            ext if ext.startswith(".") else f".{ext}"
            for ext in extensions
            if ext not in CLEAR_EXTENSION_VALUES and ext.lstrip(".") not in CLEAR_EXTENSION_VALUES
        ]
        if key == "allowed_extensions" and set(extensions) == self.LEGACY_ALLOWED_EXTENSIONS:
            return []
        return extensions

    def get_global_config(self) -> Dict:
        """获取整合后的全局配置（默认值 -> 本地遗留项 -> WebUI -> 命令显式覆盖）"""
        defaults = self.global_config_manager.default_config
        raw_local = self.global_config_manager.load_raw_file()
        config = defaults.copy()
        if raw_local:
            config.update(raw_local)

        # 兼容旧版 global_config.json 中的 default_* 字段
        for legacy_key, local_key in GLOBAL_LEGACY_CONFIG_KEYS.items():
            if not config.get(local_key) and config.get(legacy_key):
                config[local_key] = config[legacy_key]

        # WebUI 配置作为静态配置权威源（但若 WebUI 字符串为空而旧本地配置已有值，则保留本地非空值防丢失）
        for webui_key, local_key in WEBUI_CONFIG_MAPPING.items():
            webui_val = self.get_webui_config(webui_key)
            if webui_val is None:
                continue
            if webui_val == "" and raw_local.get(local_key) not in (None, ""):
                continue
            config[local_key] = webui_val

        # 应用通过 ol config set 直接设置的全局覆盖项（当 WebUI save_config 不可用时生效）
        overrides = self.global_config_manager.get_global_overrides(raw_local)
        for override_key, override_val in overrides.items():
            config[override_key] = override_val

        for key in EXTENSION_CONFIG_KEYS:
            config[key] = self._normalize_extension_list(config.get(key), key=key)
        for bkey in BOOLEAN_CONFIG_KEYS:
            config[bkey] = self._get_bool_config(config, bkey, bool(defaults.get(bkey, False)))

        return config

    def _get_size_limit_mb(self, user_config: Dict, key: str, default: int) -> int:
        """读取大小限制配置；0 表示不限制。"""
        try:
            value = int(user_config.get(key, default))
        except (TypeError, ValueError):
            logger.warning(f"配置 {key} 的值无效: {user_config.get(key)!r}，已使用默认值 {default}MB")
            return default
        if value < 0:
            logger.warning(f"配置 {key} 的值不能为负数: {value}，已使用默认值 {default}MB")
            return default
        return value

    def _get_cache_duration_seconds(self, user_config: Dict) -> int:
        """读取缓存有效期，单位秒。"""
        try:
            duration = int(user_config.get("cache_duration", 300))
        except (TypeError, ValueError):
            logger.warning(f"配置 cache_duration 的值无效: {user_config.get('cache_duration')!r}，已使用默认值 300 秒")
            return 300
        if duration < 1:
            logger.warning(f"配置 cache_duration 的值过小: {duration}，已使用默认值 300 秒")
            return 300
        return duration

    def _get_positive_int_config(self, user_config: Dict, key: str, default: int, minimum: int = 1) -> int:
        """读取正整数配置。"""
        try:
            value = int(user_config.get(key, default))
        except (TypeError, ValueError):
            logger.warning(f"配置 {key} 的值无效: {user_config.get(key)!r}，已使用默认值 {default}")
            return default
        if value < minimum:
            logger.warning(f"配置 {key} 的值过小: {value}，已使用默认值 {default}")
            return default
        return value

    def _get_bool_config(self, user_config: Dict, key: str, default: bool = False) -> bool:
        """读取布尔配置。"""
        value = user_config.get(key, default)
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in ("true", "1", "yes", "on", "开启", "启用"):
                return True
            if lowered in ("false", "0", "no", "off", "关闭", "禁用", ""):
                return False
        return bool(value)

    def _get_transfer_config(self, user_config: Dict) -> Dict:
        """读取上传/中转传输调优配置。"""
        mb = 1024 * 1024
        return {
            "upload_chunk_size": self._get_positive_int_config(user_config, "upload_chunk_size_mb", 4) * mb,
            "upload_progress_step": self._get_positive_int_config(user_config, "upload_progress_step_mb", 64) * mb,
            "upstream_connect_timeout": self._get_positive_int_config(user_config, "upstream_connect_timeout", 60),
            "upstream_read_timeout": self._get_positive_int_config(user_config, "upstream_read_timeout", 180),
            "openlist_connect_timeout": self._get_positive_int_config(user_config, "openlist_connect_timeout", 30),
            "openlist_upload_response_timeout": self._get_positive_int_config(user_config, "openlist_upload_response_timeout", 3000),
            "debug_transfer_logging": self._get_bool_config(user_config, "debug_transfer_logging", False),
        }

    def _create_openlist_client(self, user_config: Dict) -> OpenlistClient:
        """基于用户配置创建 OpenList 客户端。"""
        return OpenlistClient(
            user_config["openlist_url"],
            user_config.get("public_openlist_url", ""),
            user_config.get("username", ""),
            user_config.get("password", ""),
            user_config.get("token", ""),
            user_config.get("fixed_base_directory", ""),
            transfer_config=self._get_transfer_config(user_config),
        )

    def _invalidate_openlist_cache(
        self,
        user_config: Dict,
        path: str = None,
        user_id: str = None,
        include_subpaths: bool = True,
    ):
        """优先按 OpenList 服务器与目录（及子树）精确失效缓存。"""
        url = (user_config or {}).get("openlist_url", "")
        if url:
            self.cache_manager.invalidate_path(url, path, include_subpaths=include_subpaths)
        elif user_id:
            self.cache_manager.clear_cache(user_id=user_id)
        else:
            self.cache_manager.clear_cache()

    def _get_retry_config(self, user_config: Dict, prefix: str) -> tuple:
        """读取重试配置；attempts 包含首次尝试。"""
        return (
            self._get_positive_int_config(user_config, f"{prefix}_retry_attempts", 3),
            self._get_positive_int_config(user_config, f"{prefix}_retry_delay", 5, minimum=0),
        )

    def _get_extension_filter(self, user_config: Dict, key: str = "allowed_extensions") -> List[str]:
        """读取扩展名过滤配置；空列表表示不限制。"""
        return self._normalize_extension_list(user_config.get(key, []), key=key)

    def _is_extension_allowed(self, filename: str, user_config: Dict, key: str = "allowed_extensions") -> bool:
        """判断文件扩展名是否通过配置过滤。"""
        allowed_exts = self._get_extension_filter(user_config, key)
        if not allowed_exts:
            return True
        return os.path.splitext((filename or "").lower())[1] in allowed_exts

    def _format_extension_filter(self, user_config: Dict, key: str = "allowed_extensions") -> str:
        allowed_exts = self._get_extension_filter(user_config, key)
        return ", ".join(allowed_exts) if allowed_exts else "不限制"

    def _is_admin_role(self, role) -> bool:
        """兼容 AstrBot/适配器可能返回的数字或字符串群角色。"""
        if role is None:
            return False
        for attr in ("name", "value"):
            attr_value = getattr(role, attr, None)
            if attr_value is not None and attr_value is not role:
                if self._is_admin_role(attr_value):
                    return True
        if isinstance(role, str):
            role_text = role.strip().lower()
            if "." in role_text:
                role_text = role_text.rsplit(".", 1)[-1]
            if role_text in ("owner", "admin", "administrator", "superuser", "super_admin", "root", "群主", "管理员"):
                return True
            if role_text in ("member", "normal", "user", "guest", "成员", "群员", "普通用户"):
                return False
            try:
                return int(role_text) >= 2
            except ValueError:
                return False
        try:
            return int(role) >= 2
        except (TypeError, ValueError):
            return False

    def _read_value(self, obj, key: str, default=None):
        """从对象或映射中读取字段，兼容适配器原始事件对象。"""
        if obj is None:
            return default
        if isinstance(obj, dict):
            return obj.get(key, default)
        value = getattr(obj, key, default)
        if value is not default:
            return value
        try:
            return obj[key]
        except Exception:
            return default

    def _get_event_group_id(self, event: AstrMessageEvent):
        """从 AstrBot 事件或平台原始事件中读取群号。"""
        message_obj = getattr(event, "message_obj", None)
        group_id = getattr(message_obj, "group_id", None)
        if group_id not in (None, ""):
            return group_id

        raw_message = self._read_value(message_obj, "raw_message")
        return self._read_value(raw_message, "group_id")

    def _get_navigation_state_key(self, event: AstrMessageEvent) -> str:
        """按会话隔离导航状态，避免同一用户在不同群/私聊串列表序号。"""
        user_id = event.get_sender_id()
        group_id = self._get_event_group_id(event)
        if group_id not in (None, ""):
            return f"group:{group_id}:user:{user_id}"
        return f"private:user:{user_id}"

    def _remember_onebot_client(self, client_or_event, self_id: Optional[str] = None):
        if self_id not in (None, ""):
            self._last_seen_self_id = str(self_id)
        bot_obj = getattr(client_or_event, "bot", None) or getattr(client_or_event, "client", None) or client_or_event
        if bot_obj is not None and get_bot_caller(bot_obj):
            self._cached_onebot_target = OneBotTargetProxy(bot_obj, self_id=self_id or self._last_seen_self_id)

    def _resolve_onebot_target(self, event: AstrMessageEvent):
        """解析可用于调用 OneBot API 的目标对象，保留 self_id 兼容多账号反向 WS 与平台实例获取。"""
        self_id = extract_self_id(event)
        if self_id not in (None, ""):
            self._last_seen_self_id = str(self_id)

        if get_bot_caller(event):
            self._remember_onebot_client(event, self_id=self_id)
            return event

        try:
            get_platform_id = getattr(event, "get_platform_id", None)
            get_platform_inst = getattr(self.context, "get_platform_inst", None)
            if callable(get_platform_id) and callable(get_platform_inst):
                platform_id = get_platform_id()
                platform = get_platform_inst(platform_id) if platform_id else None
                if platform is not None:
                    get_client = getattr(platform, "get_client", None)
                    client = (
                        get_client()
                        if callable(get_client)
                        else (getattr(platform, "bot", None) or getattr(platform, "client", None))
                    )
                    if client is not None and get_bot_caller(client):
                        self._remember_onebot_client(client, self_id=self_id)
                        return OneBotTargetProxy(client, self_id=self_id)
        except Exception as e:
            logger.debug(f"从平台适配器解析 OneBot client 失败: {e}")

        bot = getattr(event, "bot", None) or getattr(event, "client", None)
        if bot is not None:
            self._remember_onebot_client(bot, self_id=self_id)
            return OneBotTargetProxy(bot, self_id=self_id)
        return event

    def _resolve_background_onebot_target(self):
        """在后台任务（无事件上下文）中获取可用的 OneBot 客户端目标。"""
        try:
            platform_mgr = getattr(self.context, "platform_manager", None)
            insts = None
            if platform_mgr is not None:
                get_insts = getattr(platform_mgr, "get_insts", None)
                insts = get_insts() if callable(get_insts) else getattr(platform_mgr, "platform_insts", None)
            if isinstance(insts, list):
                for inst in insts:
                    get_client = getattr(inst, "get_client", None)
                    client = (
                        get_client()
                        if callable(get_client)
                        else (getattr(inst, "bot", None) or getattr(inst, "client", None))
                    )
                    if client is not None and get_bot_caller(client):
                        return OneBotTargetProxy(client, self_id=self._last_seen_self_id)
        except Exception as e:
            logger.debug(f"后台遍历平台适配器获取 OneBot client 失败: {e}")

        if self._cached_onebot_target is not None and get_bot_caller(self._cached_onebot_target):
            return self._cached_onebot_target
        return None

    @staticmethod
    def _is_onebot_ws_connected(onebot_target) -> Optional[bool]:
        """若底层为反向 WS 客户端（如 aiocqhttp），探测当前是否有活动连接；未知通信模式返回 None。"""
        if onebot_target is None or not get_bot_caller(onebot_target):
            return None
        bot = getattr(onebot_target, "bot", None) or getattr(onebot_target, "client", None) or onebot_target
        for api_attr in ("_wsr_api", "api", "_api"):
            api_obj = getattr(bot, api_attr, None)
            clients = getattr(api_obj, "_clients", None)
            if isinstance(clients, dict):
                return bool(clients)
            connected_clients = getattr(api_obj, "_connected_clients", None)
            if isinstance(connected_clients, dict):
                return bool(connected_clients)
        return None

    async def _get_group_member_role(self, event: AstrMessageEvent, group_id, user_id=None):
        """通过 OneBot 查询指定用户在目标群的角色。"""
        user_id = user_id or event.get_sender_id()
        target = self._resolve_onebot_target(event)
        if not get_bot_caller(target):
            return None
        try:
            member_info = await call_onebot_action(
                target,
                "get_group_member_info",
                group_id=maybe_int_id(group_id),
                user_id=maybe_int_id(user_id),
                no_cache=True,
            )
        except Exception as e:
            logger.warning(f"查询目标群成员权限失败: group={group_id}, user={user_id}, err={e}")
            return None

        if not isinstance(member_info, dict):
            return None
        return member_info.get("role") or member_info.get("permission")

    async def _has_target_group_permission(self, event: AstrMessageEvent, group_id) -> bool:
        """允许当前群直接操作或机器人全局管理员操作；跨群/私聊指定群时要求目标群群主或管理员。"""
        current_group_id = self._get_event_group_id(event)
        if current_group_id not in (None, "") and str(current_group_id) == str(group_id):
            return True
        if self._is_bot_global_admin(event):
            return True

        role = await self._get_group_member_role(event, group_id)
        return self._is_admin_role(role)

    async def _deny_if_no_target_group_permission(self, event: AstrMessageEvent, group_id, action_name: str) -> bool:
        """返回 True 表示权限不足并已记录日志。"""
        if await self._has_target_group_permission(event, group_id):
            return False

        logger.warning(
            f"{action_name}目标群权限不足: user={event.get_sender_id()}, "
            f"current_group={self._get_event_group_id(event)}, target_group={group_id}"
        )
        return True

    def _is_bot_global_admin(self, event: AstrMessageEvent) -> bool:
        """判断发送者是否为 AstrBot 全局管理员。"""
        is_admin = getattr(event, "is_admin", None)
        if callable(is_admin):
            try:
                if is_admin():
                    return True
            except Exception as e:
                logger.debug(f"调用 event.is_admin() 失败: {e}")
        return False

    def _extract_sender_role(self, event: AstrMessageEvent):
        """尽量从 AstrBot 事件和平台原始事件中提取发送者群角色。"""
        candidates = []

        role = getattr(event, "role", None)
        if role is not None:
            candidates.append(role)

        message_obj = getattr(event, "message_obj", None)
        sender = self._read_value(message_obj, "sender")
        for key in ("role", "permission"):
            value = self._read_value(sender, key)
            if value is not None:
                candidates.append(value)

        raw_message = self._read_value(message_obj, "raw_message")
        raw_sender = self._read_value(raw_message, "sender")
        for key in ("role", "permission"):
            value = self._read_value(raw_sender, key)
            if value is not None:
                candidates.append(value)
        raw_role = self._read_value(raw_message, "role")
        if raw_role is not None:
            candidates.append(raw_role)

        for candidate in candidates:
            if candidate not in (None, ""):
                return candidate
        return None

    def _is_event_admin(self, event: AstrMessageEvent) -> bool:
        """判断事件发送者是否为管理员，优先使用 AstrBot 能力，再回退到平台原始角色。"""
        if self._is_bot_global_admin(event):
            return True
        return self._is_admin_role(self._extract_sender_role(event))

    def _autobackup_entry_group_id(self, item) -> Optional[str]:
        """解析自动备份配置项中的目标 ID（群号或用户号）。"""
        if not isinstance(item, str):
            return None
        item = item.strip()
        if not item:
            return None
        gid = item.split(":", 1)[0] if ":" in item else item
        gid = gid.strip()
        return gid or None

    def _normalize_autobackup_group_entries(self, groups) -> List[str]:
        """清理自动备份配置项，并按 ID 去重保序。"""
        if not isinstance(groups, list):
            return []
        normalized = []
        seen_gids = set()
        for item in groups:
            item = str(item).strip()
            gid = self._autobackup_entry_group_id(item)
            if not gid or gid in seen_gids:
                continue
            normalized.append(item)
            seen_gids.add(gid)
        return normalized

    def _migrate_autobackup_groups_from_webui(self):
        """将旧版 WebUI 自动备份群配置一次性迁移到本地运行时配置。"""
        webui_groups = self._normalize_autobackup_group_entries(
            self.get_webui_config("autobackup_groups", [])
        )
        if not webui_groups:
            return

        raw_local = self.global_config_manager.load_raw_file()
        if raw_local.get(AUTOBACKUP_GROUPS_WEBUI_MIGRATION_KEY):
            return

        local_groups = self._normalize_autobackup_group_entries(
            raw_local.get("autobackup_groups", [])
        )
        existing_gids = {
            gid for gid in (self._autobackup_entry_group_id(item) for item in local_groups)
            if gid
        }
        combined = list(local_groups)
        migrated_count = 0
        for item in webui_groups:
            gid = self._autobackup_entry_group_id(item)
            if not gid or gid in existing_gids:
                continue
            combined.append(item)
            existing_gids.add(gid)
            migrated_count += 1

        self.global_config_manager.save_runtime_fields({
            "autobackup_groups": combined,
            AUTOBACKUP_GROUPS_WEBUI_MIGRATION_KEY: True,
        })
        logger.info(
            f"已完成 WebUI autobackup_groups 一次性迁移: "
            f"webui={len(webui_groups)}, added={migrated_count}, total={len(combined)}"
        )

    def _cleanup_stale_temp_files(self, max_age_seconds: int = 3600):
        """启动时清理异常中断残留的过期临时文件。"""
        now = time.time()
        for dir_name in self.TEMP_DIR_NAMES:
            target_dir = os.path.join(self.data_dir, dir_name)
            if not os.path.isdir(target_dir):
                continue
            try:
                for name in os.listdir(target_dir):
                    fpath = os.path.join(target_dir, name)
                    if not os.path.isfile(fpath):
                        continue
                    if now - os.path.getmtime(fpath) >= max_age_seconds:
                        try:
                            os.remove(fpath)
                        except OSError:
                            pass
            except OSError as e:
                logger.debug(f"扫描临时目录失败: {target_dir}, err={e}")

    async def initialize(self):
        """插件初始化"""
        logger.info("Openlist文件管理插件已加载")
        self._cleanup_stale_temp_files()
        self._migrate_autobackup_groups_from_webui()
        global_cfg = self.get_global_config()
        default_url = global_cfg.get("openlist_url", "")
        require_auth = global_cfg.get("require_user_auth", False)
        if not default_url and not require_auth:
            logger.warning("Openlist URL未配置，请使用 ol config set openlist_url <地址> 配置或在WebUI中配置")
        self.backup_service.start_autobackup_patrol()

    def get_user_config_manager(self, user_id: str) -> UserConfigManager:
        """获取用户配置管理器"""
        user_id = str(user_id)
        if user_id not in self.user_config_managers:
            if len(self.user_config_managers) >= 500:
                oldest_uid = next(iter(self.user_config_managers))
                self.user_config_managers.pop(oldest_uid, None)
            self.user_config_managers[user_id] = UserConfigManager(PLUGIN_DATA_DIR_NAME, user_id)
        return self.user_config_managers[user_id]

    def get_user_config(self, user_id: str) -> Dict:
        """获取生效配置（全局共享模式返回全局配置；用户独立模式以全局为底叠加用户显式配置）"""
        global_cfg = self.get_global_config()
        if not self._get_bool_config(global_cfg, "require_user_auth", False):
            return global_cfg

        user_mgr = self.get_user_config_manager(user_id)
        raw_user = user_mgr.load_raw_file()
        if not raw_user:
            return global_cfg

        explicit_keys = user_mgr.get_explicit_keys(raw_user)
        user_overridden_keys = set()
        final_cfg = global_cfg.copy()
        for k, v in raw_user.items():
            if k == "setup_completed" or k.startswith("_"):
                continue
            if k in explicit_keys:
                final_cfg[k] = v
                user_overridden_keys.add(k)
                continue

            # 兼容旧版未记录 _explicit_keys 的用户配置文件
            default_val = user_mgr.default_config.get(k)
            legacy_default = user_mgr.LEGACY_DEFAULTS.get(k, default_val)
            is_default_value = (v == default_val) or (v == legacy_default)
            if k == "allowed_extensions":
                normalized_exts = self._normalize_extension_list(v, key=k)
                if not normalized_exts:
                    is_default_value = True
            if not is_default_value:
                final_cfg[k] = v
                user_overridden_keys.add(k)

        if "openlist_url" in user_overridden_keys:
            user_url = str(final_cfg.get("openlist_url") or "").strip().rstrip("/")
            global_url = str(global_cfg.get("openlist_url") or "").strip().rstrip("/")
            if user_url != global_url:
                for conn_key in ("username", "password", "token", "public_openlist_url", "fixed_base_directory"):
                    if conn_key not in user_overridden_keys:
                        final_cfg[conn_key] = ""

        if ("username" in user_overridden_keys or "password" in user_overridden_keys) and "token" not in user_overridden_keys:
            final_cfg["token"] = ""
        if "username" in user_overridden_keys and "password" not in user_overridden_keys:
            if str(final_cfg.get("username") or "").strip() != str(global_cfg.get("username") or "").strip():
                final_cfg["password"] = ""

        for key in EXTENSION_CONFIG_KEYS:
            final_cfg[key] = self._normalize_extension_list(final_cfg.get(key), key=key)
        for bkey in BOOLEAN_CONFIG_KEYS:
            final_cfg[bkey] = self._get_bool_config(final_cfg, bkey, bool(global_cfg.get(bkey, False)))

        return final_cfg

    def _validate_config(self, user_config: Dict) -> bool:
        """验证配置是否有效"""
        return bool(user_config.get("openlist_url"))

    def _prune_navigation_states(self):
        now = time.time()
        expired = [
            key for key, state in self.user_navigation_state.items()
            if now - state.get("updated_at", now) > self.NAV_STATE_TTL_SECONDS
        ]
        for key in expired:
            self.user_navigation_state.pop(key, None)
        overflow = len(self.user_navigation_state) - self.MAX_NAV_STATES
        if overflow > 0:
            oldest = sorted(
                self.user_navigation_state,
                key=lambda k: self.user_navigation_state[k].get("updated_at", 0),
            )[:overflow]
            for key in oldest:
                self.user_navigation_state.pop(key, None)

    def _get_user_navigation_state(self, user_id: str) -> Dict:
        """获取用户导航状态"""
        self._prune_navigation_states()
        if user_id not in self.user_navigation_state:
            self.user_navigation_state[user_id] = {
                "current_path": "/",
                "display_title": None,
                "is_search": False,
                "items": [],
                "parent_paths": [],
                "current_page": 1,
                "updated_at": time.time(),
            }
        state = self.user_navigation_state[user_id]
        state["updated_at"] = time.time()
        return state

    def _update_user_navigation_state(
        self,
        user_id: str,
        path: str,
        items: List[Dict],
        is_search: bool = False,
        display_title: Optional[str] = None,
    ):
        """更新用户导航状态，保持 current_path 始终为真实目录路径，不因搜索标题污染。"""
        nav_state = self._get_user_navigation_state(user_id)
        if is_search or (isinstance(path, str) and path.startswith("🔍 搜索")):
            nav_state["is_search"] = True
            nav_state["display_title"] = display_title or path
            nav_state["current_page"] = 1
            nav_state["items"] = items
            return

        normalized_path = self._normalize_openlist_path(path)
        prev_path = self._normalize_openlist_path(nav_state.get("current_path") or "/")
        was_search = bool(nav_state.get("is_search"))
        nav_state["is_search"] = False
        nav_state["display_title"] = None

        if normalized_path != prev_path:
            if not nav_state["parent_paths"] or nav_state["parent_paths"][-1] != prev_path:
                nav_state["parent_paths"].append(prev_path)
                if len(nav_state["parent_paths"]) > 50:
                    nav_state["parent_paths"] = nav_state["parent_paths"][-50:]
            nav_state["current_path"] = normalized_path
            nav_state["current_page"] = 1
        elif was_search:
            nav_state["current_page"] = 1

        nav_state["items"] = items

    def _is_forward_navigation(self, current_path: str, new_path: str) -> bool:
        """判断是否是前进导航"""
        current = current_path.rstrip("/")
        new = new_path.rstrip("/")
        return new.startswith(current + "/") if current != "/" else new.startswith("/")

    def _get_item_by_number(self, user_id: str, number: int) -> Optional[Dict]:
        """根据序号获取文件或目录项"""
        nav_state = self._get_user_navigation_state(user_id)
        items = nav_state.get("items")
        if items and 1 <= number <= len(items):
            return items[number - 1]
        return None

    def _get_backup_retry_key(self, event: AstrMessageEvent) -> str:
        """按会话和用户定位最近一次手动备份失败项。"""
        user_id = event.get_sender_id()
        group_id = self._get_event_group_id(event)
        if group_id:
            return f"group:{group_id}:user:{user_id}"
        return f"private:user:{user_id}"

    def _get_backup_retry_file(self, retry_key: str) -> str:
        """返回备份失败清单临时文件路径。"""
        safe_key = "".join(c if c.isalnum() or c in "._-" else "_" for c in retry_key)
        retry_dir = os.path.join(self.data_dir, "backup_retry")
        os.makedirs(retry_dir, exist_ok=True)
        return os.path.join(retry_dir, f"{safe_key}.json")

    def _load_backup_retry_state(self, retry_key: str) -> Optional[Dict]:
        """读取最近一次备份失败清单。"""
        retry_file = self._get_backup_retry_file(retry_key)
        try:
            if not os.path.exists(retry_file):
                return None
            with open(retry_file, "r", encoding="utf-8") as f:
                state = json.load(f)
            return state if isinstance(state, dict) else None
        except Exception as e:
            logger.warning(f"读取备份失败清单失败: {retry_file}, err={e}")
            return None

    def _save_backup_retry_state(self, retry_key: str, state: Dict):
        """写入备份失败清单临时文件。"""
        retry_file = self._get_backup_retry_file(retry_key)
        try:
            _atomic_write_json(retry_file, state)
        except Exception as e:
            logger.warning(f"保存备份失败清单失败: {retry_file}, err={e}")

    def _delete_backup_retry_state(self, retry_key: str):
        """删除备份失败清单临时文件。"""
        retry_file = self._get_backup_retry_file(retry_key)
        try:
            if os.path.exists(retry_file):
                os.remove(retry_file)
        except OSError as e:
            logger.warning(f"删除备份失败清单失败: {retry_file}, err={e}")

    def _normalize_openlist_path(self, path: str) -> str:
        """标准化 OpenList 路径，统一为以 / 开头的绝对路径。"""
        normalized = (path or "").strip().replace("\\", "/")
        if not normalized:
            return "/"
        if not normalized.startswith("/"):
            normalized = "/" + normalized
        while "//" in normalized:
            normalized = normalized.replace("//", "/")
        normalized = posixpath.normpath(normalized)
        if normalized in ("", "."):
            return "/"
        if not normalized.startswith("/"):
            normalized = "/" + normalized
        return normalized

    def _resolve_target_path(self, user_id: str, path: str, default_to_current: bool = True) -> str:
        """将目标路径解析为 OpenList 绝对路径，支持当前目录相对路径。"""
        raw_path = (path or "").strip()
        current_path = self._get_user_navigation_state(user_id)["current_path"]
        if not isinstance(current_path, str) or not current_path.startswith("/"):
            current_path = "/"

        if not raw_path:
            if default_to_current:
                return self._normalize_openlist_path(current_path)
            return "/"

        if raw_path.startswith("/"):
            return self._normalize_openlist_path(raw_path)

        current_path = self._normalize_openlist_path(current_path)
        return self._normalize_openlist_path(f"{current_path.rstrip('/')}/{raw_path}")

    def _resolve_path_candidates(self, user_id: str, path: str, default_to_current: bool = True) -> List[str]:
        """生成候选路径: 先当前目录相对路径，再尝试根目录路径（用于兼容旧用法）。"""
        raw_path = (path or "").strip()
        primary_path = self._resolve_target_path(user_id, raw_path, default_to_current=default_to_current)
        candidates = [primary_path]
        if raw_path and not raw_path.startswith("/"):
            root_path = self._normalize_openlist_path(raw_path)
            if root_path not in candidates:
                candidates.append(root_path)
        return candidates

    def _strip_fixed_base_directory(self, path: str, user_config: Dict) -> str:
        """从 OpenList 返回路径中剥离下载链接前缀，得到用户视角路径。"""
        path = self._normalize_openlist_path(path)
        fixed_base_dir = self._normalize_openlist_path(user_config.get("fixed_base_directory", ""))
        if fixed_base_dir != "/" and (path == fixed_base_dir or path.startswith(fixed_base_dir + "/")):
            path = path[len(fixed_base_dir):]
            if not path:
                return "/"
            if not path.startswith("/"):
                path = "/" + path
        return self._normalize_openlist_path(path)

    def _get_item_full_path(self, user_id: str, item: Dict, user_config: Dict) -> str:
        """根据列表项生成 OpenList 绝对路径，兼容普通列表和搜索结果。"""
        item_name = item.get("name", "")
        parent_path = item.get("parent")
        if parent_path:
            parent_path = self._strip_fixed_base_directory(parent_path, user_config)
            return self._normalize_openlist_path(f"{parent_path.rstrip('/')}/{item_name}")

        current_path = self._get_user_navigation_state(user_id).get("current_path", "/")
        if not isinstance(current_path, str) or not current_path.startswith("/"):
            current_path = "/"
        return self._normalize_openlist_path(f"{current_path.rstrip('/')}/{item_name}")

    def _format_file_size(self, size: int) -> str:
        """格式化文件大小"""
        try:
            size = max(0, int(size or 0))
        except (TypeError, ValueError):
            size = 0
        if size < 1024:
            return f"{size}B"
        elif size < 1024 * 1024:
            return f"{size / 1024:.1f}KB"
        elif size < 1024 * 1024 * 1024:
            return f"{size / (1024 * 1024):.1f}MB"
        else:
            return f"{size / (1024 * 1024 * 1024):.1f}GB"

    def _get_wake_prefixes(self) -> List[str]:
        """读取 AstrBot 唤醒前缀，用于识别根指令时剥离外层唤醒词。"""
        try:
            get_config = getattr(self.context, "get_config", None)
            core_config = get_config() if callable(get_config) else None
        except Exception as e:
            logger.debug(f"读取 AstrBot 唤醒前缀失败: {e}")
            return []

        if not core_config:
            return []
        if isinstance(core_config, dict):
            prefixes = core_config.get("wake_prefix", [])
        else:
            prefixes = getattr(core_config, "wake_prefix", [])
            if prefixes in (None, []):
                try:
                    prefixes = core_config.get("wake_prefix", [])
                except Exception:
                    prefixes = []

        if isinstance(prefixes, str):
            prefixes = [prefixes]
        elif not isinstance(prefixes, list):
            return []
        return sorted((str(prefix) for prefix in prefixes if str(prefix)), key=len, reverse=True)

    def _strip_wake_prefix(self, message: str) -> str:
        """从消息文本中剥离 AstrBot 配置的唤醒前缀，保留插件指令词。"""
        for prefix in self._get_wake_prefixes():
            if message.startswith(prefix):
                return message[len(prefix):].strip()
        return message

    def _is_openlist_command_message(self, event: AstrMessageEvent) -> bool:
        """判断当前消息是否是发送给本插件的 ol / 网盘 命令消息。"""
        raw = (getattr(event, "message_str", "") or "").strip()
        if not raw:
            return False
        stripped = self._strip_wake_prefix(raw)
        first_token = stripped.split(maxsplit=1)[0].lower() if stripped else ""
        return first_token in ("ol", "网盘")

    def _format_usage_tip(self, title: str, usage: str, examples: List[str] = None, note: str = "") -> str:
        """生成简短、可读的命令用法提示。"""
        lines = [f"❌ {title}", "", f"用法：{usage}"]
        if examples:
            lines.append("示例：")
            lines.extend(f"  {example}" for example in examples)
        if note:
            lines.extend(["", f"提示：{note}"])
        return "\n".join(lines)

    def _format_config_actions_tip(self, title: str = "配置指令用法错误") -> str:
        """生成配置命令操作提示。"""
        return self._format_usage_tip(
            title,
            "ol config <show|setup|set|unset|test|clear_cache>",
            [
                "ol config show",
                "ol config setup",
                "ol config set openlist_url http://127.0.0.1:5244",
                "ol config test",
            ],
            "全局共享模式下管理员执行 set 会直接修改全局配置；个人模式下可用 unset 恢复默认继承。",
        )

    def _format_backup_usage_tip(self, title: str = "备份指令用法错误") -> str:
        """生成手动备份命令提示。"""
        return self._format_usage_tip(
            title,
            "ol backup [@群号|private:@QQ号] [/OpenList目标路径] 或 ol backup retry",
            [
                "ol backup",
                "ol backup /backup/my_files",
                "ol backup @123456 /backup/group_123456",
                "ol backup retry",
            ],
            "群聊默认备份当前群文件及最近闪传；私聊不带 @群号 时备份当前私聊文件及闪传。",
        )

    def _format_fullbackup_usage_tip(self, title: str = "全量备份指令用法错误") -> str:
        """生成手动群聊全量备份命令提示。"""
        return self._format_usage_tip(
            title,
            "ol fullbackup [@群号] [/OpenList目标路径] 或 ol fullbackup <cancel|retry>",
            [
                "ol fullbackup",
                "网盘 全量备份",
                "ol fullbackup @123456",
                "ol fullbackup cancel",
                "ol fullbackup retry",
            ],
            "自动跳过重复文件；若当前群已开启自动备份，未指定路径时将直接保存到该群的自动备份目录。",
        )

    def _format_autobackup_usage_tip(self, title: str = "自动备份指令用法错误") -> str:
        """生成自动备份命令提示。"""
        return self._format_usage_tip(
            title,
            "ol autobackup <show|enable|disable|cancel|run> [@群号|private:@QQ号] [/OpenList目标路径]",
            [
                "ol autobackup show",
                "ol autobackup enable",
                "ol autobackup enable @123456 /backup/group_123456",
                "ol autobackup enable private:@987654 /backup/private_987654",
                "ol autobackup run",
                "ol autobackup disable @123456",
                "ol autobackup cancel @123456",
            ],
            "群聊未带参数时操作当前群，私聊未带参数时操作当前私聊；支持群文件、私聊文件与 QQ 闪传自动备份。",
        )

    def _format_restore_usage_tip(self, title: str = "恢复指令用法错误") -> str:
        """生成恢复命令提示。"""
        return self._format_usage_tip(
            title,
            "ol restore <OpenList来源路径> [@目标群号]",
            [
                "ol restore /backup/group_123456",
                "ol restore /docs @987654",
                "ol restore /",
            ],
            "不指定 @目标群号 时，群聊中恢复到当前群，私聊中以文件消息发送。",
        )

    def _format_upload_usage_tip(self, title: str = "上传指令用法错误") -> str:
        """生成最近附件上传命令提示。"""
        return self._format_usage_tip(
            title,
            "先发送图片、视频、群/私聊文件或 QQ 闪传，再在 5 分钟内发送 ol upload [目标目录]；或直接发送 ol upload [目标目录] <闪传链接>",
            [
                "ol upload",
                "ol upload /movies",
                "ol upload /archive https://qfile.qq.com/q/xxxx",
            ],
            "支持群聊文件、私聊离线文件以及 QQ 闪传多文件（自动保留子目录结构）转存。",
        )

    @staticmethod
    def _truncate_utf8(text: str, max_bytes: int) -> str:
        encoded = text.encode("utf-8")
        if len(encoded) <= max_bytes:
            return text
        return encoded[: max(0, max_bytes)].decode("utf-8", errors="ignore")

    def _sanitize_filename(
        self,
        filename: str,
        fallback: str = "file",
        max_length: int = 100,
        max_bytes: int = 150,
    ) -> str:
        """生成可用于本地临时附件名的安全文件名片段，保留文件扩展名并严格受限于字符数与 UTF-8 字节预算。"""
        raw = (filename or "").replace("\\", "/").split("/")[-1]
        stem_raw, ext_raw = os.path.splitext(raw)
        safe_ext = "".join(c for c in ext_raw if c.isalnum() or c in "._-").strip(" ")
        if safe_ext and not safe_ext.startswith("."):
            safe_ext = "." + safe_ext
        if len(safe_ext) > 24 or len(safe_ext.encode("utf-8")) > 48:
            stem_raw = raw
            safe_ext = ""

        safe_stem = "".join(c for c in stem_raw if c.isalnum() or c in "._- ").strip(" .")
        if not safe_stem:
            safe_stem = "".join(c for c in str(fallback or "file") if c.isalnum() or c in "._- ").strip(" .") or "file"

        keep_len = max(1, max_length - len(safe_ext))
        keep_bytes = max(1, max_bytes - len(safe_ext.encode("utf-8")))
        safe_stem = self._truncate_utf8(safe_stem[:keep_len], keep_bytes).rstrip(" .")
        if not safe_stem:
            fb_clean = "".join(c for c in str(fallback or "file") if c.isalnum() or c in "._- ").strip(" .") or "file"
            safe_stem = self._truncate_utf8(fb_clean[:keep_len], keep_bytes).rstrip(" .") or "f"
        return f"{safe_stem}{safe_ext}"

    def _sanitize_remote_filename(self, filename: str, fallback: str = "file", max_length: int = 180) -> str:
        """清洗 OpenList 远端存储目标文件名，保留合法括号/标点与完整扩展名。"""
        return sanitize_remote_filename(filename, fallback=fallback, max_length=max_length)

    def _unique_suffix(self) -> str:
        """生成临时文件名后缀，避免同一秒内并发请求撞名。"""
        return f"{time.time_ns()}_{uuid.uuid4().hex[:12]}"

    def _render_backup_path(self, path_template: str, group_id="", user_id="") -> str:
        """渲染备份目录模板，支持 {group_id}/{gid}/{group} 与 {user_id}/{uid}/{sender_id} 占位符。"""
        gid_str = str(group_id or "")
        uid_str = str(user_id or "")
        if not (path_template or "").strip():
            template = f"/backup/group_{gid_str}" if gid_str else f"/backup/private_{uid_str or 'unknown'}"
        else:
            template = path_template.strip()
        rendered = (
            template
            .replace("{group_id}", gid_str)
            .replace("{gid}", gid_str)
            .replace("{group}", gid_str)
            .replace("{user_id}", uid_str)
            .replace("{uid}", uid_str)
            .replace("{sender_id}", uid_str)
        )
        return self._normalize_openlist_path(rendered)

    def _get_autobackup_target_path(self, global_cfg: Dict, group_id: str) -> Optional[str]:
        """从自动备份群配置中解析目标路径。"""
        group_id = str(group_id)
        default_path = global_cfg.get("autobackup_default_path", "/backup/group_{group_id}")
        for item in global_cfg.get("autobackup_groups", []):
            if not isinstance(item, str):
                continue
            item = item.strip()
            if not item:
                continue
            if ":" in item:
                gid, path = item.split(":", 1)
                gid = gid.strip()
                path = path.strip()
            else:
                gid = item
                path = ""
            if gid == group_id:
                return self._render_backup_path(path or default_path, group_id=group_id)
        return None

    def _get_private_autobackup_target_path(self, global_cfg: Dict, user_id: str) -> Optional[str]:
        """从自动备份私聊用户配置中解析目标路径（支持指定用户 ID 或 * 通配）。"""
        user_id = str(user_id)
        default_path = global_cfg.get("private_autobackup_default_path", "/backup/private_{user_id}")
        wildcard_path = None
        for item in global_cfg.get("autobackup_private_users", []):
            if not isinstance(item, str):
                continue
            item = item.strip()
            if not item:
                continue
            if ":" in item:
                uid, path = item.split(":", 1)
                uid = uid.strip()
                path = path.strip()
            else:
                uid = item
                path = ""
            if uid == user_id:
                return self._render_backup_path(path or default_path, user_id=user_id)
            if uid in ("*", "all") and wildcard_path is None:
                wildcard_path = self._render_backup_path(path or default_path, user_id=user_id)
        return wildcard_path

    def _compute_temp_cleanup_delay(self, file_path: str, base_delay: int = 15) -> int:
        """根据文件大小动态计算发送后延迟删除时间，避免大文件被 OneBot 读取中途误删。"""
        try:
            size_bytes = os.path.getsize(file_path) if file_path and os.path.exists(file_path) else 0
        except OSError:
            size_bytes = 0
        size_mb = size_bytes / (1024 * 1024)
        if size_mb <= 1:
            return max(10, base_delay)
        return min(600, max(30, int(size_mb * 2) + base_delay))

    async def _cleanup_temp_file(self, file_path: str, delay: Optional[int] = None):
        """延迟清理已发送的临时文件。"""
        wait_seconds = delay if delay is not None else self._compute_temp_cleanup_delay(file_path)
        try:
            await asyncio.sleep(wait_seconds)
        except asyncio.CancelledError:
            pass
        try:
            if file_path and os.path.exists(file_path):
                os.remove(file_path)
        except OSError as e:
            logger.debug(f"清理临时文件失败: {file_path}, err={e}")

    def _normalize_download_headers(self, headers: Dict) -> Dict[str, str]:
        """将 OpenList link.header 转为 aiohttp 可用的单值请求头。"""
        normalized = {}
        if not isinstance(headers, dict):
            return normalized
        for key, value in headers.items():
            if value is None:
                continue
            if isinstance(value, list):
                values = [str(v) for v in value if v is not None]
                if not values:
                    continue
                normalized[key] = "; ".join(values) if key.lower() == "cookie" else ",".join(values)
            else:
                normalized[key] = str(value)
        return normalized

    async def _send_download_link_txt(
        self,
        event: AstrMessageEvent,
        file_name: str,
        file_size: int,
        file_path: str,
        download_url: str,
    ):
        """将下载链接写入 txt 附件发送，避免长文本被平台转为图片。"""
        links_dir = os.path.join(self.data_dir, "links")
        os.makedirs(links_dir, exist_ok=True)
        raw_sender = str(event.get_sender_id() or "").strip()
        safe_sender = "".join(c if c.isalnum() or c in "._-" else "_" for c in raw_sender).strip("._") or "user"
        safe_sender = self._truncate_utf8(safe_sender, 40).rstrip("._") or "user"
        safe_base = self._sanitize_filename(file_name, "download")
        attachment_name = f"{safe_base}_download_link.txt"
        temp_file_path = os.path.join(
            links_dir,
            f"{safe_sender}_{self._unique_suffix()}_{attachment_name}",
        )
        content = (
            "OpenList 下载链接\n\n"
            f"文件: {file_name}\n"
            f"路径: {file_path}\n"
            f"大小: {self._format_file_size(file_size)}\n"
            f"链接: {download_url}\n"
        )
        with open(temp_file_path, "w", encoding="utf-8") as f:
            f.write(content)

        yield event.plain_result(f"✅ 已获取下载链接，正在作为 txt 文件发送: {file_name}")
        yield event.chain_result([File(name=attachment_name, file=temp_file_path)])
        self._spawn_background_task(self._cleanup_temp_file(temp_file_path, delay=20))

    def _format_file_list(self, files: List[Dict], current_path: str, user_config: Dict, user_id: str = None) -> str:
        """格式化文件列表或搜索结果"""
        nav_state = self._get_user_navigation_state(user_id)
        display_header = nav_state.get("display_title") or current_path
        is_search_result = bool(nav_state.get("is_search")) or str(display_header).startswith("🔍 搜索")
        title = f"📁 {display_header}" if not is_search_result else str(display_header)

        if not files:
            return f"{title}\n\n❌ 列表为空"

        max_files_per_page = self._get_positive_int_config(user_config, "max_display_files", 20)
        total_items = len(files)
        total_pages = max(1, (total_items + max_files_per_page - 1) // max_files_per_page)
        raw_page = to_int_or_none(nav_state.get("current_page", 1))
        current_page = min(max(1, raw_page if raw_page is not None else 1), total_pages)
        nav_state["current_page"] = current_page

        start_index = (current_page - 1) * max_files_per_page
        end_index = start_index + max_files_per_page
        items_to_display = files[start_index:end_index]

        result = f"{title}\n\n"

        for i, item in enumerate(items_to_display, start=start_index + 1):
            name = str(item.get("name") or "")
            size = to_int_or_none(item.get("size")) or 0
            modified = str(item.get("modified") or "")
            is_dir = bool(item.get("is_dir", False))

            if is_dir:
                icon = "📂"
            else:
                ext = os.path.splitext(name)[1].lower()
                if ext in [".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"]:
                    icon = "🖼️"
                elif ext in [".mp4", ".avi", ".mkv", ".mov", ".flv"]:
                    icon = "🎬"
                elif ext in [".mp3", ".wav", ".flac", ".aac", ".ogg"]:
                    icon = "🎵"
                elif ext in [".pdf"]:
                    icon = "📄"
                elif ext in [".doc", ".docx"]:
                    icon = "📝"
                elif ext in [".zip", ".rar", ".7z", ".tar", ".gz"]:
                    icon = "📦"
                else:
                    icon = "📄"

            result += f"{i:2d}. {icon} {name}{'/' if is_dir else ''}\n"

            extra_info = []
            if is_search_result:
                parent = item.get("parent", "")
                if parent:
                    parent = self._strip_fixed_base_directory(parent, user_config)
                    extra_info.append(f"📍 {parent}")
                if not is_dir or size > 0:
                    extra_info.append(f"💾 {self._format_file_size(size)}")
            else:
                if not is_dir or size > 0:
                    extra_info.append(f"💾 {self._format_file_size(size)}")

                modified_date_part = modified.split("T")[0] if modified else ""
                if modified_date_part:
                    extra_info.append(f"📅 {modified_date_part}")

            if extra_info:
                result += f"      {' | '.join(extra_info)}\n"

        result += f"\n📄 第 {current_page} / {total_pages} 页"
        if is_search_result:
            result += f" | 📊 总计: {total_items} 个结果"
        else:
            dirs_count = sum(1 for f in files if f.get("is_dir", False))
            files_only_count = total_items - dirs_count
            result += f" | 📊 总计: {dirs_count} 个文件夹, {files_only_count} 个文件"

        result += "\n\n💡 快速导航:"
        result += "\n\n   • ol ls 序号 - 进入目录/获取链接"
        result += "\n\n   • ol download 序号 - 下载并发送文件"
        result += "\n\n   • ol quit - 返回上级目录"
        if total_pages > 1:
            result += "\n   • ol prev - ⬅️ 上一页"
            result += "\n   • ol next - ➡️ 下一页"
        return result

    @filter.event_message_type(filter.EventMessageType.ALL, priority=3)
    async def remember_recent_upload_message(self, event: AstrMessageEvent):
        """记录最近附件与闪传消息，供 ol upload 与私聊备份使用。"""
        await self.upload_service.remember_uploadable_message(event)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=2)
    async def handle_group_file_upload(self, event: AstrMessageEvent):
        """处理群聊/私聊文件与闪传上传事件（自动备份）"""
        return await self.backup_service.handle_group_file_upload(event)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100000)
    async def handle_openlist_root_help(self, event: AstrMessageEvent):
        """拦截已唤醒的 ol 根指令，避免展示框架生成的参数树，同时不误伤普通聊天。"""
        raw_message = (event.message_str or "").strip()
        if not raw_message:
            return
        lower_raw = raw_message.lower()
        if "ol" not in lower_raw and "网盘" not in raw_message:
            return

        is_woken = getattr(event, "is_at_or_wake_command", None)
        if is_woken is False:
            return
        wake_prefixes = self._get_wake_prefixes()
        if is_woken is None and wake_prefixes and self._get_event_group_id(event):
            if not any(raw_message.startswith(prefix) for prefix in wake_prefixes):
                return

        message = raw_message
        for prefix in wake_prefixes:
            if message.startswith(prefix):
                message = message[len(prefix):].strip()
                break
        if message not in ("ol", "网盘"):
            return

        event.stop_event()
        async for result in self.help_service.help_command(event):
            yield result

    @filter.command_group("ol", alias=["网盘"])
    def openlist_group(self):
        """Openlist文件管理命令组"""
        pass

    @openlist_group.command("config", alias=["配置"])
    async def config_command(self, event: AstrMessageEvent, action: str = "show", key: str = "", value: str = ""):
        """配置连接与插件参数。
        示例：
          ol config show
          ol config set openlist_url http://127.0.0.1:5244
        """
        async for result in self.config_command_service.config_command(event, action, key, value):
            yield result

    @openlist_group.command("ls", alias=["列表", "直链"])
    async def list_files(self, event: AstrMessageEvent, path: str = ""):
        """列出目录或获取文件链接。
        示例：
          ol ls /movies
          ol ls 2
        """
        async for result in self.browse_service.list_files(event, path):
            yield result

    @openlist_group.command("next", alias=["下一页"])
    async def next_page(self, event: AstrMessageEvent):
        """查看当前列表下一页。示例：ol next"""
        async for result in self.browse_service.next_page(event):
            yield result

    @openlist_group.command("prev", alias=["上一页"])
    async def prev_page(self, event: AstrMessageEvent):
        """查看当前列表上一页。示例：ol prev"""
        async for result in self.browse_service.prev_page(event):
            yield result

    @openlist_group.command("search", alias=["搜索"])
    async def search_files(self, event: AstrMessageEvent, keyword: str = "", path: str = "/"):
        """搜索文件。
        示例：
          ol search 年度报告
          ol search 年度报告 /docs
        """
        async for result in self.browse_service.search_files(event, keyword, path):
            yield result

    @openlist_group.command("info", alias=["信息"])
    async def file_info(self, event: AstrMessageEvent, path: str = ""):
        """查看文件或目录信息。示例：ol info /docs/report.pdf 或 ol info 1"""
        async for result in self.browse_service.file_info(event, path):
            yield result

    @openlist_group.command("download", alias=["下载"])
    async def get_download_link(self, event: AstrMessageEvent, path: str = ""):
        """下载并发送文件。
        示例：
          ol download 3
          ol download /docs/report.pdf
        """
        async for result in self.browse_service.get_download_link(event, path):
            yield result

    @openlist_group.command("quit", alias=["上一级", "返回"])
    async def quit_navigation(self, event: AstrMessageEvent):
        """返回上级目录。示例：ol quit"""
        async for result in self.browse_service.quit_navigation(event):
            yield result

    @openlist_group.command("upload", alias=["上传"])
    async def upload_command(self, event: AstrMessageEvent, target: str = "", extra: str = ""):
        """上传最近附件消息、私聊文件或 QQ 闪传多文件。
        示例：
          先发送图片、视频、文件或闪传卡片
          ol upload /movies
          ol upload /archive https://qfile.qq.com/q/xxxx
        """
        async for result in self.upload_service.upload_command(event, target, extra):
            yield result

    @openlist_group.command("backup", alias=["备份"])
    async def backup_command(self, event: AstrMessageEvent, path: str = "", group: str = ""):
        """备份群聊文件、私聊文件或闪传文件。
        示例：
          ol backup
          ol backup @123456 /backup/group_123456
        """
        async for result in self.backup_service.backup_command(event, path, group):
            yield result

    @openlist_group.command("fullbackup", alias=["全量备份", "完整备份", "同步备份"])
    async def fullbackup_command(self, event: AstrMessageEvent, arg1: str = "", arg2: str = ""):
        """手动执行一趟当前群聊的全量备份并跳过重复文件（已开启自动备份的群直接保存至自动备份目录）。
        示例：
          ol fullbackup
          网盘 全量备份
          ol fullbackup cancel
        """
        async for result in self.backup_service.fullbackup_command(event, arg1, arg2):
            yield result

    @openlist_group.command("autobackup", alias=["自动备份"])
    async def autobackup_command(self, event: AstrMessageEvent, action: str = "show", target: str = "", path: str = ""):
        """配置群聊或私聊自动备份。
        示例：
          ol autobackup show
          ol autobackup enable @123456 /backup
          ol autobackup cancel @123456
        """
        async for result in self.backup_service.autobackup_command(event, action, target, path):
            yield result

    @openlist_group.command("restore", alias=["恢复"])
    async def restore_command(self, event: AstrMessageEvent, path: str = "", target: str = ""):
        """恢复网盘文件到群或私聊。
        示例：
          ol restore /backup/group_123456
          ol restore /docs @987654
        """
        async for result in self.restore_service.restore_command(event, path, target):
            yield result

    @openlist_group.command("preview", alias=["预览"])
    async def preview_command(self, event: AstrMessageEvent, path: str = ""):
        """预览文本或压缩包。
        示例：
          ol preview 1
          ol preview /data/config.txt
        """
        async for result in self.preview_service.preview_command(event, path):
            yield result

    @openlist_group.command("rm", alias=["删除"])
    async def remove_command(self, event: AstrMessageEvent, path: str = ""):
        """删除文件或文件夹。
        示例：
          ol rm 4
          ol rm /tmp/stale.txt
        """
        async for result in self.browse_service.remove_command(event, path):
            yield result

    @openlist_group.command("mkdir", alias=["新建"])
    async def mkdir_command(self, event: AstrMessageEvent, name: str = ""):
        """创建文件夹。
        示例：
          ol mkdir new_folder
          ol mkdir /data/new_dir
        """
        async for result in self.browse_service.mkdir_command(event, name):
            yield result

    @openlist_group.command("help", alias=["帮助"])
    async def help_command(self, event: AstrMessageEvent):
        """显示完整帮助。示例：ol help"""
        async for result in self.help_service.help_command(event):
            yield result

    async def terminate(self):
        """插件卸载时执行的清理操作：停止正在执行的首次全量备份与后台巡检并回收后台任务"""
        self.backup_service.stop_autobackup_patrol()
        for cancel_evt in list(self.backup_service._autobackup_full_cancel_events.values()):
            cancel_evt.set()
        for cancel_evt in list(self.backup_service._patrol_cancel_events.values()):
            cancel_evt.set()
        pending = [t for t in list(self._background_tasks) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._background_tasks.clear()
        OpenlistClient.clear_token_cache()
        logger.info("OpenList助手已卸载")
