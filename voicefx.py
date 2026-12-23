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


# назва: (півтони, частота «робота» Гц, луна, рація, спотворення)
PRESETS = {
    "Звичайний": (0, 0, 0, False, 1),
    "Дитина": (6, 0, 0, False, 1),
    "Бурундук": (10, 0, 0, False, 1),
    "Демон": (-7, 0, 0.25, False, 3),
    "Велетень": (-5, 0, 0, False, 1),
    "Робот": (0, 60, 0, False, 1),
    "Прибулець": (5, 180, 0.2, False, 1),
    "Печера": (0, 0, 0.55, False, 1),
    "Рація": (0, 0, 0, True, 4),
}


class Effects:
    def __init__(self):
        self.pitch = Pitch()
        self.t = 0
        self.echo = np.zeros(int(RATE * 0.18))
        self.epos = 0
        self.low = np.zeros(11)   # хвости фільтрів рації
        self.high = np.zeros(119)

    def __call__(self, x, semitones, ring, echo, radio, drive):
        y = self.pitch(x.astype(np.float64), semitones)
        n = len(y)
        if ring:
            y = y * np.sin(2 * np.pi * ring * (self.t + np.arange(n)) / RATE) * 1.4
        self.t += n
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

    root = tk.Tk()
    root.title("VoiceFX")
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
    frame = ttk.Frame(root, padding=12)
    frame.pack()
    mic = tk.StringVar(value=default if default in sources else sources[0])
    preset = tk.StringVar(value="Звичайний")
    semi = tk.DoubleVar(value=0)
    hear = tk.BooleanVar()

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
        button.config(state="disabled", text="Працює: обери VoiceFX_Mic у Discord")
        check.config(state="normal")

    ttk.Label(frame, text="Мікрофон").pack(anchor="w")
    ttk.Combobox(frame, textvariable=mic, values=sources, state="readonly", width=48).pack(pady=4)
    grid = ttk.Frame(frame)
    grid.pack(pady=8)
    for i, name in enumerate(PRESETS):
        ttk.Radiobutton(grid, text=name, value=name, variable=preset, command=choose,
                        style="Toolbutton", width=14).grid(row=i // 3, column=i % 3, padx=3, pady=3)
    ttk.Label(frame, text="Висота голосу (півтони)").pack(anchor="w")
    tk.Scale(frame, from_=-12, to=12, orient="horizontal", variable=semi,
             command=apply_pitch, length=360).pack()
    check = ttk.Checkbutton(frame, text="Чути себе", variable=hear, state="disabled",
                            command=lambda: engine.listen(hear.get()))
    check.pack(pady=4)
    button = ttk.Button(frame, text="Увімкнути", command=start)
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
