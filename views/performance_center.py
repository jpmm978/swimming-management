from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import html
import re

import pandas as pd
from sqlalchemy import select
import streamlit as st

from core_logic.meet_engine import EVENT_BY_CODE, MIAA_STANDARD_EVENTS, format_time_ms, parse_time_to_ms
from core_logic.performance_engine import (
    VerifiedSwimMark,
    compute_athlete_bests,
    evaluate_qualifying_standards,
)
from db.repository import COACH_ROLES, SwimRepository
from db.schema import (
    Athlete,
    CourseType,
    Entry,
    Meet,
    OfficialResult,
    Organization,
    QualifyingStandard,
    QualifyingStandardSet,
    ResultState,
    Season,
    Team,
    User,
    VerifiedTeamRecord,
)

# 2026-27 MIAA Winter Qualifying Standards (North, South, C.West, Div I, Div II)
# Values keyed by MIAA event_number: (north, south, c_west, div_1, div_2)
MIAA_2026_27_BOYS_CUTS: dict[int, tuple[str, str, str, str, str]] = {
    1: ("1:52.61", "1:52.99", "1:59.59", "1:47.47", "1:49.80"),   # 200 Medley Relay
    3: ("1:57.99", "1:59.52", "2:05.99", "1:54.61", "1:56.97"),   # 200 Freestyle
    5: ("2:13.43", "2:15.12", "2:22.18", "2:08.94", "2:13.10"),   # 200 IM
    7: ("24.23", "24.28", "25.23", "23.26", "23.72"),         # 50 Freestyle
    9: ("178x2", "170x2", "150x2", "193x2", "185x2"),          # 1m Diving
    11: ("59.10", "59.62", "1:04.01", "57.01", "58.45"),       # 100 Butterfly
    13: ("52.91", "53.69", "55.53", "51.34", "52.31"),         # 100 Freestyle
    15: ("5:24.50", "5:29.94", "5:49.82", "5:15.16", "5:24.31"), # 500 Freestyle
    17: ("1:40.52", "1:40.74", "1:45.93", "1:36.50", "1:38.03"), # 200 Freestyle Relay
    19: ("1:01.07", "1:02.69", "1:06.68", "58.61", "59.96"),    # 100 Backstroke
    21: ("1:08.03", "1:09.07", "1:11.58", "1:04.67", "1:07.34"), # 100 Breaststroke
    23: ("3:42.83", "3:42.83", "4:06.35", "3:34.66", "3:41.55"), # 400 Freestyle Relay
}

MIAA_2026_27_GIRLS_CUTS: dict[int, tuple[str, str, str, str, str]] = {
    2: ("2:15.35", "2:06.73", "2:12.64", "2:06.26", "2:04.90"),   # 200 Medley Relay
    4: ("2:11.48", "2:14.16", "2:16.88", "2:10.19", "2:10.01"),   # 200 Freestyle
    6: ("2:30.93", "2:30.13", "2:35.84", "2:28.29", "2:27.62"),   # 200 IM
    8: ("26.98", "27.14", "27.61", "26.88", "26.88"),         # 50 Freestyle
    10: ("180x2", "175x2", "150x2", "185x2", "185x2"),         # 1m Diving
    12: ("1:07.75", "1:07.12", "1:09.93", "1:06.91", "1:06.82"), # 100 Butterfly
    14: ("59.85", "1:00.26", "1:01.76", "59.39", "59.75"),     # 100 Freestyle
    16: ("6:04.71", "6:00.43", "6:08.84", "5:47.54", "5:49.27"), # 500 Freestyle
    18: ("1:58.71", "1:53.83", "1:56.72", "1:51.83", "1:52.23"), # 200 Freestyle Relay
    20: ("1:09.01", "1:09.56", "1:11.26", "1:07.28", "1:07.88"), # 100 Backstroke
    22: ("1:18.31", "1:19.77", "1:19.99", "1:17.62", "1:17.26"), # 100 Breaststroke
    24: ("4:26.48", "4:13.24", "4:20.80", "4:06.60", "4:06.03"), # 400 Freestyle Relay
}

MATRIX_COL_DEFS: list[tuple[str, str, str]] = [
    ("NORTH_SEC", "MIAA North Sectional", "North Sectional"),
    ("SOUTH_SEC", "MIAA South Sectional", "South Sectional"),
    ("CW_SEC", "MIAA Central/West Sectional", "Central/West"),
    ("STATE_D1", "MIAA State Div 1", "State Div 1"),
    ("STATE_D2", "MIAA State Div 2", "State Div 2"),
]


@dataclass
class DetailedSwimPerformance:
    result_id: int
    meet_id: int
    meet_name: str
    meet_date: date
    season_id: int
    course: str
    team_id: int
    athlete_id: int
    athlete_name: str
    event_code: str
    state: str
    is_exhibition: bool
    seed_time_ms: int | None
    final_time_ms: int | None
    diving_score: Decimal | None
    place: int | None
    points_awarded: Decimal


def _status_pill(text: str, kind: str = "neutral") -> str:
    styles = {
        "podium": ("#fef3c7", "#92400e", "#fcd34d"),
        "best": ("#dcfce7", "#166534", "#86efac"),
        "qual": ("#e0f2fe", "#0369a1", "#7dd3fc"),
        "muted": ("#f1f5f9", "#475569", "#cbd5e1"),
        "alert": ("#fee2e2", "#991b1b", "#fca5a5"),
        "neutral": ("#f8fafc", "#1e293b", "#cbd5e1"),
    }
    bg, fg, border = styles.get(kind, styles["neutral"])
    return (
        f"<span style='display:inline-block;background:{bg};color:{fg};border:1px solid {border};"
        f"border-radius:999px;padding:0.1rem 0.48rem;font-size:0.74rem;font-weight:600;"
        f"letter-spacing:0.01em;white-space:nowrap;'>{html.escape(text)}</span>"
    )


def _render_striped_table(
    headers: list[str],
    rows: list[list[str]],
    *,
    right_align_cols: set[int] | None = None,
    center_align_cols: set[int] | None = None,
    bold_cols: set[int] | None = None,
    html_cols: set[int] | None = None,
) -> None:
    right_cols = right_align_cols or set()
    center_cols = center_align_cols or set()
    bold_set = bold_cols or set()
    raw_html_cols = html_cols or set()

    def _align_for(idx: int) -> str:
        if idx in right_cols:
            return "right"
        if idx in center_cols:
            return "center"
        return "left"

    th_cells = "".join(
        f"<th style='padding:0.5rem 0.7rem;text-align:{_align_for(idx)};"
        f"font-family:Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;"
        f"font-size:0.75rem;font-weight:700;text-transform:uppercase;letter-spacing:0.04em;"
        f"color:#334155;background:linear-gradient(180deg,#f8fafc 0%,#eef2f6 100%);"
        f"border-bottom:1.5px solid #cbd5e1;'>{html.escape(h)}</th>"
        for idx, h in enumerate(headers)
    )

    body_tr: list[str] = []
    for r_idx, row in enumerate(rows):
        row_bg = "#ffffff" if r_idx % 2 == 0 else "#f8fafc"
        td_cells: list[str] = []
        for c_idx, cell in enumerate(row):
            weight = "600" if c_idx in bold_set else "400"
            content = cell if c_idx in raw_html_cols else html.escape(cell)
            td_cells.append(
                f"<td style='padding:0.46rem 0.7rem;text-align:{_align_for(c_idx)};"
                f"font-family:Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;"
                f"font-size:0.86rem;font-weight:{weight};font-variant-numeric:tabular-nums;"
                f"color:#0f172a;border-bottom:1px solid #e2e8f0;'>{content}</td>"
            )
        body_tr.append(f"<tr style='background:{row_bg};'>{''.join(td_cells)}</tr>")

    table_html = (
        "<div style='overflow-x:auto;border:1px solid #cbd5e1;border-radius:10px;"
        "box-shadow:0 1px 2px rgba(15,23,42,0.04);margin-bottom:0.85rem;'>"
        "<table style='width:100%;border-collapse:collapse;'>"
        f"<thead><tr>{th_cells}</tr></thead>"
        f"<tbody>{''.join(body_tr)}</tbody>"
        "</table></div>"
    )
    st.markdown(table_html, unsafe_allow_html=True)


def _format_signed_delta_ms(delta_ms: int) -> str:
    if delta_ms == 0:
        return "0.00"
    sign = "-" if delta_ms < 0 else "+"
    return f"{sign}{format_time_ms(abs(delta_ms))}"


def _parse_diving_cutoff(raw_val: str) -> Decimal | None:
    cleaned = re.split(r"[x×*]", raw_val.strip(), maxsplit=1)[0].strip()
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _ensure_2026_27_standards(
    repo: SwimRepository,
    *,
    season_label: str,
    course: str,
) -> QualifyingStandardSet | None:
    """Seeds the 2026-27 MIAA Winter Qualifying Standards if none exist for 2026-27."""
    if season_label.strip() != "2026-27":
        return None

    with repo.session() as session:
        existing_set = session.scalar(
            select(QualifyingStandardSet).where(
                QualifyingStandardSet.governing_body == "MIAA",
                QualifyingStandardSet.season_label == "2026-27",
            )
        )
        if existing_set is not None:
            has_items = session.scalar(
                select(QualifyingStandard.id).where(QualifyingStandard.standard_set_id == existing_set.id).limit(1)
            )
            if has_items is not None:
                return existing_set
            qset = existing_set
        else:
            qset = QualifyingStandardSet(
                governing_body="MIAA",
                season_label="2026-27",
                name="MIAA 2026-27 Winter Qualifying Standards",
                course=CourseType(course),
                is_verified=True,
            )
            session.add(qset)
            session.flush()

        ev_by_num = {ev.event_number: ev for ev in MIAA_STANDARD_EVENTS}
        for gender_cuts in (MIAA_2026_27_BOYS_CUTS, MIAA_2026_27_GIRLS_CUTS):
            for ev_num, vals_tuple in gender_cuts.items():
                ev_spec = ev_by_num.get(ev_num)
                if ev_spec is None:
                    continue
                for idx, (lvl_code, lvl_label, _) in enumerate(MATRIX_COL_DEFS):
                    raw_cell = vals_tuple[idx].strip()
                    if not raw_cell:
                        continue
                    if ev_spec.is_diving:
                        d_pts = _parse_diving_cutoff(raw_cell)
                        t_ms = None
                        if d_pts is None:
                            continue
                    else:
                        t_ms = parse_time_to_ms(raw_cell)
                        d_pts = None
                        if t_ms is None or t_ms <= 0:
                            continue

                    existing_row = session.scalar(
                        select(QualifyingStandard).where(
                            QualifyingStandard.standard_set_id == qset.id,
                            QualifyingStandard.event_code == ev_spec.code,
                            QualifyingStandard.level_code == lvl_code,
                        )
                    )
                    if existing_row is None:
                        session.add(
                            QualifyingStandard(
                                standard_set_id=qset.id,
                                event_code=ev_spec.code,
                                level_code=lvl_code,
                                level_label=lvl_label,
                                cutoff_time_ms=t_ms,
                                cutoff_diving_score=d_pts,
                            )
                        )
                    else:
                        existing_row.level_label = lvl_label
                        existing_row.cutoff_time_ms = t_ms
                        existing_row.cutoff_diving_score = d_pts

        session.commit()
        session.refresh(qset)
        return qset


def _load_team_marks(repo: SwimRepository, team_id: int) -> list[VerifiedSwimMark]:
    marks, _ = _load_team_performances(repo, team_id)
    return marks


def _load_team_performances(
    repo: SwimRepository,
    team_id: int,
) -> tuple[list[VerifiedSwimMark], list[DetailedSwimPerformance]]:
    with repo.session() as session:
        stmt = (
            select(OfficialResult, Entry, Meet, Athlete)
            .join(Entry, Entry.id == OfficialResult.entry_id)
            .join(Meet, Meet.id == OfficialResult.meet_id)
            .join(Athlete, Athlete.id == Entry.athlete_id)
            .where(
                Entry.team_id == team_id,
                Entry.is_relay.is_(False),
                OfficialResult.state.in_(
                    [
                        ResultState.OFFICIAL,
                        ResultState.PRELIMINARY,
                        ResultState.EXHIBITION,
                        ResultState.DISQUALIFIED,
                        ResultState.SCRATCH,
                    ]
                ),
            )
            .order_by(Meet.meet_date, Meet.id, OfficialResult.id)
        )
        rows = session.execute(stmt).all()

    verified_marks: list[VerifiedSwimMark] = []
    detailed_rows: list[DetailedSwimPerformance] = []

    for res, entry, meet, athlete in rows:
        ath_name = f"{athlete.first_name} {athlete.last_name}"
        div_val = Decimal(str(res.diving_score)) if res.diving_score is not None else None
        pts_val = Decimal(str(res.points_awarded or "0.00"))

        detailed_rows.append(
            DetailedSwimPerformance(
                result_id=res.id,
                meet_id=meet.id,
                meet_name=meet.name,
                meet_date=meet.meet_date,
                season_id=meet.season_id,
                course=meet.course.value,
                team_id=entry.team_id,
                athlete_id=athlete.id,
                athlete_name=ath_name,
                event_code=res.event_code,
                state=res.state.value,
                is_exhibition=bool(entry.is_exhibition or res.state == ResultState.EXHIBITION),
                seed_time_ms=entry.seed_time_ms,
                final_time_ms=res.final_time_ms,
                diving_score=div_val,
                place=res.place,
                points_awarded=pts_val,
            )
        )

        if res.state in (ResultState.OFFICIAL, ResultState.PRELIMINARY, ResultState.EXHIBITION):
            mapped_state = (
                ResultState.PRELIMINARY.value
                if res.state == ResultState.EXHIBITION
                else res.state.value
            )
            verified_marks.append(
                VerifiedSwimMark(
                    result_id=res.id,
                    meet_id=meet.id,
                    meet_name=meet.name,
                    meet_date=meet.meet_date,
                    season_id=meet.season_id,
                    course=meet.course.value,
                    team_id=entry.team_id,
                    athlete_id=athlete.id,
                    athlete_name=ath_name,
                    event_code=res.event_code,
                    state=mapped_state,
                    final_time_ms=res.final_time_ms,
                    diving_score=div_val,
                )
            )

    return verified_marks, detailed_rows


def render_performance_center_view(
    repo: SwimRepository,
    *,
    active_user: User | None,
    selected_org: Organization | None,
    selected_team: Team | None,
    selected_season: Season | None,
) -> None:
    st.markdown("## Performance Center")
    if not (selected_org and selected_team and selected_season):
        st.warning("Select an Organization, Team, and Season in the top context bar.")
        return

    c_course, c_prelim = st.columns([1, 2])
    course = c_course.selectbox("Course", options=[c.value for c in CourseType], index=0)
    include_prelim = c_prelim.checkbox(
        "Include Preliminary & Exhibition meet marks alongside Official results",
        value=True,
    )

    marks, all_detailed = _load_team_performances(repo, selected_team.id)
    summaries = compute_athlete_bests(
        marks,
        active_season_id=selected_season.id,
        course=course,
        include_preliminary=include_prelim,
    )

    allowed_states = {ResultState.OFFICIAL.value}
    if include_prelim:
        allowed_states |= {ResultState.PRELIMINARY.value, ResultState.EXHIBITION.value}

    course_detailed = [
        d
        for d in all_detailed
        if d.course == course
        and (
            d.state in allowed_states
            or d.state in (ResultState.DISQUALIFIED.value, ResultState.SCRATCH.value)
        )
    ]

    tab_bests, tab_qual, tab_depth, tab_records = st.tabs(
        [
            "Athlete Bests & Progression",
            "MIAA Qualifying Standards",
            "Team Top Times & Depth",
            "Team Record Book",
        ]
    )

    with tab_bests:
        athlete_names_by_id: dict[int, str] = {}
        for d in course_detailed:
            athlete_names_by_id[d.athlete_id] = d.athlete_name
        for s in summaries:
            athlete_names_by_id.setdefault(s.athlete_id, s.athlete_name)

        sorted_ath_ids = sorted(
            athlete_names_by_id.keys(),
            key=lambda aid: (
                athlete_names_by_id[aid].split()[-1].lower(),
                athlete_names_by_id[aid].lower(),
            ),
        )

        sel_opts: list[int | None] = [None] + sorted_ath_ids
        chosen_ath_id = st.selectbox(
            "Select Swimmer for Deep-Dive & Progression Charts",
            options=sel_opts,
            format_func=lambda aid: (
                f"All {selected_team.name} Swimmers (Team Summary)"
                if aid is None
                else athlete_names_by_id[aid]
            ),
            key=f"perf_swimmer_deep_dive_{selected_team.id}_{selected_season.id}_{course}",
        )

        if chosen_ath_id is None:
            if not summaries:
                st.info("No individual swim or diving results recorded for this team/course yet.")
            else:
                valid_season_swims = [
                    d
                    for d in course_detailed
                    if d.season_id == selected_season.id
                    and d.state not in (ResultState.DISQUALIFIED.value, ResultState.SCRATCH.value)
                ]
                total_team_pts = sum((d.points_awarded for d in valid_season_swims), Decimal("0.00"))
                season_pr_count = sum(
                    1
                    for s in summaries
                    if (s.improvement_ms is not None and s.improvement_ms > 0)
                    or (
                        s.season_best_diving is not None
                        and s.lifetime_best_diving is not None
                        and s.season_best_diving >= s.lifetime_best_diving
                    )
                )

                km1, km2, km3, km4 = st.columns(4)
                km1.metric("Swimmers with Marks", len({s.athlete_id for s in summaries}))
                km2.metric("Season Individual Swims", len(valid_season_swims))
                km3.metric("Event Time Drops", season_pr_count)
                km4.metric("Individual Points", f"{total_team_pts:.1f}")

                st.dataframe(
                    [
                        {
                            "Athlete": s.athlete_name,
                            "Event": s.event_name,
                            "Season Best": (
                                f"{s.season_best_diving:.2f}"
                                if s.season_best_diving is not None
                                else format_time_ms(s.season_best_ms)
                            ),
                            "Lifetime Best": (
                                f"{s.lifetime_best_diving:.2f}"
                                if s.lifetime_best_diving is not None
                                else format_time_ms(s.lifetime_best_ms)
                            ),
                            "Season Drop": (
                                f"-{format_time_ms(s.improvement_ms)} ({s.improvement_pct:.1f}%)"
                                if (s.improvement_ms and s.improvement_ms > 0 and s.improvement_pct is not None)
                                else "0.00"
                            ),
                            "Source Meet": f"{s.source_meet} ({s.source_date})",
                            "Status": s.verification_status,
                        }
                        for s in summaries
                    ],
                    width="stretch",
                    hide_index=True,
                )
        else:
            ath_name = athlete_names_by_id[chosen_ath_id]
            ath_swims = [d for d in course_detailed if d.athlete_id == chosen_ath_id]
            ath_season_swims = [d for d in ath_swims if d.season_id == selected_season.id]
            ath_summaries = [s for s in summaries if s.athlete_id == chosen_ath_id]

            valid_ath_season = [
                d
                for d in ath_season_swims
                if d.state not in (ResultState.DISQUALIFIED.value, ResultState.SCRATCH.value)
                and ((d.final_time_ms and d.final_time_ms > 0) or d.diving_score is not None)
            ]
            ath_pts = sum((d.points_awarded for d in ath_season_swims), Decimal("0.00"))
            seed_drops_ms = [
                (d.final_time_ms - d.seed_time_ms)
                for d in valid_ath_season
                if d.seed_time_ms and d.seed_time_ms > 0 and d.final_time_ms and d.final_time_ms > 0
            ]
            biggest_drop = min(seed_drops_ms) if seed_drops_ms else 0

            st.markdown(
                f"<div style='background:linear-gradient(90deg,#f0f9ff 0%,#f8fafc 100%);"
                f"border:1px solid #bae6fd;border-left:4px solid #0284c7;padding:0.6rem 0.9rem;"
                f"border-radius:10px;margin:0.5rem 0 0.75rem 0;'>"
                f"<strong style='font-size:1.1rem;color:#0c4a6e;'>{html.escape(ath_name)}</strong> · "
                f"<span style='color:#334155;font-size:0.9rem;'>{html.escape(selected_team.name)} · {html.escape(course)}</span>"
                f"</div>",
                unsafe_allow_html=True,
            )

            ak1, ak2, ak3, ak4 = st.columns(4)
            ak1.metric("Events Competed", len({d.event_code for d in valid_ath_season}))
            ak2.metric("Season Swims", len(valid_ath_season))
            ak3.metric("Season Points", f"{ath_pts:.1f}")
            ak4.metric(
                "Best Drop vs. Seed",
                _format_signed_delta_ms(biggest_drop) if biggest_drop < 0 else "0.00",
            )

            ev_order = {ev.code: ev.event_number for ev in MIAA_STANDARD_EVENTS}
            swimmer_event_codes = sorted(
                {d.event_code for d in ath_swims if d.event_code in EVENT_BY_CODE},
                key=lambda code: ev_order.get(code, 999),
            )

            if swimmer_event_codes:
                st.subheader("Event Progression Over Time")
                chart_c1, chart_c2, chart_c3 = st.columns([1.8, 1.5, 1.1])
                chosen_ev_code = chart_c1.selectbox(
                    "Event to Chart",
                    options=swimmer_event_codes,
                    format_func=lambda code: f"#{EVENT_BY_CODE[code].event_number} · {EVENT_BY_CODE[code].name}",
                    key=f"perf_chart_ev_{chosen_ath_id}_{course}",
                )
                ev_spec = EVENT_BY_CODE[chosen_ev_code]

                teammates_in_event = sorted(
                    {
                        d.athlete_id
                        for d in course_detailed
                        if d.event_code == chosen_ev_code
                        and d.athlete_id != chosen_ath_id
                        and d.state not in (ResultState.DISQUALIFIED.value, ResultState.SCRATCH.value)
                    },
                    key=lambda aid: athlete_names_by_id.get(aid, ""),
                )
                compare_ath_id = chart_c2.selectbox(
                    "Compare with Teammate (Optional)",
                    options=[None] + teammates_in_event,
                    format_func=lambda aid: "None" if aid is None else athlete_names_by_id.get(aid, "Teammate"),
                    key=f"perf_chart_cmp_{chosen_ath_id}_{chosen_ev_code}",
                )
                scope_choice = chart_c3.radio(
                    "History Scope",
                    options=["All Seasons", "Active Season"],
                    horizontal=True,
                    key=f"perf_chart_scope_{chosen_ath_id}_{chosen_ev_code}",
                )

                def _series_points_for_athlete(target_id: int) -> list[DetailedSwimPerformance]:
                    pts_list = [
                        d
                        for d in course_detailed
                        if d.athlete_id == target_id
                        and d.event_code == chosen_ev_code
                        and d.state not in (ResultState.DISQUALIFIED.value, ResultState.SCRATCH.value)
                        and (scope_choice == "All Seasons" or d.season_id == selected_season.id)
                    ]
                    if ev_spec.is_diving:
                        return [d for d in pts_list if d.diving_score is not None]
                    return [d for d in pts_list if d.final_time_ms is not None and d.final_time_ms > 0]

                primary_series = _series_points_for_athlete(chosen_ath_id)
                compare_series = _series_points_for_athlete(compare_ath_id) if compare_ath_id is not None else []

                if primary_series:
                    all_meet_keys = sorted(
                        {(d.meet_date, d.meet_id, d.meet_name) for d in (primary_series + compare_series)},
                        key=lambda item: (item[0], item[1]),
                    )
                    x_labels = [f"{m_date.strftime('%m/%d/%y')} · {m_name[:22]}" for m_date, _, m_name in all_meet_keys]

                    primary_by_meet: dict[tuple[date, int], float] = {}
                    for d in primary_series:
                        val = (
                            float(d.diving_score)
                            if ev_spec.is_diving and d.diving_score is not None
                            else round((d.final_time_ms or 0) / 1000.0, 2)
                        )
                        k = (d.meet_date, d.meet_id)
                        if k not in primary_by_meet:
                            primary_by_meet[k] = val
                        else:
                            primary_by_meet[k] = (
                                max(primary_by_meet[k], val) if ev_spec.is_diving else min(primary_by_meet[k], val)
                            )

                    chart_dict: dict[str, list[float | None]] = {
                        ath_name: [primary_by_meet.get((m_date, m_id)) for m_date, m_id, _ in all_meet_keys]
                    }

                    if compare_ath_id is not None and compare_series:
                        cmp_name = athlete_names_by_id.get(compare_ath_id, "Teammate")
                        cmp_by_meet: dict[tuple[date, int], float] = {}
                        for d in compare_series:
                            val = (
                                float(d.diving_score)
                                if ev_spec.is_diving and d.diving_score is not None
                                else round((d.final_time_ms or 0) / 1000.0, 2)
                            )
                            k = (d.meet_date, d.meet_id)
                            if k not in cmp_by_meet:
                                cmp_by_meet[k] = val
                            else:
                                cmp_by_meet[k] = (
                                    max(cmp_by_meet[k], val) if ev_spec.is_diving else min(cmp_by_meet[k], val)
                                )
                        chart_dict[cmp_name] = [
                            cmp_by_meet.get((m_date, m_id)) for m_date, m_id, _ in all_meet_keys
                        ]

                    chart_df = pd.DataFrame(chart_dict, index=x_labels)
                    y_unit = "Diving Score (pts)" if ev_spec.is_diving else "Time (seconds — lower is faster)"
                    st.caption(f"Y-Axis: **{y_unit}**")
                    st.line_chart(chart_df, width="stretch")
                else:
                    st.info("No valid marks recorded for this event in the selected scope.")

            if ath_summaries:
                st.subheader("Personal & Season Bests by Event")
                best_rows: list[list[str]] = []
                for s in ath_summaries:
                    sb_str = (
                        f"{s.season_best_diving:.2f}"
                        if s.season_best_diving is not None
                        else format_time_ms(s.season_best_ms)
                    )
                    lb_str = (
                        f"{s.lifetime_best_diving:.2f}"
                        if s.lifetime_best_diving is not None
                        else format_time_ms(s.lifetime_best_ms)
                    )
                    if s.improvement_ms and s.improvement_ms > 0 and s.improvement_pct is not None:
                        imp_html = _status_pill(
                            f"-{format_time_ms(s.improvement_ms)} ({s.improvement_pct:.1f}%)", "best"
                        )
                    else:
                        imp_html = "—"
                    best_rows.append(
                        [
                            html.escape(s.event_name),
                            html.escape(sb_str),
                            html.escape(lb_str),
                            imp_html,
                            html.escape(f"{s.source_meet} ({s.source_date})"),
                        ]
                    )
                _render_striped_table(
                    ["Event", "Season Best", "Lifetime Best", "Season Drop", "Achieved At"],
                    best_rows,
                    right_align_cols={1, 2},
                    center_align_cols={3},
                    bold_cols={0, 1},
                    html_cols={0, 1, 2, 3, 4},
                )

            st.subheader("Meet-by-Meet Performance Log (Seed vs. Actual)")
            log_rows: list[list[str]] = []
            running_best_by_ev: dict[str, int] = {}

            for d in sorted(ath_swims, key=lambda item: (item.meet_date, item.meet_id, item.result_id)):
                spec = EVENT_BY_CODE.get(d.event_code)
                ev_label = f"#{spec.event_number} {spec.name}" if spec else d.event_code
                seed_str = "—" if (spec and spec.is_diving) else format_time_ms(d.seed_time_ms)

                if d.state == ResultState.DISQUALIFIED.value:
                    mark_html = _status_pill("DQ", "alert")
                    delta_html = "—"
                    pl_html = _status_pill("DQ", "alert")
                elif d.state == ResultState.SCRATCH.value:
                    mark_html = _status_pill("SCR", "muted")
                    delta_html = "—"
                    pl_html = "—"
                elif spec and spec.is_diving and d.diving_score is not None:
                    mark_html = html.escape(f"{d.diving_score:.2f}")
                    delta_html = "—"
                    pl_html = (
                        _status_pill("EXH", "muted")
                        if d.is_exhibition
                        else _status_pill(str(d.place), "podium")
                        if d.place in (1, 2, 3)
                        else html.escape(str(d.place))
                        if d.place
                        else "—"
                    )
                else:
                    mark_html = html.escape(format_time_ms(d.final_time_ms)) if d.final_time_ms else "—"
                    delta_parts: list[str] = []
                    if d.seed_time_ms and d.seed_time_ms > 0 and d.final_time_ms and d.final_time_ms > 0:
                        diff_seed = d.final_time_ms - d.seed_time_ms
                        if diff_seed < 0:
                            delta_parts.append(_status_pill(_format_signed_delta_ms(diff_seed), "best"))
                        elif diff_seed > 0:
                            delta_parts.append(html.escape(_format_signed_delta_ms(diff_seed)))
                        else:
                            delta_parts.append("0.00")

                    if d.final_time_ms and d.final_time_ms > 0:
                        prev_pr = running_best_by_ev.get(d.event_code)
                        if prev_pr is not None and d.final_time_ms < prev_pr:
                            delta_parts.append(_status_pill("PR", "qual"))
                        if prev_pr is None or d.final_time_ms < prev_pr:
                            running_best_by_ev[d.event_code] = d.final_time_ms

                    delta_html = " ".join(delta_parts) if delta_parts else "—"
                    pl_html = (
                        _status_pill("EXH", "muted")
                        if d.is_exhibition
                        else _status_pill(str(d.place), "podium")
                        if d.place in (1, 2, 3)
                        else html.escape(str(d.place))
                        if d.place
                        else "—"
                    )

                log_rows.append(
                    [
                        html.escape(d.meet_date.isoformat()),
                        html.escape(d.meet_name),
                        html.escape(ev_label),
                        html.escape(seed_str),
                        mark_html,
                        delta_html,
                        pl_html,
                        html.escape(f"{d.points_awarded:.2f}"),
                    ]
                )

            if log_rows:
                _render_striped_table(
                    ["Date", "Meet", "Event", "Seed", "Mark", "vs. Seed / PR", "Place", "Pts"],
                    list(reversed(log_rows)),
                    right_align_cols={3, 4, 7},
                    center_align_cols={5, 6},
                    bold_cols={2, 4, 7},
                    html_cols={0, 1, 2, 3, 4, 5, 6, 7},
                )
            else:
                st.info("No swims recorded for this swimmer yet.")

    with tab_qual:
        seeded_default_set = _ensure_2026_27_standards(
            repo,
            season_label=selected_season.label,
            course=course,
        )

        with repo.session() as session:
            std_sets = list(
                session.scalars(
                    select(QualifyingStandardSet).where(
                        QualifyingStandardSet.season_label == selected_season.label
                    )
                ).all()
            )
            cutoffs = []
            chosen_set: QualifyingStandardSet | None = None
            if std_sets:
                default_set_idx = 0
                if seeded_default_set is not None:
                    for idx_s, s_obj in enumerate(std_sets):
                        if s_obj.id == seeded_default_set.id:
                            default_set_idx = idx_s
                            break
                chosen_set = st.selectbox(
                    "Qualifying Standard Set",
                    options=std_sets,
                    index=default_set_idx,
                    format_func=lambda s: f"{s.governing_body} — {s.name} ({s.season_label})",
                    key=f"qual_set_sel_{selected_team.id}_{selected_season.id}",
                )
                std_rows = list(
                    session.scalars(
                        select(QualifyingStandard).where(QualifyingStandard.standard_set_id == chosen_set.id)
                    ).all()
                )
                cutoffs = [
                    {
                        "event_code": r.event_code,
                        "level_label": r.level_label,
                        "cutoff_time_ms": r.cutoff_time_ms,
                        "cutoff_diving_score": r.cutoff_diving_score,
                    }
                    for r in std_rows
                ]
            else:
                st.info(
                    f"No qualifying standard table loaded for `{selected_season.label}` yet. "
                    "Use the Girls and Boys tables below to enter cutoffs."
                )

        if cutoffs and summaries:
            evals = evaluate_qualifying_standards(summaries, cutoffs)
            qual_table_rows: list[list[str]] = []
            for e in evals:
                made_cut = "QUAL" in (e.status or "").upper() or "MADE" in (e.status or "").upper()
                if not made_cut:
                    continue
                qual_table_rows.append(
                    [
                        html.escape(e.athlete_name),
                        html.escape(e.event_name),
                        html.escape(e.standard_label),
                        html.escape(e.best_display),
                        html.escape(e.cutoff_display),
                        _status_pill(e.status, "qual"),
                        html.escape(e.delta_display),
                    ]
                )
            if qual_table_rows:
                st.markdown("#### Swimmers Who Made Qualifying Cuts")
                _render_striped_table(
                    ["Athlete", "Event", "Standard", "Best Mark", "Cutoff", "Qualifying", "Delta"],
                    qual_table_rows,
                    right_align_cols={3, 4, 6},
                    center_align_cols={5},
                    bold_cols={0, 3},
                    html_cols={0, 1, 2, 3, 4, 5, 6},
                )

        existing_by_key: dict[tuple[str, str], QualifyingStandard] = {}
        if chosen_set is not None:
            with repo.session() as session:
                for sr_obj in session.scalars(
                    select(QualifyingStandard).where(QualifyingStandard.standard_set_id == chosen_set.id)
                ).all():
                    existing_by_key[(sr_obj.event_code, sr_obj.level_code)] = sr_obj

        def _fmt_std_val(
            std_obj: QualifyingStandard | None,
            is_diving: bool,
            preset_val: str = "",
        ) -> str:
            if std_obj is not None:
                if is_diving and std_obj.cutoff_diving_score is not None:
                    return f"{Decimal(str(std_obj.cutoff_diving_score)):.2f}"
                if not is_diving and std_obj.cutoff_time_ms:
                    return format_time_ms(std_obj.cutoff_time_ms)
            return preset_val

        def _build_gender_df(
            gender_code: str,
            preset_map: dict[int, tuple[str, str, str, str, str]],
        ) -> pd.DataFrame:
            ev_list = [e for e in MIAA_STANDARD_EVENTS if e.gender == gender_code]
            table_data: list[dict[str, str]] = []
            for ev in ev_list:
                ev_presets = preset_map.get(ev.event_number, ("", "", "", "", ""))
                row_dict: dict[str, str] = {
                    "event_code": ev.code,
                    "Event": f"#{ev.event_number} · {ev.name}",
                }
                for col_idx, (lvl_code, _, col_title) in enumerate(MATRIX_COL_DEFS):
                    fallback_str = ev_presets[col_idx] if col_idx < len(ev_presets) else ""
                    row_dict[col_title] = _fmt_std_val(
                        existing_by_key.get((ev.code, lvl_code)),
                        ev.is_diving,
                        preset_val=fallback_str,
                    )
                table_data.append(row_dict)
            return pd.DataFrame(table_data)

        boys_presets = MIAA_2026_27_BOYS_CUTS if selected_season.label.strip() == "2026-27" else {}
        girls_presets = MIAA_2026_27_GIRLS_CUTS if selected_season.label.strip() == "2026-27" else {}

        st.markdown("#### Girls Qualifying Standards (North, South, Central/West, Div 1, Div 2)")
        girls_df_source = _build_gender_df("G", girls_presets)
        if active_user:
            with st.form(key=f"girls_qual_matrix_form_{selected_team.id}_{selected_season.id}"):
                edited_girls_df = st.data_editor(
                    girls_df_source,
                    hide_index=True,
                    width="stretch",
                    disabled=["event_code", "Event"],
                    column_config={
                        "event_code": st.column_config.TextColumn("Code", width="small"),
                        "Event": st.column_config.TextColumn("Event", width="medium"),
                        "North Sectional": st.column_config.TextColumn("North Sectional"),
                        "South Sectional": st.column_config.TextColumn("South Sectional"),
                        "Central/West": st.column_config.TextColumn("Central/West"),
                        "State Div 1": st.column_config.TextColumn("State Div 1"),
                        "State Div 2": st.column_config.TextColumn("State Div 2"),
                    },
                    key=f"girls_qual_editor_{selected_team.id}_{selected_season.id}_{course}",
                )
                save_girls_matrix = st.form_submit_button("Save Girls Standards Table", type="primary")
        else:
            st.dataframe(girls_df_source, width="stretch", hide_index=True)
            edited_girls_df = None
            save_girls_matrix = False

        st.markdown("#### Boys Qualifying Standards (North, South, Central/West, Div 1, Div 2)")
        boys_df_source = _build_gender_df("B", boys_presets)
        if active_user:
            with st.form(key=f"boys_qual_matrix_form_{selected_team.id}_{selected_season.id}"):
                edited_boys_df = st.data_editor(
                    boys_df_source,
                    hide_index=True,
                    width="stretch",
                    disabled=["event_code", "Event"],
                    column_config={
                        "event_code": st.column_config.TextColumn("Code", width="small"),
                        "Event": st.column_config.TextColumn("Event", width="medium"),
                        "North Sectional": st.column_config.TextColumn("North Sectional"),
                        "South Sectional": st.column_config.TextColumn("South Sectional"),
                        "Central/West": st.column_config.TextColumn("Central/West"),
                        "State Div 1": st.column_config.TextColumn("State Div 1"),
                        "State Div 2": st.column_config.TextColumn("State Div 2"),
                    },
                    key=f"boys_qual_editor_{selected_team.id}_{selected_season.id}_{course}",
                )
                save_boys_matrix = st.form_submit_button("Save Boys Standards Table", type="primary")
        else:
            st.dataframe(boys_df_source, width="stretch", hide_index=True)
            edited_boys_df = None
            save_boys_matrix = False

        if active_user and (save_girls_matrix or save_boys_matrix):
            target_df = edited_girls_df if save_girls_matrix else edited_boys_df
            saved_count = 0
            try:
                with repo.session() as session:
                    repo.require_roles(
                        session,
                        active_user.id,
                        COACH_ROLES,
                        org_id=selected_org.id,
                        team_id=selected_team.id,
                        action_label="configure qualifying standards",
                    )
                    default_set_title = f"MIAA {selected_season.label} Winter Qualifying Standards"
                    qset = chosen_set
                    if qset is None:
                        qset = session.scalar(
                            select(QualifyingStandardSet).where(
                                QualifyingStandardSet.governing_body == "MIAA",
                                QualifyingStandardSet.season_label == selected_season.label,
                                QualifyingStandardSet.name == default_set_title,
                            )
                        )
                    else:
                        qset = session.get(QualifyingStandardSet, qset.id)

                    if qset is None:
                        qset = QualifyingStandardSet(
                            governing_body="MIAA",
                            season_label=selected_season.label,
                            name=default_set_title,
                            course=CourseType(course),
                            is_verified=True,
                        )
                        session.add(qset)
                        session.flush()

                    if target_df is not None:
                        for _, row in target_df.iterrows():
                            ev_cd = str(row["event_code"]).strip()
                            ev_sp = EVENT_BY_CODE.get(ev_cd)
                            if not ev_sp:
                                continue

                            for lvl_code, lvl_label, col_title in MATRIX_COL_DEFS:
                                raw_val = str(row.get(col_title) or "").strip()
                                existing_std = session.scalar(
                                    select(QualifyingStandard).where(
                                        QualifyingStandard.standard_set_id == qset.id,
                                        QualifyingStandard.event_code == ev_cd,
                                        QualifyingStandard.level_code == lvl_code,
                                    )
                                )
                                if not raw_val:
                                    if existing_std is not None:
                                        session.delete(existing_std)
                                    continue

                                if ev_sp.is_diving:
                                    d_pts = _parse_diving_cutoff(raw_val)
                                    t_ms = None
                                    if d_pts is None:
                                        st.error(f"Invalid diving cutoff '{raw_val}' in {ev_sp.name} ({col_title}).")
                                        st.stop()
                                else:
                                    t_ms = parse_time_to_ms(raw_val)
                                    if t_ms is None or t_ms <= 0:
                                        st.error(f"Invalid time '{raw_val}' in {ev_sp.name} ({col_title}).")
                                        st.stop()
                                    d_pts = None

                                if existing_std is None:
                                    session.add(
                                        QualifyingStandard(
                                            standard_set_id=qset.id,
                                            event_code=ev_cd,
                                            level_code=lvl_code,
                                            level_label=lvl_label,
                                            cutoff_time_ms=t_ms,
                                            cutoff_diving_score=d_pts,
                                        )
                                    )
                                else:
                                    existing_std.level_label = lvl_label
                                    existing_std.cutoff_time_ms = t_ms
                                    existing_std.cutoff_diving_score = d_pts
                                saved_count += 1

                    session.commit()
                st.success(f"Saved {saved_count} qualifying standard cell(s).")
                st.rerun()
            except Exception as exc:
                st.error(f"Could not save qualifying standards: {exc}")

    with tab_depth:
        ev_choice = st.selectbox(
            "Select Event for Team Top-Times Depth Chart",
            options=[e for e in MIAA_STANDARD_EVENTS if not e.is_relay],
            format_func=lambda e: f"#{e.event_number} · {e.name}",
            key="depth_event_select",
        )
        ev_rows = [s for s in summaries if s.event_code == ev_choice.code]
        if ev_choice.is_diving:
            ev_rows.sort(key=lambda s: s.season_best_diving or Decimal("0"), reverse=True)
        else:
            ev_rows.sort(key=lambda s: s.season_best_ms or 999_999_999)

        if ev_rows:
            _render_striped_table(
                ["Rank", "Athlete", "Season Best", "Lifetime Best", "Meet"],
                [
                    [
                        _status_pill(str(idx), "podium") if idx in (1, 2, 3) else html.escape(str(idx)),
                        html.escape(s.athlete_name),
                        html.escape(
                            f"{s.season_best_diving:.2f}"
                            if ev_choice.is_diving
                            else format_time_ms(s.season_best_ms)
                        ),
                        html.escape(
                            f"{s.lifetime_best_diving:.2f}"
                            if ev_choice.is_diving
                            else format_time_ms(s.lifetime_best_ms)
                        ),
                        html.escape(s.source_meet),
                    ]
                    for idx, s in enumerate(ev_rows, start=1)
                ],
                right_align_cols={2, 3},
                center_align_cols={0},
                bold_cols={1, 2},
                html_cols={0, 1, 2, 3, 4},
            )

            depth_chart_items: list[dict[str, object]] = []
            for s in ev_rows:
                if ev_choice.is_diving and s.season_best_diving is not None:
                    depth_chart_items.append(
                        {"Athlete": s.athlete_name, "Season Best": float(s.season_best_diving)}
                    )
                elif not ev_choice.is_diving and s.season_best_ms and s.season_best_ms > 0:
                    depth_chart_items.append(
                        {"Athlete": s.athlete_name, "Season Best (sec)": round(s.season_best_ms / 1000.0, 2)}
                    )

            if len(depth_chart_items) >= 2:
                st.subheader("Roster Depth Comparison")
                val_col = "Season Best" if ev_choice.is_diving else "Season Best (sec)"
                depth_df = pd.DataFrame(depth_chart_items).set_index("Athlete")
                st.bar_chart(depth_df[val_col], width="stretch")
        else:
            st.info("No recorded marks for this event yet.")

    with tab_records:
        with repo.session() as session:
            records = list(
                session.scalars(
                    select(VerifiedTeamRecord)
                    .where(
                        VerifiedTeamRecord.team_id == selected_team.id,
                        VerifiedTeamRecord.course == CourseType(course),
                    )
                    .order_by(VerifiedTeamRecord.event_code)
                ).all()
            )
        if records:
            _render_striped_table(
                ["Event", "Holder", "Record", "Meet", "Date"],
                [
                    [
                        html.escape(EVENT_BY_CODE[r.event_code].name if r.event_code in EVENT_BY_CODE else r.event_code),
                        html.escape(r.holder_name),
                        html.escape(
                            f"{r.record_diving_score:.2f}"
                            if r.record_diving_score is not None
                            else format_time_ms(r.record_time_ms)
                        ),
                        html.escape(r.meet_name),
                        html.escape(r.achieved_date.isoformat()),
                    ]
                    for r in records
                ],
                right_align_cols={2},
                bold_cols={0, 2},
                html_cols={0, 1, 2, 3, 4},
            )
        else:
            st.info("No verified team records stored yet.")
