#!/usr/bin/env python3
"""
Picks the map of the day and writes the JSON files TRMNL polls.

Reads pool.json (built by harvest.py) and writes map.json plus one file
per category under today/. The pick is a pure function of
the pool and the date: the same day always yields the same map, so a
device that polls at 07:00 and again at 19:00 sees the same thing, and
re-running this script never reshuffles the screen.

Run locally with:
    python3 map_of_the_day/daily.py
    python3 map_of_the_day/daily.py --date 2026-12-25 --dry-run
    python3 map_of_the_day/daily.py --preview 7     # the next week's picks
"""

import argparse
import hashlib
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

# ============================================================
# config
# ============================================================

HERE = os.path.dirname(os.path.abspath(__file__))
POOL_PATH = os.path.join(HERE, "pool.json")
DEFAULT_PATH = os.path.join(HERE, "map.json")    # one map, every topic
TOPICS_PATH = os.path.join(HERE, "today.json")   # one map per topic

UA = "mission-control-trmnl/1.0 (github.com/nikokoren/mission_control)"

# Mixed into every hash. Changing it reshuffles the whole schedule, which
# is occasionally useful and otherwise should be left alone.
SALT = "mission-control/map-of-the-day/v1"

# The panels this has to look right on. TRMNL's framework gives the OG an
# 800x480 viewport and the newer, larger panel a 1040x780 one -- but that
# is the CSS box, and the physical panel behind it is 1872x1404 at 227
# ppi. An image meant for it has to carry the panel's pixels, not the
# box's, or it renders soft.
#
# So the payload ships a URL per panel and, more importantly, the IIIF
# base to build any other: markup that knows its own screen can ask for
# exactly what it needs (see image_base in the README). The default
# `image` is the largest, because the picture is fetched by whatever
# renders the markup, not by the battery-powered device -- so paying for
# pixels costs the screen nothing.
OG_BOX = (800, 480)
X_BOX = (1872, 1404)
DEFAULT_BOX = X_BOX

# The size the ink measurement is taken at. Not a display size: a fixed
# yardstick, so the byte threshold below means the same thing for every
# map regardless of which panel ends up showing it.
PROBE_BOX = (800, 480)

# A candidate whose image is definitively gone -- or too sparse to be
# worth a day of screen time -- is skipped and the next one in the day's
# order takes its place. Anything less certain than that is not allowed
# to change the pick.
# The size the markup asks for, and the one the daily job warms. It has
# to be a single fixed size, and daily.py has to have asked for it
# first: LOC renders a IIIF derivative on demand from a master that can
# be 11,000 pixels across, and the *first* request for a given size on a
# large map takes 12 to 18 seconds. Measured on the 1862 Little Falls
# view (11016x7176): !1872,1404 cold was 15.2s to first byte, and 0.43s
# once cached. TRMNL's renderer gives up long before 15 seconds, which
# is a blank panel with the caption still on it.
#
# So the markup must never compose a size of its own -- a device-derived
# box is a size nobody has warmed, every time the map changes.
WARM_BOX = (1872, 1404)
WARM_QUALITY = "default"
WARM_WORKERS = 6
WARM_TIMEOUT = 75

MAX_SKIPS = 4

# Stand-ins to look at before giving up on holding a map back.
#
# MAX_SKIPS is sized for a dead image, which is rare: four spares is
# plenty when the thing being dodged affects one map in a thousand.
# Holding back a share of an 82%-American pool is not rare at all --
# with five candidates the odds that every one of them is American are
# better than one in three, and the code then shows the held-back map
# anyway. Twelve spares were enough for the earlier pool, but the
# current pool and vetoes exhaust them on 13 of 2,562 broad-topic days
# sampled over a year from 2026-10-28. Twenty-four leave an eligible
# candidate on every sampled day, including the review selftest's
# 120-day window. Keep that check: later curation can change the odds.
#
# Safe to walk this far because every one of these is half a cycle from
# the day it covers, exactly as the four are; a borrowed map's own
# morning is still months away. Costs nothing on an ordinary day either,
# since the image check stops at the first candidate that answers.
BALANCE_SKIPS = 24

# How far either side of a day a stand-in has to stay clear of that
# day's scheduled map, so covering a dead image never reads as a repeat.
# The feed itself is three days wide; this is wider than the window a
# reader can compare.
NEAR_DAYS = 3

DEAD_CODES = (403, 404, 410, 451)
CHECK_TIMEOUT = 12

# How much ink the map has to carry, as bytes per thousand pixels of the
# probe render. Cheaper and more honest than any metadata field, because
# it measures the picture itself: a hand-drawn plat of four blocks comes
# back around 70, an engraved city view or railroad map at 200 or more.
#
# Per thousand pixels, not in total, and that distinction is the whole
# point. PROBE_BOX is a box, and IIIF fits the sheet inside it, so how
# many pixels come back depends on the sheet's shape: a tall map renders
# about 0.17 megapixels, a wide one 0.38. A flat byte count therefore
# asked a tall map for twice the ink density of a wide one to clear the
# same bar, and rejected 36% of tall maps against 3% of wide ones -- a
# filter on shape wearing a filter on content's clothes. Measured over
# 400 maps, this rejects 2-3% at every shape.
MIN_INK_DENSITY = 90

# Total seconds all the image checks together may spend. The image
# service usually answers a HEAD in under a second but can take six or
# more when it has to render the derivative first, so the budget is
# generous; past it the remaining categories are written unchecked
# rather than letting the job hang.
CHECK_BUDGET = 600

CREDIT = "Library of Congress, Geography and Map Division"
RIGHTS = "No known restrictions on publication"

# What a reader can choose to follow. Themes come from the tags the
# harvest attached; eras are read straight off the year, so they need no
# tagging and cannot be wrong.
#
# Each is a selection over the same pool, and every one of them holds
# enough maps not to repeat inside a year.
THEMES = [
    ("all",               "All Maps"),
    ("birds-eye-views",   "Bird's-Eye Views"),
    ("railroads",         "Railroads"),
    ("roads-and-travel",  "Roads & Travel"),
    ("revolution",        "Revolutionary War"),
    ("battles-and-forts", "Battles & Forts"),
    ("nautical",          "Nautical Charts"),
    ("exploration",       "Exploration"),
    ("world-and-hemispheres", "World & Hemispheres"),
]

ERAS = [
    # The eras used to start at 1700, which left every map older than
    # that matching none of them: 207 of the pool, including the 1450s
    # and a run of sixteenth-century work. A map outside every era is
    # reachable only through "All Maps", so the oldest and least
    # ordinary material was the hardest to find.
    #
    # Widening "The 1700s" to "Before 1800" fixed that and was wrong in
    # its own way: one option then covered 1450 to 1799, which reads as
    # a century-by-century axis with a sack at one end, and it quietly
    # changed what every install that had chosen "The 1700s" was
    # selecting. A separate era keeps that one meaning what it always
    # meant and gives the older material its own place.
    #
    # It needs the Rijksmuseum maps to be worth offering: 207 is seven
    # months of daily use, under the bar the themes are held to, and
    # only two themes pair with it above CELL_MIN. With them it is 534
    # and five themes, so the two changes land together.
    #
    # No floor, rather than the harvest's MIN_YEAR, so the two cannot
    # drift apart: if the harvest ever lets an earlier map in, this
    # still has somewhere to put it.
    ("era-pre-1700",  "Before 1700",    0, 1699),
    ("era-1700s",     "The 1700s",   1700, 1799),
    ("era-1800-1849", "1800 - 1849", 1800, 1849),
    ("era-1850-1869", "1850 - 1869", 1850, 1869),
    ("era-1870-1899", "1870 - 1899", 1870, 1899),
    ("era-1900-1929", "1900 - 1929", 1900, 1929),
]

TOPIC_LABELS = dict(THEMES)
TOPIC_LABELS.update({slug: label for slug, label, _, _ in ERAS})

# A theme and an era together -- "a bird's-eye view, from the 1870s".
# Combinations cannot be precomputed one file per selection (ten themes
# and five eras is 2^15 selections), but the *cells* can: a reader
# picking three themes and three eras is choosing among nine of these,
# and the markup rotates over whichever ones exist.
#
# Cells below this many maps are not offered at all. Some are genuinely
# empty and always will be -- there are no 1700s railroad maps, because
# there were no railroads.
CELL_MIN = 25

# How many starred maps a topic needs before it serves only those. Ninety
# is a quarter of a year before it comes round again, well past the three
# days a device can see at once. Below this a topic keeps its whole pool,
# which is what stops curation from quietly costing a reader a selection:
# the thinnest cells here hold 25 maps and could never sustain a starred
# rotation, so they are never asked to.
STAR_MIN = 90

# ============================================================
# the curation queue
# ============================================================
#
# review.json is a fortnight of the schedule, which is right for
# catching a bad map before it ships and wrong for building a starred
# set: a person starring from it stars whatever the fortnight served.
#
# Measured after 369 stars: 5 of 55 topics switched over, 31 short, 19
# too shallow to ever switch. 1,908 stars outstanding in total, which is
# not a number anyone finishes -- but era-1850-1869 is eleven short and
# city-plans seventeen, and those two switch for 28.
#
# So the same working-set queue the postcard recipe uses, sized for this
# pool rather than copied. Rows here average 358 bytes against 208
# there, because catalogue titles run long: six topics is 184 stars,
# 552 rows and 193KB, which lands almost exactly where the postcard
# file does (201 stars, 603 rows, 190KB). Twelve would be 526KB.
# Budgeted in rows rather than in topics, because the byte cost of a
# topic depends on how far from the threshold it is, and that moves
# every time somebody does a pass. Six topics was 552 rows and 190KB
# with the nearest eleven and seventeen stars short; the postcard
# recipe's fixed count went from 190KB to 382KB after one good pass,
# which is how this was found.
#
# 520 rows because rows here average 358 bytes against the postcard
# recipe's 208 -- that is about 185KB, the same file size from a
# smaller number of them.
CURATE_ROWS = 520
CURATE_OFFER = 3

# An upper bound as well, so a run that finds every topic one star
# short offers a readable number rather than thirty sections of three.
CURATE_CELLS = 12
CELL_SEP = "__"


def cell_key(theme, era):
    return theme + CELL_SEP + era


def in_era(entry, era):
    for slug, _, lo, hi in ERAS:
        if slug == era:
            return lo <= entry["y"] <= hi
    return False


# ============================================================
# balance
# ============================================================

# The Library of Congress collects where it sits, so the pool it hands
# back is 16.7% Washington DC -- 832 of 4,971 maps -- and another 7.5%
# is land ownership: plats, deed surveys, block-by-block property
# atlases. Together a fifth of everything, which in the general feed
# means roughly one map in six is the same city.
#
# Neither is a reason to drop them. A reader who picks Land Ownership
# wants exactly that, and half the good city plans in the collection are
# of Washington. What is wrong is their share of the feed nobody chose:
# "All Maps" and the five eras, which is what a reader sees before they
# have expressed any interest at all.
#
# So the crowded groups are held back in those selections and left whole
# everywhere else -- Washington thinned to a share, land ownership cut
# outright. Thinned by a hash of the id, which keeps the same
# maps every run -- thinning by date or at random would move the
# schedule under everyone each time it ran.
DC_PLACES = re.compile(
    r"washington|district of columbia|\bD\.?\s?C\.?\b|georgetown", re.I)
DC_KEEP = 0.30

# And the same argument one level out. Thinning Washington fixed the
# share of one city; it did nothing about the country, because the
# crowding is not really Washington's -- it is the Library's remit.
# Measured over the pool: 4,085 of 4,971 maps are of somewhere in the
# United States, 82%, and the broad feed came out at 74% US. Six of the
# ten collections the pool draws on are American by definition --
# Panoramic Maps, Civil War, Railroad Maps 1828-1900, American
# Revolutionary War, National Parks, Cities and Towns -- and only the
# World Digital Library pulls the other way.
#
# A reader who has chosen nothing is being shown the Library's
# collecting policy rather than the world, so the same held-back share
# applies to the country as to its capital.
#
# The states by name, and in the forms the catalogue's place field
# actually writes them: "Adams (Mass.)", "West Chazy, N.Y",
# "Bristol (R.I. : Town)". Matching only the full names missed ten
# states outright -- New York and New Jersey among them -- and read the
# pool as 60% American when it is 82%.
_US_STATES = (
    "alabama alaska arizona arkansas california colorado connecticut delaware florida "
    "georgia hawaii idaho illinois indiana iowa kansas kentucky louisiana maine maryland "
    "massachusetts michigan minnesota mississippi missouri montana nebraska nevada ohio "
    "oklahoma oregon pennsylvania tennessee texas utah vermont virginia wisconsin wyoming"
).split() + ["new hampshire", "new jersey", "new mexico", "new york", "north carolina",
             "north dakota", "rhode island", "south carolina", "south dakota",
             "west virginia"]

_US_ABBR = (
    r"Ala Ariz Ark Calif Colo Conn Del Fla Ga Ill Ind Kan Kans Ky La Md Mass Me Mich Minn "
    r"Miss Mo Mont Neb Nebr Nev Okla Or Ore Pa Tenn Tex Vt Va Wash Wis Wyo D\.C "
    r"R\.I S\.C S\.D S\.Dak N\.C N\.D N\.Dak N\.H N\.J N\.M N\.Mex N\.Y W\.Va"
).split()

# The catalogue's own region headings, which name no state at all.
_US_REGIONS = [
    "united states", "north america", "southern states", "middle atlantic states",
    "northeastern states", "new england", "middle west", "western states",
    "pacific states", "southwestern states", "northwestern states", "gulf states",
    "atlantic states", "confederate states", "district of columbia", "great plains",
    "great lakes"]

US_PLACES = re.compile("|".join(
    [r"\b%s\b" % re.escape(name) for name in _US_STATES + _US_REGIONS]
    # Anchored on the punctuation that precedes them, so "Or" and "La"
    # match "Portland (Or.)" and not every French article in the pool.
    + [r"[(,]\s*%s\.?(?=[\s)\],:;.]|$)" % abbr for abbr in _US_ABBR]
    + [r"\bU\.\s?S\.", r"\bUSA\b"]), re.I)

# 0.35 rather than lower because the pool cannot pay for more: 886 maps
# are of somewhere else, and at this share they already carry 47% of
# 1,080 slots. Thinning harder buys a few points of share and starts
# showing the same map of Lisbon round again. Measured: 73.1% US
# untouched, 62.2% at 0.50, 53.2% at 0.35, and the curve is flat below.
US_KEEP = 0.35


def is_capital(entry):
    """Whether a map is one more of the Library's Washington holdings."""
    return bool(DC_PLACES.search(" ".join(
        str(entry.get(field) or "") for field in ("t", "p", "d", "col"))))


def is_american(entry):
    """Whether a map is of somewhere in the United States."""
    return bool(US_PLACES.search(" ".join(
        str(entry.get(field) or "") for field in ("p", "t"))))


# Themes the recipe no longer offers, in the order they were retired:
# land ownership (plat books and estate surveys, 98% American and a mesh
# of thin lines on a panel), city plans, and the Civil War -- mostly
# dull battle maps, and not interesting enough to keep coming round for
# years.
#
# A list rather than three rules, because this is the third one and the
# fourth should be a one-line change.
#
# A map whose every theme is on this list has nothing left to be filed
# under, so it is held back from everything -- see held_back. One that
# also carries a live theme goes on appearing under that: a bird's-eye
# view of a city is a bird's-eye view whatever else the Library tagged
# it, and 223 of the city plans are exactly that.
RETIRED_THEMES = frozenset(("land-ownership", "city-plans", "civil-war"))

# How deep a topic has to be to be worth offering, measured on what it
# serves. The floor is four months, which is collapse rather than
# shallowness; the comfortable mark is six, which is roughly what the
# thinnest shipping themes already manage.
DEPTH_FLOOR = 120
DEPTH_COMFORTABLE = 180


def topic_depth(entries, topic):
    """
    How many maps a topic can actually show.

    Not len(maps_for), which counts the whole subset including every map
    held back from it. That is what the depth check used to count, so it
    read 437 for 1800-1849 while 148 could be served, and it would have
    passed just as happily if every map in a topic were held back.
    """
    return sum(1 for entry in maps_for(entries, topic)
               if not held_back(entry, topic))


# A parcel survey the harvest did not file as one. The topic groups come
# from LOC's own subject headings, and 24 maps that are plainly estate
# or plat surveys carry something else instead -- "world-and-hemispheres"
# for the Caribbean plantation plans, "revolution" for the Rosalij
# Estate series, "city-plans" for a slate quarry. They were being served
# under "All Maps" because nothing had told the recipe what they are.
#
# Read off the title at pick time rather than written into the pool's
# groups, for the usual reason: `maps_for` selects on those groups, so
# retagging shrinks a topic's pool and reshuffles the schedule built on
# it. This changes what a broad selection serves and nothing else.
#
# Narrow on purpose. A bare "belonging to" matched five copies of "An
# accurate map of North America ... Dominions belonging to the Crown",
# which is not a parcel survey, so the possessive has to be attached to
# something a person could own.
PARCEL_TITLE = re.compile(
    r"\bplat\b|\bplats\b|\bparcels?\b|\bproperty of\b"
    r"|\b(?:lands?|lots?|property|premises|farms?|estates?) belonging to\b"
    r"|\bestates? of\b|\bestates?,|\bestate call(?:ed|'d)\b"
    r"|\bsubdivision\b|building lots\b|\bfarm lines?\b"
    r"|real estate\b|\bsequestred\b|\ballotments?\b", re.I)


def is_land(entry):
    """Whether this is a plat book, county atlas page or estate survey."""
    if "land-ownership" in (entry.get("g") or []):
        return True
    return bool(PARCEL_TITLE.search(entry.get("t") or ""))


def retired_only(entry):
    """
    Whether every theme this map carries has been retired.

    Such a map is reachable from nowhere by choice -- no option selects
    it any more -- so the only places left are "All Maps" and the eras,
    which are what a reader gets before choosing anything. Serving it
    there shows it to everyone precisely because nobody asked for it.
    """
    themes = set(entry.get("g") or [])
    if is_land(entry):
        # Including the ones the harvest filed elsewhere and the title
        # rule caught, or a parcel survey tagged city-plans would read
        # as carrying a live theme.
        themes.add("land-ownership")
    return bool(themes) and themes <= RETIRED_THEMES


def crowded_share(entry):
    """
    How much of this map's group a broad selection keeps.

    Washington's share multiplies the country's rather than replacing
    it, because a map of Washington is American twice over and the two
    reasons to thin it both hold. Replacing instead of multiplying had
    the shares the wrong way round the moment the country's was the
    tighter of the two: at US_KEEP 0.20 against DC_KEEP 0.30, a
    Washington map was *likelier* to be served than one of Ohio, and the
    capital's share of the feed climbed from 6% to 16% -- the opposite
    of what thinning it was for.
    """
    share = US_KEEP if is_american(entry) else 1.0
    if is_capital(entry):
        share *= DC_KEEP
    return share


def crowded_out(entry):
    """
    Whether this map is one of the crowded ones a broad selection skips.

    Salted apart from the schedule's own hash, so which maps are held
    back has nothing to do with the order they come round in.

    This is asked at pick time and never used to build a pool, which is
    the whole point. Filtering the pool instead changes its length and
    its membership, and the schedule is divmod by that length over a
    hash of that membership -- so a filter that looks like a tidy-up
    reshuffles every cell it touches. It did: thinning the general pool
    moved 80 slots and put 72 unreviewed maps in front of a reader whose
    review had been finished four hours earlier. A veto had been made
    safe against exactly this and the thinning walked into it from the
    other side.
    """
    share = crowded_share(entry)
    if share >= 1.0:
        return False
    digest = hashlib.sha256(
        "{}|thin|{}".format(SALT, entry["id"]).encode()).hexdigest()
    return int(digest[:8], 16) / 0xFFFFFFFF >= share


def is_broad(topic):
    """"All Maps" and the eras -- what a reader gets before choosing."""
    return topic == "all" or topic.startswith("era-")


def unwanted_motif(entry):
    """Recurring Washington administrative sheets repeatedly vetoed in review."""
    title = entry.get("t") or ""
    return (bool(re.search(
        r"\b(?:permanent system of highways|(?:public|u\.?s\.?) reservations)\b",
        title, re.I))
        and is_capital(entry) and str(entry["id"]) not in starred())


def is_birds_eye(entry):
    return "birds-eye-views" in (entry.get("g") or [])


def held_back(entry, topic):
    """
    Whether a map is kept out of a selection it was not chosen for.

    The United States, and Washington within it, are thinned to a
    share -- plenty of both is worth seeing, and 82% of the pool is
    American, so dropping either would empty the feed rather than
    balance it. Only where nobody expressed an interest: pick an era and
    you still get what the era holds, which is mostly America.

    Land ownership is not thinned but dropped. Plat books, county atlas
    pages and estate surveys are a large, uniform block -- 399 maps, and
    one page of parcel outlines looks much like the next on a panel.
    They had an option of their own until nobody wanted it: a topic in
    the settings is also a topic in the review queue, so 399 maps that
    were never going to be served were still being put in front of
    somebody to look at. The option is gone and so is the obligation.

    Held back from everything rather than cut from the pool, which is
    the one thing that would have cost something. The schedule is divmod
    by the pool's length over a hash of its membership, so dropping 399
    maps reshuffles every topic and voids the review already done
    against them. These keep their slots and a stand-in is served
    instead -- see crowded_out for the longer version of that argument.

    Asked at pick time and never used to build a pool.
    """
    if is_land(entry) or retired_only(entry) or unwanted_motif(entry):
        return True
    if topic == "all" and is_birds_eye(entry):
        return True
    return is_broad(topic) and crowded_out(entry)


def maps_for(entries, topic):
    """
    The subset of the pool a topic -- theme, era, or cell -- selects.

    Every topic gets its whole subset. The crowded groups are held back
    from the broad selections at pick time instead -- see crowded_out --
    because a pool that changes shape reshuffles the schedule built on
    it, and a review already done is the thing that reshuffle destroys.
    """
    if topic == "all":
        return entries
    if CELL_SEP in topic:
        theme, era = topic.split(CELL_SEP, 1)
        return [e for e in entries
                if theme in (e.get("g") or []) and in_era(e, era)]
    if topic.startswith("era-"):
        return [e for e in entries if in_era(e, topic)]
    return [e for e in entries if topic in (e.get("g") or [])]

EPOCH = date(1970, 1, 1)

# Fields that change on every run without the map having changed. If
# only these differ, the file is left alone -- otherwise a re-run makes
# a commit that says nothing.
VOLATILE_FIELDS = ("generated", "image_checked", "ink_bytes")


# ============================================================
# selection
# ============================================================

def day_index(day):
    """Days since the epoch. The one number the whole schedule turns on."""
    return (day - EPOCH).days


def order_for(entries, category, cycle):
    """
    The order this category's maps are shown in during one pass through
    the pool. Sorting by a hash of the id gives a shuffle that is stable
    (same inputs, same order, on any machine and in any Python) without
    storing a schedule anywhere. The cycle number is in the hash, so the
    next pass through the pool comes out in a different order.
    """
    def key(entry):
        seed = "{}|{}|{}|{}".format(SALT, category, cycle, entry["id"])
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return sorted(entries, key=key)


def candidates_for(entries, category, day):
    """
    The day's pick first, then the maps that stand in for it if its image
    turns out to be gone.

    The stand-ins are drawn from half a cycle away, not from the days
    that follow. `ordered` *is* the schedule, so ordered[position + 1] is
    not a spare map, it is tomorrow's map: stepping into it to dodge a
    dead image hands the reader the same map two days running, and the
    repair for a missing image becomes the thing they actually notice.
    (It is what put the same chart of the coast of Maine on screen on
    both 2026-09-16 and 2026-09-17.)

    Half a cycle is the furthest point from the day being covered, in
    either direction -- twelve days for the smallest topic the plugin
    offers, years for the pool as a whole. A stand-in still comes round
    again on its own day, once, that far away.
    """
    entries = preferred(entries)
    index = day_index(day)
    total = len(entries)
    cycle, position = divmod(index, total)
    ordered = order_for(entries, category, cycle)
    picks = [ordered[position]]
    gap = max(1, total // 2)
    for offset in range(max(MAX_SKIPS, BALANCE_SKIPS)):
        stand_in = (position + gap + offset) % total
        # Only reachable on a pool far smaller than any topic offered,
        # where half a cycle wraps back onto the day itself.
        if stand_in != position:
            picks.append(ordered[stand_in])
    return picks


# ============================================================
# images
# ============================================================

LOC_IIIF = "https://tile.loc.gov/image-services/iiif/"


LOC_ITEM = "https://www.loc.gov/item/"


def item_url(entry):
    """
    Where a reader goes to see the thing itself.

    The Library's ids slot into its own item path. A map from anywhere
    else carries the URL it came from, because the Library has no page
    for it -- without this every Rijksmuseum map linked to
    loc.gov/item/rijks:NG-478/, which is a 404 with a credible shape.
    """
    return entry.get("u") or LOC_ITEM + str(entry["id"]) + "/"


def iiif_base(service):
    """
    Where a map's IIIF service lives.

    The Library's service ids are bare ("service:gmd:gmd433:..."), so
    they take the Library's prefix. A second source carries its own
    endpoint instead -- the Rijksmuseum serves through Micrio -- and
    says so by storing a whole URL. Asked this way rather than by a
    source field because the answer is a property of the string: a
    service id cannot begin with a scheme, and a URL always does.
    """
    return service if "://" in service else LOC_IIIF + service


def iiif(service, box, quality="gray"):
    """
    One image URL. "!w,h" means "fit inside this box", so the map keeps
    its proportions whatever box it is given.
    """
    return "{}/full/!{},{}/0/{}.jpg".format(
        iiif_base(service), box[0], box[1], quality)


# How to ask each host for the scan at its own size. IIIF 2 spells that
# `full` and IIIF 3 renamed it `max`, and nothing accepts both: measured,
# the Library answers 400 to `max`, and the Rijksmuseum's Micrio host
# answers 400 to `full`. Keyed on the host rather than the source,
# because a map's service is either a bare Library id or a whole URL.
MASTER_SIZE = {"iiif.micr.io": "max"}
MASTER_SIZE_DEFAULT = "full"


def master_url(entry):
    """
    The largest the archive will serve, for someone who wants to print it.

    The scan at its own size rather than fitted to a panel, and in
    colour: the feed asks for grey because a panel is grey, and a sheet
    of paper is not.
    """
    base = iiif_base(entry["s"])
    host = base.split("://", 1)[-1].split("/", 1)[0]
    size = MASTER_SIZE.get(host, MASTER_SIZE_DEFAULT)
    return "{}/full/{}/0/default.jpg".format(base, size)


def master_pixels(entry):
    """
    (width, height) of what master_url serves, or None.

    Worth saying next to the link: it is the number that decides whether
    a map can be printed at the size somebody wants it.
    """
    width, height = entry.get("w"), entry.get("h")
    if not (width and height):
        return None
    return int(width), int(height)


def image_urls(entry):
    """
    The Library's IIIF service does the resizing and the greyscale
    conversion, so a size is just a different URL -- which is why the
    base is in the payload too.
    """
    return {
        # The one the markup uses, and the one warm() warms. Same box,
        # same quality, same string -- a mismatch in any of the three
        # and the device is back to waiting for a cold render.
        "image": iiif(entry["s"], WARM_BOX, WARM_QUALITY),
        "image_og": iiif(entry["s"], OG_BOX),
        "image_x": iiif(entry["s"], X_BOX),
        "image_color": iiif(entry["s"], DEFAULT_BOX, "default"),
        "thumb": iiif(entry["s"], (320, 320)),
        "probe": iiif(entry["s"], PROBE_BOX),
        "image_base": iiif_base(entry["s"]),
    }


_budget_started = [None]
_checked = {}


def budget_left():
    """Seconds of image checking still allowed this run."""
    if _budget_started[0] is None:
        _budget_started[0] = time.monotonic()
    return CHECK_BUDGET - (time.monotonic() - _budget_started[0])


def probe_kilopixels(entry):
    """
    How many thousand pixels the probe render comes back as. The master
    dimensions are in the pool, so this costs nothing and needs no
    download: IIIF fits the sheet inside PROBE_BOX without cropping or
    stretching it, which is the same arithmetic.

    None when the pool does not record the size, which leaves the ink
    check with nothing to normalise against and so no opinion.
    """
    width, height = entry.get("w") or 0, entry.get("h") or 0
    if not width or not height:
        return None
    scale = min(PROBE_BOX[0] / width, PROBE_BOX[1] / height, 1.0)
    return (width * scale) * (height * scale) / 1000


def image_state(url, kilopixels=None):
    """
    ('ok' | 'thin' | 'dead' | 'unknown', bytes). Only 'dead' and 'thin'
    move the pick; a timeout or a 500 leaves the day's map exactly where
    it was, which is the difference between a bad minute at LOC and a
    different map. A HEAD is enough -- the image service reports the
    rendered size without sending the picture.

    Without kilopixels there is nothing to measure density against, so
    the map is taken as it is rather than judged on its byte count.
    """
    if url in _checked:
        return _checked[url]
    req = urllib.request.Request(url, method="HEAD",
                                 headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=CHECK_TIMEOUT) as resp:
            if resp.status >= 400:
                return "unknown", 0
            size = int(resp.headers.get("Content-Length") or 0)
            if not size:
                return "unknown", 0
            if kilopixels:
                thin = size / kilopixels < MIN_INK_DENSITY
            else:
                thin = False
            result = ("thin" if thin else "ok"), size
    except urllib.error.HTTPError as e:
        result = ("dead" if e.code in DEAD_CODES else "unknown"), 0
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError,
            ConnectionError, OSError, ValueError):
        return "unknown", 0
    _checked[url] = result
    return result


def warm(urls):
    """
    Ask LOC for every derivative the recipe is about to point devices
    at, so the first device to ask gets a cached file instead of a
    render. A HEAD is enough -- the service still has to produce the
    image to report its length, and a HEAD on a cold size measured 3.0s
    against 0.41s for the GET that followed it.

    Takes the URLs the feed will carry rather than the services behind
    them, so what is warmed is the exact string a device will ask for. A
    derivative warmed at a size no row names is not warmed at all.

    Failures are not fatal and not even reported per map: a derivative
    that would not warm is a derivative the device will wait for, which
    is the situation this is improving on, not one it has to guarantee.
    """
    urls = sorted(set(urls))
    if not urls:
        return 0

    def touch(url):
        req = urllib.request.Request(url, method="HEAD",
                                     headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=WARM_TIMEOUT) as resp:
                return resp.status == 200
        except Exception:
            return False

    started = time.monotonic()
    total, warmed = len(urls), 0
    # Two passes. A render that ran past the timeout on the first pass
    # has usually finished by the second, and the file is then sitting in
    # the cache waiting to be acknowledged rather than made again.
    for attempt in (1, 2):
        with ThreadPoolExecutor(max_workers=WARM_WORKERS) as pool:
            results = list(pool.map(touch, urls))
        warmed += sum(1 for ok in results if ok)
        urls = [url for url, ok in zip(urls, results) if not ok]
        if not urls:
            break
    print("warmed {}/{} images in {:.0f}s{}".format(
        warmed, total, time.monotonic() - started,
        ", {} still cold".format(len(urls)) if urls else ""))
    return warmed


# ============================================================
# payload
# ============================================================

# A caption box has a fixed height; a description does not. 6% of the
# pool has none at all and 37% runs to a full paragraph, so a layout that
# wants one predictable line needs one cut for it.
# A sentence ends on a long word or on a year -- "...on July 1, 1862."
# is a sentence end, while "no. 4." and "Wis." are not. Requiring four
# characters of one kind or the other in front of the stop is what tells
# them apart.
ROLE_SUFFIX = re.compile(
    r"[\s,]*\b(?:Creator|Author|Artist|Cartographer|Engraver|Editor|"
    r"Publisher|Contributor|Compiler|Surveyor|Lithographer|Draftsman|"
    r"Printer|Illustrator|Translator|Associated Name|Former Owner|"
    r"Donor|Engraver|Owner|Etcher|Collaborator|Annotator|Recipient|"
    r"Signer|Bookseller|Dedicatee|Patron|Binder|Papermaker|Draughtsman|"
    r"Attributed Name|cartr?ographer|engraver)"
    r"\.?\s*$", re.I)

SENTENCE_SPLIT = re.compile(
    r"(?:(?<=[a-z]{4}[.!?])|(?<=\d{4}[.!?]))\s+(?=[\"'\[(A-Z])")


# ============================================================
# byline
# ============================================================
#
# The caption was reading:
#
#   Published by Porter, Seward, 1784-1838 in Bath, Me.? : Seward Porter, 1837
#
# which is three faults in one line. The creator is a catalogue heading,
# surname first with life dates attached -- 73% of the pool is inverted
# and 33% carries dates. The published string is a MARC 260 imprint,
# "Place : Publisher, Date", so the "in" was followed by a publisher and
# a colon rather than a place. And in 932 cases that publisher is the
# creator, printed twice in one breath.
#
# What a reader wants is who made it, where it was published and when.
# For a postcard the place of printing is a trap -- German lithographers
# printed views of everywhere -- but a map is different: Paris in 1790
# against London in 1776 is the provenance, and what the map depicts is
# in the title already.

# "1784-1838", "1625?-", "approximately 1600-", "active 1750-1776" and
# "17th century" -- the question mark sits on either side of the dash.
LIFE_DATES = re.compile(
    r"[\s,]*\(?(?:active\s+|fl\.?\s*|b\.?\s*|d\.?\s*|ca\.?\s*|circa\s+|approximately\s+)?"
    r"(?:[-\u2013]\s*(?:\d{3,4}\??|cir\w*)"
    r"|\d{3,4}\??(?:\s*or\s*\d+)?\s*(?:[-\u2013]\s*(?:\d{0,4}\??|cir\w*))?"
    r"|\d{1,2}(?:st|nd|rd|th)\s+century)\)?\.?\s*$", re.I)
# A rank or role trailing a second comma. Jr and Sr are kept: they belong
# to the name, where "Sir" and "surveyor general" belong to the record.
HONORIFIC = re.compile(
    r",\s*(?:Sir|Dame|Lord|Lady|Mrs|Mr|Dr|Rev|Hon|Capt|Captain|Lt|Lieut|"
    r"Lieutenant|Col|Colonel|Gen|General|Maj|Major|Sgt|surveyor general|"
    r"surveyor|engineer|cartographer|delineator)\.?\s*$", re.I)
NAME_SUFFIX = re.compile(r",\s*(Jr|Sr|II|III)\.?\s*$", re.I)
PARENTHETICAL = re.compile(r"\s*\([^)]*\)")
PARTICLE = re.compile(
    r"^(?:d'|de|del|della|van|von|der|den|le|la|du|des|di|da|af|zu|ten|ter)$", re.I)
# A firm is not a person and must never be turned around: "G.W. & C.B.
# Colton & Co" is the name of the house, not Colton's surname.
FIRM = re.compile(r"&|\b(?:Co|Inc|Ltd|Bros|Sons|Company|Firm)\b\.?", re.I)
NAME_PART = re.compile(r"^[^\W\d_][\w'.\u0301\u0306\ufe20\ufe21-]*\.?$", re.UNICODE)


def person(name):
    """'Porter, Seward, 1784-1838' -> 'Seward Porter'. Bodies left alone."""
    n = (name or "").strip().strip("[]").strip()
    if not n:
        return ""
    for _ in range(3):                    # role and dates stack, either order
        n = ROLE_SUFFIX.sub("", n)
        n = LIFE_DATES.sub("", n)
    n = PARENTHETICAL.sub("", n).strip().strip(" ,;")
    n = re.sub(r"[\s,]*[-\u2013]\s*$", "", n).strip(" ,;")   # a dash with no date behind it
    for _ in range(2):
        n = HONORIFIC.sub("", n).strip().strip(" ,;")
    suffix = ""
    found = NAME_SUFFIX.search(n)
    if found:
        suffix, n = ", " + found.group(1) + ".", n[:found.start()].strip()
    if n.count(",") != 1 or FIRM.search(n):
        return n + suffix                 # a body, a firm, or too tangled
    surname, rest = (part.strip() for part in n.split(","))
    parts = rest.split()
    if not parts or len(parts) > 5 or not all(
            NAME_PART.match(part) or PARTICLE.match(part) for part in parts):
        return n + suffix
    lead = []
    while parts and PARTICLE.match(parts[-1].rstrip(".")):
        lead.insert(0, parts.pop())
    given, particle = " ".join(parts), " ".join(lead)
    joined = (particle + surname) if particle.endswith("'") else \
        " ".join(part for part in (particle, surname) if part)
    return (" ".join(part for part in (given, joined) if part) + suffix).strip()


PLACE_UNKNOWN = re.compile(
    r"^\[?(?:s\.?\s*l\.?|s\.?\s*n\.?|n\.?\s*p\.?|"
    r"(?:place of publication|publisher) not identified)[\]\s.,]*"
    r"(?:s\.?\s*n\.?|s\.?\s*l\.?)?[\]\s.,]*$", re.I)
# A qualifier belonging to the place: "Bath, Me.", "Washington, D.C."
PLACE_QUALIFIER = re.compile(r"^(?:[A-Z]{1,2}\.?[A-Z]?\.?|[A-Z][a-z]{1,10}\.?)$")
# Anything from the printing trade means the publisher has crept in.
TRADE = re.compile(r"&|\b(?:lith|litho|lithograph\w*|engr\w*|print\w*|pub\w*|"
                   r"drawn|sc|del|Co|Inc|Ltd|Bros|Sons)\b\.?", re.I)


def published_in(imprint):
    """
    The place of publication, when the imprint is structured enough to say.

    Only half these imprints keep to the shape MARC 260 describes. A
    colon separates place from publisher and can be trusted; a bare comma
    cannot, because "New York, Hughes & Bailey, c1916" puts the firm in
    the middle. So: everything before the colon, or before the first
    comma, plus one short qualifier -- and nothing at all when the string
    is free text. 62% of the pool yields a place that way, and the rest
    says nothing rather than saying "S.l." to somebody's wall.
    """
    text = (imprint or "").strip()
    if not text:
        return ""
    text = re.split(r"\s*:\s*", text, 1)[0]
    parts = [part.strip() for part in text.split(",")]
    place = parts[0]
    if len(parts) > 1 and PLACE_QUALIFIER.match(parts[1].rstrip("?")):
        place = place + ", " + parts[1]
    place = re.sub(r"\s*\?", "", place).strip().strip("[]").strip(" ,;:")
    if not place or PLACE_UNKNOWN.match(place) or TRADE.search(place):
        return ""
    if re.search(r"\d", place) or len(place.split()) > 4:
        return ""
    return place


def byline(entry):
    """
    Who made it, where it came out, and when -- as one readable clause.

    The caption sits beside the title rather than under it, so this has
    to read on from the title in smaller type: "Chart of the coast of
    Maine" then "by Seward Porter in Bath, Me., 1837". Every branch is
    prose, because a branch that starts mid-sentence reads as a bug.
    """
    who = person(entry.get("c"))
    # A body's trailing stop reads badly before our comma -- "Railway
    # Company., 1898" -- but an initial and a generational suffix keep
    # theirs: "A. J." and "Lucas, Jr." are not sentences ending.
    last = who.rsplit(" ", 1)[-1]
    if who.endswith(".") and len(last) > 2 and not NAME_SUFFIX.search(who):
        who = who[:-1]
    where = published_in(entry.get("pub"))
    year = str(entry.get("y") or "")
    if who and where:
        return "by {} in {}, {}".format(who, where, year).rstrip(", ")
    if who:
        return "by {}, {}".format(who, year).rstrip(", ")
    if where:
        return "Published in {}, {}".format(where, year).rstrip(", ")
    return year


def short_description(text, limit=120):
    """
    One sentence that earns its place. Descriptions are a run of
    catalogue notes and the first is often the blandest ("Relief shown
    pictorially."), so take the longest that fits rather than the first
    -- length is a decent proxy for which note actually says something.
    """
    text = (text or "").strip()
    if not text or len(text) <= limit:
        return text
    sentences = [s.strip() for s in SENTENCE_SPLIT.split(text) if s.strip()]
    fitting = [s for s in sentences if len(s) <= limit]
    if fitting:
        # The opening sentence if it says anything -- it is the one the
        # cataloguer led with. Otherwise the fullest one that fits, since
        # a lead like "Relief shown pictorially." is filler and the
        # sentence after it is the one worth reading.
        if fitting[0] is sentences[0] and len(sentences[0]) >= 40:
            return sentences[0]
        return max(fitting, key=len)
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:.-") + "..."


# A rename would go here. TRMNL stores a value derived from an
# option's text, so changing one orphans every install that had it:
# the stored string matches nothing, the axis goes unconstrained, and
# the reader silently gets every era instead of the one they picked --
# which looks exactly like the feed working.
#
# Empty because the one rename this recipe has made ("The 1700s" ->
# "Before 1800") was reverted before any install saw it. Adding a new
# era alongside an existing one is free; only renaming needs this. The
# shape to use is in the commit that added it.
LEGACY_LABELS = {}


def label_aliases(topics, picks):
    """
    Every string a topic might arrive as, mapped to its key. Covers the
    label itself, the lowercase-underscored form TRMNL derives from it,
    that form with the apostrophe or ampersand normalised, and the key.
    Cheap insurance: a settings panel and a feed disagreeing about a
    string is invisible until every selection quietly means "all maps".
    """
    out = {}
    for topic in topics:
        if topic not in picks:
            continue
        label = TOPIC_LABELS[topic]
        snake = label.lower().replace(" ", "_")
        plain = snake.replace("'", "").replace("&", "and")
        for alias in (label, label.lower(), snake, plain,
                      snake.replace("'", ""),
                      snake.replace("&", "and"),
                      plain.replace("-", "_"),
                      re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", plain)),
                      topic):
            out[alias] = topic
    for alias, topic in LEGACY_LABELS.items():
        if topic in picks:
            out.setdefault(alias, topic)
    return out


# TRMNL refuses a polling response over 100KB, so the combined feed
# carries only what markup cannot derive. Every image URL is a suffix on
# image_base is a prefix of every image URL,
# and the credit lines are the same on every map -- so those ride once at
# the top level, or not at all.
# The feed carries three days, not one, and this is why.
#
# The pick used to be chosen here against the UTC date and baked into
# the file, so the map changed at the same instant worldwide. In Berlin
# that is 02:05, which reads as a new day. In Los Angeles it is 17:05
# the *previous* afternoon, and in Auckland it lands at midday and
# swaps the map while somebody is looking at it.
#
# The device knows better: trmnl.system.timestamp_utc plus
# trmnl.user.utc_offset is the viewer's own local time, so the markup
# works out its own local day and asks for that day's map.
#
# Three days, because offsets run -12 to +14: the 24 hours one file is
# live span about 50 hours of local time, which always crosses two or
# three midnights, and it comes to three for any publish hour.
DAY_SPAN = (-1, 0, 1)

# A pick is a list, not an object. At 55 cells across 3 days, field
# names alone would cost about 20KB of the 95KB TRMNL allows. The order
# is the contract with the markup, and selection.liquid unpacks it into
# named variables so the layout stays readable.
# The description and the credit are gone from here. Neither reached a
# screen: the live markup draws the title and the byline, and the two
# settings that guarded them were off. The description alone was 13.5KB
# of a 78.9KB feed -- 17% of a payload with a hard 95KB ceiling, spent
# on a line nobody saw.
PICK_FIELDS = (
    "image", "title_short", "year", "byline",
    "place", "category_label", "item_id",
)

# Refuse to publish a feed TRMNL will reject. Failing loudly leaves
# yesterday's good file on the screen; shipping an oversized one takes
# the plugin into a degraded state and stops it refreshing.
MAX_FEED_BYTES = 95_000


def slim(payload):
    return [payload.get(k, "") for k in PICK_FIELDS]


def published_days(feed):
    """{day: {topic: pick}} out of a feed file, or nothing usable."""
    days = feed.get("days")
    if not isinstance(days, dict):
        return {}
    # A feed written against a different PICK_FIELDS cannot be carried
    # forward pick by pick, because the markup unpacks by position.
    if list(feed.get("pick_fields") or []) != list(PICK_FIELDS):
        return {}
    return {day: picks for day, picks in days.items()
            if isinstance(picks, dict)}


def load_published(path=TOPICS_PATH):
    """The live feed, or nothing if there isn't one to read."""
    try:
        with open(path) as fh:
            return published_days(json.load(fh))
    except (OSError, ValueError):
        return {}


def image_alive(url):
    """
    False only when the image is definitively gone. A timeout or a 500 is
    not evidence of anything, and must not unseat a map that is already
    on screens.
    """
    req = urllib.request.Request(url, method="HEAD",
                                 headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=CHECK_TIMEOUT) as resp:
            return resp.status < 400
    except urllib.error.HTTPError as e:
        return e.code not in DEAD_CODES
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError,
            ConnectionError, OSError, ValueError):
        return True


def still_stands(standing, probe):
    """
    Whether a pick that has already gone out can stay. Shape first --
    anything the markup could not unpack is not a pick -- and then, on
    the day it matters, whether the image is still there.

    Thinness is deliberately not rechecked. Whether the map carried
    enough ink was settled when it was chosen; asking again would let a
    changed threshold move a day somebody is already looking at, which
    is the thing this is here to prevent.

    A veto is the exception, and the difference is that a person made
    it. Carrying a day forward exists so a map does not move under
    someone mid-look; it does not exist to keep shipping a map that has
    been looked at and refused.
    """
    if not isinstance(standing, list) or len(standing) != len(PICK_FIELDS):
        return False
    if not all(isinstance(field, str) for field in standing):
        return False
    if not standing[0]:
        return False
    if standing[PICK_FIELDS.index("item_id")] in vetoed():
        return False
    if not probe or budget_left() <= 0:
        return True
    return image_alive(standing[0])


def cell_label(topic):
    """"Bird's-Eye Views" or "Bird's-Eye Views, 1870 - 1899"."""
    if CELL_SEP in topic:
        theme, era = topic.split(CELL_SEP, 1)
        return "{}, {}".format(TOPIC_LABELS.get(theme, theme),
                               TOPIC_LABELS.get(era, era))
    return TOPIC_LABELS.get(topic, topic.replace("-", " ").title())


# How long a headline may run before it is cut. Titles here are
# catalogue titles: 45% are over 64 characters and the long ones are
# often a whole sentence of description, so the cut has to land
# somewhere that reads as a phrase rather than mid-clause.
#
# 120 rather than something smaller because the titles that get cut are
# not marginal -- their median full length is 134 characters. Measured
# over the pool, 88 truncates 10% and 120 truncates 4%, while the median
# caption grows only from 51 to 55 characters: raising the limit does
# not lengthen most captions, it just stops chopping the long ones. The
# longest caption anyone sees is 122 characters.
TITLE_LIMIT = 120
SUBTITLE_MARKERS = (" : ", " ; ", " -- ", " \u2014 ")


def balance_brackets(text):
    """A cut inside a devised title leaves "[North America from the" --
    close it rather than leave the bracket hanging."""
    if text.count("[") > text.count("]"):
        text += "]"
    if text.count("(") > text.count(")"):
        text += ")"
    return text


TRANSLATIONS_PATH = os.path.join(HERE, "translations.json")
_english = {}


def load_translations():
    global _english
    try:
        with open(TRANSLATIONS_PATH) as fh:
            _english = json.load(fh).get("titles") or {}
    except (OSError, ValueError):
        _english = {}
    return _english


# ------------------------------------------------------------
# catalogue shorthand
# ------------------------------------------------------------
# A catalogue title is written for a card index, not a wall. Square
# brackets mean the words were supplied by a cataloguer rather than
# printed on the map; a trailing colon or slash is ISBD punctuation
# joining fields that are not here; "[i.e. 1865]" is a correction to a
# date printed wrong. All of it is information about the record, and
# none of it is information about the picture.
#
# 425 of 4,971 maps carry brackets and 195 are bracketed end to end.
# "Mississipi [i.e. Mississippi]" -- the bracket holds the correction,
# so the word before it is the one to drop. Taking the bracket out
# instead would keep the cataloguer's misspelling and throw away the
# fix, which is backwards. 166 titles in this pool.
IE_NOTE = re.compile(r"\S+\s*\[\s*i\.?\s*e\.?\s*([^\]]+)\]", re.I)
SIC_NOTE = re.compile(r"\s*[\[(]\s*sic\.?\s*[\])]", re.I)
BRACKETS = re.compile(r"[\[\]]")
ISBD_TAIL = re.compile(r"[\s:;/,=]+$")
ISBD_HEAD = re.compile(r"^[\s:;/,=]+")


def clean_catalogue(text):
    """
    A catalogue title with the cataloguing taken out.

    A correction takes the place of what it corrects: "Mississipi [i.e.
    Mississippi]" becomes "Mississippi". (sic) goes whole. Then the
    bracket
    characters, keeping what is inside them: the words are the title,
    only the marks around them are the convention. Then the ISBD
    punctuation that joins a title to fields the panel is not showing.
    """
    if not text:
        return text
    cleaned = IE_NOTE.sub(r"\1", text)
    cleaned = SIC_NOTE.sub("", cleaned)
    cleaned = BRACKETS.sub("", cleaned)
    cleaned = ISBD_HEAD.sub("", ISBD_TAIL.sub("", cleaned))
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip() or text


def title_line(entry):
    """
    The title, trimmed to something that fits a headline. The full title
    stays available as `title`.

    Cut at a subtitle marker where there is one, otherwise at the last
    clause boundary that fits, and only as a last resort mid-phrase with
    an ellipsis -- which is 10% of the pool rather than the 37% a plain
    character cut produced.
    """
    rendered = _english.get(entry["t"]) or {}
    # English replaces the original rather than joining it: the panel has
    # room for one caption, and a reader who cannot read Latin is not
    # helped by being shown the Latin as well. The pool keeps both.
    #
    # Checked here as well as where it is written: the cache outlives any
    # one rule, and a caption refused today must not ship because it was
    # stored before the rule existed.
    import translate
    english = translate.tidy(entry["t"], rendered.get("en"))
    if entry["id"] in untranslated() or correction_is_stale(entry):
        english = None
    # A caption somebody wrote by hand outranks both: the machine's
    # attempt, and the catalogue's own words that a flag falls back to.
    title = corrected(entry) or (
        english if english and translate.usable(entry["t"], english)
        else entry["t"])
    # Before the length is measured, not after: cleaning can free thirty
    # characters, and truncating first would spend the budget on
    # punctuation and then cut a real word to pay for it.
    title = clean_catalogue(title)
    if len(title) <= TITLE_LIMIT:
        return title

    for marker in SUBTITLE_MARKERS:
        if marker in title:
            head = title.split(marker)[0].strip(" ,:;-")
            if 20 <= len(head) <= TITLE_LIMIT:
                return balance_brackets(head)

    window = title[:TITLE_LIMIT + 1]
    cut = max(window.rfind(", "), window.rfind("; "), window.rfind(" -- "))
    if cut >= 25:
        return balance_brackets(window[:cut].strip(" ,;:-"))

    trimmed = window.rsplit(" ", 1)[0].rstrip(" ,;:.-")
    return balance_brackets(trimmed) + "\u2026"


def build_payload(entry, category, day, pool, checked, ink_bytes=0):
    aspect = round(entry["w"] / float(entry["h"]), 3)
    urls = image_urls(entry)
    # "Braun, Georg, 1540 or 1541-1622 Creator." -- the catalogue's role
    # term, which belongs in a record and not in a byline. 283 of 4,971
    # maps carry one. Stripped here rather than in harvest.py so the
    # committed pool is fixed without waiting for a re-crawl.
    creator = ROLE_SUFFIX.sub("", entry.get("c") or "").strip(" ,;")
    place = entry.get("p") or ""

    payload = {
        "date": day.isoformat(),
        "day_index": day_index(day),
        "category": category,
        "category_label": cell_label(category),
        "heading": "MAP OF THE DAY",

        "title": entry["t"],
        "title_short": title_line(entry),
        "year": str(entry["y"]),
        "creator": creator,
        "place": place,
        "collection": entry.get("col", ""),
        "description": entry.get("d", ""),
        "medium": entry.get("m", ""),
        "published": entry.get("pub", ""),
        "scale": entry.get("sc", ""),
        "subjects": entry.get("subj", []),
        # Separated with a dot, not a comma: a subject term can contain
        # a comma of its own ("Civil War, 1861-1865").
        "subjects_line": " \u00b7 ".join(entry.get("subj", [])),

        # Ready-made lines, for the common case where the layout wants one
        # string under the title rather than four fields to arrange.
        "byline": byline(entry),
        "subtitle": " - ".join(p for p in (place, entry.get("col", "")) if p),
        # Imprint and scale, the two details that are specific to a map
        # rather than to its subject. Either may be missing.
        "imprint": " - ".join(p for p in (entry.get("pub", ""),
                                          entry.get("sc", "")) if p),

        "image": urls["image"],
        "image_og": urls["image_og"],
        "image_x": urls["image_x"],
        "image_color": urls["image_color"],
        "thumb": urls["thumb"],
        # Build any other size from this: <base>/full/!w,h/0/gray.jpg
        "image_base": urls["image_base"],
        "image_width": entry["w"],
        "image_height": entry["h"],
        "aspect": aspect,
        "orientation": "landscape" if aspect >= 1.0 else "portrait",

        "source": CREDIT,
        "rights": RIGHTS,
        "item_url": item_url(entry),
        "item_id": entry["id"],

        "pool_size": pool["count"],
        "pool_generated": pool.get("generated", ""),
        "image_checked": checked,
        "ink_bytes": ink_bytes,
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return payload


# ============================================================
# curation
# ============================================================

# Maps a person has looked at and said no to, by item id. A veto is the
# one judgement no measurement makes for us: a scan that is technically
# fine and still not worth a day of someone's wall.
#
# It marks the map dead rather than removing it from the pool, and that
# distinction is the whole design. The schedule is divmod(day, len(pool))
# over a hash ordering of the pool's *membership*, so dropping one entry
# changes the length, reshuffles every cycle, and moves every future pick
# -- including the ones just reviewed. Reviewing would rewrite the thing
# being reviewed. Marked dead, the pool is untouched, nothing shuffles,
# and the single slot falls through to its stand-in half a cycle away.
CURATION_PATH = os.path.join(HERE, "curation.json")
_vetoed = None


_untranslated = None

CORRECTIONS_PATH = os.path.join(HERE, "corrections.json")
_corrections = None
_starred = None
_stale = set()


def corrections():
    """
    Captions written by hand, read once.

    The flag list is the blunt repair: it drops a bad translation and
    puts the catalogue's own words back, which needs nobody to write
    anything but leaves a reader looking at French. This is the other
    half -- somebody reads the caption, works out what the translator
    got wrong, and writes the line that should have been there. It beats
    both the machine and the fallback, because a person who has looked
    at the source is a better authority than either.

    Kept in its own file rather than in curation.json, which
    apply_decisions.py rewrites from a pasted block and would drop
    anything it does not recognise.
    """
    global _corrections
    if _corrections is None:
        try:
            with open(CORRECTIONS_PATH) as fh:
                _corrections = json.load(fh)
        except (OSError, ValueError):
            _corrections = {}
    return _corrections


def correction_is_stale(entry):
    fix = corrections().get(str(entry["id"]))
    return bool(fix and fix.get("was") is not None and fix["was"] != entry["t"])


def corrected(entry):
    """The hand-written caption for this entry, if it still applies."""
    fix = corrections().get(str(entry["id"]))
    if not fix:
        return None
    # A correction answers one particular caption. Archives do re-catalogue,
    # and a correction left pointing at text that has since changed would
    # put the answer to one question against another. Dropped, and the
    # pending_rewrites reports it for review; the original is served meanwhile.
    if correction_is_stale(entry):
        _stale.add(str(entry["id"]))
        return None
    return fix.get("title") or None


def fix_in_force(entry):
    """Whether a hand-written caption is the one this entry now carries.

    A flag and a rewrite are two halves of one job, and the review page
    could not tell them apart: a map already rewritten looked exactly
    like one still waiting, so the same map got flagged again every
    round and a flag that had worked read as a flag that had not.

    Asked of the correction rather than inferred from the caption on the
    page, which title_line has already cut to panel width -- a shortened
    title is not an unfixed one, and comparing the two strings would
    call every long caption outstanding.
    """
    return corrected(entry) is not None


def stale_corrections():
    """Corrections whose caption has moved since they were written."""
    return set(_stale)



def _curation():
    try:
        with open(CURATION_PATH) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def vetoed():
    """The set of vetoed item ids, read once."""
    global _vetoed
    if _vetoed is None:
        _vetoed = {str(i) for i in (_curation().get("vetoed") or [])}
    return _vetoed


def starred():
    """Ids somebody marked as worth showing, read once."""
    global _starred
    if _starred is None:
        _starred = {str(i) for i in (_curation().get("starred") or [])}
    return _starred


def preferred(pool):
    """
    What a topic actually draws from.

    A veto is a judgement about one map. A star is a judgement that takes
    effect only in company: a topic with enough of them serves those and
    nothing else, one without enough keeps everything.

    Deciding it per topic is the point. Keeping only approved maps
    everywhere would be a different recipe -- the breadth here is paid
    for by the tail, and the thinnest cells hold 25 maps and would
    vanish below CELL_MIN at the first cut, taking a reader's selection
    with them. So shallow topics are never asked to carry a starred
    rotation and deep ones switch the moment they can.

    This reshuffles the topic it switches, which is sound where the usual
    rule is not: everything in the new order was approved by hand, so
    there is nothing unreviewed to be surprised by. The pool itself is
    untouched, so no other topic moves.
    """
    chosen = starred()
    if not chosen:
        return pool
    kept = [e for e in pool if str(e["id"]) in chosen]
    return kept if len(kept) >= STAR_MIN else pool


def all_topics(entries):
    """Every selection a reader can make: themes, eras, and deep cells."""
    themes = [slug for slug, _ in THEMES]
    eras = [slug for slug, _l, _a, _b in ERAS]
    out = list(themes) + list(eras)
    for theme in themes:
        if theme == "all":
            continue
        for era in eras:
            key = cell_key(theme, era)
            if len(maps_for(entries, key)) >= CELL_MIN:
                out.append(key)
    return out


def star_progress(entries, topics):
    """Per topic: how many of its maps are starred, and whether it switched."""
    out = {}
    for topic in topics:
        pool = maps_for(entries, topic)
        have = sum(1 for e in pool if str(e["id"]) in starred())
        out[topic] = {"starred": have, "depth": len(pool),
                      "needs": max(0, STAR_MIN - have),
                      "on": have >= STAR_MIN,
                      "capped": len(pool) < STAR_MIN}
    return out


def untranslated():
    """
    Ids whose English caption a person has flagged as wrong.

    The map stays; only the translation goes, and the catalogue's own
    words take its place. That is the whole repair, and it needs nobody
    to write a replacement: the original was always there, and a title
    in the language it was catalogued in is a title, where "Antimony"
    for Antietam is a lie a reader cannot detect.

    A flag is also evidence. One report of Graubunden shown as "Grey
    bandages" is what turned up the rule that a one-word caption is a
    name, which put 114 captions right at once. These accumulate for
    the next time someone goes looking.
    """
    global _untranslated
    if _untranslated is None:
        _untranslated = {str(i) for i in (_curation().get("untranslate") or [])}
    return _untranslated


def pick(entries, category, day, check):
    """The day's map, skipping images that are vetoed, gone or blank."""
    scheduled = candidates_for(entries, category, day)
    # A veto applies whether or not the images are being checked --
    # it is a decision about the map, not about its file.
    candidates = [e for e in scheduled
                  if e["id"] not in vetoed()
                  and not held_back(e, category)]
    if not candidates:
        # Every stand-in vetoed too. Rather than leave the cell empty,
        # show the day's map and say so; the review will come round to
        # it again.
        #
        # Land ownership is excepted, because this is the one path that
        # could still serve one: it has no option of its own any more,
        # so a parcel survey reaching a panel through here would be a
        # map nobody can ask for arriving where nobody asked.
        sys.stderr.write("  {} {}: every candidate is vetoed\n"
                         .format(category, day.isoformat()))
        candidates = [e for e in scheduled
                      if not is_land(e) and not unwanted_motif(e)
                      and not (category == "all" and is_birds_eye(e))] or scheduled
    import review_preferences
    candidates = review_preferences.current().select(candidates, starred(), vetoed())
    if not check or budget_left() <= 0:
        return candidates[0], "skipped", 0
    for entry in candidates:
        if budget_left() <= 0:
            return entry, "skipped", 0
        state, size = image_state(image_urls(entry)["probe"],
                                  probe_kilopixels(entry))
        if state in ("ok", "unknown"):
            return entry, state, size
        sys.stderr.write("  {} is {}, trying the next one\n"
                         .format(entry["id"],
                                 "gone" if state == "dead" else
                                 "mostly blank paper ({}KB)".format(size // 1024)))
    # Every stand-in failed too, which says something is wrong at the far
    # end rather than with this particular map. Show the day's map.
    return candidates[0], state, size


def review_manifest(entries, day, days, path, measure_images=True):
    """
    What is coming, for someone to look at before it ships.

    Every cell's pick for the next `days` days, from day+3 onward --
    the feed already carries today and tomorrow, and those are frozen
    for the people mid-look, so the first day a veto can still change
    is the third.

    Deduplicated by map, because one map fills several cells on
    different days and nobody should be asked about it twice. Ordered
    thinnest first: 50 maps a day is more than anyone will look at, but
    the ones most likely to be a bad day on a wall cluster at one end,
    so the list can be worked until it stops turning up anything and
    then abandoned.

    The ink is measured here rather than read from quality.json, which
    covers 3,034 of 4,971 maps -- and an unmeasured map sorting first
    would have put 399 unknowns at the top and buried the ranking. A
    HEAD at PROBE_BOX gives the same number for the price of a request.
    """
    import translate
    load_translations()
    previous = {}
    try:
        with open(path) as fh:
            old = json.load(fh)
        previous = dict(old.get("measurements") or {})
        previous.update({row["id"]: row for row in old.get("items", [])})
    except (OSError, ValueError):
        pass
    themes = [s for s, _ in THEMES]
    eras = [s for s, _, _, _ in ERAS]
    topics = themes + eras + [c for c in
                              (cell_key(t, e) for t in themes if t != "all"
                               for e in eras)
                              if len(maps_for(entries, c)) >= CELL_MIN]

    found = {}
    for shift in range(3, 3 + days):
        that_day = day + timedelta(days=shift)
        for topic in topics:
            subset = maps_for(entries, topic)
            if not subset:
                continue
            # What will actually ship, which means past anything already
            # vetoed -- otherwise a second pass re-asks about every map
            # refused in the first.
            entry = pick(subset, topic, that_day, check=False)[0]
            if str(entry["id"]) in vetoed():
                continue
            # The caption as shown, and what it was made from. A flag is
            # no use to whoever has to diagnose it without the source
            # and the language it was read as: the three together say
            # whether the fault is the rule, the glossary, or the
            # detector.
            shown = title_line(entry)
            cached = _english.get(entry["t"]) or {}
            # Only when English actually replaced the catalogue's words.
            # title_line also truncates, and a shortened title is not a
            # translated one -- comparing the two strings called 37 of
            # 155 translated when none of them were.
            rendered_en = translate.tidy(entry["t"], cached.get("en"))
            was_translated = bool(rendered_en
                                  and translate.usable(entry["t"], rendered_en)
                                  and entry["id"] not in untranslated())
            row = found.setdefault(entry["id"], {
                "id": entry["id"],
                "title": shown,
                "source": entry["t"] if was_translated else "",
                "lang": cached.get("lang") or "" if was_translated else "",
                # Whether a hand-written caption is in force, and whether
                # one was written against text the archive has since
                # re-catalogued. Together they let the page say which
                # flags are answered, which are still waiting, and which
                # have an answer that no longer applies.
                "fixed": fix_in_force(entry),
                "stale": str(entry["id"]) in stale_corrections(),
                "year": str(entry.get("y") or ""),
                "byline": byline(entry),
                "thumb": iiif(entry["s"], (400, 400), "default"),
                "full": iiif(entry["s"], WARM_BOX, WARM_QUALITY),
                # The scan at its own size, for printing, with what that
                # size is. Distinct from "full" above, which is the warm
                # panel image: this one is the master.
                "master": master_url(entry),
                "pixels": master_pixels(entry),
                "item": item_url(entry),
                "when": [],
            })
            row["when"].append({"day": that_day.isoformat(), "cell": topic})
            row["_entry"] = entry

    # Measure the ink on everything in the window, thinnest first. The
    # bar the daily job uses is MIN_INK_DENSITY; these are all above it
    # or they would not have been picked, so this is ordering rather
    # than filtering -- it says which end of the list is worth a look.
    def measure(row):
        entry = row["_entry"]
        kpx = probe_kilopixels(entry)
        state, size = image_state(image_urls(entry)["probe"], kpx)
        row["density"] = round(size / kpx) if kpx and size else None
        row["state"] = state
        return row

    rows = list(found.values())
    if not measure_images:
        for row in rows:
            old = previous.get(row["id"], {})
            same_image = old.get("thumb") == row.get("thumb")
            row["density"] = old.get("density") if same_image else None
            row["state"] = "cached" if row["density"] is not None else "unchecked"
    # Two passes, as warm() does: a render that ran past the timeout on
    # the first pass has usually finished by the second, and asking
    # again reads it from cache rather than making it twice. Without
    # this, 139 of 706 came back unmeasured and sorted to the top of the
    # list, which buries the maps actually worth looking at.
    for attempt in ((1, 2) if measure_images else ()):
        todo = [r for r in rows if r.get("density") is None]
        if not todo:
            break
        with ThreadPoolExecutor(max_workers=WARM_WORKERS) as pool:
            list(pool.map(measure, todo))
    for row in rows:
        row.pop("_entry", None)
    # Keep observations for thin images too: otherwise an offline rebuild
    # would forget why they were dropped and re-offer them as unmeasured.
    measurements = {row["id"]: {"thumb": row["thumb"], "density": row["density"]}
                    for row in rows}
    # Drop what the daily job will reject anyway. A map under the ink
    # bar never reaches a screen -- it is probed on the day it becomes
    # the middle of the feed and a stand-in takes its place -- so asking
    # someone about it spends their attention on a map that was never
    # going to ship, and teaches them the list is full of noise.
    thin = [r for r in rows if r["density"] is not None
            and r["density"] < MIN_INK_DENSITY]
    rows = [r for r in rows if r not in thin]
    # Unmeasurable sorts first: a map we could not read is the one most
    # worth a human glance. Then thinnest, which is where a dull sheet
    # that still clears the bar will be.
    rows.sort(key=lambda r: (r["density"] is not None, r["density"] or 0))
    if thin:
        print("  {} below the ink bar, left out -- the daily job skips "
              "those on its own".format(len(thin)))
    for n, row in enumerate(rows):
        row["rank"] = n + 1
    out = {
        "kind": "map-of-the-day",
        "measurements": measurements,
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "from": (day + timedelta(days=3)).isoformat(),
        "to": (day + timedelta(days=2 + days)).isoformat(),
        "vetoed": sorted(vetoed()),
        "starred": sorted(starred()),
        # Per topic, so the page can say which selections are curated and
        # which still need stars. Without it a finished topic and an
        # untouched one look the same, and the work has no end.
        "progress": star_progress(entries, all_topics(entries)),
        "star_min": STAR_MIN,
        "items": rows,
    }
    with open(path, "w") as fh:
        json.dump(out, fh, separators=(",", ":"), sort_keys=True)
        fh.write("\n")
    print("{} maps to review over {} days -> {}"
          .format(len(rows), days, os.path.relpath(path, os.getcwd())))
    return 0


# ============================================================
# self-test
# ============================================================

def review_terms(entry):
    return ({("theme", theme) for theme in entry.get("g") or []}
            | {("subject", subject.casefold().strip())
               for subject in entry.get("subj") or [] if subject.strip()})


def review_preferences(entries):
    """Estimate whether a theme or subject beats the overall star rate."""
    stars, vetoes = Counter(), Counter()
    reviewed = approved = 0
    for entry in entries:
        if is_birds_eye(entry):
            continue
        item = str(entry["id"])
        if item in vetoed():
            vetoes.update(review_terms(entry))
        elif item in starred():
            stars.update(review_terms(entry))
            approved += 1
        else:
            continue
        reviewed += 1
    if not reviewed:
        return {}
    baseline = approved / reviewed
    # Twenty votes at the overall rate temper small or one-sided samples.
    return {term: (stars[term] + 20 * baseline) / (votes + 20) - baseline
            for term, votes in (stars + vetoes).items() if votes >= 8}


def highlight_score(entry, preferences):
    scores = [preferences[term] for term in sorted(review_terms(entry))
              if term in preferences]
    return sum(scores) / len(scores) if scores else 0


def curate_manifest(entries, day, path):
    """
    The topics nearest their starring threshold, and enough undecided
    maps in each to clear it.

    Prioritize undecided maps whose themes and subjects resemble
    approved maps. Use the topic's rotation to break ties.

    Rows carry the same field names the postcard recipe emits, so one
    page shell draws both -- the same arrangement review_page.html
    already has.
    """
    import review_preferences as motifs

    topics = all_topics(entries)
    progress = star_progress(entries, topics)
    preferences = review_preferences(entries)
    motif_preferences = motifs.current()

    short = sorted(
        (STAR_MIN - progress[topic]["starred"], topic)
        for topic in topics
        if topic.split(CELL_SEP, 1)[0] != "birds-eye-views"
        and not progress[topic].get("on") and not progress[topic].get("capped"))

    chosen, rows, offered = [], {}, 0
    for need, topic in short:
        if offered >= CURATE_ROWS or len(chosen) >= CURATE_CELLS:
            break
        pool = maps_for(entries, topic)
        total = len(pool)
        if not total:
            continue
        cycle = day_index(day) // total
        free = [e for e in order_for(pool, topic, cycle)
                if str(e["id"]) not in starred() and e["id"] not in vetoed()
                and not is_land(e) and not retired_only(e)
                and not unwanted_motif(e) and not is_birds_eye(e)]
        free.sort(key=lambda entry: highlight_score(entry, preferences),
                  reverse=True)
        free = motif_preferences.rank(free)
        # Never past the budget, so the last topic in is trimmed rather
        # than the file overrunning. A topic that only fits in part is
        # still worth offering: its header says how many more it needs
        # and the next build carries the rest.
        take = free[:min(need * CURATE_OFFER, CURATE_ROWS - offered)]
        if not take:
            continue
        chosen.append({"cell": topic,
                       "label": cell_label(topic),
                       "starred": progress[topic]["starred"],
                       "need": need,
                       "depth": progress[topic]["depth"],
                       "undecided": len(free),
                       "ids": [e["id"] for e in take]})
        offered += len(take)
        for entry in take:
            rows.setdefault(entry["id"], entry)

    items = [{
        "id": entry["id"],
        "title": title_line(entry),
        "date": str(entry.get("y") or ""),
        "place": byline(entry),
        "thumb": iiif(entry["s"], (400, 400), "default"),
        "item": item_url(entry),
        "holding": entry.get("col") or "",
        # Left unmeasured rather than probed. The review queue measures
        # ink because a mushy scan is the thing it exists to catch; this
        # queue asks whether a map is worth showing, which is a judgement
        # the picture makes for itself, and probing 552 images to put a
        # number beside it would cost more than it tells anyone.
        "score": None,
        "suggestion": motif_preferences.advice(entry),
    } for entry in rows.values()]

    out = {
        "kind": "map-of-the-day",
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "star_min": STAR_MIN,
        "cells": chosen,
        "items": items,
        "short_cells": len(short),
        "short_stars": sum(need for need, _ in short),
        "switched": sum(1 for t in topics if progress[t].get("on")),
        "capped": sum(1 for t in topics if progress[t].get("capped")),
    }
    write_json(path, out)
    sys.stderr.write(
        "{} maps across {} topics to curate, {} stars clears them "
        "({} of {} short topics, {} stars outstanding overall)\n"
        .format(offered, len(chosen), sum(c["need"] for c in chosen),
                len(chosen), len(short), out["short_stars"]))
    return 0


def correction_failures(entries):
    """Check applicable rewrites, while retaining dormant and stale work."""
    by_id = {str(e["id"]): e for e in entries}
    failures, dormant, stale = [], [], []
    for item, fix in corrections().items():
        entry = by_id.get(item)
        if entry is None:
            dormant.append(item)
            continue
        if correction_is_stale(entry):
            stale.append(item)
            if corrected(entry) is not None:
                failures.append(f"stale correction {item} is still served")
            continue
        served = title_line(entry)
        wanted = clean_catalogue(fix["title"])
        if not (served == wanted or wanted.startswith(served.rstrip(" .…"))):
            failures.append(f"correction {item} is not what gets served: {served!r}")
    if dormant:
        print(f"NOTICE: {len(dormant)} corrections retained for entries outside the current pool")
    if stale:
        print("NOTICE: changed catalogue captions need review: " + ", ".join(stale))
        print("Run python3 pending_rewrites.py --task for the current source text")
    return failures


def stand_in_failures(entries, key, day, near_days=NEAR_DAYS):
    """Check neighbours inside the actual (possibly starred) rotation."""
    span = len(preferred(entries))
    if not span:
        return [f"{key}: no rotation to check"]
    stand_ins = {e["id"] for e in candidates_for(entries, key, day)[1:]}
    if not stand_ins:
        return [f"{key}: no stand-in at all on {day.isoformat()}"]
    failures = []
    for near in range(-near_days, near_days + 1):
        neighbour = day + timedelta(days=near)
        # A cycle boundary reshuffles the order independently. Uniqueness
        # is guaranteed inside a cycle, not between different shuffles.
        if day_index(neighbour) // span != day_index(day) // span:
            continue
        scheduled = candidates_for(entries, key, neighbour)[0]["id"]
        if scheduled in stand_ins:
            failures.append(f"{key}: a stand-in on {day.isoformat()} is the "
                            f"map scheduled for {neighbour.isoformat()}")
    return failures


def selftest(entries, day):
    """
    The properties the schedule has to have, checked against the real
    pool rather than a fixture. Worth running before publishing and after
    any change to the selection code.
    """
    failures = []
    total = len(entries)
    # The pool and the rotation stopped being the same thing when stars
    # arrived: a topic with enough of them draws only from those, so the
    # cycle is divmod by the starred count, not by the pool. Checks about
    # what the pool contains keep using `total`; checks about what comes
    # round when use `drawn`. Conflating them is how the postcard
    # selftest came to call a correct rotation a fault -- it sampled 400
    # days of a 301-day cycle, found 99 repeats, and failed -- which
    # threw away every review that carried stars.
    drawn = preferred(entries)
    spin = len(drawn)
    index = day_index(day)
    cycle, position = divmod(index, spin)

    # Missing entries retain their corrections; changed text waits for review.
    failures.extend(correction_failures(entries))
    by_id = {str(e["id"]): e for e in entries}

    # 0b. A star only takes effect in company. A topic with enough of
    #     them serves those and nothing else; one without enough is
    #     untouched, which is what stops curation from costing a reader
    #     a selection they chose.
    global _starred
    held_stars = _starred
    try:
        topics = all_topics(entries)
        deep = max(topics, key=lambda t: len(maps_for(entries, t)))
        thin = min(topics, key=lambda t: len(maps_for(entries, t)))
        deep_pool, thin_pool = maps_for(entries, deep), maps_for(entries, thin)
        if len(thin_pool) >= STAR_MIN:
            failures.append("no topic is below STAR_MIN, so the switchover "
                            "check proves nothing")

        _starred = {str(e["id"]) for e in deep_pool[:STAR_MIN]}
        served = [pick(maps_for(entries, deep), deep,
                       day + timedelta(days=n), False)[0] for n in range(3, 43)]
        stray = [e["id"] for e in served if str(e["id"]) not in _starred]
        if stray:
            failures.append("a topic at the threshold served {} unstarred "
                            "maps, e.g. {}".format(len(stray), stray[0]))

        _starred = set(sorted(_starred)[:-1])
        served = [pick(maps_for(entries, deep), deep,
                       day + timedelta(days=n), False)[0] for n in range(3, 23)]
        if all(str(e["id"]) in _starred for e in served):
            failures.append("one star short and the topic switched anyway")

        _starred = {str(e["id"]) for e in thin_pool}
        served = [pick(maps_for(entries, thin), thin,
                       day + timedelta(days=n), False)[0] for n in range(3, 23)]
        if not all(served):
            failures.append("a topic shallower than STAR_MIN lost its maps")

        _starred = {str(e["id"]) for e in deep_pool[:STAR_MIN]}
        if (len(maps_for(entries, deep)) != len(deep_pool)
                or len(maps_for(entries, thin)) != len(thin_pool)):
            failures.append("starring filtered the pool, which reshuffles "
                            "every topic built on it")
        progress = star_progress(entries, [deep, thin])
        if not (progress[deep]["on"] and progress[deep]["needs"] == 0):
            failures.append("progress does not report the topic that switched")
        if not progress[thin]["capped"]:
            failures.append("progress does not mark a topic that never can")
    finally:
        _starred = held_stars

    # 1. The same day gives the same map, every time it is asked.
    if (candidates_for(entries, "all", day)[0]["id"]
            != candidates_for(entries, "all", day)[0]["id"]):
        failures.append("selection is not deterministic")

    # 1b. The byline, at the strings that taught it each rule. A
    #     catalogue heading is not a byline: surname-first with life
    #     dates, a MARC imprint with the publisher in the middle, and a
    #     cataloguer's "S.l." for a place nobody recorded.
    for want, creator, imprint, year in (
            ("by Seward Porter in Bath, Me., 1837",
             "Porter, Seward, 1784-1838", "Bath, Me.? : Seward Porter, 1837", 1837),
            ("by Jean Baptiste Bourguignon d'Anville in Paris, 1790",
             "Anville, Jean Baptiste Bourguignon d', 1697-1782",
             "Paris : Dezauche, 1790?", 1790),
            # a body and a firm are never turned around
            # s.n. means the publisher is unrecorded, not the place --
            # Washington is known and belongs in the line
            ("by United States. Corps of Topographical Engineers in "
             "Washington, D.C., 1862",
             "United States. Corps of Topographical Engineers",
             "Washington, D.C.? : s.n., 1862", 1862),
            ("by G.W. & C.B. Colton & Co in New York, 1872",
             "G.W. & C.B. Colton & Co", "New York, 1872", 1872),
            # the firm in the middle of an imprint is not the place
            ("by T. M. Fowler in New York, 1916",
             "Fowler, T. M. (Thaddeus Mortimer), 1842-1922",
             "New York, Hughes & Bailey, c1916", 1916),
            # a rank belongs to the record, a generational suffix to the name
            ("by J. H. Baker in Saint Paul, 1874",
             "Baker, J. H., surveyor general", "Saint Paul : s.n., 1874", 1874),
            ("by Fielding Lucas, Jr. in Baltimore, 1823",
             "Lucas, Fielding, Jr.", "Baltimore : F. Lucas, 1823", 1823),
            # nothing recorded beats printing the abbreviation for nothing
            ("by N. Michler, 1867",
             "Michler, N. (Nathaniel), 1827-1881", "S.l. : s.n., 1867", 1867),
            ("1863", "", "", 1863),
    ):
        got = byline({"c": creator, "pub": imprint, "y": year})
        if got != want:
            failures.append("byline: {!r} not {!r}".format(got, want))

    # 1c. And no catalogue shorthand reaches a screen, anywhere in the pool.
    junk = re.compile(r"\bS\.l\.|\bs\.n\.|18--|\?|not identified", re.I)
    leaked = [e["id"] for e in entries if junk.search(byline(e))]
    if leaked:
        failures.append("{} bylines still carry catalogue shorthand, e.g. {}"
                        .format(len(leaked), byline(
                            [e for e in entries if e["id"] == leaked[0]][0])))

    # 2. Ids are unique, which is what makes one pass through the pool
    #    show every map exactly once with no repeats.
    ids = [e["id"] for e in entries]
    if len(set(ids)) != total:
        failures.append("pool has {} duplicate ids"
                        .format(total - len(set(ids))))

    # 3. Day n of the cycle really is position n of that cycle's order,
    #    sampled across the whole cycle. (Checking all of them would mean
    #    re-sorting the pool once per day of the cycle.)
    order = [e["id"] for e in order_for(drawn, "all", cycle)]
    step = max(1, spin // 50)
    for offset in range(0, spin, step):
        wanted = day + timedelta(days=offset - position)
        got = candidates_for(entries, "all", wanted)[0]["id"]
        if got != order[offset]:
            failures.append("day {} picked {}, expected {}"
                            .format(wanted.isoformat(), got, order[offset]))
            break

    # 4. The next pass through the pool is in a different order, so the
    #    same map does not come back on the same day every cycle.
    if order == [e["id"] for e in order_for(drawn, "all", cycle + 1)]:
        failures.append("the shuffle does not change between cycles")

    # 5. Consecutive days differ. (Only guaranteed inside a cycle: the
    #    map either side of a cycle boundary is drawn from two different
    #    shuffles, so it can coincide once in a pool's worth of days.)
    for offset in (0, 1, 2, spin // 3, spin - position - 2):
        d = day + timedelta(days=offset)
        if day_index(d) // spin != cycle:
            continue
        if (candidates_for(entries, "all", d)[0]["id"]
                == candidates_for(entries, "all", d + timedelta(days=1))[0]["id"]):
            failures.append("same map two days running at " + d.isoformat())

    # 5b. And a stand-in is never a nearby day's map. Check 5 only ever
    #     looked at candidates_for(...)[0], the scheduled pick, so it saw
    #     a clean schedule while the skip path quietly served tomorrow's
    #     map to cover today's dead image -- a repeat the reader sees and
    #     the test did not. The whole candidate list has to be clear of
    #     the days around it, not just the first entry.
    #     The smallest topic rides along, because a topic is a much
    #     shorter cycle than the pool and is the only place the wrap
    #     guard in candidates_for can fire. It is also where the reader
    #     met this bug: Nautical Charts, not the whole collection.
    topics = [s for s, _ in THEMES] + [s for s, _, _, _ in ERAS]
    smallest = min(topics, key=lambda s: len(maps_for(entries, s)))
    for topic in ("all", smallest):
        sub = maps_for(entries, topic)
        # Stars can shorten a 221-map topic to a 105-map rotation.
        # Cycle boundaries must use the same pool as candidates_for.
        span = len(preferred(sub))
        for offset in (0, 1, 2, span // 3):
            d = day + timedelta(days=offset)
            if day_index(d) // span != day_index(day) // span:
                continue
            failures.extend(stand_in_failures(sub, topic, d))

    # 5c. The carry-forward contract. A published day is only safe to
    #     copy across if the row still means what the markup will unpack,
    #     so the shape rules are what keep a bad feed from propagating.
    good = slim(build_payload(entries[0], "all", day, {"count": total}, "ok"))
    for ok_expected, row, why in (
            (True,  good,                        "a well-formed row stands"),
            (False, good[:-1],                   "a short row is not a pick"),
            (False, good + [""],                 "a long row is not a pick"),
            (False, [""] + good[1:],             "a row with no image is not a pick"),
            (False, dict(enumerate(good)),       "a dict is not a row"),
            (False, [None] + good[1:],           "a non-string field is not a pick"),
    ):
        if still_stands(row, probe=False) is not ok_expected:
            failures.append("carry-forward: " + why)
    # And a feed written against different fields cannot be carried at
    # all, because the markup unpacks a row by position.
    live = {"pick_fields": list(PICK_FIELDS), "days": {"1": {"all": good}}}
    if not published_days(live):
        failures.append("carry-forward: a matching feed was not read back")
    for bad in ({"pick_fields": list(PICK_FIELDS)[:-1], "days": {"1": {}}},
                {"days": {"1": {}}},
                {"pick_fields": list(PICK_FIELDS), "days": []}):
        if published_days(bad):
            failures.append("carry-forward: a mismatched feed was carried")

    # 5d. A veto moves its own slot and nothing else. This is what lets
    #     a person review what is coming and say no to it: if vetoing
    #     reshuffled the schedule, every pick they had just approved
    #     would move and the review would never converge. Marked dead
    #     rather than removed, the pool's length and hash order are
    #     untouched, so only the vetoed slot falls to its stand-in.
    global _vetoed
    keep = _vetoed
    try:
        sample_days = [day + timedelta(days=i) for i in range(3, 18)]
        sample_topics = ["all", smallest]
        _vetoed = set()
        was = {(t, d): pick(maps_for(entries, t), t, d, False)[0]["id"]
               for t in sample_topics for d in sample_days}
        victim = was[(sample_topics[0], sample_days[3])]
        _vetoed = {victim}
        now = {(t, d): pick(maps_for(entries, t), t, d, False)[0]["id"]
               for t in sample_topics for d in sample_days}
        moved = [k for k in was if was[k] != now[k]]
        expected = [k for k in was if was[k] == victim]
        if sorted(moved) != sorted(expected):
            failures.append(
                "a veto moved {} slots, expected {}"
                .format(len(moved), len(expected)))
        if victim in now.values():
            failures.append("a vetoed map is still scheduled")
    finally:
        _vetoed = keep

    # 5e. A translation may not rename the thing it describes. A caption
    #     of one word is a name, and a translator given a name with no
    #     sentence around it renders it as vocabulary -- Antietam came
    #     back "Antimony", which is the map that was vetoed as a mineral
    #     chart. Nor may a translation say anything foul its source did
    #     not; that is compared rather than filtered, so a real place
    #     name survives.
    import translate
    failures.extend("translation guard: " + f
                    for f in translate.usable_failures())

    # 5f. The crowded groups are thinned where nobody chose them, and
    #     whole where somebody did. The Library collects where it sits,
    #     so a sixth of the pool is Washington; a reader who has picked
    #     nothing should not be shown the same city every week, and a
    #     reader who picks Land Ownership should get all of it.
    # Measured on what is served, not on the pool: the pool is no longer
    # thinned, because thinning it reshuffled every cell built on it.
    served = [pick(maps_for(entries, "all"), "all",
                   day + timedelta(days=n), False)[0] for n in range(3, 63)]
    capital_share = sum(1 for e in served if is_capital(e)) / len(served)
    raw_share = sum(1 for e in entries if is_capital(e)) / max(1, len(entries))
    if capital_share > raw_share * 0.6:
        failures.append(
            "Washington is {:.0%} of what the general feed serves, barely "
            "down from {:.0%} of the pool".format(capital_share, raw_share))
    # The country, on the broad feed as a whole rather than on "All
    # Maps" alone. Sixty days of one topic cannot tell the two cases
    # apart: it reads 50% American with no thinning at all and 38% with
    # it, so a threshold between them is noise, not a test. Every broad
    # selection over 120 days reads 73% against 56%, which is a gap a
    # check can stand on.
    broad_served = [pick(maps_for(entries, topic), topic,
                         day + timedelta(days=n), False)[0]
                    for topic in (t for t in all_topics(entries)
                                  if is_broad(t))
                    for n in range(3, 123)]
    broad_served = [e for e in broad_served if e is not None]
    if any(is_birds_eye(pick(entries, "all", day + timedelta(days=n),
                             False)[0]) for n in range(120)):
        failures.append("All Maps served a bird's-eye view")
    us_share = sum(1 for e in broad_served if is_american(e)) / max(
        1, len(broad_served))
    us_raw = sum(1 for e in entries if is_american(e)) / max(1, len(entries))
    if us_share > 0.65:
        failures.append(
            "the United States is {:.0%} of what the broad feed serves, "
            "against {:.0%} of the pool; the thinning is not biting"
            .format(us_share, us_raw))
    # Washington's share must compound with the country's, not replace
    # it. Asserted on the shares themselves rather than on what the feed
    # happens to serve, because the fault is invisible at today's
    # numbers and only bites once US_KEEP drops below DC_KEEP -- at
    # which point a Washington map becomes likelier to be served than
    # one of Ohio, and the capital's share of the feed climbs from 6% to
    # 16%. A runtime share check cannot see that coming; this can.
    washington = next((e for e in entries
                       if is_capital(e) and not is_land(e)), None)
    if washington is not None:
        want = US_KEEP * DC_KEEP
        got = crowded_share(washington)
        if abs(got - want) > 1e-9:
            failures.append(
                "a Washington map keeps {:.3f}, not US_KEEP x DC_KEEP = "
                "{:.3f}; the two shares replace instead of compounding, "
                "which promotes the capital the moment US_KEEP < DC_KEEP"
                .format(got, want))
    # Thinning must have somewhere to fall through to. With four
    # stand-ins against an 82% American pool, the odds that every
    # candidate is American are better than one in three, and the code
    # then serves the held-back map anyway.
    exhausted = 0
    checked = 0
    for topic in (t for t in all_topics(entries) if is_broad(t)):
        for n in range(3, 123):
            d = day + timedelta(days=n)
            cand = candidates_for(maps_for(entries, topic), topic, d)
            checked += 1
            if not [e for e in cand if e["id"] not in vetoed()
                    and not held_back(e, topic)]:
                exhausted += 1
    if exhausted > checked * 0.01:
        failures.append(
            "{} of {} broad days had every candidate held back and served "
            "one anyway; BALANCE_SKIPS is too small for this pool"
            .format(exhausted, checked))
    # A theme is a choice, and for most of them it is a choice of
    # America whether the reader knows it or not: bird's-eye views has
    # 15 non-American maps out of 1,224, roads-and-travel 6 of 589.
    # Thinning inside one has nothing to swap in, so it must not.
    for theme in ("birds-eye-views", "railroads", "world-and-hemispheres"):
        american = next((e for e in entries
                         if theme in (e.get("g") or []) and is_american(e)
                         and not is_land(e)), None)
        if american is not None and held_back(american, theme):
            failures.append(
                theme + " thins American maps, but it has almost none of "
                "anywhere else to show instead")

    # And the pool itself is untouched, whatever the topic. This is the
    # property that keeps a finished review finished.
    if len(maps_for(entries, "all")) != len(entries):
        failures.append("the general pool is being filtered, which "
                        "reshuffles every cell built on it")
    # A topic chosen by name gets everything its group covers.
    for theme in ("birds-eye-views", "railroads"):
        whole = [e for e in entries if theme in (e.get("g") or [])]
        if len(maps_for(entries, theme)) != len(whole):
            failures.append(theme + " is filtered, but it was chosen")
    # A retired theme is gone as a choice, and that is the point: a
    # topic in the settings is a topic in the review queue, so options
    # nobody wanted were costing somebody an afternoon a week.
    for retired in sorted(RETIRED_THEMES):
        if any(slug == retired for slug, _label in THEMES):
            failures.append(retired + " is still offered as a theme")
        if retired in all_topics(entries):
            failures.append(
                retired + " is still a topic, so the review queue will "
                "still ask about its maps")

    # But still in the pool, which is the part that costs nothing.
    # Dropping 1,493 maps would reshuffle every topic and void the
    # review already done; held back from everything, they keep their
    # slots and a stand-in is served.
    retired_maps = [e for e in entries if retired_only(e) or is_land(e)]
    if len(retired_maps) < 1000:
        failures.append(
            "only {} maps read as retired -- the rules that recognise "
            "them have stopped working".format(len(retired_maps)))
    if len(maps_for(entries, "all")) != len(entries):
        failures.append("a retirement has reached the pool, which "
                        "reshuffles every topic built on it")

    # A map that still carries a live theme is not retired by its
    # company: 223 city plans are also bird's-eye views and go on being
    # served as those. Retiring a theme must not take them with it.
    mixed = [e for e in entries
             if set(e.get("g") or []) & RETIRED_THEMES
             and set(e.get("g") or []) - RETIRED_THEMES
             and not is_land(e)]
    if not mixed:
        failures.append("no map carries both a retired and a live theme, "
                        "so the check below proves nothing")
    else:
        live = next(g for g in mixed[0]["g"] if g not in RETIRED_THEMES)
        if held_back(mixed[0], live):
            failures.append(
                "{} is held back from {}, which it still belongs to"
                .format(mixed[0]["id"], live))
    # Set apart, not merely thinned: under its own option and nowhere
    # else. Checked across every topic, not just the general feed,
    # because 373 of the 375 also carry another group -- 322 of them
    # city-plans -- so the themes are the door this has to close.
    for topic, _label in THEMES + [(slug, lab) for slug, lab, _a, _b in ERAS]:
        pool = maps_for(entries, topic)
        if len(pool) < CELL_MIN:
            continue
        shown = [pick(pool, topic, day + timedelta(days=n), False)[0]
                 for n in range(3, 33)]
        strays = [e["id"] for e in shown
                  if is_land(e) or retired_only(e)]
        if strays:
            failures.append(
                "a map from a retired theme should never be served, but "
                "{} of {} served for {} is one, e.g. {}".format(
                    len(strays), len(shown), topic, strays[0]))
    # The sampling above serves 30 maps a topic, and the parcel surveys
    # the title rule catches are 24 in 5,484 -- too rare to turn up in a
    # sample, which is how they were being served for a month without
    # anything noticing. Asked directly instead.
    by_title = [e for e in entries
                if PARCEL_TITLE.search(e.get("t") or "")
                and "land-ownership" not in (e.get("g") or [])]
    if not by_title:
        failures.append("no parcel survey is recognised by its title, so "
                        "the rule that reads them is not being exercised")
    for entry in by_title[:40]:
        if not held_back(entry, "all"):
            failures.append(
                "a parcel survey is served under All Maps: {} ({})".format(
                    (entry.get("t") or "")[:60], entry["id"]))
            break


    # There used to be a check here that the Land & Property option
    # still served its own maps. It passed for nothing: no option
    # selects them any more, so pick falls through to its last resort
    # and hands one back, and `all(is_land(...))` was true of a list
    # that should not have existed. Removed rather than repaired --
    # the contract it tested is the one that was deliberately dropped.

    # 5g. A text flag drops the translation and keeps the map. The two
    #     judgements are separate: a good map with a wrong caption is
    #     not a map to throw away, and a flag has to work without
    #     anybody writing a replacement.
    global _untranslated
    held = _untranslated
    try:
        load_translations()
        import translate
        renders = [e for e in entries
                   if (_english.get(e["t"]) or {}).get("en")
                   and translate.usable(e["t"], _english[e["t"]]["en"])]
        if renders:
            subject = renders[0]
            _untranslated = set()
            english_shown = title_line(subject)
            _untranslated = {subject["id"]}
            flagged_shown = title_line(subject)
            if english_shown == flagged_shown:
                failures.append("a text flag changed nothing")
            if not subject["t"].startswith(flagged_shown[:20].rstrip(".")):
                failures.append("a flagged map does not fall back to "
                                "the catalogue's own words")
            if subject not in maps_for(entries, "all"):
                failures.append("a text flag removed the map as well")
    finally:
        _untranslated = held

    # 5h. Cataloguing does not reach the wall. Brackets mean a title a
    #     cataloguer supplied, a trailing colon joins fields the panel
    #     is not showing, and "[i.e. X]" corrects a word printed wrong --
    #     where X is the correction, so the word before it is the one to
    #     drop. Getting that backwards would keep every misspelling and
    #     throw away every fix.
    for want, given in (
            ("North America to the Pacific", "[North America to the Pacific]"),
            ("Military map of Virginia", "Military map of Virginia,"),
            ("Map of Washington D.C.", "Map of Washington [D.C.]"),
            ("Chart of the coast of Maine", "Chart of the coast [sic] of Maine"),
            ("Carte du Mississippi", "Carte du Mississipi [i.e. Mississippi]"),
            ("Amerique septentrionale",
             "Amerique septentrion.lle [i.e. septentrionale]"),
            ("A plan of Boston", "A plan of Boston :"),
            ("Map of the Red River", "Map of the Red River"),
    ):
        got = clean_catalogue(given)
        if got != want:
            failures.append("clean_catalogue({!r}) = {!r}, want {!r}"
                            .format(given, got, want))
    left = [title_line(e) for e in entries]
    strays = sum(1 for t in left if "[" in t or "]" in t)
    if strays:
        failures.append("{} titles still carry brackets".format(strays))

    # 5i. Nothing may change the pool's shape. The schedule is divmod by
    #     its length over a hash of its membership, so a filter applied
    #     to the pool -- however sensible the filter -- reshuffles every
    #     cell built on it and voids any review already done. That is
    #     not hypothetical: thinning the general pool moved 80 slots and
    #     put 72 unreviewed maps in front of a reader four hours after
    #     they had finished. Everything that holds a map back now does
    #     it at pick time, where the cost is one slot.
    for topic in ("all", "era-1800-1849", "city-plans", "railroads"):
        subset = maps_for(entries, topic)
        expected = (entries if topic == "all"
                    else [e for e in entries
                          if (in_era(e, topic) if topic.startswith("era-")
                              else topic in (e.get("g") or []))])
        if len(subset) != len(expected):
            failures.append(
                "maps_for({!r}) returns {} of {} -- something is filtering "
                "the pool".format(topic, len(subset), len(expected)))

    # 6. Every topic offered as a setting is deep enough that a reader
    #    does not see the same map twice too soon.
    #
    #    Measured on what a topic *serves*, not what it selects. It used
    #    to count maps_for, which is the whole subset including every map
    #    held back from it -- so it read 437 for 1800-1849 while 148
    #    could actually be shown, and it would have passed just as
    #    happily if every map in a topic were held back.
    #
    #    Two numbers, because they answer different questions. Under
    #    DEPTH_FLOOR a topic has collapsed and the run fails. Under
    #    DEPTH_COMFORTABLE it is thinner than anyone would choose and
    #    the run says so every time without going red: Nautical Charts
    #    and Exploration have both shipped under a year since launch, so
    #    the year in the old comment was never a bar anything was held
    #    to, and quietly pretending otherwise is worse than printing the
    #    number.
    #    And that the measurement is the served one, against a topic
    #    whose maps are all held back. Today nothing is near the floor,
    #    so a depth check reading the wrong number passes either way --
    #    this is the case that tells the two apart.
    #    Not "a retired theme serves none", which was the first attempt
    #    and was false: city-plans selects 1,454 and serves 384, because
    #    the 713 that also carry a live theme are meant to go on being
    #    served under it. One map, held back for a reason that has
    #    nothing to do with the topic it is counted under.
    held = [{"id": "depth-probe", "t": "Plat of nowhere in particular",
             "g": ["railroads"], "y": 1880}]
    if len(maps_for(held, "railroads")) != 1:
        failures.append("the depth probe does not even select its own map")
    elif topic_depth(held, "railroads") != 0:
        failures.append(
            "a topic whose only map is held back reports a depth of {} -- "
            "the check is counting what it selects, not what it serves"
            .format(topic_depth(held, "railroads")))
    if not 0 < DEPTH_FLOOR < DEPTH_COMFORTABLE:
        failures.append(
            "the depth floor is {} and the comfortable mark {}, which is "
            "not a bar".format(DEPTH_FLOOR, DEPTH_COMFORTABLE))

    shallow = []
    for topic in [s for s, _ in THEMES] + [s for s, _, _, _ in ERAS]:
        serves = topic_depth(entries, topic)
        if serves < DEPTH_FLOOR:
            failures.append(
                "topic {} serves only {} maps, a repeat every {:.0f} "
                "months".format(topic, serves, serves / 30.4))
        elif serves < DEPTH_COMFORTABLE:
            shallow.append((topic, serves))
    if shallow:
        print("  thin, but shipping: " + ", ".join(
            "{} {:.0f}mo".format(topic, n / 30.4) for topic, n in shallow))

    #    And that the loop used the served number, not just that
    #    topic_depth exists. There are topics that answer differently
    #    either way: ones that select more than the comfortable mark and
    #    serve less. A loop counting what a topic selects would have
    #    nothing to say about them.
    discriminating = {
        topic for topic in ([s for s, _ in THEMES]
                            + [s for s, _, _, _ in ERAS])
        if len(maps_for(entries, topic)) >= DEPTH_COMFORTABLE
        and topic_depth(entries, topic) < DEPTH_COMFORTABLE}
    missed = sorted(discriminating - {t for t, _n in shallow})
    if not discriminating:
        print("  (no topic is shallow only once held-back maps are "
              "discounted, so this check proves nothing today)")
    elif missed:
        failures.append(
            "{} serves under the comfortable mark and was not reported; "
            "the depth loop is counting what topics select".format(
                missed[0]))

    # 6f. The printable link. Separate from the panel URL on purpose:
    #     the panel gets a map fitted to it in grey, a sheet of paper
    #     gets the scan in colour.
    hosts = {}
    for entry in entries:
        base = iiif_base(entry["s"])
        hosts.setdefault(base.split("://", 1)[-1].split("/", 1)[0], entry)
    for host, entry in sorted(hosts.items()):
        link = master_url(entry)
        if link == iiif(entry["s"], (800, 480)):
            failures.append("the printable link for " + host +
                            " is the panel image")
        if "/0/default.jpg" not in link:
            failures.append("the printable link for " + host +
                            " asks for grey: " + link)
    #     Pinned to the measurement rather than read back off
    #     MASTER_SIZE, which would pass whatever it said. IIIF 2 spells
    #     this size `full` and IIIF 3 `max`; Micrio answers 400 to
    #     `full`, the Library answers 400 to `max`.
    if "iiif.micr.io" in hosts:
        if not master_url(hosts["iiif.micr.io"]).endswith(
                "/full/max/0/default.jpg"):
            failures.append("Micrio must be asked for max, not " +
                            master_url(hosts["iiif.micr.io"]))
    if "tile.loc.gov" in hosts:
        if "/full/full/0/" not in master_url(hosts["tile.loc.gov"]):
            failures.append("the Library must be asked for full, not " +
                            master_url(hosts["tile.loc.gov"]))
    sized = next((e for e in entries if e.get("w") and e.get("h")), None)
    if sized and master_pixels(sized) != (int(sized["w"]), int(sized["h"])):
        failures.append("the size offered is not the scan's own")
    if master_pixels({"id": "x", "s": "y"}) is not None:
        failures.append("a map nobody measured is being given a size; a "
                        "guess is worse than silence next to a print link")

    # 6g. A map from somewhere other than the Library builds its own
    #     URLs. Both halves were written assuming one source: iiif_base
    #     prepended the Library's prefix to every service, and item_url
    #     put every id into loc.gov/item/ -- which for a Rijksmuseum map
    #     is a 404 with a credible shape, the worst kind, because it
    #     looks like a link that works.
    outside = next((e for e in entries if "://" in str(e.get("s") or "")), None)
    if outside is not None:
        built = iiif(outside["s"], (800, 480))
        if not built.startswith(outside["s"]):
            failures.append(
                "a map whose service is a whole URL got the Library's "
                "prefix bolted on: " + built[:90])
        if LOC_ITEM in item_url(outside):
            failures.append(
                "{} is not a Library map but links to {}"
                .format(outside["id"], item_url(outside)))
    # And the Library's own maps must still take the prefix.
    inside = next((e for e in entries if "://" not in str(e.get("s") or "")), None)
    if inside is not None:
        if not iiif(inside["s"], (800, 480)).startswith(LOC_IIIF):
            failures.append("a Library map lost its IIIF prefix")
        if not item_url(inside).startswith(LOC_ITEM):
            failures.append("a Library map lost its item URL")

    # 6h. The curation queue. Built here rather than read from disk, so
    #     this tests the builder and not whatever the last run left.
    import tempfile
    with tempfile.NamedTemporaryFile("w+", suffix=".json",
                                     delete=False) as tmp:
        curate_path = tmp.name
    curate_manifest(entries, day, curate_path)
    with open(curate_path) as fh:
        curated = json.load(fh)
    os.unlink(curate_path)
    topics_now = all_topics(entries)
    prog_now = star_progress(entries, topics_now)
    offered = curated.get("cells") or []
    rows_by_id = {i["id"] for i in (curated.get("items") or [])}
    if not offered:
        failures.append("the curation queue offers nothing, so none of "
                        "its properties are being tested")
    else:
        if len(offered) > CURATE_CELLS:
            failures.append("curation queue offers {} topics against a "
                            "limit of {}".format(len(offered), CURATE_CELLS))
        decided = starred() | {str(i) for i in vetoed()}
        asked = [i for c in offered for i in c["ids"]]
        stale = [i for i in asked if str(i) in decided]
        if any(is_birds_eye(by_id[str(i)]) or unwanted_motif(by_id[str(i)])
               for i in asked):
            failures.append("the curation queue suggested an excluded motif")
        if stale:
            failures.append(
                "{} of {} maps offered to curate were already starred or "
                "vetoed; asking twice is what makes a queue endless"
                .format(len(stale), len(asked)))
        orphan = [i for i in asked if i not in rows_by_id]
        if orphan:
            failures.append("{} offered ids have no row to draw"
                            .format(len(orphan)))
        wrong = [c["cell"] for c in offered
                 if prog_now.get(c["cell"], {}).get("on")
                 or prog_now.get(c["cell"], {}).get("capped")]
        if wrong:
            failures.append(
                "curation queue offers " + ", ".join(wrong[:3])
                + ", which are finished or can never switch")
        needs = [c["need"] for c in offered]
        if needs != sorted(needs):
            failures.append("curation queue is not nearest-first: {}"
                            .format(needs[:6]))
        if any(len(c["ids"]) > c["need"] * CURATE_OFFER for c in offered):
            failures.append("a topic was offered more than CURATE_OFFER "
                            "times its shortfall")
        asked_total = sum(len(c["ids"]) for c in offered)
        if asked_total > CURATE_ROWS:
            failures.append("curation queue is {} rows against a budget "
                            "of {}".format(asked_total, CURATE_ROWS))
        # And the pool is untouched by any of it.
        topic = offered[0]["cell"]
        if CELL_SEP in topic:
            theme, era = topic.split(CELL_SEP, 1)
            want = [e for e in entries
                    if theme in (e.get("g") or []) and in_era(e, era)]
        elif topic.startswith("era-"):
            want = [e for e in entries if in_era(e, topic)]
        elif topic == "all":
            want = entries
        else:
            want = [e for e in entries if topic in (e.get("g") or [])]
        if len(maps_for(entries, topic)) != len(want):
            failures.append("building the curation queue filtered the "
                            "pool, which reshuffles every topic built on it")

    # 6i. Every map lands in some era, and every era a reader may
    #     already have chosen still resolves.
    #
    #     The eras used to start at 1700, so 207 maps matched none of
    #     them and were reachable only through "All Maps" -- the oldest
    #     material in the pool, hidden by an axis that did not reach it.
    #
    #     And renaming an option orphans the installs that stored the
    #     old text: the string matches nothing, the axis goes
    #     unconstrained, and the reader gets every era instead of the
    #     one they picked. That failure looks exactly like the feed
    #     working, so it is asserted rather than trusted.
    homeless = [e for e in entries
                if not any(in_era(e, slug) for slug, _, _, _ in ERAS)]
    if homeless:
        years = sorted({e.get("y") for e in homeless if e.get("y")})
        failures.append(
            "{} maps match no era at all, e.g. year {}; they are "
            "reachable only through All Maps"
            .format(len(homeless), years[:4]))
    era_slugs = [slug for slug, _, _, _ in ERAS]
    resolves = label_aliases(era_slugs, set(era_slugs))
    known = set(era_slugs) | set(THEMES and dict(THEMES) or {})
    for stored, meant in LEGACY_LABELS.items():
        # The target still has to exist. Renaming an era a second time
        # and leaving this table pointing at the old key is the
        # realistic way this breaks, and it breaks silently.
        if meant not in known:
            failures.append(
                "a setting stored as {!r} is mapped to {}, which is not a "
                "selection any more".format(stored, meant))
        elif resolves.get(stored) != meant:
            failures.append(
                "a setting stored as {!r} no longer resolves to {}; every "
                "install that chose it silently gets all eras"
                .format(stored, meant))
    # Note on what this cannot do: the table is the only record of what
    # was once shipped, so a check reading it cannot notice an entry
    # being deleted outright. It catches the target going stale, which
    # is the way this actually goes wrong.

    # 7. Every map can produce a payload a template can render.
    pool = {"count": total, "generated": ""}
    for entry in entries:
        payload = build_payload(entry, "all", day, pool, "skipped")
        missing = [f for f in ("title", "title_short", "year", "image",
                               "item_url", "collection")
                   if not payload.get(f)]
        if missing:
            failures.append("{} has empty {}".format(
                entry["id"], ", ".join(missing)))
            break

    for failure in failures:
        print("FAIL: " + failure)
    if not failures:
        print("ok: {} maps, {} topics, no repeats within a cycle of "
              "{} days".format(total,
                               len(THEMES) + len(ERAS), total))
    return 1 if failures else 0


# ============================================================
# main
# ============================================================

def load_pool():
    try:
        with open(POOL_PATH) as fh:
            pool = json.load(fh)
    except (OSError, ValueError) as e:
        sys.stderr.write("cannot read {}: {}\n".format(POOL_PATH, e))
        return None
    if not pool.get("maps"):
        sys.stderr.write("pool is empty\n")
        return None
    pool["count"] = len(pool["maps"])
    return pool


def substantive(payload):
    """The payload minus the fields that move on their own. Recurses, so
    the combined file is compared by its maps rather than its clock."""
    out = {}
    for k, v in payload.items():
        if k in VOLATILE_FIELDS:
            continue
        if isinstance(v, dict):
            v = {kk: substantive(vv) if isinstance(vv, dict) else vv
                 for kk, vv in v.items()}
        out[k] = v
    return out


def write_json(path, payload):
    """Write the file, unless the only thing that changed is the clock."""
    try:
        with open(path) as fh:
            existing = json.load(fh)
        if substantive(existing) == substantive(payload):
            return False
    except (OSError, ValueError):
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(payload, fh, separators=(",", ":"), sort_keys=True)
        fh.write("\n")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="YYYY-MM-DD, defaults to today in UTC")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the picks, write nothing")
    parser.add_argument("--preview", type=int, metavar="N",
                        help="print the next N days of picks and exit")
    parser.add_argument("--no-check", action="store_true",
                        help="skip the image availability check")
    parser.add_argument("--selftest", action="store_true",
                        help="check the schedule's properties and exit")
    parser.add_argument("--review", type=int, metavar="DAYS",
                        help="write review.json: every cell's pick for the "
                             "next DAYS days, worst-measured first")
    parser.add_argument("--curate", action="store_true",
                        help="write curate.json: the topics nearest their "
                             "starring threshold, and enough undecided maps "
                             "in each to clear it")
    parser.add_argument("--recompute", action="store_true",
                        help="choose every day afresh, ignoring what is "
                             "already published")
    args = parser.parse_args()

    load_translations()
    pool = load_pool()
    if pool is None:
        # Whatever is already committed stays on screen. A missing pool is
        # a problem for the harvest job, not a reason to blank the plugin.
        return 1

    day = (date.fromisoformat(args.date) if args.date
           else datetime.now(timezone.utc).date())
    entries = pool["maps"]

    if args.selftest:
        return selftest(entries, day)

    if args.review:
        return review_manifest(entries, day, args.review,
                               os.path.join(HERE, "review.json"),
                               measure_images=not args.no_check)

    if args.curate:
        return curate_manifest(entries, day,
                               os.path.join(HERE, "curate.json"))

    if args.preview:
        for offset in range(args.preview):
            d = day + timedelta(days=offset)
            entry = pick(entries, "all", d, check=False)[0]
            print("{}  {:<58} {}".format(d.isoformat(),
                                         title_line(entry), entry["y"]))
        return 0

    themes = [slug for slug, _ in THEMES]
    eras = [slug for slug, _, _, _ in ERAS]

    # Every cell deep enough to offer. Which ones exist is data, not a
    # rule, so the markup reads the list rather than hardcoding it.
    cells = []
    for theme in themes:
        if theme == "all":
            continue
        for era in eras:
            size = len(maps_for(entries, cell_key(theme, era)))
            if size >= CELL_MIN:
                cells.append({"key": cell_key(theme, era), "theme": theme,
                              "era": era, "size": size})

    topics = themes + eras + [c["key"] for c in cells]

    # What the last run put out. A day it already published is a day
    # somebody is already looking at: offsets run to +14, so a viewer can
    # be on tomorrow's map eighteen hours before the next run replaces
    # the file, and a viewer at -12 is still on yesterday's when it
    # lands. Choosing those days again would move the map under them --
    # once at their own midnight, which is the point of the three-day
    # feed, and again when the new file arrives, which is not.
    #
    # And it would, because the schedule turns on the pool: divmod by its
    # size and a hash ordering over its membership, so anything that
    # moves the pool moves every topic's calendar with it. The monthly
    # harvest does that wholesale, and the image probe does it piecemeal,
    # since only the middle day is probed and a stand-in there disagrees
    # with the unprobed copy published yesterday.
    #
    # So a published pick stands. The one thing that unseats it is its
    # image having gone, which is worse than the change.
    by_id = {e["id"]: e for e in entries}
    published = {} if args.recompute else load_published()
    item_at = PICK_FIELDS.index("item_id")
    title_at = PICK_FIELDS.index("title_short")
    year_at = PICK_FIELDS.index("year")

    # Every topic, for every day a device might be on. A map that is
    # tomorrow's here is today's for somebody fourteen hours ahead.
    days, written, chosen_images, sizes = {}, [], [], {}
    picks = {}
    carried = unresolved = 0
    for shift in DAY_SPAN:
        that_day = day + timedelta(days=shift)
        standing_day = published.get(str(day_index(that_day))) or {}
        day_picks = {}
        for topic in topics:
            subset = maps_for(entries, topic)
            if not subset:
                if shift == 0:
                    sys.stderr.write(
                        "  {} selects no maps, skipping\n".format(topic))
                continue
            # Only probe images for the middle day. The other two are
            # the same maps a day either side of their own turn, and get
            # probed when it comes.
            probe = not args.no_check and shift == 0
            sizes[topic] = len(subset)

            standing = standing_day.get(topic)
            held = (by_id.get(str(standing[item_at]))
                    if isinstance(standing, list) and len(standing) == len(PICK_FIELDS)
                    else None)
            # The broad feed's existing bird's-eye picks also need to move.
            # Leave the dedicated selection and its published picks alone.
            if topic == "all" and held is not None and is_birds_eye(held):
                standing = None
            if still_stands(standing, probe):
                if held is not None and (fix_in_force(held) or correction_is_stale(held)):
                    standing = standing.copy()
                    standing[title_at] = title_line(held)
                day_picks[topic] = standing
                carried += 1
                # Warm it whichever day it is on. Every row the file
                # carries is a row some device is about to ask for, and a
                # carried row is not re-derived from the pool, so this is
                # the only place its image is known.
                chosen_images.append(standing[0])
                if shift != 0:
                    continue
                # map.json and the log want the map, not just the row the
                # device reads, so resolve it back through the item id
                # the row carries.
                if held is not None:
                    picks[topic] = build_payload(held, topic, that_day,
                                                 pool, "carried")
                    picks[topic]["topic_size"] = len(subset)
                    # Not re-probed, so there is no reading to report.
                    # Absent says that; 0 would claim a blank sheet.
                    picks[topic].pop("ink_bytes", None)
                    if CELL_SEP not in topic:
                        print("{:<18} {} ({}) [carried]".format(
                            topic, standing[title_at][:52], standing[year_at]))
                    continue
                # The map left the pool since it was published. The row
                # still stands for the device -- that is the promise --
                # but map.json and the options list need a map that is
                # still here, so those fall through to a fresh pick.
                unresolved += 1
                sys.stderr.write(
                    "  {} holds {}, no longer in the pool; the feed keeps "
                    "it, map.json does not\n".format(topic, standing[item_at]))

            entry, checked, size = pick(subset, topic, that_day, check=probe)
            payload = build_payload(entry, topic, that_day, pool, checked, size)
            payload["topic_size"] = len(subset)
            if topic not in day_picks:
                day_picks[topic] = payload
            chosen_images.append(payload["image"])
            if shift == 0:
                picks[topic] = payload
                if CELL_SEP not in topic:
                    print("{:<18} {} ({}) [{}]".format(
                        topic, payload["title_short"][:52],
                        payload["year"], checked))
        days[str(day_index(that_day))] = day_picks

    if not args.dry_run:
        # Warm every derivative before publishing the file that points
        # at it, so no device is ever the one that triggers the render.
        if not args.no_check:
            warm(chosen_images)
        # map.json: one map, for a plugin that wants no settings at all.
        if write_json(DEFAULT_PATH, picks["all"]):
            written.append(os.path.relpath(DEFAULT_PATH, os.getcwd()))
        # today.json: every topic's map, so a plugin can offer any
        # combination of interests without a file per combination.
        combined = {
            "date": day.isoformat(),
            "day_index": day_index(day),
            "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pool_size": pool["count"],
            # Named *_options, not themes/eras: a plugin's own settings
            # land in the same template context as the feed, and a
            # setting keyed "themes" would collide with a feed key of
            # the same name -- silently, with the feed winning.
            "default_day": str(day_index(day)),
            "pick_fields": list(PICK_FIELDS),
            "theme_options": [{"key": t, "label": TOPIC_LABELS[t],
                               "size": sizes[t]}
                              for t in themes if t in picks],
            "era_options": [{"key": t, "label": TOPIC_LABELS[t],
                             "size": sizes[t]}
                            for t in eras if t in picks],
            # The theme-and-era combinations that exist, and a flat list
            # of their keys so markup can test one with `contains`.
            "cells": [c for c in cells if c["key"] in picks],
            "cell_keys": [c["key"] for c in cells if c["key"] in picks],
            # A TRMNL select stores a value derived from the option a
            # person picked, not the option itself: "The 1700s" arrives
            # as "the_1700s" and "1800 - 1849" as "1800_-_1849". Ship
            # every spelling a setting might arrive as, so markup can
            # look one up without transforming anything.
            "keys_by_label": label_aliases(themes + eras, picks),
            # Constant on every map, so said once rather than 48 times.
            "heading": "MAP OF THE DAY",
            "source": CREDIT,
            "rights": RIGHTS,
            "item_url_prefix": "https://www.loc.gov/item/",
            # A fresh pick is a payload and gets slimmed to a row; a
            # carried one was read back as a row already.
            "days": {d: {k: (v if isinstance(v, list) else slim(v))
                         for k, v in p.items()}
                     for d, p in days.items()},
        }
        print("{} days x {} picks: {} themes, {} eras, {} cells, "
              "{} carried forward".format(
                  len(days), len(picks), len(themes), len(eras), len(cells),
                  carried))
        if corrections():
            print("{} captions written by hand".format(len(corrections())))
        size = len(json.dumps(combined, separators=(",", ":"),
                              sort_keys=True).encode("utf-8"))
        print("today.json {:.1f}KB ({} picks)".format(size / 1024.0,
                                                      len(picks)))
        if size > MAX_FEED_BYTES:
            sys.stderr.write(
                "today.json is {}B, over the {}B TRMNL accepts; refusing "
                "to publish it. Trim PICK_FIELDS or raise CELL_MIN.\n"
                .format(size, MAX_FEED_BYTES))
            return 1
        # Every row the file carries must be a row that was warmed. This
        # is the invariant the cold-render fix rests on, and carrying
        # days forward broke it once already: carried rows were skipped
        # on two of the three days, so 55 of 165 images were warmed and
        # the rest were left for a device to trigger the render.
        shipped = {pick[0] for day_row in combined["days"].values()
                   for pick in day_row.values() if pick and pick[0]}
        cold = shipped - set(chosen_images)
        if cold and not args.no_check:
            sys.stderr.write(
                "{} of the {} images this feed points at were never warmed, "
                "so a device would trigger the render and show a blank "
                "panel; refusing to publish it.\n"
                .format(len(cold), len(shipped)))
            return 1

        if write_json(TOPICS_PATH, combined):
            written.append(os.path.relpath(TOPICS_PATH, os.getcwd()))

    print("wrote " + ", ".join(written) if written
          else "same maps as the last run, nothing rewritten")
    return 0


if __name__ == "__main__":
    sys.exit(main())
