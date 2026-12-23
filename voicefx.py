#!/usr/bin/env python3
"""VoiceFX: зміна голосу в реальному часі для Linux (PipeWire / PulseAudio). Ліцензія MIT."""
import shutil
import subprocess
import threading

import numpy as np

RATE = 48000
BLOCK = 512  # ~10.7 мс


class Pitch:
    """Зсув висоти: дві лінії затримки з плавним перехресним переходом."""
    W, SIZE = 2048, 8192

    def __init__(self):
        self.buf = np.zeros(self.SIZE)
        self.pos, self.phase = 0, 0.0

    def __call__(self, x, semitones):
        n = len(x)
        idx = self.pos + np.arange(n)
        self.buf[idx % self.SIZE] = x
        self.pos += n
        if semitones == 0:
            return x
        step = (1 - 2 ** (semitones / 12)) / self.W
        phases = self.phase + step * np.arange(n)
        self.phase = (self.phase + step * n) % 1
        out = np.zeros(n)
        for offset in (0.0, 0.5):
            p = (phases + offset) % 1
            read = idx - p * self.W - 1
            i = np.floor(read).astype(int)
            frac = read - i
            s = self.buf[i % self.SIZE] * (1 - frac) + self.buf[(i + 1) % self.SIZE] * frac
            out += s * np.sin(np.pi * p) ** 2
        return out


# назва: (півтони, «робот» Гц, луна, рація, спотворення, тремтіння, приглушення)
PRESETS = {
    "Звичайний": (0, 0, 0, False, 1, 0, 0),
    "Дитина": (6, 0, 0, False, 1, 0, 0),
    "Бабуся": (3, 0, 0, False, 1, 0.9, 5),
    "Дідусь": (-3, 0, 0, False, 1.5, 0.7, 8),
    "Тоненький": (4, 0, 0, False, 1, 0, 0),
    "Бас": (-4, 0, 0, False, 1, 0, 0),
    "Бурундук": (10, 0, 0, False, 1, 0, 0),
    "Велетень": (-7, 0, 0.15, False, 1, 0, 6),
    "Демон": (-8, 35, 0.25, False, 3, 0, 0),
    "Робот": (0, 60, 0, False, 1, 0, 0),
    "Прибулець": (5, 180, 0.2, False, 1, 0.5, 0),
    "Привид": (2, 0, 0.65, False, 1, 1.0, 10),
    "Печера": (0, 0, 0.55, False, 1, 0, 0),
    "Під водою": (-2, 0, 0.2, False, 1, 1.8, 40),
    "Рація": (0, 0, 0, True, 4, 0, 0),
    "Мегафон": (0, 0, 0.1, True, 8, 0, 0),
}


class Effects:
    def __init__(self):
        self.pitch = Pitch()
        self.t = 0
        self.echo = np.zeros(int(RATE * 0.18))
        self.epos = 0
        self.hist = np.zeros(64)    # для приглушення
        self.low = np.zeros(11)   # хвости фільтрів рації
        self.high = np.zeros(119)

    def __call__(self, x, semitones, ring, echo, radio, drive, tremor, muffle):
        wobble = np.sin(2 * np.pi * 6 * self.t / RATE)  # тремтіння голосу, 6 Гц
        y = self.pitch(x.astype(np.float64), semitones + tremor * wobble)
        n = len(y)
        if ring:
            y = y * np.sin(2 * np.pi * ring * (self.t + np.arange(n)) / RATE) * 1.4
        if tremor:
            y = y * (1 + 0.2 * tremor * np.sin(2 * np.pi * 6 * (self.t + np.arange(n)) / RATE))
        self.t += n
        a = np.concatenate([self.hist, y])
        self.hist = a[-64:]
        if muffle:
            y = np.convolve(a[-(n + muffle - 1):], np.ones(muffle) / muffle, "valid")
        if radio:
            a = np.concatenate([self.low, y])
            self.low = a[-11:]
            y = np.convolve(a, np.ones(12) / 12, "valid")
            b = np.concatenate([self.high, y])
            self.high = b[-119:]
            y = y - np.convolve(b, np.ones(120) / 120, "valid")
        if drive > 1:
            y = np.tanh(y * drive) / np.tanh(drive) * 0.7
        idx = (self.epos + np.arange(n)) % len(self.echo)
        y = y + self.echo[idx] * echo
        self.echo[idx] = y
        self.epos = (self.epos + n) % len(self.echo)
        return np.clip(y, -1, 1).astype(np.float32)


def pactl(*args):
    return subprocess.run(["pactl", *args], check=True, capture_output=True, text=True).stdout.strip()


class Engine:
    def __init__(self):
        self.modules, self.procs = [], []
        self.monitor = None
        self.settings = (*PRESETS["Звичайний"],)
        self.running = False

    def load(self, *args):
        module = pactl("load-module", *args)
        self.modules.append(module)
        return module

    def start(self, source):
        self.load("module-null-sink", "sink_name=voicefx",
                  "sink_properties=device.description=VoiceFX")
        self.load("module-remap-source", "master=voicefx.monitor", "source_name=voicefx_mic",
                  "source_properties=device.description=VoiceFX_Mic")
        fmt = ["--raw", f"--rate={RATE}", "--channels=1", "--format=float32le", "--latency-msec=20"]
        rec = subprocess.Popen(["pacat", "--record", f"--device={source}", *fmt],
                               stdout=subprocess.PIPE, pipesize=4096)
        self.procs.append(rec)
        play = subprocess.Popen(["pacat", "--playback", "--device=voicefx", *fmt],
                                stdin=subprocess.PIPE, pipesize=4096, bufsize=0)
        self.procs.append(play)
        self.running = True
        threading.Thread(target=self.loop, args=(rec, play), daemon=True).start()

    def loop(self, rec, play):
        fx = Effects()
        try:
            while self.running:
                data = rec.stdout.read(BLOCK * 4)
                if len(data) < BLOCK * 4:
                    break
                play.stdin.write(fx(np.frombuffer(data, np.float32), *self.settings).tobytes())
        except (OSError, ValueError):
            pass
        self.running = False

    def listen(self, on):
        """Чути себе (краще в навушниках, інакше буде свист)."""
        if on and not self.monitor:
            self.monitor = self.load("module-loopback", "source=voicefx.monitor", "latency_msec=30")
        elif not on and self.monitor:
            pactl("unload-module", self.monitor)
            self.modules.remove(self.monitor)
            self.monitor = None

    def stop(self):
        self.running = False
        for p in self.procs:
            p.terminate()
        for m in reversed(self.modules):
            subprocess.run(["pactl", "unload-module", m], capture_output=True)
        self.procs, self.modules, self.monitor = [], [], None


def main():
    import signal
    import tkinter as tk
    from tkinter import messagebox, ttk

    BG, CARD, TEXT, ACCENT = "#11111b", "#1e1e2e", "#cdd6f4", "#7c5cff"
    root = tk.Tk()
    root.title("VoiceFX")
    root.configure(bg=BG)
    root.resizable(False, False)
    root.withdraw()
    missing = [c for c in ("pactl", "pacat") if not shutil.which(c)]
    if missing:
        messagebox.showerror("VoiceFX", "Не знайдено: " + ", ".join(missing))
        return
    sources = [line.split("\t")[1] for line in pactl("list", "short", "sources").splitlines()]
    sources = [s for s in sources if not s.endswith(".monitor") and not s.startswith("voicefx")]
    if not sources:
        messagebox.showerror("VoiceFX", "Мікрофон не знайдено")
        return
    default = pactl("get-default-source")

    engine = Engine()
    style = ttk.Style()
    style.theme_use("clam")
    style.configure("TCombobox", fieldbackground=CARD, background=CARD, foreground=TEXT,
                    arrowcolor=TEXT, bordercolor=CARD, padding=8)
    style.map("TCombobox", fieldbackground=[("readonly", CARD)], foreground=[("readonly", TEXT)])
    frame = tk.Frame(root, bg=BG, padx=24, pady=20)
    frame.pack()
    mic = tk.StringVar(value=default if default in sources else sources[0])
    preset = tk.StringVar(value="Звичайний")
    semi = tk.DoubleVar(value=0)
    hear = tk.BooleanVar()
    flat = dict(bd=0, relief="flat", highlightthickness=0, cursor="hand2", fg=TEXT,
                activeforeground="white", font=("sans-serif", 11))

    def label(text, size=10, color="#9399b2"):
        tk.Label(frame, text=text, bg=BG, fg=color,
                 font=("sans-serif", size, "bold")).pack(anchor="w", pady=(8, 4))

    def apply_pitch(*_):
        engine.settings = (round(semi.get()), *PRESETS[preset.get()][1:])

    def choose():
        semi.set(PRESETS[preset.get()][0])
        apply_pitch()

    def close(*_):
        engine.stop()
        root.destroy()

    def start():
        try:
            engine.start(mic.get())
        except (OSError, subprocess.CalledProcessError) as e:
            engine.stop()
            messagebox.showerror("VoiceFX", getattr(e, "stderr", None) or str(e))
            return
        button.config(state="disabled", text="● Працює: обери VoiceFX_Mic у Discord", bg="#1f6f4a")
        check.config(state="normal")

    label("VoiceFX", 22, TEXT)
    label("МІКРОФОН")
    ttk.Combobox(frame, textvariable=mic, values=sources, state="readonly").pack(fill="x")
    label("ГОЛОС")
    grid = tk.Frame(frame, bg=BG)
    grid.pack()
    for i, name in enumerate(PRESETS):
        tk.Radiobutton(grid, text=name, value=name, variable=preset, command=choose,
                       indicatoron=False, width=11, pady=14, bg=CARD, selectcolor=ACCENT,
                       activebackground="#45475a", offrelief="flat", **flat
                       ).grid(row=i // 4, column=i % 4, padx=4, pady=4)
    label("ВИСОТА (ПІВТОНИ)")
    tk.Scale(frame, from_=-12, to=12, orient="horizontal", variable=semi, command=apply_pitch,
             bg=BG, troughcolor=CARD, activebackground="#9b82ff", fg=TEXT,
             highlightthickness=0, bd=0, sliderrelief="flat").pack(fill="x")
    check = tk.Checkbutton(frame, text="Чути себе (краще в навушниках)", variable=hear,
                           state="disabled", bg=BG, selectcolor=CARD, activebackground=BG,
                           command=lambda: engine.listen(hear.get()), **flat)
    check.pack(anchor="w", pady=10)
    button = tk.Button(frame, text="Увімкнути", command=start, bg=ACCENT, pady=12,
                       activebackground="#9b82ff", disabledforeground="white", **flat)
    button.pack(fill="x")

    root.protocol("WM_DELETE_WINDOW", close)
    signal.signal(signal.SIGTERM, close)
    signal.signal(signal.SIGINT, close)

    def tick():  # дає Python обробляти Ctrl+C
        root.after(200, tick)

    tick()
    root.deiconify()
    try:
        root.mainloop()
    finally:
        engine.stop()


if __name__ == "__main__":
    main()
