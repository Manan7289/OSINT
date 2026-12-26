"""backend/intel/leads.py - Which machine-read reports may be shown as events.

GDELT assigns an event type to every sentence it reads. A crash becomes "fighting", a tested missile an
attack, a film review a massacre. The number of outlets does not help: they all carry the same story.
What does help is the headline, which most news addresses contain. A report counts only if the address of
an article behind it names the kind of event, or if another source confirms it. The others stay stored,
are counted, and can be opened, but take no part in the map, the areas, alerts or briefings.

The rule is applied when events are read, so it also holds for events stored earlier. How it was
measured is described in docs/METHODOLOGY.md.
"""

from __future__ import annotations

import datetime
import functools
import json
import re
import unicodedata
import urllib.parse
from collections import defaultdict
from typing import Any, Dict, FrozenSet, List, Set

from backend.intel.geography import GEO_DIR, geography
from backend.intel.model import parse_time

PROVIDER = "gdelt"


def _any(words: str) -> "re.Pattern[str]":
    """Whole words. `*` stands for any ending, `_` for the gap between two words."""
    parts = [w.replace("*", "[a-z]*").replace("_", " ") for w in words.split()]
    return re.compile(rf"(?<![a-z0-9])(?:{'|'.join(parts)})(?![a-z0-9])")


# Named by itself, this is armed conflict
_WAR = _any("""airstrike* air_strike* air_raid* shelling shelled bombardment* bombarded car_bomb* suicide_bomb* suicide_attack* suicide_blast* bomb_blast* bomb_attack* ied_blast*
 roadside_bomb* missile_attack* missile_strike* missile_barrage* drone_attack* drone_strike* rocket_attack* rocket_fire combat_clash* gun_battle* gunbattle* firefight* terror_attack* terrorist_attack*
 russian_barrage militant_attack* cross_border_raid* cross_border_attack* rebel_attack* assassinat* massacre* landmine_blast* ceasefire_violat*
 ataque_aereo ataques_aereos bombardeo* bombardeio* frappe_aerienne frappes_aeriennes bombardement* luftangriff* raketenangriff* drohnenangriff* raid_aereo raid_aerei attentat_suicide atentado_suicida""")
_WEAPON = _any("missile* drone* uav* rocket* artillery mortar* warplane* fighter_jet* airforce air_force warship* bomb bombs projectile* grenade* landmine* explosive* misil* misiles dron drones rakete* drohne* raketen")
_FIGHTER = _any("""soldier* troop troops army armies military militant* militia* rebel* insurgent* jihadi* terrorist* paramilitar* gunmen guerrilla* bandits separatist* warlord* forces navy marine marines
 houthi* hamas hezbollah hizbollah taliban ttp isis isil iswap boko_haram al_shabaab shabaab al_qaeda rsf m23 idf irgc pkk sdf eln farc wagner soldado* soldat* militaire* ejercito armee""")
_ACT = _any("""attack attacks attacked attacking strike strikes struck striking hit hits hitting kill kills killed killing dead deadly die dies died wound* injur* clash clashes clashed ambush* raid raids raided raiding
 shot_down shoots_down shoot_down shooting_down shot_dead downed downs brought_down intercept intercepts intercepted destroy* offensive battle battles fighting fights fired fires_on open_fire barrage* explode* explosion* blew blown blast blasts bombing* captur* seize* abduct* kidnap* besieg* invade* invasion
 ataque* muert* mata matan attaque* tue tues mort morts angriff* tote getotet attacco attacchi uccisi""")
# The address says that it is about something else: courts, crime, tests, history, entertainment, opinion
_OTHER = _any("""test tests tested testing test_launch unveil* exercise* drill drills parade anniversar* remember* commemorat* memorial museum history historic histor* years_ago years_on years_later wwii ww2 world_war
 court courts trial sentenc* convict* lawsuit* sue sues suing charged prosecut* murder* homicide* stabb* burglar* robbery sheriff deputy cop cops police_encounter case accused suspect suspects jail* inmate* serial_killer
 movie* film films trailer* episode* season game games gaming gameplay review* recap* book books novel* celebrit* playoff* football basketball soccer nfl nba nhl mlb ncaa cricket coach quarterback touchdown*
 thief thieves steal stole stolen tribute* medal* award* should could would might why
 opinion op_ed oped editorial* letters column columnist podcast horoscope* recipe* quiz stocks shares wildfire* house_fire firefighter* fire_crews crash* tornado* storm* hurricane* earthquake* flood* snow* weather heart_attack shark* dog dogs bear""")
_PROTEST = _any("""protest* demonstrator* demonstration* rioter* riot riots rioting unrest uprising* sit_in sit_ins picket* tear_gas teargas general_strike hunger_strike bandh hartal mob mobs roadblock* road_block* block_road* blocks_road* block_highway* marchers street_clashes
 manifestacion* manifestation* manifestantes manifestants protesta* demonstranten kundgebung* streik* huelga* greve* grevistes sciopero""")
_LABOUR = re.compile(r"(?=.*(?<![a-z])(?:strike|strikes|striking|walkout|walkouts)(?![a-z]))(?=.*(?<![a-z])(?:workers?|unions?|teachers?|nurses|doctors?|drivers?|pilots|students|farmers|staff|lecturers|transport)(?![a-z]))")
_RIOT = _any("riot* clash clashes clashed violen* loot* torch* mob mobs tear_gas teargas arson* unrest stone_pelting rampage*")
_SANCTION = _any("sanction* embargo* export_ban* import_ban* blacklist* asset_freeze* sancion* sanktion*")
_EMERGENCY = _any("martial_law state_of_emergency emergency_rule emergency_powers emergency_decree curfew* estado_de_excepcion etat_d_urgence")
_NATURAL = _any("flood* storm* hurricane* tornado* snow* blizzard* wildfire* fire fires weather rain* earthquake* cyclone* typhoon* winter outage* landfill* water drought* ice heat outbreak*")
_REPRESS = _any("crackdown* repress* dissident* political_prisoner* tear_gas teargas")
_CRITIC = _any("protest* activist* journalist* opposition demonstrator* dissident* critic critics")
_FORCE = _any("arrest* detain* detention* jail* beat* fire fired raid* kill* assault* disperse*")
_THREAT = _any("threat threats threaten* warns warned warning warn vow vows vowed ultimatum* retaliat* sabre_rattling saber_rattling")
_MILITARY = _any("military war strike strikes attack* missile* nuclear army troops invade* invasion airspace navy retaliat* drone* force forces")

# What headlines call the people, forces and rulers of a country. Only words that point to a place.
_PEOPLE = """AF afghan afghans taliban|AL albanian albanians|AM armenian armenians|AO angolan|AR argentine argentinian|AT austrian|AU australian australians|AZ azerbaijani azeri|BA bosnian|BD bangladeshi bangladeshis|BE belgian|BF burkinabe
|BG bulgarian|BI burundian|BJ beninese|BO bolivian|BR brazilian brazilians|BY belarusian|CA canadian canadians|CD congolese m23 codeco monusco|CH swiss|CL chilean chileans|CM cameroonian|CN chinese|CO colombian colombians farc eln|CU cuba cuban cubans
|CY cypriot|CZ czech|DE german germans|DK danish|DZ algerian|EC ecuadorian|EE estonian|EG egyptian egyptians|ER eritrean|ES spanish|ET ethiopian ethiopians tigray amhara|FI finnish|FR french|GB british|GE georgian|GH ghanaian|GN guinean|GR greek
|GT guatemalan|HN honduran|HR croatian|HT haitian haitians|HU hungarian|ID indonesian indonesians|IE irish|IL israeli israelis israels idf hamas hezbollah hizbollah|IN indian indians maoist maoists|IQ iraqi iraqis kataib kataeb kurdish|IR iranian iranians irgc|IT italian
|JM jamaican|JO jordan jordanian|JP japanese|KE kenyan kenyans shabaab|KG kyrgyz|KH cambodian|KR korean koreans|KP pyongyang|KW kuwaiti|KZ kazakh|LB lebanese hezbollah hizbollah|LK lankan tamil tamils|LT lithuanian|LV latvian|LY libyan libyans|MA moroccan|MD moldovan
|ML malian jnim|MM burmese rohingya junta|MX mexican mexicans|MY malaysian|MZ mozambican|NE nigerien niger|NG nigerian nigerians boko_haram iswap bandits|NI nicaraguan|NL dutch|NO norwegian|NP nepali nepalese|OM omani|PA panamanian|PE peruvian|PH philippine filipino filipinos|PK pakistani pakistanis ttp taliban balochistan bla khyber
|PL polish|PS palestinian palestinians gazan hamas jihad|PT portuguese|PY paraguayan|QA qatari|RO romanian|RS serbian|RU russian russians kremlin putin moscow|RW rwandan|SA saudi saudis houthi houthis|SD sudanese rsf darfur|SE swedish|SK slovak|SN senegalese|SO somali somalia shabaab|SS south_sudanese
|SV salvadoran|SY syrian syrians isis sdf|TD chad chadian boko_haram|TG togo togolese|TH thai|TJ tajik|TN tunisian|TR turkish pkk|TW taiwanese|TZ tanzanian|UA ukrainian ukrainians kyiv kiev donetsk kherson kharkiv zelensky zelenskyy|UG ugandan|UY uruguayan|UZ uzbek
|VE venezuelan venezuelans|VN vietnamese|YE yemeni yemenis houthi houthis|ZA south_african|ZM zambian|ZW zimbabwean"""
# Large towns whose names are ordinary words or first names
_NOT_TOWNS = {"mobile", "nice", "split", "reading", "victoria", "santa ana", "orange", "of", "most", "bath", "surprise", "independence", "aurora", "salvador", "san jose", "lincoln", "jackson", "columbia", "durga", "wellington",
              "cordoba", "santiago", "valencia", "merida", "barcelona", "tripoli", "hyderabad", "georgetown", "kingston", "richmond", "arlington", "henderson", "marcos", "saint paul", "santa maria", "concord", "male", "bari", "beni", "brest"}


@functools.lru_cache(maxsize=1)
def _places() -> Any:
    """Every word that names a country, its people or one of its large towns, and the countries it can mean."""
    found: Dict[str, Set[str]] = defaultdict(set)
    for entry in _PEOPLE.replace("\n", "").split("|"):
        code, *names = entry.split()
        for name in names:
            found[name.replace("_", " ")].add(code)
    for name, code, _lon, _lat, people in json.loads((GEO_DIR / "places.json").read_text("utf-8")):
        plain = _plain(name)
        if people >= 300_000 and len(plain) > 3 and plain not in _NOT_TOWNS:
            found[plain].add(code)
    longest_first = sorted(found, key=len, reverse=True)
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(map(re.escape, longest_first)) + r")s?(?![a-z0-9])"), found


@functools.lru_cache(maxsize=200_000)
def countries_named(url: str) -> FrozenSet[str]:
    text = headline(url)
    pattern, names = _places()
    # "Finlands air force": an address has no apostrophes
    found = set(geography.country_in_text(text + " . " + re.sub(r"([a-z]{4,})s\b", r"\1", text)))
    for word in pattern.findall(text):
        found |= names.get(word) or names.get(word[:-1], set())
    return frozenset(found)


@functools.lru_cache(maxsize=200_000)
def elsewhere(url: str, country: str, admin1: str, place: str) -> bool:
    """True if the headline names countries, but neither this one nor the state or town of the report."""
    named = countries_named(url)
    if not named or not country or country in named or (country == "UA" and "RU" in named):
        return False  # a Russian attack that names no target is, as a rule, one on Ukraine
    region = geography.region(admin1) if admin1 else None
    own = [_plain(place.split(",")[0]), _plain(region.name) if region else ""]
    text = f" {headline(url)} "
    return not any(len(name) > 3 and f" {name} " in text for name in own)


def headline(url: str) -> str:
    """The words in the address of an article, without the host, in plain lower-case letters."""
    parts = urllib.parse.urlsplit(url)
    return " ".join(re.findall(r"[a-z]+|\d+", _plain(urllib.parse.unquote(parts.path))))


def _plain(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


@functools.lru_cache(maxsize=200_000)
def names_event(category: str, event_type: str, url: str, year: int) -> bool:
    """True if the address of the article names this kind of event as something that happened now."""
    text = headline(url)
    if any(1900 <= int(n) < year and len(n) == 4 for n in text.split() if n.isdigit()):
        return False  # "christmas 1945", "2021 blast case"
    other = _OTHER.search(text)
    if category == "CONFLICT":
        return not other and bool(_WAR.search(text) or ((_WEAPON.search(text) or _FIGHTER.search(text)) and _ACT.search(text)))
    if event_type == "RIOT":
        return not other and bool(_RIOT.search(text))
    if category == "UNREST":
        return not other and bool(_PROTEST.search(text) or _LABOUR.search(text))
    if event_type == "SANCTIONS":
        return bool(_SANCTION.search(text))
    if event_type == "EMERGENCY_RULE":
        return bool(_EMERGENCY.search(text)) and not _NATURAL.search(text)
    if event_type == "REPRESSION":
        return not other and bool(_REPRESS.search(text) or (_CRITIC.search(text) and _FORCE.search(text)))
    if event_type == "MILITARY_THREAT":
        # "Warns of" is a forecast, not a threat
        return not other and bool(_THREAT.search(re.sub(r"\bwarn(s|ed|ing)? of\b", "", text)) and _MILITARY.search(text))
    return False


# Words of an address that belong to no headline
_FILLER = {"news", "article", "articles", "story", "stories", "view", "world", "html", "htm", "php", "index", "page", "content", "detail", "latest"}
NAMES = {"CONFLICT": "armed conflict", "UNREST": "a protest or riot", "POLITICAL": "this kind of political event"}


def _check(event: Dict[str, Any]) -> Dict[str, Any]:
    others = sorted({e["source_name"] for e in event["evidence"] if e["stance"] == "SUPPORTS" and e["lineage"] != PROVIDER})
    if others:
        return {"rule": "CONFIRMED", "text": f"Confirmed by {', '.join(others[:3])}, independently of GDELT's software."}
    urls = [e["url"] for e in event["evidence"] if e["lineage"] == PROVIDER and e["url"]]
    # An article at the turn of the year still carries the old year
    year = (parse_time(event["event_time"]) - datetime.timedelta(days=60)).year
    kind = NAMES.get(event["category"], "this kind of event")
    fitting = [u for u in urls if names_event(event["category"], event["event_type"], u, year)]
    if not fitting:
        readable = any(sum(len(w) > 2 and w.isalpha() and w not in _FILLER for w in headline(u).split()) >= 3 for u in urls)
        return {"rule": "KIND", "text": f"No article behind this report names {kind} in its address. The type was only chosen by GDELT's software, which often errs." if readable else
                f"The addresses of the articles contain no headline, so nothing shows that this was {kind}. The type was only chosen by GDELT's software."}
    here = [u for u in fitting if not elsewhere(u, event["country"] or "", event.get("admin1") or "", event.get("place") or "")]
    if not here:
        names = sorted({geography.countries[c].name for u in fitting for c in countries_named(u) if c in geography.countries})
        return {"rule": "PLACE", "text": f"The articles name {kind}, but in another country ({', '.join(names[:4])}). GDELT's software probably chose the wrong place."}
    return {"rule": "HEADLINE", "text": f"An article behind this report names {kind} in its address: \u201c{headline(here[0])[:160].strip()}\u201d. GDELT's software chose the type and place."}


def tidy(event: Dict[str, Any]) -> None:
    """Leaves out the damaged part of a place name. GDELT's own files contain "Copenhagen, K\u00f8avn*, Denmark".

    A port can lie just off the simplified coastline and so in no country. Then the place name says which.
    """
    place = event.get("place") or ""
    town, *rest = place.split(", ")
    if len(rest) > 1:
        clean = ", ".join([town, *(p for p in rest[:-1] if p.isascii() and not re.search(r"[?*]", p)), rest[-1]])
        event["place"], event["title"] = clean, event["title"].replace(place, clean)
    event["country"] = event.get("country") or geography.country_by_name(place.split(", ")[-1])


def judge(events: List[Dict[str, Any]]) -> None:
    """Adds `check` to every GDELT event: which rule decided, and why. `lead` marks those that do not count."""
    confirmed = {e["correlation_id"] for e in events if e["provider"] != PROVIDER}
    for event in events:
        if event["provider"] != PROVIDER:
            continue
        tidy(event)
        check = _check(event)
        if check["rule"] in ("KIND", "PLACE") and event["correlation_id"] in confirmed:
            check = {"rule": "CONFIRMED", "text": "Another source reports the same event."}
        event["check"], event["lead"] = check, check["rule"] in ("KIND", "PLACE")


def alerted(conn: Any) -> List[str]:
    """Events that once sent an alert and do not count by this rule. Their alerts stay stored but are not listed."""
    chosen = "SELECT DISTINCT e.event_id FROM intel_notifications n JOIN intel_events e ON e.event_id = n.event_id WHERE e.provider = ?"
    rows = conn.execute(f"SELECT event_id, correlation_id, payload_json FROM intel_events WHERE event_id IN ({chosen});", (PROVIDER,)).fetchall()
    if not rows:
        return []
    evidence: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for item in conn.execute(f"SELECT * FROM intel_evidence WHERE event_id IN ({chosen});", (PROVIDER,)):
        evidence[item["event_id"]].append(dict(item))
    events = [{**json.loads(r["payload_json"]), "correlation_id": r["correlation_id"], "evidence": evidence[r["event_id"]]} for r in rows]
    confirmed = {r[0] for r in conn.execute("SELECT DISTINCT correlation_id FROM intel_events WHERE provider != ? AND correlation_id IN (SELECT value FROM json_each(?));",
                                            (PROVIDER, json.dumps([e["correlation_id"] for e in events])))}
    judge(events)
    return [e["event_id"] for e in events if e["lead"] and e["correlation_id"] not in confirmed]
