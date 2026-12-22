import os
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PyQt6 import QtCore, QtWidgets
from shapely.affinity import translate
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from appHandlers.appIO import appIO

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


class _Signals(QtCore.QObject):
    cleanup = QtCore.pyqtSignal()


class TestPcbDocImport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.app = SimpleNamespace(log=Mock(), inform=Mock(), splash=None, worker_task=Mock(),
                                   options={}, app_units='MM', new_project_signal=Mock(),
                                   abort_flag=False, app_obj=Mock(), plot_all=Mock(), file_opened=Mock(),
                                   cleanup=Mock())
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
        with self.subTest('a Stop between 2 boards is kept, although the flag is cleared when the board ends'):
            self._import_proteus_projects(stop=True)

    def _import_proteus_projects(self, names=('Main', 'Power'), members=None, expected=None, stop=False):
        from test_projects_manager import make_manager, FakeCollection
        from PyQt6.QtGui import QStandardItemModel

        app, projects = make_manager()
        app.projects = projects
        original = projects.active
        original.collection.objects.append('existing')
        app.app_units = 'MM'
        app.abort_flag = False
        signals = _Signals()
        app.cleanup = signals.cleanup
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
                if stop:
                    app.cleanup.emit()
                    io._advance_proteus_import()
                    self.assertEqual((len(projects.contexts), worker_jobs), (2, []))
                    return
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
