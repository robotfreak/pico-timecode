# Pico-Timcode for Raspberry-Pi Pico
# (c) 2023-05-08 Simon Wood <simon@mungewell.org>
#
# https://github.com/mungewell/pico-timecode

# UI for a Pico with a TM1638 'LED&KEY' board: 8x 7-segment digits,
# 8 LEDs and 8 keys, connected with 3 wires. Based on 'pt_oled13.py'.
#
# All pins are defined in the 'Hardware configuration' section below,
# change them there to match your wiring.
#
# Default wiring:
# Pin9  / GP6  - TM1638 STB
# Pin10 / GP7  - TM1638 CLK
# Pin11 / GP8  - TM1638 DIO
#                TM1638 VCC to 3V3 (NOT 5V), GND to GND
#
# Pin17 / GP13 - TX: LTC_OUTPUT (physical connection)
# Pin24 / GP18 - RX: LTC_INPUT  (physical connection)
#
# Used internally by the PIO blocks, do not connect:
# GP19, GP20, GP21, GP22 (debug signals), GP27
# GP25 - Onboard LED, GP26 - BLINK_LED (flash frame)
#
# Keys (S1 = left):
#   S1 PLAY     - start TX (when stopped), in menu: select / save
#   S2 STOP     - hold 1s to stop TX/Monitor/Jam, in menu: exit
#   S3 FR       - when stopped: start TC -1s, hold to repeat, hold >3s
#                 for -1min steps. In menu: previous value
#   S4 FF       - as FR, but forward. In menu: next value
#   S5 MENU     - open / close the settings menu
#   S6 UP       - in menu: previous item
#   S7 DN       - in menu: next item, hold 3s: (re)start Jam to RX LTC
#   S8 MODE     - display: TX TC, RX TC, userbits, flags
#   boot with DN pressed - start in Jam mode
#
# LEDs (LED1 = left):
#   1 TX        - blinks once per second whilst TX is running
#   2 RX        - on whilst valid RX LTC is received (Monitor/Jam)
#   3 Jam       - blinks whilst jamming
#   4 Error     - on when stopped, blinks after Underflow, in Monitor:
#                 on for 1s after a missing/invalid RX frame and whilst
#                 no RX LTC is received
#   5 DF, 6 BGF0, 7 BGF1, 8 BGF2 - flags of RX LTC (Monitor/Jam) or TX
#
# Input/output circuits (audio level <-> 3.3V logic): docs/PT-OLED13.md
# Firmware: use a build without PSRAM in the heap, see docs/PT-OLED13.md

from libs import config
from libs.pid import *
from libs.neotimer import *
from libs.tm1638 import TM1638, seg_len

import pico_timecode as pt

from machine import Pin,ADC,freq,reset
import _thread
import utime
import rp2
import gc

#---------------------------------------------
# Hardware configuration - adjust to match your wiring

TM_STB      = 6
TM_CLK      = 7
TM_DIO      = 8
TM_BRIGHT   = 1                 # 0..7, pulse width 1,2,4,10..14/16: current!

# key bit numbers, S1 = 0 ... S8 = 7
KEY_PLAY    = 0
KEY_STOP    = 1
KEY_FR      = 2
KEY_FF      = 3
KEY_MENU    = 4
KEY_UP      = 5
KEY_DN      = 6
KEY_MODE    = 7

LTC_RX      = 18                # LTC input (via comparator), 13 = self-test
pt.RX_PIN   = LTC_RX

# Board specific pins - defaults for Pimoroni Pico LiPo 2 (RP2350B)
#   Raspberry Pi Pico/Pico W/Pico 2: BAT_ADC=29, VBUS_DET=24, PSU_MODE=23
# Set any of them to None if your board does not have it.
BAT_ADC     = 43                # battery voltage (/3 divider), ADC capable pin
VBUS_DET    = 24                # high when USB power present
PSU_MODE    = None              # Pico SMPS mode pin (GP23), high = PWM mode

#---------------------------------------------
# Globals
tm = None
keys = None
monitor = False
calibrate = 0
powersave = 0

displayfps = None
calibration = None

DISP_TX, DISP_RX, DISP_UB, DISP_FLAGS = range(4)
DISP_NAMES = ("Out", "In", "USEr", "FLAGS")

def add_more_state_machines():
    sm_freq = int(pt.eng.tc.fps * 80 * 32)

    # TX State Machines
    if pt._hasUsbDevice:
        pt.eng.sm.append(rp2.StateMachine(pt.SM_BLINK, pt.shift_led_irq_4x, freq=sm_freq,
                                   jmp_pin=Pin(27),
                                   out_base=Pin(26)))       # LED on GPIO26
    else:
        pt.eng.sm.append(rp2.StateMachine(pt.SM_BLINK, pt.shift_led_irq_1x, freq=sm_freq,
                                   jmp_pin=Pin(27),
                                   out_base=Pin(26)))       # LED on GPIO26

    pt.eng.sm.append(rp2.StateMachine(pt.SM_BUFFER, pt.buffer_out, freq=sm_freq,
                               out_base=Pin(22)))       # Output of 'raw' bitstream
    pt.eng.sm.append(rp2.StateMachine(pt.SM_ENCODE, pt.encode_dmc, freq=sm_freq,
                               jmp_pin=Pin(22),
                               in_base=Pin(13),         # same as pin as out
                               out_base=Pin(13)))       # Encoded LTC Output

    pt.eng.sm.append(rp2.StateMachine(pt.SM_TX_RAW, pt.tx_raw_value, freq=sm_freq))

    # RX State Machines
    pt.eng.sm.append(rp2.StateMachine(pt.SM_SYNC, pt.sync_and_read, freq=sm_freq,
                               jmp_pin=Pin(19),
                               in_base=Pin(19),
                               out_base=Pin(21),
                               set_base=Pin(21)))       # 'sync' from RX bitstream
    pt.eng.sm.append(rp2.StateMachine(pt.SM_DECODE, pt.decode_dmc, freq=sm_freq,
                               jmp_pin=Pin(LTC_RX),     # LTC Input ...
                               in_base=Pin(LTC_RX),     # ... from 'other' device
                               set_base=Pin(19)))       # Decoded LTC Input

    # correct clock dividers
    pt.eng.config_clocks(pt.eng.tc.fps)

    # set up IRQ handler
    for m in pt.eng.sm:
        m.irq(handler=pt.irq_handler, hard=True)

def apply_calibration():
    global calibration

    period = None
    setting = None
    try:
        period = config.calibration['period']
    except:
        pass

    check = displayfps.split("-")[0]
    if int(float(check)) == float(check):
        # Note: '30.00' may also be written '30' or '30.0'
        root = check.split('.')[0]
        for k in (root, root+".", root+".0", root+".00"):
            try:
                setting = config.calibration[k]
                break
            except:
                pass
    else:
        try:
            setting = config.calibration[check]
        except:
            pass

    if period != None and setting != None:
        pt.eng.micro_adjust(setting, period * 1000) # in ms
        calibration = setting
        print("Applying calibration", setting, period)
    else:
        pt.eng.micro_adjust(0.0)

#---------------------------------------------
# Rolling averages, temperature and battery (as pt_oled13)

class Rolling:
    def __init__(self, size=5):
        self.max = size
        self.data = []
        for i in range(size):
            self.data.append([0.0, 0])
        self.dsum = 0.0
        self.enter = 0
        self.exit = 0
        self.size = 0

    def store(self, data, mark=0):
        if self.size == self.max:
            self.dsum -= self.data[self.exit][0]
            self.exit = (self.exit + 1) % self.max
        self.data[self.enter][0] = data
        self.data[self.enter][1] = mark
        self.dsum += data
        self.enter = (self.enter + 1) % self.max
        if self.size < self.max:
            self.size += 1

    def read(self):
        if self.size > 0:
            return(self.dsum/self.size)

    def store_read(self, data, mark=0):
        self.store(data, mark)
        return(self.read())

    def purge(self, mark):
        while self.size and self.data[self.exit][1] < mark:
            self.dsum -= self.data[self.exit][0]
            self.data[self.exit][0] = 0.0
            self.exit = (self.exit + 1) % self.max
            self.size -= 1

class Temperature:
    def __init__(self, ref=3.3):
        self.ref = ref
        try:
            self.sensor = ADC(ADC.CORE_TEMP)    # correct channel on any RP2xxx
        except (AttributeError, ValueError):
            self.sensor = ADC(4)

    def read(self):
        volt = (self.ref/65536) * self.sensor.read_u16()
        return(27-(volt-0.706)/0.001721)

class Battery:
    def __init__(self, ref=3.3 * 3):
        self.ref = ref
        self.sensor = None
        self.vbus = None
        if VBUS_DET is not None:
            self.vbus = Pin(VBUS_DET, Pin.IN)
        if BAT_ADC is not None:
            try:
                self.sensor = ADC(Pin(BAT_ADC))
            except ValueError:
                print("No ADC on GP%d, battery monitoring disabled" % BAT_ADC)

    def read(self):
        # no sensor, or USB powered: pretend all is fine, never warns
        if self.sensor is None or (self.vbus and self.vbus.value()):
            return 5.0
        return((self.ref/65536) * self.sensor.read_u16())

#---------------------------------------------
# Keys on the TM1638, with debounce, auto-repeat and hold detection

class Key:
    def __init__(self, owner, bit):
        self.owner = owner
        self.mask = 1 << bit
        self.state = False
        self.changed = 0
        self.raw = False
        self.since = 0
        self.next_rep = 0
        self.held_done = False
        self.edge = False

    def down(self):
        return (self.owner.raw & self.mask) != 0

    def poll(self, now):
        raw = self.down()
        self.edge = False
        if raw != self.raw:
            self.raw = raw
            self.changed = now
        elif raw != self.state and utime.ticks_diff(now, self.changed) >= 30:
            self.state = raw
            if raw:
                self.since = now
                self.next_rep = utime.ticks_add(now, 500)
                self.held_done = False
                self.edge = True

    def pressed(self):
        return self.edge

    def repeat(self, rate=100):
        if self.edge:
            return True
        if self.state:
            now = utime.ticks_ms()
            if utime.ticks_diff(now, self.next_rep) >= 0:
                self.next_rep = utime.ticks_add(now, rate)
                return True
        return False

    def held(self, ms):
        if self.state and not self.held_done and \
                utime.ticks_diff(utime.ticks_ms(), self.since) >= ms:
            self.held_done = True
            return True
        return False

    def held_for(self):
        if not self.state:
            return 0
        return utime.ticks_diff(utime.ticks_ms(), self.since)

class Keys:
    def __init__(self, tm):
        self.tm = tm
        self.raw = 0
        self.play = Key(self, KEY_PLAY)
        self.stop = Key(self, KEY_STOP)
        self.fr   = Key(self, KEY_FR)
        self.ff   = Key(self, KEY_FF)
        self.menu = Key(self, KEY_MENU)
        self.up   = Key(self, KEY_UP)
        self.dn   = Key(self, KEY_DN)
        self.mode = Key(self, KEY_MODE)
        self.all  = (self.play, self.stop, self.fr, self.ff,
                     self.menu, self.up, self.dn, self.mode)

    def scan(self):
        self.raw = self.tm.keys()

    def poll(self):
        self.scan()
        now = utime.ticks_ms()
        for k in self.all:
            k.poll(now)

    def any_pressed(self):
        for k in self.all:
            if k.edge:
                return True
        return False

#---------------------------------------------
# Status LEDs

class Leds:
    RX_ERR_HOLD_MS = 1000       # keep 'error' on after a missing RX frame

    def __init__(self):
        self.rx_drops = 0
        self.rx_err_ms = None

    def rx_error(self, fps):
        now = utime.ticks_ms()
        drops = pt.eng.rx_drops
        if drops != self.rx_drops:
            print("RX: missing/invalid frame(s), total", drops)
            self.rx_drops = drops
            self.rx_err_ms = now

        if self.rx_err_ms is not None:
            if utime.ticks_diff(now, self.rx_err_ms) < self.RX_ERR_HOLD_MS:
                return True
            self.rx_err_ms = None

        return utime.ticks_diff(now, pt.eng.rx_last_ms) > int(4000 / fps)

    def rx_lost(self, fps):
        return utime.ticks_diff(utime.ticks_ms(), pt.eng.rx_last_ms) > int(4000 / fps)

    def mask(self, ff, fps, flags_tc):
        fast = (utime.ticks_ms() // 125) & 1
        mode = pt.eng.mode
        m = 0

        if mode == pt.HALTED:
            m |= 0x08 if fast else 0
        elif pt.eng.is_stopped():
            m |= 0x08
        else:
            if ff < int(fps / 4 + 0.5):     # on for 1st quarter of each second
                m |= 0x01
            if mode >= pt.MONITOR and not self.rx_lost(fps):
                m |= 0x02
            if mode > pt.MONITOR and fast:
                m |= 0x04
            if mode == pt.MONITOR and self.rx_error(fps):
                m |= 0x08

        if mode != pt.MONITOR:
            # ignore errors counted outside Monitor (eg. whilst jamming)
            self.rx_drops = pt.eng.rx_drops
            self.rx_err_ms = None

        if flags_tc.df:
            m |= 0x10
        if flags_tc.bgf0:
            m |= 0x20
        if flags_tc.bgf1:
            m |= 0x40
        if flags_tc.bgf2:
            m |= 0x80
        return m

#---------------------------------------------
# Callbacks, shared with the menu

def callback_stop_start():
    if pt.eng.is_running():
        pt.stop = True
        while pt.eng.is_running():
            utime.sleep(0.1)

        # Also stop any Monitor/Jam
        pt.eng.mode = pt.RUN
    else:
        # recover after an Underflow Error
        if pt.eng.mode == pt.HALTED:
            pt.eng.mode = pt.RUN

        pt.eng.sm = []
        pt.eng.sm.append(rp2.StateMachine(pt.SM_START, pt.auto_start, \
                            freq=int(pt.eng.tc.fps * 80 * 32), \
                            jmp_pin=Pin(21)))
        add_more_state_machines()

        _thread.start_new_thread(pt.pico_timecode_thread, (pt.eng, lambda: pt.stop))
        apply_calibration()

def callback_monitor(set):
    global monitor

    if pt.eng.is_running():
        if set == "on" and pt.eng.mode == pt.RUN:
            pt.eng.mode = pt.MONITOR
            monitor = True
        elif set == "oFF" and pt.eng.mode == pt.MONITOR:
            pt.eng.mode = pt.RUN
            monitor = False

def callback_jam():
    if pt.eng.is_running():
        pt.stop = True
        while pt.eng.is_running():
            utime.sleep(0.1)

    gc.collect()

    pt.eng.sm = []
    pt.eng.sm.append(rp2.StateMachine(pt.SM_START, pt.start_from_sync,
                           freq=int(pt.eng.tc.fps * 80 * 32),
                           in_base=Pin(21),
                           jmp_pin=Pin(21)))        # Sync from RX LTC
    add_more_state_machines()

    pt.eng.mode = pt.JAM
    callback_setting_monitor(config.pt_papa['automon'][0])
    _thread.start_new_thread(pt.pico_timecode_thread, (pt.eng, lambda: pt.stop))
    apply_calibration()

def callback_fps_df(set):
    pt.eng.tc.acquire()
    fps = pt.eng.tc.fps
    df = pt.eng.tc.df
    pt.eng.tc.release()

    if set=="Yes":
        df = True
    elif set == "No":
        df = False
    else:
        fps = float(set)

    try:
        setting = config.setting['hfr_mode'][0]
        if setting == "Wide_LTC":
            pt.eng.tc.set_wide_ltc(True)
        elif setting == "Frame_Pair":
            pt.eng.tc.set_frame_pair(True)
        else:
            pt.eng.tc.set_wide_ltc(False)
            pt.eng.tc.set_frame_pair(False)
    except:
            pt.eng.tc.set_wide_ltc(False)
            pt.eng.tc.set_frame_pair(False)

    pt.eng.tc.set_fps_df(fps, df)

def callback_tc_start(set):
    if not pt.eng.is_running():
        pt.eng.tc.from_ascii(set, set[2] == ":")

def callback_setting_flashframe(set):
    if set=="Off":
        pt.eng.flashframe = -1
    else:
        pt.eng.flashframe = int(set)

def callback_setting_powersave(set):
    global powersave
    powersave = 0 if set == "Off" else 1

def callback_setting_monitor(set):
    global monitor
    monitor = (set == "Yes")

def callback_setting_calibrate(set):
    global calibrate
    if set=="Always":
        calibrate = 2
    elif set=="Once":
        calibrate = 1
    else:
        calibrate = 0

def callback_userbits_userbits(set):
    if set=="Name":
        pt.eng.tc.user_from_ascii(config.userbits['ub_name'])
    elif set=="Digits":
        pt.eng.tc.user_from_bcd_hex(config.userbits['ub_digits'])
    else:
        pt.eng.tc.user_from_date(config.userbits['ub_date'])

def callback_nop(set):
    pass

def callback_power_off():
    pt.stop = True
    while pt.eng.is_running():
        utime.sleep(0.1)

    tm.clear()
    tm.show()
    tm.power(False)
    if PSU_MODE is not None:
        Pin(PSU_MODE, Pin.OUT, value=0)
    print("Power Off")

    # The keys are on the TM1638, so they can not wake the Pico from
    # dormant: idle at minimal clock and poll for PLAY
    freq(18000000, 18000000)
    while keys.tm.keys():
        utime.sleep(0.1)
    while not (keys.tm.keys() & (1 << KEY_PLAY)):
        utime.sleep(0.2)
    reset()

#---------------------------------------------
# Settings menu on the 7-segment display
#
# Value items: label left, value right, FF/FR change the value (applied
# immediately), PLAY saves all values as default. Action items run on PLAY.

class Item:
    def __init__(self, label, values=None, shown=None, callback=None,
                 section=None, key=None, current=None, action=None,
                 visible=None):
        self.label = label
        self.values = values            # config values
        self.shown = shown or values    # as shown on 7-seg
        self.callback = callback
        self.section = section
        self.key = key
        self.action = action
        self.visible = visible
        self.index = 0
        if values and current in values:
            self.index = values.index(current)

    def is_visible(self):
        return self.visible is None or self.visible()

    def text(self):
        if self.values is None:
            return self.label
        val = self.shown[self.index]
        pad = 8 - seg_len(self.label) - seg_len(val)
        return self.label + " " * max(pad, 1) + val

    def change(self, direction):
        if self.values is None:
            return
        self.index = (self.index + direction) % len(self.values)
        self.callback(self.values[self.index])

    def save(self):
        if self.section is not None:
            config.set(self.section, self.key,
                       [self.values[self.index], self.values])

def build_menu():
    s = config.setting
    p = config.pt_papa
    u = config.userbits
    stopped = pt.eng.is_stopped
    running = pt.eng.is_running

    items = [
        Item("FPS", s['framerate'][1], None, callback_fps_df,
             'setting', 'framerate', s['framerate'][0], visible=stopped),
        Item("dF", s['dropframe'][1], ["no", "YES"], callback_fps_df,
             'setting', 'dropframe', s['dropframe'][0], visible=stopped),
        Item("FL", s['flashframe'][1], ["oFF", "0", "11"],
             callback_setting_flashframe,
             'setting', 'flashframe', s['flashframe'][0]),
        Item("Ub", u['userbits'][1], ["ASC", "dIG", "dAtE"],
             callback_userbits_userbits,
             'userbits', 'userbits', u['userbits'][0]),
        Item("In", ["oFF", "on"], None, callback_monitor,
             current="on" if pt.eng.mode == pt.MONITOR else "oFF",
             visible=running),
        Item("AUto", p['automon'][1], ["no", "YES"], callback_setting_monitor,
             'pt_papa', 'automon', p['automon'][0]),
        Item("CAL", p['calibrate'][1], ["no", "OncE", "ALL"],
             callback_setting_calibrate,
             'pt_papa', 'calibrate', p['calibrate'][0]),
        Item("PS", p['powersave'][1], ["oFF", "dISP"],
             callback_setting_powersave,
             'pt_papa', 'powersave', p['powersave'][0]),
        Item("St", p['startmode'][1], ["rUn", "In", "SYnC"], callback_nop,
             'pt_papa', 'startmode', p['startmode'][0]),
        Item("SYnC  In", action=callback_jam),
        Item("Pwr  oFF", action=callback_power_off, visible=stopped),
    ]
    return items

class SevenSegMenu:
    def __init__(self):
        self.items = build_menu()
        self.pos = 0
        self.first()

    def visible(self):
        return [i for i in self.items if i.is_visible()]

    def first(self):
        vis = self.visible()
        self.pos = self.items.index(vis[0])

    def move(self, direction):
        vis = self.visible()
        cur = self.items[self.pos]
        n = vis.index(cur) if cur in vis else 0
        self.pos = self.items.index(vis[(n + direction) % len(vis)])

    def current(self):
        return self.items[self.pos]

    def save(self):
        for i in self.items:
            i.save()

#---------------------------------------------

def tc_text(asc8):
    # "HHMMSSFF" -> "HH.MM.SS.FF"
    return asc8[0:2] + "." + asc8[2:4] + "." + asc8[4:6] + "." + asc8[6:8]

def flags_text(t):
    # eg. "25  01001" : fps, then DF CF BGF0 BGF1 BGF2
    fps = "%d" % int(t.fps)
    return fps + " " * (3 - len(fps)) + "%d%d%d%d%d" % (
        int(t.df), int(t.cf), int(t.bgf0), int(t.bgf1), int(t.bgf2))

def log_line(disp, rx, d, avg, sensor, temp_avg):
    # Monitor log, once per second:
    # TX TC, RX TC/flags/userbits, RX frames with wrong polarity bit (total),
    # phase RX vs TX (now, average, in frames), calibration value, temperature
    return "TX %s RX %s par:%d ph:%+.4f avg:%+.4f cal:%.3f %.1fC" % (
        disp.to_ascii(), rx.summary(), pt.eng.rx_parity,
        d, avg if avg is not None else 0.0,
        pt.eng.calval, temp_avg.store_read(sensor.read()))

def step_start_tc(direction, held_ms):
    fps = int(pt.eng.tc.fps + 0.5)
    steps = fps * (60 if held_ms > 3000 else 1)
    if direction > 0:
        pt.eng.tc.next_frame(steps)
    else:
        pt.eng.tc.prev_frame(steps)

def flash(text, ms=800):
    tm.text(text)
    tm.show()
    utime.sleep_ms(ms)

#---------------------------------------------

def ledkey_thread(mode=pt.RUN):
    global tm, keys, monitor, calibrate, powersave
    global displayfps, calibration

    pt.eng = pt.engine()
    pt.eng.mode = mode
    pt.eng.set_stopped(True)

    tm = TM1638(TM_STB, TM_CLK, TM_DIO, TM_BRIGHT)
    tm.text("Pt  LEd")
    tm.leds(0xFF)               # lamp test whilst booting
    tm.show()

    if PSU_MODE is not None:
        Pin(PSU_MODE, Pin.OUT, value=1)

    # apply saved settings
    callback_fps_df(config.setting['framerate'][0])
    callback_fps_df(config.setting['dropframe'][0])
    callback_setting_flashframe(config.setting['flashframe'][0])
    callback_tc_start(config.setting['tc_start'])
    callback_userbits_userbits(config.userbits['userbits'][0])
    callback_setting_powersave(config.pt_papa['powersave'][0])
    callback_setting_monitor(config.pt_papa['automon'][0])
    callback_setting_calibrate(config.pt_papa['calibrate'][0])

    keys = Keys(tm)
    leds = Leds()
    timerP = Neotimer(30000)
    timerP.start()

    sensor = Temperature()
    temp_avg = Rolling()

    batTimer = Neotimer(10000)
    bat_raw = Battery()
    bat_avg = Rolling(6)
    bat_avg.store(bat_raw.read())

    startmode = config.pt_papa['startmode'][0]
    if startmode == 'Jam':
        pt.eng.mode = pt.JAM
    elif startmode == 'Monitor':
        pt.eng.mode = pt.MONITOR
        monitor = True
    else:
        pt.eng.mode = pt.RUN

    # automatically Jam if booted with 'DN' pressed
    keys.scan()
    if keys.dn.down():
        pt.eng.mode = pt.JAM

    utime.sleep(1)
    flash(pt.VERSION.replace("v", "U").replace("+", ""), 1000)

    gc.collect()
    if gc.mem_free() + gc.mem_alloc() > 1024 * 1024:
        print("WARNING: PSRAM firmware (%d bytes heap), underflows likely!" % (
              gc.mem_free() + gc.mem_alloc()))
        print("         use a build without PSRAM, eg. 'rpi_pico2b'")
        for i in range(4):
            flash("PSrA Err", 600)
            flash("", 400)

    if freq() != 180000000:
        freq(180000000)

    pt.eng.sm = []
    sm_freq=int(pt.eng.tc.fps * 80 * 32)
    if pt.eng.mode > pt.MONITOR:
        pt.eng.sm.append(rp2.StateMachine(pt.SM_START, pt.start_from_sync, freq=sm_freq,
                           in_base=Pin(21),
                           jmp_pin=Pin(21)))
    else:
        pt.eng.sm.append(rp2.StateMachine(pt.SM_START, pt.auto_start, freq=sm_freq,
                           jmp_pin=Pin(21)))
    add_more_state_machines()

    _thread.start_new_thread(pt.pico_timecode_thread, (pt.eng, lambda: pt.stop))

    disp_mode = DISP_TX
    menu = None

    while True:
        disp = pt.timecode()
        disp.set_fps_df(pt.eng.tc.fps, pt.eng.tc.df)
        rx_snap = pt.timecode()
        rx_snap.set_fps_df(pt.eng.tc.fps, pt.eng.tc.df)

        displayfps = "{:.2f}".format(disp.fps) + ("-DF" if disp.df == True else "")
        print("Format:", displayfps)

        calibration = None
        apply_calibration()

        shown = None
        shown_leds = -1
        name_until = 0
        powersave_active = False

        monTimer = None
        cal_after_jam = 0

        pid = PID(500, 20, 0.0, setpoint=0)
        pid.auto_mode = False
        pid.sample_time = 1
        pid.output_limits = (-50.0, 50.0)

        period = 10
        try:
            period = config.calibration['period']
        except:
            pass
        phase = Rolling(30 * period)

        while True:
            keys.poll()
            now_ms = utime.ticks_ms()

            # Wake from power save with any key (the key is otherwise ignored)
            if powersave_active:
                if keys.any_pressed():
                    powersave_active = False
                    tm.power(True)
                    timerP.start()
                    print("Exiting PowerSave")
                    for k in keys.all:
                        k.edge = False
                        k.held_done = True

            elif keys.any_pressed():
                timerP.start()

            if pt.eng.mode == pt.HALTED and pt.eng.is_running():
                print("HALTED")
                pt.stop = True

            #-------- menu
            if menu is not None:
                item = menu.current()
                if keys.up.repeat(200):
                    menu.move(-1)
                elif keys.dn.repeat(200):
                    menu.move(1)
                elif keys.ff.repeat(300):
                    item.change(1)
                elif keys.fr.repeat(300):
                    item.change(-1)
                elif keys.play.pressed():
                    if item.action is not None:
                        menu = None
                        shown = None
                        item.action()
                        break
                    menu.save()
                    menu = None
                    flash("SAUEd")
                elif keys.menu.pressed() or keys.stop.pressed():
                    # don't let a held STOP also stop TX after closing menu
                    keys.stop.held_done = True
                    menu = None

                if menu is None:
                    shown = None
                    if disp.fps != pt.eng.tc.fps or disp.df != pt.eng.tc.df:
                        break           # restart with new fps/df
                    continue

                if menu is not None:
                    text = menu.current().text()
                    if text != shown:
                        tm.text(text)
                        tm.leds(0)
                        tm.show()
                        shown = text
                        shown_leds = 0
                utime.sleep_ms(5)
                continue

            if keys.menu.pressed() and not powersave_active:
                menu = SevenSegMenu()
                shown = None
                continue

            if keys.mode.pressed() and not powersave_active:
                disp_mode = (disp_mode + 1) % len(DISP_NAMES)
                name_until = utime.ticks_add(now_ms, 700)

            #-------- stopped: show start TC, PLAY starts, FF/FR adjust
            if pt.eng.is_stopped():
                if keys.play.pressed():
                    callback_stop_start()
                    while pt.eng.is_stopped():
                        utime.sleep(0.01)
                    break

                if keys.ff.repeat():
                    step_start_tc(1, keys.ff.held_for())
                elif keys.fr.repeat():
                    step_start_tc(-1, keys.fr.held_for())

                if pt.eng.mode == pt.HALTED and (now_ms // 1000) & 1:
                    text = "Err Undr"
                else:
                    text = tc_text(pt.eng.tc.to_ascii(False))
                m = leds.mask(0, disp.fps, pt.eng.tc)
                if text != shown or m != shown_leds:
                    tm.text(text)
                    tm.leds(m)
                    tm.show()
                    shown = text
                    shown_leds = m
                utime.sleep_ms(10)
                continue

            #-------- running
            if batTimer.repeat_execution():
                bat_avg.store(bat_raw.read())
                if bat_avg.read() < 2.5:
                    callback_power_off()

            # Hold STOP for 1s to stop TX (and any Monitor/Jam)
            if keys.stop.held(1000) and not powersave_active:
                callback_stop_start()
                break

            # Hold DN for 3s to (re)start jam
            if pt.eng.mode <= pt.MONITOR and keys.dn.held(3000) and \
                    not powersave_active:
                callback_jam()

            # Power save: display off after 30s without keys (RUN only)
            if pt.eng.mode == pt.RUN and powersave > 0 and \
                    not powersave_active and timerP.finished():
                print("Entering PowerSave")
                tm.power(False)
                powersave_active = True
                timerP.stop()

            disp.from_raw(pt.tx_raw)
            if pt.eng.mode > pt.RUN:
                rx_snap.copy_from(pt.eng.rc)

            #-------- monitor: phase measurement and calibration
            if pt.eng.mode == pt.MONITOR:
                d = (((4294967295 - pt.rx_ticks + 188) % 640) - 320) / 640
                now = utime.time()
                phase.store(d, now)

                if monTimer == None:
                    monTimer = Neotimer(1000)
                    monTimer.start()
                elif monTimer.finished():
                    if cal_after_jam > 0:
                        if pid.auto_mode == False:
                            pid.set_auto_mode(True, last_output=pt.eng.calval)

                        adjust = pid(d)
                        pt.eng.micro_adjust(adjust, period * 1000)
                        print(log_line(disp, rx_snap, d, phase.read(),
                                       sensor, temp_avg), "adj:", adjust)

                        # stop calibration after ~10mins and save value
                        cal_after_jam += 1
                        if cal_after_jam > 540:
                            new_cal_value = pid(phase.read())
                            config.set('calibration', displayfps, new_cal_value)
                            config.set('calibration', 'period', period)
                            calibration = new_cal_value

                            if calibrate == 1:
                                callback_setting_calibrate("No")
                            cal_after_jam = 0
                            pid.auto_mode = False
                    else:
                        print(log_line(disp, rx_snap, d, phase.read(),
                                       sensor, temp_avg))
                    monTimer.start()

            if pt.eng.mode > pt.MONITOR:
                cal_after_jam = calibrate

            if pt.eng.mode > pt.RUN:
                if not (monitor or cal_after_jam) and pt.eng.mode == pt.MONITOR:
                    pt.eng.mode = pt.RUN
            else:
                monitor = False
                cal_after_jam = 0
                pid.auto_mode = False
                if phase.size:
                    phase.purge(utime.time() + 1)
                    gc.collect()

            #-------- display
            if powersave_active:
                utime.sleep_ms(50)
                if pt.eng.is_stopped():
                    break
                continue

            # userbits/flags: of RX LTC in Monitor/Jam, otherwise of TX
            rx_on = pt.eng.mode > pt.RUN
            src = rx_snap if rx_on else pt.eng.tc
            if utime.ticks_diff(name_until, now_ms) > 0:
                text = DISP_NAMES[disp_mode]
            elif bat_avg.read() < 3.2 and (now_ms // 1000) & 1:
                text = "bAtt  LO"
            elif disp_mode == DISP_TX:
                text = tc_text(disp.to_ascii(False))
            elif disp_mode == DISP_RX:
                text = tc_text(rx_snap.to_ascii(False)) if rx_on else "In   oFF"
            elif disp_mode == DISP_UB:
                text = src.user_to_hex()
            else:
                text = flags_text(src)

            m = leds.mask(disp.ff, disp.fps, src)
            if text != shown or m != shown_leds:
                tm.text(text)
                tm.leds(m)
                tm.show()
                shown = text
                shown_leds = m

            if pt.eng.is_stopped():
                break
            utime.sleep_ms(2)

#---------------------------------------------

if __name__ == "__main__":
    print("Pico-Timecode (PT-LEDKEY) " + pt.VERSION)
    print("www.github.com/mungewell/pico-timecode")
    utime.sleep(2)

    ledkey_thread()
