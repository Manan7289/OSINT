# How the map comes to its colours

Every formula is in `backend/intel/scoring.py`, `backend/intel/claims.py` and `backend/intel/news.py`. They are plain functions with
tests. No language model and no trained classifier takes part, and no number in the interface is preset.

## Four things that are never mixed

| Property | Question | Shown as |
|---|---|---|
| Severity | How bad was the event? | Size of the marker |
| Confidence | How well is it evidenced? | Edge of the marker, texture of the circle |
| Source reliability | How good is this source usually? | Grade A to F next to each source |
| Freshness | How recent is it? | Fading, and the age in hours |

The category is the colour. The activity in a circle is the strength of its colour.

## Events and evidence

An event carries one or more pieces of evidence. Each names its publisher, link, date, grade, and its **original source**. Reports that go
back to one original source count once, however many outlets republished them.

**Confidence** combines the independent sources: `1 − ∏(1 − w)`, with `w` = 0.90, 0.65, 0.40, 0.20 and 0.15 for grades A, B, C, D and F.
Sources that contradict the event lower the result by their own combined weight. From 0.85 it is called high, from 0.60 medium, below that
low. The number ranks evidence. It is not the probability that the event happened.

**Severity** goes from 0 to 1. Each adapter documents its rule and stores it with the event (`severity_basis`), for example magnitude and
depth, the alert level of GDACS, or the size of the drop in connectivity.

**Precision** is taken over from the source and never improved. Only `EXACT`, `CITY` and the centre of an
`AREA` are drawn as a marker. An event that is only known to be somewhere in a country or state appears in the lists, in the inspector and as a
badge at the name of that area.

**Peaceful and violent** protest are separate values. A demonstration without a report of violence is never counted as violent. "Not
stated" stays "not stated".

**The same event from two providers** is joined if category, type, time and place agree within fixed limits.

### Machine-read reports

GDELT's software reads world news and gives every sentence an event type. It often errs: a car crash becomes "fighting", a tested missile an
attack. The number of outlets does not help, because they carry the same story. So a GDELT report counts as an event only if
(`backend/intel/leads.py`)

- the address of an article behind it **names such an event**. Most news addresses contain the headline. Word lists in English, with some
  Spanish, Portuguese, French, German and Italian, look for example for an air strike, or for a weapon or armed group together with an attack.
  Words for courts, crime, accidents, tests, anniversaries, sport or film rule it out, and
- that address does not name **only other countries**, by name, people, armed group or large town, or
- **another source** reports the same event, or you added evidence of your own.

Everything else is an **unconfirmed lead**. It stays stored but is on no map and in no area, trend, alert, briefing or export. The Events panel
and the inspector say how many were left out, list them, and give the reason for each. The rule is applied when events are read, so it also
holds for events stored earlier and for a replay. Alerts that such reports had sent are no longer listed.

Measured on all GDELT files of 72 hours up to 26 December 2026, 13:00 UTC:

| Category | Reports | Counted | No fitting headline | Other country |
|---|---|---|---|---|
| Armed conflict | 1,467 | 211 | 1,212 | 44 |
| Unrest | 218 | 44 | 170 | 4 |
| Politics | 216 | 21 | 194 | 1 |

We then read samples by hand. Of 70 random conflict reports that count, 53 describe recent armed violence in the right country and near the
named place, 7 describe it in the wrong place, and 10 are wrong or doubtful, such as a court case or an old story. Before the rule, about 17 of
95 reports with a known headline were armed conflict. Of 72 reports that were left out, taken from files that were not used to write the rule,
2 were clearly real: attacks by settlers near Hebron, and a border closed after clashes between Sudan and Ethiopia. This is one reader's
judgement of three days of news, not a benchmark.

GDELT's own files also contain damaged place names, such as "Copenhagen, Køavn*, Denmark". The damaged part is left out.

## Freshness

`decay = 0.5 ^ (age / half-life)`. The half-lives per category can be changed in the settings. Up to one half-life an event is fresh, up
to three it is ageing, after that outdated. Outdated circles are drawn in grey. An event that is still going on ages from its last update.

## Points and circles

No country or state is ever filled, because a report says nothing about the rest of it. The map and the globe show where events happened:

- **One event** is a point.
- **Several events close together** are enclosed by a circle on the ground. Events share a circle when they lie less than 100 km from its first
  and most severe event, or less than 30 pixels when the view is so wide that 100 km would be smaller than that. So circles split up as you zoom in.
- The circle reaches 25 km beyond the outermost event, because a town is known by its centre only. It is never drawn smaller than 26 pixels
  in radius, so that it can be seen. **It is not the extent of the fighting or the flood.** Where a source gives a real outline, that
  outline is drawn as well.
- **A report that only names a country or state** has no place on the map. It stands as a badge at the name, strong when the area counts as active.

The most active category fills the circle and the second is its inner ring. The rules are in `frontend/assets/circles.js`, and the distances are
our own choice.

## Activity

`activity = 1 − e^(−Σ severity × decay / 3)`, shown in four steps: low, moderate, high, very high. It is worked out for each circle, and for each
country and state in the inspector and the lists.

A country or state counts as active, for example in "Most active areas", only when the reports support it:

- a source documents the event for the whole area, such as a confirmed internet outage (next section), or
- there are enough events in enough separate places: 3 events in 3 places more than 60 km apart for a country, 2 in 2 for a state.

Otherwise the inspector says that the reports are local only, and why.

### Internet outages

IODA measures each country with separate signals: routing (BGP), active probing and a network telescope, for some countries also Google's
traffic figures. They are not equally steady. According to IODA's authors the telescope varies most and is disturbed by erratic and spoofed
traffic. It therefore only raises an alert below 25 % of its usual level, active probing already below 80 %. An outage seen in several signals
is much more likely to be genuine ([Padmanabhan et al. 2023](https://cseweb.ucsd.edu/~snoeren/papers/shutdown-sigcomm23.pdf),
[IODA 2024](https://blog.apnic.net/2024/09/11/ioda-internet-outage-detection-and-analysis/)). From this follows (`backend/intel/outages.py`):

| Case | Counts for the whole country | Grade |
|---|---|---|
| Different signals drop at the same time (within 10 minutes, one round of probing) | yes, as one event with several sources | B each, A if long |
| Routing or probing alone, 60 minutes or longer | yes | A |
| Telescope, Google traffic or another signal alone, 180 minutes or longer | yes | B |
| Any single signal for a shorter time | no | C |

Repeated drops of one signal in a country count once, with the strongest. Agreeing signals each add their severity. The rule is applied when
events are read, so it also holds for events stored earlier and for a replay. **The 60 and 180 minutes are our own choice**; we found no
shortest duration published by IODA. IODA's authors also discard drops that appear in unrelated countries at once, because the fault then
lies with the measurement. LocalOSINT does not check that yet.

**No data is not calm.** Each source keeps a record of the stretches of time it was read without a gap. If no working source covers a category for the period, the interface says that nothing can be said. A trend is
only given if the same sources covered both periods and none of them lists events with a long delay (EONET, ACLED), and a change must exceed two standard deviations of the counts (`2√(a+b)`).

## News

Articles are joined into a story when title and text share enough words (mean of both Dice coefficients at least 0.45) and do not name
different countries. Within a story, articles count as one original source if they credit the same agency or if their texts are almost the
same. Changes of a headline are kept with their time. Only headline, summary, date and link are stored.

The comparison works on words. It finds copies and close reports within one language, and does not match reports across languages.

## Fact-checked claims

Verdicts come from named fact-checkers. Their own wording is mapped with a fixed list to false, misleading, true or unverified. Wording that
is not on the list, or that negates a word for "true", becomes "insufficient evidence" and is never guessed. The newest review of each publisher counts. If independent
publishers disagree, the claim is disputed.

A claim can have three kinds of place, which are kept apart: where it **started**, where it **spread**, and what it is **about**. Only a
recorded spread counts for an area, and it needs a stated basis and a link. The publisher's country, the subject and the language never count
as spread. Public fact-check data rarely states where a claim spread, so expect "insufficient evidence" for most areas. That is the
honest result.

**Elevated misinformation** needs all of these in the last 28 days:

1. at least 5 separate claims rated false or misleading that are recorded as having spread in the area,
2. from at least 2 independent fact-checkers,
3. at least 10 reviews of any verdict in the 168 days before, to compare with,
4. a count that chance explains in less than 1 % of cases (Poisson, one-sided), against the average of the six earlier periods. If fact-checkers
   published more everywhere, the expected count grows with their output.

If one of the first three is missing, the inspector lists which one and by how much. Article counts, opinions, sentiment, keywords and
automatic predictions are never used.

## Breaking events

A report is marked for its first 6 hours if the event is less than 48 hours old. It is **confirmed** when two original sources carry it and
severity is at least 0.4, or when the agency that measures such events rates it at least 0.7. A severe report from one other source is
**developing**.

## Replay

Each record keeps the time at which it became known here. A replayed moment shows only what was known then, with the text, severity,
sources and verdicts of that time. Records loaded later for an earlier day appear from their publication time, or from the time they were
loaded if the source gives none. Your own entries count from the moment you recorded them, unless their evidence carries an earlier date.

## Data states

| State | Meaning |
|---|---|
| Live | Read on schedule from a working source |
| Cached | From an earlier reading, because the source cannot be reached now |
| Stale | The last successful reading is too long ago for this source |
| Historical | A replayed moment |
| Derived | Worked out here from other data |
| Sample | Invented, in a separate database, never part of live figures, alerts or exports |
| Unavailable | No source has delivered anything |

## Limits

- The world is seen through its sources. Countries with many reporters show more events than countries with few. Compare an area with its own
  past rather than with other areas.
- Machine-read events (GDELT) can still have a wrong place, a wrong type or old news behind them, even after the check of the headline. Real events
  whose address holds no headline, or one in a language without a word list, are left out. They are graded C and need several articles. GDELT does not
  separate copies from own reporting, so all its articles count as one source and its events stay at low confidence until another
  source confirms them.
- Severities of different categories are not comparable in a strict sense.
- Boundaries come from Natural Earth and show who holds an area in practice. They are no statement on legal claims.
