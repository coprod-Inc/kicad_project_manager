import csv
import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from project_manager.bom import BomError, read_csv
from project_manager.jlc_package import DIRECTORY, filter_cpl, package_status, prepare


BOM = """References,Value,Footprint,Part,Supplier,Supplier Part Number,Alt Supplier 1,Alt Supplier Part Number 1
R1,10k,R_0603,C999,LCSC,C101,,
R2,10k,R_0603,Resistor,Mouser,M42,LCSC,C101
R3,10k,R_0603,Resistor,LCSC,C102,,
U1,Manual,SOIC,C777,Mouser,MPN,,
"""
CPL = """Designator,Val,Package,Mid X,Mid Y,Rotation,Layer
R1,10k,R_0603,15.0000,5.0000,180.0000,top
R2,10k,R_0603,9.0500,5.0000,270.1234,bottom
R3,10k,R_0603,3.0000,5.0000,0.0000,top
U1,Manual,SOIC,4.0000,5.0000,90.0000,top
"""


class JlcPackageTests(unittest.TestCase):
    def test_prepare_and_replace_a_commit_identified_pair(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            folder = root / DIRECTORY
            folder.mkdir(parents=True)
            prefix = 'board-jlcpcb-ci-2026-11-24-123456789abc-'
            (folder / (prefix + 'bom.csv')).write_text(BOM, encoding='utf-8')
            (folder / (prefix + 'cpl.csv')).write_text(CPL, encoding='utf-8')
            (folder / (prefix + 'gerbers.zip')).write_bytes(b'archived Gerbers')
            self._commit(root, 'CI outputs')
            source = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
            (root / 'unrelated').touch()
            self._commit(root, 'Review')

            package = prepare(root, 'board', {'jlc:C102'})
            self.assertFalse(package.previous)
            package.save()
            bom = self._rows(package, 'bom.csv')
            self.assertEqual([(row['Designator'], row['Quantity'], row['LCSC Part #']) for row in bom],
                             [('R1,R2', '2', 'C101')])
            placement = self._rows(package, 'cpl.csv')
            self.assertEqual([row['Designator'] for row in placement], ['R1', 'R2'])
            self.assertEqual((placement[1]['Rotation'], placement[1]['Mid X'], placement[1]['Layer']),
                             ('270.1234', '9.0500', 'bottom'))
            manifest = next(path for path in folder.iterdir() if path.name.endswith('manifest.json'))
            self.assertEqual(json.loads(manifest.read_bytes())['ci_output_commit'], source)
            self.assertIn(source[:12], manifest.name)
            self.assertIn('match the current', package_status(root, 'board'))
            self.assertIn('exclusions changed', package_status(root, 'board', set()))
            self.assertEqual(prepare(root, 'board', {'jlc:C102'}).prepared, package.prepared)

            parts = read_csv(BOM, ignore_supplier_fields=('Part',))
            self.assertEqual(package.variant_difference(parts, {'jlc:C102'}), '')
            different = read_csv('Refs,LCSC\nR1,C123\nR3,C102\nU1,\n')
            diff = package.variant_difference(different, set())
            self.assertIn('Only in CI (1)  R2', diff)
            self.assertIn('Only in variant (1)  R3', diff)
            self.assertIn('Different LCSC part (1)  R1', diff)
            for name, data in package.prepared.items():
                path = folder / name
                path.write_bytes(data + b'edited')
                self.assertIn('stale', package_status(root, 'board'))
                path.unlink()
                self.assertIn('stale', package_status(root, 'board'))
                path.write_bytes(data)
                self.assertIn('match the current', package_status(root, 'board'))

            raw_cpl = folder / (prefix + 'cpl.csv')
            raw_cpl.write_text(CPL.replace('15.0000', '16.0000'), encoding='utf-8')
            self.assertIn('stale', package_status(root, 'board'))
            with self.assertRaisesRegex(BomError, 'differs from the CI output commit'):
                prepare(root, 'board', set())
            self._commit(root, 'New CI outputs')
            package = prepare(root, 'board', set())
            self.assertTrue(package.previous)
            package.save()
            self.assertFalse(manifest.exists())
            self.assertEqual(len(list(folder.iterdir())), 6)
            self.assertEqual(len(self._rows(package, 'cpl.csv')), 3)

    def test_missing_and_duplicate_placements_are_rejected(self):
        bom = 'Designator\n"R1,R2"\n'
        header, r1, *_ = CPL.splitlines()
        with self.assertRaisesRegex(BomError, 'Missing placements for R2'):
            filter_cpl(f'{header}\n{r1}\n', bom)
        with self.assertRaisesRegex(BomError, 'Duplicate placement for R1'):
            filter_cpl(f'{header}\n{r1}\n{r1}\n', bom)

    @staticmethod
    def _commit(root, message):
        subprocess.run(['git', '-C', str(root), 'add', '-A'], check=True)
        subprocess.run(['git', '-C', str(root), '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                        'commit', '-qm', message], check=True)

    @staticmethod
    def _rows(package, suffix):
        text = next(data for name, data in package.prepared.items() if name.endswith(suffix)).decode('utf-8-sig')
        return list(csv.DictReader(io.StringIO(text)))
