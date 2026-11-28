# -*- coding: utf-8 -*-
"""Context Cards (0.37.0): short explanations of hard passages, for learners of the original language.

An AI reads the original subtitle and picks the passages a learner would misunderstand without context
(idioms, slang, wordplay, cultural references, register). For each one it quotes the exact original
words and explains them briefly in the target language. The cards are added to the ASS subtitle given
to Kodi: a small box in a top corner of the picture, shown when the line is spoken (a few seconds
longer than the line) and still visible while the video is paused (Kodi keeps drawing the subtitle of
the paused moment). Design: docs/design/CONTEXT_CARDS.md.

This module is independent of Kodi: generation (prompt, answer checks, selection), cache and rendering.
"""
import hashlib
import json
import logging
import os
import re
import time

from . import bilingual

log = logging.getLogger("subtranslate")

PROMPT_VERSION = 4  # 2 (beta5): "detail"; 3 (beta7): no double quotes inside texts; 4 (beta8): 15 kinds, more cards
LEVELS = ("beginner", "intermediate", "advanced")
# Cards for 100 minutes of film (beta8, user request: more cards; before: 10 / 25 / 50).
DENSITIES = {"few": 15, "normal": 40, "many": 80, "max": 120}
KINDS = ("idiom", "culture", "wordplay", "register", "phrasal", "vocabulary", "false_friend", "spoken", "crude",
         "grammar", "humour", "archaic", "names", "variant", "proverb")
CHUNK = 100  # lines per request
# beta8: more cards wanted, fewer lines a request: each answer keeps about the same length (a slow free AI such
# as OVHcloud timed out on a long answer).
CHUNKS = {"few": 150, "normal": 100, "many": 70, "max": 50}
OVERLAP = 10  # lines of context before each chunk
QUOTE_MAX = 80
TEXT_MAX = 170
DETAIL_MAX = 420
MAX_RETRIES = 4

SYSTEM_PROMPT = """You help a {level} learner of {source} who reads {target} and watches a film with subtitles.
Pick, in the subtitle lines, the passages such a learner would misunderstand without context: {kinds}.
For each passage:
- "line": the id of the line where it is said,
- "quote": the exact words of that line, in {source}, at most 8 words,
- "kind": one of {kind_ids},
- "text": a short explanation in {target} (at most 25 words): what the words mean here, and why they are said.
- "detail": a longer explanation in {target} (at most 60 words), read when the video is paused: the meaning in this scene, the nuance or the reference, and a close expression in {target} when there is one.
- "importance": 1 (useful), 2 (important) or 3 (essential to follow the scene).
Rules:
- At most {count} passages for these lines. {generosity}
- Never explain plain sentences, never translate whole lines, never invent a quote.
- Inside "text" and "detail", never write a double quote character: use « » or single quotes.
- {level_hint}
- "previous_lines" and "work" are context only.
- Answer ONLY with a JSON object: {{"cards": [{{"line": "12", "quote": "...", "kind": "idiom", "text": "...", "detail": "...", "importance": 2}}]}}"""

# 0.39.2~beta5 (user request): cards for natives, when the audio is in the language of the explanations.
NATIVE_PROMPT = """You help a {level} viewer who speaks {target} and watches a film in {target} with subtitles.
Pick, in the subtitle lines, the passages even a native speaker could miss without context: {kinds}.
For each passage:
- "line": the id of the line where it is said,
- "quote": the exact words of that line, at most 8 words,
- "kind": one of {kind_ids},
- "text": a short explanation in {target} (at most 25 words): what the words mean here, and why they are said.
- "detail": a longer explanation in {target} (at most 60 words), read when the video is paused: the meaning in this scene, the origin, the nuance or the reference, and a more common way to say it.
- "importance": 1 (useful), 2 (important) or 3 (essential to follow the scene).
Rules:
- At most {count} passages for these lines. {generosity}
- Never explain plain sentences, never rephrase whole lines, never invent a quote.
- Inside "text" and "detail", never write a double quote character: use « » or single quotes.
- {level_hint}
- "previous_lines" and "work" are context only.
- Answer ONLY with a JSON object: {{"cards": [{{"line": "12", "quote": "...", "kind": "idiom", "text": "...", "detail": "...", "importance": 2}}]}}"""
NATIVE_LEVEL_HINTS = {
    "beginner": "The viewer is young or not used to this kind of language: explain also common slang.",
    "intermediate": "Explain what an average native speaker would not know for sure.",
    "advanced": "Only the rare, specialised, regional or culture-bound passages.",
}

KIND_LABELS = {
    "idiom": "idioms and slang",
    "culture": "cultural references",
    "wordplay": "wordplay and double meanings",
    "register": "register and politeness",
    "phrasal": "phrasal verbs and verb + preposition phrases",
    "vocabulary": "rare, technical or literary words",
    "false_friend": "false friends between {source} and {target}",
    "spoken": "spoken language and contractions (gonna, ain't...)",
    "crude": "crude words and swearing, with their real strength",
    "grammar": "notable grammar (tenses, conditionals, inversions)",
    "humour": "humour, irony and sarcasm",
    "archaic": "old-fashioned or formal language",
    "names": "names, titles and terms of the story's world that carry a meaning",
    "variant": "regional variants and accents (British, American...)",
    "proverb": "proverbs, sayings and famous quotes",
}
GENEROSITY = {
    "few": "Fewer is better than weak ones. None is fine.",
    "normal": "Prefer the passages a learner would really stumble on.",
    "many": "Be generous: any passage a learner could stumble on deserves a card.",
    "max": "Be very generous: give a card to every passage that teaches something.",
}
LEVEL_HINTS = {
    "beginner": "The learner is a beginner: explain also common idioms, with simple words.",
    "intermediate": "The learner knows the common expressions: explain what is not obvious.",
    "advanced": "The learner is advanced: only the subtle, rare or culture-bound passages.",
}

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)
_THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_TAG_RE = re.compile(r"<[^>]+>|\{[^}]*\}")
_WORD_RE = re.compile(r"\w+", re.U)


class Card(object):
    def __init__(self, start, end, quote, text, kind="idiom", importance=1, detail=""):
        self.start = int(start)
        self.end = int(end)
        self.quote = quote
        self.text = text
        self.kind = kind
        self.importance = int(importance)
        self.detail = detail or ""  # the longer explanation, shown on pause (0.37.0~beta5)

    def to_dict(self):
        return {"start": self.start, "end": self.end, "quote": self.quote, "text": self.text,
                "kind": self.kind, "importance": self.importance, "detail": self.detail}

    @classmethod
    def from_dict(cls, data):
        return cls(data["start"], data["end"], data["quote"], data["text"], data.get("kind", "idiom"),
                   data.get("importance", 1), data.get("detail", ""))

    def __repr__(self):
        return "Card(%d, %r)" % (self.start, self.quote)


class Options(object):
    def __init__(self, level="intermediate", density="normal", kinds=KINDS):
        self.level = level if level in LEVELS else "intermediate"
        self.density = density if density in DENSITIES else "normal"
        self.kinds = tuple(k for k in KINDS if k in (kinds or ())) or KINDS

    def signature(self):
        return "%s|%s|%s|%d" % (self.level, self.density, ",".join(self.kinds), PROMPT_VERSION)

    def wanted(self, duration_ms):
        """Number of cards for a subtitle of this duration."""
        minutes = max(1.0, duration_ms / 60000.0)
        return max(3, int(round(DENSITIES[self.density] * minutes / 100.0)))


def plain(text):
    """Subtitle text without tags and line breaks."""
    return " ".join(_TAG_RE.sub("", text or "").split())


def _words(text):
    return [w.lower() for w in _WORD_RE.findall(text or "")]


def _contains(text, quote):
    """The words of ``quote`` appear in ``text`` in this order (case, punctuation and spacing aside)."""
    words, quoted = _words(text), _words(quote)
    if not quoted:
        return False
    size = len(quoted)
    return any(words[i:i + size] == quoted for i in range(len(words) - size + 1))


def exact_words(text, quote):
    """The quote as written in the subtitle (its case and punctuation), else the quote itself."""
    words = _WORD_RE.findall(quote or "")
    if not words:
        return quote
    pattern = r"\W+".join(re.escape(w) for w in words)
    match = re.search(r"(?<!\w)%s(?!\w)" % pattern, plain(text), re.I | re.U)
    return match.group(0) if match else quote


def _shorten(text, limit):
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit - 3].rsplit(" ", 1)[0]
    return cut.rstrip(",;:") + "..."


# -- generation ---------------------------------------------------------------------------------------
def build_messages(lines, before, source, target, options, count, media=None, synopsis=None):
    """``lines``: [(id, text)] of the chunk; ``before``: texts of the previous lines (context)."""
    from .engines.llm import language_label

    native = bool(source) and _base(source) == _base(target)
    kinds = [k for k in options.kinds if not (native and k == "false_friend")] or list(options.kinds)
    system = (NATIVE_PROMPT if native else SYSTEM_PROMPT).format(
        level=options.level, source=language_label(source) if source else "the original language",
        target=language_label(target), count=count,
        level_hint=(NATIVE_LEVEL_HINTS if native else LEVEL_HINTS)[options.level],
        kinds="; ".join(KIND_LABELS[k] for k in kinds).format(
            source=language_label(source) if source else "the original language", target=language_label(target)),
        kind_ids=", ".join(kinds), generosity=GENEROSITY[options.density])
    payload = {}
    if media:
        payload["work"] = media
        if synopsis:
            payload["synopsis"] = synopsis[:600]
    if before:
        payload["previous_lines"] = before
    payload["lines"] = {str(i): plain(t) for i, t in lines}
    return system, json.dumps(payload, ensure_ascii=False)


def parse_answer(content, lines, cues_by_id):
    """Cards found in an answer, checked: the quote must be in the line given (or a neighbour)."""
    if not content:
        return []
    text = _FENCE_RE.sub("", _THINK_RE.sub("", content).strip()).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in answer")
    try:
        data = json.loads(text[start:end + 1])
        items = data.get("cards") if isinstance(data, dict) else data
    except ValueError as err:  # beta7 (user's log): quotes inside the texts broke Gemini's JSON
        items = salvage(text)
        if not items:
            raise
        log.info("Context Cards: answer repaired (%s): %d card(s) read", err, len(items))
    if not isinstance(items, list):
        return []
    ids = [i for i, _ in lines]
    cards = []
    for item in items:
        if not isinstance(item, dict):
            continue
        quote = _shorten(item.get("quote"), QUOTE_MAX)
        explanation = _shorten(item.get("text") or item.get("explanation") or item.get("note"), TEXT_MAX)
        if not quote or not explanation:
            continue
        try:
            line = int(str(item.get("line", item.get("id", ""))).strip())
        except ValueError:
            line = None
        found = None
        if line in cues_by_id:
            position = ids.index(line) if line in ids else -1
            near = [line] + ([ids[position - 1]] if position > 0 else []) + (
                [ids[position + 1]] if 0 <= position < len(ids) - 1 else [])
            found = next((i for i in near if _contains(cues_by_id[i].text, quote)), None)
        if found is None:  # a wrong line id: the quote is looked for in the whole chunk
            found = next((i for i in ids if _contains(cues_by_id[i].text, quote)), None)
        if found is None:
            log.debug("Context Cards: quote not in the subtitle, dropped: %r", quote)
            continue
        cue = cues_by_id[found]
        quote = exact_words(cue.text, quote)
        kind = item.get("kind") if item.get("kind") in KINDS else "idiom"
        try:
            importance = max(1, min(3, int(item.get("importance") or 1)))
        except (TypeError, ValueError):
            importance = 1
        detail = _shorten(item.get("detail") or item.get("more") or "", DETAIL_MAX)
        cards.append(Card(cue.start, cue.end, quote, explanation, kind, importance, detail))
    return cards


_CARD_START = re.compile(r'\{\s*"(?:line|id)"\s*:')
_FIELD = re.compile(r'"(line|id|quote|kind|text|detail|importance)"\s*:\s*(?:"(.*?)"|(\d+))\s*(?=,\s*"\w+"\s*:|\s*\})',
                    re.S)


def salvage(text):
    """Cards read one by one from an answer that is not valid JSON: a string value ends at the quote followed
    by the next key or the end of the card, so a quote left inside a text does not break it."""
    starts = [m.start() for m in _CARD_START.finditer(text)]
    items = []
    for i, start in enumerate(starts):
        chunk = text[start:starts[i + 1] if i + 1 < len(starts) else len(text)]
        fields = {}
        for match in _FIELD.finditer(chunk):
            value = match.group(2) if match.group(2) is not None else match.group(3)
            fields.setdefault(match.group(1), value.replace('\\"', '"'))
        if fields.get("quote") and fields.get("text"):
            items.append(fields)
    return items


def select(cards, wanted):
    """Duplicates removed (same quote), the most important ones kept, in time order."""
    seen, unique = set(), []
    for card in sorted(cards, key=lambda c: c.start):
        key = " ".join(_words(card.quote))
        if key in seen:
            continue
        seen.add(key)
        unique.append(card)
    best = sorted(unique, key=lambda c: (-c.importance, c.start))[:wanted]
    return sorted(best, key=lambda c: c.start)


class WrongLanguageError(Exception):
    """The AI explains in the language of the film, not in the user's (0.37.0~beta16, user report: Groq's small
    model allam-2-7b wrote its cards in English for a French user). Not a ValueError: the whole service fails, so
    the next AI service (the backup one) makes the cards."""


def _base(code):
    return (code or "").split("-")[0].split("_")[0].lower()


def check_language(cards, source, target):
    """Raise ``WrongLanguageError`` when the explanations of ``cards`` are clearly in the ``source`` language.
    Only a clear answer counts (``langdetect`` gives None for short or mixed texts)."""
    from . import langdetect

    if not cards or not source or _base(source) == _base(target):
        return
    sample = " ".join("%s %s" % (card.text, card.detail or "") for card in cards)
    found = langdetect.detect(sample)
    if found and _base(found) == _base(source):
        raise WrongLanguageError("explains in %s instead of %s" % (source, target))


def generate(complete, cues, source, target, options, media=None, synopsis=None, should_stop=None,
             sleep=time.sleep, progress=None, start_ms=None, on_chunk=None, resume=None, on_part=None):
    """Ask the AI (``complete(system, user) -> str``) chunk by chunk; returns ``(cards, characters_sent)``.

    Busy services (``RateLimitError``) are waited for; other errors are raised to the caller.
    ``progress(event, **info)`` (0.37.0~beta3): ``("part", index=, total=)`` before each request,
    ``("busy", seconds=)`` before a wait, ``("done", total=)`` at the end.
    ``start_ms`` (beta12): the part around this position first, then the next ones, the earlier ones last.
    ``on_chunk(cards, covered)`` after each part: the cards found so far (selected) and ``(from_ms, to_ms)``,
    the time covered without a gap from the first part asked: they can be shown before the end.
    ``resume`` (0.39.2~beta17, user request: cards of a stopped video go on): ``{"cards", "done"}`` of the parts
    made before, not asked again; ``on_part(done, cards)`` after each part, to keep them.
    """
    def tell(event, **info):
        if progress is not None:
            try:
                progress(event, **info)
            except Exception:
                log.exception("Context Cards: progress")

    from .engines.base import RateLimitError

    numbered = [(i, cue) for i, cue in enumerate(cues, 1) if plain(cue.text)]
    if not numbered:
        return [], 0
    by_id = dict(numbered)
    duration = max(c.end for _, c in numbered) - min(c.start for _, c in numbered)
    wanted = options.wanted(duration)
    size = CHUNKS.get(options.density, CHUNK)
    chunks = [numbered[i:i + size] for i in range(0, len(numbered), size)]
    per_chunk = max(2, int(wanted * 1.5 / len(chunks)) + 1)  # a little more: the best ones are kept
    first = 0
    if start_ms is not None:  # the part being watched first (beta12, like the progressive translation)
        first = next((i for i, chunk in enumerate(chunks) if chunk[-1][1].end >= start_ms), 0)
    order = list(range(first, len(chunks))) + list(range(0, first))
    found, sent = [], 0
    covered = None
    done = set()
    if resume:
        found = list(resume.get("cards") or [])
        done = set(i for i in resume.get("done") or [] if 0 <= i < len(chunks))
        for start, end in resume.get("ranges") or []:  # 0.40.2~beta2: parts made for another subtitle, moved
            for i, chunk in enumerate(chunks):
                if start - RANGE_SLACK_MS <= chunk[0][1].start and chunk[-1][1].end <= end + RANGE_SLACK_MS:
                    done.add(i)
        for index in order:  # the time covered without a gap by the parts made before
            if index < first or index not in done:
                break
            covered = (chunks[first][0][1].start, chunks[index][-1][1].end)
        if found and on_chunk is not None and len(done) < len(chunks):
            try:
                on_chunk(select(found, wanted), covered)
            except Exception:
                log.exception("Context Cards: partial cards")
    for step, index in enumerate(order):
        chunk = chunks[index]
        if index in done:
            continue
        if should_stop and should_stop():
            return [], sent
        start = index * size
        before = [plain(c.text) for _, c in numbered[max(0, start - OVERLAP):start]]
        lines = [(i, c.text) for i, c in chunk]
        system, user = build_messages(lines, before, source, target, options, per_chunk, media, synopsis)
        tell("part", index=step, total=len(chunks))
        for attempt in range(MAX_RETRIES + 1):
            try:
                answer = complete(system, user)
                break
            except RateLimitError as err:
                if attempt == MAX_RETRIES or (should_stop and should_stop()):
                    raise
                wait = min(max(err.retry_after or 10 * (attempt + 1), 2), 60)
                tell("busy", seconds=wait)
                sleep(wait)
                if should_stop and should_stop():
                    return [], sent
        sent += len(system) + len(user)
        try:
            new = parse_answer(answer, lines, by_id)
            check_language(new, source, target)
            found.extend(new)
        except ValueError as err:
            log.info("Context Cards: unusable answer for lines %d-%d (%s)", chunk[0][0], chunk[-1][0], err)
        done.add(index)
        if on_part is not None:
            try:
                ranges = [(chunks[i][0][1].start, chunks[i][-1][1].end) for i in sorted(done)]
                on_part(sorted(done), found, ranges)
            except Exception:
                log.exception("Context Cards: parts kept")
        if index >= first:  # the time covered from the first part asked, without a gap
            covered = (chunks[first][0][1].start, chunk[-1][1].end)
        if on_chunk is not None and step < len(order) - 1:
            try:
                on_chunk(select(found, wanted), covered)
            except Exception:
                log.exception("Context Cards: partial cards")
    tell("done", total=len(chunks))
    return select(found, wanted), sent


# -- cache --------------------------------------------------------------------------------------------
def cache_key(cues, source, target, options):
    digest = hashlib.sha1()
    for cue in cues:
        text = plain(cue.text)
        if not text:  # 0.40.2~beta2: no card is ever on an empty line (a pair keeps them, the VO cards do not)
            continue
        digest.update(("%d|%d|%s\n" % (cue.start, cue.end, text)).encode("utf-8"))
    digest.update(("%s|%s|%s" % (source or "", target or "", options.signature())).encode("utf-8"))
    return digest.hexdigest()[:24]


RANGE_SLACK_MS = 2000  # 0.40.2~beta2: a part counts as made when inside the times made for another subtitle
REUSE_SHARE = 0.7  # share of the cards found again in another subtitle for them to be reused (0.39.2~beta2)
REUSE_OFFSET_MS = 120000  # largest shift between two releases of the same video
REUSE_WINDOW_MS = 15000  # a card is placed on a line at most this far from where it was, once shifted


def _phrase(text):
    words = _words(plain(text))
    return " %s " % " ".join(words) if words else ""


def remap(cards, cues, with_shift=False):
    """Cards made for another subtitle of the same video, placed on ``cues`` (0.39.2~beta2, user request: a
    video track instead of a downloaded subtitle, another release... no new AI request).

    Each card is looked for by its quote in the lines (or two lines in a row) of ``cues``; the shift between the
    two subtitles is estimated (median) and the card goes to the line nearest to its shifted time. Returns
    ``(cards, share)``: the cards found again, with the times of their new lines, and the share found."""
    if not cards or not cues:
        return ([], 0.0, 0) if with_shift else ([], 0.0)
    lines = [_phrase(c.text) for c in cues]
    spans = []  # (start, end, phrase) of each line and of each two lines in a row
    for i, cue in enumerate(cues):
        spans.append((cue.start, cue.end, lines[i]))
        if i + 1 < len(cues):
            spans.append((cue.start, cues[i + 1].end, lines[i] + lines[i + 1].lstrip()))

    def candidates(card):
        quote = _phrase(card.quote)
        if not quote:
            return []
        return [(start, end) for start, end, text in spans if quote in text]

    found = [(card, candidates(card)) for card in cards]
    shifts = []
    for card, places in found:
        near = [start - card.start for start, _ in places if abs(start - card.start) <= REUSE_OFFSET_MS]
        if near:
            shifts.append(min(near, key=abs))
    if not shifts:
        return ([], 0.0, 0) if with_shift else ([], 0.0)
    shifts.sort()
    shift = shifts[len(shifts) // 2]
    placed = []
    for card, places in found:
        wanted = card.start + shift
        best = min(places, key=lambda p: abs(p[0] - wanted)) if places else None
        if best is None or abs(best[0] - wanted) > REUSE_WINDOW_MS:
            continue
        placed.append(Card(best[0], best[1], card.quote, card.text, card.kind, card.importance, card.detail))
    placed.sort(key=lambda c: c.start)
    share = len(placed) / float(len(cards))
    return (placed, share, shift) if with_shift else (placed, share)


def video_key(video, source, target, options):
    """The cards of one video in one language, explained in another, with the same content settings."""
    from . import languages

    source = languages.normalize(source) or source if source else ""
    text = "%s|%s|%s|%s" % (video or "", source, target or "", options.signature())
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:24]


class Store(object):
    """Cards kept in the profile folder: watching again costs nothing."""

    def __init__(self, folder, keep=200):
        self.folder = folder
        self.keep = keep

    def _path(self, key):
        return os.path.join(self.folder, key + ".json")

    def get(self, key):
        try:
            with open(self._path(key), encoding="utf-8") as handle:
                data = json.load(handle)
            return [Card.from_dict(c) for c in data.get("cards", [])]
        except (IOError, OSError, ValueError, KeyError, TypeError):
            return None

    INDEX = "videos.idx"  # not ".json": never swept as a card file

    def _index(self):
        try:
            with open(os.path.join(self.folder, self.INDEX), encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (IOError, OSError, ValueError):
            return {}

    def made_for(self, video_key):
        """Keys of the cards already made for other subtitles of this video, the latest first."""
        keys = self._index().get(video_key) or []
        return [k for k in keys if isinstance(k, str)]

    def remember(self, video_key, key, keep_videos=100, keep_keys=5):
        index = self._index()
        keys = [key] + [k for k in index.pop(video_key, []) if k != key]
        index[video_key] = keys[:keep_keys]
        while len(index) > keep_videos:
            index.pop(next(iter(index)))
        try:
            if not os.path.isdir(self.folder):
                os.makedirs(self.folder)
            with open(os.path.join(self.folder, self.INDEX), "w", encoding="utf-8") as handle:
                json.dump(index, handle)
        except (IOError, OSError) as err:
            log.warning("Context Cards: cannot keep the index: %s", err)

    def get_partial(self, key):
        """0.39.2~beta17: ``{"cards", "done", "ranges"}`` of cards not finished (the video stopped), or None."""
        try:
            with open(os.path.join(self.folder, key + ".partial"), encoding="utf-8") as handle:
                data = json.load(handle)
            return {"cards": [Card.from_dict(c) for c in data.get("cards", [])], "done": list(data.get("done", [])),
                    "ranges": [tuple(r) for r in data.get("ranges", [])]}
        except (IOError, OSError, ValueError, KeyError, TypeError):
            return None

    def put_partial(self, key, cards, done, ranges=None):
        try:
            if not os.path.isdir(self.folder):
                os.makedirs(self.folder)
            path = os.path.join(self.folder, key + ".partial")
            with open(path + ".tmp", "w", encoding="utf-8") as handle:
                json.dump({"cards": [c.to_dict() for c in cards], "done": list(done),
                           "ranges": [list(r) for r in ranges or []]}, handle, ensure_ascii=False)
            os.replace(path + ".tmp", path)
        except (IOError, OSError) as err:
            log.warning("Context Cards: cannot keep the parts made: %s", err)

    def put(self, key, cards, engine=""):
        try:
            if not os.path.isdir(self.folder):
                os.makedirs(self.folder)
            with open(self._path(key), "w", encoding="utf-8") as handle:
                json.dump({"engine": engine, "cards": [c.to_dict() for c in cards]}, handle, ensure_ascii=False)
            try:
                os.remove(os.path.join(self.folder, key + ".partial"))  # finished
            except OSError:
                pass
            files = sorted((os.path.join(self.folder, n) for n in os.listdir(self.folder) if n.endswith(".json")),
                           key=os.path.getmtime)
            for old in files[:max(0, len(files) - self.keep)]:
                os.remove(old)
        except (IOError, OSError) as err:
            log.warning("Context Cards: cannot keep the cards: %s", err)


# -- rendering ----------------------------------------------------------------------------------------
DISPLAYS = ("card", "star", "both")


class CardStyle(object):
    """``display`` (0.38.0~beta1): "card" (small card in a corner), "star" (a star at the end of the line, the
    card is read on pause) or "both"."""

    def __init__(self, position="right", size=100, opacity=70, seconds=7, display="card"):
        self.position = "left" if position == "left" else "right"
        self.size = max(50, min(150, int(size or 100)))
        self.opacity = max(0, min(100, int(opacity if opacity is not None else 70)))
        self.seconds = max(3, min(20, int(seconds or 7)))
        self.display = display if display in DISPLAYS else "card"

    @property
    def cards(self):
        return self.display in ("card", "both")

    @property
    def stars(self):
        return self.display in ("star", "both")

    def signature(self):
        return "%s|%d|%d|%d|%s" % (self.position, self.size, self.opacity, self.seconds, self.display)


def schedule(cards, seconds):
    """``[(start, end, card)]``: one card at a time; a card waits for the previous one, and is left out
    when it would come more than 5 seconds after its line."""
    out, free_at = [], 0
    for card in sorted(cards, key=lambda c: c.start):
        start = max(card.start, free_at)
        if start > card.end + 5000:
            continue
        end = start + max(seconds * 1000, card.end - start)
        out.append((start, end, card))
        free_at = end
    return out


# Advance of the characters 32-126 in 1/1000 em of Arial (same widths as Liberation Sans, which libass picks for
# "Arial" on Linux; Kodi's own fallback font, used on Android, is narrower). Accented letters count as their base
# letter. 0.37.0~beta15 (user request): the card box as wide as its text, measured on Kodi 20's rendering.
_WIDTHS = (
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556,
    556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667,
    611, 778, 722, 278, 500, 667, 556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667,
    667, 611, 278, 278, 278, 469, 556, 333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500,
    222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
)
_EM = 1.12  # libass: the font size is the height ascender + descender (Arial: 1.12 em)
_BOLD = 1.078  # the quote is bold (Arial Bold is wider)


def text_width(text, font, bold=False):
    """Width in pixels (PlayResX 1920) of ``text`` at ``font`` size."""
    import unicodedata

    total = 0
    for char in text:
        code = ord(unicodedata.normalize("NFD", char)[0])
        if 32 <= code < 127:
            total += _WIDTHS[code - 32]
        else:
            total += 1000 if _wide(char) else 600  # Chinese, Japanese... are a full em wide (after 0.40.4)
    return total * font / 1000.0 / _EM * (_BOLD if bold else 1.0)


def _wide(char):
    import unicodedata

    return unicodedata.east_asian_width(char) in ("W", "F")


_NO_BREAK_BEFORE = set("\uff0c\u3002\uff1a\uff1b\uff01\uff1f\u3001\uff09\u300d\u300f\u201d\u2019\u300b\u3009"
                       ",.:;!?)")


def _pieces(text):
    """``[(piece, space_before)]``: the words, and each Chinese / Japanese character on its own, since these
    languages write without spaces (after 0.40.4: a Chinese card ran off the screen in one line)."""
    out = []
    for word in text.split():
        start = True
        for run in re.findall(r"[^\s]", word) if any(_wide(c) for c in word) else [word]:
            if not start and out and (run in _NO_BREAK_BEFORE or not (_wide(run) or _wide(out[-1][0][-1]))):
                out[-1] = (out[-1][0] + run, out[-1][1])  # punctuation, or letters inside a word: kept together
            else:
                out.append((run, start))
            start = False
    return out


def wrap_width(text, max_px, font, bold=False):
    """Lines of ``text`` no wider than ``max_px`` (a longer word stays on its own line)."""
    lines, line = [], ""
    for piece, space in _pieces(text):
        candidate = (line + (" " if space and line else "") + piece)
        if line and text_width(candidate, font, bold) > max_px:
            lines.append(line)
            line = piece
        else:
            line = candidate
    if line:
        lines.append(line)
    return lines


def wrap(text, width):
    lines, line = [], ""
    for word in text.split():
        if line and len(line) + 1 + len(word) > width:
            lines.append(line)
            line = word
        else:
            line = (line + " " + word).strip()
    if line:
        lines.append(line)
    return lines


def _escape(text):
    return text.replace("\\", "/").replace("{", "(").replace("}", ")")


STYLE_NAME = "Card"
QUOTE_COLOR = "33CCFF"  # BGR: a warm yellow


def style_line(card_style):
    size = int(round(34 * card_style.size / 100.0))
    return ("Style: %s,Arial,%d,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1"
            % (STYLE_NAME, size))


def events(scheduled, card_style):
    """ASS events of the cards: a box (drawing), a coloured bar, the quote and the explanation."""
    scale = card_style.size / 100.0
    font = int(round(34 * scale))
    line_height = int(round(font * 1.18))
    max_width = int(round(660 * scale))
    pad_x, pad_y, bar = int(round(26 * scale)), int(round(14 * scale)), max(4, int(round(7 * scale)))
    room = max_width - bar - 2 * pad_x
    y = 110  # below Kodi's pause bar (0.37.0, checked in Kodi 20)
    alpha = "%02X" % int(round(255 * (100 - card_style.opacity) / 100.0))
    out = []
    for start, end, card in scheduled:
        quote = wrap_width(_escape(card.quote), room, font, bold=True)[:2]
        text = wrap_width(_escape(card.text), room, font)[:5]
        # beta15 (user request): the box as wide as its longest line, no more.
        used = max([text_width(line, font, True) for line in quote] + [text_width(line, font) for line in text])
        width = min(max_width, bar + 2 * pad_x + int(used + 0.999) + int(round(4 * scale)))
        x = 1920 - 50 - width if card_style.position == "right" else 50
        height = pad_y * 2 + line_height * (len(quote) + len(text))
        times = "%s,%s" % (bilingual.ass_time(start), bilingual.ass_time(end))
        out.append("Dialogue: 5,%s,%s,,0,0,0,,{\\an7\\pos(%d,%d)\\p1\\bord0\\shad0\\1c&H201810&\\1a&H%s&}"
                   "m 0 0 l %d 0 %d %d 0 %d{\\p0}" % (times, STYLE_NAME, x, y, alpha, width, width, height, height))
        out.append("Dialogue: 6,%s,%s,,0,0,0,,{\\an7\\pos(%d,%d)\\p1\\bord0\\shad0\\1c&H%s&}"
                   "m 0 0 l %d 0 %d %d 0 %d{\\p0}" % (times, STYLE_NAME, x, y, QUOTE_COLOR, bar, bar, height, height))
        body = "{\\c&H%s&\\b1}%s{\\c&HFFFFFF&\\b0}\\N%s" % (QUOTE_COLOR, "\\N".join(quote), "\\N".join(text))
        out.append("Dialogue: 7,%s,%s,,0,0,0,,{\\an7\\pos(%d,%d)\\q2\\bord0\\shad0}%s"
                   % (times, STYLE_NAME, x + bar + pad_x, y + pad_y, body))
    return out


STAR_GRACE_MS = 1500  # on pause, the line's card is opened until this long after the marked line ended


def _star(size):
    """An inline ASS drawing of a five-pointed star, ``size`` px high, in the cards' yellow (font independent:
    a "★" character is missing from some fonts)."""
    import math

    outer, inner = size / 2.0, size / 5.0
    points = []
    for i in range(10):
        radius = outer if i % 2 == 0 else inner
        angle = math.pi / 2 + i * math.pi / 5
        points.append((outer + radius * math.cos(angle), outer - radius * math.sin(angle)))
    path = "m %d %d l " % (round(points[0][0]), round(points[0][1])) + \
        " ".join("%d %d" % (round(x), round(y)) for x, y in points[1:])
    return " {\\1c&H%s&\\p1\\pbo%d}%s{\\p0}" % (QUOTE_COLOR, int(size * 0.12), path)


def _ms(ass_time_text):
    h, m, s = ass_time_text.split(":")
    return int(round((int(h) * 3600 + int(m) * 60 + float(s)) * 1000))


def mark_lines(lines, cards, size=44):
    """0.38.0~beta1 (user request): a star at the end of each line that has a card (the card is read on
    pause). Bilingual: the line in the original language gets it."""
    starts = sorted(card.start for card in cards)
    if not starts:
        return lines
    parsed = []
    for i, line in enumerate(lines):
        if not line.startswith("Dialogue:"):
            continue
        fields = line.split(",", 9)
        if len(fields) < 10 or fields[3] == STYLE_NAME:
            continue
        parsed.append((i, _ms(fields[1].strip()), _ms(fields[2].strip()), fields[3], fields))
    with_source = {(a, b) for _, a, b, style_name, _ in parsed if style_name == "Source"}
    star = _star(size)
    for i, start, end, style_name, fields in parsed:
        if not any(start - 200 <= s <= end for s in starts):  # a card starts with its line (or within it)
            continue
        text = fields[9]
        if style_name == "Translation" and (start, end) in with_source:
            continue  # bilingual on two events: the original line gets the star
        marker = "\\N{\\rTranslation}"
        if "{\\rSource}" in text and marker in text:
            text = text.replace(marker, star + marker, 1)  # after the original, before the translation
        else:
            text = text + star
        fields[9] = text
        lines[i] = ",".join(fields)
    return lines


def add_to_ass(ass_text, cards, card_style):
    """The ASS subtitle with the cards added: their style and events (small cards), and / or a star at the end
    of the lines that have one (0.38.0~beta1)."""
    if not cards:
        return ass_text
    lines = ass_text.rstrip("\n").split("\n")
    try:
        styles = lines.index("[Events]")
    except ValueError:
        return ass_text
    if card_style.stars:
        lines = mark_lines(lines, cards, int(round(44 * card_style.size / 100.0)))
    if card_style.cards:
        insert = styles
        while insert > 0 and not lines[insert - 1].strip():
            insert -= 1
        lines.insert(insert, style_line(card_style))
        lines.extend(events(schedule(cards, card_style.seconds), card_style))
    return "\n".join(lines) + "\n"


def single_ass(cues, background=False):
    """One language as an ASS subtitle (the usual subtitle look), to carry the cards."""
    style = bilingual.Style("stacked", translation_size=100, translation_color="white", background=background)
    return bilingual.render_ass(cues, cues, style)


def scene(cards, position_ms, before_ms=45000, after_ms=2000, count=3):
    """The cards of the scene paused at ``position_ms``: the last ones said (at most ``count``)."""
    near = [c for c in cards if position_ms - before_ms <= c.start <= position_ms + after_ms]
    return sorted(near, key=lambda c: c.start)[-count:]


def clock(ms):
    """``12:34`` or ``1:02:03``."""
    seconds = max(0, int(ms // 1000))
    hours, rest = divmod(seconds, 3600)
    return "%d:%02d:%02d" % (hours, rest // 60, rest % 60) if hours else "%d:%02d" % (rest // 60, rest % 60)


def next_after(cards, position_ms):
    """The first card said after ``position_ms`` (None when there is none)."""
    return next((c for c in sorted(cards, key=lambda c: c.start) if c.start > position_ms), None)
