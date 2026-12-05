"""Automatic LED strip alignment.

The strip lights one LED at a time and the user presses the piano key under it.
From those presses we work out reverse, shift and note offsets, so that
get_note_position() lights the LED closest to each key.
"""

import math
import threading
import time
from types import SimpleNamespace

from lib.functions import get_note_position, fastColorWipe
from lib.log_setup import logger
from lib.rpi_drivers import Color

SAMPLES_WANTED = 20     # how many LEDs to light across the strip
DRIFT_TOLERANCE = 0.6   # LEDs a key may drift before a new note offset is added
WRONG_KEY_LIMIT = 0.9   # presses further than this (in keys) from the fit are mistakes
POLL_TIMEOUT = 30       # seconds without the web page asking before we give up

LIT_COLOR = Color(255, 255, 255)
PREVIEW_COLOR = Color(0, 255, 0)


def plan_sweep(led_count, leds_per_meter, wanted=SAMPLES_WANTED):
    """LED indexes to light, spread over the whole strip.

    The step avoids multiples of LEDs-per-key so the lit LEDs land on
    different parts of each key, which makes the fit more precise.
    """
    step = max(2, round(led_count / wanted))
    density = leds_per_meter / 72
    if density > 1 and density == int(density) and step % int(density) == 0:
        step += 1
    return list(range(step // 2, led_count, step))


def fit_line(points):
    """Least squares y = a*x + b for [(x, y), ...]."""
    k = len(points)
    sx = sum(x for x, _ in points)
    sy = sum(y for _, y in points)
    sxx = sum(x * x for x, _ in points)
    sxy = sum(x * y for x, y in points)
    den = k * sxx - sx * sx
    a = (k * sxy - sx * sy) / den if den else 0
    return a, (sy - a * sx) / k


def calibrate(samples, lowest, highest, led_count, leds_per_meter, tol=DRIFT_TOLERANCE):
    """Turn presses into strip settings.

    samples: [(led_index, midi_note)] for every lit LED that had a key under it.
    Returns a dict with reverse, shift and note_offsets, or None when the presses
    do not describe a strip.
    """
    # An LED just past either end of the keyboard often gets the end key pressed
    middle = [(i, n) for i, n in samples if n not in (lowest, highest)]
    if len(middle) >= 3:
        samples = middle
    if len(samples) < 3:
        return None

    a, _ = fit_line(samples)
    reverse = a < 0
    points = [(led_count - i if reverse else i, n) for i, n in samples]
    a, b = fit_line(points)
    good = [(r, n) for r, n in points if abs(n - (a * r + b)) <= WRONG_KEY_LIMIT]
    if len(good) >= 3:
        points = good
        a, b = fit_line(points)
    if a <= 0:
        return None

    density = leds_per_meter / 72
    corrections = {}
    current = None
    for note in range(lowest, highest + 1):
        target = (note - b) / a  # ideal raw LED position for this key
        base = density * (note - 20)
        if current is None or abs(math.floor(base + current) - target) > tol:
            f = math.floor(target - base)
            current = min(range(f - 2, f + 4), key=lambda c: abs(math.floor(base + c) - target))
        corrections[note] = current  # shift minus the sum of offsets for this key

    note_offsets = [[note - 1, corrections[note - 1] - corrections[note]]
                    for note in range(lowest + 1, highest + 1)
                    if corrections[note - 1] != corrections[note]]
    leds_per_key = 1 / a
    return {
        "reverse": int(reverse),
        "shift": corrections[lowest],
        "note_offsets": sorted(note_offsets, reverse=True),
        "presses_used": len(points),
        "leds_per_key": round(leds_per_key, 2),
        # a full size key is about 13.7 mm wide at the back
        "suggested_leds_per_meter": round(leds_per_key / 0.0137) if abs(leds_per_key / density - 1) > 0.2 else None,
    }


class LedCalibration:
    """Steps: press lowest key, press highest key, then press the key under each lit LED."""

    def __init__(self, ledstrip, ledsettings, usersettings):
        self.ledstrip = ledstrip
        self.ledsettings = ledsettings
        self.usersettings = usersettings
        self.lock = threading.Lock()
        self.active = False
        self.last_poll = time.time()
        self.reset()

    def reset(self):
        self.phase = "lowest"
        self.lowest = None
        self.highest = None
        self.queue = plan_sweep(self.ledstrip.led_number, self.ledstrip.leds_per_meter)
        self.index = 0
        self.samples = []
        self.skip_run = 0
        self.far_end = None
        self.presses = 0
        self.result = None
        self.preview_note = None
        self.history = []

    def start(self):
        with self.lock:
            self.reset()
            self.active = True
            self.last_poll = time.time()
            self.render()

    def is_listening(self):
        """True while presses should go to the calibration instead of the LEDs."""
        if self.active and time.time() - self.last_poll > POLL_TIMEOUT:
            logger.info("LED calibration cancelled, the web page stopped responding")
            self.cancel()
        return self.active

    def snapshot(self):
        state = {k: v for k, v in self.__dict__.items()
                 if k in ("phase", "lowest", "highest", "index", "skip_run", "far_end", "presses")}
        state["samples"] = list(self.samples)
        self.history.append(state)

    def on_note(self, note):
        with self.lock:
            if self.phase == "done":
                self.preview_note = note
            elif self.phase == "lowest":
                self.snapshot()
                self.presses += 1
                self.lowest = note
                self.phase = "highest"
            elif self.phase == "highest":
                if note == self.lowest:
                    return
                self.snapshot()
                self.presses += 1
                self.lowest, self.highest = sorted((self.lowest, note))
                self.phase = "sweep"
            else:
                self.snapshot()
                self.presses += 1
                self.samples.append((self.queue[self.index], note))
                self.skip_run = 0
                if self.far_end is None:
                    near_lowest = abs(note - self.lowest) <= abs(note - self.highest)
                    self.far_end = self.highest if near_lowest else self.lowest
                elif note == self.far_end:
                    self.finish()
                    return
                self.advance()
            self.render()

    def skip(self):
        """The lit LED has no key under it."""
        with self.lock:
            if self.phase != "sweep":
                return
            self.snapshot()
            self.presses += 1
            if self.samples:
                # two in a row means we ran past the keyboard; one may be a mistake
                self.skip_run += 1
                if self.skip_run >= 2:
                    self.finish()
                    return
            self.advance()
            self.render()

    def undo(self):
        with self.lock:
            if not self.history:
                return
            self.__dict__.update(self.history.pop())
            self.result = None
            self.preview_note = None
            self.render()

    def advance(self):
        self.index += 1
        if self.index >= len(self.queue):
            self.finish()

    def finish(self):
        self.phase = "done"
        self.result = calibrate(self.samples, self.lowest, self.highest,
                                self.ledstrip.led_number, self.ledstrip.leds_per_meter)
        self.render()

    def preview_position(self, note):
        """Where get_note_position would put the note with the new settings."""
        strip = SimpleNamespace(shift=self.result["shift"], reverse=self.result["reverse"],
                                leds_per_meter=self.ledstrip.leds_per_meter,
                                led_number=self.ledstrip.led_number)
        settings = SimpleNamespace(note_offsets=self.result["note_offsets"])
        return get_note_position(note, strip, settings)

    def render(self):
        strip = self.ledstrip.strip
        for i in range(strip.numPixels()):
            strip.setPixelColor(i, Color(0, 0, 0))
        if self.phase == "sweep":
            strip.setPixelColor(self.queue[self.index], LIT_COLOR)
        elif self.phase == "done" and self.result and self.preview_note is not None:
            position = self.preview_position(self.preview_note)
            if 0 <= position < strip.numPixels():
                strip.setPixelColor(position, PREVIEW_COLOR)
        strip.show()

    def apply(self):
        with self.lock:
            if not self.result:
                return False
            self.ledstrip.change_reverse(self.result["reverse"], True)
            self.ledstrip.change_shift(self.result["shift"], True)
            self.ledsettings.note_offsets = self.result["note_offsets"]
            self.usersettings.change_setting_value("note_offsets", self.ledsettings.note_offsets)
            logger.info(f"LED calibration saved: {self.result}")
            self.stop()
            return True

    def cancel(self):
        with self.lock:
            self.stop()

    def stop(self):
        self.active = False
        self.phase = "lowest"
        fastColorWipe(self.ledstrip.strip, True, self.ledsettings)

    def status(self):
        """State for the web page; also keeps the lit LED on if something else drew over it."""
        with self.lock:
            self.last_poll = time.time()
            if self.active:
                self.render()
            return {
                "active": self.active,
                "phase": self.phase,
                "led": self.queue[self.index] if self.phase == "sweep" else None,
                "step": self.index + 1,
                "steps": len(self.queue),
                "presses": self.presses,
                "lowest": self.lowest,
                "highest": self.highest,
                "can_undo": bool(self.history),
                "result": self.result,
            }
