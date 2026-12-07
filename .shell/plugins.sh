#!/bin/sh
# (C) 2024-2026 ghzserg https://github.com/ghzserg/zmod

source /usr/data/zmod/zmod/.shell/0.sh

if [ "$2" = "Disable" ]; then
    if [ "${ZLANG}" != 'ru' ]; then
        echo "Disable plugin $1"
    else
        echo "Выключаю плагин $1"
    fi

    PLUGIN_DIR="${MOD_CONF}/mod_data/plugins/$1"

    if [ -x "${PLUGIN_DIR}/uninstall.sh" ]; then
        (cd "${PLUGIN_DIR}" && ./uninstall.sh) || exit 1
    fi

    sed -i "/plugins\/$1\//d" "${MOD_CONF}/mod_data/plugins.cfg" || exit 1
    echo "FIRMWARE_RESTART" >/tmp/printer
    exit 0
fi

get_origin_from_config() {
  local config_file="$1"
  local section="[update_manager $2]"

  awk -v section="$section" '
    BEGIN { in_section = 0 }
    /^\[.*\]$/ {
      if ($0 == section) {
        in_section = 1
      } else if (in_section) {
        exit
      }
      next
    }
    in_section && /^origin[[:space:]]*:/ {
      gsub(/^[[:space:]]*origin[[:space:]]*:[[:space:]]*/, "")
      gsub(/[[:space:]]+$/, "")
      print
      exit
    }
  ' "$config_file"
}

<<<<<<< HEAD
if [ "$2" != "Enable" ] || grep -q "^\[update_manager $1\]" ${MOD_CONF}/moonraker.conf || grep -q "^\[update_manager $1\]" ${MOD_CONF}/mod_data/user.moonraker.conf || grep -q "^\[update_manager $1\]" ${MOD_CONF}/mod_data/extra_plugins.moonraker.conf; then
=======
if [ "$2" = "Enable" ] && { grep -q "^\[update_manager $1\]" ${MOD_CONF}/moonraker.conf || grep -q "^\[update_manager $1\]" ${MOD_CONF}/mod_data/user.moonraker.conf || grep -q "^\[update_manager $1\]" ${MOD_CONF}/mod_data/extra_plugins.moonraker.conf; }; then
>>>>>>> 5ea40f92bda92005d941e123efd93ae46befb6fb
    url=$(get_origin_from_config ${MOD_CONF}/moonraker.conf "$1")
    if [ "$url" == "" ]; then
        url=$(get_origin_from_config ${MOD_CONF}/mod_data/user.moonraker.conf "$1")
        if [ "$url" == "" ]; then
            url=$(get_origin_from_config ${MOD_CONF}/mod_data/extra_plugins.moonraker.conf "$1")
        fi
    fi
    if [ "$url" != "" ]; then
        if ! [ -d "${MOD_CONF}/mod_data/plugins/$1" ]; then
            if ! [ -f /ZMOD ]; then
                unset LD_LIBRARY_PATH
                unset LD_PRELOAD
                chroot ${MOD} git clone "${url}" "${MOD_CONF}/mod_data/plugins/$1"
            else
                git clone "${url}" "${MOD_CONF}/mod_data/plugins/$1"
            fi
        else
            if ! [ -f /ZMOD ]; then
                unset LD_LIBRARY_PATH
                unset LD_PRELOAD
                chroot ${MOD} /bin/bash -c "cd \"${MOD_CONF}/mod_data/plugins/$1\" && git pull"
            else
                cd "${MOD_CONF}/mod_data/plugins/$1"
                git pull
            fi
        fi
    fi

    if ! [ -f /ZMOD ]; then
        unset LD_LIBRARY_PATH
        unset LD_PRELOAD
        chroot ${MOD} /usr/data/zmod/zmod/.shell/reset_git.sh $1
    else
        /usr/data/zmod/zmod/.shell/reset_git.sh "$1"
    fi

    if [ "$2" = "Enable" ] && ! [ -f "${MOD_CONF}/mod_data/plugins/$1/$1.cfg" ] && ! [ -f "${MOD_CONF}/mod_data/plugins/$1/${ZLANG}/$1.cfg" ]; then
        if [ "${ZLANG}" != 'ru' ]; then
            echo "Plugin $1 not found in mod_data/plugins/$1/$1.cfg and mod_data/plugins/$1/${ZLANG}/$1.cfg"
        else
            echo "Основной файл плагина $1 не найден в mod_data/plugins/$1/$1.cfg и mod_data/plugins/$1/${ZLANG}/$1.cfg"
        fi
        exit 1
    fi

    cd "${MOD_CONF}/mod_data/plugins/$1"
    if [ "$2" = "Enable" ]; then
        if [ "${ZLANG}" != 'ru' ]; then
            echo "Enable plugin $1"
        else
            echo "Включаю плагин $1"
        fi

        sed -i "/plugins\/$1\//d" ${MOD_CONF}/mod_data/plugins.cfg
        if [ -f "${MOD_CONF}/mod_data/plugins/$1/${ZLANG}/$1.cfg" ]; then
            echo "[include plugins/$1/${ZLANG}/$1.cfg]" >>${MOD_CONF}/mod_data/plugins.cfg
        else
            echo "[include plugins/$1/$1.cfg]" >>${MOD_CONF}/mod_data/plugins.cfg
        fi

        [ -x "${MOD_CONF}/mod_data/plugins/$1/install.sh" ] && "${MOD_CONF}/mod_data/plugins/$1/install.sh"
    fi
    echo "FIRMWARE_RESTART" >/tmp/printer
else
    if [ "${ZLANG}" != 'ru' ]; then
        echo "Plugin $1 not found in moonraker.conf, mod_data/extra_plugins.moonraker.conf, mod_data/user.moonraker.conf"
    else
        echo "Плагин $1 не найден в файлах moonraker.conf, mod_data/extra_plugins.moonraker.conf, mod_data/user.moonraker.conf"
    fi
fi
