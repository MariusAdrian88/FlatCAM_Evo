"""Object provenance, stored geometry details and safe display options."""

import json
import re
from contextlib import nullcontext

from PyQt6 import QtCore, QtGui
from shapely import get_num_coordinates

from appHandlers.appHistory import SnapshotStep, history_of, object_state, states_equal
from appMCP.Inspection import _page, _parts
from appMCP.ProjectObjects import NAMES, SPATIAL
from appObjects.ObjectDispatch import dispatch_attr


TOOLS = {}
PERMISSIONS = {}


def _tool(name, permission, description, **fields):
    key = 'flatcam_' + name
    TOOLS[key] = dict(name=key, description=description + ' Supply names or selected:true.',
                     inputSchema=dict(type='object', properties=dict(
                         names=NAMES, selected=dict(type='boolean'), **fields),
                         required=list(fields), additionalProperties=False))
    PERMISSIONS[key] = permission


_tool('object_get_details', 'inspect',
      'Stored vertex counts (including closing ring coordinates), source-object provenance, '
      'selected tool IDs, DXF layer metadata, colors and display state. '
      'No geometry or source text is returned. Selection is unavailable until an object UI exists.')
TOOLS['flatcam_object_get_details']['inputSchema']['properties'].update(
    limit=dict(type='integer', minimum=1, maximum=100), offset=dict(type='integer', minimum=0))
_tool('object_regenerate_source', 'modify',
      'Regenerate source text in memory from spatial geometry or CNC G-code, with undo; writes no disk files. '
      'CNC regeneration replaces edited source with the generated G-code and refuses active sender jobs.')
_tool('object_set_display', 'modify',
      'Set supported solid/multicolored flags, Gerber follow-mode, and Gerber/Excellon outline color '
      '(#RRGGBB or #RRGGBBAA), with undo. '
      'Use set_object_properties for fill color, opacity or visibility.',
      options=dict(type='object', minProperties=1, additionalProperties=False, properties=dict(
          solid=dict(type='boolean'), multicolored=dict(type='boolean'), follow=dict(type='boolean'),
          outline_color=dict(type='string', pattern='^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$'))))
IDS = dict(type='array', items=dict(type='string', minLength=1), uniqueItems=True, maxItems=1000)
_tool('object_select_tools', 'modify',
      'Replace tool/aperture row selection by exact stored IDs. Empty IDs clear selection. '
      'Requires an initialized object tool table; does not change project selection or geometry.',
      tool_ids=IDS)
_tool('object_set_tool_visibility', 'modify',
      'Set selected tool plot checkboxes to an explicit visible value through the native plot handler. '
      'Supply tool_ids or selected_tools:true. Geometry, Excellon and CNC jobs only. '
      'This is temporary view state, reset by a full plot; not an undo step.',
      visible=dict(type='boolean'), tool_ids=IDS, selected_tools=dict(type='boolean'))
_tool('object_mark_apertures', 'modify',
      'Explicitly mark/unmark Gerber apertures using native aperture plotting. '
      'Supply tool_ids or selected_tools:true. The normal Gerber union plot is unchanged. '
      'Marks are temporary view state, not an undo step.',
      marked=dict(type='boolean'), tool_ids=IDS, selected_tools=dict(type='boolean'))
for _name, _required in [('object_set_tool_visibility', ['visible']), ('object_mark_apertures', ['marked'])]:
    TOOLS['flatcam_' + _name]['inputSchema']['required'] = _required
_tool('object_set_annotations', 'modify',
      'Set CNC-job annotation visibility explicitly, including its backing checkbox. '
      'Requires initialized CNC UI. Temporary view state, not an undo step.',
      visible=dict(type='boolean'))
_tool('object_set_aperture_table', 'modify',
      'Explicitly show/hide the Gerber aperture table using native backing state. '
      'Showing initializes aperture rows for selection/marking; hiding clears marks. Not undoable.',
      visible=dict(type='boolean'))
_tool('object_reorder', 'modify',
      'Move targets in supplied order within their existing project category. Position is a zero-based '
      'insertion position among the remaining objects of that category. Uses native model moves '
      'and Gerber row colors. Like native drag reorder, this is not undoable.',
      position=dict(type='integer', minimum=0))
_tool('object_get_geometry_tools', 'inspect',
      'Read native default_tool() milling defaults without creating a tool, and shared_tools() IDs '
      'for every stored Geometry tool. Equal stored shapes, not electrical or machining equivalence.')
_tool('object_record_source', 'modify',
      'Record Geometry provenance using native record_source(), or clear it with source_name:null. '
      'Does not regenerate geometry. Sources must be Gerber/Geometry for durable native identity. '
      'Cycles are refused. Undoable.',
      source_name=dict(type=['string', 'null'], minLength=1))
_tool('excellon_set_autoload_db', 'settings',
      'Set native global Excellon tool-database autoload for subsequent imports. '
      'Requires Excellon targets. Changes runtime options only; does not load a database now or save Preferences.',
      enabled=dict(type='boolean'))
_tool('object_set_tool_color', 'modify',
      'Set individual Excellon tool colors by native RGBA storage and swatches, without a color dialog. '
      'Supply tool_ids or selected_tools:true. Preserves existing multicolored mode. Undoable.',
      color=dict(type='string', pattern='^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$'),
      tool_ids=IDS, selected_tools=dict(type='boolean'))
TOOLS['flatcam_object_set_tool_color']['inputSchema']['required'] = ['color']
_tool('object_restore_default_colors', 'modify',
      'Restore base object fill/outline from native default-color option keys. '
      'Does not disable multicolored mode, discard individual tool colors, or change global color preferences. '
      'Undoable.')


def _vertices(geometry):
    return sum(int(get_num_coordinates(part)) for part in _parts(geometry))


def _tool_table(obj):
    ui = getattr(obj, 'ui', None)
    if ui is None:
        return None, None, None
    spec = dict(gerber=('apertures_table', 1, 5), geometry=('geo_tools_table', 5, 6),
                excellon=('tools_table', 0, 5)).get(obj.kind)
    if obj.kind == 'cncjob':
        spec = ('exc_cnc_tools_table', 4, 6) if obj.obj_options.get('type', '').lower() == 'excellon' else (
            'cnc_tools_table', 5, 6)
    if spec is None:
        return None, None, None
    return getattr(ui, spec[0], None), spec[1], spec[2]


def _tool_rows(obj):
    table, column, check_column = _tool_table(obj)
    if table is None:
        return {}
    ids = {str(key) for key in getattr(obj, 'tools', {})}
    return {table.item(row, column).text(): (row, table.cellWidget(row, check_column))
            for row in range(table.rowCount()) if table.item(row, column) is not None
            and table.item(row, column).text() in ids}


def _selected_tools(obj):
    table, column, _ = _tool_table(obj)
    if table is None:
        return None
    ids = _tool_rows(obj)
    rows = sorted({item.row() for item in table.selectedItems()})
    return [table.item(row, column).text() for row in rows if table.item(row, column) is not None
            and table.item(row, column).text() in ids]


def _details(obj):
    source = obj.get_source_object() if obj.kind == 'geometry' else None
    source_name = (source.obj_options['name'] if source is not None else
                   obj.obj_options.get('source_name', ''))
    layers = []
    if obj.kind in (*SPATIAL, 'cncjob'):
        for layer in obj.dxf_layers():
            layers.append(dict(name=layer['name'], color=layer.get('color'),
                               lineweight=layer.get('lineweight'), vertices=_vertices(layer['geometry'])))
    vertices = None
    if obj.kind in SPATIAL:
        vertices = _vertices(obj.solid_geometry)
    elif obj.kind == 'cncjob':
        parsed = [tool['gcode_parsed'] for tool in obj.tools.values() if tool.get('gcode_parsed')]
        parsed = parsed or [obj.gcode_parsed or []]
        vertices = _vertices([item.get('geom') for source in parsed for item in source])
    annotation = getattr(getattr(obj, 'ui', None), 'annotation_cb', None) if obj.kind == 'cncjob' else None
    annotation_visibility = [getattr(getattr(obj, key, None), 'visible', None)
                             for key in ('annotation', 'text_col')]
    annotation_visible = None
    if obj.kind == 'cncjob':
        if any(value is False for value in annotation_visibility) or not obj.obj_options.get('plot'):
            annotation_visible = False
        elif all(value is True for value in annotation_visibility):
            annotation_visible = True
    return dict(name=obj.obj_options['name'], kind=obj.kind,
                source=dict(name=source_name, available=source is not None,
                            kind=source.kind if source is not None else None),
                vertices=vertices,
                selected_tools=_selected_tools(obj), dxf_layers=layers,
                tool_colors={str(tid): '#' + ''.join('%02X' % round(float(v) * 255) for v in tool['multicolor'])
                             for tid, tool in getattr(obj, 'tools', {}).items()
                             if obj.kind == 'excellon' and obj._valid_tool_color(tool.get('multicolor'))},
                tool_visibility={tid: bool(cb.isChecked()) for tid, (row, cb) in _tool_rows(obj).items()
                                 if cb is not None} if obj.kind != 'gerber' else {},
                marked_apertures=[tid for tid, (row, cb) in _tool_rows(obj).items()
                                  if obj.kind == 'gerber' and cb is not None and cb.isChecked()],
                display=dict(solid=obj.obj_options.get('solid'),
                              multicolored=obj.obj_options.get('multicolored'),
                              follow=obj.obj_options.get('follow'),
                              fill_color=getattr(obj, 'fill_color', None),
                              outline_color=getattr(obj, 'outline_color', None),
                              marked_rows=list(getattr(obj, 'marked_rows', [])),
                              annotation_enabled=bool(annotation.isChecked()) if annotation is not None else None,
                              annotation_visible=annotation_visible))


def _ids(obj, args):
    if 'selected_tools' in args and args['selected_tools'] is not True:
        raise ValueError('selected_tools must be true when supplied.')
    if ('tool_ids' in args) == ('selected_tools' in args):
        raise ValueError('Supply tool_ids or selected_tools:true, not both.')
    ids = args['tool_ids'] if 'tool_ids' in args else _selected_tools(obj)
    if not isinstance(ids, list) or len(ids) > 1000 or any(
            not isinstance(tid, str) or not tid for tid in ids) or len(set(ids)) != len(ids):
        raise ValueError('Expected unique string tool IDs.')
    known = {str(key) for key in getattr(obj, 'tools', {})}
    if set(ids) - known:
        raise ValueError('Unknown tool ID.')
    return ids


def _set_checked(widget, checked):
    blocker = QtCore.QSignalBlocker(widget)
    widget.setChecked(checked)
    del blocker


def _view_controls(client, name, args, objects):
    selection = name == 'flatcam_object_select_tools'
    marking = name == 'flatcam_object_mark_apertures'
    annotations = name == 'flatcam_object_set_annotations'
    aperture_table = name == 'flatcam_object_set_aperture_table'
    flag = args.get('marked' if marking else 'visible')
    if not selection and type(flag) is not bool:
        raise ValueError('Expected explicit boolean state.')
    plans = []
    for obj in objects:
        if aperture_table:
            if obj.kind != 'gerber' or getattr(obj, 'ui', None) is None:
                raise ValueError('Expected Gerber with initialized UI.')
            plans.append((obj, None, None))
            continue
        if annotations:
            if obj.kind != 'cncjob' or getattr(obj, 'ui', None) is None or not hasattr(obj.ui, 'annotation_cb'):
                raise ValueError('Expected CNC job with initialized annotation UI.')
            plans.append((obj, None, None))
            continue
        if marking and obj.kind != 'gerber':
            raise ValueError('Aperture marking requires Gerber.')
        if not selection and not marking and obj.kind not in ('geometry', 'excellon', 'cncjob'):
            raise ValueError('Tool visibility requires Geometry, Excellon or CNC job.')
        ids = _ids(obj, args)
        rows = _tool_rows(obj)
        table, _, _ = _tool_table(obj)
        if table is None or set(ids) - rows.keys():
            raise ValueError('Expected initialized tool table containing requested IDs.')
        if not selection and any(rows[tid][1] is None for tid in ids):
            raise ValueError('Requested tool has no plot/mark control.')
        plans.append((obj, ids, rows))
    report = dict(status='ok', completed=[])
    for index, (obj, ids, rows) in enumerate(plans):
        try:
            client.require('modify')
            if annotations:
                _set_checked(obj.ui.annotation_cb, flag)
                obj.on_annotation_change(flag)
            elif aperture_table:
                if obj.ui.aperture_table_visibility_cb.isChecked() != flag:
                    _set_checked(obj.ui.aperture_table_visibility_cb, flag)
                    obj.on_aperture_table_visibility_change()
                    if not flag:
                        obj.marked_rows[:] = []
            elif selection:
                table, _, _ = _tool_table(obj)
                model = table.selectionModel()
                model.clearSelection()
                for tid in ids:
                    model.select(table.model().index(rows[tid][0], 0),
                                 QtCore.QItemSelectionModel.SelectionFlag.Select |
                                 QtCore.QItemSelectionModel.SelectionFlag.Rows)
            else:
                for tid in ids:
                    _set_checked(rows[tid][1], flag)
                if marking:
                    key_by_id = {str(key): key for key in obj.tools}
                    for tid in ids:
                        key = key_by_id[tid]
                        # Repeated mark requests replace the old mark rather than duplicating shapes.
                        obj.clear_plot_apertures(aperture=key)
                        if flag:
                            color = obj._app_option('global_sel_draw_color')[:7] + 'AF'
                            obj.plot_aperture(color=color, marked_aperture=key, visible=True, run_thread=False)
                    obj.marked_rows[:] = [bool(obj.ui.apertures_table.cellWidget(row, 5).isChecked())
                                          for row in range(obj.ui.apertures_table.rowCount())]
                    _set_checked(obj.ui.mark_all_cb, bool(obj.marked_rows) and all(obj.marked_rows))
                else:
                    if obj.kind == 'excellon' and any(
                            obj.tools[key].get('solid_geometry') and key not in obj.shape_indexes_dict
                            for key in obj.tools):
                        obj.plot()
                    obj._full_plot_sig = None
                    if obj.kind == 'cncjob' and obj.obj_options.get('type', '').lower() == 'excellon':
                        # The native checkbox handler matches by diameter, which is not a unique tool ID.
                        # Render each checked row's exact tool paths through the native plot API instead.
                        obj.shapes.clear(update=True)
                        obj.annotations_dict = {}
                        obj.annotations_shown = None
                        kind = obj.ui.cncplot_method_combo.get_value()
                        for key, tool in obj.tools.items():
                            row_cb = rows.get(str(key), (None, None))[1]
                            if row_cb is not None and row_cb.isChecked():
                                obj.plot2(tooldia=obj._tool_dia(tool), obj=obj, visible=True,
                                          gcode_parsed=tool['gcode_parsed'], kind=kind)
                        obj.shapes.redraw()
                        _set_checked(obj.ui.plot_cb, all(cb.isChecked() for _, cb in rows.values()
                                                       if cb is not None))
                    else:
                        obj.on_plot_cb_click_table()
                    if obj.kind == 'cncjob':
                        obj.on_annotation_change(obj.ui.annotation_cb.isChecked())
            report['completed'].append(obj.obj_options['name'])
        except Exception as exc:
            report.update(status='error', code='permission_denied' if isinstance(exc, PermissionError)
                          else 'operation_failed', message=str(exc), failed=obj.obj_options['name'],
                          remaining=[o.obj_options['name'] for o, _, _ in plans[index + 1:]])
            break
    return report


def _reorder(client, args, objects):
    collection = client.app.collection
    kind = objects[0].kind
    if any(obj.kind != kind for obj in objects):
        raise ValueError('Reordering requires targets from one category.')
    group = collection.group_items[kind]
    selected = {id(obj) for obj in objects}
    rest = [item.obj for item in group.child_items if id(item.obj) not in selected]
    position = args['position']
    if type(position) is not int or not 0 <= position <= len(rest):
        raise ValueError('Position is outside the remaining category rows.')
    desired = rest[:position] + objects + rest[position:]
    parent = collection.index(group.row(), 0, QtCore.QModelIndex())
    for row, obj in enumerate(desired):
        client.require('modify')
        current = next(i for i, item in enumerate(group.child_items) if item.obj is obj)
        if current == row:
            continue
        source = collection.index(current, 0, parent)
        data = collection.mimeData([source])
        if not collection.dropMimeData(data, QtCore.Qt.DropAction.MoveAction,
                                       row + (current < row), 0, parent):
            raise ValueError('Native project reorder refused.')
    return dict(status='ok', completed=[obj.obj_options['name'] for obj in objects],
                order=[item.obj.obj_options['name'] for item in group.child_items])


def _refresh_tool_swatches(obj):
    table, _, _ = _tool_table(obj)
    keys = {str(key): key for key in obj.tools}
    for tid, (row, _) in _tool_rows(obj).items():
        container = table.cellWidget(row, 4)
        if container is None:
            continue
        rgba = obj.tools[keys[tid]].get('multicolor')
        if not obj._valid_tool_color(rgba):
            color = obj._app_option('excellon_plot_fill')
            rgba = tuple(int(color[index:index + 2], 16) / 255 for index in (1, 3, 5, 7))
        obj.set_tool_color_swatch(container.layout().itemAt(0).widget(), QtGui.QColor.fromRgbF(*rgba))


class _ToolColorSnapshot(SnapshotStep):
    def _run(self, history, use_before):
        super()._run(history, use_before)
        # Native history restores tool records and plots them, but a monochrome plot does not rebuild swatches.
        for uid, _, _ in self.items:
            _refresh_tool_swatches(history.find_or_fail(uid))


def _object_metadata(client, name, args, objects):
    if name == 'flatcam_object_get_geometry_tools':
        if any(obj.kind != 'geometry' for obj in objects):
            raise ValueError('Expected Geometry objects.')
        result = dict(status='ok', items=[
            dict(name=obj.obj_options['name'], units=obj.units, default_tool=obj.default_tool(),
                 shared_tools={str(tid): [str(key) for key in obj.shared_tools(tid)] for tid in obj.tools})
            for obj in objects])
        json.dumps(result, allow_nan=False)
        return result
    if name == 'flatcam_excellon_set_autoload_db':
        enabled = args['enabled']
        if type(enabled) is not bool or any(obj.kind != 'excellon' for obj in objects):
            raise ValueError('Expected Excellon targets and boolean enabled.')
        client.require('settings')
        objects[0].on_autoload_db_toggled(enabled)
        for obj in objects:
            if getattr(obj, 'ui', None) is not None:
                _set_checked(obj.ui.autoload_db_cb, enabled)
        return dict(status='ok', enabled=bool(client.app.options['excellon_autoload_db']))
    source = None
    plans = []
    if name == 'flatcam_object_record_source':
        if any(obj.kind != 'geometry' for obj in objects):
            raise ValueError('Only Geometry records a source.')
        source_name = args['source_name']
        if source_name is not None:
            if not isinstance(source_name, str) or not source_name.strip():
                raise ValueError('Expected source_name or null.')
            sources = client.targets(dict(names=[source_name]))
            if len(sources) != 1 or sources[0].kind not in ('gerber', 'geometry'):
                raise ValueError('Durable source identity requires Gerber or Geometry.')
            source = sources[0]
            cursor, seen = source, set()
            targets = {id(obj) for obj in objects}
            while cursor is not None:
                if id(cursor) in targets or id(cursor) in seen:
                    raise ValueError('Source provenance cannot contain a cycle.')
                seen.add(id(cursor))
                cursor = cursor.get_source_object() if cursor.kind == 'geometry' else None
        plans = [(obj, None) for obj in objects]
    elif name == 'flatcam_object_set_tool_color':
        color = args['color']
        if not isinstance(color, str) or re.fullmatch(r'#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?', color) is None:
            raise ValueError('Expected #RRGGBB or #RRGGBBAA.')
        color = color.upper() + ('FF' if len(color) == 7 else '')
        rgba = tuple(int(color[index:index + 2], 16) / 255 for index in (1, 3, 5, 7))
        for obj in objects:
            if obj.kind != 'excellon':
                raise ValueError('Individual tool colors require Excellon.')
            ids = _ids(obj, args)
            if not ids:
                raise ValueError('Expected at least one tool ID.')
            plans.append((obj, ids))
    else:
        for obj in objects:
            fill_key = dispatch_attr(obj, 'plot_default_fill_option')
            line_key = dispatch_attr(obj, 'plot_default_line_option')
            if not fill_key or not line_key:
                raise ValueError('Object has no native default plot colors.')
            plans.append((obj, (obj._app_option(fill_key), obj._app_option(line_key))))
    history = history_of(client.app)
    report = dict(status='ok', completed=[])
    with history.group('Object metadata'):
        for index, (obj, values) in enumerate(plans):
            try:
                client.require('modify')
                tool_color = name == 'flatcam_object_set_tool_color'
                before = object_state(obj) if tool_color and history.is_recording() else None
                with nullcontext() if tool_color else history.snapshot('Object metadata', [obj]):
                    if name == 'flatcam_object_record_source':
                        obj.record_source(source)
                    elif name == 'flatcam_object_set_tool_color':
                        keys = {str(key): key for key in obj.tools}
                        for tid in values:
                            obj.tools[keys[tid]]['multicolor'] = rgba
                    else:
                        obj.fill_color, obj.outline_color = values
                        obj.alpha_level = obj.fill_color[7:9]
                if before is not None:
                    after = object_state(obj)
                    if not states_equal(before, after):
                        history.push(_ToolColorSnapshot('Tool color', [(obj.history_uid, before, after)]))
                if name == 'flatcam_object_set_tool_color':
                    _refresh_tool_swatches(obj)
                    for tid in values:
                        key = keys[tid]
                        indexes = obj.shape_indexes_dict.get(key)
                        if indexes:
                            obj.shapes.redraw(indexes=indexes, update_colors=(color, color))
                elif name == 'flatcam_object_restore_default_colors':
                    obj.shapes.redraw(update_colors=values)
                    client.app.collection.update_view(obj)
                report['completed'].append(obj.obj_options['name'])
            except Exception as exc:
                report.update(status='error', code='permission_denied' if isinstance(exc, PermissionError)
                              else 'operation_failed', message=str(exc), failed=obj.obj_options['name'],
                              remaining=[o.obj_options['name'] for o, _ in plans[index + 1:]])
                break
    return report


def dispatch(client, name, args):
    if name not in TOOLS:
        raise ValueError('Unknown object detail operation.')
    schema = TOOLS[name]['inputSchema']
    if set(args) - schema['properties'].keys() or set(schema['required']) - args.keys():
        raise ValueError('Unexpected or missing object detail arguments.')
    permission = PERMISSIONS[name]
    client.require(permission)
    objects = client.targets(args)
    if not objects or len(objects) > 100:
        raise ValueError('Expected 1..100 targets.')
    if client.app.call_source != 'app' or client.runner.session:
        raise ValueError('Expected an idle project.')
    names = [obj.obj_options['name'] for obj in objects]
    if name in ('flatcam_object_get_geometry_tools', 'flatcam_object_record_source',
                'flatcam_excellon_set_autoload_db', 'flatcam_object_set_tool_color',
                'flatcam_object_restore_default_colors'):
        return _object_metadata(client, name, args, objects)
    if name == 'flatcam_object_get_details':
        result = dict(status='ok', names=names, **_page([_details(obj) for obj in objects], args))
        json.dumps(result, allow_nan=False)
        return result
    if name == 'flatcam_object_reorder':
        return _reorder(client, args, objects)
    if name in ('flatcam_object_select_tools', 'flatcam_object_set_tool_visibility',
                'flatcam_object_mark_apertures', 'flatcam_object_set_annotations',
                'flatcam_object_set_aperture_table'):
        return _view_controls(client, name, args, objects)
    supported = (*SPATIAL, 'cncjob') if name == 'flatcam_object_regenerate_source' else SPATIAL
    if any(obj.kind not in supported for obj in objects):
        raise ValueError('Unsupported object kind.')
    if name == 'flatcam_object_regenerate_source' and any(obj.kind == 'cncjob' for obj in objects) and (
            client.app.object_ops.sender_job_uses(objects)):
        raise ValueError('Cannot regenerate source of an active sender job.')
    options = args.get('options', {})
    if name == 'flatcam_object_set_display':
        if not isinstance(options, dict) or not options or set(options) - {
                'solid', 'multicolored', 'follow', 'outline_color'}:
            raise ValueError('Unsupported display options.')
        for key, value in options.items():
            if key == 'outline_color':
                if not isinstance(value, str) or re.fullmatch(r'#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?', value) is None:
                    raise ValueError('Expected #RRGGBB or #RRGGBBAA.')
                if any(obj.kind not in ('gerber', 'excellon') for obj in objects):
                    raise ValueError('Outline color requires Gerber or Excellon targets.')
            elif type(value) is not bool or any(key not in obj.obj_options for obj in objects):
                raise ValueError('Unsupported display flag for target.')
    report = dict(status='ok', completed=[])
    history = history_of(client.app)
    with history.group('Object details'):
        for index, obj in enumerate(objects):
            try:
                client.require(permission)
                with history.snapshot('Object details', [obj]):
                    if name == 'flatcam_object_regenerate_source':
                        if obj.regenerate_source() is False:
                            raise ValueError('Source regeneration failed.')
                    else:
                        for key, value in options.items():
                            if key == 'outline_color':
                                obj.outline_color = value.upper() + (
                                    obj.outline_color[7:9] if len(value) == 7 else '')
                            else:
                                obj.obj_options[key] = value
                if name == 'flatcam_object_set_display' and not client.app.headless:
                    obj.plot()
                report['completed'].append(names[index])
            except Exception as exc:
                report.update(status='error', code='permission_denied' if isinstance(exc, PermissionError)
                              else 'operation_failed', message=str(exc), failed=names[index],
                              remaining=names[index + 1:])
                break
    return report
