#!/usr/bin/env python3
"""OpenVoice: зміна голосу в реальному часі, версія для Windows (експериментальна).

Copyright (C) 2026 Микита
SPDX-License-Identifier: GPL-3.0-or-later
Повний текст ліцензії: файл LICENSE. Без жодних гарантій.
"""
import os
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path

VENV = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "OpenVoice" / "venv"
CHECK = "import numpy, sounddevice, soundfile, PySide6.QtWidgets"
PACKAGES = ["PySide6_Essentials", "numpy", "sounddevice", "soundfile"]
CABLE_URL = "https://vb-audio.com/Cable/"

def message(text, error=False):
    print(text)
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, "OpenVoice", 0x10 if error else 0x40)
    except (AttributeError, OSError):
        pass


def die(text):
    message(text, error=True)
    sys.exit(1)


def bootstrap():
    if sys.platform != "win32":
        die("Це версія для Windows. Візьми файл для своєї системи.")
    if sys.version_info < (3, 10):
        die("Потрібен Python 3.10 або новіший.")
    try:
        exec(CHECK, {})
        return
    except (ImportError, OSError) as e:
        if Path(sys.prefix) == VENV:
            subprocess.run([sys.executable, "-m", "pip", "install", *PACKAGES])
            if subprocess.run([sys.executable, "-c", CHECK], capture_output=True).returncode:
                die(f"Бібліотеки не завантажуються: {e}")
    python = str(VENV / "Scripts/python.exe")
    if not os.path.exists(python) or subprocess.run([python, "-c", CHECK], capture_output=True).returncode:
        message("Завантажую бібліотеки. Натисни OK і зачекай кілька хвилин.")
        try:
            subprocess.run([sys.executable, "-m", "venv", "--clear", str(VENV)], check=True)
            subprocess.run([python, "-m", "pip", "install", *PACKAGES], check=True)
        except (OSError, subprocess.CalledProcessError):
            die("Не вдалося встановити бібліотеки. Перевір інтернет.")
    sys.exit(subprocess.call([python, os.path.abspath(__file__), *sys.argv[1:]]))

def make_shortcut():
    """Ярлики в меню «Пуск» і, першого разу, на робочому столі."""
    pythonw = Path(sys.executable).with_name("pythonw.exe")  # без вікна консолі
    script = """$ErrorActionPreference = 'Stop'
$menu = Join-Path ([Environment]::GetFolderPath('Programs')) 'OpenVoice.lnk'
$links = @($menu)
if (-not (Test-Path $menu)) { $links += Join-Path ([Environment]::GetFolderPath('Desktop')) 'OpenVoice.lnk' }
$shell = New-Object -ComObject WScript.Shell
foreach ($path in $links) {
  $link = $shell.CreateShortcut($path)
  $link.TargetPath = $env:OV_PYTHON
  $link.Arguments = '"' + $env:OV_SCRIPT + '"'
  $link.WorkingDirectory = Split-Path $env:OV_SCRIPT
  $link.Save()
}"""
    env = {**os.environ, "OV_PYTHON": str(pythonw), "OV_SCRIPT": os.path.abspath(__file__)}
    try:
        result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                                env=env, capture_output=True, creationflags=0x08000000)
        if result.returncode:
            print("Не вдалося створити ярлик:", result.stderr.decode(errors="replace"))
    except OSError as e:
        print("Не вдалося створити ярлик:", e)


if __name__ == "__main__":
    bootstrap()

import json
import signal
import wave
from collections import deque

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


# назва: (категорія, картинка, колір, опис, параметри)
# параметри: півтони, «робот» Гц, луна, рація, спотворення, тремтіння, приглушення (до 64)
CATALOG = {
    "Звичайний": ("Люди", "🙂", "#64748b", "Твій власний голос без змін", (0,0,0,0,1,0,0)),
    "Дитина": ("Люди", "🧒", "#f59e0b", "Високий і дзвінкий дитячий голосок", (6,0,0,0,1,0,0)),
    "Бабуся": ("Люди", "👵", "#ec4899", "Тремтячий голос: «Ти поїв, онучку?»", (3,0,0,0,1,0.9,5)),
    "Дідусь": ("Люди", "👴", "#a16207", "Хрипкий низький бурчун", (-3,0,0,0,1.5,0.7,8)),
    "Тоненький": ("Люди", "🎀", "#d946ef", "Трохи вищий за твій", (4,0,0,0,1,0,0)),
    "Бас": ("Люди", "🧔", "#1d4ed8", "Глибокий солідний голос", (-4,0,0,0,1,0,0)),
    "Переляканий": ("Люди", "😱", "#7c3aed", "Голос тремтить від жаху", (2,0,0,0,1,1.8,0)),
    "Сонний": ("Люди", "😴", "#475569", "Глухий, ніби щойно з ліжка", (-2,0,0,0,1,0.3,14)),
    "Бурундук": ("Тварини", "🐿", "#ea580c", "Дуже швидкий і писклявий", (10,0,0,0,1,0,0)),
    "Мишеня": ("Тварини", "🐭", "#db2777", "Найтонший писк", (12,0,0,0,1,0,0)),
    "Комар": ("Тварини", "🦟", "#65a30d", "Настирливе дзижчання", (12,0,0,0,2,1.5,0)),
    "Папуга": ("Тварини", "🦜", "#16a34a", "Різкий крикливий голос", (8,0,0,0,3,0.4,0)),
    "Дракон": ("Фентезі", "🐉", "#b91c1c", "Величезний рик із луною", (-10,0,0.35,0,3,0,4)),
    "Демон": ("Фентезі", "😈", "#991b1b", "Зловісний голос із пекла", (-8,35,0.25,0,3,0,0)),
    "Орк": ("Фентезі", "👹", "#4d7c0f", "Грубий хрипкий воїн", (-6,0,0,0,4,0,6)),
    "Гном": ("Фентезі", "🍄", "#c2410c", "Маленький буркотун", (4,0,0,0,2,0,7)),
    "Велетень": ("Фентезі", "🗿", "#57534e", "Повільний важкий бас", (-7,0,0.15,0,1,0,6)),
    "Привид": ("Фентезі", "👻", "#6366f1", "Примарне завивання", (2,0,0.65,0,1,1,10)),
    "Зомбі": ("Фентезі", "🧟", "#3f6212", "Глухе хрипіння", (-5,0,0,0,2.5,1.2,16)),
    "Робот": ("Фантастика", "🤖", "#0891b2", "Металевий механічний голос", (0,60,0,0,1,0,0)),
    "Кіборг": ("Фантастика", "🦾", "#334155", "Низький напівмашинний", (-3,90,0,0,2,0,0)),
    "Прибулець": ("Фантастика", "👽", "#059669", "Дивний інопланетний тембр", (5,180,0.2,0,1,0.5,0)),
    "Астронавт": ("Фантастика", "🚀", "#4338ca", "Зв'язок із орбітою", (0,0,0.3,1,3,0,0)),
    "Печера": ("Ефекти", "🦇", "#44403c", "Гучна луна", (0,0,0.55,0,1,0,0)),
    "Під водою": ("Ефекти", "🐠", "#0369a1", "Булькання з глибини", (-2,0,0.2,0,1,1.8,40)),
    "За стіною": ("Ефекти", "🧱", "#9a3412", "Ледь чути сусіда", (0,0,0,0,1,0,60)),
    "Рація": ("Ефекти", "📻", "#166534", "«Прийом, як чути?»", (0,0,0,1,4,0,0)),
    "Мегафон": ("Ефекти", "📢", "#be123c", "Гучно й перевантажено", (0,0,0.1,1,8,0,0)),
    "Телефон": ("Ефекти", "📞", "#0f766e", "Вузький звук зі слухавки", (0,0,0,1,1.2,0,0)),
    "П'яничка": ("Приколи", "🥴", "#a21caf", "Голос гуляє туди-сюди", (-1,0,0.1,0,1,0,8,"drunk")),
    "Йодль": ("Приколи", "🏔", "#0284c7", "Стрибає між низьким і високим", (1,0,0.2,0,1,0,0,"yodel")),
    "Зажована платівка": ("Приколи", "💿", "#52525b", "Повторює шматочки слів", (0,0,0,0,1,0,0,"stutter")),
    "8-біт герой": ("Приколи", "👾", "#7e22ce", "Як зі старої ігрової приставки", (3,0,0,0,1,0,0,"8bit")),
    "Хор": ("Приколи", "🎶", "#b45309", "Співаєш одразу трьома голосами", (0,0,0.25,0,1,0,0,"chorus")),
    "Вентилятор": ("Приколи", "🌀", "#0e7490", "«А-а-а» перед вентилятором", (0,0,0,0,1,0,0,"fan")),
    "Гелій": ("Приколи", "🎈", "#e11d48", "Наче вдихнув із кульки", (8,0,0,0,1,0,0,"")),
    "Коза": ("Приколи", "🐐", "#78716c", "Бе-е-е-кання замість мови", (4,0,0,0,1.5,2.5,0,"")),
    "Качка": ("Приколи", "🦆", "#ca8a04", "Крякаючий носовий голос", (7,0,0,1,6,0,0,"")),
    "Жабка": ("Приколи", "🐸", "#15803d", "Квакуча вібрація", (-2,35,0,0,2,0,6,"")),
    "Оперна діва": ("Приколи", "🎭", "#9d174d", "Вібрато на весь зал", (5,0,0.4,0,1,1.3,0,"")),
    "Великий Начальник": ("Приколи", "👔", "#1e3a8a", "Поважний бас на нараді", (-3,0,0.08,0,2,0,0,"")),
    "Оголошення на вокзалі": ("Приколи", "🚉", "#374151", "«Увага!..» і нічого не зрозуміло", (0,0,0.5,1,3,0,3,"")),
    "Жінка": ("Люди", "👩", "#be185d", "Вищий м'який жіночий тембр", (5,0,0,0,1,0,3,"")),
    "Шепіт": ("Люди", "🤫", "#4b5563", "Таємничий шепіт", (0,0,0,0,1,0,0,"whisper")),
    "Герой платформера": ("Приколи", "🕹", "#dc2626", "Бадьорий писк зі стрибками", (7,0,0,0,1,0.3,0,"yodel")),
    "Тактична рація": ("Ігри", "🎯", "#3f6212", "Команда в бою: шипіння і тріск", (-2,0,0,1,5,0,0,"shh")),
    "Командир штурму": ("Ігри", "🪖", "#365314", "Суворий бас по рації", (-4,0,0,1,4,0,0,"")),
    "Шикалка": ("Мікрофон", "🐍", "#047857", "Постійне «ш-ш-ш» поверх голосу", (0,0,0,0,1,0,0,"shh")),
    "Найгірший мікрофон": ("Мікрофон", "💥", "#b91c1c", "Перевантаження, шум і тріск", (0,0,0,0,18,0,0,"badmic")),
    "Лагаючий зв'язок": ("Мікрофон", "📶", "#6b7280", "Голос пропадає шматками", (0,0,0,0,1.5,0,0,"lag")),
    "Вітер у мікрофон": ("Мікрофон", "🌬", "#0369a1", "Ніби говориш надворі в бурю", (0,0,0,0,1,0,0,"wind")),
    "Фонить провід": ("Мікрофон", "🔌", "#854d0e", "Гудіння дешевого кабелю", (0,0,0,0,2,0,0,"hum")),
    "Стара платівка": ("Ефекти", "🎙", "#78350f", "Потріскування з минулого", (0,0,0,1,1.5,0,0,"vinyl")),
    "Цензура": ("Приколи", "🔇", "#111827", "Раптові «піііп» посеред фрази", (0,0,0,0,1,0,0,"beep")),
    "Гелікоптер": ("Приколи", "🚁", "#166534", "Голос рубають лопаті", (-2,0,0,0,1,2,8,"fan")),
    "Скрекіт комахи": ("Тварини", "🦗", "#4d7c0f", "Тріскучий стрекіт", (9,110,0,0,2,0,0,"8bit")),
}
PRESETS = {name: v[4] for name, v in CATALOG.items()}


class Effects:
    def __init__(self):
        self.pitch = Pitch()
        self.t = 0
        self.echo = np.zeros(int(RATE * 0.18))
        self.epos = 0
        self.third, self.fifth = Pitch(), Pitch()  # для хору
        self.held = np.zeros(3600)  # для платівки
        self.hist = np.zeros(64)    # для приглушення
        self.low = np.zeros(11)   # хвости фільтрів рації
        self.high = np.zeros(119)

    def __call__(self, x, semitones, ring, echo, radio, drive, tremor, muffle, fx=""):
        wobble = np.sin(2 * np.pi * 6 * self.t / RATE)  # тремтіння голосу, 6 Гц
        bend = tremor * wobble
        if fx == "drunk":
            bend += 3 * np.sin(2 * np.pi * 0.7 * self.t / RATE)
        elif fx == "yodel":
            bend += 6 * (self.t // (RATE // 4) % 2)
        x = x.astype(np.float64)
        y = self.pitch(x, semitones + bend)
        high, low = self.third(x, 4), self.fifth(x, -5)  # буфери завжди свіжі
        if fx == "chorus":
            y = (y + high + low) / 2
        n = len(y)
        if ring:
            y = y * np.sin(2 * np.pi * ring * (self.t + np.arange(n)) / RATE) * 1.4
        if tremor:
            y = y * (1 + 0.2 * tremor * np.sin(2 * np.pi * 6 * (self.t + np.arange(n)) / RATE))
        self.t += n
        clock = self.t - n + np.arange(n)
        if fx == "8bit":
            y = np.round(y[np.arange(n) // 8 * 8] * 10) / 10
        elif fx == "fan":
            y = y * np.where(np.sin(2 * np.pi * 16 * clock / RATE) > 0, 1.0, 0.25)
        elif fx == "stutter":
            size, pos = len(self.held), clock % (RATE // 2)
            first = pos < size
            self.held[pos[first]] = y[first]
            again = (pos >= size) & (pos < 3 * size)
            y = y.copy()
            y[again] = self.held[pos[again] % size]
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
        noise = np.random.uniform(-1, 1, n)
        loud = np.abs(x).max()  # шум «за голосом»
        if fx == "whisper":
            y = noise * np.abs(y) * 2.2
        elif fx == "shh":
            y = y + noise * np.where(clock % RATE < RATE * 0.4, 0.12, 0.03)
        elif fx == "badmic":
            y = y * 3 + noise * 0.04 + (np.random.random(n) > 0.998) * noise
        elif fx == "lag":
            y = y * np.where(clock % 14000 < 9000, 1.0, 0.0)
        elif fx == "wind":
            gust = np.convolve(np.random.uniform(-1, 1, n + 63), np.ones(64) / 64, "valid")
            y = y + gust * (1.2 + np.sin(2 * np.pi * 0.4 * clock / RATE))
        elif fx == "hum":
            y = y + 0.07 * np.sign(np.sin(2 * np.pi * 50 * clock / RATE))
        elif fx == "vinyl":
            y = y + (np.random.random(n) > 0.9993) * noise * 0.8 + noise * 0.008
        elif fx == "beep" and loud > 0.02:
            tone = 0.25 * np.sin(2 * np.pi * 1000 * clock / RATE)
            y = np.where(clock % (RATE * 3) > RATE * 2.5, tone, y)
        if drive > 1:
            y = np.tanh(y * drive) / np.tanh(drive) * 0.7
        idx = (self.epos + np.arange(n)) % len(self.echo)
        y = y + self.echo[idx] * echo
        self.echo[idx] = y
        self.epos = (self.epos + n) % len(self.echo)
        return np.clip(y, -1, 1).astype(np.float32)


def devices(kind):
    """Пристрої звукової системи: {назва: номер}."""
    import sounddevice as sd
    apis = [i for i, a in enumerate(sd.query_hostapis()) if "WASAPI" in a["name"]]
    return {d["name"]: i for i, d in enumerate(sd.query_devices())
            if d["hostapi"] in apis and d[f"max_{kind}_channels"] > 0}


def mix(clips, frames):
    """Змішує звуки саундборду та прибирає ті, що закінчилися."""
    out = np.zeros(frames, "float32")
    for clip in list(clips):
        part = clip[0][clip[1]:clip[1] + frames]
        out[:len(part)] += part
        clip[1] += frames
        if clip[1] >= len(clip[0]):
            clips.remove(clip)
    return out


class Engine:
    def __init__(self):
        self.stream = self.ears = None
        self.monitor = False
        self.settings = (*PRESETS["Звичайний"],)
        self.queue = deque(maxlen=4)
        self.to_cable, self.to_ears = [], []

    @property
    def running(self):
        return bool(self.stream and self.stream.active)

    def start(self, source):
        import sounddevice as sd
        cable = [i for n, i in devices("output").items() if n.startswith("CABLE Input")]
        if not cable:
            raise OSError(f"Не знайдено віртуальний кабель. Встанови його з {CABLE_URL} і перезавантаж комп'ютер.")
        fx = Effects()

        def process(indata, outdata, frames, time_info, status):
            voice = fx(indata[:, 0].copy(), *self.settings)
            if self.monitor:
                self.queue.append(voice)
            outdata[:] = np.clip(voice + mix(self.to_cable, frames), -1, 1)[:, None]

        def listen(outdata, frames, time_info, status):
            voice = self.queue.popleft() if self.queue else 0
            outdata[:] = np.clip(voice + mix(self.to_ears, frames), -1, 1)[:, None]

        common = dict(samplerate=RATE, blocksize=BLOCK, dtype="float32")
        self.stream = sd.Stream(device=(devices("input")[source], cable[0]), channels=(1, 2),
                                callback=process, extra_settings=sd.WasapiSettings(auto_convert=True), **common)
        self.ears = sd.OutputStream(channels=2, callback=listen, device=next(
            a["default_output_device"] for a in sd.query_hostapis() if "WASAPI" in a["name"]),
            extra_settings=sd.WasapiSettings(auto_convert=True), **common)
        self.stream.start()
        self.ears.start()

    def listen(self, on):
        self.monitor = on
        self.queue.clear()

    def stop(self):
        for stream in (self.stream, self.ears):
            if stream:
                stream.close()
        self.stream = self.ears = None
        self.queue.clear()
        self.to_cable.clear()
        self.to_ears.clear()


# ---------- Саундборд ----------
DATA = Path.home() / ".local/share/openvoice"
KEYS_FILE = Path.home() / ".config/openvoice/soundboard.json"
FORMATS = (".wav", ".ogg", ".flac", ".mp3")


ICONS = {"Гудок": "📣", "Бадум-тсс": "🥁", "Сумний тромбон": "🎺", "Перемога": "🏆", "Пук": "💨",
         "Піп": "🔇", "Неправильно": "❌", "Правильно": "✅", "Лазер": "🔫", "Пружина": "🌀",
         "Цвіркуни": "🦗", "Оплески": "👏"}


def make_sounds():
    """Вбудовані звуки синтезуються кодом, сторонніх файлів немає."""
    rng = np.random.default_rng(7)

    def time_axis(d):
        return np.arange(int(RATE * d)) / RATE

    def env(t, attack=0.01, release=0.05, decay=0.0):
        return (np.minimum(1, t / attack) * np.clip((t[-1] - t) / release, 0, 1)
                * np.exp(-decay * t))

    def phase(freq):
        return 2 * np.pi * np.cumsum(freq) / RATE

    def brass(f, d, vibrato=0.0, attack=0.03):
        t = time_axis(d)
        p = phase(f * (1 + vibrato * np.sin(2 * np.pi * 5.5 * t) * np.minimum(1, t / 0.3)))
        y = sum(np.sin(k * p) / k ** 1.3 for k in range(1, 9))
        return y * env(t, attack, 0.08)

    def smooth(x, n):
        return np.convolve(x, np.ones(n) / n, "same")

    def bell(f, d, decay):
        t = time_axis(d)
        return sum(a * np.sin(2 * np.pi * f * m * t) * np.exp(-decay * m * t)
                   for m, a in ((1, 1), (2.76, 0.4), (5.4, 0.15))) * env(t, 0.003)

    def hiss(d, decay):
        t = time_axis(d)
        x = rng.uniform(-1, 1, len(t))
        return (x - smooth(x, 6)) * env(t, 0.002, 0.05, decay)

    def drum(f):
        t = time_axis(0.3)
        return np.sin(phase(f * (0.6 + 0.4 * np.exp(-t * 25)))) * env(t, 0.002, 0.05, 14)

    def gap(d):
        return np.zeros(int(RATE * d))

    horn = [sum(brass(f, d, 0.01, 0.01) for f in (415, 494, 622)) for d in (0.13, 0.13, 0.8)]
    fanfare = [brass(f, 0.13) for f in (392, 523, 659)]
    chord = sum(brass(f, 0.9, 0.006) for f in (523, 659, 784))

    t = time_axis(0.7)
    rate = 95 - 45 * t / 0.7 + smooth(rng.uniform(-1, 1, len(t)), 600) * 500
    pulses = np.maximum(0, np.sin(phase(np.clip(rate, 30, 140)))) ** 6
    fart = smooth(pulses * (1 + 0.5 * rng.uniform(-1, 1, len(t))), 24) * env(t, 0.02, 0.1)
    fart -= fart.mean()

    t = time_axis(0.4)
    laser = np.sin(phase(2400 * np.exp(-t * 7) + 150)) * env(t, 0.003, 0.05, 4)
    t = time_axis(1.1)
    boing = np.sin(phase(220 + 140 * np.exp(-t * 2.5) * np.sin(2 * np.pi * 13 * t)))
    boing *= env(t, 0.005, 0.1, 2.5)
    t = time_axis(0.35)
    chirp = np.sin(2 * np.pi * 4400 * t) * np.maximum(0, np.sin(2 * np.pi * 14 * t)) ** 2 * env(t)
    claps = gap(2.8)
    for start in rng.integers(0, int(RATE * 2.6), 420):
        clap = smooth(rng.uniform(-1, 1, 500), 4) * np.exp(-np.arange(500) / 90)
        claps[start:start + 500] += clap * rng.uniform(0.2, 1)
    claps *= env(time_axis(2.8), 0.4, 0.8)
    t = time_axis(0.7)
    wrong = brass(110, 0.7, attack=0.01) + brass(117, 0.7, attack=0.01)

    sounds = {
        "Гудок": np.concatenate([horn[0], gap(0.06), horn[1], gap(0.06), horn[2]]),
        "Бадум-тсс": np.concatenate([drum(190), gap(0.02), drum(130), gap(0.05),
                                     hiss(1.0, 4) + np.pad(drum(90), (0, int(RATE * 0.7)))]),
        "Сумний тромбон": np.concatenate([brass(233, 0.42), gap(0.05), brass(220, 0.42), gap(0.05),
                                          brass(208, 0.42), gap(0.05), brass(196, 1.3, 0.035)]),
        "Перемога": np.concatenate(fanfare + [chord]),
        "Пук": fart,
        "Піп": np.sin(2 * np.pi * 1000 * time_axis(0.7)) * env(time_axis(0.7)) * 0.6,
        "Неправильно": wrong,
        "Правильно": np.concatenate([bell(1319, 0.14, 6), bell(1760, 1.0, 4)]),
        "Лазер": laser,
        "Пружина": boing,
        "Цвіркуни": np.concatenate([chirp, gap(0.25)] * 3) * 0.5,
        "Оплески": claps,
    }
    return {name: y / np.abs(y).max() * 0.85 for name, y in sounds.items()}


def sound_files():
    """{назва: шлях}: спершу вбудовані, потім свої."""
    builtin, custom = DATA / "sounds-v2", DATA / "sounds"
    builtin.mkdir(parents=True, exist_ok=True)
    custom.mkdir(parents=True, exist_ok=True)
    files = {}
    for name, y in make_sounds().items():
        path = builtin / f"{name}.wav"
        if not path.exists():
            with wave.open(str(path), "wb") as f:
                f.setparams((1, 2, RATE, 0, "NONE", ""))
                f.writeframes((np.clip(y, -1, 1) * 32767).astype(np.int16).tobytes())
        files[name] = path
    for path in sorted(custom.iterdir()):
        if path.suffix.lower() in FORMATS:
            files[path.stem] = path
    return files


class Board:
    def __init__(self, engine):
        self.engine = engine
        self.volume, self.hear = 70, True

    def play(self, path):
        if not self.engine.running:
            return False
        import soundfile
        data, rate = soundfile.read(str(path), dtype="float32", always_2d=True)
        data = data.mean(axis=1)
        if rate != RATE:  # приводимо до частоти програми
            points = np.arange(int(len(data) * RATE / rate)) * rate / RATE
            data = np.interp(points, np.arange(len(data)), data)
        data = (data * self.volume / 100).astype("float32")
        self.engine.to_cable.append([data, 0])
        if self.hear:
            self.engine.to_ears.append([data, 0])
        return True

    def stop(self):
        self.engine.to_cable.clear()
        self.engine.to_ears.clear()


def bind_keys(keys, play, windows):
    """Глобальні клавіші Windows: діють і тоді, коли активна гра."""
    import ctypes
    from ctypes import wintypes
    from PySide6.QtCore import QAbstractNativeEventFilter
    from PySide6.QtWidgets import QApplication
    user32 = ctypes.windll.user32
    mods = {"Alt": 1, "Ctrl": 2, "Shift": 4, "Meta": 8}
    special = {"Space": 32, "PgUp": 33, "PgDown": 34, "End": 35, "Home": 36, "Ins": 45, "Del": 46}
    registered = {}
    for number, (name, text) in enumerate(keys.items(), 1):
        *held, key = text.split("+")
        flags = sum(mods.get(m, 0) for m in held) | 0x4000  # без автоповтору
        if key.startswith("F") and key[1:].isdigit():
            code = 111 + int(key[1:])
        elif len(key) == 1 and key.isascii() and key.isalnum() and held:
            code = ord(key.upper())  # літери лише з Ctrl/Alt/Shift, щоб не забрати набір тексту
        else:
            code = special.get(key)
        if code and user32.RegisterHotKey(None, number, flags, code):
            registered[number] = name
        else:
            print(f"Клавіша {text} недоступна: зайнята або не підтримується")

    class Filter(QAbstractNativeEventFilter):
        def nativeEventFilter(self, kind, message):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x0312 and msg.wParam in registered:  # WM_HOTKEY
                play(registered[msg.wParam])
            return False, 0

    hook = Filter()
    QApplication.instance().installNativeEventFilter(hook)

    def undo():
        for number in registered:
            user32.UnregisterHotKey(None, number)
        QApplication.instance().removeNativeEventFilter(hook)

    return undo


KEY_HINT = "F1–F24 або Ctrl/Alt/Shift + літера (порожньо: прибрати)"
SHOW_COMMAND = False
COMMAND_HINT = ("Команду скопійовано. KDE: Параметри системи → Клавіатура → Скорочення → "
                "Додати → Команда, встав її та признач клавішу.")


def soundboard_window(board, main_window):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QKeySequence
    from PySide6.QtWidgets import (QApplication, QCheckBox, QDialog, QDialogButtonBox, QFileDialog,
                                   QFrame, QGridLayout, QHBoxLayout, QKeySequenceEdit, QLabel,
                                   QMessageBox, QPushButton, QScrollArea, QSlider, QVBoxLayout,
                                   QWidget)

    try:
        keys = json.loads(KEYS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        keys = {}
    tiles, undo = [], [lambda: None]

    class Scroll(QScrollArea):
        def resizeEvent(self, event):
            super().resizeEvent(event)
            arrange()

    win = QWidget()  # самостійне вікно зі своїм записом на панелі завдань
    win.setAttribute(Qt.WA_QuitOnClose, False)
    win.setWindowTitle("OpenVoice: саундборд")
    win.resize(1180, 780)
    layout = QVBoxLayout(win)
    layout.setContentsMargins(24, 20, 24, 20)
    layout.setSpacing(14)
    status = QLabel("Увімкни OpenVoice у головному вікні й натискай плитки.")
    status.setWordWrap(True)
    scroll = Scroll(widgetResizable=True)
    host = QWidget()
    grid = QGridLayout(host)
    grid.setSpacing(14)
    grid.setAlignment(Qt.AlignTop | Qt.AlignLeft)
    scroll.setWidget(host)

    def arrange():
        columns = max(1, scroll.viewport().width() // 214)
        for i, tile in enumerate(tiles):
            grid.removeWidget(tile)
            grid.addWidget(tile, i // columns, i % columns)

    def play(name):
        path = sound_files().get(name)
        try:
            ok = bool(path) and board.play(path)
        except (OSError, RuntimeError, ValueError) as e:
            return status.setText(f"Не вдалося відтворити «{name}»: {e}")
        status.setText(f"▶ {name}" if ok else "Спершу увімкни OpenVoice у головному вікні.")

    def save():
        KEYS_FILE.parent.mkdir(parents=True, exist_ok=True)
        KEYS_FILE.write_text(json.dumps(keys, ensure_ascii=False), encoding="utf-8")

    def bind(name):
        dialog = QDialog(win)
        dialog.setWindowTitle(name)
        box = QVBoxLayout(dialog)
        box.addWidget(QLabel(KEY_HINT))
        edit = QKeySequenceEdit(QKeySequence(keys.get(name, "")))
        edit.setClearButtonEnabled(True)
        box.addWidget(edit)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        box.addWidget(buttons)
        undo[0]()  # щоб стара клавіша не спрацювала під час вибору
        undo[0] = lambda: None
        if dialog.exec():
            seq = edit.keySequence().toString().split(", ")[0]
            for other in [n for n, k in keys.items() if k == seq]:
                del keys[other]
            keys[name] = seq
            if not seq:
                del keys[name]
            save()
        rebuild()

    def copy(name):
        command = shlex.join([sys.executable, os.path.abspath(__file__), "--play", name])
        QApplication.clipboard().setText(command)
        status.setText(COMMAND_HINT)

    def delete(name, path):
        if QMessageBox.question(win, "Видалити?", f"Видалити «{name}» назавжди?") == QMessageBox.Yes:
            path.unlink(missing_ok=True)
            keys.pop(name, None)
            save()
            rebuild()

    def button(text, action, tip="", kind=""):
        b = QPushButton(text, objectName=kind)
        b.setToolTip(tip)
        b.setCursor(Qt.PointingHandCursor)
        b.clicked.connect(lambda _=False: action())
        return b

    def rebuild():
        undo[0]()
        for tile in tiles:
            grid.removeWidget(tile)
            tile.hide()
            tile.deleteLater()
        tiles.clear()
        for name, path in sound_files().items():
            tile = QFrame(host, objectName="tile")
            tile.setFixedSize(200, 170)
            box = QVBoxLayout(tile)
            box.setContentsMargins(8, 8, 8, 8)
            box.setSpacing(6)
            short = name if len(name) <= 18 else name[:17] + "…"
            box.addWidget(button(f"{ICONS.get(name, '🎵')}\n{short}", lambda n=name: play(n),
                                 name, "sound"))
            row = QHBoxLayout()
            row.setSpacing(6)
            row.addWidget(button(keys.get(name, "⌨ Клавіша"), lambda n=name: bind(n),
                                 "Призначити клавішу", "small"), 1)
            if SHOW_COMMAND:
                row.addWidget(button("⧉", lambda n=name: copy(n),
                                     "Скопіювати команду для системної клавіші", "small"))
            if path.parent.name == "sounds":
                row.addWidget(button("✕", lambda n=name, p=path: delete(n, p), "Видалити", "small"))
            box.addLayout(row)
            tile.show()
            tiles.append(tile)
        arrange()
        undo[0] = bind_keys(keys, play, (win, main_window))

    def add():
        chosen, _ = QFileDialog.getOpenFileNames(win, "Додати звуки", str(Path.home()),
                                                 "Звуки (*.wav *.ogg *.flac *.mp3)")
        for file in map(Path, chosen):
            target, i = DATA / "sounds" / file.name, 2
            while target.stem in sound_files() or target.exists():
                target = DATA / "sounds" / f"{file.stem} {i}{file.suffix}"
                i += 1
            try:
                shutil.copy(file, target)
            except OSError as e:
                status.setText(str(e))
        rebuild()

    top = QHBoxLayout()
    title = QLabel("Саундборд")
    title.setStyleSheet("font-size: 28px; font-weight: bold;")
    top.addWidget(title)
    top.addStretch()
    top.addWidget(button("＋ Додати звук", add))
    top.addWidget(button("■ Зупинити всі", board.stop))
    volume = QSlider(Qt.Horizontal)
    volume.setRange(0, 100)
    volume.setValue(board.volume)
    volume.setMaximumWidth(360)
    volume.valueChanged.connect(lambda v: setattr(board, "volume", v))
    hear = QCheckBox("Чути звуки самому", checked=board.hear)
    hear.toggled.connect(lambda v: setattr(board, "hear", v))
    bottom = QHBoxLayout()
    for widget in (QLabel("Гучність"), volume, hear):
        bottom.addWidget(widget)
    bottom.addStretch()
    layout.addLayout(top)
    layout.addWidget(status)
    layout.addWidget(scroll, 1)
    layout.addLayout(bottom)
    rebuild()
    return win, play


STYLE = """
QWidget { background: #11111b; color: #cdd6f4; font-size: 15px; }
QLineEdit, QComboBox { background: #1e1e2e; border: 1px solid #313244; border-radius: 10px; padding: 10px; }
QPushButton, QToolButton { background: #1e1e2e; border: 2px solid transparent; border-radius: 14px; padding: 10px 16px; }
QPushButton:hover, QToolButton:hover { background: #313244; }
QPushButton:checked, QToolButton:checked { border-color: #8b6cff; background: #2b2447; }
QPushButton#start { background: #7c5cff; color: white; font-weight: bold; padding: 16px; }
QScrollArea { border: none; }
QFrame#tile { background: #1e1e2e; border-radius: 18px; }
QPushButton#sound { background: #2b2447; border-radius: 12px; font-size: 16px; min-height: 80px; padding: 4px; }
QPushButton#sound:hover { background: #3b3163; }
QPushButton#sound:pressed { background: #7c5cff; }
QPushButton#small { background: #313244; border-radius: 9px; padding: 7px; font-size: 13px; }
QScrollBar:vertical { background: transparent; width: 10px; }
QScrollBar::handle:vertical { background: #45475a; border-radius: 5px; min-height: 40px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QCheckBox::indicator { width: 18px; height: 18px; border: 2px solid #6c7086; border-radius: 5px; }
QCheckBox::indicator:checked { background: #7c5cff; border-color: #7c5cff; }
"""


def main():
    from PySide6.QtCore import QRectF, QSize, Qt, QTimer
    from PySide6.QtGui import QColor, QFont, QIcon, QLinearGradient, QPainter, QPixmap
    from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QComboBox, QGridLayout,
                                   QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
                                   QScrollArea, QSlider, QToolButton, QVBoxLayout, QWidget)

    make_shortcut()
    app = QApplication(sys.argv)
    app.setApplicationName("OpenVoice")
    app.setDesktopFileName("openvoice")
    app.setStyleSheet(STYLE)

    def fail(text):
        QMessageBox.critical(None, "OpenVoice", text)

    sources = [n for n in devices("input") if not n.startswith("CABLE")]
    if not sources:
        return fail("Мікрофон не знайдено")

    def picture(name, w, h):
        _, emoji, color, _, _ = CATALOG[name]
        pix = QPixmap(w, h)
        pix.fill(Qt.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.Antialiasing)
        grad = QLinearGradient(0, 0, w, h)
        grad.setColorAt(0, QColor(color).lighter(140))
        grad.setColorAt(1, QColor(color).darker(180))
        p.setBrush(grad)
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(QRectF(0, 0, w, h), 14, 14)
        font = QFont()
        font.setPixelSize(int(h * 0.55))
        p.setFont(font)
        p.setPen(QColor("white"))
        p.drawText(pix.rect(), Qt.AlignCenter, emoji)
        p.end()
        return pix

    engine = Engine()
    win = QWidget()
    win.setWindowTitle("OpenVoice")
    win.resize(1240, 840)
    root = QHBoxLayout(win)
    root.setContentsMargins(28, 28, 28, 28)
    root.setSpacing(28)
    left, side = QVBoxLayout(), QVBoxLayout()
    left.setSpacing(16)
    side.setSpacing(14)
    root.addLayout(left, 1)
    panel = QWidget()
    panel.setFixedWidth(320)
    panel.setLayout(side)
    side.setContentsMargins(0, 0, 0, 0)
    root.addWidget(panel)

    title = QLabel("OpenVoice")
    title.setStyleSheet("font-size: 34px; font-weight: bold;")
    search = QLineEdit(placeholderText="Пошук голосу…")
    left.addWidget(title)
    left.addWidget(search)
    tabs = QHBoxLayout()
    left.addLayout(tabs)

    preview, name_label, about = QLabel(), QLabel(), QLabel()
    name_label.setStyleSheet("font-size: 24px; font-weight: bold;")
    about.setWordWrap(True)
    about.setMinimumHeight(48)
    mic = QComboBox()
    mic.addItems(sources)
    mic.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    pitch_label = QLabel()
    slider = QSlider(Qt.Horizontal)
    slider.setRange(-12, 12)
    hear = QCheckBox("Чути себе (у навушниках)")
    hear.setEnabled(False)
    start = QPushButton("Увімкнути", objectName="start")
    for widget in (preview, name_label, about, pitch_label, slider):
        side.addWidget(widget)
    side.addStretch()
    for widget in (QLabel("Мікрофон"), mic, hear, start):
        side.addWidget(widget)

    current = ["Звичайний"]

    def apply_pitch(value):
        pitch_label.setText(f"Висота: {value:+d} півтонів")
        engine.settings = (value, *PRESETS[current[0]][1:])

    def choose(name):
        current[0] = name
        preview.setPixmap(picture(name, 320, 220))
        name_label.setText(name)
        about.setText(CATALOG[name][3])
        slider.setValue(PRESETS[name][0])
        apply_pitch(slider.value())

    host = QWidget()
    grid = QGridLayout(host)
    grid.setSpacing(14)
    grid.setAlignment(Qt.AlignTop)
    voices, cards = QButtonGroup(win), {}
    for name in CATALOG:
        card = QToolButton(text=name, checkable=True)
        card.setIcon(QIcon(picture(name, 160, 100)))
        card.setIconSize(QSize(160, 100))
        card.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        card.setFixedSize(188, 154)
        card.setToolTip(CATALOG[name][3])
        card.clicked.connect(lambda _, n=name: choose(n))
        voices.addButton(card)
        cards[name] = card

    category = ["Усі"]

    def refresh():
        area_width = max(scroll.viewport().width(), 188)
        columns = max(1, area_width // 202)
        for card in cards.values():
            grid.removeWidget(card)
            card.hide()
        shown = [n for n in CATALOG if category[0] in ("Усі", CATALOG[n][0])
                 and search.text().lower() in n.lower()]
        for i, n in enumerate(shown):
            grid.addWidget(cards[n], i // columns, i % columns)
            cards[n].show()

    def pick(cat):
        category[0] = cat
        refresh()

    group = QButtonGroup(win)
    for cat in ["Усі", *dict.fromkeys(v[0] for v in CATALOG.values())]:
        tab = QPushButton(cat, checkable=True, checked=cat == "Усі")
        tab.clicked.connect(lambda _, c=cat: pick(c))
        group.addButton(tab)
        tabs.addWidget(tab)
    tabs.addStretch()

    class Scroll(QScrollArea):
        def resizeEvent(self, event):
            super().resizeEvent(event)
            refresh()

    scroll = Scroll(widgetResizable=True)
    scroll.setWidget(host)
    left.addWidget(scroll)

    def stopped():
        board.stop()
        engine.stop()
        start.setText("Увімкнути")
        hear.setChecked(False)
        hear.setEnabled(False)
        mic.setEnabled(True)

    def toggle():
        if engine.running:
            return stopped()
        try:
            engine.start(mic.currentText())
        except Exception as e:  # помилки PortAudio
            stopped()
            return fail(str(e))
        start.setText("■ Зупинити (мікрофон CABLE Output)")
        start.setStyleSheet("")
        hear.setEnabled(True)
        mic.setEnabled(False)

    def tick():  # ловить обрив звуку та дає Python обробити Ctrl+C
        if not engine.running and engine.stream:
            stopped()

    start.clicked.connect(toggle)
    hear.toggled.connect(lambda on: engine.listen(on) if engine.running else None)
    slider.valueChanged.connect(apply_pitch)
    search.textChanged.connect(refresh)
    timer = QTimer(win)
    timer.timeout.connect(tick)
    timer.start(200)
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    signal.signal(signal.SIGTERM, lambda *_: app.quit())
    app.aboutToQuit.connect(engine.stop)

    board = Board(engine)
    sounds, play_sound = soundboard_window(board, win)
    open_board = QPushButton("🔊 Саундборд")
    open_board.clicked.connect(lambda: (sounds.show(), sounds.raise_(), sounds.activateWindow()))
    side.insertWidget(side.indexOf(start), open_board)
    app.aboutToQuit.connect(board.stop)

    cards["Звичайний"].setChecked(True)
    choose("Звичайний")
    win.show()
    app.exec()


if __name__ == "__main__":
    main()
