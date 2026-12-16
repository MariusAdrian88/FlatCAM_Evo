# ##########################################################
# FlatCAM: 2D Post-processing for Manufacturing            #
# http://flatcam.org                                       #
# File Author: Marius Adrian Stanciu (c)                   #
# Date: 3/10/2019                                          #
# MIT Licence                                              #
# ##########################################################

from appPreProcessor import PreProc
import math


class Toolchange_Probe_MACH3(PreProc):

    include_header = True
    coordinate_format = "%.*f"
    feedrate_format = '%.*f'

    def start_code(self, p):
        units = ' ' + str(p['units']).lower()
        coords_xy = p['xy_toolchange']
        end_coords_xy = p['xy_end']
        gcode = '(This preprocessor is used with MACH3 with probing height.)\n\n'

        xmin = '%.*f' % (p.coords_decimals, p['obj_options']['xmin'])
        xmax = '%.*f' % (p.coords_decimals, p['obj_options']['xmax'])
        ymin = '%.*f' % (p.coords_decimals, p['obj_options']['ymin'])
        ymax = '%.*f' % (p.coords_decimals, p['obj_options']['ymax'])

        if str(p['obj_options']['type']) == 'Geometry':
            gcode += '(TOOL DIAMETER: ' + str(p['obj_options']['tool_dia']) + units + ')\n'
            gcode += '(Feedrate_XY: ' + str(p['feedrate']) + units + '/min' + ')\n'
            gcode += '(Feedrate_Z: ' + str(p['z_feedrate']) + units + '/min' + ')\n'
            gcode += '(Feedrate rapids ' + str(p['feedrate_rapid']) + units + '/min' + ')\n' + '\n'
            gcode += '(Z_Cut: ' + str(p['z_cut']) + units + ')\n'
            if p['multidepth'] is True:
                gcode += '(DepthPerCut: ' + str(p['z_depthpercut']) + units + ' <=>' + \
                         str(math.ceil(abs(p['z_cut']) / p['z_depthpercut'])) + ' passes' + ')\n'
            gcode += '(Z_Move: ' + str(p['z_move']) + units + ')\n'

        elif str(p['obj_options']['type']) == 'Excellon' and p['use_ui'] is True:
            gcode += '\n(TOOLS DIAMETER: )\n'
            for tool, val in p['tools'].items():
                gcode += '(Tool: %s -> ' % str(tool) + 'Dia: %s' % str(val["tooldia"]) + ')\n'

            gcode += '\n(FEEDRATE Z: )\n'
            for tool, val in p['tools'].items():
                gcode += '(Tool: %s -> ' % str(tool) + 'Feedrate: %s' % \
                         str(val['data']["tools_drill_feedrate_z"]) + ')\n'

            gcode += '\n(FEEDRATE RAPIDS: )\n'
            for tool, val in p['tools'].items():
                gcode += '(Tool: %s -> ' % str(tool) + 'Feedrate Rapids: %s' % \
                         str(val['data']["tools_drill_feedrate_rapid"]) + ')\n'

            gcode += '\n(Z_CUT: )\n'
            for tool, val in p['tools'].items():
                gcode += '(Tool: %s -> ' % str(tool) + 'Z_Cut: %s' % str(val['data']["tools_drill_cutz"]) + ')\n'

            gcode += '\n(Tools Offset: )\n'
            for tool, val in p['tools'].items():
                gcode += '(Tool: %s -> ' % str(tool) + 'Offset Z: %s' % \
                         str(val['data']["tools_drill_offset"]) + ')\n'

            if p['multidepth'] is True:
                gcode += '\n(DEPTH_PER_CUT: )\n'
                for tool, val in p['tools'].items():
                    gcode += '(Tool: %s -> ' % str(tool) + 'DeptPerCut: %s' % \
                             str(val['data']["tools_drill_depthperpass"]) + ')\n'

            gcode += '\n(Z_MOVE: )\n'
            for tool, val in p['tools'].items():
                gcode += '(Tool: %s -> ' % str(tool) + 'Z_Move: %s' % str(val['data']["tools_drill_travelz"]) + ')\n'
            gcode += '\n'

        if p['toolchange'] is True:
            gcode += '(Z Toolchange: ' + str(p['z_toolchange']) + units + ')\n'

            if coords_xy is not None:
                gcode += '(X,Y Toolchange: ' + "%.*f, %.*f" % (p.decimals, coords_xy[0],
                                                               p.decimals, coords_xy[1]) + units + ')\n'
            else:
                gcode += '(X,Y Toolchange: ' + "None" + units + ')\n'

        gcode += '(Z Start: ' + str(p['startz']) + units + ')\n'
        gcode += '(Z End: ' + str(p['z_end']) + units + ')\n'
        if end_coords_xy is not None:
            gcode += '(X,Y End: ' + "%.*f, %.*f" % (p.decimals, end_coords_xy[0],
                                                    p.decimals, end_coords_xy[1]) + units + ')\n'
        else:
            gcode += '(X,Y End: ' + "None" + units + ')\n'
        gcode += '(Steps per circle: ' + str(p['steps_per_circle']) + ')\n'

        if str(p['obj_options']['type']) == 'Excellon' or str(p['obj_options']['type']) == 'Excellon Geometry':
            gcode += '(Preprocessor Excellon: ' + str(p['pp_excellon_name']) + ')\n' + '\n'
        else:
            gcode += '(Preprocessor Geometry: ' + str(p['pp_geometry_name']) + ')\n' + '\n'

        gcode += '(X range: ' + '{: >9s}'.format(xmin) + ' ... ' + '{: >9s}'.format(xmax) + ' ' + units + ')\n'
        gcode += '(Y range: ' + '{: >9s}'.format(ymin) + ' ... ' + '{: >9s}'.format(ymax) + ' ' + units + ')\n\n'

        gcode += '(Spindle Speed: %s RPM)\n' % str(p['spindlespeed'])

        gcode += ('G20\n' if p.units.upper() == 'IN' else 'G21\n')
        gcode += 'G90\n'
        gcode += 'G17\n'
        gcode += 'G94\n'

        return gcode

    def startz_code(self, p):
        g = ''
        if p.startz is not None:
            g += 'G00 Z' + self.coord(p, p.startz) + '\n'
        g += '(MSG, WARNING: Make sure you do zero on all axis. ' \
             'For Z axis, since it will be probed, make a rough estimate and do a zero.)\n'
        g += 'M0'
        return g

    def lift_code(self, p):
        return 'G00 Z' + self.coordinate_format % (p.coords_decimals, p.z_move)

    def down_code(self, p):
        return 'G01 Z' + self.coordinate_format % (p.coords_decimals, p.z_cut)

    def toolchange_code(self, p):
        z_toolchange = p.z_toolchange
        toolchangexy = p.xy_toolchange
        f_plunge = p.f_plunge

        if toolchangexy is not None:
            x_toolchange = toolchangexy[0]
            y_toolchange = toolchangexy[1]
        else:
            x_toolchange = 0.0
            y_toolchange = 0.0

        no_drills = 1

        if p.startz is not None and p.is_first_tool:
            z_toolchange = p.startz

        toolC_formatted = '%.*f' % (p.decimals, p.toolC)

        # the thickness of the touch plate that lies on top of the material; old jobs do not have it
        probe_plate = float(p.get('probe_plate') or 0.0)
        z_plate = self.coordinate_format % (p.coords_decimals, probe_plate) if probe_plate else '0'
        plate_msg = ' ||| Plate = %.*f' % (p.decimals, probe_plate) if probe_plate else ''

        if str(p['obj_options']['type']) == 'Excellon':
            no_drills = p['tools'][int(p['tool'])]['nr_drills']

            if toolchangexy is not None:
                gcode = """
M5
G00 Z{z_toolchange}
G00 X{x_toolchange} Y{y_toolchange}
T{tool}
M6
(MSG, Change to Tool Dia = {toolC} ||| CONNECT THE PROBE{plate_msg} ||| Drills for this tool = {t_drills})
M0
F{feedrate_probe}
G31 Z{z_p_depth}
G92 Z{z_plate}
G00 Z{z_in_between}
F{feedrate_probe_slow}
G31 Z{z_p_depth}
G92 Z{z_plate}
G00 Z{z_move}
(MSG, Remove any clips or other devices used for probing. CNC work is resuming ...)
M0
""".format(x_toolchange=self.coordinate_format % (p.coords_decimals, x_toolchange),
           y_toolchange=self.coordinate_format % (p.coords_decimals, y_toolchange),
           z_toolchange=self.coordinate_format % (p.coords_decimals, z_toolchange),
           z_move=self.coordinate_format % (p.coords_decimals, p.z_move),
           z_in_between=self.coordinate_format % (p.coords_decimals, probe_plate + p.z_move / 2),
           z_plate=z_plate,
           feedrate_probe=str(self.feedrate_format % (p.fr_decimals, p.feedrate_probe)),
           feedrate_probe_slow=str(self.feedrate_format % (p.fr_decimals, (p.feedrate_probe / 2))),
           z_p_depth=self.coordinate_format % (p.coords_decimals, p.z_p_depth),
           tool=int(p.tool),
           t_drills=no_drills,
           plate_msg=plate_msg,
           toolC=toolC_formatted)
            else:
                gcode = """
M5
G00 Z{z_toolchange}
T{tool}
M6
(MSG, Change to Tool Dia = {toolC} ||| CONNECT THE PROBE{plate_msg} ||| Drills for this tool = {t_drills})
M0
F{feedrate_probe}
G31 Z{z_p_depth}
G92 Z{z_plate}
G00 Z{z_in_between}
F{feedrate_probe_slow}
G31 Z{z_p_depth}
G92 Z{z_plate}
G00 Z{z_move}
(MSG, Remove any clips or other devices used for probing. CNC work is resuming ...)
M0
""".format(z_toolchange=self.coordinate_format % (p.coords_decimals, z_toolchange),
           z_move=self.coordinate_format % (p.coords_decimals, p.z_move),
           z_in_between=self.coordinate_format % (p.coords_decimals, probe_plate + p.z_move / 2),
           z_plate=z_plate,
           feedrate_probe=str(self.feedrate_format % (p.fr_decimals, p.feedrate_probe)),
           feedrate_probe_slow=str(self.feedrate_format % (p.fr_decimals, (p.feedrate_probe / 2))),
           z_p_depth=self.coordinate_format % (p.coords_decimals, p.z_p_depth),
           tool=int(p.tool),
           t_drills=no_drills,
           plate_msg=plate_msg,
           toolC=toolC_formatted)

            # if f_plunge is True:
            #     gcode += '\nG00 Z%.*f' % (p.coords_decimals, p.z_move)
            return gcode

        else:
            if toolchangexy is not None:
                gcode = """
M5
G00 Z{z_toolchange}
G00 X{x_toolchange} Y{y_toolchange}
T{tool}
M6
(MSG, Change to Tool Dia = {toolC} ||| CONNECT THE PROBE{plate_msg})
M0
F{feedrate_probe}
G31 Z{z_p_depth}
G92 Z{z_plate}
G00 Z{z_in_between}
F{feedrate_probe_slow}
G31 Z{z_p_depth}
G92 Z{z_plate}
G00 Z{z_move}
(MSG, Remove any clips or other devices used for probing. CNC work is resuming ...)
M0
""".format(x_toolchange=self.coordinate_format % (p.coords_decimals, x_toolchange),
           y_toolchange=self.coordinate_format % (p.coords_decimals, y_toolchange),
           z_toolchange=self.coordinate_format % (p.coords_decimals, z_toolchange),
           z_move=self.coordinate_format % (p.coords_decimals, p.z_move),
           z_in_between=self.coordinate_format % (p.coords_decimals, probe_plate + p.z_move / 2),
           z_plate=z_plate,
           feedrate_probe=str(self.feedrate_format % (p.fr_decimals, p.feedrate_probe)),
           feedrate_probe_slow=str(self.feedrate_format % (p.fr_decimals, (p.feedrate_probe / 2))),
           z_p_depth=self.coordinate_format % (p.coords_decimals, p.z_p_depth),
           tool=int(p.tool),
           plate_msg=plate_msg,
           toolC=toolC_formatted)
            else:
                gcode = """
M5
G00 Z{z_toolchange}
T{tool}
M6
(MSG, Change to Tool Dia = {toolC} ||| CONNECT THE PROBE{plate_msg})
M0
F{feedrate_probe}
G31 Z{z_p_depth}
G92 Z{z_plate}
G00 Z{z_in_between}
F{feedrate_probe_slow}
G31 Z{z_p_depth}
G92 Z{z_plate}
G00 Z{z_move}
(MSG, Remove any clips or other devices used for probing. CNC work is resuming ...)
M0
""".format(z_toolchange=self.coordinate_format % (p.coords_decimals, z_toolchange),
           z_move=self.coordinate_format % (p.coords_decimals, p.z_move),
           z_in_between=self.coordinate_format % (p.coords_decimals, probe_plate + p.z_move / 2),
           z_plate=z_plate,
           feedrate_probe=str(self.feedrate_format % (p.fr_decimals, p.feedrate_probe)),
           feedrate_probe_slow=str(self.feedrate_format % (p.fr_decimals, (p.feedrate_probe / 2))),
           z_p_depth=self.coordinate_format % (p.coords_decimals, p.z_p_depth),
           tool=int(p.tool),
           plate_msg=plate_msg,
           toolC=toolC_formatted)

            # if f_plunge is True:
            #     gcode += '\nG00 Z%.*f' % (p.coords_decimals, p.z_move)
            return gcode

    def up_to_zero_code(self, p):
        return 'G01 Z0'

    def rapid_code(self, p):
        return 'G00 ' + self.position_code(p)

    def linear_code(self, p):
        return 'G01 ' + self.position_code(p)

    def linear_xyz_code(self, p):
        # one coordinated X Y Z cut in absolute coordinates (helical milling); the feed is the modal one
        return self.linear_with_z(p)

    def end_code(self, p):
        # End Z and the end position; the X-Y move is not made below the Travel Z
        gcode = self.end_moves_code(p, rapid='G00')
        return gcode

    def feedrate_code(self, p):
        return 'G01 F' + str(self.feedrate_format % (p.fr_decimals, p.feedrate))

    def z_feedrate_code(self, p):
        return 'G01 F' + str(self.feedrate_format % (p.fr_decimals, p.z_feedrate))

    def spindle_code(self, p):
        sdir = {'CW': 'M03', 'CCW': 'M04'}[p.spindledir]
        if p.spindlespeed:
            return '%s S%s' % (sdir, str(p.spindlespeed))
        else:
            return sdir

    def dwell_code(self, p):
        if p.dwelltime:
            return 'G4 P' + str(p.dwelltime)
        return ''

    def spindle_stop_code(self, p):
        return 'M05'
