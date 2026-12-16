# (C) 2024-2026 ghzserg https://github.com/ghzserg/zmod
import os
import stat
import logging
import json
import hashlib
import threading
from urllib.parse import quote
from urllib.request import Request, urlopen
from urllib.error import URLError
from zipfile import ZipFile
import xml.etree.ElementTree as ET
from pathlib import Path
import re

POLY_RE = re.compile(r'POLYGON=\[\[(.*?)\]\]')
NUM_RE = re.compile(r'-?\d+(?:\.\d+)?')
PLATE_GCODE_RE = re.compile(r'Metadata/plate_(\d+)\.gcode')
MD5_GCODE_RE = re.compile(rb'^[^\S\n]*(?:N[^\S\n]*\d+[^\S\n]*)?(G(?:17|18|19|2|3))(?![0-9.])', re.M)

# Распаковка 3mf и разбор gcode блокируют реактор Klipper (иначе: MCU shutdown: Timer too close),
# поэтому после каждых WORK_SLICE секунд работы реактору отдаётся управление (reactor.pause(NOW):
UNPACK_CHUNK = 16384          # размер блока чтения/записи при распаковке
WORK_SLICE = 0.015            # сколько секунд подряд можно занимать реактор
LINE_CHECK_EVERY = 32         # в циклах по строкам проверять время раз в N строк

FFCONFIG1='/usr/prog/config/Adventurer5M.json'
FFCONFIG2='/opt/config/Adventurer5M.json'

class zmod:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.lang = config.get('language', 'en')
        self.ff5m = config.getboolean('ff5m', False)
        self.ad5x = config.getboolean('ad5x', False)
        self.c5pro = config.getboolean('c5pro', False)
        self.screen = config.getboolean('screen', True)
        self.md5_messages = {
            key: config.get("md5_" + key, "")
            for key in ("started", "cached", "missing", "verified", "mismatch", "deleted", "failed", "unsupported")
        }

        self.gcode = self.printer.lookup_object('gcode')
        gcode_macro = self.printer.load_object(config, 'gcode_macro')
        self.on_error_gcode = gcode_macro.load_template(
            config, 'on_error_gcode', '')

        self.virtual_sdcard = None
        self.sdcard_dirname = ""
        self._metascan_pending = None
        self._print_pending = None
        self._md5_checked = None

        self.gcode.register_command('_ZMOD_CHECK_PRINT_PREPARED', self.cmd_CHECK_PRINT_PREPARED)
        self.gcode.register_command('_ZMOD_PRINT_PREPARED', self.cmd_PRINT_PREPARED)
        self.gcode.register_command('_ZMOD_CANCEL_PREPARED', self.cmd_CANCEL_PREPARED)
        self.gcode.register_command('SAVE_SHAPER', self.cmd_SAVE_SHAPER)
        self.gcode.register_command('ZEXCLUDE', self.cmd_ZEXCLUDE)
        self.gcode.register_command('LOAD_ZOFFSET_NATIVE', self.cmd_LOAD_ZOFFSET_NATIVE)
        self.gcode.register_command('SDCARD_PRINT_FILE_MF', self.cmd_SDCARD_PRINT_FILE_MF)
        self.gcode.register_command('ZEXCLUDE_MF', self.cmd_ZEXCLUDE_MF)

        if self.ff5m:
            self.gcode.register_command('T0', lambda gcmd: None)

        self.printer.register_event_handler("klippy:ready", self._handle_ready)
        self.printer.register_event_handler("klippy:shutdown", self._cancel_prepared_print)
        self.printer.register_event_handler("klippy:disconnect", self._cancel_prepared_print)

    def _handle_ready(self):
        self.virtual_sdcard = self.printer.lookup_object('virtual_sdcard')
        self.sdcard_dirname = self.virtual_sdcard.sdcard_dirname
        self.reactor = self.printer.get_reactor()
        # При обновлении могут ещё присутствовать старые переведённые конфиги.
        if self.printer.lookup_object('gcode_macro CHECK_MD5', None) is not None:
            self.gcode.register_command('CHECK_MD5', None)
        self.gcode.register_command('CHECK_MD5', self.cmd_CHECK_MD5)

    def _check_print_idle(self):
        if self.printer.get_state_message()[1] != 'ready':
            raise self.gcode.error("Printer is not ready")
        stats = self.printer.lookup_object('print_stats')
        if self.virtual_sdcard.is_active() or stats.state in ('printing', 'paused'):
            raise self.gcode.error("Printer is busy")

    def cmd_CHECK_PRINT_PREPARED(self, gcmd):
        if self._print_pending is not None or self._metascan_pending is not None:
            raise gcmd.error("Print start already pending")
        self._check_print_idle()

    def cmd_PRINT_PREPARED(self, gcmd):
        self.cmd_CHECK_PRINT_PREPARED(gcmd)
        command = gcmd.get('COMMAND').upper()
        parts = gcmd.get_raw_command_parameters().split(None, 1)
        if len(parts) != 2 or parts[0].upper() != 'COMMAND=' + command:
            raise gcmd.error("COMMAND must be the first parameter")
        if command in ('SET_ZCOLOR', 'SDCARD_PRINT_FILE_MF'):
            if not gcmd.get('FILENAME', ''):
                raise gcmd.error("FILENAME is required")
        elif command != 'RUN_SHELL_COMMAND' or gcmd.get('CMD', '') not in ('zprint', 'zsend'):
            raise gcmd.error("Invalid prepared print command")

        # Сохраняем исходные кавычки и параметры, не разбирая их повторно.
        pending = (command + ' ' + parts[1],)
        self._print_pending = pending
        try:
            self.reactor.register_callback(
                lambda eventtime: self._run_prepared_print(eventtime, pending))
        except Exception:
            self._print_pending = None
            self._md5_checked = None
            raise

    def _run_prepared_print(self, eventtime, pending):
        # После ожидания мьютекса проверяем, что запуск не отменён и не заменён.
        with self.gcode.get_mutex():
            if self._print_pending is not pending:
                return
            try:
                self._check_print_idle()
                self.gcode.run_script_from_command(pending[0])
            except self.printer.command_error as exc:
                self._md5_checked = None
                self.gcode.respond_raw(f"!! {exc}")
            finally:
                if self._print_pending is pending:
                    self._print_pending = None

    def _cancel_prepared_print(self):
        self._print_pending = None
        self._metascan_pending = None
        self._md5_checked = None

    def cmd_CANCEL_PREPARED(self, gcmd):
        self._cancel_prepared_print()

    def _throttle_reset(self):
        """Начало долгой операции: отсчёт WORK_SLICE и счётчики начинаются заново."""
        now = self.reactor.monotonic()
        self._throttle_t = now
        self._throttle_start = now
        self._throttle_yields = 0
        self._throttle_spent = 0.0

    def _throttle(self):
        """Вызывать в цикле долгой операции. Если реактор занят дольше WORK_SLICE - отдать управление реактору."""
        now = self.reactor.monotonic()
        if now - self._throttle_t >= WORK_SLICE:
            self.reactor.pause(self.reactor.NOW)
            after = self.reactor.monotonic()
            self._throttle_yields += 1
            self._throttle_spent += after - now
            self._throttle_t = after

    def _throttle_done(self, label):
        """Конец долгой операции: итог в klippy.log (сколько раз отдавали управление и сколько это стоило)."""
        total = self.reactor.monotonic() - self._throttle_start
        logging.info("zmod throttle [%s]: %d yields, %.2f s in yields, %.2f s total",
                     label, self._throttle_yields, self._throttle_spent, total)

    @staticmethod
    def _md5_identity(filename, info):
        return (os.path.realpath(filename), info.st_dev, info.st_ino,
                info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def cmd_CHECK_MD5(self, gcmd):
        filename = gcmd.get('FILENAME', None)
        # Результат предварительной проверки используется один раз, только
        # для того же неизменённого файла, а не по глобальному check_md5.
        prechecked = self._md5_checked if filename is None else None
        self._md5_checked = None
        precheck = filename is not None
        if filename is None:
            filename = self.virtual_sdcard.file_path()
        filename = filename or ''
        if 'unzip/' in filename or '3mf_print/' in filename:
            return
        delete = gcmd.get('DELETE', 'False').lower() == 'true'
        ru = self.lang == 'ru'
        error = None
        digest = hashlib.md5()
        expected = b''
        unsupported = set()
        commands = self.gcode.gcode_handlers
        # В старом AD5M G17/G18/G19 — макросы, лишь сообщающие об ошибке,
        # а не реальные обработчики выбора плоскости.
        if self.printer.lookup_object('gcode_macro _G17', None) is not None:
            commands = commands.keys() - {"G17", "G18", "G19"}
        self._throttle_reset()
        try:
            if not filename:
                raise OSError("Filename not specified")
            filename = self._3mf_path(filename)
            # Не открываем специальные файлы с блокировкой реактора.
            with open(filename, 'rb', opener=lambda path, flags:
                      os.open(path, flags | os.O_NONBLOCK)) as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise OSError("Not a regular file")
                identity = self._md5_identity(filename, info)
                if identity == prechecked:
                    if identity != self._md5_identity(filename, os.stat(filename)):
                        raise OSError("File changed during MD5 check")
                    self.gcode.run_script_from_command("SAVE_VARIABLE VARIABLE=check_md5 VALUE=1")
                    message = self.md5_messages["cached"] or (
                        "Проверка MD5 {filename} уже выполнена. Повторная проверка не требуется." if ru
                        else "MD5 check already completed for {filename}. No repeated check needed.")
                    gcmd.respond_raw("info " + message.replace("{filename}", filename))
                    return
                message = self.md5_messages["started"] or (
                    "Запущена проверка MD5 {filename}" if ru else "Started MD5 check {filename}")
                gcmd.respond_raw("info " + message.replace("{filename}", filename))
                # Обрабатываем обычный G-code блоками, не вызывая Python
                # и реактор для каждой короткой строки.
                missing_commands = {"G2", "G3", "G17", "G18", "G19"}.difference(commands)
                missing_codes = tuple(name.encode('ascii') for name in missing_commands)
                for block in iter(lambda: source.read(UNPACK_CHUNK), b''):
                    # Заканчиваем последнюю строку, сохраняя лимит на её длину.
                    start = block.rfind(b'\n') + 1
                    if start != len(block):
                        block += source.readline(UNPACK_CHUNK - (len(block) - start))
                    start = block.rfind(b'\n') + 1
                    continued = len(block) - start == UNPACK_CHUNK
                    marker = block.find(b'; MD5')
                    hashed = 0
                    while marker != -1:
                        # Хешируем непрерывные участки, исключая только строки
                        # MD5. В обычном блоке это один вызов hashlib.update.
                        first = block.rfind(b'\n', 0, marker) + 1
                        last = block.find(b'\n', marker) + 1 or len(block)
                        if continued and first == start:
                            raise ValueError("Invalid long MD5 line")
                        line = block[first:last]
                        fields = line.split(b':')
                        if len(fields) > 1:
                            expected = (expected + fields[1].replace(b' ', b'').replace(b'\r', b'').rstrip(b'\n'))[:33]
                        if line.startswith(b'; MD5:'):
                            digest.update(block[hashed:first])
                            hashed = last
                        marker = block.find(b'; MD5', last)
                    digest.update(block[hashed:])
                    if missing_codes:
                        commands_block = block.upper()
                        if any(code in commands_block for code in missing_codes):
                            for match in MD5_GCODE_RE.finditer(commands_block):
                                name = match.group(1).decode('ascii')
                                if name not in commands:
                                    unsupported.add(name)
                            missing_codes = tuple(name.encode('ascii') for name in missing_commands - unsupported)
                    self._throttle()
                    # Длинная строка не накапливается и не превращается
                    # в несколько команд. Ищем MD5 также на границе блоков.
                    while continued:
                        tail = block[-4:]
                        block = source.readline(UNPACK_CHUNK)
                        if b'; MD5' in tail + block:
                            raise ValueError("Invalid long MD5 line")
                        digest.update(block)
                        self._throttle()
                        continued = len(block) == UNPACK_CHUNK and not block.endswith(b'\n')
                if (identity != self._md5_identity(filename, os.fstat(source.fileno()))
                        or identity != self._md5_identity(filename, os.stat(filename))):
                    raise OSError("File changed during MD5 check")
            if not expected:
                message = self.md5_messages["missing"] or (
                    "Файл {filename} не содержит MD5. Включите MD5 в Orca." if ru
                    else "File {filename} has no MD5 checksum. Enable it in Orca.")
                gcmd.respond_raw("!! " + message.replace("{filename}", filename))
            elif digest.hexdigest().encode('ascii') != expected:
                message = self.md5_messages["mismatch"] or (
                    "MD5 файла {filename} не совпадает." if ru else "File {filename} MD5 mismatch.")
                error = message.replace("{filename}", filename)
                if delete:
                    os.unlink(filename)
                    translated = self.md5_messages["deleted"]
                    if translated:
                        error = translated.replace("{filename}", filename)
                    else:
                        error += " Файл удалён." if ru else " File deleted."
            else:
                message = self.md5_messages["verified"] or (
                    "MD5 файла {filename} совпадает." if ru
                    else "File {filename} verified successfully. MD5 checksum matches.")
                gcmd.respond_raw("info " + message.replace("{filename}", filename))
            if unsupported:
                names = ', '.join(sorted(unsupported))
                message = self.md5_messages["unsupported"] or (
                    "Неподдерживаемые команды: {commands}. Проверьте настройки дуг и Z-Hop в Orca." if ru
                    else "Unsupported commands: {commands}. Check arc approximation and Z-Hop settings in Orca.")
                gcmd.respond_raw("!! " + message.replace("{commands}", names))
        except (OSError, ValueError) as exc:
            logging.exception("zmod MD5: %s", filename)
            message = self.md5_messages["failed"]
            error = f"{message} {exc}" if message else (
                f"Ошибка проверки MD5: {exc}" if ru else f"MD5 check failed: {exc}")
        finally:
            self._throttle_done("MD5")
        if error:
            gcmd.respond_raw("!! " + error)
            try:
                self.gcode.run_script_from_command("SAVE_VARIABLE VARIABLE=check_md5 VALUE=0")
            finally:
                self.gcode.run_script_from_command("CANCEL_PRINT")
            raise gcmd.error(error)
        self.gcode.run_script_from_command("SAVE_VARIABLE VARIABLE=check_md5 VALUE=1")
        if precheck:
            self._md5_checked = identity

    # PLATE
    def cmd_SDCARD_PRINT_FILE_MF(self, gcmd):
        filename = gcmd.get("FILENAME", None)
        if not filename:
            gcmd.respond_raw("SDCARD_PRINT_FILE_MF: FILENAME is required (no file loaded)")
            return
        fname = self._extract_3mf_gcode(filename, gcmd)
        script = f'SDCARD_PRINT_FILE FILENAME="{fname}"'
        if filename.lower().endswith('.3mf'):
            self.update_metadata_async(fname, script)
        else:
            self.gcode.run_script_from_command(script)

    def update_metadata_async(self, filename, script):
        encoded = quote(filename, safe="")
        url = "http://127.0.0.1:7125/server/files/metascan?force=false&filename=" + encoded

        pending = object()

        def _finish(eventtime, error, offline):
            with self.gcode.get_mutex():
                if self._metascan_pending is not pending:
                    return
                try:
                    if error is not None:
                        self.gcode.respond_raw(f"!! 3MF: Moonraker metascan failed: {error}")
                        return
                    if offline:
                        self.gcode.respond_info("3MF: Moonraker is offline, skipping metascan")
                    else:
                        self.gcode.respond_info(
                            f"3MF: Moonraker просканировал файл: {filename}" if self.lang == 'ru'
                            else f"3MF: Moonraker finished scanning: {filename}")
                    self._check_print_idle()
                    self.gcode.run_script_from_command(script)
                except self.printer.command_error as exc:
                    self.gcode.respond_raw(f"!! 3MF: {exc}")
                finally:
                    if self._metascan_pending is pending:
                        self._metascan_pending = None

        def _worker():
            error = None
            offline = False
            try:
                req = Request(url, method="POST")
                with urlopen(req, timeout=30):
                    pass
            except URLError as exc:
                # Выключенный Moonraker не должен мешать печати распакованного файла.
                if isinstance(exc.reason, ConnectionRefusedError):
                    offline = True
                else:
                    error = exc
            except Exception as exc:
                error = exc
            self.reactor.register_async_callback(
                lambda eventtime: _finish(eventtime, error, offline))

        self._metascan_pending = pending
        try:
            self.gcode.respond_info(
                f"3MF: Отправка данных в Moonraker: {filename}" if self.lang == 'ru'
                else f"3MF: Sending metascan request to Moonraker: {filename}")
            threading.Thread(target=_worker, daemon=True).start()
        except Exception:
            self._metascan_pending = None
            raise

    def _rel_path(self, fname):
        if not fname:
            return fname
        root = self.sdcard_dirname.rstrip('/')
        fname = '/' + fname.lstrip('/')
        if root:
            for prefix in {root, os.path.realpath(root)}:
                if fname == prefix:
                    return ''
                if fname.startswith(prefix + '/'):
                    fname = fname[len(prefix):]
                    break
        return fname.lstrip('/')

    # 3MF
    def _3mf_path(self, fname):
        fname = self._rel_path(fname)
        real_root = os.path.realpath(self.sdcard_dirname)
        path = os.path.join(self.sdcard_dirname, fname)
        if not os.path.realpath(path).startswith(real_root + os.sep):
            raise ValueError("3MF: invalid path")
        return path

    @staticmethod
    def _sliced_plates(names):
        plates = set()
        for name in names:
            m = PLATE_GCODE_RE.fullmatch(name)
            if m:
                plates.add(int(m.group(1)))
        return sorted(plates)

    def get_plates(self, fname):
        if not fname.lower().endswith('.3mf'):
            return []
        try:
            with ZipFile(self._3mf_path(fname), 'r') as zip_ref:
                return self._sliced_plates(zip_ref.namelist())
        except Exception:
            return []

    def get_plate(self, gcmd, fname):
        # Для не-3mf плата не имеет смысла: PLATE игнорируем (даже PLATE=0 или пустой)
        if not fname.lower().endswith('.3mf'):
            return 1
        requested = gcmd.get_int("PLATE", None)
        if requested is not None and requested < 1:
            raise gcmd.error("PLATE must be >= 1")

        plates = self.get_plates(fname)
        if not plates:
            return requested if requested is not None else 1
        if requested is None:
            return plates[0]
        if requested in plates:
            return requested

        chosen = next((p for p in plates if p > requested), plates[0])
        if self.lang == 'ru':
            gcmd.respond_raw(f"// 3MF: плата {requested} не нарезана, используется {chosen}")
        else:
            gcmd.respond_raw(f"// 3MF: plate {requested} is not sliced, using {chosen}")
        return chosen

    @staticmethod
    def _collect_3mf_filaments(elements):
        """<filament id= type= color=> -> [(tool_idx, color, type)], tool_idx 0-based."""
        colors = {}
        for fil in elements:
            fil_id_str = fil.attrib.get("id")
            if not fil_id_str:
                continue
            try:
                tool_idx = int(fil_id_str) - 1
            except ValueError:
                continue
            colors[tool_idx] = (
                tool_idx,
                fil.attrib.get("color", "").strip(),
                fil.attrib.get("type", "").strip()
            )
        return [colors[k] for k in sorted(colors)] or None

    def get_colors(self, fname, plate, gcmd=None):
        """Цвета филаментов платы plate из Metadata/slice_info.config:
        [(tool_idx, color, type)] или None. При неудаче и переданном gcmd выводит причину."""
        debug = ''
        colors = None
        try:
            with ZipFile(self._3mf_path(fname), 'r') as zip_ref:
                if 'Metadata/slice_info.config' not in zip_ref.namelist():
                    debug = "Metadata/slice_info.config not found"
                else:
                    root = ET.fromstring(zip_ref.read('Metadata/slice_info.config'))
                    indexes = []
                    for node in root.iter('plate'):
                        idx = None
                        for md in node.findall('metadata'):
                            if md.attrib.get('key') == 'index':
                                try:
                                    idx = int(md.attrib.get('value'))
                                except (TypeError, ValueError):
                                    pass
                                break
                        if idx is None:
                            continue
                        indexes.append(idx)
                        if idx == plate:
                            colors = self._collect_3mf_filaments(node.iter('filament'))
                            break
                    if not colors:
                        debug = f"no filaments for plate {plate} in slice_info.config (plates: {indexes})"
        except Exception as e:
            debug = f"{type(e).__name__}: {e}"

        if not colors and gcmd is not None:
            gcmd.respond_raw(f"// 3MF: {debug}")
        return colors

    # PLATE
    def _extract_3mf_gcode(self, fname, gcmd):
        if self._metascan_pending:
            raise gcmd.error("3MF: Moonraker metadata scan is already pending")
        if not fname.lower().endswith('.3mf'):
            return fname

        fname = self._rel_path(fname)
        src_3mf_path = os.path.join(self.sdcard_dirname, fname)
        p = Path(fname)

        plate_num = self.get_plate(gcmd, fname)
        stem = p.stem[:-len('.gcode')] if p.stem.lower().endswith('.gcode') else p.stem
        clean_name = f"{stem}.gcode" if plate_num == 1 else f"{stem}_{plate_num}.gcode"

        # Сохраняем подпапки исходного пути внутри 3mf_print
        rel_dir = p.parent.as_posix()
        if rel_dir in ('', '.'):
            rel_gcode = f"3mf_print/{clean_name}"
        else:
            rel_gcode = f"3mf_print/{rel_dir}/{clean_name}"

        target_gcode_path = os.path.join(self.sdcard_dirname, rel_gcode)

        real_root = os.path.realpath(self.sdcard_dirname)
        if not os.path.realpath(target_gcode_path).startswith(real_root + os.sep):
            raise gcmd.error("3MF: invalid path")

        os.makedirs(os.path.dirname(target_gcode_path), exist_ok=True)

        try:
            with ZipFile(src_3mf_path, 'r') as zip_ref:
                file_list = zip_ref.namelist()

                gcode_in_zip = f"Metadata/plate_{plate_num}.gcode"
                if gcode_in_zip not in file_list:
                    raise ValueError(f"INVALID_PLATE_NUM:{plate_num}")

                expected_md5 = None
                md5_file_path = gcode_in_zip + ".md5"
                if md5_file_path in file_list:
                    raw_md5_content = zip_ref.read(md5_file_path).decode('utf-8-sig', errors='ignore').strip()
                    if raw_md5_content:
                        expected_md5 = raw_md5_content.split()[0].lower()

                gcmd.respond_raw(f"// 3MF: Unzip {fname}[{plate_num}]...")
                with zip_ref.open(gcode_in_zip) as source, open(target_gcode_path, 'wb') as target:
                    self._throttle_reset()
                    while True:
                        chunk = source.read(UNPACK_CHUNK)
                        if not chunk:
                            break
                        target.write(chunk)
                        self._throttle()
                    self._throttle_done("3mf unzip")

                gcmd.respond_raw(f"// 3MF: Check MD5 {fname}[{plate_num}]...")
                md5_hash = hashlib.md5()
                with open(target_gcode_path, 'rb') as f_check:
                    self._throttle_reset()
                    while True:
                        chunk = f_check.read(UNPACK_CHUNK)
                        if not chunk:
                            break
                        md5_hash.update(chunk)
                        self._throttle()
                    self._throttle_done("3mf md5")

                current_md5 = md5_hash.hexdigest().lower()

                # Если хеш не совпал с тем, что в архиве — удаляем битый файл с диска
                if expected_md5 and current_md5 != expected_md5:
                    if os.path.exists(target_gcode_path):
                        os.remove(target_gcode_path)
                    raise ValueError("MD5_MISMATCH")
                gcmd.respond_raw("// 3MF: Ok")

                # Загружаем быстрые исключения
                self.cmd_ZEXCLUDE_MF(gcmd)
            return rel_gcode
        except Exception as e:
            if str(e).startswith("INVALID_PLATE_NUM"):
                p_num = str(e).split(":")[-1]
                err = f"!! Ошибка 3MF: Плата N{p_num} не найдена в файле" if self.lang == 'ru' else f"!! 3MF Error: Plate N{p_num} not found in file"
            elif str(e) == "MD5_MISMATCH":
                err = "!! Ошибка MD5: Контрольная сумма gcode не совпадает с файлом .md5 в 3MF" if self.lang == 'ru' else "!! MD5 Error: Extracted G-code hash does not match the internal .md5 file"
            else:
                err = f"!! Ошибка распаковки архива 3MF: {str(e)}" if self.lang == 'ru' else f"!! 3MF unpack error: {str(e)}"
            raise gcmd.error(err)

    def _set_kamp_bounds(self, coords, source):
        if not isinstance(coords, (list, tuple)) or len(coords) != 4 or any(isinstance(v, bool) for v in coords):
            return False
        try:
            x0, y0, x1, y1 = map(float, coords)
        except (ValueError, TypeError, OverflowError):
            return False
        lo, hi = (0, 256) if self.c5pro else (0, 220) if self.ad5x else (-110, 110)
        if not (lo <= x0 < x1 <= hi and lo <= y0 < y1 <= hi):
            return False
        self.gcode.run_script_from_command(
            f"_SET_FAST_KAMP X_START={x0:.4f} Y_START={y0:.4f} "
            f"X_END={x1:.4f} Y_END={y1:.4f} FROM={source}")
        return True

    def _set_kamp_from_header(self, stream):
        # Заголовок OrcaSlicer расположен перед миниатюрами и списком объектов.
        for line in stream.read(1024).split(b'\n')[:-1]:
            if line.startswith(b'; ZMOD_BOUNDS ') and self._set_kamp_bounds(line.split()[2:], "ZMOD_BOUNDS"):
                return True
        return False

    # PLATE
    def cmd_ZEXCLUDE_MF(self, gcmd):
        filename = gcmd.get("FILENAME", None)
        if not filename:
            gcmd.respond_raw("ZEXCLUDE_MF: FILENAME is required")
            return

        filename = self._rel_path(filename)
        full_path = os.path.join(self.sdcard_dirname, filename)

        if not full_path.lower().endswith('.3mf'):
            gcmd.respond_raw("ZEXCLUDE_MF: File must be a .3mf archive")
            return

        plate_num = self.get_plate(gcmd, filename)

        try:
            with ZipFile(full_path, 'r') as zip_ref:
                file_list = zip_ref.namelist()

                config_file = f'Metadata/plate_{plate_num}.json'
                if config_file in file_list:
                    try:
                        data = json.loads(zip_ref.read(config_file))
                    except ValueError:
                        data = None
                    if isinstance(data, dict):
                        first_min = data.get("first_layer_print_min")
                        first_max = data.get("first_layer_print_max")
                        if (isinstance(first_min, list) and len(first_min) == 2
                                and isinstance(first_max, list) and len(first_max) == 2
                                and all(type(v) in (int, float) for v in first_min + first_max)
                                and self._set_kamp_bounds(first_min + first_max, "ZEXCLUDE_MF")):
                            return
                        if self._set_kamp_bounds(data.get("bbox_all"), "ZEXCLUDE_MF"):
                            return

                plate_gcode = f'Metadata/plate_{plate_num}.gcode'
                if plate_gcode in file_list:
                    with zip_ref.open(plate_gcode) as stream:
                        if self._set_kamp_from_header(stream):
                            return
                gcmd.respond_raw(f"ZEXCLUDE_MF: No valid bounds for plate {plate_num}")

        except FileNotFoundError:
            gcmd.respond_raw(f"ZEXCLUDE_MF: File not found: {full_path}")
            logging.error(f"ZEXCLUDE_MF: File not found: {full_path}")
        except Exception as e:
            logging.exception("zexclude_mf_error")
            gcmd.respond_raw(f"ZEXCLUDE_MF: Unexpected error: {str(e)}")

    def get_lang(self):
        return self.lang

    def cmd_LOAD_ZOFFSET_NATIVE(self, gcmd):
        start = gcmd.get_int("START", 0)
        if self.c5pro:
            return

        config_path = FFCONFIG1 if os.path.isfile(FFCONFIG1) else FFCONFIG2 if os.path.isfile(FFCONFIG2) else None
        if not config_path:
            raise gcmd.error(f"LOAD_ZOFFSET_NATIVE: File not found {FFCONFIG1}, {FFCONFIG2}")

        with open(config_path, 'r', encoding='utf-8', errors='ignore') as f:
            data = json.load(f)

        try:
            z_probe_offset = data['leftExtruderOffset']['zProbeOffset']
        except KeyError:
            z_probe_offset = 0.0

        zoffset = round(float(z_probe_offset), 4)
        if not self.ad5x and not self.c5pro:
            zoffset += 0.025
            if self.screen or start == 0:
                if self.lang != 'ru':
                    gcmd.respond_raw("Actual Z-Offset for AD5M/AD5MPro is 0.025mm greater than value displayed on native screen")
                    gcmd.respond_raw(f"On native screen: {zoffset-0.025}")
                    gcmd.respond_raw(f"Actual: {zoffset}")
                else:
                    gcmd.respond_raw("Фактический Z-Offset принтера AD5M/AD5MPro на 0.025 мм больше значения, отображаемого на родном экране")
                    gcmd.respond_raw(f"На родном экране: {zoffset-0.025}")
                    gcmd.respond_raw(f"Фактический: {zoffset}")

        self.gcode.run_script_from_command(f"SET_GCODE_OFFSET Z={zoffset:.4f} START={start} FROM=LOAD_ZOFFSET_NATIVE")

    def _handle_zexclude_command_error(self, gcmd, e):
        error_message = str(e)
        gcmd.respond_raw(f"ZEXCLUDE: Error: {error_message}")
        logging.error(f"ZEXCLUDE: Error: {error_message}")
        try:
            self.gcode.run_script_from_command(self.on_error_gcode.render())
            gcmd.respond_raw("ZEXCLUDE: Error handler executed")
        except Exception:
            logging.exception("zexclude_error")
            gcmd.respond_raw("ZEXCLUDE: Error handler failed")

    def cmd_ZEXCLUDE(self, gcmd):
        filename = gcmd.get("FILENAME", None)
        if not filename:
            file_path = self.virtual_sdcard.file_path()
            if not file_path:
                gcmd.respond_raw("ZEXCLUDE: FILENAME is required (no file loaded)")
                return
            full_path = file_path
        else:
            filename = self._rel_path(filename)
            full_path = os.path.join(self.sdcard_dirname, filename)

        fast = gcmd.get_int("FAST", 0)
        scan_first = gcmd.get_int("SCAN_FIRST", 0)

        load = (fast == 0)
        if load:
            self.gcode.run_script_from_command("EXCLUDE_OBJECT_DEFINE RESET=1")

        # Прямоугольник по ранее отсканированным исключениям (EXCLUDE_OBJECT_DEFINE)
        x_min = y_min = float('inf')
        x_max = y_max = float('-inf')
        found = False

        # Прямоугольник по первому слою
        f_x_min = f_y_min = float('inf')
        f_x_max = f_y_max = float('-inf')
        f_x_seen = f_y_seen = False

        # 0 - до первого ;LAYER_CHANGE, 1 - внутри первого слоя, 2 - готово или не нужно
        layer_state = 0 if scan_first else 2

        try:
            with open(full_path, 'r', encoding='utf-8', errors='ignore') as f:
                gcmd.respond_raw(f"ZEXCLUDE: {full_path}")

                if fast:
                    if self._set_kamp_from_header(f.buffer):
                        return
                    f.seek(0)

                max_lines = 3000
                line_num = 0
                self._throttle_reset()
                for line in f:
                    line_num += 1

                    if line_num % LINE_CHECK_EVERY == 0:
                        self._throttle()

                    # После лимита читаем дальше только пока не закончился первый слой
                    if line_num > max_lines and layer_state >= 2:
                        break

                    # --- Сканирование первого слоя ---
                    if layer_state < 2:
                        if line.startswith(';LAYER_CHANGE'):
                            layer_state += 1
                        elif layer_state == 1 and line.startswith('G'):
                            parts = line.split()
                            if parts[0] in ('G1', 'G2', 'G3'):
                                for t in parts[1:]:
                                    c = t[0]
                                    if c == ';':
                                        break
                                    if c != 'X' and c != 'Y':
                                        continue
                                    try:
                                        v = float(t[1:])
                                    except ValueError:
                                        continue
                                    if c == 'X':
                                        f_x_min = min(f_x_min, v)
                                        f_x_max = max(f_x_max, v)
                                        f_x_seen = True
                                    else:
                                        f_y_min = min(f_y_min, v)
                                        f_y_max = max(f_y_max, v)
                                        f_y_seen = True

                    # --- Исключения из заголовка (только первые max_lines строк) ---
                    if line_num > max_lines or not line.startswith('EXCLUDE_OBJECT_DEFINE'):
                        continue

                    if load:
                        try:
                            self.gcode.run_script_from_command(line)
                        except self.gcode.error as e:
                            error_message = str(e)
                            gcmd.respond_raw(f"ZEXCLUDE: Error on line {line_num}: {error_message}")
                            logging.error(f"ZEXCLUDE: Error on line {line_num}: {error_message}")

                            try:
                                self.gcode.run_script_from_command(self.on_error_gcode.render())
                                gcmd.respond_raw("ZEXCLUDE: Error handler executed")
                            except Exception:
                                logging.exception("zexclude_error")
                                gcmd.respond_raw("ZEXCLUDE: Error handler failed")
                            load = False  # дальше не загружаем, но границы считаем
                        except Exception:
                            logging.exception("zexclude_error")
                            gcmd.respond_raw("ZEXCLUDE: Unexpected error during script execution")
                            load = False

                    m = POLY_RE.search(line)
                    if not m:
                        continue

                    nums = [float(n) for n in NUM_RE.findall(m.group(1))]
                    xs = nums[0::2]
                    ys = nums[1::2]
                    if xs and ys:
                        x_min = min(x_min, min(xs))
                        x_max = max(x_max, max(xs))
                        y_min = min(y_min, min(ys))
                        y_max = max(y_max, max(ys))
                        found = True
                self._throttle_done("ZEXCLUDE scan")

        except self.gcode.error as e:
            self._handle_zexclude_command_error(gcmd, e)
            gcmd.respond_raw("ZEXCLUDE: End")
            return
        except FileNotFoundError:
            gcmd.respond_raw(f"ZEXCLUDE: File not found: {full_path}")
            logging.error(f"ZEXCLUDE: File not found: {full_path}")
            return
        except Exception:
            logging.exception("zexclude_file_error")
            gcmd.respond_raw("ZEXCLUDE: Unexpected error during file processing")
            return

        # --- Объединяем два прямоугольника ---
        if scan_first:
            if f_x_seen and f_y_seen and f_x_max > f_x_min and f_y_max > f_y_min:
                gcmd.respond_raw(
                    f"ZEXCLUDE: First layer {f_x_min:.1f},{f_y_min:.1f} - {f_x_max:.1f},{f_y_max:.1f}")
                x_min = min(x_min, f_x_min)
                y_min = min(y_min, f_y_min)
                x_max = max(x_max, f_x_max)
                y_max = max(y_max, f_y_max)
                found = True
            else:
                gcmd.respond_raw("ZEXCLUDE: First layer area not found")

        try:
            if found and x_max > x_min and y_max > y_min:
                self.gcode.run_script_from_command(
                    f"_SET_FAST_KAMP X_START={x_min:.4f} Y_START={y_min:.4f} "
                    f"X_END={x_max:.4f} Y_END={y_max:.4f} FROM=ZEXCLUDE")
                gcmd.respond_raw(
                    f"ZEXCLUDE: Fast KAMP area {x_min:.1f},{y_min:.1f} - {x_max:.1f},{y_max:.1f}")
            else:
                self.gcode.run_script_from_command("_RESET_FAST_KAMP FROM=ZEXCLUDE")
                gcmd.respond_raw("ZEXCLUDE: No objects found, fast KAMP reset")
        except self.gcode.error as e:
            self._handle_zexclude_command_error(gcmd, e)
        except Exception:
            logging.exception("zexclude_error")
            gcmd.respond_raw("ZEXCLUDE: Unexpected error during script execution")

        gcmd.respond_raw("ZEXCLUDE: End")

    def cmd_SAVE_SHAPER(self, gcmd):
        shaper_name = gcmd.get('NAME', '').lower()
        frequency = gcmd.get_float('FREQUENCY', 0.0)
        shaper_axis = gcmd.get('AXIS', '').lower()

        # Валидация параметров
        valid_shapers = ['mzv', 'zv', 'zvd', 'ei', '2hump_ei', '3hump_ei']
        if shaper_name not in valid_shapers:
            if self.lang != 'ru':
                raise gcmd.error("Invalid shaper. Allowed: %s" % ', '.join(valid_shapers))
            else:
                raise gcmd.error("Неверный шейпер. Допустимые: %s" % ', '.join(valid_shapers))
        if frequency <= 0:
            if self.lang != 'ru':
                raise gcmd.error("Frequency must be > 0")
            else:
                raise gcmd.error("Частота должна быть > 0")
        if shaper_axis not in ['x', 'y']:
            if self.lang != 'ru':
                raise gcmd.error("Axis must be X or Y")
            else:
                raise gcmd.error("Ось должна быть X или Y")

        # Сохранение параметров через Klipper API
        configfile = self.printer.lookup_object('configfile')
        configfile.set('input_shaper', 'shaper_type_%s' % shaper_axis, shaper_name)
        configfile.set('input_shaper', 'shaper_freq_%s' % shaper_axis, "%.1f" % frequency)

        # Информационное сообщение
        if self.lang != 'ru':
            gcmd.respond_info(
                "Parameters for axis %s have been saved. Run SAVE_CONFIG to apply changes." %
                shaper_axis.upper()
            )
        else:
            gcmd.respond_info(
                "Параметры для оси %s сохранены. Для применения выполните SAVE_CONFIG" %
                shaper_axis.upper()
            )

def load_config(config):
    return zmod(config)
