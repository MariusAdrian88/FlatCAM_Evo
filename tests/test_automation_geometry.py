from types import SimpleNamespace

import pytest
from shapely.geometry import Polygon, box, mapping
from shapely.ops import unary_union

from test_automation import _pump_until, real_app


@pytest.fixture
def geometry_client(real_app, monkeypatch):
    import appHandlers.appHistory as history

    monkeypatch.setattr(history, 'RECORD_IN_HEADLESS', True)
    app = real_app
    assert _pump_until(lambda: not app.projects.is_busy())
    app.call_source = 'app'
    app.collection.delete_all()
    app.history.clear()
    permissions = dict(inspect=True, create=True, modify=True, delete_object=True)

    def require(category):
        if not permissions.get(category):
            raise PermissionError(category)

    def targets(args):
        return [app.collection.get_by_name(n) for n in args['names']]

    client = SimpleNamespace(app=app, runner=SimpleNamespace(session=None), require=require,
                             targets=targets, permissions=permissions)
    yield client
    assert _pump_until(lambda: not app.projects.is_busy())
    app.collection.delete_all()
    app.history.clear()


def create(client, name, geometry):
    from appMCP.GeometryOps import dispatch

    result = dispatch(client, 'flatcam_create_spatial_object',
                      dict(name=name, kind='geometry', units='mm', shapes=[mapping(geometry)]))
    assert result['status'] == 'ok', result
    return client.app.collection.get_by_name(name)


def reset_client(client):
    assert _pump_until(lambda: not client.app.projects.is_busy())
    client.app.collection.delete_all()
    client.app.history.clear()


def test_boolean_outputs_preserve_sources_and_undo(geometry_client, subtests):
    from appMCP.GeometryOps import dispatch

    client = geometry_client
    for operation, area in [('union', 6), ('difference', 2), ('intersection', 2), ('xor', 4), ('clip', 2)]:
        with subtests.test(operation):
            reset_client(client)
            first = create(client, 'first', box(0, 0, 2, 2))
            second = create(client, 'second', box(1, 0, 3, 2))
            source = first.source_file
            result = dispatch(client, 'flatcam_geometry_operation',
                              dict(names=['first', 'second'], operation=operation, outname='result', units='mm'))
            assert result['status'] == 'ok', result
            output = client.app.collection.get_by_name('result')
            assert unary_union(output.solid_geometry).area == pytest.approx(area)
            assert unary_union(first.solid_geometry).equals(box(0, 0, 2, 2))
            assert first.source_file == source and second in client.app.collection.get_list()
            assert client.app.history.undo(), client.app.history.blocked_reason()
            assert client.app.collection.get_by_name('result') is None
            assert client.app.history.redo()
            assert unary_union(client.app.collection.get_by_name('result').solid_geometry).area == pytest.approx(area)


def test_creation_units_drills_conversion_and_safe_properties(geometry_client):
    from appMCP.GeometryOps import dispatch

    client = geometry_client
    result = dispatch(client, 'flatcam_create_spatial_object', dict(
        name='holes', kind='excellon', units='in',
        tools=[dict(diameter=0.1, drills=[[1, 2]], slots=[[[0, 0], [1, 0]]])]))
    assert result['status'] == 'ok', result
    holes = client.app.collection.get_by_name('holes')
    assert holes.tools[1]['tooldia'] == pytest.approx(2.54)
    assert holes.tools[1]['drills'][0].x == pytest.approx(25.4)
    assert holes.source_file and holes.solid_geometry
    result = dispatch(client, 'flatcam_convert_objects',
                      dict(names=['holes'], kind='geometry', outname='converted'))
    assert result['status'] == 'ok', result
    converted = client.app.collection.get_by_name('converted')
    assert unary_union(converted.solid_geometry).equals(unary_union(holes.solid_geometry))
    old = converted.fill_color
    result = dispatch(client, 'flatcam_set_object_properties',
                      dict(names=['converted'], properties=dict(color='#123456', opacity=0.5)))
    assert result['status'] == 'ok', result
    assert converted.fill_color == '#12345680'
    assert _pump_until(lambda: not client.app.projects.is_busy())
    assert client.app.history.undo(), client.app.history.blocked_reason()
    assert client.app.collection.get_by_name('converted').fill_color == old
    result = dispatch(client, 'flatcam_set_object_properties',
                      dict(names=['converted'], properties=dict(tools_mill_cutz=-99)))
    assert result['status'] == 'error'


def test_invalid_requests_do_not_create_or_modify(geometry_client):
    from appMCP.GeometryOps import dispatch

    client = geometry_client
    obj = create(client, 'source', box(0, 0, 2, 2))
    before = len(client.app.history.undo_stack)
    for fields in [dict(operation='buffer', distance=float('nan')),
                   dict(operation='simplify', tolerance=-1),
                   dict(operation='union', outname='source')]:
        args = dict(names=['source'], outname='bad', units='mm')
        args.update(fields)
        assert dispatch(client, 'flatcam_geometry_operation', args)['status'] == 'error'
    client.permissions['create'] = False
    assert dispatch(client, 'flatcam_geometry_operation', dict(
        names=['source'], operation='hull', outname='denied', units='mm'))['code'] == 'permission_denied'
    assert client.app.collection.get_list() == [obj]
    assert len(client.app.history.undo_stack) == before


def test_geometry_processing_in_request_units(geometry_client, subtests):
    from appMCP.GeometryOps import dispatch

    client = geometry_client
    cases = [
        ('buffer', dict(distance=1 / 25.4), box(-1, -1, 3, 3).bounds),
        ('simplify', dict(tolerance=0.01), box(0, 0, 2, 2).bounds),
        ('repair', {}, box(0, 0, 2, 2).bounds),
        ('hull', {}, box(0, 0, 2, 2).bounds),
        ('bounding_box', {}, box(0, 0, 2, 2).bounds),
        ('boundaries', {}, box(0, 0, 2, 2).bounds)]
    for operation, options, expected in cases:
        with subtests.test(operation):
            reset_client(client)
            create(client, 'source', box(0, 0, 2, 2))
            result = dispatch(client, 'flatcam_geometry_operation', dict(
                names=['source'], operation=operation, outname='processed', units='in', **options))
            assert result['status'] == 'ok', result
            geometry = unary_union(client.app.collection.get_by_name('processed').solid_geometry)
            assert geometry.bounds == pytest.approx(expected)
            if operation == 'boundaries':
                assert geometry.area == 0 and geometry.length == pytest.approx(8)


@pytest.mark.parametrize('kind', ['geometry', 'gerber', 'excellon'])
def test_native_merge_split_and_empty_creation(geometry_client, kind):
    from appMCP.GeometryOps import dispatch

    client = geometry_client
    for name in ('a', 'b'):
        values = dict(tools=[dict(diameter=1, drills=[[0 if name == 'a' else 3, 0]])]) if kind == 'excellon' else dict(
            shapes=[mapping(box(0 if name == 'a' else 3, 0, 1 if name == 'a' else 4, 1))])
        result = dispatch(client, 'flatcam_create_spatial_object',
                          dict(name=name, kind=kind, units='mm', **values))
        assert result['status'] == 'ok', result
    first = client.app.collection.get_by_name('a')
    second = client.app.collection.get_by_name('b')
    expected = unary_union(first.solid_geometry + second.solid_geometry)
    result = dispatch(client, 'flatcam_merge_objects', dict(names=['a', 'b'], outname='merged'))
    assert result['status'] == 'ok', result
    merged = client.app.collection.get_by_name('merged')
    assert unary_union(merged.solid_geometry).equals(expected)
    result = dispatch(client, 'flatcam_split_objects', dict(names=['merged'], outname='part'))
    assert result['status'] == 'ok', result
    assert len(result['created']) == 2
    assert unary_union([g for n in result['created'] for g in
                        client.app.collection.get_by_name(n).solid_geometry]).equals(expected)
    assert dispatch(client, 'flatcam_create_spatial_object',
                    dict(name='empty', kind=kind, units='mm'))['status'] == 'ok'


def test_confirmed_deletion_rechecks_permission_and_undo(geometry_client, monkeypatch):
    from appMCP.GeometryOps import dispatch
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    client = geometry_client
    app = client.app
    tool = ToolAutomation(app)
    monkeypatch.setattr(app, 'automation_tool', tool, raising=False)
    monkeypatch.setitem(tool.runner.permissions, 'delete_object', True)
    create(client, 'victim', box(0, 0, 1, 1))
    monkeypatch.setattr(tool, '_confirm_dialog', lambda text: False)
    result = dispatch(client, 'flatcam_delete_objects', dict(names=['victim']))
    assert result['status'] == 'error' and app.collection.get_by_name('victim') is not None

    def revoke(text):
        tool.runner.permissions['delete_object'] = False
        return True

    monkeypatch.setattr(tool, '_confirm_dialog', revoke)
    result = dispatch(client, 'flatcam_delete_objects', dict(names=['victim']))
    assert result['status'] == 'error' and app.collection.get_by_name('victim') is not None
    tool.runner.permissions['delete_object'] = True
    monkeypatch.setattr(tool, '_confirm_dialog', lambda text: True)
    result = dispatch(client, 'flatcam_delete_objects', dict(names=['victim']))
    assert result['status'] == 'ok' and app.collection.get_by_name('victim') is None
    assert app.history.undo()
    assert unary_union(app.collection.get_by_name('victim').solid_geometry).area == pytest.approx(1)


def test_repair_imported_invalid_geometry_and_gerber_region_conversion(geometry_client):
    from appMCP.GeometryOps import dispatch

    client = geometry_client
    obj = create(client, 'imported', box(0, 0, 1, 1))
    invalid = Polygon([(0, 0), (2, 2), (0, 2), (2, 0), (0, 0)])
    obj.tools[1]['solid_geometry'] = [invalid]
    source = obj.source_file
    result = dispatch(client, 'flatcam_geometry_operation', dict(
        names=['imported'], operation='repair', outname='repaired', units='mm'))
    assert result['status'] == 'ok', result
    repaired = client.app.collection.get_by_name('repaired')
    assert all(g.is_valid for g in repaired.solid_geometry)
    assert unary_union(repaired.solid_geometry).area == pytest.approx(2)
    assert obj.solid_geometry[0].wkb == invalid.wkb and obj.source_file == source
    result = dispatch(client, 'flatcam_convert_objects', dict(
        names=['repaired'], kind='gerber', outname='regions'))
    assert result['status'] == 'ok', result
    gerber = client.app.collection.get_by_name('regions')
    assert unary_union(gerber.solid_geometry).equals(unary_union(repaired.solid_geometry))
    from appParsers.ParseGerber import Gerber

    parsed = Gerber(client.app)
    assert parsed.parse_lines(gerber.source_file.splitlines()) != 'fail'
    parsed.convert_units(client.app.app_units)
    assert unary_union(parsed.solid_geometry).symmetric_difference(
        unary_union(repaired.solid_geometry)).area < 0.01


def test_object_details_order_vertices_layers_and_display_undo(geometry_client):
    from appMCP.ObjectDetails import dispatch

    client = geometry_client
    first = create(client, 'first', box(0, 0, 2, 2))
    second = create(client, 'second', box(3, 0, 4, 1))
    second.record_source(first)
    result = dispatch(client, 'flatcam_object_get_details', dict(names=['second', 'first']))
    assert result['status'] == 'ok', result
    assert [row['name'] for row in result['items']] == ['second', 'first']
    row = result['items'][0]
    assert row['source']['name'] == 'first' and row['source']['available']
    assert row['vertices'] == 5
    assert row['dxf_layers'][0]['name'] == 'second'
    assert row['dxf_layers'][0]['vertices'] == 5
    before = first.obj_options['multicolored']
    result = dispatch(client, 'flatcam_object_set_display', dict(
        names=['first'], options=dict(multicolored=not before)))
    assert result['status'] == 'ok', result
    assert first.obj_options['multicolored'] is not before
    assert client.app.history.undo()
    restored = client.app.collection.get_by_name('first')
    assert restored.obj_options['multicolored'] is before
    from appMCP.GeometryOps import dispatch as geometry_dispatch

    assert geometry_dispatch(client, 'flatcam_convert_objects', dict(
        names=['first'], kind='gerber', outname='regions'))['status'] == 'ok'
    assert dispatch(client, 'flatcam_object_set_display', dict(
        names=['regions'], options=dict(solid=False, follow=True, outline_color='#12345678')))['status'] == 'ok'
    regions = client.app.collection.get_by_name('regions')
    assert regions.outline_color == '#12345678' and not regions.obj_options['solid']
    assert regions.obj_options['follow']


def test_object_regeneration_and_display_validation(geometry_client):
    from appMCP.ObjectDetails import dispatch

    client = geometry_client
    obj = create(client, 'source', box(0, 0, 1, 1))
    obj.source_file = 'stale'
    result = dispatch(client, 'flatcam_object_regenerate_source', dict(names=['source']))
    assert result['status'] == 'ok' and obj.source_file != 'stale'
    before = obj.outline_color
    with pytest.raises(ValueError):
        dispatch(client, 'flatcam_object_set_display', dict(
            names=['source'], options=dict(outline_color='#ffffff', solid=True)))
    assert obj.outline_color == before
    client.permissions['modify'] = False
    with pytest.raises(PermissionError):
        dispatch(client, 'flatcam_object_regenerate_source', dict(names=['source']))


def test_object_tool_selection_visibility_and_marks(geometry_client):
    from copy import deepcopy
    from appGUI.ObjectUI import GeometryObjectUI, GerberObjectUI
    from appMCP.GeometryOps import dispatch as geometry_dispatch
    from appMCP.ObjectDetails import dispatch

    client = geometry_client
    obj = create(client, 'paths', box(0, 0, 1, 1))
    obj.tools[2] = deepcopy(obj.tools[1])
    obj.tools[2]['solid_geometry'] = [box(3, 0, 4, 1)]
    obj.set_ui(GeometryObjectUI(client.app))
    obj.build_ui()
    assert dispatch(client, 'flatcam_object_select_tools', dict(
        names=['paths'], tool_ids=['2']))['status'] == 'ok'
    row = dispatch(client, 'flatcam_object_get_details', dict(names=['paths']))['items'][0]
    assert row['selected_tools'] == ['2']
    assert dispatch(client, 'flatcam_object_set_tool_visibility', dict(
        names=['paths'], selected_tools=True, visible=False))['status'] == 'ok'
    row = dispatch(client, 'flatcam_object_get_details', dict(names=['paths']))['items'][0]
    assert row['tool_visibility'] == {'1': True, '2': False}
    with pytest.raises(ValueError):
        dispatch(client, 'flatcam_object_set_tool_visibility', dict(
            names=['paths'], tool_ids=['999'], visible=True))
    assert geometry_dispatch(client, 'flatcam_convert_objects', dict(
        names=['paths'], kind='gerber', outname='regions'))['status'] == 'ok'
    gerber = client.app.collection.get_by_name('regions')
    gerber.set_ui(GerberObjectUI(client.app))
    gerber.build_ui()
    assert dispatch(client, 'flatcam_object_set_aperture_table', dict(
        names=['regions'], visible=True))['status'] == 'ok'
    tid = str(next(iter(gerber.tools)))
    assert dispatch(client, 'flatcam_object_mark_apertures', dict(
        names=['regions'], tool_ids=[tid], marked=True))['status'] == 'ok'
    row = dispatch(client, 'flatcam_object_get_details', dict(names=['regions']))['items'][0]
    assert row['marked_apertures'] == [tid]
    assert dispatch(client, 'flatcam_object_select_tools', dict(
        names=['regions'], tool_ids=[tid]))['status'] == 'ok'
    assert dispatch(client, 'flatcam_object_mark_apertures', dict(
        names=['regions'], selected_tools=True, marked=False))['status'] == 'ok'
    assert not any(gerber.marked_rows)
    assert dispatch(client, 'flatcam_object_mark_apertures', dict(
        names=['regions'], selected_tools=True, marked=True))['status'] == 'ok'
    assert dispatch(client, 'flatcam_object_set_aperture_table', dict(
        names=['regions'], visible=False))['status'] == 'ok'
    row = dispatch(client, 'flatcam_object_get_details', dict(names=['regions']))['items'][0]
    assert row['marked_apertures'] == []


def test_object_ordering_uses_requested_order_and_rejects_cross_category(geometry_client):
    from appMCP.ObjectDetails import dispatch
    from appMCP.GeometryOps import dispatch as geometry_dispatch

    client = geometry_client
    for name in ('a', 'b', 'c', 'd'):
        create(client, name, box(0, 0, 1, 1))
    result = dispatch(client, 'flatcam_object_reorder', dict(names=['d', 'b'], position=0))
    assert result['status'] == 'ok', result
    assert result['order'] == ['d', 'b', 'a', 'c']
    assert [o.obj_options['name'] for o in client.app.collection.get_list()] == result['order']
    assert geometry_dispatch(client, 'flatcam_convert_objects', dict(
        names=['a'], kind='gerber', outname='regions'))['status'] == 'ok'
    with pytest.raises(ValueError):
        dispatch(client, 'flatcam_object_reorder', dict(names=['a', 'regions'], position=0))


def test_cnc_exact_tool_paths_with_equal_diameters_and_annotations(geometry_client, monkeypatch):
    from shapely.geometry import LineString
    from appGUI.ObjectUI import CNCObjectUI
    from appMCP.ObjectDetails import dispatch

    client = geometry_client

    def initialize(obj, app):
        obj.obj_options['type'] = 'Excellon'
        obj.tools = {tid: dict(tooldia=1, data={}, gcode_parsed=[
            dict(geom=LineString(box(x, 0, x + 1, 1).exterior.coords), kind=['C', 'F'])])
                     for tid, x in [(1, 0), (2, 10)]}
        obj.used_tools = [1, 2]

    job = client.app.app_obj.new_object('cncjob', 'job', initialize, plot=False, autoselected=False)
    job.set_ui(CNCObjectUI(client.app))
    job.build_ui()
    job.ui.cncplot_method_combo.set_value('all')
    rendered = []
    monkeypatch.setattr(job, 'add_shapes_batch', lambda batch, **kwargs: rendered.extend(
        item['shape'] for item in batch))
    result = dispatch(client, 'flatcam_object_set_tool_visibility', dict(
        names=['job'], tool_ids=['1'], visible=False))
    assert result['status'] == 'ok', result
    assert rendered and unary_union(rendered).equals(box(10, 0, 11, 1))
    job.annotations_dict = {1: dict(pos=[(10, 0)], text=['1'])}
    monkeypatch.setattr(job, 'text_col', SimpleNamespace(visible=True))
    assert dispatch(client, 'flatcam_object_set_annotations', dict(
        names=['job'], visible=True))['status'] == 'ok'
    assert job.ui.annotation_cb.isChecked()
    assert dispatch(client, 'flatcam_object_set_annotations', dict(
        names=['job'], visible=False))['status'] == 'ok'
    assert not job.ui.annotation_cb.isChecked() and job.text_col.visible is False
    row = dispatch(client, 'flatcam_object_get_details', dict(names=['job']))['items'][0]
    assert row['display']['annotation_enabled'] is False
    assert row['display']['annotation_visible'] is False
    assert row['vertices'] == 10
    assert [layer['name'] for layer in row['dxf_layers']] == ['job_T1_cut', 'job_T2_cut']
    job.gcode_imported = True
    job.snippets_enabled = False
    job.tools[1]['gcode'] = 'G1 X1\n'
    job.tools[2]['gcode'] = 'G1 X2\n'
    job.source_file = 'stale'
    assert dispatch(client, 'flatcam_object_regenerate_source', dict(names=['job']))['status'] == 'ok'
    assert job.source_file == 'G1 X1\nG1 X2\n'
    monkeypatch.setattr(client.app.object_ops, 'sender_job_uses', lambda objects: True)
    with pytest.raises(ValueError):
        dispatch(client, 'flatcam_object_regenerate_source', dict(names=['job']))


def test_geometry_native_defaults_shared_tools_and_record_source(geometry_client):
    from copy import deepcopy
    from appMCP.ObjectDetails import dispatch

    client = geometry_client
    source = create(client, 'source', box(0, 0, 1, 1))
    child = create(client, 'child', box(2, 0, 3, 1))
    child.tools[2] = deepcopy(child.tools[1])
    child.tools[3] = deepcopy(child.tools[1])
    child.tools[3]['solid_geometry'] = [box(4, 0, 5, 1)]
    row = dispatch(client, 'flatcam_object_get_geometry_tools', dict(names=['child']))['items'][0]
    assert row['default_tool']['tooldia'] == child.default_tool()['tooldia']
    assert row['default_tool']['solid_geometry'] == []
    assert row['shared_tools'] == {'1': ['1', '2'], '2': ['1', '2'], '3': ['3']}
    assert dispatch(client, 'flatcam_object_record_source', dict(
        names=['child'], source_name='source'))['status'] == 'ok'
    assert child.get_source_object() is source
    with pytest.raises(ValueError):
        dispatch(client, 'flatcam_object_record_source', dict(names=['source'], source_name='child'))
    assert dispatch(client, 'flatcam_object_record_source', dict(
        names=['child'], source_name=None))['status'] == 'ok'
    assert child.get_source_object() is None
    assert client.app.history.undo()
    assert client.app.collection.get_by_name('child').get_source_object() is source


def test_excellon_native_tool_color_autoload_and_default_color(geometry_client, monkeypatch):
    from appMCP.GeometryOps import dispatch as geometry_dispatch
    from appMCP.ObjectDetails import dispatch

    client = geometry_client
    assert geometry_dispatch(client, 'flatcam_create_spatial_object', dict(
        name='holes', kind='excellon', units='mm',
        tools=[dict(diameter=1, drills=[[0, 0]])]))['status'] == 'ok'
    obj = client.app.collection.get_by_name('holes')
    monkeypatch.setattr(obj, 'add_shapes_batch', lambda batch, **kwargs: list(range(len(batch))))
    old = obj.tools[1].get('multicolor')

    def swatch_style():
        return obj.ui.tools_table.cellWidget(0, 4).layout().itemAt(0).widget().styleSheet()

    old_swatch = swatch_style()
    assert dispatch(client, 'flatcam_object_set_tool_color', dict(
        names=['holes'], tool_ids=['1'], color='#12345678'))['status'] == 'ok'
    assert obj.tools[1]['multicolor'] == pytest.approx(tuple(v / 255 for v in (18, 52, 86, 120)))
    row = dispatch(client, 'flatcam_object_get_details', dict(names=['holes']))['items'][0]
    assert row['tool_colors'] == {'1': '#12345678'}
    new_swatch = swatch_style()
    assert new_swatch != old_swatch
    assert client.app.history.undo()
    obj = client.app.collection.get_by_name('holes')
    assert obj.tools[1].get('multicolor') == old
    assert swatch_style() == old_swatch
    assert client.app.history.redo()
    assert swatch_style() == new_swatch
    monkeypatch.setitem(client.app.options, 'excellon_autoload_db', False)
    with pytest.raises(PermissionError):
        dispatch(client, 'flatcam_excellon_set_autoload_db', dict(names=['holes'], enabled=True))
    client.permissions['settings'] = True
    assert dispatch(client, 'flatcam_excellon_set_autoload_db', dict(
        names=['holes'], enabled=True))['status'] == 'ok'
    assert client.app.options['excellon_autoload_db'] is True
    obj.fill_color, obj.outline_color = '#12345678', '#23456789'
    assert dispatch(client, 'flatcam_object_restore_default_colors', dict(names=['holes']))['status'] == 'ok'
    assert obj.fill_color == obj._app_option('excellon_plot_fill')
    assert obj.outline_color == obj._app_option('excellon_plot_line')
    assert client.app.history.undo()
    obj = client.app.collection.get_by_name('holes')
    assert (obj.fill_color, obj.outline_color) == ('#12345678', '#23456789')
