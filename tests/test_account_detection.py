"""Account classification and auto-binding; no real UI or broker calls."""
import copy
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from position_guard import (AccountView, EMPTY, EntryDispatchBlocked, PositionGate, WindowsAccountReader,
                            account_type, account_allowed, approved_brokers,
                            configuration_errors, parse_account_label, select_account_label,
                            parse_view, masked_account, account_status, tradovate_demo_view)
import test_ticket_guard as ticket_tests


def auto_config():
    return {'position_guard': {'account_detection': 'auto', 'window_title': 'test',
            'page_url': 'https://www.tradingview.com/chart/test/'}}


def demo_config(account="dedicated-demo-test"):
    cfg = auto_config()
    cfg["position_guard"].update(tradovate_demo_only=True, tradovate_demo_account=account)
    return cfg


def active_config():
    cfg = auto_config()
    cfg["position_guard"].update(account_detection="active", expected_execution_contract="MNQZ2026",
                                 chart_description="Chart for CME_MINI:MNQZ2026, 1 second")
    return cfg


class AccountClassificationTests(unittest.TestCase):
    def test_paper_uses_the_connected_broker_not_the_account_name(self):
        for name in ('Main account', 'PA-APEX-12345-01', 'APEX99999'):
            self.assertEqual(account_type(name, 'Paper Trading'), 'paper')
        self.assertEqual(account_type('Paper Trading', 'Tradovate'), 'unknown')

    def test_apex_canonical_and_compact_display_formats(self):
        for name, expected in [('APEX-12345-01','evaluation'), ('APEX1234501','evaluation'),
                               ('PA-APEX-12345-01','pa'), ('PAAPEX1234501','pa')]:
            self.assertEqual(account_type(name, 'Tradovate'), expected)

    def test_unsupported_brokers_and_partial_or_similar_names_stay_unknown(self):
        for name in ('', 'PA', 'Simulation', 'Demo123', '123456', 'APEX', 'APEXfoo',
                     'APEX123PA', 'xAPEX123', 'APEX123x', 'APEX-123-01-extra',
                     'PA-APEX-123-01-other', ' APEX123', 'APEX123 '):
            with self.subTest(name=name):
                self.assertEqual(account_type(name, 'Tradovate'), 'unknown')
        for name in ('APEX12345', 'PA-APEX-12345-01'):
            self.assertEqual(account_type(name, 'Other Broker'), 'unknown')

    def test_explicit_alias_metadata_and_conflicts(self):
        cfg=auto_config()
        cfg['position_guard']['accounts']=[{'account':'custom-name','broker':'Tradovate','account_type':'pa'}]
        self.assertEqual(account_type('custom-name','Tradovate',cfg),'pa')
        cfg['position_guard']['accounts'].append({'account':'custom-name','broker':'Tradovate','account_type':'evaluation'})
        self.assertEqual(account_type('custom-name','Tradovate',cfg),'unknown')
        cfg['position_guard']['accounts']=[{'account':'APEX12345','broker':'Tradovate','account_type':'pa'}]
        self.assertEqual(account_type('APEX12345','Tradovate',cfg),'unknown')

    def test_auto_accepts_recognized_new_accounts_without_an_id_allowlist(self):
        cfg=auto_config()
        for name,broker in [('New paper account','Paper Trading'),('APEX12345','Tradovate'),('PA-APEX-12345-01','Tradovate')]:
            self.assertTrue(account_allowed(name,broker,cfg))
        self.assertFalse(account_allowed('Live123','Tradovate',cfg))
        self.assertEqual(approved_brokers(cfg),{'Paper Trading','Tradovate'})

    def test_active_uses_unique_selected_header_without_classifying_names(self):
        cfg = active_config()
        cfg["position_guard"]["accounts"] = [{"account": "Unrecognized broker account", "broker": "Other Broker"}]
        self.assertEqual(configuration_errors(cfg), [])
        self.assertEqual(approved_brokers(cfg), {"Paper Trading", "Tradovate"})
        for account, broker in (("paper trial", "Paper Trading"), ("custom account", "Tradovate"),
                                ("APEX12345", "Tradovate"), ("PAAPEX12345", "Tradovate")):
            self.assertEqual(select_account_label(["Unrelated menu name", f"{account} 10,000.00 USD"], broker, cfg),
                             (1, account))
        for labels, broker in ((["custom account 10,000.00 USD", "duplicate 20,000.00 USD"], "Tradovate"),
                               (["custom account"], "Tradovate"),
                               (["custom account 10,000.00 USD"], "Other Broker")):
            self.assertIsNone(select_account_label(labels, broker, cfg)[0])
        self.assertFalse(account_allowed(" ", "Tradovate", cfg))
        cfg["position_guard"]["expected_execution_contract"] = "MNQ1!"
        self.assertTrue(configuration_errors(cfg))

    def test_paper_single_entry_scope_rejects_even_approved_live_accounts(self):
        cfg = auto_config()
        cfg['position_guard'].update(paper_only=True, accounts=[
            {'account': 'APEX12345', 'broker': 'Tradovate'},
            {'account': 'paper-account', 'broker': 'Paper Trading'},
        ])
        for mode in ('auto', 'configured', 'active'):
            cfg['position_guard']['account_detection'] = mode
            self.assertTrue(account_allowed('paper-account', 'Paper Trading', cfg))
            self.assertFalse(account_allowed('APEX12345', 'Tradovate', cfg))
            self.assertEqual(approved_brokers(cfg), {'Paper Trading'})

    def test_tradovate_demo_binding_rejects_paper_apex_and_real_accounts(self):
        cfg = demo_config()
        self.assertEqual(approved_brokers(cfg), {"Tradovate"})
        self.assertTrue(account_allowed("dedicated-demo-test", "Tradovate", cfg))
        self.assertFalse(account_allowed("dedicated-demo-test", "Paper Trading", cfg))
        self.assertFalse(account_allowed("different-demo", "Tradovate", cfg))
        for account in ("APEX12345", "PAAPEX12345", "PA-APEX-12345-01", "", None):
            rejected = demo_config(account)
            self.assertFalse(account_allowed(account, "Tradovate", rejected))
            self.assertTrue(configuration_errors(rejected))
        cfg["position_guard"]["accounts"] = [{"account": "dedicated-demo-test", "broker": "Tradovate",
                                              "account_type": "live"}]
        self.assertFalse(account_allowed("dedicated-demo-test", "Tradovate", cfg))

    def test_explicit_demo_scope_is_not_widened_by_active_mode(self):
        cfg = demo_config()
        cfg["position_guard"]["account_detection"] = "active"
        self.assertTrue(account_allowed("dedicated-demo-test", "Tradovate", cfg))
        self.assertFalse(account_allowed("custom other account", "Tradovate", cfg))
        self.assertFalse(account_allowed("dedicated-demo-test", "Paper Trading", cfg))

    def test_demo_flat_read_requires_both_native_proofs_and_stable_bound_page(self):
        cfg = demo_config()
        data = dict(account="dedicated-demo-test", broker="Tradovate", page_ok=True,
                    positions_selected=True, table_readable=True, position_count=0,
                    empty_text=EMPTY, position_rows=[], working_orders=0, entry_surface_clear=True,
                    broker_environment="DEMO", broker_account_origin="INDEPENDENT_DEMO")
        view = parse_view(data, 100, cfg)
        self.assertTrue(tradovate_demo_view(view, cfg))
        self.assertEqual((view.position, view.account_type), ("flat", "tradovate_demo"))
        for changes in ({"broker_environment": None}, {"broker_environment": "LIVE"},
                        {"broker_account_origin": None}, {"broker_account_origin": "PROP_SIM"},
                        {"tab_stable": False}, {"page_ok": False}, {"account": "different-demo"}):
            with self.subTest(changes=changes):
                invalid = parse_view(dict(data, **changes), 100, cfg)
                self.assertFalse(tradovate_demo_view(invalid, cfg))
                self.assertEqual(invalid.position, "unknown")
                self.assertFalse(invalid.entry_surface_clear)

    def test_default_policy_still_requires_configured_exact_identity(self):
        cfg={'position_guard':{'accounts':[{'account':'legacy-name','broker':'Tradovate'}]}}
        self.assertTrue(account_allowed('legacy-name','Tradovate',cfg))
        self.assertFalse(account_allowed('APEX12345','Tradovate',cfg))
        self.assertFalse(account_allowed('new','Paper Trading',cfg))

    def test_invalid_modes_fail_closed_and_auto_needs_no_placeholder_accounts(self):
        self.assertEqual(configuration_errors(auto_config()),[])
        cfg=auto_config();cfg['position_guard']['account_detection']='anything'
        self.assertTrue(configuration_errors(cfg))
        self.assertFalse(account_allowed('APEX12345','Tradovate',cfg))

    def test_parse_selected_header_with_spaces_hidden_and_negative_balance(self):
        for label,expected in [('Main account 10,000.00 USD','Main account'),
                               ('APEX12345 -100.00 USD','APEX12345'),
                               ('PA-APEX-12345-01 \u2212100.00 USD','PA-APEX-12345-01'),
                               ('Main account \u2022\u2022\u2022\u2022 USD','Main account')]:
            self.assertEqual(parse_account_label(label),expected)
        for label in ('Hide values','APEX12345','Equity','APEX12345 1,2.00 USD'):
            self.assertIsNone(parse_account_label(label))

    def test_one_selected_header_is_not_confused_with_old_accounts_in_a_menu(self):
        cfg=auto_config()
        cfg['position_guard']['accounts']=[{'account':'APEX11111','broker':'Tradovate'}]
        self.assertEqual(select_account_label(['APEX11111','PAAPEX22222 51,000.00 USD','Hide values'],
                                             'Tradovate',cfg),(1,'PAAPEX22222'))
        self.assertEqual(select_account_label(['APEX11111'],'Tradovate',cfg),(None,''))
        self.assertEqual(select_account_label(['Live22222 51,000.00 USD','APEX11111'],
                                             'Tradovate',cfg),(None,'Live22222'))

    def test_ambiguous_headers_are_rejected_even_if_one_is_approved(self):
        labels=['APEX12345 50,000.00 USD','Live22222 10,000.00 USD']
        self.assertEqual(select_account_label(labels,'Tradovate',auto_config()),(None,''))
        self.assertEqual(select_account_label([labels[0],labels[0]],'Tradovate',auto_config()),(None,''))

    def test_default_exact_name_controls_remain_compatible(self):
        cfg={'position_guard':{'accounts':[{'account':'old','broker':'Paper Trading'}]}}
        self.assertEqual(select_account_label(['Hide values','old'],'Paper Trading',cfg),(1,'old'))

    def test_view_reports_type_and_console_masks_identifier(self):
        payload=dict(account='PA-APEX-12345-01',broker='Tradovate',page_ok=True,foreground=True,
                     positions_selected=True,table_readable=True,position_count=0,
                     empty_text=EMPTY,position_rows=[],working_orders=0,quantity=1)
        view=parse_view(payload,100,auto_config())
        self.assertEqual((view.position,view.account_type),('flat','pa'))
        status=account_status(view)
        self.assertIn('type=PA',status)
        self.assertNotIn(payload['account'],status)
        for account in ('a','1234','APEX12345'):
            self.assertNotIn(account,masked_account(account))


class AutomaticGateTests(unittest.TestCase):
    def setUp(self):
        self.cfg=auto_config();self.now=100.;self.monitor=Mock()
        self.gate=PositionGate(self.cfg,self.monitor,None,clock=lambda:self.now)

    def view(self,account='APEX12345',broker='Tradovate',**changes):
        self.now+=.15
        return replace(AccountView(self.now,account,broker,'flat',1,0,True,True,'fixture',
                                   (10,20),(30,20),True,entry_observed_at=self.now),**changes)

    def arm(self,account='APEX12345',broker='Tradovate'):
        self.assertFalse(self.gate.observe(self.view(account,broker)))
        self.assertTrue(self.gate.observe(self.view(account,broker)))

    def test_auto_binds_current_identity_once_and_switching_needs_restart(self):
        self.arm()
        self.assertFalse(self.gate.observe(self.view('PAAPEX67890')))
        self.assertEqual(self.gate.account,'APEX12345')
        new=PositionGate(self.cfg,self.monitor,None,clock=lambda:self.now)
        new.observe(self.view('PAAPEX67890'))
        self.assertEqual(new.account,'PAAPEX67890')

    def test_auto_does_not_pin_a_legacy_configured_single_account(self):
        self.cfg['position_guard'].update(account='old',broker='Paper Trading')
        gate=PositionGate(self.cfg,self.monitor,None,clock=lambda:self.now)
        gate.observe(self.view())
        self.assertEqual((gate.account,gate.broker),('APEX12345','Tradovate'))

    def test_unknown_accounts_cannot_bind(self):
        for name in ('Live12345','Demo12345','not-apex'):
            self.assertFalse(self.gate.observe(self.view(name)))
        self.assertIsNone(self.gate.account)

    def active_view(self, **changes):
        return self.view(**{"account": "selected custom account", "account_type": "unknown",
                            "execution_contract": "MNQZ2026", "chart_bounds": (0, 0, 640, 480), **changes})

    def test_active_pins_verified_view_and_keeps_position_orders_and_contract_guards(self):
        cfg = active_config()
        cfg["position_guard"].update(account="stale configured account", broker="Paper Trading")
        gate = PositionGate(cfg, self.monitor, None, clock=lambda: self.now)
        self.assertFalse(gate.observe(self.active_view(account="stale read", position="unknown")))
        self.assertFalse(gate.observe(self.active_view(account="background read", foreground=False)))
        self.assertIsNone(gate.account)
        self.assertFalse(gate.observe(self.active_view()))
        self.assertTrue(gate.observe(self.active_view()))
        for changes in ({"account": "different selected account"}, {"broker": "Paper Trading"},
                        {"execution_contract": "NQZ2026"}, {"execution_contract": None},
                        {"position": "open"}, {"working_orders": 1}, {"working_orders": None},
                        {"quantity": 2}, {"page_ok": False}):
            with self.subTest(changes=changes):
                self.assertFalse(gate.observe(self.active_view(**changes)))
                self.assertEqual((gate.account, gate.broker), ("selected custom account", "Tradovate"))

    def test_active_requires_account_contract_order_and_signal_recheck_at_dispatch(self):
        bounds = {"lh-1-5-15": (1, 2, 300, 400)}
        for changes, check_signal, expected in (
            ({"account": "selected elsewhere"}, True, "active account"),
            ({"execution_contract": "NQZ2026"}, True, "execution chart"),
            ({"working_orders": 1}, True, "active account"),
            ({"signal_chart_bounds": {}}, True, "signal chart"),
            ({}, False, "signal changed or expired"),
            ({}, True, None),
        ):
            with self.subTest(changes=changes, check_signal=check_signal):
                gate = PositionGate(active_config(), self.monitor, None, clock=lambda: self.now)
                check = Mock(side_effect=(True, check_signal))
                for _ in range(2):
                    gate.observe(self.active_view(signal_chart_bounds=bounds))
                self.monitor.fresh.side_effect = lambda: self.active_view(signal_chart_bounds=bounds)
                self.assertTrue(gate.claim("lh-1-5-15", bounds["lh-1-5-15"], before_reserve=check))
                self.monitor.fresh.side_effect = lambda: self.active_view(**{"signal_chart_bounds": bounds, **changes})
                if expected:
                    with self.assertRaisesRegex(EntryDispatchBlocked, expected):
                        gate.mark_order_dispatch()
                    self.assertIsNone(gate.dispatched_at)
                    self.assertEqual(gate.phase, "flat")
                else:
                    gate.mark_order_dispatch()
                    self.assertIsNotNone(gate.dispatched_at)
                    self.assertEqual(check.call_count, 2)

    def test_active_paper_welcome_cannot_clear_a_preexisting_reservation(self):
        gate = PositionGate(active_config(), self.monitor, None, clock=lambda: self.now)
        gate.account, gate.broker, gate.phase = "selected custom account", "Paper Trading", "pending"
        self.monitor.fresh.side_effect = lambda: self.active_view(broker="Paper Trading", paper_empty_welcome=True)
        self.assertFalse(gate.observe(self.monitor.fresh()))
        with self.assertRaisesRegex(RuntimeError, "Cannot reset"):
            gate.reset()
        self.assertEqual(gate.phase, "pending")

    def test_independent_demo_is_reconfirmed_between_claim_and_dispatch(self):
        cfg = demo_config()
        gate = PositionGate(cfg, self.monitor, None, clock=lambda: self.now)

        def current(**changes):
            return self.view("dedicated-demo-test", broker_environment="DEMO",
                             broker_account_origin="INDEPENDENT_DEMO", execution_contract="NQZ2026", **changes)

        missing_proof = replace(current(), broker_account_origin=None)
        self.assertFalse(gate.observe(missing_proof))
        self.assertIsNone(gate.account)
        self.assertFalse(gate.observe(current()))
        self.assertTrue(gate.observe(current()))
        self.monitor.fresh.side_effect = current
        self.assertTrue(gate.claim())
        self.monitor.fresh.side_effect = lambda: replace(current(), broker_environment="LIVE")
        with self.assertRaisesRegex(RuntimeError, "could not be reconfirmed"):
            gate.mark_order_dispatch()
        self.assertIsNone(gate.dispatched_at)
        self.assertEqual(gate.phase, "flat")

        self.assertFalse(gate.observe(current()))
        self.assertTrue(gate.observe(current()))
        self.monitor.fresh.side_effect = current
        self.assertTrue(gate.claim())
        gate.mark_order_dispatch()
        self.assertIsNotNone(gate.dispatched_at)

    def test_type_detection_never_overrides_position_order_quantity_or_page_checks(self):
        for changes in ({'position':'open'},{'position':'unknown'},{'working_orders':1},
                        {'working_orders':None},{'quantity':2},{'page_ok':False},
                        {'entry_surface_clear':False}):
            self.gate=PositionGate(self.cfg,self.monitor,None,clock=lambda:self.now)
            self.arm('PAAPEX12345')
            self.assertFalse(self.gate.observe(self.view('PAAPEX12345',**changes)))

    def test_reset_classifies_new_account_but_requires_three_independent_flat_reads(self):
        for account,broker in [('Main paper','Paper Trading'),('APEX12345','Tradovate'),('PAAPEX12345','Tradovate')]:
            self.gate=PositionGate(self.cfg,self.monitor,None,dry=True,clock=lambda:self.now)
            self.monitor.fresh.reset_mock()
            self.monitor.fresh.side_effect=lambda:self.view(account,broker)
            self.gate.reset()
            self.assertEqual(self.gate.account,account)
            self.assertEqual(self.monitor.fresh.call_count,3)
            self.assertEqual(self.gate.flat_reads,0)

    def test_old_reservation_stays_bound_to_its_original_account(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'state.json'
            path.write_text(json.dumps({'phase':'pending','account':'APEX12345','broker':'Tradovate'}))
            before=path.read_bytes()
            gate=PositionGate(self.cfg,self.monitor,path,clock=lambda:self.now)
            self.monitor.fresh.side_effect=lambda:self.view('PAAPEX67890')
            with self.assertRaises(RuntimeError) as error:
                gate.reset()
            self.assertNotIn('APEX12345',str(error.exception))
            self.assertNotIn('PAAPEX67890',str(error.exception))
            self.assertEqual(path.read_bytes(),before)


class NativeAccountSelectionTests(unittest.TestCase):
    def reader(self, cfg=None):
        def node(name,kind='ButtonControl'):
            return SimpleNamespace(Name=name,ControlTypeName=kind,IsOffscreen=False,
                BoundingRectangle=SimpleNamespace(left=0,top=0,right=500,bottom=100))
        self.header=node('APEX12345 50,000.00 USD')
        positions=node('Positions','TabItemControl')
        positions.GetSelectionItemPattern=lambda:SimpleNamespace(IsSelected=True)
        orders=node('Orders','TabItemControl')
        table=node('','TableControl')
        reader=WindowsAccountReader(cfg or auto_config())
        reader.window=SimpleNamespace(NativeWindowHandle=42)
        reader.manager=node('Account manager','GroupControl')
        reader.broker_control=node('Tradovate')
        reader.address=SimpleNamespace(GetValuePattern=lambda:SimpleNamespace(Value=reader.binding['page_url']))
        reader.auto=SimpleNamespace(GetForegroundWindow=lambda:42)
        reader._walk=lambda root,**kwargs:iter([self.header,positions,orders,table] if root is reader.manager else [])
        reader._table_data=Mock(return_value=dict(empty_text=EMPTY,position_rows=[],table_readable=True))
        reader._entry_data=Mock(return_value=dict(quantity=1,buy_point=(10,20),sell_point=(30,20),entry_surface_clear=True))
        return reader

    def test_reader_discovers_unlisted_selected_apex_account(self):
        reader=self.reader()
        result=reader.read()
        self.assertEqual((result.account,result.account_type,result.position),('APEX12345','evaluation','flat'))

    def test_active_reader_accepts_unclassified_account_and_refuses_missing_orders_tab(self):
        reader = self.reader(active_config())
        self.header.Name = "selected custom account 50,000.00 USD"
        view = reader.read()
        self.assertEqual((view.account, view.account_type, view.position, view.working_orders),
                         ("selected custom account", "unknown", "flat", 0))
        walk = reader._walk
        reader._walk = lambda root, **kwargs: (node for node in walk(root, **kwargs) if node.Name != "Orders")
        view = reader.read()
        self.assertEqual(view.position, "unknown")
        self.assertIsNone(view.working_orders)
        self.assertIn("one Orders tab", view.reason)

    def test_active_paper_welcome_needs_unique_header_foreground_and_zero_native_metrics(self):
        for fault in (None, "nonzero margin", "ambiguous account", "background", "not Paper", "missing Buy"):
            with self.subTest(fault=fault):
                reader = self.reader(active_config())
                reader.broker_control.Name = "Tradovate" if fault == "not Paper" else "Paper Trading"
                if fault == "background":
                    reader.auto.GetForegroundWindow = lambda: 43

                def node(name, kind="TextControl"):
                    return SimpleNamespace(Name=name, ControlTypeName=kind, IsOffscreen=False,
                                           BoundingRectangle=self.header.BoundingRectangle)

                title = node("Make a trade to get started")
                welcome = [title, node("Buy or sell — choose your pill."), node("Sell", "ButtonControl")]
                if fault != "missing Buy":
                    welcome.append(node("Buy", "ButtonControl"))
                panel = node("", "GroupControl")
                panel.GetChildren = lambda: welcome
                title.GetParentControl = lambda: panel
                metrics = [node(name) for name in ("Realized PnL", "Unrealized PnL", "Account margin")]
                headers = [self.header]
                if fault == "ambiguous account":
                    headers.append(node("Different Paper 51,000.00 USD", "ButtonControl"))
                reader._walk = lambda root, **_: iter(
                    [*headers, *welcome, *metrics] if root is reader.manager else welcome if root is panel else [])
                reader._realized_value = lambda metric, *_: "1" if fault == "nonzero margin" and metric.Name == "Account margin" else "0"
                view = reader.read()
                if fault is None:
                    self.assertEqual((view.position, view.working_orders, view.paper_empty_welcome),
                                     ("flat", 0, True))
                else:
                    self.assertEqual((view.position, view.working_orders, view.paper_empty_welcome),
                                     ("unknown", None, False))

    def test_switch_during_read_fails_closed(self):
        reader=self.reader()
        def entry():
            self.header.Name='PAAPEX67890 51,000.00 USD'
            return dict(quantity=1)
        reader._entry_data.side_effect=entry
        result=reader.read()
        self.assertEqual(result.position,'unknown')
        self.assertFalse(result.entry_surface_clear)

    def test_balance_change_is_not_an_account_switch(self):
        reader=self.reader()
        def entry():
            self.header.Name='APEX12345 50,010.00 USD'
            return dict(quantity=1,entry_surface_clear=True)
        reader._entry_data.side_effect=entry
        self.assertEqual(reader.read().position,'flat')


class IndicatorCommandTests(unittest.TestCase):
    pixel=ticket_tests.TicketGuardTests.pixel
    click=ticket_tests.TicketGuardTests.click

    def setUp(self):
        ticket_tests.TicketGuardTests.setUp(self)

    def test_all_three_run_commands_forward_reset_and_select_the_requested_profile(self):
        with tempfile.TemporaryDirectory() as folder:
            self.bot.OB_CFG_FILE=str(Path(folder)/'ob.json')
            Path(self.bot.OB_CFG_FILE).write_text('{}')
            selected=[]
            self.bot.run=Mock(side_effect=lambda **kwargs:selected.append((self.bot.INDICATOR,kwargs)))
            for profile in ('triangles','ob-circles','both'):
                self.bot.main(['run','--indicator',profile,'--reset-position-lock'])
            self.assertEqual(selected,[(profile,dict(strategy_tag=None,reset_on_start=True))
                                       for profile in ('triangles','ob-circles','both')])
            self.bot.pyautogui.click.assert_not_called()
