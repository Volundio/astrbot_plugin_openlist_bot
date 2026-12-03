import asyncio
import os
import posixpath
import socket
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

import aiohttp
from astrbot.api import logger


DEFAULT_TRANSFER_CONFIG = {
    "upload_chunk_size": 4 * 1024 * 1024,
    "upload_progress_step": 64 * 1024 * 1024,
    "upstream_connect_timeout": 60,
    "upstream_read_timeout": 180,
    "openlist_connect_timeout": 30,
    "openlist_upload_response_timeout": 3000,
    "debug_transfer_logging": False,
}


class ProgressFilePayload(aiohttp.Payload):
    """带进度日志的文件上传载荷，保留明确的 Content-Length。"""

    def __init__(self, file_path: str, filename: str, chunk_size: int, progress_step: int, debug_logging: bool = False):
        super().__init__(None, content_type="application/octet-stream")
        self.file_path = file_path
        self._filename = filename
        self.file_size = os.path.getsize(file_path)
        self.chunk_size = chunk_size
        self.progress_step = progress_step
        self.debug_logging = debug_logging
        self._transport_logged = False

    @property
    def size(self):
        return self.file_size

    def decode(self, encoding: str = "utf-8", errors: str = "strict") -> str:
        return f"<streaming file payload filename={self._filename!r} size={self.file_size}>"

    async def write(self, writer):
        uploaded = 0
        last_logged = 0
        transport = getattr(writer, "transport", None)
        started_at = time.monotonic()
        if self.debug_logging and transport and not self._transport_logged:
            local_addr = transport.get_extra_info("sockname")
            peer_addr = transport.get_extra_info("peername")
            ssl_object = transport.get_extra_info("ssl_object")
            logger.info(f"OpenList 上传连接: local={local_addr}, peer={peer_addr}, ssl={bool(ssl_object)}")
            self._transport_logged = True
        with open(self.file_path, "rb") as f:
            while True:
                chunk = f.read(self.chunk_size)
                if not chunk:
                    break
                uploaded += len(chunk)
                await writer.write(chunk)
                if self.debug_logging and (
                    uploaded == len(chunk)
                    or uploaded - last_logged >= self.progress_step
                    or uploaded == self.file_size
                ):
                    elapsed = max(time.monotonic() - started_at, 0.001)
                    speed = uploaded / 1024 / 1024 / elapsed
                    buffer_size = transport.get_write_buffer_size() if transport else None
                    logger.info(
                        f"上传进度: {self._filename} {uploaded}/{self.file_size} bytes 已写入连接 "
                        f"speed={speed:.2f}MB/s write_buffer={buffer_size}"
                    )
                    last_logged = uploaded
        elapsed = max(time.monotonic() - started_at, 0.001)
        if self.debug_logging:
            logger.info(
                f"上传请求体写入完成: {self._filename} {uploaded}/{self.file_size} bytes "
                f"elapsed={elapsed:.2f}s avg_speed={uploaded / 1024 / 1024 / elapsed:.2f}MB/s"
            )


class ProgressStreamPayload(aiohttp.Payload):
    """从上游流读取并写入 OpenList；数据经过 AstrBot，不由 OpenList 直拉 URL。"""

    def __init__(self, stream, filename: str, file_size: Optional[int] = None, progress_step: int = 64 * 1024 * 1024, debug_logging: bool = False):
        super().__init__(None, content_type="application/octet-stream")
        self.stream = stream
        self._filename = filename
        self.file_size = file_size
        self.progress_step = progress_step
        self.debug_logging = debug_logging
        self._transport_logged = False

    @property
    def size(self):
        return self.file_size

    def decode(self, encoding: str = "utf-8", errors: str = "strict") -> str:
        total = self.file_size if self.file_size is not None else "unknown"
        return f"<streaming url payload filename={self._filename!r} size={total}>"

    async def write(self, writer):
        uploaded = 0
        last_logged = 0
        transport = getattr(writer, "transport", None)
        started_at = time.monotonic()
        if self.debug_logging and transport and not self._transport_logged:
            local_addr = transport.get_extra_info("sockname")
            peer_addr = transport.get_extra_info("peername")
            ssl_object = transport.get_extra_info("ssl_object")
            logger.info(f"OpenList 上传连接: local={local_addr}, peer={peer_addr}, ssl={bool(ssl_object)}")
            self._transport_logged = True

        async for chunk in self.stream:
            if not chunk:
                continue
            uploaded += len(chunk)
            await writer.write(chunk)
            if self.debug_logging and (
                uploaded == len(chunk)
                or uploaded - last_logged >= self.progress_step
                or (self.file_size is not None and uploaded == self.file_size)
            ):
                elapsed = max(time.monotonic() - started_at, 0.001)
                speed = uploaded / 1024 / 1024 / elapsed
                buffer_size = transport.get_write_buffer_size() if transport else None
                total = self.file_size if self.file_size is not None else "unknown"
                logger.info(
                    f"上传进度: {self._filename} {uploaded}/{total} bytes 已写入连接 "
                    f"speed={speed:.2f}MB/s write_buffer={buffer_size}"
                )
                last_logged = uploaded

        elapsed = max(time.monotonic() - started_at, 0.001)
        total = self.file_size if self.file_size is not None else "unknown"
        if self.debug_logging:
            logger.info(
                f"上传请求体写入完成: {self._filename} {uploaded}/{total} bytes "
                f"elapsed={elapsed:.2f}s avg_speed={uploaded / 1024 / 1024 / elapsed:.2f}MB/s"
            )


class OpenlistClient:
    """Openlist API 客户端"""

    _TOKEN_CACHE: Dict[Tuple[str, str, str], Tuple[str, float]] = {}
    _TOKEN_TTL_SECONDS = 6 * 3600

    def __init__(
        self,
        base_url: str,
        public_base_url: str = "",
        username: str = "",
        password: str = "",
        token: str = "",
        fixed_base_directory: str = "",
        transfer_config: Optional[Dict] = None,
    ):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.public_base_url = (public_base_url or "").strip().rstrip("/") if public_base_url else ""
        self.username = username
        self.password = password
        self._explicit_token = bool(token)
        self.token = token
        self.fixed_base_directory = fixed_base_directory
        self.transfer_config = self._build_transfer_config(transfer_config)
        self.session = None

    @classmethod
    def clear_token_cache(cls):
        cls._TOKEN_CACHE.clear()

    def _token_cache_key(self) -> Optional[Tuple[str, str, str]]:
        if self._explicit_token or not (self.username and self.password):
            return None
        return (self.base_url, self.username, self.password)

    def _get_cached_token(self) -> Optional[str]:
        key = self._token_cache_key()
        if not key:
            return None
        cached = self._TOKEN_CACHE.get(key)
        if not cached:
            return None
        token_val, expires_at = cached
        if time.monotonic() >= expires_at:
            self._TOKEN_CACHE.pop(key, None)
            return None
        return token_val

    def _set_cached_token(self, token_val: str):
        key = self._token_cache_key()
        if key and token_val:
            self._TOKEN_CACHE[key] = (token_val, time.monotonic() + self._TOKEN_TTL_SECONDS)

    def _invalidate_cached_token(self):
        key = self._token_cache_key()
        if key:
            self._TOKEN_CACHE.pop(key, None)

    def _build_transfer_config(self, transfer_config: Optional[Dict]) -> Dict:
        config = DEFAULT_TRANSFER_CONFIG.copy()
        if isinstance(transfer_config, dict):
            config.update({k: v for k, v in transfer_config.items() if v is not None})
            if "debug_transfer_logging" not in transfer_config and "debug_upload_logging" in transfer_config:
                config["debug_transfer_logging"] = transfer_config["debug_upload_logging"]

        for key in [
            "upload_chunk_size",
            "upload_progress_step",
            "upstream_connect_timeout",
            "upstream_read_timeout",
            "openlist_connect_timeout",
            "openlist_upload_response_timeout",
        ]:
            try:
                value = int(config.get(key, DEFAULT_TRANSFER_CONFIG[key]))
            except (TypeError, ValueError):
                value = DEFAULT_TRANSFER_CONFIG[key]
            config[key] = max(1, value)

        value = config.get("debug_transfer_logging", DEFAULT_TRANSFER_CONFIG["debug_transfer_logging"])
        if isinstance(value, str):
            config["debug_transfer_logging"] = value.strip().lower() in ("true", "1", "yes", "on")
        else:
            config["debug_transfer_logging"] = bool(value)
        return config

    def _normalize_path(self, path: str) -> str:
        """Normalize an OpenList path without applying user permissions/base path."""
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

    def _with_fixed_base_directory(self, path: str) -> str:
        """Return the full raw path required by /d, /p and /api/fs/link routes."""
        path = self._normalize_path(path)
        if not self.fixed_base_directory:
            return path

        base_dir = self._normalize_path(self.fixed_base_directory)
        if base_dir == "/":
            return path
        if path == base_dir or path.startswith(base_dir + "/"):
            return path
        return self._normalize_path(f"{base_dir.rstrip('/')}/{path.lstrip('/')}")

    def _auth_headers(self) -> Dict[str, str]:
        """Return OpenList auth headers for API requests."""
        return {"Authorization": self.token} if self.token else {}

    async def _maybe_refresh_token_and_retry(self, http_status: int, api_code=None) -> bool:
        """If using username/password login and token expired (401), re-login once."""
        if self._explicit_token or not (self.username and self.password):
            return False
        if http_status != 401 and api_code != 401:
            return False
        self._invalidate_cached_token()
        self.token = ""
        return await self.login()

    async def _post_api_result(
        self,
        endpoint: str,
        payload: Dict,
        action: str,
        context: str = "",
        ok_codes=(200,),
        log_error: bool = True,
    ) -> Optional[Dict]:
        """POST to an OpenList API endpoint and return the decoded JSON result."""
        for attempt in range(2):
            try:
                async with self.session.post(
                    f"{self.base_url}{endpoint}",
                    json=payload,
                    headers=self._auth_headers(),
                ) as resp:
                    if resp.status == 401 and attempt == 0 and await self._maybe_refresh_token_and_retry(401):
                        continue
                    if resp.status != 200:
                        error_text = await resp.text()
                        if log_error:
                            logger.error(f"{action}失败 - HTTP状态: {resp.status}, 响应: {error_text}{context}")
                        return None

                    result = await resp.json()
                    code = result.get("code")
                    if code == 401 and attempt == 0 and await self._maybe_refresh_token_and_retry(200, 401):
                        continue
                    if code not in ok_codes and log_error:
                        logger.error(
                            f"{action}失败 - code: {code}, "
                            f"message: {result.get('message', '未知错误')}{context}"
                        )
                    return result
            except Exception as e:
                if log_error:
                    logger.error(f"{action}失败: {e}{context}", exc_info=True)
                return None
        return None

    async def __aenter__(self):
        default_timeout = aiohttp.ClientTimeout(
            total=120,
            sock_connect=self.transfer_config["openlist_connect_timeout"],
        )
        self.session = aiohttp.ClientSession(timeout=default_timeout)
        try:
            if not self.token and self.username and self.password:
                cached = self._get_cached_token()
                if cached:
                    self.token = cached
                else:
                    await self.login()
            return self
        except BaseException:
            if self.session:
                await self.session.close()
                self.session = None
            raise

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.session:
            await self.session.close()

    async def login(self) -> bool:
        """登录获取token"""
        try:
            login_data = {"username": self.username, "password": self.password}

            async with self.session.post(
                f"{self.base_url}/api/auth/login", json=login_data
            ) as resp:
                if resp.status == 200:
                    result = await resp.json()
                    if isinstance(result, dict) and result.get("code") == 200:
                        data = result.get("data")
                        token_val = data.get("token", "") if isinstance(data, dict) else ""
                        if token_val:
                            self.token = token_val
                            self._set_cached_token(self.token)
                            return True
                        logger.error(f"OpenList登录失败 - 响应缺少有效 token: {result}, 用户名: {self.username}")
                        return False
                    else:
                        code_val = result.get("code") if isinstance(result, dict) else None
                        msg_val = result.get("message", "未知错误") if isinstance(result, dict) else str(result)
                        logger.error(f"OpenList登录失败 - code: {code_val}, message: {msg_val}, 用户名: {self.username}")
                        return False
                else:
                    error_text = await resp.text()
                    logger.error(f"OpenList登录失败 - HTTP状态: {resp.status}, 响应: {error_text}, 用户名: {self.username}")
                    return False
        except Exception as e:
            logger.error(f"OpenList登录失败: {e}, 用户名: {self.username}, 服务器: {self.base_url}", exc_info=True)
            return False

    async def list_files(
        self,
        path: str = "/",
        page: int = 1,
        per_page: int = 0,
        refresh: bool = False,
        log_error: bool = True,
    ) -> Optional[Dict]:
        """获取文件列表；默认 per_page=0 获取全部条目供前端会话分页。"""
        result = await self._post_api_result(
            "/api/fs/list",
            {
                "path": path,
                "password": "",
                "page": page,
                "per_page": per_page,
                "refresh": refresh,
            },
            "获取文件列表",
            f", 路径: {path}",
            log_error=log_error,
        )
        if result and result.get("code") == 200:
            return result.get("data")
        return None

    async def get_file_info(self, path: str, log_error: bool = True) -> Optional[Dict]:
        """获取文件信息"""
        result = await self._post_api_result(
            "/api/fs/get",
            {"path": path, "password": ""},
            "获取文件信息",
            f", 路径: {path}",
            log_error=log_error,
        )
        if result and result.get("code") == 200:
            return result.get("data")
        return None

    async def search_files(self, keyword: str, path: str = "/", per_page: int = 1000) -> Optional[List[Dict]]:
        """在指定路径下搜索文件"""
        result = await self._post_api_result(
            "/api/fs/search",
            {
                "parent": path,
                "keywords": keyword,
                "scope": 0,  # 0: 当前目录及子目录
                "page": 1,
                "per_page": per_page,
            },
            "搜索文件",
            f", 关键词: {keyword}, 路径: {path}",
        )
        if result and result.get("code") == 200:
            data = result.get("data")
            content = data.get("content") if isinstance(data, dict) else None
            return content if content is not None else []
        return []

    def _rewrite_public_url(self, raw_url: str) -> str:
        """Rewrite OpenList self-hosted /d/ or /p/ URLs to public_base_url when configured."""
        if not self.public_base_url or not raw_url:
            return raw_url
        if raw_url == self.base_url or raw_url.startswith((self.base_url + "/", self.base_url + "?")):
            return self.public_base_url + raw_url[len(self.base_url):]
        parsed_raw = urlparse(raw_url)
        parsed_base = urlparse(self.base_url)
        if (
            parsed_raw.path.startswith(("/d/", "/p/"))
            and parsed_raw.hostname in (parsed_base.hostname, "localhost", "127.0.0.1", "0.0.0.0")
        ):
            suffix = parsed_raw.path
            if parsed_raw.query:
                suffix = f"{suffix}?{parsed_raw.query}"
            return f"{self.public_base_url}{suffix}"
        return raw_url

    async def get_download_url(self, path: str, prefer_public: bool = True, file_info: Optional[Dict] = None) -> Optional[str]:
        """获取文件下载链接"""
        if file_info is None:
            file_info = await self.get_file_info(path)

        if file_info and not file_info.get("is_dir", True):
            raw_url = file_info.get("raw_url")
            if raw_url:
                return self._rewrite_public_url(raw_url) if prefer_public else raw_url

            sign = file_info.get("sign")
            base_url_to_use = self.public_base_url if prefer_public and self.public_base_url else self.base_url

            full_path = self._with_fixed_base_directory(path)
            encoded_url_path = quote(full_path.encode("utf-8"))

            if not sign:
                logger.warning(
                    f"无法为 {path} 获取签名，可能需要开启 '全部签名' 选项。返回无签名链接。"
                )
                return f"{base_url_to_use}/d{encoded_url_path}"

            return f"{base_url_to_use}/d{encoded_url_path}?sign={sign}"

        return None

    async def get_direct_download_link(self, path: str) -> Optional[Dict]:
        """通过认证 API 获取真实下载链接，供机器人后台下载使用。"""
        raw_path = self._with_fixed_base_directory(path)

        async def fallback_to_raw_url(reason: str) -> Optional[Dict]:
            logger.warning(
                f"获取真实下载链接失败，尝试 raw_url 兜底: {reason}, "
                f"路径: {path}, raw_path: {raw_path}"
            )
            file_info = await self.get_file_info(path)
            if file_info and not file_info.get("is_dir", True) and file_info.get("raw_url"):
                return {"url": file_info["raw_url"], "header": {}}
            return None

        result = await self._post_api_result(
            "/api/fs/link",
            {"path": raw_path},
            "获取真实下载链接",
            f", 路径: {path}, raw_path: {raw_path}",
        )
        if result is None:
            return await fallback_to_raw_url("请求失败")
        if result.get("code") == 200:
            data = result.get("data") or {}
            if data.get("url"):
                return data
            logger.error(f"获取真实下载链接失败 - 响应缺少 url: {result}, 路径: {path}, raw_path: {raw_path}")
            return await fallback_to_raw_url("响应缺少 url")
        return await fallback_to_raw_url(result.get("message", "接口返回错误"))

    async def upload_file(
        self, file_path: str, target_path: str, filename: str = None
    ) -> bool:
        """上传文件到Openlist"""
        try:
            if not os.path.exists(file_path):
                logger.error(f"文件不存在: {file_path}")
                return False

            if filename is None:
                filename = os.path.basename(file_path)

            file_size = os.path.getsize(file_path)
            logger.info(f"开始流式上传文件: {filename}, 大小: {file_size} bytes, 目标: {target_path}")
            payload = ProgressFilePayload(
                file_path,
                filename,
                self.transfer_config["upload_chunk_size"],
                self.transfer_config["upload_progress_step"],
                self.transfer_config["debug_transfer_logging"],
            )
            return await self._put_payload(payload, target_path, filename, f"local_file={file_path}")

        except Exception as e:
            logger.error(f"上传文件失败: {e}, 文件路径: {file_path}, 目标路径: {target_path}/{filename}", exc_info=True)
            return False

    async def upload_url_stream(
        self, source_url: str, target_path: str, filename: str, file_size: Optional[int] = None
    ) -> bool:
        """从 URL 读取文件并流式 PUT 到 OpenList，OpenList 不会收到源 URL。"""
        parsed_source = urlparse(source_url)
        source_host = parsed_source.hostname or "unknown"
        source_port = parsed_source.port or (443 if parsed_source.scheme == "https" else 80)

        try:
            logger.info(
                f"开始 URL 流式中转上传: {filename}, source={source_host}:{source_port}, "
                f"expected_size={file_size}, 目标: {target_path}"
            )
            if self.transfer_config["debug_transfer_logging"] and source_host != "unknown":
                try:
                    addrinfo = await asyncio.get_running_loop().getaddrinfo(
                        source_host, source_port, type=socket.SOCK_STREAM
                    )
                    resolved = sorted({f"{item[4][0]}:{item[4][1]}" for item in addrinfo})
                    logger.info(f"上游文件目标解析: {source_host}:{source_port} -> {', '.join(resolved)}")
                except Exception as e:
                    logger.warning(f"解析上游文件目标失败: {source_host}:{source_port}, err={e}")

            timeout = aiohttp.ClientTimeout(
                total=None,
                sock_connect=self.transfer_config["upstream_connect_timeout"],
                sock_read=self.transfer_config["upstream_read_timeout"],
            )
            async with self.session.get(
                source_url,
                headers={"Accept-Encoding": "identity"},
                timeout=timeout,
            ) as source_response:
                content_length = source_response.headers.get("Content-Length")
                content_type = source_response.headers.get("Content-Type")
                content_encoding = (source_response.headers.get("Content-Encoding") or "").strip().lower()
                has_content_encoding = bool(content_encoding and content_encoding != "identity")
                if self.transfer_config["debug_transfer_logging"]:
                    logger.info(
                        f"上游文件响应: HTTP {source_response.status}, source={source_host}, "
                        f"content_length={content_length}, content_type={content_type}"
                    )
                if source_response.status != 200:
                    error_text = await source_response.text()
                    logger.error(
                        f"上游文件获取失败: HTTP {source_response.status}, source={source_host}, "
                        f"响应内容: {error_text[:500]}"
                    )
                    return False

                if content_length and not has_content_encoding:
                    try:
                        upstream_size = int(content_length)
                        if file_size is None or (file_size == 0 and upstream_size > 0):
                            file_size = upstream_size
                        elif file_size != upstream_size:
                            logger.warning(
                                f"上游文件大小与事件大小不一致: {filename}, "
                                f"event_size={file_size}, upstream_content_length={upstream_size}"
                            )
                    except ValueError:
                        logger.warning(f"上游 Content-Length 无效: {content_length}")

                payload = ProgressStreamPayload(
                    source_response.content.iter_chunked(self.transfer_config["upload_chunk_size"]),
                    filename,
                    file_size,
                    self.transfer_config["upload_progress_step"],
                    self.transfer_config["debug_transfer_logging"],
                )
                return await self._put_payload(
                    payload,
                    target_path,
                    filename,
                    f"url_stream_source={source_host}, upstream_status={source_response.status}",
                )

        except Exception as e:
            logger.error(
                f"URL 流式中转上传失败: {e}, 文件: {filename}, source={source_host}, "
                f"目标路径: {target_path}/{filename}",
                exc_info=True,
            )
            return False

    async def download_url_to_file(
        self,
        source_url: str,
        file_path: str,
        filename: str,
        expected_size: Optional[int] = None,
    ) -> bool:
        """从 URL 下载到本地临时文件；下载完整后才原子替换到目标路径。"""
        parsed_source = urlparse(source_url)
        source_host = parsed_source.hostname or "unknown"
        source_port = parsed_source.port or (443 if parsed_source.scheme == "https" else 80)
        partial_path = f"{file_path}.part"

        try:
            if os.path.exists(partial_path):
                os.remove(partial_path)
            if os.path.exists(file_path):
                os.remove(file_path)

            logger.info(
                f"开始 URL 下载到本地临时文件: {filename}, source={source_host}:{source_port}, "
                f"expected_size={expected_size}, temp={file_path}"
            )
            timeout = aiohttp.ClientTimeout(
                total=None,
                sock_connect=self.transfer_config["upstream_connect_timeout"],
                sock_read=self.transfer_config["upstream_read_timeout"],
            )
            async with self.session.get(
                source_url,
                headers={"Accept-Encoding": "identity"},
                timeout=timeout,
            ) as source_response:
                content_length = source_response.headers.get("Content-Length")
                content_type = source_response.headers.get("Content-Type")
                content_encoding = (source_response.headers.get("Content-Encoding") or "").strip().lower()
                has_content_encoding = bool(content_encoding and content_encoding != "identity")
                if self.transfer_config["debug_transfer_logging"]:
                    logger.info(
                        f"上游文件本地下载响应: HTTP {source_response.status}, source={source_host}, "
                        f"content_length={content_length}, content_type={content_type}"
                    )
                if source_response.status != 200:
                    error_text = await source_response.text()
                    logger.error(
                        f"上游文件本地下载失败: HTTP {source_response.status}, source={source_host}, "
                        f"响应内容: {error_text[:500]}"
                    )
                    return False

                verify_size = expected_size
                if content_length and not has_content_encoding:
                    try:
                        upstream_size = int(content_length)
                        if verify_size is None or verify_size == 0:
                            verify_size = upstream_size
                        elif verify_size != upstream_size:
                            logger.warning(
                                f"上游文件大小与事件大小不一致: {filename}, "
                                f"event_size={verify_size}, upstream_content_length={upstream_size}"
                            )
                    except ValueError:
                        logger.warning(f"上游 Content-Length 无效: {content_length}")

                downloaded = 0
                last_logged = 0
                started_at = time.monotonic()
                with open(partial_path, "wb") as f:
                    async for chunk in source_response.content.iter_chunked(self.transfer_config["upload_chunk_size"]):
                        if not chunk:
                            continue
                        f.write(chunk)
                        downloaded += len(chunk)
                        if self.transfer_config["debug_transfer_logging"] and (
                            downloaded == len(chunk)
                            or downloaded - last_logged >= self.transfer_config["upload_progress_step"]
                            or (verify_size is not None and downloaded == verify_size)
                        ):
                            elapsed = max(time.monotonic() - started_at, 0.001)
                            speed = downloaded / 1024 / 1024 / elapsed
                            total = verify_size if verify_size is not None else "unknown"
                            logger.info(
                                f"本地下载进度: {filename} {downloaded}/{total} bytes "
                                f"speed={speed:.2f}MB/s"
                            )
                            last_logged = downloaded

                if verify_size is not None and verify_size > 0 and downloaded != verify_size:
                    logger.error(
                        f"本地下载大小不完整: {filename}, downloaded={downloaded}, expected={verify_size}"
                    )
                    return False

                os.replace(partial_path, file_path)
                elapsed = max(time.monotonic() - started_at, 0.001)
                logger.info(
                    f"URL 下载到本地完成: {filename}, size={downloaded}, "
                    f"elapsed={elapsed:.2f}s, temp={file_path}"
                )
                return True

        except Exception as e:
            logger.error(
                f"URL 下载到本地临时文件失败: {e}, 文件: {filename}, source={source_host}, temp={file_path}",
                exc_info=True,
            )
            return False
        finally:
            if os.path.exists(partial_path):
                try:
                    os.remove(partial_path)
                except OSError as e:
                    logger.warning(f"清理本地下载临时分片失败: {partial_path}, err={e}")

    async def _put_payload(
        self, payload: aiohttp.Payload, target_path: str, filename: str, source_desc: str = ""
    ) -> bool:
        """将任意 aiohttp payload PUT 到 OpenList。"""
        upload_url = f"{self.base_url}/api/fs/put"
        encoded_file_path = quote(f"{target_path.rstrip('/')}/{filename}", safe="/")
        headers = {"File-Path": encoded_file_path}

        if hasattr(self, "token") and self.token:
            headers["Authorization"] = self.token

        if self.transfer_config["debug_transfer_logging"]:
            logger.info(
                f"OpenList 上传参数: url={upload_url}, source={source_desc}, "
                f"content_length={payload.size}, file_path_header={encoded_file_path}, "
                f"auth={'yes' if headers.get('Authorization') else 'no'}"
            )

        timeout = aiohttp.ClientTimeout(
            total=None,
            sock_connect=self.transfer_config["openlist_connect_timeout"],
            sock_read=self.transfer_config["openlist_upload_response_timeout"],
        )
        if self.transfer_config["debug_transfer_logging"]:
            logger.info(f"发起 OpenList PUT 上传请求: {upload_url}")
        parsed_url = urlparse(upload_url)
        host = parsed_url.hostname
        port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
        if self.transfer_config["debug_transfer_logging"] and host:
            try:
                addrinfo = await asyncio.get_running_loop().getaddrinfo(
                    host, port, type=socket.SOCK_STREAM
                )
                resolved = sorted({f"{item[4][0]}:{item[4][1]}" for item in addrinfo})
                logger.info(f"OpenList 上传目标解析: {host}:{port} -> {', '.join(resolved)}")
            except Exception as e:
                logger.warning(f"解析 OpenList 上传目标失败: {host}:{port}, err={e}")

        for attempt in range(2):
            current_payload = (
                ProgressFilePayload(
                    payload.file_path,
                    payload._filename,
                    payload.chunk_size,
                    payload.progress_step,
                    payload.debug_logging,
                )
                if attempt > 0 and isinstance(payload, ProgressFilePayload)
                else payload
            )
            req_headers = {"File-Path": encoded_file_path}
            if getattr(self, "token", ""):
                req_headers["Authorization"] = self.token

            try:
                request_started_at = time.monotonic()
                async with self.session.put(
                    upload_url, data=current_payload, headers=req_headers, timeout=timeout
                ) as response:
                    request_elapsed = time.monotonic() - request_started_at
                    logger.info(
                        f"OpenList 上传响应: HTTP {response.status}, 文件: {filename}, "
                        f"elapsed={request_elapsed:.2f}s"
                    )
                    if response.status == 200:
                        result = await response.json()
                        if isinstance(result, dict) and result.get("code") == 200:
                            logger.info(f"流式上传完成: {filename} -> {target_path}")
                            return True
                        code_val = result.get("code") if isinstance(result, dict) else None
                        if code_val == 401:
                            self._invalidate_cached_token()
                            if attempt == 0 and await self._maybe_refresh_token_and_retry(200, 401):
                                if isinstance(payload, ProgressFilePayload):
                                    continue
                        logger.error(
                            f"上传失败，服务器返回错误 - code: {code_val}, "
                            f"message: {result.get('message', '未知错误') if isinstance(result, dict) else result}, "
                            f"完整响应: {result}"
                        )
                        return False

                    if response.status == 401:
                        self._invalidate_cached_token()
                        if attempt == 0 and await self._maybe_refresh_token_and_retry(401):
                            if isinstance(payload, ProgressFilePayload):
                                continue
                    error_text = await response.text()
                    logger.error(
                        f"上传失败 - HTTP状态: {response.status}, 响应内容: {error_text}, "
                        f"目标路径: {target_path}/{filename}"
                    )
                    return False
            except Exception as e:
                logger.error(
                    f"OpenList PUT 请求失败: {e}, 文件: {filename}, source={source_desc}, "
                    f"目标路径: {target_path}/{filename}",
                    exc_info=True,
                )
                return False
        return False

    async def mkdir(self, path: str, log_error: bool = True) -> bool:
        """在Openlist创建目录"""
        result = await self._post_api_result(
            "/api/fs/mkdir",
            {"path": path},
            "创建目录",
            f", 路径: {path}",
            ok_codes=(200, 405),
            log_error=log_error,
        )
        # 405 可能表示虚拟根/目录已存在
        if result and result.get("code") in (200, 405):
            return True
        if result and "exist" in str(result.get("message") or "").lower():
            return True
        return False

    async def ensure_dir(self, path: str) -> bool:
        """检查并创建缺失目录，避免对挂载点根目录或已存在目录盲目调用 mkdir。"""
        normalized = self._normalize_path(path)
        if normalized == "/":
            return True

        existing = await self.get_file_info(normalized, log_error=False)
        if existing:
            return bool(existing.get("is_dir", False))

        # 自底向上寻找最近一个已存在的父目录（例如挂载点 /夸克），避免从 / 开始盲调 mkdir
        parts = [part for part in normalized.strip("/").split("/") if part]
        prefixes = ["/" + "/".join(parts[: idx + 1]) for idx in range(len(parts))]

        first_missing_idx = 0
        for idx in range(len(prefixes) - 2, -1, -1):
            info = await self.get_file_info(prefixes[idx], log_error=False)
            if info:
                if not info.get("is_dir", False):
                    logger.error(f"目标父路径不是目录: {prefixes[idx]}")
                    return False
                first_missing_idx = idx + 1
                break

        for target in prefixes[first_missing_idx:]:
            if await self.mkdir(target, log_error=False):
                continue
            # 某些存储驱动对已存在或并发创建的目录返回 500，复核目录是否实际已存在
            recheck = await self.get_file_info(target, log_error=False)
            if recheck and recheck.get("is_dir", False):
                continue
            logger.error(f"创建目录失败: {target}")
            return False
        return True

    async def remove(self, dir_path: str, names: List[str]) -> bool:
        """删除文件或目录"""
        result = await self._post_api_result(
            "/api/fs/remove",
            {"dir": dir_path, "names": names},
            "删除",
            f", 目录: {dir_path}, 文件: {names}",
        )
        return bool(result and result.get("code") == 200)

    async def list_archive_contents(self, path: str, archive_path: str = "/") -> Optional[Dict]:
        """获取压缩包内的文件列表"""
        result = await self._post_api_result(
            "/api/fs/archive/list",
            {"path": path, "archive_path": archive_path},
            "获取压缩包列表",
            f", 路径: {path}",
        )
        if result and result.get("code") == 200:
            return result.get("data")
        return None
