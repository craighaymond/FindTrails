from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class GeoRegion:
    country: str
    state: str
    macro: str  # "us", "canada", "mexico_latam", "europe", "asia", "oceania", "africa", "global"
    is_us: bool
    is_canada: bool
    is_bc: bool
    is_nz: bool
    is_switzerland: bool = False
    is_norway: bool = False
    is_uk: bool = False
    is_qld: bool = False


def _in_us_bbox(lat: float, lon: float) -> bool:
    # CONUS
    if 24.3 <= lat <= 49.5 and -125.1 <= lon <= -66.8:
        return True
    # Alaska
    if 51.0 <= lat <= 71.6 and (-179.9 <= lon <= -129.8 or 172.0 <= lon <= 179.9):
        return True
    # Hawaii
    if 18.8 <= lat <= 22.4 and -160.5 <= lon <= -154.7:
        return True
    # Puerto Rico & USVI
    if 17.6 <= lat <= 18.6 and -67.4 <= lon <= -64.5:
        return True
    return False


def _in_bc_bbox(lat: float, lon: float) -> bool:
    return 48.2 <= lat <= 60.05 and -139.1 <= lon <= -114.0


def _in_nz_bbox(lat: float, lon: float) -> bool:
    return -47.5 <= lat <= -34.0 and 166.0 <= lon <= 179.0


def _in_switzerland_bbox(lat: float, lon: float) -> bool:
    return 45.8 <= lat <= 47.85 and 5.9 <= lon <= 10.55


def _in_norway_bbox(lat: float, lon: float) -> bool:
    return 57.9 <= lat <= 71.3 and 4.4 <= lon <= 31.3


def _in_uk_bbox(lat: float, lon: float) -> bool:
    return 49.8 <= lat <= 60.9 and -8.2 <= lon <= 1.8


def _in_qld_bbox(lat: float, lon: float) -> bool:
    return -29.2 <= lat <= -10.0 and 138.0 <= lon <= 153.6


_EUROPE_COUNTRIES = {
    "italy", "switzerland", "france", "austria", "germany", "spain", "portugal",
    "united kingdom", "ireland", "norway", "sweden", "finland", "iceland",
    "greece", "slovenia", "croatia", "poland", "czechia", "czech republic",
    "slovakia", "romania", "bulgaria", "scotland", "wales", "england",
    "netherlands", "belgium", "denmark", "montenegro", "albania", "andorra",
}
_LATAM_COUNTRIES = {
    "mexico", "costa rica", "panama", "guatemala", "belize", "honduras",
    "nicaragua", "el salvador", "peru", "chile", "argentina", "colombia",
    "ecuador", "bolivia", "brazil", "venezuela", "uruguay", "paraguay",
}
_ASIA_COUNTRIES = {
    "pakistan", "nepal", "india", "japan", "china", "taiwan", "south korea",
    "bhutan", "kyrgyzstan", "kazakhstan", "tajikistan", "georgia", "armenia",
    "turkey", "indonesia", "vietnam", "thailand", "malaysia", "philippines",
    "sri lanka", "mongolia", "jordan", "oman",
}
_AFRICA_COUNTRIES = {
    "morocco", "tanzania", "kenya", "south africa", "uganda", "ethiopia",
    "namibia", "botswana", "madagascar", "rwanda", "egypt", "algeria", "lesotho",
}


def detect_region_from_coords(
    lat: float,
    lon: float,
    country: str = "",
    state: str = "",
) -> GeoRegion:
    c_low = (country or "").strip().lower()
    s_low = (state or "").strip().lower()

    if c_low in ("united states", "united states of america", "usa", "us"):
        is_us = True
    elif c_low and c_low not in ("unknown", ""):
        is_us = False
    else:
        is_us = _in_us_bbox(lat, lon)

    is_canada = c_low == "canada" or (not c_low and 49.0 < lat <= 83.0 and -141.0 <= lon <= -52.0)
    is_bc = (is_canada and s_low in ("british columbia", "bc")) or (is_canada and _in_bc_bbox(lat, lon))
    is_nz = c_low == "new zealand" or _in_nz_bbox(lat, lon)
    is_switzerland = c_low == "switzerland" or _in_switzerland_bbox(lat, lon)
    is_norway = c_low == "norway" or (not c_low and _in_norway_bbox(lat, lon))
    is_uk = c_low in ("united kingdom", "england", "wales", "scotland") or (not c_low and _in_uk_bbox(lat, lon))
    is_qld = (c_low == "australia" and (s_low in ("queensland", "qld") or _in_qld_bbox(lat, lon))) or (
        not c_low and _in_qld_bbox(lat, lon)
    )

    if is_us:
        macro = "us"
    elif is_canada:
        macro = "canada"
    elif is_nz or c_low == "australia":
        macro = "oceania"
    elif c_low in _EUROPE_COUNTRIES or (35.0 <= lat <= 71.5 and -11.0 <= lon <= 40.0 and not is_us):
        macro = "europe"
    elif c_low in _LATAM_COUNTRIES or (-56.0 <= lat <= 32.5 and -118.0 <= lon <= -34.0 and not is_us):
        macro = "mexico_latam"
    elif c_low in _ASIA_COUNTRIES or (5.0 <= lat <= 55.0 and 40.0 < lon <= 150.0):
        macro = "asia"
    elif c_low in _AFRICA_COUNTRIES or (-35.0 <= lat <= 35.0 and -18.0 <= lon <= 52.0):
        macro = "africa"
    else:
        macro = "global"

    return GeoRegion(
        country=country or "",
        state=state or "",
        macro=macro,
        is_us=is_us,
        is_canada=is_canada,
        is_bc=is_bc,
        is_nz=is_nz,
        is_switzerland=is_switzerland,
        is_norway=is_norway,
        is_uk=is_uk,
        is_qld=is_qld,
    )


# Keyword tables for zero-latency region inference on Trail Search & Trail Ideas queries
_NON_US_QUERY_HINTS: dict[str, tuple[str, ...]] = {
    "europe": (
        "dolomites", "dolomiti", "alta via", "cortina", "secada", "seceda", "tre cime",
        "ortisei", "val gardena", "aosta", "gran paradiso", "cinque terre", "stelvio",
        "amalfi", "tuscany", "sicily", "etna", "como", "garda", "monte rosa",
        "alps", "alpine", "italy", "italian", "switzerland", "swiss", "zermatt", "matterhorn",
        "grindelwald", "lauterbrunnen", "jungfrau", "eiger", "interlaken", "bernese oberland",
        "engadin", "st moritz", "davos", "valais", "ticino", "appenzell", "lucerne",
        "chamonix", "mont blanc", "tour du mont blanc", "tmb", "france", "french",
        "pyrenees", "gr20", "corsica", "austria", "tyrol", "tirol", "innsbruck", "germany", "bavaria",
        "spain", "spanish", "picos de europa", "camino", "portugal", "madeira", "azores",
        "norway", "lofoten", "trolltunga", "jotunheimen", "sweden", "kungsleden", "iceland",
        "laugavegur", "scotland", "scottish", "highlands", "west highland way", "skye",
        "lake district", "snowdonia", "wales", "england", "uk", "united kingdom", "ireland",
        "slovenia", "triglav", "julian alps", "greece", "olympus", "crete", "samaria", "croatia",
        "tatra", "tatras", "poland", "slovakia", "romania", "carpathians", "montenegro", "durmitor",
    ),
    "canada": (
        "canada", "canadian", "banff", "jasper", "yoho", "kootenay", "waterton", "canmore",
        "kananaskis", "whistler", "squamish", "garibaldi", "joffre", "pemberton", "vancouver",
        "british columbia", "alberta", "yukon", "kluane", "quebec", "ontario", "algonquin",
        "bruce trail", "nova scotia", "cape breton", "newfoundland", "gros morne",
        "west coast trail", "berg lake", "assiniboine", "revelstoke", "golden bc", "kelowna",
    ),
    "mexico_latam": (
        "mexico", "mexican", "oaxaca", "copper canyon", "barranca del cobre", "iztaccihuatl",
        "pico de orizaba", "nevado de toluca", "malinche", "chiapas", "baja", "monterrey",
        "chipinque", "potrero chico", "costa rica", "monteverde", "arenal", "corcovado",
        "chirripo", "manuel antonio", "rincon de la vieja", "tenorio", "poas", "guanacaste",
        "patagonia", "torres del paine", "fitz roy", "el chalten", "bariloche", "ushuaia",
        "peru", "inca trail", "machu picchu", "huaraz", "cordillera blanca", "salkantay",
        "ausangate", "chile", "atacama", "argentina", "aconcagua", "mendoza", "colombia",
        "cocora", "ciudad perdida", "ecuador", "cotopaxi", "quilotoa", "bolivia", "guatemala",
        "acatenango", "panama", "boquete", "brazil", "chapada",
    ),
    "asia": (
        "pakistan", "karakoram", "hunza", "skardu", "fairy meadows", "nanga parbat", "k2",
        "concordia", "baltoro", "gilgit", "swat", "chitral", "rakaposhi", "passu", "shimshal",
        "nepal", "everest", "annapurna", "langtang", "manaslu", "pokhara", "kathmandu",
        "himalaya", "himalayas", "india", "ladakh", "leh", "himachal", "uttarakhand", "kashmir",
        "sikkim", "japan", "japanese", "fuji", "kamikochi", "yakushima", "kumano kodo",
        "hokkaido", "alps japan", "taiwan", "yushan", "taroko", "korea", "seoraksan", "hallasan",
        "kyrgyzstan", "ala kul", "tien shan", "georgia", "kazbegi", "svaneti", "mestia",
        "turkey", "lycian way", "cappadocia", "indonesia", "rinjani", "bromo", "vietnam", "sapa",
        "jordan", "wadi rum", "petra", "bhutan",
    ),
    "oceania": (
        "new zealand", "nz", "milford track", "routeburn", "kepler track", "abel tasman",
        "tongariro", "queenstown", "wanaka", "fiordland", "aoraki", "mt cook", "mount cook",
        "heaphy", "paparoa", "rakiura", "australia", "australian", "tasmania", "overland track",
        "blue mountains", "kosciuszko", "grampians", "larapinta", "bibbulmun", "cape to cape",
        "cradle mountain", "freycinet",
    ),
    "africa": (
        "kilimanjaro", "tanzania", "meru", "kenya", "mount kenya", "morocco", "atlas", "toubkal",
        "south africa", "table mountain", "drakensberg", "otter trail", "cederberg", "uganda",
        "rwenzori", "ethiopia", "simien", "namibia", "fish river canyon", "reunion",
    ),
}

_US_QUERY_HINTS: tuple[str, ...] = (
    "arizona", "sedona", "grand canyon", "superstition", "phoenix", "tucson", "flagstaff",
    "colorado", "rocky mountain", "aspen", "boulder", "telluride", "moab", "utah", "zion",
    "bryce", "arches", "canyonlands", "california", "yosemite", "sierra", "tahoe", "whitney",
    "joshua tree", "sequoia", "shasta", "mammoth", "marin", "big sur", "oregon", "hood",
    "crater lake", "bend", "washington", "rainier", "olympic", "cascades", "enchantments",
    "montana", "glacier", "bozeman", "wyoming", "teton", "yellowstone", "wind river",
    "idaho", "sawtooth", "nevada", "red rock", "new mexico", "santa fe", "taos",
    "texas", "big bend", "guadalupe", "alaska", "denali", "hawaii", "kauai", "maui",
    "vermont", "new hampshire", "white mountains", "maine", "acadia", "adirondacks",
    "catskills", "shenandoah", "virginia", "north carolina", "smoky", "smokies", "asheville",
    "appalachian", "pacific crest", "pct", "continental divide", "cdt", "john muir", "jmt",
    "usa", "united states",
)


def _match_hint(q_low: str, hint: str) -> bool:
    if " " in hint:
        return hint in q_low
    return re.search(rf"\b{re.escape(hint)}\b", q_low) is not None


def detect_region_from_query(query: str) -> str:
    """
    Infer the macro-region from a user search query:
    returns one of 'us', 'canada', 'mexico_latam', 'europe', 'asia', 'oceania', 'africa', or 'global'.
    """
    q_low = (query or "").strip().lower()
    if not q_low:
        return "global"

    for macro, hints in _NON_US_QUERY_HINTS.items():
        for h in hints:
            if _match_hint(q_low, h):
                return macro

    for h in _US_QUERY_HINTS:
        if _match_hint(q_low, h):
            return "us"

    return "global"


def is_us_only_source(source_id: str) -> bool:
    return source_id in ("usgs_trails", "usfs_trails", "nps_trails", "blm_trails")


def regional_idea_domains(macro_region: str) -> list[str]:
    """Return prioritized outdoor community domains for Trail Ideas web search."""
    if macro_region == "europe":
        return [
            "komoot.com",
            "outdooractive.com",
            "wikiloc.com",
            "alltrails.com",
            "walkhighlands.co.uk",
            "reddit.com",
        ]
    if macro_region == "canada":
        return [
            "alltrails.com",
            "trailpeak.com",
            "trailforks.com",
            "pc.gc.ca",
            "reddit.com",
        ]
    if macro_region == "mexico_latam":
        return [
            "wikiloc.com",
            "alltrails.com",
            "komoot.com",
            "reddit.com",
            "strava.com",
        ]
    if macro_region == "asia":
        return [
            "wikiloc.com",
            "alltrails.com",
            "peakbagger.com",
            "summitpost.org",
            "reddit.com",
        ]
    if macro_region == "oceania":
        return [
            "doc.govt.nz",
            "alltrails.com",
            "trailforks.com",
            "wikiloc.com",
            "reddit.com",
        ]
    if macro_region == "africa":
        return [
            "wikiloc.com",
            "alltrails.com",
            "komoot.com",
            "peakbagger.com",
            "reddit.com",
        ]
    return [
        "reddit.com",
        "strava.com",
        "trailforks.com",
        "alltrails.com",
        "wikiloc.com",
        "komoot.com",
    ]
