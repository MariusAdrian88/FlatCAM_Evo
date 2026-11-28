from collections import Counter, OrderedDict
from contextlib import nullcontext

from tclCommands.TclCommand import TclCommand


class TclCommandMilledCheck(TclCommand):
    """Check remaining copper after executing Geometry CNCJobs."""

    aliases = ['milledcheck']
    description = '-- Check remaining copper without plotting.'
    arg_names = OrderedDict([('gerber', str)])
    dimensions = ('margin', 'min_width', 'sliver_area', 'cut_tolerance')
    checks = ('shorts', 'opens', 'cuts', 'necks', 'slivers')
    option_types = OrderedDict([
        ('cncjobs', str),
        *((key, float) for key in dimensions),
        *((key, str) for key in checks),
        ('uncorrected', str),
        ('outname', str),
    ])
    required = ['gerber', 'cncjobs']
    help = {
        'main': 'Check remaining copper and return a report without plotting.',
        'args': OrderedDict([
            ('gerber', 'Source Gerber name.'),
            ('cncjobs', 'Comma-separated Geometry CNCJob names.'),
            ('margin', 'Margin in app units.'),
            ('min_width', 'Minimum width in app units.'),
            ('sliver_area', 'Sliver area in squared app units.'),
            ('cut_tolerance', 'Cut tolerance in app units.'),
            *((key, 'Enable this check (true/false).') for key in checks),
            ('uncorrected', 'Program provenance: 0 = already corrected, 1 = uncorrected.'),
            ('outname', 'Create an unplotted Gerber of remaining copper.'),
        ]),
        'examples': ['milledcheck board -cncjobs mill_top,mill_detail -outname remaining'],
    }

    def _object(self, name, kind, label):
        obj = self.app.collection.get_by_name(name)
        if obj is None:
            self.raise_tcl_error(f'Object not found: {name}')
        if obj.kind != kind:
            self.raise_tcl_error(f'{name}: expected a {label}')
        return obj

    def _history_suspended(self):
        # The only mutation is the optional output, recorded by new_object.
        return nullcontext()

    def execute(self, args, unnamed_args):
        from appPlugins.ToolMilledCheck import MilledCheckJob
        from appPlugins.ToolMilledCheck.MilledCheckGen import Cancelled

        names = [name.strip() for name in (args['cncjobs'] or '').split(',')]
        if not all(names):
            self.raise_tcl_error('Specify at least one CNCJob and no empty names in -cncjobs')
        gerber = self._object(args['gerber'], 'gerber', 'Gerber')
        cncjobs = [self._object(name, 'cncjob', 'CNCJob') for name in names]

        uncorrected = None
        if 'uncorrected' in args:
            if args['uncorrected'] not in ('0', '1'):
                self.raise_tcl_error('-uncorrected must be 0 or 1')
            uncorrected = int(args['uncorrected'])

        # Omitted values are resolved by the shared snapshot builder.
        params = {key: args[key] for key in self.dimensions if key in args}
        params.update((key, self.parse_bool(args[key])) for key in self.checks if key in args)
        try:
            result = MilledCheckJob.run_headless(
                self.app, gerber, cncjobs, params=params, uncorrected=uncorrected,
                cancelled=lambda: self.app.abort_flag)
        except Cancelled:
            self.raise_tcl_error('Milled Check cancelled')
        if result.error is not None:
            self.raise_tcl_error(result.error)

        lines = [f'Milled Check: {result.status_text}']
        lines.extend(f'Warning: {warning}' for warning in result.warnings)
        lines.extend(f'Reason: {reason}' for reason in result.reasons)
        counts = Counter(finding.kind for finding in result.violations)
        kinds = ('short', 'open', 'cut_copper', 'copper_removed', 'thin_neck', 'sliver', 'source_conflict')
        lines.append('Findings: ' + ', '.join(f'{kind}={counts[kind]}' for kind in kinds))
        for finding in result.violations:
            line = f'{finding.kind} at ({finding.x:.8g}, {finding.y:.8g}) {result.units.lower()}'
            if finding.value is not None:
                line += f': {finding.value:.8g}'
                if finding.unit:
                    line += f' {finding.unit}'
            if finding.identities:
                line += '; ' + ', '.join(f'{kind}={identity!r}' for kind, identity in finding.identities)
            lines.append(line)

        if 'outname' in args:
            output = MilledCheckJob.make_output(self.app, result, args['outname'], plot=False)
            self.check_result(output)
            if output is None:
                lines.append('No remaining copper to publish.')
        return '\n'.join(lines)
