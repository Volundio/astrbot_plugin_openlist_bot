import os
from typing import Dict, List, Optional, Tuple

from astrbot.api import logger

from ..lib.onebot_files import (
    call_onebot_action,
    extract_flash_descriptors_from_segments,
    extract_history_messages_list,
    get_bot_caller,
    is_http_url,
    is_self_event,
    maybe_int_id,
    normalize_message_segments,
    resolve_flash_transfer_files,
    sanitize_remote_filename,
    to_int_or_none,
)
from .base import PluginService


class BackupScanner(PluginService):
    """Scan group files, private chat files, and QQ Flash Transfers for backup."""

    PRIVATE_HISTORY_COUNT = 200
    GROUP_FLASH_HISTORY_COUNT = 100

    @staticmethod
    def _strip_transient_fields(item: Dict) -> Dict:
        cleaned = dict(item)
        cleaned.pop("refresh_url", None)
        cleaned.pop("file_component", None)
        return cleaned

    @staticmethod
    def _normalize_group_listing_payload(res) -> Optional[Tuple[List[Dict], List[Dict]]]:
        if isinstance(res, list):
            return [x for x in res if isinstance(x, dict)], []
        if not isinstance(res, dict):
            return None
        data = res
        if (
            "files" not in data
            and "folders" not in data
            and "file_list" not in data
            and "folder_list" not in data
            and isinstance(data.get("data"), dict)
        ):
            data = data["data"]
        files = data.get("files") if data.get("files") is not None else data.get("file_list")
        folders = data.get("folders") if data.get("folders") is not None else data.get("folder_list")
        files_list = [x for x in (files or []) if isinstance(x, dict)] if isinstance(files, list) else []
        folders_list = [x for x in (folders or []) if isinstance(x, dict)] if isinstance(folders, list) else []
        return files_list, folders_list

    async def get_group_file_system_count(self, bot, group_id) -> Optional[int]:
        if not get_bot_caller(bot):
            return None
        try:
            res = await call_onebot_action(bot, "get_group_file_system_info", group_id=maybe_int_id(group_id))
            if not isinstance(res, dict):
                return None
            count = to_int_or_none(res.get("file_count"))
            logger.info(f"🔍 [群备份] 群 {group_id} 文件系统信息: {res}")
            return count
        except Exception as e:
            logger.warning(f"获取群 {group_id} 文件系统信息失败: {e}")
            return None

    async def _fetch_group_folder_listing(
        self,
        bot,
        group_id,
        folder_id: str = "/",
        current_path: str = "",
        expected_count: Optional[int] = None,
    ) -> Tuple[List[Dict], List[Dict], Optional[str]]:
        """Fetch files & subfolders for one group directory with parameter compatibility fallbacks."""
        gid = maybe_int_id(group_id)
        if folder_id == "/":
            action = "get_group_root_files"
            if (expected_count or 0) > 0:
                attempts = [
                    {"group_id": gid, "file_count": self.GROUP_FILE_LIST_COUNT},
                    {"group_id": gid, "file_count": 1000},
                    {"group_id": gid},
                ]
            else:
                attempts = [
                    {"group_id": gid, "file_count": self.GROUP_FILE_LIST_COUNT},
                    {"group_id": gid},
                ]
        else:
            action = "get_group_files_by_folder"
            attempts = [
                {"group_id": gid, "folder_id": folder_id, "file_count": self.GROUP_FILE_LIST_COUNT},
                {"group_id": gid, "folder_id": folder_id, "file_count": 1000},
                {"group_id": gid, "folder_id": folder_id},
                {"group_id": gid, "folder": folder_id},
            ]

        last_error: Optional[str] = None
        best_result: Optional[Tuple[List[Dict], List[Dict]]] = None
        for idx, params in enumerate(attempts):
            try:
                res = await call_onebot_action(bot, action, **params)
            except Exception as e:
                last_error = str(e)
                logger.warning(
                    f"⚠️ [群备份] 调用 {action}({params}) 失败 (attempt={idx + 1}/{len(attempts)}): {e}"
                )
                continue

            parsed = self._normalize_group_listing_payload(res)
            if parsed is None:
                continue

            files, folders = parsed
            best_result = (files, folders)
            last_error = None
            logger.info(
                f"🔍 [群备份] 群 {group_id} 目录 {current_path or '/'} "
                f"返回文件 {len(files)} 个，子目录 {len(folders)} 个，params={params}"
            )
            if files or folders:
                return files, folders, None
            if folder_id != "/" and expected_count is not None and expected_count <= 0:
                return files, folders, None
            if "file_count" not in params and "folder" in params:
                return files, folders, None
            if folder_id == "/" and "file_count" not in params:
                return files, folders, None
            logger.debug(
                f"🔍 [群备份] 群 {group_id} 目录 {current_path or '/'} 使用 {params} 返回空列表，尝试兼容参数重试"
            )

        if best_result is not None:
            return best_result[0], best_result[1], None

        logger.error(f"递归获取群 {group_id} 目录 {current_path or '/'} 文件失败: {last_error}")
        return [], [], last_error

    def _is_history_command_message(self, msg: Dict, segs: List[Dict]) -> bool:
        """Return True if a history message is a plugin command like `ol <arg>` or `网盘 <arg>`."""
        text_parts = [
            str((seg.get("data") or {}).get("text") or "")
            for seg in (segs or [])
            if isinstance(seg, dict) and seg.get("type") == "text"
        ]
        candidate_text = "".join(text_parts).strip()
        if not candidate_text:
            raw_segs = normalize_message_segments(msg.get("raw_message"))
            candidate_text = "".join(
                str((seg.get("data") or {}).get("text") or "")
                for seg in raw_segs
                if isinstance(seg, dict) and seg.get("type") == "text"
            ).strip()
        if not candidate_text:
            return False

        stripped = self._strip_wake_prefix(candidate_text).strip()
        if stripped.startswith("/"):
            stripped = stripped.lstrip("/").strip()
        parts = stripped.split()
        return len(parts) >= 2 and parts[0].lower() in ("ol", "网盘")

    async def _collect_group_files_recursive(
        self,
        bot,
        group_id,
        folder_id: str = "/",
        current_path: str = "",
        cancel_event=None,
        expected_count: Optional[int] = None,
        visited_folders: Optional[set] = None,
        max_depth: int = 32,
    ) -> Tuple[List[Dict], Optional[str]]:
        """Recursively fetch group files and return (all_files, root_error)."""
        all_files: List[Dict] = []
        if not get_bot_caller(bot):
            return all_files, "当前平台适配器不支持 OneBot 群文件接口"
        if cancel_event and cancel_event.is_set():
            return all_files, None
        if max_depth <= 0:
            logger.warning(f"⚠️ [群备份] 群 {group_id} 目录嵌套超过最大深度限制，跳过: {current_path or '/'}")
            return all_files, None

        if visited_folders is None:
            visited_folders = set()
        norm_folder_key = str(folder_id or "/").strip() or "/"
        if norm_folder_key in visited_folders:
            logger.warning(f"⚠️ [群备份] 检测到重复或循环群目录 ID={folder_id}，跳过: {current_path or '/'}")
            return all_files, None
        visited_folders.add(norm_folder_key)

        files, folders, err = await self._fetch_group_folder_listing(
            bot,
            group_id,
            folder_id=folder_id,
            current_path=current_path,
            expected_count=expected_count,
        )
        if err and folder_id == "/":
            return all_files, err

        for file_item in files:
            if cancel_event and cancel_event.is_set():
                return all_files, None
            item_copy = dict(file_item)
            fname = (
                item_copy.get("file_name")
                or item_copy.get("name")
                or item_copy.get("fileName")
                or ""
            )
            file_id = (
                item_copy.get("file_id")
                or item_copy.get("id")
                or item_copy.get("fileId")
            )
            file_size = (
                item_copy.get("file_size")
                if item_copy.get("file_size") is not None
                else item_copy.get("size", item_copy.get("fileSize"))
            )
            busid = (
                item_copy.get("busid")
                if item_copy.get("busid") is not None
                else item_copy.get("bus_id", 0)
            )
            item_copy["file_name"] = fname
            if file_id is not None:
                item_copy["file_id"] = file_id
            if file_size is not None:
                item_copy["file_size"] = file_size
            item_copy["busid"] = busid
            item_copy["source_type"] = "group"
            item_copy["relative_path"] = f"{current_path}/{fname}".lstrip("/")
            all_files.append(item_copy)

        for folder in folders:
            if cancel_event and cancel_event.is_set():
                return all_files, None
            sub_folder_id = folder.get("folder_id") or folder.get("id") or folder.get("folderId")
            sub_folder_name = (
                folder.get("folder_name")
                or folder.get("name")
                or folder.get("folderName")
                or str(sub_folder_id or "folder")
            )
            sub_expected = to_int_or_none(folder.get("total_file_count", folder.get("file_count")))
            if sub_folder_id and str(sub_folder_id).strip() not in visited_folders:
                sub_files, _ = await self._collect_group_files_recursive(
                    bot,
                    group_id,
                    str(sub_folder_id),
                    f"{current_path}/{sub_folder_name}",
                    cancel_event=cancel_event,
                    expected_count=sub_expected,
                    visited_folders=visited_folders,
                    max_depth=max_depth - 1,
                )
                all_files.extend(sub_files)

        return all_files, None

    async def get_group_files_recursive(
        self,
        bot,
        group_id,
        folder_id: str = "/",
        current_path: str = "",
        cancel_event=None,
        expected_count: Optional[int] = None,
    ) -> List[Dict]:
        """Recursively fetch group files from root and nested folders."""
        files, _ = await self._collect_group_files_recursive(
            bot,
            group_id,
            folder_id=folder_id,
            current_path=current_path,
            cancel_event=cancel_event,
            expected_count=expected_count,
        )
        return files

    async def _scan_group_history_items(
        self,
        bot,
        group_id,
        include_file_segments: bool = False,
        cancel_event=None,
    ) -> Tuple[List[Dict], List[Dict]]:
        """Best-effort scan of recent group messages for QQ Flash Transfers (and file fallback if needed)."""
        if not get_bot_caller(bot):
            return [], []
        try:
            res = await call_onebot_action(
                bot,
                "get_group_msg_history",
                group_id=maybe_int_id(group_id),
                count=self.GROUP_FLASH_HISTORY_COUNT,
            )
        except Exception as e:
            logger.debug(f"扫描群 {group_id} 最近消息闪传跳过（协议端可能不支持 get_group_msg_history）: {e}")
            return [], []

        messages = extract_history_messages_list(res)
        seen_flash = set()
        seen_files = set()
        flash_items: List[Dict] = []
        history_file_items: List[Dict] = []
        for msg in messages:
            if cancel_event and cancel_event.is_set():
                break
            if is_self_event(None, msg):
                continue
            segs = normalize_message_segments(msg.get("message"))
            if include_file_segments:
                for seg in segs:
                    if seg.get("type") != "file":
                        continue
                    data = seg.get("data") or {}
                    raw_name, resolved_url = self._extract_safe_name_and_url(
                        [data.get("name"), data.get("filename"), data.get("file_name")],
                        raw_file_field=data.get("file"),
                        raw_url_field=data.get("url") or data.get("file_url"),
                    )
                    file_id = data.get("file_id") or data.get("id")
                    size = to_int_or_none(
                        data.get("file_size") if data.get("file_size") is not None else data.get("size")
                    )
                    busid = to_int_or_none(
                        data.get("busid") if data.get("busid") is not None else data.get("bus_id")
                    ) or 0
                    fname = sanitize_remote_filename(str(raw_name), fallback="") if raw_name else ""
                    if not fname and not file_id and not resolved_url:
                        continue
                    if not fname:
                        fname = f"group_file_{len(history_file_items) + 1}"
                    dedup_key = str(file_id).strip().strip("/") if file_id else f"{fname}:{size}:{resolved_url}"
                    if dedup_key in seen_files:
                        continue
                    seen_files.add(dedup_key)
                    history_file_items.append({
                        "source_type": "group",
                        "file_id": str(file_id) if file_id else None,
                        "file_name": fname,
                        "relative_path": fname,
                        "file_size": size,
                        "busid": busid,
                        "url": resolved_url if is_http_url(resolved_url) else "",
                    })

            is_cmd_msg = self._is_history_command_message(msg, segs)
            descriptors = extract_flash_descriptors_from_segments(segs, include_plain_text=not is_cmd_msg)
            for desc in descriptors:
                if cancel_event and cancel_event.is_set():
                    break
                key = desc.get("fileset_id") or desc.get("share_code") or desc.get("url")
                if not key or key in seen_flash:
                    continue
                seen_flash.add(key)
                _, resolved = await resolve_flash_transfer_files(bot, desc)
                for f_item in resolved:
                    flash_items.append(self._strip_transient_fields(f_item))
        return flash_items, history_file_items

    async def _scan_flash_from_group_history(self, bot, group_id, cancel_event=None) -> List[Dict]:
        """Best-effort scan of recent group messages for QQ Flash Transfers."""
        flash_items, _ = await self._scan_group_history_items(
            bot,
            group_id,
            include_file_segments=False,
            cancel_event=cancel_event,
        )
        return flash_items

    def _filter_items(self, items: List[Dict], user_config: Dict) -> tuple:
        allowed_exts = self._get_extension_filter(user_config, "backup_allowed_extensions")
        max_size_mb = self._get_size_limit_mb(user_config, "backup_max_size", 0)
        max_size = max_size_mb * 1024 * 1024 if max_size_mb > 0 else 0

        filtered_items = []
        ext_skipped = 0
        size_skipped = 0
        for item in items:
            name = (item.get("file_name") or item.get("name") or "").lower()
            size = to_int_or_none(item.get("file_size", item.get("size")))

            if allowed_exts:
                ext = os.path.splitext(name)[1]
                if ext not in allowed_exts:
                    ext_skipped += 1
                    continue

            if max_size > 0 and size is not None and size > max_size:
                size_skipped += 1
                continue

            filtered_items.append(item)

        return filtered_items, {
            "ext_skipped": ext_skipped,
            "size_skipped": size_skipped,
            "backup_allowed_extensions": allowed_exts,
            "backup_max_size_mb": max_size_mb,
        }

    async def scan(self, bot, group_id, target_path: str, user_config: Dict, cancel_event=None) -> Dict:
        reported_count = await self.get_group_file_system_count(bot, group_id)
        all_items, root_error = await self._collect_group_files_recursive(
            bot,
            group_id,
            cancel_event=cancel_event,
            expected_count=reported_count,
        )
        flash_items, history_file_items = await self._scan_group_history_items(
            bot,
            group_id,
            include_file_segments=(not all_items),
            cancel_event=cancel_event,
        )
        if not all_items and history_file_items:
            logger.info(
                f"📄 [群备份] 群文件接口未返回条目，从群 {group_id} 近期聊天记录补充发现 {len(history_file_items)} 个文件"
            )
            all_items.extend(history_file_items)
        if flash_items:
            logger.info(f"⚡ [群备份] 从群 {group_id} 近期消息额外发现 {len(flash_items)} 个 QQ 闪传文件")
            all_items.extend(flash_items)

        if cancel_event and cancel_event.is_set():
            return {
                "cancelled": True,
                "found": bool(all_items),
                "items": [],
                "error": root_error,
                "stats": {"raw_count": len(all_items), "target_path": target_path, "reported_count": reported_count},
            }
        if not all_items:
            return {
                "cancelled": False,
                "found": False,
                "items": [],
                "error": root_error,
                "stats": {"raw_count": 0, "target_path": target_path, "reported_count": reported_count},
            }

        filtered_items, filter_stats = self._filter_items(all_items, user_config)
        scan_stats = {
            "raw_count": len(all_items),
            "filtered_count": len(filtered_items),
            "ext_skipped": filter_stats["ext_skipped"],
            "size_skipped": filter_stats["size_skipped"],
            "target_path": target_path,
            "reported_count": reported_count,
            "flash_count": len(flash_items),
        }
        logger.info(
            f"🔍 [群备份] 扫描统计: group={group_id}, raw={len(all_items)} (flash={len(flash_items)}), "
            f"reported={reported_count}, "
            f"ext_skipped={filter_stats['ext_skipped']}, size_skipped={filter_stats['size_skipped']}, "
            f"filtered={len(filtered_items)}, "
            f"backup_allowed_extensions={filter_stats['backup_allowed_extensions'] or '不限制'}, "
            f"backup_max_size={filter_stats['backup_max_size_mb']}MB"
        )

        original_count = len(filtered_items)
        filtered_items = self.target.deduplicate_backup_items(filtered_items, target_path)
        scan_stats["deduped_count"] = len(filtered_items)
        scan_stats["duplicate_skipped"] = original_count - len(filtered_items)
        if original_count != len(filtered_items):
            logger.info(f"⏭️ [群备份] 已去重 {original_count - len(filtered_items)} 个重复文件记录。")

        return {
            "cancelled": False,
            "found": True,
            "items": filtered_items,
            "stats": scan_stats,
        }

    async def scan_private(
        self,
        bot,
        user_id: str,
        target_path: str,
        user_config: Dict,
        cached_records: Optional[List[Dict]] = None,
        cancel_event=None,
    ) -> Dict:
        """Scan private chat history and runtime offline_file/flash cache for a user."""
        user_id_str = str(user_id)
        all_items: List[Dict] = []
        seen_file_keys = set()
        seen_flash_keys = set()
        flash_descriptors: List[Dict] = []

        def add_private_file(data: Dict):
            raw_name, resolved_url = self._extract_safe_name_and_url(
                [data.get("name"), data.get("filename"), data.get("file_name")],
                raw_file_field=data.get("file"),
                raw_url_field=data.get("url") or data.get("file_url"),
            )
            file_id = data.get("file_id") or data.get("id") or ""
            size = to_int_or_none(
                data.get("file_size") if data.get("file_size") is not None else data.get("size")
            )
            file_name = sanitize_remote_filename(str(raw_name), fallback="") if raw_name else ""
            if not file_name and not file_id and not resolved_url:
                return
            if not file_name:
                file_name = f"private_file_{len(all_items) + 1}"
            dedup_token = str(file_id).strip().strip("/") if file_id else f"{file_name}:{size}:{resolved_url}"
            if dedup_token in seen_file_keys:
                return
            seen_file_keys.add(dedup_token)
            all_items.append({
                "source_type": "private",
                "user_id": user_id_str,
                "file_id": str(file_id) if file_id else None,
                "file_hash": data.get("file_hash") or data.get("hash"),
                "file_name": file_name,
                "relative_path": file_name,
                "file_size": size,
                "url": resolved_url if is_http_url(resolved_url) else "",
            })

        # 1. 拉取 OneBot 私聊消息历史（NapCat / Lagrange get_friend_msg_history）
        if get_bot_caller(bot):
            try:
                res = await call_onebot_action(
                    bot,
                    "get_friend_msg_history",
                    user_id=maybe_int_id(user_id_str),
                    count=self.PRIVATE_HISTORY_COUNT,
                )
                for msg in extract_history_messages_list(res):
                    if cancel_event and cancel_event.is_set():
                        break
                    if is_self_event(None, msg):
                        continue
                    segs = normalize_message_segments(msg.get("message"))
                    is_cmd_msg = self._is_history_command_message(msg, segs)
                    for seg in segs:
                        if seg.get("type") == "file":
                            add_private_file(seg.get("data") or {})
                    for desc in extract_flash_descriptors_from_segments(segs, include_plain_text=not is_cmd_msg):
                        key = desc.get("fileset_id") or desc.get("share_code") or desc.get("url")
                        if key and key not in seen_flash_keys:
                            seen_flash_keys.add(key)
                            flash_descriptors.append(desc)
            except Exception as e:
                logger.debug(f"拉取用户 {user_id_str} 私聊历史记录失败（将使用缓存记录）: {e}")

        # 2. 合并运行时捕获的 offline_file / 私聊文件与闪传缓存
        for record in cached_records or []:
            for seg in record.get("media_segments") or []:
                if seg.get("type") == "file":
                    add_private_file(seg.get("data") or {})
            for desc in record.get("flash_descriptors") or []:
                key = desc.get("fileset_id") or desc.get("share_code") or desc.get("url")
                if key and key not in seen_flash_keys:
                    seen_flash_keys.add(key)
                    flash_descriptors.append(desc)

        # 3. 展开所有 QQ 闪传文件集
        flash_count = 0
        for desc in flash_descriptors:
            if cancel_event and cancel_event.is_set():
                break
            _, resolved = await resolve_flash_transfer_files(bot, desc)
            for f_item in resolved:
                cleaned = self._strip_transient_fields(f_item)
                cleaned["user_id"] = user_id_str
                all_items.append(cleaned)
                flash_count += 1

        if cancel_event and cancel_event.is_set():
            return {
                "cancelled": True,
                "found": bool(all_items),
                "items": [],
                "stats": {"raw_count": len(all_items), "target_path": target_path, "reported_count": None},
            }
        if not all_items:
            return {
                "cancelled": False,
                "found": False,
                "items": [],
                "stats": {"raw_count": 0, "target_path": target_path, "reported_count": None},
            }

        filtered_items, filter_stats = self._filter_items(all_items, user_config)
        original_count = len(filtered_items)
        filtered_items = self.target.deduplicate_backup_items(filtered_items, target_path)
        scan_stats = {
            "raw_count": len(all_items),
            "filtered_count": original_count,
            "deduped_count": len(filtered_items),
            "ext_skipped": filter_stats["ext_skipped"],
            "size_skipped": filter_stats["size_skipped"],
            "duplicate_skipped": original_count - len(filtered_items),
            "target_path": target_path,
            "reported_count": None,
            "flash_count": flash_count,
        }
        return {
            "cancelled": False,
            "found": True,
            "items": filtered_items,
            "stats": scan_stats,
        }
