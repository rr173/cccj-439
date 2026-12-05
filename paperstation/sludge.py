"""Sludge sealing, re-bagging, outbound custody and follow-up quarantine.

After a treatment cycle is closed the filter-press sludge is bagged with a
unique bag number and an integer-kilogram net weight.  Bags may be mixed
whole and repackaged (a *re-bag* event); the lineage is a directed graph:

* one re-bag event lists every consumed old bag and every new bag;
* thorough mixing means every new bag may contain material from *every* old
  bag, so the recorded edges are the complete old -> new bipartite graph;
* traceability follows the actual event direction (old -> new).  Co-input
  bags are siblings and never pull one another's other destinations into
  scope.

Outbound waybills record carrier and destination plant plus the loaded bags.
Custody facts (load / sign / reject / return) are append-only: a sign fact
is never overwritten by a later reject or return.  A bag has at most one
active custody leg; after a rejection it stays with the carrier until the
station confirms physical return, after which it may be shipped again.

An abnormal lab report designates either a closed source cycle or any bag
number (including a retired old bag).  While the report is open its scope is
the directed downstream reachability of that source plus the special rule
that original bags sealed for the reported cycle *after* the report was
registered are immediately quarantined too.  Coverage is derived live from
the graph and the custody log, so reports always show the current physical
bags, their custodian and the remaining handovers.

Everything here runs under the station's single re-entrant lock (the mixin
is combined with :class:`~paperstation.service.Station`); batch requests are
validated in full before any state change, and every write supports the
standard receipt idempotency/conflict machinery.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .model import (
    CLOSED,
    StationError,
    conflict,
    invalid,
    not_found,
    utcnow,
)

# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------

BAG_ORIGINAL = "original"   # sealed directly from a closed treatment cycle
BAG_REPACKED = "repacked"   # created by a re-bag (mix-and-repackage) event

HOLDER_STATION = "station"
HOLDER_CARRIER = "carrier"
HOLDER_PLANT = "plant"

STATE_AT_STATION = "at_station"
STATE_WITH_CARRIER = "with_carrier"        # loaded, awaiting plant handover
STATE_CARRIER_REJECTED = "carrier_rejected"  # rejected; awaiting return
STATE_AT_PLANT = "at_plant"               # signed for by the disposal plant

EVENT_LOAD = "load"
EVENT_SIGN = "sign"
EVENT_REJECT = "reject"
EVENT_RETURN = "return"

ACTION_SIGNED = "signed"
ACTION_REJECTED = "rejected"

REPORT_OPEN = "open"
REPORT_CLOSED = "closed"

# accepted aliases for handover actions
_ACTION_ALIASES = {
    "signed": ACTION_SIGNED,
    "sign": ACTION_SIGNED,
    "signoff": ACTION_SIGNED,
    "签收": ACTION_SIGNED,
    "已签收": ACTION_SIGNED,
    "rejected": ACTION_REJECTED,
    "reject": ACTION_REJECTED,
    "refused": ACTION_REJECTED,
    "拒收": ACTION_REJECTED,
    "已拒收": ACTION_REJECTED,
}


# ---------------------------------------------------------------------------
# domain records
# ---------------------------------------------------------------------------

@dataclass
class SludgeBag:
    bag_no: str
    net_kg: int                      # positive integer kilograms, immutable
    kind: str                        # original | repacked
    create_seq: int                  # per-bag monotonic order (stable listing)
    registered_order: int            # global sludge-write order that created it
    sealed_at: str = field(default_factory=utcnow)
    cycle_id: Optional[str] = None   # source cycle for original bags
    receipt: Optional[str] = None
    retired: bool = False            # consumed as an old bag by a re-bag event
    retired_by_event: Optional[str] = None
    created_by_event: Optional[str] = None  # re-bag event that made this bag


@dataclass
class RebagEvent:
    id: str
    old_bags: List[str]              # every consumed whole bag, request order
    new_bags: List[str]              # every new bag number, request order
    old_total_kg: int
    new_total_kg: int
    seq: int                         # global write order
    created: str = field(default_factory=utcnow)
    note: Optional[str] = None
    receipt: Optional[str] = None


@dataclass
class Shipment:
    id: str
    carrier: str                     # 承运人
    plant: str                       # 目的处置厂
    bag_nos: List[str]
    seq: int
    created: str = field(default_factory=utcnow)
    note: Optional[str] = None
    receipt: Optional[str] = None


@dataclass
class CustodyEvent:
    seq: int
    bag_no: str
    kind: str                        # load | sign | reject | return
    at: str
    shipment_id: Optional[str] = None
    carrier: Optional[str] = None
    plant: Optional[str] = None      # plant involved in this fact
    reason: Optional[str] = None
    batch_id: Optional[str] = None


@dataclass
class SludgeBatch:
    """A grouped handover (sign/reject) or return confirmation."""

    id: str
    kind: str                        # handover | return
    shipment_id: str
    at: str
    items: List[dict] = field(default_factory=list)
    note: Optional[str] = None
    receipt: Optional[str] = None


@dataclass
class QuarantineReport:
    id: str
    lab_no: str                      # 化验单号 (unique business key)
    target_type: str                 # cycle | bag
    target_id: str
    source_cycle_ids: List[str]      # root cycles behind the designated source
    seq: int                         # global write order
    created: str = field(default_factory=utcnow)
    note: Optional[str] = None
    receipt: Optional[str] = None
    status: str = REPORT_OPEN
    release_lab_no: Optional[str] = None   # 解除化验单号
    closed_at: Optional[str] = None
    close_note: Optional[str] = None
    snapshot: Optional[dict] = None       # frozen list + credentials at close


@dataclass
class IsolationReceipt:
    """Per-report, per-bag isolation acknowledgement from the signing plant."""

    report_id: str
    bag_no: str
    plant: str                       # the actual signing disposal plant
    seq: int
    at: str = field(default_factory=utcnow)
    id: Optional[str] = None
    ack_no: Optional[str] = None     # 回执编号
    note: Optional[str] = None
    receipt: Optional[str] = None


# ---------------------------------------------------------------------------
# input helpers
# ---------------------------------------------------------------------------

def _kg(value, field_name: str = "net_kg") -> int:
    """Positive integer kilogram weight (JSON int or integral digit string)."""
    if isinstance(value, bool):
        raise invalid(f"{field_name} must be a positive integer (kilograms)")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        raise invalid(f"{field_name} must be a positive integer (kilograms)")
    if number <= 0:
        raise invalid(f"{field_name} must be a positive integer (kilograms)")
    return number


def _text(body: dict, *keys: str, required: bool = True) -> Optional[str]:
    for key in keys:
        if key in body and body.get(key) is not None:
            value = body.get(key)
            if not isinstance(value, str) or not value.strip():
                raise invalid(f"{key} must be a non-empty string")
            return value.strip()
    if required:
        raise invalid(f"one of {', '.join(keys)} is required")
    return None


def _string_list(value, field_name: str) -> List[str]:
    if not isinstance(value, list) or not value:
        raise invalid(f"{field_name} must be a non-empty list of bag numbers")
    result: List[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise invalid(f"every item in {field_name} must be a non-empty bag number")
        result.append(item.strip())
    return result


# ---------------------------------------------------------------------------
# ledger mixin
# ---------------------------------------------------------------------------

class SludgeLedger:
    """Sludge business operations; mixed into :class:`Station`."""

    # state containers (sludge_bags, rebag_events, shipments, custody_events,
    # bag_events, sludge_batches, reports, report_by_lab_no,
    # isolation_receipts) are initialised by StationCore.__init__.

    # ------------------------------------------------------------------
    # small sequence helpers
    # ------------------------------------------------------------------
    def _sludge_order(self) -> int:
        self._counters["sludge_order"] = self._counters.get("sludge_order", 0) + 1
        return self._counters["sludge_order"]

    def _bag_create_seq(self) -> int:
        self._counters["sludge_bag_seq"] = self._counters.get("sludge_bag_seq", 0) + 1
        return self._counters["sludge_bag_seq"]

    def _custody_event_seq(self) -> int:
        self._counters["custody_event_seq"] = (
            self._counters.get("custody_event_seq", 0) + 1
        )
        return self._counters["custody_event_seq"]

    def sludge_bag(self, bag_no: str) -> SludgeBag:
        bag = self.sludge_bags.get(bag_no)
        if bag is None:
            raise not_found("sludge bag", bag_no)
        return bag

    def sludge_report(self, report_id: str) -> QuarantineReport:
        report = self.reports.get(report_id)
        if report is None:
            raise not_found("quarantine report", report_id)
        return report

    def sludge_shipment(self, shipment_id: str) -> Shipment:
        shipment = self.shipments.get(shipment_id)
        if shipment is None:
            raise not_found("outbound shipment", shipment_id)
        return shipment

    # ------------------------------------------------------------------
    # lineage graph and custody derivation
    # ------------------------------------------------------------------
    def _rebag_graph(self) -> Tuple[Dict[str, List[str]], Dict[str, List[str]], Dict[Tuple[str, str], str]]:
        forward: Dict[str, List[str]] = {}
        backward: Dict[str, List[str]] = {}
        edge_event: Dict[Tuple[str, str], str] = {}
        for event in self.rebag_events.values():
            for old in event.old_bags:
                forward.setdefault(old, [])
                for new in event.new_bags:
                    if new not in forward[old]:
                        forward[old].append(new)
                    backward.setdefault(new, [])
                    if old not in backward[new]:
                        backward[new].append(old)
                    edge_event[(old, new)] = event.id
        return forward, backward, edge_event

    def _trace(self, seeds: List[str]) -> dict:
        """Directed forward reachability from seed bag numbers.

        Returns ``reachable`` (every bag node crossed, retired or not),
        ``current`` (reachable bags still circulating) and ``chains`` mapping
        each reached node to the shortest event-path from a seed.
        """
        forward, _backward, edge_event = self._rebag_graph()
        prev: Dict[str, Tuple[str, str]] = {}   # node -> (from_node, rebag_id)
        visited = set()
        queue: List[str] = []
        for seed in seeds:
            if seed not in visited:
                visited.add(seed)
                queue.append(seed)
        while queue:
            node = queue.pop(0)
            for nxt in forward.get(node, []):
                if nxt not in visited:
                    visited.add(nxt)
                    prev[nxt] = (node, edge_event[(node, nxt)])
                    queue.append(nxt)
        chains: Dict[str, List[dict]] = {}
        for node in visited:
            steps: List[dict] = []
            cur = node
            while cur in prev:
                from_node, event_id = prev[cur]
                steps.append(
                    {"rebag_id": event_id, "from_bag": from_node, "to_bag": cur}
                )
                cur = from_node
            steps.reverse()
            chains[node] = steps
        current = [
            no for no in visited
            if no in self.sludge_bags and not self.sludge_bags[no].retired
        ]
        current.sort(key=lambda no: self.sludge_bags[no].create_seq)
        return {"reachable": visited, "current": current, "chains": chains}

    def _root_cycles(self, bag_no: str) -> List[str]:
        """All source-cycle ids feeding a bag through reverse re-bag edges."""
        _forward, backward, _edge = self._rebag_graph()
        cycles: List[str] = []
        seen = {bag_no}
        stack = [bag_no]
        while stack:
            node = stack.pop()
            bag = self.sludge_bags.get(node)
            if bag is not None and bag.kind == BAG_ORIGINAL and bag.cycle_id:
                if bag.cycle_id not in cycles:
                    cycles.append(bag.cycle_id)
            for parent in backward.get(node, []):
                if parent not in seen:
                    seen.add(parent)
                    stack.append(parent)
        return sorted(cycles)

    def custody_state(self, bag_no: str) -> dict:
        """Derive the single current custody chain from append-only facts."""
        seqs = self.bag_events.get(bag_no, [])
        events = [self.custody_events[s] for s in seqs if s in self.custody_events]
        events.sort(key=lambda e: e.seq)
        holder = HOLDER_STATION
        state = STATE_AT_STATION
        leg: Optional[dict] = None
        last: Optional[CustodyEvent] = None
        for event in events:
            last = event
            if event.kind == EVENT_LOAD:
                holder = HOLDER_CARRIER
                state = STATE_WITH_CARRIER
                leg = {
                    "shipment_id": event.shipment_id,
                    "load_seq": event.seq,
                    "carrier": event.carrier,
                    "plant": event.plant,
                    "outcome": None,
                }
            elif event.kind == EVENT_SIGN:
                holder = HOLDER_PLANT
                state = STATE_AT_PLANT
                if leg is not None:
                    leg["outcome"] = ACTION_SIGNED
            elif event.kind == EVENT_REJECT:
                holder = HOLDER_CARRIER
                state = STATE_CARRIER_REJECTED
                if leg is not None:
                    leg["outcome"] = ACTION_REJECTED
            elif event.kind == EVENT_RETURN:
                holder = HOLDER_STATION
                state = STATE_AT_STATION
                leg = None
        if holder == HOLDER_CARRIER and leg is not None:
            party = leg["carrier"]
            carrier = leg["carrier"]
            plant = leg["plant"]
            shipment_id = leg["shipment_id"]
        elif holder == HOLDER_PLANT:
            party = last.plant if last else None
            carrier = leg["carrier"] if leg else (last.carrier if last else None)
            plant = last.plant if last else None
            shipment_id = leg["shipment_id"] if leg else (last.shipment_id if last else None)
        else:
            party = None
            carrier = leg["carrier"] if leg else None
            plant = leg["plant"] if leg else None
            shipment_id = last.shipment_id if last else None
        return {
            "holder": holder,
            "state": state,
            "party": party,
            "carrier": carrier,
            "plant": plant,
            "shipment_id": shipment_id,
            "active_leg": leg,
            "events": events,
        }

    # ------------------------------------------------------------------
    # views
    # ------------------------------------------------------------------
    def custody_view(self, bag_no: str, cust: Optional[dict] = None) -> dict:
        cust = cust or self.custody_state(bag_no)
        return {
            "holder": cust["holder"],
            "state": cust["state"],
            "party": cust["party"],
            "carrier": cust["carrier"],
            "plant": cust["plant"],
            "shipment_id": cust["shipment_id"],
        }

    def shipment_leg_view(self, shipment: "Shipment", bag_no: str) -> dict:
        """Custody state of one bag *on this waybill's leg* only.

        A bag can travel on several waybills over its lifetime (rejected ->
        returned -> re-shipped); a waybill view must reflect the facts
        recorded against that waybill rather than the bag's latest leg.
        """
        events = sorted(
            (
                e
                for e in self.custody_events.values()
                if e.shipment_id == shipment.id and e.bag_no == bag_no
            ),
            key=lambda e: e.seq,
        )
        holder = HOLDER_CARRIER
        state = STATE_WITH_CARRIER
        carrier = shipment.carrier
        plant = shipment.plant
        outcome: Optional[str] = None
        for event in events:
            if event.kind == EVENT_LOAD:
                holder = HOLDER_CARRIER
                state = STATE_WITH_CARRIER
                carrier = event.carrier or shipment.carrier
                plant = event.plant or shipment.plant
                outcome = None
            elif event.kind == EVENT_SIGN:
                holder = HOLDER_PLANT
                state = STATE_AT_PLANT
                plant = event.plant or plant
                outcome = ACTION_SIGNED
            elif event.kind == EVENT_REJECT:
                holder = HOLDER_CARRIER
                state = STATE_CARRIER_REJECTED
                plant = event.plant or plant
                outcome = ACTION_REJECTED
            elif event.kind == EVENT_RETURN:
                holder = HOLDER_STATION
                state = STATE_AT_STATION
                outcome = EVENT_RETURN
        party = plant if holder == HOLDER_PLANT else (carrier if holder == HOLDER_CARRIER else None)
        return {
            "holder": holder,
            "state": state,
            "party": party,
            "carrier": carrier,
            "plant": plant,
            "shipment_id": shipment.id,
            "leg_outcome": outcome,
        }

    def custody_event_view(self, event: CustodyEvent) -> dict:
        return {
            "seq": event.seq,
            "kind": event.kind,
            "bag_no": event.bag_no,
            "at": event.at,
            "shipment_id": event.shipment_id,
            "carrier": event.carrier,
            "plant": event.plant,
            "reason": event.reason,
            "batch_id": event.batch_id,
        }

    def iso_view(self, receipt: IsolationReceipt) -> dict:
        return {
            "id": receipt.id,
            "report_id": receipt.report_id,
            "bag_no": receipt.bag_no,
            "plant": receipt.plant,
            "ack_no": receipt.ack_no,
            "note": receipt.note,
            "seq": receipt.seq,
            "at": receipt.at,
        }

    def bag_lineage_view(self, bag: SludgeBag) -> dict:
        _forward, _backward, edge_event = self._rebag_graph()
        parents: List[dict] = []
        children: List[dict] = []
        for event in self.rebag_events.values():
            if bag.bag_no in event.new_bags:
                for old in event.old_bags:
                    parents.append(
                        {"rebag_id": event.id, "event_at": event.created, "input_bag": old}
                    )
            if bag.bag_no in event.old_bags:
                for new in event.new_bags:
                    children.append(
                        {"rebag_id": event.id, "event_at": event.created, "output_bag": new}
                    )
        return {"parents": parents, "children": children}

    def bag_view(self, bag: SludgeBag) -> dict:
        cust = self.custody_state(bag.bag_no)
        covering = [
            {
                "report_id": r.id,
                "lab_no": r.lab_no,
                "status": r.status,
            }
            for r in self.reports.values()
            if r.status == REPORT_OPEN
            and any(e["bag_no"] == bag.bag_no for e in self._report_affected_entries(r))
        ]
        return {
            "bag_no": bag.bag_no,
            "net_kg": bag.net_kg,
            "kind": bag.kind,
            "cycle_id": bag.cycle_id,
            "status": "retired" if bag.retired else "active",
            "sealed_at": bag.sealed_at,
            "registered_order": bag.registered_order,
            "retired": bag.retired,
            "retired_by_event": bag.retired_by_event,
            "created_by_event": bag.created_by_event,
            "lineage": self.bag_lineage_view(bag),
            "custody": self.custody_view(bag.bag_no, cust),
            "events": [self.custody_event_view(e) for e in cust["events"]],
            "open_reports": covering,
        }

    def rebag_view(self, event: RebagEvent) -> dict:
        return {
            "id": event.id,
            "old_bags": [self.bag_view(self.sludge_bags[no]) for no in event.old_bags],
            "new_bags": [self.bag_view(self.sludge_bags[no]) for no in event.new_bags],
            "old_total_kg": event.old_total_kg,
            "new_total_kg": event.new_total_kg,
            "edges": [
                {"from_bag": old, "to_bag": new}
                for old in event.old_bags
                for new in event.new_bags
            ],
            "note": event.note,
            "created": event.created,
        }

    def batch_view(self, batch: SludgeBatch) -> dict:
        return {
            "id": batch.id,
            "kind": batch.kind,
            "shipment_id": batch.shipment_id,
            "at": batch.at,
            "items": list(batch.items),
            "note": batch.note,
        }

    def shipment_view(self, shipment: Shipment) -> dict:
        events = [
            self.custody_event_view(e)
            for e in self.custody_events.values()
            if e.shipment_id == shipment.id
        ]
        events.sort(key=lambda e: e["seq"])
        bag_states = []
        counts = {"pending_handover": 0, "signed": 0, "rejected": 0, "returned": 0, "at_station": 0}
        for no in shipment.bag_nos:
            bag = self.sludge_bag(no)
            leg = self.shipment_leg_view(shipment, no)
            entry = {
                "bag_no": no,
                "net_kg": bag.net_kg,
                "status": "retired" if bag.retired else "active",
                "custody": {k: leg[k] for k in ("holder", "state", "party", "carrier", "plant", "shipment_id")},
            }
            bag_states.append(entry)
            if leg["state"] == STATE_WITH_CARRIER:
                counts["pending_handover"] += 1
            elif leg["state"] == STATE_AT_PLANT:
                counts["signed"] += 1
            elif leg["state"] == STATE_CARRIER_REJECTED:
                counts["rejected"] += 1
            elif leg["leg_outcome"] == EVENT_RETURN:
                counts["returned"] += 1
            else:
                counts["at_station"] += 1
        batches = [
            self.batch_view(b)
            for b in self.sludge_batches.values()
            if b.shipment_id == shipment.id
        ]
        batches.sort(key=lambda b: b["id"])
        return {
            "id": shipment.id,
            "carrier": shipment.carrier,
            "plant": shipment.plant,
            "bag_nos": list(shipment.bag_nos),
            "note": shipment.note,
            "created": shipment.created,
            "bag_states": bag_states,
            "state_counts": counts,
            "batches": batches,
            "events": events,
        }

    # ------------------------------------------------------------------
    # report scope computation
    # ------------------------------------------------------------------
    def _relationship_view(
        self,
        target_type: str,
        target_id: str,
        bag_no: str,
        chain: List[dict],
        *,
        extra: Optional[dict] = None,
    ) -> dict:
        if extra is not None:
            return extra
        if chain:
            return {
                "relation": "repacked_descendant",
                "hops": len(chain),
                "path": chain,
            }
        if target_type == "cycle":
            bag = self.sludge_bags.get(bag_no)
            if bag is not None and bag.kind == BAG_ORIGINAL and bag.cycle_id == target_id:
                return {
                    "relation": "cycle_original_bag",
                    "cycle_id": target_id,
                    "hops": 0,
                    "path": [],
                }
        if target_type == "bag" and bag_no == target_id:
            return {"relation": "target_bag", "bag_no": target_id, "hops": 0, "path": []}
        return {"relation": "downstream", "hops": 0, "path": []}

    def _isolation_view(self, report: QuarantineReport, bag: SludgeBag, cust: dict) -> dict:
        ack = self.isolation_receipts.get((report.id, bag.bag_no))
        if cust["holder"] == HOLDER_STATION:
            return {
                "status": "station_isolated",
                "satisfied": True,
                "basis": "in_place",
                "required_action": None,
                "required_by": None,
                "receipt": None,
            }
        if cust["holder"] == HOLDER_PLANT:
            if ack is not None and ack.plant == cust["plant"]:
                return {
                    "status": "plant_confirmed",
                    "satisfied": True,
                    "basis": "plant_receipt",
                    "required_action": None,
                    "required_by": None,
                    "receipt": self.iso_view(ack),
                }
            return {
                "status": "awaiting_plant_receipt",
                "satisfied": False,
                "basis": None,
                "required_action": "plant_isolation_receipt",
                "required_by": cust["plant"],
                "plant": cust["plant"],
                "receipt": None,
            }
        if cust["state"] == STATE_CARRIER_REJECTED:
            return {
                "status": "awaiting_return",
                "satisfied": False,
                "basis": None,
                "required_action": "station_confirm_return",
                "required_by": "处理站",
                "carrier": cust["carrier"],
                "shipment_id": cust["shipment_id"],
                "receipt": None,
            }
        return {
            "status": "awaiting_rejection",
            "satisfied": False,
            "basis": None,
            "required_action": "plant_reject",
            "required_by": cust["plant"] or "目的处置厂",
            "plant": cust["plant"],
            "carrier": cust["carrier"],
            "shipment_id": cust["shipment_id"],
            "receipt": None,
        }

    def _affected_entry(
        self,
        report: Optional[QuarantineReport],
        bag_no: str,
        relationship: dict,
        *,
        include_isolation: bool = True,
    ) -> dict:
        bag = self.sludge_bags[bag_no]
        cust = self.custody_state(bag_no)
        entry = {
            "bag_no": bag_no,
            "net_kg": bag.net_kg,
            "kind": bag.kind,
            "cycle_id": bag.cycle_id,
            "bag_status": "retired" if bag.retired else "active",
            "relationship": relationship,
            "custodian": self.custody_view(bag_no, cust),
        }
        if include_isolation and report is not None:
            entry["isolation"] = self._isolation_view(report, bag, cust)
        return entry

    def _report_affected_entries(self, report: QuarantineReport) -> List[dict]:
        """Live, deduplicated list of current bags covered by an open report."""
        entries: Dict[str, dict] = {}
        if report.target_type == "cycle":
            seeds = [
                bag.bag_no
                for bag in sorted(self.sludge_bags.values(), key=lambda b: b.create_seq)
                if bag.kind == BAG_ORIGINAL and bag.cycle_id == report.target_id
            ]
        else:
            seeds = [report.target_id]
        trace = self._trace(seeds)
        for bag_no in trace["current"]:
            relationship = self._relationship_view(
                report.target_type,
                report.target_id,
                bag_no,
                trace["chains"].get(bag_no, []),
            )
            entries[bag_no] = self._affected_entry(report, bag_no, relationship)
        # Special rule: original bags of the source cycle(s) registered after
        # the report exists are immediately covered even for a bag anchor.
        for cycle_id in report.source_cycle_ids:
            for bag in self.sludge_bags.values():
                if bag.kind != BAG_ORIGINAL or bag.cycle_id != cycle_id:
                    continue
                if bag.registered_order <= report.seq:
                    continue
                if bag.bag_no in entries:
                    continue
                relationship = {
                    "relation": "later_original_of_source_cycle",
                    "cycle_id": cycle_id,
                    "hops": 0,
                    "path": [],
                }
                entries[bag.bag_no] = self._affected_entry(report, bag.bag_no, relationship)
        return [entries[no] for no in sorted(entries, key=lambda n: self.sludge_bags[n].create_seq)]

    def _report_todos(self, entries: List[dict]) -> List[dict]:
        todos: List[dict] = []
        for entry in entries:
            iso = entry["isolation"]
            if iso["satisfied"]:
                continue
            todo = {
                "bag_no": entry["bag_no"],
                "net_kg": entry["net_kg"],
                "action": iso["required_action"],
                "required_by": iso.get("required_by"),
                "custodian": entry["custodian"],
            }
            if iso["required_action"] == "plant_reject":
                todo["instruction"] = (
                    "该袋在承运人手上且被追封，处置厂不得正常签收，"
                    "请在交接中办理拒收，随后由承运人退回"
                )
                todo["shipment_id"] = iso.get("shipment_id")
            elif iso["required_action"] == "station_confirm_return":
                todo["instruction"] = (
                    "该袋已被拒收并由承运人保管，请处理站确认实物返抵，"
                    "返抵后自动处于站内隔离"
                )
                todo["shipment_id"] = iso.get("shipment_id")
            elif iso["required_action"] == "plant_isolation_receipt":
                todo["instruction"] = (
                    "该袋已由处置厂签收，请实际签收厂为这份化验报告逐袋"
                    "回执确认隔离"
                )
                todo["plant"] = iso.get("plant")
            todos.append(todo)
        return todos

    def report_view(self, report: QuarantineReport) -> dict:
        base = {
            "id": report.id,
            "lab_no": report.lab_no,
            "target": {"type": report.target_type, "id": report.target_id},
            "source_cycle_ids": list(report.source_cycle_ids),
            "note": report.note,
            "status": report.status,
            "created": report.created,
            "seq": report.seq,
            "release_lab_no": report.release_lab_no,
            "closed_at": report.closed_at,
            "close_note": report.close_note,
        }
        acks = [
            self.iso_view(ack)
            for ack in self.isolation_receipts.values()
            if ack.report_id == report.id
        ]
        acks.sort(key=lambda a: a["seq"])
        if report.status == REPORT_CLOSED and report.snapshot is not None:
            snap = report.snapshot
            entries = snap["bags"]
            todos: List[dict] = []
            summary = dict(snap.get("summary", {}))
            return {
                **base,
                "affected_bags": entries,
                "bags": entries,
                "isolation_receipts": snap.get("isolation_receipts", acks),
                "todos": todos,
                "summary": summary,
                "ready_to_close": True,
                "snapshot": snap,
            }
        entries = self._report_affected_entries(report)
        todos = self._report_todos(entries)
        by_holder = {HOLDER_STATION: 0, HOLDER_CARRIER: 0, HOLDER_PLANT: 0}
        satisfied = 0
        total_kg = 0
        for entry in entries:
            by_holder[entry["custodian"]["holder"]] += 1
            total_kg += entry["net_kg"]
            if entry["isolation"]["satisfied"]:
                satisfied += 1
        summary = {
            "affected_bag_count": len(entries),
            "affected_total_kg": total_kg,
            "by_holder": by_holder,
            "isolated_at_station": sum(
                1 for e in entries if e["isolation"]["status"] == "station_isolated"
            ),
            "plant_confirmed": sum(
                1 for e in entries if e["isolation"]["status"] == "plant_confirmed"
            ),
            "satisfied": satisfied,
            "pending": len(entries) - satisfied,
        }
        return {
            **base,
            "affected_bags": entries,
            "bags": entries,
            "isolation_receipts": acks,
            "todos": todos,
            "summary": summary,
            "ready_to_close": all(e["isolation"]["satisfied"] for e in entries),
        }

    # ------------------------------------------------------------------
    # write: seal an original bag
    # ------------------------------------------------------------------
    def seal_sludge_bag(self, body: dict) -> dict:
        cycle_id = _text(body, "cycle_id", "cycle")
        bag_no = _text(body, "bag_no", "bag_number", "bag")
        net_kg = _kg(body.get("net_kg", body.get("weight_kg", body.get("weight"))))
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "sludge.bag.seal", body)
            if replay is not None:
                return replay
            cycle = self.cycle(cycle_id)
            if cycle.status != CLOSED:
                raise conflict(
                    "cycle_not_closed",
                    f"cycle {cycle.id} is {cycle.status}; sludge bags may only be "
                    "sealed from a closed treatment cycle",
                    {"cycle_id": cycle.id, "status": cycle.status},
                )
            if bag_no in self.sludge_bags:
                existing = self.sludge_bags[bag_no]
                raise conflict(
                    "bag_no_reused",
                    f"bag number {bag_no!r} already exists; bag numbers are never reused",
                    {
                        "bag_no": bag_no,
                        "existing_status": "retired" if existing.retired else "active",
                        "created_by_event": existing.created_by_event,
                    },
                )
            order = self._sludge_order()
            bag = SludgeBag(
                bag_no=bag_no,
                net_kg=net_kg,
                kind=BAG_ORIGINAL,
                create_seq=self._bag_create_seq(),
                registered_order=order,
                cycle_id=cycle.id,
                receipt=body.get("receipt"),
            )
            self.sludge_bags[bag_no] = bag
            response = {"bag": self.bag_view(bag)}
            self.remember_receipt(body.get("receipt"), "sludge.bag.seal", body, response)
            return response

    # ------------------------------------------------------------------
    # write: re-bag (mix whole bags and repackage)
    # ------------------------------------------------------------------
    def register_rebag(self, body: dict) -> dict:
        old_nos = _string_list(body.get("old_bags", body.get("old_bag_nos")), "old_bags")
        raw_new = body.get("new_bags", body.get("new_bag_specs"))
        if not isinstance(raw_new, list) or not raw_new:
            raise invalid("new_bags must be a non-empty list of {bag_no, net_kg}")
        new_specs: List[Tuple[str, int]] = []
        seen_new: set = set()
        for item in raw_new:
            if isinstance(item, str):
                raise invalid(
                    "new_bags entries must be objects with bag_no and net_kg; "
                    "weights are required"
                )
            if not isinstance(item, dict):
                raise invalid("new_bags entries must be objects")
            no = _text(item, "bag_no", "bag_number", "bag")
            kg = _kg(item.get("net_kg", item.get("weight_kg", item.get("weight"))))
            if no in seen_new:
                raise invalid(f"duplicate new bag number {no!r} in the same re-bag request")
            seen_new.add(no)
            new_specs.append((no, kg))
        note = _text(body, "note", "reason", required=False)
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "sludge.rebag", body)
            if replay is not None:
                return replay

            if len(set(old_nos)) != len(old_nos):
                raise invalid("old_bags must not contain duplicate bag numbers")
            # Validate every old bag and every guard before touching state.
            old_bags: List[SludgeBag] = []
            quarantined: List[dict] = []
            for no in old_nos:
                bag = self.sludge_bags.get(no)
                if bag is None:
                    raise not_found("sludge bag", no)
                if bag.retired:
                    raise conflict(
                        "old_bag_retired",
                        f"bag {no} was already consumed by re-bag event "
                        f"{bag.retired_by_event} and has left circulation",
                        {"bag_no": no, "retired_by_event": bag.retired_by_event},
                    )
                cust = self.custody_state(no)
                if cust["holder"] != HOLDER_STATION:
                    raise conflict(
                        "old_bag_not_at_station",
                        f"bag {no} is held by {cust['holder']} ({cust['state']}); "
                        "only bags physically at the station may be re-bagged",
                        {"bag_no": no, "custody": self.custody_view(no, cust)},
                    )
                reports = self.open_reports_covering(no)
                if reports:
                    quarantined.append(
                        {
                            "bag_no": no,
                            "reports": [
                                {"report_id": r.id, "lab_no": r.lab_no} for r in reports
                            ],
                        }
                    )
                old_bags.append(bag)
            if quarantined:
                raise conflict(
                    "bag_quarantined",
                    "one or more old bags are under an open follow-up quarantine; "
                    "re-bagging is forbidden until the reports are closed",
                    {"blocked_bags": quarantined},
                )
            for no, weight in new_specs:
                if no in self.sludge_bags:
                    existing = self.sludge_bags[no]
                    raise conflict(
                        "new_bag_number_reused",
                        f"new bag number {no!r} already exists; bag numbers are never reused",
                        {"bag_no": no, "existing_status": "retired" if existing.retired else "active"},
                    )
            old_total = sum(b.net_kg for b in old_bags)
            new_total = sum(weight for _no, weight in new_specs)
            if old_total != new_total:
                raise conflict(
                    "rebag_weight_mismatch",
                    "the total net weight of new bags must equal the total of old bags",
                    {
                        "old_total_kg": old_total,
                        "new_total_kg": new_total,
                        "difference_kg": new_total - old_total,
                    },
                )

            order = self._sludge_order()
            event_id = self.next_id("rebag")
            now = utcnow()
            event = RebagEvent(
                id=event_id,
                old_bags=list(old_nos),
                new_bags=[no for no, _kg in new_specs],
                old_total_kg=old_total,
                new_total_kg=new_total,
                seq=order,
                created=now,
                note=note,
                receipt=body.get("receipt"),
            )
            self.rebag_events[event_id] = event
            for bag in old_bags:
                bag.retired = True
                bag.retired_by_event = event_id
            new_bags: List[SludgeBag] = []
            for no, kg in new_specs:
                bag = SludgeBag(
                    bag_no=no,
                    net_kg=kg,
                    kind=BAG_REPACKED,
                    create_seq=self._bag_create_seq(),
                    registered_order=order,
                    sealed_at=now,
                    cycle_id=None,
                    receipt=body.get("receipt"),
                    created_by_event=event_id,
                )
                self.sludge_bags[no] = bag
                new_bags.append(bag)
            response = {
                "rebag": self.rebag_view(event),
                "old_bags": [self.bag_view(b) for b in old_bags],
                "new_bags": [self.bag_view(b) for b in new_bags],
            }
            self.remember_receipt(body.get("receipt"), "sludge.rebag", body, response)
            return response

    # ------------------------------------------------------------------
    # write: outbound waybill + loading
    # ------------------------------------------------------------------
    def create_shipment(self, body: dict) -> dict:
        carrier = _text(body, "carrier", "carrier_name")
        plant = _text(body, "plant", "destination_plant", "disposal_plant", "plant_name")
        bag_nos = _string_list(body.get("bags", body.get("bag_nos")), "bags")
        note = _text(body, "note", required=False)
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "sludge.shipment.create", body)
            if replay is not None:
                return replay
            if len(set(bag_nos)) != len(bag_nos):
                raise invalid("bags must not contain duplicate bag numbers")
            plan: List[SludgeBag] = []
            blocked: List[dict] = []
            for no in bag_nos:
                bag = self.sludge_bags.get(no)
                if bag is None:
                    raise not_found("sludge bag", no)
                if bag.retired:
                    raise conflict(
                        "bag_retired",
                        f"bag {no} has been consumed by re-bag and cannot be shipped",
                        {"bag_no": no, "retired_by_event": bag.retired_by_event},
                    )
                cust = self.custody_state(no)
                if cust["holder"] != HOLDER_STATION:
                    raise conflict(
                        "bag_not_at_station",
                        f"bag {no} is currently {cust['state']} with {cust['holder']}; "
                        "a bag may only be loaded from the station once",
                        {"bag_no": no, "custody": self.custody_view(no, cust)},
                    )
                reports = self.open_reports_covering(no)
                if reports:
                    blocked.append(
                        {
                            "bag_no": no,
                            "reports": [
                                {"report_id": r.id, "lab_no": r.lab_no} for r in reports
                            ],
                        }
                    )
                plan.append(bag)
            if blocked:
                raise conflict(
                    "bag_quarantined",
                    "one or more loaded bags are under an open follow-up quarantine "
                    "and are isolated in place; shipping is forbidden",
                    {"blocked_bags": blocked},
                )

            shipment_id = self.next_id("ship")
            order = self._sludge_order()
            now = utcnow()
            shipment = Shipment(
                id=shipment_id,
                carrier=carrier,
                plant=plant,
                bag_nos=list(bag_nos),
                seq=order,
                created=now,
                note=note,
                receipt=body.get("receipt"),
            )
            self.shipments[shipment_id] = shipment
            for no in bag_nos:
                event = CustodyEvent(
                    seq=self._custody_event_seq(),
                    bag_no=no,
                    kind=EVENT_LOAD,
                    at=now,
                    shipment_id=shipment_id,
                    carrier=carrier,
                    plant=plant,
                    batch_id=None,
                )
                self.custody_events[event.seq] = event
                self.bag_events.setdefault(no, []).append(event.seq)
            response = {"shipment": self.shipment_view(shipment)}
            self.remember_receipt(
                body.get("receipt"), "sludge.shipment.create", body, response
            )
            return response

    # ------------------------------------------------------------------
    # write: batch sign / reject handover
    # ------------------------------------------------------------------
    def _parse_handover_items(self, body: dict) -> List[dict]:
        raw_items = body.get("items", body.get("handovers"))
        if not isinstance(raw_items, list) or not raw_items:
            raise invalid("items must be a non-empty list of {bag, action}")
        items: List[dict] = []
        seen = set()
        for raw in raw_items:
            if not isinstance(raw, dict):
                raise invalid("every handover item must be an object")
            bag_no = _text(raw, "bag", "bag_no", "bag_number")
            action_raw = raw.get("action", raw.get("result", raw.get("outcome")))
            if not isinstance(action_raw, str):
                raise invalid(f"handover item for {bag_no!r} needs action 'signed' or 'rejected'")
            action = _ACTION_ALIASES.get(action_raw.strip().lower())
            if action is None:
                raise invalid(
                    f"action for bag {bag_no!r} must be 'signed' or 'rejected' "
                    "(签收/拒收)"
                )
            if bag_no in seen:
                raise invalid(f"duplicate bag {bag_no!r} in one handover request")
            seen.add(bag_no)
            reason = _text(raw, "reason", "note", required=False)
            plant = _text(raw, "plant", "plant_name", "actual_plant", required=False)
            items.append(
                {
                    "bag_no": bag_no,
                    "action": action,
                    "reason": reason,
                    "plant": plant,
                }
            )
        return items

    def register_handover(self, shipment_id: Optional[str], body: dict) -> dict:
        if shipment_id is None:
            shipment_id = _text(body, "shipment_id", "shipment")
        items = self._parse_handover_items(body)
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "sludge.handover", body)
            if replay is not None:
                return replay
            shipment = self.sludge_shipment(shipment_id)

            plan: List[dict] = []
            blocked_signs: List[dict] = []
            for item in items:
                no = item["bag_no"]
                if no not in self.sludge_bags:
                    raise not_found("sludge bag", no)
                if no not in shipment.bag_nos:
                    raise conflict(
                        "handover_bag_not_on_shipment",
                        f"bag {no} is not listed on shipment {shipment.id}",
                        {"shipment_id": shipment.id, "bag_no": no},
                    )
                cust = self.custody_state(no)
                leg = cust["active_leg"]
                if leg is None or leg["shipment_id"] != shipment.id:
                    raise conflict(
                        "handover_bag_not_in_transit",
                        f"bag {no} has no active carrier leg on shipment {shipment.id}",
                        {"bag_no": no, "custody": self.custody_view(no, cust)},
                    )
                if leg["outcome"] == ACTION_SIGNED:
                    raise conflict(
                        "handover_already_signed",
                        f"bag {no} was already signed for by {cust['plant']}; "
                        "the earlier sign fact is retained and cannot be overwritten",
                        {"bag_no": no, "signed_by": cust["plant"]},
                    )
                if leg["outcome"] == ACTION_REJECTED:
                    raise conflict(
                        "handover_already_rejected",
                        f"bag {no} was already rejected; it stays with the carrier "
                        "until the station confirms return",
                        {"bag_no": no},
                    )
                if item["action"] == ACTION_SIGNED:
                    reports = self.open_reports_covering(no)
                    if reports:
                        blocked_signs.append(
                            {
                                "bag_no": no,
                                "reports": [
                                    {"report_id": r.id, "lab_no": r.lab_no} for r in reports
                                ],
                            }
                        )
                plan.append(item)
            if blocked_signs:
                raise conflict(
                    "quarantined_sign_forbidden",
                    "carrier-held bags covered by an open quarantine report must not "
                    "be signed normally; reject them and run the return flow instead. "
                    "The whole handover batch was not applied.",
                    {"blocked_signs": blocked_signs},
                )

            batch_id = self.next_id("handover")
            now = utcnow()
            batch = SludgeBatch(
                id=batch_id,
                kind="handover",
                shipment_id=shipment.id,
                at=now,
                items=[
                    {
                        "bag_no": item["bag_no"],
                        "action": item["action"],
                        "reason": item["reason"],
                        "plant": item["plant"] or shipment.plant,
                    }
                    for item in plan
                ],
                note=_text(body, "note", required=False),
                receipt=body.get("receipt"),
            )
            self.sludge_batches[batch_id] = batch
            for item in plan:
                kind = EVENT_SIGN if item["action"] == ACTION_SIGNED else EVENT_REJECT
                plant = item["plant"] or shipment.plant
                event = CustodyEvent(
                    seq=self._custody_event_seq(),
                    bag_no=item["bag_no"],
                    kind=kind,
                    at=now,
                    shipment_id=shipment.id,
                    carrier=shipment.carrier,
                    plant=plant,
                    reason=item["reason"],
                    batch_id=batch_id,
                )
                self.custody_events[event.seq] = event
                self.bag_events.setdefault(item["bag_no"], []).append(event.seq)
            response = {
                "handover_batch": self.batch_view(batch),
                "shipment": self.shipment_view(shipment),
            }
            self.remember_receipt(body.get("receipt"), "sludge.handover", body, response)
            return response

    # ------------------------------------------------------------------
    # write: station confirms physical return of rejected bags
    # ------------------------------------------------------------------
    def confirm_return(self, shipment_id: Optional[str], body: dict) -> dict:
        if shipment_id is None:
            shipment_id = _text(body, "shipment_id", "shipment")
        raw_bags = body.get("bags", body.get("bag_nos"))
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "sludge.return", body)
            if replay is not None:
                return replay
            shipment = self.sludge_shipment(shipment_id)
            if raw_bags is None or raw_bags == []:
                target_nos = [
                    no
                    for no in shipment.bag_nos
                    if self.custody_state(no)["state"] == STATE_CARRIER_REJECTED
                    and self.custody_state(no)["active_leg"] is not None
                    and self.custody_state(no)["active_leg"]["shipment_id"] == shipment.id
                ]
            else:
                target_nos = _string_list(raw_bags, "bags")
                if len(set(target_nos)) != len(target_nos):
                    raise invalid("bags must not contain duplicate bag numbers")
            if not target_nos:
                raise conflict(
                    "no_rejected_bags",
                    f"shipment {shipment.id} has no rejected bags awaiting return",
                    {"shipment_id": shipment.id},
                )
            plan: List[str] = []
            for no in target_nos:
                if no not in self.sludge_bags:
                    raise not_found("sludge bag", no)
                if no not in shipment.bag_nos:
                    raise conflict(
                        "return_bag_not_on_shipment",
                        f"bag {no} is not on shipment {shipment.id}",
                        {"shipment_id": shipment.id, "bag_no": no},
                    )
                cust = self.custody_state(no)
                leg = cust["active_leg"]
                if (
                    cust["state"] != STATE_CARRIER_REJECTED
                    or leg is None
                    or leg["shipment_id"] != shipment.id
                    or leg["outcome"] != ACTION_REJECTED
                ):
                    raise conflict(
                        "return_invalid_state",
                        f"bag {no} is not in rejected-carrier state on shipment "
                        f"{shipment.id}; only rejected bags may be returned",
                        {"bag_no": no, "custody": self.custody_view(no, cust)},
                    )
                plan.append(no)

            batch_id = self.next_id("return")
            now = utcnow()
            note = _text(body, "note", "reason", required=False)
            batch = SludgeBatch(
                id=batch_id,
                kind="return",
                shipment_id=shipment.id,
                at=now,
                items=[
                    {"bag_no": no, "action": EVENT_RETURN} for no in plan
                ],
                note=note,
                receipt=body.get("receipt"),
            )
            self.sludge_batches[batch_id] = batch
            for no in plan:
                cust = self.custody_state(no)
                event = CustodyEvent(
                    seq=self._custody_event_seq(),
                    bag_no=no,
                    kind=EVENT_RETURN,
                    at=now,
                    shipment_id=shipment.id,
                    carrier=shipment.carrier,
                    plant=cust["plant"],
                    reason=note or "station confirmed physical return",
                    batch_id=batch_id,
                )
                self.custody_events[event.seq] = event
                self.bag_events.setdefault(no, []).append(event.seq)
            response = {
                "return_batch": self.batch_view(batch),
                "shipment": self.shipment_view(shipment),
            }
            self.remember_receipt(body.get("receipt"), "sludge.return", body, response)
            return response

    # ------------------------------------------------------------------
    # write: register abnormal lab report (start follow-up quarantine)
    # ------------------------------------------------------------------
    def register_report(self, body: dict) -> dict:
        lab_no = _text(body, "lab_no", "lab_report_no", "report_no", "lab_number")

        def _pick_target(keys: Tuple[str, ...]) -> Optional[str]:
            for key in keys:
                value = body.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            return None

        cycle_id = _pick_target(("cycle_id", "source_cycle_id"))
        bag_no = _pick_target(("bag_no", "bag_number", "source_bag_no"))
        if (cycle_id is None) == (bag_no is None):
            raise invalid("specify exactly one of cycle_id (a source cycle) or bag_no (any bag)")
        note = _text(body, "note", "reason", required=False)
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "sludge.report.create", body)
            if replay is not None:
                return replay
            if lab_no in self.report_by_lab_no:
                raise conflict(
                    "lab_no_conflict",
                    f"lab report number {lab_no!r} is already registered",
                    {"lab_no": lab_no, "report_id": self.report_by_lab_no[lab_no]},
                )
            if cycle_id is not None:
                cycle = self.cycle(cycle_id)
                target_type = "cycle"
                target_id = cycle.id
                source_cycle_ids = [cycle.id]
            else:
                bag = self.sludge_bags.get(bag_no)
                if bag is None:
                    raise not_found("sludge bag", bag_no)
                target_type = "bag"
                target_id = bag.bag_no
                source_cycle_ids = self._root_cycles(bag.bag_no)
            report_id = self.next_id("report")
            order = self._sludge_order()
            report = QuarantineReport(
                id=report_id,
                lab_no=lab_no,
                target_type=target_type,
                target_id=target_id,
                source_cycle_ids=source_cycle_ids,
                seq=order,
                created=utcnow(),
                note=note,
                receipt=body.get("receipt"),
            )
            self.reports[report_id] = report
            self.report_by_lab_no[lab_no] = report_id
            response = {"report": self.report_view(report)}
            self.remember_receipt(
                body.get("receipt"), "sludge.report.create", body, response
            )
            return response

    # ------------------------------------------------------------------
    # write: plant isolation receipts per bag for one report
    # ------------------------------------------------------------------
    def register_isolation_receipts_body(self, body: dict) -> dict:
        """Top-level alias that takes ``report_id`` in the request body."""
        report_id = _text(body, "report_id", "report")
        return self.register_isolation_receipts(report_id, body)

    def register_isolation_receipts(self, report_id: str, body: dict) -> dict:
        raw_items = body.get("items", body.get("receipts"))
        if not isinstance(raw_items, list) or not raw_items:
            raise invalid("items must be a non-empty list of {bag, ack_no?, plant?}")
        parsed: List[dict] = []
        seen = set()
        for raw in raw_items:
            if not isinstance(raw, dict):
                raise invalid("every isolation item must be an object")
            no = _text(raw, "bag", "bag_no", "bag_number")
            if no in seen:
                raise invalid(f"duplicate bag {no!r} in one isolation-receipt request")
            seen.add(no)
            parsed.append(
                {
                    "bag_no": no,
                    "ack_no": _text(raw, "ack_no", "receipt_no", "isolation_no", required=False),
                    "note": _text(raw, "note", required=False),
                    "plant": _text(raw, "plant", "plant_name", required=False),
                }
            )
        with self.lock:
            replay = self.lookup_receipt(
                body.get("receipt"), "sludge.isolation", body
            )
            if replay is not None:
                return replay
            report = self.sludge_report(report_id)
            if report.status != REPORT_OPEN:
                raise conflict(
                    "report_closed",
                    f"report {report.id} is already closed; its closure snapshot is retained",
                    {"report_id": report.id, "release_lab_no": report.release_lab_no},
                )
            entries = {e["bag_no"]: e for e in self._report_affected_entries(report)}
            plan: List[IsolationReceipt] = []
            for item in parsed:
                no = item["bag_no"]
                if no not in self.sludge_bags:
                    raise not_found("sludge bag", no)
                entry = entries.get(no)
                if entry is None:
                    raise conflict(
                        "isolation_bag_not_affected",
                        f"bag {no} is not in the current scope of report {report.id} "
                        f"({report.lab_no})",
                        {"report_id": report.id, "bag_no": no},
                    )
                cust = self.custody_state(no)
                if cust["holder"] != HOLDER_PLANT:
                    raise conflict(
                        "isolation_requires_signed_bag",
                        f"bag {no} is held by {cust['holder']} ({cust['state']}); "
                        "a plant isolation receipt only applies to bags already signed "
                        "for by a disposal plant",
                        {"bag_no": no, "custody": self.custody_view(no, cust)},
                    )
                signer_plant = cust["plant"]
                if item["plant"] is not None and item["plant"] != signer_plant:
                    raise conflict(
                        "isolation_plant_mismatch",
                        f"isolation receipt plant {item['plant']!r} does not match the "
                        f"actual signing plant {signer_plant!r} of bag {no}",
                        {"bag_no": no, "signing_plant": signer_plant},
                    )
                key = (report.id, no)
                if key in self.isolation_receipts:
                    raise conflict(
                        "isolation_receipt_exists",
                        f"plant isolation receipt for report {report.id} bag {no} already exists",
                        {
                            "report_id": report.id,
                            "bag_no": no,
                            "existing": self.iso_view(self.isolation_receipts[key]),
                        },
                    )
                plan.append(
                    IsolationReceipt(
                        report_id=report.id,
                        bag_no=no,
                        plant=signer_plant,
                        seq=self._custody_event_seq(),
                        ack_no=item["ack_no"],
                        note=item["note"],
                        receipt=body.get("receipt"),
                    )
                )
            now = utcnow()
            created: List[IsolationReceipt] = []
            for ack in plan:
                ack.id = self.next_id("iso")
                ack.at = now
                self.isolation_receipts[(ack.report_id, ack.bag_no)] = ack
                created.append(ack)
            response = {
                "isolation_receipts": [self.iso_view(a) for a in created],
                "report": self.report_view(report),
            }
            self.remember_receipt(
                body.get("receipt"), "sludge.isolation", body, response
            )
            return response

    # ------------------------------------------------------------------
    # write: close (complete) a follow-up quarantine report
    # ------------------------------------------------------------------
    def complete_report(self, report_id: str, body: dict) -> dict:
        release_lab_no = _text(
            body, "release_lab_no", "release_no", "release_lab_number", "clearance_lab_no"
        )
        close_note = _text(body, "note", "close_note", required=False)
        with self.lock:
            replay = self.lookup_receipt(
                body.get("receipt"), "sludge.report.complete", body
            )
            if replay is not None:
                return replay
            report = self.sludge_report(report_id)
            if report.status == REPORT_CLOSED:
                raise conflict(
                    "report_already_closed",
                    f"report {report.id} was closed with release lab "
                    f"{report.release_lab_no!r}; re-submit the original receipt to replay it",
                    {"report_id": report.id},
                )
            entries = self._report_affected_entries(report)
            pending = [e for e in entries if not e["isolation"]["satisfied"]]
            if pending:
                raise conflict(
                    "report_not_ready",
                    "not every involved bag is isolated in station or confirmed "
                    "isolated by its signing disposal plant",
                    {
                        "report_id": report.id,
                        "total": len(entries),
                        "satisfied": len(entries) - len(pending),
                        "pending": [
                            {
                                "bag_no": e["bag_no"],
                                "isolation": e["isolation"],
                                "custodian": e["custodian"],
                            }
                            for e in pending
                        ],
                    },
                )
            now = utcnow()
            acks = [
                self.iso_view(ack)
                for ack in self.isolation_receipts.values()
                if ack.report_id == report.id
            ]
            acks.sort(key=lambda a: a["seq"])
            by_holder = {HOLDER_STATION: 0, HOLDER_CARRIER: 0, HOLDER_PLANT: 0}
            total_kg = 0
            for entry in entries:
                by_holder[entry["custodian"]["holder"]] += 1
                total_kg += entry["net_kg"]
            report.status = REPORT_CLOSED
            report.release_lab_no = release_lab_no
            report.closed_at = now
            report.close_note = close_note
            report.snapshot = {
                "closed_at": now,
                "release_lab_no": release_lab_no,
                "lab_no": report.lab_no,
                "target": {"type": report.target_type, "id": report.target_id},
                "bags": entries,
                "isolation_receipts": acks,
                "summary": {
                    "affected_bag_count": len(entries),
                    "affected_total_kg": total_kg,
                    "by_holder_at_close": by_holder,
                    "isolated_at_station": sum(
                        1 for e in entries if e["isolation"]["status"] == "station_isolated"
                    ),
                    "plant_confirmed": sum(
                        1 for e in entries if e["isolation"]["status"] == "plant_confirmed"
                    ),
                },
            }
            response = {"report": self.report_view(report)}
            self.remember_receipt(
                body.get("receipt"), "sludge.report.complete", body, response
            )
            return response

    # ------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------
    def list_sludge_bags(self, query: Optional[dict] = None) -> dict:
        query = query or {}
        with self.lock:
            bags = list(self.sludge_bags.values())
            cycle_id = query.get("cycle_id")
            if cycle_id:
                bags = [b for b in bags if b.cycle_id == cycle_id]
            bag_status = query.get("status")
            if bag_status == "active":
                bags = [b for b in bags if not b.retired]
            elif bag_status == "retired":
                bags = [b for b in bags if b.retired]
            elif bag_status is not None:
                raise invalid("status must be 'active' or 'retired'")
            if query.get("affected") in ("true", "1", "yes"):
                bags = [b for b in bags if self.open_reports_covering(b.bag_no)]
            bags.sort(key=lambda b: b.create_seq)
            return {"bags": [self.bag_view(b) for b in bags]}

    def get_sludge_bag(self, bag_no: str) -> dict:
        with self.lock:
            return {"bag": self.bag_view(self.sludge_bag(bag_no))}

    def list_rebags(self, query: Optional[dict] = None) -> dict:
        with self.lock:
            events = sorted(self.rebag_events.values(), key=lambda e: e.seq)
            return {"rebags": [self.rebag_view(e) for e in events]}

    def get_rebag(self, event_id: str) -> dict:
        with self.lock:
            event = self.rebag_events.get(event_id)
            if event is None:
                raise not_found("re-bag event", event_id)
            return {"rebag": self.rebag_view(event)}

    def list_shipments(self, query: Optional[dict] = None) -> dict:
        query = query or {}
        with self.lock:
            shipments = list(self.shipments.values())
            if query.get("carrier"):
                shipments = [s for s in shipments if s.carrier == query["carrier"]]
            if query.get("plant"):
                shipments = [s for s in shipments if s.plant == query["plant"]]
            shipments.sort(key=lambda s: s.seq)
            return {"shipments": [self.shipment_view(s) for s in shipments]}

    def get_shipment(self, shipment_id: str) -> dict:
        with self.lock:
            return {"shipment": self.shipment_view(self.sludge_shipment(shipment_id))}

    def list_reports(self, query: Optional[dict] = None) -> dict:
        query = query or {}
        with self.lock:
            reports = list(self.reports.values())
            status = query.get("status")
            if status is not None:
                if status not in (REPORT_OPEN, REPORT_CLOSED):
                    raise invalid("status must be 'open' or 'closed'")
                reports = [r for r in reports if r.status == status]
            if query.get("lab_no"):
                reports = [r for r in reports if r.lab_no == query["lab_no"]]
            reports.sort(key=lambda r: r.seq)
            return {"reports": [self.report_view(r) for r in reports]}

    def get_report(self, report_id: str) -> dict:
        with self.lock:
            return {"report": self.report_view(self.sludge_report(report_id))}

    def trace_source(self, query: Optional[dict] = None) -> dict:
        """Pure trace query: current downstream bags of a cycle or bag."""
        query = query or {}
        cycle_id = query.get("cycle_id")
        bag_no = query.get("bag_no")
        if (cycle_id is None) == (bag_no is None):
            raise invalid("provide exactly one of cycle_id or bag_no")
        with self.lock:
            if cycle_id is not None:
                cycle = self.cycle(cycle_id)
                seeds = [
                    b.bag_no
                    for b in sorted(self.sludge_bags.values(), key=lambda b: b.create_seq)
                    if b.kind == BAG_ORIGINAL and b.cycle_id == cycle.id
                ]
                target_type, target_id = "cycle", cycle.id
            else:
                bag = self.sludge_bag(bag_no)
                seeds = [bag.bag_no]
                target_type, target_id = "bag", bag.bag_no
            trace = self._trace(seeds)
            bags = []
            for no in trace["current"]:
                relationship = self._relationship_view(
                    target_type, target_id, no, trace["chains"].get(no, [])
                )
                entry = self._affected_entry(
                    None, no, relationship, include_isolation=False
                )
                # trace is a read-only graph view; keep custody + relationship.
                bags.append(
                    {
                        "bag_no": entry["bag_no"],
                        "net_kg": entry["net_kg"],
                        "kind": entry["kind"],
                        "cycle_id": entry["cycle_id"],
                        "relationship": relationship,
                        "custodian": entry["custodian"],
                    }
                )
            return {
                "source": {"type": target_type, "id": target_id},
                "seed_bags": seeds,
                "reachable_bag_nos": sorted(trace["reachable"]),
                "current_bags": bags,
            }

    def sludge_overview(self) -> dict:
        with self.lock:
            open_reports = [r for r in self.reports.values() if r.status == REPORT_OPEN]
            return {
                "bags": {
                    "total": len(self.sludge_bags),
                    "active": sum(1 for b in self.sludge_bags.values() if not b.retired),
                    "retired": sum(1 for b in self.sludge_bags.values() if b.retired),
                    "original": sum(1 for b in self.sludge_bags.values() if b.kind == BAG_ORIGINAL),
                    "repacked": sum(1 for b in self.sludge_bags.values() if b.kind == BAG_REPACKED),
                },
                "rebags": len(self.rebag_events),
                "shipments": len(self.shipments),
                "reports": {
                    "open": len(open_reports),
                    "closed": sum(1 for r in self.reports.values() if r.status == REPORT_CLOSED),
                },
                "open_reports": [
                    {
                        "id": r.id,
                        "lab_no": r.lab_no,
                        "target": {"type": r.target_type, "id": r.target_id},
                        "summary": self.report_view(r)["summary"],
                        "todos": self.report_view(r)["todos"],
                    }
                    for r in sorted(open_reports, key=lambda r: r.seq)
                ],
            }

    def open_reports_covering(self, bag_no: str) -> List[QuarantineReport]:
        """All open reports whose live scope currently includes ``bag_no``."""
        result = []
        for report in self.reports.values():
            if report.status != REPORT_OPEN:
                continue
            if any(e["bag_no"] == bag_no for e in self._report_affected_entries(report)):
                result.append(report)
        return result

    # ------------------------------------------------------------------
    # alternative service-entry names (same operations; for integrations
    # and tests that prefer the shorter/Chinese-domain vocabulary)
    # ------------------------------------------------------------------
    seal_bag = seal_sludge_bag
    register_rebag_event = register_rebag
    register_shipment = create_shipment
    load_shipment = create_shipment
    record_handover = register_handover
    submit_handover = register_handover
    register_return = confirm_return
    confirm_returns = confirm_return
    create_quarantine_report = register_report
    register_quarantine_report = register_report
    create_trace_report = register_report
    record_isolation_receipts = register_isolation_receipts
    close_quarantine_report = complete_report
    finish_report = complete_report
    get_quarantine_report = get_report
    list_quarantine_reports = list_reports
    trace_sludge = trace_source
    sludge_trace = trace_source
