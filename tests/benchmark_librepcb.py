"""Warm-process LibrePCB parse benchmark; generation, imports and checks are not timed.

Each case uses one warmup, a fresh parser per parse, and normal enabled GC.
Goldens contain geometry, not timings as a performance gate. Output and profiles
should be written outside the checkout. Synthetic data is deterministic, not a PCB fixture.
"""

import argparse
import cProfile
import hashlib
import json
from pathlib import Path
import platform
import statistics
import sys
import tempfile
from time import perf_counter
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import shapely
from shapely import from_wkb
from shapely.ops import unary_union

from appParsers.ParseLibrePCB import LibrePCBParser


def synthetic(root):
    """300 independent via pairs, joined on each of six layers (1800 traces)."""
    root.mkdir()
    (root / '.librepcb-project').write_text('2\n', encoding='utf-8')
    project = root / 'scaling.lpp'
    project.write_text('', encoding='utf-8')
    (root / 'boards').mkdir()
    (root / 'boards' / 'default').mkdir()
    (root / 'boards' / 'boards.lp').write_text(
        '(librepcb_boards (board "boards/default/board.lp"))', encoding='utf-8')
    (root / 'project').mkdir()
    (root / 'project' / 'metadata.lp').write_text(
        '(librepcb_project_metadata (version "v1"))', encoding='utf-8')
    layers = ['top_cu'] + ['in%d_cu' % i for i in range(1, 5)] + ['bot_cu']
    lines = ['(librepcb_board scaling (name "Synthetic six-layer") (layers (inner 4))']
    for i in range(300):
        x, y = 2 + i % 20 * 6, 2 + i // 20 * 3
        lines.append('(netsegment segment%d (net net%d)' % (i, i))
        for side, dx in (('a', 0), ('b', 4)):
            lines.append('(via %s%d (from top_cu) (to bot_cu) (position %s %s) '
                         '(drill 0.3) (size 0.7) (exposure off))' % (side, i, x + dx, y))
        for layer in layers:
            lines.append('(trace t%d%s (layer %s) (width 0.2) (from (via a%d)) '
                         '(to (via b%d)))' % (i, layer, layer, i, i))
        lines.append(')')
    lines.append('(polygon outline (layer brd_outlines) (width 0) (fill false) '
                 '(grab_area false) (lock false)')
    for x, y in ((0, 0), (122, 0), (122, 46), (0, 46), (0, 0)):
        lines.append('(vertex (position %s %s) (angle 0))' % (x, y))
    lines.append('))')
    (root / 'boards' / 'default' / 'board.lp').write_text('\n'.join(lines), encoding='utf-8')
    return project


def inputs(project, root):
    files = sorted(p for p in project.parent.rglob('*') if p.is_file())
    digest = hashlib.sha256()
    size = 0
    archive = root / 'complete.lppz'
    with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as package:
        for path in files:
            name, content = path.relative_to(project.parent).as_posix(), path.read_bytes()
            digest.update(name.encode() + b'\0' + content)
            size += len(content)
            package.writestr(name, content)
    generated = synthetic(root / 'synthetic')
    return [('native', project, size, digest.hexdigest()),
            ('archive', archive, archive.stat().st_size, digest.hexdigest()),
            ('synthetic-six-layer', generated,
             sum(p.stat().st_size for p in generated.parent.rglob('*') if p.is_file()),
             hashlib.sha256((generated.parent / 'boards/default/board.lp').read_bytes()).hexdigest())]


def snapshot(parsed):
    layers = {}
    for name, layer in parsed.layers.items():
        solid = unary_union(layer['solid_geometry'])
        records = [record['solid'] for tool in layer['tools'].values()
                   for record in tool['geometry'] if 'solid' in record]
        represented = unary_union(records)
        # Source records must still describe the composed layer, not just exist.
        assert solid.symmetric_difference(represented).area <= 1e-8 + solid.length * 1e-8, name
        layers[name] = dict(solid=solid.wkb_hex,
                            follows=[g.wkb_hex for g in layer['follow_geometry']],
                            records=represented.wkb_hex,
                            primitives={kind: sum(len(t['geometry']) for t in layer['tools'].values()
                                                  if t['type'] == kind)
                                        for kind in sorted({t['type'] for t in layer['tools'].values()})})
    drills = {group: [dict(diameter=t['tooldia'], drills=[list(p.coords[0]) for p in t['drills']],
                           slots=[[list(a.coords[0]), list(b.coords[0])] for a, b in t['slots']])
                      for t in tools.values()] for group, tools in parsed.drill_groups.items()}
    metadata = {key: getattr(parsed, key) for key in (
        'source_kind', 'pcbs', 'default_pcb', 'pcb', 'name', 'version', 'format_version',
        'copper_layers', 'default_layers', 'default_drill_groups', 'warnings')}
    return dict(layers=layers, drills=drills, metadata=metadata, outline=parsed.board_outline.wkb_hex)


def compare(before, after):
    assert before['metadata'] == after['metadata'], 'Metadata/warnings changed'
    assert before['drills'] == after['drills'], 'Drills/slots changed'
    assert before['layers'].keys() == after['layers'].keys(), 'Layer set changed'
    differences = {}
    for name in ['outline'] + list(before['layers']):
        old = before['outline'] if name == 'outline' else before['layers'][name]['solid']
        new = after['outline'] if name == 'outline' else after['layers'][name]['solid']
        a, b = from_wkb(bytes.fromhex(old)), from_wkb(bytes.fromhex(new))
        # The old parser snaps coordinates to a 1e-6 mm grid. Half a grid
        # diagonal is 0.707e-6 mm; allow 1e-6 mm plus floating roundoff.
        distance = a.hausdorff_distance(b) if not a.is_empty else 0
        area = a.symmetric_difference(b).area
        assert a.is_empty == b.is_empty
        assert distance <= 1.01e-6, (name, distance)
        assert area <= (a.length + b.length) * 1e-6 + 1e-10, (name, area)
        assert all(abs(x - y) <= 1.01e-6 for x, y in zip(a.bounds, b.bounds)), name
        if name != 'outline':
            assert before['layers'][name]['follows'] == after['layers'][name]['follows'], name
        differences[name] = dict(symmetric_difference_mm2=area, hausdorff_mm=distance,
                                 area_before_mm2=a.area, area_after_mm2=b.area)
    return differences


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--project', type=Path, default=Path(__file__).parent /
                     'fixtures/boards/librepcb/2nd/layer-colors-master/layer-colors.lpp')
    cli.add_argument('--repeat', type=int, default=9)
    cli.add_argument('--circle-steps', type=int, default=None,
                     help='Fixed circle segments; default uses parser factory preferences')
    cli.add_argument('--output', type=Path)
    cli.add_argument('--golden', type=Path, help='Write baseline geometry JSON')
    cli.add_argument('--compare', type=Path, help='Compare with baseline geometry JSON')
    cli.add_argument('--profile', type=Path, help='Separate warm cProfile files, with case suffix')
    args = cli.parse_args()
    if not args.project.is_file() or args.project.suffix.lower() != '.lpp':
        cli.error('Supply --project pointing to an existing native root .lpp')
    if args.repeat < 7:
        cli.error('--repeat must be at least 7')
    baseline = json.loads(args.compare.read_text(encoding='utf-8')) if args.compare else None
    result = dict(environment=dict(python=sys.version, shapely=shapely.__version__,
                                   platform=platform.platform()),
                  settings=dict(repeat=args.repeat, circle_steps=args.circle_steps,
                                scope='parse_file only; fresh parser; one warmup; normal GC'), cases=[])
    goldens = {}
    with tempfile.TemporaryDirectory(prefix='librepcb-benchmark-') as directory:
        for name, path, size, digest in inputs(args.project.resolve(), Path(directory)):
            factory = lambda: LibrePCBParser(circle_steps=args.circle_steps)
            factory().parse_file(path)
            timings = []
            for _ in range(args.repeat):
                parsed = factory()
                start = perf_counter()
                parsed.parse_file(path)
                timings.append((perf_counter() - start) * 1000)
            golden = snapshot(parsed)
            goldens[name] = dict(input_sha256=digest, geometry=golden)
            row = dict(case=name, input_sha256=digest, source_bytes=size, times_ms=timings,
                       median_ms=statistics.median(timings), min_ms=min(timings), max_ms=max(timings),
                       layers=len(parsed.layers),
                       drills=sum(len(t['drills']) for ts in parsed.drill_groups.values() for t in ts.values()),
                       slots=sum(len(t['slots']) for ts in parsed.drill_groups.values() for t in ts.values()),
                       primitives={n: g['primitives'] for n, g in golden['layers'].items()},
                       warnings=parsed.warnings)
            if baseline:
                assert baseline[name]['input_sha256'] == digest, 'Input changed'
                row['comparison'] = compare(baseline[name]['geometry'], golden)
            if args.profile:
                profiler = cProfile.Profile()
                profiler.runcall(factory().parse_file, path)
                profiler.dump_stats(str(args.profile) + '.' + name + '.prof')
            result['cases'].append(row)
            print(json.dumps({k: v for k, v in row.items() if k not in ('comparison', 'primitives')}), flush=True)
    # Native and complete archive must agree exactly, even if a future optimized
    # parser differs from the old precision grid.
    assert goldens['native']['geometry'] == goldens['archive']['geometry']
    if args.golden:
        args.golden.write_text(json.dumps(goldens), encoding='utf-8')
    if args.output:
        args.output.write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result['environment']))


if __name__ == '__main__':
    main()
