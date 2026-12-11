import glob
import html
import io
import math
import os
import re
import shutil
import time
import traceback
import zipfile
from collections import OrderedDict
from urllib.parse import quote as urlquote
from xml.etree import ElementTree

from qwc_services_core.database import DatabaseEngine
from sqlalchemy.sql import text as sql_text

from .cache_utils import cached_file_valid, stamp_cached_file
from .dnd_form_generator import DnDFormGenerator
from .qgs_reader_utils import element_attr, element_find_by_attribute, element_text, find_maplayer, pg_project_mtime


class QGSReader:
    """ Read QGIS projects and extract data for QWC config """

    def __init__(self, generator_config, logger, assets_dir, use_cached_project_metadata):
        """Constructor

        :param obj config: Config generator config
        :param Logger logger: Application logger
        :param string assets_dir: Assets directory
        :param bool use_cached_project_metadata: Whether to use cached project metadata
        """
        self.generator_config = generator_config
        self.logger = logger
        self.assets_dir = assets_dir
        self.use_cached_project_metadata = use_cached_project_metadata

        self.qgs_resources_path = generator_config.get('qgis_projects_base_dir')
        self.qgs_ext = generator_config.get('qgis_project_extension')
        self.nested_nrels = generator_config.get('generate_nested_nrel_forms')

        self.qgs_project_cache = {}
        # Modification times in nanoseconds, truncated to milliseconds as not all file systems store finer times
        self.qgs_project_mtimes = {}
        # Modification time of the project of each theme, including the projects it embeds
        self.theme_mtimes = {}

        self.db_engine = DatabaseEngine()


    def read(self, map_prefix, theme_item, edit_datasets, global_print_layouts):
        """Read QGIS project file and return project metadata on success

        :param str map_prefix: QGS basename with the path component relative to projects base dir
        :param object theme_item: theme item
        ;param list edit_datasets: list of datasets for which to gather edit metadata
        :param list global_print_layouts: Global print layouts
        """

        if map_prefix.startswith("pg/"):
            parts = map_prefix.split("/")
            qgs_dir = self.qgs_resources_path
            qgs_filename = f'postgresql:///?service=qgisprojects&schema={parts[1]}&project={parts[2]}'
            qgs_path = qgs_filename
        else:
            qgs_filename = map_prefix + self.qgs_ext
            qgs_path = os.path.join(self.qgs_resources_path, qgs_filename)
            qgs_dir = os.path.dirname(qgs_path)

        root = self.__read_project(qgs_filename, qgs_path)
        if root is None:
            return None
        mtimes = [self.qgs_project_mtimes.get(qgs_path)]

        # Check if WMSUseLayerIDs is set
        if element_text(root.find('./properties/WMSUseLayerIDs')) == "true" \
            or element_text(root.find("./properties/properties[@name='WMSUseLayerIDs']")) == "true"\
        :
            self.logger.warning(
                f"'Use layer ids as names' is checked in the QGIS Server properties of '{qgs_filename}', "
                "which is not properly supported by QWC"
            )

        # Check if WMSSkipNameForGroup is set
        if element_text(root.find('./properties/WMSSkipNameForGroup')) == "true" \
            or element_text(root.find("./properties/properties[@name='WMSSkipNameForGroup']")) == "true"\
        :
            self.logger.warning(
                f"'Skip name attribute for groups' is checked in the QGIS Server properties of '{qgs_filename}', "
                "which is not properly supported by QWC"
            )

        # Build layername -> shortname lookup and layerid -> shortname lookup
        shortname_map = {}
        shortname_id_map = {}
        geom_types = {}
        for maplayer in root.findall('.//maplayer'):
            if maplayer.get("embedded") == "1":
                embedded_qgs_path = os.path.join(os.path.dirname(qgs_path), maplayer.get('project'))
                embedded_qgs_filename = os.path.relpath(embedded_qgs_path, self.qgs_resources_path)
                embedded_root = self.__read_project(embedded_qgs_filename, embedded_qgs_path)
                mtimes.append(self.qgs_project_mtimes.get(embedded_qgs_path))
                for embedded_maplayer in embedded_root.findall(".//maplayer"):
                    if element_text(embedded_maplayer.find("id")) == maplayer.get("id"):
                        maplayer = embedded_maplayer
                        break
                else:
                    continue

            layerid = element_text(maplayer.find('id'))
            layername = element_text(maplayer.find('layername'))
            if layerid is not None and layername is not None:
                shortname = element_text(maplayer.find('shortname'), layername)
                shortname_map[layername] = shortname
                shortname_id_map[layerid] = shortname
                geom_types[layerid] = maplayer.get('wkbType')

        # The project of an embedded group is only referenced in the layer tree
        for option in root.findall(".//layer-tree-group/customproperties//Option[@name='embedded_project']"):
            embedded_qgs_path = os.path.join(os.path.dirname(qgs_path), option.get('value'))
            if os.path.exists(embedded_qgs_path):
                mtimes.append(os.stat(embedded_qgs_path).st_mtime_ns // 10**6 * 10**6)
        self.theme_mtimes[map_prefix] = None if None in mtimes else max(mtimes)

        relations = {}
        for relation in root.findall('./relations/relation'):
            parent = relation.get('referencedLayer')
            child = relation.get('referencingLayer')
            fieldRef = relation.find('fieldRef')
            if child in shortname_id_map:
                if parent not in relations:
                    relations[parent] = {}
                relation = {
                    "id": f"nrel__{shortname_id_map[child]}__{fieldRef.get('referencingField')}",
                    "layerName": shortname_id_map[child],
                    "referencingField": fieldRef.get("referencingField"),
                    "referencedField": fieldRef.get("referencedField")
                }
                key = f'{relation["layerName"]}:{relation["referencingField"]}:{relation["referencedField"]}'
                relations[parent][key] = relation

        return {
            "project_crs": self.__project_crs(root),
            "print_templates": self.__print_templates(root, shortname_map, theme_item, global_print_layouts),
            "visibility_presets": self.__visibility_presets(root, theme_item, shortname_id_map, geom_types),
            "variables": self.__project_variables(root),
            "view_settings": self.__project_view_settings(root),
            "layer_metadata": self.__layer_metadata(
                root, shortname_map, map_prefix, edit_datasets, relations, theme_item, qgs_dir
            )
        }


    def print_layout_metadata(self, layout, shortname_map=None, project_crs=None, preset_names=None):
        composer_maps = layout.findall(".//LayoutItem[@type='65639']")
        if layout.tag != "Layout" or not composer_maps:
            self.logger.warning(
                "Skipping invalid print template " + layout.get('name') + " (it must contain a layout map element)"
            )
            return None

        # The document order of the layout map items is the mapN index used by
        # QGIS Server GetPrint: QgsLayout::writeXml serialises the items by
        # iterating the same item list that layoutItems<QgsLayoutItemMap>() walks.
        def is_frozen(item):
            """ Whether a layout map renders from its own layer set or its own map theme. """
            return item.get('keepLayerSet') == 'true' or (
                item.get('followPreset') == 'true' and bool(item.get('followPresetName'))
            )

        def is_atlas_driven(item):
            """ Whether the atlas drives this layout map's extent. """
            atlas = item.find('AtlasMap')
            return atlas is not None and atlas.get('atlasDriven', '0') != '0'

        # The atlas drives its own map, so that one follows the interactive view even
        # when the author also locked its layers. Otherwise the interactive map is the
        # first one the author did not freeze.
        main_index = next(
            (index for index, item in enumerate(composer_maps) if is_atlas_driven(item)),
            None
        )
        if main_index is None:
            main_index = next(
                (index for index, item in enumerate(composer_maps) if not is_frozen(item)),
                None
            )
        if main_index is None:
            # Every map is frozen, but one of them has to follow the interactive view.
            # With a single map that is the long-standing behaviour, so only a layout
            # that actually loses an authored freeze is worth warning about.
            main_index = 0
            if len(composer_maps) > 1:
                self.logger.warning(
                    f"Layout map map0 of print template {layout.get('name')} is frozen, but every map of the layout is, "
                    "so it follows the interactive view and its own extent and layers are ignored"
                )
        composer_map = composer_maps[main_index]

        size = composer_map.get('size').split(',')
        position = composer_map.get('positionOnPage').split(',')
        resolution = float(layout.get('printResolution'))
        tomm = {
            'mm': 1,
            'cm': 10,
            'm': 1000,
            'in': 25.4,
            'ft': 304.8,
            'pt': 25.4 / 72,
            'pica': 25.4 / 6,
            'px': 25.4 / resolution
        }
        print_template = {}
        print_template['name'] = layout.get('name')
        print_template['title'] = layout.get('name')
        print_map = {}
        print_map['name'] = f"map{main_index}"
        print_map['x'] = float(position[0]) * tomm.get(position[2], 1)
        print_map['y'] = float(position[1]) * tomm.get(position[2], 1)
        print_map['width'] = float(size[0]) * tomm.get(size[2], 1)
        print_map['height'] = float(size[1]) * tomm.get(size[2], 1)
        print_map['followPresetName'] = (
            composer_map.get('followPresetName')
            if composer_map.get('followPreset') == 'true' else None
        )
        print_template['map'] = print_map
        print_template['labels'] = []

        # Frozen layout maps are printed from their saved extent. QGIS Server drops
        # any layout map the request has no extent for.
        fixed_maps = []
        for index, item in enumerate(composer_maps):
            if index == main_index:
                continue
            if is_atlas_driven(item):
                # The atlas supplies this map's extent, and QGIS Server exempts it
                # from both the removal and the extent assignment
                continue
            if not is_frozen(item):
                self.logger.warning(
                    f"Skipping layout map map{index} of print template {layout.get('name')} (it is not frozen, "
                    "so it cannot follow the interactive view and will be dropped from the printed layout)"
                )
                continue
            extent = item.find('Extent')
            if extent is None:
                self.logger.warning(
                    f"Skipping layout map map{index} of print template {layout.get('name')} (it has no saved extent)"
                )
                continue
            fixed_extent = [
                float(extent.get('xmin')), float(extent.get('ymin')),
                float(extent.get('xmax')), float(extent.get('ymax'))
            ]
            if not all(map(math.isfinite, fixed_extent)):
                self.logger.warning(
                    f"Skipping layout map map{index} of print template {layout.get('name')} (it has a non-finite extent)"
                )
                continue
            # A map item with its own CRS keeps that CRS on the server, which assigns
            # the requested extent to it verbatim, and the designer reprojects the
            # saved extent when the CRS is changed. So the saved extent is already in
            # the item CRS and the client must send it unreprojected.
            own_crs = item.find('crs/spatialrefsys') is not None
            item_crs = item.findtext('crs/spatialrefsys/authid') if own_crs else None
            if own_crs and not item_crs:
                self.logger.warning(
                    f"Skipping layout map map{index} of print template {layout.get('name')} "
                    "(its own map CRS has no authority identifier)"
                )
                continue
            if not own_crs and not project_crs:
                self.logger.warning(
                    f"Skipping layout map map{index} of print template {layout.get('name')} (the project CRS is unknown)"
                )
                continue
            item_size = item.get('size').split(',')
            fixed_map = {
                'name': f"map{index}",
                'extent': fixed_extent,
                'crs': item_crs if own_crs else project_crs,
                'width': float(item_size[0]) * tomm.get(item_size[2], 1),
                'height': float(item_size[1]) * tomm.get(item_size[2], 1)
            }
            if own_crs:
                fixed_map['ownCrs'] = True
            # The server resets a layout map's grid interval to zero unless the
            # request resends it, so carry the authored interval of enabled grids.
            for grid in item.findall('ComposerMapGrid'):
                if grid.get('show', '0') == '0':
                    continue
                interval_x = float(grid.get('intervalX', 0))
                interval_y = float(grid.get('intervalY', 0))
                if interval_x > 0 and interval_y > 0:
                    fixed_map['gridIntervalX'] = interval_x
                    fixed_map['gridIntervalY'] = interval_y
                break
            if item.get('keepLayerSet') != 'true':
                # Not locked to a layer set, so it follows a map theme: the client
                # resolves the theme into explicit layers and styles for this map
                preset_name = item.get('followPresetName')
                fixed_map['followPresetName'] = preset_name
                if preset_names is not None and preset_name not in preset_names:
                    self.logger.warning(
                        f"Layout map map{index} of print template {layout.get('name')} follows the map theme '{preset_name}', "
                        "which the project does not define; it will be printed with the visible layers instead"
                    )
            fixed_maps.append(fixed_map)
        if fixed_maps:
            print_template['fixedMaps'] = fixed_maps

        for label in layout.findall(".//LayoutItem[@type='65641']"):
            if label.get('visibility') == '1' and label.get('id'):
                print_template['labels'].append(label.get('id'))

        atlas = layout.find("Atlas")
        if shortname_map is not None and element_attr(atlas, "enabled") == "1":
            tableMetadata = self.__datasource_metadata(atlas.get('coverageLayerSource'))
            if 'primary_key' in tableMetadata:
                atlasLayer = atlas.get('coverageLayerName')
                print_template['atlasCoverageLayer'] = shortname_map.get(atlasLayer, atlasLayer)
                print_template['atlas_pk'] = tableMetadata['primary_key']

        return print_template

    def __read_project(self, qgs_filename, qgs_path):
        root = None
        if qgs_path in self.qgs_project_cache:
            return self.qgs_project_cache[qgs_path]

        try:
            if qgs_path.startswith("postgresql://"):
                parts = dict(map(lambda x: x.split("="), qgs_path.split("&")))

                qgis_projects_db = self.db_engine.db_engine("postgresql:///?service=qgisprojects")

                with qgis_projects_db.connect() as conn:
                    sql = sql_text("""
                        SELECT content, metadata FROM "{schema}"."{table}"
                        WHERE name = :project;
                    """.format(schema=parts['schema'], table="qgis_projects"))
                    result = conn.execute(sql, {
                        "project": parts['project'],
                    })
                    row = result.mappings().fetchone()
                    if not row:
                        self.logger.error(f"Could not find QGS project '{qgs_filename}'")
                        self.qgs_project_cache[qgs_path] = None
                        return None

                    self.qgs_project_mtimes[qgs_path] = pg_project_mtime(row['metadata'])
                    qgz = zipfile.ZipFile(io.BytesIO(row['content']))
                    for filename in qgz.namelist():
                        if filename.endswith('.qgs'):
                            fh = qgz.open(filename)
                            tree = ElementTree.parse(fh)
                            fh.close()
                            break

            else:
                if not os.path.exists(qgs_path):
                    self.logger.error(f"Could not find QGS project '{qgs_filename}'")
                    self.qgs_project_cache[qgs_path] = None
                    return None

                self.qgs_project_mtimes[qgs_path] = os.stat(qgs_path).st_mtime_ns // 10**6 * 10**6
                if self.qgs_ext == ".qgz":

                    with zipfile.ZipFile(qgs_path, 'r') as qgz:
                        for filename in qgz.namelist():
                            if filename.endswith('.qgs'):
                                fh = qgz.open(filename)
                                tree = ElementTree.parse(fh)
                                fh.close()
                                break
                else:

                    tree = ElementTree.parse(qgs_path)

            if tree is None or tree.getroot().tag != 'qgis':
                self.logger.error(f"'{qgs_filename}' is not a QGS file")
                self.qgs_project_cache[qgs_path] = None
                return None

            root = tree.getroot()
            self.logger.info(f"Read '{qgs_filename}'")
            self.qgs_project_cache[qgs_path] = root
            return root

        except Exception as e:
            self.logger.error(e)
            self.logger.debug(traceback.format_exc())
            return None

    def __project_crs(self, root):
        """ Read project CRS from QGS. """
        return element_text(root.find('./projectCrs/spatialrefsys/authid'))


    def __project_variables(self, root):
        """ Read project Variables from QGS. """
        variables = OrderedDict()
        parent = root.find('./properties/Variables')
        if parent is not None:
            for i, element in enumerate(parent.findall('./variableNames/value')):
                if element.text.startswith('qwc_'):
                    variables[element.text] = parent.find(f'./variableValues/value[{i+1}]').text
        return variables

    def __project_view_settings(self, root):
        """ Read project View settings from QGS. """
        viewSettings = OrderedDict()
        parent = root.find('./ProjectViewSettings')
        if parent is not None and parent.get('UseProjectScales', '0') == '1':
            viewSettings['scales'] = [
                int(element.get('Value')) for element in parent.findall('./Scales/Scale') if element.get('Value') is not None
            ]
        return viewSettings

    def __print_templates(self, root, shortname_map, theme_item, global_print_layouts):
        """ Collect print templates from QGS and merge with global print layouts. """

        print_template_blacklist = theme_item.get("printTemplateBlacklist", [])
        extra_print_templates = theme_item.get("extraPrintTemplates", [])
        restrictedLayouts = [
            el.text for el in root.findall('./properties/WMSRestrictedComposers/value')
        ] + [
            el.text for el in root.findall("./properties/properties[@name='WMSRestrictedComposers']/value")
        ]
        print_templates = []
        project_crs = self.__project_crs(root)
        preset_names = {
            element.get('name')
            for element in root.findall('./visibility-presets/visibility-preset')
        }
        composer_template_map = {}
        for template in root.findall('.//Layout'):
            if template.get('name') not in restrictedLayouts and template.get('name') not in print_template_blacklist:
                composer_template_map[template.get('name')] = template

        for template in composer_template_map.values():
            template_name = template.get('name')
            if template_name.endswith("_legend") and template_name[:-7] in composer_template_map:
                continue

            print_template = self.print_layout_metadata(template, shortname_map, project_crs, preset_names)
            if print_template is None:
                continue
            if template_name + "_legend" in composer_template_map:
                print_template["legendLayout"] = template_name + "_legend"

            print_templates.append(print_template)

        project_template_titles = [template['title'] for template in print_templates]

        all_print_templates = print_templates + [
            template for template in global_print_layouts
            if template["title"] not in project_template_titles and template["title"] not in print_template_blacklist
        ]

        qgis_print_layouts_dir = self.generator_config.get('qgis_print_layouts_dir')
        for extra_print_template in extra_print_templates:
            for match in glob.glob(os.path.join(qgis_print_layouts_dir, extra_print_template)):
                with open(match, encoding='utf-8') as fh:
                    doc = ElementTree.parse(fh)
                print_template = self.print_layout_metadata(doc.getroot())
                if print_template:
                    relpath = os.path.dirname(match)[len(qgis_print_layouts_dir.rstrip('/')) + 1:]
                    print_template['name'] = print_template['title'] = os.path.join(relpath, print_template['name'])
                    all_print_templates.append(print_template)
                    self.logger.info(
                        f"Adding extra print template {os.path.relpath(match, qgis_print_layouts_dir)} "
                        f"({print_template['name']})"
                    )

        return all_print_templates


    def __visibility_presets(self, root, theme_item, layer_map, geom_types):
        """ Read layer visibility presets from QGS. """
        visibilityPresets = root.find('./visibility-presets')
        if visibilityPresets is None:
            return {}

        tree = root.find('layer-tree-group')
        parent_map = {c: p for p in tree.iter() for c in p}

        def layer_path(layer_id):
            layer_tree_entry = element_find_by_attribute(tree, './/layer-tree-layer', 'id', layer_id)
            child = layer_tree_entry
            if child is None:
                return None, None
            path = [layer_map[layer_id]]
            while (parent := parent_map.get(child)) is not None:
                shortname = parent.find('shortname')
                if shortname is not None:
                    layer_map[parent.get('name')] = shortname.text
                    path.insert(0, shortname.text)
                else:
                    path.insert(0, parent.get('name'))
                child = parent
            return "/".join(path[1:])

        def group_path(group_id):
            if not group_id:
                return None
            group = tree
            path = []
            for part in group_id.split("/"):
                group = element_find_by_attribute(group, './layer-tree-group', 'name', part)
                if group is None:
                    return group_id
                shortname = group.find('shortname')
                path.append(shortname.text if shortname is not None else part)
            return "/".join(path)

        hidden_layers = theme_item.get('layerTreeHiddenSublayers', [])
        result = {}
        for visibilityPreset in visibilityPresets.findall('./visibility-preset'):
            name = visibilityPreset.get('name')
            result[name] = {}
            for layer in visibilityPreset.findall('./layer'):
                layer_id = layer.get('id')
                if layer_id not in layer_map:
                    continue
                path = layer_path(layer_id)
                if path and layer_map[layer_id] not in hidden_layers and \
                    geom_types[layer_id] != 'WKBNoGeometry' and geom_types[layer_id] != 'NoGeometry' \
                :
                    # NOTE: if a layer is not checked, it does not even appear in the visibility preset
                    result[name][path] = {
                        "checked": True, "style": layer.get('style')
                    }
            for checkedGroupNode in visibilityPreset.findall('./checked-group-nodes/checked-group-node'):
                path = group_path(checkedGroupNode.get('id'))
                if path is not None and os.path.basename(path) not in hidden_layers:
                    result[name][path] = {"checked": True}
            for expandedGroupNode in visibilityPreset.findall('./expanded-group-nodes/expanded-group-node'):
                path = group_path(expandedGroupNode.get('id'))
                if path is not None and os.path.basename(path) not in hidden_layers:
                    result[name][path] = result[name].get(path, {}) | {"expanded": True}

        return result


    def __layer_metadata(self, root, shortname_map, map_prefix, edit_datasets, relations, theme_item, qgs_dir):
        """ Read additional layer metadata from QGS. """
        layers_metadata = {}
        # Collect metadata for layers
        for maplayer in root.findall('.//maplayer'):
            layername = element_text(maplayer.find('shortname'), element_text(maplayer.find('layername')))
            if layername is None:
                continue

            editable = layername in edit_datasets

            self.logger.info(f"Collecting metadata for {'editable ' if editable else ''}layer <b>{layername}</b>")

            layer_metadata = {}

            # Refresh interval
            layer_metadata["refresh_interval"] = int(maplayer.get('autoRefreshTime', 0))

            # Default style
            styleManager = maplayer.find('map-layer-style-manager')
            layer_metadata['default_style'] = styleManager.get('current') if styleManager is not None else None

            # Dimensions
            layer_metadata["dimensions"] = {
                dim.get('name'): {'fieldName': dim.get('fieldName'), 'endFieldName': dim.get('endFieldName')}
                for dim in maplayer.findall("wmsDimensions/dimension")
            }

            # Edit metadata
            if editable:
                self.__layer_edit_metadata(
                    root, layer_metadata, maplayer, layername, map_prefix, shortname_map, relations, qgs_dir, theme_item
                )

            # Map tips
            mapTips = maplayer.find('mapTip')
            layer_metadata["mapTips"] = (
                element_attr(mapTips, "enabled") == "1" and
                # QGIS Server has a different behavior than QGIS Desktop:
                # it outputs map tips if enabled *and* text is not empty (does not use the Display Name)
                element_text(mapTips, "").strip() != ""
            )

            # SensorThings metadata
            self.__layer_sensor_things_metadata(layer_metadata, maplayer)

            # Layer variables
            variables = OrderedDict()
            parent = maplayer.find('./customproperties/Option[@type="Map"]')
            if parent is not None:
                for i, element in enumerate(parent.findall('./Option[@name="variableNames"]/Option')):
                    if element.get('value').startswith('qwc_'):
                        variables[element.get('value')] = parent.find(
                            f'./Option[@name="variableValues"]/Option[{i+1}]'
                        ).get('value')
            layer_metadata["variables"] = variables

            # Searchable fields
            if "fields" not in layer_metadata:
                # Initialize if layer is not editable
                layer_metadata["fields"] = OrderedDict()

            for alias in maplayer.findall('aliases/alias'):
                fieldname = alias.get('field')

                if fieldname not in layer_metadata["fields"]:
                    layer_metadata["fields"][fieldname] = {
                        'alias': alias.get('name') or fieldname
                    }

                fieldConfiguration = element_find_by_attribute(maplayer, 'fieldConfiguration/field', 'name', fieldname)
                configurationFlags = fieldConfiguration.get('configurationFlags', 'NoFlag').split('|') \
                    if fieldConfiguration is not None else []
                layer_metadata['fields'][fieldname].update({
                    'searchable': 'NotSearchable' not in configurationFlags,
                })

            layers_metadata[layername] = layer_metadata

        # Warn about non-existing datasets
        shortnames = shortname_map.values()
        invalid_datasets = [
            dataset for dataset in edit_datasets if dataset not in shortnames
        ]
        if invalid_datasets:
            self.logger.warn(
                f"The following data resources didn't match any layer in the project {map_prefix}: {','.join(invalid_datasets)}"
            )

        return layers_metadata


    def __layer_edit_metadata(
        self, root, layer_metadata, maplayer, layername, map_prefix, shortnames, relations, qgs_dir, theme_item
    ):
        """ Read layer metadata relevant for editing from QGS. """

        provider = maplayer.find('provider').text
        if provider != 'postgres':
            self.logger.warning(f"Skipping edit metadata for layer {layername}: not a postgres layer")
            return

        # Read datasource
        layer_metadata.update(self.__datasource_metadata(maplayer.find('datasource').text, maplayer))
        if not layer_metadata.get('database') or not layer_metadata.get('table_name'):
            self.logger.warning(f"Skipping edit metadata for layer {layername}: could not parse datasource")
            return

        layer_metadata["editable"] = True

        # Read joins
        joinfields = {}
        jointables = {}
        for join in maplayer.findall('vectorjoins/join'):
            joinlayer = root.find(f".//maplayer[id='{join.get('joinLayerId')}']")
            if joinlayer is not None:
                jointable = joinlayer.find('layername').text
                if join.find('joinFieldsSubset') is not None:
                    jointablefields = join.find('joinFieldsSubset').findall('field')
                else:
                    jointablefields = joinlayer.find('fieldConfiguration').findall('field')

                for field in jointablefields:
                    if jointable not in jointables:
                        jointables[jointable] = self.__datasource_metadata(joinlayer.find('datasource').text, joinlayer)
                        jointables[jointable]['targetField'] = join.get('targetFieldName')
                        jointables[jointable]['joinField'] = join.get('joinFieldName')

                    prefix = join.get('customPrefix', jointable + '_')
                    joinfieldname = prefix + field.get('name')
                    joinfields[joinfieldname] = {
                        'field': field.get('name'),
                        'table': jointable
                    }
        layer_metadata["jointables"] = jointables

        # Read referencing layers
        layer_metadata["reltables"] = []
        added_relations = set()
        for relation in maplayer.findall('referencingLayers/relation'):
            fieldRef = relation.find('relation')
            if fieldRef is not None:
                referencingLayerName = relation.get('layerName')
                shortnames.get(referencingLayerName, referencingLayerName)
                layer_metadata["reltables"].append({
                    "id": f"nrel__{referencingLayerName}__{fieldRef.get('referencingField')}",
                    "layerName": referencingLayerName,
                    "referencedField": fieldRef.get('referencedField'),
                    "referencingField": fieldRef.get('referencingField')
                })
                added_relations.add(f"{referencingLayerName}:{fieldRef.get('referencedField')}:{fieldRef.get('referencingField')}")
        layerid = maplayer.find('./id').text
        # For some reason (buggy QGIS projects?) some times maplayer/referencingLayer does not list a reference which
        # is listed in the toplevel relations element
        for key in relations.get(layerid, {}):
            if key not in added_relations:
                layer_metadata["reltables"].append(relations[layerid][key])

        # Read fields
        layer_metadata["keyvaltables"] = {}
        layer_metadata["fields"] = OrderedDict()
        for alias in maplayer.findall('aliases/alias'):
            fieldname = alias.get('field')
            field = {}

            # Alias
            field['alias'] = alias.get('name') or fieldname

            # Default value
            field['defaultValue'] = element_attr(
                element_find_by_attribute(maplayer, 'defaults/default', 'field', fieldname),
                'expression'
            )

            # Virtual field expression
            field['expression'] = element_attr(
                element_find_by_attribute(maplayer, 'expressionfields/field', 'name', fieldname),
                'expression'
            )

            # Filter expression
            fieldConfiguration = element_find_by_attribute(maplayer, 'fieldConfiguration/field', 'name', fieldname)
            field['filterExpression'] = element_attr(
                fieldConfiguration.find("editWidget[@type='ValueRelation']/config/Option/Option[@name='FilterExpression']"),
                'value'
            ) if fieldConfiguration is not None else None

            # Widget constraints
            field['constraints'] = self.__field_constraints(
                root, maplayer, fieldname, map_prefix, shortnames, layer_metadata["keyvaltables"], layer_metadata["reltables"]
            )

            # Join field
            field['joinfield'] = joinfields.get(fieldname)

            # Lookup DB column type
            if field['joinfield']:
                self.__column_metadata(
                    field, jointables[field['joinfield']['table']], field['joinfield']['field']
                )
            elif field['expression']:
                field['data_type'] = element_attr(
                    element_find_by_attribute(maplayer, 'expressionfields/field', 'name', fieldname),
                    'typeName'
                )
            else:
                self.__column_metadata(
                    field, layer_metadata, fieldname
                )

            layer_metadata["fields"][fieldname] = field
            if field.get('data_type') in [None, 'geometry']:
                self.logger.warn(f"Edit field {fieldname} has unsupported data-type {field.get('data_type')}")

        if layer_metadata['primary_key'] not in layer_metadata["fields"]:
            self.logger.warn(
                f"Primary key '{layer_metadata['primary_key']}' does not match any existing field. "
                f"Check that the table '{layer_metadata['schema']}.{layer_metadata['table_name']} has a valid primary key."
            )

        # Display field
        m = re.match(r'^"([^"]+)"$', element_text(maplayer.find('previewExpression'), ""))
        layer_metadata["displayField"] = m.group(1) if m else None

        # Generate form
        layer_metadata["edit_form"] = self.__generate_edit_form(
            root, qgs_dir, map_prefix, shortnames, maplayer, layer_metadata, layername, theme_item
        )

    def __layer_sensor_things_metadata(self, layer_metadata, maplayer):
        """Read and add any metadata from a SensorThings layer from QGS."""
        provider = maplayer.find('provider').text
        if provider != 'sensorthings':
            # skip if not a SensorThings layer
            return

        # add metadata from datasource
        datasource = self.__parse_datasource(maplayer.find('datasource').text)
        layer_metadata['sensor_things'] = {
            'url': datasource.get('url'),
            'entity': datasource.get('entity'),
            'geometry_type': datasource.get('type'),
            'filter': datasource.get('sql')
        }

    def __datasource_metadata(self, datasource, maplayer=None):
        """ Read datasource metadata from a QGS datasource URI. """
        metadata = {}
        params = self.__parse_datasource(datasource)

        # Parse DB connection
        if params.get('service'):
            metadata["database"] = f"postgresql:///?service={params['service']}"

        elif params.get('dbname'):
            dbname = params['dbname']
            host = params.get('host')
            port = params.get('port')
            user = params.get('user')
            password = params.get('password')

            # postgresql://user:password@host:port/dbname
            credentials = f"{urlquote(user)}:{urlquote(password)}@" if user and password else ""

            metadata["database"] = f'postgresql://{credentials}{host}:{port}/{dbname}'

        # Datasource filter
        metadata["datasource_filter"] = params.get('sql')

        # Parse schema, table, primary key, and geometry column, type and srid
        if params.get('table'):
            pattern = re.compile(
                r'(?:from\s+)?'                       # optional "from"
                r'(?:"(?P<schema_q>[^"]+)"|'          # quoted schema
                r'(?P<schema_u>\w+))'                 # or unquoted schema
                r'\.'                                 # dot separator
                r'(?:"(?P<table_q>[^"]+)"|'           # quoted table
                r'(?P<table_u>\w+))',                 # or unquoted table
                re.IGNORECASE
            )
            match = pattern.search(params['table'].strip('()'))
            if match:
                metadata['schema'] = match.group('schema_q') or match.group('schema_u')
                metadata['table_name'] = match.group('table_q') or match.group('table_u')

        metadata['primary_key'] = params.get('key')

        if params.get('geom'):
            metadata['geometry_column'] = params["geom"].strip('()')

        if params.get('type'):
            metadata['geometry_type'] = params['type'].upper()
        elif maplayer and maplayer.get('wkbType'):
            # Try to fall back to wkbType attr of maplayer element
            metadata['geometry_type'] = maplayer.get('wkbType').upper()

        if params.get('srid'):
            metadata['srid'] = int(params['srid'])
        elif maplayer:
            srid = maplayer.find('srs/spatialrefsys/srid')
            if srid is not None:
                metadata['srid'] = int(srid.text)

        return metadata

    def __field_constraints(self, root, maplayer, field, map_prefix, shortnames, keyvaltables, reltables):
        """ Get field constraints from QGS edit widget config. """

        constraints = {}

        # ReadOnly
        field_editable = element_attr(
            element_find_by_attribute(maplayer, 'editable/field', 'name', field),
            'editable'
        )
        constraints['readOnly'] = field_editable == '0'

        # Required
        if not constraints['readOnly']:
            # ConstraintNotNull = 1
            constraints['required'] = int(
                element_find_by_attribute(maplayer, 'constraints/constraint', 'field', field)
                .get('constraints')
            ) & 1 > 0

        # Constraint expression
        constraints['expression'] = element_attr(
            element_find_by_attribute(maplayer, 'constraintExpressions/constraint', 'field', field),
            'exp'
        )

        # Constraint expression description
        constraints['placeholder'] = element_attr(
            element_find_by_attribute(maplayer, 'constraintExpressions/constraint', 'field', field),
            'desc'
        )

        # Edit widget config
        field_configuration = element_find_by_attribute(maplayer, 'fieldConfiguration/field', 'name', field)
        edit_widget = field_configuration.find("editWidget") if field_configuration is not None else None

        if edit_widget is None:
            pass
        if edit_widget.get('type') == 'Range':
            min_option = element_attr(edit_widget.find("config/Option/Option[@name='Min']"), 'value')
            max_option = element_attr(edit_widget.find("config/Option/Option[@name='Max']"), 'value')
            step_option = element_attr(edit_widget.find("config/Option/Option[@name='Step']"), 'value')
            prec_option = element_attr(edit_widget.find("config/Option/Option[@name='Precision']"), 'value')
            constraints['min'] = self.__parse_number(min_option, -2147483648)
            constraints['max'] = self.__parse_number(max_option, 2147483647)
            constraints['step'] = self.__parse_number(step_option, 1)
            step_prec = math.ceil(abs(math.log10(constraints['step'] or 1)))
            constraints['prec'] = self.__parse_number(prec_option, step_prec)

        elif edit_widget.get('type') == 'ValueMap':
            values = []
            for option_map in edit_widget.findall(
                    "config/Option/Option[@type='List']/Option"
            ):
                option = option_map.find("Option")
                if option.get('type') != "invalid":
                    values.append({
                        'label': option.get('name'),
                        'value': option.get('value')
                    })
            if values:
                constraints['values'] = values

        elif edit_widget.get('type') == 'ValueRelation':
            key = edit_widget.find("config/Option/Option[@name='Key']").get('value')
            value = edit_widget.find("config/Option/Option[@name='Value']").get('value')
            layerId = edit_widget.find("config/Option/Option[@name='Layer']").get('value')
            layerName = edit_widget.find("config/Option/Option[@name='LayerName']").get('value')
            allowMulti = edit_widget.find("config/Option/Option[@name='AllowMulti']").get('value') == "true"

            # Lookup shortname
            layerName = shortnames.get(layerName, layerName)

            constraints['keyvalrel'] = map_prefix + "." + layerName + ":" + key + ":" + value
            constraints['allowMulti'] = allowMulti

            kvlayer = find_maplayer(root, layerId, layerName)
            if kvlayer is None:
                self.logger.warning(
                    f"Cannot generate keyvalrel config for field {field}: "
                    f"the referenced relation table {layerName} does not exist in the project"
                )
            elif kvlayer.find('provider').text != 'postgres':
                self.logger.warning(
                    f"Cannot generate keyvalrel config for field {field}: relation table {layerName} is not a postgres layer"
                )
            else:
                # NOTE: could use layerSource, but in certain QGIS projects it does not match the datasource of the actual layer
                keyvaltable_metadata = self.__datasource_metadata(kvlayer.find('datasource').text)
                keyvaltable_metadata['fields'] = []
                for kvlayer_field in kvlayer.findall('fieldConfiguration/field'):
                    kvlayer_name = kvlayer_field.get('name')
                    if element_find_by_attribute(kvlayer, 'expressionfields/field', 'name', kvlayer_name) is not None:
                        continue
                    kvlayer_field_metadata = {"name": kvlayer_name}
                    self.__column_metadata(kvlayer_field_metadata, keyvaltable_metadata, kvlayer_field_metadata['name'], True)
                    keyvaltable_metadata['fields'].append(kvlayer_field_metadata)
                keyvaltables[map_prefix + "." + layerName] = keyvaltable_metadata
                reltables.append({"layerName": layerName})
        elif edit_widget.get('type') == 'RelationReference':
            refLayerIdOpt = edit_widget.find("config/Option/Option[@name='ReferencedLayerId']")
            if refLayerIdOpt is None:
                # No relation assigned to relation reference
                return constraints

            layerId = refLayerIdOpt.get('value')
            layerName = edit_widget.find("config/Option/Option[@name='ReferencedLayerName']").get('value')
            allowAddFeatures = edit_widget.find("config/Option/Option[@name='AllowAddFeatures']").get('value') == "true"
            allowEditFeatures = edit_widget.find("config/Option/Option[@name='ShowOpenFormButton']").get('value') == "true"


            # Lookup shortname
            layerName = shortnames.get(layerName, layerName)

            kvlayer = find_maplayer(root, layerId, layerName)
            if kvlayer is None:
                self.logger.warning(
                    f"Cannot generate keyvalrel config for field {field}: "
                    f"the referenced relation table {layerName} does not exist in the project"
                )
            elif kvlayer.find('provider').text != 'postgres':
                self.logger.warning(
                    f"Cannot generate keyvalrel config for field {field}: relation table {layerName} is not a postgres layer"
                )
            else:
                # NOTE: could use layerSource, but in certain QGIS projects it does not match the datasource of the actual layer
                keyvaltable_metadata = self.__datasource_metadata(kvlayer.find('datasource').text)
                keyvaltable_metadata['fields'] = []
                for kvlayer_field in kvlayer.findall('fieldConfiguration/field'):
                    kvlayer_name = kvlayer_field.get('name')
                    if element_find_by_attribute(kvlayer, 'expressionfields/field', 'name', kvlayer_name) is not None:
                        continue
                    kvlayer_field_metadata = {"name": kvlayer_name}
                    self.__column_metadata(kvlayer_field_metadata, keyvaltable_metadata, kvlayer_field_metadata['name'], True)
                    keyvaltable_metadata['fields'].append(kvlayer_field_metadata)
                keyvaltables[map_prefix + "." + layerName] = keyvaltable_metadata
                reltables.append({"layerName": layerName})

                key = keyvaltable_metadata['primary_key']

                value = element_text(kvlayer.find('previewExpression'), "").strip('"')
                for field in keyvaltable_metadata['fields']:
                    if field['name'] == value:
                        break
                else:
                    self.logger.warning(
                        f"The displayField of the layer {layerName} does not match a filed name. "
                        "Note that currenlty expressions are not supported as displayFields."
                    )
                constraints['keyvalrel'] = map_prefix + "." + layerName + ":" + key + ":" + value
                constraints['showAdd'] = allowAddFeatures
                constraints['showEdit'] = allowEditFeatures

        elif edit_widget.get('type') == 'TextEdit':
            multilineOpt = element_attr(edit_widget.find("config/Option/Option[@name='IsMultiline']"), 'value')
            constraints['multiline'] = multilineOpt == "true"

        elif edit_widget.get("type") == "ExternalResource":
            filterOpt = element_attr(edit_widget.find("config/Option/Option[@name='FileWidgetFilter']"), 'value', "")
            constraints['fileextensions'] = self.__parse_fileextensions(filterOpt)

        elif edit_widget.get('type') == 'Hidden':
            constraints['hidden'] = True

        elif edit_widget.get('type') == 'CheckBox':
            constraints['required'] = False

        return constraints

    def __column_metadata(self, field_metadata, datasource, column, data_type_only = False):
        """ Get column metadata from database. """

        # build query SQL for tables and views

        db = self.db_engine.db_engine(datasource["database"])
        try:
            with db.connect() as conn:
                # execute query
                sql = sql_text("""
                    SELECT data_type, udt_name, character_maximum_length,
                        numeric_precision, numeric_scale
                    FROM information_schema.columns
                    WHERE table_schema = :schema AND table_name = :table
                        AND column_name = :column
                    ORDER BY ordinal_position;
                """)
                results = conn.execute(sql, {
                    "schema": datasource["schema"],
                    "table": datasource["table_name"],
                    "column": column
                })

                if results.rowcount == 0:
                    # fallback to query SQL for materialized views

                    # SQL partially based on definition of information_schema.columns:
                    #   https://github.com/postgres/postgres/tree/master/src/backendsrc/backend/catalog/information_schema.sql#L674
                    sql_mv = sql_text("""
                        SELECT
                            ns.nspname AS table_schema,
                            c.relname AS table_name,
                            a.attname AS column_name,
                            CASE
                                WHEN t.typelem <> 0 THEN 'ARRAY'
                                ELSE format_type(a.atttypid, NULL)
                            END AS data_type,
                            t.typname AS udt_name,
                            CASE
                                WHEN a.atttypmod = -1 /* default typmod */
                                    THEN NULL
                                WHEN a.atttypid IN (1042, 1043) /* char, varchar */
                                    THEN a.atttypmod - 4
                                WHEN a.atttypid IN (1560, 1562) /* bit, varbit */
                                    THEN a.atttypmod
                                ELSE
                                    NULL
                            END AS character_maximum_length,
                            CASE a.atttypid
                                WHEN 21 /*int2*/ THEN 16
                                WHEN 23 /*int4*/ THEN 32
                                WHEN 20 /*int8*/ THEN 64
                                WHEN 1700 /*numeric*/ THEN
                                    CASE
                                        WHEN a.atttypmod = -1
                                            THEN NULL
                                        ELSE ((a.atttypmod - 4) >> 16) & 65535
                                    END
                                WHEN 700 /*float4*/ THEN 24 /*FLT_MANT_DIG*/
                                WHEN 701 /*float8*/ THEN 53 /*DBL_MANT_DIG*/
                                ELSE NULL
                            END AS numeric_precision,
                            CASE
                                WHEN a.atttypid IN (21, 23, 20) /* int */ THEN 0
                                WHEN a.atttypid IN (1700) /* numeric */ THEN
                                    CASE
                                        WHEN a.atttypmod = -1
                                            THEN NULL
                                        ELSE (a.atttypmod - 4) & 65535
                                    END
                                ELSE NULL
                            END AS numeric_scale
                        FROM pg_catalog.pg_class c
                            JOIN pg_catalog.pg_namespace ns ON ns.oid = c.relnamespace
                            JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
                            JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
                        WHERE
                            /* tables, views, materialized views */
                            c.relkind in ('r', 'v', 'm')
                            AND ns.nspname = :schema
                            AND c.relname = :table
                            AND a.attname = :column
                        ORDER BY nspname, relname, attnum
                    """)
                    results = conn.execute(sql_mv, {
                        "schema": datasource["schema"],
                        "table": datasource["table_name"],
                        "column": column
                    })



                row = results.mappings().fetchone()
                if not row:
                    self.logger.warn(
                        f'Failed to query column metadata of column {column} from table '
                        f'{datasource["schema"]}.{datasource["table_name"]} of {datasource["database"]}'
                    )
                    return

                # Field data type
                data_type = row['data_type']
                if data_type == 'ARRAY':
                    array_types = {
                        "_int2": "smallint[]",
                        "_int4": "integer[]",
                        "_int8": "bigint[]",
                        "_text": "text[]",
                        "_numeric": "numeric[]"
                    }
                    data_type = array_types.get(row['udt_name'], 'ARRAY')
                field_metadata['data_type'] = data_type

                if not data_type_only:
                    # Constraints from data type
                    # NOTE: any existing QGIS field constraints take precedence
                    ranges = {
                        'smallint': {'min': -32768, 'max': 32767},
                        'integer': {'min': -2147483648, 'max': 2147483647},
                        'bigint': {'min': -9223372036854775808, 'max': 9223372036854775807}
                    }
                    constraints = field_metadata['constraints']
                    if (data_type in ['character', 'character varying'] and
                            row['character_maximum_length']):
                        constraints['maxlength'] = row['character_maximum_length']
                    elif data_type == 'numeric' and row['numeric_precision']:
                        step = pow(10, -row['numeric_scale'])
                        max_value = pow(
                            10, row['numeric_precision'] - row['numeric_scale']
                        ) - step
                        constraints['numeric_precision'] = row['numeric_precision']
                        constraints['numeric_scale'] = row['numeric_scale']
                        if 'step' not in constraints:
                            constraints['step'] = step
                        ranges['numeric'] = {'min': -max_value, 'max': max_value}

                    if data_type in ranges:
                        if 'min' not in constraints:
                            constraints['min'] = ranges[data_type]['min']
                        if 'max' not in constraints:
                            constraints['max'] = ranges[data_type]['max']

        except Exception:
            self.logger.warn(
                f'Failed to query column metadata of column {column} from table '
                f'{datasource["schema"]}.{datasource["table_name"]} of {datasource["database"]}'
            )
        finally:
            db.dispose()


    def __generate_edit_form(self, project, qgs_dir, map_prefix, shortnames, maplayer, layer_metadata, layername, theme_item):
        """ Copy / generate edit from from QGIS form settings. """

        projectname = os.path.basename(map_prefix)

        editorlayout = maplayer.find('editorlayout')
        if editorlayout is None:
            return None

        outputdir = os.path.join(self.assets_dir, 'forms', 'autogen')
        outputfile = os.path.join(outputdir, f"{projectname}_{layername}.ui")

        project_mtime = self.theme_mtimes[map_prefix]
        uipath = None
        if self.use_cached_project_metadata and cached_file_valid(outputfile, project_mtime):
            self.logger.info(f"Using cached edit form {projectname}_{layername}.ui")
            uipath = f":/forms/autogen/{projectname}_{layername}.ui?v={round(time.time())}"

        elif editorlayout.text == "uifilelayout":
            formpath = element_text(maplayer.find('editform'))
            if formpath is not None:
                if not os.path.isabs(formpath):
                    formpath = os.path.join(qgs_dir, formpath)
                try:
                    os.makedirs(outputdir, exist_ok=True)
                    shutil.copy(formpath, outputfile)
                    stamp_cached_file(outputfile, project_mtime)
                    self.logger.info(f"Copied edit form to {projectname}_{layername}.ui")
                    uipath = f":/forms/autogen/{projectname}_{layername}.ui?v={round(time.time())}"
                except Exception as e:
                    self.logger.warning(f"Failed to copy edit form: {e!s}")

        elif editorlayout.text == "tablayout" or editorlayout.text == "generatedlayout":


            editConfig = theme_item.get("editConfig", {}).get(layername, {})
            nested_nrels = self.nested_nrels or editConfig.get("generate_nested_nrel_forms", False)

            form = DnDFormGenerator(
                self.logger, self.assets_dir, self.db_engine, project,
                shortnames, maplayer, layer_metadata, nested_nrels
            ).generate_form(editorlayout)

            try:
                os.makedirs(outputdir, exist_ok=True)
                with open(outputfile, "wb") as fh:
                    fh.write(form)
                    self.logger.info(f"Wrote edit form to {projectname}_{layername}.ui")
                    uipath = f":/forms/autogen/{projectname}_{layername}.ui?v={round(time.time())}"
                stamp_cached_file(outputfile, project_mtime)
            except Exception as e:
                self.logger.warning(f"Failed to write edit form: {e!s}")

        return uipath


    def __parse_datasource(self, datasource):
        """ Parse a QGS datasource URI string. """

        if not datasource:
            return {}

        result = {}

        # sql= is placed at end of datasource string, and can contain spaces even if it is not quoted (hurray)
        def extract_datasource_filter(match):
            result['sql'] = html.unescape(match.group(1))
            return ""

        datasource = re.sub("sql=(.*)$", extract_datasource_filter, datasource)

        # Parse remaining datasource key-values
        key = ''
        value = ''
        state = 'key'  # can be 'key', 'before_value', 'value'
        quote_char = None
        escape = False
        in_dquote = False

        def commit():
            nonlocal key, value, state, quote_char, in_dquote
            if key:
                result[key] = value
            key = ''
            value = ''
            state = 'key'
            quote_char = None
            in_dquote = False

        i = 0
        while i < len(datasource):
            c = datasource[i]

            if state == 'key':
                if c == '=':
                    key = key.strip()
                    state = 'before_value'
                elif c.isspace() and key:
                    # NOTE: geom is the only (?) param which is not in key=value format
                    value = key
                    key = 'geom'
                    commit()
                else:
                    key += c

            elif state == 'before_value':
                if c == "'":
                    state = 'value'
                    quote_char = c
                elif not c.isspace():
                    state = 'value'
                    value += c
                    if c == '"':
                        in_dquote = True

            elif state == 'value':
                if escape:
                    value += c
                    escape = False
                elif c == '\\':
                    escape = True
                elif quote_char:
                    if c == quote_char:
                        commit()
                    else:
                        value += c
                else:
                    if c.isspace() and not in_dquote:
                        commit()
                    else:
                        value += c
                        if c == '"':
                            in_dquote = not in_dquote
            i += 1

        # Final token
        if state == 'value':
            commit()
        elif state == 'key' and key:
            # NOTE: geom is the only (?) param which is not in key=value format
            value = key
            key = 'geom'
            commit()

        return result

    def __parse_number(self, value, default=None):
        """ Parse string as int or float, or return string if neither. """
        if value is None:
            return default

        try:
            return float(value)
        except ValueError:
            return value

    def __parse_fileextensions(self, value):
        """ Parse string as a comma separated list of file extensions of the form *.ext,
            returning array of file extensions [".ext1", ".ext2", ...]
        """
        return [x.strip().lstrip('*') for x in value.lower().split(",")]
