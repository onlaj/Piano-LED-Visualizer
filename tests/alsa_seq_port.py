"""An ALSA sequencer port that tests can delete and re-create.

python-rtmidi can't delete a virtual port and re-create it under the same
address, but rtpmidid does exactly that when a network peer is announced
again. This talks to libasound directly to do the same.
"""

import ctypes
import ctypes.util

SND_SEQ_OPEN_DUPLEX = 3
# CAP_READ | CAP_WRITE | CAP_SUBS_READ | CAP_SUBS_WRITE, like a bidirectional
# rtpmidid or USB port
PORT_CAPS = (1 << 0) | (1 << 1) | (1 << 5) | (1 << 6)
PORT_TYPE = (1 << 1) | (1 << 20)  # MIDI_GENERIC | APPLICATION
SND_SEQ_EVENT_NOTEON = 6
SND_SEQ_QUEUE_DIRECT = 253
SND_SEQ_ADDRESS_SUBSCRIBERS = 254
SND_SEQ_ADDRESS_UNKNOWN = 253


class _NoteEvent(ctypes.Structure):
    """snd_seq_event_t carrying a snd_seq_ev_note_t (28 bytes)."""

    _fields_ = [
        ("type", ctypes.c_ubyte),
        ("flags", ctypes.c_ubyte),
        ("tag", ctypes.c_ubyte),
        ("queue", ctypes.c_ubyte),
        ("time", ctypes.c_ubyte * 8),
        ("source_client", ctypes.c_ubyte),
        ("source_port", ctypes.c_ubyte),
        ("dest_client", ctypes.c_ubyte),
        ("dest_port", ctypes.c_ubyte),
        ("channel", ctypes.c_ubyte),
        ("note", ctypes.c_ubyte),
        ("velocity", ctypes.c_ubyte),
        ("off_velocity", ctypes.c_ubyte),
        ("duration", ctypes.c_uint),
        ("unused", ctypes.c_ubyte * 4),
    ]


def _load_libasound():
    return ctypes.CDLL(ctypes.util.find_library("asound") or "libasound.so.2")


class AlsaSeqPort:
    """One ALSA client with one port; mido lists it as "<client>:<port> c:p"."""

    def __init__(self, client_name, port_name):
        self._lib = _load_libasound()
        self._lib.snd_seq_open.argtypes = [
            ctypes.POINTER(ctypes.c_void_p), ctypes.c_char_p, ctypes.c_int, ctypes.c_int
        ]
        self._lib.snd_seq_set_client_name.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        self._lib.snd_seq_client_id.argtypes = [ctypes.c_void_p]
        self._lib.snd_seq_create_simple_port.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint, ctypes.c_uint
        ]
        self._lib.snd_seq_delete_simple_port.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self._lib.snd_seq_event_output_direct.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self._lib.snd_seq_close.argtypes = [ctypes.c_void_p]

        self._seq = ctypes.c_void_p()
        if self._lib.snd_seq_open(ctypes.byref(self._seq), b"default", SND_SEQ_OPEN_DUPLEX, 0) < 0:
            raise OSError("snd_seq_open failed")
        self._lib.snd_seq_set_client_name(self._seq, client_name.encode())
        self.client = self._lib.snd_seq_client_id(self._seq)
        self.client_name = client_name
        self.port_name = port_name
        self.port = None
        self.create()

    @property
    def mido_name(self):
        return f"{self.client_name}:{self.port_name} {self.client}:{self.port}"

    def create(self):
        port = self._lib.snd_seq_create_simple_port(
            self._seq, self.port_name.encode(), PORT_CAPS, PORT_TYPE
        )
        if port < 0:
            raise OSError("snd_seq_create_simple_port failed")
        self.port = port

    def delete(self):
        """Delete the port; ALSA drops every subscription to it."""
        self._lib.snd_seq_delete_simple_port(self._seq, self.port)

    def send_note_on(self, note=60, velocity=64):
        event = _NoteEvent(
            type=SND_SEQ_EVENT_NOTEON,
            queue=SND_SEQ_QUEUE_DIRECT,
            source_port=self.port,
            dest_client=SND_SEQ_ADDRESS_SUBSCRIBERS,
            dest_port=SND_SEQ_ADDRESS_UNKNOWN,
            note=note,
            velocity=velocity,
        )
        if self._lib.snd_seq_event_output_direct(self._seq, ctypes.byref(event)) < 0:
            raise OSError("snd_seq_event_output_direct failed")

    def close(self):
        self._lib.snd_seq_close(self._seq)
