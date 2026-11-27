"""Native capped LH entry with fill-relative protection on TradingView Paper."""

from combined_paper import LH_PROFILE
from ib3c_paper_stop import Ib3cPaperStop
from ob_paper import MinuteEntryPlan, MinutePaperRoute
from q24l_paper_snapshot import SnapshotUnverified


class LhEntryPlan(MinuteEntryPlan):
    signal_profile = LH_PROFILE


class LhPaperRoute(MinutePaperRoute):
    strategy = "LH"
    plan_class = LhEntryPlan

    def __init__(self, profile, cfg, *, monitor, **kwargs):
        super().__init__(profile, cfg, **kwargs)
        self.monitor = monitor
        self.paper_stop = None

    def _protect_or_close(self, run, plan, baseline, parent):
        # After verification the LH manager may tighten the native stop.
        # Poll order history for the exit without restoring the initial stop.
        if self.state.get("lh_stop_started"):
            self.next_poll = self.clock() + 2
            return
        super()._protect_or_close(run, plan, baseline, parent)

    def _on_protected(self, run, opened, proof):
        now = self.clock()
        self._save(dict(self.state, lh_stop_started=True))
        self.paper_stop = Ib3cPaperStop(opened, proof, now, {"source": LH_PROFILE},
                                      journal_prefix="lh_dynamic_stop")
        self.monitor.inspect_trade_details = True
        run.record("lh_dynamic_stop_started", source=LH_PROFILE, side=proof.position.side, started_at=now,
                   **proof.journal_fields())

    def _clear_paper_stop(self):
        if self.paper_stop is not None:
            self.monitor.inspect_trade_details = False
            self.paper_stop = None

    def poll(self, run):
        if self.paper_stop is not None:
            view = self.monitor.latest
            now = self.clock()
            finished = False
            if view is not None:
                finished = self.paper_stop.poll(view, self.monitor, run, now)
            proof = self.paper_stop.bracket
            target_id, stop_id = self.state["child_ids"]
            if proof.target.order_id != target_id:
                raise SnapshotUnverified("LH_DYNAMIC_STOP_TARGET_ID_CHANGED")
            if proof.stop.order_id != stop_id:
                baseline = self._baseline()
                if proof.stop.order_id in baseline.order_ids | {target_id, self.state["parent_id"]}:
                    raise SnapshotUnverified("LH_DYNAMIC_STOP_ID_NOT_NEW")
                self._save(dict(self.state, child_ids=[target_id, proof.stop.order_id]))
            if finished:
                self._clear_paper_stop()
                self.next_poll = now
            elif (view is not None and view.foreground and view.page_ok and view.account == self.profile.account
                  and view.broker == self.profile.broker and view.position == "open"
                  and 0 <= now - view.observed_at <= self.paper_stop.QUOTE_MAX_AGE):
                return
        super().poll(run)
        if not self.busy:
            self._clear_paper_stop()

    def __exit__(self, *exc):
        self._clear_paper_stop()
        super().__exit__(*exc)
