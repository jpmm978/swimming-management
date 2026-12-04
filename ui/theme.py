import streamlit as st


def apply_swimcloud_theme() -> None:
    st.markdown("""
    <style>
        /* App background & clean typography */
        .stApp {
            background-color: #F3F4F6;
            font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
        }

        /* Top Navy Meet Banner */
        .sc-topbar {
            background-color: #0F294A;
            color: #FFFFFF;
            padding: 14px 20px;
            border-radius: 8px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 16px;
        }
        .sc-topbar-title {
            font-size: 1.15rem;
            font-weight: 700;
            letter-spacing: -0.01em;
        }

        /* White Elevated Cards */
        div[data-testid="stVerticalBlockBorderWrapper"] {
            background-color: #FFFFFF;
            border: 1px solid #E5E7EB !important;
            border-radius: 8px !important;
            box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
        }

        /* Tabular monospace-aligned swim times */
        .sc-time {
            font-variant-numeric: tabular-nums;
            font-weight: 500;
            color: #111827;
        }
        .sc-seed {
            font-variant-numeric: tabular-nums;
            color: #1D6CE0;
        }

        /* Status Pills */
        .sc-badge {
            display: inline-block;
            padding: 3px 10px;
            border-radius: 999px;
            font-size: 0.78rem;
            font-weight: 600;
        }
        .sc-upcoming   { background: #F3F4F6; color: #4B5563; border: 1px solid #E5E7EB; }
        .sc-seeded     { background: #FFFFFF; color: #111827; border: 1px solid #D1D5DB; }
        .sc-inprogress { background: #FEF3C7; color: #B45309; border: 1px solid #FDE68A; }
        .sc-scored     { background: #DCFCE7; color: #15803D; border: 1px solid #BBF7D0; }
        .sc-conflict   { background: #FEE2E2; color: #B91C1C; font-size: 0.75rem; padding: 2px 8px; border-radius: 4px; }
    </style>
    """, unsafe_allow_html=True)


def status_badge(status: str) -> str:
    key = status.lower().replace(" ", "").replace("/", "")
    css_class = {
        "upcoming": "sc-upcoming",
        "seated": "sc-seeded",
        "seeded": "sc-seeded",
        "inprogress": "sc-inprogress",
        "completed": "sc-scored",
        "completedentered": "sc-scored",
        "scored": "sc-scored",
    }.get(key, "sc-upcoming")
    return f'<span class="sc-badge {css_class}">{status}</span>'
