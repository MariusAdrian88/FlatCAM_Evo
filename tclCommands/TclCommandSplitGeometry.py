from tclCommands.TclCommand import TclCommand
from appObjects.GeometryObject import GeometryObject
from appCommon.SourceProvenance import source_options

import collections
from copy import deepcopy


class TclCommandSplitGeometry(TclCommand):
    """
    Tcl shell command to split a geometry by tools.

    example:

    """

    # List of all command aliases, to be able use old names for backward compatibility (add_poly, add_polygon)
    aliases = ['split_geometries', 'split_geometry']

    description = '%s %s' % (
        "--", "Split one Geometry object into separate ones for each tool.")

    # Dictionary of types from Tcl command, needs to be ordered
    arg_names = collections.OrderedDict([
        ('source_name', str),
    ])

    # Dictionary of types from Tcl command, needs to be ordered , this  is  for options  like -optionname value
    option_types = collections.OrderedDict([

    ])

    # array of mandatory options for current Tcl command: required = {'name','outname'}
    required = ['source_name']

    # structured help for current command, args needs to be ordered
    help = {
        'main': "Creates a new geometry for every tool and fills it with the tools geometry data",
        'args': collections.OrderedDict([
            ('source_name', 'Name of the source Geometry Object. Required'),
        ]),
        'examples': ['split_geometry my_geometry']
    }

    def execute(self, args, unnamed_args):
        """

        :param args:
        :param unnamed_args:
        :return:
        """

        obj: GeometryObject = self.app.collection.get_by_name(
            str(args['source_name']))
        if obj is None or obj.kind != 'geometry':
            self.raise_tcl_error('Expected an existing Geometry object: %s' % args['source_name'])

        provenance = source_options(obj)
        for uid in list(obj.tools.keys()):
            def initialize(new_obj, app):
                new_obj.tools = {uid: deepcopy(obj.tools[uid])}
                if provenance:
                    new_obj.obj_options.update(provenance)
            name = "{0}_tool_{1}".format(args['source_name'], uid)
            self.check_result(self.app.app_obj.new_object(
                "geometry", name, initialize, plot=False))
