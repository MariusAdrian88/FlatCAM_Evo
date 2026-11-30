from collections import OrderedDict

from appHandlers.appUnits import convert_project_units
from tclCommands.TclCommand import TclCommand


class TclCommandConvertUnits(TclCommand):
    """Convert the active project's units without plotting."""

    aliases = ['convert_units']
    description = '-- Convert the active project to MM or IN.'
    arg_names = OrderedDict()
    option_types = OrderedDict([('units', str)])
    required = ['units']
    returns_value = True
    help = {
        'main': 'Convert the active project to MM or IN. Returns ok or fail.',
        'args': OrderedDict([('units', 'Target project units: MM or IN. Required.')]),
        'examples': ['convert_units -units IN']
    }

    def execute(self, args, unnamed_args):
        if unnamed_args:
            self.raise_tcl_error('Unexpected positional arguments.')
        return convert_project_units(self.app, args['units'], interactive=False)
