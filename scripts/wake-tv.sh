#!/bin/sh
# PRE_PLAY_HOOK: unlock a locked session if needed, wake the HDMI TV, then
# switch to the media workspace. Runs with DISPLAY/PATH from the bot's hook env.
#
# Why: when the TV is in DPMS sleep, launching mpv lands the window on the
# laptop instead of the TV. Manually nudging the pointer onto the TV (via
# x2x) wakes it and fixes the target — this reproduces that nudge, but only
# when the screen is actually asleep, so an already-on TV pays no latency.
#
# The mouse jiggle moves and immediately moves back: non-destructive, just
# enough input to register. The sleep covers HDMI link re-negotiation, which
# otherwise loses the race with mpv's window mapping.

# Unlock only when a locker is active; an unlocked session is a no-op.
locked=0
if pgrep -x i3lock >/dev/null 2>&1; then
  locked=1
elif [ -n "${XDG_SESSION_ID:-}" ] &&
  [ "$(loginctl show-session "$XDG_SESSION_ID" -p LockedHint --value 2>/dev/null)" = "yes" ]; then
  locked=1
fi
if [ "$locked" = 1 ]; then
  loginctl unlock-session ${XDG_SESSION_ID:+"$XDG_SESSION_ID"} 2>/dev/null || true
  # xss-lock normally dismisses i3lock on the logind unlock signal; kill it
  # directly as a fallback for locks not tracked by logind.
  pkill -x i3lock 2>/dev/null || true
  sleep 0.2
fi

case "$(xset -q 2>/dev/null | grep -oE 'Monitor is (On|Off|in Standby|in Suspend)')" in
  "Monitor is On" | "")
    : ;;  # awake (or DPMS unavailable) — nothing to wake
  *)
    xset dpms force on
    xdotool mousemove_relative -- 3 3
    xdotool mousemove_relative -- -3 -3
    sleep 1.5  # let the HDMI link come back before mpv maps its window
    ;;
esac

exec i3-msg workspace 10
