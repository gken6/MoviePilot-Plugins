"""媒体条目重建后，严格按同一服务器上的剧集外部编号找回进度。"""
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from test_management import runtime


@pytest.fixture
def reader(runtime):
    obj = runtime[2].MediaServerReader(server_name="mp-server")
    obj._locate = Mock(return_value=(object(), "emby"))
    obj._get = Mock()
    return obj


META = {"tmdb_id": "321", "imdb_id": "tt456", "title": "远山·星海", "original_title": "The Hills",
        "media_type": "TV", "scope": "series"}


def show(item_id="new", **providers):
    return {"Id": item_id, "Type": "Series", "Name": "远山星海", "ProviderIds": providers}


def test_relocate_by_ids_merges_duplicate_search_rows(reader):
    reader._get.side_effect = [
        {"Items": [show(Tmdb=321), show("other", Tmdb="987")]},
        {"Items": [show(IMDB="TT456", TMDB="321")]}]
    assert reader.relocate_series(META, ["远山星海的传说"], 1) == "new"
    assert reader._get.call_count == 2
    for call, lookup in zip(reader._get.call_args_list, ("tmdb.321", "imdb.tt456")):
        instance, url = call.args
        assert instance is reader._locate.return_value[0]
        assert url.startswith("[HOST]emby/Users/[USER]/Items?")
        params = parse_qs(urlsplit(url).query)
        assert params["AnyProviderIdEquals"] == [lookup]
        assert params["IncludeItemTypes"] == ["Series"]
        assert params["Fields"] == ["ProviderIds"]
        assert params["Recursive"] == ["true"]


@pytest.mark.parametrize("snapshot, season", [
    (META, 0), ({**META, "scope": "episode"}, 1), ({**META, "media_type": "MOV"}, 1),
    ({"title": "远山星海"}, 1), ({"tmdb_id": "0", "imdb_id": "456"}, 1),
])
def test_relocate_requires_series_identity(reader, snapshot, season):
    assert reader.relocate_series(snapshot, ["远山星海"], season) is None
    reader._get.assert_not_called()


@pytest.mark.parametrize("rows", [
    [show(Tmdb=321, Imdb="tt777")],
    [show(Tmdb=321), show("second", Imdb="tt456")],
    [show(Imdb="tt456"), show(Tmdb=999)],
    [dict(show(Tmdb=321), Type="Movie")],
    [dict(show(Imdb="tt456"), Type="Episode")],
    [show(Tmdb=111, Imdb="tt333")],
])
def test_relocate_never_trusts_conflicts_duplicates_or_title_alone(reader, rows):
    reader._get.return_value = {"Items": rows}
    assert reader.relocate_series(META, ["远山星海"], 1) is None


@pytest.mark.parametrize("response", [
    {"Items": [show(Tmdb=321)], "TotalRecordCount": 2},
    {"Items": [show(Tmdb=321)] + [show(str(i), Tmdb=999) for i in range(24)]},
])
def test_relocate_incomplete_search_is_not_unique(reader, response):
    reader._get.return_value = response
    assert reader.relocate_series(META, [], 1) is None


def test_relocate_ignores_unfiltered_library_page_but_verifies_title_fallback(reader):
    def search(_, url):
        params = parse_qs(urlsplit(url).query)
        if "AnyProviderIdEquals" in params:
            return {"Items": [show(str(i), Tmdb=999) for i in range(25)], "TotalRecordCount": 500}
        return {"Items": [show(Tmdb=321)]}
    reader._get.side_effect = search
    assert reader.relocate_series(META, [], 1) == "new"


def test_relocate_falls_back_to_names_and_validates_each_result(reader):
    queries = []

    def search(_, url):
        params = parse_qs(urlsplit(url).query)
        if "AnyProviderIdEquals" in params:
            return None
        name = params["SearchTerm"][0]
        queries.append(name)
        if name == "远山星海":
            return {"Items": [show("wrong", Imdb="tt111"), show(Imdb="tt456")]}
        return {"Items": []}
    reader._get.side_effect = search
    assert reader.relocate_series(META, ["远山·星海", "远山星海的传说"], 2) == "new"
    assert queries == ["远山·星海", "远山星海", "The Hills", "远山星海的传说"]


def test_relocate_fallback_rejects_multiple_candidates_across_names(reader):
    def search(_, url):
        params = parse_qs(urlsplit(url).query)
        if "AnyProviderIdEquals" in params:
            return {"Items": []}
        item = "original" if params["SearchTerm"] == ["The Hills"] else "alternate"
        return {"Items": [show(item, Tmdb=321)]}
    reader._get.side_effect = search
    assert reader.relocate_series(META, [], 1) is None


@pytest.mark.parametrize("kind,expected", [("Series", "new"), ("Movie", None)])
def test_relocate_missing_providers_checks_detail(reader, kind, expected):
    reader._get.return_value = {"Items": [{"Id": "new", "Type": "Series"}]}
    reader.get_item = Mock(return_value=dict(show(Tmdb=321), Type=kind))
    assert reader.relocate_series({"tmdb_id": 321}, [], 1) == expected
    reader.get_item.assert_called_once_with("new")


def test_unavailable_server_does_not_fall_back_to_another_server(reader):
    reader._locate.return_value = None, ""
    assert reader.relocate_series(META, [], 1) is None
    reader._get.assert_not_called()


@pytest.mark.parametrize("reverse", [True, False])
def test_season_state_distinguishes_unavailable_user_data_from_unplayed(reader, reverse):
    rows = [
        {"IndexNumber": 1, "UserData": {"Played": True}},
        {"IndexNumber": 2, "UserData": {"Played": False}},
        {"IndexNumber": 3, "IsMissing": True},
        {"IndexNumber": 4},
        {"IndexNumber": 5, "UserData": {"Played": "true"}},
        {"IndexNumber": 6, "UserData": {"Played": True}},
        {"IndexNumber": 6, "UserData": {}},
        {"IndexNumber": 7, "UserData": {"Played": None}},
        {"IndexNumber": 8, "UserData": {"Played": True}},
        {"IndexNumber": 8, "UserData": {"Played": False}},
    ]
    reader.get_season_episode_items = Mock(return_value=rows[::-1] if reverse else rows)
    assert reader.get_season_play_state("series", 1) == {1: True, 2: False, 3: False, 8: False}
