"""Build the VH1-43P7-B profile from XINJE INV C 11 20230629 1.0.

Usage: python tools/extract_vh1_parameters.py english.pdf russian.pdf profiles/xinje_vh1
English tables (PDF 40–72) and appendix (169–171) are authoritative for
addresses and units. The Russian edition supplies localized names only.
"""
from __future__ import annotations

import argparse
from collections import Counter
from decimal import Decimal
import json
from pathlib import Path
import re

try:
    from .extract_vh5_parameters import CODE, GROUPS, NUMBER, UNIT, clean, unit_name
except ImportError:  # script entry point
    from extract_vh5_parameters import CODE, GROUPS, NUMBER, UNIT, clean, unit_name


MANUAL_URL = "https://cdn-en.xinje.com/VH1%20frequency%20inverter%20user%20manual.pdf"
ADDRESS = re.compile(r"[0-9A-F]{4}H")
RANGE = re.compile(rf"({NUMBER})\s*({UNIT})\s*[~～]\s*({NUMBER})\s*({UNIT})")
DEFAULT = re.compile(rf"({NUMBER})\s*({UNIT})")
OPTION = re.compile(r"(?:^|\n)\s*(\d+)\s*:[ \t]*([^\n]+)")
RANGED_OPTION = re.compile(r"(?:^|\n)\s*\d+\s*[~～-]\s*\d+\s*:|:\s*[-+]?\d+(?:\.\d+)?\s*%?\s*[~～]")
CONTEXT = re.compile(r"\b(version|depend|bits?|PC-09)\b|s\(h\)", re.I)
FIRMWARE_REQUIREMENT = re.compile(r"\(\d+ and above versions? support\)", re.I)
FAULT_RX = re.compile(r"^([\dA-F]{4})H:\s*(\S.*)$", re.M)
LABELS = {**GROUPS, "PF": ("Torque control", "Управление моментом")}

# Withhold writes to service actions, communication modes and fields whose
# precision/semantics need a second source or a hardware readback. This list
# also overrides simple-looking ranges on known troublesome fields.
BLOCKED = {"P1-35", "A2-35", "P5-05", "P8-02", "P8-20", "PC-44", "PC-45"}
BLOCKED_GROUPS = {"P9", "PE", "PF", "A4", "A9", "AD"}
RU_OVERRIDES = {
    # The localized table differs; the original addresses match the appendix.
    'P3-15': 'Коэффициент смещения нуля AO1',
    'P3-16': 'Коэффициент усиления AO1',
}


def flat(text):
    return " ".join(clean(text).split())


def pages(pdf, first, last):
    for index in range(first - 1, last):
        page = pdf.pages[index]
        yield page
        page.close()


def english_rows(pdf):
    """Read the setting tables, including the merged cells at page breaks."""
    records = []
    previous = None
    for page in pages(pdf, 40, 72):
        for table in page.find_tables():
            for source in table.extract(x_tolerance=1):
                row = [clean(value) for value in source]
                code = row[0]
                if not CODE.fullmatch(code):
                    if (previous and previous['group'] != 'U0' and len(row) == 6
                            and not code and not any(row[3:]) and (row[1] or row[2])):
                        if row[1]:
                            previous['description'] += ' ' + flat(row[1])
                        if row[2]:
                            previous['range_parts'].append(row[2])
                    continue
                group = code[:2]
                found = [i for i, cell in enumerate(row) if ADDRESS.fullmatch(cell)]
                if not found and row[-1] in ('', '-', '—', '/'):
                    previous = None  # The manual did not publish a bus address.
                    continue
                if len(found) != 1:
                    raise ValueError((page.page_number, source))
                index = found[0]
                if group != 'U0' and (len(row) != 6 or index != 5):
                    raise ValueError((page.page_number, source))
                if group == 'U0':
                    text, unit, factory, modify = row[-1], row[2], '', '-'
                else:
                    text, unit, factory, modify = row[2], '', flat(row[3]), row[4]
                # None (not an empty string) in the setting range column
                # means a shared vertical cell with the previous parameter.
                shared = (group != 'U0' and source[2] is None and previous
                          and previous['group'] == group)
                previous = dict(code=code, group=group, description=flat(row[1]),
                                range_parts=previous['range_parts'] if shared else [text],
                                unit=unit, factory=factory, modify=modify,
                                address=int(row[index][:-1], 16), manual_pdf_page=page.page_number)
                records.append(previous)
    return records


def russian_names(pdf):
    names = {}
    previous = None
    for page in pages(pdf, 43, 89):
        for table in page.find_tables():
            monitor = any('мониторинга' in flat(cell).lower() for cell in table.extract()[0])
            for source in table.extract(x_tolerance=1):
                cells = [flat(value) for value in source]
                if not CODE.fullmatch(cells[0]):
                    # A wrapped label on the first continuation row.
                    if previous and not cells[0] and cells[2:3] and cells[2] and not cells[2].isdigit():
                        if len(cells) > 6 and not any(cells[1:2]) and not any(ADDRESS.fullmatch(c) for c in cells):
                            if not any(cells[3:]) or (monitor and not any(cells[3:-1])):
                                if len(cells[2]) < 50 and not any(cells[2].startswith(x) for x in ('Диапазон', 'Название', 'Мин.', 'Бит', 'Адрес')):
                                    names[previous] += ' ' + cells[2]
                    continue
                name = next((cell for cell in cells[1:] if cell), '')
                addresses = [int(cell[:-1], 16) for cell in cells if ADDRESS.fullmatch(cell)]
                previous = (cells[0], addresses[0]) if len(addresses) == 1 and name else None
                if previous:
                    names.setdefault(previous, name)
    return names


def expected_address(code):
    family, group = code[:2]
    return (({'P': 0, 'A': 0xA0, 'U': 0x70}[family] + int(group, 16)) << 8) | int(code[-2:])


def numeric(minimum, maximum, scale=1, unit='', **extra):
    return dict(minimum=minimum, maximum=maximum, scale=scale, unit=unit, **extra)


def number_range(text):
    match = RANGE.fullmatch(text.strip())
    if not match:
        return None
    lo, u1, hi, u2 = match.groups()
    if u1 and u2 and u1 != u2:
        return None
    digits = max(len(x.partition('.')[2]) for x in (lo, hi))
    return numeric(float(lo), float(hi), 10 ** digits, unit_name(u2 or u1))


def review_definition(row, text):
    """Only return resolved definitions that can be represented in one word."""
    code = row['code']
    group = row['group']
    match code:
        case 'P0-03' | 'P0-04':
            # Export the common choices; later-version-specific choices stay locked.
            return numeric(0, 9, allowed_values=[0, 1, 2, 3, 4, 6, 7, 8, 9],
                           note='Choices 10 and 11 require firmware verification and cannot be written.')
        case 'P0-15':
            return numeric(0, 600, 100, 'Hz', minimum_from='P0-17', maximum_from='P0-13')
        case 'P0-18' | 'P0-19' | 'PC-03' | 'PC-04' | 'PC-05' | 'PC-06' | 'PC-07' | 'PC-08':
            # PDF pp. 76 and 121: all four groups use PC-09; the PC summary
            # shows only the middle (tenths) resolution for groups 2–4.
            minimum = 0 if group == 'P0' else 1
            return numeric(minimum, 65000, unit='s', scale_from='PC-09', scale_values={'0': 1, '1': 10, '2': 100},
                           minimum_raw=minimum, maximum_raw=65000,
                           note='Time resolution follows PC-09. Read the selector before editing.')
        case 'P1-10' | 'A2-10':
            return numeric(0.01, 655.35, 100, 'A', maximum_from=group + '-03')
        case 'P9-00':
            return numeric(0, 2, allowed_values=[0, 2])
        case 'P9-01':
            return numeric(1, 247)
        case 'P9-02':
            return numeric(0, 65535, display_width=2,
                           note='Factory setting 06: 19200 baud in Modbus RTU. The digit field is not writable.')
        case 'P9-04':
            return numeric(0, 60, 10, 's')
        case 'P9-03':
            return numeric(0, 4, allowed_values=[0, 1, 2, 3, 4])
        case 'P9-05':
            return numeric(0, 20, 1, 'ms')
        case 'PC-40':
            return numeric(0, 300, 10, '%')
        case 'PC-56':
            return numeric(0, 10)

    if group == 'U0':
        step = DEFAULT.fullmatch(row['unit'].replace('°', ''))
        if not step or Decimal(step[1]) not in (1, Decimal('.1'), Decimal('.01'), Decimal('.001'), Decimal('.0001')):
            return None
        scale = int(1 / Decimal(step[1]))
        signed = text.startswith('-') and not text.startswith(('-\n', '–')) and bool(re.match(r'-\d', text))
        return numeric(-32768 / scale if signed else 0, (32767 if signed else 65535) / scale,
                       scale, '°' if '°' in row['unit'] else unit_name(step[2]))

    description = FIRMWARE_REQUIREMENT.sub('', row['description'])
    if code in BLOCKED or group in ('PE', 'A4', 'A9', 'PF') or CONTEXT.search(text + ' ' + description):
        return None
    if 'VFD power ≤55kW' in text and group in ('P1', 'A2'):
        # The 3.7-kW model uses the first of the two documented resolutions.
        text = text.split(' (VFD power ≤55kW)', 1)[0]
    flattened = flat(text)
    if definition := number_range(flattened):
        return definition
    if bound := re.fullmatch(rf'({NUMBER})\s*Hz\s*~\s*(max output frequency|upper limit frequency)(?:\s*\(?P0-(?:13|15)\)?)?', flattened, re.I):
        return numeric(float(bound[1]), 600, 10 ** len(bound[1].partition('.')[2]), 'Hz',
                       maximum_from='P0-13' if bound[2].lower().startswith('max') else 'P0-15')
    options = [int(x) for x, label in OPTION.findall(text) if not re.match(r'(reserved|reserve|unused)\b', label, re.I)]
    if options and len(set(options)) == len(options) and re.match(r'^\d+\s*:', text) and not RANGED_OPTION.search(text):
        return numeric(min(options), max(options), allowed_values=sorted(options))
    return None


def parameter(row):
    code, group = row['code'], row['group']
    text = '\n'.join(part for part in row['range_parts'] if part)
    configurable = row['modify'] in ('○', '×')
    definition = review_definition(row, text)
    writable = bool(configurable and definition and group not in BLOCKED_GROUPS
                    and not FIRMWARE_REQUIREMENT.search(row['description']))
    if definition:
        signed = definition['minimum'] < 0
        if (definition['minimum'] * definition['scale'] < (-32768 if signed else 0)
                or definition['maximum'] * definition['scale'] > (32767 if signed else 65535)):
            definition = None
            writable = False
    p = dict(code=code, group=group, description=row['description'], range=text, address=row['address'],
             manual_pdf_page=row['manual_pdf_page'], default='', encoding='numeric', data_bits=16,
             read_only=not writable)
    p.update(definition or numeric(0, 65535))
    if p['minimum'] < 0:
        p['signed'] = True
    if definition is None:
        p['note'] = 'Raw register: the scale, layout or safe write semantics have not been verified.'
    if p.get('scale_from') == 'PC-09':
        # The fixed range printed for PC-03…08 applies only to PC-09=1.
        lo = p['minimum_raw']
        p['range'] = '\n'.join(f'{lo / scale:.{digits}f} ~ {65000 / scale:.{digits}f} s (PC-09={digits})'
                               for digits, scale in enumerate((1, 10, 100)))
    if configurable:
        p['change_while_running'] = row['modify'] == '○'
        if not writable:
            p['support_blocked'] = True
        else:
            # A backup from another physical unit is not proof of compatibility.
            p['write_only_if_edited'] = True
    factory = DEFAULT.fullmatch(row['factory'])
    if factory and definition:
        p['default'] = factory[1]
    elif row['factory'] not in ('', '-'):
        p['default_note'] = row['factory']
    return p


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def mb_parameter(code, name, address, text):
    return dict(code=code, group='MB', description=name, range=text, address=address, manual_pdf_page=170,
                default='', encoding='numeric', read_only=True, **numeric(0, 65535))


def extract(english, russian):
    import pdfplumber
    import pypdfium2

    with pdfplumber.open(english) as pdf:
        rows = english_rows(pdf)
    with pdfplumber.open(russian) as pdf:
        names = russian_names(pdf)
    codes = Counter(r['code'] for r in rows)
    addresses = Counter(r['address'] for r in rows)
    omitted = [r['code'] for r in rows if codes[r['code']] != 1 or addresses[r['address']] != 1
               or r['address'] != expected_address(r['code'])]
    parameters = [parameter(row) for row in rows if row['code'] not in omitted]
    parameters += [mb_parameter('MB.00', 'Operating state', 0x1200, '1: Forward; 2: Reverse; 3: Stopped'),
                   mb_parameter('MB.16', 'Active fault code', 0x1210, '0: No fault; see decoded status')]

    # EN codes come from the VH1 appendix, not the VH5 parameter map. For
    # matching code meanings the two appendices use the same RU terminology.
    with pypdfium2.PdfDocument(english) as pdf:
        fault_text = '\n'.join(pdf[n - 1].get_textpage().get_text_range() for n in (170, 171))
    vh5_ru = json.loads((Path(__file__).resolve().parents[1] / 'profiles/xinje_vh5/diagnostics.json').read_text(encoding='utf-8'))
    fault_ru = vh5_ru['tables']['faults']
    faults = {}
    for code, label in FAULT_RX.findall(fault_text):
        key = str(int(code, 16))
        faults[key] = {'en': flat(label)}
        if key in fault_ru:
            faults[key]['ru'] = fault_ru[key]['ru']
    faults['0']['ru'] = 'Нет аварии'
    if len(faults) != 36 or '44' not in faults:
        raise ValueError(f'Unexpected fault appendix: {faults.keys()}')
    diagnostic = {'tables': {'faults': faults, 'states': {
        '1': {'en': 'Forward operation', 'ru': 'Вращение вперёд'},
        '2': {'en': 'Reverse operation', 'ru': 'Вращение назад'},
        '3': {'en': 'Stopped', 'ru': 'Остановлен'}}},
        'fields': {'MB.00': {'kind': 'code', 'table': 'states'},
                   'MB.16': {'kind': 'code', 'table': 'faults', 'zero_key': 'diag.no_fault'}}}
    ru = {p['code']: {'description': names[(p['code'], p['address'])]} for p in parameters
          if (p['code'], p['address']) in names}
    ru.update({code: {'description': name} for code, name in RU_OVERRIDES.items()})
    ru.update({'MB.00': {'description': 'Состояние привода', 'range': '1: Вперёд; 2: Назад; 3: Остановлен'},
               'MB.16': {'description': 'Код текущей аварии', 'range': '0: Нет аварии; см. расшифровку'}})
    for p in parameters:
        if p.get('support_blocked'):
            ru.setdefault(p['code'], {})['note'] = 'Запись через редактор пока заблокирована: формат, условия записи или совместимость не подтверждены.'
        if p.get('scale_from'):
            ru.setdefault(p['code'], {})['note'] = 'Шаг времени зависит от PC-09: 1 / 0,1 / 0,01 с.'
    for code in ('P0-03', 'P0-04'):
        ru[code]['note'] = 'Варианты 10 и 11 не записываются, пока их доступность для прошивки не подтверждена.'
    return parameters, ru, diagnostic, omitted


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('english', type=Path)
    parser.add_argument('russian', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    parameters, ru, diagnostic, omitted = extract(args.english, args.russian)
    groups = {p['group']: p['address'] >> 8 for p in parameters}
    preset = dict(baudrate=19200, parity='E', stopbits=1)
    model = 'VH1-43P7-B — 3.7 kW / 380 V'
    manifest = dict(key='xinje_vh1', manufacturer='XINJE', model=model, series='VH1',
                    type_code='VH1-43P7-B', order=71,
                    label={'en': model, 'ru': 'VH1-43P7-B — 3,7 кВт / 380 В', 'sr': model},
                    addressing='explicit',
                    link=dict(protocol='modbus_rtu', **preset, bytesize=8, timeout=1.0, device_id=1,
                              device_id_limit=247, max_read_registers=12),
                    protocols={'modbus_rtu': dict(**preset, baudrates=[300, 600, 1200, 2400, 4800, 9600, 19200, 57600, 115200])},
                    groups=groups, group_labels={lang: {g: LABELS[g][i] for g in groups}
                                                for i, lang in enumerate(('en', 'ru'))},
                    parameters='parameters.json', translations={'ru': 'translations/ru.json'},
                    diagnostics='diagnostics.json', manual_url=MANUAL_URL,
                    source='XINJE INV C 11 20230629 1.0: PDF pp. 40–72, 169–171. '
                           'Address and 19200 8E1 settings are based on the P9 table. '
                           'Only explicitly edited, reviewed settings may be written. '
                           'Unverified encodings and process commands are not writable.')
    write_json(args.output / 'profile.json', manifest)
    write_json(args.output / 'parameters.json', parameters)
    write_json(args.output / 'diagnostics.json', diagnostic)
    write_json(args.output / 'translations/ru.json', {'parameters': ru})
    print(len(parameters), 'parameters;', sum(not p['read_only'] for p in parameters), 'writable;',
          sum(bool(ru.get(p['code'], {}).get('description')) for p in parameters), 'Russian names')
    print('Omitted conflicted addresses:', omitted)


if __name__ == '__main__':
    main()
