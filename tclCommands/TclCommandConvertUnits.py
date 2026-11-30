from collections import OrderedDict

from appHandlers.appUnits import convert_project_units
from tclCommands.TclCommand import TclCommand


CONVERT_FAILED = ('Cannot convert project units: the application is busy, an editor is open '
                  'or the conversion failed.')


class TclCommandConvertUnits(TclCommand):
    """Convert the active project's units without plotting."""

    aliases = ['convert_units']
    description = '-- Convert the active project to MM or IN.'
    arg_names = OrderedDict()
    option_types = OrderedDict([('units', str)])
    required = ['units']
    returns_value = True
    help = {
        'main': 'Convert the active project to MM or IN. Returns ok, or raises an error when the conversion fails. '
                'The conversion clears the undo history of the project.',
        'args': OrderedDict([('units', 'Target project units: MM or IN. Required.')]),
        'examples': ['convert_units -units IN']
    }

    def execute(self, args, unnamed_args):
        if unnamed_args:
            self.raise_tcl_error('Unexpected positional arguments.')
        units = str(args['units']).upper()
        if units not in ('MM', 'IN'):
            self.raise_tcl_error('Invalid value for units: Expected MM or IN')
            return 'fail'
        if convert_project_units(self.app, units, interactive=False) == 'fail':
            self.raise_tcl_error(CONVERT_FAILED)
            return 'fail'
        return 'ok'
