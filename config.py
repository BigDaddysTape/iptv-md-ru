"""Curated IPTV sources, category rules, and validation thresholds for MD + RU."""

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class PlaylistSource:
    name: str
    url: str
    default_region: Optional[str] = None  # "MD" or "RU" or None
    only_groups: Optional[tuple[str, ...]] = None  # Restrict to specific source groups
    priority: int = 10  # Lower = higher preference on tie


SOURCES: tuple[PlaylistSource, ...] = (
    # Moldova sources
    PlaylistSource(
        name="iptv-org-md",
        url="https://iptv-org.github.io/iptv/countries/md.m3u",
        default_region="MD",
        priority=1,
    ),
    PlaylistSource(
        name="freetv-md",
        url="https://raw.githubusercontent.com/Free-TV/IPTV/master/playlist.m3u8",
        default_region="MD",
        only_groups=("Moldova",),
        priority=2,
    ),
    # Russia curated & aggregated sources
    PlaylistSource(
        name="ngrch-ru-full",
        url="https://ngrch.github.io/iptv/ru_full.m3u",
        default_region="RU",
        priority=3,
    ),
    PlaylistSource(
        name="spirt007-ru",
        url="https://spirt007.github.io/Tvru/Rus.m3u",
        default_region="RU",
        priority=4,
    ),
    PlaylistSource(
        name="freetv-ru",
        url="https://raw.githubusercontent.com/Free-TV/IPTV/master/playlist.m3u8",
        default_region="RU",
        only_groups=("Russia",),
        priority=5,
    ),
    PlaylistSource(
        name="iptv-org-ru",
        url="https://iptv-org.github.io/iptv/countries/ru.m3u",
        default_region="RU",
        priority=6,
    ),
)

EPG_SOURCES: tuple[str, ...] = (
    "https://epgx.net/epg.xml.gz",
    "https://iptvx.one/epg/epg.xml.gz",
)

# Output groups in exact display order for OTT-Play FOSS
GROUP_MOLDOVA = "Молдова"
GROUP_NEWS_FEDERAL = "Новости и Федеральные"
GROUP_MOVIES = "Кино и Сериалы"
GROUP_CINEMA_ROOMS = "Кинозалы"

GROUP_ORDER: tuple[str, ...] = (
    GROUP_MOLDOVA,
    GROUP_NEWS_FEDERAL,
    GROUP_MOVIES,
    GROUP_CINEMA_ROOMS,
)

# Maximum channels per group to keep 1 GB RAM player snappy and focused
MAX_PER_GROUP: dict[str, int] = {
    GROUP_MOLDOVA: 40,
    GROUP_NEWS_FEDERAL: 60,
    GROUP_MOVIES: 90,
    GROUP_CINEMA_ROOMS: 40,
}

# Validation tuning
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; MiTV-AXTU0) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
)
CONCURRENCY = 40
REQUEST_TIMEOUT_SEC = 6.0
SEGMENT_TIMEOUT_SEC = 7.0
SEGMENT_PROBE_BYTES = 160 * 1024  # 160 KB real media download
MIN_SPEED_KBPS = 150.0  # Reject ultra-slow/stalling feeds
MAX_TTFB_SEC = 4.5
MAX_VIDEO_HEIGHT = 1080  # Cap at 1080p for Xiaomi TV Stick HD (2nd Gen)

# EPG trimming window (hours)
EPG_HOURS_PAST = 6
EPG_HOURS_FUTURE = 48

# Junk / unwanted channel patterns (case-insensitive regex)
BLACKLIST_NAME_PATTERNS: tuple[str, ...] = (
    r"поддержи\s+плейлист",
    r"dalink\.to",
    r"t\.me/",
    r"telegram",
    r"донат|donate",
    r"\bradio\b|радио|\bfm\b",
    r"магазин|shop|ювелироч|твой дом|леомакс|leomax|shopping",
    r"18\+|xxx|porn|erotic|эротик|adult|brazzers|playboy|blue hustler|redlight",
    r"казино|casino|ставк",
    r"тест\b|\btest\b",
    r"\bdisney\s+channel\s*\((bulgaria|hungary|romania)\)",
    r"\bdisney\s+junior\s*\(romania\)",
    # Timezone shift duplicates (+1..+9, -1..-2, МСК+2, etc.)
    r"(?:^|[\s(\[])(?:мск|msk)?\s*[+-]\s*[1-9]\b",
    r"\b(?:урал|сибирь|дальний восток|дубль)\b",
)

# Priority channels that are allowed 1 backup mirror (from a distinct domain) if available
BACKUP_ELIGIBLE_KEYS: frozenset[str] = frozenset(
    {
        "moldova1",
        "moldova2",
        "protvchisinau",
        "tvrmoldova",
        "jurnaltv",
        "tv8",
        "realitateatv",
        "exclusivtv",
        "tsv",
        "первый",
        "первыйканал",
        "россия1",
        "россия24",
        "нтв",
        "рбк",
        "известия",
        "москва24",
        "рентв",
        "пятыйканал",
        "твц",
        "звезда",
        "мир24",
        "стс",
        "тнт",
        "мосфильм",
        "домкино",
        "кинопремьера",
        "кинохит",
        "киносемья",
        "tv1000",
        "tv1000русскоекино",
    }
)

# Priority sorting keywords inside each group (top channels appear first)
PRIORITY_MOLDOVA: tuple[str, ...] = (
    "moldova 1",
    "moldova 2",
    "pro tv chisinau",
    "tvr moldova",
    "jurnal tv",
    "tv8",
    "realitatea tv",
    "exclusiv tv",
    "vocea basarabiei",
    "unu tv",
    "telemoldova",
    "privesc",
    "tsv",
    "moldova tv",
    "noroc tv",
    "busuioc tv",
    "tezaur tv",
    "agro tv",
)

PRIORITY_NEWS_FEDERAL: tuple[str, ...] = (
    "первый",
    "россия 1",
    "россия 24",
    "нтв",
    "рбк",
    "известия",
    "москва 24",
    "рен тв",
    "пятый",
    "тв центр",
    "твц",
    "звезда",
    "мир 24",
    "мир",
    "отр",
    "россия к",
    "культура",
    "360",
    "соловьев",
    "соловьёв",
    "rt",
    "вместе-рф",
    "евроньюс",
    "euronews",
    "красная линия",
    "царьград",
)

PRIORITY_MOVIES: tuple[str, ...] = (
    "кинопремьера",
    "кинохит",
    "киносемья",
    "киномикс",
    "кинокомедия",
    "киносвидание",
    "киносерия",
    "мосфильм",
    "дом кино премиум",
    "дом кино",
    "tv1000 русское кино",
    "tv1000 action",
    "tv1000",
    "viju tv1000",
    "кино тв",
    "наше новое кино",
    "родное кино",
    "русский роман",
    "русский детектив",
    "русский бестселлер",
    "русский иллюзион",
    "иллюзион+",
    "нтв сериал",
    "нтв хит",
    "киноужас",
    "нст",
    "победа",
    "стс",
    "стс love",
    "тнт",
    "тв-3",
    "тв3",
    "пятница",
    "че",
    "комедия",
    "советское кино",
    "любимое кино",
    "синема",
    "cinema",
    "киноман",
    "кинопоказ",
    "шокирующее",
    "остросюжетное",
    "премиальное",
    "комедийное",
    "романтичное",
    "мужское кино",
    "индийское кино",
    "еврокино",
    "голливуд",
    "hollywood",
    "fox",
    "amc",
    "amedia",
    "start",
    "kion",
    "okko",
    "plan b",
    "red",
    "black",
    "sci-fi",
)

# Source group-title mapping helpers (lowercase substrings)
NEWS_GROUP_KEYWORDS: tuple[str, ...] = (
    "новост",
    "информац",
    "основн",
    "обществен",
    "федерал",
    "news",
    "general",
)

MOVIES_GROUP_KEYWORDS: tuple[str, ...] = (
    "кино и сериал",
    "фильм",
    "сериал",
    "movies",
    "cinema",
    "кино",
)

CINEMA_ROOM_GROUP_KEYWORDS: tuple[str, ...] = (
    "кинозал",
)

# Explicit name keywords that qualify a Russian channel even if source group is generic/empty
NEWS_NAME_KEYWORDS: tuple[str, ...] = (
    "первый",
    "россия 1",
    "россия 24",
    "россия к",
    "культура",
    "нтв",
    "рбк",
    "известия",
    "москва 24",
    "рен тв",
    "рен-тв",
    "пятый канал",
    "5 канал",
    "тв центр",
    "твц",
    "звезда",
    "отр",
    "мир 24",
    "мир тв",
    "360",
    "соловьев",
    "соловьёв",
    "rt ",
    "russia today",
    "euronews",
    "евроньюс",
    "новости",
    "24",
    "вместе-рф",
    "красная линия",
    "царьград",
    "дума тв",
    "спас",
)

MOVIE_NAME_KEYWORDS: tuple[str, ...] = (
    "кино",
    "фильм",
    "сериал",
    "синема",
    "cinema",
    "movie",
    "film",
    "мосфильм",
    "tv1000",
    "tv 1000",
    "viju",
    "иллюзион",
    "комеди",
    "детектив",
    "роман",
    "бестселлер",
    "нст",
    "ужас",
    "триллер",
    "боевик",
    "драма",
    "фантастик",
    "победа",
    "стс",
    "тнт",
    "тв-3",
    "тв3",
    "пятница",
    "че!",
    "суббота",
    "amedia",
    "амедиа",
    "hollywood",
    "голливуд",
    "paramount",
    "sony",
    "sci-fi",
    "фан",
    "fan",
    "премьера",
    "шокирующее",
    "остросюжетное",
    "премиальное",
    "любовь",
    "сказк",
    "классик",
)
