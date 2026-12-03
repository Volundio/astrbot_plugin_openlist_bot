import asyncio
from unittest.mock import AsyncMock

from aiohttp import web

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import File
from astrbot.api.star import Context
from astrbot_plugin_openlist_bot.main import OpenlistPlugin
import astrbot_plugin_openlist_bot.services.backup_uploader as backup_uploader_mod


class MockAstrBotConfig(dict):
    def __init__(self, initial=None):
        super().__init__(initial or {"global_settings": {}})
        self.saved_count = 0

    def save_config(self):
        self.saved_count += 1


class FakeBot:
    def __init__(self, handler):
        self.calls = []

        async def call_action(action, **params):
            self.calls.append((action, params))
            return await handler(action, params)

        self.api = type("FakeApi", (), {"call_action": staticmethod(call_action)})()


class FakeOpenlistClient:
    def __init__(self):
        self.dirs = {"/", "/backup"}
        self.files_by_dir = {
            "/": [{"name": "backup", "is_dir": True, "size": 0}],
            "/backup": [],
        }
        self.uploaded_streams = []
        self.uploaded_files = []
        self.mkdir_calls = []
        self.closed = False

    async def __aenter__(self):
        self.closed = False
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.closed = True
        return False

    async def get_file_info(self, path: str, log_error: bool = True):
        if path in self.dirs:
            return {"name": path.rsplit("/", 1)[-1] or "/", "is_dir": True, "size": 0}
        parent = path.rstrip("/").rsplit("/", 1)[0] or "/"
        fname = path.rstrip("/").rsplit("/", 1)[-1]
        for f in self.files_by_dir.get(parent, []):
            if f.get("name") == fname:
                return f
        return None

    async def list_files(self, path: str = "/", page: int = 1, per_page: int = 0, refresh: bool = False, log_error: bool = True):
        if path not in self.dirs:
            return None
        return {"content": list(self.files_by_dir.get(path, []))}

    async def mkdir(self, path: str, log_error: bool = True) -> bool:
        self.mkdir_calls.append(path)
        self.dirs.add(path)
        self.files_by_dir.setdefault(path, [])
        return True

    async def ensure_dir(self, path: str) -> bool:
        parts = [p for p in path.strip("/").split("/") if p]
        cur = ""
        for p in parts:
            cur = f"{cur}/{p}"
            if cur not in self.dirs:
                await self.mkdir(cur)
        return True

    async def upload_url_stream(self, source_url: str, target_path: str, filename: str, file_size=None) -> bool:
        self.uploaded_streams.append((source_url, target_path, filename, file_size))
        self.files_by_dir.setdefault(target_path, []).append(
            {"name": filename, "is_dir": False, "size": file_size if file_size is not None else 128}
        )
        return True

    async def upload_file(self, file_path: str, target_path: str, filename: str = None) -> bool:
        import os
        fname = filename or os.path.basename(file_path)
        size = os.path.getsize(file_path) if os.path.exists(file_path) else 64
        self.uploaded_files.append((file_path, target_path, fname, size))
        self.files_by_dir.setdefault(target_path, []).append(
            {"name": fname, "is_dir": False, "size": size}
        )
        return True


async def _collect_results(async_gen):
    out = []
    async for item in async_gen:
        out.append(item)
    return out


def test_backup1_permanent_error_short_circuit_and_pure_url_retry(monkeypatch):
    cfg = MockAstrBotConfig({
        "global_settings": {
            "default_openlist_url": "http://127.0.0.1:5244",
            "backup_retry_attempts": 3,
            "backup_retry_delay": 0,
        }
    })
    plugin = OpenlistPlugin(Context(), config=cfg)
    fake_client = FakeOpenlistClient()
    fake_client.download_url_to_file = AsyncMock(return_value=False)
    plugin._create_openlist_client = lambda _uc: fake_client
    plugin.global_config_manager.save_runtime_fields({
        "autobackup_groups": ["701:/backup/group_701"],
    })

    resolve_calls = {"count": 0}

    async def fake_resolve_group_source(bot_or_event, group_id, file_id, busid=0, initial_url=""):
        resolve_calls["count"] += 1
        return {
            "url": "",
            "local_path": "",
            "error": "OneBot get_group_file_url 调用失败: 群文件不存在 (code=-103)",
        }

    monkeypatch.setattr(backup_uploader_mod, "resolve_group_file_source", fake_resolve_group_source)

    async def bot_handler(action, params):
        if action == "get_group_root_files":
            return {"files": [{"file_id": "/gone_1", "file_name": "deleted.zip", "file_size": 1024}], "folders": []}
        return {}

    bot = FakeBot(bot_handler)

    async def run():
        # 1. 永久性错误 code=-103 在第 1 次尝试即短路：不重复重试、不进本地临时文件备用上传、不进待补偿队列
        notice_evt = AstrMessageEvent(
            sender_id="2001",
            self_id="99999",
            group_id=701,
            bot=bot,
            raw_message={
                "post_type": "notice",
                "notice_type": "group_upload",
                "group_id": 701,
                "user_id": 2001,
                "self_id": 99999,
                "file": {"id": "/gone_1", "name": "deleted.zip", "size": 1024, "busid": 102},
            },
        )
        await plugin.handle_group_file_upload(notice_evt)
        await asyncio.gather(*list(plugin._background_tasks))
        assert resolve_calls["count"] == 1
        assert fake_client.download_url_to_file.await_count == 0
        assert plugin.backup_service._load_pending_autobackup_items() == []

        manual_res = await _collect_results(plugin.backup_command(AstrMessageEvent(sender_id="2001", group_id=701, bot=bot)))
        assert "code=-103" in manual_res[-1]["text"] or "文件不存在" in manual_res[-1]["text"]

        # 2. 无 file_id 的纯 URL 备份项（如私聊 offline_file）在首次流式失败后能正常复用 URL 完成第 2 次重试
        stream_attempts = {"count": 0}
        orig_stream = fake_client.upload_url_stream

        async def flaky_stream(url, target_dir, filename, file_size=None):
            stream_attempts["count"] += 1
            if stream_attempts["count"] == 1:
                return False
            return await orig_stream(url, target_dir, filename, file_size)

        fake_client.upload_url_stream = flaky_stream
        ok, reason = await plugin.backup_service.uploader.upload_group_file_with_retry(
            bot,
            fake_client,
            None,
            {
                "source_type": "private",
                "user_id": "6001",
                "file_id": None,
                "file_name": "offline_doc.pdf",
                "file_size": 512,
                "url": "https://cdn.qq.com/offline_doc.pdf",
            },
            "/backup",
            retry_attempts=3,
            retry_delay=0,
        )
        assert ok is True
        assert reason == ""
        assert stream_attempts["count"] == 2

        # 3. bot=None（无 OneBot caller）但携带既有 URL 与 file_id 时，备用上传保留 last_url 而非置空
        fake_client.upload_url_stream = AsyncMock(return_value=False)

        async def fake_dl_to_file(url, file_path, filename, expected_size=None):
            assert url == "https://cdn.qq.com/cached_direct.bin"
            with open(file_path, "wb") as f:
                f.write(b"x" * 64)
            return True

        fake_client.download_url_to_file = fake_dl_to_file
        ok2, _ = await plugin.backup_service.uploader.upload_group_file_with_retry(
            None,
            fake_client,
            701,
            {
                "source_type": "group",
                "file_id": "/fid_with_url",
                "file_name": "cached_direct.bin",
                "file_size": 64,
                "url": "https://cdn.qq.com/cached_direct.bin",
            },
            "/backup",
            retry_attempts=2,
            retry_delay=0,
        )
        assert ok2 is True
        await plugin.terminate()

    asyncio.run(run())


def test_backup2_subfolder_fallback_without_file_count_and_cycle_guard():
    cfg = MockAstrBotConfig({"global_settings": {"default_openlist_url": "http://127.0.0.1:5244"}})
    plugin = OpenlistPlugin(Context(), config=cfg)
    fake_client = FakeOpenlistClient()
    plugin._create_openlist_client = lambda _uc: fake_client
    plugin.global_config_manager.save_runtime_fields({"autobackup_groups": ["702:/backup/group_702"]})

    empty_folder_calls = {"count": 0}

    async def bot_handler(action, params):
        if action == "get_group_root_files":
            return {
                "files": [],
                "folders": [
                    # 不含 total_file_count/file_count 字段
                    {"folder_id": "sub_nocount", "folder_name": "讲义目录"},
                    # 明确为空目录（expected_count == 0），应保持单次请求不额外重试
                    {"folder_id": "sub_empty", "folder_name": "空目录", "total_file_count": 0},
                ],
            }
        if action == "get_group_files_by_folder":
            fid = params.get("folder_id") or params.get("folder")
            if fid == "sub_empty":
                empty_folder_calls["count"] += 1
                return {"files": [], "folders": []}
            if fid == "sub_nocount":
                if params.get("file_count") == 10000:
                    return {"files": [], "folders": []}
                return {
                    "files": [{"file_id": "/lec_1", "file_name": "第一章.pdf", "file_size": 256}],
                    # 构造循环 folder_id 验证递归防环保护
                    "folders": [
                        {"folder_id": "sub_nocount", "folder_name": "自身环路"},
                        {"folder_id": "/", "folder_name": "根环路"},
                    ],
                }
        if action == "get_group_file_url":
            return {"url": f"https://group.cdn.qq.com/{params['file_id'].strip('/')}"}
        return {}

    bot = FakeBot(bot_handler)

    async def run():
        # 1. 手动备份：无 total_file_count 子目录正常触发兼容回退且防环不死循环，明确空目录仅请求 1 次
        evt = AstrMessageEvent(sender_id="1001", group_id=702, bot=bot)
        res = await _collect_results(plugin.backup_command(evt, "/manual_702"))
        assert "总计 1, 成功 1, 跳过 0, 失败 0" in res[-1]["text"]
        assert empty_folder_calls["count"] == 1
        assert ("/manual_702/讲义目录", "第一章.pdf") in [
            (t_dir, fname) for _, t_dir, fname, _ in fake_client.uploaded_streams
        ]

        # 2. 实时自动备份定位群子文件夹：同样支持兼容回退定位到 /backup/group_702/讲义目录
        up_evt = AstrMessageEvent(
            sender_id="2002",
            self_id="99999",
            group_id=702,
            bot=bot,
            raw_message={
                "post_type": "notice",
                "notice_type": "group_upload",
                "group_id": 702,
                "user_id": 2002,
                "self_id": 99999,
                "file": {"id": "/lec_1", "name": "第一章.pdf", "size": 256, "busid": 102},
            },
        )
        await plugin.handle_group_file_upload(up_evt)
        await asyncio.gather(*list(plugin._background_tasks))
        assert ("/backup/group_702/讲义目录", "第一章.pdf") in [
            (t_dir, fname) for _, t_dir, fname, _ in fake_client.uploaded_streams
        ]
        await plugin.terminate()

    asyncio.run(run())


def test_backup3_history_inline_file_url_and_command_flash_exclusion():
    cfg = MockAstrBotConfig({
        "global_settings": {
            "default_openlist_url": "http://127.0.0.1:5244",
            "backup_allowed_extensions": ".png,.txt",
        }
    })
    plugin = OpenlistPlugin(Context(wake_prefix=["/"]), config=cfg)
    fake_client = FakeOpenlistClient()
    plugin._create_openlist_client = lambda _uc: fake_client

    async def bot_handler(action, params):
        if action == "get_group_root_files":
            return {"files": [], "folders": []}
        if action == "get_group_msg_history":
            return {
                "messages": [
                    # 仅 data.file 为直链 URL（无 name/url 字段）
                    {
                        "user_id": 3001,
                        "self_id": 99999,
                        "message": [{"type": "file", "data": {"file": "https://cdn.qq.com/dl/%E6%B5%B7%E6%8A%A5.png", "file_size": 1024}}],
                    },
                    # 命令消息中的闪传链接应排除
                    {
                        "user_id": 3001,
                        "self_id": 99999,
                        "message": [
                            {"type": "at", "data": {"qq": "99999"}},
                            {"type": "text", "data": {"text": " /ol upload /movies https://qfile.qq.com/q/CmdExcluded"}},
                        ],
                    },
                    # 普通聊天含“网盘”字样的闪传分享消息不得误伤排除
                    {
                        "user_id": 3002,
                        "self_id": 99999,
                        "message": [{"type": "text", "data": {"text": "网盘快满了，发个闪传给大家备份 https://qfile.qq.com/q/ChatKept"}}],
                    },
                ]
            }
        if action == "get_friend_msg_history":
            return {
                "messages": [
                    {
                        "user_id": 4001,
                        "self_id": 99999,
                        "message": [{"type": "file", "data": {"file": "https://cdn.qq.com/priv/%E7%AC%94%E8%AE%B0.txt", "file_size": 64}}],
                    },
                    {
                        "user_id": 4001,
                        "self_id": 99999,
                        "message": [{"type": "text", "data": {"text": "网盘 上传 /other https://qfile.qq.com/q/PrivCmdExcluded"}}],
                    },
                ]
            }
        if action == "get_fileset_id":
            code = params.get("share_code") or params.get("code") or ""
            if "ChatKept" in str(code):
                return {"fileset_id": "fs_kept"}
            if "Excluded" in str(code):
                return {"fileset_id": "fs_excluded"}
        if action == "get_flash_file_list":
            if params.get("fileset_id") == "fs_kept":
                return [{"file_name": "正常聊天闪传.txt", "file_size": 128, "cli_file_index": 0}]
            return [{"file_name": "不应备份的命令闪传.txt", "file_size": 128, "cli_file_index": 0}]
        if action == "get_flash_file_url":
            return {"url": f"https://flash.cdn.qq.com/{params.get('fileset_id')}"}
        return {}

    bot = FakeBot(bot_handler)

    async def run():
        grp_evt = AstrMessageEvent(sender_id="3001", group_id=703, bot=bot)
        res_grp = await _collect_results(plugin.backup_command(grp_evt, "/backup_703"))
        assert "总计 2, 成功 2, 跳过 0, 失败 0" in res_grp[-1]["text"]
        grp_names = [fname for _, t_dir, fname, _ in fake_client.uploaded_streams if t_dir == "/backup_703"]
        assert "海报.png" in grp_names
        assert "正常聊天闪传.txt" in grp_names
        assert "不应备份的命令闪传.txt" not in grp_names

        priv_evt = AstrMessageEvent(sender_id="4001", bot=bot)
        res_priv = await _collect_results(plugin.backup_command(priv_evt, "/backup_priv_4001"))
        assert "总计 1, 成功 1, 跳过 0, 失败 0" in res_priv[-1]["text"]
        priv_names = [fname for _, t_dir, fname, _ in fake_client.uploaded_streams if t_dir == "/backup_priv_4001"]
        assert priv_names == ["笔记.txt"]
        await plugin.terminate()

    asyncio.run(run())


def test_backup4_anti_overwrite_skip_false_pending_queue_and_no_double_suffix():
    cfg = MockAstrBotConfig({
        "global_settings": {
            "default_openlist_url": "http://127.0.0.1:5244",
            "backup_skip_existing": False,
        }
    })
    plugin = OpenlistPlugin(Context(), config=cfg)
    fake_client = FakeOpenlistClient()
    fake_client.dirs.add("/backup/group_704")
    fake_client.files_by_dir["/backup/group_704"] = [
        {"name": "same.txt", "is_dir": False, "size": 100},
        {"name": "conflict.pdf", "is_dir": False, "size": 999},
    ]
    plugin._create_openlist_client = lambda _uc: fake_client

    async def bot_handler(action, params):
        if action == "get_group_root_files":
            return {
                "files": [
                    {"file_id": "/s1", "file_name": "same.txt", "file_size": 100},
                    {"file_id": "/c2", "file_name": "conflict.pdf", "file_size": 200},
                ],
                "folders": [],
            }
        if action == "get_group_file_url":
            return {"url": f"https://group.cdn.qq.com/{params['file_id'].strip('/')}"}
        return {}

    bot = FakeBot(bot_handler)

    async def run():
        # 1. backup_skip_existing=False 时：同大小 same.txt 不跳过正常重传；异长 conflict.pdf 自动改名绝不覆盖
        evt = AstrMessageEvent(sender_id="1001", group_id=704, bot=bot)
        res = await _collect_results(plugin.backup_command(evt, "/backup/group_704"))
        assert "总计 2, 成功 2, 跳过 0, 失败 0" in res[-1]["text"]
        uploaded = [(fname, fsize) for _, _, fname, fsize in fake_client.uploaded_streams]
        assert ("same.txt", 100) in uploaded
        assert ("conflict [c2].pdf", 200) in uploaded
        assert ("conflict.pdf", 200) not in uploaded

        # 2. 待补偿队列补传遇到网盘已有异长同名文件时，自动改名补传不覆盖原文件
        await plugin.backup_service._enqueue_pending_autobackup(
            "/backup/group_704",
            {
                "source_type": "group",
                "file_id": "/c3",
                "file_name": "conflict.pdf",
                "file_size": 300,
                "url": "",
            },
            group_id="704",
            reason="transient",
        )
        recovered, remaining = await plugin.backup_service._retry_pending_autobackup_queue(bot, plugin.get_global_config())
        assert recovered == 1
        assert remaining == 0
        assert any(fname == "conflict [c3].pdf" for _, _, fname, _ in fake_client.uploaded_streams)

        # 3. 二次冲突不产生 [c2] [c2] 双重后缀，且重试列表预设改名不碰撞
        existing_map = {
            "conflict.pdf": {"name": "conflict.pdf", "size": 999},
            "conflict [c2].pdf": {"name": "conflict [c2].pdf", "size": 200},
        }
        resolved = plugin.backup_service.target.resolve_target_name(
            existing_map,
            "conflict [c2].pdf",
            {"file_name": "conflict.pdf", "file_id": "/c2", "file_size": 400},
        )
        assert resolved == "conflict [c2-2].pdf"

        deduped_retry = plugin.backup_service.target.deduplicate_backup_items(
            [
                {"file_name": "doc.pdf", "file_size": 100, "file_id": "/dup", "_backup_target_name": "doc [dup].pdf"},
                {"file_name": "doc.pdf", "file_size": 200, "file_id": "/dup", "_backup_target_name": "doc [dup].pdf"},
            ],
            "/backup/group_704",
        )
        assert [d.get("_backup_target_name") for d in deduped_retry] == ["doc [dup].pdf", "doc [dup-2].pdf"]
        await plugin.terminate()

    asyncio.run(run())


def test_backup5_offline_pending_preserves_retry_cycles_and_cooldown_reconnect_catchup():
    cfg = MockAstrBotConfig({
        "global_settings": {
            "default_openlist_url": "http://127.0.0.1:5244",
            "autobackup_sync_interval_minutes": 0,
        }
    })
    plugin = OpenlistPlugin(Context(), config=cfg)
    fake_client = FakeOpenlistClient()
    plugin._create_openlist_client = lambda _uc: fake_client
    plugin.global_config_manager.save_runtime_fields({"autobackup_groups": ["705:/backup/group_705"]})

    ws_clients = {}

    async def bot_handler(action, params):
        if action == "get_group_root_files":
            return {"files": [{"file_id": "/reconn_1", "file_name": "重连补扫.txt", "file_size": 128}], "folders": []}
        if action == "get_group_file_url":
            return {"url": "https://group.cdn.qq.com/reconn_1"}
        return {}

    bot = FakeBot(bot_handler)
    bot._wsr_api = type("FakeWsrApi", (), {"_clients": ws_clients})()

    async def run():
        # 1. OneBot 离线时（无可用 WS 连接）重试无直链 URL 的待补偿项，不消耗 retry_cycles
        await plugin.backup_service._enqueue_pending_autobackup(
            "/backup/group_705",
            {"source_type": "group", "file_id": "/offline_fid", "file_name": "等待重连.pdf", "file_size": 512, "url": ""},
            group_id="705",
            reason="transient",
        )
        for _ in range(3):
            rec, rem = await plugin.backup_service._retry_pending_autobackup_queue(bot, plugin.get_global_config())
            assert rec == 0
            assert rem == 1
        pending = plugin.backup_service._load_pending_autobackup_items()
        assert len(pending) == 1
        assert pending[0]["retry_cycles"] == 0

        # 2. 冷却期内发生断线重连（且定时巡检关闭 = 0），信号不会丢失，冷却结束后自动执行补扫
        plugin._remember_onebot_client(bot, self_id="99999")
        plugin.backup_service._startup_catchup_done = True
        plugin.backup_service.PATROL_POLL_SECONDS = 0.05
        plugin.backup_service.PATROL_RECONNECT_COOLDOWN_SECONDS = 1
        import time as _time
        plugin.backup_service._last_patrol_time = _time.monotonic()
        plugin.backup_service.start_autobackup_patrol()

        # 先处于断线态（ws_clients 为空 -> False），让巡检观测到 False
        await asyncio.sleep(0.08)
        # 在 1s 冷却窗口内恢复连接（ws_clients 非空 -> True）
        ws_clients["99999"] = object()
        await asyncio.sleep(1.25)

        assert plugin.backup_service._load_pending_autobackup_items() == []
        uploaded_names = [fname for _, _, fname, _ in fake_client.uploaded_streams]
        assert "等待重连.pdf" in uploaded_names
        assert "重连补扫.txt" in uploaded_names
        await plugin.terminate()

    asyncio.run(run())


def test_backup6_enable_validation_worker_cancel_and_cancelled_retry_save():
    unconfigured_cfg = MockAstrBotConfig({"global_settings": {"default_openlist_url": "", "require_user_auth": False}})
    plugin_unconf = OpenlistPlugin(Context(), config=unconfigured_cfg)

    async def run_validation():
        admin_grp_evt = AstrMessageEvent(sender_id="1001", group_id=706, is_admin=True, role="admin")
        res = await _collect_results(plugin_unconf.autobackup_command(admin_grp_evt, "enable"))
        assert "请先配置 OpenList 连接信息" in res[0]["text"]
        assert plugin_unconf.get_global_config()["autobackup_groups"] == []

        # require_user_auth=True 时，管理员开启 private:all 允许全局 openlist_url 为空
        unconfigured_cfg["global_settings"]["require_user_auth"] = True
        admin_priv_evt = AstrMessageEvent(sender_id="1001", is_admin=True)
        res_wild = await _collect_results(plugin_unconf.autobackup_command(admin_priv_evt, "enable", "private:all"))
        assert "已开启全部私聊自动备份" in res_wild[0]["text"]
        await plugin_unconf.terminate()

    asyncio.run(run_validation())

    # 验证外部取消回收内部 worker，以及中途取消保留/保存失败项
    cfg = MockAstrBotConfig({
        "global_settings": {
            "default_openlist_url": "http://127.0.0.1:5244",
            "backup_retry_attempts": 1,
            "backup_retry_delay": 0,
        }
    })
    plugin = OpenlistPlugin(Context(), config=cfg)
    block_evt = asyncio.Event()
    started_evt = asyncio.Event()
    worker_cancelled = {"clean": False}

    class CancelTrackClient(FakeOpenlistClient):
        async def upload_url_stream(self, source_url, target_path, filename, file_size=None):
            if filename == "fail_fast.bin":
                return False
            started_evt.set()
            try:
                await block_evt.wait()
            except asyncio.CancelledError:
                worker_cancelled["clean"] = not self.closed
                raise
            return True

    fake_client = CancelTrackClient()
    fake_client.download_url_to_file = AsyncMock(return_value=False)
    plugin._create_openlist_client = lambda _uc: fake_client

    async def bot_handler(action, params):
        if action == "get_group_root_files":
            return {
                "files": [
                    {"file_id": "/f_fail", "file_name": "fail_fast.bin", "file_size": 100},
                    {"file_id": "/f_slow1", "file_name": "slow1.bin", "file_size": 100},
                    {"file_id": "/f_slow2", "file_name": "slow2.bin", "file_size": 100},
                ],
                "folders": [],
            }
        if action == "get_group_file_url":
            return {"url": f"https://group.cdn.qq.com/{params['file_id'].strip('/')}"}
        return {}

    bot = FakeBot(bot_handler)

    async def run_cancel():
        evt = AstrMessageEvent(sender_id="1001", group_id=706, is_admin=True, role="admin", bot=bot)
        # 1. 手动 backup 外部 task.cancel() 时，子 worker 先于 client 关闭被干净取消回收
        manual_task = asyncio.create_task(_collect_results(plugin.backup_command(evt, "/manual_cancel")))
        await started_evt.wait()
        manual_task.cancel()
        await asyncio.gather(manual_task, return_exceptions=True)
        assert worker_cancelled["clean"] is True
        assert fake_client.closed is True

        # 2. fullbackup 中途产生失败项后执行 cancel，已失败项被保存至 retry_state
        started_evt.clear()
        full_task = asyncio.create_task(_collect_results(plugin.fullbackup_command(evt, "/full_cancel")))
        await started_evt.wait()
        await asyncio.sleep(0.05)
        await _collect_results(plugin.fullbackup_command(evt, "cancel"))
        out = await full_task
        assert "🛑 全量备份已取消" in out[-1]["text"]
        retry_key = plugin._get_backup_retry_key(evt)
        saved_state = plugin._load_backup_retry_state(retry_key)
        assert saved_state is not None
        assert any(it.get("file_name") == "fail_fast.bin" for it in saved_state["items"])

        # 3. 当取消时本轮 failed_items 为空，不得删除已有的重试状态文件
        no_fail_files = [
            {"file_id": "/f_slow1", "file_name": "slow1.bin", "file_size": 100},
            {"file_id": "/f_slow2", "file_name": "slow2.bin", "file_size": 100},
        ]

        async def slow_only_handler(action, params):
            if action == "get_group_root_files":
                return {"files": no_fail_files, "folders": []}
            return await bot_handler(action, params)

        evt.bot = FakeBot(slow_only_handler)
        started_evt.clear()
        full_task2 = asyncio.create_task(_collect_results(plugin.fullbackup_command(evt, "/full_cancel2")))
        await started_evt.wait()
        await _collect_results(plugin.fullbackup_command(evt, "cancel"))
        await full_task2
        assert plugin._load_backup_retry_state(retry_key) is not None
        await plugin.terminate()

    asyncio.run(run_cancel())


def test_backup7_zero_byte_dedup_component_retry_subfolder_enqueue_and_cache_invalidation(tmp_path):
    cfg = MockAstrBotConfig({
        "global_settings": {
            "default_openlist_url": "http://127.0.0.1:5244",
            "backup_retry_attempts": 2,
            "backup_retry_delay": 0,
        }
    })
    plugin = OpenlistPlugin(Context(), config=cfg)
    fake_client = FakeOpenlistClient()
    plugin._create_openlist_client = lambda _uc: fake_client
    plugin.global_config_manager.save_runtime_fields({"autobackup_groups": ["707:/backup/group_707"]})

    invalidated_paths = []
    orig_invalidate = plugin._invalidate_openlist_cache
    plugin._invalidate_openlist_cache = lambda uc, path=None, uid=None: (
        invalidated_paths.append(path),
        orig_invalidate(uc, path, uid),
    )

    async def bot_handler(action, params):
        if action == "get_group_root_files":
            return {"files": [], "folders": [{"folder_id": "sub_707", "folder_name": "项目资料", "total_file_count": 1}]}
        if action == "get_group_files_by_folder":
            return {"files": [{"file_id": "/err_sub_1", "file_name": "子目录文件.txt", "file_size": 10}], "folders": []}
        if action == "get_group_file_url":
            return {"url": f"https://group.cdn.qq.com/{params['file_id'].strip('/')}"}
        if action == "get_flash_file_list":
            return [{"file_name": "闪传图.png", "relative_path": "相册/闪传图.png", "file_size": 128, "cli_file_index": 0}]
        if action == "get_flash_file_url":
            return {"url": "https://flash.cdn.qq.com/pic.png"}
        return {}

    bot = FakeBot(bot_handler)

    async def run():
        # 1. 0 字节文件 message(无 file_id) + group_upload(带 file_id) 双事件精准去重，仅上传 1 次
        zero_msg = AstrMessageEvent(
            sender_id="2001",
            self_id="99999",
            group_id=707,
            bot=bot,
            raw_message={
                "post_type": "message",
                "group_id": 707,
                "user_id": 2001,
                "self_id": 99999,
                "message": [{"type": "file", "data": {"name": "empty.txt", "file": "https://cdn.qq.com/empty.txt", "file_size": 0}}],
            },
        )
        zero_notice = AstrMessageEvent(
            sender_id="2001",
            self_id="99999",
            group_id=707,
            bot=bot,
            raw_message={
                "post_type": "notice",
                "notice_type": "group_upload",
                "group_id": 707,
                "user_id": 2001,
                "self_id": 99999,
                "file": {"id": "/fid_zero", "name": "empty.txt", "size": 0, "busid": 102},
            },
        )
        await plugin.handle_group_file_upload(zero_msg)
        await plugin.handle_group_file_upload(zero_notice)
        await asyncio.gather(*list(plugin._background_tasks))
        zero_uploads = [u for u in fake_client.uploaded_streams if u[2] == "empty.txt"]
        assert len(zero_uploads) == 1
        assert zero_uploads[0][3] == 0

        # 2. File 组件本地上传支持按 backup_retry_attempts 重试恢复
        local_f = tmp_path / "comp_retry.txt"
        local_f.write_bytes(b"retry ok")
        comp_attempts = {"count": 0}
        orig_up_file = fake_client.upload_file

        async def flaky_up_file(fpath, tdir, fname=None):
            comp_attempts["count"] += 1
            if comp_attempts["count"] == 1:
                return False
            return await orig_up_file(fpath, tdir, fname)

        fake_client.upload_file = flaky_up_file
        comp_evt = AstrMessageEvent(
            sender_id="2002",
            self_id="99999",
            group_id=707,
            bot=bot,
            messages=[File(name="comp_retry.txt", file=str(local_f))],
            raw_message={"post_type": "message", "group_id": 707, "user_id": 2002, "self_id": 99999, "message": []},
        )
        await plugin.handle_group_file_upload(comp_evt)
        await asyncio.gather(*list(plugin._background_tasks))
        assert comp_attempts["count"] == 2
        assert any(fname == "comp_retry.txt" for _, _, fname, _ in fake_client.uploaded_files)

        # 3. 闪传自动备份写入子目录后，同时失效根目录与子目录缓存
        invalidated_paths.clear()
        flash_evt = AstrMessageEvent(
            sender_id="2003",
            self_id="99999",
            group_id=707,
            bot=bot,
            raw_message={
                "post_type": "message",
                "group_id": 707,
                "user_id": 2003,
                "self_id": 99999,
                "message": [{"type": "flashtransfer", "data": {"fileSetId": "fs_707"}}],
            },
        )
        await plugin.handle_group_file_upload(flash_evt)
        await asyncio.gather(*list(plugin._background_tasks))
        assert "/backup/group_707" in invalidated_paths
        assert "/backup/group_707/相册" in invalidated_paths

        # 4. 单文件自动备份定位到群子目录后若创建客户端抛异常，待补偿队列保留子目录路径而非退回根路径
        def broken_client(_uc):
            raise RuntimeError("client init failed")

        plugin._create_openlist_client = broken_client
        err_sub_evt = AstrMessageEvent(
            sender_id="2004",
            self_id="99999",
            group_id=707,
            bot=bot,
            raw_message={
                "post_type": "notice",
                "notice_type": "group_upload",
                "group_id": 707,
                "user_id": 2004,
                "self_id": 99999,
                "file": {"id": "/err_sub_1", "name": "子目录文件.txt", "size": 10, "busid": 102},
            },
        )
        await plugin.handle_group_file_upload(err_sub_evt)
        await asyncio.gather(*list(plugin._background_tasks))
        pending = plugin.backup_service._load_pending_autobackup_items()
        assert len(pending) == 1
        assert pending[0]["target_dir"] == "/backup/group_707/项目资料"
        await plugin.terminate()

    asyncio.run(run())


def test_backup8_restore_null_content_list_failure_and_folder_creation_compat():
    async def run():
        async def handle_dl(_req):
            return web.Response(body=b"hello restore")

        app = web.Application()
        app.router.add_get("/dl/file.txt", handle_dl)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        dl_url = f"http://127.0.0.1:{port}/dl/file.txt"

        create_folder_calls = []
        uploaded_group_files = []

        async def bot_handler(action, params):
            if action == "get_group_root_files":
                # 模拟协议端目录列表缓存暂未刷新，仍返回空 folder_list
                return {"folder_list": []}
            if action == "create_group_file_folder":
                create_folder_calls.append(params.get("name"))
                return {"folder_id": "/direct_created_fid"}
            if action == "upload_group_file":
                uploaded_group_files.append((params.get("name"), params.get("folder_id")))
                return {}
            return {}

        bot = FakeBot(bot_handler)
        cfg = MockAstrBotConfig({"global_settings": {"default_openlist_url": "http://127.0.0.1:5244"}})
        plugin = OpenlistPlugin(Context(), config=cfg)

        class RestoreEdgeClient(FakeOpenlistClient):
            async def get_file_info(self, path, log_error=True):
                if path in ("/empty_null", "/broken_root", "/mixed"):
                    return {"name": path.strip("/"), "is_dir": True}
                return None

            async def list_files(self, path="/", page=1, per_page=0, refresh=False, log_error=True):
                if path == "/empty_null":
                    return {"content": None, "total": 0}
                if path == "/broken_root":
                    return None
                if path == "/mixed":
                    return {
                        "content": [
                            {"name": "空子目录", "is_dir": True, "size": 0},
                            {"name": "损坏子目录", "is_dir": True, "size": 0},
                            {"name": "讲义", "is_dir": True, "size": 0},
                        ]
                    }
                if path == "/mixed/空子目录":
                    return {"content": None, "total": 0}
                if path == "/mixed/损坏子目录":
                    return None
                if path == "/mixed/讲义":
                    return {
                        "content": [
                            {"name": "a.txt", "is_dir": False, "size": "13"},
                            {"name": "b.txt", "is_dir": False, "size": 13},
                        ]
                    }
                return {"content": []}

            async def get_direct_download_link(self, path):
                return {"url": dl_url, "header": {}}

        plugin._create_openlist_client = lambda _uc: RestoreEdgeClient()
        try:
            evt = AstrMessageEvent(sender_id="1001", group_id=708, bot=bot)

            # 1. OpenList 返回 content: null 的空目录不抛 TypeError
            res_empty = await _collect_results(plugin.restore_command(evt, "/empty_null"))
            assert "路径下没有可恢复的文件" in res_empty[-1]["text"]

            # 2. 根目录 list_files 返回 None 时明确提示获取目录列表失败，不谎报无文件
            res_broken = await _collect_results(plugin.restore_command(evt, "/broken_root"))
            assert "❌ 获取目录列表失败: /broken_root" in res_broken[-1]["text"]

            # 3. 混合目录：空子目录不崩；失败子目录不污染文件 fail_count 而附带提示；create_group_file_folder 直接返回 folder_id 只建夹 1 次
            res_mixed = await _collect_results(plugin.restore_command(evt, "/mixed"))
            summary = res_mixed[-1]["text"]
            assert "总计 2, 成功 2, 失败 0" in summary
            assert "另有 1 个子目录列表读取失败" in summary
            assert create_folder_calls == ["讲义"]
            assert uploaded_group_files == [
                ("a.txt", "/direct_created_fid"),
                ("b.txt", "/direct_created_fid"),
            ]
            await plugin.terminate()
        finally:
            await runner.cleanup()

    asyncio.run(run())
