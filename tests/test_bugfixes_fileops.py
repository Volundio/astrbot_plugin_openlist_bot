import asyncio
import json
import os
import types
from pathlib import Path
from urllib.parse import quote

from aiohttp import web

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import File
from astrbot.api.star import Context
from astrbot_plugin_openlist_bot.main import OpenlistPlugin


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
        self.dirs = {"/", "/archive", "/movies", "/movies/2025"}
        self.files_by_dir = {
            "/": [
                {"name": "archive", "is_dir": True, "size": 0},
                {"name": "movies", "is_dir": True, "size": 0},
            ],
            "/archive": [],
            "/movies": [{"name": "2025", "is_dir": True, "size": 0}],
            "/movies/2025": [{"name": "demo.mp4", "is_dir": False, "size": 1024}],
        }
        self.uploaded_streams = []
        self.uploaded_files = []
        self.get_info_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get_file_info(self, path: str, log_error: bool = True):
        self.get_info_calls.append(path)
        if path in self.dirs:
            return {"name": os.path.basename(path) or "/", "is_dir": True, "size": 0}
        parent = os.path.dirname(path.rstrip("/")) or "/"
        fname = os.path.basename(path)
        for f in self.files_by_dir.get(parent, []):
            if f.get("name") == fname:
                return f
        return None

    async def get_download_url(self, path: str, prefer_public: bool = True, file_info=None):
        info = file_info if file_info is not None else await self.get_file_info(path)
        if info and not info.get("is_dir", True):
            if info.get("raw_url"):
                return info["raw_url"]
            sign = info.get("sign")
            return f"http://127.0.0.1:5244/d{path}?sign={sign}" if sign else f"http://127.0.0.1:5244/d{path}"
        return None

    async def list_files(self, path: str = "/", page: int = 1, per_page: int = 0, refresh: bool = False, log_error: bool = True):
        if path not in self.dirs:
            return None
        return {"content": list(self.files_by_dir.get(path, []))}

    async def mkdir(self, path: str, log_error: bool = True) -> bool:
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

    async def remove(self, dir_path: str, names):
        for name in names:
            full = f"{dir_path.rstrip('/')}/{name}" if dir_path != "/" else f"/{name}"
            for d in list(self.dirs):
                if d == full or d.startswith(full + "/"):
                    self.dirs.discard(d)
                    self.files_by_dir.pop(d, None)
            if dir_path in self.files_by_dir:
                self.files_by_dir[dir_path] = [
                    f for f in self.files_by_dir[dir_path] if f.get("name") != name
                ]
        return True

    async def upload_url_stream(self, source_url: str, target_path: str, filename: str, file_size=None) -> bool:
        self.uploaded_streams.append((source_url, target_path, filename, file_size))
        self.files_by_dir.setdefault(target_path, []).append(
            {"name": filename, "is_dir": False, "size": file_size or 128}
        )
        return True

    async def upload_file(self, file_path: str, target_path: str, filename: str = None) -> bool:
        fname = filename or os.path.basename(file_path)
        size = os.path.getsize(file_path) if os.path.exists(file_path) else 64
        self.uploaded_files.append((file_path, target_path, fname, size))
        self.files_by_dir.setdefault(target_path, []).append(
            {"name": fname, "is_dir": False, "size": size}
        )
        return True


async def _collect(async_gen):
    out = []
    async for item in async_gen:
        out.append(item)
    return out


def test_fileops1_remove_cache_invalidation_nav_cleanup_and_upload_subdir_cache():
    url = "http://127.0.0.1:5244"
    cfg = MockAstrBotConfig({"global_settings": {"default_openlist_url": url, "enable_cache": True}})
    plugin = OpenlistPlugin(Context(), config=cfg)
    fake_client = FakeOpenlistClient()
    plugin._create_openlist_client = lambda _uc: fake_client

    async def run():
        evt = AstrMessageEvent(sender_id="1001", group_id=101)
        nav_key = plugin._get_navigation_state_key(evt)
        user_cfg = plugin.get_user_config("1001")
        scope = plugin.cache_manager.build_auth_scope(user_cfg, fallback_user_id="1001")

        # 1. 缓存 /movies/2025 后导航至 /archive（使 /movies/2025 留在 parent_paths 中），再删除 /movies/2025
        await _collect(plugin.list_files(evt, "/movies/2025"))
        assert plugin.cache_manager.get_cache(url, "/movies/2025", "1001", auth_scope=scope) is not None
        await _collect(plugin.list_files(evt, "/archive"))
        assert "/movies/2025" in plugin._get_user_navigation_state(nav_key)["parent_paths"]

        await _collect(plugin.remove_command(evt, "/movies/2025"))
        assert plugin.cache_manager.get_cache(url, "/movies/2025", "1001", auth_scope=scope) is None
        assert "/movies/2025" not in plugin._get_user_navigation_state(nav_key)["parent_paths"]

        # 再次浏览已删除的 /movies/2025 不应命中残留旧缓存
        res_deleted = await _collect(plugin.list_files(evt, "/movies/2025"))
        assert "无法访问路径" in res_deleted[0]["text"]

        # 2. 删除当前所在目录且根目录 list_files 返回 None 时，仍安全归位 "/" 并写入 updated_at
        fake_client.dirs.add("/temp_work")
        fake_client.files_by_dir["/temp_work"] = []
        await _collect(plugin.list_files(evt, "/temp_work"))
        orig_list = fake_client.list_files

        async def root_fail_list(path="/", *args, **kwargs):
            if path == "/":
                return None
            return await orig_list(path, *args, **kwargs)

        fake_client.list_files = root_fail_list
        rm_cur_res = await _collect(plugin.remove_command(evt, "/temp_work"))
        fake_client.list_files = orig_list
        assert any("已自动返回根目录" in r["text"] for r in rm_cur_res)
        state_after = plugin.user_navigation_state[nav_key]
        assert state_after["current_path"] == "/"
        assert state_after.get("updated_at", 0) > 0

        # 3. 保留虚拟挂载目录兼容性：get_file_info 返回 None 但缓存已存在时仍允许命中缓存
        plugin.cache_manager.set_cache(
            url,
            "/virtual_s3",
            "1001",
            {"content": [{"name": "bucket_obj.txt", "is_dir": False, "size": 42}]},
            auth_scope=scope,
        )
        virt_res = await _collect(plugin.list_files(evt, "/virtual_s3"))
        assert "bucket_obj.txt" in virt_res[0]["text"]

        # 4. 闪传上传到子目录 /archive/设计图 后失效子目录缓存，且兼容 content: null
        fake_client.dirs.add("/archive/设计图")
        fake_client.files_by_dir["/archive/设计图"] = [{"name": "old.png", "is_dir": False, "size": 10}]
        await _collect(plugin.list_files(evt, "/archive/设计图"))
        assert plugin.cache_manager.get_cache(url, "/archive/设计图", "1001", auth_scope=scope) is not None

        async def bot_handler(action, params):
            if action == "get_fileset_id":
                return {"fileset_id": "fs_sub_cache"}
            if action == "get_flash_file_list":
                return {
                    "file_list": [
                        {
                            "file_name": "设计图",
                            "is_dir": True,
                            "files": [{"file_name": "new.png", "file_size": 256, "cli_file_index": 0}],
                        }
                    ]
                }
            if action == "get_flash_file_url":
                return {"url": "https://cdn.qfile.qq.com/new.png"}
            return {}

        async def list_with_null_root_content(path="/", page=1, per_page=0, refresh=False, log_error=True):
            if path == "/archive" and refresh:
                return {"content": None}
            return await orig_list(path, page=page, per_page=per_page, refresh=refresh, log_error=log_error)

        fake_client.list_files = list_with_null_root_content
        up_evt = AstrMessageEvent(sender_id="1001", group_id=101, bot=FakeBot(bot_handler))
        up_res = await _collect(plugin.upload_command(up_evt, "/archive", "https://qfile.qq.com/q/SubCache1"))
        assert "总计 1, 成功 1, 失败 0" in up_res[-1]["text"]
        assert plugin.cache_manager.get_cache(url, "/archive/设计图", "1001", auth_scope=scope) is None
        assert plugin._get_user_navigation_state(nav_key)["items"] == []

    asyncio.run(run())


def test_fileops2_preserved_list_number_reuses_item_sign_without_extra_get_info():
    cfg = MockAstrBotConfig({"global_settings": {"default_openlist_url": "http://127.0.0.1:5244"}})
    plugin = OpenlistPlugin(Context(), config=cfg)
    fake_client = FakeOpenlistClient()
    fake_client.files_by_dir["/movies"] = [
        {"name": "film.mkv", "is_dir": False, "size": 2048, "sign": "tok_sign_123"}
    ]
    plugin._create_openlist_client = lambda _uc: fake_client

    async def run():
        evt = AstrMessageEvent(sender_id="1001")
        await _collect(plugin.list_files(evt, "/movies"))
        fake_client.get_info_calls.clear()
        res = await _collect(plugin.list_files(evt, "1"))
        assert any("已获取下载链接" in r.get("text", "") for r in res if r["type"] == "plain")
        assert fake_client.get_info_calls == []
        await plugin.terminate()

    asyncio.run(run())


def test_fileops3_preview_range_multibyte_truncation_and_empty_file_416():
    # 1. UTF-8 4096 字节截断在 3 字节汉字中间（不落入 gb18030 乱码）
    utf8_full = ("AB" + "你好世界配置成功" * 500).encode("utf-8")
    # 2. GB18030 4096 字节截断在 2 字节汉字中间（不落入 utf-8 ignore 抹除中文）
    gbk_full = ("A" + "这是中文报表内容测试" * 500).encode("gb18030")

    async def run():
        range_seen = []

        async def handle_utf8(request):
            end = int(request.headers["Range"].split("-")[1])
            return web.Response(status=206, body=utf8_full[: end + 1])

        async def handle_gbk(request):
            end = int(request.headers["Range"].split("-")[1])
            return web.Response(status=206, body=gbk_full[: end + 1])

        async def handle_empty(request):
            range_hdr = request.headers.get("Range")
            range_seen.append(range_hdr)
            if range_hdr:
                return web.Response(status=416, headers={"Content-Range": "bytes */0"}, body=b"Range Not Satisfiable")
            return web.Response(status=200, body=b"")

        app = web.Application()
        app.router.add_get("/utf8.txt", handle_utf8)
        app.router.add_get("/gbk.txt", handle_gbk)
        app.router.add_get("/empty.txt", handle_empty)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"

        try:
            cfg = MockAstrBotConfig({"global_settings": {"default_openlist_url": base, "text_preview_length": 200}})
            plugin = OpenlistPlugin(Context(), config=cfg)

            class StubPreviewClient(FakeOpenlistClient):
                async def get_file_info(self, path, log_error=True):
                    if path == "/utf8.txt":
                        return {"name": "utf8.txt", "is_dir": False, "size": len(utf8_full)}
                    if path == "/gbk.txt":
                        return {"name": "gbk.txt", "is_dir": False, "size": len(gbk_full)}
                    if path == "/empty.txt":
                        return {"name": "empty.txt", "is_dir": False, "size": 0}
                    return None

                async def get_direct_download_link(self, path):
                    return {"url": f"{base}{path}", "header": {}}

            plugin._create_openlist_client = lambda _uc: StubPreviewClient()
            evt = AstrMessageEvent(sender_id="1001")

            r_utf8 = await _collect(plugin.preview_command(evt, "/utf8.txt"))
            assert "AB你好世界配置成功" in r_utf8[-1]["text"]

            r_gbk = await _collect(plugin.preview_command(evt, "/gbk.txt"))
            assert "A这是中文报表内容测试" in r_gbk[-1]["text"]

            r_empty = await _collect(plugin.preview_command(evt, "/empty.txt"))
            assert "📝 文本预览:" in r_empty[-1]["text"]
            assert "HTTP 416" not in r_empty[-1]["text"]
            assert len(range_seen) == 2 and range_seen[0] is not None and range_seen[1] is None
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_fileops4_dotenv_preview_size_config_and_non_ascii_digits():
    async def run():
        async def handle_env(_req):
            return web.Response(status=200, body=b"APP_ENV=production\nPORT=5244\n")

        app = web.Application()
        app.router.add_get("/.env", handle_env)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"

        try:
            cfg = MockAstrBotConfig({"global_settings": {"default_openlist_url": base}})
            plugin = OpenlistPlugin(Context(), config=cfg)
            fake_client = FakeOpenlistClient()
            fake_client.dirs.add("/①")
            fake_client.files_by_dir["/"] = [
                {"name": "①", "is_dir": True, "size": 0},
                {"name": ".env", "is_dir": False, "size": 29},
                {"name": "big.txt", "is_dir": False, "size": 15 * 1024 * 1024},
            ]
            fake_client.files_by_dir["/①"] = [{"name": "note.txt", "is_dir": False, "size": 10}]
            fake_client.get_direct_download_link = lambda p: asyncio.sleep(0, result={"url": f"{base}/.env", "header": {}})
            plugin._create_openlist_client = lambda _uc: fake_client

            evt = AstrMessageEvent(sender_id="1001")

            # 1. .env 文件正常预览，不被误判为无扩展名
            env_res = await _collect(plugin.preview_command(evt, "/.env"))
            assert "APP_ENV=production" in env_res[-1]["text"]

            # 2. max_preview_size: None / 非法字符串 / <-1 回退默认 10MB；-1 禁用；0 不限制
            for bad_val in (None, "bad_int", -5):
                cfg["global_settings"]["max_preview_size"] = bad_val
                big_res = await _collect(plugin.preview_command(evt, "/big.txt"))
                assert "文件过大" in big_res[0]["text"]
                assert "10MB" in big_res[0]["text"]

            cfg["global_settings"]["max_preview_size"] = -1
            dis_res = await _collect(plugin.preview_command(evt, "/.env"))
            assert "预览功能已禁用" in dis_res[0]["text"]

            cfg["global_settings"]["max_preview_size"] = 0
            unlim_res = await _collect(plugin.preview_command(evt, "/big.txt"))
            assert "APP_ENV=production" in unlim_res[-1]["text"]
            cfg["global_settings"]["max_preview_size"] = 10

            # 3. 非 ASCII 数字字符 "①" 不触发 int("①") ValueError，正常走路径解析
            ls_unicode = await _collect(plugin.list_files(evt, "①"))
            assert "📁 /①" in ls_unicode[0]["text"]
            info_unicode = await _collect(plugin.file_info(evt, "/①"))
            assert "①" in info_unicode[0]["text"]
            dl_unicode = await _collect(plugin.get_download_link(evt, "/①"))
            assert "无法下载" in dl_unicode[0]["text"]
            prev_unicode = await _collect(plugin.preview_command(evt, "/①"))
            assert "无法预览目录" in prev_unicode[0]["text"]
            rm_unicode = await _collect(plugin.remove_command(evt, "/①"))
            assert "已删除: /①" in rm_unicode[0]["text"]

            # 4. 空白搜索词拦截与异常 max_display_files 翻页兜底
            blank_search = await _collect(plugin.search_files(evt, "   "))
            assert "缺少搜索关键词" in blank_search[0]["text"]

            cfg["global_settings"]["max_display_files"] = "broken"
            await _collect(plugin.list_files(evt, "/"))
            page_res = await _collect(plugin.next_page(evt))
            assert "最后一页" in page_res[0]["text"]
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_fileops5_upload_resolves_onebot_target_from_platform_manager():
    async def bot_handler(action, params):
        if action == "get_group_file_url":
            return {"url": f"https://group.cdn.qq.com/{params['file_id']}"}
        if action == "get_fileset_id":
            return {"fileset_id": "fs_plat_1"}
        if action == "get_flash_file_list":
            return [{"file_name": "plat_flash.txt", "file_size": 128, "cli_file_index": 0}]
        if action == "get_flash_file_url":
            return {"url": "https://flash.cdn.qq.com/plat_flash.txt"}
        return {}

    bot = FakeBot(bot_handler)

    class PlatformContext(Context):
        def get_platform_inst(self, platform_id):
            if platform_id == "napcat_ws":
                return types.SimpleNamespace(get_client=lambda: bot)
            return None

    cfg = MockAstrBotConfig({"global_settings": {"default_openlist_url": "http://127.0.0.1:5244"}})
    plugin = OpenlistPlugin(PlatformContext(), config=cfg)
    fake_client = FakeOpenlistClient()
    plugin._create_openlist_client = lambda _uc: fake_client

    async def run():
        # event.bot 为 None，仅通过 get_platform_id -> context.get_platform_inst 暴露 OneBot client
        msg_evt = AstrMessageEvent(
            sender_id="2001",
            group_id=555,
            bot=None,
            raw_message={
                "post_type": "message",
                "group_id": 555,
                "user_id": 2001,
                "self_id": 99999,
                "message": [{"type": "file", "data": {"name": "群文档.pdf", "file_id": "gf_99", "file_size": 512}}],
            },
        )
        msg_evt.get_platform_id = lambda: "napcat_ws"
        await plugin.remember_recent_upload_message(msg_evt)

        cmd_evt = AstrMessageEvent(sender_id="2001", group_id=555, bot=None)
        cmd_evt.get_platform_id = lambda: "napcat_ws"
        res1 = await _collect(plugin.upload_command(cmd_evt, "/archive"))
        assert "总计 1, 成功 1, 失败 0" in res1[-1]["text"]

        res2 = await _collect(plugin.upload_command(cmd_evt, "/archive", "https://qfile.qq.com/q/PlatCode"))
        assert "总计 1, 成功 1, 失败 0" in res2[-1]["text"]

    asyncio.run(run())


def test_fileops6_upload_preserves_external_cache_and_cleans_plugin_temp_on_early_return(tmp_path):
    cfg = MockAstrBotConfig({"global_settings": {"default_openlist_url": "http://127.0.0.1:5244"}})
    plugin = OpenlistPlugin(Context(), config=cfg)
    fake_client = FakeOpenlistClient()
    plugin._create_openlist_client = lambda _uc: fake_client

    ext_dir = tmp_path / "external_napcat_cache"
    ext_dir.mkdir(parents=True, exist_ok=True)
    ext_file = ext_dir / "external_shared.txt"
    ext_file.write_bytes(b"do not delete me")

    plugin_temp_dir = Path(plugin.data_dir) / "upload_temp"
    plugin_temp_dir.mkdir(parents=True, exist_ok=True)
    owned_temp = plugin_temp_dir / "comp_fetched_temp.txt"
    owned_temp.write_bytes(b"temporary plugin file")

    class DeferredFile(File):
        def __init__(self, name, fetched_path):
            super().__init__(name=name, file="", url="", file_id="")
            self._fetched_path = str(fetched_path)

        async def get_file(self):
            return self._fetched_path

    async def run():
        # 1. get_file() 返回插件外部共享缓存文件：上传成功后不得删除外部原文件
        evt1 = AstrMessageEvent(
            sender_id="3001",
            messages=[DeferredFile("external_shared.txt", ext_file)],
            raw_message={},
        )
        await plugin.remember_recent_upload_message(evt1)
        cmd1 = AstrMessageEvent(sender_id="3001")
        res1 = await _collect(plugin.upload_command(cmd1, "/archive"))
        assert "总计 1, 成功 1, 失败 0" in res1[-1]["text"]
        assert ext_file.exists() is True

        # 2. get_file() 返回插件 data_dir 内私有临时文件，但目标目录不存在提前退出：必须清理私有临时文件
        evt2 = AstrMessageEvent(
            sender_id="3002",
            messages=[DeferredFile("comp_fetched_temp.txt", owned_temp)],
            raw_message={},
        )
        await plugin.remember_recent_upload_message(evt2)
        cmd2 = AstrMessageEvent(sender_id="3002")
        res2 = await _collect(plugin.upload_command(cmd2, "/nonexistent_target_dir"))
        assert "无法访问上传目标目录" in res2[0]["text"]
        assert owned_temp.exists() is False

    asyncio.run(run())


def test_fileops7_probe_url_size_status_and_content_range_handling():
    async def run():
        async def handle_206_known(req):
            if req.method == "HEAD":
                return web.Response(status=405)
            return web.Response(
                status=206,
                headers={"Content-Range": "bytes 0-0/2097152"},
                body=b"X",
            )

        async def handle_206_unknown_star(req):
            if req.method == "HEAD":
                return web.Response(status=405)
            return web.Response(
                status=206,
                headers={"Content-Range": "bytes 0-0/*"},
                body=b"X",
            )

        async def handle_403_error(req):
            return web.Response(status=403, body=b"Forbidden error page content" * 5)

        async def handle_416_zero(req):
            if req.method == "HEAD":
                return web.Response(status=405)
            return web.Response(
                status=416,
                headers={"Content-Range": "bytes */0"},
                body=b"Range Not Satisfiable",
            )

        async def handle_200_full(req):
            if req.method == "HEAD":
                return web.Response(status=405)
            return web.Response(status=200, body=b"A" * 4096)

        app = web.Application()
        app.router.add_route("*", "/known", handle_206_known)
        app.router.add_route("*", "/star", handle_206_unknown_star)
        app.router.add_route("*", "/err403", handle_403_error)
        app.router.add_route("*", "/zero416", handle_416_zero)
        app.router.add_route("*", "/full200", handle_200_full)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"

        try:
            plugin = OpenlistPlugin(Context(), config=MockAstrBotConfig())
            uc = plugin.get_user_config("1001")
            assert await plugin.upload_service._probe_url_size(f"{base}/known", uc) == 2097152
            assert await plugin.upload_service._probe_url_size(f"{base}/star", uc) is None
            assert await plugin.upload_service._probe_url_size(f"{base}/err403", uc) is None
            assert await plugin.upload_service._probe_url_size(f"{base}/zero416", uc) == 0
            assert await plugin.upload_service._probe_url_size(f"{base}/full200", uc) == 4096
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_fileops8_url_file_uri_base64_names_json_component_and_download_precheck(tmp_path):
    local_dir = tmp_path / "onebot_local"
    local_dir.mkdir(parents=True, exist_ok=True)
    uri_img = local_dir / "本地照片.png"
    uri_img.write_bytes(b"\x89PNG\r\n")
    file_uri = f"file://{quote(str(uri_img))}"

    async def run():
        streamed_chunks = {"count": 0}

        async def handle_oversized(_req):
            resp = web.StreamResponse(status=200, headers={"Content-Length": str(5 * 1024 * 1024)})
            await resp.prepare(_req)
            streamed_chunks["count"] += 1
            await resp.write(b"0" * 65536)
            return resp

        async def handle_small(_req):
            return web.Response(status=200, body=b"small content")

        app = web.Application()
        app.router.add_get("/oversized.bin", handle_oversized)
        app.router.add_get("/small.txt", handle_small)
        app.router.add_get("/", handle_small)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"

        async def bot_handler(action, params):
            if action == "get_image":
                return {"url": f"{base}/?appid=1407"}
            if action == "get_fileset_id":
                return {"fileset_id": "fs_json_comp"}
            if action == "get_flash_file_list":
                return [{"file_name": "卡片文件.txt", "file_size": 13, "cli_file_index": 0}]
            if action == "get_flash_file_url":
                return {"url": f"{base}/small.txt"}
            return {}

        bot = FakeBot(bot_handler)

        try:
            cfg = MockAstrBotConfig({
                "global_settings": {
                    "default_openlist_url": "http://127.0.0.1:5244",
                    "max_download_size": 1,
                }
            })
            plugin = OpenlistPlugin(Context(), config=cfg)
            fake_client = FakeOpenlistClient()
            plugin._create_openlist_client = lambda _uc: fake_client

            # 1. offline_file 通知仅含带查询串和百分号编码的 file URL：正确解码为 "季度报告.pdf"
            notice_evt = AstrMessageEvent(
                sender_id="7001",
                bot=bot,
                raw_message={
                    "post_type": "notice",
                    "notice_type": "offline_file",
                    "user_id": 7001,
                    "self_id": 99999,
                    "file": {
                        "file": "https://cdn.qq.com/dl/%E5%AD%A3%E5%BA%A6%E6%8A%A5%E5%91%8A.pdf?sign=abc&t=1",
                        "size": 1024,
                    },
                },
            )
            await plugin.remember_recent_upload_message(notice_evt)
            await _collect(plugin.upload_command(AstrMessageEvent(sender_id="7001", bot=bot), "/archive"))
            assert fake_client.uploaded_streams[-1][2] == "季度报告.pdf"

            # 2. file:// 本地 URI 直传 + base64:// 段干净默认名兜底
            seg_evt = AstrMessageEvent(
                sender_id="7002",
                bot=bot,
                raw_message={
                    "post_type": "message",
                    "user_id": 7002,
                    "self_id": 99999,
                    "message": [
                        {"type": "image", "data": {"file": file_uri}},
                        {"type": "image", "data": {"file": "base64://iVBORw0KGgoAAAANSUhEUgAA/badtail"}},
                    ],
                },
            )
            await plugin.remember_recent_upload_message(seg_evt)
            await _collect(plugin.upload_command(AstrMessageEvent(sender_id="7002", bot=bot), "/archive"))
            assert fake_client.uploaded_files[-1][2] == "本地照片.png"
            b64_uploaded_name = fake_client.uploaded_streams[-1][2]
            assert b64_uploaded_name.startswith("image_") and b64_uploaded_name.endswith(".jpg")
            assert "badtail" not in b64_uploaded_name

            # 3. AstrBot Json 消息组件（无 raw_message 段）提取 QQ 闪传卡片
            JsonComp = type("Json", (), {"data": json.dumps({"qqdocurl": "https://qfile.qq.com/q/JsonComp99"})})
            json_comp_evt = AstrMessageEvent(sender_id="7003", bot=bot, messages=[JsonComp()], raw_message=None)
            await plugin.remember_recent_upload_message(json_comp_evt)
            res_json = await _collect(plugin.upload_command(AstrMessageEvent(sender_id="7003", bot=bot), "/archive"))
            assert "总计 1, 成功 1, 失败 0" in res_json[-1]["text"]
            assert fake_client.uploaded_streams[-1][2] == "卡片文件.txt"

            # 4. 下载接口：含 "/" 的特殊 user_id 不报错，且列表 size=0 时前置拦截超限 Content-Length
            fake_client.files_by_dir["/movies"] = [
                {"name": "unknown_huge.bin", "is_dir": False, "size": 0},
                {"name": "ok_small.txt", "is_dir": False, "size": 13},
            ]

            async def fake_direct_link(path):
                if path.endswith("unknown_huge.bin"):
                    return {"url": f"{base}/oversized.bin", "header": {}}
                return {"url": f"{base}/small.txt", "header": {}}

            fake_client.get_direct_download_link = fake_direct_link
            special_user_evt = AstrMessageEvent(sender_id="matrix/@alice:example.org/room")
            dl_huge = await _collect(plugin.get_download_link(special_user_evt, "/movies/unknown_huge.bin"))
            assert any("文件过大：5.0MB > 1MB" in r.get("text", "") for r in dl_huge if r["type"] == "plain")

            dl_ok = await _collect(plugin.get_download_link(special_user_evt, "/movies/ok_small.txt"))
            assert any(r["type"] == "chain" for r in dl_ok)
            await plugin.terminate()
        finally:
            await runner.cleanup()

    asyncio.run(run())
