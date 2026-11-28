# -*- coding: utf-8 -*-
"""Bilingual subtitles: original and translation shown together.

Rendered as an ASS file (Kodi 21 displays ASS styles with libass), which
allows choosing, for each language, its position, size, colour and style.

Layouts (``swap`` exchanges the places of the two languages in each of them):
- ``stacked``: both in one block, the original above the translation;
- ``split``: the original at the top of the screen, the translation at the bottom;
- ``side_by_side``: the screen is cut in two by an imaginary vertical line, the
  original is centred in the left half and the translation in the right half.
Each place has its own height (percent of the picture height, from the nearest
edge); ``stack_spacing`` adds space between the two languages of the block.
"""
import re

from .subtitle import parse_srt

# name -> RGB
COLORS = {
    "white": "FFFFFF",
    "yellow": "FFFF00",
    "light_yellow": "FFF2A1",
    "grey": "C8C8C8",
    "cyan": "80E5FF",
    "green": "9CF59C",
    "orange": "FFB347",
    "pink": "FFA6D9",
}
LAYOUTS = ("stacked", "split", "side_by_side")
# Layouts of versions <= 0.8: "source_above" is stacked, "source_below" stacked and swapped.
OLD_LAYOUTS = {"source_above": ("stacked", False), "source_below": ("stacked", True)}
BASE_SIZE = 64  # font size of normal subtitles for PlayResY 1080
WIDTH, HEIGHT = 1920, 1080
SIDE_MARGIN = 60  # left/right margins of full-width text
SIDE_EDGE, SIDE_GAP = 40, 40  # side by side: margin at the picture edge / on each side of the centre line


def _pct(value, default=5, maximum=45):
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = default
    return min(max(value, 0), maximum)


class Style(object):
    def __init__(self, layout="stacked", translation_size=100, source_size=75,
                 translation_color="white", source_color="light_yellow", source_italic=True, background=False,
                 swap=False, stack_position=5, stack_spacing=0, split_top=5, split_bottom=5,
                 side_left=5, side_right=5, side_linked=True):
        layout, old_swap = OLD_LAYOUTS.get(layout, (layout, False))
        self.layout = layout if layout in LAYOUTS else "stacked"
        self.swap = bool(swap) != old_swap
        self.translation_size = int(translation_size)
        self.source_size = int(source_size)
        self.translation_color = translation_color
        self.source_color = source_color
        self.source_italic = bool(source_italic)
        self.background = bool(background)
        self.stack_position = _pct(stack_position)
        try:
            self.stack_spacing = max(0, min(200, int(stack_spacing)))  # pixels of a 1080p picture
        except (TypeError, ValueError):
            self.stack_spacing = 0
        self.split_top = _pct(split_top)
        self.split_bottom = _pct(split_bottom)
        self.side_left = _pct(side_left)
        self.side_right = self.side_left if side_linked else _pct(side_right)

    def signature(self):
        return "|".join(str(v) for v in (
            self.layout, self.swap, self.translation_size, self.source_size, self.translation_color,
            self.source_color, self.source_italic, self.background, self.stack_position, self.stack_spacing,
            self.split_top, self.split_bottom, self.side_left, self.side_right))

    def places(self):
        """``{"Source"|"Translation": (alignment, margin_l, margin_r, margin_v)}`` and the top/left one first.

        Alignment 2 = bottom centre (margin_v from the bottom), 8 = top centre.
        """
        first, second = ("Translation", "Source") if self.swap else ("Source", "Translation")
        if self.layout == "split":  # first at the top
            return {first: (8, SIDE_MARGIN, SIDE_MARGIN, _px(self.split_top)),
                    second: (2, SIDE_MARGIN, SIDE_MARGIN, _px(self.split_bottom))}
        if self.layout == "side_by_side":  # first on the left
            half = WIDTH // 2
            return {first: (2, SIDE_EDGE, half + SIDE_GAP, _px(self.side_left)),
                    second: (2, half + SIDE_GAP, SIDE_EDGE, _px(self.side_right))}
        place = (2, SIDE_MARGIN, SIDE_MARGIN, _px(self.stack_position))
        return {first: place, second: place}

    def order(self):
        return ("Translation", "Source") if self.swap else ("Source", "Translation")


def _px(percent):
    return int(round(HEIGHT * percent / 100.0))


def ass_color(name, alpha="00"):
    """``white`` or ``FFFFFF`` -> ``&H00FFFFFF`` (ASS colours are AABBGGRR)."""
    rgb = COLORS.get(name, name if re.match(r"^[0-9A-Fa-f]{6}$", str(name)) else "FFFFFF").upper()
    return "&H%s%s%s%s" % (alpha, rgb[4:6], rgb[2:4], rgb[0:2])


def ass_time(ms):
    cs = max(0, int(ms)) // 10
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return "%d:%02d:%02d.%02d" % (h, m, s, cs)


_TAGS = (
    (re.compile(r"<i>", re.I), r"{\\i1}"), (re.compile(r"</i>", re.I), r"{\\i0}"),
    (re.compile(r"<b>", re.I), r"{\\b1}"), (re.compile(r"</b>", re.I), r"{\\b0}"),
    (re.compile(r"<u>", re.I), r"{\\u1}"), (re.compile(r"</u>", re.I), r"{\\u0}"),
)


def to_ass_text(text):
    """SRT text -> ASS text (italic/bold kept, colours and positions dropped)."""
    text = re.sub(r"</?font[^>]*>", "", text, flags=re.I)
    text = re.sub(r"\{\\an?\d\}", "", text)
    for regex, replacement in _TAGS:
        text = regex.sub(replacement, text)
    text = re.sub(r"<[^>]+>", "", text)
    return text.strip().replace("\n", "\\N")


def _style_line(name, size_pct, color, italic, place, background):
    alignment, margin_l, margin_r, margin_v = place
    size = max(10, int(round(BASE_SIZE * size_pct / 100.0)))
    # With BorderStyle 3 the box uses the outline colour: 0x80 alpha = semi-transparent.
    border_style, outline, shadow, outline_color = (3, 6, 0, "&H80000000") if background else (1, 3, 1, "&H00000000")
    return ("Style: %s,Arial,%d,%s,&H000000FF,%s,&H80000000,0,%d,0,0,100,100,0,0,%d,%d,%d,%d,%d,%d,%d,1"
            % (name, size, ass_color(color), outline_color, -1 if italic else 0, border_style, outline, shadow,
               alignment, margin_l, margin_r, margin_v))


def render_ass(source_cues, translated_cues, style):
    """ASS text with both languages; cues must correspond one to one."""
    places = style.places()
    # Side by side: both languages at the same size, the translation's ("Original size" is not used).
    source_size = style.translation_size if style.layout == "side_by_side" else style.source_size
    lines = [
        "[Script Info]",
        "; Generated by Opensubtitles and more",
        "ScriptType: v4.00+",
        "PlayResX: %d" % WIDTH,
        "PlayResY: %d" % HEIGHT,
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, "
        "Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding",
        _style_line("Translation", style.translation_size, style.translation_color, False,
                    places["Translation"], style.background),
        _style_line("Source", source_size, style.source_color, style.source_italic,
                    places["Source"], style.background),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    # A blank line of font size N adds N/2 pixels (libass): spacing S needs size 2*S.
    separator = "{\\fs%d}\\N\\N" % (2 * style.stack_spacing) if style.stack_spacing else "\\N"
    for source, translated in zip(source_cues, translated_cues):
        start, end = ass_time(translated.start), ass_time(translated.end)
        texts = {"Translation": to_ass_text(translated.text), "Source": to_ass_text(source.text)}
        same = " ".join(texts["Source"].split()) == " ".join(texts["Translation"].split())
        if same or not texts["Source"]:
            # Not translated yet (progressive mode) or nothing to show: once, across the whole width.
            margins = "%d,%d,0" % (SIDE_MARGIN, SIDE_MARGIN) if style.layout == "side_by_side" else "0,0,0"
            lines.append("Dialogue: 0,%s,%s,Translation,,%s,,%s" % (start, end, margins, texts["Translation"]))
        elif style.layout == "stacked":
            first, second = style.order()
            lines.append("Dialogue: 0,%s,%s,Translation,,0,0,0,,{\\r%s}%s%s{\\r%s}%s"
                         % (start, end, first, texts[first], separator, second, texts[second]))
        else:
            for name in ("Translation", "Source"):
                lines.append("Dialogue: 0,%s,%s,%s,,0,0,0,,%s" % (start, end, name, texts[name]))
    return "\n".join(lines) + "\n"


def render_from_srt(source_cues, translated_srt, style):
    return render_ass(source_cues, parse_srt(translated_srt), style)
