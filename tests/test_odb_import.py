import io
import math
import os
from pathlib import Path
import tarfile
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

import pytest
from shapely.geometry import Polygon
from shapely.ops import unary_union

from appHandlers.appIO import appIO
from appParsers.ParseODB import ODBJob, ODBParseError, ODBParser

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


"""ODB++ importer safety net: a stepped-and-repeated panel, and malformed or hostile input (appParsers/ParseODB.py)."""


STEPS = 64          # circle steps: the expected shapes use the same quad_segs


# ----------------------------------------------------------------------------------------------------------------------
# Job builder
# ----------------------------------------------------------------------------------------------------------------------

def surface(ring, holes=(), polarity='P'):
    """S record lines: a closed island (list of points) with holes."""
    lines = ['S %s 0' % polarity]
    for points, kind in [(ring, 'I')] + [(h, 'H') for h in holes]:
        lines.append('OB %s %s %s' % (points[0][0], points[0][1], kind))
        for x, y in list(points[1:]) + [points[0]]:
            lines.append('OS %s %s' % (x, y))
        lines.append('OE')
    lines.append('SE')
    return lines


def features(lines, symbols=(), units='MM'):
    """Text of a features / profile file. symbols: the names of the $0, $1, ... table."""
    head = ['UNITS=%s' % units, '#', '#Feature symbol names']
    head += ['$%d %s' % (i, name) for i, name in enumerate(symbols)]
    return '\n'.join(head + ['#', '#Layer features'] + list(lines)) + '\n'


def write_job(root, layers, steps, units='MM', symbols=None, font=None):
    """
    layers: list of dicts for the matrix (name; type, context, polarity, start, end optional).
    steps: {step: {'stephdr': extra text, 'profile': text, 'layers': {layer: {'features':, 'profile':, 'tools':}}}}
    symbols: {name: features text}
    font: text of fonts/standard
    """
    def put(rel, text):
        path = os.path.join(root, *rel.split('/'))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(text)

    matrix = []
    for col, name in enumerate(steps, 1):
        matrix.append('STEP {\n  COL=%d\n  NAME=%s\n}\n' % (col, name))
    for row, layer in enumerate(layers, 1):
        matrix.append('LAYER {\n  ROW=%d\n  CONTEXT=%s\n  TYPE=%s\n  NAME=%s\n  POLARITY=%s\n  START_NAME=%s\n'
                      '  END_NAME=%s\n}\n' % (row, layer.get('context', 'BOARD'), layer.get('type', 'SIGNAL'),
                                              layer['name'], layer.get('polarity', 'POSITIVE'),
                                              layer.get('start', ''), layer.get('end', '')))
    put('matrix/matrix', ''.join(matrix))
    put('misc/info', 'UNITS=%s\nJOB_NAME=test\n' % units)
    for step, data in steps.items():
        put('steps/%s/stephdr' % step, 'UNITS=%s\n%s' % (data.get('units', units), data.get('stephdr', '')))
        if 'profile' in data:
            put('steps/%s/profile' % step, data['profile'])
        for layer, files in data.get('layers', {}).items():
            for kind, text in files.items():
                put('steps/%s/layers/%s/%s' % (step, layer, kind), text)
    for name, text in (symbols or {}).items():
        put('symbols/%s/features' % name, text)
    if font is not None:
        put('fonts/standard', font)
    return root


def parse(tmp_path, layers, steps, step=None, **kwargs):
    root = write_job(str(tmp_path / 'job'), layers, steps, **kwargs)
    return ODBParser(circle_steps=STEPS).parse_file(root, step=step)


def one_layer(tmp_path, lines, symbols=(), units='MM', user_symbols=None, name='top'):
    steps = {'pcb': {'layers': {name: {'features': features(lines, symbols, units)}}}}
    return parse(tmp_path, [{'name': name}], steps, units=units, symbols=user_symbols)


def copper(result, name='top'):
    return unary_union(result.layers[name]['solid_geometry'])


def same(a, b, tol=1e-6):
    return a.symmetric_difference(b).area < tol


def cw_mirror(points, angle, mirror):
    """The pad transform of the spec: rotate clockwise, then x -> -x."""
    t = math.radians(angle)
    out = []
    for x, y in points:
        x, y = x * math.cos(t) + y * math.sin(t), -x * math.sin(t) + y * math.cos(t)
        out.append((-x if mirror else x, y))
    return out


def repeat_block(name, x, y, dx, dy, nx, ny, angle=0, mirror='NO'):
    return ('STEP-REPEAT {\n NAME=%s\n X=%s\n Y=%s\n DX=%s\n DY=%s\n NX=%d\n NY=%d\n ANGLE=%s\n FLIP=NO\n'
            ' MIRROR=%s\n}\n' % (name, x, y, dx, dy, nx, ny, angle, mirror))


# ----------------------------------------------------------------------------------------------------------------------
# End to end
# ----------------------------------------------------------------------------------------------------------------------

def test_panel_places_copper_and_drills(tmp_path):
    datum = (1, 1)
    shape = [(2, 1), (4, 1), (4, 2), (3, 2), (3, 4), (2, 4)]
    child = {'stephdr': 'X_DATUM=1\nY_DATUM=1\n', 'layers': {
        'top': {'features': features(surface(shape))},
        'drl': {'features': features(['P 3 3 0 P 0 0'], ['r500'])}}}
    panel = {'stephdr': repeat_block('cell', 10, 20, 8, 9, 2, 2, angle=90, mirror='YES')}
    layers = [{'name': 'top'}, {'name': 'drl', 'type': 'DRILL'}]
    result = parse(tmp_path, layers, {'cell': child, 'panel': panel}, step='panel')
    expected_copper, expected_holes = [], []
    for j in range(2):
        for i in range(2):
            move = (10 + 8 * i, 20 + 9 * j)
            local = cw_mirror([(x - datum[0], y - datum[1]) for x, y in shape + [(3, 3)]], 90, True)
            moved = [(x + move[0], y + move[1]) for x, y in local]
            expected_copper.append(Polygon(moved[:-1]))
            expected_holes.append(moved[-1])
    assert same(copper(result), unary_union(expected_copper))
    drills = result.drill_groups['drl PTH'][1]['drills']
    assert sorted((round(p.x, 6), round(p.y, 6)) for p in drills) == sorted(
        (round(x, 6), round(y, 6)) for x, y in expected_holes)


# ----------------------------------------------------------------------------------------------------------------------
# Archives
# ----------------------------------------------------------------------------------------------------------------------

TWO_STEPS = {
    'matrix/matrix': 'STEP {\nCOL=2\nNAME=PANEL\n}\nSTEP {\nCOL=1\nNAME=PCB\n}\n'
                     'LAYER {\nROW=1\nCONTEXT=BOARD\nTYPE=SIGNAL\nNAME=TOP\nPOLARITY=POSITIVE\n}\n',
    'misc/info': 'JOB_NAME=demo\nUNITS=MM\n',
    'steps/pcb/stephdr': 'UNITS=MM\nX_DATUM=0\nY_DATUM=0\n',
    'steps/panel/stephdr': 'UNITS=MM\nSTEP-REPEAT {\nNAME=PCB\nX=0\nY=0\nDX=20\nDY=20\nNX=2\nNY=1\n'
                           'ANGLE=0\nFLIP=NO\nMIRROR=NO\n}\n',
    'steps/pcb/profile': 'UNITS=MM\nS P 0\nOB 0 0 I\nOS 10 0\nOS 10 10\nOS 0 10\nOS 0 0\nOE\nSE\n',
    'steps/pcb/layers/top/features': 'UNITS=MM\n$0 r1000\nP 5 5 0 P 0 0\n',
}


def write_zip(path, files, prefix='demo/'):
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        for rel, text in files.items():
            archive.writestr(prefix + rel, text)
    return path


def write_tar(path, files, mode='w:gz', tar_format=tarfile.PAX_FORMAT, prefix='demo/'):
    with tarfile.open(path, mode, format=tar_format) as archive:
        for rel, text in files.items():
            data = text if isinstance(text, bytes) else text.encode()
            info = tarfile.TarInfo(prefix + rel)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return path


def make_io():
    app = SimpleNamespace(log=Mock(), inform=Mock(), splash=None, worker_task=Mock(), options={}, app_units='MM',
                          new_project_signal=Mock(), abort_flag=False, app_obj=Mock(), plot_all=Mock(),
                          file_opened=Mock(), get_last_folder=Mock(return_value=''))
    app.projects = SimpleNamespace(is_busy=lambda: False, inform_busy=Mock(),
                                   active=SimpleNamespace(collection=SimpleNamespace(get_list=lambda: [])))
    app.project_filename, app.should_we_save = None, False
    return appIO(app)


def _policy_archive(tmp_path, case):
    path = tmp_path / ('job_%s.tgz' % case)
    if case == 'two_roots':
        with zipfile.ZipFile(path, 'w') as archive:
            for prefix in ('a/', 'b/'):
                for rel, text in TWO_STEPS.items():
                    archive.writestr(prefix + rel, text)
    elif case == 'symlink':
        write_tar(path, TWO_STEPS)
        with tarfile.open(path, 'r:gz') as source:
            members = [(info, source.extractfile(info).read()) for info in source]
        with tarfile.open(path, 'w:gz') as archive:
            for info, data in members:
                archive.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo('demo/steps/pcb/layers/top/attrlist')
            link.type, link.linkname = tarfile.SYMTYPE, '/etc/passwd'
            archive.addfile(link)
    elif case == 'case_fold':
        write_zip(path, dict(TWO_STEPS, **{'MISC/INFO': 'UNITS=INCH\n'}))
    return path


def test_malformed_and_hostile_input_fails_with_a_parse_error(tmp_path, monkeypatch, subtests):
    for lines in (['P 1 1 0 P 0 0', 'L 0 0 BROKEN'], ['P 1 1 0 P 0 0', 'S P 0', 'OB 0 0 I', 'OS 1 0']):
        with subtests.test('record', lines=lines):
            with pytest.raises(ODBParseError, match='(?i)steps/pcb/layers/top/features, line'):
                one_layer(tmp_path / ('r%d' % len(lines)), lines, symbols=['r500'])

    for case in ('two_roots', 'symlink', 'case_fold'):
        with subtests.test('archive', case=case):
            with pytest.raises(ODBParseError):
                ODBJob.open(_policy_archive(tmp_path, case))

    padding = '#' + ' ' * 200000 + '\n'
    with monkeypatch.context() as patched:
        patched.setattr(ODBJob, 'MEMBER_LIMIT', 64)
        zip_path = write_zip(tmp_path / 'size.zip', TWO_STEPS)
        with subtests.test('limit', case='zip_size'):
            with pytest.raises(ODBParseError):
                ODBParser().parse_file(zip_path)
            assert make_io().parse_odb(str(zip_path)) == 'fail'
    with monkeypatch.context() as patched:
        patched.setattr(ODBJob, 'STREAM_LIMIT', 100000)
        tar_path = write_tar(tmp_path / 'stream.tgz', dict(TWO_STEPS, **{'misc/big_unused': padding}))
        with subtests.test('limit', case='tar_stream'):
            with pytest.raises(ODBParseError):
                ODBParser().parse_file(tar_path)
            assert make_io().parse_odb(str(tar_path)) == 'fail'
