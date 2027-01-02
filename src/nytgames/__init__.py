"""Unofficial client for the New York Times Games APIs."""

__version__ = "0.12.0"

from nytgames.client import AsyncNYTGamesClient
from nytgames.client import NYTGamesClient
from nytgames.client import parse_cookies
from nytgames.exceptions import NYTGamesAuthenticationError
from nytgames.exceptions import NYTGamesError
from nytgames.exceptions import NYTGamesExportError
from nytgames.exceptions import NYTGamesHTTPError
from nytgames.exceptions import NYTGamesNoProfileError
from nytgames.exceptions import NYTGamesNotFoundError
from nytgames.exceptions import NYTGamesParseError
from nytgames.exceptions import NYTGamesRateLimitError
from nytgames.models import ArchiveGame
from nytgames.models import CrosswordPublishType
from nytgames.spelling_bee import spelling_bee_hints

__all__ = [
    "ArchiveGame",
    "AsyncNYTGamesClient",
    "CrosswordPublishType",
    "NYTGamesAuthenticationError",
    "NYTGamesClient",
    "NYTGamesError",
    "NYTGamesExportError",
    "NYTGamesHTTPError",
    "NYTGamesNotFoundError",
    "NYTGamesNoProfileError",
    "NYTGamesParseError",
    "NYTGamesRateLimitError",
    "parse_cookies",
    "spelling_bee_hints",
]
