#!/usr/bin/env python3
"""Closes real ALSA MIDI inputs while their callback is still running.

Closing an rtmidi input joins its ALSA thread while holding the GIL. If a
callback is in flight at that moment it can never take the GIL back, and
the whole process hangs (LEDs and web interface freeze). A hang cannot be
caught inside the test process, so each scenario runs in a subprocess with
a timeout.

Needs the ALSA sequencer (/dev/snd/seq) and python-rtmidi; skipped
otherwise.
"""

import os
import subprocess
import sys
import textwrap
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TIMEOUT = 15

SETUP = """
import os
import sys
import threading
import time
sys.path.insert(0, {root!r})
import mido
from lib.midiports import MidiPorts, _close_input_safely, _refresh_port_cache, _get_cached_input_names

entered = threading.Event()


def slow_callback(msg, *args):
    entered.set()
    time.sleep(0.01)  # still in flight when close() is called


source_name = "plv-test-source-" + str(os.getpid())
source = mido.open_output(source_name, virtual=True)
_refresh_port_cache()
port_name = [name for name in _get_cached_input_names() if source_name in name][0]


def wait_for_callback(port_out):
    entered.clear()
    port_out.send(mido.Message("note_on", note=60, velocity=10))
    if not entered.wait(5):
        print("callback never ran")
        sys.exit(2)
"""


def alsa_available():
    if not os.path.exists("/dev/snd/seq"):
        return False
    try:
        import mido
        port = mido.open_output("plv-test-probe-{}".format(os.getpid()), virtual=True)
        port.close()
        return True
    except Exception:
        return False


@unittest.skipUnless(alsa_available(), "ALSA sequencer and python-rtmidi required")
class TestCloseInputWithCallbackInFlight(unittest.TestCase):
    def run_scenario(self, body):
        script = textwrap.dedent(SETUP).format(root=ROOT) + textwrap.dedent(body)
        try:
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            self.fail("process hung while closing a MIDI input with a callback in flight")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("closed", result.stdout)

    def test_close_input_safely(self):
        self.run_scenario("""
            port_in = mido.open_input(port_name, callback=slow_callback)
            time.sleep(0.1)
            wait_for_callback(source)
            _close_input_safely(port_in)
            source.close()
            print("closed")
        """)

    def test_close_input_safely_while_messages_keep_arriving(self):
        self.run_scenario("""
            stop = threading.Event()

            def send_notes():
                while not stop.is_set():
                    source.send(mido.Message("note_on", note=60, velocity=10))
                    time.sleep(0.001)

            sender = threading.Thread(target=send_notes, daemon=True)
            sender.start()
            for _ in range(20):
                port_in = mido.open_input(port_name, callback=slow_callback)
                entered.clear()
                if not entered.wait(5):
                    print("callback never ran")
                    sys.exit(2)
                _close_input_safely(port_in)
            stop.set()
            sender.join()
            source.close()
            print("closed")
        """)

    def test_piano_input_reopen(self):
        self.run_scenario("""
            class Settings:
                def get_setting_value(self, name):
                    return port_name

            midiports = MidiPorts.__new__(MidiPorts)
            midiports.usersettings = Settings()
            midiports.piano_in = None
            midiports.piano_in_name = None
            midiports.inport = None
            midiports.route_midi_message = slow_callback

            for _ in range(5):
                assert midiports._open_piano_input(port_name, sync_settings=False)
                time.sleep(0.1)
                wait_for_callback(source)
            _close_input_safely(midiports.piano_in)
            source.close()
            print("closed")
        """)


# The piano port is deleted and re-created under the same name and the same
# client:port number, the way rtpmidid does when the network peer is
# announced again. ALSA drops our subscription with the old port, so the
# input stays open but receives nothing until the visualizer notices.
RECREATE_SETUP = """
import os
import queue
import sys
import threading
import time
sys.path.insert(0, {root!r})
sys.path.insert(0, os.path.join({root!r}, "tests"))
import lib.midiports as midiports_module
from lib.midiports import (
    MidiPorts, SUBSCRIPTION_CONNECTED, SUBSCRIPTION_LOST, _close_input_safely,
    _close_port, _refresh_port_cache,
)
from alsa_seq_port import AlsaSeqPort

# unique names, so a visualizer running on this machine doesn't make our
# client ambiguous
MidiPorts.piano_input_client_name = "plv-test-piano-" + str(os.getpid())
MidiPorts.computer_input_client_name = "plv-test-computer-" + str(os.getpid())


class Settings:
    def __init__(self, values):
        self.values = values

    def get_setting_value(self, name):
        return self.values.get(name)

    def change_setting_value(self, name, value):
        self.values[name] = value


source = AlsaSeqPort("plv-test-source-" + str(os.getpid()), "MIDI 1")
address = (source.client, source.port)
_refresh_port_cache()
midiports = MidiPorts(Settings({{"piano_port": source.mido_name}}))
received = queue.Queue()
midiports.route_midi_message = lambda msg, src: received.put(msg.note)


def note_arrives(note, timeout):
    while not received.empty():
        received.get_nowait()
    source.send_note_on(note)
    try:
        return received.get(timeout=timeout) == note
    except queue.Empty:
        return False


def recreate_port():
    source.delete()
    source.create()
    assert (source.client, source.port) == address, "port came back elsewhere"


def finish():
    midiports.monitor_running = False
    midiports._thru_running = False
    _close_input_safely(midiports.piano_in)
    _close_port(midiports.piano_out)
    source.close()
    print("ok")


assert midiports.piano_in_name == source.mido_name, midiports.piano_in_name
assert note_arrives(60, 2), "no MIDI before the port was re-created"
assert midiports._subscription_state("piano") == SUBSCRIPTION_CONNECTED
"""


@unittest.skipUnless(alsa_available(), "ALSA sequencer and python-rtmidi required")
class TestPortRecreatedWithSameAddress(unittest.TestCase):
    def run_scenario(self, body):
        script = textwrap.dedent(RECREATE_SETUP).format(root=ROOT) + textwrap.dedent(body)
        try:
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            self.fail("process hung")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ok", result.stdout)

    def test_input_goes_silent_and_is_detected(self):
        self.run_scenario("""
            recreate_port()
            assert not note_arrives(61, 0.5), "ALSA kept the subscription"
            assert midiports._subscription_state("piano") == SUBSCRIPTION_LOST
            assert not midiports._piano_input_healthy()
            finish()
        """)

    def test_monitor_restores_input_within_one_cycle(self):
        self.run_scenario("""
            midiports_module.MONITOR_INTERVAL = 0.2
            midiports.start_midi_monitor()
            time.sleep(0.5)
            recreate_port()
            deadline = time.monotonic() + 2
            while not note_arrives(62, 0.1):
                assert time.monotonic() < deadline, "monitor never restored the input"
            assert midiports.lost_subscription_reopens == 1
            assert midiports._subscription_state("piano") == SUBSCRIPTION_CONNECTED
            finish()
        """)

    def test_screensaver_wake_restores_input(self):
        self.run_scenario("""
            recreate_port()
            midiports.reconnect_ports()
            assert note_arrives(63, 2), "reconnect_ports() left the input silent"
            finish()
        """)

    def test_working_input_is_not_reopened(self):
        self.run_scenario("""
            midiports_module.MONITOR_INTERVAL = 0.1
            opened = midiports.piano_in
            midiports.start_midi_monitor()
            time.sleep(1)
            midiports.reconnect_ports()
            assert midiports.piano_in is opened, "a working input was reopened"
            assert midiports.lost_subscription_reopens == 0
            assert note_arrives(64, 2)
            finish()
        """)


if __name__ == "__main__":
    unittest.main()
