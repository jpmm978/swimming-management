from __future__ import annotations

from decimal import Decimal
import html

from sqlalchemy import select
import streamlit as st

from core_logic.live_feed import build_live_meet_snapshot
from core_logic.meet_engine import (
    EVENT_BY_CODE,
    MIAA_STANDARD_EVENTS,
    format_time_ms,
    parse_time_to_ms,
)
from db.repository import MEET_OP_ROLES, OFFICIAL_ROLES, SwimRepository
from db.schema import (
    Athlete,
    AuditLog,
    Entry,
    Meet,
    MeetPublicationSetting,
    NameVisibilityMode,
    OfficialResult,
    ResultState,
    RoleCode,
    Team,
    User,
)


def _format_public_athlete_name(athlete: Athlete | None, visibility: NameVisibilityMode) -> str:
    if athlete is None:
        return "Swimmer"
    first = (athlete.first_name or "").strip()
    last = (athlete.last_name or "").strip()
    vis_val = (visibility.value if hasattr(visibility, "value") else str(visibility)).lower()

    if "initial" in vis_val and "first_last" not in vis_val:
        fi = f"{first[0]}." if first else ""
        li = f"{last[0]}." if last else ""
        return f"{fi} {li}".strip() or "Swimmer"
    if "first_last_initial" in vis_val or "last_initial" in vis_val:
        li = f"{last[0]}." if last else ""
        return f"{first} {li}".strip() or "Swimmer"
    return f"{first} {last}".strip() or "Swimmer"


def _status_pill(text: str, kind: str = "neutral") -> str:
    styles = {
        "podium": ("#fef3c7", "#92400e", "#fcd34d"),
        "best": ("#dcfce7", "#166534", "#86efac"),
        "qual": ("#e0f2fe", "#0369a1", "#7dd3fc"),
        "upcoming": ("#e0f2fe", "#075985", "#bae6fd"),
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


def _qualifying_badge_html(
    *,
    event_code: str,
    final_time_ms: int | None,
    state: ResultState,
    is_relay: bool,
    cutoffs_ms: dict[str, int],
) -> str:
    spec = EVENT_BY_CODE.get(event_code)
    if spec and spec.is_diving:
        return ""
    if state in (ResultState.DISQUALIFIED, ResultState.SCRATCH):
        return ""
    if not final_time_ms or final_time_ms <= 0:
        return ""

    cutoff_ms = cutoffs_ms.get(event_code)
    if cutoff_ms is None or cutoff_ms <= 0:
        return ""

    if final_time_ms <= cutoff_ms:
        label = "Relay Cut" if is_relay else "Qualifying"
        return _status_pill(label, "qual")
    return ""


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
        body_tr.append(
            f"<tr style='background:{row_bg};transition:background 0.12s ease;'>{''.join(td_cells)}</tr>"
        )

    table_html = (
        "<div style='overflow-x:auto;border:1px solid #cbd5e1;border-radius:10px;"
        "box-shadow:0 1px 2px rgba(15,23,42,0.04);margin-bottom:0.85rem;'>"
        "<table style='width:100%;border-collapse:collapse;'>"
        f"<thead><tr>{th_cells}</tr></thead>"
        f"<tbody>{''.join(body_tr)}</tbody>"
        "</table></div>"
    )
    st.markdown(table_html, unsafe_allow_html=True)


def _fetch_live_context(repo: SwimRepository, meet: Meet) -> dict:
    with repo.session() as session:
        pub = session.scalar(
            select(MeetPublicationSetting).where(MeetPublicationSetting.meet_id == meet.id)
        )
        is_public = pub.is_public if pub else True
        show_prelim = pub.show_preliminary_results if pub else True
        visibility = pub.name_visibility if pub else NameVisibilityMode.FULL_NAME

        teams = list(session.scalars(select(Team).where(Team.is_active.is_(True)).order_by(Team.name)).all())
        team_map = {t.id: t for t in teams}
        team_name_by_code = {t.code: t.name for t in teams}

        entries = list(
            session.scalars(select(Entry).where(Entry.meet_id == meet.id).order_by(Entry.id)).all()
        )
        results_by_entry = {
            r.entry_id: r
            for r in session.scalars(select(OfficialResult).where(OfficialResult.meet_id == meet.id)).all()
        }

        entry_id_strs = [str(e.id) for e in entries]
        relay_logs = (
            list(
                session.scalars(
                    select(AuditLog)
                    .where(
                        AuditLog.action == "meet.relay_squad_saved",
                        AuditLog.entity_type == "entry",
                        AuditLog.entity_id.in_(entry_id_strs),
                    )
                    .order_by(AuditLog.id)
                ).all()
            )
            if entry_id_strs
            else []
        )

        relay_meta_by_entry: dict[int, dict] = {}
        relay_member_ids_all: set[int] = set()
        for log in relay_logs:
            if log.entity_id and log.entity_id.isdigit():
                details = log.details or {}
                if details.get("meet_id") == meet.id:
                    m_ids = [int(mid) for mid in details.get("member_ids", [])]
                    relay_meta_by_entry[int(log.entity_id)] = {
                        "squad": details.get("squad", "A"),
                        "member_ids": m_ids,
                    }
                    relay_member_ids_all.update(m_ids)

        relevant_athlete_ids = {
            e.athlete_id for e in entries if e.athlete_id is not None
        } | relay_member_ids_all

        athletes = (
            list(
                session.scalars(
                    select(Athlete)
                    .where(Athlete.id.in_(relevant_athlete_ids))
                    .order_by(Athlete.last_name, Athlete.first_name)
                ).all()
            )
            if relevant_athlete_ids
            else []
        )
        athlete_map = {a.id: a for a in athletes}

        best_prior_ms: dict[tuple[int, str], int] = {}
        if relevant_athlete_ids:
            prior_rows = session.execute(
                select(Entry.athlete_id, Entry.event_code, OfficialResult.final_time_ms)
                .join(OfficialResult, OfficialResult.entry_id == Entry.id)
                .where(
                    Entry.athlete_id.in_(relevant_athlete_ids),
                    Entry.meet_id != meet.id,
                    OfficialResult.final_time_ms.is_not(None),
                    OfficialResult.final_time_ms > 0,
                    OfficialResult.state.notin_([ResultState.DISQUALIFIED, ResultState.SCRATCH]),
                )
            ).all()
            for p_ath_id, p_ev_code, p_ms in prior_rows:
                if p_ath_id is not None and p_ms is not None:
                    k = (int(p_ath_id), str(p_ev_code))
                    if k not in best_prior_ms or int(p_ms) < best_prior_ms[k]:
                        best_prior_ms[k] = int(p_ms)

        raw_items = []
        for entry in entries:
            res = results_by_entry.get(entry.id)
            if not res:
                continue
            team = team_map.get(entry.team_id)
            athlete = athlete_map.get(entry.athlete_id) if entry.athlete_id else None
            raw_items.append(
                {
                    "event_code": res.event_code,
                    "state": res.state.value,
                    "final_time_ms": res.final_time_ms,
                    "diving_score": res.diving_score,
                    "place": res.place,
                    "points_awarded": res.points_awarded,
                    "is_relay": entry.is_relay,
                    "is_exhibition": entry.is_exhibition,
                    "team_code": team.code if team else "TEAM",
                    "first_name": athlete.first_name if athlete else None,
                    "last_name": athlete.last_name if athlete else None,
                }
            )

    snapshot = build_live_meet_snapshot(
        meet_id=meet.id,
        meet_name=meet.name,
        meet_date=meet.meet_date.isoformat(),
        course=meet.course.value,
        lane_count=meet.lane_count,
        meet_status=meet.status.value,
        is_public=is_public,
        show_preliminary=show_prelim,
        name_visibility=visibility,
        raw_items=raw_items,
    )

    return {
        "snapshot": snapshot,
        "visibility": visibility,
        "show_prelim": show_prelim,
        "teams": teams,
        "team_map": team_map,
        "team_name_by_code": team_name_by_code,
        "athletes": athletes,
        "athlete_map": athlete_map,
        "entries": entries,
        "results_by_entry": results_by_entry,
        "relay_meta_by_entry": relay_meta_by_entry,
        "best_prior_ms": best_prior_ms,
    }


@st.fragment(run_every=15)
def _render_lobby_scoreboard_fragment(
    repo: SwimRepository,
    meet: Meet,
    can_manage_pub: bool,
) -> None:
    ctx = _fetch_live_context(repo, meet)
    snapshot = ctx["snapshot"]
    team_name_by_code: dict[str, str] = ctx["team_name_by_code"]

    if not snapshot.is_public and not can_manage_pub:
        st.warning("This meet is currently restricted to authorized team and meet personnel.")
        return

    def _full_team_label(code: str) -> str:
        return team_name_by_code.get(code, code)

    st.markdown(
        f"""
        <div style="background:linear-gradient(135deg,#082f49 0%,#0c4a6e 60%,#0369a1 100%);
                    color:#fff;padding:1.25rem 1.5rem;border-radius:12px;margin-bottom:1rem;
                    box-shadow:0 4px 12px rgba(8,47,73,0.18);">
          <div style="font-size:1.5rem;font-weight:800;letter-spacing:-0.01em;">{html.escape(snapshot.meet_name)}</div>
          <div style="font-size:0.95rem;opacity:0.92;margin-top:0.2rem;">
            {html.escape(snapshot.meet_date)} · {html.escape(snapshot.course)} ({snapshot.lane_count} Lanes) ·
            Events Scored: {snapshot.completed_events} / {snapshot.total_scheduled_events} ·
            Status: {html.escape(snapshot.meet_status.upper())}
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Boys Team Score")
        if snapshot.boys_team_scores:
            for code, pts in sorted(snapshot.boys_team_scores.items(), key=lambda x: x[1], reverse=True):
                st.metric(_full_team_label(code), f"{pts:.1f}")
        else:
            st.write("Awaiting scored boys events.")
    with c2:
        st.subheader("Girls Team Score")
        if snapshot.girls_team_scores:
            for code, pts in sorted(snapshot.girls_team_scores.items(), key=lambda x: x[1], reverse=True):
                st.metric(_full_team_label(code), f"{pts:.1f}")
        else:
            st.write("Awaiting scored girls events.")

    st.divider()
    st.subheader("Latest Event Results")
    if snapshot.rows:
        _render_striped_table(
            ["Event", "Place", "Team", "Competitor", "Mark", "Points", "Status"],
            [
                [
                    f"#{r.event_number} {r.event_name}",
                    r.place_display,
                    _full_team_label(r.team_code),
                    r.competitor_display,
                    r.mark_display,
                    r.points_display,
                    _status_pill(
                        r.verification_badge,
                        "best" if "official" in r.verification_badge.lower() else "neutral",
                    ),
                ]
                for r in snapshot.rows[-18:]
            ],
            right_align_cols={4, 5},
            center_align_cols={1, 6},
            bold_cols={4, 5},
            html_cols={6},
        )
    else:
        st.info("No results published yet.")


def render_live_center_view(
    repo: SwimRepository,
    *,
    active_user: User | None,
    active_roles: set[RoleCode],
    selected_meet: Meet | None,
    kiosk_mode: bool = False,
) -> None:
    if not kiosk_mode:
        st.markdown("## Live Center")
    if not selected_meet:
        st.info("Select an Active Meet to view live results.")
        return

    ctx = _fetch_live_context(repo, selected_meet)
    snapshot = ctx["snapshot"]
    visibility: NameVisibilityMode = ctx["visibility"]
    show_prelim: bool = ctx["show_prelim"]
    team_name_by_code: dict[str, str] = ctx["team_name_by_code"]
    can_manage_pub = bool(active_roles & (MEET_OP_ROLES | OFFICIAL_ROLES))

    cutoffs_key = f"live_cutoff_ms_meet_{selected_meet.id}"
    cutoffs_ms: dict[str, int] = st.session_state.setdefault(cutoffs_key, {})

    def _full_team_label(code: str) -> str:
        return team_name_by_code.get(code, code)

    if not snapshot.is_public and not can_manage_pub:
        st.warning("This meet is currently restricted to authorized team and meet personnel.")
        return

    if kiosk_mode:
        mode = "Facility Scoreboard / Lobby Display"
    else:
        mode = st.radio(
            "Display Mode",
            options=["Spectator & Mobile View", "Facility Scoreboard / Lobby Display"],
            horizontal=True,
        )

        with st.expander("Event Cutoff Times (Qualifying Standards)", expanded=False):
            st.caption(
                "Enter a cutoff time for an event (e.g., `25.50` or `1:02.40`). "
                "Swims at or faster than the cutoff display a qualifying badge; swims above the cutoff show no qualifying label."
            )
            timed_events = [ev for ev in MIAA_STANDARD_EVENTS if not ev.is_diving]
            co_c1, co_c2, co_c3 = st.columns([2.2, 1.2, 1.2])
            cutoff_ev = co_c1.selectbox(
                "Event",
                options=timed_events,
                format_func=lambda ev: f"#{ev.event_number} {ev.name}",
                key=f"live_cutoff_ev_sel_{selected_meet.id}",
            )
            existing_cutoff_ms = cutoffs_ms.get(cutoff_ev.code)
            cutoff_input_str = co_c2.text_input(
                "Cutoff Time",
                value=format_time_ms(existing_cutoff_ms) if existing_cutoff_ms else "",
                placeholder="e.g., 25.50 or 1:02.40",
                key=f"live_cutoff_val_in_{selected_meet.id}_{cutoff_ev.code}",
            ).strip()
            co_c3.markdown("<br>", unsafe_allow_html=True)
            btn_set_cut, btn_clr_cut = co_c3.columns(2)
            if btn_set_cut.button("Set Cut", key=f"live_set_cut_{selected_meet.id}_{cutoff_ev.code}"):
                if not cutoff_input_str:
                    cutoffs_ms.pop(cutoff_ev.code, None)
                else:
                    parsed_ms = parse_time_to_ms(cutoff_input_str)
                    if parsed_ms is None or parsed_ms <= 0:
                        st.error("Enter a valid swim time (such as `25.50` or `1:02.40`).")
                        st.stop()
                    cutoffs_ms[cutoff_ev.code] = parsed_ms
                st.rerun()
            if btn_clr_cut.button("Clear", key=f"live_clr_cut_{selected_meet.id}_{cutoff_ev.code}"):
                cutoffs_ms.pop(cutoff_ev.code, None)
                st.rerun()

            if cutoffs_ms:
                active_cut_pills = " · ".join(
                    f"**#{EVENT_BY_CODE[code].event_number} {EVENT_BY_CODE[code].name}**: `{format_time_ms(ms)}`"
                    for code, ms in sorted(
                        cutoffs_ms.items(),
                        key=lambda item: EVENT_BY_CODE[item[0]].event_number if item[0] in EVENT_BY_CODE else 999,
                    )
                    if code in EVENT_BY_CODE
                )
                if active_cut_pills:
                    st.markdown(f"Active Cutoffs: {active_cut_pills}")

    if mode == "Facility Scoreboard / Lobby Display":
        _render_lobby_scoreboard_fragment(
            repo=repo,
            meet=selected_meet,
            can_manage_pub=can_manage_pub,
        )
    else:
        latest_ev_text = "Awaiting first event"
        if snapshot.rows:
            last_row = snapshot.rows[-1]
            latest_ev_text = f"#{last_row.event_number} {last_row.event_name}"

        st.markdown(
            f"<div style='background:#f0f9ff;border:1px solid #bae6fd;border-radius:10px;"
            f"padding:0.55rem 0.85rem;margin-bottom:0.75rem;color:#0c4a6e;font-size:0.9rem;'>"
            f"<strong>{html.escape(snapshot.meet_name)}</strong> · {html.escape(snapshot.meet_date)} · "
            f"Progress: <strong>{snapshot.completed_events}/{snapshot.total_scheduled_events}</strong> events · "
            f"Latest: <strong>{html.escape(latest_ev_text)}</strong></div>",
            unsafe_allow_html=True,
        )

        s1, s2 = st.columns(2)
        if snapshot.boys_team_scores:
            boys_leader_code, boys_leader_pts = max(snapshot.boys_team_scores.items(), key=lambda x: x[1])
            s1.metric("Boys Leader", _full_team_label(boys_leader_code), f"{boys_leader_pts:.1f} pts")
        else:
            s1.metric("Boys Leader", "—", "0.0 pts")

        if snapshot.girls_team_scores:
            girls_leader_code, girls_leader_pts = max(snapshot.girls_team_scores.items(), key=lambda x: x[1])
            s2.metric("Girls Leader", _full_team_label(girls_leader_code), f"{girls_leader_pts:.1f} pts")
        else:
            s2.metric("Girls Leader", "—", "0.0 pts")

        teams: list[Team] = ctx["teams"]
        team_map: dict[int, Team] = ctx["team_map"]
        athletes: list[Athlete] = ctx["athletes"]
        athlete_map: dict[int, Athlete] = ctx["athlete_map"]
        entries: list[Entry] = ctx["entries"]
        results_by_entry: dict[int, OfficialResult] = ctx["results_by_entry"]
        relay_meta_by_entry: dict[int, dict] = ctx["relay_meta_by_entry"]
        best_prior_ms: dict[tuple[int, str], int] = ctx["best_prior_ms"]

        team_by_athlete: dict[int, Team] = {}
        for e in entries:
            if e.athlete_id and e.athlete_id not in team_by_athlete and e.team_id in team_map:
                team_by_athlete[e.athlete_id] = team_map[e.team_id]
            meta = relay_meta_by_entry.get(e.id)
            if meta and e.team_id in team_map:
                for mid in meta.get("member_ids", []):
                    if mid not in team_by_athlete:
                        team_by_athlete[mid] = team_map[e.team_id]

        sel_c1, sel_c2 = st.columns([1.4, 2.6])
        participating_team_ids = {e.team_id for e in entries}
        filter_teams = [t for t in teams if t.id in participating_team_ids] or teams
        team_opts: list[Team | None] = [None] + filter_teams

        chosen_team = sel_c1.selectbox(
            "Team",
            options=team_opts,
            format_func=lambda t: "All Teams" if t is None else t.name,
            key=f"live_spectator_team_{selected_meet.id}",
        )

        selectable_athletes = [
            a
            for a in athletes
            if chosen_team is None
            or (team_by_athlete.get(a.id) and team_by_athlete[a.id].id == chosen_team.id)
        ]
        selectable_ids = [a.id for a in selectable_athletes]

        followed_key = f"live_followed_athletes_{selected_meet.id}"
        if followed_key not in st.session_state:
            st.session_state[followed_key] = []
        valid_followed = [aid for aid in st.session_state[followed_key] if aid in selectable_ids]

        followed_ids = sel_c2.multiselect(
            "Follow Swimmer(s)",
            options=selectable_ids,
            default=valid_followed,
            format_func=lambda aid: (
                f"{_format_public_athlete_name(athlete_map.get(aid), visibility)} "
                f"({team_by_athlete[aid].name if aid in team_by_athlete else '—'})"
            ),
            placeholder="Select one or more swimmers to track their schedule & results...",
            key=f"live_swimmer_multiselect_{selected_meet.id}",
        )
        st.session_state[followed_key] = followed_ids

        sub_view = st.radio(
            "View",
            options=["My Followed Swimmers", "Browse by Event"],
            horizontal=True,
            key=f"live_spectator_subview_{selected_meet.id}",
        )

        ev_order = {ev.code: ev.event_number for ev in MIAA_STANDARD_EVENTS}

        def _build_swimmer_event_row(e: Entry, target_aid: int) -> list[str]:
            spec = EVENT_BY_CODE.get(e.event_code)
            ev_label = f"#{spec.event_number} {spec.name}" if spec else e.event_code
            tm = team_map.get(e.team_id)
            tm_name = tm.name if tm else "—"

            h_num = getattr(e, "heat_number", None) or 1
            l_num = getattr(e, "lane_number", None)
            slot_txt = f"Heat {h_num}" + (f" · Lane {l_num}" if l_num else "")
            if e.is_exhibition:
                slot_txt += " · EXH"

            role_txt = "Individual"
            if e.is_relay:
                meta = relay_meta_by_entry.get(e.id, {})
                squad = meta.get("squad", "A")
                m_ids = meta.get("member_ids", [])
                leg_num = (m_ids.index(target_aid) + 1) if target_aid in m_ids else None
                role_txt = f"{tm_name} Relay {squad}" + (f" (Leg {leg_num})" if leg_num else "")

            seed_txt = "—" if (spec and spec.is_diving) else format_time_ms(e.seed_time_ms)
            res = results_by_entry.get(e.id)

            if res is not None and not show_prelim and res.state == ResultState.PRELIMINARY and not can_manage_pub:
                res = None

            if res is None:
                return [
                    html.escape(ev_label),
                    html.escape(role_txt),
                    html.escape(slot_txt),
                    html.escape(seed_txt),
                    _status_pill("Upcoming", "upcoming"),
                    "—",
                    "—",
                    "—",
                ]

            if res.state == ResultState.DISQUALIFIED:
                res_txt, pl_pill = _status_pill("DQ", "alert"), _status_pill("DQ", "alert")
            elif res.state == ResultState.SCRATCH:
                res_txt, pl_pill = _status_pill("SCR", "muted"), "—"
            elif spec and spec.is_diving and res.diving_score is not None:
                res_txt = html.escape(f"{Decimal(str(res.diving_score)):.2f}")
                if e.is_exhibition:
                    pl_pill = _status_pill("EXH", "muted")
                elif res.place in (1, 2, 3):
                    pl_pill = _status_pill(str(res.place), "podium")
                else:
                    pl_pill = html.escape(str(res.place)) if res.place else "—"
            else:
                res_txt = html.escape(format_time_ms(res.final_time_ms)) if res.final_time_ms else "—"
                if e.is_exhibition:
                    pl_pill = _status_pill("EXH", "muted")
                elif res.place in (1, 2, 3):
                    pl_pill = _status_pill(str(res.place), "podium")
                else:
                    pl_pill = html.escape(str(res.place)) if res.place else "—"

            badges: list[str] = []
            qual_badge = _qualifying_badge_html(
                event_code=e.event_code,
                final_time_ms=res.final_time_ms,
                state=res.state,
                is_relay=e.is_relay,
                cutoffs_ms=cutoffs_ms,
            )
            if qual_badge:
                badges.append(qual_badge)

            if (
                not e.is_relay
                and not (spec and spec.is_diving)
                and res.final_time_ms
                and res.final_time_ms > 0
                and res.state not in (ResultState.DISQUALIFIED, ResultState.SCRATCH)
            ):
                prior_best = best_prior_ms.get((target_aid, e.event_code))
                if prior_best and res.final_time_ms < prior_best:
                    drop_ms = prior_best - res.final_time_ms
                    badges.append(_status_pill(f"Best -{format_time_ms(drop_ms)}", "best"))
                elif e.seed_time_ms and res.final_time_ms < e.seed_time_ms:
                    drop_ms = e.seed_time_ms - res.final_time_ms
                    badges.append(_status_pill(f"Drop -{format_time_ms(drop_ms)}", "best"))

            if not badges:
                badges.append(html.escape("Official" if res.state == ResultState.OFFICIAL else "Prelim"))

            return [
                html.escape(ev_label),
                html.escape(role_txt),
                html.escape(slot_txt),
                html.escape(seed_txt),
                res_txt,
                pl_pill,
                html.escape(f"{Decimal(str(res.points_awarded or '0.00')):.2f}"),
                " ".join(badges),
            ]

        if sub_view == "My Followed Swimmers":
            if not followed_ids:
                st.info(
                    "Choose one or more swimmers in **Follow Swimmer(s)** above to see their upcoming heats, lanes, and live results."
                )
            else:
                for aid in followed_ids:
                    ath = athlete_map.get(aid)
                    if not ath:
                        continue
                    disp_name = _format_public_athlete_name(ath, visibility)
                    tm = team_by_athlete.get(aid)
                    tm_badge = tm.name if tm else "Team"

                    sw_entries = []
                    for e in entries:
                        if not e.is_relay and e.athlete_id == aid:
                            sw_entries.append(e)
                        elif e.is_relay:
                            meta = relay_meta_by_entry.get(e.id, {})
                            m_ids = meta.get("member_ids") or list(getattr(e, "relay_member_ids", None) or [])
                            if aid in m_ids:
                                sw_entries.append(e)

                    sw_entries.sort(key=lambda item: ev_order.get(item.event_code, 999))

                    st.markdown(
                        f"<div style='background:linear-gradient(90deg,#f0f9ff 0%,#f8fafc 100%);"
                        f"border:1px solid #e2e8f0;border-left:4px solid #0284c7;padding:0.5rem 0.8rem;"
                        f"border-radius:8px;margin:0.7rem 0 0.35rem 0;'>"
                        f"<strong style='font-size:1.05rem;color:#0f172a;'>{html.escape(disp_name)}</strong> "
                        f"<span style='color:#475569;font-size:0.88rem;'>· {html.escape(tm_badge)}</span>"
                        f"</div>",
                        unsafe_allow_html=True,
                    )
                    if sw_entries:
                        _render_striped_table(
                            ["Event", "Entry", "Heat / Lane", "Seed", "Result", "Place", "Pts", "Status"],
                            [_build_swimmer_event_row(e, aid) for e in sw_entries],
                            right_align_cols={3, 4, 6},
                            center_align_cols={5, 7},
                            bold_cols={0, 4, 6},
                            html_cols={0, 1, 2, 3, 4, 5, 6, 7},
                        )
                    else:
                        st.caption("No events entered for this swimmer yet.")
        else:
            ev_options = ["All Scored Events"] + [f"#{e.event_number} {e.name}" for e in MIAA_STANDARD_EVENTS]
            chosen_ev = st.selectbox("Select Event", options=ev_options, key=f"live_ev_filter_{selected_meet.id}")

            if chosen_ev == "All Scored Events":
                filtered_rows = (
                    snapshot.rows
                    if chosen_team is None
                    else [r for r in snapshot.rows if r.team_code == chosen_team.code]
                )
                if not filtered_rows:
                    st.info("No published results match the current filter.")
                else:
                    grouped_by_ev: dict[str, list] = {}
                    for r in filtered_rows:
                        ev_hdr = f"#{r.event_number} {r.event_name}"
                        grouped_by_ev.setdefault(ev_hdr, []).append(r)

                    for ev_hdr, ev_r_list in grouped_by_ev.items():
                        st.markdown(
                            f"<div style='background:linear-gradient(90deg,#f1f5f9 0%,#f8fafc 100%);"
                            f"border:1px solid #e2e8f0;border-left:4px solid #0f172a;padding:0.45rem 0.75rem;"
                            f"border-radius:8px;margin:0.75rem 0 0.35rem 0;font-weight:700;color:#0f172a;'>"
                            f"{html.escape(ev_hdr)}</div>",
                            unsafe_allow_html=True,
                        )
                        all_ev_rows: list[list[str]] = []
                        for r in ev_r_list:
                            matched_res = next(
                                (
                                    results_by_entry.get(e.id)
                                    for e in entries
                                    if e.event_code == r.event_code
                                    and e.id in results_by_entry
                                    and format_time_ms(results_by_entry[e.id].final_time_ms) == r.mark_display
                                ),
                                None,
                            )
                            q_badge = ""
                            if matched_res is not None:
                                q_badge = _qualifying_badge_html(
                                    event_code=r.event_code,
                                    final_time_ms=matched_res.final_time_ms,
                                    state=matched_res.state,
                                    is_relay=False,
                                    cutoffs_ms=cutoffs_ms,
                                )
                            status_cell = (
                                f"{q_badge} {_status_pill(r.verification_badge, 'best' if 'official' in r.verification_badge.lower() else 'neutral')}".strip()
                                if q_badge
                                else _status_pill(
                                    r.verification_badge,
                                    "best" if "official" in r.verification_badge.lower() else "neutral",
                                )
                            )
                            all_ev_rows.append(
                                [
                                    _status_pill(
                                        r.place_display,
                                        "podium" if r.place_display in {"1", "2", "3"} else "neutral",
                                    ),
                                    html.escape(_full_team_label(r.team_code)),
                                    html.escape(r.competitor_display),
                                    html.escape(r.mark_display),
                                    html.escape(r.points_display),
                                    status_cell,
                                ]
                            )
                        _render_striped_table(
                            ["Place", "Team", "Competitor", "Result", "Pts", "Status"],
                            all_ev_rows,
                            right_align_cols={3, 4},
                            center_align_cols={0, 5},
                            bold_cols={2, 3, 4},
                            html_cols={0, 1, 2, 3, 4, 5},
                        )
            else:
                target_spec = next(
                    (ev for ev in MIAA_STANDARD_EVENTS if f"#{ev.event_number} {ev.name}" == chosen_ev),
                    None,
                )
                ev_entries = [
                    e
                    for e in entries
                    if target_spec and e.event_code == target_spec.code
                    and (chosen_team is None or e.team_id == chosen_team.id)
                ]
                ev_entries.sort(
                    key=lambda e: (
                        getattr(e, "heat_number", None) or 1,
                        getattr(e, "lane_number", None) or 99,
                    )
                )
                if not ev_entries:
                    st.info("No entries found for this event.")
                else:
                    heats_grouped: dict[int, list[Entry]] = {}
                    for e in ev_entries:
                        h_num = int(getattr(e, "heat_number", None) or 1)
                        heats_grouped.setdefault(h_num, []).append(e)

                    for h_num in sorted(heats_grouped.keys()):
                        st.markdown(
                            f"<div style='background:#f0f9ff;border:1px solid #e0f2fe;"
                            f"border-left:4px solid #0284c7;padding:0.38rem 0.7rem;"
                            f"border-radius:8px;margin:0.65rem 0 0.3rem 0;font-weight:700;color:#0c4a6e;'>"
                            f"Heat {h_num}</div>",
                            unsafe_allow_html=True,
                        )
                        h_display_rows: list[list[str]] = []
                        for e in heats_grouped[h_num]:
                            tm = team_map.get(e.team_id)
                            tm_name = tm.name if tm else "—"
                            l_num = getattr(e, "lane_number", None) or "—"
                            if e.is_relay:
                                meta = relay_meta_by_entry.get(e.id, {})
                                squad = meta.get("squad", "A")
                                comp_label = f"{tm_name} Relay {squad}"
                            else:
                                comp_label = _format_public_athlete_name(
                                    athlete_map.get(e.athlete_id) if e.athlete_id else None,
                                    visibility,
                                )
                            if e.is_exhibition:
                                comp_label += " (EXH)"

                            res = results_by_entry.get(e.id)
                            if res is not None and not show_prelim and res.state == ResultState.PRELIMINARY and not can_manage_pub:
                                res = None

                            if res is None:
                                mark_html = _status_pill("Upcoming", "upcoming")
                                pl_html = "—"
                                pts_txt = "—"
                            elif res.state == ResultState.DISQUALIFIED:
                                mark_html = _status_pill("DQ", "alert")
                                pl_html = _status_pill("DQ", "alert")
                                pts_txt = "0.00"
                            elif res.state == ResultState.SCRATCH:
                                mark_html = _status_pill("SCR", "muted")
                                pl_html = "—"
                                pts_txt = "0.00"
                            elif target_spec and target_spec.is_diving and res.diving_score is not None:
                                mark_html = html.escape(f"{Decimal(str(res.diving_score)):.2f}")
                                pl_html = (
                                    _status_pill("EXH", "muted")
                                    if e.is_exhibition
                                    else _status_pill(str(res.place), "podium")
                                    if res.place in (1, 2, 3)
                                    else html.escape(str(res.place))
                                    if res.place
                                    else "—"
                                )
                                pts_txt = f"{Decimal(str(res.points_awarded or '0.00')):.2f}"
                            else:
                                time_str = format_time_ms(res.final_time_ms) if res.final_time_ms else "—"
                                q_badge = _qualifying_badge_html(
                                    event_code=e.event_code,
                                    final_time_ms=res.final_time_ms,
                                    state=res.state,
                                    is_relay=e.is_relay,
                                    cutoffs_ms=cutoffs_ms,
                                )
                                mark_html = f"{html.escape(time_str)} {q_badge}".strip()
                                pl_html = (
                                    _status_pill("EXH", "muted")
                                    if e.is_exhibition
                                    else _status_pill(str(res.place), "podium")
                                    if res.place in (1, 2, 3)
                                    else html.escape(str(res.place))
                                    if res.place
                                    else "—"
                                )
                                pts_txt = f"{Decimal(str(res.points_awarded or '0.00')):.2f}"

                            h_display_rows.append(
                                [
                                    html.escape(str(l_num)),
                                    html.escape(tm_name),
                                    html.escape(comp_label),
                                    html.escape(
                                        "—"
                                        if (target_spec and target_spec.is_diving)
                                        else format_time_ms(e.seed_time_ms)
                                    ),
                                    mark_html,
                                    pl_html,
                                    html.escape(pts_txt),
                                ]
                            )
                        _render_striped_table(
                            ["Lane", "Team", "Swimmer / Relay", "Seed", "Result", "Place", "Pts"],
                            h_display_rows,
                            right_align_cols={3, 4, 6},
                            center_align_cols={0, 5},
                            bold_cols={2, 4, 6},
                            html_cols={0, 1, 2, 3, 4, 5, 6},
                        )

    if can_manage_pub and active_user:
        with st.expander("Publication & Privacy Controls (Authorized Meet/Org Staff)", expanded=False):
            with repo.session() as session:
                pub = session.scalar(
                    select(MeetPublicationSetting).where(MeetPublicationSetting.meet_id == selected_meet.id)
                )
            with st.form("live_pub_settings_form"):
                is_pub = st.checkbox("Publicly Accessible Meet Page", value=pub.is_public if pub else True)
                show_pre = st.checkbox(
                    "Show Preliminary Results Before Referee Sign-Off",
                    value=pub.show_preliminary_results if pub else True,
                )
                vis_modes = [m.value for m in NameVisibilityMode]
                cur_vis = pub.name_visibility.value if pub else NameVisibilityMode.FULL_NAME.value
                vis_choice = st.selectbox(
                    "Athlete Name Display Policy",
                    options=vis_modes,
                    index=vis_modes.index(cur_vis),
                )
                if st.form_submit_button("Save Publication Settings"):
                    with repo.session() as session:
                        existing = session.scalar(
                            select(MeetPublicationSetting).where(
                                MeetPublicationSetting.meet_id == selected_meet.id
                            )
                        )
                        if existing is None:
                            session.add(
                                MeetPublicationSetting(
                                    meet_id=selected_meet.id,
                                    is_public=is_pub,
                                    show_preliminary_results=show_pre,
                                    name_visibility=NameVisibilityMode(vis_choice),
                                    updated_by_user_id=active_user.id,
                                )
                            )
                        else:
                            existing.is_public = is_pub
                            existing.show_preliminary_results = show_pre
                            existing.name_visibility = NameVisibilityMode(vis_choice)
                            existing.updated_by_user_id = active_user.id
                        repo.record_audit(
                            session,
                            action="live.publication_updated",
                            entity_type="meet",
                            entity_id=selected_meet.id,
                            org_id=selected_meet.host_org_id,
                            actor_user_id=active_user.id,
                            details={
                                "is_public": is_pub,
                                "show_preliminary": show_pre,
                                "name_visibility": vis_choice,
                            },
                        )
                        session.commit()
                    st.success("Live publication settings updated.")
                    st.rerun()
