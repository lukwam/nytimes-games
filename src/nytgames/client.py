"""NYT Games clients.

`NYTGamesClient` is synchronous and `AsyncNYTGamesClient` is its asyncio
twin: same methods, same arguments, same results, but awaited. Both run the
operations defined once in `_Operations`.
"""

import datetime
import json
import re
import zoneinfo
from typing import Any
from typing import Iterable
from typing import Mapping

import httpx
from bs4 import BeautifulSoup

from nytgames import __version__
from nytgames.exceptions import NYTGamesHTTPError
from nytgames.exceptions import NYTGamesNoProfileError
from nytgames.exceptions import NYTGamesNotFoundError
from nytgames.exceptions import NYTGamesParseError
from nytgames.models import ArchiveGame
from nytgames.models import ArchivePuzzle
from nytgames.models import BadgeGame
from nytgames.models import BonusPuzzleListing
from nytgames.models import BonusSudokuPuzzle
from nytgames.models import BonusWeek
from nytgames.models import ConnectionsLatest
from nytgames.models import ConnectionsPuzzle
from nytgames.models import CrosswordGame
from nytgames.models import CrosswordOracle
from nytgames.models import CrosswordPublishType
from nytgames.models import CrosswordPuzzle
from nytgames.models import CrosswordPuzzleListItem
from nytgames.models import CrosswordPuzzlesList
from nytgames.models import LetterBoxedPuzzle
from nytgames.models import Player
from nytgames.models import SpellingBeeGameData
from nytgames.models import SpellingBeeGameDay
from nytgames.models import SpellingBeeLatest
from nytgames.models import SpellingBeePuzzle
from nytgames.models import StrandsLatest
from nytgames.models import StrandsPuzzle
from nytgames.models import TrophyCase
from nytgames.models import WordleBotAnalysis
from nytgames.models import WordleBotSummary
from nytgames.models import WordleInOneLatest
from nytgames.models import WordleInOnePuzzle
from nytgames.models import WordlePuzzle
from nytgames.models import WordlePuzzlesList
from nytgames.models import parse
from nytgames.models import parse_list
from nytgames.transport import NYT_BASE_URL
from nytgames.transport import Operation
from nytgames.transport import Request
from nytgames.transport import Settings
from nytgames.transport import run_async
from nytgames.transport import run_sync

WORDLEBOT_URL = "https://www.nytimes.com/svc/int/run/cubby/public-api/v1/responses/wordlebot/reader"
WORDLEBOT_SUMMARY_URL = "https://static01.nyt.com/newsgraphics/2022/wordlebot/{solution}-{date}/summary.json"
# NYT's games archive returns at most 31 days per request.
ARCHIVE_DAYS = 31
NYT_TIMEZONE = zoneinfo.ZoneInfo("America/New_York")
STATE_BATCH = 30  # the most puzzle IDs a saved game state request takes
BADGE_GAMES = tuple(game.value for game in BadgeGame)
USER_AGENT = f"nytimes-games/{__version__} (+https://github.com/lukwam/nytimes-games)"

Cookies = Mapping[str, str] | Iterable[Mapping[str, Any]] | str | None
PuzzleIds = int | str | Iterable[int | str] | None
BonusPuzzle = WordleInOnePuzzle | ConnectionsPuzzle | StrandsPuzzle | BonusSudokuPuzzle | CrosswordPuzzle


def nyt_today() -> datetime.date:
    """Return today's date in New York, which is when NYT puzzles change."""
    return datetime.datetime.now(NYT_TIMEZONE).date()


def join_puzzle_ids(puzzle_ids: PuzzleIds) -> str | None:
    """Return puzzle IDs as the comma separated string NYT expects."""
    if puzzle_ids is None or isinstance(puzzle_ids, (int, str)):
        return None if puzzle_ids is None else str(puzzle_ids)
    return ",".join(str(puzzle_id) for puzzle_id in puzzle_ids)


COOKIE_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
COOKIE_VALUE_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f;]")


def parse_cookies(cookies: Cookies) -> dict[str, str]:
    """Return cookies as a dict.

    Accepts a dict of cookie names to values, a list of cookie objects with
    `name` and `value` keys (the Cookie-Editor JSON export format), either of
    those as a JSON string, or a `Cookie` header string such as
    `"NYT-S=...; nyt-a=..."`.

    Raises ValueError for cookies that can't be sent, without including any
    cookie values in the message.
    """
    if not cookies:
        return {}
    if isinstance(cookies, str):
        text = cookies.strip()
        if text.startswith(("[", "{")):
            try:
                return parse_cookies(json.loads(text))
            except json.JSONDecodeError:
                raise ValueError("The cookies look like JSON but couldn't be read as JSON") from None
        parsed = {}
        for part in text.split(";"):
            name, sep, value = part.strip().partition("=")
            if sep:
                parsed[name.strip()] = value.strip()
        return check_cookies(parsed)
    if isinstance(cookies, Mapping):
        return check_cookies({str(k): str(v) for k, v in cookies.items()})
    try:
        return check_cookies({str(c["name"]): str(c["value"]) for c in cookies})
    except (KeyError, TypeError):
        raise ValueError("Cookie lists need a name and value for each cookie") from None


def check_cookies(cookies: dict[str, str]) -> dict[str, str]:
    """Raise ValueError if any cookie can't be sent in a Cookie header.

    The message names the cookie but never includes its value.
    """
    for name, value in cookies.items():
        if not COOKIE_NAME.match(name):
            raise ValueError("A cookie has an invalid name (cookie values aren't shown)")
        if COOKIE_VALUE_FORBIDDEN.search(value):
            raise ValueError(
                f"The {name} cookie's value has characters that can't be sent "
                "(such as line breaks or semicolons); its value isn't shown"
            )
    return cookies


def get_game_data(body: str | bytes, name: str = "Spelling Bee") -> dict | None:
    """Get Game Data from a game page's window.gameData script."""
    soup = BeautifulSoup(body, "html.parser")
    script_tag = soup.find("script", string=re.compile(r"window\.gameData\s*="))
    if script_tag:
        script_content = script_tag.string
        if script_content and script_content.startswith("window.gameData = {"):
            try:
                return json.loads(script_content[len("window.gameData = ") :])
            except json.JSONDecodeError:
                raise NYTGamesParseError(f"The {name} page's game data isn't valid JSON") from None
    return None


class _Operations:
    """Every request the clients make, written once as generators (see
    nytgames.transport). NYTGamesClient and AsyncNYTGamesClient run them."""

    def __init__(
        self,
        cookies: Cookies = None,
        user_agent: str = USER_AGENT,
        retries: int = 3,
        backoff: float = 0.5,
        base_url: str = NYT_BASE_URL,
    ):
        self._settings = Settings(parse_cookies(cookies), user_agent, retries, backoff, base_url.rstrip("/"))

    @property
    def cookies(self) -> dict[str, str]:
        """The cookies the client sends to NYT, parsed into a dict."""
        return self._settings.cookies

    # Archive
    def _op_archive(
        self,
        game: ArchiveGame | str,
        date_start: str,
        date_end: str,
    ) -> Operation[list[ArchivePuzzle]]:
        """Return the puzzles published between two dates (YYYY-MM-DD), inclusive.

        `game` is connections, strands, wordle, crossword_daily, crossword_mini,
        crossword_midi or crossword_bonus. Each puzzle has its ID and print date, so this is the
        quickest way to find puzzle IDs for the game state methods. Doesn't
        need cookies. Future dates are not included.

        A date can have two puzzles (a special puzzle alongside the daily);
        both are returned, so print dates can repeat.

        NYT returns at most 31 puzzles per request, so ranges are fetched 31
        days at a time, and a window that hits the limit is split and fetched
        again so no date is dropped.
        """
        game = ArchiveGame(game).value
        start = datetime.date.fromisoformat(date_start)
        end = datetime.date.fromisoformat(date_end)
        puzzles: dict[int, ArchivePuzzle] = {}
        while start <= end:
            window_end = min(start + datetime.timedelta(days=ARCHIVE_DAYS - 1), end)
            for puzzle in (yield from self._archive_window(game, start, window_end)):
                puzzles.setdefault(puzzle.id, puzzle)
            start = window_end + datetime.timedelta(days=1)
        return sorted(puzzles.values(), key=lambda puzzle: (puzzle.print_date, puzzle.id))

    def _archive_window(self, game: str, start: datetime.date, end: datetime.date) -> Operation[list[ArchivePuzzle]]:
        """Fetch one window, splitting it if NYT's 31 puzzle limit may have cut it short."""
        try:
            response = yield Request(f"/svc/games/v1/archive/{game}/{start}/{end}")
        except NYTGamesHTTPError as error:
            # NYT moves the end back to its latest puzzle, so a window that
            # starts after it is "end before start": there are no puzzles.
            if error.status_code == 400 and error.response is not None and "end before start" in error.response.text:
                return []
            raise
        if not isinstance(response, list):
            parse_list(ArchivePuzzle, response)  # raises NYTGamesParseError
        if len(response) < ARCHIVE_DAYS or start == end:
            return parse_list(ArchivePuzzle, response)
        middle = start + (end - start) // 2
        return (yield from self._archive_window(game, start, middle)) + (
            yield from self._archive_window(game, middle + datetime.timedelta(days=1), end)
        )

    # Badges
    def _op_trophy_case(self, game: BadgeGame | str) -> Operation[TrophyCase]:
        """Return every badge for a game, earned or not, with your progress.

        `game` is wordleV2, connections, strands or spelling_bee. Requires
        the NYT-S cookie. This is the NYT Games app's trophy case; the saved
        game state methods only include the three badges on your shelf.
        """
        game = BadgeGame(game).value
        return parse(TrophyCase, (yield Request(f"/svc/games/badges/trophy-case/{game}")))

    def _op_badges(self, games: Iterable[BadgeGame | str] = BADGE_GAMES) -> Operation[TrophyCase]:
        """Return every badge for each game (default: all four), in one
        TrophyCase keyed by game. Makes one request per game.

        Names, descriptions and artwork are in each badge's `info`.
        """
        result = TrophyCase()
        for game in games:
            case = yield from self._op_trophy_case(game)
            result.user_id = result.user_id or case.user_id
            result.trophies.update(case.trophies)
        return result

    # Bonus Puzzles
    def _op_bonus_week(self, date: str) -> Operation[BonusWeek]:
        """Return the week's Bonus Puzzles drop that includes a date (YYYY-MM-DD).

        Drops come out on Wednesdays, starting 2026-08-26 (earlier dates
        return that first week), and NYT serves the next week's drop early.
        """
        response = yield Request(f"/svc/games/bonus/week/v1/{date}.json")
        if not isinstance(response, dict) or not isinstance(response.get("bonus_puzzles_week"), dict):
            raise NYTGamesParseError("NYT's bonus week response has no bonus_puzzles_week")
        return parse(BonusWeek, response["bonus_puzzles_week"])

    def _op_bonus_weeks(self, date_start: str, date_end: str) -> Operation[list[BonusWeek]]:
        """Return each week's Bonus Puzzles drop between two dates, oldest
        first, up to the latest published week. Makes one request per week."""
        weeks = [(yield from self._op_bonus_week(date_start))]
        while True:
            next_drop = weeks[-1].next_drop
            if not next_drop or next_drop > date_end or next_drop <= weeks[-1].drop_date:
                return weeks
            try:
                week = yield from self._op_bonus_week(next_drop)
            except NYTGamesNotFoundError:  # not published yet
                return weeks
            if week.drop_date <= weeks[-1].drop_date:
                return weeks
            weeks.append(week)

    def _op_bonus_puzzle(self, listing: BonusPuzzleListing) -> Operation[BonusPuzzle]:
        """Return a bonus puzzle from its listing in a BonusWeek: a
        WordleInOnePuzzle, ConnectionsPuzzle, StrandsPuzzle, BonusSudokuPuzzle
        or CrosswordPuzzle."""
        if listing.game == "wordle-in-one":
            return (yield from self._op_wordle_in_one(listing.slug))
        if listing.game == "connections":
            return (yield from self._op_connections_bonus(listing.slug))
        if listing.game == "strands":
            return (yield from self._op_strands_bonus(listing.slug))
        if listing.game == "sudoku":
            return (yield from self._op_sudoku_bonus(listing.slug, variant=listing.variant or "sixy"))
        if listing.game == "crossword":
            return (yield from self._op_crossword_by_id(listing.id))
        raise ValueError(f"Unknown bonus puzzle game: {listing.game}")

    def _op_sudoku_bonus(self, slug: str, variant: str = "sixy") -> Operation[BonusSudokuPuzzle]:
        """Return a bonus Sudoku puzzle (such as Sixy Sudoku) by its slug."""
        page = yield Request(f"/games/bonus/sudoku/{variant}/{slug}", kind="text")
        game_data = get_game_data(page, "bonus Sudoku")
        if not isinstance(game_data, dict) or not isinstance(game_data.get("bonus"), dict):
            raise NYTGamesParseError("Bonus Sudoku game data not found in the page")
        return parse(BonusSudokuPuzzle, game_data["bonus"])

    def _op_wordle_in_one(self, slug: str) -> Operation[WordleInOnePuzzle]:
        """Return a Wordle in 1 bonus puzzle by its slug (e.g. 2026-10-07-8)."""
        return parse(WordleInOnePuzzle, (yield Request(f"/svc/wordle-in-one/v1/bonus/{slug}.json")))

    def _op_connections_bonus(self, slug: str) -> Operation[ConnectionsPuzzle]:
        """Return a Connections bonus puzzle (Connections 3x3) by its slug."""
        return parse(ConnectionsPuzzle, (yield Request(f"/svc/connections/v2/bonus/{slug}.json")))

    def _op_strands_bonus(self, slug: str) -> Operation[StrandsPuzzle]:
        """Return a Strands bonus puzzle (Colorful Strands) by its slug."""
        return parse(StrandsPuzzle, (yield Request(f"/svc/strands/v2/bonus/{slug}.json")))

    def _op_wordle_in_one_latest(self, puzzle_ids: PuzzleIds = None) -> Operation[WordleInOneLatest]:
        """Return the user's saved Wordle in 1 games.

        `puzzle_ids` is a puzzle ID (the listing's `id`), a comma separated
        string or a list of up to 30 IDs. `states` only includes puzzles the
        user has played.
        """
        response = yield Request(
            "/svc/games/state/wordle_in_one/latests",
            params={"puzzle_ids": join_puzzle_ids(puzzle_ids)},
        )
        return parse(WordleInOneLatest, response)

    # Connections
    def _op_connections(self, date: str) -> Operation[ConnectionsPuzzle]:
        """Return the Connections puzzle for a date (YYYY-MM-DD)."""
        return parse(ConnectionsPuzzle, (yield Request(f"/svc/connections/v2/{date}.json")))

    def _op_connections_latest(self, puzzle_ids: PuzzleIds = None, bonus: bool = False) -> Operation[ConnectionsLatest]:
        """Return the user's latest Connections game states.

        `puzzle_ids` is a puzzle ID, a comma separated string or a list of up
        to 30 IDs. `states` only includes puzzles the user has played. Set
        `bonus` for bonus puzzles (Connections 3x3).
        """
        game = "connections_bonus" if bonus else "connections"
        response = yield Request(
            f"/svc/games/state/{game}/latests",
            params={"puzzle_ids": join_puzzle_ids(puzzle_ids)},
        )
        return parse(ConnectionsLatest, response)

    # Crosswords
    def _op_crossword(
        self,
        publish_type: CrosswordPublishType | str = CrosswordPublishType.daily,
        date: str | None = None,
    ) -> Operation[CrosswordPuzzle]:
        """Return a crossword puzzle.

        `publish_type` is one of daily, mini, midi or bonus. Returns today's
        puzzle if `date` is not set (bonus puzzles require a date).
        """
        publish_type = CrosswordPublishType(publish_type).value
        path = f"/svc/crosswords/v6/puzzle/{publish_type}"
        path = f"{path}/{date}.json" if date else f"{path}.json"
        return parse(CrosswordPuzzle, (yield Request(path)))

    def _op_crossword_by_id(self, puzzle_id: int | str) -> Operation[CrosswordPuzzle]:
        """Return a crossword of any type by its puzzle ID.

        Use it for dates with more than one puzzle, where crossword(date)
        returns only one of them (archive() lists both).
        """
        return parse(CrosswordPuzzle, (yield Request(f"/svc/crosswords/v6/puzzle/{puzzle_id}.json")))

    def _op_crossword_puzzles(
        self,
        publish_type: CrosswordPublishType | str | None = None,
        sort_order: str | None = None,
        sort_by: str | None = None,
        date_start: str | None = None,
        date_end: str | None = None,
    ) -> Operation[CrosswordPuzzlesList]:
        """Return the crosswords published between two dates, with the user's progress.

        `publish_type` is daily (the default), mini, midi or bonus. Dates are
        YYYY-MM-DD; `date_end` defaults to today in New York and `date_start`
        to a week before `date_end`. `sort_order` is asc (the default) or
        desc, by print date; `sort_by` can only be print_date.

        The puzzles come from the games archive, so there's no limit on the
        range. With the NYT-S cookie, the solved status, percent filled and
        star come from the saved game states; without it they're left at
        their defaults. The archive has no title, version or format type, so
        those are None.
        """
        kind = CrosswordPublishType(publish_type or CrosswordPublishType.daily).value
        if sort_order not in (None, "asc", "desc"):
            raise ValueError(f"sort_order must be asc or desc, not {sort_order!r}")
        if sort_by not in (None, "print_date"):
            raise ValueError(f"sort_by can only be print_date, not {sort_by!r}")
        end = datetime.date.fromisoformat(date_end) if date_end else nyt_today()
        start = datetime.date.fromisoformat(date_start) if date_start else end - datetime.timedelta(days=6)
        puzzles = yield from self._op_archive(f"crossword_{kind}", start.isoformat(), end.isoformat())
        progress = {}
        if "NYT-S" in self._settings.cookies:
            ids = [puzzle.id for puzzle in puzzles]
            for i in range(0, len(ids), STATE_BATCH):
                game = yield from self._op_crossword_game(ids[i : i + STATE_BATCH], kind)
                progress.update({int(state.puzzle_id): state.game_data for state in game.states})
        results = []
        for puzzle in puzzles:
            data = progress.get(puzzle.id)
            results.append(
                CrosswordPuzzleListItem(
                    author=puzzle.byline,
                    editor=puzzle.editor,
                    percent_filled=round(100 * (data.completionFraction or 0)) if data else 0,
                    print_date=puzzle.print_date,
                    publish_type=kind,
                    puzzle_id=puzzle.id,
                    solved=bool(data and data.firstSolve),
                    star=data.star if data else None,
                )
            )
        if sort_order == "desc":
            results.reverse()
        return CrosswordPuzzlesList(results=results)

    def _op_crossword_game(
        self,
        puzzle_id: PuzzleIds,
        publish_type: CrosswordPublishType | str = CrosswordPublishType.daily,
    ) -> Operation[CrosswordGame]:
        """Return the user's saved game state for one or more crossword puzzles.

        `puzzle_id` is a puzzle ID, a comma separated string or a list of up
        to 30 IDs. `states` only includes puzzles the user has played.
        """
        publish_type = CrosswordPublishType(publish_type).value
        response = yield Request(
            f"/svc/games/state/crossword_{publish_type}/latests",
            params={"puzzle_ids": join_puzzle_ids(puzzle_id)},
        )
        return parse(CrosswordGame, response)

    def _op_crossword_oracle(
        self,
        publish_type: CrosswordPublishType | str = CrosswordPublishType.daily,
    ) -> Operation[CrosswordOracle]:
        """Return the current and next crossword puzzle (daily, mini or midi)."""
        publish_type = CrosswordPublishType(publish_type).value
        return parse(CrosswordOracle, (yield Request(f"/svc/crosswords/v2/oracle/{publish_type}.json")))

    # Player
    def _op_player_stats(self) -> Operation[Player]:
        """Return the user's stats for every game they have played.

        Requires the NYT-S cookie. Includes the user's NYT user ID. Raises
        NYTGamesNoProfileError for accounts that have never played a game
        while signed in, which have no NYT Games profile yet.
        """
        response = yield Request(
            "/svc/games/state/wordleV2/latests",
            params={"puzzle_ids": "0"},
        )
        if not isinstance(response, dict) or not response.get("player"):
            raise NYTGamesNoProfileError(
                "This NYT account has no NYT Games profile yet; NYT creates one when the "
                "account first plays a game while signed in"
            )
        return parse(Player, response["player"])

    # Letter Boxed
    def _op_letter_boxed(self, date: str) -> Operation[LetterBoxedPuzzle]:
        """Return the Letter Boxed puzzle for a date (YYYY-MM-DD).

        Puzzles are available from 2018-12-17, and NYT also serves the next day
        or two ahead of time. A few early dates have no puzzle (2018-12-21 to
        2019-01-05 and 2019-01-25) and raise NYTGamesNotFoundError.
        """
        return parse(LetterBoxedPuzzle, (yield Request(f"/svc/letter-boxed/v1/{date}.json")))

    # Spelling Bee
    def _op_spelling_bee(self) -> Operation[SpellingBeeGameData]:
        """Return the current Spelling Bee data scraped from the game page.

        Raises ValueError if the page does not contain the game data.
        """
        page = yield Request("/puzzles/spelling-bee", kind="text")
        game_data = get_game_data(page)
        if game_data is None:
            raise NYTGamesParseError("Spelling Bee game data not found in the page")
        return parse(SpellingBeeGameData, game_data)

    def _op_spelling_bee_puzzle(self, date: str) -> Operation[SpellingBeeGameDay]:
        """Return the Spelling Bee puzzle for a date (YYYY-MM-DD).

        Puzzles are available from 2018-05-06, and NYT also serves the next
        day ahead of time. The result has the same shape as the game page
        puzzles from spelling_bee_puzzles(), including the full word list, so
        it works with spelling_bee_hints(). Dates without a puzzle raise
        NYTGamesNotFoundError.
        """
        response = yield Request(f"/svc/spelling-bee/v1/{date}.json")
        return parse(SpellingBeePuzzle, response).to_game_day()

    def _op_spelling_bee_puzzles(self) -> Operation[dict[str, SpellingBeeGameDay]]:
        """Return every Spelling Bee puzzle on the game page, keyed by print date.

        The page includes today's puzzle and the puzzles back to the start of
        last week (about two weeks). Older puzzles are not available.
        """
        game_data = yield from self._op_spelling_bee()
        past = game_data.pastPuzzles
        puzzles = [game_data.today, game_data.yesterday, *past.thisWeek, *past.lastWeek]
        return {puzzle.printDate: puzzle for puzzle in sorted(puzzles, key=lambda p: p.printDate)}

    def _op_spelling_bee_latest(self, puzzle_ids: PuzzleIds = None) -> Operation[SpellingBeeLatest]:
        """Return the user's latest Spelling Bee game states.

        `puzzle_ids` is a puzzle ID, a comma separated string or a list of up
        to 30 IDs (NYT returns HTTP 400 for more). With no IDs, `states` is
        empty.
        """
        response = yield Request(
            "/svc/games/state/spelling_bee/latests",
            params={"puzzle_ids": join_puzzle_ids(puzzle_ids)},
        )
        return parse(SpellingBeeLatest, response)

    # Strands
    def _op_strands(self, date: str) -> Operation[StrandsPuzzle]:
        """Return the Strands puzzle for a date (YYYY-MM-DD)."""
        return parse(StrandsPuzzle, (yield Request(f"/svc/strands/v2/{date}.json")))

    def _op_strands_latest(self, puzzle_ids: PuzzleIds = None, bonus: bool = False) -> Operation[StrandsLatest]:
        """Return the user's latest Strands game states.

        `puzzle_ids` is a puzzle ID, a comma separated string or a list of up
        to 30 IDs. `states` only includes puzzles the user has played. Set
        `bonus` for bonus puzzles (Colorful Strands).
        """
        game = "strands_bonus" if bonus else "strands"
        response = yield Request(
            f"/svc/games/state/{game}/latests",
            params={"puzzle_ids": join_puzzle_ids(puzzle_ids)},
        )
        return parse(StrandsLatest, response)

    # Wordle
    def _op_wordlebot(self) -> Operation[WordleBotAnalysis | None]:
        """Return your WordleBot analysis of today's Wordle, or None.

        Needs cookies. NYT only keeps today's game, and only after you've
        opened WordleBot; earlier games aren't available. When there are
        several (one each time you open WordleBot), the latest is returned.
        """
        entries = yield Request(WORDLEBOT_URL)
        if not isinstance(entries, list):
            raise NYTGamesParseError(f"NYT's WordleBot response wasn't a JSON list (got {type(entries).__name__})")
        analyses = [
            parse(
                WordleBotAnalysis,
                entry["content"],
                created_at=entry.get("created_at"),
                response_id=entry.get("response_id"),
            )
            for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get("content"), dict) and entry["content"].get("guesses")
        ]
        return max(analyses, key=lambda a: a.created_at or "", default=None)

    def _op_wordlebot_summary(self, date: str, solution: str | None = None) -> Operation[WordleBotSummary]:
        """Return WordleBot's summary of how everyone did on a day's Wordle.

        Available for every day since the first Wordle (2021-06-19). The files
        are named by solution, so this also fetches the day's Wordle unless
        `solution` is given. Doesn't need cookies.
        """
        solution = solution or (yield from self._op_wordle(date)).solution
        return parse(WordleBotSummary, (yield Request(WORDLEBOT_SUMMARY_URL.format(solution=solution, date=date))))

    def _op_wordle(self, date: str) -> Operation[WordlePuzzle]:
        """Return the Wordle puzzle for a date (YYYY-MM-DD)."""
        return parse(WordlePuzzle, (yield Request(f"/svc/wordle/v2/{date}.json")))

    def _op_wordle_latest(self, puzzle_ids: PuzzleIds = None) -> Operation[WordlePuzzlesList]:
        """Return the user's latest Wordle game states.

        `puzzle_ids` is a puzzle ID, a comma separated string or a list of IDs.
        """
        response = yield Request(
            "/svc/games/state/wordleV2/latests",
            params={"puzzle_ids": join_puzzle_ids(puzzle_ids)},
        )
        return parse(WordlePuzzlesList, response)


class NYTGamesClient(_Operations):
    """Client for the NYT Games APIs.

    Puzzles need no cookies. Your stats and saved games need the `NYT-S`
    cookie from a logged in nytimes.com browser session, in any form
    `parse_cookies` accepts. Cookies are only sent to www.nytimes.com (or
    `base_url`), never to other hosts such as static01.nyt.com.

    HTTP errors from NYT are raised as NYTGamesHTTPError:
    NYTGamesAuthenticationError for 401 and 403, NYTGamesNotFoundError for
    404 and NYTGamesRateLimitError for 429.

    Failed connections, rate limits (429) and NYT server errors (500, 502,
    503, 504) are retried up to `retries` times with exponential backoff
    (`backoff` seconds, doubling each time), honoring NYT's Retry-After
    header. Pass your own `httpx.Client` as `http_client` to control
    transport details, such as caching; it's used as is (with these retries)
    and not closed by `close()`.
    """

    def __init__(
        self,
        cookies: Cookies = None,
        http_client: httpx.Client | None = None,
        timeout: float = 30,
        user_agent: str = USER_AGENT,
        retries: int = 3,
        backoff: float = 0.5,
        base_url: str = NYT_BASE_URL,
    ):
        super().__init__(cookies, user_agent, retries, backoff, base_url)
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(timeout=timeout, follow_redirects=True)

    def close(self) -> None:
        """Close the httpx client, unless you passed in your own."""
        if self._owns_http:
            self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def archive(self, game: ArchiveGame | str, date_start: str, date_end: str) -> list[ArchivePuzzle]:
        return run_sync(self._http, self._settings, self._op_archive(game, date_start, date_end))

    def trophy_case(self, game: BadgeGame | str) -> TrophyCase:
        return run_sync(self._http, self._settings, self._op_trophy_case(game))

    def badges(self, games: Iterable[BadgeGame | str] = BADGE_GAMES) -> TrophyCase:
        return run_sync(self._http, self._settings, self._op_badges(games))

    def bonus_week(self, date: str) -> BonusWeek:
        return run_sync(self._http, self._settings, self._op_bonus_week(date))

    def bonus_weeks(self, date_start: str, date_end: str) -> list[BonusWeek]:
        return run_sync(self._http, self._settings, self._op_bonus_weeks(date_start, date_end))

    def bonus_puzzle(self, listing: BonusPuzzleListing) -> BonusPuzzle:
        return run_sync(self._http, self._settings, self._op_bonus_puzzle(listing))

    def wordle_in_one(self, slug: str) -> WordleInOnePuzzle:
        return run_sync(self._http, self._settings, self._op_wordle_in_one(slug))

    def sudoku_bonus(self, slug: str, variant: str = "sixy") -> BonusSudokuPuzzle:
        return run_sync(self._http, self._settings, self._op_sudoku_bonus(slug, variant))

    def connections_bonus(self, slug: str) -> ConnectionsPuzzle:
        return run_sync(self._http, self._settings, self._op_connections_bonus(slug))

    def strands_bonus(self, slug: str) -> StrandsPuzzle:
        return run_sync(self._http, self._settings, self._op_strands_bonus(slug))

    def wordle_in_one_latest(self, puzzle_ids: PuzzleIds = None) -> WordleInOneLatest:
        return run_sync(self._http, self._settings, self._op_wordle_in_one_latest(puzzle_ids))

    def connections(self, date: str) -> ConnectionsPuzzle:
        return run_sync(self._http, self._settings, self._op_connections(date))

    def connections_latest(self, puzzle_ids: PuzzleIds = None, bonus: bool = False) -> ConnectionsLatest:
        return run_sync(self._http, self._settings, self._op_connections_latest(puzzle_ids, bonus))

    def crossword(
        self,
        publish_type: CrosswordPublishType | str = CrosswordPublishType.daily,
        date: str | None = None,
    ) -> CrosswordPuzzle:
        return run_sync(self._http, self._settings, self._op_crossword(publish_type, date))

    def crossword_by_id(self, puzzle_id: int | str) -> CrosswordPuzzle:
        return run_sync(self._http, self._settings, self._op_crossword_by_id(puzzle_id))

    def crossword_puzzles(
        self,
        publish_type: CrosswordPublishType | str | None = None,
        sort_order: str | None = None,
        sort_by: str | None = None,
        date_start: str | None = None,
        date_end: str | None = None,
    ) -> CrosswordPuzzlesList:
        return run_sync(
            self._http,
            self._settings,
            self._op_crossword_puzzles(publish_type, sort_order, sort_by, date_start, date_end),
        )

    def crossword_game(
        self,
        puzzle_id: PuzzleIds,
        publish_type: CrosswordPublishType | str = CrosswordPublishType.daily,
    ) -> CrosswordGame:
        return run_sync(self._http, self._settings, self._op_crossword_game(puzzle_id, publish_type))

    def crossword_oracle(
        self,
        publish_type: CrosswordPublishType | str = CrosswordPublishType.daily,
    ) -> CrosswordOracle:
        return run_sync(self._http, self._settings, self._op_crossword_oracle(publish_type))

    def player_stats(self) -> Player:
        return run_sync(self._http, self._settings, self._op_player_stats())

    def letter_boxed(self, date: str) -> LetterBoxedPuzzle:
        return run_sync(self._http, self._settings, self._op_letter_boxed(date))

    def spelling_bee(self) -> SpellingBeeGameData:
        return run_sync(self._http, self._settings, self._op_spelling_bee())

    def spelling_bee_puzzle(self, date: str) -> SpellingBeeGameDay:
        return run_sync(self._http, self._settings, self._op_spelling_bee_puzzle(date))

    def spelling_bee_puzzles(self) -> dict[str, SpellingBeeGameDay]:
        return run_sync(self._http, self._settings, self._op_spelling_bee_puzzles())

    def spelling_bee_latest(self, puzzle_ids: PuzzleIds = None) -> SpellingBeeLatest:
        return run_sync(self._http, self._settings, self._op_spelling_bee_latest(puzzle_ids))

    def strands(self, date: str) -> StrandsPuzzle:
        return run_sync(self._http, self._settings, self._op_strands(date))

    def strands_latest(self, puzzle_ids: PuzzleIds = None, bonus: bool = False) -> StrandsLatest:
        return run_sync(self._http, self._settings, self._op_strands_latest(puzzle_ids, bonus))

    def wordlebot(self) -> WordleBotAnalysis | None:
        return run_sync(self._http, self._settings, self._op_wordlebot())

    def wordlebot_summary(self, date: str, solution: str | None = None) -> WordleBotSummary:
        return run_sync(self._http, self._settings, self._op_wordlebot_summary(date, solution))

    def wordle(self, date: str) -> WordlePuzzle:
        return run_sync(self._http, self._settings, self._op_wordle(date))

    def wordle_latest(self, puzzle_ids: PuzzleIds = None) -> WordlePuzzlesList:
        return run_sync(self._http, self._settings, self._op_wordle_latest(puzzle_ids))


class AsyncNYTGamesClient(_Operations):
    """Asyncio client for the NYT Games APIs: the same methods as
    `NYTGamesClient`, awaited.

        async with AsyncNYTGamesClient(cookies=...) as client:
            puzzle = await client.wordle("2026-10-11")

    Errors and retries are the same as `NYTGamesClient`'s. Pass your own
    `httpx.AsyncClient` as `http_client` to control transport details; it's
    used as is (with these retries) and not closed by `aclose()`.
    """

    def __init__(
        self,
        cookies: Cookies = None,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 30,
        user_agent: str = USER_AGENT,
        retries: int = 3,
        backoff: float = 0.5,
        base_url: str = NYT_BASE_URL,
    ):
        super().__init__(cookies, user_agent, retries, backoff, base_url)
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=timeout, follow_redirects=True)

    async def aclose(self) -> None:
        """Close the httpx client, unless you passed in your own."""
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    async def archive(self, game: ArchiveGame | str, date_start: str, date_end: str) -> list[ArchivePuzzle]:
        return await run_async(self._http, self._settings, self._op_archive(game, date_start, date_end))

    async def trophy_case(self, game: BadgeGame | str) -> TrophyCase:
        return await run_async(self._http, self._settings, self._op_trophy_case(game))

    async def badges(self, games: Iterable[BadgeGame | str] = BADGE_GAMES) -> TrophyCase:
        return await run_async(self._http, self._settings, self._op_badges(games))

    async def bonus_week(self, date: str) -> BonusWeek:
        return await run_async(self._http, self._settings, self._op_bonus_week(date))

    async def bonus_weeks(self, date_start: str, date_end: str) -> list[BonusWeek]:
        return await run_async(self._http, self._settings, self._op_bonus_weeks(date_start, date_end))

    async def bonus_puzzle(self, listing: BonusPuzzleListing) -> BonusPuzzle:
        return await run_async(self._http, self._settings, self._op_bonus_puzzle(listing))

    async def wordle_in_one(self, slug: str) -> WordleInOnePuzzle:
        return await run_async(self._http, self._settings, self._op_wordle_in_one(slug))

    async def sudoku_bonus(self, slug: str, variant: str = "sixy") -> BonusSudokuPuzzle:
        return await run_async(self._http, self._settings, self._op_sudoku_bonus(slug, variant))

    async def connections_bonus(self, slug: str) -> ConnectionsPuzzle:
        return await run_async(self._http, self._settings, self._op_connections_bonus(slug))

    async def strands_bonus(self, slug: str) -> StrandsPuzzle:
        return await run_async(self._http, self._settings, self._op_strands_bonus(slug))

    async def wordle_in_one_latest(self, puzzle_ids: PuzzleIds = None) -> WordleInOneLatest:
        return await run_async(self._http, self._settings, self._op_wordle_in_one_latest(puzzle_ids))

    async def connections(self, date: str) -> ConnectionsPuzzle:
        return await run_async(self._http, self._settings, self._op_connections(date))

    async def connections_latest(self, puzzle_ids: PuzzleIds = None, bonus: bool = False) -> ConnectionsLatest:
        return await run_async(self._http, self._settings, self._op_connections_latest(puzzle_ids, bonus))

    async def crossword(
        self,
        publish_type: CrosswordPublishType | str = CrosswordPublishType.daily,
        date: str | None = None,
    ) -> CrosswordPuzzle:
        return await run_async(self._http, self._settings, self._op_crossword(publish_type, date))

    async def crossword_by_id(self, puzzle_id: int | str) -> CrosswordPuzzle:
        return await run_async(self._http, self._settings, self._op_crossword_by_id(puzzle_id))

    async def crossword_puzzles(
        self,
        publish_type: CrosswordPublishType | str | None = None,
        sort_order: str | None = None,
        sort_by: str | None = None,
        date_start: str | None = None,
        date_end: str | None = None,
    ) -> CrosswordPuzzlesList:
        return await run_async(
            self._http,
            self._settings,
            self._op_crossword_puzzles(publish_type, sort_order, sort_by, date_start, date_end),
        )

    async def crossword_game(
        self,
        puzzle_id: PuzzleIds,
        publish_type: CrosswordPublishType | str = CrosswordPublishType.daily,
    ) -> CrosswordGame:
        return await run_async(self._http, self._settings, self._op_crossword_game(puzzle_id, publish_type))

    async def crossword_oracle(
        self,
        publish_type: CrosswordPublishType | str = CrosswordPublishType.daily,
    ) -> CrosswordOracle:
        return await run_async(self._http, self._settings, self._op_crossword_oracle(publish_type))

    async def player_stats(self) -> Player:
        return await run_async(self._http, self._settings, self._op_player_stats())

    async def letter_boxed(self, date: str) -> LetterBoxedPuzzle:
        return await run_async(self._http, self._settings, self._op_letter_boxed(date))

    async def spelling_bee(self) -> SpellingBeeGameData:
        return await run_async(self._http, self._settings, self._op_spelling_bee())

    async def spelling_bee_puzzle(self, date: str) -> SpellingBeeGameDay:
        return await run_async(self._http, self._settings, self._op_spelling_bee_puzzle(date))

    async def spelling_bee_puzzles(self) -> dict[str, SpellingBeeGameDay]:
        return await run_async(self._http, self._settings, self._op_spelling_bee_puzzles())

    async def spelling_bee_latest(self, puzzle_ids: PuzzleIds = None) -> SpellingBeeLatest:
        return await run_async(self._http, self._settings, self._op_spelling_bee_latest(puzzle_ids))

    async def strands(self, date: str) -> StrandsPuzzle:
        return await run_async(self._http, self._settings, self._op_strands(date))

    async def strands_latest(self, puzzle_ids: PuzzleIds = None, bonus: bool = False) -> StrandsLatest:
        return await run_async(self._http, self._settings, self._op_strands_latest(puzzle_ids, bonus))

    async def wordlebot(self) -> WordleBotAnalysis | None:
        return await run_async(self._http, self._settings, self._op_wordlebot())

    async def wordlebot_summary(self, date: str, solution: str | None = None) -> WordleBotSummary:
        return await run_async(self._http, self._settings, self._op_wordlebot_summary(date, solution))

    async def wordle(self, date: str) -> WordlePuzzle:
        return await run_async(self._http, self._settings, self._op_wordle(date))

    async def wordle_latest(self, puzzle_ids: PuzzleIds = None) -> WordlePuzzlesList:
        return await run_async(self._http, self._settings, self._op_wordle_latest(puzzle_ids))


for _op_name, _op_fn in vars(_Operations).items():
    if _op_name.startswith("_op_"):
        _public_name = _op_name.removeprefix("_op_")
        getattr(NYTGamesClient, _public_name).__doc__ = _op_fn.__doc__
        getattr(AsyncNYTGamesClient, _public_name).__doc__ = _op_fn.__doc__
