# ##########################################################
# FlatCAM: 2D Post-processing for Manufacturing            #
# File Author: Marius Adrian Stanciu (c)                   #
# Date: 8/17/2019                                          #
# MIT Licence                                              #
# ##########################################################

from tclCommands.TclCommand import *


class TclCommandSaveSys(TclCommandSignaled):
    """
    Tcl shell command to save the FlatCAM defaults settings to file.
    """

    # array of all command aliases, to be able use  old names for backward compatibility (add_poly, add_polygon)
    aliases = ['save_sys', 'save']

    description = '%s %s' % ("--", "Saves the FlatCAM system parameters to defaults file.")

    # Dictionary of types from Tcl command, needs to be ordered.
    # For positional arguments
    arg_names = collections.OrderedDict([

    ])

    # Dictionary of types from Tcl command, needs to be ordered.
    # For options like -optionname value
    option_types = collections.OrderedDict([
        ('project', str),
    ])

    # array of mandatory options for current Tcl command: required = {'name','outname'}
    required = []

    # structured help for current command, args needs to be ordered
    help = {
        'main': "Saves the FlatCAM system parameters to defaults file.",
        'args': collections.OrderedDict([
            ('project', 'Set to 1 to copy current project settings to Preferences before saving.')
        ]),
        'examples': ['save_sys', 'save_sys -project 1']
    }

    def execute(self, args, unnamed_args):
        """
        execute current TCL shell command

        :param args: array of known named arguments and options
        :param unnamed_args: array of other values which were passed into command
            without -somename and  we do not have them in known arg_names
        :return: None or exception
        """

        manager = self.app.preferencesUiManager
        value = args.get('project')
        if value is not None and self.parse_bool(value):
            if manager.has_pending_edits():
                self.raise_tcl_error('Apply or discard the pending Preferences edits before using the project '
                                     'settings as Preferences.')
                return 'fail'
            result = manager.use_project_settings()
            if result is False:
                self.raise_tcl_error('Could not save the project settings as Preferences.')
                return 'fail'
            return result
        result = manager.save_defaults()
        if result is False:
            self.raise_tcl_error('Could not save the Preferences.')
            return 'fail'
        return result
