from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import html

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

def _load_team_marks(repo: SwimRepository, team_id: int) -> list[VerifiedSwimMark]:
    marks, _ = _load_team_performances(repo, team_id)
    return marks

def _load_team_performances(repo: SwimRepository, team_id: int) -> tuple[list[VerifiedSwimMark], list[DetailedSwimPerformance]]:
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

        # Include valid scoring/exhibition marks (non-DQ/SCR) in bests computation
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
                    or (s.season_best_diving is not None and s.lifetime_best_diving is not None and s.season_best_diving >= s.lifetime_best_diving)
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

            # Progression Chart by Event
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
                            primary_by_meet[k] = max(primary_by_meet[k], val) if ev_spec.is_diving else min(primary_by_meet[k], val)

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
                                cmp_by_meet[k] = max(cmp_by_meet[k], val) if ev_spec.is_diving else min(cmp_by_meet[k], val)
                        chart_dict[cmp_name] = [
                            cmp_by_meet.get((m_date, m_id)) for m_date, m_id, _ in all_meet_keys
                        ]

                    chart_df = pd.DataFrame(chart_dict, index=x_labels)
                    y_unit = "Diving Score (pts)" if ev_spec.is_diving else "Time (seconds — lower is faster)"
                    st.caption(f"Y-Axis: **{y_unit}**")
                    st.line_chart(chart_df, width="stretch")
                else:
                    st.info("No valid marks recorded for this event in the selected scope.")

            # Event Bests Summary for Selected Swimmer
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

            # Full Chronological Meet-by-Meet Log with Seed vs Actual Deltas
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
        with repo.session() as session:
            std_sets = list(
                session.scalars(
                    select(QualifyingStandardSet).where(
                        QualifyingStandardSet.season_label == selected_season.label
                    )
                ).all()
            )
            cutoffs = []
            if std_sets:
                chosen_set = st.selectbox(
                    "Qualifying Standard Set",
                    options=std_sets,
                    format_func=lambda s: f"{s.governing_body} — {s.name} ({s.season_label})",
                )
                std_rows = session.scalars(
                    select(QualifyingStandard).where(QualifyingStandard.standard_set_id == chosen_set.id)
                ).all()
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
                    "Add verified MIAA Central/West or Division 1 cutoffs below."
                )

        if cutoffs and summaries:
            evals = evaluate_qualifying_standards(summaries, cutoffs)
            # Only surface qualifying status when cut standard is met; hide label when above cut
            qual_table_rows: list[list[str]] = []
            for e in evals:
                made_cut = "QUAL" in (e.status or "").upper() or "MADE" in (e.status or "").upper()
                status_cell = _status_pill(e.status, "qual") if made_cut else ""
                qual_table_rows.append(
                    [
                        html.escape(e.athlete_name),
                        html.escape(e.event_name),
                        html.escape(e.standard_label),
                        html.escape(e.best_display),
                        html.escape(e.cutoff_display),
                        status_cell,
                        html.escape(e.delta_display),
                    ]
                )
            _render_striped_table(
                ["Athlete", "Event", "Standard", "Season Best", "Cutoff", "Qualifying", "Delta"],
                qual_table_rows,
                right_align_cols={3, 4, 6},
                center_align_cols={5},
                bold_cols={0, 3},
                html_cols={0, 1, 2, 3, 4, 5, 6},
            )

        if active_user:
            with st.expander("Add / Update Qualifying Cutoff Standard", expanded=False):
                with st.form("add_qual_cutoff_form"):
                    c1, c2, c3 = st.columns(3)
                    set_name = c1.text_input("Standard Set", value="MIAA Central/West & Div 1")
                    level_code = c2.selectbox("Level", options=["SECTIONAL", "STATE_D1"])
                    ev_spec = c3.selectbox(
                        "Event",
                        options=[e for e in MIAA_STANDARD_EVENTS if not e.is_relay],
                        format_func=lambda e: e.name,
                    )
                    cutoff_str = st.text_input("Cutoff Time (e.g. 23.80) or Diving Score (e.g. 210.00)")
                    if st.form_submit_button("Save Standard") and cutoff_str.strip():
                        with repo.session() as session:
                            repo.require_roles(
                                session,
                                active_user.id,
                                COACH_ROLES,
                                org_id=selected_org.id,
                                team_id=selected_team.id,
                                action_label="configure qualifying standards",
                            )
                            qset = session.scalar(
                                select(QualifyingStandardSet).where(
                                    QualifyingStandardSet.governing_body == "MIAA",
                                    QualifyingStandardSet.season_label == selected_season.label,
                                    QualifyingStandardSet.name == set_name.strip(),
                                )
                            )
                            if qset is None:
                                qset = QualifyingStandardSet(
                                    governing_body="MIAA",
                                    season_label=selected_season.label,
                                    name=set_name.strip(),
                                    course=CourseType(course),
                                    is_verified=True,
                                )
                                session.add(qset)
                                session.flush()

                            existing_std = session.scalar(
                                select(QualifyingStandard).where(
                                    QualifyingStandard.standard_set_id == qset.id,
                                    QualifyingStandard.event_code == ev_spec.code,
                                    QualifyingStandard.level_code == level_code,
                                )
                            )
                            label = "MIAA Sectional" if level_code == "SECTIONAL" else "MIAA Div 1 State"
                            t_ms = None if ev_spec.is_diving else parse_time_to_ms(cutoff_str)
                            d_pts = Decimal(cutoff_str) if ev_spec.is_diving else None

                            if existing_std is None:
                                session.add(
                                    QualifyingStandard(
                                        standard_set_id=qset.id,
                                        event_code=ev_spec.code,
                                        level_code=level_code,
                                        level_label=label,
                                        cutoff_time_ms=t_ms,
                                        cutoff_diving_score=d_pts,
                                    )
                                )
                            else:
                                existing_std.cutoff_time_ms = t_ms
                                existing_std.cutoff_diving_score = d_pts
                            session.commit()
                        st.success("Qualifying standard saved.")
                        st.rerun()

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
