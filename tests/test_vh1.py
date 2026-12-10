"""Profile/transport checks for VH1; all serial operations are mocked."""
import unittest
from unittest.mock import Mock

from enc_editor import diagnostics
from enc_editor.catalog import load_catalog
from enc_editor.codecs import format_value
from enc_editor.i18n import Translator
from enc_editor.session import Session, parse_settings_file
from enc_editor.transport import create_link


CATALOG = load_catalog()
PROFILE = CATALOG['xinje_vh1']
P = PROFILE.by_code()


def reply(raw):
    response = Mock(registers=[raw])
    response.isError.return_value = False
    return response


class VH1Tests(unittest.TestCase):
    def test_model_preset_and_vh1_specific_addresses(self):
        self.assertEqual(PROFILE.manufacturer, 'XINJE')
        self.assertIn('VH1-43P7-B', PROFILE.model)
        self.assertEqual(PROFILE.supported_protocols, ('modbus_rtu',))
        self.assertEqual(PROFILE.link.frame, '19200 8E1')
        self.assertEqual(PROFILE.link.device_id, 1)
        self.assertEqual(PROFILE.link.max_read_registers, 12)
        for code, address in {'P3-01': 0x0301, 'P3-15': 0x030F, 'P3-16': 0x0310,
                              'PC-42': 0x0C2A, 'AD-15': 0xAD0F, 'U0-00': 0x7000,
                              'U0-76': 0x704C, 'MB.00': 0x1200, 'MB.16': 0x1210}.items():
            with self.subTest(code=code):
                self.assertEqual(P[code]['address'], address)
        self.assertEqual(len(P), 549)
        self.assertEqual(len(P), len({p['address'] for p in P.values()}))
        self.assertEqual(set(PROFILE.translations['ru']), set(P))
        self.assertTrue(all(p.get('description') for p in PROFILE.translations['ru'].values()))

    def test_uncertain_fields_and_service_writes_are_blocked(self):
        for code in ('P2-54', 'P2-55', 'P8-02', 'PC-44', 'PE-00', 'P1-35', 'P9-00', 'P9-03', 'A9-00'):
            with self.subTest(code=code):
                self.assertTrue(P[code]['read_only'])
        for address in (0x1000, 0x1100, 0x1101, 0x1103, 0x1105):
            self.assertNotIn(address, {p['address'] for p in P.values()})
        self.assertNotIn('P7-00', P)  # fault history has no published bus address
        self.assertFalse(PROFILE.diagnostics.get('reset'))

    def test_stop_control_fields_requiring_firmware_3742_are_read_only(self):
        for number in range(34, 40):
            code = f'P5-{number}'
            with self.subTest(code=code):
                self.assertTrue(P[code]['read_only'])
        self.assertEqual(format_value(125, P['P5-34']), '12.5')
        self.assertFalse(P['P0-04']['read_only'])
        self.assertNotIn(10, P['P0-04']['allowed_values'])

    def test_monitoring_units_and_documented_fault_codes(self):
        self.assertEqual(format_value(5025, P['U0-00']), '50.25')
        self.assertEqual(format_value(5400, P['U0-02']), '540.0')
        self.assertEqual(format_value(65436, P['U0-05']), '-10.0')
        self.assertIn('Тайм-аут', diagnostics.decode(PROFILE.diagnostics, 'MB.16', 0x2C, Translator('ru')))
        self.assertIn('Stopped', diagnostics.decode(PROFILE.diagnostics, 'MB.00', 3, Translator('en')))

    def test_writable_factory_values_pass_validation(self):
        session = Session(PROFILE, loaded={'PC-09': 1})
        for p in P.values():
            if not p['read_only'] and p['default']:
                with self.subTest(code=p['code']):
                    self.assertIsNone(session.validate(p, p['default']))
        self.assertIsNotNone(session.validate(P['P0-03'], '10'))
        self.assertIsNone(session.validate(P['P0-03'], '3'))

    def test_ramp_groups_all_use_live_pc09_before_writing(self):
        ramps = ('P0-18', 'P0-19', *(f'PC-{i:02d}' for i in range(3, 9)))
        self.assertIn('0.01 ~ 650.00 s (PC-09=2)', P['PC-03']['range'])
        session = Session(PROFILE, loaded={'PC-09': 2})
        parameters = session.read_parameters_with_context([P[c] for c in ramps])
        self.assertEqual({p['code'] for p in parameters}, {*ramps, 'PC-09'})
        session.edited = {code: '4.25' for code in ramps}
        targets, problems = session.collect_write_targets(P.values(), edited_only=True)
        self.assertFalse(problems)
        self.assertEqual({t.code: t.raw_value for t in targets}, dict.fromkeys(ramps, 425))
        link = create_link('mock', 1, PROFILE.link)
        link.client = Mock()
        link.client.write_register.return_value = reply(0)
        link.client.read_holding_registers.return_value = reply(1)
        payload = [t.as_tuple() for t in targets]
        self.assertFalse(link.write_values(payload)['written'])
        link.client.write_register.assert_not_called()
        link.client.read_holding_registers.return_value = reply(2)
        self.assertEqual(link.write_values(payload)['written'], dict.fromkeys(ramps, 425))
        link.client.write_register.assert_any_call(address=0x0C03, value=425, device_id=1)

    def test_backup_roundtrip_preserves_raw_data_but_does_not_replay_it(self):
        session = Session(PROFILE, loaded={'P0-02': 1, 'P8-16': 3749, 'U0-00': 2500})
        payload = session.settings_payload(session.loaded, 7)
        parsed = parse_settings_file(payload, CATALOG)
        self.assertEqual(parsed.profile.key, 'xinje_vh1')
        self.assertEqual(parsed.device_id, 7)
        self.assertEqual(parsed.values, session.loaded)
        restored = Session(parsed.profile, loaded=parsed.values)
        self.assertEqual(restored.collect_write_targets(P.values()), ([], []))
        restored.edited['P0-02'] = '0'
        targets, problems = restored.collect_write_targets(P.values())
        self.assertFalse(problems)
        self.assertEqual([(t.code, t.raw_value) for t in targets], [('P0-02', 0)])
