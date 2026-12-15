"""openal_hold: open OpenAL devices the way FSO does, play silence, hold them, exit.

Run by test_sound_live.py in a child process: python3 -I openal_hold.py <libopenal> <playback
device name, or - for the default> <capture device name, or - for none> <seconds>
Prints "ready <pid>" once everything is open, or what failed. Plays only silence and throws away
what it captures. Capture uses FSO's rate and format (sound/openal.cpp: 22,050 Hz mono, 8 bit),
with a buffer half the size of FSO's.
"""
import ctypes
import os
import sys
import time

_MONO8, _MONO16 = 0x1100, 0x1101
_BUFFER, _LOOPING = 0x1009, 0x1007
_PLAY_RATE, _CAPTURE_RATE = 44100, 22050
_MAX_HOLD_SEC = 30.0         # bounds the hold, whatever the caller asks for


def load(path: str) -> ctypes.CDLL:
    """Return libopenal with the argument types of the calls used here declared."""
    al = ctypes.CDLL(path)
    al.alcOpenDevice.restype = ctypes.c_void_p
    al.alcOpenDevice.argtypes = [ctypes.c_char_p]
    al.alcCreateContext.restype = ctypes.c_void_p
    al.alcCreateContext.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    al.alcMakeContextCurrent.argtypes = [ctypes.c_void_p]
    al.alcCaptureOpenDevice.restype = ctypes.c_void_p
    al.alcCaptureOpenDevice.argtypes = [ctypes.c_char_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int]
    al.alcCaptureStart.argtypes = [ctypes.c_void_p]
    al.alBufferData.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_void_p, ctypes.c_int,
                                ctypes.c_int]
    return al


def main(lib: str, playback: str, capture: str, seconds: str) -> int:
    """Open, play, hold; return the exit code (1 when a device did not open)."""
    al = load(lib)
    device = al.alcOpenDevice(None if playback == "-" else playback.encode())
    if not device:
        print("playback did not open", flush=True)
        return 1
    al.alcMakeContextCurrent(al.alcCreateContext(device, None))
    buffer, source = ctypes.c_uint(), ctypes.c_uint()
    al.alGenBuffers(1, ctypes.byref(buffer))
    al.alGenSources(1, ctypes.byref(source))
    silence = (ctypes.c_short * _PLAY_RATE)()
    al.alBufferData(buffer.value, _MONO16, silence, ctypes.sizeof(silence), _PLAY_RATE)
    al.alSourcei(source.value, _BUFFER, buffer.value)
    al.alSourcei(source.value, _LOOPING, 1)
    al.alSourcePlay(source.value)
    if capture != "-":
        mic = al.alcCaptureOpenDevice(capture.encode(), _CAPTURE_RATE, _MONO8, _CAPTURE_RATE)
        if not mic:
            print("capture did not open", flush=True)
            return 1
        al.alcCaptureStart(mic)
    print(f"ready {os.getpid()}", flush=True)
    time.sleep(min(float(seconds), _MAX_HOLD_SEC))
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
