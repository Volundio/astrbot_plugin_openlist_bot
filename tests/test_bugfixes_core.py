import ast
import asyncio
import gzip
import json
import os
from pathlib import Path

from aiohttp import web

from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context
from astrbot_plugin_openlist_bot.lib.cache import CacheManager
from astrbot_plugin_openlist_bot.lib.client import OpenlistClient, ProgressFilePayload
from astrbot_plugin_openlist_bot.lib.onebot_files import (
    call_onebot_action,
    extract_flash_descriptors_from_segments,
    extract_flash_descriptors_from_text,
    fetch_flash_file_url,
    resolve_group_file_source,
    resolve_private_file_source,
    sanitize_remote_filename,
)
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


async def _collect_results(async_gen):
    out = []
    async for item in async_gen:
        out.append(item)
    return out


def test_core1_autobackup_command_alias_is_list():
    main_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(main_path.read_text(encoding="utf-8"))
    found = False
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "autobackup_command":
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call):
                    for kw in dec.keywords:
                        if kw.arg == "alias":
                            found = True
                            assert isinstance(kw.value, ast.List)
                            alias_vals = [elt.value for elt in kw.value.elts]
                            assert alias_vals == ["自动备份"]
    assert found is True


def test_core2_user_mode_credential_isolation_and_inheritance_invariants():
    cfg = MockAstrBotConfig({
        "global_settings": {
            "default_openlist_url": "http://corp:5244",
            "default_username": "corp_admin",
            "default_password": "corp_secret",
            "default_token": "corp_token_xyz",
            "public_openlist_url": "https://pan.corp.example",
            "fixed_base_directory": "/夸克",
            "max_preview_size": 10,
            "require_user_auth": True,
        }
    })
    plugin = OpenlistPlugin(Context(), config=cfg)

    async def run():
        # A. 仅覆盖普通参数的用户：100% 保持继承全局连接凭据不变
        u_inherit = AstrMessageEvent(sender_id="1001", is_admin=False)
        await _collect_results(plugin.config_command(u_inherit, "set", "max_preview_size", "0"))
        c_inherit = plugin.get_user_config("1001")
        assert c_inherit["max_preview_size"] == 0
        assert c_inherit["openlist_url"] == "http://corp:5244"
        assert c_inherit["token"] == "corp_token_xyz"
        assert c_inherit["username"] == "corp_admin"
        assert c_inherit["public_openlist_url"] == "https://pan.corp.example"
        assert c_inherit["fixed_base_directory"] == "/夸克"

        # B. 用户显式指向不同 OpenList 服务器且匿名连接：不跨服继承全局凭据与路径前缀
        u_anon = AstrMessageEvent(sender_id="1002", is_admin=False)
        await _collect_results(plugin.config_command(u_anon, "set", "openlist_url", "http://my-nas:5244"))
        c_anon = plugin.get_user_config("1002")
        assert c_anon["openlist_url"] == "http://my-nas:5244"
        assert c_anon["username"] == ""
        assert c_anon["password"] == ""
        assert c_anon["token"] == ""
        assert c_anon["public_openlist_url"] == ""
        assert c_anon["fixed_base_directory"] == ""

        # C. 用户显式指向不同服务器并设置个人账号密码：不被全局 token 遮蔽
        u_auth = AstrMessageEvent(sender_id="1003", is_admin=False)
        await _collect_results(plugin.config_command(u_auth, "set", "openlist_url", "http://my-nas:5244"))
        await _collect_results(plugin.config_command(u_auth, "set", "username", "alice"))
        await _collect_results(plugin.config_command(u_auth, "set", "password", "alice_pwd"))
        c_auth = plugin.get_user_config("1003")
        assert c_auth["username"] == "alice"
        assert c_auth["password"] == "alice_pwd"
        assert c_auth["token"] == ""

        # D. 同一服务器下用户仅配置个人不同 username（未设 password/token）：清空继承的全局 token 与全局密码
        u_same = AstrMessageEvent(sender_id="1004", is_admin=False)
        await _collect_results(plugin.config_command(u_same, "set", "username", "bob"))
        c_same = plugin.get_user_config("1004")
        assert c_same["openlist_url"] == "http://corp:5244"
        assert c_same["username"] == "bob"
        assert c_same["token"] == ""
        assert c_same["password"] == ""

        # E. 兼容无 _explicit_keys 的旧版个人配置文件
        legacy_mgr = plugin.get_user_config_manager("1005")
        legacy_mgr.save_config({
            "openlist_url": "http://legacy-nas:5244",
            "username": "legacy_u",
            "password": "legacy_p",
            "token": "",
            "setup_completed": True,
        })
        c_legacy = plugin.get_user_config("1005")
        assert c_legacy["openlist_url"] == "http://legacy-nas:5244"
        assert c_legacy["username"] == "legacy_u"
        assert c_legacy["password"] == "legacy_p"
        assert c_legacy["token"] == ""

    asyncio.run(run())


def test_core3_and_core4_cache_auth_scope_atomic_write_and_subtree_invalidation():
    cm = CacheManager("openlist")
    admin_cfg = {"openlist_url": "http://127.0.0.1:5244", "username": "admin", "password": "real_password"}
    spoof_wrong_pwd = {"openlist_url": "http://127.0.0.1:5244", "username": "admin", "password": "wrong"}
    spoof_empty_pwd = {"openlist_url": "http://127.0.0.1:5244", "username": "admin", "password": ""}
    anon_cfg = {"openlist_url": "http://127.0.0.1:5244", "username": "", "password": ""}

    admin_scope = cm.build_auth_scope(admin_cfg)
    assert admin_scope == cm.build_auth_scope(dict(admin_cfg))
    assert admin_scope != cm.build_auth_scope(spoof_wrong_pwd)
    assert cm.build_auth_scope(spoof_empty_pwd) == cm.build_auth_scope(anon_cfg)
    assert cm.build_auth_scope(spoof_empty_pwd).startswith("anon:")

    # 模拟管理员缓存私密目录，伪造同用户名的其他用户无法命中
    cm.set_cache(" http://127.0.0.1:5244/ ", "/secret", "1", {"content": [{"name": "top_secret.pdf"}]}, auth_scope=admin_scope)
    assert not any(name.endswith(".tmp") for name in os.listdir(cm.cache_dir))
    assert cm.get_cache("http://127.0.0.1:5244", "/secret", "1", 300, auth_scope=admin_scope) is not None
    assert cm.get_cache("http://127.0.0.1:5244", "/secret", "2", 300, auth_scope=cm.build_auth_scope(spoof_wrong_pwd)) is None
    assert cm.get_cache("http://127.0.0.1:5244", "/secret", "2", 300, auth_scope=cm.build_auth_scope(spoof_empty_pwd)) is None

    # 验证子树失效：失效 /backup/group_1 会同时清理 /backup、/backup/group_1 与 /backup/group_1/sub/deep，保留同级 /backup_other 与其他服务器
    for p in ("/", "/backup", "/backup/group_1", "/backup/group_1/sub", "/backup/group_1/sub/deep", "/backup_other"):
        cm.set_cache("http://127.0.0.1:5244", p, "1", {"content": [p]}, auth_scope=admin_scope)
    cm.set_cache("http://other:5244", "/backup/group_1/sub", "1", {"content": ["other"]}, auth_scope=admin_scope)

    plugin = OpenlistPlugin(Context(), config=MockAstrBotConfig())
    plugin._invalidate_openlist_cache(admin_cfg, "/backup/group_1")

    assert cm.get_cache("http://127.0.0.1:5244", "/backup", "1", 300, auth_scope=admin_scope) is None
    assert cm.get_cache("http://127.0.0.1:5244", "/backup/group_1", "1", 300, auth_scope=admin_scope) is None
    assert cm.get_cache("http://127.0.0.1:5244", "/backup/group_1/sub", "1", 300, auth_scope=admin_scope) is None
    assert cm.get_cache("http://127.0.0.1:5244", "/backup/group_1/sub/deep", "1", 300, auth_scope=admin_scope) is None
    assert cm.get_cache("http://127.0.0.1:5244", "/backup_other", "1", 300, auth_scope=admin_scope) is not None
    assert cm.get_cache("http://127.0.0.1:5244", "/", "1", 300, auth_scope=admin_scope) is not None
    assert cm.get_cache("http://other:5244", "/backup/group_1/sub", "1", 300, auth_scope=admin_scope) is not None


def test_core5_put_payload_401_relogin_new_payload_and_aenter_cancel_cleanup(tmp_path):
    login_count = {"n": 0}
    put_auth_seen = []
    put_bodies = []
    slow_login_gate = asyncio.Event()
    slow_mode = {"on": False}

    local_file = tmp_path / "sample.bin"
    local_file.write_bytes(b"OpenList-401-Replay-Payload-Data")

    async def run():
        async def handle_login(_req):
            if slow_mode["on"]:
                await slow_login_gate.wait()
            login_count["n"] += 1
            if login_count["n"] == 99:
                return web.json_response({"code": 200, "data": None})
            return web.json_response({"code": 200, "data": {"token": f"tok_{login_count['n']}"}})

        async def handle_put(req):
            auth = req.headers.get("Authorization", "")
            body = await req.read()
            put_auth_seen.append(auth)
            put_bodies.append(body)
            if auth == "tok_1":
                return web.json_response({"code": 401, "message": "token expired"})
            return web.json_response({"code": 200, "message": "ok"})

        async def handle_stream_src(_req):
            return web.Response(body=b"stream-bytes-123")

        async def handle_search(_req):
            return web.json_response({"code": 200, "data": None})

        app = web.Application()
        app.router.add_post("/api/auth/login", handle_login)
        app.router.add_put("/api/fs/put", handle_put)
        app.router.add_get("/src/item.bin", handle_stream_src)
        app.router.add_post("/api/fs/search", handle_search)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f" http://127.0.0.1:{port}/ "

        try:
            # 1. 本地文件 PUT 遇 401 自动重登并使用新 ProgressFilePayload 实例重放成功
            seen_payload_ids = []
            orig_write = ProgressFilePayload.write

            async def spy_write(self, writer):
                seen_payload_ids.append(id(self))
                return await orig_write(self, writer)

            ProgressFilePayload.write = spy_write
            try:
                async with OpenlistClient(base_url, username="admin", password="pwd") as client:
                    assert client.token == "tok_1"
                    ok = await client.upload_file(str(local_file), "/backup", "sample.bin")
                    assert ok is True
                    assert client.token == "tok_2"
                    assert put_auth_seen == ["tok_1", "tok_2"]
                    assert put_bodies[-1] == b"OpenList-401-Replay-Payload-Data"
                    assert len(seen_payload_ids) == 2
                    assert seen_payload_ids[0] != seen_payload_ids[1]

                    # data: null 时 search_files 安全返回空列表不崩溃
                    assert await client.search_files("kw", "/") == []
            finally:
                ProgressFilePayload.write = orig_write

            # 2. 流式上传遇 401 时刷新实例 client.token，复用同一 client 第二次尝试立即成功
            OpenlistClient.clear_token_cache()
            login_count["n"] = 0
            put_auth_seen.clear()
            async with OpenlistClient(base_url, username="admin", password="pwd") as client2:
                assert client2.token == "tok_1"
                first_ok = await client2.upload_url_stream(f"http://127.0.0.1:{port}/src/item.bin", "/backup", "item.bin", 16)
                assert first_ok is False
                assert client2.token == "tok_2"
                second_ok = await client2.upload_url_stream(f"http://127.0.0.1:{port}/src/item.bin", "/backup", "item.bin", 16)
                assert second_ok is True

            # 3. __aenter__ 登录期间被取消时，必须关闭已创建的 ClientSession 不发生泄漏
            OpenlistClient.clear_token_cache()
            slow_mode["on"] = True
            client3 = OpenlistClient(base_url, username="admin", password="pwd")

            async def enter_client():
                async with client3:
                    pass

            task = asyncio.create_task(enter_client())
            await asyncio.sleep(0.05)
            created_session = client3.session
            assert created_session is not None and not created_session.closed
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            assert created_session.closed is True
            assert client3.session is None
        finally:
            slow_login_gate.set()
            await runner.cleanup()

    asyncio.run(run())


def test_core6_and_core7_identity_encoding_gzip_guard_and_public_url_boundary(tmp_path):
    seen_accept_encodings = []
    raw_text = b"Hello Uncompressed Content! " * 50
    gz_body = gzip.compress(raw_text)

    async def run():
        async def handle_gzip_ignored(req):
            seen_accept_encodings.append(req.headers.get("Accept-Encoding"))
            return web.Response(
                body=gz_body,
                headers={
                    "Content-Encoding": "gzip",
                    "Content-Length": str(len(gz_body)),
                },
            )

        async def handle_short_err(_req):
            return web.Response(body=b"expired error", headers={"Content-Length": "13"})

        async def handle_put(req):
            body = await req.read()
            return web.json_response({"code": 200, "len": len(body)})

        app = web.Application()
        app.router.add_get("/gz/notes.txt", handle_gzip_ignored)
        app.router.add_get("/err/fake.bin", handle_short_err)
        app.router.add_put("/api/fs/put", handle_put)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        try:
            async with OpenlistClient(base_url, public_base_url="https://pub.example.com", token="tok") as client:
                # 1. download_url_to_file 携带 Accept-Encoding: identity，且当上游强返 gzip 时不用压缩长度误判失败
                dest = tmp_path / "dl_notes.txt"
                ok = await client.download_url_to_file(f"{base_url}/gz/notes.txt", str(dest), "notes.txt", expected_size=None)
                assert ok is True
                assert seen_accept_encodings[-1] == "identity"
                assert dest.read_bytes() == raw_text

                # 2. 当 expected_size 为明确正整数但上游返回短错误页时，严格保留防损坏拦截（#11 CORE-6 约束）
                bad_dest = tmp_path / "bad.bin"
                ok_bad = await client.download_url_to_file(f"{base_url}/err/fake.bin", str(bad_dest), "fake.bin", expected_size=4096)
                assert ok_bad is False
                assert not bad_dest.exists()

                # 3. _rewrite_public_url 边界检查：同前缀不同 IP/端口绝不截断拼坏
                c_ip = OpenlistClient("http://10.0.0.1", public_base_url="https://pub.example.com", token="tok")
                assert c_ip._rewrite_public_url("http://10.0.0.1/d/a.zip") == "https://pub.example.com/d/a.zip"
                assert c_ip._rewrite_public_url("http://10.0.0.12:5244/d/a.zip") == "http://10.0.0.12:5244/d/a.zip"
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_core8_config_global_only_keys_clear_extensions_and_boolean_normalization():
    cfg = MockAstrBotConfig({
        "global_settings": {
            "default_openlist_url": "http://init:5244",
            "require_user_auth": True,
            "allowed_extensions": "*",
            "backup_allowed_extensions": "不限制",
        }
    })
    plugin = OpenlistPlugin(Context(), config=cfg)
    plugin.global_config_manager.save_runtime_fields({
        "enable_cache": "false",
        "default_token": "legacy_stale_tok",
    })

    async def run():
        # WebUI 填入 '*' / '不限制' 归一化为空列表；字符串 'false' 归一化为布尔 False
        g_cfg = plugin.get_global_config()
        assert g_cfg["allowed_extensions"] == []
        assert g_cfg["backup_allowed_extensions"] == []
        assert g_cfg["enable_cache"] is False

        # require_user_auth=True 下，管理员修改/重置 autobackup_sync_interval_minutes 直接作用于全局配置
        admin_evt = AstrMessageEvent(sender_id="9001", is_admin=True, role="owner")
        res_set = await _collect_results(
            plugin.config_command(admin_evt, "set", "autobackup_sync_interval_minutes", "12")
        )
        assert "已更新全局配置 autobackup_sync_interval_minutes = 12" in res_set[0]["text"]
        assert plugin.get_global_config()["autobackup_sync_interval_minutes"] == 12
        assert "autobackup_sync_interval_minutes" not in plugin.get_user_config_manager("9001").load_raw_file()

        res_unset = await _collect_results(
            plugin.config_command(admin_evt, "unset", "autobackup_sync_interval_minutes")
        )
        assert "已将全局配置 autobackup_sync_interval_minutes 重置为默认值: 30" in res_unset[0]["text"]
        assert plugin.get_global_config()["autobackup_sync_interval_minutes"] == 30

        # 管理员在个人模式下显式用 default_openlist_url 更新全局默认地址
        await _collect_results(
            plugin.config_command(admin_evt, "set", "default_openlist_url", "http://global-v2:5244")
        )
        assert plugin.get_global_config()["openlist_url"] == "http://global-v2:5244"

        # 清理全局 token 时同步清除本地遗留 default_token，且无 .tmp 残留
        await _collect_results(plugin.config_command(admin_evt, "unset", "default_token"))
        raw_global = plugin.global_config_manager.load_raw_file()
        assert "default_token" not in raw_global
        assert not any(n.endswith(".tmp") for n in os.listdir(plugin.data_dir))

        # 普通用户在个人模式下 unset 未知配置项应明确拒绝
        normal_evt = AstrMessageEvent(sender_id="9002", is_admin=False, role="member")
        bad_unset = await _collect_results(plugin.config_command(normal_evt, "unset", "nonexistent_key"))
        assert "未知或不支持个人重置" in bad_unset[0]["text"]

    asyncio.run(run())


def test_core9_long_chinese_temp_filename_utf8_budget_and_null_size_formatting():
    plugin = OpenlistPlugin(Context(), config=MockAstrBotConfig())
    long_cn = ("超长中文招标技术规范说明书最终签署归档版本测试文件名称字节数上限_" * 3) + ".pdf"

    # 1. 本地临时文件路径字节数严格 < 255 且清洗 sender_id/prefix 中的路径分隔符
    temp_dl = plugin.download_service._make_temp_file_path("downloads", "qqguild/chan:123/../u99", long_cn)
    dl_basename = os.path.basename(temp_dl)
    assert len(dl_basename.encode("utf-8")) < 255
    assert dl_basename.endswith(".pdf")
    assert os.path.dirname(temp_dl) == os.path.join(plugin.data_dir, "downloads")
    with open(temp_dl, "wb") as f:
        f.write(b"ok")
    os.remove(temp_dl)

    async def run():
        evt = AstrMessageEvent(sender_id="platform/slash:user..01")
        out = await _collect_results(
            plugin._send_download_link_txt(evt, long_cn, 1024, "/docs/a.pdf", "http://127.0.0.1:5244/d/a.pdf")
        )
        assert len(out) == 2
        link_file_comp = out[1]["components"][0]
        assert os.path.isfile(link_file_comp.file)
        assert len(os.path.basename(link_file_comp.file).encode("utf-8")) < 255
        await plugin.terminate()

    asyncio.run(run())

    # 2. 严守 #11 CORE-9 约束：sanitize_remote_filename 不对 74~180 字中文远端文件名新增 220 字节截断
    remote_85_cn = ("远端网盘已备份群文件兼容名称验证不截断测试样本" * 3) + ".pdf"  # 69 汉字 + .pdf = 73 chars (~211B), 再加 20 汉字 = 93 chars (~275B)
    remote_93_cn = ("远端网盘已备份群文件兼容名称验证不截断测试样本一二三四五六七" * 3) + ".pdf"
    assert len(remote_93_cn) <= 180
    assert len(remote_93_cn.encode("utf-8")) > 255
    assert sanitize_remote_filename(remote_93_cn) == remote_93_cn

    # 3. _format_file_list 对 size: None / modified: None / 非法 max_display_files 不抛异常
    nav_key = "private:user:1001"
    items = [
        {"name": "mounted_drive", "is_dir": True, "size": None, "modified": None},
        {"name": "report.pdf", "is_dir": False, "size": None, "modified": "2026-12-01T10:00:00Z"},
    ]
    plugin._update_user_navigation_state(nav_key, "/", items)
    rendered = plugin._format_file_list(items, "/", {"max_display_files": "invalid_num"}, nav_key)
    assert "mounted_drive/" in rendered
    assert "report.pdf" in rendered


def test_core10_and_core11_onebot_error_propagation_and_flash_dedup():
    async def bot_handler(action, params):
        if action == "get_group_file_url":
            return {"status": "failed", "retcode": -103, "wording": "file does not exist"}
        if action == "get_private_file_url":
            raise RuntimeError("离线文件已过期")
        if action == "get_file":
            raise AssertionError("Permanent error (-103 / 已过期) should short-circuit before get_file")
        if action == "get_flash_file_url":
            return {"url": "https://cdn.qfile.qq.com/flash_ok.zip"}
        return {}

    bot = FakeBot(bot_handler)

    async def run():
        # 1. call_onebot_action 在 wording 非空时仍保留 (code=-103)
        try:
            await call_onebot_action(bot, "get_group_file_url", group_id=123, file_id="/dead")
            assert False, "Expected RuntimeError"
        except RuntimeError as err:
            assert "code=-103" in str(err)

        # 2. resolve_group_file_source / resolve_private_file_source 透传 error 并对永久错误短路
        grp_res = await resolve_group_file_source(bot, 123, "/dead_fid", busid=102)
        assert grp_res["url"] == ""
        assert grp_res["local_path"] == ""
        assert "code=-103" in grp_res["error"]

        priv_res = await resolve_private_file_source(bot, 456, "dead_priv_fid")
        assert priv_res["url"] == ""
        assert "已过期" in priv_res["error"]

        # 3. fetch_flash_file_url 保持返回 Optional[str] 契约不变
        flash_url = await fetch_flash_file_url(bot, "fs_1", {"file_name": "a.zip", "file_index": 0})
        assert isinstance(flash_url, str) and flash_url == "https://cdn.qfile.qq.com/flash_ok.zip"

        # 4. services/base.py _upload_url_via_temp_file 透传 refresh_url 字典中的 error 并支持永久错误短路
        plugin = OpenlistPlugin(Context(), config=MockAstrBotConfig())
        refresh_calls = {"n": 0}

        async def fake_refresh():
            refresh_calls["n"] += 1
            return {"url": "", "local_path": "", "error": "OneBot get_group_file_url 调用失败: file missing (code=-103)"}

        ok, reason = await plugin.backup_service._upload_url_via_temp_file(
            client=None,
            source_url="",
            target_path="/backup",
            file_name="dead.pdf",
            file_size=100,
            temp_dir_name="backup_temp",
            temp_prefix="backup_123",
            attempts=3,
            retry_delay=0,
            refresh_url=fake_refresh,
        )
        assert ok is False
        assert "code=-103" in reason
        assert refresh_calls["n"] == 1
        await plugin.terminate()

    asyncio.run(run())

    # 5. CORE-11: 单张同时含 fileSetId 与 qqdocurl 的闪传 JSON 卡片（含回退文本段）只提取 1 个合并描述符
    card = json.dumps({
        "app": "com.tencent.flashtransfer",
        "prompt": "[QQ闪传] 项目资料",
        "meta": {
            "detail": {
                "title": "项目资料",
                "fileSetId": "fs_multi_99",
                "qqdocurl": "https://qfile.qq.com/q/ShareCodeXYZ?from=aio",
            }
        },
    })
    segments = [
        {"type": "json", "data": {"data": card}},
        {"type": "text", "data": {"text": "https://qfile.qq.com/q/ShareCodeXYZ?from=aio"}},
    ]
    descs = extract_flash_descriptors_from_segments(segments, include_plain_text=True)
    assert len(descs) == 1
    assert descs[0]["fileset_id"] == "fs_multi_99"
    assert descs[0]["share_code"] == "ShareCodeXYZ"

    # 6. CORE-11: 中文标点/文字紧邻闪传链接时不粘连进 share_code
    cn_descs = extract_flash_descriptors_from_text("我发了闪传：https://qfile.qq.com/q/AbCdEf99，请查收！还有 https://qfile.qq.com/q/Second88。")
    assert [d["share_code"] for d in cn_descs] == ["AbCdEf99", "Second88"]
