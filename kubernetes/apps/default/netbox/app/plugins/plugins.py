# The plugins NetBox loads. Their packages are pinned in
# plugin_requirements.txt: a plugin goes in both files.
#
# Before removing netbox_custom_objects, delete every custom object type in
# NetBox: leftover journal entries of custom objects break NetBox's journal
# list (HTTP 500). Upstream's steps:
# https://netboxlabs.com/docs/extensions/custom-objects/uninstalling/
PLUGINS = ["netbox_custom_objects"]
