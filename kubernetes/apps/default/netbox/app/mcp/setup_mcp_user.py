"""Set NetBox up for the MCP server in kubernetes/apps/mcp/netbox.

Run by the netbox-mcp-setup Job (../mcp-setup-job.yaml) with NetBox's own
image, environment and database. Every run makes NetBox match this file, so
re-runs are harmless:

- the user claude-mcp: active, API only (no password), not staff, not superuser
- its one API token, the v2 token in NETBOX_MCP_TOKEN (nbt_<key>.<secret>):
  write-enabled, without expiry, usable from NETBOX_MCP_ALLOWED_IPS only. Any
  other token of the user is deleted.
- its object permissions, the "mcp: ..." ObjectPermissions below
- the dry-run validator, netbox_mcp_server_extended.py, as a script module.
  The Job and the NetBox pod mount the file into SCRIPTS_ROOT from the
  netbox-mcp-validator ConfigMap.

Nothing here is written to the change log (there is no request).
"""

import os
import re
import sys

sys.path.insert(0, "/opt/netbox/netbox")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "netbox.settings")

import django  # noqa: E402

django.setup()

from django.db import transaction  # noqa: E402
from django.db.models import Q  # noqa: E402
from netaddr import IPNetwork  # noqa: E402

from core.models import ObjectType  # noqa: E402
from extras.models import Script, ScriptModule  # noqa: E402
from users.constants import TOKEN_PREFIX  # noqa: E402
from users.models import ObjectPermission, Token, User  # noqa: E402

USERNAME = "claude-mcp"
TOKEN_DESCRIPTION = "MCP server (kubernetes/apps/mcp/netbox)"
MODULE_FILE = "netbox_mcp_server_extended.py"
SCRIPT_CLASS = "MCPWriteValidator"
PERMISSION_PREFIX = "mcp: "

#: Never visible to the MCP server: accounts, tokens and permissions
HIDDEN_APPS = {"users"}
#: Nor these, whose API representation carries credentials: a webhook's secret
#: and headers, a data source's parameters, a config revision's settings
HIDDEN_TYPES = {("extras", "webhook"), ("core", "datasource"), ("core", "configrevision")}
#: Granted below with constraints of their own, so not in "mcp: view"
SEPARATELY_GRANTED = {("core", "job"), ("core", "objectchange"), ("extras", "script"), ("extras", "scriptmodule")}
#: Apps whose objects the MCP server may create, change and delete
WRITE_APPS = {"circuits", "dcim", "ipam", "tenancy", "virtualization", "vpn", "wireless"}
#: And these, outside those apps
WRITE_EXTRA = {("extras", "tag"), ("extras", "journalentry")}


def fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def parse_token(raw: str) -> tuple[str, str]:
    match = re.fullmatch(rf"{re.escape(TOKEN_PREFIX)}([A-Za-z0-9]{{12}})\.([A-Za-z0-9]{{40,}})", raw)
    if not match:
        fail(f"NETBOX_MCP_TOKEN must look like {TOKEN_PREFIX}<12 letters/digits>.<40+ letters/digits>")
    return match.group(1), match.group(2)


def ensure_user() -> User:
    user, created = User.objects.get_or_create(username=USERNAME)
    user.is_active = True
    user.is_staff = False
    user.is_superuser = False
    user.first_name = "Claude"
    user.last_name = "MCP"
    user.set_unusable_password()
    user.save()
    print(f"user {USERNAME}: {'created' if created else 'up to date'}")
    return user


def ensure_token(user: User, key: str, plaintext: str, allowed_ips: list[IPNetwork]) -> Token:
    token = Token.objects.filter(key=key).first()
    if token is not None and (token.user_id != user.pk or not token.v2 or not token.validate(plaintext)):
        # Same key, different secret or owner: the token was rotated
        token.delete()
        token = None
    created = token is None
    if created:
        token = Token(user=user, version=2, key=key, token=plaintext)
    token.description = TOKEN_DESCRIPTION
    token.enabled = True
    token.write_enabled = True
    token.expires = None
    token.allowed_ips = allowed_ips or None
    token.full_clean()
    token.save()
    removed, _ = Token.objects.filter(user=user).exclude(pk=token.pk).delete()
    print(f"token {key}: {'created' if created else 'up to date'}; {removed} other token(s) of {USERNAME} removed")
    return token


def object_types(condition) -> list[ObjectType]:
    return [ot for ot in ObjectType.objects.public().order_by("app_label", "model") if condition(ot)]


def ensure_permissions(user: User) -> None:
    visible = object_types(lambda ot: ot.app_label not in HIDDEN_APPS
                           and (ot.app_label, ot.model) not in HIDDEN_TYPES | SEPARATELY_GRANTED)
    writable = object_types(lambda ot: ot.app_label in WRITE_APPS or (ot.app_label, ot.model) in WRITE_EXTRA)

    def one(app_label: str, model: str) -> list[ObjectType]:
        try:
            return [ObjectType.objects.get_by_natural_key(app_label, model)]
        except ObjectType.DoesNotExist:
            fail(f"object type {app_label}.{model} does not exist")

    wanted = {
        "view": dict(
            description="Read every object but accounts and stored credentials",
            actions=["view"], constraints=None, types=visible,
        ),
        "change history": dict(
            # Object type IDs, not apps: a hidden type's changes carry its data
            description="The change log of the objects it can read",
            actions=["view"], constraints={"changed_object_type__in": sorted(ot.pk for ot in visible)},
            types=one("core", "objectchange"),
        ),
        "write": dict(
            description="Create, change and delete inventory objects, tags and journal entries",
            actions=["add", "change", "delete"], constraints=None, types=writable,
        ),
        "dry runs": dict(
            description="Run the dry-run validator script, and no other script",
            actions=["view", "run"], constraints={"module__file_path": MODULE_FILE, "name": SCRIPT_CLASS},
            types=one("extras", "script"),
        ),
        "own jobs": dict(
            description="Read its own jobs (the dry runs' results)",
            actions=["view"], constraints={"user": "$user"},
            types=one("core", "job"),
        ),
    }
    names = {PERMISSION_PREFIX + name for name in wanted}
    stale, _ = ObjectPermission.objects.filter(name__startswith=PERMISSION_PREFIX).exclude(name__in=names).delete()
    for name, spec in wanted.items():
        permission = ObjectPermission.objects.filter(name=PERMISSION_PREFIX + name).first()
        if permission is None:
            permission = ObjectPermission(name=PERMISSION_PREFIX + name)
        permission.description = spec["description"]
        permission.enabled = True
        permission.actions = spec["actions"]
        permission.constraints = spec["constraints"]
        permission.save()
        permission.object_types.set(spec["types"])
        permission.groups.clear()
        permission.users.set([user])
        print(f"permission {permission.name!r}: {', '.join(spec['actions'])} on {len(spec['types'])} object type(s)")
    if stale:
        print(f"{stale} stale mcp permission row(s) removed")
    # Nothing else may grant this user anything
    extra = ObjectPermission.objects.filter(Q(users=user) & ~Q(name__in=names))
    for permission in extra:
        permission.users.remove(user)
        print(f"removed {USERNAME} from permission {permission.name!r}")
    user.groups.clear()


def ensure_script_module() -> None:
    module = ScriptModule.objects.filter(file_path=MODULE_FILE).first()
    if module is None:
        module = ScriptModule(file_path=MODULE_FILE)
        module.save()  # also syncs the module's script classes
        print(f"script module {MODULE_FILE}: created")
    else:
        module.sync_classes()
        print(f"script module {MODULE_FILE}: synced")
    if SCRIPT_CLASS not in module.module_scripts:
        fail(f"{MODULE_FILE} does not load, or has no {SCRIPT_CLASS}: {getattr(module, 'error', None)}")
    # A class the module once failed to load was retired; it loads again now
    Script.objects.filter(module=module, name=SCRIPT_CLASS).update(is_executable=True)
    if not Script.objects.filter(module=module, name=SCRIPT_CLASS, is_executable=True).exists():
        fail(f"script {SCRIPT_CLASS} is missing after the sync")
    print(f"script {MODULE_FILE.removesuffix('.py')}.{SCRIPT_CLASS}: executable")


def main() -> None:
    key, plaintext = parse_token(os.environ.get("NETBOX_MCP_TOKEN", "").strip())
    try:
        allowed_ips = [IPNetwork(n.strip()) for n in os.environ.get("NETBOX_MCP_ALLOWED_IPS", "").split(",")
                       if n.strip()]
    except Exception as e:  # netaddr raises several types
        fail(f"NETBOX_MCP_ALLOWED_IPS: {e}")
    with transaction.atomic():
        user = ensure_user()
        ensure_token(user, key, plaintext, allowed_ips)
        ensure_permissions(user)
        ensure_script_module()
    print("done")


if __name__ == "__main__":
    main()
