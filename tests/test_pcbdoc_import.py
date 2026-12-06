import os
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PyQt6 import QtCore, QtWidgets
import pytest
from shapely.affinity import translate
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from appHandlers.appIO import appIO

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


class TestPcbDocImport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.app = SimpleNamespace(log=Mock(), inform=Mock(), splash=None, worker_task=Mock(),
                                   options={}, app_units='MM', new_project_signal=Mock(),
                                   abort_flag=False, app_obj=Mock(), plot_all=Mock(), file_opened=Mock())
        self.app.projects = SimpleNamespace(is_busy=lambda: False,
                                            active=SimpleNamespace(collection=SimpleNamespace(get_list=lambda: [])))
        self.app.project_filename, self.app.should_we_save = None, False
        self.io = appIO(self.app)
        polygon = Polygon([(-25.4, 0), (25.4, 0), (25.4, 25.4), (-25.4, 25.4)],
                          [[(-5, 5), (5, 5), (5, 10), (-5, 10)]])
        self.parsed = SimpleNamespace(layers={1: dict(name='Top', solid_geometry=[polygon],
                                      follow_geometry=[LineString([(0, 0), (25.4, 0)])],
                                      tools={10: dict(type='C', size=2.54, geometry=[])}),
                                      32: dict(name='Mechanical', solid_geometry=[polygon],
                                               follow_geometry=[], tools={})},
                                      drill_groups={'PTH': {1: dict(tooldia=2.54,
                                          drills=[Point(25.4, 0)],
                                          slots=[(Point(0, 0), Point(25.4, 0))])}}, warnings=[])
        self.objects = []

        def create(kind, name, initialize, **kwargs):
            obj = SimpleNamespace(obj_options={'name': name}, create_geometry=Mock())
            if initialize(obj, self.app) == 'fail':
                return 'fail'
            self.objects.append((kind, obj))
            return obj

        self.app.app_obj.new_object.side_effect = create
        self.io.export_gerber = Mock(return_value='G04*\nM02*\n')
        self.io.export_excellon = Mock(return_value='M48\nM30\n')

    def tearDown(self):
        # an import that a test leaves pending keeps its window modal layer dialog open: cancel it like the user
        ui = getattr(self.app, 'ui', None)
        if isinstance(ui, QtWidgets.QWidget):
            for dialog in ui.findChildren(QtWidgets.QDialog):
                dialog.reject()
        self.qapp.processEvents()

    @pytest.mark.boards
    @pytest.mark.diptrace
    def test_diptrace_chooser_imports_selected_native_layers_and_holes_in_project_units(self):
        from pathlib import Path
        from appGUI.ImportDialog import ImportDialog

        filename = str(Path(__file__).parent / 'fixtures' / 'boards' / 'diptrace' / 'STM-32_GPSDO_v1.0.dip')
        self.app.ui = QtWidgets.QWidget()
        self.app.get_last_folder = Mock(return_value='')
        self.app.resource_location = 'assets/resources'
        self.app.f_handlers = self.io
        self.app.pdf_tool = self.app.image_tool = None
        dialog = ImportDialog(self.app)
        dialog.select('diptrace')
        self.assertEqual(dialog.ext_label.text(), '.dip')
        dialog.accept()
        with patch.object(QtWidgets.QFileDialog, 'getOpenFileName', return_value=(filename, '')):
            dialog.run_selected()
        job = self.app.worker_task.emit.call_args.args[0]
        with patch.object(self.io, 'pcbdoc_parsed') as signal:
            job['fcn'](*job['params'])
        source, parsed, _request = signal.emit.call_args.args
        self.assertEqual(source, filename)

        def choose(selection):
            self.assertEqual(selection.windowTitle(), 'Import DipTrace PCB')
            selected = {'Top (0)', 'Board Outline (Outline)', 'Top Mask (Top Mask)',
                        'Top Paste (Top Paste)', 'Top Silk (Top Silk)', 'PTH', 'NPTH'}
            checkboxes = selection.findChildren(QtWidgets.QCheckBox)
            self.assertTrue(selected.issubset({checkbox.text() for checkbox in checkboxes}))
            for checkbox in checkboxes:
                checkbox.setChecked(checkbox.text() in selected)
            return QtWidgets.QDialog.DialogCode.Accepted

        self.app.app_units = 'IN'
        # Its two routed vias ask the via choice; the preselected Tent needs no reparse.
        with patch.object(QtWidgets.QDialog, 'exec', choose), \
                patch.object(QtWidgets.QInputDialog, 'getItem',
                             side_effect=lambda parent, title, label, items, current, editable:
                             (items[current], True)) as via_prompt:
            self.io.on_pcbdoc_parsed(filename, parsed)
        via_prompt.assert_called_once()
        job = self.app.worker_task.emit.call_args.args[0]
        job['fcn'](*job['params'])
        self.assertEqual([kind for kind, obj in self.objects], ['gerber'] * 5 + ['excellon'] * 2)
        copper, outline, mask, silk, paste, plated, unplated = [obj for kind, obj in self.objects]
        self.assertTrue(copper.obj_options['name'].endswith('_0_Top'))
        self.assertTrue(all(obj.units == 'IN' and obj.source_file for kind, obj in self.objects))
        self.assertAlmostEqual(unary_union(copper.solid_geometry).area,
                               unary_union(parsed.layers[0]['solid_geometry']).area / 25.4 ** 2)
        for obj, layer in ((mask, 'Top Mask'), (silk, 'Top Silk'), (paste, 'Top Paste')):
            self.assertTrue(obj.obj_options['name'].endswith('_%s_%s' % (layer, layer)))
            self.assertAlmostEqual(unary_union(obj.solid_geometry).area,
                                   unary_union(parsed.layers[layer]['solid_geometry']).area / 25.4 ** 2)
        self.assertEqual(sum(len(t['slots']) for t in plated.tools.values()), 3)
        self.assertEqual(sum(len(t['drills']) for t in unplated.tools.values()), 3)
        self.assertAlmostEqual(next(t['tooldia'] for t in plated.tools.values() if t['slots']), 1 / 25.4)
        self.qapp.processEvents()
        self.app.file_opened.emit.assert_called_once_with('diptrace', filename)

    @pytest.mark.boards
    @pytest.mark.diptrace
    def test_legacy_diptrace_source_export_values_create_missing_mask_and_paste(self):
        from pathlib import Path
        from appParsers.ParseDipTrace import DipTraceParser
        from shapely.geometry import box

        filename = str(Path(__file__).parent / 'fixtures' / 'boards' / 'diptrace' / 'DAP42v2.dip')
        self.app.ui = QtWidgets.QWidget()
        parsed = DipTraceParser().parse_file(filename)
        values = iter((0.1, -0.05))
        # Respect the real dialog's bounds so a clamped negative value changes
        # the imported paste geometry instead of passing through a permissive mock.
        with patch.object(QtWidgets.QInputDialog, 'getDouble',
                          side_effect=lambda parent, title, label, value, lower, upper, decimals:
                          (max(lower, min(upper, next(values))), True)), \
                patch.object(QtWidgets.QInputDialog, 'getItem',
                             side_effect=lambda parent, title, label, items, current, editable:
                             (items[1 - current], True)), \
                patch.object(QtWidgets.QDialog, 'exec', return_value=QtWidgets.QDialog.DialogCode.Rejected):
            self.io.on_pcbdoc_parsed(filename, parsed)
        self.assertTrue(self.app.worker_task.emit.called)
        job = self.app.worker_task.emit.call_args.args[0]
        with patch.object(self.io, 'pcbdoc_parsed') as signal:
            job['fcn'](*job['params'])
        source, resolved, _request = signal.emit.call_args.args
        self.assertEqual(source, filename)
        region = box(16.4, 15.1, 17.9, 16.6)
        for layer, offset in (('Top Mask', 0.1), ('Top Paste', 0.05)):
            expected = box(16.645 - offset, 15.325 - offset, 17.645 + offset, 16.425 + offset)
            self.assertLess(unary_union(resolved.layers[layer]['solid_geometry']).intersection(region)
                            .symmetric_difference(expected).area, 1e-8)
        # A resolved reparse must reach layer selection without another prompt.
        with patch.object(QtWidgets.QInputDialog, 'getDouble', side_effect=AssertionError('Repeated settings prompt')), \
                patch.object(QtWidgets.QInputDialog, 'getItem', side_effect=AssertionError('Repeated via prompt')), \
                patch.object(QtWidgets.QDialog, 'exec', return_value=QtWidgets.QDialog.DialogCode.Rejected):
            self.io.on_pcbdoc_parsed(filename, resolved)
        # Declining unknown source settings must not invent openings or requeue
        # the same incomplete board indefinitely.
        self.app.worker_task.emit.reset_mock()
        with patch.object(QtWidgets.QInputDialog, 'getDouble', return_value=(0, False)), \
                patch.object(QtWidgets.QInputDialog, 'getItem',
                             side_effect=lambda parent, title, label, items, current, editable:
                             (items[current], False)), \
                patch.object(QtWidgets.QDialog, 'exec', return_value=QtWidgets.QDialog.DialogCode.Rejected):
            self.io.on_pcbdoc_parsed(filename, parsed)
        self.app.worker_task.emit.assert_not_called()
        self.assertNotIn('Top Mask', parsed.layers)
        self.assertEqual(self.objects, [])

        # With explicit pad swells only the tented routed vias inherit the swell:
        # choosing Open must still ask it, then open them on both sides.
        inherit = (1000000000 - 10000000).to_bytes(4, 'big')
        data = Path(filename).read_bytes().replace(inherit * 2, (1000000000 + 3000).to_bytes(4, 'big') + inherit)
        with tempfile.TemporaryDirectory() as directory:
            board = os.path.join(directory, 'DAP42v2.dip')
            Path(board).write_bytes(data)
            with patch.object(QtWidgets.QInputDialog, 'getDouble', return_value=(0.1, True)), \
                    patch.object(QtWidgets.QInputDialog, 'getItem',
                                 side_effect=lambda parent, title, label, items, current, editable:
                                 (items[1 - current], True)), \
                    patch.object(QtWidgets.QDialog, 'exec', return_value=QtWidgets.QDialog.DialogCode.Rejected):
                self.io.on_pcbdoc_parsed(board, DipTraceParser().parse_file(board))
                job = self.app.worker_task.emit.call_args.args[0]
                with patch.object(self.io, 'pcbdoc_parsed') as signal:
                    job['fcn'](*job['params'])
        resolved = signal.emit.call_args.args[1]
        for side in ('Top Mask', 'Bottom Mask'):
            mask = unary_union(resolved.layers[side]['solid_geometry'])
            for via in ((-2.54, 13.6525), (-10.59, 10.16)):
                self.assertLess(Point(via).buffer(0.6).difference(mask).area, 1e-6)

    def test_diptrace_corrupt_input_reports_failure_without_publishing_a_board(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = os.path.join(directory, 'bad.dip')
            with open(filename, 'wb') as handle:
                handle.write(b'\x07DTBOARD')
            with patch.object(self.io, 'pcbdoc_parsed') as signal:
                self.assertEqual(self.io.parse_diptrace(filename), 'fail')
            signal.emit.assert_not_called()
        self.assertIn('[ERROR_NOTCL]', self.app.inform.emit.call_args.args[0])
        self.assertEqual(self.objects, [])


    def test_proteus_identified_extensions_and_unknown_artwork_names(self):
        self.parsed.name = 'Power Board'
        self.parsed.layers = {key: dict(self.parsed.layers[1], name=name) for key, name in
                              (('Top Copper.GTL', 'Top Copper'), ('Inner 1.G1', 'Inner 1'),
                               ('preview', 'Preview artwork'))}
        self.io.import_pcbdoc_objects('design.pdsprj', self.parsed, list(self.parsed.layers), ['PTH'])
        self.assertEqual([obj.obj_options['name'] for kind, obj in self.objects],
                         ['Power Board.GTL', 'Power Board.G1', 'Power Board_preview', 'Power Board_PTH'])
        self.assertTrue(all(obj.source_file for kind, obj in self.objects))

    def test_proteus_boards_stay_in_separate_projects_until_insertion_and_plots_finish(self):
        self._import_proteus_projects()

    def _import_proteus_projects(self, names=('Main', 'Power'), members=None, expected=None):
        from test_projects_manager import make_manager, FakeCollection
        from PyQt6.QtGui import QStandardItemModel

        app, projects = make_manager()
        app.projects = projects
        original = projects.active
        original.collection.objects.append('existing')
        app.app_units = 'MM'
        app.abort_flag = False
        app.new_project_signal = Mock()
        app.worker_task = Mock()
        app.file_opened = Mock()
        app.on_notebook_tab_changed = Mock()
        app.on_zoom_fit = Mock()
        app.regFK = Mock()
        app.flush_recent_items = Mock()
        app.ui = QtWidgets.QWidget()
        app.ui.set_ui_title = Mock()
        app.ui.notebook = QtWidgets.QTabWidget()
        app.ui.properties_tab = QtWidgets.QWidget()
        app.plotcanvas = Mock()

        def collection():
            result = FakeCollection()
            result.view = QtWidgets.QTreeView()
            result.view.setModel(QStandardItemModel(result.view))
            return result

        projects.collection_factory = collection
        pending_plots, worker_jobs = [], []

        class Owner(QtCore.QObject):
            def __init__(owner):
                super().__init__()
                owner.app = app
                owner.load_context = threading.local()
                owner.load_batches = set()

            def new_object(owner, kind, name, initialize, **kwargs):
                obj = SimpleNamespace(obj_options={'name': name}, create_geometry=lambda: None, kind=kind)
                if initialize(obj, app) == 'fail':
                    return 'fail'
                batch = owner.load_context.batch
                batch.batch_event.emit('created', (obj, kwargs['plot'], False, None, []))
                return obj

            def on_object_created(owner, obj, plot, *args):
                app.collection.objects.append(obj)
                if plot:
                    obj._load_batch.plots += 1
                    pending_plots.append(obj._load_batch)

        app.app_obj = Owner()
        app.worker_task.emit.side_effect = worker_jobs.append
        app.workers.pending_count.side_effect = lambda: len(worker_jobs)
        io = appIO(app)
        io.export_gerber = self.io.export_gerber
        io.export_excellon = self.io.export_excellon
        boards = [SimpleNamespace(**dict(vars(self.parsed), name=name, member_name=member))
                  for name, member in zip(names, members or tuple(name + '.LYT' for name in names))]
        expected = expected or names
        parsed = SimpleNamespace(boards=boards, warnings=['Proteus 9 native decoder', 'Incomplete fidelity'] * 2,
                                 major_version=9)
        warnings = []

        def accept(dialog):
            warnings.append('\n'.join(widget.toPlainText() for widget in
                                      dialog.findChildren(QtWidgets.QPlainTextEdit)))
            return QtWidgets.QDialog.DialogCode.Accepted

        with patch.object(QtWidgets.QDialog, 'exec', accept):
            io.on_pcbdoc_parsed('design.pdsprj', parsed)
            # the test advances the import itself: the 50 ms timer fired in processEvents() on a slow PC
            io._proteus_timer.stop()
            for index in range(2):
                io._advance_proteus_import()
                self.assertEqual(len(projects.contexts), index + 2)
                context = projects.active
                self.assertEqual(context.name, expected[index])
                job = worker_jobs.pop(0)
                thread = threading.Thread(target=job['fcn'], args=job['params'])
                thread.start()
                thread.join()
                io._advance_proteus_import()
                self.assertIs(projects.active, context)
                self.qapp.processEvents()
                self.qapp.processEvents()
                io._advance_proteus_import()
                self.assertIs(projects.active, context)
                self.assertEqual(len(context.collection.objects), 3)
                for batch in pending_plots:
                    batch.batch_event.emit('plotted', None)
                pending_plots.clear()
                self.qapp.processEvents()
                # Batch completion alone isn't permission to switch while another task remains.
                app.workers.pending_count.side_effect = None
                app.workers.pending_count.return_value = 1
                io._advance_proteus_import()
                self.assertIs(projects.active, context)
                app.workers.pending_count.side_effect = lambda: len(worker_jobs)
            io._advance_proteus_import()
        self.assertEqual(original.collection.objects, ['existing'])
        self.assertEqual([ctx.name for ctx in projects.contexts[1:]],
                         list(expected))
        self.assertTrue(all(ctx.filename is None for ctx in projects.contexts[1:]))
        self.assertTrue(all(obj.obj_options['name'].startswith(board.name)
                            for board, ctx in zip(boards, projects.contexts[1:])
                            for obj in ctx.collection.objects))
        app.file_opened.emit.assert_called_once_with('proteus', 'design.pdsprj')
        self.assertTrue(any('Proteus 9 native decoder' in text for text in warnings))
        self.assertFalse(any('using the Proteus 8 decoder' in text for text in warnings))
        self.assertTrue(any(text.count('Incomplete fidelity') == 1 for text in warnings))


    # ---------------------------------------------------------------- the in-flight request of a board import
    def _token_app(self):
        self.app.ui = QtWidgets.QWidget()
        self.app.get_last_folder = Mock(return_value='')
        self.app.projects.inform_busy = Mock()

    def _run(self, job):
        result = job['fcn'](*job['params'])
        self.qapp.processEvents()
        return result


    def test_layer_dialog_opens_before_the_parse_ends_and_its_cancel_ends_the_import(self):
        self._token_app()
        self.io.on_file_import_kicad_pcb('one.kicad_pcb')
        job = self.app.worker_task.emit.call_args.args[0]
        dialog = self.app.ui.findChild(QtWidgets.QDialog)
        self.assertTrue(dialog.isVisible())
        dialog.reject()
        self.qapp.processEvents()
        # the late result of the cancelled parse opens no dialog
        with patch('appParsers.ParseKiCadPcb.KiCadPcbParser'), \
                patch.object(QtWidgets.QDialog, 'exec', side_effect=AssertionError('layer dialog')):
            self._run(job)
        self.io.on_file_import_kicad_pcb('two.kicad_pcb')
        self.app.projects.inform_busy.assert_not_called()

    def test_second_import_is_refused_while_a_parse_is_pending(self):
        self._token_app()
        self.io.on_file_import_kicad_pcb('one.kicad_pcb')
        self.io.on_file_import_eagle_brd('two.brd')
        self.app.worker_task.emit.assert_called_once()
        self.app.projects.inform_busy.assert_called_once()


    def test_diptrace_reparse_keeps_the_opening_defaults_and_the_request(self):
        self._token_app()
        self.io.on_file_import_diptrace('board.dip')
        job = self.app.worker_task.emit.call_args.args[0]
        first = SimpleNamespace(opening_defaults=None, missing_opening_defaults={'mask'}, warnings=[],
                                layers={}, drill_groups={})
        resolved = SimpleNamespace(opening_defaults={'mask': 0.1}, warnings=[], layers={}, drill_groups={})
        with patch('appParsers.ParseDipTrace.DipTraceParser') as parser, \
                patch.object(QtWidgets.QInputDialog, 'getDouble', return_value=(0.1, True)), \
                patch.object(QtWidgets.QDialog, 'exec', return_value=QtWidgets.QDialog.DialogCode.Rejected) as dialog:
            parser.return_value.parse_file.side_effect = [first, resolved]
            self._run(job)
            reparse = self.app.worker_task.emit.call_args.args[0]
            self.assertIsNot(reparse, job)
            self._run(reparse)
        self.assertEqual(parser.call_args.kwargs['opening_defaults'], {'mask': 0.1})
        # the re-parse result reached the layer dialog: it kept the request of the first parse
        dialog.assert_called_once()
        self.io.on_file_import_kicad_pcb('next.kicad_pcb')
        self.app.projects.inform_busy.assert_not_called()

    def test_region_export_reimport_preserves_negative_holes_and_islands(self):
        from appObjects.GerberObject import GerberObject
        from appParsers.ParseGerber import Gerber
        from defaults import AppDefaults
        defaults = AppDefaults()
        self.app.defaults = defaults
        self.app.options = dict(defaults.defaults)
        self.app.options['gerber_exp_units'] = 'MM'
        self.app.decimals = 4
        self.app.plotcanvas = Mock()
        self.app.version = 'test'
        self.app.version_date = 'test'
        self.app.proc_container = Mock()
        self.app.proc_container.view = Mock()
        island = Point(0, 7).buffer(1)
        self.parsed.layers[1]['solid_geometry'].append(island)
        self.parsed.layers[1]['solid_geometry'].append(Polygon(
            [(-10, -5), (0, -5), (0, 5), (-10, 5)],
            [[(-8, -2), (-6, -2), (-6, 2), (-8, 2)]]))

        def exported(name, filename, local_use, use_thread):
            local_use.app = self.app
            local_use.export_gerber = lambda *args, **kwargs: GerberObject.export_gerber(local_use, *args, **kwargs)
            return appIO.export_gerber(self.io, name, filename, local_use, use_thread)

        self.io.export_gerber.side_effect = exported
        self.io.import_pcbdoc_objects('board.PcbDoc', self.parsed, [1], [])
        self.assertEqual(len(self.objects), 1)
        obj = self.objects[0][1]
        parser = Gerber(self.app)
        parser.parse_lines(obj.source_file.splitlines())
        expected = unary_union(self.parsed.layers[1]['solid_geometry'])
        actual = unary_union(parser.solid_geometry)
        self.assertLess(expected.symmetric_difference(actual).area, 0.01)
        # A later user export must preserve the same geometry, not only source_file.
        later = appIO.export_gerber(self.io, 'Top', None, local_use=obj, use_thread=False)
        parser = Gerber(self.app)
        parser.parse_lines(later.splitlines())
        self.assertLess(expected.symmetric_difference(unary_union(parser.solid_geometry)).area, 0.01)
        obj.solid_geometry = [translate(geo, xoff=-7, yoff=2) for geo in obj.solid_geometry]
        obj.source_file = 'obsolete source cache'
        original_tools = obj.tools
        edited = appIO.export_gerber(self.io, 'Top', None, local_use=obj, use_thread=False)
        parser = Gerber(self.app)
        self.assertNotEqual(parser.parse_lines(edited.splitlines()), 'fail')
        self.assertLess(unary_union(obj.solid_geometry).symmetric_difference(
            unary_union(parser.solid_geometry)).area, 0.01)
        self.assertIs(obj.tools, original_tools)
        self.assertNotIn('obsolete source cache', edited)
        self.assertEqual(obj.source_file, edited)
        self.app.options['gerber_exp_zeros'] = 'T'
        trailing = appIO.export_gerber(self.io, 'Top', None, local_use=obj, use_thread=False)
        parser = Gerber(self.app)
        self.assertNotEqual(parser.parse_lines(trailing.splitlines()), 'fail')
        self.assertLess(unary_union(obj.solid_geometry).symmetric_difference(
            unary_union(parser.solid_geometry)).area, 0.01)

    def test_thin_rings_export_before_larger_nested_islands(self):
        from shapely.geometry import box
        from appObjects.GerberObject import GerberObject
        from appParsers.ParseGerber import Gerber
        from defaults import AppDefaults

        self.app.defaults = AppDefaults()
        self.app.options = dict(self.app.defaults.defaults)
        self.app.options['gerber_exp_units'] = 'MM'
        self.app.decimals = 4
        self.app.plotcanvas = Mock()
        self.app.version = self.app.version_date = 'test'
        self.app.proc_container = Mock()

        def ring(low, high):
            return Polygon(box(low, low, high, high).exterior.coords,
                           [box(low + 0.1, low + 0.1, high - 0.1, high - 0.1).exterior.coords])

        cases = ([ring(0, 10), box(2, 2, 8, 8)],
                 [ring(0, 10), ring(2, 8), box(3, 3, 7, 7)],
                 [ring(0, 10), ring(2, 8), ring(3, 7), box(4, 4, 6, 6)])
        self.assertAlmostEqual(unary_union(cases[0]).area, 39.96)
        for depth, geometries in enumerate(cases, 1):
            self.assertLess(geometries[0].area, geometries[-1].area)
            geometries = [translate(geo, xoff=-5, yoff=-5) for geo in geometries]
            expected = unary_union(geometries)
            obj = SimpleNamespace(app=self.app, units='MM', obj_options={'pcbdoc_import': True},
                                  tools={0: {'type': 'REG', 'size': 0}}, solid_geometry=geometries)
            obj.export_gerber = lambda *args, **kwargs: GerberObject.export_gerber(obj, *args, **kwargs)
            tools = obj.tools
            for zeros in ('L', 'T'):
                with self.subTest(depth=depth, zeros=zeros):
                    self.app.options['gerber_exp_zeros'] = zeros
                    code = appIO.export_gerber(self.io, 'thin_ring', None, local_use=obj, use_thread=False)
                    parser = Gerber(self.app)
                    self.assertNotEqual(parser.parse_lines(code.splitlines()), 'fail')
                    actual = unary_union(parser.solid_geometry)
                    self.assertAlmostEqual(actual.area, expected.area, places=4)
                    self.assertLess(actual.symmetric_difference(expected).area, 0.001)
                    self.assertIs(obj.tools, tools)


    def test_real_excellon_export_drills_and_slots_in_current_units(self):
        import appHandlers.appIO as io_module
        from appObjects.ExcellonObject import ExcellonObject
        from appParsers.ParseExcellon import Excellon
        from defaults import AppDefaults
        self.app.defaults = AppDefaults()
        self.app.options = dict(self.app.defaults.defaults)
        self.app.options['excellon_exp_units'] = 'METRIC'
        self.app.options['excellon_exp_format'] = 'dec'
        self.app.decimals = 4
        self.app.plotcanvas = Mock()
        self.app.version = 'test'
        self.app.version_date = 'test'
        self.app.proc_container = Mock()
        self.app.app_units = 'IN'

        class DrillObject(SimpleNamespace):
            def create_geometry(obj):
                return Excellon.create_geometry(obj)

            def circle_steps(obj, radius):
                return obj.excellon_circle_steps

            def export_excellon(obj, *args, **kwargs):
                return ExcellonObject.export_excellon(obj, *args, **kwargs)

        def create(kind, name, initialize, **kwargs):
            obj = DrillObject(app=self.app, obj_options={'name': name},
                              excellon_circle_steps=64, default_data={})
            if initialize(obj, self.app) == 'fail':
                return 'fail'
            self.objects.append((kind, obj))
            return obj

        self.app.app_obj.new_object.side_effect = create
        self.io.export_excellon.side_effect = lambda *args, **kwargs: appIO.export_excellon(self.io, *args, **kwargs)
        with patch.object(io_module, 'ExcellonObject', DrillObject):
            self.io.import_pcbdoc_objects('board.PcbDoc', self.parsed, [], ['PTH'])
        self.assertEqual(len(self.objects), 1)
        obj = self.objects[0][1]
        self.assertEqual(len(obj.solid_geometry), 2)
        parser = Excellon(self.app)
        self.assertNotEqual(parser.parse_lines(obj.source_file.splitlines()), 'fail')
        tool = parser.tools[1]
        self.assertAlmostEqual(tool['tooldia'], 2.54)
        self.assertAlmostEqual(tool['drills'][0].x, 25.4)
        self.assertAlmostEqual(tool['slots'][0][1].x, 25.4)
        obj.tools[1]['drills'] = [Point(-0.1, 0.2)]
        obj.source_file = 'obsolete drill cache'
        with patch.object(io_module, 'ExcellonObject', DrillObject):
            updated = appIO.export_excellon(self.io, 'PTH', None, local_use=obj, use_thread=False)
        parser = Excellon(self.app)
        self.assertNotEqual(parser.parse_lines(updated.splitlines()), 'fail')
        self.assertAlmostEqual(parser.tools[1]['drills'][0].x, -2.54)
        self.assertEqual(obj.source_file, updated)

    def _real_geda_exports(self):
        from appObjects.GerberObject import GerberObject
        from appObjects.ExcellonObject import ExcellonObject
        from appParsers.ParseExcellon import Excellon
        from defaults import AppDefaults
        import appHandlers.appIO as io_module

        self.app.defaults = AppDefaults()
        self.app.options = dict(self.app.defaults.defaults)
        self.app.options['gerber_exp_units'] = 'MM'
        self.app.options['excellon_exp_units'] = 'METRIC'
        self.app.options['excellon_exp_format'] = 'dec'
        self.app.decimals = 4
        self.app.plotcanvas = Mock()
        self.app.version = self.app.version_date = 'test'
        self.app.proc_container = Mock()
        self.app.proc_container.view = Mock()

        class DrillObject(SimpleNamespace):
            def create_geometry(obj):
                return Excellon.create_geometry(obj)

            def circle_steps(obj, radius):
                return obj.excellon_circle_steps

            def export_excellon(obj, *args, **kwargs):
                return ExcellonObject.export_excellon(obj, *args, **kwargs)

        def create(kind, name, initialize, **kwargs):
            if kind == 'gerber':
                obj = SimpleNamespace(app=self.app, obj_options={'name': name})
                obj.export_gerber = lambda *a, **k: GerberObject.export_gerber(obj, *a, **k)
            else:
                obj = DrillObject(app=self.app, obj_options={'name': name},
                                  excellon_circle_steps=64, default_data={})
            if initialize(obj, self.app) == 'fail':
                return 'fail'
            self.objects.append((kind, obj))
            return obj

        self.app.app_obj.new_object.side_effect = create
        self.io.export_gerber.side_effect = lambda *args, **kwargs: appIO.export_gerber(
            self.io, *args, **kwargs)
        self.io.export_excellon.side_effect = lambda *args, **kwargs: appIO.export_excellon(
            self.io, *args, **kwargs)
        return io_module, DrillObject

    def _assert_geda_drills_match(self, expected_tools, actual_tools):
        def holes(tools):
            return [(tool['tooldia'], point.x, point.y)
                    for tool in tools.values() for point in tool.get('drills', ())]

        def slots(tools):
            return [(tool['tooldia'], slot[0].x, slot[0].y, slot[1].x, slot[1].y)
                    for tool in tools.values() for slot in tool.get('slots', ())]

        for shape in (holes, slots):
            expected = shape(expected_tools)
            actual = shape(actual_tools)
            self.assertEqual(len(actual), len(expected))
            used = set()
            for diameter, *coordinates in expected:
                candidates = [(max(abs(a - b) for a, b in zip(actual_coordinates, coordinates)), index)
                              for index, (actual_diameter, *actual_coordinates) in enumerate(actual)
                              if index not in used and abs(actual_diameter - diameter) <= 0.01]
                self.assertTrue(candidates)
                distance, index = min(candidates)
                used.add(index)
                self.assertLessEqual(distance, 0.01)

    @pytest.mark.boards
    def test_geda_board_import_roundtrips_layers_and_drills_in_mm_and_in(self):
        from pathlib import Path
        from appParsers.ParseGedaPcb import GedaPcbParser
        from appParsers.ParseGerber import Gerber
        from appParsers.ParseExcellon import Excellon

        io_module, DrillObject = self._real_geda_exports()
        fixtures = Path(__file__).parent / 'fixtures' / 'boards' / 'geda'
        for base, path in (('ayab_rs', fixtures / 'ayab_rs.pcb'), ('v2', fixtures / '2nd' / 'v2.pcb')):
            filename = str(path)
            parsed = GedaPcbParser(circle_steps=64).parse_file(filename)
            self.assertIn('Fabrication', parsed.layers)
            layer_keys = list(parsed.layers)
            group_keys = list(parsed.drill_groups)

            for units in ('MM', 'IN'):
                self.objects.clear()
                self.app.app_units = units
                with patch.object(io_module, 'ExcellonObject', DrillObject):
                    self.io.import_pcbdoc_objects(filename, parsed, layer_keys, group_keys)
                factor = 1 if units == 'MM' else 1 / 25.4
                self.assertEqual([kind for kind, obj in self.objects],
                                 ['gerber'] * len(layer_keys) + ['excellon'] * len(group_keys))
                by_name = {obj.obj_options['name']: (kind, obj) for kind, obj in self.objects}
                for key in layer_keys:
                    name = '%s_%s' % (base, str(key).replace('.', '_'))
                    self.assertIn(name, by_name)
                    kind, obj = by_name[name]
                    self.assertEqual(kind, 'gerber')
                    self.assertEqual(obj.units, units)
                    expected = unary_union(parsed.layers[key]['solid_geometry'])
                    self.assertAlmostEqual(unary_union(obj.solid_geometry).area, expected.area * factor ** 2,
                                           places=5)
                    parser = Gerber(self.app)
                    self.assertNotEqual(parser.parse_lines(obj.source_file.splitlines()), 'fail')
                    actual = unary_union(parser.solid_geometry)
                    self.assertLess(expected.symmetric_difference(actual).area,
                                    max(1e-6, expected.area * 1e-3))
                for group in group_keys:
                    name = '%s_%s' % (base, str(group).replace('.', '_'))
                    self.assertIn(name, by_name)
                    kind, obj = by_name[name]
                    self.assertEqual(kind, 'excellon')
                    self.assertEqual(obj.units, units)
                    expected_tools = parsed.drill_groups[group]
                    for tool in obj.tools.values():
                        self.assertTrue(any(abs(tool['tooldia'] - item['tooldia'] * factor) < 1e-6
                                            for item in expected_tools.values()))
                    parser = Excellon(self.app)
                    self.assertNotEqual(parser.parse_lines(obj.source_file.splitlines()), 'fail')
                    self._assert_geda_drills_match(expected_tools, parser.tools)

    @pytest.mark.boards
    def test_geda_menu_import_runs_parser_then_layer_dialog_then_shared_objects(self):
        from pathlib import Path

        filename = str(Path(__file__).parent / 'fixtures' / 'boards' / 'geda' / 'ayab_rs.pcb')
        self.app.ui = QtWidgets.QWidget()
        self.app.app_units = 'MM'
        self.io.on_file_import_geda_pcb(filename)
        parse_job = self.app.worker_task.emit.call_args.args[0]
        with patch.object(self.io, 'pcbdoc_parsed') as signal:
            parse_job['fcn'](*parse_job['params'])
        source, parsed, request = signal.emit.call_args.args
        self.assertEqual(source, filename)
        self.assertEqual(parsed.source_kind, 'geda_pcb')
        self.assertTrue(parsed.layers)
        self.assertTrue(parsed.drill_groups)
        with patch.object(QtWidgets.QDialog, 'exec',
                          return_value=QtWidgets.QDialog.DialogCode.Accepted):
            self.io.on_pcbdoc_parsed(source, parsed, request)
        import_job = self.app.worker_task.emit.call_args.args[0]
        import_job['fcn'](*import_job['params'])
        self.assertEqual(len(self.objects), len(parsed.layers) + len(parsed.drill_groups))
        names = {obj.obj_options['name'] for kind, obj in self.objects}
        for key in parsed.layers:
            self.assertIn('ayab_rs_%s' % str(key).replace('.', '_'), names)
        for group in parsed.drill_groups:
            self.assertIn('ayab_rs_%s' % str(group).replace('.', '_'), names)

    @pytest.mark.boards
    def test_geda_layer_dialog_offers_fabrication_and_named_layers(self):
        from pathlib import Path
        from appParsers.ParseGedaPcb import GedaPcbParser

        filename = str(Path(__file__).parent / 'fixtures' / 'boards' / 'geda' / 'ayab_rs.pcb')
        parsed = GedaPcbParser(circle_steps=64).parse_file(filename)
        self.app.ui = QtWidgets.QWidget()
        self.app.app_units = 'MM'
        seen = {}

        def choose(dialog):
            seen['boxes'] = [(box.text(), box.isChecked()) for box in dialog.findChildren(QtWidgets.QCheckBox)]
            seen['warnings'] = [label.text() for label in dialog.findChildren(QtWidgets.QLabel)]
            return QtWidgets.QDialog.DialogCode.Rejected

        with patch.object(QtWidgets.QDialog, 'exec', choose):
            self.io.on_pcbdoc_parsed(filename, parsed)
        expected = []
        default_layers = getattr(parsed, 'default_layers', None)
        for key, layer in parsed.layers.items():
            if not any(not geo.is_empty for geo in layer['solid_geometry']):
                continue
            text = str(key) if layer['name'] in (None, '', key) else '%s (%s)' % (key, layer['name'])
            expected.append((text, default_layers is None or key in default_layers))
        default_drills = getattr(parsed, 'default_drill_groups', None)
        for group, tools in parsed.drill_groups.items():
            if not any(tool.get('drills') or tool.get('slots') for tool in tools.values()):
                continue
            expected.append((group, default_drills is None or group in default_drills))
        self.assertEqual(seen['boxes'], expected)
        self.assertTrue(any('Board Outline' in text for text, _checked in seen['boxes']))
        self.assertTrue(any('Top Mask' in text for text, _checked in seen['boxes']))
        self.assertTrue(any('solder mask' in text.lower() for text in seen['warnings']))

    def test_pcb_content_detection_reads_long_geda_headers_and_keeps_pads(self):
        with tempfile.TemporaryDirectory() as folder:
            long_geda = os.path.join(folder, 'long.pcb')
            with open(long_geda, 'w', encoding='utf-8') as handle:
                handle.write('\ufeff# release: pcb 20140316\n')
                handle.write('# a long licence header\n' * 400)
                handle.write('FileVersion[20140316]\nPCB["long" 100.00mil 100.00mil]\n')
            legacy = os.path.join(folder, 'legacy.pcb')
            with open(legacy, 'w', encoding='utf-8') as handle:
                handle.write('# legacy gEDA board\nPCB("legacy" 4000 2000)\n')
            spaced = os.path.join(folder, 'spaced.pcb')
            with open(spaced, 'w', encoding='utf-8') as handle:
                handle.write('PCB ["spaced" 100.00mil 100.00mil]\n')
            self.assertEqual(appIO._pcb_source_kind(spaced), 'geda_pcb')
            pads = os.path.join(folder, 'pads.pcb')
            with open(pads, 'w', encoding='utf-8') as handle:
                handle.write('!PADS-POWERPCB-V9.4-BASIC!\n')
            self.assertEqual(appIO._pcb_source_kind(long_geda), 'geda_pcb')
            self.assertEqual(appIO._pcb_source_kind(legacy), 'geda_pcb')
            self.assertEqual(appIO._pcb_source_kind(pads), 'pads')
            parsed = SimpleNamespace(
                layers={'Top': dict(name='Top',
                                    solid_geometry=[Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])],
                                    follow_geometry=[], tools={})},
                drill_groups={}, warnings=[])
            self.io.import_pcbdoc_objects(long_geda, parsed, ['Top'], [])
            self.assertEqual(self.objects[0][1].obj_options['name'], 'long_Top')

    @pytest.mark.boards
    def test_welcome_and_import_dialog_offer_native_geda_import(self):
        from pathlib import Path
        from appGUI.ImportDialog import ImportDialog
        from appGUI.WelcomeDialog import welcome_entries

        filename = str(Path(__file__).parent / 'fixtures' / 'boards' / 'geda' / 'ayab_rs.pcb')
        self.app.ui = QtWidgets.QWidget()
        self.app.get_last_folder = Mock(return_value='')
        self.app.resource_location = 'assets/resources'
        self.app.f_handlers = self.io
        self.app.pdf_tool = self.app.image_tool = None

        dialog = ImportDialog(self.app)
        dialog.select('geda_pcb')
        details = dialog.details_label.text().lower()
        self.assertIn('fabrication', details)
        self.assertNotIn('approximate', details)
        with patch.object(QtWidgets.QFileDialog, 'getOpenFileName', return_value=(filename, '')):
            dialog.run_selected()
        job = self.app.worker_task.emit.call_args.args[0]
        self.assertEqual(job['params'], [filename])
        with patch.object(self.io, 'pcbdoc_parsed') as signal:
            job['fcn'](*job['params'])
        self.assertEqual(signal.emit.call_args.args[1].source_kind, 'geda_pcb')
        for opened in self.app.ui.findChildren(QtWidgets.QDialog):
            opened.reject()
        self.qapp.processEvents()

        entries = {entry['key']: entry for title, items in welcome_entries(self.app) for entry in items}
        self.assertIn('geda_pcb', entries)
        self.assertIn('fabrication', entries['geda_pcb']['text'].lower())
        self.app.worker_task.emit.reset_mock()
        with patch.object(QtWidgets.QFileDialog, 'getOpenFileName', return_value=(filename, '')):
            entries['geda_pcb']['run']()
        job = self.app.worker_task.emit.call_args.args[0]
        self.assertEqual(job['params'], [filename])
        with patch.object(self.io, 'pcbdoc_parsed') as signal:
            job['fcn'](*job['params'])
        self.assertEqual(signal.emit.call_args.args[1].source_kind, 'geda_pcb')


@pytest.mark.boards
@pytest.mark.parametrize('folder', [False, True])
def test_librepcb_menu_import_uses_the_shared_layer_dialog_and_warning_area(tmp_path, folder):
    from appGUI.WelcomeDialog import welcome_entries
    from tests.helpers_objects import pcb_import_stub, run_pcb_import
    from tests.test_librepcb_parser import (
        _board, _device, _hole, _new_uuid, _outline_rect, _package, _pad, _stroke_text, _write_project)

    smt = _pad(_new_uuid(), 'top', 'roundrect', 0.0, 0.0, 0.0, 12.0, 10.0)
    tht = _pad(_new_uuid(), 'top', 'roundrect', 10.0, 0.0, 0.0, 2.0, 2.0,
               holes=[_hole(_new_uuid(), 1.0)], radius=0.0)
    package = _package([smt, tht])
    device = _device('U1', package['uuid'])
    board = _board('Main',
                   devices=['(device %s (lib_device %s) (lib_footprint %s)'
                            ' (position 0 0) (rotation 0) (flip false))' %
                            (_new_uuid(), device['uuid'], package['footprint'])],
                   stroke_texts=[_stroke_text('top_legend')])
    root = _write_project(tmp_path, [board], devices=[device], packages=[package])
    font = root / 'resources' / 'fontobene'
    font.mkdir(parents=True)
    (font / 'newstroke.bene').write_text(
        'format=FontoBene\nformat_version=1.0.0\n---\n[0058]\n0,0;6,9\n6,0;0,9\n', encoding='utf-8')
    filename = str(root if folder else root / 'MyProject.lpp')
    prefix = root.name if folder else 'MyProject'

    app, io_handler, objects = pcb_import_stub()
    entries = {entry['key']: entry for _title, items in welcome_entries(app) for entry in items}
    assert 'librepcb' in entries
    seen = {}

    def choose(dialog):
        for box in dialog.findChildren(QtWidgets.QCheckBox):
            if 'top_legend' in box.text():
                box.setChecked(True)
        seen['checked'] = [box.text() for box in dialog.findChildren(QtWidgets.QCheckBox) if box.isChecked()]
        seen['warnings'] = [box.toPlainText() for box in dialog.findChildren(QtWidgets.QPlainTextEdit)]

    shown, parsed = run_pcb_import(app, io_handler, 'librepcb', filename, choose)
    assert shown
    assert parsed.source_kind == 'librepcb'
    assert parsed.pcb == 'Main'
    assert seen['warnings']
    assert 'no closed board outline' in seen['warnings'][0].lower()
    names = {name for _kind, name, _obj in objects}
    assert prefix + '_top_legend' in names
    assert unary_union(parsed.layers['top_legend']['solid_geometry']).area > 0
    assert prefix + '_top_cu' in names
    assert any(kind == 'excellon' and name.startswith(prefix + '_') for kind, name, _obj in objects)
    copper = next(obj for kind, name, obj in objects if name == prefix + '_top_cu')
    assert unary_union(copper.solid_geometry).area > 100.0
    app.file_opened.emit.assert_called_once_with('librepcb', filename)


@pytest.mark.boards
def test_librepcb_two_board_choice_keeps_the_request_and_cancel_makes_no_object(tmp_path):
    from tests.helpers_objects import pcb_import_stub, run_pcb_import
    from tests.test_librepcb_parser import _board, _outline_rect, _write_project

    (tmp_path / 'lp').mkdir()
    root = _write_project(tmp_path / 'lp',
                          [_board('First', polygons=[_outline_rect(0, 0, 10, 10)]),
                           _board('Second', polygons=[_outline_rect(0, 0, 20, 10)])])
    project = str(root / 'MyProject.lpp')
    app, io_handler, objects = pcb_import_stub()
    seen = []

    def choose(dialog):
        seen.extend(label.text() for label in dialog.findChildren(QtWidgets.QLabel))

    with patch.object(QtWidgets.QInputDialog, 'getItem', return_value=('Second', True)) as ask:
        shown, parsed = run_pcb_import(app, io_handler, 'librepcb', project, choose)
    assert shown
    assert ask.call_args.args[3] == ['First', 'Second']
    assert parsed.pcb == 'Second'
    assert 'PCB: Second' in seen
    assert [kind for kind, _name, _obj in objects] == ['gerber']
    board = objects[0][2]
    assert objects[0][1] == 'MyProject_brd_outlines'
    assert unary_union(board.solid_geometry).bounds[2] == pytest.approx(20.0, abs=0.01)
    app.file_opened.emit.assert_called_once_with('librepcb', project)

    app, io_handler, objects = pcb_import_stub()
    with patch.object(QtWidgets.QInputDialog, 'getItem', return_value=('Second', False)):
        run_pcb_import(app, io_handler, 'librepcb', project, lambda dialog: None)
    assert objects == []
    assert io_handler._pcb_request is None

    # Cancelling either the source choice or the folder picker starts no request.
    for source, accepted in [('Project folder', False), ('Project folder', True)]:
        app, io_handler, objects = pcb_import_stub()
        with patch.object(QtWidgets.QInputDialog, 'getItem', return_value=(source, accepted)), \
                patch.object(QtWidgets.QFileDialog, 'getExistingDirectory', return_value=''):
            io_handler.on_file_import_librepcb()
        assert objects == [] and io_handler._pcb_request is None
        app.worker_task.emit.assert_not_called()


@pytest.mark.boards
@pytest.mark.parametrize('units,scale', [('MM', 1.0), ('IN', 1 / 25.4)])
@pytest.mark.parametrize('archived', [False, True])
def test_real_librepcb_import_creates_all_copper_and_drills(tmp_path, units, scale, archived):
    import zipfile
    from tests.helpers_objects import pcb_import_stub, run_pcb_import
    from tests.test_librepcb_parser import real_project_path

    project = real_project_path()
    if archived:
        filename = tmp_path / 'Real.lppz'
        with zipfile.ZipFile(filename, 'w') as package:
            for path in project.parent.rglob('*'):
                if path.is_file():
                    package.write(path, path.relative_to(project.parent).as_posix())
    else:
        filename = project
    app, io_handler, objects = pcb_import_stub()
    app.app_units = units
    shown, parsed = run_pcb_import(app, io_handler, 'librepcb', str(filename), lambda dialog: None)
    assert shown and len(parsed.copper_layers) == 12
    for layer in parsed.copper_layers:
        obj = next(obj for kind, name, obj in objects if kind == 'gerber' and name.endswith('_' + layer))
        expected = unary_union(parsed.layers[layer]['solid_geometry'])
        assert unary_union(obj.solid_geometry).area == pytest.approx(expected.area * scale ** 2)
    outline = next(obj for kind, name, obj in objects if name.endswith('_brd_outlines'))
    assert unary_union(outline.solid_geometry).bounds[2] == pytest.approx(60 * scale, abs=0.01)
    holes = [point for kind, _name, obj in objects if kind == 'excellon'
             for tool in obj.tools.values() for point in tool['drills']]
    assert any(point.distance(Point(12.7 * scale, 1.905 * scale)) < 1e-6 for point in holes)


@pytest.mark.boards
def test_librepcb_missing_neighbours_creates_no_objects(tmp_path):
    from tests.helpers_objects import pcb_import_stub

    project = tmp_path / 'Missing.lpp'
    project.write_text('', encoding='utf-8')
    app, io_handler, objects = pcb_import_stub()
    io_handler.on_file_import_librepcb(str(project))
    job = app.worker_task.emit.call_args.args[0]
    assert job['fcn'](*job['params']) == 'fail'
    QtWidgets.QApplication.processEvents()
    assert not objects
    assert any('boards/boards.lp' in str(call) and '.lpp' in str(call)
               for call in app.inform.emit.call_args_list)
    assert io_handler._pcb_request is None
