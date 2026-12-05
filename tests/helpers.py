"""Shared scenario helpers for the station tests."""

from __future__ import annotations

import sys
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paperstation.model import StationError  # noqa: E402
from paperstation.service import Station  # noqa: E402


def station() -> Station:
    return Station(precision=6)


def q(exact: str) -> Fraction:
    return Fraction(exact)


def setup_base(precision: int = 6):
    st = Station(precision=precision)
    st.create_workshop({"id": "A", "name": "甲厂"})
    st.create_workshop({"id": "B", "name": "乙厂"})
    st.create_workshop({"id": "C", "name": "丙厂"})
    st.set_quota("A", {"month": "2026-12", "load_limit": "100"})
    st.set_quota("B", {"month": "2026-12", "load_limit": "100"})
    st.set_quota("C", {"month": "2026-12", "load_limit": "100"})
    st.create_cycle(
        {
            "id": "cyc-1",
            "month": "2026-12",
            "volume_capacity": "1000",
            "load_capacity": "100",
        }
    )
    return st


def receive(st, workshop, volume, load, *, verify=None, stage=None, feed=None, receipt=None):
    body = {"workshop": workshop, "volume": volume, "load": load}
    if receipt:
        body["receipt"] = receipt
    intake = st.create_intake(body)["intake"]["id"]
    if verify is not None:
        v = {"volume": verify[0], "load": verify[1]}
        if len(verify) > 2:
            v["receipt"] = verify[2]
        st.verify_intake(intake, v)
    if stage is not None:
        st.stage_intake(intake, {"slot_id": stage})
    if feed is not None:
        st.feed_intake(intake, {"cycle_id": feed})
    return intake
