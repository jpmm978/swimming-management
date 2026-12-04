from typing import Any, Dict, List, Optional
import streamlit as st


def inject_event_rail_css() -> None:
    st.markdown("""
    <style>
        /* Tighten vertical spacing inside the Meet Events rail */
        div[data-testid="stVerticalBlock"]:has(.sc-rail-anchor) {
            gap: 0.35rem !important;
        }
        div[data-testid="stVerticalBlock"]:has(.sc-rail-anchor) div[data-testid="stButton"] {
            margin-bottom: 0 !important;
        }
        div[data-testid="stVerticalBlock"]:has(.sc-rail-anchor) div[data-testid="stButton"] > button {
            width: 100% !important;
            min-height: 2.15rem !important;
            padding: 0.35rem 0.65rem !important;
            border-radius: 6px !important;
            font-size: 0.83rem !important;
            font-weight: 500 !important;
            display: flex !important;
            justify-content: flex-start !important;
            text-align: left !important;
            background-color: #F8FAFC;
            border: 1px solid #E2E8F0;
            color: #334155;
        }
        div[data-testid="stVerticalBlock"]:has(.sc-rail-anchor) div[data-testid="stButton"] > button p {
            text-align: left !important;
            width: 100% !important;
            margin: 0 !important;
        }
        div[data-testid="stVerticalBlock"]:has(.sc-rail-anchor) div[data-testid="stButton"] > button:hover {
            background-color: #EFF6FF;
            border-color: #93C5FD;
        }
    </style>
    """, unsafe_allow_html=True)


def classify_event_state(ev: Dict[str, Any]) -> str:
    """Returns 'entered', 'seeded', or 'empty' based on meet event data."""
    if ev.get("is_scored") or ev.get("entered_count", 0) > 0:
        return "entered"
    if ev.get("seeded_count", 0) > 0:
        return "seeded"
    return "empty"


def render_event_rail(
    events: List[Dict[str, Any]],
    state_key: str = "mc_selected_event_code",
) -> Optional[Dict[str, Any]]:
    """Renders a compact, Swimcloud-style right-hand Event Navigator Rail."""
    inject_event_rail_css()

    if not events:
        st.info("No events loaded for this meet.")
        return None

    valid_codes = [e["event_code"] for e in events]
    if state_key not in st.session_state or st.session_state[state_key] not in valid_codes:
        st.session_state[state_key] = valid_codes[0]

    entered_total = sum(1 for e in events if classify_event_state(e) == "entered")

    with st.container(border=True):
        st.markdown(
            f"**Meet Events** &nbsp; "
            f"<span style='background:#DCFCE7;color:#15803D;padding:2px 8px;"
            f"border-radius:999px;font-size:0.75rem;font-weight:600;'>"
            f"{entered_total}/{len(events)} Entered</span>",
            unsafe_allow_html=True,
        )

        search_q = st.text_input(
            "Filter events",
            placeholder="Search event code or name...",
            label_visibility="collapsed",
            key=f"{state_key}_search",
        ).strip().lower()

        filter_mode = st.segmented_control(
            "Status",
            options=["All", "Pending", "Entered"],
            default="All",
            label_visibility="collapsed",
            key=f"{state_key}_filter",
        )

        # Scrollable compact list of quick-link event buttons
        with st.container(height=580, border=False):
            st.markdown('<span class="sc-rail-anchor" style="display:none;"></span>', unsafe_allow_html=True)
            for ev in events:
                ev_code = ev["event_code"]
                ev_name = ev.get("event_name", ev_code)
                state = classify_event_state(ev)

                if search_q and search_q not in f"{ev_code} {ev_name}".lower():
                    continue
                if filter_mode == "Pending" and state == "entered":
                    continue
                if filter_mode == "Entered" and state != "entered":
                    continue

                is_active = ev_code == st.session_state[state_key]
                if state == "entered":
                    icon = "🟢"
                    suffix = f" ({ev.get('entered_count', 0)})"
                elif state == "seeded":
                    icon = "🟡"
                    suffix = f" [{ev.get('seeded_count', 0)}]"
                else:
                    icon = "⚪"
                    suffix = ""

                active_prefix = "▶ " if is_active else ""
                if st.button(
                    f"{active_prefix}{icon} {ev_name}{suffix}",
                    key=f"{state_key}_btn_{ev_code}",
                    type="primary" if is_active else "secondary",
                    use_container_width=True,
                ):
                    st.session_state[state_key] = ev_code
                    st.rerun()

    return next(
        (e for e in events if e["event_code"] == st.session_state[state_key]),
        events[0],
    )
