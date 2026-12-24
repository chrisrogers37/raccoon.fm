"""The journey report (tests/journey_report.py): what ran, on which screens, and how it ended.

Each case runs a small suite in a nested pytest session (pytester). That session
does not read tests/conftest.py, so ``-p`` loads the plugin into it.
"""

import pytest

HEAD = """
    import pytest
    from tests.journey_report import KnownFailure, NotRefused, NotSaved, WrongTracks

    @pytest.fixture(params=["Desktop", "Phone"])
    def screen(request):
        return request.param

    def known(test):
        return pytest.mark.xfail(raises=KnownFailure, strict=True, reason="issue 7")(test)
"""


@pytest.fixture
def report(pytester):
    """Run a suite of journeys; the exit status, the report's list and its table as {journey: cells}."""

    def run(suite, *args):
        pytester.makepyfile(test_suite=HEAD + suite)
        result = pytester.runpytest("-p", "tests.journey_report", "--journey-report=out/report.md", *args)
        lines = (pytester.path / "out/report.md").read_text().splitlines()
        assert lines[0] == "## Journeys"
        for line in lines:
            assert line in result.outlines, "the terminal shows the same report"
        table = [[cell.strip() for cell in line.strip("|").split("|")] for line in lines if line.startswith("|")]
        return result.ret, [line for line in lines if line.startswith("- ")], {row[0]: row[1:] for row in table[2:]}

    return run


def test_each_journey_is_listed_with_its_result_on_every_screen(report):
    status, summary, table = report("""
    @pytest.mark.journey("Save near the {place}")
    @pytest.mark.parametrize("place", ["start", "end"])
    def test_save(screen, place, record_property):
        record_property("size", "118 playlists")
        record_property("writes", 3 if place == "end" else 0)

    @pytest.mark.journey("Shuffle everything")
    def test_refused(screen, record_property):
        record_property("outcome", "Refused safely")

    def test_that_is_no_journey():
        pass
    """)
    assert status == pytest.ExitCode.OK
    assert summary == ["- Desktop: 3 of 3 run", "- Phone: 3 of 3 run", "- Collection: 118 playlists",
                       "- Passed: 4", "- Refused safely: 2"]
    assert table == {
        "Save near the start": ["Passed", "Passed"],
        "Save near the end": ["Passed (Spotify writes: 3)", "Passed (Spotify writes: 3)"],
        "Shuffle everything": ["Refused safely", "Refused safely"],
    }


def test_what_did_not_run_is_never_reported_as_passed(report):
    status, summary, table = report("""
    @pytest.mark.journey("Left out")
    def test_left_out(screen):
        pass

    @pytest.mark.journey("Skipped")
    def test_skipped(screen):
        pytest.skip("no browser")

    @pytest.fixture
    def untidy():
        yield
        assert not "tidy"

    @pytest.fixture
    def broken(untidy):
        raise RuntimeError("no app")

    @pytest.mark.journey("Broken")
    def test_broken(screen, broken):
        pass

    @pytest.mark.journey("Ran")
    def test_ran(screen):
        pass
    """, "-k", "not (left_out and Phone)")
    assert status == pytest.ExitCode.TESTS_FAILED
    assert summary[:2] == ["- Desktop: 2 of 4 run", "- Phone: 1 of 4 run"]
    assert table == {
        "Left out": ["Passed", "Not run"],
        "Skipped": ["Not run: skipped"] * 2,
        "Broken": ["Not run: FAILED to start"] * 2,
        "Ran": ["Passed", "Passed"],
    }


def test_a_run_cut_short_still_leaves_a_report(report):
    status, _, table = report("""
    @pytest.mark.journey("First")
    def test_first(screen):
        if screen == "Phone":
            pytest.exit("out of time")
    """)
    assert status == pytest.ExitCode.INTERRUPTED
    assert table == {"First": ["Passed", "Not run to the end"]}


FAILURES = {
    "display": ("assert screen == 'a row in view'", "pass", "FAILED: display or navigation"),
    "not saved": ("raise NotSaved", "pass", "FAILED: did not save a change it should"),
    "not refused": ("raise NotRefused", "pass", "FAILED: did not refuse an unsafe change"),
    "wrong tracks": ("raise WrongTracks", "pass", "FAILED: wrong tracks on Spotify"),
    "wrong tracks after a pass": ("pass", "raise WrongTracks", "FAILED: wrong tracks on Spotify"),
    "wrong tracks after a display failure": (
        "assert not screen", "raise WrongTracks", "FAILED: wrong tracks on Spotify",
    ),
    "checks after an unsaved change": (
        "raise NotSaved", "assert not 'tidy'", "FAILED: did not save a change it should",
    ),
    "checks after a missing refusal": (
        "raise NotRefused", "assert not 'tidy'", "FAILED: did not refuse an unsafe change",
    ),
    "wrong tracks after an unsaved change": ("raise NotSaved", "raise WrongTracks", "FAILED: wrong tracks on Spotify"),
    "wrong tracks after a skip": ("pytest.skip()", "raise WrongTracks", "FAILED: wrong tracks on Spotify"),
    "a later failure": ("raise WrongTracks", "assert not 'tidy'", "FAILED: wrong tracks on Spotify"),
    "checks afterwards": ("pass", "assert not 'tidy'", "FAILED: the checks after the journey"),
    "checks after a display failure": (
        "assert not screen", "assert not 'tidy'", "FAILED: the checks after the journey",
    ),
}


@pytest.mark.parametrize("during,after,outcome", FAILURES.values(), ids=FAILURES)
def test_a_failure_says_what_kind_it_is(report, during, after, outcome):
    status, _, table = report(f"""
    @pytest.fixture
    def listener():
        yield
        {after}

    @pytest.mark.journey("Fails")
    def test_fails(listener, screen):
        {during}
    """)
    assert status == pytest.ExitCode.TESTS_FAILED
    assert table == {"Fails": [outcome] * 2}


def test_wrong_tracks_are_named_when_other_checks_afterwards_fail_too(report):
    _, _, table = report("""
    @pytest.fixture
    def fake():
        yield
        assert not "documented"

    @pytest.fixture
    def listener(fake):
        yield
        raise WrongTracks

    @pytest.mark.journey("Fails twice")
    def test_fails(listener, screen):
        pass
    """)
    assert table == {"Fails twice": ["FAILED: wrong tracks on Spotify"] * 2}


def test_two_journeys_cannot_share_a_cell(pytester):
    pytester.makepyfile(test_suite=HEAD + """
    @pytest.mark.journey("Save near the end")
    @pytest.mark.parametrize("copies", [1, 2])
    def test_save(screen, copies):
        pass
    """)
    result = pytester.runpytest("-p", "tests.journey_report")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*two journeys would share one cell of the report: 'Save near the end' on Desktop"])


def test_a_known_failure_names_its_issue_and_excuses_nothing_else(report):
    status, _, table = report("""
    @known
    @pytest.mark.journey("Known")
    def test_known(screen):
        raise KnownFailure("still broken")

    @known
    @pytest.mark.journey("Fixed on a phone")
    def test_fixed(screen):
        if screen == "Desktop":
            raise KnownFailure("still broken")

    @known
    @pytest.mark.journey("Broken otherwise")
    def test_otherwise(screen):
        assert not screen
    """)
    assert status == pytest.ExitCode.TESTS_FAILED
    assert table == {
        "Known": ["Known failure: issue 7"] * 2,
        "Fixed on a phone": ["Known failure: issue 7", "FAILED: a known failure now passes, so remove its mark"],
        "Broken otherwise": ["FAILED: display or navigation"] * 2,
    }


def test_a_run_without_journeys_has_no_report(pytester):
    pytester.makepyfile(test_suite="def test_it():\n    pass\n")
    result = pytester.runpytest("-p", "tests.journey_report", "--journey-report=report.md")
    result.assert_outcomes(passed=1)
    result.stdout.no_fnmatch_line("*journey report*")
    assert not (pytester.path / "report.md").exists()
