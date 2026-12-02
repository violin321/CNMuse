import base64
import os
import re
import requests
from urllib.parse import parse_qsl, unquote, urlsplit
from typing import Optional, Dict, Any
from app.database import get_setting, log_event
from app.nfo import build_movie_nfo
from app.media_classification import mdc_parser_code

class CD2Client:
    def __init__(self):
        self.server_url = get_setting("cd2_server_url", "http://localhost:19798").rstrip("/")
        self.auth_type = get_setting("cd2_auth_type", "token")
        self.token = get_setting("cd2_token", "").strip()
        self.username = get_setting("cd2_username", "").strip()
        self.password = get_setting("cd2_password", "").strip()
        self.default_dest = get_setting("cd2_dest_folder", "/115/麻豆影视/{actor}")
        self.staging_template = get_setting("cd2_staging_folder", "").strip()

    def format_dest_folder(self, template: Optional[str] = None, actor: str = "", code: str = "", title: str = "") -> str:
        tmpl = template or self.default_dest or "/"
        clean_actor = re.sub(r'[\/:*?"<>|]', '_', actor or "未分类").strip()
        clean_code = re.sub(r'[\/:*?"<>|]', '_', code or "").strip()
        clean_title = re.sub(r'[\/:*?"<>|]', '_', title or "").strip()
        res = tmpl.replace("{actor}", clean_actor).replace("{code}", clean_code).replace("{title}", clean_title)
        res = re.sub(r"/+", "/", res).rstrip("/")
        return res

    @staticmethod
    def validate_staging_template(staging: str, final: str, require_code: bool = True) -> None:
        """Reject watcher overlap, path traversal, ambiguous folders and cross-mount moves."""
        staging = (staging or "").strip()
        if not staging:
            return
        final = (final or "").strip()
        if not final.startswith("/") or not staging.startswith("/"):
            raise ValueError("目标路径与暂存路径必须是 CD2 绝对路径")
        if require_code and "{code}" not in staging:
            raise ValueError("暂存路径须包含 {code}，避免不同影片共用目录")
        for path in (staging, final):
            if any(part in (".", "..") for part in path.split("/")) or "\\" in path or "\n" in path:
                raise ValueError("路径不能包含相对目录、反斜杠或换行")
            remaining = re.sub(r"\{(?:actor|code|title)\}", "", path)
            if "{" in remaining or "}" in remaining:
                raise ValueError("路径仅支持 {actor}、{code}、{title} 变量")
        if staging.split("/")[1] != final.split("/")[1]:
            raise ValueError("暂存区与目标目录必须位于同一个 CD2 网盘挂载")
        fixed = final.split("{", 1)[0]
        watch_root = fixed.rstrip("/") if "{" not in final or fixed.endswith("/") else fixed.rsplit("/", 1)[0]
        watch_root = watch_root.rstrip("/")
        if not watch_root or watch_root == "/" or watch_root == "/" + final.split("/")[1]:
            raise ValueError("目标路径必须有明确的媒体库目录，以保证暂存区不在监控范围内")
        stage_fixed = staging.split("{", 1)[0]
        stage_prefix = stage_fixed.rstrip("/") if stage_fixed.endswith("/") else stage_fixed.rsplit("/", 1)[0]
        if (stage_prefix == watch_root or stage_prefix.startswith(watch_root + "/")
                or watch_root.startswith(stage_prefix + "/")):
            raise ValueError("暂存区必须位于 MDC-NG 监控目录之外")

    def has_video_file(self, client, folder_path: str, minimum_bytes: int = 50 * 1024 * 1024):
        """检查目标网盘目录中是否存在满足大小阈值的视频文件"""
        video_exts = {'.mp4', '.mkv', '.ts', '.avi', '.wmv', '.mov', '.flv'}
        from clouddrive.proto import CloudDrive_pb2
        try:
            sub_res = client.GetSubFiles(CloudDrive_pb2.ListSubFileRequest(path=folder_path, forceRefresh=True))
            for reply in sub_res:
                for sf in reply.subFiles:
                    ext = ('.' + sf.name.split('.')[-1].lower()) if '.' in sf.name else ''
                    if ext in video_exts and sf.size > minimum_bytes:
                        return True, sf.name, sf.size
                    if sf.fileType == 0:
                        try:
                            sub_p = f"{folder_path}/{sf.name}"
                            inner_res = client.GetSubFiles(CloudDrive_pb2.ListSubFileRequest(path=sub_p, forceRefresh=True))
                            for in_reply in inner_res:
                                for in_sf in in_reply.subFiles:
                                    in_ext = ('.' + in_sf.name.split('.')[-1].lower()) if '.' in in_sf.name else ''
                                    if in_ext in video_exts and in_sf.size > minimum_bytes:
                                        return True, in_sf.name, in_sf.size
                        except Exception:
                            pass
        except Exception:
            pass
        return False, None, 0

    def ensure_folder_exists(self, client, folder_path: str):
        """
        递归检查并创建目录，确保 CD2 离线下载目标路径存在
        例如: /115open/媒体库/madouni/梓怡学妹/[tx4844] 吃醋的青梅竹马
        """
        parts = [p for p in folder_path.strip("/").split("/") if p]
        if not parts:
            return

        from clouddrive.proto import CloudDrive_pb2

        current_path = ""
        for part in parts:
            parent_path = current_path if current_path else "/"
            target_path = f"{current_path}/{part}"
            try:
                client.FindFileByPath(CloudDrive_pb2.FindFileByPathRequest(path=target_path))
            except Exception:
                try:
                    log_event("INFO", f"在 CD2 自动创建目录: {parent_path} -> {part}", "cd2")
                    client.CreateFolder(CloudDrive_pb2.CreateFolderRequest(
                        parentPath=parent_path,
                        folderName=part
                    ))
                except Exception as create_err:
                    try:
                        client.FindFileByPath(CloudDrive_pb2.FindFileByPathRequest(path=target_path))
                    except Exception:
                        log_event("WARNING", f"CD2 自动创建目录 [{target_path}] 失败: {create_err}", "cd2")
                        raise create_err
            current_path = target_path

    def inject_movie_nfo(self, client, target_folder: str, title: str = "", code: str = "", actor: str = "", cover_url: str = "", publish_time: str = "", category: str = "", detail_url: str = ""):
        """向目标网盘目录预注入 Emby/Kodi 标准的 movie.nfo 和 poster.jpg，解决内部文件名杂乱问题"""
        from clouddrive.proto import CloudDrive_pb2
        xml_content = build_movie_nfo(
            title=title,
            code=code,
            actor=actor,
            cover_url=cover_url,
            publish_time=publish_time,
            category=category,
        )
        nfo_bytes = xml_content.encode("utf-8")

        # 1. 尝试写入 movie.nfo
        try:
            c_res = client.CreateFile(CloudDrive_pb2.CreateFileRequest(parentPath=target_folder, fileName="movie.nfo"))
            client.WriteToFile(CloudDrive_pb2.WriteFileRequest(
                fileHandle=c_res.fileHandle,
                startPos=0,
                length=len(nfo_bytes),
                buffer=nfo_bytes,
                closeFile=True
            ))
            log_event("INFO", f"已在 CD2 自动预注入 Emby 刮削文件 movie.nfo: {target_folder}", "cd2")
        except Exception as e:
            log_event("DEBUG", f"预注入 movie.nfo 跳过: {e}", "cd2")




    def save_poster_assets(self, client, target_folder: str, cover_url: str, title: str = "", category: str = ""):
        """下载官方高清原图，保存为纯净无污染的 poster.jpg 和 fanart.jpg，不加任何人工粗糙角标"""
        if not cover_url:
            return False
        import requests
        from clouddrive.proto import CloudDrive_pb2

        try:
            resp = requests.get(cover_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
            if resp.status_code != 200:
                return False
            orig_bytes = resp.content

            # 1. 写入全景原图 fanart.jpg (背景大图)
            try:
                client.DeleteFile(CloudDrive_pb2.FileRequest(path=f"{target_folder}/fanart.jpg"))
            except Exception:
                pass
            c_fanart = client.CreateFile(CloudDrive_pb2.CreateFileRequest(parentPath=target_folder, fileName="fanart.jpg"))
            client.WriteToFile(CloudDrive_pb2.WriteFileRequest(
                fileHandle=c_fanart.fileHandle,
                startPos=0,
                length=len(orig_bytes),
                buffer=orig_bytes,
                closeFile=True
            ))

            # 2. 写入纯净原图 poster.jpg (保持原版高清质感，拒绝生硬的人工角标)
            try:
                client.DeleteFile(CloudDrive_pb2.FileRequest(path=f"{target_folder}/poster.jpg"))
            except Exception:
                pass
            c_poster = client.CreateFile(CloudDrive_pb2.CreateFileRequest(parentPath=target_folder, fileName="poster.jpg"))
            client.WriteToFile(CloudDrive_pb2.WriteFileRequest(
                fileHandle=c_poster.fileHandle,
                startPos=0,
                length=len(orig_bytes),
                buffer=orig_bytes,
                closeFile=True
            ))
            log_event("INFO", f"已保存官方高清纯净原图 poster.jpg 及 fanart.jpg: {target_folder}", "cd2")
            return True
        except Exception as e:
            log_event("DEBUG", f"保存海报资源异常: {e}", "cd2")
            return False

    def _get_grpc_client(self):
        """初始化 python-clouddrive2 客户端"""
        try:
            from clouddrive import CloudDriveClient
            client = CloudDriveClient(self.server_url)
            if self.auth_type == "token" and self.token:
                clean_token = self.token.replace("Bearer ", "").strip()
                client.metadata[:] = [("authorization", f"Bearer {clean_token}")]
            elif self.username and self.password:
                client.login(self.username, self.password)
            return client
        except Exception as e:
            raise RuntimeError(f"CloudDrive2 客户端初始化失败: {e}")

    @staticmethod
    def normalize_magnet_for_cd2(magnet: str) -> tuple[str, bool]:
        """Normalize valid BTIH magnets for CD2 without mutating stored source data."""
        original = str(magnet or "").strip()
        if not original.lower().startswith("magnet:"):
            return original, False

        try:
            query = urlsplit(original).query
            xt_value = next(
                (value for key, value in parse_qsl(query, keep_blank_values=True)
                 if key.lower() == "xt" and value.lower().startswith("urn:btih:")),
                "",
            )
        except (TypeError, ValueError):
            return original, False

        info_hash = xt_value.rsplit(":", 1)[-1].strip()
        normalized_hash = ""
        if re.fullmatch(r"[0-9A-Fa-f]{40}", info_hash):
            normalized_hash = info_hash.upper()
        elif re.fullmatch(r"[A-Z2-7a-z]{32}", info_hash):
            try:
                decoded = base64.b32decode(info_hash.upper(), casefold=True)
            except (ValueError, TypeError):
                return original, False
            if len(decoded) != 20:
                return original, False
            normalized_hash = decoded.hex().upper()
        else:
            return original, False

        normalized = f"magnet:?xt=urn:btih:{normalized_hash}"
        return normalized, normalized != original

    @staticmethod
    def normalize_download_link(link: str) -> str:
        """Validate one supported download link and return its submission form.

        ED2K file names may contain spaces and Unicode. The file identity is
        its MD4 hash plus byte size; a name or an optional source hint is not
        part of that identity. Keep hints in the submitted link, while checking
        the complete input so an appended second link cannot reach CD2.
        """
        if not isinstance(link, str):
            raise ValueError("请填写有效的 Magnet 或 ED2K 文件链接")
        value = link.strip()
        # Source magnets may carry a long tracker list. The entire bounded
        # input is validated, then only its 60-character BTIH form is sent.
        # ED2K retains the existing filename/options limit.
        limit = 16384 if value.lower().startswith('magnet:') else 4096
        if (not value or len(value) > limit
                or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in link)):
            raise ValueError("请填写单条有效且长度符合上限的 Magnet 或 ED2K 文件链接")
        decoded = unquote(value)
        if (any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in decoded)
                or len(re.findall(r"(?:ed2k://|magnet:)", decoded, flags=re.IGNORECASE)) != 1):
            raise ValueError("链接不能包含控制字符或多条下载地址")

        if value.lower().startswith("magnet:"):
            normalized, _ = CD2Client.normalize_magnet_for_cd2(value)
            # Source hrefs sometimes contain ordinary spaces in the optional
            # display name. Permit those only in dn's value; the submitted
            # form remains the exact BTIH link. Whitespace in the hash, keys,
            # trackers or another appended link must still fail closed.
            parts = urlsplit(value)
            unsafe_space = any(char.isspace() for char in value[:value.find('?')])
            for field in parts.query.split('&'):
                key, separator, parameter = field.partition('=')
                if any(char.isspace() for char in field):
                    unsafe_space |= (key.casefold() != 'dn' or not separator
                                     or any(char.isspace() and char != ' ' for char in parameter)
                                     or any(char.isspace() for char in key))
            if (unsafe_space or parts.fragment
                    or not re.fullmatch(r"magnet:\?xt=urn:btih:[0-9A-F]{40}", normalized)):
                raise ValueError("请填写带有效 BTIH 哈希的 Magnet 链接")
            return normalized

        fields = value.split("|")
        if (len(fields) < 6 or fields[0].lower() != "ed2k://"
                or fields[1].lower() != "file" or not unquote(fields[2]).strip()
                or not re.fullmatch(r"[0-9]+", fields[3])
                or not re.fullmatch(r"[0-9a-fA-F]{32}", fields[4])):
            raise ValueError("请填写有效的 ED2K 文件链接（文件名、正整数大小及 32 位哈希）")
        size = fields[3].lstrip("0")
        if not size:
            raise ValueError("ED2K 文件大小必须大于 0")

        # Standard file extensions precede the closing |/. Source lists may
        # follow it as |sources,...|/ (optionally with an expiry date).
        tail = fields[5:]
        try:
            ending = tail.index("/")
        except ValueError as exc:
            raise ValueError("ED2K 文件链接缺少结束标记 |/") from exc
        options, sources = tail[:ending], tail[ending + 1:]
        if any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*=.+", option) for option in options):
            raise ValueError("ED2K 文件链接的可选字段不完整")
        if sources and (len(sources) != 2 or sources[1] != "/"
                        or not re.fullmatch(r"sources(?:@[0-9]{8})?,[^|]+", sources[0], flags=re.IGNORECASE)):
            raise ValueError("ED2K 文件链接的来源字段或结束标记无效")
        return "|".join(["ed2k://", "file", fields[2], size, fields[4].upper(), *tail])

    @staticmethod
    def magnet_identity(magnet: str) -> str:
        """Return a stable resource identity for cross-number protection."""
        value = str(magnet or "").strip()
        if value.lower().startswith("ed2k:"):
            try:
                fields = CD2Client.normalize_download_link(magnet).split("|")
            except ValueError:
                return ""
            return f"ed2k:{fields[4].lower()}:{fields[3]}"
        normalized, _changed = CD2Client.normalize_magnet_for_cd2(magnet)
        return normalized.lower() if normalized.lower().startswith("magnet:") else ""

    @staticmethod
    def _rpc_error_info(exc: Exception):
        """Return a useful, redacted gRPC status instead of `_InactiveRpcError`."""
        code_name = ""
        details = ""
        try:
            code = exc.code() if callable(getattr(exc, "code", None)) else None
            code_name = getattr(code, "name", "") or str(code or "")
            if code_name.startswith("StatusCode."):
                code_name = code_name.split(".", 1)[1]
        except Exception:
            pass
        try:
            details = exc.details() if callable(getattr(exc, "details", None)) else ""
        except Exception:
            pass
        details = str(details or str(exc) or type(exc).__name__)
        details = re.sub(r"magnet:\?[^\s\"']+", "magnet:[已隐藏]", details, flags=re.IGNORECASE)
        # ED2K file names may include spaces, so a whitespace-bounded URI
        # pattern leaks names. Consume a complete file link first, preserving
        # any following error status, then redact malformed/incomplete links.
        details = re.sub(r"ed2k://[^\r\n]+?\|/(?:\|sources[^|\r\n]*\|/)?",
                         "ed2k:[已隐藏]", details, flags=re.IGNORECASE)
        details = re.sub(r"ed2k://[^\r\n]+", "ed2k:[已隐藏]", details, flags=re.IGNORECASE)
        details = re.sub(r"\s+", " ", details).strip()[:300]
        return code_name or type(exc).__name__, details

    @classmethod
    def _is_transient_rpc_error(cls, exc: Exception) -> bool:
        code_name, details = cls._rpc_error_info(exc)
        if code_name in {"UNAVAILABLE", "DEADLINE_EXCEEDED", "CANCELLED", "RESOURCE_EXHAUSTED"}:
            return True
        detail_lower = details.lower()
        return code_name == "INTERNAL" and any(marker in detail_lower for marker in (
            "incompletemessage", "sendrequest", "connection reset", "connection closed",
            "temporarily unavailable", "timed out", "timeout", "reqwest::error",
        ))

    @classmethod
    def _rpc_user_message(cls, exc: Exception) -> str:
        code_name, details = cls._rpc_error_info(exc)
        if code_name == "PERMISSION_DENIED" and "offline" in details.lower():
            return "CD2 Token 缺少「添加离线下载」权限，请在 CloudDrive2 重新授权或生成具备该权限的 Token"
        if code_name == "UNAUTHENTICATED":
            return "CD2 Token 已失效，请重新填写 Token 或账号密码"
        if code_name == "PERMISSION_DENIED":
            return "CD2 当前凭据缺少执行该操作的权限"
        if code_name in {"UNAVAILABLE", "DEADLINE_EXCEEDED", "CANCELLED", "RESOURCE_EXHAUSTED"}:
            return "CD2 gRPC 连接暂时不可用"
        if "10004" in details or "错误的链接" in details:
            return "CD2/115 拒绝了离线链接（10004 错误的链接）；已尝试规范化 BTIH / ED2K，请确认链接仍然有效且当前网盘支持该链接类型"
        if code_name == "INTERNAL" and cls._is_transient_rpc_error(exc):
            return "CD2 与 115 接口通信中断"
        if code_name == "NOT_FOUND":
            return f"CD2 目标目录不可访问：{details}"
        if code_name in {"INVALID_ARGUMENT", "FAILED_PRECONDITION"}:
            return f"CD2 拒绝离线任务：{details}"
        if code_name == "UNKNOWN":
            return f"CD2 返回结果无法确认：{details}"
        return f"CD2 请求异常 [{code_name}]：{details}"

    @classmethod
    def _offline_rejection_is_definite(cls, exc: Exception) -> bool:
        """Only a structured rejection or known invalid-link error releases an intent.

        A generic FileOperationResult failure can contain a lost upstream
        response. Its failure flag alone does not prove the cloud rejected the
        download before accepting it.
        """
        code_name, details = cls._rpc_error_info(exc)
        return (code_name in {"UNAUTHENTICATED", "PERMISSION_DENIED", "INVALID_ARGUMENT",
                              "FAILED_PRECONDITION", "NOT_FOUND", "UNIMPLEMENTED"}
                or "10004" in details or "错误的链接" in details)

    @classmethod
    def _offline_unknown_result(cls, exc: Exception, target_folder: str, stage: str) -> Dict[str, Any]:
        message = ("CD2 提交结果未确认；请先核查远端任务及文件，本地预留保护保留；"
                   + cls._rpc_user_message(exc))
        return {"success": False, "status": "pending", "submission_unknown": True,
                "submission_attempted": True, "transfer_outcome": "submission_unknown",
                "error": message, "message": message,
                "dest_folder": target_folder, "staging_folder": stage}

    def add_offline_task(self, magnet: str, actor: str = "", code: str = "", title: str = "", dest_folder: Optional[str] = None, cover_url: str = "", publish_time: str = "", category: str = "", detail_url: str = "", staging_override: Optional[str] = None, force_direct: bool = False, inject_nfo: bool = True, _supplement_member_id: Optional[int] = None) -> Dict[str, Any]:
        """Submit once; preserve the caller's intent when acceptance is unknown."""
        final_template = dest_folder or self.default_dest
        target_folder = self.format_dest_folder(final_template, actor=actor, code=code, title=title)
        stage_template = staging_override if staging_override is not None else ("" if force_direct else self.staging_template)
        stage = ""
        if stage_template and not str(code or "").strip():
            return {"success": False, "status": "failed", "error": "暂存任务须有明确影片番号",
                    "submission_rejected": True, "dest_folder": target_folder}
        if stage_template:
            try:
                self.validate_staging_template(stage_template, self.default_dest, require_code=staging_override is None)
                self.validate_staging_template(stage_template, final_template, require_code=staging_override is None)
                stage = self.format_dest_folder(stage_template, actor=actor, code=code, title=title)
                self.validate_staging_template(stage, target_folder, require_code=False)
                if stage == target_folder:
                    raise ValueError("暂存区不能与最终影片目录相同")
            except ValueError as exc:
                return {"success": False, "status": "failed", "error": str(exc),
                        "submission_rejected": True, "dest_folder": target_folder}
            if (get_setting("scheduler_enabled", "true").lower() != "true"
                    or get_setting("mdcng_enabled", "false").lower() != "true"
                    or get_setting("mdcng_auto_trigger", "true").lower() != "true"):
                return {"success": False, "status": "failed",
                        "submission_rejected": True,
                        "error": "暂存发布需要先启用定时调度与 MDC-NG 自动协同；未提交下载任务",
                        "dest_folder": target_folder, "staging_folder": stage}
        actual_folder = stage or target_folder

        # Keep legacy nonstandard BTIH resources usable, but never let a raw or
        # encoded control character or a second URL reach AddOfflineFiles.
        raw_link = magnet.strip() if isinstance(magnet, str) else ""
        decoded_link = unquote(raw_link)
        if (not raw_link or len(raw_link) > 4096
                or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in str(magnet) + decoded_link)
                or len(re.findall(r"(?:ed2k://|magnet:)", decoded_link, flags=re.IGNORECASE)) != 1):
            return {"success": False, "status": "failed", "error": "请填写不含控制字符的单条 Magnet 或 ED2K 文件链接",
                    "submission_rejected": True, "dest_folder": target_folder, "staging_folder": stage}
        if isinstance(magnet, str) and magnet.strip().lower().startswith("ed2k:"):
            try:
                submit_magnet = self.normalize_download_link(magnet)
            except ValueError as exc:
                return {"success": False, "status": "failed", "error": str(exc),
                        "submission_rejected": True, "dest_folder": target_folder, "staging_folder": stage}
            magnet_normalized = submit_magnet != magnet.strip()
        elif isinstance(magnet, str) and magnet.startswith("magnet:"):
            # Preserve legacy Magnet acceptance for existing queued resources.
            submit_magnet, magnet_normalized = self.normalize_magnet_for_cd2(magnet)
        else:
            return {"success": False, "status": "failed", "error": "无效的 Magnet 或 ED2K 文件链接",
                    "submission_rejected": True, "dest_folder": target_folder, "staging_folder": stage}
        from app.database import get_db
        with get_db() as conn:
            identity = self.magnet_identity(submit_magnet)
            if identity:
                for task in conn.execute("""SELECT video_code,magnet FROM download_tasks
                        WHERE video_code!=? AND status IN ('pending','queued','running','success','superseded')""", (code,)):
                    if self.magnet_identity(task['magnet']) == identity:
                        return {'success': False, 'status': 'failed', 'submission_rejected': True,
                                'duplicate': True, 'shared_resource': True,
                                'error': f"该资源已有 [{task['video_code']}] 的受保护转存记录，请先核查共享资源，未重复提交",
                                'dest_folder': target_folder, 'staging_folder': stage}
            protected = conn.execute("""SELECT m.id,m.staging_folder,v.code FROM supplement_members m
                JOIN supplement_batches b ON b.id=m.batch_id JOIN videos v ON v.id=b.video_id
                WHERE m.identity=? AND m.status IN ('pending','success','uncertain')""", (identity,)).fetchone()
            if protected and (protected['id'] != _supplement_member_id or protected['code'] != code or protected['staging_folder'] != stage):
                return {'success':False,'status':'failed','submission_rejected':True,
                        'error':'该资源已在补充资源流程中，请核查，未重复提交'}
            if _supplement_member_id is not None and not protected:
                return {'success':False,'status':'failed','submission_rejected':True,'error':'补充资源预留记录已变化'}
        if magnet_normalized:
            link_type = "ED2K" if submit_magnet.startswith("ed2k:") else "BTIH"
            log_event("INFO", f"CD2 提交前已规范化 {link_type}: {code or title or '未命名任务'}", "cd2")

        client = None
        submission_attempted = False
        try:
            client = self._get_grpc_client()
            # In staging mode fail closed: do not submit a torrent to an unverified path.
            if stage:
                self.ensure_folder_exists(client, actual_folder)
            else:
                try:
                    self.ensure_folder_exists(client, actual_folder)
                except Exception as folder_err:
                    log_event("WARNING", f"检查/创建 CD2 目标文件夹产生警告: {folder_err}", "cd2")
                # Legacy direct mode keeps its previous NFO behavior.
                if inject_nfo:
                    try:
                        self.inject_movie_nfo(client, actual_folder, title=title, code=code, actor=actor,
                                              cover_url=cover_url, publish_time=publish_time,
                                              category=category, detail_url=detail_url)
                    except Exception as nfo_err:
                        log_event("DEBUG", f"预注入 NFO 警告: {nfo_err}", "cd2")

            from clouddrive.proto import CloudDrive_pb2
            request = CloudDrive_pb2.AddOfflineFileRequest(urls=submit_magnet, toFolder=actual_folder)
            # Once the RPC starts, a timeout or transport failure cannot tell us
            # whether CD2/115 accepted it. Never replay this mutation internally.
            submission_attempted = True
            res = client.AddOfflineFiles(request)
            if res.success:
                log_event("INFO", f"CD2 已接收离线任务: {title} -> {actual_folder}", "cd2")
                return {"success": True, "status": "success", "transfer_outcome": "submitted",
                        "result_paths": list(res.resultFilePaths),
                        "dest_folder": target_folder, "staging_folder": stage, "error": None,
                        "message": "已提交 CD2 暂存区，待主视频规范后发布" if stage else "已成功推送到 CD2 离线转存"}
            err_msg = res.errorMessage or "未知错误"
            if "任务已存在" not in err_msg and "10008" not in err_msg:
                remote_error = RuntimeError(err_msg)
                _code, safe_details = self._rpc_error_info(remote_error)
                log_event("WARNING", f"CD2 推送返回失败: {safe_details}", "cd2")
                if not self._offline_rejection_is_definite(remote_error):
                    return self._offline_unknown_result(remote_error, target_folder, stage)
                user_error = (self._rpc_user_message(remote_error)
                              if "10004" in safe_details or "错误的链接" in safe_details else safe_details)
                return {"success": False, "status": "failed", "error": user_error, "submission_rejected": True,
                        "dest_folder": target_folder, "staging_folder": stage}
        except Exception as exc:
            err_msg = str(exc)
            code_name, details = self._rpc_error_info(exc)
            duplicate_error = ("任务已存在" in err_msg or "10008" in err_msg
                               or (code_name == "ALREADY_EXISTS" and "task" in details.lower()))
            if not submission_attempted or client is None or not duplicate_error:
                log_event("ERROR", f"CD2 提交失败 [{code_name}]: {details}", "cd2")
                if submission_attempted and not self._offline_rejection_is_definite(exc):
                    return self._offline_unknown_result(exc, target_folder, stage)
                return {"success": False, "status": "failed", "error": self._rpc_user_message(exc),
                        "submission_rejected": True, "submission_attempted": submission_attempted,
                        "dest_folder": target_folder, "staging_folder": stage}

        # 115 may reject a duplicate magnet. A real video in staging means it can
        # still be published; a video already at the final path means no new move.
        has_stage, _, _ = self.has_video_file(client, stage, minimum_bytes=100 * 1024 * 1024) if stage else (False, None, 0)
        has_final, final_name, _ = self.has_video_file(client, target_folder)
        if has_stage and has_final:
            log_event("WARNING", f"CD2 任务已存在且暂存区、媒体库均有视频: {title} ({code})", "cd2")
            message = "CD2 任务已存在，暂存区和媒体库均有视频；文件归属结果未确认，请人工核查，本地预留保护保留"
            return {"success": False, "status": "pending", "is_duplicate": True, "submission_unknown": True,
                    "transfer_outcome": "remote_existing_conflict",
                    "error": message, "message": message,
                    "dest_folder": target_folder, "staging_folder": stage}
        if has_stage:
            log_event("INFO", f"CD2 任务已存在，已检测到暂存视频: {title} ({code})", "cd2")
            return {"success": True, "status": "success", "is_duplicate": True,
                    "transfer_outcome": "remote_existing_staging",
                    "already_present": False, "staging_present": True,
                    "message": "115 离线任务已存在，暂存主视频已出现，等待规范发布",
                    "dest_folder": target_folder, "staging_folder": stage}
        if has_final:
            log_event("INFO", f"CD2 任务已存在，已检测到媒体库视频: {title} ({code})", "cd2")
            return {"success": True, "status": "success", "is_duplicate": True,
                    "transfer_outcome": "remote_existing_final",
                    "already_present": True, "message": f"影片此前已在媒体库目录 ({final_name})",
                    "dest_folder": target_folder, "staging_folder": stage}
        log_event("WARNING", f"115 离线任务已存在但当前目录无视频: {title} ({code})", "cd2")
        message = "115 离线任务已存在，但暂存区与目标目录都没有视频；落盘结果未确认，请先核查远端任务及文件，本地预留保护保留"
        return {"success": False, "status": "pending", "is_duplicate": True, "submission_unknown": True,
                "transfer_outcome": "remote_existing_missing",
                "already_present": False, "dest_folder": target_folder, "staging_folder": stage,
                "error": message, "message": message}

    def test_connection(self) -> Dict[str, Any]:
        """测试与 CloudDrive2 的连通性与认证"""
        if self.auth_type == "token" and not self.token:
            return {
                "connected": False,
                "authenticated": False,
                "message": "未检测到 CD2 Token。请在下方填入 API Token，或将认证方式切换为「账号密码登录」"
            }

        if self.auth_type == "user_pass" and (not self.username or not self.password):
            return {
                "connected": False,
                "authenticated": False,
                "message": "账号密码模式下，请填写 CD2 的用户名和登录密码"
            }

        try:
            client = self._get_grpc_client()
            from clouddrive.proto import CloudDrive_pb2
            root = client.FindFileByPath(CloudDrive_pb2.FindFileByPathRequest(path="/"))
            return {
                "connected": True,
                "authenticated": True,
                "message": f"连接成功，目录读取权限正常: {root.fullPathName or '/'}；离线任务添加权限将在实际提交时单独校验"
            }
        except Exception as e:
            err_str = str(e)
            if "UNAUTHENTICATED" in err_str:
                return {
                    "connected": True,
                    "authenticated": False,
                    "message": "已成功连通 CD2 服务器，但 Token 认证失败或已过期，请检查 Token 或账号密码"
                }
            return {
                "connected": False,
                "authenticated": False,
                "message": f"连接或认证异常: {err_str}"
            }


    @staticmethod
    def _logical_video_candidates(files):
        """Collapse strong-hash duplicate copies while preserving distinct videos."""
        groups = {}
        for item in files:
            path, _name, size, hashes = item
            key = ("hash", size, hashes) if hashes else ("path", path)
            groups.setdefault(key, []).append(item)

        logical = []
        duplicate_count = 0
        for grouped in groups.values():
            grouped.sort(key=lambda item: (
                bool(re.search(r"\(\d+\)(?=\.[^.]+$)", item[1])),
                item[0].count("/"), len(item[1]), item[1],
            ))
            logical.append(grouped[0])
            duplicate_count += len(grouped) - 1
        logical.sort(key=lambda item: (item[0].count("/"), item[1].lower(), item[0]))
        return logical, duplicate_count

    @staticmethod
    def _scan_main_video_candidates(client, root: str):
        """Return large video candidates and root names without mutating CD2."""
        from clouddrive.proto import CloudDrive_pb2

        root = root.rstrip("/")
        video_exts = {".mp4", ".mkv", ".ts", ".avi", ".wmv", ".mov", ".flv", ".m4v"}
        min_size = 100 * 1024 * 1024
        files = []
        root_names = set()
        # Offline torrents can contain thousands of tiny ad/preview files.
        # Count them for a safety bound but do not mistake the old 500-item
        # cutoff for multiple main videos. A movie may also be nested deeply.
        max_entries = 10_000
        max_depth = 5
        scanned = 0

        def scan(path: str, depth: int):
            nonlocal scanned
            for reply in client.GetSubFiles(CloudDrive_pb2.ListSubFileRequest(path=path, forceRefresh=True)):
                for item in reply.subFiles:
                    scanned += 1
                    if scanned > max_entries:
                        raise ValueError("目录条目超过安全扫描上限，需人工核查文件结构")
                    full_path = f"{path}/{item.name}"
                    if path == root:
                        root_names.add(item.name)
                    if item.fileType == 0:
                        if depth < max_depth:
                            scan(full_path, depth + 1)
                    elif os.path.splitext(item.name)[1].lower() in video_exts and item.size >= min_size:
                        hashes = tuple(sorted(
                            str(value).strip().upper()
                            for value in dict(getattr(item, "fileHashes", {}) or {}).values()
                            if str(value).strip()
                        ))
                        files.append((full_path, item.name, item.size, hashes))

        scan(root, 0)
        return files, root_names

    @staticmethod
    def _normalize_candidate_path(value: str) -> str:
        """Normalize one user-selected path without allowing path traversal."""
        candidate = str(value or "").strip().strip("/")
        if (
            not candidate
            or "\\" in candidate
            or "\x00" in candidate
            or any(part in {"", ".", ".."} for part in candidate.split("/"))
        ):
            raise ValueError("主视频候选路径无效，请重新加载候选列表")
        return candidate

    @staticmethod
    def _candidate_relative_path(root: str, full_path: str) -> str:
        prefix = root.rstrip("/") + "/"
        if not str(full_path).startswith(prefix):
            raise ValueError("主视频候选不在当前暂存目录内")
        return str(full_path)[len(prefix):]

    def inspect_main_video_candidates(self, source_folder: str, *, preserve_physical: bool = False) -> Dict[str, Any]:
        """Read logical video candidates from CD2 without changing any file."""
        root = str(source_folder or "").strip().rstrip("/")
        if not root or not root.startswith("/"):
            return {"success": False, "status": "ambiguous", "message": "缺少有效的 CD2 暂存目录"}
        try:
            client = self._get_grpc_client()
            files, _root_names = self._scan_main_video_candidates(client, root)
        except ValueError as exc:
            return {"success": False, "status": "ambiguous", "message": str(exc)}
        except Exception as exc:
            if "NOT_FOUND" in str(exc) or isinstance(exc, FileNotFoundError):
                return {"success": False, "status": "waiting", "message": "暂存目录尚不存在或离线下载尚未落盘"}
            return {"success": False, "status": "retry", "message": "CD2 候选目录读取失败"}

        logical_files, duplicate_candidates = self._logical_video_candidates(files)
        if preserve_physical:
            logical_files, duplicate_candidates = files, 0
        candidates = []
        for path, name, size, _hashes in logical_files:
            candidates.append({
                "path": self._candidate_relative_path(root, path),
                "name": name,
                "size": int(size),
            })
        return {
            "success": True,
            "status": "ready",
            "candidate_count": len(candidates),
            "duplicate_candidates": int(duplicate_candidates),
            "candidates": candidates,
        }

    def get_file_preview_url(self, file_path: str, *, use_public: bool = True) -> str:
        """Return a short-lived CD2 media URL without logging its signed token."""
        full_path = str(file_path or "").strip()
        if (
            not full_path.startswith("/")
            or "\\" in full_path
            or "\x00" in full_path
            or any(part in {".", ".."} for part in full_path.split("/"))
        ):
            raise ValueError("预览文件路径无效")

        public_url = str((get_setting("cd2_public_url", "") if use_public else "") or self.server_url).strip().rstrip("/")
        parsed = urlsplit(public_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("CD2 外网访问地址无效，请配置 http 或 https 地址")

        try:
            from clouddrive.proto import CloudDrive_pb2

            client = self._get_grpc_client()
            call = client.channel.unary_unary(
                "/clouddrive.CloudDriveFileSrv/GetDownloadUrlPath",
                request_serializer=CloudDrive_pb2.FileRequest.SerializeToString,
                response_deserializer=CloudDrive_pb2.StringResult.FromString,
            )
            result = call(
                CloudDrive_pb2.FileRequest(path=full_path),
                metadata=client.metadata,
                timeout=20,
            )
            raw_path = str(getattr(result, "result", "") or "").strip()
        except Exception as exc:
            code_name, details = self._rpc_error_info(exc)
            suffix = f" ({code_name}: {details})" if code_name or details else ""
            raise RuntimeError(f"CD2 未能生成临时播放地址{suffix}") from exc

        if not raw_path.startswith("/static/"):
            raise RuntimeError("CD2 返回了无法识别的临时播放地址")
        resolved_path = raw_path.replace("{SCHEME}", parsed.scheme).replace("{HOST}", parsed.netloc)
        return f"{parsed.scheme}://{parsed.netloc}{resolved_path}"

    def read_nfo_text(self, target_folder: str, max_bytes: int = 2 * 1024 * 1024) -> tuple[str | None, str | None]:
        """Read one movie NFO through CD2's signed download URL without mutation.

        Returns (text, path). Missing or temporarily inaccessible NFOs are
        represented by (None, None); callers must not treat that as success.
        """
        from clouddrive.proto import CloudDrive_pb2

        root = str(target_folder or "").strip().rstrip("/")
        if not root.startswith("/") or "\\" in root or any(part in {".", ".."} for part in root.split("/")):
            raise ValueError("NFO 核验目录无效")
        client = self._get_grpc_client()
        candidates = []
        for reply in client.GetSubFiles(CloudDrive_pb2.ListSubFileRequest(path=root, forceRefresh=True)):
            for item in reply.subFiles:
                name = str(item.name or "")
                if int(getattr(item, "fileType", 1)) != 0 and name.lower().endswith(".nfo"):
                    candidates.append((name.lower() == "movie.nfo", f"{root}/{name}", int(getattr(item, "size", 0) or 0)))
        if not candidates:
            return None, None
        _preferred, path, size = sorted(candidates, key=lambda item: (not item[0], item[1].lower()))[0]
        if size <= 0 or size > max_bytes:
            return None, None
        url = self.get_file_preview_url(path, use_public=False)
        try:
            with requests.get(url, timeout=(4, 15), allow_redirects=False, stream=True) as response:
                if response.status_code != 200:
                    return None, None
                chunks, total = [], 0
                for chunk in response.iter_content(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        return None, None
                    chunks.append(chunk)
        except requests.RequestException:
            return None, None
        try:
            return b"".join(chunks).decode("utf-8-sig"), path
        except UnicodeDecodeError:
            return None, None

    @staticmethod
    def _mdc_safe_stem(code: str) -> Optional[str]:
        """Code-only watcher filename proven for ordinary multi-letter numbers.

        Do not pad or guess short source IDs such as TX1/M70: MDC-NG can
        reject them or resolve a different work. Those require manual review.
        """
        match = re.fullmatch(r"([a-z]{2,12})-?(\d{2,8})(?:-(\d{1,3}))?", str(code or ""), re.I)
        if not match:
            return None
        prefix, digits, part = match.groups()
        return f"{prefix.upper()}-{digits}" + (f"-{part}" if part else "")

    @classmethod
    def _mdc_main_filename(cls, code: str, title: str, extension: str, *, code_only: bool = False) -> Optional[str]:
        if code_only or get_setting("mdcng_code_only_filename", "false").lower() == "true":
            stem = cls._mdc_safe_stem(code)
            return stem + extension.lower() if stem else None
        clean_code = re.sub(r'[\/:*?"<>|]', '_', mdc_parser_code(code)).strip()
        clean_title = re.sub(r'[\/:*?"<>|]', '_', title or "").strip()
        if not clean_code or not clean_title:
            return None
        return f"[{clean_code}] {clean_title}{extension.lower()}"

    def publish_staged_video(
        self,
        staging_folder: str,
        target_folder: str,
        code: str,
        title: str,
        selected_path: str | None = None,
    ) -> Dict[str, Any]:
        """Expose only a confirmed, normalized main video to the watcher.

        No trash removal, NFO injection, directory overwrite, or MDC API call.
        An interrupted move is reconciled by reading the final path on next poll.
        """
        from clouddrive.proto import CloudDrive_pb2
        try:
            self.validate_staging_template(staging_folder, self.default_dest, require_code=False)
            self.validate_staging_template(staging_folder, target_folder, require_code=False)
        except ValueError as exc:
            return {"success": False, "status": "ambiguous", "message": str(exc)}

        try:
            client = self._get_grpc_client()
        except Exception:
            return {"success": False, "status": "retry", "message": "CD2 连接失败", "mutation_attempted": False}

        def final_items():
            try:
                items = []
                for reply in client.GetSubFiles(CloudDrive_pb2.ListSubFileRequest(path=target_folder, forceRefresh=True)):
                    items.extend(reply.subFiles)
                return items
            except Exception as exc:
                if "NOT_FOUND" in str(exc) or isinstance(exc, FileNotFoundError):
                    return []
                raise

        try:
            existing = final_items()
        except Exception:
            return {"success": False, "status": "retry", "message": "目标目录读取失败", "mutation_attempted": False}
        media = [item for item in existing if item.fileType != 0 and item.size >= 100 * 1024 * 1024
                 and os.path.splitext(item.name)[1].lower() in {".mp4", ".mkv", ".ts", ".avi", ".wmv", ".mov", ".flv", ".m4v"}]
        if media:
            # The previous move may have succeeded just before a process crash.
            expected = self._mdc_main_filename(code, title, os.path.splitext(media[0].name)[1]) if len(media) == 1 else None
            if expected and len(media) == 1 and media[0].name == expected:
                # During a manual single-video resolution, the unselected files
                # intentionally stay in staging. A normalized final file is
                # therefore sufficient proof that an interrupted move completed.
                if selected_path is None and self.has_video_file(client, staging_folder)[0]:
                    return {"success": False, "status": "ambiguous", "message": "暂存区与目标目录都有主视频，未重复发布"}
                return {"success": True, "status": "ready", "main_video": media[0].name,
                        "size": media[0].size, "dest_folder": target_folder}
            return {"success": False, "status": "ambiguous", "message": "目标目录已有其他视频，未覆盖"}
        if existing:
            return {"success": False, "status": "ambiguous", "message": "目标目录非空，未自动发布"}

        prepared = self.prepare_main_video_for_mdc(staging_folder, code, title, selected_path=selected_path)
        if not prepared.get("success"):
            return prepared
        name = prepared["main_video"]
        try:
            self.ensure_folder_exists(client, target_folder)
            if final_items():
                return {"success": False, "status": "ambiguous", "message": "目标目录已被占用，未覆盖"}
            client.MoveFile(CloudDrive_pb2.MoveFileRequest(
                theFilePaths=[f"{staging_folder.rstrip('/')}/{name}"], destPath=target_folder
            ))
            for item in final_items():
                if item.fileType != 0 and item.name == name and item.size == prepared["size"]:
                    return {"success": True, "status": "ready", "main_video": name,
                            "size": item.size, "dest_folder": target_folder,
                            "duplicate_candidates": int(prepared.get("duplicate_candidates") or 0)}
        except Exception:
            pass
        return {"success": False, "status": "retry", "message": "发布后尚未读回规范主视频，稍后复核"}

    @staticmethod
    def _part_letter(index: int) -> str:
        """Return spreadsheet-style letters so templates also work past part Z."""
        letters = ""
        value = int(index)
        while value > 0:
            value, remainder = divmod(value - 1, 26)
            letters = chr(65 + remainder) + letters
        return letters or "A"

    @classmethod
    def _format_part_suffix(cls, template: str, index: int) -> str:
        value = str(template or "-cd{part}").strip()
        if not value or any(char in value for char in ("/", "\\", "\n", "\r", "\x00")):
            raise ValueError("MDC-NG 分集后缀模板无效")
        tokens = set(re.findall(r"\{([^{}]+)\}", value))
        if not tokens or not tokens.issubset({"part", "part_letter"}):
            raise ValueError("MDC-NG 分集后缀仅支持 {part}、{part_letter}")
        rendered = value.replace("{part}", str(index)).replace("{part_letter}", cls._part_letter(index))
        if "{" in rendered or "}" in rendered:
            raise ValueError("MDC-NG 分集后缀包含无效占位符")
        return rendered

    def publish_staged_parts(
        self,
        staging_folder: str,
        target_folder: str,
        code: str,
        title: str,
        selected_paths: list[str],
        part_suffix_template: str = "-cd{part}",
        *, strict_selection: bool = False,
    ) -> Dict[str, Any]:
        """Publish confirmed parts as one directory so MDC-NG sees a complete set.

        Selected files are first normalized inside a deterministic sibling folder
        outside the watcher.  Only after every part is present is that whole folder
        moved into the monitored destination.  Unselected torrent files stay in the
        original staging folder and nothing is deleted.
        """
        from clouddrive.proto import CloudDrive_pb2

        try:
            self.validate_staging_template(staging_folder, self.default_dest, require_code=False)
            self.validate_staging_template(staging_folder, target_folder, require_code=False)
        except ValueError as exc:
            return {"success": False, "status": "ambiguous", "message": str(exc)}

        normalized_paths = []
        try:
            for raw_path in list(selected_paths or []):
                path = self._normalize_candidate_path(raw_path)
                if path not in normalized_paths:
                    normalized_paths.append(path)
        except ValueError as exc:
            return {"success": False, "status": "ambiguous", "reason": "invalid_candidate", "message": str(exc)}
        if len(normalized_paths) < 2 or len(normalized_paths) > 50:
            return {"success": False, "status": "ambiguous", "message": "分集发布须选择 2–50 个视频并确认顺序"}

        clean_code = re.sub(r'[\/:*?"<>|]', '_', mdc_parser_code(code)).strip()
        clean_title = re.sub(r'[\/:*?"<>|]', '_', title or "").strip()
        if not clean_code or not clean_title:
            return {"success": False, "status": "ambiguous", "message": "番号或标题缺失，未发布分集"}

        video_exts = {".mp4", ".mkv", ".ts", ".avi", ".wmv", ".mov", ".flv", ".m4v"}
        expected = []
        try:
            for index, relative_path in enumerate(normalized_paths, 1):
                extension = os.path.splitext(relative_path)[1].lower()
                if extension not in video_exts:
                    raise ValueError("分集候选包含不支持的视频类型")
                suffix = self._format_part_suffix(part_suffix_template, index)
                expected.append({
                    "path": relative_path,
                    "basename": relative_path.rsplit("/", 1)[-1],
                    # Match MDC-NG v1.36.0's built-in “多CD分集” convention
                    # exactly (for example ABP-998-cd1.mp4).  Keep the human
                    # title in the containing folder, not in the parser-facing
                    # filename, so part detection stays deterministic.
                    "name": f"{clean_code.upper()}{suffix}{extension}",
                })
        except ValueError as exc:
            return {"success": False, "status": "ambiguous", "message": str(exc)}
        expected_names = [item["name"] for item in expected]
        if len(set(expected_names)) != len(expected_names):
            return {"success": False, "status": "ambiguous", "message": "分集后缀模板会生成重复文件名，未发布"}

        source = str(staging_folder or "").strip().rstrip("/")
        target = str(target_folder or "").strip().rstrip("/")
        source_parent, source_name = source.rsplit("/", 1)
        target_parent, target_name = target.rsplit("/", 1)
        temp_name = f"{source_name}.cnmuse-parts"
        temp_folder = f"{source_parent}/{temp_name}"
        intermediate = f"{target_parent}/{temp_name}"

        try:
            client = self._get_grpc_client()
        except Exception:
            return {"success": False, "status": "retry", "message": "CD2 连接失败"}

        def list_items(path: str):
            try:
                items = []
                for reply in client.GetSubFiles(CloudDrive_pb2.ListSubFileRequest(path=path, forceRefresh=True)):
                    items.extend(reply.subFiles)
                return True, items
            except Exception as exc:
                if "NOT_FOUND" in str(exc) or isinstance(exc, FileNotFoundError):
                    return False, []
                raise

        def direct_media(items):
            return [item for item in items if item.fileType != 0 and item.size >= 100 * 1024 * 1024
                    and os.path.splitext(item.name)[1].lower() in video_exts]

        def completed(path: str):
            exists, items = list_items(path)
            names = [item.name for item in direct_media(items)]
            return exists and len(names) == len(expected_names) and set(names) == set(expected_names), exists, items

        try:
            is_complete, target_exists, target_items = completed(target)
        except Exception:
            return {"success": False, "status": "retry", "message": "分集目标目录读取失败"}
        if target_exists:
            if is_complete:
                return {
                    "success": True, "status": "ready", "multipart": True,
                    "part_count": len(expected_names), "parts": expected_names,
                    "dest_folder": target, "reconciled": True,
                }
            return {"success": False, "status": "ambiguous", "message": "分集目标目录已存在且内容不完整，未覆盖"}

        # A crash can happen after the prepared folder moved beside the target
        # but before its final rename. Resume from that deterministic location.
        working_folder = temp_folder
        if intermediate != temp_folder:
            try:
                intermediate_exists, _ = list_items(intermediate)
            except Exception:
                return {"success": False, "status": "retry", "message": "分集发布中间目录读取失败"}
            if intermediate_exists:
                working_folder = intermediate

        try:
            working_exists, working_items = list_items(working_folder)
            if not working_exists:
                self.ensure_folder_exists(client, working_folder)
                working_exists, working_items = list_items(working_folder)
            if not working_exists:
                return {"success": False, "status": "retry", "message": "分集准备目录尚未创建完成"}
        except Exception:
            return {"success": False, "status": "retry", "message": "分集准备目录创建或读取失败"}

        expected_name_set = set(expected_names)
        working_media = direct_media(working_items)
        allowed_old_names = {item["basename"] for item in expected}
        unexpected = [item.name for item in working_media if item.name not in expected_name_set and item.name not in allowed_old_names]
        if unexpected:
            return {"success": False, "status": "ambiguous", "message": "分集准备目录存在未知视频，未覆盖"}

        try:
            source_files, _root_names = self._scan_main_video_candidates(client, source)
            logical_files, duplicate_candidates = self._logical_video_candidates(source_files)
        except Exception as exc:
            if "NOT_FOUND" in str(exc) or isinstance(exc, FileNotFoundError):
                source_files = []
                logical_files, duplicate_candidates = [], 0
            else:
                return {"success": False, "status": "retry", "message": "分集候选目录读取失败"}
        source_by_path = {self._candidate_relative_path(source, item[0]): item for item in source_files}

        # Resolve every requested part before mutating anything. Fallbacks only
        # cover our own interrupted move/rename states and must be unique.
        plans = []
        used_sources = set()
        current_working_names = {item.name for item in working_media}
        for item in expected:
            if item["name"] in current_working_names:
                plans.append((item, None, "done"))
                continue
            old_matches = [entry for entry in working_media if entry.name == item["basename"]]
            working_source = f"{working_folder}/{item['basename']}"
            if len(old_matches) == 1 and working_source not in used_sources:
                used_sources.add(working_source)
                plans.append((item, working_source, "rename"))
                continue
            candidate = source_by_path.get(item["path"])
            if candidate is None and not strict_selection:
                basename_matches = [entry for entry in logical_files if entry[1] == item["basename"]]
                if len(basename_matches) == 1:
                    candidate = basename_matches[0]
            if candidate is None or candidate[0] in used_sources:
                return {
                    "success": False, "status": "ambiguous", "reason": "candidate_changed",
                    "message": "分集候选已不存在或目录内容发生变化，请重新加载后确认",
                }
            used_sources.add(candidate[0])
            plans.append((item, candidate[0], "move"))

        for item, source_path, operation in plans:
            if operation == "done":
                continue
            try:
                if operation == "move":
                    client.MoveFile(CloudDrive_pb2.MoveFileRequest(
                        theFilePaths=[source_path], destPath=working_folder
                    ))
                    source_path = f"{working_folder}/{source_path.rsplit('/', 1)[-1]}"
                if source_path.rsplit("/", 1)[-1] != item["name"]:
                    client.RenameFile(CloudDrive_pb2.RenameFileRequest(
                        theFilePath=source_path, newName=item["name"]
                    ))
            except Exception:
                return {"success": False, "status": "retry", "message": "分集文件移动或改名状态未确认，请稍后重试"}

        try:
            prepared, _exists, _items = completed(working_folder)
        except Exception:
            prepared = False
        if not prepared:
            return {"success": False, "status": "retry", "message": "分集准备完成后尚未读回全部文件"}

        try:
            self.ensure_folder_exists(client, target_parent)
            if working_folder.rsplit("/", 1)[0] != target_parent:
                client.MoveFile(CloudDrive_pb2.MoveFileRequest(
                    theFilePaths=[working_folder], destPath=target_parent
                ))
                working_folder = intermediate
            if working_folder.rsplit("/", 1)[-1] != target_name:
                client.RenameFile(CloudDrive_pb2.RenameFileRequest(
                    theFilePath=working_folder, newName=target_name
                ))
        except Exception:
            return {"success": False, "status": "retry", "message": "分集目录发布状态未确认，请稍后重试"}

        try:
            is_complete, _target_exists, _target_items = completed(target)
        except Exception:
            is_complete = False
        if not is_complete:
            return {"success": False, "status": "retry", "message": "发布后尚未读回完整分集目录"}
        return {
            "success": True, "status": "ready", "multipart": True,
            "part_count": len(expected_names), "parts": expected_names,
            "duplicate_candidates": int(duplicate_candidates), "dest_folder": target,
        }

    def prepare_main_video_for_mdc(
        self,
        target_folder: str,
        code: str,
        title: str,
        selected_path: str | None = None,
        *,
        code_only_filename: bool = False,
        require_single_candidate: bool = False,
        expected_size: int | None = None,
    ) -> Dict[str, Any]:
        """Only move/rename one confirmed main video; never delete torrent contents.

        CD2 accepting an offline task is not evidence of a finished media file.
        Ambiguous multi-part torrents require manual selection rather than guessing.
        """
        from clouddrive.proto import CloudDrive_pb2

        try:
            client = self._get_grpc_client()
        except Exception:
            return {"success": False, "status": "retry", "message": "CD2 连接失败", "mutation_attempted": False}
        root = target_folder.rstrip("/")
        try:
            files, root_names = self._scan_main_video_candidates(client, root)
        except ValueError as exc:
            return {"success": False, "status": "ambiguous", "reason": "too_many_files", "message": str(exc)}
        except Exception as exc:
            # A missing CD2 folder is normal while offline download runs; auth/IO
            # failures must not be silently treated as a successful poll.
            if "NOT_FOUND" in str(exc) or isinstance(exc, FileNotFoundError):
                return {"success": False, "status": "waiting", "message": "目标目录尚不存在，等待主视频"}
            return {"success": False, "status": "retry", "message": f"CD2 目录读取失败: {type(exc).__name__}", "mutation_attempted": False}

        if not files:
            return {"success": False, "status": "waiting", "message": "尚未检测到大于 100 MiB 的视频文件"}

        logical_files, duplicate_candidates = self._logical_video_candidates(files)
        if require_single_candidate and (len(logical_files) != 1 or duplicate_candidates):
            return {"success": False, "status": "ambiguous",
                    "reason": "candidate_changed", "message": "主视频候选数发生变化，未修改文件"}
        if duplicate_candidates:
            selected_names = "、".join(item[1] for item in logical_files[:3])
            log_event(
                "INFO",
                f"[{code}] 已合并 {duplicate_candidates} 个哈希一致的重复视频副本；保留候选 [{selected_names}]",
                "mdcng",
            )
        selected_candidate = None
        normalized_selection = None
        if selected_path is not None:
            try:
                normalized_selection = self._normalize_candidate_path(selected_path)
            except ValueError as exc:
                return {
                    "success": False, "status": "ambiguous",
                    "reason": "invalid_candidate", "message": str(exc),
                }
            for item in files:
                if self._candidate_relative_path(root, item[0]) == normalized_selection:
                    selected_candidate = item
                    break

            # Reconcile an interrupted run that already moved/renamed the chosen
            # file to the staging root but stopped before publishing it.
            if selected_candidate is None:
                normalized_files = [
                    item for item in logical_files
                    if item[0].rsplit("/", 1)[0] == root
                    and item[1] == self._mdc_main_filename(code, title, os.path.splitext(item[1])[1], code_only=code_only_filename)
                ]
                if len(normalized_files) == 1:
                    selected_candidate = normalized_files[0]
            if selected_candidate is None:
                return {
                    "success": False,
                    "status": "ambiguous",
                    "reason": "candidate_changed",
                    "candidate_count": len(logical_files),
                    "message": "所选主视频已不存在或候选列表已变化，请重新确认",
                }
        elif len(logical_files) > 1:
            return {
                "success": False,
                "status": "ambiguous",
                "reason": "multiple_main_videos",
                "candidate_count": len(logical_files),
                "candidate_names": [item[1] for item in logical_files[:20]],
                "duplicate_candidates": duplicate_candidates,
                "message": f"检测到 {len(logical_files)} 个不同的主视频，等待确认是单片、分集还是合集；未自动发布",
            }

        source, old_name, size, _hashes = selected_candidate or logical_files[0]
        if expected_size is not None and size != expected_size:
            return {"success": False, "status": "ambiguous",
                    "reason": "candidate_changed", "message": "主视频大小发生变化，未修改文件"}
        new_name = self._mdc_main_filename(code, title, os.path.splitext(old_name)[1], code_only=code_only_filename)
        if not new_name:
            return {"success": False, "status": "ambiguous", "message": "番号不满足 MDC-NG 安全命名要求，未修改文件；请人工核验来源"}
        destination = f"{root}/{new_name}"

        if source == destination:
            return {"success": True, "status": "ready", "main_video": new_name, "size": size,
                    "duplicate_candidates": duplicate_candidates}
        if new_name in root_names:
            return {"success": False, "status": "ambiguous", "message": "目标目录存在同名文件，未覆盖"}

        # Some torrents wrap a video in a *directory* with exactly the video
        # name (e.g. title.mp4/title.mp4). Moving the file before renaming would
        # collide with that directory. Rename inside the wrapper first, then
        # move the distinct normalized name; never replace an existing target.
        nested = source.rsplit("/", 1)[0] != root
        rename_before_move = nested and old_name in root_names
        if rename_before_move:
            if old_name == new_name:
                return {"success": False, "status": "ambiguous", "message": "目标目录存在同名文件，未覆盖"}
            try:
                client.RenameFile(CloudDrive_pb2.RenameFileRequest(theFilePath=source, newName=new_name))
            except Exception:
                return {"success": False, "status": "retry", "message": "重命名主视频失败，稍后复核"}
            source = f"{source.rsplit('/', 1)[0]}/{new_name}"

        # Move and rename are deliberately separate so an interrupted attempt
        # can be reconciled on the next poll. No source or target is deleted.
        if nested:
            try:
                client.MoveFile(CloudDrive_pb2.MoveFileRequest(theFilePaths=[source], destPath=root))
            except Exception:
                return {"success": False, "status": "retry", "message": "移动主视频失败，稍后复核"}
            source = f"{root}/{new_name if rename_before_move else old_name}"
        if not rename_before_move and old_name != new_name:
            try:
                client.RenameFile(CloudDrive_pb2.RenameFileRequest(theFilePath=source, newName=new_name))
            except Exception:
                return {"success": False, "status": "retry", "message": "重命名主视频失败，稍后复核"}

        try:
            for reply in client.GetSubFiles(CloudDrive_pb2.ListSubFileRequest(path=root, forceRefresh=True)):
                for item in reply.subFiles:
                    if item.fileType != 0 and item.name == new_name and item.size == size:
                        return {"success": True, "status": "ready", "main_video": new_name, "size": size,
                                "duplicate_candidates": duplicate_candidates}
        except Exception:
            pass
        return {"success": False, "status": "retry", "message": "移动/改名后尚未读回目标文件，稍后复核"}

    def archive_existing_collection(self, source_folder: str, target_folder: str) -> Dict[str, Any]:
        """Move an already-downloaded multi-video folder outside the MDC watch tree.

        The operation is fail-closed and idempotent: it never overwrites a target,
        never resubmits the Magnet, and accepts completion only after reading back
        at least two distinct logical video candidates from the archive target.
        """
        from clouddrive.proto import CloudDrive_pb2

        source = str(source_folder or "").strip().rstrip("/")
        target = str(target_folder or "").strip().rstrip("/")
        if not source or not target:
            return {"success": False, "status": "ambiguous", "message": "缺少现有目录或合集归档目录"}
        try:
            self.validate_staging_template(target, self.default_dest, require_code=False)
            self.validate_staging_template(source, target, require_code=False)
        except ValueError as exc:
            return {"success": False, "status": "ambiguous", "message": str(exc)}

        try:
            client = self._get_grpc_client()
        except Exception:
            return {"success": False, "status": "retry", "message": "CD2 连接失败"}

        def inspect(path: str):
            try:
                files, _root_names = self._scan_main_video_candidates(client, path)
                logical, duplicates = self._logical_video_candidates(files)
                return {"exists": True, "logical": logical, "duplicates": duplicates}
            except Exception as exc:
                if "NOT_FOUND" in str(exc) or isinstance(exc, FileNotFoundError):
                    return {"exists": False, "logical": [], "duplicates": 0}
                raise

        try:
            target_state = inspect(target)
            source_state = inspect(source)
        except Exception:
            return {"success": False, "status": "retry", "message": "合集归档目录或现有下载目录读取失败"}

        # An existing target is only accepted as an interrupted-operation
        # reconciliation when the original source is gone. If both exist, fail
        # closed: the archive path may contain unrelated content and must never
        # be overwritten or silently claimed.
        if target_state["exists"]:
            if source != target and source_state["exists"]:
                return {"success": False, "status": "ambiguous", "message": "合集归档目标已存在，未覆盖现有目录"}
            if len(target_state["logical"]) >= 2:
                return {
                    "success": True,
                    "status": "archived",
                    "candidate_count": len(target_state["logical"]),
                    "duplicate_candidates": target_state["duplicates"],
                    "dest_folder": target,
                    "reconciled": True,
                }
            return {"success": False, "status": "ambiguous", "message": "合集归档目标已存在且内容不完整，未覆盖"}

        target_parent, target_name = target.rsplit("/", 1)
        source_parent, source_name = source.rsplit("/", 1)
        intermediate = f"{target_parent}/{source_name}"
        try:
            if not source_state["exists"] and intermediate != target:
                intermediate_state = inspect(intermediate)
                if intermediate_state["exists"]:
                    source = intermediate
                    source_parent = target_parent
                    source_name = source.rsplit("/", 1)[1]
                    source_state = intermediate_state
        except Exception:
            return {"success": False, "status": "retry", "message": "现有下载目录读取失败"}

        if not source_state["exists"]:
            return {"success": False, "status": "waiting", "message": "尚未找到可归档的现有下载目录"}
        candidate_count = len(source_state["logical"])
        if candidate_count < 2:
            return {"success": False, "status": "ambiguous", "message": "现有目录不足两个不同主视频，未按合集移动"}

        try:
            self.ensure_folder_exists(client, target_parent)
            if source_parent != target_parent:
                client.MoveFile(CloudDrive_pb2.MoveFileRequest(theFilePaths=[source], destPath=target_parent))
                source = f"{target_parent}/{source_name}"
            if source_name != target_name:
                client.RenameFile(CloudDrive_pb2.RenameFileRequest(theFilePath=source, newName=target_name))
        except Exception:
            return {"success": False, "status": "retry", "message": "合集目录移动状态未确认，请核查后重试"}

        try:
            archived = inspect(target)
        except Exception:
            return {"success": False, "status": "retry", "message": "移动后尚未读回合集归档目录"}
        if archived["exists"] and len(archived["logical"]) >= 2:
            return {
                "success": True,
                "status": "archived",
                "candidate_count": len(archived["logical"]),
                "duplicate_candidates": archived["duplicates"],
                "dest_folder": target,
            }
        return {"success": False, "status": "retry", "message": "移动后尚未确认合集归档目录，稍后复核"}

    def clean_and_organize_folder(self, target_folder: str, code: str = "", title: str = "", cover_url: str = "", actor: str = "", publish_time: str = "", category: str = "", detail_url: str = "") -> Dict[str, Any]:
        """
        全自动洗版与整理影片目录（解决 115 离线下载内部乱码子目录及广告垃圾问题）：
        1. 递归扫描目录下所有文件与文件夹
        2. 删除 .url, .txt, .html, .apk, .zip, .rar, .chm, .mht, 广告 gif, 二维码等垃圾引流文件
        3. 删除小于 50MB 的引流短视频
        4. 将主视频（体积最大且 >100MB）移出到根目录并规范命名为: [{code}] {title}.{ext}
        5. 一键清理包含垃圾的空子文件夹
        6. 确保根目录下生成 Emby 标准的 movie.nfo 与高清 poster.jpg
        """
        client = self._get_grpc_client()
        from clouddrive.proto import CloudDrive_pb2

        def scan_dir(p):
            files = []
            dirs = []
            try:
                sub_res = client.GetSubFiles(CloudDrive_pb2.ListSubFileRequest(path=p, forceRefresh=True))
                for reply in sub_res:
                    for sf in reply.subFiles:
                        full_p = f"{p}/{sf.name}"
                        if sf.fileType == 0:
                            dirs.append(full_p)
                            sub_f, sub_d = scan_dir(full_p)
                            files.extend(sub_f)
                            dirs.extend(sub_d)
                        else:
                            files.append((full_p, sf.name, sf.size))
            except Exception as e:
                log_event("DEBUG", f"扫描子路径 [{p}] 异常: {e}", "cd2")
            return files, dirs

        all_files, all_dirs = scan_dir(target_folder)
        if not all_files and not all_dirs:
            return {"success": False, "error": f"目标目录为空或未找到文件: {target_folder}"}

        junk_exts = {".txt", ".url", ".html", ".htm", ".apk", ".zip", ".rar", ".7z", ".gif", ".mht", ".chm"}
        video_exts = {".mp4", ".mkv", ".ts", ".avi", ".wmv", ".mov", ".flv", ".m4v"}

        deleted_junk = []
        video_candidates = []

        for fpath, fname, fsize in all_files:
            ext = ("." + fname.split(".")[-1].lower()) if "." in fname else ""
            size_mb = fsize / (1024 * 1024)
            if ext in junk_exts or (ext in {".png", ".jpg"} and (any(k in fname for k in ["二维码", "2048", "扫码", "最新", "地址", "auu", "suu", "❤", "约炮", "直播"]) or size_mb < 0.1)) or (ext == "" and fsize == 0):
                try:
                    client.DeleteFile(CloudDrive_pb2.FileRequest(path=fpath))
                    deleted_junk.append(fname)
                except Exception as del_err:
                    log_event("DEBUG", f"删除垃圾文件失败 [{fname}]: {del_err}", "cd2")
            elif ext in video_exts:
                if size_mb < 50:
                    try:
                        client.DeleteFile(CloudDrive_pb2.FileRequest(path=fpath))
                        deleted_junk.append(f"{fname} (广告短视频)")
                    except Exception as del_err:
                        log_event("DEBUG", f"删除广告短视频失败 [{fname}]: {del_err}", "cd2")
                else:
                    video_candidates.append((fpath, fname, fsize, ext))

        moved_video = None
        renamed_video = None

        clean_code = re.sub(r'[\/:*?"<>|]', '_', mdc_parser_code(code)).strip()
        clean_title = re.sub(r'[\/:*?"<>|]', '_', title or "").strip()

        if video_candidates:
            main_v = max(video_candidates, key=lambda x: x[2])
            main_fpath, main_fname, main_fsize, main_ext = main_v
            new_target_name = f"[{clean_code}] {clean_title}{main_ext}" if clean_code else f"{clean_title}{main_ext}"

            cur_parent = "/".join(main_fpath.rstrip("/").split("/")[:-1])
            if cur_parent != target_folder:
                try:
                    client.MoveFile(CloudDrive_pb2.MoveFileRequest(
                        theFilePaths=[main_fpath],
                        destPath=target_folder
                    ))
                    moved_video = main_fname
                    main_fpath = f"{target_folder}/{main_fname}"
                except Exception as mv_err:
                    log_event("WARNING", f"移动主视频到根目录失败: {mv_err}", "cd2")

            if main_fname != new_target_name:
                try:
                    client.RenameFile(CloudDrive_pb2.RenameFileRequest(
                        theFilePath=main_fpath,
                        newName=new_target_name
                    ))
                    renamed_video = new_target_name
                except Exception as rn_err:
                    log_event("WARNING", f"重命名主视频失败: {rn_err}", "cd2")
            else:
                renamed_video = main_fname

        # 删除所有空子目录
        for d in sorted(all_dirs, key=lambda x: len(x), reverse=True):
            try:
                client.DeleteFile(CloudDrive_pb2.FileRequest(path=d))
            except Exception:
                pass

        # 确保注入规范的 movie.nfo
        try:
            self.inject_movie_nfo(client, target_folder, title=title, code=code, actor=actor, cover_url=cover_url, publish_time=publish_time, category=category, detail_url=detail_url)
        except Exception as nfo_err:
            log_event("DEBUG", f"洗版注入 NFO 警告: {nfo_err}", "cd2")

        # 确保生成智能裁切海报 (poster.jpg 2:3竖版 + fanart.jpg 全景)
        poster_created = self.save_poster_assets(client, target_folder, cover_url, title=title, category=category)

        main_video = renamed_video or moved_video
        log_event("INFO" if main_video else "WARNING", f"影片目录洗版结束: {target_folder} (清理垃圾 {len(deleted_junk)} 个，主视频: {main_video or '未确认'})", "cd2")
        return {
            "success": bool(main_video),
            "target_folder": target_folder,
            "deleted_junk_count": len(deleted_junk),
            "deleted_junk": deleted_junk,
            "main_video": main_video,
            "poster_created": poster_created,
            "message": (f"已整理主视频 {main_video}，清理 {len(deleted_junk)} 项；海报保存: {'成功' if poster_created else '待核查'}"
                        if main_video else "未确认主视频就绪；请检查 CD2 目录及日志"),
            "error": None if main_video else "未确认主视频就绪"
        }
