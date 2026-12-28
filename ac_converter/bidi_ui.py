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


_OPEN_TO_CLOSE: dict[str, str] = {
    "(": ")",
    "[": "]",
    "{": "}",
    "<": ">",
    "«": "»",
}
_CLOSE_TO_OPEN: dict[str, str] = {v: k for k, v in _OPEN_TO_CLOSE.items()}


def _initial_bidi_type(ch: str) -> str:
    """Classify a character into 'R' (RTL letter), 'L' (LTR letter), 'NUM' (digit), or 'N' (neutral)."""
    bd = unicodedata.bidirectional(ch)
    if bd in ("AL", "R"):
        return "R"
    if bd == "L":
        return "L"
    if bd in ("EN", "AN"):
        return "NUM"
    return "N"


def _resolve_paired_brackets(shaped_line: str, types: list[str], base_dir: str) -> None:
    """
    Resolve matched bracket pairs `( ... )`, `[ ... ]`, `« ... »` (UAX #9 Rule N0)
    so paired brackets enclosing RTL phrases stay balanced and mirror together.
    """
    stack: list[tuple[str, int]] = []
    pairs: list[tuple[int, int]] = []
    for idx, ch in enumerate(shaped_line):
        if types[idx] != "N":
            continue
        if ch in _OPEN_TO_CLOSE:
            if len(stack) < 63:
                stack.append((_OPEN_TO_CLOSE[ch], idx))
        elif ch in _CLOSE_TO_OPEN:
            for s_pos in range(len(stack) - 1, -1, -1):
                if stack[s_pos][0] == ch:
                    open_idx = stack[s_pos][1]
                    del stack[s_pos:]
                    pairs.append((open_idx, idx))
                    break

    pairs.sort(key=lambda p: p[0])

    def _effective_strong(t: str, prev_strong: str) -> str:
        if t in ("R", "L"):
            return t
        if t == "NUM":
            return "R" if prev_strong == "R" else "L"
        return ""

    for open_idx, close_idx in pairs:
        prev_strong = base_dir
        for k in range(open_idx - 1, -1, -1):
            st = _effective_strong(types[k], base_dir)
            if st:
                prev_strong = st
                break

        has_r = False
        has_l = False
        run_ctx = prev_strong
        for k in range(open_idx + 1, close_idx):
            st = _effective_strong(types[k], run_ctx)
            if st == "R":
                has_r = True
                run_ctx = "R"
            elif st == "L":
                has_l = True
                run_ctx = "L"

        if not has_r and not has_l:
            continue

        e_dir = base_dir
        o_dir = "L" if e_dir == "R" else "R"
        has_e = has_r if e_dir == "R" else has_l
        has_o = has_l if e_dir == "R" else has_r

        if has_e and not has_o:
            resolved = e_dir
        elif has_o and not has_e:
            resolved = o_dir if prev_strong == o_dir else o_dir if base_dir == "L" else e_dir
        else:
            resolved = prev_strong

        types[open_idx] = resolved
        types[close_idx] = resolved


def _reorder_line_visual(shaped_line: str) -> str:
    """
    Reorder a single line from logical order to left-to-right visual order using
    2-level UAX #9 BiDi levels (0, 1, 2) + paired bracket resolution.

    Correctly keeps multi-word numbered Persian phrases (e.g. `جلسه ۲ فیزیک ۱` or
    `کلاس (گروه ۱)`) in right-to-left word order even when embedded inside English
    log/status lines, while keeping multi-digit numbers left-to-right.
    """
    if not shaped_line or not has_rtl_chars(shaped_line):
        return shaped_line

    # 1. Paragraph base direction from first strong character (UAX #9 P2/P3)
    base_dir = "L"
    for ch in shaped_line:
        bd = unicodedata.bidirectional(ch)
        if bd in ("AL", "R"):
            base_dir = "R"
            break
        if bd == "L":
            base_dir = "L"
            break

    n = len(shaped_line)
    types = [_initial_bidi_type(ch) for ch in shaped_line]

    # 2. Keep numeric separators (12.5, 1403/09/12, 00:10:00) attached to numbers (UAX #9 W4)
    for idx in range(1, n - 1):
        if (
            types[idx] == "N"
            and shaped_line[idx] in (".", ",", "/", ":")
            and types[idx - 1] == "NUM"
            and types[idx + 1] == "NUM"
        ):
            types[idx] = "NUM"

    # 3. Resolve matched brackets (UAX #9 N0)
    _resolve_paired_brackets(shaped_line, types, base_dir)

    # 4. Tag each NUM as 'R_NUM' (number inside RTL context -> level 2) or 'L_NUM' (level 0 in LTR, 2 in RTL)
    last_strong = base_dir
    for idx in range(n):
        if types[idx] in ("R", "L"):
            last_strong = types[idx]
        elif types[idx] == "NUM":
            types[idx] = "R_NUM" if (last_strong == "R" or base_dir == "R") else "L_NUM"

    # 5. Resolve remaining neutrals between directional runs (UAX #9 N1/N2: R_NUM acts as R!)
    def _neutral_side_dir(t: str) -> str:
        if t in ("R", "R_NUM"):
            return "R"
        return "L"

    i = 0
    while i < n:
        if types[i] != "N":
            i += 1
            continue
        j = i
        while j < n and types[j] == "N":
            j += 1
        prev_dir = _neutral_side_dir(types[i - 1]) if i > 0 else base_dir
        next_dir = _neutral_side_dir(types[j]) if j < n else base_dir
        resolved = prev_dir if prev_dir == next_dir else base_dir
        for k in range(i, j):
            types[k] = resolved
        i = j

    # 6. Assign embedding levels (UAX #9 I1/I2)
    levels: list[int] = []
    if base_dir == "R":
        for t in types:
            levels.append(1 if t == "R" else 2)
    else:
        for t in types:
            if t == "R":
                levels.append(1)
            elif t == "R_NUM":
                levels.append(2)
            else:
                levels.append(0)

    # 7. Mirror brackets at odd embedding level (UAX #9 L4) and reverse runs from max_level..1 (UAX #9 L2)
    chars = [
        _MIRROR_PAIRS.get(ch, ch) if (levels[idx] % 2 == 1) else ch
        for idx, ch in enumerate(shaped_line)
    ]
    max_lvl = max(levels, default=0)
    for lvl in range(max_lvl, 0, -1):
        idx = 0
        while idx < n:
            if levels[idx] < lvl:
                idx += 1
                continue
            end = idx + 1
            while end < n and levels[end] >= lvl:
                end += 1
            chars[idx:end] = reversed(chars[idx:end])
            idx = end

    return "".join(chars)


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
