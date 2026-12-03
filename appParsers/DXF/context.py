"""
Per-import settings and visibility rules shared by all converters.
"""
import logging

import gettext
import builtins

from ezdxf import units as ezunits
from shapely import affinity

if '_' not in builtins.__dict__:
    _ = gettext.gettext

log = logging.getLogger('base')

TEXT_MODES = ('stroke', 'outline', 'none')
# Maximum distance between a curve and its flattened version, in millimetres.
TOLERANCE_MM = 0.01


# Millimetres in one drawing unit, by $INSUNITS code. One own table: ezdxf refuses 8, 9 and 21-24 and its factors
# are not exact (inch to mm gives 25.4000000001). US survey foot = 1200/3937 m.
MM_PER_UNIT = {
    1: 25.4, 2: 304.8, 3: 1609344.0, 4: 1.0, 5: 10.0, 6: 1e3, 7: 1e6, 8: 25.4e-6, 9: 0.0254, 10: 914.4,
    11: 1e-7, 12: 1e-6, 13: 1e-3, 14: 100.0, 15: 1e4, 16: 1e5, 17: 1e12, 18: 149597870700e3,
    19: 9460730472580800e3, 20: 648000 / 3.141592653589793 * 149597870700e3,
    21: 1200e3 / 3937, 22: 1200e3 / 3937 / 12, 23: 1200e3 / 3937 * 3, 24: 1200e3 / 3937 * 5280,
}


def insunits_code(doc):
    """
    :param doc:     ezdxf Document (or None)
    :return:        the $INSUNITS code as int; 0 (unitless) when absent or unreadable
    """
    try:
        return int(doc.header.get('$INSUNITS', 0))
    except Exception as err:
        log.debug("DXF $INSUNITS not usable: %s" % str(err))
        return 0


def unit_tolerance(doc, app_units='MM'):
    """
    :param doc:         ezdxf Document (or None)
    :param app_units:   application units, 'MM' or 'IN'
    :return:            0.01 mm expressed in the drawing units of the document ($INSUNITS); unitless or unknown
                        units are imported as application units, so the tolerance is 0.01 mm in those
    """
    factor = MM_PER_UNIT.get(insunits_code(doc))
    if factor is None:
        return TOLERANCE_MM if str(app_units).upper() == 'MM' else TOLERANCE_MM / 25.4
    return TOLERANCE_MM / factor


def unit_scale(doc, app_units):
    """
    :param doc:         ezdxf Document (or None)
    :param app_units:   application units, 'MM' or 'IN'
    :return:            (factor, name): the factor that converts the drawing units of the document ($INSUNITS)
                        to the application units, and the name of the drawing units; unitless, absent or unknown
                        units give factor 1 and an empty name
    """
    code = insunits_code(doc)
    factor = MM_PER_UNIT.get(code)
    if factor is None:
        if code:
            log.warning("DXF $INSUNITS code %s is unknown, taken as application units." % code)
        else:
            log.warning("DXF file declares no units, taken as application units.")
        return 1.0, ''
    try:
        name = ezunits.unit_name(code)
    except Exception:
        name = 'code %d' % code
    return (factor if str(app_units).upper() == 'MM' else factor / 25.4), name


def scale_to_app_units(geos, doc, app_units, app=None):
    """
    Scales imported geometry from the drawing units of the document to the application units.

    :param geos:        flat list of Shapely geometries in drawing units
    :param doc:         ezdxf Document
    :param app_units:   application units, 'MM' or 'IN'
    :param app:         the App, if any, to report the scale used in the status bar
    :return:            the list scaled about (0, 0); the same list when the factor is 1
    """
    factor, name = unit_scale(doc, app_units)

    def report(text):
        if app is not None and hasattr(app, 'inform'):
            app.inform.emit('[WARNING_NOTCL] %s' % text)
        else:
            log.warning(text)

    code = insunits_code(doc)
    if code and code not in MM_PER_UNIT:
        report(_("DXF drawing units code {code} is unknown: the file is imported unscaled, as {app}.").format(
            code=code, app=str(app_units).lower()))
    if factor == 1.0 or not geos:
        return geos

    # a scaled drawing over 1 m while the unscaled one fits in 1 m: the declared units are most likely wrong
    limit = 1000.0 if str(app_units).upper() == 'MM' else 1000.0 / 25.4
    bounds = [g.bounds for g in geos if not g.is_empty]
    if not bounds:
        return geos
    minx, miny = min(b[0] for b in bounds), min(b[1] for b in bounds)
    maxx, maxy = max(b[2] for b in bounds), max(b[3] for b in bounds)
    width, height = maxx - minx, maxy - miny
    size = max(width, height)
    # the message tells the user the sizes and the Transformation scale that reverses the choice
    fmt = '%.6g'
    app_name = str(app_units).lower()
    if factor > 1 and size <= limit < size * factor:
        report(_("DXF drawing units '{units}' ignored: scaled x{factor} the drawing would be {sw} x {sh} {app}, "
                 "larger than 1 m. It is imported unscaled: {w} x {h} {app}. If '{units}' is right, scale the "
                 "object by {factor} in the Transformation plugin (reference: Origin).").format(
            units=name, factor=fmt % factor, sw=fmt % (width * factor), sh=fmt % (height * factor),
            w=fmt % width, h=fmt % height, app=app_name))
        return geos

    report(_("DXF drawing units '{units}': scaled x{factor} to {w} x {h} {app}. If the file was drawn in {app}, "
             "scale the object by {inverse} in the Transformation plugin (reference: Origin).").format(
        units=name, factor=fmt % factor, w=fmt % (width * factor), h=fmt % (height * factor),
        app=app_name, inverse=fmt % (1.0 / factor)))
    return [affinity.scale(g, xfact=factor, yfact=factor, origin=(0, 0)) for g in geos]


class ImportContext:
    """
    Settings of one dxf_to_shapes() call; passed down to every converter (no global state).
    """

    def __init__(self, doc=None, text_mode='stroke', tolerance=None, options=None, kind='geometry', app_units=None):
        """
        :param doc:         ezdxf Document, used for the layer table and the units
        :param text_mode:   'stroke', 'outline' or 'none'; anything else falls back to 'stroke'
        :param tolerance:   flattening tolerance in drawing units; None = derived from $INSUNITS
        :param options:     the application options for the circle steps; the caller passes the live options; without them
                        the factory value is the last fallback of the option chain
        :param kind:        'gerber' or 'geometry': whose circle preferences set the steps of the circles
        :param app_units:   'MM' or 'IN', sets the tolerance of a unitless drawing; None = units of the options
        """
        if text_mode not in TEXT_MODES:
            log.warning("DXF import: unknown text mode %r, using 'stroke'." % (text_mode,))
            text_mode = 'stroke'
        self.doc = doc
        self.text_mode = text_mode
        if app_units is None:
            # the live options of the project know the units; no options: the metric default
            try:
                app_units = options['units']
            except Exception:
                app_units = 'MM'
        self.tolerance = unit_tolerance(doc, app_units) if tolerance is None else tolerance
        self.options = options
        self.kind = kind

    def circle_steps(self, radius):
        """
        :param radius:  radius of a circle in drawing units
        :return:        segments of the full circle by the circle preferences of the object kind; the drawing units
                        come from the flattening tolerance (0.01 mm in drawing units)
        """
        from camlib import object_circle_steps
        mm_per_unit = TOLERANCE_MM / self.tolerance if self.tolerance > 0 else 1.0
        return object_circle_steps(self.options, self.kind, abs(radius) * mm_per_unit, 'MM')

    def layer_of(self, entity):
        """
        :param entity:  ezdxf entity
        :return:        layer name; entities of a block on layer '0' take the layer of their INSERT
        """
        layer = entity.dxf.get('layer', '0')
        if layer == '0':
            source = getattr(entity, 'source_block_reference', None)
            if source is not None and source is not entity:
                return self.layer_of(source)
        return layer

    def layer_hidden(self, entity):
        """
        :param entity:  ezdxf entity
        :return:        True when its layer is switched off or frozen
        """
        if self.doc is None:
            return False
        name = self.layer_of(entity)
        if name not in self.doc.layers:
            return False
        layer = self.doc.layers.get(name)
        return bool(layer.is_off() or layer.is_frozen())

    def is_visible(self, entity):
        """
        :param entity:  ezdxf entity
        :return:        False for invisible entities (also invisible ATTRIBs) and for entities
                        on an off or frozen layer
        """
        if entity.dxf.get('invisible', 0) == 1:
            return False
        if entity.dxftype() == 'ATTRIB' and getattr(entity, 'is_invisible', False):
            return False
        return not self.layer_hidden(entity)


# A CIRCLE copied out of a block with non-uniform scale comes back as an ELLIPSE without any
# trace of its origin. blocks.py tags such copies with this (otherwise unused) LTSCALE value.
CIRCLE_MARK = 0.0123456789


def is_circle_ellipse(entity):
    """
    :param entity:  ezdxf entity
    :return:        True for an ELLIPSE that blocks.py made out of a CIRCLE
    """
    return (entity.dxftype() == 'ELLIPSE'
            and abs(entity.dxf.get('ltscale', 1.0) - CIRCLE_MARK) < 1e-12)
