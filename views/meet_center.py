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
            f"<div style='font-size:1.05rem;font-weight:700;color:#0f172a;'>{pts:.2f} pts</div>"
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
    st.markdown("## Meet Center")
    active_outbox = outbox or DeckOfflineOutbox()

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
                                            seed_time_ms=seed_ms
