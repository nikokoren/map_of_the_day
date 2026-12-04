# Map of the Day

One historical map a day, from the Library of Congress, on a TRMNL screen.
No API key, no server, nothing for the person installing it to maintain.

```
MAP OF THE DAY
Railroad map of New Hampshire
1894 - New Hampshire. Railroad Commissioners
[the map, filling the screen]
```

```
trmnl/settings.yml      the plugin's polling URL and settings, ready to paste
trmnl/selection.liquid  the markup that turns those settings into one map
harvest.py              builds the candidate pool from the Library of Congress
daily.py                picks the day's map and writes what TRMNL polls
pool.json               the vetted candidates (rewritten monthly)
map.json                today's map across everything -- the simplest polling URL
today.json              today's map for every topic -- the feed with settings
sources.md              what was checked about the other image-of-the-day sources
.github/workflows/      the two jobs that run the above on a schedule
```

## How it works

Three moving parts, and only one of them touches the internet on a normal day:

| When | What runs | What it writes |
|---|---|---|
| Monthly | `harvest.py` (Refresh Map Pool workflow) | `pool.json` -- a few thousand vetted maps |
| Daily, 00:05 UTC | `daily.py` (Map of the Day workflow) | `map.json` and `today.json` |
| Every device refresh | TRMNL polls the raw file | the screen |

The daily pick is a pure function of the pool and the date, so it needs no
network access to decide anything: `sha256(salt + category + cycle + item id)`
gives each category a stable shuffle, and the day number indexes into it. Two
consequences that matter:

- **The map cannot change during the day.** Re-running the job, a device
  polling twice, a second device in another room -- all get the same map,
  because they all read the same committed file.
- **A bad day at loc.gov cannot blank the screen.** The pool is already in
  the repo. If the harvest fails, the daily job carries on with last month's
  pool. If the daily job fails, yesterday's `map.json` is still there and
  TRMNL keeps rendering it.

This is also the answer to the Cloudflare problem: TRMNL never talks to
loc.gov. GitHub Actions does the talking, once a month, from a runner that
loc.gov serves normally. TRMNL only ever fetches a static JSON file from
`raw.githubusercontent.com` and an image from `tile.loc.gov`.

## TRMNL setup

1. **New Private Plugin**, strategy **Polling**.
2. **Polling URL**:
   ```
   https://raw.githubusercontent.com/nikokoren/map_of_the_day/main/map.json
   ```
   No headers, no auth, no body.
3. Or, to offer topic settings, poll `today.json` instead -- same fields,
   one map per topic. See Settings below.
4. Write the markup against the fields below.
5. Save. The screen updates itself from then on.

The payload's keys arrive at the top of the template context, the same way
`launch.json` does for the mission control plugin -- `{{ title }}`,
`{{ image }}`, and so on.

## Settings

Settings split in two, and the split decides where each one lives.

**What the screen shows** is a markup decision. Every payload carries every
field, so showing or hiding the description is a Liquid conditional against a
TRMNL custom field -- no extra files, no job to re-run, effective the moment
you save:

```liquid
{% if show_description and description_short != "" %}
  <span class="description">{{ description_short }}</span>
{% endif %}
```

The fields that are **not** always present are the ones a conditional has to
guard: `creator` (95%), `description` and `description_short` (94%), `scale`
(~15%), `subjects` (99%). Everything else is on every map in the pool.

**Which map you get** is the harder one, because the feed is a static file
and the choice has to be made before the file is written. One file per
choice works for a single choice -- but someone who likes railways *and*
nautical charts wants a combination, and there are 2^n of those.

So `today.json` carries **one map per selectable thing** and the markup picks.
One URL, any combination, no server.

**TRMNL refuses a polling response over 100KB**, so the combined feed carries
only what markup cannot derive: no image URLs except `image_base` (every size
is a suffix on it), `description_short` but not the full description,
`subjects_line` but not the array, and the credit lines once at the top level
rather than on all 48 picks. That is 52KB instead of 109KB. `daily.py`
refuses to publish a feed over 95KB rather than let one through and take the
plugin into a degraded state -- if you add topics and hit that, the message
tells you which knobs to turn.

`map.json`, the single-map feed, keeps every convenience field, since one map
is under 2KB either way.

It holds three kinds of pick:

- **themes** -- `railroads`, `nautical`, `city-plans`... (listed in
  `theme_options`, named that way so a setting keyed `themes` cannot
  collide with it)
- **eras** -- `era-pre-1700`, `era-1850-1869`... (listed in `era_options`)
- **cells** -- a theme *and* an era together, keyed `railroads__era-1850-1869`

Cells are what make a real multi-select work. Someone choosing three themes
and three eras is choosing among nine cells, and the markup rotates over
whichever of them exist:

```liquid
{% comment %} both dimensions chosen: rotate over the cells that exist {% endcomment %}
{% assign keys = "" %}
{% for t in chosen_themes %}
  {% for e in chosen_eras %}
    {% capture k %}{{ t }}__{{ e }}{% endcapture %}
    {% if cell_keys contains k %}{% assign keys = keys | append: k | append: "," %}{% endif %}
  {% endfor %}
{% endfor %}
{% assign keys = keys | split: "," %}
{% assign i = day_index | modulo: keys.size %}
{% assign pick = picks[keys[i]] %}

<h1>{{ pick.title_short }}</h1>
<span>{{ pick.category_label }}</span>   {% comment %} "Railroads, 1850 - 1869" {% endcomment %}
<img src="{{ pick.image }}">
```

Themes only, or eras only, work the same way against `picks[theme]` or
`picks[era]`. `day_index` is the number the whole schedule turns on, so a
rotation is stable for the whole day and moves on by itself at midnight UTC.

**Not every combination exists, and that is the point.** There are no 1700s
railroad maps, because there were no railroads; there are no 1850s
Revolutionary War maps. A cell is offered only when it holds at least
`CELL_MIN` (25) maps, which leaves 32 of the 50 theme-era pairs. `cell_keys`
is the list of the ones that do exist, so markup tests membership rather than
guessing -- and a selection that lands entirely on missing cells should fall
back to the theme picks, which honour the theme and ignore the era.

### Setting it up on the TRMNL side

Two custom fields, both `select` with `multiple: true`, which is TRMNL's
own multi-select -- the person installing it holds cmd or ctrl and picks
several. `trmnl/settings.yml` has them written out; paste them into the
plugin's form builder or import the file.

**No custom field goes into the polling URL.** The URL stays the static
`today.json` for everybody, and the choosing happens in markup. That is the
whole reason the combined feed exists: interpolating settings into the URL
would need a file per combination.

Three things about how TRMNL hands settings to markup, all of which were
established from a real instance rather than the docs:

- Settings live at `trmnl.plugin_settings.custom_fields_values`, keyed by
  keyname -- not as top-level template variables.
- A select stores a value *derived* from the option, not the option: `The
  1700s` arrives as `the_1700s`, `1800 - 1849` as `1800_-_1849`. The feed's
  `keys_by_label` carries every spelling a value might arrive as, so markup
  looks one up without transforming anything.
- A `boolean` field arrives as the **string** `"true"` or `"false"`, so it
  must be compared, not tested. `{% if show_description %}` is true even when
  the reader turned it off.

`trmnl.device` also carries `width`, `height` and `orientation`, which is
what lets the markup ask the Library for an image sized to the screen it is
actually rendering for rather than a fixed guess.

`trmnl/selection.liquid` does the whole resolution -- labels to keys, both
dimensions to cells, and the fallbacks -- and leaves you a single `pick` to
lay out however you like. It deliberately contains no styling.

It has been run, not just written: every settings combination below renders
the map named beside it.

| Settings | What renders |
|---|---|
| nothing selected | today's map from the whole pool |
| themes only | that theme's map for today |
| eras only | that era's map for today |
| themes and eras | a map in both, rotating over the combinations that exist |
| a combination that never existed | falls back to the chosen themes |
| a label the feed does not know | falls back to the whole pool |

The fallback chain is worth knowing: a combination that does not exist falls
back to the chosen themes, and an empty selection falls back to the whole
pool. Someone who picks *Railroads* and *The 1700s* has asked for something
that never existed, and still gets a railroad map rather than a blank screen.

### The topics

Themes are matched against each map's title, subject headings and collection
-- deliberately not its description, which is catalogue prose and would tag
half the pool as nautical on the strength of a mention of a harbour. A map
carries as many themes as it matches, 1.45 on average, and every map matches
at least one. Eras are read off the year, so they cannot be wrong.

| Key | Shown as | Maps | Repeats after |
|---|---|---|---|
| `all` | All Maps | 4451 | 12 years |
| `birds-eye-views` | Bird's-Eye Views | ~1220 | 3.4 years |
| `railroads` | Railroads | ~690 | 1.9 years |
| `roads-and-travel` | Roads & Travel | ~610 | 1.7 years |
| `revolution` | Revolutionary War | ~475 | 1.3 years |
| `battles-and-forts` | Battles & Forts | ~340 | 11 months |
| `nautical` | Nautical Charts | ~255 | 8 months |
| `exploration` | Exploration | ~270 | 9 months |
| `world-and-hemispheres` | World & Hemispheres | ~710 | 1.9 years |
| `era-pre-1700` | Before 1700 | ~530 | 1.5 years |
| `era-1700s` | The 1700s | ~1,020 | 1.9 years |
| `era-1800-1849` | 1800 - 1849 | ~360 | 1 year |
| `era-1850-1869` | 1850 - 1869 | ~1200 | 3.3 years |
| `era-1870-1899` | 1870 - 1899 | ~1650 | 4.5 years |
| `era-1900-1929` | 1900 - 1929 | ~485 | 1.3 years |

Exact sizes ride along in the feed -- `theme_options[].size`,
`era_options[].size`, `cells[].size`, and each pick's own `topic_size` -- so a settings panel can
show them, and grey out a combination that holds too little, without
hardcoding a single number.

The theme-by-era matrix, for reference (the blanks are cells under 25 maps):

| | 1700s | 1800-49 | 1850-69 | 1870-99 | 1900-29 |
|---|---|---|---|---|---|
| Bird's-Eye Views | - | - | 142 | 903 | 173 |
| Railroads | - | 77 | 304 | 279 | 33 |
| Roads & Travel | - | 73 | 264 | 261 | - |
| Revolutionary War | 466 | - | - | - | - |
| Battles & Forts | 57 | - | 180 | 68 | - |
| Nautical Charts | 124 | 27 | 70 | - | - |
| Exploration | 58 | 62 | 47 | - | - |

### Three themes, removed

Land & Property first, then City Plans and the Civil War. Plat books,
estate surveys, town plans and battle maps: the first are 98% American
and a mesh of thin lines on a panel, and the other two were judged not
interesting enough to keep coming round for years.

They are listed in `RETIRED_THEMES`, which is a list rather than three
rules because the fourth should be a one-line change.

**A map is only retired if every theme it carries is.** 713 of the
1,454 city plans also carry a live theme and 223 of those are bird's-eye
views; a bird's-eye view of a city is a bird's-eye view whatever else
the Library tagged it, and it goes on being served as one. What is held
back is the 1,493 maps that, after the removals, belong to no live
category at all -- so the only places left to show them were "All Maps"
and the eras, which is showing them to everyone precisely because
nobody asked.

Held back rather than cut from the pool, for the usual reason: the
schedule is `divmod` by the pool's length over a hash of its
membership, so dropping 1,493 maps reshuffles all fifteen remaining
topics and voids the review already done. The pool is still 5,484.

What it costs: "All Maps" serves 2,135 rather than 2,490, a repeat
every 5.8 years instead of 6.8, and the American share falls from 44%
to 41%.

### Depth is measured on what a topic serves

Removing the themes made an old blind spot matter. The depth check
counted `maps_for`, which is everything a topic selects including every
map held back from it -- so it read 437 for 1800-1849 while 148 could
be shown, and it would have passed just as happily if every map in a
topic were held back.

It counts what a topic serves now, and the honest picture is thinner
than the old comment claimed. Nautical Charts and Exploration have both
shipped under a year since launch, so the year that comment asked for
was never a bar anything was held to. Two marks instead: under four
months a topic has collapsed and the run fails; under six it is
reported every run without going red.

One topic is under six months today: **1800 - 1849, at five** (148
maps, down from 176 before the removals). It is the next thing a new
source would fix, and the reason the maps pool needs one.

### Land & Property, removed

Plat books, county atlas pages and estate surveys -- 399 maps once the
title rule is counted. They had an option of their own, then they did
not, because a topic in the settings is also a topic in the review
queue: 399 maps nobody had chosen to see were still being put in front
of somebody to look at every week.

They are held back from every selection rather than cut from the pool.
Cutting them is the one version of this that would cost something --
the schedule is `divmod` by the pool's length over a hash of its
membership, so removing 399 maps reshuffles all seventeen topics and
voids the review already done against them. Held back, they keep their
slots and a stand-in is served in their place.

An install that still has "Land & Property" selected finds nothing by
that name in the feed, so its theme axis goes unconstrained and it
reads as All Maps. That is the benign end of the orphaned-setting
problem and it was the reason to think twice before deleting the
option; the recipe's own Liquid test covers it as "unknown value".

One topic is still **left out** for repeating too fast to be worth offering:
national parks, at 99 maps and a quarterly loop. World maps and hemispheres
was left out for the same reason at 36 maps, and earned its place when the
World Digital Library arrived and took it to 712. `--selftest` fails if any
offered topic drops under 200 maps, which is the line for "not twice in a
year".

Adding a topic is one line in `TOPIC_PATTERNS` in `harvest.py` plus one in
`THEMES` in `daily.py`, then a pool refresh. An era needs only the `ERAS`
line, since nothing has to be re-tagged.

## Fields

| Field | Example | Notes |
|---|---|---|
| `heading` | `MAP OF THE DAY` | fixed label, so the layout has no hardcoded copy |
| `title` | `Railroad map of New Hampshire accompanying report...` | full LOC title |
| `title_short` | `Railroad map of New Hampshire` | trimmed at the subtitle, for a headline |
| `year` | `1894` | four digits, always present |
| `creator` | `New Hampshire. Railroad Commissioners` | may be empty |

| `place` | `New Hampshire` | may be empty |
| `collection` | `Railroad Maps, 1828-1900` | the LOC collection it came from |
| `description` | `Township and county map showing relief by hachures...` | trimmed to ~220 chars, **6% are empty** |
| `description_short` | `Shows ward numbers and boundaries.` | one sentence, <=120 chars, for a fixed-height caption |
| `medium` | `col. map 52 x 40 cm.` | the physical object |
| `published` | `New York, 1866` | imprint: where and when it was *published*, often not where it depicts |
| `scale` | `1:1,875,000` | **only ~15% of maps** carry one in their notes |
| `subjects` | `["Railroads", "Civil War, 1861-1865"]` | up to 4, specific terms only |
| `subjects_line` | `Railroads, Civil War, 1861-1865` | the same, pre-joined |
| `byline` | `by Seward Porter in Bath, Me., 1837` | who made it, where it came out, and when |
| `subtitle` | `New Hampshire - Railroad Maps, 1828-1900` | place and collection, pre-joined |
| `imprint` | `New York, 1866 - 1:1,875,000` | publication and scale, pre-joined, either part may be missing |
| `image` | `.../full/!1872,1404/0/gray.jpg` | greyscale, sized for the largest panel |
| `image_og` | `.../full/!800,480/0/gray.jpg` | fitted to the OG's 800x480 |
| `image_x` | `.../full/!1872,1404/0/gray.jpg` | fitted to the larger panel's real pixels |
| `image_color` | `.../full/!1872,1404/0/default.jpg` | same size, original colour |
| `image_base` | `https://tile.loc.gov/image-services/iiif/service:gmd:...` | build any other size from it -- see below |
| `thumb` | `.../full/!320,320/0/gray.jpg` | for a mashup layout |
| `image_width`, `image_height` | `4784`, `6488` | the scan's native size |
| `aspect`, `orientation` | `0.737`, `portrait` | pick a layout without measuring |
| `source`, `credit`, `rights` | `Library of Congress, Geography and Map Division` | attribution line |
| `item_url` | `https://www.loc.gov/item/98688514/` | the record, for a QR code or footer |
| `date`, `category`, `category_label` | `2026-09-08`, `railroads`, `Railroads` | which topic this pick answers |
| `day_index`, `topic_size` | `20704`, `693` | the rotation number, and how many maps the topic holds |
| `pool_size`, `pool_generated`, `generated` | | diagnostics |
| `image_checked`, `ink_bytes` | `ok`, `37276` | what the daily check found, and the ink measurement below |

### Sizes, and why there is no single right one

Images come from the Library's IIIF service, where both the size and the
colour space are just part of the URL. `!w,h` means "fit inside this box
without distorting"; `default.jpg` is the colour scan and `gray.jpg` the
Library's greyscale conversion of it.

**The markup asks for colour**, which is not the obvious choice for e-ink and
is worth the explanation. The OG panel comes in monochrome and in a
black/white/red/yellow variant, and nothing in `trmnl.device` says which one
is rendering -- there is no bit-depth field. Serving colour resolves it
without needing to know: a colour panel shows the colour, and a monochrome
one converts the file itself, landing within **1/255** of the Library's own
greyscale version measured across a whole map. It costs about 5% more bytes,
paid by the renderer rather than the device.

TRMNL's panels are not one size. The framework gives the OG an 800x480
viewport and the larger, 4-bit panel a 1040x780 one -- but that second
number is the CSS box, and the panel behind it is **1872x1404** physical
pixels at 227 ppi. An image sized to the box renders soft on it.

So the payload does not commit to a panel:

- `image` is the largest of the known sizes, which is the safe default. It
  is fetched by whatever renders your markup, not by the battery-powered
  screen, so the extra pixels cost the device nothing and let the renderer
  downsample -- which looks better than upscaling ever does.
- `image_og` and `image_x` are the two panels, if you would rather be exact.
- `image_base` is the escape hatch. Any size at all is
  `{{ image_base }}/full/!<w>,<h>/0/gray.jpg` -- `!1040,780` for the CSS box,
  `!1404,1872` for a portrait layout, `!2400,2400` for a zoomed detail. Ask
  for more than the scan holds and the Library upscales rather than refusing,
  so a template can be written without checking each map's resolution.

The pool keeps only scans of at least 1400px on the short side, so the larger
panel is fed real pixels rather than an enlargement. `image_width` and
`image_height` are the scan's true size if you want to decide in markup.

### The byline

The caption used to read:

    Published by Porter, Seward, 1784-1838 in Bath, Me.? : Seward Porter, 1837

which is three faults in one line. `creator` is a catalogue heading --
surname first, life dates attached; **73%** of the pool is inverted and
**33%** carries dates. `published` is a MARC 260 imprint, `Place :
Publisher, Date`, so the "in" was followed by a publisher and a colon
rather than a place. And in **932** cases that publisher *is* the
creator, printed twice in one breath.

It now reads:

    by Seward Porter in Bath, Me., 1837

The redundancy goes away on its own: reduce the imprint to a place and
the publisher who was also the creator is no longer there twice.

For a postcard the place of printing is a trap -- German lithographers
printed views of everywhere -- but a map is different. Paris in 1790
against London in 1776 *is* the provenance, and what the map depicts is
in the title already.

The imprint parser is deliberately conservative. It trusts a colon
(`Paris : Dezauche, 1790` becomes Paris) and a place-then-year comma
(`Chicago, 1891` becomes Chicago), and allows one short qualifier so
`Morrisville, Pa.` survives -- but it refuses free text rather than
guessing, because `New York, Hughes & Bailey, c1916` would otherwise
turn the firm into the place. **62%** of the pool yields a place that
way; the rest gets name and year, which still beats what was there.

`S.l.`, `n.p.` and "place of publication not identified" yield nothing
at all. Printing the cataloguer's abbreviation for *no place* onto
somebody's wall is worse than saying nothing.

Names: bodies and firms are never turned around -- `United States. Corps
of Topographical Engineers` and `G.W. & C.B. Colton & Co` are the names
of the things, not somebody's surname. Ranks come off (`Baker, J. H.,
surveyor general` becomes `J. H. Baker`) and generational suffixes stay
(`Fielding Lucas, Jr.`). Of 4,971 maps, **one** still carries catalogue
shorthand, and `daily.py --selftest` holds nine of these as a truth
table plus a sweep asserting nothing else leaks.


## Seeing what it will show

For marketplace screenshots, use the frozen [showcase.json](showcase.json)
feed. Its default is Nicolas Desliens's **Portolan world map**, made in 1566
([LOC item 2021668638](https://www.loc.gov/item/2021668638/), WDL 15490).
The caption is `Portolan world map`, with `by Nicolas Desliens, 1566` beneath
it. The supplied full-size scan is served at the recipe's normal
`!1872,1404` colour resolution, preserving the whole map without cropping.

```bash
python3 showcase.py --date 2026-12-04
```

For a screenshot, temporarily use
`https://raw.githubusercontent.com/nikokoren/map_of_the_day/main/showcase.json`
as the polling URL, then restore `today.json`. You can also paste the contents
of `showcase.json` into preview data. Every day and settings combination falls
back to the same map, including when the frozen fixture's dates are past.
This changes the showcase only; the daily rotation and votes stay intact.
The fixture uses the current seven-field `pick_fields` contract, replacing
the older nine-field Algiers example.

Whether the pool is *interesting* is not something a filter can decide, so
there is a tool for putting the question in front of a person:

```bash
python3 preview.py --days 24 --topic nautical
```

It renders the upcoming picks as a contact sheet at the panel's grey depth
and writes `preview.png`. Needs Pillow (`pip install pillow`).

Or run it without installing anything: **Actions -> Preview Upcoming Maps ->
Run workflow**, pick a topic and a number of days, and download the sheet
from the run's artifacts.

Grey depth is the setting that matters most. At 1-bit everything mid-toned
dithers into noise and half the collection looks broken; at the 2-bit and
4-bit depths the panels actually have, the same maps read cleanly. The
default is 4 levels, the conservative case.

## Running it by hand

```bash
python3 daily.py                    # write today's files
python3 daily.py --dry-run          # print the picks only
python3 daily.py --preview 14       # the next fortnight
python3 daily.py --date 2026-12-25  # any particular day
python3 daily.py --selftest         # check the schedule holds
python3 harvest.py --pages 2 --dry-run   # smoke-test the harvest
python3 harvest.py                  # full harvest, ~10 minutes
```

`--selftest` checks the properties the schedule is supposed to have against
the real pool: same day gives the same map, one pass through the pool repeats
nothing, the next pass comes out in a different order, every category is deep
enough to offer as a setting, and every map in the pool produces a payload
with no empty fields.

`--preview` skips the image check, so it shows the day's first candidate
rather than what the blank-paper check will settle on. It is the useful one
before publishing: it shows the next weeks of
maps without touching a file, which is the quickest way to judge whether the
filters are letting anything ugly through.

## What is in the pool, and what is not

`maps_harvest.py` walks eight LOC collections and drops anything that would
look bad or be legally awkward:

- `access_restricted` items, and anything not digitised as an image
- anything published after **1929** -- the pool is thousands of maps deep, so
  there is no reason to make a rights judgement on any single one
- scans under 1400px on the short side or 2.5 megapixels: the larger panel is
  1404px on its short side, so anything under that is being enlarged before
  it is even dithered
- aspect ratios outside 0.55-3.6, which arrive as a stripe on a landscape
  panel; scoring prefers the 1.33-1.67 band the panels themselves span
- titles that mean "one sheet of a set", "index", "photocopy", or Sanborn
  fire-insurance sheets, which are a fragment on screen with no context

What survives is scored (size, how close the shape is to the panel, whether
it has a description and a named maker, minus a penalty for hand-drawn
sketches on tracing linen) and the best 1200 per category are kept. The score
only decides what to keep when a category overflows; it does not bias which
map comes up on which day.

Today's pool is **4,451 maps**: cities 1168, military 1200, panoramas 1200,
railways 594, exploration 199, nature 90. Nature is the shallow one -- 90
maps is a three-month cycle before it repeats -- so it is the first category
to widen if the setting ships.

### Sectioned maps

A record whose resource holds several files is a sectioned map, a sketchbook
or a bound volume, and the image the API hands back is whichever file came
first -- which for a sectioned map is the engraved title sheet rather than
any of the map. There is no way to tell from the metadata which of twelve
sections is worth showing, so the whole record goes. It is expensive: it
takes most of the Atlantic Neptune and two thirds of the military sketchbook
material with it.

### How it renders, measured

Metadata cannot tell a legible map from a grey rectangle, and the byte-size
check below only catches the blank ones -- a dark, muddy scan makes a *large*
file and sails through. So the harvest measures: it fetches each map at
400x240 and looks at how the tones fall.

- **mush** -- the share of pixels that are neither ink nor paper. Mid greys
  are what dithering turns into noise, and a scan that is nearly all mid grey
  arrives as a uniform stipple with nothing in it.
- **detail** -- mean edge magnitude, which separates a blank sheet from a map.

Calibrated by rendering a spread of maps at 1-bit and looking at them: under
45 mush reads as line work, 45-60 goes murky, past 70 there is nothing on the
screen at all. The floor is deliberately loose (70 mush, 22 detail) -- it
throws out what is unreadable rather than what is imperfect, because a
tighter one would empty the smaller topics. The measurement also *ranks* each
category, so the maps that survive the cap are the ones that render best.

Measuring costs one request per map, so a run measures at most 1200 new ones
and remembers the answers in `quality.json`. The pool is covered after a few
runs and re-measured never.

### The blank-paper check

Metadata cannot tell you whether a map is a dense engraved city view or four
streets sketched on a big sheet of paper, and the sparse ones look terrible
on a screen. The daily job settles it by measuring: it HEADs the map at a
fixed 800x480 box and reads the JPEG's size. Anything under
`MIN_INK_DENSITY` (90 bytes per thousand pixels) is passed over for a
stand-in from half a cycle away, and the reading is reported as `ink_bytes`.

Per thousand pixels rather than in total, because 800x480 is a *box* and
IIIF fits the sheet inside it: a tall map comes back about 0.17 megapixels,
a wide one 0.38. A flat byte threshold therefore demanded twice the ink
density of a tall map as of a wide one, and over 400 maps it rejected 36% of
the tall ones against 3% of the wide -- a filter on shape dressed up as a
filter on content, which is also what drove most of the stand-ins. Dividing
by the render's own pixel count rejects 2-3% at every shape, and what it
still rejects are the land records the measurement was aimed at: plats,
street profiles and deed surveys at around 70 bytes per thousand pixels,
where an engraved city view runs past 200.

The 800x480 there is a yardstick, not a display size. It has nothing to do
with which panel ends up showing the map.

### Tuning it

Everything above is a constant at the top of `harvest.py`:
`SOURCES`, `MAX_YEAR`, `MIN_SHORT_SIDE`, `MIN_ASPECT`/`MAX_ASPECT`,
`TITLE_REJECT`, `PER_CATEGORY_CAP`. Adding a collection is one line in
`SOURCES`.

A category is a quota bucket and nothing else: it caps one collection so
it cannot swamp the pool, and `daily.py` never reads it. What a reader
picks is the theme and era in `g`, worked out from the map's own title.
A bucket does not have to come from `SOURCES` -- the Rijksmuseum is not
an LoC collection and has `RIJKS_CATEGORY` to itself -- so the cap runs
over the buckets the maps actually carry.

Changing `SALT` in `daily.py` reshuffles the entire schedule.
Changing the pool changes future picks but not today's, because the pick is
recomputed from whatever the pool holds at the time.

## Failure behaviour

| What breaks | What happens |
|---|---|
| loc.gov is down or blocks the runner | harvest fails, pool stays as it is, screen unaffected |
| Harvest returns far fewer maps than the current pool | it refuses to write and exits non-zero, rather than shrinking the pool |
| The daily workflow fails or is skipped | yesterday's `map.json` stays committed and keeps rendering |
| A map's image 404s | the daily job HEAD-checks it and deterministically stands in a map from half a cycle away |
| A map turns out to be mostly blank paper | same stand-in, on the measured size of the fitted JPEG |
| Two stand-ins are needed on nearby days | they stay half a cycle out, so covering a dead image never shows the same map twice in the days around it |
| tile.loc.gov is slow or 500s | the pick is *not* changed -- only a definitive 404/403/410 or a measured size skips a map |
| The pool file is missing or empty | the job exits non-zero without writing, leaving the last good files |

## Rights

The Library of Congress states that the content of the Geography and Map
Division's digitised collections is **free to use and reuse** unless an item
carries a Rights Advisory, with the credit line *"Library of Congress,
Geography and Map Division."* The harvest drops `access_restricted` items and
everything published after 1929, so the pool stays inside that statement
without needing a per-item judgement. Catalogue metadata is factual
description, reproduced here in short form.

Every payload carries `source`, `credit`, `rights` and `item_url`. Putting
the credit line somewhere on the screen -- a footer is enough -- keeps the
recipe publishable as-is.

## If it gets popular

`raw.githubusercontent.com` is fine for a handful of devices. If the recipe
is published and thousands of devices
start polling it, move the same files to GitHub Pages (same repo, a workflow
publishing the JSON, no rate limit worth worrying about) and change the
polling URL. Nothing else about the design has to change. A CDN that caches
by branch name (jsDelivr's `@main`) is the one thing to avoid, since it can
hold a stale `map.json` past midnight.

## API manners

The harvest runs once a month, sleeps two seconds between requests, backs off
on 429 and 5xx, identifies itself with a real user agent naming this repo,
and asks for 100 records per request instead of one record per request. A full
run is roughly 120 requests and takes about ten minutes. The daily job makes
at most a handful of HEAD requests to the image service -- and none at all to
the search API -- with a total time budget of four minutes.

## Whose day is it?

The map changes at **the viewer's local midnight**, not at a fixed UTC
moment.

An earlier version chose the pick in Python against the UTC date and
baked it into the file, so the map changed at the same instant
worldwide: 02:05 in Berlin, which reads as a new day, but **17:05 the
previous afternoon** in Los Angeles and **midday** in Auckland, where it
swaps while somebody is looking at it.

TRMNL gives the markup both halves it needs:

```liquid
{% assign local_seconds = trmnl.system.timestamp_utc | plus: trmnl.user.utc_offset %}
{% assign local_day = local_seconds | divided_by: 86400 %}
```

`timestamp_utc` is unix seconds, `utc_offset` is that viewer's offset in
seconds, and the two together produce the same integer `daily.py` counts
in — for that device, in its own timezone.

So `today.json` carries **three days**: yesterday, today and tomorrow.
Three is measured, not guessed — offsets run from −12 to +14, so the 24
hours one file is live span about 50 hours of local time, which always
crosses two or three midnights, and it comes to three for *any* publish
hour. A device with no usable clock falls back to the day the file was
built for.

That is why a pick is a **list rather than an object**: at 55 cells
across three days, field names alone would have cost about 20KB of the
95KB budget. `selection.liquid` unpacks one into `map_image`,
`map_title`, `map_year`, `map_byline`,
`map_description`, `map_place`, `map_category` and `map_item_id`, so the
layout stays readable.

The daily job publishes all three days at once, so a device never waits
on the cron to reach its own midnight — tomorrow's map is already in the
file it fetched today.

And a day, once published, **does not move**. That is a second
requirement and not the same one: three days only help if a day still
means tomorrow what it meant when it went out. It did not, at first.
Every run chose all three afresh from the pool as it stood that morning,
and the schedule turns on the pool — `divmod` by its size, and a hash
ordering over its membership — so anything that moves the pool moves
every topic's calendar with it. Dropping six maps out of 4,971 moved 66
of 165 published picks. A viewer east of UTC would see the map turn over
at their own midnight, correctly, and then turn over again when the next
file landed.

So `daily.py` reads the live `today.json` before writing one, and copies
across any day that file already carries. The only thing that unseats a
published pick is its image having gone, which is worse than the change,
and that is checked on the middle day alone. `--recompute` chooses every
day afresh, for when something wrong has been published.

A map dropped from the pool between runs therefore keeps the day it
already holds and loses every day after it.



## Learning from image reviews

`review_preferences.py` reads the current stars, vetoes and matching caption
corrections each run. It measures a small, explicit set of subject motifs;
it does not learn exclusions for countries, archives, or people mentioned in
text flags. A text flag is not an image vote, and an unreviewed item is not a
negative example.

The curation page puts **Suggested highlights** first and shows the counts
behind each suggestion. A motif needs at least 12 stars, at least 80% positive
image votes, and four distinct reviewed source captions. Other candidates
are ranked by earlier votes for their themes and subjects, with rotation
order breaking ties. Suggestions do not add stars. Bird’s-eye views stay
out of these suggestions and All Maps. The dedicated selection keeps its
own rotation.

A motif with at least 10 image votes, at least 90% vetoes, and four distinct
captions is usually skipped in daily selection. An explicit star overrides
that inference; a veto still wins a star/veto conflict. Curation leaves
inferred exclusions available, labelled **Usually skipped**, so they can be
reconsidered. If every existing stand-in is unsuitable, the existing fallback
remains rather than emptying a cell or borrowing tomorrow's picture. This is
an evidence-based motif suggestion, not a visual assessment of an unseen scan.

Learning reads the saved votes again on each run and keeps the pool and
stored decisions intact. Run `python3 review_preferences.py` to inspect
the motif evidence.

Text flags request editorial cleanup as well as translation. See
[CAPTION_STYLE.md](CAPTION_STYLE.md) for the place/subject format, sentence case,
proper-name rules and 120-character limit. New or edited corrections receive
a style check before the rewrite workflow can merge its PR; old corrections
are not mass-reformatted. Mechanical checks establish formatting, not accuracy.


## Refreshing the review pages

The device feed, review manifests and generated HTML are separate outputs.
A GitHub Pages deployment publishes `docs/`; it does not regenerate the
review queue or reread caption corrections. To refresh everything from the
current repository decisions, run:

```bash
python3 rebuild_reviews.py
```

This rebuilds `review.json`, `curate.json`, `docs/index.html` and
`docs/curate.html` together. It uses cached image measurements and does not
contact archives; new images remain unmeasured until the normal daily job.
Vetoed items are not offered again, and valid caption corrections and flag
status are read afresh. `review_page.py` alone only renders existing manifests.

Applying review decisions now runs this refresh before committing. Changes
to corrections or other review inputs also trigger Refresh Review Pages.
The caption-rewrite job explicitly dispatches that refresh after merging,
because a merge with the workflow token does not trigger another push workflow.
The refresh, daily and decision workflows explicitly request a Pages build
with Pages write permission, so the generated site is actually published.
A refresh failure stops publication rather than reporting success with stale
HTML. If main changes while the refresh is building, it regenerates against
those new inputs before retrying the push.


### Caption corrections across pool refreshes

Corrections remain saved when a refreshed pool omits an item, including when
quality or subject filters exclude it. They apply again if the item returns
with the same source caption; a saved correction does not bypass those filters.
A changed catalogue caption disables the old rewrite and machine translation
until reviewed, so the feed uses the current catalogue text. The old correction
stays in `corrections.json`, and `pending_rewrites.py --task` lists it again
with the changed source. A reviewer must re-evaluate it before updating `was`.
The refresh run reports the pending queue in its summary. Applicable corrections
that fail to reach the feed still fail validation.

## Subscription caption writers

Rewrite Flagged Captions tries Codex with a ChatGPT subscription first, then
Claude Code with subscription OAuth if Codex is unavailable, fails or returns
invalid captions. This workflow does not use either provider's API keys.
Subscription usage limits still apply. The offline machine translator used by
pool refreshes remains separate and needs no account.

Both writers receive the same source snapshot and CAPTION_STYLE.md. They return
structured corrections, and a shared validator checks IDs, exact source text,
caption formatting and the feed before opening/updating the existing rewrite
PR. Only one validated writer is published. Valid partial batches report the
actual number accepted and remaining. Missing credentials leave the queue
pending; failed configured writers fail the run without publishing bad output.
The existing merge checks and review-page refresh continue to run.

### One-time authentication

On your own computer, install the pinned CLI and sign in with ChatGPT:

```sh
npm install --global @openai/codex@0.173.0
codex login
```

Choose the ChatGPT account with Codex access. If browser login is impractical,
`codex login --device-auth` is the headless alternative. Verify a real request:

```sh
codex exec --ephemeral --sandbox read-only --skip-git-repo-check 'Reply only: subscription-auth-ok'
```

Use the authenticated CLI's `~/.codex/auth.json` as the **CODEX_AUTH_JSON** Actions
secret in each repository, using GitHub CLI from your computer:

```sh
gh secret set CODEX_AUTH_JSON --repo nikokoren/map_of_the_day < "$HOME/.codex/auth.json"
gh secret set CODEX_AUTH_JSON --repo nikokoren/postcard_of_the_day < "$HOME/.codex/auth.json"
```

Do not commit, print or paste the file into a chat, issue or PR. This grants the
workflow access through that subscription. The runner rejects API-key auth
files, disables shell/apps/plugins/web-search tools, and removes its credential
file after use. Auth JSON is never uploaded as an artifact. Do not copy the
managed cloud environment's authentication; use your own successful CLI login.

For Claude fallback, retain the existing **CLAUDE_CODE_OAUTH_TOKEN** from an
eligible active Claude subscription. A free Claude chat account does not supply
Claude Code access. No ANTHROPIC_API_KEY is passed by this workflow.

GitHub-hosted runners are disposable: restoring a login from a secret is not a
persistent signed-in machine. Tokens can expire, be revoked or rotate during
refresh; the workflow cannot write refreshed tokens back to Actions secrets.
Sharing one login across repositories also means token refreshes can interfere.
On an authentication failure, sign in again and replace CODEX_AUTH_JSON. A
persistent self-hosted runner would be needed to retain refreshed credentials
between runs. This hosted setup must pass a live run before it is treated as
verified unattended subscription access.

After merging and configuring the secret, manually run **Rewrite Flagged
Captions** for the backlog. Future review flags use the existing automatic
trigger. Secret changes alone do not trigger a run. Either writer can be disabled
with `CAPTION_CODEX_ENABLED=false` or `CAPTION_CLAUDE_ENABLED=false` in Actions
variables. No fallback switches to API billing.

To verify authentication before processing captions, manually dispatch the
workflow with **test_login** checked. On a PR branch this tests that branch's
code and the repository secret, without merging or changing any captions.
It requires an exact structured response from the model; login status alone
is not treated as a successful test.


### Recovering a review import

Review handoffs accept a fenced `queue` block or the intact exported JSON
object. The owner check and queue/pool validation apply to both formats.
If a rebuild, validation or push fails, the original comment remains available.
After fixing the fault, run **Apply Review Decisions** manually with `comment_id`
(the number after `issuecomment-` in the comment's link). It fetches that exact
comment, verifies its author is the repository owner, then unions the decisions
into current main and reruns the publication checks. No new paste is required.
Only the owner can request this replay. A successful push is required before
reporting that the decisions were saved.

### Direct review handover

On either the dated queue or the curator page, **Hand over decisions** now
submits directly to the repository's standing review issue. GitHub runs the
existing validation, rebuild, save and caption-rewrite pipeline. **Export**
keeps the previous copy/paste path available as a backup.

Connect GitHub once in the browser:

1. Create a fine-grained personal access token in GitHub Settings. Select
   `nikokoren` as the resource owner and the two repositories
   `map_of_the_day` and `postcard_of_the_day`.
2. Grant repository permission **Issues: read and write**. The browser uses
   this to submit your review and read its result from the issue.
3. Click **Connect GitHub**, enter the token and connect. Only the repository
   owner's account is accepted. Select **Remember on this device** if wanted.

By default, the connection is kept in session storage for the current tab,
including navigation between the queue and curator pages. Remembering uses
local browser storage so it survives reopening the browser. Both sites share
this connection on the GitHub Pages origin. Use a trusted browser/profile;
page scripts on that origin can access its stored credentials. Disconnect
removes the stored connection without removing review decisions. Expired or
revoked tokens prompt reconnection.

Submission sends the pending changes relative to the published page, keeping
comments small. Distinct comments have separate workflow concurrency slots, so
a newer handoff cannot cancel an older queued one. The dated queue also sends its reviewed date; the curator
page does not advance it. The page records a submission marker before sending,
prevents duplicate clicks, and checks for an existing comment after an
unconfirmed response. **Retry submission** makes a deliberate retry after
another marker lookup. Since review imports union decisions, even an
exceptionally delayed duplicate comment cannot duplicate or erase votes.

The status initially says **Submitted**, then changes to **Saved** only when
a matching GitHub Actions receipt confirms persistence. Saved decisions with
a later publishing failure are distinguished from an unsaved review. Local
review choices are retained throughout; editing them updates the status so an
earlier save is not presented as confirmation of newer changes. The issue/run
link provides details and the existing comment replay remains available.

Credentials are entered by the owner at runtime, never generated into HTML or
put into an Actions secret for this feature. GitHub authentication cookies from
another tab are not used. No extra hosted backend is needed. Catalogue JSON
is escaped before embedding, and full-size links accept HTTP(S) URLs only.

Validation commands:

```sh
node test_review_handover.cjs
python3 -m unittest test_review_receipt test_review_recovery test_rebuild_reviews
```

With Playwright and Chromium available, run `node test_handover_browser.cjs .`
for the queue and curator browser flows. These tests mock GitHub's API and
never create real review comments or use real credentials.

### Editing captions during review

Every card on both review pages has **Edit caption**, including captions
already rewritten. The editor shows the archive text, separate date, published
caption, live preview and a 120-character counter. Save an edit locally, then
use **Hand over decisions** to publish it with your votes; Export includes it
too. **Discard local edit** restores the published caption. Edits survive
reloads and are shared between the two pages in this browser. Saving locally
is not publishing: the handover receipt confirms when GitHub has saved it.

Manual captions are stored in `corrections.json` and take precedence over
translation and pending automated rewrites. A changed archive source or newer
caption rejects a stale submission before any decisions are saved: refresh,
review the latest text and save the edit again. Replaying a saved edit is safe.
The dedicated Graz feed continues to use source-language captions.

Rewrite agents compare title dates with the separate displayed date and
production year/range. They remove redundant production dates, retain dates
that distinguish the subject/event/period, and preserve ambiguous dates.

### Stars can be removed and added again

Star toggles are explicit decisions, including **unstar**. Both review pages
retain and share these changes in this browser. Hand over decisions (or Export)
includes them even when there are no new stars or other votes.

Each saved star decision has a revision. Newer published decisions outrank
older browser snapshots and legacy review blocks, so a saved unstar stays off.
Replaying a review is safe. A conflicting stale submission is rejected before
anything is saved; reload to see the current state and click Star again if you
want to change it. Unstarring removes highlight status; it does not veto an image.
