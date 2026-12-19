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


@pytest.mark.parametrize('operation,area', [
    ('union', 6), ('difference', 2), ('intersection', 2), ('xor', 4), ('clip', 2)])
def test_boolean_outputs_preserve_sources_and_undo(geometry_client, operation, area):
    from appMCP.GeometryOps import dispatch

    client = geometry_client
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


@pytest.mark.parametrize('operation,options,expected', [
    ('buffer', dict(distance=1 / 25.4), box(-1, -1, 3, 3).bounds),
    ('simplify', dict(tolerance=0.01), box(0, 0, 2, 2).bounds),
    ('repair', {}, box(0, 0, 2, 2).bounds),
    ('hull', {}, box(0, 0, 2, 2).bounds),
    ('bounding_box', {}, box(0, 0, 2, 2).bounds),
    ('boundaries', {}, box(0, 0, 2, 2).bounds)])
def test_geometry_processing_in_request_units(geometry_client, operation, options, expected):
    from appMCP.GeometryOps import dispatch

    client = geometry_client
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
