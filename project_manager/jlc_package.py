"""Prepare a matched JLCPCB BOM and CPL from a committed KiBot output set."""
from __future__ import annotations

import csv
from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from .bom import BomError, BomPart, jlc_bom_csv, natural_key, read_csv
from .setup import project_path


DIRECTORY = 'Manufacturing/JLCPCB'
STAMP = r'\d{4}-\d{2}-\d{2}-[a-f0-9]{12,64}'
RAW_SUFFIXES = ('gerbers.zip', 'bom.csv', 'cpl.csv')
PREPARED_SUFFIXES = ('bom.csv', 'cpl.csv', 'manifest.json')
CPL_COLUMNS = ('Designator', 'Mid X', 'Mid Y', 'Layer', 'Rotation')


def matching_files(folder: Path, stem: str, kind: str, suffixes: tuple[str, ...]) -> dict[str, Path]:
    pattern = re.compile(re.escape(f'{stem}-jlcpcb-{kind}-') + STAMP + '-('
                         + '|'.join(re.escape(suffix) for suffix in suffixes) + ')')
    if not folder.is_dir():
        return {}
    return {path.name: path for path in folder.iterdir() if pattern.fullmatch(path.name)}


def input_paths(folder: Path, stem: str) -> dict[str, Path]:
    files = matching_files(folder, stem, 'ci', RAW_SUFFIXES)
    if len(files) == len(RAW_SUFFIXES):
        zip_files = [name for name in files if name.endswith('-gerbers.zip')]
        if len(zip_files) == 1:
            prefix = zip_files[0].removesuffix('gerbers.zip')
            if set(files) == {prefix + suffix for suffix in RAW_SUFFIXES}:
                return {suffix: files[prefix + suffix] for suffix in RAW_SUFFIXES}
    raise BomError('Pull a CI output commit containing one matching JLCPCB Gerber ZIP, raw BOM and raw CPL.')


def read_files(root: Path, files: dict[str, Path]) -> dict[str, bytes]:
    return {name: project_path(root, path.relative_to(root).as_posix()).read_bytes()
            for name, path in files.items()}


def git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    try:
        result = subprocess.run(['git', '--literal-pathspecs', '-C', str(root), *args],
                                input=data, capture_output=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        raise BomError('Could not read the committed JLCPCB output set. Check Git and pull the CI output commit.') from error
    return result.stdout


def output_revision(root: Path, paths: dict[str, Path], raw: dict[str, bytes]) -> tuple[str, str]:
    relative = {key: path.relative_to(root).as_posix() for key, path in paths.items()}
    revision = git(root, 'log', '-1', '--format=%H%n%cs', 'HEAD', '--', *relative.values())
    fields = revision.decode('ascii').splitlines()
    if len(fields) != 2:
        raise BomError('Commit or pull the three raw JLCPCB files before preparing them.')
    commit, date = fields
    for key, path in relative.items():
        # Resolve the blob relative to the project, including projects in a
        # subfolder. Apply Git's checkout filters when checking CSV line endings.
        expected = git(root, 'rev-parse', f'{commit}:./{path}').strip()
        actual = git(root, 'hash-object', f'--path={path}', '--stdin', data=raw[key]).strip()
        if expected != actual:
            raise BomError(f'{paths[key].name} differs from the CI output commit. Restore or pull the original file.')
    return commit, date


def filter_cpl(text: str, bom: str) -> str:
    designators = {ref.strip().upper() for row in csv.DictReader(io.StringIO(bom))
                   for ref in row['Designator'].split(',')}
    reader = csv.DictReader(io.StringIO(text))
    if not set(CPL_COLUMNS).issubset(reader.fieldnames or ()):
        raise BomError('The raw CPL is missing the JLCPCB placement columns.')
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(CPL_COLUMNS)
    seen = set()
    for row in reader:
        if None in row or not all(row[column] and row[column].strip() for column in CPL_COLUMNS):
            raise BomError(f'The raw CPL has an incomplete placement at line {reader.line_num}.')
        ref = row['Designator'].strip().upper()
        if ref in designators:
            if ref in seen:
                raise BomError(f'Duplicate placement for {ref}. Check the raw CPL.')
            seen.add(ref)
            writer.writerow([row[column] for column in CPL_COLUMNS])
    if missing := designators - seen:
        raise BomError('Missing placements for ' + ', '.join(sorted(missing)) + '. Check the KiCad placement flags.')
    return output.getvalue()


@dataclass(frozen=True)
class Package:
    root: Path
    folder: Path
    stem: str
    paths: dict[str, Path]
    inputs: dict[str, bytes]
    previous: dict[str, bytes]
    prepared: dict[str, bytes]

    def variant_difference(self, parts: list[BomPart], excluded: set[str]) -> str:
        """Compare coded placements using the same exclusions as package preparation."""
        bom = next(data for name, data in self.prepared.items() if name.endswith('-bom.csv'))
        rows = csv.DictReader(io.StringIO(bom.decode('utf-8-sig')))
        ci = {ref.strip().upper(): row['LCSC Part #'] for row in rows
              for ref in row['Designator'].split(',')}
        selected = {ref.upper(): part.code for part in parts if part.key not in excluded and part.code
                    for ref in part.references}
        differences = []
        for label, refs in (
                ('Only in CI', ci.keys() - selected.keys()),
                ('Only in variant', selected.keys() - ci.keys()),
                ('Different LCSC part', {ref for ref in ci.keys() & selected.keys() if ci[ref] != selected[ref]})):
            if refs:
                examples = ', '.join(sorted(refs, key=natural_key)[:6])
                differences.append(f'{label} ({len(refs)})  {examples}' + (' …' if len(refs) > 6 else ''))
        return '\n'.join(differences)

    def save(self) -> None:
        paths = input_paths(self.folder, self.stem)
        if self.paths != paths or self.inputs != read_files(self.root, paths) or self.previous != read_files(
                self.root, matching_files(self.folder, self.stem, 'prepared', PREPARED_SUFFIXES)):
            raise BomError('The JLCPCB files changed during preparation. Prepare the package again.')
        if self.prepared == self.previous:
            return
        with TemporaryDirectory(prefix='.kpm-jlcpcb-', dir=self.folder) as temporary:
            staging = Path(temporary)
            backup = staging / 'previous'
            backup.mkdir()
            for name, contents in self.prepared.items():
                (staging / name).write_bytes(contents)
            installed = []
            try:
                for name in self.previous:
                    (self.folder / name).replace(backup / name)
                for name in self.prepared:
                    path = self.folder / name
                    (staging / name).replace(path)
                    installed.append(path)
            except OSError:
                for path in installed:
                    path.unlink()
                for path in backup.iterdir():
                    path.replace(self.folder / path.name)
                raise


def prepare(root: Path, stem: str, excluded_keys: set[str]) -> Package:
    folder = project_path(root, DIRECTORY)
    paths = input_paths(folder, stem)
    raw = read_files(root, paths)
    commit, date = output_revision(root, paths, raw)
    # KiBot's generated Part column is the symbol name, even when it
    # happens to look like an LCSC part number.
    parts = read_csv(raw['bom.csv'].decode('utf-8-sig'), ignore_supplier_fields=('Part',))
    included = [part for part in parts if part.key not in excluded_keys and (part.code or part.warning)]
    if not included:
        raise BomError('No JLCPCB assembly parts remain after applying LCSC assignments and exclusions. Use the Gerber ZIP for fabrication.')
    bom = jlc_bom_csv(included)
    cpl = filter_cpl(raw['cpl.csv'].decode('utf-8-sig'), bom)
    prefix = f'{stem}-jlcpcb-prepared-{date}-{commit[:12]}-'
    prepared = {prefix + 'bom.csv': bom.encode('utf-8-sig'), prefix + 'cpl.csv': cpl.encode('utf-8-sig')}
    manifest = {
        'version': 1, 'ci_output_commit': commit, 'ci_output_commit_date': date,
        'jlc_excluded': sorted(excluded_keys),
        'inputs': {paths[key].name: hashlib.sha256(contents).hexdigest() for key, contents in raw.items()},
        'outputs': {name: hashlib.sha256(contents).hexdigest() for name, contents in prepared.items()},
    }
    prepared[prefix + 'manifest.json'] = (json.dumps(manifest, indent=2) + '\n').encode('utf-8')
    previous = read_files(root, matching_files(folder, stem, 'prepared', PREPARED_SUFFIXES))
    return Package(root, folder, stem, paths, raw, previous, prepared)


def package_status(root: Path, stem: str, excluded_keys: set[str] | None = None) -> str:
    folder = project_path(root, DIRECTORY)
    files = matching_files(folder, stem, 'prepared', PREPARED_SUFFIXES)
    if not files:
        return ''
    manifests = [name for name in files if name.endswith('-manifest.json')]
    if len(manifests) == 1 and len(files) == 3:
        try:
            paths = input_paths(folder, stem)
            current = {paths[key].name: hashlib.sha256(contents).hexdigest()
                       for key, contents in read_files(root, paths).items()}
            prepared = read_files(root, files)
            manifest = json.loads(prepared.pop(manifests[0]))
            prefix = manifests[0].removesuffix('manifest.json')
            outputs = {name: hashlib.sha256(data).hexdigest() for name, data in prepared.items()}
            if (current == manifest['inputs'] and set(outputs) == {prefix + 'bom.csv', prefix + 'cpl.csv'}
                    and outputs == manifest['outputs']):
                if excluded_keys is not None and excluded_keys != set(manifest.get('jlc_excluded', [])):
                    return 'JLCPCB exclusions changed. Prepare the files again.'
                return 'Prepared files match the current CI output revision.'
        except (BomError, OSError, ValueError, KeyError, TypeError):
            pass
    return 'Prepared JLCPCB files are stale or incomplete. Prepare them again.'
