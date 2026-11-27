"""Offline run-loop tests with a shared PositionGate and synthetic signals."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from decimal import Decimal
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import combined_paper
import combined_paper_q24l
import test_ticket_guard as ticket_tests
from combined_paper import IB3C_PRESET, SCALPING_LAYOUT, SCALPING_PAGE, load_combined_paper, load_mnq_paper
from ib3c_forward_paper import ForwardPacket, forward_accepts
from live_signal_panel import BRR_PROFILE, INSTAGRAM_ENTRY_PROFILE, OB_PROFILE, PROFILES, VIDEO_PROFILES, panel_binding
from position_guard import AccountView, PositionGate, account_allowed
from post_entry_verification import PositionEvidence, WorkingOrderEvidence
from video_strategy_signal import VideoPacket


ACCOUNT = "Exact Paper Fixture"
CONTRACT = "NQZ2026"
PAPER = "Paper Trading"
Q_CONFIG = {"page": "https://www.tradingview.com/chart/ResearchFixture/", "layout": "Q24L research fixture",
            "account": ACCOUNT, "contract": CONTRACT, "paper_clock_offset": "+02:00"}
LH_PROFILE = "lh-1-5-15"
IB_BOUNDS = (0, 0, 200, 200)
LH_BOUNDS = (210, 0, 410, 200)


def ib3c_fixture():
    return {"position_guard": {
        "window_title": SCALPING_LAYOUT, "page_url": SCALPING_PAGE, "chart_name": "Chart #4",
        "chart_description": "Chart for CME_MINI:NQ1!, 1 second", "account_detection": "auto",
        "chart_descriptions": [f"Chart for CME_MINI:{CONTRACT}, 1 second"],
        "accounts": [{"account": ACCOUNT, "broker": PAPER}, {"account": "PAAPEX123", "broker": "Tradovate"}],
    }, "fill_bracket_ticks": {"take_profit": 40, "stop_loss": 30}, "use_ticket": False}


@dataclass(frozen=True)
class Frame:
    ib: str | None = None
    q: str | None = None
    ib_available: bool = True
    q_busy: bool = False
    q_source_ready: bool = True
    position: str = "flat"
    quantity: int = 1
    orders: int = 0
    account: str = ACCOUNT
    broker: str = PAPER
    account_type: str = "paper"
    page_ok: bool = True
    foreground: bool = True
    contract: str | None = None
    lh: str | None = None
    lh_available: bool = True
    lh_busy: bool = False
    lh_verifications: tuple[bool, ...] = (True, True)
    lh_lost_on_refresh: bool = False
    lh_lost_on_dispatch: bool = False
    brr: str | None = None
    ob: str | None = None
    ob_busy: bool = False
    ob_panel_available: bool = True
    entry_refreshed: bool = True
    video: tuple[tuple[str, str], ...] = ()
    instagram: str | None = None
    position_evidence: tuple[PositionEvidence, ...] | None = None
    working_order_evidence: tuple[WorkingOrderEvidence, ...] | None = None
    paper_quote: tuple[Decimal, Decimal] | None = None
    quote_preset: str | None = IB3C_PRESET


class CombinedPaperConfigTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "q24l.json"
        self.path.write_text(json.dumps(Q_CONFIG), encoding="utf-8")

    def test_config_pins_both_routes_to_the_same_exact_paper_account(self):
        source = ib3c_fixture()
        cfg, profile = load_combined_paper(source, config_path=self.path)
        binding = cfg["position_guard"]
        self.assertEqual((profile.page, profile.layout, profile.account, profile.contract),
                         (SCALPING_PAGE, SCALPING_LAYOUT, ACCOUNT, CONTRACT))
        self.assertTrue(binding["paper_only"])
        self.assertEqual(binding["account_detection"], "configured")
        self.assertEqual(binding["expected_quote_preset"], IB3C_PRESET)
        self.assertEqual(binding["expected_execution_contract"], CONTRACT)
        self.assertTrue(account_allowed(ACCOUNT, PAPER, cfg))
        self.assertFalse(account_allowed("Other Paper", PAPER, cfg))
        self.assertFalse(account_allowed("PAAPEX123", "Tradovate", cfg))
        self.assertEqual(source, ib3c_fixture())

    def test_rejects_alternate_ib3c_layout_route_or_ticket_settings(self):
        for binding_change in ({"window_title": "Other"}, {"page_url": Q_CONFIG["page"]}, {"chart_name": "Chart #1"},
                               {"chart_description": "Chart for CME_MINI:NQ1!, 1 minute"},
                               {"tradovate_demo_only": True}):
            with self.subTest(binding_change=binding_change):
                source = ib3c_fixture()
                source["position_guard"].update(binding_change)
                with self.assertRaisesRegex(ValueError, "IB3C Chart #4"):
                    load_combined_paper(source, config_path=self.path)
        for settings in ({"use_ticket": True}, {"fill_bracket_ticks": {"take_profit": 410, "stop_loss": 80}}):
            with self.subTest(settings=settings), self.assertRaisesRegex(ValueError, "40/30 preset"):
                load_combined_paper({**ib3c_fixture(), **settings}, config_path=self.path)

    def test_rejects_missing_q24l_account_or_nondated_contract(self):
        for config_change in ({"account": ""}, {"contract": "NQ1!"}, {"contract": "MNQZ2026"}):
            with self.subTest(config_change=config_change):
                self.path.write_text(json.dumps({**Q_CONFIG, **config_change}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "valid Q24L Paper account configuration"):
                    load_combined_paper(ib3c_fixture(), config_path=self.path)

    def test_micro_keeps_the_paper_account_month_and_ticks_and_pins_only_micro_charts(self):
        base = ib3c_fixture()
        cfg, profile = load_mnq_paper(base, config_path=self.path)
        binding = cfg["position_guard"]
        self.assertEqual((profile.account, profile.contract), (ACCOUNT, "MNQZ2026"))
        self.assertEqual(binding["expected_execution_contract"], "MNQZ2026")
        self.assertEqual(binding["expected_quote_preset"], IB3C_PRESET)
        self.assertTrue(binding["paper_only"])
        self.assertFalse(account_allowed("PAAPEX123", "Tradovate", cfg))
        self.assertEqual(panel_binding(dict(cfg, indicator_profile="triangles"))[1],
                         {"CME_MINI:MNQ1!", "CME_MINI:MNQZ2026"})
        self.assertEqual(cfg["fill_bracket_ticks"], base["fill_bracket_ticks"])
        self.assertEqual(base, ib3c_fixture())


class CombinedPaperRunTests(unittest.TestCase):
    setUp = ticket_tests.TicketGuardTests.setUp
    pixel = ticket_tests.TicketGuardTests.pixel
    click = ticket_tests.TicketGuardTests.click

    def run_frames(self, *frames, dry=False, pending=False, dispatched=False, pending_at=None, source_reason=None,
                   micro=False, micro_q24l=False, lh_enabled=False, real_entry=False, selected_account=None,
                   selected_broker=None, scalping_strategy="all", prepare_paper_chart=False, all_day_ib3c=False,
                   initial_contract=None, forward_selected_account=False):
        bot = self.bot
        cfg = {**self.cfg, **ib3c_fixture(), "scan_bound_chart": True, "poll_ms": 0,
               "ib3c_dynamic_stop_trial": False}
        route = Mock()
        source_status = [] if source_reason is None else [{"event": "source_unavailable", "reason": source_reason}]
        route.status.side_effect = lambda: [source_status.pop()] if source_status else []
        route.reserve.return_value = True
        route_impl = Mock(return_value=nullcontext(route))
        self.brr_route = Mock(busy=False)
        self.brr_route.start.return_value = False
        self.ob_route = Mock(busy=False)
        self.ob_route.start_signal.return_value = False
        self.lh_route = Mock(busy=False)
        self.lh_route.start_signal.return_value = False
        scanners = {}

        def make_scanner(source_cfg):
            scanner = Mock()
            scanner.profile = source_cfg["indicator_profile"]
            scanner.region = {"left": 0, "top": 0}
            scanner.live_panel = True
            scanner.tracker.messages = []
            scanner.first_seen_at.side_effect = lambda _: bot.time.now
            scanner.verify_selected.return_value = True
            scanner.observation_slot = 0
            scanner.shape = source_cfg["signal_shape"]
            scanner.remaining = 0
            scanner.panel_status = "fixture"
            scanner.cfg = source_cfg
            if all_day_ib3c:
                self.assertIsNone(source_cfg["ib3c_forward_date"])
                scanner.forward_date = None
                scanner.forward_accepts.side_effect = forward_accepts
                scanner.last_packet = None
            scanner.capture.side_effect = lambda _screen, bounds, _last_trade, _cooldown: capture(scanner, bounds)
            scanners[scanner.profile] = scanner
            return scanner

        def capture(scanner, bounds):
            scanner.bounds = bounds
            return bounds is not None

        monitor = Mock()
        monitor.amend_working_protection.return_value = "SUBMITTED"
        lh_lost_on_refresh = lh_lost_on_dispatch = False

        def fresh():
            if pending_at is not None or real_entry:
                bot.time.now += .15
                bounds = monitor.latest.signal_chart_bounds
                if lh_lost_on_refresh or lh_lost_on_dispatch and self.gate.phase == "pending":
                    bounds = {profile: scope for profile, scope in bounds.items() if profile != LH_PROFILE}
                monitor.latest = replace(monitor.latest, observed_at=bot.time.now, entry_observed_at=bot.time.now,
                                         signal_chart_bounds=bounds)
            return monitor.latest

        monitor.fresh.side_effect = fresh
        starting_frame = (Frame(account=selected_account, broker=selected_broker, account_type="unknown",
                                contract=initial_contract, quantity=None if initial_contract else 1)
                          if selected_broker else Frame())
        iterator = iter((starting_frame, starting_frame, *frames))

        def advance():
            nonlocal lh_lost_on_refresh, lh_lost_on_dispatch
            frame = next(iterator, None)
            if frame is None:
                return True
            bot.time.now += .15
            bounds = IB_BOUNDS if frame.ib_available else None
            minute_bounds = LH_BOUNDS if frame.lh_available else None
            signal_bounds = {"triangles": bounds, LH_PROFILE: minute_bounds, BRR_PROFILE: minute_bounds,
                             OB_PROFILE: minute_bounds, INSTAGRAM_ENTRY_PROFILE: minute_bounds}
            signal_bounds.update(dict.fromkeys(VIDEO_PROFILES, minute_bounds))
            lh_lost_on_refresh = frame.lh_lost_on_refresh
            lh_lost_on_dispatch = frame.lh_lost_on_dispatch
            entry_at = bot.time.now if frame.entry_refreshed else monitor.latest.entry_observed_at
            monitor.latest = AccountView(bot.time.now, frame.account, frame.broker, frame.position,
                                         frame.quantity, frame.orders, frame.foreground, frame.page_ok,
                                         buy_point=(1, 1), sell_point=(2, 2), entry_surface_clear=frame.ib_available,
                                         chart_bounds=bounds, account_type=frame.account_type,
                                         execution_contract=frame.contract or ("M" + CONTRACT if micro else CONTRACT),
                                         entry_observed_at=entry_at, quote_preset=frame.quote_preset,
                                         signal_chart_bounds=signal_bounds, position_evidence=frame.position_evidence,
                                         working_order_evidence=frame.working_order_evidence,
                                         paper_quote=frame.paper_quote,
                                         paper_quote_at=bot.time.now if frame.paper_quote is not None else None)
            video_signals = dict(frame.video)
            signal_directions = {"triangles": frame.ib, LH_PROFILE: frame.lh, BRR_PROFILE: frame.brr,
                                 OB_PROFILE: frame.ob, INSTAGRAM_ENTRY_PROFILE: frame.instagram,
                                 **dict.fromkeys(VIDEO_PROFILES)}
            signal_directions.update(video_signals)
            for profile, side in signal_directions.items():
                if profile not in scanners:
                    continue
                scanner = scanners[profile]
                scanner.selected = SimpleNamespace(side=side, x=3, y=4) if side else None
                scanner.confirmed_packet = scanner.discarded_packet = scanner.selected_packet = None
                scanner.region_changed = False
                scanner.markers = []
                scanner.fresh = []
                scanner.messages = []
                scanner.now = bot.time.now
                if all_day_ib3c and side:
                    stamp = int(bot.time.now)
                    ticker = f"CME_MINI:{monitor.latest.execution_contract}"
                    packet = ForwardPacket(1, 3, 1, ticker, stamp, stamp, stamp, side,
                                           stamp - 5, extension_passes=False)
                    scanner.last_packet = scanner.confirmed_packet = scanner.selected_packet = packet
                if profile in (OB_PROFILE, LH_PROFILE):
                    if profile == OB_PROFILE:
                        scanner.last_packet = object() if frame.ob_panel_available else None
                    if side:
                        scanner.selected_packet = SimpleNamespace(
                            profile=PROFILES[profile], ticker=f"CME_MINI:{'M' if micro else ''}NQ1!",
                            interval=60, bar_close=960, emitted=960, side=side)
                if profile == LH_PROFILE:
                    scanner.verify_selected.side_effect = frame.lh_verifications
                if profile == BRR_PROFILE and side:
                    scanner.selected_packet = SimpleNamespace(
                        profile=4, ticker=f"CME_MINI:{'M' if micro else ''}{CONTRACT}", interval=60,
                        bar_close=1000, emitted=1000, side=side, expires_at=1180,
                        entry_price=Decimal("25000"), stop_price=Decimal("24998" if side == "buy" else "25002"),
                        target_price=Decimal("25004" if side == "buy" else "24996"),
                    )
                if profile in VIDEO_PROFILES and side:
                    scanner.selected_packet = VideoPacket(profile, 3, 60, f"CME_MINI:{'M' if micro else ''}{CONTRACT}",
                                                          1000, 60, 960, side,
                                                          99992 if side == "buy" else 100008)
            self.ob_route.busy = frame.ob_busy
            self.lh_route.busy = frame.lh_busy
            route.busy, route.source_ready = frame.q_busy, frame.q_source_ready
            route.candidate.return_value = (SimpleNamespace(side=frame.q, signal_id=f"q-{bot.time.now}")
                                            if frame.q else None)
            return False

        def session(runtime_cfg, runtime_dry):
            self.assertEqual(runtime_dry, dry)
            self.gate = PositionGate(runtime_cfg, monitor, self.state_path,
                                     dry=dry, clock=bot.time.monotonic)
            return nullcontext(self.gate)

        with TemporaryDirectory() as temp:
            self.state_path = Path(temp) / "position.json"
            if pending:
                saved = {"phase": "pending", "account": ACCOUNT, "broker": PAPER}
                if pending_at is not None:
                    saved["updated_epoch"] = pending_at
                self.state_path.write_text(json.dumps(saved), encoding="utf-8")
            bot.position_session = session
            bot.load = Mock(return_value=cfg)
            bot.enter = Mock(wraps=bot.enter) if real_entry else Mock(return_value=True if dispatched else None)
            bot.SignalScanner = Mock(side_effect=make_scanner)
            bot.mss.MSS = Mock(return_value=nullcontext(object()))
            bot.keyboard.is_pressed.return_value = True
            with patch.object(combined_paper, "read_q24l_config", return_value=Q_CONFIG) as read_q24l_config, \
                    patch.object(combined_paper_q24l, "CombinedQ24L", route_impl), \
                    patch("brr_broker.BrrBroker", return_value=nullcontext(self.brr_route)) as brr_broker, \
                    patch("ob_paper.ObPaperRoute", return_value=nullcontext(self.ob_route)), \
                    patch("lh_paper.LhPaperRoute", return_value=nullcontext(self.lh_route)), \
                    patch("paper_chart_setup.selected_paper_account", return_value=selected_account), \
                    patch("paper_chart_setup.selected_scalping_account", return_value=starting_frame), \
                    redirect_stdout(io.StringIO()):
                args = {"with_lh_paper": True} if lh_enabled else {}
                if micro_q24l:
                    args["with_q24l_mnq_paper"] = True
                if selected_broker:
                    args["selected_scalping"] = "MNQ" if micro else "NQ"
                    args["scalping_strategy"] = scalping_strategy
                else:
                    args.update(with_q24l_paper=not micro, paper_mnq=micro,
                                use_selected_paper=selected_account is not None)
                if all_day_ib3c:
                    args.update(ib3c_forward_paper="control", ib3c_forward_all_day=True)
                if forward_selected_account:
                    args["ib3c_forward_selected_account"] = True
                bot.run(dry=dry, stop_requested=advance, prepare_paper_chart=prepare_paper_chart, **args)
            self.state_persisted = self.state_path.exists()
        if scalping_strategy in ("ib3c", INSTAGRAM_ENTRY_PROFILE):
            read_q24l_config.assert_not_called()
            brr_broker.assert_not_called()
        self.route = route
        self.monitor = monitor
        self.scanners = scanners
        self.events = self.journal.record.call_args_list
        if (scalping_strategy not in ("all", "q24l", "all-seven", "all-eight", bot.LONDON_OBSERVATION, bot.LONDON_TRADING)
                or micro and not (micro_q24l or selected_broker)):
            route_impl.assert_not_called()
        else:
            self.assertEqual(route_impl.call_args.kwargs, {"dry": dry})
            self.assertEqual(route_impl.call_args.args[0].contract, "M" + CONTRACT if micro else CONTRACT)
            self.assertEqual(route_impl.call_args.args[0].account, selected_account or ACCOUNT)
        if not real_entry:
            bot.pyautogui.click.assert_not_called()
        bot.keyboard.is_pressed.assert_not_called()

    def recorded(self, name):
        return [c.kwargs for c in self.events if c.args[0] == name]

    def test_selected_cli_passes_strategy_and_rejects_it_without_selected_market(self):
        ui = Mock()
        with patch.dict(sys.modules, {"uiautomation": ui}), patch.object(self.bot, "run") as run:
            self.bot.main(["test", "--selected-scalping", "MNQ", "--scalping-strategy", "lh", "--test-seconds", "30"])
            run.assert_called_once_with(dry=True, test_seconds=30, strategy_tag=None, selected_scalping="MNQ",
                                        scalping_strategy="lh")
            with self.assertRaises(SystemExit) as failure, redirect_stderr(io.StringIO()) as errors:
                self.bot.main(["test", "--scalping-strategy", "lh"])
            self.assertEqual(failure.exception.code, 2)
            self.assertIn("--scalping-strategy requires --selected-scalping", errors.getvalue())

    def test_selected_single_routes_ignore_other_signals_on_nq_and_mnq(self):
        for micro in (False, True):
            for strategy, expected_profile in (("ib3c", "triangles"), ("q24l", None), ("lh", LH_PROFILE),
                                               ("ob", OB_PROFILE), ("brr", BRR_PROFILE)):
                with self.subTest(micro=micro, strategy=strategy):
                    self.setUp()
                    self.run_frames(Frame(ib="sell", q="LONG", lh="buy", ob="sell", brr="buy"),
                                    micro=micro, dry=True, selected_account=ACCOUNT, selected_broker=PAPER,
                                    scalping_strategy=strategy)
                    self.assertEqual(set(self.scanners), {expected_profile} if expected_profile else set())
                    if expected_profile:
                        expected_source = "ib3c" if expected_profile == "triangles" else expected_profile
                        self.assertEqual([event["source"] for event in self.recorded("test_signal")], [expected_source])
                        bounds = IB_BOUNDS if expected_profile == "triangles" else LH_BOUNDS
                        self.assertEqual(self.scanners[expected_profile].bounds, bounds)
                        self.assertFalse(self.recorded("combined_test_signal"))
                    else:
                        self.assertEqual([event["source"] for event in self.recorded("combined_test_signal")], ["q24l"])
                        self.assertFalse(self.recorded("test_signal"))
                    self.assertFalse(self.recorded("combined_signal_conflict"))
                    self.bot.enter.assert_not_called()
                    self.brr_route.start.assert_not_called()
                    self.route.reserve.assert_not_called()

    def test_solo_minute_limit_route_requires_bound_source_and_free_shared_slot(self):
        for micro in (False, True):
            with self.subTest(micro=micro):
                self.setUp()
                self.run_frames(Frame(lh="buy", lh_available=False), Frame(lh="buy", position="open"),
                                Frame(lh="buy", orders=1), Frame(), Frame(), Frame(lh="buy"),
                                micro=micro, selected_account=ACCOUNT, selected_broker=PAPER, scalping_strategy="lh")
                self.bot.enter.assert_not_called()
                self.lh_route.start_signal.assert_called_once()
                packet, account_view, _ = self.lh_route.start_signal.call_args.args
                self.assertEqual((packet.profile, packet.side), (PROFILES[LH_PROFILE], "buy"))
                self.assertEqual(account_view.signal_chart_bounds[LH_PROFILE], LH_BOUNDS)
                self.assertEqual(account_view.execution_contract, "M" + CONTRACT if micro else CONTRACT)

    def test_selected_video_group_runs_each_strategy_and_arbitrates_on_the_shared_pane(self):
        for micro in (False, True):
            with self.subTest(micro=micro):
                self.setUp()
                self.run_frames(Frame(video=(("mamba", "buy"), ("ict", "sell"), ("sweep15", "buy"))),
                                Frame(video=tuple((source, "buy") for source in VIDEO_PROFILES)),
                                Frame(video=(("ict", "sell"),)), Frame(video=(("sweep15", "buy"),)),
                                micro=micro, dry=True, selected_account=ACCOUNT, selected_broker=PAPER,
                                scalping_strategy="video")
                self.assertEqual(set(self.scanners), set(VIDEO_PROFILES))
                contract = "M" + CONTRACT if micro else CONTRACT
                for scanner in self.scanners.values():
                    self.assertEqual(scanner.bounds, LH_BOUNDS)
                    self.assertEqual(panel_binding(scanner.cfg)[1:], ({f"CME_MINI:{contract}"}, 60))
                    self.assertEqual(scanner.cfg["position_guard"]["chart_descriptions"],
                                     [f"Chart for CME_MINI:{'MNQ' if micro else 'NQ'}1!, 1 minute",
                                      f"Chart for CME_MINI:{contract}, 1 minute"])
                self.assertEqual([(row["source"], row["side"], row["target_r"])
                                  for row in self.recorded("test_signal")],
                                 [("mamba", "buy", 3), ("ict", "sell", 2), ("sweep15", "buy", 2)])
                self.bot.enter.assert_not_called()
                self.route.reserve.assert_not_called()

    def test_selected_single_video_route_sends_only_its_structural_market_plan(self):
        for micro, selected in ((False, "mamba"), (True, "sweep15")):
            with self.subTest(micro=micro, selected=selected):
                self.setUp()
                with patch("video_strategy_broker.enter_video_market", return_value=None) as enter_video:
                    self.run_frames(Frame(ib="sell", lh="sell", brr="sell", ob="sell", q="SHORT",
                                          video=tuple((source, "buy") for source in VIDEO_PROFILES)),
                                    micro=micro, selected_account=ACCOUNT, selected_broker=PAPER,
                                    scalping_strategy=selected)
                enter_video.assert_called_once()
                _, plan, gate = enter_video.call_args.args
                self.assertEqual((plan.strategy, plan.ticker, plan.side, plan.stop_ticks, plan.reward),
                                 (selected, f"CME_MINI:{'M' if micro else ''}{CONTRACT}", "buy", 99992,
                                  2 if micro else 3))
                self.assertIs(gate, self.gate)
                self.assertEqual(enter_video.call_args.kwargs["source_profile"], selected)
                self.assertEqual(enter_video.call_args.kwargs["source_bounds"], LH_BOUNDS)
                self.assertEqual(set(self.scanners), {selected})
                self.assertEqual(self.scanners[selected].cfg["position_guard"]["chart_descriptions"],
                                 [f"Chart for CME_MINI:{'M' if micro else ''}{CONTRACT}, 1 minute"])
                self.bot.enter.assert_not_called()
                self.brr_route.start.assert_not_called()
                self.route.reserve.assert_not_called()

    def test_all_seven_verifies_the_execution_pane_even_when_paper_reports_a_dated_route(self):
        for micro in (False, True):
            with self.subTest(micro=micro):
                self.setUp()
                with (patch("paper_chart_setup.select_paper_contract", return_value="verified") as execution,
                      patch("paper_chart_setup.select_q24l_paper_symbol", return_value="verified") as minute):
                    self.run_frames(Frame(), Frame(), Frame(), Frame(), micro=micro, selected_account=ACCOUNT,
                                    selected_broker=PAPER, scalping_strategy="all-seven", prepare_paper_chart=True)
                contract = "M" + CONTRACT if micro else CONTRACT
                self.assertEqual(self.recorded("paper_chart_setup"), [
                    {"execution_contract": contract, "outcome": "verified"},
                ])
                execution.assert_called_once()
                minute.assert_called_once()
                self.assertEqual(execution.call_args.args[1], contract)
                self.assertEqual(minute.call_args.args[1], contract)

    def test_video_market_refusal_records_the_exact_blocking_reason(self):
        reason = "BLOCKED: structural Market ticket native ticket or exact dated contract is unverified"

        def refuse(_cfg, _plan, gate, **_kwargs):
            gate.reason = reason
            return None

        with patch("video_strategy_broker.enter_video_market", side_effect=refuse):
            self.run_frames(Frame(video=(("ict", "sell"),)), selected_account=ACCOUNT, selected_broker=PAPER,
                            scalping_strategy="ict")
        event, = self.recorded("video_market_dispatch")
        self.assertEqual(event["reason"], reason)
        self.assertFalse(event["automation_completed"])

    def test_solo_q24l_route_requires_free_shared_slot_without_optical_scanners(self):
        for micro in (False, True):
            with self.subTest(micro=micro):
                self.setUp()
                self.run_frames(Frame(q="LONG", position="open"), Frame(q="SHORT", orders=1), Frame(), Frame(),
                                Frame(q="LONG", ib="sell", brr="sell"), micro=micro, selected_account=ACCOUNT,
                                selected_broker=PAPER, scalping_strategy="q24l")
                self.route.reserve.assert_called_once()
                self.assertEqual(self.route.reserve.call_args.args[0].side, "LONG")
                self.assertEqual(len(self.recorded("combined_signal_skipped")), 2)
                self.bot.SignalScanner.assert_not_called()
                self.bot.enter.assert_not_called()
                self.brr_route.start.assert_not_called()

    def test_selected_paper_account_is_shared_by_all_three_routes(self):
        selected = "Another Paper account"
        for micro in (False, True):
            with self.subTest(micro=micro):
                self.run_frames(Frame(account=selected), Frame(account=selected),
                                Frame(account=ACCOUNT, ib="buy", lh="buy", q="buy"),
                                selected_account=selected, micro=micro, micro_q24l=micro, lh_enabled=True)
                self.bot.enter.assert_not_called()
                self.route.reserve.assert_not_called()
                self.assertEqual(self.gate.account, selected)
                for source in self.bot.SignalScanner.call_args_list:
                    self.assertEqual(source.args[0]["position_guard"]["account"], selected)

    def test_selected_tradovate_all_routes_accept_unknown_pa_and_evaluation_names(self):
        for micro in (False, True):
            for account, kind in (("Operator label", "unknown"), ("PAAPEX123", "pa"), ("APEX456", "evaluation")):
                with self.subTest(micro=micro, account=account):
                    self.setUp()
                    active = Frame(account=account, account_type=kind, broker="Tradovate")
                    self.run_frames(replace(active, ib="sell"), replace(active, lh="buy"), replace(active, q="LONG"),
                                    replace(active, lh="sell", account="Other selected account"),
                                    dry=True, micro=micro, lh_enabled=True,
                                    selected_account=account, selected_broker="Tradovate")
                    self.assertEqual([event["source"] for event in self.recorded("test_signal")], [LH_PROFILE])
                    self.assertEqual([event["source"] for event in self.recorded("combined_test_signal")], ["q24l"])
                    self.assertEqual(self.gate.account, account)
                    self.assertTrue(self.scanners[LH_PROFILE].cfg["position_guard"]["tradovate_market_ticket"])

    def test_selected_tradovate_ib3c_runs_dynamic_stop_after_dispatch(self):
        selected = "Unclassified selected account"
        frame = Frame(account=selected, broker="Tradovate", account_type="unknown", ib="buy")
        with patch.object(self.bot, "PostEntryCheck") as check:
            self.run_frames(frame, selected_account=selected, selected_broker="Tradovate", dispatched=True,
                            scalping_strategy="ib3c")
        self.assertTrue(check.call_args.kwargs["dynamic_paper_stop"])
        self.assertTrue(check.call_args.kwargs["selected_tradovate"])

    def test_unified_entry_clicks_once_without_a_bot_managed_exit(self):
        selected = "Operator selected"
        signal = Frame(account=selected, broker="Tradovate", account_type="unknown", instagram="sell")
        with patch.object(self.bot, "PostEntryCheck") as check, patch(
                "tradovate_market_ticket.submit_tradovate_market") as ticket:
            self.run_frames(signal, signal, micro=True, selected_account=selected, selected_broker="Tradovate",
                            real_entry=True, scalping_strategy=INSTAGRAM_ENTRY_PROFILE, prepare_paper_chart=True)
        self.assertEqual(set(self.scanners), {INSTAGRAM_ENTRY_PROFILE})
        self.bot.pyautogui.click.assert_called_once_with(2, 2)
        self.assertEqual(len(self.recorded("click_result")), 1)
        check.assert_not_called()
        ticket.assert_not_called()

    def test_all_day_buttons_use_the_operator_preset_on_both_brokers(self):
        cases = ((PAPER, False, "buy"), (PAPER, True, "sell"),
                 ("Tradovate", False, "buy"), ("Tradovate", True, "sell"))
        for broker, micro, side in cases:
            with self.subTest(broker=broker, micro=micro, side=side):
                self.setUp()
                selected = "Operator selected"
                paper = broker == PAPER
                preset = "My Market Brackets"
                frame = Frame(account=selected, broker=broker, account_type="paper" if paper else "unknown",
                              ib=side, quote_preset=preset)
                with patch.object(self.bot, "PostEntryCheck") as check, patch(
                        "tradovate_market_ticket.submit_tradovate_market") as ticket:
                    check.return_value.paper_stop = None
                    self.run_frames(frame, micro=micro, all_day_ib3c=True, forward_selected_account=True,
                                    selected_account=selected, selected_broker=broker, real_entry=True,
                                    scalping_strategy="ib3c")
                ticket.assert_not_called()
                scope = self.bot.enter.call_args.args[0]["position_guard"]
                contract = f"{'M' if micro else ''}{CONTRACT}"
                self.assertEqual(scope["account"], selected)
                self.assertEqual(scope["chart_descriptions"], [f"Chart for CME_MINI:{contract}, 1 second"])
                self.assertEqual(self.bot.enter.call_args.args[1], side)
                self.assertEqual(bool(scope.get("tradovate_one_click")), not paper)
                self.assertTrue(scope["use_selected_quote_preset"])
                self.assertNotIn("expected_quote_preset", scope)
                self.assertEqual(self.gate.max_contracts, (8 if micro else 4) if paper else 1)
                self.assertFalse(check.call_args.kwargs["dynamic_paper_stop"])
                self.assertEqual(bool(check.call_args.kwargs.get("selected_tradovate")), not paper)
                self.assertFalse(check.call_args.kwargs.get("fill_relative_paper", False))
                self.assertIsNone(check.call_args.args[-1])
                start = self.recorded("ib3c_forward_start")[0]
                self.assertNotIn("target_ticks", start)
                self.assertEqual(start["protection_source"], "selected_quote_preset")
                self.assertEqual(self.recorded("click_result")[0]["entry_quote_preset"], preset)
                self.bot.pyautogui.click.assert_called_once_with(*(1, 1) if side == "buy" else (2, 2))

    def test_selected_one_click_rejects_missing_preset(self):
        for broker in (PAPER, "Tradovate"):
            with self.subTest(broker=broker):
                self.setUp()
                frame = Frame(account="Selected", broker=broker, account_type="paper" if broker == PAPER else "unknown",
                              ib="buy", quote_preset=None)
                self.run_frames(frame, all_day_ib3c=True, forward_selected_account=True, real_entry=True,
                                selected_account=frame.account, selected_broker=frame.broker, scalping_strategy="ib3c")
                self.bot.pyautogui.click.assert_not_called()
                self.assertEqual(self.recorded("click_result"), [])

    def test_standalone_ib3c_preserves_bracket_and_ignores_other_signals(self):
        for micro in (False, True):
            for broker, account_type in ((PAPER, "paper"), ("Tradovate", "unknown")):
                with self.subTest(micro=micro, broker=broker):
                    self.setUp()
                    frame = Frame(broker=broker, account_type=account_type, ib="buy", q="SHORT", brr="sell")
                    with patch.object(self.bot, "PostEntryCheck") as check:
                        check.return_value.paper_stop = None
                        self.run_frames(frame, micro=micro, selected_account=ACCOUNT, selected_broker=broker,
                                        dispatched=True, scalping_strategy="ib3c")
                    self.assertEqual(set(self.scanners), {"triangles"})
                    self.bot.enter.assert_called_once()
                    cfg, side = self.bot.enter.call_args.args
                    self.assertEqual(side, "buy")
                    scope = cfg["position_guard"]
                    self.assertEqual(scope["account"], ACCOUNT)
                    self.assertEqual(scope["expected_execution_contract"], "M" + CONTRACT if micro else CONTRACT)
                    check.assert_called_once()
                    self.assertEqual(check.call_args.args[-1], {"take_profit": 40, "stop_loss": 30})
                    self.assertTrue(check.call_args.kwargs["dynamic_paper_stop"])
                    if broker == PAPER:
                        self.assertEqual(scope["expected_quote_preset"], IB3C_PRESET)
                    else:
                        self.assertTrue(scope["tradovate_market_ticket"])
                        self.assertTrue(check.call_args.kwargs["selected_tradovate"])

    def test_all_day_nq_and_mnq_clear_old_reservation_and_send_both_directions(self):
        for micro, quantity in ((False, 4), (True, 8)):
            for side in ("buy", "sell"):
                with self.subTest(micro=micro, side=side):
                    self.setUp()
                    with patch.object(self.bot, "PostEntryCheck") as check:
                        self.run_frames(Frame(ib=side, quantity=quantity), micro=micro, pending=True, pending_at=1,
                                        selected_account=ACCOUNT, selected_broker=PAPER, real_entry=True,
                                        scalping_strategy="ib3c", all_day_ib3c=True)
                    self.assertEqual(self.recorded("combined_startup_position_reset"), [{"verified": True, "phase": "flat"}])
                    self.bot.enter.assert_called_once()
                    scope, dispatched_side = self.bot.enter.call_args.args
                    self.assertEqual(dispatched_side, side)
                    self.assertTrue(scope["position_guard"]["paper_only"])
                    self.assertEqual(scope["position_guard"]["expected_execution_contract"], "M" + CONTRACT if micro else CONTRACT)
                    self.assertEqual(check.call_args.args[2].quantity, quantity)
                    self.assertEqual(check.call_args.args[-1], {"take_profit": 40, "stop_loss": 30})
                    self.assertFalse(check.call_args.kwargs["dynamic_paper_stop"])
                    self.assertTrue(self.recorded("ib3c_forward_signal")[0]["eligible"])
                    self.assertEqual(self.recorded("click_result")[0]["entry_quantity"], quantity)
                    start = self.recorded("ib3c_forward_start")[0]
                    self.assertTrue(start["all_day"])
                    self.assertIsNone(start["window_end_utc_epoch"])

    def test_all_day_startup_preserves_a_recent_reservation(self):
        self.run_frames(Frame(ib="sell"), micro=True, pending=True, pending_at=999,
                        selected_account=ACCOUNT, selected_broker=PAPER, scalping_strategy="ib3c", all_day_ib3c=True)
        self.assertEqual(self.gate.phase, "pending")
        self.assertFalse(self.recorded("combined_startup_position_reset"))
        self.bot.enter.assert_not_called()

    def test_all_day_button_recovers_the_lock_before_switching_the_execution_chart(self):
        for micro in (False, True):
            with self.subTest(micro=micro):
                self.setUp()
                contract = "M" + CONTRACT if micro else CONTRACT
                wrong_contract = CONTRACT if micro else "NQ1!"
                with patch("paper_chart_setup.select_paper_contract", return_value="verified") as select:
                    self.run_frames(Frame(), Frame(ib="buy"), micro=micro, pending=True, pending_at=1,
                                    selected_account=ACCOUNT, selected_broker=PAPER, scalping_strategy="ib3c",
                                    all_day_ib3c=True, initial_contract=wrong_contract)
                self.assertEqual(select.call_args.args[1], contract)
                events = [call.args[0] for call in self.events]
                self.assertLess(events.index("combined_startup_position_reset"), events.index("paper_chart_setup"))
                self.bot.enter.assert_called_once()

    def test_all_day_reconciles_a_timed_out_order_and_accepts_a_fresh_signal(self):
        finished = Mock(paper_route_pause=None, outcome=None)
        finished.poll.return_value = True
        with patch.object(self.bot, "PostEntryCheck", return_value=finished):
            self.run_frames(Frame(ib="buy"), *([Frame()] * 45), Frame(ib="buy"),
                            *([Frame()] * 90), Frame(ib="sell"), Frame(position="open"),
                            selected_account=ACCOUNT, selected_broker=PAPER, real_entry=True,
                            scalping_strategy="ib3c", all_day_ib3c=True)
        self.assertEqual([event["side"] for event in self.recorded("order_unverified")], ["buy"])
        [released] = self.recorded("ib3c_entry_reservation_released")
        self.assertEqual((released["side"], released["verified_flat"]), ("buy", True))
        self.assertEqual([call.args[1] for call in self.bot.enter.call_args_list], ["buy", "sell"])

    def test_micro_refuses_full_size_contract_and_pa_and_uses_existing_ib3c_entry(self):
        self.run_frames(Frame(ib="buy", contract=CONTRACT),
                        Frame(ib="buy", account="PAAPEX123", broker="Tradovate", account_type="pa"),
                        Frame(), Frame(ib="sell"), micro=True)
        self.bot.enter.assert_called_once()
        self.assertEqual(self.bot.enter.call_args.args[1], "sell")
        self.assertEqual(self.recorded("click_attempt")[0]["source"], "ib3c")
        self.assertEqual(self.bot.RunJournal.call_args.args[0], "ib3c-mnq-paper")

    def test_micro_recovers_saved_flat_reservation_without_a_q24l_worker(self):
        self.run_frames(Frame(ib="sell"), micro=True, pending=True, pending_at=1)
        self.assertEqual(self.recorded("combined_startup_position_reset"), [{"verified": True, "phase": "flat"}])
        self.bot.enter.assert_called_once()

    def test_same_direction_reserves_q24l_only(self):
        self.run_frames(Frame(ib="buy", q="LONG"))
        self.route.reserve.assert_called_once()
        self.bot.enter.assert_not_called()
        [reserved] = self.recorded("combined_route_reserved")
        self.assertEqual((reserved["source"], reserved["side"]), ("q24l", "LONG"))

    def test_opposing_signals_are_both_dropped(self):
        self.run_frames(Frame(ib="sell", q="LONG"))
        self.route.consume.assert_called_once()
        self.route.reserve.assert_not_called()
        self.bot.enter.assert_not_called()
        [conflict] = self.recorded("combined_signal_conflict")
        self.assertEqual((conflict["ib3c_side"], conflict["side"]), ("sell", "LONG"))

    def test_q24l_runs_even_when_ib3c_pane_is_unavailable(self):
        self.run_frames(Frame(q="SHORT", ib_available=False))
        self.route.reserve.assert_called_once()
        self.bot.enter.assert_not_called()
        self.assertEqual(self.recorded("combined_route_reserved")[0]["side"], "SHORT")

    def test_ib3c_waits_for_new_independent_flat_reads_when_q24l_releases(self):
        self.run_frames(Frame(ib="buy", q_busy=True), Frame(ib="buy"), Frame(ib="buy"), Frame(ib="sell"))
        self.bot.enter.assert_called_once()
        self.assertEqual(self.bot.enter.call_args.args[1], "sell")
        [dispatch] = self.recorded("click_attempt")
        self.assertEqual((dispatch["source"], dispatch["side"]), ("ib3c", "sell"))

    def test_existing_ib3c_reservation_blocks_q24l_even_when_account_reads_flat(self):
        self.run_frames(Frame(q="LONG"), pending=True)
        self.route.consume.assert_called_once()
        self.route.reserve.assert_not_called()
        self.assertEqual(self.gate.phase, "pending")
        self.assertTrue(self.recorded("combined_signal_skipped"))

    def test_combined_startup_releases_old_reservation_then_accepts_fresh_q24l(self):
        self.run_frames(Frame(q="LONG"), pending=True, pending_at=1)
        self.assertEqual(self.recorded("combined_startup_position_reset"), [{"verified": True, "phase": "flat"}])
        self.route.reserve.assert_called_once()

    def test_combined_startup_preserves_recent_reservation(self):
        self.run_frames(Frame(q="LONG"), pending=True, pending_at=999)
        self.assertEqual(self.gate.phase, "pending")
        self.assertFalse(self.recorded("combined_startup_position_reset"))
        self.route.reserve.assert_not_called()

    def test_combined_startup_requests_one_source_repair_and_resumes_ib3c(self):
        reason = "Q24L SCALPING has no verified timestamped Pine Logs heartbeat"
        self.run_frames(Frame(q_source_ready=False), Frame(ib="sell", q_source_ready=False), source_reason=reason)
        self.route.request_focus_restore.assert_called_once_with()
        self.assertEqual(self.recorded("combined_startup_q24l_restore_requested"), [{"reason": reason}])
        self.bot.enter.assert_called_once()

    def test_positive_position_or_working_order_blocks_q24l(self):
        self.run_frames(Frame(q="LONG", position="open"), Frame(q="SHORT", orders=1))
        self.route.reserve.assert_not_called()
        self.assertEqual(self.route.consume.call_count, 2)
        self.assertEqual(len(self.recorded("combined_signal_skipped")), 2)

    def test_other_paper_account_pa_account_and_other_page_block_both_routes(self):
        self.run_frames(Frame(ib="buy", q="LONG", account="Other Paper"),
                        Frame(ib="buy", q="LONG", account="PAAPEX123", broker="Tradovate", account_type="pa"),
                        Frame(ib="buy", q="LONG", page_ok=False))
        self.assertEqual(self.route.consume.call_count, 3)
        self.route.reserve.assert_not_called()
        self.bot.enter.assert_not_called()

    def test_ib3c_can_run_with_q24l_source_unavailable_and_paper_flat(self):
        self.run_frames(Frame(ib="sell", q="LONG", q_source_ready=False))
        self.bot.enter.assert_called_once()
        self.assertEqual(self.bot.enter.call_args.args[1], "sell")
        self.route.reserve.assert_not_called()

    def test_unavailable_q24l_source_does_not_override_a_busy_slot(self):
        self.run_frames(Frame(ib="sell", q_source_ready=False, q_busy=True))
        self.bot.enter.assert_not_called()
        self.assertTrue(any("shared Paper slot unavailable" in row["reason"]
                            for row in self.recorded("signal_skipped")))

    def test_background_tab_and_missing_chart_wait_then_resume_same_run(self):
        self.run_frames(Frame(ib="buy", q="LONG", foreground=False), Frame(ib="buy", page_ok=False),
                        Frame(ib="buy", ib_available=False), Frame(), Frame(ib="sell"))
        self.route.reserve.assert_not_called()
        self.bot.enter.assert_called_once()
        self.assertEqual(self.bot.enter.call_args.args[1], "sell")

    def test_ib3c_post_entry_always_enables_dynamic_stop_in_combined_paper(self):
        with patch.object(self.bot, "PostEntryCheck") as check:
            check.return_value.paper_stop = None
            self.run_frames(Frame(ib="buy"), dispatched=True)
        check.assert_called_once()
        self.assertIs(check.call_args.kwargs["dynamic_paper_stop"], True)
        runtime_cfg = self.bot.RunJournal.call_args.args[2]
        self.assertIs(runtime_cfg["ib3c_dynamic_stop"], True)
        self.assertNotIn("ib3c_dynamic_stop_trial", runtime_cfg)

    def test_test_logs_both_routes_without_dispatch_or_reservation(self):
        self.run_frames(Frame(ib="sell"), Frame(q="LONG"), Frame(position="open"), dry=True)
        self.bot.enter.assert_not_called()
        self.route.reserve.assert_not_called()
        self.assertFalse(self.state_persisted)
        self.assertEqual(self.recorded("test_signal")[0]["source"], "ib3c")
        self.assertEqual(self.recorded("combined_test_signal")[0]["source"], "q24l")
        self.assertFalse(self.recorded("click_attempt"))

    def test_nq_paper_observation_accepts_all_three_sources_in_one_run(self):
        self.run_frames(Frame(ib="sell"), Frame(lh="buy"), Frame(q="LONG"), dry=True, lh_enabled=True)
        self.assertEqual([event["source"] for event in self.recorded("test_signal")], ["ib3c", LH_PROFILE])
        self.assertEqual([event["source"] for event in self.recorded("combined_test_signal")], ["q24l"])
        self.bot.enter.assert_not_called()
        self.route.reserve.assert_not_called()
        self.assertFalse(self.state_persisted)

    def test_mnq_paper_observation_accepts_all_three_sources_in_one_run(self):
        self.run_frames(Frame(ib="sell"), Frame(lh="buy"), Frame(q="LONG"), dry=True,
                        micro=True, micro_q24l=True, lh_enabled=True)
        self.assertEqual([event["source"] for event in self.recorded("test_signal")], ["ib3c", LH_PROFILE])
        self.assertEqual([event["source"] for event in self.recorded("combined_test_signal")], ["q24l"])
        self.bot.enter.assert_not_called()
        self.route.reserve.assert_not_called()
        self.assertFalse(self.state_persisted)

    def test_mnq_q24l_shares_arbitration_and_refuses_other_paper_modes(self):
        with self.assertRaisesRegex(ValueError, "MNQ"):
            self.bot.run(with_q24l_paper=True, with_q24l_mnq_paper=True)
        self.run_frames(Frame(ib="buy", lh="sell", q="LONG"), Frame(lh="buy", q="LONG"),
                        micro=True, micro_q24l=True, lh_enabled=True)
        self.bot.enter.assert_not_called()
        self.route.consume.assert_called_once()
        self.route.reserve.assert_called_once()
        self.assertEqual(self.recorded("combined_route_reserved")[0]["side"], "LONG")

    def test_lh_is_opt_in_and_requires_a_combined_mode(self):
        with self.assertRaisesRegex(ValueError, "combined"):
            self.bot.run(with_lh_paper=True)
        self.run_frames(Frame(lh="buy"), Frame(ib="sell"))
        self.assertEqual(set(self.scanners), {"triangles", BRR_PROFILE})
        self.bot.enter.assert_called_once()
        self.assertEqual(self.bot.enter.call_args.args[1], "sell")

    def test_brr_is_default_on_both_paper_contracts_and_uses_only_the_stop_route(self):
        for micro, side in ((False, "buy"), (True, "sell")):
            with self.subTest(micro=micro):
                self.setUp()
                self.run_frames(Frame(brr=side), micro=micro)
                self.bot.enter.assert_not_called()
                self.brr_route.start.assert_called_once()
                plan, verify, _ = self.brr_route.start.call_args.args
                self.assertEqual(plan.side, side)
                self.assertEqual(plan.ticker, f"CME_MINI:{'M' if micro else ''}{CONTRACT}")
                self.assertTrue(callable(verify))
                self.assertEqual(self.recorded("brr_stop_attempt")[0]["trigger_price"], "25000")
                self.assertFalse(self.recorded("click_attempt"))

    def test_brr_respects_cross_strategy_conflicts_and_q24l_priority(self):
        self.run_frames(Frame(brr="sell", lh="buy", q="LONG"), Frame(brr="buy", q="LONG"),
                        Frame(brr="sell", position="open"), lh_enabled=True)
        self.brr_route.start.assert_not_called()
        self.bot.enter.assert_not_called()
        self.route.reserve.assert_called_once()
        self.assertEqual(len(self.recorded("combined_signal_conflict")), 1)

    def test_brr_test_reports_structural_plan_without_dispatch(self):
        self.run_frames(Frame(brr="buy"), dry=True)
        self.brr_route.start.assert_not_called()
        self.bot.enter.assert_not_called()
        event, = self.recorded("test_signal")
        self.assertEqual((event["source"], event["stop_price"], event["target_price"]),
                         (BRR_PROFILE, "24998", "25004"))

    def test_selected_scalping_adds_v61_ob_to_the_shared_slot_for_both_contracts(self):
        for micro, side in ((False, "buy"), (True, "sell")):
            with self.subTest(micro=micro):
                self.setUp()
                self.run_frames(Frame(ib=side), Frame(ob=side, ib="sell" if side == "buy" else "buy"),
                                micro=micro, selected_broker=PAPER, selected_account=ACCOUNT)
                self.bot.enter.assert_not_called()
                self.ob_route.start_signal.assert_called_once()
                packet, view, _journal = self.ob_route.start_signal.call_args.args
                self.assertEqual((packet.side, view.execution_contract), (side, "M" + CONTRACT if micro else CONTRACT))
                self.assertEqual(set(self.scanners), {LH_PROFILE, BRR_PROFILE, OB_PROFILE})

    def test_all_seven_group_ignores_ib3c_signals_on_both_contracts(self):
        for micro in (False, True):
            for strategy in ("all-seven", "all-eight"):
                with self.subTest(micro=micro, strategy=strategy):
                    self.setUp()
                    self.run_frames(Frame(ib="sell"), Frame(q="LONG", ib="sell"),
                                    Frame(video=(("ict", "buy"),), ib="sell"),
                                    micro=micro, dry=True, selected_account=ACCOUNT,
                                    selected_broker=PAPER, scalping_strategy=strategy)
                    self.assertEqual(set(self.scanners), {LH_PROFILE, OB_PROFILE, BRR_PROFILE, *VIDEO_PROFILES})
                    self.assertEqual([event["source"] for event in self.recorded("test_signal")], ["ict"])
                    self.assertEqual([event["source"] for event in self.recorded("combined_test_signal")], ["q24l"])
                    self.assertFalse(self.recorded("combined_signal_conflict"))
                    self.assertFalse(self.bot.RunJournal.call_args.args[2]["ib3c_dynamic_stop"])

    def test_a_conflicting_london_observation_does_not_block_an_lh_signal(self):
        observation = {"side": "sell", "reference_price": "26500.00"}
        samples = iter([observation])
        with patch("london_observer.LondonObserver.observe", side_effect=lambda *args: next(samples, None)):
            self.run_frames(Frame(lh="buy"), dry=True, selected_account=ACCOUNT, selected_broker=PAPER,
                            scalping_strategy=self.bot.LONDON_OBSERVATION)
        self.assertEqual(self.recorded("london_signal_observed"), [observation])
        self.assertEqual([event["source"] for event in self.recorded("test_signal")], [LH_PROFILE])
        self.assertFalse(self.recorded("combined_signal_conflict"))

    def test_ob_participates_in_conflicts_and_respects_shared_open_position(self):
        self.run_frames(Frame(ob="sell", lh="buy", q="LONG"), Frame(ob="buy", position="open"),
                        lh_enabled=True)
        self.bot.enter.assert_not_called()
        self.ob_route.start_signal.assert_not_called()
        self.route.reserve.assert_not_called()
        self.assertEqual(len(self.recorded("combined_signal_conflict")), 1)

    def test_lh_owned_limit_blocks_q24l_and_market_dispatches(self):
        self.run_frames(Frame(lh="buy"), Frame(lh_busy=True, ib="sell"),
                        Frame(lh_busy=True, q="LONG"), lh_enabled=True)
        self.lh_route.start_signal.assert_called_once()
        self.assertEqual(self.lh_route.poll.call_count, 2)
        self.bot.enter.assert_not_called()
        self.route.reserve.assert_not_called()

    def test_lh_loses_same_direction_tie_to_ib3c(self):
        self.run_frames(Frame(ib="buy", lh="buy"), lh_enabled=True, real_entry=True)
        self.bot.pyautogui.click.assert_called_once_with(1, 1)
        self.assertEqual(self.bot.enter.call_args.args[0]["active_signal_profile"], "triangles")
        self.assertEqual(self.recorded("click_attempt")[0]["source"], "ib3c")
        self.scanners[LH_PROFILE].verify_selected.assert_not_called()

    def test_scalping_still_dispatches_when_chart_one_is_unavailable(self):
        self.run_frames(Frame(ib="sell", lh="buy", lh_available=False),
                        lh_enabled=True, micro=True, real_entry=True)
        self.bot.pyautogui.click.assert_called_once_with(2, 2)
        self.assertEqual(self.recorded("click_attempt")[0]["source"], "ib3c")
        self.scanners[LH_PROFILE].verify_selected.assert_not_called()

    def test_lh_opposite_signal_suppresses_ib3c_and_q24l_in_same_scan(self):
        self.run_frames(Frame(ib="sell", lh="buy", q="LONG"), lh_enabled=True, real_entry=True)
        self.bot.enter.assert_not_called()
        self.bot.pyautogui.click.assert_not_called()
        self.route.reserve.assert_not_called()
        self.route.consume.assert_called_once()

    def test_same_direction_lh_and_q24l_prioritizes_existing_limit_route(self):
        self.run_frames(Frame(lh="buy", q="LONG"), lh_enabled=True)
        self.bot.enter.assert_not_called()
        self.route.reserve.assert_called_once()
        self.assertEqual(self.recorded("combined_route_reserved")[0]["side"], "LONG")

    def test_opposing_lh_and_q24l_signals_are_both_dropped(self):
        self.run_frames(Frame(lh="buy", q="SHORT"), lh_enabled=True)
        self.bot.enter.assert_not_called()
        self.route.reserve.assert_not_called()
        self.route.consume.assert_called_once()
        self.assertEqual(self.recorded("combined_signal_conflict")[0]["side"], "SHORT")

    def test_lh_requires_correct_paper_scope_and_bound_signal_source(self):
        self.run_frames(Frame(lh="buy", lh_available=False),
                        Frame(lh="buy", contract="MNQZ2026"),
                        Frame(lh="buy", account="PAAPEX123", broker="Tradovate", account_type="pa"),
                        lh_enabled=True)
        self.lh_route.start_signal.assert_not_called()
        self.bot.enter.assert_not_called()

    def test_lh_final_dispatch_rechecks_source_and_paper_account(self):
        self.run_frames(Frame(lh="buy", lh_verifications=(False, True)), lh_enabled=True)
        validate = self.lh_route.start_signal.call_args.kwargs["signal_check"]
        view = self.monitor.latest
        reader = Mock()
        reader.read.return_value = replace(view, signal_chart_bounds={})
        self.assertFalse(validate(reader))
        reader.read.return_value = replace(view, account="Other Paper account")
        self.assertFalse(validate(reader))
        reader.read.return_value = view
        self.assertFalse(validate(reader))
        self.assertTrue(validate(reader))
        self.scanners[LH_PROFILE].verify_selected.assert_called_with(
            unittest.mock.ANY, bounds=LH_BOUNDS, event_max_age=6)
        self.bot.enter.assert_not_called()

    def test_lh_dry_run_reports_signal_without_dispatched_order(self):
        self.run_frames(Frame(lh="buy"), dry=True, lh_enabled=True, real_entry=True)
        self.bot.enter.assert_not_called()
        self.bot.pyautogui.click.assert_not_called()
        self.route.reserve.assert_not_called()
        self.assertFalse(self.state_persisted)
        [signal] = self.recorded("test_signal")
        self.assertEqual((signal["source"], signal["side"]), (LH_PROFILE, "buy"))

    def test_selected_paper_records_lh_limit_mode(self):
        self.run_frames(Frame(lh="buy"), selected_account=ACCOUNT, selected_broker=PAPER,
                        scalping_strategy="all-seven")
        self.assertEqual(self.recorded("lh_limit_route_ready")[0]["maximum_adverse_points"], "1.00")
        self.assertEqual(self.recorded("lh_limit_route_ready")[0]["window_seconds"], 6)
        self.bot.enter.assert_not_called()

    def test_ob_owned_limit_blocks_q24l_and_market_entries_even_while_account_reads_flat(self):
        self.run_frames(Frame(ob="sell"), Frame(ob_busy=True, lh="buy", q="LONG"),
                        Frame(ob_busy=True, ob="sell", q="SHORT"),
                        selected_account=ACCOUNT, selected_broker=PAPER)
        self.ob_route.start_signal.assert_called_once()
        self.assertEqual(self.ob_route.poll.call_count, 2)
        self.bot.enter.assert_not_called()
        self.route.reserve.assert_not_called()

    def test_ob_skipped_limit_does_not_fall_back_to_market_and_lh_can_still_enter(self):
        self.run_frames(Frame(ob="sell"), Frame(lh="buy"),
                        selected_account=ACCOUNT, selected_broker=PAPER, real_entry=True)
        self.ob_route.start_signal.assert_called_once()
        self.lh_route.start_signal.assert_called_once()
        self.bot.enter.assert_not_called()
