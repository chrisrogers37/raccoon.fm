"""Agent playlist matching against a fake Spotify API: exact names, strict URLs, owner recheck, fail-closed reads."""

import pytest

from shuffify.services.agent_playlist_match import ERROR_CODES, MatchError, resolve

OWNER = "owner1"
ID_A, ID_B = "AaAaAaAaAaAaAaAaAaAaA1", "BbBbBbBbBbBbBbBbBbBbB2"


class FakeAPI:
    def __init__(self, playlists=(), summaries=None):
        self.playlists = list(playlists) if isinstance(playlists, tuple) else playlists
        self.summaries = summaries if summaries is not None else {}
        self.calls = []

    def get_current_user_playlists(self):
        self.calls.append(("get_current_user_playlists",))
        return self.playlists

    def get_playlist_summary(self, playlist_id):
        self.calls.append(("get_playlist_summary", playlist_id))
        summary = self.summaries[playlist_id]
        if isinstance(summary, Exception):
            raise summary
        return summary


def listed(playlist_id, name, owner=OWNER, collaborative=False):
    return {"id": playlist_id, "name": name, "owner": {"id": owner}, "collaborative": collaborative}


def api_for(*playlists):
    """An API whose list and summaries both agree with ``playlists``."""
    return FakeAPI(playlists, {item["id"]: dict(item) for item in playlists})


def code_of(api, arguments, owner=OWNER):
    with pytest.raises(MatchError) as caught:
        resolve(api, owner, arguments)
    assert str(caught.value) == caught.value.code
    assert caught.value.code in ERROR_CODES
    return caught.value.code


def test_name_matches_one_playlist_with_one_list_read_and_one_recheck():
    api = api_for(listed(ID_A, "Road Trip"), listed(ID_B, "Other"))
    assert resolve(api, OWNER, {"name": "Road Trip"}) == ID_A
    assert api.calls == [("get_current_user_playlists",), ("get_playlist_summary", ID_A)]


@pytest.mark.parametrize("given", ["  road TRIP ", "ROAD TRIP", "road trip"])
def test_name_ignores_case_and_surrounding_space(given):
    assert resolve(api_for(listed(ID_A, "Road Trip")), OWNER, {"name": given}) == ID_A


def test_name_compares_after_unicode_nfc():
    decomposed, composed = "Café Mix", "Café Mix"
    assert resolve(api_for(listed(ID_A, composed)), OWNER, {"name": decomposed}) == ID_A
    assert resolve(api_for(listed(ID_A, decomposed)), OWNER, {"name": composed}) == ID_A


def test_name_is_exact_not_fuzzy():
    api = api_for(listed(ID_A, "Road Trip 2"), listed(ID_B, "Road  Trip"))
    assert code_of(api, {"name": "Road Trip"}) == "not_found"
    assert api.calls == [("get_current_user_playlists",)]


def test_duplicate_names_are_ambiguous_and_never_pick_the_first():
    api = api_for(listed(ID_A, "Mix"), listed(ID_B, "mix"))
    assert code_of(api, {"name": "Mix"}) == "ambiguous"
    assert api.calls == [("get_current_user_playlists",)]


def test_a_collaborative_namesake_makes_an_owned_match_ambiguous():
    api = api_for(listed(ID_A, "Mix"), listed(ID_B, "Mix", owner="someone", collaborative=True))
    assert code_of(api, {"name": "Mix"}) == "ambiguous"


def test_a_single_collaborative_match_owned_by_someone_else_is_not_found():
    api = api_for(listed(ID_A, "Shared", owner="someone", collaborative=True))
    assert code_of(api, {"name": "Shared"}) == "not_found"
    assert api.calls == [("get_current_user_playlists",), ("get_playlist_summary", ID_A)]


def test_the_same_playlist_repeated_across_pages_is_one_match():
    item = listed(ID_A, "Mix")
    api = FakeAPI([item, dict(item)], {ID_A: dict(item)})
    assert resolve(api, OWNER, {"name": "Mix"}) == ID_A
    assert api.calls == [("get_current_user_playlists",), ("get_playlist_summary", ID_A)]


def test_a_repeated_id_beside_another_matching_id_is_still_ambiguous():
    item, other = listed(ID_A, "Mix"), listed(ID_B, "Mix")
    api = FakeAPI([item, other, dict(item)], {ID_A: dict(item), ID_B: dict(other)})
    assert code_of(api, {"name": "Mix"}) == "ambiguous"
    assert api.calls == [("get_current_user_playlists",)]


def test_no_match_is_not_found_without_a_recheck():
    api = api_for(listed(ID_A, "Mix"))
    assert code_of(api, {"name": "Nope"}) == "not_found"
    assert api.calls == [("get_current_user_playlists",)]


def test_recheck_rejects_a_rename_since_the_list_was_read():
    api = api_for(listed(ID_A, "Mix"))
    api.summaries[ID_A]["name"] = "Renamed"
    assert code_of(api, {"name": "Mix"}) == "not_found"


def test_recheck_rejects_a_playlist_now_owned_by_someone_else():
    api = api_for(listed(ID_A, "Mix"))
    api.summaries[ID_A]["owner"] = {"id": "someone"}
    assert code_of(api, {"name": "Mix"}) == "not_found"


@pytest.mark.parametrize(
    "arguments",
    [
        None, [], "Mix", {}, {"name": "Mix", "url": "x"}, {"title": "Mix"}, {"name": "Mix", "extra": 1},
        {"name": None}, {"name": 5}, {"name": ""}, {"name": "  \t "}, {"name": "x" * 256},
        {"url": None}, {"url": ""}, {"url": 5},
    ],
)
def test_bad_arguments_are_invalid_input_before_any_provider_call(arguments):
    api = api_for(listed(ID_A, "Mix"))
    assert code_of(api, arguments) == "invalid_input"
    assert api.calls == []


@pytest.mark.parametrize("owner", [None, "", 7])
def test_a_missing_owner_fails_closed_before_any_provider_call(owner):
    api = api_for(listed(ID_A, "Mix"))
    assert code_of(api, {"name": "Mix"}, owner=owner) == "unavailable"
    assert api.calls == []


@pytest.mark.parametrize(
    "url",
    [
        f"https://open.spotify.com/playlist/{ID_A}",
        f"https://open.spotify.com/playlist/{ID_A}?si=abc123&utm_source=copy-link",
        f"https://open.spotify.com/intl-de/playlist/{ID_A}",
        f"https://open.spotify.com/intl-de/playlist/{ID_A}?si=abc#frag",
        f"HTTPS://Open.Spotify.com/playlist/{ID_A}",
    ],
)
def test_url_resolves_with_only_the_summary_read(url):
    api = api_for(listed(ID_A, "Whatever"))
    assert resolve(api, OWNER, {"url": url}) == ID_A
    assert api.calls == [("get_playlist_summary", ID_A)]


@pytest.mark.parametrize(
    "url",
    [
        f"http://open.spotify.com/playlist/{ID_A}",
        f"https://spotify.com/playlist/{ID_A}",
        f"https://play.spotify.com/playlist/{ID_A}",
        f"https://open.spotify.com.evil.example/playlist/{ID_A}",
        f"https://evil.example/open.spotify.com/playlist/{ID_A}",
        f"https://user@open.spotify.com/playlist/{ID_A}",
        f"https://open.spotify.com:443/playlist/{ID_A}",
        f"https://open.spotify.com:bad/playlist/{ID_A}",
        f"//open.spotify.com/playlist/{ID_A}",
        f"https://open.spotify.com/album/{ID_A}",
        f"https://open.spotify.com/user/someone/playlist/{ID_A}",
        f"https://open.spotify.com/intl-deu/playlist/{ID_A}",
        f"https://open.spotify.com/intl-DE/playlist/{ID_A}",
        f"https://open.spotify.com/playlist/{ID_A}/",
        f"https://open.spotify.com/playlist/{ID_A}/extra",
        f"https://open.spotify.com/playlist/{ID_A}%2Fx",
        f"https://open.spotify.com/playlist/{ID_A}%00",
        "https://open.spotify.com/playlist/",
        "https://open.spotify.com/playlist/not-an-id",
        f"https://open.spotify.com/playlist/{'a' * 256}",
        f" https://open.spotify.com/playlist/{ID_A}",
        f"https://open.spotify.com/playlist/{ID_A}\n",
        f"https://open.spotify.com/playlist/{ID_A}?" + "q" * 2048,
        f"spotify:playlist:{ID_A}",
        "https://[open.spotify.com/playlist/x",
    ],
)
def test_malformed_urls_are_invalid_input_and_nothing_is_fetched(url):
    api = api_for(listed(ID_A, "Mix"))
    assert code_of(api, {"url": url}) == "invalid_input"
    assert api.calls == []


def test_url_for_a_playlist_owned_by_someone_else_is_not_found():
    api = api_for(listed(ID_A, "Mix", owner="someone", collaborative=True))
    assert code_of(api, {"url": f"https://open.spotify.com/playlist/{ID_A}"}) == "not_found"


def test_url_ignores_the_name_check():
    api = api_for(listed(ID_A, "Anything"))
    assert resolve(api, OWNER, {"url": f"https://open.spotify.com/playlist/{ID_A}"}) == ID_A


@pytest.mark.parametrize(
    "playlists",
    [
        None,
        {"items": []},
        "x",
        [None],
        [{"id": ID_B, "name": "Other"}, "junk"],
        [{"name": "Mix"}],
        [{"id": ID_A}],
        [{"id": ID_A, "name": None}],
        [{"id": 5, "name": "Mix"}],
        # A malformed entry beside a valid match could hide a duplicate, so it fails the whole read.
        [listed(ID_A, "Mix"), {"id": ID_B, "name": ["Mix"]}],
        [{"id": "has space!", "name": "Mix"}],
    ],
)
def test_malformed_or_partial_lists_fail_closed(playlists):
    api = FakeAPI(playlists, {ID_A: listed(ID_A, "Mix")})
    assert code_of(api, {"name": "Mix"}) == "unavailable"
    assert ("get_playlist_summary", ID_A) not in api.calls


@pytest.mark.parametrize(
    "summary",
    [
        None,
        [],
        "x",
        {},
        {"id": ID_B, "name": "Mix", "owner": {"id": OWNER}},
        {"name": "Mix", "owner": {"id": OWNER}},
        {"id": ID_A, "name": "Mix"},
        {"id": ID_A, "name": "Mix", "owner": None},
        {"id": ID_A, "name": "Mix", "owner": OWNER},
        {"id": ID_A, "name": "Mix", "owner": {}},
        {"id": ID_A, "name": "Mix", "owner": {"id": ""}},
        {"id": ID_A, "name": "Mix", "owner": {"id": None}},
        {"id": ID_A, "name": "Mix", "owner": {"id": 7}},
        {"id": ID_A, "owner": {"id": OWNER}},
        {"id": ID_A, "name": None, "owner": {"id": OWNER}},
    ],
)
def test_malformed_summaries_fail_closed_on_the_name_path(summary):
    api = FakeAPI([listed(ID_A, "Mix")], {ID_A: summary})
    assert code_of(api, {"name": "Mix"}) == "unavailable"


@pytest.mark.parametrize("summary",
    [None, {}, {"id": ID_B, "owner": {"id": OWNER}}, {"id": ID_A}, {"id": ID_A, "owner": {"id": ""}}],
)
def test_malformed_summaries_fail_closed_on_the_url_path(summary):
    api = FakeAPI([], {ID_A: summary})
    assert code_of(api, {"url": f"https://open.spotify.com/playlist/{ID_A}"}) == "unavailable"


def test_a_url_summary_without_a_name_is_still_accepted():
    api = FakeAPI([], {ID_A: {"id": ID_A, "owner": {"id": OWNER}}})
    assert resolve(api, OWNER, {"url": f"https://open.spotify.com/playlist/{ID_A}"}) == ID_A


def test_provider_exceptions_propagate_for_the_parent_to_map():
    class Boom(Exception):
        pass

    api = FakeAPI([listed(ID_A, "Mix")], {ID_A: Boom("secret playlist name")})
    with pytest.raises(Boom):
        resolve(api, OWNER, {"name": "Mix"})

    class ListBoom(FakeAPI):
        def get_current_user_playlists(self):
            raise Boom("down")

    with pytest.raises(Boom):
        resolve(ListBoom(), OWNER, {"name": "Mix"})


def test_errors_carry_only_the_code_not_names_ids_or_urls():
    url = f"https://open.spotify.com/playlist/{ID_A}"
    for arguments in ({"name": "Secret Name"}, {"url": url}):
        api = api_for(listed(ID_A, "Secret Name", owner="someone"))
        with pytest.raises(MatchError) as caught:
            resolve(api, OWNER, arguments)
        text = f"{caught.value!s} {caught.value!r} {caught.value.args}"
        assert caught.value.code == "not_found"
        assert "Secret" not in text and ID_A not in text and "someone" not in text


def test_error_codes_are_the_closed_set():
    assert ERROR_CODES == ("invalid_input", "not_found", "ambiguous", "unavailable")
    with pytest.raises(AssertionError):
        MatchError("scope_denied")
