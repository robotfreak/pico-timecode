# PT-OLED13

`pt_oled13.py` is a UI for a Pico (RP2040/RP2350) with a 1.3" I2C OLED
(SH1106 or SSD1306, 128x64), 7 push buttons and a red and a green LED.
It is based on `pt_papa.py`.

To install, copy the `libs` directory, `pico_timecode.py` and
`pt_oled13.py` to the Pico (rename `pt_oled13.py` to `main.py` to run it
at boot time).

## Wiring

All pins are defined in the 'Hardware configuration' section at the top
of `pt_oled13.py`, change them there to match your wiring.

| Pico pin | GPIO | Function |
|---|---|---|
| 6  | GP4  | I2C0 SDA - OLED |
| 7  | GP5  | I2C0 SCL - OLED |
| 9  | GP6  | Key PLAY (switch to GND) |
| 10 | GP7  | Key STOP (switch to GND) |
| 11 | GP8  | Key FR (switch to GND) |
| 12 | GP9  | Key FF (switch to GND) |
| 14 | GP10 | Key MENU (switch to GND) |
| 15 | GP11 | Key UP (switch to GND) |
| 16 | GP12 | Key DN (switch to GND) |
| 19 | GP14 | LED green (via resistor to GND) |
| 20 | GP15 | LED red (via resistor to GND) |
| 17 | GP13 | TX: LTC output, 3.3V logic (see [Output stage](#output-stage)) |
| 24 | GP18 | RX: LTC input, 3.3V logic (see [Input stage](#input-stage)) |

Used internally by the PIO blocks, do not connect: GP19, GP20, GP21,
GP22 (debug signals), GP25 (onboard LED), GP26 (blink LED), GP27.

The OLED I2C address is often labelled '0x78/0x7A' on the module, this
is the 8bit (write) address. The 7bit address is 0x3C/0x3D, it is found
automatically with an I2C scan.

Board specific pins (battery ADC, VBUS detect, PSU mode) default to the
Pimoroni Pico LiPo 2 (RP2350B). For a Raspberry Pi Pico/Pico 2 use
`BAT_ADC=29`, `VBUS_DET=24`, `PSU_MODE=23`.

## Keys

| Key | Function |
|---|---|
| PLAY | start TX (when stopped) |
| STOP | hold 1s to stop TX/Monitor/Jam |
| FF / FR | when stopped: start TC +/- 1s, hold to repeat, hold >3s for +/- 1min steps |
| MENU | open / close menu |
| UP / DN | in menu: move selection, PLAY = select |
| hold DN 3s | (re)start Jam to RX LTC (when not in menu) |
| boot with DN pressed | start in Jam mode |

## LEDs

- green: blinks once per second whilst TX is running
- red: on when stopped, blinks during Jam or after an Underflow. In
  Monitor mode: on for 1s after a missing/invalid RX frame, and
  continuously whilst no RX LTC is received.

## Firmware

Use a MicroPython build which does **not** add PSRAM to the Python heap.
With 8MB PSRAM a garbage collection takes ~270ms, longer than the LTC
output buffer (~100ms), causing 'Underflow Error'. On the Pimoroni Pico
LiPo 2 (RP2350B) `rpi_pico2b-v1.29.0-micropython.uf2` from
https://github.com/pimoroni/pimoroni-pico-rp2350/releases works well
(~380KB heap, ~23ms per collection). A warning is shown at start-up when
a large heap is detected.

## RX display and console log

In Monitor and Jam mode the received LTC is decoded from GP18 and shown
on the OLED. Page/Line userbits are shown as raw hex.

In Monitor mode the console shows one line per second:

```
TX 10:20:30:13 RX 10:20:30:12 DF:0 CF:0 BGF0:1 BGF1:0 BGF2:1 UB:A0494343 PAGE par:0 ph:-0.0125 avg:-0.0118 cal:0.000 31.2C
```

| Field | Meaning |
|---|---|
| `TX` | transmitted timecode |
| `RX` | received timecode (a sample, so it lags TX by up to a frame) |
| `DF CF BGF0 BGF1 BGF2` | flags of the received LTC |
| `UB` | received userbits as hex, followed by their format (BCD, ASCII, DATE or PAGE, as signalled by BGF0/BGF2) |
| `par` | received frames with a wrong polarity correction bit (bit 27, or 59 at 25fps), total since start. The Pico still accepts them, but some equipment (eg. mixing consoles) rejects them as lost frames. A source which never sets the bit shows about half of all frames here |
| `ph` / `avg` | phase of RX vs TX in frames (-0.5..+0.5), now and averaged |
| `cal` | current calibration value of the crystal |
| last | chip temperature |

During calibration the PID output (`adj:`) is appended.

Missing or invalid RX frames are reported separately, only when they
happen (and the red LED lights up):

```
RX: missing/invalid frame(s), total 3
```

## Input stage

LTC from other equipment is an audio signal, typically around 1V pk-pk
(line level) centred on 0V. The Pico GPIO needs 0V / 3.3V logic levels
(high > ~2V), so an audio signal can not be connected directly. A
comparator with hysteresis converts it to a clean logic signal:

```
                 3V3
                  |
                 100k
                  +------------------+---- VREF (~1.65V)
                 100k     1uF        |
                  |        |         |
                 GND      GND        |
                                     |
LTC in ──||──[10k]──+───────────(+)\ |
       100nF        |               \|
                    +──[100k]── VREF |>───+──── GP18 (LTC RX)
                    |               /     |
                    |    VREF ──(−)/      |
                    |                     |
                    +──────[470k]─────────+   (hysteresis ~70mV)
LTC GND ─────────── GND
```

- Comparator: MCP6561 or TLV7011 (3.3V supply, rail-to-rail,
  push-pull output).
- LM393: add a 10k pull-up from the output to 3.3V. Its input common
  mode range ends at Vcc-1.5V, so set VREF to ~1V (e.g. 220k to 3.3V,
  100k to GND).
- A rail-to-rail op-amp (e.g. MCP6002) used as a comparator also works,
  it is fast enough for LTC.
- The polarity of the signal does not matter, LTC (bi-phase mark code)
  is decoded from the transitions only.

### Quick alternative: LM358 'sound sensor' module

The cheap 'sound detection' modules (electret microphone, LM358, a
threshold pot and a digital output 'DO') can be used for a quick test:

1. Remove the microphone, feed LTC via a 100nF..1uF capacitor into the
   microphone input.
2. The LM358 is not rail-to-rail: at 3.3V its output only reaches ~2V.
   Better supply the module from 5V (VBUS) and connect DO to GP18 via a
   divider (10k from DO, 20k to GND).
3. Set the pot so that the threshold is in the middle of the signal,
   otherwise the pulse widths get unequal and frames are lost. Turn it
   until the red LED (Monitor mode) stays off.

There is no hysteresis, so noise may cause glitches at the edges. For a
permanent build use the comparator above.

An optocoupler (e.g. PC827) does **not** work directly: its IR LED needs
~1.2V and a few mA, more than a line level signal can provide.

## Output stage

The TX output on GP13 is a 3.3V logic signal. A divider and a coupling
capacitor turn it into an audio level signal centred on 0V:

```
GP13 (TX) ──[R1]──+──────+────||────+──── LTC out
                  |      |   10uF   |
                 [R2]   [C]       (load >= 10k,
                  |      |         e.g. line in)
                 GND    GND
LTC GND ────────────────────────────────── GND
```

| Level | R1 | R2 | Output |
|---|---|---|---|
| Line, 1V pk-pk (+/-0.5V) | 2.2k | 1k | ~1.0V pk-pk |
| 2V pk-pk (+/-1V) | 1k | 1.5k | ~2.0V pk-pk |
| Mic level for cameras | 39k | 1k | ~80mV pk-pk |

- The 10uF capacitor removes the DC offset.
- C (optional, recommended) rounds the edges to a rise time of
  ~25..50us, as SMPTE specifies, which reduces harmonics. Use 22..33nF
  for the line level dividers and 100..150nF for the mic level divider
  (its output resistance is lower, ~1k).
- The output resistance of the line level dividers is ~0.6..0.7k, fine
  for inputs of 10k or more.

## Self-test

- Without any wiring: set `LTC_RX = 13` in `pt_oled13.py`, RX then
  decodes the Pico's own TX output.
- Logic level: connect GP13 directly to GP18.
- Audio level: connect the output stage to the input stage, this tests
  the complete path before connecting other equipment.
