
from appHandlers.appHistory import history_of
from PyQt6 import QtCore
from appCommon.IconTheme import app_icon

from appObjects.ObjectCollection import GeometryObject, GerberObject, ExcellonObject
from appGUI.GUIElements import DialogBoxChoice
from appCommon.SafeEval import safe_eval
from appHandlers.appJoinConvert import JOIN_KINDS, join_sources
from appHandlers.appObjectOps import _finish_origin_move, change_object, history_guard
from appPlugins.Common.editor_state import refuse_transform
from appParsers.ParseGerber import follow_of_tools
from camlib import affine_translate_matrix, app_option, deepcopy_keep_geometry, merge_zones

from copy import deepcopy
from shapely import MultiPolygon, Polygon, LinearRing, LineString, Point, unary_union

# App Translation
import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


class appEditor(QtCore.QObject):
    custom_origin_finished = QtCore.pyqtSignal(object)

    def __init__(self, app):
        super(appEditor, self).__init__()

        self.app = app
        self.log = self.app.log
        self.inform = self.app.inform
        self.worker_task = self.app.worker_task
        self.options = self.app.options
        self.defaults = self.app.defaults
        self.app_obj = self.app.app_obj
        self.decimals = self.app.decimals
        self.custom_origin_finished.connect(self._on_custom_origin_finished)

    @property
    def app_units(self):
        """The units of the active project, read live: they change with a project load or a project tab switch."""
        return self.app.app_units

    @property
    def splash(self):
        # None when the app starts with a file: the splash is created later or not at all
        return getattr(self.app, 'splash', None)

    @property
    def collection(self):
        # the active project can change, so always read the live collection
        return self.app.collection

    def build_geometry_tool_table(self):
        """
        Builds the data a Geometry gets when it is made out of another kind: the default Geometry data (the app
        options, with the 'geometry_' prefix stripped) and 1 tool per diameter of the 'tools_mill_tooldia' option.
        Every tool has an empty 'solid_geometry', the caller fills it.

        :return: (default_data, tools, tools_diameters), or None if the tool diameters can't be read
        """
        default_data = {}

        for opt_key, opt_val in self.options.items():
            if opt_key.find('geometry' + "_") == 0:
                o_name = opt_key[len('geometry') + 1:]
                default_data[o_name] = opt_val
            else:
                default_data[opt_key] = opt_val

        tool_dia = app_option(self, "tools_mill_tooldia")
        if isinstance(tool_dia, float):
            tools_diameters = [tool_dia]
        else:
            try:
                dias = str(tool_dia).strip('[').strip(']')
                tools_string = dias.split(",")
                tools_diameters = [safe_eval(a) for a in tools_string if a != '']
            except Exception as e:
                self.log.error("appEditor.build_geometry_tool_table() --> %s" % str(e))
                return None
        if not tools_diameters:
            # every Geometry keeps at least 1 tool: without a diameter there is no tool to make
            self.log.error("appEditor.build_geometry_tool_table() --> no tool diameter in the preferences")
            return None

        tools = {}
        t_id = 0
        for tooldia in tools_diameters:
            t_id += 1
            new_tool = {
                'tooldia': tooldia,
                'offset': 'Path',
                'offset_value': 0.0,
                'type': 'Rough',
                'tool_type': 'C1',
                'data': deepcopy(default_data),
                'solid_geometry': []
            }
            tools[t_id] = deepcopy(new_tool)

        return default_data, tools, tools_diameters

    def convert_any2geo(self):
        """
        Will convert any object out of Gerber, Excellon, Geometry to Geometry object.
        :return:
        """
        self.defaults.report_usage("convert_any2geo()")

        built = self.build_geometry_tool_table()
        if built is None:
            self.inform.emit('[ERROR_NOTCL] %s' % _("The tool diameter in the Preferences is not valid."))
            return 'fail'
        default_data, tools, tools_diameters = built

        def initialize_from_gerber(new_obj, app_obj):
            app_obj.log.debug("Gerber converted to Geometry: %s" % str(obj.obj_options["name"]))
            try:
                new_obj.follow_geometry = obj.follow_geometry
            except AttributeError:
                pass

            new_obj.obj_options.update(deepcopy(default_data))
            new_obj.obj_options["tools_mill_tooldia"] = tools_diameters[0] if tools_diameters else 0.0
            new_obj.tools = deepcopy_keep_geometry(tools)
            for k in new_obj.tools:
                new_obj.tools[k]['solid_geometry'] = deepcopy_keep_geometry(obj.solid_geometry)
            merge_zones(new_obj, [obj])

        def initialize_from_excellon(new_obj, app_obj):
            app_obj.log.debug("Excellon converted to Geometry: %s" % str(obj.obj_options["name"]))
            solid_geo = []
            for tool in obj.tools:
                for geo in obj.tools[tool]['solid_geometry']:
                    solid_geo.append(geo)
            if not solid_geo:
                app_obj.log.warning("convert_any2geo() failed")
                return 'fail'

            new_obj.obj_options.update(deepcopy(default_data))
            new_obj.obj_options["tools_mill_tooldia"] = tools_diameters[0] if tools_diameters else 0.0
            new_obj.tools = deepcopy_keep_geometry(tools)
            for k in new_obj.tools:
                new_obj.tools[k]['solid_geometry'] = deepcopy_keep_geometry(solid_geo)

        if not self.collection.get_selected():
            self.log.warning("appEditor.convert_any2geo --> No object selected")
            self.inform.emit('[WARNING_NOTCL] %s' % _("No object is selected."))
            return

        for obj in self.collection.get_selected():
            out_name = '%s_conv' % obj.obj_options["name"]

            try:
                if obj.kind == 'excellon':
                    self.app_obj.new_object("geometry", out_name, initialize_from_excellon)

                if obj.kind == 'gerber':
                    self.app_obj.new_object("geometry", out_name, initialize_from_gerber)
            except Exception as e:
                self.log.exception("Convert any2geo operation failed: %s" % str(e))

    def convert_any2gerber(self):
        """
        Will convert any object out of Gerber, Excellon, Geometry to Gerber object.

        :return:
        """

        def initialize_from_geometry(obj_init, app_obj):
            apertures = {
                0: {
                    'size': 0.0,
                    'type': 'REG',
                    'geometry': []
                }
            }

            shapes = list({geo.normalize().wkb: geo for geo in obj.solid_geometry}.values())
            for obj_orig in shapes:
                new_elem = {'solid': obj_orig}
                try:
                    new_elem['follow'] = obj_orig.exterior
                except AttributeError:
                    pass
                apertures[0]['geometry'].append(deepcopy_keep_geometry(new_elem))

            obj_init.solid_geometry = deepcopy_keep_geometry(shapes)
            obj_init.tools = deepcopy_keep_geometry(apertures)
            obj_init.follow_geometry = follow_of_tools(obj_init.tools)
            merge_zones(obj_init, [obj])

            if not obj_init.tools:
                app_obj.log.warning("convert_any2gerber() failed")
                return 'fail'

        def initialize_from_excellon(obj_init, app_obj):
            apertures = {}

            aperture_id = 10
            for tool in obj.tools:
                apertures[aperture_id] = {
                    'size': float(obj.tools[tool]['tooldia']),
                    'type': 'C',
                    'geometry': []
                }

                for geo in obj.tools[tool]['solid_geometry']:
                    new_el = {
                        'solid': geo,
                        'follow': geo.exterior
                    }
                    apertures[aperture_id]['geometry'].append(deepcopy_keep_geometry(new_el))

                aperture_id += 1

            # create solid_geometry
            solid_geometry = []
            for apid_val in apertures.values():
                for geo_el in apid_val['geometry']:
                    solid_geometry.append(geo_el['solid'])  # noqa

            solid_geometry = MultiPolygon(solid_geometry)
            solid_geometry = solid_geometry.buffer(0.0000001)

            obj_init.solid_geometry = deepcopy_keep_geometry(solid_geometry)
            obj_init.tools = deepcopy_keep_geometry(apertures)
            obj_init.follow_geometry = follow_of_tools(obj_init.tools)

            if not obj_init.tools:
                app_obj.log.warning("convert_any2gerber() failed")
                return 'fail'

        if not self.collection.get_selected():
            self.log.warning("appEditor.convert_any2gerber --> No object selected")
            self.inform.emit('[WARNING_NOTCL] %s' % _("No object is selected."))
            return

        for obj in self.collection.get_selected():

            outname = '%s_conv' % obj.obj_options["name"]

            try:
                if obj.kind == 'excellon':
                    self.app_obj.new_object("gerber", outname, initialize_from_excellon)
                elif obj.kind == 'geometry':
                    self.app_obj.new_object("gerber", outname, initialize_from_geometry)
                else:
                    self.log.warning("appEditor.convert_any2gerber --> This is no valid object for conversion.")

            except Exception as e:
                return "Operation failed: %s" % str(e)

    def convert_any2excellon(self, conv_obj_name=None):
        """
        Will convert any object out of Gerber, Excellon, Geometry to an Excellon object.

        :param conv_obj_name:    a FlatCAM object
        :return:
        """

        self.log.debug("Running conversion to Excellon object...")

        def initialize_from_geometry(obj_init, app_obj):
            tools = {}
            tool_uid = 1

            obj_init.solid_geometry = []

            shapes = {geo.normalize().wkb: geo for geo in obj.solid_geometry}
            for geo in shapes.values():
                if not isinstance(geo, (Polygon, MultiPolygon, LinearRing)):
                    continue

                minx, miny, maxx, maxy = geo.bounds
                new_dia = min([maxx - minx, maxy - miny])

                new_drill = geo.centroid
                new_drill_geo = new_drill.buffer(new_dia / 2.0)

                current_tool_dias = []
                if tools:
                    for tool in tools:
                        if tools[tool] and 'tooldia' in tools[tool]:
                            current_tool_dias.append(tools[tool]['tooldia'])

                if new_dia in current_tool_dias:
                    digits = app_obj.decimals
                    for tool in tools:
                        if app_obj.dec_format(tools[tool]["tooldia"], digits) == app_obj.dec_format(new_dia, digits):
                            tools[tool]['drills'].append(new_drill)
                            tools[tool]['solid_geometry'].append(deepcopy_keep_geometry(new_drill_geo))
                else:
                    tools[tool_uid] = {}
                    tools[tool_uid]['tooldia'] = new_dia
                    tools[tool_uid]['drills'] = [new_drill]
                    tools[tool_uid]['slots'] = []
                    tools[tool_uid]['solid_geometry'] = [new_drill_geo]
                    tool_uid += 1

                try:
                    obj_init.solid_geometry.append(new_drill_geo)
                except (TypeError, AttributeError):
                    obj_init.solid_geometry = [new_drill_geo]

            obj_init.tools = deepcopy_keep_geometry(tools)
            obj_init.solid_geometry = unary_union(obj_init.solid_geometry)

            if not obj_init.solid_geometry:
                return 'fail'

        def initialize_from_gerber(obj_init, app_obj):
            tools = {}
            tool_uid = 1
            digits = app_obj.decimals

            obj_init.solid_geometry = []

            for aperture_id in obj.tools:
                if 'geometry' in obj.tools[aperture_id]:
                    for geo_dict in obj.tools[aperture_id]['geometry']:
                        if 'solid' in geo_dict:
                            follow = geo_dict.get('follow')
                            if obj.tools[aperture_id].get('type') == 'REG':
                                geo = geo_dict['solid']
                                if not isinstance(geo, Polygon) or geo.is_empty or not geo.is_valid or geo.interiors:
                                    continue
                                minx, miny, maxx, maxy = geo.bounds
                                radius = ((maxx - minx) + (maxy - miny)) / 4.0
                                if radius <= 0:
                                    continue
                                # Compare the entire outline, not only its vertices: a square's corners also
                                # lie on a circle. Allow the small rounding and faceting of PDF-derived circles.
                                circle = geo.centroid.buffer(radius, quad_segs=64)
                                if geo.exterior.hausdorff_distance(circle.exterior) > radius * 0.02:
                                    continue
                                follow = geo.centroid

                            if isinstance(follow, Point):
                                geo = geo_dict['solid']
                                minx, miny, maxx, maxy = geo.bounds
                                new_dia = min([maxx - minx, maxy - miny])

                                new_drill = geo.centroid
                                new_drill_geo = new_drill.buffer(new_dia / 2.0)

                                current_tool_dias = []
                                if tools:
                                    for tool in tools:
                                        if tools[tool] and 'tooldia' in tools[tool]:
                                            current_tool_dias.append(
                                                app_obj.dec_format(tools[tool]['tooldia'], digits)
                                            )

                                formatted_new_dia = app_obj.dec_format(new_dia, digits)
                                if formatted_new_dia in current_tool_dias:
                                    for tool in tools:
                                        if app_obj.dec_format(tools[tool]["tooldia"], digits) == formatted_new_dia:
                                            if new_drill not in tools[tool]['drills']:
                                                tools[tool]['drills'].append(new_drill)
                                                tools[tool]['solid_geometry'].append(deepcopy_keep_geometry(new_drill_geo))
                                else:
                                    tools[tool_uid] = {
                                        'tooldia': new_dia,
                                        'drills': [new_drill],
                                        'slots': [],
                                        'solid_geometry': [new_drill_geo]
                                    }
                                    tool_uid += 1

                                try:
                                    obj_init.solid_geometry.append(new_drill_geo)
                                except (TypeError, AttributeError):
                                    obj_init.solid_geometry = [new_drill_geo]
                            elif isinstance(follow, LineString):
                                geo_coordinates = list(follow.coords)

                                # slots can have only a start and stop point and no intermediate points
                                if len(geo_coordinates) != 2:
                                    continue

                                geo = geo_dict['solid']
                                try:
                                    new_dia = obj.tools[aperture_id]['size']
                                except Exception:
                                    continue

                                new_slot = (Point(geo_coordinates[0]), Point(geo_coordinates[1]))
                                new_slot_geo = geo

                                current_tool_dias = []
                                if tools:
                                    for tool in tools:
                                        if tools[tool] and 'tooldia' in tools[tool]:
                                            current_tool_dias.append(
                                                float('%.*f' % (self.decimals, tools[tool]['tooldia']))
                                            )

                                if float('%.*f' % (self.decimals, new_dia)) in current_tool_dias:
                                    for tool in tools:
                                        if float('%.*f' % (self.decimals, tools[tool]["tooldia"])) == float(
                                                '%.*f' % (self.decimals, new_dia)):
                                            if new_slot not in tools[tool]['slots']:
                                                tools[tool]['slots'].append(new_slot)
                                                tools[tool]['solid_geometry'].append(deepcopy_keep_geometry(new_slot_geo))
                                else:
                                    tools[tool_uid] = {}
                                    tools[tool_uid]['tooldia'] = new_dia
                                    tools[tool_uid]['drills'] = []
                                    tools[tool_uid]['slots'] = [new_slot]
                                    tools[tool_uid]['solid_geometry'] = [new_slot_geo]
                                    tool_uid += 1

                                try:
                                    obj_init.solid_geometry.append(new_slot_geo)
                                except (TypeError, AttributeError):
                                    obj_init.solid_geometry = [new_slot_geo]

            obj_init.tools = deepcopy_keep_geometry(tools)
            obj_init.solid_geometry = unary_union(obj_init.solid_geometry)

            if not obj_init.solid_geometry:
                return 'fail'
            obj_init.regenerate_source(name=out_name)

        if conv_obj_name is None:
            if not self.collection.get_selected():
                self.log.warning("appEditor.convert_any2excellon--> No object selected")
                self.inform.emit('[WARNING_NOTCL] %s' % _("No object is selected."))
                return

            for obj in self.collection.get_selected():

                obj_name = obj.obj_options["name"]
                out_name = "%s_conv" % str(obj_name)
                try:
                    if obj.kind == 'gerber':
                        self.app_obj.new_object("excellon", out_name, initialize_from_gerber)
                    elif obj.kind == 'geometry':
                        self.app_obj.new_object("excellon", out_name, initialize_from_geometry)
                    else:
                        self.log.warning("appEditor.convert_any2excellon --> This is no valid object for conversion.")

                except Exception as e:
                    return "Operation failed: %s" % str(e)
        else:
            out_name = conv_obj_name
            obj = self.collection.get_by_name(out_name)

            try:
                if obj.kind == 'gerber':
                    self.app_obj.new_object("excellon", out_name, initialize_from_gerber)
                elif obj.kind == 'geometry':
                    self.app_obj.new_object("excellon", out_name, initialize_from_geometry)
                else:
                    self.log.warning("appEditor.convert_any2excellon --> This is no valid object for conversion.")

            except Exception as e:
                self.log.exception("appEditor.convert_any2excellon() --> %s" % str(e))
                return "Operation failed: %s" % str(e)

    def on_edit_join(self, name=None):
        """
        Callback for Edit->Join. Joins the selected geometry objects into
        a new one.

        :return: None
        """
        self.defaults.report_usage("on_edit_join()")

        if any(obj.obj_options.get('photocarve') for obj in self.collection.get_selected()):
            self.inform.emit('[ERROR_NOTCL] %s' % _("Certified photo engraving cannot be joined."))
            return 'fail'

        obj_name = str(name) if name else "Combo_Geometry"

        objs = self.collection.get_selected()

        if len(objs) < 2:
            self.inform.emit('[ERROR_NOTCL] %s: %d' %
                             (_("At least two objects are required for join. Objects currently selected"), len(objs)))
            return 'fail'

        fuse_tools = app_option(self, "geometry_merge_fuse_tools")
        atc = app_option(self, "cncjob_atc") is True

        # Define initialize function once
        def initialize(geo_obj, app):
            GeometryObject.merge(
                geo_list=objs,
                geo_final=geo_obj,
                fuse_tools=fuse_tools,
                log=app.log,
                atc=atc
            )
            app.inform.emit('[success] %s.' % _("Geometry merging finished"))

            # Update tool names using the determined name
            # Ensure tools and data exist before modification
            if hasattr(geo_obj, 'tools') and geo_obj.tools:
                for tool_data in geo_obj.tools.values():
                    if isinstance(tool_data, dict) and 'data' in tool_data and isinstance(tool_data['data'], dict):
                        tool_data['data']['name'] = obj_name
                    else:
                        # Log or handle unexpected tool structure if necessary
                        app.log.warning(f"Unexpected tool data structure found when setting name: {tool_data}")

        # Create the new object
        self.app_obj.new_object("geometry", obj_name, initialize)  # Use the determined name
        self.app.should_we_save = True

    def on_edit_join_exc(self):
        """
        Callback for Edit->Join Excellon. Joins the selected Excellon objects into
        a new Excellon.

        :return: None
        """
        self.defaults.report_usage("on_edit_join_exc()")

        objs = self.collection.get_selected()

        for obj in objs:
            if not isinstance(obj, ExcellonObject):
                self.inform.emit('[ERROR_NOTCL] %s' % _("Failed. Excellon joining works only on Excellon objects."))
                return

        if len(objs) < 2:
            self.inform.emit('[ERROR_NOTCL] %s: %d' %
                             (_("At least two objects are required for join. Objects currently selected"), len(objs)))
            return 'fail'

        fuse_tools = app_option(self, "excellon_merge_fuse_tools")
        atc = app_option(self, "cncjob_atc") is True

        def initialize(exc_obj, app):
            ExcellonObject.merge(exc_list=objs, exc_final=exc_obj, decimals=self.decimals, fuse_tools=fuse_tools,
                                 log=app.log, inform=app.inform.emit, atc=atc)
            app.inform.emit('[success] %s.' % _("Excellon merging finished"))

        self.app_obj.new_object("excellon", 'Combo_Excellon', initialize)
        self.app.should_we_save = True

    def on_edit_join_grb(self):
        """
        Callback for Edit->Join Gerber. Joins the selected Gerber objects into
        a new Gerber object.

        :return: None
        """
        self.defaults.report_usage("on_edit_join_grb()")

        objs = self.collection.get_selected()

        for obj in objs:
            if not isinstance(obj, GerberObject):
                self.inform.emit('[ERROR_NOTCL] %s' % _("Failed. Gerber joining works only on Gerber objects."))
                return

        if len(objs) < 2:
            self.inform.emit('[ERROR_NOTCL] %s: %d' %
                             (_("At least two objects are required for join. Objects currently selected"), len(objs)))
            return 'fail'

        def initialize(grb_obj, app):
            GerberObject.merge(grb_list=objs, grb_final=grb_obj, log=app.log)
            app.inform.emit('[success] %s.' % _("Gerber merging finished"))

        self.app_obj.new_object("gerber", 'Combo_Gerber', initialize)
        self.app.should_we_save = True

    def on_join_as(self, kind):
        """
        Callback for Project context menu -> Join -> As Gerber / As Excellon / As Geometry. Joins the selected Gerber,
        Excellon and Geometry objects into a new object of the kind. The objects of another kind are converted first
        (see appJoinConvert); the selected objects do not change.

        :param kind:    'gerber', 'excellon' or 'geometry'
        :return:        'fail' on failure, else None
        """
        self.defaults.report_usage("on_join_as()")

        if any(obj.obj_options.get('photocarve') for obj in self.collection.get_selected()):
            self.inform.emit('[ERROR_NOTCL] %s' % _("Certified photo engraving cannot be joined."))
            return 'fail'

        objs = self.collection.get_selected()

        if len(objs) < 2:
            self.inform.emit('[ERROR_NOTCL] %s: %d' %
                             (_("At least two objects are required for join. Objects currently selected"), len(objs)))
            return 'fail'

        if any(obj.kind not in JOIN_KINDS for obj in objs):
            self.inform.emit('[ERROR_NOTCL] %s' % _("Failed. Only Gerber, Excellon and Geometry objects can be joined."))
            return 'fail'

        def option(key):
            return app_option(self, key)

        geo_tools = {}
        default_data = {}
        if kind == 'geometry':
            built = self.build_geometry_tool_table()
            if built is None:
                return 'fail'
            default_data, geo_tools, __ = built

        sources, skipped = join_sources(objs, kind, decimals=self.decimals,
                                                  quad_segs=max(1, int(option("gerber_circle_steps")) // 4),
                                                  geo_tools=geo_tools, atc=option('cncjob_atc') is True)

        if skipped:
            self.inform.emit('[WARNING_NOTCL] %s: %d' % (_("Shapes that can not be converted and are not joined"),
                                                         skipped))
        if not sources:
            self.inform.emit('[ERROR_NOTCL] %s' % _("Failed. Nothing to join."))
            return 'fail'

        if kind == 'gerber':
            name = 'Combo_Gerber'

            def initialize(new_obj, app):
                GerberObject.merge(grb_list=sources, grb_final=new_obj, log=app.log)
                merge_zones(new_obj, objs)
        elif kind == 'excellon':
            name = 'Combo_Excellon'

            def initialize(new_obj, app):
                for source in sources:
                    if source.zeros is None:
                        source.zeros = new_obj.zeros
                        source.units = new_obj.units
                ExcellonObject.merge(exc_list=sources, exc_final=new_obj, decimals=self.decimals,
                                     fuse_tools=option("excellon_merge_fuse_tools"), log=app.log,
                                     inform=app.inform.emit, atc=option("cncjob_atc") is True)
        else:
            name = 'Combo_Geometry'

            def initialize(new_obj, app):
                new_obj.obj_options.update(deepcopy(default_data))
                GeometryObject.merge(geo_list=sources, geo_final=new_obj,
                                     fuse_tools=option("geometry_merge_fuse_tools"), log=app.log,
                                     atc=option("cncjob_atc") is True)
                for tool_data in new_obj.tools.values():
                    if isinstance(tool_data.get('data'), dict):
                        tool_data['data']['name'] = name
                merge_zones(new_obj, objs)

        self.app_obj.new_object(kind, name, initialize)
        self.app.should_we_save = True

    def on_custom_origin(self, use_thread=True):
        """
        Move selected objects to be centered in certain standard locations of the object (corners and center).
        :param use_thread: Control if to use threaded operation. Boolean.
        :return:
        """

        obj_list = tuple(self.collection.get_selected())

        if not obj_list:
            self.inform.emit('[ERROR_NOTCL] %s' % _("Failed. No object(s) selected..."))
            return

        choices = [
            {"label": _("Quadrant 2"), "value": "tl"},
            {"label": _("Quadrant 1"), "value": "tr"},
            {"label": _("Quadrant 3"), "value": "bl"},
            {"label": _("Quadrant 4"), "value": "br"},
            {"label": _("Center"), "value": "c"}
        ]
        dia_box = DialogBoxChoice(title='%s:' % _("Custom Origin"),
                                  icon=app_icon(self.app, 'origin3_', 32),
                                  choices=choices,
                                  default_choice='c',
                                  parent=self.app.ui)
        if dia_box.ok is True:
            try:
                location_point = dia_box.location_point
            except Exception:
                return
        else:
            return

        if refuse_transform(self.app):
            return

        result = {'updates': [], 'error': None, 'refreshed': False, 'threaded': use_thread is True}

        def worker_task():
            try:
                with self.app.proc_container.new('%s ...' % _("Custom Origin")):
                    bounds = [obj.bounds() for obj in obj_list]
                    x0 = min(bound[0] for bound in bounds)
                    y0 = min(bound[1] for bound in bounds)
                    x1 = max(bound[2] for bound in bounds)
                    y1 = max(bound[3] for bound in bounds)

                    if location_point == 'bl':
                        location = (x0, y0)
                    elif location_point == 'tl':
                        location = (x0, y1)
                    elif location_point == 'br':
                        location = (x1, y0)
                    elif location_point == 'tr':
                        location = (x1, y1)
                    else:
                        # center
                        cx = x0 + abs((x1 - x0) / 2)
                        cy = y0 + abs((y1 - y0) / 2)
                        location = (cx, cy)

                    label = _("Custom Origin")
                    not_moved = []
                    with history_of(self.app).group(label):
                        for obj in obj_list:
                            with history_guard(history_of(self.app), label, obj) as before:
                                done = change_object(obj, lambda item: item.offset((-location[0], -location[1])))
                            if not done:
                                if str(getattr(obj, 'kind', '')).lower() != 'cncjob':
                                    raise ValueError('Object movement failed')
                                not_moved.append(str(obj.obj_options.get('name', '')))
                                continue
                            history_of(self.app).record_matrix(
                                label, [(obj, affine_translate_matrix(-location[0], -location[1]), before)])
                            result['updates'].append((obj, obj.bounds()))
                    for obj in obj_list:
                        obj.plot()
                    for obj in obj_list:
                        if str(getattr(obj, 'kind', '')).lower() != 'cncjob':
                            obj.regenerate_source()
                    if not_moved:
                        result['error'] = '%s: %s' % (_("Action was not executed"), ', '.join(not_moved))
            except Exception as error:
                self.log.exception('Custom Origin failed')
                result['error'] = str(error)
            finally:
                self.app.transform_tool._transform_busy = False
                self.custom_origin_finished.emit(result)

        self.app.transform_tool._transform_busy = True
        if use_thread is True:
            self.worker_task.emit({'fcn': worker_task, 'params': []})
        else:
            worker_task()
        self.app.should_we_save = True

    def _on_custom_origin_finished(self, result):
        try:
            _finish_origin_move(self.app, result, self._on_custom_origin_finished)
        except Exception as error:
            self.log.exception('Custom Origin GUI refresh failed')
            self.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Failed."), str(error)))
