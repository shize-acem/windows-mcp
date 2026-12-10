"""Windows MCP (the Tester): the person's control panel.

  - operating mode (observer / user / supervisor, time-limited) and the STOP switch
  - Auto-approve (supervisor mode only, time-limited): L3 actions in the chosen scope run without the Approve
    click; never L4, deleting or logging in
  - Live mirror: the app in front as the MCP sees it, and the level of the control under the mouse
  - Approvals: L3 requests from the agent; Approve / Reject, optionally setting that control's level
  - Controls: the levels you have set for specific controls
  - Connections: MCP clients (this desktop or remote, with IP) and remote connections into this PC
  - Audit: what the MCP did today

Run: Start-Tester.bat  (or .venv\\Scripts\\pythonw.exe -m tester.app)
The MCP can never see or click this window (its process is registered as the MCP's own).
"""
from __future__ import annotations

import getpass
import json
import os
import sys
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import ImageTk  # noqa: E402

from personal_mcp import approvals, connections, mode, safety, single  # noqa: E402
from personal_mcp.paths import data_dir, sub  # noqa: E402
from tester.mirror import MirrorFeed  # noqa: E402

UI_FONT = "Segoe UI"
USER = getpass.getuser()
LEVEL_COLOURS = {"L0": "#2e7d32", "L1": "#2e7d32", "L2": "#1565c0", "L3": "#e65100", "L4": "#b71c1c"}
MODE_COLOURS = {"observer": "#2e7d32", "user": "#1565c0", "supervisor": "#e65100"}
MODE_LABELS = {"observer": "Observer (look only)", "user": "User (click + type)", "supervisor": "Supervisor (asks you)"}
AUTO_SCOPE_LABELS = {"cluster": "cluster tools", "all": "all big steps (L3)"}
TIER_OUTLINE = {"interact": "#1565c0", "observe": "#2e7d32", "blocked": "#9e9e9e"}


class Tester(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Windows MCP")
        self.geometry("1100x780")
        self.minsize(800, 560)
        self._photos: list = []
        self._seen_tokens: set[str] = set()
        self.feed = MirrorFeed()
        self._build()
        self.feed.start()
        self.after(200, self._tick)

    # ------------------------------------------------------------ layout
    def _build(self):
        self.adv = ttk.Frame(self)  # the full panel
        self.adv.pack(fill="both", expand=True)
        # row 1: what the agent may do (mode, auto-approve) and the safety switches (STOP / Resume)
        top = ttk.Frame(self.adv, padding=(6, 6, 6, 3))
        top.pack(fill="x")
        self.mode_lbl = tk.Label(top, text="", font=(UI_FONT, 11, "bold"), fg="white", padx=10, pady=4, width=21)
        self.mode_lbl.pack(side="left")
        ttk.Label(top, text="Mode").pack(side="left", padx=(14, 4))
        self.mode_cb = ttk.Combobox(top, values=[MODE_LABELS[m] for m in mode.MODES], state="readonly", width=21)
        self.mode_cb.pack(side="left")
        self.mode_cb.bind("<<ComboboxSelected>>", lambda e: self._mode_chosen())
        ttk.Label(top, text="for").pack(side="left", padx=(8, 3))
        self.hours_var = tk.StringVar(value="1")
        hours = ttk.Entry(top, textvariable=self.hours_var, width=4, justify="center")
        hours.pack(side="left")
        hours.bind("<Return>", lambda e: self._mode_chosen())
        ttk.Label(top, text="h").pack(side="left", padx=(3, 0))
        ttk.Separator(top, orient="vertical").pack(side="left", fill="y", padx=14)
        self.auto_lbl = ttk.Label(top, text="Auto-approve")
        self.auto_lbl.pack(side="left", padx=(0, 4))
        self.auto_scope = ttk.Combobox(top, values=[AUTO_SCOPE_LABELS[k] for k in mode.AUTO_SCOPES],
                                       state="readonly", width=14)
        self.auto_scope.set(AUTO_SCOPE_LABELS["cluster"])
        self.auto_scope.pack(side="left")
        ttk.Label(top, text="for").pack(side="left", padx=(8, 3))
        self.auto_hours_var = tk.StringVar(value="1")
        ttk.Entry(top, textvariable=self.auto_hours_var, width=4, justify="center").pack(side="left")
        ttk.Label(top, text="h").pack(side="left", padx=(3, 6))
        self.auto_btn = tk.Button(top, text="OFF", font=(UI_FONT, 9, "bold"), width=5, relief="groove",
                                  command=self._toggle_auto)
        self.auto_btn.pack(side="left")
        self._choosing = False
        # one switch: stop every action at once / allow actions again
        self.stop_btn = tk.Button(top, text="", fg="white", font=(UI_FONT, 10, "bold"), width=19, relief="flat",
                                  cursor="hand2", command=self._stop_toggle)
        self.stop_btn.pack(side="right", padx=4)
        # row 2: who is connected and restarting the server
        row2 = ttk.Frame(self.adv, padding=(6, 0, 6, 6))
        row2.pack(fill="x")
        self.server_lbl = tk.Label(row2, text="", font=(UI_FONT, 10, "bold"), padx=8, pady=3, cursor="hand2",
                                   anchor="w")
        self.server_lbl.pack(side="left", fill="x", expand=True)
        ttk.Button(row2, text="Restart MCP", command=self._restart).pack(side="right", padx=4)
        self.server_lbl.bind("<Button-1>", lambda e: self.nb.select(self.conn_tab))
        self._conn = {"mcp_clients": [], "local": 0, "remote": 0, "inbound": [], "remote_access": [], "listeners": [],
                      "outgoing": []}
        self._conn_t = 0.0

        self.nb = ttk.Notebook(self.adv)
        self.nb.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        self._build_mirror()
        self._build_approvals()
        self._build_controls()
        self._build_connections()
        self._build_audit()

    def _build_mirror(self):
        f = ttk.Frame(self.nb)
        self.nb.add(f, text="Live mirror")
        self.app_lbl = ttk.Label(f, text="", font=(UI_FONT, 11, "bold"))
        self.app_lbl.pack(anchor="w", padx=6, pady=(6, 0))
        self.canvas = tk.Canvas(f, bg="#202020", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=6, pady=6)
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=6, pady=(0, 6))
        self.pointed_lbl = tk.Label(bar, text="Point at a control in an allowed app to see its safety level.",
                                    anchor="w", font=(UI_FONT, 10))
        self.pointed_lbl.pack(side="left", fill="x", expand=True)
        ttk.Button(bar, text="Set level of this control...", command=self._set_pointed_level).pack(side="right")
        ttk.Label(f, text="Pictures are kept in memory only; nothing is saved. Frame: blue = interact, "
                         "green = observe, grey = blocked (never captured).", foreground="#666").pack(anchor="w", padx=6)

    def _build_approvals(self):
        f = ttk.Frame(self.nb)
        self.nb.add(f, text="Approvals")
        self.appr_tree = ttk.Treeview(f, columns=("level", "tool", "what", "left"), show="headings", height=8)
        for c, w in (("level", 60), ("tool", 110), ("what", 700), ("left", 70)):
            self.appr_tree.heading(c, text=c.capitalize())
            self.appr_tree.column(c, width=w, anchor="w")
        self.appr_tree.pack(fill="both", expand=True, padx=6, pady=6)
        self.appr_tree.bind("<<TreeviewSelect>>", lambda e: self._show_request())
        self.appr_detail = tk.Text(f, height=8, wrap="word", font=(UI_FONT, 10))
        self.appr_detail.pack(fill="x", padx=6)
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=6, pady=6)
        tk.Button(bar, text="Approve", bg="#2e7d32", fg="white", width=12, command=lambda: self._decide(True)).pack(side="left")
        tk.Button(bar, text="Reject", bg="#b71c1c", fg="white", width=12, command=lambda: self._decide(False)).pack(side="left", padx=6)
        ttk.Label(bar, text="  and from now on treat this control as").pack(side="left")
        self.appr_level = ttk.Combobox(bar, values=["(no change)", "L2 User", "L3 Supervisor"], width=14, state="readonly")
        self.appr_level.current(0)
        self.appr_level.pack(side="left", padx=4)
        self.auto_hist = tk.Label(f, text="", anchor="w", justify="left", font=(UI_FONT, 9), fg="#b71c1c")
        self.auto_hist.pack(fill="x", padx=6, pady=(0, 6))
        self._auto_hist_t = 0.0

    def _build_controls(self):
        f = ttk.Frame(self.nb)
        self.nb.add(f, text="Controls")
        ttk.Label(f, text="Levels you have set for specific controls (config/control_levels.yaml). They override the "
                         "name rules and the 'not rated' default, never the L4 Never rules.").pack(anchor="w", padx=6, pady=6)
        self.ctl_tree = ttk.Treeview(f, columns=("app", "type", "name", "level", "set"), show="headings", height=7)
        for c, w in (("app", 100), ("type", 100), ("name", 420), ("level", 90), ("set", 220)):
            self.ctl_tree.heading(c, text=c.capitalize())
            self.ctl_tree.column(c, width=w, anchor="w")
        self.ctl_tree.pack(fill="both", expand=True, padx=6)
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=6, pady=6)
        ttk.Button(bar, text="Remove selected", command=self._remove_control).pack(side="left")
        ttk.Button(bar, text="Refresh", command=self._load_controls).pack(side="left", padx=6)
        self._build_discovered(f)
        self._load_controls()

    # ---- discovered controls (personal_mcp/catalog.py): rate many at once
    def _build_discovered(self, f):
        ttk.Label(f, text="Discovered controls nobody has rated yet (each is L3 = your approval every time). Most "
                         "wanted by the agent first. Select several and accept the suggestion or set a level; "
                         "L4 Never rules still apply.", wraplength=1000).pack(anchor="w", padx=6, pady=(10, 2))
        cols = ("app", "type", "name", "wanted", "seen", "suggested", "why")
        self.disc_tree = ttk.Treeview(f, columns=cols, show="headings", height=12)
        for c, w in (("app", 90), ("type", 90), ("name", 300), ("wanted", 60), ("seen", 50), ("suggested", 80),
                     ("why", 280)):
            self.disc_tree.heading(c, text=c.capitalize())
            self.disc_tree.column(c, width=w, anchor="w")
        self.disc_tree.tag_configure("wanted", background="#fff3e0")
        self.disc_tree.pack(fill="both", expand=True, padx=6)
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=6, pady=6)
        ttk.Button(bar, text="Accept suggestions (selected)", command=self._accept_suggested).pack(side="left")
        for lvl in ("L1", "L2", "L3"):
            ttk.Button(bar, text=f"Set {lvl} {safety.NAMES[lvl]}",
                       command=lambda lvl=lvl: self._set_discovered(lvl)).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Select all suggested", command=self._select_suggested).pack(side="left", padx=(12, 0))
        ttk.Button(bar, text="Scan open windows", command=self._scan_windows).pack(side="left", padx=(12, 0))
        self.disc_info = ttk.Label(bar, text="", foreground="#666")
        self.disc_info.pack(side="left", padx=8)
        self._disc: dict[str, dict] = {}

    def _load_discovered(self):
        from personal_mcp import catalog
        try:
            rows = [d for d in catalog.review() if d["unrated"]]
        except Exception as ex:  # noqa: BLE001
            self.disc_info.config(text=f"Could not read the catalogue: {ex}")
            return
        self.disc_tree.delete(*self.disc_tree.get_children())
        self._disc = {}
        for i, d in enumerate(rows):
            iid = str(i)
            self._disc[iid] = d
            self.disc_tree.insert("", "end", iid=iid, tags=("wanted",) if d.get("wanted") else (),
                                  values=(d["app"], d["type"], d["name"], d.get("wanted", 0), d.get("seen", 0),
                                          d.get("suggested", ""), d.get("why", "")))
        self.disc_info.config(text=f"{len(rows)} unrated, {sum('suggested' in d for d in rows)} with a suggestion")

    def _select_suggested(self):
        self.disc_tree.selection_set([i for i, d in self._disc.items() if d.get("suggested")])

    def _set_entries(self, entries):
        if not entries:
            messagebox.showinfo("Controls", "Select controls first (with a suggestion, for Accept).", parent=self)
            return
        safety.set_control_levels(entries, USER)
        self._load_controls()

    def _accept_suggested(self):
        self._set_entries([(d["app"], d["type"], d["name"], d["suggested"])
                           for d in (self._disc[i] for i in self.disc_tree.selection()) if d.get("suggested")])

    def _set_discovered(self, lvl):
        self._set_entries([(d["app"], d["type"], d["name"], lvl)
                           for d in (self._disc[i] for i in self.disc_tree.selection())])

    def _scan_windows(self):
        """Read every allowed window that is open now (the same allow list as the MCP) into the catalogue."""
        from personal_mcp import catalog, desktop
        from personal_mcp.policy import BLOCKED, Policy
        pol, n_win, n_ctl = Policy(), 0, 0
        self.config(cursor="watch")
        self.update_idletasks()
        try:
            for w in desktop.top_windows():
                if pol.tier_for(w.process, w.cls, w.title, w.pid) == BLOCKED:
                    continue
                try:
                    found = catalog.scan_window(w.hwnd)
                except Exception:  # noqa: BLE001 - a window that closed or does not answer
                    continue
                app = pol.app_for(w.process)
                n_ctl += catalog.record_nodes(app.id if app else w.process, found)
                n_win += 1
            catalog.flush()
        finally:
            self.config(cursor="")
        self._load_discovered()
        self.disc_info.config(text=f"Scanned {n_win} allowed windows ({n_ctl} commands). " + self.disc_info.cget("text"))

    def _build_connections(self):
        f = ttk.Frame(self.nb)
        self.conn_tab = f
        self.nb.add(f, text="Connections")
        ttk.Label(f, text="MCP clients: each program using the MCP runs its own server. Origin shows whether the program "
                         "runs on this desktop or was reached remotely (Remote Desktop / SSH, with the client IP).",
                  wraplength=1000).pack(anchor="w", padx=6, pady=(6, 2))
        self.cli_tree = ttk.Treeview(f, columns=("state", "client", "origin", "via", "ip", "calls", "last", "pid"),
                                     show="headings", height=6)
        for c, w in (("state", 70), ("client", 170), ("origin", 100), ("via", 170), ("ip", 120), ("calls", 50),
                     ("last", 230), ("pid", 60)):
            self.cli_tree.heading(c, text=c.capitalize())
            self.cli_tree.column(c, width=w, anchor="w")
        self.cli_tree.tag_configure("remote", background="#ffe0b2")
        self.cli_tree.tag_configure("active", foreground="#2e7d32")
        self.cli_tree.pack(fill="x", padx=6)
        self.cli_chain = ttk.Label(f, text="", foreground="#666")
        self.cli_chain.pack(anchor="w", padx=6)
        self.cli_tree.bind("<<TreeviewSelect>>", lambda e: self._show_chain())
        ttk.Label(f, text="Connections into this PC from other machines (any listening program; remote-access "
                         "programs first, highlighted):").pack(anchor="w", padx=6, pady=(10, 2))
        self.inb_tree = ttk.Treeview(f, columns=("kind", "ip", "rport", "lport", "process"), show="headings", height=8)
        for c, w, t in (("kind", 170, "Kind"), ("ip", 150, "Remote IP"), ("rport", 90, "Remote port"),
                        ("lport", 90, "Local port"), ("process", 250, "Program")):
            self.inb_tree.heading(c, text=t)
            self.inb_tree.column(c, width=w, anchor="w")
        self.inb_tree.tag_configure("remote", background="#ffe0b2")
        self.inb_tree.pack(fill="both", expand=True, padx=6)
        ttk.Label(f, text="Remote sessions this PC has opened to other machines (clicks in these viewers act on THAT "
                         "machine):").pack(anchor="w", padx=6, pady=(10, 2))
        self.out_tree = ttk.Treeview(f, columns=("kind", "ip", "rport", "process"), show="headings", height=5)
        for c, w, t in (("kind", 260, "Kind"), ("ip", 150, "Remote IP"), ("rport", 90, "Remote port"),
                        ("process", 250, "Program")):
            self.out_tree.heading(c, text=t)
            self.out_tree.column(c, width=w, anchor="w")
        self.out_tree.tag_configure("session", background="#e3f2fd")
        self.out_tree.pack(fill="x", padx=6)
        self.lis_lbl = ttk.Label(f, text="", foreground="#666", wraplength=1000)
        self.lis_lbl.pack(anchor="w", padx=6, pady=6)

    def _refresh_connections(self):
        if time.time() - self._conn_t < 2:
            return
        self._conn_t = time.time()
        try:
            self._conn = connections.summary()
        except Exception as ex:  # noqa: BLE001
            self.lis_lbl.config(text=f"Could not read connections: {ex}")
            return
        cs, now = self._conn["mcp_clients"], time.time()
        sel = self.cli_tree.selection()
        self.cli_tree.delete(*self.cli_tree.get_children())
        for c in cs:
            last = f"{c['last_tool']} {int(now - c['last_call'])} s ago" if c.get("last_call") else "no calls yet"
            tags = (("remote",) if c["origin"] != "this desktop" else ()) + (("active",) if c["active"] else ())
            self.cli_tree.insert("", "end", iid=str(c["pid"]), tags=tags,
                                 values=("ACTIVE" if c["active"] else "idle", c["client"], c["origin"], c["via"],
                                         c["ip"] or "-", c["calls"], last, c["pid"]))
        if sel and self.cli_tree.exists(sel[0]):
            self.cli_tree.selection_set(sel[0])
        self.inb_tree.delete(*self.inb_tree.get_children())
        for i, c in enumerate(self._conn["inbound"]):
            self.inb_tree.insert("", "end", iid=str(i), tags=("remote",) if c["kind"] != "other service" else (),
                                 values=(c["kind"], c["remote_ip"], c["remote_port"], c["local_port"],
                                         f"{c['process']} (pid {c['pid']})"))
        self.out_tree.delete(*self.out_tree.get_children())
        for i, c in enumerate(self._conn.get("outgoing", [])):
            self.out_tree.insert("", "end", iid=str(i), tags=() if "cloud link" in c["kind"] else ("session",),
                                 values=(c["kind"], c["remote_ip"], c["remote_port"], f"{c['process']} (pid {c['pid']})"))
        lis = self._conn["listeners"]
        self.lis_lbl.config(text="Remote-access programs listening on this PC: " + (
            "; ".join(f"{x['kind']} ({x['process']}, port {', '.join(map(str, x['ports']))})" for x in lis)
            if lis else "none"))
        ra = self._conn["remote_access"]
        self.nb.tab(self.conn_tab, text=f"Connections ({len(cs)} MCP" + (f", {len(ra)} remote in" if ra else "") + ")")

    def _show_chain(self):
        sel = self.cli_tree.selection()
        c = next((c for c in self._conn["mcp_clients"] if str(c["pid"]) == (sel[0] if sel else "")), None)
        self.cli_chain.config(text=f"Started by: {c['chain']}   (Windows session {c['session']}, {c['protocol']})"
                              if c else "")

    def _build_audit(self):
        f = ttk.Frame(self.nb)
        self.nb.add(f, text="Audit")
        self.audit_txt = tk.Text(f, wrap="none", font=("Consolas", 9))
        self.audit_txt.pack(fill="both", expand=True, padx=6, pady=6)
        ttk.Button(f, text="Refresh", command=self._load_audit).pack(anchor="e", padx=6, pady=(0, 6))

    # ------------------------------------------------------------ periodic
    def _tick(self):
        try:
            self._draw_mode()
            self._draw_mirror()
            self._refresh_approvals()
            self._refresh_connections()
        finally:
            self.after(500, self._tick)

    def _draw_mode(self):
        st = mode.state()
        m = st["mode"]
        left = f" · {st['minutes_left']} min" if st.get("set") else ""
        if st.get("readonly"):
            self.mode_lbl.config(text="STOPPED · look only", bg="#b71c1c")
            self.stop_btn.config(text="▶  Allow actions again", bg="#2e7d32", activebackground="#1b5e20")
        else:
            self.mode_lbl.config(text={"observer": "LOOK ONLY", "user": "CLICK + TYPE",
                                       "supervisor": "ASKS FIRST"}[m] + left, bg=MODE_COLOURS[m])
            self.stop_btn.config(text="■  STOP all actions", bg="#b71c1c", activebackground="#7f0000")
        if not self._choosing and self.mode_cb.get() != MODE_LABELS[m]:
            self.mode_cb.set(MODE_LABELS[m])      # follows the real mode (it can end by itself)
        a = mode.auto_state()
        if a["on"]:
            self.auto_lbl.config(text=f"Auto-approve · {a['minutes_left']} min")
            if self.auto_scope.get() != AUTO_SCOPE_LABELS.get(a["scope"]):
                self.auto_scope.set(AUTO_SCOPE_LABELS.get(a["scope"], a["scope"]))  # shows what is on
            self.auto_btn.config(text="ON", bg="#b71c1c", fg="white", activebackground="#7f0000")
        else:
            self.auto_lbl.config(text="Auto-approve")
            self.auto_btn.config(text="OFF", bg="#e0e0e0", fg="black", activebackground="#bdbdbd")
        cn = self._conn
        rem, ra = cn["remote"], cn["remote_access"]
        if not cn["mcp_clients"]:
            n_server = sum(1 for r in single.own_roles().values() if r == "server")
            txt = f"MCP: {n_server} server(s), not reporting" if n_server else "MCP: not connected"
        else:
            txt = f"MCP: {cn['local']} local" + (f", {rem} REMOTE" if rem else "") + \
                ("  - active" if any(c["active"] for c in cn["mcp_clients"]) else "")
        if ra:
            txt += "  |  Remote into PC: " + ", ".join(sorted({f"{c['kind']} {c['remote_ip']}" for c in ra}))
        outs = sorted({f"{c['kind']} -> {c['remote_ip']}" for c in cn.get("outgoing", []) if "cloud link" not in c["kind"]
                       and not c["kind"].startswith("Bitvise sexec")})
        if outs:
            txt += "  |  Viewing: " + ", ".join(outs)
        colour = "#e65100" if (rem or ra) else "#2e7d32" if cn["mcp_clients"] else "#757575"
        self.server_lbl.config(text=txt, bg=colour, fg="white")

    def _draw_mirror(self):
        snap = self.feed.snapshot()
        if not snap:
            return
        c = self.canvas
        c.delete("all")
        self._photos.clear()
        if snap.get("error"):
            self.app_lbl.config(text=f"Mirror error: {snap['error']}")
            return
        app = snap.get("app")
        if not app:
            self.app_lbl.config(text="No app in front yet (click into an app).")
            return
        state = "allowed" if app["registered"] else "BLOCKED (not in registry.yaml)"
        self.app_lbl.config(text=f"In front: {app['name']}  [{app['process']}]  tier: {app['tier']}  - {state}")
        mini = [w for w in snap["windows"] if w["minimized"]]
        wins = [w for w in snap["windows"] if not w["minimized"]]  # minimized ones sit at -32000: not drawn
        cw, ch = max(c.winfo_width(), 100), max(c.winfo_height(), 100)
        if mini:
            c.create_text(10, ch - 8, anchor="sw", fill="#bbbbbb", font=(UI_FONT, 9),
                          text="Minimized: " + "; ".join(w["title"][:50] if w["tier"] != "blocked" else "(blocked window)"
                                                         for w in mini))
            ch -= 24
        if not wins:
            return
        xs = [w["rect"][0] for w in wins] + [w["rect"][0] + w["rect"][2] for w in wins]
        ys = [w["rect"][1] for w in wins] + [w["rect"][1] + w["rect"][3] for w in wins]
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
        s = min((cw - 20) / max(1, x1 - x0), (ch - 20) / max(1, y1 - y0))
        for w in wins:  # back to front
            l, t, ww, hh = w["rect"]
            bx, by = 10 + (l - x0) * s, 10 + (t - y0) * s
            bw, bh = max(4, ww * s), max(4, hh * s)
            if w["image"] is not None and bw > 8 and bh > 8:
                ph = ImageTk.PhotoImage(w["image"].resize((int(bw), int(bh))))
                self._photos.append(ph)
                c.create_image(bx, by, image=ph, anchor="nw")
            else:
                c.create_rectangle(bx, by, bx + bw, by + bh, fill="#333333", outline="")
                note = ("blocked: " + (w["blocked_why"] or "") if w["tier"] == "blocked" else
                        "minimized" if w["minimized"] else "not responding" if w["busy"] else "")
                c.create_text(bx + bw / 2, by + bh / 2, text=note, fill="#bbbbbb")
            c.create_rectangle(bx, by, bx + bw, by + bh, outline=TIER_OUTLINE[w["tier"]], width=3)
            title = w["title"] if w["tier"] != "blocked" else "(blocked window)"
            c.create_text(bx + 6, by + 4, text=title[:90], fill="white", anchor="nw", font=(UI_FONT, 9, "bold"))
        p = snap.get("pointed")
        if p:
            self.pointed_lbl.config(text=f"Pointer: {p['type']} {p['name'][:60]!r} in {p['app_name']}  ->  "
                                         f"{p['level']} {safety.NAMES[p['level']]}  ({p['basis']})",
                                    fg=LEVEL_COLOURS[p["level"]])

    def _refresh_approvals(self):
        reqs = approvals.pending()
        toks = {r["token"] for r in reqs}
        sel = self.appr_tree.selection()
        self.appr_tree.delete(*self.appr_tree.get_children())
        now = time.time()
        for r in reqs:
            self.appr_tree.insert("", "end", iid=r["token"], values=(r["level"], r["tool"], r["desc"][:160],
                                                                     f"{int(r['expires'] - now)} s"))
        if sel and sel[0] in toks:
            self.appr_tree.selection_set(sel[0])
        new = toks - self._seen_tokens
        self._seen_tokens = toks
        if new:
            self.nb.select(1)
            self.appr_tree.selection_set(next(iter(new)))
            self._show_request()
            self.deiconify()
            self.lift()
            self.attributes("-topmost", True)
            self.after(300, lambda: self.attributes("-topmost", False))
            self.bell()
        self.nb.tab(1, text=f"Approvals ({len(reqs)})" if reqs else "Approvals")
        if time.time() - self._auto_hist_t > 3:
            self._auto_hist_t = time.time()
            recent = self._recent_auto_approved()
            self.auto_hist.config(text=("Auto-approved today (newest first):\n" + "\n".join(recent)) if recent else "")

    # ------------------------------------------------------------ actions
    def _mode_chosen(self):
        """The drop-down (or Enter in the hours box): switch to the chosen mode for the hours in the box."""
        label = self.mode_cb.get()
        m = next((k for k, v in MODE_LABELS.items() if v == label), "observer")
        self._choosing = True
        try:
            self._set_mode(m)
        finally:
            self._choosing = False
            self.mode_cb.set(MODE_LABELS[mode.mode()])
            self.focus_set()

    def _set_mode(self, m: str):
        if mode.state().get("readonly") and m != "observer":
            messagebox.showinfo("Operating mode", "STOP is on. Press 'Allow actions again' first.", parent=self)
            return
        if m == "observer":
            mode.switch("observer", 0, USER)
            return
        try:
            hours = float(self.hours_var.get().replace(",", "."))
        except ValueError:
            hours = 0
        if not 0.25 <= hours <= mode.MAX_HOURS[m]:
            messagebox.showerror("Operating mode", f"Hours must be between 0.25 and {mode.MAX_HOURS[m]} for "
                                                   f"{MODE_LABELS[m]}.", parent=self)
            return
        what = ("Claude may click and type (L2) without asking; big steps (L3: save, send, ...) are refused."
                if m == "user" else
                "Claude may click and type (L2) without asking; each big step (L3: save, send, ...) waits for your "
                "Approve here.")
        if messagebox.askyesno("Operating mode", f"Switch to {MODE_LABELS[m]} for {hours:g} h?\n\n{what}\n"
                                                 "Delete, discard, overwrite and payments (L4) stay refused.",
                               parent=self):
            mode.switch(m, hours, USER)

    def _stop_toggle(self):
        if mode.state().get("readonly"):
            self._resume()
            messagebox.showinfo("Allow actions again", "Actions are allowed again.\n\nThe mode stays 'look only': "
                                "choose a mode in the Mode list to let Claude click and type.", parent=self)
        else:
            self._stop()

    def _toggle_auto(self):
        if mode.auto_state()["on"]:
            mode.auto_off(USER)
            return
        if mode.mode() != "supervisor":
            messagebox.showinfo("Auto-approve", "Auto-approve only works in SUPERVISOR mode.\n"
                                                "Switch to Supervisor first, then turn it on.", parent=self)
            return
        scope = next((k for k, v in AUTO_SCOPE_LABELS.items() if v == self.auto_scope.get()), "cluster")
        try:
            hours = float(self.auto_hours_var.get().replace(",", "."))
        except ValueError:
            hours = 0
        if not 0.25 <= hours <= mode.AUTO_MAX_HOURS:
            messagebox.showerror("Auto-approve", f"Hours must be between 0.25 and {mode.AUTO_MAX_HOURS}.", parent=self)
            return
        left = mode.state().get("minutes_left", 0)
        cap = f"\n(Supervisor mode has {left} min left; auto-approve ends with it.)" if hours * 60 > left else ""
        if not messagebox.askyesno("Turn on auto-approve", (
                f"Turn on auto-approve for {AUTO_SCOPE_LABELS[scope]} for {hours:g} h?{cap}\n\n"
                "Those big steps (L3) will run WITHOUT your Approve click. It ends by itself, when you leave "
                "Supervisor mode, or when you press STOP.\n"
                "Never covered: L4 actions, deleting files (cluster_remove), logging in (cluster_connect).\n"
                "Every auto-approved action is listed in the Approvals tab and the audit log."), parent=self):
            return
        try:
            mode.set_auto(scope, hours, USER)
        except Exception as ex:  # noqa: BLE001
            messagebox.showerror("Auto-approve", str(ex), parent=self)

    def _recent_auto_approved(self, n: int = 6) -> list[str]:
        f = sub("logs") / f"actions-{time.strftime('%Y%m%d')}.jsonl"
        if not f.exists():
            return []
        out = []
        for line in reversed(f.read_text(encoding="utf-8").splitlines()[-500:]):
            try:
                r = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if r.get("tool") == "auto_approved":
                out.append(f"  {r['ts'][11:19]}  {r['args'].get('tool', '')}: {r.get('desc', '')[:150]}")
                if len(out) >= n:
                    break
        return out

    def _stop(self):
        (data_dir() / "READONLY").write_text(f"STOP pressed by {USER} at {time.ctime()}\n", encoding="utf-8")
        mode.switch("observer", 0, USER)
        n = approvals.cancel()
        mode.auto_off(USER)
        messagebox.showinfo("Stopped", "Everything is stopped: Claude can now only look.\n\n"
                                       f"{n} waiting request(s) withdrawn; auto-approve is off.\n"
                                       "Press 'Allow actions again' when you want Claude to act again.", parent=self)

    def _resume(self):
        (data_dir() / "READONLY").unlink(missing_ok=True)

    def _restart(self):
        n_server = sum(1 for r in single.own_roles().values() if r == "server")
        if not n_server:
            messagebox.showinfo("Restart MCP", "No MCP server is running. Start or reconnect it from Claude Code "
                                               "(type /mcp there).", parent=self)
            return
        if not messagebox.askyesno("Restart MCP", f"End the {n_server} running MCP server(s)?\n"
                                   "Waiting approval requests are withdrawn; the cluster session stays open.\n"
                                   "Then in Claude Code type /mcp and choose Reconnect for personal-pc to start "
                                   "the server again with the current code and settings.", parent=self):
            return
        n = approvals.cancel()
        ended = single.end_role("server")
        messagebox.showinfo("Restart MCP", f"Ended {len(ended)} server(s) (pid {', '.join(map(str, ended)) or '-'}); "
                                           f"{n} waiting request(s) withdrawn.\n"
                                           "Now type /mcp in Claude Code and choose Reconnect.", parent=self)

    def _selected_request(self) -> dict | None:
        sel = self.appr_tree.selection()
        return approvals.get_request(sel[0]) if sel else None

    def _show_request(self):
        r = self._selected_request()
        self.appr_detail.delete("1.0", "end")
        if not r:
            return
        ctl = r.get("control") or {}
        args = {k: v for k, v in r["kwargs"].items() if k not in ("window",)}
        self.appr_detail.insert("end", f"{r['level']} {safety.NAMES.get(r['level'], '')}: {r['desc']}\n\n"
                                       f"Tool: {r['tool']}   Arguments: {json.dumps(args, ensure_ascii=False)}\n"
                                       + (f"Control: {ctl.get('type')} {ctl.get('name')!r} in {ctl.get('app')}\n" if ctl else ""))

    def _decide(self, approve: bool):
        r = self._selected_request()
        if not r:
            messagebox.showinfo("Approvals", "Select a request first.", parent=self)
            return
        note = ""
        if not approve:
            note = simpledialog.askstring("Reject", "Reason (optional, shown to the agent):", parent=self) or ""
        lvl = self.appr_level.get()
        ctl = r.get("control") or {}
        if lvl.startswith("L") and ctl.get("type"):
            safety.set_control_level(ctl["app"], ctl["type"], ctl["name"], lvl[:2], USER)
            self._load_controls()
        approvals.decide(r["token"], approve, USER, note)
        self.appr_level.current(0)
        self._refresh_approvals()

    def _set_pointed_level(self):
        p = self.feed.last_pointed
        if not p:
            messagebox.showinfo("Set level", "Point at a control in an allowed app first, then come back here.", parent=self)
            return
        if p["level"] == "L4" and not p["person_set"]:
            messagebox.showwarning("Set level", f"{p['name']!r} matches an L4 Never rule ({p['basis']}).\n"
                                               "That can only be changed by editing config/safety_rules.yaml.", parent=self)
            return
        ans = simpledialog.askstring("Set level", f"{p['type']} {p['name']!r} in {p['app_name']}\n"
                                                  f"Now: {p['level']} ({p['basis']})\n\nNew level: L0, L1, L2 or L3",
                                     parent=self)
        if not ans:
            return
        ans = ans.strip().upper()
        if ans not in ("L0", "L1", "L2", "L3"):
            messagebox.showerror("Set level", "Use L0, L1, L2 or L3.", parent=self)
            return
        safety.set_control_level(p["app"], p["type"], p["name"], ans, USER)
        self._load_controls()

    def _load_controls(self):
        if hasattr(self, "disc_tree"):
            self._load_discovered()
        self.ctl_tree.delete(*self.ctl_tree.get_children())
        for i, c in enumerate(safety.person_levels()):
            self.ctl_tree.insert("", "end", iid=str(i), values=(c.get("app"), c.get("type"), c.get("name"),
                                                                f"{c.get('level')} {safety.NAMES.get(c.get('level'), '')}",
                                                                f"{c.get('set_by', '')} {c.get('set_at', '')}"))

    def _remove_control(self):
        for iid in self.ctl_tree.selection():
            app, typ, name, *_ = self.ctl_tree.item(iid, "values")
            safety.remove_control_level(app, typ, name)
        self._load_controls()

    def _load_audit(self):
        f = sub("logs") / f"actions-{time.strftime('%Y%m%d')}.jsonl"
        self.audit_txt.delete("1.0", "end")
        if f.exists():
            lines = f.read_text(encoding="utf-8").splitlines()[-400:]
            self.audit_txt.insert("end", "\n".join(reversed(lines)))


def main():
    if not single.acquire("PersonalPCMCP-tester"):
        messagebox.showinfo("Windows MCP", "Windows MCP is already open.")
        return
    single.register_own_pid("tester")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    Tester().mainloop()


if __name__ == "__main__":
    main()
