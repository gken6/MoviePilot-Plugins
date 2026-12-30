"""直连服务器与人工匹配管理；数据通过插件存储隔离，不改 MP 媒体服务器配置。"""
from __future__ import annotations

import copy
import re
import uuid
import time
from datetime import datetime
from urllib.parse import urlsplit

from fastapi import Body, Depends, HTTPException
from app.sdk.logging import logger
from app.sdk.network import RequestUtils
from app.sdk.security import verify_token

from .doubanclient import DoubanClient
from .episodes import work_title
from .progress import progress_fields

SERVERS = "direct_servers_v2"
OVERRIDES = "manual_matches"
IGNORED = "unmatched"
CORRECTIONS = "corrections"


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def require_manager(token=Depends(verify_token)):
    """账号与人工匹配管理保持与宿主插件设置相同的管理员权限。"""
    if not getattr(token, "super_user", False):
        raise HTTPException(status_code=403, detail="仅管理员可以管理豆瓣观看同步")


class WatchManagement:
    """管理直连账号和人工匹配，外部操作先登记后异步执行，可重试。"""

    def _migrate_work_records(self) -> None:
        """把旧版按上/下集拆开的记录合并；编号冲突或进行中的任务不猜测。"""
        with self._lock:
            stores = {key: copy.deepcopy(self.get_data(key) or {}) for key in
                      ("archive", "pending", IGNORED, OVERRIDES, CORRECTIONS)}
            records = {}
            for bucket in ("archive", "pending", IGNORED):
                records.update(stores[bucket])
            groups = {}
            for old, record in records.items():
                if record.get("episode_start") or record.get("range_unmapped"):
                    continue
                if not str(record.get("type") or "").startswith(("TV", "电视剧")):
                    continue
                title = record.get("source_title") or record.get("title") or ""
                new = self._archive_key(title, "TV", int(record.get("season") or 0), record.get("server_name"))
                groups.setdefault(new, []).append(old)
            changed = False
            refreshed = set()
            self._work_conflicts = set()
            for new, old_keys in groups.items():
                if old_keys == [new]:
                    continue
                subjects = {str((stores[OVERRIDES].get(key) or records[key]).get("subject_id") or "") for key in old_keys}
                subjects.discard("")
                ignores = {bool((stores[OVERRIDES].get(key) or {}).get("ignore")) for key in old_keys}
                if len(subjects) > 1 or len(ignores) > 1 or any(key in stores[CORRECTIONS] for key in old_keys):
                    self._work_conflicts.add(new)
                    logger.warn("上下集的手动匹配存在冲突或未完成任务，保留原记录，暂停自动复用")
                    continue
                for bucket in ("archive", "pending", IGNORED, OVERRIDES):
                    matches = [(key, stores[bucket][key]) for key in old_keys if key in stores[bucket]]
                    if not matches:
                        continue
                    matches.sort(key=lambda pair: str(pair[1].get("timestamp") or ""))
                    record = dict(matches[-1][1])
                    title = record.get("source_title") or record.get("title") or ""
                    for field in ("title", "display", "source_title", "subject_name"):
                        if record.get(field) == title:
                            record[field] = work_title(title)
                    for key, _ in matches:
                        stores[bucket].pop(key, None)
                    stores[bucket][new] = record
                    changed = True
                    refreshed.add(new)
            if changed:
                version_backup = "episode_work_backup_" + self.plugin_version
                if not self.get_data(version_backup):
                    self.save_data(version_backup, {key: self.get_data(key) or {} for key in stores})
                if not self.get_data("episode_work_backup"):
                    self.save_data("episode_work_backup", {key: self.get_data(key) or {} for key in stores})
                self.save_data("work_progress_pending", sorted(set(self.get_data("work_progress_pending") or []) | refreshed))
                for key, value in stores.items():
                    if key != CORRECTIONS:
                        self.save_data(key, value)

    def _clear_inferred_totals(self) -> None:
        """旧版上下集推断值不是豆瓣总集数，升级时清除未获官方确认的值。"""
        with self._lock:
            if self.get_data("official_episode_totals_v1"):
                return
            counts = self.get_data("episode_counts") or {}
            backup = {}
            for bucket in ("archive", "pending", IGNORED):
                records = copy.deepcopy(self.get_data(bucket) or {})
                changed = False
                for record in records.values():
                    if not str(record.get("type") or "").startswith(("TV", "电视剧")):
                        continue
                    total = int((counts.get(str(record.get("subject_id") or "")) or {}).get("count") or 0)
                    if int(record.get("expected_episodes") or 0) != total:
                        record["expected_episodes"] = total
                        changed = True
                if changed:
                    backup[bucket] = self.get_data(bucket) or {}
                    self.save_data(bucket, records)
            if backup:
                self.save_data("inferred_episode_totals_backup", backup)
            self.save_data("official_episode_totals_v1", True)

    def _refresh_work_progress(self, keys: list) -> None:
        """升级后只读回填合并作品的分集进度，不向豆瓣提交标记。"""
        with self._sync_lock:
            for key in keys:
                with self._lock:
                    record = copy.deepcopy((self.get_data("archive") or {}).get(key))
                if (not self._enabled or not record or self._manual_guard(key)
                        or not self._direct_record_allowed(record)):
                    continue
                try:
                    reader = self._reader(record.get("server_name"), username=record.get("user_name"))
                    completion = self._tv_completion(
                        {**record, "title": record.get("source_title") or record.get("title") or "",
                         "_local_progress_only": bool(record.get("expected_episodes"))},
                        reader, str(record.get("subject_id") or ""))
                    if not completion.get("episodes") or completion.get("unavailable"):
                        continue
                    with self._lock:
                        archive = dict(self.get_data("archive") or {})
                        current = archive.get(key)
                        if (not self._enabled or current != record or self._manual_guard(key)
                                or not self._direct_record_allowed(record)):
                            continue
                        current.update(progress_fields(completion))
                        self._share_archive_progress(archive, key)
                        self.save_data("archive", archive)
                        pending = set(self.get_data("work_progress_pending") or [])
                        pending.discard(key)
                        self.save_data("work_progress_pending", sorted(pending))
                except Exception as error:
                    logger.debug(f"读取合并作品进度失败：{type(error).__name__}")

    def _missing_progress_keys(self) -> list:
        """只在启用时补读没有有效分集进度的普通剧季，不触发重扫或豆瓣写入。"""
        selected = self._selected_servers()
        keys = []
        for key, row in (self.get_data("archive") or {}).items():
            server = row.get("server_name")
            metadata = row.get("match_metadata") or {}
            if (not server or (selected and server not in selected and not row.get("direct_id"))
                    or not str(row.get("type") or "").startswith(("TV", "电视剧"))
                    or not row.get("subject_id") or not row.get("expected_episodes")
                    or self._to_int(row.get("season"), 0, 0) <= 0 or row.get("range_unmapped")
                    or not (metadata.get("tmdb_id") or metadata.get("imdb_id"))
                    or (not row.get("progress_unavailable") and (row.get("work_episodes") or row.get("watched_episodes")))
                    or not self._direct_record_allowed(row) or self._manual_guard(key)):
                continue
            keys.append(key)
        return keys

    def _queue_combined_progress(self) -> None:
        """升级时仅刷新已有跨服务器作品的本地进度，不自动提交豆瓣。"""
        if self.get_data("cross_server_progress_v1"):
            return
        archive = self.get_data("archive") or {}
        groups = {}
        for key, record in archive.items():
            if str(record.get("type") or "").startswith(("TV", "电视剧")) and record.get("subject_id"):
                group = (str(record["subject_id"]), int(record.get("season") or 0))
                groups.setdefault(group, []).append(key)
        keys = {key for rows in groups.values()
                if len({archive[row].get("server_name") for row in rows}) > 1 for key in rows}
        if keys:
            self.save_data("cross_server_progress_backup", {key: archive[key] for key in keys})
            self.save_data("work_progress_pending", sorted(set(self.get_data("work_progress_pending") or []) | keys))
        self.save_data("cross_server_progress_v1", True)

    @staticmethod
    def get_render_mode():
        return "vue", "frontend/dist/assets"

    def _management_init(self, config: dict) -> None:
        self._init_episode_ranges()
        self._defer_old_type_failures()
        self._migrate_work_records()
        self._clear_inferred_totals()
        with self._lock:
            # 单条重试随当前实例失效，重载后不主动重放用户操作。
            self._pending_retries = {}
            stored = self.get_data(SERVERS)
            if stored is None:
                accounts = {item["name"]: item for item in self._direct_account_configs()}
                records = {}
                for item in self._direct_server_configs_legacy():
                    item = {**accounts.pop(item["name"], {}), **item}
                    identifier = uuid.uuid4().hex
                    records[identifier] = {**item, "id": identifier, "enabled": True,
                                           "status": "正常" if item.get("token") else "正在获取token",
                                           "movies": None, "series": None, "revision": 1}
                for item in accounts.values():
                    identifier = uuid.uuid4().hex
                    records[identifier] = {**item, "id": identifier, "enabled": True,
                                           "status": "正在获取token", "movies": None,
                                           "series": None, "revision": 1}
                self.save_data(SERVERS, records)
            records = copy.deepcopy(self.get_data(SERVERS) or {})
            by_name = {item.get("name"): identifier for identifier, item in records.items()}
            # 将旧直连历史绑定到稳定 ID，删除服务器后也不会回退到 MP。
            for bucket in ("archive", "pending", IGNORED):
                history = copy.deepcopy(self.get_data(bucket) or {})
                changed = False
                for record in history.values():
                    if isinstance(record, dict) and not record.get("direct_id") and record.get("server_name") in by_name:
                        record["direct_id"] = by_name[record["server_name"]]
                        changed = True
                if changed:
                    self.save_data(bucket, history)
        for identifier, item in records.items():
            if item.get("enabled", True) and (not item.get("token") or item.get("movies") is None):
                self._queue_server_check(identifier)
        # 重载只恢复中断的任务，失败的修正继续由现有定时任务或用户重试。
        for key, operation in (self.get_data(CORRECTIONS) or {}).items():
            if self._enabled and operation.get("state") == "running" and not operation.get("manual_retry_only"):
                self._queue_correction(key)
        self._queue_combined_progress()
        if self._enabled:
            progress_keys = sorted(set(self.get_data("work_progress_pending") or []) | set(self._missing_progress_keys()))
            if progress_keys:
                self._schedule_once("work_progress", lambda: self._refresh_work_progress(progress_keys), "补齐本地观看进度", 1)

    def management_api(self) -> list:
        return [
            {"path": "/manage", "endpoint": self.api_management, "methods": ["GET"], "auth": "bear", "dependencies": [Depends(require_manager)]},
            {"path": "/servers", "endpoint": self.api_server, "methods": ["POST"], "auth": "bear", "dependencies": [Depends(require_manager)]},
            {"path": "/login", "endpoint": self.api_login, "methods": ["POST"], "auth": "bear", "dependencies": [Depends(require_manager)]},
            {"path": "/cookie-target", "endpoint": self.api_cookie_target, "methods": ["POST"], "auth": "bear", "dependencies": [Depends(require_manager)]},
            {"path": "/match", "endpoint": self.api_match, "methods": ["POST"], "auth": "bear", "dependencies": [Depends(require_manager)]},
        ]

    def api_login(self) -> dict:
        """手动获取登录态，后台执行；不写入任何豆瓣观看记录。"""
        if not self._auth_ready():
            return {"success": False, "message": "请先启用插件及自动续登，填写豆瓣账号密码并保存"}
        with self._lock:
            if getattr(self, "_login_manual_pending", False) or getattr(self, "_login_active_key", None) == self._credential_key or getattr(self, "_login_qr", None):
                return {"success": True, "message": "已有登录任务，请等待账号登录或扫码确认"}
            self._login_manual_pending = True
        def run():
            try:
                with self._login_lock:
                    record = self._auth_record()
                    self.save_data("douban_login", {**record, "credential_key": self._credential_key, "next_attempt": 0})
                    self._prepare_login(DoubanClient(cookie=self._load_cookie()), force=True)
            finally:
                self._login_manual_pending = False
        self._schedule_once("login_only", run, "获取豆瓣登录 Cookie", 1)
        return {"success": True, "message": "已开始获取 Cookie；账号登录失败时将发送二维码通知"}

    def api_management(self) -> dict:
        """返回界面数据，不返回直连密码、Token、Cookie 或用户 ID。"""
        with self._lock:
            servers = [self._public_server(item) for item in (self.get_data(SERVERS) or {}).values()]
            corrections = copy.deepcopy(self.get_data(CORRECTIONS) or {})
            ignored = copy.deepcopy(self.get_data(IGNORED) or {})
            range_jobs = copy.deepcopy(self.get_data("episode_range_jobs") or {})
            overrides = copy.deepcopy(self.get_data(OVERRIDES) or {})
            archive = copy.deepcopy(self.get_data("archive") or {})
            pending = copy.deepcopy(self.get_data("pending") or {})
            retries = set(self._pending_retries)
            images = dict(self.get_data("images") or {})
        missing_images = set()
        def rows(mapping):
            result = []
            for key, record in mapping.items():
                operation = range_jobs.get(self._range_base(record)) or corrections.get(key) or {}
                if not operation and mapping is pending and key in retries:
                    operation = {"state": "running", "message": "正在重新匹配并同步"}
                image = str(record.get("image") or "")
                poster = ""
                if image and DoubanClient.is_public_image_url(image):
                    poster = images.get(image) or ""
                    if not poster:
                        missing_images.add(image)
                result.append({"key": key, **record, "image": poster,
                               "manual": bool((overrides.get(key) or {}).get("subject_id")),
                               "operation": operation.get("message") or record.get("error") or "",
                               "processing": operation.get("state") == "running",
                               "can_cancel": bool(operation) and operation.get("state") == "failed",
                               "operation_id": operation.get("id"),
                               "needs_cleanup": bool(operation.get("cleanup_ids")),
                               "target_id": operation.get("subject_id", ""),
                               "range_job_start": operation.get("start"), "range_job_end": operation.get("end"),
                               "target_status": (operation.get("record") or {}).get("status", "")})
            return sorted(result, key=lambda row: row.get("timestamp", ""), reverse=True)
        result = {"servers": servers, "archive": rows(archive), "pending": rows(pending),
                  "unmatched": rows(ignored), "enabled": self._enabled, "login": self._auth_public(),
                  "cookie_target": self._cookie_target_public()}
        self._queue_record_images(missing_images)
        return result

    def _queue_record_images(self, urls: set) -> None:
        """海报回源延后执行，页面刷新只读缓存；失败五分钟后允许重试。"""
        with self._lock:
            if getattr(self, "_record_images_busy", False):
                return
            retry = getattr(self, "_record_image_retry", {})
            self._record_image_retry = retry
            urls = [url for url in sorted(urls) if retry.get(url, 0) <= time.monotonic()][:8]
            if not urls:
                return
            self._record_images_busy = True
        def fetch():
            try:
                client = DoubanClient(timeout=5)
                for url in urls:
                    uri = client.fetch_image_data_uri(url)
                    with self._lock:
                        if uri:
                            mapping = dict(self.get_data("images") or {})
                            mapping[url] = uri
                            mapping = dict(list(mapping.items())[-200:])
                            self.save_data("images", mapping)
                            self._image_map = mapping
                            self._image_failed.discard(url)
                            retry.pop(url, None)
                        else:
                            retry[url] = time.monotonic() + 300
                with self._lock:
                    # 冷却只保留本批及最近失败的地址，避免长期累积。
                    self._record_image_retry = {url: until for url, until in retry.items() if until > time.monotonic()}
            finally:
                with self._lock:
                    self._record_images_busy = False
        try:
            self._schedule_once("record_images", fetch, "缓存观看记录海报", 1)
        except Exception:
            with self._lock:
                self._record_images_busy = False
            logger.debug("登记海报缓存任务失败，下次打开记录时重试")

    @staticmethod
    def _public_server(item: dict) -> dict:
        return {key: item.get(key) for key in
                ("id", "name", "url", "username", "enabled", "status", "movies", "series", "error", "updated_at")}

    def api_server(self, data: dict = Body(...)) -> dict:
        """新增/修改/启停/删除直连服务器，账号检查在延后任务中执行。"""
        action = str(data.get("action") or "save")
        identifier = str(data.get("id") or "")
        with self._lock:
            records = copy.deepcopy(self.get_data(SERVERS) or {})
            previous = records.get(identifier)
            if action in {"delete", "toggle", "refresh"} and not previous:
                return {"success": False, "message": "服务器已不存在，请刷新列表"}
            if action == "delete":
                records.pop(identifier)
                self.save_data(SERVERS, records)
                self._clear_server_poll(previous["name"])
                return {"success": True, "message": "已删除服务器，历史同步记录保留"}
            if action == "toggle":
                previous["enabled"] = bool(data.get("enabled"))
                previous["revision"] = int(previous.get("revision") or 0) + 1
                previous["status"] = "正在获取token" if previous["enabled"] else "未启用"
                previous["error"] = ""
                self.save_data(SERVERS, records)
                self._clear_server_poll(previous["name"])
            elif action == "refresh":
                if not previous.get("enabled", True):
                    return {"success": False, "message": "请先启用服务器"}
                previous["revision"] = int(previous.get("revision") or 0) + 1
                previous["status"] = "正在获取token"
                previous["error"] = ""
                self.save_data(SERVERS, records)
            elif action == "save":
                if identifier and not previous:
                    return {"success": False, "message": "服务器已不存在，请刷新列表"}
                name = str(data.get("name") or "").strip()
                url = str(data.get("url") or "").strip().rstrip("/")
                username = str(data.get("username") or "").strip()
                password = str(data.get("password") or "") or (previous or {}).get("password", "")
                try:
                    parsed = urlsplit(url)
                    parsed.port  # 校验非法端口和 IPv6 地址，返回友好错误。
                except ValueError:
                    return {"success": False, "message": "服务器地址格式不正确"}
                if not name or len(name) > 80 or any(char in name for char in "|@\n\r"):
                    return {"success": False, "message": "请填写服务器名（不能包含 |、@ 或换行）"}
                if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                    return {"success": False, "message": "请填写 http:// 或 https:// 开头的 Emby 地址"}
                if not username or not password:
                    return {"success": False, "message": "请填写用户名和密码"}
                if name in [item.get("value") for item in self._server_items()]:
                    return {"success": False, "message": "名称与 MP 媒体服务器重复，请换一个直连服务器名"}
                if any(item.get("name") == name and key != identifier for key, item in records.items()):
                    return {"success": False, "message": "服务器名已存在，请换一个名称"}
                old_name = (previous or {}).get("name")
                identifier = identifier or uuid.uuid4().hex
                enabled = bool(data.get("enabled", True))
                records[identifier] = {"id": identifier, "name": name, "url": url, "username": username,
                                       "password": password, "enabled": enabled,
                                       "token": "", "user_id": "", "movies": None, "series": None,
                                       "status": "正在获取token" if enabled else "未启用", "error": "",
                                       "revision": int((previous or {}).get("revision") or 0) + 1}
                self.save_data(SERVERS, records)
                if old_name and old_name != name:
                    self._rename_direct_records(old_name, name)
                self._clear_server_poll(old_name or name)
            else:
                return {"success": False, "message": "不支持的操作"}
            item = records[identifier]
        if item.get("enabled", True):
            self._queue_server_check(identifier)
        return {"success": True, "message": "已保存", "server": self._public_server(item)}

    def _queue_server_check(self, identifier: str) -> None:
        self._schedule_once(f"direct_check_{identifier}", lambda: self._check_server(identifier), "检查直连 Emby 账号", 1)

    def _check_server(self, identifier: str) -> None:
        with self._lock:
            item = copy.deepcopy((self.get_data(SERVERS) or {}).get(identifier) or {})
        if not item or not item.get("enabled", True):
            return
        revision = item.get("revision")
        auth = self._authenticate_direct(item) if item.get("password") else (
            {"token": item.get("token"), "user_id": item.get("user_id"), "username": item.get("username")}
            if item.get("token") else None)
        error = ""
        counts = None
        if auth:
            counts = self._direct_counts({**item, **auth})
            if not auth.get("user_id"):
                error = "登录成功但没有返回用户 ID，请检查账号权限"
        else:
            error = "无法获取 Token，请检查地址、账号密码或服务器连接"
        with self._lock:
            records = copy.deepcopy(self.get_data(SERVERS) or {})
            current = records.get(identifier)
            if not current or not current.get("enabled", True) or current.get("revision") != revision:
                return
            if auth and not error:
                current.update(auth)
                current["status"] = "正常"
                current["error"] = "" if counts is not None else "账号正常，暂时无法读取媒体数量"
                if counts is not None:
                    current.update(counts)
            else:
                current.update({"token": "", "user_id": "", "status": "获取失败", "error": error})
            current["updated_at"] = now()
            self.save_data(SERVERS, records)

    @staticmethod
    def _authenticate_direct(item: dict):
        """用独立 Emby 账号换取 Token，不读取 MP 媒体服务器。"""
        base = item["url"].rstrip("/")
        headers = {"X-Emby-Authorization": 'MediaBrowser Client="MoviePilot DoubanWatchSync", Device="WatchSync", DeviceId="doubanwatchsync-' + item["id"] + '", Version="2.0.0"',
                   "Accept": "application/json", "Origin": base, "Referer": base + "/web/index.html"}
        for path in ("/emby/Users/AuthenticateByName", "/Users/AuthenticateByName"):
            try:
                response = RequestUtils(headers=headers, timeout=20).post_res(
                    base + path, json={"Username": item["username"], "Pw": item["password"]})
                result = response.json() if response is not None and response.status_code == 200 else {}
                if result.get("AccessToken"):
                    return {"token": str(result["AccessToken"]), "user_id": str((result.get("User") or {}).get("Id") or ""),
                            "username": str((result.get("User") or {}).get("Name") or item["username"])}
            except Exception:
                continue
        return None

    @staticmethod
    def _direct_counts(item: dict):
        """统计当前直连账号可见的影片和剧集数量，失败时不伪装成零。"""
        if not item.get("user_id"):
            return None
        from urllib.parse import quote
        headers = {"X-Emby-Token": item["token"], "Accept": "application/json"}
        counts = {}
        for item_type, name in (("Movie", "movies"), ("Series", "series")):
            try:
                url = (item["url"].rstrip("/") + "/emby/Users/" + quote(item["user_id"], safe="") +
                       f"/Items?IncludeItemTypes={item_type}&Recursive=true&Limit=0&EnableTotalRecordCount=true")
                response = RequestUtils(headers=headers, timeout=20).get_res(url)
                if response is None or response.status_code != 200:
                    return None
                data = response.json()
                if "TotalRecordCount" not in data:
                    return None
                counts[name] = int(data["TotalRecordCount"])
            except Exception:
                return None
        return counts

    def _managed_direct_configs(self, include_disabled=False) -> list:
        records = self.get_data(SERVERS)
        if records is None:
            return self._direct_server_configs_legacy()
        return [copy.deepcopy(item) for item in records.values()
                if include_disabled or (item.get("enabled", True) and item.get("token") and item.get("user_id"))]

    def _direct_enabled(self, server: str) -> bool:
        matches = [item for item in (self.get_data(SERVERS) or {}).values() if item.get("name") == server]
        return not matches or bool(matches[0].get("enabled", True))

    def _clear_server_poll(self, name: str) -> None:
        poll = dict(self.get_data("poll") or {})
        self.save_data("poll", {key: value for key, value in poll.items() if not key.startswith(f"direct|{name}|")})

    def _rename_direct_records(self, old: str, new: str) -> None:
        ranges = copy.deepcopy(self.get_data("episode_ranges") or {})
        for key in list(ranges):
            if key.endswith("@" + old):
                ranges[key[:-len(old)] + new] = ranges.pop(key)
        self.save_data("episode_ranges", ranges)
        for store in ("archive", "pending", IGNORED, OVERRIDES, CORRECTIONS):
            records = copy.deepcopy(self.get_data(store) or {})
            for key in list(records):
                record = records[key]
                if key.endswith("@" + old) or record.get("server_name") == old:
                    record["server_name"] = new
                    new_key = key[:-len(old)] + new if key.endswith("@" + old) else key
                    records.pop(key)
                    records[new_key] = record
            self.save_data(store, records)

    def _record_for_key(self, key: str):
        for store in ("archive", "pending", IGNORED):
            record = (self.get_data(store) or {}).get(key)
            if isinstance(record, dict):
                return copy.deepcopy(record), store
        return None, None

    def api_match(self, data: dict = Body(...)) -> dict:
        """人工指定豆瓣编号或排除无条目内容，保存意图后异步同步。"""
        if "episode_start" in data and data.get("action", "sync") == "sync":
            return self.api_range_match(data)
        key = str(data.get("key") or "")
        action = str(data.get("action") or "sync")
        with self._sync_lock, self._lock:
            record, store = self._record_for_key(key)
            if action == "retry":
                # 档案和待同步可能同时保留同一作品的旧状态和最新播放事件。
                pending = (self.get_data("pending") or {}).get(key)
                if pending:
                    record, store = copy.deepcopy(pending), "pending"
                elif data.get("pending"):
                    return {"success": False, "message": "待同步记录已改变，请刷新列表"}
            if not record:
                return {"success": False, "message": "记录已不存在，请刷新列表"}
            if ((self.get_data("episode_range_jobs") or {}).get(self._range_base(record)) or {}).get("state") == "running":
                return {"success": False, "message": "该剧季正在设置分段，请稍后再试"}
            corrections = copy.deepcopy(self.get_data(CORRECTIONS) or {})
            if (corrections.get(key) or {}).get("state") == "running":
                return {"success": False, "message": "这条记录正在处理，请稍后再试"}
            if action == "cancel":
                operation = corrections.get(key)
                base = self._range_base(record)
                jobs = copy.deepcopy(self.get_data("episode_range_jobs") or {})
                range_job = jobs.get(base)
                if data.get("expected_id") and str(data["expected_id"]) != str((range_job or operation or {}).get("id") or ""):
                    return {"success": False, "message": "任务已改变，请刷新后重试"}
                if not operation and not range_job:
                    return {"success": False, "message": "没有可取消的修正任务，请刷新列表"}
                cancelled = copy.deepcopy(self.get_data("cancelled_corrections") or {})
                cancelled[uuid.uuid4().hex] = {"key": key, "correction": operation, "range_job": range_job, "time": now()}
                self.save_data("cancelled_corrections", cancelled)
                corrections.pop(key, None)
                jobs.pop(base, None)
                self.save_data(CORRECTIONS, corrections)
                self.save_data("episode_range_jobs", jobs)
                if operation and operation.get("action") == "sync":
                    overrides = copy.deepcopy(self.get_data(OVERRIDES) or {})
                    if record.get("subject_id"):
                        overrides[key] = {"subject_id": str(record["subject_id"]), "ignore": False}
                    else:
                        overrides.pop(key, None)
                    self.save_data(OVERRIDES, overrides)
                self._clear_record_poll(record)
                return {"success": True, "message": "已取消旧修正，不改动豆瓣标记；可以重新设置分段"}
            overrides = copy.deepcopy(self.get_data(OVERRIDES) or {})
            ignored = copy.deepcopy(self.get_data(IGNORED) or {})
            if action == "restore":
                if store != IGNORED:
                    return {"success": False, "message": "这条记录不在无条目列表"}
                ignored.pop(key, None)
                overrides.pop(key, None)
                record["subject_id"] = ""
                record["timestamp"] = now().replace("T", " ")
                pending = dict(self.get_data("pending") or {})
                pending[key] = record
                self.save_data("pending", pending)
                self.save_data(IGNORED, ignored)
                self.save_data(OVERRIDES, overrides)
                self._clear_record_poll(record)
                return {"success": True, "message": "已移回待同步，将重新自动匹配"}
            if action == "retry" and not corrections.get(key):
                if store == IGNORED:
                    return {"success": False, "message": "请先移回待同步"}
                if store == "pending":
                    if not self._enabled or not self._direct_record_allowed(record):
                        return {"success": False, "message": "插件或媒体服务器不可用，请检查连接后重试"}
                    if record.get("range_unmapped"):
                        return {"success": False, "message": "请先为当前集数设置分段匹配"}
                    if self._manual_guard(key) or key in self._pending_retries:
                        return {"success": False, "message": "该条目正在处理或已暂停自动匹配"}
                    # 老版只保存了编号，没有自动匹配来源，仍沿用原有人工重试。
                    if (not record.get("subject_id") or self._manual_subject(key)
                            or record.get("match_method") or record.get("match_metadata")
                            or record.get("match_imdb_candidates") or record.get("matched_imdb")
                            or record.get("match_year")):
                        return self._queue_pending_retry(key, record)
                if not record.get("subject_id"):
                    return {"success": False, "message": "请先指定豆瓣编号"}
                data = {**data, "subject_id": str(record["subject_id"])}
                action = "sync"
            if action == "retry" and corrections.get(key):
                corrections[key].pop("manual_retry_only", None)
                corrections[key]["state"] = "running"
                corrections[key]["message"] = "正在重新同步"
            else:
                subject = str(data.get("subject_id") or "").strip()
                if action not in {"sync", "ignore"}:
                    return {"success": False, "message": "不支持的操作"}
                if action == "sync" and (not re.fullmatch(r"[0-9]{1,15}", subject) or int(subject) <= 0):
                    return {"success": False, "message": "请填写豆瓣条目页面中的数字编号"}
                if action == "sync":
                    is_tv = str(record.get("type") or "").startswith(("TV", "电视剧"))
                    allowed = {"collect", "do"} if is_tv else {"collect"}
                    requested = str(data.get("status") or record.get("status") or "collect")
                    # 兼容旧版电影待同步记录错误保存的 do；显式请求仍严格校验。
                    if "status" not in data and requested not in allowed:
                        requested = "collect"
                    if requested not in allowed:
                        return {"success": False, "message": "请选择有效状态：影片只能选看过，剧集可选在看或看过"}
                    record = {**record, "status": requested}
                if action == "sync" and record.get("episode_start"):
                    ranges = copy.deepcopy(self.get_data("episode_ranges") or {})
                    for rule in ranges.get(self._range_base(record), []):
                        if rule["start"] == record["episode_start"] and rule["end"] == record["episode_end"]:
                            rule["subject_id"] = subject
                    self.save_data("episode_ranges", ranges)
                old_operation = corrections.get(key) or {}
                cleanup = list(old_operation.get("cleanup_ids") or [])
                old_subject = str(record.get("subject_id") or "") if store == "archive" else ""
                if old_subject and old_subject != subject and old_subject not in cleanup:
                    cleanup.append(old_subject)
                if action == "sync":
                    cleanup = [identifier for identifier in cleanup if identifier != subject]
                corrections[key] = {"id": uuid.uuid4().hex, "record": record, "action": action,
                                    "subject_id": subject if action == "sync" else "",
                                    "cleanup_ids": cleanup, "new_synced": False, "state": "running",
                                    "message": "正在重新同步" if action == "sync" else "正在移入无条目", "created_at": now()}
                overrides[key] = {"subject_id": subject, "ignore": action == "ignore"}
                self.save_data(OVERRIDES, overrides)
                if action == "ignore":
                    ignored[key] = {**record, "timestamp": now().replace("T", " ")}
                    self.save_data(IGNORED, ignored)
                    for bucket in ("archive", "pending"):
                        records = dict(self.get_data(bucket) or {})
                        records.pop(key, None)
                        self.save_data(bucket, records)
            self.save_data(CORRECTIONS, corrections)
        self._queue_correction(key)
        return {"success": True, "message": "已提交", "queued": True}

    def _queue_pending_retry(self, key: str, record: dict) -> dict:
        """仅重试所选播放事件，不创建人工绑定，不触发其他条目或服务器的重试。"""
        job = uuid.uuid4().hex
        self._pending_retries[key] = job

        def clear():
            with self._lock:
                if self._pending_retries.get(key) == job:
                    self._pending_retries.pop(key)

        def run():
            try:
                self._retry_pending_item(key, job=job, expected=record)
            finally:
                clear()

        try:
            self._schedule_once("pending_" + job, run, "重新匹配待同步条目", 1)
        except Exception:
            clear()
            return {"success": False, "message": "重试任务未能排队，请稍后重试"}
        return {"success": True, "message": "已提交单条重试", "queued": True}

    def _clear_record_poll(self, record: dict) -> None:
        server = str(record.get("server_name") or "")
        self._clear_server_poll(server)

    def _queue_correction(self, key: str) -> None:
        job_id = "manual_" + uuid.uuid5(uuid.NAMESPACE_URL, key).hex
        self._schedule_once(job_id, lambda: self._run_correction(key), "人工修正豆瓣匹配", 1)

    def _apply_correction(self, key: str) -> None:
        """先写入正确条目再撤销错误标记；部分失败留队列，不谎报完全成功。"""
        with self._lock:
            operation = copy.deepcopy((self.get_data(CORRECTIONS) or {}).get(key) or {})
        if not operation:
            return
        record = operation["record"]
        with self._lock:
            latest = (self.get_data("archive") or {}).get(key) or {}
            old_subject = str(latest.get("subject_id") or "")
            if old_subject and old_subject != operation.get("subject_id") and old_subject not in operation["cleanup_ids"]:
                operation["cleanup_ids"].append(old_subject)
            if operation["action"] == "ignore":
                for bucket in ("archive", "pending"):
                    records = dict(self.get_data(bucket) or {})
                    records.pop(key, None)
                    self.save_data(bucket, records)
        success = False
        message = ""
        try:
            client = DoubanClient(cookie=self._load_cookie() if operation["action"] == "sync" or operation["cleanup_ids"] else "")
            needs_login = operation["action"] == "sync" or bool(operation["cleanup_ids"])
            if needs_login and not client.has_login() and not self._auto_login and not self._use_cookiecloud:
                message = "豆瓣登录态不可用，请检查 Cookie 或 CookieCloud"
            else:
                if operation["action"] == "sync" and not operation.get("new_synced"):
                    subject = operation["subject_id"]
                    media_type = "TV" if str(record.get("type") or "").startswith(("TV", "电视剧")) else "MOV"
                    # 验证真实条目，避免把任意数字当成有效豆瓣编号。
                    detail = self._subject_detail(client, subject, media_type)
                    completion = None
                    if detail:
                        media_type = detail["media_type"]
                        key, record = self._bind_subject_kind(key, record, media_type)
                        operation["record"] = record
                        if media_type == "MOV":
                            record = {**record, "status": "collect"}
                    if detail and media_type == "TV":
                        self._remember_subject_info(subject, detail)
                        completion = self._tv_completion(
                            {**record, "title": record.get("source_title") or record.get("title") or ""},
                            self._reader(record.get("server_name"), username=record.get("user_name")), subject)
                    if completion is not None:
                        record = {**record, "status": "collect" if completion["complete"] else "do"}
                        if not completion["known"] and self._completed_subject(subject, int(record.get("season") or 0)):
                            message = "媒体服务器进度读取不完整，保留原看过状态，请稍后重试"
                    if message:
                        pass
                    elif not detail:
                        message = "无法确认该豆瓣条目的类型，请核对编号或稍后重试"
                    elif self._write_douban(client, "set_status", subject, record.get("status") or "do", self._private):
                        payload = {"episode": record.get("episode", 0), "item_id": record.get("item_id", ""),
                                   "server_name": record.get("server_name", ""), "user_name": record.get("user_name", ""),
                                   "title": record.get("source_title") or record.get("title") or "", "direct_id": record.get("direct_id") or "",
                                   "source_media_type": record.get("source_media_type") or record.get("type") or "",
                                   "match_metadata": record.get("match_metadata") or {}, "match_method": "manual",
                                   "douban_type": media_type, "episode_start": record.get("episode_start"), "episode_end": record.get("episode_end")}
                        if completion is not None:
                            payload.update(progress_fields(completion))
                        title = str(detail.get("title") or record.get("subject_name") or record.get("title") or key)
                        self._save_archive(key, payload, title, subject, int(record.get("season") or 0), media_type,
                                           record.get("status") or "do", title, image=str(detail.get("image") or ""))
                        self._drop_pending(key)
                        with self._lock:
                            ignored = dict(self.get_data(IGNORED) or {})
                            ignored.pop(key, None)
                            self.save_data(IGNORED, ignored)
                        operation["new_synced"] = True
                    else:
                        message = "写入豆瓣失败"
                        if getattr(client, "last_error", ""):
                            message += "：" + client.last_error
                if not message:
                    for subject in list(operation["cleanup_ids"]):
                        if self._subject_used_elsewhere(subject, key):
                            operation["cleanup_ids"].remove(subject)
                            continue
                        if self._write_douban(client, "remove_status", subject):
                            operation["cleanup_ids"].remove(subject)
                        else:
                            message = "新条目已同步，旧标记待撤销" if operation["action"] == "sync" else "已停止匹配，旧豆瓣标记待撤销"
                            if getattr(client, "last_error", ""):
                                message += "：" + client.last_error
                            break
                    success = not message
        except Exception as error:
            logger.warn(f"人工修正失败：{type(error).__name__}")
            message = "处理失败，请稍后重试"
        with self._lock:
            current = dict(self.get_data(CORRECTIONS) or {})
            if (current.get(key) or {}).get("id") != operation.get("id"):
                return
            if success:
                current.pop(key, None)
            else:
                operation.update({"state": "failed", "message": message, "updated_at": now()})
                current[key] = operation
            self.save_data(CORRECTIONS, current)

    def _subject_used_elsewhere(self, subject: str, key: str) -> bool:
        return any(other != key and str(record.get("subject_id") or "") == subject
                   for other, record in (self.get_data("archive") or {}).items())

    def _manual_guard(self, key: str) -> bool:
        override = (self.get_data(OVERRIDES) or {}).get(key) or {}
        range_job = ((self.get_data("episode_range_jobs") or {}).get(self._range_base((self._record_for_key(key)[0] or {}))) or {})
        return bool(range_job.get("state") == "running" or override.get("ignore") or key in getattr(self, "_work_conflicts", set()) or key in (self.get_data(CORRECTIONS) or {}))

    def _manual_subject(self, key: str) -> str:
        subject = str(((self.get_data(OVERRIDES) or {}).get(key) or {}).get("subject_id") or "")
        if subject:
            return subject
        for base, rules in (self.get_data("episode_ranges") or {}).items():
            for rule in rules:
                if key == self._range_key(base, rule["start"], rule["end"]):
                    return str(rule["subject_id"])
        return ""

    def retry_management(self) -> None:
        """重试人工修正任务和失败直连登录，停用的服务器不访问。"""
        for key, operation in (self.get_data(CORRECTIONS) or {}).items():
            if not operation.get("manual_retry_only"):
                self._queue_correction(key)
        for identifier, item in (self.get_data(SERVERS) or {}).items():
            if item.get("enabled", True) and item.get("status") != "正在获取token":
                self._queue_server_check(identifier)

    def _get_record_lock(self, key: str):
        import threading
        with self._lock:
            return self._record_locks.setdefault(key, threading.RLock())

    def _restore_series_key(self, payload: dict) -> None:
        """剧名排版发生变化时，核对原服务器的作品编号后沿用已保存的剧季键。"""
        season = self._to_int(payload.get("season"), 0, 0)
        server = payload.get("server_name")
        if (not season or not server or not payload.get("item_id") or payload.get("source_title")
                or self._source_kind(payload) != "TV"):
            return
        base = self._range_base(payload)
        stores = [self.get_data(bucket) or {} for bucket in ("archive", "pending", IGNORED)]
        if (any(base in rows for rows in stores) or base in (self.get_data(OVERRIDES) or {})
                or base in (self.get_data("episode_ranges") or {})):
            return
        title = self._name_key(payload.get("title"), season)
        candidates = []
        for rows in stores:
            for row in rows.values():
                if (row.get("server_name") == server and row.get("season") == season and row.get("source_title")
                        and row.get("match_metadata") and self._source_kind(row) == "TV"
                        and self._name_key(row["source_title"], season) == title):
                    candidates.append(row)
        if not candidates:
            return
        reader = self._reader(server, username=payload.get("user_name"))
        meta = reader.get_match_metadata(str(payload["item_id"]), "TV", season, int(payload.get("episode") or 0))
        if not isinstance(meta, dict) or meta.get("scope") != "series" or meta.get("media_type") != "TV":
            return
        titles = set()
        for row in candidates:
            old = row["match_metadata"]
            fields = [k for k in ("tmdb_id", "imdb_id") if old.get(k) and meta.get(k)]
            if fields and all(str(old[k]).lower() == str(meta[k]).lower() for k in fields):
                titles.add(row["source_title"])
        if len(titles) == 1:
            payload.update(source_title=titles.pop(), match_metadata=meta)

    def _sync_item(self, payload: dict) -> None:
        if not self._enabled or not self._direct_record_allowed(payload):
            return
        self._restore_series_key(payload)
        key = self._routing_key(payload)
        with self._sync_lock, self._get_record_lock(key):
            if not self._enabled or self._manual_guard(key) or not self._direct_record_allowed(payload):
                return
            self._sync_item_original(payload)

    def _direct_record_allowed(self, record: dict) -> bool:
        identifier = record.get("direct_id")
        if not identifier:
            # Legacy archives can be recognized by their direct server name.
            items = [item for item in (self.get_data(SERVERS) or {}).values()
                     if item.get("name") == record.get("server_name")]
            return not items or bool(items[0].get("enabled", True))
        item = (self.get_data(SERVERS) or {}).get(identifier)
        return bool(item and item.get("enabled", True) and item.get("token"))

    def _direct_payload_allowed(self, payload: dict, server: dict) -> bool:
        # A direct account is isolated from the MP username allowlist.
        if server.get("username") and payload.get("user_name") != server["username"]:
            return False
        reader = self._reader(server["name"], username=server.get("username"), user_id=server.get("user_id"))
        if self._exclude:
            if not self._is_allowed_path(reader.get_item_path(payload.get("item_id") or "")):
                return False
        key = self._routing_key(payload)
        return not self._manual_guard(key)

    def _run_correction(self, key: str) -> None:
        with self._sync_lock, self._get_record_lock(key):
            with self._lock:
                operations = dict(self.get_data(CORRECTIONS) or {})
                operation = operations.get(key)
                if not operation:
                    return
                base = self._range_base(operation.get("record") or {})
                if ((self.get_data("episode_range_jobs") or {}).get(base) or {}).get("state") == "running":
                    return  # 新分段核验期间，旧的失败任务不再自动重试或删除标记。
                operation["state"] = "running"
                operations[key] = operation
                self.save_data(CORRECTIONS, operations)
            self._apply_correction(key)

    def _direct_emby_sessions(self, config: dict) -> list:
        """只访问启用的独立直连账号；认证失效时进入可见的失败状态。"""
        if not config.get("enabled", True) or not config.get("token"):
            return []
        try:
            response = RequestUtils(headers={"X-Emby-Token": config["token"], "Accept": "application/json"}, timeout=20).get_res(
                config["url"].rstrip("/") + "/emby/Sessions")
            if response is not None and response.status_code in (401, 403):
                with self._lock:
                    records = copy.deepcopy(self.get_data(SERVERS) or {})
                    current = records.get(config.get("id"))
                    if current and current.get("revision") == config.get("revision") and current.get("enabled", True):
                        current.update({"status": "获取失败", "token": "", "error": "登录已失效，将自动重试；也可点击重试"})
                        self.save_data(SERVERS, records)
                return []
            if response is None or response.status_code != 200:
                return []
            data = response.json()
            return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
        except Exception:
            return []
