"""Combine live episode evidence for an explicitly matched Douban work."""
from __future__ import annotations

import copy
import re
import unicodedata


def subject_records(plugin, subject_id, season):
    """Only enabled, unambiguous matches participate; never join by show name."""
    if not subject_id:
        return []
    with plugin._lock:
        stores = {bucket: copy.deepcopy(plugin.get_data(bucket) or {}) for bucket in ("archive", "pending")}
    selected = plugin._selected_servers()
    direct = {row.get("name") for row in (plugin.get_data("direct_servers_v2") or {}).values()}
    result = []
    for bucket, records in stores.items():
        for key, record in records.items():
            if (not str(record.get("type") or "").startswith(("TV", "电视剧"))
                    or str(record.get("subject_id") or "") != subject_id
                    or int(record.get("season") or 0) != season
                    or plugin._manual_guard(key) or not plugin._direct_record_allowed(record)):
                continue
            server = str(record.get("server_name") or "")
            if not server or (selected and server not in direct and server not in selected):
                continue
            result.append((key, record))
    return result


def _episode_title(item):
    name = unicodedata.normalize("NFKC", str(item.get("Name") or "")).strip().casefold()
    series = unicodedata.normalize("NFKC", str(item.get("SeriesName") or "")).strip().casefold()
    if series and name.startswith(series + " "):
        name = name[len(series):].strip()
    name = re.sub(r"^(?:oad|ova|sp)\s*#?\s*\d+(?:[-－]\d+)?\s+", "", name)
    # Generic names are not enough to align differently numbered specials.
    if re.fullmatch(r"(?:第?\s*\d+\s*[集话話]?|episode\s*\d+|special\s*\d+)", name):
        return ""
    return re.sub(r"[\s:：]", "", name)


def _same_episode(left, right):
    a, b = left.get("ProviderIds") or {}, right.get("ProviderIds") or {}
    a = {str(k).casefold(): str(v).strip().casefold() for k, v in a.items() if v}
    b = {str(k).casefold(): str(v).strip().casefold() for k, v in b.items() if v}
    common = set(a) & set(b) & {"tvdb", "imdb", "tmdb"}
    if common:
        return all(a[key] == b[key] for key in common)
    title = _episode_title(left)
    return bool(title and title == _episode_title(right))


def _special_mapping(reference, items):
    """A one-to-one identity match is required; raw S00 numbers are server-local."""
    mapping = {}
    for item in items:
        matches = [row["IndexNumber"] for row in reference if _same_episode(row, item)]
        if len(matches) == 1:
            mapping[item["IndexNumber"]] = matches[0]
    # Ambiguous duplicate metadata must not make two different episodes count as one.
    duplicates = {index for index in mapping.values() if list(mapping.values()).count(index) > 1}
    return {source: target for source, target in mapping.items() if target not in duplicates}


def series_episodes(reader, record, season, subject_id):
    """先查原条目。媒体库换号时只接受同一服务器的可核验剧集。"""
    def scope(series_id):
        if not series_id:
            return []
        data = reader.get_work_episodes(series_id, season, record.get("source_title") or record.get("title") or "",
                                        int(record.get("episode") or 0))
        return sorted({i for i in data.get("episodes") or [] if isinstance(i, int) and i > 0})

    series = reader.get_series_id(str(record.get("item_id") or ""))
    episodes = scope(series)
    if episodes or season <= 0 or not subject_id:
        return series, episodes, False

    metadata = record.get("match_metadata") or {}
    titles = [record.get("source_title"), metadata.get("title"), metadata.get("series_title"),
              metadata.get("original_title"), record.get("subject_name"), record.get("title")]
    if metadata.get("tmdb_id") or metadata.get("imdb_id"):
        # 有快照时不允许用同名或整部剧的豆瓣编号绕过冲突检查。
        candidate = reader.relocate_series(metadata, [name for name in titles if name], season)
    else:
        # 老档案没有外部标识时，沿用原来的豆瓣编号核对。
        candidate = reader.search_series(str(record.get("subject_name") or record.get("title") or ""), season)
        if candidate and reader.get_douban_id(candidate) != subject_id:
            candidate = None
    if candidate and candidate != series:
        episodes = scope(candidate)
        if episodes:
            return candidate, episodes, True
    return None, [], False


def tv_completion(plugin, payload, reader, subject_id=""):
    season = plugin._to_int(payload.get("season"), 0, 0)
    episode = plugin._to_int(payload.get("episode"), 0, 0)
    server = str(payload.get("server_name") or "")
    if payload.get("_local_progress_only"):
        expected = plugin._to_int(payload.get("expected_episodes"), 0, 0)
    else:
        expected = plugin._subject_episode_count(subject_id) if subject_id else 0
    sources = []
    unavailable = False

    def read(record, source_reader):
        series, episodes, relocated = series_episodes(source_reader, record, season, subject_id)
        if not episodes:
            return None
        state = plugin._play_state_of_any_user(series, season, str(record.get("server_name") or ""))
        start, end = int(record.get("episode_start") or 0), int(record.get("episode_end") or 0)
        if start and end:
            episodes = [i for i in episodes if start <= i <= end]
            state = {i - start + 1: state[i] for i in episodes if isinstance(state.get(i), bool)}
            episodes = [i - start + 1 for i in episodes]
        else:
            state = {index: state[index] for index in episodes if isinstance(state.get(index), bool)}
        if not episodes or not state:
            return None
        return {"server": str(record.get("server_name") or ""), "reader": source_reader,
                "series": series, "episodes": episodes, "state": state, "relocated": relocated,
                "range_length": end - start + 1 if start and end else 0}

    try:
        primary = read({**payload, "episode": episode}, reader)
    except Exception:
        primary = None
    if primary:
        sources.append(primary)
    else:
        unavailable = True
    candidates = subject_records(plugin, subject_id, season)
    seen = {server}
    for _, record in sorted(candidates, key=lambda pair: str(pair[1].get("timestamp") or ""), reverse=True):
        name = record["server_name"]
        if name in seen:
            continue
        seen.add(name)
        try:
            peer = read(record, plugin._reader(name, username=record.get("user_name")))
            if peer:
                sources.append(peer)
            else:
                unavailable = True
        except Exception:
            unavailable = True

    if any(source["range_length"] for source in sources):
        # 未分段的旧整季记录不能给已分段条目提供含糊的集号证据。
        scoped = [source for source in sources if source["range_length"] or len(source["episodes"]) == expected]
        unavailable = unavailable or len(scoped) != len(sources)
        sources = scoped
    unavailable = unavailable or any(len(source["state"]) < len(source["episodes"]) for source in sources)
    if not sources:
        return {"complete": False, "known": False, "episodes": [], "played": [], "expected": expected, "servers": []}
    merged = {}
    if season > 0 or len(sources) == 1:
        for source in sources:
            for index in source["episodes"]:
                if index in source["state"]:
                    merged[index] = merged.get(index, False) or source["state"][index]
        episodes = sorted({index for source in sources for index in source["episodes"]})
    else:
        # Use the most complete catalogue as the numbering reference. Do not
        # invent identities for disjoint or ambiguously named special episodes.
        for source in sources:
            try:
                source["items"] = [row for row in source["reader"].get_season_episode_items(source["series"], season)
                                   if row.get("IndexNumber") in source["episodes"]]
            except Exception:
                source["items"] = []
                unavailable = True
        reference = max(sources, key=lambda source: (len(source["episodes"]), source["server"]))
        episodes = reference["episodes"]
        for source in sources:
            mapping = ({index: index for index in episodes} if source is reference
                       else _special_mapping(reference["items"], source["items"]))
            if len(mapping) < len(source["episodes"]):
                unavailable = True
            for index, target in mapping.items():
                if index in source["state"]:
                    merged[target] = merged.get(target, False) or source["state"][index]
    played = [index for index in episodes if merged.get(index) is True]
    enough = bool(expected and len(episodes) >= expected)
    if season > 0 and expected:
        enough = enough and set(range(1, expected + 1)).issubset(episodes)
    range_valid = all(not source["range_length"] or source["range_length"] == expected for source in sources)
    enough = enough and range_valid
    coverage = bool(episodes and enough and all(index in merged for index in episodes))
    complete = bool(coverage and len(played) == len(episodes))
    incomplete = bool(episodes and (any(merged.get(index) is False for index in episodes) or (expected and not enough)))
    # An unavailable peer can hold the missing watched episodes. Do not use a
    # partial read to downgrade a previously completed work.
    known = complete or bool(range_valid and not unavailable and (coverage or incomplete))
    # 只保存当前来源的编号，其他服务器各自保留自己的条目 ID。
    relocated = primary["series"] if primary and primary["relocated"] and primary in sources else ""
    return {"complete": complete, "known": known, "episodes": episodes, "played": played,
            "relocated_id": relocated, "unavailable": unavailable and not complete,
            "expected": expected, "servers": sorted({source["server"] for source in sources if source["server"]})}


def progress_fields(completion):
    fields = {"work_episodes": completion["episodes"], "watched_episodes": completion["played"],
              "expected_episodes": completion.get("expected", 0), "progress_servers": completion.get("servers", []),
              "progress_unavailable": bool(not completion["episodes"] or completion.get("unavailable"))}
    if completion.get("relocated_id"):
        fields["item_id"] = completion["relocated_id"]
    return fields


def retain_last_progress(record, previous):
    """暂时读不到进度时只保留该作品已确认的数据，不用作判定看过的依据。"""
    if not previous or not record.get("progress_unavailable") or not previous.get("watched_episodes"):
        return
    if not record.get("subject_id") or any(record.get(name) != previous.get(name) for name in
            ("subject_id", "season", "episode_start", "episode_end")):
        return
    if not set(previous["watched_episodes"]).issubset(record.get("watched_episodes") or []):
        for name in ("work_episodes", "watched_episodes", "progress_servers"):
            record[name] = list(previous.get(name) or [])
        record["expected_episodes"] = record.get("expected_episodes") or previous.get("expected_episodes") or 0
