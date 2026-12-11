from tclCommands.TclCommand import TclCommandSignaled

import collections


class TclCommandImportBoard(TclCommandSignaled):
    """
    Tcl shell command to import a PCB design file (the File > Import board formats) as Gerber and Excellon objects.
    """

    aliases = ['import_board']

    description = '%s %s' % ("--", "Import a PCB design file as Gerber and Excellon objects.")

    arg_names = collections.OrderedDict([
        ('filename', str)
    ])

    option_types = collections.OrderedDict([
        ('type', str),
        ('layers', str),
        ('outname', str),
        ('list', str)
    ])

    valueless_options = frozenset({'list'})

    required = ['filename']

    help = {
        'main': "Import a PCB design file as Gerber (layers) and Excellon (drill groups) objects. "
                "It uses the same code as File > Import, but it shows no dialog and does not plot.",
        'args': collections.OrderedDict([
            ('filename', 'Path of the board file or LibrePCB project folder. Required.\n'
                         'WARNING: no spaces are allowed. If unsure enclose the entire path with quotes.'),
            ('type', 'Format of the file. Default: auto (by file extension and content). Values: auto, pcbdoc, '
                     'cspcbdoc, proteus, kicad_pcb, sprint_lay6, eagle_brd, allegro_brd, diptrace, target3001, '
                     'cadstar, geda_pcb, pads, odb, ipc2581, easyeda_pro, librepcb. Use odb and ipc2581 with the type: their '
                     'file names do not tell the format. Native LibrePCB project folders and board.lp contents '
                     'are detected automatically; board.lp needs its containing project library.'),
            ('layers', 'Comma separated list of layer names and drill group names to import. '
                       'Default: the layers that the File > Import window selects at first.'),
            ('outname', 'Prefix of the names of the new objects. Default: the name of the file.'),
            ('list', 'Show the layers and drill groups of the file. It makes no objects. Each line has the id, '
                     'the name, the kind (gerber or excellon) and the default (on or off) of one layer, '
                     'separated by tabs. Run -list first to see the layer names for -layers. '
                     'Do not use it with -layers or -outname: the command gives an error.')
        ]),
        'examples': ['import_board D:\\my_board.pcb -list',
                     'import_board D:\\my_board.kicad_pcb',
                     'import_board D:\\my_board.lpp -list',
                     'import_board D:\\my_project_folder -type librepcb -list',
                     'import_board D:\\my_board.lpp -layers top_cu,bot_cu,brd_outlines -outname my_board',
                     'import_board D:\\my_board.pcb -type geda_pcb -layers "component,solder,PTH" -outname my_board']
    }

    def execute(self, args, unnamed_args):
        """
        :param args: array of known named arguments and options
        :param unnamed_args: array of other values which were passed into command
        :return: None or exception
        """
        layers = None
        listing = 'list' in args
        if listing and ('layers' in args or 'outname' in args):
            self.raise_tcl_error('Option -list cannot be used with -layers or -outname.')
        if 'layers' in args:
            layers = [name.strip() for name in args['layers'].split(',') if name.strip()]
            if not layers:
                self.raise_tcl_error('Option layers needs at least one layer name.')
        filename = args['filename']
        with self.app.proc_container.new('%s...' % "Importing"):
            try:
                result = self.app.f_handlers.import_board(
                    filename, kind=args['type'].lower() if 'type' in args else None, layers=layers,
                    outname=args.get('outname'), list_only=listing)
            except ValueError as error:
                self.raise_tcl_error(str(error))
        if listing:
            return result
        self.app.inform.emit("Opened: " + filename)
