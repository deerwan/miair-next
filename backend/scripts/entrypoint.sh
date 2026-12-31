#!/bin/sh
set -eu

AVAHI_CONF=""

# Discovery is optional: startup failure must leave the regular receiver usable.
start_discovery() {
    mkdir -p /run/dbus /run/avahi-daemon || return 1
    if ! dbus-send --system --type=method_call --print-reply \
        --dest=org.freedesktop.DBus / org.freedesktop.DBus.ListNames >/dev/null 2>&1; then
        # Container-local files may survive a restart after an unclean exit.
        rm -f /run/dbus/system_bus_socket /run/dbus/pid || return 1
        dbus-uuidgen --ensure || return 1
        dbus-daemon --system --fork --nopidfile || return 1
    fi

    # MIAIR_ENABLE_IPV6 未设置时保持启用 IPv6；0/false/no/off 时仅监听 IPv4，
    # 避免 host 网络下 avahi-daemon 在公网 IPv6 地址上暴露 mDNS。
    use_ipv6=yes
    case "${MIAIR_ENABLE_IPV6:-}" in
        0|false|FALSE|False|no|NO|No|off|OFF|Off) use_ipv6=no ;;
    esac
    if [ "$use_ipv6" = "no" ]; then
        AVAHI_CONF="${MIAIR_AVAHI_CONF:-/tmp/miair-avahi.conf}"
        printf '%s\n' '[server]' 'use-ipv4=yes' 'use-ipv6=no' >"$AVAHI_CONF" || return 1
    fi

    if ! avahi-daemon --check; then
        rm -f /run/avahi-daemon/pid || return 1
        if [ -n "$AVAHI_CONF" ]; then
            avahi-daemon --daemonize --no-chroot -f "$AVAHI_CONF" || return 1
        else
            avahi-daemon --daemonize --no-chroot || return 1
        fi
    fi
}

if ! start_discovery; then
    printf '%s\n' '[MiAir Next] warning: AirPlay 2 discovery unavailable; receiver startup will fall back to AirPlay 1.' >&2
fi

# Reuse the standard image's volume ownership and privilege-drop logic.
exec entrypoint.sh "$@"
