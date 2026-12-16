#!/bin/sh

set -x

unset LD_LIBRARY_PATH
unset LD_PRELOAD

source /usr/data/zmod/zmod/.shell/0.sh

if [ ${C5PRO} -eq 1 ]; then
    # До запуска firmwareExe временно ограничиваем индексы родной палитрой.
    filament="${FFCONFIG}/filament.json"
    backup="${MOD_CONF}/mod_data/filament_colors.backup.json"
    pattern='("ex[0-3]_filament_color"[[:space:]]*:[[:space:]]*)(2[4-9]|[3-9][0-9]|[1-9][0-9]{2,})([[:space:]]*[,}]|[[:space:]]*$)'
    if grep -Eq "$pattern" "$filament"; then
        [ -f "$backup" ] || cp -p "$filament" "$backup"
        sync
        sed -i -r "s/$pattern/\123\3/g" "$filament"
    fi
    grep -q '^display_off = 1$' "${MOD_CONF}/mod_data/variables.cfg" || rm -f "$backup"
    sync
    source /usr/data/zmod/zmod/.shell/patch_c5pro.sh
fi
[ ${AD5X} -eq 1 ]  && source /usr/data/zmod/zmod/.shell/patch_ad5x.sh

CHECH_ARCH=`uname -m`
if [ "${CHECH_ARCH}" == "armv7l" ]; then
    CONFIG_DIR="/opt/config"
else if [ "${CHECH_ARCH}" == "mips" ]; then
    CONFIG_DIR="/usr/data/config"
fi
fi

app_startup_mcu()
{

    CONTROL_DIR=${PROGRAM_DIR}control/
    cd ${CONTROL_DIR}
    if [ ${AD5X} -eq 1 ]; then
        CONTROL_VERSION=`ls -d [0-9]*/ | sort -Vr | head -n 1`
    fi
    if [ ${AD5M} -eq 1 ]; then
        CONTROL_VERSION=`ls -d [0-9]*/ | sort -t '.' -k1,1n -k2,2n -k3,3n -r | head -n 1`
    fi

    if grep -q "klippernew = 1" ${MOD_CONF}/mod_data/variables.cfg; then
        echo "Klipper New"
        KLIPPERNEW=1
    else
        echo "Родной Klipper"
        KLIPPERNEW=0
    fi

    CONTRIL_FLAG=${CONTROL_DIR}${CONTROL_VERSION}Update
    CONTRIL_M=${CONTROL_DIR}${CONTROL_VERSION}UpdateM

    if  [ -f "${CONTRIL_M}" ] || [ -f ${CONTRIL_FLAG} ]; then
        [ ${KLIPPERNEW} -eq 1 ] && mount -o bind /usr/data/zmod/zmod/.shell/update_mcu.sh ${CONTROL_DIR}${CONTROL_VERSION}run.sh
        if [ ${AD5X} -eq 1 ]; then
            cd ${CONTROL_DIR}${CONTROL_VERSION}
            ./run.sh
            reboot -f
        fi
    else
        [ ${KLIPPERNEW} -eq 1 ] && mount -o bind /usr/data/zmod/zmod/.shell/klippernew.sh ${KLIPPER_DIR}/start.sh
    fi
}

mv ${CONFIG_DIR}/mod_data/log/app_startup_mcu.4.log ${CONFIG_DIR}/mod_data/log/app_startup_mcu.5.log 2>/dev/null
mv ${CONFIG_DIR}/mod_data/log/app_startup_mcu.3.log ${CONFIG_DIR}/mod_data/log/app_startup_mcu.4.log 2>/dev/null
mv ${CONFIG_DIR}/mod_data/log/app_startup_mcu.2.log ${CONFIG_DIR}/mod_data/log/app_startup_mcu.3.log 2>/dev/null
mv ${CONFIG_DIR}/mod_data/log/app_startup_mcu.1.log ${CONFIG_DIR}/mod_data/log/app_startup_mcu.2.log 2>/dev/null
mv ${CONFIG_DIR}/mod_data/log/app_startup_mcu.log ${CONFIG_DIR}/mod_data/log/app_startup_mcu.1.log 2>/dev/null

app_startup_mcu &>${CONFIG_DIR}/mod_data/log/app_startup_mcu.log
