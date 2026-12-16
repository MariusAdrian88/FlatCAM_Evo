# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# https://github.com/MariusAdrian88/FlatCAM_Evo            #
# File Author: Marius Adrian Stanciu (c)                   #
# Date: 7/18/2021                                          #
# MIT Licence                                              #
# ##########################################################

# inspired from:
# http://www.max-computer.de/x5e/adaption-of-post-processor.html
# https://github.com/FreeCAD/FreeCAD/pull/2876/files

from appPreProcessor import PreProc
import math
import re


class NCCAD9(PreProc):
    # F word: 0.1 mm/s (feed in mm/min / 6, also for inch jobs); the vendor wants F at the end of a moving order, never
    # alone in a line.

    include_header = True
    # the vendor: each line must be closed by CR LF
    windows_line_endings = True
    coordinate_format = "%.*f"
    feedrate_format = '%.*f'
    feedrate_rapid_format = feedrate_format
    feed_word = re.compile(r'(?<![A-Za-z])[Ff][ \t]*-?(?:\d+\.?\d*|\.\d+)')

    def convert_text_units(self, text, factor, to_units, decimals, feed_decimals, state=None, *, expressions='keep'):
        # the F word is always 0.1 mm/s (see feed_word_text), so a units change must leave it the same: the scale 25.4
        # cancels the factor, and the F words of the program (not of the ';' comments) are then written back as they
        # were, so that no digit is lost when feed_decimals is smaller than the decimals of the F word
        from appParsers.ParseGCode import convert_gcode_units
        converted = convert_gcode_units(text, factor, to_units, decimals, feed_decimals, state, expressions=expressions,
                                        inch_feed_scale=25.4)
        old_lines = text.splitlines()
        new_lines = converted.splitlines(keepends=True)
        if len(old_lines) != len(new_lines):
            return converted
        lines = []
        for old, line in zip(old_lines, new_lines):
            code, semicolon, comment = line.partition(';')
            old_words = [m.group(0) for m in self.feed_word.finditer(old.partition(';')[0])]
            if len(old_words) != len(self.feed_word.findall(code)):
                lines.append(line)
                continue
            words = iter(old_words)
            lines.append(self.feed_word.sub(lambda found: next(words), code) + semicolon + comment)
        return ''.join(lines)

    def start_code(self, p):
        units = ' ' + str(p['units']).lower()
        coords_xy = p['xy_toolchange']
        end_coords_xy = p['xy_end']
        gcode = ';This preprocessor outputs GCode suitable for the Max Computer GmbH nccad9 Computer Numeric Control.\n'

        xmin = '%.*f' % (p.coords_decimals, p['obj_options']['xmin'])
        xmax = '%.*f' % (p.coords_decimals, p['obj_options']['xmax'])
        ymin = '%.*f' % (p.coords_decimals, p['obj_options']['ymin'])
        ymax = '%.*f' % (p.coords_decimals, p['obj_options']['ymax'])

        if str(p['obj_options']['type']) == 'Geometry':
            gcode += ';TOOL DIAMETER: ' + str(p['obj_options']['tool_dia']) + units + '\n'
            gcode += ';Feedrate_XY: ' + str(p['feedrate']) + units + '/min' + '\n'
            gcode += ';Feedrate_Z: ' + str(p['z_feedrate']) + units + '/min' + '\n'
            gcode += ';Feedrate rapids ' + str(p['feedrate_rapid']) + units + '/min' + '\n' + '\n'
            gcode += ';Z_Cut: ' + str(p['z_cut']) + units + '\n'
            if p['multidepth'] is True:
                gcode += ';DepthPerCut: ' + str(p['z_depthpercut']) + units + ' <=>' + \
                         str(math.ceil(abs(p['z_cut']) / p['z_depthpercut'])) + ' passes' + '\n'
            gcode += ';Z_Move: ' + str(p['z_move']) + units + '\n'

        elif str(p['obj_options']['type']) == 'Excellon' and p['use_ui'] is True:
            gcode += '\n;TOOLS DIAMETER: \n'
            for tool, val in p['tools'].items():
                gcode += ';Tool: %s -> ' % str(tool) + 'Dia: %s' % str(val["tooldia"]) + '\n'

            gcode += '\n;FEEDRATE Z: \n'
            for tool, val in p['tools'].items():
                gcode += ';Tool: %s -> ' % str(tool) + 'Feedrate: %s' % \
                         str(val['data']["tools_drill_feedrate_z"]) + '\n'

            gcode += '\n;FEEDRATE RAPIDS: \n'
            for tool, val in p['tools'].items():
                gcode += ';Tool: %s -> ' % str(tool) + 'Feedrate Rapids: %s' % \
                         str(val['data']["tools_drill_feedrate_rapid"]) + '\n'

            gcode += '\n;Z_CUT: \n'
            for tool, val in p['tools'].items():
                gcode += ';Tool: %s -> ' % str(tool) + 'Z_Cut: %s' % str(val['data']["tools_drill_cutz"]) + '\n'

            gcode += '\n;Tools Offset: \n'
            for tool, val in p['tools'].items():
                gcode += ';Tool: %s -> ' % str(tool) + 'Offset Z: %s' % \
                         str(val['data']["tools_drill_offset"]) + '\n'

            if p['multidepth'] is True:
                gcode += '\n;DEPTH_PER_CUT: \n'
                for tool, val in p['tools'].items():
                    gcode += ';Tool: %s -> ' % str(tool) + 'DeptPerCut: %s' % \
                             str(val['data']["tools_drill_depthperpass"]) + '\n'

            gcode += '\n;Z_MOVE: \n'
            for tool, val in p['tools'].items():
                gcode += ';Tool: %s -> ' % str(tool) + 'Z_Move: %s' % str(val['data']["tools_drill_travelz"]) + '\n'
            gcode += '\n'

        if p['toolchange'] is True:
            gcode += ';Z Toolchange: ' + str(p['z_toolchange']) + units + '\n'

            if coords_xy is not None:
                gcode += ';X,Y Toolchange: ' + "%.*f, %.*f" % (p.decimals, coords_xy[0],
                                                               p.decimals, coords_xy[1]) + units + '\n'
            else:
                gcode += ';X,Y Toolchange: ' + "None" + units + '\n'

        gcode += ';Z Start: ' + str(p['startz']) + units + '\n'
        gcode += ';Z End: ' + str(p['z_end']) + units + '\n'
        if end_coords_xy is not None:
            gcode += ';X,Y End: ' + "%.*f, %.*f" % (p.decimals, end_coords_xy[0],
                                                    p.decimals, end_coords_xy[1]) + units + '\n'
        else:
            gcode += ';X,Y End: ' + "None" + units + '\n'

        gcode += ';Steps per circle: ' + str(p['steps_per_circle']) + '\n'

        if str(p['obj_options']['type']) == 'Excellon' or str(p['obj_options']['type']) == 'Excellon Geometry':
            gcode += ';Preprocessor Excellon: ' + str(p['pp_excellon_name']) + '\n' + '\n'
        else:
            gcode += ';Preprocessor Geometry: ' + str(p['pp_geometry_name']) + '\n' + '\n'

        gcode += ';X range: ' + '{: >9s}'.format(xmin) + ' ... ' + '{: >9s}'.format(xmax) + ' ' + units + '\n'
        gcode += ';Y range: ' + '{: >9s}'.format(ymin) + ' ... ' + '{: >9s}'.format(ymax) + ' ' + units + '\n\n'

        gcode += ';Spindle Speed: %s RPM\n' % str(p['spindlespeed'])

        gcode += ('G20' if p.units.upper() == 'IN' else 'G21') + "\n"
        gcode += 'G90\n'
        gcode += 'G76 ;Reference-travel to the endswitches'

        return gcode

    def startz_code(self, p):
        if p.startz is not None:
            return 'G00 Z' + self.coordinate_format % (p.coords_decimals, p.startz)
        else:
            return ''

    def lift_code(self, p):
        return 'G00 Z' + self.coordinate_format % (p.coords_decimals, p.z_move) + " " + self.feedrate_rapid_code(p)

    def down_code(self, p):
        return 'G01 Z' + self.coordinate_format % (p.coords_decimals, p.z_cut) + " " + self.inline_z_feedrate_code(p)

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

        if str(p['obj_options']['type']) == 'Excellon':
            no_drills = p['tools'][int(p['tool'])]['nr_drills']

            if toolchangexy is not None:
                gcode = """
M10 O6.0 ; Stop spindle
G00 Z{z_toolchange}
G00 X{x_toolchange} Y{y_toolchange}
M01 Insert tool {tool}
; Change to Tool Dia = {toolC}, Total drills for tool T{tool} = {t_drills}
G76 ; Move to reference point to ensure correct coordinates after tool change
""".format(x_toolchange=self.coordinate_format % (p.coords_decimals, x_toolchange),
           y_toolchange=self.coordinate_format % (p.coords_decimals, y_toolchange),
           z_toolchange=self.coordinate_format % (p.coords_decimals, z_toolchange),
           tool=int(p.tool),
           t_drills=no_drills,
           toolC=toolC_formatted)
            else:
                gcode = """
M10 O6.0 ; Stop spindle
G00 Z{z_toolchange}
G77 ; Move to release position
M01 Insert tool {tool}
;Change to Tool Dia = {toolC}, Total drills for tool T{tool} = {t_drills}
G76 ; Move to reference point to ensure correct coordinates after tool change
""".format(z_toolchange=self.coordinate_format % (p.coords_decimals, z_toolchange),
           tool=int(p.tool),
           t_drills=no_drills,
           toolC=toolC_formatted)

            if f_plunge is True:
                gcode += '\nG0 Z%.*f' % (p.coords_decimals, p.z_move)
            return gcode

        else:
            if toolchangexy is not None:
                gcode = """
M10 O6.0 ; Stop spindle
G00 Z{z_toolchange}
G00 X{x_toolchange} Y{y_toolchange}
M01 Insert tool {tool}  
;Change to Tool Dia = {toolC}
G76 ; Move to reference point to ensure correct coordinates after tool change
""".format(x_toolchange=self.coordinate_format % (p.coords_decimals, x_toolchange),
           y_toolchange=self.coordinate_format % (p.coords_decimals, y_toolchange),
           z_toolchange=self.coordinate_format % (p.coords_decimals, z_toolchange),
           tool=int(p.tool),
           toolC=toolC_formatted)
            else:
                gcode = """
M10 O6.0 ; Stop spindle
G00 Z{z_toolchange}
G77 ; Move to release position
M01 Insert tool {tool}  
;Change to Tool Dia = {toolC}
G76 ; Move to reference point to ensure correct coordinates after tool change
""".format(z_toolchange=self.coordinate_format % (p.coords_decimals, z_toolchange),
           tool=int(p.tool),
           toolC=toolC_formatted)

            if f_plunge is True:
                gcode += '\nG00 Z%.*f' % (p.coords_decimals, p.z_move)
            return gcode

    def up_to_zero_code(self, p):
        return 'G01 Z0 ' + self.inline_z_feedrate_code(p)

    def position_code(self, p):
        x_pos, y_pos = self.bed_xy(p)
        return ('X' + self.coordinate_format + ' Y' + self.coordinate_format) % \
               (p.coords_decimals, x_pos, p.coords_decimals, y_pos)

    def rapid_code(self, p):
        return 'G00 ' + self.position_code(p) + " " + self.feedrate_rapid_code(p)

    def linear_code(self, p):
        return 'G01 ' + self.position_code(p) + " " + self.inline_feedrate_code(p)

    def linear_xyz_code(self, p):
        # one coordinated G01 X Y Z block (helical milling): linear_code with the Z word before the F word
        return 'G01 ' + self.position_code(p) + ' Z' + self.coord(p, p.z_cut) + ' ' + self.inline_feedrate_code(p)

    def end_code(self, p):
        # End Z and the end position; the X-Y move is not made below the Travel Z
        gcode = self.end_moves_code(p, rapid='G0', z_rapid='G00', suffix=" " + self.feedrate_rapid_code(p))

        gcode += '''
G77 ; Move to release position
M10 O6.0 ; Stop spindle
'''
        return gcode

    def feed_word_text(self, p, feed):
        # F is 0.1 mm/s, the same for inch jobs (vendor, max-computer.de): F = feed in mm/min / 6. Rounded once, at the
        # end; a positive feed never becomes F0.0 and the text is never an exponent.
        feed = float(feed)
        if p.units.upper() == 'IN':
            feed *= 25.4
        value = feed / 6.0
        decimals = p.fr_decimals
        rounded = round(value, decimals)
        while value > 0 and rounded == 0 and decimals < 20:
            decimals += 1
            rounded = round(value, decimals)
        text = str(rounded)
        if 'e' in text.lower():
            text = ('%.*f' % (max(decimals, 1), rounded)).rstrip('0')
            text = text + '0' if text.endswith('.') else text
        return 'F' + text

    def feedrate_code(self, p):
        # no separate feed line: every G00/G01 of this post has its own F (the vendor allows no F alone in a line)
        return ''

    def inline_feedrate_code(self, p):
        return self.feed_word_text(p, p.feedrate)

    def inline_z_feedrate_code(self, p):
        return self.feed_word_text(p, p.z_feedrate)

    def z_feedrate_code(self, p):
        return ''

    def feedrate_rapid_code(self, p):
        return self.feed_word_text(p, p.feedrate_rapid)

    def spindle_code(self, p):
        return 'M10 O6.1 ; Start spindle'

    def dwell_code(self, p):
        gcode = 'G04 P' + str(p.dwelltime)
        if p.dwelltime:
            return gcode

    def spindle_stop_code(self, p):
        gcode = 'M10 O6.0 ; Stop spindle'
        return gcode
