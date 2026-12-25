#!/usr/bin/env python3

import sys
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import lib.midiports as midiports_module
from lib.midiports import (
    MidiPorts,
    SUBSCRIPTION_CONNECTED,
    SUBSCRIPTION_LOST,
    SUBSCRIPTION_UNKNOWN,
    _close_input_safely,
    _input_subscription_state,
    _name_alsa_client,
    _parse_alsa_clients,
    _port_address,
    _read_alsa_clients,
)


class FakeSettings:
    def __init__(self, values=None):
        self.values = dict(values or {})
        self.changed = {}

    def get_setting_value(self, name):
        return self.values.get(name)

    def change_setting_value(self, name, value):
        self.values[name] = value
        self.changed[name] = value


class FakePort:
    def close(self):
        pass


class TestMidiPortHelpers(unittest.TestCase):
    def setUp(self):
        self.ports = MidiPorts.__new__(MidiPorts)

    def test_extract_descriptive_port_name_strips_trailing_client_port(self):
        self.assertEqual(
            self.ports._extract_descriptive_port_name(
                "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:6"
            ),
            "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1",
        )

    def test_extract_descriptive_port_name_keeps_name_without_id(self):
        self.assertEqual(
            self.ports._extract_descriptive_port_name("Some Piano"),
            "Some Piano",
        )

    def test_extract_descriptive_port_name_handles_default(self):
        self.assertIsNone(self.ports._extract_descriptive_port_name("default"))

    def test_extract_descriptive_port_name_keeps_names_without_numeric_id(self):
        self.assertEqual(
            self.ports._extract_descriptive_port_name("Midi Through Port-0"),
            "Midi Through Port-0",
        )
        self.assertEqual(
            self.ports._extract_descriptive_port_name("Synth a:b"),
            "Synth a:b",
        )

    def test_extract_device_name_uses_first_token(self):
        self.assertEqual(
            self.ports._extract_device_name(
                "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:6"
            ),
            "rtpmidid",
        )

    def test_resolve_port_name_exact_match(self):
        available = ["rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:6"]
        self.assertEqual(
            self.ports._resolve_port_name(
                "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:6",
                available,
            ),
            available[0],
        )

    def test_resolve_port_name_matches_renamed_port(self):
        configured = "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:6"
        available = ["rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:9"]
        self.assertEqual(
            self.ports._resolve_port_name(configured, available),
            available[0],
        )

    def test_resolve_port_name_returns_none_when_absent(self):
        configured = "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:6"
        available = ["Midi Through-Midi Through Port-0"]
        self.assertIsNone(self.ports._resolve_port_name(configured, available))

    def test_resolve_port_name_handles_default_and_empty(self):
        self.assertIsNone(self.ports._resolve_port_name("default", ["a"]))
        self.assertIsNone(self.ports._resolve_port_name("a", []))
        self.assertIsNone(self.ports._resolve_port_name(None, ["a"]))


class TestFindAndSetPiano(unittest.TestCase):
    def setUp(self):
        self.opened_inputs = []
        self.opened_outputs = []

        def fake_open_input(name, *args, **kwargs):
            self.opened_inputs.append(name)
            return FakePort()

        def fake_open_output(name, *args, **kwargs):
            self.opened_outputs.append(name)
            return FakePort()

        self.patches = [
            patch("lib.midiports._refresh_port_cache", lambda: None),
            patch("lib.midiports.mido.open_input", side_effect=fake_open_input),
            patch("lib.midiports.mido.open_output", side_effect=fake_open_output),
            patch("lib.midiports.time.sleep", lambda *_: None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _make_instance(self, configured, available_inputs, available_outputs=None):
        if available_outputs is None:
            available_outputs = available_inputs

        instance = MidiPorts.__new__(MidiPorts)
        instance.usersettings = FakeSettings({"piano_port": configured})
        instance.piano_in = None
        instance.piano_in_name = None
        instance.piano_out = None
        instance.inport = None
        instance.playport = None

        patchers = [
            patch("lib.midiports._get_cached_input_names", return_value=list(available_inputs)),
            patch("lib.midiports._get_cached_output_names", return_value=list(available_outputs)),
        ]
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        return instance

    def test_configured_port_is_persisted_when_renamed(self):
        configured = "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:6"
        available = ["rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:9"]
        instance = self._make_instance(configured, available)

        instance.find_and_set_piano()

        self.assertEqual(instance.usersettings.values["piano_port"], available[0])
        self.assertIn(available[0], self.opened_inputs)

    def test_absent_configured_port_uses_fallback_without_changing_settings(self):
        configured = "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:6"
        available = ["Midi Through-Midi Through Port-0", "Network Export-Network Export 0"]
        instance = self._make_instance(configured, available)

        instance.find_and_set_piano()

        self.assertIsNotNone(instance.piano_in)
        self.assertEqual(instance.usersettings.values["piano_port"], configured)
        self.assertNotIn("piano_port", instance.usersettings.changed)

    def test_default_setup_discovers_and_persists_a_port(self):
        available = ["Some Piano-Some Piano MIDI 1"]
        instance = self._make_instance("default", available)

        instance.find_and_set_piano()

        self.assertEqual(instance.usersettings.values["piano_port"], available[0])
        self.assertIn(available[0], self.opened_inputs)

    def test_no_usable_port_leaves_instance_unopened(self):
        available = ["Midi Through-Midi Through Port-0"]
        instance = self._make_instance(
            "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:6",
            available,
        )

        instance.find_and_set_piano()

        self.assertIsNone(instance.piano_in)


    def test_device_name_match_does_not_persist_settings(self):
        configured = "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:6"
        available = ["rtpmidid:Network Export 128:0", "rtpmidid:arch-piano 128:1"]
        instance = self._make_instance(configured, available)

        instance.find_and_set_piano()

        self.assertIsNotNone(instance.piano_in)
        self.assertEqual(instance.usersettings.values["piano_port"], configured)
        self.assertNotIn("piano_port", instance.usersettings.changed)


class TestPianoReopen(unittest.TestCase):
    def _make_instance(self, configured, available_inputs):
        instance = MidiPorts.__new__(MidiPorts)
        instance.usersettings = FakeSettings({"piano_port": configured})
        instance.piano_in = None
        instance.piano_in_name = None
        instance.piano_out = None
        return instance

    def test_piano_needs_reopen_on_port_number_change(self):
        configured = "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:5"
        available = ["rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:4"]
        instance = self._make_instance(configured, available)
        instance.piano_in_name = "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:5"

        self.assertTrue(instance._piano_needs_reopen(available))

    def test_piano_does_not_reopen_when_port_unchanged(self):
        configured = "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:4"
        available = ["rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:4"]
        instance = self._make_instance(configured, available)
        instance.piano_in_name = "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:4"

        self.assertFalse(instance._piano_needs_reopen(available))

    def test_piano_does_not_reopen_when_configured_absent(self):
        instance = self._make_instance("default", ["rtpmidid:Network Export 128:0"])
        instance.piano_in_name = None

        self.assertFalse(instance._piano_needs_reopen(["rtpmidid:Network Export 128:0"]))


class OrderedPort:
    """Fake input that records a close() before cancel_callback() or close_port().

    Recorded rather than raised, because _close_port() swallows exceptions.
    """

    def __init__(self, calls, closed=False):
        self.calls = calls
        self.closed = closed
        self.violation = False
        self._rt = self

    def cancel_callback(self):
        self.calls.append("cancel")

    def close_port(self):
        if "cancel" not in self.calls:
            self.violation = True
        self.calls.append("close_port")

    def close(self):
        if "cancel" not in self.calls or "close_port" not in self.calls:
            self.violation = True
        self.calls.append("close")
        self.closed = True


class TestCloseInputSafely(unittest.TestCase):
    def setUp(self):
        sleep_patch = patch("lib.midiports.time.sleep")
        self.sleep = sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def test_callback_is_cancelled_before_close(self):
        calls = []
        port = OrderedPort(calls)
        _close_input_safely(port)
        self.assertEqual(calls, ["cancel", "close_port", "close"])
        self.assertFalse(port.violation)

    def test_sleeps_between_cancel_and_close(self):
        calls = []
        self.sleep.side_effect = lambda *_: calls.append("sleep")
        _close_input_safely(OrderedPort(calls))
        self.assertEqual(calls, ["cancel", "sleep", "close_port", "close"])

    def test_none_is_ignored(self):
        _close_input_safely(None)
        self.sleep.assert_not_called()

    def test_port_without_rt_is_still_closed(self):
        port = FakePort()
        closed = []
        port.close = lambda: closed.append(True)
        _close_input_safely(port)
        self.assertEqual(closed, [True])

    def test_already_closed_port_is_skipped(self):
        calls = []
        _close_input_safely(OrderedPort(calls, closed=True))
        self.assertEqual(calls, [])
        self.sleep.assert_not_called()

    def test_cancel_error_does_not_prevent_close(self):
        calls = []
        port = OrderedPort(calls)

        def fail():
            raise RuntimeError("cancel failed")

        port.cancel_callback = fail
        _close_input_safely(port)
        self.assertTrue(port.closed)


class TestReconnectPorts(unittest.TestCase):
    PORT = "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:6"
    RENUMBERED = "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:9"

    def setUp(self):
        self.patches = [
            patch("lib.midiports._refresh_port_cache", lambda: None),
            patch("lib.midiports.time.sleep", lambda *_: None),
            # no ALSA client list: subscription state is unknown
            patch("lib.midiports._read_alsa_clients", return_value=None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _make_instance(self, available_inputs, piano_in_name, piano_in, configured=PORT):
        instance = MidiPorts.__new__(MidiPorts)
        instance.usersettings = FakeSettings({"piano_port": configured})
        instance.piano_in = piano_in
        instance.piano_in_name = piano_in_name
        instance.piano_out = FakePort()
        instance.open_piano_ports = MagicMock()
        instance.open_computer_ports = MagicMock()
        instance._open_piano_output_for_input = MagicMock()

        inputs_patch = patch(
            "lib.midiports._get_cached_input_names", return_value=list(available_inputs)
        )
        inputs_patch.start()
        self.addCleanup(inputs_patch.stop)
        return instance

    def test_healthy_piano_is_not_reopened(self):
        instance = self._make_instance([self.PORT], self.PORT, OrderedPort([]))
        instance.reconnect_ports()
        instance.open_piano_ports.assert_not_called()
        instance.open_computer_ports.assert_called_once()

    def test_renumbered_port_is_reopened(self):
        instance = self._make_instance([self.RENUMBERED], self.PORT, OrderedPort([]))
        instance.reconnect_ports()
        instance.open_piano_ports.assert_called_once()

    def test_missing_input_is_reopened(self):
        instance = self._make_instance([self.PORT], None, None)
        instance.reconnect_ports()
        instance.open_piano_ports.assert_called_once()

    def test_closed_input_is_reopened(self):
        instance = self._make_instance([self.PORT], self.PORT, OrderedPort([], closed=True))
        instance.reconnect_ports()
        instance.open_piano_ports.assert_called_once()

    def test_absent_configured_port_is_reopened(self):
        instance = self._make_instance([], self.PORT, OrderedPort([]))
        instance.reconnect_ports()
        instance.open_piano_ports.assert_called_once()

    def test_fallback_is_kept_while_configured_port_is_absent(self):
        instance = self._make_instance(["Other Piano 20:0"], "Other Piano 20:0", OrderedPort([]))
        instance.reconnect_ports()
        instance.open_piano_ports.assert_not_called()

    def test_configured_port_replaces_fallback_when_it_returns(self):
        instance = self._make_instance(
            ["Other Piano 20:0", self.PORT], "Other Piano 20:0", OrderedPort([])
        )
        instance.reconnect_ports()
        instance.open_piano_ports.assert_called_once()

    def test_missing_output_is_retried_without_reopening_input(self):
        instance = self._make_instance([self.PORT], self.PORT, OrderedPort([]))
        instance.piano_out = None
        instance.reconnect_ports()
        instance.open_piano_ports.assert_not_called()
        instance._open_piano_output_for_input.assert_called_once_with(self.PORT)

    def test_default_setting_keeps_healthy_discovered_port(self):
        instance = self._make_instance(
            ["Some Piano 20:0"], "Some Piano 20:0", OrderedPort([]), configured="default"
        )
        instance.reconnect_ports()
        instance.open_piano_ports.assert_not_called()

    def test_default_setting_reopens_when_discovered_port_is_gone(self):
        instance = self._make_instance(
            ["Other Piano 20:0"], "Some Piano 20:0", OrderedPort([]), configured="default"
        )
        instance.reconnect_ports()
        instance.open_piano_ports.assert_called_once()


class TestInputPortsCloseSafely(unittest.TestCase):
    PORT = "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:6"

    def setUp(self):
        self.patches = [
            patch("lib.midiports._refresh_port_cache", lambda: None),
            patch("lib.midiports._get_cached_input_names", return_value=[self.PORT]),
            patch("lib.midiports.time.sleep", lambda *_: None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_piano_reopen_closes_old_input_safely(self):
        calls = []
        old = OrderedPort(calls)
        new = OrderedPort([])
        instance = MidiPorts.__new__(MidiPorts)
        instance.usersettings = FakeSettings({"piano_port": self.PORT})
        instance.piano_in = old
        instance.piano_in_name = "old"
        instance.inport = old
        instance.route_midi_message = lambda msg, source: None

        with patch("lib.midiports.mido.open_input", return_value=new):
            self.assertTrue(instance._open_piano_input(self.PORT, sync_settings=False))

        self.assertEqual(calls, ["cancel", "close_port", "close"])
        self.assertFalse(old.violation)
        self.assertIs(instance.piano_in, new)
        self.assertIs(instance.inport, new)
        self.assertEqual(instance.piano_in_name, self.PORT)

    def test_computer_reopen_closes_old_input_safely(self):
        calls = []
        old = OrderedPort(calls)
        instance = MidiPorts.__new__(MidiPorts)
        instance.usersettings = FakeSettings({"computer_port": "default"})
        instance.computer_in = old
        instance.computer_out = None
        instance.release_forwarded_notes = lambda *args, **kwargs: None
        instance._router = MagicMock()

        instance.open_computer_ports()

        self.assertEqual(calls, ["cancel", "close_port", "close"])
        self.assertFalse(old.violation)
        self.assertIsNone(instance.computer_in)


class TestForwardPianoToComputer(unittest.TestCase):
    def _make_instance(self, mode, forward):
        instance = MidiPorts.__new__(MidiPorts)
        instance.usersettings = FakeSettings({})
        instance._midi_mode_cache = mode
        instance._forward_piano_to_computer = forward
        instance._midi_logging = False
        instance._router = MagicMock()
        instance._enqueue_for_leds = MagicMock()
        instance._maybe_forward_to_websocket = lambda msg: None
        instance._record_midi_activity = lambda: None
        instance.thru = []
        instance._queue_thru = lambda dest, msg: instance.thru.append(dest)
        return instance

    def _play(self, instance):
        import mido
        instance.route_midi_message(mido.Message("note_on", note=60, velocity=90), "piano")

    def test_light_show_does_not_forward_by_default(self):
        instance = self._make_instance("light_show", False)
        self._play(instance)
        self.assertEqual(instance.thru, [])
        instance._enqueue_for_leds.assert_called_once()

    def test_light_show_forwards_when_enabled_and_still_lights_leds(self):
        instance = self._make_instance("light_show", True)
        self._play(instance)
        self.assertEqual(instance.thru, ["computer"])
        instance._enqueue_for_leds.assert_called_once()
        instance._router.from_piano.assert_not_called()

    def test_learning_forwards_regardless_of_setting(self):
        instance = self._make_instance("learning", False)
        self._play(instance)
        self.assertEqual(instance.thru, ["computer"])
        instance._router.from_piano.assert_called_once()

    def test_setting_is_saved(self):
        instance = MidiPorts.__new__(MidiPorts)
        instance.usersettings = FakeSettings({})
        self.assertTrue(instance.set_forward_piano_to_computer(True))
        self.assertEqual(instance.usersettings.changed["forward_piano_to_computer"], "1")
        instance._refresh_forward_piano_to_computer()
        self.assertTrue(instance._forward_piano_to_computer)


# /proc/asound/seq/clients as it looked on a Raspberry Pi with the piano on
# rtpmidid port 128:6 (kernel 6.6), trimmed. {listener} is the subscription
# line of our input, left out when the connection is gone.
PIANO = "rtpmidid:Roland Digital Piano-Roland Digital Piano MIDI 1 128:6"
PIANO_CLIENT = MidiPorts.piano_input_client_name
COMPUTER = "Synthesia:Synthesia Out 131:0"
COMPUTER_CLIENT = MidiPorts.computer_input_client_name

CLIENTS_TEMPLATE = """\
Client info
  cur  clients : 6
  peak clients : 9
  max  clients : 192

Client   0 : "System" [Kernel Legacy]
  Port   0 : "Timer" (Rwe-) [In/Out]
  Port   1 : "Announce" (R-e-) [In]
    Connecting To: 128:2
Client  14 : "Midi Through" [Kernel Legacy]
  Port   0 : "Midi Through Port-0" (RWe-) [In/Out]
Client 128 : "rtpmidid" [User Legacy]
  Port   0 : "Network Export" (RWe-) [In/Out]
  Port   2 : "Announcements" (RW--) [In/Out]
    Connected From: 0:1
  Port   6 : "Roland Digital Piano-Roland Digital Piano MIDI 1" (RWe-) [In/Out]
    Connecting To: 129:0
    Connected From: 130:0
    Pool size          : 2000
    Alloc success      : 566845
    Alloc failures     : 0
Client 129 : "Piano LED Visualizer piano" [User Legacy]
  Port   0 : "RtMidi input" (-We-) [Out]
{listener}
    Pool size          : 500
    Alloc success      : 0
    Alloc failures     : 0
Client 130 : "RtMidiOut Client" [User Legacy]
  Port   0 : "RtMidi output" (R-e-) [In]
    Connecting To: 128:6[r:0]
"""

CONNECTED_TEXT = CLIENTS_TEMPLATE.format(listener="    Connected From: 128:6")
LOST_TEXT = CLIENTS_TEMPLATE.format(listener="")


class OpenPort:
    """An open input as far as the subscription check is concerned."""

    def __init__(self, name=None):
        self.name = name
        self.closed = False


class TestPortAddress(unittest.TestCase):
    def test_reads_trailing_client_port(self):
        self.assertEqual(_port_address(PIANO), (128, 6))
        self.assertEqual(_port_address("Midi Through:Midi Through Port-0 14:0"), (14, 0))

    def test_ignores_trailing_whitespace(self):
        self.assertEqual(_port_address(PIANO + "  "), (128, 6))

    def test_names_without_address(self):
        for name in (None, "", "Some Piano", "Midi Through Port-0", "128:6", "x 12:ab"):
            with self.subTest(name=name):
                self.assertIsNone(_port_address(name))


class TestParseAlsaClients(unittest.TestCase):
    def test_connected_snapshot(self):
        clients = _parse_alsa_clients(CONNECTED_TEXT)
        self.assertEqual(sorted(clients), [0, 14, 128, 129, 130])
        self.assertEqual(clients[129].name, PIANO_CLIENT)
        self.assertEqual(clients[129].ports, {0: {(128, 6)}})
        self.assertEqual(clients[128].ports[2], {(0, 1)})
        self.assertEqual(clients[128].ports[6], {(130, 0)})
        self.assertEqual(sorted(clients[128].ports), [0, 2, 6])

    def test_connecting_to_is_not_a_sender(self):
        clients = _parse_alsa_clients(CONNECTED_TEXT)
        self.assertEqual(clients[130].ports, {0: set()})
        self.assertEqual(clients[0].ports[1], set())

    def test_lost_snapshot(self):
        clients = _parse_alsa_clients(LOST_TEXT)
        self.assertEqual(clients[129].ports, {0: set()})

    def test_several_senders_with_flags(self):
        text = (
            'Client 129 : "Piano LED Visualizer piano" [User Legacy]\n'
            '  Port   0 : "RtMidi input" (-We-) [Out]\n'
            "    Connected From: 128:6[r:0], 20:0[ex], 14:0[ex][t:3]\n"
        )
        clients = _parse_alsa_clients(text)
        self.assertEqual(clients[129].ports[0], {(128, 6), (20, 0), (14, 0)})

    def test_client_names_with_colons_and_digits(self):
        text = 'Client 131 : "Port 2: rtpmidid 12:3" [User Legacy]\n'
        self.assertEqual(_parse_alsa_clients(text)[131].name, "Port 2: rtpmidid 12:3")

    def test_unexpected_input_is_skipped(self):
        self.assertEqual(_parse_alsa_clients(""), {})
        text = (
            '  Port   0 : "orphan" (RWe-) [In/Out]\n'
            "    Connected From: 1:1\n"
            "garbage\n"
            'Client  20 : "Piano" [User Legacy]\n'
            "    Connected From: 1:1\n"
            '  Port   0 : "MIDI 1" (RWe-) [In/Out]\n'
            "    Connected From: nothing here\n"
        )
        clients = _parse_alsa_clients(text)
        self.assertEqual(list(clients), [20])
        self.assertEqual(clients[20].ports, {0: set()})

    def test_read_missing_file_returns_none(self):
        self.assertIsNone(_read_alsa_clients("/nonexistent/asound/seq/clients"))

    def test_read_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(CONNECTED_TEXT)
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(_read_alsa_clients(f.name)[129].name, PIANO_CLIENT)


class TestInputSubscriptionState(unittest.TestCase):
    def state(self, text, port=None, name=PIANO, client_name=PIANO_CLIENT):
        clients = None if text is None else _parse_alsa_clients(text)
        with patch("lib.midiports._read_alsa_clients", return_value=clients) as read:
            result = _input_subscription_state(
                OpenPort() if port is None else port, name, client_name
            )
        self.read = read
        return result

    def test_connected(self):
        self.assertEqual(self.state(CONNECTED_TEXT), SUBSCRIPTION_CONNECTED)

    def test_port_recreated_with_same_address_is_lost(self):
        self.assertEqual(self.state(LOST_TEXT), SUBSCRIPTION_LOST)

    def test_connected_to_another_source_only_is_lost(self):
        text = CLIENTS_TEMPLATE.format(listener="    Connected From: 14:0")
        self.assertEqual(self.state(text), SUBSCRIPTION_LOST)

    def test_connected_on_any_of_our_ports(self):
        text = CLIENTS_TEMPLATE.format(
            listener='    Connected From: 14:0\n  Port   1 : "x" (-We-) [Out]\n'
            "    Connected From: 128:6"
        )
        self.assertEqual(self.state(text), SUBSCRIPTION_CONNECTED)

    def test_source_port_gone_is_unknown(self):
        # the port name checks handle a missing port
        text = LOST_TEXT.replace("Port   6 :", "Port   9 :")
        self.assertEqual(self.state(text), SUBSCRIPTION_UNKNOWN)

    def test_source_client_gone_is_unknown(self):
        text = LOST_TEXT.replace("Client 128 :", "Client 127 :")
        self.assertEqual(self.state(text), SUBSCRIPTION_UNKNOWN)

    def test_our_client_not_listed_is_unknown(self):
        # e.g. an rtmidi without set_client_name
        text = LOST_TEXT.replace(PIANO_CLIENT, "RtMidiIn Client")
        self.assertEqual(self.state(text), SUBSCRIPTION_UNKNOWN)

    def test_two_clients_with_our_name_is_unknown(self):
        # e.g. a second visualizer running on the same machine
        text = LOST_TEXT + (
            'Client 131 : "Piano LED Visualizer piano" [User Legacy]\n'
            '  Port   0 : "RtMidi input" (-We-) [Out]\n'
        )
        self.assertEqual(self.state(text), SUBSCRIPTION_UNKNOWN)

    def test_no_client_list_is_unknown(self):
        self.assertEqual(self.state(None), SUBSCRIPTION_UNKNOWN)
        self.assertEqual(self.state(""), SUBSCRIPTION_UNKNOWN)

    def test_port_name_without_address_is_unknown(self):
        self.assertEqual(self.state(LOST_TEXT, name="Some Piano"), SUBSCRIPTION_UNKNOWN)
        self.assertEqual(self.state(LOST_TEXT, name=None), SUBSCRIPTION_UNKNOWN)

    def test_closed_or_missing_input_is_unknown_without_reading_alsa(self):
        closed = OpenPort()
        closed.closed = True
        for port in (closed, FakePort()):
            with self.subTest(port=port):
                self.assertEqual(self.state(LOST_TEXT, port=port), SUBSCRIPTION_UNKNOWN)
                self.read.assert_not_called()
        with patch("lib.midiports._read_alsa_clients") as read:
            self.assertEqual(
                _input_subscription_state(None, PIANO, PIANO_CLIENT), SUBSCRIPTION_UNKNOWN
            )
        read.assert_not_called()


class NamedRtPort:
    def __init__(self, fail=False):
        self.closed = False
        self.names = []
        self.fail = fail
        self._rt = self

    def set_client_name(self, name):
        if self.fail:
            raise NotImplementedError("backend can't rename clients")
        self.names.append(name)

    def cancel_callback(self):
        pass

    def close_port(self):
        pass

    def close(self):
        self.closed = True


class TestClientNaming(unittest.TestCase):
    def test_names_rtmidi_client(self):
        port = NamedRtPort()
        _name_alsa_client(port, "x")
        self.assertEqual(port.names, ["x"])

    def test_naming_errors_are_ignored(self):
        _name_alsa_client(NamedRtPort(fail=True), "x")
        _name_alsa_client(FakePort(), "x")

    def test_piano_and_computer_names_differ(self):
        self.assertNotEqual(PIANO_CLIENT, COMPUTER_CLIENT)

    def test_piano_input_is_named_before_the_old_one_closes(self):
        old, new = NamedRtPort(), NamedRtPort()
        old.close = lambda: self.assertEqual(new.names, [PIANO_CLIENT])
        instance = MidiPorts.__new__(MidiPorts)
        instance.usersettings = FakeSettings({"piano_port": PIANO})
        instance.piano_in = old
        instance.piano_in_name = PIANO
        with patch("lib.midiports._get_cached_input_names", return_value=[PIANO]), patch(
            "lib.midiports.mido.open_input", return_value=new
        ), patch("lib.midiports.time.sleep"):
            self.assertTrue(instance._open_piano_input(PIANO, sync_settings=False))
        self.assertEqual(new.names, [PIANO_CLIENT])

    def test_computer_input_is_named(self):
        new = NamedRtPort()
        instance = MidiPorts.__new__(MidiPorts)
        instance.usersettings = FakeSettings({"computer_port": COMPUTER, "piano_port": PIANO})
        instance.computer_in = None
        instance.computer_out = None
        instance.release_forwarded_notes = lambda *args, **kwargs: None
        instance._router = MagicMock()
        with patch("lib.midiports._get_cached_input_names", return_value=[COMPUTER]), patch(
            "lib.midiports._get_cached_output_names", return_value=[]
        ), patch("lib.midiports.mido.open_input", return_value=new):
            instance.open_computer_ports()
        self.assertEqual(new.names, [COMPUTER_CLIENT])


def make_monitored_instance(state=SUBSCRIPTION_CONNECTED, computer_state=SUBSCRIPTION_UNKNOWN):
    instance = MidiPorts.__new__(MidiPorts)
    instance.usersettings = FakeSettings({"piano_port": PIANO, "computer_port": "default"})
    instance.piano_in = OpenPort(PIANO)
    instance.piano_in_name = PIANO
    instance.piano_out = FakePort()
    instance.computer_in = None
    instance._subscription_backoff = {}
    instance.lost_subscription_reopens = 0
    instance.open_piano_ports = MagicMock()
    instance.open_computer_ports = MagicMock()
    instance._open_piano_output_for_input = MagicMock()
    instance.states = {"piano": state, "computer": computer_state}
    instance._subscription_state = lambda role: instance.states[role]
    return instance


class TestReopenIfSubscriptionLost(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        clock = patch("lib.midiports.time.monotonic", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def test_connected_and_unknown_are_left_alone(self):
        for state in (SUBSCRIPTION_CONNECTED, SUBSCRIPTION_UNKNOWN):
            with self.subTest(state=state):
                instance = make_monitored_instance(state)
                self.assertFalse(instance._reopen_if_subscription_lost("piano"))
                instance.open_piano_ports.assert_not_called()
                self.assertEqual(instance.lost_subscription_reopens, 0)

    def test_lost_piano_is_reopened_and_logged(self):
        instance = make_monitored_instance(SUBSCRIPTION_LOST)
        with self.assertLogs(midiports_module.logger, "WARNING") as logs:
            self.assertTrue(instance._reopen_if_subscription_lost("piano"))
        instance.open_piano_ports.assert_called_once_with()
        instance.open_computer_ports.assert_not_called()
        self.assertEqual(instance.lost_subscription_reopens, 1)
        self.assertIn(PIANO, logs.output[0])

    def test_lost_computer_input_reopens_computer_ports(self):
        instance = make_monitored_instance(computer_state=SUBSCRIPTION_LOST)
        instance.computer_in = OpenPort(COMPUTER)
        self.assertTrue(instance._reopen_if_subscription_lost("computer"))
        instance.open_computer_ports.assert_called_once_with()
        instance.open_piano_ports.assert_not_called()

    def test_reopen_error_is_contained(self):
        instance = make_monitored_instance(SUBSCRIPTION_LOST)
        instance.open_piano_ports.side_effect = OSError("port vanished")
        self.assertTrue(instance._reopen_if_subscription_lost("piano"))

    def test_reopens_that_do_not_help_back_off(self):
        instance = make_monitored_instance(SUBSCRIPTION_LOST)
        reopened_at = []
        for second in range(0, 400):
            self.now = 1000.0 + second
            if instance._reopen_if_subscription_lost("piano"):
                reopened_at.append(second)
        gaps = [b - a for a, b in zip(reopened_at, reopened_at[1:])]
        self.assertEqual(reopened_at[0], 0)
        self.assertEqual(gaps[:6], [3, 6, 12, 24, 48, 60])
        self.assertTrue(all(gap == 60 for gap in gaps[5:]))

    def test_connected_resets_backoff(self):
        instance = make_monitored_instance(SUBSCRIPTION_LOST)
        for _ in range(4):
            self.assertTrue(instance._reopen_if_subscription_lost("piano"))
            self.now += 60
        instance.states["piano"] = SUBSCRIPTION_CONNECTED
        self.assertFalse(instance._reopen_if_subscription_lost("piano"))
        instance.states["piano"] = SUBSCRIPTION_LOST
        self.now += 1
        # a new drop is repaired at once, not after the old wait
        self.assertTrue(instance._reopen_if_subscription_lost("piano"))

    def test_roles_back_off_independently(self):
        instance = make_monitored_instance(SUBSCRIPTION_LOST, SUBSCRIPTION_LOST)
        instance.computer_in = OpenPort(COMPUTER)
        self.assertTrue(instance._reopen_if_subscription_lost("piano"))
        self.assertTrue(instance._reopen_if_subscription_lost("computer"))


class TestSubscriptionState(unittest.TestCase):
    def test_roles_check_their_own_input_and_client(self):
        instance = MidiPorts.__new__(MidiPorts)
        instance.piano_in = OpenPort(PIANO)
        instance.piano_in_name = PIANO
        instance.computer_in = OpenPort(COMPUTER)
        with patch("lib.midiports._input_subscription_state", return_value="x") as check:
            instance._subscription_state("piano")
            instance._subscription_state("computer")
        self.assertEqual(
            [c.args[1:] for c in check.call_args_list],
            [(PIANO, PIANO_CLIENT), (COMPUTER, COMPUTER_CLIENT)],
        )

    def test_missing_computer_input(self):
        instance = MidiPorts.__new__(MidiPorts)
        instance.computer_in = None
        self.assertEqual(instance._subscription_state("computer"), SUBSCRIPTION_UNKNOWN)


class TestHealthChecksSubscription(unittest.TestCase):
    """reconnect_ports() runs when the screensaver wakes; it must repair a
    lost subscription but still never reopen a working input."""

    def setUp(self):
        for p in (
            patch("lib.midiports._refresh_port_cache", lambda: None),
            patch("lib.midiports._get_cached_input_names", return_value=[PIANO]),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_states(self):
        for state, healthy in (
            (SUBSCRIPTION_CONNECTED, True),
            (SUBSCRIPTION_UNKNOWN, True),
            (SUBSCRIPTION_LOST, False),
        ):
            with self.subTest(state=state):
                instance = make_monitored_instance(state)
                self.assertEqual(instance._piano_input_healthy(), healthy)
                instance.reconnect_ports()
                self.assertEqual(instance.open_piano_ports.called, not healthy)

    def test_renumbered_port_is_unhealthy_whatever_alsa_says(self):
        instance = make_monitored_instance(SUBSCRIPTION_CONNECTED)
        renumbered = PIANO.replace("128:6", "128:9")
        with patch("lib.midiports._get_cached_input_names", return_value=[renumbered]):
            self.assertFalse(instance._piano_input_healthy())


class StopAfter:
    """time.sleep stand-in that ends auto_reconnect_loop after n cycles."""

    def __init__(self, instance, cycles, between=None):
        self.instance, self.cycles, self.between = instance, cycles, between
        self.count = 0

    def __call__(self, seconds):
        self.count += 1
        if self.between:
            self.between(self.count)
        if self.count >= self.cycles:
            self.instance.monitor_running = False


class TestMonitorLoop(unittest.TestCase):
    def run_loop(self, instance, cycles, inputs=(PIANO,), between=None):
        instance.monitor_running = True
        with patch("lib.midiports._refresh_port_cache", lambda: None), patch(
            "lib.midiports._get_cached_input_names", return_value=list(inputs)
        ), patch("lib.midiports.time.sleep", StopAfter(instance, cycles, between)):
            instance.auto_reconnect_loop()

    def test_working_input_is_never_reopened(self):
        instance = make_monitored_instance(SUBSCRIPTION_CONNECTED)
        self.run_loop(instance, cycles=5)
        instance.open_piano_ports.assert_not_called()
        instance.open_computer_ports.assert_not_called()

    def test_unknown_state_behaves_as_before(self):
        instance = make_monitored_instance(SUBSCRIPTION_UNKNOWN)
        self.run_loop(instance, cycles=5)
        instance.open_piano_ports.assert_not_called()

    def test_drop_with_same_name_and_number_is_repaired(self):
        instance = make_monitored_instance(SUBSCRIPTION_CONNECTED)

        def drop_then_repair(cycle):
            if cycle == 2:
                instance.states["piano"] = SUBSCRIPTION_LOST

        instance.open_piano_ports.side_effect = lambda: instance.states.update(
            piano=SUBSCRIPTION_CONNECTED
        )
        self.run_loop(instance, cycles=6, between=drop_then_repair)
        instance.open_piano_ports.assert_called_once_with()
        self.assertEqual(instance.lost_subscription_reopens, 1)
        self.assertEqual(instance._subscription_backoff, {})

    def test_renumbered_port_is_reopened_once(self):
        instance = make_monitored_instance(SUBSCRIPTION_LOST)
        renumbered = PIANO.replace("128:6", "128:9")
        self.run_loop(instance, cycles=1, inputs=[renumbered])
        # by the renumbering branch, not again by the subscription check
        instance.open_piano_ports.assert_called_once_with()
        self.assertEqual(instance.lost_subscription_reopens, 0)

    def test_lost_computer_input_is_reopened(self):
        instance = make_monitored_instance(computer_state=SUBSCRIPTION_LOST)
        instance.computer_in = OpenPort(COMPUTER)
        self.run_loop(instance, cycles=1)
        instance.open_computer_ports.assert_called_once_with()
        instance.open_piano_ports.assert_not_called()


if __name__ == "__main__":
    unittest.main()
