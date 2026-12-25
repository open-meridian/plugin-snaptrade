"""SnapTrade's connectivity work (trading.py, the SDK's Trader over its own
venue) beyond what the suite asks: that a placement is never sent twice,
that a held placement is sent once the pause lifts, that a fill waits for its
settlement date rather than guess one, SnapTrade's replaces and venue-
originated fills, its environment, live, and its placement types, DMA
alone. How a fill's price and ID are
derived is the SDK's, tested there. SIMULATED ONLY: the synthetic brokerage
stands in for SnapTrade, the suites' recorder for the sidecar."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from meridian import edge
from meridian.operations import as_decimal
from meridian.plugin.v1 import operations_pb2 as ops
from meridian.roles.connectivity import Change, Sent, symbol_of
from meridian.suites import Recorder

from snaptrade import synthetic, synthetic_orders
from snaptrade.normalise import SOURCE
from snaptrade.trading import ENVIRONMENT, convert_charge_notes
from snaptrade.venue import OrderAsked, VenueError
from trading_cases import (
    ACCEPTED,
    ALPACA_CODE,
    IBKR_CODE,
    Rig,
    accept,
    asking,
    decimal,
    instrument,
    originated,
    placement,
    scope,
    usd,
)

from conftest import hear_row


def test_the_ticker_is_snaptrades_own_symbol_first() -> None:
    record = instrument("AAPL")
    record.identifiers.insert(0, ops.Identifier(scheme="symbol", value="AAPL.O", source="x"))
    assert symbol_of(record, SOURCE, 0) == "AAPL"
    assert symbol_of(ops.InstrumentRecord(), SOURCE, 0) == ""


def test_a_placement_noted_sent_is_asked_about_and_never_sent_again(tmp_path: Path) -> None:
    recorder = Recorder("snaptrade")

    held = placement()
    # Noted before a send the process did not live to report.
    Sent(tmp_path / "sent.json").note(held.placement_id)

    async def produce() -> None:
        # The plugin started again reads what it noted.
        rig = Rig(recorder, sent=Sent(tmp_path / "sent.json"))
        rig.holds(held)
        await rig.hear(held)
        assert rig.trading.orders(synthetic.IBKR_INDIVIDUAL, "") == []
        placed = [o for o in rig.trading.orders(synthetic.ALPACA_MARGIN, "")]
        assert placed == [], "nothing placed"

    asyncio.run(produce())
    assert recorder.on("ReportPlacement") == []


def test_a_placement_held_by_a_pause_is_sent_when_it_lifts() -> None:
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = Rig(recorder)
        await rig.instruct(ops.TRADING_INSTRUCTION_VALUE_PAUSE)
        held = placement()
        rig.holds(held)
        await rig.hear(held)
        assert recorder.on("ReportPlacement") == []
        await rig.instruct(ops.TRADING_INSTRUCTION_VALUE_ACTIVE)

    asyncio.run(produce())
    (acknowledged,) = recorder.on("ReportPlacement")
    assert acknowledged.event == ops.PLACEMENT_EVENT_ACKNOWLEDGED


def test_a_status_not_mapped_is_resolved_by_the_next_answer() -> None:
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = Rig(recorder, synthetic_orders.ODD)
        held = placement(quantity="200")
        rig.holds(held)
        await rig.hear(held)
        await rig.trader.poll()

    asyncio.run(produce())
    events = [sent.event for sent in recorder.on("ReportPlacement")]
    # Said resolved once the venue's answer shows what became of it (the
    # SDK's Trader, 0.37.0), then acknowledged.
    assert events == [
        ops.PLACEMENT_EVENT_OUTCOME_UNKNOWN,
        ops.PLACEMENT_EVENT_OUTCOME_RESOLVED,
        ops.PLACEMENT_EVENT_ACKNOWLEDGED,
    ]


def test_a_fill_waits_for_its_settlement_date_and_is_never_guessed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The date read answers none, and SnapTrade states none: no fill sent."""
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = Rig(recorder)
        # A brokerage whose activity feed states nothing for the fill yet.
        monkeypatch.setattr(rig.trading, "_filled", lambda *_: None)
        recorder.answer(
            "ComputeDate",
            lambda _: ops.ComputeDateResult(outcome=ops.DATE_OUTCOME_RULE_NOT_HELD),
        )
        held = placement(quantity="1")
        rig.holds(held)
        await rig.hear(held)
        await rig.trader.poll()

    asyncio.run(produce())
    assert recorder.on("ComputeDate")
    assert recorder.on("ReportExecution") == []


def test_where_the_date_read_answers_none_the_date_snaptrade_states_is_sent() -> None:
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = Rig(recorder)
        recorder.answer(
            "ComputeDate",
            lambda _: ops.ComputeDateResult(outcome=ops.DATE_OUTCOME_RULE_NOT_HELD),
        )
        held = placement(quantity="1")
        rig.holds(held)
        await rig.hear(held)
        await rig.trader.poll()

    asyncio.run(produce())
    (fill,) = recorder.on("ReportExecution")
    # 2026-09-28, a Monday: the synthetic brokerage states the next weekday.
    assert (fill.settlement_date, fill.computed_settlement_date) == ("2026-09-29", "")
    assert not fill.HasField("settlement_date_basis")


def _working(rig: Rig, quantity: str = "200") -> ops.Placement:
    """The placement as the book holds it once SnapTrade acknowledged it."""
    worked = next(iter(rig.trader.working.values()))
    return placement(
        quantity=quantity,
        state=ops.PLACEMENT_STATE_WORKING,
        venue_order_id=worked.venue_order_id,
    )


def test_a_cancel_the_ems_asks_for_is_sent_at_snaptrade_then_reported() -> None:
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = Rig(recorder)
        held = placement(quantity="200")
        rig.holds(held)
        await rig.hear(held)
        asked = asking(_working(rig), ops.PLACEMENT_CHANGE_KIND_CANCEL)
        rig.holds(asked)
        await rig.hear(asked)
        # Heard again, the same request is not sent twice.
        await rig.hear(asked)
        await rig.trader.poll()

    asyncio.run(produce())
    events = [sent.event for sent in recorder.on("ReportPlacement")]
    assert events == [ops.PLACEMENT_EVENT_ACKNOWLEDGED, ops.PLACEMENT_EVENT_CANCELLED]
    assert recorder.on("RequestPlacementChange") == [], "a cancel the ems asked for is no fact"


def test_a_condition_without_a_request_is_never_read_as_a_cancel() -> None:
    """The kind is the request's, never a condition's words."""
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = Rig(recorder)
        held = placement(quantity="200")
        rig.holds(held)
        await rig.hear(held)
        worded = _working(rig)
        worded.status.conditions.append(
            ops.StandingPlacementCondition(
                condition=ops.PLACEMENT_CONDITION_CHANGE_REQUESTED, reason="cancel requested"
            )
        )
        rig.holds(worded)
        await rig.hear(worded)
        await rig.trader.poll()
        statuses = [o["status"] for o in rig.trading.orders(synthetic.ALPACA_MARGIN, "")]
        assert "CANCELED" not in statuses

    asyncio.run(produce())
    events = [sent.event for sent in recorder.on("ReportPlacement")]
    assert events == [ops.PLACEMENT_EVENT_ACKNOWLEDGED]


def test_a_replace_is_sent_and_reported_with_snaptrades_new_order() -> None:
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = Rig(recorder)
        held = placement(quantity="200")
        rig.holds(held)
        await rig.hear(held)
        first = _working(rig)
        asked = asking(first, ops.PLACEMENT_CHANGE_KIND_REPLACE, limit_price=usd("229.50"))
        rig.holds(asked)
        await rig.hear(asked)
        await rig.trader.poll()
        # Then a cancel, which SnapTrade takes on the order now.
        now = _working(rig)
        assert now.venue_order_id != first.venue_order_id
        cancel = asking(now, ops.PLACEMENT_CHANGE_KIND_CANCEL, "CRQ-01JAE00000000000000000002")
        rig.holds(cancel)
        await rig.hear(cancel)
        await rig.trader.poll()
        held_now = {
            o["brokerage_order_id"]: o for o in rig.trading.orders(synthetic.ALPACA_MARGIN, "")
        }
        assert held_now[first.venue_order_id]["status"] == "REPLACED"
        assert held_now[now.venue_order_id]["status"] == "CANCELED"
        assert held_now[now.venue_order_id]["limit_price"] == "229.50"

    asyncio.run(produce())
    reported = recorder.on("ReportPlacement")
    events = [sent.event for sent in reported]
    assert events == [
        ops.PLACEMENT_EVENT_ACKNOWLEDGED,
        ops.PLACEMENT_EVENT_REPLACED,
        ops.PLACEMENT_EVENT_CANCELLED,
    ]
    replaced = reported[1]
    assert replaced.venue_order_id == "SYN-ORD-0002"
    assert as_decimal(replaced.limit_price.amount) == Decimal("229.50")
    assert as_decimal(replaced.quantity) == Decimal(200)
    assert replaced.raw_record.key.endswith("/replace")


def test_a_replace_the_catalogue_lacks_is_the_change_rejected_unsupported() -> None:
    """Good till date at the synthetic Alpaca: refused with nothing sent; the
    book reads a rejection while it works as the change refused (row 14)."""
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = Rig(recorder)
        held = placement(quantity="200")
        rig.holds(held)
        await rig.hear(held)
        asked = asking(
            _working(rig),
            ops.PLACEMENT_CHANGE_KIND_REPLACE,
            time_in_force=ops.TIME_IN_FORCE_GOOD_TILL_DATE,
        )
        rig.holds(asked)
        await rig.hear(asked)
        statuses = [o["status"] for o in rig.trading.orders(synthetic.ALPACA_MARGIN, "")]
        assert "REPLACED" not in statuses, "nothing sent"

    asyncio.run(produce())
    reported = recorder.on("ReportPlacement")
    assert [sent.event for sent in reported] == [
        ops.PLACEMENT_EVENT_ACKNOWLEDGED,
        ops.PLACEMENT_EVENT_REJECTED,
    ]
    assert reported[1].rejection_reason == ops.REJECTION_REASON_UNSUPPORTED


def test_a_cancel_snaptrade_refuses_is_the_change_rejected_as_it_said() -> None:
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = Rig(recorder)
        held = placement(quantity="200")
        rig.holds(held)
        await rig.hear(held)
        working = _working(rig)
        # Ended at the brokerage before the plugin read it.
        rig.trading.cancel(synthetic.ALPACA_MARGIN, working.venue_order_id)
        asked = asking(working, ops.PLACEMENT_CHANGE_KIND_CANCEL)
        rig.holds(asked)
        await rig.hear(asked)

    asyncio.run(produce())
    reported = recorder.on("ReportPlacement")
    assert [sent.event for sent in reported] == [
        ops.PLACEMENT_EVENT_ACKNOWLEDGED,
        ops.PLACEMENT_EVENT_REJECTED,
    ]
    refused = reported[1]
    assert refused.rejection_reason == ops.REJECTION_REASON_VENUE_REJECTED
    assert (refused.rejection_as_reported.scheme, refused.rejection_as_reported.code) == (
        "snaptrade:error",
        "1070",
    )


def test_a_replace_after_a_fill_is_refused_and_the_order_fills_on() -> None:
    """4 of 10 filled, then 12 asked for: SnapTrade does not say what a
    quantity on its replace counts (no `replace_quantity`), so the replace is
    rejected, nothing sent, and the order fills its 10."""
    recorder = Recorder("snaptrade")
    sent: list[Any] = []

    async def produce() -> None:
        rig = Rig(recorder)
        taken = rig.trading.replace

        def replacing(account_id: str, asked: Any) -> Any:
            sent.append(asked)
            return taken(account_id, asked)

        rig.trading.replace = replacing  # type: ignore[method-assign]
        held = placement(quantity="200")
        rig.holds(held)
        await rig.hear(held)
        (record,) = [
            o
            for o in rig.trading._held["orders"][synthetic.ALPACA_MARGIN]
            if o["brokerage_order_id"] == "SYN-ORD-0001"
        ]
        record.update(
            filled_quantity="50", open_quantity="150", execution_price="230", status="ACCEPTED"
        )
        await rig.trader.poll()
        asked = asking(
            _working(rig, "200"), ops.PLACEMENT_CHANGE_KIND_REPLACE, quantity=decimal("250")
        )
        rig.holds(asked)
        await rig.hear(asked)
        await rig.trader.poll()

    asyncio.run(produce())
    assert sent == []
    refused = recorder.on("ReportPlacement")[-1]
    assert refused.event == ops.PLACEMENT_EVENT_REJECTED
    assert refused.rejection_reason == ops.REJECTION_REASON_UNSUPPORTED
    (fill,) = [f for f in recorder.on("ReportExecution") if f.placement_id]
    assert as_decimal(fill.quantity) == 50


def test_a_change_stating_no_quantity_is_refused() -> None:
    """SnapTrade's replace names its units, so one with none is not sent."""
    rig = Rig(Recorder("snaptrade"))
    change = Change(
        quantity=None,
        limit=Decimal(229),
        time_in_force=ops.TIME_IN_FORCE_DAY,
        order_type=ops.ORDER_TYPE_LIMIT,
        side=ops.SIDE_BUY,
    )
    assert "quantity" in rig.trading_venue.not_replaceable(change)
    assert (
        rig.trading_venue.not_replaceable(dataclasses.replace(change, quantity=Decimal(5)))
        == ""
    )


@pytest.mark.parametrize("kept", [True, False])
def test_a_cancel_asked_while_paused_ends_the_placement_unsent(kept: bool) -> None:
    """Told cancelled and never sent when trading resumes, why kept in the
    plugin's storage; where it cannot be kept, neither told nor sent."""
    recorder = Recorder("snaptrade")
    rig = Rig(recorder)
    if not kept:
        rig.raw.keep_trading = lambda *_: ""  # type: ignore[method-assign]

    async def produce() -> None:
        await rig.instruct(ops.TRADING_INSTRUCTION_VALUE_PAUSE)
        held = placement()
        rig.holds(held)
        await rig.hear(held)
        asked = asking(held, ops.PLACEMENT_CHANGE_KIND_CANCEL)
        rig.holds(asked)
        await rig.hear(asked)
        await rig.instruct(ops.TRADING_INSTRUCTION_VALUE_ACTIVE)
        await rig.trader.poll()

    asyncio.run(produce())
    told = [
        (each.event, each.raw_record.key.rsplit("/", 1)[-1])
        for each in recorder.on("ReportPlacement")
    ]
    assert told == ([(ops.PLACEMENT_EVENT_CANCELLED, "unsent")] if kept else [])
    assert "SYN-ORD-0001" not in json.dumps(rig.trading._held["orders"])


def test_an_unanswered_replace_is_never_sent_again_and_read_from_snaptrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = Rig(recorder)
        held = placement(quantity="200")
        rig.holds(held)
        await rig.hear(held)
        taken = rig.trading.replace
        sent: list[str] = []

        def lost(account_id: str, asked: Any) -> Any:
            sent.append(asked.brokerage_order_id)
            taken(account_id, asked)
            raise VenueError("replacing an order")

        monkeypatch.setattr(rig.trading, "replace", lost)
        asked = asking(
            _working(rig), ops.PLACEMENT_CHANGE_KIND_REPLACE, limit_price=usd("229.00")
        )
        rig.holds(asked)
        await rig.hear(asked)
        assert [s.event for s in recorder.on("ReportPlacement")][-1] != (
            ops.PLACEMENT_EVENT_REPLACED
        )
        await rig.hear(asked)
        await rig.trader.poll()
        await rig.trader.poll()
        assert sent == ["SYN-ORD-0001"], "sent once"

    asyncio.run(produce())
    reported = recorder.on("ReportPlacement")
    assert [sent.event for sent in reported] == [
        ops.PLACEMENT_EVENT_ACKNOWLEDGED,
        ops.PLACEMENT_EVENT_REPLACED,
    ]
    assert reported[1].venue_order_id == "SYN-ORD-0002"


# ── Venue-originated fills (contract v23) ───────────────────────────────


def _on_no_placement(recorder: Recorder) -> list[Any]:
    return [e for e in recorder.on("ReportExecution") if not e.placement_id]


def test_an_order_placed_in_the_brokers_app_has_its_fills_reported_on_no_placement() -> None:
    """SYN-OUT-0001 on the mapped Alpaca account: nothing while it has no
    fill; then each fill on no placement, naming the instrument its symbol
    resolves to, the side and the venue order, derived to its ID, with the
    date read's settlement date; no order recorded and no placement made
    (rulings 1, 8 and 9)."""
    recorder = Recorder("snaptrade")
    rig = Rig(recorder)

    async def produce() -> None:
        await rig.trader.start()
        await rig.trader.poll()
        assert recorder.on("ReportExecution") == [], "a venue order with no fill"
        assert rig.trader.watched.orders == {}, "nor is it kept"
        await rig.trader.poll()
        await rig.trader.poll()

    asyncio.run(produce())
    for row in ("RecordOrder", "CreatePlacement", "ReportPlacement"):
        assert recorder.on(row) == [], row
    fills = _on_no_placement(recorder)
    assert [as_decimal(f.quantity) for f in fills] == [Decimal(1), Decimal(2)]
    assert len({f.venue_execution_id for f in fills}) == 2
    assert all(f.venue_execution_id.startswith("d1:") for f in fills)
    first = fills[0]
    assert first.venue_account_code == ALPACA_CODE
    assert first.venue_order_id == synthetic_orders.OUTSIDE_ID
    assert first.venue_client_order_id == ""
    assert first.side == ops.SIDE_BUY and first.instrument_id
    assert (as_decimal(first.price.amount), first.price.currency_code) == (
        Decimal("226.10"),
        "USD",
    )
    assert first.computed_settlement_date and first.raw_record.key
    (resolved, *_) = recorder.on("ResolveIdentifier")
    assert [(i.scheme, i.value, i.source) for i in resolved.identifiers] == [
        ("symbol", "AAPL", "snaptrade")
    ]


#: Two listings sharing the symbol AAPL -- a share class, a listing elsewhere
#: -- which only the FIGI SnapTrade states tells apart.
FIGI = "BBG000B9XRY4"
BY_FIGI = "INS-01J8XQ4M7K0000000000AAPL"


def test_a_fill_on_no_placement_is_resolved_by_the_figi_snaptrade_states() -> None:
    """SnapTrade spans many brokerages and exchanges: the symbol alone names
    two listings, so the fill is resolved by every identifier SnapTrade
    states for the order -- its FIGI first, then its symbol -- and priced in
    the currency SnapTrade states for the listing."""
    recorder = Recorder("snaptrade")

    def resolved(params: Any) -> ops.ResolveIdentifierResult:
        if any(i.scheme == "figi" and i.value == FIGI for i in params.identifiers):
            return ops.ResolveIdentifierResult(found=True, instrument_id=BY_FIGI)
        return ops.ResolveIdentifierResult(found=False, miss_reason=ops.MISS_REASON_AMBIGUOUS)

    recorder.answer("ResolveIdentifier", resolved)
    rig = Rig(recorder)

    async def produce() -> None:
        await rig.trader.start()
        await rig.trader.poll()
        (record,) = [
            o
            for o in rig.trading._held["orders"][synthetic.ALPACA_MARGIN]
            if o["brokerage_order_id"] == synthetic_orders.OUTSIDE_ID
        ]
        record["universal_symbol"].update(figi_code=FIGI, currency={"code": "CAD"})
        await rig.trader.poll()

    asyncio.run(produce())
    (asked,) = recorder.on("ResolveIdentifier")
    assert [(i.scheme, i.value, i.source) for i in asked.identifiers] == [
        ("figi", FIGI, ""),
        ("symbol", "AAPL", "snaptrade"),
    ]
    (fill,) = _on_no_placement(recorder)
    assert fill.instrument_id == BY_FIGI
    assert fill.price.currency_code == "CAD"
    assert recorder.on("ReportMissingInstrument") == []


def test_a_bare_symbol_naming_two_listings_is_reported_missing_and_the_fill_waits() -> None:
    """With no FIGI stated, AAPL alone names two listings: reported missing
    with SnapTrade's identifiers, the core's ambiguity as the reason, once."""
    recorder = Recorder("snaptrade")
    recorder.answer(
        "ResolveIdentifier",
        lambda _: ops.ResolveIdentifierResult(
            found=False, miss_reason=ops.MISS_REASON_AMBIGUOUS
        ),
    )

    async def produce() -> None:
        rig = await originated(recorder)
        await rig.trader.poll()

    asyncio.run(produce())
    assert _on_no_placement(recorder) == []
    (missing,) = recorder.on("ReportMissingInstrument")
    assert missing.reason == ops.MISS_REASON_AMBIGUOUS
    assert [(i.scheme, i.value) for i in missing.identifiers] == [("symbol", "AAPL")]


def test_what_an_order_had_filled_before_the_first_read_is_never_reported() -> None:
    """The account's history, which its custodial statement holds: only
    what fills after the plugin first read the account's orders."""
    recorder = Recorder("snaptrade")
    rig = Rig(recorder)

    async def produce() -> None:
        # Listed before the plugin read the account, which first finds 1
        # filled.
        rig.trading.orders(synthetic.ALPACA_MARGIN, "2026-09-27T15:00:00.000Z")
        await rig.trader.start()
        await rig.trader.poll()
        assert recorder.on("ReportExecution") == []
        await rig.trader.poll()

    asyncio.run(produce())
    (fill,) = _on_no_placement(recorder)
    assert as_decimal(fill.quantity) == 2


def test_after_an_accept_later_fills_and_charges_go_on_the_accepts_placement(
    tmp_path: Path,
) -> None:
    """The first fill accepted to a new order: the book's placement at
    filled names the venue order; the order's later fill is reported on it,
    and so is the commission SnapTrade states on each fill, the first one
    again (ruling 17). A restart works the placement as before."""
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = await originated(recorder, Rig(recorder, watched=tmp_path))
        await accept(rig)
        rig.trader = rig.make()
        await rig.trader.start()
        assert ACCEPTED in rig.trader.working, "adopted again from storage"
        await rig.trader.poll()

    asyncio.run(produce())
    fills = [(e.placement_id, as_decimal(e.quantity)) for e in recorder.on("ReportExecution")]
    assert fills == [("", Decimal(1)), (ACCEPTED, Decimal(2))]
    charges = [
        (c.placement_id, c.fee.kind, as_decimal(c.fee.amount.amount))
        for c in recorder.on("ReportCharge")
    ]
    assert charges == [
        ("", ops.FEE_KIND_COMMISSION, Decimal("1.00")),
        (ACCEPTED, ops.FEE_KIND_COMMISSION, Decimal("1.00")),
        (ACCEPTED, ops.FEE_KIND_COMMISSION, Decimal("1.00")),
    ]
    assert recorder.on("ReportPlacement") == [], "the accept's placement takes no status"


def test_after_a_dk_a_later_fill_is_reported_on_no_placement_again() -> None:
    """The first fill answered DK: SnapTrade is told nothing, and the
    order's next fill arrives unmatched, answered on its own (ruling 18)."""
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = await originated(recorder)
        dk = ops.Execution(
            execution_id="EXE-1",
            venue_order_id=synthetic_orders.OUTSIDE_ID,
            state=ops.EXECUTION_STATE_DONT_KNOW,
            dk_reason=ops.DK_REASON_NO_MATCHING_ORDER,
        )
        recorder.answer("ExecutionRecorded", lambda _: ops.ExecutionRecordedEvent(execution=dk))
        await hear_row(recorder, "ExecutionRecorded", rig.trader.on_execution_recorded)
        await rig.trader.poll()
        assert not rig.trader.watched.orders[synthetic_orders.OUTSIDE_ID].adopted

    asyncio.run(produce())
    assert [as_decimal(e.quantity) for e in _on_no_placement(recorder)] == [1, 2]
    for row in ("ReportPlacement", "RequestPlacementChange"):
        assert recorder.on(row) == [], row


def test_a_restart_reports_no_fill_on_no_placement_twice(tmp_path: Path) -> None:
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = await originated(recorder, Rig(recorder, watched=tmp_path))
        rig.trader = rig.make()
        await rig.trader.start()
        await rig.trader.poll()

    asyncio.run(produce())
    assert [as_decimal(e.quantity) for e in _on_no_placement(recorder)] == [1, 2]
    assert len(recorder.on("ReportCharge")) == 2, "each fill's commission once"


def test_a_fill_on_no_placement_taken_back_is_busted_on_no_placement() -> None:
    """SnapTrade's filled quantity falls: the fill reported beyond it is
    busted, closed with nothing to answer (ruling 18)."""
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = await originated(recorder)
        (record,) = [
            o
            for o in rig.trading._held["orders"][synthetic.ALPACA_MARGIN]
            if o["brokerage_order_id"] == synthetic_orders.OUTSIDE_ID
        ]
        record.update(status="CANCELED", filled_quantity="0", canceled_quantity="3")
        await rig.trader.poll()

    asyncio.run(produce())
    fill, bust = _on_no_placement(recorder)
    assert bust.supersedes == "EXE-1" and as_decimal(bust.quantity) == 0
    assert bust.venue_execution_id == f"{fill.venue_execution_id}:busted"
    assert bust.venue_order_id == fill.venue_order_id and bust.instrument_id


def test_a_symbol_naming_no_record_is_reported_missing_and_the_fill_waits() -> None:
    recorder = Recorder("snaptrade")
    recorder.answer(
        "ResolveIdentifier",
        lambda _: ops.ResolveIdentifierResult(
            found=False, miss_reason=ops.MISS_REASON_NOT_FOUND
        ),
    )

    async def produce() -> None:
        rig = await originated(recorder)
        await rig.trader.poll()

    asyncio.run(produce())
    assert _on_no_placement(recorder) == []
    (missing,) = recorder.on("ReportMissingInstrument")
    assert missing.reason == ops.MISS_REASON_NOT_FOUND


def test_the_catalogue_says_snaptrade_takes_no_execution_acknowledgement() -> None:
    recorder = Recorder("snaptrade")
    rig = Rig(recorder)
    asyncio.run(rig.trader.start())
    catalogues = [c.catalogue for c in recorder.on("ReportVenueCatalogue")]
    assert catalogues and all(
        c.execution_acknowledgement == ops.EXECUTION_ACKNOWLEDGEMENT_NONE for c in catalogues
    )


def test_every_connection_reports_its_environment_live() -> None:
    """SnapTrade has no demo environment (contract v26, M4): every code's
    catalogue, read-only or trading, says its session reached live, which
    the agents' guard counts as live."""
    recorder = Recorder("snaptrade")
    rig = Rig(recorder)
    asyncio.run(rig.trader.start())
    catalogues = {
        c.catalogue.venue_account_code: c.catalogue for c in recorder.on("ReportVenueCatalogue")
    }
    assert {ALPACA_CODE, IBKR_CODE} <= set(catalogues)
    assert ENVIRONMENT == "live"
    assert {c.environment for c in catalogues.values()} == {"live"}
    assert catalogues[ALPACA_CODE].order_types and not catalogues[IBKR_CODE].order_types


def test_the_catalogue_lists_dma_alone_and_none_on_a_read_only_connection() -> None:
    """SnapTrade's placement types (contract v27): `POST /trade/place` is
    direct market access through the brokerage, so a trading account's
    catalogue lists DMA alone, and a read-only one none."""
    recorder = Recorder("snaptrade")
    rig = Rig(recorder)
    asyncio.run(rig.trader.start())
    catalogues = {
        c.catalogue.venue_account_code: c.catalogue for c in recorder.on("ReportVenueCatalogue")
    }
    assert list(catalogues[ALPACA_CODE].placement_types) == [ops.PLACEMENT_TYPE_DMA]
    assert list(catalogues[IBKR_CODE].placement_types) == []


@pytest.mark.parametrize(
    "kind", [ops.PLACEMENT_TYPE_ALGO, ops.PLACEMENT_TYPE_CARE, ops.PLACEMENT_TYPE_RFQ]
)
def test_a_placement_type_snaptrade_does_not_take_is_rejected_unsupported(
    kind: ops.PlacementType,
) -> None:
    """An algo, care or RFQ placement: rejected unsupported, nothing sent."""
    recorder = Recorder("snaptrade")
    held = placement()
    held.placement_type = kind

    async def produce() -> None:
        rig = Rig(recorder)
        rig.holds(held)
        await rig.hear(held)
        assert rig.trading.orders(synthetic.ALPACA_MARGIN, "") == [], "nothing placed"

    asyncio.run(produce())
    (rejected,) = recorder.on("ReportPlacement")
    assert rejected.event == ops.PLACEMENT_EVENT_REJECTED
    assert rejected.rejection_reason == ops.REJECTION_REASON_UNSUPPORTED


def test_a_good_till_date_order_is_sent_with_its_orders_expire_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At a brokerage offering good till date, the order's expire date is
    SnapTrade's `expiry_date`."""
    recorder = Recorder("snaptrade")
    sent: list[OrderAsked] = []

    async def produce() -> None:
        rig = Rig(recorder)
        rig.trading.enable_trading(synthetic.IBKR)
        taken = rig.venue.place

        async def place(account_id: str, asked: OrderAsked) -> Any:
            sent.append(asked)
            return await taken(account_id, asked)

        monkeypatch.setattr(rig.venue, "place", place)
        held = placement(code=IBKR_CODE, tif=ops.TIME_IN_FORCE_GOOD_TILL_DATE)
        rig.holds(held)
        rig.orders[0].expire_date = "2026-12-31"
        await rig.hear(held)

    asyncio.run(produce())
    (asked,) = sent
    assert (asked.time_in_force, asked.body()["expiry_date"]) == ("GTD", "2026-12-31")
    (acknowledged,) = recorder.on("ReportPlacement")
    assert acknowledged.event == ops.PLACEMENT_EVENT_ACKNOWLEDGED


def test_a_charge_0_18_0_noted_is_converted_once_and_charged_once(tmp_path: Path) -> None:
    """0.18.0 noted a charge as `<activity>:<placement>`, the SDK notes it as
    `<charge>|<placement>`: on the first start after the upgrade the file is
    written once in the SDK's words, which the SDK's Trader reads itself, and
    the commission 0.18.0 reported is not reported again."""
    recorder = Recorder("snaptrade")
    held = placement(quantity="1")
    # The commission on the synthetic brokerage's first order's BUY.
    activity = "00000000-0000-4000-8000-e00000000001"
    file = tmp_path / "charged.json"
    file.write_text(json.dumps([f"{activity}:{held.placement_id}", "act-2:", "act-3|PLC-3"]))

    async def produce() -> None:
        rig = Rig(recorder, mapped=(), watched=tmp_path)
        converted = sorted(json.loads(file.read_text()))
        assert converted == [f"{activity}|{held.placement_id}", "act-2|", "act-3|PLC-3"]
        written = file.stat().st_mtime_ns
        # Started again: nothing left to convert, the file left as it is.
        rig.trader = rig.make()
        assert convert_charge_notes(file) == 0
        assert file.stat().st_mtime_ns == written
        rig.holds(held)
        await rig.hear(held)
        await rig.trader.poll()
        for each in rig.trading._held["activities"][synthetic.ALPACA_MARGIN]:
            each["fee"] = "0.35"
        await rig.trader.poll()
        await rig.trader.poll()

    asyncio.run(produce())
    assert recorder.on("ReportCharge") == [], "reported by 0.18.0 already: never again"


def test_trading_enabled_survives_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SDK's Trader keeps the accounts trading is enabled on in the
    plugin's storage (`trading/enabled.json`, each a marker beside it), read
    on start: a restart finds them."""
    monkeypatch.setenv(edge.STORAGE_DIR, str(tmp_path))
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = Rig(recorder)
        await rig.trader.on_start()
        await rig.trader.enable(ALPACA_CODE, {"by": "Rig Admin"})
        # Started again.
        rig.trader = rig.make()
        assert ALPACA_CODE not in rig.trader.enabled, "read on start, once registered"
        await rig.trader.on_start()
        assert ALPACA_CODE in rig.trader.enabled

    asyncio.run(produce())
    assert (tmp_path / "trading" / "enabled" / ALPACA_CODE.replace(":", "%3A")).is_file()


def test_the_commission_snaptrade_states_on_a_placements_fill_is_a_charge_on_it() -> None:
    """The `fee` of the `BUY` activity naming a placement's order, once the
    placement ended: a commission charge on it, reported once."""
    recorder = Recorder("snaptrade")

    async def produce() -> None:
        rig = Rig(recorder, mapped=())
        held = placement(quantity="1")
        rig.holds(held)
        await rig.hear(held)
        await rig.trader.poll()
        for activity in rig.trading._held["activities"][synthetic.ALPACA_MARGIN]:
            activity["fee"] = "0.35"
        await rig.trader.poll()
        await rig.trader.poll()

    asyncio.run(produce())
    (charge,) = recorder.on("ReportCharge")
    assert charge.placement_id == placement().placement_id
    assert charge.fee.kind == ops.FEE_KIND_COMMISSION
    assert as_decimal(charge.fee.amount.amount) == Decimal("0.35")


def test_the_accounts_read_are_the_ones_the_account_scope_maps() -> None:
    """Never inferred from the placements seen: an account its ems has not
    mapped on it, and on which it works nothing, is not read."""
    recorder = Recorder("snaptrade")
    rig = Rig(recorder, mapped=())

    async def produce() -> None:
        await rig.trader.start()
        await rig.trader.poll()
        assert rig.raw.reads(ALPACA_CODE) == []
        rig.scope = scope(ALPACA_CODE)
        await rig.trader.poll()
        assert len(rig.raw.reads(ALPACA_CODE)) == 1
        # Another instance's mapping is not this one's.
        other = Rig(Recorder("snaptrade"), mapped=())
        other.scope = scope(ALPACA_CODE, instance="elsewhere")
        assert other.trader.mapped() == frozenset()

    asyncio.run(produce())
