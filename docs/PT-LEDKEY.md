# PT-LEDKEY

`pt_ledkey.py` is a UI for a Pico (RP2040/RP2350) with a TM1638
'LED&KEY' board: 8x 7-segment digits, 8 LEDs and 8 keys, connected with
just 3 wires. It is based on `pt_oled13.py` and uses the same settings
(`libs/config.py`).

To install, copy the `libs` directory, `pico_timecode.py` and
`pt_ledkey.py` to the Pico (rename `pt_ledkey.py` to `main.py` to run it
at boot time).

## Wiring

All pins are defined in the 'Hardware configuration' section at the top
of `pt_ledkey.py`, change them there to match your wiring.

| Pico pin | GPIO | Function |
|---|---|---|
| 9  | GP6  | TM1638 STB |
| 10 | GP7  | TM1638 CLK |
| 11 | GP8  | TM1638 DIO |
| 36 | 3V3  | TM1638 VCC |
| 38 | GND  | TM1638 GND |
| 17 | GP13 | TX: LTC output, 3.3V logic |
| 24 | GP18 | RX: LTC input, 3.3V logic |

**Power the board from 3.3V, not 5V.** DIO is bidirectional and the
board's pull-ups go to its supply voltage, 5V would damage the Pico.

### Current consumption

The TM1638 drives the LEDs directly, the current depends mostly on the
brightness setting `TM_BRIGHT` (0..7 = pulse width 1, 2, 4, 10, 11, 12,
13, 14 /16). Between 2 and 3 the current jumps by 2.5x. The default is 1,
use 0 or 1 when the board is powered from the Pico's 3.3V.

If more brightness is needed, power the board from 5V (VBUS/VSYS) and
connect STB, CLK and DIO via a bidirectional level shifter (eg. a BSS138
module, LV = 3.3V, HV = 5V). Without a level shifter 5V on DIO would
damage the Pico, and 3.3V is below the TM1638's high level (0.7 x VDD
= 3.5V) at 5V supply.

Used internally by the PIO blocks, do not connect: GP19, GP20, GP21,
GP22 (debug signals), GP25 (onboard LED), GP26 (blink LED), GP27.

LTC from/to other equipment is an audio level signal, see the input and
output stages in [PT-OLED13.md](PT-OLED13.md#input-stage). The firmware
notes there (no PSRAM in the heap) apply as well.

## Display

S8 (MODE) switches the display, the name is shown briefly:

| Name | Display |
|---|---|
| `Out` | TX timecode `HH.MM.SS.FF` |
| `In` | RX timecode (Monitor/Jam), `In oFF` otherwise |
| `USEr` | userbits as 8 hex digits |
| `FLAGS` | fps, then DF CF BGF0 BGF1 BGF2 as 0/1, eg. `25 00000` |

Userbits and flags are those of the received LTC in Monitor/Jam mode,
otherwise those of the transmitted LTC.

Other messages: `Err Undr` (Underflow Error, alternating with the TC),
`bAtt LO` (battery low), `PSrA Err` (PSRAM firmware detected at start).

The console log in Monitor mode (TX/RX timecode, RX flags and
userbits, phase) is the same as for PT-OLED13, see
[PT-OLED13.md](PT-OLED13.md#rx-display-and-console-log).

## Keys

| Key | Function |
|---|---|
| S1 PLAY | start TX (when stopped). Menu: run action / save settings |
| S2 STOP | hold 1s to stop TX/Monitor/Jam. Menu: exit |
| S3 FR | when stopped: start TC -1s, hold to repeat, hold >3s for -1min steps. Menu: previous value |
| S4 FF | as FR, forwards. Menu: next value |
| S5 MENU | open / close menu |
| S6 UP | menu: previous item |
| S7 DN | menu: next item. Hold 3s: (re)start Jam to RX LTC |
| S8 MODE | switch display |

Boot with S7 (DN) pressed to start in Jam mode.

## LEDs

| LED | Function |
|---|---|
| 1 | TX: blinks once per second whilst running |
| 2 | RX: on whilst valid RX LTC is received (Monitor/Jam) |
| 3 | Jam: blinks whilst jamming |
| 4 | Error: on when stopped, blinks after Underflow. Monitor: on for 1s after a missing/invalid RX frame, and whilst no RX LTC is received |
| 5 | DF (drop frame) |
| 6 | BGF0 |
| 7 | BGF1 |
| 8 | BGF2 |

LEDs 5-8 show the flags of the RX LTC in Monitor/Jam mode, otherwise of
the TX LTC.

## Menu

UP/DN select an item, FF/FR change its value (applied immediately).
PLAY saves all values as default, MENU/STOP close the menu without
saving (changes stay active until power off).

| Item | Setting | Values |
|---|---|---|
| `FPS` | framerate (when stopped) | 30, 29.97, 25, 24, 23.98 |
| `dF` | drop frame (when stopped) | no, YES |
| `FL` | flash frame | oFF, 0, 11 |
| `Ub` | TX userbits | ASC (name), dIG (digits), dAtE |
| `In` | Monitor on/off (when running) | oFF, on |
| `AUto` | stay in Monitor after Jam | no, YES |
| `CAL` | calibrate after Jam | no, OncE, ALL (always) |
| `PS` | power save: display off after 30s | oFF, dISP |
| `St` | start mode | rUn, In (Monitor), SYnC (Jam) |
| `SYnC In` | PLAY: Jam to RX LTC | |
| `Pwr oFF` | PLAY: power off (when stopped), PLAY wakes up | |

The userbits name/digits themselves are edited in `libs/config.py`.

## Self-test

Set `LTC_RX = 13` in `pt_ledkey.py`, then RX decodes the Pico's own TX
output without any wiring. Or connect GP13 to GP18 directly.
