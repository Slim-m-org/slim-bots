"""What `run_cli` prints: one line with time, level and bot, repeats counted, secrets blanked, and nobody else's setup touched."""

import io
import logging
import re

import httpx
import pytest

from slimbots import Bot, logs, setup_logging

LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[+-]\d{4} (\w+) +(\S+)  (.*)$")


class Terminal:
    """A fresh program: a root logger without handlers (pytest adds its own before each test) and its stderr."""

    def __init__(self, monkeypatch):
        self._monkeypatch = monkeypatch
        self._out = io.StringIO()
        self.root = logging.getLogger()

    def open(self, program="/srv/greeter/bot.py", level=None):
        self._monkeypatch.setattr(self.root, "handlers", [])
        self.root.setLevel(logging.WARNING)
        self._monkeypatch.setattr("sys.stderr", self._out)
        self._monkeypatch.setattr("sys.argv", [program])
        self._monkeypatch.delenv("SLIMM_LOG_LEVEL", raising=False)
        if level is not None:
            self._monkeypatch.setenv("SLIMM_LOG_LEVEL", level)

    def start(self, **options):
        self.open(**options)
        assert setup_logging() is True

    def raw(self):
        return self._out.getvalue().splitlines()

    def lines(self):
        """`(level, bot, message)` of each line."""
        return [LINE.match(line).groups() for line in self.raw()]

    def messages(self):
        return [message for _, _, message in self.lines()]


@pytest.fixture
def terminal(monkeypatch):
    fresh = Terminal(monkeypatch)
    level = fresh.root.level
    yield fresh
    fresh.root.setLevel(level)


def test_a_line_has_time_level_bot_and_message(terminal):
    terminal.start()
    logging.getLogger("slimbots.bot").warning("no answer from %s", "a server")
    assert terminal.lines() == [("WARNING", "greeter", "no answer from a server")]


def test_a_bots_own_info_lines_show_whichever_logger_it_uses(terminal):
    terminal.start()
    Bot().log.info("posted a card")
    logging.getLogger("tickets").info("opened a ticket")
    logging.getLogger("tickets").debug("not asked for")
    assert terminal.messages() == ["posted a card", "opened a ticket"]


def test_an_installed_library_shows_from_warning_up(terminal):
    terminal.start()
    source = "/usr/lib/python3/site-packages/httpx/_client.py"
    logger = logging.getLogger("httpx")
    logger.handle(logger.makeRecord("httpx", logging.INFO, source, 1, "GET https://x/?q=1", (), None))
    logger.handle(logger.makeRecord("httpx", logging.WARNING, source, 1, "odd answer", (), None))
    assert terminal.messages() == ["odd answer"]


def test_the_real_httpx_stays_quiet_even_at_debug(terminal):
    terminal.start(level="debug")
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200))) as client:
        client.get("https://x.example/videos?id=7")
    Bot().log.debug("asked for")
    assert terminal.messages() == ["asked for"]


@pytest.mark.parametrize("level, shown", [("warning", ["w"]), ("INFO", ["i", "w"]), ("debug", ["d", "i", "w"]), ("", ["i", "w"])])
def test_the_level_comes_from_the_environment(terminal, level, shown):
    terminal.start(level=level)
    log = Bot().log
    log.debug("d")
    log.info("i")
    log.warning("w")
    assert terminal.messages() == shown


def test_an_unknown_level_word_is_named_and_info_is_used(terminal):
    terminal.start(level="loud")
    Bot().log.info("still here")
    said, still = terminal.messages()
    assert "SLIMM_LOG_LEVEL" in said and "loud" in said and still == "still here"


def test_a_program_with_its_own_logging_is_left_alone(terminal):
    terminal.open()
    mine = logging.StreamHandler(io.StringIO())
    terminal.root.addHandler(mine)
    assert setup_logging() is False
    assert terminal.root.handlers == [mine] and terminal.root.level == logging.WARNING


def test_a_logger_with_a_handler_of_its_own_is_not_printed_twice(terminal):
    terminal.start()
    out = io.StringIO()
    mine = logging.getLogger("mybot")
    handler = logging.StreamHandler(out)
    mine.addHandler(handler)
    try:
        mine.warning("from the top")
        logging.getLogger("mybot.polls").warning("from below")
        logging.getLogger("elsewhere").warning("not mine")
    finally:
        mine.removeHandler(handler)
    assert out.getvalue().split("\n") == ["from the top", "from below", ""]
    assert terminal.messages() == ["not mine"]


@pytest.mark.parametrize("level, swallow", [(logging.NOTSET, logging.NullHandler()), (logging.ERROR, logging.StreamHandler(io.StringIO()))])
def test_a_handler_that_does_not_print_a_line_does_not_hide_it(terminal, level, swallow):
    terminal.start()
    package = logging.getLogger("some_package")
    swallow.setLevel(level)
    package.addHandler(swallow)
    try:
        package.warning("worth reading")
    finally:
        package.removeHandler(swallow)
    assert terminal.messages() == ["worth reading"]


def test_the_own_lines_of_a_bot_installed_as_a_package_show(terminal):
    terminal.start()
    log = Bot().log
    log.handle(log.makeRecord(log.name, logging.INFO, "/usr/lib/python3/site-packages/mybot/main.py", 1, "posted a card", (), None))
    assert terminal.messages() == ["posted a card"]


def test_making_a_bot_sets_nothing_up(terminal):
    terminal.open()
    Bot()
    assert terminal.root.handlers == []


def test_run_cli_sets_logging_up_and_can_be_told_not_to(terminal, monkeypatch):
    terminal.open()
    monkeypatch.setattr(Bot, "run", lambda self: 0)
    with pytest.raises(SystemExit):
        Bot().run_cli(logs=False)
    assert terminal.root.handlers == []
    with pytest.raises(SystemExit):
        Bot().run_cli()
    assert len(terminal.root.handlers) == 1


def test_the_same_line_is_printed_the_1st_10th_and_100th_time_with_its_count(terminal):
    terminal.start()
    for _ in range(100):
        logging.getLogger("slimbots").warning("cannot save")
    first, tenth, hundredth = terminal.messages()
    assert first == "cannot save"
    assert re.fullmatch(r"cannot save \(10 times since \d\d \w+ \d\d:\d\d\)", tenth)
    assert "(100 times since " in hundredth


def test_a_quiet_day_starts_the_count_again():
    repeats = logs.Repeats()

    def seen_at(second):
        record = logging.LogRecord("a", logging.WARNING, "f", 1, "gone", (), None)
        record.created = second
        return repeats.filter(record)

    assert [seen_at(0), seen_at(10), seen_at(20 + logs.QUIET_SECONDS)] == [True, False, True]


def test_two_bugs_behind_one_message_stay_two(terminal):
    terminal.start()

    def first():
        raise KeyError("a")

    def second():
        raise KeyError("a")

    for raiser in (first, second):
        try:
            raiser()
        except KeyError:
            logging.getLogger("slimbots").exception("a command failed")
    assert sum("a command failed" in line for line in terminal.raw()) == 2


def test_the_memory_of_repeats_is_bounded():
    repeats = logs.Repeats()
    for number in range(logs.MAX_KINDS * 2):
        repeats.filter(logging.LogRecord("a", logging.WARNING, "f", 1, f"message {number}", (), None))
    assert len(repeats._seen) == logs.MAX_KINDS


@pytest.mark.parametrize("text", [
    "sent hunter2hunter2 to it",
    "authorization: Bearer abc.def-ghi",
    "GET https://x.example/v?id=1&key=AIzaSyD-abc",
    "GET https://x.example/v?access_token=qwertyuiop",
    "token slimbot_abcdef123456",
    "cannot open https://nick:swordfish@x.example/feed",
])
def test_secrets_are_blanked(terminal, monkeypatch, text):
    monkeypatch.setenv("RCON_PASSWORD", "hunter2hunter2")
    terminal.start()
    logging.getLogger("slimbots").warning(text)
    (line,) = terminal.messages()
    assert "[hidden]" in line
    for secret in ("hunter2", "abc.def-ghi", "AIzaSyD", "qwertyuiop", "abcdef123456", "swordfish"):
        assert secret not in line


def test_a_secret_in_a_traceback_is_blanked_too(terminal, monkeypatch):
    monkeypatch.setenv("STEAM_API_KEY", "0123456789ABCDEF")
    terminal.start()
    try:
        raise RuntimeError("refused 0123456789ABCDEF")
    except RuntimeError:
        logging.getLogger("slimbots").exception("a lookup failed")
    text = "\n".join(terminal.raw())
    assert "0123456789ABCDEF" not in text and "RuntimeError: refused [hidden]" in text


def test_a_folder_that_names_nothing_gives_way_to_the_accounts_name(terminal):
    terminal.start(program="/app/bot.py")
    logging.getLogger("slimbots").warning("before")
    logs.name_nameless("roles")
    logging.getLogger("slimbots").warning("after")
    assert [bot for _, bot, _ in terminal.lines()] == ["bot", "roles"]


def test_a_named_folder_keeps_its_name(terminal):
    terminal.start()
    logs.name_nameless("someone")
    logging.getLogger("slimbots").warning("hello")
    assert [bot for _, bot, _ in terminal.lines()] == ["greeter"]
