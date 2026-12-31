from PyQt6 import QtCore, QtGui, QtWidgets

# App Translation
import gettext
import appTranslation as fcTranslate
import builtins
from appGUI.icon_fallback import icon_or_legacy

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


KEY_ROLE = QtCore.Qt.ItemDataRole.UserRole


def import_entries(app):
    """
    The imports that the Import dialog shows, in groups. Each import calls the same handler as its File -> Import
    menu entry, so the handler opens its own file dialog.

    :return:    a list of (group title, list of entries); an entry is a dict with the keys 'key', 'title',
                'icon', 'ext', 'creates', 'text' and 'run'
    """
    res = app.resource_location
    handlers = app.f_handlers

    vector = [
        {'key': 'svg_geometry', 'title': _('SVG as Geometry'), 'icon_name': 'svg', 'icon_size': 16, 'ext': '.svg',
         'creates': _('Geometry object'),
         'text': _('Reads the paths, the shapes and the text of a Scalable Vector Graphics file. '
                   'Use it for artwork that you mill, cut or engrave. You can select more than one file.'),
         'run': lambda: handlers.on_file_import_svg('geometry')},
        {'key': 'svg_gerber', 'title': _('SVG as Gerber'), 'icon_name': 'svg', 'icon_size': 16, 'ext': '.svg',
         'creates': _('Gerber object'),
         'text': _('Reads the paths, the shapes and the text of a Scalable Vector Graphics file. '
                   'Use it for copper, solder mask or silkscreen artwork that the isolation and the copper '
                   'clearing plugins process. You can select more than one file.'),
         'run': lambda: handlers.on_file_import_svg('gerber')},
        {'key': 'dxf_geometry', 'title': _('DXF as Geometry'), 'icon_name': 'dxf', 'icon_size': 16, 'ext': '.dxf',
         'creates': _('Geometry object'),
         'text': _('Reads the lines, the arcs, the circles, the polylines, the splines and the blocks of an '
                   'AutoCAD drawing. Use it for mechanical outlines and for artwork that you mill, cut or engrave.'),
         'run': lambda: handlers.on_file_import_dxf('geometry')},
        {'key': 'dxf_gerber', 'title': _('DXF as Gerber'), 'icon_name': 'dxf', 'icon_size': 16, 'ext': '.dxf',
         'creates': _('Gerber object'),
         'text': _('Reads the lines, the arcs, the circles, the polylines, the splines and the blocks of an '
                   'AutoCAD drawing. Use it for copper artwork that the isolation and the copper clearing '
                   'plugins process.'),
         'run': lambda: handlers.on_file_import_dxf('gerber')},
        {'key': 'hpgl2', 'title': _('HPGL2 as Geometry'), 'icon_name': 'dxf', 'icon_size': 16, 'ext': '.plt',
         'creates': _('Geometry object'),
         'text': _('Reads the pen moves of an HPGL/2 plot file, the format of pen plotters and vinyl cutters.'),
         'run': lambda: handlers.on_file_open_hpgl2()},
    ]
    if getattr(app, 'pdf_tool', None) is not None:
        vector.append(
            {'key': 'pdf', 'title': _('PDF'), 'icon_name': 'pdf', 'icon_size': 32, 'ext': '.pdf',
             'creates': _('Gerber and Excellon objects'),
             'text': _('Reads the vector artwork of a PDF file, for example a PCB print from an EDA program. '
                       'Each layer becomes a Gerber object. The drill holes become an Excellon object.'),
             'run': lambda: app.pdf_tool.run(toggle=True)})

    raster = []
    if getattr(app, 'image_tool', None) is not None:
        raster.append(
            {'key': 'image', 'title': _('Image'), 'icon_name': 'image', 'icon_size': 32, 'ext': '.bmp .png .jpg .jpeg',
             'creates': _('Geometry or Gerber object'),
             'text': _('Opens the Image Import plugin in the Plugins tab. The plugin converts a raster image '
                       'to polygons, by the black and white mask or by the trace of the outlines. '
                       'Load the image and set the options in the plugin.'),
             'run': lambda: app.image_tool.run(toggle=True)})

    board_text = _('A dialog lets you select the layers and the drills to import. '
                   'Each selected layer becomes a Gerber object. The drills become Excellon objects.')
    boards = [
        {'key': 'pcbdoc', 'title': _('Altium PCB'), 'ext': '.PcbDoc',
         'text': _('Reads a native Altium Designer board.'),
         'run': lambda: handlers.on_file_import_pcbdoc()},
        {'key': 'cspcbdoc', 'title': _('CircuitStudio / CircuitMaker PCB'), 'ext': '.CSPcbDoc',
         'text': _('Reads a native Altium CircuitStudio or CircuitMaker board, including split planes.'),
         'run': lambda: handlers.on_file_import_cspcbdoc()},
        {'key': 'proteus', 'title': _('Proteus PCB'), 'ext': '.pdsprj',
         'text': _('Reads a native Proteus 8 or 9 project. If the project has more than one board, '
                   'the import reads the boards one after the other.'),
         'run': lambda: handlers.on_file_import_proteus()},
        {'key': 'kicad_pcb', 'title': _('KiCad PCB'), 'ext': '.kicad_pcb',
         'text': _('Reads a native KiCad board.'),
         'run': lambda: handlers.on_file_import_kicad_pcb()},
        {'key': 'sprint_layout', 'title': _('Sprint Layout 6'), 'ext': '.lay6',
         'text': _('Reads a native Sprint Layout 6 board.'),
         'run': lambda: handlers.on_file_import_sprint_layout()},
        {'key': 'eagle_brd', 'title': _('Eagle Board'), 'ext': '.brd',
         'text': _('Reads a native Eagle board, the XML format of Eagle 6 and later.'),
         'run': lambda: handlers.on_file_import_eagle_brd()},
        {'key': 'allegro_brd', 'title': _('OrCAD/Allegro Board'), 'ext': '.brd',
         'text': _('Reads a native OrCAD or Allegro board, the binary format.'),
         'run': lambda: handlers.on_file_import_allegro_brd()},
        {'key': 'diptrace', 'title': _('DipTrace PCB'), 'ext': '.dip',
         'text': _('Reads supported native DipTrace boards, including multilayer designs. '
                   'Imports saved copper, pads, vias, drilling, outlines, mask, paste and documentation layers. '
                   'Unsupported records and unavailable artwork are reported during import.'),
         'run': lambda: handlers.on_file_import_diptrace()},
        {'key': 'target3001', 'title': _('Target3001 PCB'), 'ext': '.T3001',
         'text': _('Reads native TARGET boards. Formats 10031 (TARGET 17) and 10051 are tested; '
                   'other serialization versions are attempted with a warning. '
                   'Imports copper, pads, vias, drilling, outlines, mask, paste and graphic layers. '
                   'Text labels use reconstructed stroke lettering. '
                   'Unreadable or unsupported records and a missing closed outline stop the import.'),
         'run': lambda: handlers.on_file_import_target3001()},
        {'key': 'cadstar', 'title': _('CADSTAR PCB'), 'ext': '.cpa',
         'text': _('Reads a CADSTAR PCB archive (.cpa text export). '
                   'Imports copper, pads, vias, drilling, outlines, mask, paste and documentation layers. '
                   'Unsupported records are reported during import.'),
         'run': lambda: handlers.on_file_import_cadstar()},
        {'key': 'geda_pcb', 'title': _('gEDA PCB'), 'ext': '.pcb',
         'text': _('Reads a native gEDA pcb text board. Imports the copper on all copper layers, '
                   'the solder mask and paste, the silkscreen and the outline, with the saved pad and via sizes '
                   'and drills. Additional named layers are saved, and a fabrication drawing is generated.'),
         'run': lambda: handlers.on_file_import_geda_pcb()},
        {'key': 'pads', 'title': _('PADS Layout PCB'), 'ext': '.asc .pcb',
         'text': _('Reads PADS Layout ASCII 9.4 to 10.0 and V2005.0, and native binary 0x2026/0x2027. '
                   'Imports tracks, pads, vias, drilling, outlines and explicit mask/paste shapes. '
                   'Pours, teardrops and lettering are reconstructed. Attribute labels of copper layers '
                   'go to the silkscreen layers. '
                   'Review the import warnings and generated artwork before manufacture.'),
         'run': lambda: handlers.on_file_import_pads()},
        {'key': 'easyeda_pro', 'title': _('EasyEDA Pro PCB'), 'ext': '.epro .epro2 .epcb .zip',
         'text': _('Reads an EasyEDA Pro project (V2 and V3) or a single PCB document. '
                   'Imports tracks, pads, vias, stored pour fills, drilling, outlines and mask/paste openings. '
                   'Text is skipped. Unsupported copper stops the import.'),
         'run': lambda: handlers.on_file_import_easyeda_pro()},
        {'key': 'librepcb', 'title': _('LibrePCB Project'), 'ext': '.lpp .lppz .lp',
         'text': _('Reads a native LibrePCB root project (.lpp) with its neighbouring project files, '
                   'or a self-contained zipped project (.lppz). '
                   'If the project has more than one board, the import asks which board to use. '
                   'Imports the copper and technical layers and the drill groups. '
                   'Copper lettering uses the embedded project font. Technical text is not imported. '
                   'An explicitly selected board.lp needs its complete project '
                   'library; otherwise the import stops with an error.'),
         'run': lambda: handlers.on_file_import_librepcb()},
        {'key': 'odb', 'title': _('ODB++ Job'), 'ext': '.tgz .zip',
         'text': _('Reads an ODB++ job: a .tgz, .tar or .zip archive, or the matrix file of an unpacked job. '
                   'Imports the graphic layers, the drill layers and the board profile of one step.'),
         'run': lambda: handlers.on_file_import_odb()},
        {'key': 'ipc2581', 'title': _('IPC-2581 Board'), 'ext': '.xml .cvg .gz .zip',
         'text': _('Reads an IPC-2581 revision B or C file, plain, gzip or zip. '
                   'Imports the copper, mask, paste, silkscreen and outline layers, '
                   'the plated and non-plated holes with slots, and the board profile of one step. '
                   'Unsupported copper shapes stop the import.'),
         'run': lambda: handlers.on_file_import_ipc2581()},
    ]
    for entry in boards:
        entry['icon'] = res + '/import.png'
        entry['creates'] = _('Gerber and Excellon objects')
        entry['text'] = '%s %s' % (entry['text'], board_text)

    groups = [(_('Vector Files'), vector), (_('Raster Images'), raster), (_('PCB Boards'), boards)]
    return [(title, entries) for title, entries in groups if entries]


def entry_icon(app, entry):
    """The icon of an import entry: the themed icon of a named entry, the theme-resolved
    raster path of the rest.

    The named entries carry no path: their legacy fallback file follows the legacy naming
    convention ``/<name><size>.png``. The board entries keep the ``import.png`` raster path;
    the theme covers ``import``, so the path resolves through the theme with that raster as
    the fallback under ``resource_location``.
    """
    icon_name = entry.get('icon_name')
    if icon_name is not None:
        size = entry.get('icon_size', 16)
        return icon_or_legacy(app, icon_name, size, '/%s%d.png' % (icon_name, size))
    base = entry['icon'].rsplit('/', 1)[-1]
    return icon_or_legacy(app, base, 26, '/' + base)


class ImportDialog(QtWidgets.QDialog):
    """
    The Import dialog of the Project menu. The left side lists the imports in groups, the right side shows the
    details of the selected import. Import closes the dialog; the caller then runs the selected import.
    """

    def __init__(self, app, parent=None, last_key=None):
        super().__init__(parent)
        self.app = app
        self.setWindowTitle(_("Import"))
        self.setWindowIcon(icon_or_legacy(app, 'import', 26, '/import.png'))
        self.setMinimumSize(640, 400)
        self.resize(760, 460)

        self.entries = {}

        # Left side: the filter and the list of the imports
        left = QtWidgets.QWidget()
        left_lay = QtWidgets.QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)

        self.filter_entry = QtWidgets.QLineEdit()
        self.filter_entry.setPlaceholderText(_("Search"))
        self.filter_entry.setClearButtonEnabled(True)
        left_lay.addWidget(self.filter_entry)

        self.tree = QtWidgets.QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setRootIsDecorated(False)
        self.tree.setIndentation(14)
        self.tree.setUniformRowHeights(True)
        self.tree.setIconSize(QtCore.QSize(16, 16))
        left_lay.addWidget(self.tree)

        # Right side: the details of the selected import
        right = QtWidgets.QWidget()
        right_lay = QtWidgets.QVBoxLayout(right)
        right_lay.setContentsMargins(12, 0, 0, 0)

        head_lay = QtWidgets.QHBoxLayout()
        self.icon_label = QtWidgets.QLabel()
        self.icon_label.setFixedSize(32, 32)
        head_lay.addWidget(self.icon_label)
        self.title_label = QtWidgets.QLabel()
        title_font = self.title_label.font()
        title_font.setBold(True)
        title_font.setPointSizeF(title_font.pointSizeF() * 1.3)
        self.title_label.setFont(title_font)
        head_lay.addWidget(self.title_label, stretch=1)
        right_lay.addLayout(head_lay)

        form = QtWidgets.QFormLayout()
        form.setLabelAlignment(QtCore.Qt.AlignmentFlag.AlignLeft)
        self.ext_label = QtWidgets.QLabel()
        self.creates_label = QtWidgets.QLabel()
        form.addRow('%s:' % _("File type"), self.ext_label)
        form.addRow('%s:' % _("Creates"), self.creates_label)
        right_lay.addLayout(form)
        right_lay.addSpacing(8)

        self.details_label = QtWidgets.QLabel()
        self.details_label.setWordWrap(True)
        self.details_label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.details_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop | QtCore.Qt.AlignmentFlag.AlignLeft)
        right_lay.addWidget(self.details_label)
        right_lay.addStretch(1)

        self.hint_label = QtWidgets.QLabel(_("Click Import to select the file."))
        self.hint_label.setEnabled(False)
        right_lay.addWidget(self.hint_label)

        self.splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        self.splitter.addWidget(left)
        self.splitter.addWidget(right)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([260, 500])

        self.buttons = QtWidgets.QDialogButtonBox()
        self.import_button = self.buttons.addButton(_("Import..."), QtWidgets.QDialogButtonBox.ButtonRole.AcceptRole)
        self.import_button.setDefault(True)
        self.buttons.addButton(QtWidgets.QDialogButtonBox.StandardButton.Cancel)

        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(self.splitter, stretch=1)
        layout.addWidget(self.buttons)

        self.build_tree()

        self.tree.currentItemChanged.connect(self.on_current_changed)
        self.tree.itemActivated.connect(self.on_item_activated)
        self.filter_entry.textChanged.connect(self.apply_filter)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

        if last_key not in self.entries:
            last_key = next(iter(self.entries), None)
        self.select(last_key)
        self.on_current_changed(self.tree.currentItem())
        self.tree.setFocus()

    def build_tree(self):
        for title, entries in import_entries(self.app):
            group = QtWidgets.QTreeWidgetItem(self.tree, [title])
            font = group.font(0)
            font.setBold(True)
            group.setFont(0, font)
            # a group is a header: it cannot be selected
            group.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
            for entry in entries:
                item = QtWidgets.QTreeWidgetItem(group, [entry['title']])
                item.setIcon(0, entry_icon(self.app, entry))
                item.setToolTip(0, '%s (%s)' % (entry['title'], entry['ext']))
                item.setData(0, KEY_ROLE, entry['key'])
                self.entries[entry['key']] = entry
            group.setExpanded(True)

    def items(self):
        for g_idx in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(g_idx)
            for c_idx in range(group.childCount()):
                yield group.child(c_idx)

    def keys(self):
        return list(self.entries)

    def visible_keys(self):
        return [item.data(0, KEY_ROLE) for item in self.items() if not item.isHidden()]

    def select(self, key):
        for item in self.items():
            if item.data(0, KEY_ROLE) == key:
                self.tree.setCurrentItem(item)
                return

    def selected_key(self):
        item = self.tree.currentItem()
        if item is None or item.isHidden():
            return None
        return item.data(0, KEY_ROLE)

    def apply_filter(self, text):
        words = text.lower().split()
        for g_idx in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(g_idx)
            shown = 0
            for c_idx in range(group.childCount()):
                item = group.child(c_idx)
                entry = self.entries[item.data(0, KEY_ROLE)]
                haystack = ' '.join((entry['title'], entry['ext'], entry['creates'], group.text(0))).lower()
                match = all(word in haystack for word in words)
                item.setHidden(not match)
                shown += match
            group.setHidden(shown == 0)

        if self.selected_key() is None:
            visible = self.visible_keys()
            if visible:
                self.select(visible[0])
            else:
                self.tree.setCurrentItem(None)
        self.on_current_changed(self.tree.currentItem())

    def on_current_changed(self, current, previous=None):
        key = self.selected_key() if current is not None else None
        entry = self.entries.get(key)
        self.import_button.setEnabled(entry is not None)
        self.hint_label.setVisible(entry is not None)
        if entry is None:
            self.icon_label.clear()
            if self.visible_keys():
                self.title_label.setText(_("Select an import in the list."))
            else:
                self.title_label.setText(_("No import matches the search."))
            self.ext_label.clear()
            self.creates_label.clear()
            self.details_label.clear()
            return
        self.icon_label.setPixmap(entry_icon(self.app, entry).pixmap(32, 32))
        self.title_label.setText(entry['title'])
        self.ext_label.setText(entry['ext'])
        self.creates_label.setText(entry['creates'])
        self.details_label.setText(entry['text'])

    def on_item_activated(self, item, column=0):
        if item.data(0, KEY_ROLE) is not None:
            self.accept()

    def accept(self):
        if self.selected_key() is None:
            return
        super().accept()

    def run_selected(self):
        entry = self.entries.get(self.selected_key())
        if entry is not None:
            entry['run']()
