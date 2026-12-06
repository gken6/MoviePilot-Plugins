"""将同一媒体服务器剧季按源集号拆成独立的豆瓣作品。"""
from __future__ import annotations

import copy
import uuid

from .doubanclient import DoubanClient

RANGES = "episode_ranges"
JOBS = "episode_range_jobs"
BUCKETS = ("archive", "pending", "unmatched", "manual_matches", "corrections")


class EpisodeRanges:
    """
    管理分段意图；只有验证豆瓣条目后才拆分本地记录。
    """

    def _init_episode_ranges(self):
        """
        重载时取消旧的待核验意图，不在启动时登录或改动豆瓣标记。
        """
        self._range_epoch = uuid.uuid4().hex
        jobs = dict(self.get_data(JOBS) or {})
        changed = False
        for base, job in jobs.items():
            if job.get("state") == "running":
                jobs[base] = {**job, "state": "failed", "message": "插件已重载，请重新提交分段匹配"}
                changed = True
        if changed:
            self.save_data(JOBS, jobs)

    def _range_base(self, record):
        """
        使用原来的剧名、季号和服务器作为规则作用域。
        """
        return self._archive_key(record.get("source_title") or record.get("title") or "",
                                 "TV", int(record.get("season") or 0), record.get("server_name"))

    @staticmethod
    def _range_key(base, start, end):
        """
        保留服务器后缀，兼容原来的服务器改名和隔离逻辑。
        """
        title, at, server = base.rpartition("@")
        return f"{title if at else base}_E{start}-{end}" + (f"@{server}" if at else "")

    def _route_range(self, record):
        """
        将源集号路由至分段；未配置的集数暂停自动猜测。
        """
        if self._source_kind(record) != "TV":
            return None
        base = self._range_base(record)
        rules = (self.get_data(RANGES) or {}).get(base) or []
        if not rules:
            return None
        episode = int(record.get("episode") or 0)
        for rule in rules:
            if rule["start"] <= episode <= rule["end"]:
                record.pop("range_unmapped", None)
                record.update(episode_start=rule["start"], episode_end=rule["end"])
                return self._range_key(base, rule["start"], rule["end"])
        record["range_unmapped"] = True
        return self._range_key(base, episode, episode)

    def api_range_match(self, data):
        """
        保存本次分段意图，豆瓣类型和总集数在后台核验。

        :param data: 原记录键、豆瓣编号、起始集和可选结束集。
        :return: 不包含凭据的排队结果。
        """
        key = str(data.get("key") or "")
        try:
            start = int(str(data.get("episode_start") or ""))
            raw_end = str(data.get("episode_end") or "").strip()
            end = int(raw_end) if raw_end else 0
            subject = str(data.get("subject_id") or "").strip()
            if start < 1 or start > 10000 or end and not start <= end <= 10000:
                raise ValueError()
            if not subject.isascii() or not subject.isdigit() or not 1 <= len(subject) <= 15 or int(subject) <= 0:
                raise ValueError()
        except (ValueError, TypeError):
            return {"success": False, "message": "请填写正确的豆瓣编号和起止集数，结束集可留空自动读取"}
        with self._sync_lock, self._lock:
            record, _ = self._record_for_key(key)
            if not record or self._source_kind(record) != "TV" or int(record.get("season") or 0) <= 0:
                return {"success": False, "message": "分段匹配只适用于普通剧季，请刷新记录后重试"}
            base = self._range_base(record)
            jobs = dict(self.get_data(JOBS) or {})
            if (jobs.get(base) or {}).get("state") == "running":
                return {"success": False, "message": "该剧季正在设置分段，请稍后再试"}
            if any(op.get("state") == "running" and self._range_base(op.get("record") or {}) == base for op in (self.get_data("corrections") or {}).values()):
                return {"success": False, "message": "该剧季的修正正在执行，请稍后提交分段"}
            job = {"id": uuid.uuid4().hex, "epoch": self._range_epoch, "state": "running", "message": "正在核对分段条目", "record": record,
                   "key": key, "start": start, "end": end, "subject_id": subject}
            jobs[base] = job
            self.save_data(JOBS, jobs)
        try:
            self._schedule_once("range_" + job["id"], lambda: self._apply_range_match(base, job), "设置豆瓣分段匹配", 1)
        except Exception:
            self._finish_range_job(base, job, "分段任务未能排队，请重新提交")
            return {"success": False, "message": "分段任务未能排队，请重新提交"}
        return {"success": True, "message": "正在核对豆瓣类型及总集数，成功后按分段同步；其他条目的标记保留"}

    def _finish_range_job(self, base, job, error=""):
        """
        仅更新当前意图的结果，旧任务不能覆盖新任务。
        """
        with self._lock:
            jobs = dict(self.get_data(JOBS) or {})
            if (jobs.get(base) or {}).get("id") != job["id"]:
                return
            if error:
                jobs[base] = {**job, "state": "failed", "message": error}
            else:
                jobs.pop(base, None)
            self.save_data(JOBS, jobs)

    def _apply_range_match(self, base, job):
        """
        核验后原子拆分本地记录，再复用原人工同步流程；不撤销其他段的标记。
        """
        if not self._enabled or job.get("epoch") != self._range_epoch:
            self._finish_range_job(base, job, "插件已停用，请启用后重新提交")
            return
        try:
            client = DoubanClient(cookie=self._load_cookie())
            detail = self._subject_detail(client, job["subject_id"], "TV")
            if not detail or detail.get("media_type") != "TV":
                raise ValueError("无法确认该编号为豆瓣剧集，原匹配保持不变")
            total = int(detail.get("episodes_count") or self._subject_episode_count(job["subject_id"]) or 0)
            end = job["end"] or (job["start"] + total - 1 if total else 0)
            if not end or end > 10000:
                raise ValueError("未获取到豆瓣总集数，请重新提交并手动填写结束集")
            if total and end - job["start"] + 1 != total:
                raise ValueError("范围长度与豆瓣总集数不一致，请核对起止集数")
            with self._sync_lock, self._lock:
                if not self._enabled or job.get("epoch") != self._range_epoch or ((self.get_data(JOBS) or {}).get(base) or {}).get("id") != job["id"]:
                    return
                if not self._direct_record_allowed(job["record"]):
                    raise ValueError("该服务器已停用或删除，未修改分段")
                stores = {bucket: copy.deepcopy(self.get_data(bucket) or {}) for bucket in BUCKETS}
                if job["key"] not in stores["archive"] and job["key"] not in stores["pending"] and job["key"] not in stores["unmatched"]:
                    raise ValueError("原记录已改变，请刷新后重新提交")
                rules_map = copy.deepcopy(self.get_data(RANGES) or {})
                previous = rules_map.get(base) or []
                rules = []
                for rule in previous:
                    if rule["end"] < job["start"] or rule["start"] > end:
                        rules.append(rule)
                    else:
                        if rule["start"] < job["start"]:
                            rules.append({**rule, "end": job["start"] - 1})
                        if rule["end"] > end:
                            rules.append({**rule, "start": end + 1})
                original = job["record"]
                old_subject = str((stores["archive"].get(base) or original).get("subject_id") or "")
                if old_subject == job["subject_id"]:
                    # 已写入新编号但旧标记撤销失败时，旧编号仅用于保留前段，不再执行撤销。
                    cancelled = [entry.get("correction") for entry in (self.get_data("cancelled_corrections") or {}).values()
                                 if entry.get("correction") and self._range_base(entry["correction"].get("record") or {}) == base]
                    prior_operations = list(stores["corrections"].values()) + cancelled[-1:]
                    prior = {str(subject) for operation in prior_operations
                             if self._range_base(operation.get("record") or {}) == base
                             for subject in operation.get("cleanup_ids", []) if str(subject) != job["subject_id"]}
                    old_subject = next(iter(prior)) if len(prior) == 1 else ""
                if not previous and job["start"] > 1 and old_subject and old_subject != job["subject_id"]:
                    rules.append({"start": 1, "end": job["start"] - 1, "subject_id": old_subject})
                rules.append({"start": job["start"], "end": end, "subject_id": job["subject_id"]})
                rules.sort(key=lambda r: r["start"])
                # 备份只在本地插件空间保存，不向豆瓣发送删除请求。
                self.save_data("episode_range_backup_" + job["id"], {"stores": stores, "rules": rules_map})
                affected = {key for bucket in BUCKETS for key, rec in stores[bucket].items()
                            if self._range_base(rec.get("record", rec)) == base}
                if any((stores["corrections"].get(key) or {}).get("state") == "running" for key in affected):
                    raise ValueError("该剧季的修正正在执行，请稍后提交分段")
                for bucket in BUCKETS:
                    for key in affected:
                        stores[bucket].pop(key, None)
                for rule in rules:
                    key = self._range_key(base, rule["start"], rule["end"])
                    # 相同范围及编号保留已完成档案和排除设置。
                    old = next((rec for bucket in ("archive", "pending", "unmatched")
                                for k, rec in (self.get_data(bucket) or {}).items()
                                if k == key and str(rec.get("subject_id") or "") == rule["subject_id"]), None)
                    if old:
                        for bucket in ("archive", "pending", "unmatched", "manual_matches"):
                            value = (self.get_data(bucket) or {}).get(key)
                            if value is not None:
                                stores[bucket][key] = value
                        continue
                    rec = {**original, "episode_start": rule["start"], "episode_end": rule["end"],
                           "episode": rule["start"], "subject_id": rule["subject_id"], "status": "do", "type": "TV",
                           "work_episodes": [], "watched_episodes": [], "expected_episodes": 0, "progress_servers": [], "error": ""}
                    rec.pop("range_unmapped", None)
                    stores["pending"][key] = rec
                    stores["manual_matches"][key] = {"subject_id": rule["subject_id"], "ignore": False}
                rules_map[base] = rules
                for bucket, values in stores.items():
                    self.save_data(bucket, values)
                self.save_data(RANGES, rules_map)
                self._finish_range_job(base, job)
                self._clear_record_poll(original)
                result = self.api_match({"key": self._range_key(base, job["start"], end), "subject_id": job["subject_id"]})
                if not result.get("success"):
                    raise ValueError(result.get("message") or "分段已保存，请在待同步中重试")
        except ValueError as error:
            self._finish_range_job(base, job, str(error))
        except Exception:
            self._finish_range_job(base, job, "分段处理未完成，请刷新后重新提交")
