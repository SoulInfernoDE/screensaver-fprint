#!/usr/bin/python3
# Copyright (C) 2026 soul-inferno <3682343+SoulInfernoDE@users.noreply.github.com>
#
# This file is part of screensaver-fprint, a fork of cinnamon-screensaver.
#
# This program is free software; you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation; either version 2 of the License, or (at your option)
# any later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
# FITNESS FOR A PARTICULAR PURPOSE.  See the GNU General Public License for
# more details.
#
# You should have received a copy of the GNU General Public License along with
# this program.  If not, see <http://www.gnu.org/licenses/>.

"""
The fingerprint panel for the unlock dialog.

Same behaviour, same artwork and the same timings as greeter-fprint's panel,
so the lock screen and the login screen tell the user the same story:

    WAITING   Mint logo glows yellow, breathing, while the reader waits.
    FAILED    Mint logo flashes red for FLASH_MS, then back to WAITING.
    SUCCESS   Mint logo glows green for FLASH_MS, then success_finished.
    PASSWORD  Tux swaps the logo for a "Password:" sign, because the reader
              gave up and PAM fell through to the password.

A flash owns the panel for its full duration: pam_fprintd sends "Failed to
match fingerprint" and, milliseconds later, the next "place your finger", and
without that rule the red is set and overwritten before it can be seen. States
arriving mid-flash are queued and applied when it ends.

The artwork is shared with greeter-fprint rather than duplicated - see
TUX_PATHS.
"""

import gettext
import math
import os
import sys
import traceback

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('PangoCairo', '1.0')
from gi.repository import Gtk, Gdk, GdkPixbuf, Gio, GLib, GObject, Pango, PangoCairo
import cairo

# See fingerprintMessages.py: shared catalogue, and not named "_" because
# cinnamon-screensaver installs its own _ into builtins.
_p = gettext.translation("greeter-fprint", "/usr/share/locale",
                         fallback=True).gettext

HIDDEN = "hidden"
WAITING = "waiting"
FAILED = "failed"
SUCCESS = "success"
PASSWORD = "password"
# Wrong password, not wrong finger: the sign stays up - we are still in
# password mode - and only the message goes red. Flashing the logo would say
# "your finger was rejected", which is not what happened.
PASSWORD_FAILED = "password-failed"

# The spec is 1.5s for both flashes. SUCCESS spends it before the screen
# actually unlocks, so it is a real (deliberate) delay.
FLASH_MS = 1500

# Tux is installed by greeter-fprint; the in-tree copy is the fallback for a
# machine that only has the screensaver fork.
TUX_PATHS = [
    "/usr/share/greeter-fprint/tux-fprint.svg",
    "/usr/share/cinnamon-screensaver/tux-fprint.svg",
]

MINT_LOGO = "/usr/share/icons/hicolor/scalable/apps/linuxmint-logo-badge-symbolic.svg"

# The sounds are installed by greeter-fprint as well, beside Tux.
SOUND_DIRS = [
    "/usr/share/greeter-fprint/sounds",
    "/usr/share/cinnamon-screensaver/sounds",
]
# The fingerprint sounds' own volume setting and media role, shared with
# greeter-fprint's session sounds. Canberra plays event sounds under the role
# "event", which PipeWire files as "Notification" - the role Cinnamon's "Sounds
# volume" slider controls and WirePlumber remembers volumes under. A role of
# their own keeps the fingerprint slider and Cinnamon's apart.
VOLUME_SCHEMA = "io.github.soulinfernode.fprint-sounds"
MEDIA_ROLE = "fingerprint"


def volume_db(percent):
    """The slider's percent as the whole-decibel gain canberra.volume takes,
    or None for silence. Cubic like PulseAudio's percentages; whole decibels
    because canberra parses the value with strtod(), and this process runs
    with the user's LC_NUMERIC - "-6.0" is invalid under a German locale.
    Same function as greeter-fprint's session_sounds.volume_db()."""
    if percent <= 0:
        return None
    return int(round(60 * math.log10(min(percent, 100) / 100)))


def volume_percent():
    source = Gio.SettingsSchemaSource.get_default()
    if source is None or source.lookup(VOLUME_SCHEMA, True) is None:
        return 100                      # schema not installed: full level
    return Gio.Settings(schema_id=VOLUME_SCHEMA).get_int("volume")


SOUND_FILES = {
    FAILED: "fingerprint-failure.oga",
    PASSWORD_FAILED: "fingerprint-failure.oga",   # rejected is rejected
    SUCCESS: "fingerprint-success.oga",
    PASSWORD: "fingerprint-password.oga",
}

TUX_WIDTH = 132
LOGO_SIZE = int(TUX_WIDTH * 0.26)

# Room for the glow: it hangs above and outside Tux's own outline, and would
# otherwise be clipped by the drawing area.
TOP_PAD = int(LOGO_SIZE * 0.9)
SIDE_PAD = int(LOGO_SIZE * 1.6)

# Where the logo hangs, as a fraction of the artwork's viewBox: just beyond the
# raised flipper's tip, above and to the left of the head. Keep in sync with
# tux-fprint.svg.
HAND_X = 0.105
HAND_Y = 0.085

COLOURS = {
    FAILED:  (0.90, 0.22, 0.21),
    SUCCESS: (0.24, 0.72, 0.34),
    WAITING: (1.00, 0.80, 0.10),
}

# The message takes the colour the logo has right now - the sentence and the
# glow are one signal, not two. PASSWORD has no signal colour, so it is white.
LABEL_COLOURS = {
    FAILED:          "#e63836",
    PASSWORD_FAILED: "#e63836",
    SUCCESS:         "#3db857",
    PASSWORD:        "#ffffff",
    WAITING:         "#ffcc1a",
}


class FingerprintPanel(Gtk.Box):
    __gsignals__ = {
        "success-finished": (GObject.SignalFlags.RUN_LAST, None, ()),
    }

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        self.set_halign(Gtk.Align.CENTER)
        self.set_no_show_all(True)

        self.state = HIDDEN
        self.pulse = 0.0
        self.pulse_timer = 0
        self.flash_timer = 0
        self.pending = None          # (state, text) queued during a flash
        self.sound_context = None    # GSound.Context, created on first use
        self.password_text = ""      # restored after a PASSWORD_FAILED flash

        # Whether a re-arm ("place your finger" arriving while we are already
        # waiting) should be read as "the last finger was rejected".
        #
        # It should here, and only here. pam_fprintd reports a rejection as
        # PAM_ERROR_MSG and then re-arms by re-sending the ordinary prompt -
        # and cinnamon-screensaver's PAM helper drops PAM_ERROR_MSG without
        # forwarding it, so the repeat is the only trace the rejection leaves.
        # The greeter gets the real message and leaves this off, rather than
        # inferring the same thing twice.
        self.rearm_means_failure = False

        self.tux = self._load_tux()
        self.logo = self._load(MINT_LOGO, LOGO_SIZE, LOGO_SIZE)

        self.canvas = Gtk.DrawingArea()
        height = self.tux.get_height() if self.tux else 150
        self.canvas.set_size_request(TUX_WIDTH + 2 * SIDE_PAD, height + TOP_PAD + 12)
        self.canvas.connect("draw", self.on_draw)
        self.canvas.show()
        self.pack_start(self.canvas, False, False, 0)

        self.message_label = Gtk.Label("")
        self.message_label.set_halign(Gtk.Align.CENTER)
        self.message_label.set_justify(Gtk.Justification.CENTER)

        # NOT the "auth-message" class: in cinnamon-screensaver's theme that is
        # the error label, which is red whatever it says - so every fingerprint
        # message came out looking like a failure. Own provider, colour follows
        # the state instead.
        self.label_style = Gtk.CssProvider()
        self.message_label.get_style_context().add_provider(
            self.label_style, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self._apply_label_colour()

        self.message_label.show()
        self.pack_start(self.message_label, False, False, 0)

    def _apply_label_colour(self):
        colour = LABEL_COLOURS.get(self.state, LABEL_COLOURS[WAITING])
        css = ("label { color: %s; font-size: 15px; font-weight: 500;"
               " text-shadow: 0 1px 4px rgba(0, 0, 0, 0.75); }" % colour)
        self.label_style.load_from_data(css.encode())

    # --- loading ---------------------------------------------------------

    def _load(self, path, width, height):
        try:
            return GdkPixbuf.Pixbuf.new_from_file_at_scale(path, width, height, True)
        except GLib.Error:
            return None

    def _load_tux(self):
        for path in TUX_PATHS:
            pixbuf = self._load(path, TUX_WIDTH, -1)
            if pixbuf is not None:
                return pixbuf
        print("fingerprintPanel: no tux artwork found in %s" % ", ".join(TUX_PATHS))
        return None

    # --- state transitions ------------------------------------------------

    def show_waiting(self, text):
        if (self.rearm_means_failure
                and self.state == WAITING
                and self.flash_timer == 0):
            # The reader only re-arms after rejecting something.
            self._set_state(FAILED, _p("Fingerprint not recognised"))
            self._set_state(WAITING, text)   # queued behind the flash
            return

        self._set_state(WAITING, text)

    def show_failure(self, text):
        self._set_state(FAILED, text)

    def show_retry(self, text):
        """A retry hint means the previous attempt failed.

        Whether that is news depends on the channel. In the greeter PAM's own
        "Failed to match fingerprint" arrives first, so the retry is just the
        reader re-arming. On the lock screen it never arrives at all -
        cinnamon-screensaver's PAM helper drops PAM_ERROR_MSG without
        forwarding it - so the retry hint is the *only* evidence the user gets
        that a finger was rejected, and it has to carry the red.

        One rule covers both: say it failed unless we just said so.
        """
        if self.state == FAILED or self.flash_timer != 0:
            self._set_state(WAITING, text)
        else:
            self._set_state(FAILED, text)

    def show_success(self, text):
        self._set_state(SUCCESS, text)

    def show_password_fallback(self, text):
        self.password_text = text
        self._set_state(PASSWORD, text)

    def show_password_failure(self, text):
        """The typed password was wrong - the finger had nothing to do with it."""
        self._set_state(PASSWORD_FAILED, text)

    def reset(self):
        self._set_state(HIDDEN, "")

    def is_active(self):
        return self.state != HIDDEN

    def _set_state(self, new_state, text):
        # A flash owns the panel for its full FLASH_MS; see the module
        # docstring for why. Another failure restarts it, reset() is a hard
        # stop that clears the queue.
        if self.flash_timer != 0 and new_state not in (HIDDEN, FAILED, PASSWORD_FAILED):
            self.pending = (new_state, text)
            return

        if self.flash_timer != 0:
            GLib.source_remove(self.flash_timer)
            self.flash_timer = 0

        if new_state == HIDDEN:
            self.pending = None

        previous_state = self.state
        self.state = new_state
        self.message_label.set_text(text)

        if new_state == HIDDEN:
            self._stop_pulse()
            self.hide()
            return

        self.show()
        self.message_label.set_visible(text != "")
        self._play_sound(new_state, previous_state)

        if new_state == WAITING:
            self._start_pulse()
        else:
            self._stop_pulse()

        if new_state in (FAILED, SUCCESS, PASSWORD_FAILED):
            self.flash_timer = GLib.timeout_add(FLASH_MS, self._flash_done, new_state)

        self._apply_label_colour()
        self.canvas.queue_draw()

    def _play_sound(self, new_state, previous_state):
        # Sound follows what is shown, not what arrives - this runs only once a
        # state is actually on screen. WAITING stays silent. A rejection sounds
        # every time, finger or password alike, because each is new feedback.
        # Success and the password sign sound once - and the sign coming back
        # after a wrong password's red flash is not a new sign, so it stays
        # quiet instead of chiming right after the failure sound.
        #
        # How loud is the user's "Fingerprint sounds" slider (sound applet,
        # System Settings); 0 % is silent. It used to follow Cinnamon's
        # "Showing notifications" switch, from before the sounds had a slider
        # of their own - two controls for one thing, one of them hidden.
        #
        # Guarded as a whole: a lock screen that throws here is far worse than
        # one that stays quiet. GSound is imported late for the same reason.
        name = SOUND_FILES.get(new_state)
        if name is None:
            return
        if new_state == SUCCESS and previous_state == SUCCESS:
            return
        if new_state == PASSWORD and previous_state in (PASSWORD, PASSWORD_FAILED):
            return
        try:
            gain = volume_db(volume_percent())
            if gain is None:
                return
            path = next((os.path.join(d, name) for d in SOUND_DIRS
                         if os.path.exists(os.path.join(d, name))), None)
            if path is None:
                return
            if self.sound_context is None:
                gi.require_version('GSound', '1.0')
                from gi.repository import GSound
                context = GSound.Context()
                context.init(None)
                self.sound_context = context
            self.sound_context.play_simple({"media.filename": path,
                                            "media.role": MEDIA_ROLE,
                                            "canberra.volume": str(gain)}, None)
        except Exception:
            sys.stderr.write(traceback.format_exc())

    def _flash_done(self, flashed_state):
        self.flash_timer = 0

        if flashed_state == SUCCESS:
            self.emit("success-finished")
            return GLib.SOURCE_REMOVE

        # Whatever arrived during the flash wins, whichever flash it was. After
        # a wrong password PAM restarts the conversation and arms the reader
        # again, and that "place your finger" lands here - queued behind the
        # red. Forcing the sign back up regardless (which is what this did)
        # left the panel asking for a password while the reader was in fact
        # waiting for a finger.
        if self.pending is not None:
            state, text = self.pending
            self.pending = None
            self._set_state(state, text)
            return GLib.SOURCE_REMOVE

        if flashed_state == PASSWORD_FAILED:
            # Nothing queued: still the password's turn, sign and all.
            self._set_state(PASSWORD, self.password_text)
            return GLib.SOURCE_REMOVE

        # Nothing queued: back to waiting, pam_fprintd retries on its own.
        self.state = WAITING
        self._start_pulse()
        self._apply_label_colour()
        self.canvas.queue_draw()

        return GLib.SOURCE_REMOVE

    # --- animation --------------------------------------------------------

    def _start_pulse(self):
        if self.pulse_timer != 0:
            return
        self.pulse_timer = GLib.timeout_add(40, self._tick)

    def _tick(self):
        self.pulse += 0.09
        if self.pulse > 2 * math.pi:
            self.pulse -= 2 * math.pi
        self.canvas.queue_draw()
        return GLib.SOURCE_CONTINUE

    def _stop_pulse(self):
        if self.pulse_timer != 0:
            GLib.source_remove(self.pulse_timer)
            self.pulse_timer = 0

    # --- drawing ----------------------------------------------------------

    def on_draw(self, widget, cr):
        if self.state == HIDDEN or self.tux is None:
            return False

        alloc = widget.get_allocation()
        tux_x = (alloc.width - self.tux.get_width()) / 2.0
        tux_y = float(TOP_PAD)

        Gdk.cairo_set_source_pixbuf(cr, self.tux, tux_x, tux_y)
        cr.paint()

        hx = tux_x + self.tux.get_width() * HAND_X
        hy = tux_y + self.tux.get_height() * HAND_Y

        if self.state in (PASSWORD, PASSWORD_FAILED):
            self._draw_sign(cr, hx, hy)
        else:
            r, g, b = COLOURS.get(self.state, COLOURS[WAITING])
            intensity = 0.55 + 0.30 * math.sin(self.pulse) if self.state == WAITING else 1.0
            self._draw_logo(cr, hx, hy, r, g, b, intensity)

        return False

    def _draw_logo(self, cr, hx, hy, r, g, b, intensity):
        radius = LOGO_SIZE * 0.95

        glow = cairo.RadialGradient(hx, hy, 2, hx, hy, radius)
        glow.add_color_stop_rgba(0.0, r, g, b, 0.80 * intensity)
        glow.add_color_stop_rgba(0.55, r, g, b, 0.35 * intensity)
        glow.add_color_stop_rgba(1.0, r, g, b, 0.0)
        cr.set_source(glow)
        cr.arc(hx, hy, radius, 0, 2 * math.pi)
        cr.fill()

        if self.logo is None:
            return

        # The logo pixbuf is used purely as an alpha mask, so the silhouette
        # takes the state colour - one file, three colours.
        Gdk.cairo_set_source_pixbuf(cr, self.logo,
                                    hx - self.logo.get_width() / 2.0,
                                    hy - self.logo.get_height() / 2.0)
        mask = cr.get_source()
        cr.set_source_rgba(r, g, b, 0.55 + 0.45 * intensity)
        cr.mask(mask)

    def _draw_sign(self, cr, hx, hy):
        # Proportional to Tux: at a fixed size the sign covered his face on the
        # lock screen, where the artwork is drawn smaller than in the greeter.
        width = int(TUX_WIDTH * 0.62)
        height = int(width * 0.44)
        radius = 8
        x, y = hx - width / 2, hy - height / 2

        cr.new_sub_path()
        cr.arc(x + width - radius, y + radius, radius, -math.pi / 2, 0)
        cr.arc(x + width - radius, y + height - radius, radius, 0, math.pi / 2)
        cr.arc(x + radius, y + height - radius, radius, math.pi / 2, math.pi)
        cr.arc(x + radius, y + radius, radius, math.pi, 1.5 * math.pi)
        cr.close_path()

        cr.set_source_rgba(0.99, 0.99, 0.99, 0.97)
        cr.fill_preserve()
        cr.set_source_rgba(0.55, 0.68, 0.29, 1.0)
        cr.set_line_width(2.2)
        cr.stroke()

        layout = PangoCairo.create_layout(cr)
        layout.set_text(_p("Password:"), -1)
        layout.set_font_description(Pango.FontDescription("Ubuntu Bold 10"))

        tw, th = layout.get_pixel_size()
        cr.move_to(x + (width - tw) / 2, y + (height - th) / 2)
        cr.set_source_rgba(0.15, 0.16, 0.17, 1.0)
        PangoCairo.show_layout(cr, layout)
