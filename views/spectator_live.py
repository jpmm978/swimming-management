from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy import case, func, select
import streamlit as st

from core_logic.time_utils import format_ms_to_time, get_miaa_qualifying_badge
from db.repository import SwimRepository, build_engine, create_session_factory
from db.schema import Athlete, Entry, Meet, OfficialResult, ResultState, Team


@st.cache_resource
def _get_default_repository() -> SwimRepository:
    """Fallback repository if `app.py` does not pass its cached `repo` instance."""
    engine = build_engine()
    return SwimRepository(create_session_factory(engine))


def _inject_mobile_scoreboard_css() -> None:
    st.markdown(
        """
        <style>
        /* Maximize mobile viewport width & hide Streamlit chrome */
        .block-container {
            padding-top: 0.75rem !important;
            padding-bottom: 2rem !important;
            padding-left: 0.75rem !important;
            padding-right: 0.75rem !important;
            max-width: 640px !important;
        }
        #MainMenu, footer, header[data-testid="stHeader"] {
            visibility: hidden;
            height: 0;
        }

        /* Pulsing red LIVE indicator */
        @keyframes pulse-live {
            0%   { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.75); }
            70%  { transform: scale(1.05); box-shadow: 0 0 0 7px rgba(239, 68, 68, 0); }
            100% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(239, 68, 68, 0); }
        }
        .live-dot {
            display: inline-block;
            width: 9px;
            height: 9px;
            border-radius: 50%;
            background-color: #ef4444;
            margin-right: 6px;
            animation: pulse-live 1.6s infinite;
            vertical-align: middle;
        }

        /* Team Score Banner */
        .score-banner {
            display: flex;
            justify-content: space-between;
            align-items: center;
            background: #111827;
            border: 1px solid #374151;
            border-radius: 10px;
            padding: 10px 14px;
            margin-bottom: 10px;
            color: #f9fafb;
        }
        .score-team {
            text-align: center;
            flex: 1;
        }
        .score-code {
            font-size: 0.78rem;
            font-weight: 700;
            letter-spacing: 0.06em;
            color: #9ca3af;
            text-transform: uppercase;
        }
        .score-val {
            font-size: 1.45rem;
            font-weight: 800;
            font-variant-numeric: tabular-nums;
            line-height: 1.15;
        }
        .score-divider {
            font-size: 0.75rem;
            color: #6b7280;
            padding: 0 8px;
            font-weight: 600;
        }

        /* Swimcloud-style Heat Header */
        .heat-header {
            background: #1f2937;
            border: 1px solid #374151;
            border-bottom: none;
            border-radius: 12px 12px 0 0;
            padding: 12px 14px;
            color: #f9fafb;
        }
        .heat-title {
            font-size: 1.12rem;
            font-weight: 700;
            margin: 0 0 4px 0;
            color: #ffffff;
        }
        .heat-meta {
            font-size: 0.84rem;
            color: #d1d5db;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }

        /* Status Pills */
        .pill-live {
            color: #fca5a5;
            font-weight: 700;
        }
        .pill-completed {
            color: #6ee7b7;
            font-weight: 700;
        }
        .pill-upcoming {
            color: #93c5fd;
            font-weight: 700;
        }

        /* Lane Rows */
        .lane-list {
            border: 1px solid #374151;
            border-radius: 0 0 12px 12px;
            overflow: hidden;
            margin-bottom: 14px;
        }
        .lane-row {
            display: flex;
            align-items: center;
            justify-content: space-between;
            background: #262930;
            border-bottom: 1px solid #374151;
            padding: 10px 14px;
            color: #f3f4f6;
        }
        .lane-row:last-child {
            border-bottom: none;
        }
        .lane-num {
            width: 26px;
            font-size: 0.95rem;
            font-weight: 700;
            color: #9ca3af;
            flex-shrink: 0;
        }
        .lane-info {
            flex: 1;
            min-width: 0;
            padding-right: 8px;
        }
        .swimmer-name {
            font-size: 0.96rem;
            font-weight: 600;
            color: #ffffff;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
        }
        .team-sub {
            font-size: 0.78rem;
            color: #9ca3af;
        }
        .lane-result {
            text-align: right;
            flex-shrink: 0;
            font-variant-numeric: tabular-nums;
        }
        .final-time {
            font-size: 1.02rem;
            font-weight: 700;
            color: #ffffff;
        }
        .seed-time {
            font-size: 0.85rem;
            color: #9ca3af;
        }
        .place-tag {
            display: inline-block;
            font-size: 0.72rem;
            font-weight: 700;
            background: #374151;
            color: #e5e7eb;
            padding: 1px 6px;
            border-radius: 4px;
            margin-right: 5px;
        }
        .sc-badge {
            display: inline-block;
            font-size: 0.68rem;
            font-weight: 800;
            padding: 1px 6px;
            border-radius: 4px;
            margin-left: 6px;
            vertical-align: middle;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def _format_event_option(ev: dict) -> str:
    num = ev["event_number"]
    name = ev["event_name"]
    status = ev["status"]
    if status == "LIVE":
        return f"🔴 Ev {num}: {name} — LIVE"
    if status == "COMPLETED":
        return f"✓ Ev {num}: {name} — Completed"
    return f"🕒 Ev {num}: {name} — Upcoming"

# Standard NFHS / MIAA High School Dual-Meet Order (Girls odd, Boys even)
NFHS_EVENT_CATALOG: dict[str, tuple[int, str]] = {
    "G_200_MEDLEY_RELAY": (1, "Girls 200 Medley Relay"),
    "B_200_MEDLEY_RELAY": (2, "Boys 200 Medley Relay"),
    "G_200_FREE": (3, "Girls 200 Freestyle"),
    "B_200_FREE": (4, "Boys 200 Freestyle"),
    "G_200_IM": (5, "Girls 200 Individual Medley"),
    "B_200_IM": (6, "Boys 200 Individual Medley"),
    "G_50_FREE": (7, "Girls 50 Freestyle"),
    "B_50_FREE": (8, "Boys 50 Freestyle"),
    "G_1M_DIVING": (9, "Girls 1-Meter Diving"),
    "B_1M_DIVING": (10, "Boys 1-Meter Diving"),
    "G_DIVING": (9, "Girls 1-Meter Diving"),
    "B_DIVING": (10, "Boys 1-Meter Diving"),
    "G_100_FLY": (11, "Girls 100 Butterfly"),
    "B_100_FLY": (12, "Boys 100 Butterfly"),
    "G_100_FREE": (13, "Girls 100 Freestyle"),
    "B_100_FREE": (14, "Boys 100 Freestyle"),
    "G_500_FREE": (15, "Girls 500 Freestyle"),
    "B_500_FREE": (16, "Boys 500 Freestyle"),
    "G_200_FREE_RELAY": (17, "Girls 200 Freestyle Relay"),
    "B_200_FREE_RELAY": (18, "Boys 200 Freestyle Relay"),
    "G_100_BACK": (19, "Girls 100 Backstroke"),
    "B_100_BACK": (20, "Boys 100 Backstroke"),
    "G_100_BREAST": (21, "Girls 100 Breaststroke"),
    "B_100_BREAST": (22, "Boys 100 Breaststroke"),
    "G_400_FREE_RELAY": (23, "Girls 400 Freestyle Relay"),
    "B_400_FREE_RELAY": (24, "Boys 400 Freestyle Relay"),
}

_STROKE_LABELS = {
    "FREE": "Freestyle",
    "BACK": "Backstroke",
    "BREAST": "Breaststroke",
    "FLY": "Butterfly",
    "IM": "Individual Medley",
    "MEDLEY_RELAY": "Medley Relay",
    "FREE_RELAY": "Freestyle Relay",
    "DIVING": "1-Meter Diving",
}


def _humanize_event_code(raw_code: str, fallback_index: int) -> tuple[int, str]:
    """Converts internal codes like 'B_100_FLY' into (12, 'Boys 100 Butterfly')."""
    key = (raw_code or "").strip().upper()
    if key in NFHS_EVENT_CATALOG:
        return NFHS_EVENT_CATALOG[key]

    parts = key.split("_")
    if len(parts) >= 2 and parts[0] in {"G", "B", "M"}:
        gender = {"G": "Girls", "B": "Boys", "M": "Mixed"}[parts[0]]
        rest = "_".join(parts[1:])
        if rest.isdigit() or (len(parts) >= 3 and parts[1].isdigit()):
            dist = parts[1]
            stroke_key = "_".join(parts[2:])
            stroke_name = _STROKE_LABELS.get(stroke_key, stroke_key.replace("_", " ").title())
            return (100 + fallback_index, f"{gender} {dist} {stroke_name}".strip())
        stroke_name = _STROKE_LABELS.get(rest, rest.replace("_", " ").title())
        return (100 + fallback_index, f"{gender} {stroke_name}".strip())

    return (100 + fallback_index, raw_code.replace("_", " ").title())

def _build_spectator_snapshot(repo: SwimRepository, meet_id: Optional[int] = None) -> Optional[dict]:
    if hasattr(repo, "get_spectator_meet_snapshot"):
        return repo.get_spectator_meet_snapshot(meet_id=meet_id)

    with repo.session() as session:
        if meet_id is None:
            meet = session.scalar(
                select(Meet).order_by(
                    case((Meet.meet_date == date.today(), 0), else_=1),
                    Meet.meet_date.desc(),
                    Meet.id.desc(),
                )
            )
        else:
            meet = session.get(Meet, meet_id)

        if meet is None:
            return None

        score_rows = session.execute(
            select(
                Team.id,
                Team.code,
                Team.name,
                func.coalesce(func.sum(OfficialResult.points_awarded), Decimal("0.00")).label("points"),
            )
            .join(Entry, Entry.team_id == Team.id)
            .outerjoin(
                OfficialResult,
                (OfficialResult.entry_id == Entry.id) & (OfficialResult.meet_id == meet.id),
            )
            .where(Entry.meet_id == meet.id)
            .group_by(Team.id, Team.code, Team.name)
            .order_by(func.sum(OfficialResult.points_awarded).desc(), Team.code.asc())
        ).all()

        team_scores = [
            {
                "team_id": r.id,
                "team_code": r.code,
                "team_name": r.name,
                "points": float(r.points or 0),
            }
            for r in score_rows
        ]

        entry_rows = session.execute(
            select(Entry, Athlete, Team, OfficialResult)
            .outerjoin(Athlete, Athlete.id == Entry.athlete_id)
            .join(Team, Team.id == Entry.team_id)
            .outerjoin(
                OfficialResult,
                (OfficialResult.entry_id == Entry.id) & (OfficialResult.meet_id == meet.id),
            )
            .where(Entry.meet_id == meet.id)
            .order_by(Entry.event_code.asc(), Entry.id.asc())
        ).all()

        cuts_cache: dict[str, dict[str, Optional[int]]] = {}
        events_map: dict[str, dict] = {}

        for entry, athlete, team, res in entry_rows:
            ev_code = entry.event_code
            if ev_code not in events_map:
                events_map[ev_code] = {
                    "event_id": ev_code,
                    "event_number": ev_code,
                    "event_name": ev_code,
                    "entries": [],
                }
                if hasattr(repo, "get_event_miaa_cuts"):
                    cuts_cache[ev_code] = repo.get_event_miaa_cuts(ev_code)
                else:
                    cuts_cache[ev_code] = {}

            if athlete is None:
                swimmer_name = f"{team.code} Relay"
            else:
                first = athlete.preferred_name or athlete.first_name
                swimmer_name = f"{first} {athlete.last_name}".strip()

            state = res.state if res else None
            is_dq = state == ResultState.DISQUALIFIED
            is_exhibition = bool(getattr(entry, "is_exhibition", False)) or (state == ResultState.EXHIBITION)

            has_final_mark = is_dq or (
                res is not None
                and (
                    res.final_time_ms is not None
                    or res.diving_score is not None
                    or res.state in (ResultState.OFFICIAL, ResultState.EXHIBITION)
                )
            )

            if is_dq:
                formatted_final = "DQ"
            elif res and res.final_time_ms is not None:
                formatted_final = format_ms_to_time(res.final_time_ms)
            elif res and res.diving_score is not None:
                formatted_final = f"{float(res.diving_score):.2f}"
            else:
                formatted_final = None

            badge_html = get_miaa_qualifying_badge(
                final_ms=res.final_time_ms if res else None,
                is_dq=is_dq,
                is_exhibition=is_exhibition,
                cuts=cuts_cache.get(ev_code),
            )

            events_map[ev_code]["entries"].append(
                {
                    "heat": 1,
                    "lane": getattr(entry, "lane", None),
                    "swimmer_name": swimmer_name,
                    "team_code": team.code,
                    "team_name": team.name,
                    "seed_time": format_ms_to_time(entry.seed_time_ms) if entry.seed_time_ms is not None else "NT",
                    "final_time": formatted_final,
                    "has_final_mark": has_final_mark,
                    "place": res.place if res else None,
                    "points": float(res.points_awarded) if res and res.points_awarded is not None else 0.0,
                    "miaa_badge": badge_html,
                }
            )

        ordered_events = list(events_map.values())
        live_assigned = False
        for ev in ordered_events:
            entries = ev["entries"]
            has_entries = len(entries) > 0
            all_final = has_entries and all(e["has_final_mark"] for e in entries)
            if all_final:
                ev["status"] = "COMPLETED"
            elif has_entries and not live_assigned:
                ev["status"] = "LIVE"
                live_assigned = True
            else:
                ev["status"] = "UPCOMING"

        live_event_id = next(
            (ev["event_id"] for ev in ordered_events if ev["status"] == "LIVE"),
            ordered_events[-1]["event_id"] if ordered_events else None,
        )

        return {
            "meet": {
                "id": meet.id,
                "name": meet.name,
                "meet_date": meet.meet_date.isoformat() if meet.meet_date else "",
                "course": meet.course.value if hasattr(meet.course, "value") else str(meet.course),
                "lanes": meet.lane_count,
            },
            "team_scores": team_scores,
            "events": ordered_events,
            "live_event_id": live_event_id,
        }


@st.fragment(run_every=15)
def _render_live_scoreboard_fragment(
    repo: SwimRepository,
    meet_id: Optional[int] = None,
) -> None:
    data = _build_spectator_snapshot(repo, meet_id=meet_id)

    if not data:
        st.info("No active meet found.")
        return

    meet = data["meet"]
    scores = data["team_scores"]
    events = data["events"]
    live_event_id = data["live_event_id"]

    # Header & Team Scoreboard
    st.markdown(
        f"<div style='font-size:0.8rem;color:#9ca3af;font-weight:600;margin-bottom:4px;'>"
        f"{meet['name']} · {meet['meet_date']} · {meet['course']}</div>",
        unsafe_allow_html=True,
    )

    if len(scores) >= 2:
        t1, t2 = scores[0], scores[1]
        p1 = int(t1["points"]) if float(t1["points"]).is_integer() else t1["points"]
        p2 = int(t2["points"]) if float(t2["points"]).is_integer() else t2["points"]
        st.markdown(
            f"""
            <div class="score-banner">
                <div class="score-team">
                    <div class="score-code">{t1['team_name']}</div>
                    <div class="score-val">{p1}</div>
                </div>
                <div class="score-divider">SCORE</div>
                <div class="score-team">
                    <div class="score-code">{t2['team_name']}</div>
                    <div class="score-val">{p2}</div>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

    if not events:
        st.info("Events have not been loaded for this meet yet.")
        return

    # Track whether user is following the live event or manually browsing another event
    if "spectator_follow_live" not in st.session_state:
        st.session_state.spectator_follow_live = True
    if "spectator_selected_event_id" not in st.session_state or st.session_state.spectator_follow_live:
        st.session_state.spectator_selected_event_id = live_event_id

    event_ids = [ev["event_id"] for ev in events]
    events_by_id = {ev["event_id"]: ev for ev in events}

    if st.session_state.spectator_selected_event_id not in events_by_id:
        st.session_state.spectator_selected_event_id = live_event_id

    def _on_event_change() -> None:
        chosen = st.session_state.spectator_event_picker
        st.session_state.spectator_selected_event_id = chosen
        st.session_state.spectator_follow_live = (chosen == live_event_id)

    st.selectbox(
        "Select Event",
        options=event_ids,
        index=event_ids.index(st.session_state.spectator_selected_event_id),
        format_func=lambda eid: _format_event_option(events_by_id[eid]),
        key="spectator_event_picker",
        on_change=_on_event_change,
        label_visibility="collapsed",
    )

    # Show quick "Jump to Live" button whenever browsing a completed/upcoming event
    if not st.session_state.spectator_follow_live and live_event_id is not None:
        if st.button("🔴 Jump to Live Event in Pool", use_container_width=True):
            st.session_state.spectator_follow_live = True
            st.session_state.spectator_selected_event_id = live_event_id
            st.rerun()

    selected_ev = events_by_id[st.session_state.spectator_selected_event_id]
    entries = selected_ev["entries"]

    if not entries:
        st.info(f"No heat sheet seeded yet for Event {selected_ev['event_number']}: {selected_ev['event_name']}.")
        return

    # Group entries by heat
    heats: dict[int, list[dict]] = {}
    for entry in entries:
        heats.setdefault(entry["heat"], []).append(entry)

    total_heats = len(heats)
    status = selected_ev["status"]

    # Determine which heat is actively in the water if multiple heats exist
    active_heat_num = None
    if status == "LIVE":
        for h_num in sorted(heats.keys()):
            if any(row["final_time"] is None for row in heats[h_num]):
                active_heat_num = h_num
                break

    for h_num in sorted(heats.keys()):
        if status == "LIVE" and (active_heat_num is None or h_num == active_heat_num):
            status_html = (
                f'<span class="pill-live"><span class="live-dot"></span>Live · '
                f'Event {selected_ev["event_number"]} · Heat {h_num} of {total_heats}</span>'
            )
        elif status == "COMPLETED" or (status == "LIVE" and active_heat_num and h_num < active_heat_num):
            status_html = (
                f'<span class="pill-completed">✓ Completed · '
                f'Event {selected_ev["event_number"]} · Heat {h_num} of {total_heats}</span>'
            )
        else:
            status_html = (
                f'<span class="pill-upcoming">🕒 Upcoming · '
                f'Event {selected_ev["event_number"]} · Heat {h_num} of {total_heats}</span>'
            )

        rows_html = []
        for row in heats[h_num]:
            if row["final_time"]:
                place_html = f'<span class="place-tag">{row["place"]}</span>' if row["place"] else ""
                badge_html = row.get("miaa_badge") or ""
                right_html = f'{place_html}<span class="final-time">{row["final_time"]}</span>{badge_html}'
            else:
                right_html = f'<span class="seed-time">Seed {row["seed_time"]}</span>'

            rows_html.append(
                f'<div class="lane-row">'
                f'<div class="lane-num">{row["lane"] or "-"}</div>'
                f'<div class="lane-info">'
                f'<div class="swimmer-name">{row["swimmer_name"]}</div>'
                f'<div class="team-sub">{row["team_name"] or row["team_code"]}</div>'
                f'</div>'
                f'<div class="lane-result">{right_html}</div>'
                f'</div>'
            )

        st.markdown(
            f'<div class="heat-header">'
            f'<div class="heat-title">{selected_ev["event_name"]}</div>'
            f'<div class="heat-meta">{status_html}</div>'
            f'</div>'
            f'<div class="lane-list">{"".join(rows_html)}</div>',
            unsafe_allow_html=True,
        )
        st.markdown(
            f"""
            <div class="heat-header">
                <div class="heat-title">{selected_ev['event_name']}</div>
                <div class="heat-meta">{status_html}</div>
            </div>
            <div class="lane-list">
                {''.join(rows_html)}
            </div>
            """,
            unsafe_allow_html=True,
        )


def render_spectator_page(
    repo: Optional[SwimRepository] = None,
    meet_id: Optional[int] = None,
) -> None:
    _inject_mobile_scoreboard_css()
    active_repo = repo or _get_default_repository()
    if meet_id is None:
        meet_param = st.query_params.get("meet") or st.query_params.get("meet_id")
        meet_id = int(meet_param) if meet_param and str(meet_param).isdigit() else None
    _render_live_scoreboard_fragment(repo=active_repo, meet_id=meet_id)
