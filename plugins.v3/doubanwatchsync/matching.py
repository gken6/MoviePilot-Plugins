"""先用媒体服务器的外部标识确认作品，无结果时严格核对名称、年份、类型及季号。"""
from __future__ import annotations

import re
import time

from .doubanclient import DoubanClient


class IdentifierMatching:
    """
    统一首次同步和失败重试的编号匹配规则。
    """

    def _match_subject(self, payload: dict, reader) -> tuple:
        """只使用本次元数据或保存的源元数据，不信任旧待同步条目的搜索结果。"""
        kind = self._source_kind(payload)
        season = int(payload.get("season") or 0)
        special = kind == "TV" and season == 0
        metadata = reader.get_match_metadata(str(payload.get("item_id") or ""), kind,
                                             season, int(payload.get("episode") or 0))
        if not isinstance(metadata, dict) or not metadata:
            metadata = payload.get("match_metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        payload.update(match_metadata=metadata, match_method="", matched_imdb="", match_year=0,
                       match_imdb_candidates=[], subject_error="")
        if metadata.get("media_type") in ("TV", "MOV") and metadata["media_type"] != kind:
            payload["subject_error"] = "播放事件与媒体库条目类型不一致，请核对媒体编号"
            return None, None
        if special and metadata.get("scope") not in (None, "", "episode"):
            payload["subject_error"] = "特别篇缺少对应单集的元数据，请手动填写豆瓣编号"
            return None, None
        imdb = str(metadata.get("imdb_id") or "").lower()
        if not re.fullmatch(r"tt\d+", imdb):
            imdb = ""
        tmdb = str(metadata.get("tmdb_id") or "")
        if not re.fullmatch(r"[1-9]\d*", tmdb) or special or metadata.get("scope") == "episode":
            tmdb = ""
        client = DoubanClient()
        details = {}
        # 只取服务端明确刮削的标识，S00 禁止借用 Series 的豆瓣编号。
        scraped = metadata.get("douban_id")
        if not scraped and not (imdb or tmdb or special) and metadata.get("scope") != "episode":
            scraped = reader.get_douban_id(str(payload.get("item_id") or ""))
        scraped = str(scraped or "")
        if re.fullmatch(r"[1-9][0-9]{0,14}", scraped):
            if not (imdb or tmdb) and not metadata.get("year") and season <= 1:
                # 旧版只有服务端显式编号，最终类型仍由写入前的条目详情核验。
                payload["match_method"] = "emby_douban"
                return payload.get("source_title") or payload.get("title"), scraped
            title = self._verify_provider(payload, metadata, scraped, client, details)
            if title:
                self._cache_subject_detail(scraped, details[scraped])
                payload["match_method"] = "emby_douban"
                return title, scraped

        attempts = payload["match_imdb_candidates"]
        for method in ("imdb", "tmdb_imdb"):
            value = imdb if method == "imdb" else (self._tmdb_imdb(metadata) if tmdb else "")
            if not value or value in attempts:
                continue
            attempts.append(value)
            cache_key = f"{value}|{kind}|{season}|{metadata.get('scope', '')}"
            saved = (self.get_data("identifier_matches") or {}).get(cache_key) or {}
            cached = saved.get("expires", 0) > time.time()
            if cached:
                title, subject = saved.get("title"), saved.get("subject_id")
            else:
                title, subject = client.find_by_imdb(value)
            if not subject or not self._season_matches({"title": title}, kind, season):
                continue
            # 已经通过详情查到的明确冲突，不能因其他渠道返回同一编号而绕过。
            detail = details.get(subject)
            if detail and (self._auto_type_conflict(payload, detail.get("media_type"))
                           or not self._season_matches(detail, kind, season)
                           or (detail.get("imdb_id") and detail["imdb_id"] != value)):
                continue
            if not cached:
                self._cache_match("identifier_matches", cache_key, title, subject)
            payload.update(match_method=method, matched_imdb=value)
            return title, subject

        if tmdb:
            converted = self._mp_douban_id(tmdb, kind, season)
            if converted and converted != scraped:
                title = self._verify_provider(payload, metadata, converted, client, details)
                if title:
                    self._cache_subject_detail(converted, details[converted])
                    payload["match_method"] = "mp_tmdb"
                    return title, converted
        return self._match_by_title_year(payload, metadata, details)

    def _cache_match(self, bucket, key, title, subject):
        """仅缓存成功匹配，保留六小时。"""
        now = time.time()
        with self._lock:
            cache = {k: v for k, v in (self.get_data(bucket) or {}).items()
                     if v.get("expires", 0) > now}
            cache[key] = {"title": title, "subject_id": subject, "expires": now + 21600}
            self.save_data(bucket, cache)

    @staticmethod
    def _mp_douban_id(tmdb, kind, season):
        """调用 MP 的同步转换入口。MP 也可能按片名回退，返回值只作为候选。"""
        if kind == "TV" and season == 0:
            return ""
        try:
            from app.chain.media import MediaChain
            from app.schemas.types import MediaType
            chain = MediaChain()
            mtype = MediaType.TV if kind == "TV" else MediaType.MOVIE
            current = season if kind == "TV" else None
            convert = getattr(chain, "convert_media_identity", None)
            if callable(convert):
                from app.schemas.types import MediaSource
                result = convert(target_source=MediaSource.Douban, media_source=MediaSource.TMDB,
                                 media_id=str(tmdb), mtype=mtype, season=current)
            else:
                result = chain.get_doubaninfo_by_tmdbid(tmdbid=int(tmdb), mtype=mtype, season=current)
            subject = str(result.get("id") or "") if isinstance(result, dict) else ""
            return subject if re.fullmatch(r"[1-9][0-9]{0,14}", subject) else ""
        except Exception:
            return ""

    def _auto_type_conflict(self, record, kind):
        """手动条目和 S00 按豆瓣类型处理，普通电影与剧集不得互换。"""
        source = self._source_kind(record)
        if record.get("match_method") == "manual" or (source == "TV" and not int(record.get("season") or 0)):
            return ""
        if kind != source:
            return "豆瓣条目类型与媒体库冲突，请手动核对编号"
        return ""

    def _auto_range_conflict(self, record, detail):
        """整季匹配不能吞掉另一条目涵盖的集号。手动分段使用相对集号。"""
        if record.get("match_method") == "manual" or record.get("episode_start"):
            return ""
        if detail.get("imdb_id") and record.get("matched_imdb") and detail["imdb_id"] != record["matched_imdb"]:
            return "豆瓣详情与匹配的 IMDb 编号冲突，请核对条目"
        season = int(record.get("season") or 0)
        if self._source_kind(record) == "TV" and season > 0 and detail.get("media_type") == "TV":
            if not self._season_matches(detail, "TV", season):
                return "豆瓣条目与当前季不符，请核对季号或按集数分段匹配"
            count = str(detail.get("episodes_count") or "")
            if count.isdigit() and 0 < int(count) < int(record.get("episode") or 0):
                return f"当前集号超过豆瓣条目的 {count} 集，请按集数分段匹配"
        return ""

    def _season_matches(self, detail, kind, season):
        if kind != "TV" or season == 0:
            return True
        title_no = self._matched_season(detail.get("title"))
        number = str(detail.get("season_number") or "")
        explicit = int(number) if number.isdigit() else 0
        return not (explicit and title_no and explicit != title_no) and (
            (explicit or title_no) in ({0, 1} if season == 1 else {season}))

    def _source_names(self, payload, metadata, kind, season):
        from .episodes import work_title
        values = [metadata.get("title"), metadata.get("original_title")]
        special = kind == "TV" and season == 0
        if not special:
            values.append(payload.get("source_title") or payload.get("title"))
        names = [work_title(value) for value in values if value and isinstance(value, str)]
        if special:
            parent = self._name_key(metadata.get("series_title"), 0)
            names = [name for name in names if self._name_key(name, 0) != parent
                     and not re.fullmatch(r"(?:第?\s*\d+\s*集|episode\s*\d+|special\s*\d+)", name, re.I)]
        return list(dict.fromkeys(name for name in names if self._name_key(name, season)))

    def _name_matches(self, names, item, season):
        expected = {self._name_key(name, season) for name in names}
        # 网页详情的主标题可能连续展示中文名和原名。
        expected.update(self._name_key(a + b, season) for a in names for b in names if a != b)
        values = [item.get("title"), item.get("original_title"), *(item.get("aliases") or [])]
        return any(self._name_key(value, season) in expected for value in values if isinstance(value, str) and value)

    @staticmethod
    def _imdb_sources(payload, metadata):
        values = [metadata.get("imdb_id"), *(payload.get("match_imdb_candidates") or [])]
        return {str(value).lower() for value in values if re.fullmatch(r"tt\d+", str(value), re.I)}

    def _verify_provider(self, payload, metadata, subject, client, details):
        """刮削或转换来的编号需要独立的详情证据，不能采信搜索结果中的类型提示。"""
        kind = self._source_kind(payload)
        season = int(payload.get("season") or 0)
        detail = client.get_subject_info(subject, kind)
        details[subject] = detail if isinstance(detail, dict) else None
        if not isinstance(detail, dict) or not detail.get("title") or detail.get("media_type") not in {"MOV", "TV"}:
            return None
        if self._auto_type_conflict(payload, detail["media_type"]) or not self._season_matches(detail, kind, season):
            return None
        sources = self._imdb_sources(payload, metadata)
        known = str(detail.get("imdb_id") or "").lower()
        scoped = kind == "MOV" or (kind == "TV" and season == 1)
        if known and sources and scoped and known not in sources:
            return None
        if known and known in sources and scoped:
            payload["matched_imdb"] = known
            return detail["title"]
        year = self._season_year(metadata, season) if kind == "TV" and season > 1 else self._metadata_year(metadata.get("year"))
        names = self._source_names(payload, metadata, kind, season)
        if year and self._metadata_year(detail.get("year")) == year and self._name_matches(names, detail, season):
            payload["match_year"] = year
            return detail["title"]
        return None

    def _match_by_title_year(self, payload: dict, metadata: dict, details=None) -> tuple:
        """先去除已知年份、类型和季号冲突，再按完整名称或详情别名判定唯一条目。"""
        kind = self._source_kind(payload)
        season = int(payload.get("season") or 0)
        year = self._metadata_year(metadata.get("year"))
        if kind == "TV" and season > 1:
            year = self._season_year(metadata, season)
            if not year:
                payload["subject_error"] = "当前季首播年份未知，不能使用第一季年份匹配，请手动填写豆瓣编号"
                return None, None
        names = self._source_names(payload, metadata, kind, season)
        if not names or not year:
            payload["subject_error"] = "缺少可靠的作品名称或年份，请手动填写豆瓣编号"
            return None, None
        sources = self._imdb_sources(payload, metadata)
        cache_key = repr(("verified", kind, season, year, sorted(sources), metadata.get("tmdb_id"), sorted(names)))
        saved = (self.get_data("title_year_matches") or {}).get(cache_key) or {}
        if saved.get("expires", 0) > time.time():
            payload.update(match_method="title_year", match_year=year, subject_error="")
            return saved.get("title"), saved.get("subject_id")
        client = DoubanClient()
        types = ("TV", "MOV") if kind == "TV" and season == 0 else (kind,)
        check_imdb = kind == "MOV" or (kind == "TV" and season == 1)
        pool = {}
        for name in names:
            for hint in types:
                for row in client.search_candidates(name, year, hint, season):
                    subject = str(row.get("subject_id") or "")
                    if not re.fullmatch(r"[1-9][0-9]{0,14}", subject):
                        continue
                    if row.get("media_type") and row["media_type"] not in types:
                        continue
                    if self._metadata_year(row.get("year")) not in (0, year):
                        continue
                    if check_imdb and sources and row.get("imdb_id") and row["imdb_id"] not in sources:
                        continue
                    if kind == "TV" and season and (self._matched_season(row.get("title")) or row.get("season_number")):
                        if not self._season_matches(row, kind, season):
                            continue
                    # 摘要通常没有别名。同年同类型的候选允许读详情，但不直接按子串匹配。
                    exact = self._name_matches(names, row, season)
                    if not exact and not (self._metadata_year(row.get("year")) == year
                                          or row.get("imdb_id") in sources
                                          or any(self._name_key(name, season) in self._name_key(row.get("title"), season)
                                                 for name in names)):
                        continue
                    priority = (row.get("imdb_id") in sources, exact, bool(row.get("year")), bool(row.get("media_type")))
                    if subject not in pool or pool[subject][0] < priority:
                        pool[subject] = (priority, row, row.get("media_type") or hint)

        found, missing = {}, False
        details = {} if details is None else details
        ordered = sorted(pool.items(), key=lambda entry: entry[1][0], reverse=True)
        # 同一个编号最多查一次。仍然太多时只接受能用外部编号唯一核实的结果。
        for subject, (_, candidate, hint) in ordered[:12]:
            if subject not in details:
                details[subject] = client.get_subject_info(subject, hint)
            detail = details[subject]
            if not isinstance(detail, dict) or not detail.get("media_type"):
                missing = True
                continue
            if detail["media_type"] not in types or not self._season_matches(detail, kind, season):
                continue
            if self._metadata_year(detail.get("year") or candidate.get("year")) != year:
                continue
            if not self._name_matches(names, detail, season):
                continue
            known = str(detail.get("imdb_id") or candidate.get("imdb_id") or "").lower()
            if check_imdb and known and sources and known not in sources:
                continue
            found[subject] = (detail.get("title") or candidate.get("title"), check_imdb and known in sources)
        proven = [subject for subject, (_, identity) in found.items() if identity]
        if len(proven) == 1:
            subject = proven[0]
        elif len(pool) > 12:
            payload["subject_error"] = "同年同类型候选过多，无法唯一确认，请手动填写豆瓣编号"
            return None, None
        elif len(found) > 1:
            payload["subject_error"] = "有多个同名同年条目，无法唯一确认，请手动填写豆瓣编号"
            return None, None
        elif missing:
            payload["subject_error"] = "未能读取豆瓣候选详情，请稍后重试"
            return None, None
        elif not found:
            if getattr(client, "search_failed", False) is True:
                payload["subject_error"] = "豆瓣搜索暂时不可用，请稍后重试"
            elif kind == "TV" and season > 1:
                payload["subject_error"] = f"未找到匹配第 {season} 季（{year}）的豆瓣条目，若分季不同请按集数分段匹配"
            else:
                payload["subject_error"] = f"未找到名称、年份（{year}）和类型一致的豆瓣条目，请核对编号"
            return None, None
        else:
            subject = next(iter(found))
        title = found[subject][0]
        self._cache_subject_detail(subject, details[subject])
        self._cache_match("title_year_matches", cache_key, title, subject)
        payload.update(match_method="title_year", match_year=year, subject_error="")
        return title, subject

    def _season_year(self, metadata: dict, season: int) -> int:
        """
        优先查询 TMDB 当前季首播年；Emby 与首季相同的年份不作后续季证据。

        :param metadata: Series 编号和 Emby 当前季元数据。
        :param season: 正片当前季号。
        :return: 可确认的当前季年份，未知为 0。
        """
        tmdb = str(metadata.get("tmdb_id") or "")
        if tmdb.isdigit() and metadata.get("scope") == "series":
            key = f"{tmdb}|{season}"
            cached = (self.get_data("season_years") or {}).get(key) or {}
            if cached.get("expires", 0) > time.time():
                return int(cached["year"])
            detail = self._tmdb_detail(metadata, season)
            if isinstance(detail, dict) and detail.get("season_number") == season:
                year = self._metadata_year(detail.get("air_date"))
                if year:
                    with self._lock:
                        cache = self.get_data("season_years") or {}
                        cache[key] = {"year": year, "expires": time.time() + 21600}
                        self.save_data("season_years", cache)
                    return year
        year = self._metadata_year(metadata.get("season_year"))
        return year if year and year != self._metadata_year(metadata.get("year")) else 0

    @staticmethod
    def _metadata_year(value) -> int:
        """
        从年份或首播日期提取合理的公历年份，未知时返回 0。

        :param value: 年份或日期文本。
        :return: 有效年份。
        """
        found = re.match(r"^(\d{4})(?:\D|$)", str(value or ""))
        return int(found[1]) if found and 1800 <= int(found[1]) <= 2200 else 0

    @staticmethod
    def _name_key(value, season: int) -> str:
        """
        规范化完整名称，只移除明确的季号与排版字符，不做模糊包含匹配。

        :param value: 正式名称或别名。
        :param season: 当前季号，普通季允许去掉名称中的季号后比较主标题。
        :return: 完整名称的比较键。
        """
        import unicodedata
        text = unicodedata.normalize("NFKC", str(value or "")).casefold()
        if season > 0:
            text = re.sub(r"第\s*[\d一二三四五六七八九十]+\s*季|season\s*\d+", "", text, flags=re.I)
        return "".join(char for char in text if char.isalnum())

    @staticmethod
    def _tmdb_detail(metadata: dict, season=None):
        """
        通过公共链接口读取作品或指定季的 TMDB 原始详情。

        :param metadata: 已确认类型的 TMDB 编号。
        :param season: 明确查询的季号，None 查询作品。
        :return: 宿主返回的详情字典，失败为空。
        """
        try:
            from app.sdk.chain import ChainBase
            from app.schemas.types import MediaType
            kind = MediaType.TV if metadata.get("media_type") == "TV" else MediaType.MOVIE
            params = {"tmdbid": int(metadata["tmdb_id"]), "mtype": kind}
            if season is not None:
                params["season"] = season
            result = ChainBase().tmdb_info(**params)
            return result if isinstance(result, dict) else None
        except Exception:
            return None

    @staticmethod
    def _tmdb_imdb(metadata: dict) -> str:
        """
        通过宿主 TMDB 查询取得同一作品的 IMDb，保留电影和剧集编号命名空间。

        :param metadata: 来自 Emby 的作品类型、TMDB 编号及标识作用范围。
        :return: 合法的 IMDb 编号；查询不可用或只有单集编号时返回空字符串。
        """
        if metadata.get("scope") == "episode":
            return ""
        detail = IdentifierMatching._tmdb_detail(metadata)
        if not isinstance(detail, dict) or str(detail.get("id") or "") != str(metadata["tmdb_id"]):
            return ""
        external = detail.get("external_ids") or {}
        imdb = str(detail.get("imdb_id") or (external.get("imdb_id") if isinstance(external, dict) else "") or "").lower()
        return imdb if re.fullmatch(r"tt\d+", imdb) else ""

    @staticmethod
    def _matched_season(title: str) -> int:
        """
        提取豆瓣条目明确声明的季号，不把没有季号的主标题当成当前季。

        :param title: IMDb 映射接口返回的豆瓣标题。
        :return: 明确的季号；未知时返回 0。
        """
        text = str(title or "")
        match = re.search(r"第\s*([\d一二三四五六七八九十]+)\s*季|season\s*(\d+)", text, re.I)
        if not match:
            return 0
        value = match.group(1) or match.group(2)
        if value.isdigit():
            return int(value)
        digits = {word: number for number, word in enumerate("零一二三四五六七八九")}
        if "十" in value:
            left, right = value.split("十", 1)
            return (digits.get(left, 1) if left else 1) * 10 + digits.get(right, 0)
        return digits.get(value, 0)
