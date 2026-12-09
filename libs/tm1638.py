# Minimal MicroPython driver for TM1638 'LED&KEY' boards
# (8x 7-segment digits, 8 LEDs, 8 keys), bit-banged on 3 GPIOs.
#
# Run the board from 3.3V: DIO is bidirectional and the board's pull-ups
# go to its supply, 5V on DIO would damage the Pico.

from machine import Pin
import utime

# 7-segment patterns, bit0 = a ... bit6 = g, bit7 = dp
_FONT = {
    '0': 0x3F, '1': 0x06, '2': 0x5B, '3': 0x4F, '4': 0x66,
    '5': 0x6D, '6': 0x7D, '7': 0x07, '8': 0x7F, '9': 0x6F,
    'A': 0x77, 'b': 0x7C, 'C': 0x39, 'c': 0x58, 'd': 0x5E,
    'E': 0x79, 'F': 0x71, 'G': 0x3D, 'H': 0x76, 'h': 0x74,
    'I': 0x06, 'i': 0x10, 'J': 0x1E, 'L': 0x38, 'n': 0x54,
    'O': 0x3F, 'o': 0x5C, 'P': 0x73, 'q': 0x67, 'r': 0x50,
    'S': 0x6D, 't': 0x78, 'U': 0x3E, 'u': 0x1C, 'Y': 0x6E,
    '-': 0x40, '_': 0x08, '=': 0x48, '*': 0x63, '?': 0x53,
    ' ': 0x00,
}

def _seg(c):
    v = _FONT.get(c)
    if v is None:
        v = _FONT.get(c.upper())
    if v is None:
        v = _FONT.get(c.lower(), 0)
    return v

def seg_len(s):
    # number of digits used by 's', a '.' shares the previous digit
    n = 0
    prev_dot = True
    for c in s:
        if c == '.' and not prev_dot:
            prev_dot = True
            continue
        n += 1
        prev_dot = (c == '.')
    return n

class TM1638:
    def __init__(self, stb, clk, dio, brightness=3):
        self.stb = Pin(stb, Pin.OUT, value=1)
        self.clk = Pin(clk, Pin.OUT, value=1)
        self.dio = Pin(dio, Pin.OUT, value=1)
        self.buf = bytearray(16)    # even: digits, odd: LEDs
        self._bright = brightness & 7
        self._on = True
        self.show()
        self._control()

    def _byte(self, b):
        clk = self.clk
        dio = self.dio
        for i in range(8):
            clk(0)
            dio((b >> i) & 1)
            clk(1)

    def _command(self, cmd):
        self.stb(0)
        self._byte(cmd)
        self.stb(1)

    def _control(self):
        self._command(0x80 | (0x08 if self._on else 0) | self._bright)

    def brightness(self, val):
        self._bright = val & 7
        self._control()

    def power(self, on=True):
        self._on = on
        self._control()

    def show(self):
        # write all digits and LEDs (auto increment address)
        self._command(0x40)
        self.stb(0)
        self._byte(0xC0)
        for b in self.buf:
            self._byte(b)
        self.stb(1)

    def clear(self):
        for i in range(16):
            self.buf[i] = 0

    def text(self, s, right=False):
        # 8 digits, '.' sets the decimal point of the previous digit
        segs = []
        for c in s:
            if c == '.' and segs and not (segs[-1] & 0x80):
                segs[-1] |= 0x80
            else:
                segs.append(_seg(c))
        segs = segs[:8]
        if right:
            segs = [0] * (8 - len(segs)) + segs
        else:
            segs = segs + [0] * (8 - len(segs))
        for i in range(8):
            self.buf[i << 1] = segs[i]

    def leds(self, mask):
        # LED1 (left) = bit0
        for i in range(8):
            self.buf[(i << 1) + 1] = (mask >> i) & 1

    def keys(self):
        # bitmask of pressed keys, S1 (left) = bit0
        self.stb(0)
        self._byte(0x42)
        self.dio.init(Pin.IN, Pin.PULL_UP)
        utime.sleep_us(2)
        keys = 0
        for i in range(4):
            b = 0
            for j in range(8):
                self.clk(0)
                if self.dio.value():
                    b |= 1 << j
                self.clk(1)
            keys |= ((b & 0x01) << i) | (((b >> 4) & 0x01) << (i + 4))
        self.stb(1)
        self.dio.init(Pin.OUT, value=1)
        return keys
