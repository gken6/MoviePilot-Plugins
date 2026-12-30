"""媒体库旧 ID 失效时，验证从原服务器重新读取分集到保存档案的整个流程。"""
from unittest.mock import Mock

import pytest
from test_management import runtime, cross_setup, fake_client


def stale(runtime):
    plugin, _, module, queued = runtime
    row = dict(source_title="星·河", title="星河漫游", subject_name="星河漫游", type="电视剧", season=1,
               server_name="mp-server", user_name="mp-user", item_id="111", episode=2, status="do",
               subject_id="999", timestamp="2026-01-02 13:00:00", work_episodes=[], watched_episodes=[],
               progress_servers=[], expected_episodes=8, match_method="title_year",
               match_metadata=dict(media_type="TV", scope="series", title="星·河", tmdb_id="123", imdb_id="tt456"))
    key = plugin._range_base(row)
    plugin.save_data("archive", {key: row})
    plugin._write_douban = Mock(side_effect=AssertionError("no Douban writes"))
    plugin._subject_episode_count = Mock(side_effect=AssertionError("local recovery must not query Douban"))
    plugin._available_libraries = Mock(return_value=[])
    reader = module.MediaServerReader(server_name="mp-server", user_id="mp-user")
    reader._locate = Mock(return_value=(Mock(_host="http://test.invalid", _apikey=""), "emby"))
    new = dict(Id="222", Type="Series", Name="星河", ProviderIds=dict(Tmdb="123", Imdb="tt456"))
    played = {1: True, 2: True}

    def response(_, url):
        if "/Items/111?" in url or "/Shows/111/Episodes?" in url:
            return None
        if "AnyProviderIdEquals=" in url:
            return {"Items": [new]}
        if "/Items/222?" in url:
            return new
        if "/Shows/222/Episodes?" in url:
            return {"Items": [dict(IndexNumber=i, ParentIndexNumber=1, UserData={"Played": p})
                              for i, p in played.items()]}
        raise AssertionError("unexpected endpoint")
    reader._get = Mock(side_effect=response)
    plugin._reader = Mock(return_value=reader)
    plugin._users = "mp-user"
    queued.clear()
    return plugin, key, row, reader, played


@pytest.mark.parametrize("played,watched", [({1: True, 2: True}, [1, 2]), ({1: False, 2: True}, [2]),
                                           ({1: False, 2: False}, []), ({1: True, 2: False}, [1])])
def test_reload_recovers_season_and_never_writes_to_douban(runtime, played, watched):
    plugin, key, row, reader, state = stale(runtime)
    state.update(played)
    plugin._management_init({})
    (job,) = [j for j in runtime[3] if j[0] == "work_progress"]
    job[1]()
    current = plugin.get_data("archive")[key]
    assert current["item_id"] == "222"
    assert current["work_episodes"] == [1, 2] and current["watched_episodes"] == watched
    assert current["progress_servers"] == ["mp-server"] and not current["progress_unavailable"]
    for field in ("status", "season", "subject_id", "timestamp", "match_metadata", "expected_episodes"):
        assert current[field] == row[field]
    assert plugin._missing_progress_keys() == []
    plugin._write_douban.assert_not_called()
    plugin._subject_episode_count.assert_not_called()
    plugin._load_cookie.assert_not_called()


@pytest.mark.parametrize("bad", ["ambiguous", "offline", "partial", "stale", "disabled"])
def test_unknown_or_changed_archive_is_not_replaced(runtime, bad):
    plugin, key, row, reader, state = stale(runtime)
    reader.search_series = Mock(return_value="not-verified")
    if bad == "ambiguous":
        reader.relocate_series = Mock(return_value=None)
    elif bad == "offline":
        state.clear()
    elif bad == "partial":
        state[2] = None
    elif bad == "disabled":
        plugin._enabled = False
    else:
        def changed(*args):
            plugin.data["archive"][key]["subject_id"] = "777"
            return {1: True, 2: True}
        plugin._play_state_of_any_user = changed
    plugin._refresh_work_progress([key])
    assert plugin.get_data("archive")[key] == (dict(row, subject_id="777") if bad == "stale" else row)
    reader.search_series.assert_not_called()
    plugin._write_douban.assert_not_called()


@pytest.mark.parametrize("changes", [dict(season=0), dict(server_name="not-selected"), dict(type="电影"),
                                    dict(watched_episodes=[1]), dict(work_episodes=[1, 2]),
                                    dict(match_metadata={}), dict(range_unmapped=True),
                                    dict(direct_id="deleted"), dict(subject_id="")])
def test_recovery_skips_untargeted_archive_rows(runtime, changes):
    plugin, key, row, reader, state = stale(runtime)
    plugin.save_data("archive", {key: dict(row, **changes)})
    assert not plugin._missing_progress_keys()
    reader._get.assert_not_called()


def test_diagnosis_uses_external_identity_and_compares_total(runtime):
    plugin, key, row, _, _ = stale(runtime)
    result = plugin.api_diagnose()["items"][0]
    assert result["series_id"] == "222" and result["played_true"] == 2
    assert "全部集数看过" not in result["result"]
    assert plugin.get_data("archive")[key] == row
    plugin._write_douban.assert_not_called()


def test_rescan_same_status_persists_relocated_id(runtime):
    plugin, key, row, _, _ = stale(runtime)
    plugin._subject_episode_count = Mock(return_value=8)
    plugin._subject_detail = Mock(return_value={"title": row["title"], "media_type": "TV", "episodes_count": 8})
    plugin.rescan_archive()
    archived = plugin.get_data("archive")[key]
    assert archived["item_id"] == "222" and archived["watched_episodes"] == [1, 2]
    plugin._write_douban.assert_not_called()


def test_pending_retry_updates_item_id_and_genuine_episode_numbers(runtime):
    plugin, key, row, _, _ = stale(runtime)
    plugin.save_data("archive", {})
    plugin.save_data("pending", {key: dict(row, type="TV")})
    plugin._subject_episode_count = Mock(return_value=8)
    plugin._match_subject = Mock(return_value=(row["title"], "999"))
    plugin._subject_detail = Mock(return_value={"title": row["title"], "media_type": "TV", "episodes_count": 8})
    plugin._write_douban = Mock(return_value=True)
    plugin._retry_pending_item(key)
    archived = plugin.get_data("archive")[key]
    assert archived["item_id"] == "222" and archived["watched_episodes"] == [1, 2]
    assert plugin._write_douban.call_args.kwargs["status"] == "do"


def test_manual_match_keeps_identity_and_restores_id(runtime, monkeypatch):
    plugin, key, row, _, _ = stale(runtime)
    fake_client(monkeypatch, runtime[1], kind="TV")
    plugin._subject_episode_count = Mock(return_value=8)
    plugin._write_douban = Mock(return_value=True)
    assert plugin.api_match({"key": key, "subject_id": "999", "status": "do"})["success"]
    plugin._run_correction(key)
    updated = plugin.get_data("archive")[key]
    assert updated["match_metadata"] == row["match_metadata"]
    assert updated["item_id"] == "222" and updated["watched_episodes"] == [1, 2]


def test_relocated_episode_numbers_respect_existing_segment(runtime):
    plugin, key, row, reader, _ = stale(runtime)
    row.update(episode_start=25, episode_end=32, episode=26)
    reader.get_work_episodes = Mock(side_effect=[{"episodes": []}, {"episodes": list(range(1, 33))}])
    plugin._play_state_of_any_user = Mock(return_value={i: i <= 26 for i in range(1, 33)})
    plugin.save_data("archive", {key: row})
    plugin._refresh_work_progress([key])
    result = plugin.get_data("archive")[key]
    assert result["watched_episodes"] == [1, 2] and result["item_id"] == "222"
    assert result["episode_start"] == 25 and result["episode_end"] == 32


def test_relocated_id_never_copied_to_other_server(runtime):
    plugin, rows, readers, _ = cross_setup(runtime)
    readers["a"].get_work_episodes.side_effect = [{"episodes": []}, {"episodes": [1, 2, 3, 4]}]
    readers["a"].search_series.return_value = "replacement-a"
    plugin._refresh_work_progress(["a"])
    result = plugin.get_data("archive")
    assert result["a"]["item_id"] == "replacement-a" and result["b"]["item_id"] == rows["b"]["item_id"]
    assert result["b"]["watched_episodes"] == [1, 2, 3, 4]


@pytest.mark.parametrize("subject,watched", [("999", [1, 2]), ("888", [])])
def test_failed_read_retains_display_only_for_same_work(runtime, subject, watched):
    plugin, key, row, reader, state = stale(runtime)
    row.update(item_id="222", watched_episodes=[1, 2], work_episodes=[1, 2])
    plugin.save_data("archive", {key: row})
    plugin._subject_episode_count = Mock(return_value=8)
    state.clear()
    play = dict(row, title=row["source_title"])
    status = plugin._resolve_status(play, reader, "TV", 1, 2, subject)
    assert status == "do" and not play["completion_known"]
    plugin._save_archive(key, play, row["title"], subject, 1, "TV", status, row["title"])
    updated = plugin.get_data("archive")[key]
    assert updated["progress_unavailable"] and updated["watched_episodes"] == watched


@pytest.mark.parametrize("conflict", [True, False])
def test_follow_up_event_changed_punctuation_requires_same_external_ids(runtime, conflict):
    plugin, key, row, reader, _ = stale(runtime)
    event = dict(media_type="TV", title="星河", item_id="222", server_name="mp-server", season=1, episode=3)
    if conflict:
        reader.get_match_metadata = Mock(return_value=dict(row["match_metadata"], imdb_id="tt789"))
    plugin._restore_series_key(event)
    assert (plugin._routing_key(event) == key) is (not conflict)
    if not conflict:
        plugin._save_archive(key, event, row["title"], "999", 1, "TV", "do", row["title"])
        assert plugin.get_data("archive")[key]["source_title"] == row["source_title"]
