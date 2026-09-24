"""CS2 Real-World Map Importer — customtkinter front end.

Threading model: Tk is not thread-safe, so the worker thread never touches a widget.
It pushes ``("progress", fraction, text)``, ``("done", result)`` or ``("error", exc)``
messages onto a ``queue.Queue``; the Tk main loop drains that queue every 100 ms via
``after()`` and is the only code that updates the UI.
"""

from __future__ import annotations

import queue
import threading
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

import pipeline
import resolver

POLL_MS = 100


class ImporterApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        self.title("CS2 Real-World Map Importer")
        self.geometry("640x430")
        self.minsize(560, 400)

        self._events: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None

        self._build_widgets()
        self._autodetect_game_dir()
        self.after(POLL_MS, self._drain_events)

    # ------------------------------------------------------------------ layout

    def _build_widgets(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        pad = {"padx": 20, "sticky": "ew"}

        ctk.CTkLabel(self, text="CS2 Real-World Map Importer",
                     font=ctk.CTkFont(size=20, weight="bold")).grid(
            row=0, column=0, pady=(18, 2), padx=20, sticky="w")
        ctk.CTkLabel(self, text="Real terrain + street overlay → Cities: Skylines II map editor",
                     text_color=("gray40", "gray65")).grid(row=1, column=0, padx=20, sticky="w")

        # Game data folder
        ctk.CTkLabel(self, text="CS2 data folder").grid(row=2, column=0, pady=(16, 2), padx=20, sticky="w")
        folder_row = ctk.CTkFrame(self, fg_color="transparent")
        folder_row.grid(row=3, column=0, **pad)
        folder_row.grid_columnconfigure(0, weight=1)
        self.folder_var = ctk.StringVar()
        self.folder_var.trace_add("write", lambda *_: self._refresh_hint())
        ctk.CTkEntry(folder_row, textvariable=self.folder_var).grid(row=0, column=0, sticky="ew")
        ctk.CTkButton(folder_row, text="Browse…", width=90,
                      command=self._browse).grid(row=0, column=1, padx=(8, 0))
        self.folder_hint = ctk.CTkLabel(self, text="", anchor="w",
                                        font=ctk.CTkFont(size=12))
        self.folder_hint.grid(row=4, column=0, **pad)

        # Location
        ctk.CTkLabel(self, text="Location").grid(row=5, column=0, pady=(10, 2), padx=20, sticky="w")
        self.query_entry = ctk.CTkEntry(
            self, placeholder_text="Address, city, or coordinates like 47.3769, 8.5417")
        self.query_entry.grid(row=6, column=0, **pad)
        self.query_entry.bind("<Return>", lambda _e: self._start())

        # Options
        opts = ctk.CTkFrame(self, fg_color="transparent")
        opts.grid(row=7, column=0, pady=(12, 0), **pad)
        ctk.CTkLabel(opts, text="Heights").pack(side="left")
        self.mode_var = ctk.StringVar(value="True scale")
        ctk.CTkSegmentedButton(opts, values=["True scale", "Stretch to full range"],
                               variable=self.mode_var).pack(side="left", padx=(8, 16))
        self.overlay_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(opts, text="Street overlay", variable=self.overlay_var).pack(side="left")

        # Action + progress
        self.go_button = ctk.CTkButton(self, text="Generate & Install", height=38,
                                       font=ctk.CTkFont(size=14, weight="bold"),
                                       command=self._start)
        self.go_button.grid(row=8, column=0, pady=(18, 10), **pad)
        self.progress = ctk.CTkProgressBar(self)
        self.progress.set(0)
        self.progress.grid(row=9, column=0, **pad)
        self.status = ctk.CTkLabel(self, text="Ready", anchor="w")
        self.status.grid(row=10, column=0, pady=(4, 0), **pad)

        ctk.CTkLabel(self, text="Elevation: AWS Terrain Tiles · Overlay © OpenStreetMap contributors",
                     text_color=("gray45", "gray55"), font=ctk.CTkFont(size=11)).grid(
            row=11, column=0, pady=(10, 12), padx=20, sticky="sw")
        self.grid_rowconfigure(11, weight=1)

    # ------------------------------------------------------------------ folder

    def _autodetect_game_dir(self) -> None:
        found = resolver.find_game_data_dir()
        if found:
            self.folder_var.set(str(found))
            self._hint("Detected automatically.", ok=True)
        else:
            candidates = resolver.candidate_paths()
            if candidates:
                self.folder_var.set(str(candidates[0]))
            self._refresh_hint()

    def _refresh_hint(self) -> None:
        """Re-evaluate the folder hint whenever the path changes (typed or browsed)."""
        text = self.folder_var.get().strip()
        path = Path(text) if text else None
        if path is None or not path.is_dir():
            self._hint("Not found — launch CS2 once, or use Browse to pick the folder.", ok=False)
        elif resolver.looks_like_game_dir(path):
            self._hint("CS2 data folder found.", ok=True)
        else:
            self._hint("This doesn't look like the CS2 data folder "
                       "(…/LocalLow/Colossal Order/Cities Skylines II).", ok=False)

    def _browse(self) -> None:
        start = self.folder_var.get() or str(Path.home())
        while start and not Path(start).is_dir():
            parent = str(Path(start).parent)
            if parent == start:
                break
            start = parent
        chosen = filedialog.askdirectory(parent=self, initialdir=start,
                                         title="Select the 'Cities Skylines II' data folder")
        if chosen:
            self.folder_var.set(chosen)  # the trace refreshes the hint

    def _hint(self, text: str, ok: bool) -> None:
        self.folder_hint.configure(text=text, text_color="#5fb760" if ok else "#d9a441")

    # ------------------------------------------------------------------ run

    def _start(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        query = self.query_entry.get().strip()
        folder = self.folder_var.get().strip()
        if not query:
            messagebox.showerror("Missing location", "Enter an address, a place name, "
                                 "or coordinates like 47.3769, 8.5417.", parent=self)
            return
        if not folder:
            messagebox.showerror("Missing folder", "Choose the CS2 data folder first.", parent=self)
            return

        base = Path(folder)
        with_overlay = self.overlay_var.get()
        slug = pipeline.slugify(query)
        existing = pipeline.output_paths(base, slug, with_overlay).existing()
        if existing and not messagebox.askyesno(
                "Overwrite?", "These files already exist and will be replaced:\n\n"
                + "\n".join(str(p) for p in existing), parent=self):
            return

        mode = pipeline.STRETCH if self.mode_var.get().startswith("Stretch") else pipeline.TRUE_SCALE
        self._set_busy(True)
        self._worker = threading.Thread(
            target=self._run_worker, args=(query, base, with_overlay, mode, slug), daemon=True)
        self._worker.start()

    def _run_worker(self, query: str, base: Path, with_overlay: bool, mode: str, slug: str) -> None:
        """Runs off the UI thread. Communicates only through ``self._events``."""
        try:
            result = pipeline.generate(
                query, base, with_overlay=with_overlay, height_mode=mode, slug=slug,
                progress=lambda f, m: self._events.put(("progress", f, m)))
            self._events.put(("done", result))
        except pipeline.PipelineError as exc:
            self._events.put(("error", exc))
        except Exception as exc:  # unexpected: show it rather than dying silently
            traceback.print_exc()
            self._events.put(("error", exc))

    def _drain_events(self) -> None:
        try:
            while True:
                event = self._events.get_nowait()
                kind = event[0]
                if kind == "progress":
                    self.progress.set(event[1])
                    self.status.configure(text=event[2])
                elif kind == "done":
                    self._set_busy(False)
                    self._show_success(event[1])
                elif kind == "error":
                    self._set_busy(False)
                    self._show_error(event[1])
        except queue.Empty:
            pass
        self.after(POLL_MS, self._drain_events)

    def _set_busy(self, busy: bool) -> None:
        self.go_button.configure(state="disabled" if busy else "normal",
                                 text="Working…" if busy else "Generate & Install")
        if busy:
            self.progress.set(0)

    def _show_success(self, result: pipeline.GenerateResult) -> None:
        m = result.mapping
        self.status.configure(text=f"Installed {result.paths.heightmap.stem}")
        lines = [
            result.location.label, "",
            f"Elevation {m.min_m:,.0f} – {m.max_m:,.0f} m (Δ {m.delta_m:,.0f} m)",
            f"Set the editor's Height Scale to {m.height_scale_m:,.0f} m.",
        ]
        if m.sea_level_in_game_m is not None:
            lines.append(f"Real sea level is at {m.sea_level_in_game_m:,.1f} m editor height.")
        lines += ["", f"Heightmap: {result.paths.heightmap}"]
        if result.paths.overlay:
            lines.append(f"Overlay: {result.paths.overlay}")
        lines.append(f"Details: {result.paths.meta}")
        messagebox.showinfo("Map installed", "\n".join(lines), parent=self)

    def _show_error(self, exc: Exception) -> None:
        titles = {
            pipeline.GeocodeError: "Location not found",
            pipeline.NetworkError: "Network problem",
            pipeline.OutputError: "Cannot write files",
        }
        title = next((t for cls, t in titles.items() if isinstance(exc, cls)), "Unexpected error")
        self.status.configure(text=f"Failed: {title.lower()}")
        messagebox.showerror(title, str(exc), parent=self)


def main() -> None:
    ImporterApp().mainloop()


if __name__ == "__main__":
    main()
