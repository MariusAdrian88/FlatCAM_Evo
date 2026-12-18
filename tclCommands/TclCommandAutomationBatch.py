"""Submit data only to an existing local editor transaction."""
import json
from collections import OrderedDict

from tclCommands.TclCommand import TclCommand


class TclCommandAutomationBatch(TclCommand):
    aliases = ['automation_batch']
    returns_value = True
    description = '-- Submit a JSON batch to the active local Automation session.'
    arg_names = OrderedDict([('request', str)])
    option_types = OrderedDict()
    required = ['request']
    help = {
        'main': 'Submit a provisional batch. Review and accept or roll back in Automation.',
        'args': OrderedDict([('request', 'JSON with session, target, expected_revision, units and operations.')]),
        'examples': ['automation_batch $request']
    }

    def execute(self, args, unnamed_args):
        request = json.loads(args['request'])
        if unnamed_args or not isinstance(request, dict) or set(request) != {
                'session', 'target', 'expected_revision', 'units', 'operations'}:
            raise ValueError('Expected one Automation batch without capture or file options.')
        runner = self.app.automation
        if runner.external or not runner.session or runner.session != request['session']:
            raise ValueError('Expected an active local Automation session.')
        results = runner.execute(runner.session, request)
        return json.dumps(dict(running=runner.running, revision=runner.revision, results=results), allow_nan=False)
