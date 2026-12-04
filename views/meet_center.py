from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation

import pandas as pd
from sqlalchemy import select
import streamlit as st

from core_logic.deck_sync import DeckOfflineOutbox, save_scored_result_resilient
from core_logic.meet_engine import (
    EVENT_BY_CODE,
    MIAA_STANDARD_EVENTS,
    EntryCandidate,
    PerformanceInput,
    ScoredPerformance,
    assign_center_out_lanes,
    assign_dual_meet_odd_even_lanes,
    format_time_ms,
    get_relay_seeding_notices,
    parse_time_to_ms,
    score_event_performances,
    validate_nfhs_entries,
)
from core_logic.time_utils import get_miaa_qualifying_badge
from db.repository import SwimRepository
from db.schema import (
    Athlete,
    AuditLog,
    CourseType,
    Entry,
    Meet,
    MeetStatus,
    OfficialResult,
    Organization,
    ResultState,
    Season,
    SeasonRoster,
    Team,
    User,
)
from integrations.meet_exporters import (
    export_hytek_sdif_results,
    export_meet_results_csv,
    render_dual_meet_combined_scoresheet_html,
    render_meet_program_html,
    render_printable_results_html,
    render_swimmer_checkin_csv,
    render_swimmer_checkin_html,
    render_timer_sheets_html,
)
from ui.event_rail import render_event_rail
from ui.theme import apply_swimcloud_theme, status_badge
from views.deck_sync_bar import render_deck_sync_bar


def _render_gender_scoreboard(
    title: str,
    team_points: dict[str, Decimal],
    team_names: dict[str, str],
) -> None:
    st.markdown(f"#### {title}")
    if not team_points:
        st.caption("No points scored yet.")
        return

    sorted_teams = sorted(team_points.items(), key=lambda item: item[1], reverse=True)
    top_pts = sorted_teams[0][1]
    leaders = [code for code, pts in sorted_teams if pts == top_pts and top_pts > Decimal("0.00")]
    is_tie = len(leaders) > 1

    for code, pts in sorted_teams:
        is_leader = code in leaders
        t_label = team_names.get(code, code)
        if is_leader and is_tie:
            badge = "🟡 TIED LEAD"
            bg = "#fefce8"
            border = "#eab308"
        elif is_leader:
            badge = "🟢 LEADING"
            bg = "#ecfdf5"
            border = "#10b981"
        else:
            badge = ""
            bg = "#f8fafc"
            border = "#e2e8f0"

        badge_html = (
            f"<span style='background:{border};color:#ffffff;font-size:0.72rem;font-weight:700;"
            f"padding:0.12rem 0.45rem;border-radius:999px;margin-left:0.5rem;'>{badge}</span>"
            if badge
            else ""
        )
        st.markdown(
            f"<div style='background:{bg};border:1.5px solid {border};border-radius:8px;"
            f"padding:0.45rem 0.75rem;margin-bottom:0.4rem;display:flex;justify-content:space-between;align-items:center;'>"
            f"<div><strong>{code}</strong> <span style='color:#475569;font-size:0.88rem;'>({t_label})</span>{badge_html}</div>"
            f"<div style='font-size:1.05rem;font-weight:700;color:#0f172a;font-variant-numeric:tabular-nums;'>{pts:.2f} pts</div>"
            f"</div>",
            unsafe_allow_html=True,
        )


def _apply_points_and_notes(
    scored_list: list[ScoredPerformance],
    *,
    points_overrides: dict[int, Decimal],
    decision_notes_overrides: dict[int, str],
) -> list[ScoredPerformance]:
    """Applies explicit point overrides and attaches any saved official notes."""
    adjusted: list[ScoredPerformance] = []
    for s in scored_list:
        note_parts: list[str] = []
        if s.decision_note:
            note_parts.append(s.decision_note)

        pts_val = s.points
        if s.entry_id in points_overrides:
            pts_val = points_overrides[s.entry_id]
            note_parts.append(f"Points override ({pts_val:.2f} pts)")

        extra_note = decision_notes_overrides.get(s.entry_id, "").strip()
        if extra_note and extra_note not in " · ".join(note_parts):
            note_parts.append(extra_note)

        adjusted.append(
            ScoredPerformance(
                entry_id=s.entry_id,
                team_id=s.team_id,
                team_code=s.team_code,
                event_code=s.event_code,
                athlete_name=s.athlete_name,
                status=s.status,
                is_exhibition=s.is_exhibition,
                final_time_ms=s.final_time_ms,
                diving_score=s.diving_score,
                place=s.place,
                points=pts_val,
                is_jd=s.is_jd,
                decision_note=" · ".join(note_parts),
            )
        )
    return adjusted


def render_meet_center_view(
    repo: SwimRepository,
    *,
    outbox: DeckOfflineOutbox | None = None,
    active_user: User | None,
    selected_org: Organization | None,
    selected_season: Season | None,
    selected_team: Team | None = None,
    selected_meet: Meet | None,
) -> None:
    apply_swimcloud_theme()
    active_outbox = outbox or DeckOfflineOutbox()

    if selected_meet:
        meet_status_label = selected_meet.status.value.replace("_", " ").title()
        st.markdown(
            f"""
            <div class="sc-topbar">
                <div>
                    <div class="sc-topbar-title">🏊 {selected_meet.name}</div>
                    <div style="font-size:0.82rem;color:#CBD5E1;margin-top:2px;">
                        {selected_meet.meet_date} · {selected_meet.course.value} · {selected_meet.lane_count} Lanes
                    </div>
                </div>
                <div style="display:flex;gap:8px;align-items:center;">
                    <span style="background:#1E40AF;color:#FFFFFF;padding:4px 10px;border-radius:999px;font-size:0.78rem;font-weight:600;">
                        {meet_status_label}
                    </span>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
    else:
        st.markdown("## Meet Center")

    teams: list[Team] = []
    team_map: dict[int, Team] = {}
    athletes: list[Athlete] = []
    athlete_map: dict[int, Athlete] = {}
    season_rosters: list[SeasonRoster] = []
    db_entries: list[Entry] = []
    db_results: dict[int, OfficialResult] = {}
    meet_audit_logs: list[AuditLog] = []
    best_time_ms_by_ath_ev: dict[tuple[int, str], int] = {}

    if selected_meet:
        with repo.session() as session:
            teams = list(session.scalars(select(Team).where(Team.is_active.is_(True)).order_by(Team.code)).all())
            team_map = {t.id: t for t in teams}
            athletes = list(
                session.scalars(
                    select(Athlete).where(Athlete.is_active.is_(True)).order_by(Athlete.last_name, Athlete.first_name)
                ).all()
            )
            athlete_map = {a.id: a for a in athletes}
            season_rosters = list(
                session.scalars(
                    select(SeasonRoster).where(
                        SeasonRoster.season_id == selected_meet.season_id,
                        SeasonRoster.status == "active",
                    )
                ).all()
            )
            db_entries = list(
                session.scalars(select(Entry).where(Entry.meet_id == selected_meet.id).order_by(Entry.id)).all()
            )
            db_results = {
                r.entry_id: r
                for r in session.scalars(select(OfficialResult).where(OfficialResult.meet_id == selected_meet.id)).all()
            }
            entry_id_strs = [str(e.id) for e in db_entries]
            meet_audit_logs = (
                list(
                    session.scalars(
                        select(AuditLog)
                        .where(
                            AuditLog.action.in_(["meet.relay_squad_saved", "meet.result_decision_note"]),
                            AuditLog.entity_type == "entry",
                            AuditLog.entity_id.in_(entry_id_strs),
                        )
                        .order_by(AuditLog.id)
                    ).all()
                )
                if entry_id_strs
                else []
            )

            hist_rows = session.execute(
                select(Entry.athlete_id, Entry.event_code, OfficialResult.final_time_ms)
                .join(OfficialResult, OfficialResult.entry_id == Entry.id)
                .where(
                    Entry.athlete_id.is_not(None),
                    OfficialResult.final_time_ms.is_not(None),
                    OfficialResult.final_time_ms > 0,
                    OfficialResult.state.notin_([ResultState.DISQUALIFIED, ResultState.SCRATCH]),
                )
            ).all()
            for h_ath_id, h_ev_code, h_ms in hist_rows:
                if h_ath_id is not None and h_ms is not None:
                    k = (int(h_ath_id), str(h_ev_code))
                    if k not in best_time_ms_by_ath_ev or int(h_ms) < best_time_ms_by_ath_ev[k]:
                        best_time_ms_by_ath_ev[k] = int(h_ms)

        girls_scores: dict[str, Decimal] = {}
        boys_scores: dict[str, Decimal] = {}
        team_names_by_code: dict[str, str] = {t.code: t.name for t in teams}

        for e in db_entries:
            res = db_results.get(e.id)
            if not res:
                continue
            t = team_map.get(e.team_id)
            if not t:
                continue
            spec = EVENT_BY_CODE.get(e.event_code)
            pts = Decimal(str(res.points_awarded or "0.00"))
            if spec and spec.gender == "G":
                girls_scores[t.code] = girls_scores.get(t.code, Decimal("0.00")) + pts
            elif spec and spec.gender == "B":
                boys_scores[t.code] = boys_scores.get(t.code, Decimal("0.00")) + pts

        sb_girls, sb_boys = st.columns(2)
        with sb_girls:
            _render_gender_scoreboard("Girls Live Scoreboard", girls_scores, team_names_by_code)
        with sb_boys:
            _render_gender_scoreboard("Boys Live Scoreboard", boys_scores, team_names_by_code)

    # ------------------------------------------------------------------
    # Swimcloud 2-Column Split: Left Workspace (73%) + Right Event Rail (27%)
    # ------------------------------------------------------------------
    if selected_meet:
        main_col, rail_col = st.columns([2.7, 1], gap="medium")
    else:
        main_col = st.container()
        rail_col = None

    if selected_meet and rail_col is not None:
        rail_state_key = f"mc_rail_event_code_{selected_meet.id}"
        rail_events_payload: list[dict] = []
        for ev in MIAA_STANDARD_EVENTS:
            ev_ent_ids = [e.id for e in db_entries if e.event_code == ev.code]
            entered_cnt = 0
            has_official = False
            for eid in ev_ent_ids:
                res = db_results.get(eid)
                if res is not None:
                    if (
                        res.final_time_ms is not None
                        or res.diving_score is not None
                        or (res.points_awarded is not None and Decimal(str(res.points_awarded)) > Decimal("0.00"))
                        or res.state in {
                            ResultState.OFFICIAL,
                            ResultState.DISQUALIFIED,
                            ResultState.EXHIBITION,
                        }
                    ):
                        entered_cnt += 1
                    if res.state == ResultState.OFFICIAL:
                        has_official = True

            rail_events_payload.append(
                {
                    "event_code": ev.code,
                    "event_name": f"#{ev.event_number} · {ev.name}",
                    "seeded_count": len(ev_ent_ids),
                    "entered_count": entered_cnt,
                    "is_scored": has_official,
                }
            )

        prev_rail_code = st.session_state.get(rail_state_key)
        with rail_col:
            selected_rail_ev = render_event_rail(rail_events_payload, state_key=rail_state_key)

        new_rail_code = selected_rail_ev["event_code"] if selected_rail_ev else None
        if new_rail_code and new_rail_code != prev_rail_code and new_rail_code in EVENT_BY_CODE:
            target_ev_obj = EVENT_BY_CODE[new_rail_code]
            st.session_state["live_score_event"] = target_ev_obj
            st.session_state["live_score_event_select"] = target_ev_obj
            st.session_state["seed_preview_event"] = target_ev_obj
            st.session_state[f"live_heat_filter_{selected_meet.id}_{new_rail_code}"] = "All Heats"

    with main_col:
        tab_setup, tab_entries, tab_live, tab_officials, tab_reports = st.tabs(
            [
                "1. Meet Setup",
                "2. Entries, NFHS Check & Seeding",
                "3. Pool-Deck Timing, Diving & Scoring",
                "4. Officials Score Audit",
                "5. Printouts, HY-TEK Export & Sign-Off",
            ]
        )

        home_team_cfg: Team | None = None
        away_team_cfg: Team | None = None
        home_lanes_parity = "Odd Lanes (1, 3, 5...)"
        away_lanes_parity = "Even Lanes (2, 4, 6...)"

        if selected_meet and teams:
            meet_team_ids_in_entries: list[int] = []
            for e in db_entries:
                if e.team_id in team_map and e.team_id not in meet_team_ids_in_entries:
                    meet_team_ids_in_entries.append(e.team_id)

            meet_title_lower = (selected_meet.name or "").lower()
            title_matched_teams: list[Team] = []
            for t in teams:
                code_l = (t.code or "").strip().lower()
                name_l = (t.name or "").strip().lower()
                short_name = name_l.split(" high")[0].split(" swim")[0].strip()
                if (code_l and f" {code_l} " in f" {meet_title_lower} ") or (
                    short_name and len(short_name) >= 3 and short_name in meet_title_lower
                ):
                    title_matched_teams.append(t)

            if len(title_matched_teams) >= 2:
                default_home_obj = title_matched_teams[0]
                default_away_obj = title_matched_teams[1]
            elif len(title_matched_teams) == 1:
                default_home_obj = title_matched_teams[0]
                default_away_obj = next(
                    (team_map[tid] for tid in meet_team_ids_in_entries if tid != default_home_obj.id),
                    next((t for t in teams if t.id != default_home_obj.id), default_home_obj),
                )
            else:
                default_home_obj = (
                    selected_team
                    if (selected_team and selected_team.id in team_map)
                    else (team_map[meet_team_ids_in_entries[0]] if meet_team_ids_in_entries else teams[0])
                )
                default_away_obj = next(
                    (team_map[tid] for tid in meet_team_ids_in_entries if tid != default_home_obj.id),
                    next((t for t in teams if t.id != default_home_obj.id), default_home_obj),
                )

            home_id_key = f"meet_home_team_id_{selected_meet.id}"
            away_id_key = f"meet_away_team_id_{selected_meet.id}"
            home_parity_key = f"meet_home_parity_{selected_meet.id}"
            away_parity_key = f"meet_away_parity_{selected_meet.id}"

            if home_id_key not in st.session_state or st.session_state[home_id_key] not in team_map:
                st.session_state[home_id_key] = default_home_obj.id
            if away_id_key not in st.session_state or st.session_state[away_id_key] not in team_map:
                st.session_state[away_id_key] = default_away_obj.id
            if home_parity_key not in st.session_state:
                st.session_state[home_parity_key] = "Odd Lanes (1, 3, 5...)"
            if away_parity_key not in st.session_state:
                st.session_state[away_parity_key] = (
                    "Even Lanes (2, 4, 6...)"
                    if st.session_state[home_parity_key].startswith("Odd")
                    else "Odd Lanes (1, 3, 5...)"
                )

            home_team_cfg = team_map[st.session_state[home_id_key]]
            away_team_cfg = team_map[st.session_state[away_id_key]]
            home_lanes_parity = st.session_state[home_parity_key]
            away_lanes_parity = st.session_state[away_parity_key]

        with tab_setup:
            if selected_meet:
                st.success(
                    f"**Active Meet:** {selected_meet.name} ({selected_meet.meet_date}) · "
                    f"{selected_meet.course.value} · {selected_meet.lane_count} lanes · "
                    f"Status: `{selected_meet.status.value}`"
                )

                if teams:
                    st.subheader("Dual-Meet Teams & Lane Assignments")
                    st.caption(
                        "Set the Home Team, Visiting (Away) Team, and which lanes each team swims in. "
                        "These selections drive Seeding defaults and Official Score Sheet headers."
                    )
                    parity_options = ["Odd Lanes (1, 3, 5...)", "Even Lanes (2, 4, 6...)"]
                    team_ids_list = [t.id for t in teams]

                    with st.form(key=f"meet_teams_lanes_form_{selected_meet.id}"):
                        hc1, hc2 = st.columns([1.8, 1.4])
                        chosen_home_id = hc1.selectbox(
                            "Home Team",
                            options=team_ids_list,
                            index=team_ids_list.index(home_team_cfg.id) if home_team_cfg else 0,
                            format_func=lambda tid: f"{team_map[tid].code} — {team_map[tid].name}",
                        )
                        chosen_home_parity = hc2.selectbox(
                            "Home Team Lanes",
                            options=parity_options,
                            index=parity_options.index(home_lanes_parity),
                        )

                        ac1, ac2 = st.columns([1.8, 1.4])
                        chosen_away_id = ac1.selectbox(
                            "Visiting (Away) Team",
                            options=team_ids_list,
                            index=team_ids_list.index(away_team_cfg.id) if away_team_cfg else 0,
                            format_func=lambda tid: f"{team_map[tid].code} — {team_map[tid].name}",
                        )
                        chosen_away_parity = ac2.selectbox(
                            "Visiting (Away) Team Lanes",
                            options=parity_options,
                            index=parity_options.index(away_lanes_parity),
                        )

                        if st.form_submit_button("Save Home / Away Teams & Lanes", type="primary"):
                            if chosen_home_id == chosen_away_id and len(team_ids_list) > 1:
                                st.warning("Home Team and Visiting Team are set to the same team.")
                            if chosen_home_parity == chosen_away_parity:
                                chosen_away_parity = (
                                    "Even Lanes (2, 4, 6...)"
                                    if chosen_home_parity.startswith("Odd")
                                    else "Odd Lanes (1, 3, 5...)"
                                )
                            st.session_state[f"meet_home_team_id_{selected_meet.id}"] = chosen_home_id
                            st.session_state[f"meet_away_team_id_{selected_meet.id}"] = chosen_away_id
                            st.session_state[f"meet_home_parity_{selected_meet.id}"] = chosen_home_parity
                            st.session_state[f"meet_away_parity_{selected_meet.id}"] = chosen_away_parity

                            if chosen_home_parity.startswith("Odd"):
                                st.session_state[f"odd_lanes_team_{selected_meet.id}"] = team_map[chosen_home_id]
                                st.session_state[f"even_lanes_team_{selected_meet.id}"] = team_map[chosen_away_id]
                            else:
                                st.session_state[f"odd_lanes_team_{selected_meet.id}"] = team_map[chosen_away_id]
                                st.session_state[f"even_lanes_team_{selected_meet.id}"] = team_map[chosen_home_id]

                            st.success(
                                f"Saved: **Home:** {team_map[chosen_home_id].code} ({chosen_home_parity}) · "
                                f"**Away:** {team_map[chosen_away_id].code} ({chosen_away_parity})."
                            )
                            st.rerun()

                    home_team_cfg = team_map[st.session_state[f"meet_home_team_id_{selected_meet.id}"]]
                    away_team_cfg = team_map[st.session_state[f"meet_away_team_id_{selected_meet.id}"]]
                    home_lanes_parity = st.session_state[f"meet_home_parity_{selected_meet.id}"]
                    away_lanes_parity = st.session_state[f"meet_away_parity_{selected_meet.id}"]

            st.divider()
            if active_user and selected_org and selected_season:
                with st.form("meet_center_create_meet"):
                    meet_name = st.text_input("New Meet Title", placeholder="e.g., GAR vs. Opponent Dual Meet")
                    c1, c2, c3 = st.columns(3)
                    m_date = c1.date_input("Meet Date", value=date.today())
                    course = c2.selectbox("Course", options=[c.value for c in CourseType], index=0)
                    lanes = c3.number_input("Lanes", min_value=4, max_value=8, value=6)
                    if st.form_submit_button("Create Dual Meet", type="primary") and meet_name.strip():
                        meet = repo.create_meet(
                            actor_user_id=active_user.id,
                            season_id=selected_season.id,
                            host_org_id=selected_org.id,
                            name=meet_name,
                            meet_date=m_date,
                            course=CourseType(course),
                            lane_count=int(lanes),
                        )
                        st.session_state["selected_meet_id"] = meet.id
                        st.rerun()

        if not selected_meet:
            for t in (tab_entries, tab_live, tab_officials, tab_reports):
                with t:
                    st.info("Create or select an Active Meet in the top bar first.")
        else:
            athlete_ids_by_team: dict[int, set[int]] = {}
            team_id_by_athlete: dict[int, int] = {}
            for sr in season_rosters:
                athlete_ids_by_team.setdefault(sr.team_id, set()).add(sr.athlete_id)
                team_id_by_athlete.setdefault(sr.athlete_id, sr.team_id)

            relay_meta_by_entry: dict[int, dict] = {}
            decision_meta_by_entry: dict[int, dict] = {}
            for log in meet_audit_logs:
                if log.entity_id and log.entity_id.isdigit():
                    eid = int(log.entity_id)
                    details = log.details or {}
                    if details.get("meet_id") == selected_meet.id:
                        if log.action == "meet.relay_squad_saved":
                            relay_meta_by_entry[eid] = {
                                "squad": details.get("squad", "A"),
                                "member_ids": details.get("member_ids", []),
                            }
                        elif log.action == "meet.result_decision_note":
                            decision_meta_by_entry[eid] = {
                                "is_jd": bool(details.get("is_jd", False)),
                                "decision_note": str(details.get("decision_note", "")),
                            }

            heat_lane_overrides: dict[int, dict[str, int]] = st.session_state.setdefault(
                f"heat_lane_overrides_meet_{selected_meet.id}", {}
            )
            jd_overrides: dict[int, int] = st.session_state.setdefault(
                f"jd_overrides_meet_{selected_meet.id}", {}
            )
            place_overrides: dict[int, int] = st.session_state.setdefault(
                f"place_overrides_meet_{selected_meet.id}", {}
            )
            points_overrides: dict[int, Decimal] = st.session_state.setdefault(
                f"points_overrides_meet_{selected_meet.id}", {}
            )
            decision_notes_overrides: dict[int, str] = st.session_state.setdefault(
                f"decision_notes_meet_{selected_meet.id}", {}
            )

            auto_squad_counter: dict[tuple[int, str], int] = {}
            squad_letters = ["A", "B", "C", "D"]

            candidates: list[EntryCandidate] = []
            for e in db_entries:
                t = team_map.get(e.team_id)
                t_code = t.code if t else "TEAM"
                a = athlete_map.get(e.athlete_id) if e.athlete_id else None
                spec = EVENT_BY_CODE.get(e.event_code)
                is_relay = spec.is_relay if spec else e.is_relay

                if is_relay:
                    meta = relay_meta_by_entry.get(e.id)
                    if meta:
                        squad = meta["squad"]
                        relay_members = [int(mid) for mid in meta.get("member_ids", []) if int(mid) in athlete_map]
                    else:
                        idx = auto_squad_counter.get((e.team_id, e.event_code), 0)
                        squad = squad_letters[idx] if idx < len(squad_letters) else f"#{idx + 1}"
                        auto_squad_counter[(e.team_id, e.event_code)] = idx + 1
                        relay_members = list(getattr(e, "relay_member_ids", None) or [])

                    leg_labels = [
                        f"{i + 1}. {athlete_map[mid].first_name} {athlete_map[mid].last_name}"
                        for i, mid in enumerate(relay_members)
                        if mid in athlete_map
                    ]
                    relay_title = f"{t_code} Relay {squad}"
                    if leg_labels:
                        relay_title += f" ({', '.join(leg_labels)})"

                    candidates.append(
                        EntryCandidate(
                            entry_id=e.id,
                            team_id=e.team_id,
                            team_code=t_code,
                            event_code=e.event_code,
                            athlete_id=None,
                            athlete_name=relay_title,
                            relay_label=f"{t_code} {squad}",
                            relay_member_ids=relay_members,
                            is_relay=True,
                            is_exhibition=e.is_exhibition,
                            seed_time_ms=e.seed_time_ms,
                        )
                    )
                else:
                    candidates.append(
                        EntryCandidate(
                            entry_id=e.id,
                            team_id=e.team_id,
                            team_code=t_code,
                            event_code=e.event_code,
                            athlete_id=e.athlete_id,
                            athlete_name=f"{a.first_name} {a.last_name}" if a else f"Athlete #{e.athlete_id}",
                            is_relay=False,
                            is_exhibition=e.is_exhibition,
                            seed_time_ms=e.seed_time_ms,
                        )
                    )

            def _athlete_event_counts(athlete_id: int) -> tuple[int, int]:
                indiv = 0
                relays = 0
                for c in candidates:
                    if not c.is_relay and c.athlete_id == athlete_id:
                        indiv += 1
                    elif c.is_relay and athlete_id in c.relay_member_ids:
                        relays += 1
                return indiv, indiv + relays

            def _default_seed_str(athlete_id: int, ev_code: str, is_diving: bool) -> str:
                if is_diving:
                    return ""
                best_ms = best_time_ms_by_ath_ev.get((athlete_id, ev_code))
                return format_time_ms(best_ms) if best_ms else "NT"

            def _resolve_seed_ms(
                seed_text: str,
                *,
                athlete_id: int,
                ev_code: str,
                is_diving: bool,
                imported_seed_ms: int | None = None,
            ) -> int | None:
                if is_diving:
                    return None
                if imported_seed_ms is not None:
                    return imported_seed_ms
                cleaned = (seed_text or "").strip()
                if not cleaned or cleaned.upper() == "NT":
                    return best_time_ms_by_ath_ev.get((athlete_id, ev_code))
                return parse_time_to_ms(cleaned)

            def _get_seeded_rows_for_event(
                ev_code: str,
                *,
                seeding_mode: str = "Manual / Entry Heat & Lane",
                odd_team_id: int | None = None,
                even_team_id: int | None = None,
            ) -> list[dict]:
                ev_entries = [c for c in candidates if c.event_code == ev_code]
                if not ev_entries:
                    return []

                db_by_id = {e.id: e for e in db_entries if e.event_code == ev_code}
                has_manual_slot = any(
                    (int(c.entry_id) in heat_lane_overrides)
                    or (
                        db_by_id.get(int(c.entry_id)) is not None
                        and getattr(db_by_id[int(c.entry_id)], "heat_number", None) is not None
                        and getattr(db_by_id[int(c.entry_id)], "lane_number", None) is not None
                    )
                    for c in ev_entries
                )

                if seeding_mode == "Manual / Entry Heat & Lane" or has_manual_slot:
                    rows: list[dict] = []
                    for idx, c in enumerate(ev_entries):
                        db_e = db_by_id.get(int(c.entry_id))
                        ov = heat_lane_overrides.get(int(c.entry_id), {})
                        default_heat = (idx // max(1, selected_meet.lane_count)) + 1
                        default_lane = (idx % max(1, selected_meet.lane_count)) + 1

                        heat_val = int(
                            ov.get(
                                "heat",
                                getattr(db_e, "heat_number", None)
                                if db_e is not None and getattr(db_e, "heat_number", None) is not None
                                else default_heat,
                            )
                        )
                        lane_val = int(
                            ov.get(
                                "lane",
                                getattr(db_e, "lane_number", None)
                                if db_e is not None and getattr(db_e, "lane_number", None) is not None
                                else default_lane,
                            )
                        )
                        exh_val = (
                            bool(db_e.is_exhibition)
                            if db_e is not None
                            else (bool(c.is_exhibition) or heat_val != 1)
                        )
                        rows.append(
                            {
                                "entry_id": c.entry_id,
                                "athlete_id": c.athlete_id,
                                "team_id": c.team_id,
                                "is_relay": c.is_relay,
                                "heat": heat_val,
                                "lane": lane_val,
                                "team_code": c.team_code,
                                "athlete_name": c.athlete_name,
                                "seed_time": format_time_ms(c.seed_time_ms),
                                "is_exhibition": exh_val,
                            }
                        )
                    rows.sort(key=lambda item: (int(item["heat"]), int(item["lane"])))
                    return rows

                if seeding_mode == "Dual-Meet Odd / Even Lanes" and odd_team_id is not None:
                    rows = assign_dual_meet_odd_even_lanes(
                        ev_entries,
                        odd_team_id=odd_team_id,
                        even_team_id=even_team_id,
                        lane_count=selected_meet.lane_count,
                    )
                else:
                    rows = assign_center_out_lanes(ev_entries, lane_count=selected_meet.lane_count)

                cand_map = {int(c.entry_id): c for c in ev_entries}
                for r in rows:
                    eid = int(r["entry_id"])
                    db_e = db_by_id.get(eid)
                    c_obj = cand_map.get(eid)
                    if db_e is not None:
                        r["is_exhibition"] = bool(db_e.is_exhibition)
                    if c_obj is not None:
                        r["athlete_id"] = c_obj.athlete_id
                        r["team_id"] = c_obj.team_id
                        r["is_relay"] = c_obj.is_relay

                rows.sort(key=lambda item: (int(item["heat"]), int(item["lane"])))
                return rows

            cfg_odd_team = (
                home_team_cfg
                if (home_team_cfg and home_lanes_parity.startswith("Odd"))
                else away_team_cfg
            )
            cfg_even_team = (
                away_team_cfg
                if (home_team_cfg and home_lanes_parity.startswith("Odd"))
                else home_team_cfg
            )

            meet_team_ids_ordered: list[int] = []
            for cfg_t in (home_team_cfg, away_team_cfg):
                if cfg_t is not None and cfg_t.id in team_map and cfg_t.id not in meet_team_ids_ordered:
                    meet_team_ids_ordered.append(cfg_t.id)
            for e in db_entries:
                if e.team_id in team_map and e.team_id not in meet_team_ids_ordered:
                    meet_team_ids_ordered.append(e.team_id)
            meet_teams = [team_map[tid] for tid in meet_team_ids_ordered] or teams
            meet_team_id_set = {t.id for t in meet_teams}

            with tab_entries:
                if active_user and not selected_meet.is_locked and meet_teams:
                    with st.expander("1. Event Lane-by-Lane Seeding (Select Swimmer Per Lane)", expanded=True):
                        ev_top1, ev_top2, ev_top3 = st.columns([2.1, 0.8, 1.3])
                        lane_ev = ev_top1.selectbox(
                            "Select Event",
                            options=[ev for ev in MIAA_STANDARD_EVENTS if not ev.is_relay],
                            format_func=lambda ev: f"#{ev.event_number} · {ev.name}",
                            key=f"lane_builder_event_{selected_meet.id}",
                        )
                        lane_heat = int(
                            ev_top2.number_input(
                                "Heat",
                                min_value=1,
                                max_value=12,
                                value=1,
                                key=f"lane_builder_heat_{selected_meet.id}",
                            )
                        )
                        team_filter_opts: list[Team | None] = [None] + meet_teams
                        lane_team_filter = ev_top3.selectbox(
                            "Swimmer Filter",
                            options=team_filter_opts,
                            format_func=lambda t: "All Meet Teams (Eligible Gender)" if t is None else f"{t.code} — {t.name}",
                            key=f"lane_builder_team_filter_{selected_meet.id}",
                        )
                        default_exh_for_heat = lane_heat != 1

                        def _ev_gender_ok(ath: Athlete) -> bool:
                            if ath.gender is None or ath.gender == "X":
                                return True
                            if lane_ev.gender == "B":
                                return ath.gender == "M"
                            if lane_ev.gender == "G":
                                return ath.gender == "F"
                            return True

                        if lane_team_filter is not None:
                            allowed_ids = athlete_ids_by_team.get(lane_team_filter.id, set())
                            eligible_pool = [a for a in athletes if a.id in allowed_ids and _ev_gender_ok(a)]
                        else:
                            meet_allowed_ids: set[int] = set()
                            for tid in meet_team_id_set:
                                meet_allowed_ids.update(athlete_ids_by_team.get(tid, set()))
                            eligible_pool = [a for a in athletes if a.id in meet_allowed_ids and _ev_gender_ok(a)]

                        existing_ev_rows = _get_seeded_rows_for_event(
                            lane_ev.code,
                            seeding_mode=st.session_state.get(
                                f"seeding_mode_{selected_meet.id}", "Manual / Entry Heat & Lane"
                            ),
                        )
                        heat_lane_existing: dict[int, dict] = {}
                        for r in existing_ev_rows:
                            if int(r["heat"]) == lane_heat and not r.get("is_relay"):
                                heat_lane_existing[int(r["lane"])] = r

                        pool_by_id = {a.id: a for a in eligible_pool}
                        for r in heat_lane_existing.values():
                            aid_ex = r.get("athlete_id")
                            if aid_ex and aid_ex in athlete_map and aid_ex not in pool_by_id:
                                eligible_pool.append(athlete_map[aid_ex])
                                pool_by_id[aid_ex] = athlete_map[aid_ex]

                        swimmer_dropdown_opts: list[Athlete | None] = [None] + eligible_pool
                        swimmer_dropdown_ids = [None] + [a.id for a in eligible_pool]

                        def _fmt_lane_swimmer(a: Athlete | None) -> str:
                            if a is None:
                                return "-- Empty Lane --"
                            t_id = team_id_by_athlete.get(a.id)
                            t_cd = team_map[t_id].code if (t_id and t_id in team_map) else "—"
                            ind_c, tot_c = _athlete_event_counts(a.id)
                            best_ms = best_time_ms_by_ath_ev.get((a.id, lane_ev.code))
                            best_str = f" · PR {format_time_ms(best_ms)}" if best_ms else ""
                            return f"{a.last_name}, {a.first_name} ({t_cd} · {ind_c}/2 ind, {tot_c}/4 tot{best_str})"

                        heat_note = (
                            " (Heat 2+ defaults to **EXH** automatically)"
                            if default_exh_for_heat
                            else ""
                        )
                        st.caption(
                            f"Assign swimmers to lanes for **#{lane_ev.event_number} · {lane_ev.name} — Heat {lane_heat}**{heat_note} "
                            "(defaults to swimmer's DB best time or NT; manual times override):",
                        )

                        with st.form(key=f"lane_builder_form_{selected_meet.id}_{lane_ev.code}_h{lane_heat}"):
                            lb_hdr = st.columns([0.7, 2.7, 1.1, 0.7])
                            lb_hdr[0].caption("Lane")
                            lb_hdr[1].caption("Swimmer")
                            lb_hdr[2].caption("Seed Time / Pts")
                            lb_hdr[3].caption("EXH")

                            lane_selections: dict[int, tuple[Athlete | None, str, bool]] = {}
                            for ln in range(1, selected_meet.lane_count + 1):
                                cur_slot = heat_lane_existing.get(ln)
                                cur_ath_id = cur_slot.get("athlete_id") if cur_slot else None
                                default_idx = (
                                    swimmer_dropdown_ids.index(cur_ath_id)
                                    if cur_ath_id in swimmer_dropdown_ids
                                    else 0
                                )
                                if cur_slot:
                                    default_seed = cur_slot["seed_time"]
                                elif cur_ath_id is not None:
                                    default_seed = _default_seed_str(cur_ath_id, lane_ev.code, lane_ev.is_diving)
                                else:
                                    default_seed = "NT"
                                default_exh = (
                                    bool(cur_slot["is_exhibition"])
                                    if cur_slot
                                    else default_exh_for_heat
                                )

                                lane_team_hint = ""
                                if cfg_odd_team and cfg_even_team:
                                    owner_code = cfg_odd_team.code if (ln % 2 == 1) else cfg_even_team.code
                                    lane_team_hint = f" · `{owner_code}`"

                                lc = st.columns([0.7, 2.7, 1.1, 0.7])
                                lc[0].markdown(f"**Lane {ln}**{lane_team_hint}")
                                chosen_ath = lc[1].selectbox(
                                    f"Lane {ln} Swimmer",
                                    options=swimmer_dropdown_opts,
                                    index=default_idx,
                                    format_func=_fmt_lane_swimmer,
                                    key=f"lb_swimmer_{selected_meet.id}_{lane_ev.code}_h{lane_heat}_l{ln}",
                                    label_visibility="collapsed",
                                )
                                seed_in = lc[2].text_input(
                                    f"Lane {ln} Seed",
                                    value=default_seed,
                                    disabled=lane_ev.is_diving,
                                    key=f"lb_seed_{selected_meet.id}_{lane_ev.code}_h{lane_heat}_l{ln}",
                                    label_visibility="collapsed",
                                )
                                exh_in = lc[3].checkbox(
                                    "EXH",
                                    value=default_exh,
                                    key=f"lb_exh_{selected_meet.id}_{lane_ev.code}_h{lane_heat}_l{ln}",
                                )
                                lane_selections[ln] = (chosen_ath, seed_in, exh_in)

                            submitted_lane_grid = st.form_submit_button(
                                f"Save Heat {lane_heat} Lane Assignments",
                                type="primary",
                            )

                        if submitted_lane_grid:
                            chosen_ids = [ath.id for ath, _, _ in lane_selections.values() if ath is not None]
                            if len(chosen_ids) != len(set(chosen_ids)):
                                st.error("The same swimmer is selected in multiple lanes of this heat.")
                            else:
                                updated_slots: list[tuple[int, int, int]] = []
                                removed_eids: list[int] = []

                                with repo.session() as session:
                                    ev_db_entries = list(
                                        session.scalars(
                                            select(Entry).where(
                                                Entry.meet_id == selected_meet.id,
                                                Entry.event_code == lane_ev.code,
                                                Entry.is_relay.is_(False),
                                            )
                                        ).all()
                                    )
                                    ev_entry_ids = [e.id for e in ev_db_entries]
                                    existing_res_by_eid = (
                                        {
                                            res.entry_id: res
                                            for res in session.scalars(
                                                select(OfficialResult).where(
                                                    OfficialResult.meet_id == selected_meet.id,
                                                    OfficialResult.entry_id.in_(ev_entry_ids),
                                                )
                                            ).all()
                                        }
                                        if ev_entry_ids
                                        else {}
                                    )
                                    entry_by_athlete = {e.athlete_id: e for e in ev_db_entries if e.athlete_id}

                                    def _delete_entry_and_result(target_eid: int) -> None:
                                        res_obj = existing_res_by_eid.pop(target_eid, None)
                                        if res_obj is not None:
                                            session.delete(res_obj)
                                        ent_obj = next((e for e in ev_db_entries if e.id == target_eid), None)
                                        if ent_obj is not None:
                                            session.delete(ent_obj)
                                        removed_eids.append(target_eid)

                                    for ln, (ath_obj, seed_txt, is_exh_flag) in lane_selections.items():
                                        prev_slot = heat_lane_existing.get(ln)
                                        effective_exh = bool(is_exh_flag or lane_heat != 1)
                                        if ath_obj is None:
                                            if prev_slot is not None:
                                                _delete_entry_and_result(int(prev_slot["entry_id"]))
                                        else:
                                            if prev_slot is not None and prev_slot.get("athlete_id") != ath_obj.id:
                                                _delete_entry_and_result(int(prev_slot["entry_id"]))

                                            existing_ath_entry = entry_by_athlete.get(ath_obj.id)
                                            seed_ms_val = _resolve_seed_ms(
                                                seed_txt,
                                                athlete_id=ath_obj.id,
                                                ev_code=lane_ev.code,
                                                is_diving=lane_ev.is_diving,
                                            )
                                            resolved_team_id = team_id_by_athlete.get(
                                                ath_obj.id,
                                                lane_team_filter.id
                                                if lane_team_filter
                                                else (home_team_cfg.id if home_team_cfg else meet_teams[0].id),
                                            )
                                            if existing_ath_entry is not None:
                                                existing_ath_entry.team_id = resolved_team_id
                                                existing_ath_entry.is_exhibition = effective_exh
                                                existing_ath_entry.seed_time_ms = seed_ms_val
                                                if hasattr(existing_ath_entry, "heat_number"):
                                                    existing_ath_entry.heat_number = lane_heat
                                                if hasattr(existing_ath_entry, "lane_number"):
                                                    existing_ath_entry.lane_number = ln
                                                updated_slots.append((existing_ath_entry.id, lane_heat, ln))
                                            else:
                                                new_ent = Entry(
                                                    meet_id=selected_meet.id,
                                                    team_id=resolved_team_id,
                                                    athlete_id=ath_obj.id,
                                                    event_code=lane_ev.code,
                                                    is_relay=False,
                                                    is_exhibition=effective_exh,
                                                    seed_time_ms=seed_ms_val,
                                                )
                                                if hasattr(new_ent, "heat_number"):
                                                    new_ent.heat_number = lane_heat
                                                if hasattr(new_ent, "lane_number"):
                                                    new_ent.lane_number = ln
                                                session.add(new_ent)
                                                session.flush()
                                                updated_slots.append((new_ent.id, lane_heat, ln))

                                    session.commit()

                                for r_eid in removed_eids:
                                    heat_lane_overrides.pop(r_eid, None)
                                    jd_overrides.pop(r_eid, None)
                                    place_overrides.pop(r_eid, None)
                                    points_overrides.pop(r_eid, None)
                                    decision_notes_overrides.pop(r_eid, None)

                                for u_eid, h_num, l_num in updated_slots:
                                    heat_lane_overrides[u_eid] = {"heat": h_num, "lane": l_num}

                                st.success(
                                    f"Saved Heat {lane_heat} lane assignments for #{lane_ev.event_number} · {lane_ev.name}."
                                )
                                st.rerun()

                    with st.expander("2. Individual Event Checkboxes (By Swimmer)", expanded=False):
                        sw_c1, sw_c2 = st.columns([1.4, 2.0])
                        default_m_idx = (
                            meet_teams.index(home_team_cfg)
                            if (home_team_cfg and home_team_cfg in meet_teams)
                            else 0
                        )
                        matrix_team = sw_c1.selectbox(
                            "Entry Team",
                            options=meet_teams,
                            index=default_m_idx,
                            format_func=lambda t: f"{t.name} ({t.code})",
                            key="matrix_entry_team",
                        )
                        roster_ids = athlete_ids_by_team.get(matrix_team.id, set())
                        team_athletes = [a for a in athletes if a.id in roster_ids] if roster_ids else []

                        if not team_athletes:
                            st.info(
                                f"No active athletes found on **{matrix_team.name} ({matrix_team.code})** for this season. "
                                "Switch to this team in **Team Center** to add or import its swimmers first."
                            )
                        else:
                            matrix_athlete = sw_c2.selectbox(
                                "Select Swimmer",
                                options=team_athletes,
                                format_func=lambda a: f"{a.last_name}, {a.first_name} ({a.gender or '?'})",
                                key="matrix_entry_athlete",
                            )

                            existing_indiv_by_code = {
                                c.event_code: c
                                for c in candidates
                                if not c.is_relay and c.athlete_id == matrix_athlete.id
                            }
                            cur_indiv, cur_total = _athlete_event_counts(matrix_athlete.id)

                            def _gender_matches(ev_gender: str) -> bool:
                                if matrix_athlete.gender is None or matrix_athlete.gender == "X":
                                    return True
                                if matrix_athlete.gender == "M":
                                    return ev_gender == "B"
                                if matrix_athlete.gender == "F":
                                    return ev_gender == "G"
                                return True

                            indiv_events = [
                                ev for ev in MIAA_STANDARD_EVENTS if not ev.is_relay and _gender_matches(ev.gender)
                            ]

                            selected_event_seeds: dict[str, str] = {}
                            selected_event_exh: dict[str, bool] = {}
                            selected_event_heats: dict[str, int] = {}
                            selected_event_lanes: dict[str, int] = {}
                            checked_indiv_events: list[str] = []

                            st.markdown("**Check individual events (pre-filled with DB best time or NT; Heat 2+ defaults to EXH):**")
                            hdr_cols = st.columns([2.2, 0.75, 0.75, 1.05, 0.65, 0.65])
                            hdr_cols[0].caption("Event")
                            hdr_cols[1].caption("Heat")
                            hdr_cols[2].caption("Lane")
                            hdr_cols[3].caption("Seed Time / Pts")
                            hdr_cols[4].caption("EXH")
                            hdr_cols[5].caption("Type")

                            for ev in indiv_events:
                                r_cols = st.columns([2.2, 0.75, 0.75, 1.05, 0.65, 0.65])
                                existing_entry = existing_indiv_by_code.get(ev.code)
                                already_in = existing_entry is not None
                                existing_suffix = (
                                    " *(already entered — EXH)*"
                                    if (existing_entry and existing_entry.is_exhibition)
                                    else " *(already entered)*"
                                    if already_in
                                    else ""
                                )
                                is_checked = r_cols[0].checkbox(
                                    f"#{ev.event_number} · {ev.name}{existing_suffix}",
                                    value=False,
                                    disabled=already_in,
                                    key=f"chk_ind_{selected_meet.id}_{matrix_athlete.id}_{ev.code}",
                                )
                                heat_val = int(
                                    r_cols[1].number_input(
                                        f"Heat for {ev.code}",
                                        min_value=1,
                                        max_value=12,
                                        value=1,
                                        disabled=not is_checked,
                                        key=f"heat_ind_{selected_meet.id}_{matrix_athlete.id}_{ev.code}",
                                        label_visibility="collapsed",
                                    )
                                )
                                lane_val = int(
                                    r_cols[2].number_input(
                                        f"Lane for {ev.code}",
                                        min_value=1,
                                        max_value=selected_meet.lane_count,
                                        value=1,
                                        disabled=not is_checked,
                                        key=f"lane_ind_{selected_meet.id}_{matrix_athlete.id}_{ev.code}",
                                        label_visibility="collapsed",
                                    )
                                )
                                row_default_seed = _default_seed_str(matrix_athlete.id, ev.code, ev.is_diving)
                                seed_val = r_cols[3].text_input(
                                    f"Seed for {ev.code}",
                                    value=row_default_seed,
                                    disabled=not is_checked or ev.is_diving,
                                    key=f"seed_ind_{selected_meet.id}_{matrix_athlete.id}_{ev.code}",
                                    label_visibility="collapsed",
                                )
                                default_row_exh = (
                                    existing_entry.is_exhibition
                                    if existing_entry
                                    else (heat_val != 1)
                                )
                                is_ev_exh = r_cols[4].checkbox(
                                    "EXH",
                                    value=default_row_exh,
                                    disabled=not is_checked,
                                    key=f"exh_ind_{selected_meet.id}_{matrix_athlete.id}_{ev.code}_h{heat_val}",
                                )
                                r_cols[5].caption("Diving" if ev.is_diving else "Swim")
                                if is_checked and not already_in:
                                    checked_indiv_events.append(ev.code)
                                    selected_event_seeds[ev.code] = seed_val
                                    selected_event_exh[ev.code] = bool(is_ev_exh or heat_val != 1)
                                    selected_event_heats[ev.code] = heat_val
                                    selected_event_lanes[ev.code] = lane_val

                            proj_indiv = cur_indiv + len(checked_indiv_events)
                            proj_total = cur_total + len(checked_indiv_events)
                            st.caption(
                                f"Swimmer Event Load after save: **{proj_indiv}/2 Individual** · "
                                f"**{proj_total}/4 Total Events**"
                            )
                            if proj_indiv > 2 or proj_total > 4:
                                st.warning("Heads up: This selection exceeds standard NFHS per-swimmer entry limits.")

                            if st.button("Save Individual Events", type="primary", key="save_checkbox_entries"):
                                if not checked_indiv_events:
                                    st.info("Check at least one event above before saving.")
                                else:
                                    created_slots: list[tuple[int, int, int]] = []
                                    with repo.session() as session:
                                        for ev_code in checked_indiv_events:
                                            ev_spec = EVENT_BY_CODE[ev_code]
                                            h_num = selected_event_heats.get(ev_code, 1)
                                            l_num = selected_event_lanes.get(ev_code, 1)
                                            new_ent = Entry(
                                                meet_id=selected_meet.id,
                                                team_id=matrix_team.id,
                                                athlete_id=matrix_athlete.id,
                                                event_code=ev_code,
                                                is_relay=False,
                                                is_exhibition=bool(selected_event_exh.get(ev_code, False) or h_num != 1),
                                                seed_time_ms=_resolve_seed_ms(
                                                    selected_event_seeds.get(ev_code, "NT"),
                                                    athlete_id=matrix_athlete.id,
                                                    ev_code=ev_code,
                                                    is_diving=ev_spec.is_diving,
                                                ),
                                            )
                                            if hasattr(new_ent, "heat_number"):
                                                new_ent.heat_number = h_num
                                            if hasattr(new_ent, "lane_number"):
                                                new_ent.lane_number = l_num
                                            session.add(new_ent)
                                            session.flush()
                                            created_slots.append((new_ent.id, h_num, l_num))
                                        session.commit()

                                    for eid_new, h_num, l_num in created_slots:
                                        heat_lane_overrides[eid_new] = {"heat": h_num, "lane": l_num}

                                    st.success(
                                        f"Added {len(checked_indiv_events)} individual event(s) for "
                                        f"{matrix_athlete.first_name} {matrix_athlete.last_name}."
                                    )
                                    st.rerun()

                    with st.expander("3. Relay Squad Builder (A, B, C, D — Select 4 Swimmers)", expanded=True):
                        rc1, rc2, rc3, rc4, rc5 = st.columns([1.25, 1.7, 0.75, 0.9, 0.8])
                        default_r_idx = (
                            meet_teams.index(home_team_cfg)
                            if (home_team_cfg and home_team_cfg in meet_teams)
                            else 0
                        )
                        relay_team = rc1.selectbox(
                            "Relay Team",
                            options=meet_teams,
                            index=default_r_idx,
                            format_func=lambda t: f"{t.name} ({t.code})",
                            key="relay_squad_team",
                        )
                        relay_ev = rc2.selectbox(
                            "Relay Event",
                            options=[ev for ev in MIAA_STANDARD_EVENTS if ev.is_relay],
                            format_func=lambda ev: f"#{ev.event_number} · {ev.name}",
                            key="relay_squad_event",
                        )
                        relay_squad = rc3.selectbox(
                            "Relay Squad",
                            options=["A", "B", "C", "D"],
                            key="relay_squad_letter",
                        )
                        relay_seed = rc4.text_input(
                            "Seed Time",
                            value="NT",
                            key="relay_squad_seed",
                        )

                        r_roster_ids = athlete_ids_by_team.get(relay_team.id, set())
                        eligible_relay_swimmers = [
                            a
                            for a in athletes
                            if a.id in r_roster_ids
                            and (
                                a.gender is None
                                or a.gender == "X"
                                or (relay_ev.gender == "B" and a.gender == "M")
                                or (relay_ev.gender == "G" and a.gender == "F")
                            )
                        ]

                        existing_squad_entry: Entry | None = None
                        existing_legs: list[int] = []
                        for c in candidates:
                            if (
                                c.is_relay
                                and c.team_id == relay_team.id
                                and c.event_code == relay_ev.code
                                and c.relay_label == f"{relay_team.code} {relay_squad}"
                            ):
                                existing_squad_entry = next(
                                    (e for e in db_entries if e.id == c.entry_id), None
                                )
                                existing_legs = list(c.relay_member_ids)
                                break

                        default_relay_lane = 1
                        if existing_squad_entry is not None:
                            ov_rel = heat_lane_overrides.get(int(existing_squad_entry.id), {})
                            db_rel_ln = getattr(existing_squad_entry, "lane_number", None)
                            raw_ln = ov_rel.get("lane", db_rel_ln if db_rel_ln is not None else 1)
                            default_relay_lane = max(1, min(selected_meet.lane_count, int(raw_ln)))

                        lane_choices = list(range(1, selected_meet.lane_count + 1))
                        relay_lane = int(
                            rc5.selectbox(
                                "Lane",
                                options=lane_choices,
                                index=lane_choices.index(default_relay_lane),
                                format_func=lambda ln: f"Lane {ln}",
                                key=f"relay_squad_lane_{selected_meet.id}_{relay_team.id}_{relay_ev.code}_{relay_squad}",
                            )
                        )

                        if not eligible_relay_swimmers:
                            st.info(
                                f"No eligible swimmers on **{relay_team.name} ({relay_team.code})** for {relay_ev.name}."
                            )
                        else:
                            swimmer_options: list[Athlete | None] = [None] + eligible_relay_swimmers
                            option_ids = [None] + [a.id for a in eligible_relay_swimmers]

                            def _fmt_leg_swimmer(a: Athlete | None) -> str:
                                if a is None:
                                    return "-- Select Swimmer --"
                                _, tot_c = _athlete_event_counts(a.id)
                                return f"{a.last_name}, {a.first_name} ({tot_c}/4 events)"

                            leg_cols = st.columns(4)
                            selected_legs: list[Athlete | None] = []
                            for leg_idx in range(4):
                                default_id = existing_legs[leg_idx] if leg_idx < len(existing_legs) else None
                                default_idx = option_ids.index(default_id) if default_id in option_ids else 0
                                chosen = leg_cols[leg_idx].selectbox(
                                    f"Leg {leg_idx + 1}",
                                    options=swimmer_options,
                                    index=default_idx,
                                    format_func=_fmt_leg_swimmer,
                                    key=f"relay_leg_{selected_meet.id}_{relay_team.id}_{relay_ev.code}_{relay_squad}_{leg_idx}",
                                )
                                selected_legs.append(chosen)

                            ex_col, btn_col = st.columns([1.2, 1.8])
                            relay_exh = ex_col.checkbox(
                                "Exhibition Relay",
                                value=existing_squad_entry.is_exhibition if existing_squad_entry else False,
                                key=f"relay_exh_{selected_meet.id}_{relay_team.id}_{relay_ev.code}_{relay_squad}",
                            )

                            if btn_col.button(
                                f"Save {relay_team.code} Relay {relay_squad}",
                                type="primary",
                                key="save_relay_squad_btn",
                            ):
                                chosen_ids = [a.id for a in selected_legs if a is not None]
                                if len(chosen_ids) != 4:
                                    st.error("Please select all 4 swimmers (Legs 1–4) for the relay.")
                                elif len(set(chosen_ids)) != 4:
                                    st.error("A swimmer cannot swim multiple legs on the same relay.")
                                else:
                                    seed_ms = parse_time_to_ms(relay_seed)
                                    saved_heat = 1
                                    if existing_squad_entry is not None:
                                        ov_cur = heat_lane_overrides.get(int(existing_squad_entry.id), {})
                                        db_h = getattr(existing_squad_entry, "heat_number", None)
                                        saved_heat = int(ov_cur.get("heat", db_h if db_h is not None else 1))

                                    with repo.session() as session:
                                        if existing_squad_entry is not None:
                                            db_rel = session.get(Entry, existing_squad_entry.id)
                                            if db_rel is not None:
                                                db_rel.is_exhibition = relay_exh
                                                db_rel.seed_time_ms = seed_ms
                                                if hasattr(db_rel, "heat_number") and getattr(db_rel, "heat_number", None) is None:
                                                    db_rel.heat_number = saved_heat
                                                if hasattr(db_rel, "lane_number"):
                                                    db_rel.lane_number = relay_lane
                                                target_entry_id = db_rel.id
                                            else:
                                                target_entry_id = existing_squad_entry.id
                                        else:
                                            new_rel = Entry(
                                                meet_id=selected_meet.id,
                                                team_id=relay_team.id,
                                                athlete_id=None,
                                                event_code=relay_ev.code,
                                                is_relay=True,
                                                is_exhibition=relay_exh,
                                                seed_time_ms=seed_ms,
                                            )
                                            if hasattr(new_rel, "heat_number"):
                                                new_rel.heat_number = saved_heat
                                            if hasattr(new_rel, "lane_number"):
                                                new_rel.lane_number = relay_lane
                                            session.add(new_rel)
                                            session.flush()
                                            target_entry_id = new_rel.id

                                        repo.record_audit(
                                            session,
                                            action="meet.relay_squad_saved",
                                            entity_type="entry",
                                            entity_id=target_entry_id,
                                            org_id=selected_meet.host_org_id,
                                            actor_user_id=active_user.id,
                                            details={
                                                "meet_id": selected_meet.id,
                                                "team_id": relay_team.id,
                                                "event_code": relay_ev.code,
                                                "squad": relay_squad,
                                                "lane": relay_lane,
                                                "member_ids": chosen_ids,
                                            },
                                        )
                                        session.commit()

                                    heat_lane_overrides[int(target_entry_id)] = {
                                        "heat": saved_heat,
                                        "lane": relay_lane,
                                    }
                                    st.success(
                                        f"Saved {relay_team.code} Relay {relay_squad} in **Lane {relay_lane}** for {relay_ev.name}."
                                    )
                                    st.rerun()

                    with st.expander("4. Import Visiting Team Roster & Entries (.hy3 / .cl2)", expanded=False):
                        from importers.hytek_entries_importer import parse_hy3_or_cl2_entries

                        hy_file = st.file_uploader(
                            "Upload HY-TEK Meet Entries File (.hy3 or .cl2)",
                            type=["hy3", "cl2", "sd3", "txt"],
                            key=f"hytek_entry_upload_{selected_meet.id}",
                        )
                        if hy_file is not None:
                            raw_upload = hy_file.getvalue().decode("utf-8", errors="replace")
                            parsed_hy = parse_hy3_or_cl2_entries(raw_upload)
                            total_hy_entries = sum(len(s.entries) for s in parsed_hy.swimmers)
                            st.info(
                                f"Detected **{parsed_hy.format_type}** · Team: **{parsed_hy.team_code or 'VIS'}** "
                                f"({parsed_hy.team_name or 'Visiting Team'}) · "
                                f"**{len(parsed_hy.swimmers)}** swimmers · **{total_hy_entries}** event entries."
                            )

                            ev_by_num = {ev.event_number: ev for ev in MIAA_STANDARD_EVENTS}
                            vis_code_input = (
                                st.text_input(
                                    "Visiting Team Code",
                                    value=parsed_hy.team_code or (away_team_cfg.code if away_team_cfg else "VIS"),
                                    max_chars=8,
                                    key=f"hy_vis_code_{selected_meet.id}",
                                )
                                .strip()
                                .upper()
                            )
                            vis_name_input = st.text_input(
                                "Visiting Team Name",
                                value=parsed_hy.team_name or f"{vis_code_input} Swim Team",
                                key=f"hy_vis_name_{selected_meet.id}",
                            ).strip()

                            if st.button(
                                "Import Visiting Team & Entries into Meet",
                                type="primary",
                                key=f"hy_import_btn_{selected_meet.id}",
                            ):
                                added_athletes = 0
                                added_entries = 0
                                skipped_unmapped = 0
                                imported_slots: list[tuple[int, int, int]] = []

                                with repo.session() as session:
                                    vis_team = session.scalar(select(Team).where(Team.code == vis_code_input))
                                    if vis_team is None:
                                        vis_team = Team(
                                            org_id=selected_meet.host_org_id,
                                            code=vis_code_input,
                                            name=vis_name_input or vis_code_input,
                                            is_active=True,
                                        )
                                        session.add(vis_team)
                                        session.flush()

                                    existing_athletes = list(session.scalars(select(Athlete)).all())
                                    ath_lookup = {
                                        (
                                            a.last_name.strip().lower(),
                                            a.first_name.strip().lower(),
                                            getattr(a, "birth_date", None),
                                        ): a
                                        for a in existing_athletes
                                    }
                                    existing_roster_ids = {
                                        sr.athlete_id
                                        for sr in session.scalars(
                                            select(SeasonRoster).where(
                                                SeasonRoster.season_id == selected_meet.season_id,
                                                SeasonRoster.team_id == vis_team.id,
                                            )
                                        ).all()
                                    }
                                    existing_meet_entries = list(
                                        session.scalars(select(Entry).where(Entry.meet_id == selected_meet.id)).all()
                                    )
                                    existing_entry_keys = {
                                        (e.athlete_id, e.event_code) for e in existing_meet_entries
                                    }
                                    event_entry_counts: dict[str, int] = {}
                                    for e in existing_meet_entries:
                                        event_entry_counts[e.event_code] = event_entry_counts.get(e.event_code, 0) + 1

                                    for sw in parsed_hy.swimmers:
                                        key = (
                                            sw.last_name.strip().lower(),
                                            sw.first_name.strip().lower(),
                                            getattr(sw, "birth_date", None),
                                        )
                                        ath = ath_lookup.get(key)
                                        if ath is None:
                                            ath_kwargs = dict(
                                                primary_org_id=selected_meet.host_org_id,
                                                first_name=sw.first_name or "Swimmer",
                                                last_name=sw.last_name or "Unknown",
                                                gender=sw.gender,
                                                is_active=True,
                                            )
                                            if hasattr(Athlete, "birth_date"):
                                                ath_kwargs["birth_date"] = getattr(sw, "birth_date", None)
                                            ath = Athlete(**ath_kwargs)
                                            session.add(ath)
                                            session.flush()
                                            ath_lookup[key] = ath
                                            added_athletes += 1

                                        if ath.id not in existing_roster_ids:
                                            session.add(
                                                SeasonRoster(
                                                    season_id=selected_meet.season_id,
                                                    team_id=vis_team.id,
                                                    athlete_id=ath.id,
                                                    status="active",
                                                )
                                            )
                                            existing_roster_ids.add(ath.id)

                                        for ent_row in sw.entries:
                                            mapped_ev = ev_by_num.get(ent_row.event_num) if ent_row.event_num else None
                                            if mapped_ev is None:
                                                skipped_unmapped += 1
                                                continue
                                            if (ath.id, mapped_ev.code) in existing_entry_keys:
                                                continue

                                            idx_in_ev = event_entry_counts.get(mapped_ev.code, 0)
                                            h_num = (idx_in_ev // max(1, selected_meet.lane_count)) + 1
                                            l_num = (idx_in_ev % max(1, selected_meet.lane_count)) + 1
                                            event_entry_counts[mapped_ev.code] = idx_in_ev + 1
                                            auto_exh_flag = h_num != 1

                                            resolved_seed_ms = _resolve_seed_ms(
                                                ent_row.seed_time_str,
                                                athlete_id=ath.id,
                                                ev_code=mapped_ev.code,
                                                is_diving=mapped_ev.is_diving,
                                                imported_seed_ms=ent_row.seed_time_ms,
                                            )

                                            new_imp_ent = Entry(
                                                meet_id=selected_meet.id,
                                                team_id=vis_team.id,
                                                athlete_id=ath.id,
                                                event_code=mapped_ev.code,
                                                is_relay=mapped_ev.is_relay,
                                                is_exhibition=auto_exh_flag,
                                                seed_time_ms=resolved_seed_ms,
                                            )
                                            if hasattr(new_imp_ent, "heat_number"):
                                                new_imp_ent.heat_number = h_num
                                            if hasattr(new_imp_ent, "lane_number"):
                                                new_imp_ent.lane_number = l_num
                                            session.add(new_imp_ent)
                                            session.flush()
                                            imported_slots.append((new_imp_ent.id, h_num, l_num))
                                            existing_entry_keys.add((ath.id, mapped_ev.code))
                                            added_entries += 1

                                    session.commit()

                                st.session_state[f"meet_away_team_id_{selected_meet.id}"] = vis_team.id
                                for eid_imp, h_num, l_num in imported_slots:
                                    heat_lane_overrides[eid_imp] = {"heat": h_num, "lane": l_num}

                                st.success(
                                    f"Imported **{vis_code_input}** as Visiting Team: {added_athletes} new athlete(s), "
                                    f"{added_entries} meet entry/entries added"
                                    + (f" ({skipped_unmapped} non-MIAA event # skipped)." if skipped_unmapped else ".")
                                )
                                st.rerun()

                violations = validate_nfhs_entries(candidates, lane_count=selected_meet.lane_count)
                relay_notices = get_relay_seeding_notices(candidates)
                if violations:
                    st.error("NFHS Entry-Limit Validation Warnings:")
                    for v in violations:
                        st.write(f"- {v}")
                elif candidates:
                    st.success(f"All {len(candidates)} entries pass NFHS dual-meet limits.")

                if relay_notices:
                    for notice in relay_notices:
                        st.info(notice)

                st.divider()
                st.subheader("Heat & Lane Seeding")
                sm1, sm2, sm3 = st.columns([1.4, 1.3, 1.3])
                seeding_mode = sm1.selectbox(
                    "Seeding Mode",
                    options=["Manual / Entry Heat & Lane", "Dual-Meet Odd / Even Lanes", "Center-Out (All Lanes)"],
                    key=f"seeding_mode_{selected_meet.id}",
                )
                default_odd_idx = teams.index(cfg_odd_team) if (cfg_odd_team and cfg_odd_team in teams) else 0
                odd_team = sm2.selectbox(
                    "Odd Lanes Team (1, 3, 5...)",
                    options=teams,
                    index=default_odd_idx,
                    disabled=(seeding_mode != "Dual-Meet Odd / Even Lanes"),
                    format_func=lambda t: f"{t.code} — {t.name}",
                    key=f"odd_lanes_team_{selected_meet.id}",
                )
                even_candidates = [t for t in teams if t.id != odd_team.id] or teams
                default_even_idx = (
                    even_candidates.index(cfg_even_team)
                    if (cfg_even_team and cfg_even_team in even_candidates)
                    else 0
                )
                even_team = sm3.selectbox(
                    "Even Lanes Team (2, 4, 6...)",
                    options=even_candidates,
                    index=default_even_idx,
                    disabled=(seeding_mode != "Dual-Meet Odd / Even Lanes"),
                    format_func=lambda t: f"{t.code} — {t.name}",
                    key=f"even_lanes_team_{selected_meet.id}",
                )

                ev_filter = st.selectbox(
                    "Preview Heats & Lane Seeding for Event",
                    options=MIAA_STANDARD_EVENTS,
                    format_func=lambda ev: f"#{ev.event_number} · {ev.name}",
                    key="seed_preview_event",
                )
                seeded = _get_seeded_rows_for_event(
                    ev_filter.code,
                    seeding_mode=seeding_mode,
                    odd_team_id=odd_team.id,
                    even_team_id=even_team.id,
                )

                if seeded:
                    heat_numbers = sorted({int(r["heat"]) for r in seeded})
                    st.caption(f"Total Heats in Event: **{len(heat_numbers)}** ({', '.join(f'Heat {h}' for h in heat_numbers)})")
                    display_seeded = [
                        {
                            "Heat": r["heat"],
                            "Lane": r["lane"],
                            "Team": r["team_code"],
                            "Athlete / Relay": r["athlete_name"],
                            "Seed Time": r["seed_time"],
                            "EXH": r["is_exhibition"],
                        }
                        for r in seeded
                    ]
                    st.dataframe(display_seeded, width="stretch", hide_index=True)

                    if active_user and not selected_meet.is_locked:
                        with st.expander("Batch Edit or Remove Saved Entries (Heat, Lane, Seed Time, EXH)", expanded=False):
                            st.caption(
                                "Edit Heat, Lane, Seed Time, or EXH directly in the table, or check **Remove** on rows to delete."
                            )
                            batch_df_source = pd.DataFrame(
                                [
                                    {
                                        "entry_id": int(r["entry_id"]),
                                        "Team": r["team_code"],
                                        "Athlete / Relay": r["athlete_name"],
                                        "Heat": int(r["heat"]),
                                        "Lane": int(r["lane"]),
                                        "Seed Time": r["seed_time"],
                                        "EXH": bool(r["is_exhibition"]) or int(r["heat"]) != 1,
                                        "Remove": False,
                                    }
                                    for r in seeded
                                ]
                            )

                            with st.form(key=f"batch_entry_editor_form_{selected_meet.id}_{ev_filter.code}"):
                                edited_df = st.data_editor(
                                    batch_df_source,
                                    hide_index=True,
                                    width="stretch",
                                    disabled=["entry_id", "Team", "Athlete / Relay"],
                                    column_config={
                                        "entry_id": st.column_config.NumberColumn("ID", width="small"),
                                        "Heat": st.column_config.NumberColumn("Heat", min_value=1, max_value=12, step=1),
                                        "Lane": st.column_config.NumberColumn(
                                            "Lane", min_value=1, max_value=selected_meet.lane_count, step=1
                                        ),
                                        "Seed Time": st.column_config.TextColumn("Seed Time"),
                                        "EXH": st.column_config.CheckboxColumn("EXH"),
                                        "Remove": st.column_config.CheckboxColumn("Remove"),
                                    },
                                    key=f"batch_entry_editor_{selected_meet.id}_{ev_filter.code}",
                                )
                                submitted_batch_edits = st.form_submit_button(
                                    "Apply Batch Entry Edits",
                                    type="primary",
                                )

                            if submitted_batch_edits:
                                removed_ids: list[int] = []
                                updated_count = 0

                                with repo.session() as session:
                                    ev_db_map = {
                                        e.id: e
                                        for e in session.scalars(
                                            select(Entry).where(
                                                Entry.meet_id == selected_meet.id,
                                                Entry.event_code == ev_filter.code,
                                            )
                                        ).all()
                                    }
                                    target_eids = [int(row["entry_id"]) for _, row in edited_df.iterrows()]
                                    res_map = (
                                        {
                                            res.entry_id: res
                                            for res in session.scalars(
                                                select(OfficialResult).where(
                                                    OfficialResult.meet_id == selected_meet.id,
                                                    OfficialResult.entry_id.in_(target_eids),
                                                )
                                            ).all()
                                        }
                                        if target_eids
                                        else {}
                                    )

                                    for _, row in edited_df.iterrows():
                                        eid = int(row["entry_id"])
                                        should_remove = bool(row["Remove"])
                                        if should_remove:
                                            res_obj = res_map.pop(eid, None)
                                            if res_obj is not None:
                                                session.delete(res_obj)
                                            ent_obj = ev_db_map.get(eid)
                                            if ent_obj is not None:
                                                session.delete(ent_obj)
                                            repo.record_audit(
                                                session,
                                                action="meet.entry_removed",
                                                entity_type="entry",
                                                entity_id=eid,
                                                org_id=selected_meet.host_org_id,
                                                actor_user_id=active_user.id,
                                                details={
                                                    "meet_id": selected_meet.id,
                                                    "event_code": ev_filter.code,
                                                    "athlete_name": str(row["Athlete / Relay"]),
                                                },
                                            )
                                            removed_ids.append(eid)
                                            continue

                                        new_h = max(1, min(12, int(row["Heat"])))
                                        new_l = max(1, min(selected_meet.lane_count, int(row["Lane"])))
                                        new_exh = bool(row["EXH"]) or (new_h != 1)
                                        new_seed_str = str(row["Seed Time"] or "NT").strip()

                                        heat_lane_overrides[eid] = {"heat": new_h, "lane": new_l}
                                        ent_obj = ev_db_map.get(eid)
                                        if ent_obj is not None:
                                            ent_obj.is_exhibition = new_exh
                                            if not ev_filter.is_diving:
                                                if ent_obj.athlete_id is not None:
                                                    ent_obj.seed_time_ms = _resolve_seed_ms(
                                                        new_seed_str,
                                                        athlete_id=ent_obj.athlete_id,
                                                        ev_code=ev_filter.code,
                                                        is_diving=False,
                                                    )
                                                else:
                                                    ent_obj.seed_time_ms = parse_time_to_ms(new_seed_str)
                                            if hasattr(ent_obj, "heat_number"):
                                                ent_obj.heat_number = new_h
                                            if hasattr(ent_obj, "lane_number"):
                                                ent_obj.lane_number = new_l
                                        updated_count += 1

                                    session.commit()

                                for r_eid in removed_ids:
                                    heat_lane_overrides.pop(r_eid, None)
                                    jd_overrides.pop(r_eid, None)
                                    place_overrides.pop(r_eid, None)
                                    points_overrides.pop(r_eid, None)
                                    decision_notes_overrides.pop(r_eid, None)

                                st.success(
                                    f"Batch saved: {updated_count} entry/entries updated · {len(removed_ids)} removed."
                                )
                                st.rerun()
                else:
                    st.info("No entries in this event yet.")

            with tab_live:
                if "live_score_event" not in st.session_state:
                    st.session_state["live_score_event"] = MIAA_STANDARD_EVENTS[0]
                if "live_score_event_select" not in st.session_state:
                    st.session_state["live_score_event_select"] = st.session_state["live_score_event"]

                current_ev_obj = st.session_state["live_score_event_select"]
                current_ev_idx = next(
                    (i for i, ev in enumerate(MIAA_STANDARD_EVENTS) if ev.code == getattr(current_ev_obj, "code", None)),
                    0,
                )

                nav_ev_col, prev_btn_col, next_btn_col, top_heat_col = st.columns([2.2, 0.55, 0.55, 1.5])
                with prev_btn_col:
                    st.markdown("<br>", unsafe_allow_html=True)
                    if st.button("◀ Prev", disabled=(current_ev_idx <= 0), key="live_prev_event_btn"):
                        prev_ev = MIAA_STANDARD_EVENTS[current_ev_idx - 1]
                        st.session_state["live_score_event"] = prev_ev
                        st.session_state["live_score_event_select"] = prev_ev
                        st.session_state[f"mc_rail_event_code_{selected_meet.id}"] = prev_ev.code
                        st.session_state[f"live_heat_filter_{selected_meet.id}_{prev_ev.code}"] = "All Heats"
                        st.rerun()
                with next_btn_col:
                    st.markdown("<br>", unsafe_allow_html=True)
                    if st.button("Next ▶", disabled=(current_ev_idx >= len(MIAA_STANDARD_EVENTS) - 1), key="live_next_event_btn"):
                        next_ev = MIAA_STANDARD_EVENTS[current_ev_idx + 1]
                        st.session_state["live_score_event"] = next_ev
                        st.session_state["live_score_event_select"] = next_ev
                        st.session_state[f"mc_rail_event_code_{selected_meet.id}"] = next_ev.code
                        st.session_state[f"live_heat_filter_{selected_meet.id}_{next_ev.code}"] = "All Heats"
                        st.rerun()

                active_ev = nav_ev_col.selectbox(
                    "Event",
                    options=MIAA_STANDARD_EVENTS,
                    format_func=lambda ev: f"#{ev.event_number} · {ev.name}",
                    key="live_score_event_select",
                )
                st.session_state["live_score_event"] = active_ev
                st.session_state[f"mc_rail_event_code_{selected_meet.id}"] = active_ev.code

                current_seeding_mode = st.session_state.get(
                    f"seeding_mode_{selected_meet.id}", "Manual / Entry Heat & Lane"
                )
                current_odd_team = st.session_state.get(f"odd_lanes_team_{selected_meet.id}", cfg_odd_team)
                current_even_team = st.session_state.get(f"even_lanes_team_{selected_meet.id}", cfg_even_team)
                ev_seeded_rows = _get_seeded_rows_for_event(
                    active_ev.code,
                    seeding_mode=current_seeding_mode,
                    odd_team_id=current_odd_team.id if current_odd_team else None,
                    even_team_id=current_even_team.id if current_even_team else None,
                )

                # Swimcloud Event Metadata Header Card
                ev_has_entered = any(
                    db_results.get(int(r["entry_id"])) is not None
                    for r in ev_seeded_rows
                )
                ev_badge_text = (
                    "Completed / Entered"
                    if ev_has_entered
                    else ("Seeded" if ev_seeded_rows else "Upcoming")
                )
                with st.container(border=True):
                    mc1, mc2, mc3, mc4 = st.columns([0.8, 2.5, 1.1, 1.4])
                    mc1.metric("Event #", active_ev.event_number)
                    mc2.markdown(f"**Event**<br>{active_ev.name}", unsafe_allow_html=True)
                    mc3.markdown(
                        f"**Category**<br>{'Girls' if active_ev.gender == 'G' else 'Boys'}",
                        unsafe_allow_html=True,
                    )
                    mc4.markdown(f"**Status**<br>{status_badge(ev_badge_text)}", unsafe_allow_html=True)

                if not ev_seeded_rows:
                    st.info("Add entries for this event in Tab 2 first.")
                else:
                    avail_heats = sorted({int(r["heat"]) for r in ev_seeded_rows})
                    heat_filter_choice = top_heat_col.selectbox(
                        "Heat",
                        options=["All Heats"] + [f"Heat {h}" for h in avail_heats],
                        key=f"live_heat_filter_{selected_meet.id}_{active_ev.code}",
                    )

                    cand_by_id = {c.entry_id: c for c in candidates}
                    visible_rows = (
                        ev_seeded_rows
                        if heat_filter_choice == "All Heats"
                        else [r for r in ev_seeded_rows if f"Heat {r['heat']}" == heat_filter_choice]
                    )

                    event_cuts = (
                        repo.get_event_miaa_cuts(event_code=active_ev.code)
                        if not active_ev.is_diving
                        else {}
                    )

                    saved_perfs: list[PerformanceInput] = []
                    for r in ev_seeded_rows:
                        eid = int(r["entry_id"])
                        c = cand_by_id.get(eid)
                        if not c:
                            continue
                        ex_res = db_results.get(eid)
                        st_val = (
                            "DQ"
                            if (ex_res and ex_res.state == ResultState.DISQUALIFIED)
                            else "SCRATCH"
                            if (ex_res and ex_res.state == ResultState.SCRATCH)
                            else "OK"
                        )
                        saved_perfs.append(
                            PerformanceInput(
                                entry_id=eid,
                                team_id=c.team_id,
                                team_code=c.team_code,
                                event_code=active_ev.code,
                                athlete_name=c.athlete_name,
                                is_relay=active_ev.is_relay,
                                is_exhibition=c.is_exhibition,
                                is_diving=active_ev.is_diving,
                                status=st_val,
                                final_time_ms=ex_res.final_time_ms if ex_res else None,
                                diving_score=(
                                    Decimal(str(ex_res.diving_score))
                                    if (ex_res and ex_res.diving_score is not None)
                                    else None
                                ),
                                jd_priority=jd_overrides.get(eid),
                                place_override=place_overrides.get(eid),
                            )
                        )
                    base_preview = score_event_performances(
                        saved_perfs, is_relay=active_ev.is_relay, is_diving=active_ev.is_diving
                    )
                    preview_scored = {
                        s.entry_id: s
                        for s in _apply_points_and_notes(
                            base_preview,
                            points_overrides=points_overrides,
                            decision_notes_overrides=decision_notes_overrides,
                        )
                    }

                    with st.container(border=True):
                        with st.form(key=f"live_timing_form_{selected_meet.id}_{active_ev.code}", border=False):
                            h_cols = st.columns([0.55, 0.65, 0.75, 2.15, 0.9, 1.2, 0.55, 0.6, 0.95, 0.6, 0.7])
                            h_cols[0].caption("HEAT")
                            h_cols[1].caption("LANE")
                            h_cols[2].caption("TEAM")
                            h_cols[3].caption("ATHLETE / RELAY")
                            h_cols[4].caption("SEED")
                            h_cols[5].caption("PTS" if active_ev.is_diving else "RESULT TIME")
                            h_cols[6].caption("DQ")
                            h_cols[7].caption("SCR")
                            h_cols[8].caption("OFFICIAL")
                            h_cols[9].caption("PLACE")
                            h_cols[10].caption("PTS")

                            form_inputs: dict[int, tuple[str, bool, bool]] = {}
                            for r in visible_rows:
                                eid = int(r["entry_id"])
                                c = cand_by_id.get(eid)
                                if not c:
                                    continue
                                existing_res = db_results.get(eid)
                                default_mark = (
                                    str(existing_res.diving_score)
                                    if (active_ev.is_diving and existing_res and existing_res.diving_score is not None)
                                    else format_time_ms(existing_res.final_time_ms)
                                    if (existing_res and existing_res.final_time_ms)
                                    else ""
                                )
                                default_dq = bool(existing_res and existing_res.state == ResultState.DISQUALIFIED)
                                default_scr = bool(existing_res and existing_res.state == ResultState.SCRATCH)

                                row_cols = st.columns([0.55, 0.65, 0.75, 2.15, 0.9, 1.2, 0.55, 0.6, 0.95, 0.6, 0.7])
                                row_cols[0].caption(f"H{r['heat']}")
                                row_cols[1].markdown(f"**{r['lane']}**")
                                row_cols[2].markdown(f"`{c.team_code}`")
                                exh_tag = " *(EXH)*" if c.is_exhibition else ""
                                row_cols[3].markdown(
                                    f"<span style='color:#1D6CE0;font-weight:600;'>{c.athlete_name}</span>{exh_tag}",
                                    unsafe_allow_html=True,
                                )
                                row_cols[4].markdown(
                                    f"<span class='sc-seed'>{r['seed_time']}</span>",
                                    unsafe_allow_html=True,
                                )

                                m_in = row_cols[5].text_input(
                                    "Time",
                                    value=default_mark,
                                    key=f"form_mark_{selected_meet.id}_{eid}",
                                    label_visibility="collapsed",
                                )
                                dq_in = row_cols[6].checkbox(
                                    "DQ",
                                    value=default_dq,
                                    key=f"form_dq_{selected_meet.id}_{eid}",
                                    label_visibility="collapsed",
                                )
                                scr_in = row_cols[7].checkbox(
                                    "SCR",
                                    value=default_scr and not default_dq,
                                    key=f"form_scr_{selected_meet.id}_{eid}",
                                    label_visibility="collapsed",
                                )
                                form_inputs[eid] = (m_in, dq_in, scr_in)

                                s = preview_scored.get(eid)
                                if s is not None:
                                    if s.status == "DQ":
                                        off_str, place_str, cut_html = "DQ", "DQ", ""
                                    elif s.status == "SCRATCH":
                                        off_str, place_str, cut_html = "SCR", "-", ""
                                    else:
                                        off_str = (
                                            str(s.diving_score)
                                            if (active_ev.is_diving and s.diving_score is not None)
                                            else format_time_ms(s.final_time_ms)
                                            if s.final_time_ms
                                            else "-"
                                        )
                                        place_str = (
                                            "EXH"
                                            if s.is_exhibition
                                            else (f"{s.place} (JD)" if s.is_jd else str(s.place))
                                            if s.place
                                            else "-"
                                        )
                                        cut_html = (
                                            get_miaa_qualifying_badge(
                                                final_ms=s.final_time_ms,
                                                is_dq=False,
                                                is_exhibition=s.is_exhibition,
                                                cuts=event_cuts,
                                            )
                                            if not active_ev.is_diving
                                            else ""
                                        )
                                    row_cols[8].markdown(
                                        f"<span class='sc-time'><b>{off_str}</b></span> {cut_html}",
                                        unsafe_allow_html=True,
                                    )
                                    row_cols[9].markdown(place_str)
                                    row_cols[10].markdown(f"**{s.points:.2f}**")
                                    if s.decision_note:
                                        st.caption(f"H{r['heat']} L{r['lane']} ({s.team_code} {s.athlete_name}): {s.decision_note}")

                            submitted_event = st.form_submit_button(
                                "Calculate & Save Event Results",
                                type="primary",
                                disabled=(active_user is None or selected_meet.is_locked),
                            )

                    if submitted_event and active_user and not selected_meet.is_locked:
                        batch_perfs: list[PerformanceInput] = []
                        for r in ev_seeded_rows:
                            eid = int(r["entry_id"])
                            c = cand_by_id.get(eid)
                            if not c:
                                continue
                            if eid in form_inputs:
                                m_val, is_dq, is_scr = form_inputs[eid]
                                st_val = "DQ" if is_dq else ("SCRATCH" if is_scr else "OK")
                                d_pts = Decimal(m_val) if (active_ev.is_diving and m_val.strip()) else None
                                t_ms = None if active_ev.is_diving else parse_time_to_ms(m_val)
                            else:
                                ex_res = db_results.get(eid)
                                st_val = (
                                    "DQ"
                                    if (ex_res and ex_res.state == ResultState.DISQUALIFIED)
                                    else "SCRATCH"
                                    if (ex_res and ex_res.state == ResultState.SCRATCH)
                                    else "OK"
                                )
                                d_pts = (
                                    Decimal(str(ex_res.diving_score))
                                    if (ex_res and ex_res.diving_score is not None)
                                    else None
                                )
                                t_ms = ex_res.final_time_ms if ex_res else None

                            batch_perfs.append(
                                PerformanceInput(
                                    entry_id=eid,
                                    team_id=c.team_id,
                                    team_code=c.team_code,
                                    event_code=active_ev.code,
                                    athlete_name=c.athlete_name,
                                    is_relay=active_ev.is_relay,
                                    is_exhibition=c.is_exhibition,
                                    is_diving=active_ev.is_diving,
                                    status=st_val,
                                    final_time_ms=t_ms,
                                    diving_score=d_pts,
                                    jd_priority=jd_overrides.get(eid),
                                    place_override=place_overrides.get(eid),
                                )
                            )

                        scored_batch = _apply_points_and_notes(
                            score_event_performances(
                                batch_perfs, is_relay=active_ev.is_relay, is_diving=active_ev.is_diving
                            ),
                            points_overrides=points_overrides,
                            decision_notes_overrides=decision_notes_overrides,
                        )

                        force_offline = st.session_state.get("force_offline_deck_mode", False)
                        if force_offline:
                            for s in scored_batch:
                                r_state = (
                                    ResultState.DISQUALIFIED
                                    if s.status == "DQ"
                                    else ResultState.SCRATCH
                                    if s.status == "SCRATCH"
                                    else ResultState.EXHIBITION
                                    if s.is_exhibition
                                    else ResultState.PRELIMINARY
                                )
                                save_scored_result_resilient(
                                    repo,
                                    active_outbox,
                                    force_offline=True,
                                    actor_user_id=active_user.id,
                                    meet_id=selected_meet.id,
                                    entry_id=s.entry_id,
                                    event_code=s.event_code,
                                    state=r_state,
                                    final_time_ms=s.final_time_ms,
                                    diving_score=s.diving_score,
                                    place=s.place,
                                    points_awarded=s.points,
                                    revision_reason=s.decision_note or f"Saved event {active_ev.code}",
                                )
                            st.success(f"Queued {len(scored_batch)} result(s) offline.")
                            st.rerun()
                        else:
                            with repo.session() as session:
                                existing_map = {
                                    r.entry_id: r
                                    for r in session.scalars(
                                        select(OfficialResult).where(
                                            OfficialResult.meet_id == selected_meet.id,
                                            OfficialResult.event_code == active_ev.code,
                                        )
                                    ).all()
                                }
                                for s in scored_batch:
                                    r_state = (
                                        ResultState.DISQUALIFIED
                                        if s.status == "DQ"
                                        else ResultState.SCRATCH
                                        if s.status == "SCRATCH"
                                        else ResultState.EXHIBITION
                                        if s.is_exhibition
                                        else ResultState.PRELIMINARY
                                    )
                                    res_row = existing_map.get(s.entry_id)
                                    if res_row is None:
                                        session.add(
                                            OfficialResult(
                                                meet_id=selected_meet.id,
                                                entry_id=s.entry_id,
                                                event_code=s.event_code,
                                                state=r_state,
                                                final_time_ms=s.final_time_ms,
                                                diving_score=s.diving_score,
                                                place=s.place,
                                                points_awarded=s.points,
                                            )
                                        )
                                    else:
                                        res_row.state = r_state
                                        res_row.final_time_ms = s.final_time_ms
                                        res_row.diving_score = s.diving_score
                                        res_row.place = s.place
                                        res_row.points_awarded = s.points

                                    if s.decision_note or s.is_jd:
                                        repo.record_audit(
                                            session,
                                            action="meet.result_decision_note",
                                            entity_type="entry",
                                            entity_id=s.entry_id,
                                            org_id=selected_meet.host_org_id,
                                            actor_user_id=active_user.id,
                                            details={
                                                "meet_id": selected_meet.id,
                                                "event_code": s.event_code,
                                                "is_jd": s.is_jd,
                                                "decision_note": s.decision_note,
                                            },
                                        )
                                session.commit()
                            st.success(f"Saved {len(scored_batch)} result(s) for #{active_ev.event_number} · {active_ev.name}.")
                            st.rerun()

                    if active_user and not selected_meet.is_locked:
                        with st.expander("Judge's Decision (JD), Place & Points Override", expanded=False):
                            jd_c1, jd_c2, jd_c3, jd_c4 = st.columns([2.2, 0.9, 0.9, 1.0])
                            jd_target_row = jd_c1.selectbox(
                                "Swimmer / Relay",
                                options=ev_seeded_rows,
                                format_func=lambda r: (
                                    f"H{r['heat']} · L{r['lane']} — {r['team_code']} {r['athlete_name']}"
                                ),
                                key=f"jd_target_sel_{selected_meet.id}_{active_ev.code}",
                            )
                            jd_eid = int(jd_target_row["entry_id"])
                            jd_rank_input = int(
                                jd_c2.number_input(
                                    "JD Order (0 = None)",
                                    min_value=0,
                                    max_value=8,
                                    value=int(jd_overrides.get(jd_eid, 0)),
                                    help="Set 1 for JD winner on a tie, 2 for runner-up, etc. Set 0 to clear.",
                                    key=f"jd_rank_num_{selected_meet.id}_{active_ev.code}_{jd_eid}",
                                )
                            )
                            place_ov_input = int(
                                jd_c3.number_input(
                                    "Place OV (0 = Auto)",
                                    min_value=0,
                                    max_value=12,
                                    value=int(place_overrides.get(jd_eid, 0)),
                                    help="Override finishing place directly (1, 2, 3...). Leave 0 for automatic.",
                                    key=f"place_ov_num_{selected_meet.id}_{active_ev.code}_{jd_eid}",
                                )
                            )
                            pts_ov_str = jd_c4.text_input(
                                "Pts Override",
                                value=f"{points_overrides[jd_eid]:.2f}" if jd_eid in points_overrides else "",
                                placeholder="Auto",
                                help="Enter custom points (e.g., 0 or 4.5) to override calculated points; leave blank for auto.",
                                key=f"pts_ov_txt_{selected_meet.id}_{active_ev.code}_{jd_eid}",
                            ).strip()

                            note_col, act_col = st.columns([3.5, 1.5])
                            ov_reason_str = note_col.text_input(
                                "Official Note (optional)",
                                value=decision_notes_overrides.get(jd_eid, ""),
                                placeholder="e.g., Officials stopped runaway team scoring / awarded points to lower team",
                                key=f"ov_note_txt_{selected_meet.id}_{active_ev.code}_{jd_eid}",
                            ).strip()
                            act_col.markdown("<br>", unsafe_allow_html=True)
                            if act_col.button("Apply Override", key=f"apply_jd_btn_{active_ev.code}_{jd_eid}"):
                                if jd_rank_input > 0:
                                    jd_overrides[jd_eid] = jd_rank_input
                                else:
                                    jd_overrides.pop(jd_eid, None)

                                if place_ov_input > 0:
                                    place_overrides[jd_eid] = place_ov_input
                                else:
                                    place_overrides.pop(jd_eid, None)

                                if pts_ov_str == "":
                                    points_overrides.pop(jd_eid, None)
                                else:
                                    try:
                                        points_overrides[jd_eid] = Decimal(pts_ov_str)
                                    except InvalidOperation:
                                        st.error("Invalid Points Override value. Enter a number like 0, 2, or 4.5.")
                                        st.stop()

                                if ov_reason_str:
                                    decision_notes_overrides[jd_eid] = ov_reason_str
                                else:
                                    decision_notes_overrides.pop(jd_eid, None)

                                st.success(f"Updated decision / overrides for {jd_target_row['athlete_name']}.")
                                st.rerun()

            with tab_officials:
                st.subheader("Officials Score Audit & Event-by-Event Breakdown")
                st.caption(
                    "Cross-check team points event by event against the officials' sheet and expand any event "
                    "to see how places, ties, Judge's Decisions (JD), and points were calculated."
                )

                fa1, fa2 = st.columns([1.2, 1.5])
                gender_filter = fa1.radio(
                    "Category Filter",
                    options=["All", "Girls", "Boys"],
                    horizontal=True,
                    key=f"officials_gender_filter_{selected_meet.id}",
                )
                only_scored_events = fa2.checkbox(
                    "Show only events with recorded results",
                    value=False,
                    key=f"officials_only_scored_{selected_meet.id}",
                )

                gender_code_map = {"All": None, "Girls": "G", "Boys": "B"}
                target_gender = gender_code_map[gender_filter]

                active_team_codes = sorted({c.team_code for c in candidates if c.team_code})
                if not active_team_codes:
                    active_team_codes = [t.code for t in teams]

                filtered_events = [
                    ev
                    for ev in MIAA_STANDARD_EVENTS
                    if target_gender is None or ev.gender == target_gender
                ]

                event_summary_rows: list[dict] = []
                event_calc_details: list[tuple[object, dict[str, Decimal], list[dict]]] = []

                for ev in filtered_events:
                    ev_entries = [c for c in candidates if c.event_code == ev.code]
                    ev_perf_inputs: list[PerformanceInput] = []
                    has_any_result = False

                    for c in ev_entries:
                        res = db_results.get(c.entry_id)
                        if res is not None:
                            has_any_result = True
                            status_val = "DQ" if res.state == ResultState.DISQUALIFIED else (
                                "SCRATCH" if res.state == ResultState.SCRATCH else "OK"
                            )
                            time_ms = res.final_time_ms
                            div_score = Decimal(str(res.diving_score)) if res.diving_score is not None else None
                        else:
                            status_val = "OK"
                            time_ms = None
                            div_score = None

                        ev_perf_inputs.append(
                            PerformanceInput(
                                entry_id=c.entry_id,
                                team_id=c.team_id,
                                team_code=c.team_code,
                                event_code=ev.code,
                                athlete_name=c.athlete_name,
                                is_relay=ev.is_relay,
                                is_exhibition=c.is_exhibition,
                                is_diving=ev.is_diving,
                                status=status_val,
                                final_time_ms=time_ms,
                                diving_score=div_score,
                                jd_priority=jd_overrides.get(c.entry_id),
                                place_override=place_overrides.get(c.entry_id),
                            )
                        )

                    if only_scored_events and not has_any_result:
                        continue

                    scored_ev = _apply_points_and_notes(
                        score_event_performances(
                            ev_perf_inputs, is_relay=ev.is_relay, is_diving=ev.is_diving
                        ),
                        points_overrides=points_overrides,
                        decision_notes_overrides=decision_notes_overrides,
                    )
                    ev_team_pts: dict[str, Decimal] = {code: Decimal("0.00") for code in active_team_codes}
                    calc_rows: list[dict] = []

                    for s in scored_ev:
                        ev_team_pts[s.team_code] = ev_team_pts.get(s.team_code, Decimal("0.00")) + s.points
                        mark_disp = (
                            str(s.diving_score)
                            if (ev.is_diving and s.diving_score is not None)
                            else format_time_ms(s.final_time_ms)
                            if s.final_time_ms
                            else "-"
                        )
                        if s.is_exhibition:
                            place_disp = "EXH"
                        elif s.status == "DQ":
                            place_disp = "DQ"
                        elif s.status == "SCRATCH":
                            place_disp = "SCR"
                        elif s.place:
                            place_disp = f"{s.place} (JD)" if s.is_jd else str(s.place)
                        else:
                            place_disp = "-"

                        calc_rows.append(
                            {
                                "Place": place_disp,
                                "Team": s.team_code,
                                "Swimmer / Relay": s.athlete_name,
                                "Mark": mark_disp,
                                "Status": s.status,
                                "Points": f"{s.points:.2f}",
                                "Calculation Note": s.decision_note or (
                                    "Exhibition (0.00 pts)"
                                    if s.is_exhibition
                                    else "Standard place points"
                                    if s.place and s.points > Decimal("0.00")
                                    else "Non-scoring / No mark"
                                ),
                            }
                        )

                    summary_row: dict[str, object] = {
                        "Event": f"#{ev.event_number} · {ev.name}",
                        "Category": "Girls" if ev.gender == "G" else "Boys",
                        "Status": "Recorded" if has_any_result else "Pending",
                    }
                    for code in active_team_codes:
                        summary_row[f"{code} Pts"] = f"{ev_team_pts.get(code, Decimal('0.00')):.2f}"
                    event_summary_rows.append(summary_row)
                    event_calc_details.append((ev, ev_team_pts, calc_rows))

                if event_summary_rows:
                    st.dataframe(event_summary_rows, width="stretch", hide_index=True)

                    st.markdown("#### Expandable Event Calculation Details")
                    for ev, ev_team_pts, calc_rows in event_calc_details:
                        pts_headline = " · ".join(
                            f"{code}: {ev_team_pts.get(code, Decimal('0.00')):.2f}"
                            for code in active_team_codes
                        )
                        with st.expander(f"#{ev.event_number} · {ev.name}  —  {pts_headline}", expanded=False):
                            if calc_rows:
                                st.dataframe(calc_rows, width="stretch", hide_index=True)
                            else:
                                st.caption("No entries in this event.")
                else:
                    st.info("No events match the current filter.")

            with tab_reports:
                all_scored: list[ScoredPerformance] = []
                home_team_obj = home_team_cfg or selected_team or (teams[0] if teams else None)
                away_team_obj = away_team_cfg or next(
                    (t for t in teams if home_team_obj and t.id != home_team_obj.id), home_team_obj
                )
                home_code = home_team_obj.code if home_team_obj else "HOME"
                home_name = home_team_obj.name if home_team_obj else "Home Team"
                away_code = away_team_obj.code if away_team_obj else "AWAY"
                away_name = away_team_obj.name if away_team_obj else "Visiting Team"

                boys_totals: dict[str, Decimal] = {home_code: Decimal("0.00")}
                girls_totals: dict[str, Decimal] = {home_code: Decimal("0.00")}
                if away_code and away_code != home_code:
                    boys_totals[away_code] = Decimal("0.00")
                    girls_totals[away_code] = Decimal("0.00")

                for c in candidates:
                    res = db_results.get(c.entry_id)
                    if not res:
                        continue
                    spec = EVENT_BY_CODE.get(c.event_code)
                    d_meta = decision_meta_by_entry.get(c.entry_id, {})

                    if res.state == ResultState.DISQUALIFIED:
                        st_str = "DQ"
                    elif res.state == ResultState.SCRATCH:
                        st_str = "SCRATCH"
                    else:
                        st_str = "OK"

                    is_exh_flag = bool(c.is_exhibition or res.state == ResultState.EXHIBITION)
                    pts_val = points_overrides.get(c.entry_id, Decimal(str(res.points_awarded or "0.00")))
                    place_val = place_overrides.get(c.entry_id, res.place)
                    is_jd_flag = bool(d_meta.get("is_jd", False) or (c.entry_id in jd_overrides))
                    note_val = decision_notes_overrides.get(c.entry_id, "").strip() or str(
                        d_meta.get("decision_note", "")
                    )

                    sp = ScoredPerformance(
                        entry_id=c.entry_id,
                        team_id=c.team_id,
                        team_code=c.team_code,
                        event_code=c.event_code,
                        athlete_name=c.athlete_name,
                        status=st_str,
                        is_exhibition=is_exh_flag,
                        final_time_ms=res.final_time_ms,
                        diving_score=Decimal(str(res.diving_score)) if res.diving_score is not None else None,
                        place=place_val,
                        points=pts_val,
                        is_jd=is_jd_flag,
                        decision_note=note_val,
                    )
                    all_scored.append(sp)
                    if spec and spec.gender == "B":
                        boys_totals[c.team_code] = boys_totals.get(c.team_code, Decimal("0.00")) + sp.points
                    elif spec and spec.gender == "G":
                        girls_totals[c.team_code] = girls_totals.get(c.team_code, Decimal("0.00")) + sp.points

                boys_rows = [
                    r for r in all_scored if EVENT_BY_CODE.get(r.event_code) and EVENT_BY_CODE[r.event_code].gender == "B"
                ]
                girls_rows = [
                    r for r in all_scored if EVENT_BY_CODE.get(r.event_code) and EVENT_BY_CODE[r.event_code].gender == "G"
                ]

                rep_seeding_mode = st.session_state.get(
                    f"seeding_mode_{selected_meet.id}", "Manual / Entry Heat & Lane"
                )
                rep_odd_team = st.session_state.get(f"odd_lanes_team_{selected_meet.id}", cfg_odd_team)
                rep_even_team = st.session_state.get(f"even_lanes_team_{selected_meet.id}", cfg_even_team)
                rep_odd_id = rep_odd_team.id if rep_odd_team is not None else None
                rep_even_id = rep_even_team.id if rep_even_team is not None else None

                db_entry_attrs = {
                    e.id: {
                        "heat_number": getattr(e, "heat_number", None),
                        "lane_number": getattr(e, "lane_number", None),
                        "is_exhibition": bool(e.is_exhibition),
                    }
                    for e in db_entries
                }

                st.subheader("Official Score Sheets & Result Exports")
                if home_team_obj and away_team_obj:
                    st.caption(
                        f"**Home Team:** {home_code} ({home_name}) — {home_lanes_parity} · "
                        f"**Visiting Team:** {away_code} ({away_name}) — {away_lanes_parity}"
                    )

                d1, d2, d3, d4 = st.columns(4)
                d1.download_button(
                    "Download Boys 1-Page Report (HTML)",
                    data=render_printable_results_html(
                        meet_name=selected_meet.name,
                        meet_date=selected_meet.meet_date,
                        gender_label="Boys",
                        team_totals=boys_totals,
                        scored_rows=boys_rows,
                    ),
                    file_name=f"meet_{selected_meet.id}_boys_official.html",
                    mime="text/html",
                )
                d2.download_button(
                    "Download Girls 1-Page Report (HTML)",
                    data=render_printable_results_html(
                        meet_name=selected_meet.name,
                        meet_date=selected_meet.meet_date,
                        gender_label="Girls",
                        team_totals=girls_totals,
                        scored_rows=girls_rows,
                    ),
                    file_name=f"meet_{selected_meet.id}_girls_official.html",
                    mime="text/html",
                )
                d3.download_button(
                    "Export HY-TEK (.sd3)",
                    data=export_hytek_sdif_results(
                        meet_name=selected_meet.name,
                        meet_date=selected_meet.meet_date,
                        host_team_code=home_code,
                        scored_rows=all_scored,
                    ),
                    file_name=f"meet_{selected_meet.id}_results.sd3",
                    mime="text/plain",
                )
                d4.download_button(
                    "Export CSV Results",
                    data=export_meet_results_csv(all_scored),
                    file_name=f"meet_{selected_meet.id}_results.csv",
                    mime="text/csv",
                )

                cs1, cs2 = st.columns(2)
                cs1.download_button(
                    "Download Boys Combined Dual-Meet Score Sheet (1-Page HTML)",
                    data=render_dual_meet_combined_scoresheet_html(
                        meet_name=selected_meet.name,
                        meet_date=selected_meet.meet_date,
                        gender_label="Boys",
                        home_team_code=home_code,
                        home_team_name=home_name,
                        away_team_code=away_code,
                        away_team_name=away_name,
                        lane_count=selected_meet.lane_count,
                        candidates=candidates,
                        scored_rows=boys_rows,
                        home_lanes_parity=home_lanes_parity,
                        seeding_mode=rep_seeding_mode,
                        odd_team_id=rep_odd_id,
                        even_team_id=rep_even_id,
                        heat_lane_overrides=heat_lane_overrides,
                        db_entry_attrs=db_entry_attrs,
                    ),
                    file_name=f"meet_{selected_meet.id}_boys_combined_scoresheet.html",
                    mime="text/html",
                )
                cs2.download_button(
                    "Download Girls Combined Dual-Meet Score Sheet (1-Page HTML)",
                    data=render_dual_meet_combined_scoresheet_html(
                        meet_name=selected_meet.name,
                        meet_date=selected_meet.meet_date,
                        gender_label="Girls",
                        home_team_code=home_code,
                        home_team_name=home_name,
                        away_team_code=away_code,
                        away_team_name=away_name,
                        lane_count=selected_meet.lane_count,
                        candidates=candidates,
                        scored_rows=girls_rows,
                        home_lanes_parity=home_lanes_parity,
                        seeding_mode=rep_seeding_mode,
                        odd_team_id=rep_odd_id,
                        even_team_id=rep_even_id,
                        heat_lane_overrides=heat_lane_overrides,
                        db_entry_attrs=db_entry_attrs,
                    ),
                    file_name=f"meet_{selected_meet.id}_girls_combined_scoresheet.html",
                    mime="text/html",
                )

                st.divider()
                st.subheader("Pre-Meet & Pool-Deck Sheets (Check-In, Heat Sheet & Timer Sheets)")

                checkin_roster: list[dict] = []
                for sr in season_rosters:
                    ath = athlete_map.get(sr.athlete_id)
                    tm = team_map.get(sr.team_id)
                    if ath:
                        checkin_roster.append(
                            {
                                "athlete_id": ath.id,
                                "team_code": tm.code if tm else "",
                                "first_name": ath.first_name,
                                "last_name": ath.last_name,
                                "preferred_name": ath.preferred_name,
                                "grad_year": ath.grad_year,
                                "gender": ath.gender,
                            }
                        )

                athlete_grad_map = {a.id: a.grad_year for a in athletes}
                athlete_name_map = {a.id: f"{a.first_name} {a.last_name}" for a in athletes}

                rep_c1, rep_c2, rep_c3 = st.columns(3)

                checkin_team_code = rep_c1.selectbox(
                    "Check-In Team Filter",
                    options=["All Teams"] + [t.code for t in teams],
                    key=f"checkin_team_filter_{selected_meet.id}",
                )
                active_checkin_filter = None if checkin_team_code == "All Teams" else checkin_team_code

                rep_c1.download_button(
                    "Download Swimmer Check-In (HTML)",
                    data=render_swimmer_checkin_html(
                        meet_name=selected_meet.name,
                        meet_date=selected_meet.meet_date,
                        roster_rows=checkin_roster,
                        candidates=candidates,
                        team_code_filter=active_checkin_filter,
                    ),
                    file_name=f"meet_{selected_meet.id}_checkin.html",
                    mime="text/html",
                )
                rep_c1.download_button(
                    "Download Swimmer Check-In (CSV)",
                    data=render_swimmer_checkin_csv(
                        roster_rows=checkin_roster,
                        candidates=candidates,
                        team_code_filter=active_checkin_filter,
                    ),
                    file_name=f"meet_{selected_meet.id}_checkin.csv",
                    mime="text/csv",
                )

                rep_c2.markdown("**Meet Program (Heat Sheet)**")
                rep_c2.caption("2-column portrait heat sheet with heats, lanes, relay legs & seed times.")
                rep_c2.download_button(
                    "Download Meet Program / Heat Sheet (HTML)",
                    data=render_meet_program_html(
                        meet_name=selected_meet.name,
                        meet_date=selected_meet.meet_date,
                        course_label=selected_meet.course.value,
                        lane_count=selected_meet.lane_count,
                        candidates=candidates,
                        athlete_grad_map=athlete_grad_map,
                        athlete_name_map=athlete_name_map,
                        seeding_mode=rep_seeding_mode,
                        odd_team_id=rep_odd_id,
                        even_team_id=rep_even_id,
                        heat_lane_overrides=heat_lane_overrides,
                        db_entry_attrs=db_entry_attrs,
                    ),
                    file_name=f"meet_{selected_meet.id}_program_heat_sheet.html",
                    mime="text/html",
                )

                timer_version_label = rep_c3.selectbox(
                    "Timer Sheet Version",
                    options=[
                        "By Lane (1 Sheet per Lane)",
                        "By Event & Heat (All Lanes)",
                        "Clipboard Fill-In (Compact)",
                    ],
                    key=f"timer_sheet_version_{selected_meet.id}",
                )
                timer_ver_key = (
                    "by_lane"
                    if timer_version_label.startswith("By Lane")
                    else "by_event"
                    if timer_version_label.startswith("By Event")
                    else "clipboard"
                )
                rep_c3.download_button(
                    "Download Timer Sheets (HTML)",
                    data=render_timer_sheets_html(
                        meet_name=selected_meet.name,
                        meet_date=selected_meet.meet_date,
                        lane_count=selected_meet.lane_count,
                        candidates=candidates,
                        version=timer_ver_key,
                        seeding_mode=rep_seeding_mode,
                        odd_team_id=rep_odd_id,
                        even_team_id=rep_even_id,
                        heat_lane_overrides=heat_lane_overrides,
                        db_entry_attrs=db_entry_attrs,
                    ),
                    file_name=f"meet_{selected_meet.id}_timer_sheets_{timer_ver_key}.html",
                    mime="text/html",
                )

                if active_user and not selected_meet.is_locked:
                    if st.button("Official Referee Sign-Off & Lock Meet"):
                        with repo.session() as session:
                            db_meet = session.get(Meet, selected_meet.id)
                            if db_meet:
                                db_meet.status = MeetStatus.LOCKED
                                db_meet.is_locked = True
                                repo.record_audit(
                                    session,
                                    action="meet.official_signoff_locked",
                                    entity_type="meet",
                                    entity_id=db_meet.id,
                                    org_id=db_meet.host_org_id,
                                    actor_user_id=active_user.id,
                                )
                                session.commit()
                        st.success("Meet signed off and locked.")
                        st.rerun()

    st.divider()
    with st.expander("Database Sync & Offline Outbox Status", expanded=False):
        is_online = render_deck_sync_bar(
            repo,
            active_outbox,
            active_user=active_user,
            selected_meet=selected_meet,
        )
        st.checkbox(
            "Force Offline Deck Mode (queue all writes to local SQLite outbox)",
            value=not is_online,
            key="force_offline_deck_mode",
        )
