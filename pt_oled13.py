# Pico-Timcode for Raspberry-Pi Pico
# (c) 2023-05-08 Simon Wood <simon@mungewell.org>
#
# https://github.com/mungewell/pico-timecode

# UI for a Pico with a 1.3" I2C OLED (SH1106 or SSD1306, 128x64),
# 7 push buttons and a red and a green LED. Based on 'pt_papa.py'.
#
# All pins are defined in the 'Hardware configuration' section below,
# change them there to match your wiring.
#
# Default wiring:
# Pin6  / GP4  - I2C0 SDA  - OLED
# Pin7  / GP5  - I2C0 SCL  - OLED
# Pin9  / GP6  - Key PLAY  (switch to GND)
# Pin10 / GP7  - Key STOP  (switch to GND)
# Pin11 / GP8  - Key FR    (switch to GND)
# Pin12 / GP9  - Key FF    (switch to GND)
# Pin14 / GP10 - Key MENU  (switch to GND)
# Pin15 / GP11 - Key UP    (switch to GND)
# Pin16 / GP12 - Key DN    (switch to GND)
# Pin19 / GP14 - LED green (via resistor to GND)
# Pin20 / GP15 - LED red   (via resistor to GND)
#
# Pin17 / GP13 - TX: LTC_OUTPUT (physical connection)
# Pin24 / GP18 - RX: LTC_INPUT  (physical connection)
#
# Used internally by the PIO blocks, do not connect:
# GP19, GP20, GP21, GP22 (debug signals), GP27
# GP25 - Onboard LED, GP26 - BLINK_LED (flash frame)
#
# OLED I2C address: modules are often labelled '0x78/0x7A', this is the
# 8bit (write) address. The 7bit address used here is 0x3C/0x3D, the
# address is found automatically with an I2C scan.
#
# Keys:
#   PLAY        - start TX (when stopped)
#   STOP        - hold 1s to stop TX/Monitor/Jam
#   FF / FR     - when stopped: start TC +/- 1s, hold to repeat,
#                 hold >3s for +/- 1min steps
#   MENU        - open menu / close menu
#   UP / DN     - in menu: move selection, PLAY = select
#   hold DN 3s  - (re)start Jam to RX LTC (when not in menu)
#   boot with DN pressed - start in Jam mode
#
# Firmware: use a MicroPython build which does NOT add PSRAM to the Python
# heap. With 8MB PSRAM a garbage collection takes ~270ms, longer than the
# LTC output buffer (~100ms), causing 'Underflow Error'. On the Pimoroni
# Pico LiPo 2 (RP2350B) 'rpi_pico2b-v1.29.0-micropython.uf2' from
# https://github.com/pimoroni/pimoroni-pico-rp2350/releases works well
# (~380KB heap, ~23ms per collection). A warning is shown at start-up
# when a large heap is detected.
#
# LEDs:
#   green       - blinks once per second whilst TX is running
#   red         - on when stopped, blinks during Jam or after Underflow,
#                 in Monitor: on for 1s after a missing/invalid RX frame,
#                 and continuously whilst no RX LTC is received
#                 (RX is only decoded in Monitor/Jam mode)
#
# Input/output circuits (audio level <-> 3.3V logic): docs/PT-OLED13.md
#

# We need to install the following modules
# ---
# https://github.com/aleppax/upyftsconf
# https://github.com/m-lundberg/simple-pid
# https://github.com/plugowski/umenu
# https://github.com/jrullan/micropython_neotimer
# https://github.com/mungewell/pico-oled-1.3-driver/tree/pico_timecode

from libs import config
from libs.pid import *
from libs.umenu import *
from libs.neotimer import *
from libs.lowpower import *

from libs.sh1106 import SH1106_I2C
from libs.ssd1306 import SSD1306_I2C

# Special font, for display the TX'ed timecode in a particular way
from libs.fonts import TimecodeFont
from framebuf import FrameBuffer, MONO_HMSB

import pico_timecode as pt

from machine import Pin,I2C,ADC,freq,reset
import _thread
import utime
import rp2
import gc

#---------------------------------------------
# Hardware configuration - adjust to match your wiring

OLED_TYPE   = 'SH1106'          # 'SH1106' (most 1.3") or 'SSD1306'
OLED_ROTATE = 0                 # 0 or 180 (SH1106 only)
I2C_ID      = 0
I2C_SDA     = 4
I2C_SCL     = 5
I2C_FREQ    = 400_000
I2C_ADDRS   = (0x3C, 0x3D)      # = 0x78/0x7A as 8bit address

KEY_PLAY    = 6
KEY_STOP    = 7
KEY_FR      = 8
KEY_FF      = 9
KEY_MENU    = 10
KEY_UP      = 11
KEY_DN      = 12

LED_GREEN   = 14
LED_RED     = 15

LTC_RX      = 18                # LTC input (via comparator), 13 = self-test
pt.RX_PIN   = LTC_RX

# Board specific pins - defaults for Pimoroni Pico LiPo 2 (RP2350B)
#   Raspberry Pi Pico/Pico W/Pico 2: BAT_ADC=29, VBUS_DET=24, PSU_MODE=23
# Set any of them to None if your board does not have it.
BAT_ADC     = 43                # battery voltage (/3 divider), ADC capable pin
VBUS_DET    = 24                # high when USB power present
PSU_MODE    = None              # Pico SMPS mode pin (GP23), high = PWM mode

#---------------------------------------------
# Set up (extra) globals
menu = None
powersave = False
zoom = False
monitor = False
calibrate = False
menu_hidden = True

displayfps = None
calibration = None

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
    global displayfps, calibration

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
        try:
            setting = config.calibration[root]
        except:
            try:
                setting = config.calibration[root+"."]
            except:
                try:
                    setting = config.calibration[root+".0"]
                except:
                    try:
                        setting = config.calibration[root+".00"]
                    except:
                        pass
    else:
        try:
            setting = config.calibration[check]
        except:
            pass

    if period != None and setting != None:
        pt.eng.micro_adjust(setting, period * 1000) # in ms
        print("Applying calibration", setting, period)
    else:
        pt.eng.micro_adjust(0.0)


#---------------------------------------------
# Class for Custom Editing of Userbits/Name

class EditString(CustomItem, CallbackItem):

    def __init__(self, title, string, callback, \
                    alphabet=["0", "1", "2", "3", "4", "5", "6", "7", "8", "9"], \
                    selected=None, visible=None):
        super().__init__(title, visible=visible)
        self.callback = callback
        self.selected = None

        self.value = string
        self.alphabet = alphabet
        self.pos = 0

        self.items = []
        for i in range(len(string)):
            v = 0
            for j in range(len(self.alphabet)):
                if string[i] == self.alphabet[j]:
                    v = j
            self.items.append(v)

    def down(self):
        self.pos +=1
        if self.pos >= len(self.items):
            self.pos = -2
        self.draw()

    def select(self):
        if self.pos == -2:
            string = ""
            for i in range(len(self.items)):
                string += self.alphabet[self.items[i]]
            self.value = string
            return self.parent
        elif self.pos == -1:
            return self.parent
        else:
            self.items[self.pos] += 1
            if self.items[self.pos] >= len(self.alphabet):
                self.items[self.pos] = 0
        return self

    def draw(self):
        self.display.fill(0)

        for i in range(len(self.items)):
            self.display.text(self.alphabet[self.items[i]], 10*i, 15 if i == self.pos else 20, 1)

        if self.pos == -2:
            self.display.text("SAVE", 100, 40)
        else:
            self.display.text("save", 100, 40)

        if self.pos == -1:
            self.display.text("CANCEL", 0, 40)
        else:
            self.display.text("cancel", 0, 40)
        self.display.show()

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, value):
        self._value = value
        self._call_callable(self.callback, self._value)


# Make menus loop back to first item (single button navigation)
class MenuLoop(Menu):
    def move(self, direction: int = 1):
        if direction > 1 and type(self.current_screen) is not ValueItem and \
                    type(self.current_screen) is not EditString:
            if self.current_screen.selected + 1 == self.current_screen.count():
                self.current_screen.selected = 0
                return

        self.current_screen.up() if direction < 0 else self.current_screen.down()
        self.draw()

#---------------------------------------------
# Class for performing rolling averages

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
            self.data[self.exit][0] = None
            self.exit = (self.exit + 1) % self.max
            self.size -= 1

#---------------------------------------------
# Class for using the internal temp sensor

class Temperature:
    def __init__(self, ref=3.3):
        self.ref = ref
        try:
            self.sensor = ADC(ADC.CORE_TEMP)    # correct channel on any RP2xxx
        except (AttributeError, ValueError):
            self.sensor = ADC(4)

    def read(self):
        adc_value = self.sensor.read_u16()
        volt = (self.ref/65536) * adc_value

        return(27-(volt-0.706)/0.001721)

#--------------------------------------------- 
# Class for measuring VSYS voltage
 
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
        # (without a LiPo attached the reading would trigger power off)
        if self.sensor is None or (self.vbus and self.vbus.value()):
            return 5.0
        adc_value = self.sensor.read_u16()
        return((self.ref/65536) * adc_value)
 
#---------------------------------------------

def callback_stop_start():
    global menu_hidden

    if pt.eng.is_running():
        pt.stop = True
        while pt.eng.is_running():
            utime.sleep(0.1)

        # Also stop any Monitor/Jam
        pt.eng.mode = pt.RUN
    else:
        menu_hidden = True

        # recover after an Underflow Error
        if pt.eng.mode == pt.HALTED:
            pt.eng.mode = pt.RUN

        pt.eng.sm = []
        pt.eng.sm.append(rp2.StateMachine(pt.SM_START, pt.auto_start, \
                            freq=int(pt.eng.tc.fps * 80 * 32), \
                            jmp_pin=Pin(21)))        # RX Decoding
        add_more_state_machines()

        _thread.start_new_thread(pt.pico_timecode_thread, (pt.eng, lambda: pt.stop))

        # apply previously saved calibration value
        apply_calibration()


def callback_monitor():
    global menu_hidden, monitor

    menu_hidden = True

    if pt.eng.is_running():
        if pt.eng.mode == pt.RUN:
            pt.eng.mode = pt.MONITOR
            monitor = True
        elif pt.eng.mode == pt.MONITOR:
            pt.eng.mode = pt.RUN
            monitor = False
    else:
        callback_setting_monitor(config.pt_papa['automon'][0])
        if monitor:
            pt.eng.mode = pt.MONITOR
        else:
            pt.eng.mode = pt.RUN


def callback_jam():
    global menu_hidden, monitor

    menu_hidden = True

    if pt.eng.is_running():
        pt.stop = True
        while pt.eng.is_running():
            utime.sleep(0.1)

    # Force Garbage collection
    gc.collect()


    # Reconfigure PIOs
    pt.eng.sm = []
    pt.eng.sm.append(rp2.StateMachine(pt.SM_START, pt.start_from_sync, 
                           freq=int(pt.eng.tc.fps * 80 * 32),
                           in_base=Pin(21),
                           jmp_pin=Pin(21)))        # Sync from RX LTC
    add_more_state_machines()

    pt.eng.mode = pt.JAM
    callback_setting_monitor(config.pt_papa['automon'][0])
    _thread.start_new_thread(pt.pico_timecode_thread, (pt.eng, lambda: pt.stop))

    # apply previously saved calibration value
    apply_calibration()


def callback_fps_df(set):
    # need to read before changing either FPS or DF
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
        if set[2] == ":":
            pt.eng.tc.from_ascii(set, True)
        else:
            pt.eng.tc.from_ascii(set, False)


def callback_setting_output(set):
    # no programmable output amp on this hardware
    pass

def callback_setting_powersave(set):
    global powersave

    if set=="Off":
        powersave = 0
    elif set=="Screen":
        powersave = 1
    else:
        powersave = 2

def callback_setting_zoom(set):
    global zoom

    if set=="Yes":
        zoom = True
    else:
        zoom = False


def callback_setting_monitor(set):
    global monitor

    if set=="Yes":
        monitor = True
    else:
        monitor = False


def callback_setting_calibrate(set):
    global calibrate

    if set=="Always":
        calibrate = 2
    elif set=="Once":
        calibrate = 1
    else:
        calibrate = 0


def callback_setting_flashframe(set):
    if set=="Off":
        pt.eng.flashframe = -1
    else:
        pt.eng.flashframe = int(set)


def callback_userbits_userbits(set):
    if set=="Name":
        pt.eng.tc.user_from_ascii(config.userbits['ub_name'])
    elif set=="Digits":
        pt.eng.tc.user_from_bcd_hex(config.userbits['ub_digits'])
    else:
        pt.eng.tc.user_from_date(config.userbits['ub_date'])

def callback_userbits_ub_name(set):
    if set != config.userbits['ub_name']:
        config.set('userbits', 'ub_name', set)
        callback_userbits_userbits(config.userbits['userbits'][0])

def callback_userbits_ub_digits(set):
    if set != config.userbits['ub_digits']:
        config.set('userbits', 'ub_digits', set)
        callback_userbits_userbits(config.userbits['userbits'][0])

def callback_setting_save():
    global menu, menu_hidden

    menu_hidden = True
    for j in menu.current_screen._visible_items[0].parent._visible_items:
        try:
            config.set('setting', j.name, [j.items[j.selected], j.items])
        except AttributeError:
            pass

def callback_pt_papa_save():
    global menu, menu_hidden

    menu_hidden = True
    for j in menu.current_screen._visible_items[0].parent._visible_items:
        try:
            config.set('pt_papa', j.name, [j.items[j.selected], j.items])
        except AttributeError:
            pass

def callback_power_off():
    global keys, leds
    global OLED

    # Power off everything
    pt.stop = True
    while pt.eng.is_running():
        utime.sleep(0.1)

    if OLED:
        OLED.fill(0x0000)
        OLED.show()
        OLED.poweroff()

    if leds:
        leds.set(False, False)
    if PSU_MODE is not None:
        Pin(PSU_MODE, Pin.OUT, value=0)

    print("Power Off")

    # Set minimal CPU/USB freq to save power
    freq(18000000, 18000000)

    # Ensure buttons are not currently pressed
    while keys.play.down() or keys.menu.down():
        utime.sleep(0.1)

    # do deepsleep() for minumum current, wake with PLAY or MENU
    dormant_until_pins([KEY_PLAY, KEY_MENU], False, False)
    reset()

def callback_exit():
    global menu_hidden

    menu_hidden = True

#---------------------------------------------
# Classes adapting the I2C display drivers to the API used below,
# text(s, x, y, col, wrap, just) and show(start, end, start_col)

def _text_just(drv, s, x0, y0, col, just):
    # perform a crude text aligment
    pixlen = len(s) * 4

    if just == 0:
        drv(s,x0,y0,col)
    elif just == 1:                 # align right, x0 is right edge
        drv(s,max(x0 - (pixlen * 2), 0),y0,col)
    elif just == 2:                 # centre on x0
        drv(s,max(x0 - pixlen, 0),y0,col)

class override_SH1106_I2C(SH1106_I2C):
    def text(self,s,x0,y0,col=1,wrap=1,just=0):
        _text_just(super().text, s, x0, y0, col, just)

    def show(self, start=0, end=-1, start_col=0, end_col=128):
        # SH1106 driver tracks which pages need to be updated
        super().show()

class override_SSD1306_I2C(SSD1306_I2C):
    def text(self,s,x0,y0,col=1,wrap=1,just=0):
        _text_just(super().text, s, x0, y0, col, just)

    def show(self, start=0, end=-1, start_col=0, end_col=128):
        super().show()

def init_oled():
    i2c = I2C(I2C_ID, sda=Pin(I2C_SDA), scl=Pin(I2C_SCL), freq=I2C_FREQ)
    found = i2c.scan()
    print("I2C devices:", [hex(a) for a in found])

    for addr in I2C_ADDRS:
        if addr in found:
            if OLED_TYPE == 'SSD1306':
                return override_SSD1306_I2C(128, 64, i2c, addr=addr)
            return override_SH1106_I2C(128, 64, i2c, addr=addr,
                                       rotate=OLED_ROTATE)

    print("No OLED found at", [hex(a) for a in I2C_ADDRS])
    return False

#---------------------------------------------
# Push buttons (to GND) with debounce, auto-repeat and hold detection

class Key:
    def __init__(self, pin):
        self.pin = Pin(pin, Pin.IN, Pin.PULL_UP)
        self.state = False      # debounced state
        self.changed = 0        # ticks of last raw change
        self.raw = False
        self.since = 0          # ticks when pressed (debounced)
        self.next_rep = 0
        self.held_done = False
        self.edge = False

    def down(self):
        return self.pin.value() == 0

    def poll(self):
        now = utime.ticks_ms()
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
        # True once, when key is pressed
        return self.edge

    def repeat(self, rate=100):
        # True when pressed, and then repeatedly whilst held
        if self.edge:
            return True
        if self.state:
            now = utime.ticks_ms()
            if utime.ticks_diff(now, self.next_rep) >= 0:
                self.next_rep = utime.ticks_add(now, rate)
                return True
        return False

    def held(self, ms):
        # True once, when key has been held for 'ms'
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
    def __init__(self):
        self.play = Key(KEY_PLAY)
        self.stop = Key(KEY_STOP)
        self.fr   = Key(KEY_FR)
        self.ff   = Key(KEY_FF)
        self.menu = Key(KEY_MENU)
        self.up   = Key(KEY_UP)
        self.dn   = Key(KEY_DN)
        self.all  = (self.play, self.stop, self.fr, self.ff,
                     self.menu, self.up, self.dn)

    def poll(self):
        for k in self.all:
            k.poll()

    def any_pressed(self):
        for k in self.all:
            if k.edge:
                return True
        return False

#---------------------------------------------
# Red/Green status LEDs

class Leds:
    RX_ERR_HOLD_MS = 1000       # keep red on after a missing RX frame

    def __init__(self):
        self.green = Pin(LED_GREEN, Pin.OUT, value=0)
        self.red   = Pin(LED_RED, Pin.OUT, value=0)
        self.rx_drops = 0
        self.rx_err_ms = None

    def rx_error(self, fps):
        # True whilst RX frames are missing, only valid when RX is decoded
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

        # no valid frame for more than 4 frame periods -> signal lost
        return utime.ticks_diff(now, pt.eng.rx_last_ms) > int(4000 / fps)

    def set(self, green, red):
        self.green.value(1 if green else 0)
        self.red.value(1 if red else 0)

    def update(self, ff=0, fps=30.0):
        blink = ff < int(fps / 4 + 0.5)    # on for 1st quarter of each second
        fast = (utime.ticks_ms() // 125) & 1

        if pt.eng.mode == pt.HALTED:
            self.set(False, fast)
        elif pt.eng.is_stopped():
            self.set(False, True)
        elif pt.eng.mode > pt.MONITOR:
            # Jamming
            self.set(False, fast)
        elif pt.eng.mode == pt.MONITOR:
            self.set(blink, self.rx_error(fps))
        else:
            self.set(blink, False)

        if pt.eng.mode != pt.MONITOR:
            # ignore errors counted outside Monitor (eg. whilst jamming)
            self.rx_drops = pt.eng.rx_drops
            self.rx_err_ms = None

keys = None
leds = None

#---------------------------------------------
# Screen shown whilst TX is stopped

def draw_stopped(timecode_fb, ty):
    OLED.fill(0x0000)
    OLED.text("MENU" ,0,2,OLED.white)
    OLED.text(displayfps + ("*" if calibration != None else ""), \
            126,2,OLED.white,1,1)

    if pt.eng.mode == pt.HALTED:
        OLED.text("Underflow Error",64,18,OLED.white,1,2)
    else:
        OLED.text("STOPPED",64,18,OLED.white,1,2)
    OLED.text("PLAY=Start",64,28,OLED.white,1,2)
    OLED.text(pt.eng.tc.user_to_ascii(),64,38,OLED.white,1,2)

    asc = pt.eng.tc.to_ascii(False)
    for i in range(7,-1,-1):
        # blit in reverse order, offsetting to hide ':'
        OLED.blit(timecode_fb[int(asc[i])], (16*i)-(4 if i&1 else 0), ty)
    if pt.eng.tc.df:
        OLED.fill_rect(96,ty+4,4,4,OLED.black)
    OLED.fill_rect(0,ty,4,16,OLED.black)
    OLED.show()
    return asc

def log_line(disp, rx, d, avg, sensor, temp_avg):
    # Monitor log, once per second:
    # TX TC, RX TC/flags/userbits, RX frames with wrong polarity bit (total),
    # phase RX vs TX (now, average, in frames), calibration value, temperature
    return "TX %s RX %s par:%d ph:%+.4f avg:%+.4f cal:%.3f %.1fC" % (
        disp.to_ascii(), rx.summary(), pt.eng.rx_parity,
        d, avg if avg is not None else 0.0,
        pt.eng.calval, temp_avg.store_read(sensor.read()))

def step_start_tc(direction, held_ms):
    # FF/FR whilst stopped: adjust start TC by 1s, or 1min when held long
    fps = int(pt.eng.tc.fps + 0.5)
    steps = fps * (60 if held_ms > 3000 else 1)
    if direction > 0:
        pt.eng.tc.next_frame(steps)
    else:
        pt.eng.tc.prev_frame(steps)

#---------------------------------------------

def OLED_display_thread(mode=pt.RUN):
    global OLED, menu, menu_hidden, monitor
    global displayfps, calibration
    global powersave, zoom, calibrate
    global keys, leds

    pt.eng = pt.engine()
    pt.eng.mode = mode
    pt.eng.set_stopped(True)

    leds = Leds()
    leds.set(True, True)        # lamp test whilst booting

    # Force PWM mode on PSU, for cleaner 3V3 (Raspberry Pi Pico only)
    if PSU_MODE is not None:
        psu = Pin(PSU_MODE, Pin.OUT, value=1)

    # apply saved settings
    callback_fps_df(config.setting['framerate'][0])
    callback_fps_df(config.setting['dropframe'][0])

    callback_setting_output(config.setting['output'][0])
    callback_setting_flashframe(config.setting['flashframe'][0])
    callback_tc_start(config.setting['tc_start'])

    callback_userbits_userbits(config.userbits['userbits'][0])

    callback_setting_powersave(config.pt_papa['powersave'][0])
    callback_setting_zoom(config.pt_papa['zoom'][0])
    callback_setting_monitor(config.pt_papa['automon'][0])      # Monitor after Jam
    callback_setting_calibrate(config.pt_papa['calibrate'][0])

    keys = Keys()
    timerP = Neotimer(30000)
    timerP.start()

    # Internal temp sensor
    sensor = Temperature()
    temp_avg = Rolling()

    # Battery voltage
    batTimer = Neotimer(10000)      # 10s period
    bat_raw = Battery()
    bat_avg = Rolling(6)            # avergage over 1min
    bat_avg.store(bat_raw.read())
    batWarn = Neotimer(1000)

    # Check which mode we start in
    startmode = config.pt_papa['startmode'][0]
    if startmode == 'Jam':
        pt.eng.mode = pt.JAM
    elif startmode == 'Monitor':
        pt.eng.mode = pt.MONITOR
        monitor = True
    else:
        pt.eng.mode = pt.RUN

    # alternatively, automatically Jam if booted with 'DN' pressed
    if keys.dn.down():
        pt.eng.mode = pt.JAM

    # Initilize the display and menu
    OLED = init_oled()
    timecode_fb = []
    if OLED:
        # load font into FB
        for i in range(len(TimecodeFont)):
            timecode_fb.append(FrameBuffer(TimecodeFont[i], 16, 16, MONO_HMSB))

    if OLED:
        OLED.fill(0x0000)
        OLED.text("PT-OLED13 " + pt.VERSION,64,0,OLED.white,0,2)
        ty = OLED.height - 15
        if OLED.height > 32:
            ry = 22
            ly = 32
            OLED.text("www.github.com/",0,24,OLED.white,0,0)
            OLED.text("mungewell/",64,36,OLED.white,0,2)
            OLED.text("pico-timecode",126,48,OLED.white,0,1)
            OLED.show()
        else:
            ry = 10
            ly = 18
            OLED.text("www.github.com/",0,10,OLED.white,0,0)
            OLED.text("mungewell/",64,17,OLED.white,0,2)
            OLED.text("pico-timecode",126,25,OLED.white,0,1)

        OLED.show()
        utime.sleep(2)
        OLED.fill(0x0000)
        OLED.show()

        menu = MenuLoop(OLED, 5, 10)
        menu.set_screen(MenuScreen('Up/Dn, Play=OK')
            .add(CallbackItem("Exit", callback_exit, return_parent=True))
            .add(CallbackItem("Start TX", callback_stop_start, visible=pt.eng.is_stopped))
            .add(CallbackItem("Start/Stop Monitor", callback_monitor, visible=pt.eng.is_running))
            .add(CallbackItem("Jam/Sync RX", callback_jam))

            .add(ConfirmItem("Stop TX", callback_stop_start, "Confirm?", ('Yes', 'No'), \
                              visible=pt.eng.is_running))
            .add(SubMenuItem("TC Settings", visible=pt.eng.is_stopped)
                .add(EnumItem("framerate", config.setting['framerate'][1], callback_fps_df, \
                    selected=config.setting['framerate'][1].index(config.setting['framerate'][0])))
                .add(EnumItem("dropframe", config.setting['dropframe'][1], callback_fps_df, \
                    selected=config.setting['dropframe'][1].index(config.setting['dropframe'][0])))
                .add(EnumItem("flashframe", config.setting['flashframe'][1], callback_setting_flashframe, \
                    selected=config.setting['flashframe'][1].index(config.setting['flashframe'][0])))
                #.add(EditString('tc_start', config.setting['tc_start'], callback_tc_start))
                .add(ConfirmItem("Save as Default", callback_setting_save, "Confirm?", ('Yes', 'No'))))
            # duplicate for easier navigation
            .add(CallbackItem("Start TX", callback_stop_start, visible=pt.eng.is_stopped))

            .add(SubMenuItem("Unit Settings")
                .add(EnumItem("powersave", config.pt_papa['powersave'][1], callback_setting_powersave, \
                    selected=config.pt_papa['powersave'][1].index(config.pt_papa['powersave'][0])))
                .add(EnumItem("zoom", config.pt_papa['zoom'][1], callback_setting_zoom, \
                    selected=config.pt_papa['zoom'][1].index(config.pt_papa['zoom'][0])))
                .add(EnumItem("automon", config.pt_papa['automon'][1], callback_setting_monitor, \
                    selected=config.pt_papa['automon'][1].index(config.pt_papa['automon'][0])))
                .add(EnumItem("calibrate", config.pt_papa['calibrate'][1], callback_setting_calibrate, \
                    selected=config.pt_papa['calibrate'][1].index(config.pt_papa['calibrate'][0])))
                .add(ConfirmItem("Save as Default", callback_pt_papa_save, "Confirm?", ('Yes', 'No'))))

            .add(SubMenuItem("User Bits")
                .add(EnumItem("userbits", config.userbits['userbits'][1], callback_userbits_userbits, \
                    selected=config.userbits['userbits'][1].index(config.userbits['userbits'][0])))
                .add(EditString('ub_name', config.userbits['ub_name'], callback_userbits_ub_name, \
                    alphabet=[" ", "A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", \
                        "M", "N", "O", "P", "Q", "R", "S", "T", "U", "V", "W", "X", "Y", "Z", \
                        "0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "+", "-", "*", "_"]))
                .add(EditString('ub_digits', config.userbits['ub_digits'], callback_userbits_ub_digits, \
                    alphabet=["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "A", "B", "C", "D", "E", "F"])))

            .add(ConfirmItem("Power Off", callback_power_off, "Confirm?", ('Yes', 'No'), \
                              visible=pt.eng.is_stopped))
        )

    # Warn if the firmware has put PSRAM into the Python heap, then a
    # garbage collection takes too long and the LTC output will underflow
    gc.collect()
    if gc.mem_free() + gc.mem_alloc() > 1024 * 1024:
        print("WARNING: PSRAM firmware (%d bytes heap), underflows likely!" % (
              gc.mem_free() + gc.mem_alloc()))
        print("         use a build without PSRAM, eg. 'rpi_pico2b'")
        if OLED:
            OLED.fill(0x0000)
            OLED.text("WARNING",64,10,OLED.white,0,2)
            OLED.text("PSRAM firmware",64,26,OLED.white,0,2)
            OLED.text("underflows",64,38,OLED.white,0,2)
            OLED.text("likely!",64,48,OLED.white,0,2)
            OLED.show()
            utime.sleep(4)
            OLED.fill(0x0000)
            OLED.show()

    # Reduce the CPU clock, for better computation of PIO freqs
    if freq() != 180000000:
        freq(180000000)

    # Allocate appropriate StateMachines, and their pins
    pt.eng.sm = []
    sm_freq=int(pt.eng.tc.fps * 80 * 32)
    if pt.eng.mode > pt.MONITOR:
        pt.eng.sm.append(rp2.StateMachine(pt.SM_START, pt.start_from_sync, freq=sm_freq,
                           in_base=Pin(21),
                           jmp_pin=Pin(21)))        # RX Decoding
    else:
        pt.eng.sm.append(rp2.StateMachine(pt.SM_START, pt.auto_start, freq=sm_freq,
                           jmp_pin=Pin(21)))        # RX Decoding
    add_more_state_machines()

    # Start up threads
    _thread.start_new_thread(pt.pico_timecode_thread, (pt.eng, lambda: pt.stop))

    while True:
        disp = pt.timecode()
        disp.set_fps_df(pt.eng.tc.fps, pt.eng.tc.df)
        rx_snap = pt.timecode()         # copy of RX TC, for logging
        rx_snap.set_fps_df(pt.eng.tc.fps, pt.eng.tc.df)

        displayfps = "{:.2f}".format(disp.fps) + ("-DF" if disp.df == True else "")
        cycle_us = (1000000.0 / disp.fps)

        # apply previously saved calibration value
        calibration = None
        apply_calibration()

        if menu_hidden == True:
            if OLED:
                OLED.fill(0x0000)
                OLED.text("MENU" ,0,2,OLED.white)
                OLED.text(displayfps + ("*" if calibration != None else ""), \
                        126,2,OLED.white,1,1)
                OLED.show()
            else:
                print("Format:", displayfps)

        stop_asc = None             # stopped screen needs redraw

        tx_asc="--------"
        tx_ticks = 0
        tx_loop = 0
        tx_ub = ""
        rx_asc="--:--:--:--"
        rx_ub = ""

        monTimer = None
        cal_after_jam = 0
        powersave_active = False

        pid = PID(500, 20, 0.0, setpoint=0)
        pid.auto_mode = False
        pid.sample_time = 1
        pid.output_limits = (-50.0, 50.0)

        period = 10
        try:
            period = config.calibration['period']
        except:
            pass

        phase = Rolling(30 * period)  	# sized for max fps, but really
                                        # we only get ~4fps with RX/CAL mode
        adj_avg = Rolling(120)          # average over 2 minutes

        while True:
            keys.poll()
            leds.update(disp.ff, disp.fps)

            # Stopped (and not in menu): show start TC, PLAY starts, FF/FR adjust
            if pt.eng.is_stopped() and menu_hidden == True:
                if keys.play.pressed():
                    callback_stop_start()
                    while pt.eng.is_stopped():
                        utime.sleep(0.01)
                    break

                if keys.ff.repeat():
                    step_start_tc(1, keys.ff.held_for())
                elif keys.fr.repeat():
                    step_start_tc(-1, keys.fr.held_for())

                if OLED and keys.menu.pressed():
                    menu.reset()
                    menu_hidden = False
                    timerP.stop()
                    break

                if OLED and stop_asc != pt.eng.tc.to_ascii(False):
                    stop_asc = draw_stopped(timecode_fb, ty)
                utime.sleep(0.01)
                continue

            # Monitor battery every 1s and eval
            if batTimer.repeat_execution():
                if (powersave_active and powersave > 1):
                    # ADCs currently 'stall' in hardware powersave
                    # temporarily exit to make reading
                    pt.eng.set_powersave(False)
                    utime.sleep(0.1)
                    bat_avg.store(bat_raw.read())
                    pt.eng.set_powersave(True)
                else:
                    bat_avg.store(bat_raw.read())

                #print(disp.to_ascii(), bat_avg.read())

                # Dead Battery - turn off Pico, wake with buttons
                if bat_avg.read() < 2.5 and batWarn.started:
                    callback_power_off()

                # Warn user battery is low
                if bat_avg.read() < 3.2:
                    if not batWarn.started:
                        batWarn.start()

            if OLED and menu_hidden == False:
                if keys.up.repeat(200):
                    menu.move(-1)
                elif keys.dn.repeat(200):
                    menu.move(1)
                elif keys.play.pressed():
                    menu.click()
                elif keys.menu.pressed() or keys.stop.pressed():
                    # don't let a held STOP also stop TX after closing menu
                    keys.stop.held_done = True
                    callback_exit()
                timerP.start()
                if menu_hidden == False:
                    menu.draw()

                # Clear screen after Menu Exits
                if menu_hidden == True:
                    stop_asc = None
                    OLED.fill(0x0000)
                    OLED.text("MENU" ,0,2,OLED.white)
                    OLED.text(displayfps + ("*" if calibration != None else ""), \
                            126,2,OLED.white,1,1)
                    OLED.show()

                    tx_asc="--------"
                    tx_ticks = 0
                    tx_loop = 0
                    tx_ub = ""
                    rx_ub = ""
                    timerP.start()
            else:
                if keys.any_pressed():
                    if powersave_active == True:
                        if pt.eng.get_powersave():
                            pt.eng.set_powersave(False)
                        powersave_active = False
                        if OLED:
                            OLED.poweron()
                        timerP.start()

                        print("Exiting PowerSave")

                    elif OLED and keys.menu.pressed():
                        # enter the Menu...
                        menu.reset()
                        menu_hidden = False
                        timerP.stop()

                # Hold STOP for 1s to stop TX (and any Monitor/Jam)
                if keys.stop.held(1000) and not powersave_active:
                    callback_stop_start()
                    break

                # Hold DN for 3s to (re)start jam
                if pt.eng.mode <= pt.MONITOR and keys.dn.held(3000) and \
                        not powersave_active:
                    callback_jam()

                # Check whether to enter power save mode
                if pt.eng.mode == pt.RUN:
                    if powersave_active == False and powersave > 0:
                        if timerP.finished():
                            print("Entering PowerSave")
                            utime.sleep(0.1)

                            if powersave > 1:
                                pt.eng.set_powersave(True)
                            powersave_active = True
                            if OLED:
                                OLED.poweroff()
                            timerP.stop()

                    # If power save is active, we don't update the screen
                    if powersave_active == True:
                        utime.sleep(0.1)
                        if powersave > 1:
                            powersave_active = pt.eng.get_powersave()
                            if not powersave_active:
                                # hardware exited, disable hardware powersave option
                                powersave = 1
                                timerP.start()

                        # Low Battery - disable powersave so we can notify on screen
                        if bat_avg.read() < 3.0:
                            if pt.eng.get_powersave():
                                pt.eng.set_powersave(False)
                            powersave_active = False
                            powersave = 0

                        if powersave_active:
                            continue
                        else:
                            if OLED:
                                OLED.poweron()
                            timerP.start()

                            print("Powersave Exited")

                t1 = pt.tx_ticks_us
                disp.from_raw(pt.tx_raw)

                # Draw the main TC counter
                # check which characters of the TC have changed
                asc = disp.to_ascii(False)
                if tx_asc != asc:
                    if OLED and (OLED.height > 32 or pt.eng.mode == pt.RUN):
                        for c in range(len(asc)):
                            if asc[c]!=tx_asc[c]:
                                break
                        for i in range(7,(c&6)-1,-1):
                            # blit in reverse order, offsetting to hide ':'
                            OLED.blit(timecode_fb[int(asc[i])],
                                (16*i)-(4 if i&1 else 0), ty)

                        # Drop Frame, convert ":" to "."
                        if disp.df:
                            OLED.fill_rect(96,ty+4,4,4,OLED.black)

                        # blank left most ':'
                        if c < 2:
                            OLED.fill_rect(0,ty,4,16,OLED.black)

                        OLED.show(49 ,64, c*16)
                    elif OLED:
                        # display TX in small characters for small screen
                        asc = disp.to_ascii(True)
                        OLED.fill_rect(0,25,128,10,OLED.black)
                        OLED.text(asc,64,25,OLED.white,1,2)
                        if pt.eng.mode > pt.RUN:
                            OLED.text("TX",0,25,OLED.white)
                        OLED.show(25,32)
                    elif pt.eng.mode == pt.RUN:     # don't flood monitor/calibration prints
                        print(disp.to_ascii()) #, utime.ticks_diff(t1, tx_ticks))

                    tx_asc = asc
                    tx_ticks = t1
                    tx_loop = 0

                    # update Userbits display
                    ub = pt.eng.tc.user_to_ascii()
                    if tx_ub != ub:
                        if OLED and OLED.height > 32:
                            OLED.fill_rect(0,38,128,8,OLED.black)
                            OLED.text(ub,64,38,OLED.white,1,2)
                            OLED.show(38,46)
                        elif OLED:
                            OLED.fill_rect(0,10,128,8,OLED.black)
                            OLED.text(ub,64,10,OLED.white,1,2)
                            OLED.show(10,18)
                        tx_ub = ub


                if pt.eng.mode > pt.RUN:
                    # every code left in FIFO, means that we have outdated TC
                    asc = pt.eng.rc.to_ascii()

                    if rx_asc != asc:
                        if OLED:
                            OLED.fill_rect(0,ry,128,10,OLED.black)
                            #OLED.text(asc,125,ry,OLED.white,1,1)
                            OLED.text(asc,64,ry,OLED.white,1,2)
                            OLED.show(ry,32)
                        rx_asc = asc

                    # Show RX Userbits
                    ub = pt.eng.rc.user_to_ascii()
                    if rx_ub != ub:
                        if OLED and OLED.height > 32:
                            OLED.fill_rect(0,12,128,8,OLED.black)
                            OLED.text(ub,64,12,OLED.white,1,2)
                            OLED.show(12,20)
                        rx_ub = ub

                    # Draw an error bar to represent timing phase between TX and RX
                    # Positive Delta = TX is ahead of RX, bar is shown to the right
                    # and should increase 'duty' to slow down it's bit-clock
                    now = utime.time()
                    if pt.eng.mode == pt.MONITOR:
                        rx_snap.copy_from(pt.eng.rc)
                        d = (((4294967295 - pt.rx_ticks + 188) % 640) - 320) / 640
                        phase.store(d, now)

                        # Pause for a bit, more if we're trying to calibrate
                        if monTimer == None:
                            '''
                            if cal_after_jam > 0:
                                # wait 1m
                                monTimer = Neotimer(60000)
                                monTimer.start()
                            else:
                            '''
                            # wait 1s
                            monTimer = Neotimer(1000)
                            monTimer.start()

                        elif monTimer.finished():
                            if cal_after_jam > 0:
                                if pid.auto_mode == False:
                                    pid.set_auto_mode(True, last_output=pt.eng.calval)
                                    monTimer = Neotimer(1000)

                                ''' # disabled for new timer test
                                # we'll start calibration with 1s period for 400s, then 
                                # switch to specified period for more accurate calibration
                                if cal_after_jam < 340:
                                    phase.purge(now - 1)
                                    adjust = pid(phase.read())
                                    pt.eng.micro_adjust(adjust, 1000)
                                else:
                                    phase.purge(now - period)
                                    adjust = pid(phase.read())
                                    pt.eng.micro_adjust(adjust, period * 1000)

                                print(disp.to_ascii(), d, phase.read(), pt.eng.calval, \
                                      temp_avg.store_read(sensor.read()), \
                                      adj_avg.store_read(adjust), \
                                      pt.eng.tc.user_to_ascii(), \
                                      pid.components)
                                '''
                                adjust = pid(d)
                                pt.eng.micro_adjust(adjust, period * 1000)
                                print(log_line(disp, rx_snap, d, phase.read(),
                                               sensor, temp_avg),
                                      "adj:", adjust, pid.components)

                                # stop calibration after 10mins and save calculated value
                                cal_after_jam += 1
                                if cal_after_jam > 540:
                                    ''' # shouldn't need to average anything
                                    new_cal_value = adj_avg.read()
                                    pt.eng.micro_adjust(new_cal_value, period * 1000)

                                    # Purge everything, to clean up memory!
                                    phase.purge(now)
                                    adj_avg.purge(1)
                                    gc.collect()
                                    ''' # just use actual value
                                    new_cal_value = pid(phase.read())

                                    config.set('calibration', displayfps, new_cal_value)
                                    config.set('calibration', 'period', period)
                                    calibration = new_cal_value

                                    if OLED and  menu_hidden == True:
                                        OLED.fill_rect(0,0,128,10, OLED.black)
                                        OLED.text("MENU" ,0,2,OLED.white)
                                        OLED.text(displayfps + ("*" if calibration != None else ""), \
                                                126,2,OLED.white,1,1)
                                        OLED.show(0,10)

                                    if calibrate == 1:
                                        callback_setting_calibrate("No")

                                    cal_after_jam = 0
                                    pid.auto_mode = False

                            else:
                                print(log_line(disp, rx_snap, d, phase.read(),
                                               sensor, temp_avg))

                            monTimer.start()

                        if OLED and OLED.height <= 32:
                            if pt.eng.mode == pt.MONITOR and cal_after_jam > 0:
                                # CAL = Sync'ed to RX and calibrating XTAL
                                OLED.text("CAL ",0,ry,OLED.white)
                            else:
                                OLED.text("RX  ",0,ry,OLED.white)

                        if OLED:
                            OLED.vline(63, ly+1, 2, OLED.white)
                            if zoom == True:
                                length = int(1280 * d)
                                OLED.vline(0, ly, 4, OLED.black)
                                OLED.vline(125, ly, 4, OLED.black)
                            else:
                                length = int(128 * d)

                                # markers at side to indicate full view
                                # -1/2 to +1/2 a frame is displayed
                                OLED.vline(0, ly, 4, OLED.white)
                                OLED.vline(125, ly, 4, OLED.white)

                            if d > 0:
                                OLED.hline(63, ly+1, length, OLED.white)
                                OLED.hline(63, ly+2, length, OLED.white)
                            else:
                                OLED.hline(63+length, ly+1, -length, OLED.white)
                                OLED.hline(63+length, ly+2, -length, OLED.white)

                    if pt.eng.mode > pt.MONITOR:
                        if OLED:
                            OLED.text("Jam ",0,ry,OLED.white)

                            # Draw a line representing time until Jam complete
                            OLED.vline(0, ly, 4, OLED.white)
                            OLED.hline(0, ly+1, pt.eng.mode * 2, OLED.white)
                            OLED.hline(0, ly+2, pt.eng.mode * 2, OLED.white)

                        cal_after_jam = calibrate

                    if pt.eng.mode > pt.RUN:
                        if OLED:
                            # Show RX bar
                            OLED.show(ry,ly+4)

                            # clear bar ready for next frame
                            OLED.hline(1, ly+1, 126, OLED.black)
                            OLED.hline(1, ly+2, 125, OLED.black)

                        if not (monitor or cal_after_jam) \
                               and pt.eng.mode == pt.MONITOR:
                            if OLED:
                                OLED.fill_rect(0,12,128,OLED.height-12,OLED.black)
                                OLED.show()
                            pt.eng.mode = pt.RUN
                            tx_asc = "--------"
                            tx_ub = ""
                    else:
                        monitor = False

                        # catch if user has cancelled jam/calibrate
                        cal_after_jam = 0
                        pid.auto_mode = False

                        # Purge everything, to clean up memory!
                        phase.purge(now)
                        adj_avg.purge(1)
                        gc.collect()

            if batWarn.finished():
                if bat_avg.read() < 3.2:
                    if OLED:
                        OLED.fill_rect(0,38,128,10, \
                                (OLED.white if not pt.tx_raw & 0x00000100 else OLED.black))
                        OLED.text("Battery Low",64,38, \
                                (OLED.white if pt.tx_raw & 0x00000100 else OLED.black),1,2)
                        OLED.show(38, 46)
                    else:
                        print("Battery Low")
                    batWarn.start()
                else:
                    batWarn.stop()
                    tx_ub = ""

            if pt.eng.mode == pt.HALTED:
                if OLED:
                    OLED.fill_rect(0,51,128,10,OLED.black)
                    OLED.text("Underflow Error",64,53,OLED.white,1,2)
                    OLED.show(49 ,64)
                else:
                    print("HALTED")
                pt.stop = True

            if pt.eng.is_stopped():
                break

#---------------------------------------------

if __name__ == "__main__":
    print("Pico-Timecode (PT-OLED13) " + pt.VERSION)
    print("www.github.com/mungewell/pico-timecode")
    utime.sleep(2)

    OLED_display_thread(pt.MONITOR)
