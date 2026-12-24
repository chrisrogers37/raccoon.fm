"""A report of which journeys ran, at which screen sizes, and how each one ended.

A journey is a test marked ``@pytest.mark.journey("what the listener does")``
with a ``screen`` parameter. The title may name the test's other parameters in
braces. A run that collects journeys prints the report under its results, and
``--journey-report=FILE`` also writes it as Markdown. The file is rewritten
after every test, so a run that is cut short still leaves a report, with what
it had not reached under "Not run".

Whether a journey was run is read from pytest and never from the test. A test
adds the rest with ``record_property``: "outcome", when a pass means something
narrower than success, such as a safe refusal, plus "size" and "writes". A
failure is described by the exception's ``journey_outcome``. Any other failure
during the journey is one of display or navigation.

``tests/conftest.py`` registers this module (``pytest_plugins``). A run without
journeys is unchanged.
"""

from collections import Counter
from pathlib import Path

import pytest

PASSED = "Passed"
NOT_RUN = "Not run"  # and any longer text that starts with it
DISPLAY = "FAILED: display or navigation"


class WrongTracks(AssertionError):
    """Spotify holds something other than what the listener reviewed."""

    journey_outcome = "FAILED: wrong tracks on Spotify"


class NotSaved(AssertionError):
    """The app refused, or did not finish, a change it should save."""

    journey_outcome = "FAILED: did not save a change it should"


class NotRefused(AssertionError):
    """The app offered a change it cannot make safely."""

    journey_outcome = "FAILED: did not refuse an unsafe change"


class KnownFailure(AssertionError):
    """The one check a journey's strict xfail mark expects to fail (``raises=KnownFailure``)."""


def _outcome(error, usual):
    """How the report describes a failure. Several fixtures can fail after one journey, in one group."""
    while isinstance(error, BaseExceptionGroup):
        error = (error.subgroup(WrongTracks) or error).exceptions[0]
    return getattr(error, "journey_outcome", usual)


def pytest_addoption(parser):
    parser.addoption("--journey-report", metavar="FILE", help="Also write the journey report to FILE, as Markdown.")


def pytest_configure(config):
    config.addinivalue_line("markers", "journey(title): a listener's journey, listed in the journey report")
    config.pluginmanager.register(JourneyReport(config.getoption("journey_report")), "journey-report")


class JourneyReport:
    """The journeys of one run, in collection order."""

    def __init__(self, path):
        self.path = Path(path) if path else None
        self.rows = {}  # test ID -> what the report says about it

    @pytest.hookimpl(tryfirst=True)  # before -k and -m leave any out
    def pytest_collection_modifyitems(self, items):
        for item in items:
            if mark := item.get_closest_marker("journey"):
                params = item.callspec.params
                title, screen = mark.args[0].format(**params), str(params["screen"])
                if any((row["journey"], row["screen"]) == (title, screen) for row in self.rows.values()):
                    raise pytest.UsageError(f"two journeys would share one cell of the report: {title!r} on {screen}")
                self.rows[item.nodeid] = {
                    "journey": title, "screen": screen, "outcome": NOT_RUN, "size": "", "writes": "",
                }

    def pytest_collection_finish(self):
        self._write()

    def pytest_runtest_logstart(self, nodeid):
        if nodeid in self.rows:
            self.rows[nodeid]["outcome"] = f"{NOT_RUN} to the end"
            self._write()

    @pytest.hookimpl(wrapper=True, tryfirst=True)  # outside the hook that marks expected failures
    def pytest_runtest_makereport(self, item, call):
        report = yield
        if (row := self.rows.get(item.nodeid)) is not None:
            row.update({name: str(value) for name, value in report.user_properties if name in ("size", "writes")})
            self._judge(row, report, call)
        return report

    def _judge(self, row, report, call):
        if report.failed:
            if report.when == "setup":
                outcome = f"{NOT_RUN}: FAILED to start"
            elif call.excinfo is None:  # a strict xfail that passed
                outcome = "FAILED: a known failure now passes, so remove its mark"
            else:
                usual = DISPLAY if report.when == "call" else "FAILED: the checks after the journey"
                outcome = _outcome(call.excinfo.value, usual)
            # Wrong tracks say most, whenever they are found. Any other failure after the journey replaces only a
            # pass or a display failure, never a more exact one, and never makes a journey that did not run count.
            earlier = row["outcome"]
            exact = earlier.startswith(NOT_RUN) or ("FAILED" in earlier and earlier != DISPLAY)
            if outcome == WrongTracks.journey_outcome or report.when != "teardown" or not exact:
                row["outcome"] = outcome
        elif hasattr(report, "wasxfail"):
            row["outcome"] = f"Known failure: {report.wasxfail.removeprefix('reason: ')}"
        elif report.skipped:
            row["outcome"] = f"{NOT_RUN}: skipped"
        elif report.when == "call":
            row["outcome"] = dict(report.user_properties).get("outcome", PASSED)

    def pytest_runtest_logfinish(self):
        self._write()

    def _write(self):
        if self.path and self.rows:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text("\n".join(self.lines()) + "\n")

    def lines(self):
        """The report as Markdown: a row for each journey and a column for each screen."""
        rows = list(self.rows.values())
        screens = list(dict.fromkeys(row["screen"] for row in rows))
        ran = Counter(row["screen"] for row in rows if not row["outcome"].startswith(NOT_RUN))
        planned = Counter(row["screen"] for row in rows)
        table = {row["journey"]: {} for row in rows}
        for row in rows:
            writes = f" (Spotify writes: {row['writes']})" if row["writes"] not in ("", "0") else ""
            table[row["journey"]][row["screen"]] = row["outcome"] + writes
        return [
            "## Journeys", "",
            *(f"- {screen}: {ran[screen]} of {planned[screen]} run" for screen in screens),
            *(f"- Collection: {size}" for size in dict.fromkeys(row["size"] for row in rows if row["size"])),
            *(f"- {outcome}: {count}" for outcome, count in Counter(row["outcome"] for row in rows).items()),
            "", f"| Journey | {' | '.join(screens)} |", f"| --- |{' --- |' * len(screens)}",
            *(f"| {title} | {' | '.join(cells.get(screen, 'No such check') for screen in screens)} |"
              for title, cells in table.items()),
        ]

    @pytest.hookimpl(trylast=True)
    def pytest_terminal_summary(self, terminalreporter):
        if self.rows:
            terminalreporter.write_sep("=", "journey report")
            for line in self.lines():
                terminalreporter.write_line(line)
