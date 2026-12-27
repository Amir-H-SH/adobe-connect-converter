"""Lightweight Persian/Arabic contextual shaper and BiDi visual helper for Linux Tkinter."""

from __future__ import annotations

import sys
import unicodedata

# Presentation Forms mapping: char -> (isolated, final, initial, medial)
# None for initial/medial means the letter is right-joining only (does not connect to the next letter).
_FORMS: dict[str, tuple[str, str, str | None, str | None]] = {
    "\u0621": ("\uFE80", "\uFE80", None, None),          # HAMZA ء
    "\u0622": ("\uFE81", "\uFE82", None, None),          # ALEF WITH MADDA آ
    "\u0623": ("\uFE83", "\uFE84", None, None),          # ALEF WITH HAMZA ABOVE أ
    "\u0624": ("\uFE85", "\uFE86", None, None),          # WAW WITH HAMZA ؤ
    "\u0625": ("\uFE87", "\uFE88", None, None),          # ALEF WITH HAMZA BELOW إ
    "\u0626": ("\uFE89", "\uFE8A", "\uFE8B", "\uFE8C"),  # YEH WITH HAMZA ئ
    "\u0627": ("\uFE8D", "\uFE8E", None, None),          # ALEF ا
    "\u0628": ("\uFE8F", "\uFE90", "\uFE91", "\uFE92"),  # BEH ب
    "\u0629": ("\uFE93", "\uFE94", None, None),          # TEH MARBUTA ة
    "\u062A": ("\uFE95", "\uFE96", "\uFE97", "\uFE98"),  # TEH ت
    "\u062B": ("\uFE99", "\uFE9A", "\uFE9B", "\uFE9C"),  # THEH ث
    "\u062C": ("\uFE9D", "\uFE9E", "\uFE9F", "\uFEA0"),  # JEEM ج
    "\u062D": ("\uFEA1", "\uFEA2", "\uFEA3", "\uFEA4"),  # HAH ح
    "\u062E": ("\uFEA5", "\uFEA6", "\uFEA7", "\uFEA8"),  # KHAH خ
    "\u062F": ("\uFEA9", "\uFEAA", None, None),          # DAL د
    "\u0630": ("\uFEAB", "\uFEAC", None, None),          # THAL ذ
    "\u0631": ("\uFEAD", "\uFEAE", None, None),          # REH ر
    "\u0632": ("\uFEAF", "\uFEB0", None, None),          # ZAIN ز
    "\u0633": ("\uFEB1", "\uFEB2", "\uFEB3", "\uFEB4"),  # SEEN س
    "\u0634": ("\uFEB5", "\uFEB6", "\uFEB7", "\uFEB8"),  # SHEEN ش
    "\u0635": ("\uFEB9", "\uFEBA", "\uFEBB", "\uFEBC"),  # SAD ص
    "\u0636": ("\uFEBD", "\uFEBE", "\uFEBF", "\uFEC0"),  # DAD ض
    "\u0637": ("\uFEC1", "\uFEC2", "\uFEC3", "\uFEC4"),  # TAH ط
    "\u0638": ("\uFEC5", "\uFEC6", "\uFEC7", "\uFEC8"),  # ZAH ظ
    "\u0639": ("\uFEC9", "\uFECA", "\uFECB", "\uFECC"),  # AIN ع
    "\u063A": ("\uFECD", "\uFECE", "\uFECF", "\uFED0"),  # GHAIN غ
    "\u0640": ("\u0640", "\u0640", "\u0640", "\u0640"),  # TATWEEL ـ
    "\u0641": ("\uFED1", "\uFED2", "\uFED3", "\uFED4"),  # FEH ف
    "\u0642": ("\uFED5", "\uFED6", "\uFED7", "\uFED8"),  # QAF ق
    "\u0643": ("\uFED9", "\uFEDA", "\uFEDB", "\uFEDC"),  # ARABIC KAF ك
    "\u0644": ("\uFEDD", "\uFEDE", "\uFEDF", "\uFEE0"),  # LAM ل
    "\u0645": ("\uFEE1", "\uFEE2", "\uFEE3", "\uFEE4"),  # MEEM م
    "\u0646": ("\uFEE5", "\uFEE6", "\uFEE7", "\uFEE8"),  # NOON ن
    "\u0647": ("\uFEE9", "\uFEEA", "\uFEEB", "\uFEEC"),  # HEH ه
    "\u0648": ("\uFEED", "\uFEEE", None, None),          # WAW و
    "\u0649": ("\uFEEF", "\uFEF0", None, None),          # ALEF MAKSURA ى
    "\u064A": ("\uFEF1", "\uFEF2", "\uFEF3", "\uFEF4"),  # ARABIC YEH ي
    # Persian-specific letters
    "\u067E": ("\uFB56", "\uFB57", "\uFB58", "\uFB59"),  # PEH پ
    "\u0686": ("\uFB7A", "\uFB7B", "\uFB7C", "\uFB7D"),  # TCHEH چ
    "\u0698": ("\uFB8A", "\uFB8B", None, None),          # JEH ژ
    "\u06A9": ("\uFB8E", "\uFB8F", "\uFB90", "\uFB91"),  # KEHEH ک
    "\u06AF": ("\uFB92", "\uFB93", "\uFB94", "\uFB95"),  # GAF گ
    "\u06CC": ("\uFBFC", "\uFBFD", "\uFBFE", "\uFBFF"),  # FARSI YEH ی
    "\u06C0": ("\uFBA4", "\uFBA5", None, None),          # HEH WITH YEH ABOVE ۀ
}

# Lam + Alef ligatures: alef_char -> (isolated, final)
_LAM_ALEF: dict[str, tuple[str, str]] = {
    "\u0622": ("\uFEF5", "\uFEF6"),  # لآ
    "\u0623": ("\uFEF7", "\uFEF8"),  # لأ
    "\u0625": ("\uFEF9", "\uFEFA"),  # لإ
    "\u0627": ("\uFEFB", "\uFEFC"),  # لا
}

_MIRROR_PAIRS: dict[str, str] = {
    "(": ")",
    ")": "(",
    "[": "]",
    "]": "[",
    "{": "}",
    "}": "{",
    "<": ">",
    ">": "<",
    "«": "»",
    "»": "«",
}

_ZWNJ = "\u200C"
_ZWJ = "\u200D"


def _is_tashkeel(ch: str) -> bool:
    code = ord(ch)
    return (0x064B <= code <= 0x065F) or code == 0x0670


def has_rtl_chars(text: str) -> bool:
    """Return True if `text` contains any Arabic/Persian/Hebrew RTL characters."""
    for ch in text:
        bd = unicodedata.bidirectional(ch)
        if bd in ("AL", "R"):
            return True
    return False


def _connects_next(ch: str) -> bool:
    if ch == _ZWJ:
        return True
    entry = _FORMS.get(ch)
    return entry is not None and entry[2] is not None


def _connects_prev(ch: str) -> bool:
    if ch == _ZWJ:
        return True
    return ch in _FORMS


def reshape_persian_arabic(text: str) -> str:
    """Apply Arabic/Persian contextual letter joining and Lam-Alef ligatures."""
    if not text:
        return text

    # Pre-merge Lam + Alef sequences (ignoring intervening combining marks)
    tokens: list[tuple[str, str]] = []  # (logical_char, optional_ligature_alef)
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\u0644" and i + 1 < n:
            j = i + 1
            while j < n and _is_tashkeel(text[j]):
                j += 1
            if j < n and text[j] in _LAM_ALEF:
                tokens.append(("\u0644", text[j]))
                i = j + 1
                continue
        tokens.append((ch, ""))
        i += 1

    out: list[str] = []
    m = len(tokens)
    for idx, (ch, lig_alef) in enumerate(tokens):
        if _is_tashkeel(ch) or ch in (_ZWNJ, _ZWJ):
            continue

        # Look backward past combining marks for previous letter
        prev_ch = ""
        k = idx - 1
        while k >= 0 and _is_tashkeel(tokens[k][0]):
            k -= 1
        if k >= 0:
            # A previous Lam-Alef ligature behaves like Alef (does not connect forward)
            prev_ch = tokens[k][1] if tokens[k][1] else tokens[k][0]

        # Look forward past combining marks for next letter
        next_ch = ""
        k = idx + 1
        while k < m and _is_tashkeel(tokens[k][0]):
            k += 1
        if k < m:
            next_ch = tokens[k][0]

        join_prev = _connects_next(prev_ch)
        if lig_alef:
            iso, fin = _LAM_ALEF[lig_alef]
            out.append(fin if join_prev else iso)
            continue

        entry = _FORMS.get(ch)
        if entry is None:
            out.append(ch)
            continue

        iso, fin, ini, med = entry
        join_next = (ini is not None) and _connects_prev(next_ch)

        if join_prev and join_next and med is not None:
            out.append(med)
        elif join_prev:
            out.append(fin)
        elif join_next and ini is not None:
            out.append(ini)
        else:
            out.append(iso)

    return "".join(out)


def _char_dir_class(ch: str) -> str:
    """Classify a character as 'R' (RTL), 'L' (LTR/digits), or 'N' (neutral/space/punct)."""
    bd = unicodedata.bidirectional(ch)
    if bd in ("AL", "R"):
        return "R"
    if bd in ("L", "EN", "AN"):
        return "L"
    return "N"


def _reverse_rtl_run(run_text: str) -> str:
    return "".join(_MIRROR_PAIRS.get(ch, ch) for ch in reversed(run_text))


def _reorder_line_visual(shaped_line: str) -> str:
    """Reorder a single line from logical order to left-to-right visual order."""
    if not shaped_line or not has_rtl_chars(shaped_line):
        return shaped_line

    # Determine paragraph base direction from first strong character
    base_dir = "L"
    for ch in shaped_line:
        bd = unicodedata.bidirectional(ch)
        if bd in ("AL", "R"):
            base_dir = "R"
            break
        if bd == "L":
            base_dir = "L"
            break

    # Resolve neutral characters between two matching strong characters (e.g. spaces inside Persian phrases)
    classes = [_char_dir_class(ch) for ch in shaped_line]
    n = len(classes)
    i = 0
    while i < n:
        if classes[i] != "N":
            i += 1
            continue
        j = i
        while j < n and classes[j] == "N":
            j += 1
        prev_strong = classes[i - 1] if i > 0 else base_dir
        next_strong = classes[j] if j < n else base_dir
        resolved = prev_strong if prev_strong == next_strong else base_dir
        for k in range(i, j):
            classes[k] = resolved
        i = j

    # Group consecutive characters with the same resolved direction into runs
    runs: list[tuple[str, str]] = []
    start = 0
    for idx in range(1, n):
        if classes[idx] != classes[start]:
            runs.append((classes[start], shaped_line[start:idx]))
            start = idx
    runs.append((classes[start], shaped_line[start:]))

    if base_dir == "R":
        visual_parts = [
            _reverse_rtl_run(txt) if d == "R" else txt
            for d, txt in reversed(runs)
        ]
    else:
        visual_parts = [
            _reverse_rtl_run(txt) if d == "R" else txt
            for d, txt in runs
        ]

    return "".join(visual_parts)


def format_ui_text(text: str, *, force: bool = False) -> str:
    """
    Prepare Persian/Arabic text for display-only Tk widgets (Treeview, Log, Status).
    On Windows/macOS, native text shaping handles RTL automatically so `text` is returned
    as-is. On Linux (X11 Tk), reshapes letters and reorders BiDi runs visually.
    """
    if not text:
        return text
    if not force and not sys.platform.startswith("linux"):
        return text
    if not has_rtl_chars(text):
        return text

    lines = text.split("\n")
    return "\n".join(_reorder_line_visual(reshape_persian_arabic(line)) for line in lines)
