"""Run netbox-mcp-server-extended with every object type this NetBox has.

The server's tools only accept the object types on its list. That is a fixed
list, which lacks types newer than the release (with NetBox 4.7.7 for instance
rack groups and cooling feeds), plus, with ENABLE_PLUGIN_DISCOVERY, the types of
plugins, read once at start. The rows of each custom object type (NetBox's
Custom Objects plugin) are an object type of their own, so those of a type
created later would stay out of reach until a restart.

This script starts the server with its discovery replaced by one that adds
every public object type with a REST endpoint, at start and then once a minute.
It relies on five names in netbox_mcp_server.server: mcp, netbox,
NETBOX_OBJECT_TYPES, discover_plugin_types and _update_tool_descriptions. Check
them when updating the image.
"""

import asyncio
import logging
import threading
import time

from netbox_mcp_server import server

INTERVAL = 60  # seconds
PAGE = 100

logger = logging.getLogger("live_types")
list_types = server._update_tool_descriptions


def discover(client) -> dict[str, dict[str, str]]:
    """Return the object types NetBox has and the server's list lacks.

    Empty if NetBox does not answer: the server has to start without it, and
    the next round makes up for it.
    """
    found: dict[str, dict[str, str]] = {}
    offset = 0
    try:
        while True:
            page = client.get("core/object-types", params={"limit": PAGE, "offset": offset})
            for item in page["results"]:
                key = f"{item['app_label']}.{item['model']}"
                endpoint = item["rest_api_endpoint"]
                if item["public"] and endpoint and key not in server.NETBOX_OBJECT_TYPES:
                    found[key] = {"name": item["display"], "endpoint": endpoint.removeprefix("/api/").strip("/")}
            if not page["next"]:
                break
            offset += PAGE
    except Exception as e:
        logger.warning("Could not read NetBox's object types, trying again in %d s: %s", INTERVAL, e)
        return {}
    if found:
        logger.info("Added %d object types: %s", len(found), ", ".join(sorted(found)))
    return found


async def describe_types() -> None:
    """List the object types in the tool's description, custom ones with their name.

    The name of such a type is not in its key: netbox_custom_objects.table2model.
    """
    await list_types()
    tool = await server.mcp.get_tool("netbox_get_objects")
    for key, info in server.NETBOX_OBJECT_TYPES.items():
        if key.startswith("netbox_custom_objects.table"):
            tool.description = tool.description.replace(f"- {key}\n", f"- {key} ({info['name']})\n")


def keep_current() -> None:
    """Add new object types to the running server, and to its tools' descriptions."""
    while True:
        time.sleep(INTERVAL)
        if found := discover(server.netbox):
            server.NETBOX_OBJECT_TYPES.update(found)
            asyncio.run(describe_types())


if __name__ == "__main__":
    # main() calls both once at start
    server.discover_plugin_types = discover
    server._update_tool_descriptions = describe_types
    threading.Thread(target=keep_current, daemon=True).start()
    server.main()
