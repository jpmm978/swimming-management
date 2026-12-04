from typing import Dict, Optional


def parse_time_to_ms(time_str: str) -> Optional[int]:
    """Converts '1:02.45' or '24.89' into milliseconds (e.g. 62450). Returns None if blank/invalid."""
    if not time_str:
        return None
    s = time_str.strip()
    if not s or s.upper() in {"NT", "NS", "SCR", "DQ", "EXH"}:
        return None
    try:
        if ":" in s:
            mins, secs = s.split(":", 1)
            return int(round((int(mins) * 60 + float(secs)) * 1000))
        return int(round(float(s) * 1000))
    except ValueError:
        return None


def format_ms_to_time(ms: Optional[int]) -> str:
    """Formats milliseconds to swim timing display ('1:02.45' or '24.89')."""
    if ms is None:
        return "—"
    total_sec = ms / 1000.0
    mins = int(total_sec // 60)
    secs = total_sec - (mins * 60)
    return f"{mins}:{secs:05.2f}" if mins > 0 else f"{secs:.2f}"


def get_miaa_qualifying_badge(
    final_ms: Optional[int],
    is_dq: bool,
    is_exhibition: bool,
    cuts: Optional[Dict[str, Optional[int]]],
) -> str:
    """
    Returns an HTML pill ONLY when a valid, non-DQ, non-exhibition swim
    achieves a Sectional or State cut (in milliseconds).
    Expected `cuts` keys: 'state_d1', 'state_d2', 'sectional'
    """
    if final_ms is None or is_dq or is_exhibition or not cuts:
        return ""

    state_d1 = cuts.get("state_d1")
    state_d2 = cuts.get("state_d2")
    sectional = cuts.get("sectional")

    if state_d1 is not None and final_ms <= state_d1:
        return '<span class="sc-badge" style="background:#DBEAFE;color:#1E40AF;border:1px solid #93C5FD;">★ MIAA State D1</span>'
    if state_d2 is not None and final_ms <= state_d2:
        return '<span class="sc-badge" style="background:#E0E7FF;color:#3730A3;border:1px solid #A5B4FC;">★ MIAA State D2</span>'
    if sectional is not None and final_ms <= sectional:
        return '<span class="sc-badge" style="background:#DCFCE7;color:#15803D;border:1px solid #86EFAC;">✓ MIAA Sectional</span>'
    return ""
