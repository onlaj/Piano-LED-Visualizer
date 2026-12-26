import mido
import queue
import re
import time
import threading
from collections import deque, namedtuple
from lib.learning_router import TO_LEDS, TO_PIANO, LearningRouter
from lib.log_setup import logger

# Cache for MIDI port names to avoid repeated slow scans
_cached_input_names = None
_cached_output_names = None
_cache_lock = threading.Lock()


def _get_cached_input_names():
    """Get input port names, using cache if available."""
    global _cached_input_names
    with _cache_lock:
        if _cached_input_names is None:
            try:
                _cached_input_names = mido.get_input_names()
            except Exception as e:
                logger.warning(f"Failed to get input names: {e}")
                _cached_input_names = []
        return _cached_input_names.copy()


def _get_cached_output_names():
    """Get output port names, using cache if available."""
    global _cached_output_names
    with _cache_lock:
        if _cached_output_names is None:
            try:
                _cached_output_names = mido.get_output_names()
            except Exception as e:
                logger.warning(f"Failed to get output names: {e}")
                _cached_output_names = []
        return _cached_output_names.copy()


def _refresh_port_cache():
    """Refresh the cached port names."""
    global _cached_input_names, _cached_output_names
    with _cache_lock:
        try:
            _cached_input_names = mido.get_input_names()
        except Exception as e:
            logger.warning(f"Failed to refresh input names: {e}")
            _cached_input_names = []
        try:
            _cached_output_names = mido.get_output_names()
        except Exception as e:
            logger.warning(f"Failed to refresh output names: {e}")
            _cached_output_names = []


def _close_input_safely(port):
    """Close an rtmidi input without deadlocking on a running callback.

    close() joins the ALSA input thread while holding the GIL, so a callback
    that is still running can never finish and the process hangs. Cancel the
    callback first and sleep (which releases the GIL) so it can drain, then
    close the rtmidi port directly: mido's close() registers its callback
    wrapper again before closing, so with input still arriving a new callback
    could be running during the join. A callback blocked for longer than the
    sleep can still hang the close.
    """
    if port is None or getattr(port, "closed", False):
        return
    try:
        # not "port.callback = None": mido re-registers its wrapper there
        port._rt.cancel_callback()
    except Exception:
        pass
    time.sleep(0.05)
    try:
        port._rt.close_port()
    except Exception:
        pass
    _close_port(port)


def _close_port(port):
    if port is None:
        return
    try:
        port.close()
    except Exception:
        pass


# Detecting an input that ALSA silently disconnected
#
# Deleting an ALSA port also deletes every subscription to it. rtpmidid
# deletes and re-creates its ports whenever the network peer is announced
# again, and the new port can be back within a second under the same name
# and the same client:port number. Our input is then still open, its name
# still matches, but nothing reaches it any more. Port names can't tell
# these cases apart, so we read the subscriptions from ALSA's client list.
# To find our own client in that list we give it a name of our own.

ALSA_SEQ_CLIENTS_PATH = "/proc/asound/seq/clients"

SUBSCRIPTION_CONNECTED = "connected"
SUBSCRIPTION_LOST = "lost"
SUBSCRIPTION_UNKNOWN = "unknown"

MONITOR_INTERVAL = 3  # seconds between auto_reconnect_loop checks
SUBSCRIPTION_RETRY_MAX = 60  # longest wait between reopens that don't help

# ports: {port number: set of (client, port) addresses it receives from}
AlsaClient = namedtuple("AlsaClient", "name ports")

_CLIENT_LINE = re.compile(r'^Client\s+(\d+)\s*:\s*"(.*)"')
_PORT_LINE = re.compile(r"^\s+Port\s+(\d+)\s*:")
_CONNECTED_FROM_LINE = re.compile(r"^\s+Connected From:(.*)$")
_ADDRESS = re.compile(r"(\d+):(\d+)")
_ADDRESS_FLAGS = re.compile(r"\[[^\]]*\]")  # timestamping "[r:0]" or "[t:1]", exclusive "[ex]"
_TRAILING_ADDRESS = re.compile(r"\s(\d+):(\d+)$")


def _port_address(port_name):
    """Return (client, port) from the trailing "client:port" of a port name.

    mido lists ALSA ports as "<client>:<port name> <client id>:<port id>".
    Returns None for names without that suffix.
    """
    if not port_name:
        return None
    match = _TRAILING_ADDRESS.search(port_name.rstrip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _parse_alsa_clients(text):
    """Parse ALSA's sequencer client list into {client id: AlsaClient}.

    Keeps only what the subscription check needs: client names, their
    ports, and the senders each port receives from ("Connected From").
    Lines it doesn't know are skipped.
    """
    clients = {}
    ports = None
    senders = None
    for line in text.splitlines():
        match = _CLIENT_LINE.match(line)
        if match:
            ports = {}
            senders = None
            clients[int(match.group(1))] = AlsaClient(match.group(2), ports)
            continue
        match = _PORT_LINE.match(line)
        if match and ports is not None:
            senders = set()
            ports[int(match.group(1))] = senders
            continue
        match = _CONNECTED_FROM_LINE.match(line)
        if match and senders is not None:
            addresses = _ADDRESS_FLAGS.sub("", match.group(1))
            senders.update((int(c), int(p)) for c, p in _ADDRESS.findall(addresses))
    return clients


def _read_alsa_clients(path=ALSA_SEQ_CLIENTS_PATH):
    """Read ALSA's client list; None if unavailable (no ALSA sequencer, not Linux)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return _parse_alsa_clients(f.read())
    except OSError:
        return None


def _name_alsa_client(port, name):
    """Name the ALSA client behind an rtmidi port so we can find it later."""
    try:
        port._rt.set_client_name(name)
    except Exception as e:
        # the subscription check then reports unknown for this port
        logger.debug(f"Can't name MIDI client {name!r}: {e}")


def _input_subscription_state(port, port_name, client_name):
    """Whether ALSA still delivers port_name to our input named client_name.

    Returns SUBSCRIPTION_CONNECTED or SUBSCRIPTION_LOST, or
    SUBSCRIPTION_UNKNOWN when it can't tell: the input isn't open, the
    client list can't be read, the source port isn't listed (it's gone, which
    the port name checks handle), or our client isn't found exactly once.
    Callers treat unknown like connected, so without ALSA nothing changes.
    """
    if port is None or getattr(port, "closed", True):
        return SUBSCRIPTION_UNKNOWN
    source = _port_address(port_name)
    if source is None:
        return SUBSCRIPTION_UNKNOWN
    clients = _read_alsa_clients()
    if not clients:
        return SUBSCRIPTION_UNKNOWN
    source_client = clients.get(source[0])
    if source_client is None or source[1] not in source_client.ports:
        return SUBSCRIPTION_UNKNOWN
    ours = [client for client in clients.values() if client.name == client_name]
    if len(ours) != 1:
        return SUBSCRIPTION_UNKNOWN
    if any(source in senders for senders in ours[0].ports.values()):
        return SUBSCRIPTION_CONNECTED
    return SUBSCRIPTION_LOST


class MidiPorts:
    # ALSA client names of our inputs, see _input_subscription_state
    piano_input_client_name = "Piano LED Visualizer piano"
    computer_input_client_name = "Piano LED Visualizer computer"

    def __init__(self, usersettings):
        self.usersettings = usersettings
        # queue items: (msg, timestamp, source)
        self.midifile_queue = deque(maxlen=500)
        self.midi_queue = deque(maxlen=1000)
        self.websocket_midi_queue = deque(maxlen=1000)
        self.drop_counter = 0
        self.last_activity = 0
        self.midi_activity_event = threading.Event()

        self.piano_in = None
        self.piano_in_name = None
        self.piano_out = None
        self.computer_in = None
        self.computer_out = None
        # old names still used elsewhere
        self.inport = None
        self.playport = None

        self.midipending = None
        self.midi_monitor_thread = None
        self.monitor_running = False
        # role -> (failed reopens in a row, time of the next allowed reopen)
        self._subscription_backoff = {}
        self.lost_subscription_reopens = 0
        self.menu = None
        self.portname = "piano"

        # never port.send() from the RtMidi callback - stalls ALSA
        # (note_on only shows up when note_off arrives)
        self._thru_queue = queue.Queue(maxsize=2000)
        self._thru_running = True
        self._thru_thread = threading.Thread(
            target=self._thru_loop, name="midi-thru", daemon=True
        )
        self._router = LearningRouter()
        self._midi_mode_cache = "light_show"
        self._suppress_computer_control = True
        self._forward_piano_to_computer = False
        self._midi_logging = False

        try:
            _get_cached_input_names()
        except Exception:
            logger.warning(
                "First access to mido failed.  Possibly from known issue: "
                "https://github.com/SpotlightKid/python-rtmidi/issues/138"
            )

        self.migrate_port_settings()
        self._midi_mode_cache = self.get_midi_mode()
        self._refresh_suppress_computer_control()
        self._refresh_forward_piano_to_computer()
        self._refresh_midi_logging()
        self._thru_thread.start()
        self.setup_ports()

    def migrate_port_settings(self):
        """Copy old input/play/secondary settings onto piano/computer/midi_mode if needed."""
        play = self.usersettings.get_setting_value("play_port")
        inp = self.usersettings.get_setting_value("input_port")
        secondary = self.usersettings.get_setting_value("secondary_input_port")

        piano = self.usersettings.get_setting_value("piano_port")
        if not piano or piano == "default":
            # play_port was usually the piano
            if play and play != "default":
                self.usersettings.change_setting_value("piano_port", play)
            elif inp and inp != "default":
                self.usersettings.change_setting_value("piano_port", inp)

        computer = self.usersettings.get_setting_value("computer_port")
        if not computer or computer == "default":
            if secondary and secondary != "default":
                self.usersettings.change_setting_value("computer_port", secondary)
            elif (
                play
                and play != "default"
                and inp
                and inp != "default"
                and self._extract_descriptive_port_name(play)
                != self._extract_descriptive_port_name(inp)
            ):
                # old synthesia setups put the peer on input_port
                self.usersettings.change_setting_value("computer_port", inp)

        mode = self.usersettings.get_setting_value("midi_mode")
        if not mode or mode == "default":
            self.usersettings.change_setting_value("midi_mode", "light_show")

    @property
    def midi_mode(self):
        """Current mode without touching settings; kept in sync by set_midi_mode."""
        return self._midi_mode_cache

    def get_midi_mode(self):
        mode = self.usersettings.get_setting_value("midi_mode") or "light_show"
        if mode not in ("light_show", "learning"):
            mode = "light_show"
        self._midi_mode_cache = mode
        return mode

    def setup_ports(self):
        self.open_piano_ports()
        self.open_computer_ports()

    def open_piano_ports(self, portname=None):
        if portname is None:
            portname = self.usersettings.get_setting_value("piano_port")

        # silence notes on the current piano before we swap or drop the port
        self.release_forwarded_notes(self.piano_out)
        self._router.reset()

        opened_in = False
        opened_out = False
        if portname and portname != "default":
            opened_in = self._open_piano_input(portname)
            opened_out = self._open_piano_output(portname)
        if not opened_in:
            self.find_and_set_piano()
        elif not opened_out and self.piano_out is None:
            # some devices use different names for in vs out
            self._recover_piano_output(portname)

        self.inport = self.piano_in
        self.playport = self.piano_out

    def open_computer_ports(self, portname=None):
        if portname is None:
            portname = self.usersettings.get_setting_value("computer_port")

        self.release_forwarded_notes()
        self._router.reset()

        _close_input_safely(self.computer_in)
        _close_port(self.computer_out)
        self.computer_in = None
        self.computer_out = None

        if not portname or portname == "default":
            return

        piano_port = self.usersettings.get_setting_value("piano_port")
        piano_desc = self._extract_descriptive_port_name(piano_port)
        computer_desc = self._extract_descriptive_port_name(portname)
        if piano_desc and computer_desc and piano_desc == computer_desc:
            logger.info("Computer port matches piano port; skipping computer open to avoid loops")
            return

        resolved_in = self._resolve_port_name(portname, _get_cached_input_names())
        if resolved_in:
            try:
                self.computer_in = mido.open_input(
                    resolved_in, callback=lambda msg: self.route_midi_message(msg, "computer")
                )
                _name_alsa_client(self.computer_in, self.computer_input_client_name)
                logger.info("Computer input loaded: " + resolved_in)
            except Exception as e:
                logger.info("Can't load computer input '{}': {}".format(resolved_in, e))
                self.computer_in = None

        resolved_out = self._resolve_port_name(portname, _get_cached_output_names())
        if resolved_out:
            try:
                self.computer_out = mido.open_output(resolved_out)
                logger.info("Computer output loaded: " + resolved_out)
            except Exception as e:
                logger.info("Can't load computer output '{}': {}".format(resolved_out, e))
                self.computer_out = None

    def _open_piano_input(self, portname, sync_settings=True):
        # Refresh the ALSA cache only when the configured name is missing.
        # Normal opens stay cheap, while stale caches and rtpmidid port
        # changes can still be recovered.
        available = _get_cached_input_names()
        resolved = self._resolve_port_name(portname, available)
        if resolved is None:
            _refresh_port_cache()
            available = _get_cached_input_names()
            resolved = self._resolve_port_name(portname, available)
        if not resolved:
            return False
        try:
            new_in = mido.open_input(
                resolved, callback=lambda msg: self.route_midi_message(msg, "piano")
            )
            _name_alsa_client(new_in, self.piano_input_client_name)
            old = self.piano_in
            self.piano_in = new_in
            self.piano_in_name = resolved
            self.inport = self.piano_in
            time.sleep(0.002)
            _close_input_safely(old)
            if sync_settings:
                self._sync_legacy_port_settings(resolved)
            logger.info("Piano input loaded: " + resolved)
            return True
        except Exception as e:
            logger.info("Can't load piano input '{}': {}".format(resolved, e))
            return False

    def _open_piano_output(self, portname):
        available = _get_cached_output_names()
        resolved = self._resolve_port_name(portname, available)
        if resolved is None:
            _refresh_port_cache()
            available = _get_cached_output_names()
            resolved = self._resolve_port_name(portname, available)
        if not resolved:
            return False
        try:
            new_out = mido.open_output(resolved)
            old = self.piano_out
            self.piano_out = new_out
            self.playport = self.piano_out
            time.sleep(0.002)
            _close_port(old)
            logger.info("Piano output loaded: " + resolved)
            return True
        except Exception as e:
            logger.info("Can't load piano output '{}': {}".format(resolved, e))
            return False

    def _recover_piano_output(self, portname):
        outputs = _get_cached_output_names()
        if not outputs:
            return False

        descriptive = self._extract_descriptive_port_name(portname)
        device = self._extract_device_name(portname)
        candidates = []
        if descriptive:
            for name in outputs:
                if descriptive in name or self._extract_descriptive_port_name(name) == descriptive:
                    candidates.append(name)
        if device:
            for name in outputs:
                if name not in candidates and device in name:
                    candidates.append(name)

        for name in candidates:
            if self._open_piano_output(name):
                return True

        logger.info(
            "Piano output still missing after input open; rediscovering piano ports"
        )
        self.find_and_set_piano()
        return self.piano_out is not None

    def find_and_set_piano(self):
        """Pick an available piano port.

        Ports matching the configured endpoint are preferred and persisted,
        including when rtpmidid has assigned a new client:port number.  If
        that endpoint is temporarily unavailable, another port may be used for
        this session without overwriting the saved setting, so the monitor can
        switch back when the configured endpoint returns.
        """
        try:
            _refresh_port_cache()
            names = _get_cached_input_names()
            logger.info("Available inputs: {}".format(names))

            configured_port = self.usersettings.get_setting_value("piano_port")
            preferred_descriptive = (
                self._extract_descriptive_port_name(configured_port)
                if configured_port and configured_port != "default"
                else None
            )
            preferred_device = (
                self._extract_device_name(configured_port)
                if configured_port and configured_port != "default"
                else None
            )

            # Prefer the configured endpoint, even if its client:port number
            # changed after an rtpmidid restart.
            candidates = []
            if preferred_descriptive:
                candidates.extend(n for n in names if preferred_descriptive in n)

            # A device name like "rtpmidid" is shared by all of its ports, so
            # a match on it alone is only used as a session fallback.
            device_candidates = []
            if not candidates and preferred_device:
                device_candidates = [
                    n
                    for n in names
                    if preferred_device in n
                    and "Through" not in n
                    and "RPi" not in n
                    and "RtMidi" not in n
                    and "USB-USB" not in n
                ]

            # An unconfigured/default setup discovers and persists a port.
            # A configured but temporarily absent setup uses a fallback only
            # for this session and leaves the saved setting untouched.
            persist_fallback = not configured_port or configured_port == "default"

            if candidates:
                for pname in candidates:
                    if self._open_piano_input(pname, sync_settings=True):
                        self.usersettings.change_setting_value("piano_port", pname)
                        self._open_piano_output_for_input(pname)
                        self._sync_legacy_port_settings(pname)
                        return

            fallback_candidates = []
            fallback_candidates.extend(device_candidates)
            fallback_candidates.extend(
                n
                for n in names
                if n not in candidates
                and n not in device_candidates
                and "Through" not in n
                and "RPi" not in n
                and "RtMidi" not in n
                and "USB-USB" not in n
            )
            for pname in fallback_candidates:
                if self._open_piano_input(pname, sync_settings=persist_fallback):
                    if persist_fallback:
                        logger.info("Discovered piano port: " + pname)
                    else:
                        logger.warning(
                            "Configured piano port {!r} is unavailable; "
                            "using {!r} for this session without changing "
                            "saved settings".format(configured_port, pname)
                        )
                    self._open_piano_output_for_input(pname)
                    if persist_fallback:
                        self.usersettings.change_setting_value("piano_port", pname)
                        self._sync_legacy_port_settings(pname)
                    return

            logger.info("No piano port found")
        except Exception as e:
            logger.info("No piano port found: {}".format(e))

    def _open_piano_output_for_input(self, pname):
        if self._open_piano_output(pname):
            return
        # look for another output name on the same device
        descriptive = self._extract_descriptive_port_name(pname)
        device = self._extract_device_name(pname)
        for out_name in _get_cached_output_names():
            if out_name == pname:
                continue
            if descriptive and (
                descriptive in out_name
                or self._extract_descriptive_port_name(out_name) == descriptive
            ):
                if self._open_piano_output(out_name):
                    break
            elif device and device in out_name:
                if self._open_piano_output(out_name):
                    break

    def _sync_legacy_port_settings(self, portname):
        """Also write the old input_port / play_port keys."""
        try:
            self.usersettings.change_setting_value("input_port", portname)
            self.usersettings.change_setting_value("play_port", portname)
        except Exception:
            pass

    def _resolve_port_name(self, configured, available_names):
        """Match a saved port name against currently available mido names."""
        if not configured or configured == "default" or not available_names:
            return None
        if configured in available_names:
            return configured

        descriptive = self._extract_descriptive_port_name(configured)
        if descriptive:
            for name in available_names:
                if descriptive in name or name.startswith(descriptive):
                    return name
            for name in available_names:
                if self._extract_descriptive_port_name(name) == descriptive:
                    return name
        return None

    def _extract_device_name(self, port_string):
        """Extract device name from a port string."""
        if not port_string or port_string == "default":
            return None

        parts = port_string.split()
        if parts:
            device_part = parts[0]
            if ":" in device_part:
                device_part = device_part.split(":")[0]
            return device_part
        return None

    def _extract_descriptive_port_name(self, port_string):
        """Port name without the trailing client:port id."""
        if not port_string or port_string == "default":
            return None

        parts = port_string.split()
        if len(parts) > 1 and _port_address(port_string) is not None:
            return " ".join(parts[:-1])

        if parts:
            last_part = parts[-1]
            if ":" in last_part and last_part.count(":") == 1:
                try:
                    int(last_part.split(":")[1])
                    parts[-1] = last_part.split(":")[0]
                    return " ".join(parts)
                except ValueError:
                    pass

        return port_string

    def add_instance(self, menu):
        self.menu = menu

    def change_port(self, port, portname):
        try:
            if port in ("piano", "inport", "playport"):
                self.usersettings.change_setting_value("piano_port", portname)
                self.open_piano_ports(portname)
                label = "piano"
            elif port == "computer":
                self.usersettings.change_setting_value("computer_port", portname)
                # also update secondary_input_port
                try:
                    self.usersettings.change_setting_value("secondary_input_port", portname)
                except Exception:
                    pass
                self.open_computer_ports(portname)
                label = "computer"
            else:
                raise ValueError("Unknown port role: " + str(port))

            if self.menu is not None:
                self.menu.render_message("Changing " + label + " to:", portname, 1500)
                self.menu.show()
        except Exception:
            if self.menu is not None:
                self.menu.render_message("Can't change " + str(port) + " to:", portname, 1500)
                self.menu.show()

    def set_midi_mode(self, mode):
        if mode not in ("light_show", "learning"):
            mode = "light_show"
        previous = self._midi_mode_cache
        # cache first so the MIDI callback thread never sees a new setting
        # with the old routing mode
        self._midi_mode_cache = mode
        self.usersettings.change_setting_value("midi_mode", mode)
        if mode == "learning":
            self.open_computer_ports()
        elif previous == "learning":
            self.release_forwarded_notes()
            self._router.reset()
        logger.info("MIDI mode set to " + mode)
        return mode

    def reload_settings(self):
        """Re-read the cached settings after they were changed behind our back."""
        self._refresh_suppress_computer_control()
        self._refresh_forward_piano_to_computer()
        self._refresh_midi_logging()
        self.set_midi_mode(self.get_midi_mode())

    def _refresh_suppress_computer_control(self):
        value = self.usersettings.get_setting_value("suppress_computer_control")
        self._suppress_computer_control = str(value) in ("1", "true", "True")

    def set_suppress_computer_control(self, enabled):
        value = "1" if enabled else "0"
        self.usersettings.change_setting_value("suppress_computer_control", value)
        self._suppress_computer_control = bool(enabled)
        return self._suppress_computer_control

    def _refresh_forward_piano_to_computer(self):
        value = self.usersettings.get_setting_value("forward_piano_to_computer")
        self._forward_piano_to_computer = str(value) in ("1", "true", "True")

    def set_forward_piano_to_computer(self, enabled):
        value = "1" if enabled else "0"
        self.usersettings.change_setting_value("forward_piano_to_computer", value)
        self._forward_piano_to_computer = bool(enabled)
        return self._forward_piano_to_computer

    def _refresh_midi_logging(self):
        value = self.usersettings.get_setting_value("midi_logging")
        self._midi_logging = str(value) in ("1", "true", "True")

    def set_midi_logging(self, enabled):
        value = "1" if enabled else "0"
        self.usersettings.change_setting_value("midi_logging", value)
        self._midi_logging = bool(enabled)
        return self._midi_logging

    def log_midi(self, msg, source):
        """Publish a message to the web MIDI monitor, when it is switched on."""
        if not self._midi_logging:
            return
        if getattr(msg, "is_meta", False):
            return
        try:
            from webinterface import app_state

            learning = getattr(app_state, "learning", None)
            if learning is None or not hasattr(learning, "socket_send"):
                return
            sink = learning.socket_send
            # trim if nobody is reading
            if len(sink) > 500:
                del sink[:250]
            sink.append("midi_event[{}] {}".format(source or "other", msg))
        except Exception:
            pass

    def _piano_input_healthy(self):
        """Whether the open piano input is the port a reopen would pick, and
        still receives from it.

        Reopening closes the old input while its callback may be running, so
        reconnect_ports() skips it unless the port is gone, renumbered, or
        ALSA dropped our subscription to it (see _input_subscription_state).
        """
        try:
            if self.piano_in is None or getattr(self.piano_in, "closed", True):
                return False
            input_names = _get_cached_input_names()
            if self.piano_in_name not in input_names:
                _refresh_port_cache()
                input_names = _get_cached_input_names()
            resolved = self._resolved_piano_port(input_names)
            if resolved is None:
                # nothing configured, or the configured port is missing and
                # a fallback is open: keep it while it is still listed
                expected = self.piano_in_name in input_names
            else:
                expected = resolved == self.piano_in_name
            return expected and self._subscription_state("piano") != SUBSCRIPTION_LOST
        except Exception:
            return False

    def _subscription_state(self, role):
        """_input_subscription_state of the "piano" or "computer" input."""
        if role == "piano":
            return _input_subscription_state(
                self.piano_in, self.piano_in_name, self.piano_input_client_name
            )
        port = self.computer_in
        return _input_subscription_state(
            port, getattr(port, "name", None), self.computer_input_client_name
        )

    def _reopen_if_subscription_lost(self, role):
        """Reopen the piano or computer ports if ALSA dropped our input's
        subscription. Returns True if it reopened.

        While reopening doesn't help, the wait between attempts doubles up to
        SUBSCRIPTION_RETRY_MAX, so the monitor doesn't reopen and log every
        few seconds forever.
        """
        state = self._subscription_state(role)
        if state == SUBSCRIPTION_CONNECTED:
            self._subscription_backoff.pop(role, None)
        if state != SUBSCRIPTION_LOST:
            return False

        failures, retry_at = self._subscription_backoff.get(role, (0, 0.0))
        now = time.monotonic()
        if now < retry_at:
            return False
        # the first reopen is immediate, later ones wait 3, 6, 12 ... 60 s
        delay = min(SUBSCRIPTION_RETRY_MAX, MONITOR_INTERVAL * 2 ** failures)
        self._subscription_backoff[role] = (failures + 1, now + delay)
        self.lost_subscription_reopens += 1

        if role == "piano":
            name, reopen = self.piano_in_name, self.open_piano_ports
        else:
            name = getattr(self.computer_in, "name", None)
            reopen = self.open_computer_ports
        label = role.capitalize()
        logger.warning(
            f"{label} input {name} no longer receives anything: ALSA dropped "
            "its connection, most likely because the port was removed and "
            "re-created under the same name. Reopening."
        )
        try:
            reopen()
        except Exception as e:
            logger.info(f"{label} reconnect raised: {e}")
        return True

    def reconnect_ports(self):
        if not self._piano_input_healthy():
            self.open_piano_ports()
        elif self.piano_out is None:
            self._open_piano_output_for_input(self.piano_in_name)
        self.open_computer_ports()

    def _enqueue_for_leds(self, msg, source):
        ts = time.perf_counter()
        q = self.midi_queue
        if q.maxlen and len(q) >= q.maxlen:
            self.drop_counter += 1
            if getattr(msg, "type", None) not in ("note_on", "note_off"):
                return
            try:
                q.popleft()
            except Exception:
                pass
        q.append((msg, ts, source))

    def _forward_to_port(self, port, msg):
        if port is None:
            return
        try:
            port.send(msg)
        except Exception as e:
            logger.debug(f"Skipping MIDI forward: {e}")

    def _queue_thru(self, destination, msg):
        # destination: "piano" or "computer"
        try:
            payload = msg.copy()
        except Exception:
            payload = msg
        try:
            self._thru_queue.put_nowait((destination, payload))
        except queue.Full:
            self.drop_counter += 1

    def _thru_loop(self):
        # runs outside the RtMidi callback so send() can't stall input
        while self._thru_running:
            try:
                destination, msg = self._thru_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if destination == "computer":
                self._forward_to_port(self.computer_out, msg)
            else:
                self._forward_to_port(self.piano_out, msg)

    def release_forwarded_notes(self, port=None):
        """Silence notes we started on the piano so none of them can hang.

        Pass the current piano port to send immediately. The thru thread
        reads piano_out at send time, so a queued off would hit the new
        device after a port swap and the old one would keep sounding.
        """
        for note in self._router.release_forwarded():
            msg = mido.Message("note_off", note=note, velocity=0)
            if port is not None:
                self._forward_to_port(port, msg)
            else:
                self._queue_thru("piano", msg)

    def _record_midi_activity(self):
        self.last_activity = time.time()
        self.midi_activity_event.set()

    def route_midi_message(self, msg, source):
        # light_show: piano -> LEDs, and to the computer if forwarding is on
        # learning: piano <-> computer thru, with the computer's light stream
        # split off to the LEDs (see lib/learning_router.py)
        learning = self.midi_mode == "learning"
        self.log_midi(msg, source)

        if source == "piano":
            if learning:
                self._router.from_piano(msg)
            if learning or self._forward_piano_to_computer:
                self._queue_thru("computer", msg)
            # in learning mode the LED queue is still needed for LearnMIDI
            # matching and recording; the processor skips the LEDs itself
            self._enqueue_for_leds(msg, "piano")
            self._maybe_forward_to_websocket(msg)
            # after queueing, so a woken loop finds the message
            self._record_midi_activity()
            return

        if source == "computer" and learning:
            route = self._router.from_computer(msg, self._suppress_computer_control)
            if route & TO_LEDS:
                self._enqueue_for_leds(msg, "computer")
                for note in self._router.take_led_offs():
                    self._enqueue_for_leds(
                        mido.Message("note_off", note=note, velocity=0),
                        "computer",
                    )
                if getattr(msg, "type", None) == "control_change":
                    self.release_forwarded_notes()
            if route & TO_PIANO:
                self._queue_thru("piano", msg)

    def _maybe_forward_to_websocket(self, msg):
        try:
            from webinterface import app_state, webinterface

            if hasattr(app_state, "practice_active") and app_state.practice_active:
                msg_type = getattr(msg, "type", "")
                if msg_type in ("note_on", "note_off"):
                    channel = getattr(msg, "channel", 0)
                    note = getattr(msg, "note", 0)
                    velocity = getattr(msg, "velocity", 0)
                    time_val = getattr(msg, "time", 0)
                    midi_string = (
                        f"midi_event{msg_type} channel={channel} note={note} "
                        f"velocity={velocity} time={time_val}"
                    )
                    if len(webinterface.websocket_midi_send) < 100:
                        webinterface.websocket_midi_send.append(midi_string)
        except Exception:
            pass

    def msg_callback(self, msg):
        # old name, still treated as piano input
        self.route_midi_message(msg, "piano")

    def add_websocket_midi_message(self, msg_string):
        """
        Parse a MIDI message string from websocket and add to websocket_midi_queue.

        Format: "midi_eventnote_on channel=0 note=60 velocity=127 time=0"
        or: "midi_eventnote_off channel=0 note=60 velocity=0 time=0"
        """
        try:
            if msg_string.startswith("midi_event"):
                msg_string = msg_string[10:]

            parts = msg_string.strip().split()
            if not parts:
                return

            msg_type = parts[0]
            if msg_type not in ("note_on", "note_off"):
                logger.debug(f"Unsupported MIDI message type from websocket: {msg_type}")
                return

            channel = 0
            note = 0
            velocity = 0
            time_val = 0

            for part in parts[1:]:
                if "=" in part:
                    key, value = part.split("=", 1)
                    try:
                        if key == "channel":
                            channel = int(value)
                        elif key == "note":
                            note = int(value)
                        elif key == "velocity":
                            velocity = int(value)
                        elif key == "time":
                            time_val = float(value)
                    except ValueError:
                        logger.warning(f"Invalid value in websocket MIDI message: {part}")
                        continue

            if msg_type == "note_on":
                msg = mido.Message(
                    "note_on", channel=channel, note=note, velocity=velocity, time=time_val
                )
            else:
                msg = mido.Message(
                    "note_off", channel=channel, note=note, velocity=velocity, time=time_val
                )

            self.log_midi(msg, "websocket")

            ts = time.perf_counter()
            q = self.websocket_midi_queue
            if q.maxlen and len(q) >= q.maxlen:
                try:
                    q.popleft()
                except Exception:
                    pass
            q.append((msg, ts, "websocket"))

            if self.playport is not None:
                try:
                    self.playport.send(msg)
                except Exception as e:
                    logger.debug(f"Skipping playport send: {e}")

        except Exception as e:
            logger.warning(f"Error parsing websocket MIDI message: {msg_string}, error: {e}")

    def clear_websocket_midi_queue(self):
        self.websocket_midi_queue.clear()

    def start_midi_monitor(self):
        if self.midi_monitor_thread is None or not self.midi_monitor_thread.is_alive():
            self.monitor_running = True
            self.midi_monitor_thread = threading.Thread(
                target=self.auto_reconnect_loop, daemon=True
            )
            self.midi_monitor_thread.start()
            logger.info("MIDI device monitor started")

    def stop_midi_monitor(self):
        self.monitor_running = False
        if self.midi_monitor_thread and self.midi_monitor_thread.is_alive():
            self.midi_monitor_thread.join(timeout=1)
        logger.info("MIDI device monitor stopped")

    def _resolved_piano_port(self, available_names):
        """Return the available port name the configured endpoint maps to."""
        configured = self.usersettings.get_setting_value("piano_port")
        if not configured or configured == "default":
            return None
        return self._resolve_port_name(configured, available_names)

    def _piano_needs_reopen(self, available_names):
        """Whether the configured endpoint is available under a new client:port."""
        resolved = self._resolved_piano_port(available_names)
        if resolved is None:
            return False
        return resolved != self.piano_in_name

    def auto_reconnect_loop(self):
        # reopen ports when a configured device reappears
        last_piano_present = None
        last_computer_present = None

        while self.monitor_running:
            try:
                _refresh_port_cache()
                input_names = _get_cached_input_names()

                piano_port = self.usersettings.get_setting_value("piano_port")
                computer_port = self.usersettings.get_setting_value("computer_port")

                piano_descriptive = (
                    self._extract_descriptive_port_name(piano_port)
                    if piano_port and piano_port != "default"
                    else None
                )
                computer_descriptive = (
                    self._extract_descriptive_port_name(computer_port)
                    if computer_port and computer_port != "default"
                    else None
                )

                piano_present = False
                if piano_descriptive:
                    piano_present = any(piano_descriptive in n for n in input_names)

                computer_present = False
                if computer_descriptive:
                    computer_present = any(computer_descriptive in n for n in input_names)

                # also reopen when the configured endpoint got a new client:port
                piano_resolved = self._resolved_piano_port(input_names)
                port_changed = self._piano_needs_reopen(input_names)

                piano_restored = piano_present and (last_piano_present is False)
                computer_restored = computer_present and (last_computer_present is False)

                if piano_restored or port_changed:
                    if port_changed and not piano_restored:
                        logger.info(
                            "Piano MIDI port changed ({} -> {}); reopening.".format(
                                self.piano_in_name, piano_resolved
                            )
                        )
                    else:
                        logger.info("Piano MIDI port restored. Reopening piano ports.")
                    try:
                        self.open_piano_ports()
                    except Exception as e:
                        logger.info("Piano reconnect raised: {}".format(e))
                else:
                    # same name and number, but maybe no longer connected
                    self._reopen_if_subscription_lost("piano")

                if computer_restored:
                    logger.info("Computer MIDI port restored. Reopening computer ports.")
                    try:
                        self.open_computer_ports()
                    except Exception as e:
                        logger.info("Computer reconnect raised: {}".format(e))
                else:
                    self._reopen_if_subscription_lost("computer")

                last_piano_present = piano_present
                last_computer_present = computer_present
                time.sleep(MONITOR_INTERVAL)
            except Exception as e:
                logger.info("auto_reconnect_loop error: {}".format(e))
                time.sleep(5)
