"""Small desktop launcher. Trading logic and account checks stay in the bot."""
import json
from pathlib import Path
import os
import queue
import subprocess
import sys
import threading
from time import time
from zoneinfo import ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parent
Q24L_CONFIG_FILE = ROOT / "nq_bot_config.q24l-paper.json"
Q24L_CONFIG_FIELDS = ("page", "layout", "account", "contract", "paper_clock_offset")
COMBINED_PAPER_RECOVERY = "combined-paper-recover"
Q24L_ACTIONS = {
    "q24l-run": "execute",
    "q24l-test": "observe",
    "q24l-recover": "recover",
    COMBINED_PAPER_RECOVERY: "recover",
}
COMBINED_PAPER_ACTIONS = {"combined-paper-run": "run", "combined-paper-test": "test",
                          "mnq-paper-run": "run", "mnq-paper-test": "test"}
DEFAULT_PAPER_WITH_LH = True
ACTIVE_ACCOUNT_ACTIONS = {
    "active-nq-run": ("NQ", "run"),
    "active-mnq-run": ("MNQ", "run"),
    "active-nq-test": ("NQ", "test"),
    "active-mnq-test": ("MNQ", "test"),
}
SELECTED_SCALPING_ACTIONS = {
    "selected-nq-run": ("NQ", "run"),
    "selected-mnq-run": ("MNQ", "run"),
    "selected-nq-test": ("NQ", "test"),
    "selected-mnq-test": ("MNQ", "test"),
}
IB3C_ALL_DAY_ACTIONS = {"nq-long": "NQ", "mnq-long-short": "MNQ"}
IB3C_ALL_DAY_TEST_ACTIONS = {"ib3c-nq-test": "NQ", "ib3c-mnq-test": "MNQ"}
IB3C_TIMED_ACTION = "mnq-long"
IB3C_FORWARD_ACTIONS = {**IB3C_ALL_DAY_ACTIONS, **IB3C_ALL_DAY_TEST_ACTIONS, IB3C_TIMED_ACTION: "MNQ"}
IB3C_FORWARD_ARMS = {
    "filtered": "Market עם מסנן · עד 4 טיקים מעל הפיבוט",
    "control": "Market · קבוצת ביקורת ללא מסנן",
}
CORE_SCALPING_STRATEGIES = ("q24l", "lh", "ob", "brr")
VIDEO_SCALPING_STRATEGIES = ("mamba", "ict", "sweep15")
LONDON_OBSERVATION = "all-seven-london-observe"
LONDON_TRADING = "all-eight-paper"
SCALPING_STRATEGY_GROUPS = {
    "all": CORE_SCALPING_STRATEGIES,
    "video": VIDEO_SCALPING_STRATEGIES,
    "all-seven": CORE_SCALPING_STRATEGIES + VIDEO_SCALPING_STRATEGIES,
    LONDON_OBSERVATION: CORE_SCALPING_STRATEGIES + VIDEO_SCALPING_STRATEGIES,
    LONDON_TRADING: CORE_SCALPING_STRATEGIES + VIDEO_SCALPING_STRATEGIES,
}
SCALPING_STRATEGY_ALIASES = {"all-eight": "all-seven"}
SCALPING_MENU_LABELS = {
    "all": "Q24L, LH, OB ו־BRR",
    "q24l": "Q24L",
    "lh": "LH 1-5-15",
    "ob": "OB 6.1",
    "brr": "BRR",
    "mamba": "Mamba · דחייה אחת",
    "ict": "ICT NY Sweep 5M",
    "sweep15": "Tradexsayan · סוויפ 15 דקות",
    "video": "שלוש האסטרטגיות החדשות יחד",
    "instagram-entry": "Algo Jan + Flux + ברוני · כניסות",
    "all-seven": "כל 7 האסטרטגיות יחד",
    LONDON_OBSERVATION: "כל 7 האסטרטגיות + תצפית לונדון",
    LONDON_TRADING: "כל 8 האסטרטגיות · NQ Paper",
}
SCALPING_STRATEGY_LABELS = {**SCALPING_MENU_LABELS, "ib3c": "IB3C"}


def bot_args(action, mode="live-panel", *, with_lh_paper=None, scalping_strategy="all",
             ib3c_forward_paper=None):
    micro = action in ("mnq-paper-run", "mnq-paper-test")
    combined_paper = action in COMBINED_PAPER_ACTIONS
    selected_scalping = SELECTED_SCALPING_ACTIONS.get(action)
    all_day_forward = action in IB3C_ALL_DAY_ACTIONS or action in IB3C_ALL_DAY_TEST_ACTIONS
    if forward_symbol := IB3C_FORWARD_ACTIONS.get(action):
        if scalping_strategy not in ("all", "ib3c") or with_lh_paper:
            raise ValueError("IB3C forward Paper requires a dedicated IB3C action")
        if all_day_forward:
            if ib3c_forward_paper not in (None, "control"):
                raise ValueError("All-day IB3C requires the unfiltered Paper arm")
            ib3c_forward_paper = "control"
        elif ib3c_forward_paper is None:
            ib3c_forward_paper = "filtered"
        if ib3c_forward_paper not in IB3C_FORWARD_ARMS:
            raise ValueError("Invalid IB3C forward Paper arm")
        selected_scalping = (forward_symbol, "test" if action in IB3C_ALL_DAY_TEST_ACTIONS else "run")
        scalping_strategy = "ib3c"
    elif ib3c_forward_paper is not None:
        raise ValueError("IB3C forward Paper requires a dedicated IB3C action")
    scalping_strategy = SCALPING_STRATEGY_ALIASES.get(scalping_strategy, scalping_strategy)
    if scalping_strategy not in SCALPING_STRATEGY_LABELS or (scalping_strategy != "all" and not selected_scalping):
        raise ValueError("A custom strategy selection requires the selected NQ or MNQ mode")
    if scalping_strategy in (LONDON_OBSERVATION, LONDON_TRADING) and selected_scalping[0] != "NQ":
        raise ValueError("London was calibrated only for NQ")
    if with_lh_paper is None:
        default_combined = combined_paper or (selected_scalping is not None
                                              and "lh" in SCALPING_STRATEGY_GROUPS.get(scalping_strategy, ()))
        with_lh_paper = default_combined and DEFAULT_PAPER_WITH_LH
    if with_lh_paper and not (combined_paper or selected_scalping):
        raise ValueError("LH 1-5-15 requires a combined TradingView Paper or selected account profile")
    if combined_paper:
        action = COMBINED_PAPER_ACTIONS[action]
        mode = "live-panel"
    active_account = ACTIVE_ACCOUNT_ACTIONS.get(action)
    if account_action := selected_scalping or active_account:
        instrument, action = account_action
        mode = "live-panel"
    if action not in ("run", "restart", "test", "check-position", "reset-position-lock"):
        raise ValueError(action)
    if mode not in ("live-panel", "markers"):
        raise ValueError(mode)
    args = ["run" if action == "restart" else action]
    if action in ("run", "restart", "test"):
        args += ["--indicator", "triangles", "--signal-mode", mode]
    if action == "restart":
        args += ["--reset-position-lock"]
    if action == "test":
        args += ["--test-seconds", "30"]
    if combined_paper:
        args += ["--paper-mnq" if micro else "--with-q24l-paper"]
        if micro:
            args += ["--with-q24l-mnq-paper"]
    if with_lh_paper:
        args += ["--with-lh-paper"]
    if active_account:
        args += ["--active-account", instrument]
    if selected_scalping:
        args += ["--selected-scalping", instrument]
        if scalping_strategy != "all":
            args += ["--scalping-strategy", scalping_strategy]
    if ib3c_forward_paper is not None:
        args += ["--ib3c-forward-paper", ib3c_forward_paper, "--ib3c-forward-selected-account"]
        if all_day_forward:
            args.append("--ib3c-forward-all-day")
    return args


def read_q24l_config(config_path=None, *, account_required=True):
    path = Path(config_path) if config_path is not None else Q24L_CONFIG_FILE
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    fields = Q24L_CONFIG_FIELDS if account_required else ("paper_clock_offset",)
    if (not isinstance(config, dict)
            or account_required and config.keys() != set(fields)
            or any(not isinstance(config.get(key), str) or not config[key] or config[key].strip() != config[key]
                   for key in fields)):
        raise ValueError(f"Invalid Q24L Paper configuration in {path.name}")
    return {key: config[key] for key in fields}


def q24l_args(action, *, config_path=None):
    if action not in Q24L_ACTIONS:
        raise ValueError(action)
    config = read_q24l_config(config_path)
    if action == COMBINED_PAPER_RECOVERY:
        from combined_paper import SCALPING_LAYOUT, SCALPING_PAGE
        config = {**config, "page": SCALPING_PAGE, "layout": SCALPING_LAYOUT}
    args = ["--q24l-paper", Q24L_ACTIONS[action]]
    for key in Q24L_CONFIG_FIELDS:
        args += ["--" + key.replace("_", "-"), config[key]]
    if action == "q24l-run":
        args += ["--continuous", "--native-gtd", "--close-at-source-cutoff"]
    elif action == "q24l-test":
        args += ["--seconds", "30"]
    return args


def worker(args):
    # A private stdin pipe gives the hidden child the same graceful shutdown
    # path as Ctrl+C, including guard, monitor and journal context cleanup.
    import _thread
    import runpy

    def listen():
        sys.stdin.readline()
        _thread.interrupt_main()

    if args[:1] == ["--q24l-paper"]:
        sys.argv = [str(ROOT / "q24l_paper.py"), *args[1:]]
    else:
        sys.argv = [str(ROOT / "nq_triangle_bot.py"), *args]
    # Import native dependencies before blocking on stdin in another thread.
    # NumPy initialization can inspect stdin and deadlock against readline.
    namespace = runpy.run_path(sys.argv[0], run_name="roi_bot_worker")
    threading.Thread(target=listen, daemon=True).start()
    try:
        return namespace["main"]()
    except KeyboardInterrupt:
        print("Stopped by UI. No further order clicks.", flush=True)


class Launcher:
    def __init__(self, window):
        import tkinter as tk
        from tkinter import ttk
        from tkinter.scrolledtext import ScrolledText

        self.window = window
        self.process = None
        self.closing = False
        self.events = queue.Queue()
        window.title("Roi Bot — לוח בקרה")
        window.geometry("690x720")
        window.minsize(580, 550)
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Roi Bot", font=("Segoe UI", 20, "bold")).pack(anchor="e")
        ttk.Label(frame, text="בחר את החשבון ב־TradingView והשאר את לשונית הפוזיציות פתוחה",
                  anchor="e").pack(fill="x", pady=(0, 10))
        self.status = tk.StringVar(value="מוכן — הבוט אינו מופעל דרך חלון זה")
        ttk.Label(frame, textvariable=self.status, anchor="e").pack(fill="x")
        self.actions = []

        combined = ttk.LabelFrame(frame, text="ROI 2026 FULL SCALPING · החשבון שנבחר ב־TradingView", padding=8)
        combined.pack(fill="x", pady=(10, 0))
        style = ttk.Style(window)
        style.configure("StartPaper.TButton", font=("Segoe UI", 12, "bold"), padding=(8, 10))
        instruments = ttk.Frame(combined)
        instruments.pack(fill="x")
        for column, (label, action, strategy) in enumerate((
            ("MNQ", "selected-mnq-run", None),
            ("NQ", "selected-nq-run", None),
            ("IB3C בלבד · MNQ", "selected-mnq-run", "ib3c"),
            ("IB3C בלבד · NQ", "selected-nq-run", "ib3c"),
        )):
            instruments.columnconfigure(column, weight=1)
            button = ttk.Button(instruments, text=label, style="StartPaper.TButton", width=0,
                                command=lambda a=action, s=strategy: self.start(a, scalping_strategy=s))
            button.grid(row=0, column=column, sticky="ew", padx=3, pady=(0, 7))
            self.actions.append(button)
        strategies = ttk.Frame(combined)
        strategies.pack(fill="x", pady=(0, 5))
        ttk.Label(strategies, text="אסטרטגיה להפעלה").pack(side="right")
        self.strategy_selector = ttk.Combobox(strategies, state="readonly", width=30,
                                              values=tuple(SCALPING_MENU_LABELS.values()))
        self.strategy_selector.current(0)
        self.strategy_selector.pack(side="right", padx=8)
        ttk.Label(combined, text="תצפית של 30 שניות ללא פקודות מסחר", anchor="e").pack(fill="x", pady=(0, 5))
        diagnostics = ttk.Frame(combined)
        diagnostics.pack(fill="x")
        for column, (label, action, strategy) in enumerate((
            ("תצפית MNQ", "selected-mnq-test", None),
            ("תצפית NQ", "selected-nq-test", None),
            ("תצפית IB3C · MNQ", "ib3c-mnq-test", "ib3c"),
            ("תצפית IB3C · NQ", "ib3c-nq-test", "ib3c"),
        )):
            button = ttk.Button(diagnostics, text=label, width=0,
                                command=lambda a=action, s=strategy: self.start(a, scalping_strategy=s))
            button.grid(row=0, column=column, sticky="ew", padx=3)
            diagnostics.columnconfigure(column, weight=1)
            self.actions.append(button)
        recovery = ttk.Button(diagnostics, text="שחזור ניסיון לימיט ב־Paper",
                              command=lambda: self.start(COMBINED_PAPER_RECOVERY))
        recovery.grid(row=1, column=0, columnspan=4, sticky="ew", padx=3, pady=(4, 0))
        self.actions.append(recovery)

        forward = ttk.LabelFrame(frame, text="IB3C · החשבון שנבחר ב־TradingView", padding=8)
        forward.pack(fill="x", pady=(8, 0))
        for column, (action, symbol) in enumerate(IB3C_ALL_DAY_ACTIONS.items()):
            forward.columnconfigure(column, weight=1)
            button = ttk.Button(forward, text=f"{symbol} Long / Short", style="StartPaper.TButton",
                                command=lambda a=action: self.start(a))
            button.grid(row=0, column=column, sticky="ew", padx=3)
            self.actions.append(button)
        timed = ttk.Button(forward, text="MNQ Long · 18:00–19:00",
                           command=lambda: self.start(IB3C_TIMED_ACTION))
        timed.grid(row=1, column=0, sticky="ew", padx=3, pady=(5, 0))
        self.actions.append(timed)
        self.forward_paper_selector = ttk.Combobox(forward, state="readonly", width=32,
                                                   values=tuple(IB3C_FORWARD_ARMS.values()))
        self.forward_paper_selector.current(0)
        self.forward_paper_selector.grid(row=1, column=1, sticky="ew", padx=3, pady=(5, 0))

        unified = ttk.LabelFrame(frame, text="Algo Jan + Flux + ברוני", padding=8)
        unified.pack(fill="x", pady=(8, 0))
        for column, symbol in enumerate(("NQ", "MNQ")):
            unified.columnconfigure(column, weight=1)
            for row, (label, mode) in enumerate(((symbol, "run"), (f"תצפית {symbol}", "test"))):
                action = f"selected-{symbol.lower()}-{mode}"
                button = ttk.Button(unified, text=label, width=0,
                                    style="StartPaper.TButton" if mode == "run" else "TButton",
                                    command=lambda a=action: self.start(a, scalping_strategy="instagram-entry"))
                button.grid(row=row, column=column, sticky="ew", padx=3, pady=(5 if row else 0, 0))
                self.actions.append(button)

        self.stop_button = ttk.Button(frame, text="עצירת הבוט", command=self.stop, state="disabled")
        self.stop_button.pack(fill="x", pady=(6, 0))
        ttk.Label(frame, text="בחר חשבון ב־TradingView לפני ההפעלה. עצירת הבוט משאירה פוזיציות פתוחות.",
                  anchor="e").pack(fill="x", pady=(8, 2))
        self.advanced_button = ttk.Button(frame, text="אפשרויות מתקדמות", command=self.toggle_advanced)
        self.advanced_button.pack(anchor="e", pady=(5, 0))
        self.advanced = ttk.Frame(frame)
        modes = ttk.Frame(self.advanced)
        modes.pack(fill="x", pady=(4, 0))
        self.mode = tk.StringVar(value="live-panel")
        ttk.Label(modes, text="מקור איתותים להפעלת IB3C בנפרד").pack(side="right")
        self.selector = ttk.Combobox(modes, textvariable=self.mode, state="readonly",
                                     values=("live-panel", "markers"), width=15)
        self.selector.pack(side="right", padx=8)
        buttons = ttk.Frame(self.advanced)
        buttons.pack(fill="x")
        for index, (label, action) in enumerate((
            ("איפוס והפעלת IB3C בלבד", "restart"),
            ("בדיקה ללא עסקאות · 30 שניות", "test"),
            ("בדיקת חשבון ופוזיציה", "check-position"),
            ("איפוס נעילה בלבד", "reset-position-lock"),
        )):
            button = ttk.Button(buttons, text=label, command=lambda a=action: self.start(a))
            button.grid(row=index // 2, column=index % 2, sticky="ew", padx=3, pady=4)
            self.actions.append(button)
        for column in (0, 1):
            buttons.columnconfigure(column, weight=1)
        ttk.Label(self.advanced, text="הפעלת IB3C בנפרד משתמשת בחשבון שנבחר ב־TradingView.",
                  anchor="e").pack(fill="x")
        active = ttk.LabelFrame(self.advanced, text="IB3C · החשבון שנבחר ב־TradingView", padding=5)
        active.pack(fill="x", pady=(4, 0))
        for index, (label, action) in enumerate((
            ("הפעל NQ", "active-nq-run"), ("הפעל MNQ", "active-mnq-run"),
            ("תצפית NQ", "active-nq-test"), ("תצפית MNQ", "active-mnq-test"),
        )):
            button = ttk.Button(active, text=label, command=lambda a=action: self.start(a))
            button.grid(row=index // 2, column=index % 2, sticky="ew", padx=3, pady=3)
            self.actions.append(button)
        for column in (0, 1):
            active.columnconfigure(column, weight=1)
        q24l = ttk.LabelFrame(self.advanced, text="Q24L בנפרד · TradingView Paper", padding=5)
        q24l.pack(fill="x", pady=(4, 0))
        for column, (label, action) in enumerate((
            ("הפעלת Q24L", "q24l-run"),
            ("בדיקת מקור ללא עסקאות", "q24l-test"),
            ("שחזור ניסיון פתוח", "q24l-recover"),
        )):
            button = ttk.Button(q24l, text=label, command=lambda a=action: self.start(a))
            button.grid(row=0, column=column, sticky="ew", padx=3)
            q24l.columnconfigure(column, weight=1)
            self.actions.append(button)
        self.output = ScrolledText(frame, height=8, font=("Consolas", 9), state="disabled")
        self.output.pack(fill="both", expand=True, pady=8)
        links = ttk.Frame(frame)
        links.pack(fill="x")
        for label, path in (("יומני ריצה", ROOT / "nq_bot_logs"),
                            ("הוראות", ROOT / "README.md")):
            ttk.Button(links, text=label, command=lambda p=path: os.startfile(str(p))).pack(side="right", padx=3)
        window.protocol("WM_DELETE_WINDOW", self.close)
        window.after(100, self.poll)

    def toggle_advanced(self):
        if self.advanced.winfo_manager():
            self.advanced.pack_forget()
            self.advanced_button.configure(text="אפשרויות מתקדמות")
        else:
            self.advanced.pack(fill="x", before=self.output.frame)
            self.advanced_button.configure(text="הסתרת אפשרויות מתקדמות")

    def append(self, text):
        self.output.configure(state="normal")
        self.output.insert("end", text)
        if int(self.output.index("end-1c").split(".")[0]) > 2000:
            self.output.delete("1.0", "501.0")
        self.output.see("end")
        self.output.configure(state="disabled")

    def start(self, action, *, scalping_strategy=None):
        if self.process is not None:
            return
        is_q24l = action in Q24L_ACTIONS
        selected_scope = SELECTED_SCALPING_ACTIONS.get(action)
        forward_symbol = IB3C_FORWARD_ACTIONS.get(action)
        forward_arm = None
        if action == IB3C_TIMED_ACTION:
            index = self.forward_paper_selector.current()
            if not 0 <= index < len(IB3C_FORWARD_ARMS):
                self.append("יש לבחור גרסת IB3C לונג לפני ההפעלה.\n")
                return
            forward_arm = tuple(IB3C_FORWARD_ARMS)[index]
        if selected_scope and scalping_strategy is None:
            index = self.strategy_selector.current()
            if not 0 <= index < len(SCALPING_MENU_LABELS):
                self.append("יש לבחור אסטרטגיה לפני ההפעלה.\n")
                return
            scalping_strategy = tuple(SCALPING_MENU_LABELS)[index]
        try:
            if action == IB3C_TIMED_ACTION:
                from ib3c_forward_paper import forward_window

                now = time()
                session_date, _, cutoff = forward_window(now)
                if now >= cutoff:
                    self.append(f"חלון הכניסה של {forward_symbol} Long נסגר להיום ({session_date}). "
                                "שעות הכניסה הן 18:00–19:00 שעון ישראל.\n")
                    return
            args = (q24l_args(action) if is_q24l else
                    bot_args(action, self.mode.get(), scalping_strategy=scalping_strategy or "all",
                             ib3c_forward_paper=forward_arm))
        except (OSError, ValueError, ZoneInfoNotFoundError) as error:
            self.append(f"לא ניתן לטעון את ההגדרות: {error}\n")
            return
        python = Path(sys.executable).with_name("python.exe")
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        try:
            self.process = subprocess.Popen(
                [str(python), "-u", str(Path(__file__).resolve()), "--worker", *args],
                cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError as error:
            self.append(f"לא ניתן להפעיל: {error}\n")
            return
        if action == COMBINED_PAPER_RECOVERY:
            display = "Q24L Paper · recover · ROI 2026 FULL SCALPING"
        else:
            display = f"Q24L Paper · {Q24L_ACTIONS[action]}" if is_q24l else " ".join(args)
        self.append("\n> " + display + "\n")
        self.status.set("התהליך פעיל — מצב הפוזיציה ואימות החוזה מוצגים בפלט")
        for button in self.actions:
            button.configure(state="disabled")
        self.selector.configure(state="disabled")
        self.strategy_selector.configure(state="disabled")
        self.forward_paper_selector.configure(state="disabled")
        self.stop_button.configure(state="normal")
        threading.Thread(target=self.read_output, args=(self.process,), daemon=True).start()
        paper_run = COMBINED_PAPER_ACTIONS.get(action) == "run"
        account_scope = selected_scope or ACTIVE_ACCOUNT_ACTIONS.get(action)
        instrument = forward_symbol or (account_scope[0] if account_scope else None)
        if forward_symbol:
            # Finish the window transition before handing foreground to TradingView.
            self.window.iconify()
            self.window.update_idletasks()
        if paper_run:
            try:
                import uiautomation as auto
                from combined_paper import load_combined_paper, load_mnq_paper
                from nq_triangle_bot import load
                from paper_chart_setup import focus_paper_window

                bind = load_mnq_paper if action == "mnq-paper-run" else load_combined_paper
                cfg, _ = bind(load())
                with auto.UIAutomationInitializerInThread():
                    focus_paper_window(cfg)
            except Exception as error:
                self.append(f"לא ניתן להעביר את החלון לפייפר: {type(error).__name__}\n")
        elif instrument:
            try:
                import uiautomation as auto
                from combined_paper import load_active_ib3c
                from nq_triangle_bot import load
                from paper_chart_setup import focus_active_account_window

                cfg = load_active_ib3c(load(), instrument)
                with auto.UIAutomationInitializerInThread():
                    focused = focus_active_account_window(cfg)
                if forward_symbol and not focused:
                    self.append("הבוט ממתין שחלון TradingView עם החשבון שבחרת ו־Positions יהיה בחזית.\n")
            except Exception as error:
                self.append(f"לא ניתן למקד את TradingView: {type(error).__name__}\n")
        if not forward_symbol and (paper_run or instrument):
            self.window.iconify()

    def read_output(self, process):
        for line in process.stdout:
            self.events.put(line)
        process.stdout.close()
        self.events.put(process.wait())

    def stop(self):
        if self.process is None:
            return
        try:
            self.process.stdin.write("stop\n")
            self.process.stdin.flush()
        except (OSError, ValueError):
            pass
        self.stop_button.configure(state="disabled")
        self.status.set("ממתין לעצירה ולשחרור משאבים…")

    def poll(self):
        try:
            while True:
                event = self.events.get_nowait()
                if isinstance(event, str):
                    self.append(event)
                else:
                    self.process.stdin.close()
                    self.process = None
                    self.status.set("התהליך הסתיים" if event == 0 else f"התהליך הסתיים בקוד {event} — ראה פלט")
                    self.stop_button.configure(state="disabled")
                    self.selector.configure(state="readonly")
                    self.strategy_selector.configure(state="readonly")
                    self.forward_paper_selector.configure(state="readonly")
                    for button in self.actions:
                        button.configure(state="normal")
        except queue.Empty:
            pass
        if self.closing and self.process is None:
            self.window.destroy()
            return
        self.window.after(100, self.poll)

    def close(self):
        self.closing = True
        if self.process is not None:
            self.stop()
        else:
            self.window.destroy()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        raise SystemExit(worker(sys.argv[2:]))
    else:
        import tkinter as tk
        window = tk.Tk()
        Launcher(window)
        window.mainloop()
