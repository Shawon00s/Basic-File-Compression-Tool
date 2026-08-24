"""tkinter GUI for the compression tool.

Threading model:
    # === MULTITHREADING === all compression work runs on a background
    # thread; it never touches widgets directly. Everything crosses to
    # the UI thread through a thread-safe queue.Queue drained by after().
"""

import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sysio
from huffman import compress_file as huffman_compress_file, \
    decompress_file as huffman_decompress_file
from rle import compress_file as rle_compress_file, \
    decompress_file as rle_decompress_file

MAGIC_INFO = {
    b"HF01": ("huffman", "Huffman coding (legacy single-block)"),
    b"HF0S": ("huffman", "Huffman (stored mode)"),
    b"HF02": ("huffman", "Huffman coding (multithreaded blocks)"),
    b"RL01": ("rle", "Run-Length Encoding (legacy single-block)"),
    b"RL0S": ("rle", "RLE (stored mode)"),
    b"RL02": ("rle", "Run-Length Encoding (multithreaded blocks)"),
}

BG = "#f4f5f7"
ACCENT = "#2563eb"
OK_GREEN = "#15803d"
ERR_RED = "#b91c1c"


def human_size(n):
    """1234567 -> '1.2 MB'"""
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return "%d %s" % (n, unit) if unit == "B" else "%.1f %s" % (n, unit)
        n /= 1024.0


class App:
    def __init__(self, root):
        self.root = root
        root.title("File Compression Tool")
        root.configure(bg=BG)
        root.minsize(640, 520)

        self.path_var = tk.StringVar()
        self.algo_var = tk.StringVar(value="huffman")
        self.jobs_var = tk.IntVar(value=sysio.worker_count())
        self.info_var = tk.StringVar(value="No file selected.")
        self.status_var = tk.StringVar(value="Ready.")

        # Thread-safe mailbox: workers post events, the UI thread drains
        # them every 80 ms (widgets may only be touched from the UI thread).
        self.msg_queue = queue.Queue()
        self.busy = False
        self.root.after(80, self._poll_queue)

        self._build_ui()

    # ------------------------------------------------------------------ UI

    def _build_ui(self):
        pad = dict(padx=12, pady=4)

        header = tk.Frame(self.root, bg=BG)
        header.pack(fill=tk.X, padx=12, pady=(12, 2))
        tk.Label(header, text="File Compression Tool",
                 font=("TkDefaultFont", 14, "bold"),
                 bg=BG, fg="#111827").pack(side=tk.LEFT)
        tk.Label(header, text="Huffman · RLE · multithreaded blocks",
                 bg=BG, fg="#6b7280").pack(side=tk.RIGHT)

        ttk.Separator(self.root).pack(fill=tk.X, padx=12, pady=6)

        # --- input file -------------------------------------------------
        box = tk.LabelFrame(self.root, text=" Input file ",
                            bg=BG, fg="#374151", padx=8, pady=8)
        box.pack(fill=tk.X, **pad)

        row = tk.Frame(box, bg=BG)
        row.pack(fill=tk.X)
        self.entry = ttk.Entry(row, textvariable=self.path_var)
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.browse_btn = ttk.Button(row, text="Browse…",
                                     command=self.on_browse)
        self.browse_btn.pack(side=tk.LEFT, padx=(8, 0))

        tk.Label(box, textvariable=self.info_var, bg=BG, fg="#6b7280",
                 anchor=tk.W, font=("TkDefaultFont", 9)).pack(fill=tk.X,
                                                              pady=(4, 0))
        self.path_var.trace_add("write", lambda *_: self.on_path_changed())

        # --- options ----------------------------------------------------
        opts = tk.LabelFrame(self.root, text=" Options ",
                             bg=BG, fg="#374151", padx=8, pady=8)
        opts.pack(fill=tk.X, **pad)

        tk.Label(opts, text="Algorithm:", bg=BG).pack(side=tk.LEFT)
        for value, label in (("huffman", "Huffman"), ("rle", "RLE")):
            tk.Radiobutton(opts, text=label, variable=self.algo_var,
                           value=value, bg=BG).pack(side=tk.LEFT, padx=(4, 10))

        tk.Label(opts, text="Worker threads:", bg=BG).pack(side=tk.LEFT,
                                                           padx=(16, 4))
        max_jobs = max(1, sysio.worker_count() * 2)
        self.jobs_spin = tk.Spinbox(opts, from_=1, to=max_jobs,
                                    width=4, textvariable=self.jobs_var,
                                    justify=tk.CENTER)
        self.jobs_spin.pack(side=tk.LEFT)
        tk.Label(opts, text="(1–%d)" % max_jobs, bg=BG, fg="#6b7280",
                 font=("TkDefaultFont", 8)).pack(side=tk.LEFT, padx=(4, 0))

        # --- actions ----------------------------------------------------
        actions = tk.Frame(self.root, bg=BG)
        actions.pack(fill=tk.X, **pad)

        style = ttk.Style()
        style.configure("Accent.TButton", font=("TkDefaultFont", 10, "bold"))

        self.compress_btn = ttk.Button(actions, text="  Compress  ",
                                       style="Accent.TButton",
                                       command=self.on_compress)
        self.compress_btn.pack(side=tk.LEFT)
        self.decompress_btn = ttk.Button(actions, text="  Decompress  ",
                                         style="Accent.TButton",
                                         command=self.on_decompress)
        self.decompress_btn.pack(side=tk.LEFT, padx=8)
        self.clear_btn = ttk.Button(actions, text="Clear log",
                                    command=self.clear_log)
        self.clear_btn.pack(side=tk.RIGHT)

        # --- progress ---------------------------------------------------
        prog = tk.Frame(self.root, bg=BG)
        prog.pack(fill=tk.X, **pad)
        self.progress = ttk.Progressbar(prog, mode="determinate", maximum=100)
        self.progress.pack(fill=tk.X)
        tk.Label(prog, textvariable=self.status_var, bg=BG, fg="#374151",
                 anchor=tk.W, font=("TkDefaultFont", 9)).pack(fill=tk.X,
                                                              pady=(3, 0))

        # --- log --------------------------------------------------------
        logbox = tk.LabelFrame(self.root, text=" Log ", bg=BG, fg="#374151")
        logbox.pack(fill=tk.BOTH, expand=True, padx=12, pady=(4, 12))
        self.log = scrolledtext.ScrolledText(
            logbox, state=tk.DISABLED, height=12, wrap=tk.WORD,
            font=("TkFixedFont", 9), relief=tk.FLAT, background="#ffffff")
        self.log.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)
        for tag, color in (("info", "#374151"), ("ok", OK_GREEN),
                           ("err", ERR_RED), ("dim", "#9ca3af")):
            self.log.tag_configure(tag, foreground=color)

        self.root.bind("<Return>", lambda e: self.on_compress())
        self.write_log("Tip: pick a file, choose an algorithm, hit Compress."
                       " Decompression detects the format automatically.",
                       "dim")

    # ------------------------------------------------------------ helpers

    def write_log(self, msg, tag="info"):
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, msg + "\n", tag)
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def clear_log(self):
        self.log.configure(state=tk.NORMAL)
        self.log.delete("1.0", tk.END)
        self.log.configure(state=tk.DISABLED)

    def _poll_queue(self):
        """Drain worker events; runs on the UI thread only."""
        try:
            while True:
                kind, payload = self.msg_queue.get_nowait()
                if kind == "log":
                    self.write_log(*payload)
                elif kind == "progress":
                    done, total = payload
                    pct = int(done * 100 / total) if total else 100
                    self.progress.configure(value=pct)
                    self.status_var.set("%s — %d%% (%d/%d blocks)"
                                        % (self._op_label, pct, done, total))
                elif kind == "status":
                    self.status_var.set(payload)
                elif kind == "error":
                    self._set_busy(False)
                    self.progress.configure(value=0)
                    self.status_var.set("Failed.")
                    self.write_log("Error: " + payload, "err")
                    messagebox.showerror("Error", payload)
                elif kind == "done":
                    self._set_busy(False)
                    self.progress.configure(value=100)
                    self.status_var.set("Done.")
                    for line in payload:
                        self.write_log(*line)
                    self.write_log("")
        except queue.Empty:
            pass
        self.root.after(80, self._poll_queue)

    def _set_busy(self, busy):
        self.busy = busy
        state = tk.DISABLED if busy else tk.NORMAL
        for w in (self.compress_btn, self.decompress_btn, self.browse_btn):
            w.configure(state=state)
        if busy:
            self.progress.configure(value=0)

    def _start(self, job, *args):
        """Run job(*args) on a background thread with UI locked."""
        # === MULTITHREADING === daemon worker + queue-based UI updates;
        # the window stays responsive during long operations.
        self._set_busy(True)
        self.jobs = self._read_jobs()
        t = threading.Thread(target=self._worker, args=(job, args),
                             daemon=True)
        t.start()

    def _worker(self, job, args):
        started = time.time()
        try:
            summary = job(*args)
            secs = time.time() - started
            lines = [(m, "ok") for m in summary]
            lines.append(("  took %.1f s (%d threads)"
                          % (secs, self.jobs), "dim"))
            self.msg_queue.put(("done", lines))
        except Exception as e:
            self.msg_queue.put(("error", str(e)))

    def _read_jobs(self):
        try:
            return max(1, min(int(self.jobs_var.get()), 64))
        except (ValueError, tk.TclError):
            return sysio.worker_count()

    def _progress_reporter(self):
        """Callback used by the codecs; safe to call from any thread."""
        def report(done, total, raw_done, raw_total):
            self.msg_queue.put(("progress", (done, total)))
        return report

    def _sniff_magic(self, path):
        """SYSTEM CALL: open(2)/read(2) just the 4-byte header."""
        try:
            with open(path, "rb") as f:
                return f.read(4)
        except OSError:
            return b""

    def on_path_changed(self, *_):
        path = self.path_var.get().strip()
        if not path or not os.path.isfile(path):
            self.info_var.set("File will be checked when you start.")
            return
        size = os.path.getsize(path)              # stat(2)
        head = self._sniff_magic(path)
        if head in MAGIC_INFO:
            algo, desc = MAGIC_INFO[head]
            self.info_var.set("%s — %s (decompression ready)"
                              % (human_size(size), desc))
        else:
            self.info_var.set("%s — ordinary file, ready to compress"
                              % human_size(size))

    # ----------------------------------------------------------- handlers

    def on_browse(self):
        path = filedialog.askopenfilename()
        if path:
            self.path_var.set(path)

    def validate_input(self):
        path = self.path_var.get().strip()
        if not path:
            messagebox.showwarning("No file", "Please select a file first.")
            return None
        if not os.path.isfile(path):
            messagebox.showerror("Error", "File not found:\n" + path)
            return None
        return path

    def _ask_save(self, default_name):
        return filedialog.asksaveasfilename(
            parent=self.root, initialfile=default_name,
            defaultextension=os.path.splitext(default_name)[1])

    def on_compress(self):
        if self.busy:
            return
        path = self.validate_input()
        if not path:
            return
        algo = self.algo_var.get()
        out_path = self._ask_save(
            os.path.basename(path) +
            (".hfz" if algo == "huffman" else ".rlz"))
        if not out_path:
            return
        self._op_label = "Compressing"
        self._start(self._compress_job, path, out_path, algo)

    def on_decompress(self):
        if self.busy:
            return
        path = self.validate_input()
        if not path:
            return
        head = self._sniff_magic(path)
        if head not in MAGIC_INFO:
            messagebox.showerror(
                "Error", "Not a valid compressed file "
                         "(unrecognized magic header).")
            return
        algo, desc = MAGIC_INFO[head]
        self.algo_var.set(algo)

        base = path[:-4] if path[-4:] in (".hfz", ".rlz") else path
        out_path = self._ask_save(os.path.basename(base) + ".out")
        if not out_path:
            return
        self._op_label = "Decompressing (%s)" % desc
        self._start(self._decompress_job, path, out_path, algo)

    # --------------------------------------------------------------- jobs
    # These run on the WORKER thread: no widget calls here, only the queue.

    def _compress_job(self, path, out_path, algo):
        self.msg_queue.put(("status", "Compressing…"))
        orig = os.path.getsize(path)              # stat(2)
        compress_file = (huffman_compress_file if algo == "huffman"
                         else rle_compress_file)
        _, comp = compress_file(path, out_path, jobs=self.jobs,
                                progress=self._progress_reporter())
        ratio = (1 - comp / orig) * 100 if orig else 0.0
        return [
            "Compressed: %s" % path,
            "  algorithm : %s (%d threads)" % (algo, self.jobs),
            "  original  : %s (%d bytes)" % (human_size(orig), orig),
            "  compressed: %s (%d bytes)" % (human_size(comp), comp),
            "  saved     : %.1f%%" % ratio,
            "  saved to  : %s" % out_path,
        ]

    def _decompress_job(self, path, out_path, algo):
        self.msg_queue.put(("status", "Decompressing…"))
        decompress_file = (huffman_decompress_file if algo == "huffman"
                           else rle_decompress_file)
        size = decompress_file(path, out_path, jobs=self.jobs,
                               progress=self._progress_reporter())
        return [
            "Decompressed: %s" % path,
            "  algorithm : %s (%d threads)" % (algo, self.jobs),
            "  size      : %s (%d bytes)" % (human_size(size), size),
            "  saved to  : %s" % out_path,
        ]


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
