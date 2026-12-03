import asyncio
import json
import os
import posixpath
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import File

from ..lib.onebot_files import (
    extract_flash_descriptors_from_segments,
    extract_flash_descriptors_from_text,
    get_bot_caller,
    is_http_url,
    is_self_event,
    maybe_int_id,
    normalize_message_segments,
    read_field,
    resolve_flash_transfer_files,
    sanitize_relative_subpath,
    to_int_or_none,
)
from .backup_scanner import BackupScanner
from .backup_target import BackupTargetManager
from .backup_uploader import BackupUploader
from .base import PluginService


class BackupService(PluginService):
    """Backup service supporting group files, private chat files, and QQ Flash Transfers."""

    AUTOBACKUP_DEDUP_TTL_SECONDS = 90
    MAX_AUTOBACKUP_DEDUP_KEYS = 1000
    PRIVATE_CACHE_TTL_SECONDS = 24 * 3600
    MAX_PRIVATE_CACHE_USERS = 200
    MAX_PRIVATE_CACHE_RECORDS_PER_USER = 200
    MAX_PENDING_AUTOBACKUP_ITEMS = 500
    MAX_PENDING_RETRY_CYCLES = 10
    PATROL_POLL_SECONDS = 30
    PATROL_RECONNECT_COOLDOWN_SECONDS = 15

    def __init__(self, plugin):
        super().__init__(plugin)
        self._target_locks = {}
        self._target_lock_refs = {}
        self._target_locks_guard = asyncio.Lock()
        self._autobackup_full_cancel_events = {}
        self._autobackup_full_meta = {}
        self._patrol_cancel_events: Dict[str, asyncio.Event] = {}
        self._patrol_run_lock = asyncio.Lock()
        self._patrol_wakeup_event = asyncio.Event()
        self._patrol_task: Optional[asyncio.Task] = None
        self._patrol_manual_reason: Optional[str] = None
        self._startup_catchup_done: bool = False
        self._last_patrol_time: float = 0.0
        self._pending_queue_lock = asyncio.Lock()
        self._recent_autobackup_fingerprints: Dict[str, float] = {}
        self._private_transfer_cache: Dict[str, List[Dict]] = {}
        self.target = BackupTargetManager(self)
        self.scanner = BackupScanner(self)
        self.uploader = BackupUploader(self)

    def _to_int_or_none(self, value):
        return to_int_or_none(value)

    def _backup_item_size(self, item: Dict):
        return to_int_or_none(item.get("file_size", item.get("size")))

    def _backup_item_source_name(self, item: Dict) -> str:
        return item.get("file_name") or item.get("name") or ""

    def _short_backup_fail_reason(self, reason, limit: int = 140) -> str:
        text = str(reason or "未知原因").replace("\n", " ").strip()
        if "wording='" in text:
            text = text.split("wording='", 1)[1].split("'", 1)[0]
        elif "message='" in text:
            text = text.split("message='", 1)[1].split("'", 1)[0]
        if len(text) > limit:
            text = text[: limit - 3] + "..."
        return text or "未知原因"

    @staticmethod
    def _sanitize_retry_item(item: Dict) -> Dict:
        cleaned = {
            k: v for k, v in item.items()
            if k not in ("refresh_url", "file_component", "_component") and not callable(v)
        }
        return cleaned

    def _format_failed_backup_items(self, failed_items: List[Dict], limit: int = 10) -> str:
        if not failed_items:
            return ""
        lines = ["", "❌ 失败文件:"]
        for index, item in enumerate(failed_items[:limit], start=1):
            file_name = item.get("_backup_target_name") or self._backup_item_source_name(item) or "未知文件"
            reason = self._short_backup_fail_reason(item.get("_backup_fail_reason"))
            lines.append(f"{index}. {file_name}")
            lines.append(f"   原因: {reason}")
        remaining = len(failed_items) - limit
        if remaining > 0:
            lines.append(f"... 其余 {remaining} 个失败文件已保存，可使用 ol backup retry 重试。")
        return "\n".join(lines)

    def _is_permanent_group_file_error(self, reason: str) -> bool:
        text = str(reason or "")
        return "文件不存在" in text or "code=-103" in text or "已过期" in text

    def _is_plugin_owned_temp_path(self, file_path: Optional[str]) -> bool:
        """判断本地文件路径是否位于本插件私有数据目录内，防止误删 NapCat/框架共享缓存文件。"""
        if not file_path:
            return False
        try:
            real_file = os.path.realpath(file_path)
            real_data = os.path.realpath(self.data_dir)
            return real_file.startswith(real_data + os.sep)
        except OSError:
            return False

    def _get_pending_autobackup_file(self) -> str:
        return os.path.join(self.data_dir, "autobackup_pending.json")

    def _load_pending_autobackup_items(self) -> List[Dict]:
        pending_file = self._get_pending_autobackup_file()
        try:
            if not os.path.exists(pending_file):
                return []
            with open(pending_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
        except Exception as e:
            logger.warning(f"读取自动备份待补偿队列失败: {pending_file}, err={e}")
        return []

    def _save_pending_autobackup_items(self, items: List[Dict]):
        pending_file = self._get_pending_autobackup_file()
        try:
            if not items:
                if os.path.exists(pending_file):
                    os.remove(pending_file)
                return
            with open(pending_file, "w", encoding="utf-8") as f:
                json.dump(items[-self.MAX_PENDING_AUTOBACKUP_ITEMS:], f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"保存自动备份待补偿队列失败: {pending_file}, err={e}")

    async def _enqueue_pending_autobackup(
        self,
        target_dir: str,
        item: Dict,
        group_id: str = "",
        user_id: str = "",
        reason: str = "",
    ):
        """将非永久性失败的自动备份条目持久化入队，供后台巡检补传。"""
        if self._is_permanent_group_file_error(reason):
            return
        cleaned_item = self._sanitize_retry_item(item)
        if not (cleaned_item.get("file_id") or cleaned_item.get("fileset_id") or is_http_url(cleaned_item.get("url"))):
            return

        norm_dir = self._normalize_openlist_path(target_dir or "/")
        fid_tok = str(
            cleaned_item.get("file_id")
            or cleaned_item.get("fileset_id")
            or cleaned_item.get("file_name")
            or ""
        ).strip().strip("/")
        fidx = cleaned_item.get("file_index", "")
        fsize = self._backup_item_size(cleaned_item)
        dedup_key = f"{norm_dir}|{group_id}|{user_id}|{fid_tok}|{fidx}|{fsize}"

        async with self._pending_queue_lock:
            entries = self._load_pending_autobackup_items()
            updated = False
            for existing in entries:
                if existing.get("key") == dedup_key:
                    existing["item"] = cleaned_item
                    existing["last_reason"] = self._short_backup_fail_reason(reason)
                    existing["updated_at"] = time.time()
                    updated = True
                    break
            if not updated:
                entries.append({
                    "key": dedup_key,
                    "target_dir": norm_dir,
                    "group_id": str(group_id or ""),
                    "user_id": str(user_id or ""),
                    "item": cleaned_item,
                    "retry_cycles": 0,
                    "last_reason": self._short_backup_fail_reason(reason),
                    "updated_at": time.time(),
                })
            self._save_pending_autobackup_items(entries)
            logger.info(
                f"📌 [自动备份] 已加入待补偿重试队列: {norm_dir}/{cleaned_item.get('file_name')} "
                f"(reason={self._short_backup_fail_reason(reason)})"
            )

    def record_private_transfer_cache(
        self,
        user_id: str,
        media_segments: Optional[List[Dict]] = None,
        flash_descriptors: Optional[List[Dict]] = None,
    ):
        """缓存私聊中收到的离线文件或闪传元数据，补充 get_friend_msg_history 覆盖不到的通知事件。"""
        uid = str(user_id or "").strip()
        if not uid:
            return
        file_segs = [
            {
                "type": "file",
                "data": dict(seg.get("data") or {}),
            }
            for seg in (media_segments or [])
            if isinstance(seg, dict) and seg.get("type") == "file"
        ]
        flashes = [dict(d) for d in (flash_descriptors or []) if isinstance(d, dict)]
        if not file_segs and not flashes:
            return

        now = time.time()
        if len(self._private_transfer_cache) >= self.MAX_PRIVATE_CACHE_USERS and uid not in self._private_transfer_cache:
            oldest_uid = next(iter(self._private_transfer_cache))
            self._private_transfer_cache.pop(oldest_uid, None)

        bucket = self._private_transfer_cache.setdefault(uid, [])
        bucket = [r for r in bucket if now - r.get("timestamp", 0) <= self.PRIVATE_CACHE_TTL_SECONDS]
        bucket.append({
            "timestamp": now,
            "media_segments": file_segs,
            "flash_descriptors": flashes,
        })
        if len(bucket) > self.MAX_PRIVATE_CACHE_RECORDS_PER_USER:
            bucket = bucket[-self.MAX_PRIVATE_CACHE_RECORDS_PER_USER:]
        self._private_transfer_cache[uid] = bucket

    def get_private_transfer_cache(self, user_id: str) -> List[Dict]:
        uid = str(user_id or "").strip()
        now = time.time()
        records = self._private_transfer_cache.get(uid, [])
        valid = [r for r in records if now - r.get("timestamp", 0) <= self.PRIVATE_CACHE_TTL_SECONDS]
        if valid:
            self._private_transfer_cache[uid] = valid
        else:
            self._private_transfer_cache.pop(uid, None)
        return valid

    def _prune_autobackup_fingerprints(self, now: float):
        expired = [
            k for k, ts in self._recent_autobackup_fingerprints.items()
            if now - ts > self.AUTOBACKUP_DEDUP_TTL_SECONDS
        ]
        for k in expired:
            self._recent_autobackup_fingerprints.pop(k, None)

    def _record_autobackup_fingerprint_key(self, key: str, now: float):
        if len(self._recent_autobackup_fingerprints) >= self.MAX_AUTOBACKUP_DEDUP_KEYS and key not in self._recent_autobackup_fingerprints:
            oldest = min(self._recent_autobackup_fingerprints, key=self._recent_autobackup_fingerprints.get)
            self._recent_autobackup_fingerprints.pop(oldest, None)
        self._recent_autobackup_fingerprints[key] = now

    def _is_duplicate_autobackup_event(self, fingerprint: str) -> bool:
        """拦截同一闪传或通用事件在短时间内重复上报引发的重复自动备份。"""
        now = time.monotonic()
        self._prune_autobackup_fingerprints(now)
        if fingerprint in self._recent_autobackup_fingerprints:
            return True
        self._record_autobackup_fingerprint_key(fingerprint, now)
        return False

    def _is_duplicate_file_autobackup_event(
        self,
        scope_key: str,
        file_id: Optional[str],
        file_name: str,
        file_size: Optional[int],
    ) -> bool:
        """
        拦截同一文件在短时间内因 notice + message 双事件同时上报引发的重复自动备份。
        兼容两事件中 file_id 有无前导 '/' 差异，以及其中一个事件缺失 file_id 的情况。
        """
        now = time.monotonic()
        self._prune_autobackup_fingerprints(now)
        norm_fid = str(file_id).strip().strip("/") if file_id not in (None, "") else ""
        safe_name = self._sanitize_remote_filename(file_name, fallback="file")
        size_tok = str(file_size) if file_size is not None else "?"
        name_size_suffix = f"{safe_name}:{size_tok}"

        if norm_fid:
            fid_key = f"{scope_key}:fid:{norm_fid}"
            nofid_key = f"{scope_key}:nofid:{name_size_suffix}"
            if fid_key in self._recent_autobackup_fingerprints or nofid_key in self._recent_autobackup_fingerprints:
                self._record_autobackup_fingerprint_key(fid_key, now)
                return True
            self._record_autobackup_fingerprint_key(fid_key, now)
            self._record_autobackup_fingerprint_key(f"{scope_key}:any:{name_size_suffix}", now)
            return False

        nofid_key = f"{scope_key}:nofid:{name_size_suffix}"
        any_key = f"{scope_key}:any:{name_size_suffix}"
        if nofid_key in self._recent_autobackup_fingerprints or any_key in self._recent_autobackup_fingerprints:
            return True
        self._record_autobackup_fingerprint_key(nofid_key, now)
        return False

    @staticmethod
    def _extract_safe_name_and_url(
        name_candidates: List,
        raw_file_field=None,
        raw_url_field=None,
        fallback_name: str = "",
    ) -> Tuple[str, str]:
        """提取文件名与下载 URL，避免将 data['file'] 中的 HTTP 链接误当成文件名。"""
        file_url = str(raw_url_field).strip() if is_http_url(raw_url_field) else ""
        if not file_url and is_http_url(raw_file_field):
            file_url = str(raw_file_field).strip()

        chosen_name = ""
        for cand in name_candidates:
            if cand not in (None, "") and not is_http_url(cand):
                text = str(cand).strip()
                if text:
                    chosen_name = text
                    break

        if not chosen_name and raw_file_field not in (None, "") and not is_http_url(raw_file_field):
            raw_str = str(raw_file_field).strip()
            if raw_str:
                chosen_name = os.path.basename(raw_str.replace("\\", "/")) or raw_str

        if not chosen_name and fallback_name and not is_http_url(fallback_name):
            chosen_name = str(fallback_name).strip()

        if not chosen_name and file_url:
            url_basename = posixpath.basename(unquote(urlparse(file_url).path or "").rstrip("/"))
            if url_basename:
                chosen_name = url_basename

        return chosen_name, file_url

    def _extract_autobackup_payloads(self, event: AstrMessageEvent) -> Tuple[List[Dict], List[Dict]]:
        """
        提取自动备份候选事件，返回 (file_payloads, flash_payloads)。
        同时兼容群文件、私聊离线文件以及 QQ 闪传消息。
        """
        message_obj = getattr(event, "message_obj", None)
        raw_event_data = read_field(message_obj, "raw_message", {})
        if is_self_event(event, raw_event_data):
            return [], []

        group_id = self._get_event_group_id(event)
        sender_id_val = ""
        get_sender_id = getattr(event, "get_sender_id", None)
        if callable(get_sender_id):
            try:
                sender_id_val = str(get_sender_id() or "")
            except Exception:
                sender_id_val = ""
        user_id = str(sender_id_val or read_field(raw_event_data, "user_id") or "")
        is_cmd = self._is_openlist_command_message(event)
        get_messages = getattr(event, "get_messages", None)
        raw_messages = (get_messages() or []) if callable(get_messages) else []
        file_components = [msg for msg in raw_messages if isinstance(msg, File)]

        def component_payload(component: File) -> Dict:
            comp_name, comp_url = self._extract_safe_name_and_url(
                [read_field(component, "name"), read_field(component, "file_name")],
                raw_file_field=read_field(component, "file"),
                raw_url_field=read_field(component, "url"),
            )
            comp_fsize = read_field(component, "file_size")
            if comp_fsize is None:
                comp_fsize = read_field(component, "size")
            return {
                "group_id": group_id,
                "user_id": user_id,
                "file_name": comp_name,
                "file_id": read_field(component, "file_id"),
                "file_hash": read_field(component, "file_hash"),
                "file_size": to_int_or_none(comp_fsize),
                "file_url": comp_url,
                "busid": read_field(component, "busid", 0),
                "file_component": component,
                "source": "component",
            }

        notice_type = read_field(raw_event_data, "notice_type")
        if notice_type == "group_upload":
            file_info = read_field(raw_event_data, "file", {}) or {}
            file_name, file_url = self._extract_safe_name_and_url(
                [read_field(file_info, "name"), read_field(file_info, "file_name")],
                raw_file_field=read_field(file_info, "file"),
                raw_url_field=read_field(file_info, "url", read_field(raw_event_data, "url")),
            )
            file_id = (
                read_field(file_info, "id")
                or read_field(file_info, "file_id")
                or read_field(raw_event_data, "file_id")
            )
            return ([{
                "group_id": read_field(raw_event_data, "group_id", group_id),
                "user_id": str(read_field(raw_event_data, "user_id") or user_id),
                "file_name": file_name,
                "file_id": file_id,
                "file_hash": None,
                "file_size": to_int_or_none(
                    read_field(file_info, "size", read_field(raw_event_data, "file_size"))
                ),
                "file_url": file_url,
                "busid": read_field(file_info, "busid", read_field(raw_event_data, "busid", 0)),
                "file_component": None,
                "source": "notice_group_upload",
            }], [])

        if notice_type == "offline_file":
            file_info = read_field(raw_event_data, "file", {}) or {}
            file_name, file_url = self._extract_safe_name_and_url(
                [read_field(file_info, "name"), read_field(file_info, "file_name")],
                raw_file_field=read_field(file_info, "file"),
                raw_url_field=read_field(file_info, "url", read_field(raw_event_data, "url")),
            )
            file_id = (
                read_field(file_info, "id")
                or read_field(file_info, "file_id")
                or read_field(raw_event_data, "file_id")
            )
            return ([{
                "group_id": None,
                "user_id": str(read_field(raw_event_data, "user_id") or user_id),
                "file_name": file_name,
                "file_id": file_id,
                "file_hash": read_field(file_info, "file_hash") or read_field(file_info, "hash"),
                "file_size": to_int_or_none(
                    read_field(file_info, "size", read_field(raw_event_data, "file_size"))
                ),
                "file_url": file_url,
                "busid": 0,
                "file_component": None,
                "source": "notice_offline_file",
            }], [])

        raw_msg_content = read_field(raw_event_data, "message")
        segments = normalize_message_segments(raw_msg_content)
        file_payloads: List[Dict] = []
        flash_payloads: List[Dict] = []

        if segments:
            file_component_index = 0
            for segment_dict in segments:
                if not isinstance(segment_dict, dict) or segment_dict.get("type") != "file":
                    continue
                data_dict = segment_dict.get("data", {}) or {}
                prelim_name = data_dict.get("name") or data_dict.get("filename") or data_dict.get("file_name")
                file_component = None
                if prelim_name and not is_http_url(prelim_name):
                    for component in file_components:
                        if getattr(component, "name", None) == prelim_name:
                            file_component = component
                            break
                if file_component is None and file_component_index < len(file_components):
                    file_component = file_components[file_component_index]
                file_component_index += 1

                comp_fallback_name = getattr(file_component, "name", "") if file_component else ""
                file_name, file_url = self._extract_safe_name_and_url(
                    [data_dict.get("name"), data_dict.get("filename"), data_dict.get("file_name")],
                    raw_file_field=data_dict.get("file"),
                    raw_url_field=data_dict.get("url"),
                    fallback_name=comp_fallback_name,
                )

                seg_fsize = (
                    data_dict.get("file_size")
                    if data_dict.get("file_size") is not None
                    else data_dict.get("size")
                )
                file_payloads.append({
                    "group_id": group_id,
                    "user_id": user_id,
                    "file_name": file_name,
                    "file_id": data_dict.get("file_id") or data_dict.get("id"),
                    "file_hash": data_dict.get("file_hash") or data_dict.get("hash"),
                    "file_size": to_int_or_none(seg_fsize),
                    "file_url": file_url,
                    "busid": data_dict.get("busid", 0),
                    "file_component": file_component,
                    "source": "message",
                })

            for desc in extract_flash_descriptors_from_segments(segments, include_plain_text=not is_cmd):
                flash_payloads.append({
                    "group_id": group_id,
                    "user_id": user_id,
                    "descriptor": desc,
                    "source": "flash_segment",
                })
        else:
            file_payloads = [component_payload(component) for component in file_components]
            comp_json_segments = [
                {"type": "json", "data": {"data": read_field(comp, "data")}}
                for comp in raw_messages
                if type(comp).__name__.lower() == "json" and read_field(comp, "data")
            ]
            if comp_json_segments:
                for desc in extract_flash_descriptors_from_segments(comp_json_segments, include_plain_text=False):
                    flash_payloads.append({
                        "group_id": group_id,
                        "user_id": user_id,
                        "descriptor": desc,
                        "source": "flash_component",
                    })
            if not is_cmd:
                for desc in extract_flash_descriptors_from_text(getattr(event, "message_str", "") or ""):
                    flash_payloads.append({
                        "group_id": group_id,
                        "user_id": user_id,
                        "descriptor": desc,
                        "source": "flash_text",
                    })

        return file_payloads, flash_payloads

    def _format_backup_scan_summary(self, stats: Dict) -> str:
        raw_count = stats.get("raw_count", 0)
        reported_count = stats.get("reported_count")
        flash_count = stats.get("flash_count", 0)
        deduped_count = stats.get("deduped_count", stats.get("filtered_count", raw_count))
        ext_skipped = stats.get("ext_skipped", 0)
        size_skipped = stats.get("size_skipped", 0)
        duplicate_skipped = stats.get("duplicate_skipped", 0)

        flash_note = f"（含闪传 {flash_count} 个）" if flash_count else ""
        lines = [f"📦 扫描完成：共发现 {raw_count} 个{flash_note}，需备份 {deduped_count} 个。"]
        if reported_count is not None and reported_count != (raw_count - flash_count):
            lines.append(f"📊 群文件系统统计: {reported_count} 个。")
        skipped_parts = []
        if ext_skipped:
            skipped_parts.append(f"后缀 {ext_skipped}")
        if size_skipped:
            skipped_parts.append(f"大小 {size_skipped}")
        if duplicate_skipped:
            skipped_parts.append(f"重复 {duplicate_skipped}")
        if skipped_parts:
            lines.append(f"⏭️ 跳过: {'，'.join(skipped_parts)}。")
        if stats.get("autobackup_reused"):
            lines.append("🔄 当前群已开启自动备份，直接保存至自动备份目录")
        lines.append(f"📂 目标: {stats.get('target_path', '')}")
        return "\n".join(lines)

    async def _acquire_target_lock(self, target_key: str):
        async with self._target_locks_guard:
            lock = self._target_locks.get(target_key)
            if lock is None:
                lock = asyncio.Lock()
                self._target_locks[target_key] = lock
                self._target_lock_refs[target_key] = 0
            self._target_lock_refs[target_key] += 1
        try:
            await lock.acquire()
        except BaseException:
            async with self._target_locks_guard:
                refs = self._target_lock_refs.get(target_key, 0) - 1
                if refs <= 0:
                    self._target_lock_refs.pop(target_key, None)
                    if self._target_locks.get(target_key) is lock:
                        self._target_locks.pop(target_key, None)
                else:
                    self._target_lock_refs[target_key] = refs
            raise
        return lock

    async def _release_target_lock(self, target_key: str, lock):
        lock.release()
        async with self._target_locks_guard:
            refs = self._target_lock_refs.get(target_key, 0) - 1
            if refs <= 0:
                self._target_lock_refs.pop(target_key, None)
                if self._target_locks.get(target_key) is lock:
                    self._target_locks.pop(target_key, None)
            else:
                self._target_lock_refs[target_key] = refs

    async def _resolve_group_upload_target_dir(
        self,
        onebot_target,
        group_id: str,
        file_id: Optional[str],
        target_root_path: str,
    ) -> str:
        """
        OneBot group_upload 事件不携带文件夹路径；通过快速比对群根目录/子目录定位文件真实所属子文件夹，
        避免子目录上传被平铺到根目录后与全量备份产生双份重复。
        """
        norm_root = self._normalize_openlist_path(target_root_path or "/")
        norm_fid = str(file_id or "").strip().strip("/")
        if not group_id or not norm_fid or not get_bot_caller(onebot_target):
            return norm_root

        try:
            gid = maybe_int_id(group_id)
            try:
                res = await self.scanner._fetch_group_folder_listing(
                    onebot_target, gid, folder_id="/", current_path="", expected_count=0
                )
                files, folders, err = res
                if err:
                    return norm_root
            except Exception:
                return norm_root

            if not folders:
                return norm_root

            for f_item in files:
                cand_id = str(f_item.get("file_id") or f_item.get("id") or f_item.get("fileId") or "").strip().strip("/")
                if cand_id and cand_id == norm_fid:
                    return norm_root

            for folder in folders[:30]:
                sub_id = folder.get("folder_id") or folder.get("id") or folder.get("folderId")
                sub_name = (
                    folder.get("folder_name")
                    or folder.get("name")
                    or folder.get("folderName")
                    or ""
                )
                if not sub_id or not sub_name:
                    continue
                sub_expected = to_int_or_none(folder.get("total_file_count", folder.get("file_count")))
                sub_files, _, sub_err = await self.scanner._fetch_group_folder_listing(
                    onebot_target,
                    gid,
                    folder_id=str(sub_id),
                    current_path=sub_name,
                    expected_count=sub_expected,
                )
                if sub_err:
                    continue
                for sf in sub_files:
                    cand_id = str(sf.get("file_id") or sf.get("id") or sf.get("fileId") or "").strip().strip("/")
                    if cand_id and cand_id == norm_fid:
                        safe_sub = sanitize_relative_subpath(sub_name, fallback_name="folder")
                        return self._normalize_openlist_path(f"{norm_root.rstrip('/')}/{safe_sub}")
        except Exception as e:
            logger.debug(f"定位群文件所属子文件夹跳过: group={group_id}, file_id={file_id}, err={e}")

        return norm_root

    async def _run_single_file_autobackup(
        self,
        event: AstrMessageEvent,
        file_component: Optional[File],
        file_name: str,
        file_size: Optional[int],
        file_url: str,
        target_path: str,
        user_config: Dict,
        group_id: str = "",
        user_id: str = "",
        file_id: str = None,
        file_hash: str = None,
        busid: int = 0,
    ) -> None:
        """后台执行单个群聊或私聊文件自动备份，避免阻塞同一条消息上的其他处理器。"""
        async with self.autobackup_semaphore:
            file_path = None
            norm_root_target = self._normalize_openlist_path(target_path)
            effective_target_dir = norm_root_target
            try:
                safe_name = self._sanitize_remote_filename(file_name, fallback="file")
                max_size_mb = self._get_size_limit_mb(user_config, "backup_max_size", 0)
                if max_size_mb > 0 and file_size is not None and file_size > (max_size_mb * 1024 * 1024):
                    logger.info(f"⏭️ [自动备份] 文件 {safe_name} 事件大小 {file_size} 超过限制 {max_size_mb}MB，跳过。")
                    return

                onebot_target = self._resolve_onebot_target(event)
                effective_target_dir = (
                    await self._resolve_group_upload_target_dir(onebot_target, group_id, file_id, target_path)
                    if group_id and file_id
                    else norm_root_target
                )

                logger.info(f"🚀 [自动备份] 发现新文件: {safe_name} -> {effective_target_dir}")
                target_key = self._normalize_openlist_path(f"{effective_target_dir.rstrip('/')}/{safe_name}")
                target_lock = await self._acquire_target_lock(target_key)
                try:
                    source_type = "group" if group_id else "private"
                    item = {
                        "source_type": source_type,
                        "user_id": user_id,
                        "file_id": file_id,
                        "file_hash": file_hash,
                        "file_name": safe_name,
                        "file_size": file_size,
                        "busid": busid,
                        "url": file_url,
                    }
                    async with self._create_openlist_client(user_config) as client:
                        if not await client.ensure_dir(effective_target_dir):
                            logger.error(f"❌ [自动备份] 创建目标目录失败: {effective_target_dir}")
                            await self._enqueue_pending_autobackup(
                                effective_target_dir, item, group_id=group_id, user_id=user_id, reason="创建目标目录失败"
                            )
                            return

                        skip_existing = self._get_bool_config(user_config, "backup_skip_existing", True)
                        existing_files = await self.target.openlist_files_by_name(
                            client, effective_target_dir, refresh=True
                        )
                        if skip_existing:
                            existing = existing_files.get(safe_name)
                            if existing and self.target.existing_entry_matches(existing, file_size):
                                logger.info(f"⏭️ [自动备份] 跳过已存在文件: {effective_target_dir}/{safe_name}")
                                return

                        target_file_name = self.target.resolve_target_name(
                            existing_files,
                            safe_name,
                            item,
                        )
                        if skip_existing and target_file_name != safe_name:
                            resolved_existing = existing_files.get(target_file_name)
                            if resolved_existing and self.target.existing_entry_matches(resolved_existing, file_size):
                                logger.info(
                                    f"⏭️ [自动备份] 跳过已存在同名改名文件: {effective_target_dir}/{target_file_name}"
                                )
                                return
                        if target_file_name != safe_name:
                            item["_backup_target_name"] = target_file_name
                            logger.info(f"📌 [自动备份] 同名冲突文件改名备份: {safe_name} -> {target_file_name}")

                        retry_attempts = self._get_positive_int_config(user_config, "backup_retry_attempts", 3)
                        retry_delay = self._get_positive_int_config(user_config, "backup_retry_delay", 5, minimum=0)
                        fail_reason = "上传失败"
                        if file_url or file_id:
                            success, fail_reason = await self.uploader.upload_group_file_with_retry(
                                onebot_target,
                                client,
                                maybe_int_id(group_id) if group_id else None,
                                item,
                                effective_target_dir,
                                retry_attempts,
                                retry_delay,
                                initial_url=file_url,
                            )
                        elif file_component:
                            get_file_started_at = time.monotonic()
                            file_path = await file_component.get_file()
                            logger.info(
                                f"📥 [自动备份] 本地获取完成: {safe_name}, path={file_path}, "
                                f"elapsed={time.monotonic() - get_file_started_at:.2f}s"
                            )
                            if not file_path or not os.path.exists(file_path):
                                logger.error(f"❌ [自动备份] 无法获取文件路径: {safe_name}")
                                return
                            actual_size = os.path.getsize(file_path)
                            if max_size_mb > 0 and actual_size > (max_size_mb * 1024 * 1024):
                                logger.info(f"⏭️ [自动备份] 文件 {safe_name} 实际下载大小 {actual_size} 超过限制 {max_size_mb}MB，跳过。")
                                return
                            success = False
                            attempts = max(1, retry_attempts)
                            for attempt in range(1, attempts + 1):
                                if await client.upload_file(file_path, effective_target_dir, target_file_name):
                                    success = True
                                    break
                                logger.warning(
                                    f"[自动备份] 本地组件文件 {target_file_name} 第 {attempt}/{attempts} 次上传失败"
                                )
                                if attempt < attempts:
                                    await asyncio.sleep(max(0, retry_delay))
                            fail_reason = "" if success else "本地组件文件上传失败"
                        else:
                            logger.warning(f"⚠️ [自动备份] 无可用下载来源，跳过文件: {safe_name}")
                            return

                        if success:
                            logger.info(f"✅ [自动备份] 文件 {target_file_name} 上传成功。")
                            for inv_dir in sorted({norm_root_target, effective_target_dir}):
                                self._invalidate_openlist_cache(user_config, inv_dir, user_id or None)
                        else:
                            logger.error(f"❌ [自动备份] 文件 {target_file_name} 上传失败: {fail_reason}")
                            await self._enqueue_pending_autobackup(
                                effective_target_dir, item, group_id=group_id, user_id=user_id, reason=fail_reason
                            )
                finally:
                    await self._release_target_lock(target_key, target_lock)
            except Exception as e:
                logger.error(f"❌ [自动备份] 处理文件 {file_name} 出错: {e}", exc_info=True)
                await self._enqueue_pending_autobackup(
                    effective_target_dir,
                    {
                        "source_type": "group" if group_id else "private",
                        "user_id": user_id,
                        "file_id": file_id,
                        "file_hash": file_hash,
                        "file_name": self._sanitize_remote_filename(file_name, fallback="file"),
                        "file_size": file_size,
                        "busid": busid,
                        "url": file_url,
                    },
                    group_id=group_id,
                    user_id=user_id,
                    reason=str(e),
                )
            finally:
                if self._is_plugin_owned_temp_path(file_path):
                    self._remove_file_quietly(file_path, f"[自动备份] 临时文件 file={file_name}")

    async def _run_flash_autobackup(
        self,
        event: AstrMessageEvent,
        descriptor: Dict,
        target_root_path: str,
        user_config: Dict,
        group_id: str = "",
        user_id: str = "",
    ) -> None:
        """后台解析并自动备份 QQ 闪传文件集中的所有符合条件的文件（按单文件粒度控制并发信号量，保留子目录结构）。"""
        try:
            onebot_target = self._resolve_onebot_target(event)
            fileset_id, flash_files = await resolve_flash_transfer_files(onebot_target, descriptor)
            if not flash_files:
                logger.warning(f"⚠️ [闪传自动备份] 未解析到闪传文件列表: {descriptor}")
                return
            logger.info(
                f"⚡ [闪传自动备份] 解析到 {len(flash_files)} 个闪传文件 (fileset={fileset_id}) -> {target_root_path}"
            )
            allowed_exts = self._get_extension_filter(user_config, "backup_allowed_extensions")
            max_size_mb = self._get_size_limit_mb(user_config, "backup_max_size", 0)
            max_size = max_size_mb * 1024 * 1024 if max_size_mb > 0 else 0
            retry_attempts = self._get_positive_int_config(user_config, "backup_retry_attempts", 3)
            retry_delay = self._get_positive_int_config(user_config, "backup_retry_delay", 5, minimum=0)
            skip_existing = self._get_bool_config(user_config, "backup_skip_existing", True)

            async with self._create_openlist_client(user_config) as client:
                ensured_dirs = set()
                uploaded_dirs = set()
                for raw_item in flash_files:
                    item = self.scanner._strip_transient_fields(raw_item)
                    file_name = item.get("file_name") or "flash_file"
                    file_size = to_int_or_none(item.get("file_size"))
                    if allowed_exts and os.path.splitext(file_name.lower())[1] not in allowed_exts:
                        continue
                    if max_size > 0 and file_size is not None and file_size > max_size:
                        continue

                    rel_path = sanitize_relative_subpath(
                        item.get("relative_path") or file_name,
                        fallback_name=file_name,
                    )
                    rel_dir = posixpath.dirname(rel_path)
                    target_dir = (
                        self._normalize_openlist_path(f"{target_root_path.rstrip('/')}/{rel_dir}")
                        if rel_dir
                        else self._normalize_openlist_path(target_root_path)
                    )
                    lock_key = self._normalize_openlist_path(f"{target_dir.rstrip('/')}/{file_name}")
                    async with self.autobackup_semaphore:
                        target_lock = await self._acquire_target_lock(lock_key)
                        try:
                            if target_dir not in ensured_dirs:
                                if not await client.ensure_dir(target_dir):
                                    logger.error(f"❌ [闪传自动备份] 创建目录失败: {target_dir}")
                                    await self._enqueue_pending_autobackup(
                                        target_dir, item, group_id=group_id, user_id=user_id, reason="创建目标目录失败"
                                    )
                                    continue
                                ensured_dirs.add(target_dir)

                            existing_files = await self.target.openlist_files_by_name(client, target_dir, refresh=True)
                            if skip_existing:
                                existing = existing_files.get(file_name)
                                if existing and self.target.existing_entry_matches(existing, file_size):
                                    logger.info(f"⏭️ [闪传自动备份] 跳过已存在文件: {target_dir}/{file_name}")
                                    continue
                            resolved_name = self.target.resolve_target_name(existing_files, file_name, item)
                            if skip_existing and resolved_name != file_name:
                                resolved_existing = existing_files.get(resolved_name)
                                if resolved_existing and self.target.existing_entry_matches(resolved_existing, file_size):
                                    logger.info(f"⏭️ [闪传自动备份] 跳过已存在同名改名文件: {target_dir}/{resolved_name}")
                                    continue
                            if resolved_name != file_name:
                                item["_backup_target_name"] = resolved_name

                            ok, fail_reason = await self.uploader.upload_group_file_with_retry(
                                onebot_target,
                                client,
                                maybe_int_id(group_id) if group_id else None,
                                item,
                                target_dir,
                                retry_attempts,
                                retry_delay,
                                initial_url=item.get("url"),
                            )
                            if ok:
                                uploaded_dirs.add(target_dir)
                            else:
                                await self._enqueue_pending_autobackup(
                                    target_dir, item, group_id=group_id, user_id=user_id, reason=fail_reason
                                )
                        finally:
                            await self._release_target_lock(lock_key, target_lock)

                if uploaded_dirs:
                    for inv_dir in sorted({self._normalize_openlist_path(target_root_path)} | uploaded_dirs):
                        self._invalidate_openlist_cache(user_config, inv_dir, user_id or None)
        except Exception as e:
            logger.error(f"❌ [闪传自动备份] 处理闪传出错: {e}", exc_info=True)

    def _resolve_autobackup_context(self, group_id: str, user_id: str) -> Tuple[Optional[str], Optional[Dict], str]:
        """返回 (target_path, effective_config, scope_key)。"""
        global_cfg = self.get_global_config()
        if group_id:
            target_path = self._get_autobackup_target_path(global_cfg, group_id)
            return target_path, global_cfg, f"group:{group_id}"
        if user_id:
            target_path = self._get_private_autobackup_target_path(global_cfg, user_id)
            effective_cfg = self.get_user_config(user_id)
            return target_path, effective_cfg, f"private:{user_id}"
        return None, None, ""

    def _has_autobackup_targets_or_pending(self, global_cfg: Optional[Dict] = None) -> bool:
        cfg = global_cfg or self.get_global_config()
        if cfg.get("autobackup_groups"):
            return True
        for entry in cfg.get("autobackup_private_users") or []:
            uid = self._autobackup_entry_group_id(entry)
            if uid and uid not in ("*", "all"):
                return True
        return bool(self._load_pending_autobackup_items())

    def _cancel_patrol_for_key(self, cancel_key: str):
        patrol_evt = self._patrol_cancel_events.get(cancel_key)
        if patrol_evt and not patrol_evt.is_set():
            patrol_evt.set()

    def trigger_autobackup_catchup(self, reason: str = "连接恢复补漏"):
        """触发一次后台自动备份巡检补漏（异步合并唤醒，不阻塞事件回调）。"""
        self._patrol_manual_reason = reason
        self._patrol_wakeup_event.set()
        if (self._patrol_task is None or self._patrol_task.done()) and self._has_autobackup_targets_or_pending():
            self.start_autobackup_patrol()

    def start_autobackup_patrol(self):
        """启动后台自动备份巡检守护协程（负责启动补扫、断线重连补扫、定时巡检与失败队列补偿）。"""
        if self._patrol_task is not None and not self._patrol_task.done():
            return self._patrol_task
        self._patrol_task = self._spawn_background_task(self._autobackup_patrol_loop())
        return self._patrol_task

    def stop_autobackup_patrol(self):
        """停止后台自动备份巡检守护协程。"""
        for evt in list(self._patrol_cancel_events.values()):
            evt.set()
        if self._patrol_task is not None and not self._patrol_task.done():
            self._patrol_task.cancel()
        self._patrol_wakeup_event.set()

    async def _retry_pending_autobackup_queue(self, onebot_target, global_cfg: Dict) -> Tuple[int, int]:
        """重试持久化的自动备份失败补偿队列，返回 (成功数, 剩余待重试数)。"""
        async with self._pending_queue_lock:
            pending_entries = self._load_pending_autobackup_items()
        if not pending_entries:
            return 0, 0

        has_caller = bool(onebot_target is not None and get_bot_caller(onebot_target))
        ws_state = self._is_onebot_ws_connected(onebot_target) if has_caller else False
        bot_ready = bool(has_caller and ws_state is not False)

        recovered = 0
        remaining_keys = {}
        for entry in pending_entries:
            key = entry.get("key")
            target_dir = entry.get("target_dir") or "/"
            group_id = str(entry.get("group_id") or "")
            user_id = str(entry.get("user_id") or "")
            item = dict(entry.get("item") or {})
            cycles = int(entry.get("retry_cycles", 0) or 0)
            cfg = global_cfg if group_id else (self.get_user_config(user_id) if user_id else global_cfg)
            if not self._validate_config(cfg):
                remaining_keys[key] = entry
                continue

            has_direct_source = bool(
                is_http_url(item.get("url") or item.get("file_url"))
                or (
                    isinstance(item.get("local_path"), str)
                    and item.get("local_path")
                    and os.path.isfile(item.get("local_path"))
                )
            )
            if not bot_ready and not has_direct_source:
                remaining_keys[key] = entry
                continue

            source_name = self._sanitize_remote_filename(self._backup_item_source_name(item), fallback="file")
            file_name = item.get("_backup_target_name") or source_name
            file_size = self._backup_item_size(item)
            lock_key = self._normalize_openlist_path(f"{target_dir.rstrip('/')}/{source_name}")
            async with self.autobackup_semaphore:
                target_lock = await self._acquire_target_lock(lock_key)
                try:
                    async with self._create_openlist_client(cfg) as client:
                        if not await client.ensure_dir(target_dir):
                            cycles += 1
                            if cycles < self.MAX_PENDING_RETRY_CYCLES:
                                updated_entry = dict(entry, retry_cycles=cycles, updated_at=time.time())
                                remaining_keys[key] = updated_entry
                            continue

                        skip_existing = self._get_bool_config(cfg, "backup_skip_existing", True)
                        existing_files = await self.target.openlist_files_by_name(client, target_dir, refresh=True)
                        if skip_existing:
                            existing = existing_files.get(file_name)
                            if existing and self.target.existing_entry_matches(existing, file_size):
                                recovered += 1
                                continue
                            if file_name != source_name:
                                orig_existing = existing_files.get(source_name)
                                if orig_existing and self.target.existing_entry_matches(orig_existing, file_size):
                                    recovered += 1
                                    continue

                        resolved_name = self.target.resolve_target_name(existing_files, file_name, item)
                        if skip_existing and resolved_name != file_name:
                            resolved_existing = existing_files.get(resolved_name)
                            if resolved_existing and self.target.existing_entry_matches(resolved_existing, file_size):
                                recovered += 1
                                continue
                        if resolved_name != file_name:
                            item["_backup_target_name"] = resolved_name
                            logger.info(f"📌 [自动备份巡检] 同名冲突文件改名补传: {file_name} -> {resolved_name}")
                            file_name = resolved_name

                        retry_attempts = self._get_positive_int_config(cfg, "backup_retry_attempts", 3)
                        retry_delay = self._get_positive_int_config(cfg, "backup_retry_delay", 5, minimum=0)
                        ok, reason = await self.uploader.upload_group_file_with_retry(
                            onebot_target,
                            client,
                            maybe_int_id(group_id) if group_id else None,
                            item,
                            target_dir,
                            retry_attempts,
                            retry_delay,
                            initial_url=item.get("url"),
                        )
                        if ok:
                            recovered += 1
                            self._invalidate_openlist_cache(cfg, target_dir, user_id or None)
                        elif not self._is_permanent_group_file_error(reason):
                            cycles += 1
                            if cycles < self.MAX_PENDING_RETRY_CYCLES:
                                remaining_keys[key] = dict(
                                    entry,
                                    retry_cycles=cycles,
                                    last_reason=self._short_backup_fail_reason(reason),
                                    updated_at=time.time(),
                                )
                except Exception as e:
                    cycles += 1
                    if cycles < self.MAX_PENDING_RETRY_CYCLES:
                        remaining_keys[key] = dict(
                            entry,
                            retry_cycles=cycles,
                            last_reason=self._short_backup_fail_reason(e),
                            updated_at=time.time(),
                        )
                finally:
                    await self._release_target_lock(lock_key, target_lock)

        async with self._pending_queue_lock:
            latest_entries = self._load_pending_autobackup_items()
            processed_key_set = {e.get("key") for e in pending_entries}
            merged = list(remaining_keys.values())
            for newer in latest_entries:
                if newer.get("key") not in processed_key_set:
                    merged.append(newer)
            self._save_pending_autobackup_items(merged)

        if recovered:
            logger.info(f"✅ [自动备份巡检] 待补偿队列补传完成: 成功 {recovered} 个，剩余 {len(remaining_keys)} 个")
        return recovered, len(remaining_keys)

    async def run_autobackup_catchup_once(
        self,
        trigger_reason: str = "自动巡检",
        onebot_target=None,
    ) -> Dict:
        """
        执行一趟静默的自动备份补漏巡检：
        1. 优先重试本地持久化的失败待补偿队列；
        2. 逐个扫描已启用自动备份的群聊与显式私聊会话，跳过网盘已存在文件，补齐断线期间漏掉的文件。
        """
        if self._patrol_run_lock.locked():
            return {"skipped_busy": True, "groups_scanned": 0, "privates_scanned": 0, "pending_recovered": 0}

        async with self._patrol_run_lock:
            global_cfg = self.get_global_config()
            bot_target = onebot_target or self._resolve_background_onebot_target()
            pending_recovered, pending_remaining = await self._retry_pending_autobackup_queue(bot_target, global_cfg)

            groups_scanned = 0
            privates_scanned = 0
            has_caller = bool(bot_target is not None and get_bot_caller(bot_target))
            ws_state = self._is_onebot_ws_connected(bot_target) if has_caller else False
            if not has_caller or ws_state is False:
                return {
                    "skipped_busy": False,
                    "bot_ready": False,
                    "groups_scanned": 0,
                    "privates_scanned": 0,
                    "pending_recovered": pending_recovered,
                    "pending_remaining": pending_remaining,
                }

            if self._validate_config(global_cfg):
                for entry in global_cfg.get("autobackup_groups") or []:
                    gid = self._autobackup_entry_group_id(entry)
                    if not gid:
                        continue
                    target_path = self._get_autobackup_target_path(global_cfg, gid)
                    if not target_path or gid in self._autobackup_full_cancel_events:
                        continue
                    patrol_cancel = asyncio.Event()
                    self._patrol_cancel_events[gid] = patrol_cancel
                    try:
                        logger.info(f"🔍 [自动备份巡检] ({trigger_reason}) 扫描群 {gid} 漏备份文件 -> {target_path}")
                        patrol_cfg = dict(global_cfg)
                        patrol_cfg["backup_skip_existing"] = True
                        async for _ in self._do_backup_logic(
                            bot_target,
                            None,
                            maybe_int_id(gid),
                            target_path,
                            patrol_cfg,
                            is_auto=True,
                            cancel_event=patrol_cancel,
                            cancel_title="自动巡检补漏",
                            force_skip_existing=True,
                        ):
                            pass
                        groups_scanned += 1
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        logger.warning(f"⚠️ [自动备份巡检] 群 {gid} 补漏扫描异常: {e}")
                    finally:
                        if self._patrol_cancel_events.get(gid) is patrol_cancel:
                            self._patrol_cancel_events.pop(gid, None)

            for entry in global_cfg.get("autobackup_private_users") or []:
                uid = self._autobackup_entry_group_id(entry)
                if not uid or uid in ("*", "all"):
                    continue
                cancel_key = f"private:{uid}"
                if cancel_key in self._autobackup_full_cancel_events:
                    continue
                target_path = self._get_private_autobackup_target_path(global_cfg, uid)
                u_cfg = self.get_user_config(uid)
                if not target_path or not self._validate_config(u_cfg):
                    continue
                patrol_cancel = asyncio.Event()
                self._patrol_cancel_events[cancel_key] = patrol_cancel
                try:
                    logger.info(f"🔍 [自动备份巡检] ({trigger_reason}) 扫描私聊 {uid} 漏备份文件 -> {target_path}")
                    patrol_cfg = dict(u_cfg)
                    patrol_cfg["backup_skip_existing"] = True
                    async for _ in self._do_backup_logic(
                        bot_target,
                        None,
                        None,
                        target_path,
                        patrol_cfg,
                        private_user_id=uid,
                        is_auto=True,
                        cancel_event=patrol_cancel,
                        cancel_title="自动巡检补漏",
                        force_skip_existing=True,
                    ):
                        pass
                    privates_scanned += 1
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning(f"⚠️ [自动备份巡检] 私聊 {uid} 补漏扫描异常: {e}")
                finally:
                    if self._patrol_cancel_events.get(cancel_key) is patrol_cancel:
                        self._patrol_cancel_events.pop(cancel_key, None)

            self._startup_catchup_done = True
            self._last_patrol_time = time.monotonic()
            return {
                "skipped_busy": False,
                "bot_ready": True,
                "groups_scanned": groups_scanned,
                "privates_scanned": privates_scanned,
                "pending_recovered": pending_recovered,
                "pending_remaining": pending_remaining,
            }

    async def _autobackup_patrol_loop(self):
        """后台巡检主循环：处理启动首次补扫、WebSocket 断线重连恢复补扫以及周期性巡检。"""
        last_ws_connected: Optional[bool] = None
        try:
            # 启动初期：若已配置自动备份目标或存在待补偿队列，等待协议端连接就绪后执行一次启动补漏
            if not self._startup_catchup_done and self._has_autobackup_targets_or_pending():
                for _ in range(5):
                    bot_target = self._resolve_background_onebot_target()
                    ws_state = self._is_onebot_ws_connected(bot_target)
                    if bot_target is not None and get_bot_caller(bot_target) and ws_state is not False:
                        res = await self.run_autobackup_catchup_once("启动自动补漏", onebot_target=bot_target)
                        if res.get("bot_ready"):
                            last_ws_connected = True if ws_state is None else ws_state
                            break
                    await asyncio.sleep(2)
                else:
                    # 即使 OneBot 尚未连上，若仅有纯 URL 待补偿项也先尝试一轮
                    await self._retry_pending_autobackup_queue(None, self.get_global_config())

            cooldown_wait_seconds: Optional[float] = None
            while True:
                if cooldown_wait_seconds is not None:
                    self._patrol_wakeup_event.clear()
                    try:
                        await asyncio.wait_for(self._patrol_wakeup_event.wait(), timeout=cooldown_wait_seconds)
                    except asyncio.TimeoutError:
                        pass
                    cooldown_wait_seconds = None
                else:
                    if not self._patrol_wakeup_event.is_set():
                        try:
                            await asyncio.wait_for(self._patrol_wakeup_event.wait(), timeout=self.PATROL_POLL_SECONDS)
                        except asyncio.TimeoutError:
                            pass
                    self._patrol_wakeup_event.clear()

                global_cfg = self.get_global_config()
                if not self._has_autobackup_targets_or_pending(global_cfg):
                    self._patrol_manual_reason = None
                    continue

                bot_target = self._resolve_background_onebot_target()
                curr_ws = self._is_onebot_ws_connected(bot_target)
                reconnected = last_ws_connected is False and curr_ws is True
                if curr_ws is not None:
                    last_ws_connected = curr_ws

                if reconnected and not self._patrol_manual_reason:
                    self._patrol_manual_reason = "检测到 OneBot 断线重连"

                now = time.monotonic()
                manual_reason = self._patrol_manual_reason
                if manual_reason:
                    elapsed = now - self._last_patrol_time
                    if self._last_patrol_time == 0.0 or elapsed >= self.PATROL_RECONNECT_COOLDOWN_SECONDS:
                        res = await self.run_autobackup_catchup_once(manual_reason, onebot_target=bot_target)
                        if res.get("bot_ready"):
                            if self._patrol_manual_reason == manual_reason:
                                self._patrol_manual_reason = None
                        else:
                            cooldown_wait_seconds = 2.0
                    else:
                        remaining = self.PATROL_RECONNECT_COOLDOWN_SECONDS - elapsed
                        cooldown_wait_seconds = max(1.0, float(remaining))
                    continue

                interval_min = self._get_size_limit_mb(global_cfg, "autobackup_sync_interval_minutes", 30)
                if interval_min > 0 and (now - self._last_patrol_time >= interval_min * 60):
                    await self.run_autobackup_catchup_once("定时巡检补漏", onebot_target=bot_target)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error(f"❌ [自动备份巡检] 守护协程异常退出: {e}", exc_info=True)

    async def handle_group_file_upload(self, event: AstrMessageEvent):
        """处理群聊文件、私聊离线文件与 QQ 闪传事件（自动备份），并监听重连生命周期事件。"""
        onebot_target = self._resolve_onebot_target(event)
        message_obj = getattr(event, "message_obj", None)
        raw_event_data = read_field(message_obj, "raw_message", {})
        if (
            read_field(raw_event_data, "post_type") == "meta_event"
            and read_field(raw_event_data, "meta_event_type") == "lifecycle"
            and read_field(raw_event_data, "sub_type") == "connect"
        ):
            if self._has_autobackup_targets_or_pending():
                self.trigger_autobackup_catchup("OneBot 生命周期重连")
            return

        if (
            not self._startup_catchup_done
            and self._patrol_task is not None
            and get_bot_caller(onebot_target)
            and self._has_autobackup_targets_or_pending()
        ):
            self.trigger_autobackup_catchup("首次连接就绪补漏")

        file_payloads, flash_payloads = self._extract_autobackup_payloads(event)
        if not file_payloads and not flash_payloads:
            return

        for payload in file_payloads:
            file_name = payload.get("file_name")
            if not file_name:
                continue
            file_id = payload.get("file_id")
            file_hash = payload.get("file_hash")
            file_size = payload.get("file_size")
            file_url = payload.get("file_url")
            file_component = payload.get("file_component")
            group_id = str(payload.get("group_id") or "")
            user_id = str(payload.get("user_id") or "")
            if not group_id and not user_id:
                continue
            if not (file_id or file_url or file_component):
                continue

            target_path, user_config, scope_key = self._resolve_autobackup_context(group_id, user_id)
            if not target_path or not user_config:
                continue
            if not self._validate_config(user_config):
                logger.warning(f"⚠️ [自动备份] {scope_key} 触发了自动备份，但未找到有效的 Openlist 配置。")
                continue

            if file_size is not None:
                max_size_mb = self._get_size_limit_mb(user_config, "backup_max_size", 0)
                if max_size_mb > 0 and file_size > (max_size_mb * 1024 * 1024):
                    logger.info(f"⏭️ [自动备份] 文件 {file_name} 超过限制 {max_size_mb}MB，跳过。")
                    continue

            allowed_exts = self._get_extension_filter(user_config, "backup_allowed_extensions")
            if allowed_exts:
                ext = os.path.splitext(file_name.lower())[1]
                if ext not in allowed_exts:
                    logger.info(f"⏭️ [自动备份] 文件 {file_name} 后缀 {ext} 不在允许范围内，跳过。")
                    continue

            if self._is_duplicate_file_autobackup_event(scope_key, file_id, file_name, file_size):
                logger.debug(
                    f"⏭️ [自动备份] 忽略短时间内重复上报的文件事件: scope={scope_key}, id={file_id}, name={file_name}"
                )
                continue

            task_user_config = dict(user_config)
            self._spawn_background_task(
                self._run_single_file_autobackup(
                    event=event,
                    file_component=file_component,
                    file_name=file_name,
                    file_size=file_size,
                    file_url=file_url or "",
                    target_path=target_path,
                    user_config=task_user_config,
                    group_id=group_id,
                    user_id=user_id,
                    file_id=file_id,
                    file_hash=file_hash,
                    busid=payload.get("busid", 0),
                )
            )
            logger.info(
                f"🧵 [自动备份] 已转入后台任务: scope={scope_key}, file={file_name}, "
                f"source={payload.get('source')}, has_file_id={bool(file_id)}, has_url={bool(file_url)}"
            )

        for f_payload in flash_payloads:
            group_id = str(f_payload.get("group_id") or "")
            user_id = str(f_payload.get("user_id") or "")
            descriptor = f_payload.get("descriptor") or {}
            if not group_id and not user_id:
                continue
            target_path, user_config, scope_key = self._resolve_autobackup_context(group_id, user_id)
            if not target_path or not user_config or not self._validate_config(user_config):
                continue

            flash_id = descriptor.get("fileset_id") or descriptor.get("share_code") or descriptor.get("url")
            if not flash_id:
                continue
            fingerprint = f"{scope_key}:flash:{flash_id}"
            if self._is_duplicate_autobackup_event(fingerprint):
                continue

            self._spawn_background_task(
                self._run_flash_autobackup(
                    event=event,
                    descriptor=dict(descriptor),
                    target_root_path=target_path,
                    user_config=dict(user_config),
                    group_id=group_id,
                    user_id=user_id,
                )
            )
            logger.info(f"🧵 [闪传自动备份] 已转入后台任务: scope={scope_key}, flash={flash_id}")

    async def _backup_group_files(self, event: AstrMessageEvent, group_id, target_path: str, user_config: Dict):
        """执行群文件备份"""
        async for result in self._do_backup_logic(
            self._resolve_onebot_target(event),
            event,
            group_id,
            target_path,
            user_config,
            retry_key=self._get_backup_retry_key(event),
        ):
            yield result

    async def _backup_private_files(self, event: AstrMessageEvent, private_user_id: str, target_path: str, user_config: Dict):
        """执行私聊文件与闪传手动备份"""
        async for result in self._do_backup_logic(
            self._resolve_onebot_target(event),
            event,
            None,
            target_path,
            user_config,
            private_user_id=str(private_user_id),
            retry_key=self._get_backup_retry_key(event),
        ):
            yield result

    async def _retry_last_backup(
        self,
        event: AstrMessageEvent,
        user_config: Dict,
        force_skip_existing: bool = False,
    ):
        """重试最近一次手动备份失败项。"""
        retry_key = self._get_backup_retry_key(event)
        retry_state = self._load_backup_retry_state(retry_key)
        if not retry_state or not retry_state.get("items"):
            yield event.plain_result("💡 当前会话没有可重试的备份失败项。")
            return

        effective_config = user_config
        if not self._validate_config(effective_config) and retry_state.get("used_global_config"):
            global_cfg = self.get_global_config()
            if self._validate_config(global_cfg):
                effective_config = global_cfg
        if not self._validate_config(effective_config):
            yield event.plain_result(self._format_usage_tip(
                "请先配置 OpenList 连接信息",
                "ol config setup",
                [
                    "ol config setup",
                    "ol config set openlist_url http://127.0.0.1:5244",
                    "ol config test",
                ],
            ))
            return

        scope_type = retry_state.get("scope_type", "group")
        group_id = retry_state.get("group_id")
        private_user_id = retry_state.get("private_user_id")
        target_path = retry_state["target_path"]
        failed_items = retry_state["items"]
        effective_force_skip = force_skip_existing or bool(retry_state.get("force_skip_existing", False))
        if effective_force_skip:
            effective_config = dict(effective_config)
            effective_config["backup_skip_existing"] = True

        if scope_type == "private" or (not group_id and private_user_id):
            sender_id = str(event.get_sender_id())
            if str(private_user_id) != sender_id and not self._is_bot_global_admin(event):
                yield event.plain_result("❌ 权限不足：只能重试本人私聊备份，或由机器人管理员操作。")
                return
        elif group_id:
            if await self._deny_if_no_target_group_permission(event, group_id, "备份重试"):
                yield event.plain_result("❌ 权限不足：只能重试当前群备份，或由目标群群主/管理员重试指定群备份。")
                return

        self._delete_backup_retry_state(retry_key)
        yield event.plain_result(
            f"🔁 开始重试上次备份失败的 {len(failed_items)} 个文件\n"
            f"📂 目标: {target_path}"
        )
        async for result in self._do_backup_logic(
            self._resolve_onebot_target(event),
            event,
            group_id,
            target_path,
            effective_config,
            private_user_id=private_user_id,
            is_auto=False,
            items_override=failed_items,
            retry_key=retry_key,
            is_retry=True,
            force_skip_existing=effective_force_skip,
            used_global_config=bool(retry_state.get("used_global_config", False)),
        ):
            yield result

    async def _do_backup_logic(
        self,
        bot,
        event: AstrMessageEvent,
        group_id,
        target_path: str,
        user_config: Dict,
        private_user_id: Optional[str] = None,
        is_auto: bool = False,
        items_override: Optional[List[Dict]] = None,
        retry_key: str = None,
        is_retry: bool = False,
        cancel_event: Optional[asyncio.Event] = None,
        cancel_title: str = "备份任务",
        force_skip_existing: bool = False,
        autobackup_reused: bool = False,
        used_global_config: bool = False,
    ):
        """核心备份逻辑，支持群文件、私聊文件与闪传的手动和自动备份"""
        cancelled = False
        is_private_scope = bool(private_user_id and not group_id)
        scope_label = f"私聊 {private_user_id}" if is_private_scope else f"群 {group_id}"

        def should_cancel() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        if not is_auto and not is_retry:
            logger.info(f"🔍 [备份] 正在扫描 {scope_label} 的文件与闪传")

        if items_override is not None:
            filtered_items = list(items_override)
            scan_stats = {
                "raw_count": len(filtered_items),
                "filtered_count": len(filtered_items),
                "target_path": target_path,
            }
            original_count = len(filtered_items)
            filtered_items = self.target.deduplicate_backup_items(filtered_items, target_path)
            scan_stats["deduped_count"] = len(filtered_items)
            scan_stats["duplicate_skipped"] = original_count - len(filtered_items)
        elif is_private_scope:
            scan_result = await self.scanner.scan_private(
                bot,
                str(private_user_id),
                target_path,
                user_config,
                cached_records=self.get_private_transfer_cache(str(private_user_id)),
                cancel_event=cancel_event,
            )
            if scan_result.get("cancelled") or should_cancel():
                if not is_auto:
                    yield event.plain_result(
                        f"🛑 {cancel_title}已取消\n"
                        f"📊 已处理: 总计 0, 成功 0, 跳过 0, 失败 0, 未处理 0\n"
                        f"📂 目标: {target_path}"
                    )
                return
            if not scan_result.get("found"):
                if not is_auto:
                    yield event.plain_result("💡 未在当前私聊历史或缓存中找到可备份的文件或 QQ 闪传。")
                return
            filtered_items = scan_result["items"]
            scan_stats = scan_result["stats"]
        else:
            scan_result = await self.scanner.scan(
                bot,
                group_id,
                target_path,
                user_config,
                cancel_event=cancel_event,
            )
            if scan_result.get("cancelled") or should_cancel():
                if not is_auto:
                    yield event.plain_result(
                        f"🛑 {cancel_title}已取消\n"
                        f"📊 已处理: 总计 0, 成功 0, 跳过 0, 失败 0, 未处理 0\n"
                        f"📂 目标: {target_path}"
                    )
                else:
                    logger.info(f"🛑 [自动备份] 任务已取消。{scope_label}: 扫描阶段取消")
                return
            if not scan_result.get("found"):
                if not is_auto:
                    scan_error = scan_result.get("error")
                    reported_count = (scan_result.get("stats") or {}).get("reported_count")
                    if scan_error:
                        short_err = self._short_backup_fail_reason(scan_error)
                        count_tip = f"\n📊 群文件系统统计: {reported_count} 个。" if reported_count else ""
                        yield event.plain_result(f"❌ 获取群文件列表失败：{short_err}{count_tip}")
                    elif reported_count and reported_count > 0:
                        yield event.plain_result(
                            f"⚠️ 群文件系统统计有 {reported_count} 个文件，但协议端返回列表为空（可能受限于协议端缓存未同步或账号权限）。"
                        )
                    elif cancel_title == "首次全量备份":
                        yield event.plain_result(
                            f"💡 当前群暂无存量群文件或近期闪传，后续新上传的文件将自动备份至 {target_path}。"
                        )
                    else:
                        yield event.plain_result("💡 当前群暂无可备份的群文件或近期闪传。")
                return
            filtered_items = scan_result["items"]
            scan_stats = scan_result["stats"]

        if autobackup_reused:
            scan_stats["autobackup_reused"] = True

        if not filtered_items:
            if not is_auto:
                message = "⚠️ 没有可重试的失败项。" if is_retry else "⚠️ 扫描完成，但没有符合过滤条件的文件需要备份。"
                yield event.plain_result(message)
            return

        total = len(filtered_items)
        if should_cancel():
            if not is_auto:
                yield event.plain_result(
                    f"🛑 {cancel_title}已取消\n"
                    f"📊 已处理: 总计 {total}, 成功 0, 跳过 0, 失败 0, 未处理 {total}\n"
                    f"📂 目标: {target_path}"
                )
            return

        success_count = 0
        fail_count = 0
        skipped_count = 0
        failed_items = []
        retry_attempts = self._get_positive_int_config(user_config, "backup_retry_attempts", 3)
        retry_delay = self._get_positive_int_config(user_config, "backup_retry_delay", 5, minimum=0)
        skip_existing = True if force_skip_existing else self._get_bool_config(user_config, "backup_skip_existing", True)
        existing_cache = {}
        existing_cache_lock = asyncio.Lock()
        uploaded_dirs = set()

        async with self._create_openlist_client(user_config) as client:
            prepared_dirs = set()
            list_failed_dirs = set()

            async def get_existing_files(target_dir: str) -> Dict[str, Dict]:
                target_dir = target_dir or "/"
                async with existing_cache_lock:
                    return dict(existing_cache.get(target_dir, {}))

            async def record_uploaded_file(target_dir: str, fname: str, fsize):
                target_dir = target_dir or "/"
                async with existing_cache_lock:
                    dir_map = existing_cache.setdefault(target_dir, {})
                    dir_map[fname] = {"name": fname, "size": fsize if fsize is not None else 1}

            async def refresh_existing_files(target_dir: str) -> Dict[str, Dict]:
                target_dir = target_dir or "/"
                list_result = await client.list_files(target_dir, per_page=0, refresh=True)
                files = {}
                if list_result is None:
                    list_failed_dirs.add(target_dir)
                    logger.warning(
                        f"⚠️ [备份] 获取目标目录文件列表失败，本轮不对该目录执行已存在跳过: {target_dir}"
                    )
                else:
                    for existing in list_result.get("content") or []:
                        if not existing.get("is_dir", False):
                            files[existing.get("name", "")] = existing
                async with existing_cache_lock:
                    existing_cache[target_dir] = files
                return files

            target_dirs = sorted(
                {
                    (self.target.item_target(target_path, item)[0] or "/")
                    for item in filtered_items
                }
            )
            failed_dirs = set()
            for target_dir in target_dirs:
                if should_cancel():
                    cancelled = True
                    break
                logger.info(f"📁 [备份] 检查/创建目标目录: {target_dir}")
                if await client.ensure_dir(target_dir):
                    prepared_dirs.add(target_dir)
                else:
                    failed_dirs.add(target_dir)
                    logger.error(f"❌ [备份] 创建目标目录失败: {target_dir}")

            if not cancelled:
                for target_dir in sorted(prepared_dirs):
                    if should_cancel():
                        cancelled = True
                        break
                    await refresh_existing_files(target_dir)

            upload_items = []
            if failed_dirs:
                for item in filtered_items:
                    target_dir, file_name, _ = self.target.item_target(target_path, item)
                    target_dir = target_dir or "/"
                    if target_dir in failed_dirs:
                        fail_count += 1
                        failed_item = self._sanitize_retry_item(item)
                        failed_item["_backup_fail_reason"] = f"创建目标目录失败: {target_dir}"
                        failed_items.append(failed_item)
                        logger.error(f"❌ [备份] 目标目录创建失败，跳过文件: {target_dir}/{file_name}")
                    else:
                        upload_items.append(item)
            else:
                upload_items = list(filtered_items)

            if not is_auto and not cancelled:
                if upload_items:
                    if is_retry:
                        logger.info(f"🚀 [备份] 目录检查完成，开始重试备份: {target_path}")
                    else:
                        yield event.plain_result(
                            f"{self._format_backup_scan_summary(scan_stats)}\n"
                            f"🚀 开始备份"
                        )
                elif failed_dirs:
                    yield event.plain_result(f"❌ 目标目录创建失败，无法开始备份: {', '.join(sorted(failed_dirs))}")

            async def process_one_item(item):
                nonlocal success_count, fail_count, skipped_count
                if should_cancel():
                    return
                target_dir, file_name, _ = self.target.item_target(target_path, item)
                original_target_dir, original_file_name, _ = self.target.item_target(target_path, item, use_override=False)
                if not file_name:
                    fail_count += 1
                    failed_item = self._sanitize_retry_item(item)
                    failed_item["_backup_fail_reason"] = "文件名为空"
                    failed_items.append(failed_item)
                    return

                lock_key = self.target.item_lock_key(target_path, item)
                target_lock = await self._acquire_target_lock(lock_key)
                try:
                    target_dir = target_dir or "/"
                    if target_dir not in prepared_dirs and not await client.ensure_dir(target_dir):
                        fail_count += 1
                        failed_item = self._sanitize_retry_item(item)
                        failed_item["_backup_fail_reason"] = f"创建目标目录失败: {target_dir}"
                        failed_items.append(failed_item)
                        return

                    if should_cancel():
                        return

                    existing_files = await get_existing_files(target_dir)
                    can_check_existing = skip_existing and target_dir not in list_failed_dirs
                    item_size = self._backup_item_size(item)
                    if can_check_existing:
                        existing = existing_files.get(file_name)
                        if existing and self.target.existing_entry_matches(existing, item_size):
                            skipped_count += 1
                            logger.info(f"⏭️ [备份] 跳过已存在文件: {target_dir}/{file_name}")
                            return
                        if (
                            item.get("_backup_target_name")
                            and original_target_dir == target_dir
                            and original_file_name != file_name
                        ):
                            original_existing = existing_files.get(original_file_name)
                            if original_existing and self.target.existing_entry_matches(original_existing, item_size):
                                skipped_count += 1
                                logger.info(f"⏭️ [备份] 跳过已存在文件: {target_dir}/{original_file_name}")
                                return

                    resolved_name = self.target.resolve_target_name(existing_files, file_name, item)
                    resolved_existing = existing_files.get(resolved_name)
                    if (
                        can_check_existing
                        and resolved_existing
                        and self.target.existing_entry_matches(resolved_existing, item_size)
                    ):
                        skipped_count += 1
                        logger.info(f"⏭️ [备份] 跳过已存在文件: {target_dir}/{resolved_name}")
                        return

                    if resolved_name != file_name:
                        item = dict(item)
                        item["_backup_target_name"] = resolved_name
                        logger.info(f"📌 [备份] 同名冲突文件改名备份: {file_name} -> {resolved_name}")
                        file_name = resolved_name

                    if should_cancel():
                        return

                    up_res, reason = await self.uploader.upload_group_file_with_retry(
                        bot,
                        client,
                        group_id,
                        item,
                        target_dir,
                        retry_attempts,
                        retry_delay,
                    )
                    if up_res:
                        success_count += 1
                        uploaded_dirs.add(target_dir)
                        await record_uploaded_file(target_dir, file_name, item_size)
                    else:
                        fail_count += 1
                        failed_item = self._sanitize_retry_item(item)
                        failed_item["_backup_fail_reason"] = self._short_backup_fail_reason(reason)
                        failed_items.append(failed_item)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    reason = self._short_backup_fail_reason(e)
                    logger.error(f"备份文件 {file_name} 失败: {reason}", exc_info=True)
                    fail_count += 1
                    failed_item = self._sanitize_retry_item(item)
                    failed_item["_backup_fail_reason"] = reason
                    failed_items.append(failed_item)
                finally:
                    await self._release_target_lock(lock_key, target_lock)

            if not cancelled and upload_items:
                queue: asyncio.Queue = asyncio.Queue()
                for entry in upload_items:
                    queue.put_nowait(entry)

                progress_counter = 0

                async def worker():
                    nonlocal progress_counter
                    while not should_cancel():
                        try:
                            current_item = queue.get_nowait()
                        except asyncio.QueueEmpty:
                            return
                        try:
                            await process_one_item(current_item)
                        finally:
                            queue.task_done()
                            progress_counter += 1
                            if progress_counter % 5 == 0 or progress_counter == len(upload_items):
                                processed_count = min(total, success_count + skipped_count + fail_count)
                                logger.info(
                                    f"⏳ 备份进度: {processed_count}/{total} "
                                    f"(成功: {success_count}, 跳过: {skipped_count}, 失败: {fail_count})"
                                )

                worker_count = min(3, len(upload_items))
                workers = [asyncio.create_task(worker()) for _ in range(worker_count)]
                workers_future = asyncio.gather(*workers, return_exceptions=True)
                cancel_waiter = None
                try:
                    if cancel_event is None:
                        await workers_future
                    else:
                        cancel_waiter = asyncio.create_task(cancel_event.wait())
                        done, _ = await asyncio.wait(
                            {workers_future, cancel_waiter},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if cancel_waiter in done and cancel_event.is_set():
                            cancelled = True
                            for w in workers:
                                if not w.done():
                                    w.cancel()
                            await workers_future
                        else:
                            await workers_future
                            if cancel_event.is_set():
                                cancelled = True
                finally:
                    if cancel_waiter is not None and not cancel_waiter.done():
                        cancel_waiter.cancel()
                    for w in workers:
                        if not w.done():
                            w.cancel()
                    cleanup_awaitables = list(workers)
                    if cancel_waiter is not None:
                        cleanup_awaitables.append(cancel_waiter)
                    await asyncio.gather(*cleanup_awaitables, return_exceptions=True)

        def invalidate_backup_dirs():
            for inv_dir in sorted({self._normalize_openlist_path(target_path)} | uploaded_dirs):
                self._invalidate_openlist_cache(user_config, inv_dir)

        if cancelled or should_cancel():
            if success_count:
                invalidate_backup_dirs()
            processed_count = success_count + skipped_count + fail_count
            remaining_count = max(0, total - processed_count)
            if not is_auto:
                if retry_key and failed_items:
                    self._save_backup_retry_state(
                        retry_key,
                        {
                            "scope_type": "private" if is_private_scope else "group",
                            "group_id": group_id,
                            "private_user_id": private_user_id,
                            "target_path": target_path,
                            "items": failed_items,
                            "force_skip_existing": bool(force_skip_existing),
                            "used_global_config": bool(used_global_config),
                            "timestamp": time.time(),
                        },
                    )
                failed_list = self._format_failed_backup_items(failed_items)
                yield event.plain_result(
                    f"🛑 {cancel_title}已取消\n"
                    f"📊 已处理: 总计 {total}, 成功 {success_count}, 跳过 {skipped_count}, "
                    f"失败 {fail_count}, 未处理 {remaining_count}\n"
                    f"📂 目标: {target_path}"
                    f"{failed_list}"
                )
            else:
                logger.info(
                    f"🛑 [自动备份] 任务已取消。{scope_label}: "
                    f"成功 {success_count}, 跳过 {skipped_count}, 失败 {fail_count}, 未处理 {remaining_count}"
                )
            return

        if not is_auto:
            if success_count:
                invalidate_backup_dirs()
            if retry_key:
                if failed_items:
                    self._save_backup_retry_state(
                        retry_key,
                        {
                            "scope_type": "private" if is_private_scope else "group",
                            "group_id": group_id,
                            "private_user_id": private_user_id,
                            "target_path": target_path,
                            "items": failed_items,
                            "force_skip_existing": bool(force_skip_existing),
                            "used_global_config": bool(used_global_config),
                            "timestamp": time.time(),
                        },
                    )
                else:
                    self._delete_backup_retry_state(retry_key)
            retry_hint = "\n💡 发送 ol backup retry 可只重试失败项。" if failed_items else ""
            failed_list = self._format_failed_backup_items(failed_items)
            yield event.plain_result(
                f"✅ 备份任务结束!\n"
                f"📊 统计: 总计 {total}, 成功 {success_count}, 跳过 {skipped_count}, 失败 {fail_count}\n"
                f"📂 目标: {target_path}"
                f"{failed_list}"
                f"{retry_hint}"
            )
        else:
            if success_count:
                invalidate_backup_dirs()
            logger.info(f"✅ [自动备份] 任务结束。{scope_label}: 成功 {success_count}, 跳过 {skipped_count}, 失败 {fail_count}")

    @staticmethod
    def _parse_scope_target_token(token: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """
        解析备份/自动备份中的目标标识参数：
        - '@123456' -> ('group', '123456', None)
        - 'private:@987654' / 'user:@987654' / '@u987654' -> ('private', '987654', None)
        - 'private:all' / 'private:*' -> ('private', '*', None)
        返回 (scope_type, target_id, error_msg)
        """
        lower = token.lower()
        if lower.startswith(("private:", "user:")):
            val = token.split(":", 1)[1].strip().lstrip("@")
            if not val:
                return None, None, f"无效的私聊目标格式：{token}"
            if val.lower() in ("all", "*"):
                return "private", "*", None
            return "private", val, None
        if lower.startswith("@u") and len(token) > 2 and token[2:].isdigit():
            return "private", token[2:], None
        if token.startswith("@"):
            gid_part = token[1:].strip()
            if not gid_part:
                return None, None, f"无效的群号格式：{token}"
            return "group", gid_part, None
        return None, None, f"无法识别参数：{token}"

    async def backup_command(self, event: AstrMessageEvent, path_or_group: str = "", group_or_path: str = ""):
        """群聊文件、私聊文件或闪传手动备份到 Openlist"""
        user_id = str(event.get_sender_id())
        user_config = self.get_user_config(user_id)

        path_or_group = (path_or_group or "").strip()
        group_or_path = (group_or_path or "").strip()
        full_tokens = ("full", "fullbackup", "全量", "全量备份", "完整备份", "同步备份")
        if path_or_group.lower() in full_tokens:
            async for result in self.fullbackup_command(event, group_or_path):
                yield result
            return
        if group_or_path.lower() in full_tokens:
            async for result in self.fullbackup_command(event, path_or_group):
                yield result
            return

        if path_or_group.lower() in ("retry", "重试") or group_or_path.lower() in ("retry", "重试"):
            async for result in self._retry_last_backup(event, user_config):
                yield result
            return

        if not self._validate_config(user_config):
            yield event.plain_result(self._format_usage_tip(
                "请先配置 OpenList 连接信息",
                "ol config setup",
                [
                    "ol config setup",
                    "ol config set openlist_url http://127.0.0.1:5244",
                    "ol config test",
                ],
            ))
            return

        target_path_arg = None
        explicit_scope = None
        explicit_target_id = None

        for arg in [path_or_group, group_or_path]:
            if not arg:
                continue
            if arg.startswith("/"):
                target_path_arg = arg
            else:
                scope, tid, err = self._parse_scope_target_token(arg)
                if err:
                    yield event.plain_result(self._format_backup_usage_tip(err))
                    return
                if scope == "private" and tid == "*":
                    yield event.plain_result(self._format_backup_usage_tip("手动备份不支持通配符私聊目标"))
                    return
                explicit_scope = scope
                explicit_target_id = tid

        if explicit_scope == "group":
            if explicit_target_id.isdigit():
                target_group_id = int(explicit_target_id)
            else:
                yield event.plain_result(self._format_backup_usage_tip(f"无效的群号格式：@{explicit_target_id}"))
                return
            if await self._deny_if_no_target_group_permission(event, target_group_id, "手动备份"):
                yield event.plain_result(self._format_usage_tip(
                    "权限不足：无法备份目标群",
                    "ol backup [@群号] [/OpenList目标路径]",
                    [
                        "ol backup",
                        "ol backup @123456 /backup/group_123456",
                    ],
                    "只能备份当前群，或由目标群群主/管理员指定 @群号。",
                ))
                return
            target_path = self._render_backup_path(
                target_path_arg or user_config.get("backup_default_path", "/backup/group_{group_id}"),
                group_id=target_group_id,
                user_id=user_id,
            )
            async for result in self._backup_group_files(event, target_group_id, target_path, user_config):
                yield result
            return

        if explicit_scope == "private":
            if str(explicit_target_id) != user_id and not self._is_bot_global_admin(event):
                yield event.plain_result("❌ 权限不足：只能备份本人私聊文件，或由机器人全局管理员操作。")
                return
            target_path = self._render_backup_path(
                target_path_arg or user_config.get("private_backup_default_path", "/backup/private_{user_id}"),
                user_id=explicit_target_id,
            )
            async for result in self._backup_private_files(event, explicit_target_id, target_path, user_config):
                yield result
            return

        # 未显式指定目标：群聊默认备份当前群，私聊默认备份当前私聊会话文件与闪传
        event_group_id = self._get_event_group_id(event)
        if event_group_id not in (None, ""):
            target_group_id = maybe_int_id(event_group_id)
            target_path = self._render_backup_path(
                target_path_arg or user_config.get("backup_default_path", "/backup/group_{group_id}"),
                group_id=target_group_id,
                user_id=user_id,
            )
            async for result in self._backup_group_files(event, target_group_id, target_path, user_config):
                yield result
        else:
            target_path = self._render_backup_path(
                target_path_arg or user_config.get("private_backup_default_path", "/backup/private_{user_id}"),
                user_id=user_id,
            )
            async for result in self._backup_private_files(event, user_id, target_path, user_config):
                yield result

    async def fullbackup_command(self, event: AstrMessageEvent, arg1: str = "", arg2: str = ""):
        """手动执行一趟当前群聊（或指定群聊）的全量备份并跳过重复文件；若群已开启自动备份则直接保存到自动备份目录。"""
        sender_id = str(event.get_sender_id())
        global_cfg = self.get_global_config()
        user_config = self.get_user_config(sender_id)

        arg1 = (arg1 or "").strip()
        arg2 = (arg2 or "").strip()
        cancel_actions = ("cancel", "stop", "取消", "停止")
        retry_actions = ("retry", "重试")

        if arg1.lower() in retry_actions or arg2.lower() in retry_actions:
            async for result in self._retry_last_backup(event, user_config, force_skip_existing=True):
                yield result
            return

        if arg1.lower() in cancel_actions or arg2.lower() in cancel_actions:
            other_arg = arg2 if arg1.lower() in cancel_actions else arg1
            target_gid = None
            if other_arg:
                if other_arg.startswith("/"):
                    yield event.plain_result(self._format_fullbackup_usage_tip("取消全量备份不需要提供路径"))
                    return
                scope, tid, err = self._parse_scope_target_token(other_arg)
                if err:
                    yield event.plain_result(self._format_fullbackup_usage_tip(err))
                    return
                if scope != "group" or not tid or not tid.isdigit():
                    yield event.plain_result(self._format_fullbackup_usage_tip("取消全量备份仅支持 @群号"))
                    return
                target_gid = tid
            else:
                event_group_id = self._get_event_group_id(event)
                if event_group_id in (None, ""):
                    yield event.plain_result(
                        self._format_fullbackup_usage_tip("私聊中取消群全量备份请指定 @群号")
                    )
                    return
                target_gid = str(event_group_id)

            if await self._deny_if_no_target_group_permission(event, target_gid, "取消全量备份"):
                yield event.plain_result("❌ 权限不足：无法取消目标群的全量备份任务。")
                return

            cancel_key = str(target_gid)
            cancel_event = self._autobackup_full_cancel_events.get(cancel_key)
            meta = self._autobackup_full_meta.get(cancel_key, {})
            task_title = meta.get("title", "首次全量备份")
            if not cancel_event:
                yield event.plain_result(f"💡 群 {target_gid} 当前没有正在执行的全量备份任务。")
                return

            is_manual_task = meta.get("task_type") == "manual_full"
            if not is_manual_task and not self._is_event_admin(event):
                yield event.plain_result("❌ 权限不足：首次全量备份仅限群主或管理员取消。")
                return
            if is_manual_task and str(meta.get("starter_id", "")) != sender_id and not self._is_event_admin(event):
                yield event.plain_result("❌ 权限不足：只能由发起人、群主或管理员取消当前全量备份任务。")
                return

            if cancel_event.is_set():
                yield event.plain_result(f"💡 群 {target_gid} 的{task_title}正在取消中，请稍候。")
                return
            cancel_event.set()
            target_line = f"\n📂 目标: {meta.get('target_path')}" if meta.get("target_path") else ""
            yield event.plain_result(
                f"🛑 已请求取消群 {target_gid} 的{task_title}。"
                f"{target_line}\n"
                "正在停止未完成的上传任务，请稍候。"
            )
            return

        target_path_arg = None
        explicit_group_id = None
        for arg in (arg1, arg2):
            if not arg:
                continue
            if arg.startswith("/"):
                target_path_arg = arg
            else:
                scope, tid, err = self._parse_scope_target_token(arg)
                if err:
                    yield event.plain_result(self._format_fullbackup_usage_tip(err))
                    return
                if scope != "group":
                    yield event.plain_result(
                        self._format_fullbackup_usage_tip("全量备份指令仅用于群聊全量备份；私聊备份请使用 ol backup")
                    )
                    return
                if not tid or not tid.isdigit():
                    yield event.plain_result(self._format_fullbackup_usage_tip(f"无效的群号格式：@{tid}"))
                    return
                explicit_group_id = int(tid)

        if explicit_group_id is not None:
            target_group_id = explicit_group_id
            if await self._deny_if_no_target_group_permission(event, target_group_id, "手动全量备份"):
                yield event.plain_result(self._format_usage_tip(
                    "权限不足：无法备份目标群",
                    "ol fullbackup [@群号] [/OpenList目标路径]",
                    [
                        "ol fullbackup",
                        "ol fullbackup @123456",
                    ],
                    "只能备份当前群，或由目标群群主/管理员指定 @群号。",
                ))
                return
        else:
            event_group_id = self._get_event_group_id(event)
            if event_group_id in (None, ""):
                yield event.plain_result(
                    self._format_fullbackup_usage_tip("请在群聊中发送该指令，或通过 @群号 指定目标群聊")
                )
                return
            target_group_id = maybe_int_id(event_group_id)

        gid_str = str(target_group_id)
        autobackup_target = self._get_autobackup_target_path(global_cfg, gid_str)
        used_global_config = False

        if autobackup_target and target_path_arg is None:
            target_path = autobackup_target
            using_autobackup_dir = True
            if self._validate_config(global_cfg):
                base_config = global_cfg
                used_global_config = True
            else:
                base_config = user_config
        else:
            base_config = user_config
            target_path = self._render_backup_path(
                target_path_arg or base_config.get("backup_default_path", "/backup/group_{group_id}"),
                group_id=target_group_id,
                user_id=sender_id,
            )
            using_autobackup_dir = bool(autobackup_target and target_path == autobackup_target)

        if not self._validate_config(base_config):
            yield event.plain_result(self._format_usage_tip(
                "请先配置 OpenList 连接信息",
                "ol config setup",
                [
                    "ol config setup",
                    "ol config set openlist_url http://127.0.0.1:5244",
                    "ol config test",
                ],
            ))
            return

        effective_config = dict(base_config)
        effective_config["backup_skip_existing"] = True

        cancel_key = gid_str
        running_cancel_event = self._autobackup_full_cancel_events.get(cancel_key)
        if running_cancel_event:
            running_meta = self._autobackup_full_meta.get(cancel_key, {})
            running_title = running_meta.get("title", "首次全量备份")
            if running_cancel_event.is_set():
                yield event.plain_result(f"💡 群 {target_group_id} 的{running_title}正在取消中，请稍候再试。")
            else:
                is_current_group = str(self._get_event_group_id(event) or "") == gid_str
                cancel_cmd = "ol fullbackup cancel" if running_meta.get("task_type") == "manual_full" else "ol autobackup cancel"
                cancel_suffix = "" if is_current_group else f" @{target_group_id}"
                target_line = f"\n📂 目标: {running_meta.get('target_path')}" if running_meta.get("target_path") else ""
                yield event.plain_result(
                    f"💡 群 {target_group_id} 当前已有{running_title}正在执行。{target_line}\n"
                    f"如需停止，请发送 {cancel_cmd}{cancel_suffix}"
                )
            return

        self._cancel_patrol_for_key(cancel_key)
        cancel_event = asyncio.Event()
        self._autobackup_full_cancel_events[cancel_key] = cancel_event
        self._autobackup_full_meta[cancel_key] = {
            "target_path": target_path,
            "started_at": time.time(),
            "task_type": "manual_full",
            "title": "全量备份",
            "starter_id": sender_id,
        }
        try:
            async for result in self._do_backup_logic(
                self._resolve_onebot_target(event),
                event,
                target_group_id,
                target_path,
                effective_config,
                is_auto=False,
                retry_key=self._get_backup_retry_key(event),
                cancel_event=cancel_event,
                cancel_title="全量备份",
                force_skip_existing=True,
                autobackup_reused=using_autobackup_dir,
                used_global_config=used_global_config,
            ):
                yield result
        finally:
            if self._autobackup_full_cancel_events.get(cancel_key) is cancel_event:
                self._autobackup_full_cancel_events.pop(cancel_key, None)
                self._autobackup_full_meta.pop(cancel_key, None)

    async def autobackup_command(self, event: AstrMessageEvent, action: str = "show", target_or_group: str = "", path_or_group: str = ""):
        """配置群聊或私聊自动备份"""
        global_cfg = self.get_global_config()
        sender_id = str(event.get_sender_id())
        action = (action or "show").lower()
        cancel_actions = ("cancel", "stop", "取消", "停止")
        run_actions = ("run", "sync", "full", "now", "once", "立即", "全量", "全量备份", "同步")

        if action in run_actions:
            async for result in self.fullbackup_command(event, target_or_group, path_or_group):
                yield result
            return

        if action in ("show", "status", "list", "状态", "列表"):
            if not self._is_event_admin(event) and not bool(global_cfg.get("require_user_auth", False)):
                yield event.plain_result(self._format_autobackup_usage_tip("权限不足：只有群主或管理员可以查看/配置自动备份"))
                return

            effective_groups = global_cfg.get("autobackup_groups", [])
            effective_privates = global_cfg.get("autobackup_private_users", [])
            lines = ["🔄 自动备份配置", ""]
            if effective_groups:
                lines.append("已启用群组:")
                for item in effective_groups:
                    if not isinstance(item, str):
                        continue
                    if ":" in item:
                        gid, path = item.split(":", 1)
                        path = self._render_backup_path(path, group_id=gid)
                    else:
                        gid = item
                        path = self._render_backup_path(
                            global_cfg.get("autobackup_default_path", "/backup/group_{group_id}"),
                            group_id=gid,
                        )
                    lines.append(f"• 群 {gid} -> {path}")
            else:
                lines.append("当前没有启用自动备份的群组。")

            if effective_privates:
                lines.extend(["", "已启用私聊:"])
                for item in effective_privates:
                    if not isinstance(item, str):
                        continue
                    if ":" in item:
                        uid, path = item.split(":", 1)
                        label = "全部私聊" if uid in ("*", "all") else f"用户 {uid}"
                        path_str = path.strip() or global_cfg.get("private_autobackup_default_path", "/backup/private_{user_id}")
                        if uid not in ("*", "all"):
                            path_str = self._render_backup_path(path_str, user_id=uid)
                    else:
                        uid = item
                        label = "全部私聊" if uid in ("*", "all") else f"用户 {uid}"
                        path_str = global_cfg.get("private_autobackup_default_path", "/backup/private_{user_id}")
                        if uid not in ("*", "all"):
                            path_str = self._render_backup_path(path_str, user_id=uid)
                    lines.append(f"• {label} -> {path_str}")

            if self._autobackup_full_meta:
                lines.extend(["", "正在执行全量备份:"])
                for cancel_key, meta in self._autobackup_full_meta.items():
                    cancel_event = self._autobackup_full_cancel_events.get(cancel_key)
                    status = "取消中" if cancel_event and cancel_event.is_set() else "运行中"
                    target_path = meta.get("target_path", "")
                    task_label = f"{meta.get('title', '首次全量备份')}, {status}" if meta.get("task_type") == "manual_full" else status
                    scope_desc = f"私聊 {cancel_key.split(':', 1)[1]}" if str(cancel_key).startswith("private:") else f"群 {cancel_key}"
                    lines.append(f"• {scope_desc} -> {target_path} ({task_label})")

            interval_min = self._get_size_limit_mb(global_cfg, "autobackup_sync_interval_minutes", 30)
            patrol_desc = f"每 {interval_min} 分钟自动补扫（含启动与重连自动补漏）" if interval_min > 0 else "仅启动与重连自动补漏（定时巡检已关闭）"
            pending_count = len(self._load_pending_autobackup_items())
            lines.extend(["", f"🛡️ 断线补漏巡检: {patrol_desc}"])
            if pending_count:
                lines.append(f"⏳ 待补偿重试文件: {pending_count} 个")

            lines.extend([
                "",
                "用法：",
                "ol autobackup enable [@群号|private:@QQ号] [/OpenList路径]",
                "ol autobackup disable [@群号|private:@QQ号]",
                "ol autobackup cancel [@群号|private:@QQ号]",
                "",
                "示例：",
                "  ol autobackup enable",
                "  ol autobackup enable @123456 /backup/group_123456",
                "  ol autobackup enable private:@987654 /backup/private_987654",
                "  ol autobackup disable @123456",
            ])
            yield event.plain_result("\n".join(lines))
            return

        scope_type = None
        target_id = None
        target_path = None

        for arg in [target_or_group, path_or_group]:
            if not arg:
                continue
            if arg.startswith("/"):
                target_path = arg
            else:
                parsed_scope, parsed_id, err = self._parse_scope_target_token(arg)
                if err:
                    yield event.plain_result(self._format_autobackup_usage_tip(err))
                    return
                scope_type = parsed_scope
                target_id = parsed_id

        # 未指定目标时：群聊操作当前群，私聊操作当前私聊用户
        if not scope_type:
            event_group_id = self._get_event_group_id(event)
            if event_group_id not in (None, ""):
                scope_type = "group"
                target_id = str(event_group_id)
            else:
                scope_type = "private"
                target_id = sender_id

        # 权限检查
        if scope_type == "group":
            if not self._is_event_admin(event):
                yield event.plain_result(self._format_autobackup_usage_tip("权限不足：只有群主或管理员可以配置群自动备份"))
                return
            if await self._deny_if_no_target_group_permission(event, target_id, "自动备份配置"):
                yield event.plain_result(self._format_usage_tip(
                    "权限不足：无法配置目标群自动备份",
                    "ol autobackup <enable|disable|cancel> [@群号] [/OpenList目标路径]",
                    [
                        "ol autobackup enable",
                        "ol autobackup enable @123456 /backup/group_123456",
                    ],
                    "只能配置当前群，或由目标群群主/管理员指定 @群号。",
                ))
                return
        else:
            # 私聊自动备份权限：机器人全局管理员，或用户独立认证模式下配置本人私聊
            is_self_private_user_auth = (
                bool(global_cfg.get("require_user_auth", False))
                and target_id == sender_id
                and self._validate_config(self.get_user_config(sender_id))
            )
            if not self._is_bot_global_admin(event) and not is_self_private_user_auth:
                yield event.plain_result(
                    self._format_autobackup_usage_tip("权限不足：全局共享模式下只有机器人管理员可以配置私聊自动备份")
                )
                return

        cancel_key = str(target_id) if scope_type == "group" else f"private:{target_id}"
        target_label = f"群 {target_id}" if scope_type == "group" else (
            "全部私聊" if target_id == "*" else f"私聊用户 {target_id}"
        )

        if action in cancel_actions:
            if target_path:
                yield event.plain_result(self._format_autobackup_usage_tip("取消全量备份不需要提供路径"))
                return
            cancel_event = self._autobackup_full_cancel_events.get(cancel_key)
            meta = self._autobackup_full_meta.get(cancel_key, {})
            task_title = meta.get("title", "首次全量备份")
            if not cancel_event:
                yield event.plain_result(f"💡 {target_label} 当前没有正在执行的首次全量备份。")
                return
            if cancel_event.is_set():
                yield event.plain_result(f"💡 {target_label} 的{task_title}正在取消中，请稍候。")
                return
            cancel_event.set()
            target_line = f"\n📂 目标: {meta.get('target_path')}" if meta.get("target_path") else ""
            yield event.plain_result(
                f"🛑 已请求取消 {target_label} 的{task_title}。"
                f"{target_line}\n"
                f"正在停止未完成的上传任务，请稍候。"
            )
            return

        raw_local = self.global_config_manager.load_raw_file()
        list_field = "autobackup_groups" if scope_type == "group" else "autobackup_private_users"
        entries = raw_local.get(list_field, [])
        if not isinstance(entries, list):
            entries = []
        target_path_was_provided = target_path is not None

        if action == "enable":
            if scope_type == "group":
                requested_target_path = self._render_backup_path(
                    target_path or global_cfg.get("autobackup_default_path", "/backup/group_{group_id}"),
                    group_id=target_id,
                )
                current_target_path = self._get_autobackup_target_path(global_cfg, target_id)
            else:
                default_tpl = global_cfg.get("private_autobackup_default_path", "/backup/private_{user_id}")
                if target_id == "*":
                    requested_target_path = (target_path or default_tpl).strip()
                else:
                    requested_target_path = self._render_backup_path(
                        target_path or default_tpl,
                        user_id=target_id,
                    )
                current_target_path = None
                for entry in entries:
                    entry_id = self._autobackup_entry_group_id(entry)
                    if entry_id == target_id or (target_id == "*" and entry_id == "all"):
                        raw_p = (entry.split(":", 1)[1].strip() if ":" in entry else "") or default_tpl
                        current_target_path = (
                            raw_p if target_id == "*" else self._render_backup_path(raw_p, user_id=target_id)
                        )
                        break

            running_cancel_event = self._autobackup_full_cancel_events.get(cancel_key)
            if running_cancel_event:
                running_title = self._autobackup_full_meta.get(cancel_key, {}).get("title", "首次全量备份")
                if running_cancel_event.is_set():
                    yield event.plain_result(f"💡 {target_label} 的{running_title}正在取消中，请稍候再重新开启。")
                else:
                    cancel_arg = f"@{target_id}" if scope_type == "group" else f"private:@{target_id}"
                    yield event.plain_result(
                        f"💡 {target_label} 的{running_title}正在执行。\n"
                        f"如需停止，请发送 ol autobackup cancel {cancel_arg}"
                    )
                return

            if current_target_path:
                manual_hint = "\n如需手动执行一趟全量备份，请发送 ol fullbackup。" if scope_type == "group" else ""
                if current_target_path == requested_target_path:
                    yield event.plain_result(
                        f"💡 {target_label} 自动备份已开启。\n"
                        f"📂 目标: {current_target_path}\n"
                        f"不会重复执行首次全量备份。{manual_hint}"
                    )
                    return
                if not target_path_was_provided:
                    yield event.plain_result(
                        f"💡 {target_label} 自动备份已开启。\n"
                        f"📂 当前目标: {current_target_path}\n"
                        f"未提供新的 OpenList 路径，已保持现有配置，不会重复执行首次全量备份。{manual_hint}"
                    )
                    return

            allow_empty_global_wildcard = (
                scope_type == "private"
                and target_id == "*"
                and bool(global_cfg.get("require_user_auth", False))
            )
            if not allow_empty_global_wildcard:
                validation_cfg = (
                    global_cfg
                    if (scope_type == "group" or target_id == "*")
                    else self.get_user_config(target_id)
                )
                if not self._validate_config(validation_cfg):
                    yield event.plain_result(self._format_usage_tip(
                        "请先配置 OpenList 连接信息",
                        "ol config setup",
                        [
                            "ol config setup",
                            "ol config set openlist_url http://127.0.0.1:5244",
                            "ol config test",
                        ],
                    ))
                    return

            target_path = requested_target_path
            new_entry = f"{target_id}:{target_path}"
            new_entries = [
                item for item in entries
                if self._autobackup_entry_group_id(item) != target_id
                and not (target_id == "*" and self._autobackup_entry_group_id(item) == "all")
            ]
            new_entries.append(new_entry)
            self.global_config_manager.save_runtime_fields({list_field: new_entries})

            if target_id == "*":
                yield event.plain_result(
                    f"✅ 已开启全部私聊自动备份 -> 模板 {target_path}\n"
                    "后续收到的私聊文件与 QQ 闪传将自动备份。"
                )
                return

            if current_target_path:
                yield event.plain_result(
                    f"✅ {target_label} 自动备份目录已更新\n"
                    f"📂 原目标: {current_target_path}\n"
                    f"📂 新目标: {target_path}\n"
                    "📦 正在对新目标执行首次全量备份..."
                )
            else:
                yield event.plain_result(
                    f"✅ {target_label} 自动备份已开启 -> {target_path}\n"
                    "📦 正在执行首次全量备份..."
                )

            self._cancel_patrol_for_key(cancel_key)
            backup_config = self.get_global_config() if scope_type == "group" else self.get_user_config(target_id)
            cancel_event = asyncio.Event()
            self._autobackup_full_cancel_events[cancel_key] = cancel_event
            self._autobackup_full_meta[cancel_key] = {
                "target_path": target_path,
                "started_at": time.time(),
            }
            try:
                if scope_type == "group":
                    async for result in self._do_backup_logic(
                        self._resolve_onebot_target(event),
                        event,
                        maybe_int_id(target_id),
                        target_path,
                        backup_config,
                        is_auto=False,
                        retry_key=self._get_backup_retry_key(event),
                        cancel_event=cancel_event,
                        cancel_title="首次全量备份",
                        used_global_config=True,
                    ):
                        yield result
                else:
                    async for result in self._do_backup_logic(
                        self._resolve_onebot_target(event),
                        event,
                        None,
                        target_path,
                        backup_config,
                        private_user_id=target_id,
                        is_auto=False,
                        retry_key=self._get_backup_retry_key(event),
                        cancel_event=cancel_event,
                        cancel_title="首次全量备份",
                    ):
                        yield result
            finally:
                if self._autobackup_full_cancel_events.get(cancel_key) is cancel_event:
                    self._autobackup_full_cancel_events.pop(cancel_key, None)
                    self._autobackup_full_meta.pop(cancel_key, None)

        elif action == "disable":
            if target_path:
                yield event.plain_result(self._format_autobackup_usage_tip("禁用自动备份不需要提供路径"))
                return

            self._cancel_patrol_for_key(cancel_key)
            has_wildcard_private = (
                scope_type == "private"
                and target_id != "*"
                and any(self._autobackup_entry_group_id(item) in ("*", "all") for item in entries)
            )
            current_target_path = (
                self._get_autobackup_target_path(global_cfg, target_id)
                if scope_type == "group"
                else (None if has_wildcard_private else self._get_private_autobackup_target_path(global_cfg, target_id))
            )
            new_entries = [
                item for item in entries
                if self._autobackup_entry_group_id(item) != target_id
                and not (target_id == "*" and self._autobackup_entry_group_id(item) == "all")
            ]
            removed_local = len(new_entries) < len(entries)
            running_tip = ""
            running_cancel_event = self._autobackup_full_cancel_events.get(cancel_key)
            if running_cancel_event and not running_cancel_event.is_set():
                cancel_arg = f"@{target_id}" if scope_type == "group" else f"private:@{target_id}"
                running_tip = f"\n如需取消正在执行的首次全量备份，请发送 ol autobackup cancel {cancel_arg}"
            if removed_local:
                self.global_config_manager.save_runtime_fields({list_field: new_entries})
            if removed_local or current_target_path:
                wildcard_note = (
                    "\n⚠️ 注意：当前仍开启了「全部私聊」自动备份；如需彻底停用请发送 ol autobackup disable private:all"
                    if has_wildcard_private
                    else ""
                )
                yield event.plain_result(f"✅ {target_label} 自动备份已禁用。{wildcard_note}{running_tip}")
            elif has_wildcard_private:
                yield event.plain_result(
                    f"💡 {target_label} 未单独开启，但当前已开启「全部私聊」自动备份。\n"
                    f"如需关闭全部私聊自动备份，请发送 ol autobackup disable private:all{running_tip}"
                )
            else:
                yield event.plain_result(f"💡 {target_label} 当前未开启自动备份。{running_tip}")
        else:
            yield event.plain_result(self._format_autobackup_usage_tip(f"未知的自动备份操作：{action}"))
