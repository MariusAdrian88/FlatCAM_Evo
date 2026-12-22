import json
import math
import zipfile

import pytest
from shapely import Point
from shapely.ops import unary_union


"""EasyEDA Pro importer safety net: one placed footprint per board side, and malformed or hostile archives."""


def parser(**kwargs):
    from appParsers.ParseEasyEDAPro import EasyEDAProParser
    return EasyEDAProParser(circle_steps=64, **kwargs)


def union(parsed, layer):
    return unary_union(parsed.layers[layer]['solid_geometry'])


LAYERS = [(1, 'TOP', 'Top Layer'), (2, 'BOTTOM', 'Bottom Layer'), (3, 'TOP_SILK', 'Top Silkscreen Layer'),
          (4, 'BOT_SILK', 'Bottom Silkscreen Layer'), (5, 'TOP_SOLDER_MASK', 'Top Solder Mask Layer'),
          (6, 'BOT_SOLDER_MASK', 'Bottom Solder Mask Layer'), (7, 'TOP_PASTE_MASK', 'Top Paste Mask Layer'),
          (8, 'BOT_PASTE_MASK', 'Bottom Paste Mask Layer'), (11, 'OUTLINE', 'Board Outline Layer'), (12, 'MULTI', 'Multi-Layer')]


def lines(*records):
    return '\n'.join(json.dumps(record, separators=(',', ':')) for record in records) + '\n'


def pcb_text(*records, version='1.8'):
    head = [['DOCTYPE', 'PCB', version], ['CANVAS', 0, 0, 'mil', 5, 5]]
    head += [['LAYER', number, kind, name, 3] for number, kind, name in LAYERS]
    head += [['RULE', '9', 'solderMaskExpansion', 1, ['mm', 2, 2, -1000, -1000, 2, 2]],
             ['RULE', '8', 'pasteMaskExpansion', 1, ['mm', 0, 0, -1000, -1000]]]
    return lines(*head, *records)


def footprint_text(*records):
    return lines(['DOCTYPE', 'FOOTPRINT', '1.8'], *records)


def pad(pad_id, number, x, y, layer=1, hole=None, shape=('RECT', 20, 10, 0), special=(), angle=0, plated=1):
    return ['PAD', pad_id, 0, '', layer, number, x, y, angle, hole, list(shape), list(special), 0, 0, 0, plated, 0,
            None, None, None, None, 0]


def project(tmp_path, pcb, footprints=None, name='board.epro', extra=None, titles=None):
    footprints = footprints if footprints is not None else {'fp1': footprint_text(pad('e5', '1', 10, 4))}
    path = tmp_path / name
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('project.json', json.dumps({'pcbs': titles or {'pcb1': 'Board'}}))
        for pcb_id, text in (pcb if isinstance(pcb, dict) else {'pcb1': pcb}).items():
            archive.writestr('PCB/%s' % pcb_id, text)
        for uuid, text in footprints.items():
            archive.writestr('FOOTPRINT/%s.efoo' % uuid, text)
        for member, data in (extra or {}).items():
            archive.writestr(member, data)
    return path


def part(layer, x, y, angle, footprint='fp1', comp_id='e1'):
    return [['COMPONENT', comp_id, 0, layer, x, y, angle, {}],
            ['ATTR', comp_id + 'e1', 0, comp_id, 3, None, None, 'Footprint', footprint, 0, 0],
            ['ATTR', comp_id + 'e2', 0, comp_id, 3, 0, 0, 'Designator', 'U1', 0, 0]]


def rotate_mil(x, y, angle):
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    return x * c - y * s, x * s + y * c


def test_footprint_placement_at_a_non_zero_angle(tmp_path, subtests):
    # a bottom part is mirrored in Y and then turned by its angle (TRACE easyeda-pro.ts; checked against Agni-keyboard tracks)
    for side, layer_id, copper, expect in (
            ('top', 1, 'Top Layer', lambda p, a: rotate_mil(p[0], p[1], a)),
            ('bottom', 2, 'Bottom Layer', lambda p, a: rotate_mil(p[0], -p[1], a))):
        with subtests.test(side):
            path = project(tmp_path, pcb_text(*part(layer_id, 500, 300, 30)), name='%s.epro' % side)
            parsed = parser().parse_file(path)
            shape = union(parsed, copper)
            center = expect((10, 4), 30)
            assert shape.centroid.distance(Point((500 + center[0]) * 0.0254, (300 + center[1]) * 0.0254)) < 1e-3
            corner = expect((10 + 10, 4 + 5), 30)                     # a corner of the 20 x 10 mil pad
            assert shape.buffer(1e-4).contains(Point((500 + corner[0]) * 0.0254, (300 + corner[1]) * 0.0254))
            assert math.isclose(shape.area, 20 * 10 * 0.0254 ** 2, rel_tol=1e-6)
            mask = 'Top Solder Mask Layer' if side == 'top' else 'Bottom Solder Mask Layer'
            assert math.isclose(union(parsed, mask).area, 24 * 14 * 0.0254 ** 2, rel_tol=0.02)     # 2 mil per side


def zip_bomb(tmp_path):
    path = tmp_path / 'bomb.epro'
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('project.json', '{}')
        archive.writestr('PCB/x', b'0' * (40 << 20))
    return path


def traversal(tmp_path):
    path = tmp_path / 'evil.epro'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('project.json', '{}')
        archive.writestr('PCB/../../evil', 'x')
    return path


def malformed_line(tmp_path):
    return project(tmp_path, pcb_text(['LINE', 'e1']) + 'this is not json\n')


def not_a_project(tmp_path):
    path = tmp_path / 'other.epro'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('readme.txt', 'x')
    return path


def truncated_zip(tmp_path):
    path = project(tmp_path, pcb_text(['LINE', 'e1', 0, 'A', 1, 0, 0, 100, 0, 10, 0]))
    path.write_bytes(path.read_bytes()[:-30])
    return path


def bare_pcb_with_part(tmp_path):
    path = tmp_path / 'board.epcb'
    path.write_text(pcb_text(*part(1, 0, 0, 0)), encoding='utf-8')
    return path


def test_bad_archives_raise_the_parse_error(tmp_path, subtests):
    from appParsers.ParseEasyEDAPro import EasyEDAProParseError
    for make in (zip_bomb, traversal, malformed_line, not_a_project, truncated_zip, bare_pcb_with_part):
        with subtests.test(make.__name__):
            folder = tmp_path / make.__name__
            folder.mkdir()
            with pytest.raises(EasyEDAProParseError):
                parser().parse_file(make(folder))
