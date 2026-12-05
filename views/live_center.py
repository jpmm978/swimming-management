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
