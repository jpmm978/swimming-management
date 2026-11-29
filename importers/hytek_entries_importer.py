from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
import re
from typing import Optional

from core_logic.meet_engine import parse_time_to_ms


@dataclass
class ImportedEntryRow:
    event_num: Optional[int]
    raw_event_code: str
    stroke_code: Optional[str]
    seed_time_str: str
    seed_time_ms: Optional[int]


@dataclass
class ImportedSwimmerRow:
    last_name: str
    first_name: str
    gender: Optional[str]
    birth_date: Optional[date]
    age: Optional[int]
    entries: list[ImportedEntryRow] = field(default_factory=list)


@dataclass
class ParsedHytekEntries:
    format_type: str  # "HY3" or "CL2"
    meet_name: str = ""
    team_code: str = ""
    team_name: str = ""
    swimmers: list[ImportedSwimmerRow] = field(default_factory=list)


def _parse_dob(dob_raw: str) -> Optional[date]:
    cleaned = "".join(ch for ch in dob_raw if ch.isdigit())
    if len(cleaned) != 8:
        return None
    for fmt in ("%m%d%Y", "%Y%m%d"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _parse_seed_flexible(raw_time: str) -> tuple[str, Optional[int]]:
    token = raw_time.strip()
    if not token or token.upper() in {"NT", "NS", "SCR", "DQ"}:
        return "NT", None
    # Strip trailing course letter like 'Y', 'S', 'L'
    if token[-1:].isalpha():
        token = token[:-1].strip()
    if not token:
        return "NT", None

    # HY-TEK sometimes expresses times >= 60s as total seconds like "144.81"
    if ":" not in token:
        try:
            secs = float(token)
            if secs >= 60.0:
                mins = int(secs // 60)
                rem = secs - (mins * 60)
                formatted = f"{mins}:{rem:05.2f}"
                return formatted, parse_time_to_ms(formatted)
        except ValueError:
            pass

    ms = parse_time_to_ms(token)
    return (token if ms is not None else "NT"), ms


def parse_hy3_or_cl2_entries(raw_text: str) -> ParsedHytekEntries:
    lines = [line.rstrip("\r\n") for line in raw_text.splitlines() if line.strip()]
    if not lines:
        return ParsedHytekEntries(format_type="UNKNOWN")

    first = lines[0]
    is_hy3 = first.startswith("A1") or any(line.startswith(("D1", "E1", "C1")) for line in lines)
    fmt = "HY3" if is_hy3 else "CL2"
    parsed = ParsedHytekEntries(format_type=fmt)

    swimmer_index: dict[tuple[str, str, Optional[date]], ImportedSwimmerRow] = {}

    def _get_or_create_swimmer(
        last_name: str,
        first_name: str,
        gender: Optional[str],
        dob: Optional[date],
        age: Optional[int],
    ) -> ImportedSwimmerRow:
        key = (last_name.strip().lower(), first_name.strip().lower(), dob)
        existing = swimmer_index.get(key)
        if existing is not None:
            if not existing.gender and gender:
                existing.gender = gender
            if existing.age is None and age is not None:
                existing.age = age
            return existing
        row = ImportedSwimmerRow(
            last_name=last_name.strip(),
            first_name=first_name.strip(),
            gender=gender,
            birth_date=dob,
            age=age,
        )
        swimmer_index[key] = row
        parsed.swimmers.append(row)
        return row

    if fmt == "CL2":
        for line in lines:
            rec = line[:3] if len(line) >= 3 else line[:2]
            if line.startswith("B1"):
                parsed.meet_name = line[11:61].strip()
            elif line.startswith("C1"):
                c_body = line[10:].strip()
                if "!" in c_body:
                    code_part, rest = c_body.split("!", 1)
                    parsed.team_code = code_part.strip()[:6].upper()
                    parsed.team_name = rest.split("  ")[0].strip()
                else:
                    tokens = c_body.split()
                    if tokens:
                        parsed.team_code = tokens[0][:6].upper()
                        parsed.team_name = " ".join(tokens[1:4]).strip()
            elif line.startswith("D0"):
                # Typical D01 layout: name at 11..40, DOB 8 digits, gender F/M, event/time trailing
                name_part = line[11:40].strip()
                if "," in name_part:
                    last_n, first_n = [p.strip() for p in name_part.split(",", 1)]
                else:
                    parts = name_part.split()
                    last_n = parts[0] if parts else "Unknown"
                    first_n = " ".join(parts[1:]) if len(parts) > 1 else ""

                tail = line[40:]
                dob_match = re.search(r"(\d{8})", tail)
                dob = _parse_dob(dob_match.group(1)) if dob_match else None

                gen_match = re.search(r"\b([FM])[FM]?\b", tail)
                gender = gen_match.group(1) if gen_match else None

                age: Optional[int] = None
                if dob_match:
                    after_dob = tail[dob_match.end() :]
                    age_m = re.match(r"\s*(\d{1,2})", after_dob)
                    if age_m:
                        age = int(age_m.group(1))

                # Event number + time near the right side of the record (before trailing 'Nxx')
                core_tail = re.sub(r"N\d{2}\s*$", "", tail).strip()
                time_match = re.search(r"(\d{1,2}:\d{2}\.\d{2}|\d{1,3}\.\d{2})[YSL]?", core_tail)
                seed_str, seed_ms = _parse_seed_flexible(time_match.group(0) if time_match else "NT")

                prefix_nums = re.findall(r"\b(\d{1,3})\b", core_tail[: time_match.start()] if time_match else core_tail)
                ev_num = int(prefix_nums[-1]) if prefix_nums else None
                raw_ev = f"EV{ev_num}" if ev_num is not None else "ENTRY"

                sw = _get_or_create_swimmer(last_n, first_n, gender, dob, age)
                sw.entries.append(
                    ImportedEntryRow(
                        event_num=ev_num,
                        raw_event_code=raw_ev,
                        stroke_code=None,
                        seed_time_str=seed_str,
                        seed_time_ms=seed_ms,
                    )
                )

    else:
        for line in lines:
            if line.startswith("B1"):
                parsed.meet_name = line[2:45].strip()
            elif line.startswith("C1"):
                c_body = line[2:].strip()
                if "!" in c_body:
                    code_part, rest = c_body.split("!", 1)
                    parsed.team_code = code_part.strip()[:6].upper()
                    parsed.team_name = rest.split("  ")[0].strip()
                else:
                    tokens = c_body.split()
                    if tokens:
                        parsed.team_code = tokens[0][:6].upper()
                        parsed.team_name = " ".join(tokens[1:4]).strip()
            elif line.startswith("D1"):
                # D1<Gender> <ID><LastName(20)><FirstName(20)>...<DOB(8)> <Age(2)>
                gender = line[2:3].strip() or None
                last_n = line[8:28].strip()
                first_n = line[28:48].strip()
                dob_match = re.search(r"(\d{8})", line[48:])
                dob = _parse_dob(dob_match.group(1)) if dob_match else None
                age: Optional[int] = None
                if dob_match:
                    age_m = re.match(r"\s*(\d{1,2})", line[48 + dob_match.end() :])
                    if age_m:
                        age = int(age_m.group(1))
                _get_or_create_swimmer(last_n, first_n, gender, dob, age)
            elif line.startswith("E1"):
                # E1<Gender> <ID><LastName(5)><Gender2><EventDist(3)><Stroke(1)>...<EvNum(3)>...<Time>
                gender = line[2:3].strip() or None
                last_prefix = line[8:13].strip().lower()
                ev_dist_stroke = line[15:19].strip()
                stroke_code = ev_dist_stroke[-1:] if ev_dist_stroke and ev_dist_stroke[-1:].isalpha() else None

                after_dist = line[19:]
                nums = [int(n) for n in re.findall(r"\b(\d{1,3})\b", after_dist[:22])]
                ev_num = nums[-1] if nums else None

                core_e1 = re.sub(r"\s+\d{2}\s*$", "", after_dist)
                time_match = re.search(r"(\d{1,3}\.\d{2}|\d{1,2}:\d{2}\.\d{2})[YSL]?", core_e1)
                seed_str, seed_ms = _parse_seed_flexible(time_match.group(0) if time_match else "NT")

                matching_swimmers = [
                    s for s in parsed.swimmers if s.last_name.lower().startswith(last_prefix)
                ]
                target_sw = matching_swimmers[-1] if matching_swimmers else _get_or_create_swimmer(
                    last_prefix.title(), "", gender, None, None
                )
                target_sw.entries.append(
                    ImportedEntryRow(
                        event_num=ev_num,
                        raw_event_code=ev_dist_stroke or (f"EV{ev_num}" if ev_num else "ENTRY"),
                        stroke_code=stroke_code,
                        seed_time_str=seed_str,
                        seed_time_ms=seed_ms,
                    )
                )

    return parsed
