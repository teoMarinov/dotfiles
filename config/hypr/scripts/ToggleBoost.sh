#!/usr/bin/env bash
# Toggles CPU turbo boost and remembers the choice across reboots.
#
#   ToggleBoost.sh            flip boost on/off (SUPER + ALT + P)
#   ToggleBoost.sh on|off     set it explicitly
#   ToggleBoost.sh restore    re-apply the saved choice, silently (autostart.lua)
#   ToggleBoost.sh status     print the current state
#
# The kernel resets boost to "on" at every boot, so the choice is saved in
# $STATE_FILE and re-applied when Hyprland starts.
#
# Writing the sysfs knob needs a one-time root step that makes it writable by
# the wheel group (re-applied by systemd at every boot):
#
#   echo 'z /sys/devices/system/cpu/cpufreq/boost 0664 root wheel' \
#     | sudo tee /etc/tmpfiles.d/cpu-boost.conf
#   sudo systemd-tmpfiles --create /etc/tmpfiles.d/cpu-boost.conf

BOOST="/sys/devices/system/cpu/cpufreq/boost"
STATE_FILE="${XDG_STATE_HOME:-$HOME/.local/state}/cpu-boost"
iDIR="$HOME/.config/swaync/images"

notify() {
  # The hint makes repeated toggles replace one notification instead of stacking.
  notify-send -i "$iDIR/info.png" \
    -h string:x-canonical-private-synchronous:cpu-boost "CPU boost" "$1"
}

apply() { # apply <0|1>
  if ! { echo "$1" >"$BOOST"; } 2>/dev/null; then
    echo "ToggleBoost: cannot write $BOOST (see the root step in this script)" >&2
    return 1
  fi
}

set_boost() { # set_boost <0|1>
  if ! apply "$1"; then
    notify "No permission to change it. Run the one-time root step in ToggleBoost.sh"
    exit 1
  fi
  mkdir -p "$(dirname "$STATE_FILE")"
  echo "$1" >"$STATE_FILE"
  if [[ "$1" == 1 ]]; then
    notify "On (full speed)"
  else
    notify "Off (cooler, base clock only)"
  fi
}

if [[ ! -r "$BOOST" ]]; then
  echo "ToggleBoost: $BOOST not found" >&2
  exit 1
fi

case "${1:-toggle}" in
  toggle)
    if [[ "$(<"$BOOST")" == 1 ]]; then set_boost 0; else set_boost 1; fi
    ;;
  on) set_boost 1 ;;
  off) set_boost 0 ;;
  restore)
    # No saved choice yet: leave the kernel default alone.
    [[ -f "$STATE_FILE" ]] || exit 0
    saved="$(<"$STATE_FILE")"
    [[ "$saved" == 0 || "$saved" == 1 ]] || exit 0
    apply "$saved"
    ;;
  status)
    if [[ "$(<"$BOOST")" == 1 ]]; then echo on; else echo off; fi
    ;;
  *)
    echo "usage: ${0##*/} [toggle|on|off|restore|status]" >&2
    exit 2
    ;;
esac
